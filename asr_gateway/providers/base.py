"""Provider 抽象：**按能力定义**，不按厂商定义。

为什么按能力而不是按厂商（第一性原理，README 有展开）：
    调用方真正关心的不是「用哪家」，而是「我现在要的是短音频同步识别 / 长音频任务 / 实时流」。
    按能力切分，路由才能做能力协商（某厂商没有 stream → 路由时直接跳过），
    也才不会逼着适配器「用 file 硬凑 stream」这种假降级。
    厂商差异被压缩在适配器内部：鉴权、签名、任务轮询、WS 帧格式。

本模块只定义契约与数据结构，不含任何厂商细节。
"""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any, AsyncIterator, Callable

from ..config import ProviderSpec
from ..errors import ErrorCode, ProviderError


class AsyncClientHolder:
    """异步 HTTP 客户端的生命周期管理。

    热重载关闭旧实例时，可能还有在途请求正在使用它。这里用「借出计数 + 退休标记」
    延迟到最后一个在途请求结束才真正关闭，避免把在途连接掐断；关闭任务统一登记，
    aclose() 会等待它们完成，杜绝 fire-and-forget 泄漏。
    """

    def __init__(self, factory: Callable[[], Any]) -> None:
        self._factory = factory
        self._client: Any = None
        self._active = 0
        self._retired = False
        self._closing: set[asyncio.Task[Any]] = set()

    def acquire(self) -> Any:
        if self._client is None:
            self._client = self._factory()
        self._active += 1
        return self._client

    def release(self) -> None:
        self._active = max(0, self._active - 1)
        if self._active == 0 and self._retired:
            self._close_now()

    @asynccontextmanager
    async def use(self) -> AsyncIterator[Any]:
        client = self.acquire()
        try:
            yield client
        finally:
            self.release()

    def retire_sync(self) -> None:
        self._retired = True
        if self._active == 0:
            self._close_now()

    async def retire(self) -> None:
        self._retired = True
        if self._active == 0:
            await self._close_async()
        else:
            for task in list(self._closing):
                await task

    def _close_now(self) -> None:
        client, self._client = self._client, None
        if client is None:
            return
        aclose = getattr(client, "aclose", None)
        if not callable(aclose):
            close = getattr(client, "close", None)
            if callable(close):
                close()
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            asyncio.run(aclose())  # 无运行循环：独立 loop 关闭，绝不静默泄漏
            return
        task = loop.create_task(aclose())
        self._closing.add(task)
        task.add_done_callback(self._closing.discard)

    async def _close_async(self) -> None:
        client, self._client = self._client, None
        if client is not None:
            aclose = getattr(client, "aclose", None)
            if callable(aclose):
                await aclose()
            else:
                close = getattr(client, "close", None)
                if callable(close):
                    close()
        for task in list(self._closing):
            await task


class Capability(StrEnum):
    """统一能力枚举（对外 API 与内部路由都用它）。"""

    SHORT = "short"  # ≤60s 同步识别（一句话识别）
    FILE = "file"  # 长音频异步任务，网关轮询后同步返回（带超时）
    STREAM = "stream"  # 实时 WS 转发代理


@dataclass(frozen=True)
class AudioInput:
    """一次识别请求的音频输入（data 与 url 二选一）。"""

    data: bytes | None = None
    url: str | None = None
    format: str = "wav"
    sample_rate: int | None = None
    channels: int = 1
    language: str | None = None
    duration_seconds: float | None = None
    content_type: str | None = None
    filename: str | None = None

    def require_data(self) -> bytes:
        if self.data is None:
            raise ProviderError(
                "该适配器只支持文件字节流，不支持 URL 直传",
                retryable=False,
                code=ErrorCode.BAD_REQUEST,
            )
        return self.data

    def require_url(self) -> str:
        if not self.url:
            raise ProviderError("缺少音频 URL", retryable=False, code=ErrorCode.BAD_REQUEST)
        return self.url


@dataclass
class Segment:
    index: int
    text: str
    start_ms: int | None = None
    end_ms: int | None = None

    def as_dict(self) -> dict[str, Any]:
        return {"index": self.index, "text": self.text, "start_ms": self.start_ms, "end_ms": self.end_ms}


@dataclass
class TranscriptResult:
    """厂商无关的识别结果。"""

    text: str
    provider: str
    provider_type: str
    duration_seconds: float = 0.0
    request_id: str | None = None
    segments: list[Segment] = field(default_factory=list)
    meta: dict[str, Any] = field(default_factory=dict)

    def as_dict(self) -> dict[str, Any]:
        return {
            "text": self.text,
            "provider": self.provider,
            "provider_type": self.provider_type,
            "duration_seconds": round(self.duration_seconds, 3),
            "request_id": self.request_id,
            "segments": [s.as_dict() for s in self.segments],
        }


@dataclass
class StreamConfig:
    """客户端 WS 握手参数（厂商无关）。"""

    audio_format: str = "pcm"  # pcm | wav | mp3 ...
    sample_rate: int = 16000
    channels: int = 1
    bits: int = 16
    language: str | None = None


class StreamEventType(StrEnum):
    PARTIAL = "partial"  # 非稳态结果（还会变）
    SEGMENT = "segment"  # 稳态句子（这一段不会再变）
    FINAL = "final"  # 整段音频识别结束
    ERROR = "error"


@dataclass
class StreamEvent:
    type: StreamEventType
    text: str = ""
    index: int = 0
    start_ms: int | None = None
    end_ms: int | None = None
    finished: bool = False
    message: str | None = None

    def as_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {"type": str(self.type), "text": self.text, "index": self.index}
        if self.start_ms is not None:
            out["start_ms"] = self.start_ms
        if self.end_ms is not None:
            out["end_ms"] = self.end_ms
        if self.finished:
            out["finished"] = True
        if self.message:
            out["message"] = self.message
        return out


class StreamSession(ABC):
    """一次实时识别会话（厂商侧）。由服务层驱动：

        await session.start()
        await session.send_audio(chunk)   # 客户端二进制帧
        event = await session.receive()   # 厂商增量结果 -> 统一事件
        await session.finish()            # 客户端发 {"type":"end"}
    """

    provider: str = ""

    @abstractmethod
    async def start(self) -> None: ...

    @abstractmethod
    async def send_audio(self, chunk: bytes) -> None: ...

    @abstractmethod
    async def receive(self) -> StreamEvent | None:
        """返回下一条识别事件；返回 None 表示厂商已结束（final 已发过）。"""

    @abstractmethod
    async def finish(self) -> None: ...

    @abstractmethod
    async def close(self) -> None: ...


class ASRProvider(ABC):
    """能力化 ASR 适配器基类。

    子类必须声明 ``capabilities``；调用未声明能力的入口即为编程错误，
    由路由器在「能力过滤」阶段就排除，绝不会走到这里。
    """

    def __init__(self, spec: ProviderSpec) -> None:
        self.spec = spec
        self.name = spec.name
        self.provider_type = spec.type
        self.capabilities: frozenset[str] = spec.capabilities

    # -- short --------------------------------------------------------------
    async def transcribe_short(self, audio: AudioInput) -> TranscriptResult:
        raise ProviderError(
            f"账号 {self.name} 不支持 short 能力",
            provider=self.name,
            provider_type=self.provider_type,
            retryable=False,
            code=ErrorCode.CAPABILITY_NOT_SUPPORTED,
        )

    # -- file ---------------------------------------------------------------
    async def transcribe_file(self, audio: AudioInput, *, timeout: float) -> TranscriptResult:
        raise ProviderError(
            f"账号 {self.name} 不支持 file 能力",
            provider=self.name,
            provider_type=self.provider_type,
            retryable=False,
            code=ErrorCode.CAPABILITY_NOT_SUPPORTED,
        )

    # -- stream -------------------------------------------------------------
    def open_stream(self, config: StreamConfig) -> StreamSession:
        raise ProviderError(
            f"账号 {self.name} 不支持 stream 能力",
            provider=self.name,
            provider_type=self.provider_type,
            retryable=False,
            code=ErrorCode.CAPABILITY_NOT_SUPPORTED,
        )

    def close_sync(self) -> None:
        """同步释放适配器持有的连接资源（热重载替换实例时调用）。

        默认空实现；持有 httpx/SDK 客户端的子类应覆盖。与 ``aclose`` 并存：
        后者用于进程退出时的异步优雅关闭。
        """
        return None

    # -- 对账（可选能力）-----------------------------------------------------
    async def fetch_remote_usage(
        self, biz: str, *, remote_biz: str, start_date: str, end_date: str
    ) -> float | None:
        """返回远端统计的用量（基准单位：count 或 second）；不支持/未实现返回 None。"""
        return None

    # -- 一键测活（非计费）---------------------------------------------------
    async def probe(self) -> dict[str, Any]:
        """轻量探测账号是否可用：只做本地配置/密钥校验，不发起计费识别。

        子类可覆盖以加入真正的连通性检测（如厂商的配额查询接口）。默认实现
        校验「已启用 + 密钥齐全」，足以在页面上一键发现配置缺失/被停用。
        """
        from ..config import REQUIRED_SECRETS

        required = REQUIRED_SECRETS.get(self.provider_type, ())
        missing = [k for k in required if not self.spec.secrets.get(k)]
        ok = not missing
        if ok:
            detail = "配置与密钥校验通过" if required else "配置校验通过（该类型无需密钥）"
        else:
            detail = f"缺少必需密钥：{', '.join(missing)}"
        return {
            "ok": ok,
            "provider": self.name,
            "type": self.provider_type,
            "enabled": self.spec.enabled,
            "missing_secrets": missing,
            "capabilities": sorted(self.capabilities),
            "detail": detail,
        }

    # -- 生命周期 -----------------------------------------------------------
    async def aclose(self) -> None:
        return None


class TTSProvider(ABC):
    """TTS 抽象接口（本期只定义，不实现）。

    预留原因：网关的长期价值是「厂商无关契约 + 额度护栏」，TTS 与 ASR 是同一套模式的
    另一种能力。把接口形状先钉死，后续接第三家 TTS 时不用改调用方契约。
    """

    def __init__(self, spec: ProviderSpec) -> None:
        self.spec = spec
        self.name = spec.name

    async def synthesize(self, text: str, *, voice: str | None = None, format: str = "mp3") -> bytes:
        raise NotImplementedError("TTSProvider.synthesize 本期未实现（接口预留）")

    async def synthesize_stream(
        self, text: str, *, voice: str | None = None, format: str = "pcm"
    ) -> AsyncIterator[bytes]:
        raise NotImplementedError("TTSProvider.synthesize_stream 本期未实现（接口预留）")
        yield b""  # pragma: no cover - 保持 async generator 形态

    async def list_voices(self) -> list[dict[str, Any]]:
        raise NotImplementedError("TTSProvider.list_voices 本期未实现（接口预留）")

    async def aclose(self) -> None:
        return None
