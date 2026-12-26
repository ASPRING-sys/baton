"""Real CLI worker lifecycle regressions across fresh processes and real Git worktrees."""

from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import time
from pathlib import Path

import pytest


from tests.test_e2e_hardening import _Run, _cli, _git, isolated_environment  # noqa: F401


def _cli_argv(repo: Path, command: str, *args: str) -> list[str]:
    return [sys.executable, "-m", "agenttree.cli", command, "--repo", str(repo), *args]


def _run_cli(repo: Path, command: str, *args: str, timeout: float = 60.0) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        _cli_argv(repo, command, *args),
        cwd=repo, env=os.environ.copy(), capture_output=True, text=True,
        encoding="utf-8", timeout=timeout,
    )


def _node(run: _Run, node_id: str) -> dict:
    return next(n for n in run.command("tree", "--json")["nodes"] if n["node_id"] == node_id)


def _wait_for(predicate, timeout: float, message: str):
    deadline = time.monotonic() + timeout
    while True:
        value = predicate()
        if value:
            return value
        if time.monotonic() >= deadline:
            raise AssertionError(message)
        time.sleep(0.05)


def _read_pids(pid_file: Path) -> tuple[int, int] | None:
    try:
        data = json.loads(pid_file.read_text(encoding="utf-8"))
        return int(data["parent_pid"]), int(data["grandchild_pid"])
    except (OSError, ValueError, KeyError, TypeError):
        return None


def _process_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    if sys.platform.startswith("linux"):
        try:
            stat = Path(f"/proc/{pid}/stat").read_text(encoding="utf-8")
        except FileNotFoundError:
            return False
        except OSError:
            pass
        else:
            # Zombies still answer kill(pid, 0) on Linux; treat them as already stopped.
            try:
                state = stat.rsplit(")", 1)[1].strip().split()[0]
            except (IndexError, ValueError):
                state = ""
            if state == "Z":
                return False
    if sys.platform == "win32":
        from agenttree.supervisor import is_pid_alive

        return is_pid_alive(pid)
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False
    return True


def _terminate_pid(pid: int) -> None:
    if not _process_alive(pid):
        return
    try:
        if sys.platform == "win32":
            subprocess.run(
                ["taskkill", "/F", "/T", "/PID", str(pid)],
                capture_output=True, timeout=10, check=False,
            )
        else:
            os.kill(pid, signal.SIGKILL)
    except (OSError, subprocess.SubprocessError):
        pass


def _reap_spawn_jobs(spawn: subprocess.Popen[str], pid_file: Path, spawn_done: bool) -> None:
    if spawn_done:
        return
    pids = _read_pids(pid_file)
    if pids is not None:
        for pid in pids:
            _terminate_pid(pid)
    if not spawn_done:
        if spawn.poll() is None:
            try:
                spawn.kill()
            except OSError:
                pass
        try:
            spawn.communicate(timeout=5)
        except (subprocess.TimeoutExpired, ValueError):
            try:
                spawn.kill()
            except OSError:
                pass


def test_cli_live_process_resume_guards_merge_and_kill_reaps_process_tree(tmp_path: Path) -> None:
    run = _Run(tmp_path)
    pid_file = tmp_path / "worker_pids.json"
    prompt = json.dumps({"mode": "sleep_with_child", "pid_file": str(pid_file), "duration_s": 60.0})
    spawn = subprocess.Popen(
        _cli_argv(
            run.repo, "spawn", "--run-id", run.rid, "--node-id", "n-live",
            "--model", "mock", "--role", "leaf", "--title", "n-live",
            "--goal", "Sleep with a grandchild", "--allow", "out.txt",
            "--prompt", prompt, "--timeout", "60",
        ),
        cwd=run.repo, env=os.environ.copy(), stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        text=True, encoding="utf-8",
    )
    spawn_done = False
    try:
        pids = _wait_for(
            lambda: _read_pids(pid_file), 15.0,
            "Mock worker did not record parent and grandchild PIDs in time",
        )
        parent_pid, grandchild_pid = pids
        _wait_for(
            lambda: _process_alive(parent_pid) and _process_alive(grandchild_pid), 5.0,
            "Mock worker/grandchild exited before the test could inspect them",
        )

        def running_live_node() -> dict | None:
            node = _node(run, "n-live")
            if node["status"] == "RUNNING" and node["live_process"] is True:
                return node
            return None

        node = _wait_for(
            running_live_node, 10.0,
            "Fresh CLI tree --json did not report RUNNING with live_process true",
        )
        assert node["live_process"] is True

        # Resume without --run-id must resolve the active session and skip the live worker.
        resumed = json.loads(_cli(run.repo, "resume"))
        assert resumed["run_id"] == run.rid
        assert "n-live" not in resumed["recovered_nodes"]
        node = _node(run, "n-live")
        assert node["status"] == "RUNNING" and node["live_process"] is True

        # Merging before the worker finishes must fail without touching the merge buffer.
        buffer_head = _git(run.buffer, "rev-parse", "HEAD")
        merge_proc = _run_cli(
            run.repo, "merge", "--run-id", run.rid, "--child", "n-live", timeout=30.0,
        )
        assert merge_proc.returncode != 0, (merge_proc.stdout, merge_proc.stderr)
        assert _git(run.buffer, "rev-parse", "HEAD") == buffer_head
        assert not _git(run.buffer, "status", "--porcelain")
        assert _node(run, "n-live")["status"] == "RUNNING"

        # KILL must terminate both the worker and its grandchild within 6 seconds.
        kill_started = time.monotonic()
        pruned = run.command(
            "prune", "--node", "n-live", "--action", "KILL", "--reason", "kill live worker",
        )
        assert "n-live" in pruned["affected_bottom_up"]
        kill_deadline = kill_started + 6.0
        while (
            _process_alive(parent_pid) or _process_alive(grandchild_pid)
        ) and time.monotonic() < kill_deadline:
            time.sleep(0.05)
        assert not _process_alive(parent_pid), f"Worker PID {parent_pid} survived KILL"
        assert not _process_alive(grandchild_pid), f"Grandchild PID {grandchild_pid} survived KILL"

        # The concurrent spawn CLI must observe the cancelled worker and exit.
        try:
            stdout, stderr = spawn.communicate(timeout=10.0)
        except subprocess.TimeoutExpired:
            pytest.fail("Spawn CLI did not exit within 10s after its worker was KILLed")
        spawn_done = True
        assert spawn.returncode != 0, (stdout, stderr)

        from agenttree.store import SQLiteTreeStore

        store = SQLiteTreeStore(run.repo / ".agenttree" / "state.db")
        records = store.list_telemetry(run.rid)
        cancelled = [
            r for r in records if r.node_id == "n-live" and r.outcome == "CANCELLED"
        ]
        assert len(cancelled) == 1, [(r.node_id, r.outcome) for r in records]
    finally:
        _reap_spawn_jobs(spawn, pid_file, spawn_done)


def test_cli_resume_preserves_ready_to_merge_head_and_output_until_merge(tmp_path: Path) -> None:
    run = _Run(tmp_path)
    content = "def greeting():\n    return 'hello'\n"
    work = run.spawn("n-out", "pkg/output.py", content)
    work_head = _git(work, "rev-parse", "HEAD")
    buffer_head = _git(run.buffer, "rev-parse", "HEAD")
    assert _git(work, "show", "HEAD:pkg/output.py") == content.strip()
    assert not _git(work, "status", "--porcelain")
    assert _node(run, "n-out")["status"] == "READY_TO_MERGE"

    # A fresh CLI resume must neither reset the ready worktree nor drop its committed output.
    resumed = json.loads(_cli(run.repo, "resume", "--run-id", run.rid))
    assert "n-out" not in resumed["recovered_nodes"]
    assert _node(run, "n-out")["status"] == "READY_TO_MERGE"
    assert _git(work, "rev-parse", "HEAD") == work_head
    assert _git(work, "show", "HEAD:pkg/output.py") == content.strip()
    assert (work / "pkg/output.py").read_text(encoding="utf-8") == content
    assert _git(run.buffer, "rev-parse", "HEAD") == buffer_head
    assert not (run.buffer / "pkg/output.py").exists()

    merged = run.command("merge", "--child", "n-out")
    assert merged["status"] == "MERGED"
    assert merged["merge_commit"] == _git(run.buffer, "rev-parse", "HEAD")
    assert _git(run.buffer, "show", "HEAD:pkg/output.py") == content.strip()
    assert (run.buffer / "pkg/output.py").read_text(encoding="utf-8") == content
    assert _node(run, "n-out")["status"] == "COMPLETED"
