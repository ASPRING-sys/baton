"""Integration checks for the actual commit published by finalize."""
from __future__ import annotations

import json
from pathlib import Path
import sys

import pytest

from baton import __version__
from baton.cli import build_parser
from baton.models import ModelKind, NodeContract, NodeRole, NodeStatus, RunPolicy, WriteMode
from baton.supervisor.runner import TreeRuntime
from baton.worktree import GitWorktreeError
from tests.test_worktree_manager import _git, _init_temp_git_repo


def _project(tmp_path: Path):
    repo, _ = _init_temp_git_repo(tmp_path)
    (repo / "amount").write_text("2")
    (repo / "limit").write_text("10")
    (repo / "check.py").write_text(
        "from pathlib import Path\n"
        "assert int(Path('amount').read_text()) <= int(Path('limit').read_text())\n"
    )
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "rules")
    rt = TreeRuntime(repo)
    rid = rt.init_run(goal="change amount", policy=RunPolicy(verify_timeout_s=42)).run_id
    return repo, rt, rid, rt.worktrees.buffer_dir(rid, "root")


def test_diverged_commit_must_pass_child_gate_before_publish(tmp_path, monkeypatch):
    repo, rt, rid, buf = _project(tmp_path)
    from baton.supervisor import job_windows
    run = job_windows.run_managed_command
    limits = []

    def capture(*args, **kwargs):
        limits.append(kwargs["timeout_s"])
        return run(*args, **kwargs)

    monkeypatch.setattr(job_windows, "run_managed_command", capture)
    _, result = rt.spawn_and_run(
        run_id=rid, parent_id="root", node_id="n-limit", role=NodeRole.LEAF,
        model=ModelKind.MOCK,
        contract=NodeContract(
            title="usage", goal="increase usage", allowed_paths=["amount"],
            write_mode=WriteMode.WORKTREE_WRITE, verify_cmd=f'"{sys.executable}" check.py',
        ),
        prompt=json.dumps(dict(mode="write_only", file="amount", content="8")),
    )
    assert result.exit_code == 0
    assert rt.merge_child(run_id=rid, child_node_id="n-limit").status == "MERGED"
    (repo / "limit").write_text("5")
    _git(repo, "commit", "-am", "lower limit in parallel")
    before = _git(repo, "rev-parse", "HEAD")
    worktrees = _git(repo, "worktree", "list", "--porcelain")
    rt = TreeRuntime(repo)
    with pytest.raises(GitWorktreeError, match="Final verification failed"):
        rt.finalize_run_to_base(rid)
    assert _git(repo, "rev-parse", "HEAD") == before
    assert _git(repo, "worktree", "list", "--porcelain") == worktrees
    assert rt.store.get_node(rid, "root").status == NodeStatus.RUNNING
    assert not any(e["event_type"] == "RUN_FINALIZED" for e in rt.store.list_events(rid))
    assert (buf / "amount").read_text() == "8"
    (repo / "limit").write_text("9")
    _git(repo, "commit", "-am", "allow this usage")
    out = rt.finalize_run_to_base(rid)
    assert out["strategy"] == "no-ff"
    assert out["new_head"] == _git(repo, "rev-parse", "HEAD")
    assert (repo / "amount").read_text() == "8" and (repo / "limit").read_text() == "9"
    assert limits == [42, 42, 42]


def test_unverified_drift_and_mutating_final_gate_fail_closed(tmp_path):
    repo, rt, rid, buf = _project(tmp_path)
    (buf / "amount").write_text("8")
    _git(buf, "commit", "-am", "usage")
    before = _git(repo, "rev-parse", "HEAD")
    with pytest.raises(GitWorktreeError, match="modified the candidate"):
        rt.finalize_run_to_base(rid, verify_cmd="echo 9 > amount")
    assert _git(repo, "rev-parse", "HEAD") == before
    (repo / "limit").write_text("9")
    _git(repo, "commit", "-am", "parallel change")
    with pytest.raises(GitWorktreeError, match="diverged"):
        rt.finalize_run_to_base(rid)
    assert (repo / "amount").read_text() == "2"
    rt.finalize_run_to_base(rid, verify_cmd=f'"{sys.executable}" check.py')
    assert (repo / "amount").read_text() == "8"


def test_cli_verify_timeout_and_version_defaults():
    parser = build_parser()
    args = ["init-run", "--goal", "large", "--verify-timeout"]
    with pytest.raises(SystemExit):
        parser.parse_args(args + ["0"])
    opts = parser.parse_args(args + ["900"])
    assert opts.verify_timeout == 900
    assert opts.workflow_version == "v" + __version__
