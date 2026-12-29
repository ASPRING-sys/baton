"""Regression tests for controllable cancellation of local Root execution."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import subprocess
import sys
import threading
import time

import pytest

from baton.commander import CommanderSession
from baton.models import AgentNode, ModelKind, NodeContract, NodeRole, NodeStatus, WriteMode
from baton.store import InvariantViolationError
from baton.supervisor import PreparedInvocation, TreeRuntime, adapters
from baton.supervisor.job_windows import ManagedProcessTree, is_pid_alive
from tests.test_commander import _git, _init_repo


def _program(source: str) -> PreparedInvocation:
    return PreparedInvocation(
        cmd=[sys.executable, "-c", source],
        env=dict(os.environ),
        stdin_text="test",
    )


def _wait_for_path(path: Path, *, timeout_s: float = 10.0) -> None:
    deadline = time.monotonic() + timeout_s
    while not path.exists() and time.monotonic() < deadline:
        time.sleep(0.02)
    assert path.exists(), f"Timed out waiting for {path}"


def test_none_cancel_event_preserves_original_behavior(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path)
    rt = TreeRuntime(repo)
    rid = rt.init_run(goal="compat", root_agent=ModelKind.CODEX).run_id
    root = rt.store.get_node(rid, "root")
    assert root is not None
    buf = Path(root.worktree_path)

    res1 = rt.execute_commander(
        root,
        _program("from pathlib import Path\nPath('ok1.txt').write_text('one\\n')\nprint('ok1')"),
        10,
    )
    assert res1.exit_code == 0 and not res1.cancelled and not res1.timed_out
    assert res1.stdout_tail.strip() == "ok1"
    assert _git(buf, "status", "--porcelain") == ""
    assert _git(buf, "show", "HEAD:ok1.txt") == "one"

    res2 = rt.execute_commander(
        root,
        _program("from pathlib import Path\nPath('ok2.txt').write_text('two\\n')\nprint('ok2')"),
        10,
        cancel_event=None,
    )
    assert res2.exit_code == 0 and not res2.cancelled and not res2.timed_out
    assert res2.stdout_tail.strip() == "ok2"
    assert _git(buf, "show", "HEAD:ok2.txt") == "two"
    assert not (repo / "ok1.txt").exists() and not (repo / "ok2.txt").exists()


def test_pre_set_cancel_event_skips_launch_and_allows_next_round(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path)
    rt = TreeRuntime(repo)
    rid = rt.init_run(goal="pre-cancel", root_agent=ModelKind.CODEX).run_id
    root = rt.store.get_node(rid, "root")
    assert root is not None
    buf = Path(root.worktree_path)
    head_before = _git(buf, "rev-parse", "HEAD")

    cancel_event = threading.Event()
    cancel_event.set()
    res = rt.execute_commander(
        root,
        _program("from pathlib import Path\nPath('launched.txt').write_text('nope\\n')"),
        10,
        cancel_event=cancel_event,
    )
    assert res.cancelled is True
    assert res.exit_code != 0
    assert res.timed_out is False
    assert "cancel" in res.stderr_tail.lower()
    assert not (buf / "launched.txt").exists()
    assert _git(buf, "rev-parse", "HEAD") == head_before
    assert not rt.has_worker(rid, "root")
    current = rt.store.get_node(rid, "root")
    assert current is not None and current.status == NodeStatus.RUNNING

    # Next round runs cleanly with a fresh (unset) cancel_event.
    next_res = rt.execute_commander(
        root,
        _program("print('after-pre-cancel')"),
        10,
        cancel_event=threading.Event(),
    )
    assert next_res.exit_code == 0 and not next_res.cancelled
    assert next_res.stdout_tail.strip() == "after-pre-cancel"


def test_in_flight_cancel_terminates_tree_and_descendants_only(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path)
    rt = TreeRuntime(repo)
    rid = rt.init_run(goal="in-flight-cancel", root_agent=ModelKind.CODEX).run_id
    root = rt.store.get_node(rid, "root")
    assert root is not None
    buf = Path(root.worktree_path)

    # Create a live sibling worker in the same TreeRuntime and an independent bystander process.
    child_contract = NodeContract(
        title="Sibling",
        goal="Must remain untouched",
        allowed_paths=["src/**"],
        write_mode=WriteMode.WORKTREE_WRITE,
    )
    sibling_node = AgentNode(
        node_id="n-sib",
        run_id=rid,
        parent_id="root",
        depth=1,
        role=NodeRole.LEAF,
        model=ModelKind.CODEX,
        status=NodeStatus.PENDING,
        contract=child_contract,
    )
    rt.store.add_child_node(sibling_node)
    rt.store.transition_node(rid, "n-sib", NodeStatus.RUNNING, reason="test_sibling_active")
    sib_tree = ManagedProcessTree(
        [sys.executable, "-c", "import time; time.sleep(30)"],
        cwd=repo,
    )
    rt._track_worker(rid, "n-sib", sib_tree, "")
    bystander = subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(30)"],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )

    pid_file = buf.parent / "pids.json"
    ready_file = buf.parent / "ready"
    source = (
        "import json, os, subprocess, sys, time\n"
        "from pathlib import Path\n"
        "grand = subprocess.Popen(\n"
        "    [sys.executable, '-c', 'import time; time.sleep(30)'],\n"
        "    stdout=subprocess.DEVNULL,\n"
        "    stderr=subprocess.DEVNULL,\n"
        ")\n"
        "Path('../pids.json').write_text(json.dumps({'root': os.getpid(), 'grand': grand.pid}))\n"
        "Path('../ready').touch()\n"
        "time.sleep(30)\n"
    )
    cancel_event = threading.Event()

    try:
        started = time.monotonic()
        with ThreadPoolExecutor(1) as pool:
            fut = pool.submit(
                rt.execute_commander,
                root,
                _program(source),
                30,
                cancel_event=cancel_event,
            )
            _wait_for_path(ready_file)
            pids = json.loads(pid_file.read_text(encoding="utf-8"))
            assert is_pid_alive(pids["root"])
            assert is_pid_alive(pids["grand"])
            assert rt.has_worker(rid, "root")

            cancel_event.set()
            res = fut.result(timeout=10)
        elapsed = time.monotonic() - started

        assert elapsed < 10.0
        assert res.cancelled is True
        assert res.exit_code != 0
        assert res.timed_out is False
        assert "cancel" in res.stderr_tail.lower()
        assert not rt.has_worker(rid, "root")

        # Root process and its descendant must both be terminated.
        deadline = time.monotonic() + 2.0
        while (is_pid_alive(pids["root"]) or is_pid_alive(pids["grand"])) and time.monotonic() < deadline:
            time.sleep(0.02)
        assert not is_pid_alive(pids["root"])
        assert not is_pid_alive(pids["grand"])

        # Unrelated bystander, sibling worker, root node status, and sibling node must be untouched.
        assert bystander.poll() is None
        assert sib_tree.is_running() and is_pid_alive(sib_tree.pid)
        assert rt.has_worker(rid, "n-sib")
        assert rt.store.get_node(rid, "root").status == NodeStatus.RUNNING
        sib_after = rt.store.get_node(rid, sibling_node.node_id)
        assert sib_after is not None and sib_after.status == NodeStatus.RUNNING

        # Next round succeeds immediately after clean teardown.
        next_res = rt.execute_commander(root, _program("print('round-2-ok')"), 10)
        assert next_res.exit_code == 0 and not next_res.cancelled
        assert next_res.stdout_tail.strip() == "round-2-ok"
    finally:
        if sib_tree.is_running():
            sib_tree.terminate_tree()
        sib_tree.close()
        rt._forget_worker(rid, "n-sib", sib_tree)
        if bystander.poll() is None:
            bystander.kill()
            bystander.wait(timeout=5)


def test_cancel_with_dirty_wip_checkpoints_in_root_buffer_and_allows_next_round(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path)
    rt = TreeRuntime(repo)
    rid = rt.init_run(goal="wip-checkpoint", root_agent=ModelKind.CODEX).run_id
    root = rt.store.get_node(rid, "root")
    assert root is not None
    buf = Path(root.worktree_path)
    base_head = _git(repo, "rev-parse", "HEAD")
    buf_head_before = _git(buf, "rev-parse", "HEAD")

    written_marker = buf.parent / "written"
    source = (
        "from pathlib import Path\n"
        "import time\n"
        "Path('wip.txt').write_text('partial work\\n', encoding='utf-8')\n"
        "Path('../written').touch()\n"
        "time.sleep(30)\n"
    )
    cancel_event = threading.Event()
    with ThreadPoolExecutor(1) as pool:
        fut = pool.submit(
            rt.execute_commander,
            root,
            _program(source),
            30,
            cancel_event=cancel_event,
        )
        _wait_for_path(written_marker)
        cancel_event.set()
        res = fut.result(timeout=10)

    assert res.cancelled is True
    assert res.exit_code != 0
    assert res.timed_out is False
    assert "checkpoint" in res.stderr_tail.lower()
    assert not rt.has_worker(rid, "root")

    # WIP is saved as a commit on the root buffer branch and never merged into base.
    assert _git(buf, "status", "--porcelain") == ""
    buf_head_after = _git(buf, "rev-parse", "HEAD")
    assert buf_head_after != buf_head_before
    assert buf_head_after[:10] in res.stderr_tail
    assert _git(buf, "show", "HEAD:wip.txt") == "partial work"
    assert _git(repo, "rev-parse", "HEAD") == base_head
    assert not (repo / "wip.txt").exists()

    # Next round starts cleanly and observes the checkpointed WIP in root buffer.
    next_res = rt.execute_commander(
        root,
        _program(
            "from pathlib import Path\n"
            "prev = Path('wip.txt').read_text(encoding='utf-8').strip()\n"
            "Path('wip.txt').write_text(prev + ' + next\\n', encoding='utf-8')\n"
            "print(prev)\n"
        ),
        10,
    )
    assert next_res.exit_code == 0 and not next_res.cancelled
    assert next_res.stdout_tail.strip() == "partial work"
    assert _git(buf, "show", "HEAD:wip.txt") == "partial work + next"
    assert _git(repo, "rev-parse", "HEAD") == base_head


def test_next_round_blocked_until_cancelled_process_tree_exits(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _init_repo(tmp_path)
    rt = TreeRuntime(repo)
    rid = rt.init_run(goal="wait-exit", root_agent=ModelKind.CODEX).run_id
    root = rt.store.get_node(rid, "root")
    assert root is not None
    buf = Path(root.worktree_path)

    entered_teardown = threading.Event()
    release_teardown = threading.Event()
    orig_ensure = TreeRuntime._ensure_process_tree_exited

    def _gated_ensure(tree, *, exit_code: int = 130, wait_s: float = 5.0) -> bool:
        entered_teardown.set()
        release_teardown.wait(timeout=5.0)
        return orig_ensure(tree, exit_code=exit_code, wait_s=wait_s)

    monkeypatch.setattr(TreeRuntime, "_ensure_process_tree_exited", staticmethod(_gated_ensure))

    ready_file = buf.parent / "ready"
    source = (
        "from pathlib import Path\n"
        "import time\n"
        "Path('../ready').touch()\n"
        "time.sleep(30)\n"
    )
    cancel_event = threading.Event()
    with ThreadPoolExecutor(1) as pool:
        fut = pool.submit(
            rt.execute_commander,
            root,
            _program(source),
            30,
            cancel_event=cancel_event,
        )
        try:
            _wait_for_path(ready_file)
            # While running, a second round must be rejected.
            with pytest.raises(InvariantViolationError, match="busy"):
                rt.execute_commander(root, _program("print('too-early')"), 5)

            cancel_event.set()
            assert entered_teardown.wait(timeout=5.0)
            # Even after cancellation is signaled, next round stays blocked until exit completes.
            assert rt.has_worker(rid, "root")
            with pytest.raises(InvariantViolationError, match="busy"):
                rt.execute_commander(root, _program("print('still-exiting')"), 5)
        finally:
            release_teardown.set()
        res = fut.result(timeout=10)

    assert res.cancelled is True
    assert not rt.has_worker(rid, "root")
    next_res = rt.execute_commander(root, _program("print('allowed-now')"), 10)
    assert next_res.exit_code == 0 and not next_res.cancelled
    assert next_res.stdout_tail.strip() == "allowed-now"


@pytest.mark.parametrize(
    "hazard,expected_error",
    [
        ("pending_merge", "pending merge"),
        ("generation_changed", "generation"),
        ("read_only", "not writable"),
        ("index_lock", "unsafe git state"),
        ("active_writer", "active writer"),
        ("diff_check_fail", "checkpoint commit failed"),
    ],
)
def test_cancel_with_unsafe_conditions_preserves_wip_and_reports_error(
    tmp_path: Path, hazard: str, expected_error: str
) -> None:
    repo = _init_repo(tmp_path)
    rt = TreeRuntime(repo)
    rid = rt.init_run(goal=f"unsafe-{hazard}", root_agent=ModelKind.CODEX).run_id
    root = rt.store.get_node(rid, "root")
    assert root is not None
    buf = Path(root.worktree_path)
    base_head = _git(repo, "rev-parse", "HEAD")
    buf_head_before = _git(buf, "rev-parse", "HEAD")

    wip_content = "bad trailing   \n" if hazard == "diff_check_fail" else "unsaved wip\n"
    written_marker = buf.parent / "written"
    source = (
        "from pathlib import Path\n"
        "import time\n"
        f"Path('wip.txt').write_text({wip_content!r}, encoding='utf-8')\n"
        "Path('../written').touch()\n"
        "time.sleep(30)\n"
    )

    cancel_event = threading.Event()
    stop_writer = threading.Event()
    writer_thread: threading.Thread | None = None
    index_lock_path: Path | None = None

    try:
        with ThreadPoolExecutor(1) as pool:
            fut = pool.submit(
                rt.execute_commander,
                root,
                _program(source),
                30,
                cancel_event=cancel_event,
            )
            _wait_for_path(written_marker)

            if hazard == "pending_merge":
                rt.store.add_child_node(
                    AgentNode(
                        node_id="n-pending",
                        run_id=rid,
                        parent_id="root",
                        depth=1,
                        role=NodeRole.LEAF,
                        model=ModelKind.CODEX,
                        status=NodeStatus.PENDING,
                        contract=NodeContract(
                            title="Child",
                            goal="Pending merge",
                            allowed_paths=["src/**"],
                            write_mode=WriteMode.WORKTREE_WRITE,
                        ),
                    )
                )
                with rt.store._write_tx() as conn:
                    conn.execute(
                        "INSERT INTO pending_merges VALUES (?, ?, ?, ?)",
                        (rid, "root", "n-pending", buf_head_before),
                    )
            elif hazard == "generation_changed":
                with rt.store._write_tx() as conn:
                    conn.execute(
                        "UPDATE nodes SET retry_count = retry_count + 1 WHERE run_id=? AND node_id='root'",
                        (rid,),
                    )
            elif hazard == "read_only":
                ro_contract = root.contract.model_copy(update={"write_mode": WriteMode.READ_ONLY})
                with rt.store._write_tx() as conn:
                    conn.execute(
                        "UPDATE nodes SET contract_json=? WHERE run_id=? AND node_id='root'",
                        (ro_contract.model_dump_json(), rid),
                    )
            elif hazard == "index_lock":
                git_dir = Path(_git(buf, "rev-parse", "--absolute-git-dir"))
                index_lock_path = git_dir / "index.lock"
                index_lock_path.write_text("locked", encoding="utf-8")
            elif hazard == "active_writer":
                writer_started = threading.Event()

                def _keep_writing() -> None:
                    tick = 0
                    while not stop_writer.is_set():
                        tick += 1
                        (buf / "wip.txt").write_text(f"unsaved wip {tick}\n", encoding="utf-8")
                        writer_started.set()
                        time.sleep(0.02)

                writer_thread = threading.Thread(target=_keep_writing, daemon=True)
                writer_thread.start()
                assert writer_started.wait(timeout=3.0)

            cancel_event.set()
            res = fut.result(timeout=10)
    finally:
        stop_writer.set()
        if writer_thread is not None:
            writer_thread.join(timeout=5.0)
        if index_lock_path is not None and index_lock_path.exists():
            index_lock_path.unlink()

    assert res.cancelled is True
    assert res.exit_code != 0
    assert res.timed_out is False
    assert "failed to save wip checkpoint" in res.stderr_tail.lower()
    assert expected_error in res.stderr_tail.lower()
    assert not rt.has_worker(rid, "root")

    # Uncommitted edits are preserved (never cleaned or lost), not committed, and never merged to base.
    assert (buf / "wip.txt").exists()
    if hazard != "active_writer":
        assert (buf / "wip.txt").read_text(encoding="utf-8") == wip_content
    assert _git(buf, "rev-parse", "HEAD") == buf_head_before
    assert _git(repo, "rev-parse", "HEAD") == base_head
    assert not (repo / "wip.txt").exists()


def test_cancel_never_auto_retries_or_fails_over_in_commander_session(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _init_repo(tmp_path)
    rt = TreeRuntime(repo)
    rid = rt.init_run(goal="no-retry", root_agent=ModelKind.CODEX).run_id
    buf = rt.worktrees.buffer_dir(rid, "root")
    session = CommanderSession.for_cli(
        rt,
        rid,
        available_models=[ModelKind.CODEX, ModelKind.DSH_PRO],
        max_failovers=2,
    )

    ready_file = buf.parent / "ready"
    source = (
        "from pathlib import Path\n"
        "import time\n"
        "Path('../ready').touch()\n"
        "time.sleep(30)\n"
    )
    cancel_event = threading.Event()
    calls = 0
    orig_execute = rt.execute_commander

    def _wrapped_execute(root_node, prepared, timeout_s, *, cancel_event=None):
        nonlocal calls
        calls += 1
        return orig_execute(root_node, prepared, timeout_s, cancel_event=cancel_event or shared_cancel)

    shared_cancel = cancel_event
    monkeypatch.setattr(adapters.CodexAdapter, "prepare", lambda *a, **kw: _program(source))
    monkeypatch.setattr(rt, "execute_commander", _wrapped_execute)

    with ThreadPoolExecutor(1) as pool:
        fut = pool.submit(session.run_turn, "Do work")
        _wait_for_path(ready_file)
        cancel_event.set()
        turn = fut.result(timeout=10)

    assert calls == 1
    assert turn.success is False
    assert turn.exit_code != 0
    assert turn.failovers == []
    assert turn.commander_model == ModelKind.CODEX
    assert "cancel" in (turn.error or "").lower()
    assert not rt.has_worker(rid, "root")
