"""每日远端对账（GetUsageByDate）—— 本地计量为主，远端对账为辅。

对账只做一件事：把「远端统计到的本月用量」写进 calibration 表，
额度判断时取 max(本地, 远端)。因此它只能**补齐漏记**（进程崩溃、旧版本无记账、
调用方绕过网关直连厂商等），绝不能让额度「凭空恢复」。

为什么不做实时对账（README 有完整论证）：
    厂商用量数据有分钟级到小时级延迟，用它做实时准入 = 一定超额；
    对账的价值是「周期性纠偏」，不是「实时拦停」。
"""

from __future__ import annotations

import asyncio
import logging
from datetime import date, datetime
from typing import Any

from .config import ConfigManager
from .errors import GatewayError
from .providers import ProviderRegistry
from .quota import QuotaManager

logger = logging.getLogger(__name__)


class Reconciler:
    def __init__(self, config: ConfigManager, quota: QuotaManager, registry: ProviderRegistry) -> None:
        self.config = config
        self.quota = quota
        self.registry = registry
        self._task: asyncio.Task[None] | None = None
        self._stop = asyncio.Event()
        self.last_run: dict[str, Any] | None = None

    async def run_once(self, *, day: str | None = None) -> dict[str, Any]:
        """对全部腾讯账号跑一次对账。返回报告（也写进 /health 便于观测）。"""
        pool = self.config.snapshot()
        settings = pool.settings
        day = day or date.today().isoformat()
        # 校准值写入的是「本月」高水位，远端查询必须覆盖本月 1 日至今，
        # 否则前几天漏记的用量永远补不回来（只查当天会让校准几乎总是被本地挡掉）。
        start_date = date.fromisoformat(day).replace(day=1).isoformat()
        results: list[dict[str, Any]] = []
        for spec in pool.enabled_providers():
            for biz, remote_biz in settings.reconcile.biz_map.items():
                if not spec.supports(biz):
                    continue
                provider = self.registry.get(spec, pool.settings)
                try:
                    amount_base = await provider.fetch_remote_usage(
                        biz, remote_biz=remote_biz, start_date=start_date, end_date=day
                    )
                except GatewayError as exc:
                    results.append(
                        {"provider": spec.name, "biz": biz, "error": exc.message, "code": str(exc.code)}
                    )
                    logger.warning("对账失败 %s/%s：%s", spec.name, biz, exc.message)
                    continue
                except Exception as exc:  # noqa: BLE001 - 对账失败绝不影响主流程
                    results.append({"provider": spec.name, "biz": biz, "error": str(exc)})
                    logger.warning("对账异常 %s/%s：%s", spec.name, biz, exc)
                    continue
                if amount_base is None:
                    results.append({"provider": spec.name, "biz": biz, "skipped": "远端无数据/该类型不支持对账"})
                    continue
                quota_spec = spec.quota_for(biz)
                unit = quota_spec.base_unit if quota_spec else "count"
                changed = self.quota.apply_calibration(
                    provider=spec.name,
                    biz=biz,
                    amount_base=float(amount_base),
                    unit=unit,
                    source=f"{spec.type}:GetUsageByDate",
                )
                results.append(
                    {
                        "provider": spec.name,
                        "biz": biz,
                        "remote_biz": remote_biz,
                        "remote_amount_base": float(amount_base),
                        "local_would_be_lower": changed,
                    }
                )
        self.last_run = {"day": day, "at": datetime.now().isoformat(timespec="seconds"), "results": results}
        return self.last_run

    async def loop(self) -> None:
        """每日一次的后台对账。仅在 settings.reconcile.enabled 时启动。"""
        settings = self.config.snapshot().settings
        interval = max(300.0, settings.reconcile.interval_hours * 3600.0)
        while not self._stop.is_set():
            try:
                await self.run_once()
            except Exception:  # noqa: BLE001 - 后台任务绝不因异常退出
                logger.exception("对账任务异常")
            try:
                await asyncio.wait_for(self._stop.wait(), timeout=interval)
            except asyncio.TimeoutError:
                continue

    def start(self) -> None:
        if self._task is None or self._task.done():
            self._stop.clear()
            self._task = asyncio.create_task(self.loop(), name="asr-usage-reconcile")

    async def stop(self) -> None:
        self._stop.set()
        if self._task is not None:
            self._task.cancel()
            try:
                await self._task
            except (asyncio.CancelledError, Exception):  # noqa: BLE001
                pass
            self._task = None
