"""本地自建 ASR 适配器（127.0.0.1:8710，SenseVoice）。

背景：公司正在下线自建 GPU ASR，但在过渡期它仍然是最可靠的兜底 ——
零额度、无限量、不受云厂商免费额度与限流影响，因此把它定义成账号池里的**最后一个成员**
（priority 排在云厂商之后），并由 providers.yaml 的 ``enabled`` 随时开关。

协议约定（依据现网服务的对外形态，见 README「local 适配器」）：
    * short：``POST /v1/audio/transcriptions``，multipart 表单（file + model + response_format=json），
      返回 ``{"text": "..."}``
    * stream：``WS /asr/stream``，客户端发 binary 音频帧，服务端回 JSON 文本帧
      ``{"text": "...", "is_final": false|true}``，结束时客户端发 ``{"type":"end"}` 或直接断开
    * file：不支持（本地模型不提供长音频异步任务）→ 路由时按能力协商跳过

注意：本适配器的所有客户端同样由 asr_gateway.net 创建并 ``trust_env=False``，
否则连 127.0.0.1 都可能被 HTTP(S)_PROXY 劫持（本机确有全局代理变量）。
"""

from __future__ import annotations

import asyncio
import json
import logging
from typing import Any

from .. import net
from ..audio import pcm_duration_seconds
from ..config import ProviderSpec, Settings
from ..errors import ErrorCode, ProviderError, ProviderTimeout
from .base import (
    ASRProvider,
    AudioInput,
    StreamConfig,
    StreamEvent,
    StreamEventType,
    StreamSession,
    TranscriptResult,
)

logger = logging.getLogger(__name__)


class LocalProvider(ASRProvider):
    def __init__(self, spec: ProviderSpec, settings: Settings) -> None:
        super().__init__(spec)
        self.settings = settings
        self.base_url = str(spec.option("base_url", "http://127.0.0.1:8710")).rstrip("/")
        ws_url = spec.option("ws_url")
        self.ws_url = str(ws_url) if ws_url else self.base_url.replace("http://", "ws://", 1).replace(
            "https://", "wss://", 1
        ) + "/asr/stream"
        self.model = str(spec.option("model", "sensevoice"))
        self._client: Any | None = None

    def _http(self) -> Any:
        if self._client is None:
            self._client = net.local_http_client(timeout=self.settings.request_timeout_seconds)
        return self._client

    async def transcribe_short(self, audio: AudioInput) -> TranscriptResult:
        data = audio.require_data()
        files = {"file": (audio.filename or f"audio.{audio.format or 'wav'}", data, "application/octet-stream")}
        form: dict[str, str] = {"model": self.model, "response_format": "json"}
        if audio.language:
            form["language"] = audio.language
        if audio.sample_rate:
            form["sample_rate"] = str(audio.sample_rate)
        try:
            resp = await self._http().post(f"{self.base_url}/v1/audio/transcriptions", files=files, data=form)
        except Exception as exc:  # noqa: BLE001 - 连不上/超时
            # 本地服务不在线是常态（正在下线中），标记可 failover，由路由器决定下一步
            raise ProviderError(
                f"本地自建 ASR 不可达（{self.base_url}）：{exc}",
                provider=self.name,
                provider_type=self.provider_type,
                retryable=True,
                code=ErrorCode.PROVIDER_UNAVAILABLE,
            ) from exc
        if resp.status_code >= 500:
            raise ProviderError(
                f"本地自建 ASR 返回 HTTP {resp.status_code}",
                provider=self.name,
                provider_type=self.provider_type,
                retryable=True,
            )
        if resp.status_code != 200:
            raise ProviderError(
                f"本地自建 ASR 返回 HTTP {resp.status_code}：{resp.text[:200]}",
                provider=self.name,
                provider_type=self.provider_type,
                retryable=False,
                code=ErrorCode.PROVIDER_ERROR,
            )
        try:
            payload = resp.json()
        except Exception as exc:  # noqa: BLE001
            raise ProviderError(
                "本地自建 ASR 返回的不是合法 JSON",
                provider=self.name,
                provider_type=self.provider_type,
                retryable=False,
            ) from exc
        text = str(payload.get("text", "") or "")
        return TranscriptResult(
            text=text,
            provider=self.name,
            provider_type=self.provider_type,
            duration_seconds=float(audio.duration_seconds or payload.get("duration") or 0.0),
            meta={"engine": self.model, "base_url": self.base_url},
        )

    def open_stream(self, config: StreamConfig) -> StreamSession:
        return LocalStreamSession(self, config)

    async def probe(self) -> dict[str, Any]:
        """本地自建 ASR 连通性探测（非计费）：请求 /health，任意非 5xx 响应视为可达。"""
        base = await super().probe()
        url = f"{self.base_url}/health"
        try:
            async with net.local_http_client(timeout=5.0) as client:
                resp = await client.get(url)
        except Exception as exc:  # noqa: BLE001
            return {**base, "ok": False, "detail": f"本地服务不可达（{self.base_url}）：{exc}"}
        if resp.status_code >= 500:
            return {**base, "ok": False, "detail": f"本地服务异常（HTTP {resp.status_code}）"}
        return {**base, "ok": True, "detail": f"本地服务连通正常（{self.base_url}，HTTP {resp.status_code}）"}

    def close_sync(self) -> None:
        client = self._client
        self._client = None
        if client is None:
            return
        aclose = getattr(client, "aclose", None)
        if callable(aclose):
            try:
                loop = asyncio.get_running_loop()
            except RuntimeError:
                return
            loop.create_task(aclose())
            return
        close = getattr(client, "close", None)
        if callable(close):
            close()

    async def aclose(self) -> None:
        if self._client is not None:
            try:
                await self._client.aclose()
            finally:
                self._client = None


class LocalStreamSession(StreamSession):
    """本地自建 ASR 的 WS 转发（假设协议：二进制入、JSON 文本出）。"""

    def __init__(self, provider: LocalProvider, config: StreamConfig) -> None:
        self.provider = provider.name
        self._provider = provider
        self._config = config
        self._cm: Any = None
        self._ws: Any = None
        self._closed = False
        self._finished = False
        self._text_parts: list[str] = []
        self.bytes_sent = 0

    async def start(self) -> None:
        url = self._provider.ws_url
        self._cm = net.local_ws_connect(url, max_size=8 * 1024 * 1024)
        try:
            self._ws = await self._cm.__aenter__()
            await self._ws.send(
                json.dumps(
                    {
                        "type": "start",
                        "format": self._config.audio_format,
                        "sample_rate": self._config.sample_rate,
                        "channels": self._config.channels,
                        "model": self._provider.model,
                    }
                )
            )
        except Exception as exc:  # noqa: BLE001
            await self.close()
            raise ProviderError(
                f"本地自建 ASR 实时接口不可达（{url}）：{exc}",
                provider=self.provider,
                provider_type="local",
                retryable=True,
                code=ErrorCode.PROVIDER_UNAVAILABLE,
            ) from exc

    async def send_audio(self, chunk: bytes) -> None:
        if self._ws is None or self._closed:
            return
        await self._ws.send(chunk)
        self.bytes_sent += len(chunk)

    async def receive(self) -> StreamEvent | None:
        if self._ws is None or self._closed or self._finished:
            return None
        try:
            raw = await self._ws.recv()
        except Exception as exc:  # noqa: BLE001
            if self._finished:
                return None
            raise ProviderError(
                f"本地自建 ASR 实时连接异常：{exc}",
                provider=self.provider,
                provider_type="local",
                retryable=True,
            ) from exc
        try:
            payload = json.loads(raw) if isinstance(raw, (str, bytes)) else {}
        except json.JSONDecodeError:
            return StreamEvent(type=StreamEventType.PARTIAL, text="")
        if payload.get("error"):
            raise ProviderError(
                f"本地自建 ASR 实时识别报错：{payload['error']}",
                provider=self.provider,
                provider_type="local",
                retryable=True,
            )
        text = str(payload.get("text", "") or "")
        is_final = bool(payload.get("is_final"))
        if is_final:
            self._finished = True
            return StreamEvent(type=StreamEventType.FINAL, text=text, index=0, finished=True)
        return StreamEvent(type=StreamEventType.PARTIAL, text=text, index=int(payload.get("index", 0) or 0))

    async def finish(self) -> None:
        if self._ws is None or self._closed:
            return
        try:
            await self._ws.send(json.dumps({"type": "end"}))
        except Exception:  # noqa: BLE001
            pass

    async def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        if self._cm is not None:
            try:
                await self._cm.__aexit__(None, None, None)
            except Exception:  # noqa: BLE001
                pass
            self._cm = None
            self._ws = None

    @property
    def audio_seconds(self) -> float:
        return pcm_duration_seconds(
            self.bytes_sent,
            sample_rate=self._config.sample_rate,
            channels=self._config.channels,
            bits=self._config.bits,
        )
