"""全新安装必须是空账号池：不预置样例账号，也不在 env 里放云厂商密钥。"""

from __future__ import annotations

import asyncio
from pathlib import Path

from asr_gateway.config import parse_config
from asr_gateway.defaults import DEFAULT_PROVIDERS_RAW
from support import build_engine


def test_shipped_seed_has_empty_provider_pool() -> None:
    """镜像自带的 providers.yaml 不得带任何样例账号 / env 密钥引用。"""
    shipped = Path(__file__).resolve().parents[1] / "providers.yaml"
    pool = parse_config(shipped.read_text(encoding="utf-8"), source_path=shipped, env={})
    assert pool.providers == ()


def test_builtin_default_provider_pool_is_empty() -> None:
    """库与文件皆空时的内置默认同样必须为空账号池。"""
    assert DEFAULT_PROVIDERS_RAW == []


def test_fresh_engine_starts_with_no_cloud_env(tmp_path: Path) -> None:
    """没有任何云厂商密钥的环境变量也能正常启动，账号池为空。"""
    engine = build_engine(tmp_path, providers=[], env={})
    try:
        assert engine.snapshot().providers == ()
        assert engine.store.config_source() == "file"
    finally:
        asyncio.run(engine.aclose())
