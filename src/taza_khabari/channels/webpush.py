"""VAPID Web Push adapter (works on Android Chrome and installed PWAs at Rs 0 cost)."""

from __future__ import annotations

import base64
import json
from typing import Any

from cryptography.hazmat.primitives import serialization
from py_vapid import Vapid
from pywebpush import WebPushException, webpush

from taza_khabari.channels.base import DeliveryResult
from taza_khabari.config import Settings
from taza_khabari.db.repository import Repository


class WebPushAdapter:
    """Delivers browser push notifications using auto-managed VAPID ECDSA keys."""

    name = "webpush"

    def __init__(self, repo: Repository, settings: Settings) -> None:
        self.repo = repo
        self.settings = settings
        self._ensure_vapid_keys()

    def _ensure_vapid_keys(self) -> None:
        pub = self.repo.get_setting("vapid_public_key", self.settings.vapid_public_key)
        priv = self.repo.get_setting("vapid_private_key", self.settings.vapid_private_key)
        if pub and priv:
            return
        v = Vapid()
        v.generate_keys()
        raw_pub = v.public_key.public_bytes(
            serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint
        )
        pub_b64 = base64.urlsafe_b64encode(raw_pub).decode("ascii").rstrip("=")
        priv_pem = v.private_pem().decode("utf-8")
        self.repo.set_setting("vapid_public_key", pub_b64, audit=False)
        self.repo.set_setting("vapid_private_key", priv_pem, is_secret=True, audit=False)

    def public_key(self) -> str:
        return str(self.repo.get_setting("vapid_public_key", self.settings.vapid_public_key) or "")

    def _private_key_pem(self) -> str:
        return str(self.repo.get_setting("vapid_private_key", self.settings.vapid_private_key) or "")

    def is_enabled(self) -> bool:
        subs = self.repo.fetch_one("SELECT COUNT(*) AS cnt FROM push_subscriptions")
        return bool(self.public_key() and self._private_key_pem() and subs and subs["cnt"] > 0)

    def save_subscription(self, endpoint: str, p256dh: str, auth: str, user_agent: str = "") -> None:
        from taza_khabari.config import now_utc_iso

        with self.repo.tx() as conn:
            conn.execute(
                """
                INSERT INTO push_subscriptions (user_id, endpoint, p256dh, auth, user_agent, created_at)
                VALUES (1, ?, ?, ?, ?, ?)
                ON CONFLICT(endpoint) DO UPDATE SET p256dh = excluded.p256dh, auth = excluded.auth
                """,
                (endpoint, p256dh, auth, user_agent[:200], now_utc_iso()),
            )

    def _dispatch_sync(self, sub: dict[str, Any], payload_json: str) -> None:
        webpush(
            subscription_info={
                "endpoint": sub["endpoint"],
                "keys": {"p256dh": sub["p256dh"], "auth": sub["auth"]},
            },
            data=payload_json,
            vapid_private_key=self._private_key_pem(),
            vapid_claims={"sub": self.settings.vapid_subject},
            ttl=300,
        )

    async def send_alert(self, alert: dict[str, Any]) -> DeliveryResult:
        subs = self.repo.fetch_all("SELECT * FROM push_subscriptions")
        if not subs:
            return DeliveryResult(ok=False, status="skipped", error="No browser push subscribers")

        payload = json.dumps(
            {
                "title": f"💎 {alert.get('alert_level', 'news').upper()} | {alert.get('topic_slug', 'Taza Khabari')}",
                "body": alert["headline"],
                "url": "/alerts",
            }
        )
        sent = 0
        last_err = ""
        import asyncio

        for sub in subs:
            try:
                await asyncio.to_thread(self._dispatch_sync, sub, payload)
                sent += 1
            except WebPushException as exc:
                last_err = str(exc)
                if exc.response is not None and exc.response.status_code in (404, 410):
                    with self.repo.tx() as conn:
                        conn.execute("DELETE FROM push_subscriptions WHERE id = ?", (sub["id"],))
            except Exception as exc:
                last_err = f"{type(exc).__name__}: {exc}"

        if sent > 0:
            return DeliveryResult(ok=True, status="sent", external_id=f"subs:{sent}")
        return DeliveryResult(ok=False, status="failed", error=last_err or "Push delivery failed")

    async def send_text(self, text: str) -> DeliveryResult:
        return await self.send_alert({"alert_level": "info", "topic_slug": "System", "headline": text[:200]})

    async def send_test(self) -> DeliveryResult:
        return await self.send_text("💎 Taza Khabari: Web Push test notification!")

    async def health_check(self) -> tuple[bool, str]:
        row = self.repo.fetch_one("SELECT COUNT(*) AS cnt FROM push_subscriptions")
        cnt = int(row["cnt"]) if row else 0
        return bool(self.public_key()), f"{cnt} active subscriber(s)"
