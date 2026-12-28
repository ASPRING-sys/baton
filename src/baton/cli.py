"""Complete Stage 1 `baton` CLI for Baton."""

from __future__ import annotations

import argparse
import json
import os
import secrets
import shutil
import subprocess
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path

from baton import __version__
from baton import discovery
from baton.registry import default_target
from baton.catalog import (
    default_profile_for_provider,
    format_pool_table,
    list_installed_profiles,
    resolve_profile,
    resolve_target,
    registered_profiles,
    BUILTIN_MEDIA_PROFILES,
    translate_effort,
)
from baton.commander import CommanderExecOutcome, CommanderSession
from baton.config import (
    detect_local_adapters,
    ensure_global_config,
    load_global_config,
    save_global_config,
)
from baton.discovery import register_antigravity_mcp
from baton.handshake import load_active_session
from baton.metrics import estimate_run_costs, load_token_rates
from baton.models import (
    ControlAction,
    EffortLevel,
    EscalationErrorType,
    EscalationEvent,
    HandoffReason,
    ModelKind,
    NodeContract,
    NodeRole,
    NodeStatus,
    RequestedAction,
    RunPolicy,
    SeverityLevel,
    WriteMode,
    validate_node_id_str,
)
from baton.store import InvariantViolationError
from baton.supervisor.runner import TreeRuntime
from baton.setup_installer import install_root_skill
from baton.worktree import GitWorktreeManager

_ORIGINAL_REGISTER_ANTIGRAVITY_MCP = register_antigravity_mcp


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
            "No active session found (.baton/active_session.json). "
            "Pass --run-id or run `baton init-run` first."
        )
    return sess.run_id


def _desktop_harnesses() -> dict[str, object]:
    """Build a name-keyed dict of installed desktop harnesses (safe fallback {})."""
    try:
        data = discovery.discover_local_ecosystem(check_registry=True)
    except Exception:
        return {}
    raw = data.get("desktop_harnesses", []) if isinstance(data, dict) else []
    out: dict[str, object] = {}
    if isinstance(raw, dict):
        for name, value in raw.items():
            if isinstance(value, dict) and value.get("installed") is False:
                continue
            out[str(name)] = value
    elif isinstance(raw, list):
        for item in raw:
            if not isinstance(item, dict):
                continue
            name = item.get("name")
            if not name or not item.get("installed"):
                continue
            out[str(name)] = item
    return out


def _invoke_register_antigravity_mcp() -> tuple[bool, Path]:
    """Call register_antigravity_mcp while respecting monkeypatches on either module."""
    original = _ORIGINAL_REGISTER_ANTIGRAVITY_MCP
    fn = register_antigravity_mcp
    discovery_fn = getattr(discovery, "register_antigravity_mcp", original)
    if fn is original and discovery_fn is not original:
        fn = discovery_fn
    return fn()


def _call_with_supported(
    fn,
    positional: tuple[object, ...],
    kwargs: dict[str, object],
):
    import inspect

    try:
        sig = inspect.signature(fn)
    except (TypeError, ValueError):
        return fn(*positional, **kwargs)
    params = sig.parameters
    if any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values()):
        return fn(*positional, **kwargs)
    filtered = {k: v for k, v in kwargs.items() if k in params}
    return fn(*positional, **filtered)


def _extract_commander_user_text(prompt: str) -> str:
    marker = "[USER MESSAGE]\n"
    if marker in prompt:
        tail = prompt.split(marker, 1)[1]
        end = tail.find("\n\nRespond as the live Root Commander")
        if end != -1:
            tail = tail[:end]
        if tail.strip():
            return tail.strip()
    return prompt


def _invoke_commander_cli(
    session: CommanderSession,
    model: ModelKind,
    effort: EffortLevel | None,
    prompt: str,
    *,
    timeout_s: float = 300.0,
) -> CommanderExecOutcome:
    """Default zero-token-friendly executor for CLI commander sessions."""
    if model == ModelKind.MOCK:
        user_text = _extract_commander_user_text(prompt)
        return CommanderExecOutcome(
            exit_code=0,
            stdout=f"[mock commander] {user_text}",
        )
    try:
        from baton.supervisor.adapters import get_adapter

        root = session.rt.store.get_node(session.run_id, "root")
        if root is None:
            return CommanderExecOutcome(
                exit_code=1, stderr=f"Root node missing for run {session.run_id}"
            )
        session._assert_owner()
        worktree = Path(root.worktree_path) if root.worktree_path else session.repo_root
        exec_node = root.model_copy(
            update={"model": model, "effort": effort, "role": NodeRole.ROOT}
        )
        adapter = get_adapter(model)
        base_env: dict[str, str] | None = None
        profile_id = getattr(session, "commander_profile_id", None)
        if profile_id:
            profile = resolve_profile(str(profile_id))
            if profile is not None and profile.provider_model_arg:
                base_env = {
                    **os.environ,
                    "BATON_MODEL_OVERRIDE": profile.provider_model_arg,
                }
        prepared = adapter.prepare(exec_node, worktree, prompt, base_env=base_env)
        try:
            result = session.rt.execute_commander(exec_node, prepared, max(1.0, float(timeout_s)))
        except (OSError, subprocess.SubprocessError, RuntimeError, ValueError) as exc:
            # A local precondition/commit failure must not start a model handoff.
            return CommanderExecOutcome(exit_code=1, stderr=str(exc), cancelled=True)
        return CommanderExecOutcome(
            exit_code=result.exit_code, stdout=result.stdout_tail, stderr=result.stderr_tail,
            timed_out=result.timed_out, cancelled=result.cancelled,
        )
    except subprocess.TimeoutExpired:
        return CommanderExecOutcome(
            exit_code=1,
            stderr=f"Commander {model.value} timed out after {timeout_s}s",
            timed_out=True,
        )
    except Exception as exc:
        return CommanderExecOutcome(
            exit_code=1,
            stderr=f"{type(exc).__name__}: {exc}",
        )


def _commander_cli_method(
    self: CommanderSession,
    model: ModelKind,
    effort: EffortLevel | None,
    prompt: str,
    *,
    timeout_s: float = 300.0,
) -> CommanderExecOutcome:
    return _invoke_commander_cli(
        self, model, effort, prompt, timeout_s=timeout_s
    )


if not hasattr(CommanderSession, "_invoke_cli_commander"):
    CommanderSession._invoke_cli_commander = _commander_cli_method  # type: ignore[attr-defined]


def _prepare_commander_session(
    args: argparse.Namespace,
    *,
    goal: str,
) -> tuple[CommanderSession, str]:
    cfg = load_global_config()
    repo = Path(args.repo).resolve()
    if cfg.auto_init_git and not (repo / ".git").exists():
        GitWorktreeManager.ensure_git_repo(repo)
    rt = TreeRuntime(repo)

    run_id = getattr(args, "run_id", None)
    resume = getattr(args, "resume", False)
    if not run_id and (resume or getattr(args, "command", None) == "run"):
        active = load_active_session(repo)
        if active and rt.store.get_run_meta(active.run_id) is not None:
            run_id = active.run_id
        elif resume:
            raise SystemExit("No active session to resume. Pass --run-id or start without --resume.")
    existing = bool(run_id and rt.store.get_run_meta(run_id) is not None)
    root = rt.store.get_node(run_id, "root") if existing else None
    raw = str(getattr(args, "commander", "auto") or "auto").strip().casefold()
    auto = raw == "auto"
    if auto and ((root and root.model == ModelKind.MOCK) or (not root and cfg.heavy_task_model == "mock")):
        raw = "mock"

    enabled: list[ModelKind] = []
    profile = None
    if raw == "mock":
        model = ModelKind.MOCK
    else:
        info = detect_local_adapters(cfg)
        disabled = set(info.get("disabled_by_config", ()))
        blocked = set(info.get("cooling_models", ()))
        if existing:
            blocked.update(m.value for m in rt.get_cooled_down_models(run_id))
        enabled = [
            ModelKind(name) for name in info["available_models"]
            if name not in {"human", "mock"} and name not in disabled
            and cfg.is_enabled(ModelKind(name))
        ]
        if root and root.model not in enabled and "/" in root.model.value:
            active = default_profile_for_provider(root.model)
            if active and active.provider in enabled and active.provider.value not in blocked:
                enabled.append(root.model)
        # Cooling is transient. Keep enabled providers visible for later wake-up.
        ready = [m for m in enabled if m.value not in blocked]
        if auto:
            preferred = info.get("recommended_routing", {}).get("heavy", {}).get("model")
            preferred_profile = resolve_profile(preferred, list_installed_profiles(ready)) if preferred else None
            if preferred_profile and preferred_profile.target.value in blocked:
                preferred_profile = None
            if root and root.model in ready:
                model = root.model
            elif preferred_profile:
                profile = preferred_profile
                model = profile.provider
            elif ready:
                model = ready[0]
            else:
                raise SystemExit("No available Commander (disabled, missing or cooling). Use --commander mock for offline runs.")
            profile = profile or default_profile_for_provider(model)
        else:
            profile = resolve_profile(raw, list_installed_profiles(ready))
            if profile is None or profile.target.value in blocked:
                raise SystemExit(f"Commander {raw!r} unavailable (unknown, disabled, not installed or cooling).")
            model = profile.provider

    raw_effort = getattr(args, "effort", None)
    if profile:
        effort, error = translate_effort(profile, raw_effort)
        if error:
            raise SystemExit(error)
    else:
        try:
            effort = EffortLevel(raw_effort.strip().casefold()) if raw_effort else EffortLevel.HIGH
        except ValueError as exc:
            raise SystemExit(f"Invalid effort {raw_effort!r}") from exc

    if not existing:
        hs = rt.init_run(
            goal=goal,
            root_agent=ModelKind.HUMAN if model == ModelKind.MOCK else model,
            run_id=run_id,
            policy=cfg.to_run_policy(),
        )
        run_id = hs.run_id

    session_holder: dict[str, CommanderSession] = {}

    def _executor(
        model: ModelKind, effort: EffortLevel | None, prompt: str
    ):
        session_obj = session_holder["session"]
        invoker = getattr(session_obj, "_invoke_cli_commander", None)
        if callable(invoker):
            return _call_with_supported(
                invoker,
                positional=(model, effort, prompt),
                kwargs={"timeout_s": float(getattr(args, "timeout", 300.0))},
            )
        return _invoke_commander_cli(
            session_obj,
            model,
            effort,
            prompt,
            timeout_s=float(getattr(args, "timeout", 300.0)),
        )

    session = CommanderSession(
        rt,
        run_id,
        executor_fn=_executor,
        available_models=enabled,
        default_effort=effort if profile else EffortLevel.HIGH,
    )
    session_holder["session"] = session

    profile_id = profile.profile_id if profile else None
    if root and root.model == model and (auto or raw == model.value or profile_id == session.commander_profile_id):
        profile_id = session.commander_profile_id
        if profile_id and raw_effort:
            # Translate tiers against the restored model, not its harness default.
            saved_profile = resolve_profile(profile_id)
            if saved_profile is None:
                raise SystemExit(f"Unknown saved profile {profile_id}")
            effort, error = translate_effort(saved_profile, raw_effort)
            if error:
                raise SystemExit(error)
        if raw_effort is None and (root.effort is not None or session.journal.commander_model == model):
            effort = session.commander_effort

    if (session.commander_model, session.commander_effort, session.commander_profile_id) != (
        model, effort, profile_id
    ):
        session.swap_commander(
            model,
            effort,
            profile_id=profile_id,
            reason=HandoffReason.MANUAL_HANDOFF,
            note="Commander selected via baton CLI",
        )
    else:
        session.persist_commander_state()
    return session, run_id


def _run_commander_turn(
    session: CommanderSession,
    prompt: str,
    on_event,
    timeout_s: float,
):
    import inspect

    run_turn = session.run_turn
    try:
        sig = inspect.signature(run_turn)
    except (TypeError, ValueError):
        return run_turn(prompt)
    params = sig.parameters
    has_var_kw = any(
        p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values()
    )
    kwargs: dict[str, object] = {}
    if "on_event" in params or has_var_kw:
        kwargs["on_event"] = on_event
    if "timeout_s" in params or has_var_kw:
        kwargs["timeout_s"] = timeout_s
    return run_turn(prompt, **kwargs)


def cmd_chat(args: argparse.Namespace) -> int:
    """Start a single-terminal interactive Commander REPL."""
    session, run_id = _prepare_commander_session(args, goal=args.goal)
    eff = session.commander_effort.value if session.commander_effort else "default"
    print(
        f"Baton Commander · {session.commander_model.value}:{eff} "
        f"· run={run_id} · repo={Path(args.repo).resolve()}"
    )
    print("Type /help for commands (/pool, /tree, /swap, /report, /finalize, /exit).")
    return session.run_interactive_repl()


def cmd_run(args: argparse.Namespace) -> int:
    """Run a single Commander turn and print JSON or a concise Markdown report."""
    session, run_id = _prepare_commander_session(args, goal=args.prompt)
    events: list[object] = []
    try:
        result = _run_commander_turn(
            session, args.prompt, events.append, float(args.timeout)
        )
    except Exception as exc:
        payload = {
            "run_id": run_id,
            "success": False,
            "error": f"{type(exc).__name__}: {exc}",
            "assistant_message": "",
        }
        if args.json:
            print(json.dumps(payload, indent=2, ensure_ascii=False))
        else:
            print(f"Commander run failed: {payload['error']}")
        return 1

    if hasattr(result, "model_dump"):
        payload = result.model_dump(mode="json")
    elif isinstance(result, dict):
        payload = dict(result)
    else:
        payload = {
            "run_id": run_id,
            "success": bool(getattr(result, "success", False)),
            "assistant_message": str(getattr(result, "assistant_message", result)),
        }
    payload.setdefault("run_id", run_id)

    if args.json:
        print(json.dumps(payload, indent=2, ensure_ascii=False))
    else:
        model = payload.get("commander_model", session.commander_model.value)
        effort = payload.get("commander_effort") or (
            session.commander_effort.value if session.commander_effort else "default"
        )
        lines = [
            f"## Baton Run · `{run_id}`",
            f"- **Commander**: `{model}:{effort}`",
            f"- **Success**: `{payload.get('success', False)}`",
        ]
        failovers = payload.get("failovers") or []
        if failovers:
            lines.append(f"- **Failovers**: {len(failovers)}")
        lines.append("")
        lines.append(str(payload.get("assistant_message", "")))
        print("\n".join(lines))
    return 0 if payload.get("success", False) else 1


def _pool_model_kinds() -> list[ModelKind]:
    return list(dict.fromkeys(p.provider for p in registered_profiles()))


def cmd_pool(args: argparse.Namespace) -> int:
    """Show, reset, or probe the zero-token global compute pool."""
    from baton.pool import GlobalComputePool

    pool = GlobalComputePool()
    reset_summary: object = None
    if args.reset is not None:
        target = str(args.reset).strip()
        if not target or target.upper() in ("ALL", "*"):
            pool.reset_model()
            reset_summary = "ALL"
        else:
            names = [part.strip() for part in target.split(",") if part.strip()]
            reset_models: list[str] = []
            for name in names:
                try:
                    model_kind = resolve_target(name)
                except ValueError:
                    print(
                        f"Unknown model {name!r}. Valid: {[m.value for m in ModelKind]}",
                        file=sys.stderr,
                    )
                    return 2
                pool.reset_model(model_kind)
                reset_models.append(model_kind.value)
            reset_summary = reset_models

    probe_results: list[dict[str, object]] = []
    if args.probe:
        cfg = load_global_config()
        try:
            adapter_info = detect_local_adapters(cfg)
        except Exception:
            adapter_info = {}
        probe_models: list[ModelKind] = []
        for raw_model in adapter_info.get("available_models", []):
            if raw_model == "mock":
                continue
            try:
                model_kind = ModelKind(raw_model)
            except (ValueError, TypeError):
                continue
            if model_kind not in probe_models:
                probe_models.append(model_kind)
        for model_kind in probe_models:
            ok, detail = pool.probe_model(model_kind)
            probe_results.append(
                {
                    "model": model_kind.value,
                    "ok": bool(ok),
                    "detail": detail,
                }
            )

    model_kinds = _pool_model_kinds()
    status = pool.get_status(model_kinds)
    desktop_harnesses = _desktop_harnesses()
    cfg = load_global_config()
    try:
        adapter_info = detect_local_adapters(cfg)
    except Exception:
        adapter_info = {"available_models": [], "disabled_by_config": []}
    installed_enabled = {
        str(m) for m in adapter_info.get("available_models", []) if str(m) != "mock"
    }
    installed_disabled = {str(m) for m in adapter_info.get("disabled_by_config", [])}
    modality = getattr(args, "modality", "code") or "code"
    include_media = modality != "code"
    installed_profiles = list_installed_profiles(
        adapter_info.get("available_models", []),
        include_media=include_media,
        modality=(None if modality == "all" else modality),
        media_providers=cfg.media_providers,
    )
    earliest = status.get("earliest_reset_at")
    earliest_iso = None
    if earliest is not None:
        try:
            earliest_iso = datetime.fromtimestamp(
                float(earliest), tz=timezone.utc
            ).isoformat()
        except (OverflowError, OSError, ValueError):
            earliest_iso = None

    payload = {
        "state_path": str(pool.state_path),
        "timestamp": status.get("timestamp"),
        "models": status.get("models", {}),
        "media": status.get("media", {}),
        "installed_models": sorted(installed_enabled | installed_disabled),
        "disabled_by_config": sorted(installed_disabled),
        "healthy": status.get("healthy", []),
        "cooldown": status.get("cooldown", []),
        "half_open": status.get("half_open", []),
        "unavailable": status.get("unavailable", []),
        "earliest_reset_at": earliest,
        "earliest_reset_iso": earliest_iso,
        "desktop_harnesses": desktop_harnesses,
        "profiles": [p.model_dump(mode="json") for p in installed_profiles],
        "reset": reset_summary,
        "probes": probe_results,
        "status": status,
    }
    if args.json:
        print(json.dumps(payload, indent=2, ensure_ascii=False))
        return 0

    print(f"Baton Global Compute Pool · {pool.state_path}")
    if reset_summary is not None:
        print(f"- Reset: {reset_summary}")
    print(
        _call_with_supported(
            format_pool_table,
            (installed_profiles, status),
            {
                "disabled_providers": installed_disabled,
                "show_modality": include_media,
            },
        )
    )
    if earliest_iso:
        print(f"- Earliest reset: {earliest_iso}")
    harness_names = ", ".join(sorted(str(k) for k in desktop_harnesses)) or "none detected"
    print(f"- Desktop harnesses: {harness_names}")
    for probe in probe_results:
        status_text = "OK" if probe["ok"] else "FAILED"
        print(f"- Probe {probe['model']}: {status_text} ({probe['detail']})")
    return 0


def _media_provider_configs(cfg) -> list[dict[str, object]]:
    """Build media provider configs from configured providers plus agy and mock."""

    providers: list[dict[str, object]] = []
    names: set[str] = set()
    for name, spec in cfg.media_providers.items():
        names.add(str(name))
        if spec.kind == "agy_image" and not cfg.antigravity_enabled:
            continue
        data: dict[str, object] = {
            "name": str(name),
            "kind": spec.kind,
            "modalities": [spec.modality],
            "priority": int(spec.tier),
        }
        if spec.model:
            data["model"] = spec.model
        if spec.endpoint:
            data["endpoint"] = spec.endpoint
        if spec.command:
            data["command"] = list(spec.command)
        if spec.api_key_env:
            data["api_key_env"] = spec.api_key_env
        if spec.quota_patterns:
            data["extra"] = {"quota_patterns": list(spec.quota_patterns)}
        providers.append(data)

    if cfg.antigravity_enabled and "agy" not in names:
        agy_cmd = os.environ.get("BATON_AGY_CMD", "").strip()
        if not agy_cmd:
            try:
                adapter_info = detect_local_adapters(cfg)
                detected = (
                    adapter_info.get("detected", {})
                    if isinstance(adapter_info, dict)
                    else {}
                )
                candidate = detected.get("agy_cmd")
                if candidate and candidate != "not found":
                    agy_cmd = str(candidate)
            except Exception:
                agy_cmd = ""
        if not agy_cmd:
            found = shutil.which("agy")
            if found:
                agy_cmd = found
            elif os.environ.get("LOCALAPPDATA", "").strip():
                candidate = (
                    Path(os.environ["LOCALAPPDATA"]) / "agy" / "bin" / "agy.exe"
                )
                if candidate.is_file():
                    agy_cmd = str(candidate)
        if agy_cmd:
            providers.append(
                {
                    "name": "agy",
                    "kind": "agy_image",
                    "model": next(p.provider_model_arg for p in BUILTIN_MEDIA_PROFILES if p.harness == "agy"),
                    "modalities": ["image"],
                    "priority": 20,
                    "agy_cmd": agy_cmd,
                }
            )

    if "mock" not in names:
        providers.append(
            {
                "name": "mock",
                "kind": "mock",
                "modalities": ["image", "video", "audio"],
                "priority": 100,
            }
        )
    return providers


def cmd_verify_asset(args: argparse.Namespace) -> int:
    """Verify a binary media asset without external dependencies."""
    from baton.assets import verify_asset

    report = verify_asset(
        Path(args.path),
        expected_format=args.format,
        min_bytes=args.min_bytes,
        min_width=args.min_width,
        min_height=args.min_height,
    )
    if args.json:
        print(json.dumps(report.model_dump(mode="json"), indent=2, ensure_ascii=False))
    else:
        dims = (
            f"{report.width}x{report.height}"
            if report.width is not None and report.height is not None
            else "-"
        )
        status = "OK" if report.ok else "FAIL"
        line = (
            f"{status} {report.path} format={report.detected_format} "
            f"size={report.size_bytes} dims={dims}"
        )
        if report.errors:
            line += " errors=" + "; ".join(report.errors)
        print(line)
    return 0 if report.ok else 1


def cmd_generate(args: argparse.Namespace) -> int:
    """Generate an image, video, or audio asset with provider failover."""
    from baton.pool import GlobalComputePool
    from baton.media import MediaRequest, generate_media_with_fallback

    cfg = load_global_config()
    providers = _media_provider_configs(cfg)
    request = MediaRequest(
        modality=args.modality,
        prompt=args.prompt,
        output_path=Path(args.out),
        provider=args.provider,
        model=args.model,
    )
    result = generate_media_with_fallback(request, providers, pool=GlobalComputePool())
    if args.json:
        print(result.model_dump_json(indent=2))
    elif result.ok:
        print(
            f"Generated {result.modality} -> {result.output_path} "
            f"({result.bytes_written} bytes, provider={result.provider})"
        )
    else:
        detail = result.error_message or "asset verification failed"
        print(f"Generation failed: {detail}", file=sys.stderr)
    return 0 if result.ok else 1


def cmd_doctor(repo: Path) -> int:
    home = Path.home()
    skills_root = home / ".agents" / "skills"
    cfg, cfg_path = ensure_global_config()
    adapter_info = detect_local_adapters(cfg)

    report = {
        "baton_version": __version__,
        "repo": str(repo.resolve()),
        "is_git_repo": (repo.resolve() / ".git").exists(),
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
            "runtime_url": session.runtime_url,
        }

    print(json.dumps(report, indent=2, ensure_ascii=False))
    return 0


def cmd_config(args: argparse.Namespace) -> int:
    cfg, cfg_path = ensure_global_config()
    updates: dict[str, object] = {}

    if args.enable_codex:
        updates["codex_enabled"] = True
    elif args.disable_codex:
        updates["codex_enabled"] = False

    if args.enable_claude:
        updates["claude_enabled"] = True
    elif args.disable_claude:
        updates["claude_enabled"] = False

    if getattr(args, "enable_antigravity", False):
        updates["antigravity_enabled"] = True
    elif getattr(args, "disable_antigravity", False):
        updates["antigravity_enabled"] = False

    if getattr(args, "routing_strategy", None):
        updates["routing_strategy"] = args.routing_strategy
    if args.default_leaf:
        updates["default_leaf_model_override"] = args.default_leaf != "auto"
        updates["default_leaf_model"] = args.default_leaf if args.default_leaf != "auto" else default_target("leaf")
    if args.default_leaf_effort:
        updates["default_leaf_effort"] = EffortLevel(args.default_leaf_effort)
    if args.heavy_model:
        updates["heavy_task_model_override"] = args.heavy_model != "auto"
        updates["heavy_task_model"] = args.heavy_model if args.heavy_model != "auto" else default_target("heavy")
    if args.heavy_effort:
        updates["heavy_task_effort"] = EffortLevel(args.heavy_effort)
    if args.auto_init_git is not None:
        updates["auto_init_git"] = args.auto_init_git

    if updates:
        cfg = cfg.model_copy(update=updates)
        save_global_config(cfg, cfg_path)

    adapter_info = detect_local_adapters(cfg)
    print(
        json.dumps(
            {
                "config_path": str(cfg_path),
                "config": cfg.public_config(),
                "available_models": adapter_info["available_models"],
                "disabled_by_config": adapter_info["disabled_by_config"],
                "recommended_routing": adapter_info["recommended_routing"],
            },
            indent=2,
            ensure_ascii=False,
        )
    )
    return 0


def cmd_setup(args: argparse.Namespace) -> int:
    """Initialize global config, detect local CLIs, and install the root skill."""
    cfg, cfg_path = ensure_global_config()
    adapter_info = detect_local_adapters(cfg)
    skill_dirs = [Path(p) for p in args.skill_dir] if args.skill_dir else None
    installed_skills = install_root_skill(skill_dirs=skill_dirs)
    desktop_harnesses = adapter_info.get("desktop_harnesses", {}) or {}
    mcp_registered = False
    mcp_config_path: str | None = None
    if getattr(args, "install_mcp", False):
        try:
            _changed, mcp_path = _invoke_register_antigravity_mcp()
            mcp_registered = True
            mcp_config_path = str(mcp_path)
        except Exception:
            mcp_registered = False

    if args.json:
        print(
            json.dumps(
                {
                    "config_path": str(cfg_path),
                    "installed_skills": installed_skills,
                    "available_models": adapter_info["available_models"],
                    "disabled_by_config": adapter_info["disabled_by_config"],
                    "recommended_routing": adapter_info["recommended_routing"],
                    "desktop_harnesses": desktop_harnesses,
                    "mcp_registered": mcp_registered,
                    "mcp_config_path": mcp_config_path,
                },
                indent=2,
                ensure_ascii=False,
            )
        )
        return 0

    print("Baton setup complete.")
    print(f"- Global config: {cfg_path}")
    print("- Installed root skill:")
    for path in installed_skills:
        print(f"    {path}")
    pool_state = "ready" if adapter_info["available_models"] else "unavailable"
    print(
        f"- Pool Ready: {pool_state} "
        f"(models: {', '.join(adapter_info['available_models']) or 'none'})"
    )
    harness_names = (
        ", ".join(sorted(str(name) for name in desktop_harnesses))
        if desktop_harnesses
        else "none detected"
    )
    print(f"- Desktop Harnesses: {harness_names}")
    detected = adapter_info["detected"]
    print("- Detected CLIs:")
    for key, value in detected.items():
        print(f"    {key}: {value}")
    if (
        "antigravity" in desktop_harnesses
        and detected.get("agy_cmd") == "not found"
    ):
        print(
            "- Tip: Antigravity CLI (`agy`) was not found. Install it with: "
            "irm https://antigravity.google/cli/install.ps1 | iex, then run `agy login`."
        )
    print(f"- Available models: {', '.join(adapter_info['available_models'])}")
    if adapter_info["disabled_by_config"]:
        print(
            "- Disabled by config: "
            + ", ".join(adapter_info["disabled_by_config"])
            + " (toggle via `baton config --enable-<name>` / `--disable-<name>`)"
        )
    routing = adapter_info["recommended_routing"]
    print(
        "- Recommended routing: "
        f"leaf={routing['leaf']['model']}:{routing['leaf']['effort']}, "
        f"heavy={routing['heavy']['model']}:{routing['heavy']['effort']}"
    )
    if mcp_registered:
        print(
            "- Antigravity MCP: registered"
            + (f" ({mcp_config_path})" if mcp_config_path else "")
        )
    print("- Next Steps:")
    print("    1. Run `baton chat` to start the single-terminal Commander session.")
    print("    2. Run `baton pool` to inspect global provider health and wake-up state.")
    print("    3. Run `baton demo` to explore the interactive zero-token GUI.")
    return 0


def cmd_demo(args: argparse.Namespace) -> int:
    """Launch the interactive GUI backed by a clean zero-token demo sandbox repo."""
    import threading
    import webbrowser

    from fastapi.testclient import TestClient

    from baton.server.app import create_app

    demo_repo = Path(tempfile.gettempdir()) / "baton-demo-sandbox"
    GitWorktreeManager.ensure_git_repo(demo_repo)
    app = create_app(demo_repo)

    rt = TreeRuntime(demo_repo)
    with rt.store._read_conn() as conn:
        row = conn.execute("SELECT COUNT(*) AS cnt FROM runs").fetchone()
    has_runs = bool(row is not None and int(row["cnt"]) > 0)
    if not has_runs:
        client = TestClient(app)
        response = client.post("/api/demo/mock-tree")
        if response.status_code != 200:
            raise SystemExit(
                f"Failed to build demo tree: HTTP {response.status_code} {response.text}"
            )

    url = f"http://{args.host}:{args.port}"
    print(f"Baton interactive demo running at {url} (sandbox={demo_repo})")
    if not args.no_browser:
        timer = threading.Timer(1.0, webbrowser.open, args=(url,))
        timer.daemon = True
        timer.start()

    import uvicorn

    uvicorn.run(app, host=args.host, port=args.port, log_level="warning")
    return 0


def cmd_session(repo: Path) -> int:
    session = load_active_session(repo)
    if session is None:
        print(json.dumps({"active": False, "repo": str(repo.resolve())}, ensure_ascii=False))
        return 0
    print(session.model_dump_json(indent=2))
    return 0


def _target_arg(raw: str) -> str:
    try:
        return resolve_target(raw).value
    except ValueError as exc:
        raise argparse.ArgumentTypeError(str(exc)) from exc


def _worker_arg(raw: str) -> str:
    value = _target_arg(raw)
    if value == "human":
        raise argparse.ArgumentTypeError("human is not a worker")
    return value


def _routing_arg(raw: str) -> str:
    return raw if raw == "auto" else _worker_arg(raw)


def cmd_init_run(args: argparse.Namespace) -> int:
    cfg = load_global_config()
    auto_git = cfg.auto_init_git and not args.no_auto_git
    if auto_git:
        GitWorktreeManager.ensure_git_repo(args.repo)

    rt = TreeRuntime(args.repo)
    policy = cfg.to_run_policy(
        max_depth=args.max_depth,
        max_parallel_codex=args.max_parallel_codex,
        max_parallel_dsh=args.max_parallel_dsh,
        max_parallel_dsh_pro=args.max_parallel_dsh_pro,
        verify_timeout_s=args.verify_timeout,
    )
    hs = rt.init_run(
        goal=args.goal,
        root_agent=ModelKind(args.root_agent),
        run_id=args.run_id,
        policy=policy,
        workflow_version=args.workflow_version,
    )
    if getattr(args, "daemon", False):
        from baton.daemon import Monitor, start_service

        args.takeover = True
        payload = hs.model_dump(mode="json")
        try:
            payload["daemon"] = start_service(Monitor(args.repo, hs.run_id), args)
        except (OSError, ValueError, RuntimeError) as exc:
            # The run already exists. Never create a second one when repairing a binding.
            payload["daemon_error"] = str(exc) if isinstance(exc, ValueError) else type(exc).__name__
            payload["recovery"] = "Run created. Retry baton daemon start --takeover with a valid binding."
            print(json.dumps(payload, indent=2, ensure_ascii=False))
            return 1
        print(json.dumps(payload, indent=2, ensure_ascii=False))
    else:
        print(hs.model_dump_json(indent=2))
    return 0


def cmd_spawn(args: argparse.Namespace) -> int:
    rt = TreeRuntime(args.repo)
    run_id = _resolve_run_id(args.repo, args.run_id)
    budget = getattr(args, "context_budget", None)
    if budget is not None and budget <= 0:
        raise SystemExit("--context-budget must be a positive number of tokens")
    contract = NodeContract(
        title=args.title,
        goal=args.goal,
        allowed_paths=args.allow or [],
        forbidden_paths=args.forbid or [],
        verify_cmd=args.verify_cmd,
        context_budget=budget,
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


def _positive_seconds(value: str) -> int:
    seconds = int(value)
    if seconds <= 0:
        raise argparse.ArgumentTypeError("verification timeout must be positive")
    return seconds


def _validate_spawn_node_id(value: str) -> str:
    try:
        node_id = validate_node_id_str(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(
            f"{exc}; expected a child node id like 'n-foo'"
        ) from exc
    if node_id == "root":
        raise argparse.ArgumentTypeError(
            "Invalid node_id 'root': root cannot be spawned; "
            "expected a child node id like 'n-foo'"
        )
    return node_id


def _tree_display_order(
    items: list[dict[str, object]],
) -> list[tuple[dict[str, object], int]]:
    """Order a flat node view into a parent-before-child depth-first walk.

    Siblings keep their original view order, so a manager's leaves always
    follow that manager instead of being lumped together by depth. Orphans
    (parent_id missing from the view) are treated as roots, and every item is
    emitted exactly once, so the walk can neither drop nodes nor loop on a
    malformed/cyclic tree.
    """
    items_by_id = {str(item["node_id"]): item for item in items}
    children: dict[str, list[dict[str, object]]] = {}
    roots: list[dict[str, object]] = []
    for item in items:
        parent = item.get("parent_id")
        if parent is None or str(parent) not in items_by_id:
            roots.append(item)
        else:
            children.setdefault(str(parent), []).append(item)

    ordered: list[tuple[dict[str, object], int]] = []
    visited: set[str] = set()

    def visit(item: dict[str, object], depth: int) -> None:
        key = str(item["node_id"])
        if key in visited:
            return
        visited.add(key)
        ordered.append((item, depth))
        for child in children.get(key, []):
            visit(child, depth + 1)

    for item in roots:
        visit(item, 0)
    # Emit any remaining nodes (only reachable via cycles) as roots, in view order.
    for item in items:
        if str(item["node_id"]) not in visited:
            visit(item, 0)

    return ordered


def cmd_tree(args: argparse.Namespace) -> int:
    rt = TreeRuntime(args.repo)
    run_id = _resolve_run_id(args.repo, args.run_id)
    view = rt.get_tree_view(run_id)
    if args.json:
        print(json.dumps(view, indent=2, ensure_ascii=False))
    else:
        print(f"Run {view['run_id']} ({view['workflow_version']}) base={view['base_branch']}")
        for item, depth in _tree_display_order(view["nodes"]):
            indent = "  " * depth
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
    try:
        res = rt.merge_child(run_id=run_id, child_node_id=args.child,
                             retry_verify=getattr(args, "retry_verify", False))
    except InvariantViolationError as exc:
        raise SystemExit(str(exc)) from exc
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
        clean_rollback=args.clean_rollback,
        timeout_s=args.timeout,
    )
    payload = {
        "run_id": run_id,
        "node_id": node.node_id,
        "active_model": node.model.value,
        "active_effort": node.effort.value if node.effort else None,
        "status": node.status.value,
        "handoff": record.model_dump(mode="json"),
        "resumed": exec_res is not None,
        "stdout_tail": exec_res.stdout_tail if exec_res is not None else "",
    }
    print(json.dumps(payload, indent=2, ensure_ascii=False))
    return 0


def cmd_resume(args: argparse.Namespace) -> int:
    rt = TreeRuntime(args.repo)
    run_id = _resolve_run_id(args.repo, args.run_id)
    expected = getattr(args, "expect_root", None)
    try:
        result = rt.resume_run(
            run_id,
            new_root_agent=ModelKind(args.root_agent) if args.root_agent else None,
            expect_root=ModelKind(expected) if expected else None,
            reason=HandoffReason(getattr(args, "reason", "MANUAL_HANDOFF")),
            clean_locks=not args.no_clean_locks,
        )
    except InvariantViolationError as exc:
        raise SystemExit(str(exc)) from exc
    result["repairs"] = rt.recovery_actions(run_id)
    print(json.dumps(result, indent=2, ensure_ascii=False, default=str))
    return 0


def cmd_finalize(args: argparse.Namespace) -> int:
    from baton.daemon import Monitor
    from baton.detached import state as service_state

    rt = TreeRuntime(args.repo)
    run_id = _resolve_run_id(args.repo, args.run_id)
    try:
        monitor = Monitor(rt.repo_root, run_id)
        armed = (service_state(monitor).get("takeover") and monitor.lock.locked()
                 and not monitor.stop.exists())
        if args.resume_delivery or args.tag is not None or args.push or args.release or args.detach or armed:
            from baton import delivery

            if args.resume_delivery:
                if (not args.run_id or args.tag is not None or args.push or args.release
                        or args.verify_cmd or not args.cleanup or args.detach):
                    raise ValueError("Use --resume-delivery with --run-id and no new delivery options")
                state = delivery.execute(rt, run_id)
            else:
                state = delivery.start(rt, run_id, args)
            res = {**state["result"], "delivery": state["step"]}
        else:
            res = rt.finalize_run_to_base(run_id, cleanup=args.cleanup, verify_cmd=args.verify_cmd)
    except (ValueError, RuntimeError) as exc:
        raise SystemExit(str(exc)) from exc
    print(json.dumps({"run_id": run_id, **res}, indent=2, ensure_ascii=False))
    return 0


def _fmt_pct(val: float | None) -> str:
    return "N/A" if val is None else f"{val * 100:.1f}%"


def _fmt_usd(val: float) -> str:
    if val == 0.0 or val >= 0.0001:
        return f"${val:.4f}"
    return f"${val:.6f}"


def cmd_report(args: argparse.Namespace) -> int:
    """Render a compact Chat-First Markdown summary (tree, real tokens, diff stat, finalize status)."""
    rates = None
    rates_path = getattr(args, "rates", None)
    if rates_path is not None:
        try:
            rates = load_token_rates(rates_path)
        except ValueError as exc:
            raise SystemExit(str(exc)) from exc

    rt = TreeRuntime(args.repo)
    run_id = _resolve_run_id(args.repo, args.run_id)
    meta = rt.store.get_run_meta(run_id)
    if meta is None:
        raise SystemExit(f"Run {run_id!r} not found")

    nodes = rt.store.list_nodes(run_id)
    handoffs = rt.store.list_handoffs(run_id)
    ho_by_node: dict[str, list[str]] = {}
    for ho in handoffs:
        ho_by_node.setdefault(ho.node_id, []).append(
            f"{ho.from_model.value}->{ho.to_model.value}({ho.reason.value})"
        )
    metrics = rt.get_run_metrics(run_id)
    cost_estimate = estimate_run_costs(metrics, rates) if rates is not None else None
    review_nodes = {
        rec.node_id: rec.accepted_lines_changed
        for rec in rt.store.list_telemetry(run_id)
        if rec.outcome == "ACCEPTED" and not rec.is_root
        and rec.accepted_lines_changed >= args.review_lines
    }
    trend = rt.get_version_trend()

    # Check unresolved escalations
    with rt.store._read_conn() as conn:
        esc_rows = conn.execute(
            """
            SELECT event_type, payload_json
            FROM events
            WHERE run_id = ? AND event_type IN ('ESCALATION_RECORDED', 'ESCALATION_RESOLVED')
            ORDER BY seq ASC
            """,
            (run_id,),
        ).fetchall()
    resolved_eids: set[str] = set()
    recorded_escs: list[dict[str, object]] = []
    for row in esc_rows:
        payload = json.loads(row["payload_json"])
        if row["event_type"] == "ESCALATION_RESOLVED":
            eid = payload.get("event_id")
            if isinstance(eid, str):
                resolved_eids.add(eid)
        else:
            recorded_escs.append(payload.get("escalation", {}))
    pending_escs = [e for e in recorded_escs if e.get("severity") != "L0" and e.get("event_id") not in resolved_eids]

    # Collect diff stat of root/buffer ahead of base_branch
    base_branch = str(meta["base_branch"])
    root_node = nodes.get("root")
    diff_stat = ""
    commits_ahead = 0
    if root_node and root_node.buffer_branch:
        cnt_proc = subprocess.run(
            ["git", "rev-list", "--count", f"{base_branch}..{root_node.buffer_branch}"],
            cwd=str(rt.repo_root),
            capture_output=True,
            text=True,
            encoding="utf-8",
            check=False,
        )
        if cnt_proc.returncode == 0:
            commits_ahead = int((cnt_proc.stdout or "0").strip() or "0")
        stat_proc = subprocess.run(
            ["git", "diff", "--stat", f"{base_branch}...{root_node.buffer_branch}", "--"],
            cwd=str(rt.repo_root),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=False,
        )
        if stat_proc.returncode == 0:
            diff_stat = (stat_proc.stdout or "").strip()

    active_children = [
        n.node_id
        for n in nodes.values()
        if n.node_id != "root"
        and (n.status not in (NodeStatus.COMPLETED, NodeStatus.CANCELLED) or rt.has_worker(run_id, n.node_id))
    ]
    ready_to_finalize = (
        commits_ahead > 0
        and not active_children
        and not pending_escs
        and root_node is not None
        and root_node.status == NodeStatus.RUNNING
        and not root_node.terminating
        and not rt.has_worker(run_id, "root")
        and not rt.store.pending_merges(run_id)
    )

    warnings = rt.store.usage_warnings(run_id)
    repairs = rt.recovery_actions(run_id)
    delivery = rt.delivery_status(run_id)
    if args.json:
        report_payload: dict[str, object] = {
            "run_id": run_id,
            "workflow_version": meta["workflow_version"],
            "base_branch": base_branch,
            "commits_ahead": commits_ahead,
            "ready_to_finalize": ready_to_finalize,
            "delivery": delivery or None,
            "root_agent": root_node.model.value if root_node else None,
            "repairs": repairs,
            "usage_warnings": warnings,
            "review_nodes": review_nodes,
            "active_children": active_children,
            "pending_escalations": pending_escs,
            "diff_stat": diff_stat,
            "root_usage_recorded": "root" in metrics.by_node,
            "metrics": metrics.model_dump(mode="json"),
            "version_trend": trend,
        }
        if cost_estimate is not None:
            report_payload["cost_estimate"] = cost_estimate.model_dump(mode="json")
        print(
            json.dumps(
                report_payload,
                indent=2,
                ensure_ascii=False,
            )
        )
        return 0

    lines: list[str] = [
        f"## Baton Run Report · `{run_id}` ({meta['workflow_version']})",
        f"- **Base Branch**: `{base_branch}` | **Commits Ahead in `root/buffer`**: `{commits_ahead}`",
        "- Root usage is absent. Totals cover recorded workers only." if "root" not in metrics.by_node else "- Root usage recorded.",
        f"- **Total Tokens**: `{metrics.total_tokens:,}` tok (Wasted: `{metrics.wasted_tokens:,}` | Measured Coverage: `{_fmt_pct(metrics.measured_token_coverage)}`)",
    ]
    if root_node:
        lines.append(f"- Current Root: `{root_node.model.value}`")
    for repair in repairs:
        lines.append(f"- Failed verification ({repair['node_id']}). After repair: `{repair['after_repair']}`")
    for warning in warnings:
        details = " ".join(filter(None, (warning["usage"], warning["guard"])))
        lines.append(f"- Usage warning ({warning['node_id']} attempt {warning['attempt']}): {details}")
    if any(w["usage"] for w in warnings):
        lines.append("- Incomplete provider data. Token totals and cost estimates may be inaccurate.")
    unclassified_tokens = (
        metrics.total_tokens - metrics.useful_tokens - metrics.wasted_tokens
    )
    if unclassified_tokens > 0:
        lines.append(
            f"- **Unclassified Tokens**: `{unclassified_tokens:,}` tok (Total - Useful - Wasted)"
        )
    if metrics.cache_hit_ratio is not None:
        lines.append(
            f"- **Cache Efficiency**: Hit `{_fmt_pct(metrics.cache_hit_ratio)}` "
            f"(Cached `{metrics.cached_input_tokens:,}` / New Input `{metrics.uncached_input_tokens:,}`)"
        )
    else:
        lines.append("- **Cache Efficiency**: Unavailable (incomplete or incompatible cache counters)")
    efficiency_parts = [
        f"Useful `{_fmt_pct(metrics.useful_token_ratio)}`",
        f"Context Isolation `{_fmt_pct(metrics.context_isolation_ratio)}`",
        f"First-Pass Merge `{_fmt_pct(metrics.first_pass_auto_merge_rate)}`",
    ]
    if metrics.estimated_quota_saving_ratio is not None:
        efficiency_parts.append(
            "Quota Saving (heuristic estimate) "
            f"`{_fmt_pct(metrics.estimated_quota_saving_ratio)}`"
        )
    lines.append("- **Token Efficiency**: " + " | ".join(efficiency_parts))
    lines.extend(
        [
            "",
            "### Nodes",
            "| Node | Role | Model | Status | Handoffs | Tokens |",
            "| :--- | :--- | :--- | :--- | :--- | :--- |",
        ]
    )
    for node in nodes.values():
        eff = f":{node.effort.value}" if node.effort else ""
        tok_s = metrics.by_node.get(node.node_id)
        if tok_s is not None and tok_s.total_tokens > 0:
            tag = "measured" if tok_s.is_measured else "est"
            tok_cell = f"{tok_s.total_tokens:,} ({tag})"
        else:
            tok_cell = "0"
        ho_cell = ", ".join(ho_by_node.get(node.node_id, [])) or "-"
        lines.append(
            f"| `{node.node_id}` | {node.role.value} | `{node.model.value}{eff}` | **{node.status.value}** | {ho_cell} | {tok_cell} |"
        )

    if metrics.by_model:
        lines.append("")
        lines.append("### Per-Model Spend")
        for m_name, b in metrics.by_model.items():
            if b.cached_input_tokens is not None and b.uncached_input_tokens is not None:
                hit_part = (
                    f", hit `{_fmt_pct(b.cache_hit_ratio)}`"
                    if b.cache_hit_ratio is not None
                    else ""
                )
                in_part = (
                    f"in `{b.input_tokens:,}` "
                    f"(cached `{b.cached_input_tokens:,}`, fresh `{b.uncached_input_tokens:,}`{hit_part})"
                )
            else:
                in_part = f"in `{b.input_tokens:,}` (cache split unavailable)"
            cost_part = ""
            if cost_estimate is not None:
                mc = cost_estimate.by_model.get(m_name)
                if mc is not None:
                    cost_part = (
                        f" | est. cost `{_fmt_usd(mc.total_usd)}` "
                        f"(fresh `{_fmt_usd(mc.uncached_input_usd)}`, "
                        f"cached `{_fmt_usd(mc.cached_input_usd)}`, "
                        f"out `{_fmt_usd(mc.output_usd)}`)"
                    )
                else:
                    reason = cost_estimate.unpriced_models.get(m_name, "unavailable")
                    cost_part = f" | est. cost unavailable ({reason})"
            lines.append(
                f"- `{m_name}`: `{b.total_tokens:,}` tok ({b.token_share * 100:.1f}%) — "
                f"{in_part} / out `{b.output_tokens:,}` / wasted `{b.wasted_tokens:,}`{cost_part}"
            )
        if cost_estimate is not None:
            if cost_estimate.total_usd is not None:
                lines.append(
                    f"- **Estimated USD Total** (from `--rates`, separate from weighted quota): "
                    f"`{_fmt_usd(cost_estimate.total_usd)}`"
                )
            elif cost_estimate.by_model:
                lines.append(
                    "- **Estimated USD Total**: Unavailable (some models unpriced; see per-model lines above)"
                )
            else:
                lines.append(
                    "- **Estimated USD Total**: Unavailable (no valid measured matching model rows)"
                )

    if review_nodes:
        lines.extend(["", "### Review suggested"])
        for node_id, changed in sorted(review_nodes.items()):
            lines.append(f"- `{node_id}` changed {changed} lines. Check for unintended behavior changes.")

    if diff_stat:
        lines.append("")
        lines.append(f"### Diff Stat (`{base_branch}..root/buffer`)")
        lines.append("```text")
        lines.append(diff_stat)
        lines.append("```")

    if pending_escs:
        lines.append("")
        lines.append(f"### Pending Escalations ({len(pending_escs)})")
        for esc in pending_escs:
            lines.append(
                f"- `{esc.get('event_id')}` [{esc.get('severity')}] from `{esc.get('source_node_id')}`: {esc.get('summary')}"
            )

    if trend:
        lines.append("")
        lines.append("### Workflow Efficiency Trend")
        lines.append("| Version | Runs | Useful | Isolation | 1st-Pass Merge | Avg Cost/Task |")
        lines.append("| :--- | :--- | :--- | :--- | :--- | :--- |")
        for row in trend:
            avg_cost = row.get("avg_weighted_cost_per_task")
            cost_str = "N/A" if avg_cost is None else f"{float(avg_cost):.2f}"
            lines.append(
                f"| `{row['workflow_version']}` | {row['runs']} | "
                f"{_fmt_pct(row.get('avg_useful_token_ratio'))} | "
                f"{_fmt_pct(row.get('avg_context_isolation_ratio'))} | "
                f"{_fmt_pct(row.get('avg_first_pass_auto_merge_rate'))} | {cost_str} |"
            )

    lines.append("")
    if delivery:
        lines.append(f"**Delivery**: {delivery['step']} (worker running: {delivery['running']})")
        if delivery.get("failure"):
            lines.append(f"Failed at {delivery['failure']} ({delivery['error']}).")
        if (not delivery['running'] and delivery['step'] != 'completed'
                and root_node and root_node.status == NodeStatus.COMPLETED):
            lines.append(f"Reconcile approved steps with `baton finalize --run-id {run_id} --resume-delivery`.")
    if root_node is not None and root_node.status == NodeStatus.COMPLETED:
        lines.append(f"**Finalize Status**: Already finalized onto `{base_branch}`.")
    elif ready_to_finalize:
        lines.append(
            f"**Finalize Status**: Ready — ask user for confirmation, then run `baton finalize --run-id {run_id}`."
        )
    else:
        reasons: list[str] = []
        if root_node is None or root_node.status != NodeStatus.RUNNING:
            reasons.append("root is not running")
        if rt.store.pending_merges(run_id):
            reasons.append("unfinished merge trials")
        if active_children:
            reasons.append(f"active children: {active_children}")
        if pending_escs:
            reasons.append(f"{len(pending_escs)} unresolved escalation(s)")
        if commits_ahead == 0:
            reasons.append("no merged commits ahead of base branch yet")
        lines.append(f"**Finalize Status**: Not ready ({'; '.join(reasons)}).")

    print("\n".join(lines))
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

    from baton.server.app import create_app

    app = create_app(args.repo)
    print(f"Baton Parallel GUI running at http://{args.host}:{args.port} (repo={args.repo.resolve()})")
    uvicorn.run(app, host=args.host, port=args.port, log_level="warning")
    return 0


def cmd_mcp(args: argparse.Namespace) -> int:
    from baton.mcp_server import BatonMCPServer

    return BatonMCPServer(args.repo).serve_stdio()


QUICKSTART_CARD = """\
Baton - Chat-First Multi-Agent Worktree Runtime

Quickstart:
  baton chat                                  Start an interactive Commander session
  baton run --commander <model> "<task>"      Run one Commander turn
  baton daemon start --takeover               Detach a run-scoped successor monitor
  baton daemon watch                          Record provider quota changes
  baton pool                                  Show the zero-token global compute pool
  baton setup                                 Configure Baton and install the root skill
  baton demo                                  Launch the zero-token demo GUI
  baton --help                                Show all commands and options
"""

HELP_EPILOG = """\
Core Commands (Start Here):
  chat, run, pool, setup

GUI & IDE Integration:
  demo, serve, mcp

Orchestration & Runtime Primitives:
  init-run, spawn, merge, handoff, resume, finalize, report, tree, prune,
  escalate, metrics, config, doctor, session

Multimodal Assets:
  baton generate "<prompt>" --out <path>  Generate an image, video, or audio asset
  baton verify-asset <path>               Verify a binary asset's format, size, and dimensions
"""


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="baton",
        description="Baton local runtime CLI.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=HELP_EPILOG,
    )
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    sub = parser.add_subparsers(dest="command", required=False)

    p_doc = sub.add_parser("doctor", help="Check local Python/Git/Node/Codex/DSH/skills and global routing config")
    p_doc.add_argument("--repo", type=Path, default=Path.cwd())

    p_cfg = sub.add_parser("config", help="View or update global ~/.baton/config.yaml routing and quota switches")
    p_cfg.add_argument("--enable-codex", action="store_true", help="Enable Codex CLI in automatic routing")
    p_cfg.add_argument("--disable-codex", action="store_true", help="Disable Codex CLI (protect exhausted quota)")
    p_cfg.add_argument("--enable-claude", action="store_true", help="Enable Claude Code CLI in automatic routing")
    p_cfg.add_argument("--disable-claude", action="store_true", help="Disable Claude Code CLI (protect exhausted quota)")
    p_cfg.add_argument("--enable-antigravity", action="store_true", help="Enable Antigravity CLI in automatic routing")
    p_cfg.add_argument("--disable-antigravity", action="store_true", help="Disable Antigravity CLI")
    p_cfg.add_argument(
        "--routing-strategy",
        choices=["smart_hybrid", "subscription_first", "preserve_flagship"],
        default=None,
        help="Economic routing policy: smart_hybrid (default), subscription_first, or preserve_flagship",
    )
    p_cfg.add_argument(
        "--default-leaf",
        type=_routing_arg,
        default=None,
    )
    p_cfg.add_argument("--default-leaf-effort", choices=["low", "medium", "high", "xhigh", "max"], default=None)
    p_cfg.add_argument(
        "--heavy-model",
        type=_routing_arg,
        default=None,
    )
    p_cfg.add_argument("--heavy-effort", choices=["low", "medium", "high", "xhigh", "max"], default=None)
    p_cfg.add_argument("--auto-init-git", dest="auto_init_git", action="store_true", default=None)
    p_cfg.add_argument("--no-auto-init-git", dest="auto_init_git", action="store_false")

    p_setup = sub.add_parser("setup", help="Initialize global config, detect local CLIs, and install the root skill")
    p_setup.add_argument("--json", action="store_true", help="Output machine-readable setup summary")
    p_setup.add_argument(
        "--skill-dir",
        action="append",
        default=[],
        help="Target skills directory to install baton-root into (repeatable)",
    )
    p_setup.add_argument(
        "--install-mcp",
        action="store_true",
        help="Also register the Baton MCP server for the Antigravity desktop harness",
    )

    p_chat = sub.add_parser(
        "chat",
        help="Start the single-terminal Commander REPL with in-place Root Failover",
    )
    p_chat.add_argument("--repo", type=Path, default=Path.cwd())
    p_chat.add_argument("--run-id", default=None)
    p_chat.add_argument("--commander", default="auto")
    p_chat.add_argument("--effort", default=None)
    p_chat.add_argument("--goal", default="Interactive Baton session")
    p_chat.add_argument("--resume", action="store_true")

    p_run = sub.add_parser(
        "run",
        help="Run one Commander turn and print a JSON or Markdown report",
    )
    p_run.add_argument("prompt")
    p_run.add_argument("--repo", type=Path, default=Path.cwd())
    p_run.add_argument("--run-id", default=None)
    p_run.add_argument("--commander", default="auto")
    p_run.add_argument("--effort", default=None)
    p_run.add_argument("--timeout", type=float, default=300.0)
    p_run.add_argument("--json", action="store_true")

    p_pool = sub.add_parser(
        "pool",
        help="Show, reset, or probe the zero-token global compute pool",
    )
    p_pool.add_argument(
        "--probe",
        action="store_true",
        help="Probe available non-mock models for wake-up health",
    )
    p_pool.add_argument(
        "--reset",
        nargs="?",
        const="ALL",
        default=None,
        help="Reset cooldowns for ALL models or a specific model name",
    )
    p_pool.add_argument(
        "--modality",
        choices=["all", "code", "image", "video", "audio"],
        default="code",
        help="Filter catalog profiles by modality (default: code)",
    )
    p_pool.add_argument("--json", action="store_true")

    p_va = sub.add_parser(
        "verify-asset",
        help="Verify a binary media asset (format, size, dimensions)",
    )
    p_va.add_argument("path", help="asset file path to verify")
    p_va.add_argument(
        "--format",
        dest="format",
        default=None,
        help="expected format (png, jpeg, gif, webp, mp4, webm, wav, mp3, svg)",
    )
    p_va.add_argument("--min-bytes", type=int, default=16, help="minimum allowed file size")
    p_va.add_argument("--min-width", type=int, default=None, help="minimum image width")
    p_va.add_argument("--min-height", type=int, default=None, help="minimum image height")
    p_va.add_argument("--json", action="store_true", help="emit report as JSON")

    p_gen = sub.add_parser(
        "generate",
        help="Generate an image, video, or audio asset with provider failover",
    )
    p_gen.add_argument("prompt", help="generation prompt")
    p_gen.add_argument(
        "--modality",
        choices=["image", "video", "audio"],
        default="image",
        help="media modality to generate (default: image)",
    )
    p_gen.add_argument("--out", required=True, type=Path, help="output file path")
    p_gen.add_argument("--provider", default=None, help="use only this provider (mock requires explicit selection)")
    p_gen.add_argument("--model", default=None, help="provider model override")
    p_gen.add_argument("--json", action="store_true", help="emit result as JSON")

    p_demo = sub.add_parser("demo", help="Launch the interactive GUI with a zero-token demo sandbox tree")
    p_demo.add_argument("--host", default="127.0.0.1")
    p_demo.add_argument("--port", type=int, default=18731)
    p_demo.add_argument("--no-browser", action="store_true")

    p_sess = sub.add_parser("session", help="Inspect active workspace handshake session")
    p_sess.add_argument("--repo", type=Path, default=Path.cwd())
    p_sess.add_argument("--json", action="store_true", help="Output JSON (default format)")

    p_init = sub.add_parser("init-run", help="Initialize a new Baton run and Root Merge Buffer (auto-inits Git on empty dirs)")
    p_init.add_argument("--repo", type=Path, default=Path.cwd())
    p_init.add_argument("--goal", required=True)
    p_init.add_argument(
        "--root-agent",
        default="antigravity",
        type=_target_arg,
    )
    from baton.daemon import add_binding_options

    p_init.add_argument("--run-id", default=None)
    p_init.add_argument("--daemon", action="store_true",
                        help="Arm detached takeover for this host without invoking another Root")
    add_binding_options(p_init)
    p_init.add_argument("--workflow-version", default=f"v{__version__}")
    p_init.add_argument("--verify-timeout", type=_positive_seconds, metavar="SECONDS",
                        help="Per-command timeout for merge and final checks (default 600)")
    p_init.add_argument("--max-depth", type=int, default=None)
    p_init.add_argument("--max-parallel-codex", type=int, default=None)
    p_init.add_argument("--max-parallel-dsh", type=int, default=None)
    p_init.add_argument("--max-parallel-heavy", "--max-parallel-dsh-pro", dest="max_parallel_dsh_pro", type=int, default=None)
    p_init.add_argument("--no-auto-git", action="store_true", help="Fail instead of auto-initializing Git on an empty folder")

    p_spawn = sub.add_parser("spawn", help="Spawn a child node in an isolated Git Worktree")
    p_spawn.add_argument("--repo", type=Path, default=Path.cwd())
    p_spawn.add_argument("--run-id", default=None)
    p_spawn.add_argument("--parent", default="root")
    p_spawn.add_argument(
        "--node-id",
        required=True,
        type=_validate_spawn_node_id,
        help="Child node id in n-foo format (e.g. n-foo); 'root' is not allowed",
    )
    p_spawn.add_argument("--role", default="leaf", choices=["manager", "leaf"])
    p_spawn.add_argument(
        "--model",
        required=True,
        type=_worker_arg,
    )
    p_spawn.add_argument("--effort", default=None, choices=["low", "medium", "high", "xhigh", "max"])
    p_spawn.add_argument("--title", required=True)
    p_spawn.add_argument("--goal", required=True)
    p_spawn.add_argument("--prompt", required=True)
    p_spawn.add_argument("--allow", action="append", default=[])
    p_spawn.add_argument("--forbid", action="append", default=[])
    p_spawn.add_argument("--verify-cmd", default=None)
    p_spawn.add_argument("--context-budget", type=int, help="DSH tool-step input limit including cache")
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
    p_merge.add_argument("--retry-verify", action="store_true",
                         help="Checkpoint a scoped repair and rerun all gates after VERIFY_FAILED")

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
    p_handoff.add_argument(
        "--to-model",
        required=True,
        type=_target_arg,
    )
    p_handoff.add_argument("--to-effort", default=None, choices=["low", "medium", "high", "xhigh", "max"])
    p_handoff.add_argument(
        "--reason",
        default="QUOTA_EXHAUSTED",
        choices=[r.value for r in HandoffReason],
    )
    p_handoff.add_argument("--note", default="")
    p_handoff.add_argument("--resume", action="store_true")
    p_handoff.add_argument("--timeout", type=float, default=300.0)
    p_handoff.add_argument("--clean-rollback", dest="clean_rollback", action="store_true", default=None)
    p_handoff.add_argument("--keep-wip", dest="clean_rollback", action="store_false")

    p_resume = sub.add_parser("resume", help="Recover a run after a crash or root-agent exhaustion")
    p_resume.add_argument("--repo", type=Path, default=Path.cwd())
    p_resume.add_argument("--run-id", default=None)
    p_resume.add_argument(
        "--root-agent",
        type=_target_arg,
        default=None,
    )
    p_resume.add_argument("--expect-root", type=_target_arg,
                          help="Reject a takeover from an unexpected owner")
    p_resume.add_argument("--reason", choices=["MANUAL_HANDOFF", "QUOTA_EXHAUSTED"], default="MANUAL_HANDOFF")
    p_resume.add_argument("--no-clean-locks", action="store_true")

    p_fin = sub.add_parser("finalize", help="Human-confirmed merge of verified root/buffer onto base_branch")
    p_fin.add_argument("--repo", type=Path, default=Path.cwd())
    p_fin.add_argument("--run-id", default=None)
    p_fin.add_argument("--verify-cmd", help="Additional test command for the final combined commit")
    p_fin.add_argument("--detach", action="store_true",
                       help="Run finalize in an independent worker and wait for its result")
    p_fin.add_argument("--tag", help="Authorize an annotated local tag on the verified commit")
    p_fin.add_argument("--push", action="store_true",
                       help="Authorize pushing the verified base branch and selected tag to origin")
    p_fin.add_argument("--release", action="store_true",
                       help="Authorize a GitHub Release with generated notes (requires --tag and --push)")
    p_fin.add_argument("--resume-delivery", action="store_true",
                       help="Reconcile only the authorized post-merge steps for --run-id")
    cleanup = p_fin.add_mutually_exclusive_group()
    cleanup.add_argument(
        "--keep-worktrees", dest="cleanup", action="store_false",
        help="Keep this run's worktrees and temporary branches after merging",
    )
    cleanup.add_argument("--cleanup", action="store_true", help=argparse.SUPPRESS)
    p_fin.set_defaults(cleanup=True)

    p_rep = sub.add_parser("report", help="Render compact Chat-First Markdown summary (tree, tokens, diff, finalize status)")
    p_rep.add_argument("--repo", type=Path, default=Path.cwd())
    p_rep.add_argument("--run-id", default=None)
    p_rep.add_argument("--json", action="store_true")
    p_rep.add_argument("--review-lines", type=int, default=100,
                       help="Flag merged nodes at this many inserted + deleted lines (default 100)")
    p_rep.add_argument(
        "--rates",
        type=Path,
        default=None,
        help="Optional JSON file mapping model keys to {input, cached_input, output} USD per 1M tokens",
    )

    p_metrics = sub.add_parser("metrics", help="Show passive zero-quota efficiency metrics or version trend")
    p_metrics.add_argument("--repo", type=Path, default=Path.cwd())
    p_metrics.add_argument("--run-id", default=None)
    p_metrics.add_argument("--trend", action="store_true")

    p_serve = sub.add_parser("serve", help="Start local FastAPI/WebSocket daemon & Parallel Worktree GUI")
    p_serve.add_argument("--repo", type=Path, default=Path.cwd())
    p_serve.add_argument("--host", default="127.0.0.1")
    p_serve.add_argument("--port", type=int, default=18731)

    p_mcp = sub.add_parser("mcp", help="Start zero-dependency MCP JSON-RPC 2.0 stdio server")
    p_mcp.add_argument("--repo", type=Path, default=Path.cwd())

    from baton import daemon, pytest_gate
    daemon.add_parser(sub)
    pytest_gate.configure_parser(sub.add_parser("pytest-gate", help="Record or compare pytest results"))

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if not args.command:
        print(QUICKSTART_CARD)
        return 0
    if args.command == "pytest-gate":
        from baton import pytest_gate
        return pytest_gate.run(args)
    if args.command == "daemon":
        from baton import daemon
        return daemon.run(args)
    if args.command == "doctor":
        return cmd_doctor(args.repo)
    if args.command == "config":
        return cmd_config(args)
    if args.command == "setup":
        return cmd_setup(args)
    if args.command == "chat":
        return cmd_chat(args)
    if args.command == "run":
        return cmd_run(args)
    if args.command == "pool":
        return cmd_pool(args)
    if args.command == "verify-asset":
        return cmd_verify_asset(args)
    if args.command == "generate":
        return cmd_generate(args)
    if args.command == "demo":
        return cmd_demo(args)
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
    if args.command == "resume":
        return cmd_resume(args)
    if args.command == "finalize":
        return cmd_finalize(args)
    if args.command == "report":
        return cmd_report(args)
    if args.command == "metrics":
        return cmd_metrics(args)
    if args.command == "serve":
        return cmd_serve(args)
    if args.command == "mcp":
        return cmd_mcp(args)
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
