"""Optional SMTP Email channel adapter."""

from __future__ import annotations

import asyncio
import smtplib
from email.message import EmailMessage
from typing import Any

from taza_khabari.channels.base import DeliveryResult
from taza_khabari.config import Settings
from taza_khabari.db.repository import Repository


class EmailAdapter:
    """Sends alert emails via standard STARTTLS SMTP when enabled."""

    name = "email"

    def __init__(self, repo: Repository, settings: Settings) -> None:
        self.repo = repo
        self.settings = settings

    def _cfg(self) -> dict[str, Any]:
        return {
            "enabled": bool(self.repo.get_setting("email_enabled", self.settings.email_enabled)),
            "host": str(self.repo.get_setting("smtp_host", self.settings.smtp_host) or "").strip(),
            "port": int(self.repo.get_setting("smtp_port", self.settings.smtp_port) or 587),
            "username": str(self.repo.get_setting("smtp_username", self.settings.smtp_username) or "").strip(),
            "password": str(self.repo.get_setting("smtp_password", self.settings.smtp_password) or "").strip(),
            "from_addr": str(self.repo.get_setting("smtp_from", self.settings.smtp_from) or "").strip(),
            "to_addr": str(self.repo.get_setting("smtp_to", self.settings.smtp_to) or "").strip(),
        }

    def is_enabled(self) -> bool:
        c = self._cfg()
        return bool(c["enabled"] and c["host"] and c["to_addr"] and (c["from_addr"] or c["username"]))

    def _send_sync(self, subject: str, body: str) -> None:
        c = self._cfg()
        msg = EmailMessage()
        msg["Subject"] = subject
        msg["From"] = c["from_addr"] or c["username"]
        msg["To"] = c["to_addr"]
        msg.set_content(body)
        with smtplib.SMTP(c["host"], c["port"], timeout=15) as server:
            server.starttls()
            if c["username"] and c["password"]:
                server.login(c["username"], c["password"])
            server.send_message(msg)

    async def send_alert(self, alert: dict[str, Any]) -> DeliveryResult:
        if not self.is_enabled():
            return DeliveryResult(ok=False, status="skipped", error="Email disabled or incomplete")
        try:
            subj = f"[Taza Khabari] {alert.get('alert_level', '').upper()}: {alert['headline'][:90]}"
            await asyncio.to_thread(self._send_sync, subj, alert["body_text"])
            return DeliveryResult(ok=True, status="sent", external_id="smtp")
        except Exception as exc:
            return DeliveryResult(ok=False, status="failed", error=f"{type(exc).__name__}: {exc}")

    async def send_text(self, text: str) -> DeliveryResult:
        if not self.is_enabled():
            return DeliveryResult(ok=False, status="skipped", error="Email disabled")
        try:
            await asyncio.to_thread(self._send_sync, "Taza Khabari Notification", text)
            return DeliveryResult(ok=True, status="sent", external_id="smtp")
        except Exception as exc:
            return DeliveryResult(ok=False, status="failed", error=f"{type(exc).__name__}: {exc}")

    async def send_test(self) -> DeliveryResult:
        return await self.send_text("💎 Taza Khabari: SMTP Email channel test succeeded!")

    async def health_check(self) -> tuple[bool, str]:
        return self.is_enabled(), "Configured" if self.is_enabled() else "Disabled"
