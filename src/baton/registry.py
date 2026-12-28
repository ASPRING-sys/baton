"""Data-only registry. Snapshot native bindings once per process, before model types load."""
from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field


class NativeReplacement(BaseModel):
    """Replace model facts only. The native executable and policy stay with the role."""

    model_config = ConfigDict(extra="forbid")

    replaces: str = Field(min_length=1)
    model: str | None = Field(default=None, min_length=1)
    model_format: Literal["{model}", "{model}-{effort}"] | None = None
    quota_group: str | None = None
    tier: Literal[1, 2, 3] | None = None
    billing: Literal["subscription", "payg"] | None = None
    capabilities: dict[str, Literal[1, 2, 3]] | None = None
    weights: dict[str, float] | None = None
    supported_efforts: list[str] | None = None
    default_effort: str | None = None
    effort_map: dict[str, str | None] | None = None


def config_path() -> Path:
    override = os.environ.get("BATON_CONFIG_PATH", "").strip()
    return (Path(override).expanduser() if override else Path.home() / ".baton/config.yaml").resolve()


def _bindings(data: dict) -> dict[str, dict]:
    """Change a native model without changing its harness, permissions or routing role."""
    profiles = data["profiles"]
    path = config_path()
    if not path.is_file():
        return profiles
    config = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    if not isinstance(config, dict) or not isinstance(config.get("profiles", {}), dict):
        raise ValueError("Expected a mapping of profiles in the global configuration")
    updates = {}
    for new_id, spec in config.get("profiles", {}).items():
        if not isinstance(spec, dict) or "replaces" not in spec or spec["replaces"] is None:
            continue
        replacement = NativeReplacement.model_validate(spec)
        old_id = replacement.replaces
        if old_id not in profiles or old_id in updates or new_id in profiles:
            raise ValueError(f"Unknown or duplicate native replacement: {old_id!r}")
        old = profiles[old_id]
        harness, _, slug = new_id.partition("/")
        if harness != old["harness"] or not slug or "/" in slug or old.get("modality", "code") != "code":
            raise ValueError(f"Invalid harness for native replacement: {new_id!r}")
        if harness not in {"agy", "codex", "dsh"}:
            raise ValueError(f"{harness} does not support native model selection")
        # A stored full ID must never silently start a different version.
        # Only stable aliases follow the upgraded role.
        native_id = replacement.model or slug
        updated = dict(old, model_name=native_id, provider_model_arg=native_id,
                       aliases=old.get("stable_aliases", []))
        updated.update(replacement.model_dump(exclude={"model", "replaces"}, exclude_none=True))
        updates[old_id] = (new_id, updated)
    return dict(updates.get(key, (key, row)) for key, row in profiles.items())


DATA = json.loads(Path(__file__).with_name("registry.json").read_text(encoding="utf-8"))
LEGACY_IDS = DATA["legacy_ids"]
PROFILES = _bindings(DATA)
ROLES = {row["key"]: row.get("provider", key) for key, row in PROFILES.items()}
if len(ROLES) != len(PROFILES):
    raise ValueError("Duplicate role in the native registry")


def default_target(role: str) -> str:
    return ROLES[DATA["routing"]["defaults"][role]]


def routing_order(policy: str) -> tuple[str, ...]:
    return tuple(ROLES[key] for key in DATA["routing"][policy])
