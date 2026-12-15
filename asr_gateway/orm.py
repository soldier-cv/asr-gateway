"""SQLAlchemy ORM 模型与引擎工厂。

数据访问统一走 SQLAlchemy（同步），因此底层数据库可替换：
    * 默认 sqlite（零运维、单机部署）；
    * 设置 DATABASE_URL 可切换到 PostgreSQL / MySQL 等（需安装对应驱动）。

STORE 的旧方法签名全部保留（见 db.py），业务层无需感知 ORM 的存在。
配置（供应商 + 全局设置）也落库，因此 env 只保留不可变值（管理令牌、
云厂商密钥、DATABASE_URL）。
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any

from sqlalchemy import (
    BigInteger,
    Column,
    Float,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    create_engine,
    event,
)
from sqlalchemy.engine import Engine
from sqlalchemy.orm import DeclarativeBase, sessionmaker
from sqlalchemy.pool import StaticPool


class Base(DeclarativeBase):
    pass


class UsageRecord(Base):
    __tablename__ = "usage_records"

    id = Column(Integer, primary_key=True, autoincrement=True)
    provider = Column(String(128), nullable=False)
    biz = Column(String(32), nullable=False)
    billing_month = Column(String(7), nullable=False)
    unit = Column(String(16), nullable=False)
    amount = Column(Float, nullable=False)
    duration_seconds = Column(Float, nullable=True)
    request_id = Column(String(128), nullable=True)
    created_at = Column(BigInteger, nullable=False)

    __table_args__ = (Index("idx_usage_provider_biz_month", "provider", "biz", "billing_month"),)


class Reservation(Base):
    """登录失败计数和旧版聚合预占；新版本预算只读写独立租约。

    key 采用命名空间前缀区分用途，数据库级原子写入保证多实例下护栏不失效。
    """

    __tablename__ = "reservations"

    key = Column(String(160), primary_key=True)
    amount = Column(Float, nullable=False, default=0.0)
    updated_at = Column(BigInteger, nullable=False)


class ReservationLease(Base):
    """一个请求对一个额度桶的独立预占。仅有效期内的租约参与准入。"""

    __tablename__ = "reservation_leases"

    key = Column(String(160), primary_key=True)
    lease_id = Column(String(32), primary_key=True)
    amount = Column(Float, nullable=False)
    expires_at = Column(BigInteger, nullable=False)

    __table_args__ = (
        Index("idx_lease_expiry", "expires_at"),
        Index("idx_lease_owner", "lease_id"),
    )


class RemoteCalibration(Base):
    __tablename__ = "remote_calibration"

    provider = Column(String(128), nullable=False, primary_key=True)
    biz = Column(String(32), nullable=False, primary_key=True)
    billing_month = Column(String(7), nullable=False, primary_key=True)
    unit = Column(String(16), nullable=False)
    amount = Column(Float, nullable=False)
    source = Column(String(128), nullable=False)
    fetched_at = Column(BigInteger, nullable=False)


class Token(Base):
    __tablename__ = "tokens"

    id = Column(Integer, primary_key=True, autoincrement=True)
    name = Column(String(64), nullable=False)
    key_prefix = Column(String(16), nullable=False)
    key_hash = Column(String(64), nullable=False, unique=True)
    scopes = Column(Text, nullable=False)
    business = Column(String(64), nullable=False)
    monthly_limit = Column(Integer, nullable=True)
    max_concurrent_stream = Column(Integer, nullable=False, default=1)
    enabled = Column(Integer, nullable=False, default=1)
    created_at = Column(BigInteger, nullable=False)
    last_used_at = Column(BigInteger, nullable=True)

    __table_args__ = (Index("idx_tokens_business", "business"),)


class TokenUsage(Base):
    __tablename__ = "token_usage"

    id = Column(Integer, primary_key=True, autoincrement=True)
    token_id = Column(Integer, ForeignKey("tokens.id", ondelete="CASCADE"), nullable=False, index=True)
    capability = Column(String(16), nullable=False)
    billing_month = Column(String(7), nullable=False)
    amount = Column(Float, nullable=False)
    created_at = Column(BigInteger, nullable=False)

    __table_args__ = (
        Index("idx_token_usage_token_month", "token_id", "billing_month"),
        Index("idx_token_usage_created", "created_at"),
    )


class ProviderConfig(Base):
    """供应商（账号池成员）配置。secrets_ref 存字符串引用，或页面内联填写的密钥 JSON。"""

    __tablename__ = "providers_config"

    name = Column(String(64), primary_key=True)
    position = Column(Integer, nullable=False, default=0)
    type = Column(String(32), nullable=False)
    enabled = Column(Integer, nullable=False, default=1)
    priority = Column(Integer, nullable=False, default=100)
    weight = Column(Float, nullable=False, default=1.0)
    capabilities = Column(Text, nullable=False)  # JSON 数组
    quota = Column(Text, nullable=False)  # JSON: {biz: {unit, monthly|unlimited}}
    secrets_ref = Column(Text, nullable=True)  # 字符串引用（env / env:XXX / secrets/xxx.env）或内联 JSON 对象
    options = Column(Text, nullable=False)  # JSON 对象


class Setting(Base):
    """全局设置。每个键一行，值为 JSON 文本，避免与具体字段耦合。"""

    __tablename__ = "gateway_settings"

    key = Column(String(64), primary_key=True)
    value = Column(Text, nullable=False)  # JSON


class ConfigMeta(Base):
    """配置版本号：页面每次改配置自增，ConfigManager 据此热重载。"""

    __tablename__ = "config_meta"

    key = Column(String(32), primary_key=True)
    value = Column(Integer, nullable=False, default=0)


class AdminUser(Base):
    """管理面用户（用户名 + 口令哈希）。与数据面令牌完全独立。"""

    __tablename__ = "admin_users"

    username = Column(String(64), primary_key=True)
    password_hash = Column(Text, nullable=False)
    created_at = Column(BigInteger, nullable=False)
    must_change = Column(Integer, nullable=False, default=0)


class AdminSession(Base):
    """管理面登录会话（随机 token，服务端存储，过期失效）。"""

    __tablename__ = "admin_sessions"

    token = Column(String(128), primary_key=True)
    username = Column(String(64), ForeignKey("admin_users.username", ondelete="CASCADE"), nullable=False)
    expires_at = Column(BigInteger, nullable=False)
    created_at = Column(BigInteger, nullable=False)


class AuditLog(Base):
    """审计日志：安全相关事件（登录、配置变更、令牌增删改、测活等）落库可查。"""

    __tablename__ = "audit_log"

    id = Column(Integer, primary_key=True, autoincrement=True)
    created_at = Column(BigInteger, nullable=False)
    actor = Column(String(64), nullable=False)       # admin 用户名 / token 前缀 / system
    action = Column(String(64), nullable=False)      # login / token.create / config.save ...
    outcome = Column(String(16), nullable=False)     # ok | denied | error
    target = Column(String(128), nullable=True)
    detail = Column(Text, nullable=True)             # JSON
    ip = Column(String(64), nullable=True)

    __table_args__ = (Index("idx_audit_created", "created_at"),)


def normalize_database_url(path_or_url: str | Path) -> str:
    """把 db_path 参数或 DATABASE_URL 归一化成 SQLAlchemy URL。

    * 含 ``://`` 的按 URL 处理（postgresql+psycopg2://...、sqlite:///...）；
    * ``:memory:`` → sqlite 内存库（测试用）；
    * 其余按 sqlite 文件路径处理。
    """
    text = str(path_or_url)
    if "://" in text:
        return text
    if text == ":memory:":
        return "sqlite:///:memory:"
    p = Path(text).expanduser()
    return f"sqlite:///{p.resolve()}"


def create_db_engine(url: str) -> tuple[Engine, Any]:
    """创建引擎与 sessionmaker。sqlite 内存库用 StaticPool + 单连接共享。"""
    is_sqlite = url.startswith("sqlite:")
    is_memory = url in ("sqlite:///:memory:", "sqlite://")

    kwargs: dict[str, Any] = {}
    if is_memory:
        kwargs["poolclass"] = StaticPool
        kwargs["connect_args"] = {"check_same_thread": False}
    engine = create_engine(url, future=True, **kwargs)

    if is_sqlite:

        @event.listens_for(engine, "connect")
        def _sqlite_pragmas(dbapi_conn: Any, _record: Any) -> None:
            cur = dbapi_conn.cursor()
            try:
                cur.execute("PRAGMA journal_mode=WAL")
                cur.execute("PRAGMA busy_timeout=15000")
                cur.execute("PRAGMA synchronous=NORMAL")
                cur.execute("PRAGMA foreign_keys=ON")
            finally:
                cur.close()

    session_factory = sessionmaker(bind=engine, expire_on_commit=False, future=True)
    return engine, session_factory


def database_url_from_env(default: str) -> str:
    """DATABASE_URL 优先；否则用 default（由 db_path 推导的 sqlite 路径）。"""
    return os.environ.get("DATABASE_URL", "").strip() or normalize_database_url(default)


__all__ = [
    "Base",
    "UsageRecord",
    "RemoteCalibration",
    "Token",
    "TokenUsage",
    "ProviderConfig",
    "Setting",
    "ConfigMeta",
    "AdminUser",
    "AdminSession",
    "AuditLog",
    "Reservation",
    "ReservationLease",
    "normalize_database_url",
    "create_db_engine",
    "database_url_from_env",
]
