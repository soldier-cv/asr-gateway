"""本轮架构审核所修问题的回归测试。

覆盖：配置真相源（S1）、审计归责（M1）、首启设置令牌（M3）、MCP 令牌鉴权（M6）。
"""

from __future__ import annotations

import asyncio
from pathlib import Path

from fastapi.testclient import TestClient

from asr_gateway.app import create_app
from asr_gateway.config import ConfigManager
from asr_gateway.engine import Engine
from asr_gateway.errors import ErrorCode
from support import FAKE_ENV, tenant_provider, write_config


def _config(tmp_path: Path) -> Path:
    return write_config(
        tmp_path / "providers.yaml",
        providers=[tenant_provider("acc1", capabilities=("short",))],
        settings={},
    )


def test_page_config_survives_process_restart(tmp_path: Path) -> None:
    """页面保存的配置不能被镜像里的 providers.yaml 在重启时覆盖（S1）。"""
    cfg = _config(tmp_path)
    db_path = tmp_path / "cfg.db"
    engine = Engine(config_path=cfg, db_path=db_path, env=dict(FAKE_ENV), admin_token_path=tmp_path / "admin_token")
    try:
        assert [p.name for p in engine.snapshot().providers] == ["acc1"]
        assert engine.store.config_source() == "file"

        raw = engine.get_config()
        settings = dict(raw["settings"])
        providers = [dict(p) for p in raw["providers"]]
        providers[0]["name"] = "acc2"
        engine.update_config(settings, providers)
        assert [p.name for p in engine.snapshot().providers] == ["acc2"]
        assert engine.store.config_source() == "page"
    finally:
        import asyncio as _asyncio

        _asyncio.run(engine.aclose())

    # 新建一个 ConfigManager / Engine 模拟进程重启：yaml 里仍是 acc1，
    # 但库里是 page 来源，必须保留 acc2。
    engine2 = Engine(
        config_path=cfg, db_path=db_path, env=dict(FAKE_ENV), admin_token_path=tmp_path / "admin_token"
    )
    try:
        assert [p.name for p in engine2.snapshot().providers] == ["acc2"]
        assert engine2.store.config_source() == "page"
        assert engine2.config.path == cfg
    finally:
        import asyncio as _asyncio

        _asyncio.run(engine2.aclose())


def test_audit_actor_is_admin_username(tmp_path: Path, monkeypatch) -> None:
    """管理操作的审计 actor 必须是真实登录管理员，而不是 system（M1）。"""
    monkeypatch.setattr("asr_gateway.engine.load_dotenv", lambda *a, **k: {})
    monkeypatch.setenv("ASR_GATEWAY_API_KEY", "")
    monkeypatch.setenv("ADMIN_USERNAME", "boss")
    monkeypatch.setenv("ADMIN_PASSWORD", "audit-pass-123")
    for key, value in FAKE_ENV.items():
        monkeypatch.setenv(key, value)
    cfg = _config(tmp_path)
    app = create_app(
        config_path=cfg,
        db_path=tmp_path / "audit.db",
        start_reconciler=False,
        admin_token_path=tmp_path / "admin_token",
    )
    with TestClient(app) as client:
        assert client.post(
            "/admin/api/login", json={"username": "boss", "password": "audit-pass-123"}
        ).status_code == 200
        created = client.post(
            "/admin/api/tokens",
            json={
                "name": "audited",
                "business": "b",
                "scopes": ["short"],
                "monthly_limit": None,
                "max_concurrent_stream": 1,
            },
        )
        assert created.status_code == 201, created.text
        creates = [i for i in client.get("/admin/api/audit").json()["items"] if i["action"] == "token.create"]
        assert creates, "token.create 必须写审计"
        assert creates[0]["actor"] == "boss", creates[0]


def test_setup_requires_one_time_token(tmp_path: Path, monkeypatch) -> None:
    """首启向导必须有一次性令牌，且成功后令牌文件被清除（M3）。"""
    monkeypatch.setattr("asr_gateway.engine.load_dotenv", lambda *a, **k: {})
    monkeypatch.setenv("ASR_GATEWAY_API_KEY", "")
    monkeypatch.delenv("ADMIN_USERNAME", raising=False)
    monkeypatch.delenv("ADMIN_PASSWORD", raising=False)
    monkeypatch.delenv("ASR_SETUP_TOKEN", raising=False)
    for key, value in FAKE_ENV.items():
        monkeypatch.setenv(key, value)
    cfg = _config(tmp_path)
    app = create_app(
        config_path=cfg,
        db_path=tmp_path / "setup.db",
        start_reconciler=False,
        admin_token_path=tmp_path / "admin_token",
    )
    with TestClient(app) as client:
        token_file = tmp_path / "setup_token"
        assert token_file.is_file(), "首启应自动生成设置令牌"
        token = token_file.read_text(encoding="utf-8").strip()
        body = {"username": "boss", "password": "strong-pass-123"}
        assert client.post("/setup", json={**body, "setup_token": "wrong"}).status_code == 401
        assert client.get("/health").json()["needs_setup"] is True
        ok = client.post("/setup", json={**body, "setup_token": token})
        assert ok.status_code == 200, ok.text
        assert not token_file.exists(), "设置成功后令牌应被清除"


def test_session_token_is_hashed_in_db(tmp_path: Path, monkeypatch) -> None:
    """数据库里只存会话 token 的哈希，不存可直接冒用的明文（L2）。"""
    from sqlalchemy import select

    from asr_gateway.orm import AdminSession

    monkeypatch.setattr("asr_gateway.engine.load_dotenv", lambda *a, **k: {})
    monkeypatch.setenv("ASR_GATEWAY_API_KEY", "")
    monkeypatch.setenv("ADMIN_USERNAME", "boss")
    monkeypatch.setenv("ADMIN_PASSWORD", "hash-pass-123")
    for key, value in FAKE_ENV.items():
        monkeypatch.setenv(key, value)
    app = create_app(
        config_path=_config(tmp_path),
        db_path=tmp_path / "hash.db",
        start_reconciler=False,
        admin_token_path=tmp_path / "admin_token",
    )
    with TestClient(app) as client:
        resp = client.post("/admin/api/login", json={"username": "boss", "password": "hash-pass-123"})
        assert resp.status_code == 200
        raw = client.cookies["asr_admin_session"]
        with client.app.state.engine.store._session() as s:
            row = s.execute(select(AdminSession)).scalar_one()
        assert row.token != raw
        assert len(row.token) == 64  # sha256 hex
        assert client.get("/admin/api/me").json()["username"] == "boss"


def test_login_rate_limit(tmp_path: Path, monkeypatch) -> None:
    """连续猜错口令达到阈值后，即使口令正确也被临时拒绝（L2）。"""
    monkeypatch.setattr("asr_gateway.engine.load_dotenv", lambda *a, **k: {})
    monkeypatch.setenv("ASR_GATEWAY_API_KEY", "")
    monkeypatch.setenv("ADMIN_USERNAME", "boss")
    monkeypatch.setenv("ADMIN_PASSWORD", "right-pass-123")
    for key, value in FAKE_ENV.items():
        monkeypatch.setenv(key, value)
    app = create_app(
        config_path=_config(tmp_path),
        db_path=tmp_path / "limit.db",
        start_reconciler=False,
        admin_token_path=tmp_path / "admin_token",
    )
    with TestClient(app) as client:
        for _ in range(5):
            bad = client.post("/admin/api/login", json={"username": "boss", "password": "wrong"})
            assert bad.status_code == 401
        blocked = client.post("/admin/api/login", json={"username": "boss", "password": "right-pass-123"})
        assert blocked.status_code == 401
        assert "分钟" in blocked.json()["error"]["message"]


def test_mcp_tools_require_data_plane_credential(tmp_path: Path, monkeypatch) -> None:
    """MCP 工具必须走令牌鉴权，不能再绕过数据面护栏（M6）。"""
    from asr_gateway import mcp

    cfg = _config(tmp_path)
    engine = Engine(config_path=cfg, db_path=tmp_path / "mcp.db", env=dict(FAKE_ENV), admin_token_path=tmp_path / "admin_token")
    monkeypatch.setattr("asr_gateway.mcp.get_engine", lambda: engine)
    monkeypatch.setenv("ASR_GATEWAY_API_KEY", "")
    monkeypatch.delenv("ASR_GATEWAY_MCP_API_KEY", raising=False)

    try:
        denied = asyncio.run(mcp.asr_get_usage())
        assert denied["ok"] is False
        assert denied["error"]["code"] == str(ErrorCode.UNAUTHORIZED)

        raw = engine.tokens.issue(
            name="mcp", scopes=["short"], business="b", monthly_limit=None, max_concurrent_stream=1
        )["token"]
        monkeypatch.setenv("ASR_GATEWAY_MCP_API_KEY", raw)
        allowed = asyncio.run(mcp.asr_get_usage())
        assert allowed["ok"] is True
    finally:
        asyncio.run(engine.aclose())
