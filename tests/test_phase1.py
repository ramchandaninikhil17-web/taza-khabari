"""Phase 1 tests: parsers, accuracy contract, price verification, pipeline, Telegram & commands."""

from __future__ import annotations

import json
from pathlib import Path

import httpx
import pytest

from taza_khabari.channels.commands import CommandRouter
from taza_khabari.channels.dispatcher import AlertDispatcher
from taza_khabari.channels.telegram import TelegramAdapter, build_alert_keyboard, split_telegram_text
from taza_khabari.config import Settings, now_utc_iso
from taza_khabari.db.repository import Repository
from taza_khabari.pipeline.engine import PipelineEngine
from taza_khabari.pipeline.summarize import verify_grounded_numbers
from taza_khabari.sources.catalogue import seed_initial_catalogue
from taza_khabari.sources.parsers import (
    ParsedEntry,
    parse_ibja_html,
    parse_json_api,
    parse_page_watch,
    parse_rss_or_atom,
)
from taza_khabari.sources.prices import ProviderQuote, evaluate_numeric_triggers, verify_provider_quotes

FIXTURES = Path(__file__).parent / "fixtures"


@pytest.fixture
def env(tmp_path: Path):
    cfg = Settings(
        db_path=tmp_path / "test.db",
        app_secret="test-secret-key-12345",
        telegram_enabled=True,
        telegram_bot_token="123456:TESTTOKEN",
        telegram_chat_id="999999",
        enable_background_workers=False,
    )
    repo = Repository(cfg.db_path, cfg.app_secret)
    seed_initial_catalogue(repo, cfg)
    engine = PipelineEngine(repo, cfg)
    router = CommandRouter(repo, engine, cfg)
    yield cfg, repo, engine, router
    repo.close()


def test_starter_catalogue_defaults(env) -> None:
    _, repo, _, _ = env
    cats = repo.list_categories()
    assert len(cats) == 14
    enabled = [c["slug"] for c in cats if c["enabled"]]
    assert enabled == ["gold-silver"]
    assert len(repo.list_sources()) >= 20


def test_parsers_with_recorded_fixtures() -> None:
    rss_items = parse_rss_or_atom((FIXTURES / "rss_sample.xml").read_bytes(), "https://rbi.org.in")
    assert len(rss_items) == 2
    assert "repo rate" in rss_items[0].title.lower()

    atom_items = parse_rss_or_atom((FIXTURES / "atom_sample.xml").read_bytes(), "https://economictimes.example.com")
    assert len(atom_items) == 1
    assert atom_items[0].wire_origin == "PTI"

    ndma_items = parse_json_api((FIXTURES / "ndma_sample.json").read_bytes(), {"preset": "ndma_sachet"}, "https://sachet.ndma.gov.in")
    assert len(ndma_items) == 1
    assert "Cyclone" in ndma_items[0].title

    gdelt_items = parse_json_api((FIXTURES / "gdelt_sample.json").read_bytes(), {"preset": "gdelt_doc"}, "https://api.gdeltproject.org")
    assert len(gdelt_items) == 1

    ibja = parse_ibja_html((FIXTURES / "ibja_sample.html").read_bytes())
    assert ibja["gold_999_pm"] == 128701.0
    assert ibja["silver_999_pm"] == 155650.0

    pw_items = parse_page_watch(
        (FIXTURES / "page_watch_sample.html").read_bytes(),
        {"item_selector": ".view-content a", "min_title_len": 15},
        "https://gstcouncil.gov.in/",
    )
    assert len(pw_items) == 1
    assert pw_items[0].url == "https://gstcouncil.gov.in/press-release/gst-58th-council"


def test_grounded_number_regex_guard() -> None:
    src = "RBI kept the repo rate unchanged at 6.25% in December 2026."
    assert verify_grounded_numbers("RBI kept the repo rate at 6.25%.", src) is True
    assert verify_grounded_numbers("RBI cut rates by 0.50% to 5.75%.", src) is False


def test_price_cross_verification_and_disagreement_guard(env) -> None:
    _, repo, _, _ = env
    # Within 0.3% tolerance -> verified
    val, ok, disc, _, _ = verify_provider_quotes(
        [ProviderQuote("p1", 3790.0, "P1"), ProviderQuote("p2", 3795.0, "P2")],
        min_providers=2,
        tolerance_pct=0.3,
    )
    assert ok is True
    assert val == 3792.5
    assert disc < 0.3

    # Disagree > 0.3% -> unverified and MUST NOT trigger price alerts
    val2, ok2, disc2, _, note2 = verify_provider_quotes(
        [ProviderQuote("p1", 3700.0, "P1"), ProviderQuote("p2", 3800.0, "P2")],
        min_providers=2,
        tolerance_pct=0.3,
    )
    assert ok2 is False
    assert disc2 > 0.3
    assert "exceeds" in note2

    # Trigger evaluation: simulate 1.2% gold move in verified ticks vs unverified tick
    series = repo.get_numeric_series(slug="gold-xau-usd")
    assert series is not None
    repo.record_price_tick(
        series["id"], value=3750.0, unit="USD/oz", verified=True, discrepancy_pct=0.1,
        provider_values={"p1": 3749, "p2": 3751}, recorded_at="2026-12-09T15:00:00+00:00",
    )
    from taza_khabari.sources.prices import VerifiedTick
    bad_tick = VerifiedTick(
        series_slug="gold-xau-usd", value=3850.0, unit="USD/oz", verified=False,
        discrepancy_pct=2.0, provider_values={"p1": 3800, "p2": 3900}, note="Disagree", recorded_at=now_utc_iso(),
    )
    assert evaluate_numeric_triggers(repo, series, bad_tick) == []


async def test_accuracy_contract_tier1_wire_dedupe_tier3_and_clustering(env) -> None:
    _, repo, engine, _ = env
    t1_src = repo.get_source(slug="rbi-press-releases")
    t2_a = repo.get_source(slug="economic-times-markets")
    t2_b = repo.get_source(slug="mint-markets")
    t3_src = repo.get_source(slug="hn-frontpage-discovery")
    assert t1_src and t2_a and t2_b and t3_src

    # 1. Tier 3 rumour alone -> stored & searchable, NEVER pushed
    r_rumour = await engine.process_entry(
        ParsedEntry(
            title="Unconfirmed rumour claims sudden 5% gold tax tonight",
            url="https://example.org/rumour-gold",
            summary="Unconfirmed rumour circulating online.",
            raw_text="Unconfirmed rumour circulating online.",
            published_at=now_utc_iso(),
        ),
        source=t3_src,
    )
    assert r_rumour["verification_status"] == "unverified"
    assert r_rumour["alert_id"] is None

    # 2. Two Tier-2 outlets carrying same PTI wire story -> counts ONCE (developing, not confirmed)
    for idx, src in enumerate([t2_a, t2_b]):
        res = await engine.process_entry(
            ParsedEntry(
                title="PTI: Gold imports jump 12 percent in November amid festive jewellery demand",
                url=f"https://outlet{idx}.example.com/gold-imports-nov",
                summary="Gold imports rose 12 percent in November according to PTI.",
                raw_text="Gold imports rose 12 percent.",
                published_at=now_utc_iso(),
                wire_origin="PTI",
            ),
            source=src,
        )
    cluster = repo.fetch_one("SELECT * FROM clusters WHERE id = ?", (res["cluster_id"],))
    assert cluster["tier2_count"] == 1
    assert cluster["verification_status"] == "developing"

    # 3. Same independent story from 3 outlets (2 independent Tier 2 + 1 Tier 1) -> ONE clustered alert + updates
    r1 = await engine.process_entry(
        ParsedEntry(
            title="RBI cuts Sovereign Gold Bond premature exit window charges by 0.5%",
            url="https://economictimes.indiatimes.com/gold-sgb-exit-1",
            summary="New Sovereign Gold Bond exit rule announced.",
            published_at=now_utc_iso(),
        ),
        source=t2_a,
    )
    r2 = await engine.process_entry(
        ParsedEntry(
            title="RBI cuts Sovereign Gold Bond premature exit window charges by 0.5%",
            url="https://www.livemint.com/markets/gold-sgb-exit-2",
            summary="Mint confirms Sovereign Gold Bond exit change.",
            published_at=now_utc_iso(),
        ),
        source=t2_b,
    )
    r3 = await engine.process_entry(
        ParsedEntry(
            title="RBI cuts Sovereign Gold Bond premature exit window charges by 0.5%",
            url="https://rbi.org.in/sgb-exit-official",
            summary="Official RBI circular on Sovereign Gold Bond premature exit.",
            published_at=now_utc_iso(),
        ),
        source=t1_src,
    )
    assert r1["cluster_id"] == r2["cluster_id"] == r3["cluster_id"]
    final_cluster = repo.fetch_one("SELECT * FROM clusters WHERE id = ?", (r3["cluster_id"],))
    assert final_cluster["verification_status"] == "confirmed"
    assert final_cluster["tier1_count"] == 1


async def test_telegram_delivery_commands_and_idempotency(env) -> None:
    cfg, repo, engine, router = env
    t1_src = repo.get_source(slug="rbi-press-releases")
    res = await engine.process_entry(
        ParsedEntry(
            title="RBI announces new Sovereign Gold Bond 2026 tranche at ₹12,800 per gram",
            url="https://rbi.org.in/sgb-tranche-2026",
            summary="RBI set Sovereign Gold Bond issue price at ₹12,800 per gram.",
            raw_text="RBI set Sovereign Gold Bond issue price at ₹12,800 per gram.",
            published_at=now_utc_iso(),
        ),
        source=t1_src,
    )
    alert_id = res["alert_id"]
    assert alert_id is not None
    alert = repo.get_alert(alert_id)
    assert "Information only, not investment advice." in alert["body_text"]
    assert "Confirmed by: RBI Press Releases" in alert["body_text"]

    # Check inline keyboard callback_data <= 64 bytes
    kb = build_alert_keyboard(alert_id)
    for row in kb["inline_keyboard"]:
        for btn in row:
            assert len(btn["callback_data"].encode("utf-8")) <= 64

    sent_payloads: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/sendMessage"):
            body = json.loads(request.content.decode())
            sent_payloads.append(body)
            return httpx.Response(200, json={"ok": True, "result": {"message_id": len(sent_payloads)}})
        if request.url.path.endswith("/getUpdates"):
            return httpx.Response(
                200,
                json={
                    "ok": True,
                    "result": [
                        {
                            "update_id": 101,
                            "message": {"chat": {"id": 999999}, "text": "why"},
                        },
                        {
                            "update_id": 102,
                            "callback_query": {
                                "id": "cb_1",
                                "data": f"fb:up:{alert_id}",
                                "message": {"chat": {"id": 999999}},
                            },
                        },
                    ],
                },
            )
        if request.url.path.endswith("/answerCallbackQuery"):
            return httpx.Response(200, json={"ok": True, "result": True})
        return httpx.Response(404)

    tg = TelegramAdapter(repo, engine, router, cfg, transport=httpx.MockTransport(handler))
    disp = AlertDispatcher(repo, {"telegram": tg})

    # First flush delivers once; second flush MUST NOT double-send
    await disp.flush_pending()
    await disp.flush_pending()
    assert len(sent_payloads) == 1

    # Poll Telegram updates (handles 'why' command + thumbs up callback)
    handled = await tg.poll_updates_once()
    assert handled == 2
    assert any("Score breakdown" in p["text"] for p in sent_payloads)
    assert len(repo.list_feedback_weights()) >= 1

    # Test Hinglish & basic commands
    assert "Gold & Silver" in router.handle("topics")
    assert "Now tracking" in router.handle("track rbi")
    assert "Stopped alerts" in router.handle("untrack rbi")
    assert "Alerts muted" in router.handle("mute 1h")
    assert "cleared" in router.handle("unmute")
    assert "Sovereign Gold Bond" in router.handle("what is the latest on RBI Sovereign Gold Bond")
    assert "couldn't find verified news" in router.handle("alien spacecraft gold")
    assert len(split_telegram_text("a\n" * 3000)) >= 2
