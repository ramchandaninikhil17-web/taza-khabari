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
) -> str:
    """Format an alert strictly adhering to the Section 3 & Section 6 Accuracy Contract."""
    level_badge = {
        "breaking": "🔴 BREAKING",
        "important": "🟡 IMPORTANT",
        "normal": "🟢 UPDATE",
    }.get(alert_level, "📰 NEWS")
    if emoji_style == "minimal":
        level_badge = alert_level.upper()

    upd_tag = f" | Update {update_seq}" if update_seq > 1 else ""
    header = f"💎 TAZA KHABARI | {level_badge} | {topic_name}{upd_tag}"

    ver_icon = {"confirmed": "✅ Confirmed by", "developing": "🟡 Developing (single Tier-2)"}.get(
        verification_status, "⚪ Unverified"
    )
    source_names = []
    links = []
    pub_times = []
    fetch_times = []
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

    # Simple mode keeps messages compact & crisp while keeping every Accuracy Contract field
    if summary and format_mode != "simple":
        lines = [header, headline, summary]
    else:
        lines = [header, headline]

    if show_score_tier:
        lines.append(f"{ver_icon}: {', '.join(source_names[:4])}")
        lines.append(f"🕒 Published {pub_str} · fetched {fetch_str} · score {score}")
    else:
        lines.append(f"📰 Sources: {', '.join(source_names[:4])}")
        lines.append(f"🕒 Published {pub_str} · fetched {fetch_str}")

    if links:
        lines.append(f"🔗 {' | '.join(links[:3])}")

    if topic_slug in MONEY_TOPICS:
        lines.append("ℹ️ Information only, not investment advice.")

    return "\n".join(lines)
