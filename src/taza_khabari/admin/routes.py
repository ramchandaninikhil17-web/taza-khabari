"""Control Center (admin web app) routes with CSRF, HTMX live updates, and versioning."""

from __future__ import annotations

import json
from datetime import timedelta
from pathlib import Path
from typing import Any

import httpx
from fastapi import APIRouter, Form, Query, Request
from fastapi.responses import HTMLResponse, PlainTextResponse, RedirectResponse
from fastapi.templating import Jinja2Templates

from taza_khabari.admin.auth import (
    authenticate_admin,
    check_rate_limit,
    clear_session_cookie,
    get_current_admin,
    make_csrf_token,
    record_login_result,
    set_session_cookie,
    verify_csrf,
)
from taza_khabari.channels.commands import build_digest_text
from taza_khabari.config import now_utc, to_tz_str
from taza_khabari.db.crypto import generate_totp_secret, totp_provisioning_uri, verify_totp
from taza_khabari.monitoring.cloud_sync import push_state_to_gist
from taza_khabari.pipeline.summarize import build_sample_alert_preview, format_alert_message
from taza_khabari.rules.backtest import run_backtest
from taza_khabari.rules.export_import import (
    export_config_json,
    export_config_yaml,
    import_config_text,
    undo_last_change,
)
from taza_khabari.rules.feedback import revert_feedback_event
from taza_khabari.rules.interview import INTERVIEW_QUESTIONS, build_interview_proposal
from taza_khabari.rules.nl_builder import (
    apply_pending_confirmation,
    build_nl_proposal,
    reject_pending_confirmation,
)
from taza_khabari.rules.teach import propose_rule_from_example
from taza_khabari.sources.catalogue import DEFAULT_TELEGRAM_CONFIG
from taza_khabari.sources.parsers import parse_json_api, parse_page_watch, parse_rss_or_atom

TEMPLATES_DIR = Path(__file__).resolve().parent.parent / "web" / "templates"
templates = Jinja2Templates(directory=str(TEMPLATES_DIR))
templates.env.filters["to_ist"] = lambda v: to_tz_str(v, "Asia/Kolkata", "%d %b %H:%M IST")
templates.env.filters["to_json"] = lambda v: json.dumps(v, indent=2, ensure_ascii=False)

router = APIRouter(prefix="/admin", tags=["admin"])


def _state(request: Request):
    return request.app.state.tk


def _require_admin(request: Request) -> dict[str, Any] | None:
    st = _state(request)
    return get_current_admin(request, st.settings.app_secret)


def _ctx(request: Request, active_tab: str, **extra: Any) -> dict[str, Any]:
    st = _state(request)
    sess = getattr(request.state, "admin_session", None)
    csrf = make_csrf_token(sess, st.settings.app_secret) if sess else ""
    return {
        "request": request,
        "active_tab": active_tab,
        "csrf_token": csrf,
        "theme": "light",
        "admin_user": sess.get("sub") if sess else "",
        "flash": request.query_params.get("flash", ""),
        "error": request.query_params.get("error", ""),
        **extra,
    }


def _redirect(path: str, *, flash: str = "", error: str = "") -> RedirectResponse:
    import urllib.parse

    q = {}
    if flash:
        q["flash"] = flash
    if error:
        q["error"] = error
    suffix = f"?{urllib.parse.urlencode(q)}" if q else ""
    return RedirectResponse(url=f"{path}{suffix}", status_code=303)


def _csv_list(raw: str) -> list[str]:
    return [x.strip() for x in (raw or "").replace("\n", ",").split(",") if x.strip()]


# ---- Auth ----

@router.get("/login", response_class=HTMLResponse)
def login_page(request: Request):
    if _require_admin(request):
        return RedirectResponse(url="/admin", status_code=303)
    st = _state(request)
    return templates.TemplateResponse(
        request,
        "admin/login.html",
        {"theme": st.repo.get_setting("theme", "dark"), "error": "", "need_totp": False, "username": st.settings.admin_username},
    )


@router.post("/login")
def login_submit(
    request: Request,
    username: str = Form(...),
    password: str = Form(...),
    totp_code: str = Form(""),
):
    st = _state(request)
    ip = request.client.host if request.client else "unknown"
    allowed, retry_min = check_rate_limit(st.repo, ip)
    if not allowed:
        return templates.TemplateResponse(
            request,
            "admin/login.html",
            {
                "theme": st.repo.get_setting("theme", "dark"),
                "error": f"Too many login attempts. Try again in {retry_min} minute(s).",
                "need_totp": False,
                "username": username,
            },
            status_code=429,
        )

    ok, msg, user = authenticate_admin(st.repo, username=username, password=password, totp_code=totp_code)
    if not ok or not user:
        if msg == "2FA_REQUIRED":
            return templates.TemplateResponse(
                request,
                "admin/login.html",
                {
                    "theme": st.repo.get_setting("theme", "dark"),
                    "error": "Enter your 6-digit 2FA authenticator code.",
                    "need_totp": True,
                    "username": username,
                },
            )
        record_login_result(st.repo, ip, False)
        return templates.TemplateResponse(
            request,
            "admin/login.html",
            {"theme": st.repo.get_setting("theme", "dark"), "error": msg, "need_totp": False, "username": username},
            status_code=401,
        )

    record_login_result(st.repo, ip, True)
    resp = RedirectResponse(url="/admin", status_code=303)
    is_https = st.settings.app_base_url.startswith("https://") and st.settings.app_env == "production"
    set_session_cookie(resp, user["username"], int(user["id"]), st.settings.app_secret, secure=is_https)
    return resp


@router.post("/logout")
def logout_submit(request: Request, csrf_token: str = Form("")):
    st = _state(request)
    if _require_admin(request):
        verify_csrf(request, csrf_token, st.settings.app_secret)
    resp = RedirectResponse(url="/admin/login", status_code=303)
    clear_session_cookie(resp)
    return resp


# ---- Overview & Live Preview ----

EVENT_TYPE_CHOICES: list[tuple[str, str]] = [
    ("rate_decision", "Rate Decisions (RBI / Fed / MPC)"),
    ("duty_tax_change", "Duty, Customs & GST Tax"),
    ("price_spike", "Price Spikes & Record Highs"),
    ("price_crash", "Price Crashes & Sell-offs"),
    ("disaster_alert", "Disasters & IMD / NDMA Alerts"),
    ("policy_announcement", "Policy & Exam Notifications"),
    ("regulation", "SEBI & Regulatory Circulars"),
    ("merger_ipo", "IPOs, Listings & Mergers"),
    ("company_results", "Corporate Earnings & Results"),
    ("election_result", "Elections & Polling"),
    ("war_ceasefire", "Conflicts & Geopolitics"),
    ("strike", "Strikes & Shutdowns"),
]


def _merged_tg_cfg(repo) -> dict[str, Any]:
    saved = repo.get_setting("telegram_config", {}) or {}
    return {**DEFAULT_TELEGRAM_CONFIG, **saved}


def _tg_cfg_from_form(form_data: Any, base: dict[str, Any] | None = None) -> dict[str, Any]:
    cur = dict(base or DEFAULT_TELEGRAM_CONFIG)
    levels = [x for x in form_data.getlist("alert_levels") if x in ("breaking", "important", "normal")]
    cur["header_brand"] = str(form_data.get("header_brand") or "TAZA KHABARI").strip() or "TAZA KHABARI"
    cur["alert_levels"] = levels or ["breaking"]
    cur["allow_price_alerts"] = form_data.get("allow_price_alerts") in ("1", "on", "true")
    cur["allow_digest_alerts"] = form_data.get("allow_digest_alerts") in ("1", "on", "true")
    cur["verification_mode"] = str(form_data.get("verification_mode") or "confirmed_and_developing")
    cur["summary_mode"] = str(form_data.get("summary_mode") or "simple")
    cur["language"] = str(form_data.get("language") or "en")
    cur["emoji_style"] = str(form_data.get("emoji_style") or "standard")
    cur["show_level_badge"] = form_data.get("show_level_badge") in ("1", "on", "true")
    cur["show_topic"] = form_data.get("show_topic") in ("1", "on", "true")
    cur["show_verification"] = form_data.get("show_verification") in ("1", "on", "true")
    cur["show_sources"] = form_data.get("show_sources") in ("1", "on", "true")
    cur["show_timestamps"] = form_data.get("show_timestamps") in ("1", "on", "true")
    cur["show_score"] = form_data.get("show_score") in ("1", "on", "true")
    cur["show_links"] = form_data.get("show_links") in ("1", "on", "true")
    try:
        cur["max_links"] = max(1, min(5, int(form_data.get("max_links") or 3)))
    except ValueError:
        cur["max_links"] = 3
    cur["show_disclaimer"] = form_data.get("show_disclaimer") in ("1", "on", "true")
    cur["include_inline_buttons"] = form_data.get("include_inline_buttons") in ("1", "on", "true")
    cur["disable_web_page_preview"] = form_data.get("disable_web_page_preview") in ("1", "on", "true")
    cur["silent_normal_alerts"] = form_data.get("silent_normal_alerts") in ("1", "on", "true")
    cur["custom_footer"] = str(form_data.get("custom_footer") or "").strip()
    cur["template_mode"] = "custom" if form_data.get("template_mode") == "custom" else "structured"
    cur["custom_template"] = str(form_data.get("custom_template") or "").strip()
    return cur


@router.get("/customize", response_class=HTMLResponse)
def customize_page(request: Request):
    if not _require_admin(request):
        return RedirectResponse(url="/admin/login", status_code=303)
    st = _state(request)
    pending = st.repo.fetch_all("SELECT * FROM pending_confirmations WHERE status='pending' ORDER BY id DESC")
    for p in pending:
        p["payload"] = json.loads(p["payload_json"] or "{}")
    sync_ok = bool(st.settings.github_sync_token and st.settings.github_sync_gist_id)
    tg_cfg = _merged_tg_cfg(st.repo)
    preview_text, preview_note = build_sample_alert_preview(st.repo, tg_cfg)
    global_excludes = st.repo.get_setting("global_exclude_keywords", []) or []
    allowed_events = st.repo.get_setting("allowed_event_types", []) or []
    recent_articles = [
        a for a in st.repo.list_recent_articles(hours=72, limit=25)
        if a.get("verification_status") in ("confirmed", "developing")
    ][:8]
    return templates.TemplateResponse(
        request,
        "admin/customize.html",
        _ctx(
            request,
            "customize",
            categories=st.repo.list_categories(),
            rules=st.repo.list_rules(),
            triggers=st.repo.list_numeric_triggers(),
            series=st.repo.list_numeric_series(),
            pending=pending,
            tg_cfg=tg_cfg,
            preview_text=preview_text,
            preview_note=preview_note,
            global_excludes=", ".join(global_excludes),
            allowed_event_types=allowed_events,
            event_type_choices=EVENT_TYPE_CHOICES,
            verification_mode=st.repo.get_setting("verification_mode", tg_cfg.get("verification_mode", "confirmed_and_developing")),
            recent_articles=recent_articles,
            max_alerts_per_hour=st.repo.get_setting("max_alerts_per_hour", 10),
            max_alerts_per_day=st.repo.get_setting("max_alerts_per_day", 40),
            bot_message_style=st.repo.get_setting("bot_message_style", "simple"),
            telegram_enabled=bool(st.repo.get_setting("telegram_enabled", st.settings.telegram_enabled)),
            pub=st.repo.get_all_public_settings(),
            cloud_sync_configured=sync_ok,
            last_sync_bucket=st.repo.get_setting("_last_gist_sync_min", ""),
        ),
    )


@router.post("/customize/telegram-credentials")
def customize_telegram_credentials(
    request: Request,
    csrf_token: str = Form(...),
    telegram_enabled: str = Form(""),
    telegram_bot_token: str = Form(""),
    telegram_chat_id: str = Form(""),
):
    if not _require_admin(request):
        return RedirectResponse(url="/admin/login", status_code=303)
    st = _state(request)
    verify_csrf(request, csrf_token, st.settings.app_secret)
    st.repo.set_setting("telegram_enabled", telegram_enabled in ("1", "on", "true"), actor="admin:customize")
    if telegram_bot_token.strip():
        st.repo.set_setting("telegram_bot_token", telegram_bot_token.strip(), is_secret=True, actor="admin:customize")
    if telegram_chat_id.strip():
        st.repo.set_setting("telegram_chat_id", telegram_chat_id.strip(), is_secret=True, actor="admin:customize")
    return _redirect("/admin/customize", flash="Telegram credentials saved & encrypted.")


@router.post("/customize/telegram-health", response_class=HTMLResponse)
async def customize_telegram_health(request: Request, csrf_token: str = Form(...)):
    if not _require_admin(request):
        return HTMLResponse("Unauthorized", status_code=401)
    st = _state(request)
    verify_csrf(request, csrf_token, st.settings.app_secret)
    ok, msg = await st.telegram.health_check()
    cls = "flash" if ok else "flash flash-err"
    txt = f"Connected to Telegram Bot {msg}" if ok else f"Telegram connection check failed: {msg}"
    return HTMLResponse(f"<div class='{cls}'>{txt}</div>")


@router.post("/customize/telegram-studio")
async def customize_telegram_studio(request: Request):
    if not _require_admin(request):
        return RedirectResponse(url="/admin/login", status_code=303)
    st = _state(request)
    form = await request.form()
    verify_csrf(request, str(form.get("csrf_token") or ""), st.settings.app_secret)
    tg_cfg = _tg_cfg_from_form(form, _merged_tg_cfg(st.repo))
    st.repo.set_setting("telegram_config", tg_cfg, actor="admin:customize")
    st.repo.set_setting("verification_mode", tg_cfg["verification_mode"], actor="admin:customize")
    st.repo.set_setting("language", tg_cfg["language"], actor="admin:customize")
    st.repo.set_setting(
        "bot_message_style",
        "detailed" if tg_cfg["summary_mode"] in ("short", "full") else "simple",
        actor="admin:customize",
    )
    if "global_excludes" in form:
        st.repo.set_setting("global_exclude_keywords", _csv_list(str(form.get("global_excludes") or "")), actor="admin:customize")
    if form.get("filter_events_submitted") == "1":
        ev_list = [str(x) for x in form.getlist("allowed_event_types") if str(x).strip()]
        st.repo.set_setting("allowed_event_types", ev_list, actor="admin:customize")
    if form.get("max_alerts_per_hour") and str(form.get("max_alerts_per_hour")).isdigit():
        st.repo.set_setting("max_alerts_per_hour", int(form.get("max_alerts_per_hour")), actor="admin:customize")
    if form.get("max_alerts_per_day") and str(form.get("max_alerts_per_day")).isdigit():
        st.repo.set_setting("max_alerts_per_day", int(form.get("max_alerts_per_day")), actor="admin:customize")
    st.repo.save_config_snapshot("Updated Telegram Studio & alert-type filters", actor="admin:customize")
    if request.headers.get("HX-Request"):
        preview_text, preview_note = build_sample_alert_preview(st.repo, tg_cfg)
        return HTMLResponse(
            f"<div class='flash'>Saved Telegram Studio settings!</div>"
            f"<pre class='tg-preview-box'>{preview_text}</pre>"
            f"<div class='muted'>{preview_note}</div>"
        )
    return _redirect("/admin/customize", flash="Saved Telegram Studio & exact alert-type filters!")


@router.post("/customize/preview-telegram", response_class=HTMLResponse)
async def customize_preview_telegram(request: Request):
    if not _require_admin(request):
        return HTMLResponse("Unauthorized", status_code=401)
    st = _state(request)
    form = await request.form()
    verify_csrf(request, str(form.get("csrf_token") or ""), st.settings.app_secret)
    tg_cfg = _tg_cfg_from_form(form, _merged_tg_cfg(st.repo))
    preview_text, preview_note = build_sample_alert_preview(st.repo, tg_cfg)
    import html as _html
    return HTMLResponse(
        f"<pre class='tg-preview-box'>{_html.escape(preview_text)}</pre>"
        f"<div class='muted' style='margin-top:0.35rem;'>{_html.escape(preview_note)}</div>"
    )


@router.post("/customize/send-preview", response_class=HTMLResponse)
async def customize_send_preview(request: Request):
    if not _require_admin(request):
        return HTMLResponse("Unauthorized", status_code=401)
    st = _state(request)
    form = await request.form()
    verify_csrf(request, str(form.get("csrf_token") or ""), st.settings.app_secret)
    custom_msg = str(form.get("custom_broadcast") or "").strip()
    if custom_msg:
        res = await st.telegram.send_text(custom_msg)
    else:
        tg_cfg = _tg_cfg_from_form(form, _merged_tg_cfg(st.repo)) if "header_brand" in form else _merged_tg_cfg(st.repo)
        preview_text, _ = build_sample_alert_preview(st.repo, tg_cfg)
        res = await st.telegram.send_text(preview_text)
    if res.ok:
        return HTMLResponse(f"<div class='flash'>Sent to Telegram successfully (Message ID {res.external_id or 'ok'}).</div>")
    return HTMLResponse(f"<div class='flash flash-err'>Telegram send failed: {res.error}</div>")


@router.post("/customize/topics-batch")
def customize_topics_batch(
    request: Request,
    csrf_token: str = Form(...),
    enabled_ids: list[str] = Form([]),
):
    if not _require_admin(request):
        return RedirectResponse(url="/admin/login", status_code=303)
    st = _state(request)
    verify_csrf(request, csrf_token, st.settings.app_secret)
    wanted = {int(x) for x in enabled_ids if x.isdigit()}
    for c in st.repo.list_categories():
        should_on = int(c["id"]) in wanted
        if bool(c["enabled"]) != should_on:
            st.repo.toggle_category(int(c["id"]), should_on, actor="admin:batch")
    return _redirect("/admin/customize", flash=f"Saved! {len(wanted)} topic(s) active now.")


@router.post("/customize/quick-nl")
async def customize_quick_nl(
    request: Request,
    csrf_token: str = Form(...),
    sentence: str = Form(...),
    apply_now: str = Form(""),
):
    if not _require_admin(request):
        return RedirectResponse(url="/admin/login", status_code=303)
    st = _state(request)
    verify_csrf(request, csrf_token, st.settings.app_secret)
    async with httpx.AsyncClient() as client:
        out = await build_nl_proposal(st.repo, sentence.strip(), ai_cfg=st.engine._ai_cfg(), client=client)
    if apply_now == "1":
        msg = apply_pending_confirmation(st.repo, int(out["confirmation_id"]), actor="admin:quick")
        return _redirect("/admin/customize", flash=f"Saved directly! {msg}")
    return _redirect("/admin/customize", flash="Review your new rule below and click Confirm & Save.")


@router.post("/customize/quick-topic")
def customize_quick_topic(
    request: Request,
    csrf_token: str = Form(...),
    name: str = Form(...),
    keywords: str = Form(...),
    emoji: str = Form("📰"),
):
    if not _require_admin(request):
        return RedirectResponse(url="/admin/login", status_code=303)
    st = _state(request)
    verify_csrf(request, csrf_token, st.settings.app_secret)
    clean_name = name.strip()
    slug = "-".join("".join(ch if ch.isalnum() else " " for ch in clean_name.lower()).split())
    if not slug:
        return _redirect("/admin/customize", error="Please enter a valid topic name.")
    st.repo.upsert_category(
        {
            "slug": slug,
            "name": clean_name,
            "emoji": emoji.strip() or "📰",
            "color": "#38bdf8",
            "description": f"Custom topic: {keywords.strip()}",
            "priority": 75,
            "sort_order": 5,
            "enabled": True,
        },
        actor="admin:customize",
    )
    kw_list = _csv_list(keywords) or [clean_name.lower()]
    st.repo.upsert_rule(
        {
            "name": f"Quick Rule: {clean_name}",
            "topic_slug": slug,
            "enabled": True,
            "match": {
                "include": kw_list,
                "exclude": ["celebrity", "gossip"],
                "min_tier": 2,
                "min_confirmations": 1,
                "allow_developing": False,
            },
            "importance": {"keyword_weights": {k: 12 for k in kw_list[:4]}, "override": "none"},
            "delivery": {"channels": ["telegram"], "mode": "instant", "cooldown_sec": 300, "daily_cap": 20, "format": "short", "show_score_tier": True},
            "schedule": {"breaking_bypasses_quiet": True},
        },
        actor="admin:customize",
    )
    return _redirect("/admin/customize", flash=f"Created & enabled custom topic '{clean_name}'!")


@router.post("/customize/message-style")
def customize_message_style(
    request: Request,
    csrf_token: str = Form(...),
    bot_message_style: str = Form("simple"),
):
    if not _require_admin(request):
        return RedirectResponse(url="/admin/login", status_code=303)
    st = _state(request)
    verify_csrf(request, csrf_token, st.settings.app_secret)
    style = "detailed" if bot_message_style == "detailed" else "simple"
    st.repo.set_setting("bot_message_style", style, actor="admin:customize")
    return _redirect("/admin/customize", flash=f"Bot message style set to '{style}'.")


@router.post("/customize/cloud-sync")
async def customize_cloud_sync(
    request: Request,
    csrf_token: str = Form(...),
    github_token: str = Form(""),
    github_gist_id: str = Form(""),
):
    if not _require_admin(request):
        return RedirectResponse(url="/admin/login", status_code=303)
    st = _state(request)
    verify_csrf(request, csrf_token, st.settings.app_secret)
    tok = github_token.strip() or str(st.repo.get_setting("github_sync_token", st.settings.github_sync_token) or "")
    gid = github_gist_id.strip() or str(st.repo.get_setting("github_sync_gist_id", st.settings.github_sync_gist_id) or "")
    if github_token.strip():
        st.repo.set_setting("github_sync_token", github_token.strip(), is_secret=True, actor="admin")
    try:
        res = await push_state_to_gist(st.settings, token_override=tok, gist_id_override=gid)
        if res.get("ok"):
            new_gid = res.get("gist_id", "")
            if new_gid:
                st.repo.set_setting("github_sync_gist_id", new_gid, actor="admin")
            return _redirect("/admin/customize", flash=f"Saved to private Cloud Gist ({new_gid})!")
        return _redirect("/admin/customize", error="Paste your GitHub Token first to enable automatic Cloud Gist sync.")
    except Exception as exc:
        return _redirect("/admin/customize", error=f"Cloud sync failed: {exc}")


@router.get("", response_class=HTMLResponse)
def overview_page(request: Request):
    if not _require_admin(request):
        return RedirectResponse(url="/admin/login", status_code=303)
    st = _state(request)
    cats = st.repo.list_categories()
    srcs = st.repo.list_sources()
    alerts = st.repo.list_alerts(limit=8)
    mute_until = st.repo.get_setting("global_mute_until")
    return templates.TemplateResponse(
        request,
        "admin/overview.html",
        _ctx(
            request,
            "overview",
            categories=cats,
            sources=srcs,
            healthy_sources=sum(1 for s in srcs if s["enabled"] and not s["last_error"]),
            alerts=alerts,
            alerts_24h=st.repo.count_sent_alerts(hours=24),
            articles_24h=len(st.repo.list_recent_articles(hours=24, limit=200)),
            tg_enabled=st.telegram.is_enabled(),
            mute_until=mute_until,
            ai_enabled=bool(st.repo.get_setting("ai_enabled", False)),
        ),
    )


@router.post("/poll-now")
async def admin_poll_now(
    request: Request,
    csrf_token: str = Form(...),
    next_url: str = Form("/admin"),
):
    if not _require_admin(request):
        if request.headers.get("HX-Request"):
            return HTMLResponse("Unauthorized", status_code=401)
        return RedirectResponse(url="/admin/login", status_code=303)
    st = _state(request)
    verify_csrf(request, csrf_token, st.settings.app_secret)

    price_res = await st.engine.poll_due_series(force=True)
    src_res = await st.engine.poll_due_sources(force=True)
    flushed = await st.dispatcher.flush_pending()
    if price_res:
        st.publish_event("prices", {"updated": len(price_res)})
    if src_res:
        st.publish_event("feed", {"polled": len(src_res)})
    if flushed:
        st.publish_event("alerts", {"dispatched": len(flushed)})

    ok_sources = sum(1 for r in src_res if r.get("ok"))
    new_arts = sum(int(r.get("new_articles") or 0) for r in src_res)
    msg = (
        f"Live Poll Complete: {ok_sources}/{len(src_res)} sources responded, "
        f"{new_arts} new stories ingested, {len(price_res)} price series updated, "
        f"{len(flushed)} alert(s) dispatched."
    )
    if request.headers.get("HX-Request"):
        return HTMLResponse(f"<div class='flash'>{msg}</div>")
    safe_next = next_url if next_url.startswith("/") else "/admin"
    return _redirect(safe_next, flash=msg)


@router.post("/articles/{article_id}/push-telegram")
async def admin_push_article_telegram(
    request: Request,
    article_id: int,
    csrf_token: str = Form(...),
    next_url: str = Form("/feed"),
):
    if not _require_admin(request):
        if request.headers.get("HX-Request"):
            return HTMLResponse("Unauthorized", status_code=401)
        return RedirectResponse(url="/admin/login", status_code=303)
    st = _state(request)
    verify_csrf(request, csrf_token, st.settings.app_secret)
    art = st.repo.fetch_one("SELECT * FROM articles WHERE id = ?", (article_id,))
    if not art:
        if request.headers.get("HX-Request"):
            return HTMLResponse("<div class='flash flash-err'>Article not found.</div>")
        return _redirect(next_url, error="Article not found.")

    topics = json.loads(art.get("matched_topics_json") or "[]")
    topic_slug = topics[0] if topics else "general"
    cat = st.repo.get_category(slug=topic_slug)
    topic_name = cat["name"] if cat else topic_slug.replace("-", " ").title()
    score = int(art.get("importance_score") or 60)
    level = "breaking" if score >= 75 else ("important" if score >= 50 else "normal")
    tg_cfg = _merged_tg_cfg(st.repo)
    body_text = format_alert_message(
        headline=art["title"],
        summary=art.get("summary") or "",
        topic_name=topic_name,
        topic_slug=topic_slug,
        alert_level=level,
        verification_status=art.get("verification_status") or "developing",
        articles=[art],
        score=score,
        timezone_name=str(st.repo.get_setting("timezone", st.settings.app_timezone) or "Asia/Kolkata"),
        tg_cfg=tg_cfg,
    )
    res = await st.telegram.send_text(body_text)
    if request.headers.get("HX-Request"):
        cls = "flash" if res.ok else "flash flash-err"
        txt = f"Pushed story #{article_id} to Telegram ({res.external_id or 'sent'})." if res.ok else f"Failed: {res.error}"
        return HTMLResponse(f"<div class='{cls}'>{txt}</div>")
    if res.ok:
        return _redirect(next_url, flash=f"Pushed story #{article_id} to Telegram.")
    return _redirect(next_url, error=f"Telegram send failed: {res.error}")


@router.post("/alerts/{alert_id}/dispatch")
async def admin_dispatch_alert_now(
    request: Request,
    alert_id: int,
    csrf_token: str = Form(...),
    next_url: str = Form("/admin"),
):
    if not _require_admin(request):
        return RedirectResponse(url="/admin/login", status_code=303)
    st = _state(request)
    verify_csrf(request, csrf_token, st.settings.app_secret)
    alert = st.repo.get_alert(alert_id)
    if not alert:
        return _redirect(next_url, error=f"Alert #{alert_id} not found.")
    res = await st.telegram.send_alert(alert)
    st.repo.update_delivery_status(
        alert_id,
        "telegram",
        status=res.status,
        external_message_id=res.external_id,
        error=res.error,
    )
    if res.ok:
        st.repo.mark_alert_status(alert_id, "sent")
        return _redirect(next_url, flash=f"Alert #{alert_id} delivered to Telegram.")
    st.repo.mark_alert_status(alert_id, "failed")
    return _redirect(next_url, error=f"Telegram delivery failed: {res.error}")


@router.post("/preview", response_class=HTMLResponse)
def live_preview_htmx(
    request: Request,
    csrf_token: str = Form(...),
    headline: str = Form(...),
    url: str = Form("https://rbi.org.in/preview"),
    source_tier: int = Form(1),
):
    if not _require_admin(request):
        return HTMLResponse("Unauthorized", status_code=401)
    st = _state(request)
    verify_csrf(request, csrf_token, st.settings.app_secret)
    res = st.engine.live_preview(headline.strip(), url=url.strip() or "https://rbi.org.in/preview", source_tier=source_tier)
    return templates.TemplateResponse(request, "admin/_preview_result.html", _ctx(request, "overview", preview=res))


# ---- Categories Tree ----

@router.get("/categories", response_class=HTMLResponse)
def categories_page(request: Request):
    if not _require_admin(request):
        return RedirectResponse(url="/admin/login", status_code=303)
    st = _state(request)
    cats = st.repo.list_categories()
    by_id = {c["id"]: c for c in cats}
    for c in cats:
        c["parent_name"] = by_id[c["parent_id"]]["name"] if c.get("parent_id") in by_id else "Root"
    return templates.TemplateResponse(request, "admin/categories.html", _ctx(request, "categories", categories=cats))


@router.post("/categories/{cat_id}/toggle", response_class=HTMLResponse)
def category_toggle(request: Request, cat_id: int, csrf_token: str = Form(...), enabled: int = Form(0)):
    if not _require_admin(request):
        return HTMLResponse("Unauthorized", status_code=401)
    st = _state(request)
    verify_csrf(request, csrf_token, st.settings.app_secret)
    st.repo.toggle_category(cat_id, bool(enabled), actor="admin")
    cat = st.repo.get_category(category_id=cat_id)
    if request.headers.get("HX-Request"):
        return templates.TemplateResponse(
            request, "admin/_cat_toggle_btn.html", _ctx(request, "categories", cat=cat)
        )
    return _redirect("/admin/categories", flash="Category updated.")


@router.post("/categories/save")
def category_save(
    request: Request,
    csrf_token: str = Form(...),
    cat_id: str = Form(""),
    parent_id: str = Form(""),
    slug: str = Form(...),
    name: str = Form(...),
    emoji: str = Form("📰"),
    color: str = Form("#38bdf8"),
    description: str = Form(""),
    priority: int = Form(50),
    sort_order: int = Form(10),
    enabled: str = Form(""),
):
    if not _require_admin(request):
        return RedirectResponse(url="/admin/login", status_code=303)
    st = _state(request)
    verify_csrf(request, csrf_token, st.settings.app_secret)
    clean_slug = slug.strip().lower().replace(" ", "-")
    st.repo.upsert_category(
        {
            "id": int(cat_id) if cat_id.strip().isdigit() else None,
            "parent_id": int(parent_id) if parent_id.strip().isdigit() else None,
            "slug": clean_slug,
            "name": name.strip(),
            "emoji": emoji.strip() or "📰",
            "color": color.strip() or "#38bdf8",
            "description": description.strip(),
            "priority": priority,
            "sort_order": sort_order,
            "enabled": enabled in ("1", "on", "true"),
        },
        actor="admin",
    )
    return _redirect("/admin/categories", flash=f"Saved category '{name.strip()}'.")


@router.post("/categories/merge")
def category_merge(
    request: Request,
    csrf_token: str = Form(...),
    source_id: int = Form(...),
    target_id: int = Form(...),
):
    if not _require_admin(request):
        return RedirectResponse(url="/admin/login", status_code=303)
    st = _state(request)
    verify_csrf(request, csrf_token, st.settings.app_secret)
    try:
        st.repo.merge_categories(source_id, target_id, actor="admin")
        return _redirect("/admin/categories", flash="Merged category and reassigned rules.")
    except ValueError as exc:
        return _redirect("/admin/categories", error=str(exc))


@router.post("/categories/{cat_id}/delete")
def category_delete(request: Request, cat_id: int, csrf_token: str = Form(...)):
    if not _require_admin(request):
        return RedirectResponse(url="/admin/login", status_code=303)
    st = _state(request)
    verify_csrf(request, csrf_token, st.settings.app_secret)
    st.repo.delete_category(cat_id, actor="admin")
    return _redirect("/admin/categories", flash="Category deleted.")


# ---- Rules ----

@router.get("/rules", response_class=HTMLResponse)
def rules_page(request: Request, edit_id: int | None = Query(None)):
    if not _require_admin(request):
        return RedirectResponse(url="/admin/login", status_code=303)
    st = _state(request)
    rules = st.repo.list_rules()
    edit_rule = st.repo.get_rule(edit_id) if edit_id else None
    return templates.TemplateResponse(
        request,
        "admin/rules.html",
        _ctx(
            request,
            "rules",
            rules=rules,
            edit_rule=edit_rule,
            categories=st.repo.list_categories(),
            sources=st.repo.list_sources(),
        ),
    )


@router.post("/rules/save")
def rule_save(
    request: Request,
    csrf_token: str = Form(...),
    rule_id: str = Form(""),
    name: str = Form(...),
    topic_slug: str = Form(...),
    enabled: str = Form(""),
    include_kw: str = Form(""),
    exclude_kw: str = Form(""),
    and_group: str = Form(""),
    not_terms: str = Form(""),
    regex: str = Form(""),
    entities: str = Form(""),
    event_types: str = Form(""),
    allow_sources: str = Form(""),
    block_sources: str = Form(""),
    min_tier: int = Form(2),
    min_confirmations: int = Form(1),
    allow_developing: str = Form(""),
    languages: str = Form("en,hi,hinglish"),
    region: str = Form("all"),
    keyword_weights_json: str = Form("{}"),
    event_weights_json: str = Form("{}"),
    override: str = Form("none"),
    channels: list[str] = Form(["telegram"]),
    alert_levels: list[str] = Form(["breaking", "important", "normal"]),
    mode: str = Form("instant"),
    cooldown_sec: int = Form(300),
    daily_cap: int = Form(20),
    format_mode: str = Form("short"),
    show_score_tier: str = Form(""),
    delivery_language: str = Form("en"),
    emoji_style: str = Form("standard"),
    quiet_start: str = Form(""),
    quiet_end: str = Form(""),
    quiet_days: str = Form(""),
    breaking_bypasses_quiet: str = Form(""),
):
    if not _require_admin(request):
        return RedirectResponse(url="/admin/login", status_code=303)
    st = _state(request)
    verify_csrf(request, csrf_token, st.settings.app_secret)
    try:
        kw_w = json.loads(keyword_weights_json or "{}")
        ev_w = json.loads(event_weights_json or "{}")
    except json.JSONDecodeError as exc:
        return _redirect("/admin/rules", error=f"Invalid weights JSON: {exc}")

    and_groups = [_csv_list(and_group)] if and_group.strip() else []
    st.repo.upsert_rule(
        {
            "id": int(rule_id) if rule_id.strip().isdigit() else None,
            "name": name.strip(),
            "topic_slug": topic_slug,
            "enabled": enabled in ("1", "on", "true"),
            "match": {
                "include": _csv_list(include_kw),
                "exclude": _csv_list(exclude_kw),
                "and_groups": and_groups,
                "not_terms": _csv_list(not_terms),
                "regex": regex.strip(),
                "entities": _csv_list(entities),
                "event_types": _csv_list(event_types),
                "allow_sources": _csv_list(allow_sources),
                "block_sources": _csv_list(block_sources),
                "min_tier": min_tier,
                "min_confirmations": min_confirmations,
                "allow_developing": allow_developing in ("1", "on", "true"),
                "languages": _csv_list(languages),
                "region": region.strip() or "all",
            },
            "importance": {
                "keyword_weights": kw_w,
                "event_weights": ev_w,
                "override": override,
            },
            "delivery": {
                "channels": channels or ["telegram"],
                "alert_levels": [lv for lv in alert_levels if lv in ("breaking", "important", "normal")] or ["breaking", "important", "normal"],
                "mode": mode,
                "cooldown_sec": cooldown_sec,
                "daily_cap": daily_cap,
                "format": format_mode,
                "show_score_tier": show_score_tier in ("1", "on", "true"),
                "language": delivery_language,
                "emoji_style": emoji_style,
            },
            "schedule": {
                "quiet_start": quiet_start.strip(),
                "quiet_end": quiet_end.strip(),
                "quiet_days": _csv_list(quiet_days),
                "breaking_bypasses_quiet": breaking_bypasses_quiet in ("1", "on", "true"),
            },
        },
        actor="admin",
    )
    return _redirect("/admin/rules", flash=f"Saved rule '{name.strip()}'.")


@router.post("/rules/{rule_id}/snooze")
def rule_snooze(request: Request, rule_id: int, csrf_token: str = Form(...), hours: int = Form(1)):
    if not _require_admin(request):
        return RedirectResponse(url="/admin/login", status_code=303)
    st = _state(request)
    verify_csrf(request, csrf_token, st.settings.app_secret)
    r = st.repo.get_rule(rule_id)
    if r:
        r["snoozed_until"] = (now_utc() + timedelta(hours=hours)).isoformat() if hours > 0 else None
        st.repo.upsert_rule(r, actor="admin")
    return _redirect("/admin/rules", flash="Updated rule snooze timer.")


@router.post("/rules/{rule_id}/delete")
def rule_delete(request: Request, rule_id: int, csrf_token: str = Form(...)):
    if not _require_admin(request):
        return RedirectResponse(url="/admin/login", status_code=303)
    st = _state(request)
    verify_csrf(request, csrf_token, st.settings.app_secret)
    st.repo.delete_rule(rule_id, actor="admin")
    return _redirect("/admin/rules", flash="Rule deleted.")


# ---- Numeric Watchers ----

@router.get("/watchers", response_class=HTMLResponse)
def watchers_page(request: Request):
    if not _require_admin(request):
        return RedirectResponse(url="/admin/login", status_code=303)
    st = _state(request)
    series = st.repo.list_numeric_series()
    for s in series:
        ticks = st.repo.list_price_ticks(s["id"], limit=1)
        s["latest"] = ticks[0] if ticks else None
    triggers = st.repo.list_numeric_triggers()
    return templates.TemplateResponse(
        request, "admin/watchers.html", _ctx(request, "watchers", series=series, triggers=triggers)
    )


@router.post("/watchers/trigger/save")
def trigger_save(
    request: Request,
    csrf_token: str = Form(...),
    trigger_id: str = Form(""),
    series_id: int = Form(...),
    name: str = Form(...),
    trigger_type: str = Form(...),
    threshold_value: float = Form(...),
    window_minutes: int = Form(60),
    cooldown_sec: int = Form(900),
    channels: list[str] = Form(["telegram"]),
    template: str = Form(""),
    enabled: str = Form(""),
):
    if not _require_admin(request):
        return RedirectResponse(url="/admin/login", status_code=303)
    st = _state(request)
    verify_csrf(request, csrf_token, st.settings.app_secret)
    st.repo.upsert_numeric_trigger(
        {
            "id": int(trigger_id) if trigger_id.strip().isdigit() else None,
            "series_id": series_id,
            "name": name.strip(),
            "trigger_type": trigger_type,
            "threshold_value": threshold_value,
            "window_minutes": window_minutes,
            "cooldown_sec": cooldown_sec,
            "channels": channels or ["telegram"],
            "template": template.strip(),
            "enabled": enabled in ("1", "on", "true"),
        },
        actor="admin",
    )
    return _redirect("/admin/watchers", flash=f"Saved numeric trigger '{name.strip()}'.")


@router.post("/watchers/trigger/{trigger_id}/delete")
def trigger_delete(request: Request, trigger_id: int, csrf_token: str = Form(...)):
    if not _require_admin(request):
        return RedirectResponse(url="/admin/login", status_code=303)
    st = _state(request)
    verify_csrf(request, csrf_token, st.settings.app_secret)
    st.repo.delete_numeric_trigger(trigger_id, actor="admin")
    return _redirect("/admin/watchers", flash="Numeric trigger deleted.")


@router.post("/watchers/series/{series_id}/update")
def series_update(
    request: Request,
    series_id: int,
    csrf_token: str = Form(...),
    tolerance_pct: float = Form(0.3),
    min_providers: int = Form(2),
    poll_interval_sec: int = Form(60),
    enabled: str = Form(""),
):
    if not _require_admin(request):
        return RedirectResponse(url="/admin/login", status_code=303)
    st = _state(request)
    verify_csrf(request, csrf_token, st.settings.app_secret)
    s = st.repo.get_numeric_series(series_id=series_id)
    if s:
        s["tolerance_pct"] = tolerance_pct
        s["min_providers"] = min_providers
        s["poll_interval_sec"] = poll_interval_sec
        s["enabled"] = enabled in ("1", "on", "true")
        st.repo.upsert_numeric_series(s, actor="admin")
    return _redirect("/admin/watchers", flash="Updated series settings.")


# ---- Source Manager ----

@router.get("/sources", response_class=HTMLResponse)
def sources_page(request: Request, edit_id: int | None = Query(None)):
    if not _require_admin(request):
        return RedirectResponse(url="/admin/login", status_code=303)
    st = _state(request)
    sources = st.repo.list_sources()
    edit_src = st.repo.get_source(source_id=edit_id) if edit_id else None
    logs = st.repo.list_source_logs(limit=25)
    return templates.TemplateResponse(
        request,
        "admin/sources.html",
        _ctx(request, "sources", sources=sources, edit_src=edit_src, logs=logs, categories=st.repo.list_categories()),
    )


@router.post("/sources/save")
def source_save(
    request: Request,
    csrf_token: str = Form(...),
    source_id: str = Form(""),
    slug: str = Form(...),
    name: str = Form(...),
    kind: str = Form(...),
    url: str = Form(...),
    tier: int = Form(2),
    trust_weight: int = Form(75),
    poll_interval_sec: int = Form(180),
    timeout_sec: int = Form(12),
    topics: str = Form(""),
    config_json: str = Form("{}"),
    enabled: str = Form(""),
):
    if not _require_admin(request):
        return RedirectResponse(url="/admin/login", status_code=303)
    st = _state(request)
    verify_csrf(request, csrf_token, st.settings.app_secret)
    try:
        cfg = json.loads(config_json or "{}")
    except json.JSONDecodeError as exc:
        return _redirect("/admin/sources", error=f"Invalid source config JSON: {exc}")

    st.repo.upsert_source(
        {
            "id": int(source_id) if source_id.strip().isdigit() else None,
            "slug": slug.strip().lower().replace(" ", "-"),
            "name": name.strip(),
            "kind": kind,
            "url": url.strip(),
            "tier": tier,
            "trust_weight": trust_weight,
            "poll_interval_sec": poll_interval_sec,
            "timeout_sec": timeout_sec,
            "topics": _csv_list(topics),
            "config": cfg,
            "enabled": enabled in ("1", "on", "true"),
        },
        actor="admin",
    )
    return _redirect("/admin/sources", flash=f"Saved source '{name.strip()}'.")


@router.post("/sources/{source_id}/test", response_class=HTMLResponse)
async def source_test_now(request: Request, source_id: int, csrf_token: str = Form(...)):
    if not _require_admin(request):
        return HTMLResponse("Unauthorized", status_code=401)
    st = _state(request)
    verify_csrf(request, csrf_token, st.settings.app_secret)
    src = st.repo.get_source(source_id=source_id)
    if not src:
        return HTMLResponse("<div class='flash flash-err'>Source not found.</div>")

    async with httpx.AsyncClient() as client:
        res = await st.engine.fetcher.fetch(client, src["url"], timeout_sec=src["timeout_sec"], ignore_circuit=True)
        items = []
        err = res.error
        if res.ok and res.content:
            try:
                if src["kind"] == "rss":
                    items = parse_rss_or_atom(res.content, src["url"])
                elif src["kind"] == "json_api":
                    items = parse_json_api(res.content, src["config"], src["url"])
                elif src["kind"] == "page_watch":
                    items = parse_page_watch(res.content, src["config"], src["url"])
            except Exception as exc:
                err = f"ParseError: {exc}"

    ok = res.ok and not err and len(items) > 0
    return templates.TemplateResponse(
        request,
        "admin/_source_test_result.html",
        _ctx(request, "sources", source=src, ok=ok, status_code=res.status_code, latency_ms=res.latency_ms, items=items[:5], error=err),
    )


@router.post("/sources/{source_id}/delete")
def source_delete(request: Request, source_id: int, csrf_token: str = Form(...)):
    if not _require_admin(request):
        return RedirectResponse(url="/admin/login", status_code=303)
    st = _state(request)
    verify_csrf(request, csrf_token, st.settings.app_secret)
    st.repo.delete_source(source_id, actor="admin")
    return _redirect("/admin/sources", flash="Source deleted.")


# ---- Budget & Digests ----

@router.get("/budget", response_class=HTMLResponse)
def budget_page(request: Request):
    if not _require_admin(request):
        return RedirectResponse(url="/admin/login", status_code=303)
    st = _state(request)
    digests = st.repo.fetch_all("SELECT * FROM digest_schedule ORDER BY id ASC")
    return templates.TemplateResponse(
        request,
        "admin/budget.html",
        _ctx(
            request,
            "budget",
            max_alerts_per_hour=st.repo.get_setting("max_alerts_per_hour", 10),
            max_alerts_per_day=st.repo.get_setting("max_alerts_per_day", 40),
            global_mute_until=st.repo.get_setting("global_mute_until"),
            digests=digests,
            categories=st.repo.list_categories(),
            alerts_1h=st.repo.count_sent_alerts(hours=1),
            alerts_24h=st.repo.count_sent_alerts(hours=24),
        ),
    )


@router.post("/budget/save")
def budget_save(
    request: Request,
    csrf_token: str = Form(...),
    max_alerts_per_hour: int = Form(...),
    max_alerts_per_day: int = Form(...),
):
    if not _require_admin(request):
        return RedirectResponse(url="/admin/login", status_code=303)
    st = _state(request)
    verify_csrf(request, csrf_token, st.settings.app_secret)
    st.repo.set_setting("max_alerts_per_hour", max_alerts_per_hour, actor="admin")
    st.repo.set_setting("max_alerts_per_day", max_alerts_per_day, actor="admin")
    st.repo.save_config_snapshot("Updated alert budget", actor="admin")
    return _redirect("/admin/budget", flash="Alert budget updated.")


@router.post("/budget/mute")
def global_mute_action(request: Request, csrf_token: str = Form(...), hours: int = Form(0)):
    if not _require_admin(request):
        return RedirectResponse(url="/admin/login", status_code=303)
    st = _state(request)
    verify_csrf(request, csrf_token, st.settings.app_secret)
    until = (now_utc() + timedelta(hours=hours)).isoformat() if hours > 0 else None
    st.repo.set_setting("global_mute_until", until, actor="admin")
    msg = f"Globally muted non-BREAKING alerts for {hours}h." if hours > 0 else "Global mute cleared."
    return _redirect("/admin/budget", flash=msg)


@router.post("/budget/digest/save")
def digest_save(
    request: Request,
    csrf_token: str = Form(...),
    name: str = Form(...),
    time_ist: str = Form(...),
    topic_slug: str = Form(""),
    channels: list[str] = Form(["telegram"]),
    enabled: str = Form("1"),
):
    if not _require_admin(request):
        return RedirectResponse(url="/admin/login", status_code=303)
    st = _state(request)
    verify_csrf(request, csrf_token, st.settings.app_secret)
    st.repo.execute(
        "INSERT INTO digest_schedule (user_id, name, time_ist, topic_slug, channels_json, enabled) VALUES (1, ?, ?, ?, ?, ?)",
        (name.strip(), time_ist.strip(), topic_slug.strip() or None, json.dumps(channels), 1 if enabled in ("1", "on", "true") else 0),
    )
    st.repo.save_config_snapshot(f"Added digest {name.strip()}", actor="admin")
    return _redirect("/admin/budget", flash="Scheduled digest added.")


@router.post("/budget/digest/{digest_id}/delete")
def digest_delete(request: Request, digest_id: int, csrf_token: str = Form(...)):
    if not _require_admin(request):
        return RedirectResponse(url="/admin/login", status_code=303)
    st = _state(request)
    verify_csrf(request, csrf_token, st.settings.app_secret)
    st.repo.execute("DELETE FROM digest_schedule WHERE id = ?", (digest_id,))
    st.repo.save_config_snapshot(f"Deleted digest {digest_id}", actor="admin")
    return _redirect("/admin/budget", flash="Digest deleted.")


@router.post("/budget/digest/preview", response_class=HTMLResponse)
def digest_preview(request: Request, csrf_token: str = Form(...)):
    if not _require_admin(request):
        return HTMLResponse("Unauthorized", status_code=401)
    st = _state(request)
    verify_csrf(request, csrf_token, st.settings.app_secret)
    txt = build_digest_text(st.repo)
    return HTMLResponse(f"<pre class='tg-preview-box'>{txt}</pre>")


@router.post("/budget/digest/send-now", response_class=HTMLResponse)
async def digest_send_now(request: Request, csrf_token: str = Form(...)):
    if not _require_admin(request):
        return HTMLResponse("Unauthorized", status_code=401)
    st = _state(request)
    verify_csrf(request, csrf_token, st.settings.app_secret)
    txt = build_digest_text(st.repo)
    res = await st.telegram.send_text(txt)
    if res.ok:
        return HTMLResponse(f"<div class='flash'>Digest sent to Telegram ({res.external_id or 'ok'}).</div>")
    return HTMLResponse(f"<div class='flash flash-err'>Digest send failed: {res.error}</div>")


# ---- Understands Me (Interview, NL Rule Builder, Teach, Feedback Learning, Dry-Run, Why) ----

@router.get("/understands", response_class=HTMLResponse)
def understands_page(request: Request):
    if not _require_admin(request):
        return RedirectResponse(url="/admin/login", status_code=303)
    st = _state(request)
    pending = st.repo.fetch_all("SELECT * FROM pending_confirmations WHERE status='pending' ORDER BY id DESC")
    for p in pending:
        p["payload"] = json.loads(p["payload_json"] or "{}")
    fb_events = st.repo.fetch_all("SELECT * FROM feedback_events ORDER BY id DESC LIMIT 30")
    return templates.TemplateResponse(
        request,
        "admin/understands.html",
        _ctx(
            request,
            "understands",
            rules=st.repo.list_rules(),
            feedback_weights=st.repo.list_feedback_weights(),
            feedback_events=fb_events,
            pending=pending,
            profile=st.repo.fetch_one("SELECT * FROM user_profile WHERE user_id=1"),
            interview_questions=INTERVIEW_QUESTIONS,
            ai_enabled=bool(st.repo.get_setting("ai_enabled", False)),
            backtest=None,
            why_result="",
        ),
    )


@router.post("/understands/nl-build")
async def understands_nl_build(request: Request, csrf_token: str = Form(...), sentence: str = Form(...)):
    if not _require_admin(request):
        return RedirectResponse(url="/admin/login", status_code=303)
    st = _state(request)
    verify_csrf(request, csrf_token, st.settings.app_secret)
    async with httpx.AsyncClient() as client:
        out = await build_nl_proposal(st.repo, sentence.strip(), ai_cfg=st.engine._ai_cfg(), client=client)
    return _redirect("/admin/understands", flash=f"Staged proposal #{out['confirmation_id']}. Review and Confirm below before saving.")


@router.post("/understands/teach")
def understands_teach(
    request: Request,
    csrf_token: str = Form(...),
    example_text: str = Form(...),
    want_more: str = Form("1"),
):
    if not _require_admin(request):
        return RedirectResponse(url="/admin/login", status_code=303)
    st = _state(request)
    verify_csrf(request, csrf_token, st.settings.app_secret)
    out = propose_rule_from_example(st.repo, example_text=example_text, want_more=(want_more == "1"))
    return _redirect("/admin/understands", flash=f"Staged example proposal #{out['confirmation_id']}. Confirm below to apply.")


@router.post("/understands/interview")
def understands_interview_submit(
    request: Request,
    csrf_token: str = Form(...),
    topics: str = Form("gold"),
    urgent: str = Form(""),
    daily_cap: str = Form("25"),
    quiet_hours: str = Form("none"),
    language: str = Form("en"),
    gold_pct: str = Form("1.0"),
    trusted_sources: str = Form("default"),
    ignore: str = Form(""),
    digest_times: str = Form("08:00, 21:00"),
):
    if not _require_admin(request):
        return RedirectResponse(url="/admin/login", status_code=303)
    st = _state(request)
    verify_csrf(request, csrf_token, st.settings.app_secret)
    answers = {
        "topics": topics,
        "urgent": urgent,
        "daily_cap": daily_cap,
        "quiet_hours": quiet_hours,
        "language": language,
        "gold_pct": gold_pct,
        "trusted_sources": trusted_sources,
        "ignore": ignore,
        "digest_times": digest_times,
    }
    out = build_interview_proposal(st.repo, answers)
    return _redirect("/admin/understands", flash=f"Interview summary #{out['confirmation_id']} ready — review and click Confirm below.")


@router.post("/understands/confirm/{conf_id}")
def understands_confirm(request: Request, conf_id: int, csrf_token: str = Form(...), action: str = Form("confirm")):
    if not _require_admin(request):
        return RedirectResponse(url="/admin/login", status_code=303)
    st = _state(request)
    verify_csrf(request, csrf_token, st.settings.app_secret)
    if action == "reject":
        reject_pending_confirmation(st.repo, conf_id)
        return _redirect("/admin/understands", flash=f"Discarded proposal #{conf_id}.")
    msg = apply_pending_confirmation(st.repo, conf_id, actor="admin")
    return _redirect("/admin/understands", flash=msg)


@router.post("/understands/feedback/{event_id}/revert")
def understands_revert_feedback(request: Request, event_id: int, csrf_token: str = Form(...)):
    if not _require_admin(request):
        return RedirectResponse(url="/admin/login", status_code=303)
    st = _state(request)
    verify_csrf(request, csrf_token, st.settings.app_secret)
    ok = revert_feedback_event(st.repo, event_id, actor="admin")
    return _redirect("/admin/understands", flash="Reverted feedback adjustment." if ok else "Already reverted.")


@router.post("/understands/backtest", response_class=HTMLResponse)
def understands_backtest(request: Request, csrf_token: str = Form(...), days: int = Form(7), conf_id: str = Form("")):
    if not _require_admin(request):
        return HTMLResponse("Unauthorized", status_code=401)
    st = _state(request)
    verify_csrf(request, csrf_token, st.settings.app_secret)
    cand_rules = None
    en_topics = None
    if conf_id.strip().isdigit():
        row = st.repo.fetch_one("SELECT payload_json FROM pending_confirmations WHERE id = ?", (int(conf_id),))
        if row:
            pl = json.loads(row["payload_json"])
            cand_rules = st.repo.list_rules() + pl.get("news_rules", [])
            en_topics = pl.get("enable_topics", [])
    bt = run_backtest(st.repo, days=days, candidate_rules=cand_rules, enable_topics=en_topics)
    return templates.TemplateResponse(request, "admin/_backtest_result.html", _ctx(request, "understands", backtest=bt))


@router.post("/understands/why", response_class=HTMLResponse)
def understands_why_htmx(request: Request, csrf_token: str = Form(...), query: str = Form("")):
    if not _require_admin(request):
        return HTMLResponse("Unauthorized", status_code=401)
    st = _state(request)
    verify_csrf(request, csrf_token, st.settings.app_secret)
    ans = st.engine.explain_why(query)
    return HTMLResponse(f"<pre class='card' style='white-space:pre-wrap;'>{ans}</pre>")


# ---- System Settings, Credentials, 2FA ----

@router.get("/settings", response_class=HTMLResponse)
def settings_page(request: Request):
    if not _require_admin(request):
        return RedirectResponse(url="/admin/login", status_code=303)
    st = _state(request)
    user = st.repo.get_user(1)
    totp_pending = st.repo.get_setting("_totp_pending_secret", "")
    totp_uri = totp_provisioning_uri(totp_pending, user["username"]) if totp_pending else ""
    return templates.TemplateResponse(
        request,
        "admin/settings.html",
        _ctx(
            request,
            "settings",
            pub=st.repo.get_all_public_settings(),
            user=user,
            totp_pending=totp_pending,
            totp_uri=totp_uri,
            telegram_enabled=bool(st.repo.get_setting("telegram_enabled", st.settings.telegram_enabled)),
            whatsapp_enabled=bool(st.repo.get_setting("whatsapp_enabled", st.settings.whatsapp_enabled)),
            email_enabled=bool(st.repo.get_setting("email_enabled", st.settings.email_enabled)),
        ),
    )


@router.post("/settings/system/save")
def settings_system_save(
    request: Request,
    csrf_token: str = Form(...),
    timezone: str = Form("Asia/Kolkata"),
    language: str = Form("en"),
    dedupe_window_hours: int = Form(24),
    tier2_confirmations_required: int = Form(2),
    price_tolerance_pct: float = Form(0.3),
    retention_days: int = Form(30),
    backup_schedule_ist: str = Form("02:30"),
    public_dashboard_mode: str = Form("public"),
    theme: str = Form("dark"),
    ai_enabled: str = Form(""),
    ai_provider: str = Form("gemini"),
    gemini_model: str = Form("gemini-2.5-flash"),
    gemini_api_key: str = Form(""),
    ollama_base_url: str = Form("http://localhost:11434"),
    ollama_model: str = Form("llama3.2:3b"),
    scoring_weights_json: str = Form("{}"),
    alert_thresholds_json: str = Form("{}"),
):
    if not _require_admin(request):
        return RedirectResponse(url="/admin/login", status_code=303)
    st = _state(request)
    verify_csrf(request, csrf_token, st.settings.app_secret)
    try:
        sw = json.loads(scoring_weights_json)
        at = json.loads(alert_thresholds_json)
    except json.JSONDecodeError as exc:
        return _redirect("/admin/settings", error=f"Invalid JSON: {exc}")

    for k, v in {
        "timezone": timezone.strip(),
        "language": language,
        "dedupe_window_hours": dedupe_window_hours,
        "tier2_confirmations_required": tier2_confirmations_required,
        "price_tolerance_pct": price_tolerance_pct,
        "retention_days": retention_days,
        "backup_schedule_ist": backup_schedule_ist.strip(),
        "public_dashboard_mode": public_dashboard_mode,
        "theme": theme,
        "ai_enabled": ai_enabled in ("1", "on", "true"),
        "ai_provider": ai_provider,
        "gemini_model": gemini_model.strip(),
        "ollama_base_url": ollama_base_url.strip(),
        "ollama_model": ollama_model.strip(),
        "scoring_weights": sw,
        "alert_thresholds": at,
    }.items():
        st.repo.set_setting(k, v, actor="admin")

    if gemini_api_key.strip():
        st.repo.set_setting("gemini_api_key", gemini_api_key.strip(), is_secret=True, actor="admin")
    st.repo.save_config_snapshot("Updated system settings", actor="admin")
    return _redirect("/admin/settings", flash="System settings saved live.")


@router.post("/settings/channels/save")
def settings_channels_save(
    request: Request,
    csrf_token: str = Form(...),
    telegram_enabled: str = Form(""),
    telegram_bot_token: str = Form(""),
    telegram_chat_id: str = Form(""),
    whatsapp_enabled: str | None = Form(None),
    whatsapp_api_version: str | None = Form(None),
    whatsapp_access_token: str = Form(""),
    whatsapp_phone_number_id: str | None = Form(None),
    whatsapp_business_account_id: str | None = Form(None),
    whatsapp_app_secret: str = Form(""),
    whatsapp_verify_token: str = Form(""),
    whatsapp_recipient_phone: str | None = Form(None),
    email_enabled: str | None = Form(None),
    smtp_host: str | None = Form(None),
    smtp_port: int | None = Form(None),
    smtp_username: str | None = Form(None),
    smtp_password: str = Form(""),
    smtp_from: str | None = Form(None),
    smtp_to: str | None = Form(None),
):
    if not _require_admin(request):
        return RedirectResponse(url="/admin/login", status_code=303)
    st = _state(request)
    verify_csrf(request, csrf_token, st.settings.app_secret)

    st.repo.set_setting("telegram_enabled", telegram_enabled in ("1", "on", "true"), actor="admin")
    # Only update WhatsApp / Email settings if those sections were submitted (preserves credentials on partial posts)
    if whatsapp_api_version is not None or whatsapp_phone_number_id is not None or whatsapp_enabled is not None:
        st.repo.set_setting("whatsapp_enabled", (whatsapp_enabled or "") in ("1", "on", "true"), actor="admin")
        if whatsapp_api_version is not None:
            st.repo.set_setting("whatsapp_api_version", whatsapp_api_version.strip(), actor="admin")
        if whatsapp_phone_number_id is not None:
            st.repo.set_setting("whatsapp_phone_number_id", whatsapp_phone_number_id.strip(), actor="admin")
        if whatsapp_business_account_id is not None:
            st.repo.set_setting("whatsapp_business_account_id", whatsapp_business_account_id.strip(), actor="admin")
        if whatsapp_recipient_phone is not None:
            st.repo.set_setting("whatsapp_recipient_phone", whatsapp_recipient_phone.strip(), actor="admin")

    if smtp_host is not None or smtp_port is not None or email_enabled is not None:
        st.repo.set_setting("email_enabled", (email_enabled or "") in ("1", "on", "true"), actor="admin")
        if smtp_host is not None:
            st.repo.set_setting("smtp_host", smtp_host.strip(), actor="admin")
        if smtp_port is not None:
            st.repo.set_setting("smtp_port", smtp_port, actor="admin")
        if smtp_username is not None:
            st.repo.set_setting("smtp_username", smtp_username.strip(), actor="admin")
        if smtp_from is not None:
            st.repo.set_setting("smtp_from", smtp_from.strip(), actor="admin")
        if smtp_to is not None:
            st.repo.set_setting("smtp_to", smtp_to.strip(), actor="admin")

    for skey, sval in [
        ("telegram_bot_token", telegram_bot_token),
        ("telegram_chat_id", telegram_chat_id),
        ("whatsapp_access_token", whatsapp_access_token),
        ("whatsapp_app_secret", whatsapp_app_secret),
        ("whatsapp_verify_token", whatsapp_verify_token),
        ("smtp_password", smtp_password),
    ]:
        if sval.strip():
            st.repo.set_setting(skey, sval.strip(), is_secret=True, actor="admin")

    return _redirect("/admin/settings", flash="Channel settings encrypted & saved.")


@router.post("/settings/channels/{channel}/test", response_class=HTMLResponse)
async def channel_send_test(request: Request, channel: str, csrf_token: str = Form(...)):
    if not _require_admin(request):
        return HTMLResponse("Unauthorized", status_code=401)
    st = _state(request)
    verify_csrf(request, csrf_token, st.settings.app_secret)
    adapter = st.adapters.get(channel)
    if not adapter:
        return HTMLResponse(f"<div class='flash flash-err'>Channel '{channel}' is not active yet.</div>")
    res = await adapter.send_test()
    cls = "flash" if res.ok else "flash flash-err"
    msg = f"✅ {channel} test succeeded ({res.external_id or res.status})" if res.ok else f"❌ {channel} test failed: {res.error}"
    return HTMLResponse(f"<div class='{cls}'>{msg}</div>")


@router.post("/settings/security/password")
def security_password_change(
    request: Request,
    csrf_token: str = Form(...),
    new_password: str = Form(...),
):
    if not _require_admin(request):
        return RedirectResponse(url="/admin/login", status_code=303)
    st = _state(request)
    verify_csrf(request, csrf_token, st.settings.app_secret)
    if len(new_password.strip()) < 8:
        return _redirect("/admin/settings", error="Password must be at least 8 characters.")
    st.repo.set_user_password(1, new_password.strip(), actor="admin")
    return _redirect("/admin/settings", flash="Admin password updated.")


@router.post("/settings/security/totp/start")
def security_totp_start(request: Request, csrf_token: str = Form(...)):
    if not _require_admin(request):
        return RedirectResponse(url="/admin/login", status_code=303)
    st = _state(request)
    verify_csrf(request, csrf_token, st.settings.app_secret)
    st.repo.set_setting("_totp_pending_secret", generate_totp_secret(), actor="admin")
    return _redirect("/admin/settings", flash="Scan the TOTP secret below in your authenticator app and enter a 6-digit code.")


@router.post("/settings/security/totp/confirm")
def security_totp_confirm(request: Request, csrf_token: str = Form(...), code: str = Form(...)):
    if not _require_admin(request):
        return RedirectResponse(url="/admin/login", status_code=303)
    st = _state(request)
    verify_csrf(request, csrf_token, st.settings.app_secret)
    pending = st.repo.get_setting("_totp_pending_secret", "")
    if not pending or not verify_totp(pending, code):
        return _redirect("/admin/settings", error="Invalid 6-digit authenticator code.")
    st.repo.set_user_totp(1, pending, True)
    st.repo.set_setting("_totp_pending_secret", "", actor="admin")
    return _redirect("/admin/settings", flash="TOTP 2FA enabled!")


@router.post("/settings/security/totp/disable")
def security_totp_disable(request: Request, csrf_token: str = Form(...)):
    if not _require_admin(request):
        return RedirectResponse(url="/admin/login", status_code=303)
    st = _state(request)
    verify_csrf(request, csrf_token, st.settings.app_secret)
    st.repo.set_user_totp(1, "", False)
    return _redirect("/admin/settings", flash="TOTP 2FA disabled.")


# ---- Config History, Undo, Export/Import, Audit Log ----

@router.get("/history", response_class=HTMLResponse)
def history_page(request: Request):
    if not _require_admin(request):
        return RedirectResponse(url="/admin/login", status_code=303)
    st = _state(request)
    return templates.TemplateResponse(
        request,
        "admin/history.html",
        _ctx(
            request,
            "history",
            versions=st.repo.list_config_versions(limit=30),
            audit_rows=st.repo.list_audit_log(limit=60),
        ),
    )


@router.get("/export/{fmt}")
def export_download(request: Request, fmt: str):
    if not _require_admin(request):
        return RedirectResponse(url="/admin/login", status_code=303)
    st = _state(request)
    if fmt == "yaml":
        return PlainTextResponse(
            export_config_yaml(st.repo),
            media_type="application/x-yaml",
            headers={"Content-Disposition": 'attachment; filename="taza-khabari-config.yaml"'},
        )
    return PlainTextResponse(
        export_config_json(st.repo),
        media_type="application/json",
        headers={"Content-Disposition": 'attachment; filename="taza-khabari-config.json"'},
    )


@router.post("/import")
def import_submit(request: Request, csrf_token: str = Form(...), config_text: str = Form(...)):
    if not _require_admin(request):
        return RedirectResponse(url="/admin/login", status_code=303)
    st = _state(request)
    verify_csrf(request, csrf_token, st.settings.app_secret)
    try:
        ver = import_config_text(st.repo, config_text, actor="admin")
        return _redirect("/admin/history", flash=f"Imported configuration cleanly (now v{ver}).")
    except ValueError as exc:
        return _redirect("/admin/history", error=str(exc))


@router.post("/undo")
def undo_submit(request: Request, csrf_token: str = Form(...), target_version: int | None = Form(None)):
    if not _require_admin(request):
        return RedirectResponse(url="/admin/login", status_code=303)
    st = _state(request)
    verify_csrf(request, csrf_token, st.settings.app_secret)
    try:
        ver = undo_last_change(st.repo, target_version=target_version, actor="admin")
        return _redirect("/admin/history", flash=f"Rolled back configuration (saved as v{ver}).")
    except ValueError as exc:
        return _redirect("/admin/history", error=str(exc))
