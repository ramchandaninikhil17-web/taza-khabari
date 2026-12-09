"""Telegram Bot API adapter (long polling, inline keyboards, rate-limit backoff)."""

from __future__ import annotations

import asyncio
import json
from datetime import timedelta
from typing import Any

import httpx

from taza_khabari.channels.base import DeliveryResult
from taza_khabari.channels.commands import CommandRouter
from taza_khabari.config import Settings, now_utc
from taza_khabari.db.repository import Repository
from taza_khabari.logging_setup import get_logger
from taza_khabari.pipeline.engine import PipelineEngine

log = get_logger("channels.telegram")


def split_telegram_text(text: str, max_len: int = 4096) -> list[str]:
    """Split text cleanly along newlines to respect Telegram's 4096-char limit."""
    if len(text) <= max_len:
        return [text]
    chunks: list[str] = []
    cur = ""
    for line in text.splitlines(keepends=True):
        if len(cur) + len(line) > max_len:
            if cur:
                chunks.append(cur.rstrip())
                cur = ""
            while len(line) > max_len:
                chunks.append(line[:max_len])
                line = line[max_len:]
        cur += line
    if cur:
        chunks.append(cur.rstrip())
    return chunks


def build_main_menu_keyboard() -> dict[str, Any]:
    """One-tap main menu inline buttons inside Telegram."""
    return {
        "inline_keyboard": [
            [
                {"text": "📰 Latest News", "callback_data": "menu:latest"},
                {"text": "🪙 Gold & Silver", "callback_data": "menu:gold"},
            ],
            [
                {"text": "📈 Market Rates", "callback_data": "menu:prices"},
                {"text": "⚙️ Pick My Topics", "callback_data": "menu:topics"},
            ],
            [
                {"text": "📊 Status", "callback_data": "menu:status"},
                {"text": "🧭 Setup Interview", "callback_data": "menu:setup"},
            ],
        ]
    }


def build_topics_toggle_keyboard(categories: list[dict[str, Any]]) -> dict[str, Any]:
    """2-column inline topic toggle grid (all callback_data <= 16 bytes)."""
    rows: list[list[dict[str, str]]] = []
    cur_row: list[dict[str, str]] = []
    for c in categories[:16]:
        mark = "✅" if c["enabled"] else "⚪"
        cur_row.append(
            {
                "text": f"{mark} {c['emoji']} {c['name'][:18]}",
                "callback_data": f"tog:{c['id']}",
            }
        )
        if len(cur_row) == 2:
            rows.append(cur_row)
            cur_row = []
    if cur_row:
        rows.append(cur_row)
    return {"inline_keyboard": rows}


def build_alert_keyboard(alert_id: int) -> dict[str, Any]:
    """Build compact inline keyboard keeping all callback_data strictly <= 64 bytes."""
    return {
        "inline_keyboard": [
            [
                {"text": "👍", "callback_data": f"fb:up:{alert_id}"},
                {"text": "👎", "callback_data": f"fb:dn:{alert_id}"},
                {"text": "➕ More", "callback_data": f"fb:more:{alert_id}"},
                {"text": "➖ Less", "callback_data": f"fb:less:{alert_id}"},
            ],
            [
                {"text": "🔇 Mute Src", "callback_data": f"fb:mute_src:{alert_id}"},
                {"text": "🏷️ Wrong Cat", "callback_data": f"fb:wrong:{alert_id}"},
                {"text": "⏰ Snooze 1h", "callback_data": f"snz:1h:{alert_id}"},
            ],
            [
                {"text": "📰 Sources", "callback_data": f"src:{alert_id}"},
                {"text": "❓ Why", "callback_data": f"why:{alert_id}"},
            ],
        ]
    }


class TelegramAdapter:
    """Async Telegram Bot API client supporting long polling and inline callbacks."""

    name = "telegram"

    def __init__(
        self,
        repo: Repository,
        engine: PipelineEngine,
        cmd_router: CommandRouter,
        settings: Settings,
        *,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self.repo = repo
        self.engine = engine
        self.cmd_router = cmd_router
        self.settings = settings
        self.transport = transport
        self._offset: int = int(repo.get_setting("telegram_update_offset", 0) or 0)

    def _token(self) -> str:
        return str(self.repo.get_setting("telegram_bot_token", self.settings.telegram_bot_token) or "").strip()

    def _chat_id(self) -> str:
        return str(self.repo.get_setting("telegram_chat_id", self.settings.telegram_chat_id) or "").strip()

    def is_enabled(self) -> bool:
        enabled_flag = self.repo.get_setting("telegram_enabled", self.settings.telegram_enabled)
        return bool(enabled_flag and self._token() and self._chat_id())

    def _client(self) -> httpx.AsyncClient:
        return httpx.AsyncClient(transport=self.transport, timeout=35.0)

    async def _api_call(self, method: str, payload: dict[str, Any]) -> dict[str, Any]:
        token = self._token()
        if not token:
            raise ValueError("Telegram bot token not configured")
        url = f"https://api.telegram.org/bot{token}/{method}"
        async with self._client() as client:
            for attempt in range(2):
                resp = await client.post(url, json=payload)
                if resp.status_code == 429:
                    data = resp.json()
                    retry_after = int(data.get("parameters", {}).get("retry_after", 2))
                    if attempt == 0:
                        await asyncio.sleep(min(retry_after, 30))
                        continue
                if resp.status_code >= 400:
                    desc = ""
                    try:
                        err_data = resp.json()
                        desc = str(err_data.get("description") or "")
                    except Exception:
                        desc = resp.text[:160]
                    if desc:
                        raise httpx.HTTPStatusError(
                            f"Telegram {resp.status_code}: {desc}",
                            request=resp.request,
                            response=resp,
                        )
                resp.raise_for_status()
                return resp.json()
        return {"ok": False}

    async def send_alert(self, alert: dict[str, Any]) -> DeliveryResult:
        chat_id = self._chat_id()
        if not chat_id or not self._token():
            return DeliveryResult(ok=False, status="skipped", error="Telegram credentials missing")
        tg_cfg = self.repo.get_setting("telegram_config", {}) or {}
        include_buttons = bool(tg_cfg.get("include_inline_buttons", True))
        disable_preview = bool(tg_cfg.get("disable_web_page_preview", True))
        silent_normal = bool(tg_cfg.get("silent_normal_alerts", False))
        is_silent = silent_normal and str(alert.get("alert_level", "")) == "normal"

        chunks = split_telegram_text(alert["body_text"])
        last_msg_id = ""
        try:
            for idx, chunk in enumerate(chunks):
                payload: dict[str, Any] = {
                    "chat_id": chat_id,
                    "text": chunk,
                    "disable_web_page_preview": disable_preview,
                }
                if is_silent:
                    payload["disable_notification"] = True
                if include_buttons and idx == len(chunks) - 1 and alert.get("id"):
                    payload["reply_markup"] = build_alert_keyboard(int(alert["id"]))
                res = await self._api_call("sendMessage", payload)
                last_msg_id = str(res.get("result", {}).get("message_id", ""))
            self.repo.increment_channel_usage("telegram", kind="service", month_key=now_utc().strftime("%Y-%m"))
            return DeliveryResult(ok=True, status="sent", external_id=last_msg_id)
        except Exception as exc:
            return DeliveryResult(ok=False, status="failed", error=f"{type(exc).__name__}: {exc}")

    async def send_text(
        self,
        text: str,
        chat_id: str | None = None,
        reply_markup: dict[str, Any] | None = None,
        *,
        disable_web_page_preview: bool | None = None,
        disable_notification: bool = False,
    ) -> DeliveryResult:
        target = chat_id or self._chat_id()
        if not target or not self._token():
            return DeliveryResult(ok=False, status="skipped", error="Telegram credentials missing")
        tg_cfg = self.repo.get_setting("telegram_config", {}) or {}
        disable_preview = (
            bool(tg_cfg.get("disable_web_page_preview", True))
            if disable_web_page_preview is None
            else disable_web_page_preview
        )
        chunks = split_telegram_text(text)
        last_msg_id = ""
        try:
            for idx, chunk in enumerate(chunks):
                payload: dict[str, Any] = {
                    "chat_id": target,
                    "text": chunk,
                    "disable_web_page_preview": disable_preview,
                }
                if disable_notification:
                    payload["disable_notification"] = True
                if reply_markup and idx == len(chunks) - 1:
                    payload["reply_markup"] = reply_markup
                res = await self._api_call("sendMessage", payload)
                last_msg_id = str(res.get("result", {}).get("message_id", ""))
            return DeliveryResult(ok=True, status="sent", external_id=last_msg_id)
        except Exception as exc:
            return DeliveryResult(ok=False, status="failed", error=f"{type(exc).__name__}: {exc}")

    async def send_test(self) -> DeliveryResult:
        return await self.send_text("💎 Taza Khabari: Telegram channel test succeeded! Sach. Sabse pehle.")

    async def health_check(self) -> tuple[bool, str]:
        if not self._token():
            return False, "Bot token missing"
        try:
            res = await self._api_call("getMe", {})
            uname = res.get("result", {}).get("username", "ok")
            return True, f"@{uname}"
        except Exception as exc:
            return False, f"{type(exc).__name__}: {exc}"

    async def poll_updates_once(self) -> int:
        """Fetch and handle pending Telegram messages & inline button callbacks."""
        if not self.is_enabled():
            return 0
        try:
            res = await self._api_call(
                "getUpdates",
                {"offset": self._offset + 1, "timeout": 10, "limit": 50},
            )
        except Exception as exc:
            log.warning("telegram_poll_error", error=str(exc))
            return 0

        updates = res.get("result", [])
        count = 0
        for upd in updates:
            uid = int(upd["update_id"])
            if uid > self._offset:
                self._offset = uid
                self.repo.set_setting("telegram_update_offset", self._offset, audit=False)

            if not self.repo.record_inbound_once("telegram", str(uid), "tg", json.dumps(upd)[:200]):
                continue

            if "message" in upd:
                await self._handle_message(upd["message"])
                count += 1
            elif "callback_query" in upd:
                await self._handle_callback(upd["callback_query"])
                count += 1
        return count

    async def _handle_message(self, msg: dict[str, Any]) -> None:
        chat_id = str(msg.get("chat", {}).get("id", ""))
        allowed_chat = self._chat_id()
        if allowed_chat and chat_id != allowed_chat:
            return
        text = (msg.get("text") or "").strip()
        if not text:
            return
        self.repo.touch_channel_inbound("telegram")

        # Check active interactive interview / pending confirmation first if Phase 3 module loaded
        try:
            from taza_khabari.rules.interview import handle_telegram_interview_reply

            handled, reply_msg = handle_telegram_interview_reply(self.repo, text)
            if handled:
                await self.send_text(reply_msg, chat_id=chat_id)
                return
        except ImportError:
            pass

        reply = self.cmd_router.handle(text, channel="telegram", sender=chat_id)
        low = text.lstrip("/").strip().lower()
        markup = (
            build_main_menu_keyboard()
            if low in ("start", "hi", "hello", "menu", "help", "madad")
            else None
        )
        if low in ("start", "hi", "hello", "menu"):
            reply = (
                "💎 Namaste! Welcome to Taza Khabari (Sach. Sabse pehle.)\n"
                "Tap any button below, tap ⚙️ Pick My Topics to choose your news, or type any question!"
            )
        await self.send_text(reply, chat_id=chat_id, reply_markup=markup)

    async def _handle_callback(self, cb: dict[str, Any]) -> None:
        cb_id = cb["id"]
        data = cb.get("data", "")
        msg_obj = cb.get("message", {})
        chat_id = str(msg_obj.get("chat", {}).get("id", "") or self._chat_id())
        msg_id = msg_obj.get("message_id")
        notice = "Done"

        parts = data.split(":")
        try:
            if parts[0] == "menu" and len(parts) == 2:
                action = parts[1]
                if action == "topics":
                    cats = self.repo.list_categories()
                    await self.send_text(
                        "⚙️ Tap any topic below to turn it ✅ ON or ⚪ OFF:",
                        chat_id=chat_id,
                        reply_markup=build_topics_toggle_keyboard(cats),
                    )
                    notice = "Opened topic picker"
                elif action in ("latest", "gold", "prices", "status", "setup"):
                    cmd = "price" if action == "prices" else action
                    reply = self.cmd_router.handle(cmd, channel="telegram", sender=chat_id)
                    await self.send_text(reply, chat_id=chat_id)
                    notice = "Sent"
            elif parts[0] == "tog" and len(parts) == 2 and parts[1].isdigit():
                cid = int(parts[1])
                cat = self.repo.get_category(category_id=cid)
                if cat:
                    new_state = not bool(cat["enabled"])
                    self.repo.toggle_category(cid, new_state, actor="telegram:menu")
                    cats = self.repo.list_categories()
                    if msg_id:
                        await self._api_call(
                            "editMessageReplyMarkup",
                            {
                                "chat_id": chat_id,
                                "message_id": msg_id,
                                "reply_markup": build_topics_toggle_keyboard(cats),
                            },
                        )
                    notice = f"{cat['name']}: {'ON ✅' if new_state else 'OFF ⚪'}"
            elif parts[0] == "why" and len(parts) == 2:
                reply = self.engine.explain_why(parts[1])
                await self.send_text(reply, chat_id=chat_id)
                notice = "Explanation sent"
            elif parts[0] == "src" and len(parts) == 2:
                alert = self.repo.get_alert(int(parts[1]))
                if alert and alert.get("cluster_id"):
                    arts = self.repo.get_cluster_articles(int(alert["cluster_id"]))
                    lines = ["📰 Sources for this story:"] + [
                        f"• [Tier {a['source_tier']}] {a['source_name']}: {a['url']}" for a in arts
                    ]
                    await self.send_text("\n".join(lines), chat_id=chat_id)
                notice = "Sources listed"
            elif parts[0] == "snz" and len(parts) == 3:
                alert = self.repo.get_alert(int(parts[2]))
                until = (now_utc() + timedelta(hours=1)).isoformat()
                if alert and alert.get("topic_slug"):
                    for r in self.repo.list_rules():
                        if r.get("topic_slug") == alert["topic_slug"]:
                            r["snoozed_until"] = until
                            self.repo.upsert_rule(r, actor="telegram:button")
                notice = "Snoozed topic 1h"
            elif parts[0] == "fb" and len(parts) == 3:
                action_map = {
                    "up": "thumbs_up",
                    "dn": "thumbs_down",
                    "more": "more_like",
                    "less": "less_like",
                    "mute_src": "mute_source",
                    "wrong": "wrong_category",
                }
                action = action_map.get(parts[1], "thumbs_up")
                alert_id = int(parts[2])
                notice = self._apply_feedback_inline(alert_id, action)
        except Exception as exc:
            notice = f"Error: {exc}"[:60]

        try:
            await self._api_call("answerCallbackQuery", {"callback_query_id": cb_id, "text": notice})
        except Exception:
            pass

    def _apply_feedback_inline(self, alert_id: int, action: str) -> str:
        try:
            from taza_khabari.rules.feedback import record_feedback_action

            return record_feedback_action(self.repo, alert_id=alert_id, action=action)
        except ImportError:
            alert = self.repo.get_alert(alert_id)
            if not alert:
                return "Alert not found"
            delta = 4.0 if action in ("thumbs_up", "more_like") else -4.0
            pos = delta > 0
            if alert.get("topic_slug"):
                self.repo.adjust_feedback_weight(
                    dimension="topic",
                    key=alert["topic_slug"],
                    delta=delta,
                    positive=pos,
                    alert_id=alert_id,
                    reason=f"Telegram {action}",
                )
            return f"Feedback recorded ({action})"
