"""Authentication, rate-limited login, signed session cookies, CSRF tokens, and optional TOTP 2FA."""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import secrets
import time
from datetime import timedelta
from typing import Any

from fastapi import HTTPException, Request, Response, status

from taza_khabari.config import now_utc, parse_iso
from taza_khabari.db.crypto import verify_password, verify_totp
from taza_khabari.db.repository import Repository

SESSION_COOKIE = "tk_admin_session"
SESSION_TTL_SEC = 86400 * 7  # 7 days
MAX_LOGIN_FAILS = 5
LOCK_MINUTES = 15


def _b64u_encode(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def _b64u_decode(txt: str) -> bytes:
    pad = "=" * ((4 - len(txt) % 4) % 4)
    return base64.urlsafe_b64decode(txt + pad)


def sign_session(payload: dict[str, Any], secret: str) -> str:
    body = _b64u_encode(json.dumps(payload, separators=(",", ":")).encode("utf-8"))
    sig = hmac.new(secret.encode("utf-8"), body.encode("ascii"), hashlib.sha256).digest()
    return f"{body}.{_b64u_encode(sig)}"


def verify_session(token: str, secret: str) -> dict[str, Any] | None:
    if not token or "." not in token:
        return None
    try:
        body, sig_b64 = token.split(".", 1)
        expected_sig = hmac.new(secret.encode("utf-8"), body.encode("ascii"), hashlib.sha256).digest()
        if not hmac.compare_digest(_b64u_decode(sig_b64), expected_sig):
            return None
        payload = json.loads(_b64u_decode(body).decode("utf-8"))
        if int(payload.get("exp", 0)) < int(time.time()):
            return None
        return payload
    except Exception:
        return None


def make_csrf_token(session_payload: dict[str, Any], secret: str) -> str:
    seed = str(session_payload.get("csrf", ""))
    if not seed:
        return ""
    mac = hmac.new(secret.encode("utf-8"), f"csrf:{seed}".encode(), hashlib.sha256).hexdigest()
    return mac[:32]


def verify_csrf(request: Request, form_token: str | None, secret: str) -> None:
    """Validate CSRF token submitted via form or X-CSRF-Token header."""
    sess = getattr(request.state, "admin_session", None)
    if not sess:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Session missing")
    expected = make_csrf_token(sess, secret)
    supplied = form_token or request.headers.get("X-CSRF-Token", "")
    if not expected or not supplied or not hmac.compare_digest(expected, supplied):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Invalid CSRF token")


def check_rate_limit(repo: Repository, ip: str) -> tuple[bool, int]:
    """Return (allowed, retry_minutes) for login rate limiting."""
    row = repo.fetch_one("SELECT * FROM login_attempts WHERE ip = ?", (ip,))
    if not row or not row.get("locked_until"):
        return True, 0
    locked_dt = parse_iso(row["locked_until"])
    now = now_utc()
    if locked_dt and locked_dt > now:
        mins = max(1, int((locked_dt - now).total_seconds() // 60) + 1)
        return False, mins
    return True, 0


def record_login_result(repo: Repository, ip: str, success: bool) -> None:
    if success:
        with repo.tx() as conn:
            conn.execute("DELETE FROM login_attempts WHERE ip = ?", (ip,))
        return
    row = repo.fetch_one("SELECT fail_count FROM login_attempts WHERE ip = ?", (ip,))
    fails = (int(row["fail_count"]) if row else 0) + 1
    locked_until = (
        (now_utc() + timedelta(minutes=LOCK_MINUTES)).isoformat() if fails >= MAX_LOGIN_FAILS else None
    )
    with repo.tx() as conn:
        conn.execute(
            """
            INSERT INTO login_attempts (ip, fail_count, locked_until)
            VALUES (?, ?, ?)
            ON CONFLICT(ip) DO UPDATE SET fail_count = excluded.fail_count, locked_until = excluded.locked_until
            """,
            (ip, fails, locked_until),
        )


def authenticate_admin(
    repo: Repository,
    *,
    username: str,
    password: str,
    totp_code: str = "",
) -> tuple[bool, str, dict[str, Any] | None]:
    user = repo.get_user_by_username(username.strip())
    if not user or not verify_password(password, user["password_hash"]):
        return False, "Invalid username or password.", None
    if user.get("totp_enabled"):
        secret_b32 = repo.get_user_totp_secret(int(user["id"]))
        if not totp_code.strip():
            return False, "2FA_REQUIRED", None
        if not verify_totp(secret_b32, totp_code):
            return False, "Invalid 2FA authenticator code.", None
    return True, "", user


def set_session_cookie(response: Response, username: str, user_id: int, secret: str, secure: bool = False) -> str:
    payload = {
        "uid": user_id,
        "sub": username,
        "csrf": secrets.token_hex(16),
        "exp": int(time.time()) + SESSION_TTL_SEC,
    }
    token = sign_session(payload, secret)
    response.set_cookie(
        key=SESSION_COOKIE,
        value=token,
        max_age=SESSION_TTL_SEC,
        httponly=True,
        samesite="lax",
        secure=secure,
        path="/",
    )
    return token


def clear_session_cookie(response: Response) -> None:
    response.delete_cookie(SESSION_COOKIE, path="/")


def get_current_admin(request: Request, secret: str) -> dict[str, Any] | None:
    token = request.cookies.get(SESSION_COOKIE, "")
    sess = verify_session(token, secret)
    if sess:
        request.state.admin_session = sess
    return sess
