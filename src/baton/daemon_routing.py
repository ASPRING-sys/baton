"""Passive, deterministic successor model selector for daemon handoffs."""
from __future__ import annotations

import math

from baton.models import ModelKind

_SKIPPED_MODELS: frozenset[ModelKind] = frozenset({ModelKind.HUMAN, ModelKind.MOCK})

_MODEL_FAMILIES: tuple[frozenset[ModelKind], ...] = (
    frozenset({ModelKind.DSH, ModelKind.DSH_PRO}),
    frozenset({ModelKind.GEMINI, ModelKind.ANTIGRAVITY}),
)


def _expand_family_exclusions(current: ModelKind, excluded: set[ModelKind]) -> set[ModelKind]:
    triggers = set(excluded)
    triggers.add(current)
    expanded = set(triggers)
    for family in _MODEL_FAMILIES:
        if triggers & family:
            expanded.update(family)
    return expanded


def _codex_eligible(snapshot: dict) -> bool:
    if not isinstance(snapshot, dict):
        return False
    codex = snapshot.get("codex")
    if not isinstance(codex, dict):
        return False
    return codex.get("state") == "ok" and codex.get("ordinary_allowed") is True


def _antigravity_eligible(snapshot: dict) -> bool:
    if not isinstance(snapshot, dict):
        return False
    agy = snapshot.get("agy")
    if not isinstance(agy, dict) or agy.get("state") != "ok":
        return False
    raw_groups = agy.get("groups")
    if not isinstance(raw_groups, list):
        return False

    gemini_groups: list[dict] = []
    for group in raw_groups:
        if not isinstance(group, dict):
            return False
        name = group.get("name")
        if not isinstance(name, str):
            return False
        if name.casefold() == "gemini models":
            gemini_groups.append(group)

    if len(gemini_groups) != 1:
        return False

    buckets = gemini_groups[0].get("buckets")
    if not isinstance(buckets, list) or not buckets:
        return False

    for bucket in buckets:
        if not isinstance(bucket, dict):
            return False
        remaining = bucket.get("remaining_fraction")
        if isinstance(remaining, bool) or not isinstance(remaining, (int, float)):
            return False
        fraction = float(remaining)
        if not math.isfinite(fraction) or fraction <= 0.0 or fraction > 1.0:
            return False

    return True


def candidate_models(
    current: ModelKind,
    candidates: list[ModelKind],
    *,
    snapshot: dict,
    excluded: set[ModelKind],
    available: set[ModelKind],
    blocked: set[ModelKind],
) -> list[ModelKind]:
    """Return ordered, unique eligible successor models without side effects."""
    disallowed = _expand_family_exclusions(current, excluded) | set(blocked) | _SKIPPED_MODELS
    selected: list[ModelKind] = []
    seen: set[ModelKind] = set()

    for model in candidates:
        if model in seen:
            continue
        seen.add(model)
        if model not in available or model in disallowed:
            continue
        if model == ModelKind.ANTIGRAVITY and not _antigravity_eligible(snapshot):
            continue
        if model == ModelKind.CODEX and not _codex_eligible(snapshot):
            continue
        selected.append(model)

    return selected
