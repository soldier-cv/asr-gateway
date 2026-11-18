"""内置默认配置：当数据库与 providers.yaml 都为空时的开箱即用种子。

真实密钥不在此处——它们始终来自 env（不可变值），配置里只放 secrets 引用。
首次启动后这份默认会写入数据库，此后以数据库为准，页面可改。
"""

from __future__ import annotations

from typing import Any

DEFAULT_SETTINGS_RAW: dict[str, Any] = {
    "on_quota_exhausted": "failover",
    "on_quota_exhausted_by_biz": {"short": "failover"},
    "short_max_seconds": 60.0,
    "file_timeout_seconds": 300.0,
    "file_poll_interval_seconds": 2.0,
    "stream_idle_timeout_seconds": 20.0,
    "max_upload_mb": 100.0,
    "request_timeout_seconds": 60.0,
    "database_path": "data/asr_gateway.db",
    "audit_retention_days": 30,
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

DEFAULT_PROVIDERS_RAW: list[dict[str, Any]] = [
    {
        "name": "tencent-acc1",
        "type": "tencent",
        "enabled": True,
        "priority": 10,
        "weight": 1.0,
        "capabilities": ["short", "file", "stream"],
        "quota": {
            "short": {"unit": "count", "monthly": 5000},
            "stream": {"unit": "hour", "monthly": 5},
            "file": {"unit": "hour", "monthly": 5},
        },
        "secrets": "env",
        "options": {
            "region": "ap-guangzhou",
            "engine_short": "16k_zh",
            "engine_file": "16k_zh",
            "engine_stream": "16k_zh",
        },
    },
]
