"""Cross-process takeover with real Git trials and no provider quota."""
import json
import os
from pathlib import Path
import subprocess
import sys
from types import SimpleNamespace

import pytest

from baton.commander import CommanderSession, build_commander_prompt, load_journal
from baton.handshake import load_active_session, write_active_session
from baton.models import ControlAction, HandoffReason, ModelKind, NodeContract, NodeRole, NodeStatus, WriteMode
from baton.store import InvariantViolationError
from baton.supervisor.adapters import PreparedInvocation
from baton.supervisor.runner import TreeRuntime
from tests.test_bootstrap_runtime import _init_repo


def test_owner_cas_idempotence_and_stale_commander(tmp_path):
    repo = _init_repo(tmp_path)
    rt = TreeRuntime(repo)
    hs = rt.init_run(goal="switch", root_agent=ModelKind.CODEX)
    rid = hs.run_id
    old = CommanderSession(rt, rid)
    old.persist_commander_state()
    new = TreeRuntime(repo)
    args = dict(new_root_agent=ModelKind.ANTIGRAVITY, expect_root=ModelKind.CODEX,
                reason=HandoffReason.MANUAL_HANDOFF)
    new.resume_run(rid, **args)
    write_active_session(repo, hs)  # simulate interrupted snapshot persistence
    new.resume_run(rid, **args)
    assert load_active_session(repo).root_agent == ModelKind.ANTIGRAVITY
    assert load_journal(repo, rid).commander_model == ModelKind.ANTIGRAVITY
    record, = rt.store.list_handoffs(rid)
    assert record.reason == HandoffReason.MANUAL_HANDOFF
    with pytest.raises(InvariantViolationError, match="Root changed"):
        new.resume_run(rid, new_root_agent=ModelKind.DSH, expect_root=ModelKind.CODEX)
    with pytest.raises(InvariantViolationError, match="Root changed"):
        old.persist_commander_state()
    new.handoff_node(run_id=rid, node_id="root", to_model=ModelKind.CODEX,
                     reason=HandoffReason.MANUAL_HANDOFF)
    assert load_active_session(repo).root_agent == ModelKind.CODEX
    assert load_journal(repo, rid).commander_model == ModelKind.CODEX
    with pytest.raises(InvariantViolationError, match="Root changed"):
        old.run_turn("stale even after a round trip")
    assert "Root changed" in old.handle_slash_command("/finalize")


def failed_trial(repo):
    rt = TreeRuntime(repo)
    rid = rt.init_run(goal="repair", root_agent=ModelKind.CODEX).run_id
    node, _ = rt.spawn_and_run(
        run_id=rid, parent_id="root", node_id="n-work", role=NodeRole.LEAF, model=ModelKind.MOCK,
        contract=NodeContract(title="fix", goal="pass check", allowed_paths=["fix.py"],
                              verify_cmd="python -B fix.py", write_mode=WriteMode.WORKTREE_WRITE),
        prompt=json.dumps({"mode": "write_only", "file": "fix.py", "content": "raise SystemExit(1)"}),
    )
    assert rt.merge_child(run_id=rid, child_node_id=node.node_id).status == "VERIFY_FAILED"
    return rt, rid, node


def test_verify_repair_in_new_process_preserves_one_attempt_and_both_trials(tmp_path):
    repo = _init_repo(tmp_path)
    rt, rid, node = failed_trial(repo)
    before, = rt.store.list_telemetry(rid)
    assert before.outcome == "ROLLED_BACK"
    wt = Path(node.worktree_path)
    parent = rt.worktrees.buffer_dir(rid, "root")
    other = TreeRuntime(repo)
    other.resume_run(rid, new_root_agent=ModelKind.ANTIGRAVITY, expect_root=ModelKind.CODEX)
    prompt = build_commander_prompt(other, rid, "continue", load_journal(repo, rid))
    assert "--retry-verify" in prompt and str(wt) in prompt
    args = dict(run_id=rid, child_node_id=node.node_id)
    with pytest.raises(InvariantViolationError, match="READY_TO_MERGE"):
        other.merge_child(**args)
    (wt / "extra.txt").write_text("outside")
    with pytest.raises(InvariantViolationError, match="outside child scope"):
        other.merge_child(**args, retry_verify=True)
    (wt / "extra.txt").unlink()
    assert other.merge_child(**args, retry_verify=True).status == "VERIFY_FAILED"
    assert not (parent / "fix.py").exists()
    (wt / "fix.py").write_text("print('ok')")
    assert other.merge_child(**args, retry_verify=True).status == "MERGED"
    assert (parent / "fix.py").exists() and not other.recovery_actions(rid)
    after, = rt.store.list_telemetry(rid)
    assert after.outcome == "ACCEPTED" and after.attempt == before.attempt
    assert after.accepted_files_changed == 1 and not after.first_pass_auto_merged
    assert after.effective_input_tokens() == before.effective_input_tokens()
    assert rt.get_run_metrics(rid).wasted_tokens == 0
    assert [e["payload"]["status"] for e in rt.store.list_events(rid)
            if e["event_type"] == "MERGE_RECORDED"] == ["VERIFY_FAILED", "VERIFY_FAILED", "MERGED"]
    with pytest.raises(InvariantViolationError):
        other.merge_child(**args, retry_verify=True)


def test_manual_git_merge_cannot_be_disguised_as_cancellation(tmp_path):
    rt, rid, node = failed_trial(_init_repo(tmp_path))
    subprocess.run(["git", "merge", "--no-edit", node.work_branch],
                   cwd=rt.worktrees.buffer_dir(rid, "root"), check=True)
    with pytest.raises(InvariantViolationError, match="retry-verify"):
        rt.prune_subtree(run_id=rid, target_node_id=node.node_id, action=ControlAction.CANCEL)
    assert rt.store.get_node(rid, node.node_id).status == NodeStatus.FAILED


def test_dsh_gap_and_context_guard_persist_without_fallback(tmp_path, monkeypatch):
    rt = TreeRuntime(_init_repo(tmp_path))
    rid = rt.init_run(goal="stop").run_id
    events = [
        dict(type="tool_call", tool="pwsh", callId="t"),
        dict(type="status", phase="step_end", turn=1, step=2,
             usage=dict(inputTokens=15, cacheReadTokens=100, outputTokens=4)),
    ]
    lines = "\n".join(map(json.dumps, events))
    code = f"import time;print({lines!r},flush=True);time.sleep(30)"

    def prepare(node, cwd, prompt):
        assert "including cache): 110" in prompt
        return PreparedInvocation([sys.executable, "-c", code], os.environ.copy(), None, True)

    monkeypatch.setattr("baton.supervisor.runner.get_adapter", lambda _: SimpleNamespace(prepare=prepare))
    node, result = rt.spawn_and_run(
        run_id=rid, parent_id="root", node_id="n-limit", role=NodeRole.LEAF, model=ModelKind.DSH,
        prompt="check", timeout_s=10, contract=NodeContract(title="cap", goal="stop", context_budget=110),
    )
    assert node.status == NodeStatus.FAILED and result.exit_code == 125
    assert not rt.store.list_handoffs(rid) and not rt.recovery_actions(rid)
    warning, = TreeRuntime(rt.repo_root).store.usage_warnings(rid)
    assert warning["guard"] == "context_budget_exceeded:115/110"
    assert "missing_steps=1" in warning["usage"]


def test_headless_tool_denial_does_not_bounce_root_to_another_provider(tmp_path):
    from baton.commander import CommanderExecOutcome

    rt = TreeRuntime(_init_repo(tmp_path))
    rid = rt.init_run(goal="recover", root_agent=ModelKind.ANTIGRAVITY).run_id
    session = CommanderSession(
        rt, rid, available_models=[ModelKind.ANTIGRAVITY, ModelKind.CODEX],
        executor_fn=lambda *_: CommanderExecOutcome(
            exit_code=1, stderr="log" * 200 + 'agy: a tool required the "write_file" permission that headless mode cannot prompt for',
        ),
    )
    result = session.run_turn("recover")
    assert not result.success and not result.all_exhausted
    assert "Root retained" in result.assistant_message
    assert not result.failovers and not rt.store.list_handoffs(rid)
    assert load_journal(rt.repo_root, rid).commander_model == ModelKind.ANTIGRAVITY
