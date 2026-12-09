"""Phase 5 tests: self-monitoring watchdog, source outage auto-disable, encrypted backup & restore."""

from __future__ import annotations

import json
from datetime import timedelta
from pathlib import Path

import httpx
import pytest
from cryptography.fernet import InvalidToken

from taza_khabari.channels.commands import CommandRouter
from taza_khabari.channels.telegram import TelegramAdapter
from taza_khabari.config import Settings, now_utc
from taza_khabari.db.repository import Repository
from taza_khabari.monitoring.backup import create_encrypted_backup, prune_old_records, restore_encrypted_backup
from taza_khabari.monitoring.health import evaluate_system_health, record_boot_and_check_crash_loop, run_watchdog_once
from taza_khabari.pipeline.engine import PipelineEngine
from taza_khabari.sources.catalogue import seed_initial_catalogue


@pytest.fixture
def p5_env(tmp_path: Path):
    cfg = Settings(
        db_path=tmp_path / "p5.db",
        backup_dir=tmp_path / "backups",
        app_secret="p5-secret-key-backup",
        backup_passphrase="strong-backup-passphrase",
        telegram_enabled=True,
        telegram_bot_token="123:TG",
        telegram_chat_id="555",
        enable_background_workers=False,
    )
    repo = Repository(cfg.db_path, cfg.app_secret)
    seed_initial_catalogue(repo, cfg)
    engine = PipelineEngine(repo, cfg)
    router = CommandRouter(repo, engine, cfg)
    yield cfg, repo, engine, router
    repo.close()


async def test_watchdog_poll_stall_source_outage_and_self_alert(p5_env) -> None:
    cfg, repo, engine, router = p5_env
    sent: list[str] = []

    def tg_handler(req: httpx.Request) -> httpx.Response:
        if req.url.path.endswith("/sendMessage"):
            sent.append(json.loads(req.content.decode())["text"])
            return httpx.Response(200, json={"ok": True, "result": {"message_id": len(sent)}})
        return httpx.Response(404)

    tg = TelegramAdapter(repo, engine, router, cfg, transport=httpx.MockTransport(tg_handler))

    # Simulate poll stall: started 20 minutes ago with no recent successful poll
    stale_start = (now_utc() - timedelta(minutes=20)).isoformat()
    health = evaluate_system_health(repo, db_path=cfg.db_path, started_at_iso=stale_start)
    assert health["status"] == "degraded"
    assert any("No successful source poll" in i for i in health["issues"])

    # Simulate repeated source failure leading to auto_disabled
    src = repo.get_source(slug="zee-business")
    assert src is not None
    newly = False
    for _ in range(10):
        newly = repo.record_source_fetch(
            src["id"], status_code=503, latency_ms=100, items_fetched=0, error="HTTP 503", auto_disable_threshold=10
        )
    assert newly is True
    assert repo.get_source(slug="zee-business")["auto_disabled"] == 1

    # Watchdog sends Telegram self-alert with replacement suggestions
    res = await run_watchdog_once(repo, {"telegram": tg}, db_path=cfg.db_path, started_at_iso=stale_start)
    assert res["status"] == "degraded"
    assert len(sent) == 1
    assert "Self-Monitor Alert" in sent[0]
    assert "alternatives:" in sent[0]

    # Crash loop detection
    assert record_boot_and_check_crash_loop(repo, threshold=3) is False
    assert record_boot_and_check_crash_loop(repo, threshold=3) is False
    assert record_boot_and_check_crash_loop(repo, threshold=3) is True


def test_encrypted_backup_and_restore_roundtrip(p5_env) -> None:
    cfg, repo, _, _ = p5_env
    repo.upsert_category(
        {"slug": "backup-check", "name": "Backup Check", "emoji": "💾", "enabled": True},
        actor="test",
    )
    enc_path = create_encrypted_backup(
        repo,
        backup_dir=cfg.backup_dir,
        passphrase=cfg.backup_passphrase,
        retention_days=7,
    )
    assert enc_path.exists()
    # Encrypted file must not expose plaintext SQLite header
    assert not enc_path.read_bytes().startswith(b"SQLite format 3")

    # Wrong passphrase fails decryption
    with pytest.raises(InvalidToken):
        restore_encrypted_backup(enc_path, target_db_path=cfg.db_path.with_name("bad.db"), passphrase="wrong")

    # Mutate DB by deleting category, then restore from encrypted backup
    cat = repo.get_category(slug="backup-check")
    repo.delete_category(cat["id"], actor="test")
    assert repo.get_category(slug="backup-check") is None

    repo.close()
    restore_encrypted_backup(enc_path, target_db_path=cfg.db_path, passphrase=cfg.backup_passphrase)

    restored_repo = Repository(cfg.db_path, cfg.app_secret)
    assert restored_repo.get_category(slug="backup-check") is not None
    assert prune_old_records(restored_repo, retention_days=30) >= 0
    restored_repo.close()
