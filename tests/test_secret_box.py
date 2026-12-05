"""提供商内联密钥落库加密（ASR_SECRETS_KEY）：必填、加密、换主密钥后提示重填、AAD 绑定。"""

from __future__ import annotations

import base64
import os
from pathlib import Path

import pytest
from sqlalchemy import select, update

from asr_gateway import secret_box
from asr_gateway.db import Store
from asr_gateway.orm import ProviderConfig

K1 = "v1:" + base64.b64encode(os.urandom(32)).decode()
K2 = "v2:" + base64.b64encode(os.urandom(32)).decode()
SECRETS = {"SECRET_ID": "AKIDtest0001", "SECRET_KEY": "sk-plain-should-not-leak"}


def _provider(name: str) -> dict:
    return {
        "name": name,
        "type": "tencent",
        "enabled": True,
        "capabilities": ["short"],
        "quota": {"short": {"unit": "count", "monthly": 100}},
        "secrets": dict(SECRETS),
        "options": {},
    }


def _raw(store: Store) -> dict[str, str]:
    with store._session() as s:  # noqa: SLF001 - 测试直接看落库原文
        return dict(s.execute(select(ProviderConfig.name, ProviderConfig.secrets_ref)).all())


@pytest.fixture()
def store(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Store:
    monkeypatch.delenv("DATABASE_URL", raising=False)
    monkeypatch.setenv(secret_box.ENV_KEY, K1)
    st = Store(tmp_path / "t.db")
    st.init_schema()
    return st


def test_saved_secrets_are_encrypted(store: Store) -> None:
    store.save_config({}, [_provider("a"), _provider("b")])
    raw = _raw(store)
    assert all(v.startswith("enc:v1:") for v in raw.values())
    assert "sk-plain-should-not-leak" not in "".join(raw.values())
    assert store.load_config()[1][1]["secrets"] == SECRETS


def test_missing_key_refuses_with_generate_hint(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(secret_box.ENV_KEY, raising=False)
    with pytest.raises(secret_box.SecretsKeyError, match="生成"):
        secret_box.load_key()


def test_plaintext_row_is_rejected_not_passed_through(store: Store) -> None:
    store.save_config({}, [_provider("a")])
    with store._session() as s:  # noqa: SLF001
        s.execute(update(ProviderConfig).where(ProviderConfig.name == "a").values(secrets_ref='{"SECRET_ID": "x"}'))
    with pytest.raises(secret_box.SecretsKeyError, match="重新填写"):
        store.load_config()


def test_changed_master_key_asks_to_reenter(store: Store, monkeypatch: pytest.MonkeyPatch) -> None:
    store.save_config({}, [_provider("a")])
    monkeypatch.setenv(secret_box.ENV_KEY, K2)
    with pytest.raises(secret_box.SecretsKeyError, match="重新填写"):
        store.load_config()


def test_ciphertext_bound_to_provider_name(store: Store) -> None:
    store.save_config({}, [_provider("a"), _provider("b")])
    raw = _raw(store)
    with store._session() as s:  # noqa: SLF001
        s.execute(update(ProviderConfig).where(ProviderConfig.name == "b").values(secrets_ref=raw["a"]))
    with pytest.raises(secret_box.SecretsKeyError, match="解密失败"):
        store.load_config()


@pytest.mark.parametrize("bad", ["nope", "v1:" + base64.b64encode(os.urandom(16)).decode()])
def test_invalid_key_format(bad: str) -> None:
    with pytest.raises(secret_box.SecretsKeyError):
        secret_box.load_key({secret_box.ENV_KEY: bad})


def test_urlsafe_base64_key_accepted() -> None:
    raw = os.urandom(32)
    master = secret_box.load_key({secret_box.ENV_KEY: "v3:" + base64.urlsafe_b64encode(raw).decode().rstrip("=")})
    assert master.version == 3 and master.key == raw
