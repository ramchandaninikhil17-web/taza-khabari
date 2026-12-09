"""9-question Setup Interview shared across Control Center Web and Telegram."""

from __future__ import annotations

import json
import re
from typing import Any

from taza_khabari.channels.commands import TOPIC_ALIASES
from taza_khabari.config import now_utc_iso
from taza_khabari.db.repository import Repository
from taza_khabari.rules.nl_builder import apply_pending_confirmation, reject_pending_confirmation

INTERVIEW_QUESTIONS: list[tuple[str, str]] = [
    ("topics", "1/9: Which news topics do you want to follow? (e.g. gold, rbi, stocks, budget, weather)"),
    ("urgent", "2/9: What counts as URGENT / BREAKING for you? (e.g. repo rate, import duty, >1% gold move)"),
    ("daily_cap", "3/9: How many alerts per day is too many? (enter a number like 20)"),
    ("quiet_hours", "4/9: Quiet hours in IST? (e.g. 23:00-07:00, or 'none' for 24/7)"),
    ("language", "5/9: Preferred alert language? (en / hi / hinglish)"),
    ("gold_pct", "6/9: Gold alert trigger % move in 1 hour? (e.g. 1.0, or 'skip')"),
    ("trusted_sources", "7/9: Any sources you especially trust? (e.g. RBI, Mint, Economic Times, or 'default')"),
    ("ignore", "8/9: Anything you want to IGNORE completely? (e.g. celebrity gossip, or 'none')"),
    ("digest_times", "9/9: Preferred daily digest times in IST? (e.g. 08:00, 21:00)"),
]


def build_interview_proposal(repo: Repository, answers: dict[str, str]) -> dict[str, Any]:
    """Turn 9 interview answers into a staged confirmation proposal."""
    raw_topics = [t.strip().lower() for t in re.split(r"[,;/]+|\s+", answers.get("topics", "gold")) if t.strip()]
    enable_topics: list[str] = []
    for t in raw_topics:
        slug = TOPIC_ALIASES.get(t, t)
        if repo.get_category(slug=slug) and slug not in enable_topics:
            enable_topics.append(slug)
    if not enable_topics:
        enable_topics = ["gold-silver"]

    urgent_kws = [k.strip() for k in re.split(r"[,;]+", answers.get("urgent", "")) if k.strip()]
    ignore_kws = [
        k.strip().lower()
        for k in re.split(r"[,;]+", answers.get("ignore", ""))
        if k.strip() and k.strip().lower() not in ("none", "no", "na")
    ]
    cap_txt = re.sub(r"[^\d]", "", answers.get("daily_cap", "30"))
    daily_cap = max(5, min(200, int(cap_txt))) if cap_txt else 30

    qh = answers.get("quiet_hours", "").strip()
    q_start, q_end = "", ""
    m_qh = re.match(r"(\d{1,2}:\d{2})\s*[-to]+\s*(\d{1,2}:\d{2})", qh, re.I)
    if m_qh:
        q_start, q_end = m_qh.group(1), m_qh.group(2)

    lang = answers.get("language", "en").strip().lower()
    if lang not in ("en", "hi", "hinglish"):
        lang = "en"

    gold_txt = answers.get("gold_pct", "").strip()
    numeric_triggers: list[dict[str, Any]] = []
    m_gp = re.search(r"(\d+(?:\.\d+)?)", gold_txt)
    if m_gp and gold_txt.lower() != "skip":
        pct = float(m_gp.group(1))
        numeric_triggers.append(
            {
                "series_slug": "gold-xau-usd",
                "name": f"Interview Gold >{pct:g}% (1h)",
                "trigger_type": "pct_move_window",
                "threshold_value": pct,
                "window_minutes": 60,
                "cooldown_sec": 1800,
                "channels": ["telegram"],
                "enabled": True,
            }
        )

    news_rules: list[dict[str, Any]] = []
    if urgent_kws:
        news_rules.append(
            {
                "name": "Interview Urgent Override Rule",
                "topic_slug": enable_topics[0],
                "enabled": True,
                "match": {
                    "include": urgent_kws,
                    "exclude": ignore_kws,
                    "min_tier": 2,
                    "min_confirmations": 1,
                    "allow_developing": False,
                },
                "importance": {"keyword_weights": {k: 20 for k in urgent_kws}, "override": "always_breaking"},
                "delivery": {
                    "channels": ["telegram"],
                    "mode": "instant",
                    "cooldown_sec": 300,
                    "daily_cap": daily_cap,
                    "format": "short",
                    "language": lang,
                    "show_score_tier": True,
                },
                "schedule": {"quiet_start": q_start, "quiet_end": q_end, "breaking_bypasses_quiet": True},
            }
        )

    digests: list[dict[str, Any]] = []
    for tm in re.findall(r"\b\d{1,2}:\d{2}\b", answers.get("digest_times", "")):
        digests.append(
            {"name": f"Interview Digest ({tm} IST)", "time_ist": tm, "topic_slug": None, "channels": ["telegram"], "enabled": True}
        )

    plain = (
        "Here is what I understood from your interview:\n"
        f"• Topics to enable: {', '.join(enable_topics)}\n"
        f"• Urgent keywords (BREAKING): {', '.join(urgent_kws) or 'Default thresholds'}\n"
        f"• Daily alert cap: {daily_cap}/day | Language: {lang}\n"
        f"• Quiet hours (IST): {f'{q_start}-{q_end}' if q_start else '24/7 (no quiet hours)'}\n"
        f"• Gold trigger: {m_gp.group(1) + '%' if m_gp and gold_txt.lower() != 'skip' else 'Default'}\n"
        f"• Ignore keywords: {', '.join(ignore_kws) or 'None'}\n"
        f"• Digests: {', '.join(d['time_ist'] for d in digests) or 'Keep defaults (08:00 & 21:00 IST)'}"
    )

    proposal = {
        "source": "setup_interview",
        "profile_answers": answers,
        "enable_topics": enable_topics,
        "news_rules": news_rules,
        "numeric_triggers": numeric_triggers,
        "digests": digests,
        "global_excludes": ignore_kws,
        "budget": {"max_alerts_per_day": daily_cap},
        "plain_summary": plain,
    }
    conf_id = repo.execute(
        """
        INSERT INTO pending_confirmations (user_id, kind, payload_json, plain_summary, status, created_at)
        VALUES (1, 'interview', ?, ?, 'pending', ?)
        """,
        (json.dumps(proposal, ensure_ascii=False), plain, now_utc_iso()),
    )
    return {"confirmation_id": conf_id, "proposal": proposal}


def start_telegram_interview(repo: Repository) -> str:
    """Start the 9-step setup interview state in DB for Telegram."""
    repo.set_setting("_tg_interview_state", {"step": 0, "answers": {}, "conf_id": None}, audit=False)
    return f"💎 Setup Interview started! Reply 'cancel' anytime.\n\n{INTERVIEW_QUESTIONS[0][1]}"


def handle_telegram_interview_reply(repo: Repository, text: str) -> tuple[bool, str]:
    """Process an ongoing Telegram interview reply or confirmation."""
    state = repo.get_setting("_tg_interview_state")
    if not state or not isinstance(state, dict):
        return False, ""

    low = text.strip().lower()
    if low == "cancel":
        if state.get("conf_id"):
            reject_pending_confirmation(repo, int(state["conf_id"]))
        repo.set_setting("_tg_interview_state", None, audit=False)
        return True, "Setup interview cancelled."

    conf_id = state.get("conf_id")
    if conf_id:
        if low in ("confirm", "yes", "ok", "save"):
            res = apply_pending_confirmation(repo, int(conf_id), actor="telegram:interview")
            repo.set_setting("_tg_interview_state", None, audit=False)
            return True, f"✅ Saved! {res}"
        if low in ("no", "reject"):
            reject_pending_confirmation(repo, int(conf_id))
            repo.set_setting("_tg_interview_state", None, audit=False)
            return True, "Discarded proposed profile changes."
        return True, "Reply `confirm` to save these settings, or `cancel` to discard."

    step = int(state.get("step", 0))
    answers = dict(state.get("answers", {}))
    key = INTERVIEW_QUESTIONS[step][0]
    answers[key] = text.strip()
    step += 1

    if step < len(INTERVIEW_QUESTIONS):
        repo.set_setting("_tg_interview_state", {"step": step, "answers": answers, "conf_id": None}, audit=False)
        return True, INTERVIEW_QUESTIONS[step][1]

    out = build_interview_proposal(repo, answers)
    repo.set_setting(
        "_tg_interview_state",
        {"step": step, "answers": answers, "conf_id": out["confirmation_id"]},
        audit=False,
    )
    return True, f"{out['proposal']['plain_summary']}\n\nReply `confirm` to apply or `cancel` to discard."
