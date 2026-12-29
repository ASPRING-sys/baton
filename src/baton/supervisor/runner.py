"""Core Baton Runtime orchestrating Store, Git Worktree/Merge Buffer, Job Objects, and Telemetry."""

from __future__ import annotations

import json
import logging
import os
import random
import sqlite3
import secrets
import subprocess
import threading
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from baton import __version__
from baton.handshake import clear_active_session, load_active_session, write_active_session
from baton.metrics import (
    NodeTelemetry,
    RunEfficiencyReport,
    aggregate_version_trend,
    agy_result_error,
    compute_run_efficiency,
    extract_provider_final_text,
    parse_worker_usage,
)
from baton.models import (
    AgentNode,
    ControlAction,
    EffortLevel,
    EscalationEvent,
    HandoffReason,
    HandoffRecord,
    ModelKind,
    NodeContract,
    NodeRole,
    NodeStatus,
    RunPolicy,
    SessionHandshake,
    WriteMode,
    validate_node_id_str,
    validate_run_id_str,
)
from baton.state_machine import (
    SPAWNABLE_STATUSES,
    TERMINAL_STATUSES,
    check_changed_files_in_scope,
    compute_prune_plan,
    get_ancestors,
)
from baton.store import InvariantViolationError, SQLiteTreeStore
from baton.registry import default_target
from baton.catalog import BUILTIN_PROFILES, validate_assignment
from baton.checkpoint import _Unsafe as _UnsafeCheckpoint, _snapshot as _checkpoint_snapshot
from baton.supervisor.adapters import PreparedInvocation, get_adapter
from baton.supervisor.job_windows import ManagedProcessTree
from baton.supervisor.dsh_guard import DshCommandGuard
from baton.supervisor.locks import FileMutex
from baton.worktree import GitWorktreeError, GitWorktreeManager, MergeResult
from baton.resilience import is_provider_quota_exhausted


@dataclass(frozen=True, slots=True)
class ExecutionResult:
    node_id: str
    exit_code: int
    stdout_tail: str
    stderr_tail: str
    timed_out: bool = False
    cancelled: bool = False


def generate_run_id() -> str:
    date_str = datetime.now(timezone.utc).strftime("%Y%m%d")
    suffix = secrets.token_hex(3)
    return f"run-{date_str}-{suffix}"


def _measure_repo_tracked_bytes(repo_root: Path) -> tuple[int, dict[str, int]]:
    """Measure tracked repo file sizes via `git ls-files -z` (zero model calls)."""
    proc = subprocess.run(
        ["git", "ls-files", "-z"],
        cwd=str(repo_root),
        capture_output=True,
        timeout=30,
        check=False,
    )
    if proc.returncode != 0 or not proc.stdout:
        return 0, {}
    total = 0
    per_file: dict[str, int] = {}
    for raw_rel in proc.stdout.split(b"\x00"):
        if not raw_rel:
            continue
        rel = raw_rel.decode("utf-8", errors="replace")
        full = repo_root / rel
        if full.is_file():
            size = full.stat().st_size
            per_file[rel] = size
            total += size
    return total, per_file


def _estimate_scope_context_bytes(
    per_file_sizes: dict[str, int],
    contract: NodeContract,
) -> int:
    """Sum tracked bytes whose repo-relative paths are allowed (not violating scope)."""
    if not per_file_sizes:
        return 0
    if not contract.allowed_paths:
        return sum(per_file_sizes.values())
    total = 0
    for rel, size in per_file_sizes.items():
        # check_changed_files_in_scope returns [] when `rel` IS within scope
        if not check_changed_files_in_scope([rel], contract.allowed_paths, contract.forbidden_paths):
            total += size
    return total


def _compose_effective_prompt(
    node: AgentNode,
    raw_prompt: str,
    *,
    repo_root: Path | None = None,
) -> str:
    """Inject concise deterministic role & contract constraints for real model adapters.

    MockAdapter receives raw JSON payloads unchanged so tests and zero-token simulations work cleanly.
    """
    if node.model == ModelKind.MOCK:
        return raw_prompt
    if raw_prompt.lstrip().startswith("[BATON NODE CONTRACT]"):
        return raw_prompt

    allow_str = ", ".join(node.contract.allowed_paths) if node.contract.allowed_paths else "(unrestricted)"
    forbid_str = ", ".join(node.contract.forbidden_paths) if node.contract.forbidden_paths else "none"
    verify_str = node.contract.verify_cmd or "none"
    repo_hint = repo_root or "."
    if node.role == NodeRole.LEAF:
        delegation_rule = (
            "You are a LEAF worker: handle the task directly and do NOT delegate or spawn subagents."
        )
    elif node.role == NodeRole.MANAGER:
        delegation_rule = (
            f"You are a MANAGER node with autonomous delegation authority and your own Merge Buffer. "
            f"Decide whether to split or implement directly: DO NOT split trivially (if <= 2 tightly coupled files or small work, edit directly). "
            f"Delegate into non-overlapping `leaf` children ONLY when you have >= 2 substantial modules with disjoint file boundaries and independent verify_cmd, "
            f"via `baton spawn --repo {repo_hint} --run-id {node.run_id} --parent {node.node_id} --role leaf ...` "
            f"and merge each completed child via `baton merge --repo {repo_hint} --run-id {node.run_id} --child <child_id>`. "
            "Never spawn untracked shadow subagents."
        )
    else:
        delegation_rule = (
            "You are a MANAGER node: only delegate via `baton spawn`, never spawn untracked shadow subagents."
        )
    write_rule = (
        "Edit/create files directly in your current working directory (isolated Git Worktree). "
        "Do NOT touch `.git` or run git commands. Baton Runtime auto-commits clean work on exit 0 "
        "and runs verify_cmd in Merge Buffer Gate 4. Leave builds, tests and verification to the parent "
        "unless the task explicitly assigns you a test run. Do not run the gate yourself."
        if node.contract.write_mode == WriteMode.WORKTREE_WRITE
        else "This is a READ-ONLY task: do NOT modify any files."
    )
    budget = node.contract.context_budget
    context_hint = (
        f"- DSH tool-step input limit (including cache): {budget} tokens.\n"
        if budget and node.model.harness == "dsh" else ""
    )
    header = (
        "[BATON NODE CONTRACT]\n"
        f"- run_id: {node.run_id} | node_id: {node.node_id} | role: {node.role.value} | write_mode: {node.contract.write_mode.value}\n"
        f"- title: {node.contract.title}\n"
        f"- allowed_paths: {allow_str}\n"
        f"- forbidden_paths: {forbid_str}\n"
        f"- verify_cmd: {verify_str}\n"
        f"- rule_delegation: {delegation_rule}\n"
        f"- rule_workspace: {write_rule}\n"
        f"{context_hint}"
        "- Search symbols first, read only relevant ranges and keep results short. "
        "Avoid whole-file dumps and repeated reads. Narrow searches to the target symbols and tests. "
        "If an environment failure repeats, stop and report the blocker to the parent. "
        "Never change permissions or settings to work around it.\n"
        "[TASK]\n"
    )
    return header + raw_prompt


class TreeRuntime:
    """Deterministic local Control Plane tying Store + Worktrees + Process Trees + Telemetry."""

    def __init__(
        self,
        repo_root: str | Path,
        *,
        db_path: str | Path | None = None,
        verify_timeout_s: int = 600,
    ) -> None:
        self.repo_root = Path(repo_root).resolve()
        self.db_path = (
            Path(db_path).resolve()
            if db_path is not None
            else (self.repo_root / ".baton" / "state.db").resolve()
        )
        self.store = SQLiteTreeStore(self.db_path)
        self.worktrees = GitWorktreeManager(self.repo_root, verify_timeout_s=verify_timeout_s)

        self._lock = threading.Lock()
        self._live_trees: dict[tuple[str, str], ManagedProcessTree] = {}
        self._prompt_bytes: dict[tuple[str, str], int] = {}
        self._telemetry_recorded: set[tuple[str, str, int]] = set()
        self._locks: dict[Path, FileMutex] = {}
        self._bg_threads: dict[tuple[str, str], threading.Thread] = {}

    def get_cooled_down_models(self, run_id: str) -> set[ModelKind]:
        with self.store._read_conn() as conn:
            rows = conn.execute(
                "SELECT model FROM model_cooldowns WHERE run_id=? AND expires_at>?",
                (run_id, time.time()),
            )
            return {ModelKind(row[0]) for row in rows}

    def mark_model_cooled_down(
        self,
        run_id: str,
        model: ModelKind,
        *,
        error_kind: str = "QUOTA_COOLDOWN",
        stdout: str = "",
        stderr: str = "",
    ) -> float:
        expires_at = time.time() + 5 * 3600
        try:
            from baton.pool import GlobalComputePool

            pool = GlobalComputePool()
            entry = pool.record_failure(
                model,
                error_kind,
                stdout=stdout,
                stderr=stderr,
            )
            pool_expiry = getattr(entry, "cooldown_until", None)
            if pool_expiry is None:
                pool_expiry = getattr(entry, "cooled_until", None)
            if pool_expiry:
                expires_at = float(pool_expiry)
            else:
                expires_at = time.time() + 900.0
        except Exception:
            expires_at = time.time() + 5 * 3600
        with self.store._write_tx() as conn:
            conn.execute(
                "INSERT OR REPLACE INTO model_cooldowns VALUES (?, ?, ?)",
                (run_id, model.value, expires_at),
            )
        return expires_at

    def _mutex(self, run_id: str, name: str) -> FileMutex:
        path = self.db_path.parent / "locks" / validate_run_id_str(run_id) / name
        with self._lock:
            if path not in self._locks:
                self._locks[path] = FileMutex(path)
            return self._locks[path]

    def _commander_lease(self, run_id: str) -> FileMutex:
        return self._mutex(run_id, "commander.lease")

    def _check_commander_lease(self, run_id: str) -> None:
        # The detached relay holds this across the gap between swap and worker start.
        # Reentrant for its own runtime. Never wait while holding run/buffer locks.
        lease = self._commander_lease(run_id)
        if not lease.acquire(blocking=False):
            raise InvariantViolationError("Root takeover in progress. Check baton daemon status.")
        lease.release()

    def _get_run_lock(self, run_id: str) -> FileMutex:
        return self._mutex(run_id, "run.lock")

    def _get_buffer_lock(self, run_id: str, parent_node_id: str) -> FileMutex:
        return self._mutex(run_id, f"{validate_node_id_str(parent_node_id)}.buffer")

    def _worker_lock(self, run_id: str, node_id: str) -> FileMutex:
        return self._mutex(run_id, f"{validate_node_id_str(node_id)}.worker")

    def has_worker(self, run_id: str, node_id: str) -> bool:
        with self._lock:
            if (run_id, node_id) in self._live_trees:
                return True
        return self._worker_lock(run_id, node_id).locked()

    def _forget_worker(self, run_id: str, node_id: str, tree: ManagedProcessTree) -> None:
        with self._lock:
            if self._live_trees.get((run_id, node_id)) is not tree:
                return
            del self._live_trees[(run_id, node_id)]
        self._worker_lock(run_id, node_id).release()

    def _track_worker(self, run_id: str, node_id: str, tree: ManagedProcessTree, prompt: str) -> None:
        """Only the owner signals its Job Object/process group. Other CLIs publish cancellation in SQLite."""
        lease = self._worker_lock(run_id, node_id)
        if lease.locked() or not lease.acquire(False):
            tree.terminate_tree()
            tree.close()
            raise InvariantViolationError(f"Worker already active for {node_id}")
        key = (run_id, node_id)
        with self._lock:
            self._live_trees[key] = tree
            self._prompt_bytes[key] = len(prompt.encode("utf-8"))

        def monitor() -> None:
            while True:
                time.sleep(0.15)
                with self._lock:
                    if self._live_trees.get(key) is not tree:
                        return
                try:
                    node = self.store.get_node(run_id, node_id)
                except sqlite3.OperationalError:
                    continue
                if node is None or node.status == NodeStatus.CANCELLED:
                    tree.terminate_tree(close_pipes=False)
                    tree.close()
                    self._forget_worker(run_id, node_id, tree)
                    return

        threading.Thread(target=monitor, name=f"baton-control-{node_id}", daemon=True).start()

    def _record_telemetry_once(self, telemetry: NodeTelemetry) -> None:
        dedup_key = (telemetry.run_id, telemetry.node_id, telemetry.attempt)
        with self._lock:
            if dedup_key in self._telemetry_recorded:
                return
            self._telemetry_recorded.add(dedup_key)
        self.store.record_telemetry(telemetry)

    def _current_branch_and_head(self) -> tuple[str, str]:
        b_proc = subprocess.run(
            ["git", "rev-parse", "--abbrev-ref", "HEAD"],
            cwd=str(self.repo_root),
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=15,
            check=True,
        )
        h_proc = subprocess.run(
            ["git", "rev-parse", "HEAD"],
            cwd=str(self.repo_root),
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=15,
            check=True,
        )
        return b_proc.stdout.strip(), h_proc.stdout.strip()

    def init_run(
        self,
        *,
        goal: str,
        root_agent: ModelKind = ModelKind.ANTIGRAVITY,
        run_id: str | None = None,
        policy: RunPolicy | None = None,
        workflow_version: str = f"v{__version__}",
        write_handshake: bool = True,
    ) -> SessionHandshake:
        validate_assignment(root_agent, root=True)
        rid = run_id or generate_run_id()
        pol = policy or RunPolicy()
        base_branch, base_commit = self._current_branch_and_head()
        repo_code_bytes, _ = _measure_repo_tracked_bytes(self.repo_root)

        root_node = AgentNode(
            node_id="root",
            run_id=rid,
            parent_id=None,
            depth=0,
            role=NodeRole.ROOT,
            model=root_agent,
            status=NodeStatus.RUNNING,
            base_commit=base_commit,
            contract=NodeContract(title="Root Session", goal=goal),
        )
        self.store.create_run(
            run_id=rid,
            repo_root=str(self.repo_root),
            base_branch=base_branch,
            base_commit=base_commit,
            policy=pol,
            root_node=root_node,
            workflow_version=workflow_version,
            repo_code_bytes=repo_code_bytes,
        )

        buf_info = self.worktrees.ensure_merge_buffer(
            run_id=rid,
            parent_node_id="root",
            base_ref=base_commit,
        )
        self.store.update_node_worktree(
            rid,
            "root",
            worktree_path=str(buf_info.worktree_path),
            buffer_branch=buf_info.branch_name,
            base_commit=base_commit,
        )

        handshake = SessionHandshake(
            run_id=rid,
            repo_root=str(self.repo_root),
            base_branch=base_branch,
            base_commit=base_commit,
            root_agent=root_agent,
            db_path=str(self.db_path),
            policy=pol,
        )
        if write_handshake:
            write_active_session(self.repo_root, handshake)
        return handshake

    def _resolve_parent_base_ref(self, run_id: str, parent_id: str) -> str:
        run_meta = self.store.get_run_meta(run_id)
        if run_meta is None:
            raise RuntimeError(f"Run {run_id!r} not found")
        parent = self.store.get_node(run_id, parent_id)
        if parent is None:
            raise RuntimeError(f"Parent {parent_id!r} not found")
        if parent.buffer_branch:
            return parent.buffer_branch
        if parent.work_branch:
            return parent.work_branch
        return str(run_meta["base_commit"])

    def _enforce_parallel_quota(self, run_id: str, model: ModelKind) -> None:
        meta = self.store.get_run_meta(run_id)
        if meta is None:
            raise RuntimeError(f"Run {run_id!r} not found")
        policy: RunPolicy = meta["policy"]
        nodes = self.store.list_nodes(run_id)

        limits = {p.provider.value: p for p in BUILTIN_PROFILES if p.limit}

        def quota(target: ModelKind):
            return limits.get(target.value) or limits.get(target.harness)

        profile = quota(model)
        if profile and profile.limit:
            limit = getattr(policy, profile.limit)
            active = sum(
                1 for n in nodes.values() if quota(n.model) == profile
                and n.status in (NodeStatus.RUNNING, NodeStatus.MERGING)
            )
            if active >= limit:
                raise InvariantViolationError(f"{profile.limit_label} parallel quota exceeded ({active}/{limit})")

    def _auto_commit_worktree_if_dirty(self, node: AgentNode) -> str | None:
        """Auto-commit uncommitted changes inside a writable child Worktree on clean exit 0."""
        if not node.worktree_path or not Path(node.worktree_path).is_dir():
            raise InvariantViolationError("Missing worker checkout")
        self.worktrees._assert_worktree_identity(Path(node.worktree_path), node.work_branch or node.buffer_branch)
        wt_path = self.worktrees._assert_contained_path(Path(node.worktree_path))
        status_proc = subprocess.run(
            ["git", "status", "--porcelain"],
            cwd=str(wt_path),
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=15,
            check=False,
        )
        status_proc.check_returncode()
        dirty_lines = [line for line in status_proc.stdout.splitlines() if line.strip()]
        if not dirty_lines:
            return None

        subprocess.run(
            ["git", "add", "-A"],
            cwd=str(wt_path),
            capture_output=True,
            timeout=15,
            check=False,
        ).check_returncode()
        if node.role == NodeRole.ROOT:
            # Leave failed checks staged for human review. Never publish or reset them.
            self.worktrees._run_git(["diff", "--cached", "--check"], cwd=wt_path)
        msg = f"baton(auto-commit): {node.node_id} {node.contract.title}"
        commit_proc = subprocess.run(
            ["git", "commit", "-m", msg],
            cwd=str(wt_path),
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=20,
            check=False,
        )
        if commit_proc.returncode != 0:
            # Fallback if repo/global git user identity is unset
            commit_proc = subprocess.run(
                [
                    "git",
                    "-c",
                    "user.name=Baton Runtime",
                    "-c",
                    "user.email=baton@local",
                    "commit",
                    "-m",
                    msg,
                ],
                cwd=str(wt_path),
                capture_output=True,
                text=True,
                encoding="utf-8",
                timeout=20,
                check=False,
            )
        commit_proc.check_returncode()

        head_proc = subprocess.run(
            ["git", "rev-parse", "HEAD"],
            cwd=str(wt_path),
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=15,
            check=False,
        )
        head_proc.check_returncode()
        commit_sha = head_proc.stdout.strip()
        if commit_sha:
            with self.store._write_tx() as conn:
                self.store._append_event(
                    conn,
                    run_id=node.run_id,
                    node_id=node.node_id,
                    event_type="WORKTREE_AUTO_COMMITTED",
                    payload={"commit": commit_sha, "files_touched": len(dirty_lines)},
                )
        return commit_sha

    @staticmethod
    def _ensure_process_tree_exited(
        tree: ManagedProcessTree,
        *,
        exit_code: int = 130,
        wait_s: float = 5.0,
    ) -> bool:
        """Terminate if still alive and wait until the local process exits before releasing locks."""
        if tree.is_running():
            tree.terminate_tree(exit_code=exit_code, close_pipes=True)
        deadline = time.monotonic() + wait_s
        while tree.is_running() and time.monotonic() < deadline:
            remaining = max(0.01, deadline - time.monotonic())
            try:
                tree.proc.wait(timeout=min(0.2, remaining))
            except subprocess.TimeoutExpired:
                tree.terminate_tree(exit_code=exit_code, close_pipes=True)
        exited = not tree.is_running()
        tree.close()
        return exited

    def _checkpoint_cancelled_root_wip(
        self,
        *,
        rid: str,
        tree: ManagedProcessTree,
        current: AgentNode | None,
        expected_model: ModelKind,
        expected_generation: int,
        expected_branch: str | None,
        checkout: Path,
    ) -> tuple[str | None, str | None]:
        """Save uncommitted root buffer WIP using the runtime checkpoint flow when safe."""
        try:
            dirty_proc = self.worktrees._run_git(
                ["--no-optional-locks", "status", "--porcelain", "--untracked-files=all"],
                cwd=checkout,
            )
        except (GitWorktreeError, subprocess.SubprocessError, OSError) as exc:
            return None, f"unable to inspect root buffer: {exc}"
        if not dirty_proc.stdout.strip():
            return None, None

        with self._lock:
            owned = self._live_trees.get((rid, "root")) is tree
        if not owned:
            return None, "root worker ownership changed"
        try:
            self._check_commander_lease(rid)
        except InvariantViolationError as exc:
            return None, str(exc)
        if current is None or current.status != NodeStatus.RUNNING or current.terminating:
            return None, "root is no longer running"
        if (
            current.model != expected_model
            or current.retry_count != expected_generation
            or current.buffer_branch != expected_branch
        ):
            return None, "root identity or generation changed"
        if not current.worktree_path or Path(current.worktree_path).resolve() != checkout.resolve():
            return None, "unexpected root checkout"
        if current.contract.write_mode != WriteMode.WORKTREE_WRITE:
            return None, "root is not writable"
        if "root" in self.store.pending_merges(rid):
            return None, "root has a pending merge"

        try:
            before = _checkpoint_snapshot(self, rid, current)
        except (_UnsafeCheckpoint, GitWorktreeError, OSError):
            return None, "root buffer is in an unsafe git state"
        if not before[1]:
            return None, None

        time.sleep(0.15)
        try:
            after = _checkpoint_snapshot(self, rid, current)
        except (_UnsafeCheckpoint, GitWorktreeError, OSError):
            return None, "root buffer entered an unsafe git state"
        if before != after:
            return None, "active writer detected in root buffer"

        try:
            commit_sha = self._auto_commit_worktree_if_dirty(current)
        except (GitWorktreeError, InvariantViolationError, subprocess.SubprocessError, OSError) as exc:
            return None, f"checkpoint commit failed: {exc}"
        return commit_sha, None

    def execute_commander(
        self,
        root: AgentNode,
        prepared: PreparedInvocation,
        timeout_s: float,
        *,
        cancel_event: threading.Event | None = None,
    ) -> ExecutionResult:
        """Own the Root worker through collection and checkpoint direct edits on success."""
        if cancel_event is not None and cancel_event.is_set():
            return ExecutionResult(
                "root", 130, "", "Root command cancelled before start.", cancelled=True
            )
        rid = root.run_id
        checkout = self.worktrees.buffer_dir(rid, "root")
        buf_lock = self._get_buffer_lock(rid, "root")
        run_lock = self._get_run_lock(rid)
        with buf_lock, run_lock:
            self._check_commander_lease(rid)
            current = self.store.get_node(rid, "root")
            if (not current or current.status != NodeStatus.RUNNING or current.terminating
                    or current.model != root.model or current.retry_count != root.retry_count
                    or self.has_worker(rid, "root")
                    or "root" in self.store.pending_merges(rid)):
                raise InvariantViolationError("Root is busy, inactive or has changed. Reload the session.")
            if Path(current.worktree_path or "").resolve() != checkout.resolve():
                raise InvariantViolationError("Unexpected root checkout")
            self.worktrees._assert_worktree_identity(checkout, current.buffer_branch)
            if self.worktrees._run_git(["status", "--porcelain"], cwd=checkout).stdout:
                raise InvariantViolationError("Root buffer contains uncommitted changes. Review them before continuing.")
            if cancel_event is not None and cancel_event.is_set():
                return ExecutionResult(
                    "root", 130, "", "Root command cancelled before start.", cancelled=True
                )
            expected_model = current.model
            expected_generation = current.retry_count
            expected_branch = current.buffer_branch
            tree = ManagedProcessTree(
                prepared.cmd, cwd=checkout, env=prepared.env, stdin_text=prepared.stdin_text,
                suppress_stderr=prepared.suppress_stderr,
            )
            self._track_worker(rid, "root", tree, prepared.stdin_text or "")

        # No run or buffer lock during the subprocess: it may itself run baton spawn/merge.
        done_event = threading.Event()
        cancel_triggered = threading.Event()
        watcher: threading.Thread | None = None
        exited = False
        try:
            if cancel_event is not None:
                def _watch_cancel() -> None:
                    while not done_event.is_set():
                        if cancel_event.wait(0.05):
                            if done_event.is_set():
                                return
                            cancel_triggered.set()
                            tree.terminate_tree(exit_code=130, close_pipes=False)
                            if not done_event.wait(2.0):
                                tree.terminate_tree(exit_code=130, close_pipes=True)
                            return

                watcher = threading.Thread(
                    target=_watch_cancel,
                    name=f"baton-cancel-{rid}-root",
                    daemon=True,
                )
                watcher.start()

            try:
                code, stdout, stderr, timed_out = tree.wait_and_collect(timeout_s=timeout_s)
            except (OSError, ValueError):
                if not (
                    cancel_triggered.is_set()
                    or (cancel_event is not None and cancel_event.is_set())
                ):
                    raise
                code, stdout, stderr, timed_out = 130, "", "", False
            finally:
                done_event.set()
                if watcher is not None:
                    watcher.join(timeout=3.0)

            was_cancelled = cancel_triggered.is_set() or (
                cancel_event is not None and cancel_event.is_set()
            )
            exited = self._ensure_process_tree_exited(
                tree, exit_code=130 if was_cancelled else 137
            )
            if was_cancelled:
                exit_code = code if code != 0 else 130
                stdout_tail = extract_provider_final_text(stdout)
                if not exited:
                    return ExecutionResult(
                        "root",
                        exit_code,
                        stdout_tail,
                        "Root command cancelled; original process tree did not exit in time. "
                        "Next turn blocked and root buffer left untouched.",
                        timed_out=False,
                        cancelled=True,
                    )
                with buf_lock, run_lock:
                    current = self.store.get_node(rid, "root")
                    checkpoint_sha, checkpoint_err = self._checkpoint_cancelled_root_wip(
                        rid=rid,
                        tree=tree,
                        current=current,
                        expected_model=expected_model,
                        expected_generation=expected_generation,
                        expected_branch=expected_branch,
                        checkout=checkout,
                    )
                if checkpoint_err is not None:
                    message = (
                        f"Root command cancelled; failed to save WIP checkpoint ({checkpoint_err}). "
                        "Uncommitted changes preserved in root buffer."
                    )
                elif checkpoint_sha is not None:
                    message = (
                        f"Root command cancelled; saved WIP checkpoint {checkpoint_sha[:10]} in root buffer."
                    )
                else:
                    message = "Root command cancelled."
                return ExecutionResult(
                    "root",
                    exit_code,
                    stdout_tail,
                    message,
                    timed_out=False,
                    cancelled=True,
                )

            with buf_lock, run_lock:
                current = self.store.get_node(rid, "root")
                if not current or current.status != NodeStatus.RUNNING or current.terminating:
                    return ExecutionResult("root", 1, "", "Root stopped during execution", cancelled=True)
                if code == 0 and current.model == ModelKind.ANTIGRAVITY:
                    error = agy_result_error(stdout)
                    if error:
                        code, stdout = 1, error
                if code == 0 and not timed_out:
                    if "root" in self.store.pending_merges(rid):
                        raise InvariantViolationError("Recover the pending trial before continuing")
                    self._auto_commit_worktree_if_dirty(current)
                return ExecutionResult("root", code, extract_provider_final_text(stdout), stderr, timed_out)
        except BaseException:
            done_event.set()
            if watcher is not None:
                watcher.join(timeout=3.0)
            exited = self._ensure_process_tree_exited(tree, exit_code=137)
            raise
        finally:
            if exited or not tree.is_running():
                tree.close()
                self._forget_worker(rid, "root", tree)

    def _start_background_collector(
        self,
        *,
        run_id: str,
        node_id: str,
        prompt: str,
        timeout_s: float = 300.0,
    ) -> threading.Thread:
        def _worker() -> None:
            try:
                exec_res = self.wait_child(
                    run_id=run_id,
                    node_id=node_id,
                    prompt=prompt,
                    timeout_s=timeout_s,
                )
                # Auto-handoff on provider quota exhaustion and resume in background
                if exec_res.exit_code != 0 and not exec_res.cancelled:
                    self.handle_provider_quota_fallback(
                        run_id=run_id,
                        node_id=node_id,
                        exec_res=exec_res,
                        resume_with_adapter=True,
                        background_resume=True,
                        retry_prompt=prompt,
                        timeout_s=timeout_s,
                    )
            except Exception:
                logging.exception("Baton background collector failed for %s", node_id)
            finally:
                with self._lock:
                    if self._bg_threads.get((run_id, node_id)) is threading.current_thread():
                        self._bg_threads.pop((run_id, node_id), None)

        t = threading.Thread(
            target=_worker,
            name=f"baton-collect-{run_id}-{node_id}",
            daemon=True,
        )
        with self._lock:
            self._bg_threads[(run_id, node_id)] = t
        t.start()
        return t

    def spawn_child_async(
        self,
        *,
        run_id: str,
        parent_id: str,
        node_id: str,
        role: NodeRole,
        model: ModelKind,
        contract: NodeContract,
        prompt: str,
        effort: EffortLevel | None = None,
        can_escalate_root: bool = False,
        background_collect: bool = False,
        timeout_s: float = 300.0,
    ) -> tuple[AgentNode, ManagedProcessTree]:
        """Atomically enforce quota/invariants, allocate Worktree, prepare adapter, and start process tree."""
        run_lock = self._get_run_lock(run_id)
        buf_lock = self._get_buffer_lock(run_id, parent_id)

        # Buffer before run everywhere. Never hold the run lock while waiting on verification.
        with buf_lock, run_lock:
            if parent_id in self.store.pending_merges(run_id):
                raise InvariantViolationError("Unfinished merge trial. Run resume first.")
            parent = self.store.get_node(run_id, parent_id)
            if parent is None:
                raise RuntimeError(f"Parent node {parent_id!r} not found in run {run_id!r}")

            # Enforce model concurrency quotas BEFORE inserting node or creating worktree
            self._enforce_parallel_quota(run_id, model)

            child = AgentNode(
                node_id=node_id,
                run_id=run_id,
                parent_id=parent_id,
                depth=parent.depth + 1,
                role=role,
                model=model,
                effort=effort,
                status=NodeStatus.PENDING,
                can_escalate_root=can_escalate_root,
                contract=contract,
            )

            # Validate adapter config BEFORE persisting/mutating tree state
            adapter = get_adapter(model)
            # Register node in SQLite (validates spawn invariants atomically)
            self.store.add_child_node(child)

            effective_prompt = _compose_effective_prompt(child, prompt, repo_root=self.repo_root)

            try:
                parent = self.store.get_node(run_id, parent_id)
                assert parent is not None
                base_ref = self._resolve_parent_base_ref(run_id, parent_id)
                if not parent.buffer_branch:
                    p_buf = self.worktrees.ensure_merge_buffer(
                        run_id=run_id,
                        parent_node_id=parent_id,
                        base_ref=base_ref,
                    )
                    self.store.update_node_worktree(
                        run_id,
                        parent_id,
                        buffer_branch=p_buf.branch_name,
                    )
                    base_ref = p_buf.branch_name

                wt_info = self.worktrees.create_node_worktree(
                    run_id=run_id,
                    node_id=node_id,
                    base_ref=base_ref,
                )

                self.store.update_node_worktree(
                    run_id,
                    node_id,
                    worktree_path=str(wt_info.worktree_path),
                    work_branch=wt_info.branch_name,
                    base_commit=wt_info.base_commit,
                )

                # Prepare adapter invocation BEFORE transitioning to RUNNING
                prepared = adapter.prepare(child, wt_info.worktree_path, effective_prompt)

                # Re-verify parent & child were not terminated before launching OS process
                fresh_parent = self.store.get_node(run_id, parent_id)
                if fresh_parent is None or fresh_parent.terminating:
                    raise InvariantViolationError(
                        f"Parent {parent_id!r} became terminating before process start"
                    )

                tree = ManagedProcessTree(
                    prepared.cmd,
                    cwd=wt_info.worktree_path,
                    env=prepared.env,
                    stdin_text=prepared.stdin_text,
                    suppress_stderr=prepared.suppress_stderr,
                    shell=False,
                )
            except Exception as exc:
                # Never leave node stuck in RUNNING on setup/prepare/Popen failure
                current = self.store.get_node(run_id, node_id)
                if current is not None and current.status == NodeStatus.PENDING:
                    self.store.transition_node(
                        run_id, node_id, NodeStatus.CANCELLED, reason=f"spawn_failed: {exc}"
                    )
                raise

            try:
                running_child = self.store.transition_node(
                    run_id, node_id, NodeStatus.RUNNING, reason="spawned"
                )
                self._track_worker(run_id, node_id, tree, effective_prompt)
            except Exception:
                tree.terminate_tree()
                tree.close()
                raise

        if background_collect:
            self._start_background_collector(
                run_id=run_id,
                node_id=node_id,
                prompt=effective_prompt,
                timeout_s=timeout_s,
            )

        return running_child, tree

    def wait_child(
        self,
        *,
        run_id: str,
        node_id: str,
        prompt: str | None = None,
        timeout_s: float = 180.0,
    ) -> ExecutionResult:
        """Wait for an async child process tree to finish and record passive telemetry."""
        with self._lock:
            tree = self._live_trees.get((run_id, node_id))
            recorded_prompt_bytes = self._prompt_bytes.get((run_id, node_id), 0)
        if tree is None:
            cancelled_node = self.store.get_node(run_id, node_id)
            if cancelled_node and cancelled_node.status == NodeStatus.CANCELLED:
                return ExecutionResult(node_id, 137, "", "", cancelled=True)
            raise RuntimeError(f"No live process tracked for ({run_id!r}, {node_id!r})")

        p_bytes = len(prompt.encode("utf-8")) if prompt is not None else recorded_prompt_bytes
        start = time.monotonic()
        try:
            node = self.store.get_node(run_id, node_id)
            if (node and node.model.harness == "dsh"
                    and tree.suppress_stderr is True):
                tree.stdout_guard = DshCommandGuard(context_budget=node.contract.context_budget)
            exit_code, stdout, stderr, timed_out = tree.wait_and_collect(timeout_s=timeout_s)
        except BaseException:
            if tree.is_running():
                tree.terminate_tree()
            self._forget_worker(run_id, node_id, tree)
            raise

        duration_ms = int((time.monotonic() - start) * 1000)
        with self._get_run_lock(run_id):
            try:
                return self._finish_execution(
                    run_id, node_id, tree, p_bytes, duration_ms, exit_code, stdout, stderr, timed_out
                )
            finally:
                self._forget_worker(run_id, node_id, tree)

    def _finish_execution(
        self, run_id: str, node_id: str, tree: ManagedProcessTree, p_bytes: int,
        duration_ms: int, exit_code: int, stdout: str, stderr: str, timed_out: bool,
    ) -> ExecutionResult:
        node = self.store.get_node(run_id, node_id)
        measured_in, measured_out, measured_cache_read, issue = parse_worker_usage(
            node.model if node else None, stdout
        )
        stopped = getattr(tree, "guard_reason", None)
        if isinstance(stopped, str) and not timed_out:
            exit_code = 125
            clean_stdout = f"{stopped}; worker stopped. Inspect preserved worktree before retrying."
        else:
            stopped = None
            clean_stdout = extract_provider_final_text(stdout)
        out_bytes = len(clean_stdout.encode("utf-8"))
        cancelled = node is not None and node.status == NodeStatus.CANCELLED

        if node is not None:
            if issue or (stopped and stopped.startswith("context_budget_exceeded:")):
                with self.store._write_tx() as conn:
                    self.store._append_event(
                        conn, run_id=run_id, node_id=node_id, event_type="WORKER_USAGE_WARNING",
                        payload={"attempt": node.retry_count + 1, "usage": issue, "guard": stopped},
                    )
            if node.model.harness == "agy" and exit_code == 0:
                error = agy_result_error(stdout)
                if error:
                    exit_code, clean_stdout = 1, error
                    out_bytes = len(error.encode("utf-8"))
            if not (cancelled or timed_out or exit_code) and node.model != ModelKind.MOCK:
                from baton.pool import GlobalComputePool

                try:
                    GlobalComputePool().record_success(node.model, only_half_open=True)
                except OSError:
                    logging.warning("Cannot persist worker health for %s", node.model.value)
            _, per_file = _measure_repo_tracked_bytes(self.repo_root)
            ctx_bytes = _estimate_scope_context_bytes(per_file, node.contract)

            if node.status == NodeStatus.RUNNING and (exit_code != 0 or timed_out):
                self.store.transition_node(
                    run_id,
                    node_id,
                    NodeStatus.FAILED,
                    reason=stopped or f"exit={exit_code}, timed_out={timed_out}",
                )

            if cancelled or exit_code != 0 or timed_out:
                outcome = "CANCELLED" if cancelled else "FAILED"
                self._record_telemetry_once(
                    NodeTelemetry(
                        run_id=run_id,
                        node_id=node_id,
                        attempt=node.retry_count + 1,
                        model=node.model,
                        effort=node.effort,
                        is_root=False,
                        outcome=outcome,
                        prompt_bytes=p_bytes,
                        context_bytes=ctx_bytes,
                        output_bytes=out_bytes,
                        duration_ms=duration_ms,
                        measured_input_tokens=measured_in,
                        measured_output_tokens=measured_out,
                        measured_cache_read_tokens=measured_cache_read,
                    )
                )
            elif node.contract.write_mode == WriteMode.READ_ONLY and node.status == NodeStatus.RUNNING:
                # Successful read-only task completes immediately without Merge Buffer
                self.store.transition_node(
                    run_id, node_id, NodeStatus.COMPLETED, reason="read_only_completed"
                )
                self._record_telemetry_once(
                    NodeTelemetry(
                        run_id=run_id,
                        node_id=node_id,
                        attempt=node.retry_count + 1,
                        model=node.model,
                        effort=node.effort,
                        is_root=False,
                        outcome="ACCEPTED",
                        prompt_bytes=p_bytes,
                        context_bytes=ctx_bytes,
                        output_bytes=out_bytes,
                        duration_ms=duration_ms,
                        measured_input_tokens=measured_in,
                        measured_output_tokens=measured_out,
                        measured_cache_read_tokens=measured_cache_read,
                        first_pass_auto_merged=(node.retry_count == 0),
                    )
                )
            elif node.contract.write_mode == WriteMode.WORKTREE_WRITE and node.status == NodeStatus.RUNNING:
                # Auto-commit any clean uncommitted edits inside the child's isolated Worktree
                try:
                    self._auto_commit_worktree_if_dirty(node)
                except Exception:
                    self.store.transition_node(run_id, node_id, NodeStatus.FAILED, reason="commit_failed")
                    raise
                with self.store._write_tx() as conn:
                    self.store._append_event(
                        conn,
                        run_id=run_id,
                        node_id=node_id,
                        event_type="NODE_EXEC_COMPLETED",
                        payload={
                            "attempt": node.retry_count + 1,
                            "model": node.model.value,
                            "effort": node.effort.value if node.effort else None,
                            "context_bytes": ctx_bytes,
                            "prompt_bytes": p_bytes,
                            "output_bytes": out_bytes,
                            "duration_ms": duration_ms,
                            "measured_input_tokens": measured_in,
                            "measured_output_tokens": measured_out,
                            "measured_cache_read_tokens": measured_cache_read,
                        },
                    )

                self.store.transition_node(
                    run_id, node_id, NodeStatus.READY_TO_MERGE, reason="execution_finished"
                )

        return ExecutionResult(
            node_id=node_id,
            exit_code=exit_code,
            stdout_tail=clean_stdout[-4000:],
            stderr_tail="" if tree.suppress_stderr else stderr[-2000:],
            timed_out=timed_out,
            cancelled=cancelled,
        )

    def spawn_and_run(
        self,
        *,
        run_id: str,
        parent_id: str,
        node_id: str,
        role: NodeRole,
        model: ModelKind,
        contract: NodeContract,
        prompt: str,
        effort: EffortLevel | None = None,
        can_escalate_root: bool = False,
        timeout_s: float = 180.0,
    ) -> tuple[AgentNode, ExecutionResult]:
        child, _ = self.spawn_child_async(
            run_id=run_id,
            parent_id=parent_id,
            node_id=node_id,
            role=role,
            model=model,
            contract=contract,
            prompt=prompt,
            effort=effort,
            can_escalate_root=can_escalate_root,
        )
        exec_res = self.wait_child(
            run_id=run_id,
            node_id=node_id,
            prompt=None,
            timeout_s=timeout_s,
        )
        # If a real provider hit quota/rate-limit, hand off via resilience engine when possible
        if model != ModelKind.MOCK and exec_res.exit_code != 0 and not exec_res.cancelled:
            fb = self.handle_provider_quota_fallback(
                run_id=run_id,
                node_id=node_id,
                exec_res=exec_res,
                retry_prompt=prompt,
                resume_with_adapter=True,
                timeout_s=timeout_s,
            )
            if fb is not None:
                fb_node, _ho, fb_exec = fb
                return fb_node, (fb_exec or exec_res)
        updated = self.store.get_node(run_id, node_id) or child
        return updated, exec_res

    def _load_persisted_exec_stats(
        self, run_id: str, node_id: str
    ) -> tuple[int, int, int, int | None, int | None, int | None]:
        with self.store._read_conn() as conn:
            row = conn.execute(
                """
                SELECT payload_json
                FROM events
                WHERE run_id = ? AND node_id = ? AND event_type = 'NODE_EXEC_COMPLETED'
                ORDER BY seq DESC
                LIMIT 1
                """,
                (run_id, node_id),
            ).fetchone()
        if row is None:
            return (0, 0, 0, None, None, None)
        p = json.loads(row["payload_json"])
        return (
            int(p.get("prompt_bytes", 0)),
            int(p.get("output_bytes", 0)),
            int(p.get("duration_ms", 0)),
            p.get("measured_input_tokens"),
            p.get("measured_output_tokens"),
            p.get("measured_cache_read_tokens"),
        )

    def merge_child(
        self,
        *,
        run_id: str,
        child_node_id: str,
        prompt_bytes: int | None = None,
        output_bytes: int | None = None,
        duration_ms: int | None = None,
        retry_verify: bool = False,
    ) -> MergeResult:
        """Atomically serialize and run the 4-gate Merge Buffer check for a child node."""
        child = self.store.get_node(run_id, child_node_id)
        if child is None:
            raise RuntimeError(f"Child node {child_node_id!r} not found")
        if child.parent_id is None or not child.work_branch:
            raise RuntimeError(f"Child node {child_node_id!r} lacks parent_id or work_branch")
        if not child.base_commit:
            raise RuntimeError(
                f"Child node {child_node_id!r} lacks immutable persisted base_commit"
            )

        parent_id = child.parent_id
        buf_lock = self._get_buffer_lock(run_id, parent_id)
        run_lock = self._get_run_lock(run_id)

        # A different CLI process may have resumed and completed the same node.
        stats = self._load_persisted_exec_stats(run_id, child_node_id)
        cached_p, cached_o, cached_d, cached_min, cached_mout, cached_mread = stats
        p_bytes = cached_p if prompt_bytes is None else prompt_bytes
        o_bytes = cached_o if output_bytes is None else output_bytes
        d_ms = cached_d if duration_ms is None else duration_ms

        with buf_lock:
            base_commit = child.base_commit
            with run_lock:
                fresh = self.store.get_node(run_id, child_node_id)
                expected = NodeStatus.FAILED if retry_verify else NodeStatus.READY_TO_MERGE
                if fresh is None or fresh.terminating or fresh.status != expected:
                    raise InvariantViolationError(f"{child_node_id} is not {expected.value}")
                if retry_verify and (not (fresh.contract.verify_cmd or "").strip()
                                     or not self.store.can_retry_verify(run_id, child_node_id)):
                    raise InvariantViolationError("Only VERIFY_FAILED trials can be retried")
                if self.has_worker(run_id, child_node_id):
                    raise InvariantViolationError("Cannot merge a live worker")
                child = fresh
                nodes = self.store.list_nodes(run_id)
                if nodes[parent_id].status not in SPAWNABLE_STATUSES:
                    raise InvariantViolationError("Parent is not accepting merges")
                if any(n.parent_id == child_node_id and n.status not in TERMINAL_STATUSES for n in nodes.values()):
                    raise InvariantViolationError("Finish or cancel all children before merging their manager")
                pending = self.store.pending_merges(run_id)
                if parent_id in pending or child_node_id in pending:
                    raise InvariantViolationError("Recover incomplete merge with resume first")
                meta = self.store.get_run_meta(run_id)
                if meta is None:
                    raise RuntimeError(f"Run {run_id!r} not found")
                manager = self.worktrees
                wt = Path(child.worktree_path or "")
                manager._assert_worktree_identity(wt, child.work_branch)
                buf = manager.buffer_dir(run_id, parent_id)
                manager._assert_worktree_identity(buf, manager.buffer_branch_name(run_id, parent_id))
                if manager._run_git(["status", "--porcelain"], cwd=buf).stdout:
                    raise InvariantViolationError("Parent merge buffer is dirty")
                savepoint = manager._rev_parse("HEAD", cwd=buf)
                if retry_verify and child.contract.write_mode == WriteMode.WORKTREE_WRITE:
                    # Validate staged, unstaged and untracked names before checkpointing WIP.
                    edited = set()
                    for args in (["ls-files", "-mo", "--exclude-standard", "-z"],
                                 ["diff", "--cached", "--name-only", "--no-renames", "-z"]):
                        edited.update(manager._run_git(args, cwd=wt).stdout.split("\0"))
                    edited.discard("")
                    bad = check_changed_files_in_scope(
                        sorted(edited), child.contract.allowed_paths, child.contract.forbidden_paths,
                    )
                    if bad:
                        raise InvariantViolationError(f"Repair outside child scope: {bad}")
                    self._auto_commit_worktree_if_dirty(child)
                if manager._run_git(["status", "--porcelain"], cwd=wt).stdout:
                    raise InvariantViolationError("Uncommitted changes in child worktree")
                self.store.begin_merge(run_id, parent_id, child_node_id, savepoint, retry_verify=retry_verify)

            try:
                source_branch = child.work_branch
                if child.role == NodeRole.MANAGER and child.buffer_branch:
                    buf_ahead_proc = subprocess.run(
                        ["git", "rev-list", "--count", f"{base_commit}..{child.buffer_branch}"],
                        cwd=str(self.repo_root),
                        capture_output=True,
                        text=True,
                        encoding="utf-8",
                        errors="replace",
                        timeout=30,
                        check=False,
                    )
                    buf_ahead = (
                        int(buf_ahead_proc.stdout.strip() or "0")
                        if buf_ahead_proc.returncode == 0
                        else 0
                    )
                    if buf_ahead > 0:
                        work_ahead_proc = subprocess.run(
                            ["git", "rev-list", "--count", f"{child.buffer_branch}..{child.work_branch}"],
                            cwd=str(self.repo_root),
                            capture_output=True,
                            text=True,
                            encoding="utf-8",
                            errors="replace",
                            timeout=30,
                            check=False,
                        )
                        work_ahead = (
                            int(work_ahead_proc.stdout.strip() or "0")
                            if work_ahead_proc.returncode == 0
                            else 0
                        )
                        if work_ahead > 0:
                            fold_proc = subprocess.run(
                                [
                                    "git",
                                    "merge",
                                    "--no-ff",
                                    "--no-edit",
                                    "-m",
                                    "baton: fold manager work into buffer",
                                    child.work_branch,
                                ],
                                cwd=str(self.worktrees.buffer_dir(run_id, child_node_id)),
                                capture_output=True,
                                text=True,
                                encoding="utf-8",
                                errors="replace",
                                timeout=60,
                                check=False,
                            )
                            if fold_proc.returncode != 0:
                                manager._run_git(["merge", "--abort"], cwd=manager.buffer_dir(run_id, child_node_id), check=False)
                                raise RuntimeError(
                                    "Failed to fold manager work branch into manager buffer: "
                                    f"{(fold_proc.stderr or fold_proc.stdout).strip()}"
                                )
                        source_branch = child.buffer_branch
                res = self.worktrees.merge_child_to_parent_buffer(
                    run_id=run_id,
                    parent_node_id=parent_id,
                    child_node_id=child_node_id,
                    child_branch=source_branch,
                    child_base_commit=base_commit,
                    contract=child.contract,
                    verify_timeout_s=meta["policy"].verify_timeout_s,
                )
            except Exception as exc:
                with run_lock:
                    self._abort_trial(run_id, parent_id, child_node_id, savepoint, str(exc))
                raise

            _, per_file = _measure_repo_tracked_bytes(self.repo_root)
            ctx_bytes = _estimate_scope_context_bytes(per_file, child.contract)

            with run_lock:
                # Re-check whether prune cancelled this node while verify_cmd was running!
                post_node = self.store.get_node(run_id, child_node_id)
                if res.status == "MERGED" and (
                    post_node is None or post_node.terminating or post_node.status != NodeStatus.MERGING
                ):
                    self._abort_trial(run_id, parent_id, child_node_id, savepoint, "interrupted")
                    raise InvariantViolationError(f"Node {child_node_id} interrupted during merge")

                files_changed = lines_changed = 0
                if res.status == "MERGED" and child.worktree_path:
                    stats = self.worktrees.get_worktree_stats(child.worktree_path, base_commit)
                    files_changed = stats.files_changed
                    lines_changed = stats.insertions + stats.deletions
                self.store.record_merge(
                    run_id=run_id,
                    parent_node_id=parent_id,
                    child_node_id=child_node_id,
                    status=res.status,
                    merge_commit=res.merge_commit,
                    savepoint_commit=res.savepoint_commit,
                    finish_trial=True,
                    details={
                        "retry_verify": retry_verify,
                        "files_changed": files_changed,
                        "lines_changed": lines_changed,
                        "violating_files": list(res.violating_files),
                        "conflict_files": list(res.conflict_files),
                        "verify_exit_code": res.verify_exit_code,
                        "verify_output_tail": res.verify_output_tail,
                    },
                )

                if res.status == "MERGED":
                    self._record_telemetry_once(
                        NodeTelemetry(
                            run_id=run_id,
                            node_id=child_node_id,
                            attempt=child.retry_count + 1,
                            model=child.model,
                            effort=child.effort,
                            is_root=False,
                            outcome="ACCEPTED",
                            prompt_bytes=p_bytes,
                            context_bytes=ctx_bytes,
                            output_bytes=o_bytes,
                            duration_ms=d_ms,
                            measured_input_tokens=cached_min,
                            measured_output_tokens=cached_mout,
                            measured_cache_read_tokens=cached_mread,
                            accepted_files_changed=files_changed,
                            accepted_lines_changed=lines_changed,
                            first_pass_auto_merged=(child.retry_count == 0 and not retry_verify),
                        )
                    )
                else:
                    self._record_telemetry_once(
                        NodeTelemetry(
                            run_id=run_id,
                            node_id=child_node_id,
                            attempt=child.retry_count + 1,
                            model=child.model,
                            effort=child.effort,
                            is_root=False,
                            outcome="ROLLED_BACK" if res.status == "VERIFY_FAILED" else "FAILED",
                            prompt_bytes=p_bytes,
                            context_bytes=ctx_bytes,
                            output_bytes=o_bytes,
                            duration_ms=d_ms,
                            measured_input_tokens=cached_min,
                            measured_output_tokens=cached_mout,
                            measured_cache_read_tokens=cached_mread,
                            first_pass_auto_merged=False,
                        )
                    )
            return res

    def _abort_trial(
        self, run_id: str, parent_id: str, child_id: str, savepoint: str, reason: str
    ) -> None:
        # Do not clear the journal until Git has actually returned to its pre-trial state.
        self.worktrees.rollback_buffer_to_savepoint(
            run_id=run_id, parent_node_id=parent_id, savepoint_commit=savepoint
        )
        self.store.record_merge(
            run_id=run_id, parent_node_id=parent_id, child_node_id=child_id,
            savepoint_commit=savepoint, status="VERIFY_FAILED", finish_trial=True,
            details={"error": reason[:2000]},
        )

    def prune_subtree(
        self,
        *,
        run_id: str,
        target_node_id: str,
        action: ControlAction,
        reason: str = "",
    ) -> tuple[str, ...]:
        """Atomically lock top-down, kill OS process trees bottom-up, clean live_trees, and record telemetry."""
        run_lock = self._get_run_lock(run_id)
        with run_lock:
            nodes = self.store.list_nodes(run_id)
            plan = compute_prune_plan(nodes, target_node_id, action)

            if action in (ControlAction.CANCEL, ControlAction.KILL, ControlAction.REPLAN):
                for nid in plan.affected_bottom_up:
                    failed = nodes[nid]
                    if (failed.status == NodeStatus.FAILED and failed.work_branch and failed.parent_id
                            and self.store.can_retry_verify(run_id, nid)):
                        parent = nodes[failed.parent_id].buffer_branch
                        tip = self.worktrees._run_git(["rev-parse", "--verify", failed.work_branch], check=False)
                        if (parent and tip.returncode == 0 and tip.stdout.strip() != failed.base_commit
                                and not self.worktrees._run_git(
                                    ["merge-base", "--is-ancestor", failed.work_branch, parent], check=False,
                                ).returncode):
                            raise InvariantViolationError(
                                f"{nid} already appears in the parent. Use merge --child {nid} --retry-verify"
                            )

            affected = self.store.apply_control_action(
                run_id,
                target_node_id,
                action,
                reason=reason,
            )

            if action in (ControlAction.CANCEL, ControlAction.KILL, ControlAction.REPLAN):
                _, per_file = _measure_repo_tracked_bytes(self.repo_root)
                for nid in plan.affected_bottom_up:
                    with self._lock:
                        proc_tree = self._live_trees.get((run_id, nid))
                        p_bytes = self._prompt_bytes.get((run_id, nid), 0)
                    if proc_tree is not None:
                        proc_tree.terminate_tree(
                            exit_code=137 if action == ControlAction.KILL else 143,
                            close_pipes=False,
                        )
                        proc_tree.close()
                        self._forget_worker(run_id, nid, proc_tree)
                    else:
                        deadline = time.monotonic() + 5
                        while self.has_worker(run_id, nid):
                            if time.monotonic() >= deadline:
                                raise InvariantViolationError(f"Cancellation not acknowledged by owner of {nid}")
                            time.sleep(0.05)
                    node = nodes.get(nid)
                    if node is not None and node.role != NodeRole.ROOT:
                        self._record_telemetry_once(
                            NodeTelemetry(
                                run_id=run_id,
                                node_id=nid,
                                attempt=node.retry_count + 1,
                                model=node.model,
                                effort=node.effort,
                                is_root=False,
                                outcome="CANCELLED",
                                prompt_bytes=p_bytes,
                                context_bytes=_estimate_scope_context_bytes(per_file, node.contract),
                            )
                        )

            return affected

    def escalate(self, event: EscalationEvent) -> EscalationEvent:
        with self._get_run_lock(event.run_id):
            return self.store.record_escalation(event)

    def resolve_escalation(self, run_id: str, event_id: str, decision: str, *,
                           confirmed: bool, target_node_id: str | None = None, note: str = "") -> str:
        """Apply a human decision to one pending event within its original authority."""
        if not confirmed or os.getenv("BATON_NODE_ID"):
            raise InvariantViolationError("A human decision outside worker execution is required")
        if len(note) > 500:
            raise ValueError("Resolution note exceeds 500 characters")
        with self._get_run_lock(run_id):
            self._check_active_run(run_id)
            nodes = self.store.list_nodes(run_id)
            pending = self.store.pending_decisions(run_id, nodes=nodes)
            matches = [p for p in pending if p["escalation"]["event_id"] == event_id]
            if len(matches) != 1:
                raise InvariantViolationError("Expected one pending escalation with this ID")
            record, = matches
            esc = record["escalation"]
            source = esc["source_node_id"]
            target = source if target_node_id is None else validate_node_id_str(target_node_id)
            if target not in nodes or target not in {source, *esc["scope"], *get_ancestors(nodes, source)}:
                raise InvariantViolationError("Target outside escalation scope or ancestry")
            resume = []
            if decision == "APPROVE_CONTINUE":
                if nodes[target].status not in (NodeStatus.ESCALATED, NodeStatus.PAUSED):
                    raise InvariantViolationError("Only escalated or paused nodes may resume")
                resume.append(target)
                resume.extend(n for n in record.get("paused_nodes", []) if nodes[n].status == NodeStatus.PAUSED)
            elif decision == "DISMISS":
                if nodes[source].status == NodeStatus.ESCALATED:
                    resume.append(source)
            else:
                self.prune_subtree(run_id=run_id, target_node_id=target, action=ControlAction(decision),
                                   reason=f"human_gate:{event_id} {note}".strip())
            # A second unresolved gate must not be lifted by approving the first.
            blocked = {nid for p in pending if p is not record for nid in (
                p["escalation"]["source_node_id"], *p.get("paused_nodes", [])
            )}
            self.store.record_resolution(run_id, event_id, target, decision, note,
                                         [nid for nid in resume if nid not in blocked])
            return target

    def _create_handoff_savepoint(
        self,
        node: AgentNode,
        from_model: ModelKind,
        to_model: ModelKind,
        reason: HandoffReason,
    ) -> tuple[str | None, str]:
        """Commit any WIP changes in node's worktree as a handoff savepoint and summarize diff."""
        if not node.worktree_path or not Path(node.worktree_path).is_dir():
            return None, ""
        self.worktrees._assert_worktree_identity(
            Path(node.worktree_path), node.work_branch or node.buffer_branch
        )
        wt_path = self.worktrees._assert_contained_path(Path(node.worktree_path))
        status_proc = subprocess.run(
            ["git", "status", "--porcelain", "--untracked-files=all"],
            cwd=str(wt_path),
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=15,
            check=False,
        )
        status_proc.check_returncode()
        if status_proc.stdout.strip():
            subprocess.run(
                ["git", "add", "-A"],
                cwd=str(wt_path),
                capture_output=True,
                timeout=15,
                check=False,
            ).check_returncode()
            msg = (
                f"baton(handoff): savepoint {node.node_id} "
                f"{from_model.value} -> {to_model.value} ({reason.value})"
            )
            subprocess.run(
                ["git", "commit", "-m", msg],
                cwd=str(wt_path),
                capture_output=True,
                timeout=15,
                check=False,
            ).check_returncode()
        if node.node_id == "root" and self.worktrees._run_git(
            ["status", "--porcelain", "--untracked-files=all"], cwd=wt_path
        ).stdout:
            raise InvariantViolationError("Root buffer changed during handoff")
        head_proc = subprocess.run(
            ["git", "rev-parse", "HEAD"],
            cwd=str(wt_path),
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=15,
            check=False,
        )
        head_proc.check_returncode()
        savepoint = head_proc.stdout.strip()

        diff_stat = ""
        if node.base_commit:
            stat_proc = subprocess.run(
                ["git", "diff", "--stat", f"{node.base_commit}..HEAD", "--"],
                cwd=str(wt_path),
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=15,
                check=False,
            )
            diff_stat = (stat_proc.stdout or "").strip()[-1200:]
        return savepoint, diff_stat

    def _reset_node_worktree(self, node: AgentNode, *, summarize: bool = False) -> str | None:
        """Reset only the node's dedicated checkout. None means there was no checkout to reset."""
        if not node.base_commit or not node.worktree_path or not Path(node.worktree_path).is_dir():
            return None
        manager = self.worktrees
        wt = manager._assert_contained_path(Path(node.worktree_path))
        branch = (
            manager.buffer_branch_name(node.run_id, node.node_id)
            if node.role == NodeRole.ROOT
            else manager.work_branch_name(node.run_id, node.node_id)
        )
        manager._assert_worktree_identity(wt, branch)
        base = manager._rev_parse(f"{node.base_commit}^{{commit}}", cwd=wt)
        summary = ""
        if summarize:
            status = manager._run_git(["status", "--short"], cwd=wt).stdout
            stat = manager._run_git(["diff", "--stat"], cwd=wt).stdout
            summary = f"{status[:800]}\n{stat[-800:]}".strip()

        # A Windows junction must be detached before any recursive Git cleanup.
        manager._unlink_dependency_links(wt)
        manager._run_git(["merge", "--abort"], cwd=wt, check=False)
        manager._run_git(["reset", "--hard", base], cwd=wt)
        manager._run_git(["clean", "-fdx"], cwd=wt)
        return summary

    def handoff_node(
        self,
        *,
        run_id: str,
        node_id: str,
        to_model: ModelKind,
        to_effort: EffortLevel | None = None,
        reason: HandoffReason = HandoffReason.MANUAL_HANDOFF,
        note: str = "",
        clean_rollback: bool | None = None,
        retry_prompt: str | None = None,
        resume_with_adapter: bool = False,
        background_resume: bool = False,
        timeout_s: float = 180.0,
    ) -> tuple[AgentNode, HandoffRecord, ExecutionResult | None]:
        """Seamlessly hand off an active node (Worktree + Merge Buffer + compressed context) in-place."""
        if "/" in to_model.value:
            validate_assignment(to_model, root=node_id == "root")
        run_lock = self._get_run_lock(run_id)
        with run_lock:
            node = self.store.get_node(run_id, node_id)
            if node is None:
                raise RuntimeError(f"Node {node_id!r} not found in run {run_id!r}")
            if node.terminating or node.status in TERMINAL_STATUSES:
                raise InvariantViolationError(f"Cannot hand off terminal or terminating node {node_id!r}")

            if node_id == "root":
                self._check_active_run(run_id)
            if to_model != node.model or (resume_with_adapter and node.status == NodeStatus.FAILED):
                self._enforce_parallel_quota(run_id, to_model)

            if reason == HandoffReason.TRANSIENT_NETWORK and (
                node.status != NodeStatus.FAILED or node.retry_count >= node.contract.max_retries
            ):
                raise InvariantViolationError("Stale retry or retry budget exhausted")
            if self.has_worker(run_id, node_id) or node.status == NodeStatus.MERGING:
                raise InvariantViolationError("Wait for worker/merge completion before handoff")
            if node_id in self.store.pending_merges(run_id):
                raise InvariantViolationError("Recover pending child merge before handoff")

            do_clean_rollback = (
                reason == HandoffReason.ERROR_FALLBACK if clean_rollback is None else clean_rollback
            )
            discarded = self._reset_node_worktree(node, summarize=True) if do_clean_rollback else None
            if discarded is not None:
                savepoint, diff_stat = node.base_commit, ""
            else:
                savepoint, diff_stat = self._create_handoff_savepoint(node, node.model, to_model, reason)

            # Capture completed direct children already merged into this node's Merge Buffer
            all_nodes = self.store.list_nodes(run_id)
            merged_children = sorted(
                n.node_id
                for n in all_nodes.values()
                if n.parent_id == node_id and n.status == NodeStatus.COMPLETED
            )

            # Only this attempt belongs to this handoff, even if a model returns later.
            from_tokens = sum(
                rec.effective_input_tokens()[0] + rec.effective_output_tokens()[0]
                for rec in self.store.list_telemetry(run_id)
                if rec.node_id == node_id and rec.attempt == node.retry_count + 1
            )

            # Build compact structured Handoff Packet (low token overhead for successor)
            summary_lines = [
                f"[Handoff {node.model.value} -> {to_model.value} | reason={reason.value}]",
            ]
            if discarded is not None:
                summary_lines.append("[CLEAN ROLLBACK TO BASE]")
                if discarded:
                    summary_lines.append(f"Discarded changes:\n{discarded}")
            summary_lines.append(f"Contract: {node.contract.title} — {node.contract.goal}")
            if savepoint:
                summary_lines.append(f"Savepoint: {savepoint[:10]}")
            if node.buffer_branch:
                summary_lines.append(
                    f"Buffer Authority Transferred: {node.buffer_branch} (merged children: {merged_children or 'none'})"
                )
            if diff_stat:
                summary_lines.append(f"WIP Diff Stat:\n{diff_stat}")
            if note.strip():
                summary_lines.append(f"Note: {note.strip()}")
            context_summary = "\n".join(summary_lines)[:4000]

            record = HandoffRecord(
                handoff_id=f"ho-{secrets.token_hex(5)}",
                run_id=run_id,
                node_id=node_id,
                from_model=node.model,
                from_effort=node.effort,
                to_model=to_model,
                to_effort=to_effort,
                reason=reason,
                savepoint_commit=savepoint,
                transferred_buffer=bool(node.buffer_branch),
                merged_children_snapshot=merged_children,
                context_summary=context_summary,
                from_tokens=from_tokens,
            )
            updated_node = self.store.record_handoff(record)
            if node_id == "root":
                self._sync_root_owner(updated_node, switched=True)

            exec_res: ExecutionResult | None = None
            resume_prompt = None
            if resume_with_adapter and updated_node.worktree_path and Path(updated_node.worktree_path).is_dir():
                try:
                    adapter = get_adapter(to_model)
                    wt_path = Path(updated_node.worktree_path)
                    if retry_prompt:
                        # Strip existing contract wrapper if present so successor sees clean handoff + original task
                        task_body = (
                            retry_prompt.split("[TASK]\n", 1)[1]
                            if "[TASK]\n" in retry_prompt
                            else retry_prompt
                        )
                        combined_body = (
                            f"{context_summary}\n\n"
                            "[INHERITED TASK — INSPECT EXISTING FILES IN THIS WORKTREE AND FINISH ALL REMAINING ITEMS]\n"
                            f"{task_body}"
                        )
                    else:
                        combined_body = context_summary
                    resume_prompt = _compose_effective_prompt(
                        updated_node, combined_body, repo_root=self.repo_root
                    )
                    prepared = adapter.prepare(updated_node, wt_path, resume_prompt)
                    tree = ManagedProcessTree(
                        prepared.cmd,
                        cwd=wt_path,
                        env=prepared.env,
                        stdin_text=prepared.stdin_text,
                        suppress_stderr=prepared.suppress_stderr,
                        shell=False,
                    )
                    self._track_worker(run_id, node_id, tree, resume_prompt)
                except Exception:
                    if updated_node.status in (NodeStatus.RUNNING, NodeStatus.WAITING_CHILDREN):
                        self.store.transition_node(run_id, node_id, NodeStatus.FAILED, reason="handoff_launch_failed")
                    raise
        if resume_prompt is not None:
            if background_resume:
                self._start_background_collector(
                    run_id=run_id,
                    node_id=node_id,
                    prompt=resume_prompt,
                    timeout_s=timeout_s,
                )
            else:
                exec_res = self.wait_child(
                    run_id=run_id,
                    node_id=node_id,
                    prompt=resume_prompt,
                    timeout_s=timeout_s,
                )
                updated_node = self.store.get_node(run_id, node_id) or updated_node

        return updated_node, record, exec_res

    def _check_active_run(self, run_id: str) -> None:
        self._check_commander_lease(run_id)
        session = load_active_session(self.repo_root)
        if session and session.run_id != run_id:
            raise InvariantViolationError(f"Different active run: {session.run_id}")

    def _sync_root_owner(self, root: AgentNode, *, switched: bool = False) -> None:
        """Repair both host-facing snapshots from SQLite under the run mutex."""
        from baton.commander import default_profile_for_provider, load_journal, save_journal

        agent = ModelKind.HUMAN if root.model == ModelKind.MOCK else root.model
        session = load_active_session(self.repo_root)
        if session is None:
            meta = self.store.get_run_meta(root.run_id)
            session = SessionHandshake(
                run_id=root.run_id, repo_root=str(self.repo_root), db_path=str(self.db_path),
                base_branch=meta["base_branch"], base_commit=meta["base_commit"],
                policy=meta["policy"], root_agent=agent,
            )
        else:
            session = session.model_copy(update={"root_agent": agent})
        write_active_session(self.repo_root, session)
        journal = load_journal(self.repo_root, root.run_id)
        if switched or journal.commander_model != root.model:
            profile = default_profile_for_provider(root.model)
            journal.commander_model = root.model
            journal.commander_effort = root.effort
            journal.commander_profile_id = profile.profile_id if profile else None
            save_journal(self.repo_root, journal)

    def recovery_actions(self, run_id: str) -> list[dict[str, Any]]:
        """Only advertise a gated repair when the latest trial actually failed verification."""
        nodes = self.store.list_nodes(run_id)
        owner = nodes["root"].model
        target = owner.value if owner not in (ModelKind.HUMAN, ModelKind.MOCK) else "<model>"
        return [
            {"node_id": nid, "worktree": node.worktree_path, "verify_cmd": node.contract.verify_cmd,
             "allowed_paths": node.contract.allowed_paths, "forbidden_paths": node.contract.forbidden_paths,
             "delegate_repair": (
                 f"baton handoff --repo . --run-id {run_id} --node {nid} --to-model {target} "
                 '--reason MANUAL_HANDOFF --keep-wip --resume --note "Fix the failed verification in scope"'
             ),
             "after_repair": f"baton merge --repo . --run-id {run_id} --child {nid} --retry-verify"}
            for nid, node in nodes.items()
            if node.status == NodeStatus.FAILED and self.store.can_retry_verify(run_id, nid)
        ]

    def resume_run(
        self,
        run_id: str,
        *,
        new_root_agent: ModelKind | None = None,
        expect_root: ModelKind | None = None,
        reason: HandoffReason = HandoffReason.QUOTA_EXHAUSTED,
        clean_locks: bool = True,
    ) -> dict[str, Any]:
        """Recover interrupted work without restarting agents or replaying completed subtrees."""
        if new_root_agent is not None:
            validate_assignment(new_root_agent, root=True)
        with self._get_run_lock(run_id):
            meta = self.store.get_run_meta(run_id)
            if meta is None:
                raise RuntimeError(f"Run {run_id!r} not found")
            nodes = self.store.list_nodes(run_id)
            root = nodes.get("root")
            # Reject stale requests before any crash recovery, lock cleanup or Git operation.
            if expect_root is not None and new_root_agent is None:
                raise InvariantViolationError("--expect-root requires --root-agent")
            if new_root_agent is not None:
                self._check_active_run(run_id)
                if root is None or root.terminating or root.status in TERMINAL_STATUSES:
                    raise InvariantViolationError("Root is inactive")
                if expect_root is not None and root.model not in (expect_root, new_root_agent):
                    raise InvariantViolationError(f"Root changed to {root.model.value}. Reload the session.")
                if root.model != new_root_agent and self.has_worker(run_id, "root"):
                    raise InvariantViolationError("Wait for the live Root worker before takeover")
            completed = {nid for nid, n in nodes.items() if n.status == NodeStatus.COMPLETED}
            live = {nid for nid in nodes if self.has_worker(run_id, nid)}
            pending = self.store.pending_merges(run_id)
            # Never wait on a buffer while holding the run lock (spawn/merge take buffer first).
            busy = {pid for pid in pending if self._get_buffer_lock(run_id, pid).locked()}
            protected = live | busy | {pending[pid][0] for pid in busy}
            removed = []
            if clean_locks and not protected:
                directories = []
                for nid, node in nodes.items():
                    if node.worktree_path:
                        directories.append(Path(node.worktree_path))
                    if node.buffer_branch:
                        directories.append(self.worktrees.buffer_dir(run_id, nid))
                removed = self.worktrees.clean_stale_index_locks(directories)

            recovered = []
            for pid, (cid, savepoint) in pending.items():
                if pid in busy:
                    continue
                self._abort_trial(run_id, pid, cid, savepoint, "crash recovery")
                recovered.append(cid)

            for nid, node in sorted(nodes.items()):
                if nid == "root" or nid in protected or nid in recovered:
                    continue
                if node.status not in (NodeStatus.RUNNING, NodeStatus.MERGING, NodeStatus.PENDING):
                    continue
                if completed.intersection(get_ancestors(nodes, nid)):
                    continue
                # Never reset the worker checkout. Its HEAD may be a handoff savepoint or
                # a finished pre-upgrade attempt; even untracked edits are recoverable.
                if node.status == NodeStatus.MERGING:
                    target = NodeStatus.FAILED
                elif node.status == NodeStatus.PENDING:
                    target = NodeStatus.CANCELLED
                else:
                    target = NodeStatus.PAUSED
                    with self.store._read_conn() as conn:
                        last = conn.execute(
                            """SELECT event_type FROM events WHERE run_id=? AND node_id=?
                               AND event_type IN ('NODE_EXEC_COMPLETED', 'NODE_HANDOFF', 'NODE_TRANSITION')
                               ORDER BY seq DESC LIMIT 1""", (run_id, nid),
                        ).fetchone()
                    if last and last[0] == "NODE_EXEC_COMPLETED":
                        target = NodeStatus.READY_TO_MERGE
                self.store.transition_node(run_id, nid, target, reason="crash_recovery_preserved")
                recovered.append(nid)

            if root is not None and new_root_agent is not None:
                if root.model != new_root_agent:
                    root, _, _ = self.handoff_node(
                        run_id=run_id, node_id="root", to_model=new_root_agent,
                        reason=reason, note="Root takeover via baton resume", clean_rollback=False,
                    )
                else:
                    # A crash between DB commit and snapshot writes must be recoverable.
                    self._sync_root_owner(root)

            return {
                "run_id": run_id,
                "removed_locks": removed,
                "recovered_nodes": recovered,
                "preserved_completed": sorted(completed),
                "root_agent": root.model.value if root else None,
            }

    def handle_codex_quota_fallback(
        self,
        *,
        run_id: str,
        node_id: str,
        exec_res: ExecutionResult,
        fallback_effort: EffortLevel = EffortLevel.HIGH,
        resume_with_adapter: bool = False,
        background_resume: bool = False,
        timeout_s: float = 180.0,
    ) -> tuple[AgentNode, HandoffRecord, ExecutionResult | None] | None:
        """If Codex failed due to quota/rate-limit and policy allows, hand off to the configured heavy target."""
        meta = self.store.get_run_meta(run_id)
        if meta is None or not meta["policy"].auto_handoff_codex_to_dsh_pro:
            return None
        node = self.store.get_node(run_id, node_id)
        if node is None or node.model != ModelKind.CODEX:
            return None
        if not is_provider_quota_exhausted(
            ModelKind.CODEX, exec_res.exit_code, exec_res.stdout_tail, exec_res.stderr_tail
        ):
            return None
        self.mark_model_cooled_down(
            run_id,
            node.model,
            error_kind="QUOTA_COOLDOWN",
            stdout=exec_res.stdout_tail,
            stderr=exec_res.stderr_tail,
        )
        return self.handoff_node(
            run_id=run_id,
            node_id=node_id,
            to_model=ModelKind(default_target("heavy")),
            to_effort=fallback_effort,
            reason=HandoffReason.QUOTA_EXHAUSTED,
            note="Codex quota reached. Transferred worktree and merge buffer to the heavy target.",
            resume_with_adapter=resume_with_adapter,
            background_resume=background_resume,
            timeout_s=timeout_s,
        )

    def handle_provider_quota_fallback(
        self,
        *,
        run_id: str,
        node_id: str,
        exec_res: ExecutionResult,
        retry_prompt: str | None = None,
        resume_with_adapter: bool = False,
        background_resume: bool = False,
        timeout_s: float = 180.0,
        probe_fn: Any = None,
    ) -> tuple[AgentNode, HandoffRecord, ExecutionResult | None] | None:
        """Classify failures, briefly retry transport errors, or route around unavailable models."""
        from baton.config import detect_local_adapters, load_global_config
        from baton.resilience import (
            classify_provider_error,
            select_handoff_candidate,
        )

        meta = self.store.get_run_meta(run_id)
        node = self.store.get_node(run_id, node_id)
        if (not meta or not node or node.status != NodeStatus.FAILED or node.model == ModelKind.MOCK
                or exec_res.cancelled or exec_res.timed_out
                or (exec_res.exit_code == 125 and exec_res.stdout_tail.startswith(
                    ("repeated_environment_error:", "context_budget_exceeded:")
                ))):
            return None
        kind = classify_provider_error(
            node.model, exec_res.exit_code, exec_res.stdout_tail, exec_res.stderr_tail,
        )
        if kind == "TRANSIENT_NETWORK":
            if node.retry_count >= node.contract.max_retries:
                return None
            time.sleep(random.uniform(0.15, 0.45) * 2 ** node.retry_count)
            return self.handoff_node(
                run_id=run_id, node_id=node_id, to_model=node.model, to_effort=node.effort,
                reason=HandoffReason.TRANSIENT_NETWORK,
                note="Retry after temporary transport failure", clean_rollback=False,
                retry_prompt=retry_prompt,
                resume_with_adapter=resume_with_adapter, background_resume=background_resume,
                timeout_s=timeout_s,
            )
        if kind not in ("QUOTA_COOLDOWN", "MODEL_DEPRECATED"):
            return None
        self.mark_model_cooled_down(
            run_id,
            node.model,
            error_kind=kind,
            stdout=exec_res.stdout_tail,
            stderr=exec_res.stderr_tail,
        )
        cfg = load_global_config()
        adapter_info = detect_local_adapters(cfg)
        available_strs = adapter_info.get("available_models", ["mock"])
        avail_models: list[ModelKind] = []
        for raw_model in available_strs:
            if raw_model == "mock":
                continue
            try:
                parsed_model = ModelKind(raw_model)
            except (ValueError, TypeError):
                continue
            if parsed_model not in avail_models:
                avail_models.append(parsed_model)
        if node.model == ModelKind.CODEX and not meta["policy"].auto_handoff_codex_to_dsh_pro:
            avail_models = [model for model in avail_models if model != ModelKind(default_target("heavy"))]
        local_cooled = self.get_cooled_down_models(run_id)
        decision = None
        pool = None
        try:
            from baton.pool import GlobalComputePool

            pool = GlobalComputePool()
        except Exception:
            pool = None

        if pool is not None:
            try:
                # Respect run-local cooldowns even if the global pool has stale HEALTHY state.
                for cooled_model in local_cooled:
                    try:
                        pooled_status = pool.get_status([cooled_model])
                        pooled_state = (
                            pooled_status.get("models", {})
                            .get(cooled_model.value, {})
                            .get("state", "HEALTHY")
                        )
                        if pooled_state == "HEALTHY":
                            pool.record_failure(cooled_model, "QUOTA_COOLDOWN")
                    except Exception:
                        continue

                disable_live_probe = (
                    os.environ.get("BATON_DISABLE_LIVE_PROBE", "").strip() == "1"
                )
                effective_available = [
                    model for model in avail_models if model != ModelKind.MOCK
                ]

                if probe_fn is not None:
                    user_probe = probe_fn

                    def _guarded_probe(m: ModelKind) -> tuple[bool, str]:
                        if m == ModelKind.MOCK or disable_live_probe:
                            return False, "live wake-up probe disabled"
                        return user_probe(m)

                else:

                    def _guarded_probe(m: ModelKind) -> tuple[bool, str]:
                        if m == ModelKind.MOCK or disable_live_probe:
                            return (
                                False,
                                "live wake-up probe disabled by BATON_DISABLE_LIVE_PROBE=1",
                            )
                        from baton.pool import _default_probe

                        probe_timeout = min(float(timeout_s), 30.0) if timeout_s else 20.0
                        return _default_probe(
                            m,
                            workdir=self.repo_root,
                            timeout_s=max(1.0, probe_timeout),
                        )

                wakeup_kwargs: dict[str, Any] = {
                    "failed_model": node.model,
                    "failed_effort": node.effort,
                    "node_role": node.role,
                    "write_mode": node.contract.write_mode,
                    "available_models": effective_available,
                    "probe_fn": _guarded_probe,
                    "allow_upgrade": cfg.allow_upgrade_on_exhaustion,
                    "allow_downgrade_manager": cfg.allow_downgrade_manager,
                    "workdir": self.repo_root,
                    "timeout_s": min(float(timeout_s), 30.0) if timeout_s else 20.0,
                }
                try:
                    import inspect

                    select_sig = inspect.signature(pool.select_with_wakeup)
                    if not any(
                        p.kind == inspect.Parameter.VAR_KEYWORD
                        for p in select_sig.parameters.values()
                    ):
                        wakeup_kwargs = {
                            k: v
                            for k, v in wakeup_kwargs.items()
                            if k in select_sig.parameters
                        }
                except (TypeError, ValueError):
                    pass
                wakeup_res = pool.select_with_wakeup(**wakeup_kwargs)
                decision = getattr(wakeup_res, "decision", wakeup_res)
            except Exception:
                decision = None

        if decision is None:
            cooled_for_fallback = set(local_cooled)
            if pool is not None:
                try:
                    global_status = pool.get_status(avail_models)
                    for key in ("cooldown", "half_open", "unavailable"):
                        for model_name in global_status.get(key, []):
                            try:
                                cooled_for_fallback.add(ModelKind(model_name))
                            except (ValueError, TypeError):
                                continue
                except Exception:
                    pass
            decision = select_handoff_candidate(
                failed_model=node.model,
                failed_effort=node.effort,
                node_role=node.role,
                write_mode=node.contract.write_mode,
                available_models=avail_models,
                cooled_down_models=cooled_for_fallback,
                allow_upgrade=cfg.allow_upgrade_on_exhaustion,
                allow_downgrade_manager=cfg.allow_downgrade_manager,
            )
        if decision.requires_escalation or decision.to_model is None:
            with self.store._write_tx() as conn:
                self.store._append_event(
                    conn,
                    run_id=run_id,
                    node_id=node_id,
                    event_type="PROVIDER_FALLBACK_ESCALATED",
                    payload={
                        "decision": decision.model_dump(mode="json"),
                        "failed_model": node.model.value,
                    },
                )
            return None
        reason = (
            HandoffReason.AUTO_ESCALATE
            if decision.strategy == "UPGRADE_FALLBACK"
            else HandoffReason.QUOTA_EXHAUSTED
        )
        if kind == "MODEL_DEPRECATED":
            reason = HandoffReason.MODEL_DEPRECATED
        return self.handoff_node(
            run_id=run_id,
            node_id=node_id,
            to_model=decision.to_model,
            to_effort=decision.to_effort,
            reason=reason,
            note=f"[{decision.strategy}] {decision.reason_text}",
            clean_rollback=False,
            retry_prompt=retry_prompt,
            resume_with_adapter=resume_with_adapter,
            background_resume=background_resume,
            timeout_s=timeout_s,
        )

    def delivery_status(self, run_id: str) -> dict[str, Any]:
        from baton.delivery import status

        return status(self, run_id)

    def active_children(self, run_id: str, nodes: dict[str, AgentNode]) -> list[str]:
        """A terminal child still blocks finalization while its worker is alive."""
        return [
            n.node_id for n in nodes.values()
            if n.node_id != "root"
            and (n.status not in TERMINAL_STATUSES or self.has_worker(run_id, n.node_id))
        ]

    def finalize_run_to_base(
        self, run_id: str, *, cleanup: bool = True, verify_cmd: str | None = None,
        delivery_id: str | None = None,
    ) -> dict[str, Any]:
        """Merge the verified buffer, then retire this run's merged worktrees unless opted out."""
        run_lock = self._get_run_lock(run_id)
        with run_lock:
            meta = self.store.get_run_meta(run_id)
            if meta is None:
                raise RuntimeError(f"Run {run_id!r} not found")
            nodes = self.store.list_nodes(run_id)
            self._check_commander_lease(run_id)
            if self.store.pending_merges(run_id):
                raise InvariantViolationError("Recover pending merge trials before finalizing")
            active_children = self.active_children(run_id, nodes)
            if active_children:
                raise InvariantViolationError(
                    f"Cannot finalize run while non-terminal children remain: {sorted(active_children)}"
                )

            unresolved = self.store.pending_escalations(run_id)
            if unresolved:
                raise InvariantViolationError(
                    f"Cannot finalize run while unresolved escalation(s) remain: {sorted(str(e.get('event_id')) for e in unresolved)}"
                )

            root = nodes.get("root")
            if not root or root.status != NodeStatus.RUNNING or root.terminating or self.has_worker(run_id, "root"):
                raise InvariantViolationError("Root must be RUNNING and idle before finalizing")
            # Replay successful gates in merge order, including nested managers.
            with self.store._read_conn() as conn:
                merged = conn.execute(
                    "SELECT child_node_id FROM merges WHERE run_id=? AND status='MERGED' ORDER BY id",
                    (run_id,),
                ).fetchall()
            commands = [nodes[row[0]].contract.verify_cmd for row in merged]
            if verify_cmd:
                commands.append(verify_cmd)
            result = self.worktrees.finalize_root_buffer_to_base(
                run_id=run_id,
                base_branch=str(meta["base_branch"]),
                verify_commands=[cmd for cmd in commands if cmd],
                verify_timeout_s=meta["policy"].verify_timeout_s,
            )
            root_node = nodes.get("root")
            if root_node is not None and root_node.status != NodeStatus.COMPLETED:
                self.store.transition_node(
                    run_id, "root", NodeStatus.COMPLETED, reason="finalized_to_base"
                )
            with self.store._write_tx() as conn:
                self.store._append_event(
                    conn,
                    run_id=run_id,
                    node_id="root",
                    event_type="RUN_FINALIZED",
                    payload={**result, "delivery_id": delivery_id} if delivery_id else result,
                )
            hs = load_active_session(self.repo_root)
            if hs is not None and hs.run_id == run_id:
                clear_active_session(self.repo_root)
            if cleanup:
                warnings: dict[str, str] = {}
                result["cleaned_nodes"] = self.cleanup_run_worktrees(
                    run_id,
                    delete_branches=True,
                    force_cancel_active=False,
                    merged_into=result["new_head"],
                    warnings=warnings,
                )
                if warnings:
                    result["cleanup_warnings"] = warnings
            return result

    def get_tree_view(self, run_id: str) -> dict[str, Any]:
        """Compact structured tree summary for low-token Root consumption."""
        meta = self.store.get_run_meta(run_id)
        if meta is None:
            raise RuntimeError(f"Run {run_id!r} not found")
        nodes = self.store.list_nodes(run_id)
        items: list[dict[str, Any]] = []
        for node in nodes.values():
            live = self.has_worker(run_id, node.node_id)
            items.append(
                {
                    "node_id": node.node_id,
                    "parent_id": node.parent_id,
                    "depth": node.depth,
                    "role": node.role.value,
                    "model": node.model.value,
                    "effort": node.effort.value if node.effort else None,
                    "status": node.status.value,
                    "terminating": node.terminating,
                    "dirty_worktree": node.dirty_worktree,
                    "live_process": live,
                    "work_branch": node.work_branch,
                    "buffer_branch": node.buffer_branch,
                    "base_commit": node.base_commit,
                    "allowed_paths": node.contract.allowed_paths,
                }
            )
        return {
            "run_id": run_id,
            "workflow_version": meta["workflow_version"],
            "base_branch": meta["base_branch"],
            "base_commit": meta["base_commit"],
            "nodes": items,
        }

    def get_run_metrics(self, run_id: str) -> RunEfficiencyReport:
        meta = self.store.get_run_meta(run_id)
        if meta is None:
            raise RuntimeError(f"Run {run_id!r} not found")
        records = self.store.list_telemetry(run_id)
        return compute_run_efficiency(
            records,
            run_id=run_id,
            workflow_version=str(meta["workflow_version"]),
            repo_code_bytes=int(meta["repo_code_bytes"]),
        )

    def get_version_trend(self) -> list[dict[str, object]]:
        with self.store._read_conn() as conn:
            rows = conn.execute("SELECT run_id FROM runs ORDER BY created_at ASC").fetchall()
        reports = [self.get_run_metrics(r["run_id"]) for r in rows]
        return aggregate_version_trend(reports)

    def cleanup_run_worktrees(
        self,
        run_id: str,
        *,
        delete_branches: bool = True,
        force_cancel_active: bool = True,
        merged_into: str | None = None,
        warnings: dict[str, str] | None = None,
    ) -> list[str]:
        """Remove all managed Git worktrees and temporary branches for a Run while preserving telemetry history."""
        run_lock = self._get_run_lock(run_id)
        with run_lock:
            nodes = self.store.list_nodes(run_id)
            if not nodes:
                raise RuntimeError(f"Run {run_id!r} not found")

            if self.store.pending_merges(run_id):
                raise InvariantViolationError("Finish or recover merge trials before cleanup")
            if force_cancel_active and "root" in nodes and nodes["root"].status not in (
                NodeStatus.COMPLETED,
                NodeStatus.CANCELLED,
            ):
                self.prune_subtree(
                    run_id=run_id,
                    target_node_id="root",
                    action=ControlAction.CANCEL,
                    reason="run_cleanup",
                )

            if any(self.has_worker(run_id, nid) for nid in nodes):
                raise InvariantViolationError("Workers still own this run")
            cleaned: list[str] = []
            # Remove deepest descendants first, root last
            ordered = sorted(nodes.values(), key=lambda n: n.depth, reverse=True)
            for node in ordered:
                try:
                    self.worktrees.remove_worktree(
                        run_id=run_id,
                        node_id=node.node_id,
                        delete_branch=delete_branches,
                        include_buffer=True,
                        merged_into=merged_into,
                    )
                except (GitWorktreeError, OSError, subprocess.SubprocessError) as exc:
                    if warnings is None:
                        raise
                    # The merge already succeeded. Report leftovers without retrying forcibly.
                    warnings[node.node_id] = str(exc)
                    continue
                cleaned.append(node.node_id)

            with self.store._write_tx() as conn:
                self.store._append_event(
                    conn,
                    run_id=run_id,
                    node_id="root",
                    event_type="RUN_CLEANED",
                    payload={"cleaned_nodes": cleaned, "delete_branches": delete_branches,
                             "cleanup_warnings": warnings or {}},
                )
            return cleaned
