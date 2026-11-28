"""实时识别（WS）客户端协议测试：把 README 里定义的协议钉成可执行契约。

客户端协议（厂商无关，README「实时识别（WS）客户端协议」有完整定义）：
    客户端 → 网关：
        1. 首帧必须是 JSON 文本帧 {"type":"start","format","sample_rate","channels","language"}
        2. 之后是二进制音频帧（原始 PCM，时长 = 字节数 / (rate*channels*2)）
        3. 结束时发 {"type":"end"}（或 {"type":"cancel"} 直接终止）
    网关 → 客户端：
        * {"type":"ready","provider","provider_type"}  —— 已选定账号
        * {"type":"partial","text","index"}             —— 非稳态结果
        * {"type":"segment","text","index",...}         —— 稳态句子
        * {"type":"final","text","provider","duration_seconds"}
        * {"type":"error","error":{"code","message"}}

本文件用假 WebSocket + 假适配器驱动真实 ``ASRService.stream``，不启动 uvicorn、不触网。
"""

from __future__ import annotations

import json

import pytest

from asr_gateway.errors import ErrorCode
from asr_gateway.providers.base import StreamEvent, StreamEventType
from asr_gateway.quota import current_billing_month
from support import FAKES, FakeWebSocket, behavior, build_engine, run, tenant_provider

STREAM_ONLY = ("stream",)
QUOTA = {"stream": {"monthly": 5, "unit": "hour"}}


def _frame_text(payload: dict) -> dict:
    return {"type": "websocket.receive", "text": json.dumps(payload)}


def _frame_bytes(chunk: bytes) -> dict:
    return {"type": "websocket.receive", "bytes": chunk}


def test_stream_happy_path(tmp_path):
    engine = build_engine(
        tmp_path,
        providers=[tenant_provider("tencent-acc1", priority=10, capabilities=STREAM_ONLY, quota=QUOTA)],
    )
    pcm = b"\x00\x00" * 16000  # 16k/16bit/mono = 1.0 秒
    behavior(
        "tencent-acc1",
        text="你好世界",
        stream_events=[
            StreamEvent(type=StreamEventType.PARTIAL, text="你好", index=0),
            StreamEvent(type=StreamEventType.SEGMENT, text="你好世界", index=0, start_ms=0, end_ms=1000),
        ],
        stream_final_text="你好世界",
    )
    ws = FakeWebSocket(
        [
            _frame_text({"type": "start", "format": "pcm", "sample_rate": 16000, "channels": 1, "language": "zh"}),
            _frame_bytes(pcm),
            _frame_text({"type": "end"}),
        ]
    )

    run(engine.service.stream(ws))

    types = [m["type"] for m in ws.sent]
    assert types[0] == "ready"
    assert ws.sent[0]["provider"] == "tencent-acc1"
    assert ws.sent[0]["provider_type"] == "tencent"
    assert "partial" in types and "segment" in types
    assert types[-1] == "final"
    final = ws.sent[-1]
    assert final["text"] == "你好世界"
    assert final["provider"] == "tencent-acc1"
    assert final["duration_seconds"] == pytest.approx(1.0, abs=0.01)
    assert ws.closed is True
    assert FAKES["tencent-acc1"].stream_calls == 1

    # 计量：按发送的 PCM 字节数折算秒数入库
    used = engine.store.usage_for("tencent-acc1", "stream", current_billing_month())
    assert used == pytest.approx(1.0, abs=0.01)


def test_stream_first_frame_must_be_start(tmp_path):
    engine = build_engine(
        tmp_path,
        providers=[tenant_provider("tencent-acc1", capabilities=STREAM_ONLY, quota=QUOTA)],
    )
    ws = FakeWebSocket([_frame_text({"type": "audio"})])
    run(engine.service.stream(ws))
    assert ws.sent[-1]["type"] == "error"
    assert ws.sent[-1]["error"]["code"] == str(ErrorCode.BAD_REQUEST)
    assert ws.closed is True


def test_stream_invalid_json_first_frame(tmp_path):
    engine = build_engine(
        tmp_path,
        providers=[tenant_provider("tencent-acc1", capabilities=STREAM_ONLY, quota=QUOTA)],
    )
    ws = FakeWebSocket([{"type": "websocket.receive", "text": "not-json"}])
    run(engine.service.stream(ws))
    assert ws.sent[-1]["error"]["code"] == str(ErrorCode.BAD_REQUEST)
    assert "JSON" in ws.sent[-1]["error"]["message"]


def test_stream_without_stream_capable_account(tmp_path):
    """能力协商：池里只有 short 账号 → 直接报 PROVIDER_UNAVAILABLE，不硬凑降级实现。"""
    engine = build_engine(
        tmp_path,
        providers=[
            tenant_provider("tencent-acc1", capabilities=("short",), quota={"short": {"monthly": 5, "unit": "count"}})
        ],
    )
    ws = FakeWebSocket([_frame_text({"type": "start"})])
    run(engine.service.stream(ws))
    assert ws.sent[-1]["type"] == "error"
    assert ws.sent[-1]["error"]["code"] == str(ErrorCode.PROVIDER_UNAVAILABLE)


def test_stream_quota_exhausted(tmp_path):
    engine = build_engine(
        tmp_path,
        providers=[
            tenant_provider("tencent-acc1", capabilities=STREAM_ONLY, quota={"stream": {"monthly": 1, "unit": "second"}})
        ],
    )
    pcm = b"\x00\x00" * 16000

    async def used_up():
        ws = FakeWebSocket(
            [
                _frame_text({"type": "start", "sample_rate": 16000}),
                _frame_bytes(pcm),
                _frame_text({"type": "end"}),
            ]
        )
        await engine.service.stream(ws)
        return ws

    run(used_up())
    assert FAKES["tencent-acc1"].stream_calls == 1

    ws2 = FakeWebSocket([_frame_text({"type": "start"})])
    run(engine.service.stream(ws2))
    assert ws2.sent[0]["type"] == "error"
    assert ws2.sent[0]["error"]["code"] == str(ErrorCode.QUOTA_EXCEEDED)
    assert FAKES["tencent-acc1"].stream_calls == 1, "额度用尽后不得再连厂商"


def test_stream_failover_to_next_account_on_connect_error(tmp_path):
    from asr_gateway.errors import ProviderError

    engine = build_engine(
        tmp_path,
        providers=[
            tenant_provider("tencent-acc1", priority=10, capabilities=STREAM_ONLY, quota=QUOTA),
            tenant_provider(
                "tencent-acc2", priority=20, capabilities=STREAM_ONLY, quota=QUOTA, secrets="env:TENCENT_2"
            ),
        ],
    )
    behavior("tencent-acc1", stream_start_error=ProviderError("握手失败", retryable=True))
    ws = FakeWebSocket(
        [
            _frame_text({"type": "start", "sample_rate": 16000}),
            _frame_bytes(b"\x00\x00" * 1600),
            _frame_text({"type": "end"}),
        ]
    )
    run(engine.service.stream(ws))
    assert ws.sent[0]["type"] == "ready"
    assert ws.sent[0]["provider"] == "tencent-acc2"
    assert ws.sent[-1]["type"] == "final"


def test_stream_non_provider_error_releases_quota_reservation(tmp_path):
    """非 ProviderError（如 WS 断连）不能让厂商额度预占永久泄漏（M2）。"""
    engine = build_engine(
        tmp_path,
        providers=[tenant_provider("tencent-acc1", capabilities=STREAM_ONLY, quota=QUOTA)],
    )
    behavior("tencent-acc1", stream_start_error=RuntimeError("连接被重置"))
    ws = FakeWebSocket([_frame_text({"type": "start"})])
    run(engine.service.stream(ws))
    assert ws.sent[-1]["type"] == "error"
    spec = engine.snapshot().find("tencent-acc1")
    assert spec is not None
    assert engine.quota.remaining(spec, "stream").inflight_base == 0


def test_stream_all_accounts_unavailable(tmp_path):
    from asr_gateway.errors import ProviderError

    engine = build_engine(
        tmp_path,
        providers=[tenant_provider("tencent-acc1", capabilities=STREAM_ONLY, quota=QUOTA)],
    )
    behavior("tencent-acc1", stream_start_error=ProviderError("连不上", retryable=True))
    ws = FakeWebSocket([_frame_text({"type": "start"})])
    run(engine.service.stream(ws))
    assert ws.sent[-1]["type"] == "error"
    assert ws.sent[-1]["error"]["code"] == str(ErrorCode.PROVIDER_UNAVAILABLE)


def _gateway_app(tmp_path, monkeypatch, providers):
    """用临时配置拉起真实 ASGI 应用。假适配器由 conftest 注入，不出网。"""
    from asr_gateway.app import create_app
    from support import FAKE_ENV, TEST_API_KEY, write_config

    monkeypatch.setattr("asr_gateway.engine.load_dotenv", lambda *args, **kwargs: {})
    monkeypatch.setenv("ASR_GATEWAY_API_KEY", TEST_API_KEY)
    for key, value in FAKE_ENV.items():
        monkeypatch.setenv(key, value)
    cfg = write_config(
        tmp_path / "providers.yaml",
        providers=providers,
        settings={"reconcile": {"enabled": False}},
    )
    return create_app(config_path=cfg, db_path=tmp_path / "stream.db", start_reconciler=False)


def test_ws_route_session_protocol(tmp_path, monkeypatch):
    """真实 WS /v1/asr/stream：start → 二进制帧 → end，服务端回 ready/segment/final。"""
    from starlette.testclient import TestClient

    from asr_gateway.providers.base import StreamEvent, StreamEventType
    from support import TEST_API_KEY, behavior, tenant_provider

    app = _gateway_app(
        tmp_path,
        monkeypatch,
        [tenant_provider("tencent-acc1", capabilities=STREAM_ONLY, quota=QUOTA)],
    )
    pcm = b"\x00\x00" * 16000  # 1 秒
    with TestClient(app) as client:
        behavior(
            "tencent-acc1",
            text="你好世界",
            stream_final_text="你好世界",
            stream_events=[
                StreamEvent(type=StreamEventType.PARTIAL, text="你好", index=0),
                StreamEvent(type=StreamEventType.SEGMENT, text="你好世界", index=0, start_ms=0, end_ms=1000),
            ],
        )
        with client.websocket_connect(
            "/v1/asr/stream", headers={"X-API-Key": TEST_API_KEY}
        ) as ws:
            ws.send_json(
                {"type": "start", "format": "pcm", "sample_rate": 16000, "channels": 1, "language": "zh"}
            )
            ready = ws.receive_json()
            assert ready == {"type": "ready", "provider": "tencent-acc1", "provider_type": "tencent"}
            ws.send_bytes(pcm)
            ws.send_json({"type": "end"})
            seen: list[dict] = [ready]
            final = None
            for _ in range(8):
                message = ws.receive_json()
                seen.append(message)
                if message.get("type") == "final" and "duration_seconds" in message:
                    final = message
                    break
    assert final is not None, seen
    assert final["text"] == "你好世界"
    assert final["provider"] == "tencent-acc1"
    assert final["duration_seconds"] == pytest.approx(1.0, abs=0.05)
    types = [m["type"] for m in seen]
    assert "partial" in types and "segment" in types


def test_ws_route_rejects_missing_key_and_bad_first_frame(tmp_path, monkeypatch):
    """路由层：缺 API Key → UNAUTHORIZED；首帧不是 start → BAD_REQUEST。"""
    from starlette.testclient import TestClient

    from support import TEST_API_KEY, tenant_provider

    app = _gateway_app(
        tmp_path,
        monkeypatch,
        [tenant_provider("tencent-acc1", capabilities=STREAM_ONLY, quota=QUOTA)],
    )
    with TestClient(app) as client:
        with client.websocket_connect("/v1/asr/stream") as ws:
            denied = ws.receive_json()
            assert denied["type"] == "error"
            assert denied["error"]["code"] == "UNAUTHORIZED"

        with client.websocket_connect(
            "/v1/asr/stream", headers={"X-API-Key": TEST_API_KEY}
        ) as ws:
            ws.send_json({"type": "audio"})
            bad = ws.receive_json()
            assert bad["type"] == "error"
            assert bad["error"]["code"] == "BAD_REQUEST"

        with client.websocket_connect(f"/v1/asr/stream?api_key={TEST_API_KEY}") as ws:
            ws.send_json({"type": "start", "format": "pcm", "sample_rate": 16000})
            ready = ws.receive_json()
            assert ready["type"] == "ready"
            assert ready["provider"] == "tencent-acc1"


def test_stream_cancel_frame(tmp_path):
    """{"type":"cancel"} 直接终止会话（不产生 final）。"""
    engine = build_engine(
        tmp_path,
        providers=[tenant_provider("tencent-acc1", capabilities=STREAM_ONLY, quota=QUOTA)],
    )
    ws = FakeWebSocket(
        [
            _frame_text({"type": "start", "sample_rate": 16000}),
            _frame_bytes(b"\x00\x00" * 1600),
            _frame_text({"type": "cancel"}),
        ]
    )
    run(engine.service.stream(ws))
    assert ws.sent[0]["type"] == "ready"
    assert all(m["type"] != "error" for m in ws.sent)
