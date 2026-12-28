from __future__ import annotations

import subprocess
import sys
from pathlib import Path

from baton.models import NodeContract
from baton.worktree import GitWorktreeError, GitWorktreeManager
import pytest

RUN_ID = "run-20261225-beef01"


def test_git_process_probe_handles_localized_tasklist(monkeypatch):
    notice = "信息: 没有运行的任务匹配指定标准。".encode("gbk")
    output = subprocess.CompletedProcess([], 0, stdout=notice)
    monkeypatch.setattr(subprocess, "run", lambda *args, **kwargs: output)
    assert not GitWorktreeManager._has_active_git_process()
    output.stdout += b'\r\n"Git.EXE","1234","Console"\r\n'
    assert GitWorktreeManager._has_active_git_process()
    output.stdout = b" /usr/bin/git\n"
    assert GitWorktreeManager._has_active_git_process()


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
    _git(repo, "config", "user.email", "test@baton.local")
    (repo / "src" / "a").mkdir(parents=True)
    (repo / "src" / "b").mkdir(parents=True)
    (repo / "src" / "a" / "alpha.py").write_text("VALUE = 1\n", encoding="utf-8")
    (repo / "src" / "b" / "beta.py").write_text("VALUE = 2\n", encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "initial commit")
    base_sha = _git(repo, "rev-parse", "HEAD")
    return repo, base_sha


def test_isolation_clean_auto_merge_and_stats(tmp_path: Path) -> None:
    repo, base_sha = _init_temp_git_repo(tmp_path)
    mgr = GitWorktreeManager(repo)

    buf = mgr.ensure_merge_buffer(run_id=RUN_ID, parent_node_id="root", base_ref=base_sha)
    wt_a = mgr.create_node_worktree(run_id=RUN_ID, node_id="n-a", base_ref=base_sha)
    wt_b = mgr.create_node_worktree(run_id=RUN_ID, node_id="n-b", base_ref=base_sha)

    # Child A edits src/a/alpha.py
    (wt_a.worktree_path / "src" / "a" / "alpha.py").write_text("VALUE = 10\n", encoding="utf-8")
    _git(wt_a.worktree_path, "add", ".")
    _git(wt_a.worktree_path, "commit", "-m", "update alpha")

    # Child B edits src/b/beta.py
    (wt_b.worktree_path / "src" / "b" / "beta.py").write_text("VALUE = 20\n", encoding="utf-8")
    _git(wt_b.worktree_path, "add", ".")
    _git(wt_b.worktree_path, "commit", "-m", "update beta")

    # Main branch must stay completely untouched and clean
    assert _git(repo, "rev-parse", "main") == base_sha
    assert _git(repo, "status", "--porcelain") == ""

    py_ok = f'"{sys.executable}" -c "import pathlib; assert pathlib.Path(\'src/a/alpha.py\').exists()"'
    res_a = mgr.merge_child_to_parent_buffer(
        run_id=RUN_ID,
        parent_node_id="root",
        child_node_id="n-a",
        child_branch=wt_a.branch_name,
        child_base_commit=wt_a.base_commit,
        contract=NodeContract(
            title="Alpha",
            goal="Update alpha",
            allowed_paths=["src/a/"],
            verify_cmd=py_ok,
        ),
    )
    assert res_a.status == "MERGED"
    assert res_a.merge_commit is not None
    assert res_a.savepoint_commit == base_sha

    res_b = mgr.merge_child_to_parent_buffer(
        run_id=RUN_ID,
        parent_node_id="root",
        child_node_id="n-b",
        child_branch=wt_b.branch_name,
        child_base_commit=wt_b.base_commit,
        contract=NodeContract(
            title="Beta",
            goal="Update beta",
            allowed_paths=["src/b/"],
        ),
    )
    assert res_b.status == "MERGED"
    assert (buf.worktree_path / "src" / "a" / "alpha.py").read_text(encoding="utf-8") == "VALUE = 10\n"
    assert (buf.worktree_path / "src" / "b" / "beta.py").read_text(encoding="utf-8") == "VALUE = 20\n"

    stats = mgr.get_worktree_stats(buf.worktree_path, base_sha)
    assert stats.files_changed == 2
    assert stats.insertions == 2
    assert stats.deletions == 2
    assert stats.is_dirty is False

    # Cleanup
    mgr.remove_worktree(run_id=RUN_ID, node_id="n-a", delete_branch=True)
    assert not wt_a.worktree_path.exists()


def test_scope_guard_blocks_out_of_scope_and_rename_escape(tmp_path: Path) -> None:
    repo, base_sha = _init_temp_git_repo(tmp_path)
    mgr = GitWorktreeManager(repo)
    buf = mgr.ensure_merge_buffer(run_id=RUN_ID, parent_node_id="root", base_ref=base_sha)

    wt_bad = mgr.create_node_worktree(run_id=RUN_ID, node_id="n-bad", base_ref=base_sha)
    # Rename an allowed file into a forbidden/out-of-scope directory
    _git(wt_bad.worktree_path, "mv", "src/a/alpha.py", "src/b/escaped.py")
    _git(wt_bad.worktree_path, "commit", "-m", "sneaky rename")

    res = mgr.merge_child_to_parent_buffer(
        run_id=RUN_ID,
        parent_node_id="root",
        child_node_id="n-bad",
        child_branch=wt_bad.branch_name,
        child_base_commit=wt_bad.base_commit,
        contract=NodeContract(
            title="Alpha only",
            goal="Stay in src/a",
            allowed_paths=["src/a/"],
        ),
    )
    assert res.status == "SCOPE_VIOLATION"
    assert "src/b/escaped.py" in res.violating_files
    assert _git(buf.worktree_path, "rev-parse", "HEAD") == base_sha


def test_conflict_aborts_cleanly_and_verify_failure_rolls_back(tmp_path: Path) -> None:
    repo, base_sha = _init_temp_git_repo(tmp_path)
    mgr = GitWorktreeManager(repo)
    buf = mgr.ensure_merge_buffer(run_id=RUN_ID, parent_node_id="root", base_ref=base_sha)

    wt1 = mgr.create_node_worktree(run_id=RUN_ID, node_id="n-1", base_ref=base_sha)
    wt2 = mgr.create_node_worktree(run_id=RUN_ID, node_id="n-2", base_ref=base_sha)
    wt3 = mgr.create_node_worktree(run_id=RUN_ID, node_id="n-3", base_ref=base_sha)

    # n-1 merges cleanly into root/buffer
    (wt1.worktree_path / "src" / "a" / "alpha.py").write_text("VALUE = 111\n", encoding="utf-8")
    _git(wt1.worktree_path, "add", ".")
    _git(wt1.worktree_path, "commit", "-m", "n1 change")
    r1 = mgr.merge_child_to_parent_buffer(
        run_id=RUN_ID,
        parent_node_id="root",
        child_node_id="n-1",
        child_branch=wt1.branch_name,
        child_base_commit=wt1.base_commit,
        contract=NodeContract(title="n1", goal="n1", allowed_paths=["src/a/"]),
    )
    assert r1.status == "MERGED"
    head_after_n1 = r1.merge_commit
    assert head_after_n1 is not None

    # n-2 modifies the same line -> MERGE_CONFLICT, buffer stays clean at head_after_n1
    (wt2.worktree_path / "src" / "a" / "alpha.py").write_text("VALUE = 222\n", encoding="utf-8")
    _git(wt2.worktree_path, "add", ".")
    _git(wt2.worktree_path, "commit", "-m", "n2 conflicting change")
    r2 = mgr.merge_child_to_parent_buffer(
        run_id=RUN_ID,
        parent_node_id="root",
        child_node_id="n-2",
        child_branch=wt2.branch_name,
        child_base_commit=wt2.base_commit,
        contract=NodeContract(title="n2", goal="n2", allowed_paths=["src/a/"]),
    )
    assert r2.status == "MERGE_CONFLICT"
    assert "src/a/alpha.py" in r2.conflict_files
    assert _git(buf.worktree_path, "status", "--porcelain") == ""
    assert _git(buf.worktree_path, "rev-parse", "HEAD") == head_after_n1

    # n-3 merges cleanly in src/b/ but verify_cmd fails -> exact rollback to head_after_n1
    (wt3.worktree_path / "src" / "b" / "beta.py").write_text("VALUE = 999\n", encoding="utf-8")
    _git(wt3.worktree_path, "add", ".")
    _git(wt3.worktree_path, "commit", "-m", "n3 bad logic")
    py_fail = f'"{sys.executable}" -c "import sys; print(\'boom\'); sys.exit(1)"'
    r3 = mgr.merge_child_to_parent_buffer(
        run_id=RUN_ID,
        parent_node_id="root",
        child_node_id="n-3",
        child_branch=wt3.branch_name,
        child_base_commit=wt3.base_commit,
        contract=NodeContract(
            title="n3",
            goal="n3",
            allowed_paths=["src/b/"],
            verify_cmd=py_fail,
        ),
    )
    assert r3.status == "VERIFY_FAILED"
    assert r3.verify_exit_code == 1
    assert "boom" in r3.verify_output_tail
    assert _git(buf.worktree_path, "rev-parse", "HEAD") == head_after_n1
    assert _git(buf.worktree_path, "status", "--porcelain") == ""
    assert (buf.worktree_path / "src" / "b" / "beta.py").read_text(encoding="utf-8") == "VALUE = 2\n"


def test_dsh_audit_regressions_in_worktree_manager(tmp_path: Path) -> None:
    repo, base_sha = _init_temp_git_repo(tmp_path)
    mgr = GitWorktreeManager(repo)

    # Path traversal in run_id / node_id must be rejected BEFORE creating any directories
    with pytest.raises(GitWorktreeError):
        mgr.work_dir("../../outside", "n-a")
    with pytest.raises(GitWorktreeError):
        mgr.create_node_worktree(run_id="../../outside", node_id="n-a", base_ref=base_sha)

    # Plain directory sitting at buffer path must be rejected (cannot hijack main repo)
    fake_buf = repo / ".baton" / "worktrees" / RUN_ID / "root" / "buffer"
    fake_buf.mkdir(parents=True)
    with pytest.raises(GitWorktreeError, match="not a valid Baton Git worktree"):
        mgr.ensure_merge_buffer(run_id=RUN_ID, parent_node_id="root", base_ref=base_sha)
    fake_buf.rmdir()

    # verify_cmd creating an untracked artifact is cleaned; mutating tracked file rolls back
    buf = mgr.ensure_merge_buffer(run_id=RUN_ID, parent_node_id="root", base_ref=base_sha)
    wt = mgr.create_node_worktree(run_id=RUN_ID, node_id="n-v1", base_ref=base_sha)
    (wt.worktree_path / "src" / "a" / "alpha.py").write_text("VALUE = 50\n", encoding="utf-8")
    _git(wt.worktree_path, "add", ".")
    _git(wt.worktree_path, "commit", "-m", "v1 change")

    # Mutating a tracked file during verify_cmd must fail verification and rollback
    mutate_tracked = (
        f'"{sys.executable}" -c "import pathlib; '
        f'pathlib.Path(\'src/b/beta.py\').write_text(\'DIRTY\')"'
    )
    res_dirty = mgr.merge_child_to_parent_buffer(
        run_id=RUN_ID,
        parent_node_id="root",
        child_node_id="n-v1",
        child_branch=wt.branch_name,
        child_base_commit=wt.base_commit,
        contract=NodeContract(
            title="Dirty verify",
            goal="Should rollback",
            allowed_paths=["src/a/"],
            verify_cmd=mutate_tracked,
        ),
    )
    assert res_dirty.status == "VERIFY_FAILED"
    assert "modified tracked files" in res_dirty.verify_output_tail
    assert _git(buf.worktree_path, "rev-parse", "HEAD") == base_sha
    assert _git(buf.worktree_path, "status", "--porcelain") == ""

    # Untracked temp file created by passing verify_cmd gets cleaned, buffer stays spotless
    make_temp = (
        f'"{sys.executable}" -c "import pathlib; '
        f'pathlib.Path(\'temp_artifact.log\').write_text(\'ok\')"'
    )
    res_clean = mgr.merge_child_to_parent_buffer(
        run_id=RUN_ID,
        parent_node_id="root",
        child_node_id="n-v1",
        child_branch=wt.branch_name,
        child_base_commit=wt.base_commit,
        contract=NodeContract(
            title="Clean verify",
            goal="Should pass and clean temp artifacts",
            allowed_paths=["src/a/"],
            verify_cmd=make_temp,
        ),
    )
    assert res_clean.status == "MERGED"
    assert _git(buf.worktree_path, "status", "--porcelain") == ""
    assert not (buf.worktree_path / "temp_artifact.log").exists()
