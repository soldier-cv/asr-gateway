"""对抗性场景 3：厂商超时 / 5xx / 429 → failover 到下一家；全部失败 → PROVIDER_UNAVAILABLE。

同时验证「错误可 failover 与否」的分类边界：
* 超时、5xx、429、未知网络错误 → retryable=True → 换账号还有机会；
* 参数错误 / 音频本身不可识别 → retryable=False → 立刻失败（换谁都没用，白花额度）。
"""

from __future__ import annotations

import pytest

from asr_gateway.config import Settings as GatewaySettings
from asr_gateway.errors import (
    ErrorCode,
    ProviderError,
    ProviderTimeout,
    ProviderUnavailable,
    RemoteQuotaExhausted,
)
from asr_gateway.providers.base import AudioInput
from asr_gateway.providers.tencent import TencentProvider
from support import FAKES, behavior, build_engine, make_wav, parse_specs, run, tenant_provider, write_config

SHORT_ONLY = ("short",)
BIG_SHORT = {"short": {"monthly": 5000, "unit": "count"}}


def _three_accounts(tmp_path):
    return build_engine(
        tmp_path,
        providers=[
            tenant_provider("tencent-acc1", priority=10, capabilities=SHORT_ONLY, quota=BIG_SHORT),
            tenant_provider(
                "tencent-acc2", priority=20, capabilities=SHORT_ONLY, quota=BIG_SHORT, secrets="env:TENCENT_2"
            ),
            tenant_provider("tencent-acc3", priority=30, capabilities=SHORT_ONLY, quota=BIG_SHORT, secrets="env"),
        ],
    )


def test_timeout_then_5xx_then_success_fails_over(tmp_path):
    engine = _three_accounts(tmp_path)
    behavior("tencent-acc1", failures=[ProviderTimeout("腾讯云 SentenceRecognition 调用超时（>60s）")])
    behavior("tencent-acc2", failures=[ProviderError("腾讯云 返回 HTTP 500", retryable=True)])
    wav = make_wav(1.2)

    result = run(engine.service.transcribe_short(data=wav, filename="a.wav"))

    assert result["provider"] == "tencent-acc3", "前两家超时/5xx 后必须自动切到第三家"
    assert result["text"] == "transcript-from-tencent-acc3"
    for name in ("tencent-acc1", "tencent-acc2", "tencent-acc3"):
        assert FAKES[name].calls == 1
    attempts = result["attempts"]
    assert [a["provider"] for a in attempts] == ["tencent-acc1", "tencent-acc2", "tencent-acc3"]
    assert attempts[0]["error_code"] == str(ErrorCode.PROVIDER_TIMEOUT)
    assert "超时" in attempts[0]["reason"]
    assert attempts[1]["error_code"] == str(ErrorCode.PROVIDER_ERROR)
    assert attempts[2]["succeeded"] is True


def test_all_providers_fail_returns_provider_unavailable(tmp_path):
    engine = _three_accounts(tmp_path)
    behavior("tencent-acc1", failures=[ProviderTimeout("超时")])
    behavior("tencent-acc2", failures=[ProviderError("腾讯云触发限流（HTTP 429）", retryable=True)])
    behavior("tencent-acc3", failures=[ProviderError("腾讯云返回 HTTP 503", retryable=True)])
    wav = make_wav(1.0)

    async def scenario():
        with pytest.raises(ProviderUnavailable) as excinfo:
            await engine.service.transcribe_short(data=wav, filename="a.wav")
        return excinfo.value

    error = run(scenario())
    assert error.code == ErrorCode.PROVIDER_UNAVAILABLE
    assert error.status_code == 503
    assert "全部调用失败" in error.message
    attempts = error.details["attempts"]
    assert [a["provider"] for a in attempts] == ["tencent-acc1", "tencent-acc2", "tencent-acc3"]
    assert all(a["succeeded"] is False for a in attempts)
    for name in ("tencent-acc1", "tencent-acc2", "tencent-acc3"):
        assert FAKES[name].calls == 1
    body = error.to_dict()["error"]
    assert body["code"] == "PROVIDER_UNAVAILABLE"
    assert body["message"]


def test_non_retryable_error_stops_failover_immediately(tmp_path):
    """音频格式非法这类错误换账号也没用 → 直接失败，不去烧下一家的额度。"""
    engine = _three_accounts(tmp_path)
    behavior(
        "tencent-acc1",
        failures=[ProviderError("腾讯云参数/音频错误（不可 failover）", retryable=False, code=ErrorCode.BAD_REQUEST)],
    )
    wav = make_wav(1.0)

    async def scenario():
        with pytest.raises(ProviderError) as excinfo:
            await engine.service.transcribe_short(data=wav, filename="a.wav")
        return excinfo.value

    error = run(scenario())
    assert error.retryable is False
    assert error.code == ErrorCode.BAD_REQUEST
    assert FAKES["tencent-acc2"].calls == 0
    assert FAKES["tencent-acc3"].calls == 0
    assert error.details["attempts"][0]["provider"] == "tencent-acc1"


def test_failed_calls_do_not_consume_quota(tmp_path):
    """失败的调用必须释放预占额度：否则一次故障就能把当月额度「吃掉」。"""
    engine = _three_accounts(tmp_path)
    behavior("tencent-acc1", failures=[ProviderError("HTTP 500", retryable=True)])
    wav = make_wav(1.0)

    run(engine.service.transcribe_short(data=wav, filename="a.wav"))

    report = engine.service.usage_report()
    providers = {p["name"]: p for p in report["providers"]}
    assert providers["tencent-acc1"]["quotas"]["short"]["used"] == 0
    assert providers["tencent-acc1"]["quotas"]["short"]["inflight"] == 0
    assert providers["tencent-acc2"]["quotas"]["short"]["used"] == 1
    assert providers["tencent-acc3"]["quotas"]["short"]["used"] == 0


# --------------------------------------------------------------------------- #
# 腾讯错误码 → 网关错误模型 的映射（纯函数级，不触网）
# --------------------------------------------------------------------------- #
class _FakeSDKError(Exception):
    """模拟 tencentcloud SDK 的 TencentCloudSDKException（有 .code/.message）。"""

    def __init__(self, code: str = "", message: str = "") -> None:
        self.code = code
        self.message = message
        super().__init__(f"{code}: {message}")


@pytest.fixture()
def tencent_provider(tmp_path) -> TencentProvider:
    cfg = write_config(
        tmp_path / "providers.yaml",
        providers=[tenant_provider("tencent-acc1", capabilities=SHORT_ONLY, quota=BIG_SHORT)],
    )
    spec = parse_specs(cfg)[0]
    return TencentProvider(spec, GatewaySettings())


@pytest.mark.parametrize(
    "code,message,expect_type,expect_retryable",
    [
        ("FailedOperation.NoFreeAmount", "resource pack exhausted", RemoteQuotaExhausted, True),
        ("FailedOperation.UserHasNoFreeAmount", "no free amount", RemoteQuotaExhausted, True),
        ("RequestLimitExceeded", "too many requests", ProviderError, True),
        ("InternalError", "returned HTTP status code 500", ProviderError, True),
        ("InternalError", "HTTP 503 service unavailable", ProviderError, True),
        ("InvalidParameter", "audio format not supported", ProviderError, False),
        ("FailedOperation.AudioTooLong", "audio too long", ProviderError, False),
        ("SomethingNew", "unknown failure", ProviderError, True),
    ],
)
def test_tencent_error_mapping(tencent_provider, code, message, expect_type, expect_retryable):
    mapped = tencent_provider._map_exception(_FakeSDKError(code, message), "SentenceRecognition")
    assert isinstance(mapped, expect_type)
    assert mapped.retryable is expect_retryable
    assert mapped.details["action"] == "SentenceRecognition"
    if code:
        assert mapped.details["remote_code"] == code


def test_tencent_short_never_sends_unsupported_input_sample_rate(tencent_provider, monkeypatch):
    """腾讯 InputSampleRate 只支持 8000 且仅对 pcm 生效；wav 16k 绝不能传 16000。"""
    captured: list[object] = []

    async def fake_call(_self, request, _action, **_kwargs):
        captured.append(request)

        class _Resp:
            Result = "你好"
            AudioDuration = 1000
            RequestId = "req-1"

        return _Resp()

    monkeypatch.setattr(TencentProvider, "_call", fake_call)

    run(tencent_provider.transcribe_short(
        AudioInput(data=b"wav-bytes", format="wav", sample_rate=16000, channels=1, duration_seconds=1.0)
    ))
    assert getattr(captured[0], "InputSampleRate", None) in (None, 0)

    run(tencent_provider.transcribe_short(
        AudioInput(data=b"pcm-bytes", format="pcm", sample_rate=8000, channels=1, duration_seconds=1.0)
    ))
    assert getattr(captured[1], "InputSampleRate", None) == 8000


def test_tencent_429_is_mapped_to_retryable(tencent_provider):
    mapped = tencent_provider._map_exception(_FakeSDKError("RequestLimitExceeded", "429"), "CreateRecTask")
    assert mapped.retryable is True
    assert "429" in mapped.message or "限流" in mapped.message
