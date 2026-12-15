"""预占按请求隔离；多 Engine 共用临时 SQLite，不接真实厂商。"""

from __future__ import annotations

import asyncio
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import event, select

from asr_gateway import db, quota
from asr_gateway.errors import ConcurrentLimit, QuotaExceeded
from asr_gateway.orm import Reservation, ReservationLease, TokenUsage
from asr_gateway.tokens import LastUsedWriter
from support import build_engine, run, tenant_provider


@pytest.fixture
def engines(tmp_path, monkeypatch):
    monkeypatch.delenv("DATABASE_URL", raising=False)
    providers = [tenant_provider("one", capabilities=("short", "file"), quota={
        "short": {"monthly": 4, "unit": "count"}, "file": {"monthly": 5, "unit": "second"},
    })]
    instances = [build_engine(tmp_path, providers=providers) for _ in range(2)]
    try:
        yield instances
    finally:
        for engine in instances:
            run(engine.aclose())


def issue(engine, limit=None, streams=2):
    return engine.tokens.issue(
        name="client", business="test", scopes=["short", "stream"],
        monthly_limit=limit, max_concurrent_stream=streams,
    )


@pytest.mark.parametrize(("cap", "limit", "error"), [
    ("short", 4, QuotaExceeded), ("stream", None, ConcurrentLimit),
])
def test_concurrent_admission_counts_once(engines, cap, limit, error):
    token = issue(engines[0], limit=limit, streams=4)
    barrier = threading.Barrier(10)

    def acquire(i):
        barrier.wait(timeout=5)
        try:
            return engines[i % 2].authorize_call(token["token"], cap)
        except error:
            return None

    with ThreadPoolExecutor(max_workers=10) as executor:
        permits = [p for p in executor.map(acquire, range(10)) if p is not None]
    assert len(permits) == 4
    service = engines[0].tokens
    assert service._inflight_for(token["id"]) == 4
    assert service._active_streams(token["id"]) == (4 if cap == "stream" else 0)
    for p in permits:
        p.commit(seconds=60)
        p.commit(seconds=60)
        p.release()
        p.release_stream()
        p.release_stream()
    assert service._inflight_for(token["id"]) == service._active_streams(token["id"]) == 0
    assert service.store.token_used(token["id"], quota.current_billing_month()) == 4


def test_provider_uses_high_water_plus_each_live_request_once(engines):
    one, two = engines
    spec = one.snapshot().find("one")
    one.quota.apply_calibration(provider="one", biz="short", amount_base=2, unit="count", source="test")
    barrier = threading.Barrier(6)

    def reserve(i):
        barrier.wait(timeout=5)
        q = engines[i % 2].quota
        return q, run(q.reserve(spec, "short", estimate_base=1))

    with ThreadPoolExecutor(max_workers=6) as pool:
        leases = [(q, r) for q, r in pool.map(reserve, range(6)) if r is not None]
    assert len(leases) == 2
    assert one.quota.remaining(spec, "short").remaining_base == 0
    (q, first), (other, second) = leases
    run(q.release(first))
    run(q.release(first))
    run(q.commit(first, actual_base=1))
    assert two.quota.remaining(spec, "short").inflight_base == 1
    run(other.commit(second, actual_base=1))
    run(other.commit(second, actual_base=1))
    assert one.store.usage_for("one", "short", second.month) == 1
    assert run(q.reserve(spec, "file", estimate_base=6)) is None


def test_release_uses_original_month(engines, monkeypatch):
    one, two = engines
    key = issue(one, limit=1)
    old = one.authorize_call(key["token"], "short")
    monkeypatch.setattr(quota, "current_billing_month", lambda now=None: "2099-02")
    new = two.authorize_call(key["token"], "short")
    old.release()
    assert one.tokens._inflight_for(key["id"], old.month) == 0
    assert two.tokens._inflight_for(key["id"], new.month) == 1
    new.release()


def test_dead_owner_expires_but_live_owner_renews_and_old_release_is_safe(engines, monkeypatch):
    one, two = engines
    clock = SimpleNamespace(time=lambda: 1000)
    monkeypatch.setattr(db, "time", clock)
    key = issue(one, limit=2)
    lost = one.authorize_call(key["token"], "stream")
    live = two.authorize_call(key["token"], "stream")
    clock.time = lambda: 1090
    two.store._renew_leases()
    clock.time = lambda: 1121
    assert two.tokens._active_streams(key["id"]) == 1
    new = two.authorize_call(key["token"], "stream")
    lost.release()
    lost.release_stream()
    assert two.tokens._active_streams(key["id"]) == 2
    assert two.tokens._inflight_for(key["id"]) == 2
    for permit in (live, new):
        permit.release()
        permit.release_stream()


def test_upgrade_preserves_legacy_counters_without_importing_occupancy(tmp_path, monkeypatch):
    monkeypatch.delenv("DATABASE_URL", raising=False)
    root = Path(__file__).resolve().parents[1]
    store = db.Store(tmp_path / "legacy.db")
    cfg = Config(str(root / "alembic.ini"))
    cfg.set_main_option("script_location", str(root / "migrations"))
    cfg.set_main_option("sqlalchemy.url", store.url)
    try:
        command.upgrade(cfg, "c1d2e3f4a5b6")
        store.record_login_failure("login:example")
        store.record_usage(provider="one", biz="short", billing_month="2025-01", unit="count", amount=2)
        with store._session() as s:
            s.add(Reservation(key="token:1:stream", amount=1, updated_at=1000))
        command.upgrade(cfg, "head")
        assert store.login_failure_state("login:example")[0] == 1
        assert store.usage_for("one", "short", "2025-01") == 2
        assert store.reservation_amount("token:1:stream") == 0
        with store._session() as s:
            assert s.scalar(select(ReservationLease.expires_at)) is None
            assert s.get(Reservation, "token:1:stream").amount == 1
        command.downgrade(cfg, "c1d2e3f4a5b6")
        assert store.login_failure_state("login:example")[0] == 1
    finally:
        store.dispose()


def test_usage_batch_and_last_used_write_are_bounded(engines):
    engine = engines[0]
    ids = [issue(engine)["id"] for _ in range(12)]
    sql = []

    def log(conn, cursor, statement, params, context, many):
        sql.append(statement)

    event.listen(engine.store._engine, "before_cursor_execute", log)
    try:
        engine.tokens.usage_view()
        assert len(sql) == 3
        sql.clear()
        engine.store.touch_tokens([(tid, 100) for tid in ids])
        assert len(sql) == 1
        engine.store.touch_tokens([(ids[0], 90)])
        assert engine.store.get_token(ids[0])["last_used_at"] == 100
    finally:
        event.remove(engine.store._engine, "before_cursor_execute", log)


def test_slow_last_used_writer_coalesces_before_enqueue():
    started, unblock = threading.Event(), threading.Event()
    batches = []

    def record(items):
        batches.append(items)
        started.set()
        unblock.wait(3)

    writer = LastUsedWriter(SimpleNamespace(touch_tokens=record))
    try:
        writer.touch(42)
        assert started.wait(2)
        for _ in range(1000):
            writer.touch(42)
        assert len(writer._pending) == 1
    finally:
        unblock.set()
        writer.close()
    assert [len(batch) for batch in batches] == [1, 1]


def test_report_uses_local_day_boundaries_on_long_and_short_days(engines):
    engine = engines[0]
    tid = issue(engine)["id"]
    bounds = [1000, 1000 + 23 * 3600, 1000 + 48 * 3600]
    with engine.store._session() as s:
        for ts in [bounds[0] - 1, bounds[0], bounds[1] - 1, bounds[1], bounds[2] - 1, bounds[2]]:
            s.add(TokenUsage(token_id=tid, amount=1, capability="short", billing_month="2025-01", created_at=ts))
    groups = engine.store.token_usage_groups(
        since=bounds[0], until=bounds[2], token_id=tid, day_starts=bounds[:2],
    )
    assert {r["day_index"]: r["calls"] for r in groups} == {0: 2, 1: 2}


def test_auth_only_materializes_the_matching_token(engines, monkeypatch):
    engine = engines[0]
    keys = [issue(engine)["token"] for _ in range(8)]
    seen = []
    original = engine.store._token_row

    def materialize(row):
        seen.append(row.id)
        return original(row)

    monkeypatch.setattr(engine.store, "_token_row", materialize)
    row = engine.tokens.match(keys[-1])
    assert row is not None and seen == [row["id"]]
    assert engine.tokens.match("invalid") is None
    assert seen == [row["id"]]
    engine.tokens.revoke(row["id"])
    assert engine.tokens.match(keys[-1]) is None


def test_direct_amount_operations_never_release_a_live_permit(engines):
    one, two = engines
    key = issue(one, limit=4)
    row = one.tokens.match(key["token"])
    permit = one.authorize_call(key["token"], "short")
    one.tokens._reserve(row, 1)
    two.tokens._reserve(row, 2)
    one.tokens.release_usage(key["id"], 1)
    assert two.tokens._inflight_for(key["id"]) == 3
    two.tokens.release_usage(key["id"], 2)
    assert one.tokens._inflight_for(key["id"]) == 1
    permit.release()


@pytest.mark.parametrize("operation", ["try_reserve", "release_and_record_usage", "release_reservation"])
def test_cancel_during_quota_transaction(engines, monkeypatch, operation):
    engine = engines[0]
    spec = engine.snapshot().find("one")
    original = getattr(engine.store, operation)
    main = threading.get_ident()
    blocked, finish = threading.Event(), threading.Event()

    def transaction(**kwargs):
        assert threading.get_ident() != main, "不能在事件循环中等待数据库"
        result = original(**kwargs)
        blocked.set()
        assert finish.wait(3)
        return result

    async def scenario():
        q = engine.quota
        held = None
        if operation != "try_reserve":
            held = await q.reserve(spec, "short", estimate_base=1)
        monkeypatch.setattr(engine.store, operation, transaction)
        if operation == "try_reserve":
            task = asyncio.create_task(q.reserve(spec, "short", estimate_base=1))
        elif operation == "release_and_record_usage":
            task = asyncio.create_task(q.commit(held, actual_base=1))
        else:
            task = asyncio.create_task(q.release(held))
        try:
            assert await asyncio.to_thread(blocked.wait, 2)
            for _ in range(2):
                task.cancel()
                await asyncio.sleep(0)
        finally:
            finish.set()
        with pytest.raises(asyncio.CancelledError):
            await task
        if held is not None:
            assert held.committed == (operation == "release_and_record_usage")
            assert held.released == (operation == "release_reservation")
            await q.commit(held, actual_base=1)
            await q.release(held)
        remaining = q.remaining(spec, "short")
        assert remaining.inflight_base == 0
        assert remaining.used_base == (1 if operation == "release_and_record_usage" else 0)

    run(scenario())
