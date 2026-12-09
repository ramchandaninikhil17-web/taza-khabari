"""Tests for Telegram Studio customization, exact alert-type filtering, credential isolation, and broadsheet UI."""

from __future__ import annotations

import json
import re
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient

from taza_khabari.channels.telegram import TelegramAdapter
from taza_khabari.config import Settings, now_utc_iso
from taza_khabari.main import create_app
from taza_khabari.sources.parsers import ParsedEntry


@pytest.fixture
def studio_client(tmp_path: Path):
    cfg = Settings(
        db_path=tmp_path / "studio.db",
        app_secret="studio-secret-key-1234",
        admin_username="admin",
        admin_password="studiopass99",
        telegram_enabled=True,
        telegram_bot_token="123:STUDIO",
        telegram_chat_id="888999",
        whatsapp_enabled=True,
        whatsapp_phone_number_id="999888777",
        enable_background_workers=False,
    )
    app = create_app(cfg)
    with TestClient(app) as client:
        client.post("/admin/login", data={"username": "admin", "password": "studiopass99"})
        yield client, app


def _extract_csrf(html: str) -> str:
    m = re.search(r'name="csrf_token"\s+value="([a-f0-9]+)"', html)
    assert m
    return m.group(1)


async def test_telegram_studio_formatting_and_alert_type_filters(studio_client) -> None:
    client, app = studio_client
    repo = app.state.tk.repo
    engine = app.state.tk.engine

    page = client.get("/admin/customize")
    assert page.status_code == 200
    assert "Telegram &amp; News Customization Studio" in page.text
    csrf = _extract_csrf(page.text)

    # 1. Verify broadsheet CSS & typography load cleanly across public & admin routes
    for path in ["/", "/feed", "/alerts", "/sources", "/methodology", "/admin", "/admin/rules", "/admin/watchers"]:
        r = client.get(path)
        assert r.status_code == 200, f"Failed route {path}"
        assert "Playfair+Display" in r.text
        assert "Anton" in r.text

    css_res = client.get("/static/theme.css")
    assert css_res.status_code == 200
    assert "#f7f4ec" in css_res.text
    assert "#141210" in css_res.text

    # 2. Saving Telegram credentials from Studio must NOT wipe WhatsApp settings
    repo.set_setting("whatsapp_enabled", True, audit=False)
    repo.set_setting("whatsapp_phone_number_id", "999888777", audit=False)
    r_cred = client.post(
        "/admin/customize/telegram-credentials",
        data={"csrf_token": csrf, "telegram_enabled": "1", "telegram_chat_id": "777666"},
        follow_redirects=False,
    )
    assert r_cred.status_code == 303
    assert repo.get_setting("whatsapp_enabled") is True
    assert repo.get_setting("whatsapp_phone_number_id") == "999888777"

    # 3. Configure custom Telegram message formatting & exact alert types (breaking only, confirmed only, no emojis, custom footer)
    r_studio = client.post(
        "/admin/customize/telegram-studio",
        data={
            "csrf_token": csrf,
            "filter_events_submitted": "1",
            "header_brand": "BULLION DESK",
            "summary_mode": "short",
            "language": "en",
            "emoji_style": "none",
            "alert_levels": ["breaking"],
            "allow_price_alerts": "1",
            "allow_digest_alerts": "1",
            "verification_mode": "confirmed_only",
            "global_excludes": "rumourmill, bannedword",
            "max_alerts_per_hour": "15",
            "max_alerts_per_day": "60",
            "show_level_badge": "1",
            "show_topic": "1",
            "show_verification": "1",
            "show_sources": "1",
            "show_timestamps": "1",
            "show_score": "",
            "show_links": "1",
            "max_links": "2",
            "show_disclaimer": "1",
            "include_inline_buttons": "",
            "disable_web_page_preview": "",
            "silent_normal_alerts": "1",
            "custom_footer": "Verified Desk Signoff",
            "template_mode": "structured",
            "custom_template": "",
        },
        follow_redirects=False,
    )
    assert r_studio.status_code == 303

    t1 = repo.get_source(slug="rbi-press-releases")
    t2 = repo.get_source(slug="economic-times-markets")

    # 3a. Single Tier-2 developing story MUST be suppressed by confirmed_only verification mode
    res_dev = await engine.process_entry(
        ParsedEntry(
            title="Gold jewellery demand rises in festive quarter",
            url="https://economictimes.indiatimes.com/gold-festive-1",
            summary="Gold jewellery demand saw steady uptick.",
            published_at=now_utc_iso(),
        ),
        source=t2,
    )
    assert res_dev["alert_id"] is None
    assert any("Confirmed Only" in r for r in res_dev["reasons"])

    # 3b. Global exclude keyword suppresses even Tier-1 story
    res_excl = await engine.process_entry(
        ParsedEntry(
            title="RBI gold circular mentions bannedword in footnote",
            url="https://rbi.org.in/bannedword-test",
            summary="Test summary.",
            published_at=now_utc_iso(),
        ),
        source=t1,
    )
    assert res_excl["alert_id"] is None
    assert any("global exclude keyword" in r.lower() for r in res_excl["reasons"])

    # 3c. Tier-1 Breaking story passes and uses customized Telegram format (no emojis, custom brand, summary, custom footer, no score)
    res_ok = await engine.process_entry(
        ParsedEntry(
            title="RBI raises gold import duty and changes repo rate by 25 bps",
            url="https://rbi.org.in/gold-duty-repo-2026",
            summary="RBI announced a 25 bps policy adjustment alongside bullion customs changes.",
            raw_text="RBI announced a 25 bps policy adjustment alongside bullion customs changes.",
            published_at=now_utc_iso(),
        ),
        source=t1,
    )
    assert res_ok["alert_id"] is not None
    alert = repo.get_alert(res_ok["alert_id"])
    body = alert["body_text"]
    assert "BULLION DESK | BREAKING | Gold & Silver" in body
    assert "25 bps policy adjustment" in body
    assert "Confirmed by: RBI Press Releases" in body
    assert "Verified Desk Signoff" in body
    assert "💎" not in body
    assert "🔴" not in body
    assert "score " not in body.lower()

    # 4. Dispatch via TelegramAdapter: respects include_inline_buttons=False & disable_web_page_preview=False
    sent: list[dict] = []

    def tg_handler(req: httpx.Request) -> httpx.Response:
        sent.append(json.loads(req.content.decode()))
        return httpx.Response(200, json={"ok": True, "result": {"message_id": len(sent)}})

    app.state.tk.telegram = TelegramAdapter(
        repo,
        engine,
        app.state.tk.cmd_router,
        app.state.tk.settings,
        transport=httpx.MockTransport(tg_handler),
    )
    app.state.tk.adapters["telegram"] = app.state.tk.telegram

    await app.state.tk.dispatcher.flush_pending()
    assert len(sent) == 1
    assert "reply_markup" not in sent[0]
    assert sent[0]["disable_web_page_preview"] is False

    # 5. Live server preview + Send preview + Push article from wire
    pv = client.post(
        "/admin/customize/preview-telegram",
        data={
            "csrf_token": csrf,
            "header_brand": "CUSTOM PREVIEW",
            "summary_mode": "short",
            "emoji_style": "none",
            "template_mode": "custom",
            "custom_template": "[{brand}] {headline} // {footer}",
            "custom_footer": "END",
        },
    )
    assert pv.status_code == 200
    assert "[CUSTOM PREVIEW]" in pv.text
    assert "// END" in pv.text

    send_pv = client.post(
        "/admin/customize/send-preview",
        data={"csrf_token": csrf, "custom_broadcast": "Manual broadsheet dispatch test"},
    )
    assert send_pv.status_code == 200
    assert "Sent to Telegram successfully" in send_pv.text
    assert sent[-1]["text"] == "Manual broadsheet dispatch test"

    push_art = client.post(
        f"/admin/articles/{res_ok['article_id']}/push-telegram",
        data={"csrf_token": csrf},
        headers={"HX-Request": "true"},
    )
    assert push_art.status_code == 200
    assert "Pushed story" in push_art.text


async def test_page_watch_clean_title_word_boundary_and_delivery_error_visibility(tmp_path: Path) -> None:
    from taza_khabari.pipeline.classify import classify_article
    from taza_khabari.sources.parsers import parse_page_watch

    html = b"""
    <article><a href="/news/q3-gold">
      <h3>Central bank buying supports gold demand in Q3</h3>
      <p>The World Gold Council Q3 report reveals strong institutional buying.</p>
    </a></article>
    """
    entries = parse_page_watch(html, {"item_selector": "article a", "min_title_len": 15}, "https://www.gold.org/news")
    assert len(entries) == 1
    assert entries[0].title == "Central bank buying supports gold demand in Q3"
    assert "World Gold Council" in entries[0].summary

    # 'golden' should NOT falsely match 'gold'
    topics, _, _ = classify_article("New documentary celebrates Serena Williams' golden legacy", "", source_topics=[], rules=[])
    assert "gold-silver" not in topics

    # Telegram 400 error description is surfaced cleanly and visible in list_alerts + overview
    cfg = Settings(
        db_path=tmp_path / "err_vis.db",
        app_secret="err-secret-1234",
        admin_username="admin",
        admin_password="errpassword99",
        telegram_enabled=True,
        telegram_bot_token="123:BAD",
        telegram_chat_id="bad_chat",
        enable_background_workers=False,
    )
    app = create_app(cfg)
    with TestClient(app) as client:
        repo = app.state.tk.repo

        def tg_400(_req: httpx.Request) -> httpx.Response:
            return httpx.Response(400, json={"ok": False, "error_code": 400, "description": "Bad Request: chat not found"})

        app.state.tk.telegram = TelegramAdapter(
            repo, app.state.tk.engine, app.state.tk.cmd_router, cfg, transport=httpx.MockTransport(tg_400)
        )
        app.state.tk.adapters["telegram"] = app.state.tk.telegram
        aid = repo.create_alert_idempotent(
            {
                "dedupe_key": "err_test_1",
                "topic_slug": "gold-silver",
                "alert_level": "important",
                "headline": "Gold alert test",
                "body_text": "Gold alert test",
                "channels": ["telegram"],
                "status": "pending",
            }
        )
        await app.state.tk.dispatcher.flush_pending()
        alerts = repo.list_alerts(limit=5)
        assert alerts[0]["id"] == aid
        assert alerts[0]["status"] == "failed"
        assert "Bad Request: chat not found" in alerts[0]["delivery_error"]

        client.post("/admin/login", data={"username": "admin", "password": "errpassword99"})
        ov = client.get("/admin")
        assert "Bad Request: chat not found" in ov.text

