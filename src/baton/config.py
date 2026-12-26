"""User-level global Baton configuration (`~/.baton/config.yaml`) and local CLI auto-discovery.

Designed for Chat-First zero-friction workflows:
- Configured once per machine (never copied or cloned into business repositories).
- Automatically discovers locally installed Codex CLI and DeepSeek DSH NEXT binaries,
  while strictly honoring user quota switches (`codex_enabled`, `dsh_enabled`, `dsh_pro_enabled`)
  so Root Agents never silently burn exhausted or restricted quotas.
"""

from __future__ import annotations

import os
import shutil
import tempfile
from collections.abc import Mapping
from pathlib import Path
from typing import Any, Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field, model_validator

from baton.models import EffortLevel, RunPolicy

_CONFIG_HEADER = (
    "# Baton Global User Configuration (~/.baton/config.yaml)\n"
    "# Configured once per machine and automatically inherited by every repository.\n"
    "# Toggle Codex anytime via: `baton config --enable-codex` / `--disable-codex`\n\n"
)


class CustomProviderSpec(BaseModel):
    """Machine-level declaration for a user-supplied CLI provider."""

    model_config = ConfigDict(extra="forbid")

    tier: Literal[1, 2, 3] = 2
    command: list[str]
    stdin_mode: bool = True
    env: dict[str, str] = Field(default_factory=dict)
    quota_patterns: list[str] = Field(default_factory=list)


class MediaProviderSpec(BaseModel):
    """Machine-level declaration for a declarative multimodal media provider."""

    model_config = ConfigDict(extra="forbid")

    modality: Literal["image", "video", "audio"]
    kind: Literal[
        "http_openai_image", "http_generic", "cli", "agy_image", "mock"
    ] = "http_generic"
    endpoint: str | None = None
    command: list[str] = Field(default_factory=list)
    model: str = ""
    api_key_env: str | None = None
    tier: Literal[1, 2, 3] = 1
    quota_patterns: list[str] = Field(default_factory=list)


RoutingStrategy = Literal["smart_hybrid", "subscription_first", "preserve_flagship"]

ModelChoice = Literal[
    "antigravity", "dsh", "dsh_pro", "claude", "codex", "qwen", "kimi", "gemini", "mock"
]


class GlobalConfig(BaseModel):
    """Machine-level default routing, concurrency, and bootstrap preferences."""

    model_config = ConfigDict(extra="forbid")

    routing_strategy: RoutingStrategy = "smart_hybrid"
    default_leaf_model: ModelChoice = "dsh"
    default_leaf_effort: EffortLevel = EffortLevel.LOW
    heavy_task_model: ModelChoice = "dsh_pro"
    heavy_task_effort: EffortLevel = EffortLevel.HIGH
    default_leaf_model_override: bool = False
    heavy_task_model_override: bool = False

    # Quota switches (prevent silent quota burn on exhausted/expensive tiers)
    codex_enabled: bool = False
    claude_enabled: bool = True
    dsh_enabled: bool = True
    dsh_pro_enabled: bool = True
    qwen_enabled: bool = True
    kimi_enabled: bool = True
    gemini_enabled: bool = True
    antigravity_enabled: bool = True
    worktrees_root: str | None = None

    auto_handoff_codex_to_dsh_pro: bool = True
    allow_upgrade_on_exhaustion: bool = True
    allow_downgrade_manager: bool = False
    auto_init_git: bool = True

    max_depth: int = Field(default=3, ge=1, le=8)
    max_parallel_codex: int = Field(default=2, ge=0, le=16)
    max_parallel_dsh: int = Field(default=4, ge=0, le=32)
    max_parallel_dsh_pro: int = Field(default=2, ge=0, le=16)
    default_timeout_s: float = Field(default=180.0, ge=10.0, le=1800.0)
    custom_providers: dict[str, CustomProviderSpec] = Field(default_factory=dict)
    media_providers: dict[str, MediaProviderSpec] = Field(default_factory=dict)

    @model_validator(mode="after")
    def _sync_explicit_model_overrides(self) -> GlobalConfig:
        if (
            "default_leaf_model" in self.model_fields_set
            and "default_leaf_model_override" not in self.model_fields_set
        ):
            self.default_leaf_model_override = True
        if (
            "heavy_task_model" in self.model_fields_set
            and "heavy_task_model_override" not in self.model_fields_set
        ):
            self.heavy_task_model_override = True
        return self

    def model_copy(
        self,
        *,
        update: Mapping[str, Any] | None = None,
        deep: bool = False,
    ) -> GlobalConfig:
        merged_update = dict(update) if update else None
        if merged_update is not None:
            if (
                "default_leaf_model" in merged_update
                and "default_leaf_model_override" not in merged_update
            ):
                merged_update["default_leaf_model_override"] = True
            if (
                "heavy_task_model" in merged_update
                and "heavy_task_model_override" not in merged_update
            ):
                merged_update["heavy_task_model_override"] = True
        return super().model_copy(update=merged_update, deep=deep)

    def explicit_leaf_model(self) -> ModelChoice | None:
        if self.default_leaf_model_override or self.default_leaf_model != "dsh":
            return self.default_leaf_model
        return None

    def explicit_heavy_model(self) -> ModelChoice | None:
        if self.heavy_task_model_override or self.heavy_task_model != "dsh_pro":
            return self.heavy_task_model
        return None

    def to_run_policy(
        self,
        *,
        max_depth: int | None = None,
        max_parallel_codex: int | None = None,
        max_parallel_dsh: int | None = None,
        max_parallel_dsh_pro: int | None = None,
    ) -> RunPolicy:
        return RunPolicy(
            max_depth=self.max_depth if max_depth is None else max_depth,
            max_parallel_codex=(
                self.max_parallel_codex if max_parallel_codex is None else max_parallel_codex
            ),
            max_parallel_dsh=(
                self.max_parallel_dsh if max_parallel_dsh is None else max_parallel_dsh
            ),
            max_parallel_dsh_pro=(
                self.max_parallel_dsh_pro if max_parallel_dsh_pro is None else max_parallel_dsh_pro
            ),
            auto_handoff_codex_to_dsh_pro=self.auto_handoff_codex_to_dsh_pro,
        )


def get_global_config_path() -> Path:
    override = os.environ.get("BATON_CONFIG_PATH")
    if override and override.strip():
        return Path(override).expanduser().resolve()
    return (Path.home() / ".baton" / "config.yaml").resolve()


def load_global_config(path: Path | None = None) -> GlobalConfig:
    cfg_path = path or get_global_config_path()
    if not cfg_path.is_file():
        return GlobalConfig()
    raw = yaml.safe_load(cfg_path.read_text(encoding="utf-8"))
    if raw is None:
        return GlobalConfig()
    if not isinstance(raw, dict):
        raise ValueError(f"Global config {cfg_path} must be a YAML mapping")
    data = dict(raw)
    if "default_leaf_model_override" not in data:
        data["default_leaf_model_override"] = (
            "default_leaf_model" in data and data["default_leaf_model"] != "dsh"
        )
    if "heavy_task_model_override" not in data:
        data["heavy_task_model_override"] = (
            "heavy_task_model" in data and data["heavy_task_model"] != "dsh_pro"
        )
    return GlobalConfig.model_validate(data)


def save_global_config(cfg: GlobalConfig, path: Path | None = None) -> Path:
    cfg_path = path or get_global_config_path()
    cfg_path.parent.mkdir(parents=True, exist_ok=True)
    body = yaml.safe_dump(
        cfg.model_dump(mode="json"),
        sort_keys=False,
        allow_unicode=True,
    )
    content = _CONFIG_HEADER + body
    fd, tmp_name = tempfile.mkstemp(prefix=".config-", suffix=".tmp", dir=str(cfg_path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(content)
        os.replace(tmp_name, cfg_path)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise
    return cfg_path


def ensure_global_config(path: Path | None = None) -> tuple[GlobalConfig, Path]:
    cfg_path = path or get_global_config_path()
    if cfg_path.is_file():
        return load_global_config(cfg_path), cfg_path
    cfg = GlobalConfig()
    save_global_config(cfg, cfg_path)
    return cfg, cfg_path


def detect_local_adapters(
    cfg: GlobalConfig,
    *,
    codex_cmd: Path | None = None,
    claude_cmd: Path | None = None,
    dsh_exe: Path | None = None,
    dsh_skills_dir: Path | None = None,
    qwen_cmd: Path | None = None,
    kimi_cmd: Path | None = None,
    gemini_cmd: Path | None = None,
    agy_cmd: Path | None = None,
) -> dict[str, Any]:
    """Detect locally installed agent CLIs and compute active routing respecting quota switches."""
    discovery_data: dict[str, Any] | None = None

    def _discovery() -> dict[str, Any]:
        nonlocal discovery_data
        if discovery_data is None:
            try:
                from baton import discovery as _discovery_mod

                data = _discovery_mod.discover_local_ecosystem(check_registry=True)
                discovery_data = data if isinstance(data, dict) else {}
            except Exception:
                discovery_data = {}
        return discovery_data

    def _discovered_cli_executable(name: str) -> Path | None:
        try:
            providers = _discovery().get("cli_providers", [])
        except Exception:
            return None
        if not isinstance(providers, list):
            return None
        for item in providers:
            if not isinstance(item, dict) or item.get("name") != name:
                continue
            if not item.get("installed"):
                continue
            executable = item.get("executable")
            if not executable:
                continue
            try:
                candidate = Path(str(executable))
            except Exception:
                continue
            if candidate.is_file():
                return candidate
        return None

    if codex_cmd is not None:
        resolved_codex = codex_cmd
    elif os.environ.get("BATON_CODEX_CMD", "").strip():
        resolved_codex = Path(os.environ["BATON_CODEX_CMD"])
    else:
        resolved_codex = _discovered_cli_executable("codex")
        if resolved_codex is None:
            resolved_codex = Path(os.environ.get("APPDATA", "")) / "npm" / "codex.cmd"

    if claude_cmd is not None:
        resolved_claude = claude_cmd
    elif os.environ.get("BATON_CLAUDE_CMD", "").strip():
        resolved_claude = Path(os.environ["BATON_CLAUDE_CMD"])
    else:
        resolved_claude = _discovered_cli_executable("claude")
        if resolved_claude is None:
            resolved_claude = Path("claude")

    def _resolve_simple(explicit: Path | None, env_var: str, binary_name: str) -> Path:
        if explicit is not None:
            return explicit
        env_cmd = os.environ.get(env_var, "")
        if env_cmd.strip():
            return Path(env_cmd)
        discovered = _discovered_cli_executable(binary_name)
        if discovered is not None:
            return discovered
        return Path(binary_name)

    resolved_qwen = _resolve_simple(qwen_cmd, "BATON_QWEN_CMD", "qwen")
    resolved_kimi = _resolve_simple(kimi_cmd, "BATON_KIMI_CMD", "kimi")
    resolved_gemini = _resolve_simple(gemini_cmd, "BATON_GEMINI_CMD", "gemini")

    if agy_cmd is not None:
        resolved_agy = agy_cmd
    elif os.environ.get("BATON_AGY_CMD", "").strip():
        resolved_agy = Path(os.environ["BATON_AGY_CMD"])
    else:
        resolved_agy = _discovered_cli_executable("agy")
        if resolved_agy is None:
            localappdata = os.environ.get("LOCALAPPDATA", "").strip()
            if localappdata:
                resolved_agy = Path(localappdata) / "agy" / "bin" / "agy.exe"
            else:
                resolved_agy = Path("agy")

    if dsh_exe is not None:
        resolved_dsh = dsh_exe
    elif os.environ.get("BATON_DSH_EXE", "").strip():
        resolved_dsh = Path(os.environ["BATON_DSH_EXE"])
    else:
        resolved_dsh = _discovered_cli_executable("dsh")
        if resolved_dsh is None:
            dsh_candidates: list[Path] = []
            localappdata = os.environ.get("LOCALAPPDATA", "")
            if localappdata:
                dsh_candidates.append(
                    Path(localappdata) / "Programs" / "DSH NEXT" / "DSH NEXT.exe"
                )
            dsh_candidates.append(Path(r"D:\DSH\DSH NEXT\DSH NEXT.exe"))
            resolved_dsh = next(
                (p for p in dsh_candidates if p.is_file()), dsh_candidates[-1]
            )

    explicit_dsh_skills_dir = dsh_skills_dir is not None
    resolved_dsh_skills = (
        dsh_skills_dir
        if explicit_dsh_skills_dir
        else Path.home() / ".agents" / "skills" / "dsh-subagent"
    )

    codex_installed = resolved_codex.is_file()
    claude_installed = resolved_claude.is_file() or bool(
        shutil.which(str(resolved_claude))
    )
    dsh_installed = resolved_dsh.is_file()

    # Brand-new users with only the DSH NEXT desktop app installed get self-contained
    # effort overlays automatically. Explicit dsh_skills_dir callers are respected strictly.
    if (
        not explicit_dsh_skills_dir
        and dsh_installed
        and not (resolved_dsh_skills / "account-low.yml").is_file()
    ):
        try:
            from baton import discovery as _discovery_mod

            resolved_dsh_skills = _discovery_mod.ensure_self_contained_dsh_profiles()
        except Exception:
            pass

    dsh_profiles_ready = (resolved_dsh_skills / "account-low.yml").is_file()
    qwen_installed = resolved_qwen.is_file() or bool(shutil.which(str(resolved_qwen)))
    kimi_installed = resolved_kimi.is_file() or bool(shutil.which(str(resolved_kimi)))
    gemini_installed = resolved_gemini.is_file() or bool(shutil.which(str(resolved_gemini)))
    agy_installed = resolved_agy.is_file() or bool(shutil.which(str(resolved_agy)))

    available: list[str] = []
    disabled_by_config: list[str] = []

    if codex_installed:
        if cfg.codex_enabled:
            available.append("codex")
        else:
            disabled_by_config.append("codex")

    if claude_installed:
        if cfg.claude_enabled:
            available.append("claude")
        else:
            disabled_by_config.append("claude")

    if dsh_installed and dsh_profiles_ready:
        if cfg.dsh_enabled:
            available.append("dsh")
        else:
            disabled_by_config.append("dsh")

    if dsh_installed:
        if cfg.dsh_pro_enabled:
            available.append("dsh_pro")
        else:
            disabled_by_config.append("dsh_pro")

    for name, installed, enabled in (
        ("qwen", qwen_installed, cfg.qwen_enabled),
        ("kimi", kimi_installed, cfg.kimi_enabled),
        ("gemini", gemini_installed, cfg.gemini_enabled),
        ("antigravity", agy_installed, cfg.antigravity_enabled),
    ):
        if installed:
            if enabled:
                available.append(name)
            else:
                disabled_by_config.append(name)

    available.append("mock")

    # Consult the machine-global live pool (0 tokens, passive file read) so
    # actively cooling models are skipped automatically and rejoin automatically
    # once their reset window expires (HALF_OPEN / HEALTHY) — no manual toggles!
    from baton.models import ModelKind
    from baton.pool import GlobalComputePool

    cooling_models: set[str] = set()
    check_kinds = [ModelKind(name) for name in available if name != "mock"]
    if check_kinds:
        pool_status = GlobalComputePool().get_status(check_kinds)
        cooling_models.update(pool_status["cooldown"])
        cooling_models.update(pool_status["unavailable"])

    ready_now = [m for m in available if m not in cooling_models]

    def _pick(preferred: str | None, fallbacks: tuple[str, ...]) -> str:
        # First pass: prefer models that are HEALTHY or HALF_OPEN right now.
        if preferred and preferred in ready_now:
            return preferred
        for fb in fallbacks:
            if fb in ready_now:
                return fb
        return "mock"

    subscription_heavy_order = (
        "antigravity",
        "codex",
        "claude",
        "dsh_pro",
        "gemini",
        "kimi",
        "qwen",
        "dsh",
        "mock",
    )
    subscription_standard_order = (
        "antigravity",
        "codex",
        "claude",
        "kimi",
        "qwen",
        "dsh",
        "dsh_pro",
        "gemini",
        "mock",
    )
    bulk_payg_order = (
        "dsh",
        "qwen",
        "kimi",
        "antigravity",
        "codex",
        "claude",
        "dsh_pro",
        "gemini",
        "mock",
    )
    preserve_heavy_order = (
        "dsh_pro",
        "codex",
        "antigravity",
        "dsh",
        "claude",
        "gemini",
        "kimi",
        "qwen",
        "mock",
    )
    preserve_leaf_order = (
        "dsh",
        "dsh_pro",
        "codex",
        "antigravity",
        "claude",
        "gemini",
        "kimi",
        "qwen",
        "mock",
    )
    preserve_fallback_order = (
        "dsh_pro",
        "dsh",
        "claude",
        "antigravity",
        "codex",
        "gemini",
        "kimi",
        "qwen",
        "mock",
    )

    strategy = cfg.routing_strategy
    explicit_leaf = cfg.explicit_leaf_model()
    explicit_heavy = cfg.explicit_heavy_model()
    if strategy == "subscription_first":
        leaf_order = subscription_standard_order
    elif strategy == "smart_hybrid":
        leaf_order = bulk_payg_order
    else:
        leaf_order = preserve_leaf_order

    leaf_model = _pick(explicit_leaf, leaf_order)
    heavy_model = _pick(
        explicit_heavy,
        subscription_heavy_order
        if strategy in ("smart_hybrid", "subscription_first")
        else preserve_heavy_order,
    )
    standard_model = (
        _pick(None, subscription_standard_order)
        if strategy in ("smart_hybrid", "subscription_first")
        else leaf_model
    )
    bulk_model = (
        standard_model
        if strategy == "subscription_first"
        else _pick(None, bulk_payg_order)
    )
    audit_model = (
        _pick("antigravity", subscription_standard_order)
        if strategy == "subscription_first"
        else _pick("dsh", bulk_payg_order)
    )
    fallback_order = (
        subscription_heavy_order
        if strategy in ("smart_hybrid", "subscription_first")
        else preserve_fallback_order
    )
    fallback_candidates = tuple(m for m in fallback_order if m != heavy_model)
    fallback_model = _pick(None, fallback_candidates)

    desktop_harnesses: dict[str, Any] = {}
    try:
        raw_desktop = _discovery().get("desktop_harnesses", [])
        if isinstance(raw_desktop, dict):
            for name, value in raw_desktop.items():
                if isinstance(value, dict) and value.get("installed") is False:
                    continue
                desktop_harnesses[str(name)] = value
        elif isinstance(raw_desktop, list):
            for item in raw_desktop:
                if not isinstance(item, dict):
                    continue
                name = item.get("name")
                if not name or not item.get("installed"):
                    continue
                desktop_harnesses[str(name)] = item
    except Exception:
        desktop_harnesses = {}

    return {
        "detected": {
            "codex_cmd": str(resolved_codex) if codex_installed else "not found",
            "claude_cmd": str(resolved_claude) if claude_installed else "not found",
            "dsh_exe": str(resolved_dsh) if dsh_installed else "not found",
            "dsh_flash_profiles": str(resolved_dsh_skills) if dsh_profiles_ready else "not found",
            "qwen_cmd": str(resolved_qwen) if qwen_installed else "not found",
            "kimi_cmd": str(resolved_kimi) if kimi_installed else "not found",
            "gemini_cmd": str(resolved_gemini) if gemini_installed else "not found",
            "agy_cmd": str(resolved_agy) if agy_installed else "not found",
        },
        "available_models": available,
        "cooling_models": sorted(cooling_models),
        "disabled_by_config": disabled_by_config,
        "desktop_harnesses": desktop_harnesses,
        "custom_providers": sorted(cfg.custom_providers.keys()),
        "media_providers": sorted(cfg.media_providers.keys()),
        "recommended_routing": {
            "routing_strategy": strategy,
            "leaf": {"model": leaf_model, "effort": cfg.default_leaf_effort.value},
            "heavy": {"model": heavy_model, "effort": cfg.heavy_task_effort.value},
            "standard": {"model": standard_model, "effort": EffortLevel.MEDIUM.value},
            "bulk": {"model": bulk_model, "effort": EffortLevel.LOW.value},
            "audit": {"model": audit_model, "effort": EffortLevel.LOW.value},
            "quota_fallback": {"model": fallback_model, "effort": EffortLevel.HIGH.value},
        },
    }
