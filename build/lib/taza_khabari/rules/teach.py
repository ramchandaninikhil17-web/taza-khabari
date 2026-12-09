"""Teach-by-example: extract topic, entities, event type, and keywords from an example headline or URL."""

from __future__ import annotations

import json
import re
from typing import Any

from taza_khabari.config import now_utc_iso
from taza_khabari.db.repository import Repository
from taza_khabari.pipeline.classify import classify_article

_STOPWORDS = {
    "about", "after", "amid", "before", "between", "could", "during", "first",
    "from", "have", "india", "indian", "into", "more", "most", "news", "over",
    "says", "said", "that", "their", "there", "these", "this", "under", "what",
    "when", "where", "which", "while", "with", "would", "year", "years", "today",
}


def propose_rule_from_example(
    repo: Repository,
    *,
    example_text: str,
    want_more: bool = True,
) -> dict[str, Any]:
    """Analyze a pasted headline/URL/snippet and stage a confirmation rule proposal."""
    raw = (example_text or "").strip()
    # If URL pasted, convert slug words as helpful hint alongside text
    clean_for_tokens = re.sub(r"https?://[^/]+", " ", raw)
    clean_for_tokens = re.sub(r"[-_/?.=&]+", " ", clean_for_tokens)

    rules = repo.list_rules()
    topics, event_type, entities = classify_article(raw, clean_for_tokens, source_topics=[], rules=rules)
    primary_topic = topics[0] if topics else "business"

    tokens = [
        w
        for w in re.findall(r"[a-zA-Z0-9]{3,}", clean_for_tokens.lower())
        if w not in _STOPWORDS and not w.isdigit()
    ]
    keywords = list(dict.fromkeys([e.lower() for e in entities] + tokens))[:6]

    if want_more:
        proposal = {
            "source": "teach_by_example_want",
            "enable_topics": [primary_topic],
            "news_rules": [
                {
                    "name": f"Example Match ({primary_topic}): {', '.join(keywords[:3])}",
                    "topic_slug": primary_topic,
                    "enabled": True,
                    "match": {
                        "include": keywords,
                        "exclude": [],
                        "entities": entities,
                        "event_types": [event_type] if event_type != "general" else [],
                        "min_tier": 2,
                        "min_confirmations": 2,
                        "allow_developing": False,
                    },
                    "importance": {
                        "keyword_weights": {k: 12 for k in keywords[:3]},
                        "override": "none",
                    },
                    "delivery": {
                        "channels": ["telegram"],
                        "mode": "instant",
                        "cooldown_sec": 300,
                        "daily_cap": 20,
                        "format": "short",
                        "show_score_tier": True,
                    },
                    "schedule": {"breaking_bypasses_quiet": True},
                }
            ],
            "numeric_triggers": [],
            "digests": [],
            "global_excludes": [],
        }
        summary = (
            f"Teach-by-Example (WANT MORE):\n"
            f"• Detected Topic: {primary_topic} | Event: {event_type} | Entities: {', '.join(entities) or 'None'}\n"
            f"• Propose enabling topic '{primary_topic}' and matching keywords: {keywords}"
        )
    else:
        proposal = {
            "source": "teach_by_example_never",
            "enable_topics": [],
            "news_rules": [],
            "numeric_triggers": [],
            "digests": [],
            "global_excludes": keywords[:4],
        }
        summary = (
            f"Teach-by-Example (NEVER SEND):\n"
            f"• Detected Topic: {primary_topic} | Event: {event_type}\n"
            f"• Propose excluding keywords across rules: {keywords[:4]}"
        )

    proposal["plain_summary"] = summary
    conf_id = repo.execute(
        """
        INSERT INTO pending_confirmations (user_id, kind, payload_json, plain_summary, status, created_at)
        VALUES (1, 'teach_example', ?, ?, 'pending', ?)
        """,
        (json.dumps(proposal, ensure_ascii=False), summary, now_utc_iso()),
    )
    return {"confirmation_id": conf_id, "proposal": proposal}
