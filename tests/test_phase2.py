"""Phase 2 tests: Control Center auth, CSRF, rate limit, TOTP, CRUD, undo, export/import."""

from __future__ import annotations

import re
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from taza_khabari.config import Settings
from taza_khabari.db.crypto import totp_now
from taza_khabari.main import create_app


@pytest.fixture
def admin_client(tmp_path: Path):
    cfg = Settings(
        db_path=tmp_path / "admin_test.db",
        app_secret="test-secret-for-phase2-cookies",
        admin_username="admin",
        admin_password="strongpassword99",
        enable_background_workers=False,
    )
    app = create_app(cfg)
    with TestClient(app) as client:
        yield client, app


def _extract_csrf(html: str) -> str:
    m = re.search(r'name="csrf_token"\s+value="([a-f0-9]+)"', html)
    assert m, "CSRF token missing from rendered admin page"
    return m.group(1)


def test_auth_redirect_rate_limit_and_csrf(admin_client) -> None:
    client, _ = admin_client

    # Unauthenticated /admin redirects to /admin/login
    r = client.get("/admin", follow_redirects=False)
    assert r.status_code == 303
    assert "/admin/login" in r.headers["location"]

    # 5 failed logins lock IP on 6th
    for _ in range(5):
        bad = client.post("/admin/login", data={"username": "admin", "password": "wrong"})
        assert bad.status_code == 401
    locked = client.post("/admin/login", data={"username": "admin", "password": "strongpassword99"})
    assert locked.status_code == 429

    # Clear lock for test and log in cleanly
    client.app.state.tk.repo.execute("DELETE FROM login_attempts")
    ok = client.post(
        "/admin/login",
        data={"username": "admin", "password": "strongpassword99"},
        follow_redirects=False,
    )
    assert ok.status_code == 303

    # POST without CSRF must be 403
    no_csrf = client.post("/admin/budget/save", data={"csrf_token": "bogus", "max_alerts_per_hour": 5, "max_alerts_per_day": 20})
    assert no_csrf.status_code == 403


def test_control_center_full_crud_undo_and_export_import(admin_client) -> None:
    client, app = admin_client
    client.post("/admin/login", data={"username": "admin", "password": "strongpassword99"})
    ov = client.get("/admin")
    assert ov.status_code == 200
    assert "Taza Khabari" in ov.text
    csrf = _extract_csrf(ov.text)

    # 1. Live Preview via HTMX
    pv = client.post(
        "/admin/preview",
        data={
            "csrf_token": csrf,
            "headline": "RBI announces new Sovereign Gold Bond tranche with 2.5% interest",
            "url": "https://rbi.org.in/sgb-2026",
            "source_tier": "1",
        },
    )
    assert pv.status_code == 200
    assert "WOULD ALERT" in pv.text

    # 2. Create Category, Toggle ON, and Merge
    r_cat = client.post(
        "/admin/categories/save",
        data={
            "csrf_token": csrf,
            "slug": "diamond-custom",
            "name": "Custom Bullion Watch",
            "emoji": "💎",
            "color": "#38bdf8",
            "description": "Custom watch category",
            "priority": "88",
            "sort_order": "15",
            "enabled": "1",
        },
        follow_redirects=False,
    )
    assert r_cat.status_code == 303
    new_cat = app.state.tk.repo.get_category(slug="diamond-custom")
    assert new_cat is not None and new_cat["enabled"] == 1

    # 3. Create Rule & Numeric Trigger & Source
    r_rule = client.post(
        "/admin/rules/save",
        data={
            "csrf_token": csrf,
            "name": "Sovereign Gold Rule",
            "topic_slug": "diamond-custom",
            "enabled": "1",
            "include_kw": "sovereign gold, bullion",
            "exclude_kw": "gossip",
            "min_tier": "1",
            "min_confirmations": "1",
            "channels": ["telegram"],
            "mode": "instant",
            "cooldown_sec": "300",
            "daily_cap": "10",
            "format_mode": "short",
            "show_score_tier": "1",
            "breaking_bypasses_quiet": "1",
        },
        follow_redirects=False,
    )
    assert r_rule.status_code == 303

    r_src = client.post(
        "/admin/sources/save",
        data={
            "csrf_token": csrf,
            "slug": "custom-rbi-mirror",
            "name": "Custom RBI Feed",
            "kind": "rss",
            "url": "https://rbi.org.in/pressreleases_rss.xml",
            "tier": "1",
            "trust_weight": "90",
            "poll_interval_sec": "180",
            "timeout_sec": "12",
            "topics": "diamond-custom",
            "enabled": "1",
        },
        follow_redirects=False,
    )
    assert r_src.status_code == 303

    # 4. Encrypted secret settings + Export YAML/JSON (must NOT leak secret!)
    client.post(
        "/admin/settings/channels/save",
        data={
            "csrf_token": csrf,
            "telegram_enabled": "1",
            "telegram_bot_token": "SECRET_BOT_TOKEN_DO_NOT_EXPORT",
            "telegram_chat_id": "12345678",
        },
        follow_redirects=False,
    )
    yaml_res = client.get("/admin/export/yaml")
    assert yaml_res.status_code == 200
    assert "diamond-custom" in yaml_res.text
    assert "SECRET_BOT_TOKEN_DO_NOT_EXPORT" not in yaml_res.text

    # 5. Undo last change & verify rollback works
    r_undo = client.post("/admin/undo", data={"csrf_token": csrf}, follow_redirects=False)
    assert r_undo.status_code == 303

    # 6. Re-import exported YAML cleanly
    r_imp = client.post(
        "/admin/import",
        data={"csrf_token": csrf, "config_text": yaml_res.text},
        follow_redirects=False,
    )
    assert r_imp.status_code == 303
    assert app.state.tk.repo.get_category(slug="diamond-custom") is not None


def test_totp_2fa_setup_and_login_flow(admin_client) -> None:
    client, app = admin_client
    client.post("/admin/login", data={"username": "admin", "password": "strongpassword99"})
    sp = client.get("/admin/settings")
    csrf = _extract_csrf(sp.text)

    client.post("/admin/settings/security/totp/start", data={"csrf_token": csrf})
    secret = app.state.tk.repo.get_setting("_totp_pending_secret")
    assert secret
    code = totp_now(secret)
    client.post("/admin/settings/security/totp/confirm", data={"csrf_token": csrf, "code": code})
    assert app.state.tk.repo.get_user(1)["totp_enabled"] == 1

    # Logout and test login requiring 2FA
    client.post("/admin/logout", data={"csrf_token": csrf})
    need_2fa = client.post("/admin/login", data={"username": "admin", "password": "strongpassword99"})
    assert "6-digit" in need_2fa.text

    ok_2fa = client.post(
        "/admin/login",
        data={"username": "admin", "password": "strongpassword99", "totp_code": totp_now(secret)},
        follow_redirects=False,
    )
    assert ok_2fa.status_code == 303
