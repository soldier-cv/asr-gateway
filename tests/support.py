"""测试支撑：配置渲染、假适配器、WAV 生成、引擎装配。

设计原则
--------
1. **绝不接触真实厂商接口**：所有 provider 都由 ``FakeProvider`` 代替
   （通过替换 ``asr_gateway.providers.BUILDERS`` 实现，走的是真实注册表代码路径）；
2. **不引入额外依赖**：环境里没有 ``pytest-asyncio``，异步用例统一在同步测试里
   用 ``asyncio.run(...)`` 驱动，一个用例一个事件循环；
3. 配置一律写进 ``tmp_path``，数据库也是临时文件，不污染仓库。
"""

from __future__ import annotations

import asyncio
import io
import os
import wave
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterable

from asr_gateway import providers as providers_pkg
from asr_gateway.audio import pcm_duration_seconds
from asr_gateway.config import ProviderSpec, Settings, parse_config
from asr_gateway.engine import Engine
from asr_gateway.errors import ProviderError
from asr_gateway.providers.base import (
    ASRProvider,
    AudioInput,
    StreamConfig,
    StreamEvent,
    StreamEventType,
    StreamSession,
    TranscriptResult,
)

# 假的腾讯云密钥（仅测试用；绝不发往任何网络端点）
FAKE_ENV: dict[str, str] = {
    "TENCENT_SECRET_ID": "AKIDtestonly0000000000000000000000",
    "TENCENT_SECRET_KEY": "testonly-secret-key-0000000000",
    "TENCENT_APP_ID": "1300000000",
    "TENCENT_2_SECRET_ID": "AKIDtestonly1111111111111111111111",
    "TENCENT_2_SECRET_KEY": "testonly-secret-key-1111111111",
    "TENCENT_2_APP_ID": "1300000001",
}

TEST_API_KEY = "asrk_test_only_key_for_pytest"
TEST_ADMIN_USER = "testadmin"
TEST_ADMIN_PASSWORD = "test-pass-123"


def configure_test_admin(monkeypatch) -> None:
    """让被测应用启动时就有一个测试管理员（管理面没有静态令牌后门）。

    用例若已显式设置管理员（如首启/env bootstrap 用例）则不覆盖。
    """
    import os

    if not os.environ.get("ADMIN_USERNAME"):
        monkeypatch.setenv("ADMIN_USERNAME", TEST_ADMIN_USER)
    if not os.environ.get("ADMIN_PASSWORD"):
        monkeypatch.setenv("ADMIN_PASSWORD", TEST_ADMIN_PASSWORD)


def admin_cookies(client) -> dict[str, str]:
    """登录测试管理员并返回会话 Cookie，供请求显式传入 cookies=。

    取完就清掉 client 自带的 Cookie：后续「匿名/数据面」断言才能保持无认证状态，
    避免 TestClient 自动带上会话导致 401/403 断言假失败。
    """
    resp = client.post(
        "/admin/api/login",
        json={"username": TEST_ADMIN_USER, "password": TEST_ADMIN_PASSWORD},
    )
    assert resp.status_code == 200, resp.text
    cookies = dict(client.cookies)
    client.cookies.clear()
    return cookies


# --------------------------------------------------------------------------- #
# providers.yaml 渲染（环境无 PyYAML 时也要产出 yamlmini 能解析的文本）
# --------------------------------------------------------------------------- #
def _scalar(value: Any) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    if value is None:
        return "null"
    if isinstance(value, (int, float)):
        return str(value)
    text = str(value)
    if text == "" or any(ch in text for ch in (":", "#", ",", "[", "]", "{", "}")) or text[0] in "-?&*!|>%@`":
        return '"' + text.replace('"', '\\"') + '"'
    return text


def _inline(value: Any) -> str:
    if isinstance(value, dict):
        return "{" + ", ".join(f"{k}: {_inline(v)}" for k, v in value.items()) + "}"
    if isinstance(value, (list, tuple)):
        return "[" + ", ".join(_inline(v) for v in value) + "]"
    return _scalar(value)


def _is_block(value: Any) -> bool:
    return isinstance(value, (dict, list, tuple)) and bool(value)


def _render(node: Any, indent: int) -> list[str]:
    pad = " " * indent
    lines: list[str] = []
    if isinstance(node, dict):
        for key, value in node.items():
            if _is_block(value):
                lines.append(f"{pad}{key}:")
                lines.extend(_render(value, indent + 2))
            else:
                lines.append(f"{pad}{key}: {_inline(value)}")
        return lines
    if isinstance(node, (list, tuple)):
        for item in node:
            if isinstance(item, dict):
                pairs = list(item.items())
                first_key, first_value = pairs[0]
                if _is_block(first_value):
                    lines.append(f"{pad}- {first_key}:")
                    lines.extend(_render(first_value, indent + 4))
                else:
                    lines.append(f"{pad}- {first_key}: {_inline(first_value)}")
                for key, value in pairs[1:]:
                    if _is_block(value):
                        lines.append(f"{pad}  {key}:")
                        lines.extend(_render(value, indent + 4))
                    else:
                        lines.append(f"{pad}  {key}: {_inline(value)}")
            else:
                lines.append(f"{pad}- {_inline(item)}")
        return lines
    raise TypeError(f"无法渲染的 YAML 节点：{node!r}")


def render_config(*, providers: list[dict[str, Any]], settings: dict[str, Any] | None = None) -> str:
    doc: dict[str, Any] = {"settings": settings or {}, "providers": providers}
    header = (
        "# 由 tests/support.py 生成的临时配置（请勿手工维护）\n"
        "# 热重载按 mtime 检测，改本文件即可让网关换路由。\n"
    )
    return header + "\n".join(_render(doc, 0)) + "\n"


def tenant_provider(
    name: str,
    *,
    priority: int = 10,
    weight: float = 1.0,
    capabilities: Iterable[str] = ("short", "file", "stream"),
    quota: dict[str, Any] | None = None,
    secrets: Any = None,
    enabled: bool = True,
    provider_type: str = "tencent",
    options: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """构造一条账号池成员配置（默认：一个腾讯云账号，三个能力，5k 次 + 5 小时额度）。"""
    caps = list(capabilities)
    quota = quota or {
        "short": {"monthly": 5000, "unit": "count"},
        "stream": {"monthly": 5, "unit": "hour"},
        "file": {"monthly": 5, "unit": "hour"},
    }
    spec: dict[str, Any] = {
        "name": name,
        "type": provider_type,
        "enabled": enabled,
        "priority": priority,
        "weight": weight,
        "capabilities": caps,
        "quota": quota,
    }
    if secrets is None:
        secrets = "env"  # 默认用测试密钥生成页面直填形式
    if secrets:
        if isinstance(secrets, str):
            # 旧用例里的 env / env:TENCENT_2 写法统一转成页面直填的密钥对象。
            prefix = "TENCENT_2" if "TENCENT_2" in secrets else "TENCENT"
            if provider_type == "baidu":
                prefix = "BAIDU"
            spec["secrets"] = {
                k: FAKE_ENV.get(f"{prefix}_{k}", "")
                for k in ("SECRET_ID", "SECRET_KEY", "APP_ID", "API_KEY")
                if FAKE_ENV.get(f"{prefix}_{k}")
            }
        else:
            spec["secrets"] = secrets
    if options:
        spec["options"] = options
    return spec


def write_config(path: Path, *, providers: list[dict[str, Any]], settings: dict[str, Any] | None = None) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(render_config(providers=providers, settings=settings), encoding="utf-8")
    return path


# --------------------------------------------------------------------------- #
# 假适配器
# --------------------------------------------------------------------------- #
@dataclass
class FakeBehavior:
    """一个账号的「可编程行为」：返回文本 / 依次抛出的异常 / 人为延迟 / 调用计数。"""

    text: str = ""
    failures: list[BaseException] = field(default_factory=list)
    delay: float = 0.0
    calls: int = 0
    short_calls: int = 0
    file_calls: int = 0
    stream_calls: int = 0
    # 实时流脚本：每个元素是 StreamEvent；字符串会转成 segment 事件；Exception 会抛出
    stream_events: list[Any] = field(default_factory=list)
    stream_start_error: BaseException | None = None
    stream_final_text: str = ""
    last_audio: AudioInput | None = None
    # 假的远端对账值：biz -> 基准单位用量。缺省表示该业务不提供远端数据。
    remote_usage: dict[str, float | None] = field(default_factory=dict)
    # (entered, release) 两个 asyncio.Event。start() 会先 set entered，再等待 release。
    stream_start_gate: tuple[Any, Any] | None = None

    def next_failure(self) -> BaseException | None:
        return self.failures.pop(0) if self.failures else None


FAKES: dict[str, FakeBehavior] = {}


def behavior(name: str, **kwargs: Any) -> FakeBehavior:
    """注册/覆盖某个账号名对应的假行为。"""
    existing = FAKES.get(name)
    if existing is None:
        existing = FakeBehavior(text=f"transcript-from-{name}")
        FAKES[name] = existing
    for key, value in kwargs.items():
        setattr(existing, key, value)
    if not existing.text:
        existing.text = f"transcript-from-{name}"
    return existing


def reset_fakes() -> None:
    FAKES.clear()
    providers_pkg.BUILDERS["tencent"] = fake_builder
    providers_pkg.BUILDERS["local"] = fake_builder


class FakeProvider(ASRProvider):
    """行为可编程的假适配器（替代 TencentProvider / LocalProvider）。"""

    def __init__(self, spec: ProviderSpec, settings: Settings) -> None:
        super().__init__(spec)
        self.settings = settings
        self.behavior = behavior(spec.name)

    async def transcribe_short(self, audio: AudioInput) -> TranscriptResult:
        return await self._run("short", audio)

    async def transcribe_file(self, audio: AudioInput, *, timeout: float) -> TranscriptResult:
        return await self._run("file", audio)

    async def _run(self, biz: str, audio: AudioInput) -> TranscriptResult:
        self.behavior.calls += 1
        self.behavior.last_audio = audio
        setattr(self.behavior, f"{biz}_calls", getattr(self.behavior, f"{biz}_calls") + 1)
        if self.behavior.delay:
            await asyncio.sleep(self.behavior.delay)
        failure = self.behavior.next_failure()
        if failure is not None:
            raise failure
        return TranscriptResult(
            text=self.behavior.text,
            provider=self.name,
            provider_type=self.provider_type,
            duration_seconds=float(audio.duration_seconds or 1.0),
            request_id=f"req-{self.name}-{self.behavior.calls}",
            meta={"engine": "fake"},
        )

    def open_stream(self, config: StreamConfig) -> StreamSession:
        self.behavior.calls += 1
        self.behavior.stream_calls += 1
        return FakeStreamSession(self.name, self.behavior, config)

    async def fetch_remote_usage(
        self, biz: str, *, remote_biz: str, start_date: str, end_date: str
    ) -> float | None:
        if biz not in self.behavior.remote_usage:
            return None
        return self.behavior.remote_usage[biz]


def fake_builder(spec: ProviderSpec, settings: Settings) -> ASRProvider:
    return FakeProvider(spec, settings)


class FakeStreamSession(StreamSession):
    """可编程的实时识别会话：发送音频时按脚本吐事件，finish 时吐 final。"""

    def __init__(self, name: str, fake: FakeBehavior, config: StreamConfig) -> None:
        self.provider = name
        self._fake = fake
        self._config = config
        self._wake = asyncio.Event()
        self._events: list[StreamEvent] = []
        self._final_emitted = False
        self.finished = False
        self.closed = False
        self.started = False
        self.bytes_sent = 0

    async def start(self) -> None:
        if self._fake.stream_start_error is not None:
            raise self._fake.stream_start_error
        self.started = True
        gate = self._fake.stream_start_gate
        if gate is not None:
            entered, release = gate
            entered.set()
            waiter = release.wait
            # asyncio.Event 必须在服务端循环里等。threading.Event 用线程等，
            # 否则会卡住唯一的事件循环，第二条连接进不来。
            if asyncio.iscoroutinefunction(waiter):
                await waiter()
            else:
                await asyncio.to_thread(waiter, 8.0)
        self._wake.set()

    async def send_audio(self, chunk: bytes) -> None:
        self.bytes_sent += len(chunk)
        for item in self._fake.stream_events:
            self._events.append(item)
        self._fake.stream_events.clear()
        self._wake.set()

    async def receive(self) -> StreamEvent | None:
        while True:
            if self._events:
                return self._events.pop(0)
            if self.finished:
                if self._final_emitted:
                    return None
                self._final_emitted = True
                return StreamEvent(
                    type=StreamEventType.FINAL,
                    text=self._fake.stream_final_text or self._fake.text,
                    index=0,
                    finished=True,
                )
            try:
                await asyncio.wait_for(self._wake.wait(), timeout=5.0)
            except asyncio.TimeoutError:
                return None
            self._wake.clear()

    async def finish(self) -> None:
        self.finished = True
        self._wake.set()

    async def close(self) -> None:
        self.closed = True
        self._wake.set()

    @property
    def audio_seconds(self) -> float:
        return pcm_duration_seconds(
            self.bytes_sent,
            sample_rate=self._config.sample_rate,
            channels=self._config.channels,
            bits=self._config.bits,
        )


# --------------------------------------------------------------------------- #
# 假 WebSocket（服务层协议测试用，不启动 uvicorn）
# --------------------------------------------------------------------------- #
class FakeWebSocket:
    """最小化的 ``fastapi.WebSocket`` 替身：喂入帧、记录发给客户端的帧。"""

    def __init__(self, incoming: Iterable[dict[str, Any]]) -> None:
        self._incoming = list(incoming)
        self.sent: list[dict[str, Any]] = []
        self.closed = False
        self.close_code: int | None = None

    async def receive(self) -> dict[str, Any]:
        if self._incoming:
            return self._incoming.pop(0)
        return {"type": "websocket.disconnect"}

    async def send_json(self, payload: dict[str, Any]) -> None:
        self.sent.append(payload)

    async def close(self, code: int = 1000) -> None:
        self.closed = True
        self.close_code = code

    def texts(self) -> list[str]:
        return [m.get("text", "") for m in self.sent if m.get("type") in ("partial", "segment", "final")]


# --------------------------------------------------------------------------- #
# 音频
# --------------------------------------------------------------------------- #
def make_wav(seconds: float, *, sample_rate: int = 16000, channels: int = 1, freq: int = 440) -> bytes:
    """生成指定时长的合法 WAV（静音 + 弱正弦），用于时长护栏测试。"""
    import math
    import struct

    frames = int(seconds * sample_rate)
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(channels)
        wf.setsampwidth(2)
        wf.setframerate(sample_rate)
        payload = bytearray()
        for i in range(frames):
            value = int(2000 * math.sin(2 * math.pi * freq * i / sample_rate))
            payload += struct.pack("<h", value) * channels
        wf.writeframes(bytes(payload))
    return buf.getvalue()


# --------------------------------------------------------------------------- #
# 引擎装配
# --------------------------------------------------------------------------- #
def build_engine(
    tmp_path: Path,
    *,
    providers: list[dict[str, Any]],
    settings: dict[str, Any] | None = None,
    env: dict[str, str] | None = None,
    config_name: str = "providers.yaml",
    secrets_dir: Path | None = None,
) -> Engine:
    """按临时配置装配一个完整 Engine（假适配器 + 临时 sqlite）。"""
    settings = dict(settings or {})
    settings.setdefault("reconcile", {"enabled": False, "interval_hours": 24})
    cfg = write_config(tmp_path / config_name, providers=providers, settings=settings)
    return Engine(
        config_path=cfg,
        db_path=tmp_path / f"{cfg.stem}-usage.db",
        env=dict(FAKE_ENV if env is None else env),
        secrets_dir=secrets_dir,
    )


def parse_specs(config_path: Path, *, env: dict[str, str] | None = None) -> list[ProviderSpec]:
    """直接解析配置，拿到 ProviderSpec 列表（用于适配器单元测试）。"""
    pool = parse_config(
        config_path.read_text(encoding="utf-8"),
        source_path=config_path,
        env=dict(FAKE_ENV if env is None else env),
    )
    return list(pool.providers)


def provider_error(message: str = "boom", *, retryable: bool = True, code: str | None = None) -> ProviderError:
    kwargs: dict[str, Any] = {"retryable": retryable}
    if code:
        kwargs["code"] = code
    return ProviderError(message, **kwargs)


def run(coro: Any) -> Any:
    """在同步测试里跑一个协程（环境未安装 pytest-asyncio）。"""
    return asyncio.run(coro)


# --------------------------------------------------------------------------- #
# 进程级单例快照：os.environ 与腾讯 SDK 代理状态
# --------------------------------------------------------------------------- #
# 在本模块导入时立刻抓住「出厂」实现。此时还没有任何用例调用
# install_sdk_direct_connect()，ProxyConnection.__init__ / _get_proxy_from_env
# 仍是 SDK 源码里的函数对象。
# tencentcloud-sdk-python >=3.1.232 删除了 ``_get_proxy_from_env``。用哨兵表示「该属性不存在」，
# 恢复时要把后来被加上的属性删掉，而不是写成 None。
SDK_GET_PROXY_MISSING = object()


def snapshot_sdk_proxy_state() -> dict[str, Any]:
    """抓住腾讯 SDK 代理相关的三个进程级单例（函数对象 + 补丁旗标）。"""
    from tencentcloud.common.http import request as sdk_request

    from asr_gateway import net

    return {
        "get_proxy": getattr(sdk_request, "_get_proxy_from_env", SDK_GET_PROXY_MISSING),
        "init": sdk_request.ProxyConnection.__init__,
        "patched": net._sdk_patch_applied,
    }


# 导入期快照 = 未打补丁的出厂状态。用例之间禁止共享这份被改写后的单例。
SDK_PROXY_PRISTINE: dict[str, Any] = snapshot_sdk_proxy_state()


def restore_sdk_proxy_state(snap: dict[str, Any]) -> None:
    """把 SDK 代理单例设回某次快照。必须三个字段一起恢复，否则会留下半套补丁。"""
    from tencentcloud.common.http import request as sdk_request

    from asr_gateway import net

    if snap["get_proxy"] is SDK_GET_PROXY_MISSING:
        if hasattr(sdk_request, "_get_proxy_from_env"):
            delattr(sdk_request, "_get_proxy_from_env")
    else:
        sdk_request._get_proxy_from_env = snap["get_proxy"]
    sdk_request.ProxyConnection.__init__ = snap["init"]
    net._sdk_patch_applied = bool(snap["patched"])


def force_sdk_proxy_pristine() -> None:
    """回到导入期的未打补丁实现，供「对照组：未打补丁时 SDK 会读代理」使用。"""
    restore_sdk_proxy_state(SDK_PROXY_PRISTINE)


def restore_environ(saved: dict[str, str]) -> None:
    """整表恢复 os.environ。

    不能只靠 pytest 的 monkeypatch：``load_dotenv`` 会直接写 ``os.environ``，
    monkeypatch 看不到这些新增键，下一个用例会继承它们。
    """
    os.environ.clear()
    os.environ.update(saved)
