"""Read and atomically persist the active run shared by all Baton entry points."""

from __future__ import annotations

import json
import os
from pathlib import Path

from baton.models import SessionHandshake

BATON_DIR_NAME = ".baton"
ACTIVE_SESSION_FILENAME = "active_session.json"


def handshake_path(repo_root: str | Path) -> Path:
    return Path(repo_root).resolve() / BATON_DIR_NAME / ACTIVE_SESSION_FILENAME


def ensure_git_exclude(repo_root: str | Path, entry: str = ".baton/") -> bool:
    """Ensure `.baton/` is ignored via `.git/info/exclude` without touching tracked files.

    Returns True if `.git/info/exclude` was updated or already contained the entry,
    False if `repo_root` does not have a standard `.git` directory.
    """
    git_dir = Path(repo_root).resolve() / ".git"
    if not git_dir.is_dir():
        return False

    info_dir = git_dir / "info"
    info_dir.mkdir(parents=True, exist_ok=True)
    exclude_file = info_dir / "exclude"

    existing_lines: list[str] = []
    if exclude_file.exists():
        existing_lines = exclude_file.read_text(encoding="utf-8").splitlines()

    normalized_entry = entry.strip()
    if any(line.strip() == normalized_entry for line in existing_lines):
        return True

    prefix = "\n" if existing_lines and existing_lines[-1] != "" else ""
    with exclude_file.open("a", encoding="utf-8", newline="\n") as fh:
        fh.write(f"{prefix}{normalized_entry}\n")
    return True


def write_active_session(repo_root: str | Path, handshake: SessionHandshake) -> Path:
    """Atomically write `.baton/active_session.json` and guard `.git/info/exclude`."""
    root = Path(repo_root).resolve()
    ensure_git_exclude(root)

    target = handshake_path(root)
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = target.with_suffix(".json.tmp")
    tmp_path.write_text(
        handshake.model_dump_json(indent=2) + "\n",
        encoding="utf-8",
    )
    os.replace(tmp_path, target)
    return target


def load_active_session(repo_root: str | Path) -> SessionHandshake | None:
    """Load and validate `.baton/active_session.json` if present."""
    target = handshake_path(repo_root)
    if not target.is_file():
        return None
    raw = json.loads(target.read_text(encoding="utf-8"))
    if isinstance(raw, dict):
        # v0.18 and earlier persisted an unused endpoint. Keep all other validation.
        raw.pop("runtime_url", None)
    return SessionHandshake.model_validate(raw)


def clear_active_session(repo_root: str | Path) -> bool:
    """Remove `.baton/active_session.json` if present."""
    target = handshake_path(repo_root)
    if not target.is_file():
        return False
    target.unlink()
    return True
