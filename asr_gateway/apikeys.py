"""网关 API Key：生成、哈希、校验。

安全纪律（强制要求，逐条对应）：
    * 生成用 ``secrets`` 模块（``secrets.token_urlsafe``），不自己写随机数；
    * 落库只存 ``sha256`` 哈希（``hashlib.sha256``），明文只在创建时打印一次；
    * 比对用 ``hmac.compare_digest``（常量时间），不写 ``==``。

说明：这里对 API Key 用单次 sha256 而不是慢哈希（bcrypt/argon2）是有意的 ——
     API Key 是 256 bit 随机串（高熵），不存在字典攻击面；慢哈希会让每个请求多几毫秒。
     （用户口令场景才必须用慢哈希。）
"""

from __future__ import annotations

import argparse
import hashlib
import hmac
import secrets
import sys
from typing import Iterable

KEY_PREFIX = "asrk_"
KEY_BYTES = 32  # token_urlsafe(32) ≈ 43 字符，256 bit 熵


def generate_api_key() -> str:
    """生成一个网关 API Key 明文（只应出现一次在创建者的终端里）。"""
    return KEY_PREFIX + secrets.token_urlsafe(KEY_BYTES)


def hash_api_key(raw: str) -> str:
    """API Key 明文 -> sha256 十六进制哈希。"""
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def verify_api_key(raw: str | None, stored_hashes: Iterable[str]) -> str | None:
    """常量时间比对一个明文 key 与库内所有哈希。命中返回该哈希，未命中返回 None。"""
    if not raw:
        return None
    candidate = hash_api_key(raw)
    matched: str | None = None
    for stored in stored_hashes:
        if hmac.compare_digest(candidate, stored):
            matched = stored
    return matched


# --------------------------------------------------------------------------- #
# CLI：python -m asr_gateway.apikeys create --name admin
# --------------------------------------------------------------------------- #
def main(argv: list[str] | None = None) -> int:
    from .config import default_config_path, load_dotenv, ConfigManager
    from .db import Store
    from pathlib import Path

    parser = argparse.ArgumentParser(prog="python -m asr_gateway.apikeys", description="管理网关 API Key")
    sub = parser.add_subparsers(dest="cmd", required=True)
    create_p = sub.add_parser("create", help="创建一个 API Key（明文只打印一次）")
    create_p.add_argument("--name", required=True, help="key 名称，例如 admin / internal-bot")
    list_p = sub.add_parser("list", help="列出已存在的 key（只显示元信息）")
    list_p.add_argument("--name", help="按名称过滤")
    dis_p = sub.add_parser("disable", help="禁用一个 key")
    dis_p.add_argument("--name", required=True)
    for p in (create_p, list_p, dis_p):
        p.add_argument("--db", default=None, help="sqlite 路径（默认取 providers.yaml 的 settings.database_path）")
        p.add_argument("--config", default=None, help="providers.yaml 路径")
    args = parser.parse_args(argv)

    load_dotenv(Path(".env"))
    cfg_path = Path(args.config) if args.config else default_config_path()
    db_path = args.db
    if db_path is None:
        try:
            db_path = ConfigManager(cfg_path).snapshot().settings.database_path
        except Exception:
            db_path = "data/asr_gateway.db"
    store = Store(db_path)
    store.init_schema()

    if args.cmd == "create":
        raw = generate_api_key()
        store.add_api_key(args.name, hash_api_key(raw))
        print(f"已创建 API Key（name={args.name}）。明文只显示这一次，请立即保存：\n")
        print(f"  {raw}\n")
        print("使用方式：请求头  X-API-Key: <上面的明文>")
        return 0
    if args.cmd == "list":
        rows = store.list_api_keys()
        if args.name:
            rows = [r for r in rows if r["name"] == args.name]
        if not rows:
            print("（没有 API Key；用 `create --name <名字>` 创建一个）")
            return 0
        for r in rows:
            print(
                f"id={r['id']} name={r['name']} enabled={bool(r['enabled'])} "
                f"created_at={r['created_at']} last_used_at={r['last_used_at']}"
            )
        return 0
    if args.cmd == "disable":
        ok = store.disable_api_key(args.name)
        print("已禁用" if ok else "未找到该 key")
        return 0 if ok else 1
    return 1


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
