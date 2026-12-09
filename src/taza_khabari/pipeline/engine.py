"""Core ingestion and pipeline orchestration engine."""

from __future__ import annotations

import asyncio
import json
from typing import Any

import httpx

from taza_khabari.config import Settings, now_utc, now_utc_iso, parse_iso
from taza_khabari.db.repository import Repository
from taza_khabari.logging_setup import get_logger
from taza_khabari.pipeline.classify import classify_article, match_rule_logic
from taza_khabari.pipeline.dedupe import cluster_article, compute_cluster_source_counts
from taza_khabari.pipeline.normalize import (
    canonicalize_url,
    content_digest,
    detect_language,
    detect_opinion_or_rumour,
    extract_domain,
    sanitize_neutral_headline,
)
from taza_khabari.pipeline.router import evaluate_routing
from taza_khabari.pipeline.score import score_cluster
from taza_khabari.pipeline.summarize import build_grounded_summary, format_alert_message
from taza_khabari.pipeline.verify import SENSITIVE_TOPICS, verify_cluster
from taza_khabari.sources.fetchers import SourceFetcher
from taza_khabari.sources.parsers import ParsedEntry, parse_json_api, parse_page_watch, parse_rss_or_atom
from taza_khabari.sources.prices import evaluate_numeric_triggers, poll_series_once

log = get_logger("pipeline.engine")


class PipelineEngine:
    """Runs ingestion, clustering, verification, scoring, routing, replay, and preview."""

    def __init__(self, repo: Repository, settings: Settings) -> None:
        self.repo = repo
        self.settings = settings
        self.fetcher = SourceFetcher(settings.user_agent, min_host_delay_sec=0.4)

    def _ai_cfg(self) -> dict[str, Any]:
        return {
            "ai_enabled": bool(self.repo.get_setting("ai_enabled", self.settings.ai_enabled)),
            "ai_provider": self.repo.get_setting("ai_provider", self.settings.ai_provider),
            "gemini_api_key": self.repo.get_setting("gemini_api_key", self.settings.gemini_api_key) or "",
            "gemini_model": self.repo.get_setting("gemini_model", self.settings.gemini_model),
            "ollama_base_url": self.repo.get_setting("ollama_base_url", self.settings.ollama_base_url),
            "ollama_model": self.repo.get_setting("ollama_model", self.settings.ollama_model),
        }

    def _settings_map(self) -> dict[str, Any]:
        return {
            "timezone": self.repo.get_setting("timezone", self.settings.app_timezone),
            "dedupe_window_hours": self.repo.get_setting("dedupe_window_hours", 24),
            "tier2_confirmations_required": self.repo.get_setting("tier2_confirmations_required", 2),
            "max_alerts_per_hour": self.repo.get_setting("max_alerts_per_hour", 10),
            "max_alerts_per_day": self.repo.get_setting("max_alerts_per_day", 40),
            "global_mute_until": self.repo.get_setting("global_mute_until", None),
            "scoring_weights": self.repo.get_setting("scoring_weights", {}),
            "alert_thresholds": self.repo.get_setting("alert_thresholds", {}),
            "telegram_config": self.repo.get_setting("telegram_config", {}) or {},
            "global_exclude_keywords": self.repo.get_setting("global_exclude_keywords", []) or [],
            "allowed_event_types": self.repo.get_setting("allowed_event_types", []) or [],
            "verification_mode": self.repo.get_setting("verification_mode", "confirmed_and_developing"),
        }

    async def process_entry(
        self,
        entry: ParsedEntry,
        *,
        source: dict[str, Any],
        client: httpx.AsyncClient | None = None,
    ) -> dict[str, Any]:
        """Run one raw entry through normalize -> classify -> dedupe -> verify -> score -> route."""
        can_url = canonicalize_url(entry.url)
        if not can_url:
            return {"skipped": "empty_url"}

        existing = self.repo.get_article_by_canonical(can_url)
        if existing:
            return {"skipped": "duplicate_url", "article_id": existing["id"]}

        categories = self.repo.list_categories()
        cats_by_slug = {c["slug"]: c for c in categories}
        rules = self.repo.list_rules()
        fb_weights = self.repo.list_feedback_weights()
        settings_map = self._settings_map()
        sources_by_id = {s["id"]: s for s in self.repo.list_sources()}

        lang = detect_language(entry.title, entry.summary)
        is_op, is_rum = detect_opinion_or_rumour(entry.title, can_url, entry.summary)

        matched_topics, event_type, entities = classify_article(
            entry.title,
            entry.summary,
            source_topics=source.get("topics", []),
            rules=rules,
        )
        primary_topic = next((t for t in matched_topics if cats_by_slug.get(t, {}).get("enabled")), None)
        if not primary_topic:
            primary_topic = matched_topics[0] if matched_topics else ""

        display_title = (
            sanitize_neutral_headline(entry.title) if primary_topic in SENSITIVE_TOPICS else entry.title
        )

        article_id = self.repo.insert_article(
            {
                "canonical_url": can_url,
                "url": entry.url,
                "source_id": source.get("id"),
                "source_name": source["name"],
                "source_domain": extract_domain(can_url),
                "source_tier": source["tier"],
                "title": display_title,
                "summary": entry.summary,
                "raw_text": entry.raw_text,
                "language": lang,
                "published_at": entry.published_at or now_utc_iso(),
                "fetched_at": now_utc_iso(),
                "content_hash": content_digest(display_title, entry.summary),
                "wire_origin": entry.wire_origin,
                "entities": entities,
                "event_type": event_type,
                "matched_topics": matched_topics,
                "is_opinion": is_op,
                "is_rumour": is_rum,
            }
        )

        cluster_id, cluster_articles, counts = cluster_article(
            self.repo,
            article_id=article_id,
            title=display_title,
            topic_slug=primary_topic,
            event_type=event_type,
            window_hours=int(settings_map["dedupe_window_hours"]),
        )

        ver_status, ver_reason = verify_cluster(
            articles=cluster_articles,
            counts=counts,
            topic_slug=primary_topic,
            tier2_required=int(settings_map["tier2_confirmations_required"]),
        )

        # Pick rule matching primary_topic (prefer one whose match logic passes) for scoring weights
        topic_rules_enabled = [r for r in rules if r.get("enabled") and r.get("topic_slug") == primary_topic]
        topic_rule = next(
            (
                r for r in topic_rules_enabled
                if match_rule_logic(f"{display_title} {entry.summary}", r.get("match", {}), entities=entities, event_type=event_type)
            ),
            topic_rules_enabled[0] if topic_rules_enabled else None,
        )
        score, alert_level, breakdown = score_cluster(
            articles=cluster_articles,
            counts=counts,
            topic_slug=primary_topic,
            event_type=event_type,
            entities=entities,
            rule=topic_rule,
            feedback_weights=fb_weights,
            scoring_weights=settings_map["scoring_weights"],
            alert_thresholds=settings_map["alert_thresholds"],
            sources_by_id=sources_by_id,
        )

        existing_cluster = self.repo.fetch_one("SELECT * FROM clusters WHERE id = ?", (cluster_id,)) or {}
        prev_ver = existing_cluster.get("verification_status", "unverified")
        prev_upd = int(existing_cluster.get("update_count", 0))

        cluster_state = {
            **existing_cluster,
            "id": cluster_id,
            "headline": existing_cluster.get("headline") or display_title,
            "topic_slug": primary_topic,
            "event_type": event_type,
            "verification_status": ver_status,
            "_prev_verification": prev_ver,
            "source_domains": counts["source_domains"],
            "wire_sources": counts["wire_sources"],
            "tier1_count": counts["tier1_count"],
            "tier2_count": counts["tier2_count"],
            "tier3_count": counts["tier3_count"],
            "importance_score": score,
            "alert_level": alert_level,
            "update_count": prev_upd,
        }

        decision = evaluate_routing(
            self.repo,
            cluster=cluster_state,
            articles=cluster_articles,
            categories_by_slug=cats_by_slug,
            rules=rules,
            settings_map=settings_map,
        )

        suppression_reason = "" if decision.should_alert else "; ".join(decision.reasons)
        self.repo.update_article_analysis(
            article_id,
            cluster_id=cluster_id,
            verification_status=ver_status,
            importance_score=score,
            score_breakdown={**breakdown, "verification_reason": ver_reason, "routing_reasons": decision.reasons},
            suppression_reason=suppression_reason,
        )

        alert_id: int | None = None
        new_upd_count = prev_upd
        last_alerted_at = None

        # Only create an alert if none was sent yet for this cluster, OR if verification upgraded / significant update
        should_emit = decision.should_alert and (
            prev_upd == 0 or (prev_ver == "developing" and ver_status == "confirmed") or len(cluster_articles) > prev_upd + 1
        )
        if should_emit:
            matched_rule = decision.matched_rule or {}
            deliv = matched_rule.get("delivery", {})
            tg_cfg = settings_map.get("telegram_config") or {}
            global_style = str(self.repo.get_setting("bot_message_style", "simple") or "simple")
            tg_summary_mode = str(tg_cfg.get("summary_mode") or "")
            if tg_summary_mode in ("headline", "simple", "short", "full"):
                fmt_mode = tg_summary_mode
            else:
                fmt_mode = "simple" if global_style == "simple" and deliv.get("format", "short") == "short" else deliv.get("format", "short")
            eff_lang = str(tg_cfg.get("language") or deliv.get("language") or self.repo.get_setting("language", "en") or "en")
            topic_name = cats_by_slug.get(primary_topic, {}).get("name", primary_topic or "News")
            summary_txt, used_ai = await build_grounded_summary(
                headline=cluster_state["headline"],
                raw_summary=entry.summary,
                raw_text=entry.raw_text,
                format_mode="headline" if fmt_mode in ("simple", "headline") else fmt_mode,
                language=eff_lang,
                ai_cfg=self._ai_cfg(),
                client=client,
            )
            body_text = format_alert_message(
                headline=cluster_state["headline"],
                summary=summary_txt,
                topic_name=topic_name,
                topic_slug=primary_topic,
                alert_level=decision.alert_level,
                verification_status=ver_status,
                articles=cluster_articles,
                score=score,
                update_seq=decision.update_seq,
                timezone_name=str(settings_map["timezone"]),
                show_score_tier=bool(deliv.get("show_score_tier", True)),
                emoji_style=str(tg_cfg.get("emoji_style") or deliv.get("emoji_style", "standard")),
                format_mode=fmt_mode,
                tg_cfg=tg_cfg,
            )
            dedupe_key = f"cluster:{cluster_id}:upd:{decision.update_seq}"
            explanation = {
                "kind": "news_cluster",
                "cluster_id": cluster_id,
                "matched_rule": matched_rule.get("name", ""),
                "topic_slug": primary_topic,
                "verification_status": ver_status,
                "verification_reason": ver_reason,
                "sources": [a["source_name"] for a in cluster_articles],
                "score_breakdown": breakdown,
                "routing_reasons": decision.reasons,
                "used_ai_summary": used_ai,
            }
            alert_id = self.repo.create_alert_idempotent(
                {
                    "dedupe_key": dedupe_key,
                    "cluster_id": cluster_id,
                    "topic_slug": primary_topic,
                    "alert_level": decision.alert_level,
                    "headline": cluster_state["headline"],
                    "body_text": body_text,
                    "explanation": explanation,
                    "channels": decision.channels,
                    "status": decision.status,
                    "update_seq": decision.update_seq,
                }
            )
            if alert_id:
                new_upd_count = decision.update_seq
                last_alerted_at = now_utc_iso()

        self.repo.update_cluster(
            cluster_id,
            {
                "verification_status": ver_status,
                "source_domains": counts["source_domains"],
                "wire_sources": counts["wire_sources"],
                "tier1_count": counts["tier1_count"],
                "tier2_count": counts["tier2_count"],
                "tier3_count": counts["tier3_count"],
                "importance_score": score,
                "alert_level": alert_level,
                "update_count": new_upd_count,
                "last_alerted_at": last_alerted_at,
            },
        )
        return {
            "article_id": article_id,
            "cluster_id": cluster_id,
            "verification_status": ver_status,
            "score": score,
            "alert_level": alert_level,
            "alert_id": alert_id,
            "status": decision.status if alert_id else "suppressed",
            "reasons": decision.reasons or [ver_reason],
        }

    async def poll_source_once(
        self,
        source: dict[str, Any],
        *,
        client: httpx.AsyncClient,
        ignore_circuit: bool = False,
    ) -> dict[str, Any]:
        """Fetch, parse, and ingest all new entries for a single source."""
        max_bytes = 1_200_000 if self.settings.lite_mode else 2_500_000
        res = await self.fetcher.fetch(
            client,
            source["url"],
            etag=source.get("etag", ""),
            last_modified=source.get("last_modified", ""),
            timeout_sec=int(source.get("timeout_sec", 12)),
            circuit_open_until=source.get("circuit_open_until"),
            ignore_circuit=ignore_circuit,
            max_bytes=max_bytes,
        )
        if res.skipped_reason:
            return {"source": source["slug"], "skipped": res.skipped_reason, "items": 0}
        if not res.ok:
            newly_disabled = self.repo.record_source_fetch(
                source["id"],
                status_code=res.status_code,
                latency_ms=res.latency_ms,
                items_fetched=0,
                error=res.error,
            )
            return {
                "source": source["slug"],
                "ok": False,
                "error": res.error,
                "latency_ms": res.latency_ms,
                "newly_auto_disabled": newly_disabled,
                "items": 0,
            }
        if res.not_modified:
            self.repo.record_source_fetch(
                source["id"],
                status_code=304,
                latency_ms=res.latency_ms,
                items_fetched=0,
                etag=res.etag,
                last_modified=res.last_modified,
            )
            return {"source": source["slug"], "ok": True, "not_modified": True, "items": 0, "latency_ms": res.latency_ms}

        try:
            kind = source["kind"]
            cfg = source.get("config", {})
            if kind == "rss":
                entries = parse_rss_or_atom(res.content, source["url"])
            elif kind == "json_api":
                entries = parse_json_api(res.content, cfg, source["url"])
            elif kind == "page_watch":
                entries = parse_page_watch(res.content, cfg, source["url"])
            else:
                entries = []
        except Exception as exc:
            err = f"ParseError: {type(exc).__name__}: {exc}"
            newly_disabled = self.repo.record_source_fetch(
                source["id"],
                status_code=res.status_code,
                latency_ms=res.latency_ms,
                items_fetched=0,
                error=err,
            )
            return {"source": source["slug"], "ok": False, "error": err, "newly_auto_disabled": newly_disabled, "items": 0}

        new_count = 0
        alerts_created = 0
        for entry in entries:
            out = await self.process_entry(entry, source=source, client=client)
            if "article_id" in out and "skipped" not in out:
                new_count += 1
            if out.get("alert_id"):
                alerts_created += 1

        self.repo.record_source_fetch(
            source["id"],
            status_code=res.status_code or 200,
            latency_ms=res.latency_ms,
            items_fetched=len(entries),
            etag=res.etag,
            last_modified=res.last_modified,
        )
        return {
            "source": source["slug"],
            "ok": True,
            "status_code": res.status_code,
            "latency_ms": res.latency_ms,
            "parsed_items": len(entries),
            "new_articles": new_count,
            "alerts_created": alerts_created,
            "sample_titles": [e.title for e in entries[:3]],
        }

    async def poll_due_sources(self, *, force: bool = False) -> list[dict[str, Any]]:
        """Poll all enabled sources whose poll_interval_sec has elapsed (or all enabled if force=True)."""
        now = now_utc()
        due: list[dict[str, Any]] = []
        for s in self.repo.list_sources(enabled_only=True):
            if force:
                due.append(s)
                continue
            last_ok = parse_iso(s.get("last_success_at"))
            last_err = parse_iso(s.get("last_error_at"))
            last_try = max([d for d in (last_ok, last_err) if d is not None], default=None)
            interval = int(s.get("poll_interval_sec", 120))
            if last_try is None or (now - last_try).total_seconds() >= interval:
                due.append(s)

        if not due:
            return []

        concurrency = 4 if self.settings.lite_mode else 12
        sem = asyncio.Semaphore(concurrency)
        async with httpx.AsyncClient() as client:
            async def _run(src: dict[str, Any]) -> dict[str, Any]:
                async with sem:
                    out = await self.poll_source_once(src, client=client)
                    if self.settings.lite_mode:
                        await asyncio.sleep(0.05)
                    return out

            return list(await asyncio.gather(*[_run(s) for s in due]))

    async def poll_due_series(self, *, force: bool = False) -> list[dict[str, Any]]:
        """Poll enabled numeric series whose poll_interval_sec has elapsed (or all if force=True) and evaluate triggers."""
        now = now_utc()
        series_list = self.repo.list_numeric_series(enabled_only=True)
        due: list[dict[str, Any]] = []
        for s in series_list:
            if force:
                due.append(s)
                continue
            ticks = self.repo.list_price_ticks(s["id"], limit=1)
            last_dt = parse_iso(ticks[0]["recorded_at"]) if ticks else None
            if last_dt is None or (now - last_dt).total_seconds() >= int(s.get("poll_interval_sec", 60)):
                due.append(s)
        if not due:
            return []

        # Poll non-derived series first so derived series (Gold INR/10g) have fresh XAU & USD/INR ticks
        primary = [s for s in due if s["providers"] != ["derived_gold_inr_10g"]]
        derived = [s for s in due if s["providers"] == ["derived_gold_inr_10g"]]
        outcomes: list[dict[str, Any]] = []

        async with httpx.AsyncClient() as client:
            ticks_1 = await asyncio.gather(
                *[poll_series_once(self.repo, client, s, self.settings.user_agent) for s in primary],
                return_exceptions=True,
            )
            for s, tk in zip(primary, ticks_1, strict=True):
                if tk is not None and not isinstance(tk, Exception):
                    alerts = evaluate_numeric_triggers(self.repo, s, tk)
                    outcomes.append({"series": s["slug"], "value": tk.value, "verified": tk.verified, "alerts": len(alerts)})

            for s in derived:
                tk = await poll_series_once(self.repo, client, s, self.settings.user_agent)
                if tk is not None:
                    alerts = evaluate_numeric_triggers(self.repo, s, tk)
                    outcomes.append({"series": s["slug"], "value": tk.value, "verified": tk.verified, "alerts": len(alerts)})
        return outcomes

    def live_preview(self, headline: str, url: str = "https://rbi.org.in/preview", source_tier: int = 1, source_name: str = "Preview Source") -> dict[str, Any]:
        """Simulate classification, verification, scoring, and routing without modifying DB."""
        categories = self.repo.list_categories()
        cats_by_slug = {c["slug"]: c for c in categories}
        rules = self.repo.list_rules()
        fb_weights = self.repo.list_feedback_weights()
        settings_map = self._settings_map()

        matched_topics, event_type, entities = classify_article(
            headline, "", source_topics=[], rules=rules
        )
        primary_topic = next((t for t in matched_topics if cats_by_slug.get(t, {}).get("enabled")), None)
        if not primary_topic:
            primary_topic = matched_topics[0] if matched_topics else ""

        is_op, is_rum = detect_opinion_or_rumour(headline, url, "")
        fake_art = {
            "source_name": source_name,
            "source_domain": extract_domain(url),
            "source_tier": source_tier,
            "title": headline,
            "summary": "",
            "published_at": now_utc_iso(),
            "entities": entities,
            "is_opinion": is_op,
            "is_rumour": is_rum,
        }
        counts = compute_cluster_source_counts([fake_art])
        ver_status, ver_reason = verify_cluster(
            articles=[fake_art],
            counts=counts,
            topic_slug=primary_topic,
            tier2_required=int(settings_map["tier2_confirmations_required"]),
        )
        topic_rule = next((r for r in rules if r.get("enabled") and r.get("topic_slug") == primary_topic), None)
        score, alert_level, breakdown = score_cluster(
            articles=[fake_art],
            counts=counts,
            topic_slug=primary_topic,
            event_type=event_type,
            entities=entities,
            rule=topic_rule,
            feedback_weights=fb_weights,
            scoring_weights=settings_map["scoring_weights"],
            alert_thresholds=settings_map["alert_thresholds"],
        )
        cluster_sim = {
            "headline": headline,
            "topic_slug": primary_topic,
            "event_type": event_type,
            "verification_status": ver_status,
            "tier1_count": counts["tier1_count"],
            "tier2_count": counts["tier2_count"],
            "tier3_count": counts["tier3_count"],
            "importance_score": score,
            "alert_level": alert_level,
            "update_count": 0,
        }
        decision = evaluate_routing(
            self.repo,
            cluster=cluster_sim,
            articles=[fake_art],
            categories_by_slug=cats_by_slug,
            rules=rules,
            settings_map=settings_map,
            dry_run=True,
        )
        return {
            "headline": headline,
            "matched_topics": matched_topics,
            "primary_topic": primary_topic,
            "event_type": event_type,
            "entities": entities,
            "verification_status": ver_status,
            "verification_reason": ver_reason,
            "score": score,
            "alert_level": alert_level,
            "score_breakdown": breakdown,
            "would_alert": decision.should_alert,
            "route_status": decision.status,
            "channels": decision.channels,
            "reasons": decision.reasons,
        }

    def explain_why(self, query: str = "") -> str:
        """Explain why an alert was sent (by alert id or latest) OR why a matching story was NOT sent."""
        q = (query or "").strip()
        if not q or q.lstrip("#").isdigit():
            alert = (
                self.repo.get_alert(int(q.lstrip("#")))
                if q.lstrip("#").isdigit()
                else (self.repo.list_alerts(limit=1) or [None])[0]
            )
            if not alert:
                return "No alerts have been generated yet."
            exp = alert.get("explanation", {})
            if exp.get("kind") == "numeric_trigger":
                return (
                    f"Alert #{alert['id']} ({alert['headline']}):\n"
                    f"• Trigger: {exp.get('trigger_name')} — {exp.get('reason')}\n"
                    f"• Providers: {exp.get('provider_values')} (spread {exp.get('discrepancy_pct')}%)"
                )
            bd = exp.get("score_breakdown", {})
            reasons = "\n  - ".join(exp.get("routing_reasons", []))
            return (
                f"Alert #{alert['id']} ({alert['headline']}):\n"
                f"• Matched rule: {exp.get('matched_rule') or 'Default'} (topic: {exp.get('topic_slug')})\n"
                f"• Verification: {exp.get('verification_status')} — {exp.get('verification_reason')}\n"
                f"• Sources: {', '.join(exp.get('sources', []))}\n"
                f"• Score breakdown: tier/trust={bd.get('source_tier_trust', 0)}, "
                f"confirmations={bd.get('confirmations_bonus', 0)}, event={bd.get('event_bonus', 0)}, "
                f"keywords={bd.get('keyword_bonus', 0)}, recency={bd.get('recency_bonus', 0)}, "
                f"feedback={bd.get('feedback_delta', 0)} → Total {bd.get('total', 0)}\n"
                f"• Routing:\n  - {reasons}"
            )

        # Search stored articles (including unverified/suppressed!) to explain why something was or wasn't sent
        hits = self.repo.search_articles_fts(q, limit=3, verified_only=False)
        if not hits:
            return f"No fetched stories matched '{q}'."
        lines = [f"Explanation for stories matching '{q}':"]
        for a in hits:
            bd = json.loads(a["score_breakdown_json"] or "{}")
            sup = a.get("suppression_reason") or ""
            ver_r = bd.get("verification_reason", a["verification_status"])
            status_txt = f"Suppressed ({sup})" if sup else f"Score {a['importance_score']} ({a['verification_status']})"
            lines.append(f"• {a['title']} [{a['source_name']}, Tier {a['source_tier']}]\n  → {status_txt} | {ver_r}")
        return "\n".join(lines)
