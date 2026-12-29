from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

from baton.metrics import extract_provider_final_text, parse_provider_token_usage
from baton.models import (
    AgentNode,
    EffortLevel,
    EscalationErrorType,
    EscalationEvent,
    ModelKind,
    NodeContract,
    NodeRole,
    NodeStatus,
    RequestedAction,
    SeverityLevel,
    WriteMode,
)
from baton.store import InvariantViolationError
from baton.supervisor.adapters import DshAdapter, DshProAdapter
from baton.supervisor.runner import TreeRuntime, _compose_effective_prompt


def _init_repo(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-b", "main"], cwd=repo, check=True, capture_output=True)
    subprocess.run(
        ["git", "config", "user.email", "test@baton.local"],
        cwd=repo,
        check=True,
        capture_output=True,
    )
    subprocess.run(
        ["git", "config", "user.name", "Baton Test"],
        cwd=repo,
        check=True,
        capture_output=True,
    )
    (repo / "README.md").write_text("# Demo\n", encoding="utf-8")
    subprocess.run(["git", "add", "-A"], cwd=repo, check=True, capture_output=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=repo, check=True, capture_output=True)
    return repo


def test_dsh_ndjson_usage_aggregation_and_thinking_redaction() -> None:
    ndjson_lines = [
        json.dumps({"type": "session", "sessionId": "s-1"}),
        json.dumps({"type": "thinking", "text": "SECRET THOUGHT"}),
        json.dumps({"type": "text", "text": "hello"}),
        json.dumps(
            {
                "type": "status",
                "phase": "step_end",
                "usage": {
                    "inputTokens": 800,
                    "outputTokens": 50,
                    "cacheReadTokens": 6000,
                    "cacheWriteTokens": 0,
                    "totalTokens": 6850,
                },
            }
        ),
        json.dumps(
            {
                "type": "status",
                "phase": "step_end",
                "usage": {
                    "inputTokens": 200,
                    "outputTokens": 30,
                    "cacheReadTokens": 6800,
                    "cacheWriteTokens": 100,
                    "totalTokens": 7130,
                },
            }
        ),
        json.dumps({"type": "final", "text": "DONE"}),
    ]
    ndjson = "\n".join(ndjson_lines) + "\n"

    assert parse_provider_token_usage(ndjson) == (13900, 80)
    assert extract_provider_final_text(ndjson) == "DONE"

    partial_ndjson = "\n".join(
        [
            json.dumps({"type": "session", "sessionId": "s-2"}),
            json.dumps({"type": "thinking", "text": "SECRET THOUGHT"}),
            json.dumps({"type": "text", "text": "partial"}),
        ]
    )
    partial_text = extract_provider_final_text(partial_ndjson)
    assert partial_text == "partial"
    assert "SECRET" not in partial_text


def test_dsh_adapters_use_stdin_json_and_external_overlay(tmp_path: Path) -> None:
    skills_dir = tmp_path / "dsh-skill"
    skills_dir.mkdir()
    (skills_dir / "account-low.yml").write_text("reasoningEffort: low\n", encoding="utf-8")

    fake_wt = tmp_path / "wt"
    fake_wt.mkdir()

    dsh_node = AgentNode(
        node_id="n-dsh",
        run_id="run-20261225-aa1122",
        parent_id="root",
        depth=1,
        role=NodeRole.LEAF,
        model=ModelKind.DSH,
        effort=EffortLevel.LOW,
        contract=NodeContract(
            title="Audit",
            goal="Check invariants",
            write_mode=WriteMode.READ_ONLY,
        ),
    )
    dsh_inv = DshAdapter(
        dsh_exe=tmp_path / "x",
        dsh_cli_js=tmp_path / "b",
        skills_dir=skills_dir,
    ).prepare(
        dsh_node,
        fake_wt,
        "My prompt",
        base_env={},
        require_binary=False,
    )
    assert "--approval-policy" in dsh_inv.cmd
    assert "never" in dsh_inv.cmd
    assert "--json" in dsh_inv.cmd
    assert dsh_inv.cmd[-1] == "-"
    assert dsh_inv.stdin_text == "My prompt"
    assert dsh_inv.suppress_stderr is True

    worktree_path = (
        tmp_path / ".baton" / "worktrees" / "run-20261225-aa1122" / "n-pro" / "work"
    )
    worktree_path.mkdir(parents=True)
    pro_node = AgentNode(
        node_id="n-pro",
        run_id="run-20261225-aa1122",
        parent_id="root",
        depth=1,
        role=NodeRole.LEAF,
        model=ModelKind.DSH_PRO,
        effort=EffortLevel.HIGH,
        contract=NodeContract(
            title="Implement",
            goal="Write code",
            allowed_paths=["src/"],
            write_mode=WriteMode.WORKTREE_WRITE,
        ),
    )
    pro_inv = DshProAdapter(
        dsh_exe=tmp_path / "x",
        dsh_cli_js=tmp_path / "b",
    ).prepare(
        pro_node,
        worktree_path,
        "My prompt",
        base_env={},
        require_binary=False,
    )

    assert "--patch" in pro_inv.cmd
    patch_path = Path(pro_inv.cmd[pro_inv.cmd.index("--patch") + 1])
    overlay_root = (tmp_path / ".baton" / "overlays").resolve()
    assert patch_path.is_file()
    assert overlay_root in patch_path.resolve().parents
    patch_text = patch_path.read_text(encoding="utf-8")
    assert "reasoningEffort: high" in patch_text
    assert "model: deepseek-v4-pro" in patch_text
    assert worktree_path.resolve() not in patch_path.resolve().parents
    assert not list(worktree_path.rglob("dsh-pro-*.yml"))
    assert pro_inv.stdin_text == "My prompt"


def test_auto_commit_on_clean_exit_and_merge(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path)
    rt = TreeRuntime(repo)
    hs = rt.init_run(goal="auto-commit test")

    prompt = json.dumps(
        {"mode": "write_only", "file": "src/auto.py", "content": "X = 42\n"}
    )
    node, exec_res = rt.spawn_and_run(
        run_id=hs.run_id,
        parent_id="root",
        node_id="n-auto",
        role=NodeRole.LEAF,
        model=ModelKind.MOCK,
        contract=NodeContract(
            title="Auto Commit",
            goal="Write src/auto.py without committing",
            allowed_paths=["src/auto.py"],
            write_mode=WriteMode.WORKTREE_WRITE,
        ),
        prompt=prompt,
    )
    assert exec_res.exit_code == 0
    assert node.status == NodeStatus.READY_TO_MERGE

    events = rt.store.list_events(hs.run_id)
    assert any(ev["event_type"] == "WORKTREE_AUTO_COMMITTED" for ev in events)

    res = rt.merge_child(run_id=hs.run_id, child_node_id="n-auto")
    assert res.status == "MERGED"
    assert rt.store.get_node(hs.run_id, "n-auto").status == NodeStatus.COMPLETED


def test_role_contract_injection_skips_mock_and_wraps_real_model() -> None:
    mock_node = AgentNode(
        node_id="n-mock",
        run_id="run-20261225-b26371",
        parent_id="root",
        depth=1,
        role=NodeRole.LEAF,
        model=ModelKind.MOCK,
        contract=NodeContract(title="Mock", goal="Run mock"),
    )
    raw_mock_prompt = '{"mode": "noop"}'
    assert _compose_effective_prompt(mock_node, raw_mock_prompt) == raw_mock_prompt

    real_node = AgentNode(
        node_id="n-real",
        run_id="run-20261225-b26371",
        parent_id="root",
        depth=1,
        role=NodeRole.LEAF,
        model=ModelKind.CODEX,
        effort=EffortLevel.HIGH,
        contract=NodeContract(
            title="Core Feature",
            goal="Implement the feature",
            allowed_paths=["src/core.py"],
            forbidden_paths=["secrets/"],
            verify_cmd="python -m pytest",
            write_mode=WriteMode.WORKTREE_WRITE,
        ),
    )
    effective = _compose_effective_prompt(real_node, "Do the work.")
    assert effective.startswith("[BATON NODE CONTRACT]\n")
    assert effective.endswith("[TASK]\nDo the work.")
    assert "n-real" in effective
    assert "role: leaf" in effective
    assert "write_mode: worktree-write" in effective
    assert "Core Feature" in effective
    assert "src/core.py" in effective
    assert "secrets/" in effective
    assert "python -m pytest" in effective
    assert "LEAF worker" in effective
    assert "do NOT delegate" in effective
    assert "auto-commits clean work on exit 0" in effective

    already_wrapped = "[BATON NODE CONTRACT]\nexisting"
    assert _compose_effective_prompt(real_node, already_wrapped) == already_wrapped

    manager_node = real_node.model_copy(
        update={
            "node_id": "n-mgr",
            "role": NodeRole.MANAGER,
            "contract": real_node.contract.model_copy(
                update={"write_mode": WriteMode.READ_ONLY, "allowed_paths": ["src/"]}
            ),
        }
    )
    manager_effective = _compose_effective_prompt(manager_node, "Coordinate.")
    assert "MANAGER node" in manager_effective
    assert "READ-ONLY task" in manager_effective


def test_finalize_run_to_base_merges_buffer_and_blocks_unresolved_escalation(
    tmp_path: Path,
) -> None:
    repo = _init_repo(tmp_path)
    rt = TreeRuntime(repo)
    hs = rt.init_run(goal="finalize test")

    _, exec_res = rt.spawn_and_run(
        run_id=hs.run_id,
        parent_id="root",
        node_id="n-fin",
        role=NodeRole.LEAF,
        model=ModelKind.MOCK,
        contract=NodeContract(
            title="Final Feature",
            goal="Write src/final.py",
            allowed_paths=["src/final.py"],
            write_mode=WriteMode.WORKTREE_WRITE,
        ),
        prompt=json.dumps(
            {"mode": "write_only", "file": "src/final.py", "content": "Z = 7\n"}
        ),
    )
    assert exec_res.exit_code == 0
    merge_res = rt.merge_child(run_id=hs.run_id, child_node_id="n-fin")
    assert merge_res.status == "MERGED"

    result = rt.finalize_run_to_base(hs.run_id)
    assert result["base_branch"] == "main"
    assert result["new_head"] != result["previous_head"]
    assert result["strategy"] in ("ff-only", "no-ff")
    assert set(result["cleaned_nodes"]) == {"root", "n-fin"}
    assert not (rt.worktrees.worktrees_root / hs.run_id).exists()
    assert (repo / "src" / "final.py").read_text(encoding="utf-8") == "Z = 7\n"
    assert rt.store.get_node(hs.run_id, "root").status == NodeStatus.COMPLETED
    events = rt.store.list_events(hs.run_id)
    assert any(ev["event_type"] == "RUN_FINALIZED" for ev in events)
    assert any(ev["event_type"] == "RUN_CLEANED" for ev in events)

    rt.escalate(
        EscalationEvent(
            event_id="esc-finalize-block",
            run_id=hs.run_id,
            source_node_id="root",
            severity=SeverityLevel.L4,
            error_type=EscalationErrorType.SECURITY_OR_DATA_RISK,
            scope=["src/final.py"],
            summary="Outstanding security review blocks finalize",
            requested_action=RequestedAction.HUMAN_REVIEW,
        )
    )
    with pytest.raises(InvariantViolationError, match="unresolved escalation"):
        rt.finalize_run_to_base(hs.run_id)


@pytest.mark.parametrize("commit_late_edit", [False, True])
def test_finalize_preserves_late_child_changes(tmp_path: Path, commit_late_edit: bool) -> None:
    repo = _init_repo(tmp_path)
    rt = TreeRuntime(repo)
    rid = rt.init_run(goal="finalize selectively").run_id
    node, _ = rt.spawn_and_run(
        run_id=rid, parent_id="root", node_id="n-late", role=NodeRole.LEAF,
        model=ModelKind.MOCK,
        contract=NodeContract(title="feature", goal="add feature", allowed_paths=["feature.py"],
                              write_mode=WriteMode.WORKTREE_WRITE),
        prompt=json.dumps({"mode": "write_only", "file": "feature.py", "content": "x=1\n"}),
    )
    assert rt.merge_child(run_id=rid, child_node_id=node.node_id).status == "MERGED"
    work = Path(node.worktree_path)
    (work / "late.txt").write_text("keep")
    if commit_late_edit:
        subprocess.run(["git", "add", "late.txt"], cwd=work, check=True)
        subprocess.run(["git", "commit", "-m", "late"], cwd=work, check=True)
    result = rt.finalize_run_to_base(rid)
    assert (repo / "feature.py").exists()
    assert result["cleaned_nodes"] == ["root"]
    assert node.node_id in result["cleanup_warnings"]
    assert (work / "late.txt").read_text() == "keep"


def test_cross_process_merge_preserves_measured_tokens(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path)
    rt1 = TreeRuntime(repo)
    hs = rt1.init_run(goal="cross-process measured tokens")

    prompt = json.dumps(
        {"mode": "write_only", "file": "src/x.py", "content": "A = 1\n"}
    )
    node, exec_res = rt1.spawn_and_run(
        run_id=hs.run_id,
        parent_id="root",
        node_id="n-xproc",
        role=NodeRole.LEAF,
        model=ModelKind.MOCK,
        contract=NodeContract(
            title="Cross Process",
            goal="Write src/x.py",
            allowed_paths=["src/x.py"],
            write_mode=WriteMode.WORKTREE_WRITE,
        ),
        prompt=prompt,
    )
    assert exec_res.exit_code == 0
    assert node.status == NodeStatus.READY_TO_MERGE

    # Simulate a real DSH `--json` CLI spawn in Process 1 that persisted measured tokens.
    with rt1.store._write_tx() as conn:
        rt1.store._append_event(
            conn,
            run_id=hs.run_id,
            node_id="n-xproc",
            event_type="NODE_EXEC_COMPLETED",
            payload={
                "prompt_bytes": 500,
                "output_bytes": 200,
                "duration_ms": 900,
                "measured_input_tokens": 4321,
                "measured_output_tokens": 123,
            },
        )

    # Brand-new runtime simulates Process 2 running `baton merge` with empty in-memory stats.
    rt2 = TreeRuntime(repo)
    res = rt2.merge_child(run_id=hs.run_id, child_node_id="n-xproc")
    assert res.status == "MERGED"
    metrics = rt2.get_run_metrics(hs.run_id)
    node_metrics = metrics.by_node["n-xproc"]
    assert node_metrics.input_tokens == 4321
    assert node_metrics.output_tokens == 123
    assert node_metrics.is_measured is True


def test_cli_resolve_preserves_human_gates(tmp_path, monkeypatch):
    from baton import cli
    from baton.reports import RunReport

    monkeypatch.delenv("BATON_NODE_ID", raising=False)
    repo = _init_repo(tmp_path)
    rt = TreeRuntime(repo)
    rid = rt.init_run(goal="review", root_agent=ModelKind.CODEX).run_id
    for nid in ("n-active", "n-manual"):
        rt.store.add_child_node(AgentNode(
            node_id=nid, run_id=rid, parent_id="root", depth=1, role=NodeRole.LEAF,
            model=ModelKind.MOCK, effort=EffortLevel.LOW,
            contract=NodeContract(title="Review", goal="Read", write_mode=WriteMode.READ_ONLY),
        ))
        rt.store.transition_node(rid, nid, NodeStatus.RUNNING)
    rt.store.transition_node(rid, "n-manual", NodeStatus.PAUSED)
    for eid in ("esc-one", "esc-two"):
        rt.escalate(EscalationEvent(
            event_id=eid, run_id=rid, source_node_id="root", severity=SeverityLevel.L4,
            error_type=EscalationErrorType.SECURITY_OR_DATA_RISK, scope=["root"],
            summary="review required", requested_action=RequestedAction.HUMAN_REVIEW,
        ))
    assert rt.store.get_node(rid, "root").status == NodeStatus.PAUSED
    args = ["resolve", "--repo", str(repo), "--decision", "APPROVE_CONTINUE", "--event", "esc-one"]
    with pytest.raises(SystemExit):
        cli.main(args)
    with monkeypatch.context() as patch:
        patch.setenv("BATON_NODE_ID", "n-worker")
        with pytest.raises(SystemExit, match="human decision"):
            cli.main([*args, "--confirmed"])
    with pytest.raises(SystemExit, match="outside escalation"):
        cli.main([*args, "--confirmed", "--target", "n-other"])
    assert len(rt.store.pending_escalations(rid)) == 2
    assert cli.main([*args, "--confirmed"]) == 0
    assert rt.store.get_node(rid, "root").status == NodeStatus.PAUSED
    assert rt.store.get_node(rid, "n-active").status == NodeStatus.PAUSED
    with pytest.raises(SystemExit, match="pending escalation"):
        cli.main([*args, "--confirmed"])
    assert len(RunReport(rt, rid).data["pending_escalations"]) == 1
    assert cli.main([*args[:-1], "esc-two", "--confirmed"]) == 0
    assert rt.store.get_node(rid, "root").status == NodeStatus.RUNNING
    assert not rt.store.pending_escalations(rid)
    assert rt.store.get_node(rid, "n-active").status == NodeStatus.RUNNING
    assert rt.store.get_node(rid, "n-manual").status == NodeStatus.PAUSED
    assert len([e for e in rt.store.list_events(rid) if e["event_type"] == "ESCALATION_RESOLVED"]) == 2

    event = EscalationEvent(
        event_id="esc-review", run_id=rid, source_node_id="root", severity=SeverityLevel.L3,
        error_type=EscalationErrorType.SECURITY_OR_DATA_RISK, scope=["root"],
        summary="review required", requested_action=RequestedAction.HUMAN_REVIEW,
    )
    rt.escalate(event)
    assert rt.store.get_node(rid, "root").status == NodeStatus.ESCALATED
    assert cli.main(["resolve", "--repo", str(repo), "--decision", "DISMISS",
                     "--event", event.event_id, "--confirmed"]) == 0
    with pytest.raises(InvariantViolationError, match="Duplicate escalation"):
        rt.escalate(event)
    assert rt.store.get_node(rid, "root").status == NodeStatus.RUNNING
    assert not rt.store.pending_escalations(rid)
