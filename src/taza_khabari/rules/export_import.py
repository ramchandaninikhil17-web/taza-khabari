"""Configuration YAML/JSON export, import, and versioned undo/rollback."""

from __future__ import annotations

import json
from typing import Any

import yaml

from taza_khabari.db.repository import Repository


def export_config_dict(repo: Repository) -> dict[str, Any]:
    """Return full non-secret configuration snapshot."""
    return repo.build_config_snapshot()


def export_config_json(repo: Repository) -> str:
    """Export current configuration as formatted JSON (secrets omitted)."""
    return json.dumps(export_config_dict(repo), indent=2, ensure_ascii=False)


def export_config_yaml(repo: Repository) -> str:
    """Export current configuration as formatted YAML (secrets omitted)."""
    return yaml.safe_dump(export_config_dict(repo), sort_keys=False, allow_unicode=True)


def import_config_text(
    repo: Repository,
    raw_text: str,
    *,
    actor: str = "admin",
) -> int:
    """Parse YAML or JSON config snapshot, validate, and apply atomically."""
    txt = (raw_text or "").strip()
    if not txt:
        raise ValueError("Configuration payload is empty")
    try:
        data = json.loads(txt) if txt.startswith("{") else yaml.safe_load(txt)
    except Exception as exc:
        raise ValueError(f"Invalid YAML/JSON format: {exc}") from exc

    if not isinstance(data, dict):
        raise ValueError("Configuration root must be a YAML/JSON object")
    required_keys = {"categories", "sources"}
    if not required_keys.issubset(data.keys()):
        raise ValueError("Configuration must contain 'categories' and 'sources' sections")

    return repo.apply_config_snapshot(data, actor=actor, summary="Imported configuration")


def undo_last_change(repo: Repository, target_version: int | None = None, *, actor: str = "admin") -> int:
    """Roll back configuration to specified version or the previous version before latest."""
    versions = repo.list_config_versions(limit=10)
    if target_version is None:
        if len(versions) < 2:
            raise ValueError("No earlier configuration version available to undo")
        target_version = int(versions[1]["version_num"])
    return repo.rollback_to_version(target_version, actor=actor)
