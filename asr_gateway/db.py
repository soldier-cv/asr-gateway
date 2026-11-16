"""sqlite 本地存储：额度计量流水 + 网关 API Key + 远端对账快照。

为什么用 sqlite：
    单机单进程网关，需要的只是「追加写流水 + 按月聚合」，sqlite 零运维、事务可靠、
    进程崩溃也不会丢已提交记录。相比引入 Redis/PG，部署面小一个数量级。

表设计要点：
    * usage_records 只追加（append-only），按 (provider, biz, billing_month) 建索引，
      月度用量就是一次 SUM 聚合 —— 不做「计数器自增」，避免计数漂移无法审计；
    * 金额统一存**基准单位**（count 或 second），展示时再换算成「次 / 小时」；
    * remote_calibration 记录每天 GetUsageByDate 的远端值，用于校准本地流水。
"""

from __future__ import annotations

import sqlite3
import threading
import time
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterator

SCHEMA = """
CREATE TABLE IF NOT EXISTS usage_records (
    id               INTEGER PRIMARY KEY AUTOINCREMENT,
    provider         TEXT    NOT NULL,
    biz              TEXT    NOT NULL,
    billing_month    TEXT    NOT NULL,           -- YYYY-MM（自然月）
    unit             TEXT    NOT NULL,           -- count | second（基准单位）
    amount           REAL    NOT NULL,
    duration_seconds REAL,
    request_id       TEXT,
    created_at       INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_usage_provider_biz_month
    ON usage_records (provider, biz, billing_month);

CREATE TABLE IF NOT EXISTS remote_calibration (
    provider      TEXT    NOT NULL,
    biz           TEXT    NOT NULL,
    billing_month TEXT    NOT NULL,
    unit          TEXT    NOT NULL,
    amount        REAL    NOT NULL,              -- 基准单位
    source        TEXT    NOT NULL,              -- 例如 tencent:GetUsageByDate
    fetched_at    INTEGER NOT NULL,
    PRIMARY KEY (provider, biz, billing_month)
);

CREATE TABLE IF NOT EXISTS api_keys (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    name         TEXT    NOT NULL UNIQUE,
    key_hash     TEXT    NOT NULL UNIQUE,        -- sha256(明文)，只存哈希
    created_at   INTEGER NOT NULL,
    last_used_at INTEGER,
    enabled      INTEGER NOT NULL DEFAULT 1
);
"""


@dataclass(frozen=True)
class UsageRecord:
    provider: str
    biz: str
    billing_month: str
    unit: str
    amount: float
    duration_seconds: float | None
    request_id: str | None
    created_at: int


class Store:
    """sqlite 封装。每次操作独立连接（短事务），线程安全交给 sqlite 自身 + WAL。"""

    def __init__(self, path: str | Path) -> None:
        self.path = Path(path)
        self._lock = threading.RLock()
        if str(self.path) != ":memory:":
            self.path.parent.mkdir(parents=True, exist_ok=True)

    # -- 连接 ---------------------------------------------------------------
    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        conn = sqlite3.connect(str(self.path), timeout=15.0)
        conn.row_factory = sqlite3.Row
        try:
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA busy_timeout=15000")
            conn.execute("PRAGMA synchronous=NORMAL")
            yield conn
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    def init_schema(self) -> None:
        with self._lock, self._connect() as conn:
            conn.executescript(SCHEMA)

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
            return  # 零用量不落库（本地自建/失败调用）
        with self._lock, self._connect() as conn:
            conn.execute(
                "INSERT INTO usage_records"
                " (provider, biz, billing_month, unit, amount, duration_seconds, request_id, created_at)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    provider,
                    biz,
                    billing_month,
                    unit,
                    float(amount),
                    None if duration_seconds is None else float(duration_seconds),
                    request_id,
                    int(created_at if created_at is not None else time.time()),
                ),
            )

    def usage_for(self, provider: str, biz: str, billing_month: str) -> float:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT COALESCE(SUM(amount), 0) AS total FROM usage_records"
                " WHERE provider = ? AND biz = ? AND billing_month = ?",
                (provider, biz, billing_month),
            ).fetchone()
        return float(row["total"]) if row else 0.0

    def usage_totals(self, billing_month: str) -> dict[tuple[str, str], float]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT provider, biz, COALESCE(SUM(amount), 0) AS total FROM usage_records"
                " WHERE billing_month = ? GROUP BY provider, biz",
                (billing_month,),
            ).fetchall()
        return {(r["provider"], r["biz"]): float(r["total"]) for r in rows}

    def usage_record_count(self, provider: str, biz: str, billing_month: str) -> int:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT COUNT(*) AS n FROM usage_records"
                " WHERE provider = ? AND biz = ? AND billing_month = ?",
                (provider, biz, billing_month),
            ).fetchone()
        return int(row["n"]) if row else 0

    def recent_usage(self, limit: int = 50) -> list[UsageRecord]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT provider, biz, billing_month, unit, amount, duration_seconds, request_id, created_at"
                " FROM usage_records ORDER BY id DESC LIMIT ?",
                (int(limit),),
            ).fetchall()
        return [
            UsageRecord(
                provider=r["provider"],
                biz=r["biz"],
                billing_month=r["billing_month"],
                unit=r["unit"],
                amount=float(r["amount"]),
                duration_seconds=r["duration_seconds"],
                request_id=r["request_id"],
                created_at=int(r["created_at"]),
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
        with self._lock, self._connect() as conn:
            conn.execute(
                "INSERT INTO remote_calibration"
                " (provider, biz, billing_month, unit, amount, source, fetched_at)"
                " VALUES (?, ?, ?, ?, ?, ?, ?)"
                " ON CONFLICT(provider, biz, billing_month) DO UPDATE SET"
                "   unit=excluded.unit, amount=excluded.amount,"
                "   source=excluded.source, fetched_at=excluded.fetched_at",
                (
                    provider,
                    biz,
                    billing_month,
                    unit,
                    float(amount),
                    source,
                    int(fetched_at if fetched_at is not None else time.time()),
                ),
            )

    def get_calibration(self, provider: str, biz: str, billing_month: str) -> dict[str, Any] | None:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT provider, biz, billing_month, unit, amount, source, fetched_at"
                " FROM remote_calibration WHERE provider = ? AND biz = ? AND billing_month = ?",
                (provider, biz, billing_month),
            ).fetchone()
        if row is None:
            return None
        return {
            "provider": row["provider"],
            "biz": row["biz"],
            "billing_month": row["billing_month"],
            "unit": row["unit"],
            "amount": float(row["amount"]),
            "source": row["source"],
            "fetched_at": int(row["fetched_at"]),
        }

    def calibration_last_fetch(self, provider: str) -> int | None:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT MAX(fetched_at) AS ts FROM remote_calibration WHERE provider = ?", (provider,)
            ).fetchone()
        return int(row["ts"]) if row and row["ts"] is not None else None

    # -- API Key -----------------------------------------------------------
    def add_api_key(self, name: str, key_hash: str) -> None:
        with self._lock, self._connect() as conn:
            conn.execute(
                "INSERT INTO api_keys (name, key_hash, created_at, enabled) VALUES (?, ?, ?, 1)"
                " ON CONFLICT(name) DO UPDATE SET key_hash=excluded.key_hash, enabled=1",
                (name, key_hash, int(time.time())),
            )

    def enabled_key_hashes(self) -> list[tuple[int, str]]:
        with self._connect() as conn:
            rows = conn.execute("SELECT id, key_hash FROM api_keys WHERE enabled = 1").fetchall()
        return [(int(r["id"]), str(r["key_hash"])) for r in rows]

    def touch_api_key(self, key_id: int) -> None:
        with self._lock, self._connect() as conn:
            conn.execute("UPDATE api_keys SET last_used_at = ? WHERE id = ?", (int(time.time()), key_id))

    def list_api_keys(self) -> list[dict[str, Any]]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT id, name, created_at, last_used_at, enabled FROM api_keys ORDER BY id"
            ).fetchall()
        return [dict(r) for r in rows]

    def disable_api_key(self, name: str) -> bool:
        with self._lock, self._connect() as conn:
            cur = conn.execute("UPDATE api_keys SET enabled = 0 WHERE name = ?", (name,))
            return cur.rowcount > 0
