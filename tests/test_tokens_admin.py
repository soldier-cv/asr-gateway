"""令牌发放、管理面隔离、对抗场景。

数据面只认 tokens 表；管理面只认登录会话 Cookie。两边的错误码分开。
"""

from __future__ import annotations

import hashlib
import json
import subprocess
import threading
import time
from pathlib import Path

import pytest
from starlette.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from asr_gateway.apikeys import hash_api_key, main as apikeys_main
from asr_gateway.errors import ConcurrentLimit, ErrorCode, TokenDisabled
from asr_gateway.providers.base import ProviderError
from asr_gateway.quota import current_billing_month, next_reset_date
from support import (
    FAKE_ENV, FAKES, admin_cookies, behavior, build_engine, configure_test_admin,
    make_wav, run, tenant_provider, write_config,
)

BIZ = "采数盒语音"
START = {"type": "start", "format": "pcm", "sample_rate": 16000, "channels": 1}


def _providers() -> list[dict]:
    quota = {
        "short": {"monthly": 5000, "unit": "count"},
        "stream": {"monthly": 5, "unit": "hour"},
        "file": {"monthly": 5, "unit": "hour"},
    }
    return [
        tenant_provider("tencent-acc1", priority=10, quota=quota),
        tenant_provider("tencent-acc2", priority=20, quota=quota, secrets="env:TENCENT_2"),
    ]


def make_app(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, with_admin: bool = True):
    from asr_gateway.app import create_app

    monkeypatch.setattr("asr_gateway.engine.load_dotenv", lambda *args, **kwargs: {})
    monkeypatch.setenv("ASR_GATEWAY_API_KEY", "")
    monkeypatch.setenv("ASR_GATEWAY_TOKEN_ENV", "test")
    if with_admin:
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
        db_path=tmp_path / "tokens.db",
        start_reconciler=False,
        admin_token_path=tmp_path / "admin_token",
    )


def issue(client: TestClient, **overrides) -> dict:
    body = {
        "name": "box",
        "scopes": ["short", "file", "stream"],
        "business": BIZ,
        "monthly_limit": None,
        "max_concurrent_stream": 1,
    }
    body.update(overrides)
    resp = client.post("/admin/api/tokens", cookies=admin_cookies(client), json=body)
    assert resp.status_code == 201, resp.text
    return resp.json()


def short_call(client: TestClient, raw: str, *, seconds: float = 0.2):
    return client.post(
        "/v1/asr/transcribe",
        files={"file": ("a.wav", make_wav(seconds), "audio/wav")},
        headers={"X-API-Key": raw},
    )


def assert_error(resp, status: int, code: str) -> dict:
    assert resp.status_code == status, resp.text
    body = resp.json()
    assert set(body) == {"error"}
    assert set(body["error"]) == {"code", "message"}
    assert body["error"]["code"] == code
    return body["error"]


def assert_plaintext_absent(store, raw: str) -> None:
    store.checkpoint()
    digest = hash_api_key(raw)
    files = [store.path]
    for suffix in ("-wal", "-shm"):
        extra = Path(str(store.path) + suffix)
        if extra.exists() and extra.stat().st_size:
            files.append(extra)
    blob = b"".join(path.read_bytes() for path in files)
    assert raw.encode("utf-8") not in blob
    assert digest.encode("utf-8") in blob
    for path in files:
        found = subprocess.run(["grep", "-a", "-F", "-q", "--", raw, str(path)], check=False)
        assert found.returncode == 1, path
    hashed = subprocess.run(["grep", "-a", "-F", "-q", "--", digest, str(store.path)], check=False)
    assert hashed.returncode == 0


def _direct_engine(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, admin_token_path: Path | None = None):
    monkeypatch.setenv("ASR_GATEWAY_TOKEN_ENV", "test")
    monkeypatch.setenv("ASR_GATEWAY_API_KEY", "")
    return build_engine(
        tmp_path,
        providers=_providers(),
        settings={"reconcile": {"enabled": False}},
        admin_token_path=admin_token_path or (tmp_path / "admin_token"),
    )


# --------------------------------------------------------------------------- #
# 生命周期
# --------------------------------------------------------------------------- #
def test_issue_revoke_enable_lifecycle(tmp_path, monkeypatch):
    app = make_app(tmp_path, monkeypatch)
    with TestClient(app) as client:
        created = issue(client, name="采数盒", scopes=["short"], monthly_limit=9, max_concurrent_stream=2)
        raw = created["token"]
        assert raw.startswith("asr_test_")
        assert len(raw) > 40
        assert created["key_prefix"] == raw[:8]
        assert "key_hash" not in created
        assert created["scopes"] == ["short"]
        assert created["business"] == BIZ
        assert created["monthly_limit"] == 9
        assert created["max_concurrent_stream"] == 2
        assert created["enabled"] is True
        assert created["last_used_at"] is None

        listed = client.get("/admin/api/tokens", cookies=admin_cookies(client))
        assert listed.status_code == 200
        body = listed.json()
        assert raw not in listed.text
        assert "key_hash" not in body["tokens"][0]
        assert "token" not in body["tokens"][0]
        assert body["tokens"][0]["key_prefix"] == raw[:8]

        stopped = client.patch(
            f"/admin/api/tokens/{created['id']}",
            cookies=admin_cookies(client),
            json={"enabled": False},
        )
        assert stopped.status_code == 200
        assert stopped.json()["enabled"] is False
        assert raw not in stopped.text
        denied = assert_error(short_call(client, raw), 403, str(ErrorCode.TOKEN_DISABLED))
        assert "剩余" in denied["message"] and "重置日" in denied["message"]
        assert FAKES["tencent-acc1"].short_calls == 0

        resumed = client.patch(
            f"/admin/api/tokens/{created['id']}",
            cookies=admin_cookies(client),
            json={"enabled": True, "monthly_limit": 4},
        )
        assert resumed.status_code == 200
        assert resumed.json()["monthly_limit"] == 4
        ok = short_call(client, raw)
        assert ok.status_code == 200, ok.text
        assert ok.json()["text"].startswith("transcript-from-tencent-acc")

        missing = client.delete("/admin/api/tokens/99999", cookies=admin_cookies(client))
        assert_error(missing, 404, str(ErrorCode.NOT_FOUND))
        revoked = client.delete(f"/admin/api/tokens/{created['id']}", cookies=admin_cookies(client))
        assert revoked.status_code == 200
        assert revoked.json() == {"id": created["id"], "revoked": True}
        assert_error(short_call(client, raw), 401, str(ErrorCode.UNAUTHORIZED))
        again = client.delete(f"/admin/api/tokens/{created['id']}", cookies=admin_cookies(client))
        assert_error(again, 404, str(ErrorCode.NOT_FOUND))


def test_plaintext_is_not_stored_and_comes_from_secrets(tmp_path, monkeypatch):
    # 只固定令牌生成，不能碰 secrets 模块（会话 token 也用它，会导致重复主键）。
    monkeypatch.setattr("asr_gateway.tokens.generate_token", lambda env="live": "asr_test_" + ("A" * 43))
    app = make_app(tmp_path, monkeypatch)
    with TestClient(app) as client:
        created = issue(client, name="once")
        raw = created["token"]
        assert raw == "asr_test_" + ("A" * 43)
        store = client.app.state.engine.store
        row = store.get_token(created["id"])
        assert row["key_hash"] == hashlib.sha256(raw.encode()).hexdigest()
        assert row["key_hash"] != raw
        assert_plaintext_absent(store, raw)
        listed = client.get("/admin/api/tokens", cookies=admin_cookies(client)).text
        assert raw not in listed
        assert row["key_hash"] not in listed


# --------------------------------------------------------------------------- #
# scope / 月度 / 并发
# --------------------------------------------------------------------------- #
def test_scope_denied_does_not_call_provider(tmp_path, monkeypatch):
    app = make_app(tmp_path, monkeypatch)
    with TestClient(app) as client:
        raw = issue(client, scopes=["short"])["token"]
        file_resp = client.post(
            "/v1/asr/file",
            files={"file": ("a.wav", make_wav(1.2), "audio/wav")},
            headers={"X-API-Key": raw},
        )
        err = assert_error(file_resp, 403, str(ErrorCode.SCOPE_DENIED))
        assert "剩余" in err["message"] and "重置日" in err["message"]
        assert FAKES["tencent-acc1"].file_calls == 0
        assert FAKES["tencent-acc2"].calls == 0
        assert short_call(client, raw).status_code == 200


def test_token_monthly_limit_rejects_then_recovers_next_month(tmp_path, monkeypatch):
    app = make_app(tmp_path, monkeypatch)
    with TestClient(app) as client:
        created = issue(client, monthly_limit=1)
        raw = created["token"]
        assert short_call(client, raw).status_code == 200
        before = FAKES["tencent-acc1"].short_calls + FAKES["tencent-acc2"].short_calls
        blocked = short_call(client, raw)
        err = assert_error(blocked, 429, str(ErrorCode.QUOTA_EXCEEDED))
        assert "剩余" in err["message"] and "重置日" in err["message"]
        assert "不会切换厂商账号" in err["message"]
        assert next_reset_date() in err["message"]
        after = FAKES["tencent-acc1"].short_calls + FAKES["tencent-acc2"].short_calls
        assert after == before

        real_month = current_billing_month()
        monkeypatch.setattr("asr_gateway.quota.current_billing_month", lambda now=None: "2099-01")
        recovered = short_call(client, raw)
        assert recovered.status_code == 200, recovered.text
        store = client.app.state.engine.store
        assert store.token_used(created["id"], real_month) == 1
        assert store.token_used(created["id"], "2099-01") == 1


def test_two_tokens_same_business_do_not_share_quota(tmp_path, monkeypatch):
    app = make_app(tmp_path, monkeypatch)
    with TestClient(app) as client:
        alpha = issue(client, name="alpha", monthly_limit=1)
        beta = issue(client, name="beta", monthly_limit=5)
        assert short_call(client, alpha["token"]).status_code == 200
        blocked = assert_error(short_call(client, alpha["token"]), 429, str(ErrorCode.QUOTA_EXCEEDED))
        assert "剩余" in blocked["message"]
        assert short_call(client, beta["token"]).status_code == 200
        # 管理面全局报表走独立的 /admin/api/usage；数据面 /usage 不接受管理会话 Cookie（双平面严格不互通）
        assert client.get("/usage", cookies=admin_cookies(client)).status_code == 401
        view = client.get("/admin/api/usage", cookies=admin_cookies(client)).json()
        by_name = {item["name"]: item for item in view["tokens"]}
        assert by_name["alpha"]["used"] == 1
        assert by_name["alpha"]["remaining"] == 0
        assert by_name["beta"]["used"] == 1
        assert by_name["beta"]["remaining"] == 4
        biz = {item["business"]: item for item in view["businesses"]}[BIZ]
        assert biz["used"] == 2
        assert biz["token_count"] == 2
        assert biz["limit"] == 6


def test_provider_failure_does_not_consume_token_quota(tmp_path, monkeypatch):
    app = make_app(tmp_path, monkeypatch)
    with TestClient(app) as client:
        created = issue(client, monthly_limit=1)
        behavior("tencent-acc1", failures=[ProviderError("boom", retryable=True)])
        behavior("tencent-acc2", failures=[ProviderError("boom", retryable=True)])
        failed = short_call(client, created["token"])
        assert failed.status_code >= 500
        view = client.get("/admin/api/tokens", cookies=admin_cookies(client)).json()["tokens"]
        assert view[0]["used"] == 0
        assert view[0]["inflight"] == 0
        ok = short_call(client, created["token"])
        assert ok.status_code == 200, ok.text


def test_stream_concurrent_limit_and_release(tmp_path, monkeypatch):
    """一路会话占着槽时，下一轮鉴权直接 CONCURRENT_LIMIT，不再 open_stream。"""
    engine = _direct_engine(tmp_path, monkeypatch)
    created = engine.tokens.issue(
        name="live",
        scopes=["stream"],
        business=BIZ,
        monthly_limit=None,
        max_concurrent_stream=1,
    )

    async def scenario():
        import asyncio

        gate_entered = asyncio.Event()
        gate_release = asyncio.Event()
        behavior("tencent-acc1", stream_start_gate=(gate_entered, gate_release))
        ws = _Fake(
            [
                {"type": "websocket.receive", "text": json.dumps(START)},
                {"type": "websocket.receive", "text": json.dumps({"type": "end"})},
            ]
        )
        task = asyncio.create_task(
            engine.service.stream(ws, authorize=lambda: engine.authorize_call(created["token"], "stream"))
        )
        await asyncio.wait_for(gate_entered.wait(), timeout=3)
        assert FAKES["tencent-acc1"].stream_calls == 1
        with pytest.raises(ConcurrentLimit) as excinfo:
            engine.authorize_call(created["token"], "stream")
        assert excinfo.value.status_code == 429
        assert "重置日" in excinfo.value.message
        assert "剩余" in excinfo.value.message
        assert FAKES["tencent-acc1"].stream_calls == 1
        assert FAKES["tencent-acc2"].stream_calls == 0
        gate_release.set()
        await asyncio.wait_for(task, timeout=3)
        follow = engine.authorize_call(created["token"], "stream")
        follow.release()
        follow.release_stream()

    try:
        run(scenario())
    finally:
        run(engine.aclose())


class _Fake:
    def __init__(self, incoming: list[dict]) -> None:
        self._incoming = list(incoming)
        self.sent: list[dict] = []
        self.closed = False

    async def receive(self) -> dict:
        if self._incoming:
            return self._incoming.pop(0)
        return {"type": "websocket.disconnect"}

    async def send_json(self, payload: dict) -> None:
        self.sent.append(payload)

    async def close(self, code: int = 1000) -> None:
        self.closed = True


def test_ws_policy_failure_after_start_drops_audio(tmp_path, monkeypatch):
    app = make_app(tmp_path, monkeypatch)
    audio = b"\x00\x01" * 64
    with TestClient(app) as client:
        scoped = issue(client, name="short-only", scopes=["short"], max_concurrent_stream=1)
        _assert_ws_rejected(client, scoped["token"], audio, str(ErrorCode.SCOPE_DENIED))

        disabled = issue(client, name="off", scopes=["stream"])
        client.patch(
            f"/admin/api/tokens/{disabled['id']}",
            cookies=admin_cookies(client),
            json={"enabled": False},
        )
        _assert_ws_rejected(client, disabled["token"], audio, str(ErrorCode.TOKEN_DISABLED))

        limited = issue(client, name="zero", scopes=["stream"], monthly_limit=0)
        _assert_ws_rejected(client, limited["token"], audio, str(ErrorCode.QUOTA_EXCEEDED))

        blocked = issue(client, name="noslot", scopes=["stream"], max_concurrent_stream=0)
        _assert_ws_rejected(client, blocked["token"], audio, str(ErrorCode.CONCURRENT_LIMIT))

        assert FAKES["tencent-acc1"].stream_calls == 0
        assert FAKES["tencent-acc2"].stream_calls == 0


def _assert_ws_rejected(client: TestClient, raw: str, audio: bytes, code: str) -> None:
    with client.websocket_connect("/v1/asr/stream", headers={"X-API-Key": raw}) as ws:
        ws.send_json(START)
        ws.send_bytes(audio)
        err = ws.receive_json()
        assert err["type"] == "error"
        assert set(err["error"]) == {"code", "message"}
        assert err["error"]["code"] == code
        assert "剩余" in err["error"]["message"]
        assert "重置日" in err["error"]["message"]
        with pytest.raises(WebSocketDisconnect):
            ws.receive_json()


def test_revoked_key_fails_immediately_on_new_connections(tmp_path, monkeypatch):
    app = make_app(tmp_path, monkeypatch)
    with TestClient(app) as client:
        created = issue(client, scopes=["short", "stream"])
        raw = created["token"]
        assert short_call(client, raw).status_code == 200
        client.delete(f"/admin/api/tokens/{created['id']}", cookies=admin_cookies(client))
        assert_error(short_call(client, raw), 401, str(ErrorCode.UNAUTHORIZED))
        calls = FAKES["tencent-acc1"].calls
        with client.websocket_connect("/v1/asr/stream", headers={"X-API-Key": raw}) as ws:
            denied = ws.receive_json()
            assert denied["error"]["code"] == str(ErrorCode.UNAUTHORIZED)
            with pytest.raises(WebSocketDisconnect):
                ws.receive_json()
        assert FAKES["tencent-acc1"].calls == calls
        assert FAKES["tencent-acc1"].stream_calls == 0


def test_presenting_key_hash_is_rejected(tmp_path, monkeypatch):
    app = make_app(tmp_path, monkeypatch)
    seen: list[tuple[str, str]] = []
    real = __import__("hmac").compare_digest

    def spy(left, right):
        seen.append((left, right))
        return real(left, right)

    monkeypatch.setattr("asr_gateway.tokens.hmac.compare_digest", spy)
    with TestClient(app) as client:
        created = issue(client, scopes=["short"])
        store = client.app.state.engine.store
        digest = store.get_token(created["id"])["key_hash"]
        seen.clear()
        denied = short_call(client, digest)
        assert_error(denied, 401, str(ErrorCode.UNAUTHORIZED))
        assert seen, "比对必须走 hmac.compare_digest"
        assert all(left != digest for left, _right in seen)
        assert any(right == digest for _left, right in seen)
        assert FAKES["tencent-acc1"].short_calls == 0
        assert short_call(client, created["token"]).status_code == 200


# --------------------------------------------------------------------------- #
# 管理面隔离 / last_used / 并发鉴权
# --------------------------------------------------------------------------- #
def test_admin_plane_rejects_agent_keys(tmp_path, monkeypatch):
    app = make_app(tmp_path, monkeypatch)
    with TestClient(app) as client:
        created = issue(client)
        raw = created["token"]
        token_id = created["id"]
        legacy = "asrk_legacy_only_not_a_token"
        # 统一真相源：被停用的令牌仍是 agent 凭证（管理面 403），但数据面 401。
        client.app.state.engine.store.add_api_key("legacy", hash_api_key(legacy))
        client.app.state.engine.store.disable_api_key("legacy")

        for method, path, payload in (
            ("GET", "/admin/api/tokens", None),
            ("POST", "/admin/api/tokens", {"name": "x", "scopes": ["short"], "business": BIZ}),
            ("PATCH", f"/admin/api/tokens/{token_id}", {"enabled": False}),
            ("DELETE", f"/admin/api/tokens/{token_id}", None),
        ):
            kwargs = {"headers": {}}
            if payload is not None:
                kwargs["json"] = payload
            missing = client.request(method, path, **kwargs)
            assert_error(missing, 401, str(ErrorCode.UNAUTHORIZED))
            assert "管理令牌" in missing.json()["error"]["message"]

            random_bearer = client.request(
                method, path, headers={"Authorization": "Bearer not-the-admin"}, **({"json": payload} if payload else {})
            )
            assert random_bearer.status_code == 401

            mixed = {"X-API-Key": raw, "Authorization": "Bearer not-a-data-key"}
            agent = client.request(method, path, headers=mixed, **({"json": payload} if payload else {}))
            err = assert_error(agent, 403, str(ErrorCode.FORBIDDEN))
            assert err["message"] == "agent 令牌不能访问管理接口"

            as_bearer = client.request(
                method,
                path,
                headers={"Authorization": f"Bearer {raw}"},
                **({"json": payload} if payload else {}),
            )
            assert as_bearer.status_code == 403

            legacy_resp = client.request(
                method,
                path,
                headers={"X-API-Key": legacy},
                **({"json": payload} if payload else {}),
            )
            assert legacy_resp.status_code == 403

        assert short_call(client, raw).status_code == 200
        # 被停用的令牌：数据面按 TOKEN_DISABLED 拒绝，管理面仍识别为 agent 凭证 403
        assert_error(short_call(client, legacy), 403, str(ErrorCode.TOKEN_DISABLED))
        assert_error(short_call(client, "not-a-data-key"), 401, str(ErrorCode.UNAUTHORIZED))
        still = client.get("/admin/api/tokens", cookies=admin_cookies(client))
        assert still.status_code == 200
        assert any(item["id"] == token_id and item["enabled"] for item in still.json()["tokens"])


def test_last_used_at_is_async_and_thread_safe(tmp_path, monkeypatch):
    app = make_app(tmp_path, monkeypatch)
    with TestClient(app) as client:
        created = issue(client, monthly_limit=None)
        store = client.app.state.engine.store
        assert store.get_token(created["id"])["last_used_at"] is None
        original = store.touch_tokens

        def slow(items):
            time.sleep(1.5)
            return original(items)

        store.touch_tokens = slow
        started = time.perf_counter()
        ok = short_call(client, created["token"])
        elapsed = time.perf_counter() - started
        assert ok.status_code == 200, ok.text
        assert elapsed < 1.0, elapsed
        client.app.state.engine.tokens.flush_last_used(timeout=4)
        store.touch_tokens = original
        assert store.get_token(created["id"])["last_used_at"] is not None

    engine = _direct_engine(tmp_path / "race", monkeypatch)
    try:
        minted = engine.tokens.issue(
            name="race",
            scopes=["short"],
            business=BIZ,
            monthly_limit=None,
            max_concurrent_stream=1,
        )
        errors: list[BaseException] = []
        barrier = threading.Barrier(10)

        def worker() -> None:
            try:
                barrier.wait(timeout=5)
                permit = engine.authorize_call(minted["token"], "short")
                permit.commit()
                permit.release()
                permit.release_stream()
            except BaseException as exc:  # noqa: BLE001 - 收集到主线程再断言
                errors.append(exc)

        threads = [threading.Thread(target=worker) for _ in range(10)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=8)
        assert not any(thread.is_alive() for thread in threads)
        assert errors == []
        assert engine.store.token_used(minted["id"], current_billing_month()) == 10
        engine.tokens.flush_last_used()
        assert engine.store.get_token(minted["id"])["last_used_at"] is not None
        assert engine.tokens.usage_view()["tokens"][0]["inflight"] == 0
    finally:
        run(engine.aclose())


def test_no_static_admin_token_backdoor(tmp_path, monkeypatch):
    """静态管理令牌已彻底移除：即使 env 配了也不能访问管理接口。"""
    monkeypatch.setenv("ADMIN_TOKEN", "env-admin-wins")
    configure_test_admin(monkeypatch)
    app = make_app(tmp_path, monkeypatch)
    with TestClient(app) as client:
        denied = client.get("/admin/api/tokens", headers={"Authorization": "Bearer env-admin-wins"})
        assert_error(denied, 401, str(ErrorCode.UNAUTHORIZED))
        assert client.get("/admin/api/tokens", cookies=admin_cookies(client)).status_code == 200


def test_cli_prints_plaintext_once(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr("asr_gateway.config.load_dotenv", lambda *args, **kwargs: {})
    monkeypatch.setenv("ASR_GATEWAY_TOKEN_ENV", "test")
    db = tmp_path / "cli.db"
    code = apikeys_main(
        ["create", "--name", "cli-bot", "--business", BIZ, "--monthly-limit", "3", "--db", str(db)]
    )
    assert code == 0
    printed = capsys.readouterr().out
    line = next(item.strip() for item in printed.splitlines() if item.strip().startswith("asr_test_"))
    assert line.startswith("asr_test_")
    assert hash_api_key(line) not in printed
    listed = apikeys_main(["list", "--db", str(db)])
    assert listed == 0
    listing = capsys.readouterr().out
    assert line not in listing
    assert hash_api_key(line) not in listing
    assert "prefix=asr_test" in listing
    assert "monthly_limit=3" in listing
    assert apikeys_main(["disable", "--name", "cli-bot", "--db", str(db)]) == 0
    from asr_gateway.db import Store
    from asr_gateway.tokens import TokenService

    service = TokenService(Store(db))
    try:
        with pytest.raises(TokenDisabled):
            service.authorize(line, "short")
    finally:
        service.close()


def test_console_serves_spa(tmp_path, monkeypatch):
    app = make_app(tmp_path, monkeypatch)
    with TestClient(app) as client:
        root = client.get("/")
        web = client.get("/web")
        assert root.status_code == 200
        assert web.status_code == 200
        assert "text/html" in root.headers["content-type"]
        assert root.text == web.text
        # Vue SPA 入口与构建产物引用（生产镜像由 Dockerfile 注入 web/dist）
        assert '<div id="app"></div>' in root.text
        assert "/assets/" in root.text
        # history 路由：前端任意路径都回同一个 index.html
        for path in ("/dashboard", "/tokens", "/config", "/setup"):
            assert client.get(path).text == root.text
        # 未匹配的 API 路径不返回 HTML
        assert client.get("/admin/api/not-exist").status_code == 404
        assert '<link rel="icon" type="image/svg+xml" href="/logo.svg">' in root.text
        assert '<link rel="icon" href="/logo.ico" sizes="any">' in root.text
        svg = client.get("/logo.svg")
        ico = client.get("/logo.ico")
        assert svg.status_code == 200
        assert svg.headers["content-type"].startswith("image/svg+xml")
        assert svg.content.startswith(b"<svg")
        assert b"<html" not in svg.content.lower()
        assert ico.status_code == 200
        assert ico.headers["content-type"].startswith("image/x-icon")
        assert ico.content[:4] == b"\x00\x00\x01\x00"
        assert not ico.content.lstrip().lower().startswith((b"<", b"<!doctype"))
        assert client.get("/logo.svg", headers={"X-API-Key": "not-a-token"}).status_code == 200
        assert "\u2014" not in root.text and "\u2013" not in root.text and "\u2015" not in root.text
        assert not any(ord(ch) > 0x2600 for ch in root.text if ord(ch) > 0x1F000)
    readme = Path("README.md").read_text(encoding="utf-8")
    assert "令牌与管理面" in readme
    assert "\u2014" not in readme and "\u2013" not in readme


# --------------------------------------------------------------------------- #
# 临时 uvicorn + curl 全链路（假适配器，不占用 8720/8710）
# --------------------------------------------------------------------------- #
def _free_port() -> int:
    import socket

    for _ in range(20):
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            port = sock.getsockname()[1]
        if port not in (8710, 8720):
            return port
    raise RuntimeError("没有可用的本地端口")


def _curl(port: int, args: list[str]) -> tuple[int, str]:
    proc = subprocess.run(
        ["curl", "-sS", "-w", "\nHTTP_STATUS:%{http_code}\n", *args],
        capture_output=True,
        text=True,
        timeout=20,
        check=False,
    )
    text = proc.stdout + (("\n" + proc.stderr) if proc.stderr else "")
    status = 0
    for line in text.splitlines():
        if line.startswith("HTTP_STATUS:"):
            status = int(line.split(":", 1)[1])
    return status, text


def test_curl_issue_call_limit_revoke_chain(tmp_path, monkeypatch):
    import uvicorn

    app = make_app(tmp_path, monkeypatch)
    port = _free_port()
    server = uvicorn.Server(
        uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning", access_log=False)
    )
    thread = threading.Thread(target=server.run, name="token-curl", daemon=True)
    thread.start()
    lines: list[str] = []
    try:
        deadline = time.time() + 15
        while time.time() < deadline and not server.started:
            if not thread.is_alive():
                break
            time.sleep(0.05)
        assert server.started, "临时 uvicorn 没有起来"

        # 管理面没有静态令牌：先用测试管理员登录，拿到会话 Cookie 再传给 curl。
        # 这里用同一个 app 的 TestClient 登录（会话存在 Engine 内存/库中，跨客户端有效）。
        with TestClient(app) as api_client:
            session_cookie = admin_cookies(api_client)
        cookie_header = "Cookie: " + "; ".join(f"{k}={v}" for k, v in session_cookie.items())

        status, text = _curl(
            port,
            [
                "-X",
                "POST",
                f"http://127.0.0.1:{port}/admin/api/tokens",
                "-H",
                cookie_header,
                "-H",
                "Content-Type: application/json",
                "-d",
                json.dumps(
                    {
                        "name": "curl-bot",
                        "scopes": ["short"],
                        "business": BIZ,
                        "monthly_limit": None,
                        "max_concurrent_stream": 1,
                    },
                    ensure_ascii=False,
                ),
            ],
        )
        lines.append("POST /admin/api/tokens\n" + text)
        assert status == 201, text
        created = json.loads(text.split("HTTP_STATUS:", 1)[0])
        raw = created["token"]
        token_id = created["id"]

        wav = tmp_path / "short.wav"
        wav.write_bytes(make_wav(0.3))
        status, text = _curl(
            port,
            [
                "-X",
                "POST",
                f"http://127.0.0.1:{port}/v1/asr/transcribe",
                "-H",
                f"X-API-Key: {raw}",
                "-F",
                f"file=@{wav};type=audio/wav",
            ],
        )
        lines.append("POST /v1/asr/transcribe\n" + text)
        assert status == 200, text
        assert "transcript-from-tencent-acc" in text

        status, text = _curl(
            port,
            [
                "-X",
                "PATCH",
                f"http://127.0.0.1:{port}/admin/api/tokens/{token_id}",
                "-H",
                cookie_header,
                "-H",
                "Content-Type: application/json",
                "-d",
                '{"monthly_limit": 1}',
            ],
        )
        lines.append("PATCH monthly_limit\n" + text)
        assert status == 200, text

        status, text = _curl(
            port,
            [
                "-X",
                "POST",
                f"http://127.0.0.1:{port}/v1/asr/transcribe",
                "-H",
                f"X-API-Key: {raw}",
                "-F",
                f"file=@{wav};type=audio/wav",
            ],
        )
        lines.append("POST over limit\n" + text)
        assert status == 429, text
        assert "QUOTA_EXCEEDED" in text and "剩余" in text and "重置日" in text

        status, text = _curl(
            port,
            [
                f"http://127.0.0.1:{port}/admin/api/tokens",
                "-H",
                f"X-API-Key: {raw}",
                "-H",
                cookie_header,
            ],
        )
        lines.append("GET admin with agent key\n" + text)
        assert status == 403, text

        status, text = _curl(port, [f"http://127.0.0.1:{port}/admin/api/tokens"])
        lines.append("GET admin without token\n" + text)
        assert status == 401, text

        status, text = _curl(
            port,
            [
                "-X",
                "DELETE",
                f"http://127.0.0.1:{port}/admin/api/tokens/{token_id}",
                "-H",
                cookie_header,
            ],
        )
        lines.append("DELETE\n" + text)
        assert status == 200, text

        status, text = _curl(
            port,
            [
                "-X",
                "POST",
                f"http://127.0.0.1:{port}/v1/asr/transcribe",
                "-H",
                f"X-API-Key: {raw}",
                "-F",
                f"file=@{wav};type=audio/wav",
            ],
        )
        lines.append("POST after revoke\n" + text)
        assert status == 401, text

        for path in ("/", "/web"):
            status, text = _curl(port, [f"http://127.0.0.1:{port}{path}"])
            lines.append(f"GET {path}\nHTTP_STATUS:{status}\n" + "\n".join(
                line for line in text.splitlines() if 'id="app"' in line or line.startswith("HTTP_STATUS:")
            ))
            assert status == 200, text
            assert '<div id="app"></div>' in text
    finally:
        server.should_exit = True
        thread.join(10)
        evidence = Path("/tmp/asr-gateway-curl-evidence.txt")
        evidence.write_text("\n\n".join(lines), encoding="utf-8")
    assert not thread.is_alive()


# --------------------------------------------------------------------------- #
# 首启向导：/health 声明 needs_setup，POST /setup 由用户自设管理员
# --------------------------------------------------------------------------- #
def test_first_time_setup_wizard(tmp_path, monkeypatch):
    app = make_app(tmp_path, monkeypatch, with_admin=False)
    with TestClient(app) as client:
        assert client.get("/health").json()["needs_setup"] is True
        assert client.get("/setup").status_code == 200
        assert client.get("/auth-status").json() == {"authed": False, "username": None, "must_change": False}

        setup_token = (tmp_path / "setup_token").read_text(encoding="utf-8").strip()
        assert len(setup_token) >= 20

        bad_token = client.post(
            "/setup", json={"username": "boss", "password": "strong-pass-123", "setup_token": "wrong"}
        )
        assert bad_token.status_code == 401, bad_token.text
        assert client.get("/health").json()["needs_setup"] is True

        bad = client.post(
            "/setup", json={"username": "boss", "password": "short", "setup_token": setup_token}
        )
        assert bad.status_code == 401, bad.text

        resp = client.post(
            "/setup", json={"username": "boss", "password": "strong-pass-123", "setup_token": setup_token}
        )
        assert resp.status_code == 200, resp.text
        assert resp.json()["ok"] is True
        assert resp.json()["username"] == "boss"
        assert "asr_admin_session" in resp.cookies

        # 向导直接下发会话，落地即可进管理面；此后不再 needs_setup
        assert client.get("/auth-status").json() == {"authed": True, "username": "boss", "must_change": False}
        assert client.get("/admin/api/me").json()["username"] == "boss"
        assert client.get("/health").json()["needs_setup"] is False

        # 二次 setup 被拒，且新口令可正常登录
        again = client.post("/setup", json={"username": "evil", "password": "strong-pass-456"})
        assert again.status_code == 401, again.text
        login = client.post("/admin/api/login", json={"username": "boss", "password": "strong-pass-123"})
        assert login.status_code == 200, login.text


def test_env_bootstrap_skips_setup_wizard(tmp_path, monkeypatch):
    """脚本化部署显式配了管理员时，仍沿用启动即创建，不进向导。"""
    monkeypatch.setenv("ADMIN_USERNAME", "envadmin")
    monkeypatch.setenv("ADMIN_PASSWORD", "env-pass-123")
    app = make_app(tmp_path, monkeypatch)
    with TestClient(app) as client:
        assert client.get("/health").json()["needs_setup"] is False
        login = client.post("/admin/api/login", json={"username": "envadmin", "password": "env-pass-123"})
        assert login.status_code == 200, login.text
