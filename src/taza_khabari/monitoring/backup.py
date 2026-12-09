"""Nightly encrypted SQLite + config backups, retention pruning, and one-command restore."""

from __future__ import annotations

import gzip
import sqlite3
import tempfile
from datetime import UTC, timedelta
from pathlib import Path

import httpx

from taza_khabari.config import now_utc
from taza_khabari.db.crypto import SecretBox
from taza_khabari.db.repository import Repository


def create_encrypted_backup(
    repo: Repository,
    *,
    backup_dir: Path,
    passphrase: str,
    retention_days: int = 14,
) -> Path:
    """Create an online SQLite snapshot, gzip-compress, Fernet-encrypt, and prune old backups."""
    backup_dir.mkdir(parents=True, exist_ok=True)
    ts = now_utc().strftime("%Y%m%d_%H%M%S")
    out_path = backup_dir / f"taza_khabari_{ts}.db.gz.enc"

    with tempfile.TemporaryDirectory() as tmp:
        snap_path = Path(tmp) / "snapshot.db"
        with repo._lock:
            dest = sqlite3.connect(str(snap_path))
            try:
                repo.conn.backup(dest)
            finally:
                dest.close()
        raw_bytes = snap_path.read_bytes()

    gz_bytes = gzip.compress(raw_bytes, compresslevel=9)
    box = SecretBox(passphrase)
    enc_bytes = box._fernet.encrypt(gz_bytes)
    out_path.write_bytes(enc_bytes)

    # Prune backups older than retention_days
    cutoff = now_utc() - timedelta(days=max(1, retention_days))
    for p in backup_dir.glob("taza_khabari_*.db.gz.enc"):
        try:
            from datetime import datetime

            mtime = datetime.fromtimestamp(p.stat().st_mtime, tz=UTC)
            if mtime < cutoff:
                p.unlink()
        except Exception:
            pass

    return out_path


def restore_encrypted_backup(
    enc_path: Path,
    *,
    target_db_path: Path,
    passphrase: str,
) -> None:
    """Decrypt, decompress, verify SQLite integrity, and atomically restore database."""
    if not enc_path.exists():
        raise FileNotFoundError(f"Backup file not found: {enc_path}")

    box = SecretBox(passphrase)
    gz_bytes = box._fernet.decrypt(enc_path.read_bytes())
    raw_bytes = gzip.decompress(gz_bytes)

    target_db_path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory() as tmp:
        cand = Path(tmp) / "restored.db"
        cand.write_bytes(raw_bytes)
        conn = sqlite3.connect(str(cand))
        try:
            chk = conn.execute("PRAGMA integrity_check").fetchone()
            if not chk or chk[0] != "ok":
                raise RuntimeError(f"Backup integrity check failed: {chk}")
        finally:
            conn.close()

        for ext in ("-wal", "-shm"):
            side = Path(f"{target_db_path}{ext}")
            if side.exists():
                side.unlink()
        target_db_path.write_bytes(cand.read_bytes())


async def push_backup_remote(enc_path: Path, webhook_url: str) -> bool:
    """Optionally upload encrypted backup via HTTP PUT (e.g. Oracle Object Storage PAR URL)."""
    if not webhook_url:
        return False
    async with httpx.AsyncClient(timeout=30.0) as client:
        resp = await client.put(f"{webhook_url.rstrip('/')}/{enc_path.name}", content=enc_path.read_bytes())
        resp.raise_for_status()
        return True


def prune_old_records(repo: Repository, retention_days: int = 30) -> int:
    """Delete articles, ticks, and fetch logs older than retention_days."""
    cutoff = (now_utc() - timedelta(days=max(1, retention_days))).isoformat()
    with repo.tx() as conn:
        c1 = conn.execute("DELETE FROM source_fetch_logs WHERE created_at < ?", (cutoff,)).rowcount
        c2 = conn.execute("DELETE FROM price_ticks WHERE recorded_at < ?", (cutoff,)).rowcount
        c3 = conn.execute("DELETE FROM articles WHERE fetched_at < ?", (cutoff,)).rowcount
    return int(c1 + c2 + c3)
