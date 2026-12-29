"""Heterogeneous Agent Adapters (Mock, Codex CLI, DSH NEXT headless).

Strictly reuses the verified local invocation conventions from ~/.agents/skills/:
- CodexAdapter: strips the 5 CODEX_* IPC env vars, passes --ephemeral,
  approval_policy="never", model_reasoning_effort=<effort>, and literal stdin.
- DshAdapter: sets ELECTRON_RUN_AS_NODE=1, validates DSH effort in {low, high, max}
  and verifies the corresponding account-*.yml overlay, defaults to read-only,
  and never exposes raw stderr reasoning/credentials.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import sys
import tempfile
from dataclasses import dataclass
from pathlib import Path

from baton.catalog import native_default
from baton.registry import LEGACY_IDS
from baton.models import (
    AgentNode,
    DSH_SUPPORTED_EFFORTS,
    EffortLevel,
    ModelKind,
    NodeRole,
    WriteMode,
)
from baton.python_env import apply_worker_python_env
from baton.resilience import is_provider_quota_exhausted

CODEX_STRIP_ENV_VARS: tuple[str, ...] = (
    "CODEX_APP_RUNTIME_CLI_PATH",
    "CODEX_WINDOWS_REGISTERED_CORE",
    "CODEX_APP_TOOLS_PIPE_PATH",
    "CODEX_POWERSHELL_PATH",
    "CODEX_INTERNAL_ORIGINATOR_OVERRIDE",
)

DSH_PROFILE_FILES: dict[EffortLevel, str] = {
    EffortLevel.LOW: "account-low.yml",
    EffortLevel.HIGH: "account.yml",
    EffortLevel.MAX: "account-max.yml",
}

DEFAULT_DSH_PRO_MODEL = LEGACY_IDS["dsh_pro"].partition("/")[2]
_DSH_MODEL_ID_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}\Z")


def _validate_dsh_model_id(model_id: str) -> str:
    if (
        not isinstance(model_id, str)
        or ".." in model_id
        or not _DSH_MODEL_ID_PATTERN.match(model_id)
    ):
        raise AdapterConfigError(
            f"Invalid DSH model_id {model_id!r}: must match [A-Za-z0-9][A-Za-z0-9._-]{{0,127}} without '..'"
        )
    return model_id


def is_codex_quota_exhausted(exit_code: int, stdout: str, stderr: str) -> bool:
    """Detect whether a Codex CLI failure indicates subscription quota / rate-limit exhaustion."""
    return is_provider_quota_exhausted(ModelKind.CODEX, exit_code, stdout, stderr)


class AdapterConfigError(RuntimeError):
    """Raised when an adapter's local binary, effort profile, or permissions are invalid."""


def _resolve_codex_cmd(explicit: Path | None) -> Path:
    if explicit is not None:
        return explicit
    env_cmd = os.environ.get("BATON_CODEX_CMD")
    if env_cmd and env_cmd.strip():
        return Path(env_cmd)
    for name in ("codex", "codex.cmd"):
        found = shutil.which(name)
        if found:
            return Path(found)
    return Path(os.environ.get("APPDATA", "")) / "npm" / "codex.cmd"


def _resolve_claude_cmd(explicit: Path | None) -> Path:
    if explicit is not None:
        return explicit
    env_cmd = os.environ.get("BATON_CLAUDE_CMD")
    if env_cmd and env_cmd.strip():
        return Path(env_cmd)
    for name in ("claude", "claude.cmd"):
        found = shutil.which(name)
        if found:
            return Path(found)
    return Path("claude")


def _resolve_agy_cmd(explicit: Path | None) -> Path:
    if explicit is not None:
        return explicit
    env_cmd = os.environ.get("BATON_AGY_CMD")
    if env_cmd and env_cmd.strip():
        return Path(env_cmd)
    found = shutil.which("agy")
    if found:
        return Path(found)
    localappdata = os.environ.get("LOCALAPPDATA", "").strip()
    if localappdata:
        return Path(localappdata) / "agy" / "bin" / "agy.exe"
    return Path("agy")


def _resolve_simple_cli_cmd(
    explicit: Path | None,
    env_var: str,
    binary_name: str,
) -> Path:
    if explicit is not None:
        return explicit
    env_cmd = os.environ.get(env_var)
    if env_cmd and env_cmd.strip():
        return Path(env_cmd)
    found = shutil.which(binary_name)
    if found:
        return Path(found)
    return Path(binary_name)


def _resolve_dsh_paths(
    dsh_exe: Path | None, dsh_cli_js: Path | None
) -> tuple[Path, Path]:
    exe = dsh_exe
    if exe is None:
        env_exe = os.environ.get("BATON_DSH_EXE")
        if env_exe and env_exe.strip():
            exe = Path(env_exe)
    if exe is None:
        found = shutil.which("dsh")
        if found:
            exe = Path(found)
    if exe is None:
        candidates: list[Path] = []
        localappdata = os.environ.get("LOCALAPPDATA", "")
        if localappdata:
            candidates.append(
                Path(localappdata) / "Programs" / "DSH NEXT" / "DSH NEXT.exe"
            )
        candidates.append(Path(r"D:\DSH\DSH NEXT\DSH NEXT.exe"))
        existing = next((p for p in candidates if p.is_file()), None)
        exe = existing if existing is not None else candidates[-1]

    cli_js = dsh_cli_js
    if cli_js is None:
        env_cli = os.environ.get("BATON_DSH_CLI_JS")
        if env_cli and env_cli.strip():
            cli_js = Path(env_cli)
    if cli_js is None:
        cli_js = (
            exe.parent
            / "resources"
            / "app.asar"
            / "node_modules"
            / "@deepseek-ai"
            / "dsh"
            / "lib"
            / "bin.js"
        )
    return exe, cli_js


@dataclass(frozen=True, slots=True)
class PreparedInvocation:
    cmd: list[str]
    env: dict[str, str]
    stdin_text: str | None
    suppress_stderr: bool = False


def _inject_atree_env(
    env: dict[str, str],
    node: AgentNode,
    worktree_path: Path,
) -> dict[str, str]:
    # A model selection belongs to this invocation, never to nested baton commands.
    out = {k: v for k, v in env.items() if k.upper() != "BATON_MODEL_OVERRIDE"}
    out = apply_worker_python_env(worktree_path, out)
    out["BATON_RUN_ID"] = node.run_id
    out["BATON_NODE_ID"] = node.node_id
    out["BATON_ROLE"] = node.role.value
    out["BATON_DEPTH"] = str(node.depth)
    out["BATON_WRITE_MODE"] = node.contract.write_mode.value
    out["BATON_WORKTREE_PATH"] = str(worktree_path.resolve())
    # Never let child subagents hang on interactive git auth or push prompts.
    out["GIT_TERMINAL_PROMPT"] = "0"
    out["GIT_ASKPASS"] = ""
    if "BATON_REPO_ROOT" not in out:
        for p in worktree_path.resolve().parents:
            if p.name == ".baton":
                out["BATON_REPO_ROOT"] = str(p.parent)
                break
    return out


def _repo_root_add_dir(
    node: AgentNode,
    env: dict[str, str],
    worktree_path: Path,
) -> str | None:
    """Grant ROOT and MANAGER worktrees access to the owning repo root for baton commands."""
    if node.role not in (NodeRole.ROOT, NodeRole.MANAGER):
        return None
    repo_root = env.get("BATON_REPO_ROOT", "").strip()
    if not repo_root:
        return None
    try:
        if Path(repo_root).resolve() == worktree_path.resolve():
            return None
    except OSError:
        pass
    return repo_root


class MockAdapter:
    """Zero-token deterministic Python worker for testing and zero-quota simulation."""

    name = "mock"

    def prepare(
        self,
        node: AgentNode,
        worktree_path: Path,
        prompt: str,
        *,
        base_env: dict[str, str] | None = None,
    ) -> PreparedInvocation:
        env = _inject_atree_env(base_env if base_env is not None else dict(os.environ), node, worktree_path)
        src_root = str(Path(__file__).resolve().parents[2])
        existing_pp = env.get("PYTHONPATH", "")
        if existing_pp:
            existing_norm = {
                os.path.normcase(os.path.normpath(p))
                for p in existing_pp.split(os.pathsep)
                if p
            }
            if os.path.normcase(os.path.normpath(src_root)) not in existing_norm:
                env["PYTHONPATH"] = f"{existing_pp}{os.pathsep}{src_root}"
        else:
            env["PYTHONPATH"] = src_root
        cmd = [sys.executable, "-B", "-m", "baton.supervisor.mock_worker"]
        return PreparedInvocation(cmd=cmd, env=env, stdin_text=prompt, suppress_stderr=False)


class CodexAdapter:
    """OpenAI Codex CLI adapter aligned with ~/.agents/skills/codex-subagent/SKILL.md."""

    name = "codex"
    model_id: str | None = None

    def __init__(self, codex_cmd: Path | None = None) -> None:
        self.codex_cmd = _resolve_codex_cmd(codex_cmd)
        self.model_id = native_default(ModelKind.CODEX).provider_model_arg

    def prepare(
        self,
        node: AgentNode,
        worktree_path: Path,
        prompt: str,
        *,
        base_env: dict[str, str] | None = None,
        require_binary: bool = True,
    ) -> PreparedInvocation:
        if require_binary and not self.codex_cmd.is_file():
            raise AdapterConfigError(f"Codex CLI not found at {self.codex_cmd}")

        effort = node.effort or EffortLevel.MEDIUM
        sandbox = (
            "workspace-write"
            if node.contract.write_mode == WriteMode.WORKTREE_WRITE
            else "read-only"
        )

        env = _inject_atree_env(base_env if base_env is not None else dict(os.environ), node, worktree_path)
        override = (os.environ if base_env is None else base_env).get("BATON_MODEL_OVERRIDE", "").strip() or self.model_id
        # Mandatory 5 process-local environment resets (case-insensitive on Windows)
        strip_upper = {k.upper() for k in CODEX_STRIP_ENV_VARS}
        for existing_key in list(env.keys()):
            if existing_key.upper() in strip_upper:
                env.pop(existing_key, None)

        cmd = [str(self.codex_cmd), "exec"]
        if override:
            cmd += ["-m", override]
        cmd += [
            "-c",
            'approval_policy="never"',
            "-c",
            f"model_reasoning_effort={effort.value}",
            "--ephemeral",
            "-s",
            sandbox,
            "--json",
        ]
        if node.role == NodeRole.LEAF:
            cmd.append("--no-subagents")
        cmd += [
            "-",
        ]
        return PreparedInvocation(cmd=cmd, env=env, stdin_text=prompt, suppress_stderr=False)


class DshAdapter:
    """DeepSeek DSH NEXT headless adapter aligned with ~/.agents/skills/dsh-subagent/SKILL.md."""

    name = "dsh"
    default_effort: EffortLevel = EffortLevel.LOW
    _legacy_pro_compat: bool = False

    def __init__(
        self,
        *,
        dsh_exe: Path | None = None,
        dsh_cli_js: Path | None = None,
        skills_dir: Path | None = None,
        model_id: str | None = None,
        overlay_dir: Path | None = None,
    ) -> None:
        self.dsh_exe, self.dsh_cli_js = _resolve_dsh_paths(dsh_exe, dsh_cli_js)
        self._explicit_skills_dir = skills_dir is not None
        self.skills_dir = skills_dir or (Path.home() / ".agents" / "skills" / "dsh-subagent")
        self.model_id = _validate_dsh_model_id(model_id) if model_id is not None else None
        self.overlay_dir = overlay_dir

    def resolve_patch_file(self, effort: EffortLevel) -> Path:
        if effort not in DSH_SUPPORTED_EFFORTS:
            raise AdapterConfigError(
                f"DSH does not support effort={effort.value!r}; allowed: low, high, max"
            )
        patch = self.skills_dir / DSH_PROFILE_FILES[effort]
        if not patch.is_file() and not self._explicit_skills_dir:
            try:
                from baton.discovery import ensure_self_contained_dsh_profiles

                fallback_dir = ensure_self_contained_dsh_profiles()
                candidate = fallback_dir / DSH_PROFILE_FILES[effort]
                if candidate.is_file():
                    patch = candidate
            except Exception:
                pass
        if not patch.is_file():
            raise AdapterConfigError(f"DSH effort overlay missing: {patch}")
        text = patch.read_text(encoding="utf-8")
        if not re.search(rf"^\s*reasoningEffort:\s*{re.escape(effort.value)}\s*$", text, re.MULTILINE):
            raise AdapterConfigError(
                f"DSH effort mismatch in {patch}: expected reasoningEffort: {effort.value}"
            )
        return patch

    def _resolve_overlay_dir(self, worktree_path: Path, node: AgentNode) -> Path:
        """Keep generated overlays outside the child Git worktree and isolated per run/node."""
        if self.overlay_dir is not None:
            return self.overlay_dir
        resolved = worktree_path.resolve()
        for parent in resolved.parents:
            if parent.name == ".baton":
                return parent / "overlays" / node.run_id / node.node_id
        return Path(tempfile.gettempdir()) / "baton-overlays" / node.run_id / node.node_id

    def _patch_filename(self, model_id: str, effort: EffortLevel) -> str:
        if self._legacy_pro_compat or model_id == DEFAULT_DSH_PRO_MODEL:
            return f"dsh-pro-{effort.value}.yml"
        return f"dsh-{model_id}-{effort.value}.yml"

    def _ensure_model_patch(
        self, effort: EffortLevel, worktree_path: Path, node: AgentNode
    ) -> Path:
        if effort not in DSH_SUPPORTED_EFFORTS:
            raise AdapterConfigError(
                f"DSH does not support effort={effort.value!r}; allowed: low, high, max"
            )
        if self.model_id is None:
            raise AdapterConfigError("DSH model_id is required to generate a model overlay")
        model_id = _validate_dsh_model_id(self.model_id)
        base_dir = self._resolve_overlay_dir(worktree_path, node)
        base_dir.mkdir(parents=True, exist_ok=True)
        patch = base_dir / self._patch_filename(model_id, effort)
        content = (
            "- id: credentials\n"
            "  disabled: false\n"
            "- id: authorization\n"
            "  disabled: false\n"
            "- id: deepseek-account\n"
            "  disabled: false\n"
            "- id: agent-default-model\n"
            "  config:\n"
            "    provider: deepseek-account\n"
            f"    model: {model_id}\n"
            f"    reasoningEffort: {effort.value}\n"
        )
        # Atomic write via temporary file in the same directory to prevent partial reads under concurrency
        fd, tmp_name = tempfile.mkstemp(prefix=".dsh-overlay-", suffix=".tmp", dir=str(base_dir))
        try:
            with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fh:
                fh.write(content)
            os.replace(tmp_name, patch)
        except Exception:
            try:
                os.unlink(tmp_name)
            except OSError:
                pass
            raise
        return patch

    def prepare(
        self,
        node: AgentNode,
        worktree_path: Path,
        prompt: str,
        *,
        base_env: dict[str, str] | None = None,
        require_binary: bool = True,
    ) -> PreparedInvocation:
        if require_binary and not self.dsh_exe.is_file():
            raise AdapterConfigError(f"DSH NEXT executable not found at {self.dsh_exe}")

        effort = node.effort or self.default_effort
        if self.model_id is not None:
            patch = self._ensure_model_patch(effort, worktree_path, node)
        else:
            patch = self.resolve_patch_file(effort)

        # Default strictly to read-only; only allow worktree writes when contract explicitly requests it.
        perm_mode = (
            "workspace-write"
            if node.contract.write_mode == WriteMode.WORKTREE_WRITE
            else "read-only"
        )

        env = _inject_atree_env(
            base_env if base_env is not None else dict(os.environ), node, worktree_path
        )
        env["ELECTRON_RUN_AS_NODE"] = "1"
        if self.model_id is not None and (
            self._legacy_pro_compat or self.model_id == DEFAULT_DSH_PRO_MODEL
        ):
            env["BATON_DSH_PRO_MODEL"] = self.model_id

        cmd = [
            str(self.dsh_exe),
            str(self.dsh_cli_js),
            "--profile",
            "headless",
            "--patch",
            str(patch),
            "--permission-mode",
            perm_mode,
            "--approval-policy",
            "never",
            "--json",
        ]
        add_dir = _repo_root_add_dir(node, env, worktree_path)
        if add_dir:
            cmd += ["--add-dir", add_dir]
        cmd.append("-")
        # Pass prompt via stdin (`-`) to avoid argv length/flag-injection hazards;
        # --json emits per-step real measured token usage; never expose stderr reasoning/credentials.
        return PreparedInvocation(cmd=cmd, env=env, stdin_text=prompt, suppress_stderr=True)


class DshProAdapter(DshAdapter):
    """Legacy import retained for old Python clients."""

    name = "dsh_pro"
    default_effort: EffortLevel = EffortLevel.HIGH
    _legacy_pro_compat: bool = True

    def __init__(
        self,
        *,
        dsh_exe: Path | None = None,
        dsh_cli_js: Path | None = None,
        overlay_dir: Path | None = None,
        model_id: str | None = None,
    ) -> None:
        resolved_model = (
            model_id
            if model_id is not None
            else (os.environ.get("BATON_DSH_PRO_MODEL") or DEFAULT_DSH_PRO_MODEL)
        )
        super().__init__(
            dsh_exe=dsh_exe,
            dsh_cli_js=dsh_cli_js,
            overlay_dir=overlay_dir,
            model_id=resolved_model,
        )


class ClaudeCodeAdapter:
    """Claude Code CLI adapter using headless `-p --output-format json` invocation."""

    name = "claude"

    def __init__(self, claude_cmd: Path | None = None) -> None:
        self.claude_cmd = _resolve_claude_cmd(claude_cmd)

    def prepare(
        self,
        node: AgentNode,
        worktree_path: Path,
        prompt: str,
        *,
        base_env: dict[str, str] | None = None,
        require_binary: bool = True,
    ) -> PreparedInvocation:
        if require_binary and not (
            self.claude_cmd.is_file() or shutil.which(str(self.claude_cmd))
        ):
            raise AdapterConfigError(f"Claude Code CLI not found at {self.claude_cmd}")

        env = _inject_atree_env(
            base_env if base_env is not None else dict(os.environ), node, worktree_path
        )
        # Avoid nested-session refusal when Baton itself runs inside Claude Code.
        for existing_key in list(env.keys()):
            if existing_key.upper() == "CLAUDECODE":
                env.pop(existing_key, None)

        perm_mode = (
            "acceptEdits"
            if node.contract.write_mode == WriteMode.WORKTREE_WRITE
            else "plan"
        )
        cmd = [
            str(self.claude_cmd),
            "-p",
            "--output-format",
            "json",
            "--permission-mode",
            perm_mode,
        ]
        add_dir = _repo_root_add_dir(node, env, worktree_path)
        if add_dir:
            cmd += ["--add-dir", add_dir]
        return PreparedInvocation(cmd=cmd, env=env, stdin_text=prompt, suppress_stderr=False)


class QwenCodeAdapter:
    """Qwen Code CLI adapter using headless `-p --output-format json` invocation."""

    name = "qwen"

    def __init__(self, qwen_cmd: Path | None = None) -> None:
        self.qwen_cmd = _resolve_simple_cli_cmd(qwen_cmd, "BATON_QWEN_CMD", "qwen")

    def prepare(
        self,
        node: AgentNode,
        worktree_path: Path,
        prompt: str,
        *,
        base_env: dict[str, str] | None = None,
        require_binary: bool = True,
    ) -> PreparedInvocation:
        if require_binary and not (
            self.qwen_cmd.is_file() or shutil.which(str(self.qwen_cmd))
        ):
            raise AdapterConfigError(f"Qwen Code CLI not found at {self.qwen_cmd}")

        env = _inject_atree_env(
            base_env if base_env is not None else dict(os.environ), node, worktree_path
        )
        cmd = [str(self.qwen_cmd), "-p", "", "--output-format", "json"]
        if node.contract.write_mode == WriteMode.WORKTREE_WRITE:
            cmd.append("--yolo")
        return PreparedInvocation(cmd=cmd, env=env, stdin_text=prompt, suppress_stderr=False)


class KimiCodeAdapter:
    """Kimi Code CLI adapter using headless `-p` stdin invocation."""

    name = "kimi"

    def __init__(self, kimi_cmd: Path | None = None) -> None:
        self.kimi_cmd = _resolve_simple_cli_cmd(kimi_cmd, "BATON_KIMI_CMD", "kimi")

    def prepare(
        self,
        node: AgentNode,
        worktree_path: Path,
        prompt: str,
        *,
        base_env: dict[str, str] | None = None,
        require_binary: bool = True,
    ) -> PreparedInvocation:
        if require_binary and not (
            self.kimi_cmd.is_file() or shutil.which(str(self.kimi_cmd))
        ):
            raise AdapterConfigError(f"Kimi Code CLI not found at {self.kimi_cmd}")

        env = _inject_atree_env(
            base_env if base_env is not None else dict(os.environ), node, worktree_path
        )
        cmd = [str(self.kimi_cmd), "--print", "--output-format", "stream-json"]
        if node.contract.write_mode == WriteMode.WORKTREE_WRITE:
            cmd.append("--auto")
        return PreparedInvocation(cmd=cmd, env=env, stdin_text=prompt, suppress_stderr=False)


class GeminiCliAdapter:
    """Gemini CLI adapter using headless `-p --output-format json` invocation."""

    name = "gemini"

    def __init__(self, gemini_cmd: Path | None = None) -> None:
        self.gemini_cmd = _resolve_simple_cli_cmd(gemini_cmd, "BATON_GEMINI_CMD", "gemini")

    def prepare(
        self,
        node: AgentNode,
        worktree_path: Path,
        prompt: str,
        *,
        base_env: dict[str, str] | None = None,
        require_binary: bool = True,
    ) -> PreparedInvocation:
        if require_binary and not (
            self.gemini_cmd.is_file() or shutil.which(str(self.gemini_cmd))
        ):
            raise AdapterConfigError(f"Gemini CLI not found at {self.gemini_cmd}")

        env = _inject_atree_env(
            base_env if base_env is not None else dict(os.environ), node, worktree_path
        )
        cmd = [str(self.gemini_cmd), "-p", "", "--output-format", "json"]
        if node.contract.write_mode == WriteMode.WORKTREE_WRITE:
            cmd.append("--yolo")
        return PreparedInvocation(cmd=cmd, env=env, stdin_text=prompt, suppress_stderr=False)


class AgyCliAdapter:
    """Google Antigravity CLI (`agy`) headless adapter."""

    name = "antigravity"
    model_id: str | None = None

    def __init__(self, agy_cmd: Path | None = None) -> None:
        self.agy_cmd = _resolve_agy_cmd(agy_cmd)
        self.profile = native_default(ModelKind.ANTIGRAVITY)

    def prepare(
        self,
        node: AgentNode,
        worktree_path: Path,
        prompt: str,
        *,
        base_env: dict[str, str] | None = None,
        require_binary: bool = True,
    ) -> PreparedInvocation:
        if require_binary and not (
            self.agy_cmd.is_file() or shutil.which(str(self.agy_cmd))
        ):
            raise AdapterConfigError(f"Antigravity CLI not found at {self.agy_cmd}")

        effort = node.effort or EffortLevel.HIGH
        env = _inject_atree_env(
            base_env if base_env is not None else dict(os.environ), node, worktree_path
        )
        override = self.model_id or (os.environ if base_env is None else base_env).get(
            "BATON_MODEL_OVERRIDE", ""
        ).strip()
        model_id = self.profile.invocation_model(effort, override)
        writable = node.contract.write_mode == WriteMode.WORKTREE_WRITE
        cmd = [
            str(self.agy_cmd),
            "--input-format", "stream-json",
            "--output-format", "stream-json",
            "--model",
            model_id,
            "--effort",
            effort.value,
            "--mode",
            "auto" if writable else "plan",
        ]
        add_dir = _repo_root_add_dir(node, env, worktree_path)
        if add_dir:
            cmd += ["--add-dir", add_dir]
        # -p expects an argument. NDJSON keeps the entire prompt off the command line.
        message = json.dumps({"event": "user", "message": {"content": prompt}}, ensure_ascii=False)
        return PreparedInvocation(
            cmd=cmd, env=env, stdin_text=message + "\n", suppress_stderr=False
        )


_NATIVE_ADAPTERS = {
    "codex": CodexAdapter,
    "agy": AgyCliAdapter,
    "qwen": QwenCodeAdapter,
    "kimi": KimiCodeAdapter,
    "gemini": GeminiCliAdapter,
    "claude": ClaudeCodeAdapter,
}


def get_adapter(model: ModelKind):
    """Bind a registered model to its harness. Never execute a persisted command."""
    from baton.catalog import BUILTIN_PROFILES, default_profile_for_provider
    from baton.config import load_global_config
    from baton.supervisor.command_adapter import CommandAdapter

    if model == ModelKind.MOCK:
        return MockAdapter()
    profile = default_profile_for_provider(model)
    if profile is None:
        raise AdapterConfigError(f"Model {model.value!r} has no registered headless adapter")
    native_id = profile.provider_model_arg
    if profile not in BUILTIN_PROFILES:
        cfg = load_global_config()
        row = cfg.row_for(model)
        if not row or not row.enabled:
            raise AdapterConfigError(f"Profile {model.value!r} is disabled or missing")
        if row.command:
            return CommandAdapter(command=row.command, model_id=native_id or profile.model_name,
                                  env=row.env, stdin_mode=row.stdin_mode)
        if not cfg.is_enabled(model):
            raise AdapterConfigError(f"Harness {profile.harness!r} is disabled")
    if profile.harness == "dsh":
        if profile.override_env:
            native_id = os.environ.get(profile.override_env) or native_id
        adapter = DshAdapter(model_id=native_id)
        adapter.default_effort = profile.default_effort or EffortLevel.LOW
        return adapter
    adapter = _NATIVE_ADAPTERS[profile.harness]()
    # The Commander can select a variant via BATON_MODEL_OVERRIDE on the
    # primary adapter. An explicit worker target always binds its own model.
    if isinstance(adapter, AgyCliAdapter):
        adapter.profile = profile
    if isinstance(adapter, CodexAdapter) or (
        isinstance(adapter, AgyCliAdapter) and (model != profile.provider or profile not in BUILTIN_PROFILES)
    ):
        adapter.model_id = native_id
    return adapter
