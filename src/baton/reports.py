"""Read models shared by the CLI and MCP. Keep formatting in the entry points."""
from __future__ import annotations

import shutil
import subprocess
import sys
from pathlib import Path

from baton import __version__
from baton.config import detect_local_adapters, ensure_global_config
from baton.handshake import load_active_session
from baton.models import NodeStatus
from baton.store import RunNotFoundError
from baton.supervisor.runner import TreeRuntime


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


def doctor_report(repo: Path) -> dict:
    repo = repo.resolve()
    skills_root = Path.home() / ".agents" / "skills"
    cfg, cfg_path = ensure_global_config()
    adapter_info = detect_local_adapters(cfg)

    report = {
        "baton_version": __version__,
        "repo": str(repo),
        "is_git_repo": (repo / ".git").exists(),
        "python": sys.version.split()[0],
        "git": _check_cmd(["git", "--version"]),
        "node": _check_cmd(["node", "--version"]) if shutil.which("node") else "not found",
        "global_config_path": str(cfg_path),
        "global_config": cfg.public_config(),
        "shared_skills_dir": {
            "path": str(skills_root),
            "exists": skills_root.is_dir(),
            "installed": sorted(p.name for p in skills_root.iterdir() if p.is_dir())
            if skills_root.is_dir()
            else [],
        },
        "adapters_detected": adapter_info["detected"],
        "profiles": adapter_info.get("profiles", []),
        "available_models": adapter_info["available_models"],
        "disabled_by_config": adapter_info["disabled_by_config"],
        "recommended_routing": adapter_info["recommended_routing"],
        "active_session": None,
    }
    session = load_active_session(repo)
    if session is not None:
        report["active_session"] = {
            "run_id": session.run_id,
            "root_agent": session.root_agent.value,
        }
    return report


def _buffer_diff(rt: TreeRuntime, base: str, branch: str | None) -> tuple[int, str]:
    if not branch:
        return 0, ""
    git = rt.worktrees
    count = git._run_git(["rev-list", "--count", f"{base}..{branch}"], check=False)
    if count.returncode:
        # Finalized runs may already have had their temporary branches removed.
        return 0, ""
    stat = git._run_git(["diff", "--stat", f"{base}...{branch}", "--"], check=False)
    return int(count.stdout.strip() or 0), stat.stdout.strip() if not stat.returncode else ""


class RunReport:
    """Collect once for both structured clients and the terminal renderer."""

    def __init__(self, rt: TreeRuntime, run_id: str):
        meta = rt.store.get_run_meta(run_id)
        if meta is None:
            raise RunNotFoundError(f"Run {run_id!r} not found")
        self.nodes = rt.store.list_nodes(run_id)
        self.metrics = rt.get_run_metrics(run_id)
        root = self.nodes.get("root")
        base = str(meta["base_branch"])
        ahead, stat = _buffer_diff(rt, base, root.buffer_branch if root else None)
        active = rt.active_children(run_id, self.nodes)
        pending = rt.store.pending_escalations(run_id)
        ready = (
            ahead > 0 and not active and not pending
            and root is not None and root.status == NodeStatus.RUNNING
            and not root.terminating and not rt.has_worker(run_id, "root")
            and not rt.store.pending_merges(run_id)
        )
        self.data = {
            "run_id": run_id,
            "workflow_version": meta["workflow_version"],
            "base_branch": base,
            "commits_ahead": ahead,
            "ready_to_finalize": ready,
            "delivery": rt.delivery_status(run_id) or None,
            "root_agent": root.model.value if root else None,
            "repairs": rt.recovery_actions(run_id),
            "usage_warnings": rt.store.usage_warnings(run_id),
            "active_children": active,
            "pending_escalations": pending,
            "diff_stat": stat,
            "root_usage_recorded": "root" in self.metrics.by_node,
            "version_trend": rt.get_version_trend(),
        }

    def as_dict(self) -> dict:
        return {**self.data, "metrics": self.metrics.model_dump(mode="json")}
