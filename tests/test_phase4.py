"""Phase 4 tests: WhatsApp Cloud API v27.0, 24h window/templates, Web Push VAPID, Public Dashboard & API."""

from __future__ import annotations

import hashlib
import hmac
import json
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient

from taza_khabari.channels.whatsapp import WhatsAppAdapter
from taza_khabari.config import Settings, now_utc_iso
from taza_khabari.main import create_app


@pytest.fixture
def p4_client(tmp_path: Path):
    cfg = Settings(
        db_path=tmp_path / "p4.db",
        app_secret="p4-secret-key",
        admin_username="admin",
        admin_password="p4password99",
        whatsapp_enabled=True,
        whatsapp_access_token="WA_TEST_TOKEN",
        whatsapp_phone_number_id="100200300",
        whatsapp_app_secret="wa_app_secret_123",
        whatsapp_verify_token="wa_verify_tok_999",
        whatsapp_recipient_phone="919876543210",
        enable_background_workers=False,
    )
    app = create_app(cfg)
    with TestClient(app) as client:
        yield client, app


def _wa_sig(raw: bytes, secret: str) -> str:
    return "sha256=" + hmac.new(secret.encode("utf-8"), raw, hashlib.sha256).hexdigest()


async def test_whatsapp_webhook_hmac_idempotency_and_24h_window_queue(p4_client) -> None:
    client, app = p4_client
    repo = app.state.tk.repo
    sent_requests: list[dict] = []

    def wa_handler(req: httpx.Request) -> httpx.Response:
        assert "/v27.0/100200300/messages" in req.url.path
        sent_requests.append(json.loads(req.content.decode()))
        return httpx.Response(200, json={"messages": [{"id": f"wamid.{len(sent_requests)}"}]})

    wa = WhatsAppAdapter(repo, app.state.tk.cmd_router, app.state.tk.settings, transport=httpx.MockTransport(wa_handler))
    app.state.tk.whatsapp = wa
    app.state.tk.adapters["whatsapp"] = wa

    # 1. GET webhook verification
    bad_v = client.get("/webhooks/whatsapp", params={"hub.mode": "subscribe", "hub.verify_token": "wrong", "hub.challenge": "ch1"})
    assert bad_v.status_code == 403
    ok_v = client.get("/webhooks/whatsapp", params={"hub.mode": "subscribe", "hub.verify_token": "wa_verify_tok_999", "hub.challenge": "ch123"})
    assert ok_v.status_code == 200
    assert ok_v.text == "ch123"

    # 2. Outside 24h window: 2 alerts arrive -> queue both, send ONLY 1 utility template prompt!
    a1_id = repo.create_alert_idempotent(
        {
            "dedupe_key": "wa_test_1",
            "topic_slug": "gold-silver",
            "alert_level": "breaking",
            "headline": "Gold jumps 1.5%",
            "body_text": "💎 TAZA KHABARI | Gold jumps 1.5%",
            "channels": ["whatsapp"],
            "status": "pending",
        }
    )
    a2_id = repo.create_alert_idempotent(
        {
            "dedupe_key": "wa_test_2",
            "topic_slug": "gold-silver",
            "alert_level": "important",
            "headline": "IBJA PM rate updated",
            "body_text": "💎 TAZA KHABARI | IBJA PM rate updated",
            "channels": ["whatsapp"],
            "status": "pending",
        }
    )
    assert a1_id and a2_id
    await app.state.tk.dispatcher.flush_pending()

    assert len(sent_requests) == 1
    assert sent_requests[0]["type"] == "template"
    assert repo.get_alert(a1_id)["status"] == "wa_queued"
    assert repo.get_alert(a2_id)["status"] == "wa_queued"

    # 3. Bad HMAC signature rejected
    inbound = {
        "entry": [{"changes": [{"value": {"messages": [{"id": "wamid.in.1", "from": "919876543210", "type": "text", "text": {"body": "OK"}}]}}]}]
    }
    raw = json.dumps(inbound).encode("utf-8")
    assert client.post("/webhooks/whatsapp", content=raw, headers={"X-Hub-Signature-256": "sha256=bad"}).status_code == 401

    # 4. Valid HMAC signature -> opens 24h window & flushes BOTH queued alerts free-form!
    r_ok = client.post("/webhooks/whatsapp", content=raw, headers={"X-Hub-Signature-256": _wa_sig(raw, "wa_app_secret_123")})
    assert r_ok.status_code == 200
    assert r_ok.json()["processed"] == 1
    assert r_ok.json()["flushed_queued"] == 2
    assert len(sent_requests) == 3  # 1 template + 2 freeform flushed
    assert sent_requests[1]["type"] == "text"

    # 5. Duplicate webhook delivery of same message id is idempotently ignored
    r_dup = client.post("/webhooks/whatsapp", content=raw, headers={"X-Hub-Signature-256": _wa_sig(raw, "wa_app_secret_123")})
    assert r_dup.status_code == 200
    assert r_dup.json()["processed"] == 0
    assert len(sent_requests) == 3


async def test_webpush_and_public_dashboard_routes(p4_client, monkeypatch) -> None:
    client, app = p4_client
    repo = app.state.tk.repo

    # Record sample verified tick for home sparkline
    ns = repo.get_numeric_series(slug="gold-inr-10g-est")
    repo.record_price_tick(ns["id"], value=112400.0, unit="INR/10g", verified=True, discrepancy_pct=0.05, provider_values={"spot": 112400}, recorded_at=now_utc_iso())
    repo.record_price_tick(ns["id"], value=112600.0, unit="INR/10g", verified=True, discrepancy_pct=0.05, provider_values={"spot": 112600}, recorded_at=now_utc_iso())

    # Public routes & PWA manifest
    for path in ["/", "/feed", "/alerts", "/sources", "/methodology", "/manifest.webmanifest", "/sw.js", "/api/v1/prices", "/api/v1/feed", "/api/v1/alerts", "/api/v1/sources"]:
        resp = client.get(path)
        assert resp.status_code == 200, f"Failed {path}"

    assert "International-spot-based estimate" in client.get("/").text

    # Web Push key + subscribe + mocked dispatch
    key_r = client.get("/api/v1/push/vapid-public-key")
    assert len(key_r.json()["publicKey"]) > 20
    sub_r = client.post("/api/v1/push/subscribe", json={"endpoint": "https://push.example.com/sub/1", "p256dh": "key1", "auth": "auth1"})
    assert sub_r.status_code == 200

    pushed: list[str] = []
    monkeypatch.setattr("taza_khabari.channels.webpush.webpush", lambda **kw: pushed.append(kw["data"]))
    res_push = await app.state.tk.webpush.send_test()
    assert res_push.ok is True
    assert len(pushed) == 1

    # Public dashboard toggle: password & off
    repo.set_setting("public_dashboard_mode", "password")
    assert client.get("/", follow_redirects=False).status_code == 303
    repo.set_setting("public_dashboard_mode", "off")
    assert client.get("/").status_code == 503
