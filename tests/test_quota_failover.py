"""对抗性场景 1：额度用尽 → 自动 failover；池内全空 → QUOTA_EXCEEDED。

核心不变量（对应任务书「绝不调用已用尽账号、绝不静默付费」）：
1. 某账号额度用尽后，网关**一次都不再调用**它（用假适配器的调用计数断言）；
2. 自动切到池内下一个有额度的账号，调用方无感（响应里能看到 provider 变了）；
3. 池里全部用尽 → 抛 QUOTA_EXCEEDED，中文提示必须含「已用/总额度/重置日期/建议」；
4. 额度按「账号 × 业务」计量，短音频按次（count）计，实时/长音频按时长（second）计。
"""

from __future__ import annotations

from datetime import date

import pytest

from asr_gateway.errors import ErrorCode, QuotaExceeded, RemoteQuotaExhausted
from asr_gateway.quota import current_billing_month, next_reset_date
from support import FAKES, behavior, build_engine, make_wav, run, tenant_provider

SHORT_ONLY = ("short",)
ONE_SHORT = {"short": {"monthly": 1, "unit": "count"}}


def test_exhausted_account_is_skipped_then_pool_empty_is_quota_exceeded(tmp_path):
    engine = build_engine(
        tmp_path,
        providers=[
            tenant_provider("tencent-acc1", priority=10, capabilities=SHORT_ONLY, quota=ONE_SHORT),
            tenant_provider(
                "tencent-acc2", priority=20, capabilities=SHORT_ONLY, quota=ONE_SHORT, secrets="env:TENCENT_2"
            ),
        ],
    )
    wav = make_wav(2.0)

    async def scenario():
        first = await engine.service.transcribe_short(data=wav, filename="one.wav")
        second = await engine.service.transcribe_short(data=wav, filename="two.wav")
        with pytest.raises(QuotaExceeded) as excinfo:
            await engine.service.transcribe_short(data=wav, filename="three.wav")
        return first, second, excinfo.value

    first, second, error = run(scenario())

    # 1) 第一次用首选账号 acc1
    assert first["provider"] == "tencent-acc1"
    assert first["text"] == "transcript-from-tencent-acc1"
    assert FAKES["tencent-acc1"].calls == 1

    # 2) acc1 额度用尽 → 自动切到 acc2（调用方拿到的仍是 200 语义的正常结果）
    assert second["provider"] == "tencent-acc2"
    assert second["text"] == "transcript-from-tencent-acc2"
    assert FAKES["tencent-acc1"].calls == 1, "额度用尽后绝不能再调用 acc1"
    assert FAKES["tencent-acc2"].calls == 1
    skipped = [a for a in second["attempts"] if a.get("reason") == "额度已用尽，跳过"]
    assert [a["provider"] for a in skipped] == ["tencent-acc1"]
    assert skipped[0]["error_code"] == str(ErrorCode.QUOTA_EXCEEDED)

    # 3) 池内全空 → QUOTA_EXCEEDED，且两个账号都没有被再次调用（不静默付费）
    assert error.code == ErrorCode.QUOTA_EXCEEDED
    assert error.status_code == 429
    assert FAKES["tencent-acc1"].calls == 1
    assert FAKES["tencent-acc2"].calls == 1
    for keyword in ("已用", "总额度", "重置日期", next_reset_date(), "建议"):
        assert keyword in error.message, f"额度用尽提示缺少关键信息：{keyword}"
    accounts = {a["provider"]: a for a in error.details["accounts"]}
    assert set(accounts) == {"tencent-acc1", "tencent-acc2"}
    assert accounts["tencent-acc1"]["used"] == 1
    assert accounts["tencent-acc1"]["limit"] == 1
    assert accounts["tencent-acc1"]["unit"] == "count"
    assert accounts["tencent-acc1"]["reset_date"] == next_reset_date()
    # 对外错误体形状固定
    assert error.to_dict()["error"]["code"] == "QUOTA_EXCEEDED"


def test_provider_reported_exhaustion_calibrates_and_stops_calling(tmp_path):
    """厂商明确回报额度用尽 → 校准本地计量到上限，后续请求不再打到这个账号。"""
    engine = build_engine(
        tmp_path,
        providers=[
            tenant_provider(
                "tencent-acc1",
                priority=10,
                capabilities=SHORT_ONLY,
                quota={"short": {"monthly": 3, "unit": "count"}},
            ),
            tenant_provider(
                "tencent-acc2",
                priority=20,
                capabilities=SHORT_ONLY,
                quota={"short": {"monthly": 3, "unit": "count"}},
                secrets="env:TENCENT_2",
            ),
        ],
    )
    from support import behavior

    behavior("tencent-acc1", failures=[RemoteQuotaExhausted("腾讯云报 4004 资源包耗尽")])
    wav = make_wav(1.0)

    async def scenario():
        first = await engine.service.transcribe_short(data=wav, filename="a.wav")
        second = await engine.service.transcribe_short(data=wav, filename="b.wav")
        return first, second

    first, second = run(scenario())

    assert first["provider"] == "tencent-acc2"
    assert FAKES["tencent-acc1"].calls == 1
    failed = first["attempts"][0]
    assert failed["provider"] == "tencent-acc1"
    assert failed["succeeded"] is False
    assert "额度用尽" in failed["reason"]

    # 校准后本地计量 = 额度上限 → 第二次直接跳过 acc1（不再浪费一次厂商调用）
    assert second["provider"] == "tencent-acc2"
    assert FAKES["tencent-acc1"].calls == 1

    month = current_billing_month()
    calibration = engine.store.get_calibration("tencent-acc1", "short", month)
    assert calibration is not None
    assert calibration["amount"] == 3
    assert calibration["source"].endswith("provider_reported_exhausted")

    # /usage 报表里 acc1 已用 = 额度（剩余 0），acc2 已用 2
    report = engine.service.usage_report()
    providers = {p["name"]: p for p in report["providers"]}
    assert providers["tencent-acc1"]["quotas"]["short"]["used"] == 3
    assert providers["tencent-acc1"]["quotas"]["short"]["remaining"] == 0
    assert providers["tencent-acc2"]["quotas"]["short"]["used"] == 2
    assert report["billing_month"] == month
    assert report["reset_date"] == next_reset_date()


def test_strict_policy_raises_instead_of_failing_over(tmp_path):
    """配置可按业务覆盖成 strict：首选账号用尽即报错，不自动切换（默认仍是 failover）。"""
    engine = build_engine(
        tmp_path,
        providers=[
            tenant_provider("tencent-acc1", priority=10, capabilities=SHORT_ONLY, quota=ONE_SHORT),
            tenant_provider(
                "tencent-acc2", priority=20, capabilities=SHORT_ONLY, quota=ONE_SHORT, secrets="env:TENCENT_2"
            ),
        ],
        settings={"on_quota_exhausted": "strict"},
    )
    wav = make_wav(1.0)

    async def scenario():
        await engine.service.transcribe_short(data=wav, filename="one.wav")
        with pytest.raises(QuotaExceeded) as excinfo:
            await engine.service.transcribe_short(data=wav, filename="two.wav")
        return excinfo.value

    error = run(scenario())
    assert error.code == ErrorCode.QUOTA_EXCEEDED
    assert error.details["policy"] == "strict"
    assert "strict" in error.message
    assert FAKES["tencent-acc2"].calls == 0, "strict 策略下绝不允许偷偷切到别的账号"


def test_reconcile_raises_high_water_and_never_gives_quota_back(tmp_path):
    """GetUsageByDate 的 mock：远端更高则抬高准入；随后较小的远端值不得把额度还回来。"""
    engine = build_engine(
        tmp_path,
        providers=[
            tenant_provider(
                "tencent-acc1",
                capabilities=("stream", "file"),
                quota={
                    "stream": {"monthly": 1, "unit": "hour"},
                    "file": {"monthly": 1, "unit": "hour"},
                },
            )
        ],
        settings={"reconcile": {"enabled": True}},
    )
    month = current_billing_month()
    # 对账写入 day 所在账期；用例必须与 month 同月，否则跨月后断言会失效。
    day = date.today().replace(day=16).isoformat()
    engine.store.record_usage(
        provider="tencent-acc1", biz="stream", billing_month=month, unit="second", amount=10
    )
    behavior("tencent-acc1", remote_usage={"stream": 100.0, "file": None})

    first = run(engine.reconciler.run_once(day=day))
    stream_row = next(row for row in first["results"] if row["biz"] == "stream")
    assert stream_row["remote_biz"] == "asr_rt"
    assert stream_row["local_would_be_lower"] is True
    assert engine.quota.usage_base("tencent-acc1", "stream", month) == 100.0
    file_row = next(row for row in first["results"] if row["biz"] == "file")
    assert file_row.get("skipped")

    behavior("tencent-acc1", remote_usage={"stream": 40.0})
    second = run(engine.reconciler.run_once(day=day))
    stream_again = next(row for row in second["results"] if row["biz"] == "stream")
    assert stream_again["local_would_be_lower"] is False
    assert engine.quota.usage_base("tencent-acc1", "stream", month) == 100.0
    stored = engine.store.get_calibration("tencent-acc1", "stream", month)
    assert stored["amount"] == 100.0
