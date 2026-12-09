"""Multi-provider numeric price fetcher, cross-verification engine, and trigger evaluator."""

from __future__ import annotations

import asyncio
import statistics
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import timedelta
from typing import Any

import httpx

from taza_khabari.config import IST, now_utc, now_utc_iso, parse_iso
from taza_khabari.db.repository import Repository
from taza_khabari.sources.parsers import parse_ibja_html

TROY_OUNCE_GRAMS = 31.1034768


@dataclass
class ProviderQuote:
    """Single provider numeric observation."""

    provider: str
    value: float
    attribution: str = ""
    note: str = ""


@dataclass
class VerifiedTick:
    """Cross-checked numeric series observation."""

    series_slug: str
    value: float
    unit: str
    verified: bool
    discrepancy_pct: float
    provider_values: dict[str, float]
    note: str
    recorded_at: str


async def _get_json(client: httpx.AsyncClient, url: str, user_agent: str) -> Any:
    resp = await client.get(url, headers={"User-Agent": user_agent}, timeout=10.0, follow_redirects=True)
    resp.raise_for_status()
    return resp.json()


async def _fetch_gold_api(client: httpx.AsyncClient, symbol: str, ua: str) -> ProviderQuote:
    data = await _get_json(client, f"https://api.gold-api.com/price/{symbol}", ua)
    return ProviderQuote(provider=f"gold_api_{symbol.lower()}", value=float(data["price"]), attribution="Gold-API")


async def _fetch_swissquote(client: httpx.AsyncClient, pair: str, ua: str) -> ProviderQuote:
    data = await _get_json(
        client,
        f"https://forex-data-feed.swissquote.com/public-quotes/bboquotes/instrument/{pair}",
        ua,
    )
    prices = data[0]["spreadProfilePrices"]
    best = next((p for p in prices if p.get("spreadProfile") == "elite"), prices[0])
    mid = (float(best["bid"]) + float(best["ask"])) / 2.0
    return ProviderQuote(
        provider=f"swissquote_{pair.lower().replace('/', '')}",
        value=round(mid, 4),
        attribution="Swissquote",
    )


async def _fetch_yahoo_chart(client: httpx.AsyncClient, symbol: str, key: str, ua: str) -> ProviderQuote:
    enc = symbol.replace("^", "%5E")
    data = await _get_json(
        client,
        f"https://query1.finance.yahoo.com/v8/finance/chart/{enc}?range=1d&interval=5m",
        ua,
    )
    meta = data["chart"]["result"][0]["meta"]
    price = float(meta["regularMarketPrice"])
    return ProviderQuote(provider=key, value=price, attribution="Yahoo Finance")


async def _fetch_frankfurter_usdinr(client: httpx.AsyncClient, ua: str) -> ProviderQuote:
    data = await _get_json(client, "https://api.frankfurter.dev/v1/latest?base=USD&symbols=INR", ua)
    return ProviderQuote(provider="frankfurter_usdinr", value=float(data["rates"]["INR"]), attribution="Frankfurter (ECB)")


async def _fetch_erapi_usdinr(client: httpx.AsyncClient, ua: str) -> ProviderQuote:
    data = await _get_json(client, "https://open.er-api.com/v6/latest/USD", ua)
    return ProviderQuote(
        provider="erapi_usdinr",
        value=float(data["conversion_rates"]["INR"]),
        attribution="Rates By Exchange Rate API",
    )


async def _fetch_ibja(client: httpx.AsyncClient, metal: str, ua: str) -> ProviderQuote:
    resp = await client.get("https://ibjarates.com/", headers={"User-Agent": ua}, timeout=12.0, follow_redirects=True)
    resp.raise_for_status()
    rates = parse_ibja_html(resp.content)
    if metal == "gold_999":
        val = rates.get("gold_999_pm") or rates.get("gold_999_am")
        session = "PM" if rates.get("gold_999_pm") else "AM"
    else:
        val = rates.get("silver_999_pm") or rates.get("silver_999_am")
        session = "PM" if rates.get("silver_999_pm") else "AM"
    if not val:
        raise ValueError(f"IBJA {metal} rate not found on page")
    return ProviderQuote(provider=f"ibja_{metal}", value=float(val), attribution="IBJA", note=f"{session} session")


async def _fetch_coingecko_btc(client: httpx.AsyncClient, ua: str) -> ProviderQuote:
    data = await _get_json(client, "https://api.coingecko.com/api/v3/simple/price?ids=bitcoin&vs_currencies=usd", ua)
    return ProviderQuote(provider="coingecko_btcusd", value=float(data["bitcoin"]["usd"]), attribution="CoinGecko")


async def _fetch_coinbase_btc(client: httpx.AsyncClient, ua: str) -> ProviderQuote:
    data = await _get_json(client, "https://api.coinbase.com/v2/prices/BTC-USD/spot", ua)
    return ProviderQuote(provider="coinbase_btcusd", value=float(data["data"]["amount"]), attribution="Coinbase")


async def _fetch_binance_btc(client: httpx.AsyncClient, ua: str) -> ProviderQuote:
    data = await _get_json(client, "https://api.binance.com/api/v3/ticker/price?symbol=BTCUSDT", ua)
    return ProviderQuote(provider="binance_btcusd", value=float(data["price"]), attribution="Binance")


ProviderFn = Callable[[httpx.AsyncClient, str], Awaitable[ProviderQuote]]

PROVIDER_REGISTRY: dict[str, ProviderFn] = {
    "gold_api_xau": lambda c, ua: _fetch_gold_api(c, "XAU", ua),
    "swissquote_xau": lambda c, ua: _fetch_swissquote(c, "XAU/USD", ua),
    "yahoo_gc": lambda c, ua: _fetch_yahoo_chart(c, "GC=F", "yahoo_gc", ua),
    "gold_api_xag": lambda c, ua: _fetch_gold_api(c, "XAG", ua),
    "swissquote_xag": lambda c, ua: _fetch_swissquote(c, "XAG/USD", ua),
    "yahoo_si": lambda c, ua: _fetch_yahoo_chart(c, "SI=F", "yahoo_si", ua),
    "frankfurter_usdinr": _fetch_frankfurter_usdinr,
    "erapi_usdinr": _fetch_erapi_usdinr,
    "yahoo_usdinr": lambda c, ua: _fetch_yahoo_chart(c, "USDINR=X", "yahoo_usdinr", ua),
    "ibja_gold_999": lambda c, ua: _fetch_ibja(c, "gold_999", ua),
    "ibja_silver_999": lambda c, ua: _fetch_ibja(c, "silver_999", ua),
    "coingecko_btcusd": _fetch_coingecko_btc,
    "coinbase_btcusd": _fetch_coinbase_btc,
    "binance_btcusd": _fetch_binance_btc,
    "yahoo_nifty": lambda c, ua: _fetch_yahoo_chart(c, "^NSEI", "yahoo_nifty", ua),
    "yahoo_sensex": lambda c, ua: _fetch_yahoo_chart(c, "^BSESN", "yahoo_sensex", ua),
    "yahoo_brent": lambda c, ua: _fetch_yahoo_chart(c, "BZ=F", "yahoo_brent", ua),
}


def verify_provider_quotes(
    quotes: list[ProviderQuote],
    *,
    min_providers: int,
    tolerance_pct: float,
) -> tuple[float | None, bool, float, dict[str, float], str]:
    """Cross-verify provider quotes against min_providers and tolerance_pct."""
    if not quotes:
        return None, False, 100.0, {}, "No provider responded"
    vals = [q.value for q in quotes if q.value > 0]
    pv_map = {q.provider: round(q.value, 4) for q in quotes if q.value > 0}
    if not vals:
        return None, False, 100.0, pv_map, "Zero/invalid quotes"

    median_val = float(statistics.median(vals))
    if len(vals) == 1:
        verified = min_providers <= 1
        note = "Single authoritative benchmark" if verified else f"Single provider only (needs {min_providers})"
        return round(median_val, 4), verified, 0.0, pv_map, note

    spread_pct = ((max(vals) - min(vals)) / median_val) * 100.0 if median_val else 100.0
    if len(vals) < min_providers:
        return round(median_val, 4), False, round(spread_pct, 4), pv_map, f"Only {len(vals)}/{min_providers} providers"
    if spread_pct > tolerance_pct:
        return (
            round(median_val, 4),
            False,
            round(spread_pct, 4),
            pv_map,
            f"Discrepancy {spread_pct:.2f}% exceeds {tolerance_pct:.2f}% tolerance",
        )
    attrs = ", ".join(q.attribution or q.provider for q in quotes if q.value > 0)
    return round(median_val, 4), True, round(spread_pct, 4), pv_map, f"Cross-checked ({attrs})"


async def poll_series_once(
    repo: Repository,
    client: httpx.AsyncClient,
    series: dict[str, Any],
    user_agent: str,
) -> VerifiedTick | None:
    """Fetch providers for one numeric_series row, verify tolerance, and persist price tick."""
    providers: list[str] = series.get("providers", [])
    now_iso = now_utc_iso()

    if providers == ["derived_gold_inr_10g"]:
        xau_s = repo.get_numeric_series(slug="gold-xau-usd")
        fx_s = repo.get_numeric_series(slug="usd-inr")
        if not xau_s or not fx_s:
            return None
        xau_ticks = repo.list_price_ticks(xau_s["id"], limit=1)
        fx_ticks = repo.list_price_ticks(fx_s["id"], limit=1)
        if not xau_ticks or not fx_ticks:
            return None
        xt, ft = xau_ticks[0], fx_ticks[0]
        inr_10g = round((float(xt["value"]) * float(ft["value"]) / TROY_OUNCE_GRAMS) * 10.0, 2)
        verified = bool(xt["verified"] and ft["verified"])
        disc = round(max(float(xt["discrepancy_pct"]), float(ft["discrepancy_pct"])), 4)
        note = (
            "International-spot-based estimate (XAU/USD x USD/INR)"
            if verified
            else "Unverified underlying spot/FX quote"
        )
        pv = {"xau_usd": float(xt["value"]), "usd_inr": float(ft["value"])}
        repo.record_price_tick(
            series["id"],
            value=inr_10g,
            unit=series["unit"],
            verified=verified,
            discrepancy_pct=disc,
            provider_values=pv,
            note=note,
            recorded_at=now_iso,
        )
        return VerifiedTick(
            series_slug=series["slug"],
            value=inr_10g,
            unit=series["unit"],
            verified=verified,
            discrepancy_pct=disc,
            provider_values=pv,
            note=note,
            recorded_at=now_iso,
        )

    tasks = []
    for pkey in providers:
        fn = PROVIDER_REGISTRY.get(pkey)
        if fn:
            tasks.append(fn(client, user_agent))
    if not tasks:
        return None

    results = await asyncio.gather(*tasks, return_exceptions=True)
    quotes = [r for r in results if isinstance(r, ProviderQuote)]
    errs = [f"{type(r).__name__}: {r}" for r in results if isinstance(r, Exception)]

    val, verified, disc, pv, note = verify_provider_quotes(
        quotes,
        min_providers=int(series.get("min_providers", 2)),
        tolerance_pct=float(series.get("tolerance_pct", 0.3)),
    )
    if val is None:
        return None
    if errs and not verified:
        note = f"{note}; errors: {'; '.join(errs[:2])}"

    repo.record_price_tick(
        series["id"],
        value=val,
        unit=series["unit"],
        verified=verified,
        discrepancy_pct=disc,
        provider_values=pv,
        note=note,
        recorded_at=now_iso,
    )
    return VerifiedTick(
        series_slug=series["slug"],
        value=val,
        unit=series["unit"],
        verified=verified,
        discrepancy_pct=disc,
        provider_values=pv,
        note=note,
        recorded_at=now_iso,
    )


def evaluate_numeric_triggers(
    repo: Repository,
    series: dict[str, Any],
    tick: VerifiedTick,
) -> list[dict[str, Any]]:
    """Evaluate enabled numeric triggers for a verified tick; never fires on unverified ticks."""
    if not tick.verified:
        return []

    triggers = repo.list_numeric_triggers(series_id=series["id"], enabled_only=True)
    if not triggers:
        return []

    now = now_utc()
    fired_alerts: list[dict[str, Any]] = []
    recent_ticks = repo.list_price_ticks(series["id"], minutes=1440, limit=500)
    verified_history = [t for t in recent_ticks if t["verified"]]

    for trig in triggers:
        last_at = parse_iso(trig.get("last_triggered_at"))
        cooldown = int(trig.get("cooldown_sec", 900))
        if last_at and (now - last_at).total_seconds() < cooldown:
            continue

        ttype = trig["trigger_type"]
        threshold = float(trig["threshold_value"])
        window_min = int(trig.get("window_minutes", 60))
        triggered_reason = ""
        change_pct = 0.0

        if ttype == "pct_move_window":
            cutoff = now - timedelta(minutes=window_min)
            window_ticks = [
                t for t in verified_history
                if (dt := parse_iso(t["recorded_at"])) is not None and dt >= cutoff
            ]
            if len(window_ticks) >= 2:
                oldest = float(window_ticks[-1]["value"])
                if oldest > 0:
                    change_pct = ((tick.value - oldest) / oldest) * 100.0
                    if abs(change_pct) >= threshold:
                        direction = "up" if change_pct > 0 else "down"
                        triggered_reason = f"Moved {change_pct:+.2f}% ({direction}) in {window_min}m (threshold {threshold:.2f}%)"

        elif ttype == "level_cross_above":
            prev_vals = [float(t["value"]) for t in verified_history[1:5]]
            if prev_vals and max(prev_vals) < threshold <= tick.value:
                triggered_reason = f"Crossed above {threshold:g} {tick.unit} (now {tick.value:,.2f})"

        elif ttype == "level_cross_below":
            prev_vals = [float(t["value"]) for t in verified_history[1:5]]
            if prev_vals and min(prev_vals) > threshold >= tick.value:
                triggered_reason = f"Crossed below {threshold:g} {tick.unit} (now {tick.value:,.2f})"

        elif ttype == "new_high":
            hist_vals = [float(t["value"]) for t in verified_history[1:]]
            if hist_vals and tick.value > max(hist_vals):
                triggered_reason = f"New {window_min}m/24h high: {tick.value:,.2f} {tick.unit}"

        elif ttype == "new_low":
            hist_vals = [float(t["value"]) for t in verified_history[1:]]
            if hist_vals and tick.value < min(hist_vals):
                triggered_reason = f"New {window_min}m/24h low: {tick.value:,.2f} {tick.unit}"

        elif ttype == "open_change_pct":
            ist_today = now.astimezone(IST).date()
            today_ticks = [
                t for t in verified_history
                if (dt := parse_iso(t["recorded_at"])) is not None and dt.astimezone(IST).date() == ist_today
            ]
            if len(today_ticks) >= 2:
                day_open = float(today_ticks[-1]["value"])
                if day_open > 0:
                    change_pct = ((tick.value - day_open) / day_open) * 100.0
                    if abs(change_pct) >= threshold:
                        triggered_reason = f"Daily open-to-now change {change_pct:+.2f}% (threshold {threshold:.2f}%)"

        if not triggered_reason:
            continue

        ist_str = now.astimezone(IST).strftime("%H:%M IST")
        label = series.get("label") or "Verified multi-provider price"
        providers_str = ", ".join(f"{k}: {v:,.2f}" for k, v in tick.provider_values.items())
        headline = f"{series['name']}: {tick.value:,.2f} {tick.unit} ({triggered_reason})"
        tg_cfg = repo.get_setting("telegram_config", {}) or {}
        channels = list(trig.get("channels", ["telegram"]))
        if tg_cfg.get("allow_price_alerts") is False and "telegram" in channels:
            channels = [c for c in channels if c != "telegram"]
        if not channels:
            continue

        brand = str(tg_cfg.get("header_brand") or "TAZA KHABARI").strip()
        eff_emoji = str(tg_cfg.get("emoji_style") or "standard")
        custom_footer = str(tg_cfg.get("custom_footer") or "").strip()
        show_disclaimer = bool(tg_cfg.get("show_disclaimer", True))
        custom_tpl = str(trig.get("template") or "").strip()
        if custom_tpl:
            from taza_khabari.pipeline.summarize import render_safe_template

            body = render_safe_template(
                custom_tpl,
                {
                    "brand": brand,
                    "series": series["name"],
                    "value": f"{tick.value:,.2f}",
                    "unit": tick.unit,
                    "reason": triggered_reason,
                    "label": label,
                    "providers": providers_str,
                    "spread": f"{tick.discrepancy_pct:.2f}%",
                    "time": ist_str,
                    "footer": custom_footer,
                },
            )
        else:
            if eff_emoji == "none":
                hdr = f"{brand} | BREAKING | {series['name']}"
                lines = [
                    hdr,
                    headline,
                    f"Label: {label}",
                    f"Cross-checked ({providers_str}; spread {tick.discrepancy_pct:.2f}%)",
                    f"Observed {ist_str}",
                ]
                if show_disclaimer:
                    lines.append("Note: Information only, not investment advice.")
            elif eff_emoji == "minimal":
                hdr = f"💎 {brand} | BREAKING | {series['name']}"
                lines = [
                    hdr,
                    headline,
                    f"Label: {label}",
                    f"✅ Cross-checked ({providers_str}; spread {tick.discrepancy_pct:.2f}%)",
                    f"🕒 Observed {ist_str}",
                ]
                if show_disclaimer:
                    lines.append("ℹ️ Information only, not investment advice.")
            else:
                lines = [
                    f"💎 {brand} | 🔴 BREAKING | {series['name']}",
                    headline,
                    f"📊 Label: {label}",
                    f"✅ Cross-checked ({providers_str}; spread {tick.discrepancy_pct:.2f}%)",
                    f"🕒 Observed {ist_str}",
                ]
                if show_disclaimer:
                    lines.append("ℹ️ Information only, not investment advice.")
            if custom_footer:
                lines.append(custom_footer)
            body = "\n".join(lines)

        dedupe_key = f"trig:{trig['id']}:{now.strftime('%Y%m%d%H%M')}:{round(tick.value, 2)}"
        explanation = {
            "kind": "numeric_trigger",
            "trigger_id": trig["id"],
            "trigger_name": trig["name"],
            "reason": triggered_reason,
            "series": series["slug"],
            "label": label,
            "provider_values": tick.provider_values,
            "discrepancy_pct": tick.discrepancy_pct,
            "change_pct": round(change_pct, 3),
        }
        alert_id = repo.create_alert_idempotent(
            {
                "dedupe_key": dedupe_key,
                "trigger_id": trig["id"],
                "topic_slug": "gold-silver" if "gold" in series["slug"] or "silver" in series["slug"] else "forex-crude",
                "alert_level": "breaking",
                "headline": headline,
                "body_text": body,
                "explanation": explanation,
                "channels": channels,
                "status": "pending",
            }
        )
        if alert_id:
            repo.mark_trigger_fired(trig["id"])
            fired_alerts.append({"alert_id": alert_id, "headline": headline, "body": body})

    return fired_alerts
