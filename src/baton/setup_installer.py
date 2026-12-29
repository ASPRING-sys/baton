"""Install the packaged `baton-root` skill into local agent harness skill roots.

The packaged content is fully self-contained and contains zero machine-specific
paths so it can be installed on any user's machine via `baton setup`.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import tempfile
from collections.abc import Sequence
from pathlib import Path

from baton import __version__
from baton.registry import config_path, default_target

PACKAGED_ROOT_SKILL_MD = (
    Path(__file__).with_name("skills").joinpath("baton-root", "SKILL.md")
    .read_text(encoding="utf-8")
    .replace("{heavy_target}", default_target("heavy"))
)

_HARNESS_SUBDIRS: tuple[str, ...] = (".agents", ".claude", ".codex")


def discover_harness_skill_roots(home: Path | None = None) -> list[Path]:
    """Return skill directories for every local harness whose parent dir exists."""
    h = home if home is not None else Path.home()
    roots = [h / subdir / "skills" for subdir in _HARNESS_SUBDIRS if (h / subdir).is_dir()]
    if (h / ".gemini").is_dir():
        roots.append(h / ".gemini" / "config" / "skills")
    return roots or [h / ".agents" / "skills"]


def _atomic_write_text(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=".skill-", suffix=".tmp", dir=str(path.parent))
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


# SHA-256 of shipped pre-marker templates, normalized for BOM/CRLF.
_LEGACY = {
    "af242ba5516afd0fc2b7dbf842b6e90aebf53a582fd4e4a0bc72fae51cb67e6f",
    "d98cc7f2a44dd584a02a2c2b2a79f241c655947f84156fb000588d9b822a9d86",
}
_PRE_MARKER = {
    "cae59d32601a963c3d3610fb5389c2ad66407e3012f7492bd11babb00be390fe",
    "5acc108f733cf45a9ede196092e742b9cde62afc2fd4577e2d9c4a52b3267c83",
    "a3b7c79059aa1488fb1ff1cac620c8eb79764f07333201b30547aa07b08c40cf",
    "23782d98cf336994e0198fc1700ddf46f268c684a51303af53623cd4dac0c7a6",
    "c53551dd572ecfa1438caf69d825770e5e3748b8bccff191d39caa598459bf86",
    "0d612d415cfce3458573e0014f77e4b8395c163909c4f2848a81577b478f5acc",
    "8675a99ac902ed0a0ab0d0d422e1004e748f08af2f4628cebc825febb5abf913",
    "15a7f74469166e650449b4b6119b3ac2cac1f213e5d53956c0c3541063a310d0",
    "8f3a5373a39cfe990563280c4ec475efb60d454548c0ecc05b46bc8e0eb57f5e",
}


def _digest(text: str) -> str:
    return hashlib.sha256(text.strip().encode("utf-8")).hexdigest()


def _render() -> str:
    body = PACKAGED_ROOT_SKILL_MD.rstrip()
    return f"{body}\n\n<!-- baton-root {__version__} {_digest(body)} -->\n"


def _managed(text: str) -> bool:
    body, _, footer = text.rstrip().rpartition("\n")
    marker = re.fullmatch(r"<!-- baton-root (\d+\.\d+\.\d+) ([a-f0-9]{64}) -->", footer)
    if not marker:
        return _digest(text) in _PRE_MARKER or text.strip() == PACKAGED_ROOT_SKILL_MD.strip()
    current = tuple(map(int, __version__.split(".")))
    installed = tuple(map(int, marker[1].split(".")))
    return installed <= current and marker[2] == _digest(body)


def _read_skill(path: Path) -> str | None:
    for item in (path, path.parent, path.parent.parent):
        if item.is_symlink() or item.is_junction():
            raise ValueError(f"linked skill path: {item}")
    if not path.exists():
        return None
    return path.read_text(encoding="utf-8-sig")


def _sync_one(root: Path, install: bool, report: dict) -> None:
    dest = root / "baton-root" / "SKILL.md"
    legacy = root / "agent-tree-root" / "SKILL.md"
    old = _read_skill(legacy)
    existing = _read_skill(dest)
    if existing is None and old is None and not install:
        return
    if existing is not None and not _managed(existing):
        report["skipped"].append(str(dest))
        return
    if old is not None and _digest(old) not in _LEGACY:
        report["skipped"].append(str(legacy))
        if existing is None:
            return
        old = None
    rendered = _render()
    if existing != rendered:
        _atomic_write_text(dest, rendered)
        report["updated"].append(str(dest))
    report["installed"].append(str(dest))
    if old is not None:
        # Disable only a known legacy entry point. Retain all sibling files.
        backup = legacy.with_name("SKILL.md.baton-backup")
        if backup.exists() or backup.is_symlink() or _read_skill(legacy) != old:
            report["skipped"].append(str(legacy))
            return
        legacy.rename(backup)
        report["backups"].append(str(backup))


def sync_root_skills(*, install: bool = False, skill_dirs: Sequence[Path] | None = None,
                     home: Path | None = None) -> dict[str, list[str]]:
    """Refresh installed skills, visiting custom destinations remembered by setup."""
    report = {k: [] for k in ("installed", "updated", "backups", "skipped", "errors")}
    index = (home / ".baton" if home else config_path().parent) / "skill-roots.json"
    remembered: set[Path] = set()
    try:
        if index.exists():
            data = json.loads(index.read_text(encoding="utf-8"))
            if not isinstance(data, list) or not all(isinstance(p, str) and Path(p).is_absolute() for p in data):
                raise ValueError("invalid skill directory list")
            remembered = {Path(p) for p in data}
    except (ValueError, OSError) as exc:
        report["errors"].append(f"{index}: {exc}")
    roots = list(skill_dirs or discover_harness_skill_roots(home))
    if not install:
        roots.extend(sorted(remembered))
    for root in dict.fromkeys(roots):
        try:
            _sync_one(root, install, report)
        except (OSError, ValueError) as exc:
            report["errors"].append(f"{root}: {exc}")
    if install and skill_dirs and not report["errors"]:
        updated = remembered | {Path(p).absolute().parent.parent for p in report["installed"]}
        if updated != remembered:
            try:
                _atomic_write_text(index, json.dumps(sorted(map(str, updated)), indent=2) + "\n")
            except OSError as exc:
                report["errors"].append(f"{index}: {exc}")
    return report


def install_root_skill(*, skill_dirs: Sequence[Path] | None = None,
                       home: Path | None = None) -> list[str]:
    report = sync_root_skills(install=True, skill_dirs=skill_dirs, home=home)
    if report["errors"]:
        raise OSError("; ".join(report["errors"]))
    return report["installed"]
