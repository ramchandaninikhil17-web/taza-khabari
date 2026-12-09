"""Phase 5 tests: self-monitoring watchdog, source outage auto-disable, encrypted backup & restore."""

from __future__ import annotations

import json
from datetime import timedelta
from pathlib import Path

import httpx
import pytest
from cryptography.fernet import InvalidToken
from fastapi.testclient import TestClient

from taza_khabari.channels.commands import CommandRouter
from taza_khabari.channels.telegram import TelegramAdapter
from taza_khabari.config import Settings, now_utc, now_utc_iso
from taza_khabari.db.repository import Repository
from taza_khabari.main import create_app
from taza_khabari.monitoring.backup import create_encrypted_backup, prune_old_records, restore_encrypted_backup
from taza_khabari.monitoring.cloud_sync import GIST_FILENAME, pull_state_from_gist_sync, push_state_to_gist
from taza_khabari.monitoring.health import evaluate_system_health, record_boot_and_check_crash_loop, run_watchdog_once
from taza_khabari.pipeline.engine import PipelineEngine
from taza_khabari.sources.catalogue import seed_initial_catalogue
from taza_khabari.sources.parsers import ParsedEntry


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


async def test_cloud_gist_sync_simple_bot_style_and_quick_customizer(tmp_path: Path) -> None:
    db_src = tmp_path / "src.db"
    db_dst = tmp_path / "fresh_render.db"
    cfg_src = Settings(
        db_path=db_src,
        app_secret="sync-secret-key",
        backup_passphrase="sync-backup-pass",
        admin_username="admin",
        admin_password="custompass99",
        enable_background_workers=False,
    )
    app = create_app(cfg_src)
    with TestClient(app) as client:
        # HEAD /health works for UptimeRobot / cron-job.org
        assert client.head("/health").status_code == 200
        assert client.get("/health").status_code == 200
        assert client.get("/customize", follow_redirects=False).status_code == 302

        client.post("/admin/login", data={"username": "admin", "password": "custompass99"})
        cust_page = client.get("/admin/customize")
        assert cust_page.status_code == 200
        import re

        csrf = re.search(r'name="csrf_token"\s+value="([a-f0-9]+)"', cust_page.text).group(1)

        # Quick add custom topic + simple bot style
        r1 = client.post(
            "/admin/customize/quick-topic",
            data={"csrf_token": csrf, "name": "ISRO Space", "keywords": "isro, gaganyaan", "emoji": "🚀"},
            follow_redirects=False,
        )
        assert r1.status_code == 303
        assert app.state.tk.repo.get_category(slug="isro-space")["enabled"] == 1

        # Verify simple bot message stays compact (no verbose extra summary paragraph)
        t1 = app.state.tk.repo.get_source(slug="rbi-press-releases")
        res = await app.state.tk.engine.process_entry(
            ParsedEntry(
                title="RBI updates Sovereign Gold Bond interest rate schedule",
                url="https://rbi.org.in/sgb-simple-test",
                summary="A very long detailed multi-sentence summary that should be omitted in simple mode.",
                raw_text="A very long detailed multi-sentence summary.",
                published_at=now_utc_iso(),
            ),
            source=t1,
        )
        alert = app.state.tk.repo.get_alert(res["alert_id"])
        assert "very long detailed" not in alert["body_text"]
        assert "Confirmed by: RBI Press Releases" in alert["body_text"]

        # Test Telegram one-tap menu & inline topic toggle
        tg_calls: list[tuple[str, dict]] = []

        def tg_menu_handler(req: httpx.Request) -> httpx.Response:
            payload = json.loads(req.content.decode())
            tg_calls.append((req.url.path.split("/")[-1], payload))
            if req.url.path.endswith("/getUpdates"):
                return httpx.Response(
                    200,
                    json={
                        "ok": True,
                        "result": [
                            {"update_id": 501, "message": {"chat": {"id": 777}, "text": "/start"}},
                            {
                                "update_id": 502,
                                "callback_query": {
                                    "id": "cb_menu",
                                    "data": "menu:topics",
                                    "message": {"message_id": 10, "chat": {"id": 777}},
                                },
                            },
                            {
                                "update_id": 503,
                                "callback_query": {
                                    "id": "cb_tog",
                                    "data": "tog:2",
                                    "message": {"message_id": 11, "chat": {"id": 777}},
                                },
                            },
                        ],
                    },
                )
            return httpx.Response(200, json={"ok": True, "result": {"message_id": 99}})

        app.state.tk.repo.set_setting("telegram_enabled", True, audit=False)
        app.state.tk.repo.set_setting("telegram_bot_token", "123:MENU", is_secret=True, audit=False)
        app.state.tk.repo.set_setting("telegram_chat_id", "777", is_secret=True, audit=False)
        tg = TelegramAdapter(
            app.state.tk.repo,
            app.state.tk.engine,
            app.state.tk.cmd_router,
            cfg_src,
            transport=httpx.MockTransport(tg_menu_handler),
        )
        assert await tg.poll_updates_once() == 3
        methods = [m for m, _ in tg_calls]
        assert "sendMessage" in methods
        assert "editMessageReplyMarkup" in methods
        assert app.state.tk.repo.get_category(category_id=2)["enabled"] == 1

    # Push encrypted snapshot to mocked GitHub Gist (auto-creating Gist when ID omitted), then restore
    gist_store: dict[str, str] = {}

    def gist_async_handler(req: httpx.Request) -> httpx.Response:
        assert req.headers.get("Authorization") == "Bearer ghp_test_token"
        payload = json.loads(req.content.decode())
        gist_store[GIST_FILENAME] = payload["files"][GIST_FILENAME]["content"]
        return httpx.Response(201, json={"id": "auto_gist_999"})

    push_res = await push_state_to_gist(
        cfg_src, token_override="ghp_test_token", gist_id_override="", transport=httpx.MockTransport(gist_async_handler)
    )
    assert push_res["ok"] is True
    assert push_res["gist_id"] == "auto_gist_999"
    assert GIST_FILENAME in gist_store
    # Must be encrypted (not plain SQLite)
    assert "ISRO Space" not in gist_store[GIST_FILENAME]

    def gist_sync_handler(_req: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"files": {GIST_FILENAME: {"content": gist_store[GIST_FILENAME]}}})

    cfg_dst = Settings(
        db_path=db_dst,
        app_secret="sync-secret-key",
        backup_passphrase="sync-backup-pass",
        github_sync_token="ghp_test_token",
        github_sync_gist_id="gist123",
        enable_background_workers=False,
    )
    assert pull_state_from_gist_sync(cfg_dst, transport=httpx.MockTransport(gist_sync_handler)) is True
    restored = Repository(db_dst, cfg_dst.app_secret)
    assert restored.get_category(slug="isro-space") is not None
    restored.close()
