"""Replay the shape of DSH JSONL events, including successful wrappers around failed tools."""
import json
import os
from pathlib import Path
import sys
from types import SimpleNamespace

from baton.models import ModelKind, NodeContract, NodeRole, NodeStatus, WriteMode
from baton.supervisor.adapters import PreparedInvocation
from baton.supervisor.dsh_guard import DshCommandGuard
from baton.supervisor.runner import TreeRuntime
from tests.test_bootstrap_runtime import _init_repo


def events(key, result, tool="pwsh"):
    return [
        json.dumps({"type": "tool_call", "tool": tool, "callId": key}),
        json.dumps({"type": "tool_result", "callId": key, "status": "completed", "result": result}),
    ]


def test_guard_ignores_prose_reads_duplicates_and_resets_after_success():
    guard = DshCommandGuard()
    error = "E   PermissionError: [WinError 5] test"
    first = events("a", error)
    lines = [
        "bad json", "[]", json.dumps({"type": "text", "text": error}),
        *events("r", error, "read"), *first, first[-1],
        *events("b", "ok"), *events("c", error),
        *events("d", "ModuleNotFoundError: No module named 'demo'"),
    ]
    assert not any(guard(line) for line in lines)
    call, result = events("e", "ModuleNotFoundError: No module named 'demo'")
    assert guard(call) is None
    assert guard(result) == "repeated_environment_error:missing_module"


def test_repeated_environment_error_stops_live_worker_and_preserves_wip(tmp_path, monkeypatch):
    rt = TreeRuntime(_init_repo(tmp_path))
    rid = rt.init_run(goal="exercise guard").run_id
    lines = [
        json.dumps({"type": "status", "phase": "step_end",
                    "usage": {"inputTokens": 330, "outputTokens": 40, "cacheReadTokens": 70}}),
        *events("a", "PermissionError: [WinError 5] private-test-path"),
        *events("b", "E   PermissionError: [WinError 5] private-test-path"),
    ]
    code = (
        "from pathlib import Path;import time;"
        "Path('work.txt').write_text('preserved');"
        f"print({chr(10).join(lines)!r},flush=True);time.sleep(45)"
    )

    def prepare(node, cwd, prompt):
        assert "Leave builds, tests and verification to the parent" in prompt
        return PreparedInvocation([sys.executable, "-c", code], os.environ.copy(), None, True)

    monkeypatch.setattr("baton.supervisor.runner.get_adapter",
                        lambda _: SimpleNamespace(prepare=prepare))
    node, result = rt.spawn_and_run(
        run_id=rid, parent_id="root", node_id="n-guard", role=NodeRole.LEAF,
        model=ModelKind.DSH_PRO, prompt="Implement a file", timeout_s=12,
        contract=NodeContract(title="guard", goal="guard test", allowed_paths=["work.txt"],
                              write_mode=WriteMode.WORKTREE_WRITE, verify_cmd="python -m pytest"),
    )
    assert node.status == NodeStatus.FAILED and result.exit_code == 125 and not result.timed_out
    assert "repeated_environment_error:permission" in result.stdout_tail
    assert "private-test-path" not in result.stdout_tail
    assert Path(node.worktree_path, "work.txt").read_text() == "preserved"
    assert not rt.store.list_handoffs(rid)
    record, = rt.store.list_telemetry(rid)
    assert (record.measured_input_tokens, record.measured_output_tokens) == (400, 40)

