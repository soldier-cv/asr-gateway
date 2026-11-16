"""引擎装配：把配置、存储、额度、账号池、路由、服务拼成一个可用网关。

HTTP 服务（app.py）与 MCP 服务（mcp.py）**共用同一个 Engine**，保证两条入口的
鉴权、额度护栏、路由行为完全一致。
"""

from __future__ import annotations

import logging
import os
from pathlib import Path
from typing import Any

from .apikeys import hash_api_key, verify_api_key
from .config import ConfigManager, PoolConfig, default_config_path, load_dotenv
from .db import Store
from .providers import ProviderRegistry
from .quota import QuotaManager
from .reconcile import Reconciler
from .router import Router
from .service import ASRService
from .tokens import Permit, TokenService, legacy_key_matches, resolve_admin_token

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
        self.config = ConfigManager(config_path or default_config_path(), env=env)
        pool = self.config.load()  # fail-fast：配置非法 / 缺密钥 → 启动即失败
        self.store = Store(db_path or pool.settings.database_path)
        self.store.init_schema()
        self.tokens = TokenService(self.store)
        self.admin_token = resolve_admin_token(admin_token_path or Path("secrets") / "admin_token")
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
        self.store.add_api_key("env-bootstrap", hash_api_key(raw))
        # 数据面只认 tokens。引导 key 同步成全能力、不限额的一枚令牌，旧测试与首次部署才能继续调用。
        self.tokens.sync_bootstrap(raw)
        logger.info("已从环境变量 %s 引导网关 API Key（库内只存 sha256）", ENV_API_KEY)

    def has_api_keys(self) -> bool:
        return bool(self.store.enabled_key_hashes())

    def authorize(self, raw_key: str | None) -> bool:
        """校验旧式 api_keys。库内没有任何 key 时**默认拒绝**（不是默认放行）。

        数据面三个调用接口不走这里，走 ``authorize_call``（tokens 表）。
        这里留给 CLI / 既有单测，避免引导 key 的哈希语义被改掉。
        """
        pairs = self.store.enabled_key_hashes()
        if not pairs:
            return False
        if not raw_key:
            return False
        matched = verify_api_key(raw_key, [h for _, h in pairs])
        if matched is None:
            return False
        for key_id, key_hash in pairs:
            if key_hash == matched:
                self.store.touch_api_key(key_id)
                break
        return True

    def authorize_call(self, raw_key: str | None, capability: str | None) -> Permit:
        """数据面鉴权。capability 为 short / file / stream；None 表示只读用量。"""
        return self.tokens.authorize(raw_key, capability)

    def credential_exists(self, raw_key: str | None) -> bool:
        """令牌是否在库里（含已停用）。WS 用它决定是立刻 401，还是等 start 帧后再判策略。"""
        return self.tokens.match(raw_key) is not None

    def is_agent_credential(self, raw_key: str | None) -> bool:
        """这把明文是不是 agent 侧凭证（令牌或旧式 key）。管理面一律 403。"""
        if not raw_key:
            return False
        if self.tokens.match(raw_key) is not None:
            return True
        return legacy_key_matches(self.store, raw_key)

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

    async def aclose(self) -> None:
        self.tokens.close()
        await self.reconciler.stop()
        await self.registry.aclose()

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
            "config": {
                "source": str(pool.source_path),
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
