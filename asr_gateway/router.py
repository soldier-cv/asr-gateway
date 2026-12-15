"""账号池路由器：能力协商 → 额度护栏 → 优先级/权重 → 失败自动切换（failover）。

路由顺序（严格按序执行，任何一步不满足即降级到下一候选）：

    1. 能力过滤：只保留声明了该能力的账号（厂商缺能力就跳过，绝不硬凑降级实现）
    2. 额度过滤：该账号该业务「当月剩余额度 > 0」（预占式，并发下也不会超发）
    3. 排序：priority 小的优先；同 priority 内按 weight 加权随机（天然分摊多账号用量）
    4. failover：超时 / 5xx / 429 / 额度类错误 → 自动切下一个候选并记录失败原因
    5. 池内全部不可用：有额度但全失败 → PROVIDER_UNAVAILABLE；全都没额度 → QUOTA_EXCEEDED

额度用尽策略：
    failover（默认）：跳过用尽账号，继续用下一个；
    strict：首选（priority 最靠前的）账号额度用尽即报 QUOTA_EXCEEDED，不自动切换到别的账号。
"""

from __future__ import annotations

import asyncio
import logging
import random
import time
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable, TypeVar

from .config import ConfigManager, PoolConfig, ProviderSpec
from .errors import (
    ErrorCode,
    GatewayError,
    ProviderError,
    ProviderUnavailable,
    QuotaExceeded,
    RemoteQuotaExhausted,
)
from .providers import ProviderRegistry
from .providers.base import ASRProvider, TranscriptResult
from .quota import QuotaManager, Remaining, quota_exceeded_message, quota_unit_label

logger = logging.getLogger(__name__)

T = TypeVar("T")
CandidateSet = tuple[list[tuple[ProviderSpec, Remaining]], list[tuple[ProviderSpec, Remaining]], list[ProviderSpec]]


@dataclass
class Attempt:
    """一次候选尝试的结果（用于错误详情与日志，便于排障）。"""

    provider: str
    provider_type: str
    succeeded: bool
    reason: str | None = None
    code: str | None = None
    elapsed_ms: int = 0

    def as_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "provider": self.provider,
            "type": self.provider_type,
            "succeeded": self.succeeded,
            "elapsed_ms": self.elapsed_ms,
        }
        if self.reason:
            out["reason"] = self.reason
        if self.code:
            out["error_code"] = self.code
        return out


@dataclass
class RouteOutcome:
    result: TranscriptResult
    provider: str
    attempts: list[Attempt] = field(default_factory=list)


class Router:
    def __init__(
        self,
        config: ConfigManager,
        quota: QuotaManager,
        registry: ProviderRegistry,
        *,
        rng: random.Random | None = None,
    ) -> None:
        self.config = config
        self.quota = quota
        self.registry = registry
        self._rng = rng or random.Random()

    # ------------------------------------------------------------------ #
    # 候选生成
    # ------------------------------------------------------------------ #
    def _order(self, candidates: list[tuple[ProviderSpec, Remaining]]) -> list[tuple[ProviderSpec, Remaining]]:
        """priority 升序；同 priority 内按 weight 加权随机。"""
        groups: dict[int, list[tuple[ProviderSpec, Remaining]]] = {}
        for item in candidates:
            groups.setdefault(item[0].priority, []).append(item)
        ordered: list[tuple[ProviderSpec, Remaining]] = []
        for priority in sorted(groups):
            pool = list(groups[priority])
            while pool:
                weight_total = sum(max(c[0].weight, 0.0001) for c in pool)
                pick = self._rng.random() * weight_total
                acc = 0.0
                chosen_idx = len(pool) - 1
                for idx, cand in enumerate(pool):
                    acc += max(cand[0].weight, 0.0001)
                    if pick <= acc:
                        chosen_idx = idx
                        break
                ordered.append(pool.pop(chosen_idx))
        return ordered

    def candidates(self, biz: str, *, pool: PoolConfig | None = None) -> CandidateSet:
        """返回（有额度且支持能力的候选，额度用尽的账号，能力不匹配的账号）。"""
        pool = pool if pool is not None else self.config.snapshot()
        capable = [p for p in pool.enabled_providers() if p.supports(biz)]
        all_specs = [p for p in pool.providers if p.supports(biz)]
        eligible: list[tuple[ProviderSpec, Remaining]] = []
        exhausted: list[tuple[ProviderSpec, Remaining]] = []
        # 一次读取本轮所需的快照，仅做筛选，最终准入仍由数据库事务决定。
        balances = self.quota.remaining_many(capable, biz) if capable else []
        for spec, rem in zip(capable, balances, strict=True):
            (eligible if rem.available else exhausted).append((spec, rem))
        incapable = [p for p in pool.providers if not p.supports(biz)]
        return self._order(eligible), exhausted, incapable or all_specs

    async def candidates_async(self, biz: str, *, pool: PoolConfig | None = None) -> CandidateSet:
        """只将同步快照查询移出事件循环；取消等待不会留下预占。"""
        return await asyncio.to_thread(self.candidates, biz, pool=pool)

    # ------------------------------------------------------------------ #
    # 执行 + failover
    # ------------------------------------------------------------------ #
    async def execute(
        self,
        biz: str,
        call: Callable[[ASRProvider], Awaitable[TranscriptResult]],
        *,
        estimate_base: float = 0.0,
    ) -> RouteOutcome:
        pool = self.config.snapshot()
        settings = pool.settings
        policy = settings.quota_policy(biz)
        eligible, exhausted, _ = await self.candidates_async(biz, pool=pool)

        if not eligible and not exhausted:
            raise ProviderUnavailable(
                f"账号池内没有支持 [{biz}] 能力的账号。请在控制台「提供商账号」页检查 capabilities 与 enabled，"
                "或补充新账号。",
                details={"biz": biz},
            )

        # strict 模式：首选账号（priority 最小者）额度用尽即报错，不自动切换
        if policy == "strict" and exhausted:
            primary_order = self._order([(s, r) for s, r in eligible] + exhausted)
            if primary_order and not primary_order[0][1].available:
                spec, rem = primary_order[0]
                quota = spec.quota_for(biz)
                unit = quota_unit_label(quota.unit if quota else None)
                used = quota.from_base(rem.used_base) if quota else 0
                limit = quota.from_base(rem.limit_base or 0) if quota else 0
                raise QuotaExceeded(
                    f"业务 [{biz}] 的首选账号 {spec.name} 免费额度已用尽"
                    f"（已用 {used}{unit} / 总额度 {limit}{unit}），"
                    f"当前配置为 strict 策略：不自动切换账号。"
                    f"额度将于 {rem.to_dict(quota)['reset_date']} 重置；如需自动切换请把 "
                    f"settings.on_quota_exhausted 改为 failover。",
                    details={
                        "biz": biz,
                        "policy": "strict",
                        "provider": spec.name,
                        "used": used,
                        "limit": limit,
                        "reset_date": rem.to_dict(quota)["reset_date"],
                    },
                )

        if not eligible:
            raise QuotaExceeded(
                quota_exceeded_message(exhausted, biz=biz),
                details={
                    "biz": biz,
                    "policy": policy,
                    "accounts": [
                        {
                            "provider": spec.name,
                            "type": spec.type,
                            "used": (spec.quota_for(biz).from_base(rem.used_base) if spec.quota_for(biz) else 0),
                            "limit": (spec.quota_for(biz).from_base(rem.limit_base or 0) if spec.quota_for(biz) else 0),
                            "unit": (spec.quota_for(biz).unit if spec.quota_for(biz) else None),
                            "reset_date": rem.to_dict(spec.quota_for(biz))["reset_date"],
                        }
                        for spec, rem in exhausted
                    ],
                },
            )

        attempts: list[Attempt] = []
        quota_exhausted = False
        skipped = [
            Attempt(spec.name, spec.type, False, reason="额度已用尽，跳过", code=str(ErrorCode.QUOTA_EXCEEDED))
            for spec, _ in exhausted
        ]

        for spec, _rem in eligible:
            provider = self.registry.get(spec, settings)
            reservation = await self.quota.reserve(spec, biz, estimate_base=estimate_base)
            if reservation is None:
                quota_exhausted = True
                attempts.append(
                    Attempt(spec.name, spec.type, False, "额度预占失败（并发下已被占满）", str(ErrorCode.QUOTA_EXCEEDED))
                )
                continue
            started = time.monotonic()
            try:
                result = await call(provider)
            except RemoteQuotaExhausted as exc:
                quota_exhausted = True
                await asyncio.to_thread(self._calibrate_exhausted, spec, biz)
                attempts.append(
                    Attempt(
                        spec.name, spec.type, False,
                        f"厂商回报额度用尽：{exc.message}", str(ErrorCode.QUOTA_EXCEEDED),
                        int((time.monotonic() - started) * 1000),
                    )
                )
                logger.warning("账号 %s 业务 %s 额度用尽，切下一家：%s", spec.name, biz, exc.message)
                continue
            except ProviderError as exc:
                attempts.append(
                    Attempt(
                        spec.name, spec.type, False, exc.message, str(exc.code),
                        int((time.monotonic() - started) * 1000),
                    )
                )
                logger.warning(
                    "账号 %s 业务 %s 调用失败（retryable=%s）：%s", spec.name, biz, exc.retryable, exc.message
                )
                if not exc.retryable:
                    exc.details.setdefault("attempts", [a.as_dict() for a in skipped + attempts])
                    raise exc
                continue
            except GatewayError:
                raise
            except Exception as exc:  # noqa: BLE001 - 未知异常也走 failover
                attempts.append(
                    Attempt(
                        spec.name, spec.type, False, f"{type(exc).__name__}: {exc}", str(ErrorCode.PROVIDER_ERROR),
                        int((time.monotonic() - started) * 1000),
                    )
                )
                logger.exception("账号 %s 业务 %s 出现未知异常", spec.name, biz)
                continue
            else:
                actual_base = self._actual_base(reservation.quota, result, estimate_base)
                await self.quota.commit(
                    reservation,
                    actual_base=actual_base,
                    duration_seconds=result.duration_seconds,
                    request_id=result.request_id,
                )
                attempts.append(
                    Attempt(spec.name, spec.type, True, elapsed_ms=int((time.monotonic() - started) * 1000))
                )
                for item in skipped:
                    attempts.append(item)  # 记录「因额度被跳过」的账号，便于审计
                return RouteOutcome(result=result, provider=spec.name, attempts=attempts)
            finally:
                # CancelledError 不属于 Exception。断开、超时取消和异常都归还未结算的预占。
                if not reservation.committed and not reservation.released:
                    await self.quota.release(reservation)

        # 有额度但全挂了
        detail_lines = [
            f"- {a.provider}（{a.provider_type}）：{a.reason}"
            + (f" [{a.code}]" if a.code else "")
            for a in skipped + attempts
        ]
        # 所有账号都是「厂商回报额度用尽」时，对外语义必须是 QUOTA_EXCEEDED，
        # 不能笼统报 PROVIDER_UNAVAILABLE（attempts 里却写着 QUOTA_EXCEEDED）。
        tried = attempts or skipped
        if quota_exhausted and tried and all(a.code == str(ErrorCode.QUOTA_EXCEEDED) for a in tried):
            raise QuotaExceeded(
                f"业务 [{biz}] 在账号池内所有账号的厂商额度均已用尽：\n" + "\n".join(detail_lines),
                details={"biz": biz, "attempts": [a.as_dict() for a in skipped + attempts]},
            )
        raise ProviderUnavailable(
            f"账号池内支持 [{biz}] 的账号全部调用失败：\n" + "\n".join(detail_lines),
            details={"biz": biz, "attempts": [a.as_dict() for a in skipped + attempts]},
        )

    @staticmethod
    def _actual_base(quota: Any, result: TranscriptResult, estimate_base: float) -> float:
        if quota is None:
            return 0.0
        if quota.unit == "count":
            return 1.0
        seconds = float(result.duration_seconds or 0.0) or float(estimate_base or 0.0)
        return max(0.0, seconds)

    def _calibrate_exhausted(self, spec: ProviderSpec, biz: str) -> None:
        """厂商明确回报额度用尽后，把本地计量校准到上限，避免后续请求继续打这个账号。"""
        quota = spec.quota_for(biz)
        if quota is None or quota.monthly_base is None:
            return
        try:
            self.quota.apply_calibration(
                provider=spec.name,
                biz=biz,
                amount_base=float(quota.monthly_base),
                unit=quota.base_unit,
                source=f"{spec.type}:provider_reported_exhausted",
            )
        except Exception:  # noqa: BLE001
            logger.debug("校准额度失败（忽略）", exc_info=True)


__all__ = ["Router", "RouteOutcome", "Attempt"]
