"""百度适配器单测：全程 fake HTTP/WS，绝不访问百度或产生费用。

覆盖：配置 fail-fast、access_token 缓存、WAV→PCM、err_no 映射、
实时流采样率硬校验、probe 真实鉴权探测。
"""

from __future__ import annotations

from typing import Any

import pytest

from support import FAKE_ENV, parse_specs, tenant_provider, write_config

BAIDU_SECRETS = {"APP_ID": "105000001", "API_KEY": "fake-api-key", "SECRET_KEY": "fake-secret-key"}


class FakeResponse:
    def __init__(self, payload: dict[str, Any], status_code: int = 200) -> None:
        self._payload = payload
        self.status_code = status_code

    def json(self) -> dict[str, Any]:
        return self._payload


class FakeClient:
    """记录每次 post 的 URL / params / headers / body，按 URL 返回脚本化响应。"""

    def __init__(self, responses: dict[str, list[FakeResponse]]) -> None:
        self.responses = responses
        self.calls: list[dict[str, Any]] = []

    async def post(self, url: str, **kwargs: Any) -> FakeResponse:
        self.calls.append({"url": url, **kwargs})
        queue = self.responses.get(url, [])
        if not queue:
            raise AssertionError(f"未预期的请求：{url}")
        return queue.pop(0)

    def close(self) -> None:
        return None

    async def aclose(self) -> None:
        return None


def _spec(tmp_path, monkeypatch, capabilities=("short",), options=None):
    monkeypatch.setenv("BAIDU_SECRET_ID", "unused")
    providers = [tenant_provider(
        "baidu-acc1", provider_type="baidu", capabilities=list(capabilities),
        quota={c: {"monthly": 100, "unit": "count" if c == "short" else "hour"} for c in capabilities},
        secrets=BAIDU_SECRETS, options=options or {},
    )]
    cfg = write_config(tmp_path / "providers.yaml", providers=providers, settings={"reconcile": {"enabled": False}})
    from asr_gateway.config import parse_config

    pool = parse_config(cfg.read_text(encoding="utf-8"), source_path=cfg, env=dict(FAKE_ENV))
    return pool.providers[0], pool.settings


def test_config_requires_baidu_secrets(tmp_path, monkeypatch) -> None:
    from asr_gateway.errors import ConfigError

    providers = [tenant_provider("baidu-bad", provider_type="baidu", capabilities=["short"],
                                 quota={"short": {"monthly": 10, "unit": "count"}},
                                 secrets={"APP_ID": "1"})]
    cfg = write_config(tmp_path / "providers.yaml", providers=providers, settings={})
    from asr_gateway.config import parse_config

    with pytest.raises(ConfigError, match="SECRET_KEY|API_KEY"):
        parse_config(cfg.read_text(encoding="utf-8"), source_path=cfg, env=dict(FAKE_ENV))


def test_short_converts_wav_to_pcm_and_caches_token(tmp_path, monkeypatch) -> None:
    from asr_gateway.providers.baidu import BaiduProvider
    from asr_gateway.providers.base import AudioInput
    from asr_gateway.samples import short_sample
    from asr_gateway import net

    spec, settings = _spec(tmp_path, monkeypatch)
    token_url = "https://aip.baidubce.com/oauth/2.0/token"
    short_url = "https://vop.baidu.com/server_api"
    client = FakeClient({
        token_url: [FakeResponse({"access_token": "tk-1", "expires_in": 2592000})],
        short_url: [
            FakeResponse({"err_no": 0, "err_msg": "success.", "sn": "sn-1", "result": ["你好，今天天气怎么样"]}),
            FakeResponse({"err_no": 0, "err_msg": "success.", "sn": "sn-2", "result": ["第二句"]}),
        ],
    })
    monkeypatch.setattr(net, "baidu_http_client", lambda **kwargs: client)

    provider = BaiduProvider(spec, settings)
    sample = short_sample()
    audio = AudioInput(data=sample.data, format="wav", sample_rate=16000,
                       duration_seconds=sample.duration_seconds, language="zh")
    import asyncio

    first = asyncio.run(provider.transcribe_short(audio))
    second = asyncio.run(provider.transcribe_short(audio))

    assert first.text == "你好，今天天气怎么样"
    assert first.request_id == "sn-1"
    assert second.request_id == "sn-2"
    # token 只取一次（缓存生效）
    token_calls = [c for c in client.calls if c["url"] == token_url]
    assert len(token_calls) == 1
    # WAV 已被转成裸 PCM，且 Content-Type 声明了 16k
    pcm_calls = [c for c in client.calls if c["url"] == short_url]
    assert len(pcm_calls) == 2
    assert pcm_calls[0]["headers"]["Content-Type"] == "audio/pcm;rate=16000"
    assert pcm_calls[0]["params"]["token"] == "tk-1"
    assert pcm_calls[0]["params"]["dev_pid"] == 1537
    assert pcm_calls[0]["content"][:4] != b"RIFF"  # WAV 头已剥掉


def test_baidu_error_codes_map_to_gateway_codes(tmp_path, monkeypatch) -> None:
    from asr_gateway.errors import ErrorCode, ProviderError, RemoteQuotaExhausted
    from asr_gateway.providers.baidu import _raise_baidu_error

    with pytest.raises(ProviderError) as auth:
        _raise_baidu_error(3302, "鉴权失败", provider="x")
    assert auth.value.code == ErrorCode.UNAUTHORIZED
    assert auth.value.retryable is False

    with pytest.raises(ProviderError) as audio_err:
        _raise_baidu_error(3301, "音频质量过差", provider="x")
    assert audio_err.value.code == ErrorCode.BAD_REQUEST
    assert audio_err.value.retryable is False

    with pytest.raises(RemoteQuotaExhausted):
        _raise_baidu_error(3305, "日请求量超限", provider="x")

    with pytest.raises(ProviderError) as transient:
        _raise_baidu_error(3303, "后端繁忙", provider="x")
    assert transient.value.retryable is True


def test_stream_rejects_non_16k_and_accepts_16k(tmp_path, monkeypatch) -> None:
    from asr_gateway.errors import ErrorCode, ProviderError
    from asr_gateway.providers.baidu import BaiduProvider
    from asr_gateway.providers.base import StreamConfig

    spec, settings = _spec(tmp_path, monkeypatch, capabilities=("stream",))
    provider = BaiduProvider(spec, settings)

    with pytest.raises(ProviderError) as exc:
        provider.open_stream(StreamConfig(sample_rate=8000))
    assert exc.value.code == ErrorCode.BAD_REQUEST
    assert "16k" in exc.value.message

    session = provider.open_stream(StreamConfig(sample_rate=16000))
    assert session is not None


def test_stream_frames_map_to_unified_events(tmp_path, monkeypatch) -> None:
    """百度 MID_TEXT/FIN_TEXT/HEARTBEAT → 网关 PARTIAL/SEGMENT，关闭时补 FINAL。"""
    import asyncio

    from asr_gateway.providers.baidu import BaiduProvider
    from asr_gateway.providers.base import StreamConfig, StreamEventType
    from asr_gateway import net

    spec, settings = _spec(tmp_path, monkeypatch, capabilities=("stream",))
    frames = [
        '{"type":"HEARTBEAT"}',
        '{"err_no":0,"type":"MID_TEXT","result":"北京天气怎"}',
        '{"err_no":0,"type":"FIN_TEXT","result":"北京天气怎么样","start_time":100,"end_time":900}',
    ]

    class FakeWS:
        def __init__(self):
            self.sent = []

        async def send(self, data):
            self.sent.append(data)

        async def recv(self):
            if frames:
                return frames.pop(0)
            raise RuntimeError("connection closed")

    ws = FakeWS()

    class FakeCM:
        async def __aenter__(self):
            return ws

        async def __aexit__(self, *args):
            return None

    monkeypatch.setattr(net, "baidu_ws_connect", lambda *a, **k: FakeCM())
    import json

    async def scenario():
        session = BaiduProvider(spec, settings).open_stream(StreamConfig(sample_rate=16000))
        await session.start()
        assert json.loads(ws.sent[0])["type"] == "START"
        ev1 = await session.receive()
        assert ev1.type == StreamEventType.PARTIAL
        assert ev1.text == "北京天气怎"
        ev2 = await session.receive()
        assert ev2.type == StreamEventType.SEGMENT
        assert ev2.text == "北京天气怎么样"
        assert ev2.start_ms == 100 and ev2.end_ms == 900
        await session.finish()
        assert json.loads(ws.sent[-1]) == {"type": "FINISH"}
        ev3 = await session.receive()
        assert ev3.type == StreamEventType.FINAL
        assert ev3.finished is True
        assert ev3.text == "北京天气怎么样"

    asyncio.run(scenario())


def test_probe_checks_token_without_billing(tmp_path, monkeypatch) -> None:
    from asr_gateway.providers.baidu import BaiduProvider
    from asr_gateway import net

    spec, settings = _spec(tmp_path, monkeypatch)
    token_url = "https://aip.baidubce.com/oauth/2.0/token"
    client = FakeClient({token_url: [FakeResponse({"access_token": "tk-1", "expires_in": 2592000})]})
    monkeypatch.setattr(net, "baidu_http_client", lambda **kwargs: client)

    import asyncio

    result = asyncio.run(BaiduProvider(spec, settings).probe())
    assert result["ok"] is True
    assert "access_token" in result["detail"]
    # 探针只取 token，绝不调用识别接口
    assert all(c["url"] == token_url for c in client.calls)
