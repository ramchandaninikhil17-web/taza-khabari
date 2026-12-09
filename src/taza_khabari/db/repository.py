"""Database repository providing safe transactional operations over SQLite WAL + FTS5."""

from __future__ import annotations

import json
import sqlite3
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import timedelta
from pathlib import Path
from typing import Any

from taza_khabari.config import Settings, now_utc, now_utc_iso
from taza_khabari.db.crypto import SecretBox, hash_password
from taza_khabari.db.schema import connect_sqlite, init_db


def _jloads(val: str | None, default: Any) -> Any:
    if not val:
        return default
    try:
        return json.loads(val)
    except json.JSONDecodeError:
        return default


def _jdumps(val: Any) -> str:
    return json.dumps(val, ensure_ascii=False, separators=(",", ":"))


class Repository:
    """Thread-safe SQLite repository with audit logging, config versioning, and secret box."""

    def __init__(self, db_path: Path, secret: str) -> None:
        self.db_path = db_path
        self.conn = connect_sqlite(db_path)
        self._lock = threading.RLock()
        self.secrets = SecretBox(secret)
        init_db(self.conn)

    def close(self) -> None:
        """Close the underlying SQLite connection."""
        with self._lock:
            self.conn.close()

    @contextmanager
    def tx(self) -> Iterator[sqlite3.Connection]:
        """Thread-safe transactional context manager."""
        with self._lock:
            try:
                yield self.conn
                self.conn.commit()
            except Exception:
                self.conn.rollback()
                raise

    def fetch_all(self, sql: str, params: tuple[Any, ...] = ()) -> list[dict[str, Any]]:
        """Execute a read query and return list of dicts."""
        with self._lock:
            cur = self.conn.execute(sql, params)
            return [dict(row) for row in cur.fetchall()]

    def fetch_one(self, sql: str, params: tuple[Any, ...] = ()) -> dict[str, Any] | None:
        """Execute a read query and return single dict or None."""
        with self._lock:
            cur = self.conn.execute(sql, params)
            row = cur.fetchone()
            return dict(row) if row is not None else None

    def execute(self, sql: str, params: tuple[Any, ...] = ()) -> int:
        """Execute a single mutating statement and return lastrowid."""
        with self.tx() as conn:
            cur = conn.execute(sql, params)
            return int(cur.lastrowid or 0)

    # ---- Bootstrap & Auth ----

    def ensure_owner_user(self, settings: Settings) -> dict[str, Any]:
        """Ensure owner admin user exists without overwriting password if already set."""
        existing = self.fetch_one("SELECT * FROM users WHERE id = 1")
        if existing:
            return existing
        pw_hash = settings.admin_password_hash or hash_password(settings.admin_password)
        now = now_utc_iso()
        with self.tx() as conn:
            conn.execute(
                """
                INSERT INTO users (id, username, password_hash, role, created_at)
                VALUES (1, ?, ?, 'owner', ?)
                """,
                (settings.admin_username, pw_hash, now),
            )
            conn.execute(
                """
                INSERT OR IGNORE INTO user_profile (user_id, interview_completed, answers_json, summary_text, updated_at)
                VALUES (1, 0, '{}', '', ?)
                """,
                (now,),
            )
        return self.fetch_one("SELECT * FROM users WHERE id = 1") or {}

    def get_user_by_username(self, username: str) -> dict[str, Any] | None:
        return self.fetch_one("SELECT * FROM users WHERE username = ?", (username,))

    def get_user(self, user_id: int = 1) -> dict[str, Any] | None:
        return self.fetch_one("SELECT * FROM users WHERE id = ?", (user_id,))

    def set_user_password(self, user_id: int, new_password: str, actor: str = "admin") -> None:
        pw_hash = hash_password(new_password)
        with self.tx() as conn:
            conn.execute("UPDATE users SET password_hash = ? WHERE id = ?", (pw_hash, user_id))
        self.record_audit(actor, "update_password", "user", str(user_id), None, {"updated": True})

    def set_user_totp(self, user_id: int, secret_b32: str, enabled: bool) -> None:
        enc = self.secrets.encrypt(secret_b32) if secret_b32 else ""
        with self.tx() as conn:
            conn.execute(
                "UPDATE users SET totp_secret_enc = ?, totp_enabled = ? WHERE id = ?",
                (enc, 1 if enabled else 0, user_id),
            )

    def get_user_totp_secret(self, user_id: int = 1) -> str:
        user = self.get_user(user_id)
        if not user or not user["totp_secret_enc"]:
            return ""
        return self.secrets.decrypt(user["totp_secret_enc"])

    # ---- Settings & Secrets ----

    def get_setting(self, key: str, default: Any = None) -> Any:
        row = self.fetch_one("SELECT * FROM system_settings WHERE key = ?", (key,))
        if not row:
            return default
        if row["is_secret"]:
            val = self.secrets.decrypt(row["encrypted_value"])
            return val if val != "" else default
        return _jloads(row["value_json"], default)

    def set_setting(
        self,
        key: str,
        value: Any,
        *,
        is_secret: bool = False,
        actor: str = "system",
        audit: bool = True,
    ) -> None:
        prev = self.get_setting(key) if audit else None
        now = now_utc_iso()
        if is_secret:
            enc = self.secrets.encrypt(str(value or ""))
            val_json = "null"
        else:
            enc = ""
            val_json = _jdumps(value)
        with self.tx() as conn:
            conn.execute(
                """
                INSERT INTO system_settings (key, value_json, is_secret, encrypted_value, updated_at, updated_by)
                VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT(key) DO UPDATE SET
                    value_json = excluded.value_json,
                    is_secret = excluded.is_secret,
                    encrypted_value = excluded.encrypted_value,
                    updated_at = excluded.updated_at,
                    updated_by = excluded.updated_by
                """,
                (key, val_json, 1 if is_secret else 0, enc, now, actor),
            )
        if audit:
            self.record_audit(
                actor,
                "set_setting",
                "setting",
                key,
                {"masked": bool(is_secret), "value": "[REDACTED]" if is_secret else prev},
                {"masked": bool(is_secret), "value": "[REDACTED]" if is_secret else value},
            )

    def get_all_public_settings(self) -> dict[str, Any]:
        rows = self.fetch_all("SELECT key, value_json, is_secret, encrypted_value FROM system_settings ORDER BY key")
        out: dict[str, Any] = {}
        for r in rows:
            if r["is_secret"]:
                out[r["key"]] = {"is_secret": True, "configured": bool(r["encrypted_value"])}
            else:
                out[r["key"]] = _jloads(r["value_json"], None)
        return out

    # ---- Audit & Versioning ----

    def record_audit(
        self,
        actor: str,
        action: str,
        entity_type: str,
        entity_id: str,
        before: Any,
        after: Any,
        user_id: int = 1,
    ) -> None:
        with self.tx() as conn:
            conn.execute(
                """
                INSERT INTO audit_log (user_id, actor, action, entity_type, entity_id, before_json, after_json, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    user_id,
                    actor,
                    action,
                    entity_type,
                    str(entity_id),
                    _jdumps(before) if before is not None else None,
                    _jdumps(after) if after is not None else None,
                    now_utc_iso(),
                ),
            )

    def list_audit_log(self, limit: int = 100) -> list[dict[str, Any]]:
        return self.fetch_all("SELECT * FROM audit_log ORDER BY id DESC LIMIT ?", (limit,))

    def build_config_snapshot(self) -> dict[str, Any]:
        """Serialize all non-secret configuration tables for versioning and export."""
        settings_rows = self.fetch_all(
            "SELECT key, value_json FROM system_settings WHERE is_secret = 0 ORDER BY key"
        )
        categories = self.fetch_all("SELECT * FROM categories ORDER BY sort_order, id")
        sources = self.fetch_all(
            """
            SELECT slug, name, kind, url, tier, trust_weight, poll_interval_sec,
                   timeout_sec, enabled, topics_json, config_json
            FROM sources ORDER BY id
            """
        )
        rules = self.fetch_all(
            """
            SELECT r.id, r.user_id, r.name, c.slug AS topic_slug, r.enabled,
                   r.match_json, r.importance_json, r.delivery_json, r.schedule_json, r.snoozed_until
            FROM rules r LEFT JOIN categories c ON r.topic_id = c.id ORDER BY r.id
            """
        )
        series = self.fetch_all(
            """
            SELECT slug, name, asset_code, unit, label, providers_json,
                   tolerance_pct, min_providers, poll_interval_sec, enabled
            FROM numeric_series ORDER BY id
            """
        )
        triggers = self.fetch_all(
            """
            SELECT t.user_id, ns.slug AS series_slug, t.name, t.trigger_type,
                   t.threshold_value, t.window_minutes, t.cooldown_sec, t.channels_json,
                   t.template, t.enabled
            FROM numeric_triggers t JOIN numeric_series ns ON t.series_id = ns.id ORDER BY t.id
            """
        )
        digests = self.fetch_all("SELECT user_id, name, time_ist, topic_slug, channels_json, enabled FROM digest_schedule ORDER BY id")
        return {
            "settings": {r["key"]: _jloads(r["value_json"], None) for r in settings_rows},
            "categories": [
                {
                    "slug": c["slug"],
                    "parent_slug": next((p["slug"] for p in categories if p["id"] == c["parent_id"]), None),
                    "name": c["name"],
                    "emoji": c["emoji"],
                    "color": c["color"],
                    "description": c["description"],
                    "priority": c["priority"],
                    "enabled": bool(c["enabled"]),
                    "sort_order": c["sort_order"],
                }
                for c in categories
            ],
            "sources": [
                {
                    **{k: s[k] for k in ("slug", "name", "kind", "url", "tier", "trust_weight", "poll_interval_sec", "timeout_sec")},
                    "enabled": bool(s["enabled"]),
                    "topics": _jloads(s["topics_json"], []),
                    "config": _jloads(s["config_json"], {}),
                }
                for s in sources
            ],
            "rules": [
                {
                    "user_id": r["user_id"],
                    "name": r["name"],
                    "topic_slug": r["topic_slug"],
                    "enabled": bool(r["enabled"]),
                    "match": _jloads(r["match_json"], {}),
                    "importance": _jloads(r["importance_json"], {}),
                    "delivery": _jloads(r["delivery_json"], {}),
                    "schedule": _jloads(r["schedule_json"], {}),
                    "snoozed_until": r["snoozed_until"],
                }
                for r in rules
            ],
            "numeric_series": [
                {
                    **{k: s[k] for k in ("slug", "name", "asset_code", "unit", "label", "tolerance_pct", "min_providers", "poll_interval_sec")},
                    "enabled": bool(s["enabled"]),
                    "providers": _jloads(s["providers_json"], []),
                }
                for s in series
            ],
            "numeric_triggers": [
                {
                    **{k: t[k] for k in ("user_id", "series_slug", "name", "trigger_type", "threshold_value", "window_minutes", "cooldown_sec", "template")},
                    "channels": _jloads(t["channels_json"], ["telegram"]),
                    "enabled": bool(t["enabled"]),
                }
                for t in triggers
            ],
            "digests": [
                {
                    **{k: d[k] for k in ("user_id", "name", "time_ist", "topic_slug")},
                    "channels": _jloads(d["channels_json"], ["telegram"]),
                    "enabled": bool(d["enabled"]),
                }
                for d in digests
            ],
        }

    def save_config_snapshot(self, summary: str, actor: str = "system") -> int:
        snap = self.build_config_snapshot()
        row = self.fetch_one("SELECT COALESCE(MAX(version_num), 0) AS mx FROM config_versions")
        next_ver = int(row["mx"]) + 1 if row else 1
        with self.tx() as conn:
            conn.execute(
                """
                INSERT INTO config_versions (version_num, snapshot_json, summary, created_at, created_by)
                VALUES (?, ?, ?, ?, ?)
                """,
                (next_ver, _jdumps(snap), summary, now_utc_iso(), actor),
            )
        return next_ver

    def list_config_versions(self, limit: int = 30) -> list[dict[str, Any]]:
        return self.fetch_all(
            "SELECT id, version_num, summary, created_at, created_by FROM config_versions ORDER BY version_num DESC LIMIT ?",
            (limit,),
        )

    def apply_config_snapshot(self, snap: dict[str, Any], actor: str = "system", summary: str = "Restored snapshot") -> int:
        """Apply an exported/versioned snapshot transactionally and save a new version."""
        now = now_utc_iso()
        with self.tx() as conn:
            for k, v in snap.get("settings", {}).items():
                conn.execute(
                    """
                    INSERT INTO system_settings (key, value_json, is_secret, encrypted_value, updated_at, updated_by)
                    VALUES (?, ?, 0, '', ?, ?)
                    ON CONFLICT(key) DO UPDATE SET
                        value_json = excluded.value_json,
                        updated_at = excluded.updated_at,
                        updated_by = excluded.updated_by
                    WHERE is_secret = 0
                    """,
                    (k, _jdumps(v), now, actor),
                )
            # Categories: clear & re-insert preserving slug links cleanly
            conn.execute("DELETE FROM rules")
            conn.execute("DELETE FROM categories")
            slug_to_id: dict[str, int] = {}
            # Insert roots first, then children
            pending_cats = list(snap.get("categories", []))
            for _ in range(5):
                if not pending_cats:
                    break
                next_pending = []
                for cat in pending_cats:
                    pslug = cat.get("parent_slug")
                    if pslug and pslug not in slug_to_id:
                        next_pending.append(cat)
                        continue
                    cur = conn.execute(
                        """
                        INSERT INTO categories (parent_id, slug, name, emoji, color, description, priority, enabled, sort_order, created_at, updated_at)
                        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            slug_to_id.get(pslug) if pslug else None,
                            cat["slug"],
                            cat["name"],
                            cat.get("emoji", "📰"),
                            cat.get("color", "#38bdf8"),
                            cat.get("description", ""),
                            int(cat.get("priority", 50)),
                            1 if cat.get("enabled", False) else 0,
                            int(cat.get("sort_order", 0)),
                            now,
                            now,
                        ),
                    )
                    slug_to_id[cat["slug"]] = int(cur.lastrowid)
                pending_cats = next_pending

            # Sources: upsert by slug
            keep_slugs = set()
            for s in snap.get("sources", []):
                keep_slugs.add(s["slug"])
                conn.execute(
                    """
                    INSERT INTO sources (slug, name, kind, url, tier, trust_weight, poll_interval_sec,
                        timeout_sec, enabled, topics_json, config_json, created_at, updated_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(slug) DO UPDATE SET
                        name = excluded.name,
                        kind = excluded.kind,
                        url = excluded.url,
                        tier = excluded.tier,
                        trust_weight = excluded.trust_weight,
                        poll_interval_sec = excluded.poll_interval_sec,
                        timeout_sec = excluded.timeout_sec,
                        enabled = excluded.enabled,
                        topics_json = excluded.topics_json,
                        config_json = excluded.config_json,
                        updated_at = excluded.updated_at
                    """,
                    (
                        s["slug"],
                        s["name"],
                        s["kind"],
                        s["url"],
                        int(s["tier"]),
                        int(s.get("trust_weight", 75)),
                        int(s.get("poll_interval_sec", 120)),
                        int(s.get("timeout_sec", 12)),
                        1 if s.get("enabled", True) else 0,
                        _jdumps(s.get("topics", [])),
                        _jdumps(s.get("config", {})),
                        now,
                        now,
                    ),
                )
            if keep_slugs:
                placeholders = ",".join("?" for _ in keep_slugs)
                conn.execute(f"DELETE FROM sources WHERE slug NOT IN ({placeholders})", tuple(keep_slugs))

            # Rules
            for r in snap.get("rules", []):
                tid = slug_to_id.get(r.get("topic_slug") or "")
                conn.execute(
                    """
                    INSERT INTO rules (user_id, name, topic_id, enabled, match_json, importance_json,
                                       delivery_json, schedule_json, snoozed_until, created_at, updated_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        int(r.get("user_id", 1)),
                        r["name"],
                        tid,
                        1 if r.get("enabled", True) else 0,
                        _jdumps(r.get("match", {})),
                        _jdumps(r.get("importance", {})),
                        _jdumps(r.get("delivery", {})),
                        _jdumps(r.get("schedule", {})),
                        r.get("snoozed_until"),
                        now,
                        now,
                    ),
                )

            # Numeric series & triggers
            conn.execute("DELETE FROM numeric_triggers")
            series_slug_id: dict[str, int] = {}
            for ns in snap.get("numeric_series", []):
                conn.execute(
                    """
                    INSERT INTO numeric_series (slug, name, asset_code, unit, label, providers_json,
                                                tolerance_pct, min_providers, poll_interval_sec, enabled, created_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(slug) DO UPDATE SET
                        name = excluded.name,
                        asset_code = excluded.asset_code,
                        unit = excluded.unit,
                        label = excluded.label,
                        providers_json = excluded.providers_json,
                        tolerance_pct = excluded.tolerance_pct,
                        min_providers = excluded.min_providers,
                        poll_interval_sec = excluded.poll_interval_sec,
                        enabled = excluded.enabled
                    """,
                    (
                        ns["slug"],
                        ns["name"],
                        ns["asset_code"],
                        ns["unit"],
                        ns.get("label", ""),
                        _jdumps(ns.get("providers", [])),
                        float(ns.get("tolerance_pct", 0.3)),
                        int(ns.get("min_providers", 2)),
                        int(ns.get("poll_interval_sec", 60)),
                        1 if ns.get("enabled", True) else 0,
                        now,
                    ),
                )
                row_s = conn.execute("SELECT id FROM numeric_series WHERE slug = ?", (ns["slug"],)).fetchone()
                if row_s:
                    series_slug_id[ns["slug"]] = int(row_s[0])

            for t in snap.get("numeric_triggers", []):
                sid = series_slug_id.get(t["series_slug"])
                if not sid:
                    continue
                conn.execute(
                    """
                    INSERT INTO numeric_triggers (user_id, series_id, name, trigger_type, threshold_value,
                                                  window_minutes, cooldown_sec, channels_json, template, enabled)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        int(t.get("user_id", 1)),
                        sid,
                        t["name"],
                        t["trigger_type"],
                        float(t["threshold_value"]),
                        int(t.get("window_minutes", 60)),
                        int(t.get("cooldown_sec", 900)),
                        _jdumps(t.get("channels", ["telegram"])),
                        t.get("template", ""),
                        1 if t.get("enabled", True) else 0,
                    ),
                )

            if "digests" in snap:
                conn.execute("DELETE FROM digest_schedule")
                for d in snap["digests"]:
                    conn.execute(
                        """
                        INSERT INTO digest_schedule (user_id, name, time_ist, topic_slug, channels_json, enabled)
                        VALUES (?, ?, ?, ?, ?, ?)
                        """,
                        (
                            int(d.get("user_id", 1)),
                            d["name"],
                            d["time_ist"],
                            d.get("topic_slug"),
                            _jdumps(d.get("channels", ["telegram"])),
                            1 if d.get("enabled", True) else 0,
                        ),
                    )
        ver = self.save_config_snapshot(summary, actor=actor)
        self.record_audit(actor, "apply_snapshot", "config", str(ver), None, {"summary": summary})
        return ver

    def rollback_to_version(self, version_num: int, actor: str = "admin") -> int:
        row = self.fetch_one("SELECT snapshot_json FROM config_versions WHERE version_num = ?", (version_num,))
        if not row:
            raise ValueError(f"Config version {version_num} not found")
        snap = _jloads(row["snapshot_json"], {})
        return self.apply_config_snapshot(snap, actor=actor, summary=f"Rollback to v{version_num}")

    # ---- Categories ----

    def list_categories(self, enabled_only: bool = False) -> list[dict[str, Any]]:
        q = "SELECT * FROM categories"
        if enabled_only:
            q += " WHERE enabled = 1"
        q += " ORDER BY sort_order ASC, priority DESC, id ASC"
        return self.fetch_all(q)

    def get_category(self, category_id: int | None = None, slug: str | None = None) -> dict[str, Any] | None:
        if category_id is not None:
            return self.fetch_one("SELECT * FROM categories WHERE id = ?", (category_id,))
        if slug is not None:
            return self.fetch_one("SELECT * FROM categories WHERE slug = ?", (slug,))
        return None

    def upsert_category(self, data: dict[str, Any], actor: str = "admin") -> int:
        now = now_utc_iso()
        cid = data.get("id")
        if cid:
            before = self.get_category(category_id=cid)
            with self.tx() as conn:
                conn.execute(
                    """
                    UPDATE categories SET parent_id=?, slug=?, name=?, emoji=?, color=?,
                        description=?, priority=?, enabled=?, sort_order=?, updated_at=?
                    WHERE id=?
                    """,
                    (
                        data.get("parent_id"),
                        data["slug"],
                        data["name"],
                        data.get("emoji", "📰"),
                        data.get("color", "#38bdf8"),
                        data.get("description", ""),
                        int(data.get("priority", 50)),
                        1 if data.get("enabled", False) else 0,
                        int(data.get("sort_order", 0)),
                        now,
                        cid,
                    ),
                )
            self.record_audit(actor, "update_category", "category", str(cid), before, data)
            self.save_config_snapshot(f"Updated category {data['name']}", actor=actor)
            return int(cid)
        with self.tx() as conn:
            cur = conn.execute(
                """
                INSERT INTO categories (parent_id, slug, name, emoji, color, description, priority, enabled, sort_order, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    data.get("parent_id"),
                    data["slug"],
                    data["name"],
                    data.get("emoji", "📰"),
                    data.get("color", "#38bdf8"),
                    data.get("description", ""),
                    int(data.get("priority", 50)),
                    1 if data.get("enabled", False) else 0,
                    int(data.get("sort_order", 0)),
                    now,
                    now,
                ),
            )
            new_id = int(cur.lastrowid)
        self.record_audit(actor, "create_category", "category", str(new_id), None, data)
        self.save_config_snapshot(f"Created category {data['name']}", actor=actor)
        return new_id

    def toggle_category(self, category_id: int, enabled: bool, actor: str = "admin") -> None:
        cat = self.get_category(category_id=category_id)
        with self.tx() as conn:
            conn.execute(
                "UPDATE categories SET enabled = ?, updated_at = ? WHERE id = ?",
                (1 if enabled else 0, now_utc_iso(), category_id),
            )
        self.record_audit(
            actor,
            "toggle_category",
            "category",
            str(category_id),
            {"enabled": bool(cat["enabled"]) if cat else None},
            {"enabled": enabled},
        )
        self.save_config_snapshot(f"Toggled category {category_id} -> {enabled}", actor=actor)

    def delete_category(self, category_id: int, actor: str = "admin") -> None:
        cat = self.get_category(category_id=category_id)
        with self.tx() as conn:
            conn.execute("DELETE FROM categories WHERE id = ?", (category_id,))
        self.record_audit(actor, "delete_category", "category", str(category_id), cat, None)
        self.save_config_snapshot(f"Deleted category {cat['name'] if cat else category_id}", actor=actor)

    def merge_categories(self, source_id: int, target_id: int, actor: str = "admin") -> None:
        src = self.get_category(category_id=source_id)
        tgt = self.get_category(category_id=target_id)
        if not src or not tgt or source_id == target_id:
            raise ValueError("Invalid source or target category for merge")
        with self.tx() as conn:
            conn.execute("UPDATE rules SET topic_id = ? WHERE topic_id = ?", (target_id, source_id))
            conn.execute("UPDATE categories SET parent_id = ? WHERE parent_id = ?", (target_id, source_id))
            conn.execute("DELETE FROM categories WHERE id = ?", (source_id,))
        self.record_audit(actor, "merge_categories", "category", f"{source_id}->{target_id}", src, tgt)
        self.save_config_snapshot(f"Merged {src['name']} into {tgt['name']}", actor=actor)

    # ---- Sources ----

    def list_sources(self, enabled_only: bool = False) -> list[dict[str, Any]]:
        q = "SELECT * FROM sources"
        if enabled_only:
            q += " WHERE enabled = 1"
        q += " ORDER BY tier ASC, trust_weight DESC, id ASC"
        rows = self.fetch_all(q)
        for r in rows:
            r["topics"] = _jloads(r["topics_json"], [])
            r["config"] = _jloads(r["config_json"], {})
        return rows

    def get_source(self, source_id: int | None = None, slug: str | None = None) -> dict[str, Any] | None:
        row = (
            self.fetch_one("SELECT * FROM sources WHERE id = ?", (source_id,))
            if source_id is not None
            else self.fetch_one("SELECT * FROM sources WHERE slug = ?", (slug,))
        )
        if row:
            row["topics"] = _jloads(row["topics_json"], [])
            row["config"] = _jloads(row["config_json"], {})
        return row

    def upsert_source(self, data: dict[str, Any], actor: str = "admin") -> int:
        now = now_utc_iso()
        sid = data.get("id")
        topics_json = _jdumps(data.get("topics", []))
        config_json = _jdumps(data.get("config", {}))
        if sid:
            before = self.get_source(source_id=sid)
            with self.tx() as conn:
                conn.execute(
                    """
                    UPDATE sources SET slug=?, name=?, kind=?, url=?, tier=?, trust_weight=?,
                        poll_interval_sec=?, timeout_sec=?, enabled=?, topics_json=?,
                        config_json=?, updated_at=?
                    WHERE id=?
                    """,
                    (
                        data["slug"],
                        data["name"],
                        data["kind"],
                        data["url"],
                        int(data["tier"]),
                        int(data.get("trust_weight", 75)),
                        int(data.get("poll_interval_sec", 120)),
                        int(data.get("timeout_sec", 12)),
                        1 if data.get("enabled", True) else 0,
                        topics_json,
                        config_json,
                        now,
                        sid,
                    ),
                )
            self.record_audit(actor, "update_source", "source", str(sid), before, data)
            self.save_config_snapshot(f"Updated source {data['name']}", actor=actor)
            return int(sid)
        with self.tx() as conn:
            cur = conn.execute(
                """
                INSERT INTO sources (slug, name, kind, url, tier, trust_weight, poll_interval_sec,
                    timeout_sec, enabled, topics_json, config_json, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    data["slug"],
                    data["name"],
                    data["kind"],
                    data["url"],
                    int(data["tier"]),
                    int(data.get("trust_weight", 75)),
                    int(data.get("poll_interval_sec", 120)),
                    int(data.get("timeout_sec", 12)),
                    1 if data.get("enabled", True) else 0,
                    topics_json,
                    config_json,
                    now,
                    now,
                ),
            )
            new_id = int(cur.lastrowid)
        self.record_audit(actor, "create_source", "source", str(new_id), None, data)
        self.save_config_snapshot(f"Added source {data['name']}", actor=actor)
        return new_id

    def delete_source(self, source_id: int, actor: str = "admin") -> None:
        src = self.get_source(source_id=source_id)
        with self.tx() as conn:
            conn.execute("DELETE FROM sources WHERE id = ?", (source_id,))
        self.record_audit(actor, "delete_source", "source", str(source_id), src, None)
        self.save_config_snapshot(f"Deleted source {src['name'] if src else source_id}", actor=actor)

    def record_source_fetch(
        self,
        source_id: int,
        *,
        status_code: int | None,
        latency_ms: int,
        items_fetched: int,
        error: str = "",
        etag: str | None = None,
        last_modified: str | None = None,
        circuit_open_minutes: int = 15,
        auto_disable_threshold: int = 10,
    ) -> bool:
        """Update source telemetry; return True if newly auto-disabled."""
        now = now_utc()
        now_iso = now.isoformat()
        src = self.get_source(source_id=source_id)
        if not src:
            return False
        newly_auto_disabled = False
        with self.tx() as conn:
            conn.execute(
                """
                INSERT INTO source_fetch_logs (source_id, status_code, latency_ms, items_fetched, error, created_at)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (source_id, status_code, latency_ms, items_fetched, error[:500], now_iso),
            )
            cutoff_24h = (now - timedelta(hours=24)).isoformat()
            cnt_row = conn.execute(
                "SELECT COUNT(*) FROM articles WHERE source_id = ? AND fetched_at >= ?",
                (source_id, cutoff_24h),
            ).fetchone()
            items_24h = int(cnt_row[0]) if cnt_row else 0
            if not error:
                conn.execute(
                    """
                    UPDATE sources SET
                        last_success_at=?, last_error='', consecutive_failures=0,
                        circuit_open_until=NULL, latency_ms=?, items_last_24h=?,
                        etag=COALESCE(?, etag), last_modified=COALESCE(?, last_modified),
                        updated_at=?
                    WHERE id=?
                    """,
                    (now_iso, latency_ms, items_24h, etag, last_modified, now_iso, source_id),
                )
            else:
                fails = int(src["consecutive_failures"]) + 1
                open_until = None
                if fails >= 3:
                    backoff_min = min(circuit_open_minutes * (2 ** min(fails - 3, 3)), 120)
                    open_until = (now + timedelta(minutes=backoff_min)).isoformat()
                auto_dis = 1 if fails >= auto_disable_threshold else int(src["auto_disabled"])
                enabled = 0 if fails >= auto_disable_threshold else int(src["enabled"])
                if auto_dis == 1 and int(src["auto_disabled"]) == 0:
                    newly_auto_disabled = True
                conn.execute(
                    """
                    UPDATE sources SET
                        last_error_at=?, last_error=?, consecutive_failures=?,
                        circuit_open_until=?, latency_ms=?, items_last_24h=?,
                        auto_disabled=?, enabled=?, updated_at=?
                    WHERE id=?
                    """,
                    (now_iso, error[:500], fails, open_until, latency_ms, items_24h, auto_dis, enabled, now_iso, source_id),
                )
        return newly_auto_disabled

    def list_source_logs(self, source_id: int | None = None, limit: int = 50) -> list[dict[str, Any]]:
        if source_id is not None:
            return self.fetch_all(
                "SELECT l.*, s.name AS source_name FROM source_fetch_logs l JOIN sources s ON l.source_id=s.id WHERE l.source_id=? ORDER BY l.id DESC LIMIT ?",
                (source_id, limit),
            )
        return self.fetch_all(
            "SELECT l.*, s.name AS source_name FROM source_fetch_logs l JOIN sources s ON l.source_id=s.id ORDER BY l.id DESC LIMIT ?",
            (limit,),
        )

    # ---- Rules ----

    def list_rules(self, user_id: int = 1, enabled_only: bool = False) -> list[dict[str, Any]]:
        q = """
            SELECT r.*, c.slug AS topic_slug, c.name AS topic_name, c.enabled AS topic_enabled
            FROM rules r LEFT JOIN categories c ON r.topic_id = c.id
            WHERE r.user_id = ?
        """
        if enabled_only:
            q += " AND r.enabled = 1"
        q += " ORDER BY r.id ASC"
        rows = self.fetch_all(q, (user_id,))
        for r in rows:
            r["match"] = _jloads(r["match_json"], {})
            r["importance"] = _jloads(r["importance_json"], {})
            r["delivery"] = _jloads(r["delivery_json"], {})
            r["schedule"] = _jloads(r["schedule_json"], {})
        return rows

    def get_rule(self, rule_id: int) -> dict[str, Any] | None:
        r = self.fetch_one(
            """
            SELECT r.*, c.slug AS topic_slug, c.name AS topic_name, c.enabled AS topic_enabled
            FROM rules r LEFT JOIN categories c ON r.topic_id = c.id
            WHERE r.id = ?
            """,
            (rule_id,),
        )
        if r:
            r["match"] = _jloads(r["match_json"], {})
            r["importance"] = _jloads(r["importance_json"], {})
            r["delivery"] = _jloads(r["delivery_json"], {})
            r["schedule"] = _jloads(r["schedule_json"], {})
        return r

    def upsert_rule(self, data: dict[str, Any], actor: str = "admin", user_id: int = 1) -> int:
        now = now_utc_iso()
        rid = data.get("id")
        topic_id = data.get("topic_id")
        if not topic_id and data.get("topic_slug"):
            cat = self.get_category(slug=data["topic_slug"])
            topic_id = cat["id"] if cat else None
        args = (
            user_id,
            data["name"],
            topic_id,
            1 if data.get("enabled", True) else 0,
            _jdumps(data.get("match", {})),
            _jdumps(data.get("importance", {})),
            _jdumps(data.get("delivery", {})),
            _jdumps(data.get("schedule", {})),
            data.get("snoozed_until"),
        )
        if rid:
            before = self.get_rule(int(rid))
            with self.tx() as conn:
                conn.execute(
                    """
                    UPDATE rules SET user_id=?, name=?, topic_id=?, enabled=?, match_json=?,
                        importance_json=?, delivery_json=?, schedule_json=?, snoozed_until=?, updated_at=?
                    WHERE id=?
                    """,
                    (*args, now, int(rid)),
                )
            self.record_audit(actor, "update_rule", "rule", str(rid), before, data)
            self.save_config_snapshot(f"Updated rule {data['name']}", actor=actor)
            return int(rid)
        with self.tx() as conn:
            cur = conn.execute(
                """
                INSERT INTO rules (user_id, name, topic_id, enabled, match_json, importance_json,
                                   delivery_json, schedule_json, snoozed_until, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (*args, now, now),
            )
            new_id = int(cur.lastrowid)
        self.record_audit(actor, "create_rule", "rule", str(new_id), None, data)
        self.save_config_snapshot(f"Created rule {data['name']}", actor=actor)
        return new_id

    def delete_rule(self, rule_id: int, actor: str = "admin") -> None:
        r = self.get_rule(rule_id)
        with self.tx() as conn:
            conn.execute("DELETE FROM rules WHERE id = ?", (rule_id,))
        self.record_audit(actor, "delete_rule", "rule", str(rule_id), r, None)
        self.save_config_snapshot(f"Deleted rule {r['name'] if r else rule_id}", actor=actor)

    # ---- Articles, Clusters, Search ----

    def get_article_by_canonical(self, canonical_url: str) -> dict[str, Any] | None:
        return self.fetch_one("SELECT * FROM articles WHERE canonical_url = ?", (canonical_url,))

    def list_recent_articles(
        self,
        *,
        hours: int = 48,
        topic: str | None = None,
        tier: int | None = None,
        verification: str | None = None,
        limit: int = 100,
    ) -> list[dict[str, Any]]:
        cutoff = (now_utc() - timedelta(hours=hours)).isoformat()
        clauses = ["fetched_at >= ?"]
        params: list[Any] = [cutoff]
        if tier is not None:
            clauses.append("source_tier = ?")
            params.append(tier)
        if verification:
            clauses.append("verification_status = ?")
            params.append(verification)
        if topic:
            clauses.append("matched_topics_json LIKE ?")
            params.append(f'%"{topic}"%')
        where = " AND ".join(clauses)
        params.append(limit)
        return self.fetch_all(
            f"SELECT * FROM articles WHERE {where} ORDER BY published_at DESC, id DESC LIMIT ?",
            tuple(params),
        )

    def search_articles_fts(self, query: str, limit: int = 20, verified_only: bool = True) -> list[dict[str, Any]]:
        stopwords = {"what", "is", "the", "latest", "news", "on", "about", "for", "in", "today", "of", "to", "a", "an", "any", "tell", "me", "and"}
        tokens = [w for w in query.replace('"', " ").split() if len(w) >= 2 and w.lower() not in stopwords]
        if not tokens:
            tokens = [w for w in query.replace('"', " ").split() if len(w) >= 2]
        if not tokens:
            return []
        fts_query = " AND ".join(f'"{tok}"' for tok in tokens[:8])
        ver_sql = "AND a.verification_status IN ('confirmed', 'developing')" if verified_only else ""
        try:
            return self.fetch_all(
                f"""
                SELECT a.* FROM articles a
                JOIN articles_fts f ON a.id = f.rowid
                WHERE articles_fts MATCH ? {ver_sql}
                ORDER BY a.importance_score DESC, a.published_at DESC
                LIMIT ?
                """,
                (fts_query, limit),
            )
        except sqlite3.OperationalError:
            like = f"%{query.strip()}%"
            return self.fetch_all(
                f"""
                SELECT * FROM articles a
                WHERE (a.title LIKE ? OR a.summary LIKE ?) {ver_sql}
                ORDER BY a.published_at DESC LIMIT ?
                """,
                (like, like, limit),
            )

    def insert_article(self, data: dict[str, Any]) -> int:
        with self.tx() as conn:
            cur = conn.execute(
                """
                INSERT INTO articles (
                    canonical_url, url, source_id, source_name, source_domain, source_tier,
                    title, summary, raw_text, language, published_at, fetched_at, content_hash,
                    wire_origin, cluster_id, entities_json, event_type, matched_topics_json,
                    verification_status, importance_score, score_breakdown_json, suppression_reason,
                    is_opinion, is_rumour
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    data["canonical_url"],
                    data["url"],
                    data.get("source_id"),
                    data["source_name"],
                    data.get("source_domain", ""),
                    int(data["source_tier"]),
                    data["title"],
                    data.get("summary", ""),
                    data.get("raw_text", ""),
                    data.get("language", "en"),
                    data["published_at"],
                    data["fetched_at"],
                    data.get("content_hash", ""),
                    data.get("wire_origin", ""),
                    data.get("cluster_id"),
                    _jdumps(data.get("entities", [])),
                    data.get("event_type", "general"),
                    _jdumps(data.get("matched_topics", [])),
                    data.get("verification_status", "unverified"),
                    int(data.get("importance_score", 0)),
                    _jdumps(data.get("score_breakdown", {})),
                    data.get("suppression_reason", ""),
                    1 if data.get("is_opinion") else 0,
                    1 if data.get("is_rumour") else 0,
                ),
            )
            return int(cur.lastrowid)

    def update_article_analysis(
        self,
        article_id: int,
        *,
        cluster_id: int,
        verification_status: str,
        importance_score: int,
        score_breakdown: dict[str, Any],
        suppression_reason: str = "",
    ) -> None:
        with self.tx() as conn:
            conn.execute(
                """
                UPDATE articles SET cluster_id=?, verification_status=?, importance_score=?,
                    score_breakdown_json=?, suppression_reason=?
                WHERE id=?
                """,
                (
                    cluster_id,
                    verification_status,
                    importance_score,
                    _jdumps(score_breakdown),
                    suppression_reason,
                    article_id,
                ),
            )

    def list_recent_clusters(self, hours: int = 48, limit: int = 100) -> list[dict[str, Any]]:
        cutoff = (now_utc() - timedelta(hours=hours)).isoformat()
        rows = self.fetch_all(
            "SELECT * FROM clusters WHERE updated_at >= ? ORDER BY importance_score DESC, updated_at DESC LIMIT ?",
            (cutoff, limit),
        )
        for c in rows:
            c["source_domains"] = _jloads(c["source_domains_json"], [])
            c["wire_sources"] = _jloads(c["wire_sources_json"], [])
        return rows

    def get_cluster_articles(self, cluster_id: int) -> list[dict[str, Any]]:
        return self.fetch_all(
            "SELECT * FROM articles WHERE cluster_id = ? ORDER BY source_tier ASC, published_at ASC",
            (cluster_id,),
        )

    def create_cluster(self, data: dict[str, Any]) -> int:
        now = now_utc_iso()
        with self.tx() as conn:
            cur = conn.execute(
                """
                INSERT INTO clusters (
                    representative_article_id, headline, topic_slug, event_type,
                    verification_status, source_domains_json, wire_sources_json,
                    tier1_count, tier2_count, tier3_count, importance_score, alert_level,
                    update_count, last_alerted_at, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    data.get("representative_article_id"),
                    data["headline"],
                    data.get("topic_slug", ""),
                    data.get("event_type", "general"),
                    data.get("verification_status", "unverified"),
                    _jdumps(data.get("source_domains", [])),
                    _jdumps(data.get("wire_sources", [])),
                    int(data.get("tier1_count", 0)),
                    int(data.get("tier2_count", 0)),
                    int(data.get("tier3_count", 0)),
                    int(data.get("importance_score", 0)),
                    data.get("alert_level", "none"),
                    int(data.get("update_count", 0)),
                    data.get("last_alerted_at"),
                    now,
                    now,
                ),
            )
            return int(cur.lastrowid)

    def update_cluster(self, cluster_id: int, data: dict[str, Any]) -> None:
        with self.tx() as conn:
            conn.execute(
                """
                UPDATE clusters SET
                    representative_article_id=COALESCE(?, representative_article_id),
                    headline=COALESCE(?, headline),
                    topic_slug=COALESCE(?, topic_slug),
                    event_type=COALESCE(?, event_type),
                    verification_status=?,
                    source_domains_json=?,
                    wire_sources_json=?,
                    tier1_count=?, tier2_count=?, tier3_count=?,
                    importance_score=?, alert_level=?,
                    update_count=?, last_alerted_at=COALESCE(?, last_alerted_at),
                    updated_at=?
                WHERE id=?
                """,
                (
                    data.get("representative_article_id"),
                    data.get("headline"),
                    data.get("topic_slug"),
                    data.get("event_type"),
                    data["verification_status"],
                    _jdumps(data["source_domains"]),
                    _jdumps(data["wire_sources"]),
                    int(data["tier1_count"]),
                    int(data["tier2_count"]),
                    int(data["tier3_count"]),
                    int(data["importance_score"]),
                    data["alert_level"],
                    int(data.get("update_count", 0)),
                    data.get("last_alerted_at"),
                    now_utc_iso(),
                    cluster_id,
                ),
            )

    # ---- Numeric Series, Ticks, Triggers ----

    def list_numeric_series(self, enabled_only: bool = False) -> list[dict[str, Any]]:
        q = "SELECT * FROM numeric_series"
        if enabled_only:
            q += " WHERE enabled = 1"
        q += " ORDER BY id ASC"
        rows = self.fetch_all(q)
        for r in rows:
            r["providers"] = _jloads(r["providers_json"], [])
        return rows

    def get_numeric_series(self, series_id: int | None = None, slug: str | None = None) -> dict[str, Any] | None:
        r = (
            self.fetch_one("SELECT * FROM numeric_series WHERE id = ?", (series_id,))
            if series_id is not None
            else self.fetch_one("SELECT * FROM numeric_series WHERE slug = ?", (slug,))
        )
        if r:
            r["providers"] = _jloads(r["providers_json"], [])
        return r

    def upsert_numeric_series(self, data: dict[str, Any], actor: str = "admin") -> int:
        now = now_utc_iso()
        sid = data.get("id")
        if sid:
            with self.tx() as conn:
                conn.execute(
                    """
                    UPDATE numeric_series SET slug=?, name=?, asset_code=?, unit=?, label=?,
                        providers_json=?, tolerance_pct=?, min_providers=?, poll_interval_sec=?, enabled=?
                    WHERE id=?
                    """,
                    (
                        data["slug"],
                        data["name"],
                        data["asset_code"],
                        data["unit"],
                        data.get("label", ""),
                        _jdumps(data.get("providers", [])),
                        float(data.get("tolerance_pct", 0.3)),
                        int(data.get("min_providers", 2)),
                        int(data.get("poll_interval_sec", 60)),
                        1 if data.get("enabled", True) else 0,
                        sid,
                    ),
                )
            self.save_config_snapshot(f"Updated series {data['name']}", actor=actor)
            return int(sid)
        with self.tx() as conn:
            cur = conn.execute(
                """
                INSERT INTO numeric_series (slug, name, asset_code, unit, label, providers_json,
                                            tolerance_pct, min_providers, poll_interval_sec, enabled, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    data["slug"],
                    data["name"],
                    data["asset_code"],
                    data["unit"],
                    data.get("label", ""),
                    _jdumps(data.get("providers", [])),
                    float(data.get("tolerance_pct", 0.3)),
                    int(data.get("min_providers", 2)),
                    int(data.get("poll_interval_sec", 60)),
                    1 if data.get("enabled", True) else 0,
                    now,
                ),
            )
            new_id = int(cur.lastrowid)
        self.save_config_snapshot(f"Added series {data['name']}", actor=actor)
        return new_id

    def record_price_tick(
        self,
        series_id: int,
        *,
        value: float,
        unit: str,
        verified: bool,
        discrepancy_pct: float,
        provider_values: dict[str, Any],
        note: str = "",
        recorded_at: str | None = None,
    ) -> int:
        with self.tx() as conn:
            cur = conn.execute(
                """
                INSERT INTO price_ticks (series_id, value, unit, verified, discrepancy_pct,
                                         provider_values_json, note, recorded_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    series_id,
                    float(value),
                    unit,
                    1 if verified else 0,
                    float(discrepancy_pct),
                    _jdumps(provider_values),
                    note,
                    recorded_at or now_utc_iso(),
                ),
            )
            return int(cur.lastrowid)

    def list_price_ticks(self, series_id: int, minutes: int | None = None, limit: int = 120) -> list[dict[str, Any]]:
        if minutes is not None:
            cutoff = (now_utc() - timedelta(minutes=minutes)).isoformat()
            return self.fetch_all(
                "SELECT * FROM price_ticks WHERE series_id = ? AND recorded_at >= ? ORDER BY recorded_at DESC LIMIT ?",
                (series_id, cutoff, limit),
            )
        return self.fetch_all(
            "SELECT * FROM price_ticks WHERE series_id = ? ORDER BY recorded_at DESC LIMIT ?",
            (series_id, limit),
        )

    def list_numeric_triggers(self, series_id: int | None = None, enabled_only: bool = False) -> list[dict[str, Any]]:
        clauses = []
        params: list[Any] = []
        if series_id is not None:
            clauses.append("t.series_id = ?")
            params.append(series_id)
        if enabled_only:
            clauses.append("t.enabled = 1")
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        rows = self.fetch_all(
            f"""
            SELECT t.*, ns.slug AS series_slug, ns.name AS series_name, ns.unit AS series_unit, ns.label AS series_label
            FROM numeric_triggers t JOIN numeric_series ns ON t.series_id = ns.id
            {where} ORDER BY t.id ASC
            """,
            tuple(params),
        )
        for r in rows:
            r["channels"] = _jloads(r["channels_json"], ["telegram"])
        return rows

    def upsert_numeric_trigger(self, data: dict[str, Any], actor: str = "admin", user_id: int = 1) -> int:
        tid = data.get("id")
        if tid:
            with self.tx() as conn:
                conn.execute(
                    """
                    UPDATE numeric_triggers SET series_id=?, name=?, trigger_type=?, threshold_value=?,
                        window_minutes=?, cooldown_sec=?, channels_json=?, template=?, enabled=?
                    WHERE id=?
                    """,
                    (
                        int(data["series_id"]),
                        data["name"],
                        data["trigger_type"],
                        float(data["threshold_value"]),
                        int(data.get("window_minutes", 60)),
                        int(data.get("cooldown_sec", 900)),
                        _jdumps(data.get("channels", ["telegram"])),
                        data.get("template", ""),
                        1 if data.get("enabled", True) else 0,
                        int(tid),
                    ),
                )
            self.save_config_snapshot(f"Updated trigger {data['name']}", actor=actor)
            return int(tid)
        with self.tx() as conn:
            cur = conn.execute(
                """
                INSERT INTO numeric_triggers (user_id, series_id, name, trigger_type, threshold_value,
                                              window_minutes, cooldown_sec, channels_json, template, enabled)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    user_id,
                    int(data["series_id"]),
                    data["name"],
                    data["trigger_type"],
                    float(data["threshold_value"]),
                    int(data.get("window_minutes", 60)),
                    int(data.get("cooldown_sec", 900)),
                    _jdumps(data.get("channels", ["telegram"])),
                    data.get("template", ""),
                    1 if data.get("enabled", True) else 0,
                ),
            )
            new_id = int(cur.lastrowid)
        self.save_config_snapshot(f"Added trigger {data['name']}", actor=actor)
        return new_id

    def delete_numeric_trigger(self, trigger_id: int, actor: str = "admin") -> None:
        with self.tx() as conn:
            conn.execute("DELETE FROM numeric_triggers WHERE id = ?", (trigger_id,))
        self.record_audit(actor, "delete_trigger", "numeric_trigger", str(trigger_id), None, None)
        self.save_config_snapshot(f"Deleted numeric trigger {trigger_id}", actor=actor)

    def mark_trigger_fired(self, trigger_id: int) -> None:
        with self.tx() as conn:
            conn.execute(
                "UPDATE numeric_triggers SET last_triggered_at = ? WHERE id = ?",
                (now_utc_iso(), trigger_id),
            )

    # ---- Alerts & Deliveries ----

    def create_alert_idempotent(self, data: dict[str, Any]) -> int | None:
        """Insert an alert if dedupe_key does not yet exist; return alert_id or None if duplicate."""
        now = now_utc_iso()
        with self.tx() as conn:
            try:
                cur = conn.execute(
                    """
                    INSERT INTO alerts (
                        user_id, dedupe_key, cluster_id, trigger_id, topic_slug, alert_level,
                        headline, body_text, explanation_json, channels_json, status, update_seq, created_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        int(data.get("user_id", 1)),
                        data["dedupe_key"],
                        data.get("cluster_id"),
                        data.get("trigger_id"),
                        data.get("topic_slug", ""),
                        data.get("alert_level", "normal"),
                        data["headline"],
                        data["body_text"],
                        _jdumps(data.get("explanation", {})),
                        _jdumps(data.get("channels", ["telegram"])),
                        data.get("status", "pending"),
                        int(data.get("update_seq", 1)),
                        now,
                    ),
                )
                alert_id = int(cur.lastrowid)
                for ch in data.get("channels", ["telegram"]):
                    conn.execute(
                        """
                        INSERT OR IGNORE INTO alert_deliveries (alert_id, channel, status)
                        VALUES (?, ?, 'pending')
                        """,
                        (alert_id, ch),
                    )
                return alert_id
            except sqlite3.IntegrityError:
                return None

    def list_alerts(self, status: str | None = None, limit: int = 50) -> list[dict[str, Any]]:
        if status:
            rows = self.fetch_all(
                "SELECT * FROM alerts WHERE status = ? ORDER BY id DESC LIMIT ?", (status, limit)
            )
        else:
            rows = self.fetch_all("SELECT * FROM alerts ORDER BY id DESC LIMIT ?", (limit,))
        for r in rows:
            r["explanation"] = _jloads(r["explanation_json"], {})
            r["channels"] = _jloads(r["channels_json"], [])
            r["deliveries"] = []
            r["delivery_error"] = ""
        if rows:
            ids = [int(r["id"]) for r in rows]
            placeholders = ",".join("?" for _ in ids)
            d_rows = self.fetch_all(
                f"SELECT alert_id, channel, status, last_error FROM alert_deliveries WHERE alert_id IN ({placeholders})",
                tuple(ids),
            )
            by_aid: dict[int, list[dict[str, Any]]] = {}
            for d in d_rows:
                by_aid.setdefault(int(d["alert_id"]), []).append(d)
            for r in rows:
                ds = by_aid.get(int(r["id"]), [])
                r["deliveries"] = ds
                errs = [
                    f"{d['channel']}: {d['last_error']}"
                    for d in ds
                    if d.get("status") in ("failed", "skipped") and d.get("last_error")
                ]
                r["delivery_error"] = "; ".join(errs)
        return rows

    def get_alert(self, alert_id: int) -> dict[str, Any] | None:
        r = self.fetch_one("SELECT * FROM alerts WHERE id = ?", (alert_id,))
        if r:
            r["explanation"] = _jloads(r["explanation_json"], {})
            r["channels"] = _jloads(r["channels_json"], [])
        return r

    def count_sent_alerts(self, *, hours: int, topic_slug: str | None = None) -> int:
        cutoff = (now_utc() - timedelta(hours=hours)).isoformat()
        if topic_slug:
            row = self.fetch_one(
                "SELECT COUNT(*) AS cnt FROM alerts WHERE status = 'sent' AND topic_slug = ? AND created_at >= ?",
                (topic_slug, cutoff),
            )
        else:
            row = self.fetch_one(
                "SELECT COUNT(*) AS cnt FROM alerts WHERE status = 'sent' AND created_at >= ?",
                (cutoff,),
            )
        return int(row["cnt"]) if row else 0

    def update_delivery_status(
        self,
        alert_id: int,
        channel: str,
        *,
        status: str,
        external_message_id: str = "",
        error: str = "",
    ) -> None:
        now = now_utc_iso()
        with self.tx() as conn:
            conn.execute(
                """
                INSERT INTO alert_deliveries (alert_id, channel, status, external_message_id, attempt_count, last_error, sent_at)
                VALUES (?, ?, ?, ?, 1, ?, ?)
                ON CONFLICT(alert_id, channel) DO UPDATE SET
                    status = excluded.status,
                    external_message_id = CASE WHEN excluded.external_message_id != '' THEN excluded.external_message_id ELSE alert_deliveries.external_message_id END,
                    attempt_count = alert_deliveries.attempt_count + 1,
                    last_error = excluded.last_error,
                    sent_at = CASE WHEN excluded.status = 'sent' THEN excluded.sent_at ELSE alert_deliveries.sent_at END
                """,
                (alert_id, channel, status, external_message_id, error[:500], now if status == "sent" else None),
            )

    def mark_alert_status(self, alert_id: int, status: str) -> None:
        with self.tx() as conn:
            conn.execute(
                "UPDATE alerts SET status = ?, sent_at = CASE WHEN ? = 'sent' THEN ? ELSE sent_at END WHERE id = ?",
                (status, status, now_utc_iso(), alert_id),
            )

    # ---- Feedback & Channel State ----

    def adjust_feedback_weight(
        self,
        *,
        dimension: str,
        key: str,
        delta: float,
        positive: bool,
        alert_id: int | None,
        reason: str,
        user_id: int = 1,
    ) -> None:
        now = now_utc_iso()
        with self.tx() as conn:
            conn.execute(
                """
                INSERT INTO feedback_weights (user_id, dimension, key, weight_delta, positive_count, negative_count, source_alert_id, reason, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(user_id, dimension, key) DO UPDATE SET
                    weight_delta = MAX(-30.0, MIN(30.0, feedback_weights.weight_delta + excluded.weight_delta)),
                    positive_count = feedback_weights.positive_count + excluded.positive_count,
                    negative_count = feedback_weights.negative_count + excluded.negative_count,
                    source_alert_id = excluded.source_alert_id,
                    reason = excluded.reason,
                    updated_at = excluded.updated_at
                """,
                (user_id, dimension, key.lower(), delta, 1 if positive else 0, 0 if positive else 1, alert_id, reason, now),
            )

    def list_feedback_weights(self, user_id: int = 1) -> list[dict[str, Any]]:
        return self.fetch_all(
            "SELECT * FROM feedback_weights WHERE user_id = ? ORDER BY updated_at DESC",
            (user_id,),
        )

    def record_inbound_once(self, channel: str, external_id: str, sender: str, text: str) -> bool:
        """Record an inbound message idempotently; returns False if already processed."""
        with self.tx() as conn:
            try:
                conn.execute(
                    """
                    INSERT INTO inbound_messages (channel, external_id, sender, text, processed_at)
                    VALUES (?, ?, ?, ?, ?)
                    """,
                    (channel, external_id, sender, text, now_utc_iso()),
                )
                return True
            except sqlite3.IntegrityError:
                return False

    def touch_channel_inbound(self, channel: str) -> None:
        now = now_utc_iso()
        with self.tx() as conn:
            conn.execute(
                """
                INSERT INTO channel_state (channel, enabled, last_inbound_at)
                VALUES (?, 1, ?)
                ON CONFLICT(channel) DO UPDATE SET last_inbound_at = excluded.last_inbound_at
                """,
                (channel, now),
            )

    def get_channel_state(self, channel: str) -> dict[str, Any]:
        row = self.fetch_one("SELECT * FROM channel_state WHERE channel = ?", (channel,))
        if row:
            return row
        with self.tx() as conn:
            conn.execute("INSERT OR IGNORE INTO channel_state (channel) VALUES (?)", (channel,))
        return self.fetch_one("SELECT * FROM channel_state WHERE channel = ?", (channel,)) or {"channel": channel}

    def increment_channel_usage(self, channel: str, *, kind: str, month_key: str) -> int:
        state = self.get_channel_state(channel)
        reset = state.get("month_key") != month_key
        svc = 0 if reset else int(state.get("monthly_service_count", 0))
        tpl = 0 if reset else int(state.get("monthly_template_count", 0))
        if kind == "service":
            svc += 1
        elif kind == "template":
            tpl += 1
        with self.tx() as conn:
            conn.execute(
                """
                UPDATE channel_state
                SET month_key=?, monthly_service_count=?, monthly_template_count=?,
                    last_health_ok_at=?, last_error=''
                WHERE channel=?
                """,
                (month_key, svc, tpl, now_utc_iso(), channel),
            )
        return svc + tpl
