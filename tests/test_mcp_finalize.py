"""Offline tests for MCP `atree_finalize` and post-clear report delivery status."""

from __future__ import annotations

import json
import sys
import types
from pathlib import Path
from typing import Any

import pytest

from baton.handshake import clear_active_session, load_active_session
from baton.mcp_server import BatonMCPServer
from baton.models import ModelKind
from baton.supervisor.runner import TreeRuntime
from baton.worktree import GitWorktreeManager


def _call_tool(server: BatonMCPServer, name: str, arguments: dict[str, Any]) -> dict[str, Any]:
    resp = server.handle_request(
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": name, "arguments": arguments},
        }
    )
    assert resp is not None and "result" in resp
    return resp["result"]


def _payload(result: dict[str, Any]) -> dict[str, Any]:
    assert result["isError"] is False, result
    return json.loads(result["content"][0]["text"])


def _mock_finalize(monkeypatch: pytest.MonkeyPatch, fn: Any) -> None:
    try:
        import baton.finalization as mod
    except ModuleNotFoundError:
        mod = types.ModuleType("baton.finalization")
        monkeypatch.setitem(sys.modules, "baton.finalization", mod)
    monkeypatch.setattr(mod, "finalize", fn, raising=False)


def _fake_session(run_id: str) -> Any:
    return types.SimpleNamespace(run_id=run_id)


def test_finalize_schema_hides_verify_cmd_and_requires_confirmation(tmp_path: Path) -> None:
    server = BatonMCPServer(tmp_path)
    listed = server.handle_request({"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
    assert listed is not None
    tool = next(t for t in listed["result"]["tools"] if t["name"] == "atree_finalize")
    schema = tool["inputSchema"]
    assert schema["required"] == ["run_id", "confirmed"]
    assert schema["additionalProperties"] is False
    assert "verify_cmd" not in schema["properties"]
    assert schema["properties"]["confirmed"]["type"] == "boolean"
    assert schema["properties"]["confirmed"]["const"] is True


@pytest.mark.parametrize(
    "bad_args",
    [
        {"run_id": "run-1"},
        {"run_id": "run-1", "confirmed": False},
        {"run_id": "run-1", "confirmed": 1},
        {"run_id": "run-1", "confirmed": "true"},
        {"confirmed": True},
        {"run_id": "", "confirmed": True},
        {"run_id": "   ", "confirmed": True},
        {"run_id": " run-1 ", "confirmed": True},
        {"run_id": 123, "confirmed": True},
        {"run_id": "run-1", "confirmed": True, "verify_cmd": "pytest"},
        {"run_id": "run-1", "confirmed": True, "unknown_flag": True},
        {"run_id": "run-1", "confirmed": True, "push": 1},
        {"run_id": "run-1", "confirmed": True, "push": "true"},
        {"run_id": "run-1", "confirmed": True, "release": None},
        {"run_id": "run-1", "confirmed": True, "cleanup": "yes"},
        {"run_id": "run-1", "confirmed": True, "detach": 0},
        {"run_id": "run-1", "confirmed": True, "resume_delivery": "false"},
        {"run_id": "run-1", "confirmed": True, "tag": 42},
        {"run_id": "run-1", "confirmed": True, "tag": "   "},
    ],
)
def test_finalize_validation_rejects_bad_confirmed_types_and_unknown_args(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    bad_args: dict[str, Any],
) -> None:
    called = False

    def fake_finalize(*args: Any, **kwargs: Any) -> dict[str, Any]:
        nonlocal called
        called = True
        return {"run_id": "run-1"}

    _mock_finalize(monkeypatch, fake_finalize)
    monkeypatch.setattr("baton.mcp_server.load_active_session", lambda _repo: _fake_session("run-1"))

    result = _call_tool(BatonMCPServer(tmp_path), "atree_finalize", bad_args)
    assert result["isError"] is True
    assert called is False


def test_finalize_authorization_requires_matching_active_session_unless_resume_delivery(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[tuple[str, dict[str, Any]]] = []

    def fake_finalize(rt: Any, run_id: str, **kwargs: Any) -> dict[str, Any]:
        calls.append((run_id, kwargs))
        return {"run_id": run_id, "status": "resumed"}

    _mock_finalize(monkeypatch, fake_finalize)
    server = BatonMCPServer(tmp_path)

    # No active session: normal finalize rejected, resume_delivery allowed.
    monkeypatch.setattr("baton.mcp_server.load_active_session", lambda _repo: None)
    blocked = _call_tool(server, "atree_finalize", {"run_id": "run-1", "confirmed": True})
    assert blocked["isError"] is True
    assert calls == []

    resumed = _call_tool(
        server,
        "atree_finalize",
        {"run_id": "run-1", "confirmed": True, "resume_delivery": True},
    )
    assert _payload(resumed) == {"run_id": "run-1", "status": "resumed"}
    assert len(calls) == 1
    assert calls[0][0] == "run-1"
    assert calls[0][1]["resume_delivery"] is True
    assert calls[0][1]["verify_cmd"] is None

    # Active session mismatch: normal finalize rejected, resume_delivery allowed.
    monkeypatch.setattr("baton.mcp_server.load_active_session", lambda _repo: _fake_session("run-active"))
    mismatch = _call_tool(server, "atree_finalize", {"run_id": "run-other", "confirmed": True})
    assert mismatch["isError"] is True
    assert len(calls) == 1

    resumed_other = _call_tool(
        server,
        "atree_finalize",
        {"run_id": "run-other", "confirmed": True, "resume_delivery": True},
    )
    assert _payload(resumed_other)["run_id"] == "run-other"
    assert len(calls) == 2
    assert calls[1][0] == "run-other"


def test_finalize_dispatches_to_shared_finalize_with_defaults_and_options(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured: list[tuple[Any, str, dict[str, Any]]] = []

    def fake_finalize(rt: Any, run_id: str, **kwargs: Any) -> dict[str, Any]:
        captured.append((rt, run_id, kwargs))
        return {"run_id": run_id, "delivery": {"step": "done"}}

    _mock_finalize(monkeypatch, fake_finalize)
    monkeypatch.setattr("baton.mcp_server.load_active_session", lambda _repo: _fake_session("run-1"))
    server = BatonMCPServer(tmp_path)

    res_default = _call_tool(server, "atree_finalize", {"run_id": "run-1", "confirmed": True})
    assert _payload(res_default) == {"run_id": "run-1", "delivery": {"step": "done"}}
    rt0, rid0, kw0 = captured[0]
    assert isinstance(rt0, TreeRuntime)
    assert rt0.repo_root == tmp_path.resolve()
    assert rid0 == "run-1"
    assert kw0 == {
        "tag": None,
        "push": False,
        "release": False,
        "cleanup": True,
        "verify_cmd": None,
        "detach": False,
        "resume_delivery": False,
    }

    res_opts = _call_tool(
        server,
        "atree_finalize",
        {
            "run_id": "run-1",
            "confirmed": True,
            "tag": "v1.2.3",
            "push": True,
            "release": True,
            "cleanup": False,
            "detach": True,
        },
    )
    assert _payload(res_opts)["run_id"] == "run-1"
    _, rid1, kw1 = captured[1]
    assert rid1 == "run-1"
    assert kw1 == {
        "tag": "v1.2.3",
        "push": True,
        "release": True,
        "cleanup": False,
        "verify_cmd": None,
        "detach": True,
        "resume_delivery": False,
    }


def test_report_exposes_delivery_status_after_active_session_cleared(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    GitWorktreeManager.ensure_git_repo(repo)
    rt = TreeRuntime(repo)
    hs = rt.init_run(goal="Test report delivery status", root_agent=ModelKind.MOCK)
    run_id = hs.run_id

    with rt.store._write_tx() as conn:
        rt.store._append_event(
            conn,
            run_id=run_id,
            node_id="root",
            event_type="DELIVERY_UPDATED",
            payload={"id": "deliv-1", "step": "pushed", "tag": "v0.1.0"},
        )

    clear_active_session(repo)
    assert load_active_session(repo) is None

    server = BatonMCPServer(repo)
    report = _payload(_call_tool(server, "atree_report", {"run_id": run_id}))
    assert report["run_id"] == run_id
    assert report["delivery"]["id"] == "deliv-1"
    assert report["delivery"]["step"] == "pushed"
    assert report["delivery"]["running"] is False

    no_id = _call_tool(server, "atree_report", {})
    assert no_id["isError"] is True
