"""Explainable 0-100 importance scoring with rule weights and transparent feedback deltas."""

from __future__ import annotations

from typing import Any

from taza_khabari.config import now_utc, parse_iso

HIGH_IMPACT_EVENTS = {"rate_decision", "duty_tax_change", "disaster_alert", "war_ceasefire"}
MEDIUM_IMPACT_EVENTS = {"price_spike", "price_crash", "policy_announcement", "election_result", "regulation", "merger_ipo"}

DEFAULT_WEIGHTS = {
    "tier1_base": 48,
    "tier2_base": 28,
    "tier3_base": 10,
    "per_confirmation": 14,
    "event_bonus_high": 20,
    "event_bonus_medium": 10,
    "recency_max": 12,
    "keyword_match": 8,
}

DEFAULT_THRESHOLDS = {"breaking": 75, "important": 50, "normal": 30}


def score_cluster(
    *,
    articles: list[dict[str, Any]],
    counts: dict[str, Any],
    topic_slug: str,
    event_type: str,
    entities: list[str],
    rule: dict[str, Any] | None,
    feedback_weights: list[dict[str, Any]],
    scoring_weights: dict[str, Any] | None = None,
    alert_thresholds: dict[str, Any] | None = None,
    sources_by_id: dict[int, dict[str, Any]] | None = None,
) -> tuple[int, str, dict[str, Any]]:
    """Compute (importance_score, alert_level, breakdown_dict)."""
    w = {**DEFAULT_WEIGHTS, **(scoring_weights or {})}
    th = {**DEFAULT_THRESHOLDS, **(alert_thresholds or {})}

    t1 = int(counts.get("tier1_count", 0))
    t2 = int(counts.get("tier2_count", 0))
    t3 = int(counts.get("tier3_count", 0))

    # 1. Source tier & trust weight
    best_trust = 75
    if articles and sources_by_id:
        trusts = [
            int(sources_by_id[a["source_id"]]["trust_weight"])
            for a in articles
            if a.get("source_id") in sources_by_id
        ]
        if trusts:
            best_trust = max(trusts)
    trust_factor = max(0.4, min(1.2, best_trust / 85.0))
    if t1 > 0:
        base_tier_score = round(w["tier1_base"] * trust_factor)
    elif t2 > 0:
        base_tier_score = round(w["tier2_base"] * trust_factor)
    else:
        base_tier_score = round(w["tier3_base"] * (best_trust / 50.0))

    # 2. Independent confirmations bonus
    total_indep = t1 + t2
    confirm_bonus = max(0, total_indep - 1) * int(w["per_confirmation"])

    # 3. Event type bonus (plus rule custom event_weights)
    if event_type in HIGH_IMPACT_EVENTS:
        event_bonus = int(w["event_bonus_high"])
    elif event_type in MEDIUM_IMPACT_EVENTS:
        event_bonus = int(w["event_bonus_medium"])
    else:
        event_bonus = 0

    imp_cfg = (rule or {}).get("importance", {})
    rule_ev_weights: dict[str, float] = imp_cfg.get("event_weights", {})
    if event_type in rule_ev_weights:
        event_bonus = max(event_bonus, int(rule_ev_weights[event_type]))

    # 4. Keyword & source weights from rule
    full_text = " ".join(f"{a.get('title', '')} {a.get('summary', '')}" for a in articles).lower()
    kw_bonus = 0
    matched_kws: list[str] = []
    for kw, kw_w in (imp_cfg.get("keyword_weights") or {}).items():
        if kw and kw.lower() in full_text:
            kw_bonus += int(kw_w)
            matched_kws.append(kw)
    if not matched_kws and rule:
        includes = (rule.get("match") or {}).get("include", [])
        if any(inc.lower() in full_text for inc in includes if inc):
            kw_bonus += int(w["keyword_match"])

    rule_src_bonus = 0
    src_weights = imp_cfg.get("source_weights") or {}
    for a in articles:
        sname = (a.get("source_name") or "").lower()
        sdom = (a.get("source_domain") or "").lower()
        for k, v in src_weights.items():
            if k.lower() in (sname, sdom):
                rule_src_bonus = max(rule_src_bonus, int(v))

    # 5. Recency bonus
    now = now_utc()
    newest_dt = None
    for a in articles:
        dt = parse_iso(a.get("published_at"))
        if dt and (newest_dt is None or dt > newest_dt):
            newest_dt = dt
    recency_bonus = 0
    if newest_dt:
        age_hours = max(0.0, (now - newest_dt).total_seconds() / 3600.0)
        if age_hours < 12.0:
            recency_bonus = round(int(w["recency_max"]) * (1.0 - age_hours / 12.0))

    # 6. Transparent user feedback deltas
    fb_delta = 0.0
    fb_applied: list[str] = []
    source_names = {a.get("source_name", "").lower() for a in articles}
    ent_lower = {e.lower() for e in entities}
    for fw in feedback_weights:
        dim, key, delta = fw["dimension"], fw["key"].lower(), float(fw["weight_delta"])
        if abs(delta) < 0.01:
            continue
        if dim == "topic" and key == topic_slug:
            fb_delta += delta
            fb_applied.append(f"topic:{key}({delta:+.1f})")
        elif dim == "source" and key in source_names:
            fb_delta += delta
            fb_applied.append(f"source:{key}({delta:+.1f})")
        elif dim == "keyword" and key in full_text:
            fb_delta += delta
            fb_applied.append(f"kw:{key}({delta:+.1f})")
        elif dim == "entity" and key in ent_lower:
            fb_delta += delta
            fb_applied.append(f"entity:{key}({delta:+.1f})")

    raw_total = (
        base_tier_score
        + confirm_bonus
        + event_bonus
        + kw_bonus
        + rule_src_bonus
        + recency_bonus
        + round(fb_delta)
    )
    score = max(0, min(100, raw_total))

    override = imp_cfg.get("override", "none")
    if override == "always_breaking":
        score = max(score, int(th["breaking"]))
        alert_level = "breaking"
    elif override == "never_alert":
        alert_level = "none"
    elif score >= int(th["breaking"]):
        alert_level = "breaking"
    elif score >= int(th["important"]):
        alert_level = "important"
    elif score >= int(th["normal"]):
        alert_level = "normal"
    else:
        alert_level = "none"

    # Tier 3 only stories never reach alert_level above 'none' for pushing
    if t1 == 0 and t2 == 0 and t3 > 0:
        alert_level = "none"

    breakdown = {
        "source_tier_trust": base_tier_score,
        "confirmations_bonus": confirm_bonus,
        "event_bonus": event_bonus,
        "keyword_bonus": kw_bonus,
        "matched_keywords": matched_kws,
        "rule_source_bonus": rule_src_bonus,
        "recency_bonus": recency_bonus,
        "feedback_delta": round(fb_delta, 1),
        "feedback_applied": fb_applied,
        "override": override,
        "total": score,
        "alert_level": alert_level,
    }
    return score, alert_level, breakdown
