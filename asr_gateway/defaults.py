"""内置默认配置：当数据库与 providers.yaml 都为空时的开箱即用种子。

账号池默认留空：厂商账号与密钥都由用户在控制台「提供商账号」页填写并落库，
不在 env 里预置任何云厂商密钥。首次启动后这份默认会写入数据库，
此后以数据库为准，页面可改。
"""

from __future__ import annotations

from typing import Any

# 计量库默认位置（不是可变配置）：env DATABASE_URL 或显式 db_path 可覆盖。
DEFAULT_DATABASE_PATH = "data/asr_gateway.db"

DEFAULT_SETTINGS_RAW: dict[str, Any] = {
    "on_quota_exhausted": "failover",
    "on_quota_exhausted_by_biz": {"short": "failover"},
    "short_max_seconds": 60.0,
    "file_timeout_seconds": 300.0,
    "file_poll_interval_seconds": 2.0,
    "stream_idle_timeout_seconds": 20.0,
    "max_upload_mb": 100.0,
    "request_timeout_seconds": 60.0,
    "audit_retention_days": 30,
    "usage_retention_days": 90,
    "reconcile": {
        "enabled": True,
        "interval_hours": 24.0,
        "biz_map": {"stream": "asr_rt", "file": "asr_rec"},
    },
    # 令牌统一点数额度的计价规则（按能力全局）
    "token_billing": {
        "short_per_call": 1.0,
        "stream_per_minute": 1.0,
        "file_per_minute": 1.0,
    },
}

# 空账号池：全新安装不预置任何样例账号，也不依赖 env 里的云厂商密钥。
# 用户到控制台「提供商账号」页新增账号时，密钥由页面直接填写并落库。
DEFAULT_PROVIDERS_RAW: list[dict[str, Any]] = []
