"""提供商内联密钥落库加密（ASR_SECRETS_KEY）：兼容明文、加密、轮换、缺密钥、AAD 绑定。"""

from __future__ import annotations

import base64
import logging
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
    monkeypatch.delenv(secret_box.ENV_KEY, raising=False)
    monkeypatch.delenv(secret_box.ENV_KEY_OLD, raising=False)
    secret_box.reset_warnings()
    st = Store(tmp_path / "t.db")
    st.init_schema()
    return st


def test_no_key_keeps_plaintext_and_warns_once(store: Store, caplog: pytest.LogCaptureFixture) -> None:
    with caplog.at_level(logging.WARNING):
        store.save_config({}, [_provider("a"), _provider("b")])
    assert "sk-plain-should-not-leak" in _raw(store)["a"], "没配主密钥时保持明文（向后兼容）"
    assert sum(secret_box.ENV_KEY in r.message for r in caplog.records) == 1
    _, providers = store.load_config()
    assert providers[0]["secrets"] == SECRETS
    assert store.secrets_status()["plaintext"] == 2


def test_key_encrypts_and_legacy_rows_migrate(store: Store, monkeypatch: pytest.MonkeyPatch) -> None:
    store.save_config({}, [_provider("a"), _provider("b")])  # 旧数据：明文
    monkeypatch.setenv(secret_box.ENV_KEY, K1)
    assert store.load_config()[1][0]["secrets"] == SECRETS, "配上密钥后旧明文照样能读"
    status = store.secrets_status()
    assert status["pending"] == 2 and status["activeVersion"] == "v1"

    result = store.reencrypt_secrets()
    assert result["updated"] == 2 and result["status"]["pending"] == 0
    raw = _raw(store)
    assert all(v.startswith("enc:v1:") for v in raw.values())
    assert "sk-plain-should-not-leak" not in "".join(raw.values())
    assert store.load_config()[1][1]["secrets"] == SECRETS

    store.save_config({}, [_provider("c")])  # 控制台保存：新写入直接是密文
    assert _raw(store)["c"].startswith("enc:v1:")


def test_rotation_with_old_key(store: Store, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(secret_box.ENV_KEY, K1)
    store.save_config({}, [_provider("a")])
    monkeypatch.setenv(secret_box.ENV_KEY, K2)
    monkeypatch.setenv(secret_box.ENV_KEY_OLD, K1)
    assert store.secrets_status()["byVersion"] == {"v1": 1}
    assert store.reencrypt_secrets()["status"]["byVersion"] == {"v2": 1}
    monkeypatch.delenv(secret_box.ENV_KEY_OLD)
    assert store.load_config()[1][0]["secrets"] == SECRETS


def test_missing_key_version_fails_explicitly(store: Store, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(secret_box.ENV_KEY, K2)
    store.save_config({}, [_provider("a")])
    monkeypatch.setenv(secret_box.ENV_KEY, K1)
    assert store.secrets_status()["unreadable"] == 1
    with pytest.raises(secret_box.SecretsKeyError, match="v2"):
        store.load_config()
    assert store.reencrypt_secrets()["failed"] == ["a"], "解不开的行不改写"
    monkeypatch.delenv(secret_box.ENV_KEY)
    with pytest.raises(secret_box.SecretsKeyError):
        store.load_config()


def test_ciphertext_bound_to_provider_name(store: Store, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(secret_box.ENV_KEY, K1)
    store.save_config({}, [_provider("a"), _provider("b")])
    raw = _raw(store)
    with store._session() as s:  # noqa: SLF001
        s.execute(update(ProviderConfig).where(ProviderConfig.name == "b").values(secrets_ref=raw["a"]))
    with pytest.raises(secret_box.SecretsKeyError, match="解密失败"):
        store.load_config()


@pytest.mark.parametrize("bad", ["nope", "v1:" + base64.b64encode(os.urandom(16)).decode()])
def test_invalid_key_format(bad: str) -> None:
    with pytest.raises(secret_box.SecretsKeyError):
        secret_box.load_keyring({secret_box.ENV_KEY: bad})


def test_urlsafe_base64_key_accepted() -> None:
    raw = os.urandom(32)
    keyring = secret_box.load_keyring({secret_box.ENV_KEY: "v3:" + base64.urlsafe_b64encode(raw).decode().rstrip("=")})
    assert keyring.active_version == 3 and keyring.keys[3] == raw
