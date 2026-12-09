"""Deduplication, wire-syndication deduplication, and story clustering."""

from __future__ import annotations

import re
from typing import Any

from rapidfuzz import fuzz

from taza_khabari.db.repository import Repository


def _norm_title_for_match(title: str) -> str:
    cleaned = re.sub(r"\([^)]*\)", " ", title.lower())
    cleaned = re.sub(r"[^a-z0-9\u0900-\u097f\s]", " ", cleaned)
    return re.sub(r"\s+", " ", cleaned).strip()


def find_matching_cluster(
    repo: Repository,
    *,
    title: str,
    topic_slug: str,
    window_hours: int = 24,
    threshold: float = 76.0,
) -> dict[str, Any] | None:
    """Find an existing recent cluster matching this story via fuzzy title similarity."""
    clusters = repo.list_recent_clusters(hours=window_hours, limit=250)
    norm_new = _norm_title_for_match(title)
    if not norm_new:
        return None

    best_cluster: dict[str, Any] | None = None
    best_score = 0.0

    for c in clusters:
        # Match within same topic when both have topics, or across all if either is untagged
        if topic_slug and c["topic_slug"] and c["topic_slug"] != topic_slug:
            continue
        norm_c = _norm_title_for_match(c["headline"])
        score = max(
            fuzz.token_set_ratio(norm_new, norm_c),
            fuzz.ratio(norm_new, norm_c),
        )
        # Require meaningful shared token overlap so short generic headlines don't falsely merge
        words_new = {w for w in norm_new.split() if len(w) >= 4}
        words_c = {w for w in norm_c.split() if len(w) >= 4}
        shared = len(words_new & words_c)
        if score >= threshold and shared >= 2 and score > best_score:
            best_score = score
            best_cluster = c

    return best_cluster


def compute_cluster_source_counts(articles: list[dict[str, Any]]) -> dict[str, Any]:
    """Compute independent Tier 1 / Tier 2 / Tier 3 counts, counting wire syndication once."""
    tier1_domains: set[str] = set()
    tier2_independent_keys: set[str] = set()
    tier3_domains: set[str] = set()
    all_domains: list[str] = []
    wire_sources: list[str] = []

    for art in articles:
        tier = int(art["source_tier"])
        domain = (art.get("source_domain") or art.get("source_name") or "").lower()
        wire = (art.get("wire_origin") or "").upper().strip()
        if domain and domain not in all_domains:
            all_domains.append(domain)
        if wire and wire not in wire_sources:
            wire_sources.append(wire)

        if tier == 1:
            tier1_domains.add(domain or art["source_name"])
        elif tier == 2:
            # Syndicated copies of one wire (e.g. PTI or Reuters) count ONCE across Tier 2 outlets
            indep_key = f"wire:{wire}" if wire else f"dom:{domain or art['source_name']}"
            tier2_independent_keys.add(indep_key)
        else:
            tier3_domains.add(domain or art["source_name"])

    return {
        "tier1_count": len(tier1_domains),
        "tier2_count": len(tier2_independent_keys),
        "tier3_count": len(tier3_domains),
        "source_domains": all_domains,
        "wire_sources": wire_sources,
    }


def cluster_article(
    repo: Repository,
    *,
    article_id: int,
    title: str,
    topic_slug: str,
    event_type: str,
    window_hours: int = 24,
) -> tuple[int, list[dict[str, Any]], dict[str, Any]]:
    """Attach article to existing or newly created cluster and compute source diversity."""
    existing = find_matching_cluster(
        repo,
        title=title,
        topic_slug=topic_slug,
        window_hours=window_hours,
    )
    if existing:
        cluster_id = int(existing["id"])
        with repo.tx() as conn:
            conn.execute("UPDATE articles SET cluster_id = ? WHERE id = ?", (cluster_id, article_id))
        articles = repo.get_cluster_articles(cluster_id)
        counts = compute_cluster_source_counts(articles)
        return cluster_id, articles, counts

    article = repo.fetch_one("SELECT * FROM articles WHERE id = ?", (article_id,))
    articles = [article] if article else []
    counts = compute_cluster_source_counts(articles)
    cluster_id = repo.create_cluster(
        {
            "representative_article_id": article_id,
            "headline": title,
            "topic_slug": topic_slug,
            "event_type": event_type,
            "verification_status": "unverified",
            "source_domains": counts["source_domains"],
            "wire_sources": counts["wire_sources"],
            "tier1_count": counts["tier1_count"],
            "tier2_count": counts["tier2_count"],
            "tier3_count": counts["tier3_count"],
            "importance_score": 0,
            "alert_level": "none",
        }
    )
    with repo.tx() as conn:
        conn.execute("UPDATE articles SET cluster_id = ? WHERE id = ?", (cluster_id, article_id))
    articles = repo.get_cluster_articles(cluster_id)
    return cluster_id, articles, counts
