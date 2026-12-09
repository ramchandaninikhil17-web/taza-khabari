"""Public read-only dashboard, PWA endpoints, SSE live stream, JSON API, and WhatsApp webhook."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

from fastapi import APIRouter, HTTPException, Query, Request, Response
from fastapi.responses import FileResponse, HTMLResponse, PlainTextResponse, RedirectResponse, StreamingResponse
from fastapi.templating import Jinja2Templates
from pydantic import BaseModel

from taza_khabari.admin.auth import get_current_admin, make_csrf_token
from taza_khabari.config import IST, now_utc, to_tz_str

TEMPLATES_DIR = Path(__file__).resolve().parent / "templates"
STATIC_DIR = Path(__file__).resolve().parent / "static"
templates = Jinja2Templates(directory=str(TEMPLATES_DIR))
templates.env.filters["to_ist"] = lambda v: to_tz_str(v, "Asia/Kolkata", "%d %b %H:%M IST")

router = APIRouter()


class PushSubscribeIn(BaseModel):
    endpoint: str
    p256dh: str
    auth: str


def _state(request: Request):
    return request.app.state.tk


def _check_public_access(request: Request) -> Response | None:
    st = _state(request)
    mode = st.repo.get_setting("public_dashboard_mode", "public")
    if mode == "off":
        return templates.TemplateResponse(
            request,
            "public/off.html",
            {"theme": st.repo.get_setting("theme", "dark")},
            status_code=503,
        )
    if mode == "password" and not get_current_admin(request, st.settings.app_secret):
        return RedirectResponse(url="/admin/login", status_code=303)
    return None


def _build_sparkline_points(values: list[float], width: int = 160, height: int = 38) -> str:
    if len(values) < 2:
        y = height // 2
        return f"0,{y} {width},{y}"
    lo, hi = min(values), max(values)
    span = (hi - lo) or 1.0
    pts = []
    n = len(values)
    for i, val in enumerate(values):
        x = round((i / (n - 1)) * width, 1)
        y = round(height - 4 - ((val - lo) / span) * (height - 8), 1)
        pts.append(f"{x},{y}")
    return " ".join(pts)


def _get_price_cards(repo) -> list[dict[str, Any]]:
    series_list = repo.list_numeric_series(enabled_only=True)
    cards: list[dict[str, Any]] = []
    for s in series_list:
        ticks = repo.list_price_ticks(s["id"], limit=24)
        latest = ticks[0] if ticks else None
        hist = [float(t["value"]) for t in reversed(ticks)]
        pct_change = 0.0
        if len(hist) >= 2 and hist[0] > 0:
            pct_change = ((hist[-1] - hist[0]) / hist[0]) * 100.0
        cards.append(
            {
                "slug": s["slug"],
                "name": s["name"],
                "unit": s["unit"],
                "label": s["label"],
                "latest": latest,
                "pct_change": round(pct_change, 2),
                "sparkline": _build_sparkline_points(hist),
            }
        )
    return cards


def _pub_ctx(request: Request, active_tab: str, **extra: Any) -> dict[str, Any]:
    st = _state(request)
    sess = get_current_admin(request, st.settings.app_secret)
    csrf = make_csrf_token(sess, st.settings.app_secret) if sess else ""
    return {
        "request": request,
        "active_tab": active_tab,
        "theme": "light",
        "is_admin": bool(sess),
        "csrf_token": csrf,
        **extra,
    }


# ---- PWA files at root ----

@router.get("/manifest.webmanifest", include_in_schema=False)
def pwa_manifest():
    return FileResponse(STATIC_DIR / "manifest.webmanifest", media_type="application/manifest+json")


@router.get("/customize", include_in_schema=False)
def customize_shortcut():
    return RedirectResponse(url="/admin/customize", status_code=302)


@router.get("/sw.js", include_in_schema=False)
def service_worker():
    return FileResponse(STATIC_DIR / "sw.js", media_type="application/javascript")


# ---- Public Dashboard Pages ----

@router.get("/", response_class=HTMLResponse)
def public_home(request: Request):
    gate = _check_public_access(request)
    if gate:
        return gate
    st = _state(request)
    cards = _get_price_cards(st.repo)
    clusters = [
        c for c in st.repo.list_recent_clusters(hours=72, limit=30)
        if c["verification_status"] in ("confirmed", "developing")
    ][:12]
    all_cats = st.repo.list_categories()
    cats = {c["slug"]: c for c in all_cats}
    active_cats = [c for c in all_cats if c["enabled"]]
    sources = st.repo.list_sources()
    healthy_sources = sum(1 for s in sources if s["enabled"] and not s["last_error"])
    recent_alerts = st.repo.list_alerts(limit=5)
    lead_cluster = sorted(clusters, key=lambda x: (x.get("importance_score", 0), x.get("updated_at", "")), reverse=True)[0] if clusters else None
    today_ist = now_utc().astimezone(IST).strftime("%d %b %Y").upper()
    tg_cfg = st.repo.get_setting("telegram_config", {}) or {}
    return templates.TemplateResponse(
        request,
        "public/home.html",
        _pub_ctx(
            request,
            "home",
            price_cards=cards,
            clusters=clusters,
            lead_cluster=lead_cluster,
            categories=cats,
            active_categories=active_cats,
            total_categories=len(all_cats),
            healthy_sources=healthy_sources,
            total_sources=len(sources),
            recent_alerts=recent_alerts,
            alerts_24h=st.repo.count_sent_alerts(hours=24),
            today_ist=today_ist,
            tg_enabled=st.telegram.is_enabled(),
            tg_cfg=tg_cfg,
        ),
    )


@router.get("/feed", response_class=HTMLResponse)
def public_feed(
    request: Request,
    topic: str = Query(""),
    tier: str = Query(""),
    verification: str = Query(""),
    hours: int = Query(48),
    q: str = Query(""),
):
    gate = _check_public_access(request)
    if gate:
        return gate
    st = _state(request)
    tier_int = int(tier) if tier.isdigit() else None
    if q.strip():
        articles = st.repo.search_articles_fts(q.strip(), limit=60, verified_only=False)
        if topic:
            articles = [a for a in articles if f'"{topic}"' in a["matched_topics_json"]]
        if tier_int is not None:
            articles = [a for a in articles if int(a["source_tier"]) == tier_int]
        if verification:
            articles = [a for a in articles if a["verification_status"] == verification]
    else:
        articles = st.repo.list_recent_articles(
            hours=hours,
            topic=topic or None,
            tier=tier_int,
            verification=verification or None,
            limit=80,
        )
    return templates.TemplateResponse(
        request,
        "public/feed.html",
        _pub_ctx(
            request,
            "feed",
            articles=articles,
            categories=st.repo.list_categories(),
            f_topic=topic,
            f_tier=tier,
            f_ver=verification,
            f_hours=hours,
            f_q=q,
        ),
    )


@router.get("/alerts", response_class=HTMLResponse)
def public_alerts(request: Request):
    gate = _check_public_access(request)
    if gate:
        return gate
    st = _state(request)
    return templates.TemplateResponse(
        request,
        "public/alerts.html",
        _pub_ctx(request, "alerts", alerts=st.repo.list_alerts(limit=50)),
    )


@router.get("/sources", response_class=HTMLResponse)
def public_sources(request: Request):
    gate = _check_public_access(request)
    if gate:
        return gate
    st = _state(request)
    return templates.TemplateResponse(
        request,
        "public/sources.html",
        _pub_ctx(request, "sources", sources=st.repo.list_sources()),
    )


@router.get("/methodology", response_class=HTMLResponse)
def public_methodology(request: Request):
    gate = _check_public_access(request)
    if gate:
        return gate
    st = _state(request)
    return templates.TemplateResponse(
        request,
        "public/methodology.html",
        _pub_ctx(
            request,
            "methodology",
            tier2_req=st.repo.get_setting("tier2_confirmations_required", 2),
            tolerance_pct=st.repo.get_setting("price_tolerance_pct", 0.3),
        ),
    )


# ---- SSE Live Stream ----

@router.get("/events")
async def sse_events(request: Request):
    gate = _check_public_access(request)
    if gate:
        raise HTTPException(status_code=403, detail="Dashboard restricted")
    st = _state(request)
    q: asyncio.Queue[dict[str, Any]] = asyncio.Queue(maxsize=32)
    st.sse_queues.append(q)

    async def gen():
        try:
            yield "event: ping\ndata: {\"ok\": true}\n\n"
            while True:
                if await request.is_disconnected():
                    break
                try:
                    ev = await asyncio.wait_for(q.get(), timeout=25.0)
                    yield f"event: {ev['event']}\ndata: {json.dumps(ev['data'])}\n\n"
                except TimeoutError:
                    yield ": keepalive\n\n"
        finally:
            if q in st.sse_queues:
                st.sse_queues.remove(q)

    return StreamingResponse(gen(), media_type="text/event-stream")


# ---- Public JSON API (/api/v1/...) ----

@router.get("/api/v1/prices")
def api_prices(request: Request):
    gate = _check_public_access(request)
    if gate:
        raise HTTPException(status_code=403, detail="Dashboard restricted")
    cards = _get_price_cards(_state(request).repo)
    return {"prices": cards}


@router.get("/api/v1/feed")
def api_feed(request: Request, topic: str = "", q: str = "", limit: int = 40):
    gate = _check_public_access(request)
    if gate:
        raise HTTPException(status_code=403, detail="Dashboard restricted")
    repo = _state(request).repo
    if q.strip():
        items = repo.search_articles_fts(q.strip(), limit=min(100, limit), verified_only=False)
    else:
        items = repo.list_recent_articles(hours=72, topic=topic or None, limit=min(100, limit))
    return {"items": items}


@router.get("/api/v1/alerts")
def api_alerts(request: Request, limit: int = 30):
    gate = _check_public_access(request)
    if gate:
        raise HTTPException(status_code=403, detail="Dashboard restricted")
    return {"alerts": _state(request).repo.list_alerts(limit=min(100, limit))}


@router.get("/api/v1/sources")
def api_sources(request: Request):
    gate = _check_public_access(request)
    if gate:
        raise HTTPException(status_code=403, detail="Dashboard restricted")
    return {"sources": _state(request).repo.list_sources()}


@router.get("/api/v1/push/vapid-public-key")
def api_vapid_public_key(request: Request):
    st = _state(request)
    return {"publicKey": st.webpush.public_key()}


@router.post("/api/v1/push/subscribe")
def api_push_subscribe(request: Request, body: PushSubscribeIn):
    st = _state(request)
    st.webpush.save_subscription(
        body.endpoint,
        body.p256dh,
        body.auth,
        user_agent=request.headers.get("User-Agent", ""),
    )
    return {"ok": True}


# ---- Official Meta WhatsApp Cloud API Webhooks ----

@router.get("/webhooks/whatsapp")
def whatsapp_webhook_verify(
    request: Request,
    hub_mode: str = Query("", alias="hub.mode"),
    hub_verify_token: str = Query("", alias="hub.verify_token"),
    hub_challenge: str = Query("", alias="hub.challenge"),
):
    st = _state(request)
    ch = st.whatsapp.verify_webhook_challenge(hub_mode, hub_verify_token, hub_challenge)
    if ch is None:
        raise HTTPException(status_code=403, detail="Webhook verification failed")
    return PlainTextResponse(ch)


@router.post("/webhooks/whatsapp")
async def whatsapp_webhook_receive(request: Request):
    st = _state(request)
    raw_body = await request.body()
    sig = request.headers.get("X-Hub-Signature-256", "")
    if not st.whatsapp.verify_signature(raw_body, sig):
        raise HTTPException(status_code=401, detail="Invalid X-Hub-Signature-256")
    res = await st.whatsapp.handle_webhook_payload(raw_body)
    return {"ok": True, **res}
