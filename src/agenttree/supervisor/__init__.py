"""Process supervisor and heterogeneous adapter interfaces for Stage 1 Packet C."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

from agenttree.models import AgentNode, ControlAction


@dataclass(frozen=True, slots=True)
class ExecutionResult:
    node_id: str
    exit_code: int
    stdout_tail: str
    stderr_tail: str
    timed_out: bool = False
    cancelled: bool = False


class AgentAdapter(Protocol):
    """Uniform adapter for Mock, Codex CLI, and DSH NEXT headless execution."""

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


from agenttree.supervisor.adapters import (  # noqa: E402
    AdapterConfigError,
    CodexAdapter,
    DshAdapter,
    DshProAdapter,
    MockAdapter,
    PreparedInvocation,
    get_adapter,
    is_codex_quota_exhausted,
)
from agenttree.supervisor.job_windows import (  # noqa: E402
    ManagedCommandOutput,
    ManagedProcessTree,
    is_pid_alive,
    run_managed_command,
)
from agenttree.supervisor.runner import TreeRuntime, generate_run_id  # noqa: E402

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
