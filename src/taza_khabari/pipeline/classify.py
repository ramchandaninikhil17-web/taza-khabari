"""Rules-first topic classification, event-type detection, and entity extraction."""

from __future__ import annotations

import re
from typing import Any

EVENT_PATTERNS: list[tuple[str, re.Pattern[str]]] = [
    ("disaster_alert", re.compile(r"\b(?:cyclone|earthquake|tsunami|flood|avalanche|landslide|red alert|orange alert|imd warning|ndma)\b", re.I)),
    ("rate_decision", re.compile(r"\b(?:repo rate|reverse repo|rate cut|rate hike|bps|basis points|mpc|fomc|interest rate|federal funds)\b", re.I)),
    ("duty_tax_change", re.compile(r"\b(?:customs duty|import duty|export duty|gst|tax slab|excise|cess|tariff|budget)\b", re.I)),
    ("price_spike", re.compile(r"\b(?:record high|all-time high|surges|soars|jumps|spikes|rallies)\b", re.I)),
    ("price_crash", re.compile(r"\b(?:crash|plunges|tumbles|slumps|falls sharply|sinks|sell-?off)\b", re.I)),
    ("election_result", re.compile(r"\b(?:election result|seats won|exit poll|polling|election commission|bye-?election|lok sabha|vidhan sabha)\b", re.I)),
    ("war_ceasefire", re.compile(r"\b(?:ceasefire|missile|airstrike|invasion|sanctions|border clash|troops|truce)\b", re.I)),
    ("strike", re.compile(r"\b(?:strike|bandh|walkout|protest shutdown)\b", re.I)),
    ("merger_ipo", re.compile(r"\b(?:ipo|listing|merger|acquisition|stake sale|buyback|takeover)\b", re.I)),
    ("company_results", re.compile(r"\b(?:q[1-4]\s*(?:fy\d+|results)|net profit|quarterly results|revenue rises|ebitda)\b", re.I)),
    ("regulation", re.compile(r"\b(?:sebi|circular|notification|compliance|guidelines|penalty|ban|regulator|directive)\b", re.I)),
    ("policy_announcement", re.compile(r"\b(?:press release|cabinet approves|policy|scheme|admit card|exam date|corrigendum|notice)\b", re.I)),
]

ENTITY_PATTERNS: list[tuple[str, re.Pattern[str]]] = [
    ("RBI", re.compile(r"\b(?:RBI|Reserve Bank of India)\b")),
    ("SEBI", re.compile(r"\bSEBI\b")),
    ("IBJA", re.compile(r"\bIBJA\b")),
    ("MCX", re.compile(r"\bMCX\b")),
    ("WGC", re.compile(r"\b(?:WGC|World Gold Council)\b")),
    ("Fed", re.compile(r"\b(?:US Fed|Federal Reserve|FOMC)\b")),
    ("IMD", re.compile(r"\b(?:IMD|India Meteorological Department)\b")),
    ("NDMA", re.compile(r"\b(?:NDMA|Sachet)\b")),
    ("NTA", re.compile(r"\b(?:NTA|National Testing Agency)\b")),
    ("GST Council", re.compile(r"\bGST Council\b", re.I)),
    ("Gold", re.compile(r"\b(?:gold|xau|sona)\b", re.I)),
    ("Silver", re.compile(r"\b(?:silver|xag|chandi)\b", re.I)),
    ("Sensex", re.compile(r"\bSensex\b", re.I)),
    ("Nifty", re.compile(r"\bNifty(?:\s*50)?\b", re.I)),
    ("Bitcoin", re.compile(r"\b(?:Bitcoin|BTC)\b", re.I)),
    ("USD/INR", re.compile(r"\b(?:USD/INR|rupee|dollar)\b", re.I)),
]

TOPIC_FALLBACK_KEYWORDS: dict[str, list[str]] = {
    "gold-silver": ["gold", "silver", "bullion", "ibja", "mcx", "xau", "xag", "sona", "chandi"],
    "stock-market": ["sensex", "nifty", "sebi", "ipo", "bse", "nse", "share market", "buyback", "equity"],
    "rbi-economy": ["rbi", "repo rate", "mpc", "inflation", "gdp", "cpi", "federal reserve", "fomc", "monetary policy"],
    "budget-tax": ["gst", "budget", "income tax", "customs duty", "cbic", "tax slab", "excise"],
    "forex-crude": ["rupee", "usd/inr", "forex", "crude oil", "brent", "wti", "opec"],
    "crypto": ["bitcoin", "btc", "ethereum", "crypto", "blockchain", "web3"],
    "business": ["quarterly results", "net profit", "merger", "acquisition", "reliance", "tcs", "infosys", "hdfc"],
    "india-politics": ["parliament", "lok sabha", "rajya sabha", "election commission", "cabinet", "supreme court", "bill passed"],
    "world-geopolitics": ["ceasefire", "sanctions", "united nations", "nato", "tariff", "summit", "conflict"],
    "disasters-weather": ["cyclone", "earthquake", "tsunami", "flood", "imd", "ndma", "red alert", "avalanche", "heavy snow"],
    "govt-schemes": ["pm-kisan", "ayushman", "scheme", "subsidy", "yojana", "ministry notification"],
    "exams-education": ["nta", "ugc-net", "neet", "jee", "gate", "upsc", "cbse", "admit card", "corrigendum"],
    "tech-ai": ["artificial intelligence", "openai", "gemini", "llm", "semiconductor", "cybersecurity", "ai model"],
    "cricket-sports": ["cricket", "bcci", "icc", "ipl", "test match", "odi", "t20", "olympics"],
}


def detect_event_type(text: str) -> str:
    """Detect primary structured event type from text."""
    for etype, pat in EVENT_PATTERNS:
        if pat.search(text):
            return etype
    return "general"


def extract_entities(text: str) -> list[str]:
    """Extract canonical named entities present in text."""
    return [label for label, pat in ENTITY_PATTERNS if pat.search(text)]


def _kw_match(term: str, text_lower: str) -> bool:
    t = (term or "").strip().lower()
    if not t:
        return False
    # Use word boundaries on alphanumeric edges so 'gold' won't match 'golden' or 'goldfish'
    prefix = r"\b" if t[0].isalnum() else ""
    suffix = r"\b" if t[-1].isalnum() else ""
    return bool(re.search(f"{prefix}{re.escape(t)}{suffix}", text_lower))


def match_rule_logic(text: str, match_cfg: dict[str, Any], language: str = "en", entities: list[str] | None = None, event_type: str = "general") -> bool:
    """Evaluate include/exclude, AND/OR/NOT groups, regex, entities, and language against text."""
    tl = text.lower()
    excludes: list[str] = match_cfg.get("exclude", [])
    for ex in excludes:
        if _kw_match(ex, tl):
            return False

    not_terms: list[str] = match_cfg.get("not_terms", [])
    for nt in not_terms:
        if _kw_match(nt, tl):
            return False

    langs: list[str] = match_cfg.get("languages", [])
    if langs and language not in langs:
        return False

    regex_str = (match_cfg.get("regex") or "").strip()
    if regex_str:
        try:
            if not re.search(regex_str, text, re.IGNORECASE):
                return False
        except re.error:
            pass

    and_groups: list[list[str]] = match_cfg.get("and_groups", [])
    for grp in and_groups:
        if grp and not all(_kw_match(term, tl) for term in grp if term):
            return False

    includes: list[str] = match_cfg.get("include", [])
    if includes:
        if any(_kw_match(inc, tl) for inc in includes if inc):
            return True
        if regex_str:
            return True
        return False

    req_entities: list[str] = match_cfg.get("entities", [])
    if req_entities and entities:
        if any(e in entities for e in req_entities):
            return True

    req_events: list[str] = match_cfg.get("event_types", [])
    if req_events and event_type in req_events:
        return True

    return bool(and_groups or regex_str)


def classify_article(
    title: str,
    summary: str,
    *,
    source_topics: list[str],
    rules: list[dict[str, Any]],
) -> tuple[list[str], str, list[str]]:
    """Return (matched_topic_slugs, event_type, entities) using rules + keyword fallback."""
    full_text = f"{title} {summary}".strip()
    event_type = detect_event_type(full_text)
    entities = extract_entities(full_text)

    matched_topics: list[str] = []
    # 1. Check explicit rule match logic first
    for r in rules:
        slug = r.get("topic_slug")
        if not slug or not r.get("enabled", True):
            continue
        if match_rule_logic(full_text, r.get("match", {}), entities=entities, event_type=event_type):
            if slug not in matched_topics:
                matched_topics.append(slug)

    # 2. Fallback keyword matching across taxonomy
    tl = full_text.lower()
    for slug, kws in TOPIC_FALLBACK_KEYWORDS.items():
        if slug in matched_topics:
            continue
        if any(_kw_match(kw, tl) for kw in kws):
            matched_topics.append(slug)

    # 3. If still unclassified and source has a focused single-topic scope (e.g. IMD/NTA/ESPN), assign it
    if not matched_topics and len(source_topics) == 1:
        matched_topics.append(source_topics[0])

    return matched_topics, event_type, entities
