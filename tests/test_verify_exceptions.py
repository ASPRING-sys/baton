"""Regression tests: verifier launch OSError and verify_cmd commit change rollback."""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from agenttree.models import NodeContract
from agenttree.worktree import GitWorktreeManager

RUN_ID = "run-20261226-9ed2a2"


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


def _init_temp_git_repo(tmp_path: Path) -> tuple[Path, str]:
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-b", "main")
    _git(repo, "config", "user.name", "Test Bot")
    _git(repo, "config", "user.email", "test@agenttree.local")
    (repo / "src").mkdir()
    (repo / "src" / "alpha.py").write_text("VALUE = 1\n", encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "initial commit")
    return repo, _git(repo, "rev-parse", "HEAD")


def _prep_child_commit(
    mgr: GitWorktreeManager, base_sha: str, child_node_id: str
) -> tuple[Path, str, str]:
    wt = mgr.create_node_worktree(
        run_id=RUN_ID, node_id=child_node_id, base_ref=base_sha
    )
    (wt.worktree_path / "src" / "alpha.py").write_text("VALUE = 10\n", encoding="utf-8")
    _git(wt.worktree_path, "add", ".")
    _git(wt.worktree_path, "commit", "-m", "child change")
    return wt.worktree_path, wt.branch_name, wt.base_commit


def test_verifier_launch_oserror_rolls_back(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo, base_sha = _init_temp_git_repo(tmp_path)
    mgr = GitWorktreeManager(repo)
    buf = mgr.ensure_merge_buffer(run_id=RUN_ID, parent_node_id="root", base_ref=base_sha)
    wt_dir, wt_branch, wt_base = _prep_child_commit(mgr, base_sha, "n-a")

    def _launch_failure(*args: object, **kwargs: object) -> None:
        raise OSError("cannot launch verifier")

    monkeypatch.setattr(
        "agenttree.supervisor.job_windows.run_managed_command", _launch_failure
    )

    with pytest.raises(OSError, match="cannot launch verifier"):
        mgr.merge_child_to_parent_buffer(
            run_id=RUN_ID,
            parent_node_id="root",
            child_node_id="n-a",
            child_branch=wt_branch,
            child_base_commit=wt_base,
            contract=NodeContract(
                title="Alpha",
                goal="Update alpha",
                allowed_paths=["src/"],
                verify_cmd="this-command-does-not-exist",
            ),
        )

    # The buffer must be restored to the savepoint and clean before propagating.
    assert _git(buf.worktree_path, "rev-parse", "HEAD") == base_sha
    assert _git(buf.worktree_path, "status", "--porcelain") == ""
    assert (
        _git(buf.worktree_path, "rev-parse", "--abbrev-ref", "HEAD")
        == mgr.buffer_branch_name(RUN_ID, "root")
    )


def test_verify_commit_change_rolls_back(tmp_path: Path) -> None:
    repo, base_sha = _init_temp_git_repo(tmp_path)
    mgr = GitWorktreeManager(repo)
    buf = mgr.ensure_merge_buffer(run_id=RUN_ID, parent_node_id="root", base_ref=base_sha)
    _, wt_branch, wt_base = _prep_child_commit(mgr, base_sha, "n-a")

    # verify_cmd silently creates a new commit: moves HEAD without leaving dirty files.
    commit_cmd = (
        'git -c user.name=Test -c user.email=test@agenttree.local '
        'commit --allow-empty -m "sneaky commit"'
    )
    res = mgr.merge_child_to_parent_buffer(
        run_id=RUN_ID,
        parent_node_id="root",
        child_node_id="n-a",
        child_branch=wt_branch,
        child_base_commit=wt_base,
        contract=NodeContract(
            title="Alpha",
            goal="Update alpha",
            allowed_paths=["src/"],
            verify_cmd=commit_cmd,
        ),
    )

    assert res.status == "VERIFY_FAILED"
    assert res.verify_exit_code == 1
    assert "changed branch or commit" in res.verify_output_tail
    # Rolled back to the savepoint; no sneaky commit survives on the buffer branch.
    assert _git(buf.worktree_path, "rev-parse", "HEAD") == base_sha
    assert _git(buf.worktree_path, "status", "--porcelain") == ""
    assert (
        _git(buf.worktree_path, "rev-parse", "--abbrev-ref", "HEAD")
        == mgr.buffer_branch_name(RUN_ID, "root")
    )
