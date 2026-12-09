"""Alert routing, quiet hours, snooze, cooldown, and budget control."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from typing import Any
from zoneinfo import ZoneInfo

from taza_khabari.config import now_utc, parse_iso
from taza_khabari.db.repository import Repository
from taza_khabari.pipeline.classify import match_rule_logic


@dataclass
class RouteDecision:
    """Outcome of rule and budget evaluation for a cluster."""

    should_alert: bool
    status: str  # pending | digest_queued | suppressed
    matched_rule: dict[str, Any] | None = None
    channels: list[str] = field(default_factory=lambda: ["telegram"])
    alert_level: str = "none"
    update_seq: int = 1
    reasons: list[str] = field(default_factory=list)


def _in_quiet_hours(schedule_cfg: dict[str, Any], now_dt: datetime, tz_name: str) -> bool:
    q_start = (schedule_cfg.get("quiet_start") or "").strip()
    q_end = (schedule_cfg.get("quiet_end") or "").strip()
    if not q_start or not q_end:
        return False
    local_now = now_dt.astimezone(ZoneInfo(tz_name))
    q_days: list[str] = schedule_cfg.get("quiet_days", [])
    if q_days:
        day_abbr = local_now.strftime("%a").lower()[:3]
        if day_abbr not in {d.lower()[:3] for d in q_days}:
            return False
    try:
        sh, sm = map(int, q_start.split(":"))
        eh, em = map(int, q_end.split(":"))
    except ValueError:
        return False
    cur_min = local_now.hour * 60 + local_now.minute
    start_min = sh * 60 + sm
    end_min = eh * 60 + em
    if start_min <= end_min:
        return start_min <= cur_min < end_min
    # Overnight window e.g. 23:00 -> 07:00
    return cur_min >= start_min or cur_min < end_min


def evaluate_routing(
    repo: Repository | None,
    *,
    cluster: dict[str, Any],
    articles: list[dict[str, Any]],
    categories_by_slug: dict[str, dict[str, Any]],
    rules: list[dict[str, Any]],
    settings_map: dict[str, Any],
    dry_run: bool = False,
) -> RouteDecision:
    """Determine whether and how a cluster should be routed or suppressed."""
    reasons: list[str] = []
    topic_slug = cluster.get("topic_slug") or ""
    verification = cluster.get("verification_status", "unverified")
    alert_level = cluster.get("alert_level", "none")

    # 1. Verification gate (Accuracy Contract)
    if verification == "unverified":
        return RouteDecision(
            False,
            "suppressed",
            alert_level=alert_level,
            reasons=["Story is unverified (Tier 3 only, rumour/opinion, or unconfirmed sensitive topic); stored only."],
        )

    # 2. Category enabled gate
    cat = categories_by_slug.get(topic_slug)
    if not cat:
        return RouteDecision(False, "suppressed", alert_level=alert_level, reasons=[f"No category matched ({topic_slug or 'none'})."])
    if not cat.get("enabled"):
        return RouteDecision(
            False,
            "suppressed",
            alert_level=alert_level,
            reasons=[f"Category '{cat['name']}' is currently switched OFF in Control Center."],
        )

    # 3. Alert level threshold gate
    if alert_level == "none":
        return RouteDecision(
            False,
            "suppressed",
            alert_level=alert_level,
            reasons=[f"Importance score ({cluster.get('importance_score', 0)}) is below normal alert threshold or marked never_alert."],
        )

    # 3b. Global exclude keywords, event-type filter, & verification strictness
    full_text = " ".join(f"{a.get('title', '')} {a.get('summary', '')}" for a in articles)
    full_lower = full_text.lower()
    global_excludes = [str(k).strip().lower() for k in (settings_map.get("global_exclude_keywords") or []) if str(k).strip()]
    for gx in global_excludes:
        if gx in full_lower:
            return RouteDecision(
                False,
                "suppressed",
                alert_level=alert_level,
                reasons=[f"Matched global exclude keyword '{gx}'."],
            )

    allowed_ev_types = [str(e).strip() for e in (settings_map.get("allowed_event_types") or []) if str(e).strip()]
    ev_type = cluster.get("event_type", "general")
    if allowed_ev_types and ev_type not in allowed_ev_types:
        return RouteDecision(
            False,
            "suppressed",
            alert_level=alert_level,
            reasons=[f"Event type '{ev_type}' is excluded by your active alert-type filter."],
        )

    ver_mode = str(settings_map.get("verification_mode") or (settings_map.get("telegram_config") or {}).get("verification_mode") or "confirmed_and_developing")
    if ver_mode == "confirmed_only" and verification == "developing":
        return RouteDecision(
            False,
            "suppressed",
            alert_level=alert_level,
            reasons=["Verification mode is set to 'Confirmed Only'; single Tier-2 developing story held."],
        )

    # 4. Find matching rule for this topic
    topic_rules = [r for r in rules if r.get("enabled") and r.get("topic_slug") == topic_slug]
    matched_rule: dict[str, Any] | None = None
    entities = []
    for a in articles:
        if isinstance(a.get("entities"), list):
            entities.extend(a["entities"])

    if not topic_rules:
        # Category is switched ON without custom sub-rules -> use safe category defaults
        matched_rule = {
            "name": f"Default ({cat['name']})",
            "topic_slug": topic_slug,
            "match": {"min_tier": 2, "min_confirmations": 2, "allow_developing": False},
            "delivery": {"channels": ["telegram"], "mode": "instant", "cooldown_sec": 300, "daily_cap": 20},
            "schedule": {"breaking_bypasses_quiet": True},
        }
    else:
        for r in topic_rules:
            m_cfg = r.get("match", {})
            if match_rule_logic(full_text, m_cfg, entities=entities, event_type=cluster.get("event_type", "general")):
                matched_rule = r
                break
        if matched_rule is None:
            # Rule exists for topic but text did not pass include/exclude/AND/NOT/regex filters
            return RouteDecision(
                False,
                "suppressed",
                alert_level=alert_level,
                reasons=[f"Did not match active rule filters for '{cat['name']}' (check include/exclude/regex rules)."],
            )

    m_cfg = matched_rule.get("match", {})
    deliv_cfg = matched_rule.get("delivery", {})
    sched_cfg = matched_rule.get("schedule", {})
    channels = list(deliv_cfg.get("channels") or ["telegram"])

    # 4b. Exact alert-level filter (per-rule and global Telegram filter)
    rule_levels = deliv_cfg.get("alert_levels")
    if isinstance(rule_levels, list) and rule_levels and alert_level not in rule_levels:
        return RouteDecision(
            False,
            "suppressed",
            matched_rule=matched_rule,
            alert_level=alert_level,
            reasons=[f"Rule '{matched_rule.get('name', topic_slug)}' only allows alert types: {', '.join(rule_levels)}."],
        )
    tg_cfg = settings_map.get("telegram_config") or {}
    tg_levels = tg_cfg.get("alert_levels")
    if "telegram" in channels and isinstance(tg_levels, list) and tg_levels and alert_level not in tg_levels:
        channels = [c for c in channels if c != "telegram"]
        if not channels:
            return RouteDecision(
                False,
                "suppressed",
                matched_rule=matched_rule,
                alert_level=alert_level,
                reasons=[f"Telegram alert type '{alert_level}' is unchecked in your Telegram Studio filter."],
            )

    # 5. Source allow/block & tier & developing checks
    allow_srcs = {s.lower() for s in m_cfg.get("allow_sources", []) if s}
    block_srcs = {s.lower() for s in m_cfg.get("block_sources", []) if s}
    src_names = {a.get("source_name", "").lower() for a in articles}
    src_domains = {a.get("source_domain", "").lower() for a in articles}
    if block_srcs and ((src_names | src_domains) & block_srcs):
        return RouteDecision(False, "suppressed", matched_rule=matched_rule, alert_level=alert_level, reasons=["Source is on topic block-list."])
    if allow_srcs and not ((src_names | src_domains) & allow_srcs):
        return RouteDecision(False, "suppressed", matched_rule=matched_rule, alert_level=alert_level, reasons=["No article from topic allow-listed sources."])

    min_tier = int(m_cfg.get("min_tier", 2))
    best_tier = min(int(a.get("source_tier", 3)) for a in articles) if articles else 3
    if best_tier > min_tier:
        return RouteDecision(
            False,
            "suppressed",
            matched_rule=matched_rule,
            alert_level=alert_level,
            reasons=[f"Best source tier ({best_tier}) does not meet rule minimum Tier {min_tier}."],
        )

    if verification == "developing" and not m_cfg.get("allow_developing", False):
        return RouteDecision(
            False,
            "suppressed",
            matched_rule=matched_rule,
            alert_level=alert_level,
            reasons=["Single Tier-2 developing story; rule requires confirmed status."],
        )

    min_conf = int(m_cfg.get("min_confirmations", 1))
    total_indep = int(cluster.get("tier1_count", 0)) + int(cluster.get("tier2_count", 0))
    if cluster.get("tier1_count", 0) == 0 and total_indep < min_conf:
        return RouteDecision(
            False,
            "suppressed",
            matched_rule=matched_rule,
            alert_level=alert_level,
            reasons=[f"Only {total_indep} independent confirmation(s); rule requires {min_conf}."],
        )

    # 6. Smart batching / update count check
    existing_updates = int(cluster.get("update_count", 0))
    if existing_updates >= 3:
        return RouteDecision(
            False,
            "suppressed",
            matched_rule=matched_rule,
            alert_level=alert_level,
            reasons=["Cluster already sent initial alert + 2 updates (smart batch cap reached)."],
        )
    update_seq = existing_updates + 1

    # 7. Snooze / Global mute / Quiet hours
    now = now_utc()
    global_mute = parse_iso(settings_map.get("global_mute_until"))
    if global_mute and global_mute > now and alert_level != "breaking":
        return RouteDecision(False, "digest_queued", matched_rule=matched_rule, channels=channels, alert_level=alert_level, reasons=["Global mute active; queued for digest."])

    rule_snooze = parse_iso(matched_rule.get("snoozed_until"))
    if rule_snooze and rule_snooze > now and alert_level != "breaking":
        return RouteDecision(False, "digest_queued", matched_rule=matched_rule, channels=channels, alert_level=alert_level, reasons=["Topic rule snoozed; queued for digest."])

    tz_name = str(settings_map.get("timezone", "Asia/Kolkata"))
    if _in_quiet_hours(sched_cfg, now, tz_name):
        bypass = bool(sched_cfg.get("breaking_bypasses_quiet", True))
        if not (alert_level == "breaking" and bypass):
            return RouteDecision(False, "digest_queued", matched_rule=matched_rule, channels=channels, alert_level=alert_level, reasons=["Inside topic quiet hours; queued for digest."])

    # 8. Digest mode vs Instant + Cooldown + Budget (skipped state mutation on dry_run)
    if deliv_cfg.get("mode") == "digest" and alert_level != "breaking":
        reasons.append(f"Rule '{matched_rule['name']}' routes non-BREAKING alerts to scheduled digest.")
        return RouteDecision(True, "digest_queued", matched_rule=matched_rule, channels=channels, alert_level=alert_level, update_seq=update_seq, reasons=reasons)

    if repo is not None and not dry_run:
        cooldown_sec = int(deliv_cfg.get("cooldown_sec", 300))
        last_alerted = parse_iso(cluster.get("last_alerted_at"))
        upgraded_to_confirmed = (
            cluster.get("_prev_verification") == "developing" and verification == "confirmed"
        )
        if last_alerted and (now - last_alerted).total_seconds() < cooldown_sec and not upgraded_to_confirmed:
            return RouteDecision(False, "suppressed", matched_rule=matched_rule, alert_level=alert_level, reasons=["Cluster smart-batch cooldown active (no immediate duplicate update)."])

        daily_cap = int(deliv_cfg.get("daily_cap", 20))
        if repo.count_sent_alerts(hours=24, topic_slug=topic_slug) >= daily_cap and alert_level != "breaking":
            return RouteDecision(True, "digest_queued", matched_rule=matched_rule, channels=channels, alert_level=alert_level, update_seq=update_seq, reasons=[f"Topic daily cap ({daily_cap}) reached; overflow queued to digest."])

        max_hr = int(settings_map.get("max_alerts_per_hour", 10))
        max_day = int(settings_map.get("max_alerts_per_day", 40))
        if alert_level != "breaking":
            if repo.count_sent_alerts(hours=1) >= max_hr:
                return RouteDecision(True, "digest_queued", matched_rule=matched_rule, channels=channels, alert_level=alert_level, update_seq=update_seq, reasons=[f"Global hourly alert budget ({max_hr}/hr) reached; overflow queued to digest."])
            if repo.count_sent_alerts(hours=24) >= max_day:
                return RouteDecision(True, "digest_queued", matched_rule=matched_rule, channels=channels, alert_level=alert_level, update_seq=update_seq, reasons=[f"Global daily alert budget ({max_day}/day) reached; overflow queued to digest."])

    reasons.append(f"Matched rule '{matched_rule['name']}' -> {alert_level.upper()} ({verification}) via {', '.join(channels)}")
    return RouteDecision(True, "pending", matched_rule=matched_rule, channels=channels, alert_level=alert_level, update_seq=update_seq, reasons=reasons)
