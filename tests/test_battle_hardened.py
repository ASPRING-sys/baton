from __future__ import annotations

import os
import subprocess
from pathlib import Path
from unittest.mock import Mock

import pytest

from agenttree.handshake import load_active_session
from agenttree.models import AgentNode, HandoffReason, ModelKind, NodeContract, NodeRole, NodeStatus
from agenttree.supervisor import TreeRuntime
from agenttree.worktree import GitWorktreeError, GitWorktreeManager

RUN_ID = "run-20261226-aabbcc"


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(
        ["git", *args], cwd=repo, capture_output=True, encoding="utf-8", check=True
    ).stdout.strip()


@pytest.fixture
def repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.delenv("ATREE_WORKTREES_ROOT", raising=False)
    root = tmp_path / "repo"
    root.mkdir()
    _git(root, "init", "-b", "main")
    _git(root, "config", "user.name", "Test Bot")
    _git(root, "config", "user.email", "test@agenttree.local")
    _git(root, "config", "commit.gpgsign", "false")
    (root / ".gitignore").write_text(".env\n.env.local\nnode_modules/\n.venv/\nvenv/\n*.tmp\n")
    (root / "tracked.txt").write_text("original\n")
    _git(root, "add", ".")
    _git(root, "commit", "-m", "initial snapshot")
    return root


def _running_child(rt: TreeRuntime, nid: str) -> Path:
    """Persist a real checkout and RUNNING state without starting an external adapter."""
    wt = rt.worktrees.create_node_worktree(run_id=RUN_ID, node_id=nid, base_ref="HEAD")
    rt.store.add_child_node(
        AgentNode(
            run_id=RUN_ID,
            node_id=nid,
            parent_id="root",
            depth=1,
            role=NodeRole.LEAF,
            model=ModelKind.MOCK,
            contract=NodeContract(title=nid, goal="test recovery"),
            worktree_path=str(wt.worktree_path),
            work_branch=wt.branch_name,
            base_commit=wt.base_commit,
        )
    )
    rt.store.transition_node(RUN_ID, nid, NodeStatus.RUNNING)
    return wt.worktree_path


def test_good_vs_bad_dirty_handoff_rollback(repo: Path) -> None:
    rt = TreeRuntime(repo)
    base = rt.init_run(run_id=RUN_ID, goal="test handoff").base_commit
    wt = _running_child(rt, "n-edit")
    wip = wt / "wip.txt"
    wip.write_text("keep me\n")
    _, good, _ = rt.handoff_node(
        run_id=RUN_ID, node_id="n-edit", to_model=ModelKind.CODEX,
        reason=HandoffReason.QUOTA_EXHAUSTED,
    )
    assert good.savepoint_commit == _git(wt, "rev-parse", "HEAD") != base
    assert _git(wt, "show", "HEAD:wip.txt") == "keep me"
    assert wip.read_text() == "keep me\n"
    assert _git(wt, "status", "--porcelain") == ""

    (wt / "tracked.txt").write_text("broken\n")
    (wt / "discard.txt").write_text("incomplete\n")
    (wt / "ignored.tmp").touch()
    _, bad, _ = rt.handoff_node(
        run_id=RUN_ID, node_id="n-edit", to_model=ModelKind.DSH_PRO,
        reason=HandoffReason.ERROR_FALLBACK, clean_rollback=True,
    )
    assert bad.savepoint_commit == _git(wt, "rev-parse", "HEAD") == base
    assert "[CLEAN ROLLBACK TO BASE]" in bad.context_summary
    assert "discard.txt" in bad.context_summary and "tracked.txt" in bad.context_summary
    assert (wt / "tracked.txt").read_text() == "original\n"
    assert not any((wt / name).exists() for name in ("wip.txt", "discard.txt", "ignored.tmp"))
    assert _git(wt, "status", "--porcelain") == ""

    wip.write_text("preserve by request")
    rt.handoff_node(
        run_id=RUN_ID, node_id="n-edit", to_model=ModelKind.CODEX,
        reason=HandoffReason.ERROR_FALLBACK, clean_rollback=False,
    )
    assert _git(wt, "show", "HEAD:wip.txt") == "preserve by request"
    rt.handoff_node(
        run_id=RUN_ID, node_id="n-edit", to_model=ModelKind.DSH_PRO,
        reason=HandoffReason.ERROR_FALLBACK,
    )
    assert not wip.exists() and _git(wt, "rev-parse", "HEAD") == base


def test_worktree_hydration_and_safe_junction_removal(repo: Path) -> None:
    manager = GitWorktreeManager(repo)
    source = repo / "node_modules" / "pkg" / "index.js"
    source.parent.mkdir(parents=True)
    content = b"module.exports = 42;\n"
    source.write_bytes(content)
    (repo / ".env").write_text("LOCAL=1\n")
    (repo / ".env.local").write_text("TEST=1\n")
    wt = manager.create_node_worktree(
        run_id=RUN_ID, node_id="n-env", base_ref="HEAD"
    ).worktree_path
    assert (wt / ".env").read_text() == "LOCAL=1\n"
    assert (wt / ".env.local").read_text() == "TEST=1\n"
    assert (wt / "node_modules" / "pkg" / "index.js").samefile(source)
    (wt / ".env").write_text("LOCAL=2\n")
    assert manager._hydrate_worktree(wt) == []
    assert (wt / ".env").read_text() == "LOCAL=2\n"
    manager.remove_worktree(run_id=RUN_ID, node_id="n-env")
    assert not wt.exists()
    assert source.read_bytes() == content
    assert (repo / ".env").read_text() == "LOCAL=1\n"

    bare = manager.create_node_worktree(
        run_id=RUN_ID, node_id="n-bare", base_ref="HEAD", hydrate_env=False
    ).worktree_path
    assert not (bare / ".env").exists() and not (bare / "node_modules").exists()
    _git(repo, "add", "-f", ".env.local", "node_modules/pkg/index.js")
    assert manager._hydrate_worktree(bare) == [".env"]


def test_resume_run_recovers_crashed_nodes_cleans_lock_and_switches_root(
    repo: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    rt = TreeRuntime(repo)
    hs = rt.init_run(run_id=RUN_ID, goal="recover", runtime_url="http://localhost:18000")
    done = _running_child(rt, "n-done")
    rt.store.transition_node(RUN_ID, "n-done", NodeStatus.COMPLETED)
    (done / "preserve.txt").write_text("finished")
    crashed = _running_child(rt, "n-crashed")
    (crashed / "dirty.txt").touch()
    (crashed / "tracked.txt").write_text("bad")
    merging = _running_child(rt, "n-merging")
    rt.store.transition_node(RUN_ID, "n-merging", NodeStatus.MERGING)
    (merging / "partial.tmp").touch()
    live = _running_child(rt, "n-live")
    (live / "in-progress.txt").touch()
    lock = Path(_git(crashed, "rev-parse", "--absolute-git-dir")) / "index.lock"
    lock.touch()

    # Reopen the SQLite store after simulated process death.
    rt = TreeRuntime(repo)
    rt._live_trees[(RUN_ID, "n-live")] = Mock()
    monkeypatch.setattr(rt.worktrees, "_has_active_git_process", lambda: False)
    result = rt.resume_run(RUN_ID, new_root_agent=ModelKind.DSH_PRO)
    assert result == {
        "run_id": RUN_ID,
        "removed_locks": [str(lock)],
        "recovered_nodes": ["n-crashed", "n-merging"],
        "preserved_completed": ["n-done"],
        "root_agent": ModelKind.DSH_PRO.value,
    }
    assert not lock.exists() and not (crashed / "dirty.txt").exists()
    assert _git(crashed, "status", "--porcelain") == ""
    assert not (merging / "partial.tmp").exists()
    nodes = rt.store.list_nodes(RUN_ID)
    assert nodes["n-done"].status == NodeStatus.COMPLETED
    assert (done / "preserve.txt").read_text() == "finished"
    assert nodes["n-live"].status == NodeStatus.RUNNING and (live / "in-progress.txt").exists()
    assert nodes["n-crashed"].status == NodeStatus.PAUSED
    assert nodes["n-merging"].status == NodeStatus.FAILED
    assert nodes["root"].model == ModelKind.DSH_PRO
    assert load_active_session(repo) == hs.model_copy(update={"root_agent": ModelKind.DSH_PRO})
    events = rt.store.list_events(RUN_ID)
    assert [e["node_id"] for e in events if e["event_type"] == "CRASH_RECOVERY_RESET"] == result["recovered_nodes"]
    assert rt.resume_run(RUN_ID, new_root_agent=ModelKind.DSH_PRO)["recovered_nodes"] == []
    handoffs = rt.store.list_handoffs(RUN_ID, "root")
    assert len(handoffs) == 1 and handoffs[0].reason == HandoffReason.QUOTA_EXHAUSTED


def test_short_path_worktrees_root_override(repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    short = repo.parent / "w"
    monkeypatch.setenv("ATREE_WORKTREES_ROOT", str(short))
    manager = GitWorktreeManager(repo)
    wt = manager.create_node_worktree(run_id=RUN_ID, node_id="n-short", base_ref="HEAD")
    assert wt.worktree_path == short / RUN_ID / "n-short" / "work"
    assert wt.worktree_path.is_dir()
    assert manager.buffer_dir(RUN_ID, "root").is_relative_to(short)
    for unsafe in (short, short / ".." / "repo", repo):
        with pytest.raises(GitWorktreeError, match="escapes"):
            manager._assert_contained_path(unsafe)
    with pytest.raises(GitWorktreeError):
        manager.work_dir(RUN_ID, "../escape")
    explicit = repo.parent / "explicit"
    assert GitWorktreeManager(repo, worktrees_root=explicit).worktrees_root == explicit
    monkeypatch.setenv("ATREE_WORKTREES_ROOT", "")
    assert GitWorktreeManager(repo).worktrees_root == repo / ".agenttree" / "worktrees"


def test_stale_index_lock_cleanup(repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    manager = GitWorktreeManager(repo)
    lock = repo / ".git" / "index.lock"
    lock.touch()
    monkeypatch.setattr(manager, "_has_active_git_process", lambda: False)
    assert manager.clean_stale_index_locks(min_age_s=3600) == []
    os.utime(lock, (1_600_000_000, 1_600_000_000))
    monkeypatch.setattr(manager, "_has_active_git_process", lambda: True)
    assert manager.clean_stale_index_locks() == [] and lock.exists()
    monkeypatch.setattr(manager, "_has_active_git_process", lambda: False)
    assert manager.clean_stale_index_locks() == [str(lock)]
    assert not lock.exists()
    assert manager.clean_stale_index_locks() == []
