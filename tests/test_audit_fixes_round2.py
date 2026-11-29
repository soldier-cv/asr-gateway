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


def test_tencent_stream_without_app_id_does_not_break_startup(tmp_path: Path) -> None:
    """勾了 stream 但没填 AppId 只应告警，不能让 short/file 账号把整个网关启动打挂。"""
    import asyncio

    engine = build_engine(
        tmp_path,
        providers=[
            tenant_provider(
                "acc1",
                capabilities=("short", "file", "stream"),
                secrets={"SECRET_ID": "AKIDtest", "SECRET_KEY": "testkey"},
            )
        ],
    )
    try:
        spec = engine.snapshot().find("acc1")
        assert spec is not None
        assert spec.supports("short") and spec.supports("file")
        assert not spec.secrets.get("APP_ID")
    finally:
        asyncio.run(engine.aclose())


def test_provider_crud_optimistic_lock(tmp_path: Path) -> None:
    """细粒度 provider 接口也必须有真正的乐观锁，旧版本号写入必须 409。"""
    from asr_gateway.errors import Conflict

    engine = build_engine(
        tmp_path,
        providers=[tenant_provider("acc1", capabilities=("short",), quota={"short": {"monthly": 5, "unit": "count"}})],
    )
    try:
        version = engine.store.config_version()
        with pytest.raises(Conflict):
            engine.toggle_provider("acc1", False, expected_version=version - 1)
        result = engine.toggle_provider("acc1", False, expected_version=version)
        assert result["config_version"] == version + 1
        assert engine.store.config_version() == version + 1
        spec = engine.snapshot().find("acc1")
        assert spec is not None and not spec.enabled
    finally:
        import asyncio

        asyncio.run(engine.aclose())


def test_token_points_reservation_shared_across_engines(tmp_path: Path) -> None:
    """令牌点数与并发流预占同样跨 Engine 实例共享。"""
    import asyncio

    from support import TEST_API_KEY

    engine1 = build_engine(tmp_path, providers=[])
    engine2 = build_engine(tmp_path, providers=[])
    try:
        engine1.tokens.sync_bootstrap(TEST_API_KEY)
        row1 = engine1.tokens.match(TEST_API_KEY)
        assert row1 is not None
        month = __import__("asr_gateway.quota", fromlist=["current_billing_month"]).current_billing_month()
        assert engine1.store.reservation_amount(engine1.tokens._points_key(row1["id"], month)) == 0.0
        engine1.tokens._reserve(row1, 3.0)
        assert engine2.store.reservation_amount(engine2.tokens._points_key(row1["id"], month)) == 3.0
        engine1.tokens.release_usage(row1["id"], 3.0)
        assert engine2.store.reservation_amount(engine2.tokens._points_key(row1["id"], month)) == 0.0
    finally:
        asyncio.run(engine1.aclose())
        asyncio.run(engine2.aclose())


def test_tencent_sdk_session_closed_on_provider_retire(tmp_path: Path) -> None:
    """热重载/退出时关闭腾讯 SDK 底层 requests.Session，不累积连接。"""
    from asr_gateway.config import Settings
    from asr_gateway.providers.tencent import TencentProvider
    from support import parse_specs, write_config

    cfg = write_config(
        tmp_path / "providers.yaml",
        providers=[tenant_provider("acc1", capabilities=("short",))],
        settings={},
    )
    spec = parse_specs(cfg)[0]
    provider = TencentProvider(spec, Settings())

    class _Session:
        closed = False

        def close(self) -> None:
            self.closed = True

    class _Conn:
        def __init__(self) -> None:
            self._session = _Session()

    class _Request:
        def __init__(self) -> None:
            self.conn = _Conn()

    class _Client:
        def __init__(self) -> None:
            self.request = _Request()

    fake = _Client()
    provider._client = fake
    provider.close_sync()
    assert fake.request.conn._session.closed is True
    assert provider._client is None


def test_reservations_shared_across_engine_instances(tmp_path: Path) -> None:
    """两个 Engine 实例共享同一数据库时，厂商额度与令牌点数预占互相可见。"""
    import asyncio

    engine1 = build_engine(
        tmp_path,
        providers=[tenant_provider("acc1", capabilities=("short",), quota={"short": {"monthly": 5, "unit": "count"}})],
    )
    engine2 = build_engine(
        tmp_path,
        providers=[tenant_provider("acc1", capabilities=("short",), quota={"short": {"monthly": 5, "unit": "count"}})],
    )
    try:
        spec1 = engine1.snapshot().find("acc1")
        spec2 = engine2.snapshot().find("acc1")
        assert spec1 is not None and spec2 is not None
        reservation = asyncio.run(engine1.quota.reserve(spec1, "short", estimate_base=1.0))
        assert reservation is not None
        # 实例 2 必须看到实例 1 的预占，否则多副本会各自放行一份额度。
        assert engine2.quota.remaining(spec2, "short").inflight_base == 1.0
        asyncio.run(engine1.quota.release(reservation))
        assert engine2.quota.remaining(spec2, "short").inflight_base == 0.0
    finally:
        asyncio.run(engine1.aclose())
        asyncio.run(engine2.aclose())


def test_commit_db_failure_does_not_lose_reservation(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """DB 写入失败时预占必须归还，不能标记为已提交后永久漏记用量。"""
    engine = build_engine(
        tmp_path,
        providers=[tenant_provider("acc1", capabilities=("short",), quota={"short": {"monthly": 5, "unit": "count"}})],
    )

    def boom(**kwargs):
        raise RuntimeError("disk full")

    monkeypatch.setattr(engine.store, "release_and_record_usage", lambda **kwargs: boom())
    spec = engine.snapshot().find("acc1")
    assert spec is not None

    import asyncio

    reservation = asyncio.run(engine.quota.reserve(spec, "short", estimate_base=1.0))
    assert reservation is not None
    with pytest.raises(RuntimeError, match="disk full"):
        asyncio.run(engine.quota.commit(reservation, actual_base=1.0))
    assert engine.quota.remaining(spec, "short").inflight_base == 0
    asyncio.run(engine.aclose())
