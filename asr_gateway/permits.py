"""许可的阻塞事务在线程执行，鉴权/结算返回前不能与归还并发。"""
from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from typing import Any, AsyncIterator, Callable

from anyio import CancelScope, to_thread


async def _transaction(fn: Callable[[], None]) -> None:
    # AnyIO 默认线程限制器提供并发上限。只保护单次 DB 操作，不屏蔽识别期间的取消。
    # asyncio 原生 task.cancel() 也要等已提交的短事务退出，再进入 finally。
    with CancelScope(shield=True):
        job = asyncio.create_task(to_thread.run_sync(fn))
        cancelled = None
        while not job.done():
            try:
                await asyncio.shield(job)
            except asyncio.CancelledError as exc:
                # 客户端断开与网关关闭可能各取消一次；不能在许可交接前退出。
                cancelled = exc
        job.result()
        if cancelled is not None:
            raise cancelled


@asynccontextmanager
async def permit_scope(authorize: Callable[[], Any] | None) -> AsyncIterator[Any]:
    if authorize is None:
        yield None
        return
    permit = None

    def acquire() -> None:
        nonlocal permit
        permit = authorize()

    def release() -> None:
        try:
            permit.release()
        finally:
            permit.release_stream()

    try:
        await _transaction(acquire)
        yield permit
    finally:
        if permit is not None:
            await _transaction(release)


async def commit_permit(permit: Any, seconds: float) -> None:
    await _transaction(lambda: permit.commit(seconds=seconds))
