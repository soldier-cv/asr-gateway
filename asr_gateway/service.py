"""服务编排层：把「网关 API 语义」翻译成「能力调用 + 额度护栏 + 路由」。

三个能力入口：
    * short：同步短音频，先做 ≤60s 硬护栏（AUDIO_TOO_LONG），再路由；
    * file ：长音频，网关内部轮询厂商任务，对外仍是一次同步等待（带超时）；
    * stream：实时 WS，客户端协议见 README「实时识别（WS）客户端协议」。
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
from typing import Any

from fastapi import WebSocket

from .audio import AudioInfo, probe
from .config import ConfigManager, Settings
from .errors import (
    AudioTooLong,
    BadRequest,
    ErrorCode,
    GatewayError,
    ProviderError,
    ProviderTimeout,
    ProviderUnavailable,
    RemoteQuotaExhausted,
    QuotaExceeded,
)
from .providers.base import AudioInput, StreamConfig, StreamEventType
from .quota import QuotaManager
from .router import Router
from .uploads import byte_limit
from .permits import permit_scope, commit_permit

logger = logging.getLogger(__name__)

_MB = 1024 * 1024


class ASRService:
    def __init__(self, config: ConfigManager, quota: QuotaManager, router: Router) -> None:
        self.config = config
        self.quota = quota
        self.router = router

    @property
    def settings(self) -> Settings:
        return self.config.snapshot().settings

    # ------------------------------------------------------------------ #
    # short
    # ------------------------------------------------------------------ #
    async def transcribe_short(
        self,
        *,
        data: bytes,
        filename: str | None = None,
        content_type: str | None = None,
        language: str | None = None,
        declared_format: str | None = None,
        sample_rate: int | None = None,
    ) -> dict[str, Any]:
        settings = self.settings
        self._check_size(data, settings)
        info = probe(
            data,
            filename=filename,
            content_type=content_type,
            declared_format=declared_format,
            sample_rate=sample_rate,
        )
        self._enforce_short_limit(info, settings)
        audio = AudioInput(
            data=data,
            format=info.format,
            sample_rate=sample_rate or info.sample_rate,
            channels=info.channels or 1,
            language=language,
            duration_seconds=info.seconds,
            content_type=content_type,
            filename=filename,
        )
        outcome = await self.router.execute(
            "short",
            lambda provider: provider.transcribe_short(audio),
            estimate_base=info.seconds if info.exact else 0.0,
        )
        payload = outcome.result.as_dict()
        payload["attempts"] = [a.as_dict() for a in outcome.attempts]
        payload["audio"] = info.as_dict()
        return payload

    # ------------------------------------------------------------------ #
    # file
    # ------------------------------------------------------------------ #
    async def transcribe_file(
        self,
        *,
        data: bytes | None = None,
        url: str | None = None,
        filename: str | None = None,
        content_type: str | None = None,
        language: str | None = None,
        declared_format: str | None = None,
    ) -> dict[str, Any]:
        settings = self.settings
        if not data and not url:
            raise BadRequest("必须提供音频文件（multipart file）或音频 URL（url 字段）")
        info: AudioInfo | None = None
        fmt = declared_format or "wav"
        if data:
            self._check_size(data, settings)
            info = probe(data, filename=filename, content_type=content_type, declared_format=declared_format)
            fmt = info.format
        audio = AudioInput(
            data=data,
            url=url,
            format=fmt,
            language=language,
            duration_seconds=info.seconds if info else None,
            content_type=content_type,
            filename=filename,
        )
        loop = asyncio.get_running_loop()
        deadline = loop.time() + settings.file_timeout_seconds
        try:
            # 换账号也不能重置长录音的总超时。
            async with asyncio.timeout_at(deadline):
                outcome = await self.router.execute(
                    "file",
                    lambda provider: provider.transcribe_file(audio, timeout=deadline - loop.time()),
                    estimate_base=(info.seconds if info else 0.0),
                )
        except TimeoutError as exc:
            raise ProviderTimeout("长音频识别总等待超时") from exc
        payload = outcome.result.as_dict()
        payload["attempts"] = [a.as_dict() for a in outcome.attempts]
        if info:
            payload["audio"] = info.as_dict()
        return payload

    # ------------------------------------------------------------------ #
    # stream
    # ------------------------------------------------------------------ #
    async def stream(self, websocket: WebSocket, *, authorize: Any = None) -> None:
        """客户端 WS 会话：握手 → 令牌校验 → 选账号 → 双向转发 → 计量。

        ``authorize`` 在读完 start 帧之后才调用。校验失败只回 error 并关闭，
        不会打开厂商会话，因此 start 之后到达的音频不会被转发。
        """
        settings = self.settings
        try:
            handshake = await self._read_handshake(websocket, settings)
        except GatewayError as exc:
            await self._safe_send(websocket, {"type": "error", "error": exc.to_dict()["error"]})
            await self._safe_close(websocket)
            return

        try:
            async with permit_scope(authorize) as permit:
                await self._stream_session(websocket, settings, handshake, permit)
        except GatewayError as exc:
            await self._safe_send(websocket, {"type": "error", "error": exc.to_dict()["error"]})
            await self._safe_close(websocket)

    async def _stream_session(
        self, websocket: WebSocket, settings: Settings, handshake: dict[str, Any], permit: Any
    ) -> None:
        config = StreamConfig(
            audio_format=handshake.get("format", "pcm"),
            sample_rate=int(handshake.get("sample_rate", 16000) or 16000),
            channels=int(handshake.get("channels", 1) or 1),
            bits=int(handshake.get("bits", 16) or 16),
            language=handshake.get("language"),
        )
        pool = self.config.snapshot()
        eligible, exhausted, _ = await self.router.candidates_async("stream", pool=pool)
        if not eligible:
            error = (
                QuotaExceeded(
                    "实时识别：账号池内没有可用额度",
                    details={"biz": "stream"},
                )
                if exhausted
                else ProviderUnavailable("实时识别：账号池内没有支持 stream 能力的账号")
            )
            await self._safe_send(websocket, {"type": "error", "error": error.to_dict()["error"]})
            await self._safe_close(websocket)
            return

        reasons: list[str] = []
        for spec, _rem in eligible:
            provider = self.router.registry.get(spec, pool.settings)
            try:
                session = provider.open_stream(config)
            except Exception as exc:  # noqa: BLE001 - 建会话失败也计入尝试，继续下一家
                reasons.append(f"{spec.name}: 打开会话失败：{type(exc).__name__}: {exc}")
                logger.exception("实时识别账号 %s 打开会话失败", spec.name)
                continue
            # 按配置的保守估算预占时长：真实时长要到会话结束才知道，固定 1 秒会让
            # 并发长流几乎不受厂商月度额度约束（详见 config.Settings.stream_reserve_seconds）。
            reservation = await self.quota.reserve(
                spec, "stream", estimate_base=settings.stream_reserve_seconds
            )
            if reservation is None:
                reasons.append(f"{spec.name}: 额度预占失败")
                await self._safe_session_close(session)
                continue
            try:
                try:
                    await session.start()
                except RemoteQuotaExhausted as exc:
                    reasons.append(f"{spec.name}: 厂商回报额度用尽：{exc.message}")
                    logger.warning("实时识别账号 %s 厂商额度用尽，校准并尝试下一家：%s", spec.name, exc.message)
                    await asyncio.to_thread(self.router._calibrate_exhausted, spec, "stream")
                    continue
                except ProviderError as exc:
                    reasons.append(f"{spec.name}: {exc.message}")
                    logger.warning("实时识别账号 %s 连接失败（retryable=%s）：%s", spec.name, exc.retryable, exc.message)
                    if not exc.retryable:
                        # 永久性配置/参数错误换谁都没用，不能靠 failover 掩盖。
                        await self._safe_send(websocket, {"type": "error", "error": exc.to_dict()["error"]})
                        await self._safe_close(websocket)
                        return
                    continue
                # 连接已建立：告知客户端由谁提供服务。令牌点数在会话结束后按真实时长入账。
                await self._safe_send(
                    websocket, {"type": "ready", "provider": spec.name, "provider_type": spec.type}
                )
                try:
                    text = await self._pump(websocket, session, settings)
                except ProviderError as exc:
                    await self._safe_send(websocket, {"type": "error", "error": exc.to_dict()["error"]})
                    await self._safe_close(websocket)
                    return
                seconds = max(0.0, float(getattr(session, "audio_seconds", 0.0)))
                if permit is not None:
                    await commit_permit(permit, seconds)
                await self.quota.commit(reservation, actual_base=seconds, duration_seconds=seconds)
                if text is None:
                    await self._safe_close(websocket)
                    return
                await self._safe_send(
                    websocket,
                    {
                        "type": "final",
                        "text": text,
                        "provider": spec.name,
                        "duration_seconds": round(seconds, 3),
                    },
                )
                await self._safe_close(websocket)
                return
            except Exception as exc:  # noqa: BLE001 - 非 ProviderError（如 WS 断连）也不能泄漏预占
                reasons.append(f"{spec.name}: {type(exc).__name__}: {exc}")
                logger.exception("实时识别账号 %s 会话异常", spec.name)
                err = ProviderUnavailable(f"实时识别账号 {spec.name} 会话异常：{exc}")
                await self._safe_send(websocket, {"type": "error", "error": err.to_dict()["error"]})
                await self._safe_close(websocket)
                return
            finally:
                try:
                    await self._safe_session_close(session)
                finally:
                    # 关闭被取消时也归还未结算预占。
                    await self.quota.release(reservation)

        error = ProviderUnavailable(
            "实时识别：账号池内所有账号连接失败：\n" + "\n".join(f"- {r}" for r in reasons),
            details={"biz": "stream", "attempts": reasons},
        )
        await self._safe_send(websocket, {"type": "error", "error": error.to_dict()["error"]})
        await self._safe_close(websocket)

    async def _read_handshake(self, websocket: WebSocket, settings: Settings) -> dict[str, Any]:
        try:
            message = await asyncio.wait_for(
                websocket.receive(), timeout=max(5.0, settings.stream_idle_timeout_seconds)
            )
        except asyncio.TimeoutError as exc:
            raise ProviderTimeout("实时识别：等待 start 控制帧超时") from exc
        if message.get("type") == "websocket.disconnect":
            raise BadRequest("客户端在发送 start 帧前断开")
        raw = message.get("text")
        if not raw:
            raise BadRequest('第一帧必须是 JSON 控制帧：{"type":"start", ...}')
        try:
            payload = json.loads(raw)
        except json.JSONDecodeError as exc:
            raise BadRequest("start 帧不是合法 JSON") from exc
        if payload.get("type") != "start":
            raise BadRequest('第一帧必须是 {"type":"start"}')
        return payload

    async def _pump(self, websocket: WebSocket, session: Any, settings: Settings) -> str | None:
        """仅 end 等待厂商收尾；None 表示取消或断开，照常结算已发送音频但不回 final。"""
        segments: list[str] = []
        partial = ""
        final = ""
        idle = max(0.001, settings.stream_idle_timeout_seconds)

        async def upstream() -> bool:
            try:
                async with asyncio.timeout(idle) as timer:
                    while True:
                        message = await websocket.receive()
                        if message.get("type") == "websocket.disconnect":
                            return False
                        chunk = message.get("bytes")
                        if chunk:
                            await session.send_audio(chunk)
                            timer.reschedule(asyncio.get_running_loop().time() + idle)
                            continue
                        try:
                            payload = json.loads(message.get("text") or "{}")
                        except json.JSONDecodeError:
                            continue
                        kind = payload.get("type") if isinstance(payload, dict) else None
                        if kind == "cancel":
                            return False
                        if kind == "end":
                            await session.finish()
                            return True
            except TimeoutError as exc:
                raise ProviderTimeout("实时识别：音频流空闲超时") from exc

        async def downstream() -> None:
            nonlocal partial, final
            while True:
                event = await session.receive()
                if event is None:
                    return
                if event.type == StreamEventType.FINAL:
                    # 由上层统一发送一次带时长的 final，避免取消时仍透传结果。
                    final = event.text
                    return
                if event.type == StreamEventType.SEGMENT and event.text:
                    segments.append(event.text)
                elif event.type == StreamEventType.PARTIAL and event.text:
                    partial = event.text
                await self._safe_send(websocket, event.as_dict())
                if event.finished:
                    return

        up = asyncio.create_task(upstream(), name="asr-ws-upstream")
        down = asyncio.create_task(downstream(), name="asr-ws-downstream")
        try:
            done, _ = await asyncio.wait({up, down}, return_when=asyncio.FIRST_COMPLETED)
            if up in done and not up.result():
                return None
            if down in done:
                down.result()
            else:
                try:
                    await asyncio.wait_for(down, timeout=idle)
                except TimeoutError:
                    logger.warning("实时识别：等待厂商 final 超时，按已收到结果收尾")
            return final or "".join(segments) or partial
        finally:
            for task in (up, down):
                if not task.done():
                    task.cancel()
            await asyncio.gather(up, down, return_exceptions=True)

    # ------------------------------------------------------------------ #
    # 工具
    # ------------------------------------------------------------------ #
    @staticmethod
    def _check_size(data: bytes, settings: Settings) -> None:
        limit = byte_limit(settings.max_upload_mb)
        if limit > 0 and len(data) > limit:
            raise BadRequest(
                f"音频过大：{len(data) / _MB:.1f}MB 超过上限 {settings.max_upload_mb:.0f}MB",
                details={"size_bytes": len(data), "max_mb": settings.max_upload_mb},
            )

    @staticmethod
    def _enforce_short_limit(info: AudioInfo, settings: Settings) -> None:
        # 压缩格式的字节数反推会严重低估时长（如 120s/6kbps Opus 只有约 90KB），
        # 靠估算值放行等于把超长音频发给厂商并计费。护栏必须默认拒绝。
        if not info.exact:
            raise BadRequest(
                f"短音频通道无法可靠判定 [{info.format}] 的时长，已拒绝以防止超长音频外发。"
                "请改用 POST /v1/asr/file，或提供 WAV / FLAC / PCM 等可精确解析的格式。",
                details={
                    "format": info.format,
                    "estimated_seconds": round(info.seconds, 3),
                    "suggest": "POST /v1/asr/file",
                },
            )
        limit = settings.short_max_seconds
        if info.seconds > limit:
            raise AudioTooLong(
                f"短音频通道仅支持 ≤{limit:.0f} 秒音频（本次约 {info.seconds:.1f} 秒"
                f"{'' if info.exact else '，估计值'}）。请改用 POST /v1/asr/file 走长音频异步识别通道。",
                details={
                    "duration_seconds": round(info.seconds, 3),
                    "limit_seconds": limit,
                    "exact": info.exact,
                    "suggest": "POST /v1/asr/file",
                },
            )

    @staticmethod
    async def _safe_send(websocket: WebSocket, payload: dict[str, Any]) -> None:
        try:
            await websocket.send_json(payload)
        except Exception:  # noqa: BLE001 - 客户端可能已断开
            pass

    @staticmethod
    async def _safe_close(websocket: WebSocket) -> None:
        try:
            await websocket.close()
        except Exception:  # noqa: BLE001
            pass

    @staticmethod
    async def _safe_session_close(session: Any) -> None:
        """关闭厂商会话。异常不能影响额度预占的归还（在 finally 里调用）。"""
        try:
            await session.close()
        except Exception:  # noqa: BLE001
            pass

    # ------------------------------------------------------------------ #
    # 报表
    # ------------------------------------------------------------------ #
    def usage_report(self) -> dict[str, Any]:
        report = self.quota.report()
        pool = self.config.snapshot()
        report["config"] = {
            # 与 /health 一致：不向数据面暴露服务端绝对文件路径。
            "source": pool.source_path.name,
            "revision": pool.revision,
            "loaded_at": int(pool.loaded_at),
            "provider_count": len(pool.providers),
        }
        report["reconciled_at"] = int(time.time())
        return report
