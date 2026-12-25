from __future__ import annotations

import threading
from pathlib import Path

import pytest

from agenttree.metrics import NodeTelemetry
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
from agenttree.store import InvariantViolationError, SQLiteTreeStore

RUN_ID = "run-20261225-abc123"


def _init_store_with_root(tmp_path: Path) -> SQLiteTreeStore:
    store = SQLiteTreeStore(tmp_path / "state.db")
    root = AgentNode(
        node_id="root",
        run_id=RUN_ID,
        parent_id=None,
        depth=0,
        role=NodeRole.ROOT,
        model=ModelKind.ANTIGRAVITY,
        status=NodeStatus.RUNNING,
        contract=NodeContract(title="Root", goal="Build AgentTree"),
    )
    store.create_run(
        run_id=RUN_ID,
        repo_root=str(tmp_path),
        base_branch="main",
        base_commit="1234567",
        policy=RunPolicy(max_depth=3),
        root_node=root,
        workflow_version="v0.1",
        repo_code_bytes=50000,
    )
    return store


def test_transitions_illegal_guard_and_retry_accounting(tmp_path: Path) -> None:
    store = _init_store_with_root(tmp_path)
    child = AgentNode(
        node_id="n-a",
        run_id=RUN_ID,
        parent_id="root",
        depth=1,
        role=NodeRole.MANAGER,
        model=ModelKind.CODEX,
        effort=EffortLevel.MEDIUM,
        status=NodeStatus.PENDING,
        contract=NodeContract(
            title="Store",
            goal="Implement SQLite store",
            allowed_paths=["src/agenttree/store/"],
            max_retries=1,
        ),
    )
    store.add_child_node(child)

    store.transition_node(RUN_ID, "n-a", NodeStatus.RUNNING)
    store.transition_node(RUN_ID, "n-a", NodeStatus.FAILED, reason="first failure")

    # Retry 1 allowed (retry_count becomes 1)
    retried = store.transition_node(RUN_ID, "n-a", NodeStatus.RUNNING, reason="retry")
    assert retried.retry_count == 1

    store.transition_node(RUN_ID, "n-a", NodeStatus.FAILED, reason="second failure")
    # Retry 2 blocked unless replanned=True
    with pytest.raises(InvariantViolationError, match="Retry budget exhausted"):
        store.transition_node(RUN_ID, "n-a", NodeStatus.RUNNING)

    store.transition_node(RUN_ID, "n-a", NodeStatus.RUNNING, replanned=True)
    store.transition_node(RUN_ID, "n-a", NodeStatus.COMPLETED)

    # Terminal state cannot leave COMPLETED
    with pytest.raises(InvariantViolationError, match="Illegal transition"):
        store.transition_node(RUN_ID, "n-a", NodeStatus.RUNNING)
    assert store.get_node(RUN_ID, "n-a").status == NodeStatus.COMPLETED


def test_cancel_locks_terminating_and_blocks_new_children(tmp_path: Path) -> None:
    store = _init_store_with_root(tmp_path)
    mgr = AgentNode(
        node_id="n-a",
        run_id=RUN_ID,
        parent_id="root",
        depth=1,
        role=NodeRole.MANAGER,
        model=ModelKind.CODEX,
        status=NodeStatus.PENDING,
        contract=NodeContract(title="Mgr", goal="Manage", allowed_paths=["src/"]),
    )
    store.add_child_node(mgr)
    store.transition_node(RUN_ID, "n-a", NodeStatus.RUNNING)

    affected = store.apply_control_action(RUN_ID, "n-a", ControlAction.CANCEL, reason="prune")
    assert affected == ("n-a",)

    cancelled_mgr = store.get_node(RUN_ID, "n-a")
    assert cancelled_mgr is not None
    assert cancelled_mgr.status == NodeStatus.CANCELLED
    assert cancelled_mgr.terminating is True

    leaf = AgentNode(
        node_id="n-a1",
        run_id=RUN_ID,
        parent_id="n-a",
        depth=2,
        role=NodeRole.LEAF,
        model=ModelKind.DSH,
        effort=EffortLevel.LOW,
        status=NodeStatus.PENDING,
        contract=NodeContract(title="Leaf", goal="Work", allowed_paths=["src/a.py"]),
    )
    with pytest.raises(InvariantViolationError, match="terminating"):
        store.add_child_node(leaf)


def test_concurrent_cancel_and_spawn_never_produces_active_orphan(tmp_path: Path) -> None:
    store = _init_store_with_root(tmp_path)
    mgr = AgentNode(
        node_id="n-race",
        run_id=RUN_ID,
        parent_id="root",
        depth=1,
        role=NodeRole.MANAGER,
        model=ModelKind.CODEX,
        status=NodeStatus.PENDING,
        contract=NodeContract(title="RaceMgr", goal="Concurrency test", allowed_paths=["src/"]),
    )
    store.add_child_node(mgr)
    store.transition_node(RUN_ID, "n-race", NodeStatus.RUNNING)

    barrier = threading.Barrier(6)
    errors: list[Exception] = []

    def cancel_worker() -> None:
        barrier.wait()
        try:
            store.apply_control_action(RUN_ID, "n-race", ControlAction.CANCEL)
        except Exception as exc:  # pragma: no cover
            errors.append(exc)

    def spawn_worker(idx: int) -> None:
        barrier.wait()
        child = AgentNode(
            node_id=f"n-c{idx}",
            run_id=RUN_ID,
            parent_id="n-race",
            depth=2,
            role=NodeRole.LEAF,
            model=ModelKind.DSH,
            effort=EffortLevel.LOW,
            status=NodeStatus.PENDING,
            contract=NodeContract(title=f"C{idx}", goal="Work", allowed_paths=["src/"]),
        )
        try:
            store.add_child_node(child)
        except InvariantViolationError:
            pass  # Expected if CANCEL won the write lock first
        except Exception as exc:  # pragma: no cover
            errors.append(exc)

    threads = [threading.Thread(target=cancel_worker)] + [
        threading.Thread(target=spawn_worker, args=(i,)) for i in range(5)
    ]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert not errors
    nodes = store.list_nodes(RUN_ID)
    assert nodes["n-race"].status == NodeStatus.CANCELLED
    # Invariant: NO child of a CANCELLED parent may remain non-CANCELLED!
    for nid, node in nodes.items():
        if node.parent_id == "n-race":
            assert node.status == NodeStatus.CANCELLED, f"Active orphan child found: {nid}"


def test_l4_escalation_pauses_active_scope_and_preserves_completed(tmp_path: Path) -> None:
    store = _init_store_with_root(tmp_path)
    store.add_child_node(
        AgentNode(
            node_id="n-a",
            run_id=RUN_ID,
            parent_id="root",
            depth=1,
            role=NodeRole.MANAGER,
            model=ModelKind.CODEX,
            status=NodeStatus.PENDING,
            contract=NodeContract(title="A", goal="A", allowed_paths=["src/"]),
        )
    )
    store.transition_node(RUN_ID, "n-a", NodeStatus.RUNNING)
    store.transition_node(RUN_ID, "n-a", NodeStatus.WAITING_CHILDREN)
    store.add_child_node(
        AgentNode(
            node_id="n-a1",
            run_id=RUN_ID,
            parent_id="n-a",
            depth=2,
            role=NodeRole.LEAF,
            model=ModelKind.DSH,
            effort=EffortLevel.HIGH,
            status=NodeStatus.PENDING,
            contract=NodeContract(title="A1", goal="A1", allowed_paths=["src/a.py"]),
        )
    )
    store.transition_node(RUN_ID, "n-a1", NodeStatus.RUNNING)
    store.add_child_node(
        AgentNode(
            node_id="n-a2",
            run_id=RUN_ID,
            parent_id="n-a",
            depth=2,
            role=NodeRole.LEAF,
            model=ModelKind.DSH,
            effort=EffortLevel.LOW,
            status=NodeStatus.PENDING,
            contract=NodeContract(title="A2", goal="A2", allowed_paths=["src/b.py"]),
        )
    )
    store.transition_node(RUN_ID, "n-a2", NodeStatus.RUNNING)
    store.transition_node(RUN_ID, "n-a2", NodeStatus.COMPLETED)

    enriched = store.record_escalation(
        EscalationEvent(
            event_id="evt-l4",
            run_id=RUN_ID,
            source_node_id="n-a1",
            severity=SeverityLevel.L4,
            error_type=EscalationErrorType.SECURITY_OR_DATA_RISK,
            scope=["n-a"],
            summary="Attempted destructive reset outside worktree",
            requested_action=RequestedAction.KILL,
        )
    )
    assert enriched.routed_target_id == "root"
    assert enriched.auto_pause_scope is True

    nodes = store.list_nodes(RUN_ID)
    assert nodes["n-a"].status == NodeStatus.PAUSED
    assert nodes["n-a1"].status == NodeStatus.PAUSED
    assert nodes["n-a2"].status == NodeStatus.COMPLETED

    # Verify incremental event log and telemetry roundtrip
    events = store.list_events(RUN_ID, after_seq=0)
    assert len(events) >= 4
    seqs = [e["seq"] for e in events]
    assert seqs == sorted(seqs) and len(set(seqs)) == len(seqs)

    store.record_telemetry(
        NodeTelemetry(
            run_id=RUN_ID,
            node_id="n-a2",
            model=ModelKind.DSH,
            effort=EffortLevel.LOW,
            outcome="ACCEPTED",
            context_bytes=4096,
            output_bytes=1024,
            first_pass_auto_merged=True,
        )
    )
    tele = store.list_telemetry(RUN_ID)
    assert len(tele) == 1
    assert tele[0].node_id == "n-a2"


def test_dsh_audit_regressions_in_sqlite_store(tmp_path: Path) -> None:
    store = _init_store_with_root(tmp_path)

    # Cannot bypass Merge Buffer by inserting child directly in COMPLETED state
    with pytest.raises(InvariantViolationError, match="PENDING"):
        store.add_child_node(
            AgentNode(
                node_id="n-cheat",
                run_id=RUN_ID,
                parent_id="root",
                depth=1,
                role=NodeRole.LEAF,
                model=ModelKind.DSH,
                effort=EffortLevel.LOW,
                status=NodeStatus.COMPLETED,
                contract=NodeContract(title="Cheat", goal="Skip merge"),
            )
        )

    # L1 escalation from PENDING node must raise instead of silently skipping transition
    store.add_child_node(
        AgentNode(
            node_id="n-pend",
            run_id=RUN_ID,
            parent_id="root",
            depth=1,
            role=NodeRole.LEAF,
            model=ModelKind.DSH,
            effort=EffortLevel.LOW,
            status=NodeStatus.PENDING,
            contract=NodeContract(title="Pend", goal="Wait"),
        )
    )
    with pytest.raises(InvariantViolationError, match="Cannot record L1 escalation"):
        store.record_escalation(
            EscalationEvent(
                event_id="evt-bad",
                run_id=RUN_ID,
                source_node_id="n-pend",
                severity=SeverityLevel.L1,
                error_type=EscalationErrorType.TASK_BLOCKED,
                scope=["n-pend"],
                summary="Cannot escalate before starting",
                requested_action=RequestedAction.RETRY,
            )
        )

    # KILL marks dirty_worktree=True, unlike CANCEL
    store.transition_node(RUN_ID, "n-pend", NodeStatus.RUNNING)
    store.apply_control_action(RUN_ID, "n-pend", ControlAction.KILL, reason="emergency")
    killed = store.get_node(RUN_ID, "n-pend")
    assert killed is not None and killed.status == NodeStatus.CANCELLED and killed.dirty_worktree is True

    # record_merge rejects unknown child nodes and invalid statuses
    with pytest.raises(InvariantViolationError, match="Invalid merge status"):
        store.record_merge(
            run_id=RUN_ID,
            parent_node_id="root",
            child_node_id="n-pend",
            status="BOGUS",
        )
    with pytest.raises(Exception):
        store.record_merge(
            run_id=RUN_ID,
            parent_node_id="root",
            child_node_id="n-ghost",
            status="MERGED",
        )
