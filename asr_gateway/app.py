"""FastAPI 应用：网关对外 API、管理面、同进程控制台。

    POST /v1/asr/transcribe   multipart 短音频（≤60s），令牌 scope 含 short
    POST /v1/asr/file         长音频，令牌 scope 含 file
    WS   /v1/asr/stream       实时识别，令牌 scope 含 stream（查询参数 api_key 亦可）
    GET  /usage               厂商额度 + 令牌/业务用量
    GET  /health              健康检查（不鉴权）
    GET  /favicon.ico         标签图标（不鉴权）
    GET  /favicon.svg         标签图标（不鉴权）
    /admin/api/tokens         管理面：仅登录会话 Cookie（无静态管理令牌）
    GET / 与 GET /web         单文件控制台

数据面与管理面从鉴权到路由分开。agent 令牌访问 /admin/api 一律 403。
错误：统一 ``{"error": {"code", "message", "details"?}}``。
"""

from __future__ import annotations

import logging
import os
import signal
import time
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import date, datetime, time as dtime, timedelta
from pathlib import Path
from typing import Any, AsyncIterator

from fastapi import Cookie, Depends, FastAPI, File, Form, Header, Request, UploadFile, WebSocket
from fastapi.exceptions import RequestValidationError
from fastapi.responses import HTMLResponse, JSONResponse, Response
from fastapi.staticfiles import StaticFiles

from . import __version__
from .engine import Engine, get_engine, set_engine
from .errors import BadRequest, ErrorCode, Forbidden, GatewayError, NotFound, Unauthorized
from .quota import current_billing_month
from .tokens import parse_bearer, parse_create, parse_patch
from .admin_auth import SESSION_COOKIE

logger = logging.getLogger(__name__)

API_KEY_HEADER = "X-API-Key"
_STATIC_DIR = Path(__file__).resolve().parent / "static"
# Vue/Vite 构建产物。生产镜像由多阶段 Dockerfile 注入 web/dist；
# 纯 Python 本地运行（未构建前端）时 _index_html 会回退到最小占位页。
_WEB_DIST = Path(__file__).resolve().parent.parent / "web" / "dist"
_INDEX_PATH = _WEB_DIST / "index.html"
_FAVICON_SVG_PATH = _STATIC_DIR / "favicon.svg"
_FAVICON_ICO_PATH = _STATIC_DIR / "favicon.ico"


@dataclass
class _Call:
    engine: Engine
    permit: Any


def _usage_payload(engine: Engine, *, token_id: int | None = None) -> dict[str, Any]:
    """用量报表。厂商额度是池级聚合信息；令牌/业务明细按调用者收敛，避免越权。

    ``token_id`` 为 None（管理面）时返回全部令牌；数据面调用传入自身 token_id，
    只回自己的令牌行与所属业务，防止任意令牌枚举他人名称/前缀/额度。
    """
    report = engine.service.usage_report()
    view = engine.tokens.usage_view()
    if token_id is not None:
        view["tokens"] = [t for t in view.get("tokens", []) if t.get("id") == token_id]
        mine = {t.get("business") for t in view["tokens"]}
        view["businesses"] = [b for b in view.get("businesses", []) if b.get("business") in mine]
    report.update(view)
    return report


def _calls_report(engine: Engine, *, days: int, dimension: str, token_id: int | None) -> dict[str, Any]:
    """管理面调用用量报表：按时间区间 + 维度聚合 token_usage 流水。

    同时返回消耗点数（total / value）与实际调用次数（call_count / calls），
    方便控制台准确区分「点数」与「次数」两类指标。日期按服务端本地时区分桶，逐日补零。
    """
    end = date.today()
    start = end - timedelta(days=days - 1)
    since = int(datetime.combine(start, dtime.min).timestamp())
    until = int(datetime.combine(end + timedelta(days=1), dtime.min).timestamp())
    rows = engine.store.token_usage_rows(since=since, until=until, token_id=token_id)

    series = {(start + timedelta(days=i)).isoformat(): 0.0 for i in range(days)}
    series_calls = {(start + timedelta(days=i)).isoformat(): 0 for i in range(days)}
    groups: dict[str, dict[str, Any]] = {}
    caps: dict[str, float] = {}
    cap_calls: dict[str, int] = {}
    for row in rows:
        day = datetime.fromtimestamp(row["created_at"]).date().isoformat()
        if day in series:
            series[day] += row["amount"]
            series_calls[day] += 1
        key = row["business"] if dimension == "business" else str(row["token_id"])
        label = row["business"] if dimension == "business" else row["token_name"]
        bucket = groups.setdefault(key, {"key": key, "label": label, "value": 0.0, "calls": 0})
        bucket["value"] += row["amount"]
        bucket["calls"] += 1
        cap = row["capability"]
        caps[cap] = caps.get(cap, 0.0) + row["amount"]
        cap_calls[cap] = cap_calls.get(cap, 0) + 1

    def _num(value: float) -> int | float:
        return int(value) if float(value).is_integer() else round(value, 2)

    total = sum(series.values())
    call_count = sum(series_calls.values())
    breakdown = sorted(groups.values(), key=lambda item: (-item["value"], item["label"]))
    for item in breakdown:
        item["share"] = round(item["value"] / total, 4) if total else 0.0
        item["value"] = _num(item["value"])
    return {
        "from": start.isoformat(),
        "to": end.isoformat(),
        "days": days,
        "dimension": dimension,
        "total": _num(total),
        "call_count": call_count,
        "series": [
            {"date": day, "value": _num(value), "calls": series_calls[day]}
            for day, value in series.items()
        ],
        "breakdown": breakdown,
        "by_capability": [
            {"key": key, "value": _num(value), "calls": cap_calls.get(key, 0)}
            for key, value in sorted(caps.items(), key=lambda kv: -kv[1])
        ],
    }


def create_app(
    *,
    config_path: str | Path | None = None,
    db_path: str | Path | None = None,
    start_reconciler: bool = True,
    secrets_dir: str | Path | None = None,
) -> FastAPI:
    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        engine = Engine(config_path=config_path, db_path=db_path, secrets_dir=secrets_dir)
        engine._reconciler_allowed = bool(start_reconciler)
        app.state.engine = engine
        set_engine(engine)
        settings = engine.snapshot().settings
        if start_reconciler and settings.reconcile.enabled:
            engine.reconciler.start()
        # 日志保留策略：启动时清理过期审计日志
        if settings.audit_retention_days > 0:
            cutoff = int(time.time()) - settings.audit_retention_days * 86400
            try:
                engine.store.purge_audit(before=cutoff)
            except Exception:  # noqa: BLE001
                logger.debug("清理过期审计日志失败", exc_info=True)
        # 调用流水保留策略：当前账期的流水是令牌月额度依据，永不删除，只回收历史账期。
        if settings.usage_retention_days > 0:
            cutoff = int(time.time()) - settings.usage_retention_days * 86400
            try:
                engine.store.purge_token_usage(before=cutoff, keep_month=current_billing_month())
            except Exception:  # noqa: BLE001
                logger.debug("清理过期调用流水失败", exc_info=True)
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

    # 图标在进程内固定，路由不接收路径参数，避免把静态目录做成可遍历的文件服务。
    favicon_svg = _FAVICON_SVG_PATH.read_bytes()
    favicon_ico = _FAVICON_ICO_PATH.read_bytes()
    app = FastAPI(
        title="ASR Gateway",
        version=__version__,
        description="多厂商 ASR 网关：厂商无关契约 + 免费额度护栏 + 协议转换",
        lifespan=lifespan,
    )

    # Vite 产物：JS/CSS 由 /assets 静态托管；index.html 由 SPA 兜底路由返回。
    _assets_dir = _WEB_DIST / "assets"
    if _assets_dir.is_dir():
        app.mount("/assets", StaticFiles(directory=_assets_dir), name="assets")

    def _index_html() -> HTMLResponse:
        if _INDEX_PATH.is_file():
            html = _INDEX_PATH.read_text(encoding="utf-8")
        else:
            # 纯 Python 本地运行（未构建前端）时的最小占位，保证 API 仍可用。
            html = (
                '<!doctype html><html lang="zh-CN"><head><meta charset="utf-8">'
                '<title>ASR 网关控制台</title></head><body><div id="app"></div>'
                '</body></html>'
            )
        return HTMLResponse(html, headers={"Cache-Control": "no-store"})

    # ------------------------------------------------------------------ #
    # 中间件：安全响应头 + 请求日志（访问日志，补上原先缺失的请求日志）
    # ------------------------------------------------------------------ #
    @app.middleware("http")
    async def _security_and_access_log(request: Request, call_next: Any):
        started = time.monotonic()
        # 双平面隔离对所有管理路由一视同仁，包括 login / logout（它们不挂 require_admin）。
        # 数据面令牌出现在任何 /admin/api/* 请求里都必须是 403，而不是靠各端点自觉。
        if request.url.path.startswith("/admin/api/"):
            engine = getattr(request.app.state, "engine", None)
            if engine is not None:
                raw_key = request.headers.get(API_KEY_HEADER) or parse_bearer(request.headers.get("Authorization"))
                if engine.is_agent_credential(raw_key):
                    exc = Forbidden("agent 令牌不能访问管理接口")
                    response = JSONResponse(exc.to_dict(), status_code=exc.status_code)
                    response.headers.setdefault("X-Content-Type-Options", "nosniff")
                    response.headers.setdefault("X-Frame-Options", "DENY")
                    response.headers.setdefault("Referrer-Policy", "no-referrer")
                    return response
        response = await call_next(request)
        elapsed_ms = int((time.monotonic() - started) * 1000)
        client = request.client.host if request.client else "-"
        logger.info(
            "access method=%s path=%s status=%s ms=%s ip=%s",
            request.method, request.url.path, response.status_code, elapsed_ms, client,
        )
        response.headers.setdefault("X-Content-Type-Options", "nosniff")
        response.headers.setdefault("X-Frame-Options", "DENY")
        response.headers.setdefault("Referrer-Policy", "no-referrer")
        # 前端已全面切换为 Vite 构建产物，script-src 收紧为 'self'（禁止内联脚本）；
        # style-src 保留 'unsafe-inline' 供 Vue 运行时动态 :style 绑定使用。
        response.headers.setdefault(
            "Content-Security-Policy",
            "default-src 'self'; "
            "style-src 'self' 'unsafe-inline'; "
            "script-src 'self'; "
            "img-src 'self' data:; "
            "frame-ancestors 'none'; object-src 'none'; base-uri 'self'",
        )
        return response

    def _audit(
        request: Request,
        engine: Engine,
        action: str,
        *,
        outcome: str = "ok",
        target: str | None = None,
        detail: dict[str, Any] | None = None,
        actor: str | None = None,
    ) -> None:
        """记录安全审计事件（落库）。失败不影响主流程。"""
        try:
            session = getattr(request.state, "admin_username", None)
            engine.store.append_audit(
                actor=actor or session or "system",
                action=action,
                outcome=outcome,
                target=target,
                detail=detail,
                ip=_client_ip(request),
            )
        except Exception:  # noqa: BLE001
            logger.debug("写审计日志失败", exc_info=True)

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
        """数据面依赖：只认调用方令牌（X-API-Key 或 Bearer）。管理与会话凭证一律不认。

        这是「填个地址 + 一个 Key 就能调用」的极简模式：Key 可为
        ``X-API-Key: <key>`` 或 ``Authorization: Bearer <key>``。校验链只查 tokens 表。
        """

        async def dependency(
            request: Request,
            x_api_key: str | None = Header(default=None, alias=API_KEY_HEADER),
            authorization: str | None = Header(default=None),
        ) -> _Call:
            engine = _engine(request)
            bearer = parse_bearer(authorization)
            raw_key = x_api_key or bearer
            permit = engine.authorize_call(raw_key, capability)
            return _Call(engine=engine, permit=permit)

        return dependency

    async def _admin_authenticated(
        engine: Engine,
        request: Request,
        authorization: str | None,
        x_api_key: str | None,
        session_token: str | None,
    ) -> dict[str, Any] | None:
        """管理面判定：只认服务端会话 Cookie。数据面凭证一律拒绝（403）。"""
        # 数据面凭证出现在管理请求里 = 明确越权，403
        if engine.is_agent_credential(x_api_key):
            raise Forbidden("agent 令牌不能访问管理接口")
        bearer = parse_bearer(authorization)
        if engine.is_agent_credential(bearer):
            raise Forbidden("agent 令牌不能访问管理接口")
        session = engine.admins.validate_session(session_token) if session_token else None
        if session:
            return session
        return None

    async def require_admin(
        request: Request,
        authorization: str | None = Header(default=None),
        x_api_key: str | None = Header(default=None, alias=API_KEY_HEADER),
        session_token: str | None = Cookie(default=None, alias=SESSION_COOKIE),
    ) -> Engine:
        """管理面：仅认管理员会话 Cookie；数据面凭证一律 403，未认证 401。"""
        engine = _engine(request)
        session = await _admin_authenticated(engine, request, authorization, x_api_key, session_token)
        if session is None:
            raise Unauthorized("缺少或无效的管理令牌（请先登录管理控制台）")
        request.state.admin_username = session["username"]
        request.state.admin_must_change = bool(session.get("must_change", False))
        return engine

    def _cookie_secure() -> bool:
        return os.environ.get("ASR_COOKIE_SECURE", "").strip().lower() in ("1", "true", "yes")

    def _client_ip(request: Request) -> str | None:
        """登录锁定 / 审计用的来源 IP。

        反向代理后所有请求的 ``request.client.host`` 都是同一台代理，
        按它做暴力破解计数会让任一攻击者锁死全部管理员。部署在可信代理后时，
        用 ``ASR_TRUSTED_PROXY_COUNT=N`` 声明信任的代理层数，从 XFF 右往左取真实客户端。
        """
        host = request.client.host if request.client else None
        try:
            trusted = max(0, int(os.environ.get("ASR_TRUSTED_PROXY_COUNT", "0").strip() or "0"))
        except ValueError:
            trusted = 0
        if trusted and host:
            parts = [p.strip() for p in request.headers.get("X-Forwarded-For", "").split(",") if p.strip()]
            if len(parts) >= trusted + 1:
                return parts[-(trusted + 1)]
        return host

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
        """数据面用量查询：仅认调用方令牌（X-API-Key / Bearer），绝不接受管理会话 Cookie。

        管理控制台查询全局用量请走独立的 ``GET /admin/api/usage``，数据面与管理面认证彻底不互通。
        """
        engine = _engine(request)
        bearer = parse_bearer(authorization)
        raw_key = x_api_key or bearer
        permit = engine.authorize_call(raw_key, None)
        try:
            token_id = getattr(permit, "token_id", None)
            return _usage_payload(engine, token_id=token_id)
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
            call.permit.commit(seconds=float(result.get("duration_seconds") or 0.0))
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
            call.permit.commit(seconds=float(result.get("duration_seconds") or 0.0))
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
        api_key = (
            websocket.headers.get(API_KEY_HEADER)
            or parse_bearer(websocket.headers.get("authorization"))
            or websocket.query_params.get("api_key")
        )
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
    # 会话状态探测（公开）：始终 200，只回「当前 Cookie 是否已认证」。
    # 前端首启/刷新时用它判断去向，避免拿 /admin/api/me 的 401 污染浏览器控制台。
    # 放在 /admin/api/* 之外，不放宽任何管理接口的鉴权约束。
    # ------------------------------------------------------------------ #
    @app.get("/auth-status", include_in_schema=False)
    async def auth_status(request: Request, engine: Engine = Depends(_engine)) -> dict[str, Any]:
        session = engine.admins.validate_session(request.cookies.get(SESSION_COOKIE))
        return {
            "authed": bool(session),
            "username": session["username"] if session else None,
            "must_change": bool(session["must_change"]) if session else False,
        }

    # ------------------------------------------------------------------ #
    # 首次初始化（公开）：仅当库里还没有管理员时可用，由用户自己设置管理员。
    # 放在 /admin/api/* 之外，避免放宽任何管理接口的鉴权约束。
    # ------------------------------------------------------------------ #
    @app.post("/setup")
    async def first_time_setup(request: Request, engine: Engine = Depends(_engine)) -> JSONResponse:
        try:
            body = await request.json()
        except Exception as exc:  # noqa: BLE001
            raise BadRequest("请求体不是合法 JSON") from exc
        if not isinstance(body, dict):
            raise BadRequest("请求体必须是 JSON 对象")
        session = engine.admins.setup(
            username=str(body.get("username", "")),
            password=str(body.get("password", "")),
            setup_token=body.get("setup_token"),
        )
        request.state.admin_username = session["username"]
        _audit(request, engine, "admin.setup", target=session["username"], actor=session["username"])
        resp = JSONResponse(
            {
                "ok": True,
                "username": session["username"],
                "expires_at": session["expires_at"],
            }
        )
        resp.set_cookie(
            SESSION_COOKIE,
            session["token"],
            max_age=int(session["expires_at"]) - int(time.time()),
            httponly=True,
            secure=_cookie_secure(),
            samesite="lax",
            path="/",
        )
        return resp

    # ------------------------------------------------------------------ #
    # 管理面登录（用户名 + 口令 → 服务端会话 Cookie）
    # ------------------------------------------------------------------ #
    @app.post("/admin/api/login")
    async def admin_login(request: Request, engine: Engine = Depends(_engine)) -> JSONResponse:
        try:
            body = await request.json()
        except Exception as exc:  # noqa: BLE001
            raise BadRequest("请求体不是合法 JSON") from exc
        if not isinstance(body, dict):
            raise BadRequest("请求体必须是 JSON 对象")
        username = str(body.get("username", "")).strip()
        password = str(body.get("password", ""))
        ip = _client_ip(request)
        locked = engine.admins.login_lock_remaining(username, ip)
        if locked > 0:
            _audit(request, engine, "login", outcome="denied", target=username, actor=username or "anonymous")
            raise Unauthorized(f"尝试次数过多，请 {int(locked // 60) + 1} 分钟后再试")
        session = engine.admins.authenticate(username, password, ip=ip)
        if session is None:
            _audit(request, engine, "login", outcome="denied", target=username, actor=username or "anonymous")
            raise Unauthorized("用户名或口令错误")
        request.state.admin_username = session["username"]
        _audit(request, engine, "login", target=session["username"], actor=session["username"])
        resp = JSONResponse(
            {
                "ok": True,
                "username": session["username"],
                "must_change": session["must_change"],
                "expires_at": session["expires_at"],
            }
        )
        resp.set_cookie(
            SESSION_COOKIE,
            session["token"],
            max_age=int(session["expires_at"]) - int(time.time()),
            httponly=True,
            secure=_cookie_secure(),
            samesite="lax",
            path="/",
        )
        return resp

    @app.post("/admin/api/logout")
    async def admin_logout(
        request: Request,
        engine: Engine = Depends(_engine),
        session_token: str | None = Cookie(default=None, alias=SESSION_COOKIE),
    ) -> JSONResponse:
        engine.admins.logout(session_token)
        engine.store.delete_expired_sessions()
        resp = JSONResponse({"ok": True})
        resp.delete_cookie(SESSION_COOKIE, path="/")
        return resp

    @app.get("/admin/api/me")
    async def admin_me(
        request: Request,
        engine: Engine = Depends(require_admin),
    ) -> dict[str, Any]:
        return {
            "username": getattr(request.state, "admin_username", ""),
            "must_change": bool(getattr(request.state, "admin_must_change", False)),
        }

    @app.post("/admin/api/password")
    async def admin_change_password(
        request: Request,
        engine: Engine = Depends(require_admin),
        session_token: str | None = Cookie(default=None, alias=SESSION_COOKIE),
    ) -> dict[str, Any]:
        username = getattr(request.state, "admin_username", "") or ""
        try:
            body = await request.json()
        except Exception as exc:  # noqa: BLE001
            raise BadRequest("请求体不是合法 JSON") from exc
        old = str(body.get("old_password", ""))
        new = str(body.get("new_password", ""))
        if not engine.admins.change_password(username, old, new, keep_session_token=session_token):
            _audit(request, engine, "password.change", outcome="denied", actor=username or "unknown")
            raise Unauthorized("原口令错误")
        _audit(request, engine, "password.change", actor=username)
        return {"ok": True}

    # ------------------------------------------------------------------ #
    # 管理面（与 agent 令牌隔离）
    # ------------------------------------------------------------------ #
    @app.get("/admin/api/tokens")
    async def list_tokens(
        request: Request,
        engine: Engine = Depends(require_admin),
        limit: int = 200,
        offset: int = 0,
    ) -> dict[str, Any]:
        tokens = engine.tokens.usage_view()["tokens"]
        total = len(tokens)
        page = tokens[max(0, offset): max(0, offset) + min(max(limit, 1), 500)]
        return {"tokens": page, "total": total, "limit": limit, "offset": offset}

    @app.post("/admin/api/tokens")
    async def create_token(request: Request, engine: Engine = Depends(require_admin)) -> JSONResponse:
        try:
            body = await request.json()
        except Exception as exc:  # noqa: BLE001
            raise BadRequest("请求体不是合法 JSON") from exc
        created = engine.tokens.issue(**parse_create(body))
        _audit(request, engine, "token.create", target=created["name"], detail={"id": created["id"]})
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
        _audit(request, engine, "token.update", target=updated["name"], detail={"id": token_id})
        return updated

    @app.delete("/admin/api/tokens/{token_id}")
    async def delete_token(
        token_id: int, request: Request, engine: Engine = Depends(require_admin)
    ) -> dict[str, Any]:
        if not engine.tokens.revoke(token_id):
            raise NotFound("令牌不存在")
        _audit(request, engine, "token.revoke", target=str(token_id))
        return {"id": token_id, "revoked": True}

    # ------------------------------------------------------------------ #
    # 管理面：配置面板（整体保存 + 细粒度 settings / providers CRUD）
    # ------------------------------------------------------------------ #
    @app.get("/admin/api/config")
    async def get_config(engine: Engine = Depends(require_admin)) -> dict[str, Any]:
        return engine.get_config()

    @app.put("/admin/api/config")
    async def put_config(request: Request, engine: Engine = Depends(require_admin)) -> dict[str, Any]:
        try:
            body = await request.json()
        except Exception as exc:  # noqa: BLE001
            raise BadRequest("请求体不是合法 JSON") from exc
        if not isinstance(body, dict):
            raise BadRequest("请求体必须是 JSON 对象")
        settings = body.get("settings")
        providers = body.get("providers")
        if not isinstance(settings, dict) or not isinstance(providers, list):
            raise BadRequest("必须提供 settings（对象）与 providers（数组）")
        expected_version = body.get("expected_version")
        result = engine.update_config(settings, providers, expected_version=expected_version)
        _audit(
            request, engine, "config.save",
            detail={"providers": len(providers), "policy": settings.get("on_quota_exhausted")},
        )
        return result

    @app.patch("/admin/api/settings")
    async def patch_settings(request: Request, engine: Engine = Depends(require_admin)) -> dict[str, Any]:
        try:
            body = await request.json()
        except Exception as exc:  # noqa: BLE001
            raise BadRequest("请求体不是合法 JSON") from exc
        if not isinstance(body, dict):
            raise BadRequest("请求体必须是 JSON 对象")
        expected_version = body.get("expected_version")
        settings_patch = body.get("settings") if isinstance(body.get("settings"), dict) else {
            k: v for k, v in body.items() if k != "expected_version"
        }
        if not settings_patch:
            raise BadRequest("缺少要更新的配置项")
        result = engine.update_settings(settings_patch, expected_version=expected_version)
        _audit(
            request, engine, "settings.save",
            detail={"keys": sorted(settings_patch.keys())},
        )
        return result

    @app.post("/admin/api/providers")
    async def create_provider(request: Request, engine: Engine = Depends(require_admin)) -> JSONResponse:
        try:
            body = await request.json()
        except Exception as exc:  # noqa: BLE001
            raise BadRequest("请求体不是合法 JSON") from exc
        if not isinstance(body, dict):
            raise BadRequest("请求体必须是 JSON 对象")
        payload = {k: v for k, v in body.items() if k != "expected_version"}
        result = engine.create_provider(payload, expected_version=body.get("expected_version"))
        _audit(
            request, engine, "provider.create",
            target=str(body.get("name", "")),
            detail={"type": body.get("type"), "capabilities": body.get("capabilities")},
        )
        return JSONResponse(result, status_code=201)

    @app.get("/admin/api/providers/{name}/secrets")
    async def reveal_provider_secrets(
        name: str, request: Request, engine: Engine = Depends(require_admin)
    ) -> dict[str, Any]:
        """控制台点「眼睛 / 复制」时取密钥全文。仅登录管理员；审计只记字段名，不记明文。"""
        secrets = engine.get_provider_secrets(name)
        _audit(request, engine, "provider.secret_reveal", target=name, detail={"fields": sorted(secrets)})
        return {"name": name, "secrets": secrets}

    @app.put("/admin/api/providers/{name}")
    async def update_provider(
        name: str, request: Request, engine: Engine = Depends(require_admin)
    ) -> dict[str, Any]:
        try:
            body = await request.json()
        except Exception as exc:  # noqa: BLE001
            raise BadRequest("请求体不是合法 JSON") from exc
        if not isinstance(body, dict):
            raise BadRequest("请求体必须是 JSON 对象")
        payload = {k: v for k, v in body.items() if k != "expected_version"}
        result = engine.update_provider(name, payload, expected_version=body.get("expected_version"))
        _audit(
            request, engine, "provider.update",
            target=str(body.get("name", name)),
            detail={"original_name": name, "type": body.get("type"), "enabled": body.get("enabled")},
        )
        return result

    @app.patch("/admin/api/providers/{name}/enabled")
    async def toggle_provider(
        name: str, request: Request, engine: Engine = Depends(require_admin)
    ) -> dict[str, Any]:
        try:
            body = await request.json()
        except Exception as exc:  # noqa: BLE001
            raise BadRequest("请求体不是合法 JSON") from exc
        if not isinstance(body, dict) or not isinstance(body.get("enabled"), bool):
            raise BadRequest("必须提供布尔字段 enabled")
        result = engine.toggle_provider(
            name, body["enabled"], expected_version=body.get("expected_version")
        )
        _audit(
            request, engine, "provider.toggle",
            target=name,
            detail={"enabled": body["enabled"]},
        )
        return result

    @app.delete("/admin/api/providers/{name}")
    async def delete_provider(
        name: str, request: Request, expected_version: int | None = None,
        engine: Engine = Depends(require_admin),
    ) -> dict[str, Any]:
        result = engine.delete_provider(name, expected_version=expected_version)
        _audit(request, engine, "provider.delete", target=name)
        return result

    @app.post("/admin/api/config/reload")
    async def reload_config(request: Request, engine: Engine = Depends(require_admin)) -> dict[str, Any]:
        result = engine.reload_config()
        _audit(
            request, engine, "config.reload",
            detail={"revision": result.get("revision"), "reloaded": result.get("reloaded")},
        )
        return result

    @app.get("/admin/api/usage")
    async def admin_usage(engine: Engine = Depends(require_admin)) -> dict[str, Any]:
        """管理面全局用量与账号池额度报表（仅限管理员会话，与数据面 /usage 完全隔离）。"""
        return _usage_payload(engine)

    @app.get("/admin/api/usage/calls")
    async def admin_usage_calls(
        engine: Engine = Depends(require_admin),
        days: int = 30,
        dimension: str = "token",
        token_id: int | None = None,
    ) -> dict[str, Any]:
        """调用用量：days 天区间，dimension 决定按令牌还是业务聚合，可选只看某把令牌。"""
        if days < 1 or days > 365:
            raise BadRequest("days 必须在 1..365 之间")
        if dimension not in ("token", "business"):
            raise BadRequest("dimension 只能是 token 或 business")
        return _calls_report(engine, days=days, dimension=dimension, token_id=token_id)

    @app.delete("/admin/api/usage")
    async def purge_usage(
        request: Request,
        engine: Engine = Depends(require_admin),
        retention_days: int = 90,
    ) -> dict[str, Any]:
        """手动清理过期调用流水；当前计费月受保护，不影响令牌月度额度。"""
        if retention_days < 1:
            raise BadRequest("retention_days 至少为 1")
        keep_month = current_billing_month()
        before = int(time.time()) - int(retention_days) * 86400
        removed = engine.store.purge_token_usage(before=before, keep_month=keep_month)
        _audit(
            request, engine, "usage.purge",
            detail={"retention_days": retention_days, "removed": removed, "keep_month": keep_month},
        )
        return {"removed": removed, "retention_days": retention_days, "keep_month": keep_month}

    @app.post("/admin/api/providers/{name}/probe")
    async def probe_provider(
        name: str, request: Request, engine: Engine = Depends(require_admin)
    ) -> dict[str, Any]:
        result = await engine.probe_provider(name)
        _audit(request, engine, "provider.probe", target=name, outcome="ok" if result.get("ok") else "error")
        return result

    @app.post("/admin/api/providers/{name}/recognition-test")
    async def recognition_test(
        name: str, request: Request, engine: Engine = Depends(require_admin)
    ) -> dict[str, Any]:
        """内置样音真实识别测试（管理面专用，非计费绕过：见 Engine 注释）。"""
        result = await engine.test_provider_recognition(name)
        _audit(
            request, engine, "provider.recognition_test", target=name,
            outcome="ok" if result.get("ok") else "error",
            detail={"code": (result.get("error") or {}).get("code")},
        )
        return result

    # ------------------------------------------------------------------ #
    # 管理面：日志审计（查询 + 分页 + 清理策略）
    # ------------------------------------------------------------------ #
    @app.get("/admin/api/audit")
    async def get_audit(
        request: Request,
        engine: Engine = Depends(require_admin),
        limit: int = 50,
        offset: int = 0,
        actor: str | None = None,
        action: str | None = None,
        since: int | None = None,
    ) -> dict[str, Any]:
        safe_limit = min(max(limit, 1), 500)
        safe_offset = max(offset, 0)
        items = engine.store.query_audit(
            limit=safe_limit, offset=safe_offset, actor=actor, action=action, since=since
        )
        total = engine.store.count_audit(actor=actor, action=action, since=since)
        return {"items": items, "total": total, "limit": safe_limit, "offset": safe_offset}

    @app.delete("/admin/api/audit")
    async def purge_audit(
        request: Request,
        engine: Engine = Depends(require_admin),
        retention_days: int = 30,
    ) -> dict[str, Any]:
        if retention_days < 1:
            raise BadRequest("retention_days 至少为 1")
        before = int(time.time()) - int(retention_days) * 86400
        removed = engine.store.purge_audit(before=before)
        _audit(request, engine, "audit.purge", detail={"retention_days": retention_days, "removed": removed})
        return {"removed": removed, "retention_days": retention_days}

    # ------------------------------------------------------------------ #
    # 浏览器图标（不鉴权。浏览器会匿名请求，不能走令牌或管理令牌）
    # ------------------------------------------------------------------ #
    @app.get("/favicon.svg", include_in_schema=False)
    async def favicon_svg_route() -> Response:
        return Response(content=favicon_svg, media_type="image/svg+xml")

    @app.get("/favicon.ico", include_in_schema=False)
    async def favicon_ico_route() -> Response:
        return Response(content=favicon_ico, media_type="image/x-icon")

    # 新 logo URL：浏览器对 /favicon.ico 的缓存很顽固，换路径强制拉新图标。
    @app.get("/logo.svg", include_in_schema=False)
    async def logo_svg_route() -> Response:
        return Response(content=favicon_svg, media_type="image/svg+xml")

    @app.get("/logo.ico", include_in_schema=False)
    async def logo_ico_route() -> Response:
        return Response(content=favicon_ico, media_type="image/x-icon")

    # ------------------------------------------------------------------ #
    # SPA 入口：history 路由的任意前端路径都回 index.html。
    # 注册在所有 API 路由之后，由 FastAPI 的注册顺序保证 API 优先匹配。
    # ------------------------------------------------------------------ #
    @app.get("/", include_in_schema=False)
    async def spa_root() -> HTMLResponse:
        return _index_html()

    @app.get("/web", include_in_schema=False)
    async def spa_web() -> HTMLResponse:
        return _index_html()

    @app.get("/{full_path:path}", include_in_schema=False)
    async def spa_fallback(full_path: str) -> HTMLResponse:
        # 已知 API 前缀不该返回 HTML（未匹配的接口应 404 统一错误体）。
        # 只挡 admin/v1 会让拼错的数据面路径（/usage/foo、/health/x）拿到 HTML 200。
        api_exact = {"usage", "auth-status", "health", "openapi.json"}
        api_prefixes = (
            "admin/", "v1/", "assets/", "favicon", "logo",
            "usage/", "auth-status/", "health/",
        )
        if full_path in api_exact or full_path.startswith(api_prefixes):
            raise NotFound("接口不存在")
        return _index_html()

    return app


app = create_app()
