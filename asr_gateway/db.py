"""持久层：SQLAlchemy 封装（sqlite 默认，DATABASE_URL 可切 PostgreSQL/MySQL）。

对外 ``Store`` 的方法签名与旧版完全一致，业务层无需感知底层从 sqlite3 换成了 ORM。
另外新增「配置入数据库」所需的 CRUD：settings / providers / config_version。

为什么用 ORM：把存储细节收敛到一层，切换数据库只需改 DATABASE_URL 与驱动，
不必改 quota / tokens / router 等业务代码。单机仍用 sqlite（零运维），
需要多实例或托管数据库时切 PostgreSQL 即可。
"""

from __future__ import annotations

import hashlib
import json
import threading
import time
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterator, Mapping

from sqlalchemy import delete, func, inspect, select, text, update
from sqlalchemy.orm import Session

from .orm import (
    ConfigMeta,
    ProviderConfig,
    RemoteCalibration,
    Setting,
    Token,
    TokenUsage,
    UsageRecord,
    create_db_engine,
    database_url_from_env,
    normalize_database_url,
)


def _encode_secrets_ref(value: Any) -> str | None:
    """把 provider 的 secrets 序列化入库：dict → JSON 对象；其余保持字符串引用。"""
    if value is None or value == "":
        return None
    if isinstance(value, Mapping):
        return json.dumps(dict(value), ensure_ascii=False)
    return str(value)


def _decode_secrets_ref(value: str | None) -> Any:
    """入库值还原：JSON 对象 → dict；其余（env / 路径）保持字符串。"""
    if not value:
        return None
    text = str(value).strip()
    if text.startswith("{") and text.endswith("}"):
        try:
            decoded = json.loads(text)
        except (ValueError, TypeError):
            return value
        if isinstance(decoded, dict):
            return decoded
    return value


@dataclass(frozen=True)
class UsageRecordView:
    provider: str
    biz: str
    billing_month: str
    unit: str
    amount: float
    duration_seconds: float | None
    request_id: str | None
    created_at: int


# 兼容旧名（部分外部脚本 from db import UsageRecord）
UsageRecordViewAlias = UsageRecordView


class Store:
    """SQLAlchemy 存储。每次操作一个短 session；sqlite 下由 WAL + 进程内锁保证一致。"""

    def __init__(self, path: str | Path) -> None:
        raw = str(path)
        self.path: Path = Path(raw)  # 保留：测试与排障会读取该路径（sqlite 文件）
        self.url: str = database_url_from_env(raw)
        self._engine, self._session_factory = create_db_engine(self.url)
        self._lock = threading.RLock()
        self.is_sqlite = self.url.startswith("sqlite:")
        if self.is_sqlite and ":memory:" not in self.url and "mode=memory" not in self.url:
            # 让 Path.parent 存在（sqlite 文件需要目录）
            target = raw
            if ":///" in self.url:
                target = self.url.split("sqlite:///", 1)[1].split("?", 1)[0]
            Path(target).parent.mkdir(parents=True, exist_ok=True)

    # -- 连接 ---------------------------------------------------------------
    @contextmanager
    def _session(self) -> Iterator[Session]:
        s = self._session_factory()
        try:
            yield s
            s.commit()
        except Exception:
            s.rollback()
            raise
        finally:
            s.close()

    SCHEMA_VERSION = 1

    def init_schema(self) -> None:
        """应用 schema：走 Alembic 版本化迁移，不在启动热路径散落 DDL。

        生产由 CI/部署步骤显式执行 `alembic upgrade head`；这里再做一次幂等
        upgrade 作为兜底（Alembic 对已到 head 的库是空操作），保证单进程本地
        启动也有完整表结构。"""
        try:
            from alembic import command
            from alembic.config import Config
        except ImportError:  # 仅在连 Alembic 都没装的极简环境下兜底
            from .orm import Base

            with self._lock:
                Base.metadata.create_all(self._engine)
                self.set_schema_version(self.SCHEMA_VERSION)
            return

        project_root = Path(__file__).resolve().parent.parent
        cfg = Config(str(project_root / "alembic.ini"))
        # alembic.ini 里 script_location 是相对路径；这里改成绝对路径，
        # 否则从任意工作目录启动（如子进程/容器非 /app）都会找不到 migrations。
        cfg.set_main_option("script_location", str(project_root / "migrations"))
        cfg.set_main_option("sqlalchemy.url", self.url)
        # 旧版由 create_all 建表的库：表已存在但 alembic_version 为空，
        # 若直接从 base 跑 initial migration 会 CREATE TABLE 已存在的表并崩掉
        # （v0.4.0 线上启动失败的根因）。检测到这种情况先 stamp 到 initial
        # 基线，再升级到 head；全新库不受影响。
        with self._lock, self._engine.connect() as conn:
            inspector = inspect(self._engine)
            versioned = (
                conn.execute(text("SELECT version_num FROM alembic_version")).fetchone()
                if inspector.has_table("alembic_version") else None
            )
            legacy = versioned is None and inspector.has_table("admin_users")
        if legacy:
            # 只有「完整」的旧库才能 stamp 到 initial 基线。残缺库 stamp 后
            # 第二条迁移的 batch_alter_table('providers_config') 会直接崩，
            # 与其给出难懂的 SQL 错误，不如在这里明确拒绝并给出处置建议。
            baseline_tables = {
                "usage_records", "remote_calibration", "tokens", "token_usage",
                "providers_config", "gateway_settings", "config_meta",
                "admin_users", "admin_sessions", "audit_log",
            }
            missing = sorted(t for t in baseline_tables if not inspector.has_table(t))
            if missing:
                raise RuntimeError(
                    "检测到旧版 create_all 库缺少 initial 基线表：" + ", ".join(missing)
                    + "。请先备份数据库并用 alembic stamp 基线后逐表补齐，或新建空库重新初始化；"
                    "网关不会在启动热路径自愈 schema。"
                )
            command.stamp(cfg, "06f73fe40181")
        # 迁移本身失败必须暴露：静默退回 create_all 会掩盖迁移错误，
        # 让库结构与迁移版本脱节（后续新增列永远不会被补上）。
        command.upgrade(cfg, "head")

    # -- 用量流水 -----------------------------------------------------------
    def record_usage(
        self,
        *,
        provider: str,
        biz: str,
        billing_month: str,
        unit: str,
        amount: float,
        duration_seconds: float | None = None,
        request_id: str | None = None,
        created_at: int | None = None,
    ) -> None:
        if amount <= 0:
            return
        row = UsageRecord(
            provider=provider,
            biz=biz,
            billing_month=billing_month,
            unit=unit,
            amount=float(amount),
            duration_seconds=None if duration_seconds is None else float(duration_seconds),
            request_id=request_id,
            created_at=int(created_at if created_at is not None else time.time()),
        )
        with self._lock, self._session() as s:
            s.add(row)

    def usage_for(self, provider: str, biz: str, billing_month: str) -> float:
        with self._session() as s:
            total = s.execute(
                select(func.coalesce(func.sum(UsageRecord.amount), 0.0)).where(
                    UsageRecord.provider == provider,
                    UsageRecord.biz == biz,
                    UsageRecord.billing_month == billing_month,
                )
            ).scalar_one()
        return float(total or 0.0)

    def usage_totals(self, billing_month: str) -> dict[tuple[str, str], float]:
        with self._session() as s:
            rows = s.execute(
                select(UsageRecord.provider, UsageRecord.biz, func.coalesce(func.sum(UsageRecord.amount), 0.0))
                .where(UsageRecord.billing_month == billing_month)
                .group_by(UsageRecord.provider, UsageRecord.biz)
            ).all()
        return {(r[0], r[1]): float(r[2] or 0.0) for r in rows}

    def usage_record_count(self, provider: str, biz: str, billing_month: str) -> int:
        with self._session() as s:
            n = s.execute(
                select(func.count(UsageRecord.id)).where(
                    UsageRecord.provider == provider,
                    UsageRecord.biz == biz,
                    UsageRecord.billing_month == billing_month,
                )
            ).scalar_one()
        return int(n or 0)

    def recent_usage(self, limit: int = 50) -> list[UsageRecordView]:
        with self._session() as s:
            rows = s.execute(select(UsageRecord).order_by(UsageRecord.id.desc()).limit(int(limit))).scalars().all()
        return [
            UsageRecordView(
                provider=r.provider,
                biz=r.biz,
                billing_month=r.billing_month,
                unit=r.unit,
                amount=float(r.amount),
                duration_seconds=r.duration_seconds,
                request_id=r.request_id,
                created_at=int(r.created_at),
            )
            for r in rows
        ]

    # -- 远端对账校准 -------------------------------------------------------
    def set_calibration(
        self,
        *,
        provider: str,
        biz: str,
        billing_month: str,
        unit: str,
        amount: float,
        source: str,
        fetched_at: int | None = None,
    ) -> None:
        values = dict(
            unit=unit,
            amount=float(amount),
            source=source,
            fetched_at=int(fetched_at if fetched_at is not None else time.time()),
        )
        with self._lock, self._session() as s:
            existing = s.get(RemoteCalibration, (provider, biz, billing_month))
            if existing is None:
                s.add(RemoteCalibration(provider=provider, biz=biz, billing_month=billing_month, **values))
            else:
                for k, v in values.items():
                    setattr(existing, k, v)

    def set_calibration_if_higher(
        self, *, provider: str, biz: str, billing_month: str, unit: str, amount: float, source: str
    ) -> bool:
        """原子抬高对账高水位。返回是否真的抬高，规避「先读后写」并发回摆。"""
        values = dict(
            unit=unit,
            amount=float(amount),
            source=source,
            fetched_at=int(time.time()),
        )
        with self._lock, self._session() as s:
            result = s.execute(
                update(RemoteCalibration)
                .where(
                    RemoteCalibration.provider == provider,
                    RemoteCalibration.biz == biz,
                    RemoteCalibration.billing_month == billing_month,
                    RemoteCalibration.amount < float(amount),
                )
                .values(**values)
            )
            if result.rowcount:
                return True
            # UPDATE 没影响行：要么已有更高水位，要么行还不存在。锁内二次判定，
            # 避免对已存在的行再做 INSERT 触发唯一约束。
            if s.get(RemoteCalibration, (provider, biz, billing_month)) is not None:
                return False
            s.add(RemoteCalibration(provider=provider, biz=biz, billing_month=billing_month, **values))
            return True

    def get_calibration(self, provider: str, biz: str, billing_month: str) -> dict[str, Any] | None:
        with self._session() as s:
            r = s.get(RemoteCalibration, (provider, biz, billing_month))
            if r is None:
                return None
            return {
                "provider": r.provider,
                "biz": r.biz,
                "billing_month": r.billing_month,
                "unit": r.unit,
                "amount": float(r.amount),
                "source": r.source,
                "fetched_at": int(r.fetched_at),
            }

    def calibration_last_fetch(self, provider: str) -> int | None:
        with self._session() as s:
            ts = s.execute(
                select(func.max(RemoteCalibration.fetched_at)).where(RemoteCalibration.provider == provider)
            ).scalar_one()
        return int(ts) if ts is not None else None

    # -- API Key（兼容命名，统一落到 tokens 表：唯一真相源）-----------------
    def add_api_key(self, name: str, key_hash: str) -> None:
        """以 key_hash 登记一枚全能力令牌。旧 API Key 与令牌共用一张表。"""
        with self._lock, self._session() as s:
            existing = s.execute(select(Token).where(Token.key_hash == key_hash)).scalars().first()
            if existing is None:
                s.add(
                    Token(
                        name=name,
                        key_prefix=key_hash[:8],
                        key_hash=key_hash,
                        scopes='["short", "file", "stream"]',
                        business=name,
                        monthly_limit=None,
                        max_concurrent_stream=1,
                        enabled=1,
                        created_at=int(time.time()),
                    )
                )
            else:
                existing.enabled = 1

    def enabled_key_hashes(self) -> list[tuple[int, str]]:
        with self._session() as s:
            rows = s.execute(select(Token.id, Token.key_hash).where(Token.enabled == 1)).all()
        return [(int(r[0]), str(r[1])) for r in rows]

    def touch_api_key(self, key_id: int) -> None:
        with self._lock, self._session() as s:
            row = s.get(Token, int(key_id))
            if row is not None:
                row.last_used_at = int(time.time())

    def list_api_keys(self) -> list[dict[str, Any]]:
        with self._session() as s:
            rows = s.execute(select(Token).order_by(Token.id)).scalars().all()
        return [
            {
                "id": int(r.id),
                "name": r.name,
                "created_at": int(r.created_at),
                "last_used_at": None if r.last_used_at is None else int(r.last_used_at),
                "enabled": int(r.enabled),
            }
            for r in rows
        ]

    def disable_api_key(self, name: str) -> bool:
        with self._lock, self._session() as s:
            rows = s.execute(select(Token).where(Token.name == name)).scalars().all()
            for row in rows:
                row.enabled = 0
            return bool(rows)

    # -- 调用方令牌 --------------------------------------------------------
    def insert_token(
        self,
        *,
        name: str,
        key_prefix: str,
        key_hash: str,
        scopes_json: str,
        business: str,
        monthly_limit: int | None,
        max_concurrent_stream: int,
        enabled: bool = True,
        created_at: int | None = None,
    ) -> int:
        row = Token(
            name=name,
            key_prefix=key_prefix,
            key_hash=key_hash,
            scopes=scopes_json,
            business=business,
            monthly_limit=monthly_limit,
            max_concurrent_stream=int(max_concurrent_stream),
            enabled=1 if enabled else 0,
            created_at=int(created_at if created_at is not None else time.time()),
        )
        with self._lock, self._session() as s:
            s.add(row)
            s.flush()
            return int(row.id)

    def _token_rows(self, stmt: Any) -> list[dict[str, Any]]:
        with self._session() as s:
            rows = s.execute(stmt).scalars().all()
        return [self._token_row(r) for r in rows]

    def token_auth_rows(self) -> list[dict[str, Any]]:
        return self._token_rows(select(Token).order_by(Token.id))

    def get_token(self, token_id: int) -> dict[str, Any] | None:
        with self._session() as s:
            r = s.get(Token, int(token_id))
        return self._token_row(r) if r is not None else None

    def find_tokens_by_name(self, name: str) -> list[dict[str, Any]]:
        return self._token_rows(select(Token).where(Token.name == name).order_by(Token.id))

    def update_token(self, token_id: int, fields: dict[str, Any]) -> bool:
        allowed = ("scopes", "monthly_limit", "max_concurrent_stream", "enabled")
        changes = {k: v for k, v in fields.items() if k in allowed}
        if not changes:
            return False
        with self._lock, self._session() as s:
            row = s.get(Token, int(token_id))
            if row is None:
                return False
            for k, v in changes.items():
                setattr(row, k, v)
            return True

    def replace_token_secret(
        self,
        token_id: int,
        *,
        key_prefix: str,
        key_hash: str,
        scopes_json: str,
        business: str,
        max_concurrent_stream: int,
    ) -> None:
        with self._lock, self._session() as s:
            row = s.get(Token, int(token_id))
            if row is None:
                return
            row.key_prefix = key_prefix
            row.key_hash = key_hash
            row.scopes = scopes_json
            row.business = business
            row.monthly_limit = None
            row.max_concurrent_stream = int(max_concurrent_stream)
            row.enabled = 1

    def delete_token(self, token_id: int) -> bool:
        with self._lock, self._session() as s:
            row = s.get(Token, int(token_id))
            if row is None:
                return False
            s.delete(row)
            # 用量记录属该令牌，删除时一并清理，避免孤儿数据（旧版遗留问题）。
            s.execute(delete(TokenUsage).where(TokenUsage.token_id == int(token_id)))
            return True

    def disable_tokens_by_name(self, name: str) -> int:
        with self._lock, self._session() as s:
            rows = s.execute(select(Token).where(Token.name == name)).scalars().all()
            for row in rows:
                row.enabled = 0
            return len(rows)

    def token_count(self) -> int:
        with self._session() as s:
            n = s.execute(select(func.count(Token.id))).scalar_one()
        return int(n or 0)

    def touch_tokens(self, items: list[tuple[int, int]]) -> None:
        if not items:
            return
        with self._lock, self._session() as s:
            for token_id, ts in items:
                row = s.get(Token, int(token_id))
                if row is not None:
                    row.last_used_at = int(ts)

    def add_token_usage(self, token_id: int, capability: str, billing_month: str, amount: float = 1.0) -> None:
        row = TokenUsage(
            token_id=int(token_id),
            capability=capability,
            billing_month=billing_month,
            amount=float(amount),
            created_at=int(time.time()),
        )
        with self._lock, self._session() as s:
            s.add(row)

    def token_used(self, token_id: int, billing_month: str) -> float:
        with self._session() as s:
            total = s.execute(
                select(func.coalesce(func.sum(TokenUsage.amount), 0.0)).where(
                    TokenUsage.token_id == int(token_id),
                    TokenUsage.billing_month == billing_month,
                )
            ).scalar_one()
        return float(total or 0.0)

    def token_usage_by_token(self, billing_month: str) -> dict[int, float]:
        with self._session() as s:
            rows = s.execute(
                select(TokenUsage.token_id, func.coalesce(func.sum(TokenUsage.amount), 0.0))
                .where(TokenUsage.billing_month == billing_month)
                .group_by(TokenUsage.token_id)
            ).all()
        return {int(r[0]): float(r[1] or 0.0) for r in rows}

    def token_usage_rows(
        self, *, since: int, until: int | None = None, token_id: int | None = None
    ) -> list[dict[str, Any]]:
        """按时间区间取令牌调用流水（带令牌名/业务），供管理面多维度报表使用。

        不跨表写库、不缓存：报表要的是与 token_usage 流水一致的实时口径。
        until 为开区间上界，避免跨天边界重复计数。
        """
        from .orm import Token

        stmt = (
            select(
                TokenUsage.token_id,
                TokenUsage.capability,
                TokenUsage.created_at,
                TokenUsage.amount,
                Token.name.label("token_name"),
                Token.business.label("business"),
            )
            .join(Token, Token.id == TokenUsage.token_id)
            .where(TokenUsage.created_at >= int(since))
        )
        if until is not None:
            stmt = stmt.where(TokenUsage.created_at < int(until))
        if token_id is not None:
            stmt = stmt.where(TokenUsage.token_id == int(token_id))
        with self._session() as s:
            rows = s.execute(stmt.order_by(TokenUsage.created_at)).all()
        return [
            {
                "token_id": int(r[0]),
                "capability": r[1],
                "created_at": int(r[2]),
                "amount": float(r[3] or 0.0),
                "token_name": r[4],
                "business": r[5],
            }
            for r in rows
        ]

    # -- 配置（入数据库）---------------------------------------------------
    def load_config(self) -> tuple[dict[str, Any], list[dict[str, Any]]] | None:
        """返回 (settings_dict, providers_raw_list)；库里没有配置时 None。"""
        with self._session() as s:
            setting = s.get(Setting, "settings")
            if setting is None:
                return None
            settings = json.loads(setting.value)
            rows = s.execute(select(ProviderConfig).order_by(ProviderConfig.position, ProviderConfig.name)).scalars().all()
            providers = [
                {
                    "name": r.name,
                    "type": r.type,
                    "enabled": bool(r.enabled),
                    "priority": int(r.priority),
                    "weight": float(r.weight),
                    "capabilities": json.loads(r.capabilities),
                    "quota": json.loads(r.quota),
                    "secrets": _decode_secrets_ref(r.secrets_ref),
                    "options": json.loads(r.options),
                }
                for r in rows
            ]
        return settings, providers

    def save_config(
        self, settings: dict[str, Any], providers: list[dict[str, Any]], *, source: str | None = None
    ) -> None:
        """整体覆盖配置并自增版本号。source 一并写：配置内容与来源必须原子落库，
        否则两步之间进程被杀会让页面保存的配置在下次启动被 providers.yaml 重新覆盖。"""
        with self._lock, self._session() as s:
            s.execute(delete(ProviderConfig))
            s.merge(Setting(key="settings", value=json.dumps(settings, ensure_ascii=False)))
            for idx, p in enumerate(providers):
                s.add(
                    ProviderConfig(
                        name=str(p["name"]),
                        position=int(p.get("position", idx)),
                        type=str(p["type"]),
                        enabled=1 if p.get("enabled", True) else 0,
                        priority=int(p.get("priority", 100)),
                        weight=float(p.get("weight", 1.0)),
                        capabilities=json.dumps(list(p.get("capabilities", [])), ensure_ascii=False),
                        quota=json.dumps(dict(p.get("quota", {})), ensure_ascii=False),
                        secrets_ref=_encode_secrets_ref(p.get("secrets")),
                        options=json.dumps(dict(p.get("options", {})), ensure_ascii=False),
                    )
                )
            self._bump_version_locked(s)
            if source is not None:
                src = s.get(ConfigMeta, "source")
                value = 1 if source == "page" else 0
                if src is None:
                    s.add(ConfigMeta(key="source", value=value))
                else:
                    src.value = value

    @staticmethod
    def _bump_version_locked(s: Session) -> int:
        row = s.get(ConfigMeta, "revision")
        if row is None:
            row = ConfigMeta(key="revision", value=1)
            s.add(row)
        else:
            row.value = int(row.value) + 1
        return int(row.value)

    def config_version(self) -> int:
        with self._session() as s:
            row = s.get(ConfigMeta, "revision")
            return int(row.value) if row is not None else 0

    def bump_config_version(self) -> int:
        with self._lock, self._session() as s:
            return self._bump_version_locked(s)

    def touch_config_version(self, version: int) -> None:
        """外部（seed）写库后同步内存里的 last-seen 版本，避免误触发重载。"""
        self._config_seen_version = int(version)

    def config_source(self) -> str:
        """当前库内配置的来源：file（文件种子/默认）或 page（页面保存）。

        数据库是配置真相源，但 providers.yaml 仍可作为首次种子。区分来源后：
        只有 file 来源才允许被 providers.yaml 后续导入覆盖；page 来源在进程重启后
        必须原样保留，否则页面保存的配置会在每次容器启动时被镜像里的 yaml 静默回滚。
        未标记的历史库按 file 处理，兼容升级。
        """
        with self._session() as s:
            row = s.get(ConfigMeta, "source")
            if row is None:
                return "file"
            return "page" if int(row.value) == 1 else "file"

    def set_config_source(self, source: str) -> None:
        with self._lock, self._session() as s:
            row = s.get(ConfigMeta, "source")
            value = 1 if source == "page" else 0
            if row is None:
                s.add(ConfigMeta(key="source", value=value))
            else:
                row.value = value

    # -- 管理面用户 / 会话 --------------------------------------------------
    def list_admin_users(self) -> list[dict[str, Any]]:
        from .orm import AdminUser

        with self._session() as s:
            rows = s.execute(select(AdminUser).order_by(AdminUser.username)).scalars().all()
        return [
            {
                "username": r.username,
                "created_at": int(r.created_at),
                "must_change": bool(r.must_change),
            }
            for r in rows
        ]

    def get_admin_user(self, username: str) -> dict[str, Any] | None:
        from .orm import AdminUser

        with self._session() as s:
            r = s.get(AdminUser, str(username))
            if r is None:
                return None
            return {
                "username": r.username,
                "password_hash": r.password_hash,
                "created_at": int(r.created_at),
                "must_change": bool(r.must_change),
            }

    def upsert_admin_user(self, username: str, password_hash: str, *, must_change: bool = False) -> None:
        from .orm import AdminUser

        with self._lock, self._session() as s:
            row = s.get(AdminUser, str(username))
            if row is None:
                s.add(
                    AdminUser(
                        username=str(username),
                        password_hash=password_hash,
                        created_at=int(time.time()),
                        must_change=1 if must_change else 0,
                    )
                )
            else:
                row.password_hash = password_hash
                row.must_change = 1 if must_change else 0

    def create_admin_if_none(self, username: str, password_hash: str, *, must_change: bool = False) -> bool:
        """仅当库里没有任何管理员时创建，返回是否创建成功。

        判空与写入在同一把锁、同一个事务里完成，消除首启向导的 TOCTOU 竞争：
        并发的两个 /setup 请求最多只有一个能成功。
        """
        from .orm import AdminUser
        from sqlalchemy import func

        with self._lock, self._session() as s:
            count = s.execute(select(func.count()).select_from(AdminUser)).scalar_one()
            if int(count) > 0:
                return False
            s.add(
                AdminUser(
                    username=str(username),
                    password_hash=password_hash,
                    created_at=int(time.time()),
                    must_change=1 if must_change else 0,
                )
            )
            return True

    def delete_admin_user(self, username: str) -> bool:
        from .orm import AdminUser, AdminSession

        with self._lock, self._session() as s:
            row = s.get(AdminUser, str(username))
            if row is None:
                return False
            s.delete(row)
            s.execute(delete(AdminSession).where(AdminSession.username == str(username)))
            return True

    @staticmethod
    def _session_key(token: str | None) -> str:
        """会话 token 只存 sha256：库泄露也不会直接拿到可用的会话凭证。"""
        if not token:
            return ""
        return hashlib.sha256(str(token).encode("utf-8")).hexdigest()

    def create_session(self, token: str, username: str, expires_at: int) -> None:
        from .orm import AdminSession

        with self._lock, self._session() as s:
            s.add(
                AdminSession(
                    token=self._session_key(token),
                    username=str(username),
                    expires_at=int(expires_at),
                    created_at=int(time.time()),
                )
            )

    def get_session(self, token: str) -> dict[str, Any] | None:
        from .orm import AdminSession

        key = self._session_key(token)
        if not key:
            return None
        with self._session() as s:
            r = s.get(AdminSession, key)
            if r is None:
                return None
            # 返回原始 token，validate_session 会把它透传给调用方（Cookie 保持原值）。
            return {"token": token, "username": r.username, "expires_at": int(r.expires_at)}

    def delete_session(self, token: str) -> None:
        from .orm import AdminSession

        key = self._session_key(token)
        if not key:
            return
        with self._lock, self._session() as s:
            r = s.get(AdminSession, key)
            if r is not None:
                s.delete(r)

    def delete_expired_sessions(self, *, now: int | None = None) -> int:
        from .orm import AdminSession

        now = int(now if now is not None else time.time())
        with self._lock, self._session() as s:
            return int(s.execute(delete(AdminSession).where(AdminSession.expires_at <= now)).rowcount or 0)

    def delete_user_sessions_except(self, username: str, keep_token: str | None = None) -> int:
        """修改口令后吊销该管理员除当前会话外的全部其它会话。"""
        from .orm import AdminSession

        keep_key = self._session_key(keep_token) if keep_token else ""
        stmt = delete(AdminSession).where(AdminSession.username == str(username))
        if keep_key:
            stmt = stmt.where(AdminSession.token != keep_key)
        with self._lock, self._session() as s:
            return int(s.execute(stmt).rowcount or 0)

    # -- 审计日志 + schema 版本 ---------------------------------------------
    def append_audit(
        self,
        *,
        actor: str,
        action: str,
        outcome: str,
        target: str | None = None,
        detail: dict[str, Any] | None = None,
        ip: str | None = None,
        created_at: int | None = None,
    ) -> None:
        from .orm import AuditLog

        row = AuditLog(
            created_at=int(created_at if created_at is not None else time.time()),
            actor=str(actor)[:64],
            action=str(action)[:64],
            outcome=str(outcome)[:16],
            target=None if target is None else str(target)[:128],
            detail=json.dumps(detail, ensure_ascii=False) if detail else None,
            ip=None if ip is None else str(ip)[:64],
        )
        with self._lock, self._session() as s:
            s.add(row)

    def query_audit(
        self,
        *,
        limit: int = 50,
        offset: int = 0,
        actor: str | None = None,
        action: str | None = None,
        since: int | None = None,
    ) -> list[dict[str, Any]]:
        from .orm import AuditLog

        stmt = select(AuditLog).order_by(AuditLog.id.desc()).offset(max(0, int(offset))).limit(int(limit))
        if actor:
            stmt = stmt.where(AuditLog.actor == actor)
        if action:
            stmt = stmt.where(AuditLog.action == action)
        if since is not None:
            stmt = stmt.where(AuditLog.created_at >= int(since))
        with self._session() as s:
            rows = s.execute(stmt).scalars().all()
        return [
            {
                "id": int(r.id),
                "created_at": int(r.created_at),
                "actor": r.actor,
                "action": r.action,
                "outcome": r.outcome,
                "target": r.target,
                "detail": r.detail,
                "ip": r.ip,
            }
            for r in rows
        ]

    def count_audit(
        self,
        *,
        actor: str | None = None,
        action: str | None = None,
        since: int | None = None,
    ) -> int:
        from .orm import AuditLog

        stmt = select(func.count(AuditLog.id))
        if actor:
            stmt = stmt.where(AuditLog.actor == actor)
        if action:
            stmt = stmt.where(AuditLog.action == action)
        if since is not None:
            stmt = stmt.where(AuditLog.created_at >= int(since))
        with self._session() as s:
            return int(s.execute(stmt).scalar_one() or 0)

    def purge_audit(self, *, before: int) -> int:
        """清理指定时间之前的审计日志，返回删除条数（日志保留策略核心）。"""
        from .orm import AuditLog

        with self._lock, self._session() as s:
            return int(s.execute(delete(AuditLog).where(AuditLog.created_at < int(before))).rowcount or 0)

    def set_schema_version(self, version: int) -> None:
        from .orm import SchemaVersion

        with self._lock, self._session() as s:
            row = s.get(SchemaVersion, "schema")
            if row is None:
                s.add(SchemaVersion(key="schema", version=int(version)))
            else:
                row.version = int(version)

    def get_schema_version(self) -> int:
        from .orm import SchemaVersion

        with self._session() as s:
            row = s.get(SchemaVersion, "schema")
            return int(row.version) if row is not None else 0

    # -- 维护 ---------------------------------------------------------------
    def checkpoint(self) -> None:
        """sqlite：把 WAL 收进主库；其余数据库无操作。"""
        if not self.is_sqlite:
            return
        with self._lock:
            with self._engine.connect() as conn:
                conn.exec_driver_sql("PRAGMA wal_checkpoint(TRUNCATE)")

    def dispose(self) -> None:
        self._engine.dispose()

    @staticmethod
    def _token_row(row: Token) -> dict[str, Any]:
        scopes = json.loads(row.scopes) if row.scopes else []
        limit = row.monthly_limit
        return {
            "id": int(row.id),
            "name": str(row.name),
            "key_prefix": str(row.key_prefix),
            "key_hash": str(row.key_hash),
            "scopes": list(scopes),
            "business": str(row.business),
            "monthly_limit": None if limit is None else int(limit),
            "max_concurrent_stream": int(row.max_concurrent_stream),
            "enabled": bool(row.enabled),
            "created_at": int(row.created_at),
            "last_used_at": None if row.last_used_at is None else int(row.last_used_at),
        }


__all__ = ["Store", "UsageRecordView", "normalize_database_url", "database_url_from_env"]
