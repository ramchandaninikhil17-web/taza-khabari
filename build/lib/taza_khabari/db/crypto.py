"""Cryptographic utilities: Fernet secret box, scrypt password hashing, and RFC 6238 TOTP."""

from __future__ import annotations

import base64
import hashlib
import hmac
import secrets
import struct
import time
import urllib.parse

from cryptography.fernet import Fernet, InvalidToken


def derive_fernet_key(secret: str) -> bytes:
    """Derive a deterministic 32-byte URL-safe base64 Fernet key from an arbitrary secret."""
    digest = hashlib.sha256(f"taza-khabari-fernet-v1:{secret}".encode()).digest()
    return base64.urlsafe_b64encode(digest)


class SecretBox:
    """Symmetric authenticated encryption wrapper for secrets stored in SQLite or backups."""

    def __init__(self, secret: str) -> None:
        self._fernet = Fernet(derive_fernet_key(secret))

    def encrypt(self, plaintext: str) -> str:
        """Encrypt plaintext string into UTF-8 Fernet token."""
        if not plaintext:
            return ""
        return self._fernet.encrypt(plaintext.encode("utf-8")).decode("utf-8")

    def decrypt(self, token: str) -> str:
        """Decrypt UTF-8 Fernet token back into plaintext; return '' on invalid/empty."""
        if not token:
            return ""
        try:
            return self._fernet.decrypt(token.encode("utf-8")).decode("utf-8")
        except InvalidToken:
            return ""


def hash_password(password: str) -> str:
    """Hash a password with scrypt and a random 16-byte salt."""
    salt = secrets.token_bytes(16)
    derived = hashlib.scrypt(password.encode("utf-8"), salt=salt, n=2**14, r=8, p=1, dklen=32)
    return f"scrypt$16384$8$1${base64.b64encode(salt).decode()}${base64.b64encode(derived).decode()}"


def verify_password(password: str, stored_hash: str) -> bool:
    """Verify a plaintext password against a stored scrypt hash."""
    if not password or not stored_hash or not stored_hash.startswith("scrypt$"):
        return False
    parts = stored_hash.split("$")
    if len(parts) != 6:
        return False
    try:
        _, n_s, r_s, p_s, salt_b64, key_b64 = parts
        salt = base64.b64decode(salt_b64)
        expected = base64.b64decode(key_b64)
        derived = hashlib.scrypt(
            password.encode("utf-8"),
            salt=salt,
            n=int(n_s),
            r=int(r_s),
            p=int(p_s),
            dklen=len(expected),
        )
        return hmac.compare_digest(derived, expected)
    except Exception:
        return False


def generate_totp_secret() -> str:
    """Generate a random base32 secret compatible with Google Authenticator / Authy."""
    return base64.b32encode(secrets.token_bytes(20)).decode("ascii").rstrip("=")


def _totp_at(secret_b32: str, counter: int, digits: int = 6) -> str:
    padded = secret_b32.upper() + "=" * ((8 - len(secret_b32) % 8) % 8)
    key = base64.b32decode(padded, casefold=True)
    msg = struct.pack(">Q", counter)
    digest = hmac.new(key, msg, hashlib.sha1).digest()
    offset = digest[-1] & 0x0F
    code_int = (struct.unpack(">I", digest[offset : offset + 4])[0] & 0x7FFFFFFF) % (10**digits)
    return str(code_int).zfill(digits)


def totp_now(secret_b32: str, timestamp: float | None = None, step: int = 30) -> str:
    """Return the current 6-digit TOTP code."""
    ts = time.time() if timestamp is None else timestamp
    return _totp_at(secret_b32, int(ts // step))


def verify_totp(secret_b32: str, code: str, window: int = 1, step: int = 30) -> bool:
    """Verify a 6-digit TOTP code allowing +/- `window` steps clock drift."""
    clean = code.strip().replace(" ", "")
    if not clean.isdigit() or len(clean) != 6:
        return False
    current_step = int(time.time() // step)
    return any(
        hmac.compare_digest(_totp_at(secret_b32, current_step + delta), clean)
        for delta in range(-window, window + 1)
    )


def totp_provisioning_uri(secret_b32: str, account: str, issuer: str = "Taza Khabari") -> str:
    """Build standard otpauth:// URI for authenticator apps."""
    label = urllib.parse.quote(f"{issuer}:{account}")
    iss = urllib.parse.quote(issuer)
    return f"otpauth://totp/{label}?secret={secret_b32}&issuer={iss}&digits=6&period=30"
