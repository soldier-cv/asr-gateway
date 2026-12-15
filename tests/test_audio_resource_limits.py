"""离线：真实 HTTP/MCP 入口、SDK 请求对象与双向转发，厂商均使用桩。"""
import asyncio
import base64
import threading
import weakref
from types import SimpleNamespace

import pytest
from starlette.testclient import TestClient

from asr_gateway import uploads
from asr_gateway.app import create_app
from asr_gateway.config import Settings
from asr_gateway.errors import ConcurrentLimit, ProviderTimeout
from asr_gateway.providers.base import AudioInput
from asr_gateway.providers.tencent import TencentProvider
from support import FAKES, TEST_API_KEY, FakeWebSocket, build_engine, make_wav, parse_specs, run, tenant_provider, write_config


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setenv("ASR_GATEWAY_API_KEY", TEST_API_KEY)
    monkeypatch.setenv("ASR_GATEWAY_MCP_API_KEY", TEST_API_KEY)
    cfg = write_config(tmp_path / "providers.yaml", providers=[tenant_provider("unit")],
                       settings={"max_upload_mb": 4096 / 2**20, "reconcile": {"enabled": False}})
    app = create_app(config_path=cfg, db_path=tmp_path / "usage.db", secrets_dir=tmp_path, start_reconciler=False)
    with TestClient(app, headers={"X-API-Key": TEST_API_KEY}) as cli:
        yield cli


def test_http_size_budget_and_recovery(client):
    data = make_wav(0.05)
    for path in ("/v1/asr/transcribe", "/v1/asr/file"):
        r = client.post(path, files={"file": ("too.wav", b"0" * 4097)})
        assert r.status_code == 400 and r.json()["error"]["code"] == "BAD_REQUEST"
    assert FAKES["unit"].calls == 0
    with uploads.upload_slot(4096, 4096 + 65536):
        r = client.post("/v1/asr/file", files={"file": ("ok.wav", data)})
        assert r.status_code == 429 and r.json()["error"]["code"] == "CONCURRENT_LIMIT"
    assert client.post("/v1/asr/file", files={"file": ("ok.wav", data)}).status_code == 200
    assert uploads._inflight == 0


def test_actual_body_limit_without_length(client):
    r = client.post("/v1/asr/file", headers={"Content-Type": "application/json"},
                    content=iter([b" " * 40000, b" " * 40000]))
    assert r.status_code == 400 and r.json()["error"]["code"] == "BAD_REQUEST"
    assert FAKES["unit"].calls == 0 and uploads._inflight == 0


def test_mcp_shared_upload_budget(tmp_path, client, monkeypatch):
    from asr_gateway import mcp

    monkeypatch.setattr(mcp, "get_engine", lambda: client.app.state.engine)
    p = tmp_path / "test.wav"
    p.write_bytes(b"0" * 4097)
    for fn in (mcp.asr_transcribe, mcp.asr_transcribe_file):
        assert run(fn(path=str(p)))["error"]["code"] == "BAD_REQUEST"
    p.write_bytes(make_wav(0.05))
    with uploads.upload_slot(4096, 4096 + 65536):
        assert run(mcp.asr_transcribe(path=str(p)))["error"]["code"] == "CONCURRENT_LIMIT"
    assert run(mcp.asr_transcribe(path=str(p)))["ok"]
    assert uploads._inflight == 0


def test_cancelled_worker_still_holds_memory():
    async def scenario():
        started, stop = threading.Event(), threading.Event()

        def worker():
            started.set()
            stop.wait(3)

        try:
            with uploads.upload_slot(4096, 4096 + 65536):
                task = asyncio.create_task(uploads.audio_worker(worker))
                assert await asyncio.to_thread(started.wait, 1)
                task.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await task
            with pytest.raises(ConcurrentLimit), uploads.upload_slot(4096):
                pass
        finally:
            stop.set()

    run(scenario())
    assert uploads._inflight == 0


@pytest.fixture
def provider(tmp_path):
    cfg = write_config(tmp_path / "providers.yaml", providers=[tenant_provider("unit")])
    return TencentProvider(parse_specs(cfg)[0], Settings())


def test_tencent_file_drops_encoded_request_before_polling(provider, monkeypatch):
    requests = []
    audio = AudioInput(data=b"audio", format="wav")

    async def sdk(req, action, *, timeout):
        assert 0 < timeout <= 1
        if action == "CreateRecTask":
            assert req.Data == base64.b64encode(audio.data).decode()
            assert req.DataLen == 5
            requests.append(weakref.ref(req))
            return SimpleNamespace(Data=SimpleNamespace(TaskId=123))
        assert req.TaskId == 123 and requests[0]() is None
        return SimpleNamespace(Data=SimpleNamespace(Status=2, Result="ok"))

    monkeypatch.setattr(provider, "_call", sdk)
    assert run(provider.transcribe_file(audio, timeout=1)).text == "ok"


@pytest.mark.parametrize("blocked", ["CreateRecTask", "DescribeTaskStatus"])
def test_tencent_total_deadline_includes_create_and_poll(provider, monkeypatch, blocked):
    async def sdk(req, action, *, timeout):
        if action == blocked:
            await asyncio.sleep(1)
        return SimpleNamespace(Data=SimpleNamespace(TaskId=1, Status=2))

    monkeypatch.setattr(provider, "_call", sdk)
    with pytest.raises(ProviderTimeout):
        run(provider.transcribe_file(AudioInput(url="https://example.invalid/unit"), timeout=0.05))


@pytest.mark.parametrize("stop", ["disconnect", "cancel", "idle"])
def test_stream_shutdown_without_final_or_orphans(tmp_path, stop):
    engine = build_engine(tmp_path, providers=[tenant_provider("unit")],
                          settings={"stream_idle_timeout_seconds": 0.05}, secrets_dir=tmp_path)

    class Client(FakeWebSocket):
        async def receive(self):
            if not self._incoming and stop == "idle":
                await asyncio.Event().wait()
            return await super().receive()

    frames = [{"type": "websocket.receive", "text": '{"type":"start"}'},
              {"type": "websocket.receive", "bytes": b"00" * 1600}]
    if stop == "cancel":
        frames.append({"type": "websocket.receive", "text": '{"type":"cancel"}'})
    ws = Client(frames)

    async def scenario():
        await asyncio.wait_for(engine.service.stream(ws), timeout=1)
        assert not any(t.get_name().startswith("asr-ws-") for t in asyncio.all_tasks())

    run(scenario())
    assert ws.closed and ws.sent[0]["type"] == "ready"
    assert all(event["type"] != "final" for event in ws.sent)
    if stop == "idle":
        assert ws.sent[-1]["error"]["code"] == "PROVIDER_TIMEOUT"
    assert engine.quota.remaining(engine.snapshot().find("unit"), "stream").inflight_base == 0


@pytest.mark.parametrize("phase", ["authorize", "commit"])
def test_cancel_mid_permit_transaction_waits_then_releases(phase):
    from asr_gateway.permits import commit_permit, permit_scope

    order = []
    started, resume = threading.Event(), threading.Event()

    def block(name):
        if phase == name:
            started.set()
            resume.wait(3)
        order.append(name)

    def authorize():
        block("authorize")
        return SimpleNamespace(commit=lambda **kw: block("commit"),
                               release=lambda: order.append("release"),
                               release_stream=lambda: order.append("release_stream"))

    async def use():
        async with permit_scope(authorize) as permit:
            await commit_permit(permit, 1)

    async def scenario():
        task = asyncio.create_task(use())
        try:
            assert await asyncio.to_thread(started.wait, 1)
            for _ in range(2):
                task.cancel()
                await asyncio.sleep(0)
            assert "release" not in order and not task.done()
        finally:
            resume.set()
        with pytest.raises(asyncio.CancelledError):
            await task

    run(scenario())
    assert order == ["authorize"] + (["commit"] if phase == "commit" else []) + ["release", "release_stream"]



def test_http_validation_failure_also_releases_permit(client):
    engine = client.app.state.engine
    before = engine.store.reservation_totals()
    r = client.post("/v1/asr/transcribe", data={"language": "zh"})
    assert r.status_code == 400
    assert engine.store.reservation_totals() == before
