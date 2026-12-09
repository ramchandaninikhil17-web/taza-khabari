"""Official Meta WhatsApp Cloud API adapter (v27.0) with 24h window & cost guardrails."""

from __future__ import annotations

import hashlib
import hmac
import json
from datetime import timedelta
from typing import Any

import httpx

from taza_khabari.channels.base import DeliveryResult
from taza_khabari.channels.commands import CommandRouter
from taza_khabari.config import Settings, now_utc, now_utc_iso, parse_iso
from taza_khabari.db.repository import Repository
from taza_khabari.logging_setup import get_logger

log = get_logger("channels.whatsapp")

MONTHLY_FREE_SERVICE_LIMIT = 1000
MONTHLY_WARNING_THRESHOLD = 800


class WhatsAppAdapter:
    """Official Meta WhatsApp Cloud API adapter (never uses unofficial WA libraries)."""

    name = "whatsapp"

    def __init__(
        self,
        repo: Repository,
        cmd_router: CommandRouter,
        settings: Settings,
        *,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self.repo = repo
        self.cmd_router = cmd_router
        self.settings = settings
        self.transport = transport

    def _cfg(self) -> dict[str, str]:
        return {
            "version": str(self.repo.get_setting("whatsapp_api_version", self.settings.whatsapp_api_version) or "v27.0"),
            "token": str(self.repo.get_setting("whatsapp_access_token", self.settings.whatsapp_access_token) or "").strip(),
            "phone_id": str(self.repo.get_setting("whatsapp_phone_number_id", self.settings.whatsapp_phone_number_id) or "").strip(),
            "app_secret": str(self.repo.get_setting("whatsapp_app_secret", self.settings.whatsapp_app_secret) or "").strip(),
            "verify_token": str(self.repo.get_setting("whatsapp_verify_token", self.settings.whatsapp_verify_token) or "").strip(),
            "recipient": str(self.repo.get_setting("whatsapp_recipient_phone", self.settings.whatsapp_recipient_phone) or "").strip(),
            "tpl_name": str(self.repo.get_setting("whatsapp_utility_template_name", self.settings.whatsapp_utility_template_name) or "taza_khabari_alert_prompt"),
            "tpl_lang": str(self.repo.get_setting("whatsapp_utility_template_lang", self.settings.whatsapp_utility_template_lang) or "en"),
        }

    def is_enabled(self) -> bool:
        c = self._cfg()
        enabled_flag = self.repo.get_setting("whatsapp_enabled", self.settings.whatsapp_enabled)
        return bool(enabled_flag and c["token"] and c["phone_id"] and c["recipient"])

    def verify_webhook_challenge(self, mode: str, token: str, challenge: str) -> str | None:
        expected = self._cfg()["verify_token"]
        if mode == "subscribe" and expected and hmac.compare_digest(token, expected):
            return challenge
        return None

    def verify_signature(self, raw_body: bytes, signature_header: str) -> bool:
        """Verify X-Hub-Signature-256 against raw unparsed request body."""
        secret = self._cfg()["app_secret"]
        if not secret:
            return False
        if not signature_header or not signature_header.startswith("sha256="):
            return False
        supplied = signature_header.split("sha256=", 1)[1].strip()
        expected = hmac.new(secret.encode("utf-8"), raw_body, hashlib.sha256).hexdigest()
        return hmac.compare_digest(supplied, expected)

    def is_within_24h_window(self) -> bool:
        state = self.repo.get_channel_state("whatsapp")
        last_in = parse_iso(state.get("last_inbound_at"))
        if not last_in:
            return False
        return (now_utc() - last_in) < timedelta(hours=24)

    async def _post_message(self, payload: dict[str, Any]) -> dict[str, Any]:
        c = self._cfg()
        url = f"https://graph.facebook.com/{c['version']}/{c['phone_id']}/messages"
        headers = {
            "Authorization": f"Bearer {c['token']}",
            "Content-Type": "application/json",
        }
        async with httpx.AsyncClient(transport=self.transport, timeout=15.0) as client:
            resp = await client.post(url, headers=headers, json=payload)
            resp.raise_for_status()
            return resp.json()

    async def _send_freeform(self, to_phone: str, text: str) -> DeliveryResult:
        month_key = now_utc().strftime("%Y-%m")
        payload = {
            "messaging_product": "whatsapp",
            "recipient_type": "individual",
            "to": to_phone,
            "type": "text",
            "text": {"preview_url": False, "body": text[:4096]},
        }
        try:
            res = await self._post_message(payload)
            msg_id = str((res.get("messages") or [{}])[0].get("id", ""))
            total = self.repo.increment_channel_usage("whatsapp", kind="service", month_key=month_key)
            if total >= MONTHLY_WARNING_THRESHOLD:
                log.warning(
                    "whatsapp_monthly_quota_warning",
                    monthly_count=total,
                    free_limit=MONTHLY_FREE_SERVICE_LIMIT,
                )
            return DeliveryResult(ok=True, status="sent", external_id=msg_id)
        except Exception as exc:
            return DeliveryResult(ok=False, status="failed", error=f"{type(exc).__name__}: {exc}")

    async def _send_utility_prompt_once(self, queued_count: int) -> DeliveryResult:
        """Send at most ONE approved utility template prompt per closed-window cycle."""
        state = self.repo.get_channel_state("whatsapp")
        last_prompt = parse_iso(state.get("template_prompt_sent_at"))
        last_in = parse_iso(state.get("last_inbound_at"))
        if last_prompt and (not last_in or last_prompt > last_in):
            # Already prompted since the 24h window closed -> avoid repeat template cost
            return DeliveryResult(ok=True, status="queued", error="Queued (utility prompt already sent)")

        c = self._cfg()
        payload = {
            "messaging_product": "whatsapp",
            "to": c["recipient"],
            "type": "template",
            "template": {
                "name": c["tpl_name"],
                "language": {"code": c["tpl_lang"]},
                "components": [
                    {
                        "type": "body",
                        "parameters": [{"type": "text", "text": str(queued_count)}],
                    }
                ],
            },
        }
        try:
            res = await self._post_message(payload)
            msg_id = str((res.get("messages") or [{}])[0].get("id", ""))
            with self.repo.tx() as conn:
                conn.execute(
                    "UPDATE channel_state SET template_prompt_sent_at = ? WHERE channel = 'whatsapp'",
                    (now_utc_iso(),),
                )
            self.repo.increment_channel_usage("whatsapp", kind="template", month_key=now_utc().strftime("%Y-%m"))
            return DeliveryResult(ok=True, status="queued", external_id=msg_id)
        except Exception as exc:
            return DeliveryResult(ok=False, status="queued", error=f"Template send error: {exc}")

    async def send_alert(self, alert: dict[str, Any]) -> DeliveryResult:
        if not self.is_enabled():
            return DeliveryResult(ok=False, status="skipped", error="WhatsApp disabled or unconfigured")
        c = self._cfg()
        if self.is_within_24h_window():
            return await self._send_freeform(c["recipient"], alert["body_text"])

        queued_cnt = len(self.repo.list_alerts(status="wa_queued", limit=50)) + 1
        return await self._send_utility_prompt_once(queued_cnt)

    async def send_text(self, text: str) -> DeliveryResult:
        if not self.is_enabled():
            return DeliveryResult(ok=False, status="skipped", error="WhatsApp disabled or unconfigured")
        c = self._cfg()
        if not self.is_within_24h_window():
            return DeliveryResult(ok=False, status="queued", error="Outside 24h WhatsApp customer service window")
        return await self._send_freeform(c["recipient"], text)

    async def send_test(self) -> DeliveryResult:
        if not self.is_enabled():
            return DeliveryResult(ok=False, status="skipped", error="WhatsApp credentials missing or disabled")
        if self.is_within_24h_window():
            return await self.send_text("💎 Taza Khabari: WhatsApp Cloud API v27.0 test succeeded!")
        return await self._send_utility_prompt_once(1)

    async def health_check(self) -> tuple[bool, str]:
        if not self.is_enabled():
            return False, "Disabled or missing credentials"
        st = self.repo.get_channel_state("whatsapp")
        used = int(st.get("monthly_service_count", 0)) + int(st.get("monthly_template_count", 0))
        win = "24h window OPEN" if self.is_within_24h_window() else "24h window closed (template queue mode)"
        return True, f"{win} · {used}/{MONTHLY_FREE_SERVICE_LIMIT} msgs this month"

    async def flush_queued_alerts(self) -> int:
        """Deliver all wa_queued alerts inside an active 24h window."""
        if not self.is_enabled() or not self.is_within_24h_window():
            return 0
        c = self._cfg()
        queued = self.repo.list_alerts(status="wa_queued", limit=20)
        sent = 0
        for al in reversed(queued):
            res = await self._send_freeform(c["recipient"], al["body_text"])
            self.repo.update_delivery_status(
                int(al["id"]),
                "whatsapp",
                status=res.status,
                external_message_id=res.external_id,
                error=res.error,
            )
            if res.ok:
                self.repo.mark_alert_status(int(al["id"]), "sent")
                sent += 1
        return sent

    async def handle_webhook_payload(self, raw_body: bytes) -> dict[str, Any]:
        """Process verified Meta webhook payload with idempotency & queued flush."""
        data = json.loads(raw_body.decode("utf-8"))
        processed = 0
        flushed = 0
        for entry in data.get("entry", []):
            for change in entry.get("changes", []):
                val = change.get("value", {})
                for msg in val.get("messages", []):
                    msg_id = str(msg.get("id", ""))
                    sender = str(msg.get("from", ""))
                    body = ""
                    if msg.get("type") == "text":
                        body = (msg.get("text") or {}).get("body", "")
                    elif msg.get("type") == "button":
                        body = (msg.get("button") or {}).get("text", "")
                    if not msg_id or not self.repo.record_inbound_once("whatsapp", msg_id, sender, body):
                        continue

                    self.repo.touch_channel_inbound("whatsapp")
                    with self.repo.tx() as conn:
                        conn.execute("UPDATE channel_state SET template_prompt_sent_at = NULL WHERE channel = 'whatsapp'")
                    processed += 1

                    # Flush any alerts queued while outside the 24h window
                    flushed += await self.flush_queued_alerts()

                    if body.strip() and body.strip().lower() not in ("ok", "yes"):
                        reply = self.cmd_router.handle(body, channel="whatsapp", sender=sender)
                        await self._send_freeform(sender or self._cfg()["recipient"], reply)
                    elif body.strip().lower() in ("ok", "yes") and flushed == 0:
                        await self._send_freeform(
                            sender or self._cfg()["recipient"],
                            "✅ Window open! No queued alerts waiting right now.",
                        )
        return {"processed": processed, "flushed_queued": flushed}
