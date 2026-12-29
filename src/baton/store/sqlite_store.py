"""SQLite-backed deterministic TreeStore, event log, and passive telemetry persistence.

Implements Stage 1 Packet A under docs/PROTOCOL.md:
- WAL mode (set once on init), busy_timeout set BEFORE writes, foreign keys ON,
  and BEGIN IMMEDIATE write transactions to eliminate check-then-act races.
- Every state mutation is guarded by pure rules in `baton.state_machine`.
"""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from baton.metrics import NodeTelemetry
from baton.models import (
    AgentNode,
    ControlAction,
    DSH_SUPPORTED_EFFORTS,
    EffortLevel,
    EscalationEvent,
    HandoffRecord,
    ModelKind,
    NodeContract,
    NodeRole,
    NodeStatus,
    RunPolicy,
)
from baton.state_machine import (
    TERMINAL_STATUSES,
    can_transition,
    compute_prune_plan,
    get_ancestors,
    route_escalation,
    validate_spawn,
)

VALID_MERGE_STATUSES: frozenset[str] = frozenset(
    {"MERGED", "SCOPE_VIOLATION", "MERGE_CONFLICT", "VERIFY_FAILED"}
)


class StoreError(RuntimeError):
    """Base error raised for contract/invariant violations in TreeStore."""


class RunNotFoundError(StoreError):
    """Raised when a target run_id does not exist."""


class NodeNotFoundError(StoreError):
    """Raised when a target node_id does not exist in a run."""


class InvariantViolationError(StoreError):
    """Raised when a write violates PROTOCOL.md state machine or spawn invariants."""


SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS runs (
    run_id TEXT PRIMARY KEY,
    repo_root TEXT NOT NULL,
    base_branch TEXT NOT NULL,
    base_commit TEXT NOT NULL,
    workflow_version TEXT NOT NULL DEFAULT 'v0.1',
    repo_code_bytes INTEGER NOT NULL DEFAULT 0,
    policy_json TEXT NOT NULL,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS nodes (
    run_id TEXT NOT NULL,
    node_id TEXT NOT NULL,
    parent_id TEXT,
    depth INTEGER NOT NULL,
    role TEXT NOT NULL,
    model TEXT NOT NULL,
    effort TEXT,
    status TEXT NOT NULL,
    terminating INTEGER NOT NULL DEFAULT 0,
    dirty_worktree INTEGER NOT NULL DEFAULT 0,
    can_escalate_root INTEGER NOT NULL DEFAULT 0,
    retry_count INTEGER NOT NULL DEFAULT 0,
    worktree_path TEXT,
    work_branch TEXT,
    buffer_branch TEXT,
    base_commit TEXT,
    contract_json TEXT NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (run_id, node_id),
    FOREIGN KEY (run_id) REFERENCES runs(run_id) ON DELETE CASCADE,
    FOREIGN KEY (run_id, parent_id) REFERENCES nodes(run_id, node_id)
);

CREATE TABLE IF NOT EXISTS events (
    seq INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id TEXT NOT NULL,
    node_id TEXT,
    event_type TEXT NOT NULL,
    payload_json TEXT NOT NULL,
    created_at TEXT NOT NULL,
    FOREIGN KEY (run_id) REFERENCES runs(run_id) ON DELETE CASCADE
);

CREATE INDEX IF NOT EXISTS idx_events_run_seq ON events(run_id, seq);

CREATE TABLE IF NOT EXISTS pending_merges (
    run_id TEXT NOT NULL,
    parent_node_id TEXT NOT NULL,
    child_node_id TEXT NOT NULL,
    savepoint_commit TEXT NOT NULL,
    PRIMARY KEY (run_id, parent_node_id),
    FOREIGN KEY (run_id, child_node_id) REFERENCES nodes(run_id, node_id)
);

CREATE TABLE IF NOT EXISTS model_cooldowns (
    run_id TEXT NOT NULL REFERENCES runs(run_id) ON DELETE CASCADE,
    model TEXT NOT NULL,
    expires_at REAL NOT NULL,
    PRIMARY KEY (run_id, model)
);

CREATE TABLE IF NOT EXISTS merges (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id TEXT NOT NULL,
    parent_node_id TEXT NOT NULL,
    child_node_id TEXT NOT NULL,
    status TEXT NOT NULL,
    merge_commit TEXT,
    savepoint_commit TEXT,
    details_json TEXT NOT NULL,
    created_at TEXT NOT NULL,
    FOREIGN KEY (run_id) REFERENCES runs(run_id) ON DELETE CASCADE,
    FOREIGN KEY (run_id, parent_node_id) REFERENCES nodes(run_id, node_id),
    FOREIGN KEY (run_id, child_node_id) REFERENCES nodes(run_id, node_id)
);

CREATE TABLE IF NOT EXISTS telemetry (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id TEXT NOT NULL,
    node_id TEXT NOT NULL,
    attempt INTEGER NOT NULL,
    payload_json TEXT NOT NULL,
    recorded_at TEXT NOT NULL,
    FOREIGN KEY (run_id) REFERENCES runs(run_id) ON DELETE CASCADE,
    FOREIGN KEY (run_id, node_id) REFERENCES nodes(run_id, node_id)
);

CREATE INDEX IF NOT EXISTS idx_telemetry_run ON telemetry(run_id, id);

CREATE TABLE IF NOT EXISTS handoffs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    handoff_id TEXT NOT NULL UNIQUE,
    run_id TEXT NOT NULL,
    node_id TEXT NOT NULL,
    payload_json TEXT NOT NULL,
    created_at TEXT NOT NULL,
    FOREIGN KEY (run_id) REFERENCES runs(run_id) ON DELETE CASCADE,
    FOREIGN KEY (run_id, node_id) REFERENCES nodes(run_id, node_id)
);

CREATE INDEX IF NOT EXISTS idx_handoffs_run_node ON handoffs(run_id, node_id, id);
"""


def _utc_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


class SQLiteTreeStore:
    """Thread-safe SQLite implementation of the Baton TreeStore protocol."""

    def __init__(self, db_path: str | Path) -> None:
        self.db_path = Path(db_path).resolve()
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        with self._read_conn() as conn:
            conn.execute("PRAGMA journal_mode=WAL;")
            conn.executescript(SCHEMA_SQL)

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(
            str(self.db_path),
            timeout=10.0,
            isolation_level=None,  # Explicit transaction control
            check_same_thread=False,
        )
        conn.row_factory = sqlite3.Row
        # Always configure busy_timeout BEFORE any write/pragma that may lock
        conn.execute("PRAGMA busy_timeout=5000;")
        conn.execute("PRAGMA foreign_keys=ON;")
        return conn

    @contextmanager
    def _read_conn(self) -> Iterator[sqlite3.Connection]:
        conn = self._connect()
        try:
            yield conn
        finally:
            conn.close()

    @contextmanager
    def _write_tx(self) -> Iterator[sqlite3.Connection]:
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE;")
            yield conn
            conn.execute("COMMIT;")
        except Exception:
            try:
                if conn.in_transaction:
                    conn.execute("ROLLBACK;")
            except sqlite3.Error:
                pass  # Never mask original exception
            raise
        finally:
            conn.close()

    @staticmethod
    def _row_to_node(row: sqlite3.Row) -> AgentNode:
        return AgentNode(
            node_id=row["node_id"],
            run_id=row["run_id"],
            parent_id=row["parent_id"],
            depth=row["depth"],
            role=NodeRole(row["role"]),
            model=ModelKind(row["model"]),
            effort=EffortLevel(row["effort"]) if row["effort"] else None,
            status=NodeStatus(row["status"]),
            terminating=bool(row["terminating"]),
            dirty_worktree=bool(row["dirty_worktree"]),
            can_escalate_root=bool(row["can_escalate_root"]),
            retry_count=row["retry_count"],
            worktree_path=row["worktree_path"],
            work_branch=row["work_branch"],
            buffer_branch=row["buffer_branch"],
            base_commit=row["base_commit"],
            contract=NodeContract.model_validate_json(row["contract_json"]),
            created_at=datetime.fromisoformat(row["created_at"]),
            updated_at=datetime.fromisoformat(row["updated_at"]),
        )

    @staticmethod
    def _append_event(
        conn: sqlite3.Connection,
        *,
        run_id: str,
        node_id: str | None,
        event_type: str,
        payload: dict[str, Any],
    ) -> int:
        cur = conn.execute(
            """
            INSERT INTO events (run_id, node_id, event_type, payload_json, created_at)
            VALUES (?, ?, ?, ?, ?)
            """,
            (
                run_id,
                node_id,
                event_type,
                json.dumps(payload, ensure_ascii=False, sort_keys=True),
                _utc_iso(),
            ),
        )
        return int(cur.lastrowid or 0)

    def _get_policy_in_tx(self, conn: sqlite3.Connection, run_id: str) -> RunPolicy:
        row = conn.execute(
            "SELECT policy_json FROM runs WHERE run_id = ?",
            (run_id,),
        ).fetchone()
        if row is None:
            raise RunNotFoundError(f"Run {run_id!r} not found")
        return RunPolicy.model_validate_json(row["policy_json"])

    def _list_nodes_in_tx(
        self, conn: sqlite3.Connection, run_id: str
    ) -> dict[str, AgentNode]:
        rows = conn.execute(
            "SELECT * FROM nodes WHERE run_id = ? ORDER BY depth ASC, node_id ASC",
            (run_id,),
        ).fetchall()
        return {row["node_id"]: self._row_to_node(row) for row in rows}

    def create_run(
        self,
        *,
        run_id: str,
        repo_root: str,
        base_branch: str,
        base_commit: str,
        policy: RunPolicy,
        root_node: AgentNode,
        workflow_version: str = "v0.1",
        repo_code_bytes: int = 0,
    ) -> None:
        if root_node.run_id != run_id:
            raise InvariantViolationError(
                f"root_node.run_id ({root_node.run_id!r}) != run_id ({run_id!r})"
            )
        if root_node.role != NodeRole.ROOT or root_node.node_id != "root":
            raise InvariantViolationError("Initial node must be ROOT with node_id='root'")
        if root_node.status not in (NodeStatus.PENDING, NodeStatus.RUNNING):
            raise InvariantViolationError(
                f"ROOT node must initialize in PENDING or RUNNING, got {root_node.status.value}"
            )

        now = _utc_iso()
        with self._write_tx() as conn:
            conn.execute(
                """
                INSERT INTO runs (
                    run_id, repo_root, base_branch, base_commit,
                    workflow_version, repo_code_bytes, policy_json, created_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    run_id,
                    repo_root,
                    base_branch,
                    base_commit,
                    workflow_version,
                    repo_code_bytes,
                    policy.model_dump_json(),
                    now,
                ),
            )
            self._insert_node_row(conn, root_node)
            self._append_event(
                conn,
                run_id=run_id,
                node_id="root",
                event_type="RUN_CREATED",
                payload={
                    "repo_root": repo_root,
                    "base_branch": base_branch,
                    "base_commit": base_commit,
                    "root_model": root_node.model.value,
                    "workflow_version": workflow_version,
                },
            )

    @staticmethod
    def _insert_node_row(conn: sqlite3.Connection, node: AgentNode) -> None:
        conn.execute(
            """
            INSERT INTO nodes (
                run_id, node_id, parent_id, depth, role, model, effort,
                status, terminating, dirty_worktree, can_escalate_root, retry_count,
                worktree_path, work_branch, buffer_branch, base_commit, contract_json,
                created_at, updated_at
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                node.run_id,
                node.node_id,
                node.parent_id,
                node.depth,
                node.role.value,
                node.model.value,
                node.effort.value if node.effort else None,
                node.status.value,
                int(node.terminating),
                int(node.dirty_worktree),
                int(node.can_escalate_root),
                node.retry_count,
                node.worktree_path,
                node.work_branch,
                node.buffer_branch,
                node.base_commit,
                node.contract.model_dump_json(),
                node.created_at.isoformat(),
                node.updated_at.isoformat(),
            ),
        )

    def get_run_meta(self, run_id: str) -> dict[str, Any] | None:
        with self._read_conn() as conn:
            row = conn.execute(
                "SELECT * FROM runs WHERE run_id = ?",
                (run_id,),
            ).fetchone()
            if row is None:
                return None
            return {
                "run_id": row["run_id"],
                "repo_root": row["repo_root"],
                "base_branch": row["base_branch"],
                "base_commit": row["base_commit"],
                "workflow_version": row["workflow_version"],
                "repo_code_bytes": row["repo_code_bytes"],
                "policy": RunPolicy.model_validate_json(row["policy_json"]),
                "created_at": row["created_at"],
            }

    def get_node(self, run_id: str, node_id: str) -> AgentNode | None:
        with self._read_conn() as conn:
            row = conn.execute(
                "SELECT * FROM nodes WHERE run_id = ? AND node_id = ?",
                (run_id, node_id),
            ).fetchone()
            return self._row_to_node(row) if row is not None else None

    def list_nodes(self, run_id: str) -> dict[str, AgentNode]:
        with self._read_conn() as conn:
            return self._list_nodes_in_tx(conn, run_id)

    def add_child_node(self, node: AgentNode) -> None:
        if node.parent_id is None:
            raise InvariantViolationError("Child node must have a parent_id")
        if node.status != NodeStatus.PENDING:
            raise InvariantViolationError(
                f"Newly spawned child node must start in PENDING, got {node.status.value}"
            )
        if node.terminating:
            raise InvariantViolationError("Newly spawned child node cannot be terminating")

        with self._write_tx() as conn:
            policy = self._get_policy_in_tx(conn, node.run_id)
            parent_row = conn.execute(
                "SELECT * FROM nodes WHERE run_id = ? AND node_id = ?",
                (node.run_id, node.parent_id),
            ).fetchone()
            if parent_row is None:
                raise NodeNotFoundError(
                    f"Parent node {node.parent_id!r} not found in run {node.run_id!r}"
                )
            parent = self._row_to_node(parent_row)
            if node.depth != parent.depth + 1:
                raise InvariantViolationError(
                    f"Child depth {node.depth} must equal parent.depth + 1 ({parent.depth + 1})"
                )

            ok, reason = validate_spawn(
                parent,
                node.contract,
                policy,
                child_role=node.role,
            )
            if not ok:
                raise InvariantViolationError(reason)

            # Enforce DAG depends_on references exist in the same run (no self-dependency)
            if node.contract.depends_on:
                if node.node_id in node.contract.depends_on:
                    raise InvariantViolationError("Node cannot depend on itself")
                existing = self._list_nodes_in_tx(conn, node.run_id)
                missing_deps = [d for d in node.contract.depends_on if d not in existing]
                if missing_deps:
                    raise InvariantViolationError(
                        f"Unknown depends_on node_ids: {missing_deps!r}"
                    )

            try:
                self._insert_node_row(conn, node)
            except sqlite3.IntegrityError as exc:
                raise InvariantViolationError(
                    f"Failed to insert child node {node.node_id!r}: {exc}"
                ) from exc

            self._append_event(
                conn,
                run_id=node.run_id,
                node_id=node.node_id,
                event_type="NODE_SPAWNED",
                payload={
                    "parent_id": node.parent_id,
                    "role": node.role.value,
                    "model": node.model.value,
                    "effort": node.effort.value if node.effort else None,
                    "depth": node.depth,
                    "allowed_paths": node.contract.allowed_paths,
                },
            )

    def update_node_worktree(
        self,
        run_id: str,
        node_id: str,
        *,
        worktree_path: str | None = None,
        work_branch: str | None = None,
        buffer_branch: str | None = None,
        base_commit: str | None = None,
    ) -> AgentNode:
        with self._write_tx() as conn:
            row = conn.execute(
                "SELECT * FROM nodes WHERE run_id = ? AND node_id = ?",
                (run_id, node_id),
            ).fetchone()
            if row is None:
                raise NodeNotFoundError(f"Node {node_id!r} not found in run {run_id!r}")
            now = _utc_iso()
            conn.execute(
                """
                UPDATE nodes
                SET worktree_path = COALESCE(?, worktree_path),
                    work_branch = COALESCE(?, work_branch),
                    buffer_branch = COALESCE(?, buffer_branch),
                    base_commit = COALESCE(?, base_commit),
                    updated_at = ?
                WHERE run_id = ? AND node_id = ?
                """,
                (worktree_path, work_branch, buffer_branch, base_commit, now, run_id, node_id),
            )
            updated = conn.execute(
                "SELECT * FROM nodes WHERE run_id = ? AND node_id = ?",
                (run_id, node_id),
            ).fetchone()
            return self._row_to_node(updated)

    def transition_node(
        self,
        run_id: str,
        node_id: str,
        target_status: NodeStatus,
        *,
        reason: str = "",
        replanned: bool = False,
    ) -> AgentNode:
        with self._write_tx() as conn:
            return self._transition_in_tx(conn, run_id, node_id, target_status, reason, replanned)

    def _transition_in_tx(self, conn: sqlite3.Connection, run_id: str, node_id: str,
                          target_status: NodeStatus, reason: str, replanned: bool = False) -> AgentNode:
        row = conn.execute(
            "SELECT * FROM nodes WHERE run_id = ? AND node_id = ?",
            (run_id, node_id),
        ).fetchone()
        if row is None:
            raise NodeNotFoundError(f"Node {node_id!r} not found in run {run_id!r}")
        node = self._row_to_node(row)

        ok, msg = can_transition(
            node.status,
            target_status,
            retry_count=node.retry_count,
            max_retries=node.contract.max_retries,
            replanned=replanned,
        )
        if not ok:
            raise InvariantViolationError(msg)

        new_retry = node.retry_count
        if node.status == NodeStatus.FAILED and target_status == NodeStatus.RUNNING:
            if not replanned:
                new_retry += 1

        new_terminating = node.terminating or (target_status == NodeStatus.CANCELLED)
        now = _utc_iso()
        conn.execute(
            """
            UPDATE nodes
            SET status = ?, retry_count = ?, terminating = ?, updated_at = ?
            WHERE run_id = ? AND node_id = ?
            """,
            (
                target_status.value,
                new_retry,
                int(new_terminating),
                now,
                run_id,
                node_id,
            ),
        )
        self._append_event(
            conn,
            run_id=run_id,
            node_id=node_id,
            event_type="NODE_TRANSITION",
            payload={
                "from": node.status.value,
                "to": target_status.value,
                "retry_count": new_retry,
                "replanned": replanned,
                "reason": reason,
            },
        )
        updated = conn.execute(
            "SELECT * FROM nodes WHERE run_id = ? AND node_id = ?",
            (run_id, node_id),
        ).fetchone()
        return self._row_to_node(updated)

    def record_escalation(self, event: EscalationEvent) -> EscalationEvent:
        with self._write_tx() as conn:
            policy = self._get_policy_in_tx(conn, event.run_id)
            nodes = self._list_nodes_in_tx(conn, event.run_id)
            if event.source_node_id not in nodes:
                raise NodeNotFoundError(
                    f"Escalation source {event.source_node_id!r} not found in run {event.run_id!r}"
                )

            # A resolution is keyed by run and event ID, even across restarts.
            if conn.execute(
                """SELECT 1 FROM events WHERE run_id = ? AND event_type = 'ESCALATION_RECORDED'
                   AND json_extract(payload_json, '$.escalation.event_id') = ? LIMIT 1""",
                (event.run_id, event.event_id),
            ).fetchone():
                raise InvariantViolationError("Duplicate escalation event ID")
            decision = route_escalation(nodes, event, policy)
            now = _utc_iso()

            # For L1-L3, source MUST transition to ESCALATED (reject if illegal!)
            source = nodes[event.source_node_id]
            if event.severity.value in ("L1", "L2", "L3") and source.status != NodeStatus.ESCALATED:
                ok, msg = can_transition(source.status, NodeStatus.ESCALATED)
                if not ok:
                    raise InvariantViolationError(
                        f"Cannot record {event.severity.value} escalation from {source.node_id!r}: {msg}"
                    )
                conn.execute(
                    "UPDATE nodes SET status = ?, updated_at = ? WHERE run_id = ? AND node_id = ?",
                    (NodeStatus.ESCALATED.value, now, event.run_id, source.node_id),
                )

            # For L4, atomically PAUSE every pausable active node in decision.pause_node_ids
            paused_now: list[str] = []
            for pause_nid in decision.pause_node_ids:
                conn.execute(
                    "UPDATE nodes SET status = ?, updated_at = ? WHERE run_id = ? AND node_id = ?",
                    (NodeStatus.PAUSED.value, now, event.run_id, pause_nid),
                )
                paused_now.append(pause_nid)

            enriched = event.model_copy(
                update={
                    "routed_target_id": decision.target_node_id,
                    "cc_node_ids": list(decision.cc_node_ids),
                    "auto_pause_scope": bool(paused_now),
                }
            )

            self._append_event(
                conn,
                run_id=event.run_id,
                node_id=event.source_node_id,
                event_type="ESCALATION_RECORDED",
                payload={
                    "escalation": enriched.model_dump(mode="json"),
                    "require_human_gate": decision.require_human_gate,
                    "grant_mutation_to_source": decision.grant_mutation_to_source,
                    "paused_nodes": paused_now,
                    "non_pausable_scope_nodes": list(decision.non_pausable_scope_ids),
                },
            )
            return enriched

    def apply_control_action(
        self,
        run_id: str,
        target_node_id: str,
        action: ControlAction,
        *,
        reason: str = "",
    ) -> tuple[str, ...]:
        with self._write_tx() as conn:
            self._get_policy_in_tx(conn, run_id)
            nodes = self._list_nodes_in_tx(conn, run_id)
            if target_node_id not in nodes:
                raise NodeNotFoundError(
                    f"Target node {target_node_id!r} not found in run {run_id!r}"
                )

            plan = compute_prune_plan(nodes, target_node_id, action)
            now = _utc_iso()

            if action in (ControlAction.CANCEL, ControlAction.KILL):
                mark_dirty = 1 if action == ControlAction.KILL else 0
                # 1. Lock top-down FIRST so no concurrent spawn can slip in
                for nid in plan.lock_top_down:
                    conn.execute(
                        "UPDATE nodes SET terminating = 1, updated_at = ? WHERE run_id = ? AND node_id = ?",
                        (now, run_id, nid),
                    )
                # 2. Mark CANCELLED bottom-up; KILL additionally flags dirty_worktree=1
                for nid in plan.affected_bottom_up:
                    conn.execute(
                        """
                        UPDATE nodes
                        SET status = ?, terminating = 1, dirty_worktree = MAX(dirty_worktree, ?), updated_at = ?
                        WHERE run_id = ? AND node_id = ?
                        """,
                        (NodeStatus.CANCELLED.value, mark_dirty, now, run_id, nid),
                    )
            elif action == ControlAction.PAUSE:
                for nid in plan.affected_bottom_up:
                    conn.execute(
                        "UPDATE nodes SET status = ?, updated_at = ? WHERE run_id = ? AND node_id = ?",
                        (NodeStatus.PAUSED.value, now, run_id, nid),
                    )
            elif action == ControlAction.REPLAN:
                for nid in plan.lock_top_down:
                    conn.execute(
                        "UPDATE nodes SET terminating = 1, updated_at = ? WHERE run_id = ? AND node_id = ?",
                        (now, run_id, nid),
                    )
                for nid in plan.affected_bottom_up:
                    conn.execute(
                        "UPDATE nodes SET status = ?, terminating = 1, updated_at = ? WHERE run_id = ? AND node_id = ?",
                        (NodeStatus.CANCELLED.value, now, run_id, nid),
                    )
                target = nodes[target_node_id]
                if target.status != NodeStatus.RUNNING:
                    ok, msg = can_transition(
                        target.status,
                        NodeStatus.RUNNING,
                        retry_count=target.retry_count,
                        max_retries=target.contract.max_retries,
                        replanned=True,
                    )
                    if not ok:
                        raise InvariantViolationError(
                            f"Cannot REPLAN target {target_node_id!r}: {msg}"
                        )
                    conn.execute(
                        "UPDATE nodes SET status = ?, terminating = 0, updated_at = ? WHERE run_id = ? AND node_id = ?",
                        (NodeStatus.RUNNING.value, now, run_id, target_node_id),
                    )

            self._append_event(
                conn,
                run_id=run_id,
                node_id=target_node_id,
                event_type="CONTROL_ACTION",
                payload={
                    "action": action.value,
                    "lock_top_down": list(plan.lock_top_down),
                    "affected_bottom_up": list(plan.affected_bottom_up),
                    "preserved_completed": list(plan.preserved_completed),
                    "skipped_non_pausable": list(plan.skipped_non_pausable),
                    "reason": reason,
                },
            )
            return plan.affected_bottom_up

    def pending_escalations(self, run_id: str) -> list[dict]:
        return [record["escalation"] for record in self.pending_decisions(run_id)]

    def pending_decisions(self, run_id: str, *, nodes: dict[str, AgentNode] | None = None) -> list[dict]:
        """Return unresolved non-L0 events in the order in which they were raised."""
        with self._read_conn() as conn:
            rows = conn.execute(
                """SELECT event_type, payload_json FROM events
                   WHERE run_id = ? AND event_type IN ('ESCALATION_RECORDED', 'ESCALATION_RESOLVED')
                   ORDER BY seq""",
                (run_id,),
            ).fetchall()
        pending = {}
        for row in rows:
            payload = json.loads(row["payload_json"])
            if row["event_type"] == "ESCALATION_RESOLVED":
                pending.pop(payload.get("event_id"), None)
                continue
            esc = payload["escalation"]
            if esc["severity"] == "L0":
                continue
            if nodes and pending and esc["severity"] == "L4":
                # An overlapping gate did not re-pause descendants already held by
                # an earlier gate. Carry those holds forward, never manual pauses.
                held = {n for p in pending.values() for n in p.get("paused_nodes", [])}
                scope = set(esc["scope"])
                payload["paused_nodes"] = sorted(set(payload.get("paused_nodes", [])) | {
                    n for n in held if n in nodes and (
                        n == esc["source_node_id"] or n in scope or scope.intersection(get_ancestors(nodes, n))
                    )
                })
            pending[esc["event_id"]] = payload
        return list(pending.values())

    def record_resolution(self, run_id: str, event_id: str, target: str, decision: str,
                          note: str, resume: list[str]) -> None:
        """The run lock serializes decisions. Resume and acknowledge in one transaction."""
        with self._write_tx() as conn:
            for nid in dict.fromkeys(resume):
                self._transition_in_tx(conn, run_id, nid, NodeStatus.RUNNING, f"human_gate:{event_id}")
            self._append_event(
                conn, run_id=run_id, node_id=target, event_type="ESCALATION_RESOLVED",
                payload={"event_id": event_id, "decision": decision, "target_node_id": target, "note": note},
            )

    def pending_merges(self, run_id: str) -> dict[str, tuple[str, str]]:
        """Map parent to (child, pre-merge HEAD), including interrupted trials."""
        with self._read_conn() as conn:
            rows = conn.execute("SELECT * FROM pending_merges WHERE run_id = ?", (run_id,))
            return {row["parent_node_id"]: (row["child_node_id"], row["savepoint_commit"]) for row in rows}

    @staticmethod
    def _verify_failed(conn: sqlite3.Connection, run_id: str, child: str) -> bool:
        row = conn.execute(
            """SELECT event_type, payload_json FROM events WHERE run_id=? AND node_id=?
               AND event_type IN ('NODE_TRANSITION','NODE_HANDOFF','NODE_EXEC_COMPLETED')
               ORDER BY seq DESC LIMIT 1""", (run_id, child),
        ).fetchone()
        if not row or row[0] != "NODE_TRANSITION":
            return False
        event = json.loads(row[1])
        return (event.get("from"), event.get("to"), event.get("reason")) == (
            "MERGING", "FAILED", "VERIFY_FAILED"
        )

    def can_retry_verify(self, run_id: str, child: str) -> bool:
        with self._read_conn() as conn:
            return self._verify_failed(conn, run_id, child)

    def begin_merge(
        self, run_id: str, parent: str, child: str, savepoint: str, *, retry_verify: bool = False,
    ) -> None:
        previous = "FAILED" if retry_verify else "READY_TO_MERGE"
        with self._write_tx() as conn:
            if retry_verify and not self._verify_failed(conn, run_id, child):
                raise InvariantViolationError("Only VERIFY_FAILED trials can be retried")
            changed = conn.execute(
                """UPDATE nodes SET status='MERGING', updated_at=?
                   WHERE run_id=? AND node_id=? AND parent_id=? AND status=?
                   AND terminating=0""", (_utc_iso(), run_id, child, parent, previous),
            )
            if not changed.rowcount:
                raise InvariantViolationError(f"{child} is not ready to merge")
            conn.execute("INSERT INTO pending_merges VALUES (?, ?, ?, ?)", (run_id, parent, child, savepoint))
            self._append_event(
                conn, run_id=run_id, node_id=child, event_type="NODE_TRANSITION",
                payload={"from": previous, "to": "MERGING", "savepoint_commit": savepoint,
                         "retry_verify": retry_verify},
            )

    def record_merge(
        self,
        *,
        run_id: str,
        parent_node_id: str,
        child_node_id: str,
        status: str,
        merge_commit: str | None = None,
        savepoint_commit: str | None = None,
        details: dict[str, Any] | None = None,
        finish_trial: bool = False,
    ) -> int:
        if status not in VALID_MERGE_STATUSES:
            raise InvariantViolationError(
                f"Invalid merge status {status!r}; expected one of {sorted(VALID_MERGE_STATUSES)}"
            )
        with self._write_tx() as conn:
            self._get_policy_in_tx(conn, run_id)
            nodes = self._list_nodes_in_tx(conn, run_id)
            if parent_node_id not in nodes:
                raise NodeNotFoundError(
                    f"Parent node {parent_node_id!r} not found in run {run_id!r}"
                )
            if child_node_id not in nodes:
                raise NodeNotFoundError(
                    f"Child node {child_node_id!r} not found in run {run_id!r}"
                )
            if nodes[child_node_id].parent_id != parent_node_id:
                raise InvariantViolationError(
                    f"Node {child_node_id!r} is not a direct child of {parent_node_id!r}"
                )

            now = _utc_iso()
            if finish_trial:
                cleared = conn.execute(
                    """DELETE FROM pending_merges WHERE run_id=? AND parent_node_id=?
                       AND child_node_id=? AND savepoint_commit=?""",
                    (run_id, parent_node_id, child_node_id, savepoint_commit),
                )
                if not cleared.rowcount:
                    raise InvariantViolationError("Missing or mismatched merge journal")
                current = nodes[child_node_id].status
                if current == NodeStatus.MERGING:
                    target = NodeStatus.COMPLETED if status == "MERGED" else NodeStatus.FAILED
                    conn.execute(
                        "UPDATE nodes SET status=?, updated_at=? WHERE run_id=? AND node_id=?",
                        (target.value, now, run_id, child_node_id),
                    )
                    self._append_event(
                        conn, run_id=run_id, node_id=child_node_id, event_type="NODE_TRANSITION",
                        payload={"from": current.value, "to": target.value, "reason": status},
                    )
                    if status == "MERGED" and details and details.get("retry_verify"):
                        # The provider ran once. Keep its metered usage and both trial records.
                        conn.execute(
                            """UPDATE telemetry SET payload_json=json_set(payload_json,
                               '$.outcome','ACCEPTED', '$.first_pass_auto_merged',json('false'),
                               '$.accepted_files_changed', ?, '$.accepted_lines_changed', ?)
                               WHERE run_id=? AND node_id=? AND attempt=?
                               AND json_extract(payload_json,'$.outcome')='ROLLED_BACK'""",
                            (details["files_changed"], details["lines_changed"], run_id,
                             child_node_id, nodes[child_node_id].retry_count + 1),
                        )
                elif status == "MERGED":
                    raise InvariantViolationError(f"Cannot accept merge from {current.value}")
            cur = conn.execute(
                """
                INSERT INTO merges (
                    run_id, parent_node_id, child_node_id, status,
                    merge_commit, savepoint_commit, details_json, created_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    run_id,
                    parent_node_id,
                    child_node_id,
                    status,
                    merge_commit,
                    savepoint_commit,
                    json.dumps(details or {}, ensure_ascii=False, sort_keys=True),
                    now,
                ),
            )
            self._append_event(
                conn,
                run_id=run_id,
                node_id=child_node_id,
                event_type="MERGE_RECORDED",
                payload={
                    "parent_node_id": parent_node_id,
                    "child_node_id": child_node_id,
                    "status": status,
                    "merge_commit": merge_commit,
                    "savepoint_commit": savepoint_commit,
                },
            )
            return int(cur.lastrowid or 0)

    def record_telemetry(self, telemetry: NodeTelemetry) -> int:
        with self._write_tx() as conn:
            self._get_policy_in_tx(conn, telemetry.run_id)
            row = conn.execute(
                "SELECT 1 FROM nodes WHERE run_id = ? AND node_id = ?",
                (telemetry.run_id, telemetry.node_id),
            ).fetchone()
            if row is None:
                raise NodeNotFoundError(
                    f"Telemetry node {telemetry.node_id!r} not found in run {telemetry.run_id!r}"
                )
            # Serialize terminal accounting across the process owner and remote pruning CLI.
            if telemetry.outcome != "IN_PROGRESS":
                previous = conn.execute(
                    """SELECT id FROM telemetry WHERE run_id=? AND node_id=? AND attempt=?
                       AND json_extract(payload_json, '$.outcome') != 'IN_PROGRESS' LIMIT 1""",
                    (telemetry.run_id, telemetry.node_id, telemetry.attempt),
                ).fetchone()
                if previous:
                    return int(previous["id"])
            cur = conn.execute(
                """
                INSERT INTO telemetry (run_id, node_id, attempt, payload_json, recorded_at)
                VALUES (?, ?, ?, ?, ?)
                """,
                (
                    telemetry.run_id,
                    telemetry.node_id,
                    telemetry.attempt,
                    telemetry.model_dump_json(),
                    telemetry.recorded_at.isoformat(),
                ),
            )
            return int(cur.lastrowid or 0)

    def list_telemetry(self, run_id: str) -> list[NodeTelemetry]:
        """Include completed work awaiting a verdict, even across CLI handoffs.

        Merge/cancellation telemetry supersedes the execution event for that attempt.
        Older execution events lack attribution. Rewind the node's handoffs to
        recover it without rewriting an existing database or its audit log.
        """
        with self._read_conn() as conn:
            conn.execute("BEGIN")
            records = [
                NodeTelemetry.model_validate_json(row[0])
                for row in conn.execute(
                    "SELECT payload_json FROM telemetry WHERE run_id=? ORDER BY id", (run_id,)
                )
            ]
            known = {(rec.node_id, rec.attempt) for rec in records}
            cursor = {
                row[0]: (row[1] + 1, row[2], row[3])
                for row in conn.execute(
                    "SELECT node_id, retry_count, model, effort FROM nodes WHERE run_id=?", (run_id,)
                )
            }
            pending = []
            handed_off = set()
            for nid, kind, raw, created in conn.execute(
                """SELECT node_id, event_type, payload_json, created_at FROM events
                   WHERE run_id=? AND event_type IN
                   ('NODE_EXEC_COMPLETED','NODE_HANDOFF','NODE_TRANSITION') ORDER BY seq DESC""",
                (run_id,),
            ):
                if nid not in cursor:
                    continue
                attempt, model, effort = cursor[nid]
                data = json.loads(raw)
                if kind == "NODE_HANDOFF":
                    handed_off.add(nid)
                    cursor[nid] = (attempt - 1, data["from_model"], data.get("from_effort"))
                    continue
                if kind == "NODE_TRANSITION":
                    if "retry_count" in data:
                        cursor[nid] = (data["retry_count"] + 1, model, effort)
                    continue
                attempt = data.get("attempt", attempt)
                if (nid, attempt) in known:
                    continue
                known.add((nid, attempt))
                pending.append(NodeTelemetry(
                    run_id=run_id, node_id=nid, attempt=attempt,
                    model=data.get("model", model), effort=data.get("effort", effort),
                    outcome="HANDED_OFF" if nid in handed_off else "IN_PROGRESS",
                    recorded_at=created,
                    prompt_bytes=data.get("prompt_bytes", 0),
                    context_bytes=data.get("context_bytes", 0),
                    output_bytes=data.get("output_bytes", 0),
                    duration_ms=data.get("duration_ms", 0),
                    measured_input_tokens=data.get("measured_input_tokens"),
                    measured_output_tokens=data.get("measured_output_tokens"),
                    measured_cache_read_tokens=data.get("measured_cache_read_tokens"),
                ))
            return records + pending[::-1]

    def record_handoff(self, record: HandoffRecord) -> AgentNode:
        """Atomically switch a node's active model/effort in-place and audit the handoff."""
        if record.to_model.harness == "dsh" and record.to_effort is not None:
            if record.to_effort not in DSH_SUPPORTED_EFFORTS:
                raise InvariantViolationError(
                    f"DSH does not support effort={record.to_effort.value!r}"
                )
        with self._write_tx() as conn:
            self._get_policy_in_tx(conn, record.run_id)
            row = conn.execute(
                "SELECT * FROM nodes WHERE run_id = ? AND node_id = ?",
                (record.run_id, record.node_id),
            ).fetchone()
            if row is None:
                raise NodeNotFoundError(
                    f"Node {record.node_id!r} not found in run {record.run_id!r}"
                )
            node = self._row_to_node(row)
            if node.status in TERMINAL_STATUSES:
                raise InvariantViolationError(
                    f"Cannot hand off terminal node {record.node_id!r} in status {node.status.value}"
                )
            if node.terminating:
                raise InvariantViolationError(
                    f"Cannot hand off terminating node {record.node_id!r}"
                )

            now = _utc_iso()
            # If node was FAILED or PAUSED (e.g. quota exhausted), resume to RUNNING upon handoff
            next_status = node.status
            if node.status in (
                NodeStatus.FAILED, NodeStatus.PAUSED, NodeStatus.ESCALATED,
                NodeStatus.READY_TO_MERGE, NodeStatus.WAITING_CHILDREN,
            ):
                next_status = NodeStatus.RUNNING

            # Always advance retry_count on handoff so successor telemetry gets a distinct attempt slot
            next_retry = node.retry_count + 1

            conn.execute(
                """
                UPDATE nodes
                SET model = ?, effort = ?, status = ?, retry_count = ?, updated_at = ?
                WHERE run_id = ? AND node_id = ?
                """,
                (
                    record.to_model.value,
                    record.to_effort.value if record.to_effort else None,
                    next_status.value,
                    next_retry,
                    now,
                    record.run_id,
                    record.node_id,
                ),
            )
            conn.execute(
                """
                INSERT INTO handoffs (handoff_id, run_id, node_id, payload_json, created_at)
                VALUES (?, ?, ?, ?, ?)
                """,
                (
                    record.handoff_id,
                    record.run_id,
                    record.node_id,
                    record.model_dump_json(),
                    record.created_at.isoformat(),
                ),
            )
            self._append_event(
                conn,
                run_id=record.run_id,
                node_id=record.node_id,
                event_type="NODE_HANDOFF",
                payload=record.model_dump(mode="json"),
            )
            updated = conn.execute(
                "SELECT * FROM nodes WHERE run_id = ? AND node_id = ?",
                (record.run_id, record.node_id),
            ).fetchone()
            return self._row_to_node(updated)

    def list_handoffs(self, run_id: str, node_id: str | None = None) -> list[HandoffRecord]:
        with self._read_conn() as conn:
            if node_id is not None:
                rows = conn.execute(
                    "SELECT payload_json FROM handoffs WHERE run_id = ? AND node_id = ? ORDER BY id ASC",
                    (run_id, node_id),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT payload_json FROM handoffs WHERE run_id = ? ORDER BY id ASC",
                    (run_id,),
                ).fetchall()
            return [HandoffRecord.model_validate_json(r["payload_json"]) for r in rows]

    def usage_warnings(self, run_id: str) -> list[dict[str, Any]]:
        with self._read_conn() as conn:
            rows = conn.execute(
                """SELECT node_id, payload_json FROM events WHERE run_id=?
                   AND event_type='WORKER_USAGE_WARNING' ORDER BY seq""", (run_id,),
            )
            return [{"node_id": row[0], **json.loads(row[1])} for row in rows]

    def list_events(
        self,
        run_id: str,
        *,
        after_seq: int = 0,
        limit: int = 200,
    ) -> list[dict[str, Any]]:
        if after_seq < 0:
            raise ValueError("after_seq must be >= 0")
        bounded_limit = max(1, min(limit, 1000))
        with self._read_conn() as conn:
            rows = conn.execute(
                """
                SELECT seq, run_id, node_id, event_type, payload_json, created_at
                FROM events
                WHERE run_id = ? AND seq > ?
                ORDER BY seq ASC
                LIMIT ?
                """,
                (run_id, after_seq, bounded_limit),
            ).fetchall()
            return [
                {
                    "seq": row["seq"],
                    "run_id": row["run_id"],
                    "node_id": row["node_id"],
                    "event_type": row["event_type"],
                    "payload": json.loads(row["payload_json"]),
                    "created_at": row["created_at"],
                }
                for row in rows
            ]
