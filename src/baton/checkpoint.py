"""Read-only preflight for automatic Root handoffs, under the buffer and run locks."""
from __future__ import annotations

import stat
import time
from pathlib import Path
from typing import Callable

from baton.worktree.git_manager import GitWorktreeError


class _Unsafe(Exception):
    pass


def _snapshot(rt, rid, root):
    git = rt.worktrees
    checkout = git.buffer_dir(rid, "root")
    if not root.worktree_path or checkout.resolve() != Path(root.worktree_path).resolve():
        raise _Unsafe
    git._assert_worktree_identity(checkout, root.buffer_branch)
    metadata = Path(git._run_git(["rev-parse", "--absolute-git-dir"], cwd=checkout).stdout.strip())
    if any((metadata / name).exists() for name in (
        "index.lock", "MERGE_HEAD", "CHERRY_PICK_HEAD", "REVERT_HEAD", "REBASE_HEAD",
        "rebase-apply", "rebase-merge", "sequencer", "BISECT_START",
    )):
        raise _Unsafe
    # v2 includes HEAD and staged object IDs. Disabling rename detection keeps
    # exactly one NUL-delimited path per entry, even for staged renames.
    status = git._run_git([
        "--no-optional-locks", "status", "--porcelain=v2", "-z", "--branch",
        "--no-renames", "--untracked-files=all", "--ignore-submodules=none",
    ], cwd=checkout).stdout
    files = []
    for line in status.split("\0"):
        if not line or line.startswith("# "):
            continue
        xy = ""
        if line.startswith("? "):
            name = line[2:]
        elif line.startswith("1 "):
            fields = line.split(" ", 8)
            xy, sub, name = fields[1], fields[2], fields[-1]
            # git add -A would discard intermediate staged content or stage a gitlink.
            if sub != "N..." or "." not in xy:
                raise _Unsafe
        else:  # unmerged or unknown record
            raise _Unsafe
        if "\ufffd" in name or "\n" in name:
            raise _Unsafe
        try:
            info = (checkout / name).lstat()
        except FileNotFoundError:
            if "D" not in xy:
                raise _Unsafe
            files.append(None)
        else:
            if not (stat.S_ISREG(info.st_mode) or stat.S_ISLNK(info.st_mode)):
                raise _Unsafe
            files.append((info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns))
    return status, files


def preflight(rt, rid, root, available: Callable[[], None],
              confirmed: Callable[[bool], bool] | None) -> str | None:
    """Return a hold reason. Only the regular swap path may create a savepoint."""
    try:
        before = _snapshot(rt, rid, root)
        available()
        dirty = bool(before[1])
        if dirty and confirmed is None:
            return "dirty_buffer"
        if confirmed is not None:
            time.sleep(0.5)
            if not confirmed(dirty):
                return "writer_unconfirmed"
        if before != _snapshot(rt, rid, root):
            return "buffer_changed"
    except (_Unsafe, OSError, GitWorktreeError):
        return "unsafe_buffer"
    if rt.store.pending_merges(rid) or any(rt.has_worker(rid, n) for n in rt.store.list_nodes(rid)):
        return "busy"
    return None
