"""Starter `atree` CLI for AgentTree (Stage 0 diagnostics + Stage 1/2 command surface)."""

from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

from agenttree import __version__
from agenttree.handshake import load_active_session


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
    except Exception as exc:  # pragma: no cover - environment dependent
        return f"unavailable ({exc})"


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


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="atree",
        description="AgentTree local runtime CLI (Stage 0 baseline).",
    )
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    sub = parser.add_subparsers(dest="command", required=True)

    p_doc = sub.add_parser("doctor", help="Check local Python/Git/Node/Codex/DSH/skills readiness")
    p_doc.add_argument("--repo", type=Path, default=Path.cwd())

    p_sess = sub.add_parser("session", help="Inspect active workspace handshake session")
    p_sess.add_argument("--repo", type=Path, default=Path.cwd())

    for stub_name, help_text in (
        ("init-run", "[Stage 1] Initialize a new AgentTree run and Root node"),
        ("spawn", "[Stage 1] Spawn a child node with isolated Git Worktree"),
        ("tree", "[Stage 1] Print compact structured tree status"),
        ("escalate", "[Stage 1] Emit a structured L0-L4 escalation event"),
        ("merge", "[Stage 1] Merge child worktree into parent Merge Buffer"),
        ("prune", "[Stage 1] Send PAUSE/CANCEL/REPLAN/KILL to a subtree"),
        ("serve", "[Stage 2] Start local FastAPI/WebSocket daemon & Web GUI"),
    ):
        sub.add_parser(stub_name, help=help_text)

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.command == "doctor":
        return cmd_doctor(args.repo)
    if args.command == "session":
        return cmd_session(args.repo)
    print(
        f"Command {args.command!r} is scheduled for Stage 1/2. "
        "See docs/BOOTSTRAP_PLAN.md and docs/tasks/ for its implementation packet.",
        file=sys.stderr,
    )
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
