"""Phase 3 tests: NL rule builder (AI off & AI on), interview, teach, feedback undo, dry-run, why."""

from __future__ import annotations

import json
import re
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient

from taza_khabari.config import Settings, now_utc_iso
from taza_khabari.main import create_app
from taza_khabari.rules.backtest import run_backtest
from taza_khabari.rules.feedback import record_feedback_action, revert_feedback_event
from taza_khabari.rules.interview import handle_telegram_interview_reply, start_telegram_interview
from taza_khabari.rules.nl_builder import apply_pending_confirmation, build_nl_proposal
from taza_khabari.sources.parsers import ParsedEntry


@pytest.fixture
def p3_client(tmp_path: Path):
    cfg = Settings(
        db_path=tmp_path / "p3.db",
        app_secret="p3-secret-key-xyz",
        admin_username="admin",
        admin_password="p3password99",
        ai_enabled=False,
        enable_background_workers=False,
    )
    app = create_app(cfg)
    with TestClient(app) as client:
        client.post("/admin/login", data={"username": "admin", "password": "p3password99"})
        yield client, app


def _csrf(client: TestClient) -> str:
    r = client.get("/admin/understands")
    m = re.search(r'name="csrf_token"\s+value="([a-f0-9]+)"', r.text)
    assert m
    return m.group(1)


async def test_nl_rule_builder_section5_sentence_ai_off_and_confirmation_gate(p3_client) -> None:
    client, app = p3_client
    repo = app.state.tk.repo
    csrf = _csrf(client)

    sentence = (
        "Tell me immediately if RBI changes the repo rate or gold moves more than 1% in an hour; "
        "give me a daily 8 am digest of budget news; ignore celebrity gossip."
    )
    rules_before = len(repo.list_rules())
    triggers_before = len(repo.list_numeric_triggers())

    resp = client.post("/admin/understands/nl-build", data={"csrf_token": csrf, "sentence": sentence}, follow_redirects=False)
    assert resp.status_code == 303

    # Confirmation gate: nothing applied yet!
    assert len(repo.list_rules()) == rules_before
    assert len(repo.list_numeric_triggers()) == triggers_before
    pending = repo.fetch_all("SELECT * FROM pending_confirmations WHERE status='pending'")
    assert len(pending) == 1
    payload = json.loads(pending[0]["payload_json"])
    assert any(nt["series_slug"] == "gold-xau-usd" and nt["threshold_value"] == 1.0 for nt in payload["numeric_triggers"])
    assert any(dg["time_ist"] == "08:00" and dg["topic_slug"] == "budget-tax" for dg in payload["digests"])
    assert any("celebrity gossip" in g for g in payload["global_excludes"])

    # Confirm and verify applied
    conf_id = pending[0]["id"]
    client.post(f"/admin/understands/confirm/{conf_id}", data={"csrf_token": csrf, "action": "confirm"})
    assert len(repo.list_rules()) > rules_before
    assert len(repo.list_numeric_triggers()) > triggers_before
    assert repo.get_category(slug="rbi-economy")["enabled"] == 1
    assert repo.get_category(slug="budget-tax")["enabled"] == 1


async def test_nl_builder_with_ai_mocked_and_fallback(p3_client) -> None:
    _, app = p3_client
    repo = app.state.tk.repo

    def gemini_ok(req: httpx.Request) -> httpx.Response:
        assert req.headers.get("X-goog-api-key") == "MOCK_GEMINI_KEY"
        body = {
            "enable_topics": ["gold-silver"],
            "news_rules": [
                {
                    "name": "AI Gold Duty Rule",
                    "topic_slug": "gold-silver",
                    "enabled": True,
                    "match": {"include": ["customs duty", "gold"], "exclude": []},
                    "importance": {"override": "always_breaking"},
                    "delivery": {"channels": ["telegram"], "mode": "instant"},
                }
            ],
            "numeric_triggers": [],
            "digests": [],
            "global_excludes": [],
            "plain_summary": "Alert immediately on gold customs duty changes.",
        }
        return httpx.Response(
            200,
            json={"candidates": [{"content": {"parts": [{"text": json.dumps(body)}]}}]},
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(gemini_ok)) as client:
        out = await build_nl_proposal(
            repo,
            "Tell me if gold customs duty changes",
            ai_cfg={"ai_enabled": True, "ai_provider": "gemini", "gemini_api_key": "MOCK_GEMINI_KEY", "gemini_model": "gemini-2.5-flash"},
            client=client,
        )
    assert out["proposal"]["source"] == "ai_gemini"

    # When Gemini returns 429, fallback deterministically to rule-based
    def gemini_429(_req: httpx.Request) -> httpx.Response:
        return httpx.Response(429, json={"error": "quota"})

    async with httpx.AsyncClient(transport=httpx.MockTransport(gemini_429)) as client:
        out_fb = await build_nl_proposal(
            repo,
            "Tell me immediately if RBI cuts repo rate",
            ai_cfg={"ai_enabled": True, "ai_provider": "gemini", "gemini_api_key": "MOCK_GEMINI_KEY"},
            client=client,
        )
    assert out_fb["proposal"]["source"] == "rule_based"


async def test_teach_interview_feedback_undo_backtest_and_why(p3_client) -> None:
    client, app = p3_client
    repo = app.state.tk.repo
    engine = app.state.tk.engine
    csrf = _csrf(client)

    # 1. Teach by example
    client.post(
        "/admin/understands/teach",
        data={"csrf_token": csrf, "example_text": "SEBI approves new silver ETF framework", "want_more": "1"},
    )
    pending = repo.fetch_all("SELECT * FROM pending_confirmations WHERE kind='teach_example' AND status='pending'")
    assert len(pending) == 1
    apply_pending_confirmation(repo, pending[0]["id"])

    # 2. Telegram 9-question Setup Interview
    q1 = start_telegram_interview(repo)
    assert "1/9" in q1
    tg_answers = [
        "gold, rbi",
        "repo rate, import duty",
        "20",
        "23:00-07:00",
        "en",
        "1.0",
        "RBI, IBJA",
        "gossip",
        "08:00, 21:00",
    ]
    last_msg = ""
    for ans in tg_answers:
        handled, last_msg = handle_telegram_interview_reply(repo, ans)
        assert handled is True
    assert "Here is what I understood" in last_msg
    handled, saved_msg = handle_telegram_interview_reply(repo, "confirm")
    assert handled and "Saved!" in saved_msg
    assert repo.fetch_one("SELECT interview_completed FROM user_profile WHERE user_id=1")["interview_completed"] == 1

    # 3. Process a confirmed Tier-1 story + a suppressed Tier-3 story -> test feedback undo + backtest + why
    t1_src = repo.get_source(slug="rbi-press-releases")
    t3_src = repo.get_source(slug="hn-frontpage-discovery")
    res_ok = await engine.process_entry(
        ParsedEntry(
            title="RBI modifies sovereign gold bond redemption price",
            url="https://rbi.org.in/sgb-redemption-99",
            summary="RBI published gold bond redemption update.",
            published_at=now_utc_iso(),
        ),
        source=t1_src,
    )
    await engine.process_entry(
        ParsedEntry(
            title="Random unverified tech rumour on social forum",
            url="https://news.ycombinator.com/item?id=999999",
            summary="Unconfirmed rumour.",
            published_at=now_utc_iso(),
        ),
        source=t3_src,
    )
    alert_id = res_ok["alert_id"]
    assert alert_id is not None

    # Feedback adjust & revert
    record_feedback_action(repo, alert_id=alert_id, action="thumbs_up")
    w_before = repo.fetch_one("SELECT weight_delta FROM feedback_weights WHERE dimension='topic' AND key='gold-silver'")
    assert w_before and w_before["weight_delta"] > 0
    ev = repo.fetch_one("SELECT id FROM feedback_events ORDER BY id DESC LIMIT 1")
    assert revert_feedback_event(repo, ev["id"]) is True
    w_after = repo.fetch_one("SELECT weight_delta FROM feedback_weights WHERE dimension='topic' AND key='gold-silver'")
    assert abs(w_after["weight_delta"]) < 0.01

    # 7-day dry-run backtest & why
    bt = run_backtest(repo, days=7)
    assert bt["total_clusters_checked"] >= 2
    assert bt["would_send_count"] >= 1
    assert bt["suppressed_count"] >= 1

    why_sent = engine.explain_why(str(alert_id))
    assert "Score breakdown" in why_sent
    why_sup = engine.explain_why("social forum")
    assert "Suppressed" in why_sup
