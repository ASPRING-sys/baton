from __future__ import annotations

import pytest

from agenttree.models import (
    AgentNode,
    ControlAction,
    EffortLevel,
    EscalationErrorType,
    EscalationEvent,
    ModelKind,
    NodeContract,
    NodeRole,
    NodeStatus,
    RequestedAction,
    RunPolicy,
    SeverityLevel,
)
from agenttree.state_machine import (
    can_transition,
    check_changed_files_in_scope,
    compute_prune_plan,
    find_lca,
    route_escalation,
    validate_spawn,
)

RUN_ID = "run-20261224-a1b2c3"


def _make_sample_tree() -> dict[str, AgentNode]:
    root = AgentNode(
        node_id="root",
        run_id=RUN_ID,
        parent_id=None,
        depth=0,
        role=NodeRole.ROOT,
        model=ModelKind.ANTIGRAVITY,
        status=NodeStatus.WAITING_CHILDREN,
        contract=NodeContract(title="Root", goal="Orchestrate repo"),
    )
    node_a = AgentNode(
        node_id="n-a",
        run_id=RUN_ID,
        parent_id="root",
        depth=1,
        role=NodeRole.MANAGER,
        model=ModelKind.CODEX,
        effort=EffortLevel.HIGH,
        status=NodeStatus.WAITING_CHILDREN,
        contract=NodeContract(
            title="Core Engine",
            goal="Build store and worktree",
            allowed_paths=["src/agenttree/"],
            forbidden_paths=["src/agenttree/models.py"],
        ),
    )
    node_b = AgentNode(
        node_id="n-b",
        run_id=RUN_ID,
        parent_id="root",
        depth=1,
        role=NodeRole.MANAGER,
        model=ModelKind.CODEX,
        effort=EffortLevel.MEDIUM,
        status=NodeStatus.RUNNING,
        contract=NodeContract(
            title="GUI",
            goal="Build dashboard",
            allowed_paths=["web/"],
        ),
    )
    node_a1 = AgentNode(
        node_id="n-a1",
        run_id=RUN_ID,
        parent_id="n-a",
        depth=2,
        role=NodeRole.LEAF,
        model=ModelKind.DSH,
        effort=EffortLevel.HIGH,
        status=NodeStatus.RUNNING,
        can_escalate_root=True,
        contract=NodeContract(
            title="Security Auditor",
            goal="Check invariants",
            allowed_paths=["src/agenttree/store/"],
        ),
    )
    node_a2 = AgentNode(
        node_id="n-a2",
        run_id=RUN_ID,
        parent_id="n-a",
        depth=2,
        role=NodeRole.LEAF,
        model=ModelKind.DSH,
        effort=EffortLevel.LOW,
        status=NodeStatus.COMPLETED,
        contract=NodeContract(
            title="Store Unit Tests",
            goal="Write tests",
            allowed_paths=["src/agenttree/store/"],
        ),
    )
    return {n.node_id: n for n in (root, node_a, node_b, node_a1, node_a2)}


def test_status_transitions_and_retry_guard() -> None:
    ok, _ = can_transition(NodeStatus.PENDING, NodeStatus.RUNNING)
    assert ok

    ok, _ = can_transition(NodeStatus.COMPLETED, NodeStatus.RUNNING)
    assert not ok

    ok, _ = can_transition(NodeStatus.CANCELLED, NodeStatus.RUNNING)
    assert not ok

    # Retry budget enforced unless replanned=True
    ok, _ = can_transition(NodeStatus.FAILED, NodeStatus.RUNNING, retry_count=1, max_retries=1)
    assert not ok
    ok, _ = can_transition(
        NodeStatus.FAILED, NodeStatus.RUNNING, retry_count=1, max_retries=1, replanned=True
    )
    assert ok


def test_spawn_guards_enforce_leaf_depth_terminating_and_scope() -> None:
    tree = _make_sample_tree()
    policy = RunPolicy(max_depth=2)

    child_ok = NodeContract(
        title="Valid child",
        goal="Work in store",
        allowed_paths=["src/agenttree/store/sqlite.py"],
    )
    ok, reason = validate_spawn(tree["n-a"], child_ok, policy)
    assert ok, reason

    # Leaf cannot spawn
    ok, _ = validate_spawn(tree["n-a1"], child_ok, RunPolicy(max_depth=5))
    assert not ok

    # Max depth enforced
    ok, _ = validate_spawn(tree["n-a"], child_ok, RunPolicy(max_depth=1))
    assert not ok

    # Terminating parent locked
    dying_parent = tree["n-a"].model_copy(update={"terminating": True})
    ok, _ = validate_spawn(dying_parent, child_ok, policy)
    assert not ok

    # Scope escape rejected
    escaped = NodeContract(title="Escape", goal="Touch web", allowed_paths=["web/app.tsx"])
    ok, _ = validate_spawn(tree["n-a"], escaped, policy)
    assert not ok

    # Overlapping parent's forbidden_paths rejected
    forbidden_hit = NodeContract(
        title="Touch frozen models",
        goal="Modify models",
        allowed_paths=["src/agenttree/models.py"],
    )
    ok, _ = validate_spawn(tree["n-a"], forbidden_hit, policy)
    assert not ok


def test_lca_resolution() -> None:
    tree = _make_sample_tree()
    assert find_lca(tree, "n-a1", "n-a2") == "n-a"
    assert find_lca(tree, "n-a1", "n-b") == "root"
    assert find_lca(tree, "n-a", "n-a1") == "n-a"

    with pytest.raises(ValueError):
        find_lca(tree, "n-a1", "missing-node")


def test_escalation_routing_l0_through_l4() -> None:
    tree = _make_sample_tree()
    policy = RunPolicy(human_gate_levels=["L3", "L4"])

    # L0 stays local
    d0 = route_escalation(
        tree,
        EscalationEvent(
            event_id="e0",
            run_id=RUN_ID,
            source_node_id="n-a1",
            severity=SeverityLevel.L0,
            error_type=EscalationErrorType.COMPILE_OR_TEST_ERROR,
            scope=["n-a1"],
            summary="Syntax error",
            requested_action=RequestedAction.RETRY,
        ),
        policy,
    )
    assert d0.target_node_id == "n-a1"
    assert not d0.require_human_gate

    # L2 routes to direct parent
    d2 = route_escalation(
        tree,
        EscalationEvent(
            event_id="e2",
            run_id=RUN_ID,
            source_node_id="n-a1",
            severity=SeverityLevel.L2,
            error_type=EscalationErrorType.CONTRACT_VIOLATION,
            scope=["n-a"],
            summary="Subtree contract mismatch",
            requested_action=RequestedAction.REPLAN,
        ),
        policy,
    )
    assert d2.target_node_id == "n-a"
    assert not d2.require_human_gate

    # L3 with can_escalate_root=True routes directly to root and CCs parent path
    d3 = route_escalation(
        tree,
        EscalationEvent(
            event_id="e3",
            run_id=RUN_ID,
            source_node_id="n-a1",
            severity=SeverityLevel.L3,
            error_type=EscalationErrorType.ARCH_DEFECT,
            scope=["n-a", "n-b"],
            summary="Global schema flaw",
            requested_action=RequestedAction.REPLAN,
        ),
        policy,
    )
    assert d3.target_node_id == "root"
    assert d3.cc_node_ids == ("n-a",)
    assert d3.require_human_gate
    assert not d3.grant_mutation_to_source

    # L3 without can_escalate_root falls back to direct parent
    tree["n-a1"] = tree["n-a1"].model_copy(update={"can_escalate_root": False})
    d3_no_priv = route_escalation(
        tree,
        EscalationEvent(
            event_id="e3b",
            run_id=RUN_ID,
            source_node_id="n-a1",
            severity=SeverityLevel.L3,
            error_type=EscalationErrorType.ARCH_DEFECT,
            scope=["n-a"],
            summary="Global schema flaw",
            requested_action=RequestedAction.REPLAN,
        ),
        policy,
    )
    assert d3_no_priv.target_node_id == "n-a"

    # L4 always hits root + human gate + auto-pauses active scope nodes (excluding COMPLETED)
    d4 = route_escalation(
        tree,
        EscalationEvent(
            event_id="e4",
            run_id=RUN_ID,
            source_node_id="n-a1",
            severity=SeverityLevel.L4,
            error_type=EscalationErrorType.SECURITY_OR_DATA_RISK,
            scope=["n-a"],
            summary="Destructive git command attempted",
            requested_action=RequestedAction.KILL,
        ),
        policy,
    )
    assert d4.target_node_id == "root"
    assert d4.require_human_gate
    assert set(d4.pause_node_ids) == {"n-a", "n-a1"}
    assert "n-a2" not in d4.pause_node_ids


def test_prune_plan_cancel_and_replan() -> None:
    tree = _make_sample_tree()

    cancel_plan = compute_prune_plan(tree, "n-a", ControlAction.CANCEL)
    assert cancel_plan.lock_top_down == ("n-a", "n-a1")
    assert cancel_plan.affected_bottom_up == ("n-a1", "n-a")
    assert cancel_plan.preserved_completed == ("n-a2",)

    replan_plan = compute_prune_plan(tree, "n-a", ControlAction.REPLAN)
    # Target n-a stays alive to replan; active descendant n-a1 cancelled; completed n-a2 preserved
    assert replan_plan.lock_top_down == ("n-a1",)
    assert replan_plan.affected_bottom_up == ("n-a1",)
    assert replan_plan.preserved_completed == ("n-a2",)


def test_scope_guard_detects_violations() -> None:
    violations = check_changed_files_in_scope(
        changed_files=[
            "src/agenttree/store/sqlite.py",
            "src/agenttree/models.py",
            "README.md",
        ],
        allowed_paths=["src/agenttree/store/"],
        forbidden_paths=["src/agenttree/models.py"],
    )
    assert violations == ["src/agenttree/models.py", "README.md"]


def test_dsh_audit_regressions_globstar_spaces_overlap_and_lca() -> None:
    # Leading whitespace on git path must NOT be stripped into allowed_paths
    assert check_changed_files_in_scope([" src/allowed.py"], ["src/allowed.py"]) == [" src/allowed.py"]

    # Single `*` must NOT cross directory separator
    assert check_changed_files_in_scope(["src/sub/deep.py"], ["src/*.py"]) == ["src/sub/deep.py"]
    assert check_changed_files_in_scope(["src/top.py"], ["src/*.py"]) == []

    # Globstar `**/` must match zero-level AND nested paths
    assert check_changed_files_in_scope(["secrets/key"], ["**"], ["secrets/**/*"]) == ["secrets/key"]
    assert check_changed_files_in_scope(["secrets/key"], ["**"], ["secrets/**/"]) == ["secrets/key"]
    assert check_changed_files_in_scope(["src/file.py"], ["src/**/*"]) == []

    # Parent forbidden_paths overlap blocked unless child inherits forbidden_paths
    tree = _make_sample_tree()
    parent_with_secret = tree["n-a"].model_copy(
        update={
            "contract": NodeContract(
                title="Mgr",
                goal="Work",
                allowed_paths=["src/**"],
                forbidden_paths=["src/secret/**"],
            )
        }
    )
    ok, _ = validate_spawn(
        parent_with_secret,
        NodeContract(title="BadChild", goal="Widen", allowed_paths=["src/**"]),
        RunPolicy(max_depth=3),
    )
    assert not ok

    ok_inherited, _ = validate_spawn(
        parent_with_secret,
        NodeContract(
            title="GoodChild",
            goal="Keep forbid",
            allowed_paths=["src/**"],
            forbidden_paths=["src/secret/**"],
        ),
        RunPolicy(max_depth=3),
    )
    assert ok_inherited

    # Cross-node L2 conflict routes to LCA(n-a1, n-b) == root
    d_cross = route_escalation(
        tree,
        EscalationEvent(
            event_id="e-lca",
            run_id=RUN_ID,
            source_node_id="n-a1",
            severity=SeverityLevel.L2,
            error_type=EscalationErrorType.CONTRACT_VIOLATION,
            scope=["n-a1", "n-b"],
            summary="Cross-subtree interface conflict",
            requested_action=RequestedAction.REPLAN,
        ),
        RunPolicy(),
    )
    assert d_cross.target_node_id == "root"
    assert d_cross.cc_node_ids == ("n-a",)

    # PAUSE skips non-pausable MERGING/FAILED nodes explicitly instead of misreporting them
    tree["n-b"] = tree["n-b"].model_copy(update={"status": NodeStatus.MERGING})
    pause_plan = compute_prune_plan(tree, "root", ControlAction.PAUSE)
    assert "n-b" not in pause_plan.affected_bottom_up
    assert "n-b" in pause_plan.skipped_non_pausable
