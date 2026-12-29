"""Offline daemon tests. Use real Git and Baton, never provider credentials."""
import json
import subprocess
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from baton import daemon
from baton.agy_quota import parse_agy_usage
from baton.codex_quota import parse_limits, turn_summary, read_codex_usage
from baton.commander import CommanderExecOutcome
from baton.config import GlobalConfig
from baton.handshake import load_active_session, write_active_session
from baton.models import ModelKind, NodeStatus
from baton.store import InvariantViolationError
from baton.supervisor import TreeRuntime

THREAD = "00000000-0000-0000-0000-000000000001"
TURN = "00000000-0000-0000-0000-000000000002"


def confirmed():
    return {
        "codex": {"state": "ok", "ordinary_allowed": False, "turn": turn_summary({
            "id": TURN, "status": "failed", "completedAt": 123,
            "error": {"codexErrorInfo": "usageLimitExceeded", "message": "secret"},
        })},
        "agy": {"state": "ok", "groups": [
            {"name": "Gemini Models", "buckets": [{"remaining_fraction": 0.5}]}
        ]},
    }


def test_quota_fields_and_null_reset():
    result = parse_limits({
        "ordinaryUsageAllowed": None, "accountId": "secret",
        "rateLimits": {"primary": {"usedPercent": 100, "windowDurationMins": 300},
                       "credits": "secret"},
    })
    assert result["ordinary_allowed"] is None and "secret" not in str(result)
    bucket = {"window": "5h", "remaining_fraction": 1, "reset_time": None}
    usage = parse_agy_usage({"status": "SUCCESS", "command": {"data": {
        "groups": [{"name": "Gemini Models", "buckets": [bucket]}]}}})
    assert usage["groups"][0]["buckets"][0]["reset_time"] is None


@pytest.mark.parametrize("used", [True, -1, 101, float("nan"), "100"])
def test_malformed_limits(used):
    with pytest.raises(ValueError):
        parse_limits({"rateLimits": {"primary": {"usedPercent": used}}})


def test_rpc_uses_only_read_methods(monkeypatch):
    from io import StringIO

    lines = [
        {"id": 1, "result": {}}, {"method": "notification"},
        {"id": 2, "result": {"ordinaryUsageAllowed": True, "rateLimits": {}}},
        {"id": 3, "result": {"data": [{"id": TURN, "status": "interrupted"}]}},
    ]
    proc = SimpleNamespace(stdin=StringIO(), stdout=StringIO("".join(json.dumps(l)+"\n" for l in lines)))
    tree = Mock(proc=proc)
    monkeypatch.setattr("baton.codex_quota.ManagedProcessTree", lambda *a, **kw: tree)
    assert read_codex_usage(THREAD)["turn"]["ended"] is False
    sent = [json.loads(l) for l in proc.stdin.getvalue().splitlines()]
    assert [m["method"] for m in sent] == [
        "initialize", "initialized", "account/rateLimits/read", "thread/turns/list"]
    assert sent[-1]["params"]["itemsView"] == "notLoaded"
    tree.wait_and_collect.assert_called_once()


@pytest.mark.parametrize("change", [
    {"state": "interrupted"}, {"state": "completed"}, {"ended": False},
    {"quota_error": False}, {"id": "different"}, {"state": "inProgress"},
])
def test_no_failover_on_ambiguous_turn(change):
    snapshot = confirmed()
    snapshot["codex"]["turn"].update(change)
    assert daemon.decide(snapshot, TURN) != "confirmed"


def test_no_failover_on_usage_alone_or_exhausted_gemini():
    snapshot = confirmed()
    assert daemon.decide(snapshot, None) != "confirmed"
    for allowed in (True, None):
        snapshot["codex"]["ordinary_allowed"] = allowed
        assert daemon.decide(snapshot, TURN) != "confirmed"
    snapshot = confirmed()
    snapshot["agy"]["groups"][0]["buckets"].append({"remaining_fraction": 0})
    assert daemon.decide(snapshot, TURN) == "gemini_unavailable"


def test_collection_isolated_and_redacted(monkeypatch):
    monkeypatch.setattr(daemon, "load_global_config", lambda: GlobalConfig(codex_enabled=True))
    monkeypatch.setattr(daemon, "read_codex_usage", Mock(side_effect=ValueError("secret")))
    monkeypatch.setattr(daemon, "read_agy_usage", lambda *_: {"groups": []})
    result = daemon.sample(THREAD)
    assert result["agy"]["state"] == "ok"
    assert result["codex"]["state"] == "unknown" and "secret" not in str(result)


@pytest.fixture
def active(tmp_path, monkeypatch):
    repo = tmp_path / "repo"
    repo.mkdir()
    for args in (["init", "-b", "main"], ["config", "user.name", "Test"],
                 ["config", "user.email", "test@example.invalid"], ["commit", "--allow-empty", "-m", "base"]):
        subprocess.run(["git", *args], cwd=repo, check=True, capture_output=True)
    rt = TreeRuntime(repo)
    rid = rt.init_run(goal="verify failover", root_agent=ModelKind.CODEX).run_id
    monkeypatch.setattr(daemon, "sample", lambda _: confirmed())
    monkeypatch.setattr(daemon, "load_global_config", lambda: GlobalConfig(codex_enabled=True))
    return daemon.Monitor(repo, rid), rt


def test_observation_only_and_singleton(active):
    monitor, rt = active
    assert monitor.watch(THREAD, TURN, False, 0, 60, once=True)["decision"] == "confirmed"
    assert load_active_session(monitor.repo).root_agent == ModelKind.CODEX
    assert "secret" not in monitor.events.read_text(encoding="utf8")
    with monitor.lock:
        with pytest.raises(ValueError, match="already running"):
            daemon.Monitor(monitor.repo, monitor.run_id).watch(THREAD, TURN, False, 0, 60, True)
    assert not monitor.status()["running"]


def test_confirmed_handoff_once(active, monkeypatch):
    monitor, rt = active
    execute = Mock(return_value=CommanderExecOutcome(exit_code=0, stdout="done"))
    monkeypatch.setattr("baton.commander.CommanderSession._invoke_cli_commander", execute)
    result = monitor.watch(THREAD, TURN, True, 0, 60)
    assert result["handoff"] == "handoff_completed"
    assert execute.call_count == 1 and execute.call_args.args[1] == ModelKind.ANTIGRAVITY
    assert load_active_session(monitor.repo).root_agent == ModelKind.ANTIGRAVITY
    assert len(rt.store.list_handoffs(monitor.run_id)) == 1
    assert monitor.events.read_text().count('"event": "sample"') == 2
    assert monitor.transfer(THREAD, TURN) == "held"


def fake_clock(monkeypatch, on_sleep=None):
    now = [0.0]

    def sleep(seconds):
        now[0] += seconds
        if on_sleep:
            on_sleep(now[0])

    monkeypatch.setattr(daemon, "time", SimpleNamespace(monotonic=lambda: now[0], sleep=sleep))
    return now


def test_busy_or_unconfirmed_dirty_run_preserves_ownership(active, monkeypatch):
    monitor, rt = active
    now = fake_clock(monkeypatch)
    with rt._worker_lock(monitor.run_id, "root"):
        assert monitor.watch(THREAD, TURN, True, 30, 60)["handoff"] == "held"
    assert '"reason": "busy"' in monitor.events.read_text(encoding="utf8")

    now[0] = 0.0
    path = rt.worktrees.buffer_dir(monitor.run_id, "root") / "wip.txt"
    path.write_text("do not overwrite")
    assert monitor.transfer(THREAD, TURN) == "held"
    assert not (monitor.directory / f"{TURN}.claim").exists()
    assert path.read_text() == "do not overwrite"
    path.unlink()

    now[0] = 0.0
    rt.store.transition_node(monitor.run_id, "root", NodeStatus.PAUSED)
    assert monitor.watch(THREAD, TURN, True, 30, 300)["handoff"] == "held"
    assert now[0] == 30.0
    assert '"reason": "root_not_running"' in monitor.events.read_text(encoding="utf8")
    assert load_active_session(monitor.repo).root_agent == ModelKind.CODEX


def test_foreground_confirmed_quota_saves_root_work(active, monkeypatch):
    monitor, rt = active
    checkout = rt.worktrees.buffer_dir(monitor.run_id, "root")
    (checkout / "wip.txt").write_text("progress")
    execute = Mock(return_value=CommanderExecOutcome(exit_code=0, stdout="done"))
    monkeypatch.setattr("baton.commander.CommanderSession._invoke_cli_commander", execute)
    assert monitor.watch(THREAD, TURN, True, 0, 60)["handoff"] == "handoff_completed"
    execute.assert_called_once()
    record, = rt.store.list_handoffs(monitor.run_id)
    assert record.savepoint_commit == rt.worktrees._rev_parse("HEAD", cwd=checkout)
    assert rt.worktrees._run_git(["show", "HEAD:wip.txt"], cwd=checkout).stdout == "progress"


def test_busy_then_free_swaps_once(active, monkeypatch):
    monitor, rt = active
    execute = Mock(return_value=CommanderExecOutcome(exit_code=0, stdout="done"))
    monkeypatch.setattr("baton.commander.CommanderSession._invoke_cli_commander", execute)

    buf_lock = rt._get_buffer_lock(monitor.run_id, "root")
    buf_lock.acquire()
    unavailable = confirmed()
    unavailable["agy"]["groups"][0]["buckets"][0]["remaining_fraction"] = 0
    samples = iter([confirmed(), confirmed(), unavailable, confirmed(), confirmed(), confirmed()])
    monkeypatch.setattr(daemon, "sample", lambda _: next(samples))

    def on_sleep(t):
        if t >= 31 and buf_lock.locked():
            buf_lock.release()

    fake_clock(monkeypatch, on_sleep=on_sleep)
    try:
        result = monitor.watch(THREAD, TURN, True, 30, 300)
    finally:
        if buf_lock.locked():
            buf_lock.release()
    assert result["handoff"] == "handoff_completed"
    assert execute.call_count == 1
    assert load_active_session(monitor.repo).root_agent == ModelKind.ANTIGRAVITY
    assert len(rt.store.list_handoffs(monitor.run_id)) == 1
    events = monitor.events.read_text(encoding="utf8")
    assert '"reason": "busy"' in events
    assert events.count('"event": "sample"') == 5


def test_busy_expiry_and_stop(active, monkeypatch):
    monitor, rt = active
    fake_clock(monkeypatch)
    with rt._get_run_lock(monitor.run_id):
        result = monitor.watch(THREAD, TURN, True, 30, 90)
    assert result["handoff"] == "held"
    assert monitor.events.read_text(encoding="utf8").count('"reason": "busy"') == 2

    now = fake_clock(monkeypatch, on_sleep=lambda t: monitor.stop.touch() if t >= 35 else None)
    with rt._worker_lock(monitor.run_id, "root"):
        result = monitor.watch(THREAD, TURN, True, 30, 300)
    assert result["handoff"] == "held"
    assert now[0] < 60.0


def test_waiting_aborts_on_turn_or_ownership_change(active, monkeypatch):
    monitor, rt = active
    execute = Mock(return_value=CommanderExecOutcome(exit_code=0, stdout="done"))
    monkeypatch.setattr("baton.commander.CommanderSession._invoke_cli_commander", execute)

    changed = confirmed()
    changed["codex"]["turn"]["id"] = "00000000-0000-0000-0000-000000000099"
    samples = iter([confirmed(), confirmed(), changed])
    monkeypatch.setattr(daemon, "sample", lambda _: next(samples))
    worker_lock = rt._worker_lock(monitor.run_id, "root")
    worker_lock.acquire()
    fake_clock(monkeypatch, on_sleep=lambda t: worker_lock.release() if t >= 31 and worker_lock.locked() else None)
    try:
        result = monitor.watch(THREAD, TURN, True, 30, 120)
    finally:
        if worker_lock.locked():
            worker_lock.release()
    assert result["decision"] == "turn_changed" and "handoff" not in result
    assert execute.call_count == 0

    monkeypatch.setattr(daemon, "sample", lambda _: confirmed())
    worker_lock = rt._worker_lock(monitor.run_id, "root")
    worker_lock.acquire()

    def flip_owner(t):
        if t >= 31 and worker_lock.locked():
            worker_lock.release()
            session = load_active_session(monitor.repo)
            write_active_session(monitor.repo, session.model_copy(update={"root_agent": ModelKind.ANTIGRAVITY}))

    fake_clock(monkeypatch, on_sleep=flip_owner)
    try:
        result = monitor.watch(THREAD, TURN, True, 30, 120)
    finally:
        if worker_lock.locked():
            worker_lock.release()
    assert "handoff" not in result
    assert execute.call_count == 0


def test_failed_handoff_never_retried(active, monkeypatch):
    monitor, rt = active
    now = fake_clock(monkeypatch)
    execute = Mock(return_value=CommanderExecOutcome(exit_code=1, stdout="boom"))
    monkeypatch.setattr("baton.commander.CommanderSession._invoke_cli_commander", execute)
    result = monitor.watch(THREAD, TURN, True, 30, 300)
    assert result["handoff"] == "handoff_failed"
    assert execute.call_count == 1
    assert now[0] == 30.0
    assert monitor.transfer(THREAD, TURN) == "held"


@pytest.mark.parametrize("reason", ["stopped", "expired"])
def test_cancel_during_preflight_never_claims(active, monkeypatch, reason):
    from baton.commander import CommanderSession

    monitor, rt = active
    now = fake_clock(monkeypatch)

    def delay_available(session, target):
        if reason == "stopped":
            monitor.stop.touch()
        else:
            now[0] = 60

    monkeypatch.setattr(CommanderSession, "_require_available", delay_available)
    execute = Mock()
    monkeypatch.setattr("baton.commander.CommanderSession._invoke_cli_commander", execute)
    result = monitor.watch(THREAD, TURN, True, 30, 60)
    assert result["handoff"] == "held"
    assert not (monitor.directory / f"{TURN}.claim").exists()
    assert not rt.store.list_handoffs(monitor.run_id)
    execute.assert_not_called()


def test_pending_merge_defers_until_settled(active, monkeypatch):
    monitor, rt = active
    now = fake_clock(monkeypatch)
    original = type(rt.store).pending_merges

    def pending(store, run_id):
        if now[0] < 60:
            return {"root": ("leaf", "savepoint")}
        return original(store, run_id)

    monkeypatch.setattr(type(rt.store), "pending_merges", pending)
    execute = Mock(return_value=CommanderExecOutcome(exit_code=0, stdout="done"))
    monkeypatch.setattr("baton.commander.CommanderSession._invoke_cli_commander", execute)
    assert monitor.watch(THREAD, TURN, True, 30, 120)["handoff"] == "handoff_completed"
    assert now[0] == 60
    execute.assert_called_once()


def test_foreground_stale_generation_never_claims(active, monkeypatch):
    from baton.commander import CommanderSession

    monitor, rt = active
    execute = Mock()
    monkeypatch.setattr("baton.commander.CommanderSession._invoke_cli_commander", execute)

    swapped = False

    def swap_away_and_back(t):
        nonlocal swapped
        if t >= 15 and not swapped:
            swapped = True
            rt.handoff_node(run_id=monitor.run_id, node_id="root", to_model=ModelKind.ANTIGRAVITY)
            rt.handoff_node(run_id=monitor.run_id, node_id="root", to_model=ModelKind.CODEX)

    fake_clock(monkeypatch, on_sleep=swap_away_and_back)
    result = monitor.watch(THREAD, TURN, True, 30, 120)
    assert "handoff" not in result
    assert not (monitor.directory / f"{TURN}.claim").exists()
    assert len(rt.store.list_handoffs(monitor.run_id)) == 2
    execute.assert_not_called()

    # Generation bump during preflight must also block claim and swap.
    fake_clock(monkeypatch)

    def bump_generation(session, target):
        with rt.store._write_tx() as conn:
            conn.execute(
                "UPDATE nodes SET retry_count = retry_count + 1 WHERE run_id=? AND node_id='root'",
                (monitor.run_id,),
            )

    monkeypatch.setattr(CommanderSession, "_require_available", bump_generation)
    result = monitor.watch(THREAD, TURN, True, 30, 120)
    assert result["handoff"] == "held"
    assert '"reason": "root_changed"' in monitor.events.read_text(encoding="utf8")
    assert not (monitor.directory / f"{TURN}.claim").exists()
    assert len(rt.store.list_handoffs(monitor.run_id)) == 2
    execute.assert_not_called()


def test_foreground_lease_contention_and_exclusivity(active, monkeypatch):
    monitor, rt = active
    calls = []

    def execute(session, model, effort, prompt, **kw):
        calls.append(model)
        with pytest.raises(InvariantViolationError, match="takeover in progress"):
            rt.resume_run(monitor.run_id, new_root_agent=ModelKind.CODEX)
        return CommanderExecOutcome(exit_code=0, stdout="done")

    monkeypatch.setattr("baton.commander.CommanderSession._invoke_cli_commander", execute)

    lease = rt._commander_lease(monitor.run_id)
    with lease:
        assert monitor.transfer(THREAD, TURN) == "held"
    assert not (monitor.directory / f"{TURN}.claim").exists()
    assert not calls

    lease.acquire()

    def release_lease(t):
        if t >= 31 and lease.locked():
            lease.release()

    fake_clock(monkeypatch, on_sleep=release_lease)
    try:
        result = monitor.watch(THREAD, TURN, True, 30, 120)
    finally:
        if lease.locked():
            lease.release()
    assert result["handoff"] == "handoff_completed"
    assert calls == [ModelKind.ANTIGRAVITY]
    assert '"reason": "busy"' in monitor.events.read_text(encoding="utf8")
    assert not lease.locked()
