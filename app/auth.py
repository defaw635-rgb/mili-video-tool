from __future__ import annotations

import hashlib
import hmac
import secrets
from datetime import datetime, timedelta
from typing import Any

from fastapi import HTTPException, Request

from .database import Database, now_text


COOKIE_NAME = "smartcut_test_session"
PBKDF2_ITERATIONS = 310_000


def normalize_username(username: str) -> str:
    value = str(username or "").strip()
    if not (2 <= len(value) <= 40) or any(char.isspace() for char in value):
        raise ValueError("用户名需为 2～40 个字符，不能包含空格。")
    return value


def validate_password(password: str) -> None:
    if len(str(password or "")) < 8:
        raise ValueError("密码至少需要 8 个字符。")


def hash_password(password: str) -> str:
    validate_password(password)
    salt = secrets.token_bytes(16)
    digest = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, PBKDF2_ITERATIONS)
    return f"pbkdf2_sha256${PBKDF2_ITERATIONS}${salt.hex()}${digest.hex()}"


def verify_password(password: str, encoded: str) -> bool:
    try:
        algorithm, iterations, salt_hex, digest_hex = encoded.split("$", 3)
        if algorithm != "pbkdf2_sha256":
            return False
        actual = hashlib.pbkdf2_hmac(
            "sha256", password.encode("utf-8"), bytes.fromhex(salt_hex), int(iterations)
        )
        return hmac.compare_digest(actual, bytes.fromhex(digest_hex))
    except Exception:
        return False


class AuthService:
    def __init__(self, database: Database, session_hours: int = 12):
        self.database = database
        self.session_hours = max(1, int(session_hours))

    @staticmethod
    def token_hash(token: str) -> str:
        return hashlib.sha256(token.encode("utf-8")).hexdigest()

    def create_user(self, username: str, password: str, is_admin: bool = False) -> int:
        name = normalize_username(username)
        password_hash = hash_password(password)
        try:
            return self.database.execute(
                "INSERT INTO users(username, password_hash, is_admin, is_enabled, created_at) VALUES (?, ?, ?, 1, ?)",
                (name, password_hash, 1 if is_admin else 0, now_text()),
            )
        except Exception as exc:
            if "UNIQUE" in str(exc).upper():
                raise ValueError("用户名已存在。") from exc
            raise

    def login(self, username: str, password: str) -> tuple[str, str, dict[str, Any]]:
        user = self.database.fetch_one(
            "SELECT * FROM users WHERE username = ? COLLATE NOCASE AND deleted_at IS NULL", (str(username).strip(),)
        )
        if not user or not user["is_enabled"] or not verify_password(password, user["password_hash"]):
            raise ValueError("用户名或密码不正确，或账号已被禁用。")
        token = secrets.token_urlsafe(36)
        csrf = secrets.token_urlsafe(24)
        created = datetime.now().astimezone()
        expires = created + timedelta(hours=self.session_hours)
        self.database.execute(
            """INSERT INTO sessions(user_id, token_hash, csrf_token, created_at, expires_at, last_seen_at)
               VALUES (?, ?, ?, ?, ?, ?)""",
            (
                user["id"], self.token_hash(token), csrf,
                created.isoformat(timespec="seconds"), expires.isoformat(timespec="seconds"),
                created.isoformat(timespec="seconds"),
            ),
        )
        return token, csrf, user

    def logout(self, token: str) -> None:
        if token:
            self.database.execute("DELETE FROM sessions WHERE token_hash = ?", (self.token_hash(token),))

    def session_user(self, token: str) -> dict[str, Any] | None:
        if not token:
            return None
        row = self.database.fetch_one(
            """SELECT u.id, u.username, u.is_admin, u.is_enabled, s.csrf_token, s.expires_at
               FROM sessions s JOIN users u ON u.id=s.user_id
               WHERE s.token_hash=? AND u.deleted_at IS NULL""",
            (self.token_hash(token),),
        )
        if not row or not row["is_enabled"]:
            return None
        try:
            if datetime.fromisoformat(row["expires_at"]) <= datetime.now().astimezone():
                self.logout(token)
                return None
        except Exception:
            return None
        return row

    def request_user(self, request: Request) -> dict[str, Any] | None:
        return self.session_user(request.cookies.get(COOKIE_NAME, ""))

    def require_user(self, request: Request) -> dict[str, Any]:
        user = self.request_user(request)
        if not user:
            raise HTTPException(status_code=401, detail="请先登录。")
        return user

    def require_admin(self, request: Request) -> dict[str, Any]:
        user = self.require_user(request)
        if not user["is_admin"]:
            raise HTTPException(status_code=403, detail="只有管理员可以执行此操作。")
        return user

    def verify_csrf(self, request: Request, user: dict[str, Any]) -> None:
        if not hmac.compare_digest(request.headers.get("X-CSRF-Token", ""), str(user.get("csrf_token", ""))):
            raise HTTPException(status_code=403, detail="页面凭证已失效，请刷新页面后重试。")

