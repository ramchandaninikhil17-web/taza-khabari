"""Grounded summarization, strict number-verification regex guard, and alert formatting."""

from __future__ import annotations

import re
from typing import Any

import httpx

from taza_khabari.config import to_tz_str

MONEY_TOPICS = {
    "gold-silver",
    "stock-market",
    "rbi-economy",
    "budget-tax",
    "forex-crude",
    "crypto",
    "business",
}

_NUMBER_PATTERN = re.compile(r"\d+(?:,\d{3})*(?:\.\d+)?|\d+(?:\.\d+)?")


def extract_numbers(text: str) -> set[str]:
    """Extract normalized numeric tokens from text (commas stripped, trailing .0 kept normalized)."""
    nums: set[str] = set()
    for m in _NUMBER_PATTERN.findall(text or ""):
        clean = m.replace(",", "").strip()
        if clean:
            nums.add(clean)
            if "." in clean:
                nums.add(clean.rstrip("0").rstrip(".") or "0")
    return nums


def verify_grounded_numbers(summary: str, source_text: str) -> bool:
    """Return True iff every number appearing in summary is present in source_text."""
    sum_nums = extract_numbers(summary)
    if not sum_nums:
        return True
    src_nums = extract_numbers(source_text)
    for num in sum_nums:
        if num not in src_nums:
            return False
    return True


async def _call_gemini_summary(
    client: httpx.AsyncClient,
    *,
    api_key: str,
    model: str,
    headline: str,
    source_text: str,
    language: str,
) -> str:
    lang_note = {
        "en": "English",
        "hi": "Hindi (Devanagari)",
        "hinglish": "Hinglish (simple Hindi words in Latin script)",
    }.get(language, "English")
    prompt = (
        f"Summarize this verified news item in 1-2 short neutral factual sentences in {lang_note}. "
        "ONLY use facts and numbers explicitly present in the provided text. Do not invent or extrapolate any numbers.\n\n"
        f"Headline: {headline}\nSource text: {source_text[:1500]}"
    )
    url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
    resp = await client.post(
        url,
        headers={"Content-Type": "application/json", "X-goog-api-key": api_key},
        json={"contents": [{"parts": [{"text": prompt}]}]},
        timeout=12.0,
    )
    resp.raise_for_status()
    data = resp.json()
    cands = data.get("candidates", [])
    if not cands:
        return ""
    parts = cands[0].get("content", {}).get("parts", [])
    return " ".join(p.get("text", "") for p in parts).strip()


async def _call_ollama_summary(
    client: httpx.AsyncClient,
    *,
    base_url: str,
    model: str,
    headline: str,
    source_text: str,
    language: str,
) -> str:
    prompt = (
        f"Summarize in 1-2 factual sentences in {language}. Use ONLY facts and numbers in the text:\n"
        f"Headline: {headline}\nText: {source_text[:1500]}"
    )
    resp = await client.post(
        f"{base_url.rstrip('/')}/api/generate",
        json={"model": model, "prompt": prompt, "stream": False},
        timeout=20.0,
    )
    resp.raise_for_status()
    return str(resp.json().get("response", "")).strip()


async def build_grounded_summary(
    *,
    headline: str,
    raw_summary: str,
    raw_text: str,
    format_mode: str = "short",
    language: str = "en",
    ai_cfg: dict[str, Any] | None = None,
    client: httpx.AsyncClient | None = None,
) -> tuple[str, bool]:
    """Return (factual_summary, used_ai). Falls back deterministically if AI fails or fails number guard."""
    if format_mode == "headline":
        return "", False

    clean_src = re.sub(r"\s+", " ", raw_summary or "").strip()
    if clean_src.lower() == headline.lower():
        clean_src = ""
    fallback = clean_src[:240] if format_mode == "short" else (raw_text or clean_src)[:480]

    cfg = ai_cfg or {}
    if cfg.get("ai_enabled") and client is not None:
        source_corpus = f"{headline} {raw_text} {raw_summary}".strip()
        try:
            ai_text = ""
            if cfg.get("ai_provider") == "ollama":
                ai_text = await _call_ollama_summary(
                    client,
                    base_url=cfg.get("ollama_base_url", "http://localhost:11434"),
                    model=cfg.get("ollama_model", "llama3.2:3b"),
                    headline=headline,
                    source_text=source_corpus,
                    language=language,
                )
            elif cfg.get("gemini_api_key"):
                ai_text = await _call_gemini_summary(
                    client,
                    api_key=cfg["gemini_api_key"],
                    model=cfg.get("gemini_model", "gemini-2.5-flash"),
                    headline=headline,
                    source_text=source_corpus,
                    language=language,
                )
            ai_text = re.sub(r"\s+", " ", ai_text).strip()
            if ai_text and verify_grounded_numbers(ai_text, source_corpus):
                return ai_text[:480], True
        except Exception:
            pass

    return fallback, False


def render_safe_template(template: str, variables: dict[str, str]) -> str:
    """Safely substitute {placeholders} without raising on stray braces in headlines."""
    out = template
    for key, val in variables.items():
        out = out.replace("{" + key + "}", str(val or ""))
    # Clean blank lines left by optional empty placeholders
    lines = [ln.rstrip() for ln in out.splitlines()]
    cleaned: list[str] = []
    for ln in lines:
        if ln or (cleaned and cleaned[-1]):
            cleaned.append(ln)
    return "\n".join(cleaned).strip()


def format_alert_message(
    *,
    headline: str,
    summary: str,
    topic_name: str,
    topic_slug: str,
    alert_level: str,
    verification_status: str,
    articles: list[dict[str, Any]],
    score: int,
    update_seq: int = 1,
    timezone_name: str = "Asia/Kolkata",
    show_score_tier: bool = True,
    emoji_style: str = "standard",
    format_mode: str = "short",
    tg_cfg: dict[str, Any] | None = None,
) -> str:
    """Format an alert strictly adhering to the Section 3 & Section 6 Accuracy Contract and user's Telegram config."""
    cfg = tg_cfg or {}
    brand = str(cfg.get("header_brand") or "TAZA KHABARI").strip()
    eff_emoji = str(cfg.get("emoji_style") or emoji_style or "standard")
    eff_mode = str(cfg.get("summary_mode") or format_mode or "short")

    if eff_emoji == "none":
        level_badge = alert_level.upper()
        brand_prefix = brand
        ver_icon = {"confirmed": "Confirmed by", "developing": "Developing (single Tier-2)"}.get(
            verification_status, "Unverified"
        )
        clock_icon = "Published"
        link_icon = "Source:"
        info_icon = "Note:"
    elif eff_emoji == "minimal":
        level_badge = alert_level.upper()
        brand_prefix = f"💎 {brand}"
        ver_icon = {"confirmed": "✅ Confirmed by", "developing": "🟡 Developing (single Tier-2)"}.get(
            verification_status, "⚪ Unverified"
        )
        clock_icon = "🕒 Published"
        link_icon = "🔗"
        info_icon = "ℹ️"
    else:
        level_badge = {
            "breaking": "🔴 BREAKING",
            "important": "🟡 IMPORTANT",
            "normal": "🟢 UPDATE",
        }.get(alert_level, "📰 NEWS")
        brand_prefix = f"💎 {brand}"
        ver_icon = {"confirmed": "✅ Confirmed by", "developing": "🟡 Developing (single Tier-2)"}.get(
            verification_status, "⚪ Unverified"
        )
        clock_icon = "🕒 Published"
        link_icon = "🔗"
        info_icon = "ℹ️"

    show_badge = bool(cfg.get("show_level_badge", True))
    show_topic = bool(cfg.get("show_topic", True))
    show_ver = bool(cfg.get("show_verification", True))
    show_sources = bool(cfg.get("show_sources", True))
    show_timestamps = bool(cfg.get("show_timestamps", True))
    show_score = bool(cfg.get("show_score", show_score_tier))
    show_links = bool(cfg.get("show_links", True))
    max_links = max(1, min(5, int(cfg.get("max_links", 3) or 3)))
    show_disclaimer = bool(cfg.get("show_disclaimer", True))
    custom_footer = str(cfg.get("custom_footer") or "").strip()

    upd_tag = f" | Update {update_seq}" if update_seq > 1 else ""
    header_parts = [brand_prefix]
    if show_badge:
        header_parts.append(level_badge)
    if show_topic:
        header_parts.append(f"{topic_name}{upd_tag}")
    elif upd_tag:
        header_parts.append(upd_tag.lstrip(" |"))
    header = " | ".join(header_parts)

    source_names: list[str] = []
    links: list[str] = []
    pub_times: list[str] = []
    fetch_times: list[str] = []
    for a in articles:
        sn = a.get("source_name", "Unknown")
        if sn not in source_names:
            source_names.append(sn)
        u = a.get("url") or a.get("canonical_url")
        if u and u not in links:
            links.append(u)
        if a.get("published_at"):
            pub_times.append(a["published_at"])
        if a.get("fetched_at"):
            fetch_times.append(a["fetched_at"])

    pub_str = to_tz_str(min(pub_times) if pub_times else None, timezone_name, "%H:%M IST")
    fetch_str = to_tz_str(max(fetch_times) if fetch_times else None, timezone_name, "%H:%M IST")

    use_summary = summary if (summary and eff_mode not in ("simple", "headline")) else ""
    disclaimer_text = f"{info_icon} Information only, not investment advice." if (show_disclaimer and topic_slug in MONEY_TOPICS) else ""

    if cfg.get("template_mode") == "custom" and (cfg.get("custom_template") or "").strip():
        ver_label = f"{ver_icon}: {', '.join(source_names[:4])}" if source_names else ver_icon
        return render_safe_template(
            str(cfg["custom_template"]),
            {
                "brand": brand,
                "level": level_badge,
                "topic": topic_name,
                "headline": headline,
                "summary": use_summary,
                "verification": ver_label,
                "sources": ", ".join(source_names[:4]),
                "published": pub_str,
                "fetched": fetch_str,
                "score": str(score),
                "links": " | ".join(links[:max_links]),
                "disclaimer": disclaimer_text,
                "footer": custom_footer,
            },
        )

    lines = [header, headline]
    if use_summary:
        lines.append(use_summary)

    if show_ver or show_sources:
        src_joined = ", ".join(source_names[:4])
        if show_ver and show_score_tier:
            lines.append(f"{ver_icon}: {src_joined}" if show_sources else ver_icon)
        elif show_sources and src_joined:
            prefix = "Sources:" if eff_emoji == "none" else "📰 Sources:"
            lines.append(f"{prefix} {src_joined}")

    if show_timestamps and show_score and show_score_tier:
        lines.append(f"{clock_icon} {pub_str} · fetched {fetch_str} · score {score}")
    elif show_timestamps:
        lines.append(f"{clock_icon} {pub_str} · fetched {fetch_str}")
    elif show_score and show_score_tier:
        lines.append(f"Score {score}")

    if show_links and links:
        lines.append(f"{link_icon} {' | '.join(links[:max_links])}")

    if disclaimer_text:
        lines.append(disclaimer_text)

    if custom_footer:
        lines.append(custom_footer)

    return "\n".join(lines)


def build_sample_alert_preview(
    repo: Any,
    tg_cfg: dict[str, Any] | None = None,
) -> tuple[str, str]:
    """Render an authentic Telegram alert preview using the latest real story or a curated sample."""
    cfg = tg_cfg if tg_cfg is not None else (repo.get_setting("telegram_config", {}) or {})
    tz_name = str(repo.get_setting("timezone", "Asia/Kolkata") or "Asia/Kolkata")
    recent = repo.list_recent_articles(hours=168, limit=10)
    picked = next((a for a in recent if a.get("verification_status") in ("confirmed", "developing")), None)
    if picked is None and recent:
        picked = recent[0]

    if picked:
        topics = []
        try:
            import json as _json
            topics = _json.loads(picked.get("matched_topics_json") or "[]")
        except Exception:
            topics = []
        topic_slug = topics[0] if topics else "gold-silver"
        cat = repo.get_category(slug=topic_slug)
        topic_name = cat["name"] if cat else topic_slug.replace("-", " ").title()
        score = int(picked.get("importance_score") or 78)
        level = "breaking" if score >= 75 else ("important" if score >= 50 else "normal")
        text = format_alert_message(
            headline=picked["title"],
            summary=picked.get("summary") or picked["title"],
            topic_name=topic_name,
            topic_slug=topic_slug,
            alert_level=level,
            verification_status=picked.get("verification_status") or "confirmed",
            articles=[picked],
            score=score,
            timezone_name=tz_name,
            tg_cfg=cfg,
        )
        return text, f"Live preview using real ingested story #{picked['id']}"

    sample_article = {
        "source_name": "RBI Press Releases",
        "url": "https://rbi.org.in/press-release/sample-repo-gold",
        "published_at": None,
        "fetched_at": None,
    }
    text = format_alert_message(
        headline="RBI keeps repo rate unchanged at 6.25%; issues Sovereign Gold Bond schedule",
        summary="The Monetary Policy Committee voted to retain the policy repo rate at 6.25% while outlining upcoming Sovereign Gold Bond redemption dates.",
        topic_name="Gold & Silver",
        topic_slug="gold-silver",
        alert_level="breaking",
        verification_status="confirmed",
        articles=[sample_article],
        score=87,
        timezone_name=tz_name,
        tg_cfg=cfg,
    )
    return text, "Preview using sample verified story (poll sources to preview live stories)"
