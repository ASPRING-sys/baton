"""Unit tests for passive daemon successor routing."""
from __future__ import annotations

import pytest

from baton.daemon_routing import candidate_models
from baton.models import ModelKind


def _healthy_snapshot() -> dict:
    return {
        "codex": {"state": "ok", "ordinary_allowed": True},
        "agy": {
            "state": "ok",
            "groups": [
                {"name": "Claude Models", "buckets": [{"remaining_fraction": 0.0}]},
                {"name": "Gemini Models", "buckets": [{"remaining_fraction": 0.5}, {"remaining_fraction": 1}]},
            ],
        },
    }


def test_preserves_order_deduplicates_and_filters_basic_sets():
    candidates = [
        ModelKind.HUMAN,
        ModelKind.MOCK,
        ModelKind.QWEN,
        ModelKind.CLAUDE,
        ModelKind.QWEN,
        ModelKind.KIMI,
        ModelKind.CODEX,
        ModelKind.ANTIGRAVITY,
    ]
    available = {
        ModelKind.HUMAN,
        ModelKind.MOCK,
        ModelKind.QWEN,
        ModelKind.CLAUDE,
        ModelKind.CODEX,
        ModelKind.ANTIGRAVITY,
    }
    excluded = {ModelKind.CLAUDE}
    blocked = {ModelKind.CODEX}

    result = candidate_models(
        ModelKind.DSH,
        candidates,
        snapshot=_healthy_snapshot(),
        excluded=excluded,
        available=available,
        blocked=blocked,
    )

    assert result == [ModelKind.QWEN, ModelKind.ANTIGRAVITY]
    assert excluded == {ModelKind.CLAUDE}
    assert blocked == {ModelKind.CODEX}


@pytest.mark.parametrize(
    ("current", "excluded", "forbidden"),
    [
        (ModelKind.DSH, set(), {ModelKind.DSH, ModelKind.DSH_PRO}),
        (ModelKind.DSH_PRO, set(), {ModelKind.DSH, ModelKind.DSH_PRO}),
        (ModelKind.CLAUDE, {ModelKind.DSH}, {ModelKind.DSH, ModelKind.DSH_PRO}),
        (ModelKind.CLAUDE, {ModelKind.DSH_PRO}, {ModelKind.DSH, ModelKind.DSH_PRO}),
        (ModelKind.GEMINI, set(), {ModelKind.GEMINI, ModelKind.ANTIGRAVITY}),
        (ModelKind.ANTIGRAVITY, set(), {ModelKind.GEMINI, ModelKind.ANTIGRAVITY}),
        (ModelKind.CLAUDE, {ModelKind.GEMINI}, {ModelKind.GEMINI, ModelKind.ANTIGRAVITY}),
        (ModelKind.CLAUDE, {ModelKind.ANTIGRAVITY}, {ModelKind.GEMINI, ModelKind.ANTIGRAVITY}),
    ],
)
def test_family_exclusion_blocks_entire_family(current, excluded, forbidden):
    all_candidates = [
        ModelKind.DSH,
        ModelKind.DSH_PRO,
        ModelKind.GEMINI,
        ModelKind.ANTIGRAVITY,
        ModelKind.CODEX,
        ModelKind.CLAUDE,
        ModelKind.QWEN,
    ]
    result = candidate_models(
        current,
        all_candidates,
        snapshot=_healthy_snapshot(),
        excluded=excluded,
        available=set(all_candidates),
        blocked=set(),
    )

    assert not (set(result) & forbidden)
    assert current not in result


def test_blocked_does_not_exclude_sibling_family_member():
    candidates = [ModelKind.GEMINI, ModelKind.ANTIGRAVITY, ModelKind.DSH, ModelKind.DSH_PRO]
    result = candidate_models(
        ModelKind.CLAUDE,
        candidates,
        snapshot=_healthy_snapshot(),
        excluded=set(),
        available=set(candidates),
        blocked={ModelKind.GEMINI, ModelKind.DSH},
    )
    assert result == [ModelKind.ANTIGRAVITY, ModelKind.DSH_PRO]


@pytest.mark.parametrize(
    "codex_entry",
    [
        {},
        {"state": "unknown", "ordinary_allowed": True},
        {"state": "disabled", "ordinary_allowed": True},
        {"state": "ok"},
        {"state": "ok", "ordinary_allowed": False},
        {"state": "ok", "ordinary_allowed": None},
        {"state": "ok", "ordinary_allowed": 1},
        {"state": "ok", "ordinary_allowed": "true"},
        "corrupt",
        None,
    ],
)
def test_codex_requires_ok_and_strict_ordinary_allowed_true(codex_entry):
    snapshot = {"codex": codex_entry, "agy": _healthy_snapshot()["agy"]}
    result = candidate_models(
        ModelKind.CLAUDE,
        [ModelKind.CODEX, ModelKind.QWEN],
        snapshot=snapshot,
        excluded=set(),
        available={ModelKind.CODEX, ModelKind.QWEN},
        blocked=set(),
    )
    assert result == [ModelKind.QWEN]


@pytest.mark.parametrize(
    "agy_entry",
    [
        {},
        None,
        "corrupt",
        {"state": "disabled", "groups": [{"name": "Gemini Models", "buckets": [{"remaining_fraction": 0.5}]}]},
        {"state": "unknown", "groups": [{"name": "Gemini Models", "buckets": [{"remaining_fraction": 0.5}]}]},
        {"state": "ok"},
        {"state": "ok", "groups": "not-a-list"},
        {"state": "ok", "groups": []},
        {"state": "ok", "groups": [None]},
        {"state": "ok", "groups": [{"name": 123, "buckets": [{"remaining_fraction": 0.5}]}]},
        {"state": "ok", "groups": [{"name": "Other Models", "buckets": [{"remaining_fraction": 0.5}]}]},
        {
            "state": "ok",
            "groups": [
                {"name": "Gemini Models", "buckets": [{"remaining_fraction": 0.5}]},
                {"name": "gemini models", "buckets": [{"remaining_fraction": 0.5}]},
            ],
        },
        {"state": "ok", "groups": [{"name": "Gemini Models", "buckets": []}]},
        {"state": "ok", "groups": [{"name": "Gemini Models", "buckets": "bad"}]},
        {"state": "ok", "groups": [{"name": "Gemini Models", "buckets": ["bad"]}]},
        {"state": "ok", "groups": [{"name": "Gemini Models", "buckets": [{}]}]},
        {"state": "ok", "groups": [{"name": "Gemini Models", "buckets": [{"remaining_fraction": 10**1000}]}]},
        {"state": "ok", "groups": [{"name": "Gemini Models", "buckets": [{"remaining_fraction": 0}]}]},
        {"state": "ok", "groups": [{"name": "Gemini Models", "buckets": [{"remaining_fraction": 0.5}, {"remaining_fraction": 0.0}]}]},
        {"state": "ok", "groups": [{"name": "Gemini Models", "buckets": [{"remaining_fraction": -0.1}]}]},
        {"state": "ok", "groups": [{"name": "Gemini Models", "buckets": [{"remaining_fraction": 1.1}]}]},
        {"state": "ok", "groups": [{"name": "Gemini Models", "buckets": [{"remaining_fraction": True}]}]},
        {"state": "ok", "groups": [{"name": "Gemini Models", "buckets": [{"remaining_fraction": "0.5"}]}]},
        {"state": "ok", "groups": [{"name": "Gemini Models", "buckets": [{"remaining_fraction": float("nan")}]}]},
        {"state": "ok", "groups": [{"name": "Gemini Models", "buckets": [{"remaining_fraction": float("inf")}]}]},
        {"state": "ok", "groups": [{"name": "Gemini Models", "buckets": [{"remaining_fraction": float("-inf")}]}]},
        {
            "state": "ok",
            "groups": [
                {"name": "Gemini Models", "buckets": [{"remaining_fraction": 0.5}]},
                {"name": None, "buckets": []},
            ],
        },
    ],
)
def test_antigravity_fails_closed_on_missing_or_malformed_quota(agy_entry):
    snapshot = {"codex": _healthy_snapshot()["codex"], "agy": agy_entry}
    result = candidate_models(
        ModelKind.CLAUDE,
        [ModelKind.ANTIGRAVITY, ModelKind.CODEX],
        snapshot=snapshot,
        excluded=set(),
        available={ModelKind.ANTIGRAVITY, ModelKind.CODEX},
        blocked=set(),
    )
    assert result == [ModelKind.CODEX]


def test_antigravity_accepts_casefolded_gemini_models_group():
    snapshot = {
        "agy": {
            "state": "ok",
            "groups": [{"name": "gEmInI mOdElS", "buckets": [{"remaining_fraction": 0.25}]}],
        }
    }
    result = candidate_models(
        ModelKind.CLAUDE,
        [ModelKind.ANTIGRAVITY],
        snapshot=snapshot,
        excluded=set(),
        available={ModelKind.ANTIGRAVITY},
        blocked=set(),
    )
    assert result == [ModelKind.ANTIGRAVITY]


@pytest.mark.parametrize("bad_snapshot", [{}, None, "bad", []])
def test_malformed_top_level_snapshot_fails_closed_for_quota_models_only(bad_snapshot):
    candidates = [ModelKind.ANTIGRAVITY, ModelKind.CODEX, ModelKind.CLAUDE, ModelKind.QWEN]
    result = candidate_models(
        ModelKind.DSH,
        candidates,
        snapshot=bad_snapshot,
        excluded=set(),
        available=set(candidates),
        blocked=set(),
    )
    assert result == [ModelKind.CLAUDE, ModelKind.QWEN]
