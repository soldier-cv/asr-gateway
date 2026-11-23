"""Provider 工厂与实例注册表。

职责：
    1. 把 ``ProviderSpec``（配置）变成可用的适配器实例（type → 实现类）；
    2. 配置热重载时**复用**未变化的实例（避免每次改配置都重建 HTTP 连接池），
       关闭被删除/被修改的实例；
    3. 不做任何路由决策（那是 router.py 的事）。
"""

from __future__ import annotations

import logging
from typing import Callable

from ..config import ProviderSpec, Settings
from ..errors import ConfigError
from .base import ASRProvider
from .baidu import BaiduProvider
from .local import LocalProvider
from .tencent import TencentProvider

logger = logging.getLogger(__name__)

ProviderBuilder = Callable[[ProviderSpec, Settings], ASRProvider]

BUILDERS: dict[str, ProviderBuilder] = {
    "tencent": TencentProvider,
    "baidu": BaiduProvider,
    "local": LocalProvider,
}


class ProviderRegistry:
    """按 name 维护适配器实例，spec 变化则重建。"""

    def __init__(self) -> None:
        self._instances: dict[str, ASRProvider] = {}
        self._specs: dict[str, ProviderSpec] = {}

    def get(self, spec: ProviderSpec, settings: Settings) -> ASRProvider:
        builder = BUILDERS.get(spec.type)
        if builder is None:
            raise ConfigError(
                f"未知的 provider type {spec.type!r}（已注册：{sorted(BUILDERS)}）"
            )
        existing = self._instances.get(spec.name)
        if existing is not None and self._specs.get(spec.name) == spec and type(existing) is builder:
            return existing
        provider = builder(spec, settings)
        old = self._instances.get(spec.name)
        self._instances[spec.name] = provider
        self._specs[spec.name] = spec
        if old is not None:
            old.close_sync()  # 释放旧实例的 HTTP/SDK 连接，避免热重载累积泄漏
            logger.info("账号 %s 配置变更，适配器已重建并关闭旧实例", spec.name)
        return provider

    def sync(self, specs: list[ProviderSpec], settings: Settings) -> dict[str, ASRProvider]:
        """让实例集合与配置对齐；返回 name -> 实例。"""
        wanted = {s.name for s in specs}
        for name in list(self._instances):
            if name not in wanted:
                logger.info("账号 %s 已从配置移除，关闭适配器", name)
                removed = self._instances.pop(name, None)
                if removed is not None:
                    removed.close_sync()
                self._specs.pop(name, None)
        return {spec.name: self.get(spec, settings) for spec in specs}

    async def aclose(self) -> None:
        for provider in list(self._instances.values()):
            try:
                await provider.aclose()
            except Exception:  # noqa: BLE001 - 关闭失败不影响退出
                logger.debug("关闭适配器 %s 失败", provider.name, exc_info=True)
        self._instances.clear()
        self._specs.clear()
