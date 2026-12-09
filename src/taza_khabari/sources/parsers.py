"""Parsers for RSS/Atom feeds, JSON APIs, and HTML page-watch sources."""

from __future__ import annotations

import json
import re
import time
import urllib.parse
from dataclasses import dataclass, field
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from typing import Any

import feedparser
from bs4 import BeautifulSoup

from taza_khabari.config import IST, now_utc_iso


@dataclass
class ParsedEntry:
    """Normalized raw entry extracted by a source parser."""

    title: str
    url: str
    summary: str = ""
    raw_text: str = ""
    published_at: str = ""
    wire_origin: str = ""
    extra: dict[str, Any] = field(default_factory=dict)


def _clean_html(text: str) -> str:
    if not text:
        return ""
    if "<" in text and ">" in text:
        soup = BeautifulSoup(text, "html.parser")
        text = soup.get_text(" ", strip=True)
    return re.sub(r"\s+", " ", text).strip()


def _parse_date_any(value: Any, struct_time: time.struct_time | None = None) -> str:
    if struct_time is not None:
        try:
            dt = datetime(*struct_time[:6], tzinfo=UTC)
            return dt.isoformat()
        except Exception:
            pass
    if not value:
        return ""
    s = str(value).strip()
    # Handle NDMA format e.g. 'Thu Dec 10 10:00:00 IST 2026' or GDELT '20261209T153000Z'
    m_gdelt = re.match(r"^(\d{4})(\d{2})(\d{2})T(\d{2})(\d{2})(\d{2})Z$", s)
    if m_gdelt:
        y, mo, d, h, mi, se = map(int, m_gdelt.groups())
        return datetime(y, mo, d, h, mi, se, tzinfo=UTC).isoformat()
    if " IST " in s:
        cleaned = s.replace(" IST ", " ")
        for fmt in ("%a %b %d %H:%M:%S %Y", "%d %b %Y %H:%M:%S"):
            try:
                dt = datetime.strptime(cleaned, fmt).replace(tzinfo=IST)
                return dt.astimezone(UTC).isoformat()
            except ValueError:
                pass
    try:
        dt = parsedate_to_datetime(s)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=UTC)
        return dt.astimezone(UTC).isoformat()
    except Exception:
        pass
    try:
        dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=UTC)
        return dt.astimezone(UTC).isoformat()
    except ValueError:
        return ""


def _fix_url(url: str, base_url: str) -> str:
    u = (url or "").strip()
    # SEBI RSS contains duplicated prefix: https://www.sebi.gov.in/https://www.sebi.gov.in/...
    dup = re.match(r"^https?://[^/]+/(https?://.+)$", u)
    if dup:
        u = dup.group(1)
    if u and not u.startswith(("http://", "https://")):
        u = urllib.parse.urljoin(base_url, u)
    return u


def _detect_wire_origin(text: str) -> str:
    upper = text.upper()
    for wire in ("PTI", "ANI", "REUTERS", "BLOOMBERG", "AP", "AFP", "IANS"):
        if re.search(rf"(?:^|\(|\s|—|-|/){wire}(?:\)|\s|:|-|$)", upper):
            return wire
    return ""


def parse_rss_or_atom(raw_bytes: bytes, base_url: str, max_items: int = 80) -> list[ParsedEntry]:
    """Parse RSS 2.0 or Atom bytes safely into ParsedEntry items."""
    feed = feedparser.parse(raw_bytes)
    channel_pub = _parse_date_any(
        feed.feed.get("published") or feed.feed.get("updated"),
        feed.feed.get("published_parsed") or feed.feed.get("updated_parsed"),
    )
    entries: list[ParsedEntry] = []
    for item in feed.entries[:max_items]:
        title = _clean_html(item.get("title", ""))
        link = _fix_url(item.get("link", ""), base_url)
        if not title or not link:
            continue
        summary = _clean_html(item.get("summary") or item.get("description") or "")
        pub = _parse_date_any(
            item.get("published") or item.get("updated") or item.get("pubDate"),
            item.get("published_parsed") or item.get("updated_parsed"),
        )
        if not pub:
            pub = channel_pub or now_utc_iso()
        author = str(item.get("author", "") or "")
        wire = _detect_wire_origin(f"{author} {title} {summary[:120]}")
        entries.append(
            ParsedEntry(
                title=title,
                url=link,
                summary=summary[:600],
                raw_text=f"{title}. {summary}".strip(),
                published_at=pub,
                wire_origin=wire,
            )
        )
    return entries


def _dig_path(obj: Any, path: str) -> Any:
    if not path:
        return obj
    cur = obj
    for part in path.split("."):
        if isinstance(cur, dict):
            cur = cur.get(part)
        elif isinstance(cur, list) and part.isdigit():
            idx = int(part)
            cur = cur[idx] if 0 <= idx < len(cur) else None
        else:
            return None
    return cur


def parse_json_api(raw_bytes: bytes, config: dict[str, Any], base_url: str) -> list[ParsedEntry]:
    """Parse JSON API payloads (NDMA Sachet, GDELT Doc 2.0, or generic field mappings)."""
    data = json.loads(raw_bytes.decode("utf-8", errors="replace"))
    preset = config.get("preset", "")

    if preset == "ndma_sachet":
        if not isinstance(data, list):
            return []
        entries: list[ParsedEntry] = []
        for row in data[:60]:
            ident = row.get("identifier") or row.get("alert_id")
            dtype = (row.get("disaster_type") or "Weather Alert").strip()
            sev = (row.get("severity") or "ALERT").strip()
            area = (row.get("area_description") or "").strip(" ,")
            msg = _clean_html(row.get("warning_message") or "")
            if not msg and not area:
                continue
            title = f"NDMA {sev}: {dtype}" + (f" ({area[:80]})" if area else "")
            link = f"https://sachet.ndma.gov.in/cap_public_website/FetchXMLFile?identifier={ident}" if ident else base_url
            pub = _parse_date_any(row.get("effective_start_time")) or now_utc_iso()
            entries.append(
                ParsedEntry(
                    title=title,
                    url=link,
                    summary=msg[:600],
                    raw_text=f"{title}. {msg}".strip(),
                    published_at=pub,
                )
            )
        return entries

    if preset == "gdelt_doc":
        articles = data.get("articles", []) if isinstance(data, dict) else []
        entries = []
        for art in articles[:50]:
            title = _clean_html(art.get("title", ""))
            link = _fix_url(art.get("url", ""), base_url)
            if not title or not link:
                continue
            pub = _parse_date_any(art.get("seendate")) or now_utc_iso()
            domain = art.get("domain", "")
            entries.append(
                ParsedEntry(
                    title=title,
                    url=link,
                    summary=f"Discovered via GDELT ({domain})" if domain else "",
                    raw_text=title,
                    published_at=pub,
                    extra={"discovered_domain": domain},
                )
            )
        return entries

    # Generic JSON mapping
    items_path = config.get("items_path", "")
    items = _dig_path(data, items_path)
    if not isinstance(items, list):
        return []
    title_f = config.get("title_field", "title")
    url_f = config.get("url_field", "url")
    sum_f = config.get("summary_field", "summary")
    date_f = config.get("date_field", "published_at")
    entries = []
    for it in items[:80]:
        if not isinstance(it, dict):
            continue
        title = _clean_html(str(_dig_path(it, title_f) or ""))
        link = _fix_url(str(_dig_path(it, url_f) or ""), base_url)
        if not title or not link:
            continue
        summary = _clean_html(str(_dig_path(it, sum_f) or ""))
        pub = _parse_date_any(_dig_path(it, date_f)) or now_utc_iso()
        entries.append(
            ParsedEntry(
                title=title,
                url=link,
                summary=summary[:600],
                raw_text=f"{title}. {summary}".strip(),
                published_at=pub,
            )
        )
    return entries


def parse_ibja_html(raw_bytes: bytes) -> dict[str, float]:
    """Extract IBJA official AM/PM benchmark rates from ibjarates.com HTML."""
    soup = BeautifulSoup(raw_bytes, "html.parser")
    ids = {
        "gold_999_am": "lblGold999_AM",
        "gold_999_pm": "lblGold999_PM",
        "gold_995_am": "lblGold995_AM",
        "gold_995_pm": "lblGold995_PM",
        "gold_916_am": "lblGold916_AM",
        "gold_916_pm": "lblGold916_PM",
        "silver_999_am": "lblSilver999_AM",
        "silver_999_pm": "lblSilver999_PM",
    }
    rates: dict[str, float] = {}
    for key, elem_id in ids.items():
        el = soup.find(id=elem_id)
        if el:
            num_txt = re.sub(r"[^\d.]", "", el.get_text(strip=True))
            if num_txt:
                try:
                    val = float(num_txt)
                    if val > 0:
                        rates[key] = val
                except ValueError:
                    pass
    return rates


def parse_page_watch(raw_bytes: bytes, config: dict[str, Any], base_url: str) -> list[ParsedEntry]:
    """Parse HTML page-watch sources using CSS selectors or preset IBJA extractor."""
    preset = config.get("preset", "")
    if preset == "ibja_rates":
        rates = parse_ibja_html(raw_bytes)
        if not rates:
            return []
        g999 = rates.get("gold_999_pm") or rates.get("gold_999_am")
        g916 = rates.get("gold_916_pm") or rates.get("gold_916_am")
        s999 = rates.get("silver_999_pm") or rates.get("silver_999_am")
        parts = []
        if g999:
            parts.append(f"Gold 999 (24K): ₹{int(g999)}/10g")
        if g916:
            parts.append(f"Gold 916 (22K): ₹{int(g916)}/10g")
        if s999:
            parts.append(f"Silver 999: ₹{int(s999)}/1kg")
        if not parts:
            return []
        title = "IBJA Benchmark Rates: " + " | ".join(parts)
        return [
            ParsedEntry(
                title=title,
                url=f"{base_url}#rates-{datetime.now(IST).strftime('%Y-%m-%d')}-{int(g999 or 0)}",
                summary="Official IBJA benchmark opening/closing bullion rates (excl. GST and making charges).",
                raw_text=title,
                published_at=now_utc_iso(),
                extra={"ibja_rates": rates},
            )
        ]

    soup = BeautifulSoup(raw_bytes, "html.parser")
    item_sel = config.get("item_selector", "a")
    title_sel = config.get("title_selector", "")
    link_sel = config.get("link_selector", "")
    date_sel = config.get("date_selector", "")
    min_len = int(config.get("min_title_len", 15))

    entries: list[ParsedEntry] = []
    seen_urls: set[str] = set()
    for node in soup.select(item_sel)[:120]:
        link_node = node.select_one(link_sel) if link_sel else (node if node.name == "a" else node.find("a"))
        if not link_node:
            continue
        summary_txt = ""
        if title_sel:
            title_node = node.select_one(title_sel)
            if not title_node:
                continue
            title = _clean_html(title_node.get_text(" ", strip=True))
        else:
            heading = node.find(["h1", "h2", "h3", "h4", "h5"])
            if heading:
                title = _clean_html(heading.get_text(" ", strip=True))
                p_nodes = [_clean_html(p.get_text(" ", strip=True)) for p in node.find_all("p")]
                summary_txt = " ".join(p for p in p_nodes if p and p != title)
            else:
                full_txt = _clean_html(node.get_text(" ", strip=True))
                title = full_txt
                summary_txt = full_txt
        if len(title) > 180:
            # Trim cleanly on sentence or word boundary instead of truncating mid-word
            first_sent = re.split(r"(?<=[.!?])\s+", title, maxsplit=1)[0]
            if min_len <= len(first_sent) <= 180:
                if not summary_txt:
                    summary_txt = title
                title = first_sent
            else:
                if not summary_txt:
                    summary_txt = title
                title = title[:177].rsplit(" ", 1)[0] + "..."
        href = link_node.get("href", "")
        if not title or len(title) < min_len or not href or href.startswith("#") or href.startswith("javascript:"):
            continue
        full_url = _fix_url(str(href), base_url)
        if full_url in seen_urls:
            continue
        seen_urls.add(full_url)
        pub = ""
        if date_sel:
            dnode = node.select_one(date_sel)
            if dnode:
                pub = _parse_date_any(dnode.get_text(" ", strip=True))
        eff_summary = (summary_txt or title)[:480]
        entries.append(
            ParsedEntry(
                title=title,
                url=full_url,
                summary=eff_summary,
                raw_text=f"{title}. {eff_summary}".strip(),
                published_at=pub or now_utc_iso(),
            )
        )
    return entries[:40]
