"""Self-monitoring watchdog for poll stalls, source outages, disk usage, channel errors, and crash loops."""

from __future__ import annotations

import shutil
from datetime import timedelta
from pathlib import Path
from typing import Any

from taza_khabari.config import now_utc, now_utc_iso, parse_iso
from taza_khabari.db.repository import Repository


def record_boot_and_check_crash_loop(repo: Repository, window_min: int = 10, threshold: int = 4) -> bool:
    """Track recent process starts in DB; return True if restart count in window hits threshold."""
    now = now_utc()
    cutoff = now - timedelta(minutes=window_min)
    history = repo.get_setting("_boot_history", []) or []
    recent = [ts for ts in history if (dt := parse_iso(ts)) is not None and dt >= cutoff]
    recent.append(now.isoformat())
    recent = recent[-10:]
    repo.set_setting("_boot_history", recent, audit=False)
    return len(recent) >= threshold


def suggest_source_replacements(repo: Repository, failed_source: dict[str, Any]) -> list[str]:
    """Suggest healthy enabled sources covering overlapping topics."""
    target_topics = set(failed_source.get("topics") or [])
    suggestions: list[str] = []
    for s in repo.list_sources(enabled_only=True):
        if s["id"] == failed_source["id"] or s["last_error"]:
            continue
        if target_topics & set(s.get("topics") or []):
            suggestions.append(f"{s['name']} (Tier {s['tier']})")
        if len(suggestions) >= 3:
            break
    return suggestions


def evaluate_system_health(
    repo: Repository,
    *,
    db_path: Path,
    started_at_iso: str,
    disk_warn_pct: float = 85.0,
    stall_minutes: int = 10,
) -> dict[str, Any]:
    """Inspect poll freshness, auto-disabled sources, disk usage, and channel state."""
    now = now_utc()
    issues: list[str] = []
    srcs = repo.list_sources()
    enabled_srcs = [s for s in srcs if s["enabled"]]
    auto_disabled = [s for s in srcs if s.get("auto_disabled")]

    # 1. Poll stall check (>10 min without any successful poll after startup grace period)
    started_dt = parse_iso(started_at_iso)
    grace_elapsed = started_dt is not None and (now - started_dt) > timedelta(minutes=stall_minutes)
    last_successes = [parse_iso(s["last_success_at"]) for s in enabled_srcs if s.get("last_success_at")]
    newest_poll = max(last_successes) if last_successes else None
    if enabled_srcs and grace_elapsed:
        if newest_poll is None or (now - newest_poll) > timedelta(minutes=stall_minutes):
            issues.append(f"No successful source poll in last {stall_minutes} minutes")

    # 2. Auto-disabled or failing sources
    for s in auto_disabled:
        sug = suggest_source_replacements(repo, s)
        sug_txt = f" (alternatives: {', '.join(sug)})" if sug else ""
        issues.append(f"Source auto-disabled after repeated errors: {s['name']}{sug_txt}")

    failing = [s for s in enabled_srcs if int(s.get("consecutive_failures", 0)) >= 3]
    if failing:
        issues.append(f"{len(failing)} active source(s) experiencing consecutive failures: {', '.join(s['name'] for s in failing[:4])}")

    # 3. Disk usage check
    disk_pct = 0.0
    try:
        usage = shutil.disk_usage(db_path.parent if db_path.parent.exists() else Path("."))
        disk_pct = round((usage.used / usage.total) * 100.0, 1) if usage.total else 0.0
        if disk_pct >= disk_warn_pct:
            issues.append(f"Disk usage critical: {disk_pct}% used")
    except Exception:
        pass

    # 4. Channel errors
    for ch in ("telegram", "whatsapp", "email"):
        st = repo.get_channel_state(ch)
        if st.get("last_error"):
            issues.append(f"Channel {ch} error: {st['last_error'][:120]}")

    status = "degraded" if issues else "ok"
    return {
        "status": status,
        "time_utc": now_utc_iso(),
        "enabled_sources": len(enabled_srcs),
        "healthy_sources": sum(1 for s in enabled_srcs if not s.get("last_error")),
        "auto_disabled_sources": len(auto_disabled),
        "disk_used_pct": disk_pct,
        "issues": issues,
    }


async def run_watchdog_once(
    repo: Repository,
    adapters: dict[str, Any],
    *,
    db_path: Path,
    started_at_iso: str,
) -> dict[str, Any]:
    """Run health evaluation and send a deduplicated Telegram self-alert if degraded."""
    health = evaluate_system_health(repo, db_path=db_path, started_at_iso=started_at_iso)
    if health["issues"]:
        tg = adapters.get("telegram")
        last_sent = parse_iso(repo.get_setting("_last_self_alert_at"))
        if tg and tg.is_enabled() and (not last_sent or (now_utc() - last_sent) > timedelta(minutes=30)):
            msg = "⚠️ TAZA KHABARI Self-Monitor Alert\n" + "\n".join(f"• {i}" for i in health["issues"])
            res = await tg.send_text(msg)
            if res.ok:
                repo.set_setting("_last_self_alert_at", now_utc_iso(), audit=False)
    return health
