"""URL canonicalization, text cleanup, language detection, and opinion/rumour filtering."""

from __future__ import annotations

import hashlib
import re
import urllib.parse

_TRACKING_PARAMS = {
    "utm_source",
    "utm_medium",
    "utm_campaign",
    "utm_term",
    "utm_content",
    "fbclid",
    "gclid",
    "mc_cid",
    "mc_eid",
    "ref",
    "source",
}

_HINGLISH_MARKERS = {
    "sona",
    "chandi",
    "bhav",
    "samachar",
    "sarkar",
    "daam",
    "keemat",
    "taza",
    "khabar",
    "aaj",
    "kal",
    "rupaye",
    "crore",
    "lakh",
}

_OPINION_PATTERNS = re.compile(
    r"(?:/opinion/|/editorial/|/columns/|/blogs/|^\s*(?:opinion|editorial|commentary|view|column)\s*:)",
    re.IGNORECASE,
)

_RUMOUR_PATTERNS = re.compile(
    r"\b(?:rumou?r|unconfirmed|gossip|speculation|buzz|allegedly|word has it|celebrity|paparazzi)\b",
    re.IGNORECASE,
)

_SENSATIONAL_ADJECTIVES = re.compile(
    r"\b(?:SHOCKING|EXPLOSIVE|BOMBSHELL|MASSIVE SCANDAL|MUST WATCH|BREAKING NEWS:)\b",
    re.IGNORECASE,
)


def canonicalize_url(url: str) -> str:
    """Normalize URL by removing tracking query params, fragments, and redundant slashes."""
    raw = (url or "").strip()
    if not raw:
        return ""
    dup = re.match(r"^https?://[^/]+/(https?://.+)$", raw)
    if dup:
        raw = dup.group(1)
    parsed = urllib.parse.urlparse(raw)
    query_items = [
        (k, v)
        for k, v in urllib.parse.parse_qsl(parsed.query, keep_blank_values=False)
        if k.lower() not in _TRACKING_PARAMS
    ]
    clean_query = urllib.parse.urlencode(sorted(query_items))
    path = parsed.path.rstrip("/") or "/"
    return urllib.parse.urlunparse(
        (
            parsed.scheme.lower() or "https",
            parsed.netloc.lower(),
            path,
            "",
            clean_query,
            "",
        )
    )


def extract_domain(url: str) -> str:
    """Return normalized registered host without leading www."""
    host = urllib.parse.urlparse(url).netloc.lower()
    if host.startswith("www."):
        host = host[4:]
    return host


def detect_language(title: str, summary: str = "") -> str:
    """Detect English ('en'), Hindi Devanagari ('hi'), or Hinglish ('hinglish')."""
    text = f"{title} {summary}"
    if re.search(r"[\u0900-\u097F]", text):
        return "hi"
    tokens = set(re.findall(r"[a-z]+", text.lower()))
    if len(tokens & _HINGLISH_MARKERS) >= 2:
        return "hinglish"
    return "en"


def detect_opinion_or_rumour(title: str, url: str, summary: str = "") -> tuple[bool, bool]:
    """Return (is_opinion, is_rumour) heuristics."""
    is_op = bool(_OPINION_PATTERNS.search(f"{url} {title}"))
    is_rum = bool(_RUMOUR_PATTERNS.search(f"{title} {summary}"))
    return is_op, is_rum


def sanitize_neutral_headline(title: str) -> str:
    """Strip sensationalist prefixes/clickbait caps while keeping factual text intact."""
    cleaned = _SENSATIONAL_ADJECTIVES.sub("", title)
    return re.sub(r"\s+", " ", cleaned).strip(" :-|")


def content_digest(title: str, summary: str = "") -> str:
    """Short deterministic SHA-256 hex digest of normalized title+summary."""
    norm = re.sub(r"\W+", " ", f"{title} {summary}".lower()).strip()
    return hashlib.sha256(norm.encode("utf-8")).hexdigest()[:24]
