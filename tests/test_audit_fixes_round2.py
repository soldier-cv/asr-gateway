"""第二轮全量审计修复的回归测试：隔离、密钥脱敏、额度原子性、配置校验。"""

from __future__ import annotations

from pathlib import Path

import pytest
from starlette.testclient import TestClient

from asr_gateway.config import ConfigError, parse_config_data
from asr_gateway.engine import Engine
from support import (
    FAKE_ENV,
    TEST_ADMIN_PASSWORD,
    TEST_ADMIN_USER,
    build_engine,
    configure_test_admin,
    tenant_provider,
    write_config,
)


def test_admin_login_rejects_data_plane_credential(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """/admin/api/login 与 logout 也不许带数据面令牌（双平面隔离无例外）。"""
    from asr_gateway.app import create_app

    monkeypatch.setattr("asr_gateway.engine.load_dotenv", lambda *a, **k: {})
    monkeypatch.setenv("ASR_GATEWAY_API_KEY", "isolated-test-key")
    configure_test_admin(monkeypatch)
    cfg = write_config(
        tmp_path / "providers.yaml",
        providers=[],
        settings={"reconcile": {"enabled": False}},
    )
    app = create_app(
        config_path=cfg,
        db_path=tmp_path / "isolated.db",
        start_reconciler=False,
        admin_token_path=tmp_path / "admin_token",
    )
    with TestClient(app) as client:
        resp = client.post(
            "/admin/api/login",
            json={"username": TEST_ADMIN_USER, "password": TEST_ADMIN_PASSWORD},
            headers={"X-API-Key": "isolated-test-key"},
        )
        assert resp.status_code == 403, resp.text
        assert resp.json()["error"]["code"] == "FORBIDDEN"
        # 不带数据面凭证仍可正常登录
        assert client.post(
            "/admin/api/login",
            json={"username": TEST_ADMIN_USER, "password": TEST_ADMIN_PASSWORD},
        ).status_code == 200


def test_cloud_provider_cannot_be_unlimited() -> None:
    """只有本地自建 ASR 允许 unlimited，云厂商无限量等于关掉额度护栏。"""
    data = {
        "settings": {},
        "providers": [
            tenant_provider(
                "cloud-acc",
                capabilities=("short",),
                quota={"short": {"monthly": 5, "unit": "count", "unlimited": True}},
            )
        ],
    }
    with pytest.raises(ConfigError, match="unlimited"):
        parse_config_data(data, source_path=Path("providers.yaml"), env=dict(FAKE_ENV))


def test_commit_db_failure_does_not_lose_reservation(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """DB 写入失败时预占必须归还，不能标记为已提交后永久漏记用量。"""
    engine = build_engine(
        tmp_path,
        providers=[tenant_provider("acc1", capabilities=("short",), quota={"short": {"monthly": 5, "unit": "count"}})],
    )

    def boom(**kwargs):
        raise RuntimeError("disk full")

    monkeypatch.setattr(engine.store, "record_usage", boom)
    spec = engine.snapshot().find("acc1")
    assert spec is not None

    import asyncio

    reservation = asyncio.run(engine.quota.reserve(spec, "short", estimate_base=1.0))
    assert reservation is not None
    with pytest.raises(RuntimeError, match="disk full"):
        asyncio.run(engine.quota.commit(reservation, actual_base=1.0))
    assert engine.quota.remaining(spec, "short").inflight_base == 0
    asyncio.run(engine.aclose())
