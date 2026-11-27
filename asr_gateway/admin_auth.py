"""管理面鉴权：用户名 + 口令登录 + 服务端会话。

与数据面（tokens 表 / X-API-Key）完全独立：
    * 用户名与口令哈希存在 admin_users 表；
    * 登录后发一枚随机会话 token 存 admin_sessions 表（服务端持有，Cookie 仅存 token）；
    * 首次启动若没有任何管理员，按环境变量初始化（ADMIN_USERNAME / ADMIN_PASSWORD），
      未提供则用默认 admin，并把随机口令写入 secrets/admin_initial_password（权限 600）。

口令哈希用 PBKDF2-HMAC-SHA256（标准库），比对用 hmac.compare_digest。
"""

from __future__ import annotations

import hashlib
import hmac
import logging
import os
import secrets
import threading
import time
from pathlib import Path
from typing import Any

from .db import Store
from .errors import Unauthorized

logger = logging.getLogger(__name__)

SESSION_COOKIE = "asr_admin_session"
ENV_ADMIN_USER = "ADMIN_USERNAME"
ENV_ADMIN_PASSWORD = "ADMIN_PASSWORD"
ENV_SETUP_TOKEN = "ASR_SETUP_TOKEN"
DEFAULT_ADMIN_USER = "admin"
SESSION_TTL_SECONDS = 8 * 3600
_PBKDF2_ROUNDS = 200_000
# 登录暴力破解防护：同一来源 + 用户名连续失败达到阈值后临时锁定。
LOGIN_MAX_FAILURES = 5
LOGIN_LOCK_SECONDS = 15 * 60


# --------------------------------------------------------------------------- #
# 口令哈希（慢哈希，对抗字典攻击）
# --------------------------------------------------------------------------- #
def hash_password(raw: str, *, salt: bytes | None = None) -> str:
    salt = salt or secrets.token_bytes(16)
    digest = hashlib.pbkdf2_hmac("sha256", raw.encode("utf-8"), salt, _PBKDF2_ROUNDS)
    return f"pbkdf2_sha256${_PBKDF2_ROUNDS}${salt.hex()}${digest.hex()}"


def verify_password(raw: str, encoded: str) -> bool:
    try:
        algo, rounds, salt_hex, digest_hex = encoded.split("$", 3)
        if algo != "pbkdf2_sha256":
            return False
        candidate = hashlib.pbkdf2_hmac(
            "sha256", raw.encode("utf-8"), bytes.fromhex(salt_hex), int(rounds)
        )
        return hmac.compare_digest(candidate.hex(), digest_hex)
    except Exception:
        return False


# --------------------------------------------------------------------------- #
# 管理员服务
# --------------------------------------------------------------------------- #
class AdminService:
    def __init__(
        self,
        store: Store,
        *,
        initial_password_path: str | Path | None = None,
        setup_token_path: str | Path | None = None,
    ) -> None:
        self.store = store
        self.initial_password_path = Path(initial_password_path or "secrets/admin_initial_password")
        self.setup_token_path = Path(setup_token_path or "secrets/setup_token")
        self._login_failures: dict[tuple[str, str], tuple[int, float]] = {}
        self._login_lock = threading.Lock()

    # -- 首次初始化 ---------------------------------------------------------
    def bootstrap_if_empty(self) -> bool:
        """没有任何管理员时的引导。返回是否创建了管理员。

        - 显式配置了 ADMIN_USERNAME / ADMIN_PASSWORD（脚本化部署）：沿用旧行为，
          启动时直接建管理员，未给口令时仍生成随机口令写 secrets/admin_initial_password。
        - 两者都没配（常规首次部署）：**不自动建管理员**，交给控制台首次访问时
          的「设置管理员」向导（POST /setup），由用户自己填用户名和口令。
        """
        if self.store.list_admin_users():
            return False
        user = os.environ.get(ENV_ADMIN_USER, "").strip()
        password = os.environ.get(ENV_ADMIN_PASSWORD, "").strip()
        if not user and not password:
            # 首次安装：留给页面向导，不再往 secrets/ 写随机口令。
            return False
        user = user or DEFAULT_ADMIN_USER
        generated = not password
        if not password:
            password = secrets.token_urlsafe(18)
        self.store.upsert_admin_user(user, hash_password(password), must_change=generated)
        if generated:
            self._write_initial_password(user, password)
        return True

    def needs_setup(self) -> bool:
        """是否仍需在控制台首次设置管理员（库里没有任何管理员）。"""
        return not self.store.list_admin_users()

    def ensure_setup_token(self) -> str | None:
        """首启向导的一次性设置令牌；仅当库里还没有管理员时存在。

        优先用 ``ASR_SETUP_TOKEN`` 环境变量；否则在 secrets 目录生成并落盘（权限 600）。
        这样内网可达的攻击者即使先访问 /setup，没有令牌也无法抢注管理员。
        """
        if not self.needs_setup():
            return None
        configured = os.environ.get(ENV_SETUP_TOKEN, "").strip()
        if configured:
            return configured
        target = self.setup_token_path
        if target.is_file():
            existing = target.read_text(encoding="utf-8").strip()
            if existing:
                return existing
            target.unlink()
        token = secrets.token_urlsafe(24)
        target.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        try:
            os.write(fd, token.encode("utf-8") + b"\n")
        finally:
            os.close(fd)
        try:
            os.chmod(target, 0o600)
        except OSError:
            pass
        logger.info("已生成首启设置令牌，请从 %s 读取后填入控制台向导", target)
        return token

    def validate_setup_token(self, token: Any) -> bool:
        expected = self.ensure_setup_token()
        if not expected or not token:
            return False
        return hmac.compare_digest(str(token).encode("utf-8"), expected.encode("utf-8"))

    def _clear_setup_token(self) -> None:
        try:
            self.setup_token_path.unlink(missing_ok=True)
        except OSError:  # pragma: no cover - 清理失败不影响主流程
            pass

    def setup(self, username: str, password: str, setup_token: Any = None) -> dict[str, Any]:
        """首次初始化：校验一次性令牌后，原子地创建管理员并直接建立会话。"""
        if not self.validate_setup_token(setup_token):
            raise Unauthorized("设置令牌无效或缺失，请从 secrets/setup_token 读取")
        username = str(username).strip()
        if not username or len(password) < 8:
            raise Unauthorized("用户名非空且口令至少 8 个字符")
        # 判空与写入在存储层同一锁/事务内完成，杜绝并发 /setup 抢注。
        if not self.store.create_admin_if_none(username, hash_password(password), must_change=False):
            raise Unauthorized("管理员已存在，请直接登录")
        session = self.authenticate(username, password, apply_limit=False)
        if session is None:  # pragma: no cover - 刚写入的用户不应认证失败
            raise Unauthorized("初始化失败，请重试")
        self._clear_setup_token()
        return session

    def _write_initial_password(self, username: str, password: str) -> None:
        target = self.initial_password_path
        target.parent.mkdir(parents=True, exist_ok=True)
        content = f"username: {username}\npassword: {password}\n首次登录后请立即修改口令。\n"
        fd = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        try:
            os.write(fd, content.encode("utf-8"))
        finally:
            os.close(fd)
        try:
            os.chmod(target, 0o600)
        except OSError:
            pass

    # -- 登录 / 会话 --------------------------------------------------------
    @staticmethod
    def _login_key(username: str, ip: str | None) -> tuple[str, str]:
        return (str(username), str(ip or "-"))

    def login_lock_remaining(self, username: str, ip: str | None) -> float:
        """剩余锁定时长（秒）；0 表示未锁定。"""
        key = self._login_key(username, ip)
        with self._login_lock:
            count, until = self._login_failures.get(key, (0, 0.0))
            now = time.time()
            if until and until <= now:
                self._login_failures.pop(key, None)
                return 0.0
            if count >= LOGIN_MAX_FAILURES and until > now:
                return until - now
            return 0.0

    def _record_login_failure(self, username: str, ip: str | None) -> None:
        key = self._login_key(username, ip)
        with self._login_lock:
            count, until = self._login_failures.get(key, (0, 0.0))
            now = time.time()
            if until and until <= now:
                count = 0
            count += 1
            self._login_failures[key] = (count, now + LOGIN_LOCK_SECONDS if count >= LOGIN_MAX_FAILURES else 0.0)

    def _clear_login_failures(self, username: str, ip: str | None) -> None:
        with self._login_lock:
            self._login_failures.pop(self._login_key(username, ip), None)

    def authenticate(
        self, username: str, password: str, *, ip: str | None = None, apply_limit: bool = True
    ) -> dict[str, Any] | None:
        """校验口令并签发会话。apply_limit=False 仅供首启向导内部使用。"""
        if apply_limit and self.login_lock_remaining(username, ip) > 0:
            return None
        user = self.store.get_admin_user(username)
        if user is None or not verify_password(password, user["password_hash"]):
            if apply_limit:
                self._record_login_failure(username, ip)
            return None
        if apply_limit:
            self._clear_login_failures(username, ip)
        token = secrets.token_urlsafe(32)
        expires = int(time.time()) + SESSION_TTL_SECONDS
        self.store.create_session(token, username, expires)
        return {"token": token, "username": username, "expires_at": expires, "must_change": user["must_change"]}

    def validate_session(self, token: str | None) -> dict[str, Any] | None:
        if not token:
            return None
        session = self.store.get_session(token)
        if session is None:
            return None
        if int(session["expires_at"]) <= int(time.time()):
            self.store.delete_session(token)
            return None
        user = self.store.get_admin_user(session["username"])
        if user is None:
            self.store.delete_session(token)
            return None
        return {
            "username": session["username"],
            "token": token,
            "must_change": bool(user["must_change"]),
        }

    def logout(self, token: str | None) -> None:
        if token:
            self.store.delete_session(token)

    def change_password(
        self, username: str, old: str, new: str, *, keep_session_token: str | None = None
    ) -> bool:
        user = self.store.get_admin_user(username)
        if user is None or not verify_password(old, user["password_hash"]):
            return False
        if len(new) < 8:
            raise Unauthorized("新口令至少需要 8 个字符")
        self.store.upsert_admin_user(username, hash_password(new), must_change=False)
        self.store.delete_user_sessions_except(username, keep_token=keep_session_token)
        return True

    # -- 管理接口 -----------------------------------------------------------
    def list_users(self) -> list[dict[str, Any]]:
        return self.store.list_admin_users()

    def add_user(self, username: str, password: str) -> dict[str, Any]:
        if not username or len(password) < 8:
            raise Unauthorized("用户名非空且口令至少 8 个字符")
        self.store.upsert_admin_user(username, hash_password(password), must_change=False)
        return {"username": username, "created": True}

    def remove_user(self, username: str) -> bool:
        return self.store.delete_admin_user(username)
