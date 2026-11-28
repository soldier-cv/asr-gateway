"""百度智能云语音识别适配器（短语音识别 + 实时识别）。

文档依据（实现时逐条核对）：
    * 鉴权 / access_token：https://ai.baidu.com/ai-doc/SPEECH/cm8sn2bii
    * 短语音识别标准版：https://ai.baidu.com/ai-doc/SPEECH/Jlbxdezuf
    * 实时识别 WebSocket：https://cloud.baidu.com/doc/SPEECH/s/jlbxejt2i
      START 文本帧 → 二进制音频帧 → {"type":"FINISH"} 结束帧；
      返回 MID_TEXT（临时）/ FIN_TEXT（单句最终）/ HEARTBEAT（忽略）。
    * 错误码汇总：https://ai.baidu.com/ai-doc/SPEECH/Zlbxew2qk

两种能力的设计取舍：
    - short：走经典 REST，access_token 鉴权。token 有 30 天有效期，适配器内做缓存
      + 过期自动刷新（Secret Key 变更后旧 token 立即失效，刷新时会自然换新的）。
    - stream：走实时 WS，用 AppID + API Key（appkey）作 START 帧鉴权，不走 token。
      百度固定 16kHz/16bit/mono，采样率不符直接在 open_stream 阶段报错，
      不偷偷降级（否则识别结果不可用，正是「配错却不知道」的典型）。
    - file：暂不声明。百度音频文件转写一般 12 小时内返回，与网关 file 通道
      300 秒同步轮询的契约冲突；接 file 需要先单独定超时策略，不在本次范围。

所有对百度的客户端都从 ``asr_gateway.net`` 创建（trust_env=False / proxy=None），
禁止在适配器内自行 new 客户端 —— 否则全局 HTTP(S)_PROXY 会把音频和密钥拐走。
"""

from __future__ import annotations

import asyncio
import base64
import io
import json
import logging
import time
import uuid
import wave
from typing import Any

from .. import net
from ..audio import pcm_duration_seconds
from ..config import ProviderSpec, Settings
from ..errors import (
    ErrorCode,
    ProviderError,
    ProviderTimeout,
    RemoteQuotaExhausted,
)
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

DEFAULT_TOKEN_URL = "https://aip.baidubce.com/oauth/2.0/token"
DEFAULT_SHORT_URL = "https://vop.baidu.com/server_api"
DEFAULT_WS_URI = "wss://vop.baidu.com/realtime_asr"

# 鉴权/参数类：换账号也没用，不重试（让路由和页面都立刻看到配置问题）
_AUTH_ERRORS = {6, 14, 110, 111, 3302, -3004, -3008, 200115}
# 音频质量/参数类：不重试
_AUDIO_ERRORS = {100, 2000, 3300, 3301, 3308, 3309, 3310, 3311, 3312, -3005}
# 频率/日量超限：可换账号，或校准本地额度
_QUOTA_ERRORS = {4, 17, 19, 3305}
# 并发超限：可换账号
_CONCURRENT_ERRORS = {18, 3304}
# 服务端瞬时故障 / 网络读超时：可换账号重试
_TRANSIENT_ERRORS = {3303, 3307, -3001, -3003, -3006, -3011, -3012, -3013, -3101}


def _as_int(value: Any, default: int = 0) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _raise_baidu_error(err_no: int, err_msg: str, *, provider: str) -> None:
    """把百度 err_no 映射到网关统一错误码；0 表示成功不抛。"""
    if not err_no:
        return
    message = f"百度识别失败（err_no={err_no}）：{err_msg or '无错误描述'}"
    common = {"provider": provider, "provider_type": "baidu", "remote_code": str(err_no)}
    if err_no in _AUTH_ERRORS:
        raise ProviderError(message, code=ErrorCode.UNAUTHORIZED, retryable=False, **common)
    if err_no in _AUDIO_ERRORS:
        raise ProviderError(message, code=ErrorCode.BAD_REQUEST, retryable=False, **common)
    if err_no in _QUOTA_ERRORS:
        raise RemoteQuotaExhausted(message, **common)
    if err_no in _CONCURRENT_ERRORS:
        raise ProviderError(message, code=ErrorCode.CONCURRENT_LIMIT, retryable=True, **common)
    if err_no in _TRANSIENT_ERRORS:
        raise ProviderError(message, code=ErrorCode.PROVIDER_UNAVAILABLE, retryable=True, **common)
    # 未知错误码：保守地当作可重试厂商故障，但把原文带回去供排障
    raise ProviderError(message, code=ErrorCode.PROVIDER_ERROR, retryable=True, **common)


class BaiduProvider(ASRProvider):
    def __init__(self, spec: ProviderSpec, settings: Settings) -> None:
        super().__init__(spec)
        self.settings = settings
        self.app_id = str(spec.secrets.get("APP_ID") or "").strip()
        self.api_key = str(spec.secrets.get("API_KEY") or "").strip()
        self.secret_key = str(spec.secrets.get("SECRET_KEY") or "").strip()
        self.token_url = str(spec.option("token_url", DEFAULT_TOKEN_URL))
        self.short_url = str(spec.option("short_url", DEFAULT_SHORT_URL))
        self.ws_uri = str(spec.option("ws_url", DEFAULT_WS_URI))
        self.dev_pid_short = int(spec.option("dev_pid_short", 1537))
        self.dev_pid_stream = int(spec.option("dev_pid_stream", 15372))
        self.cuid = str(spec.option("cuid", "asr-gateway"))
        self._client: Any | None = None
        self._token: str | None = None
        self._token_expires_at: float = 0.0
        self._token_lock = asyncio.Lock()

    def _http(self) -> Any:
        if self._client is None:
            self._client = net.baidu_http_client(timeout=self.settings.request_timeout_seconds)
        return self._client

    def close_sync(self) -> None:
        client = self._client
        self._client = None
        if client is None:
            return
        # httpx.AsyncClient 只有异步 aclose()；若当前线程存在运行中的事件循环，异步调度关闭。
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

    # -- 鉴权 ---------------------------------------------------------------
    async def _access_token(self) -> str:
        """取 access_token 并缓存；过期前 5 分钟刷新。

        百度 token 默认 30 天有效，Secret Key 变更后旧 token 立即失效。
        这里用单调时钟记过期时间，避免机器改系统时间导致提前/延后刷新。
        """
        now = time.monotonic()
        if self._token and now < self._token_expires_at:
            return self._token
        async with self._token_lock:
            now = time.monotonic()
            if self._token and now < self._token_expires_at:
                return self._token
            try:
                resp = await self._http().post(
                    self.token_url,
                    params={
                        "grant_type": "client_credentials",
                        "client_id": self.api_key,
                        "client_secret": self.secret_key,
                    },
                )
            except Exception as exc:  # noqa: BLE001
                raise ProviderError(
                    f"百度鉴权服务不可达：{exc}",
                    provider=self.name, provider_type="baidu",
                    retryable=True, code=ErrorCode.PROVIDER_UNAVAILABLE,
                ) from exc
            if resp.status_code >= 500:
                raise ProviderError(
                    f"百度鉴权服务返回 HTTP {resp.status_code}",
                    provider=self.name, provider_type="baidu", retryable=True,
                )
            try:
                payload = resp.json()
            except Exception as exc:  # noqa: BLE001
                raise ProviderError(
                    "百度鉴权服务返回的不是合法 JSON",
                    provider=self.name, provider_type="baidu", retryable=True,
                ) from exc
            token = str(payload.get("access_token") or "")
            if not token:
                detail = payload.get("error_description") or payload.get("error") or payload
                raise ProviderError(
                    f"百度 access_token 获取失败：{detail}（请核对 API_KEY / SECRET_KEY）",
                    provider=self.name, provider_type="baidu",
                    retryable=False, code=ErrorCode.UNAUTHORIZED,
                )
            expires_in = max(60, _as_int(payload.get("expires_in"), 2592000) - 300)
            self._token = token
            self._token_expires_at = time.monotonic() + expires_in
            return token

    # -- short --------------------------------------------------------------
    @staticmethod
    def _wav_to_pcm(data: bytes) -> bytes:
        """WAV → 裸 PCM，减少百度服务端转码耗时并规避其转码错误码 3309。"""
        try:
            with wave.open(io.BytesIO(data), "rb") as wf:
                if wf.getnchannels() != 1 or wf.getsampwidth() != 2:
                    raise ValueError("仅支持 16bit 单声道 WAV")
                return wf.readframes(wf.getnframes())
        except Exception as exc:  # noqa: BLE001
            raise ProviderError(
                f"百度适配器无法解析 WAV（请确认 16kHz/16bit/单声道）：{exc}",
                retryable=False, code=ErrorCode.AUDIO_INVALID,
            ) from exc

    async def transcribe_short(self, audio: AudioInput) -> TranscriptResult:
        data = audio.require_data()
        fmt = (audio.format or "pcm").lower()
        rate = int(audio.sample_rate or 16000)
        if rate not in (8000, 16000):
            raise ProviderError(
                f"百度短语音识别仅支持 8000/16000 采样率，当前 {rate}",
                provider=self.name, provider_type="baidu",
                retryable=False, code=ErrorCode.BAD_REQUEST,
            )
        token = await self._access_token()
        params = {"dev_pid": self.dev_pid_short, "cuid": self.cuid, "token": token}

        if fmt in ("pcm", "wav"):
            body = self._wav_to_pcm(data) if fmt == "wav" else data
            try:
                resp = await self._http().post(
                    self.short_url,
                    params=params,
                    content=body,
                    headers={"Content-Type": f"audio/pcm;rate={rate}"},
                )
            except Exception as exc:  # noqa: BLE001
                raise ProviderTimeout(
                    f"百度短语音识别请求失败：{exc}",
                    provider=self.name, provider_type="baidu",
                ) from exc
        elif fmt in ("amr", "m4a"):
            # JSON 上传：base64 音频 + 原始字节数（不是 base64 后的长度）
            payload = dict(params)
            payload.update(format=fmt, rate=rate, channel=1,
                           speech=base64.b64encode(data).decode("ascii"), len=len(data))
            try:
                resp = await self._http().post(self.short_url, json=payload)
            except Exception as exc:  # noqa: BLE001
                raise ProviderTimeout(
                    f"百度短语音识别请求失败：{exc}",
                    provider=self.name, provider_type="baidu",
                ) from exc
        else:
            raise ProviderError(
                f"百度短语音识别不支持音频格式 {fmt}（支持 pcm/wav/amr/m4a）",
                provider=self.name, provider_type="baidu",
                retryable=False, code=ErrorCode.BAD_REQUEST,
            )

        if resp.status_code >= 500:
            raise ProviderError(
                f"百度短语音识别返回 HTTP {resp.status_code}",
                provider=self.name, provider_type="baidu", retryable=True,
            )
        try:
            payload = resp.json()
        except Exception as exc:  # noqa: BLE001
            raise ProviderError(
                "百度短语音识别返回的不是合法 JSON",
                provider=self.name, provider_type="baidu", retryable=True,
            ) from exc
        _raise_baidu_error(_as_int(payload.get("err_no")), str(payload.get("err_msg") or ""), provider=self.name)
        results = payload.get("result") or []
        text = "".join(str(x) for x in results) if isinstance(results, list) else str(results)
        return TranscriptResult(
            text=text,
            provider=self.name,
            provider_type=self.provider_type,
            duration_seconds=float(audio.duration_seconds or 0.0),
            request_id=str(payload.get("sn") or None),
            meta={"corpus_no": payload.get("corpus_no"), "dev_pid": self.dev_pid_short},
        )

    # -- stream -------------------------------------------------------------
    def open_stream(self, config: StreamConfig) -> StreamSession:
        if int(config.sample_rate) != 16000:
            raise ProviderError(
                f"百度实时识别固定 16kHz 采样率，当前客户端声明 {config.sample_rate}Hz；"
                "请在客户端改用 16000（不自动重采样，避免静默识别错误）",
                provider=self.name, provider_type="baidu",
                retryable=False, code=ErrorCode.BAD_REQUEST,
            )
        return BaiduStreamSession(self, config)

    # -- probe（升级为真实鉴权探测，非计费）----------------------------------
    async def probe(self) -> dict[str, Any]:
        base = await super().probe()
        if not base["ok"]:
            return base
        try:
            await self._access_token()
        except ProviderError as exc:
            return {**base, "ok": False, "detail": f"鉴权失败：{exc.message}"}
        return {**base, "detail": "配置齐全，access_token 获取成功（未发起计费识别）"}


class BaiduStreamSession(StreamSession):
    """百度实时识别 WS 会话：网关统一事件 ← 百度 MID_TEXT / FIN_TEXT。

    FIN_TEXT 是「单句最终」而非「整段会话最终」，所以映射为 SEGMENT；
    服务端在收到 FINISH 后关闭连接时，网关再发一条 FINAL（finished=True）。
    服务端每 5 秒下发 HEARTBEAT，收到即忽略。
    """

    def __init__(self, provider: BaiduProvider, config: StreamConfig) -> None:
        self.provider = provider.name
        self._provider = provider
        self._config = config
        self._cm: Any = None
        self._ws: Any = None
        self._closed = False
        self._finished = False
        self._final_emitted = False
        self._texts: list[str] = []
        self.bytes_sent = 0
        self._recv_timeout = float(provider.settings.stream_idle_timeout_seconds)
        self._sn = str(uuid.uuid4())

    async def start(self) -> None:
        try:
            app_id_int = int(self._provider.app_id)
        except (TypeError, ValueError) as exc:
            raise ProviderError(
                f"百度实时识别配置错误：APP_ID 必须为数字，当前为 {self._provider.app_id!r}",
                provider=self.provider, provider_type="baidu",
                retryable=False, code=ErrorCode.CONFIG_ERROR,
            ) from exc
        uri = f"{self._provider.ws_uri}?sn={self._sn}"
        self._cm = net.baidu_ws_connect(uri, max_size=8 * 1024 * 1024)
        start_frame = {
            "type": "START",
            "data": {
                "appid": app_id_int,
                "appkey": self._provider.api_key,
                "dev_pid": self._provider.dev_pid_stream,
                "cuid": self._provider.cuid,
                "format": "pcm",
                "sample": 16000,
                "user": "asr-gateway",  # 方言模型 15376 必填，其它模型无害
            },
        }
        try:
            self._ws = await self._cm.__aenter__()
            await self._ws.send(json.dumps(start_frame))
        except Exception as exc:  # noqa: BLE001
            await self.close()
            raise ProviderError(
                f"百度实时识别连接失败：{exc}",
                provider=self.provider, provider_type="baidu",
                retryable=True, code=ErrorCode.PROVIDER_UNAVAILABLE,
            ) from exc

    async def send_audio(self, chunk: bytes) -> None:
        if self._ws is None or self._closed:
            return
        await self._ws.send(chunk)
        self.bytes_sent += len(chunk)

    async def receive(self) -> StreamEvent | None:
        if self._ws is None or self._closed or self._final_emitted:
            return None
        while True:
            try:
                # 与腾讯一致加空闲超时：厂商静默不回帧时不能让会话/额度预占永久挂住。
                raw = await asyncio.wait_for(self._ws.recv(), timeout=self._recv_timeout)
            except Exception as exc:  # noqa: BLE001 - websockets 关闭也走这里
                if self._finished and not self._final_emitted:
                    self._final_emitted = True
                    return StreamEvent(
                        type=StreamEventType.FINAL,
                        text="".join(self._texts), index=0, finished=True,
                    )
                if self._closed:
                    return None
                raise ProviderError(
                    f"百度实时识别连接异常：{exc}",
                    provider=self.provider, provider_type="baidu", retryable=True,
                ) from exc
            if not raw:
                if self._finished and not self._final_emitted:
                    self._final_emitted = True
                    return StreamEvent(
                        type=StreamEventType.FINAL,
                        text="".join(self._texts), index=0, finished=True,
                    )
                return None
            try:
                payload = json.loads(raw) if isinstance(raw, (str, bytes)) else {}
            except json.JSONDecodeError:
                continue
            if payload.get("type") == "HEARTBEAT":
                continue
            _raise_baidu_error(
                _as_int(payload.get("err_no")),
                str(payload.get("err_msg") or ""),
                provider=self.provider,
            )
            kind = payload.get("type")
            text = str(payload.get("result") or "")
            index = len(self._texts)
            if kind == "MID_TEXT":
                return StreamEvent(type=StreamEventType.PARTIAL, text=text, index=index)
            if kind == "FIN_TEXT":
                self._texts.append(text)
                return StreamEvent(
                    type=StreamEventType.SEGMENT, text=text, index=index,
                    start_ms=_as_int(payload.get("start_time"), -1) or None,
                    end_ms=_as_int(payload.get("end_time"), -1) or None,
                )
            # 未知类型（如 product_id 附带的其他帧）：忽略

    async def finish(self) -> None:
        if self._ws is None or self._closed or self._finished:
            return
        try:
            await self._ws.send(json.dumps({"type": "FINISH"}))
            self._finished = True
        except Exception as exc:  # noqa: BLE001
            logger.debug("百度实时识别结束帧发送失败：%s", exc)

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
        return pcm_duration_seconds(self.bytes_sent, sample_rate=16000, channels=1, bits=16)
