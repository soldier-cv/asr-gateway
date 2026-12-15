"""候选批量读、任务取消归还、调用与点数分桶。临时 SQLite + 假适配器。"""

from __future__ import annotations

import asyncio
import threading
from datetime import date, datetime, time, timedelta

import pytest
from sqlalchemy import event

from asr_gateway.app import _calls_report, _usage_payload
from asr_gateway.orm import TokenUsage
from asr_gateway.quota import current_billing_month
from support import build_engine, run, tenant_provider


@pytest.fixture
def engine(tmp_path, monkeypatch):
    monkeypatch.delenv("DATABASE_URL", raising=False)
    instance = build_engine(tmp_path, providers=[
        tenant_provider(f"account-{i}", priority=i + 1) for i in range(12)
    ])
    try:
        yield instance
    finally:
        run(instance.aclose())


def test_selection_reads_once_per_table_not_per_account_and_off_loop(engine):
    caller = threading.get_ident()
    readers = []

    def observe(conn, cursor, statement, params, context, many):
        if statement.lstrip().upper().startswith("SELECT"):
            readers.append(threading.get_ident())

    engine.quota.apply_calibration(
        provider="account-1", biz="short", amount_base=5000, unit="count", source="test"
    )
    event.listen(engine.store._engine, "before_cursor_execute", observe)
    try:
        eligible, exhausted, _ = run(engine.router.candidates_async("short"))
    finally:
        event.remove(engine.store._engine, "before_cursor_execute", observe)
    assert 0 < len(readers) <= 4, "候选数增加不应新增逐账号 SQL"
    assert caller not in readers
    assert [p.name for p, _ in eligible] == [f"account-{i}" for i in range(12) if i != 1]
    assert [p.name for p, _ in exhausted] == ["account-1"]


@pytest.mark.parametrize("biz", ["short", "file"])
def test_cancel_during_provider_call_returns_slot_once(engine, biz):
    async def scenario():
        entered = asyncio.Event()

        async def wait_for_response(provider):
            entered.set()
            await asyncio.Event().wait()

        spec = engine.snapshot().find("account-0")
        sibling = await engine.quota.reserve(spec, biz, estimate_base=1)
        assert sibling is not None
        task = asyncio.create_task(engine.router.execute(biz, wait_for_response, estimate_base=1))
        try:
            await asyncio.wait_for(entered.wait(), timeout=5)
            assert engine.quota.remaining(spec, biz).inflight_base == 2
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
            rem = engine.quota.remaining(spec, biz)
            assert rem.inflight_base == 1  # 取消不能释放其他请求的预占
            assert rem.used_base == 0
        finally:
            if not task.done():
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
            await engine.quota.release(sibling)

    run(scenario())


def test_grouped_report_preserves_calls_day_boundaries_and_token_scope(engine, monkeypatch):
    def issue(name, business="shared"):
        return engine.tokens.issue(
            name=name, scopes=["short"], business=business, monthly_limit=100, max_concurrent_stream=1
        )["id"]

    first, other = issue("one"), issue("two")
    midnight = int(datetime.combine(date.today(), time.min).timestamp())
    month = current_billing_month()
    with engine.store._session() as session:
        for token, ts, points in [
            (first, midnight - 1, 2), (first, midnight, 0.25), (first, midnight, 0.5), (other, midnight, 5)
        ]:
            session.add(TokenUsage(
                token_id=token, created_at=ts, amount=points, capability="short", billing_month=month,
            ))

    def no_detail_scan(**kwargs):
        pytest.fail("报表不得加载所有调用明细")

    monkeypatch.setattr(engine.store, "token_usage_rows", no_detail_scan, raising=False)
    report = _calls_report(engine, days=365, dimension="token", token_id=first)
    assert len(report["series"]) == 365
    assert report["series"][-2] == {"date": (date.today() - timedelta(days=1)).isoformat(), "value": 2, "calls": 1}
    assert report["series"][-1] == {"date": date.today().isoformat(), "value": 0.75, "calls": 2}
    assert report["total"] == 2.75
    assert report["call_count"] == report["breakdown"][0]["calls"] == report["by_capability"][0]["calls"] == 3
    group = _calls_report(engine, days=1, dimension="business", token_id=None)
    assert group["total"] == 5.75
    assert group["breakdown"][0]["calls"] == 3
    # /usage 只展示自身令牌行，所属业务汇总仍含组内其他令牌的用量。
    unrelated = issue("three", "separate")
    engine.store.add_token_usage(unrelated, "short", month, 42)
    own = _usage_payload(engine, token_id=first)
    assert [t["id"] for t in own["tokens"]] == [first]
    assert own["tokens"][0]["used"] == 2.75
    assert [b["business"] for b in own["businesses"]] == ["shared"]
    assert own["businesses"][0]["token_count"] == 2
    assert own["businesses"][0]["used"] == 7.75
    assert own["businesses"][0]["remaining"] == 192.25
    full = engine.tokens.usage_view()["tokens"]
    page, total = engine.tokens.usage_page(limit=1, offset=1)
    assert page == full[1:2] and total == len(full)
    assert engine.tokens.usage_page(limit=1, offset=10**30) == ([], total)
