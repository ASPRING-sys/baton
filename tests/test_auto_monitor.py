"""Offline tests for default auto-monitor on CLI `init-run` and MCP `atree_init_run`."""
from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any
import uuid

import pytest

from baton import cli, daemon
from baton.handshake import load_active_session
from baton.mcp_server import BatonMCPServer


@pytest.fixture(autouse=True)
def _clear_baton_node_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep tests deterministic even when pytest runs inside a Baton worker."""
    monkeypatch.delenv("BATON_NODE_ID", raising=False)


def _call_mcp_init(server: BatonMCPServer, arguments: dict[str, Any]) -> dict[str, Any]:
    resp = server.handle_request(
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": "atree_init_run", "arguments": arguments},
        }
    )
    assert resp is not None
    return resp["result"]


def test_conftest_clears_inherited_codex_thread_id() -> None:
    assert os.getenv("CODEX_THREAD_ID") is None


def test_cli_auto_arms_with_explicit_host_pid(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    calls: list[tuple[str, bool, bool, int | None]] = []

    def fake_start(monitor, args):
        calls.append((monitor.run_id, args.takeover, args.auto_bind, args.host_pid))
        return {"started": True, "running": True}

    monkeypatch.setattr(daemon, "start_service", fake_start)
    rc = cli.main([
        "init-run", "--repo", str(repo), "--root-agent", "antigravity",
        "--goal", "auto host pid", "--host-pid", "4242",
    ])
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["daemon"] == {"started": True, "running": True}
    assert calls == [(payload["run_id"], True, True, 4242)]


def test_cli_auto_arms_codex_with_thread_id_and_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys) -> None:
    tid = str(uuid.uuid4())
    calls: list[tuple[str, bool, bool, str | None]] = []

    def fake_start(monitor, args):
        calls.append((monitor.run_id, args.takeover, args.auto_bind, args.thread_id))
        return {"started": True}

    monkeypatch.setattr(daemon, "start_service", fake_start)

    repo1 = tmp_path / "r1"
    repo1.mkdir()
    assert cli.main([
        "init-run", "--repo", str(repo1), "--root-agent", "codex",
        "--goal", "explicit thread", "--thread-id", tid,
    ]) == 0
    p1 = json.loads(capsys.readouterr().out)
    assert p1["daemon"]["started"] is True
    assert calls[-1] == (p1["run_id"], True, True, tid)

    repo2 = tmp_path / "r2"
    repo2.mkdir()
    monkeypatch.setenv("CODEX_THREAD_ID", tid)
    assert cli.main([
        "init-run", "--repo", str(repo2), "--root-agent", "codex",
        "--goal", "env thread",
    ]) == 0
    p2 = json.loads(capsys.readouterr().out)
    assert p2["daemon"]["started"] is True
    assert calls[-1] == (p2["run_id"], True, True, None)


def test_cli_auto_skips_without_reliable_hints(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys) -> None:
    called = False

    def fail_if_called(monitor, args):
        nonlocal called
        called = True
        return {"started": True}

    monkeypatch.setattr(daemon, "start_service", fail_if_called)

    # Non-codex root must ignore CODEX_THREAD_ID and never guess a PID.
    monkeypatch.setenv("CODEX_THREAD_ID", str(uuid.uuid4()))
    repo1 = tmp_path / "r1"
    repo1.mkdir()
    assert cli.main([
        "init-run", "--repo", str(repo1), "--root-agent", "antigravity", "--goal", "no pid",
    ]) == 0
    p1 = json.loads(capsys.readouterr().out)
    assert p1["daemon"]["started"] is False
    assert p1["daemon"]["reason"] == "no_binding_hint"
    assert p1["daemon"]["recovery"]

    # Codex root without thread or host_pid also skips cleanly.
    monkeypatch.delenv("CODEX_THREAD_ID", raising=False)
    repo2 = tmp_path / "r2"
    repo2.mkdir()
    assert cli.main([
        "init-run", "--repo", str(repo2), "--root-agent", "codex", "--goal", "no hints",
    ]) == 0
    p2 = json.loads(capsys.readouterr().out)
    assert p2["daemon"]["started"] is False
    assert p2["daemon"]["reason"] == "no_binding_hint"
    assert not called


def test_cli_auto_skips_inside_baton_node(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    monkeypatch.setenv("BATON_NODE_ID", "n-child")
    monkeypatch.setattr(daemon, "start_service", lambda m, a: pytest.fail("must not auto-arm inside child node"))

    rc = cli.main([
        "init-run", "--repo", str(repo), "--root-agent", "antigravity",
        "--goal", "nested", "--host-pid", "4242",
    ])
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["daemon"]["started"] is False
    assert payload["daemon"]["reason"] == "inside_baton_node"
    assert payload["daemon"]["recovery"]


def test_cli_auto_bind_failure_returns_success_with_recovery(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()

    def broken_start(monitor, args):
        assert args.auto_bind is True
        raise ValueError("Host process is not running")

    monkeypatch.setattr(daemon, "start_service", broken_start)
    rc = cli.main([
        "init-run", "--repo", str(repo), "--root-agent", "antigravity",
        "--goal", "dead pid", "--host-pid", "999999",
    ])
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    assert "daemon_error" not in payload
    assert payload["daemon"]["started"] is False
    assert payload["daemon"]["reason"] == "bind_failed"
    assert payload["daemon"]["error"] == "Host process is not running"
    assert payload["daemon"]["recovery"]
    assert payload["run_id"] == load_active_session(repo).run_id


def test_cli_no_daemon_explicit_skip_and_daemon_strict(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys) -> None:
    repo1 = tmp_path / "r1"
    repo1.mkdir()
    monkeypatch.setattr(daemon, "start_service", lambda m, a: pytest.fail("must skip with --no-daemon"))
    rc = cli.main([
        "init-run", "--repo", str(repo1), "--root-agent", "antigravity",
        "--goal", "opt out", "--no-daemon", "--host-pid", "4242",
    ])
    assert rc == 0
    p1 = json.loads(capsys.readouterr().out)
    assert p1["daemon"] == {"started": False, "mode": "disabled", "reason": "disabled"}

    repo2 = tmp_path / "r2"
    repo2.mkdir()
    seen: list[bool] = []

    def strict_fail(monitor, args):
        seen.append(args.auto_bind)
        raise ValueError("Bind a Codex turn or use --host-pid for a long-lived host")

    monkeypatch.setattr(daemon, "start_service", strict_fail)
    rc2 = cli.main([
        "init-run", "--repo", str(repo2), "--root-agent", "codex",
        "--goal", "strict fail", "--daemon",
    ])
    assert rc2 == 1
    p2 = json.loads(capsys.readouterr().out)
    assert seen == [False]
    assert "daemon_error" in p2
    assert p2["recovery"]
    assert p2["run_id"] == load_active_session(repo2).run_id


def test_mcp_init_run_auto_opt_out_and_strict(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    tid = str(uuid.uuid4())
    seen: list[tuple[str, bool, bool, int | None, str | None, int]] = []

    def fake_start(monitor, args):
        seen.append((monitor.run_id, args.takeover, args.auto_bind, args.host_pid, args.thread_id, args.max_turns))
        return {"started": True}

    monkeypatch.setattr(daemon, "start_service", fake_start)

    # 1. Auto with explicit host_pid
    repo1 = tmp_path / "m1"
    repo1.mkdir()
    res1 = _call_mcp_init(BatonMCPServer(repo1), {"goal": "mcp auto", "host_pid": 4242})
    assert res1["isError"] is False
    p1 = json.loads(res1["content"][0]["text"])
    assert p1["daemon"] == {"started": True}
    assert seen[-1] == (p1["run_id"], True, True, 4242, None, 3)

    # 2. Auto with codex + thread_id
    repo2 = tmp_path / "m2"
    repo2.mkdir()
    res2 = _call_mcp_init(BatonMCPServer(repo2), {"goal": "mcp codex", "root_agent": "codex", "thread_id": tid})
    assert res2["isError"] is False
    p2 = json.loads(res2["content"][0]["text"])
    assert p2["daemon"] == {"started": True}
    assert seen[-1] == (p2["run_id"], True, True, None, tid, 3)

    # 3. Explicit daemon=False skips even with host_pid
    repo3 = tmp_path / "m3"
    repo3.mkdir()
    before = len(seen)
    res3 = _call_mcp_init(BatonMCPServer(repo3), {"goal": "mcp skip", "daemon": False, "host_pid": 4242})
    assert res3["isError"] is False
    p3 = json.loads(res3["content"][0]["text"])
    assert p3["daemon"] == {"started": False, "mode": "disabled", "reason": "disabled"}
    assert len(seen) == before

    # 4. Explicit daemon=True strict error preserves run_id to avoid duplicate runs
    repo4 = tmp_path / "m4"
    repo4.mkdir()
    monkeypatch.setattr(daemon, "start_service", lambda m, a: (_ for _ in ()).throw(ValueError("bad binding")))
    res4 = _call_mcp_init(BatonMCPServer(repo4), {"goal": "mcp strict", "daemon": True})
    assert res4["isError"] is True
    p4 = json.loads(res4["content"][0]["text"])
    assert p4["daemon_error"] == "bad binding"
    assert p4["recovery"]
    assert p4["run_id"] == load_active_session(repo4).run_id


@pytest.mark.parametrize(
    "bad_args",
    [
        {"goal": "x", "daemon": "yes"},
        {"goal": "x", "daemon": 1},
        {"goal": "x", "host_pid": 1},
        {"goal": "x", "host_pid": 0},
        {"goal": "x", "host_pid": True},
        {"goal": "x", "host_pid": "42"},
        {"goal": "x", "thread_id": "not-a-uuid"},
        {"goal": "x", "thread_id": 123},
        {"goal": "x", "turn_id": "not-a-uuid"},
        {"goal": "x", "turn_id": ""},
    ],
)
def test_mcp_init_run_validates_monitor_args_before_creating_run(
    tmp_path: Path, bad_args: dict[str, Any]
) -> None:
    repo = tmp_path / "invalid"
    repo.mkdir()
    res = _call_mcp_init(BatonMCPServer(repo), bad_args)
    assert res["isError"] is True
    assert not (repo / ".baton").exists()
    assert not (repo / ".git").exists()
