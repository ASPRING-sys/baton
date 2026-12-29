"""Public worktree and merge buffer interfaces."""

from __future__ import annotations

from pathlib import Path
from typing import Protocol

from baton.models import NodeContract
from baton.worktree.git_manager import (
    GitWorktreeError,
    GitWorktreeManager,
    MergeResult,
    WorktreeInfo,
    WorktreeStats,
)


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


__all__ = [
    "GitWorktreeError",
    "GitWorktreeManager",
    "MergeResult",
    "WorktreeInfo",
    "WorktreeManager",
    "WorktreeStats",
]
