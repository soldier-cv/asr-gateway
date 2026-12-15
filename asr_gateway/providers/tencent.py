"""腾讯云 ASR 适配器（一句话识别 / 录音文件识别 / 实时语音识别 WS）。

依据文档
--------
* 一句话识别 SentenceRecognition:      https://cloud.tencent.com/document/api/1093/35646
* 录音文件识别 CreateRecTask:           https://cloud.tencent.com/document/api/1093/37823
* 录音文件识别查询 DescribeTaskStatus:  https://cloud.tencent.com/document/api/1093/37822
* 实时语音识别（WebSocket）:            https://cloud.tencent.com/document/api/1093/48982
* 用量查询 GetUsageByDate:              https://cloud.tencent.com/document/api/1093/73640

三条硬纪律
----------
1. 全部 HTTP API 走**官方 SDK** ``tencentcloud-sdk-python``（禁止手写 TC3-HMAC-SHA256 签名）；
2. 所有客户端都由 ``asr_gateway.net`` 创建，强制 ``trust_env=False`` / ``proxy=None``，
   即「国内直连、严禁走代理」（原因见 net.py 顶部注释：腾讯错误码 6001 会因境外出口直接拒绝）；
3. WS 实时识别官方文档要求 HMAC-SHA1 签名（不是 TC3），SDK 不覆盖 WS 场景，故此处按文档实现。
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import json
import logging
import secrets
import time
import uuid
from typing import Any

from .. import net
from ..uploads import audio_worker
from ..audio import pcm_duration_seconds
from ..config import ProviderSpec, Settings
from ..errors import (
    ErrorCode,
    ProviderError,
    ProviderTimeout,
    RemoteQuotaExhausted,
)
from .base import (
    ASRProvider,
    AudioInput,
    Segment,
    StreamConfig,
    StreamEvent,
    StreamEventType,
    StreamSession,
    TranscriptResult,
)

logger = logging.getLogger(__name__)

_WS_VOICE_FORMAT: dict[str, int] = {
    "pcm": 1,
    "speex": 4,
    "silk": 6,
    "mp3": 8,
    "opus": 10,
    "wav": 12,
    "m4a": 14,
    "aac": 16,
}

# 腾讯云 ASR 错误码分类（按 code/message 关键字匹配；腾讯会新增码值，用子串匹配更抗变化）
_QUOTA_HINTS = (
    "nofreeamount",
    "userhasnofree",
    "resourcepackexhausted",
    "resourcesrunout",
    "inarrears",
    "serviceisolate",  # 服务被停用（未开通/欠费）
    "freeresource",
    "quotaexhausted",
)
_NOT_RETRYABLE_HINTS = (
    "invalidparameter",
    "missingparameter",
    "unsupportedoperation",
    "failedoperation.errorrecognize",  # 音频本身识别不了（静音/格式坏）
    "audioformat",
    "failedoperation.audiotoolong",
)


def build_asr_client(*, secret_id: str, secret_key: str, region: str, timeout: float) -> Any:
    """构造腾讯云 ASR SDK 客户端。

    单独抽成函数是为了测试可以整体打桩（测试绝不接触真实腾讯接口，不产生真实费用）。
    """
    net.install_sdk_direct_connect()  # 幂等：确保 SDK 层禁用环境变量代理
    from tencentcloud.asr.v20190614 import asr_client
    from tencentcloud.common import credential
    from tencentcloud.common.profile.client_profile import ClientProfile
    from tencentcloud.common.profile.http_profile import HttpProfile

    cred = credential.Credential(secret_id, secret_key)
    http_profile = HttpProfile(
        endpoint=net.TENCENT_API_ENDPOINT,
        reqTimeout=int(max(5, timeout)),
        protocol="https",
        proxy=None,  # 直连（配合 net.install_sdk_direct_connect 的双保险）
    )
    client_profile = ClientProfile(httpProfile=http_profile)
    return asr_client.AsrClient(cred, region, client_profile)


def _encode_audio(data: bytes) -> str:
    return base64.b64encode(data).decode("ascii")


class TencentProvider(ASRProvider):
    """一个腾讯云账号（= 一个额度池成员）。"""

    def __init__(self, spec: ProviderSpec, settings: Settings) -> None:
        super().__init__(spec)
        net.install_sdk_direct_connect()
        self.settings = settings
        self.secret_id = spec.secrets.get("SECRET_ID", "")
        self.secret_key = spec.secrets.get("SECRET_KEY", "")
        self.app_id = spec.secrets.get("APP_ID", "")
        self.region = str(spec.option("region", "ap-guangzhou"))
        self.engine_short = str(spec.option("engine_short", "16k_zh"))
        self.engine_file = str(spec.option("engine_file", "16k_zh"))
        self.engine_stream = str(spec.option("engine_stream", "16k_zh"))
        self.sub_service_type = int(spec.option("sub_service_type", 2))
        self.usage_duration_unit = str(spec.option("usage_duration_unit", "second")).lower()
        self._client: Any | None = None

    # ------------------------------------------------------------------ #
    # SDK 调用
    # ------------------------------------------------------------------ #
    def _get_client(self) -> Any:
        if self._client is None:
            self._client = build_asr_client(
                secret_id=self.secret_id,
                secret_key=self.secret_key,
                region=self.region,
                timeout=self.settings.request_timeout_seconds,
            )
        return self._client

    async def _call(self, request: Any, action: str, *, timeout: float | None = None) -> Any:
        """在线程池里跑同步 SDK 调用，并把异常翻译成网关错误模型。"""
        client = self._get_client()
        timeout = timeout or self.settings.request_timeout_seconds
        try:
            return await asyncio.wait_for(audio_worker(getattr(client, action), request), timeout)
        except asyncio.TimeoutError as exc:
            raise ProviderTimeout(
                f"腾讯云 {action} 调用超时（>{timeout:.0f}s）",
                provider=self.name,
                provider_type=self.provider_type,
            ) from exc
        except Exception as exc:  # noqa: BLE001 - 统一翻译 SDK 异常
            mapped = self._map_exception(exc, action)
            if mapped is not None:
                raise mapped from exc
            raise

    def _map_exception(self, exc: Exception, action: str) -> ProviderError | None:
        code = str(getattr(exc, "code", "") or "")
        message = str(getattr(exc, "message", "") or exc)
        haystack = f"{code} {message}".lower()
        details = {"action": action}
        if code:
            details["remote_code"] = code
        if any(h in haystack for h in _QUOTA_HINTS):
            return RemoteQuotaExhausted(
                f"腾讯云 {action} 返回额度/欠费类错误：{code + ' ' if code else ''}{message}",
                provider=self.name,
                provider_type=self.provider_type,
                remote_code=code or None,
                details=details,
            )
        if any(h in haystack for h in _NOT_RETRYABLE_HINTS):
            return ProviderError(
                f"腾讯云 {action} 参数/音频错误（不可 failover）：{code + ' ' if code else ''}{message}",
                provider=self.name,
                provider_type=self.provider_type,
                retryable=False,
                code=ErrorCode.PROVIDER_ERROR,
                remote_code=code or None,
                details=details,
            )
        # 网络错误、限流、5xx、未知错误 → 一律可 failover（换账号/换厂商还有机会）
        status = _extract_http_status(code, message)
        if status == 429:
            return ProviderError(
                f"腾讯云 {action} 触发限流（HTTP 429），自动切下一家账号",
                provider=self.name,
                provider_type=self.provider_type,
                retryable=True,
                code=ErrorCode.PROVIDER_ERROR,
                remote_code=code or None,
                details=details,
            )
        if status is not None and 500 <= status < 600:
            return ProviderError(
                f"腾讯云 {action} 返回 HTTP {status}，自动切下一家账号",
                provider=self.name,
                provider_type=self.provider_type,
                retryable=True,
                code=ErrorCode.PROVIDER_ERROR,
                remote_code=code or None,
                details=details,
            )
        return ProviderError(
            f"腾讯云 {action} 调用失败：{code + ' ' if code else ''}{message}",
            provider=self.name,
            provider_type=self.provider_type,
            retryable=True,
            code=ErrorCode.PROVIDER_ERROR,
            remote_code=code or None,
            details=details,
        )

    # ------------------------------------------------------------------ #
    # short：一句话识别
    # ------------------------------------------------------------------ #
    async def transcribe_short(self, audio: AudioInput) -> TranscriptResult:
        from tencentcloud.asr.v20190614 import models

        data = audio.require_data()
        payload = {
            "ProjectId": 0,
            "SubServiceType": self.sub_service_type,
            "EngSerViceType": self.engine_short,
            "SourceType": 1,  # 1=音频数据直传（base64）
            "VoiceFormat": audio.format or "wav",
            "DataLen": len(data),
        }
        # 腾讯云官方：InputSampleRate 仅支持 8000，且仅适用于 pcm 格式
        # （wav 等非 PCM 音频传它会被 InvalidParameter 拒绝）。
        # 不传时厂商按引擎采样率处理，16k_zh + 16k wav 正是默认组合。
        if (
            str(audio.format or "").lower() == "pcm"
            and audio.sample_rate
            and int(audio.sample_rate) == 8000
        ):
            payload["InputSampleRate"] = 8000
        req = models.SentenceRecognitionRequest()
        req.from_json_string(json.dumps(payload))
        req.Data = await audio_worker(_encode_audio, data)
        resp = await self._call(req, "SentenceRecognition")
        text = str(getattr(resp, "Result", "") or "")
        audio_ms = getattr(resp, "AudioDuration", None)
        duration = float(audio_ms) / 1000.0 if audio_ms else float(audio.duration_seconds or 0.0)
        return TranscriptResult(
            text=text,
            provider=self.name,
            provider_type=self.provider_type,
            duration_seconds=duration,
            request_id=getattr(resp, "RequestId", None),
            meta={"engine": self.engine_short, "format": audio.format},
        )

    # ------------------------------------------------------------------ #
    # file：录音文件识别（CreateRecTask + 轮询 DescribeTaskStatus）
    # ------------------------------------------------------------------ #
    async def transcribe_file(self, audio: AudioInput, *, timeout: float) -> TranscriptResult:
        from tencentcloud.asr.v20190614 import models

        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout

        def remaining() -> float:
            left = deadline - loop.time()
            if left <= 0:
                raise TimeoutError
            return min(left, self.settings.request_timeout_seconds)

        async def create() -> int:
            # 不把大段 Base64 再做 JSON 序列化/反序列化，也不在轮询阶段持有它。
            req = models.CreateRecTaskRequest()
            req.EngineModelType = self.engine_file
            req.ChannelNum = max(1, int(audio.channels or 1))
            req.ResTextFormat = 1 if audio.url else 0
            req.SourceType = 0 if audio.url else 1
            if audio.url:
                req.Url = audio.url
            else:
                data = audio.require_data()
                req.DataLen = len(data)
                req.Data = await audio_worker(_encode_audio, data)
            resp = await self._call(req, "CreateRecTask", timeout=remaining())
            task_id = getattr(getattr(resp, "Data", None), "TaskId", None)
            if task_id is None:
                raise ProviderError(
                    "腾讯云 CreateRecTask 未返回 TaskId",
                    provider=self.name, provider_type=self.provider_type, retryable=True,
                )
            return int(task_id)

        poll_interval = max(0.05, float(self.settings.file_poll_interval_seconds))
        status_payload: dict[str, Any] = {}
        try:
            async with asyncio.timeout_at(deadline):
                remaining()
                task_id = await create()
                status_payload["task_id"] = task_id
                while True:
                    req = models.DescribeTaskStatusRequest()
                    req.TaskId = task_id
                    resp = await self._call(req, "DescribeTaskStatus", timeout=remaining())
                    remaining()  # 即使 SDK 迟到返回成功，也不能越过总预算。
                    data_obj = getattr(resp, "Data", None)
                    status = int(getattr(data_obj, "Status", 0) or 0)
                    if status == 2:
                        return self._build_file_result(data_obj, audio, task_id)
                    if status == 3:
                        raise ProviderError(
                            f"腾讯云录音文件识别失败：{getattr(data_obj, 'ErrorMsg', '') or '未知原因'}",
                            provider=self.name, provider_type=self.provider_type, retryable=True,
                            details={"task_id": task_id},
                        )
                    status_payload["status"] = status
                    await asyncio.sleep(min(poll_interval, deadline - loop.time()))
        except TimeoutError as exc:
            raise ProviderTimeout(
                f"腾讯云录音文件识别等待超时（>{timeout:g}s）",
                provider=self.name, provider_type=self.provider_type, details=status_payload,
            ) from exc

    def _build_file_result(self, data_obj: Any, audio: AudioInput, task_id: Any) -> TranscriptResult:
        segments: list[Segment] = []
        detail = getattr(data_obj, "ResultDetail", None) or []
        for i, item in enumerate(detail):
            segments.append(
                Segment(
                    index=i,
                    text=str(getattr(item, "FinalSentence", "") or ""),
                    start_ms=int(getattr(item, "StartMs", 0) or 0),
                    end_ms=int(getattr(item, "EndMs", 0) or 0),
                )
            )
        duration = float(getattr(data_obj, "AudioDuration", 0) or 0) / 1000.0
        if not duration and segments and segments[-1].end_ms:
            duration = (segments[-1].end_ms or 0) / 1000.0
        if not duration:
            duration = float(audio.duration_seconds or 0.0)
        text = str(getattr(data_obj, "Result", "") or "")
        if not text and segments:
            text = "".join(s.text for s in segments)
        return TranscriptResult(
            text=text,
            provider=self.name,
            provider_type=self.provider_type,
            duration_seconds=duration,
            request_id=str(task_id),
            segments=segments,
            meta={"engine": self.engine_file, "task_id": int(task_id)},
        )

    # ------------------------------------------------------------------ #
    # stream：实时语音识别（WS 转发代理）
    # ------------------------------------------------------------------ #
    def build_ws_url(self, config: StreamConfig) -> str:
        """按官方文档生成握手 URL（含 HMAC-SHA1 签名）。

        文档依据（https://cloud.tencent.com/document/api/1093/48982）：
          1) 除 signature 外所有参数按字典序排序，拼成
             ``asr.cloud.tencent.com/asr/v2/<appid>?k1=v1&k2=v2...`` 作为签名原文；
          2) signature = Base64Encode(HmacSha1(SecretKey, 签名原文))；
          3) signature 必须 urlencode 后拼进最终 URL。
        """
        if not self.app_id:
            raise ProviderError(
                "实时语音识别需要 APP_ID（腾讯云账号中心的 APPID），请在账号密钥文件里配置 APP_ID",
                provider=self.name,
                provider_type=self.provider_type,
                retryable=False,
                code=ErrorCode.CONFIG_ERROR,
            )
        voice_format = _WS_VOICE_FORMAT.get(config.audio_format.lower())
        if voice_format is None:
            raise ProviderError(
                f"实时识别不支持音频格式 {config.audio_format!r}（支持 pcm/wav/mp3/opus/speex/silk/m4a/aac）",
                provider=self.name,
                provider_type=self.provider_type,
                retryable=False,
                code=ErrorCode.BAD_REQUEST,
            )
        now = int(time.time())
        params: dict[str, Any] = {
            "engine_model_type": self.engine_stream,
            "expired": now + 86400,
            "nonce": secrets.randbelow(10**10),
            "secretid": self.secret_id,
            "timestamp": now,
            "voice_format": voice_format,
            "voice_id": uuid.uuid4().hex,
            "needvad": 1,
            "filter_dirty": 0,
            "filter_modal": 0,
            "filter_punc": 0,
            "convert_num_mode": 1,
            "word_info": 0,
        }
        if (
            int(config.sample_rate) == 8000
            and self.engine_stream.startswith("16k")
            and str(config.audio_format).lower() == "pcm"
        ):
            # 官方文档：input_sample_rate 仅适用于 PCM 格式音频，非 PCM 传了会被忽略/报错。
            params["input_sample_rate"] = 8000
        sign_str = f"{net.TENCENT_WS_HOST}/asr/v2/{self.app_id}?" + "&".join(
            f"{k}={params[k]}" for k in sorted(params)
        )
        digest = hmac.new(self.secret_key.encode("utf-8"), sign_str.encode("utf-8"), hashlib.sha1).digest()
        params["signature"] = base64.b64encode(digest).decode("ascii")
        from urllib.parse import urlencode

        return f"wss://{net.TENCENT_WS_HOST}/asr/v2/{self.app_id}?" + urlencode(params)

    def open_stream(self, config: StreamConfig) -> StreamSession:
        return TencentStreamSession(self, config)

    # ------------------------------------------------------------------ #
    # 对账：GetUsageByDate
    # ------------------------------------------------------------------ #
    async def fetch_remote_usage(
        self, biz: str, *, remote_biz: str, start_date: str, end_date: str
    ) -> float | None:
        """GetUsageByDate 对账：返回远端统计用量（基准单位：count 或 second）。

        任务书要求 BizNameList=[asr_rt, asr_rec]：实时语音识别与录音文件识别。
        一句话识别（short，按次）在该接口中无对应统计项，只能靠本地计量。
        Duration 字段按秒处理（可用 options.usage_duration_unit=hour 覆盖）。
        查询区间是本月至今日（start_date=本月1日），与写入的月度校准口径一致。
        """
        from tencentcloud.asr.v20190614 import models

        if not remote_biz:
            return None
        req = models.GetUsageByDateRequest()
        req.from_json_string(
            json.dumps({"StartDate": start_date, "EndDate": end_date, "BizNameList": [remote_biz]})
        )
        resp = await self._call(req, "GetUsageByDate")
        info_list = getattr(getattr(resp, "Data", None), "UsageByDateInfoList", None) or []
        quota = self.spec.quota_for(biz)
        for info in info_list:
            if str(getattr(info, "BizName", "")) != remote_biz:
                continue
            if quota is not None and quota.unit == "count":
                return float(getattr(info, "Count", 0) or 0)
            raw = float(getattr(info, "Duration", 0) or 0)
            return raw if self.usage_duration_unit == "second" else raw * 3600.0
        return None

    async def probe(self) -> dict[str, Any]:
        """腾讯云账号配置自检（非计费）：校验核心密钥及 stream 所需的 APP_ID。"""
        base = await super().probe()
        if not base["ok"]:
            return base
        if "stream" in self.capabilities and not self.app_id:
            return {
                **base,
                "ok": False,
                "missing_secrets": ["APP_ID"],
                "detail": "已勾选实时流（stream）能力，但未配置 APP_ID",
            }
        return {**base, "detail": f"配置与密钥校验通过（地域 {self.region}，未发起计费调用）"}

    @staticmethod
    def _close_sdk_client(client: Any) -> None:
        """关闭腾讯 SDK 底层 requests.Session，避免热重载反复改配置累积连接。"""
        try:
            session = getattr(getattr(getattr(client, "request", None), "conn", None), "_session", None)
            if session is not None and callable(getattr(session, "close", None)):
                session.close()
        except Exception:  # noqa: BLE001 - 关闭失败不能影响主流程
            logger.debug("关闭腾讯 SDK 会话失败", exc_info=True)

    def close_sync(self) -> None:
        client, self._client = self._client, None
        if client is not None:
            self._close_sdk_client(client)

    async def aclose(self) -> None:
        client, self._client = self._client, None
        if client is not None:
            await asyncio.to_thread(self._close_sdk_client, client)


def _extract_http_status(code: str, message: str) -> int | None:
    """从 SDK 的 ClientError.HttpStatusCodeError / ClientNetworkError 里抠出 HTTP 状态码。"""
    import re

    for blob in (code, message):
        m = re.search(r"status(?:\s*code)?[:=\s]+(\d{3})", blob, re.IGNORECASE)
        if m:
            return int(m.group(1))
    for blob in (code, message):
        m = re.search(r"\bHTTP\s*(\d{3})\b", blob, re.IGNORECASE)
        if m:
            return int(m.group(1))
    if "requestlimitexceeded" in f"{code}{message}".lower():
        return 429
    return None


class TencentStreamSession(StreamSession):
    """腾讯实时语音识别 WS 会话（厂商协议 → 网关统一事件）。

    协议要点（文档 https://cloud.tencent.com/document/api/1093/48982）：
      * 握手成功后台返回 ``{"code":0,"message":"success",...}``，非 0 即失败；
      * 识别期间客户端持续发 binary 音频帧（建议 200ms/包，1:1 实时率，间隔不得超过 6 秒）；
      * 后台回 text 帧，``result.slice_type``：0=一段开始、1=非稳态、2=稳态；
        最终返回 ``final:1`` 表示全部结束；
      * 客户端发 ``{"type":"end"}`` 通知结束。
    """

    def __init__(self, provider: TencentProvider, config: StreamConfig) -> None:
        self.provider = provider.name
        self._provider = provider
        self._config = config
        self._cm: Any = None
        self._ws: Any = None
        self._closed = False
        self._final_sent = False
        self._texts: list[str] = []
        self._recv_timeout = max(15.0, float(provider.settings.stream_idle_timeout_seconds) * 2)
        self.bytes_sent = 0

    async def start(self) -> None:
        url = self._provider.build_ws_url(self._config)
        self._cm = net.tencent_ws_connect(url, max_size=8 * 1024 * 1024)
        try:
            self._ws = await self._cm.__aenter__()
            raw = await asyncio.wait_for(self._ws.recv(), timeout=self._recv_timeout)
            payload = json.loads(raw) if isinstance(raw, (str, bytes)) else {}
            code = int(payload.get("code", 0) or 0)
            if code != 0:
                raise self._ws_error(code, payload.get("message", ""))
        except ProviderError:
            await self.close()
            raise
        except asyncio.TimeoutError as exc:
            await self.close()
            raise ProviderTimeout(
                "腾讯云实时识别握手超时",
                provider=self.provider,
                provider_type="tencent",
            ) from exc
        except Exception as exc:  # noqa: BLE001
            await self.close()
            raise ProviderError(
                f"腾讯云实时识别连接失败：{exc}",
                provider=self.provider,
                provider_type="tencent",
                retryable=True,
            ) from exc

    @staticmethod
    def _ws_error(code: int, message: str) -> ProviderError:
        # 文档错误码表：4002 鉴权失败 / 4003 未开通 / 4004 资源包耗尽 / 4005 欠费 /
        # 4006 并发超限 / 5000-5002 机器负载 / 6001 境外调用（用了境外代理）
        kwargs: dict[str, Any] = {"provider_type": "tencent", "remote_code": str(code)}
        if code in (4004, 4005):
            return RemoteQuotaExhausted(f"腾讯云实时识别额度耗尽（{code}）：{message}", **kwargs)
        if code == 4003:
            # 官方文档：4003 = AppID 服务未开通，是永久配置问题，不是额度耗尽。
            # 误判成额度会触发本地高水位校准，把该账号额度假性打到上限。
            return ProviderError(
                f"腾讯云实时识别服务未开通（4003）：{message}",
                retryable=False, code=ErrorCode.CONFIG_ERROR, **kwargs
            )
        if code in (4006, 5000, 5001, 5002, 4009):
            return ProviderError(f"腾讯云实时识别暂时不可用（{code}）：{message}", retryable=True, **kwargs)
        if code == 6001:
            return ProviderError(
                f"腾讯云拒绝境外调用（6001）：{message}。请检查本机是否走了代理（网关已强制直连）",
                retryable=False,
                **kwargs,
            )
        return ProviderError(f"腾讯云实时识别错误（{code}）：{message}", retryable=True, **kwargs)

    async def send_audio(self, chunk: bytes) -> None:
        if self._ws is None or self._closed:
            return
        await self._ws.send(chunk)
        self.bytes_sent += len(chunk)

    async def receive(self) -> StreamEvent | None:
        if self._ws is None or self._closed or self._final_sent:
            return None
        try:
            raw = await asyncio.wait_for(self._ws.recv(), timeout=self._recv_timeout)
        except asyncio.TimeoutError:
            raise ProviderTimeout(
                "腾讯云实时识别长时间无响应（客户端是否停止发送音频？）",
                provider=self.provider,
                provider_type="tencent",
            ) from None
        except Exception as exc:  # noqa: BLE001 - 连接被关闭
            if self._final_sent:
                return None
            raise ProviderError(
                f"腾讯云实时识别连接异常：{exc}",
                provider=self.provider,
                provider_type="tencent",
                retryable=True,
            ) from exc
        payload = json.loads(raw) if isinstance(raw, (str, bytes)) else {}
        code = int(payload.get("code", 0) or 0)
        if code != 0:
            raise self._ws_error(code, payload.get("message", ""))
        result = payload.get("result") or {}
        if payload.get("final"):
            self._final_sent = True
            # 官方结束帧只有 code/final，不带 result；用已收到的稳态文本回填 FINAL.text。
            text = str(result.get("voice_text_str", "") or "") or "".join(self._texts)
            return StreamEvent(
                type=StreamEventType.FINAL,
                text=text,
                index=int(result.get("index", 0) or 0),
                finished=True,
            )
        if not result:
            return StreamEvent(type=StreamEventType.PARTIAL, text="", index=0)
        slice_type = int(result.get("slice_type", 1) or 1)
        text = str(result.get("voice_text_str", "") or "")
        if slice_type == 2 and text:
            self._texts.append(text)
        return StreamEvent(
            type=StreamEventType.SEGMENT if slice_type == 2 else StreamEventType.PARTIAL,
            text=text,
            index=int(result.get("index", 0) or 0),
            start_ms=int(result.get("start_time", 0) or 0),
            end_ms=int(result.get("end_time", 0) or 0),
        )

    async def finish(self) -> None:
        if self._ws is None or self._closed:
            return
        try:
            await self._ws.send(json.dumps({"type": "end"}))
        except Exception:  # noqa: BLE001 - 已经断开就算了
            pass

    async def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        if self._cm is not None:
            try:
                await self._cm.__aexit__(None, None, None)
            except Exception:  # noqa: BLE001
                pass
            self._cm = None
            self._ws = None

    @property
    def audio_seconds(self) -> float:
        """本次会话已发送音频的时长（用于计费计量）。"""
        return pcm_duration_seconds(
            self.bytes_sent,
            sample_rate=self._config.sample_rate,
            channels=self._config.channels,
            bits=self._config.bits,
        )
