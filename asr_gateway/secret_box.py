"""提供商内联密钥的落库加密（AES-256-GCM）。

放置标准（技能包 dev-commons/references/config-placement.md）：
  - 云厂商密钥在控制台「提供商账号」页填写、入库，页面换密钥即生效；
  - 加密主密钥 ASR_SECRETS_KEY 放 env，不能放进它保护的数据库。

格式：
  ASR_SECRETS_KEY      = v<版本>:<base64 的 32 字节>
  ASR_SECRETS_KEY_OLD  = 逗号分隔的旧密钥（同格式），只用于解密
  密文                 = enc:v<版本>:<base64url(12 字节 nonce + 密文 + tag)>，AAD = asr-gateway:provider:<名称>

兼容：
  - 没配 ASR_SECRETS_KEY：照旧明文 JSON 入库，首次写入告警一次，不拒绝启动；
  - 配了之后旧的明文行照样能读；控制台下一次保存配置（会整体重写 providers 表）即全部加密，
    也可以执行 ``python -m asr_gateway.secret_box reencrypt`` 立即重写；
  - 库里有密文但对应版本的密钥没配：读取时报错并指出缺哪个版本（显式失败，不会把密钥当空值继续跑）。
"""

from __future__ import annotations

import base64
import binascii
import logging
import os
import re
import secrets as _secrets
from dataclasses import dataclass
from typing import Mapping

log = logging.getLogger(__name__)

ENV_KEY = "ASR_SECRETS_KEY"
ENV_KEY_OLD = "ASR_SECRETS_KEY_OLD"
PREFIX = "enc:"
_KEY_RE = re.compile(r"^v(\d{1,6}):([A-Za-z0-9+/=_-]+)$")
_CT_RE = re.compile(r"^enc:v(\d+):([A-Za-z0-9_-]+={0,2})$")

_warned_no_key = False


class SecretsKeyError(RuntimeError):
    """主密钥缺失、格式不对或解密失败。"""


@dataclass(frozen=True)
class Keyring:
    active_version: int | None
    keys: dict[int, bytes]


def _parse(raw: str, name: str) -> tuple[int, bytes]:
    m = _KEY_RE.match(raw.strip())
    if not m:
        raise SecretsKeyError(f"{name} 格式应为 v<版本>:<base64 的 32 字节>")
    try:
        body = m.group(2).replace("-", "+").replace("_", "/")
        key = base64.b64decode(body + "=" * (-len(body) % 4), validate=True)
    except (binascii.Error, ValueError) as exc:
        raise SecretsKeyError(f"{name} 不是合法的 base64") from exc
    if len(key) != 32:
        raise SecretsKeyError(f"{name} 解码后必须是 32 字节（当前 {len(key)}）")
    return int(m.group(1)), key


def load_keyring(env: Mapping[str, str] | None = None) -> Keyring:
    env = os.environ if env is None else env
    keys: dict[int, bytes] = {}
    active: int | None = None
    raw = (env.get(ENV_KEY) or "").strip()
    if raw:
        active, key = _parse(raw, ENV_KEY)
        keys[active] = key
    for item in (env.get(ENV_KEY_OLD) or "").split(","):
        if item.strip():
            version, key = _parse(item, ENV_KEY_OLD)
            keys.setdefault(version, key)
    return Keyring(active, keys)


def _aad(name: str) -> bytes:
    return f"asr-gateway:provider:{name}".encode("utf-8")


def is_encrypted(value: str | None) -> bool:
    return isinstance(value, str) and value.startswith(PREFIX)


def encrypted_version(value: str | None) -> int | None:
    m = _CT_RE.match(value or "")
    return int(m.group(1)) if m else None


def seal(name: str, plaintext: str, keyring: Keyring | None = None) -> str:
    """有主密钥就加密，没有就原样返回（并告警一次）。"""
    global _warned_no_key
    keyring = keyring or load_keyring()
    if keyring.active_version is None:
        if not _warned_no_key:
            _warned_no_key = True
            log.warning(
                "未配置 %s：提供商密钥以明文 JSON 存在数据库里。"
                "生成：python -c \"import os,base64;print('v1:'+base64.b64encode(os.urandom(32)).decode())\"，"
                "填入 .env 后重启，再在控制台保存一次配置即可加密",
                ENV_KEY,
            )
        return plaintext
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM

    nonce = _secrets.token_bytes(12)
    ct = AESGCM(keyring.keys[keyring.active_version]).encrypt(nonce, plaintext.encode("utf-8"), _aad(name))
    return f"{PREFIX}v{keyring.active_version}:{base64.urlsafe_b64encode(nonce + ct).decode('ascii')}"


def unseal(name: str, value: str, keyring: Keyring | None = None) -> str:
    """密文解成明文；明文（旧数据）原样返回。"""
    if not is_encrypted(value):
        return value
    m = _CT_RE.match(value)
    if not m:
        raise SecretsKeyError(f"提供商 {name} 的密钥密文格式不正确")
    version = int(m.group(1))
    keyring = keyring or load_keyring()
    key = keyring.keys.get(version)
    if key is None:
        raise SecretsKeyError(
            f"提供商 {name} 的密钥用 v{version} 主密钥加密，但 {ENV_KEY} / {ENV_KEY_OLD} 里没有这个版本"
        )
    from cryptography.exceptions import InvalidTag
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM

    raw = base64.urlsafe_b64decode(m.group(2))
    try:
        return AESGCM(key).decrypt(raw[:12], raw[12:], _aad(name)).decode("utf-8")
    except InvalidTag as exc:
        raise SecretsKeyError(f"提供商 {name} 的密钥解密失败（主密钥不对或数据被改过）") from exc


def reset_warnings() -> None:
    """测试用。"""
    global _warned_no_key
    _warned_no_key = False


def main(argv: list[str] | None = None) -> int:
    """命令行：status 看加密情况；reencrypt 用当前主密钥重写全部提供商密钥。"""
    import argparse
    import json
    from pathlib import Path

    from .config import load_dotenv
    from .db import Store

    parser = argparse.ArgumentParser(prog="python -m asr_gateway.secret_box", description="提供商密钥加密状态与重加密")
    parser.add_argument("cmd", choices=["status", "reencrypt"])
    parser.add_argument("--db", default="data/asr_gateway.db", help="sqlite 路径（默认 data/asr_gateway.db；设了 DATABASE_URL 时以它为准）")
    args = parser.parse_args(argv)

    load_dotenv(Path(".env"))
    store = Store(args.db)
    if args.cmd == "status":
        print(json.dumps(store.secrets_status(), ensure_ascii=False))
        return 0
    result = store.reencrypt_secrets()
    print(json.dumps(result, ensure_ascii=False))
    return 0 if result["status"]["pending"] == 0 else 1


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
