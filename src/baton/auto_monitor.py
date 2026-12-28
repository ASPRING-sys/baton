"""Shared auto-monitor helper for CLI `init-run` and MCP `atree_init_run`."""
from __future__ import annotations

import argparse
import os
from pathlib import Path
from typing import Any
import uuid

from baton import daemon
from baton.daemon_routing import routing_order
from baton.models import ModelKind

_RECOVERY_CMD = "Run created. Retry baton daemon start --takeover with a valid binding."
_NO_HINT_RECOVERY = (
    "Run created without monitor. Arm later with "
    "`baton daemon start --takeover --host-pid <PID>` "
    "(or `--thread-id <UUID>` for a Codex root)."
)
_CHILD_NODE_RECOVERY = (
    "Auto-monitor skipped inside a Baton child node. "
    "Pass --daemon explicitly if intended."
)


def _validate_uuid_arg(raw: Any, name: str) -> str | None:
    if raw is None:
        return None
    if not isinstance(raw, str) or not raw.strip():
        raise ValueError(f"'{name}' must be a valid UUID string")
    try:
        return str(uuid.UUID(raw.strip()))
    except ValueError:
        raise ValueError(f"'{name}' must be a valid UUID string") from None


def build_mcp_monitor_args(args: dict[str, Any]) -> argparse.Namespace:
    """Validate optional MCP monitor inputs before creating a run."""
    mode = args.get("daemon")
    if mode is not None and not isinstance(mode, bool):
        raise ValueError("'daemon' must be a boolean")

    host_pid = args.get("host_pid")
    if host_pid is not None and (
        isinstance(host_pid, bool) or not isinstance(host_pid, int) or host_pid <= 1
    ):
        raise ValueError("'host_pid' must be an integer greater than 1")

    thread_id = _validate_uuid_arg(args.get("thread_id"), "thread_id")
    turn_id = _validate_uuid_arg(args.get("turn_id"), "turn_id")

    return argparse.Namespace(
        daemon=mode,
        host_pid=host_pid,
        thread_id=thread_id,
        turn_id=turn_id,
        interval=None,
        duration=None,
        max_turns=3,
        targets=",".join(routing_order("daemon")),
        takeover=True,
        auto_bind=False,
    )


def arm_init_monitor(
    repo: Path,
    run_id: str,
    root_agent: ModelKind | str,
    args: argparse.Namespace,
    payload: dict[str, Any],
) -> int:
    """Attach detached takeover monitor after init-run / atree_init_run.

    Returns 0 on success (including auto-skip and auto-bind failures) and 1
    only when explicit `daemon=True` fails to bind/start.
    """
    mode = getattr(args, "daemon", None)
    if mode is False:
        payload["daemon"] = {
            "started": False,
            "mode": "disabled",
            "reason": "disabled",
        }
        return 0

    if mode is True:
        args.takeover = True
        args.auto_bind = False
        try:
            payload["daemon"] = daemon.start_service(daemon.Monitor(repo, run_id), args)
        except (OSError, ValueError, RuntimeError) as exc:
            # The run already exists. Never create a second one when repairing a binding.
            payload["daemon_error"] = str(exc) if isinstance(exc, ValueError) else type(exc).__name__
            payload["recovery"] = _RECOVERY_CMD
            return 1
        return 0

    # Auto mode (daemon=None)
    if (os.getenv("BATON_NODE_ID") or "").strip():
        payload["daemon"] = {
            "started": False,
            "mode": "auto",
            "reason": "inside_baton_node",
            "recovery": _CHILD_NODE_RECOVERY,
        }
        return 0

    root_kind = root_agent if isinstance(root_agent, ModelKind) else ModelKind(str(root_agent))
    has_host_pid = getattr(args, "host_pid", None) is not None
    has_codex_thread = root_kind == ModelKind.CODEX and bool(
        (getattr(args, "thread_id", None) or "").strip()
        or (os.getenv("CODEX_THREAD_ID") or "").strip()
    )
    if not (has_host_pid or has_codex_thread):
        payload["daemon"] = {
            "started": False,
            "mode": "auto",
            "reason": "no_binding_hint",
            "recovery": _NO_HINT_RECOVERY,
        }
        return 0

    args.takeover = True
    args.auto_bind = True
    try:
        payload["daemon"] = daemon.start_service(daemon.Monitor(repo, run_id), args)
    except (OSError, ValueError, RuntimeError) as exc:
        payload["daemon"] = {
            "started": False,
            "mode": "auto",
            "reason": "bind_failed",
            "error": str(exc) if isinstance(exc, ValueError) else type(exc).__name__,
            "recovery": _RECOVERY_CMD,
        }
    return 0
