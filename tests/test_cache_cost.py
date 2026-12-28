from __future__ import annotations

import json
import re
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace

import pytest

from baton import cli
from baton.metrics import (
    NodeTelemetry,
    compute_run_efficiency,
    estimate_run_costs,
    load_token_rates,
    parse_provider_token_breakdown,
    parse_token_rates,
)
from baton.models import EffortLevel, ModelKind, NodeRole, NodeStatus


def test_per_model_cache_breakdown_compatible_and_zero_input() -> None:
    report = compute_run_efficiency(
        [
            NodeTelemetry(
                run_id="run-20261227-100001",
                node_id="n-c1",
                attempt=1,
                model=ModelKind.CODEX,
                effort=EffortLevel.MEDIUM,
                outcome="ACCEPTED",
                measured_input_tokens=1000,
                measured_output_tokens=200,
                measured_cache_read_tokens=400,
            ),
            NodeTelemetry(
                run_id="run-20261227-100001",
                node_id="n-c2",
                attempt=1,
                model=ModelKind.CODEX,
                effort=EffortLevel.MEDIUM,
                outcome="ACCEPTED",
                measured_input_tokens=2000,
                measured_output_tokens=300,
                measured_cache_read_tokens=1100,
            ),
            NodeTelemetry(
                run_id="run-20261227-100001",
                node_id="n-z1",
                attempt=1,
                model=ModelKind.CLAUDE,
                outcome="ACCEPTED",
                measured_input_tokens=0,
                measured_output_tokens=0,
                measured_cache_read_tokens=0,
            ),
        ],
        run_id="run-20261227-100001",
    )

    codex = report.by_model["codex"]
    assert codex.input_tokens == 3000
    assert codex.output_tokens == 500
    assert codex.total_tokens == 3500
    assert codex.cached_input_tokens == 1500
    assert codex.uncached_input_tokens == 1500
    assert codex.cache_hit_ratio == 0.5

    claude = report.by_model["claude"]
    assert claude.input_tokens == 0
    assert claude.cached_input_tokens == 0
    assert claude.uncached_input_tokens == 0
    assert claude.cache_hit_ratio is None

    # Global report semantics preserved
    assert report.cached_input_tokens == 1500
    assert report.uncached_input_tokens == 1500
    assert report.cache_hit_ratio == 0.5


def test_per_model_cache_breakdown_mixed_providers_preserves_compatible_model() -> None:
    agy_stream = (
        '{"event":"result","result":{"status":"SUCCESS","response":"ok","usage":'
        '{"input_tokens":1000,"output_tokens":100,"cache_read_tokens":3000}}}\n'
    )
    dsh_stream = (
        '{"type":"status","phase":"step_end","usage":{"inputTokens":1200,"outputTokens":300}}\n'
    )
    assert parse_provider_token_breakdown(agy_stream) == (1000, 100, 3000)
    assert parse_provider_token_breakdown(dsh_stream) == (1200, 300, None)

    report = compute_run_efficiency(
        [
            NodeTelemetry(
                run_id="run-20261227-100002",
                node_id="n-agy",
                model=ModelKind.ANTIGRAVITY,
                outcome="ACCEPTED",
                measured_input_tokens=1000,
                measured_output_tokens=100,
                measured_cache_read_tokens=3000,
            ),
            NodeTelemetry(
                run_id="run-20261227-100002",
                node_id="n-codex",
                model=ModelKind.CODEX,
                outcome="ACCEPTED",
                measured_input_tokens=10000,
                measured_output_tokens=500,
                measured_cache_read_tokens=2000,
            ),
            NodeTelemetry(
                run_id="run-20261227-100002",
                node_id="n-dsh",
                model=ModelKind.DSH,
                outcome="ACCEPTED",
                measured_input_tokens=1200,
                measured_output_tokens=300,
                measured_cache_read_tokens=None,
            ),
        ],
        run_id="run-20261227-100002",
    )

    # Global semantics unchanged: incompatible agy + missing dsh -> global cache_hit_ratio None
    assert report.total_tokens == 13100
    assert report.cached_input_tokens == 5000
    assert report.uncached_input_tokens == 9200
    assert report.cache_hit_ratio is None

    # Compatible model keeps its own cache split even when other providers are incompatible/missing
    codex = report.by_model["codex"]
    assert codex.cached_input_tokens == 2000
    assert codex.uncached_input_tokens == 8000
    assert codex.cache_hit_ratio == 0.2

    # Incompatible and missing models have nullable per-model cache fields
    agy = report.by_model["antigravity"]
    assert agy.input_tokens == 1000
    assert agy.output_tokens == 100
    assert agy.cached_input_tokens is None
    assert agy.uncached_input_tokens is None
    assert agy.cache_hit_ratio is None

    dsh = report.by_model["dsh"]
    assert dsh.cached_input_tokens is None
    assert dsh.uncached_input_tokens is None
    assert dsh.cache_hit_ratio is None


def test_per_model_cache_nullable_on_estimated_or_partial_same_model() -> None:
    report = compute_run_efficiency(
        [
            # Estimated input (not measured) -> nullable even if cache_read=0
            NodeTelemetry(
                run_id="run-20261227-100003",
                node_id="n-est",
                model=ModelKind.GEMINI,
                outcome="ACCEPTED",
                prompt_bytes=700,
                output_bytes=350,
                measured_cache_read_tokens=0,
            ),
            # Same model with one incompatible attempt and one compatible attempt
            NodeTelemetry(
                run_id="run-20261227-100003",
                node_id="n-q1",
                attempt=1,
                model=ModelKind.QWEN,
                outcome="FAILED",
                measured_input_tokens=500,
                measured_output_tokens=100,
                measured_cache_read_tokens=800,
            ),
            NodeTelemetry(
                run_id="run-20261227-100003",
                node_id="n-q1",
                attempt=2,
                model=ModelKind.QWEN,
                outcome="ACCEPTED",
                measured_input_tokens=5000,
                measured_output_tokens=200,
                measured_cache_read_tokens=1000,
            ),
            # Same model with one missing cache attempt and one compatible attempt
            NodeTelemetry(
                run_id="run-20261227-100003",
                node_id="n-k1",
                attempt=1,
                model=ModelKind.KIMI,
                outcome="ACCEPTED",
                measured_input_tokens=1000,
                measured_output_tokens=100,
                measured_cache_read_tokens=400,
            ),
            NodeTelemetry(
                run_id="run-20261227-100003",
                node_id="n-k2",
                attempt=1,
                model=ModelKind.KIMI,
                outcome="ACCEPTED",
                measured_input_tokens=1000,
                measured_output_tokens=100,
                measured_cache_read_tokens=None,
            ),
        ],
        run_id="run-20261227-100003",
    )

    for key in ("gemini", "qwen", "kimi"):
        b = report.by_model[key]
        assert b.cached_input_tokens is None
        assert b.uncached_input_tokens is None
        assert b.cache_hit_ratio is None


@pytest.mark.parametrize(
    ("raw_text", "expected_fragment"),
    [
        ("{bad json", "Invalid JSON"),
        ("[]", "must be a JSON object"),
        ('{"": {"input": 1, "cached_input": 0.5, "output": 2}}', "Invalid model key"),
        ('{" codex": {"input": 1, "cached_input": 0.5, "output": 2}}', "Invalid model key"),
        ('{"codex": 1.5}', "must be a JSON object"),
        ('{"codex": {"input": 1, "output": 2}}', "missing required field(s): cached_input"),
        (
            '{"codex": {"input": 1, "cached_input": 0.5, "output": 2, "extra": 3}}',
            "unexpected field(s): extra",
        ),
        ('{"codex": {"input": -1, "cached_input": 0.5, "output": 2}}', "finite nonnegative"),
        ('{"codex": {"input": NaN, "cached_input": 0.5, "output": 2}}', "Non-finite"),
        ('{"codex": {"input": Infinity, "cached_input": 0.5, "output": 2}}', "Non-finite"),
        ('{"codex": {"input": -Infinity, "cached_input": 0.5, "output": 2}}', "Non-finite"),
        ('{"codex": {"input": true, "cached_input": 0.5, "output": 2}}', "got bool"),
        ('{"codex": {"input": "1.0", "cached_input": 0.5, "output": 2}}', "got str"),
        ('{"codex": {"input": null, "cached_input": 0.5, "output": 2}}', "got NoneType"),
    ],
)
def test_load_token_rates_strict_validation(
    tmp_path: Path, raw_text: str, expected_fragment: str
) -> None:
    rates_file = tmp_path / "rates.json"
    rates_file.write_text(raw_text, encoding="utf-8")
    with pytest.raises(ValueError, match=re.escape(expected_fragment)):
        load_token_rates(rates_file)


def test_load_token_rates_missing_file(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="Failed to read rates file"):
        load_token_rates(tmp_path / "does-not-exist.json")


def test_estimate_run_costs_strict_and_never_mixes_quota() -> None:
    report = compute_run_efficiency(
        [
            # Valid measured matching row
            NodeTelemetry(
                run_id="run-20261227-100004",
                node_id="n-codex",
                model=ModelKind.CODEX,
                effort=EffortLevel.HIGH,
                outcome="ACCEPTED",
                measured_input_tokens=1_000_000,
                measured_output_tokens=200_000,
                measured_cache_read_tokens=400_000,
            ),
            # Incompatible cache (> input) -> must NOT be priced even if rate exists
            NodeTelemetry(
                run_id="run-20261227-100004",
                node_id="n-agy",
                model=ModelKind.ANTIGRAVITY,
                outcome="ACCEPTED",
                measured_input_tokens=100_000,
                measured_output_tokens=10_000,
                measured_cache_read_tokens=300_000,
            ),
            # Valid measured row, but no rate configured -> must NOT be silently zeroed
            NodeTelemetry(
                run_id="run-20261227-100004",
                node_id="n-claude",
                model=ModelKind.CLAUDE,
                outcome="ACCEPTED",
                measured_input_tokens=500_000,
                measured_output_tokens=100_000,
                measured_cache_read_tokens=200_000,
            ),
            # Output estimated (unmeasured) -> must NOT be priced even if input & cache are measured
            NodeTelemetry(
                run_id="run-20261227-100004",
                node_id="n-gemini",
                model=ModelKind.GEMINI,
                outcome="ACCEPTED",
                measured_input_tokens=100_000,
                measured_output_tokens=None,
                output_bytes=700,
                measured_cache_read_tokens=50_000,
            ),
        ],
        run_id="run-20261227-100004",
    )

    rates = parse_token_rates(
        {
            "codex": {"input": 2.5, "cached_input": 0.25, "output": 10.0},
            "antigravity": {"input": 3.0, "cached_input": 0.3, "output": 12.0},
            "gemini": {"input": 1.0, "cached_input": 0.1, "output": 4.0},
        }
    )

    quota_before = report.weighted_quota_cost
    cost = estimate_run_costs(report, rates)

    # Weighted quota cost is untouched and separate from USD
    assert report.weighted_quota_cost == quota_before
    assert set(cost.by_model.keys()) == {"codex"}
    codex_cost = cost.by_model["codex"]
    # 600k fresh * $2.5/1M = $1.50; 400k cached * $0.25/1M = $0.10; 200k out * $10/1M = $2.00
    assert codex_cost.uncached_input_usd == 1.5
    assert codex_cost.cached_input_usd == 0.1
    assert codex_cost.output_usd == 2.0
    assert codex_cost.total_usd == 3.6

    # Unpriced models are explicitly tracked; no silent zero and no partial total_usd
    assert cost.unpriced_models == {
        "antigravity": "missing or incompatible cache counters",
        "claude": "no rate configured",
        "gemini": "contains estimated (unmeasured) tokens",
    }
    assert cost.total_usd is None


def test_estimate_run_costs_complete_and_explicit_zero_rate() -> None:
    report = compute_run_efficiency(
        [
            NodeTelemetry(
                run_id="run-20261227-100005",
                node_id="n-codex",
                model=ModelKind.CODEX,
                outcome="ACCEPTED",
                measured_input_tokens=1_000_000,
                measured_output_tokens=100_000,
                measured_cache_read_tokens=500_000,
            ),
            NodeTelemetry(
                run_id="run-20261227-100005",
                node_id="n-dsh",
                model=ModelKind.DSH,
                outcome="ACCEPTED",
                measured_input_tokens=200_000,
                measured_output_tokens=50_000,
                measured_cache_read_tokens=100_000,
            ),
        ],
        run_id="run-20261227-100005",
    )
    rates = parse_token_rates(
        {
            "codex": {"input": 2.0, "cached_input": 0.5, "output": 8.0},
            "dsh": {"input": 0.0, "cached_input": 0.0, "output": 0.0},
        }
    )
    cost = estimate_run_costs(report, rates)
    assert cost.unpriced_models == {}
    assert cost.by_model["codex"].total_usd == 2.05  # 1.0 + 0.25 + 0.8
    assert cost.by_model["dsh"].total_usd == 0.0
    assert cost.total_usd == 2.05


class _FakeConn:
    def execute(self, *_args: object, **_kwargs: object) -> _FakeConn:
        return self

    def fetchall(self) -> list[object]:
        return []


class _FakeStore:
    def __init__(self, run_id: str, records: list[NodeTelemetry]) -> None:
        self._run_id = run_id
        self._records = records

    def get_run_meta(self, run_id: str) -> dict[str, object] | None:
        if run_id != self._run_id:
            return None
        return {"workflow_version": "v0.1", "base_branch": "main"}

    def list_nodes(self, _run_id: str) -> dict[str, object]:
        return {
            "root": SimpleNamespace(
                node_id="root",
                role=NodeRole.ROOT,
                model=ModelKind.ANTIGRAVITY,
                effort=None,
                status=NodeStatus.RUNNING,
                buffer_branch=None,
                terminating=False,
            ),
            "n-codex": SimpleNamespace(
                node_id="n-codex",
                role=NodeRole.LEAF,
                model=ModelKind.CODEX,
                effort=EffortLevel.MEDIUM,
                status=NodeStatus.COMPLETED,
                buffer_branch=None,
                terminating=False,
            ),
        }

    def usage_warnings(self, _run_id: str) -> list[dict]:
        return []

    def list_handoffs(self, _run_id: str) -> list[object]:
        return []

    def list_telemetry(self, _run_id: str) -> list[NodeTelemetry]:
        return list(self._records)

    def pending_merges(self, _run_id: str) -> list[object]:
        return []

    @contextmanager
    def _read_conn(self):
        yield _FakeConn()


class _FakeRuntime:
    def __init__(self, repo_root: Path, run_id: str, records: list[NodeTelemetry]) -> None:
        self.repo_root = repo_root
        self._run_id = run_id
        self._records = records
        self.store = _FakeStore(run_id, records)

    def recovery_actions(self, _run_id: str) -> list[dict]:
        return []

    def delivery_status(self, _run_id: str) -> dict:
        return {}

    def get_run_metrics(self, run_id: str):
        return compute_run_efficiency(self._records, run_id=run_id)

    def get_version_trend(self) -> list[dict[str, object]]:
        return []

    def has_worker(self, _run_id: str, _node_id: str) -> bool:
        return False


def test_cli_report_per_model_cache_split_and_rates(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    run_id = "run-20261227-100006"
    records = [
        NodeTelemetry(
            run_id=run_id,
            node_id="root",
            model=ModelKind.ANTIGRAVITY,
            is_root=True,
            outcome="ACCEPTED",
            measured_input_tokens=1000,
            measured_output_tokens=100,
            measured_cache_read_tokens=3000,
        ),
        NodeTelemetry(
            run_id=run_id,
            node_id="n-codex",
            model=ModelKind.CODEX,
            effort=EffortLevel.MEDIUM,
            outcome="ACCEPTED",
            measured_input_tokens=100_000,
            measured_output_tokens=20_000,
            measured_cache_read_tokens=60_000,
        ),
    ]
    monkeypatch.setattr(cli, "TreeRuntime", lambda repo: _FakeRuntime(Path(repo), run_id, records))

    # 1. Markdown report without --rates: global cache unavailable, codex split still shown
    rc = cli.main(["report", "--repo", str(tmp_path), "--run-id", run_id])
    assert rc == 0
    out_md = capsys.readouterr().out
    assert "Cache Efficiency**: Unavailable" in out_md
    assert "`codex`" in out_md
    assert "cached `60,000`, fresh `40,000`, hit `60.0%`" in out_md
    assert "out `20,000`" in out_md
    assert "`antigravity`" in out_md
    assert "cache split unavailable" in out_md

    # 2. Markdown report with --rates: codex priced, antigravity explicitly unavailable (no silent $0)
    rates_path = tmp_path / "rates.json"
    rates_path.write_text(
        json.dumps(
            {
                "codex": {"input": 2.5, "cached_input": 0.25, "output": 10.0},
                "antigravity": {"input": 3.0, "cached_input": 0.3, "output": 12.0},
            }
        ),
        encoding="utf-8",
    )
    rc = cli.main(
        ["report", "--repo", str(tmp_path), "--run-id", run_id, "--rates", str(rates_path)]
    )
    assert rc == 0
    out_rates_md = capsys.readouterr().out
    # codex: 40k fresh * 2.5/1M = 0.10, 60k cached * 0.25/1M = 0.015, 20k out * 10/1M = 0.20 -> 0.3150
    assert "est. cost `$0.3150` (fresh `$0.1000`, cached `$0.0150`, out `$0.2000`)" in out_rates_md
    assert "est. cost unavailable (missing or incompatible cache counters)" in out_rates_md
    assert "Estimated USD Total**: Unavailable" in out_rates_md

    # 3. JSON report with --rates: separate cost_estimate payload and per-model cache fields
    rc = cli.main(
        [
            "report",
            "--repo",
            str(tmp_path),
            "--run-id",
            run_id,
            "--rates",
            str(rates_path),
            "--json",
        ]
    )
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["metrics"]["by_model"]["codex"]["cached_input_tokens"] == 60_000
    assert payload["metrics"]["by_model"]["codex"]["uncached_input_tokens"] == 40_000
    assert payload["metrics"]["by_model"]["codex"]["cache_hit_ratio"] == 0.6
    assert payload["metrics"]["by_model"]["antigravity"]["cached_input_tokens"] is None
    assert payload["cost_estimate"]["by_model"]["codex"]["total_usd"] == 0.315
    assert "antigravity" not in payload["cost_estimate"]["by_model"]
    assert payload["cost_estimate"]["total_usd"] is None

    # 4. Invalid --rates file fails cleanly with helpful SystemExit message
    bad_rates = tmp_path / "bad_rates.json"
    bad_rates.write_text('{"codex": {"input": -5, "cached_input": 0.1, "output": 1}}', encoding="utf-8")
    with pytest.raises(SystemExit, match="finite nonnegative"):
        cli.main(["report", "--repo", str(tmp_path), "--run-id", run_id, "--rates", str(bad_rates)])
