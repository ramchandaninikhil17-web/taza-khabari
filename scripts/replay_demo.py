"""Definition-of-Done Replay Verification Harness (Section 11.3)."""

from __future__ import annotations

import asyncio
import json
import tempfile
from datetime import timedelta
from pathlib import Path

import httpx

from taza_khabari.channels.commands import CommandRouter
from taza_khabari.channels.dispatcher import AlertDispatcher
from taza_khabari.channels.telegram import TelegramAdapter
from taza_khabari.channels.whatsapp import WhatsAppAdapter
from taza_khabari.config import Settings, now_utc, now_utc_iso
from taza_khabari.db.repository import Repository
from taza_khabari.pipeline.engine import PipelineEngine
from taza_khabari.sources.catalogue import seed_initial_catalogue
from taza_khabari.sources.parsers import ParsedEntry
from taza_khabari.sources.prices import VerifiedTick, evaluate_numeric_triggers


async def run_replay_demo() -> int:
    with tempfile.TemporaryDirectory() as tmp:
        cfg = Settings(
            db_path=Path(tmp) / "replay.db",
            app_secret="replay-secret-key",
            telegram_enabled=True,
            telegram_bot_token="123:REPLAY",
            telegram_chat_id="999",
            whatsapp_enabled=True,
            whatsapp_access_token="WA_REPLAY",
            whatsapp_phone_number_id="1001",
            whatsapp_app_secret="wa_secret",
            whatsapp_verify_token="wa_ver",
            whatsapp_recipient_phone="919800000000",
            enable_background_workers=False,
        )
        repo = Repository(cfg.db_path, cfg.app_secret)
        try:
            seed_initial_catalogue(repo, cfg)
            # Enable RBI category for fake RBI press release test & add WhatsApp channel to Gold rule
            rbi_cat = repo.get_category(slug="rbi-economy")
            repo.toggle_category(rbi_cat["id"], True, actor="replay")
            for r in repo.list_rules():
                r["delivery"]["channels"] = ["telegram", "whatsapp"]
                repo.upsert_rule(r, actor="replay")
            # Open 24h WhatsApp customer service window to show formatted free-form WhatsApp payloads
            repo.touch_channel_inbound("whatsapp")

            engine = PipelineEngine(repo, cfg)
            router = CommandRouter(repo, engine, cfg)

            tg_sent: list[str] = []
            wa_sent: list[str] = []

            def tg_handler(req: httpx.Request) -> httpx.Response:
                if req.url.path.endswith("/sendMessage"):
                    tg_sent.append(json.loads(req.content.decode())["text"])
                    return httpx.Response(200, json={"ok": True, "result": {"message_id": len(tg_sent)}})
                return httpx.Response(404)

            def wa_handler(req: httpx.Request) -> httpx.Response:
                body = json.loads(req.content.decode())
                wa_sent.append(body.get("text", {}).get("body", str(body)))
                return httpx.Response(200, json={"messages": [{"id": f"wa.{len(wa_sent)}"}]})

            tg = TelegramAdapter(repo, engine, router, cfg, transport=httpx.MockTransport(tg_handler))
            wa = WhatsAppAdapter(repo, router, cfg, transport=httpx.MockTransport(wa_handler))
            disp = AlertDispatcher(repo, {"telegram": tg, "whatsapp": wa})

            # (a) Simulated 1% gold move across 2 cross-checked spot providers
            gold_s = repo.get_numeric_series(slug="gold-xau-usd")
            old_ts = (now_utc() - timedelta(minutes=30)).isoformat()
            repo.record_price_tick(gold_s["id"], value=3750.0, unit="USD/oz", verified=True, discrepancy_pct=0.05, provider_values={"gold_api": 3749.0, "swissquote": 3751.0}, recorded_at=old_ts)
            new_ts = now_utc_iso()
            repo.record_price_tick(gold_s["id"], value=3795.0, unit="USD/oz", verified=True, discrepancy_pct=0.05, provider_values={"gold_api": 3794.0, "swissquote": 3796.0}, recorded_at=new_ts)
            tick = VerifiedTick(series_slug="gold-xau-usd", value=3795.0, unit="USD/oz", verified=True, discrepancy_pct=0.05, provider_values={"gold_api": 3794.0, "swissquote": 3796.0}, note="Cross-checked", recorded_at=new_ts)
            for t in repo.list_numeric_triggers(series_id=gold_s["id"]):
                t["channels"] = ["telegram", "whatsapp"]
                repo.upsert_numeric_trigger(t, actor="replay")
            evaluate_numeric_triggers(repo, gold_s, tick)

            # (b) Simulated RBI press release (Tier 1)
            t1_rbi = repo.get_source(slug="rbi-press-releases")
            await engine.process_entry(
                ParsedEntry(
                    title="RBI MPC reduces repo rate by 25 bps to 6.00% in policy review",
                    url="https://rbi.org.in/replay-repo-cut-2026",
                    summary="Monetary Policy Committee reduced the policy repo rate by 25 bps to 6.00%.",
                    raw_text="Monetary Policy Committee reduced the policy repo rate by 25 bps to 6.00%.",
                    published_at=now_utc_iso(),
                ),
                source=t1_rbi,
            )

            # (c) Same Gold story from 3 independent Tier-2 outlets -> ONE clustered alert
            t2_sources = [
                repo.get_source(slug="economic-times-markets"),
                repo.get_source(slug="mint-markets"),
                repo.get_source(slug="hindu-businessline-markets"),
            ]
            for idx, s in enumerate(t2_sources, 1):
                await engine.process_entry(
                    ParsedEntry(
                        title="Government trims gold import duty by 2% ahead of wedding season",
                        url=f"https://outlet{idx}.example.com/gold-duty-cut-{idx}",
                        summary="Finance ministry reduced customs duty on bullion imports by 2%.",
                        raw_text="Finance ministry reduced customs duty on bullion imports by 2%.",
                        published_at=now_utc_iso(),
                    ),
                    source=s,
                )

            # (d) Unverified single-source Tier-3 rumour -> stored in DB, NOT pushed
            t3 = repo.get_source(slug="hn-frontpage-discovery")
            r_rumour = await engine.process_entry(
                ParsedEntry(
                    title="Unconfirmed rumour claims gold trading will be halted tomorrow",
                    url="https://rumour.example.com/gold-halt",
                    summary="Unconfirmed social media rumour.",
                    raw_text="Unconfirmed social media rumour.",
                    published_at=now_utc_iso(),
                ),
                source=t3,
            )

            await disp.flush_pending()

            print("=== REPLAY TEST SUMMARY ===")
            print(f"Telegram messages sent: {len(tg_sent)}")
            print(f"WhatsApp messages sent: {len(wa_sent)}")
            print(f"Rumour verification={r_rumour['verification_status']}, alert_id={r_rumour['alert_id']} (stored? {repo.get_article_by_canonical('https://rumour.example.com/gold-halt') is not None})")
            print("\n--- TELEGRAM FORMATS ---")
            for i, msg in enumerate(tg_sent, 1):
                print(f"\n[Telegram #{i}]\n{msg}")
            print("\n--- WHATSAPP FORMATS ---")
            for i, msg in enumerate(wa_sent, 1):
                print(f"\n[WhatsApp #{i}]\n{msg}")

            assert len(tg_sent) == 3, f"Expected 3 alerts (a, b, c), got {len(tg_sent)}"
            assert len(wa_sent) == 3, f"Expected 3 WA alerts, got {len(wa_sent)}"
            assert r_rumour["alert_id"] is None
            return 0
        finally:
            repo.close()


if __name__ == "__main__":
    raise SystemExit(asyncio.run(run_replay_demo()))
