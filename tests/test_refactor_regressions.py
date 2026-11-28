"""本轮全量重构的回归测试：双平面严格隔离、适配器生命周期修复、细粒度配置与审计分页。"""

from __future__ import annotations

import asyncio
from pathlib import Path

import httpx
import pytest
from starlette.testclient import TestClient

from asr_gateway.config import ConfigError, ProviderSpec, QuotaSpec, Settings, parse_config_data
from asr_gateway.errors import ErrorCode, ProviderError
from asr_gateway.providers.baidu import BaiduProvider
from asr_gateway.providers.base import StreamConfig
from asr_gateway.providers.local import LocalProvider
from support import (
    FAKE_ENV,
    TEST_ADMIN_PASSWORD,
    TEST_ADMIN_USER,
    admin_cookies,
    configure_test_admin,
    make_wav,
    tenant_provider,
    write_config,
)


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
        providers=[
            tenant_provider("tencent-acc1", priority=10),
        ],
        settings={"reconcile": {"enabled": False}, "on_quota_exhausted": "failover"},
    )
    return create_app(
        config_path=cfg,
        db_path=tmp_path / "refactor.db",
        start_reconciler=False,
    )


def test_strict_dual_plane_auth_isolation(tmp_path, monkeypatch):
    """管理面会话与数据面/MCP 令牌完全不互通：互相访问对方接口必被拒绝。"""
    app = _make_app(tmp_path, monkeypatch)
    with TestClient(app) as client:
        cookies = admin_cookies(client)
        created = client.post(
            "/admin/api/tokens",
            cookies=cookies,
            json={
                "name": "agent-bot",
                "business": "biz-a",
                "scopes": ["short", "file", "stream"],
                "monthly_limit": 100,
                "max_concurrent_stream": 2,
            },
        )
        assert created.status_code == 201
        agent_key = created.json()["token"]

        # 1) 管理员 Cookie 不能访问任何数据面接口（/usage、/v1/asr/*）
        assert client.get("/usage", cookies=cookies).status_code == 401
        assert client.post(
            "/v1/asr/transcribe",
            cookies=cookies,
            files={"file": ("a.wav", make_wav(0.2), "audio/wav")},
        ).status_code == 401
        assert client.post(
            "/v1/asr/file",
            cookies=cookies,
            json={"url": "https://example.com/a.wav"},
        ).status_code == 401

        # 2) Agent 令牌不能访问任何管理面接口（含新增细粒度接口与 /admin/api/me、/admin/api/usage），一律 403
        admin_endpoints = [
            ("GET", "/admin/api/me", None),
            ("GET", "/admin/api/usage", None),
            ("GET", "/admin/api/usage/calls", None),
            ("GET", "/admin/api/config", None),
            ("PATCH", "/admin/api/settings", {"settings": {"short_max_seconds": 30}}),
            ("POST", "/admin/api/config/reload", None),
            ("PATCH", "/admin/api/providers/tencent-acc1/enabled", {"enabled": False}),
            ("DELETE", "/admin/api/providers/tencent-acc1", None),
            ("GET", "/admin/api/audit", None),
        ]
        for method, path, payload in admin_endpoints:
            kwargs = {"headers": {"X-API-Key": agent_key}}
            if payload is not None:
                kwargs["json"] = payload
            resp = client.request(method, path, **kwargs)
            assert resp.status_code == 403, (method, path, resp.status_code, resp.text)
            assert resp.json()["error"]["code"] == str(ErrorCode.FORBIDDEN)

        # 3) 数据面 /usage 用 Agent 令牌可正常访问，且只返回自己的明细
        other = client.post(
            "/admin/api/tokens",
            cookies=cookies,
            json={"name": "other-bot", "business": "biz-b", "scopes": ["short"], "monthly_limit": 50, "max_concurrent_stream": 1},
        ).json()
        data_usage = client.get("/usage", headers={"X-API-Key": agent_key})
        assert data_usage.status_code == 200
        assert [t["name"] for t in data_usage.json()["tokens"]] == ["agent-bot"]

        # 4) 管理面 /admin/api/usage 用管理员 Cookie 可看全部令牌
        admin_usage = client.get("/admin/api/usage", cookies=cookies)
        assert admin_usage.status_code == 200
        assert {t["name"] for t in admin_usage.json()["tokens"]} == {"agent-bot", "other-bot"}
        assert other["id"] is not None


def test_async_client_close_sync_does_not_crash():
    """BaiduProvider / LocalProvider 的 close_sync 面对 httpx.AsyncClient 绝不抛 AttributeError。"""
    settings = Settings()
    baidu_spec = ProviderSpec(
        name="bd-1",
        type="baidu",
        enabled=True,
        priority=10,
        weight=1.0,
        capabilities=frozenset({"short"}),
        quota={"short": QuotaSpec(unit="count", monthly=100)},
        secrets={"APP_ID": "105000001", "API_KEY": "ak", "SECRET_KEY": "sk"},
        options={},
    )
    local_spec = ProviderSpec(
        name="lc-1",
        type="local",
        enabled=True,
        priority=100,
        weight=1.0,
        capabilities=frozenset({"short"}),
        quota={"short": QuotaSpec(unit="count", unlimited=True)},
        secrets={},
        options={"base_url": "http://127.0.0.1:8710"},
    )
    bp = BaiduProvider(baidu_spec, settings)
    lp = LocalProvider(local_spec, settings)
    bp._http()
    lp._http()
    assert isinstance(bp._holder._client, httpx.AsyncClient)
    assert isinstance(lp._holder._client, httpx.AsyncClient)
    # 归还借用计数，否则 close_sync 会等待在途请求结束才真正关闭
    bp._holder.release()
    lp._holder.release()

    # 无论在同步环境还是运行中的事件循环内调用，都不应抛出 AttributeError
    bp.close_sync()
    lp.close_sync()
    assert bp._holder._client is None
    assert lp._holder._client is None

    async def inside_loop():
        bp._http()
        lp._http()
        bp._holder.release()
        lp._holder.release()
        bp.close_sync()
        lp.close_sync()
        await asyncio.sleep(0)

    asyncio.run(inside_loop())


def test_local_provider_probe_reflects_connectivity(monkeypatch):
    """LocalProvider.probe 不再恒返回 False，而是按实际连通性反馈。"""
    spec = ProviderSpec(
        name="local-1",
        type="local",
        enabled=True,
        priority=100,
        weight=1.0,
        capabilities=frozenset({"short"}),
        quota={"short": QuotaSpec(unit="count", unlimited=True)},
        secrets={},
        options={"base_url": "http://127.0.0.1:8710"},
    )
    provider = LocalProvider(spec, Settings())

    ok_transport = httpx.MockTransport(lambda req: httpx.Response(200, json={"status": "ok"}))
    monkeypatch.setattr(
        "asr_gateway.net.local_http_client",
        lambda **kwargs: httpx.AsyncClient(transport=ok_transport),
    )
    res_ok = asyncio.run(provider.probe())
    assert res_ok["ok"] is True

    fail_transport = httpx.MockTransport(lambda req: (_ for _ in ()).throw(httpx.ConnectError("refused")))
    monkeypatch.setattr(
        "asr_gateway.net.local_http_client",
        lambda **kwargs: httpx.AsyncClient(transport=fail_transport),
    )
    res_fail = asyncio.run(provider.probe())
    assert res_fail["ok"] is False
    assert "不可达" in res_fail["detail"]


def test_baidu_validation_and_stream_bad_appid():
    """百度不支持 file 能力；非法非数字 APP_ID 会包装成 CONFIG_ERROR 而非裸 ValueError。"""
    with pytest.raises(ConfigError, match="不支持能力"):
        parse_config_data(
            {
                "settings": {},
                "providers": [
                    {
                        "name": "bd-file",
                        "type": "baidu",
                        "enabled": True,
                        "capabilities": ["short", "file"],
                        "quota": {
                            "short": {"unit": "count", "monthly": 100},
                            "file": {"unit": "hour", "monthly": 1},
                        },
                        "secrets": {"APP_ID": "105000001", "API_KEY": "ak", "SECRET_KEY": "sk"},
                    }
                ],
            },
            source_path=Path("providers.yaml"),
            env={},
        )

    bad_spec = ProviderSpec(
        name="bd-bad",
        type="baidu",
        enabled=True,
        priority=10,
        weight=1.0,
        capabilities=frozenset({"stream"}),
        quota={"stream": QuotaSpec(unit="hour", monthly=1)},
        secrets={"APP_ID": "not-a-number", "API_KEY": "ak", "SECRET_KEY": "sk"},
        options={},
    )
    session = BaiduProvider(bad_spec, Settings()).open_stream(StreamConfig())
    with pytest.raises(ProviderError) as excinfo:
        asyncio.run(session.start())
    assert excinfo.value.code == ErrorCode.CONFIG_ERROR
    assert excinfo.value.retryable is False


def test_fine_grained_settings_optimistic_lock_and_provider_crud(tmp_path, monkeypatch):
    """细粒度 PATCH /admin/api/settings 乐观锁 + 单账号 CRUD + 审计分页 + 严格 CSP。"""
    app = _make_app(tmp_path, monkeypatch)
    with TestClient(app) as client:
        cookies = admin_cookies(client)
        cfg = client.get("/admin/api/config", cookies=cookies).json()
        v0 = cfg["config_version"]

        # 1) 乐观锁：版本一致可更新，过期版本返 409
        ok = client.patch(
            "/admin/api/settings",
            cookies=cookies,
            json={"expected_version": v0, "settings": {"short_max_seconds": 45}},
        )
        assert ok.status_code == 200, ok.text
        assert ok.json()["settings"]["short_max_seconds"] == 45
        conflict = client.patch(
            "/admin/api/settings",
            cookies=cookies,
            json={"expected_version": v0, "settings": {"short_max_seconds": 30}},
        )
        assert conflict.status_code == 409
        assert conflict.json()["error"]["code"] == str(ErrorCode.CONFLICT)

        # 2) 单账号 CRUD：新增 local 账号 → 停用 → 编辑 → 删除
        created = client.post(
            "/admin/api/providers",
            cookies=cookies,
            json={
                "name": "local-asr",
                "type": "local",
                "enabled": True,
                "priority": 90,
                "weight": 1,
                "capabilities": ["short"],
                "quota": {"short": {"unit": "count", "unlimited": True}},
                "options": {"base_url": "http://127.0.0.1:8710", "model": "sensevoice"},
            },
        )
        assert created.status_code == 201, created.text
        assert any(p["name"] == "local-asr" for p in created.json()["providers"])

        toggled = client.patch(
            "/admin/api/providers/local-asr/enabled",
            cookies=cookies,
            json={"enabled": False},
        )
        assert toggled.status_code == 200
        assert next(p for p in toggled.json()["providers"] if p["name"] == "local-asr")["enabled"] is False

        deleted = client.delete("/admin/api/providers/local-asr", cookies=cookies)
        assert deleted.status_code == 200
        assert not any(p["name"] == "local-asr" for p in deleted.json()["providers"])

        # 3) 审计分页返回 total 与 offset
        page1 = client.get("/admin/api/audit", cookies=cookies, params={"limit": 2, "offset": 0}).json()
        page2 = client.get("/admin/api/audit", cookies=cookies, params={"limit": 2, "offset": 2}).json()
        assert page1["total"] >= 4
        assert len(page1["items"]) == 2
        assert page1["items"][0]["id"] != page2["items"][0]["id"]

        # 4) CSP 响应头不含 script-src 'unsafe-inline'
        csp = client.get("/").headers.get("content-security-policy", "")
        assert "script-src 'self'" in csp
        assert "script-src 'self' 'unsafe-inline'" not in csp


def test_password_change_revokes_other_sessions_and_persists_must_change(tmp_path, monkeypatch):
    """must_change 在 /auth-status 持久可见，改密后清除 must_change 并踢掉同账号其它会话。"""
    app = _make_app(tmp_path, monkeypatch)
    with TestClient(app) as client:
        store = client.app.state.engine.store
        user = store.get_admin_user(TEST_ADMIN_USER)
        assert user is not None
        store.upsert_admin_user(TEST_ADMIN_USER, user["password_hash"], must_change=True)

        # 建立两个独立会话（清掉 client 默认 cookie 以便分别传参）
        r1 = client.post("/admin/api/login", json={"username": TEST_ADMIN_USER, "password": TEST_ADMIN_PASSWORD})
        assert r1.status_code == 200
        s1 = r1.cookies["asr_admin_session"]
        client.cookies.clear()
        r2 = client.post("/admin/api/login", json={"username": TEST_ADMIN_USER, "password": TEST_ADMIN_PASSWORD})
        assert r2.status_code == 200
        s2 = r2.cookies["asr_admin_session"]
        client.cookies.clear()
        assert s1 != s2

        # 刷新后 /auth-status 依然能拿到 must_change=True
        st = client.get("/auth-status", cookies={"asr_admin_session": s1}).json()
        assert st == {"authed": True, "username": TEST_ADMIN_USER, "must_change": True}

        # 用 s1 改密：s1 保持有效且 must_change=False，s2 立即失效
        changed = client.post(
            "/admin/api/password",
            cookies={"asr_admin_session": s1},
            json={"old_password": TEST_ADMIN_PASSWORD, "new_password": "new-strong-password"},
        )
        assert changed.status_code == 200
        assert client.get("/auth-status", cookies={"asr_admin_session": s1}).json()["must_change"] is False
        assert client.get("/admin/api/me", cookies={"asr_admin_session": s1}).status_code == 200
        assert client.get("/admin/api/me", cookies={"asr_admin_session": s2}).status_code == 401
