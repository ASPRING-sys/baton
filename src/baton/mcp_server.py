"""Zero-dependency MCP (Model Context Protocol) JSON-RPC 2.0 stdio server for Baton.

Inspired by AWS CAO: any MCP client (Claude Code, Codex, Antigravity, Cursor) can
call Baton natively over newline-delimited JSON-RPC 2.0 on stdio without any
third-party MCP SDK dependency (pure Python standard library).
"""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any, TextIO

from baton import __version__
from baton.config import load_global_config
from baton.reports import RunReport, doctor_report
from baton.handshake import load_active_session
from baton.catalog import resolve_target
from baton.models import (
    ControlAction,
    EffortLevel,
    HandoffReason,
    NodeContract,
    NodeRole,
    WriteMode,
)
from baton.supervisor.runner import TreeRuntime
from baton.worktree import GitWorktreeManager

PROTOCOL_VERSION = "2024-11-05"


def _as_list(value: Any) -> list[str]:
    if value is None:
        return []
    if isinstance(value, str):
        return [value] if value.strip() else []
    if isinstance(value, (list, tuple)):
        return [str(item) for item in value]
    raise ValueError(f"Expected a list of strings, got {type(value).__name__}")


class BatonMCPServer:
    """Stdlib-only MCP server exposing Baton orchestration tools."""

    TOOLS: list[dict[str, Any]] = [
        {
            "name": "atree_doctor",
            "description": (
                "Run Baton diagnostics: local Python/Git/Node/CLI adapters, "
                "global routing config, and active session info."
            ),
            "inputSchema": {
                "type": "object",
                "properties": {},
                "required": [],
                "additionalProperties": False,
            },
        },
        {
            "name": "atree_init_run",
            "description": (
                "Auto-initialize Git if needed and initialize a new Baton run "
                "with its Root Merge Buffer and active session handshake."
            ),
            "inputSchema": {
                "type": "object",
                "properties": {
                    "goal": {"type": "string", "description": "Run goal."},
                    "root_agent": {
                        "type": "string",
                        "description": "Root agent model (default: antigravity).",
                    },
                    "workflow_version": {
                        "type": "string",
                        "description": "Workflow version label (defaults to the installed version).",
                    },
                    "verify_timeout_s": {
                        "type": "integer", "minimum": 1,
                        "description": "Per-command timeout for merge and final checks in seconds.",
                    },
                    "run_id": {
                        "type": "string",
                        "description": "Optional explicit run ID.",
                    },
                    "daemon": {
                        "type": "boolean",
                        "description": "Auto-arm detached takeover when omitted; true requires valid binding, false skips.",
                    },
                    "host_pid": {
                        "type": "integer",
                        "minimum": 2,
                        "description": "Long-lived host PID to authorize detached takeover after exit.",
                    },
                    "thread_id": {
                        "type": "string",
                        "description": "Codex thread UUID (defaults to CODEX_THREAD_ID for Codex root).",
                    },
                    "turn_id": {
                        "type": "string",
                        "description": "Codex turn UUID to bind.",
                    },
                },
                "required": ["goal"],
                "additionalProperties": False,
            },
        },
        {
            "name": "atree_tree",
            "description": "Return a compact structured tree view for a run.",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "run_id": {
                        "type": "string",
                        "description": "Run ID (defaults to active session).",
                    },
                },
                "required": [],
                "additionalProperties": False,
            },
        },
        {
            "name": "atree_spawn",
            "description": (
                "Spawn a child node in an isolated Git worktree and run it to completion."
            ),
            "inputSchema": {
                "type": "object",
                "properties": {
                    "node_id": {"type": "string", "description": "Unique child node ID."},
                    "model": {
                        "type": "string",
                        "description": "Model adapter for the child.",
                    },
                    "title": {"type": "string", "description": "Short task title."},
                    "goal": {"type": "string", "description": "Task goal."},
                    "prompt": {"type": "string", "description": "Prompt sent to the child."},
                    "parent_id": {
                        "type": "string",
                        "description": "Parent node ID (default: root).",
                    },
                    "role": {
                        "type": "string",
                        "enum": ["manager", "leaf"],
                        "description": "Node role (default: leaf).",
                    },
                    "effort": {
                        "type": "string",
                        "enum": ["low", "medium", "high", "xhigh", "max"],
                    },
                    "allowed_paths": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "Allowed repo-relative path patterns.",
                    },
                    "context_budget": {"type": "integer", "minimum": 1},
                    "verify_cmd": {
                        "type": "string",
                        "description": "Optional verification command for merge gate.",
                    },
                    "write_mode": {
                        "type": "string",
                        "enum": ["read-only", "worktree-write"],
                        "description": "Write mode (default: worktree-write).",
                    },
                    "run_id": {
                        "type": "string",
                        "description": "Run ID (defaults to active session).",
                    },
                    "timeout_s": {
                        "type": "number",
                        "description": "Child execution timeout in seconds (default: 180).",
                    },
                },
                "required": ["node_id", "model", "title", "goal", "prompt"],
                "additionalProperties": False,
            },
        },
        {
            "name": "atree_merge",
            "description": (
                "Run the 4-gate Merge Buffer for a child node and merge verified changes."
            ),
            "inputSchema": {
                "type": "object",
                "properties": {
                    "retry_verify": {"type": "boolean"},
                    "child_node_id": {"type": "string", "description": "Child node ID."},
                    "run_id": {
                        "type": "string",
                        "description": "Run ID (defaults to active session).",
                    },
                },
                "required": ["child_node_id"],
                "additionalProperties": False,
            },
        },
        {
            "name": "atree_handoff",
            "description": (
                "Seamlessly hand off a node in-place (worktree + buffer + context) "
                "to another model."
            ),
            "inputSchema": {
                "type": "object",
                "properties": {
                    "node_id": {"type": "string", "description": "Node ID."},
                    "to_model": {
                        "type": "string",
                        "description": "Target model.",
                    },
                    "to_effort": {
                        "type": "string",
                        "enum": ["low", "medium", "high", "xhigh", "max"],
                    },
                    "reason": {
                        "type": "string",
                        "description": "Handoff reason (default: QUOTA_EXHAUSTED).",
                        "enum": [
                            "QUOTA_EXHAUSTED",
                            "AUTO_ESCALATE",
                            "MANUAL_HANDOFF",
                            "ERROR_FALLBACK",
                        ],
                    },
                    "note": {"type": "string", "description": "Optional handoff note."},
                    "clean_rollback": {
                        "type": "boolean",
                        "description": "Reset worktree to base commit before handoff.",
                    },
                    "run_id": {
                        "type": "string",
                        "description": "Run ID (defaults to active session).",
                    },
                },
                "required": ["node_id", "to_model"],
                "additionalProperties": False,
            },
        },
        {
            "name": "atree_resume",
            "description": (
                "Run crash/stale-lock recovery for a run and optionally fail over the Root agent."
            ),
            "inputSchema": {
                "type": "object",
                "properties": {
                    "run_id": {
                        "type": "string",
                        "description": "Run ID (defaults to active session).",
                    },
                    "expect_root": {"type": "string"},
                    "reason": {"enum": ["MANUAL_HANDOFF", "QUOTA_EXHAUSTED"]},
                    "root_agent": {
                        "type": "string",
                        "description": "Optional new Root agent model for failover.",
                    },
                },
                "required": [],
                "additionalProperties": False,
            },
        },
        {
            "name": "atree_report",
            "description": (
                "Return run metrics, diff summary, and finalize readiness as JSON."
            ),
            "inputSchema": {
                "type": "object",
                "properties": {
                    "run_id": {
                        "type": "string",
                        "description": "Run ID (defaults to active session).",
                    },
                },
                "required": [],
                "additionalProperties": False,
            },
        },
        {
            "name": "atree_prune",
            "description": (
                "Send PAUSE/CANCEL/REPLAN/KILL to a node subtree, cleaning up child processes."
            ),
            "inputSchema": {
                "type": "object",
                "properties": {
                    "target_node_id": {"type": "string", "description": "Target node ID."},
                    "action": {
                        "type": "string",
                        "enum": ["PAUSE", "CANCEL", "REPLAN", "KILL"],
                        "description": "Control action to apply.",
                    },
                    "reason": {"type": "string", "description": "Optional reason."},
                    "run_id": {
                        "type": "string",
                        "description": "Run ID (defaults to active session).",
                    },
                },
                "required": ["target_node_id", "action"],
                "additionalProperties": False,
            },
        },
        {
            "name": "atree_finalize",
            "description": (
                "Use once for an approved merge, tag, push and/or GitHub Release. "
                "Supply only approved options. Release requires tag and push. "
                "After an interruption inspect atree_report and use resume_delivery "
                "for an already merged run. Requires confirmed=true and explicit run_id."
            ),
            "inputSchema": {
                "type": "object",
                "properties": {
                    "run_id": {
                        "type": "string",
                        "description": (
                            "Target run ID (required; must match active session unless "
                            "resume_delivery is true)."
                        ),
                    },
                    "confirmed": {
                        "type": "boolean",
                        "const": True,
                        "description": (
                            "Must be literal true confirming explicit user approval for the "
                            "requested finalize and delivery steps."
                        ),
                    },
                    "tag": {
                        "type": "string",
                        "description": "Optional release tag to create after finalize.",
                    },
                    "push": {
                        "type": "boolean",
                        "description": "Push finalized branch (and tag if set) to origin (default: false).",
                    },
                    "release": {
                        "type": "boolean",
                        "description": "Create a GitHub release for the pushed tag (default: false).",
                    },
                    "cleanup": {
                        "type": "boolean",
                        "description": "Clean up run worktrees and branches after finalize (default: true).",
                    },
                    "detach": {
                        "type": "boolean",
                        "description": "Hand off delivery to a detached background worker (default: false).",
                    },
                    "resume_delivery": {
                        "type": "boolean",
                        "description": (
                            "Resume an existing delivery for run_id even if the active session "
                            "was already cleared (default: false)."
                        ),
                    },
                },
                "required": ["run_id", "confirmed"],
                "additionalProperties": False,
            },
        },
    ]

    _FINALIZE_ALLOWED_KEYS: frozenset[str] = frozenset(
        {
            "run_id",
            "confirmed",
            "tag",
            "push",
            "release",
            "cleanup",
            "detach",
            "resume_delivery",
        }
    )

    def __init__(self, repo_root: Path) -> None:
        self.repo_root = Path(repo_root).resolve()

    # ------------------------------------------------------------------
    # Helpers
    # ------------------------------------------------------------------
    def _resolve_run_id(self, explicit_run_id: str | None) -> str:
        if explicit_run_id:
            return str(explicit_run_id)
        session = load_active_session(self.repo_root)
        if session is None:
            raise RuntimeError(
                "No active session found (.baton/active_session.json). "
                "Pass run_id or call atree_init_run first."
            )
        return session.run_id

    def _tool_doctor(self) -> dict[str, Any]:
        return doctor_report(self.repo_root)

    def _tool_init_run(self, args: dict[str, Any]) -> dict[str, Any]:
        from baton.auto_monitor import arm_init_monitor, build_mcp_monitor_args

        goal = args.get("goal")
        if not goal or not isinstance(goal, str):
            raise ValueError("'goal' is required and must be a non-empty string")
        root_agent = resolve_target(str(args.get("root_agent") or "antigravity"))
        workflow_version = args.get("workflow_version") or f"v{__version__}"
        run_id = args.get("run_id")
        monitor_args = build_mcp_monitor_args(args)

        git_info = GitWorktreeManager.ensure_git_repo(self.repo_root)
        cfg = load_global_config()
        rt = TreeRuntime(self.repo_root)
        policy = cfg.to_run_policy(verify_timeout_s=args.get("verify_timeout_s"))
        handshake = rt.init_run(
            goal=goal,
            root_agent=root_agent,
            run_id=run_id,
            policy=policy,
            workflow_version=str(workflow_version),
        )
        payload = handshake.model_dump(mode="json")
        payload["git"] = git_info
        arm_init_monitor(self.repo_root, handshake.run_id, handshake.root_agent, monitor_args, payload)
        return payload

    def _tool_tree(self, args: dict[str, Any]) -> dict[str, Any]:
        rt = TreeRuntime(self.repo_root)
        run_id = self._resolve_run_id(args.get("run_id"))
        return rt.get_tree_view(run_id)

    def _tool_spawn(self, args: dict[str, Any]) -> dict[str, Any]:
        for required in ("node_id", "model", "title", "goal", "prompt"):
            if required not in args or args[required] in (None, ""):
                raise ValueError(f"'{required}' is required")
        rt = TreeRuntime(self.repo_root)
        run_id = self._resolve_run_id(args.get("run_id"))
        contract = NodeContract(
            title=str(args["title"]),
            goal=str(args["goal"]),
            allowed_paths=_as_list(args.get("allowed_paths")),
            forbidden_paths=_as_list(args.get("forbidden_paths")),
            verify_cmd=args.get("verify_cmd"),
            context_budget=args.get("context_budget"),
            write_mode=WriteMode(str(args.get("write_mode") or "worktree-write")),
        )
        effort = args.get("effort")
        timeout_s = float(args.get("timeout_s", 180.0))
        node, res = rt.spawn_and_run(
            run_id=run_id,
            parent_id=str(args.get("parent_id") or "root"),
            node_id=str(args["node_id"]),
            role=NodeRole(str(args.get("role") or "leaf")),
            model=resolve_target(str(args["model"])),
            effort=EffortLevel(str(effort)) if effort else None,
            contract=contract,
            prompt=str(args["prompt"]),
            timeout_s=timeout_s,
        )
        return {
            "run_id": run_id,
            "node_id": node.node_id,
            "status": node.status.value,
            "work_branch": node.work_branch,
            "worktree_path": node.worktree_path,
            "exit_code": res.exit_code,
            "timed_out": res.timed_out,
            "stdout_tail": res.stdout_tail,
            "stderr_tail": res.stderr_tail,
        }

    def _tool_merge(self, args: dict[str, Any]) -> dict[str, Any]:
        child_node_id = args.get("child_node_id")
        if not child_node_id:
            raise ValueError("'child_node_id' is required")
        rt = TreeRuntime(self.repo_root)
        run_id = self._resolve_run_id(args.get("run_id"))
        res = rt.merge_child(run_id=run_id, child_node_id=str(child_node_id),
                             retry_verify=args.get("retry_verify") is True)
        return {
            "run_id": run_id,
            "child_node_id": str(child_node_id),
            "status": res.status,
            "merge_commit": res.merge_commit,
            "savepoint_commit": res.savepoint_commit,
            "violating_files": list(res.violating_files),
            "conflict_files": list(res.conflict_files),
            "verify_exit_code": res.verify_exit_code,
            "verify_output_tail": res.verify_output_tail,
        }

    def _tool_handoff(self, args: dict[str, Any]) -> dict[str, Any]:
        node_id = args.get("node_id")
        to_model = args.get("to_model")
        if not node_id or not to_model:
            raise ValueError("'node_id' and 'to_model' are required")
        rt = TreeRuntime(self.repo_root)
        run_id = self._resolve_run_id(args.get("run_id"))
        to_effort = args.get("to_effort")
        raw_clean = args.get("clean_rollback")
        clean_rollback = bool(raw_clean) if raw_clean is not None else None
        node, record, exec_res = rt.handoff_node(
            run_id=run_id,
            node_id=str(node_id),
            to_model=resolve_target(str(to_model)),
            to_effort=EffortLevel(str(to_effort)) if to_effort else None,
            reason=HandoffReason(str(args.get("reason") or "QUOTA_EXHAUSTED")),
            note=str(args.get("note") or ""),
            clean_rollback=clean_rollback,
            resume_with_adapter=False,
        )
        return {
            "run_id": run_id,
            "node_id": node.node_id,
            "active_model": node.model.value,
            "active_effort": node.effort.value if node.effort else None,
            "status": node.status.value,
            "handoff": record.model_dump(mode="json"),
            "resumed": exec_res is not None,
            "stdout_tail": exec_res.stdout_tail if exec_res is not None else "",
        }

    def _tool_resume(self, args: dict[str, Any]) -> dict[str, Any]:
        rt = TreeRuntime(self.repo_root)
        run_id = self._resolve_run_id(args.get("run_id"))
        root_agent = args.get("root_agent")
        result = rt.resume_run(
            run_id,
            new_root_agent=resolve_target(str(root_agent)) if root_agent else None,
            expect_root=resolve_target(str(args["expect_root"])) if args.get("expect_root") else None,
            reason=HandoffReason(args.get("reason", "MANUAL_HANDOFF")),
            clean_locks=True,
        )
        result["repairs"] = rt.recovery_actions(run_id)
        return result

    def _tool_report(self, args: dict[str, Any]) -> dict[str, Any]:
        run_id = self._resolve_run_id(args.get("run_id"))
        return RunReport(TreeRuntime(self.repo_root), run_id).as_dict()

    def _tool_prune(self, args: dict[str, Any]) -> dict[str, Any]:
        target_node_id = args.get("target_node_id")
        action = args.get("action")
        if not target_node_id or not action:
            raise ValueError("'target_node_id' and 'action' are required")
        rt = TreeRuntime(self.repo_root)
        run_id = self._resolve_run_id(args.get("run_id"))
        affected = rt.prune_subtree(
            run_id=run_id,
            target_node_id=str(target_node_id),
            action=ControlAction(str(action)),
            reason=str(args.get("reason") or ""),
        )
        return {
            "run_id": run_id,
            "target_node_id": str(target_node_id),
            "action": str(action),
            "affected_bottom_up": list(affected),
        }

    @staticmethod
    def _require_bool(args: dict[str, Any], key: str, default: bool) -> bool:
        if key not in args:
            return default
        val = args[key]
        if not isinstance(val, bool):
            raise ValueError(f"'{key}' must be a boolean")
        return val

    def _tool_finalize(self, args: dict[str, Any]) -> dict[str, Any]:
        unknown = sorted(set(args) - self._FINALIZE_ALLOWED_KEYS)
        if unknown:
            raise ValueError(f"Unknown argument(s) for atree_finalize: {', '.join(unknown)}")

        if args.get("confirmed") is not True:
            raise ValueError(
                "'confirmed' must be literal true after explicit user approval for the requested steps"
            )

        run_id = args.get("run_id")
        if not isinstance(run_id, str) or not run_id.strip() or run_id != run_id.strip():
            raise ValueError("'run_id' is required and must be a non-empty string")

        tag: str | None = None
        if "tag" in args:
            raw_tag = args["tag"]
            if not isinstance(raw_tag, str) or not raw_tag.strip():
                raise ValueError("'tag' must be a non-empty string")
            tag = raw_tag

        push = self._require_bool(args, "push", False)
        release = self._require_bool(args, "release", False)
        cleanup = self._require_bool(args, "cleanup", True)
        detach = self._require_bool(args, "detach", False)
        resume_delivery = self._require_bool(args, "resume_delivery", False)

        if not resume_delivery:
            session = load_active_session(self.repo_root)
            if session is None:
                raise ValueError(
                    "No active session found; atree_finalize requires an active session "
                    "matching run_id unless resume_delivery is true"
                )
            if session.run_id != run_id:
                raise ValueError(
                    f"run_id {run_id!r} does not match active session {session.run_id!r}"
                )

        from baton.finalization import finalize

        rt = TreeRuntime(self.repo_root)
        return finalize(
            rt,
            run_id,
            tag=tag,
            push=push,
            release=release,
            cleanup=cleanup,
            verify_cmd=None,
            detach=detach,
            resume_delivery=resume_delivery,
        )

    def _dispatch_tool(self, name: str, args: dict[str, Any]) -> dict[str, Any]:
        handlers = {
            "atree_doctor": lambda a: self._tool_doctor(),
            "atree_init_run": self._tool_init_run,
            "atree_tree": self._tool_tree,
            "atree_spawn": self._tool_spawn,
            "atree_merge": self._tool_merge,
            "atree_handoff": self._tool_handoff,
            "atree_resume": self._tool_resume,
            "atree_report": self._tool_report,
            "atree_prune": self._tool_prune,
            "atree_finalize": self._tool_finalize,
        }
        handler = handlers.get(name)
        if handler is None:
            raise ValueError(f"Unknown tool: {name!r}")
        return handler(args)

    # ------------------------------------------------------------------
    # JSON-RPC 2.0 protocol
    # ------------------------------------------------------------------
    def handle_request(self, req: dict[str, Any]) -> dict[str, Any] | None:
        if not isinstance(req, dict):
            return {
                "jsonrpc": "2.0",
                "id": None,
                "error": {"code": -32600, "message": "Invalid Request"},
            }
        req_id = req.get("id")
        method = req.get("method")
        params = req.get("params") or {}

        if method == "notifications/initialized" or (
            isinstance(method, str) and method.startswith("notifications/")
        ):
            return None

        if method == "initialize":
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "protocolVersion": PROTOCOL_VERSION,
                    "capabilities": {"tools": {}},
                    "serverInfo": {"name": "baton", "version": __version__},
                },
            }

        if method == "ping":
            return {"jsonrpc": "2.0", "id": req_id, "result": {}}

        if method == "tools/list":
            return {"jsonrpc": "2.0", "id": req_id, "result": {"tools": self.TOOLS}}

        if method == "tools/call":
            try:
                if not isinstance(params, dict):
                    raise ValueError("'params' must be an object")
                name = params.get("name")
                if not isinstance(name, str) or not name:
                    raise ValueError("'params.name' is required")
                arguments = params.get("arguments")
                if arguments is None:
                    arguments = {}
                if not isinstance(arguments, dict):
                    raise ValueError("'params.arguments' must be an object")
                payload = self._dispatch_tool(name, arguments)
                result = {
                    "content": [
                        {
                            "type": "text",
                            "text": json.dumps(payload, ensure_ascii=False, default=str),
                        }
                    ],
                    "isError": bool(isinstance(payload, dict) and payload.get("daemon_error")),
                }
            except Exception as exc:
                result = {
                    "content": [{"type": "text", "text": f"Error: {exc}"}],
                    "isError": True,
                }
            return {"jsonrpc": "2.0", "id": req_id, "result": result}

        return {
            "jsonrpc": "2.0",
            "id": req_id,
            "error": {
                "code": -32601,
                "message": f"Method not found: {method}",
            },
        }

    def serve_stdio(
        self,
        stdin: TextIO | None = None,
        stdout: TextIO | None = None,
    ) -> int:
        in_stream = stdin if stdin is not None else sys.stdin
        out_stream = stdout if stdout is not None else sys.stdout
        for raw_line in in_stream:
            line = raw_line.strip()
            if not line:
                continue
            try:
                req = json.loads(line)
            except json.JSONDecodeError as exc:
                resp: dict[str, Any] | None = {
                    "jsonrpc": "2.0",
                    "id": None,
                    "error": {"code": -32700, "message": f"Parse error: {exc}"},
                }
            else:
                resp = self.handle_request(req)
            if resp is not None:
                out_stream.write(json.dumps(resp, ensure_ascii=False, default=str) + "\n")
                out_stream.flush()
        return 0
