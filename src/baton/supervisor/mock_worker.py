"""Deterministic zero-token Mock worker executed in an isolated node Worktree.

Supports JSON-encoded prompts describing synthetic agent behaviors for testing:
- `mode="commit"`: write a file & commit it to the current worktree branch
- `mode="fail"`: exit non-zero without committing
- `mode="sleep_with_child"`: spawn a long-lived grandchild process, record both PIDs to a
  file, and sleep until terminated (proves Windows Job Object kills grandchildren cleanly)
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from pathlib import Path


def _git(cwd: Path, *args: str) -> None:
    proc = subprocess.run(
        ["git", *args],
        cwd=str(cwd),
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
    )
    if proc.returncode != 0:
        raise RuntimeError(f"git {' '.join(args)} failed: {proc.stderr or proc.stdout}")


def main() -> int:
    raw = sys.stdin.read().strip()
    spec = json.loads(raw) if raw else {"mode": "noop"}
    mode = spec.get("mode", "noop")
    cwd = Path.cwd()

    if mode == "noop":
        print(json.dumps({"mock": "noop", "node_id": os.environ.get("BATON_NODE_ID")}))
        return 0

    if mode == "fail":
        print(spec.get("message", "mock simulated failure"), file=sys.stderr)
        return int(spec.get("exit_code", 1))

    if mode == "write_only":
        rel_path = spec["file"]
        content = spec.get("content", "mock-uncommitted\n")
        target = cwd / rel_path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")
        print(
            json.dumps(
                {
                    "mock": "written_without_commit",
                    "file": rel_path,
                    "node_id": os.environ.get("BATON_NODE_ID"),
                }
            )
        )
        return 0

    if mode == "commit":
        rel_path = spec["file"]
        content = spec.get("content", "mock-ok\n")
        message = spec.get("commit_message", f"mock commit by {os.environ.get('BATON_NODE_ID')}")
        target = cwd / rel_path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")
        _git(cwd, "add", rel_path)
        _git(cwd, "commit", "-m", message)
        print(
            json.dumps(
                {
                    "mock": "committed",
                    "file": rel_path,
                    "node_id": os.environ.get("BATON_NODE_ID"),
                }
            )
        )
        return 0

    if mode == "sleep_with_child":
        pid_file = Path(spec["pid_file"])
        duration = float(spec.get("duration_s", 30.0))
        child = subprocess.Popen(
            [sys.executable, "-c", f"import time; time.sleep({duration})"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        pid_file.parent.mkdir(parents=True, exist_ok=True)
        pid_file.write_text(
            json.dumps({"parent_pid": os.getpid(), "grandchild_pid": child.pid}),
            encoding="utf-8",
        )
        print(json.dumps({"parent_pid": os.getpid(), "grandchild_pid": child.pid}), flush=True)
        time.sleep(duration)
        return 0

    print(f"Unknown mock mode: {mode!r}", file=sys.stderr)
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
