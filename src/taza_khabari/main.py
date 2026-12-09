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
from taza_khabari.config import Settings, get_settings, now_utc_iso
from taza_khabari.db.repository import Repository
from taza_khabari.logging_setup import configure_logging, get_logger
from taza_khabari.pipeline.engine import PipelineEngine
from taza_khabari.sources.catalogue import seed_initial_catalogue
from taza_khabari.web.routes import router as web_router

log = get_logger("main")


class AppState:
    """Shared container for runtime services attached to FastAPI app.state."""

    def __init__(self, settings: Settings) -> None:
        self.settings = settings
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

    def publish_event(self, event_type: str, data: dict[str, Any]) -> None:
        for q in list(self.sse_queues):
            try:
                q.put_nowait({"event": event_type, "data": data})
            except asyncio.QueueFull:
                pass

    async def start_workers(self) -> None:
        if not self.settings.enable_background_workers:
            return
        self._tasks = [
            asyncio.create_task(self._poll_loop(), name="poll_loop"),
            asyncio.create_task(self._telegram_loop(), name="telegram_loop"),
        ]

    async def stop_workers(self) -> None:
        self._stop_event.set()
        for t in self._tasks:
            t.cancel()
        if self._tasks:
            await asyncio.gather(*self._tasks, return_exceptions=True)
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

    @app.get("/health")
    def health() -> dict[str, Any]:
        srcs = state.repo.list_sources(enabled_only=True)
        healthy = sum(1 for s in srcs if not s["last_error"])
        return {
            "status": "ok",
            "app": "Taza Khabari",
            "time_utc": now_utc_iso(),
            "enabled_sources": len(srcs),
            "healthy_sources": healthy,
        }

    return app


app = create_app()
