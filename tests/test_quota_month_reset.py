"""额度按自然月重置：上个月的用量不得占用下个月的免费额度。

重置不是一条「到点清库」的定时任务。流水按 billing_month 落库，
准入和 /usage 只加总「当前自然月」。跨月（含 12 月 → 次年 1 月）后，
旧月份的记录还在，但不再参与剩余额度计算。
"""

from __future__ import annotations

from datetime import datetime

import pytest

from asr_gateway.errors import QuotaExceeded
from asr_gateway.quota import current_billing_month, next_reset_date
from support import FAKES, build_engine, make_wav, run, tenant_provider

ONE_SHORT = {"short": {"monthly": 1, "unit": "count"}}


def test_calendar_rolls_to_next_month_and_across_the_year():
    assert current_billing_month(datetime(2026, 12, 31, 23, 59, 59)) == "2026-12"
    assert next_reset_date(datetime(2026, 12, 31, 23, 59, 59)) == "2027-01-01"
    assert current_billing_month(datetime(2027, 1, 1, 0, 0, 0)) == "2027-01"
    assert next_reset_date(datetime(2027, 1, 1, 0, 0, 0)) == "2027-02-01"
    assert next_reset_date(datetime(2026, 11, 16, 12, 0, 0)) == "2026-12-01"


def test_exhausted_account_is_usable_again_next_month(tmp_path, monkeypatch):
    """当月额度用尽后，把时钟拨到下个月：同一账号恢复可用，旧月流水仍保留。"""
    import asr_gateway.quota as quota_mod

    engine = build_engine(
        tmp_path,
        providers=[tenant_provider("tencent-acc1", capabilities=("short",), quota=ONE_SHORT)],
    )
    wav = make_wav(0.4)
    this_month = current_billing_month()

    run(engine.service.transcribe_short(data=wav, filename="now.wav"))
    assert engine.store.usage_for("tencent-acc1", "short", this_month) == 1
    assert FAKES["tencent-acc1"].calls == 1

    async def blocked():
        with pytest.raises(QuotaExceeded):
            await engine.service.transcribe_short(data=wav, filename="again.wav")

    run(blocked())
    assert FAKES["tencent-acc1"].calls == 1, "当月用尽后不得再调用该账号"

    monkeypatch.setattr(quota_mod, "current_billing_month", lambda now=None: "2099-01")
    result = run(engine.service.transcribe_short(data=wav, filename="next-month.wav"))
    assert result["provider"] == "tencent-acc1"
    assert FAKES["tencent-acc1"].calls == 2
    assert engine.store.usage_for("tencent-acc1", "short", this_month) == 1
    assert engine.store.usage_for("tencent-acc1", "short", "2099-01") == 1

    report = engine.service.usage_report()
    assert report["billing_month"] == "2099-01"
    short = report["providers"][0]["quotas"]["short"]
    assert short["used"] == 1
    assert short["limit"] == 1
    assert short["remaining"] == 0
    assert short["reset_date"] == next_reset_date()
