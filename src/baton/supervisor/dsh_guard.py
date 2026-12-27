"""Recognize repeated environment failures and context budget overruns in DSH events."""
from __future__ import annotations

import json
import re


class DshCommandGuard:
    """Count consecutive shell failures and optionally enforce a per-step context budget.

    Context budget checks inspect only ``type == "status"`` / ``phase == "step_end"``
    events after a step that emitted at least one ``tool_call`` (so more inference is
    expected, avoiding interruption of a completed final response). Per-step context
    size is ``inputTokens + cacheReadTokens + cacheWriteTokens`` (excluding
    ``outputTokens`` and never accumulated across steps).
    """

    _shells = {"pwsh", "powershell", "shell", "bash"}
    _context_fields = ("inputTokens", "cacheReadTokens", "cacheWriteTokens")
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

    def __init__(self, context_budget: int | None = None) -> None:
        self.pending: set[str] = set()
        self.previous: str | None = None
        self.context_budget: int | None = (
            context_budget
            if isinstance(context_budget, int)
            and not isinstance(context_budget, bool)
            and context_budget > 0
            else None
        )
        self._step_used_tool: bool = False

    @classmethod
    def _context_tokens(cls, usage: object) -> int | None:
        if not isinstance(usage, dict):
            return None
        total = 0
        for field in cls._context_fields:
            value = usage.get(field, 0)
            if value is None:
                continue
            if not isinstance(value, int) or isinstance(value, bool) or value < 0:
                return None
            total += value
        return total

    def __call__(self, line: str) -> str | None:
        try:
            event = json.loads(line)
        except (ValueError, RecursionError):
            return None
        if not isinstance(event, dict):
            return None
        event_type = event.get("type")
        if event_type == "status" and event.get("phase") == "step_end":
            used_tool, self._step_used_tool = self._step_used_tool, False
            if self.context_budget is None or not used_tool:
                return None
            used = self._context_tokens(event.get("usage"))
            if used is not None and used > self.context_budget:
                return f"context_budget_exceeded:{used}/{self.context_budget}"
            return None
        if event_type == "tool_call":
            self._step_used_tool = True
            key = event.get("callId")
            if isinstance(key, str) and key and str(event.get("tool")).lower() in self._shells:
                self.pending.add(key)
            return None
        key = event.get("callId")
        if not isinstance(key, str) or not key:
            return None
        if event_type != "tool_result" or key not in self.pending:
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

