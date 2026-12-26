"""Offline v0.15 daemon tests. Use real Git and Baton, never provider credentials."""
import json
import subprocess
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from baton import cli, daemon
from baton.agy_quota import parse_agy_usage
from baton.codex_quota import parse_limits, turn_summary, read_codex_usage
from baton.commander import CommanderExecOutcome
from baton.config import GlobalConfig
from baton.handshake import load_active_session
from baton.models import ModelKind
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
    monkeypatch.setattr(cli, "_invoke_commander_cli", execute)
    result = monitor.watch(THREAD, TURN, True, 0, 60)
    assert result["handoff"] == "handoff_completed"
    assert execute.call_count == 1 and execute.call_args.args[1] == ModelKind.ANTIGRAVITY
    assert load_active_session(monitor.repo).root_agent == ModelKind.ANTIGRAVITY
    assert len(rt.store.list_handoffs(monitor.run_id)) == 1
    assert monitor.events.read_text().count('"event": "sample"') == 2
    assert monitor.transfer(THREAD, TURN) == "held"


def test_busy_or_dirty_run_preserves_ownership(active):
    monitor, rt = active
    with rt._worker_lock(monitor.run_id, "root"):
        assert monitor.watch(THREAD, TURN, True, 0, 60)["handoff"] == "held"
    path = rt.worktrees.buffer_dir(monitor.run_id, "root") / "wip.txt"
    path.write_text("do not overwrite")
    assert monitor.watch(THREAD, TURN, True, 0, 60)["handoff"] == "held"
    assert path.read_text() == "do not overwrite"
    assert load_active_session(monitor.repo).root_agent == ModelKind.CODEX
