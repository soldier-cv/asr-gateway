"""对外网络客户端的**唯一出口**：强制「国内直连、禁用代理」。

为什么必须集中在这一处（第一性原理）：
    本机存在全局 ``HTTP_PROXY`` / ``HTTPS_PROXY`` 环境变量（见 TASK.md）。
    httpx / websockets / requests（腾讯 SDK 内部用它）默认都会读环境变量走代理。
    一旦腾讯云请求走了代理，后果不是「慢一点」而是：
      1. 数据合规问题：音频内容与 SecretID 会经过第三方出口；
      2. 腾讯云对境外出口直连有硬限制 —— 实时语音识别错误码 6001
         「境外调用请前往腾讯云国际站开通服务；国内站用户请检查是否使用境外代理，如果使用请关闭」
         （依据：https://cloud.tencent.com/document/api/1093/48982 错误码表）；
      3. 故障定位困难：代理抖动表现为「ASR 偶发失败」，掩盖真实原因。

    因此凡是发往厂商（腾讯云）的 httpx / websockets / SDK 客户端，都必须：
      * httpx:      ``trust_env=False``（不读 *_PROXY / .netrc）
      * websockets: ``proxy=None``（显式关闭代理，websockets>=14 默认 proxy=True 会读环境变量）
      * SDK:        打补丁清空 ``ProxyConnection.proxy`` + 客户端 session ``trust_env=False``
                    （旧版 SDK 另把 ``_get_proxy_from_env`` 置空）
    全部集中在本模块实现，任何其它模块不得自行 new 客户端。
"""

from __future__ import annotations

import functools
import logging
import os
from typing import Any

import httpx
from websockets.asyncio.client import connect as _ws_connect

logger = logging.getLogger(__name__)

# 厂商 ASR 服务端（国内直连）
TENCENT_API_ENDPOINT = "asr.tencentcloudapi.com"
TENCENT_WS_HOST = "asr.cloud.tencent.com"
BAIDU_TOKEN_ENDPOINT = "aip.baidubce.com"
BAIDU_SHORT_ENDPOINT = "vop.baidu.com"
BAIDU_WS_HOST = "vop.baidu.com"

PROXY_ENV_VARS = ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "http_proxy", "https_proxy", "all_proxy")

_sdk_patch_applied = False


# --------------------------------------------------------------------------- #
# 腾讯云 SDK：去掉环境变量代理
# --------------------------------------------------------------------------- #
def install_sdk_direct_connect() -> bool:
    """把腾讯官方 SDK 的 HTTP 层改成「永不使用代理」。幂等。

    SDK（tencentcloud-sdk-python 3.x）内部用 requests.Session，代理来源随版本不同：
      * <=3.1.231：``common/http/request.py::_get_proxy_from_env`` 在构造时把环境变量
        代理写进 ``ProxyConnection.proxy``，请求时作为显式 ``proxies`` 传给 requests；
      * >=3.1.232：该函数被删除，``proxy`` 为空时 ``self.proxy`` 为 None，由 requests
        在发请求时按 session 的 ``trust_env`` 读取 *_PROXY。
    我们做的事：
      1. 旧版 SDK 存在 ``_get_proxy_from_env`` 时，让它永远返回 None；
      2. 包装 ``ProxyConnection.__init__``：构造后强制 ``self.proxy = None``，
         并把 session 的 ``trust_env`` 关掉（否则 requests 仍会自己读环境变量）。
    只改这几点，签名、重试、序列化仍全部由官方 SDK 负责（禁止手写 TC3-HMAC-SHA256）。
    """
    global _sdk_patch_applied
    if _sdk_patch_applied:
        return True
    try:
        from tencentcloud.common.http import request as sdk_request
    except Exception as exc:  # pragma: no cover - 仅在 SDK 缺失时触发
        logger.warning("未能加载腾讯 SDK，跳过直连补丁：%s", exc)
        return False

    # 3.1.232 起 SDK 不再有这个内部函数；缺失时跳过，直连由下面的 __init__ 包装保证。
    if hasattr(sdk_request, "_get_proxy_from_env"):

        def _no_proxy(*_args: Any, **_kwargs: Any) -> None:
            return None

        sdk_request._get_proxy_from_env = _no_proxy

    original_init = sdk_request.ProxyConnection.__init__

    @functools.wraps(original_init)
    def patched_init(self: Any, *args: Any, **kwargs: Any) -> None:
        kwargs["proxy"] = None  # 显式关闭代理（旧版 SDK 收到 None 会再查环境变量，故上面已置空查询函数）
        original_init(self, *args, **kwargs)
        try:
            self._session.trust_env = False  # 双保险：requests 不去读 *_PROXY
        except Exception:  # pragma: no cover
            pass
        self.proxy = None

    sdk_request.ProxyConnection.__init__ = patched_init  # type: ignore[method-assign]
    _sdk_patch_applied = True
    logger.debug("腾讯 SDK 已切换为直连（禁用环境变量代理）")
    return True


def sdk_patch_applied() -> bool:
    return _sdk_patch_applied


# --------------------------------------------------------------------------- #
# httpx / websockets 工厂
# --------------------------------------------------------------------------- #
def _direct_http_client(**kwargs: Any) -> httpx.AsyncClient:
    """所有厂商 HTTP 客户端的共同底座：强制不读代理环境变量。"""
    kwargs["trust_env"] = False  # 关键：忽略 HTTP(S)_PROXY / .netrc
    kwargs.pop("proxy", None)
    kwargs.pop("proxies", None)
    return httpx.AsyncClient(**kwargs)


def _direct_ws_connect(uri: str, **kwargs: Any) -> Any:
    """所有厂商 WS 客户端的共同底座：``proxy=None`` 强制直连。"""
    kwargs["proxy"] = None  # websockets>=14 默认 proxy=True（读环境变量），必须显式关掉
    kwargs.setdefault("open_timeout", 10.0)
    kwargs.setdefault("close_timeout", 5.0)
    return _ws_connect(uri, **kwargs)


def tencent_http_client(**kwargs: Any) -> httpx.AsyncClient:
    """腾讯云 HTTP 客户端：禁用环境变量代理 + 禁用重定向跟随。"""
    kwargs.setdefault("timeout", httpx.Timeout(30.0, connect=10.0))
    return _direct_http_client(**kwargs)


def local_http_client(**kwargs: Any) -> httpx.AsyncClient:
    """本地自建 ASR（127.0.0.1:8710）客户端。

    同样 ``trust_env=False``：否则访问 127.0.0.1 也会被代理接管（NO_PROXY 没配对时
    连本地回环都会打到代理上），这类故障极难排查。
    """
    kwargs.setdefault("timeout", httpx.Timeout(120.0, connect=5.0))
    return _direct_http_client(**kwargs)


def baidu_http_client(**kwargs: Any) -> httpx.AsyncClient:
    """百度智能云 ASR 的 HTTP 客户端：与腾讯同样禁代理。

    音频内容与 API Key / Secret Key 不得经第三方出口；百度对境外出口同样有限制。
    """
    kwargs.setdefault("timeout", httpx.Timeout(30.0, connect=10.0))
    return _direct_http_client(**kwargs)


def tencent_ws_connect(uri: str, **kwargs: Any) -> Any:
    """腾讯云实时语音识别 WebSocket 连接：``proxy=None`` 强制直连。"""
    return _direct_ws_connect(uri, **kwargs)


def local_ws_connect(uri: str, **kwargs: Any) -> Any:
    """本地自建 ASR 的 WS 连接（同样直连，不走代理）。"""
    return _direct_ws_connect(uri, **kwargs)


def baidu_ws_connect(uri: str, **kwargs: Any) -> Any:
    """百度实时识别 WS（wss://vop.baidu.com/realtime_asr），同样禁代理。"""
    return _direct_ws_connect(uri, **kwargs)


# 兼容别名：让测试可以统一打桩
ws_connect = tencent_ws_connect


def proxy_env_present() -> dict[str, str]:
    """当前进程里存在的代理环境变量（仅用于 /health 诊断，绝不回显敏感值）。"""
    return {k: "<set>" for k in PROXY_ENV_VARS if os.environ.get(k)}


def network_isolation_report() -> dict[str, Any]:
    """给运维看的「代理隔离自检」结果。"""
    return {
        "proxy_env_detected": sorted(proxy_env_present()),
        "httpx_trust_env": False,
        "websockets_proxy": None,
        "sdk_direct_connect": sdk_patch_applied(),
    }
