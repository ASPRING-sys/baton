"""Read-only Codex app-server queries. Never start, resume or interrupt a turn."""
from __future__ import annotations

import json
import os
import threading
from pathlib import Path
from typing import Any

from baton import __version__
from baton.supervisor.adapters import CODEX_STRIP_ENV_VARS, CodexAdapter
from baton.supervisor.job_windows import ManagedProcessTree


def parse_limits(payload: dict) -> dict:
    limits = payload.get("rateLimits")
    if not isinstance(limits, dict):
        raise ValueError("missing Codex rate limits")
    allowed = payload.get("ordinaryUsageAllowed")
    if allowed is not None and not isinstance(allowed, bool):
        raise ValueError("invalid Codex allowance")
    result = {"ordinary_allowed": allowed, "limit_reached": bool(limits.get("rateLimitReachedType"))}
    for slot in ("primary", "secondary"):
        window = limits.get(slot)
        if window is None:
            continue
        if not isinstance(window, dict):
            raise ValueError("invalid Codex window")
        used = window.get("usedPercent")
        if type(used) not in (int, float) or not 0 <= used <= 100:
            raise ValueError("invalid Codex percentage")
        result[slot] = {"used_percent": used}
        for field, key in (("windowDurationMins", "minutes"), ("resetsAt", "reset_time")):
            value = window.get(field)
            if value is not None and (type(value) is not int or value < 0):
                raise ValueError("invalid Codex window metadata")
            result[slot][key] = value
    if allowed is None and not any(k in result for k in ("primary", "secondary")):
        raise ValueError("empty Codex rate limits")
    return result


def _request(proc, request_id: int, method: str, params: dict) -> dict:
    proc.stdin.write(json.dumps({"id": request_id, "method": method, "params": params}) + "\n")
    proc.stdin.flush()
    for line in proc.stdout:
        message = json.loads(line)
        if not isinstance(message, dict) or message.get("id") != request_id or "method" in message:
            continue
        if not isinstance(message.get("result"), dict):
            raise ValueError("Codex RPC request failed")
        return message["result"]
    raise ValueError("Codex RPC closed")


def read_codex_usage(thread_id: str | None = None, timeout_s: float = 20) -> dict[str, Any]:
    # Keep stdin open until the response arrives. Early EOF can discard queued RPCs.
    env = {k: v for k, v in os.environ.items() if k not in CODEX_STRIP_ENV_VARS}
    tree = ManagedProcessTree(
        [str(CodexAdapter().codex_cmd), "app-server"], cwd=Path.home(), env=env,
        interactive_stdin=True, suppress_stderr=True,
    )
    timer = threading.Timer(timeout_s, tree.terminate_tree, kwargs={"close_pipes": False})
    timer.daemon = True
    timer.start()
    try:
        proc = tree.proc
        _request(proc, 1, "initialize", {
            "clientInfo": {"name": "baton_monitor", "version": __version__},
            "capabilities": {"experimentalApi": True},
        })
        proc.stdin.write('{"method":"initialized"}\n')
        result = parse_limits(_request(proc, 2, "account/rateLimits/read", {
            "excludeResetCreditDetails": True,
        }))
        if thread_id:
            try:
                page = _request(proc, 3, "thread/turns/list", {
                    "threadId": thread_id, "limit": 1, "sortDirection": "desc",
                    "itemsView": "notLoaded",
                })
                turns = page.get("data")
                turn = turns[0] if isinstance(turns, list) and turns else {}
                result["turn"] = turn_summary(turn)
            except (ValueError, OSError):
                result["turn"] = {"state": "unknown"}
        return result
    finally:
        timer.cancel()
        timer.join()
        tree.wait_and_collect(timeout_s=2)


def turn_summary(turn: dict) -> dict:
    """Persist no assistant content, user input, error messages, or account IDs."""
    if not isinstance(turn, dict):
        return {"state": "unknown"}
    state = turn.get("status")
    error = turn.get("error")
    return {
        "id": turn.get("id") if isinstance(turn.get("id"), str) else None,
        "state": state if state in ("failed", "completed", "interrupted", "inProgress") else "unknown",
        "ended": type(turn.get("completedAt")) is int and turn["completedAt"] > 0,
        "quota_error": isinstance(error, dict) and error.get("codexErrorInfo") == "usageLimitExceeded",
    }
