from __future__ import annotations

import json

from baton.metrics import parse_dsh_usage, parse_provider_token_breakdown


def test_parse_dsh_usage_unicode_separators_concatenated_and_log_prefixes() -> None:
    s1 = json.dumps(
        {
            "type": "status",
            "phase": "step_start",
            "turn": 1,
            "step": 1,
            "note": "line1\u2028line2\u2029line3",
        },
        ensure_ascii=False,
    )
    e1 = json.dumps(
        {
            "type": "status",
            "phase": "step_end",
            "turn": 1,
            "step": 1,
            "note": "a\u2028b",
            "usage": {
                "inputTokens": 100,
                "cacheReadTokens": 50,
                "cacheWriteTokens": 25,
                "outputTokens": 40,
                "totalTokens": 215,
            },
        },
        ensure_ascii=False,
    )
    s2 = json.dumps({"type": "status", "phase": "step_start", "turn": 1, "step": 2})
    e2 = json.dumps(
        {
            "type": "status",
            "phase": "step_end",
            "turn": 1,
            "step": 2,
            "usage": {
                "inputTokens": 200,
                "cacheReadTokens": 10,
                "outputTokens": 30,
                "totalTokens": 240,
            },
        }
    )
    stdout = "\n".join(
        [
            f"[2026-12-27T12:00:00Z] INFO dsh: {s1}{e1}",
            f"dsh: {s2}",
            f"2026-12-27 12:00:01.250 | {e2}",
        ]
    )
    assert parse_dsh_usage(stdout) == (385, 70, 60, None)
    assert parse_provider_token_breakdown(stdout) == (385, 70, 60)


def test_parse_dsh_usage_dedupes_replays_and_flags_conflicting_duplicates() -> None:
    step1 = json.dumps(
        {
            "type": "status",
            "phase": "step_end",
            "turn": 1,
            "step": 1,
            "usage": {"inputTokens": 100, "outputTokens": 20, "cacheReadTokens": 50, "totalTokens": 170},
        }
    )
    # Identical replay is cleanly deduped with no diagnostic
    assert parse_dsh_usage(f"{step1}\n{step1}") == (150, 20, 50, None)

    # Conflicting duplicate does not double-count and emits safe diagnostic
    conflict = json.dumps(
        {
            "type": "status",
            "phase": "step_end",
            "turn": 1,
            "step": 1,
            "usage": {"inputTokens": 999, "outputTokens": 88, "cacheReadTokens": 0, "totalTokens": 1087},
        }
    )
    res = parse_dsh_usage(f"{step1}\n{conflict}")
    assert res is not None
    assert res[:3] == (150, 20, 50)
    assert res[3] is not None
    assert "conflicting_duplicates=1" in res[3]


def test_parse_dsh_usage_detects_missing_steps_and_missing_or_inconsistent_usage() -> None:
    lines = [
        json.dumps({"type": "status", "phase": "step_start", "turn": 1, "step": 1}),
        json.dumps(
            {
                "type": "status",
                "phase": "step_end",
                "turn": 1,
                "step": 1,
                "usage": {
                    "inputTokens": 100,
                    "outputTokens": 20,
                    "totalTokens": 999,  # inconsistent totalTokens
                },
            }
        ),
        # step 2 completely missing (gap), step 3 started but missing usage on step_end
        json.dumps({"type": "status", "phase": "step_start", "turn": 1, "step": 3}),
        json.dumps({"type": "status", "phase": "step_end", "turn": 1, "step": 3}),
        # step 4 started without step_end
        json.dumps({"type": "status", "phase": "step_start", "turn": 1, "step": 4}),
    ]
    res = parse_dsh_usage("\n".join(lines))
    assert res is not None
    in_tok, out_tok, cache_tok, diag = res
    assert (in_tok, out_tok, cache_tok) == (100, 20, None)
    assert diag is not None
    assert "missing_steps=2" in diag  # gap at step 2 + unended step 4
    assert "missing_usage=1" in diag
    assert "inconsistent_usage=1" in diag


def test_parse_dsh_usage_ignores_prose_unrelated_json_and_never_leaks_raw_content() -> None:
    secret_prose = "SECRET_MODEL_TEXT_DO_NOT_LEAK"
    lines = [
        f'Here is an example: {{"type":"status","phase":"step_end","turn":1,"step":1,"usage":{{"inputTokens":5000,"outputTokens":500}}}}',
        json.dumps(
            {
                "type": "final",
                "text": (
                    f'{secret_prose} {{"type":"status","phase":"step_end","turn":1,"step":2,'
                    '"usage":{"inputTokens":9000,"outputTokens":900}}'
                ),
            }
        ),
        json.dumps({"type": "status", "phase": []}),
        json.dumps({"type": "other", "phase": "step_end", "usage": {"inputTokens":7000, "outputTokens":700}}),
        json.dumps({"usage": {"inputTokens": 6000, "outputTokens": 600}}),
    ]
    assert parse_dsh_usage("\n".join(lines)) is None

    # When a real DSH event has an anomaly alongside secret text, diagnostic stays safe and short
    real_bad = json.dumps(
        {
            "type": "status",
            "phase": "step_end",
            "turn": 1,
            "step": 2,
            "message": secret_prose,
            "usage": {"inputTokens": 50, "outputTokens": 10, "totalTokens": 999},
        }
    )
    res = parse_dsh_usage("\n".join([*lines, real_bad]))
    assert res is not None
    assert res[:3] == (50, 10, None)
    assert res[3] is not None
    assert secret_prose not in res[3]
    assert len(res[3]) < 120


def test_parse_dsh_usage_legacy_step_end_without_ids() -> None:
    stdout = "\n".join(
        [
            '{"type": "status", "phase": "step_end", "usage": {"inputTokens": 300, "outputTokens": 50}}',
            '{"type": "status", "phase": "step_end", "usage": {"inputTokens": 200, "outputTokens": 25}}',
        ]
    )
    assert parse_dsh_usage(stdout) == (500, 75, None, None)
    assert parse_provider_token_breakdown(stdout) == (500, 75, None)
