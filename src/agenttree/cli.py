"""Complete Stage 1 `atree` CLI for AgentTree."""

from __future__ import annotations

import argparse
import json
import os
import secrets
import shutil
import subprocess
import sys
from pathlib import Path

from agenttree import __version__
from agenttree.handshake import load_active_session
from agenttree.models import (
    ControlAction,
    EffortLevel,
    EscalationErrorType,
    EscalationEvent,
    HandoffReason,
    ModelKind,
    NodeContract,
    NodeRole,
    RequestedAction,
    RunPolicy,
    SeverityLevel,
    WriteMode,
)
from agenttree.supervisor.runner import TreeRuntime


def _check_cmd(cmd: list[str]) -> str:
    try:
        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
        out = (proc.stdout or proc.stderr).strip().splitlines()
        return out[0] if out else f"exit={proc.returncode}"
    except Exception as exc:  # pragma: no cover
        return f"unavailable ({exc})"


def _resolve_run_id(repo: Path, explicit_run_id: str | None) -> str:
    if explicit_run_id:
        return explicit_run_id
    sess = load_active_session(repo)
    if sess is None:
        raise SystemExit(
            "No active session found (.agenttree/active_session.json). "
            "Pass --run-id or run `atree init-run` first."
        )
    return sess.run_id


def cmd_doctor(repo: Path) -> int:
    home = Path.home()
    skills_root = home / ".agents" / "skills"
    codex_cmd = Path(os.environ.get("APPDATA", "")) / "npm" / "codex.cmd"
    dsh_exe = Path(r"D:\DSH\DSH NEXT\DSH NEXT.exe")

    report = {
        "agenttree_version": __version__,
        "repo": str(repo.resolve()),
        "python": sys.version.split()[0],
        "git": _check_cmd(["git", "--version"]),
        "node": _check_cmd(["node", "--version"]) if shutil.which("node") else "not found",
        "shared_skills_dir": {
            "path": str(skills_root),
            "exists": skills_root.is_dir(),
            "installed": sorted(p.name for p in skills_root.iterdir() if p.is_dir())
            if skills_root.is_dir()
            else [],
        },
        "adapters_detected": {
            "codex_cmd": str(codex_cmd) if codex_cmd.is_file() else "not found",
            "dsh_exe": str(dsh_exe) if dsh_exe.is_file() else "not found",
        },
        "active_session": None,
    }
    session = load_active_session(repo)
    if session is not None:
        report["active_session"] = {
            "run_id": session.run_id,
            "root_agent": session.root_agent.value,
            "runtime_url": session.runtime_url,
        }

    print(json.dumps(report, indent=2, ensure_ascii=False))
    return 0


def cmd_session(repo: Path) -> int:
    session = load_active_session(repo)
    if session is None:
        print(json.dumps({"active": False, "repo": str(repo.resolve())}, ensure_ascii=False))
        return 0
    print(session.model_dump_json(indent=2))
    return 0


def cmd_init_run(args: argparse.Namespace) -> int:
    rt = TreeRuntime(args.repo)
    policy = RunPolicy(
        max_depth=args.max_depth,
        max_parallel_codex=args.max_parallel_codex,
        max_parallel_dsh=args.max_parallel_dsh,
    )
    hs = rt.init_run(
        goal=args.goal,
        root_agent=ModelKind(args.root_agent),
        run_id=args.run_id,
        policy=policy,
        workflow_version=args.workflow_version,
    )
    print(hs.model_dump_json(indent=2))
    return 0


def cmd_spawn(args: argparse.Namespace) -> int:
    rt = TreeRuntime(args.repo)
    run_id = _resolve_run_id(args.repo, args.run_id)
    contract = NodeContract(
        title=args.title,
        goal=args.goal,
        allowed_paths=args.allow or [],
        forbidden_paths=args.forbid or [],
        verify_cmd=args.verify_cmd,
        write_mode=WriteMode(args.write_mode),
        max_retries=args.max_retries,
    )
    node, res = rt.spawn_and_run(
        run_id=run_id,
        parent_id=args.parent,
        node_id=args.node_id,
        role=NodeRole(args.role),
        model=ModelKind(args.model),
        effort=EffortLevel(args.effort) if args.effort else None,
        contract=contract,
        prompt=args.prompt,
        can_escalate_root=args.can_escalate_root,
        timeout_s=args.timeout,
    )
    payload = {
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
    print(json.dumps(payload, indent=2, ensure_ascii=False))
    return 0 if res.exit_code == 0 else 1


def cmd_tree(args: argparse.Namespace) -> int:
    rt = TreeRuntime(args.repo)
    run_id = _resolve_run_id(args.repo, args.run_id)
    view = rt.get_tree_view(run_id)
    if args.json:
        print(json.dumps(view, indent=2, ensure_ascii=False))
    else:
        print(f"Run {view['run_id']} ({view['workflow_version']}) base={view['base_branch']}")
        for item in view["nodes"]:
            indent = "  " * int(item["depth"])
            eff = f":{item['effort']}" if item["effort"] else ""
            dirty = " [DIRTY]" if item["dirty_worktree"] else ""
            print(
                f"{indent}- {item['node_id']} [{item['role']}|{item['model']}{eff}] "
                f"{item['status']}{dirty}"
            )
    return 0


def cmd_escalate(args: argparse.Namespace) -> int:
    rt = TreeRuntime(args.repo)
    run_id = _resolve_run_id(args.repo, args.run_id)
    event = EscalationEvent(
        event_id=f"evt-{secrets.token_hex(4)}",
        run_id=run_id,
        source_node_id=args.node,
        severity=SeverityLevel(args.severity),
        error_type=EscalationErrorType(args.error_type),
        scope=args.scope or [args.node],
        summary=args.summary,
        evidence_paths=args.evidence or [],
        requested_action=RequestedAction(args.requested_action),
    )
    enriched = rt.escalate(event)
    print(enriched.model_dump_json(indent=2))
    return 0


def cmd_merge(args: argparse.Namespace) -> int:
    rt = TreeRuntime(args.repo)
    run_id = _resolve_run_id(args.repo, args.run_id)
    res = rt.merge_child(run_id=run_id, child_node_id=args.child)
    print(
        json.dumps(
            {
                "run_id": run_id,
                "child_node_id": args.child,
                "status": res.status,
                "merge_commit": res.merge_commit,
                "savepoint_commit": res.savepoint_commit,
                "violating_files": list(res.violating_files),
                "conflict_files": list(res.conflict_files),
                "verify_exit_code": res.verify_exit_code,
                "verify_output_tail": res.verify_output_tail,
            },
            indent=2,
            ensure_ascii=False,
        )
    )
    return 0 if res.status == "MERGED" else 1


def cmd_prune(args: argparse.Namespace) -> int:
    rt = TreeRuntime(args.repo)
    run_id = _resolve_run_id(args.repo, args.run_id)
    affected = rt.prune_subtree(
        run_id=run_id,
        target_node_id=args.node,
        action=ControlAction(args.action),
        reason=args.reason,
    )
    print(
        json.dumps(
            {
                "run_id": run_id,
                "target_node_id": args.node,
                "action": args.action,
                "affected_bottom_up": list(affected),
            },
            indent=2,
            ensure_ascii=False,
        )
    )
    return 0


def cmd_handoff(args: argparse.Namespace) -> int:
    rt = TreeRuntime(args.repo)
    run_id = _resolve_run_id(args.repo, args.run_id)
    node, record, exec_res = rt.handoff_node(
        run_id=run_id,
        node_id=args.node,
        to_model=ModelKind(args.to_model),
        to_effort=EffortLevel(args.to_effort) if args.to_effort else None,
        reason=HandoffReason(args.reason),
        note=args.note,
        resume_with_adapter=args.resume,
    )
    payload = {
        "run_id": run_id,
        "node_id": node.node_id,
        "active_model": node.model.value,
        "active_effort": node.effort.value if node.effort else None,
        "status": node.status.value,
        "handoff": record.model_dump(mode="json"),
        "resumed": exec_res is not None,
    }
    print(json.dumps(payload, indent=2, ensure_ascii=False))
    return 0


def cmd_finalize(args: argparse.Namespace) -> int:
    rt = TreeRuntime(args.repo)
    run_id = _resolve_run_id(args.repo, args.run_id)
    res = rt.finalize_run_to_base(run_id)
    print(json.dumps({"run_id": run_id, **res}, indent=2, ensure_ascii=False))
    return 0


def cmd_metrics(args: argparse.Namespace) -> int:
    rt = TreeRuntime(args.repo)
    if args.trend:
        print(json.dumps(rt.get_version_trend(), indent=2, ensure_ascii=False))
        return 0
    run_id = _resolve_run_id(args.repo, args.run_id)
    report = rt.get_run_metrics(run_id)
    print(report.model_dump_json(indent=2))
    return 0


def cmd_serve(args: argparse.Namespace) -> int:
    import uvicorn

    from agenttree.server.app import create_app

    app = create_app(args.repo)
    print(f"AgentTree Parallel GUI running at http://{args.host}:{args.port} (repo={args.repo.resolve()})")
    uvicorn.run(app, host=args.host, port=args.port, log_level="warning")
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="atree",
        description="AgentTree local runtime CLI (v0.1-kernel).",
    )
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    sub = parser.add_subparsers(dest="command", required=True)

    p_doc = sub.add_parser("doctor", help="Check local Python/Git/Node/Codex/DSH/skills readiness")
    p_doc.add_argument("--repo", type=Path, default=Path.cwd())

    p_sess = sub.add_parser("session", help="Inspect active workspace handshake session")
    p_sess.add_argument("--repo", type=Path, default=Path.cwd())
    p_sess.add_argument("--json", action="store_true", help="Output JSON (default format)")

    p_init = sub.add_parser("init-run", help="Initialize a new AgentTree run and Root Merge Buffer")
    p_init.add_argument("--repo", type=Path, default=Path.cwd())
    p_init.add_argument("--goal", required=True)
    p_init.add_argument(
        "--root-agent",
        default="antigravity",
        choices=["antigravity", "codex", "dsh", "dsh_pro", "human"],
    )
    p_init.add_argument("--run-id", default=None)
    p_init.add_argument("--workflow-version", default="v0.1")
    p_init.add_argument("--max-depth", type=int, default=3)
    p_init.add_argument("--max-parallel-codex", type=int, default=2)
    p_init.add_argument("--max-parallel-dsh", type=int, default=4)

    p_spawn = sub.add_parser("spawn", help="Spawn a child node in an isolated Git Worktree")
    p_spawn.add_argument("--repo", type=Path, default=Path.cwd())
    p_spawn.add_argument("--run-id", default=None)
    p_spawn.add_argument("--parent", default="root")
    p_spawn.add_argument("--node-id", required=True)
    p_spawn.add_argument("--role", default="leaf", choices=["manager", "leaf"])
    p_spawn.add_argument("--model", required=True, choices=["mock", "codex", "dsh", "dsh_pro"])
    p_spawn.add_argument("--effort", default=None, choices=["low", "medium", "high", "xhigh", "max"])
    p_spawn.add_argument("--title", required=True)
    p_spawn.add_argument("--goal", required=True)
    p_spawn.add_argument("--prompt", required=True)
    p_spawn.add_argument("--allow", action="append", default=[])
    p_spawn.add_argument("--forbid", action="append", default=[])
    p_spawn.add_argument("--verify-cmd", default=None)
    p_spawn.add_argument("--write-mode", default="worktree-write", choices=["read-only", "worktree-write"])
    p_spawn.add_argument("--max-retries", type=int, default=1)
    p_spawn.add_argument("--can-escalate-root", action="store_true")
    p_spawn.add_argument("--timeout", type=float, default=180.0)

    p_tree = sub.add_parser("tree", help="Display compact structured tree status")
    p_tree.add_argument("--repo", type=Path, default=Path.cwd())
    p_tree.add_argument("--run-id", default=None)
    p_tree.add_argument("--json", action="store_true")

    p_esc = sub.add_parser("escalate", help="Emit a structured L0-L4 escalation event")
    p_esc.add_argument("--repo", type=Path, default=Path.cwd())
    p_esc.add_argument("--run-id", default=None)
    p_esc.add_argument("--node", required=True)
    p_esc.add_argument("--severity", required=True, choices=["L0", "L1", "L2", "L3", "L4"])
    p_esc.add_argument(
        "--error-type",
        default="TASK_BLOCKED",
        choices=[e.value for e in EscalationErrorType],
    )
    p_esc.add_argument("--scope", action="append", default=[])
    p_esc.add_argument("--summary", required=True)
    p_esc.add_argument("--evidence", action="append", default=[])
    p_esc.add_argument(
        "--requested-action",
        default="REPLAN",
        choices=[a.value for a in RequestedAction],
    )

    p_merge = sub.add_parser("merge", help="Merge a child worktree into its parent Merge Buffer")
    p_merge.add_argument("--repo", type=Path, default=Path.cwd())
    p_merge.add_argument("--run-id", default=None)
    p_merge.add_argument("--child", required=True)

    p_prune = sub.add_parser("prune", help="Send PAUSE/CANCEL/REPLAN/KILL to a subtree")
    p_prune.add_argument("--repo", type=Path, default=Path.cwd())
    p_prune.add_argument("--run-id", default=None)
    p_prune.add_argument("--node", required=True)
    p_prune.add_argument("--action", required=True, choices=["PAUSE", "CANCEL", "REPLAN", "KILL"])
    p_prune.add_argument("--reason", default="")

    p_handoff = sub.add_parser("handoff", help="Seamlessly hand off a node (Worktree + Buffer + context) to another model")
    p_handoff.add_argument("--repo", type=Path, default=Path.cwd())
    p_handoff.add_argument("--run-id", default=None)
    p_handoff.add_argument("--node", required=True)
    p_handoff.add_argument("--to-model", required=True, choices=["dsh_pro", "dsh", "codex", "antigravity", "mock"])
    p_handoff.add_argument("--to-effort", default=None, choices=["low", "medium", "high", "xhigh", "max"])
    p_handoff.add_argument(
        "--reason",
        default="QUOTA_EXHAUSTED",
        choices=[r.value for r in HandoffReason],
    )
    p_handoff.add_argument("--note", default="")
    p_handoff.add_argument("--resume", action="store_true")

    p_fin = sub.add_parser("finalize", help="Human-confirmed merge of verified root/buffer onto base_branch")
    p_fin.add_argument("--repo", type=Path, default=Path.cwd())
    p_fin.add_argument("--run-id", default=None)

    p_metrics = sub.add_parser("metrics", help="Show passive zero-quota efficiency metrics or version trend")
    p_metrics.add_argument("--repo", type=Path, default=Path.cwd())
    p_metrics.add_argument("--run-id", default=None)
    p_metrics.add_argument("--trend", action="store_true")

    p_serve = sub.add_parser("serve", help="Start local FastAPI/WebSocket daemon & Parallel Worktree GUI")
    p_serve.add_argument("--repo", type=Path, default=Path.cwd())
    p_serve.add_argument("--host", default="127.0.0.1")
    p_serve.add_argument("--port", type=int, default=18731)

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.command == "doctor":
        return cmd_doctor(args.repo)
    if args.command == "session":
        return cmd_session(args.repo)
    if args.command == "init-run":
        return cmd_init_run(args)
    if args.command == "spawn":
        return cmd_spawn(args)
    if args.command == "tree":
        return cmd_tree(args)
    if args.command == "escalate":
        return cmd_escalate(args)
    if args.command == "merge":
        return cmd_merge(args)
    if args.command == "prune":
        return cmd_prune(args)
    if args.command == "handoff":
        return cmd_handoff(args)
    if args.command == "finalize":
        return cmd_finalize(args)
    if args.command == "metrics":
        return cmd_metrics(args)
    if args.command == "serve":
        return cmd_serve(args)
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
