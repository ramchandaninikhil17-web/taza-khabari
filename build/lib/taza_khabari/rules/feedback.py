"""Transparent, reversible feedback learning ('What I learned')."""

from __future__ import annotations

import json
from typing import Any

from taza_khabari.config import now_utc_iso
from taza_khabari.db.repository import Repository


def record_feedback_action(
    repo: Repository,
    *,
    alert_id: int,
    action: str,
    new_topic_slug: str | None = None,
) -> str:
    """Apply transparent weight deltas for user alert feedback and log for undo."""
    alert = repo.get_alert(alert_id)
    if not alert:
        return "Alert not found"

    exp = alert.get("explanation", {})
    topic_slug = alert.get("topic_slug") or ""
    sources: list[str] = exp.get("sources", [])
    bd = exp.get("score_breakdown", {})
    kws: list[str] = bd.get("matched_keywords", [])
    applied_changes: list[dict[str, Any]] = []

    if action in ("thumbs_up", "more_like"):
        delta = 4.0 if action == "thumbs_up" else 6.0
        if topic_slug:
            repo.adjust_feedback_weight(
                dimension="topic", key=topic_slug, delta=delta, positive=True, alert_id=alert_id, reason=action
            )
            applied_changes.append({"dimension": "topic", "key": topic_slug, "delta": delta})
        for kw in kws[:3]:
            repo.adjust_feedback_weight(
                dimension="keyword", key=kw, delta=delta * 0.5, positive=True, alert_id=alert_id, reason=action
            )
            applied_changes.append({"dimension": "keyword", "key": kw, "delta": delta * 0.5})
        for src in sources[:2]:
            repo.adjust_feedback_weight(
                dimension="source", key=src, delta=2.0, positive=True, alert_id=alert_id, reason=action
            )
            applied_changes.append({"dimension": "source", "key": src, "delta": 2.0})

    elif action in ("thumbs_down", "less_like"):
        delta = -4.0 if action == "thumbs_down" else -6.0
        if topic_slug:
            repo.adjust_feedback_weight(
                dimension="topic", key=topic_slug, delta=delta, positive=False, alert_id=alert_id, reason=action
            )
            applied_changes.append({"dimension": "topic", "key": topic_slug, "delta": delta})
        for kw in kws[:3]:
            repo.adjust_feedback_weight(
                dimension="keyword", key=kw, delta=delta * 0.5, positive=False, alert_id=alert_id, reason=action
            )
            applied_changes.append({"dimension": "keyword", "key": kw, "delta": delta * 0.5})

    elif action == "mute_source":
        for src in sources:
            repo.adjust_feedback_weight(
                dimension="source", key=src, delta=-15.0, positive=False, alert_id=alert_id, reason="mute_source"
            )
            applied_changes.append({"dimension": "source", "key": src, "delta": -15.0})
        # Also add source to topic rule's block_sources
        blocked_rules: list[int] = []
        for r in repo.list_rules():
            if r.get("topic_slug") == topic_slug:
                blk = list(r["match"].get("block_sources") or [])
                for src in sources:
                    if src not in blk:
                        blk.append(src)
                r["match"]["block_sources"] = blk
                repo.upsert_rule(r, actor="feedback:mute_source")
                blocked_rules.append(int(r["id"]))
        applied_changes.append({"blocked_sources": sources, "rule_ids": blocked_rules})

    elif action == "wrong_category":
        if topic_slug:
            repo.adjust_feedback_weight(
                dimension="topic", key=topic_slug, delta=-3.0, positive=False, alert_id=alert_id, reason="wrong_category"
            )
            applied_changes.append({"dimension": "topic", "key": topic_slug, "delta": -3.0})
        if new_topic_slug:
            repo.adjust_feedback_weight(
                dimension="topic", key=new_topic_slug, delta=3.0, positive=True, alert_id=alert_id, reason="wrong_category_relabel"
            )
            applied_changes.append({"dimension": "topic", "key": new_topic_slug, "delta": 3.0})

    repo.execute(
        """
        INSERT INTO feedback_events (user_id, alert_id, cluster_id, action, details_json, reverted, created_at)
        VALUES (1, ?, ?, ?, ?, 0, ?)
        """,
        (alert_id, alert.get("cluster_id"), action, json.dumps(applied_changes), now_utc_iso()),
    )
    return f"Feedback '{action}' recorded (visible & reversible in Control Center)."


def revert_feedback_event(repo: Repository, event_id: int, actor: str = "admin") -> bool:
    """Undo a previously recorded feedback learning event cleanly."""
    ev = repo.fetch_one("SELECT * FROM feedback_events WHERE id = ?", (event_id,))
    if not ev or ev["reverted"]:
        return False
    changes = json.loads(ev["details_json"] or "[]")
    for ch in changes:
        if "dimension" in ch:
            repo.adjust_feedback_weight(
                dimension=ch["dimension"],
                key=ch["key"],
                delta=-float(ch["delta"]),
                positive=float(ch["delta"]) < 0,
                alert_id=ev.get("alert_id"),
                reason=f"Reverted event #{event_id}",
            )
        elif "blocked_sources" in ch:
            for rid in ch.get("rule_ids", []):
                r = repo.get_rule(int(rid))
                if r:
                    blk = [s for s in (r["match"].get("block_sources") or []) if s not in ch["blocked_sources"]]
                    r["match"]["block_sources"] = blk
                    repo.upsert_rule(r, actor=actor)
    with repo.tx() as conn:
        conn.execute("UPDATE feedback_events SET reverted = 1 WHERE id = ?", (event_id,))
    repo.record_audit(actor, "revert_feedback", "feedback_event", str(event_id), ev, {"reverted": True})
    return True
