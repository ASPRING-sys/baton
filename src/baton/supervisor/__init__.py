"""Public process supervision interfaces."""

from __future__ import annotations

from pathlib import Path
from typing import Protocol

from baton.models import AgentNode, ControlAction
from baton.supervisor.adapters import (
    AdapterConfigError,
    CodexAdapter,
    DshAdapter,
    DshProAdapter,
    MockAdapter,
    PreparedInvocation,
    get_adapter,
    is_codex_quota_exhausted,
)
from baton.supervisor.job_windows import (
    ManagedCommandOutput,
    ManagedProcessTree,
    is_pid_alive,
    run_managed_command,
)
from baton.supervisor.runner import ExecutionResult, TreeRuntime, generate_run_id


class AgentAdapter(Protocol):
    """Command and environment for headless execution."""

    name: str

    def build_command(self, node: AgentNode, worktree_path: Path, prompt: str) -> list[str]: ...

    def build_env(self, node: AgentNode, base_env: dict[str, str]) -> dict[str, str]: ...


class ProcessSupervisor(Protocol):
    """OS-backed process tree supervisor (Windows Job Object on win32)."""

    def start_node(
        self,
        node: AgentNode,
        worktree_path: Path,
        prompt: str,
    ) -> int: ...

    def signal_subtree(
        self,
        run_id: str,
        node_ids_bottom_up: tuple[str, ...],
        action: ControlAction,
    ) -> None: ...

    def is_running(self, run_id: str, node_id: str) -> bool: ...


__all__ = [
    "AdapterConfigError",
    "AgentAdapter",
    "CodexAdapter",
    "DshAdapter",
    "DshProAdapter",
    "ExecutionResult",
    "ManagedCommandOutput",
    "ManagedProcessTree",
    "MockAdapter",
    "PreparedInvocation",
    "ProcessSupervisor",
    "TreeRuntime",
    "generate_run_id",
    "get_adapter",
    "is_codex_quota_exhausted",
    "is_pid_alive",
    "run_managed_command",
]
