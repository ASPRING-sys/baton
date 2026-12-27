"""Worktree & Merge Buffer engine interface for Stage 1 Packet B."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

from baton.models import NodeContract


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


class WorktreeManager(Protocol):
    """Git Worktree isolation and hierarchical Merge Buffer boundary."""

    def create_node_worktree(
        self,
        *,
        run_id: str,
        node_id: str,
        base_ref: str,
    ) -> WorktreeInfo: ...

    def ensure_merge_buffer(
        self,
        *,
        run_id: str,
        parent_node_id: str,
        base_ref: str,
    ) -> WorktreeInfo: ...

    def merge_child_to_parent_buffer(
        self,
        *,
        run_id: str,
        parent_node_id: str,
        child_node_id: str,
        child_branch: str,
        child_base_commit: str,
        contract: NodeContract,
    ) -> MergeResult: ...

    def rollback_buffer_to_savepoint(
        self,
        *,
        run_id: str,
        parent_node_id: str,
        savepoint_commit: str,
    ) -> None: ...

    def remove_worktree(
        self,
        *,
        run_id: str,
        node_id: str,
        delete_branch: bool = False,
        include_buffer: bool = False,
        merged_into: str | None = None,
    ) -> None: ...


from baton.worktree.git_manager import (  # noqa: E402
    GitWorktreeError,
    GitWorktreeManager,
    WorktreeStats,
)

__all__ = [
    "GitWorktreeError",
    "GitWorktreeManager",
    "MergeResult",
    "WorktreeInfo",
    "WorktreeManager",
    "WorktreeStats",
]
