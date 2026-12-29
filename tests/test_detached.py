"""Real Git, process and lock boundaries. Model and provider observations are offline."""
import json
import os
from pathlib import Path
import subprocess
import sys
import time
from types import SimpleNamespace

import pytest

from baton import cli, daemon, detached, relay
from baton.commander import CommanderExecOutcome, CommanderSession, load_journal
from baton.handshake import load_active_session
from baton.models import HandoffReason, ModelKind
from baton.store import InvariantViolationError
from baton.supervisor.runner import TreeRuntime
from tests.test_bootstrap_runtime import _init_repo
from tests.test_daemon import THREAD, TURN, confirmed


@pytest.fixture
def setup(tmp_path, monkeypatch):
    monkeypatch.setenv("BATON_POOL_STATE_PATH", str(tmp_path / "pool.json"))
    rt = TreeRuntime(_init_repo(tmp_path))
    rid = rt.init_run(goal="finish the patch", root_agent=ModelKind.CODEX).run_id
    m = daemon.Monitor(rt.repo_root, rid)
    m.directory.mkdir(parents=True, exist_ok=True)
    args = SimpleNamespace(host_pid=None, thread_id=THREAD, turn_id=TURN, takeover=True,
                           interval=0, duration=15, max_turns=3, targets="codex,antigravity,dsh_pro")
    monkeypatch.setattr(daemon, "sample", lambda *a, **kw: confirmed())
    monkeypatch.setattr(relay, "detect_local_adapters", lambda _: {
        "available_models": ["codex", "antigravity", "dsh_pro"], "cooling_models": [],
    })
    calls = []

    def execute(session, model, effort, prompt, **kw):
        calls.append(model)
        assert model != ModelKind.CODEX
        return CommanderExecOutcome(exit_code=0, stdout="done")

    monkeypatch.setattr("baton.commander.CommanderSession._invoke_cli_commander", execute)
    return m, rt, args, calls


def test_bind_current_desktop_turn_without_inference(setup, monkeypatch):
    m, rt, args, calls = setup
    args.thread_id = args.turn_id = None
    monkeypatch.setenv("CODEX_THREAD_ID", THREAD)
    turn = dict(state="interrupted", id=TURN, ended=False)
    monkeypatch.setattr(daemon, "read_codex_usage", lambda _: {"turn": turn})
    options = relay.bind(m, args)
    assert options["turn_id"] == TURN
    turn.update(ended=True, state="completed")
    with pytest.raises(ValueError, match="No active"):
        relay.bind(m, args)
    assert not calls and not rt.store.list_handoffs(m.run_id)


@pytest.mark.parametrize("change", [
    {"state": "interrupted"}, {"ended": False}, {"quota_error": False}, {"id": THREAD},
])
def test_unconfirmed_never_calls_root(setup, monkeypatch, change):
    m, rt, args, calls = setup
    bad = confirmed()
    bad["codex"]["turn"].update(change)
    finished = confirmed()
    finished["codex"]["turn"]["state"] = "completed"
    observations = iter([confirmed(), bad, finished])
    monkeypatch.setattr(daemon, "sample", lambda *a, **kw: next(observations))
    relay.Relay(m, relay.bind(m, args)).watch()
    assert not calls and not rt.store.list_handoffs(m.run_id)


def test_quota_chain_no_probe_no_original_root_and_no_replay(setup, monkeypatch):
    m, rt, args, calls = setup
    options = relay.bind(m, args)
    stale = relay.Relay(m, options)

    def run(session, model, effort, prompt, **kw):
        calls.append(model)
        assert "finish the patch" in prompt
        with pytest.raises(InvariantViolationError, match="takeover in progress"):
            rt.resume_run(m.run_id, new_root_agent=ModelKind.CODEX)
        if len(calls) == 1:
            return CommanderExecOutcome(exit_code=1, stderr="429 quota exceeded")
        return CommanderExecOutcome(exit_code=0, stdout="done")

    monkeypatch.setattr("baton.commander.CommanderSession._invoke_cli_commander", run)
    monkeypatch.setattr(CommanderSession, "_select_with_wakeup", lambda *a: pytest.fail("probe"))
    relay.Relay(m, options).watch()
    stale.watch()
    assert calls == [ModelKind.ANTIGRAVITY, ModelKind.DSH_PRO]
    assert [r.to_model for r in rt.store.list_handoffs(m.run_id)] == calls
    assert load_active_session(m.repo).root_agent == load_journal(m.repo, m.run_id).commander_model == calls[-1]
    assert (m.directory / f"{TURN}.claim").exists()
    assert "finish the patch" not in m.events.read_text(encoding="utf8")


@pytest.mark.parametrize("block", ["dirty", "claim", "stop", "generation", "worker", "pending"])
def test_preflight_guards_preserve_root(setup, monkeypatch, block):
    m, rt, args, calls = setup
    options = relay.bind(m, args)
    service = relay.Relay(m, options)
    if block == "dirty":
        (rt.worktrees.buffer_dir(m.run_id, "root") / "draft").write_text("work in progress")
    if block == "claim":
        (m.directory / f"{TURN}.claim").touch()
    if block == "generation":
        service.generation += 1
    if block == "stop":
        monkeypatch.setattr(CommanderSession, "_require_available", lambda *_: m.stop.touch())
    if block == "worker":
        monkeypatch.setattr(service.rt, "has_worker", lambda *_: True)
    if block == "pending":
        monkeypatch.setattr(service.rt.store, "pending_merges", lambda *_: {"root": ("n", "sha")})
    assert service.takeover("quota_exhausted", confirmed()) in ("retry", "held", "inactive")
    assert not calls and not rt.store.list_handoffs(m.run_id)
    if block != "claim":
        assert not (m.directory / f"{TURN}.claim").exists()


@pytest.mark.parametrize("mode", ["no_progress", "progress", "error", "stop"])
def test_another_turn_requires_evidence_and_request(setup, monkeypatch, mode):
    m, rt, args, calls = setup
    args.max_turns = 2
    wt = rt.worktrees.buffer_dir(m.run_id, "root")

    def execute(session, model, *a, **kw):
        calls.append(model)
        if mode == "error":
            return CommanderExecOutcome(exit_code=1, stderr="invalid task")
        if mode != "no_progress":
            subprocess.run(["git", "commit", "--allow-empty", "-m", "step"], cwd=wt, check=True)
        if mode == "stop":
            m.stop.touch()
        return CommanderExecOutcome(exit_code=0, stdout="next step\n[BATON_CONTINUE]")

    monkeypatch.setattr("baton.commander.CommanderSession._invoke_cli_commander", execute)
    relay.Relay(m, relay.bind(m, args)).watch()
    assert calls == [ModelKind.ANTIGRAVITY] * (2 if mode == "progress" else 1)


def test_pid_binding_and_terminal_event_are_instance_scoped(setup, monkeypatch):
    m, rt, args, calls = setup
    args.thread_id = args.turn_id = None
    args.host_pid = os.getppid()
    options = dict(relay.bind(m, args), instance="lab")
    detached._write(m.directory / "service.json", options)
    service = relay.Relay(m, options)
    assert service.observe()[0] == "host_alive"
    with m.lock:
        with pytest.raises(ValueError):
            detached.notify(m, "stale", "quota_exhausted")
        for _ in range(2):
            assert detached.notify(m, "lab", "quota_exhausted")["notified"]
        service.watch()
    assert calls == [ModelKind.ANTIGRAVITY]
    assert rt.store.list_handoffs(m.run_id)[0].reason == HandoffReason.QUOTA_EXHAUSTED


def test_pid_exit_after_launcher_has_gone(setup, monkeypatch):
    m, rt, args, calls = setup
    args.thread_id = args.turn_id = None
    args.host_pid = os.getppid()
    options = relay.bind(m, args)
    monkeypatch.setattr(relay, "host_exited", lambda *_: True)
    service = relay.Relay(m, options)
    service.watch()
    assert calls == [ModelKind.ANTIGRAVITY]
    assert rt.store.list_handoffs(m.run_id)[0].reason == HandoffReason.HOST_EXITED


def test_auto_bind_rejects_a_stale_explicit_turn(setup, monkeypatch):
    m, _, args, _ = setup
    args.auto_bind = True
    monkeypatch.setattr(daemon, "read_codex_usage", lambda _: {
        "turn": dict(id=THREAD, state="inProgress", ended=False),
    })
    with pytest.raises(ValueError, match="active Codex turn"):
        relay.bind(m, args)


@pytest.mark.parametrize("via_pid", [True, False])
def test_confirmed_exit_checkpoints_before_one_successor_turn(setup, monkeypatch, via_pid):
    m, rt, args, calls = setup
    if via_pid:
        args.thread_id = args.turn_id = None
        args.host_pid = os.getppid()
        monkeypatch.setattr(relay, "host_exited", lambda *_: True)
    options = relay.bind(m, args)
    checkout = rt.worktrees.buffer_dir(m.run_id, "root")
    git = rt.worktrees._run_git
    base = rt.worktrees._rev_parse("main")
    (checkout / "README.md").unlink()
    (checkout / "wip note.txt").write_text("saved")
    (checkout / "staged").write_text("index")
    git(["add", "staged"], cwd=checkout)

    def execute(session, model, *a, **kw):
        calls.append(model)
        record, = rt.store.list_handoffs(m.run_id)
        assert record.savepoint_commit == rt.worktrees._rev_parse("HEAD", cwd=checkout)
        assert record.savepoint_commit in m.events.read_text(encoding="utf8")
        assert git(["status", "--porcelain"], cwd=checkout).stdout == ""
        assert git(["show", "HEAD:wip note.txt"], cwd=checkout).stdout == "saved"
        assert git(["show", "HEAD:staged"], cwd=checkout).stdout == "index"
        assert not (checkout / "README.md").exists()
        return CommanderExecOutcome(exit_code=0, stdout="done")

    monkeypatch.setattr("baton.commander.CommanderSession._invoke_cli_commander", execute)
    relay.Relay(m, options).watch()
    relay.Relay(m, options).watch()
    assert calls == [ModelKind.ANTIGRAVITY]
    assert rt.worktrees._rev_parse("main") == base == rt.worktrees._rev_parse("HEAD^", cwd=checkout)
    assert "wip note" not in m.events.read_text(encoding="utf8")


def test_savepoint_failure_never_launches_successor(setup, monkeypatch):
    m, rt, args, calls = setup
    checkout = rt.worktrees.buffer_dir(m.run_id, "root")
    path = checkout / "pending"
    path.write_text("draft")
    service = relay.Relay(m, relay.bind(m, args))
    # Simulate a failed Git commit in the shared manual/automatic savepoint path.
    def fail_commit(*args, **kwargs):
        raise subprocess.CalledProcessError(1, ["git", "commit"])

    monkeypatch.setattr(service.rt, "_create_handoff_savepoint", fail_commit)
    with pytest.raises(subprocess.CalledProcessError):
        service.watch()
    assert not calls and not rt.store.list_handoffs(m.run_id)
    assert load_active_session(m.repo).root_agent == ModelKind.CODEX
    assert path.read_text() == "draft"
    assert rt.worktrees._rev_parse("main") == rt.worktrees._rev_parse("HEAD", cwd=checkout)


@pytest.mark.parametrize("dirty", [False, True])
def test_turn_changed_after_second_sample_cannot_claim(setup, monkeypatch, dirty):
    m, rt, args, calls = setup
    if dirty:
        (rt.worktrees.buffer_dir(m.run_id, "root") / "pending").write_text("draft")
    changed = confirmed()
    changed["codex"]["turn"]["id"] = THREAD
    observations = iter([confirmed(), confirmed(), changed, changed])
    monkeypatch.setattr(daemon, "sample", lambda *a, **kw: next(observations))
    relay.Relay(m, relay.bind(m, args)).watch()
    assert not calls and not rt.store.list_handoffs(m.run_id)
    assert not list(m.directory.glob("*.claim"))


@pytest.mark.parametrize("block", ["notification", "writer", "merge", "index", "partial"])
def test_dirty_root_held_without_safe_checkpoint(setup, monkeypatch, block):
    m, rt, args, calls = setup
    checkout = rt.worktrees.buffer_dir(m.run_id, "root")
    path = checkout / "README.md"
    path.write_text("pending")
    git = rt.worktrees._run_git
    if block == "notification":
        args.thread_id = args.turn_id = None
        args.host_pid = os.getppid()
        (m.directory / "test.quota").touch()
    elif block == "writer":
        monkeypatch.setattr(CommanderSession, "_require_available", lambda *_: path.write_text("writing more"))
    elif block == "partial":
        git(["add", "README.md"], cwd=checkout)
        path.write_text("working copy")
    else:
        metadata = Path(git(["rev-parse", "--absolute-git-dir"], cwd=checkout).stdout.strip())
        (metadata / ("MERGE_HEAD" if block == "merge" else "index.lock")).touch()
    service = relay.Relay(m, dict(relay.bind(m, args), instance="test"))
    assert service.takeover("quota_exhausted", confirmed(), confirmed=True) in ("retry", "held")
    assert not calls and not rt.store.list_handoffs(m.run_id)
    assert not list(m.directory.glob("*.claim"))
    assert rt.worktrees._rev_parse("main") == rt.worktrees._rev_parse("HEAD", cwd=checkout)
    assert load_active_session(m.repo).root_agent == ModelKind.CODEX
    assert path.read_text() == {"writer": "writing more", "partial": "working copy"}.get(block, "pending")
    if block == "partial":
        assert git(["show", ":README.md"], cwd=checkout).stdout == "pending"


def test_detached_singleton_outlives_cli_and_stops_without_inference(setup):
    m, rt, _, calls = setup
    env = dict(os.environ, PYTHONPATH=str(Path(daemon.__file__).resolve().parents[1]))

    def launch(*args):
        p = subprocess.run([sys.executable, "-B", "-m", "baton.cli", "daemon", *args],
                           cwd=m.repo, env=env, timeout=25, capture_output=True, text=True, check=True)
        return json.loads(p.stdout)

    # This test process is the host. Both CLI launchers have exited before status.
    cmd = ("start", "--host-pid", str(os.getpid()), "--duration", "35", "--interval", "1")
    try:
        first = launch(*cmd)
        assert first["started"] and first["service"]["pid"] != os.getpid()
        assert "host_token" not in first["service"]
        second = launch(*cmd)
        assert second["running"] and not second["started"]
        assert second["service"]["instance"] == first["service"]["instance"]
        assert launch("status")["latest"]["decision"] == "host_alive"
        assert not rt.store.list_handoffs(m.run_id)
    finally:
        launch("stop")
    deadline = time.monotonic() + 6
    while m.lock.locked() and time.monotonic() < deadline:
        time.sleep(0.1)
    assert not m.status()["running"] and not calls


def test_init_run_arms_exactly_one_monitor_in_same_run(tmp_path, monkeypatch, capsys):
    repo = _init_repo(tmp_path)
    starts = []

    def start(monitor, args):
        starts.append((monitor.run_id, args.takeover, args.interval, args.host_pid))
        return {"started": True}

    monkeypatch.setattr(detached, "start", start)
    assert cli.main(["init-run", "--repo", str(repo), "--root-agent", "antigravity",
                     "--goal", "small task", "--daemon", "--host-pid", "42"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["daemon"]["started"]
    assert starts == [(load_active_session(repo).run_id, True, 5, 42)]


def test_binding_error_keeps_original_run(tmp_path, monkeypatch, capsys):
    repo = _init_repo(tmp_path)
    monkeypatch.delenv("CODEX_THREAD_ID", raising=False)
    assert cli.main(["init-run", "--repo", str(repo), "--root-agent", "codex",
                     "--goal", "small task", "--daemon"]) == 1
    payload = json.loads(capsys.readouterr().out)
    assert "daemon_error" in payload
    assert payload["run_id"] == load_active_session(repo).run_id
