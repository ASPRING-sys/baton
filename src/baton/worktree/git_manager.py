"""Git Worktree & Hierarchical Merge Buffer engine (Stage 1 Packet B).

Enforces docs/PROTOCOL.md Sections 1 & 5 with strict path containment and branch identity guards:
- Run ID and Node ID validated via strict patterns before constructing any branch or path
- Every worktree path verified to reside strictly inside the configured worktrees root
- Every Merge Buffer operation verifies worktree toplevel & checked-out branch match `baton/<run_id>/<parent>/buffer`
- Four deterministic merge gates:
  1. Scope Guard (including rename source + destination checks)
  2. Savepoint capture on parent Merge Buffer
  3. Clean merge trial (`git merge --no-ff --no-edit`) with immediate `--abort` + `clean -fdx` on conflict
  4. Automated verification (`verify_cmd`), tracked-file cleanliness check, and full `reset --hard` + `clean -fdx` rollback on failure
"""

from __future__ import annotations

import os
import shutil
import subprocess
import tempfile
import time
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from baton.handshake import ensure_git_exclude
from baton.models import (
    NodeContract,
    validate_node_id_str,
    validate_run_id_str,
)
from baton.python_env import verification_python_env
from baton.state_machine import check_changed_files_in_scope

_DEPENDENCY_DIRS = ("node_modules", ".venv", "venv")


class GitWorktreeError(RuntimeError):
    """Raised when a Git worktree or merge buffer operation fails unexpectedly."""


@dataclass(frozen=True, slots=True)
class WorktreeInfo:
    node_id: str
    worktree_path: Path
    branch_name: str
    base_commit: str


@dataclass(frozen=True, slots=True)
class MergeResult:
    status: str  # "MERGED" | "SCOPE_VIOLATION" | "MERGE_CONFLICT" | "VERIFY_FAILED"
    merge_commit: str | None = None
    savepoint_commit: str | None = None
    violating_files: tuple[str, ...] = ()
    conflict_files: tuple[str, ...] = ()
    verify_exit_code: int | None = None
    verify_output_tail: str = ""


@dataclass(frozen=True, slots=True)
class WorktreeStats:
    worktree_path: Path
    branch_name: str
    head_commit: str
    files_changed: int
    insertions: int
    deletions: int
    is_dirty: bool


class GitWorktreeManager:
    """Deterministic Git Worktree and Merge Buffer engine for a target repository."""

    @staticmethod
    def ensure_git_repo(
        repo_root: str | Path,
        *,
        default_branch: str = "main",
    ) -> dict[str, Any]:
        """Ensure `repo_root` is an initialized Git repository with at least one HEAD commit.

        Allows Chat-First `baton init-run` to start immediately inside a brand-new empty folder.
        """
        root = Path(repo_root).resolve()
        root.mkdir(parents=True, exist_ok=True)
        initialized_git = False
        created_initial_commit = False

        if not (root / ".git").exists():
            init_proc = subprocess.run(
                ["git", "init", "-b", default_branch],
                cwd=str(root),
                capture_output=True,
                text=True,
                encoding="utf-8",
                timeout=30,
                check=False,
            )
            if init_proc.returncode != 0:
                raise GitWorktreeError(
                    f"git init failed in {root}: {(init_proc.stderr or init_proc.stdout).strip()}"
                )
            initialized_git = True

        head_check = subprocess.run(
            ["git", "rev-parse", "--verify", "HEAD"],
            cwd=str(root),
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=15,
            check=False,
        )
        if head_check.returncode != 0:
            msg = "chore: initial commit (Baton bootstrap)"
            commit_proc = subprocess.run(
                ["git", "commit", "--allow-empty", "-m", msg],
                cwd=str(root),
                capture_output=True,
                text=True,
                encoding="utf-8",
                timeout=20,
                check=False,
            )
            if commit_proc.returncode != 0:
                commit_proc = subprocess.run(
                    [
                        "git",
                        "-c",
                        "user.name=Baton",
                        "-c",
                        "user.email=baton@local",
                        "commit",
                        "--allow-empty",
                        "-m",
                        msg,
                    ],
                    cwd=str(root),
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    timeout=20,
                    check=False,
                )
            if commit_proc.returncode != 0:
                raise GitWorktreeError(
                    f"Failed to create initial commit in {root}: "
                    f"{(commit_proc.stderr or commit_proc.stdout).strip()}"
                )
            created_initial_commit = True

        branch = subprocess.run(
            ["git", "rev-parse", "--abbrev-ref", "HEAD"],
            cwd=str(root),
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=15,
            check=True,
        ).stdout.strip()
        head = subprocess.run(
            ["git", "rev-parse", "HEAD"],
            cwd=str(root),
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=15,
            check=True,
        ).stdout.strip()
        return {
            "repo_root": str(root),
            "initialized_git": initialized_git,
            "created_initial_commit": created_initial_commit,
            "branch": branch,
            "head": head,
        }

    def __init__(
        self,
        repo_root: str | Path,
        *,
        verify_timeout_s: int = 600,
        git_timeout_s: int = 60,
        worktrees_root: str | Path | None = None,
    ) -> None:
        self.repo_root = Path(repo_root).resolve()
        if worktrees_root is None:
            worktrees_root = os.environ.get("BATON_WORKTREES_ROOT") or (
                self.repo_root / ".baton" / "worktrees"
            )
        self.worktrees_root = Path(worktrees_root).resolve()
        self.verify_timeout_s = verify_timeout_s
        self.git_timeout_s = git_timeout_s
        if not (self.repo_root / ".git").exists():
            raise GitWorktreeError(f"Not a Git repository: {self.repo_root}")

    @staticmethod
    def _validate_ids(run_id: str, node_id: str) -> tuple[str, str]:
        try:
            return validate_run_id_str(run_id), validate_node_id_str(node_id)
        except ValueError as exc:
            raise GitWorktreeError(str(exc)) from exc

    @classmethod
    def work_branch_name(cls, run_id: str, node_id: str) -> str:
        rid, nid = cls._validate_ids(run_id, node_id)
        return f"baton/{rid}/{nid}/work"

    @classmethod
    def buffer_branch_name(cls, run_id: str, node_id: str) -> str:
        rid, nid = cls._validate_ids(run_id, node_id)
        return f"baton/{rid}/{nid}/buffer"

    def _assert_contained_path(self, candidate: Path) -> Path:
        resolved = candidate.resolve()
        if not resolved.is_relative_to(self.worktrees_root) or resolved == self.worktrees_root:
            raise GitWorktreeError(
                f"Path escapes worktrees root {self.worktrees_root}: {resolved}"
            )
        return resolved

    def work_dir(self, run_id: str, node_id: str) -> Path:
        rid, nid = self._validate_ids(run_id, node_id)
        return self._assert_contained_path(self.worktrees_root / rid / nid / "work")

    def buffer_dir(self, run_id: str, node_id: str) -> Path:
        rid, nid = self._validate_ids(run_id, node_id)
        return self._assert_contained_path(self.worktrees_root / rid / nid / "buffer")

    def _run_git(
        self,
        args: list[str],
        *,
        cwd: Path | None = None,
        check: bool = True,
    ) -> subprocess.CompletedProcess[str]:
        proc = subprocess.run(
            ["git", *args],
            cwd=str(cwd or self.repo_root),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=self.git_timeout_s,
            check=False,
        )
        if check and proc.returncode != 0:
            raise GitWorktreeError(
                f"git {' '.join(args)} failed (exit {proc.returncode}): "
                f"{(proc.stderr or proc.stdout).strip()}"
            )
        return proc

    def _rev_parse(self, ref: str, *, cwd: Path | None = None) -> str:
        if ref.startswith("-"):
            raise GitWorktreeError(f"Refusing option-like git ref: {ref!r}")
        return self._run_git(["rev-parse", "--verify", ref], cwd=cwd).stdout.strip()

    def _branch_exists(self, branch_name: str) -> bool:
        proc = self._run_git(
            ["show-ref", "--verify", "--quiet", f"refs/heads/{branch_name}"],
            check=False,
        )
        return proc.returncode == 0

    def _assert_worktree_identity(self, wt_dir: Path, expected_branch: str) -> None:
        """Verify wt_dir is a real dedicated Git worktree on expected_branch (never main repo)."""
        self._assert_contained_path(wt_dir)
        if not wt_dir.is_dir() or not (wt_dir / ".git").exists():
            raise GitWorktreeError(
                f"Directory is not a valid Baton Git worktree: {wt_dir}"
            )
        toplevel = Path(
            self._run_git(["rev-parse", "--show-toplevel"], cwd=wt_dir).stdout.strip()
        ).resolve()
        if toplevel != wt_dir.resolve():
            raise GitWorktreeError(
                f"Worktree toplevel mismatch: expected {wt_dir.resolve()}, got {toplevel}"
            )
        current_branch = self._run_git(
            ["rev-parse", "--abbrev-ref", "HEAD"], cwd=wt_dir
        ).stdout.strip()
        if current_branch != expected_branch:
            raise GitWorktreeError(
                f"Worktree branch mismatch in {wt_dir}: expected {expected_branch!r}, got {current_branch!r}"
            )

    def create_node_worktree(
        self,
        *,
        run_id: str,
        node_id: str,
        base_ref: str,
        hydrate_env: bool = True,
    ) -> WorktreeInfo:
        branch = self.work_branch_name(run_id, node_id)
        target_dir = self.work_dir(run_id, node_id)
        base_commit = self._rev_parse(base_ref)
        ensure_git_exclude(self.repo_root)

        if target_dir.exists():
            raise GitWorktreeError(f"Worktree directory already exists: {target_dir}")
        target_dir.parent.mkdir(parents=True, exist_ok=True)

        if self._branch_exists(branch):
            self._run_git(["worktree", "add", str(target_dir), branch])
        else:
            self._run_git(["worktree", "add", "-b", branch, str(target_dir), base_commit])

        self._assert_worktree_identity(target_dir, branch)
        if hydrate_env:
            self._hydrate_worktree(target_dir)
        return WorktreeInfo(
            node_id=node_id,
            worktree_path=target_dir,
            branch_name=branch,
            base_commit=base_commit,
        )

    def _hydrate_worktree(self, target_dir: Path) -> list[str]:
        """Copy local settings and share dependency trees without overwriting checkout files."""
        target_dir = self._assert_contained_path(target_dir)
        hydrated = []
        for name in (".env", ".env.local", *_DEPENDENCY_DIRS):
            src, dst = self.repo_root / name, target_dir / name
            directory = name in _DEPENDENCY_DIRS
            if os.path.lexists(dst) or not (src.is_dir() if directory else src.is_file()):
                continue
            tracked = self._run_git(["ls-files", "--error-unmatch", "--", name], check=False)
            if tracked.returncode != 1:  # Fail closed on Git errors other than an unmatched path.
                continue
            if not directory:
                shutil.copy2(src, dst)
            else:
                try:
                    if os.name == "nt":
                        # Expand the path inside quotes, even for cmd metacharacters.
                        subprocess.run(
                            f'cmd /d /v:off /c mklink /J {name} "%BATON_LINK_SOURCE%"',
                            executable=os.environ.get("COMSPEC", "cmd.exe"),
                            cwd=target_dir,
                            env={**os.environ, "BATON_LINK_SOURCE": str(src)},
                            capture_output=True,
                            check=True,
                            timeout=self.git_timeout_s,
                        )
                    else:
                        os.symlink(src, dst, target_is_directory=True)
                except (OSError, subprocess.SubprocessError):
                    continue
            # A directory-only ignore rule (e.g. node_modules/) misses a POSIX
            # symlink. Keep hydrated files and links out of automatic git add -A.
            ignored = self._run_git(["check-ignore", "-q", "--", name], cwd=target_dir, check=False)
            if ignored.returncode != 0:
                ensure_git_exclude(self.repo_root, f"/{name}")
            hydrated.append(name)
        return hydrated

    @staticmethod
    def _unlink_dependency_links(safe_dir: Path) -> None:
        """Detach links without resolving them. Never proceed with cleanup if this fails."""
        for name in _DEPENDENCY_DIRS:
            path = safe_dir / name
            if os.path.isjunction(path):
                os.rmdir(path)
            elif path.is_symlink():
                os.unlink(path)

    @staticmethod
    def _has_active_git_process() -> bool:
        cmd = (
            ["tasklist", "/FI", "IMAGENAME eq git.exe", "/NH", "/FO", "CSV"]
            if os.name == "nt" else ["ps", "-A", "-o", "comm="]
        )
        try:
            output = subprocess.run(cmd, capture_output=True, check=True, timeout=5).stdout
        except (OSError, subprocess.SubprocessError):
            # An unavailable process list is not evidence that an index lock is stale.
            return True
        # A detached tasklist can print its "no matches" message in the local
        # code page. ntpath.basename decodes bytes as UTF-8 on Windows.
        for line in output.splitlines():
            image = line.split(b",", 1)[0].strip().strip(b'"')
            if image.replace(b"\\", b"/").rsplit(b"/", 1)[-1].lower() in (b"git", b"git.exe"):
                return True
        return False

    def clean_stale_index_locks(
        self, extra_dirs: Sequence[Path] = (), *, min_age_s: float = 0.0
    ) -> list[str]:
        """Remove stale index locks only from this repository and its linked worktrees."""
        common = self._run_git(["rev-parse", "--git-common-dir"]).stdout.strip()
        git_root = (self.repo_root / common).resolve()
        locks = {git_root / "index.lock"}
        for directory in dict.fromkeys((self.repo_root, *extra_dirs)):
            if directory != self.repo_root:
                directory = self._assert_contained_path(directory)
            if not (directory / ".git").is_file():
                continue
            proc = self._run_git(["rev-parse", "--git-dir"], cwd=directory, check=False)
            if proc.returncode == 0:
                git_dir = (directory / proc.stdout.strip()).resolve()
                if git_dir.parent == git_root / "worktrees":
                    locks.add(git_dir / "index.lock")

        candidates = [lock for lock in sorted(locks) if lock.is_file()]
        if not candidates or self._has_active_git_process():
            return []
        removed = []
        for lock in candidates:
            try:
                if min_age_s <= 0 or time.time() - lock.stat().st_mtime >= min_age_s:
                    lock.unlink()
                    removed.append(str(lock))
            except FileNotFoundError:
                continue
        return removed

    def ensure_merge_buffer(
        self,
        *,
        run_id: str,
        parent_node_id: str,
        base_ref: str,
    ) -> WorktreeInfo:
        branch = self.buffer_branch_name(run_id, parent_node_id)
        target_dir = self.buffer_dir(run_id, parent_node_id)
        base_commit = self._rev_parse(base_ref)
        ensure_git_exclude(self.repo_root)

        if target_dir.exists():
            self._assert_worktree_identity(target_dir, branch)
            head = self._rev_parse("HEAD", cwd=target_dir)
            return WorktreeInfo(
                node_id=parent_node_id,
                worktree_path=target_dir,
                branch_name=branch,
                base_commit=head,
            )

        target_dir.parent.mkdir(parents=True, exist_ok=True)
        if self._branch_exists(branch):
            self._run_git(["worktree", "add", str(target_dir), branch])
        else:
            self._run_git(["worktree", "add", "-b", branch, str(target_dir), base_commit])

        self._assert_worktree_identity(target_dir, branch)
        return WorktreeInfo(
            node_id=parent_node_id,
            worktree_path=target_dir,
            branch_name=branch,
            base_commit=base_commit,
        )

    def _collect_changed_paths(self, base_commit: str, child_branch: str) -> list[str]:
        """Collect all touched repo-relative paths, including both sides of renames/copies."""
        proc = self._run_git(
            ["diff", "--name-status", "-z", "-M", f"{base_commit}..{child_branch}"]
        )
        raw = proc.stdout
        if not raw:
            return []
        tokens = [t for t in raw.split("\0") if t != ""]
        paths: list[str] = []
        idx = 0
        while idx < len(tokens):
            status = tokens[idx]
            idx += 1
            if status.startswith(("R", "C")):
                if idx + 1 < len(tokens):
                    paths.append(tokens[idx])
                    paths.append(tokens[idx + 1])
                    idx += 2
                else:
                    break
            else:
                if idx < len(tokens):
                    paths.append(tokens[idx])
                    idx += 1
        return paths

    def merge_child_to_parent_buffer(
        self,
        *,
        run_id: str,
        parent_node_id: str,
        child_node_id: str,
        child_branch: str,
        child_base_commit: str,
        contract: NodeContract,
        verify_timeout_s: int | None = None,
    ) -> MergeResult:
        allowed_branches = {
            self.work_branch_name(run_id, child_node_id),
            self.buffer_branch_name(run_id, child_node_id),
        }
        if child_branch not in allowed_branches:
            raise GitWorktreeError(
                f"child_branch mismatch: expected one of {sorted(allowed_branches)!r}, got {child_branch!r}"
            )
        expected_buf_branch = self.buffer_branch_name(run_id, parent_node_id)
        buf_dir = self.buffer_dir(run_id, parent_node_id)
        self._assert_worktree_identity(buf_dir, expected_buf_branch)

        # Pin the merged source to the exact commit the Scope Guard checks, so a
        # concurrent child_branch advance cannot slip past the scope gate.
        child_sha = self._rev_parse(child_branch)

        # Ensure child_base_commit is an ancestor of the pinned child commit so Scope
        # Guard cannot be bypassed
        anc_check = self._run_git(
            ["merge-base", "--is-ancestor", child_base_commit, child_sha],
            check=False,
        )
        if anc_check.returncode != 0:
            raise GitWorktreeError(
                f"child_base_commit {child_base_commit!r} is not an ancestor of {child_branch!r}"
            )

        # Ensure parent Merge Buffer starts clean before attempting merge
        dirty_check = self._run_git(["status", "--porcelain"], cwd=buf_dir).stdout.strip()
        if dirty_check:
            raise GitWorktreeError(
                f"Parent Merge Buffer {buf_dir} is dirty before merge: {dirty_check}"
            )

        # Gate 1: Scope Guard (strictly before touching Merge Buffer)
        changed_paths = self._collect_changed_paths(child_base_commit, child_sha)
        violations = check_changed_files_in_scope(
            changed_paths,
            contract.allowed_paths,
            contract.forbidden_paths,
        )
        if violations:
            return MergeResult(
                status="SCOPE_VIOLATION",
                savepoint_commit=self._rev_parse("HEAD", cwd=buf_dir),
                violating_files=tuple(sorted(set(violations))),
            )

        # Gate 2: Record savepoint commit on Merge Buffer
        savepoint = self._rev_parse("HEAD", cwd=buf_dir)

        # Gates 3 & 4: merge trial + verification. Any unexpected exception after the
        # merge starts (verifier launch failure, timeout, Git check/cleanup error)
        # restores the parent's savepoint before the error propagates.
        try:
            # Gate 3: Merge trial (`--no-ff` guarantees a distinct merge commit per child)
            merge_msg = f"baton({run_id}): merge {child_node_id} into {parent_node_id}/buffer"
            merge_proc = self._run_git(
                ["merge", "--no-ff", "--no-edit", "-m", merge_msg, child_sha],
                cwd=buf_dir,
                check=False,
            )
            if merge_proc.returncode != 0:
                unmerged = self._run_git(
                    ["diff", "--name-only", "--diff-filter=U"],
                    cwd=buf_dir,
                    check=False,
                ).stdout.splitlines()
                conflict_files = tuple(sorted(f.strip() for f in unmerged if f.strip()))
                self.rollback_buffer_to_savepoint(
                    run_id=run_id,
                    parent_node_id=parent_node_id,
                    savepoint_commit=savepoint,
                )
                if not conflict_files:
                    raise GitWorktreeError(
                        f"git merge failed without unmerged conflict files: "
                        f"{(merge_proc.stderr or merge_proc.stdout).strip()}"
                    )
                return MergeResult(
                    status="MERGE_CONFLICT",
                    savepoint_commit=savepoint,
                    conflict_files=conflict_files,
                    verify_output_tail=(merge_proc.stderr or merge_proc.stdout)[-2000:],
                )

            merge_commit = self._rev_parse("HEAD", cwd=buf_dir)

            # Gate 4: Automated verification command inside Merge Buffer (Job Object managed!)
            if contract.verify_cmd:
                from baton.supervisor.job_windows import run_managed_command

                limit = verify_timeout_s or self.verify_timeout_s
                with verification_python_env(
                    buf_dir,
                    command=contract.verify_cmd,
                    temp_parent=buf_dir.parent,
                ) as verify_env:
                    out = run_managed_command(
                        contract.verify_cmd,
                        cwd=buf_dir,
                        env=verify_env,
                        timeout_s=float(limit),
                        shell=True,
                    )
                if out.timed_out:
                    combined_tail = f"Verification timed out after {limit}s"
                else:
                    combined_tail = (out.stdout + "\n" + out.stderr).strip()[-2000:]
                exit_code = out.exit_code

                if exit_code != 0 or out.timed_out:
                    self.rollback_buffer_to_savepoint(
                        run_id=run_id,
                        parent_node_id=parent_node_id,
                        savepoint_commit=savepoint,
                    )
                    return MergeResult(
                        status="VERIFY_FAILED",
                        savepoint_commit=savepoint,
                        verify_exit_code=exit_code,
                        verify_output_tail=combined_tail,
                    )

                # Verification must not move the buffer branch or advance its commit.
                branch_changed = (
                    self._run_git(
                        ["rev-parse", "--abbrev-ref", "HEAD"], cwd=buf_dir
                    ).stdout.strip()
                    != expected_buf_branch
                )
                head_changed = self._rev_parse("HEAD", cwd=buf_dir) != merge_commit
                if branch_changed or head_changed:
                    self.rollback_buffer_to_savepoint(
                        run_id=run_id,
                        parent_node_id=parent_node_id,
                        savepoint_commit=savepoint,
                    )
                    return MergeResult(
                        status="VERIFY_FAILED",
                        savepoint_commit=savepoint,
                        verify_exit_code=1,
                        verify_output_tail=(
                            f"verify_cmd changed branch or commit: "
                            f"branch_changed={branch_changed}, head_changed={head_changed}"
                        ),
                    )

                # Ensure verification did not mutate tracked files; clean untracked/ignored build artifacts
                tracked_dirty = (
                    self._run_git(["diff", "--name-only"], cwd=buf_dir).stdout.strip()
                    or self._run_git(["diff", "--cached", "--name-only"], cwd=buf_dir).stdout.strip()
                )
                if tracked_dirty:
                    self.rollback_buffer_to_savepoint(
                        run_id=run_id,
                        parent_node_id=parent_node_id,
                        savepoint_commit=savepoint,
                    )
                    return MergeResult(
                        status="VERIFY_FAILED",
                        savepoint_commit=savepoint,
                        verify_exit_code=1,
                        verify_output_tail=f"verify_cmd modified tracked files: {tracked_dirty}",
                    )
                self._run_git(["clean", "-fdx"], cwd=buf_dir, check=True)

            return MergeResult(
                status="MERGED",
                merge_commit=merge_commit,
                savepoint_commit=savepoint,
                verify_exit_code=0 if contract.verify_cmd else None,
            )
        except Exception:
            self._restore_merge_buffer_savepoint(
                run_id=run_id,
                parent_node_id=parent_node_id,
                savepoint_commit=savepoint,
            )
            raise

    def _restore_merge_buffer_savepoint(
        self,
        *,
        run_id: str,
        parent_node_id: str,
        savepoint_commit: str,
    ) -> None:
        """Best-effort savepoint restore when propagating an unexpected merge failure."""
        try:
            self.rollback_buffer_to_savepoint(
                run_id=run_id,
                parent_node_id=parent_node_id,
                savepoint_commit=savepoint_commit,
            )
        except Exception:
            # Never mask the original failure; rollback is best-effort here.
            pass

    def rollback_buffer_to_savepoint(
        self,
        *,
        run_id: str,
        parent_node_id: str,
        savepoint_commit: str,
    ) -> None:
        expected_buf_branch = self.buffer_branch_name(run_id, parent_node_id)
        buf_dir = self.buffer_dir(run_id, parent_node_id)
        # Never clean a checkout if verification switched to an unexpected branch.
        self._assert_worktree_identity(buf_dir, expected_buf_branch)
        self._run_git(["merge", "--abort"], cwd=buf_dir, check=False)
        self._run_git(["reset", "--hard", savepoint_commit], cwd=buf_dir)
        self._run_git(["clean", "-fdx"], cwd=buf_dir)

    def _verified_candidate(
        self, run_id: str, base: str, buffer: str, diverged: bool,
        commands: Sequence[str], timeout: int,
    ) -> str:
        """Test the exact integration commit without touching either live checkout."""
        from baton.supervisor.job_windows import run_managed_command

        parent = self._assert_contained_path(self.worktrees_root / run_id)
        with tempfile.TemporaryDirectory(dir=parent, prefix="verify-") as tmp:
            checkout = self._assert_contained_path(Path(tmp) / "candidate")
            self._run_git(["worktree", "add", "--detach", str(checkout), base if diverged else buffer])
            try:
                if diverged:
                    self._run_git(
                        ["merge", "--no-ff", "--no-edit", "-m",
                         f"baton({run_id}): finalize root/buffer", buffer],
                        cwd=checkout,
                    )
                candidate = self._rev_parse("HEAD", cwd=checkout)
                for cmd in commands:
                    with verification_python_env(
                        checkout,
                        command=cmd,
                        temp_parent=Path(tmp),
                    ) as verify_env:
                        result = run_managed_command(
                            cmd,
                            cwd=checkout,
                            env=verify_env,
                            shell=True,
                            timeout_s=timeout,
                        )
                    if result.timed_out:
                        raise GitWorktreeError(f"Final verification timed out after {timeout}s")
                    if result.exit_code:
                        tail = (result.stdout + "\n" + result.stderr).strip()[-2000:]
                        raise GitWorktreeError(f"Final verification failed ({result.exit_code}): {tail}")
                    if (self._rev_parse("HEAD", cwd=checkout) != candidate
                            or self._run_git(["status", "--porcelain", "-uno"], cwd=checkout).stdout
                            or self._run_git(["symbolic-ref", "-q", "HEAD"], cwd=checkout, check=False).returncode == 0):
                        raise GitWorktreeError("Final verification modified the candidate checkout")
                return candidate
            finally:
                self._run_git(["worktree", "remove", "--force", str(checkout)])

    def finalize_root_buffer_to_base(
        self,
        *,
        run_id: str,
        base_branch: str,
        verify_commands: Sequence[str] = (),
        verify_timeout_s: int | None = None,
    ) -> dict[str, str]:
        """Merge verified `root/buffer` onto `base_branch` after explicit human confirmation."""
        buf_branch = self.buffer_branch_name(run_id, "root")
        buf_dir = self.buffer_dir(run_id, "root")
        self._assert_worktree_identity(buf_dir, buf_branch)

        buf_dirty = self._run_git(["status", "--porcelain"], cwd=buf_dir).stdout.strip()
        if buf_dirty:
            raise GitWorktreeError(f"root/buffer worktree is dirty: {buf_dirty}")

        current_branch = self._run_git(["rev-parse", "--abbrev-ref", "HEAD"]).stdout.strip()
        if current_branch != base_branch:
            raise GitWorktreeError(
                f"Main repository is on {current_branch!r}, expected base_branch {base_branch!r}"
            )

        main_dirty = self._run_git(["status", "--porcelain"]).stdout.strip()
        if main_dirty:
            raise GitWorktreeError(
                f"Main repository working tree is dirty; commit or stash before finalizing:\n{main_dirty}"
            )

        prev_head = self._rev_parse("HEAD")
        buffer_head = self._rev_parse(buf_branch)
        ahead = self._run_git(["rev-list", "--count", f"{prev_head}..{buffer_head}"])
        if not int(ahead.stdout.strip()):
            raise GitWorktreeError(
                f"root/buffer ({buf_branch}) has no new commits ahead of {base_branch!r}"
            )

        diverged = self._run_git(
            ["merge-base", "--is-ancestor", prev_head, buffer_head], check=False
        ).returncode != 0
        commands = list(dict.fromkeys(cmd for cmd in verify_commands if cmd.strip()))
        if diverged and not commands:
            raise GitWorktreeError(
                "Base branch diverged. Supply finalize --verify-cmd to validate the combined commit."
            )

        candidate = buffer_head
        if commands:
            candidate = self._verified_candidate(
                run_id, prev_head, buffer_head, diverged, commands,
                verify_timeout_s or self.verify_timeout_s,
            )

        # Pin both heads. Do not re-merge a moving ref after verification.
        if (self._rev_parse("HEAD") != prev_head
                or self._rev_parse(buf_branch) != buffer_head
                or self._run_git(["rev-parse", "--abbrev-ref", "HEAD"]).stdout.strip() != base_branch
                or self._run_git(["status", "--porcelain"]).stdout.strip()
                or self._run_git(["status", "--porcelain"], cwd=buf_dir).stdout.strip()):
            raise GitWorktreeError("Base or root buffer changed during final verification. Retry finalize.")
        self._run_git(["merge", "--ff-only", candidate])
        strategy = "no-ff" if diverged else "ff-only"
        new_head = self._rev_parse("HEAD")
        if new_head != candidate:
            raise GitWorktreeError("Base moved after final verification. Check the merged commit.")
        return {
            "base_branch": base_branch,
            "buffer_branch": buf_branch,
            "previous_head": prev_head,
            "new_head": new_head,
            "strategy": strategy,
        }

    def remove_worktree(
        self,
        *,
        run_id: str,
        node_id: str,
        delete_branch: bool = False,
        include_buffer: bool = False,
        merged_into: str | None = None,
    ) -> None:
        targets: list[tuple[Path, str]] = [
            (self.work_dir(run_id, node_id), self.work_branch_name(run_id, node_id))
        ]
        if include_buffer:
            targets.append(
                (self.buffer_dir(run_id, node_id), self.buffer_branch_name(run_id, node_id))
            )

        for wt_dir, branch in targets:
            safe_dir = self._assert_contained_path(wt_dir)
            if merged_into is not None:
                # Automatic cleanup must never discard a cancelled node's work
                # or prune another run's worktrees. Explicit cleanup stays forceful.
                exists = self._branch_exists(branch)
                if exists and self._run_git(
                    ["merge-base", "--is-ancestor", f"refs/heads/{branch}", merged_into],
                    check=False,
                ).returncode:
                    raise GitWorktreeError(f"Kept {branch}: commits outside the finalized history")
                if safe_dir.exists():
                    self._assert_worktree_identity(safe_dir, branch)
                    if self._run_git(["status", "--porcelain"], cwd=safe_dir).stdout:
                        raise GitWorktreeError(f"Kept {branch}: uncommitted changes")
                    self._unlink_dependency_links(safe_dir)
                    self._run_git(["worktree", "remove", str(safe_dir)])
                if delete_branch and exists:
                    self._run_git(["branch", "-d", branch])
                continue
            if safe_dir.exists():
                self._unlink_dependency_links(safe_dir)
                proc = self._run_git(["worktree", "remove", "--force", str(safe_dir)], check=False)
                if proc.returncode != 0 and safe_dir.exists():
                    # Double-check containment before fallback rmtree
                    self._assert_contained_path(safe_dir)
                    self._unlink_dependency_links(safe_dir)
                    shutil.rmtree(safe_dir, ignore_errors=True)
            self._run_git(["worktree", "prune"], check=False)
            if delete_branch and self._branch_exists(branch):
                self._run_git(["branch", "-D", branch], check=False)

        # Git leaves the empty node and run directories behind.
        for directory in (self.worktrees_root / run_id / node_id, self.worktrees_root / run_id):
            if directory.resolve() == directory and directory.is_dir() and not any(directory.iterdir()):
                directory.rmdir()

    def get_worktree_stats(self, worktree_path: str | Path, base_ref: str) -> WorktreeStats:
        wt = self._assert_contained_path(Path(worktree_path))
        branch = self._run_git(["rev-parse", "--abbrev-ref", "HEAD"], cwd=wt).stdout.strip()
        head = self._rev_parse("HEAD", cwd=wt)
        is_dirty = bool(self._run_git(["status", "--porcelain"], cwd=wt).stdout.strip())

        numstat = self._run_git(["diff", "--numstat", base_ref, "HEAD"], cwd=wt).stdout.splitlines()
        files_changed = 0
        insertions = 0
        deletions = 0
        for line in numstat:
            parts = line.split("\t")
            if len(parts) >= 3:
                files_changed += 1
                if parts[0].isdigit():
                    insertions += int(parts[0])
                if parts[1].isdigit():
                    deletions += int(parts[1])

        return WorktreeStats(
            worktree_path=wt,
            branch_name=branch,
            head_commit=head,
            files_changed=files_changed,
            insertions=insertions,
            deletions=deletions,
            is_dirty=is_dirty,
        )
