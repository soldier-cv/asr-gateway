"""配置层：providers.yaml 解析、密钥解析、热重载。

配置模型（账号池）：

    settings:  网关全局行为（额度用尽策略、超时、数据库位置、对账开关……）
    providers: 账号池成员列表，每条 = 一个「厂商账号实例」
               字段：name / type / enabled / priority / weight /
                     capabilities / quota(按业务) / secrets(引用) / options

关键设计：**同一个 type 可以出现多次**（tencent-acc1、tencent-acc2 是两份额度），
额度按「账号 × 业务」计量，因此账号池是能力过滤与额度过滤后的有序候选列表。
"""

from __future__ import annotations

import logging
import os
import re
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Mapping

from .errors import ConfigError

logger = logging.getLogger(__name__)

CAPABILITIES = ("short", "file", "stream")
PROVIDER_TYPES = ("tencent", "local")
QUOTA_UNITS = ("count", "hour", "second")
NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$")

# 各厂商类型必需的密钥字段（缺一即 fail-fast，绝不用「空密钥」继续跑）
REQUIRED_SECRETS: dict[str, tuple[str, ...]] = {
    "tencent": ("SECRET_ID", "SECRET_KEY"),
    "local": (),
}


# --------------------------------------------------------------------------- #
# .env 加载（不引入 python-dotenv，20 行足够）
# --------------------------------------------------------------------------- #
def load_dotenv(path: str | Path, *, override: bool = False) -> dict[str, str]:
    """把 .env 键值对灌入 os.environ。

    规则：KEY=VALUE，支持 ``#`` 注释与引号；默认**不覆盖**已存在的环境变量
    （生产环境用真实环境变量优先于文件，符合 12-factor）。
    """
    p = Path(path)
    loaded: dict[str, str] = {}
    if not p.is_file():
        return loaded
    for raw in p.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[len("export ") :].strip()
        if "=" not in line:
            continue
        key, _, value = line.partition("=")
        key = key.strip()
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in ("'", '"'):
            value = value[1:-1]
        if not key:
            continue
        loaded[key] = value
        if override or key not in os.environ:
            os.environ[key] = value
    return loaded


# --------------------------------------------------------------------------- #
# 配置数据模型
# --------------------------------------------------------------------------- #
@dataclass(frozen=True)
class QuotaSpec:
    """某账号某业务的月度免费额度。

    unit=count：按次计量（一句话识别）；unit=hour/second：按时长计量（实时/录音文件识别）。
    monthly=None 表示 unlimited（仅本地自建 ASR 这类「零额度无限量」成员）。
    """

    unit: str
    monthly: float | None = None
    unlimited: bool = False

    @property
    def base_unit(self) -> str:
        """内部计量的基准单位：count 或 second（小时统一折算成秒，避免浮点误差累积）。"""
        return "count" if self.unit == "count" else "second"

    @property
    def monthly_base(self) -> float | None:
        """额度折算成基准单位的数量；unlimited 返回 None。"""
        if self.unlimited or self.monthly is None:
            return None
        if self.unit == "hour":
            return float(self.monthly) * 3600.0
        if self.unit == "second":
            return float(self.monthly)
        return float(self.monthly)

    def to_base(self, amount: float) -> float:
        """把「展示单位」的数量换算成基准单位。"""
        if self.unit == "hour":
            return float(amount) * 3600.0
        return float(amount)

    def from_base(self, amount_base: float) -> float:
        """把基准单位换算回展示单位（小时保留 4 位小数）。"""
        if self.unit == "hour":
            return round(float(amount_base) / 3600.0, 4)
        if self.unit == "count":
            return round(float(amount_base), 4)
        return round(float(amount_base), 3)


@dataclass(frozen=True)
class ProviderSpec:
    """账号池中的一个成员（= 一个厂商账号实例）。"""

    name: str
    type: str
    enabled: bool
    priority: int
    weight: float
    capabilities: frozenset[str]
    quota: Mapping[str, QuotaSpec]
    secrets: Mapping[str, str]
    options: Mapping[str, Any]
    secrets_spec: str | None = None

    def supports(self, biz: str) -> bool:
        return biz in self.capabilities

    def quota_for(self, biz: str) -> QuotaSpec | None:
        return self.quota.get(biz)

    def option(self, key: str, default: Any = None) -> Any:
        return self.options.get(key, default)


@dataclass(frozen=True)
class ReconcileSettings:
    enabled: bool = True
    interval_hours: float = 24.0
    # 本地业务名 -> 腾讯 GetUsageByDate 的 BizName 映射。
    # 依据任务书：GetUsageByDate 使用 BizNameList=[asr_rt, asr_rec]；
    # 一句话识别（short，按次）在 GetUsageByDate 中无对应项，故不参与远端对账，
    # 仅靠本地计量（见 README「为什么本地计量为主」）。
    biz_map: Mapping[str, str] = field(default_factory=lambda: {"stream": "asr_rt", "file": "asr_rec"})


@dataclass(frozen=True)
class Settings:
    on_quota_exhausted: str = "failover"  # failover | strict
    on_quota_exhausted_by_biz: Mapping[str, str] = field(default_factory=dict)
    short_max_seconds: float = 60.0
    file_timeout_seconds: float = 300.0
    file_poll_interval_seconds: float = 2.0
    stream_idle_timeout_seconds: float = 20.0
    max_upload_mb: float = 100.0
    request_timeout_seconds: float = 60.0
    database_path: str = "data/asr_gateway.db"
    reconcile: ReconcileSettings = field(default_factory=ReconcileSettings)

    def quota_policy(self, biz: str) -> str:
        """某业务额度用尽时的策略：failover（默认，自动切下一家）或 strict（首选即报错）。"""
        return self.on_quota_exhausted_by_biz.get(biz, self.on_quota_exhausted)


@dataclass(frozen=True)
class PoolConfig:
    settings: Settings
    providers: tuple[ProviderSpec, ...]
    source_path: Path
    loaded_at: float = field(default_factory=time.time)
    revision: int = 0

    def enabled_providers(self) -> tuple[ProviderSpec, ...]:
        return tuple(p for p in self.providers if p.enabled)

    def capability_providers(self, biz: str) -> tuple[ProviderSpec, ...]:
        return tuple(p for p in self.enabled_providers() if p.supports(biz))

    def find(self, name: str) -> ProviderSpec | None:
        for p in self.providers:
            if p.name == name:
                return p
        return None


# --------------------------------------------------------------------------- #
# 解析
# --------------------------------------------------------------------------- #
def _as_bool(value: Any, *, default: bool) -> bool:
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(value)
    if isinstance(value, str):
        return value.strip().lower() in ("1", "true", "yes", "on")
    raise ConfigError(f"无法解析布尔值：{value!r}")


def _as_number(value: Any, *, field_name: str) -> float:
    try:
        return float(value)
    except (TypeError, ValueError) as exc:
        raise ConfigError(f"字段 {field_name} 必须是数字，得到 {value!r}") from exc


def _parse_quota(raw: Any, *, provider: str, biz: str) -> QuotaSpec:
    if isinstance(raw, (int, float)):
        raise ConfigError(
            f"账号 {provider} 的 quota.{biz} 必须是 mapping，例如 "
            f"{{monthly: 5, unit: hour}}；得到 {raw!r}"
        )
    if not isinstance(raw, Mapping):
        raise ConfigError(f"账号 {provider} 的 quota.{biz} 必须是 mapping，得到 {raw!r}")
    unit = str(raw.get("unit", "")).strip()
    if unit not in QUOTA_UNITS:
        raise ConfigError(
            f"账号 {provider} 的 quota.{biz}.unit 必须是 {'/'.join(QUOTA_UNITS)} 之一，得到 {unit!r}"
        )
    unlimited = _as_bool(raw.get("unlimited"), default=False)
    monthly_raw = raw.get("monthly")
    if unlimited:
        return QuotaSpec(unit=unit, monthly=None, unlimited=True)
    if monthly_raw is None:
        raise ConfigError(
            f"账号 {provider} 的 quota.{biz} 必须声明 monthly 或 unlimited: true"
            "（额度护栏默认拒绝：不允许「没写额度=无限量」这种隐式放行）"
        )
    monthly = _as_number(monthly_raw, field_name=f"quota.{biz}.monthly")
    if monthly < 0:
        raise ConfigError(f"账号 {provider} 的 quota.{biz}.monthly 不能为负：{monthly}")
    return QuotaSpec(unit=unit, monthly=monthly)


def _parse_settings(raw: Any) -> Settings:
    raw = raw or {}
    if not isinstance(raw, Mapping):
        raise ConfigError("settings 必须是 mapping")
    policy = str(raw.get("on_quota_exhausted", "failover")).strip()
    if policy not in ("failover", "strict"):
        raise ConfigError(f"settings.on_quota_exhausted 只能是 failover 或 strict，得到 {policy!r}")
    by_biz_raw = raw.get("on_quota_exhausted_by_biz") or {}
    if not isinstance(by_biz_raw, Mapping):
        raise ConfigError("settings.on_quota_exhausted_by_biz 必须是 mapping（业务名 -> failover|strict）")
    by_biz: dict[str, str] = {}
    for biz, value in by_biz_raw.items():
        biz = str(biz).strip()
        value = str(value).strip()
        if biz not in CAPABILITIES:
            raise ConfigError(f"settings.on_quota_exhausted_by_biz 未知业务 {biz!r}")
        if value not in ("failover", "strict"):
            raise ConfigError(f"settings.on_quota_exhausted_by_biz.{biz} 只能是 failover 或 strict")
        by_biz[biz] = value
    rec_raw = raw.get("reconcile") or {}
    if not isinstance(rec_raw, Mapping):
        raise ConfigError("settings.reconcile 必须是 mapping")
    biz_map = rec_raw.get("biz_map") or {"stream": "asr_rt", "file": "asr_rec"}
    if not isinstance(biz_map, Mapping):
        raise ConfigError("settings.reconcile.biz_map 必须是 mapping")
    reconcile = ReconcileSettings(
        enabled=_as_bool(rec_raw.get("enabled"), default=True),
        interval_hours=_as_number(rec_raw.get("interval_hours", 24.0), field_name="reconcile.interval_hours"),
        biz_map={str(k): str(v) for k, v in biz_map.items()},
    )
    return Settings(
        on_quota_exhausted=policy,
        on_quota_exhausted_by_biz=by_biz,
        short_max_seconds=_as_number(raw.get("short_max_seconds", 60.0), field_name="short_max_seconds"),
        file_timeout_seconds=_as_number(raw.get("file_timeout_seconds", 300.0), field_name="file_timeout_seconds"),
        file_poll_interval_seconds=_as_number(
            raw.get("file_poll_interval_seconds", 2.0), field_name="file_poll_interval_seconds"
        ),
        stream_idle_timeout_seconds=_as_number(
            raw.get("stream_idle_timeout_seconds", 20.0), field_name="stream_idle_timeout_seconds"
        ),
        max_upload_mb=_as_number(raw.get("max_upload_mb", 100.0), field_name="max_upload_mb"),
        request_timeout_seconds=_as_number(
            raw.get("request_timeout_seconds", 60.0), field_name="request_timeout_seconds"
        ),
        database_path=str(raw.get("database_path", "data/asr_gateway.db")),
        reconcile=reconcile,
    )


def resolve_secrets(spec: str | None, *, base_dir: Path, env: Mapping[str, str]) -> dict[str, str]:
    """解析账号的密钥引用。

    支持三种写法（写进 README）：
      1. ``secrets: secrets/tencent-acc1.env``  —— 独立 env 文件（推荐：一账号一文件，权限 600）
      2. ``secrets: env``                        —— 从进程环境读 ``TENCENT_SECRET_ID`` / ``TENCENT_SECRET_KEY``
      3. ``secrets: env:TENCENT_2``              —— 从进程环境读 ``TENCENT_2_SECRET_ID`` / ``TENCENT_2_SECRET_KEY``
                                                    （对应任务书的 ``TENCENT_SECRET_ID_2`` 多账号方案的另一种写法）
    返回值统一成不带前缀的字段名：{"SECRET_ID": ..., "SECRET_KEY": ..., "APP_ID": ...}
    """
    if not spec:
        return {}
    spec = str(spec).strip()
    if spec == "env":
        prefix = "TENCENT"
        out = {}
        for key, value in env.items():
            if key.startswith(prefix + "_"):
                out[key[len(prefix) + 1 :]] = value
        return out
    if spec.startswith("env:"):
        prefix = spec[len("env:") :].strip()
        if not prefix:
            raise ConfigError("secrets: env: 后面必须跟环境变量前缀，例如 env:TENCENT_2")
        out = {}
        for key, value in env.items():
            if key.startswith(prefix + "_"):
                out[key[len(prefix) + 1 :]] = value
        # 兼容 TENCENT_SECRET_ID_2 这种「后缀」写法
        for base in ("SECRET_ID", "SECRET_KEY", "APP_ID"):
            if base in out:
                continue
            for suffix in ("_2", "_3", "_4", "_5"):
                cand = prefix + "_" + base + suffix
                if cand in env:
                    out[base] = env[cand]
                    break
        return out
    path = (base_dir / spec).expanduser()
    if not path.is_file():
        raise ConfigError(f"secrets 文件不存在：{path}（参考 secrets/*.env.example）")
    out: dict[str, str] = {}
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        if line.startswith("export "):
            line = line[len("export ") :].strip()
        key, _, value = line.partition("=")
        key = key.strip()
        value = value.strip().strip('"').strip("'")
        if key:
            out[key] = value
    return out


def _parse_provider(raw: Any, *, base_dir: Path, env: Mapping[str, str]) -> ProviderSpec:
    if not isinstance(raw, Mapping):
        raise ConfigError(f"providers 列表中的每一项必须是 mapping，得到 {raw!r}")
    name = str(raw.get("name", "")).strip()
    if not NAME_RE.match(name):
        raise ConfigError(f"provider.name 非法（需 ^[A-Za-z0-9][A-Za-z0-9_.-]*）：{name!r}")
    ptype = str(raw.get("type", "")).strip()
    if ptype not in PROVIDER_TYPES:
        raise ConfigError(f"账号 {name} 的 type 必须是 {'/'.join(PROVIDER_TYPES)} 之一，得到 {ptype!r}")
    caps_raw = raw.get("capabilities") or []
    if not isinstance(caps_raw, (list, tuple)):
        raise ConfigError(f"账号 {name} 的 capabilities 必须是列表，例如 [short, stream]")
    caps = frozenset(str(c).strip() for c in caps_raw)
    unknown = caps - set(CAPABILITIES)
    if unknown:
        raise ConfigError(f"账号 {name} 的 capabilities 含未知能力：{sorted(unknown)}")
    if not caps:
        raise ConfigError(f"账号 {name} 必须声明至少一个 capability")
    quota_raw = raw.get("quota") or {}
    if not isinstance(quota_raw, Mapping):
        raise ConfigError(
            f"账号 {name} 的 quota 必须是 mapping（业务名 -> {{monthly: N, unit: count|hour}}）"
        )
    quota: dict[str, QuotaSpec] = {}
    for biz, qraw in quota_raw.items():
        biz = str(biz).strip()
        if biz not in CAPABILITIES:
            raise ConfigError(f"账号 {name} 的 quota 含未知业务：{biz!r}")
        quota[biz] = _parse_quota(qraw, provider=name, biz=biz)
    # 额度护栏默认拒绝：声明了能力却没声明额度配置 → 配置错误（必须显式写 unlimited: true）
    missing = sorted(caps - set(quota))
    if missing:
        raise ConfigError(
            f"账号 {name} 声明了能力 {missing} 但没有对应 quota 配置；"
            "请显式写 {monthly: N, unit: ...} 或 {unlimited: true, unit: ...}"
            "（额度护栏默认拒绝，不允许隐式无限量）"
        )
    options = raw.get("options") or {}
    if not isinstance(options, Mapping):
        raise ConfigError(f"账号 {name} 的 options 必须是 mapping")
    secrets_spec = raw.get("secrets")
    secrets = resolve_secrets(secrets_spec, base_dir=base_dir, env=env) if secrets_spec else {}
    enabled = _as_bool(raw.get("enabled"), default=True)
    if enabled:
        required = REQUIRED_SECRETS[ptype]
        lacking = [k for k in required if not secrets.get(k)]
        if lacking:
            raise ConfigError(
                f"账号 {name}（type={ptype}）缺少必需密钥字段 {lacking}；"
                f"secrets 来源：{secrets_spec or '(未配置)'}。"
                "缺失即 fail-fast：绝不用空密钥继续运行。"
            )
    return ProviderSpec(
        name=name,
        type=ptype,
        enabled=enabled,
        priority=int(_as_number(raw.get("priority", 100), field_name=f"{name}.priority")),
        weight=max(0.0, _as_number(raw.get("weight", 1.0), field_name=f"{name}.weight")),
        capabilities=caps,
        quota=quota,
        secrets=secrets,
        options=dict(options),
        secrets_spec=str(secrets_spec) if secrets_spec else None,
    )


def parse_config(text: str, *, source_path: Path, env: Mapping[str, str] | None = None) -> PoolConfig:
    """把 providers.yaml 文本解析成 PoolConfig（纯函数，便于测试）。"""
    env = os.environ if env is None else env
    data = _load_yaml(text)
    if data is None:
        raise ConfigError(f"配置文件为空：{source_path}")
    if not isinstance(data, Mapping):
        raise ConfigError("providers.yaml 顶层必须是 mapping（含 settings / providers）")
    settings = _parse_settings(data.get("settings"))
    providers_raw = data.get("providers") or []
    if not isinstance(providers_raw, (list, tuple)):
        raise ConfigError("providers 必须是列表")
    base_dir = source_path.parent
    providers = tuple(_parse_provider(p, base_dir=base_dir, env=env) for p in providers_raw)
    names = [p.name for p in providers]
    dup = {n for n in names if names.count(n) > 1}
    if dup:
        raise ConfigError(f"provider name 重复：{sorted(dup)}")
    if not providers:
        logger.warning("providers 列表为空：网关将无法处理任何识别请求（/health 会显示 0 个 provider）")
    return PoolConfig(settings=settings, providers=providers, source_path=source_path)


def _load_yaml(text: str) -> Any:
    try:  # 优先用 PyYAML（若部署环境装了）
        import yaml  # type: ignore

        return yaml.safe_load(text)
    except ImportError:
        from . import yamlmini

        return yamlmini.loads(text)


# --------------------------------------------------------------------------- #
# 配置管理器（热重载）
# --------------------------------------------------------------------------- #
class ConfigManager:
    """持有当前生效的 PoolConfig，支持「文件 mtime 变化」与 SIGHUP 触发的热重载。

    刻意不做后台轮询线程：在每次请求入口做一次 os.stat（微秒级），
    既满足「改配置不重启即生效」，又不会多一个常驻任务。
    重载失败时保留旧配置并记录 last_error —— 配置写错不应该把在线服务打挂。
    """

    def __init__(self, path: str | Path, *, env: Mapping[str, str] | None = None) -> None:
        self.path = Path(path)
        self._env = env
        self._lock = threading.RLock()
        self._pool: PoolConfig | None = None
        self._stat: tuple[float, int] | None = None
        self._revision = 0
        self.last_error: str | None = None
        self.last_error_at: float | None = None
        self.reload_count = 0

    # -- 读取 ---------------------------------------------------------------
    def snapshot(self) -> PoolConfig:
        pool = self._pool
        if pool is None:
            pool = self.load()
        return pool

    def load(self) -> PoolConfig:
        with self._lock:
            return self._load_locked()

    def _load_locked(self) -> PoolConfig:
        if not self.path.is_file():
            raise ConfigError(
                f"配置文件不存在：{self.path}（仓库根目录的 providers.yaml 是一份可直接改的样例）"
            )
        text = self.path.read_text(encoding="utf-8")
        pool = parse_config(text, source_path=self.path, env=self._env)
        self._revision += 1
        pool = PoolConfig(
            settings=pool.settings,
            providers=pool.providers,
            source_path=pool.source_path,
            loaded_at=time.time(),
            revision=self._revision,
        )
        self._pool = pool
        self._stat = self._stat_now()
        self.reload_count += 1
        logger.info(
            "配置已加载（第 %s 次）：providers=%s", self._revision, [p.name for p in pool.providers]
        )
        return pool

    def _stat_now(self) -> tuple[float, int] | None:
        try:
            st = self.path.stat()
        except OSError:
            return None
        return (st.st_mtime, st.st_size)

    # -- 热重载 -------------------------------------------------------------
    def maybe_reload(self, *, force: bool = False) -> bool:
        """检查文件是否变化，变化则重载。返回是否发生了重载。"""
        with self._lock:
            current = self._stat_now()
            if current is None:
                return False
            if not force and self._pool is not None and current == self._stat:
                return False
            try:
                self._load_locked()
                return True
            except ConfigError as exc:
                # 保留旧配置：坏配置不打挂在线服务
                self.last_error = str(exc)
                self.last_error_at = time.time()
                self._stat = current  # 避免同一份坏配置反复重试刷日志
                logger.error("配置热重载失败，继续使用上一版配置：%s", exc)
                return False

    def mark_dirty(self) -> None:
        """SIGHUP 处理：强制下一次请求时重载。"""
        with self._lock:
            self._stat = None


def default_config_path() -> Path:
    """配置文件路径：优先环境变量 ASR_GATEWAY_CONFIG，默认 ./providers.yaml。"""
    env_path = os.environ.get("ASR_GATEWAY_CONFIG")
    if env_path:
        return Path(env_path)
    return Path.cwd() / "providers.yaml"
