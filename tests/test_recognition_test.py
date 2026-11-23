"""内置样音「识别测试」：真实调用指定账号、权限隔离、额度记账、不 failover。"""

from __future__ import annotations

from pathlib import Path

import pytest
import wave
from starlette.testclient import TestClient

from support import (
    FAKE_ENV,
    admin_cookies,
    behavior,
    configure_test_admin,
    tenant_provider,
    write_config,
)
from asr_gateway.samples import EXPECTED_TEXT, short_sample

URL = "/admin/api/providers/tencent-acc1/recognition-test"


def _providers() -> list[dict]:
    quota = {"short": {"monthly": 100, "unit": "count"}}
    return [
        tenant_provider("tencent-acc1", priority=10, capabilities=["short"], quota=quota),
        tenant_provider("tencent-acc2", priority=20, capabilities=["short"], quota=quota),
    ]


def make_app(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    from asr_gateway.app import create_app

    monkeypatch.setattr("asr_gateway.engine.load_dotenv", lambda *a, **k: {})
    monkeypatch.setenv("ASR_GATEWAY_API_KEY", "")
    monkeypatch.setenv("ASR_GATEWAY_TOKEN_ENV", "test")
    configure_test_admin(monkeypatch)
    for key, value in FAKE_ENV.items():
        monkeypatch.setenv(key, value)
    cfg = write_config(
        tmp_path / "providers.yaml",
        providers=_providers(),
        settings={"reconcile": {"enabled": False}, "on_quota_exhausted": "failover"},
    )
    return create_app(
        config_path=cfg,
        db_path=tmp_path / "usage.db",
        start_reconciler=False,
        admin_token_path=tmp_path / "admin_token",
    )


def test_builtin_sample_is_valid_16k_mono_wav() -> None:
    sample = short_sample()
    assert sample.expected_text == EXPECTED_TEXT
    assert sample.filename.endswith(".wav")
    assert sample.sample_rate == 16000
    assert sample.duration_seconds == pytest.approx(3.31, abs=0.5)
    import io

    with wave.open(io.BytesIO(sample.data), "rb") as wf:
        assert wf.getnchannels() == 1
        assert wf.getsampwidth() == 2
        assert wf.getframerate() == 16000


def test_recognition_test_requires_admin_session(tmp_path, monkeypatch) -> None:
    app = make_app(tmp_path, monkeypatch)
    with TestClient(app) as client:
        # 未认证：401
        assert client.post(URL).status_code == 401
        # 数据面令牌：403（管理面隔离约束）
        issued = client.post(
            "/admin/api/tokens",
            cookies=admin_cookies(client),
            json={"name": "probe-client", "scopes": ["short"], "business": "test"},
        ).json()["token"]
        assert client.post(URL, headers={"X-API-Key": issued}).status_code == 403


def test_recognition_test_runs_real_call_and_records_quota(tmp_path, monkeypatch) -> None:
    app = make_app(tmp_path, monkeypatch)
    fake = behavior("tencent-acc1", text="你好，今天天气怎么样")
    with TestClient(app) as client:
        cookies = admin_cookies(client)
        resp = client.post(URL, cookies=cookies)

    assert resp.status_code == 200, resp.text
    payload = resp.json()
    assert payload["ok"] is True
    assert payload["provider"] == "tencent-acc1"
    assert payload["text"] == "你好，今天天气怎么样"
    assert payload["expected_text"] == "你好，今天天气怎么样"
    assert payload["sample"]["expected_text"] == "你好，今天天气怎么样"

    # 真的把内置样音喂给了适配器（而不是空数据或另一个文件）
    assert fake.short_calls == 1
    assert fake.last_audio is not None
    assert fake.last_audio.data == short_sample().data
    assert fake.last_audio.sample_rate == 16000

    # 真实调用会计入该账号额度，避免与厂商账单漂移
    from asr_gateway.quota import current_billing_month

    used = app.state.engine.quota.usage_base("tencent-acc1", "short", month=current_billing_month())
    assert used == pytest.approx(1.0)

    # 不应 failover 到第二个账号
    assert behavior("tencent-acc2").calls == 0


def test_recognition_test_returns_provider_error_without_failover(tmp_path, monkeypatch) -> None:
    from asr_gateway.errors import ProviderError

    app = make_app(tmp_path, monkeypatch)
    behavior("tencent-acc1", failures=[ProviderError("鉴权失败：err_no=3302", retryable=True, code="UNAUTHORIZED")])
    with TestClient(app) as client:
        cookies = admin_cookies(client)
        resp = client.post(URL, cookies=cookies)

    assert resp.status_code == 200, resp.text
    payload = resp.json()
    assert payload["ok"] is False
    assert payload["error"]["code"] == "UNAUTHORIZED"
    assert "3302" in payload["error"]["message"]
    assert behavior("tencent-acc1").short_calls == 1
    assert behavior("tencent-acc2").calls == 0  # 测试只验证指定账号，绝不切到下一家掩盖故障

    from asr_gateway.quota import current_billing_month

    used = app.state.engine.quota.usage_base("tencent-acc1", "short", month=current_billing_month())
    assert used == 0.0  # 失败释放预占


def test_recognition_test_rejects_account_without_short(tmp_path, monkeypatch) -> None:
    from asr_gateway.app import create_app

    monkeypatch.setattr("asr_gateway.engine.load_dotenv", lambda *a, **k: {})
    monkeypatch.setenv("ASR_GATEWAY_API_KEY", "")
    configure_test_admin(monkeypatch)
    for key, value in FAKE_ENV.items():
        monkeypatch.setenv(key, value)
    cfg = write_config(
        tmp_path / "providers.yaml",
        providers=[tenant_provider("tencent-acc1", capabilities=["stream"],
                                   quota={"stream": {"monthly": 5, "unit": "hour"}})],
        settings={"reconcile": {"enabled": False}},
    )
    app = create_app(
        config_path=cfg, db_path=tmp_path / "usage.db",
        start_reconciler=False, admin_token_path=tmp_path / "admin_token",
    )
    with TestClient(app) as client:
        cookies = admin_cookies(client)
        resp = client.post(URL, cookies=cookies)
    assert resp.status_code == 400, resp.text
    assert "short" in resp.json()["error"]["message"]
