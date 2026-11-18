"""令牌统一点数额度：按能力全局计价规则（方案 A）。

调用方只认一个「点数」额度；每次调用按能力和真实用量换算成点数入账。
厂商侧 count/hour 差异由 TokenBilling 吸收，调用方无感。
"""

from __future__ import annotations

from pathlib import Path

import pytest
from starlette.testclient import TestClient

from asr_gateway.app import create_app
from asr_gateway.config import TokenBilling
from asr_gateway.errors import ErrorCode
from asr_gateway.quota import current_billing_month
from support import FAKE_ENV, make_wav, write_config, tenant_provider


def test_token_billing_points_for_rules():
    """默认 1 点/次、1 点/分钟；时长不足一分钟按比例。"""
    b = TokenBilling()
    assert b.points_for("short") == 1.0
    assert b.points_for("stream", seconds=120) == pytest.approx(2.0)
    assert b.points_for("file", seconds=30) == pytest.approx(0.5)
    assert b.points_for("stream", seconds=0) == 0.0
    assert b.points_for("unknown", seconds=60) == 0.0


def test_token_billing_custom_rates():
    b = TokenBilling(short_per_call=2.0, stream_per_minute=0.5, file_per_minute=3.0)
    assert b.points_for("short") == 2.0
    assert b.points_for("stream", seconds=60) == pytest.approx(0.5)
    assert b.points_for("file", seconds=60) == pytest.approx(3.0)


def _make_app_with_billing(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, billing: dict):
    monkeypatch.setattr("asr_gateway.engine.load_dotenv", lambda *a, **k: {})
    monkeypatch.setenv("ASR_GATEWAY_API_KEY", "")
    monkeypatch.setenv("ASR_GATEWAY_TOKEN_ENV", "test")
    monkeypatch.setenv("ADMIN_TOKEN", "billing-admin-token")
    for k, v in FAKE_ENV.items():
        monkeypatch.setenv(k, v)
    quota = {
        "short": {"monthly": 5000, "unit": "count"},
        "stream": {"monthly": 5, "unit": "hour"},
        "file": {"monthly": 5, "unit": "hour"},
    }
    cfg = write_config(
        tmp_path / "providers.yaml",
        providers=[tenant_provider("tencent-acc1", priority=10, quota=quota)],
        settings={
            "reconcile": {"enabled": False},
            "on_quota_exhausted": "failover",
            "token_billing": billing,
        },
    )
    return create_app(
        config_path=cfg,
        db_path=tmp_path / "billing.db",
        start_reconciler=False,
        admin_token_path=tmp_path / "admin_token",
    )


def test_custom_short_rate_deducts_points_not_calls(tmp_path, monkeypatch):
    """short_per_call=2.5：一次短调用扣 2.5 点，而不是 1 次。"""
    app = _make_app_with_billing(
        tmp_path, monkeypatch,
        {"short_per_call": 2.5, "stream_per_minute": 1.0, "file_per_minute": 1.0},
    )
    with TestClient(app) as client:
        created = client.post(
            "/admin/api/tokens",
            headers={"Authorization": "Bearer billing-admin-token"},
            json={"name": "box", "business": "b", "scopes": ["short"], "monthly_limit": 10,
                  "max_concurrent_stream": 1},
        ).json()
        raw = created["token"]
        resp = client.post(
            "/v1/asr/transcribe",
            files={"file": ("a.wav", make_wav(0.2), "audio/wav")},
            headers={"X-API-Key": raw},
        )
        assert resp.status_code == 200, resp.text
        store = client.app.state.engine.store
        used = store.token_used(created["id"], current_billing_month())
        assert used == pytest.approx(2.5)


def test_points_limit_enforced_by_billing_rate(tmp_path, monkeypatch):
    """额度 3 点、short 每次 2 点：第一次过（余 1），第二次因不够 2 点... 
    
    注意预占仍按「一次」占位，真实扣点在 commit；这里验证的是 second 调用在
    已用 2 点后，剩余 1 点仍允许一次预占（预占按次数不按点数），但连续两次后
    已用 4 点 > 3 点，第三次预占时 used(4) >= limit(3) 被拒。
    """
    app = _make_app_with_billing(
        tmp_path, monkeypatch,
        {"short_per_call": 2.0, "stream_per_minute": 1.0, "file_per_minute": 1.0},
    )
    with TestClient(app) as client:
        created = client.post(
            "/admin/api/tokens",
            headers={"Authorization": "Bearer billing-admin-token"},
            json={"name": "box", "business": "b", "scopes": ["short"], "monthly_limit": 3,
                  "max_concurrent_stream": 1},
        ).json()
        raw = created["token"]
        first = client.post(
            "/v1/asr/transcribe",
            files={"file": ("a.wav", make_wav(0.2), "audio/wav")},
            headers={"X-API-Key": raw},
        )
        assert first.status_code == 200, first.text
        second = client.post(
            "/v1/asr/transcribe",
            files={"file": ("a.wav", make_wav(0.2), "audio/wav")},
            headers={"X-API-Key": raw},
        )
        assert second.status_code == 200, second.text
        store = client.app.state.engine.store
        used = store.token_used(created["id"], current_billing_month())
        assert used == pytest.approx(4.0)
        third = client.post(
            "/v1/asr/transcribe",
            files={"file": ("a.wav", make_wav(0.2), "audio/wav")},
            headers={"X-API-Key": raw},
        )
        body = third.json()
        assert body["error"]["code"] == str(ErrorCode.QUOTA_EXCEEDED)
        assert "点" in body["error"]["message"]
