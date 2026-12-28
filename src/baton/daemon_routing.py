"""Passive, deterministic successor model selector for daemon handoffs."""
from __future__ import annotations

from baton.models import ModelKind
from baton.catalog import default_profile_for_provider

_SKIPPED_MODELS: frozenset[ModelKind] = frozenset({ModelKind.HUMAN, ModelKind.MOCK})

def _family(model: ModelKind) -> str:
    return "agy" if model.harness == "gemini" else model.harness


def _codex_eligible(snapshot: dict) -> bool:
    if not isinstance(snapshot, dict):
        return False
    codex = snapshot.get("codex")
    if not isinstance(codex, dict):
        return False
    return codex.get("state") == "ok" and codex.get("ordinary_allowed") is True


def _antigravity_eligible(snapshot: dict, model: ModelKind = ModelKind.ANTIGRAVITY) -> bool:
    profile = default_profile_for_provider(model)
    if not profile or not profile.quota_group:
        return False
    if not isinstance(snapshot, dict):
        return False
    agy = snapshot.get("agy")
    if not isinstance(agy, dict) or agy.get("state") != "ok":
        return False
    raw_groups = agy.get("groups")
    if not isinstance(raw_groups, list):
        return False

    matching_groups: list[dict] = []
    for group in raw_groups:
        if not isinstance(group, dict):
            return False
        name = group.get("name")
        if not isinstance(name, str):
            return False
        if name.casefold() == profile.quota_group.casefold():
            matching_groups.append(group)

    if len(matching_groups) != 1:
        return False

    buckets = matching_groups[0].get("buckets")
    if not isinstance(buckets, list) or not buckets:
        return False

    for bucket in buckets:
        if not isinstance(bucket, dict):
            return False
        remaining = bucket.get("remaining_fraction")
        if isinstance(remaining, bool) or not isinstance(remaining, (int, float)):
            return False
        if not (0 < remaining <= 1):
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
    disallowed = set(blocked) | _SKIPPED_MODELS
    families = {_family(m) for m in {*excluded, current}}
    selected: list[ModelKind] = []
    seen: set[ModelKind] = set()

    for model in candidates:
        if model in seen:
            continue
        seen.add(model)
        if model not in available or model in disallowed or _family(model) in families:
            continue
        if model.harness == "agy" and not _antigravity_eligible(snapshot, model):
            continue
        if model.harness == "codex" and not _codex_eligible(snapshot):
            continue
        selected.append(model)

    return selected
