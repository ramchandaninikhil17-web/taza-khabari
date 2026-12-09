"""7-day dry-run / backtest simulator against stored historical articles & clusters."""

from __future__ import annotations

import json
from datetime import timedelta
from typing import Any

from taza_khabari.config import now_utc
from taza_khabari.db.repository import Repository
from taza_khabari.pipeline.dedupe import compute_cluster_source_counts
from taza_khabari.pipeline.router import evaluate_routing
from taza_khabari.pipeline.score import score_cluster
from taza_khabari.pipeline.verify import verify_cluster


def run_backtest(
    repo: Repository,
    *,
    days: int = 7,
    candidate_rules: list[dict[str, Any]] | None = None,
    enable_topics: list[str] | None = None,
) -> dict[str, Any]:
    """Simulate what would have been alerted over the last N days without modifying DB."""
    cutoff = (now_utc() - timedelta(days=days)).isoformat()
    clusters = repo.fetch_all(
        "SELECT * FROM clusters WHERE updated_at >= ? ORDER BY updated_at DESC LIMIT 300",
        (cutoff,),
    )
    cats = repo.list_categories()
    cats_by_slug = {c["slug"]: dict(c) for c in cats}
    for slug in enable_topics or []:
        if slug in cats_by_slug:
            cats_by_slug[slug]["enabled"] = 1

    rules = candidate_rules if candidate_rules is not None else repo.list_rules()
    fb_weights = repo.list_feedback_weights()
    sources_by_id = {s["id"]: s for s in repo.list_sources()}
    settings_map = {
        "timezone": repo.get_setting("timezone", "Asia/Kolkata"),
        "tier2_confirmations_required": repo.get_setting("tier2_confirmations_required", 2),
        "max_alerts_per_hour": repo.get_setting("max_alerts_per_hour", 10),
        "max_alerts_per_day": repo.get_setting("max_alerts_per_day", 40),
        "global_mute_until": None,
        "scoring_weights": repo.get_setting("scoring_weights", {}),
        "alert_thresholds": repo.get_setting("alert_thresholds", {}),
    }

    would_send: list[dict[str, Any]] = []
    suppressed: list[dict[str, Any]] = []

    for cl in clusters:
        arts = repo.get_cluster_articles(int(cl["id"]))
        if not arts:
            continue
        for a in arts:
            a["entities"] = json.loads(a["entities_json"] or "[]")
        counts = compute_cluster_source_counts(arts)
        topic_slug = cl.get("topic_slug") or ""
        ver_status, ver_reason = verify_cluster(
            articles=arts,
            counts=counts,
            topic_slug=topic_slug,
            tier2_required=int(settings_map["tier2_confirmations_required"]),
        )
        topic_rule = next((r for r in rules if r.get("enabled") and r.get("topic_slug") == topic_slug), None)
        entities = sorted({e for a in arts for e in a["entities"]})
        score, alert_level, _ = score_cluster(
            articles=arts,
            counts=counts,
            topic_slug=topic_slug,
            event_type=cl.get("event_type", "general"),
            entities=entities,
            rule=topic_rule,
            feedback_weights=fb_weights,
            scoring_weights=settings_map["scoring_weights"],
            alert_thresholds=settings_map["alert_thresholds"],
            sources_by_id=sources_by_id,
        )
        sim_cl = {
            **cl,
            "verification_status": ver_status,
            "tier1_count": counts["tier1_count"],
            "tier2_count": counts["tier2_count"],
            "tier3_count": counts["tier3_count"],
            "importance_score": score,
            "alert_level": alert_level,
            "update_count": 0,
        }
        decision = evaluate_routing(
            repo,
            cluster=sim_cl,
            articles=arts,
            categories_by_slug=cats_by_slug,
            rules=rules,
            settings_map=settings_map,
            dry_run=True,
        )
        item = {
            "cluster_id": cl["id"],
            "headline": cl["headline"],
            "topic_slug": topic_slug,
            "verification": ver_status,
            "score": score,
            "alert_level": alert_level,
            "status": decision.status,
            "reason": "; ".join(decision.reasons or [ver_reason]),
            "updated_at": cl["updated_at"],
        }
        if decision.should_alert:
            would_send.append(item)
        else:
            suppressed.append(item)

    return {
        "days": days,
        "total_clusters_checked": len(clusters),
        "would_send_count": len(would_send),
        "suppressed_count": len(suppressed),
        "would_send": would_send[:50],
        "suppressed": suppressed[:30],
    }
