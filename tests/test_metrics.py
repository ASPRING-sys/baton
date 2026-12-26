from __future__ import annotations

from agenttree.metrics import (
    NodeTelemetry,
    aggregate_version_trend,
    compute_run_efficiency,
    estimate_tokens_from_bytes,
    estimate_tokens_from_text,
    extract_provider_final_text,
    parse_provider_token_breakdown,
    parse_provider_token_usage,
)
from agenttree.models import EffortLevel, ModelKind


def test_deterministic_token_estimators() -> None:
    assert estimate_tokens_from_text("") == 0
    assert estimate_tokens_from_text("hello world") == 3
    assert estimate_tokens_from_text("树形协作") == 3  # ceil(4 / 1.5)
    assert estimate_tokens_from_bytes(0) == 0
    assert estimate_tokens_from_bytes(350) == 100


def test_compute_run_efficiency_separates_measured_and_counterfactual() -> None:
    records = [
        # Root planning overhead (Antigravity)
        NodeTelemetry(
            run_id="run-20261225-000001",
            node_id="root",
            model=ModelKind.ANTIGRAVITY,
            is_root=True,
            outcome="ACCEPTED",
            prompt_bytes=1400,
            context_bytes=7000,
            output_bytes=1400,
            measured_input_tokens=2400,
            measured_output_tokens=400,
        ),
        # Failed first attempt by DSH (rework / wasted tokens)
        NodeTelemetry(
            run_id="run-20261225-000001",
            node_id="n-dsh1",
            attempt=1,
            model=ModelKind.DSH,
            effort=EffortLevel.LOW,
            outcome="FAILED",
            prompt_bytes=700,
            context_bytes=3500,
            output_bytes=700,
        ),
        # Second attempt succeeded and auto-merged cleanly
        NodeTelemetry(
            run_id="run-20261225-000001",
            node_id="n-dsh1",
            attempt=2,
            model=ModelKind.DSH,
            effort=EffortLevel.HIGH,
            outcome="ACCEPTED",
            prompt_bytes=700,
            context_bytes=3500,
            output_bytes=1400,
            first_pass_auto_merged=True,
            accepted_files_changed=2,
            accepted_lines_changed=60,
        ),
        # Core task accepted by Codex medium
        NodeTelemetry(
            run_id="run-20261225-000001",
            node_id="n-codex1",
            attempt=1,
            model=ModelKind.CODEX,
            effort=EffortLevel.MEDIUM,
            outcome="ACCEPTED",
            prompt_bytes=1400,
            context_bytes=7000,
            output_bytes=2800,
            measured_input_tokens=2200,
            measured_output_tokens=800,
            first_pass_auto_merged=True,
            accepted_files_changed=3,
            accepted_lines_changed=140,
        ),
    ]

    report = compute_run_efficiency(
        records,
        run_id="run-20261225-000001",
        workflow_version="v0.1-kernel",
        repo_code_bytes=70000,
    )

    assert report.total_attempts == 4
    assert report.accepted_attempts == 3
    assert report.rework_attempts == 1
    assert report.measured_token_coverage == 0.5  # 2 of 4 attempts had measured usage
    assert report.wasted_tokens > 0
    assert 0.0 < report.useful_token_ratio < 1.0
    assert report.context_isolation_ratio is not None
    assert report.context_isolation_ratio > 0.9  # 3.5k-7k out of 70k repo
    # 2 auto-merged out of 3 terminal non-root attempts (1 FAILED + 2 ACCEPTED)
    assert report.first_pass_auto_merge_rate == round(2 / 3, 4)
    assert report.dsh_offload_ratio == 0.5  # 1 of 2 non-root accepted tasks
    assert report.flat_codex_counterfactual_cost > report.weighted_quota_cost
    assert report.estimated_quota_saving_ratio is not None
    assert report.estimated_quota_saving_ratio > 0.5


def test_dsh_audit_regressions_in_metrics() -> None:
    # 0-token failed run must NOT report useful_token_ratio == 1.0
    zero_fail = compute_run_efficiency(
        [
            NodeTelemetry(
                run_id="run-20261225-000009",
                node_id="n-x",
                model=ModelKind.CODEX,
                outcome="FAILED",
            )
        ],
        run_id="run-20261225-000009",
        repo_code_bytes=1000,
    )
    assert zero_fail.useful_token_ratio is None
    assert zero_fail.first_pass_auto_merge_rate == 0.0

    # Context bloat (> repo_code_bytes) must stay negative rather than clamped to 0.0
    bloated = compute_run_efficiency(
        [
            NodeTelemetry(
                run_id="run-20261225-000010",
                node_id="n-bloat",
                model=ModelKind.DSH,
                outcome="ACCEPTED",
                context_bytes=2000,
                output_bytes=100,
            )
        ],
        run_id="run-20261225-000010",
        repo_code_bytes=1000,
    )
    assert bloated.context_isolation_ratio == -1.0


def test_by_model_by_node_and_provider_stdout_parser() -> None:
    # Provider stdout parser handles JSON usage, key-value, parenthesized, and absent usage
    assert parse_provider_token_usage('{"usage": {"input_tokens": 1200, "output_tokens": 350}}') == (1200, 350)
    assert parse_provider_token_usage('{"prompt_tokens": 500, "completion_tokens": 120}') == (500, 120)
    assert parse_provider_token_usage("tokens used: 1,500 (input: 1,100, output: 400)") == (1100, 400)
    assert parse_provider_token_usage("input_tokens=800 output_tokens=200") == (800, 200)
    assert parse_provider_token_usage("ordinary stdout with no usage info") == (None, None)

    report = compute_run_efficiency(
        [
            NodeTelemetry(
                run_id="run-20261225-000011",
                node_id="root",
                model=ModelKind.ANTIGRAVITY,
                is_root=True,
                outcome="ACCEPTED",
                measured_input_tokens=1000,
                measured_output_tokens=200,
            ),
            NodeTelemetry(
                run_id="run-20261225-000011",
                node_id="n-dsh1",
                attempt=1,
                model=ModelKind.DSH,
                effort=EffortLevel.LOW,
                outcome="FAILED",
                measured_input_tokens=300,
                measured_output_tokens=100,
            ),
            NodeTelemetry(
                run_id="run-20261225-000011",
                node_id="n-dsh1",
                attempt=2,
                model=ModelKind.DSH,
                effort=EffortLevel.HIGH,
                outcome="ACCEPTED",
                measured_input_tokens=300,
                measured_output_tokens=100,
            ),
        ],
        run_id="run-20261225-000011",
        repo_code_bytes=10000,
    )
    assert set(report.by_model.keys()) == {"antigravity", "dsh"}
    assert report.by_model["antigravity"].total_tokens == 1200
    assert report.by_model["antigravity"].token_share == 0.6
    assert report.by_model["dsh"].total_tokens == 800
    assert report.by_model["dsh"].wasted_tokens == 400
    assert report.by_node["n-dsh1"].total_tokens == 800
    assert report.by_node["n-dsh1"].wasted_tokens == 400
    assert report.by_node["n-dsh1"].rework_attempts == 1
    assert report.by_node["n-dsh1"].is_measured is True


def test_aggregate_version_trend_orders_versions() -> None:
    r1 = compute_run_efficiency(
        [
            NodeTelemetry(
                run_id="run-20261225-000001",
                node_id="n-a",
                model=ModelKind.CODEX,
                effort=EffortLevel.HIGH,
                outcome="ACCEPTED",
                context_bytes=35000,
                output_bytes=3500,
                first_pass_auto_merged=False,
            )
        ],
        run_id="run-20261225-000001",
        workflow_version="v0.1",
        repo_code_bytes=70000,
    )
    r2 = compute_run_efficiency(
        [
            NodeTelemetry(
                run_id="run-20261225-000002",
                node_id="n-a",
                model=ModelKind.DSH,
                effort=EffortLevel.HIGH,
                outcome="ACCEPTED",
                context_bytes=7000,
                output_bytes=3500,
                first_pass_auto_merged=True,
            )
        ],
        run_id="run-20261225-000002",
        workflow_version="v0.2",
        repo_code_bytes=70000,
    )

    trend = aggregate_version_trend([r2, r1])
    assert [row["workflow_version"] for row in trend] == ["v0.1", "v0.2"]
    assert trend[1]["avg_weighted_cost_per_task"] < trend[0]["avg_weighted_cost_per_task"]
    assert trend[1]["avg_context_isolation_ratio"] > trend[0]["avg_context_isolation_ratio"]


def test_parse_provider_token_breakdown_codex_turn_completed() -> None:
    stdout = "\n".join(
        [
            '{"type": "thread.started", "thread_id": "t1"}',
            '{"type": "item.completed", "item": {"type": "agent_message", "text": "Done."}}',
            '{"type": "turn.completed", "usage": '
            '{"input_tokens": 1000, "cached_input_tokens": 400, "output_tokens": 150}}',
        ]
    )
    assert parse_provider_token_breakdown(stdout) == (1000, 150, 400)
    # Codex input_tokens already includes cached_input_tokens; totals must not double-count.
    assert parse_provider_token_usage(stdout) == (1000, 150)
    assert extract_provider_final_text(stdout) == "Done."


def test_parse_provider_token_breakdown_claude_cache_tokens() -> None:
    stdout = (
        '{"type": "result", "subtype": "success", "result": "Claude reply", '
        '"usage": {"input_tokens": 100, "output_tokens": 50, '
        '"cache_read_input_tokens": 700, "cache_creation_input_tokens": 200}}'
    )
    assert parse_provider_token_breakdown(stdout) == (1000, 50, 700)
    assert extract_provider_final_text(stdout) == "Claude reply"


def test_parse_provider_token_breakdown_gemini_qwen_stats_models() -> None:
    stdout = (
        '{"response": "Gemini reply", "stats": {"models": {'
        '"gemini-2.5-pro": {"tokens": {"prompt": 500, "candidates": 120, "cached": 300}}, '
        '"gemini-2.5-flash": {"tokens": {"prompt": 200, "candidates": 30, "cached": 50}}'
        "}}}"
    )
    assert parse_provider_token_breakdown(stdout) == (700, 150, 350)
    assert extract_provider_final_text(stdout) == "Gemini reply"

    qwen_stdout = (
        '{"response": "Qwen reply", "stats": {"models": {'
        '"qwen3-coder": {"tokens": {"prompt": 900, "candidates": 250, "cached": 100}}'
        "}}}"
    )
    assert parse_provider_token_breakdown(qwen_stdout) == (900, 250, 100)
    assert extract_provider_final_text(qwen_stdout) == "Qwen reply"


def test_extract_provider_final_text_preserves_plain_and_dsh() -> None:
    assert extract_provider_final_text("plain output") == "plain output"
    assert extract_provider_final_text('{"output": "mock json"}') == '{"output": "mock json"}'

    dsh_stdout = "\n".join(
        [
            '{"type": "thinking", "text": "hidden reasoning"}',
            '{"type": "text", "text": "partial"}',
            '{"type": "final", "text": "final answer"}',
        ]
    )
    assert extract_provider_final_text(dsh_stdout) == "final answer"
