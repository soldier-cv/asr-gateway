"""调用方令牌：额度的记账主体。

三件事正交，分开校验，错误码分开：

* scope    决定能用哪一种能力（short / file / stream）
* business 决定这枚令牌记在哪个业务名下（展示与归类，不共享额度）
* limits   决定烧多快：月度点数额度（按能力计价规则换算），以及实时并发上限

管理面只用「用户名+口令登录后的会话 Cookie」，完全不走这张表；数据面令牌
出现在管理请求里一律 403，在进入任何令牌逻辑之前就被拒绝。

安全：
* 生成只用 ``secrets.token_urlsafe``
* 库内只存 ``sha256``，外加明文的前 8 位供列表展示
* 比对只用 ``hmac.compare_digest``，先哈希再比，禁止把哈希本身当密钥
"""

from __future__ import annotations

import hmac
import json
import logging
import os
import secrets
import threading
import time
from pathlib import Path
from typing import Any

from . import quota as quota_mod
from .apikeys import hash_api_key
from .db import Lease, Store
from .errors import (
    BadRequest,
    ConcurrentLimit,
    QuotaExceeded,
    ScopeDenied,
    TokenDisabled,
    Unauthorized,
)

logger = logging.getLogger(__name__)

CAPABILITIES = ("short", "file", "stream")
TOKEN_ENVS = ("live", "test")
ENV_TOKEN_ENV = "ASR_GATEWAY_TOKEN_ENV"
BOOTSTRAP_NAME = "env-bootstrap"
_PREFIX_LEN = 8


def normalize_token_env(value: str | None) -> str:
    """签发格式里的环境段。只接受 live / test，其它值退回 live。"""
    text = (value or "").strip().lower()
    if text in TOKEN_ENVS:
        return text
    return "live"


def generate_token(env_name: str = "live") -> str:
    """``asr_<env>_<secrets.token_urlsafe(32)>``。明文只应在发放响应里出现一次。"""
    env_name = normalize_token_env(env_name)
    return f"asr_{env_name}_{secrets.token_urlsafe(32)}"


def parse_bearer(header: str | None) -> str | None:
    if not header:
        return None
    scheme, _, rest = header.strip().partition(" ")
    if scheme.lower() != "bearer" or not rest.strip():
        return None
    return rest.strip()


def _require_label(value: Any, field: str, *, limit: int = 64) -> str:
    if not isinstance(value, str) or not value.strip():
        raise BadRequest(f"{field} 不能为空")
    text = value.strip()
    if len(text) > limit or any(ord(ch) < 32 for ch in text):
        raise BadRequest(f"{field} 不合法")
    return text


def _require_int(value: Any, field: str, *, allow_none: bool) -> int | None:
    if value is None and allow_none:
        return None
    if isinstance(value, bool) or not isinstance(value, int):
        raise BadRequest(f"{field} 必须是整数")
    if value < 0:
        raise BadRequest(f"{field} 不能为负数")
    return value


def parse_scopes(value: Any) -> list[str]:
    if not isinstance(value, list) or not value:
        raise BadRequest("scopes 必须是 short、file、stream 的非空数组")
    cleaned: list[str] = []
    for item in value:
        if not isinstance(item, str) or item not in CAPABILITIES:
            raise BadRequest("scopes 只能包含 short、file、stream")
        if item not in cleaned:
            cleaned.append(item)
    return cleaned


def parse_create(body: Any) -> dict[str, Any]:
    if not isinstance(body, dict):
        raise BadRequest("请求体必须是 JSON 对象")
    monthly = body.get("monthly_limit", None)
    concurrent = body.get("max_concurrent_stream", 1)
    return {
        "name": _require_label(body.get("name"), "name"),
        "scopes": parse_scopes(body.get("scopes")),
        "business": _require_label(body.get("business"), "business"),
        "monthly_limit": _require_int(monthly, "monthly_limit", allow_none=True),
        "max_concurrent_stream": _require_int(concurrent, "max_concurrent_stream", allow_none=False),
    }


def parse_patch(body: Any) -> dict[str, Any]:
    if not isinstance(body, dict) or not body:
        raise BadRequest("请求体必须包含要修改的字段")
    allowed = {"scopes", "monthly_limit", "max_concurrent_stream", "enabled"}
    unknown = sorted(set(body) - allowed)
    if unknown:
        raise BadRequest("只能修改 scopes、monthly_limit、max_concurrent_stream、enabled")
    changes: dict[str, Any] = {}
    if "scopes" in body:
        changes["scopes"] = parse_scopes(body.get("scopes"))
    if "monthly_limit" in body:
        changes["monthly_limit"] = _require_int(body.get("monthly_limit"), "monthly_limit", allow_none=True)
    if "max_concurrent_stream" in body:
        changes["max_concurrent_stream"] = _require_int(
            body.get("max_concurrent_stream"), "max_concurrent_stream", allow_none=False
        )
    if "enabled" in body:
        if not isinstance(body.get("enabled"), bool):
            raise BadRequest("enabled 必须是布尔值")
        changes["enabled"] = body["enabled"]
    if not changes:
        raise BadRequest("没有可修改的字段")
    return changes


class Permit:
    """一次已通过的鉴权。legacy / 未预占的许可什么都不记。"""

    def commit(self, *, seconds: float = 0.0) -> None:
        return None

    def release(self) -> None:
        return None

    def release_stream(self) -> None:
        return None


class TokenPermit(Permit):
    def __init__(
        self,
        service: TokenService,
        token_id: int,
        capability: str | None,
        month: str,
        *,
        reserved_points: float,
        stream_held: bool,
        lease: Lease,
    ) -> None:
        self._service = service
        self.token_id = token_id
        self.capability = capability
        self.month = month
        self._reserved_points = reserved_points
        self._stream = stream_held
        self._lease = lease

    def commit(self, *, seconds: float = 0.0) -> None:
        if self._reserved_points <= 0 or self.capability is None:
            return
        self._service.commit_usage(
            self.token_id, self.capability, self.month,
            seconds=seconds, lease=self._lease,
        )
        self._reserved_points = 0.0

    def release(self) -> None:
        if self._reserved_points <= 0:
            return
        self._service.release_usage(self.token_id, month=self.month, lease=self._lease)
        self._reserved_points = 0.0

    def release_stream(self) -> None:
        if not self._stream:
            return
        self._service.release_stream(self.token_id, lease=self._lease)
        self._stream = False


class LastUsedWriter:
    """按令牌合并，持续流量下也按固定间隔落库；flush 等到调用前的批次写完。"""

    def __init__(self, store: Store) -> None:
        self.store = store
        self._pending: dict[int, int] = {}
        self._thread: threading.Thread | None = None
        self._condition = threading.Condition()
        self._closed = False
        self._accepted = self._written = 0
        self._force = False

    def touch(self, token_id: int) -> None:
        ts = int(time.time())
        with self._condition:
            if not self._closed:
                idle = not self._pending
                self._pending[token_id] = max(ts, self._pending.get(token_id, 0))
                self._accepted += 1
                if self._thread is None:
                    self._thread = threading.Thread(target=self._loop, name="token-last-used", daemon=True)
                    self._thread.start()
                elif idle:
                    self._condition.notify()
                return
        self.store.touch_tokens([(token_id, ts)])

    def flush(self, timeout: float = 2.0) -> None:
        with self._condition:
            target = self._accepted
            if self._written < target:
                self._force = True
                self._condition.notify_all()
                if not self._condition.wait_for(lambda: self._written >= target, timeout):
                    raise TimeoutError("last_used_at 刷新超时")

    def close(self) -> None:
        with self._condition:
            self._closed = True
            self._condition.notify_all()
        self.flush()
        if self._thread:
            self._thread.join(timeout=2.0)

    def _loop(self) -> None:
        while True:
            with self._condition:
                self._condition.wait_for(lambda: self._pending or self._closed)
                self._condition.wait_for(lambda: self._force or self._closed, timeout=0.2)
                self._force = False
                if not self._pending:
                    if self._closed:
                        return
                    continue
                pending, target = self._pending, self._accepted
                self._pending = {}
            try:
                self.store.touch_tokens(list(pending.items()))
            except Exception:
                logger.exception("批量更新 last_used_at 失败")
            with self._condition:
                self._written = target
                self._condition.notify_all()


class TokenService:
    def __init__(
        self,
        store: Store,
        *,
        env_name: str | None = None,
        billing: Any | None = None,
        reserve_seconds: Any | None = None,
    ) -> None:
        """``billing`` 可选：返回当前 TokenBilling 的零参可调用对象（热重载感知）。
        ``reserve_seconds``：按时长能力预占时使用的保守估算秒数（热重载感知）。
        未提供则用内置默认规则，保证 CLI / 旧测试无需改动。
        """
        from .config import TokenBilling

        self.store = store
        self._billing = billing if billing is not None else (lambda: TokenBilling())
        self._reserve_seconds = reserve_seconds if reserve_seconds is not None else (lambda: 60.0)
        self.env_name = normalize_token_env(env_name if env_name is not None else os.environ.get(ENV_TOKEN_ENV))
        # 预占与并发计数存数据库，多 worker / 多实例共享同一份护栏。
        self._writer = LastUsedWriter(store)

    @staticmethod
    def _points_key(token_id: int, month: str) -> str:
        return f"token:{token_id}:points:{month}"

    @staticmethod
    def _stream_key(token_id: int) -> str:
        return f"token:{token_id}:stream"

    def _inflight_for(self, token_id: int, month: str | None = None) -> float:
        month = month or quota_mod.current_billing_month()
        return self.store.reservation_amount(self._points_key(token_id, month))

    def _active_streams(self, token_id: int) -> int:
        return int(self.store.reservation_amount(self._stream_key(token_id)))

    def close(self) -> None:
        self._writer.close()

    def flush_last_used(self, timeout: float = 2.0) -> None:
        self._writer.flush(timeout)

    def match(self, raw: str | None) -> dict[str, Any] | None:
        """哈希后与库内每一行做 hmac.compare_digest。命中与否都不提前返回。"""
        if not raw:
            return None
        return self.store.match_token(hash_api_key(raw))

    def has_tokens(self) -> bool:
        return self.store.token_count() > 0

    def issue(
        self,
        *,
        name: str,
        scopes: list[str],
        business: str,
        monthly_limit: int | None,
        max_concurrent_stream: int,
    ) -> dict[str, Any]:
        raw = generate_token(self.env_name)
        token_id = self.store.insert_token(
            name=name,
            key_prefix=raw[:_PREFIX_LEN],
            key_hash=hash_api_key(raw),
            scopes_json=json.dumps(scopes, ensure_ascii=False),
            business=business,
            monthly_limit=monthly_limit,
            max_concurrent_stream=max_concurrent_stream,
        )
        row = self.store.get_token(token_id)
        if row is None:  # pragma: no cover - 刚插入的行必须能读到
            raise RuntimeError("令牌写入后无法读取")
        view = self.present(row)
        view["token"] = raw
        return view

    def sync_bootstrap(self, raw: str) -> None:
        """把环境变量里的引导 key 收成一枚全能力、不限额的令牌。

        数据面只认 tokens 表。引导 key 每次启动按哈希对齐：换了明文就换哈希，
        旧引导令牌立即失效。名称 ``env-bootstrap`` 保留给这条路径。
        """
        if not raw:
            return
        digest = hash_api_key(raw)
        # 只把 business=bootstrap 的记录视为自己人。用户在页面创建的同名令牌
        # 绝不能被静默删除/覆写（旧实现按 name 取最后一条并删其余，会连带删掉流水）。
        owned = [r for r in self.store.find_tokens_by_name(BOOTSTRAP_NAME) if r.get("business") == "bootstrap"]
        current = next(
            (r for r in owned if hmac.compare_digest(str(r["key_hash"]), digest)), None
        )
        if current is not None:
            if not current["enabled"]:
                self.store.update_token(current["id"], {"enabled": 1})
            return
        # 引导 key 轮换：停用自己创建的旧引导令牌（旧明文立即失效），新增一枚。
        # 不删除记录，避免误伤同名用户令牌及其用量流水。
        for old in owned:
            self.store.update_token(old["id"], {"enabled": 0})
        self.store.insert_token(
            name=BOOTSTRAP_NAME,
            key_prefix=raw[:_PREFIX_LEN],
            key_hash=digest,
            scopes_json=json.dumps(list(CAPABILITIES), ensure_ascii=False),
            business="bootstrap",
            monthly_limit=None,
            max_concurrent_stream=1,
        )

    def update(self, token_id: int, changes: dict[str, Any]) -> dict[str, Any] | None:
        stored: dict[str, Any] = {}
        if "scopes" in changes:
            stored["scopes"] = json.dumps(changes["scopes"], ensure_ascii=False)
        if "monthly_limit" in changes:
            stored["monthly_limit"] = changes["monthly_limit"]
        if "max_concurrent_stream" in changes:
            stored["max_concurrent_stream"] = changes["max_concurrent_stream"]
        if "enabled" in changes:
            stored["enabled"] = 1 if changes["enabled"] else 0
        if not self.store.update_token(token_id, stored):
            return None
        row = self.store.get_token(token_id)
        return None if row is None else self.present(row)

    def revoke(self, token_id: int) -> bool:
        return self.store.delete_token(token_id)

    def disable_by_name(self, name: str) -> int:
        return self.store.disable_tokens_by_name(name)

    def authorize(self, raw: str | None, capability: str | None) -> Permit:
        """数据面校验链。capability 为空时只要求令牌存在且启用（例如 GET /usage）。"""
        if not raw:
            self._raise_missing(raw)
        row = self.match(raw)
        if row is None:
            self._raise_missing(raw)
        return self.build_permit(row, capability)

    def _raise_missing(self, raw: str | None) -> None:
        if not self.has_tokens():
            raise Unauthorized(
                "网关未配置任何 API Key：请用 `python -m asr_gateway.apikeys create --name <名字>` 创建，"
                "或设置环境变量 ASR_GATEWAY_API_KEY。"
            )
        raise Unauthorized("API Key 缺失或无效（请求头 X-API-Key）")

    def build_permit(self, row: dict[str, Any], capability: str | None) -> TokenPermit:
        if not row["enabled"]:
            used, _, remaining_text, reset = self._account_snapshot(row)
            raise TokenDisabled(
                f"令牌已停用。本月已用 {used:g} 点，剩余 {remaining_text}，重置日 {reset}。"
            )
        scopes = list(row["scopes"])
        if capability is not None and capability not in scopes:
            used, _, remaining_text, reset = self._account_snapshot(row)
            shown = "、".join(scopes) if scopes else "（空）"
            raise ScopeDenied(
                f"令牌无权调用 {capability} 能力。当前范围：{shown}。"
                f"本月已用 {used:g} 点，剩余 {remaining_text}，重置日 {reset}。"
            )
        month = quota_mod.current_billing_month()
        reserved_points = self._estimate_points(capability) if capability else 0.0
        lease = Lease()
        if reserved_points > 0:
            self._reserve(row, reserved_points, month=month, lease=lease)
        held = False
        try:
            if capability == "stream":
                self._acquire_stream(row, lease)
                held = True
            self._writer.touch(row["id"])
        except Exception:
            if held:
                self.release_stream(row["id"], lease=lease)
            if reserved_points > 0:
                self.release_usage(row["id"], month=month, lease=lease)
            raise
        return TokenPermit(
            self, row["id"], capability, month,
            reserved_points=reserved_points, stream_held=held, lease=lease,
        )

    def commit_usage(
        self, token_id: int, capability: str, month: str, *,
        seconds: float = 0.0, lease: Lease,
    ) -> None:
        points = self._billing().points_for(capability, seconds=seconds)
        self.store.release_and_record_token_usage(
            key=self._points_key(token_id, month), lease=lease,
            token_id=token_id, capability=capability, billing_month=month, points=points,
        )

    def release_usage(
        self, token_id: int, reserved_points: float = 1.0, *,
        month: str | None = None, lease: Lease | None = None,
    ) -> None:
        # 兼容直接预占调用；真实请求总是按创建时的账期和租约释放，不能误删新月预占。
        self.store.release_reservation(
            key=self._points_key(token_id, month or quota_mod.current_billing_month()),
            lease=lease, need=reserved_points,
        )

    def release_stream(self, token_id: int, *, lease: Lease) -> None:
        self.store.release_reservation(key=self._stream_key(token_id), lease=lease)

    def _present_many(self, rows: list[dict[str, Any]], *, all_tokens: bool = False) -> list[dict[str, Any]]:
        if not rows:
            return []
        month = quota_mod.current_billing_month()
        reset = quota_mod.next_reset_date()
        ids = [row["id"] for row in rows]
        used = self.store.token_usage_by_token(month, None if all_tokens else ids)
        keys = None if all_tokens else [
            key for tid in ids for key in (self._points_key(tid, month), self._stream_key(tid))
        ]
        amounts = self.store.reservation_totals(keys)
        return [
            self._present_row(
                row, used.get(row["id"], 0.0), reset,
                inflight=amounts.get(self._points_key(row["id"], month), 0.0),
                active=int(amounts.get(self._stream_key(row["id"]), 0.0)),
            )
            for row in rows
        ]

    def usage_page(self, limit: int, offset: int) -> tuple[list[dict[str, Any]], int]:
        total = self.store.token_count()
        if offset >= total or limit <= 0:
            return [], total
        rows = self.store.token_page(min(limit, 500), max(0, offset))
        return self._present_many(rows), total

    def usage_view(self, token_id: int | None = None) -> dict[str, Any]:
        reset = quota_mod.next_reset_date()
        if token_id is None:
            tokens = self._present_many(self.store.token_auth_rows(), all_tokens=True)
        else:
            row = self.store.get_token(token_id)
            tokens = self._present_many([row] if row else [])
        groups: dict[str, dict[str, Any]] = {}
        if token_id is not None and tokens:
            business = tokens[0]["business"]
            groups[business] = self.store.business_totals(business, quota_mod.current_billing_month())
        for item in (tokens if token_id is None else []):
            bucket = groups.setdefault(
                item["business"],
                {"used": 0, "limit": 0, "unlimited": False, "count": 0, "inflight": 0},
            )
            bucket["used"] += item["used"]
            bucket["inflight"] += item["inflight"]
            bucket["count"] += 1
            if item["unlimited"]:
                bucket["unlimited"] = True
            elif item["monthly_limit"] is not None:
                bucket["limit"] += int(item["monthly_limit"])
        businesses: list[dict[str, Any]] = []
        for name in sorted(groups):
            bucket = groups[name]
            if bucket["unlimited"]:
                limit = None
                remaining = None
            else:
                limit = int(bucket["limit"])
                remaining = max(0.0, limit - float(bucket["used"]) - float(bucket["inflight"]))
            used_val = float(bucket["used"])
            used_display: int | float = int(used_val) if used_val.is_integer() else round(used_val, 2)
            businesses.append(
                {
                    "business": name,
                    "used": used_display,
                    "limit": limit,
                    "remaining": None if remaining is None else (int(remaining) if float(remaining).is_integer() else round(remaining, 2)),
                    "unlimited": bool(bucket["unlimited"]),
                    "reset_date": reset,
                    "token_count": int(bucket["count"]),
                }
            )
        return {"tokens": tokens, "businesses": businesses}

    def present(self, row: dict[str, Any]) -> dict[str, Any]:
        """对外视图。绝不包含 key_hash，也绝不包含明文。"""
        return self._present_many([row])[0]

    def _present_row(
        self, row: dict[str, Any], used_amount: float, reset: str, *, inflight: float, active: int,
    ) -> dict[str, Any]:
        used = float(used_amount)
        limit = row["monthly_limit"]
        unlimited = limit is None
        remaining = None if unlimited else max(0.0, float(limit) - used - inflight)
        return {
            "id": row["id"],
            "name": row["name"],
            "key_prefix": row["key_prefix"],
            "scopes": list(row["scopes"]),
            "business": row["business"],
            "monthly_limit": limit,
            "max_concurrent_stream": row["max_concurrent_stream"],
            "enabled": bool(row["enabled"]),
            "used": used,
            "inflight": inflight,
            "remaining": remaining,
            "unlimited": unlimited,
            "reset_date": reset,
            "active_streams": active,
            "created_at": row["created_at"],
            "last_used_at": row["last_used_at"],
        }

    def _account_snapshot(self, row: dict[str, Any]) -> tuple[float, float | None, str, str]:
        month = quota_mod.current_billing_month()
        used = float(self.store.token_used(row["id"], month))
        inflight = self._inflight_for(row["id"], month)
        reset = quota_mod.next_reset_date()
        limit = row["monthly_limit"]
        if limit is None:
            return used, None, "不限", reset
        remaining = max(0.0, float(limit) - used - inflight)
        return used, remaining, f"{remaining:g} 点", reset

    def _estimate_points(self, capability: str) -> float:
        """调用前按计价规则估算本次要花多少点，用于令牌额度的硬准入。

        short 的点数固定；stream/file 的真实时长直到会话结束才知道，用配置的
        保守估算时长换算。这样高倍率计价或并发长流也不会突破 monthly_limit。
        """
        billing = self._billing()
        if capability == "short":
            return max(0.0, float(billing.short_per_call))
        if capability in ("stream", "file"):
            seconds = float(self._reserve_seconds())
            return billing.points_for(capability, seconds=seconds)
        return 0.0

    def _reserve(
        self, row: dict[str, Any], need: float, *, month: str | None = None, lease: Lease | None = None,
    ) -> None:
        limit = row["monthly_limit"]
        month = month or quota_mod.current_billing_month()
        if self.store.try_reserve(
            key=self._points_key(row["id"], month), need=need, available=limit,
            token_month=(row["id"], month), lease=lease,
        ) is None:
            used, remaining, _, reset = self._account_snapshot(row)
            raise QuotaExceeded(
                f"令牌月度额度已用尽：已用 {used:g} 点，上限 {float(limit):g} 点，"
                f"本次预计需 {need:g} 点，剩余 {remaining:g} 点，"
                f"重置日 {reset}。此限制在令牌上，不会切换厂商账号。"
            )

    def _acquire_stream(self, row: dict[str, Any], lease: Lease) -> None:
        limit = int(row["max_concurrent_stream"])
        if self.store.try_reserve(
            key=self._stream_key(row["id"]), need=1.0, available=limit, lease=lease,
        ) is None:
            active = self._active_streams(row["id"])
            used, _, remaining_text, reset = self._account_snapshot(row)
            raise ConcurrentLimit(
                f"实时并发已达上限：当前 {active} 路，上限 {limit} 路，剩余并发 0。"
                f"请结束已有会话后再试。重置日 {reset}。本月已用 {used:g} 点，剩余 {remaining_text}。"
            )
