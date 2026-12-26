from __future__ import annotations

from agenttree.models import EffortLevel, ModelKind, NodeRole, WriteMode
from agenttree.resilience import (
    classify_provider_error,
    is_provider_quota_exhausted,
    select_handoff_candidate,
)


def test_universal_quota_detection_for_codex_and_dsh():
    assert not is_provider_quota_exhausted(ModelKind.CODEX, 0, "429 rate limit", "")
    assert is_provider_quota_exhausted(
        ModelKind.CODEX, 1, "", "HTTP 429: 5-hour usage limit reached"
    )
    assert is_provider_quota_exhausted(
        ModelKind.DSH_PRO, 1, "HTTP 402 insufficient_balance", ""
    )
    assert is_provider_quota_exhausted(
        ModelKind.DSH, 1, "请求失败：余额不足，请充值", ""
    )
    assert not is_provider_quota_exhausted(
        ModelKind.DSH, 1, "SyntaxError: invalid syntax", ""
    )


def test_bidirectional_same_tier_peer_swap():
    available = [ModelKind.CODEX, ModelKind.DSH_PRO, ModelKind.DSH]

    codex_decision = select_handoff_candidate(
        failed_model=ModelKind.CODEX,
        failed_effort=EffortLevel.HIGH,
        node_role=NodeRole.LEAF,
        write_mode=WriteMode.WORKTREE_WRITE,
        available_models=available,
    )
    assert codex_decision.strategy == "PEER_SWAP"
    assert codex_decision.to_model == ModelKind.DSH_PRO
    assert codex_decision.to_effort == EffortLevel.HIGH
    assert codex_decision.requires_escalation is False

    dsh_pro_decision = select_handoff_candidate(
        failed_model=ModelKind.DSH_PRO,
        failed_effort=EffortLevel.HIGH,
        node_role=NodeRole.LEAF,
        write_mode=WriteMode.WORKTREE_WRITE,
        available_models=available,
    )
    assert dsh_pro_decision.strategy == "PEER_SWAP"
    assert dsh_pro_decision.to_model == ModelKind.CODEX
    assert dsh_pro_decision.to_effort == EffortLevel.HIGH
    assert dsh_pro_decision.requires_escalation is False


def test_leaf_downgrade_vs_manager_downgrade_guard():
    available = [ModelKind.DSH_PRO, ModelKind.DSH]

    leaf_decision = select_handoff_candidate(
        failed_model=ModelKind.DSH_PRO,
        failed_effort=EffortLevel.HIGH,
        node_role=NodeRole.LEAF,
        write_mode=WriteMode.WORKTREE_WRITE,
        available_models=available,
    )
    assert leaf_decision.strategy == "DOWNGRADE_FALLBACK"
    assert leaf_decision.to_model == ModelKind.DSH
    assert leaf_decision.to_effort in (EffortLevel.HIGH, EffortLevel.MAX)
    assert leaf_decision.requires_escalation is False

    manager_guarded = select_handoff_candidate(
        failed_model=ModelKind.DSH_PRO,
        failed_effort=EffortLevel.HIGH,
        node_role=NodeRole.MANAGER,
        write_mode=WriteMode.WORKTREE_WRITE,
        available_models=available,
        allow_downgrade_manager=False,
    )
    assert manager_guarded.strategy == "DOWNGRADE_FALLBACK"
    assert manager_guarded.requires_escalation is True

    manager_allowed = select_handoff_candidate(
        failed_model=ModelKind.DSH_PRO,
        failed_effort=EffortLevel.HIGH,
        node_role=NodeRole.MANAGER,
        write_mode=WriteMode.WORKTREE_WRITE,
        available_models=available,
        allow_downgrade_manager=True,
    )
    assert manager_allowed.strategy == "DOWNGRADE_FALLBACK"
    assert manager_allowed.to_model == ModelKind.DSH
    assert manager_allowed.requires_escalation is False


def test_upgrade_fallback_respects_allow_upgrade_guard():
    available = [ModelKind.DSH, ModelKind.DSH_PRO]

    allowed = select_handoff_candidate(
        failed_model=ModelKind.DSH,
        failed_effort=EffortLevel.LOW,
        node_role=NodeRole.LEAF,
        write_mode=WriteMode.WORKTREE_WRITE,
        available_models=available,
        allow_upgrade=True,
    )
    assert allowed.strategy == "UPGRADE_FALLBACK"
    assert allowed.to_model == ModelKind.DSH_PRO
    assert allowed.to_effort == EffortLevel.LOW
    assert allowed.requires_escalation is False

    blocked = select_handoff_candidate(
        failed_model=ModelKind.DSH,
        failed_effort=EffortLevel.LOW,
        node_role=NodeRole.LEAF,
        write_mode=WriteMode.WORKTREE_WRITE,
        available_models=available,
        allow_upgrade=False,
    )
    assert blocked.strategy == "EXHAUSTED_NO_CANDIDATE"
    assert blocked.to_model is None
    assert blocked.requires_escalation is True


def test_cooldown_and_all_exhausted_escalates_to_root():
    decision = select_handoff_candidate(
        failed_model=ModelKind.CODEX,
        failed_effort=EffortLevel.HIGH,
        node_role=NodeRole.LEAF,
        write_mode=WriteMode.WORKTREE_WRITE,
        available_models=[ModelKind.CODEX, ModelKind.DSH_PRO, ModelKind.DSH],
        cooled_down_models={ModelKind.DSH_PRO, ModelKind.DSH},
    )
    assert decision.strategy == "EXHAUSTED_NO_CANDIDATE"
    assert decision.to_model is None
    assert decision.requires_escalation is True


def test_codex_cli_flag_deprecation_warning_does_not_mask_quota_cooldown():
    stderr = (
        "Warning: `-c/--config` for `model_reasoning_effort` is deprecated. "
        "Use `--effort <LEVEL>` instead.\n"
    )
    stdout = (
        '{"type":"error","message":"You\'ve hit your usage limit. '
        'Upgrade to Pro or try again in 4 hours."}\n'
    )
    assert (
        classify_provider_error(ModelKind.CODEX, 1, stdout, stderr)
        == "QUOTA_COOLDOWN"
    )
    # Without quota error, a CLI flag deprecation warning is NOT MODEL_DEPRECATED.
    assert (
        classify_provider_error(ModelKind.CODEX, 1, "SyntaxError", stderr)
        == "TASK_ERROR"
    )


def test_xhigh_peer_swap_prefers_high_over_max_to_prevent_overthinking():
    decision = select_handoff_candidate(
        failed_model=ModelKind.CODEX,
        failed_effort=EffortLevel.XHIGH,
        node_role=NodeRole.LEAF,
        write_mode=WriteMode.WORKTREE_WRITE,
        available_models=[ModelKind.CODEX, ModelKind.DSH_PRO, ModelKind.DSH],
    )
    assert decision.strategy == "PEER_SWAP"
    assert decision.to_model == ModelKind.DSH_PRO
    assert decision.to_effort == EffortLevel.HIGH
    assert decision.requires_escalation is False

    # Explicit MAX effort can still match MAX on peer swap.
    max_decision = select_handoff_candidate(
        failed_model=ModelKind.CODEX,
        failed_effort=EffortLevel.MAX,
        node_role=NodeRole.LEAF,
        write_mode=WriteMode.WORKTREE_WRITE,
        available_models=[ModelKind.CODEX, ModelKind.DSH_PRO],
    )
    assert max_decision.strategy == "PEER_SWAP"
    assert max_decision.to_model == ModelKind.DSH_PRO
    assert max_decision.to_effort == EffortLevel.MAX
