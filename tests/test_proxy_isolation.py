"""对抗性场景 2：代理污染 —— 模拟 HTTP(S)_PROXY 存在，断言发往腾讯的客户端不带代理。

背景（TASK.md 硬约束）：本机全局有 ``HTTP_PROXY`` / ``HTTPS_PROXY``。httpx / websockets /
requests（腾讯 SDK 内部用它）默认都会读环境变量走代理，后果是：
* 音频与 SecretID 经第三方出口（合规问题）；
* 腾讯云实时识别直接拒绝境外调用（错误码 6001）；
* 故障表现为「ASR 偶发失败」，极难定位。

因此本用例在「代理环境变量确实存在」的前提下，从四个层次断言真实行为：
1. httpx 工厂：``trust_env=False`` 且没有任何代理挂载（mounts 为空）；
2. 真发一次请求（MockTransport）：请求里没有 ``Proxy-Authorization``，且走的是我们挂的传输层；
3. websockets 工厂：``proxy=None`` 被显式传给 ``websockets.connect``；
4. 腾讯 SDK：``ProxyConnection.proxy`` 为空、``ProxyConnection.session.trust_env=False``，
   requests 实际选用的代理为空；并先演示「未打补丁时环境变量代理会生效」作为对照。
   旧版 SDK（<=3.1.231）在构造时用 ``_get_proxy_from_env`` 把代理写进 ``self.proxy``；
   新版 SDK（>=3.1.232）删掉了该函数，``self.proxy`` 保持 None，改由 requests 按
   ``trust_env`` 读环境变量。因此对照与断言都看 requests 合并后的代理，两种版本通用。
"""

from __future__ import annotations

import asyncio
import os
from typing import Any

import httpx
import pytest

from asr_gateway import net
from support import (
    SDK_GET_PROXY_MISSING,
    SDK_PROXY_PRISTINE,
    force_sdk_proxy_pristine,
    restore_environ,
    restore_sdk_proxy_state,
    snapshot_sdk_proxy_state,
)

# 导入期的出厂函数。对照组必须用它，不能用上一个用例打过补丁之后的单例。
_ORIGINAL_GET_PROXY = SDK_PROXY_PRISTINE["get_proxy"]
_ORIGINAL_INIT = SDK_PROXY_PRISTINE["init"]
# 旧版 SDK 才有模块级 _get_proxy_from_env；新版代理改由 requests 的 trust_env 决定。
_SDK_HAS_GET_PROXY = _ORIGINAL_GET_PROXY is not SDK_GET_PROXY_MISSING

PROXY_ENV = {
    "HTTP_PROXY": "http://127.0.0.1:7890",
    "HTTPS_PROXY": "http://127.0.0.1:7890",
    "http_proxy": "http://127.0.0.1:7890",
    "https_proxy": "http://127.0.0.1:7890",
}


@pytest.fixture()
def proxy_polluted(isolate_shared_process_state) -> None:
    """把进程配成「全局代理」，退出时连同 SDK 代理单例一起恢复。

    monkeypatch 只记住自己改过的键。这里改的是两份共享状态：
    * ``os.environ``（并清掉 NO_PROXY，避免宿主把腾讯域名排除后对照组失效）；
    * 腾讯 SDK 的 ``_get_proxy_from_env``（若该版本存在）、``ProxyConnection.__init__`` 和补丁旗标。
    三者必须一起回到进入本 fixture 之前的快照。只还原查询函数时，全量跑的对照组
    会撞上上一个用例留下的 ``ProxyConnection.__init__`` 直连补丁。
    """
    saved_env = dict(os.environ)
    saved_sdk = snapshot_sdk_proxy_state()
    try:
        for key, value in PROXY_ENV.items():
            os.environ[key] = value
        os.environ.pop("NO_PROXY", None)
        os.environ.pop("no_proxy", None)
        force_sdk_proxy_pristine()
        yield
    finally:
        restore_environ(saved_env)
        restore_sdk_proxy_state(saved_sdk)
        for key, value in PROXY_ENV.items():
            assert os.environ.get(key) == saved_env.get(key), (
                f"{key} 离开 proxy_polluted 后没有回到进入时的值"
            )
        assert snapshot_sdk_proxy_state() == saved_sdk


def test_httpx_tencent_client_ignores_proxy_env(proxy_polluted):
    client = net.tencent_http_client()
    try:
        # trust_env=False → httpx 不会为环境变量里的代理建任何挂载
        assert client._mounts == {}, f"腾讯客户端不应挂载任何代理传输层：{client._mounts}"
        assert client.trust_env is False
        transport = client._transport_for_url(httpx.URL(f"https://{net.TENCENT_API_ENDPOINT}"))
        assert not isinstance(getattr(transport, "proxy", None), str), "传输层不应带代理"
    finally:
        asyncio.run(client.aclose())


def test_httpx_local_client_ignores_proxy_env(proxy_polluted):
    client = net.local_http_client()
    try:
        assert client._mounts == {}, "连 127.0.0.1 也不能被代理接管"
        assert client.trust_env is False
    finally:
        asyncio.run(client.aclose())


def test_real_request_goes_direct_without_proxy_headers(proxy_polluted):
    """用 MockTransport 真发一次请求：断言请求不带任何代理痕迹。"""
    seen: dict[str, object] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["url"] = str(request.url)
        seen["headers"] = dict(request.headers)
        return httpx.Response(200, json={"ok": True})

    async def scenario():
        client = net.tencent_http_client(transport=httpx.MockTransport(handler))
        try:
            assert client._mounts == {}
            transport = client._transport_for_url(httpx.URL(f"https://{net.TENCENT_API_ENDPOINT}"))
            assert transport is client._transport, "请求必须走直连传输层，而不是代理传输层"
            resp = await client.post(f"https://{net.TENCENT_API_ENDPOINT}", json={"Action": "SentenceRecognition"})
            return resp
        finally:
            await client.aclose()

    resp = asyncio.run(scenario())
    assert resp.status_code == 200
    assert seen["url"] == f"https://{net.TENCENT_API_ENDPOINT}"
    lowered = {k.lower() for k in seen["headers"]}
    assert "proxy-authorization" not in lowered
    assert not any(h.startswith("proxy-") for h in lowered)


def test_websockets_connect_forces_proxy_none(proxy_polluted, monkeypatch):
    """``websockets>=14`` 默认 proxy=True（会读环境变量），网关必须显式关掉。"""
    captured: dict[str, object] = {}

    def spy(uri: str, **kwargs):
        captured["uri"] = uri
        captured.update(kwargs)
        return object()

    monkeypatch.setattr(net, "_ws_connect", spy)
    net.tencent_ws_connect("wss://asr.cloud.tencent.com/asr/v2/1300000000?signature=x")
    assert captured["proxy"] is None, "腾讯 WS 连接必须显式 proxy=None"
    assert captured["uri"].startswith("wss://asr.cloud.tencent.com/")

    captured.clear()
    net.local_ws_connect("ws://127.0.0.1:8710/asr/stream")
    assert captured["proxy"] is None, "本地 WS 同样不能被代理劫持"


def _requests_proxies_for(conn: Any) -> dict[str, str]:
    """requests 发请求时真正会用的代理：显式 ``proxies=self.proxy`` 与 trust_env 环境代理合并。

    与 ``ProxyConnection.request`` 一样把 ``self.proxy`` 交给 session；这里不联网，
    只复现 requests 的代理合并逻辑，因此新旧 SDK 都能观察到「是否会走代理」。
    """
    settings = conn._session.merge_environment_settings(
        f"https://{net.TENCENT_API_ENDPOINT}/",
        conn.proxy or {},  # Session.request 同样先做 ``proxies or {}``，None 会让环境代理合并不进去
        None,
        True,
        None,
    )
    return dict(settings["proxies"])


def test_sdk_direct_connect_patch_kills_env_proxy(proxy_polluted):
    """腾讯官方 SDK 内部用 requests，默认会走 HTTPS_PROXY —— 必须被补丁拦住。

    对照组必须同时用回出厂的 ``_get_proxy_from_env``（若存在）和 ``ProxyConnection.__init__``。
    只还原查询函数不够：上一个用例若调用过 ``install_sdk_direct_connect``，
    ``__init__`` 仍会把 ``self.proxy`` 写成 None，旗标为真时再次 install 还是空操作。
    """
    from tencentcloud.common.http import request as sdk_request

    force_sdk_proxy_pristine()
    assert sdk_request.ProxyConnection.__init__ is _ORIGINAL_INIT
    if _SDK_HAS_GET_PROXY:
        assert sdk_request._get_proxy_from_env is _ORIGINAL_GET_PROXY
    else:
        assert not hasattr(sdk_request, "_get_proxy_from_env")

    expected = {
        "http": "http://127.0.0.1:7890",
        "https": "http://127.0.0.1:7890",
    }
    polluted = sdk_request.ProxyConnection("asr.tencentcloudapi.com")
    try:
        assert _requests_proxies_for(polluted) == expected, "对照组：未打补丁时 SDK 确实会走环境变量代理"
        if _SDK_HAS_GET_PROXY:
            assert polluted.proxy == expected, "旧版 SDK 会在构造时把环境变量代理写进 self.proxy"
        else:
            # 新版 SDK 不在构造时读代理，泄漏点是 requests 默认 trust_env=True
            assert polluted.proxy is None
            assert polluted._session.trust_env is True
    finally:
        polluted._session.close()

    assert net.install_sdk_direct_connect() is True
    assert net.sdk_patch_applied() is True
    assert sdk_request.ProxyConnection.__init__ is not _ORIGINAL_INIT
    if _SDK_HAS_GET_PROXY:
        assert sdk_request._get_proxy_from_env("asr.tencentcloudapi.com") is None
    else:
        # 新版 SDK 没有该函数，补丁不应凭空造一个出来
        assert not hasattr(sdk_request, "_get_proxy_from_env")

    patched = sdk_request.ProxyConnection("asr.tencentcloudapi.com")
    try:
        assert patched.proxy is None, "补丁后 SDK 不得使用任何代理"
        assert patched._session.trust_env is False, "requests 不得再读 *_PROXY"
        assert _requests_proxies_for(patched) == {}, "补丁后 requests 实际选用的代理必须为空"
    finally:
        patched._session.close()


def test_health_reports_proxy_isolation(proxy_polluted, tmp_path):
    """/health 里的网络隔离自检要能看出「环境有代理但已隔离」。

    本用例用的是假适配器，不会走到 ``TencentProvider.__init__``。直连补丁必须由
    本用例自己装上，不能依赖前面某个用例碰巧调用过真实适配器。
    """
    from support import build_engine, tenant_provider

    assert net.install_sdk_direct_connect() is True
    engine = build_engine(
        tmp_path,
        providers=[tenant_provider("tencent-acc1", capabilities=("short",), quota={"short": {"monthly": 1, "unit": "count"}})],
    )
    health = engine.health()
    network = health["network"]
    assert "HTTP_PROXY" in network["proxy_env_detected"]
    assert network["httpx_trust_env"] is False
    assert network["websockets_proxy"] is None
    assert network["sdk_direct_connect"] is True
    # 自检只显示「已设置」，绝不回显代理地址（避免把内网信息泄到 /health）
    assert all(v == "<set>" for v in net.proxy_env_present().values())
