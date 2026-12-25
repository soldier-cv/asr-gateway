"""pytest 全局夹具。

* ``isolate_shared_process_state``（autouse）：每个用例结束后把 ``os.environ``
  和腾讯 SDK 的代理单例恢复到进入该用例之前。这两样都是进程级共享状态：
  ``load_dotenv`` 会绕过 monkeypatch 直接写环境变量；``install_sdk_direct_connect``
  会替换 ``ProxyConnection.__init__``（旧版 SDK 还会替换 ``_get_proxy_from_env``）。只还原其中一个，
  下一个用例的「未打补丁对照」就会读不到代理。
* ``clean_env``（autouse）：每个用例开始时清掉代理环境变量和引导 API Key，
  避免本机全局 HTTP(S)_PROXY 让断言随机器漂移。代理隔离用例会在自己的
  fixture 里重新注入代理，并在退出时按进入前的快照整表恢复。
* 任何用例都**不允许**访问真实厂商接口：假适配器保证不出网。
"""

from __future__ import annotations

import os

import pytest

import support

# 必须在任何用例改环境之前抓住进程原值（conftest 导入早于用例收集后的执行）。
_PROCESS_ENV = dict(os.environ)

_PROXY_VARS = (
    "HTTP_PROXY",
    "HTTPS_PROXY",
    "ALL_PROXY",
    "http_proxy",
    "https_proxy",
    "all_proxy",
    "NO_PROXY",
    "no_proxy",
)

# 代理隔离用例注入的哨兵。本机真实代理不是这个地址；用例结束后不许留下它。
_PROXY_SENTINEL = "http://127.0.0.1:7890"

TEST_SECRETS_KEY = "v1:" + "A" * 43 + "="


def _assert_proxy_env_restored() -> None:
    for key in _PROXY_VARS:
        current = os.environ.get(key)
        original = _PROCESS_ENV.get(key)
        assert current == original, (
            f"代理环境变量 {key} 在用例结束后没有恢复："
            f"当前={current!r} 进程原值={original!r}"
        )
        if original != _PROXY_SENTINEL:
            assert current != _PROXY_SENTINEL, f"{key} 泄漏了测试注入的代理地址"


def _assert_sdk_proxy_pristine() -> None:
    snap = support.snapshot_sdk_proxy_state()
    pristine = support.SDK_PROXY_PRISTINE
    assert snap["get_proxy"] is pristine["get_proxy"], "SDK _get_proxy_from_env 没有恢复出厂实现"
    assert snap["init"] is pristine["init"], "SDK ProxyConnection.__init__ 没有恢复出厂实现"
    assert snap["patched"] is False, "SDK 直连补丁旗标泄漏到了用例之外"


@pytest.fixture(autouse=True)
def isolate_shared_process_state():
    """进入用例前快照、离开后整表恢复 os.environ 与腾讯 SDK 代理单例。"""
    saved_env = dict(os.environ)
    saved_sdk = support.snapshot_sdk_proxy_state()
    yield
    support.restore_environ(saved_env)
    support.restore_sdk_proxy_state(saved_sdk)
    _assert_proxy_env_restored()
    _assert_sdk_proxy_pristine()


@pytest.fixture(autouse=True)
def clean_env(monkeypatch: pytest.MonkeyPatch, isolate_shared_process_state: None) -> None:
    support.reset_fakes()
    for var in _PROXY_VARS:
        monkeypatch.delenv(var, raising=False)
    monkeypatch.delenv("ASR_GATEWAY_API_KEY", raising=False)
    # 管理面没有静态令牌后门；各测试自建管理员并走会话登录。
    monkeypatch.delenv("ADMIN_TOKEN", raising=False)
    monkeypatch.delenv("ADMIN_USERNAME", raising=False)
    monkeypatch.delenv("ADMIN_PASSWORD", raising=False)
    # 提供商密钥加密主密钥是必填项；测试统一给一把固定的（测试专用，非真实密钥）
    monkeypatch.setenv("ASR_SECRETS_KEY", TEST_SECRETS_KEY)
    yield
    support.reset_fakes()
