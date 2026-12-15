"""MCP Server（官方 ``mcp`` 包，stdio 传输）。

入口：``python -m asr_gateway.mcp``

提供 3 个工具（与 HTTP API 共用同一 Engine，鉴权与额度护栏行为完全一致）：
    * asr_transcribe(path, language?)       —— 本地音频文件走短音频通道（≤60s）
    * asr_transcribe_file(path|url, ...)    —— 长音频走录音文件识别通道
    * asr_get_usage()                       —— 各账号各业务额度使用情况

stdio 是本机进程入口，凭证从环境变量读取（ASR_GATEWAY_MCP_API_KEY，缺省回退
ASR_GATEWAY_API_KEY）。每次工具调用都走 engine.authorize_call()：校验令牌启用、
scope 与点数额度，并把真实用量计入 token_usage，和 HTTP 数据面完全同口径。

兼容性：mcp 1.x 的类名是 ``FastMCP``，2.x 改名为 ``MCPServer``（仍是官方推荐写法），
这里做双栈适配，避免因 SDK 大版本差异导致接入失败。
"""

from __future__ import annotations

import asyncio
import logging
import os
from pathlib import Path
from typing import Any

from .engine import get_engine
from .permits import permit_scope, commit_permit
from .errors import BadRequest, GatewayError, Unauthorized
from .uploads import audio_worker, local_slot, read_local

logger = logging.getLogger(__name__)

try:  # mcp >= 2.x
    from mcp.server.mcpserver import MCPServer as _Server  # type: ignore[import-not-found]

    _SERVER_API = 2
except Exception:  # pragma: no cover - mcp 1.x
    from mcp.server.fastmcp import FastMCP as _Server  # type: ignore[import-not-found]

    _SERVER_API = 1

mcp = _Server(
    "asr-gateway",
    instructions=(
        "多厂商 ASR 网关。所有工具都经过网关的「能力路由 + 免费额度护栏」，"
        "额度用尽会自动切换账号池内下一家；池内全部用尽会返回 QUOTA_EXCEEDED 而不是静默付费。"
    ),
)


def _error_payload(exc: GatewayError) -> dict[str, Any]:
    return {"ok": False, "error": exc.to_dict()["error"]}


def _authorize(engine: Any, capability: str | None) -> Any:
    """MCP 数据面鉴权：与 HTTP 的 require_capability 走同一条令牌校验链。"""
    raw = (
        os.environ.get("ASR_GATEWAY_MCP_API_KEY", "").strip()
        or os.environ.get("ASR_GATEWAY_API_KEY", "").strip()
        or None
    )
    if not raw:
        raise Unauthorized(
            "MCP 未配置调用凭证：请设置 ASR_GATEWAY_MCP_API_KEY（或 ASR_GATEWAY_API_KEY）"
        )
    return engine.authorize_call(raw, capability)


@mcp.tool()
async def asr_transcribe(path: str, language: str | None = None) -> dict[str, Any]:
    """识别本地短音频文件（≤60 秒），返回文本与所用账号。

    Args:
        path: 本地音频文件路径（wav/mp3/flac/pcm 等）
        language: 可选语言提示，例如 zh / en
    """
    file_path = Path(path).expanduser()
    if not file_path.is_file():
        return {"ok": False, "error": {"code": "BAD_REQUEST", "message": f"文件不存在：{file_path}"}}
    engine = get_engine()
    try:
        async with permit_scope(lambda: _authorize(engine, "short")) as permit:
            with local_slot(file_path, engine.service.settings.max_upload_mb) as size:
                data = await audio_worker(read_local, file_path, size)
                if not data:
                    raise BadRequest("上传的音频为空")
                result = await engine.service.transcribe_short(
                    data=data, filename=file_path.name, language=language
                )
                await commit_permit(permit, float(result.get("duration_seconds") or 0.0))
            return {"ok": True, **result}
    except GatewayError as exc:
        return _error_payload(exc)


@mcp.tool()
async def asr_transcribe_file(
    path: str | None = None, url: str | None = None, language: str | None = None
) -> dict[str, Any]:
    """识别长音频（本地文件或公网 URL），网关内部轮询厂商任务后同步返回。

    Args:
        path: 本地音频文件路径（与 url 二选一）
        url: 音频公网可访问 URL（与 path 二选一）
        language: 可选语言提示
    """
    data: bytes | None = None
    filename: str | None = None
    if path:
        file_path = Path(path).expanduser()
        if not file_path.is_file():
            return {"ok": False, "error": {"code": "BAD_REQUEST", "message": f"文件不存在：{file_path}"}}
        filename = file_path.name
    if not path and not url:
        return {"ok": False, "error": {"code": "BAD_REQUEST", "message": "必须提供 path 或 url"}}
    engine = get_engine()
    try:
        async with permit_scope(lambda: _authorize(engine, "file")) as permit:
            with local_slot(file_path if path else None, engine.service.settings.max_upload_mb) as size:
                if path:
                    data = await audio_worker(read_local, file_path, size)
                result = await engine.service.transcribe_file(data=data, url=url, filename=filename, language=language)
                await commit_permit(permit, float(result.get("duration_seconds") or 0.0))
            return {"ok": True, **result}
    except GatewayError as exc:
        return _error_payload(exc)


@mcp.tool()
async def asr_get_usage() -> dict[str, Any]:
    """查看账号池里每个账号每个业务的免费额度已用/剩余/重置日期（仅含当前令牌自身明细）。"""
    engine = get_engine()
    try:
        # 只读能力：走独立数据面令牌鉴权（不与管理面会话互通），不扣点、不计流水。
        async with permit_scope(lambda: _authorize(engine, None)) as permit:
            report = await asyncio.to_thread(engine.service.usage_report)
            token_id = getattr(permit, "token_id", None)
            if token_id is not None:
                view = await asyncio.to_thread(engine.tokens.usage_view, token_id=token_id)
                mine_tokens = [t for t in view.get("tokens", []) if t.get("id") == token_id]
                mine_biz = {t.get("business") for t in mine_tokens}
                report["tokens"] = mine_tokens
                report["businesses"] = [b for b in view.get("businesses", []) if b.get("business") in mine_biz]
            return {"ok": True, **report}
    except GatewayError as exc:
        return _error_payload(exc)


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    logger.info("启动 asr-gateway MCP Server（stdio，mcp server api v%s）", _SERVER_API)
    # 两条入口共用 Engine：首次工具调用时才加载配置，未配置时以工具错误呈现而不是进程崩溃
    try:
        mcp.run("stdio")
    except TypeError:  # pragma: no cover - 兼容 mcp 1.x 的关键字差异
        mcp.run()


if __name__ == "__main__":  # pragma: no cover
    main()
