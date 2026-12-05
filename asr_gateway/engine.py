"""引擎装配：把配置、存储、额度、账号池、路由、服务拼成一个可用网关。

HTTP 服务（app.py）与 MCP 服务（mcp.py）**共用同一个 Engine**，保证两条入口的
鉴权、额度护栏、路由行为完全一致。
"""

from __future__ import annotations

import logging
import os
import time
from pathlib import Path
from typing import Any

from .config import ConfigManager, PoolConfig, default_config_path, load_dotenv
from .db import ConfigVersionConflict, Store
from .providers import ProviderRegistry
from .quota import QuotaManager, current_billing_month
from .reconcile import Reconciler
from .router import Router
from .service import ASRService
from .tokens import Permit, TokenService

logger = logging.getLogger(__name__)

ENV_API_KEY = "ASR_GATEWAY_API_KEY"
# 所有厂商调用凭证都不回显：腾讯 SECRET_ID/SECRET_KEY，百度 API_KEY/SECRET_KEY。
# APP_ID 不是鉴权 secret（可回显用于辨认账号），所以不在此列。
_SENSITIVE_SECRET_KEYS = frozenset({"SECRET_ID", "SECRET_KEY", "API_KEY"})


def _sanitize_provider_for_admin(raw: dict[str, Any]) -> dict[str, Any]:
    """回显账号：掩码敏感密钥，并标注已配置字段供「留空保留」使用。"""
    secrets = raw.get("secrets")
    if isinstance(secrets, dict):
        configured = sorted(k for k, v in secrets.items() if str(v or "").strip())
        sanitized: Any = {k: ("" if k in _SENSITIVE_SECRET_KEYS else v) for k, v in secrets.items()}
    else:
        configured = []
        sanitized = None
    out = dict(raw)
    out["secrets"] = sanitized
    out["secrets_configured"] = configured
    return out


def _merge_provider_secrets(
    incoming: dict[str, Any],
    existing: dict[str, Any] | None,
) -> dict[str, Any]:
    """保存账号前清理视图字段并保留未修改的内联敏感密钥，避免编辑时误清空。"""
    cleaned = {k: v for k, v in incoming.items() if k not in ("secrets_mode", "secrets_configured")}
    if existing is None:
        return cleaned
    old_secrets = existing.get("secrets")
    if "secrets" not in cleaned:
        cleaned["secrets"] = old_secrets
        return cleaned
    new_secrets = cleaned.get("secrets")
    if isinstance(new_secrets, dict) and isinstance(old_secrets, dict):
        merged = dict(new_secrets)
        for key in _SENSITIVE_SECRET_KEYS:
            if not str(merged.get(key) or "").strip() and str(old_secrets.get(key) or "").strip():
                merged[key] = old_secrets[key]
        cleaned["secrets"] = merged
    return cleaned


class Engine:
    def __init__(
        self,
        *,
        config_path: str | Path | None = None,
        db_path: str | Path | None = None,
        env: dict[str, str] | None = None,
        secrets_dir: str | Path | None = None,
    ) -> None:
        if env is None:
            load_dotenv(Path(".env"))
        # 存储先行：配置入数据库后，ConfigManager 需要 Store 才能读写权威配置。
        # db_path 未显式指定时，用内置默认路径（避免先加载配置再建库的循环依赖）。
        from .defaults import DEFAULT_DATABASE_PATH

        engine_db_path = db_path or DEFAULT_DATABASE_PATH
        self.store = Store(engine_db_path)
        self.store.init_schema()
        self._migrate_provider_secrets()
        self.config = ConfigManager(config_path or default_config_path(), env=env, store=self.store)
        pool = self.config.load()  # fail-fast：配置非法 / 缺密钥 → 启动即失败
        self._audit_retention_days = pool.settings.audit_retention_days
        self._usage_retention_days = pool.settings.usage_retention_days
        # 计价规则从当前配置动态读取，配置面板保存后立即生效（热重载感知）。
        self.tokens = TokenService(
            self.store,
            billing=lambda: self.config.snapshot().settings.token_billing,
            reserve_seconds=lambda: self.config.snapshot().settings.stream_reserve_seconds,
        )
        # 管理面：用户名+口令 + 会话（与数据面令牌完全独立）
        from .admin_auth import AdminService

        # 首启设置令牌与初始口令文件的位置。默认 secrets/，测试可注入临时目录。
        secrets_root = Path(secrets_dir) if secrets_dir is not None else Path("secrets")
        self.admins = AdminService(
            self.store,
            initial_password_path=secrets_root / "admin_initial_password",
            setup_token_path=secrets_root / "setup_token",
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
        self._reconciler_allowed = False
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
        """检查 providers.yaml 或库版本是否变化；变化则重载并同步适配器与对账任务。"""
        reloaded = self.config.maybe_reload(force=force)
        if reloaded:
            pool = self.config.snapshot()
            self.registry.sync(list(pool.providers), pool.settings)
            if self._reconciler_allowed:
                self.reconciler.resync(pool.settings)
            # 审计保留天数也是页面可变配置：改小后应立即生效，不必等重启。
            retention = pool.settings.audit_retention_days
            if retention != self._audit_retention_days:
                self._audit_retention_days = retention
                if retention > 0:
                    try:
                        self.store.purge_audit(before=int(time.time()) - retention * 86400)
                    except Exception:  # noqa: BLE001 - 清理失败不影响配置生效
                        logger.debug("热重载后清理过期审计日志失败", exc_info=True)
            # 调用流水保留天数同样支持页面改后立即生效；当前账期始终受保护。
            usage_retention = pool.settings.usage_retention_days
            if usage_retention != self._usage_retention_days:
                self._usage_retention_days = usage_retention
                if usage_retention > 0:
                    try:
                        self.store.purge_token_usage(
                            before=int(time.time()) - usage_retention * 86400,
                            keep_month=current_billing_month(),
                        )
                    except Exception:  # noqa: BLE001 - 清理失败不影响配置生效
                        logger.debug("热重载后清理过期调用流水失败", exc_info=True)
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
        """返回当前配置的脱敏视图（settings + providers），供配置面板回显。"""
        settings_raw, providers_raw = self.config.raw_config()
        return {
            "settings": settings_raw,
            "providers": [_sanitize_provider_for_admin(p) for p in providers_raw],
            "revision": self.config.snapshot().revision,
            "config_version": self.store.config_version(),
            "config_source": self.store.config_source(),
            "source": self.config.path.name,
        }

    @staticmethod
    def _validate_expected_version(expected_version: Any) -> int | None:
        """只做类型归一化；真正的版本校验与写入在数据库同一事务里完成。"""
        if expected_version is None:
            return None
        from .errors import BadRequest

        try:
            return int(expected_version)
        except (TypeError, ValueError):
            raise BadRequest("expected_version 必须是整数") from None

    def _apply_config(
        self, settings: dict[str, Any], providers: list[dict[str, Any]], *,
        expected_version: int | None = None,
    ) -> dict[str, Any]:
        from .errors import Conflict

        try:
            pool = self.config.save_raw_config(
                settings, providers, expected_version=expected_version
            )
        except ConfigVersionConflict as exc:
            raise Conflict(
                f"配置已被其他会话更新（当前版本 {exc.current}，提交版本 {expected_version}），请刷新后重试",
                details={"current_version": exc.current, "expected_version": expected_version},
            ) from exc
        self.registry.sync(list(pool.providers), pool.settings)
        if self._reconciler_allowed:
            self.reconciler.resync(pool.settings)
        self.config.last_error = None
        return self.get_config()

    def update_config(
        self,
        settings: dict[str, Any],
        providers: list[dict[str, Any]],
        *,
        expected_version: int | None = None,
    ) -> dict[str, Any]:
        """整体保存配置：保留未修改密钥 → 校验落库（含原子乐观锁）→ 立即生效。"""
        expected_version = self._validate_expected_version(expected_version)
        _, existing_list = self.config.raw_config()
        existing_map = {str(p.get("name", "")): p for p in existing_list}
        merged_providers = [
            _merge_provider_secrets(p, existing_map.get(str(p.get("name", ""))))
            for p in providers
        ]
        return self._apply_config(settings, merged_providers, expected_version=expected_version)

    def update_settings(
        self, settings_patch: dict[str, Any], *, expected_version: int | None = None
    ) -> dict[str, Any]:
        """仅更新全局设置，不动厂商账号池，彻底隔离两张页面的并发修改。"""
        expected_version = self._validate_expected_version(expected_version)
        current_settings, current_providers = self.config.raw_config()
        merged_settings = dict(current_settings)
        for key, value in settings_patch.items():
            if key in ("reconcile", "token_billing", "on_quota_exhausted_by_biz") and isinstance(value, dict):
                base_sub = dict(merged_settings.get(key) or {})
                base_sub.update(value)
                merged_settings[key] = base_sub
            else:
                merged_settings[key] = value
        return self._apply_config(merged_settings, current_providers, expected_version=expected_version)

    def create_provider(
        self, provider: dict[str, Any], *, expected_version: int | None = None
    ) -> dict[str, Any]:
        """新增单个厂商账号，不覆盖其他账号与全局设置。"""
        from .errors import Conflict

        expected_version = self._validate_expected_version(expected_version)

        current_settings, current_providers = self.config.raw_config()
        name = str(provider.get("name", "")).strip()
        if any(str(p.get("name", "")) == name for p in current_providers):
            raise Conflict(f"账号名称 {name!r} 已存在")
        next_providers = list(current_providers) + [_merge_provider_secrets(provider, None)]
        return self._apply_config(current_settings, next_providers, expected_version=expected_version)

    def update_provider(
        self, original_name: str, provider: dict[str, Any], *, expected_version: int | None = None
    ) -> dict[str, Any]:
        """更新单个厂商账号（支持重命名，自动保留未改动的内联敏感密钥）。"""
        from .errors import Conflict, NotFound

        expected_version = self._validate_expected_version(expected_version)

        current_settings, current_providers = self.config.raw_config()
        idx = next((i for i, p in enumerate(current_providers) if str(p.get("name", "")) == original_name), None)
        if idx is None:
            raise NotFound(f"账号 {original_name} 不存在")
        new_name = str(provider.get("name", "")).strip()
        if new_name != original_name and any(str(p.get("name", "")) == new_name for p in current_providers):
            raise Conflict(f"账号名称 {new_name!r} 已存在")
        existing = current_providers[idx]
        next_providers = list(current_providers)
        next_providers[idx] = _merge_provider_secrets(provider, existing)
        return self._apply_config(current_settings, next_providers, expected_version=expected_version)

    def toggle_provider(
        self, name: str, enabled: bool, *, expected_version: int | None = None
    ) -> dict[str, Any]:
        """启停单个厂商账号。"""
        from .errors import NotFound

        expected_version = self._validate_expected_version(expected_version)

        current_settings, current_providers = self.config.raw_config()
        idx = next((i for i, p in enumerate(current_providers) if str(p.get("name", "")) == name), None)
        if idx is None:
            raise NotFound(f"账号 {name} 不存在")
        next_providers = list(current_providers)
        updated = dict(next_providers[idx])
        updated["enabled"] = bool(enabled)
        next_providers[idx] = updated
        return self._apply_config(current_settings, next_providers, expected_version=expected_version)

    def delete_provider(self, name: str, *, expected_version: int | None = None) -> dict[str, Any]:
        """删除单个厂商账号。"""
        from .errors import NotFound

        expected_version = self._validate_expected_version(expected_version)

        current_settings, current_providers = self.config.raw_config()
        next_providers = [p for p in current_providers if str(p.get("name", "")) != name]
        if len(next_providers) == len(current_providers):
            raise NotFound(f"账号 {name} 不存在")
        return self._apply_config(current_settings, next_providers, expected_version=expected_version)

    def _migrate_provider_secrets(self) -> None:
        """配了 ASR_SECRETS_KEY 时，把明文 / 旧版本加密的提供商密钥换成当前版本密文（条件更新，可重复执行）。"""
        from . import secret_box

        status = self.store.secrets_status()
        if status["unreadable"]:
            # 不在这里抛：随后 config.load() 读到解不开的行会带着缺哪个版本的提示失败
            logger.error("提供商密钥有 %s 行解不开：请把对应版本补回 %s", status["unreadable"], secret_box.ENV_KEY_OLD)
            return
        if status["activeVersion"] and status["pending"]:
            result = self.store.reencrypt_secrets()
            logger.info(
                "提供商密钥已用 %s 主密钥重新加密 %s 行（待重加密 %s）",
                status["activeVersion"], result["updated"], result["status"]["pending"],
            )

    def reload_config(self) -> dict[str, Any]:
        """显式触发一次配置重载并返回最新快照。"""
        reloaded = self.refresh_config(force=True)
        cfg = self.get_config()
        cfg["reloaded"] = reloaded
        return cfg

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
