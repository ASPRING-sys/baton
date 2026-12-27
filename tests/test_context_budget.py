"""Unit tests for DshCommandGuard per-step context budget enforcement."""
import json

from baton.supervisor.dsh_guard import DshCommandGuard


def _tool_call(call_id: str = "c1", tool: str = "read") -> str:
    return json.dumps({"type": "tool_call", "tool": tool, "callId": call_id})


def _step_end(usage: object) -> str:
    return json.dumps({"type": "status", "phase": "step_end", "usage": usage})


def test_cache_and_fresh_tokens_counted_without_output_inflation():
    guard = DshCommandGuard(context_budget=1000)
    assert guard(_tool_call()) is None
    # 600 + 250 + 150 == 1000 (exact boundary), huge outputTokens ignored
    assert guard(_step_end({
        "inputTokens": 600, "cacheReadTokens": 250, "cacheWriteTokens": 150, "outputTokens": 5000,
    })) is None

    assert guard(_tool_call("c2")) is None
    assert guard(_step_end({
        "inputTokens": 400, "cacheReadTokens": 500, "cacheWriteTokens": 101, "outputTokens": 10,
    })) == "context_budget_exceeded:1001/1000"


def test_per_step_reset_and_no_cumulative_sum():
    guard = DshCommandGuard(context_budget=1000)
    for idx in range(3):
        assert guard(_tool_call(f"c{idx}")) is None
        assert guard(_step_end({"inputTokens": 600, "cacheReadTokens": 200})) is None


def test_no_stop_on_completed_final_response():
    guard = DshCommandGuard(context_budget=1000)
    assert guard(_tool_call()) is None
    assert guard(_step_end({"inputTokens": 500})) is None
    # Final response step has no tool_call; exceeding budget must not trigger.
    assert guard(json.dumps({"type": "text", "text": "done"})) is None
    assert guard(_step_end({"inputTokens": 1500, "cacheReadTokens": 200})) is None


def test_disabled_invalid_usage_and_permission_error_preserved():
    for budget in (None, 0, -5):
        guard = DshCommandGuard(context_budget=budget)
        assert guard(_tool_call()) is None
        assert guard(_step_end({"inputTokens": 99999})) is None

    guard = DshCommandGuard(context_budget=500)
    for bad_usage in (None, [], "bad", {"inputTokens": -1}, {"cacheReadTokens": "10"}, {"inputTokens": True}):
        assert guard(_tool_call()) is None
        assert guard(_step_end(bad_usage)) is None

    # Repeated permission error still triggers with context budget enabled.
    err = "PermissionError: [WinError 5] denied"
    assert guard(_tool_call("p1", "pwsh")) is None
    assert guard(json.dumps({"type": "tool_result", "callId": "p1", "result": err})) is None
    assert guard(_tool_call("p2", "pwsh")) is None
    assert guard(json.dumps({"type": "tool_result", "callId": "p2", "result": err})) == (
        "repeated_environment_error:permission"
    )
