"""提供商内联密钥的落库加密（AES-256-GCM）。

放置标准（技能包 dev-commons/references/config-placement.md）：
  - 云厂商密钥在控制台「提供商账号」页填写、入库，页面换密钥即生效；控制台可查看全文、一键复制；
  - 加密主密钥 ASR_SECRETS_KEY 放 env，不能放进它保护的数据库。

格式：
  ASR_SECRETS_KEY = v<版本>:<base64 的 32 字节>（必填，没配拒绝启动）
  密文            = enc:v<版本>:<base64url(12 字节 nonce + 密文 + tag)>，AAD = asr-gateway:provider:<名称>

只用一把主密钥，不做轮换 / 重加密：换了主密钥后，已存的提供商密钥解不开，
报错会指明是哪个账号，到控制台重新填写即可。密文里的版本号只用来给出这个清楚的提示。
"""

from __future__ import annotations

import base64
import binascii
import os
import re
import secrets as _secrets
from dataclasses import dataclass
from typing import Mapping

ENV_KEY = "ASR_SECRETS_KEY"
PREFIX = "enc:"
GENERATE_HINT = "python -c \"import os,base64;print('v1:'+base64.b64encode(os.urandom(32)).decode())\""
_KEY_RE = re.compile(r"^v(\d{1,6}):([A-Za-z0-9+/=_-]+)$")
_CT_RE = re.compile(r"^enc:v(\d+):([A-Za-z0-9_-]+={0,2})$")


class SecretsKeyError(RuntimeError):
    """主密钥缺失、格式不对或解密失败。"""


@dataclass(frozen=True)
class MasterKey:
    version: int
    key: bytes


def load_key(env: Mapping[str, str] | None = None) -> MasterKey:
    """读取并校验 ASR_SECRETS_KEY；没配或格式不对直接抛错（启动即失败，附生成命令）。"""
    env = os.environ if env is None else env
    raw = (env.get(ENV_KEY) or "").strip()
    if not raw:
        raise SecretsKeyError(f"未配置 {ENV_KEY}（提供商密钥加密主密钥）。生成：{GENERATE_HINT}，填入 .env 后重启")
    m = _KEY_RE.match(raw)
    if not m:
        raise SecretsKeyError(f"{ENV_KEY} 格式应为 v<版本>:<base64 的 32 字节>。生成：{GENERATE_HINT}")
    try:
        body = m.group(2).replace("-", "+").replace("_", "/")
        key = base64.b64decode(body + "=" * (-len(body) % 4), validate=True)
    except (binascii.Error, ValueError) as exc:
        raise SecretsKeyError(f"{ENV_KEY} 不是合法的 base64") from exc
    if len(key) != 32:
        raise SecretsKeyError(f"{ENV_KEY} 解码后必须是 32 字节（当前 {len(key)}）")
    return MasterKey(int(m.group(1)), key)


def _aad(name: str) -> bytes:
    return f"asr-gateway:provider:{name}".encode("utf-8")


def seal(name: str, plaintext: str, master: MasterKey | None = None) -> str:
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM

    master = master or load_key()
    nonce = _secrets.token_bytes(12)
    ct = AESGCM(master.key).encrypt(nonce, plaintext.encode("utf-8"), _aad(name))
    return f"{PREFIX}v{master.version}:{base64.urlsafe_b64encode(nonce + ct).decode('ascii')}"


def unseal(name: str, value: str, master: MasterKey | None = None) -> str:
    m = _CT_RE.match(value or "")
    if not m:
        raise SecretsKeyError(f"提供商 {name} 的密钥不是加密格式，请在控制台「提供商账号」页重新填写")
    version = int(m.group(1))
    master = master or load_key()
    if version != master.version:
        raise SecretsKeyError(
            f"提供商 {name} 的密钥是用 v{version} 主密钥加密的，当前 {ENV_KEY} 是 v{master.version}："
            "恢复原主密钥，或在控制台「提供商账号」页重新填写该账号密钥"
        )
    from cryptography.exceptions import InvalidTag
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM

    raw = base64.urlsafe_b64decode(m.group(2))
    try:
        return AESGCM(master.key).decrypt(raw[:12], raw[12:], _aad(name)).decode("utf-8")
    except InvalidTag as exc:
        raise SecretsKeyError(
            f"提供商 {name} 的密钥解密失败（主密钥换过或数据被改过），请在控制台「提供商账号」页重新填写"
        ) from exc
