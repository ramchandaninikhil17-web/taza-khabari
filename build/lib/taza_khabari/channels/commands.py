"""Shared case-insensitive command router with Hindi/Hinglish aliases."""

from __future__ import annotations

import re
from datetime import timedelta
from typing import Any

from taza_khabari.config import IST, Settings, now_utc, to_tz_str
from taza_khabari.db.repository import Repository
from taza_khabari.pipeline.engine import PipelineEngine

TOPIC_ALIASES: dict[str, str] = {
    "gold": "gold-silver",
    "silver": "gold-silver",
    "sona": "gold-silver",
    "chandi": "gold-silver",
    "bullion": "gold-silver",
    "stocks": "stock-market",
    "stock": "stock-market",
    "share": "stock-market",
    "bazaar": "stock-market",
    "nifty": "stock-market",
    "sensex": "stock-market",
    "rbi": "rbi-economy",
    "economy": "rbi-economy",
    "rates": "rbi-economy",
    "budget": "budget-tax",
    "gst": "budget-tax",
    "tax": "budget-tax",
    "forex": "forex-crude",
    "crude": "forex-crude",
    "oil": "forex-crude",
    "rupee": "forex-crude",
    "crypto": "crypto",
    "bitcoin": "crypto",
    "btc": "crypto",
    "business": "business",
    "politics": "india-politics",
    "election": "india-politics",
    "world": "world-geopolitics",
    "geopolitics": "world-geopolitics",
    "weather": "disasters-weather",
    "disaster": "disasters-weather",
    "mausam": "disasters-weather",
    "schemes": "govt-schemes",
    "sarkar": "govt-schemes",
    "exams": "exams-education",
    "exam": "exams-education",
    "nta": "exams-education",
    "pariksha": "exams-education",
    "tech": "tech-ai",
    "ai": "tech-ai",
    "cricket": "cricket-sports",
    "sports": "cricket-sports",
    "khel": "cricket-sports",
}

ASSET_ALIASES: dict[str, str] = {
    "gold": "gold-inr-10g-est",
    "sona": "gold-inr-10g-est",
    "xau": "gold-xau-usd",
    "ibja": "ibja-gold-999",
    "silver": "silver-xag-usd",
    "chandi": "silver-xag-usd",
    "usdinr": "usd-inr",
    "dollar": "usd-inr",
    "rupee": "usd-inr",
    "nifty": "nifty-50",
    "sensex": "sensex",
    "crude": "brent-crude",
    "brent": "brent-crude",
    "btc": "btc-usd",
    "bitcoin": "btc-usd",
}


def _resolve_topic(repo: Repository, raw_topic: str) -> dict[str, Any] | None:
    key = raw_topic.strip().lower().lstrip("/")
    slug = TOPIC_ALIASES.get(key, key)
    cat = repo.get_category(slug=slug)
    if cat:
        return cat
    for c in repo.list_categories():
        if key in c["slug"].lower() or key in c["name"].lower():
            return c
    return None


def _format_article_list(articles: list[dict[str, Any]], tz_name: str, header: str) -> str:
    if not articles:
        return "I couldn't find verified news on that yet."
    lines = [f"💎 {header}"]
    for i, a in enumerate(articles, 1):
        badge = "✅" if a["verification_status"] == "confirmed" else "🟡"
        t_ist = to_tz_str(a["published_at"], tz_name, "%d %b %H:%M IST")
        lines.append(
            f"{i}. {badge} {a['title']}\n   {a['source_name']} · {t_ist} · score {a['importance_score']}\n   🔗 {a['url']}"
        )
    return "\n".join(lines)


def _format_prices(repo: Repository, asset_query: str = "") -> str:
    series_list = repo.list_numeric_series(enabled_only=True)
    if asset_query:
        slug = ASSET_ALIASES.get(asset_query.lower().strip(), asset_query.lower().strip())
        series_list = [s for s in series_list if slug in s["slug"] or asset_query.lower() in s["name"].lower()]
    if not series_list:
        return f"No price series matched '{asset_query}'."

    lines = ["💎 TAZA KHABARI — Latest Market & Bullion Rates"]
    for s in series_list[:8]:
        ticks = repo.list_price_ticks(s["id"], limit=1)
        if not ticks:
            lines.append(f"• {s['name']}: awaiting first reading")
            continue
        tk = ticks[0]
        badge = "✅" if tk["verified"] else "⚪ unverified"
        ts = to_tz_str(tk["recorded_at"], "Asia/Kolkata", "%H:%M IST")
        lbl = f" [{s['label']}]" if s.get("label") else ""
        lines.append(f"• {s['name']}: {float(tk['value']):,.2f} {tk['unit']} ({badge}, {ts}){lbl}")
    lines.append("ℹ️ Information only, not investment advice.")
    return "\n".join(lines)


def build_digest_text(repo: Repository, topic_slug: str | None = None) -> str:
    """Build scheduled or on-demand digest from queued alerts and recent confirmed stories."""
    queued = [a for a in repo.list_alerts(status="digest_queued", limit=20) if not topic_slug or a["topic_slug"] == topic_slug]
    lines = ["💎 TAZA KHABARI — Verified Digest"]
    if queued:
        lines.append(f"\n📥 Queued Alerts ({len(queued)}):")
        for a in queued[:10]:
            lines.append(f"• [{a['topic_slug']}] {a['headline']}")
            repo.mark_alert_status(a["id"], "sent")
    recent = repo.list_recent_articles(hours=24, topic=topic_slug, verification="confirmed", limit=6)
    if recent:
        lines.append("\n✅ Top Confirmed Stories (24h):")
        for a in recent:
            t_ist = to_tz_str(a["published_at"], "Asia/Kolkata", "%H:%M IST")
            lines.append(f"• {a['title']} ({a['source_name']}, {t_ist})\n  🔗 {a['url']}")
    if not queued and not recent:
        return "Digest is quiet right now — no new verified items to summarize."
    return "\n".join(lines)


class CommandRouter:
    """Executes user text commands consistently across Telegram, WhatsApp, and Web."""

    def __init__(self, repo: Repository, engine: PipelineEngine, settings: Settings) -> None:
        self.repo = repo
        self.engine = engine
        self.settings = settings

    def handle(self, text: str, *, channel: str = "telegram", sender: str = "") -> str:
        """Parse and execute a command or free-text verified search query."""
        raw = (text or "").strip()
        if not raw:
            return self.help_text()
        clean = raw.lstrip("/").strip()
        parts = clean.split()
        cmd = parts[0].lower()
        rest = " ".join(parts[1:]).strip()
        tz = str(self.repo.get_setting("timezone", "Asia/Kolkata"))

        # Hindi / Hinglish command normalization
        alias_cmds = {
            "madad": "help",
            "start": "help",
            "taaza": "latest",
            "taza": "latest",
            "samachar": "latest",
            "bhav": "price",
            "rate": "price",
            "rates": "price",
            "khoj": "search",
            "vishay": "topics",
            "chalu": "track",
            "band": "untrack",
            "kyu": "why",
            "kyon": "why",
            "niyam": "rules",
        }
        cmd = alias_cmds.get(cmd, cmd)

        if cmd == "help":
            return self.help_text()

        if cmd == "latest":
            arts = [
                a for a in self.repo.list_recent_articles(hours=48, limit=30)
                if a["verification_status"] in ("confirmed", "developing")
            ][:5]
            return _format_article_list(arts, tz, "Latest Verified News")

        if cmd == "top":
            n = 5
            if rest.isdigit():
                n = max(1, min(10, int(rest)))
            rows = self.repo.fetch_all(
                """
                SELECT * FROM articles
                WHERE verification_status IN ('confirmed', 'developing')
                ORDER BY importance_score DESC, published_at DESC LIMIT ?
                """,
                (n,),
            )
            return _format_article_list(rows, tz, f"Top {n} Important Verified Stories")

        if cmd == "price":
            if not rest and parts[0].lower().lstrip("/") in ("sona", "chandi"):
                rest = parts[0].lower().lstrip("/")
            return _format_prices(self.repo, rest)

        if cmd in ("sona", "chandi") and not rest:
            return _format_prices(self.repo, cmd) + "\n\n" + _format_article_list(
                self.repo.list_recent_articles(hours=72, topic="gold-silver", verification="confirmed", limit=3),
                tz,
                "Gold & Silver Verified News",
            )

        if cmd == "news":
            if not rest:
                arts = self.repo.list_recent_articles(hours=48, verification="confirmed", limit=5)
                return _format_article_list(arts, tz, "Latest Confirmed News")
            cat = _resolve_topic(self.repo, rest)
            if cat:
                arts = self.repo.list_recent_articles(hours=72, topic=cat["slug"], limit=8)
                arts = [a for a in arts if a["verification_status"] in ("confirmed", "developing")][:5]
                return _format_article_list(arts, tz, f"{cat['emoji']} {cat['name']}")
            hits = self.repo.search_articles_fts(rest, limit=5, verified_only=True)
            return _format_article_list(hits, tz, f"Verified news for '{rest}'")

        if cmd == "search":
            if not rest:
                return "Usage: search <keywords>"
            hits = self.repo.search_articles_fts(rest, limit=5, verified_only=True)
            return _format_article_list(hits, tz, f"Verified Search: {rest}")

        if cmd == "topics":
            cats = self.repo.list_categories()
            lines = ["💎 Topics (ON/OFF in Control Center or use track/untrack):"]
            for c in cats:
                st = "✅ ON" if c["enabled"] else "⚪ OFF"
                lines.append(f"{c['emoji']} {c['name']} (`{c['slug']}`) — {st}")
            return "\n".join(lines)

        if cmd == "track":
            cat = _resolve_topic(self.repo, rest)
            if not cat:
                return f"Topic '{rest}' not found. Send `topics` to see available slugs."
            self.repo.toggle_category(cat["id"], True, actor=f"{channel}:{sender or 'user'}")
            return f"✅ Now tracking {cat['emoji']} {cat['name']} (`{cat['slug']}`)."

        if cmd == "untrack":
            cat = _resolve_topic(self.repo, rest)
            if not cat:
                return f"Topic '{rest}' not found. Send `topics` to see available slugs."
            self.repo.toggle_category(cat["id"], False, actor=f"{channel}:{sender or 'user'}")
            return f"⚪ Stopped alerts for {cat['emoji']} {cat['name']} (`{cat['slug']}`)."

        if cmd == "alerts":
            arg = rest.lower()
            if arg in ("on", "enable", "start"):
                self.repo.set_setting("global_mute_until", None, actor=f"{channel}:{sender or 'user'}")
                return "🔔 Alerts are ON (global mute cleared)."
            if arg in ("off", "disable", "stop"):
                until = (now_utc() + timedelta(days=365)).isoformat()
                self.repo.set_setting("global_mute_until", until, actor=f"{channel}:{sender or 'user'}")
                return "🔕 Non-BREAKING alerts paused (`alerts on` to resume)."
            return "Usage: alerts on | alerts off"

        if cmd == "mute":
            dur = rest.lower() or "1h"
            m = re.match(r"^(\d+)\s*([mh])$", dur)
            if not m:
                return "Usage: mute 1h (or mute 30m, mute 4h)"
            num, unit = int(m.group(1)), m.group(2)
            delta = timedelta(hours=num) if unit == "h" else timedelta(minutes=num)
            until = now_utc() + delta
            self.repo.set_setting("global_mute_until", until.isoformat(), actor=f"{channel}:{sender or 'user'}")
            return f"🔕 Alerts muted until {until.astimezone(IST).strftime('%H:%M IST')} (BREAKING still passes if configured)."

        if cmd == "unmute":
            self.repo.set_setting("global_mute_until", None, actor=f"{channel}:{sender or 'user'}")
            return "🔔 Global mute cleared."

        if cmd == "threshold":
            t_parts = rest.split()
            if len(t_parts) != 2:
                return "Usage: threshold <topic|gold> <value>"
            t_target, val_s = t_parts
            try:
                val = float(val_s)
            except ValueError:
                return "Threshold must be a number (e.g. `threshold gold 1.5` or `threshold rbi-economy 65`)."
            # Check if numeric trigger exists for gold/silver/forex
            slug = ASSET_ALIASES.get(t_target.lower(), "")
            if slug:
                ns = self.repo.get_numeric_series(slug=slug)
                trigs = self.repo.list_numeric_triggers(series_id=ns["id"]) if ns else []
                if trigs:
                    tr = trigs[0]
                    tr["threshold_value"] = val
                    self.repo.upsert_numeric_trigger(tr, actor=f"{channel}:{sender or 'user'}")
                    return f"✅ Updated numeric trigger '{tr['name']}' threshold to {val:g}."
            cat = _resolve_topic(self.repo, t_target)
            if not cat:
                return f"Unknown topic or asset '{t_target}'."
            th = self.repo.get_setting("alert_thresholds", {"breaking": 75, "important": 50, "normal": 30})
            th["important"] = int(val)
            self.repo.set_setting("alert_thresholds", th, actor=f"{channel}:{sender or 'user'}")
            return f"✅ Updated important alert score threshold to {int(val)}."

        if cmd == "digest":
            cat = _resolve_topic(self.repo, rest) if rest else None
            return build_digest_text(self.repo, cat["slug"] if cat else None)

        if cmd == "sources":
            srcs = self.repo.list_sources()
            healthy = sum(1 for s in srcs if s["enabled"] and not s["last_error"])
            failing = [s for s in srcs if s["last_error"]]
            lines = [f"💎 Sources: {healthy}/{len(srcs)} healthy"]
            for s in srcs[:12]:
                st = "✅" if (s["enabled"] and not s["last_error"]) else ("⚠️" if s["enabled"] else "⚪")
                lines.append(f"{st} T{s['tier']} {s['name']} (24h: {s['items_last_24h']})")
            if failing:
                lines.append("\n⚠️ Recent issues: " + ", ".join(s["name"] for s in failing[:5]))
            return "\n".join(lines)

        if cmd == "status":
            cats_on = [c["name"] for c in self.repo.list_categories(enabled_only=True)]
            srcs = self.repo.list_sources(enabled_only=True)
            alerts_24h = self.repo.count_sent_alerts(hours=24)
            mute_until = self.repo.get_setting("global_mute_until")
            ai_on = bool(self.repo.get_setting("ai_enabled", False))
            return (
                f"💎 TAZA KHABARI Status\n"
                f"• Active topics: {', '.join(cats_on) or 'None'}\n"
                f"• Enabled sources: {len(srcs)}\n"
                f"• Alerts sent (24h): {alerts_24h}\n"
                f"• AI helper: {'ON' if ai_on else 'OFF (rule-based mode)'}\n"
                f"• Mute: {mute_until or 'None'}"
            )

        if cmd == "why":
            return self.engine.explain_why(rest)

        if cmd == "rules":
            rules = self.repo.list_rules()
            lines = ["💎 Active Rules:"]
            for r in rules:
                st = "✅" if r["enabled"] else "⚪"
                inc = ", ".join((r["match"].get("include") or [])[:5])
                lines.append(f"{st} {r['name']} [{r.get('topic_slug') or 'any'}] · kw: {inc}")
            return "\n".join(lines)

        if cmd == "setup":
            try:
                from taza_khabari.rules.interview import start_telegram_interview

                return start_telegram_interview(self.repo)
            except ImportError:
                return (
                    "💎 Setup Guide: Use `topics` and `track <topic>` here, "
                    "or open the Control Center web app to configure everything live."
                )

        if cmd == "ok":
            self.repo.touch_channel_inbound(channel)
            return "✅ Confirmed! You're active for the 24h alert window. Queued alerts (if any) will arrive now."

        # Check if user typed a bare topic name (e.g. "gold", "rbi", "weather")
        if len(parts) == 1:
            cat = _resolve_topic(self.repo, cmd)
            if cat:
                arts = self.repo.list_recent_articles(hours=72, topic=cat["slug"], limit=8)
                arts = [a for a in arts if a["verification_status"] in ("confirmed", "developing")][:5]
                prefix = _format_prices(self.repo, "gold") + "\n\n" if cat["slug"] == "gold-silver" else ""
                return prefix + _format_article_list(arts, tz, f"{cat['emoji']} {cat['name']}")

        # Free text -> search verified database honestly
        hits = self.repo.search_articles_fts(raw, limit=5, verified_only=True)
        if not hits:
            return (
                f"I couldn't find verified news on '{raw}' right now.\n"
                "Try `latest`, `price gold`, `topics`, or `why <keyword>`."
            )
        return _format_article_list(hits, tz, f"Verified results for '{raw}'")

    def help_text(self) -> str:
        return (
            "💎 TAZA KHABARI — Commands (English / Hinglish)\n"
            "• `latest` (`taaza`, `samachar`) — Latest verified news\n"
            "• `top 5` — Highest-scoring verified stories\n"
            "• `<topic>` or `news <topic>` — e.g. `gold`, `sona`, `rbi`, `weather`\n"
            "• `price <asset>` (`bhav <asset>`) — Live cross-checked prices\n"
            "• `search <text>` (`khoj <text>`) — Search verified archive\n"
            "• `topics`, `track <topic>`, `untrack <topic>` — Manage topics\n"
            "• `alerts on|off`, `mute 1h`, `threshold <topic> <val>`\n"
            "• `digest`, `sources`, `status`, `rules`, `why [id|topic]`, `setup`\n"
            "Or send any free-text question to search verified news!"
        )
