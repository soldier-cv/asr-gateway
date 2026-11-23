"""引擎装配：把配置、存储、额度、账号池、路由、服务拼成一个可用网关。

HTTP 服务（app.py）与 MCP 服务（mcp.py）**共用同一个 Engine**，保证两条入口的
鉴权、额度护栏、路由行为完全一致。
"""

from __future__ import annotations

import logging
import os
from pathlib import Path
from typing import Any

from .config import ConfigManager, PoolConfig, default_config_path, load_dotenv
from .db import Store
from .providers import ProviderRegistry
from .quota import QuotaManager
from .reconcile import Reconciler
from .router import Router
from .service import ASRService
from .tokens import Permit, TokenService

logger = logging.getLogger(__name__)

ENV_API_KEY = "ASR_GATEWAY_API_KEY"


class Engine:
    def __init__(
        self,
        *,
        config_path: str | Path | None = None,
        db_path: str | Path | None = None,
        env: dict[str, str] | None = None,
        admin_token_path: str | Path | None = None,
    ) -> None:
        if env is None:
            load_dotenv(Path(".env"))
        # 存储先行：配置入数据库后，ConfigManager 需要 Store 才能读写权威配置。
        # db_path 未显式指定时，用内置默认路径（避免先加载配置再建库的循环依赖）。
        from .defaults import DEFAULT_SETTINGS_RAW

        engine_db_path = db_path or DEFAULT_SETTINGS_RAW["database_path"]
        self.store = Store(engine_db_path)
        self.store.init_schema()
        self.config = ConfigManager(config_path or default_config_path(), env=env, store=self.store)
        pool = self.config.load()  # fail-fast：配置非法 / 缺密钥 → 启动即失败
        # 计价规则从当前配置动态读取，配置面板保存后立即生效（热重载感知）。
        self.tokens = TokenService(
            self.store,
            billing=lambda: self.config.snapshot().settings.token_billing,
            reserve_seconds=lambda: self.config.snapshot().settings.stream_reserve_seconds,
        )
        # 管理面：用户名+口令 + 会话（与数据面令牌完全独立）
        from .admin_auth import AdminService

        # admin_token_path 仅为兼容旧签名保留：静态令牌已移除，这里只用它定位
        # secrets 目录（首启设置令牌与初始口令文件都放这里）。
        secrets_dir = Path(admin_token_path or Path("secrets") / "admin_token").parent
        self.admins = AdminService(
            self.store,
            initial_password_path=secrets_dir / "admin_initial_password",
            setup_token_path=secrets_dir / "setup_token",
        )
        self.admins.bootstrap_if_empty()
        # 首启时立即生成设置令牌并落盘，运维可在启动后直接读取填入向导，
        # 不必先发起一次 /setup 请求才创建。
        self.admins.ensure_setup_token()
        self.quota = QuotaManager(self.store, self.config)
        self.registry = ProviderRegistry()
        self.registry.sync(list(pool.providers), pool.settings)  # 构造适配器（密钥缺失已在校验阶段拦截）
        self.router = Router(self.config, self.quota, self.registry)
        self.service = ASRService(self.config, self.quota, self.router)
        self.reconciler = Reconciler(self.config, self.quota, self.registry)
        self._bootstrap_env_api_key()

    # ------------------------------------------------------------------ #
    # API Key
    # ------------------------------------------------------------------ #
    def _bootstrap_env_api_key(self) -> None:
        """支持用环境变量引导一个 API Key（方便首次部署/验收）。

        落库的仍然只有 sha256 哈希；明文只在环境变量里。
        """
        raw = os.environ.get(ENV_API_KEY)
        if not raw:
            return
        # 唯一真相源是 tokens 表：引导 key 同步成一枚全能力、不限额令牌即可。
        self.tokens.sync_bootstrap(raw)
        logger.info("已从环境变量 %s 引导网关 API Key（库内只存 sha256）", ENV_API_KEY)

    def has_api_keys(self) -> bool:
        """是否已有可用凭证（统一看 tokens 表，无独立 api_keys 表）。"""
        return self.tokens.has_tokens()

    def authorize(self, raw_key: str | None) -> bool:
        """兼容入口：校验凭证是否在 tokens 表且启用（默认拒绝）。

        数据面实际走 ``authorize_call``（带 scope/额度）。这里供 CLI / 脚本做
        简单「这把 key 能不能用」判断，唯一真相源仍是 tokens 表。
        """
        if not raw_key:
            return False
        row = self.tokens.match(raw_key)
        return bool(row and row.get("enabled"))

    def authorize_call(self, raw_key: str | None, capability: str | None) -> Permit:
        """数据面鉴权。capability 为 short / file / stream；None 表示只读用量。"""
        return self.tokens.authorize(raw_key, capability)

    def credential_exists(self, raw_key: str | None) -> bool:
        """令牌是否在库里（含已停用）。WS 用它决定是立刻 401，还是等 start 帧后再判策略。"""
        return self.tokens.match(raw_key) is not None

    def is_agent_credential(self, raw_key: str | None) -> bool:
        """这把明文是不是 agent 侧调用凭证（tokens 表）。管理面一律 403。"""
        if not raw_key:
            return False
        return self.tokens.match(raw_key) is not None

    # ------------------------------------------------------------------ #
    # 配置热重载
    # ------------------------------------------------------------------ #
    def refresh_config(self, *, force: bool = False) -> bool:
        """检查 providers.yaml 是否变化；变化则重载并让账号池实例对齐。"""
        reloaded = self.config.maybe_reload(force=force)
        if reloaded:
            pool = self.config.snapshot()
            self.registry.sync(list(pool.providers), pool.settings)
            logger.info("配置热重载完成：providers=%s", [p.name for p in pool.providers])
        return reloaded

    def on_sighup(self) -> None:
        self.config.mark_dirty()
        try:
            self.refresh_config(force=True)
        except Exception:  # noqa: BLE001 - 热重载失败不能打挂进程
            logger.exception("SIGHUP 触发的配置重载失败，继续使用旧配置")

    # ------------------------------------------------------------------ #
    # 生命周期
    # ------------------------------------------------------------------ #
    def snapshot(self) -> PoolConfig:
        return self.config.snapshot()

    # ------------------------------------------------------------------ #
    # 配置管理（页面）
    # ------------------------------------------------------------------ #
    def get_config(self) -> dict[str, Any]:
        """返回当前配置的原始 dict（settings + providers），供配置面板回显。"""
        from .config import pool_to_raw

        settings_raw, providers_raw = self.config.raw_config()
        return {
            "settings": settings_raw,
            "providers": providers_raw,
            "revision": self.config.snapshot().revision,
            "config_version": self.store.config_version(),
            "source": str(self.config.path),
        }

    def update_config(self, settings: dict[str, Any], providers: list[dict[str, Any]]) -> dict[str, Any]:
        """页面保存配置：校验 → 落库 → 立即重建适配器生效。"""
        pool = self.config.save_raw_config(settings, providers)
        self.registry.sync(list(pool.providers), pool.settings)
        self.config.last_error = None
        return self.get_config()

    async def probe_provider(self, name: str) -> dict[str, Any]:
        """账号池一键测活：找到 spec → 取适配器 → probe（非计费）。"""
        from .errors import NotFound

        pool = self.config.snapshot()
        spec = pool.find(name)
        if spec is None:
            raise NotFound(f"账号 {name} 不存在")
        provider = self.registry.get(spec, pool.settings)
        return await provider.probe()

    async def test_provider_recognition(self, name: str) -> dict[str, Any]:
        """用内置样音对指定账号做一次**真实** short 识别。

        为什么绕过 Router 和令牌：
            * 测试要验证的是「这一个账号」的密钥、协议、返回值解析是否正确。
              走路由会 failover 到别的账号，恰好把故障掩盖掉。
            * 测试由管理员发起，不该消耗调用方令牌的点数。

        但厂商侧确实产生了用量，所以仍然对该账号的 short 额度做 reserve/commit：
        本地计量与厂商账单保持一致，避免「测试免费」的错觉导致额度算错。
        失败时释放预占（厂商可能已计费但拒绝识别，这种情况由远端对账兜底）。

        失败以 ``{"ok": false, "error": {...}}`` 返回而不是抛 HTTP 异常，
        与 ``probe`` 保持一致：页面要把厂商的原始错误码显示出来给用户排障。
        """
        from .errors import BadRequest, GatewayError, NotFound, QuotaExceeded
        from .providers.base import AudioInput
        from .samples import sample_meta, short_sample

        pool = self.config.snapshot()
        spec = pool.find(name)
        if spec is None:
            raise NotFound(f"账号 {name} 不存在")
        if not spec.enabled:
            raise BadRequest(f"账号 {name} 已停用，请先启用再做识别测试")
        if "short" not in spec.capabilities:
            raise BadRequest(f"账号 {name} 未声明 short 能力，无法用短音频测试")

        sample = short_sample()
        provider = self.registry.get(spec, pool.settings)
        reservation = await self.quota.reserve(spec, "short", estimate_base=1.0)
        if reservation is None:
            raise QuotaExceeded(
                f"账号 {name} 的 short 额度已用尽；识别测试会在厂商侧产生真实用量，无法执行"
            )

        payload: dict[str, Any] = {
            "provider": name,
            "provider_type": spec.type,
            "sample": sample_meta(),
        }
        try:
            result = await provider.transcribe_short(
                AudioInput(
                    data=sample.data,
                    filename=sample.filename,
                    format=sample.format,
                    sample_rate=sample.sample_rate,
                    channels=1,
                    language="zh",
                    duration_seconds=sample.duration_seconds,
                    content_type="audio/wav",
                )
            )
        except GatewayError as exc:
            await self.quota.release(reservation)
            payload.update(
                ok=False,
                error={"code": str(exc.code), "message": exc.message, "details": exc.details},
            )
            return payload
        except Exception as exc:  # noqa: BLE001 - 未知异常也要把信息带回页面，便于排障
            await self.quota.release(reservation)
            payload.update(
                ok=False,
                error={"code": "INTERNAL_ERROR", "message": f"识别测试异常：{exc}"},
            )
            return payload

        await self.quota.commit(
            reservation,
            actual_base=1.0,
            duration_seconds=sample.duration_seconds,
            request_id=result.request_id,
        )
        payload.update(
            ok=True,
            text=result.text,
            expected_text=sample.expected_text,
            duration_seconds=sample.duration_seconds,
            request_id=result.request_id,
            note="真实调用，已计入该账号 short 额度；期望文本仅供对照，识别结果不保证逐字一致",
        )
        return payload

    async def aclose(self) -> None:
        self.tokens.close()
        await self.reconciler.stop()
        await self.registry.aclose()
        self.store.dispose()

    def health(self) -> dict[str, Any]:
        from . import __version__
        from .net import network_isolation_report

        pool = self.config.snapshot()
        providers = [
            {
                "name": spec.name,
                "type": spec.type,
                "enabled": spec.enabled,
                "priority": spec.priority,
                "weight": spec.weight,
                "capabilities": sorted(spec.capabilities),
                "has_quota_config": bool(spec.quota),
            }
            for spec in pool.providers
        ]
        return {
            "status": "ok",
            "version": __version__,
            # 首启引导：控制台据此决定显示「设置管理员」向导还是登录框。
            # 只回布尔，不泄漏任何凭证信息。
            "needs_setup": self.admins.needs_setup(),
            "config": {
                "source": pool.source_path.name,  # 不对外暴露绝对文件路径
                "revision": pool.revision,
                "reload_count": self.config.reload_count,
                "last_error": self.config.last_error,
            },
            "providers": providers,
            "api_keys_configured": self.has_api_keys(),
            "tokens_configured": self.tokens.has_tokens(),
            "usage_policy": pool.settings.on_quota_exhausted,
            "network": network_isolation_report(),
            "reconcile": {
                "enabled": pool.settings.reconcile.enabled,
                "last_run": self.reconciler.last_run,
            },
        }


_ENGINE: Engine | None = None


def build_engine(**kwargs: Any) -> Engine:
    return Engine(**kwargs)


def get_engine() -> Engine:
    """进程内单例（MCP / 脚本使用；HTTP 服务在 lifespan 里显式创建）。"""
    global _ENGINE
    if _ENGINE is None:
        _ENGINE = Engine()
    return _ENGINE


def set_engine(engine: Engine | None) -> None:
    global _ENGINE
    _ENGINE = engine
