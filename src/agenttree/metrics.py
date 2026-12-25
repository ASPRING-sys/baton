"""Zero-quota token & quota efficiency telemetry and counterfactual metrics.

Pure, deterministic calculations with zero external API or model calls:
1. Passive telemetry collected during real work (bytes, measured tokens when
   reported by provider CLI, deterministic token estimates, retries/rework,
   and first-pass auto-merge outcomes).
2. Honest separation between measured facts and estimated counterfactuals.
3. Version-over-version trend aggregation to verify whether workflow upgrades
   genuinely improve token efficiency and reduce high-tier quota consumption.
"""

from __future__ import annotations

import math
from collections import defaultdict
from collections.abc import Mapping, Sequence
from datetime import datetime, timezone
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from agenttree.models import EffortLevel, ModelKind

# Configurable relative quota cost weights (normalized so dsh:high == 1.0).
DEFAULT_QUOTA_WEIGHTS: dict[tuple[ModelKind, EffortLevel | None], float] = {
    (ModelKind.CODEX, EffortLevel.LOW): 2.0,
    (ModelKind.CODEX, EffortLevel.MEDIUM): 5.0,
    (ModelKind.CODEX, EffortLevel.HIGH): 10.0,
    (ModelKind.CODEX, EffortLevel.XHIGH): 16.0,
    (ModelKind.CODEX, EffortLevel.MAX): 24.0,
    (ModelKind.CODEX, None): 5.0,
    (ModelKind.ANTIGRAVITY, None): 4.0,
    (ModelKind.DSH, EffortLevel.LOW): 0.3,
    (ModelKind.DSH, EffortLevel.HIGH): 1.0,
    (ModelKind.DSH, EffortLevel.MAX): 2.5,
    (ModelKind.DSH, None): 1.0,
    (ModelKind.MOCK, None): 0.0,
    (ModelKind.HUMAN, None): 0.0,
}

TelemetryOutcome = Literal[
    "ACCEPTED",
    "FAILED",
    "CANCELLED",
    "ROLLED_BACK",
    "IN_PROGRESS",
]


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def estimate_tokens_from_text(text: str) -> int:
    """Deterministic, zero-API token estimator distinguishing CJK and ASCII text."""
    if not text:
        return 0
    cjk_chars = sum(1 for ch in text if "\u4e00" <= ch <= "\u9fff")
    other_chars = len(text) - cjk_chars
    return math.ceil(cjk_chars / 1.5) + math.ceil(other_chars / 4.0)


def estimate_tokens_from_bytes(num_bytes: int) -> int:
    """Conservative deterministic token estimate from UTF-8 byte length (~3.5 bytes/token)."""
    if num_bytes <= 0:
        return 0
    return math.ceil(num_bytes / 3.5)


def lookup_quota_weight(
    model: ModelKind,
    effort: EffortLevel | None,
    weights: Mapping[tuple[ModelKind, EffortLevel | None], float] | None = None,
) -> float:
    table = weights if weights is not None else DEFAULT_QUOTA_WEIGHTS
    val = table.get((model, effort), table.get((model, None), 1.0))
    if not math.isfinite(val) or val < 0.0:
        raise ValueError(f"Quota weight must be finite and >= 0, got: {val!r}")
    return val


class NodeTelemetry(BaseModel):
    """Passive per-attempt telemetry captured with zero extra model invocations."""

    model_config = ConfigDict(extra="forbid")

    run_id: str
    node_id: str
    attempt: int = Field(default=1, ge=1)
    model: ModelKind
    effort: EffortLevel | None = None
    is_root: bool = False
    outcome: TelemetryOutcome = "IN_PROGRESS"

    # Exact local measurements (always zero-cost to collect)
    prompt_bytes: int = Field(default=0, ge=0)
    context_bytes: int = Field(default=0, ge=0)
    output_bytes: int = Field(default=0, ge=0)
    duration_ms: int = Field(default=0, ge=0)
    accepted_files_changed: int = Field(default=0, ge=0)
    accepted_lines_changed: int = Field(default=0, ge=0)
    first_pass_auto_merged: bool = False

    # Provider-reported token counts (None when CLI does not expose usage)
    measured_input_tokens: int | None = Field(default=None, ge=0)
    measured_output_tokens: int | None = Field(default=None, ge=0)

    # Deterministic fallback estimates
    estimated_input_tokens: int | None = Field(default=None, ge=0)
    estimated_output_tokens: int | None = Field(default=None, ge=0)

    recorded_at: datetime = Field(default_factory=_utc_now)

    def effective_input_tokens(self) -> tuple[int, bool]:
        if self.measured_input_tokens is not None:
            return self.measured_input_tokens, True
        if self.estimated_input_tokens is not None:
            return self.estimated_input_tokens, False
        return estimate_tokens_from_bytes(self.prompt_bytes + self.context_bytes), False

    def effective_output_tokens(self) -> tuple[int, bool]:
        if self.measured_output_tokens is not None:
            return self.measured_output_tokens, True
        if self.estimated_output_tokens is not None:
            return self.estimated_output_tokens, False
        return estimate_tokens_from_bytes(self.output_bytes), False


class RunEfficiencyReport(BaseModel):
    """Efficiency summary explicitly separating measured facts from counterfactual estimates."""

    model_config = ConfigDict(extra="forbid")

    run_id: str
    workflow_version: str
    repo_code_bytes: int = Field(ge=0)

    # Measured operational counts
    total_attempts: int = Field(ge=0)
    accepted_attempts: int = Field(ge=0)
    rework_attempts: int = Field(ge=0)
    measured_token_coverage: float = Field(ge=0.0, le=1.0)

    # Token efficiency (None when total_tokens == 0; never inflates 0/0 to 1.0)
    total_tokens: int = Field(ge=0)
    useful_tokens: int = Field(ge=0)
    wasted_tokens: int = Field(ge=0)
    useful_token_ratio: float | None = Field(default=None, ge=0.0, le=1.0)

    # Structural workflow levers (unclamped lower bound on isolation to expose context bloat)
    context_isolation_ratio: float | None = Field(default=None, le=1.0)
    first_pass_auto_merge_rate: float | None = Field(default=None, ge=0.0, le=1.0)
    dsh_offload_ratio: float | None = Field(default=None, ge=0.0, le=1.0)

    # Weighted quota cost & zero-cost counterfactual comparison (ESTIMATED)
    weighted_quota_cost: float = Field(ge=0.0)
    weighted_cost_per_accepted_task: float | None = Field(default=None, ge=0.0)
    flat_codex_counterfactual_cost: float = Field(ge=0.0)
    estimated_quota_saving_ratio: float | None = None


def compute_run_efficiency(
    records: Sequence[NodeTelemetry],
    *,
    run_id: str,
    workflow_version: str = "v0.1",
    repo_code_bytes: int = 0,
    weights: Mapping[tuple[ModelKind, EffortLevel | None], float] | None = None,
    baseline_model: ModelKind = ModelKind.CODEX,
    baseline_effort: EffortLevel | None = EffortLevel.HIGH,
) -> RunEfficiencyReport:
    """Compute passive token & quota efficiency metrics for a Run with zero API calls."""
    total_attempts = len(records)
    accepted = [r for r in records if r.outcome == "ACCEPTED"]
    rework = [r for r in records if r.outcome in ("FAILED", "CANCELLED", "ROLLED_BACK")]

    total_tokens = 0
    useful_tokens = 0
    wasted_tokens = 0
    measured_slots = 0
    weighted_cost = 0.0

    for rec in records:
        in_tok, in_measured = rec.effective_input_tokens()
        out_tok, out_measured = rec.effective_output_tokens()
        node_tok = in_tok + out_tok
        total_tokens += node_tok
        if in_measured:
            measured_slots += 1
        if out_measured:
            measured_slots += 1

        if rec.outcome == "ACCEPTED":
            useful_tokens += node_tok
        elif rec.outcome in ("FAILED", "CANCELLED", "ROLLED_BACK"):
            wasted_tokens += node_tok

        w = lookup_quota_weight(rec.model, rec.effort, weights)
        weighted_cost += (node_tok / 1000.0) * w

    measured_coverage = (
        measured_slots / (2.0 * total_attempts) if total_attempts > 0 else 0.0
    )
    useful_ratio: float | None = (
        round(useful_tokens / total_tokens, 4) if total_tokens > 0 else None
    )

    # Context isolation ratio over non-root attempts (unclamped below 0 so bloat is visible)
    non_root = [r for r in records if not r.is_root]
    context_isolation: float | None = None
    if repo_code_bytes > 0 and non_root:
        ratios = [1.0 - (r.context_bytes / repo_code_bytes) for r in non_root]
        context_isolation = round(sum(ratios) / len(ratios), 4)

    # First-pass auto-merge rate includes FAILED & ROLLED_BACK attempts in denominator
    terminal_non_root_merge_attempts = [
        r for r in non_root if r.outcome in ("ACCEPTED", "FAILED", "ROLLED_BACK")
    ]
    first_pass_rate: float | None = None
    if terminal_non_root_merge_attempts:
        auto_merged = sum(
            1
            for r in terminal_non_root_merge_attempts
            if r.outcome == "ACCEPTED" and r.first_pass_auto_merged
        )
        first_pass_rate = round(auto_merged / len(terminal_non_root_merge_attempts), 4)

    accepted_non_root = [r for r in accepted if not r.is_root]
    dsh_offload: float | None = None
    if accepted_non_root:
        dsh_done = sum(1 for r in accepted_non_root if r.model == ModelKind.DSH)
        dsh_offload = round(dsh_done / len(accepted_non_root), 4)

    # Counterfactual baseline (ESTIMATED, zero real calls)
    baseline_weight = lookup_quota_weight(baseline_model, baseline_effort, weights)
    counterfactual_cost = 0.0
    for rec in accepted_non_root:
        base_in = (
            estimate_tokens_from_bytes(rec.prompt_bytes + repo_code_bytes)
            if repo_code_bytes > 0
            else rec.effective_input_tokens()[0]
        )
        base_out = rec.effective_output_tokens()[0]
        counterfactual_cost += ((base_in + base_out) / 1000.0) * baseline_weight

    saving_ratio: float | None = None
    if counterfactual_cost > 0.0:
        saving_ratio = round(1.0 - (weighted_cost / counterfactual_cost), 4)

    cost_per_task: float | None = None
    if accepted:
        cost_per_task = round(weighted_cost / len(accepted), 4)

    return RunEfficiencyReport(
        run_id=run_id,
        workflow_version=workflow_version,
        repo_code_bytes=repo_code_bytes,
        total_attempts=total_attempts,
        accepted_attempts=len(accepted),
        rework_attempts=len(rework),
        measured_token_coverage=round(measured_coverage, 4),
        total_tokens=total_tokens,
        useful_tokens=useful_tokens,
        wasted_tokens=wasted_tokens,
        useful_token_ratio=useful_ratio,
        context_isolation_ratio=context_isolation,
        first_pass_auto_merge_rate=first_pass_rate,
        dsh_offload_ratio=dsh_offload,
        weighted_quota_cost=round(weighted_cost, 4),
        weighted_cost_per_accepted_task=cost_per_task,
        flat_codex_counterfactual_cost=round(counterfactual_cost, 4),
        estimated_quota_saving_ratio=saving_ratio,
    )


def aggregate_version_trend(
    reports: Sequence[RunEfficiencyReport],
) -> list[dict[str, object]]:
    """Aggregate efficiency reports by workflow_version to track improvement over time."""
    grouped: dict[str, list[RunEfficiencyReport]] = defaultdict(list)
    for rep in reports:
        grouped[rep.workflow_version].append(rep)

    trend: list[dict[str, object]] = []
    for version, items in sorted(grouped.items()):
        useful_vals = [r.useful_token_ratio for r in items if r.useful_token_ratio is not None]
        iso_vals = [r.context_isolation_ratio for r in items if r.context_isolation_ratio is not None]
        merge_vals = [
            r.first_pass_auto_merge_rate for r in items if r.first_pass_auto_merge_rate is not None
        ]
        offload_vals = [r.dsh_offload_ratio for r in items if r.dsh_offload_ratio is not None]
        save_vals = [
            r.estimated_quota_saving_ratio
            for r in items
            if r.estimated_quota_saving_ratio is not None
        ]
        cost_vals = [
            r.weighted_cost_per_accepted_task
            for r in items
            if r.weighted_cost_per_accepted_task is not None
        ]
        trend.append(
            {
                "workflow_version": version,
                "runs": len(items),
                "avg_useful_token_ratio": round(sum(useful_vals) / len(useful_vals), 4)
                if useful_vals
                else None,
                "avg_context_isolation_ratio": round(sum(iso_vals) / len(iso_vals), 4)
                if iso_vals
                else None,
                "avg_first_pass_auto_merge_rate": round(sum(merge_vals) / len(merge_vals), 4)
                if merge_vals
                else None,
                "avg_dsh_offload_ratio": round(sum(offload_vals) / len(offload_vals), 4)
                if offload_vals
                else None,
                "avg_weighted_cost_per_task": round(sum(cost_vals) / len(cost_vals), 4)
                if cost_vals
                else None,
                "avg_estimated_quota_saving_ratio": round(sum(save_vals) / len(save_vals), 4)
                if save_vals
                else None,
            }
        )
    return trend
