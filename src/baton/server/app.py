"""FastAPI REST & WebSocket Control Plane Server for Baton Parallel GUI (Stage 2)."""

from __future__ import annotations

import asyncio
import json
import secrets
import subprocess
from pathlib import Path
from typing import Annotated, Any, Literal
from urllib.parse import urlparse

from fastapi import FastAPI, HTTPException, Query, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, BeforeValidator, ConfigDict, Field, field_validator

from baton import __version__
from baton.catalog import registered_profiles, resolve_target
from baton.registry import default_target
from baton.handshake import clear_active_session, load_active_session
from baton.metrics import NodeTelemetry
from baton.models import (
    COMMIT_SHA_PATTERN,
    ControlAction,
    EffortLevel,
    EscalationErrorType,
    EscalationEvent,
    HandoffReason,
    ModelKind,
    NodeContract,
    NodeRole,
    NodeStatus,
    RequestedAction,
    RunPolicy,
    SeverityLevel,
    WriteMode,
    validate_node_id_str,
    validate_run_id_str,
)
from baton.state_machine import (
    TERMINAL_STATUSES,
    _patterns_may_overlap,
    can_transition,
    get_ancestors,
)
from baton.store import InvariantViolationError, NodeNotFoundError, RunNotFoundError
from baton.supervisor.adapters import AdapterConfigError
from baton.supervisor.runner import TreeRuntime
from baton.worktree import GitWorktreeError

STATIC_DIR = Path(__file__).resolve().parent / "static"
MAX_DIFF_BYTES = 65_536
LOCAL_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})


def _is_loopback_origin(origin: str) -> bool:
    try:
        parsed = urlparse(origin)
    except ValueError:
        return False
    return parsed.scheme in ("http", "https") and (parsed.hostname in LOCAL_LOOPBACK_HOSTS)


RegisteredTarget = Annotated[ModelKind, BeforeValidator(
    lambda value: resolve_target(value.value if isinstance(value, ModelKind) else str(value))
)]


class CreateRunRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    goal: str = Field(min_length=1, max_length=2000)
    root_agent: RegisteredTarget = ModelKind.ANTIGRAVITY
    workflow_version: str = Field(default=f"v{__version__}", min_length=1, max_length=40)
    verify_timeout_s: int | None = Field(default=None, gt=0)
    max_depth: int = Field(default=3, ge=1, le=8)
    max_parallel_codex: int = Field(default=2, ge=0, le=16)
    max_parallel_dsh: int = Field(default=4, ge=0, le=32)
    human_gate_levels: list[Literal["L1", "L2", "L3", "L4"]] = Field(
        default_factory=lambda: ["L3", "L4"]
    )
    runtime_url: str = Field(default="http://127.0.0.1:18731", max_length=200)

    @field_validator("runtime_url")
    @classmethod
    def _validate_loopback_runtime_url(cls, value: str) -> str:
        if not _is_loopback_origin(value):
            raise ValueError(f"runtime_url must target localhost/127.0.0.1, got: {value!r}")
        return value

    @field_validator("human_gate_levels")
    @classmethod
    def _ensure_l4_mandatory(
        cls, levels: list[Literal["L1", "L2", "L3", "L4"]]
    ) -> list[Literal["L1", "L2", "L3", "L4"]]:
        # PROTOCOL.md §3: L4 ALWAYS requires mandatory human gate
        dedup: list[Literal["L1", "L2", "L3", "L4"]] = list(dict.fromkeys(levels))
        if "L4" not in dedup:
            dedup.append("L4")
        return dedup


class SpawnChildRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    node_id: str
    role: NodeRole = NodeRole.LEAF
    model: RegisteredTarget = ModelKind.MOCK
    effort: EffortLevel | None = None
    title: str = Field(min_length=1, max_length=120)
    goal: str = Field(min_length=1, max_length=4000)
    prompt: str = Field(min_length=1, max_length=16000)
    allowed_paths: list[str] = Field(default_factory=list, max_length=64)
    forbidden_paths: list[str] = Field(default_factory=list, max_length=64)
    verify_cmd: str | None = Field(default=None, max_length=1000)
    write_mode: WriteMode = WriteMode.WORKTREE_WRITE
    max_retries: int = Field(default=1, ge=0, le=5)
    can_escalate_root: bool = False
    async_mode: bool = False


class ControlNodeRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    action: ControlAction
    reason: str = Field(default="", max_length=500)


class HandoffNodeRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    to_model: RegisteredTarget
    to_effort: EffortLevel | None = None
    reason: HandoffReason = HandoffReason.MANUAL_HANDOFF
    note: str = Field(default="", max_length=500)
    resume: bool = False


class EscalateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    source_node_id: str
    severity: SeverityLevel
    error_type: EscalationErrorType = EscalationErrorType.CONTRACT_VIOLATION
    scope: list[str] = Field(default_factory=list, max_length=64)
    summary: str = Field(min_length=1, max_length=2000)
    evidence_paths: list[str] = Field(default_factory=list, max_length=32)
    local_resolution_failed: bool = True
    requested_action: RequestedAction = RequestedAction.REPLAN


class ResolveEscalationRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    decision: Literal["APPROVE_CONTINUE", "REPLAN", "PAUSE", "CANCEL", "KILL", "DISMISS"]
    target_node_id: str | None = None
    note: str = Field(default="", max_length=500)


def _validate_run_id_or_400(run_id: str) -> str:
    try:
        return validate_run_id_str(run_id)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


def _validate_node_id_or_400(node_id: str) -> str:
    try:
        return validate_node_id_str(node_id)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


def _compute_sibling_overlaps(nodes: dict[str, Any]) -> dict[str, list[str]]:
    """Detect active sibling nodes whose allowed_paths overlap (amber edge warning in GUI)."""
    by_parent: dict[str, list[Any]] = {}
    for node in nodes.values():
        if node.parent_id is None or node.status in TERMINAL_STATUSES:
            continue
        by_parent.setdefault(node.parent_id, []).append(node)

    overlaps: dict[str, list[str]] = {nid: [] for nid in nodes}
    for siblings in by_parent.values():
        for i in range(len(siblings)):
            for j in range(i + 1, len(siblings)):
                a, b = siblings[i], siblings[j]
                paths_a = a.contract.allowed_paths or ["**"]
                paths_b = b.contract.allowed_paths or ["**"]
                hit = any(
                    _patterns_may_overlap(pa, pb)
                    for pa in paths_a
                    for pb in paths_b
                )
                if hit:
                    overlaps[a.node_id].append(b.node_id)
                    overlaps[b.node_id].append(a.node_id)
    return overlaps


def _get_latest_seq(runtime: TreeRuntime, run_id: str) -> int:
    with runtime.store._read_conn() as conn:
        row = conn.execute(
            "SELECT COALESCE(MAX(seq), 0) AS max_seq FROM events WHERE run_id = ?",
            (run_id,),
        ).fetchone()
        return int(row["max_seq"]) if row is not None else 0


def _list_pending_escalations(runtime: TreeRuntime, run_id: str) -> list[dict[str, Any]]:
    """Query all escalation/resolution events directly without 1000-row truncation."""
    with runtime.store._read_conn() as conn:
        rows = conn.execute(
            """
            SELECT seq, event_type, payload_json, created_at
            FROM events
            WHERE run_id = ? AND event_type IN ('ESCALATION_RECORDED', 'ESCALATION_RESOLVED')
            ORDER BY seq ASC
            """,
            (run_id,),
        ).fetchall()

    resolved_ids: set[str] = set()
    recorded: list[dict[str, Any]] = []
    for row in rows:
        payload = json.loads(row["payload_json"])
        if row["event_type"] == "ESCALATION_RESOLVED":
            eid = payload.get("event_id")
            if isinstance(eid, str):
                resolved_ids.add(eid)
        else:
            recorded.append(
                {
                    "seq": row["seq"],
                    "created_at": row["created_at"],
                    "payload": payload,
                }
            )

    pending: list[dict[str, Any]] = []
    for ev in recorded:
        esc = ev["payload"].get("escalation", {})
        eid = esc.get("event_id")
        if eid and esc.get("severity") != "L0" and eid not in resolved_ids:
            pending.append(
                {
                    "seq": ev["seq"],
                    "event_id": eid,
                    "created_at": ev["created_at"],
                    "require_human_gate": bool(ev["payload"].get("require_human_gate", False)),
                    "paused_nodes": ev["payload"].get("paused_nodes", []),
                    "escalation": esc,
                }
            )
    return pending


def _list_recent_node_events(runtime: TreeRuntime, run_id: str, node_id: str, limit: int = 40) -> list[dict[str, Any]]:
    with runtime.store._read_conn() as conn:
        rows = conn.execute(
            """
            SELECT seq, run_id, node_id, event_type, payload_json, created_at
            FROM events
            WHERE run_id = ? AND node_id = ?
            ORDER BY seq DESC
            LIMIT ?
            """,
            (run_id, node_id, limit),
        ).fetchall()
    return [
        {
            "seq": r["seq"],
            "run_id": r["run_id"],
            "node_id": r["node_id"],
            "event_type": r["event_type"],
            "payload": json.loads(r["payload_json"]),
            "created_at": r["created_at"],
        }
        for r in reversed(rows)
    ]


def _build_rich_tree_payload(runtime: TreeRuntime, run_id: str) -> dict[str, Any]:
    meta = runtime.store.get_run_meta(run_id)
    if meta is None:
        raise HTTPException(status_code=404, detail=f"Run {run_id!r} not found")

    nodes_map = runtime.store.list_nodes(run_id)
    overlaps = _compute_sibling_overlaps(nodes_map)
    pending_escalations = _list_pending_escalations(runtime, run_id)
    escalated_sources = {item["escalation"].get("source_node_id") for item in pending_escalations}
    all_handoffs = runtime.store.list_handoffs(run_id)
    handoffs_by_node: dict[str, list[dict[str, Any]]] = {}
    for ho in all_handoffs:
        handoffs_by_node.setdefault(ho.node_id, []).append(ho.model_dump(mode="json"))
    metrics = runtime.get_run_metrics(run_id)
    latest_seq = _get_latest_seq(runtime, run_id)

    rich_nodes: list[dict[str, Any]] = []
    for node in nodes_map.values():
        wt_stats: dict[str, Any] | None = None
        if node.worktree_path and Path(node.worktree_path).is_dir():
            base_ref = node.base_commit or str(meta["base_commit"])
            try:
                safe_wt = runtime.worktrees._assert_contained_path(Path(node.worktree_path))
                st = runtime.worktrees.get_worktree_stats(safe_wt, base_ref)
                wt_stats = {
                    "branch_name": st.branch_name,
                    "head_commit": st.head_commit[:8],
                    "files_changed": st.files_changed,
                    "insertions": st.insertions,
                    "deletions": st.deletions,
                    "is_dirty": st.is_dirty,
                }
            except Exception:
                wt_stats = None

        live = runtime.has_worker(run_id, node.node_id)

        node_tok = metrics.by_node.get(node.node_id)
        rich_nodes.append(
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
                "can_escalate_root": node.can_escalate_root,
                "retry_count": node.retry_count,
                "live_process": live,
                "worktree_path": node.worktree_path,
                "work_branch": node.work_branch,
                "buffer_branch": node.buffer_branch,
                "base_commit": node.base_commit[:8] if node.base_commit else None,
                "contract": node.contract.model_dump(mode="json"),
                "worktree_stats": wt_stats,
                "token_usage": node_tok.model_dump(mode="json")
                if node_tok is not None
                else {
                    "node_id": node.node_id,
                    "attempts": 0,
                    "rework_attempts": 0,
                    "input_tokens": 0,
                    "output_tokens": 0,
                    "total_tokens": 0,
                    "useful_tokens": 0,
                    "wasted_tokens": 0,
                    "is_measured": False,
                    "by_model": {},
                },
                "handoffs": handoffs_by_node.get(node.node_id, []),
                "sibling_overlaps": overlaps.get(node.node_id, []),
                "has_pending_escalation": node.node_id in escalated_sources,
                "updated_at": node.updated_at.isoformat(),
            }
        )

    return {
        "run_id": run_id,
        "repo_root": meta["repo_root"],
        "base_branch": meta["base_branch"],
        "base_commit": meta["base_commit"],
        "workflow_version": meta["workflow_version"],
        "policy": meta["policy"].model_dump(mode="json"),
        "latest_seq": latest_seq,
        "nodes": rich_nodes,
        "pending_escalations": pending_escalations,
        "metrics": metrics.model_dump(mode="json"),
    }


def _safe_git_output(args: list[str], cwd: Path, max_bytes: int = MAX_DIFF_BYTES) -> tuple[str, bool]:
    try:
        proc = subprocess.run(
            ["git", *args],
            cwd=str(cwd),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=15,
            check=False,
        )
    except subprocess.TimeoutExpired:
        return "[git command timed out after 15s]", True
    text = proc.stdout or ""
    raw = text.encode("utf-8", errors="replace")
    if len(raw) > max_bytes:
        return raw[:max_bytes].decode("utf-8", errors="ignore") + "\n... [diff truncated at 64 KiB]", True
    return text, False


def create_app(repo_root: str | Path, *, db_path: str | Path | None = None) -> FastAPI:
    """Create the FastAPI Control Plane & Parallel Worktree GUI application."""
    runtime = TreeRuntime(repo_root, db_path=db_path)

    app = FastAPI(
        title="Baton Control Plane & Parallel Worktree GUI",
        version=__version__,
    )
    app.state.runtime = runtime

    if STATIC_DIR.is_dir():
        app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")

    @app.get("/", include_in_schema=False)
    def index() -> FileResponse:
        index_html = STATIC_DIR / "index.html"
        if not index_html.is_file():
            raise HTTPException(status_code=404, detail="GUI static assets not found")
        return FileResponse(str(index_html))

    @app.get("/api/status")
    def api_status() -> dict[str, Any]:
        hs = load_active_session(runtime.repo_root)
        with runtime.store._read_conn() as conn:
            rows = conn.execute(
                """
                SELECT run_id, base_branch, workflow_version, created_at
                FROM runs
                ORDER BY created_at DESC
                LIMIT 50
                """
            ).fetchall()
        runs = [dict(r) for r in rows]
        return {
            "version": __version__,
            "repo_root": str(runtime.repo_root),
            "db_path": str(runtime.db_path),
            "active_session": hs.model_dump(mode="json") if hs is not None else None,
            "runs": runs,
            "model_labels": {p.target.value: p.display_name for p in registered_profiles()},
            "default_leaf": default_target("leaf"),
            "default_heavy": default_target("heavy"),
        }

    @app.get("/api/runs")
    def api_list_runs() -> list[dict[str, Any]]:
        with runtime.store._read_conn() as conn:
            rows = conn.execute(
                """
                SELECT run_id, repo_root, base_branch, base_commit, workflow_version, created_at
                FROM runs
                ORDER BY created_at DESC
                LIMIT 100
                """
            ).fetchall()
        return [dict(r) for r in rows]

    @app.post("/api/runs")
    def api_create_run(req: CreateRunRequest) -> dict[str, Any]:
        policy = RunPolicy(
            max_depth=req.max_depth,
            verify_timeout_s=req.verify_timeout_s,
            max_parallel_codex=req.max_parallel_codex,
            max_parallel_dsh=req.max_parallel_dsh,
            human_gate_levels=req.human_gate_levels,
        )
        try:
            hs = runtime.init_run(
                goal=req.goal,
                root_agent=ModelKind(req.root_agent),
                policy=policy,
                workflow_version=req.workflow_version,
                runtime_url=req.runtime_url,
                write_handshake=True,
            )
        except Exception as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return {
            "handshake": hs.model_dump(mode="json"),
            "tree": _build_rich_tree_payload(runtime, hs.run_id),
        }

    @app.get("/api/runs/{run_id}/tree")
    def api_get_tree(run_id: str) -> dict[str, Any]:
        rid = _validate_run_id_or_400(run_id)
        return _build_rich_tree_payload(runtime, rid)

    @app.get("/api/runs/{run_id}/nodes/{node_id}/diff")
    def api_get_node_diff(run_id: str, node_id: str) -> dict[str, Any]:
        rid = _validate_run_id_or_400(run_id)
        nid = _validate_node_id_or_400(node_id)
        node = runtime.store.get_node(rid, nid)
        if node is None:
            raise HTTPException(status_code=404, detail=f"Node {nid!r} not found")
        meta = runtime.store.get_run_meta(rid)
        assert meta is not None

        committed_diff = ""
        working_diff = ""
        status_short = ""
        truncated = False
        if node.worktree_path and Path(node.worktree_path).is_dir():
            wt_path = runtime.worktrees._assert_contained_path(Path(node.worktree_path))
            base_ref = node.base_commit or str(meta["base_commit"])
            if not COMMIT_SHA_PATTERN.match(base_ref):
                raise HTTPException(status_code=400, detail=f"Invalid base_commit SHA: {base_ref!r}")
            committed_diff, trunc1 = _safe_git_output(["diff", f"{base_ref}..HEAD", "--"], wt_path)
            working_diff, trunc2 = _safe_git_output(["diff", "--"], wt_path)
            status_short, trunc3 = _safe_git_output(["status", "--short"], wt_path, max_bytes=8192)
            truncated = trunc1 or trunc2 or trunc3

        node_events = _list_recent_node_events(runtime, rid, nid, limit=40)

        return {
            "run_id": rid,
            "node_id": nid,
            "status": node.status.value,
            "worktree_path": node.worktree_path,
            "work_branch": node.work_branch,
            "buffer_branch": node.buffer_branch,
            "contract": node.contract.model_dump(mode="json"),
            "status_short": status_short,
            "committed_diff": committed_diff,
            "working_diff": working_diff,
            "truncated": truncated,
            "events": node_events,
        }

    @app.post("/api/runs/{run_id}/nodes/{parent_id}/spawn")
    def api_spawn_child(run_id: str, parent_id: str, req: SpawnChildRequest) -> dict[str, Any]:
        rid = _validate_run_id_or_400(run_id)
        pid = _validate_node_id_or_400(parent_id)
        cid = _validate_node_id_or_400(req.node_id)
        contract = NodeContract(
            title=req.title,
            goal=req.goal,
            allowed_paths=req.allowed_paths,
            forbidden_paths=req.forbidden_paths,
            verify_cmd=req.verify_cmd,
            write_mode=req.write_mode,
            max_retries=req.max_retries,
        )
        try:
            if req.async_mode:
                node, _ = runtime.spawn_child_async(
                    run_id=rid,
                    parent_id=pid,
                    node_id=cid,
                    role=req.role,
                    model=req.model,
                    effort=req.effort,
                    contract=contract,
                    prompt=req.prompt,
                    can_escalate_root=req.can_escalate_root,
                    background_collect=True,
                )
                return {"node": node.model_dump(mode="json"), "async": True}
            node, exec_res = runtime.spawn_and_run(
                run_id=rid,
                parent_id=pid,
                node_id=cid,
                role=req.role,
                model=req.model,
                effort=req.effort,
                contract=contract,
                prompt=req.prompt,
                can_escalate_root=req.can_escalate_root,
            )
            return {
                "node": node.model_dump(mode="json"),
                "exit_code": exec_res.exit_code,
                "stdout_tail": exec_res.stdout_tail,
                "stderr_tail": exec_res.stderr_tail,
            }
        except (InvariantViolationError, NodeNotFoundError, RunNotFoundError, AdapterConfigError, GitWorktreeError) as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.post("/api/runs/{run_id}/nodes/{node_id}/merge")
    def api_merge_child(run_id: str, node_id: str) -> dict[str, Any]:
        rid = _validate_run_id_or_400(run_id)
        nid = _validate_node_id_or_400(node_id)
        try:
            res = runtime.merge_child(run_id=rid, child_node_id=nid)
        except (InvariantViolationError, NodeNotFoundError, RunNotFoundError, GitWorktreeError, RuntimeError) as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return {
            "status": res.status,
            "merge_commit": res.merge_commit,
            "savepoint_commit": res.savepoint_commit,
            "violating_files": list(res.violating_files),
            "conflict_files": list(res.conflict_files),
            "verify_exit_code": res.verify_exit_code,
            "verify_output_tail": res.verify_output_tail,
            "tree": _build_rich_tree_payload(runtime, rid),
        }

    @app.post("/api/runs/{run_id}/nodes/{node_id}/control")
    def api_control_node(run_id: str, node_id: str, req: ControlNodeRequest) -> dict[str, Any]:
        rid = _validate_run_id_or_400(run_id)
        nid = _validate_node_id_or_400(node_id)
        try:
            affected = runtime.prune_subtree(
                run_id=rid,
                target_node_id=nid,
                action=req.action,
                reason=req.reason,
            )
        except (InvariantViolationError, NodeNotFoundError, RunNotFoundError, RuntimeError) as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return {
            "action": req.action.value,
            "target_node_id": nid,
            "affected_bottom_up": list(affected),
            "tree": _build_rich_tree_payload(runtime, rid),
        }

    @app.post("/api/runs/{run_id}/nodes/{node_id}/handoff")
    def api_handoff_node(run_id: str, node_id: str, req: HandoffNodeRequest) -> dict[str, Any]:
        rid = _validate_run_id_or_400(run_id)
        nid = _validate_node_id_or_400(node_id)
        try:
            node, record, _ = runtime.handoff_node(
                run_id=rid,
                node_id=nid,
                to_model=req.to_model,
                to_effort=req.to_effort,
                reason=req.reason,
                note=req.note,
                resume_with_adapter=req.resume,
                background_resume=req.resume,
            )
        except (InvariantViolationError, NodeNotFoundError, RunNotFoundError, AdapterConfigError, RuntimeError) as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return {
            "node": node.model_dump(mode="json"),
            "handoff": record.model_dump(mode="json"),
            "resumed_in_background": req.resume,
            "tree": _build_rich_tree_payload(runtime, rid),
        }

    @app.post("/api/runs/{run_id}/escalations")
    def api_create_escalation(run_id: str, req: EscalateRequest) -> dict[str, Any]:
        rid = _validate_run_id_or_400(run_id)
        src = _validate_node_id_or_400(req.source_node_id)
        nodes = runtime.store.list_nodes(rid)
        if src not in nodes:
            raise HTTPException(status_code=404, detail=f"Source node {src!r} not found")

        validated_scope: list[str] = []
        for raw_sid in (req.scope or [src]):
            sid = _validate_node_id_or_400(raw_sid)
            if sid not in nodes:
                raise HTTPException(status_code=400, detail=f"Scope node {sid!r} not found in run")
            if sid not in validated_scope:
                validated_scope.append(sid)

        event = EscalationEvent(
            event_id=f"evt-{secrets.token_hex(6)}",
            run_id=rid,
            source_node_id=src,
            severity=req.severity,
            error_type=req.error_type,
            scope=validated_scope,
            summary=req.summary,
            evidence_paths=req.evidence_paths,
            local_resolution_failed=req.local_resolution_failed,
            requested_action=req.requested_action,
        )
        try:
            enriched = runtime.escalate(event)
        except (InvariantViolationError, NodeNotFoundError, RunNotFoundError) as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return {
            "escalation": enriched.model_dump(mode="json"),
            "tree": _build_rich_tree_payload(runtime, rid),
        }

    @app.post("/api/runs/{run_id}/escalations/{event_id}/resolve")
    def api_resolve_escalation(
        run_id: str, event_id: str, req: ResolveEscalationRequest
    ) -> dict[str, Any]:
        rid = _validate_run_id_or_400(run_id)
        if req.target_node_id == "":
            raise HTTPException(status_code=400, detail="target_node_id must not be empty string")

        # Serialize resolution per run to prevent concurrent double-resolution races
        with runtime._get_run_lock(rid):
            pending = _list_pending_escalations(runtime, rid)
            match = next((p for p in pending if p["event_id"] == event_id), None)
            if match is None:
                raise HTTPException(
                    status_code=404,
                    detail=f"Pending escalation {event_id!r} not found or already resolved",
                )

            esc = match["escalation"]
            source_id = str(esc["source_node_id"])
            target_id = (
                _validate_node_id_or_400(req.target_node_id)
                if req.target_node_id is not None
                else source_id
            )

            nodes = runtime.store.list_nodes(rid)
            if target_id not in nodes:
                raise HTTPException(status_code=404, detail=f"Target node {target_id!r} not found")

            # Ensure target_node_id belongs to the escalation's authority domain (source, scope, or ancestors)
            allowed_targets = {source_id, *esc.get("scope", []), *get_ancestors(nodes, source_id)}
            if target_id not in allowed_targets:
                raise HTTPException(
                    status_code=400,
                    detail=f"Target node {target_id!r} is outside escalation scope/ancestry",
                )

            try:
                if req.decision in ("REPLAN", "PAUSE", "CANCEL", "KILL"):
                    runtime.prune_subtree(
                        run_id=rid,
                        target_node_id=target_id,
                        action=ControlAction(req.decision),
                        reason=f"human_gate:{event_id} {req.note}".strip(),
                    )
                elif req.decision == "APPROVE_CONTINUE":
                    target_node = nodes[target_id]
                    # Only resume ESCALATED or PAUSED nodes (never bypass PENDING depends_on!)
                    if target_node.status not in (NodeStatus.ESCALATED, NodeStatus.PAUSED):
                        raise InvariantViolationError(
                            f"Cannot APPROVE_CONTINUE node {target_id!r} in status {target_node.status.value}"
                        )
                    runtime.store.transition_node(
                        rid,
                        target_id,
                        NodeStatus.RUNNING,
                        reason=f"human_gate_approved:{event_id}",
                    )
                    for paused_nid in match.get("paused_nodes", []):
                        p_node = runtime.store.get_node(rid, paused_nid)
                        if p_node is not None and p_node.status == NodeStatus.PAUSED:
                            runtime.store.transition_node(
                                rid,
                                paused_nid,
                                NodeStatus.RUNNING,
                                reason=f"human_gate_resumed:{event_id}",
                            )
                elif req.decision == "DISMISS":
                    # Do not strand source node in ESCALATED with zero pending gates
                    src_node = nodes[source_id]
                    if src_node.status == NodeStatus.ESCALATED and can_transition(
                        src_node.status, NodeStatus.RUNNING
                    )[0]:
                        runtime.store.transition_node(
                            rid,
                            source_id,
                            NodeStatus.RUNNING,
                            reason=f"human_gate_dismissed:{event_id}",
                        )
            except (InvariantViolationError, NodeNotFoundError, RunNotFoundError, RuntimeError) as exc:
                raise HTTPException(status_code=400, detail=str(exc)) from exc

            with runtime.store._write_tx() as conn:
                runtime.store._append_event(
                    conn,
                    run_id=rid,
                    node_id=target_id,
                    event_type="ESCALATION_RESOLVED",
                    payload={
                        "event_id": event_id,
                        "decision": req.decision,
                        "target_node_id": target_id,
                        "note": req.note,
                    },
                )
        return _build_rich_tree_payload(runtime, rid)

    @app.get("/api/runs/{run_id}/events")
    def api_list_events(
        run_id: str,
        after_seq: int = Query(default=0, ge=0),
        limit: int = Query(default=200, ge=1, le=1000),
    ) -> list[dict[str, Any]]:
        rid = _validate_run_id_or_400(run_id)
        if runtime.store.get_run_meta(rid) is None:
            raise HTTPException(status_code=404, detail=f"Run {rid!r} not found")
        return runtime.store.list_events(rid, after_seq=after_seq, limit=limit)

    @app.get("/api/metrics/trend")
    def api_metrics_trend() -> list[dict[str, object]]:
        return runtime.get_version_trend()

    @app.post("/api/runs/{run_id}/finalize")
    def api_finalize_run(run_id: str, cleanup: bool = True) -> dict[str, Any]:
        rid = _validate_run_id_or_400(run_id)
        if runtime.store.get_run_meta(rid) is None:
            raise HTTPException(status_code=404, detail=f"Run {rid!r} not found")
        pending = _list_pending_escalations(runtime, rid)
        if pending:
            raise HTTPException(
                status_code=400,
                detail=f"Cannot finalize run while {len(pending)} pending escalation(s) remain unresolved",
            )
        try:
            res = runtime.finalize_run_to_base(rid, cleanup=cleanup)
        except (InvariantViolationError, GitWorktreeError, RuntimeError) as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return {
            "run_id": rid,
            "finalize": res,
            "tree": _build_rich_tree_payload(runtime, rid),
        }

    @app.post("/api/runs/{run_id}/cleanup")
    def api_cleanup_run(run_id: str) -> dict[str, Any]:
        rid = _validate_run_id_or_400(run_id)
        if runtime.store.get_run_meta(rid) is None:
            raise HTTPException(status_code=404, detail=f"Run {rid!r} not found")
        try:
            cleaned = runtime.cleanup_run_worktrees(rid, delete_branches=True, force_cancel_active=True)
            hs = load_active_session(runtime.repo_root)
            if hs is not None and hs.run_id == rid:
                clear_active_session(runtime.repo_root)
        except Exception as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return {
            "run_id": rid,
            "cleaned_nodes": cleaned,
            "tree": _build_rich_tree_payload(runtime, rid),
        }

    @app.post("/api/demo/mock-tree")
    def api_demo_mock_tree() -> dict[str, Any]:
        """Create a zero-token interactive 3-level Mock tree demonstrating all GUI states."""
        hs = runtime.init_run(
            goal="Zero-Token Interactive Demo: Codex->Fallback Seamless Handoff, Worktree Isolation, Overlap Alert & L3 Gate",
            root_agent=ModelKind.ANTIGRAVITY,
            workflow_version="v0.3-handoff-demo",
            write_handshake=False,
        )
        rid = hs.run_id
        # Manager A (Core): starts on Codex:high, merges child n-core-1, then seamlessly hands off to Fallback!
        runtime.spawn_and_run(
            run_id=rid,
            parent_id="root",
            node_id="n-core",
            role=NodeRole.MANAGER,
            model=ModelKind.MOCK,
            contract=NodeContract(
                title="Core Runtime & Merge Engine",
                goal="Own core state & Merge Buffer orchestration",
                allowed_paths=["demo/core/"],
            ),
            prompt=json.dumps(
                {
                    "mode": "commit",
                    "file": "demo/core/engine.py",
                    "content": "class Engine:\n    pass  # WIP before Codex quota handoff\n",
                }
            ),
        )
        # Switch n-core label to codex:high for realistic pre-handoff state, record codex spend
        with runtime.store._write_tx() as conn:
            conn.execute(
                "UPDATE nodes SET model = ?, effort = ? WHERE run_id = ? AND node_id = ?",
                (ModelKind.CODEX.value, EffortLevel.HIGH.value, rid, "n-core"),
            )
        runtime.store.transition_node(rid, "n-core", NodeStatus.WAITING_CHILDREN, reason="delegating")
        runtime.store.record_telemetry(
            NodeTelemetry(
                run_id=rid,
                node_id="n-core",
                attempt=1,
                model=ModelKind.CODEX,
                effort=EffortLevel.HIGH,
                outcome="ACCEPTED",
                prompt_bytes=2100,
                context_bytes=5600,
                output_bytes=1400,
            )
        )

        runtime.spawn_and_run(
            run_id=rid,
            parent_id="n-core",
            node_id="n-core-1",
            role=NodeRole.LEAF,
            model=ModelKind.MOCK,
            contract=NodeContract(
                title="Store Patch (叶子任务 自动合入)",
                goal="Implement atomic event cursor",
                allowed_paths=["demo/core/store.py"],
            ),
            prompt=json.dumps(
                {
                    "mode": "commit",
                    "file": "demo/core/store.py",
                    "content": "def next_cursor(seq: int) -> int:\n    return seq + 1\n",
                }
            ),
        )
        with runtime.store._write_tx() as conn:
            conn.execute(
                "UPDATE nodes SET model = ?, effort = ? WHERE run_id = ? AND node_id = ?",
                (ModelKind.DSH.value, EffortLevel.LOW.value, rid, "n-core-1"),
            )
        runtime.merge_child(run_id=rid, child_node_id="n-core-1")

        # Execute REAL in-place handoff on n-core: codex:high -> fallback:high (transfers Worktree + Buffer!)
        runtime.handoff_node(
            run_id=rid,
            node_id="n-core",
            to_model=ModelKind(default_target("heavy")),
            to_effort=EffortLevel.HIGH,
            reason=HandoffReason.QUOTA_EXHAUSTED,
            note="Codex 5h 额度耗尽，已自动封存 Savepoint 并将 n-core/work 与 n-core/buffer 验收权无缝移交给 备用模型。",
            resume_with_adapter=False,
        )
        runtime.store.record_telemetry(
            NodeTelemetry(
                run_id=rid,
                node_id="n-core",
                attempt=2,
                model=ModelKind(default_target("heavy")),
                effort=EffortLevel.HIGH,
                outcome="ACCEPTED",
                prompt_bytes=1260,
                context_bytes=2800,
                output_bytes=1050,
            )
        )

        runtime.spawn_and_run(
            run_id=rid,
            parent_id="n-core",
            node_id="n-core-2",
            role=NodeRole.LEAF,
            model=ModelKind.MOCK,
            contract=NodeContract(
                title="Worktree Diff Patch",
                goal="Add stats summary (ready to merge)",
                allowed_paths=["demo/core/stats.py"],
            ),
            prompt=json.dumps(
                {
                    "mode": "commit",
                    "file": "demo/core/stats.py",
                    "content": "def summarize(files: int, ins: int, dels: int) -> str:\n    return f'+{ins} -{dels} ({files} files)'\n",
                }
            ),
        )

        runtime.spawn_and_run(
            run_id=rid,
            parent_id="root",
            node_id="n-ui",
            role=NodeRole.MANAGER,
            model=ModelKind.MOCK,
            contract=NodeContract(
                title="Parallel Web GUI",
                goal="Build interactive canvas & inspector",
                allowed_paths=["demo/ui/"],
            ),
            prompt=json.dumps({"mode": "noop"}),
        )
        with runtime.store._write_tx() as conn:
            conn.execute(
                "UPDATE nodes SET model = ?, effort = ? WHERE run_id = ? AND node_id = ?",
                (ModelKind(default_target("heavy")).value, EffortLevel.HIGH.value, rid, "n-ui"),
            )
        runtime.store.transition_node(rid, "n-ui", NodeStatus.WAITING_CHILDREN, reason="delegating")

        runtime.spawn_and_run(
            run_id=rid,
            parent_id="n-ui",
            node_id="n-ui-canvas",
            role=NodeRole.LEAF,
            model=ModelKind.MOCK,
            contract=NodeContract(
                title="Canvas Renderer (Overlap Warning)",
                goal="Render SVG Bézier edges",
                allowed_paths=["demo/ui/"],
            ),
            prompt=json.dumps(
                {
                    "mode": "commit",
                    "file": "demo/ui/canvas.js",
                    "content": "export const ZOOM_MIN = 0.4;\nexport const ZOOM_MAX = 2.0;\n",
                }
            ),
        )

        runtime.spawn_and_run(
            run_id=rid,
            parent_id="n-ui",
            node_id="n-ui-audit",
            role=NodeRole.LEAF,
            model=ModelKind.MOCK,
            can_escalate_root=True,
            contract=NodeContract(
                title="Security & Contract Auditor",
                goal="Audit WS auth & diff truncation",
                allowed_paths=["demo/ui/"],
            ),
            prompt=json.dumps({"mode": "noop"}),
        )
        with runtime.store._write_tx() as conn:
            conn.execute(
                "UPDATE nodes SET model = ?, effort = ? WHERE run_id = ? AND node_id = ?",
                (ModelKind.DSH.value, EffortLevel.HIGH.value, rid, "n-ui-audit"),
            )
        runtime.escalate(
            EscalationEvent(
                event_id=f"evt-demo-{secrets.token_hex(4)}",
                run_id=rid,
                source_node_id="n-ui-audit",
                severity=SeverityLevel.L3,
                error_type=EscalationErrorType.CONTRACT_VIOLATION,
                scope=["n-ui", "n-core"],
                summary="检测到 n-ui-canvas 与 n-ui-audit 路径范围重叠，且跨子树 WS 事件协议需 Root 裁决。",
                evidence_paths=["demo/ui/canvas.js"],
                requested_action=RequestedAction.REPLAN,
            )
        )

        # Record realistic passive telemetry for Root + active/failed nodes
        runtime.store.record_telemetry(
            NodeTelemetry(
                run_id=rid,
                node_id="root",
                attempt=1,
                model=ModelKind.ANTIGRAVITY,
                is_root=True,
                outcome="ACCEPTED",
                prompt_bytes=2100,
                context_bytes=6300,
                output_bytes=1750,
            )
        )
        runtime.store.record_telemetry(
            NodeTelemetry(
                run_id=rid,
                node_id="n-core-2",
                attempt=1,
                model=ModelKind.DSH,
                effort=EffortLevel.LOW,
                outcome="IN_PROGRESS",
                prompt_bytes=840,
                context_bytes=2800,
                output_bytes=700,
            )
        )
        runtime.store.record_telemetry(
            NodeTelemetry(
                run_id=rid,
                node_id="n-ui-audit",
                attempt=1,
                model=ModelKind.DSH,
                effort=EffortLevel.HIGH,
                outcome="FAILED",
                prompt_bytes=1050,
                context_bytes=4200,
                output_bytes=980,
            )
        )

        return _build_rich_tree_payload(runtime, rid)

    @app.websocket("/ws/runs/{run_id}")
    async def ws_run_stream(
        websocket: WebSocket,
        run_id: str,
        after_seq: int = Query(default=0, ge=0),
    ) -> None:
        # Block Cross-Site WebSocket Hijacking (CSWSH) from non-loopback web origins
        origin = websocket.headers.get("origin")
        if origin is not None and not _is_loopback_origin(origin):
            await websocket.close(code=1008)
            return

        try:
            rid = validate_run_id_str(run_id)
        except ValueError:
            await websocket.close(code=1008)
            return

        meta = await asyncio.to_thread(runtime.store.get_run_meta, rid)
        if meta is None:
            await websocket.close(code=1008)
            return

        await websocket.accept()
        try:
            # Offload blocking SQLite + Git stats work to worker thread
            initial = await asyncio.to_thread(_build_rich_tree_payload, runtime, rid)
            latest = int(initial["latest_seq"])
            # Clamp client cursor to <= latest so bogus high after_seq cannot permanently skip events
            cursor = min(after_seq, latest) if after_seq > 0 else latest
            await websocket.send_json({"type": "snapshot", "tree": initial})

            while True:
                await asyncio.sleep(0.35)
                new_events = await asyncio.to_thread(
                    runtime.store.list_events, rid, after_seq=cursor, limit=200
                )
                if new_events:
                    cursor = int(new_events[-1]["seq"])
                    snapshot = await asyncio.to_thread(_build_rich_tree_payload, runtime, rid)
                    await websocket.send_json(
                        {"type": "update", "events": new_events, "tree": snapshot}
                    )
        except WebSocketDisconnect:
            return
        except Exception:
            try:
                await websocket.close(code=1011)
            except Exception:
                pass

    return app
