"""FastAPI application entrypoint and background worker orchestration."""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

from fastapi import FastAPI
from fastapi.staticfiles import StaticFiles

from taza_khabari.admin.routes import router as admin_router
from taza_khabari.channels.commands import CommandRouter
from taza_khabari.channels.dispatcher import AlertDispatcher
from taza_khabari.channels.email_channel import EmailAdapter
from taza_khabari.channels.telegram import TelegramAdapter
from taza_khabari.channels.webpush import WebPushAdapter
from taza_khabari.channels.whatsapp import WhatsAppAdapter
from taza_khabari.config import IST, Settings, get_settings, now_utc, now_utc_iso
from taza_khabari.db.repository import Repository
from taza_khabari.logging_setup import configure_logging, get_logger
from taza_khabari.monitoring.backup import create_encrypted_backup, prune_old_records, push_backup_remote
from taza_khabari.monitoring.cloud_sync import pull_state_from_gist_sync, push_state_to_gist
from taza_khabari.monitoring.health import (
    evaluate_system_health,
    record_boot_and_check_crash_loop,
    run_watchdog_once,
)
from taza_khabari.pipeline.engine import PipelineEngine
from taza_khabari.sources.catalogue import seed_initial_catalogue
from taza_khabari.web.routes import router as web_router

log = get_logger("main")


class AppState:
    """Shared container for runtime services attached to FastAPI app.state."""

    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        # On ephemeral cloud platforms (like Render), pull saved encrypted state before opening DB
        pull_state_from_gist_sync(settings)
        self.repo = Repository(settings.db_path, settings.app_secret)
        seed_initial_catalogue(self.repo, settings)
        self.engine = PipelineEngine(self.repo, settings)
        self.cmd_router = CommandRouter(self.repo, self.engine, settings)
        self.telegram = TelegramAdapter(self.repo, self.engine, self.cmd_router, settings)
        self.whatsapp = WhatsAppAdapter(self.repo, self.cmd_router, settings)
        self.webpush = WebPushAdapter(self.repo, settings)
        self.email = EmailAdapter(self.repo, settings)
        self.adapters: dict[str, Any] = {
            "telegram": self.telegram,
            "whatsapp": self.whatsapp,
            "webpush": self.webpush,
            "email": self.email,
        }
        self.dispatcher = AlertDispatcher(self.repo, self.adapters)
        self.sse_queues: list[asyncio.Queue[dict[str, Any]]] = []
        self._tasks: list[asyncio.Task[None]] = []
        self._stop_event = asyncio.Event()
        self.started_at_iso = now_utc_iso()
        self.crash_loop_detected = record_boot_and_check_crash_loop(self.repo)

    def publish_event(self, event_type: str, data: dict[str, Any]) -> None:
        for q in list(self.sse_queues):
            try:
                q.put_nowait({"event": event_type, "data": data})
            except asyncio.QueueFull:
                pass

    async def start_workers(self) -> None:
        if not self.settings.enable_background_workers:
            return
        if self.crash_loop_detected and self.telegram.is_enabled():
            await self.telegram.send_text("⚠️ Taza Khabari detected rapid restarts (crash-loop guard). Check container logs.")
        self._tasks = [
            asyncio.create_task(self._poll_loop(), name="poll_loop"),
            asyncio.create_task(self._telegram_loop(), name="telegram_loop"),
            asyncio.create_task(self._watchdog_and_backup_loop(), name="watchdog_backup_loop"),
        ]

    async def stop_workers(self) -> None:
        self._stop_event.set()
        for t in self._tasks:
            t.cancel()
        if self._tasks:
            await asyncio.gather(*self._tasks, return_exceptions=True)
        try:
            await push_state_to_gist(self.settings)
        except Exception as exc:
            log.warning("cloud_sync_shutdown_failed", error=str(exc))
        self.repo.close()

    async def _poll_loop(self) -> None:
        while not self._stop_event.is_set():
            try:
                price_res = await self.engine.poll_due_series()
                if price_res:
                    self.publish_event("prices", {"updated": len(price_res)})
                src_res = await self.engine.poll_due_sources()
                if src_res:
                    self.publish_event("feed", {"polled": len(src_res)})
                flushed = await self.dispatcher.flush_pending()
                if flushed:
                    self.publish_event("alerts", {"dispatched": len(flushed)})
                await self.dispatcher.run_due_digests()
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                log.error("poll_loop_error", error=str(exc))
            try:
                await asyncio.wait_for(self._stop_event.wait(), timeout=20.0)
            except TimeoutError:
                pass

    async def _telegram_loop(self) -> None:
        while not self._stop_event.is_set():
            try:
                await self.telegram.poll_updates_once()
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                log.warning("telegram_loop_error", error=str(exc))
            try:
                await asyncio.wait_for(self._stop_event.wait(), timeout=3.0)
            except TimeoutError:
                pass

    async def _watchdog_and_backup_loop(self) -> None:
        while not self._stop_event.is_set():
            try:
                await run_watchdog_once(
                    self.repo,
                    self.adapters,
                    db_path=self.settings.db_path,
                    started_at_iso=self.started_at_iso,
                )
                now_ist = now_utc().astimezone(IST)
                today = now_ist.strftime("%Y-%m-%d")
                sched_hhmm = str(self.repo.get_setting("backup_schedule_ist", "02:30") or "02:30")
                last_bkp_day = self.repo.get_setting("_last_backup_date")
                if last_bkp_day != today and now_ist.strftime("%H:%M") >= sched_hhmm:
                    passphrase = self.settings.backup_passphrase or self.settings.app_secret
                    enc_file = create_encrypted_backup(
                        self.repo,
                        backup_dir=self.settings.backup_dir,
                        passphrase=passphrase,
                        retention_days=self.settings.backup_retention_days,
                    )
                    if self.settings.backup_webhook_url:
                        await push_backup_remote(enc_file, self.settings.backup_webhook_url)
                    retention = 7 if self.settings.lite_mode else int(self.repo.get_setting("retention_days", 30) or 30)
                    prune_old_records(self.repo, retention_days=retention)
                    self.repo.set_setting("_last_backup_date", today, audit=False)
                # Periodic cloud persistence sync every ~10 min if configured
                last_sync = str(self.repo.get_setting("_last_gist_sync_min") or "")
                cur_bucket = now_ist.strftime("%Y-%m-%d-%H-") + str(now_ist.minute // 10)
                gh_tok = str(self.repo.get_setting("github_sync_token", self.settings.github_sync_token) or "")
                gh_gid = str(self.repo.get_setting("github_sync_gist_id", self.settings.github_sync_gist_id) or "")
                if gh_tok and last_sync != cur_bucket:
                    sync_res = await push_state_to_gist(self.settings, token_override=gh_tok, gist_id_override=gh_gid)
                    if sync_res.get("gist_id") and not gh_gid:
                        self.repo.set_setting("github_sync_gist_id", sync_res["gist_id"], actor="system")
                    self.repo.set_setting("_last_gist_sync_min", cur_bucket, audit=False)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                log.warning("watchdog_backup_error", error=str(exc))
            try:
                await asyncio.wait_for(self._stop_event.wait(), timeout=120.0)
            except TimeoutError:
                pass


def create_app(settings: Settings | None = None) -> FastAPI:
    """Create and configure the FastAPI application."""
    cfg = settings or get_settings()
    configure_logging()
    state = AppState(cfg)

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        await state.start_workers()
        yield
        await state.stop_workers()

    app = FastAPI(title="Taza Khabari", version="0.1.0", lifespan=lifespan)
    app.state.tk = state

    static_dir = Path(__file__).resolve().parent / "web" / "static"
    app.mount("/static", StaticFiles(directory=str(static_dir)), name="static")
    app.include_router(admin_router)
    app.include_router(web_router)

    @app.api_route("/health", methods=["GET", "HEAD"])
    def health() -> dict[str, Any]:
        h = evaluate_system_health(
            state.repo,
            db_path=state.settings.db_path,
            started_at_iso=state.started_at_iso,
        )
        return {"app": "Taza Khabari", **h}

    return app


app = create_app()
