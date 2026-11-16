"""FastAPI 应用：网关对外 API。

    POST /v1/asr/transcribe   multipart 短音频（≤60s）
    POST /v1/asr/file         长音频（multipart file 或 JSON {"url": ...}）
    WS   /v1/asr/stream       实时识别（客户端协议见 README）
    GET  /usage               各账号各业务额度使用情况
    GET  /health              健康检查 + 账号池/网络隔离/对账状态

鉴权：所有业务与 /usage 都需要请求头 ``X-API-Key``（WS 也支持 ``?api_key=`` 查询参数）。
错误：统一 ``{"error": {"code", "message", "details"?}}``。
启动：缺少厂商密钥 / 配置非法 → 直接启动失败（fail-fast），绝不带着半截配置对外服务。
"""

from __future__ import annotations

import logging
import signal
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, AsyncIterator

from fastapi import Depends, FastAPI, File, Form, Header, Request, UploadFile, WebSocket
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse

from . import __version__
from .engine import Engine, get_engine, set_engine
from .errors import BadRequest, ErrorCode, GatewayError, Unauthorized

logger = logging.getLogger(__name__)

API_KEY_HEADER = "X-API-Key"


def create_app(
    *,
    config_path: str | Path | None = None,
    db_path: str | Path | None = None,
    start_reconciler: bool = True,
) -> FastAPI:
    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        engine = Engine(config_path=config_path, db_path=db_path)
        app.state.engine = engine
        set_engine(engine)
        settings = engine.snapshot().settings
        if start_reconciler and settings.reconcile.enabled:
            engine.reconciler.start()
        # SIGHUP → 立即重载 providers.yaml（也可靠每请求 mtime 检测）
        try:
            import asyncio

            asyncio.get_running_loop().add_signal_handler(signal.SIGHUP, engine.on_sighup)
            logger.info("已注册 SIGHUP 热重载处理器")
        except (NotImplementedError, RuntimeError, ValueError, AttributeError):
            logger.debug("当前环境不支持 SIGHUP 处理器（不影响 mtime 热重载）")
        logger.info("asr-gateway %s 启动完成：providers=%s", __version__, [p.name for p in engine.snapshot().providers])
        try:
            yield
        finally:
            await engine.aclose()
            set_engine(None)

    app = FastAPI(
        title="ASR Gateway",
        version=__version__,
        description="多厂商 ASR 网关：厂商无关契约 + 免费额度护栏 + 协议转换",
        lifespan=lifespan,
    )

    # ------------------------------------------------------------------ #
    # 依赖：鉴权 + 配置热重载
    # ------------------------------------------------------------------ #
    def _engine(request: Request) -> Engine:
        engine: Engine | None = getattr(request.app.state, "engine", None)
        if engine is None:
            raise BadRequest("网关尚未完成初始化")
        engine.refresh_config()  # 每个请求顺手检查一次 providers.yaml 的 mtime
        return engine

    async def require_api_key(
        request: Request,
        x_api_key: str | None = Header(default=None, alias=API_KEY_HEADER),
    ) -> Engine:
        engine = _engine(request)
        if not engine.has_api_keys():
            raise Unauthorized(
                "网关未配置任何 API Key：请用 `python -m asr_gateway.apikeys create --name <名字>` 创建，"
                "或设置环境变量 ASR_GATEWAY_API_KEY。默认拒绝，不提供匿名访问。"
            )
        if not engine.authorize(x_api_key):
            raise Unauthorized("API Key 缺失或无效（请求头 X-API-Key）")
        return engine

    # ------------------------------------------------------------------ #
    # 错误处理
    # ------------------------------------------------------------------ #
    @app.exception_handler(GatewayError)
    async def _gateway_error(request: Request, exc: GatewayError) -> JSONResponse:
        return JSONResponse(exc.to_dict(), status_code=exc.status_code)

    @app.exception_handler(RequestValidationError)
    async def _validation_error(request: Request, exc: RequestValidationError) -> JSONResponse:
        err = GatewayError(
            ErrorCode.BAD_REQUEST,
            "请求参数校验失败：" + "; ".join(str(e.get("msg")) for e in exc.errors()),
            details={"errors": exc.errors()[:5]},
        )
        return JSONResponse(err.to_dict(), status_code=400)

    @app.exception_handler(Exception)
    async def _unhandled(request: Request, exc: Exception) -> JSONResponse:  # pragma: no cover
        logger.exception("未处理异常：%s %s", request.method, request.url.path)
        err = GatewayError(ErrorCode.INTERNAL_ERROR, f"网关内部错误：{type(exc).__name__}")
        return JSONResponse(err.to_dict(), status_code=500)

    # ------------------------------------------------------------------ #
    # 路由
    # ------------------------------------------------------------------ #
    @app.get("/health")
    async def health(request: Request) -> dict[str, Any]:
        engine: Engine | None = getattr(request.app.state, "engine", None)
        if engine is None:
            return {"status": "starting"}
        engine.refresh_config()
        return engine.health()

    @app.get("/usage")
    async def usage(engine: Engine = Depends(require_api_key)) -> dict[str, Any]:
        return engine.service.usage_report()

    @app.post("/v1/asr/transcribe")
    async def transcribe(
        request: Request,
        file: UploadFile = File(..., description="短音频文件（≤60s）"),
        language: str | None = Form(default=None),
        format: str | None = Form(default=None, description="可选：wav/pcm/mp3…（不填则按魔数/后缀推断）"),
        sample_rate: int | None = Form(default=None, description="裸 PCM 必填采样率"),
        engine: Engine = Depends(require_api_key),
    ) -> dict[str, Any]:
        data = await file.read()
        if not data:
            raise BadRequest("上传的音频为空")
        return await engine.service.transcribe_short(
            data=data,
            filename=file.filename,
            content_type=file.content_type,
            language=language,
            declared_format=format,
            sample_rate=sample_rate,
        )

    @app.post("/v1/asr/file")
    async def transcribe_file(
        request: Request,
        file: UploadFile | None = File(default=None),
        url: str | None = Form(default=None),
        language: str | None = Form(default=None),
        format: str | None = Form(default=None),
        engine: Engine = Depends(require_api_key),
    ) -> dict[str, Any]:
        # 也支持纯 JSON 请求体：{"url": "...", "language": "zh"}
        content_type = (request.headers.get("content-type") or "").split(";")[0].strip().lower()
        if content_type == "application/json":
            try:
                body = await request.json()
            except Exception as exc:  # noqa: BLE001
                raise BadRequest("请求体不是合法 JSON") from exc
            if not isinstance(body, dict):
                raise BadRequest("请求体必须是 JSON 对象")
            url = url or body.get("url")
            language = language or body.get("language")
            format = format or body.get("format")
        data = await file.read() if file is not None else None
        if not data and not url:
            raise BadRequest("必须提供音频文件（multipart 字段 file）或音频 URL（url 字段）")
        return await engine.service.transcribe_file(
            data=data,
            url=url,
            filename=file.filename if file is not None else None,
            content_type=file.content_type if file is not None else None,
            language=language,
            declared_format=format,
        )

    @app.websocket("/v1/asr/stream")
    async def stream(websocket: WebSocket) -> None:
        engine: Engine | None = getattr(websocket.app.state, "engine", None)
        if engine is None:
            await websocket.close(code=1011)
            return
        engine.refresh_config()
        api_key = websocket.headers.get(API_KEY_HEADER) or websocket.query_params.get("api_key")
        if not engine.has_api_keys() or not engine.authorize(api_key):
            await websocket.accept()  # 先 accept 才能把结构化错误发回去
            await websocket.send_json(
                {
                    "type": "error",
                    "error": {
                        "code": str(ErrorCode.UNAUTHORIZED),
                        "message": "API Key 缺失或无效（请求头 X-API-Key 或查询参数 api_key）",
                    },
                }
            )
            await websocket.close(code=1008)
            return
        await websocket.accept()
        await engine.service.stream(websocket)

    return app


app = create_app()
