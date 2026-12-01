"""调用流水保留策略回归：自动清理（启动/热重载）、手动清理、当前账期保护与管理面隔离。

当前计费月的 token_usage 是令牌月度额度依据，任何清理路径都必须保留它，
否则等于凭空把已用额度清零。
"""

from __future__ import annotations

from datetime import date, datetime, time as dtime, timedelta
from pathlib import Path

import pytest
from starlette.testclient import TestClient

from asr_gateway.quota import current_billing_month
from support import FAKE_ENV, admin_cookies, configure_test_admin, tenant_provider, write_config


def make_app(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, retention: int | None = None):
    from asr_gateway.app import create_app

    monkeypatch.setattr("asr_gateway.engine.load_dotenv", lambda *a, **k: {})
    monkeypatch.setenv("ASR_GATEWAY_API_KEY", "")
    configure_test_admin(monkeypatch)
    for key, value in FAKE_ENV.items():
        monkeypatch.setenv(key, value)
    settings: dict = {"reconcile": {"enabled": False}, "on_quota_exhausted": "failover"}
    if retention is not None:
        settings["usage_retention_days"] = retention
    cfg = write_config(
        tmp_path / "providers.yaml",
        providers=[tenant_provider("acc1", capabilities=("short",), quota={"short": {"monthly": 100, "unit": "count"}})],
        settings=settings,
    )
    return create_app(config_path=cfg, db_path=tmp_path / "usage.db", start_reconciler=False)


def _issue(client: TestClient) -> dict:
    resp = client.post(
        "/admin/api/tokens",
        cookies=admin_cookies(client),
        json={
            "name": "box", "business": "biz", "scopes": ["short"],
            "monthly_limit": None, "max_concurrent_stream": 1,
        },
    )
    assert resp.status_code == 201, resp.text
    return resp.json()


def _record(store, token_id: int, *, day: date, billing_month: str | None = None, amount: float = 1.0) -> None:
    """写入调用流水，可指定 created_at 与账期（用于构造跨月/超期样本）。"""
    from asr_gateway.orm import TokenUsage

    month = billing_month or f"{day.year:04d}-{day.month:02d}"
    store.add_token_usage(token_id, "short", month, amount)
    with store._session() as s:
        row = s.query(TokenUsage).order_by(TokenUsage.id.desc()).first()
        row.created_at = int(datetime.combine(day, dtime(hour=12)).timestamp())


def _count(store) -> int:
    from asr_gateway.orm import TokenUsage

    with store._session() as s:
        return int(s.query(TokenUsage).count())


def test_purge_keeps_current_billing_month_even_when_old(tmp_path, monkeypatch):
    app = make_app(tmp_path, monkeypatch)
    with TestClient(app) as client:
        store = client.app.state.engine.store
        token_id = _issue(client)["id"]
        old_day = date.today() - timedelta(days=200)
        current = current_billing_month()

        _record(store, token_id, day=old_day, billing_month="2020-01", amount=9.0)  # 历史账期，应删
        _record(store, token_id, day=old_day, billing_month=current, amount=3.0)   # 当前账期，必须留
        _record(store, token_id, day=date.today(), billing_month=current, amount=2.0)
        before_used = store.token_used(token_id, current)

        removed = store.purge_token_usage(
            before=int(datetime.now().timestamp()) - 30 * 86400, keep_month=current
        )
        assert removed == 1
        assert _count(store) == 2
        assert store.token_used(token_id, current) == before_used, "清理不能改变当前月已用额度"


def test_purge_usage_endpoint_admin_only_and_audited(tmp_path, monkeypatch):
    """硬规则：/admin/api/* 数据面凭证 403、未认证 401；新增端点不能破例。"""
    app = make_app(tmp_path, monkeypatch)
    with TestClient(app) as client:
        raw = _issue(client)["token"]

        assert client.delete("/admin/api/usage").status_code == 401
        assert client.delete("/admin/api/usage", headers={"X-API-Key": raw}).status_code == 403
        assert client.delete(
            "/admin/api/usage", headers={"X-API-Key": raw, "Authorization": "Bearer not-a-data-key"}
        ).status_code == 403
        assert client.delete(
            "/admin/api/usage", cookies=admin_cookies(client), params={"retention_days": 0}
        ).status_code == 400

        result = client.delete(
            "/admin/api/usage", cookies=admin_cookies(client), params={"retention_days": 30}
        )
        assert result.status_code == 200, result.text
        assert result.json()["keep_month"] == current_billing_month()
        actions = [
            item["action"]
            for item in client.get("/admin/api/audit", cookies=admin_cookies(client)).json()["items"]
        ]
        assert "usage.purge" in actions


def test_usage_retention_defaults_and_hot_reload(tmp_path, monkeypatch):
    app = make_app(tmp_path, monkeypatch)
    with TestClient(app) as client:
        engine = client.app.state.engine
        store = engine.store
        assert engine.snapshot().settings.usage_retention_days == 90
        config = client.get("/admin/api/config", cookies=admin_cookies(client)).json()
        assert config["settings"]["usage_retention_days"] == 90

        token_id = _issue(client)["id"]
        _record(store, token_id, day=date.today() - timedelta(days=200), billing_month="2020-01")

        # 页面保存把保留天数改小，热重载应立即回收历史流水。
        raw = engine.get_config()
        settings = dict(raw["settings"])
        settings["usage_retention_days"] = 1
        engine.update_config(settings, [dict(p) for p in raw["providers"]])
        assert engine.refresh_config(force=True) is True
        assert engine.snapshot().settings.usage_retention_days == 1
        assert _count(store) == 0

        # 改成 0 后不再自动清理。
        _record(store, token_id, day=date.today() - timedelta(days=200), billing_month="2020-01")
        raw = engine.get_config()
        settings = dict(raw["settings"])
        settings["usage_retention_days"] = 0
        engine.update_config(settings, [dict(p) for p in raw["providers"]])
        engine.refresh_config(force=True)
        assert _count(store) == 1


def test_startup_purges_expired_usage(tmp_path, monkeypatch):
    app = make_app(tmp_path, monkeypatch, retention=1)
    with TestClient(app) as client:
        store = client.app.state.engine.store
        token_id = _issue(client)["id"]
        _record(store, token_id, day=date.today() - timedelta(days=200), billing_month="2020-01")
        assert _count(store) == 1

    # 重建应用：启动时按 retention=1 清理，过期流水必须被回收。
    with TestClient(make_app(tmp_path, monkeypatch, retention=1)) as client:
        assert _count(client.app.state.engine.store) == 0
