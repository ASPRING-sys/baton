from __future__ import annotations

import re
from collections.abc import Sequence, Set as AbstractSet
from typing import Literal

from pydantic import BaseModel, ConfigDict

from baton.catalog import (
    BUILTIN_PROFILES,
    default_profile_for_provider,
    to_thinking_tier,
    translate_effort,
)
from baton.models import EffortLevel, ModelKind, NodeRole, WriteMode

_QUOTA_EXHAUSTED_PATTERN = re.compile(
    r"rate[\s_-]?limit|too many requests|\b(?:429|402)\b|usage limit|quota[\s_-]?exceeded|"
    r"hit your .{0,30}limit|credit balance|insufficient_quota|insufficient_balance|"
    r"balance.*(?:exhausted|insufficient|zero)|5-hour|weekly limit|out of quota|limit reached|"
    r"余额不足|额度(?:已)?(?:耗尽|用完|不足)|请求过于频繁",
    re.IGNORECASE,
)


def is_provider_quota_exhausted(
    model: ModelKind,
    exit_code: int,
    stdout: str,
    stderr: str,
) -> bool:
    if exit_code == 0:
        return False
    combined = f"{stdout}\n{stderr}"
    if "/" in model.value:
        from baton.config import load_global_config

        row = load_global_config().row_for(model)
        if row and any(p and p.casefold() in combined.casefold() for p in row.quota_patterns):
            return True
    return _QUOTA_EXHAUSTED_PATTERN.search(combined) is not None


ProviderErrorKind = Literal[
    "OK",
    "TRANSIENT_NETWORK",
    "QUOTA_COOLDOWN",
    "MODEL_DEPRECATED",
    "TASK_ERROR",
]

_MODEL_DEPRECATED_PATTERN = re.compile(
    r"\b404\b.*\bmodel\b|model_not_found|model_deprecated|"
    r"\bmodel\b(?:[\s:'\"`-]+[\w./-]+)?\s+(?:is|has been)\s+deprecated|"
    r"\bmodel\b.*does not exist|not supported.*\bmodel\b|模型已下架",
    re.IGNORECASE,
)

_TRANSIENT_NETWORK_PATTERN = re.compile(
    r"connection reset|econnreset|etimedout|timed out|proxy error|\beof\b|"
    r"\b502\b|\b503\b|\b504\b|socket hang up|temporary failure",
    re.IGNORECASE,
)


def headless_tool_denied(model: ModelKind, stdout: str, stderr: str) -> bool:
    """A host tool denial must stay with the owner, even in a long diagnostic."""
    return model.harness == "agy" and any(
        "permission that headless mode cannot prompt for" in stream.casefold()
        for stream in (stderr, stdout)
    )


def classify_provider_error(
    model: ModelKind,
    exit_code: int,
    stdout: str,
    stderr: str,
) -> ProviderErrorKind:
    if exit_code == 0:
        return "OK"
    combined = f"{stdout}\n{stderr}"
    if is_provider_quota_exhausted(model, exit_code, stdout, stderr):
        return "QUOTA_COOLDOWN"
    if _MODEL_DEPRECATED_PATTERN.search(combined) is not None:
        return "MODEL_DEPRECATED"
    if _TRANSIENT_NETWORK_PATTERN.search(combined) is not None:
        return "TRANSIENT_NETWORK"
    return "TASK_ERROR"


CAPABILITY_TIERS = {
    (profile.provider, effort): tier
    for profile in BUILTIN_PROFILES
    for effort, tier in profile.capabilities.items()
}

FallbackStrategy = Literal[
    "PEER_SWAP",
    "DOWNGRADE_FALLBACK",
    "UPGRADE_FALLBACK",
    "EXHAUSTED_NO_CANDIDATE",
]

_MODEL_PREF = {p.provider: p.preference for p in BUILTIN_PROFILES if p.capabilities}
_ELIGIBLE_MODELS = frozenset(_MODEL_PREF)

_EFFORT_STRENGTH: dict[EffortLevel, int] = {
    EffortLevel.MAX: 4,
    EffortLevel.XHIGH: 3,
    EffortLevel.HIGH: 2,
    EffortLevel.MEDIUM: 1,
    EffortLevel.LOW: 0,
}


class FallbackDecision(BaseModel):
    model_config = ConfigDict(extra="forbid")

    strategy: FallbackStrategy
    to_model: ModelKind | None = None
    to_effort: EffortLevel | None = None
    requires_escalation: bool = False
    reason_text: str = ""


def _catalog_supported_effort(
    model: ModelKind,
    effort: EffortLevel,
) -> EffortLevel:
    """Translate an effort that the model's catalog profile does not accept."""
    profile = default_profile_for_provider(model)
    if (
        profile is not None
        and profile.supported_efforts
        and effort not in profile.supported_efforts
    ):
        translated, error = translate_effort(
            profile,
            to_thinking_tier(effort, for_auto_fallback=True),
        )
        if error is None and translated is not None:
            return translated
    return effort


def select_handoff_candidate(
    *,
    failed_model: ModelKind,
    failed_effort: EffortLevel | None,
    node_role: NodeRole,
    write_mode: WriteMode = WriteMode.WORKTREE_WRITE,
    available_models: Sequence[ModelKind],
    cooled_down_models: AbstractSet[ModelKind] = frozenset(),
    allow_upgrade: bool = True,
    allow_downgrade_manager: bool = False,
) -> FallbackDecision:
    del write_mode
    failed_profile = default_profile_for_provider(failed_model)
    eff = failed_effort or (failed_profile and failed_profile.default_effort) or EffortLevel.HIGH
    failed_tier = CAPABILITY_TIERS.get((failed_model, eff), failed_profile.tier if failed_profile else 2)

    eligible = [
        m
        for m in available_models
        if m != failed_model
        and m not in cooled_down_models
        and (m in _ELIGIBLE_MODELS or "/" in m.value)
    ]

    cands: list[tuple[ModelKind, EffortLevel, int]] = [
        (model, effort, tier)
        for (model, effort), tier in CAPABILITY_TIERS.items()
        if model in eligible
    ]

    for model in eligible:
        if model not in _ELIGIBLE_MODELS:
            profile = default_profile_for_provider(model)
            if profile:
                cands.append((model, _catalog_supported_effort(model, eff), profile.tier))

    # Step 1: same-tier peer swap (avoid auto-picking MAX unless failed effort was MAX).
    peers = [c for c in cands if c[2] == failed_tier]
    peers.sort(
        key=lambda c: (
            0 if c[1] == eff else 1,
            1 if (c[1] == EffortLevel.MAX and eff != EffortLevel.MAX) else 0,
            _MODEL_PREF.get(c[0], len(_MODEL_PREF)),
            -_EFFORT_STRENGTH[c[1]],
        )
    )
    if peers:
        m, e, _ = peers[0]
        e = _catalog_supported_effort(m, e)
        return FallbackDecision(
            strategy="PEER_SWAP",
            to_model=m,
            to_effort=e,
            requires_escalation=False,
            reason_text=(
                f"Same-tier peer swap (Tier {failed_tier}): "
                f"{failed_model.value} -> {m.value}:{e.value}"
            ),
        )

    # Step 2: no same-tier peer available.
    weaker = [c for c in cands if c[2] > failed_tier]
    weaker.sort(
        key=lambda c: (
            c[2],
            1 if (c[1] == EffortLevel.MAX and eff != EffortLevel.MAX) else 0,
            -_EFFORT_STRENGTH[c[1]],
            _MODEL_PREF.get(c[0], len(_MODEL_PREF)),
        )
    )
    stronger = [c for c in cands if c[2] < failed_tier]
    stronger.sort(
        key=lambda c: (
            -c[2],
            _EFFORT_STRENGTH[c[1]],
            _MODEL_PREF.get(c[0], len(_MODEL_PREF)),
        )
    )

    if node_role == NodeRole.MANAGER:
        if stronger and allow_upgrade:
            m, e, t = stronger[0]
            e = _catalog_supported_effort(m, e)
            return FallbackDecision(
                strategy="UPGRADE_FALLBACK",
                to_model=m,
                to_effort=e,
                requires_escalation=False,
                reason_text=(
                    f"No Tier {failed_tier} peer available for manager; "
                    f"upgrade to Tier {t}: {m.value}:{e.value}"
                ),
            )
        if weaker:
            m, e, t = weaker[0]
            e = _catalog_supported_effort(m, e)
            return FallbackDecision(
                strategy="DOWNGRADE_FALLBACK",
                to_model=m,
                to_effort=e,
                requires_escalation=not allow_downgrade_manager,
                reason_text=(
                    f"Manager downgrade from Tier {failed_tier} to Tier {t}: "
                    f"{m.value}:{e.value}; "
                    + (
                        "manager downgrade permitted."
                        if allow_downgrade_manager
                        else "manager downgrade requires escalation."
                    )
                ),
            )
    else:
        if failed_tier <= 2 and weaker:
            m, e, t = weaker[0]
            e = _catalog_supported_effort(m, e)
            return FallbackDecision(
                strategy="DOWNGRADE_FALLBACK",
                to_model=m,
                to_effort=e,
                requires_escalation=False,
                reason_text=(
                    f"No Tier {failed_tier} peer available; downgrade worker "
                    f"from Tier {failed_tier} to Tier {t}: {m.value}:{e.value}"
                ),
            )
        if stronger and allow_upgrade:
            m, e, t = stronger[0]
            e = _catalog_supported_effort(m, e)
            return FallbackDecision(
                strategy="UPGRADE_FALLBACK",
                to_model=m,
                to_effort=e,
                requires_escalation=False,
                reason_text=(
                    f"No weaker Tier available; upgrade from Tier {failed_tier} "
                    f"to Tier {t}: {m.value}:{e.value}"
                ),
            )
        if weaker:
            m, e, t = weaker[0]
            e = _catalog_supported_effort(m, e)
            return FallbackDecision(
                strategy="DOWNGRADE_FALLBACK",
                to_model=m,
                to_effort=e,
                requires_escalation=False,
                reason_text=(
                    f"No upgrade available; downgrade worker from Tier {failed_tier} "
                    f"to Tier {t}: {m.value}:{e.value}"
                ),
            )

    # Step 3: no candidate at all.
    return FallbackDecision(
        strategy="EXHAUSTED_NO_CANDIDATE",
        to_model=None,
        to_effort=None,
        requires_escalation=True,
        reason_text=(
            "All eligible external CLI models are exhausted or cooling down; "
            "escalate to Root/Human."
        ),
    )
