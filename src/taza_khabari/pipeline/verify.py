"""Strict Accuracy Contract verification for news clusters."""

from __future__ import annotations

from typing import Any

SENSITIVE_TOPICS = {"india-politics", "world-geopolitics"}


def verify_cluster(
    *,
    articles: list[dict[str, Any]],
    counts: dict[str, Any],
    topic_slug: str,
    tier2_required: int = 2,
) -> tuple[str, str]:
    """Return (verification_status, reason) enforcing Accuracy Contract rules."""
    t1 = int(counts.get("tier1_count", 0))
    t2 = int(counts.get("tier2_count", 0))
    t3 = int(counts.get("tier3_count", 0))

    has_opinion_only = bool(articles) and all(bool(a.get("is_opinion")) for a in articles)
    has_rumour_only = bool(articles) and all(bool(a.get("is_rumour")) for a in articles)

    if has_rumour_only:
        return "unverified", "Flagged as rumour/unconfirmed gossip; never pushed"
    if has_opinion_only and t1 == 0:
        return "unverified", "Opinion/editorial piece excluded from alerts"

    non_op_articles = [a for a in articles if not a.get("is_opinion") and not a.get("is_rumour")]
    if not non_op_articles:
        return "unverified", "No non-opinion/non-rumour reporting source"

    if t1 >= 1:
        return "confirmed", f"Confirmed by {t1} Tier-1 official source(s)"

    if topic_slug in SENSITIVE_TOPICS:
        # Politics & controversial topics require cross-outlet confirmation (>= max(2, tier2_required))
        needed = max(2, tier2_required)
        if t2 >= needed:
            return "confirmed", f"Cross-confirmed by {t2} independent Tier-2 outlets"
        if t2 == 1:
            return "unverified", "Politics/geopolitics requires multi-outlet confirmation (only 1 outlet so far)"
        return "unverified", f"Tier-3 discovery only ({t3} source); never alerted alone"

    if t2 >= tier2_required:
        return "confirmed", f"Confirmed by {t2} independent Tier-2 domains"

    if t2 == 1:
        return "developing", "Single Tier-2 domain (Developing story; awaits 2nd independent confirmation)"

    return "unverified", f"Tier-3 discovery only ({t3} source); stored & searchable, never alerted"
