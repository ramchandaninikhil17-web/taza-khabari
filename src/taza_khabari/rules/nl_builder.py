"""Natural-language rule builder with Gemini/Ollama support and full deterministic fallback."""

from __future__ import annotations

import json
import re
from typing import Any

import httpx

from taza_khabari.config import now_utc_iso
from taza_khabari.db.repository import Repository
from taza_khabari.pipeline.classify import TOPIC_FALLBACK_KEYWORDS, detect_event_type, extract_entities

ASSET_PATTERNS: list[tuple[str, str, str]] = [
    ("gold-xau-usd", "Gold Spot", r"\b(?:gold|sona|xau)\b"),
    ("silver-xag-usd", "Silver Spot", r"\b(?:silver|chandi|xag)\b"),
    ("usd-inr", "USD/INR", r"\b(?:usd/?inr|rupee|dollar)\b"),
    ("btc-usd", "Bitcoin", r"\b(?:bitcoin|btc)\b"),
    ("nifty-50", "Nifty 50", r"\bnifty\b"),
    ("sensex", "Sensex", r"\bsensex\b"),
    ("brent-crude", "Brent Crude", r"\b(?:crude|brent|oil)\b"),
]


def _parse_time_ist(clause: str) -> str | None:
    m = re.search(r"\b(\d{1,2})(?::(\d{2}))?\s*(am|pm)?\b", clause, re.I)
    if not m:
        return None
    hr = int(m.group(1))
    mn = int(m.group(2) or 0)
    ampm = (m.group(3) or "").lower()
    if ampm == "pm" and hr < 12:
        hr += 12
    elif ampm == "am" and hr == 12:
        hr = 0
    if 0 <= hr <= 23 and 0 <= mn <= 59:
        return f"{hr:02d}:{mn:02d}"
    return None


def _parse_window_minutes(clause: str) -> int:
    m = re.search(r"\bin\s+(?:an?|(\d+))\s*(hour|hr|hours|hrs|minute|min|minutes|mins)\b", clause, re.I)
    if not m:
        return 60
    num = int(m.group(1) or 1)
    unit = m.group(2).lower()
    return num * 60 if unit.startswith(("h",)) else num


def parse_nl_rules_deterministic(sentence: str) -> dict[str, Any]:
    """Deterministically convert a natural-language instruction into structured rule proposals."""
    clauses = [c.strip() for c in re.split(r"[;\n]+|\.(?:\s+|$)", sentence) if c.strip()]
    # Also split ', give me' / ', ignore' / ', tell me'
    expanded: list[str] = []
    for c in clauses:
        parts = re.split(r",\s*(?=(?:give me|send me|ignore|never|exclude|tell me|alert me))", c, flags=re.I)
        expanded.extend(p.strip() for p in parts if p.strip())

    news_rules: list[dict[str, Any]] = []
    numeric_triggers: list[dict[str, Any]] = []
    digests: list[dict[str, Any]] = []
    global_excludes: list[str] = []
    enable_topics: list[str] = []

    for clause in expanded:
        cl = clause.lower()

        # 1. Exclusion / ignore clause
        if re.search(r"^(?:ignore|exclude|never\s+(?:send|alert)|mute|skip|block)\b", cl):
            cleaned = re.sub(
                r"^(?:ignore|exclude|never\s+(?:send|alert)(?:\s+on)?|mute|skip|block)\s+",
                "",
                cl,
            )
            terms = [t.strip(" .") for t in re.split(r",|\bor\b|\band\b", cleaned) if len(t.strip()) >= 2]
            for t in terms:
                if t not in global_excludes:
                    global_excludes.append(t)
            continue

        # 2. Numeric price / indicator trigger e.g. 'gold moves more than 1% in an hour'
        pct_m = re.search(r"(?:moves?|changes?|jumps?|drops?|falls?|rises?)\s+(?:by\s+|more\s+than\s+|over\s+|>\s*)?(\d+(?:\.\d+)?)\s*%", cl)
        if pct_m:
            pct = float(pct_m.group(1))
            win_min = _parse_window_minutes(cl)
            matched_assets = [
                (slug, label)
                for slug, label, pat in ASSET_PATTERNS
                if re.search(pat, cl)
            ]
            if not matched_assets:
                matched_assets = [("gold-xau-usd", "Gold Spot")]
            for slug, label in matched_assets:
                numeric_triggers.append(
                    {
                        "series_slug": slug,
                        "name": f"{label} >{pct:g}% move ({win_min}m)",
                        "trigger_type": "pct_move_window",
                        "threshold_value": pct,
                        "window_minutes": win_min,
                        "cooldown_sec": 900,
                        "channels": ["telegram"],
                        "enabled": True,
                    }
                )
            if "gold" in cl or "silver" in cl:
                if "gold-silver" not in enable_topics:
                    enable_topics.append("gold-silver")
            # Check if clause ALSO contains non-numeric news part (e.g. 'if RBI changes repo rate or gold moves >1%')
            if " or " in cl and any(k in cl for k in ("rbi", "repo", "rate", "sebi", "budget", "gst", "cyclone")):
                sub_news = clause.split(" or ")[0]
                _extract_news_clause(sub_news, news_rules, digests, enable_topics)
            continue

        _extract_news_clause(clause, news_rules, digests, enable_topics)

    # Apply global excludes to all proposed rules + note for existing rules
    for nr in news_rules:
        for ex in global_excludes:
            if ex not in nr["match"]["exclude"]:
                nr["match"]["exclude"].append(ex)

    plain_lines: list[str] = []
    if enable_topics:
        plain_lines.append(f"Enable topics: {', '.join(enable_topics)}")
    for nr in news_rules:
        mode = nr["delivery"]["mode"].upper()
        ovr = nr["importance"]["override"]
        kws = ", ".join(nr["match"]["include"])
        plain_lines.append(f"News rule '{nr['name']}' ({nr['topic_slug']}): {mode}, override={ovr}, keywords=[{kws}]")
    for nt in numeric_triggers:
        plain_lines.append(f"Price trigger '{nt['name']}': {nt['series_slug']} moves >= {nt['threshold_value']}% in {nt['window_minutes']}m")
    for dg in digests:
        plain_lines.append(f"Digest '{dg['name']}': daily at {dg['time_ist']} IST for {dg['topic_slug'] or 'all'}")
    if global_excludes:
        plain_lines.append(f"Ignore / exclude keywords everywhere: {', '.join(global_excludes)}")

    return {
        "source": "rule_based",
        "enable_topics": enable_topics,
        "news_rules": news_rules,
        "numeric_triggers": numeric_triggers,
        "digests": digests,
        "global_excludes": global_excludes,
        "plain_summary": "\n".join(plain_lines) or "No actionable rule parsed; please refine or use the guided rule editor.",
    }


def _extract_news_clause(
    clause: str,
    news_rules: list[dict[str, Any]],
    digests: list[dict[str, Any]],
    enable_topics: list[str],
) -> None:
    cl = clause.lower()
    is_digest = bool(re.search(r"\bdigest\b|\bsummary\b|\broundup\b", cl))
    is_immediate = bool(re.search(r"\bimmediately\b|\binstant\b|\bbreaking\b|\burgent\b|\bright away\b", cl))

    # Match topics
    matched_topics: list[str] = []
    for slug, kws in TOPIC_FALLBACK_KEYWORDS.items():
        if any(kw in cl for kw in kws) or slug.replace("-", " ") in cl:
            matched_topics.append(slug)
    if not matched_topics:
        matched_topics = ["business"]

    # Extract meaningful keywords from clause
    stopwords = {
        "tell", "me", "immediately", "if", "when", "give", "daily", "a", "an", "the",
        "of", "on", "in", "for", "to", "and", "or", "news", "digest", "changes",
        "change", "updates", "about", "alerts", "alert", "am", "pm", "at", "every",
    }
    words = [w for w in re.findall(r"[a-z0-9-]+", cl) if len(w) >= 3 and w not in stopwords and not w.isdigit()]
    entities = extract_entities(clause)
    ev_type = detect_event_type(clause)

    # Check phrases like 'repo rate'
    phrases: list[str] = []
    for ph in ("repo rate", "customs duty", "import duty", "interest rate", "gst council", "gold price", "celebrity gossip"):
        if ph in cl:
            phrases.append(ph)
    includes = list(dict.fromkeys(phrases + [e.lower() for e in entities] + words[:6]))[:8]

    for slug in matched_topics[:2]:
        if slug not in enable_topics:
            enable_topics.append(slug)

    primary_slug = matched_topics[0]
    time_ist = _parse_time_ist(cl) if is_digest else None
    if is_digest:
        digests.append(
            {
                "name": f"Daily {primary_slug} digest ({time_ist or '08:00'} IST)",
                "time_ist": time_ist or "08:00",
                "topic_slug": primary_slug,
                "channels": ["telegram"],
                "enabled": True,
            }
        )

    news_rules.append(
        {
            "name": f"NL: {clause[:42].strip()}",
            "topic_slug": primary_slug,
            "enabled": True,
            "match": {
                "include": includes,
                "exclude": [],
                "and_groups": [],
                "not_terms": [],
                "regex": "",
                "entities": entities,
                "event_types": [ev_type] if ev_type != "general" else [],
                "min_tier": 2,
                "min_confirmations": 1 if is_immediate else 2,
                "allow_developing": is_immediate,
            },
            "importance": {
                "keyword_weights": {k: 18 for k in includes[:3]},
                "override": "always_breaking" if is_immediate else "none",
            },
            "delivery": {
                "channels": ["telegram"],
                "mode": "digest" if is_digest else "instant",
                "cooldown_sec": 300,
                "daily_cap": 20,
                "format": "short",
                "show_score_tier": True,
            },
            "schedule": {"breaking_bypasses_quiet": True},
        }
    )


async def build_nl_proposal(
    repo: Repository,
    sentence: str,
    *,
    ai_cfg: dict[str, Any] | None = None,
    client: httpx.AsyncClient | None = None,
) -> dict[str, Any]:
    """Convert natural language into structured proposal, using AI if enabled with deterministic fallback."""
    cfg = ai_cfg or {}
    proposal: dict[str, Any] | None = None

    if cfg.get("ai_enabled") and client is not None:
        prompt = (
            "Convert the user's news-alert instruction into JSON with keys: "
            "enable_topics (list of category slugs from: gold-silver, stock-market, rbi-economy, budget-tax, "
            "forex-crude, crypto, business, india-politics, world-geopolitics, disasters-weather, govt-schemes, "
            "exams-education, tech-ai, cricket-sports), news_rules (list), numeric_triggers (list), "
            "digests (list), global_excludes (list of strings), plain_summary (string). "
            f"Return ONLY valid JSON.\n\nInstruction: {sentence}"
        )
        try:
            raw_json = ""
            if cfg.get("ai_provider") == "ollama":
                r = await client.post(
                    f"{cfg.get('ollama_base_url', 'http://localhost:11434').rstrip('/')}/api/generate",
                    json={"model": cfg.get("ollama_model", "llama3.2:3b"), "prompt": prompt, "stream": False},
                    timeout=20.0,
                )
                r.raise_for_status()
                raw_json = str(r.json().get("response", ""))
            elif cfg.get("gemini_api_key"):
                url = f"https://generativelanguage.googleapis.com/v1beta/models/{cfg.get('gemini_model', 'gemini-2.5-flash')}:generateContent"
                r = await client.post(
                    url,
                    headers={"Content-Type": "application/json", "X-goog-api-key": cfg["gemini_api_key"]},
                    json={"contents": [{"parts": [{"text": prompt}]}]},
                    timeout=12.0,
                )
                r.raise_for_status()
                cands = r.json().get("candidates", [])
                if cands:
                    raw_json = " ".join(p.get("text", "") for p in cands[0].get("content", {}).get("parts", []))
            m = re.search(r"\{.*\}", raw_json, re.DOTALL)
            if m:
                parsed = json.loads(m.group(0))
                if isinstance(parsed, dict) and "news_rules" in parsed:
                    parsed["source"] = f"ai_{cfg.get('ai_provider', 'gemini')}"
                    proposal = parsed
        except Exception:
            proposal = None

    if proposal is None:
        proposal = parse_nl_rules_deterministic(sentence)

    # Stage in pending_confirmations so NOTHING is saved without user confirmation!
    conf_id = repo.execute(
        """
        INSERT INTO pending_confirmations (user_id, kind, payload_json, plain_summary, status, created_at)
        VALUES (1, 'nl_rule', ?, ?, 'pending', ?)
        """,
        (json.dumps(proposal, ensure_ascii=False), proposal["plain_summary"], now_utc_iso()),
    )
    return {"confirmation_id": conf_id, "proposal": proposal}


def apply_pending_confirmation(repo: Repository, conf_id: int, *, actor: str = "admin") -> str:
    """Apply a confirmed NL/Teach/Interview proposal to the database."""
    row = repo.fetch_one("SELECT * FROM pending_confirmations WHERE id = ?", (conf_id,))
    if not row:
        raise ValueError("Confirmation request not found")
    if row["status"] != "pending":
        return f"Confirmation #{conf_id} was already {row['status']}."

    payload = json.loads(row["payload_json"])
    applied_parts: list[str] = []

    for slug in payload.get("enable_topics", []):
        cat = repo.get_category(slug=slug)
        if cat and not cat["enabled"]:
            repo.toggle_category(cat["id"], True, actor=actor)
            applied_parts.append(f"enabled {slug}")

    global_excludes: list[str] = payload.get("global_excludes", [])
    if global_excludes:
        for r in repo.list_rules():
            ex = list(r["match"].get("exclude") or [])
            changed = False
            for term in global_excludes:
                if term not in ex:
                    ex.append(term)
                    changed = True
            if changed:
                r["match"]["exclude"] = ex
                repo.upsert_rule(r, actor=actor)
        applied_parts.append(f"added excludes {global_excludes}")

    for nr in payload.get("news_rules", []):
        repo.upsert_rule(nr, actor=actor)
        applied_parts.append(f"rule '{nr['name']}'")

    for nt in payload.get("numeric_triggers", []):
        ns = repo.get_numeric_series(slug=nt["series_slug"])
        if ns:
            repo.upsert_numeric_trigger({**nt, "series_id": ns["id"]}, actor=actor)
            applied_parts.append(f"trigger '{nt['name']}'")

    for dg in payload.get("digests", []):
        repo.execute(
            """
            INSERT INTO digest_schedule (user_id, name, time_ist, topic_slug, channels_json, enabled)
            VALUES (1, ?, ?, ?, ?, ?)
            """,
            (
                dg["name"],
                dg["time_ist"],
                dg.get("topic_slug"),
                json.dumps(dg.get("channels", ["telegram"])),
                1 if dg.get("enabled", True) else 0,
            ),
        )
        applied_parts.append(f"digest '{dg['name']}'")

    if row["kind"] == "interview" and "profile_answers" in payload:
        repo.execute(
            """
            INSERT INTO user_profile (user_id, interview_completed, answers_json, summary_text, updated_at)
            VALUES (1, 1, ?, ?, ?)
            ON CONFLICT(user_id) DO UPDATE SET
                interview_completed = 1,
                answers_json = excluded.answers_json,
                summary_text = excluded.summary_text,
                updated_at = excluded.updated_at
            """,
            (json.dumps(payload["profile_answers"]), row["plain_summary"], now_utc_iso()),
        )

    if "budget" in payload:
        b = payload["budget"]
        if b.get("max_alerts_per_day"):
            repo.set_setting("max_alerts_per_day", int(b["max_alerts_per_day"]), actor=actor)

    with repo.tx() as conn:
        conn.execute("UPDATE pending_confirmations SET status = 'confirmed' WHERE id = ?", (conf_id,))
    repo.save_config_snapshot(f"Confirmed {row['kind']} #{conf_id}", actor=actor)
    return "Applied: " + (", ".join(applied_parts) or "profile updated")


def reject_pending_confirmation(repo: Repository, conf_id: int) -> None:
    with repo.tx() as conn:
        conn.execute("UPDATE pending_confirmations SET status = 'rejected' WHERE id = ?", (conf_id,))
