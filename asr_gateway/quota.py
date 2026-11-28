"""免费额度追踪（核心）：本地计量为主 + 远端对账为辅。

第一性原理（详见 README）：
    * 额度是**硬约束**，判断必须在「花掉之前」做出，所以计量必须由网关自己掌控；
    * 厂商账单数据天然滞后（分钟级到小时级），拿它做实时准入判断 = 一定会超额；
    * 因此：本地逐笔记账 + 调用前预占（reserve）→ 准入；远端 GetUsageByDate 每天对账一次，
      取 max(本地, 远端) 校准，纠正「本地漏记」（进程崩溃/重启）而不允许「凭远端延迟恢复额度」。

计量基准单位：
    count  → 次（一句话识别）
    second → 秒（实时/录音文件识别，展示时折算成小时）
"""

from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from typing import Any

from .config import ConfigManager, ProviderSpec, QuotaSpec
from .db import Store

logger = logging.getLogger(__name__)


def current_billing_month(now: datetime | None = None) -> str:
    """自然月标识 YYYY-MM（按本机本地时区，腾讯免费额度也是按自然月 1 日重置）。"""
    now = now or datetime.now()
    return f"{now.year:04d}-{now.month:02d}"


def next_reset_date(now: datetime | None = None) -> str:
    """下一次额度重置日期 YYYY-MM-01。"""
    now = now or datetime.now()
    year, month = (now.year + 1, 1) if now.month == 12 else (now.year, now.month + 1)
    return date(year, month, 1).isoformat()


@dataclass
class Remaining:
    provider: str
    biz: str
    unit: str
    unlimited: bool
    limit_base: float | None
    used_base: float
    inflight_base: float

    @property
    def remaining_base(self) -> float | None:
        if self.unlimited or self.limit_base is None:
            return None
        return max(0.0, self.limit_base - self.used_base - self.inflight_base)

    @property
    def available(self) -> bool:
        """该账号该业务当前是否还有额度可用于新调用。"""
        rem = self.remaining_base
        return rem is None or rem > 0.0

    def to_dict(self, spec: QuotaSpec | None = None) -> dict[str, Any]:
        spec = spec
        conv = spec.from_base if spec else (lambda x: x)
        unlimited = self.unlimited or self.limit_base is None
        return {
            "unit": self.unit,
            "unlimited": unlimited,
            "limit": None if unlimited else conv(self.limit_base or 0.0),
            "used": conv(self.used_base),
            "inflight": conv(self.inflight_base),
            "remaining": None if unlimited else conv(self.remaining_base or 0.0),
            "reset_date": next_reset_date(),
        }


@dataclass
class Reservation:
    """一次调用的额度预占（先占后用，杜绝并发下的超额放行）。"""

    provider: str
    biz: str
    quota: QuotaSpec
    month: str
    reserved_base: float
    committed: bool = False
    released: bool = False


class QuotaManager:
    def __init__(self, store: Store, config: ConfigManager) -> None:
        self.store = store
        self.config = config
        self._inflight: dict[tuple[str, str], float] = {}
        self._lock = asyncio.Lock()

    # -- 计量 ---------------------------------------------------------------
    def usage_base(self, provider: str, biz: str, month: str | None = None) -> float:
        """本地已用量（基准单位）；若存在远端对账值，取两者较大者（只增不减）。"""
        month = month or current_billing_month()
        local = self.store.usage_for(provider, biz, month)
        cal = self.store.get_calibration(provider, biz, month)
        if cal:
            return max(local, float(cal["amount"]))
        return local

    def _inflight_for(self, provider: str, biz: str) -> float:
        return self._inflight.get((provider, biz), 0.0)

    def remaining(self, spec: ProviderSpec, biz: str, *, month: str | None = None) -> Remaining:
        quota = spec.quota_for(biz)
        if quota is None:  # 没配置额度的业务不允许调用（配置校验阶段已拦截，这里是兜底）
            return Remaining(
                provider=spec.name, biz=biz, unit="count", unlimited=False,
                limit_base=0.0, used_base=0.0, inflight_base=0.0,
            )
        month = month or current_billing_month()
        return Remaining(
            provider=spec.name,
            biz=biz,
            unit=quota.unit,
            unlimited=quota.unlimited or quota.monthly_base is None,
            limit_base=quota.monthly_base,
            used_base=self.usage_base(spec.name, biz, month),
            inflight_base=self._inflight_for(spec.name, biz),
        )

    # -- 预占 / 记账 --------------------------------------------------------
    async def reserve(self, spec: ProviderSpec, biz: str, *, estimate_base: float) -> Reservation | None:
        """预占额度。返回 None 表示额度不足（调用方必须换下一个账号或报 QUOTA_EXCEEDED）。"""
        quota = spec.quota_for(biz)
        if quota is None:
            return None
        month = current_billing_month()
        need = self._need_base(quota, estimate_base)
        async with self._lock:
            rem = self.remaining(spec, biz, month=month)
            if not rem.unlimited:
                available = rem.remaining_base or 0.0
                # 剩余不足一个最小计量单位（1 次 / 1 秒）时一律拒绝，绝不按零头预占。
                # need 大于剩余时按剩余占满（保守估算），真实时长在 commit 时按实际入账。
                if available < 1.0:
                    return None
                need = min(need, available)
            self._inflight[(spec.name, biz)] = self._inflight.get((spec.name, biz), 0.0) + need
        return Reservation(provider=spec.name, biz=biz, quota=quota, month=month, reserved_base=need)

    @staticmethod
    def _need_base(quota: QuotaSpec, estimate_base: float) -> float:
        if quota.unit == "count":
            return 1.0  # 按次计量：一次调用就是 1 次
        # 按时间计量：至少预占 1 秒，避免 0 秒估算导致并发穿透
        return max(1.0, float(estimate_base or 0.0))

    async def commit(self, reservation: Reservation, *, actual_base: float, duration_seconds: float | None = None,
                     request_id: str | None = None) -> None:
        amount = float(actual_base)
        if reservation.quota.unit == "count":
            amount = max(1.0, amount)  # 按次：成功调用至少记 1 次
        # 先落库再清预占：DB 写失败时预占仍可释放，不会永久漏记已发生的厂商用量。
        try:
            self.store.record_usage(
                provider=reservation.provider,
                biz=reservation.biz,
                billing_month=reservation.month,
                unit=reservation.quota.base_unit,
                amount=amount,
                duration_seconds=duration_seconds,
                request_id=request_id,
            )
        except Exception:
            await self.release(reservation)
            raise
        async with self._lock:
            key = (reservation.provider, reservation.biz)
            remaining = max(0.0, self._inflight.get(key, 0.0) - reservation.reserved_base)
            if remaining <= 0.0:
                self._inflight.pop(key, None)
            else:
                self._inflight[key] = remaining
            reservation.committed = True

    async def release(self, reservation: Reservation) -> None:
        async with self._lock:
            if reservation.committed or reservation.released:
                return
            reservation.released = True
            key = (reservation.provider, reservation.biz)
            remaining = max(0.0, self._inflight.get(key, 0.0) - reservation.reserved_base)
            if remaining <= 0.0:
                self._inflight.pop(key, None)
            else:
                self._inflight[key] = remaining

    # -- 对外报表 -----------------------------------------------------------
    def report(self, *, now: datetime | None = None) -> dict[str, Any]:
        pool = self.config.snapshot()
        month = current_billing_month(now)
        local_totals = self.store.usage_totals(month)
        providers: list[dict[str, Any]] = []
        for spec in pool.providers:
            quotas: dict[str, Any] = {}
            for biz in sorted(spec.capabilities):
                quota = spec.quota_for(biz)
                if quota is None:
                    continue
                used = max(
                    local_totals.get((spec.name, biz), 0.0),
                    (self.store.get_calibration(spec.name, biz, month) or {}).get("amount", 0.0),
                )
                lim = quota.monthly_base
                unlimited = quota.unlimited or lim is None
                quotas[biz] = {
                    "unit": quota.unit,
                    "unlimited": unlimited,
                    "limit": None if unlimited else quota.from_base(lim or 0.0),
                    "used": quota.from_base(used),
                    "remaining": None if unlimited else quota.from_base(max(0.0, (lim or 0.0) - used)),
                    "inflight": quota.from_base(self._inflight_for(spec.name, biz)),
                    "reset_date": next_reset_date(now),
                }
            providers.append(
                {
                    "name": spec.name,
                    "type": spec.type,
                    "enabled": spec.enabled,
                    "priority": spec.priority,
                    "weight": spec.weight,
                    "capabilities": sorted(spec.capabilities),
                    "quotas": quotas,
                }
            )
        return {
            "billing_month": month,
            "reset_date": next_reset_date(now),
            "generated_at": int(time.time()),
            "usage_policy": pool.settings.on_quota_exhausted,
            "usage_policy_by_biz": dict(pool.settings.on_quota_exhausted_by_biz),
            "providers": providers,
        }

    # -- 对账 ---------------------------------------------------------------
    def apply_calibration(
        self, *, provider: str, biz: str, amount_base: float, unit: str, source: str, month: str | None = None
    ) -> bool:
        """写入远端对账值。只升不降：不得低于本地流水，也不得低于已有对账高水位。

        厂商账单会回摆（延迟、修订）。若用较小的新值覆盖较大的旧值，已经拒绝过的额度会重新放行。
        """
        month = month or current_billing_month()
        local = self.store.usage_for(provider, biz, month)
        if amount_base <= local:
            logger.debug(
                "对账值不高于本地流水，跳过校准：%s/%s local=%s remote=%s",
                provider, biz, local, amount_base,
            )
            return False
        # 高水位抬高交给存储层原子完成（UPDATE ... WHERE amount < new），
        # 避免「先读后写」在并发/多进程下把已经拒绝过的额度还回去。
        return self.store.set_calibration_if_higher(
            provider=provider, biz=biz, billing_month=month, unit=unit, amount=amount_base, source=source
        )


def quota_unit_label(unit: str | None) -> str:
    """把配额单位枚举转成中文展示单位。"""
    if unit == "count":
        return "次"
    if unit == "second":
        return "秒"
    return "小时"


def quota_exceeded_message(pool_specs: list[tuple[ProviderSpec, Remaining]], *, biz: str) -> str:
    """池内全部账号额度用尽时的中文提示（必须说清：已用/总额度/重置日期/建议）。"""
    lines = [f"ASR 免费额度已用尽：业务 [{biz}] 在账号池内没有任何可用额度。"]
    for spec, rem in pool_specs:
        quota = spec.quota_for(biz)
        display_unit = quota_unit_label(quota.unit if quota else None)
        limit = rem.limit_base
        if quota is not None and limit is not None:
            used_disp = quota.from_base(rem.used_base)
            limit_disp = quota.from_base(limit)
            lines.append(
                f"- 账号 {spec.name}（{spec.type}）：已用 {used_disp}{display_unit} / 总额度 "
                f"{limit_disp}{display_unit}，剩余 0{display_unit}"
            )
        else:
            lines.append(f"- 账号 {spec.name}（{spec.type}）：额度不可用")
    lines.append(f"下一次自动重置日期：{next_reset_date()}（每月 1 日重置，按自然月计）。")
    lines.append(
        "建议：前往云厂商控制台购买 ASR 资源包（或开通后付费）后重试；"
        "也可在 providers.yaml 中增补账号，或临时开启 local 自建 ASR 作为兜底。"
    )
    return "\n".join(lines)
