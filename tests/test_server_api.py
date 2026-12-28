from __future__ import annotations

import json
import subprocess
from pathlib import Path

from fastapi.testclient import TestClient

from baton.server import create_app


def _git(repo: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", *args],
        cwd=str(repo),
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=True,
    )
    return proc.stdout.strip()


def _init_temp_repo(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-b", "main")
    _git(repo, "config", "user.name", "Test Bot")
    _git(repo, "config", "user.email", "test@baton.local")
    (repo / "src").mkdir()
    (repo / "src" / "app.py").write_text("V = 1\n", encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "init")
    return repo


def test_finalize_api_default_cleanup_and_opt_out(tmp_path: Path) -> None:
    from baton.supervisor import TreeRuntime

    repo = _init_temp_repo(tmp_path)
    rt = TreeRuntime(repo)
    client = TestClient(create_app(repo))
    for query, keep in [("", False), ("?cleanup=false", True)]:
        rid = rt.init_run(goal="finalize").run_id
        buf = rt.worktrees.buffer_dir(rid, "root")
        url = f"/api/runs/{rid}/finalize"
        assert client.post(url).status_code == 400
        assert buf.exists()
        _git(buf, "commit", "--allow-empty", "-m", "verified")
        response = client.post(url + query)
        assert response.status_code == 200, response.text
        assert buf.exists() == keep


def test_gui_static_and_full_rest_ws_lifecycle(tmp_path: Path) -> None:
    repo = _init_temp_repo(tmp_path)
    app = create_app(repo)
    client = TestClient(app)

    # 1. Static HTML/CSS/JS served cleanly
    r_index = client.get("/")
    assert r_index.status_code == 200
    assert "Baton" in r_index.text
    assert client.get("/static/styles.css").status_code == 200
    assert client.get("/static/app.js").status_code == 200

    # 2. Create Run & bind Entry Root Agent (writes .baton/active_session.json)
    r_create = client.post(
        "/api/runs",
        json={
            "goal": "Verify Stage 2 Parallel GUI",
            "root_agent": "antigravity",
            "workflow_version": "v0.2-gui",
        },
    )
    assert r_create.status_code == 200
    run_id = r_create.json()["handshake"]["run_id"]
    assert (repo / ".baton" / "active_session.json").is_file()

    # 3. Spawn two overlapping siblings -> GUI API flags sibling_overlaps warning
    p1 = json.dumps({"mode": "commit", "file": "src/a.py", "content": "A = 1\n"})
    p2 = json.dumps({"mode": "commit", "file": "src/b.py", "content": "B = 2\n"})
    assert (
        client.post(
            f"/api/runs/{run_id}/nodes/root/spawn",
            json={
                "node_id": "n-s1",
                "role": "leaf",
                "model": "mock",
                "title": "Sibling 1",
                "goal": "Edit src",
                "prompt": p1,
                "allowed_paths": ["src/"],
            },
        ).status_code
        == 200
    )
    assert (
        client.post(
            f"/api/runs/{run_id}/nodes/root/spawn",
            json={
                "node_id": "n-s2",
                "role": "leaf",
                "model": "mock",
                "title": "Sibling 2",
                "goal": "Also edit src",
                "prompt": p2,
                "allowed_paths": ["src/"],
            },
        ).status_code
        == 200
    )

    tree = client.get(f"/api/runs/{run_id}/tree").json()
    by_id = {n["node_id"]: n for n in tree["nodes"]}
    assert "n-s2" in by_id["n-s1"]["sibling_overlaps"]
    assert "n-s1" in by_id["n-s2"]["sibling_overlaps"]

    # 4. Node diff endpoint shows committed patch
    diff_res = client.get(f"/api/runs/{run_id}/nodes/n-s1/diff")
    assert diff_res.status_code == 200
    assert "+A = 1" in diff_res.json()["committed_diff"]

    # 5. Merge n-s1 cleanly, prune n-s2 via control action
    merge_res = client.post(f"/api/runs/{run_id}/nodes/n-s1/merge")
    assert merge_res.status_code == 200
    assert merge_res.json()["status"] == "MERGED"

    ctrl_res = client.post(
        f"/api/runs/{run_id}/nodes/n-s2/control",
        json={"action": "CANCEL", "reason": "gui scissors"},
    )
    assert ctrl_res.status_code == 200
    assert ctrl_res.json()["affected_bottom_up"] == ["n-s2"]

    # 6. WebSocket streams initial snapshot cleanly
    with client.websocket_connect(f"/ws/runs/{run_id}?after_seq=0") as ws:
        msg = ws.receive_json()
        assert msg["type"] == "snapshot"
        assert msg["tree"]["run_id"] == run_id

    # 7. Zero-token demo mock-tree + Codex->V4-Pro handoff + Human Gate + per-model ledger + cleanup
    demo = client.post("/api/demo/mock-tree")
    assert demo.status_code == 200
    demo_tree = demo.json()
    assert len(demo_tree["nodes"]) == 7
    assert len(demo_tree["pending_escalations"]) == 1
    assert "antigravity" in demo_tree["metrics"]["by_model"]
    assert "codex" in demo_tree["metrics"]["by_model"]
    assert "dsh/deepseek-v4-pro" in demo_tree["metrics"]["by_model"]
    assert "dsh" in demo_tree["metrics"]["by_model"]
    demo_nodes = {n["node_id"]: n for n in demo_tree["nodes"]}
    assert demo_nodes["root"]["token_usage"]["total_tokens"] > 0
    assert demo_nodes["n-ui-audit"]["token_usage"]["wasted_tokens"] > 0
    assert len(demo_nodes["n-core"]["handoffs"]) == 1
    assert demo_nodes["n-core"]["handoffs"][0]["from_model"] == "codex"
    assert demo_nodes["n-core"]["handoffs"][0]["to_model"] == "dsh/deepseek-v4-pro"

    # Manual GUI handoff API works on active node
    ho_res = client.post(
        f"/api/runs/{demo_tree['run_id']}/nodes/n-core-2/handoff",
        json={"to_model": "dsh_pro", "to_effort": "high", "reason": "MANUAL_HANDOFF", "note": "upgrade"},
    )
    assert ho_res.status_code == 200
    assert ho_res.json()["node"]["model"] == "dsh/deepseek-v4-pro"

    eid = demo_tree["pending_escalations"][0]["event_id"]
    resolved = client.post(
        f"/api/runs/{demo_tree['run_id']}/escalations/{eid}/resolve",
        json={"decision": "APPROVE_CONTINUE", "note": "reviewed in test"},
    )
    assert resolved.status_code == 200
    assert resolved.json()["pending_escalations"] == []

    # Cleanup removes temporary worktrees/branches while preserving metrics history
    cleanup_res = client.post(f"/api/runs/{demo_tree['run_id']}/cleanup")
    assert cleanup_res.status_code == 200
    assert len(cleanup_res.json()["cleaned_nodes"]) == 7
    assert cleanup_res.json()["tree"]["metrics"]["total_tokens"] > 0

    # 8. Invalid IDs rejected cleanly with HTTP 400
    assert client.get("/api/runs/bad-id/tree").status_code == 400
    assert client.get(f"/api/runs/{run_id}/nodes/../../etc/diff").status_code in (400, 404)

    # 9. DSH audit regressions: L4 mandatory, loopback runtime_url, CSWSH Origin check, resolve guards
    r_l4 = client.post(
        "/api/runs",
        json={
            "goal": "Ensure L4 stays mandatory",
            "human_gate_levels": [],
            "runtime_url": "http://127.0.0.1:18731",
        },
    )
    assert r_l4.status_code == 200
    assert "L4" in r_l4.json()["handshake"]["policy"]["human_gate_levels"]

    # Non-loopback runtime_url rejected
    assert (
        client.post(
            "/api/runs",
            json={"goal": "Bad URL", "runtime_url": "https://evil.example.com"},
        ).status_code
        == 422
    )

    # Re-resolving already resolved escalation returns 404 (idempotency guard)
    assert (
        client.post(
            f"/api/runs/{demo_tree['run_id']}/escalations/{eid}/resolve",
            json={"decision": "DISMISS"},
        ).status_code
        == 404
    )

    # Cross-origin WebSocket rejected (CSWSH defense)
    try:
        with client.websocket_connect(
            f"/ws/runs/{run_id}?after_seq=0",
            headers={"origin": "https://evil.example.com"},
        ):
            raise AssertionError("Cross-origin WebSocket should have been closed")
    except Exception:
        pass
