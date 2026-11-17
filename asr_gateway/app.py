"""FastAPI 应用：网关对外 API、管理面、同进程控制台。

    POST /v1/asr/transcribe   multipart 短音频（≤60s），令牌 scope 含 short
    POST /v1/asr/file         长音频，令牌 scope 含 file
    WS   /v1/asr/stream       实时识别，令牌 scope 含 stream（查询参数 api_key 亦可）
    GET  /usage               厂商额度 + 令牌/业务用量
    GET  /health              健康检查（不鉴权）
    GET  /favicon.ico         标签图标（不鉴权）
    GET  /favicon.svg         标签图标（不鉴权）
    /admin/api/tokens         管理面，只认 Authorization: Bearer <ADMIN_TOKEN>
    GET / 与 GET /web         单文件控制台

数据面与管理面从鉴权到路由分开。agent 令牌访问 /admin/api 一律 403。
错误：统一 ``{"error": {"code", "message", "details"?}}``。
"""

from __future__ import annotations

import logging
import signal
from contextlib import asynccontextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any, AsyncIterator

from fastapi import Depends, FastAPI, File, Form, Header, Request, UploadFile, WebSocket
from fastapi.exceptions import RequestValidationError
from fastapi.responses import HTMLResponse, JSONResponse, Response

from . import __version__
from .engine import Engine, get_engine, set_engine
from .errors import BadRequest, ErrorCode, Forbidden, GatewayError, NotFound, Unauthorized
from .tokens import parse_bearer, parse_create, parse_patch, secret_equal

logger = logging.getLogger(__name__)

API_KEY_HEADER = "X-API-Key"
_STATIC_DIR = Path(__file__).resolve().parent / "static"
_CONSOLE_PATH = _STATIC_DIR / "console.html"
_FAVICON_SVG_PATH = _STATIC_DIR / "favicon.svg"
_FAVICON_ICO_PATH = _STATIC_DIR / "favicon.ico"


@dataclass
class _Call:
    engine: Engine
    permit: Any


def _usage_payload(engine: Engine) -> dict[str, Any]:
    report = engine.service.usage_report()
    report.update(engine.tokens.usage_view())
    return report


def create_app(
    *,
    config_path: str | Path | None = None,
    db_path: str | Path | None = None,
    start_reconciler: bool = True,
    admin_token_path: str | Path | None = None,
) -> FastAPI:
    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        engine = Engine(config_path=config_path, db_path=db_path, admin_token_path=admin_token_path)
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

    console_html = _CONSOLE_PATH.read_text(encoding="utf-8")
    # 图标在进程内固定，路由不接收路径参数，避免把静态目录做成可遍历的文件服务。
    favicon_svg = _FAVICON_SVG_PATH.read_bytes()
    favicon_ico = _FAVICON_ICO_PATH.read_bytes()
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

    def require_capability(capability: str | None):
        """数据面依赖：令牌校验链。管理令牌不能从这里进来。"""

        async def dependency(
            request: Request,
            x_api_key: str | None = Header(default=None, alias=API_KEY_HEADER),
        ) -> _Call:
            engine = _engine(request)
            permit = engine.authorize_call(x_api_key, capability)
            return _Call(engine=engine, permit=permit)

        return dependency

    async def require_admin(
        request: Request,
        authorization: str | None = Header(default=None),
        x_api_key: str | None = Header(default=None, alias=API_KEY_HEADER),
    ) -> Engine:
        """管理面。agent 凭证（头或 Bearer）一律 403，没有管理令牌则 401。"""
        engine = _engine(request)
        bearer = parse_bearer(authorization)
        if engine.is_agent_credential(x_api_key) or engine.is_agent_credential(bearer):
            raise Forbidden("agent 令牌不能访问管理接口")
        if bearer and secret_equal(bearer, engine.admin_token):
            return engine
        raise Unauthorized("缺少或无效的管理令牌（请求头 Authorization: Bearer）")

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
    async def usage(
        request: Request,
        x_api_key: str | None = Header(default=None, alias=API_KEY_HEADER),
        authorization: str | None = Header(default=None),
    ) -> dict[str, Any]:
        engine = _engine(request)
        bearer = parse_bearer(authorization)
        # 控制台只带管理令牌。带了 Authorization 且没有 agent key 时，按管理令牌判断。
        if authorization and not x_api_key:
            if bearer and secret_equal(bearer, engine.admin_token) and not engine.is_agent_credential(bearer):
                return _usage_payload(engine)
            raise Unauthorized("缺少或无效的管理令牌（请求头 Authorization: Bearer）")
        permit = engine.authorize_call(x_api_key, None)
        try:
            return _usage_payload(engine)
        finally:
            permit.release()
            permit.release_stream()

    @app.post("/v1/asr/transcribe")
    async def transcribe(
        request: Request,
        file: UploadFile = File(..., description="短音频文件（≤60s）"),
        language: str | None = Form(default=None),
        format: str | None = Form(default=None, description="可选：wav/pcm/mp3…（不填则按魔数/后缀推断）"),
        sample_rate: int | None = Form(default=None, description="裸 PCM 必填采样率"),
        call: _Call = Depends(require_capability("short")),
    ) -> dict[str, Any]:
        try:
            data = await file.read()
            if not data:
                raise BadRequest("上传的音频为空")
            result = await call.engine.service.transcribe_short(
                data=data,
                filename=file.filename,
                content_type=file.content_type,
                language=language,
                declared_format=format,
                sample_rate=sample_rate,
            )
            call.permit.commit()
            return result
        finally:
            call.permit.release()
            call.permit.release_stream()

    @app.post("/v1/asr/file")
    async def transcribe_file(
        request: Request,
        file: UploadFile | None = File(default=None),
        url: str | None = Form(default=None),
        language: str | None = Form(default=None),
        format: str | None = Form(default=None),
        call: _Call = Depends(require_capability("file")),
    ) -> dict[str, Any]:
        try:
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
            result = await call.engine.service.transcribe_file(
                data=data,
                url=url,
                filename=file.filename if file is not None else None,
                content_type=file.content_type if file is not None else None,
                language=language,
                declared_format=format,
            )
            call.permit.commit()
            return result
        finally:
            call.permit.release()
            call.permit.release_stream()

    @app.websocket("/v1/asr/stream")
    async def stream(websocket: WebSocket) -> None:
        engine: Engine | None = getattr(websocket.app.state, "engine", None)
        if engine is None:
            await websocket.close(code=1011)
            return
        engine.refresh_config()
        api_key = websocket.headers.get(API_KEY_HEADER) or websocket.query_params.get("api_key")
        # 缺 key 或库里根本没有这把令牌：立刻拒绝，不等 start 帧（保持既有客户端契约）。
        # 令牌在库但 scope / 额度 / 并发不通过：等 start 帧读完再拒绝，且不把音频转给厂商。
        if not api_key or not engine.credential_exists(api_key):
            await websocket.accept()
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
        await engine.service.stream(
            websocket,
            authorize=lambda: engine.authorize_call(api_key, "stream"),
        )

    # ------------------------------------------------------------------ #
    # 管理面（与 agent 令牌隔离）
    # ------------------------------------------------------------------ #
    @app.get("/admin/api/tokens")
    async def list_tokens(engine: Engine = Depends(require_admin)) -> dict[str, Any]:
        return {"tokens": engine.tokens.usage_view()["tokens"]}

    @app.post("/admin/api/tokens")
    async def create_token(request: Request, engine: Engine = Depends(require_admin)) -> JSONResponse:
        try:
            body = await request.json()
        except Exception as exc:  # noqa: BLE001
            raise BadRequest("请求体不是合法 JSON") from exc
        created = engine.tokens.issue(**parse_create(body))
        return JSONResponse(created, status_code=201)

    @app.patch("/admin/api/tokens/{token_id}")
    async def patch_token(
        token_id: int,
        request: Request,
        engine: Engine = Depends(require_admin),
    ) -> dict[str, Any]:
        try:
            body = await request.json()
        except Exception as exc:  # noqa: BLE001
            raise BadRequest("请求体不是合法 JSON") from exc
        updated = engine.tokens.update(token_id, parse_patch(body))
        if updated is None:
            raise NotFound("令牌不存在")
        return updated

    @app.delete("/admin/api/tokens/{token_id}")
    async def delete_token(token_id: int, engine: Engine = Depends(require_admin)) -> dict[str, Any]:
        if not engine.tokens.revoke(token_id):
            raise NotFound("令牌不存在")
        return {"id": token_id, "revoked": True}

    # ------------------------------------------------------------------ #
    # 浏览器图标（不鉴权。浏览器会匿名请求，不能走令牌或管理令牌）
    # ------------------------------------------------------------------ #
    @app.get("/favicon.svg", include_in_schema=False)
    async def favicon_svg_route() -> Response:
        return Response(content=favicon_svg, media_type="image/svg+xml")

    @app.get("/favicon.ico", include_in_schema=False)
    async def favicon_ico_route() -> Response:
        return Response(content=favicon_ico, media_type="image/x-icon")

    # ------------------------------------------------------------------ #
    # 控制台（同进程静态页，请求自己带管理令牌）
    # ------------------------------------------------------------------ #
    def _console() -> HTMLResponse:
        return HTMLResponse(console_html, headers={"Cache-Control": "no-store"})

    @app.get("/", include_in_schema=False)
    async def console_root() -> HTMLResponse:
        return _console()

    @app.get("/web", include_in_schema=False)
    async def console_web() -> HTMLResponse:
        return _console()

    return app


app = create_app()
