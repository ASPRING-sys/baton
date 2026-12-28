"""Exercise human-confirmed handoff across real Git, subprocess and lock boundaries."""
import json
import os
from pathlib import Path
import subprocess
import sys
import time

import pytest

from baton import cli, daemon, delivery, relay
from baton.handshake import load_active_session
from tests.test_final_verification import _project
from tests.test_worktree_manager import _git


@pytest.fixture
def run(tmp_path, monkeypatch):
    monkeypatch.setenv("BATON_POOL_STATE_PATH", str(tmp_path / "pool.json"))
    repo, rt, rid, buf = _project(tmp_path)
    (buf / "amount").write_text("3")
    _git(buf, "commit", "-am", "tested candidate")
    remote = tmp_path / "remote.git"
    _git(repo, "init", "--bare", str(remote))
    _git(repo, "remote", "add", "origin", str(remote))
    return repo, rt, rid, buf, remote


def _request(rt, rid, verify=None):
    return dict(plan=delivery.plan(rt, rid, tag="v1", push=True, release=False),
                cleanup=True, verify_cmd=verify)


def _relay(rt, rid):
    monitor = daemon.Monitor(rt.repo_root, rid)
    monitor.directory.mkdir(parents=True, exist_ok=True)
    root = rt.store.get_node(rid, "root")
    opts = dict(owner=root.model.value, generation=root.retry_count, targets=[],
                takeover=True, interval=0, duration=15)
    return relay.Relay(monitor, opts)


def test_delivery_survives_caller_exit(run, tmp_path):
    repo, rt, rid, buf, remote = run
    expected = _git(buf, "rev-parse", "HEAD")
    marker = tmp_path / "verifying"
    release = tmp_path / "continue"
    script = tmp_path / "gate.py"
    script.write_text(
        f"import time, pathlib\np = pathlib.Path({str(marker)!r})\n"
        "p.open('x').close()\n"
        f"for _ in range(200):\n if pathlib.Path({str(release)!r}).exists(): break\n"
        " time.sleep(.1)\nelse: raise TimeoutError\n", encoding="utf8",
    )
    watcher = _relay(rt, rid)
    env = dict(os.environ, PYTHONPATH=str(Path(cli.__file__).resolve().parents[1]))
    proc = subprocess.Popen(
        [sys.executable, "-B", "-m", "baton.cli", "finalize", "--run-id", rid,
         "--tag", "v1", "--push", "--verify-cmd", f'"{sys.executable}" "{script}"'],
        cwd=repo, env=env,
    )
    try:
        deadline = time.monotonic() + 18
        while not marker.exists() and proc.poll() is None and time.monotonic() < deadline:
            time.sleep(.1)
        assert marker.exists()
        assert delivery.status(rt, rid)["step"] == "finalize"
        assert not _git(repo, "tag", "-l")
        assert proc.poll() is None
        proc.terminate()  # Only our waiting CLI. No signal is sent to the delivery worker.
        proc.wait(timeout=5)
        with pytest.raises(ValueError, match="already running"):
            delivery.execute(rt, rid)
    finally:
        release.touch()
        if proc.poll() is None:
            proc.terminate()
            proc.wait(timeout=5)
    watcher.watch()
    state = watcher.m.status()["delivery"]
    assert state["step"] == "completed"
    assert not state["running"]
    assert load_active_session(repo) is None
    assert not buf.exists()
    assert _git(remote, "rev-parse", "refs/heads/main") == expected
    tag = _git(remote, "rev-parse", "refs/tags/v1")
    assert _git(remote, "rev-parse", "refs/tags/v1^{}") == expected
    assert delivery.execute(rt, rid)["step"] == "completed"
    assert _git(remote, "rev-parse", "refs/tags/v1") == tag
    events = rt.store.list_events(rid)
    assert sum(e["event_type"] == "RUN_FINALIZED" for e in events) == 1
    assert str(script) not in json.dumps(events)


def test_daemon_recovers_dead_writer_after_push_without_root(run, monkeypatch):
    repo, rt, rid, buf, remote = run
    watcher = _relay(rt, rid)
    push = delivery.git.ensure_push

    def interrupt(*args):
        push(*args)
        raise SystemExit("simulated death after remote acknowledged")

    monkeypatch.setattr(delivery.git, "ensure_push", interrupt)
    with pytest.raises(SystemExit):
        delivery.execute(rt, rid, request=_request(rt, rid))
    assert delivery.status(rt, rid)["step"] == "push"
    assert not load_active_session(repo)
    before = _git(remote, "show-ref")
    monkeypatch.setattr(delivery.git, "ensure_push", push)
    monkeypatch.setattr(cli, "_invoke_commander_cli", lambda *_: pytest.fail("duplicate inference"))
    watcher.watch()
    assert _git(remote, "show-ref") == before
    assert "delivery_takeover" in watcher.m.events.read_text()
    assert delivery.status(rt, rid)["step"] == "completed"
    assert not rt.store.list_handoffs(rid)


def test_verify_failure_cannot_be_replayed_as_delivery(run):
    repo, rt, rid, _, remote = run
    old = _git(repo, "rev-parse", "HEAD")
    with pytest.raises(RuntimeError):
        delivery.execute(rt, rid, request=_request(rt, rid, f'"{sys.executable}" -c "exit(1)"'))
    assert delivery.status(rt, rid)["failure"] == "finalize"
    assert _git(repo, "rev-parse", "HEAD") == old
    with pytest.raises(ValueError, match="No matching"):
        delivery.execute(rt, rid)
    rt.finalize_run_to_base(rid)
    with pytest.raises(ValueError, match="No matching"):
        delivery.execute(rt, rid)
    assert not _git(repo, "tag", "-l")
    assert not _git(remote, "branch")


def test_retry_only_matching_authorized_delivery(run, monkeypatch):
    repo, rt, rid, _, remote = run
    push = delivery.git.ensure_push
    monkeypatch.setattr(delivery.git, "ensure_push", lambda *_: (_ for _ in ()).throw(RuntimeError("offline")))
    with pytest.raises(RuntimeError, match="offline"):
        delivery.execute(rt, rid, request=_request(rt, rid))
    tag = _git(repo, "rev-parse", "refs/tags/v1")
    assert delivery.status(rt, rid)["failure"] == "push"
    monkeypatch.setattr(delivery.git, "ensure_push", push)
    _git(repo, "remote", "set-url", "origin", str(repo))
    with pytest.raises(ValueError, match="destination changed"):
        delivery.execute(rt, rid)
    _git(repo, "remote", "set-url", "origin", str(remote))
    argv = ["finalize", "--repo", str(repo), "--run-id", rid, "--resume-delivery"]
    with pytest.raises(SystemExit, match="no new delivery"):
        cli.main([*argv, "--tag", "v2"])
    assert cli.main(argv) == 0
    assert _git(remote, "rev-parse", "refs/tags/v1") == tag


def test_release_requires_explicit_tag_and_push(run):
    _, rt, rid, _, _ = run
    with pytest.raises(ValueError, match="requires"):
        delivery.plan(rt, rid, tag="v1", push=False, release=True)
    assert not delivery.status(rt, rid)
