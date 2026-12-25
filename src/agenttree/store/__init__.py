"""Store package interface for Stage 1 Packet A (SQLite tree & event store)."""

from __future__ import annotations

from collections.abc import Sequence
from typing import Protocol

from agenttree.models import (
    AgentNode,
    ControlAction,
    EscalationEvent,
    NodeStatus,
    RunPolicy,
)


class TreeStore(Protocol):
    """Deterministic persistence boundary for Run state, nodes, and audit events."""

    def create_run(
        self,
        *,
        run_id: str,
        repo_root: str,
        base_branch: str,
        base_commit: str,
        policy: RunPolicy,
        root_node: AgentNode,
    ) -> None: ...

    def get_node(self, run_id: str, node_id: str) -> AgentNode | None: ...

    def list_nodes(self, run_id: str) -> dict[str, AgentNode]: ...

    def add_child_node(self, node: AgentNode) -> None: ...

    def transition_node(
        self,
        run_id: str,
        node_id: str,
        target_status: NodeStatus,
        *,
        reason: str = "",
        replanned: bool = False,
    ) -> AgentNode: ...

    def record_escalation(self, event: EscalationEvent) -> EscalationEvent: ...

    def apply_control_action(
        self,
        run_id: str,
        target_node_id: str,
        action: ControlAction,
        *,
        reason: str = "",
    ) -> Sequence[str]: ...


from agenttree.store.sqlite_store import (  # noqa: E402
    InvariantViolationError,
    NodeNotFoundError,
    RunNotFoundError,
    SQLiteTreeStore,
    StoreError,
)

__all__ = [
    "InvariantViolationError",
    "NodeNotFoundError",
    "RunNotFoundError",
    "SQLiteTreeStore",
    "StoreError",
    "TreeStore",
]
