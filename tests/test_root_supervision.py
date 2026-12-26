"""Live Git/worker regression checks. No external model requests."""
from concurrent.futures import ThreadPoolExecutor
import os
from pathlib import Path
import sys
import time

import pytest
from agenttree import cli
from agenttree.commander import CommanderSession
from agenttree.models import ModelKind, EffortLevel, HandoffReason
from agenttree.store import InvariantViolationError
from agenttree.supervisor import TreeRuntime, PreparedInvocation
from agenttree.supervisor import adapters
from tests.test_commander import _git, _init_repo


def _program(source):
    return PreparedInvocation(cmd=[sys.executable, "-c", source], env=dict(os.environ), stdin_text="test")


def test_root_commander_owns_process_and_checkpoints_edits(tmp_path, monkeypatch):
    repo = _init_repo(tmp_path)
    runtime = TreeRuntime(repo)
    rid = runtime.init_run(goal="check", root_agent=ModelKind.CODEX).run_id
    session = CommanderSession(runtime, rid, available_models=[ModelKind.CODEX])
    buf = runtime.worktrees.buffer_dir(rid, "root")
    source = (
        "from pathlib import Path\nimport time\n"
        "Path('answer.txt').write_text('42\\n')\n"
        "for _ in range(300):\n"
        "    if Path('../continue').exists(): break\n"
        "    time.sleep(.05)\n"
        "else: raise RuntimeError('no release')\n"
        "print('done')"
    )
    monkeypatch.setattr(adapters.CodexAdapter, "prepare", lambda *a, **kw: _program(source))
    with ThreadPoolExecutor(1) as threads:
        result = threads.submit(cli._invoke_commander_cli, session, ModelKind.CODEX, EffortLevel.HIGH, "go")
        try:
            deadline = time.monotonic()+10
            while not (buf/"answer.txt").exists() and not result.done() and time.monotonic()<deadline:
                time.sleep(.05)
            other = TreeRuntime(repo)
            assert other.has_worker(rid,"root")
            with pytest.raises(InvariantViolationError):
                other.finalize_run_to_base(rid)
            with pytest.raises(InvariantViolationError):
                other.handoff_node(run_id=rid,node_id="root",to_model=ModelKind.DSH,
                                   reason=HandoffReason.MANUAL_HANDOFF)
            assert other.resume_run(rid)["recovered_nodes"] == []
        finally:
            (buf.parent/"continue").touch()
        outcome = result.result(timeout=20)
    assert outcome.ok, outcome
    assert not runtime.has_worker(rid,"root")
    assert not _git(buf, "status", "--porcelain")
    assert _git(buf, "show", "HEAD:answer.txt") == "42"
    assert not (repo/"answer.txt").exists()
    runtime.finalize_run_to_base(rid)
    assert (repo/"answer.txt").read_text().strip() == "42"


def test_dirty_root_is_preserved_without_launch_or_failover(tmp_path):
    runtime = TreeRuntime(_init_repo(tmp_path))
    rid = runtime.init_run(goal="check", root_agent=ModelKind.CODEX).run_id
    root = runtime.store.get_node(rid, "root")
    buf = Path(root.worktree_path)
    original = _git(buf, "rev-parse","HEAD")
    (buf/"mine.txt").write_text("mine")
    with pytest.raises(InvariantViolationError, match="uncommitted"):
        runtime.execute_commander(root, _program("raise SystemExit(1)"), 5)
    assert _git(buf, "rev-parse","HEAD") == original
    assert (buf/"mine.txt").read_text() == "mine"
    assert not runtime.has_worker(rid,"root")


def test_root_rejects_missing_agy_result_and_preserves_wip(tmp_path):
    runtime = TreeRuntime(_init_repo(tmp_path))
    rid = runtime.init_run(goal="check", root_agent=ModelKind.ANTIGRAVITY).run_id
    root = runtime.store.get_node(rid, "root")
    buf = Path(root.worktree_path)
    original = _git(buf, "rev-parse","HEAD")
    program = _program("from pathlib import Path; Path('draft').write_text('wip')")
    outcome = runtime.execute_commander(root, program, 10)
    assert outcome.exit_code and "no final result" in outcome.stdout_tail
    assert _git(buf, "rev-parse","HEAD") == original
    assert (buf/"draft").read_text() == "wip"
    assert not runtime.has_worker(rid,"root")
