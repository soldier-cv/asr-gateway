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
    create_p = sub.add_parser("create", help="发放一枚调用方令牌（明文只打印一次）")
    create_p.add_argument("--name", required=True, help="令牌名称，例如 internal-bot")
    create_p.add_argument("--business", default=None, help="业务绑定，默认与 name 相同")
    create_p.add_argument("--monthly-limit", dest="monthly_limit", type=int, default=None, help="月度成功次数上限，省略表示不限")
    create_p.add_argument("--max-concurrent-stream", dest="max_concurrent_stream", type=int, default=1)
    list_p = sub.add_parser("list", help="列出已存在的令牌（只显示元信息，不含明文）")
    list_p.add_argument("--name", help="按名称过滤")
    dis_p = sub.add_parser("disable", help="停用一个令牌")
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
        from .tokens import TokenService

        service = TokenService(store)
        created = service.issue(
            name=args.name,
            scopes=["short", "file", "stream"],
            business=args.business or args.name,
            monthly_limit=args.monthly_limit,
            max_concurrent_stream=args.max_concurrent_stream,
        )
        # 旧式 api_keys 表同步一份哈希，便于 `authorize()` 与停用命令按名称找到它。
        # 数据面认的是 tokens 表里的同一枚哈希，明文只出现在下面这一次打印里。
        store.add_api_key(args.name, hash_api_key(created["token"]))
        print(f"已发放令牌（name={args.name}，prefix={created['key_prefix']}）。明文只显示这一次，请立即保存：\n")
        print(f"  {created['token']}\n")
        print("使用方式：请求头  X-API-Key: <上面的明文>")
        service.close()
        return 0
    if args.cmd == "list":
        from .tokens import TokenService

        service = TokenService(store)
        try:
            rows = service.usage_view()["tokens"]
        finally:
            service.close()
        if args.name:
            rows = [r for r in rows if r["name"] == args.name]
        if not rows:
            print("（没有令牌；用 `create --name <名字>` 发放一枚）")
            return 0
        for r in rows:
            limit = "不限" if r["monthly_limit"] is None else str(r["monthly_limit"])
            print(
                f"id={r['id']} name={r['name']} prefix={r['key_prefix']} business={r['business']} "
                f"scopes={','.join(r['scopes'])} monthly_limit={limit} enabled={bool(r['enabled'])} "
                f"created_at={r['created_at']} last_used_at={r['last_used_at']}"
            )
        return 0
    if args.cmd == "disable":
        from .tokens import TokenService

        service = TokenService(store)
        try:
            disabled_tokens = service.disable_by_name(args.name)
        finally:
            service.close()
        disabled_legacy = store.disable_api_key(args.name)
        ok = disabled_tokens > 0 or disabled_legacy
        print("已停用" if ok else "未找到该令牌")
        return 0 if ok else 1
    return 1


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
