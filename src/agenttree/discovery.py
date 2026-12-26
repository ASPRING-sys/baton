"""Zero-config local ecosystem discovery and self-contained DSH profile bootstrap.

The helpers in this module are intentionally defensive: discovery is best-effort
and must never fail because a registry key, directory, or malformed MCP config is
unavailable. All writes use an atomic temp-file + ``os.replace`` transaction.
"""

from __future__ import annotations

import json
import os
import sys
import tempfile
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict


class DiscoveredApp(BaseModel):
    """A locally discovered CLI provider or desktop harness."""

    model_config = ConfigDict(extra="forbid")

    name: str
    category: Literal["cli_provider", "desktop_harness"]
    installed: bool
    executable: str | None = None
    source: str = ""
    notes: str = ""


_DSH_PROFILE_FILES: tuple[tuple[str, str], ...] = (
    ("account-low.yml", "low"),
    ("account.yml", "high"),
    ("account-max.yml", "max"),
)


def _atomic_write_text(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(
        prefix=f".{path.name}-", suffix=".tmp", dir=str(path.parent)
    )
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(content)
        os.replace(tmp_name, path)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def ensure_self_contained_dsh_profiles(profile_dir: Path | None = None) -> Path:
    """Create the three DSH effort overlays atomically and return their directory."""
    if profile_dir is None:
        env_dir = os.environ.get("ATREE_DSH_PROFILE_DIR", "").strip()
        if env_dir:
            target = Path(env_dir).expanduser()
        else:
            target = Path.home() / ".agenttree" / "profiles" / "dsh"
    else:
        target = Path(profile_dir).expanduser()

    target.mkdir(parents=True, exist_ok=True)
    for filename, effort in _DSH_PROFILE_FILES:
        path = target / filename
        expected = f"reasoningEffort: {effort}\n"
        try:
            if path.is_file() and path.read_text(encoding="utf-8") == expected:
                continue
        except OSError:
            pass
        _atomic_write_text(path, expected)
    return target


def _query_registry_value(key: Any, name: str, winreg: Any) -> str:
    try:
        value, _value_type = winreg.QueryValueEx(key, name)
    except OSError:
        return ""
    return str(value).strip() if value is not None else ""


def scan_windows_uninstall_registry() -> list[tuple[str, str]]:
    """Safely scan Windows uninstall registry keys for installed applications.

    Returns ``(display_name, location_hint)`` pairs. On non-Windows platforms or
    when the registry is inaccessible, returns an empty list.
    """
    if sys.platform != "win32":
        return []
    try:
        import winreg  # type: ignore[import-not-found]
    except Exception:
        return []

    hives = (
        ("HKCU", getattr(winreg, "HKEY_CURRENT_USER", None)),
        ("HKLM", getattr(winreg, "HKEY_LOCAL_MACHINE", None)),
    )
    uninstall_paths = (
        r"SOFTWARE\Microsoft\Windows\CurrentVersion\Uninstall",
        r"SOFTWARE\WOW6432Node\Microsoft\Windows\CurrentVersion\Uninstall",
    )
    views: list[int] = [0]
    for attr in ("KEY_WOW64_64KEY", "KEY_WOW64_32KEY"):
        flag = getattr(winreg, attr, None)
        if isinstance(flag, int) and flag not in views:
            views.append(flag)

    results: list[tuple[str, str]] = []
    seen: set[tuple[str, str]] = set()

    for _hive_name, hive in hives:
        if hive is None:
            continue
        for uninstall_path in uninstall_paths:
            for view in views:
                access = getattr(winreg, "KEY_READ", 0) | view
                root_key = None
                try:
                    root_key = winreg.OpenKey(hive, uninstall_path, 0, access)
                except OSError:
                    continue
                try:
                    index = 0
                    while True:
                        try:
                            sub_name = winreg.EnumKey(root_key, index)
                        except OSError:
                            break
                        index += 1
                        sub_key = None
                        try:
                            sub_key = winreg.OpenKey(root_key, sub_name, 0, access)
                            display_name = _query_registry_value(
                                sub_key, "DisplayName", winreg
                            )
                            if not display_name:
                                continue
                            location = (
                                _query_registry_value(
                                    sub_key, "InstallLocation", winreg
                                )
                                or _query_registry_value(
                                    sub_key, "DisplayIcon", winreg
                                )
                                or _query_registry_value(
                                    sub_key, "UninstallString", winreg
                                )
                            )
                            item = (display_name, location)
                            if item not in seen:
                                seen.add(item)
                                results.append(item)
                        except OSError:
                            continue
                        finally:
                            if sub_key is not None:
                                try:
                                    winreg.CloseKey(sub_key)
                                except OSError:
                                    pass
                finally:
                    try:
                        winreg.CloseKey(root_key)
                    except OSError:
                        pass

    return results


_CLI_SPECS: tuple[tuple[str, tuple[str, ...], str], ...] = (
    (
        "codex",
        ("codex", "codex.cmd", "codex.exe", "codex.bat", "codex.ps1"),
        "OpenAI Codex CLI",
    ),
    (
        "claude",
        ("claude", "claude.cmd", "claude.exe", "claude.bat", "claude.ps1"),
        "Anthropic Claude Code CLI",
    ),
    (
        "dsh",
        ("dsh", "dsh.cmd", "dsh.exe", "dsh.bat", "dsh.ps1"),
        "DeepSeek DSH NEXT CLI",
    ),
    (
        "dsh_pro",
        (
            "dsh_pro",
            "dsh-pro",
            "dsh_pro.cmd",
            "dsh-pro.cmd",
            "dsh_pro.exe",
            "dsh-pro.exe",
        ),
        "DeepSeek V4 Pro CLI profile",
    ),
    (
        "gemini",
        ("gemini", "gemini.cmd", "gemini.exe", "gemini.bat", "gemini.ps1"),
        "Google Gemini CLI",
    ),
    (
        "agy",
        ("agy", "agy.exe", "agy.cmd"),
        "Google Antigravity CLI",
    ),
    (
        "qwen",
        ("qwen", "qwen.cmd", "qwen.exe", "qwen.bat", "qwen.ps1"),
        "Qwen Code CLI",
    ),
    (
        "kimi",
        ("kimi", "kimi.cmd", "kimi.exe", "kimi.bat", "kimi.ps1"),
        "Kimi CLI",
    ),
    (
        "opencode",
        (
            "opencode",
            "opencode.cmd",
            "opencode.exe",
            "opencode.bat",
            "opencode.ps1",
        ),
        "OpenCode CLI",
    ),
)

_DESKTOP_SPECS: tuple[tuple[str, tuple[str, ...], str], ...] = (
    (
        "antigravity",
        (
            "Antigravity.exe",
            "antigravity.exe",
            "antigravity",
            "Antigravity",
        ),
        "Google Antigravity desktop harness",
    ),
    (
        "cursor",
        ("Cursor.exe", "cursor.exe", "cursor", "Cursor"),
        "Cursor desktop harness",
    ),
    (
        "dsh_next",
        (
            "DSH NEXT.exe",
            "dsh next.exe",
            "dsh_next",
            "dsh-next",
            "dsh_next.exe",
            "dsh-next.exe",
        ),
        "DeepSeek DSH NEXT desktop harness",
    ),
)


def _safe_env_path(name: str) -> Path | None:
    raw = os.environ.get(name, "").strip()
    if not raw:
        return None
    try:
        return Path(raw).expanduser()
    except Exception:
        return None


def _direct_match(directory: Path, aliases: tuple[str, ...]) -> Path | None:
    # Check the handful of known names instead of stat'ing every System32 entry
    # for each provider. Ordinary Windows PATH directories are case insensitive.
    if os.name == "nt":
        for name in aliases:
            candidate = directory / name
            try:
                if candidate.is_file():
                    return candidate
            except OSError:
                continue
        return None
    try:
        children = list(directory.iterdir())
    except OSError:
        return None
    by_name: dict[str, Path] = {}
    for child in children:
        try:
            if child.is_file():
                by_name[child.name.casefold()] = child
        except OSError:
            continue
    for alias in aliases:
        found = by_name.get(alias.casefold())
        if found is not None:
            return found
    return None


def _bounded_match(
    root: Path, aliases: tuple[str, ...], *, max_depth: int
) -> Path | None:
    if not root.is_dir():
        return None
    alias_names = {a.casefold() for a in aliases}
    try:
        for current, dir_names, file_names in os.walk(root):
            current_path = Path(current)
            try:
                depth = len(current_path.relative_to(root).parts)
            except ValueError:
                depth = 0
            for file_name in file_names:
                if file_name.casefold() in alias_names:
                    candidate = current_path / file_name
                    try:
                        if candidate.is_file():
                            return candidate
                    except OSError:
                        continue
            if depth >= max_depth:
                dir_names[:] = []
            else:
                dir_names.sort(key=str.casefold)
    except OSError:
        return None
    return None


def _mac_app_bundle(app_name: str, binary_name: str | None = None) -> Path | None:
    bundle = Path("/Applications") / f"{app_name}.app"
    if not bundle.exists():
        return None
    if binary_name:
        inner = bundle / "Contents" / "MacOS" / binary_name
        if inner.exists():
            return inner
    return bundle


def _registry_keywords(app_name: str) -> tuple[str, ...]:
    if app_name == "antigravity":
        return ("antigravity",)
    if app_name == "cursor":
        return ("cursor",)
    if app_name == "dsh_next":
        return ("dsh next", "dsh_next", "dsh-next")
    if app_name in ("dsh", "dsh_pro"):
        return ("dsh next", "deepseek harness", "deepseek dsh")
    # Do not match pure CLI tools (gemini/claude/codex/qwen/kimi/opencode) against
    # Windows Uninstall registry entries, which may point to unrelated desktop GUIs.
    return ()


def _registry_match(
    app_name: str,
    records: list[tuple[str, str]],
) -> tuple[str, str] | None:
    keywords = _registry_keywords(app_name)
    for display_name, location in records:
        haystack = f"{display_name} {location}".casefold()
        if any(keyword in haystack for keyword in keywords):
            return display_name, location
    return None


def discover_local_ecosystem(
    *,
    extra_search_dirs: list[Path | str] | tuple[Path | str, ...] | None = None,
    check_registry: bool = True,
) -> dict[str, Any]:
    """Discover local CLI providers and desktop harnesses without mutating user config."""
    profiles_dir = ensure_self_contained_dsh_profiles()

    roots: list[tuple[Path, str, int]] = []
    seen_roots: set[str] = set()

    def add_root(path: Path | None, source: str, depth: int = 0) -> None:
        if path is None:
            return
        try:
            key = str(path.expanduser()).casefold()
        except Exception:
            return
        if key in seen_roots:
            return
        seen_roots.add(key)
        roots.append((path.expanduser(), source, depth))

    path_env = os.environ.get("PATH", "")
    for entry in path_env.split(os.pathsep):
        if entry.strip():
            add_root(Path(entry.strip()), "PATH", 0)

    appdata = _safe_env_path("APPDATA")
    if appdata is not None:
        add_root(appdata / "npm", "npm", 0)
    localappdata = _safe_env_path("LOCALAPPDATA")
    if localappdata is not None:
        add_root(localappdata / "Programs", "local-programs", 3)
        add_root(localappdata / "agy" / "bin", "agy-bin", 0)

    add_root(Path.home() / ".local" / "bin", "local-bin", 0)
    add_root(Path.home() / ".cargo" / "bin", "cargo-bin", 0)
    add_root(Path(r"D:\DSH\DSH NEXT"), "dsh-dir", 1)
    if localappdata is not None:
        add_root(localappdata / "Programs" / "DSH NEXT", "dsh-dir", 1)
        add_root(localappdata / "Programs" / "Cursor", "local-programs", 2)
        add_root(localappdata / "Programs" / "Antigravity", "local-programs", 2)
    add_root(Path("/Applications"), "applications", 0)

    if extra_search_dirs is not None:
        if isinstance(extra_search_dirs, (str, os.PathLike)):
            raw_extra: list[Path | str] = [extra_search_dirs]
        else:
            raw_extra = list(extra_search_dirs)
        for raw in raw_extra:
            try:
                extra_path = Path(raw).expanduser()
            except Exception:
                continue
            if extra_path.is_file():
                add_root(extra_path.parent, "extra", 0)
            else:
                add_root(extra_path, "extra", 3)

    registry_records: list[tuple[str, str]] = (
        scan_windows_uninstall_registry() if check_registry else []
    )

    def detect(
        app_name: str,
        category: Literal["cli_provider", "desktop_harness"],
        aliases: tuple[str, ...],
        notes: str,
    ) -> DiscoveredApp:
        # Direct known executable locations first.
        known_candidates: list[Path] = []
        if app_name == "codex" and appdata is not None:
            known_candidates.extend(
                [appdata / "npm" / "codex.cmd", appdata / "npm" / "codex"]
            )
        if app_name in ("dsh", "dsh_pro", "dsh_next"):
            known_candidates.append(Path(r"D:\DSH\DSH NEXT\DSH NEXT.exe"))
            if localappdata is not None:
                known_candidates.append(
                    localappdata / "Programs" / "DSH NEXT" / "DSH NEXT.exe"
                )
        if app_name == "cursor" and localappdata is not None:
            known_candidates.append(
                localappdata / "Programs" / "cursor" / "Cursor.exe"
            )
        if app_name == "antigravity" and localappdata is not None:
            known_candidates.append(
                localappdata / "Programs" / "Antigravity" / "Antigravity.exe"
            )
        if app_name == "agy" and localappdata is not None:
            agy_bin = localappdata / "agy" / "bin"
            known_candidates.extend(
                [agy_bin / "agy.exe", agy_bin / "agy.cmd", agy_bin / "agy"]
            )
        for candidate in known_candidates:
            try:
                if candidate.is_file():
                    return DiscoveredApp(
                        name=app_name,
                        category=category,
                        installed=True,
                        executable=str(candidate),
                        source="known-path",
                        notes=notes,
                    )
            except OSError:
                continue

        # macOS application bundles.
        if sys.platform == "darwin":
            bundle_specs = {
                "antigravity": ("Antigravity", "Antigravity"),
                "cursor": ("Cursor", "Cursor"),
                "dsh_next": ("DSH NEXT", "DSH NEXT"),
            }
            if app_name in bundle_specs:
                bundle_name, binary_name = bundle_specs[app_name]
                found_bundle = _mac_app_bundle(bundle_name, binary_name)
                if found_bundle is not None:
                    return DiscoveredApp(
                        name=app_name,
                        category=category,
                        installed=True,
                        executable=str(found_bundle),
                        source="applications",
                        notes=notes,
                    )

        # Search roots in priority order.
        for root, source, depth in roots:
            if not root.exists():
                continue
            try:
                found = (
                    _direct_match(root, aliases)
                    if depth == 0
                    else _bounded_match(root, aliases, max_depth=depth)
                )
            except OSError:
                found = None
            if found is not None:
                return DiscoveredApp(
                    name=app_name,
                    category=category,
                    installed=True,
                    executable=str(found),
                    source=source,
                    notes=notes,
                )

        # Windows uninstall registry fallback.
        registry_hit = _registry_match(app_name, registry_records)
        if registry_hit is not None:
            display_name, location = registry_hit
            executable: str | None = None
            try:
                loc_path = Path(location.strip('"')) if location else None
                if loc_path is not None and loc_path.is_file():
                    executable = str(loc_path)
                elif loc_path is not None and loc_path.is_dir():
                    reg_found = (
                        _direct_match(loc_path, aliases)
                        or _bounded_match(loc_path, aliases, max_depth=2)
                    )
                    if reg_found is not None:
                        executable = str(reg_found)
            except OSError:
                executable = None
            return DiscoveredApp(
                name=app_name,
                category=category,
                installed=True,
                executable=executable,
                source="registry",
                notes=f"{notes} (registry: {display_name})",
            )

        return DiscoveredApp(
            name=app_name,
            category=category,
            installed=False,
            executable=None,
            source="",
            notes=notes,
        )

    cli_apps: list[DiscoveredApp] = [
        detect(name, "cli_provider", aliases, notes)
        for name, aliases, notes in _CLI_SPECS
    ]
    desktop_apps: list[DiscoveredApp] = [
        detect(name, "desktop_harness", aliases, notes)
        for name, aliases, notes in _DESKTOP_SPECS
    ]

    cli_by_name = {app.name: app for app in cli_apps}
    desktop_by_name = {app.name: app for app in desktop_apps}

    # DSH NEXT provides both the `dsh` and `dsh_pro` routing profiles.
    dsh_app = cli_by_name["dsh"]
    dsh_pro_app = cli_by_name["dsh_pro"]
    dsh_next_app = desktop_by_name["dsh_next"]
    if dsh_app.installed and not dsh_pro_app.installed:
        cli_by_name["dsh_pro"] = DiscoveredApp(
            name="dsh_pro",
            category="cli_provider",
            installed=True,
            executable=dsh_app.executable,
            source=dsh_app.source,
            notes="DeepSeek V4 Pro profile available through the DSH CLI",
        )
    elif dsh_pro_app.installed and not dsh_app.installed:
        cli_by_name["dsh"] = DiscoveredApp(
            name="dsh",
            category="cli_provider",
            installed=True,
            executable=dsh_pro_app.executable,
            source=dsh_pro_app.source,
            notes="DeepSeek DSH profile available through the DSH Pro CLI",
        )
    if dsh_next_app.installed:
        if not cli_by_name["dsh"].installed:
            cli_by_name["dsh"] = DiscoveredApp(
                name="dsh",
                category="cli_provider",
                installed=True,
                executable=dsh_next_app.executable,
                source=f"desktop:{dsh_next_app.source}",
                notes="DeepSeek DSH CLI shares the installed DSH NEXT desktop binary",
            )
        if not cli_by_name["dsh_pro"].installed:
            cli_by_name["dsh_pro"] = DiscoveredApp(
                name="dsh_pro",
                category="cli_provider",
                installed=True,
                executable=dsh_next_app.executable,
                source=f"desktop:{dsh_next_app.source}",
                notes="DeepSeek V4 Pro shares the installed DSH NEXT desktop binary",
            )

    cli_apps = [
        cli_by_name[name] for name, _aliases, _notes in _CLI_SPECS
    ]
    desktop_apps = [
        desktop_by_name[name] for name, _aliases, _notes in _DESKTOP_SPECS
    ]

    return {
        "cli_providers": [app.model_dump() for app in cli_apps],
        "desktop_harnesses": [app.model_dump() for app in desktop_apps],
        "dsh_profiles_dir": str(profiles_dir),
    }


def register_antigravity_mcp(
    mcp_config_path: Path | str | None = None,
    *,
    command: str = "atree",
    args: list[str] | tuple[str, ...] | str | None = None,
) -> tuple[bool, Path]:
    """Non-destructively add AgentTree to Antigravity's MCP configuration.

    Returns ``(changed, path)``. Existing unrelated configuration and MCP servers
    are preserved; malformed/non-object JSON is left untouched.
    """
    if mcp_config_path is None:
        path = Path.home() / ".gemini" / "antigravity" / "mcp_config.json"
    else:
        path = Path(mcp_config_path).expanduser()

    if args is None:
        arg_list: list[str] = ["mcp"]
    elif isinstance(args, str):
        arg_list = [args]
    else:
        arg_list = [str(item) for item in args]

    data: dict[str, Any] = {}
    if path.is_file():
        try:
            raw_text = path.read_text(encoding="utf-8")
        except OSError:
            return False, path
        if raw_text.strip():
            try:
                parsed = json.loads(raw_text)
            except (json.JSONDecodeError, ValueError):
                return False, path
            if not isinstance(parsed, dict):
                return False, path
            data = parsed

    servers = data.get("mcpServers")
    if servers is None:
        servers = {}
    elif not isinstance(servers, dict):
        return False, path

    existing = servers.get("agenttree")
    if (
        isinstance(existing, dict)
        and existing.get("command") == command
        and existing.get("args") == arg_list
    ):
        return False, path

    servers = dict(servers)
    servers["agenttree"] = {"command": command, "args": arg_list}
    data = dict(data)
    data["mcpServers"] = servers
    content = json.dumps(data, indent=2, ensure_ascii=False) + "\n"
    _atomic_write_text(path, content)
    return True, path
