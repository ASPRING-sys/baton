"""Recognize repeated environment failures in DSH command results, never model prose."""
from __future__ import annotations

import json
import re


class DshCommandGuard:
    """Count consecutive failures of the same kind across separate shell calls."""

    _shells = {"pwsh", "powershell", "shell", "bash"}
    # DSH uses status=completed even when the command printed a Python traceback.
    _errors = (
        ("permission", re.compile(
            r"(?im)^\s*(?:E\s+)?(?:PermissionError:|.*?\[WinError 5\]|"
            r"(?:FAILED: )?Access to the path .+ is denied\.?$)"
        )),
        ("missing_module", re.compile(r"(?m)^\s*(?:E\s+)?ModuleNotFoundError: No module named ")),
        ("missing_command", re.compile(
            r"(?im)^(?:.+: command not found|.*is not recognized as (?:an internal|the name of))"
        )),
    )

    def __init__(self) -> None:
        self.pending: set[str] = set()
        self.previous: str | None = None

    def __call__(self, line: str) -> str | None:
        try:
            event = json.loads(line)
        except (ValueError, RecursionError):
            return None
        if not isinstance(event, dict):
            return None
        key = event.get("callId")
        if not isinstance(key, str) or not key:
            return None
        if event.get("type") == "tool_call" and str(event.get("tool")).lower() in self._shells:
            self.pending.add(key)
        if event.get("type") != "tool_result" or key not in self.pending:
            return None
        self.pending.remove(key)
        text = event.get("result")
        if not isinstance(text, str):
            return None
        kind = next((name for name, pattern in self._errors if pattern.search(text[-16384:])), None)
        previous, self.previous = self.previous, kind
        if kind and previous == kind:
            return f"repeated_environment_error:{kind}"
        return None

