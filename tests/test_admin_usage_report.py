"""管理面调用用量报表：维度、时间区间、令牌过滤、管理面隔离。"""

from __future__ import annotations

from datetime import date, datetime, time as dtime, timedelta
from pathlib import Path

import pytest
from starlette.testclient import TestClient

from support import FAKE_ENV, admin_cookies, configure_test_admin, tenant_provider, write_config


def _providers() -> list[dict]:
    quota = {"short": {"monthly": 100, "unit": "count"}, "stream": {"monthly": 5, "unit": "hour"}}
    return [tenant_provider("tencent-acc1", priority=10, capabilities=["short", "stream"], quota=quota)]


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


def _issue(client: TestClient, name: str, business: str) -> dict:
    resp = client.post(
        "/admin/api/tokens",
        cookies=admin_cookies(client),
        json={
            "name": name,
            "scopes": ["short", "stream"],
            "business": business,
            "monthly_limit": None,
            "max_concurrent_stream": 1,
        },
    )
    assert resp.status_code == 201, resp.text
    return resp.json()


def _record(store, token_id: int, capability: str, day: date, amount: float = 1.0) -> None:
    """写入调用流水并把 created_at 挪到指定日期，用于验证时间区间。"""
    from asr_gateway.orm import TokenUsage

    month = f"{day.year:04d}-{day.month:02d}"
    store.add_token_usage(token_id, capability, month, amount)
    with store._session() as s:
        row = s.query(TokenUsage).order_by(TokenUsage.id.desc()).first()
        row.created_at = int(datetime.combine(day, dtime(hour=12)).timestamp())


def test_admin_usage_calls_rejects_data_plane_and_anonymous(tmp_path, monkeypatch):
    app = make_app(tmp_path, monkeypatch)
    with TestClient(app) as client:
        raw = _issue(client, "box", "biz")["token"]
        assert client.get("/admin/api/usage/calls").status_code == 401
        assert client.get("/admin/api/usage/calls", headers={"X-API-Key": raw}).status_code == 403
        assert client.get(
            "/admin/api/usage/calls", headers={"X-API-Key": raw, "Authorization": "Bearer not-a-data-key"}
        ).status_code == 403
        assert client.get("/admin/api/usage/calls", cookies=admin_cookies(client)).status_code == 200


def test_admin_usage_calls_dimensions_range_and_token_filter(tmp_path, monkeypatch):
    app = make_app(tmp_path, monkeypatch)
    with TestClient(app) as client:
        store = client.app.state.engine.store
        alpha = _issue(client, "alpha", "业务甲")
        beta = _issue(client, "beta", "业务乙")
        today = date.today()

        _record(store, alpha["id"], "short", today, 2.0)
        _record(store, alpha["id"], "stream", today, 1.0)
        _record(store, beta["id"], "short", today, 3.0)
        _record(store, alpha["id"], "short", today - timedelta(days=60), 99.0)  # 区间外

        by_token = client.get(
            "/admin/api/usage/calls", cookies=admin_cookies(client), params={"days": 7, "dimension": "token"}
        ).json()
        assert by_token["days"] == 7
        assert len(by_token["series"]) == 7
        assert by_token["total"] == 6
        assert [item["label"] for item in by_token["breakdown"]] == ["alpha", "beta"]
        assert {item["key"] for item in by_token["by_capability"]} == {"short", "stream"}
        assert today.isoformat() in [point["date"] for point in by_token["series"]]

        by_business = client.get(
            "/admin/api/usage/calls", cookies=admin_cookies(client), params={"days": 7, "dimension": "business"}
        ).json()
        assert {item["label"] for item in by_business["breakdown"]} == {"业务甲", "业务乙"}

        one = client.get(
            "/admin/api/usage/calls",
            cookies=admin_cookies(client),
            params={"days": 7, "dimension": "token", "token_id": alpha["id"]},
        ).json()
        assert one["total"] == 3
        assert [item["label"] for item in one["breakdown"]] == ["alpha"]


def test_admin_usage_calls_validates_params(tmp_path, monkeypatch):
    app = make_app(tmp_path, monkeypatch)
    with TestClient(app) as client:
        assert client.get(
            "/admin/api/usage/calls", cookies=admin_cookies(client), params={"days": 0}
        ).status_code == 400
        assert client.get(
            "/admin/api/usage/calls", cookies=admin_cookies(client), params={"dimension": "provider"}
        ).status_code == 400


def test_audit_since_filter(tmp_path, monkeypatch):
    app = make_app(tmp_path, monkeypatch)
    with TestClient(app) as client:
        engine = client.app.state.engine
        now = int(datetime.now().timestamp())
        engine.store.append_audit(actor="u", action="a", outcome="ok", created_at=now - 86400 * 10)
        engine.store.append_audit(actor="u", action="b", outcome="ok", created_at=now)

        cookies = admin_cookies(client)
        # 登录本身会写一条 login 审计，这里只关心手工写入的 a/b 两条。
        all_items = [i for i in client.get("/admin/api/audit", cookies=cookies).json()["items"]
                     if i["action"] in ("a", "b")]
        recent = [i for i in client.get("/admin/api/audit", cookies=cookies, params={"since": now - 3600})
                  .json()["items"] if i["action"] in ("a", "b")]
        assert len(all_items) == 2
        assert [item["action"] for item in recent] == ["b"]
