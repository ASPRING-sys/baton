"""Tests for the zero-dependency MCP JSON-RPC 2.0 stdio server (`atree mcp`)."""

from __future__ import annotations

import io
import json
from pathlib import Path
from typing import Any

import pytest

from agenttree import __version__
from agenttree.config import GlobalConfig, save_global_config
from agenttree.mcp_server import AgentTreeMCPServer


def _parse_responses(raw: str) -> list[dict[str, Any]]:
    return [json.loads(line) for line in raw.splitlines() if line.strip()]


def _tool_payload(resp: dict[str, Any]) -> dict[str, Any]:
    assert "result" in resp, resp
    result = resp["result"]
    assert result["isError"] is False, result
    content = result["content"]
    assert len(content) == 1 and content[0]["type"] == "text"
    return json.loads(content[0]["text"])


def test_initialize_notifications_and_tools_list(tmp_path: Path) -> None:
    server = AgentTreeMCPServer(tmp_path)

    init = server.handle_request({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}})
    assert init is not None
    assert init["id"] == 1
    assert init["result"]["protocolVersion"] == "2024-11-05"
    assert init["result"]["capabilities"] == {"tools": {}}
    assert init["result"]["serverInfo"] == {"name": "agenttree", "version": __version__}

    notif = server.handle_request({"jsonrpc": "2.0", "method": "notifications/initialized"})
    assert notif is None

    ping = server.handle_request({"jsonrpc": "2.0", "id": 2, "method": "ping"})
    assert ping == {"jsonrpc": "2.0", "id": 2, "result": {}}

    listed = server.handle_request({"jsonrpc": "2.0", "id": 3, "method": "tools/list"})
    assert listed is not None
    tools = listed["result"]["tools"]
    expected_names = {
        "atree_doctor",
        "atree_init_run",
        "atree_tree",
        "atree_spawn",
        "atree_merge",
        "atree_handoff",
        "atree_resume",
        "atree_report",
        "atree_prune",
    }
    names = {t["name"] for t in tools}
    assert names == expected_names
    assert len(tools) == 9
    for tool in tools:
        assert isinstance(tool["description"], str) and tool["description"]
        schema = tool["inputSchema"]
        assert schema["type"] == "object"
        assert isinstance(schema["properties"], dict)
        assert isinstance(schema["required"], list)

    unknown = server.handle_request({"jsonrpc": "2.0", "id": 4, "method": "no/such"})
    assert unknown is not None
    assert unknown["error"]["code"] == -32601

    bad_call = server.handle_request(
        {
            "jsonrpc": "2.0",
            "id": 5,
            "method": "tools/call",
            "params": {"name": "atree_unknown_tool", "arguments": {}},
        }
    )
    assert bad_call is not None
    assert bad_call["result"]["isError"] is True


def test_mcp_end_to_end_stdio_workflow(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    cfg_path = tmp_path / "global" / "config.yaml"
    monkeypatch.setenv("ATREE_CONFIG_PATH", str(cfg_path))
    save_global_config(GlobalConfig(auto_init_git=True, max_depth=4), cfg_path)

    repo = tmp_path / "fresh_project"
    repo.mkdir()
    assert not (repo / ".git").exists()

    messages: list[dict[str, Any]] = [
        {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}},
        {"jsonrpc": "2.0", "method": "notifications/initialized"},
        {"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
        {
            "jsonrpc": "2.0",
            "id": 3,
            "method": "tools/call",
            "params": {"name": "atree_doctor", "arguments": {}},
        },
        {
            "jsonrpc": "2.0",
            "id": 4,
            "method": "tools/call",
            "params": {
                "name": "atree_init_run",
                "arguments": {
                    "goal": "MCP zero-friction bootstrap in empty dir",
                    "root_agent": "codex",
                    "workflow_version": "v0.5-chat-first",
                },
            },
        },
        {
            "jsonrpc": "2.0",
            "id": 5,
            "method": "tools/call",
            "params": {
                "name": "atree_spawn",
                "arguments": {
                    "node_id": "n-mcp-hello",
                    "role": "leaf",
                    "model": "mock",
                    "title": "Create hello module",
                    "goal": "Write hello.py",
                    "allowed_paths": ["hello.py"],
                    "prompt": json.dumps(
                        {"mode": "write_only", "file": "hello.py", "content": "MSG = 'hi'\n"}
                    ),
                },
            },
        },
        {
            "jsonrpc": "2.0",
            "id": 6,
            "method": "tools/call",
            "params": {
                "name": "atree_merge",
                "arguments": {"child_node_id": "n-mcp-hello"},
            },
        },
        {
            "jsonrpc": "2.0",
            "id": 7,
            "method": "tools/call",
            "params": {"name": "atree_tree", "arguments": {}},
        },
        {
            "jsonrpc": "2.0",
            "id": 8,
            "method": "tools/call",
            "params": {"name": "atree_report", "arguments": {}},
        },
    ]
    stdin = io.StringIO("\n".join(json.dumps(m) for m in messages) + "\n")
    stdout = io.StringIO()
    server = AgentTreeMCPServer(repo)
    rc = server.serve_stdio(stdin=stdin, stdout=stdout)
    assert rc == 0

    responses = _parse_responses(stdout.getvalue())
    # notifications/initialized must not produce a response
    assert [r["id"] for r in responses] == [1, 2, 3, 4, 5, 6, 7, 8]
    by_id = {r["id"]: r for r in responses}

    assert by_id[1]["result"]["serverInfo"]["name"] == "agenttree"
    assert {t["name"] for t in by_id[2]["result"]["tools"]} >= {
        "atree_doctor",
        "atree_init_run",
        "atree_spawn",
        "atree_merge",
        "atree_tree",
        "atree_report",
    }

    doctor = _tool_payload(by_id[3])
    assert doctor["agenttree_version"] == __version__
    assert doctor["is_git_repo"] is False
    assert doctor["active_session"] is None

    handshake = _tool_payload(by_id[4])
    run_id = handshake["run_id"]
    assert handshake["root_agent"] == "codex"
    assert handshake["policy"]["max_depth"] == 4
    assert (repo / ".git").is_dir()

    spawn = _tool_payload(by_id[5])
    assert spawn["node_id"] == "n-mcp-hello"
    assert spawn["exit_code"] == 0

    merge = _tool_payload(by_id[6])
    assert merge["child_node_id"] == "n-mcp-hello"
    assert merge["status"] == "MERGED"

    tree = _tool_payload(by_id[7])
    assert tree["run_id"] == run_id
    node_ids = {n["node_id"] for n in tree["nodes"]}
    assert {"root", "n-mcp-hello"} <= node_ids
    child = next(n for n in tree["nodes"] if n["node_id"] == "n-mcp-hello")
    assert child["status"] == "COMPLETED"

    report = _tool_payload(by_id[8])
    assert report["run_id"] == run_id
    assert report["commits_ahead"] >= 1
    assert report["ready_to_finalize"] is True
    assert "hello.py" in report["diff_stat"]
    assert report["metrics"]["run_id"] == run_id
    assert any(n["node_id"] == "n-mcp-hello" for n in report["pending_escalations"]) is False
