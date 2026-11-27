"""统一错误模型。

对外契约：所有错误响应体都是 ``{"error": {"code": ..., "message": ..., "details": ...}}``。
``code`` 是稳定枚举（调用方可编程判断），``message`` 是给人看的中文说明。
"""

from __future__ import annotations

from enum import StrEnum
from typing import Any


class ErrorCode(StrEnum):
    """网关对外错误码（稳定契约，新增只追加不修改）。"""

    UNAUTHORIZED = "UNAUTHORIZED"
    BAD_REQUEST = "BAD_REQUEST"
    AUDIO_TOO_LONG = "AUDIO_TOO_LONG"
    AUDIO_INVALID = "AUDIO_INVALID"
    QUOTA_EXCEEDED = "QUOTA_EXCEEDED"
    PROVIDER_UNAVAILABLE = "PROVIDER_UNAVAILABLE"
    PROVIDER_TIMEOUT = "PROVIDER_TIMEOUT"
    PROVIDER_ERROR = "PROVIDER_ERROR"
    CAPABILITY_NOT_SUPPORTED = "CAPABILITY_NOT_SUPPORTED"
    CONFIG_ERROR = "CONFIG_ERROR"
    NOT_IMPLEMENTED = "NOT_IMPLEMENTED"
    INTERNAL_ERROR = "INTERNAL_ERROR"
    SCOPE_DENIED = "SCOPE_DENIED"
    TOKEN_DISABLED = "TOKEN_DISABLED"
    CONCURRENT_LIMIT = "CONCURRENT_LIMIT"
    FORBIDDEN = "FORBIDDEN"
    NOT_FOUND = "NOT_FOUND"
    CONFLICT = "CONFLICT"


DEFAULT_STATUS: dict[ErrorCode, int] = {
    ErrorCode.UNAUTHORIZED: 401,
    ErrorCode.BAD_REQUEST: 400,
    ErrorCode.AUDIO_TOO_LONG: 400,
    ErrorCode.AUDIO_INVALID: 400,
    # 429：额度用尽是「限流/额度」语义，不是 5xx（网关本身没坏），但也不能 200。
    ErrorCode.QUOTA_EXCEEDED: 429,
    ErrorCode.PROVIDER_UNAVAILABLE: 503,
    ErrorCode.PROVIDER_TIMEOUT: 504,
    ErrorCode.PROVIDER_ERROR: 502,
    ErrorCode.CAPABILITY_NOT_SUPPORTED: 400,
    ErrorCode.CONFIG_ERROR: 500,
    ErrorCode.NOT_IMPLEMENTED: 501,
    ErrorCode.INTERNAL_ERROR: 500,
    ErrorCode.SCOPE_DENIED: 403,
    ErrorCode.TOKEN_DISABLED: 403,
    ErrorCode.CONCURRENT_LIMIT: 429,
    ErrorCode.FORBIDDEN: 403,
    ErrorCode.NOT_FOUND: 404,
    ErrorCode.CONFLICT: 409,
}


class GatewayError(Exception):
    """网关所有可预期错误的基类。"""

    def __init__(
        self,
        code: ErrorCode | str,
        message: str,
        *,
        status_code: int | None = None,
        details: dict[str, Any] | None = None,
    ) -> None:
        self.code = ErrorCode(code)
        self.message = message
        self.status_code = status_code or DEFAULT_STATUS.get(self.code, 500)
        self.details = details or {}
        super().__init__(f"{self.code}: {message}")

    def to_dict(self) -> dict[str, Any]:
        err: dict[str, Any] = {"code": str(self.code), "message": self.message}
        if self.details:
            err["details"] = self.details
        return {"error": err}


class ProviderError(GatewayError):
    """厂商侧错误（可能可 failover）。

    retryable=True 表示「换另一家账号/厂商还有机会成功」，路由器会继续往下试：
    超时、5xx、429、额度耗尽、账号被停用/欠费等。
    retryable=False 表示「换谁都没用」，直接失败：例如音频格式非法、参数错误。
    """

    def __init__(
        self,
        message: str,
        *,
        provider: str | None = None,
        provider_type: str | None = None,
        retryable: bool = True,
        code: ErrorCode | str = ErrorCode.PROVIDER_ERROR,
        status_code: int | None = None,
        details: dict[str, Any] | None = None,
        remote_code: str | None = None,
    ) -> None:
        self.provider = provider
        self.provider_type = provider_type
        self.retryable = retryable
        self.remote_code = remote_code
        merged = dict(details or {})
        if provider:
            merged.setdefault("provider", provider)
        if remote_code:
            merged.setdefault("remote_code", remote_code)
        super().__init__(code, message, status_code=status_code, details=merged)


class ProviderTimeout(ProviderError):
    """厂商超时（默认可 failover）。"""

    def __init__(self, message: str, **kwargs: Any) -> None:
        kwargs.setdefault("code", ErrorCode.PROVIDER_TIMEOUT)
        kwargs.setdefault("retryable", True)
        super().__init__(message, **kwargs)


class ProviderUnavailable(ProviderError):
    """厂商不可用 / 全部候选失败。"""

    def __init__(self, message: str, **kwargs: Any) -> None:
        kwargs.setdefault("code", ErrorCode.PROVIDER_UNAVAILABLE)
        kwargs.setdefault("retryable", False)
        super().__init__(message, **kwargs)


class RemoteQuotaExhausted(ProviderError):
    """厂商侧明确回报「免费额度用尽/欠费」（例如腾讯 4004/4005）。

    语义上这不是「失败」而是「这个账号这个月没额度了」：
      * 可 failover（换池内下一家）；
      * 同时应把本地计量校准到额度上限，避免后续请求继续打到这个账号上白跑一趟。
    """

    def __init__(self, message: str, **kwargs: Any) -> None:
        kwargs.setdefault("code", ErrorCode.QUOTA_EXCEEDED)
        kwargs.setdefault("retryable", True)
        self.quota_exhausted = True
        super().__init__(message, **kwargs)


class QuotaExceeded(GatewayError):
    """池内所有可用账号的免费额度都用尽。"""

    def __init__(self, message: str, *, details: dict[str, Any] | None = None) -> None:
        super().__init__(ErrorCode.QUOTA_EXCEEDED, message, details=details)


class AudioTooLong(GatewayError):
    def __init__(self, message: str, *, details: dict[str, Any] | None = None) -> None:
        super().__init__(ErrorCode.AUDIO_TOO_LONG, message, details=details)


class Unauthorized(GatewayError):
    def __init__(self, message: str = "缺少或无效的 API Key") -> None:
        super().__init__(ErrorCode.UNAUTHORIZED, message)


class BadRequest(GatewayError):
    def __init__(self, message: str, *, details: dict[str, Any] | None = None) -> None:
        super().__init__(ErrorCode.BAD_REQUEST, message, details=details)


class ConfigError(GatewayError):
    def __init__(self, message: str, *, details: dict[str, Any] | None = None) -> None:
        super().__init__(ErrorCode.CONFIG_ERROR, message, details=details)


class ScopeDenied(GatewayError):
    """令牌存在且启用，但 scopes 不含当前能力。"""

    def __init__(self, message: str) -> None:
        super().__init__(ErrorCode.SCOPE_DENIED, message)


class TokenDisabled(GatewayError):
    """令牌记录还在，但已被停用。"""

    def __init__(self, message: str) -> None:
        super().__init__(ErrorCode.TOKEN_DISABLED, message)


class ConcurrentLimit(GatewayError):
    """令牌的实时并发已满。直接拒绝，不排队。"""

    def __init__(self, message: str) -> None:
        super().__init__(ErrorCode.CONCURRENT_LIMIT, message)


class Forbidden(GatewayError):
    """凭证有效，但无权进入这条路由（agent 令牌碰管理面）。"""

    def __init__(self, message: str) -> None:
        super().__init__(ErrorCode.FORBIDDEN, message)


class NotFound(GatewayError):
    def __init__(self, message: str) -> None:
        super().__init__(ErrorCode.NOT_FOUND, message)


class Conflict(GatewayError):
    """资源冲突或乐观锁版本过期（409）。"""

    def __init__(self, message: str, *, details: dict[str, Any] | None = None) -> None:
        super().__init__(ErrorCode.CONFLICT, message, details=details)
