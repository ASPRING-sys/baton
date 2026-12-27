"""Regression tests for per-attempt token accounting across handoff and new runtimes."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

from baton.models import (
    HandoffReason,
    ModelKind,
    NodeContract,
    NodeRole,
    NodeStatus,
)
from baton.supervisor import PreparedInvocation, TreeRuntime
from baton.supervisor import runner as runner_module


def _git(repo: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", *args],
        cwd=str(repo),
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=True,
    )
    return proc.stdout.strip()


def _init_repo(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-b", "main")
    _git(repo, "config", "user.name", "Test Bot")
    _git(repo, "config", "user.email", "test@baton.local")
    (repo / "src").mkdir()
    (repo / "src" / "core.py").write_text("X = 1\n", encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "init")
    return repo


class _AccountingAdapter:
    """Local test adapter that writes a file and emits measured token usage."""

    name = "accounting-test"

    def __init__(self, specs: dict[ModelKind, tuple[int, int, str, str]]) -> None:
        self._specs = specs

    def prepare(self, node, worktree_path, prompt, *, base_env=None) -> PreparedInvocation:
        input_tokens, output_tokens, rel_path, content = self._specs[node.model]
        script = (
            "import json, sys\n"
            "from pathlib import Path\n"
            "rel, content, input_tokens, output_tokens = sys.argv[1:5]\n"
            "target = Path.cwd() / rel\n"
            "target.parent.mkdir(parents=True, exist_ok=True)\n"
            "target.write_text(content, encoding='utf-8')\n"
            "print(json.dumps({'usage': {'input_tokens': int(input_tokens), "
            "'output_tokens': int(output_tokens)}}))\n"
        )
        cmd = [
            sys.executable,
            "-B",
            "-c",
            script,
            rel_path,
            content,
            str(input_tokens),
            str(output_tokens),
        ]
        return PreparedInvocation(
            cmd=cmd,
            env=dict(os.environ),
            stdin_text=prompt,
            suppress_stderr=False,
        )


def test_ready_to_merge_attempt_survives_manual_handoff_and_new_runtime(
    tmp_path: Path,
    monkeypatch,
) -> None:
    prior_in, prior_out = 1800, 400
    successor_in, successor_out = 900, 300
    specs = {
        ModelKind.CODEX: (prior_in, prior_out, "src/prior.py", "PRIOR = 1\n"),
        ModelKind.DSH_PRO: (successor_in, successor_out, "src/successor.py", "SUCCESSOR = 1\n"),
    }
    monkeypatch.setattr(runner_module, "get_adapter", lambda model: _AccountingAdapter(specs))

    repo = _init_repo(tmp_path)
    rid = TreeRuntime(repo).init_run(goal="Attempt accounting", workflow_version="v0.1").run_id

    first_runtime = TreeRuntime(repo)
    node, _ = first_runtime.spawn_and_run(
        run_id=rid,
        parent_id="root",
        node_id="n-account",
        role=NodeRole.LEAF,
        model=ModelKind.CODEX,
        contract=NodeContract(
            title="Accounting Node",
            goal="Produce work for accounting",
            allowed_paths=["src/prior.py", "src/successor.py"],
        ),
        prompt="do the work",
    )
    assert node.status == NodeStatus.READY_TO_MERGE

    # A brand-new runtime shares only the persisted SQLite state, not in-memory stats.
    handoff_runtime = TreeRuntime(repo)
    handed_off, handoff_record, exec_res = handoff_runtime.handoff_node(
        run_id=rid,
        node_id="n-account",
        to_model=ModelKind.DSH_PRO,
        reason=HandoffReason.MANUAL_HANDOFF,
        resume_with_adapter=True,
        timeout_s=60.0,
    )
    assert exec_res is not None and exec_res.exit_code == 0
    assert handed_off.model == ModelKind.DSH_PRO
    assert handoff_record.from_tokens == prior_in + prior_out
    assert handoff_runtime.store.get_node(rid, "n-account").status == NodeStatus.READY_TO_MERGE

    # Merge from yet another fresh runtime to verify all accounting is persisted, not cached.
    merge_runtime = TreeRuntime(repo)
    merge_result = merge_runtime.merge_child(run_id=rid, child_node_id="n-account")
    assert merge_result.status == "MERGED"

    metrics = merge_runtime.get_run_metrics(rid)
    assert metrics.total_attempts == 2

    prior = metrics.by_model[ModelKind.CODEX.value]
    successor = metrics.by_model[ModelKind.DSH_PRO.value]
    assert prior.attempts == 1
    assert prior.input_tokens == prior_in
    assert prior.output_tokens == prior_out
    assert prior.measured_attempts == 1
    assert successor.attempts == 1
    assert successor.input_tokens == successor_in
    assert successor.output_tokens == successor_out
    assert successor.measured_attempts == 1

    node_metrics = metrics.by_node["n-account"]
    assert node_metrics.attempts == 2
    assert node_metrics.input_tokens == prior_in + successor_in
    assert node_metrics.output_tokens == prior_out + successor_out
    assert node_metrics.by_model == {
        ModelKind.CODEX.value: prior_in + prior_out,
        ModelKind.DSH_PRO.value: successor_in + successor_out,
    }

    # Pre-v0.16 databases have no model or attempt fields in execution events.
    with merge_runtime.store._write_tx() as conn:
        conn.execute(
            """UPDATE events SET payload_json=json_remove(payload_json, '$.model', '$.effort', '$.attempt')
               WHERE run_id=? AND event_type='NODE_EXEC_COMPLETED'""", (rid,)
        )
    replayed = TreeRuntime(repo).store.list_telemetry(rid)
    assert {(r.attempt, r.model, r.outcome) for r in replayed} == {
        (1, ModelKind.CODEX, "HANDED_OFF"),
        (2, ModelKind.DSH_PRO, "ACCEPTED"),
    }
    assert merge_runtime.get_run_metrics(rid).total_tokens == metrics.total_tokens
