"""Crash-safe outbox alert dispatcher and scheduled IST digest runner."""

from __future__ import annotations

import json
from typing import Any

from taza_khabari.channels.base import ChannelAdapter, DeliveryResult
from taza_khabari.channels.commands import build_digest_text
from taza_khabari.config import IST, now_utc
from taza_khabari.db.repository import Repository
from taza_khabari.logging_setup import get_logger

log = get_logger("channels.dispatcher")


class AlertDispatcher:
    """Delivers pending outbox alerts idempotently across registered channel adapters."""

    def __init__(self, repo: Repository, adapters: dict[str, ChannelAdapter]) -> None:
        self.repo = repo
        self.adapters = adapters

    async def flush_pending(self, limit: int = 25) -> list[dict[str, Any]]:
        """Dispatch all pending alerts; each channel delivery is idempotently tracked."""
        pending = self.repo.list_alerts(status="pending", limit=limit)
        results: list[dict[str, Any]] = []

        for alert in reversed(pending):  # oldest first
            alert_id = int(alert["id"])
            deliveries = self.repo.fetch_all(
                "SELECT * FROM alert_deliveries WHERE alert_id = ?", (alert_id,)
            )
            by_chan = {d["channel"]: d for d in deliveries}
            channels = alert.get("channels") or ["telegram"]

            any_sent = False
            any_queued = False
            any_failed = False

            for ch_name in channels:
                drow = by_chan.get(ch_name)
                if drow and drow["status"] == "sent":
                    any_sent = True
                    continue
                adapter = self.adapters.get(ch_name)
                if adapter is None or not adapter.is_enabled():
                    self.repo.update_delivery_status(
                        alert_id,
                        ch_name,
                        status="skipped",
                        error="Channel disabled or unconfigured",
                    )
                    continue

                res: DeliveryResult = await adapter.send_alert(alert)
                self.repo.update_delivery_status(
                    alert_id,
                    ch_name,
                    status=res.status,
                    external_message_id=res.external_id,
                    error=res.error,
                )
                if res.status == "sent":
                    any_sent = True
                elif res.status == "queued":
                    any_queued = True
                elif res.status == "failed":
                    any_failed = True

            if any_sent:
                self.repo.mark_alert_status(alert_id, "sent")
            elif any_queued:
                self.repo.mark_alert_status(alert_id, "wa_queued")
            elif any_failed:
                self.repo.mark_alert_status(alert_id, "failed")
            else:
                # All requested channels skipped/disabled
                self.repo.mark_alert_status(alert_id, "sent")

            results.append({"alert_id": alert_id, "sent": any_sent, "queued": any_queued, "failed": any_failed})
        return results

    async def run_due_digests(self) -> int:
        """Check digest_schedule against IST clock and dispatch due digests."""
        now_ist = now_utc().astimezone(IST)
        today_str = now_ist.strftime("%Y-%m-%d")
        hhmm = now_ist.strftime("%H:%M")

        tg_cfg = self.repo.get_setting("telegram_config", {}) or {}
        allow_tg_digest = tg_cfg.get("allow_digest_alerts", True)

        schedules = self.repo.fetch_all("SELECT * FROM digest_schedule WHERE enabled = 1")
        sent_count = 0
        for sched in schedules:
            if sched.get("last_run_date") == today_str:
                continue
            if hhmm < sched["time_ist"]:
                continue
            text = build_digest_text(self.repo, sched.get("topic_slug"))
            channels = json.loads(sched["channels_json"] or '["telegram"]')
            for ch in channels:
                if ch == "telegram" and allow_tg_digest is False:
                    continue
                adapter = self.adapters.get(ch)
                if adapter and adapter.is_enabled():
                    await adapter.send_text(text)
            with self.repo.tx() as conn:
                conn.execute(
                    "UPDATE digest_schedule SET last_run_date = ? WHERE id = ?",
                    (today_str, sched["id"]),
                )
            sent_count += 1
        return sent_count
