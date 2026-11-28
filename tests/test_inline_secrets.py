"""提供商密钥内联配置：页面直填密钥落库、脱敏回显、留空保留原值，同时兼容 env/文件引用。"""

from __future__ import annotations

from pathlib import Path

import pytest
from starlette.testclient import TestClient

from asr_gateway.config import resolve_secrets
from support import FAKE_ENV, admin_cookies, configure_test_admin, tenant_provider, write_config


def test_resolve_secrets_inline_mapping():
    inline = {"SECRET_ID": "AKID123", "SECRET_KEY": "key456", "APP_ID": "1300000000"}
    assert resolve_secrets(inline, base_dir=Path("/tmp"), env={}) == inline
    # 空值被过滤
    assert resolve_secrets({"SECRET_ID": "AKID123", "SECRET_KEY": ""}, base_dir=Path("/tmp"), env={}) == {"SECRET_ID": "AKID123"}


def test_resolve_secrets_env_respects_provider_type():
    env = {
        "TENCENT_SECRET_ID": "tc-id",
        "TENCENT_SECRET_KEY": "tc-key",
        "BAIDU_APP_ID": "105000001",
        "BAIDU_API_KEY": "bd-ak",
        "BAIDU_SECRET_KEY": "bd-sk",
    }
    assert resolve_secrets("env", base_dir=Path("/tmp"), env=env, provider_type="tencent") == {
        "SECRET_ID": "tc-id",
        "SECRET_KEY": "tc-key",
    }
    assert resolve_secrets("env", base_dir=Path("/tmp"), env=env, provider_type="baidu") == {
        "APP_ID": "105000001",
        "API_KEY": "bd-ak",
        "SECRET_KEY": "bd-sk",
    }


def _make_app(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    from asr_gateway.app import create_app

    monkeypatch.setattr("asr_gateway.engine.load_dotenv", lambda *a, **k: {})
    monkeypatch.setenv("ASR_GATEWAY_API_KEY", "")
    monkeypatch.setenv("ASR_GATEWAY_TOKEN_ENV", "test")
    configure_test_admin(monkeypatch)
    for k, v in FAKE_ENV.items():
        monkeypatch.setenv(k, v)
    cfg = write_config(
        tmp_path / "providers.yaml",
        providers=[tenant_provider("tencent-acc1", priority=10)],
        settings={"reconcile": {"enabled": False}, "on_quota_exhausted": "failover"},
    )
    return create_app(
        config_path=cfg,
        db_path=tmp_path / "inline.db",
        start_reconciler=False,
        admin_token_path=tmp_path / "admin_token",
    )


def test_inline_secrets_masked_on_read_and_preserved_on_blank_update(tmp_path, monkeypatch):
    """内联密钥保存后，GET 响应不回传明文 SECRET_KEY；编辑留空 SECRET_KEY 时保留原值。"""
    app = _make_app(tmp_path, monkeypatch)
    with TestClient(app) as client:
        cookies = admin_cookies(client)
        cfg = client.get("/admin/api/config", cookies=cookies).json()
        settings = cfg["settings"]
        providers = cfg["providers"]
        assert providers and providers[0]["secrets_mode"] == "env"

        inline = {"SECRET_ID": "AKID-inline", "SECRET_KEY": "secret-inline", "APP_ID": "1300000000"}
        providers[0]["secrets"] = inline
        resp = client.put("/admin/api/config", cookies=cookies, json={"settings": settings, "providers": providers})
        assert resp.status_code == 200, resp.text

        # GET 回显：SECRET_KEY 必须脱敏为空，但标明已配置字段与 inline 模式
        back_provider = client.get("/admin/api/config", cookies=cookies).json()["providers"][0]
        assert back_provider["secrets_mode"] == "inline"
        assert set(back_provider["secrets_configured"]) == {"SECRET_ID", "SECRET_KEY", "APP_ID"}
        # 所有鉴权凭证（含腾讯 SECRET_ID）都脱敏，APP_ID 不是密钥可回显。
        assert back_provider["secrets"]["SECRET_ID"] == ""
        assert back_provider["secrets"]["APP_ID"] == "1300000000"
        assert back_provider["secrets"]["SECRET_KEY"] == ""
        assert "AKID-inline" not in str(back_provider)
        assert "secret-inline" not in str(back_provider)

        # 引擎内部已解析出真实密钥
        spec = client.app.state.engine.config.snapshot().find("tencent-acc1")
        assert spec is not None
        assert spec.secrets["SECRET_ID"] == "AKID-inline"
        assert spec.secrets["SECRET_KEY"] == "secret-inline"

        # 仅修改 priority 并以脱敏后的 SECRET_KEY="" 提交：原有 SECRET_KEY 自动保留
        back_provider["priority"] = 5
        upd = client.put("/admin/api/providers/tencent-acc1", cookies=cookies, json=back_provider)
        assert upd.status_code == 200, upd.text
        spec2 = client.app.state.engine.config.snapshot().find("tencent-acc1")
        assert spec2 is not None
        assert spec2.priority == 5
        assert spec2.secrets["SECRET_KEY"] == "secret-inline"
