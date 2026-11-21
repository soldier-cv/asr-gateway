"""提供商密钥内联配置：页面直填 SecretId/SecretKey/AppId，存库并原样回显。

配置真相源统一在页面：secrets 是内联对象，db 层 JSON 序列化，
resolve_secrets 识别对象；旧的 env / 文件路径引用继续兼容。
"""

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


def test_inline_secrets_roundtrip_via_config_api(tmp_path, monkeypatch):
    """PUT config 存内联密钥对象，GET config 原样回显；引擎据此能构造可用 provider。"""
    app = _make_app(tmp_path, monkeypatch)
    with TestClient(app) as client:
        cookies = admin_cookies(client)
        cfg = client.get("/admin/api/config", cookies=cookies).json()
        settings = cfg["settings"]
        providers = cfg["providers"]
        assert providers and "secrets" in providers[0]
        inline = {"SECRET_ID": "AKID-inline", "SECRET_KEY": "secret-inline", "APP_ID": "1300000000"}
        providers[0]["secrets"] = inline
        resp = client.put("/admin/api/config", cookies=cookies, json={"settings": settings, "providers": providers})
        assert resp.status_code == 200, resp.text
        # 回显必须为内联对象，不是字符串引用
        back = client.get("/admin/api/config", cookies=cookies).json()["providers"][0]["secrets"]
        assert back == inline
        # 引擎里的 spec 也解析出了密钥
        spec = client.app.state.engine.config.snapshot().find("tencent-acc1")
        assert spec is not None
        assert spec.secrets["SECRET_ID"] == "AKID-inline"
        assert spec.secrets["SECRET_KEY"] == "secret-inline"
