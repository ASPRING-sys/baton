from __future__ import annotations

import json
from pathlib import Path

import pytest
from pydantic import ValidationError

from agenttree.models import (
    AgentNode,
    EffortLevel,
    EscalationErrorType,
    EscalationEvent,
    ModelKind,
    NodeContract,
    NodeRole,
    RequestedAction,
    SessionHandshake,
    SeverityLevel,
)

REPO_ROOT = Path(__file__).resolve().parents[1]
SCHEMAS_DIR = REPO_ROOT / "schemas"


def test_schema_files_are_valid_json() -> None:
    expected = {
        "escalation.schema.json",
        "node_contract.schema.json",
        "session_handshake.schema.json",
    }
    found = {p.name for p in SCHEMAS_DIR.glob("*.json")}
    assert expected.issubset(found)
    for name in expected:
        data = json.loads((SCHEMAS_DIR / name).read_text(encoding="utf-8"))
        assert "$schema" in data
        assert data["type"] == "object"


def test_root_and_child_node_invariants() -> None:
    contract = NodeContract(
        title="Implement SQLite store",
        goal="Persist tree nodes and events cleanly.",
        allowed_paths=["src/agenttree/store/"],
        forbidden_paths=["src/agenttree/models.py"],
    )
    root = AgentNode(
        node_id="root",
        run_id="run-20261224-a1b2c3",
        parent_id=None,
        depth=0,
        role=NodeRole.ROOT,
        model=ModelKind.ANTIGRAVITY,
        contract=contract,
    )
    assert root.node_id == "root"

    with pytest.raises(ValidationError):
        AgentNode(
            node_id="n-wrong",
            run_id="run-20261224-a1b2c3",
            parent_id=None,
            depth=0,
            role=NodeRole.ROOT,
            model=ModelKind.ANTIGRAVITY,
            contract=contract,
        )

    with pytest.raises(ValidationError):
        AgentNode(
            node_id="n-leaf1",
            run_id="run-20261224-a1b2c3",
            parent_id=None,
            depth=1,
            role=NodeRole.LEAF,
            model=ModelKind.CODEX,
            contract=contract,
        )


def test_dsh_effort_guard_matches_local_skill_profiles() -> None:
    contract = NodeContract(title="Audit state machine", goal="Find counterexamples.")
    ok_node = AgentNode(
        node_id="n-dsh1",
        run_id="run-20261224-a1b2c3",
        parent_id="root",
        depth=1,
        role=NodeRole.LEAF,
        model=ModelKind.DSH,
        effort=EffortLevel.HIGH,
        contract=contract,
    )
    assert ok_node.effort == EffortLevel.HIGH

    with pytest.raises(ValidationError, match="DSH does not support"):
        AgentNode(
            node_id="n-dsh2",
            run_id="run-20261224-a1b2c3",
            parent_id="root",
            depth=1,
            role=NodeRole.LEAF,
            model=ModelKind.DSH,
            effort=EffortLevel.MEDIUM,
            contract=contract,
        )


def test_path_traversal_and_absolute_paths_rejected() -> None:
    with pytest.raises(ValidationError):
        NodeContract(title="Bad", goal="Escape repo", allowed_paths=["../outside/"])
    with pytest.raises(ValidationError):
        NodeContract(title="Bad", goal="Abs path", allowed_paths=["C:/Windows/System32"])

    clean = NodeContract(
        title="Windows slashes normalized",
        goal="Normalize",
        allowed_paths=[r"src\agenttree\store\."],
    )
    assert clean.allowed_paths == ["src/agenttree/store"]


def test_escalation_and_handshake_models_match_schema_required_keys() -> None:
    esc_schema = json.loads((SCHEMAS_DIR / "escalation.schema.json").read_text(encoding="utf-8"))
    esc = EscalationEvent(
        event_id="evt-001",
        run_id="run-20261224-a1b2c3",
        source_node_id="n-a1",
        severity=SeverityLevel.L3,
        error_type=EscalationErrorType.CONTRACT_VIOLATION,
        scope=["n-a", "n-b"],
        summary="Database schema contract broke API assumptions.",
        evidence_paths=["reports/err.json"],
        requested_action=RequestedAction.REPLAN,
    )
    esc_dump = esc.model_dump(mode="json")
    for key in esc_schema["required"]:
        assert key in esc_dump

    hs_schema = json.loads(
        (SCHEMAS_DIR / "session_handshake.schema.json").read_text(encoding="utf-8")
    )
    hs = SessionHandshake(
        run_id="run-20261224-a1b2c3",
        repo_root="d:/agentTree",
        base_branch="main",
        base_commit="1234567",
        db_path="d:/agentTree/.agenttree/state.db",
    )
    hs_dump = hs.model_dump(mode="json")
    for key in hs_schema["required"]:
        assert key in hs_dump


def test_dsh_audit_regressions_in_models() -> None:
    # Trailing newline & invalid calendar date rejected (\Z instead of $)
    with pytest.raises(ValidationError):
        SessionHandshake(
            run_id="run-20261224-a1b2c3\n",
            repo_root="d:/agentTree",
            base_branch="main",
            base_commit="1234567",
            db_path="d:/agentTree/.agenttree/state.db",
        )
    with pytest.raises(ValidationError):
        SessionHandshake(
            run_id="run-20261340-a1b2c3",
            repo_root="d:/agentTree",
            base_branch="main",
            base_commit="1234567",
            db_path="d:/agentTree/.agenttree/state.db",
        )
    # root_agent rejects mock, repo_root rejects relative / unnormalized paths
    with pytest.raises(ValidationError):
        SessionHandshake(
            run_id="run-20261224-a1b2c3",
            repo_root="d:/agentTree",
            base_branch="main",
            base_commit="1234567",
            root_agent=ModelKind.MOCK,
            db_path="d:/agentTree/.agenttree/state.db",
        )
    with pytest.raises(ValidationError):
        SessionHandshake(
            run_id="run-20261224-a1b2c3",
            repo_root="relative/repo",
            base_branch="main",
            base_commit="1234567",
            db_path="x.db",
        )
    with pytest.raises(ValidationError):
        SessionHandshake(
            run_id="run-20261224-a1b2c3",
            repo_root="d:/repo/../repo2",
            base_branch="main",
            base_commit="1234567",
            db_path="x.db",
        )
