"""Per-checkout Python and pytest environment isolation helpers.

Provides non-mutating environment builders for:
- Worker subprocesses (`apply_worker_python_env`), using checkout-scoped
  `PYTHONPATH` and pytest paths without creating files in the checkout.
- Verification commands (`verification_python_env`), adding a per-invocation
  private temporary directory for `TEMP`/`TMP`/`TMPDIR` and default pytest
  `--basetemp` / `cache_dir` with automatic cleanup.
"""

from __future__ import annotations

import os
import shlex
import tempfile
from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager
from pathlib import Path

BATON_PYTHONPATH_MARKER = "BATON_PYTHONPATH_INJECTED"
BATON_PYTEST_ADDOPTS_MARKER = "BATON_PYTEST_ADDOPTS_INJECTED"


def _norm_path(value: str) -> str:
    return os.path.normcase(os.path.normpath(value))


def _get_env(env: Mapping[str, str], name: str) -> str | None:
    if name in env:
        return env[name]
    if os.name == "nt":
        target = name.upper()
        for key, val in env.items():
            if key.upper() == target:
                return val
    return None


def _pop_env(env: dict[str, str], name: str) -> None:
    if os.name == "nt":
        target = name.upper()
        for key in [k for k in env if k.upper() == target]:
            env.pop(key, None)
    else:
        env.pop(name, None)


def _set_env(env: dict[str, str], name: str, value: str) -> None:
    _pop_env(env, name)
    env[name] = value


def _tokenize_addopts(raw: str) -> list[str]:
    if not raw or not raw.strip():
        return []
    try:
        return shlex.split(raw, posix=True)
    except ValueError:
        return raw.split()


def _tokenize_command(command: str | Sequence[str] | None) -> list[str]:
    if not command:
        return []
    if not isinstance(command, str):
        return [str(part) for part in command]
    try:
        tokens = shlex.split(command, posix=(os.name != "nt"))
    except ValueError:
        tokens = command.split()
    return [tok.strip("\"'") for tok in tokens]


def _has_basetemp_option(tokens: Sequence[str]) -> bool:
    return any(tok == "--basetemp" or tok.startswith("--basetemp=") for tok in tokens)


def _has_cache_dir_option(tokens: Sequence[str]) -> bool:
    for idx, tok in enumerate(tokens):
        if tok in ("-o", "--override-ini") and idx + 1 < len(tokens):
            if tokens[idx + 1].lstrip().startswith("cache_dir="):
                return True
        if tok.startswith("-o") and len(tok) > 2 and tok[2:].lstrip().startswith("cache_dir="):
            return True
        if tok.startswith("--override-ini="):
            if tok[len("--override-ini=") :].lstrip().startswith("cache_dir="):
                return True
        if tok == "-p" and idx + 1 < len(tokens) and tokens[idx + 1] == "no:cacheprovider":
            return True
        if tok == "-pno:cacheprovider":
            return True
    return False


def _strip_token_subsequence(tokens: list[str], sub: list[str]) -> list[str]:
    if not sub or len(sub) > len(tokens):
        return list(tokens)
    out: list[str] = []
    idx = 0
    sub_len = len(sub)
    while idx < len(tokens):
        if tokens[idx : idx + sub_len] == sub:
            idx += sub_len
        else:
            out.append(tokens[idx])
            idx += 1
    return out


def _apply_pytest_addopts(
    out: dict[str, str],
    *,
    basetemp_dir: Path,
    cache_dir: Path,
    command: str | Sequence[str] | None = None,
) -> None:
    existing_raw = _get_env(out, "PYTEST_ADDOPTS") or ""
    inherited_raw = _get_env(out, BATON_PYTEST_ADDOPTS_MARKER) or ""

    inherited_tokens = _tokenize_addopts(inherited_raw)
    if inherited_tokens:
        existing_tokens = _tokenize_addopts(existing_raw)
        user_tokens = _strip_token_subsequence(existing_tokens, inherited_tokens)
        user_addopts = shlex.join(user_tokens) if user_tokens else ""
    else:
        user_tokens = _tokenize_addopts(existing_raw)
        user_addopts = existing_raw.strip()

    cmd_tokens = _tokenize_command(command)
    injected_tokens: list[str] = []
    if not _has_basetemp_option(user_tokens) and not _has_basetemp_option(cmd_tokens):
        injected_tokens.append(f"--basetemp={basetemp_dir.as_posix()}")
    if not _has_cache_dir_option(user_tokens) and not _has_cache_dir_option(cmd_tokens):
        injected_tokens.extend(["-o", f"cache_dir={cache_dir.as_posix()}"])

    if injected_tokens:
        injected_str = shlex.join(injected_tokens)
        _set_env(out, BATON_PYTEST_ADDOPTS_MARKER, injected_str)
        combined = f"{injected_str} {user_addopts}".strip() if user_addopts else injected_str
        _set_env(out, "PYTEST_ADDOPTS", combined)
    else:
        _pop_env(out, BATON_PYTEST_ADDOPTS_MARKER)
        if user_addopts:
            _set_env(out, "PYTEST_ADDOPTS", user_addopts)
        else:
            _pop_env(out, "PYTEST_ADDOPTS")


def apply_checkout_pythonpath(
    checkout_path: str | Path,
    base_env: Mapping[str, str] | None = None,
) -> dict[str, str]:
    """Return a copy of `base_env` with checkout `src` (if present) and root prepended to `PYTHONPATH`."""
    out = dict(os.environ if base_env is None else base_env)
    checkout_root = Path(checkout_path).resolve()
    src_dir = checkout_root / "src"

    injected: list[str] = []
    if src_dir.is_dir():
        injected.append(str(src_dir))
    injected.append(str(checkout_root))

    inherited_raw = _get_env(out, BATON_PYTHONPATH_MARKER) or ""
    inherited_norm = {_norm_path(p) for p in inherited_raw.split(os.pathsep) if p}
    seen = {_norm_path(p) for p in injected}

    existing_raw = _get_env(out, "PYTHONPATH") or ""
    preserved: list[str] = []
    for entry in existing_raw.split(os.pathsep):
        if not entry:
            continue
        norm = _norm_path(entry)
        if norm in inherited_norm or norm in seen:
            continue
        seen.add(norm)
        preserved.append(entry)

    _set_env(out, "PYTHONPATH", os.pathsep.join(injected + preserved))
    _set_env(out, BATON_PYTHONPATH_MARKER, os.pathsep.join(injected))
    return out


def apply_worker_python_env(
    checkout_path: str | Path,
    base_env: Mapping[str, str] | None = None,
) -> dict[str, str]:
    """Build per-checkout Python env for workers without creating files or outside temp dirs."""
    checkout_root = Path(checkout_path).resolve()
    out = apply_checkout_pythonpath(checkout_root, base_env)
    _apply_pytest_addopts(
        out,
        basetemp_dir=checkout_root / ".pytest_tmp",
        cache_dir=checkout_root / ".pytest_cache",
    )
    return out


@contextmanager
def verification_python_env(
    checkout_path: str | Path,
    *,
    command: str | Sequence[str] | None = None,
    base_env: Mapping[str, str] | None = None,
    temp_parent: str | Path | None = None,
) -> Iterator[dict[str, str]]:
    """Yield an isolated verification env with a private, auto-cleaned temporary directory."""
    out = apply_checkout_pythonpath(checkout_path, base_env)
    parent_arg = str(Path(temp_parent).resolve()) if temp_parent is not None else None
    with tempfile.TemporaryDirectory(
        prefix="baton-verify-",
        dir=parent_arg,
        ignore_cleanup_errors=True,
    ) as tmp_root_str:
        tmp_root = Path(tmp_root_str)
        tmp_dir = tmp_root / "tmp"
        tmp_dir.mkdir(parents=True, exist_ok=True)
        for var in ("TEMP", "TMP", "TMPDIR"):
            _set_env(out, var, str(tmp_dir))
        _apply_pytest_addopts(
            out,
            basetemp_dir=tmp_root / "pytest-basetemp",
            cache_dir=tmp_root / "pytest-cache",
            command=command,
        )
        yield out
