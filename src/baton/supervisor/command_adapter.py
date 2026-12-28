"""Generic trusted local CLI adapter for Baton.

Executes a configured local CLI executable directly (no shell, no env/tilde
expansion) with strict single-pass placeholder substitution, verbatim stdin
prompt delivery by default, and isolated environment injection.
"""

from __future__ import annotations

import os
import re
import shutil
from pathlib import Path

from baton.models import AgentNode, EffortLevel
from baton.supervisor.adapters import (
    AdapterConfigError,
    PreparedInvocation,
    _inject_atree_env,
)

ALLOWED_PLACEHOLDERS: frozenset[str] = frozenset(
    {"model", "effort", "workspace", "write_mode", "prompt"}
)
_PLACEHOLDER_RE = re.compile(r"\{([^{}]*)\}")


def _validate_no_nul(value: str, label: str) -> None:
    if "\x00" in value:
        raise AdapterConfigError(f"NUL byte is forbidden in {label}")


def _validate_exe_literal(exe: str) -> None:
    if not isinstance(exe, str):
        raise AdapterConfigError("Command executable must be a string")
    _validate_no_nul(exe, "command executable")
    if "\r" in exe or "\n" in exe:
        raise AdapterConfigError("Control characters are forbidden in command executable")
    if not exe or not exe.strip():
        raise AdapterConfigError("Command executable must not be empty")
    if "{" in exe or "}" in exe:
        raise AdapterConfigError("Placeholders are not allowed in command executable")

    exe_path = Path(exe)
    if not exe_path.is_absolute():
        if "/" in exe or "\\" in exe or exe_path.drive or exe in (".", ".."):
            raise AdapterConfigError(
                "Command executable must be an absolute path or a bare executable name on PATH"
            )


def _validate_arg_template(arg: str, *, stdin_mode: bool) -> bool:
    """Validate one argv template and return True if it is a standalone {prompt}."""
    if not isinstance(arg, str):
        raise AdapterConfigError("All command arguments must be strings")
    _validate_no_nul(arg, "command argument")

    pos = 0
    has_prompt = False
    for match in _PLACEHOLDER_RE.finditer(arg):
        outside = arg[pos : match.start()]
        if "{" in outside or "}" in outside:
            raise AdapterConfigError(f"Malformed placeholder syntax in argument: {arg!r}")
        name = match.group(1)
        if name not in ALLOWED_PLACEHOLDERS:
            raise AdapterConfigError(f"Unsupported placeholder {{{name}}} in argument")
        if name == "prompt":
            has_prompt = True
        pos = match.end()

    tail = arg[pos:]
    if "{" in tail or "}" in tail:
        raise AdapterConfigError(f"Malformed placeholder syntax in argument: {arg!r}")

    if has_prompt:
        if stdin_mode:
            raise AdapterConfigError("{prompt} placeholder is forbidden when stdin_mode is True")
        if arg != "{prompt}":
            raise AdapterConfigError(
                "{prompt} placeholder must be a standalone argument when stdin_mode is False"
            )
        return True
    return False


def _validate_static_env(env: dict[str, str] | None) -> dict[str, str]:
    if env is None:
        return {}
    if not isinstance(env, dict):
        raise AdapterConfigError("Static env must be a dict[str, str] or None")
    validated: dict[str, str] = {}
    for key, value in env.items():
        if not isinstance(key, str) or not key:
            raise AdapterConfigError("Environment variable names must be non-empty strings")
        if "\x00" in key or "\r" in key or "\n" in key or "=" in key:
            raise AdapterConfigError(f"Invalid environment variable name: {key!r}")
        if not isinstance(value, str):
            raise AdapterConfigError(
                f"Environment variable value for {key!r} must be a string"
            )
        if "\x00" in value:
            raise AdapterConfigError(
                f"NUL byte is forbidden in environment variable {key!r}"
            )
        validated[key] = value
    return validated


class CommandAdapter:
    """Generic trusted local CLI adapter with strict argv/env/prompt isolation."""

    name = "command"

    def __init__(
        self,
        *,
        command: list[str],
        model_id: str,
        stdin_mode: bool = True,
        env: dict[str, str] | None = None,
    ) -> None:
        if not isinstance(stdin_mode, bool):
            raise AdapterConfigError("stdin_mode must be a bool")
        if not isinstance(model_id, str) or not model_id.strip():
            raise AdapterConfigError("model_id must be a non-empty string")
        _validate_no_nul(model_id, "model_id")
        if "\r" in model_id or "\n" in model_id:
            raise AdapterConfigError("Control characters are forbidden in model_id")

        if isinstance(command, (str, bytes)) or not isinstance(command, (list, tuple)):
            raise AdapterConfigError("command must be a non-empty list of strings")
        if len(command) == 0:
            raise AdapterConfigError("command must not be empty")

        exe = command[0]
        _validate_exe_literal(exe)

        prompt_placeholders = 0
        for arg in command[1:]:
            if _validate_arg_template(arg, stdin_mode=stdin_mode):
                prompt_placeholders += 1
        if prompt_placeholders > 1:
            raise AdapterConfigError("{prompt} placeholder may appear at most once")

        self._command: tuple[str, ...] = tuple(command)
        self.model_id: str = model_id
        self.stdin_mode: bool = stdin_mode
        self._env: dict[str, str] = _validate_static_env(env)
        self._has_prompt_placeholder: bool = prompt_placeholders == 1

    def __repr__(self) -> str:
        env_keys = tuple(sorted(self._env.keys()))
        return (
            f"CommandAdapter(exe={self._command[0]!r}, model_id={self.model_id!r}, "
            f"stdin_mode={self.stdin_mode!r}, env_keys={env_keys!r})"
        )

    def _resolve_exe(self, *, require_binary: bool) -> str:
        exe = self._command[0]
        exe_path = Path(exe)
        if exe_path.is_absolute():
            if require_binary and not exe_path.is_file():
                raise AdapterConfigError(f"Command executable not found at {exe!r}")
            return str(exe_path)

        found = shutil.which(exe)
        if found is None:
            if require_binary:
                raise AdapterConfigError(f"Command executable not found on PATH: {exe!r}")
            return exe
        return found

    def prepare(
        self,
        node: AgentNode,
        worktree_path: Path,
        prompt: str,
        *,
        base_env: dict[str, str] | None = None,
        require_binary: bool = True,
    ) -> PreparedInvocation:
        if not isinstance(prompt, str):
            raise AdapterConfigError("prompt must be a string")
        _validate_no_nul(prompt, "prompt")

        workspace_str = str(worktree_path.resolve())
        _validate_no_nul(workspace_str, "workspace path")

        resolved_exe = self._resolve_exe(require_binary=require_binary)
        effort = (node.effort or EffortLevel.MEDIUM).value
        write_mode = node.contract.write_mode.value

        values: dict[str, str] = {
            "model": self.model_id,
            "effort": effort,
            "workspace": workspace_str,
            "write_mode": write_mode,
            "prompt": prompt,
        }

        cmd: list[str] = [resolved_exe]
        for template in self._command[1:]:
            if template == "{prompt}":
                cmd.append(prompt)
            else:
                rendered = _PLACEHOLDER_RE.sub(
                    lambda m: values[m.group(1)],
                    template,
                )
                cmd.append(rendered)

        if not self.stdin_mode and not self._has_prompt_placeholder:
            cmd.append(prompt)

        merged_env = dict(base_env) if base_env is not None else dict(os.environ)
        for key, value in self._env.items():
            if key.upper().startswith("BATON_"):
                continue
            merged_env[key] = value

        final_env = _inject_atree_env(merged_env, node, worktree_path)
        stdin_text = prompt if self.stdin_mode else None
        return PreparedInvocation(
            cmd=cmd,
            env=final_env,
            stdin_text=stdin_text,
            suppress_stderr=False,
        )
