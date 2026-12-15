"""上传预算按进程共享；HTTP 在 multipart 解析前计数，MCP 在读取磁盘前预占。"""
from __future__ import annotations

import asyncio
import threading
from contextlib import contextmanager
from contextvars import ContextVar
from pathlib import Path
from typing import Any, Iterator

from starlette.datastructures import Headers, UploadFile
from starlette.formparsers import MultiPartException
from starlette.responses import JSONResponse
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from .errors import BadRequest, ConcurrentLimit, GatewayError

_MB = 1024 * 1024
_FORM_ALLOWANCE = 64 * 1024
_lock = threading.Lock()
_inflight = 0


def byte_limit(max_mb: float) -> int:
    # 兼容旧库中未设正数的配置：使用默认安全值，不允许无限制读取。
    return max(1, int(max_mb * _MB)) if max_mb > 0 else 100 * _MB


def _too_large(limit: int, size: int) -> BadRequest:
    return BadRequest("音频过大，超过上传上限", details={"size_bytes": size, "max_mb": limit / _MB})


class _Lease:
    def __init__(self, limit: int):
        self.capacity = limit + _FORM_ALLOWANCE
        self.size = 0
        self.refs = 1

    def reserve(self, size: int) -> None:
        global _inflight
        # 最少占一个小请求的位置，URL 请求也不无限堆积。
        size = max(size, min(_MB, self.capacity // 16))
        with _lock:
            extra = max(0, size - self.size)
            if _inflight + extra > self.capacity:
                raise ConcurrentLimit("在途音频过多，请稍后重试")
            _inflight += extra
            self.size += extra

    def release(self) -> None:
        global _inflight
        with _lock:
            self.refs -= 1
            if not self.refs:
                _inflight -= self.size


_current: ContextVar[_Lease | None] = ContextVar("audio_lease", default=None)


@contextmanager
def upload_slot(limit: int, size: int = 0) -> Iterator[_Lease]:
    lease = _Lease(limit)
    lease.reserve(size)
    token = _current.set(lease)
    try:
        yield lease
    finally:
        _current.reset(token)
        lease.release()


async def audio_worker(fn: Any, *args: Any) -> Any:
    """同步 SDK 无法被协程取消；工作线程实际退出前不能归还它仍占用的预算。"""
    lease = _current.get()
    if lease is None:
        return await asyncio.to_thread(fn, *args)

    def worker() -> Any:
        with _lock:
            if not lease.refs:
                raise asyncio.CancelledError
            lease.refs += 1
        try:
            return fn(*args)
        finally:
            lease.release()

    return await asyncio.to_thread(worker)


async def read_upload(file: UploadFile, max_mb: float) -> bytes:
    limit = byte_limit(max_mb)
    if file.size is not None and file.size > limit:
        raise _too_large(limit, file.size)
    expected = limit if file.size is None else file.size
    data = await file.read(expected + 1)
    if len(data) > expected:
        raise _too_large(expected, len(data))
    return data


def read_local(path: Path, size: int) -> bytes:
    try:
        with path.open("rb") as stream:
            data = stream.read(size + 1)
    except OSError as exc:
        raise BadRequest("读取音频文件失败") from exc
    if len(data) != size:
        raise BadRequest("文件大小已变化，请重试")
    return data


@contextmanager
def local_slot(path: Path | None, max_mb: float) -> Iterator[int]:
    limit = byte_limit(max_mb)
    try:
        size = path.stat().st_size if path else 0
    except OSError as exc:
        raise BadRequest("读取音频文件失败") from exc
    if size > limit:
        raise _too_large(limit, size)
    with upload_slot(limit, size):
        yield size


class UploadMiddleware:
    """限实际请求体，拒绝时仍让 multipart 解析器关闭已落盘的临时文件。"""

    def __init__(self, app: ASGIApp):
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or scope["method"] != "POST" or scope["path"].removeprefix(scope.get("root_path", "")) not in (
            "/v1/asr/transcribe", "/v1/asr/file"
        ):
            await self.app(scope, receive, send)
            return
        settings = scope["app"].state.engine.service.settings
        limit = byte_limit(settings.max_upload_mb)
        headers = Headers(scope=scope)
        multipart = headers.get("content-type", "").lower().startswith("multipart/form-data")
        max_body = (limit if multipart else 0) + _FORM_ALLOWANCE
        seen = 0
        rejected: GatewayError | None = None

        async def guarded_receive() -> Message:
            nonlocal seen, rejected
            message = await receive()
            seen += len(message.get("body", b""))
            try:
                if seen > max_body:
                    raise _too_large(limit, seen)
                lease.reserve(seen)
            except GatewayError as exc:
                rejected = exc
                raise MultiPartException(exc.message) from exc
            return message

        async def guarded_send(message: Message) -> None:
            if rejected is None:
                await send(message)

        try:
            declared = headers.get("content-length", "")
            if declared.isdecimal() and (len(declared) > 20 or int(declared) > max_body):
                raise BadRequest("请求体超过上传上限")
            with upload_slot(limit) as lease:
                await self.app(scope, guarded_receive, guarded_send)
        except GatewayError as exc:
            rejected = exc
        if rejected is not None:
            await JSONResponse(rejected.to_dict(), status_code=rejected.status_code)(scope, receive, send)
