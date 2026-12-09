"""Encrypted external cloud state persistence (Private GitHub Gist) for ephemeral free servers."""

from __future__ import annotations

import base64
import gzip
import hashlib
import sqlite3
import tempfile
from pathlib import Path
from typing import Any

import httpx

from taza_khabari.config import Settings, now_utc_iso
from taza_khabari.db.crypto import SecretBox
from taza_khabari.logging_setup import get_logger

log = get_logger("monitoring.cloud_sync")

GIST_FILENAME = "taza_khabari_state.enc"


def _passphrase(settings: Settings) -> str:
    return settings.backup_passphrase or settings.app_secret


def export_encrypted_db_b64(db_path: Path, passphrase: str) -> tuple[str, str]:
    """Snapshot SQLite DB safely, gzip, Fernet-encrypt, and return (base64_text, sha256)."""
    with tempfile.TemporaryDirectory() as tmp:
        snap = Path(tmp) / "snap.db"
        src = sqlite3.connect(str(db_path), timeout=10.0)
        dst = sqlite3.connect(str(snap))
        try:
            src.backup(dst)
        finally:
            dst.close()
            src.close()
        raw = snap.read_bytes()
    gz = gzip.compress(raw, compresslevel=9)
    enc = SecretBox(passphrase)._fernet.encrypt(gz)
    b64 = base64.b64encode(enc).decode("ascii")
    digest = hashlib.sha256(raw).hexdigest()[:16]
    return b64, digest


def restore_encrypted_db_b64(b64_payload: str, target_db_path: Path, passphrase: str) -> None:
    """Decode, decrypt, decompress, verify SQLite integrity, and write target DB."""
    enc = base64.b64decode(b64_payload.strip())
    gz = SecretBox(passphrase)._fernet.decrypt(enc)
    raw = gzip.decompress(gz)

    target_db_path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory() as tmp:
        cand = Path(tmp) / "restored.db"
        cand.write_bytes(raw)
        conn = sqlite3.connect(str(cand))
        try:
            chk = conn.execute("PRAGMA integrity_check").fetchone()
            if not chk or chk[0] != "ok":
                raise RuntimeError(f"Integrity check failed: {chk}")
        finally:
            conn.close()
        for ext in ("-wal", "-shm"):
            side = Path(f"{target_db_path}{ext}")
            if side.exists():
                side.unlink()
        target_db_path.write_bytes(cand.read_bytes())


def pull_state_from_gist_sync(
    settings: Settings,
    *,
    transport: httpx.BaseTransport | None = None,
) -> bool:
    """Restore encrypted SQLite state from a private GitHub Gist if local DB does not exist yet."""
    if not (settings.github_sync_token and settings.github_sync_gist_id):
        return False
    if settings.db_path.exists() and settings.db_path.stat().st_size > 0:
        return False

    url = f"https://api.github.com/gists/{settings.github_sync_gist_id.strip()}"
    headers = {
        "Authorization": f"Bearer {settings.github_sync_token.strip()}",
        "Accept": "application/vnd.github+json",
        "User-Agent": settings.user_agent,
    }
    try:
        with httpx.Client(transport=transport, timeout=20.0) as client:
            resp = client.get(url, headers=headers)
            resp.raise_for_status()
            files = resp.json().get("files", {})
            finfo = files.get(GIST_FILENAME)
            if not finfo or not finfo.get("content"):
                return False
            content = finfo["content"]
            if finfo.get("truncated") and finfo.get("raw_url"):
                raw_resp = client.get(finfo["raw_url"], headers=headers)
                raw_resp.raise_for_status()
                content = raw_resp.text
            restore_encrypted_db_b64(content, settings.db_path, _passphrase(settings))
            log.info("cloud_sync_restored_from_gist", db_path=str(settings.db_path))
            return True
    except Exception as exc:
        log.warning("cloud_sync_pull_failed", error=str(exc))
        return False


async def push_state_to_gist(
    settings: Settings,
    *,
    token_override: str | None = None,
    gist_id_override: str | None = None,
    transport: httpx.AsyncBaseTransport | None = None,
) -> dict[str, Any]:
    """Upload encrypted SQLite snapshot to private GitHub Gist; auto-creates secret Gist if ID omitted."""
    token = (token_override if token_override is not None else settings.github_sync_token or "").strip()
    gist_id = (gist_id_override if gist_id_override is not None else settings.github_sync_gist_id or "").strip()
    if not token:
        return {"ok": False, "reason": "not_configured"}
    if not settings.db_path.exists():
        return {"ok": False, "reason": "db_missing"}

    b64_payload, digest = export_encrypted_db_b64(settings.db_path, _passphrase(settings))
    headers = {
        "Authorization": f"Bearer {token}",
        "Accept": "application/vnd.github+json",
        "User-Agent": settings.user_agent,
    }
    body = {
        "description": f"Taza Khabari encrypted state snapshot ({now_utc_iso()})",
        "files": {GIST_FILENAME: {"content": b64_payload}},
    }
    async with httpx.AsyncClient(transport=transport, timeout=25.0) as client:
        if not gist_id:
            create_resp = await client.post(
                "https://api.github.com/gists",
                headers=headers,
                json={"public": False, **body},
            )
            create_resp.raise_for_status()
            gist_id = str(create_resp.json()["id"])
        else:
            resp = await client.patch(
                f"https://api.github.com/gists/{gist_id}",
                headers=headers,
                json=body,
            )
            resp.raise_for_status()
    log.info("cloud_sync_pushed_to_gist", gist_id=gist_id, sha_prefix=digest, size_chars=len(b64_payload))
    return {"ok": True, "gist_id": gist_id, "digest": digest, "bytes": len(b64_payload)}
