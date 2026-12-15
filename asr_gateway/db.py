"""持久层：SQLAlchemy 封装（sqlite 默认，DATABASE_URL 可切 PostgreSQL/MySQL）。

用量、令牌和请求租约集中在 Store，业务层无需感知数据库方言。
另外新增「配置入数据库」所需的 CRUD：settings / providers / config_version。

为什么用 ORM：把存储细节收敛到一层，切换数据库只需改 DATABASE_URL 与驱动，
不必改 quota / tokens / router 等业务代码。单机仍用 sqlite（零运维），
需要多实例或托管数据库时切 PostgreSQL 即可。
"""

from __future__ import annotations

import hashlib
import hmac
import json
import logging
import threading
import uuid
import weakref
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator, Mapping

from sqlalchemy import String, bindparam, case, cast, delete, func, inspect, select, text, update
from sqlalchemy.orm import Session

from . import secret_box
from .orm import (
    ConfigMeta,
    ProviderConfig,
    RemoteCalibration,
    Reservation,
    ReservationLease,
    Setting,
    Token,
    TokenUsage,
    UsageRecord,
    create_db_engine,
    database_url_from_env,
    normalize_database_url,
)


logger = logging.getLogger(__name__)
LEASE_SECONDS = 120


class Lease:
    """由请求句柄持有，异常丢弃时不再续租。"""

    def __init__(self) -> None:
        self.id = uuid.uuid4().hex


class ConfigVersionConflict(Exception):
    """配置版本不匹配（乐观锁）。由 engine 层转成 409 Conflict。"""

    def __init__(self, current: int) -> None:
        self.current = current
        super().__init__(f"配置已被其他会话更新（当前版本 {current}）")


def _encode_secrets_ref(value: Any, name: str = "") -> str | None:
    """页面直填的密钥对象序列化为 JSON 后用 ASR_SECRETS_KEY 加密入库（AAD 绑定提供商名称）。"""
    if not value:
        return None
    if not isinstance(value, Mapping):
        raise ValueError("secrets 必须是密钥对象")
    return secret_box.seal(name, json.dumps(dict(value), ensure_ascii=False))


def _decode_secrets_ref(value: str | None, name: str = "") -> Any:
    """解密还原页面直填的密钥对象。"""
    if not value:
        return None
    return json.loads(secret_box.unseal(name, value))


class Store:
    """SQLAlchemy 存储。每次操作一个短 session；sqlite 下由 WAL + 进程内锁保证一致。"""

    def __init__(self, path: str | Path) -> None:
        raw = str(path)
        self.path: Path = Path(raw)  # 保留：测试与排障会读取该路径（sqlite 文件）
        self.url: str = database_url_from_env(raw)
        self._engine, self._session_factory = create_db_engine(self.url)
        self._lock = threading.RLock()
        self._stopping = threading.Event()
        self._heartbeat: threading.Thread | None = None
        self._active: weakref.WeakValueDictionary[str, Lease] = weakref.WeakValueDictionary()
        self._next_sweep = 0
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

    def init_schema(self) -> None:
        """应用 schema：唯一路径是 Alembic 版本化迁移。

        生产由 CI 的 migrate 步骤显式执行；这里对已到 head 的库是空操作，
        保证单进程本地启动也有完整表结构。没有 create_all 兜底、没有旧库 stamp。
        """
        from alembic import command
        from alembic.config import Config

        project_root = Path(__file__).resolve().parent.parent
        cfg = Config(str(project_root / "alembic.ini"))
        cfg.set_main_option("script_location", str(project_root / "migrations"))
        cfg.set_main_option("sqlalchemy.url", self.url)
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

    def usage_totals(
        self, billing_month: str, providers: list[str] | None = None, biz: str | None = None,
    ) -> dict[tuple[str, str], float]:
        stmt = select(UsageRecord.provider, UsageRecord.biz, func.sum(UsageRecord.amount)).where(
            UsageRecord.billing_month == billing_month,
        ).group_by(UsageRecord.provider, UsageRecord.biz)
        if providers is not None:
            stmt = stmt.where(UsageRecord.provider.in_(providers), UsageRecord.biz == biz)
        with self._session() as s:
            return {(name, cap): float(total) for name, cap, total in s.execute(stmt)}

    def calibration_totals(
        self, month: str, providers: list[str] | None = None, biz: str | None = None,
    ) -> dict[tuple[str, str], float]:
        stmt = select(RemoteCalibration.provider, RemoteCalibration.biz, RemoteCalibration.amount).where(
            RemoteCalibration.billing_month == month,
        )
        if providers is not None:
            stmt = stmt.where(RemoteCalibration.provider.in_(providers), RemoteCalibration.biz == biz)
        with self._session() as s:
            return {(name, cap): float(amount) for name, cap, amount in s.execute(stmt)}

    # -- 共享预占（跨进程）--------------------------------------------------
    @contextmanager
    def _budget_session(self, key: str) -> Iterator[Session]:
        """从读取已用/在途到写入租约或流水都持同一把数据库锁，包括首次建桶。"""
        with self._lock, self._session() as s:
            dialect = self._engine.dialect.name
            if dialect == "sqlite":
                s.execute(text("BEGIN IMMEDIATE"))
            elif dialect == "postgresql":
                s.execute(text("SELECT pg_advisory_xact_lock(hashtext(:key))"), {"key": key})
            elif dialect in ("mysql", "mariadb"):
                from sqlalchemy.dialects.mysql import insert
                stmt = insert(Reservation).values(key=key, amount=0.0, updated_at=int(time.time()))
                s.execute(stmt.on_duplicate_key_update(updated_at=stmt.inserted.updated_at))
            else:
                raise RuntimeError(f"不支持原子预占的数据库：{dialect}")
            yield s

    def _track(self, lease: Lease) -> None:
        # 每个 Store 仅在有活跃请求时维持一条心跳。弱引用不延长异常退出请求的寿命。
        with self._lock:
            self._active[lease.id] = lease
            if self._heartbeat is None:
                self._heartbeat = threading.Thread(target=self._heartbeat_loop, name="asr-leases", daemon=True)
                self._heartbeat.start()

    def _heartbeat_loop(self) -> None:
        while not self._stopping.wait(LEASE_SECONDS / 4):
            with self._lock:
                if not self._active:
                    self._heartbeat = None
                    return
                try:
                    self._renew_leases()
                except Exception:
                    logger.exception("预占租约续期失败")

    def _renew_leases(self) -> None:
        now = int(time.time())
        ids = list(self._active)
        with self._session() as s:
            for offset in range(0, len(ids), 500):
                s.execute(update(ReservationLease).where(
                    ReservationLease.lease_id.in_(ids[offset:offset + 500]),
                    ReservationLease.expires_at > now,
                ).values(expires_at=now + LEASE_SECONDS))

    @staticmethod
    def _inflight(s: Session, key: str, now: int) -> float:
        return float(s.scalar(select(func.sum(ReservationLease.amount)).where(
            ReservationLease.key == key, ReservationLease.expires_at > now,
        )) or 0.0)

    def reservation_amount(self, key: str) -> float:
        with self._session() as s:
            return self._inflight(s, key, int(time.time()))

    def reservation_totals(self, keys: list[str] | None = None) -> dict[str, float]:
        stmt = select(ReservationLease.key, func.sum(ReservationLease.amount)).where(
            ReservationLease.expires_at > int(time.time())
        ).group_by(ReservationLease.key)
        with self._session() as s:
            if keys is None:
                return dict(s.execute(stmt).all())
            totals = {}
            for offset in range(0, len(keys), 500):
                totals.update(s.execute(stmt.where(ReservationLease.key.in_(keys[offset:offset + 500]))).all())
            return totals

    def try_reserve(
        self, *, key: str, need: float, available: float | None, lease: Lease | None = None,
        token_month: tuple[int, str] | None = None, provider_month: tuple[str, str, str] | None = None,
        allow_partial: bool = False,
    ) -> float | None:
        """available 传完整上限；在同一事务内减一次已用和一次在途，不依赖路由快照。"""
        with self._budget_session(key) as s:
            now = int(time.time())
            if now >= self._next_sweep:
                s.execute(delete(ReservationLease).where(ReservationLease.expires_at <= now))
                self._next_sweep = now + LEASE_SECONDS
            if available is not None:
                used = 0.0
                if token_month:
                    token_id, month = token_month
                    used = float(s.scalar(select(func.sum(TokenUsage.amount)).where(
                        TokenUsage.token_id == token_id, TokenUsage.billing_month == month,
                    )) or 0.0)
                elif provider_month:
                    provider, biz, month = provider_month
                    local = s.scalar(select(func.sum(UsageRecord.amount)).where(
                        UsageRecord.provider == provider, UsageRecord.biz == biz,
                        UsageRecord.billing_month == month,
                    ))
                    calibration = s.get(RemoteCalibration, provider_month)
                    used = max(float(local or 0.0), float(calibration.amount) if calibration else 0.0)
                left = available - used - self._inflight(s, key, now)
                if allow_partial and left >= 1.0:
                    need = min(need, left)
                if need > left + 1e-9:
                    return None
            # 无请求句柄的旧式直接调用保留按量增减，仅操作独立的 direct 桶。
            direct = None if lease else s.get(ReservationLease, (key, "direct"))
            if direct is None:
                s.add(ReservationLease(
                    key=key, lease_id=lease.id if lease else "direct", amount=need,
                    expires_at=now + LEASE_SECONDS,
                ))
            else:
                direct.amount = need + (direct.amount if direct.expires_at > now else 0.0)
                direct.expires_at = now + LEASE_SECONDS
        if lease:
            self._track(lease)
        return need

    @staticmethod
    def _release(s: Session, key: str, lease: Lease | None) -> bool:
        result = s.execute(delete(ReservationLease).where(
            ReservationLease.key == key,
            ReservationLease.lease_id == (lease.id if lease else "direct"),
        ))
        return bool(result.rowcount)

    def release_reservation(
        self, *, key: str, lease: Lease | None = None, need: float | None = None,
    ) -> None:
        with self._budget_session(key) as s:
            if lease is None and need is not None:
                direct = s.get(ReservationLease, (key, "direct"))
                if direct is not None and direct.amount > need:
                    direct.amount -= need
                    return
            self._release(s, key, lease)

    def release_and_record_usage(
        self, *, key: str, lease: Lease, provider: str, biz: str, billing_month: str,
        unit: str, amount: float, duration_seconds: float | None = None,
        request_id: str | None = None,
    ) -> None:
        """只有首次收回本次租约的事务可以记账；失败整体回滚。"""
        with self._budget_session(key) as s:
            if self._release(s, key, lease) and amount > 0:
                s.add(UsageRecord(
                    provider=provider, biz=biz, billing_month=billing_month, unit=unit,
                    amount=float(amount), duration_seconds=duration_seconds,
                    request_id=request_id, created_at=int(time.time()),
                ))

    def release_and_record_token_usage(
        self, *, key: str, lease: Lease, token_id: int, capability: str,
        billing_month: str, points: float,
    ) -> None:
        with self._budget_session(key) as s:
            if self._release(s, key, lease) and points > 0:
                s.add(TokenUsage(
                    token_id=int(token_id), capability=capability,
                    billing_month=billing_month, amount=float(points), created_at=int(time.time()),
                ))

    # -- 登录失败计数（跨进程共享）-----------------------------------------
    def login_failure_state(self, key: str) -> tuple[int, float]:
        """返回 (失败次数, 距最后一次失败的秒数)。"""
        with self._session() as s:
            row = s.get(Reservation, key)
            if row is None:
                return 0, 0.0
            return int(row.amount), float(max(0, int(time.time()) - int(row.updated_at)))

    def record_login_failure(self, key: str) -> int:
        with self._lock, self._session() as s:
            row = s.get(Reservation, key)
            now = int(time.time())
            if row is None:
                s.add(Reservation(key=key, amount=1.0, updated_at=now))
                return 1
            count = int(row.amount) + 1
            row.amount = float(count)
            row.updated_at = now
            return count

    def clear_login_failures(self, key: str) -> None:
        with self._lock, self._session() as s:
            row = s.get(Reservation, key)
            if row is not None:
                s.delete(row)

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

    def match_token(self, digest: str) -> dict[str, Any] | None:
        """保持逐个常量时间比较，分块读取摘要，仅为最终仍匹配的行解码 scopes。"""
        with self._session() as s:
            matched = None
            stmt = select(Token.id, Token.key_hash).execution_options(yield_per=256)
            for token_id, stored in s.execute(stmt):
                if hmac.compare_digest(digest, stored):
                    matched = token_id
            if matched is None:
                return None
            row = s.scalar(select(Token).where(Token.id == matched, Token.key_hash == digest))
            return self._token_row(row) if row is not None else None

    def token_auth_rows(self) -> list[dict[str, Any]]:
        return self._token_rows(select(Token).order_by(Token.id))

    def token_page(self, limit: int, offset: int) -> list[dict[str, Any]]:
        return self._token_rows(select(Token).order_by(Token.id).limit(limit).offset(offset))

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
            # 同一批走一次 executemany，多实例延迟写入也不能把时间拨回。
            table = Token.__table__
            ts = bindparam("stamp")
            stmt = table.update().where(
                table.c.id == bindparam("tid"),
                (table.c.last_used_at.is_(None)) | (table.c.last_used_at < ts),
            ).values(last_used_at=ts)
            s.connection().execute(stmt, [{"tid": int(tid), "stamp": int(t)} for tid, t in items])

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

    def token_usage_by_token(self, billing_month: str, ids: list[int] | None = None) -> dict[int, float]:
        stmt = select(TokenUsage.token_id, func.sum(TokenUsage.amount)).where(
            TokenUsage.billing_month == billing_month,
        ).group_by(TokenUsage.token_id)
        if ids is not None:
            stmt = stmt.where(TokenUsage.token_id.in_(ids))
        with self._session() as s:
            return {int(tid): float(amount) for tid, amount in s.execute(stmt)}

    def business_totals(self, business: str, month: str) -> dict[str, Any]:
        """数据面仅取所属业务的合计；流水和预占分开加总，不做多对多连接。"""
        member = Token.business == business
        points_key = "token:" + cast(Token.id, String) + ":points:" + month
        with self._session() as s:
            count, limited, limit = s.execute(select(
                func.count(Token.id), func.count(Token.monthly_limit), func.sum(Token.monthly_limit)
            ).where(member)).one()
            used = s.scalar(select(func.sum(TokenUsage.amount)).join(
                Token, Token.id == TokenUsage.token_id
            ).where(member, TokenUsage.billing_month == month))
            held = s.scalar(select(func.sum(ReservationLease.amount)).join(
                Token, ReservationLease.key == points_key
            ).where(member, ReservationLease.expires_at > int(time.time())))
        return {
            "used": float(used or 0), "inflight": float(held or 0), "count": count,
            "unlimited": limited < count, "limit": int(limit or 0),
        }

    def token_usage_groups(
        self, *, since: int, until: int, token_id: int | None, day_starts: list[int],
    ) -> list[dict[str, Any]]:
        """先按本地日、令牌、能力汇总再返回。按应用时区午夜切日，不依赖数据库时区。"""
        ts = TokenUsage.created_at
        # 跨夏令时才需要校正日界，避免 365 天查询逐行匹配 365 个 CASE 条件。
        boundaries = [*day_starts, until]
        if all(b - a == 86400 for a, b in zip(boundaries, boundaries[1:])):
            day = ((ts - since) // 86400).label("day_index")
        else:
            day = case(*[(ts < end, i) for i, end in enumerate(boundaries[1:])]).label("day_index")
        grouped = select(
            TokenUsage.token_id, TokenUsage.capability, day,
            func.sum(TokenUsage.amount).label("amount"), func.count().label("calls"),
        ).where(ts >= since, ts < until)
        if token_id is not None:
            grouped = grouped.where(TokenUsage.token_id == token_id)
        totals = grouped.group_by(TokenUsage.token_id, TokenUsage.capability, day).subquery()
        stmt = select(totals, Token.name.label("token_name"), Token.business).join(
            Token, Token.id == totals.c.token_id
        )
        with self._session() as s:
            return [dict(row) for row in s.execute(stmt).mappings()]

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
                    "secrets": _decode_secrets_ref(r.secrets_ref, r.name),
                    "options": json.loads(r.options),
                }
                for r in rows
            ]
        return settings, providers

    def load_config_with_version(
        self,
    ) -> tuple[dict[str, Any], list[dict[str, Any]], int] | None:
        """配置与版本号在同一会话/快照中读取，避免读到旧配置却记下新版本。"""
        with self._session() as s:
            setting = s.get(Setting, "settings")
            if setting is None:
                return None
            settings = json.loads(setting.value)
            rows = s.execute(
                select(ProviderConfig).order_by(ProviderConfig.position, ProviderConfig.name)
            ).scalars().all()
            providers = [
                {
                    "name": r.name,
                    "type": r.type,
                    "enabled": bool(r.enabled),
                    "priority": int(r.priority),
                    "weight": float(r.weight),
                    "capabilities": json.loads(r.capabilities),
                    "quota": json.loads(r.quota),
                    "secrets": _decode_secrets_ref(r.secrets_ref, r.name),
                    "options": json.loads(r.options),
                }
                for r in rows
            ]
            version_row = s.get(ConfigMeta, "revision")
            version = int(version_row.value) if version_row is not None else 0
        return settings, providers, version

    def save_config(
        self, settings: dict[str, Any], providers: list[dict[str, Any]], *,
        source: str | None = None, expected_version: int | None = None,
    ) -> None:
        """整体覆盖配置并自增版本号。source 一并写：配置内容与来源必须原子落库。

        expected_version 不为空时，版本校验与写入在同一事务/同一语句中完成（真正的乐观锁），
        避免「先读后写」的 TOCTOU 让两个并发请求都通过校验。
        """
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
                        secrets_ref=_encode_secrets_ref(p.get("secrets"), str(p["name"])),
                        options=json.dumps(dict(p.get("options", {})), ensure_ascii=False),
                    )
                )
            if expected_version is None:
                self._bump_version_locked(s)
            else:
                row = s.get(ConfigMeta, "revision")
                current = int(row.value) if row is not None else 0
                if int(expected_version) != current:
                    raise ConfigVersionConflict(current)
                if row is None:
                    s.add(ConfigMeta(key="revision", value=1))
                else:
                    result = s.execute(
                        update(ConfigMeta)
                        .where(ConfigMeta.key == "revision", ConfigMeta.value == int(expected_version))
                        .values(value=int(expected_version) + 1)
                    )
                    if result.rowcount == 0:
                        raise ConfigVersionConflict(self.config_version())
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

    def purge_token_usage(self, *, before: int, keep_month: str | None = None) -> int:
        """清理指定时间之前的调用流水，返回删除条数。

        keep_month（当前计费月）的记录永不删除：令牌月度额度直接由 token_usage 按账期求和，
        删掉当月流水等于凭空把已用额度清零。历史账期已不再参与准入判断，可安全回收。
        """
        from .orm import TokenUsage

        stmt = delete(TokenUsage).where(TokenUsage.created_at < int(before))
        if keep_month:
            stmt = stmt.where(TokenUsage.billing_month != keep_month)
        with self._lock, self._session() as s:
            return int(s.execute(stmt).rowcount or 0)

    # -- 维护 ---------------------------------------------------------------
    def checkpoint(self) -> None:
        """sqlite：把 WAL 收进主库；其余数据库无操作。"""
        if not self.is_sqlite:
            return
        with self._lock:
            with self._engine.connect() as conn:
                conn.exec_driver_sql("PRAGMA wal_checkpoint(TRUNCATE)")

    def dispose(self) -> None:
        self._stopping.set()
        thread = self._heartbeat
        if thread:
            thread.join(timeout=2.0)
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


__all__ = ["Store", "normalize_database_url", "database_url_from_env"]
