"""Zero-quota token & quota efficiency telemetry, provider usage parsing, and counterfactual metrics.

Pure, deterministic calculations with zero external API or model calls:
1. Passive telemetry collected during real work (bytes, measured tokens parsed from
   provider CLI stdout when available, deterministic byte/text estimates, retries/rework,
   and first-pass auto-merge outcomes).
2. Per-model and per-node token breakdowns so the GUI clearly shows total cost,
   each model's separate spend, and our defined token efficiency indicators.
3. Version-over-version trend aggregation to verify whether workflow upgrades
   genuinely improve token efficiency and reduce high-tier quota consumption.
"""

from __future__ import annotations

import json
import math
import re
from collections import defaultdict
from collections.abc import Mapping, Sequence
from datetime import datetime, timezone
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from baton.models import EffortLevel, ModelKind

# Configurable relative quota cost weights (normalized so dsh:high == 1.0).
DEFAULT_QUOTA_WEIGHTS: dict[tuple[ModelKind, EffortLevel | None], float] = {
    (ModelKind.CODEX, EffortLevel.LOW): 2.0,
    (ModelKind.CODEX, EffortLevel.MEDIUM): 5.0,
    (ModelKind.CODEX, EffortLevel.HIGH): 10.0,
    (ModelKind.CODEX, EffortLevel.XHIGH): 16.0,
    (ModelKind.CODEX, EffortLevel.MAX): 24.0,
    (ModelKind.CODEX, None): 5.0,
    (ModelKind.CLAUDE, EffortLevel.LOW): 2.0,
    (ModelKind.CLAUDE, EffortLevel.MEDIUM): 5.0,
    (ModelKind.CLAUDE, EffortLevel.HIGH): 10.0,
    (ModelKind.CLAUDE, EffortLevel.XHIGH): 16.0,
    (ModelKind.CLAUDE, EffortLevel.MAX): 24.0,
    (ModelKind.CLAUDE, None): 8.0,
    (ModelKind.ANTIGRAVITY, None): 4.0,
    (ModelKind.DSH, EffortLevel.LOW): 0.3,
    (ModelKind.DSH, EffortLevel.HIGH): 1.0,
    (ModelKind.DSH, EffortLevel.MAX): 2.5,
    (ModelKind.DSH, None): 1.0,
    (ModelKind.DEEPSEEK_V4_PRO, EffortLevel.LOW): 1.5,
    (ModelKind.DEEPSEEK_V4_PRO, EffortLevel.HIGH): 3.0,
    (ModelKind.DEEPSEEK_V4_PRO, EffortLevel.MAX): 5.0,
    (ModelKind.DEEPSEEK_V4_PRO, None): 3.0,
    (ModelKind.QWEN, EffortLevel.LOW): 0.3,
    (ModelKind.QWEN, EffortLevel.MEDIUM): 0.8,
    (ModelKind.QWEN, EffortLevel.HIGH): 1.5,
    (ModelKind.QWEN, None): 0.8,
    (ModelKind.KIMI, EffortLevel.LOW): 0.5,
    (ModelKind.KIMI, EffortLevel.MEDIUM): 1.2,
    (ModelKind.KIMI, EffortLevel.HIGH): 2.5,
    (ModelKind.KIMI, None): 1.2,
    (ModelKind.GEMINI, EffortLevel.LOW): 1.0,
    (ModelKind.GEMINI, EffortLevel.MEDIUM): 2.5,
    (ModelKind.GEMINI, EffortLevel.HIGH): 5.0,
    (ModelKind.GEMINI, None): 2.5,
    (ModelKind.MOCK, None): 0.0,
    (ModelKind.HUMAN, None): 0.0,
}

TelemetryOutcome = Literal[
    "ACCEPTED",
    "FAILED",
    "CANCELLED",
    "ROLLED_BACK",
    "IN_PROGRESS",
    "HANDED_OFF",
]

_KV_INPUT_RE = re.compile(
    r"(?:input[_ ]tokens|prompt[_ ]tokens)\s*[:=]\s*([0-9][0-9,]*)", re.IGNORECASE
)
_KV_OUTPUT_RE = re.compile(
    r"(?:output[_ ]tokens|completion[_ ]tokens)\s*[:=]\s*([0-9][0-9,]*)", re.IGNORECASE
)
_PAREN_USAGE_RE = re.compile(
    r"input\s*[:=]\s*([0-9][0-9,]*)\s*,\s*output\s*[:=]\s*([0-9][0-9,]*)", re.IGNORECASE
)
_LINE_SPLIT_RE = re.compile(r"\r\n|\n|\r")
_LOG_PREFIX_RE = re.compile(
    r"^(?:"
    r"(?:\[[^\[\]{}\r\n]{1,64}\]\s*)+(?:(?:TRACE|DEBUG|INFO|WARN|WARNING|ERROR|FATAL)\b\s*)?(?:[A-Za-z0-9_./-]{1,32}\s*)?[:|>-]?"
    r"|(?:\d{4}-\d{2}-\d{2}(?:[T ]\d{2}:\d{2}:\d{2}(?:[.,]\d+)?(?:Z|[+-]\d{2}:?\d{2})?)?|\d{2}:\d{2}:\d{2}(?:[.,]\d+)?)"
    r"(?:\s+(?:\[[^\[\]{}\r\n]{1,64}\]|(?:TRACE|DEBUG|INFO|WARN|WARNING|ERROR|FATAL)\b|[A-Za-z0-9_./-]{1,32}))*\s*[:|>-]?"
    r"|(?:TRACE|DEBUG|INFO|WARN|WARNING|ERROR|FATAL)\b(?:\s+(?:\[[^\[\]{}\r\n]{1,64}\]|[A-Za-z0-9_./-]{1,32}))*\s*[:|>-]?"
    r"|[A-Za-z0-9_.-]{1,24}(?:\s*[:|>]|\s+-)"
    r")$",
    re.IGNORECASE,
)


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _parse_int_token(raw: str) -> int:
    return int(raw.replace(",", ""))


def _is_nonneg_int(val: object) -> bool:
    return isinstance(val, int) and not isinstance(val, bool) and val >= 0


def _is_log_prefix(prefix: str) -> bool:
    if not prefix or prefix.isspace():
        return True
    if any(ch in prefix for ch in ('{', '}', '"', "`")):
        return False
    if not (prefix[-1].isspace() or prefix[-1] in ":|>]"):
        return False
    return bool(_LOG_PREFIX_RE.match(prefix.strip()))


def _extract_dsh_json_objects(stdout: str) -> list[dict[str, object]]:
    decoder = json.JSONDecoder()
    objs: list[dict[str, object]] = []
    for line in _LINE_SPLIT_RE.split(stdout):
        if not line or "{" not in line:
            continue
        pos = line.find("{")
        if not _is_log_prefix(line[:pos]):
            continue
        line_objs: list[dict[str, object]] = []
        valid_line = True
        line_len = len(line)
        while pos < line_len:
            while pos < line_len and line[pos].isspace():
                pos += 1
            if pos >= line_len:
                break
            if line[pos] != "{":
                valid_line = False
                break
            try:
                obj, end = decoder.raw_decode(line, pos)
            except json.JSONDecodeError:
                valid_line = False
                break
            if not isinstance(obj, dict):
                valid_line = False
                break
            line_objs.append(obj)
            pos = end
        if valid_line and line_objs:
            objs.extend(line_objs)
    return objs


def parse_dsh_usage(
    stdout: str,
) -> tuple[int, int, int | None, str | None] | None:
    """Parse and validate DSH NEXT NDJSON step_start/step_end usage events.

    Returns (input_tokens, output_tokens, cache_read_tokens, diagnostic) or None
    when no valid DSH step_end usage events are present.
    """
    if not stdout:
        return None

    objs = _extract_dsh_json_objects(stdout)
    if not objs:
        return None

    started_steps: set[tuple[int, int]] = set()
    ended_steps: set[tuple[int, int]] = set()
    identified_usage: dict[
        tuple[int, int],
        tuple[int, int, int | None, int | None, int | None],
    ] = {}
    unidentified_usage: list[tuple[int, int, int | None]] = []

    unidentified_starts = 0
    unidentified_ends = 0
    missing_usage_count = 0
    inconsistent_usage_count = 0
    conflict_count = 0
    invalid_id_count = 0

    for obj in objs:
        if obj.get("type") != "status":
            continue
        phase = obj.get("phase")
        if phase not in ("step_start", "step_end"):
            continue

        raw_turn = obj.get("turn")
        raw_step = obj.get("step")
        step_key: tuple[int, int] | None = None
        if raw_turn is None and raw_step is None:
            step_key = None
        elif _is_nonneg_int(raw_turn) and _is_nonneg_int(raw_step):
            step_key = (int(raw_turn), int(raw_step))
        else:
            invalid_id_count += 1

        if phase == "step_start":
            if step_key is not None:
                started_steps.add(step_key)
            else:
                unidentified_starts += 1
            continue

        if step_key is not None:
            ended_steps.add(step_key)
        else:
            unidentified_ends += 1

        usage = obj.get("usage")
        if not isinstance(usage, dict):
            missing_usage_count += 1
            continue

        raw_in = usage.get("inputTokens")
        raw_out = usage.get("outputTokens")
        if not (_is_nonneg_int(raw_in) and _is_nonneg_int(raw_out)):
            missing_usage_count += 1
            continue

        raw_cache_read = usage.get("cacheReadTokens")
        raw_cache_write = usage.get("cacheWriteTokens")
        raw_total = usage.get("totalTokens")

        usage_inconsistent = False
        if raw_cache_read is None:
            cache_read_opt: int | None = None
        elif _is_nonneg_int(raw_cache_read):
            cache_read_opt = int(raw_cache_read)
        else:
            cache_read_opt = None
            usage_inconsistent = True

        if raw_cache_write is None:
            cache_write_opt: int | None = None
        elif _is_nonneg_int(raw_cache_write):
            cache_write_opt = int(raw_cache_write)
        else:
            cache_write_opt = None
            usage_inconsistent = True

        step_in = int(raw_in) + (cache_read_opt or 0) + (cache_write_opt or 0)
        step_out = int(raw_out)

        if raw_total is None:
            total_opt: int | None = None
        elif _is_nonneg_int(raw_total):
            total_opt = int(raw_total)
            if total_opt != step_in + step_out:
                usage_inconsistent = True
        else:
            total_opt = None
            usage_inconsistent = True

        if step_key is not None:
            sig = (int(raw_in), step_out, cache_read_opt, cache_write_opt, total_opt)
            existing = identified_usage.get(step_key)
            if existing is None:
                identified_usage[step_key] = sig
                if usage_inconsistent:
                    inconsistent_usage_count += 1
            elif existing != sig:
                conflict_count += 1
        else:
            unidentified_usage.append((step_in, step_out, cache_read_opt))
            if usage_inconsistent:
                inconsistent_usage_count += 1

    total_steps = len(identified_usage) + len(unidentified_usage)
    if total_steps == 0:
        return None

    step_in_total = 0
    step_out_total = 0
    step_cache_read_total = 0
    step_cache_count = 0

    for raw_in_v, out_v, c_read_v, c_write_v, _ in identified_usage.values():
        step_in_total += raw_in_v + (c_read_v or 0) + (c_write_v or 0)
        step_out_total += out_v
        if c_read_v is not None:
            step_cache_read_total += c_read_v
            step_cache_count += 1

    for in_v, out_v, c_read_v in unidentified_usage:
        step_in_total += in_v
        step_out_total += out_v
        if c_read_v is not None:
            step_cache_read_total += c_read_v
            step_cache_count += 1

    missing_steps_count = len(started_steps - ended_steps)
    all_steps = started_steps | ended_steps
    if all_steps:
        steps_by_turn: dict[int, set[int]] = defaultdict(set)
        for t, s in all_steps:
            steps_by_turn[t].add(s)
        turns = set(steps_by_turn.keys())
        start_turn = 0 if 0 in turns else 1
        missing_steps_count += (max(turns) - start_turn + 1) - len(turns)
        for steps in steps_by_turn.values():
            start_step = 0 if 0 in steps else 1
            missing_steps_count += (max(steps) - start_step + 1) - len(steps)
    if unidentified_starts > unidentified_ends:
        missing_steps_count += unidentified_starts - unidentified_ends

    issues: list[str] = []
    if missing_steps_count > 0:
        issues.append(f"missing_steps={missing_steps_count}")
    if missing_usage_count > 0:
        issues.append(f"missing_usage={missing_usage_count}")
    if inconsistent_usage_count > 0:
        issues.append(f"inconsistent_usage={inconsistent_usage_count}")
    if conflict_count > 0:
        issues.append(f"conflicting_duplicates={conflict_count}")
    if invalid_id_count > 0:
        issues.append(f"invalid_step_id={invalid_id_count}")

    diagnostic = f"dsh_usage: {'; '.join(issues)}" if issues else None
    cache_out = step_cache_read_total if step_cache_count == total_steps else None
    return step_in_total, step_out_total, cache_out, diagnostic


def parse_provider_token_breakdown(
    stdout: str,
) -> tuple[int | None, int | None, int | None]:
    """Passively parse (input_tokens, output_tokens, cache_read_tokens) from CLI stdout.

    1. Aggregates DSH NEXT `--json` multi-step `step_end` usage objects
       (`inputTokens` + `cacheReadTokens` + `cacheWriteTokens`, `outputTokens`,
       `cacheReadTokens`).
    2. Aggregates Codex CLI `--json` `turn.completed` events (`usage.input_tokens`,
        `usage.output_tokens`, `usage.cached_input_tokens`).
    3. Parses Claude Code single JSON `usage` (including cache read/creation tokens).
    4. Aggregates Gemini CLI / Qwen Code `stats.models.<model>.tokens`
        (`prompt`, `candidates`, `cached`).
    5. Scans generic JSON lines from bottom up (snake_case or camelCase usage fields).
    6. Checks plain-text CLI usage summary lines.
    Returns (None, None, None) when unavailable so measured vs. estimated coverage stays honest.
    """
    if not stdout:
        return None, None, None

    parsed_json_objs: list[dict[str, object]] = []

    for line in stdout.splitlines():
        stripped = line.strip()
        if not (stripped.startswith("{") and stripped.endswith("}")):
            continue
        try:
            obj = json.loads(stripped)
        except json.JSONDecodeError:
            continue
        if not isinstance(obj, dict):
            continue
        parsed_json_objs.append(obj)

    # Support pretty-printed single JSON objects spanning multiple lines.
    if not parsed_json_objs:
        try:
            whole = json.loads(stdout)
        except json.JSONDecodeError:
            whole = None
        if isinstance(whole, dict):
            parsed_json_objs.append(whole)

    # Antigravity streams step usage and one authoritative result. Count only the latter.
    for obj in reversed(parsed_json_objs):
        result = obj.get("result") if obj.get("event") == "result" else obj
        if not isinstance(result, dict) or "status" not in result:
            continue
        usage = result.get("usage")
        if isinstance(usage, dict):
            inputs, outputs = usage.get("input_tokens"), usage.get("output_tokens")
            if _is_nonneg_int(inputs) and _is_nonneg_int(outputs):
                cache = usage.get("cache_read_tokens")
                return inputs, outputs, cache if _is_nonneg_int(cache) else None

    # 1. Aggregate DSH NEXT --json NDJSON step_end events (each step emits its own usage)
    dsh_usage = parse_dsh_usage(stdout)
    if dsh_usage is not None:
        return dsh_usage[0], dsh_usage[1], dsh_usage[2]

    # 2. Aggregate Codex CLI --json turn.completed events
    codex_in_total = 0
    codex_out_total = 0
    codex_cached_total = 0
    codex_count = 0
    codex_cache_count = 0
    for obj in parsed_json_objs:
        if obj.get("type") != "turn.completed":
            continue
        usage = obj.get("usage")
        if not isinstance(usage, dict):
            continue
        raw_in = usage.get("input_tokens")
        raw_out = usage.get("output_tokens")
        if _is_nonneg_int(raw_in) and _is_nonneg_int(raw_out):
            codex_in_total += int(raw_in)
            codex_out_total += int(raw_out)
            raw_cached = usage.get("cached_input_tokens")
            if _is_nonneg_int(raw_cached):
                codex_cached_total += int(raw_cached)
                codex_cache_count += 1
            codex_count += 1
    if codex_count > 0:
        return (
            codex_in_total,
            codex_out_total,
            codex_cached_total if codex_cache_count == codex_count else None,
        )

    # 3. Gemini CLI / Qwen Code JSON: stats.models.<model>.tokens.{prompt,candidates,cached}
    for obj in reversed(parsed_json_objs):
        stats = obj.get("stats")
        if not isinstance(stats, dict):
            continue
        models = stats.get("models")
        if not isinstance(models, dict):
            continue
        gem_in_total = 0
        gem_out_total = 0
        gem_cached_total = 0
        gem_count = 0
        gem_cache_count = 0
        for entry in models.values():
            if not isinstance(entry, dict):
                continue
            tokens = entry.get("tokens")
            if not isinstance(tokens, dict):
                continue
            raw_prompt = tokens.get("prompt")
            raw_cand = tokens.get("candidates")
            if _is_nonneg_int(raw_prompt) and _is_nonneg_int(raw_cand):
                gem_in_total += int(raw_prompt)
                gem_out_total += int(raw_cand)
                raw_cached = tokens.get("cached")
                if _is_nonneg_int(raw_cached):
                    gem_cached_total += int(raw_cached)
                    gem_cache_count += 1
                gem_count += 1
        if gem_count > 0:
            return (
                gem_in_total,
                gem_out_total,
                gem_cached_total if gem_cache_count == gem_count else None,
            )

    # 4. Claude Code single JSON object with usage dict
    for obj in reversed(parsed_json_objs):
        usage = obj.get("usage")
        if not isinstance(usage, dict):
            continue
        raw_in = usage.get("input_tokens")
        raw_out = usage.get("output_tokens")
        if not (_is_nonneg_int(raw_in) and _is_nonneg_int(raw_out)):
            continue
        raw_cache_read = usage.get("cache_read_input_tokens")
        raw_cache_write = usage.get("cache_creation_input_tokens")
        cache_read = int(raw_cache_read) if _is_nonneg_int(raw_cache_read) else 0
        cache_write = int(raw_cache_write) if _is_nonneg_int(raw_cache_write) else 0
        cached = cache_read if _is_nonneg_int(raw_cache_read) else None
        return int(raw_in) + cache_read + cache_write, int(raw_out), cached

    # 5. Scan JSON lines from bottom up (final summary line usually carries total usage)
    for obj in reversed(parsed_json_objs):
        usage = obj.get("usage") if isinstance(obj.get("usage"), dict) else obj
        in_val = usage.get("input_tokens")
        if in_val is None:
            in_val = usage.get("prompt_tokens")
        if in_val is None:
            in_val = usage.get("inputTokens")
        out_val = usage.get("output_tokens")
        if out_val is None:
            out_val = usage.get("completion_tokens")
        if out_val is None:
            out_val = usage.get("outputTokens")
        if _is_nonneg_int(in_val) and _is_nonneg_int(out_val):
            return int(in_val), int(out_val), None

    # 6. Check structured plain-text usage summaries
    m_paren = _PAREN_USAGE_RE.search(stdout)
    if m_paren:
        return _parse_int_token(m_paren.group(1)), _parse_int_token(m_paren.group(2)), None

    m_in = _KV_INPUT_RE.search(stdout)
    m_out = _KV_OUTPUT_RE.search(stdout)
    if m_in and m_out:
        return _parse_int_token(m_in.group(1)), _parse_int_token(m_out.group(1)), None

    return None, None, None


def parse_provider_token_usage(stdout: str) -> tuple[int | None, int | None]:
    in_tok, out_tok, _ = parse_provider_token_breakdown(stdout)
    return in_tok, out_tok


def agy_result_error(stdout: str) -> str | None:
    """An agy stream can end with an error or no answer even with exit code zero."""
    for line in reversed(stdout.splitlines()):
        try:
            event = json.loads(line)
        except ValueError:
            continue
        if not isinstance(event, dict):
            continue
        result = event.get("result") if event.get("event") == "result" else event
        if not isinstance(result, dict) or "status" not in result:
            continue
        if result["status"] != "SUCCESS":
            return str(result.get("error") or "agy did not complete")
        if not str(result.get("response") or "").strip():
            return "agy returned no answer"
        return None
    return "agy returned no final result"


def extract_provider_final_text(stdout: str) -> str:
    """Extract clean assistant output from provider JSON/NDJSON streams.

    Supports DSH NEXT `--json` NDJSON (stripping thinking, preferring final.text),
    Codex `--json` JSONL agent_message items, Claude Code JSON `result`, and
    Gemini CLI / Qwen Code JSON `response`.
    Non-NDJSON stdout (e.g. Mock or plain CLI output) is returned unchanged.
    """
    if not stdout:
        return ""

    parsed_objs: list[dict[str, object]] = []
    for line in stdout.splitlines():
        stripped = line.strip()
        if not (stripped.startswith("{") and stripped.endswith("}")):
            continue
        try:
            obj = json.loads(stripped)
        except json.JSONDecodeError:
            continue
        if isinstance(obj, dict):
            parsed_objs.append(obj)
    if not parsed_objs:
        try:
            whole = json.loads(stdout)
        except json.JSONDecodeError:
            whole = None
        if isinstance(whole, dict):
            parsed_objs.append(whole)

    for obj in reversed(parsed_objs):
        result = obj.get("result") if obj.get("event") == "result" else obj
        if isinstance(result, dict) and "status" in result and "response" in result:
            return str(result.get("response") or result.get("error") or "")

    # Claude Code single JSON object: {"result": "...", "usage": {...}}
    for obj in reversed(parsed_objs):
        if isinstance(obj.get("result"), str) and "usage" in obj:
            return str(obj["result"])

    # Gemini CLI / Qwen Code JSON: {"response": "...", "stats": {...}}
    for obj in reversed(parsed_objs):
        if isinstance(obj.get("response"), str) and "stats" in obj:
            return str(obj["response"])

    # Codex --json JSONL: item.completed (agent_message) + error / turn.failed diagnostics
    agent_messages: list[str] = []
    codex_errors: list[str] = []
    for obj in parsed_objs:
        ev_type = obj.get("type")
        if ev_type == "item.completed":
            item = obj.get("item")
            if (
                isinstance(item, dict)
                and item.get("type") == "agent_message"
                and isinstance(item.get("text"), str)
            ):
                agent_messages.append(item["text"])
        elif ev_type == "turn.failed":
            err = obj.get("error")
            if isinstance(err, dict):
                msg = err.get("message") or str(err)
            else:
                msg = obj.get("message") or str(obj)
            codex_errors.append(f"[turn.failed] {msg}")
        elif ev_type == "error":
            msg = obj.get("message") or obj.get("error") or str(obj)
            codex_errors.append(f"[error] {msg}")
    if agent_messages or codex_errors:
        # Preserve error/quota lines at the tail so error classifiers never lose them
        if agent_messages:
            return "\n".join([*agent_messages, *codex_errors])
        # Fall through to DSH check only if DSH events exist; otherwise return error lines directly
        if not any(obj.get("type") in {"session", "status", "final"} for obj in parsed_objs):
            return "\n".join(codex_errors)

    dsh_events: list[dict[str, object]] = []
    for obj in parsed_objs:
        if obj.get("type") in {
            "session",
            "status",
            "thinking",
            "text",
            "tool_call",
            "tool_result",
            "final",
            "error",
        }:
            dsh_events.append(obj)

    if not dsh_events:
        return stdout

    # Prefer final event's text if present
    for ev in reversed(dsh_events):
        if ev.get("type") == "final" and isinstance(ev.get("text"), str):
            return ev["text"]

    # Otherwise concatenate non-thinking text/error chunks
    chunks: list[str] = []
    for ev in dsh_events:
        if ev.get("type") == "text" and isinstance(ev.get("text"), str):
            chunks.append(ev["text"])
        elif ev.get("type") == "error":
            msg = ev.get("message") or ev.get("error") or str(ev)
            chunks.append(f"[error] {msg}")
    return "\n".join(c for c in chunks if c)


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
    measured_cache_read_tokens: int | None = Field(default=None, ge=0)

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


class ModelTokenBreakdown(BaseModel):
    """Aggregated token & weighted quota spend for a single model family."""

    model_config = ConfigDict(extra="forbid")

    model: ModelKind
    attempts: int = Field(ge=0)
    accepted_attempts: int = Field(ge=0)
    rework_attempts: int = Field(ge=0)
    input_tokens: int = Field(ge=0)
    output_tokens: int = Field(ge=0)
    total_tokens: int = Field(ge=0)
    useful_tokens: int = Field(ge=0)
    wasted_tokens: int = Field(ge=0)
    token_share: float = Field(ge=0.0, le=1.0)
    weighted_quota_cost: float = Field(ge=0.0)
    measured_attempts: int = Field(ge=0)
    cached_input_tokens: int | None = Field(default=None, ge=0)
    uncached_input_tokens: int | None = Field(default=None, ge=0)
    cache_hit_ratio: float | None = Field(default=None, ge=0.0, le=1.0)


class ModelTokenRate(BaseModel):
    """Explicit USD pricing per 1,000,000 tokens for a single model key."""

    model_config = ConfigDict(extra="forbid")

    input: float = Field(ge=0.0)
    cached_input: float = Field(ge=0.0)
    output: float = Field(ge=0.0)


class ModelCostEstimate(BaseModel):
    """Per-model USD cost estimate derived strictly from measured tokens and explicit rates."""

    model_config = ConfigDict(extra="forbid")

    model: ModelKind
    uncached_input_usd: float = Field(ge=0.0)
    cached_input_usd: float = Field(ge=0.0)
    output_usd: float = Field(ge=0.0)
    total_usd: float = Field(ge=0.0)


class RunCostEstimate(BaseModel):
    """Run-level USD cost estimates, strictly separated from relative weighted quota cost."""

    model_config = ConfigDict(extra="forbid")

    by_model: dict[str, ModelCostEstimate] = Field(default_factory=dict)
    unpriced_models: dict[str, str] = Field(default_factory=dict)
    total_usd: float | None = Field(default=None, ge=0.0)


_RATE_FIELDS: frozenset[str] = frozenset({"input", "cached_input", "output"})


def _reject_nonfinite_json_constant(token: str) -> None:
    raise ValueError(f"Non-finite JSON number {token!r} is not allowed in rates")


def parse_token_rates(raw: object, *, source: str = "<rates>") -> dict[str, ModelTokenRate]:
    """Strictly validate a parsed JSON mapping of model key -> {input, cached_input, output} USD/1M."""
    if not isinstance(raw, dict):
        raise ValueError(
            f"Rates in {source} must be a JSON object mapping model keys to "
            f"{{input, cached_input, output}} rate objects, got {type(raw).__name__}"
        )

    rates: dict[str, ModelTokenRate] = {}
    for model_key, entry in raw.items():
        if not isinstance(model_key, str) or not model_key.strip() or model_key != model_key.strip():
            raise ValueError(
                f"Invalid model key {model_key!r} in {source}: must be a non-empty string without surrounding whitespace"
            )
        if not isinstance(entry, dict):
            raise ValueError(
                f"Rate entry for model {model_key!r} in {source} must be a JSON object "
                f"with keys input, cached_input, output; got {type(entry).__name__}"
            )
        entry_keys = set(entry.keys())
        missing = sorted(_RATE_FIELDS - entry_keys)
        if missing:
            raise ValueError(
                f"Rate entry for model {model_key!r} in {source} is missing required field(s): "
                f"{', '.join(missing)}"
            )
        extra = sorted(entry_keys - _RATE_FIELDS)
        if extra:
            raise ValueError(
                f"Rate entry for model {model_key!r} in {source} has unexpected field(s): "
                f"{', '.join(extra)} (expected only input, cached_input, output)"
            )
        parsed_fields: dict[str, float] = {}
        for field_name in ("input", "cached_input", "output"):
            val = entry[field_name]
            if isinstance(val, bool) or not isinstance(val, (int, float)):
                raise ValueError(
                    f"Rate field '{model_key}.{field_name}' in {source} must be a finite nonnegative "
                    f"number (USD per 1M tokens), got {type(val).__name__}"
                )
            fval = float(val)
            if not math.isfinite(fval) or fval < 0.0:
                raise ValueError(
                    f"Rate field '{model_key}.{field_name}' in {source} must be a finite nonnegative "
                    f"number (USD per 1M tokens), got {val!r}"
                )
            parsed_fields[field_name] = fval
        if model_key == "dsh_pro":
            model_key = ModelKind.DEEPSEEK_V4_PRO.value
        if model_key in rates:
            raise ValueError(f"Duplicate rates for {model_key!r}")
        rates[model_key] = ModelTokenRate(**parsed_fields)
    return rates


def load_token_rates(path: str | Path) -> dict[str, ModelTokenRate]:
    """Load and strictly validate a JSON rates file mapping model keys to USD/1M token rates."""
    rate_path = Path(path)
    try:
        raw_text = rate_path.read_text(encoding="utf-8")
    except OSError as exc:
        raise ValueError(f"Failed to read rates file {rate_path}: {exc}") from exc
    try:
        parsed = json.loads(raw_text, parse_constant=_reject_nonfinite_json_constant)
    except json.JSONDecodeError as exc:
        raise ValueError(f"Invalid JSON in rates file {rate_path}: {exc}") from exc
    except ValueError as exc:
        raise ValueError(f"Invalid rates file {rate_path}: {exc}") from exc
    return parse_token_rates(parsed, source=str(rate_path))


def estimate_run_costs(
    report: RunEfficiencyReport,
    rates: Mapping[str, ModelTokenRate],
) -> RunCostEstimate:
    """Estimate per-model USD costs only for valid, fully measured, cache-compatible matching rows."""
    by_model: dict[str, ModelCostEstimate] = {}
    unpriced_models: dict[str, str] = {}
    raw_total = 0.0

    for m_name, breakdown in report.by_model.items():
        rate = rates.get(m_name)
        if rate is None:
            unpriced_models[m_name] = "no rate configured"
            continue
        if breakdown.attempts <= 0 or breakdown.measured_attempts != breakdown.attempts:
            unpriced_models[m_name] = "contains estimated (unmeasured) tokens"
            continue
        if breakdown.cached_input_tokens is None or breakdown.uncached_input_tokens is None:
            unpriced_models[m_name] = "missing or incompatible cache counters"
            continue

        uncached_usd = (breakdown.uncached_input_tokens / 1_000_000.0) * rate.input
        cached_usd = (breakdown.cached_input_tokens / 1_000_000.0) * rate.cached_input
        output_usd = (breakdown.output_tokens / 1_000_000.0) * rate.output
        model_total = uncached_usd + cached_usd + output_usd
        raw_total += model_total
        by_model[m_name] = ModelCostEstimate(
            model=breakdown.model,
            uncached_input_usd=round(uncached_usd, 6),
            cached_input_usd=round(cached_usd, 6),
            output_usd=round(output_usd, 6),
            total_usd=round(model_total, 6),
        )

    total_usd = round(raw_total, 6) if by_model and not unpriced_models else None
    return RunCostEstimate(
        by_model=by_model,
        unpriced_models=unpriced_models,
        total_usd=total_usd,
    )


class NodeTokenSummary(BaseModel):
    """Per-node cumulative token spend across all attempts and handed-off models."""

    model_config = ConfigDict(extra="forbid")

    node_id: str
    attempts: int = Field(ge=0)
    rework_attempts: int = Field(ge=0)
    input_tokens: int = Field(ge=0)
    output_tokens: int = Field(ge=0)
    total_tokens: int = Field(ge=0)
    useful_tokens: int = Field(ge=0)
    wasted_tokens: int = Field(ge=0)
    is_measured: bool = False
    by_model: dict[str, int] = Field(default_factory=dict)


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
    cached_input_tokens: int = Field(default=0, ge=0)
    uncached_input_tokens: int = Field(default=0, ge=0)
    cache_hit_ratio: float | None = Field(default=None, ge=0.0, le=1.0)

    # Structural workflow levers (unclamped lower bound on isolation to expose context bloat)
    context_isolation_ratio: float | None = Field(default=None, le=1.0)
    first_pass_auto_merge_rate: float | None = Field(default=None, ge=0.0, le=1.0)
    dsh_offload_ratio: float | None = Field(default=None, ge=0.0, le=1.0)

    # Weighted quota cost & zero-cost counterfactual comparison (ESTIMATED)
    weighted_quota_cost: float = Field(ge=0.0)
    weighted_cost_per_accepted_task: float | None = Field(default=None, ge=0.0)
    flat_codex_counterfactual_cost: float = Field(ge=0.0)
    estimated_quota_saving_ratio: float | None = None

    # Per-model and per-node breakdowns for GUI visibility
    by_model: dict[str, ModelTokenBreakdown] = Field(default_factory=dict)
    by_node: dict[str, NodeTokenSummary] = Field(default_factory=dict)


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
    """Compute passive token & quota efficiency metrics (total, per-model, per-node) with zero API calls."""
    total_attempts = len(records)
    accepted = [r for r in records if r.outcome == "ACCEPTED"]
    rework = [r for r in records if r.outcome in ("FAILED", "CANCELLED", "ROLLED_BACK")]

    total_tokens = 0
    useful_tokens = 0
    wasted_tokens = 0
    total_in_tokens = 0
    cached_in_tokens = 0
    uncached_in_tokens = 0
    cache_ratio_valid = total_attempts > 0
    measured_slots = 0
    weighted_cost = 0.0

    # Per-model accumulators
    model_acc: dict[ModelKind, dict[str, float | int | bool]] = {}
    # Per-node accumulators
    node_acc: dict[str, dict[str, int | bool]] = {}

    for rec in records:
        in_tok, in_measured = rec.effective_input_tokens()
        out_tok, out_measured = rec.effective_output_tokens()
        node_tok = in_tok + out_tok
        both_measured = in_measured and out_measured
        total_in_tokens += in_tok
        if rec.measured_cache_read_tokens is None:
            cache_ratio_valid = False
            uncached_in_tokens += in_tok
        else:
            cached_in_tokens += rec.measured_cache_read_tokens
            if not in_measured or rec.measured_cache_read_tokens > in_tok:
                cache_ratio_valid = False
            uncached_in_tokens += max(0, in_tok - rec.measured_cache_read_tokens)
        total_tokens += node_tok
        if in_measured:
            measured_slots += 1
        if out_measured:
            measured_slots += 1

        is_accepted = rec.outcome == "ACCEPTED"
        is_rework = rec.outcome in ("FAILED", "CANCELLED", "ROLLED_BACK")
        if is_accepted:
            useful_tokens += node_tok
        elif is_rework:
            wasted_tokens += node_tok

        w = lookup_quota_weight(rec.model, rec.effort, weights)
        rec_cost = (node_tok / 1000.0) * w
        weighted_cost += rec_cost

        m_bucket = model_acc.setdefault(
            rec.model,
            {
                "attempts": 0,
                "accepted": 0,
                "rework": 0,
                "in_tok": 0,
                "out_tok": 0,
                "useful": 0,
                "wasted": 0,
                "cost": 0.0,
                "measured": 0,
                "cached_in": 0,
                "uncached_in": 0,
                "cache_valid": True,
            },
        )
        m_bucket["attempts"] = int(m_bucket["attempts"]) + 1
        if is_accepted:
            m_bucket["accepted"] = int(m_bucket["accepted"]) + 1
            m_bucket["useful"] = int(m_bucket["useful"]) + node_tok
        elif is_rework:
            m_bucket["rework"] = int(m_bucket["rework"]) + 1
            m_bucket["wasted"] = int(m_bucket["wasted"]) + node_tok
        m_bucket["in_tok"] = int(m_bucket["in_tok"]) + in_tok
        m_bucket["out_tok"] = int(m_bucket["out_tok"]) + out_tok
        m_bucket["cost"] = float(m_bucket["cost"]) + rec_cost
        if both_measured:
            m_bucket["measured"] = int(m_bucket["measured"]) + 1
        if (
            in_measured
            and rec.measured_cache_read_tokens is not None
            and rec.measured_cache_read_tokens <= in_tok
        ):
            m_bucket["cached_in"] = int(m_bucket["cached_in"]) + rec.measured_cache_read_tokens
            m_bucket["uncached_in"] = int(m_bucket["uncached_in"]) + (
                in_tok - rec.measured_cache_read_tokens
            )
        else:
            m_bucket["cache_valid"] = False

        n_bucket = node_acc.setdefault(
            rec.node_id,
            {
                "attempts": 0,
                "rework": 0,
                "in_tok": 0,
                "out_tok": 0,
                "useful": 0,
                "wasted": 0,
                "measured_all": True,
                "by_model": {},
            },
        )
        n_bucket["attempts"] = int(n_bucket["attempts"]) + 1
        if is_accepted:
            n_bucket["useful"] = int(n_bucket["useful"]) + node_tok
        elif is_rework:
            n_bucket["rework"] = int(n_bucket["rework"]) + 1
            n_bucket["wasted"] = int(n_bucket["wasted"]) + node_tok
        n_bucket["in_tok"] = int(n_bucket["in_tok"]) + in_tok
        n_bucket["out_tok"] = int(n_bucket["out_tok"]) + out_tok
        n_bucket["measured_all"] = bool(n_bucket["measured_all"]) and both_measured
        per_m: dict[str, int] = n_bucket["by_model"]  # type: ignore[assignment]
        per_m[rec.model.value] = per_m.get(rec.model.value, 0) + node_tok

    by_model: dict[str, ModelTokenBreakdown] = {}
    for m_kind, mb in sorted(model_acc.items(), key=lambda kv: kv[0].value):
        m_in_tok = int(mb["in_tok"])
        m_out_tok = int(mb["out_tok"])
        m_total = m_in_tok + m_out_tok
        share = round(m_total / total_tokens, 4) if total_tokens > 0 else 0.0
        m_cache_valid = bool(mb["cache_valid"]) and int(mb["attempts"]) > 0
        m_cached_in: int | None = int(mb["cached_in"]) if m_cache_valid else None
        m_uncached_in: int | None = int(mb["uncached_in"]) if m_cache_valid else None
        m_cache_hit: float | None = (
            round(m_cached_in / m_in_tok, 4)
            if m_cache_valid and m_cached_in is not None and m_in_tok > 0
            else None
        )
        by_model[m_kind.value] = ModelTokenBreakdown(
            model=m_kind,
            attempts=int(mb["attempts"]),
            accepted_attempts=int(mb["accepted"]),
            rework_attempts=int(mb["rework"]),
            input_tokens=m_in_tok,
            output_tokens=m_out_tok,
            total_tokens=m_total,
            useful_tokens=int(mb["useful"]),
            wasted_tokens=int(mb["wasted"]),
            token_share=share,
            weighted_quota_cost=round(float(mb["cost"]), 4),
            measured_attempts=int(mb["measured"]),
            cached_input_tokens=m_cached_in,
            uncached_input_tokens=m_uncached_in,
            cache_hit_ratio=m_cache_hit,
        )

    by_node: dict[str, NodeTokenSummary] = {}
    for nid, nb in sorted(node_acc.items()):
        n_total = int(nb["in_tok"]) + int(nb["out_tok"])
        by_node[nid] = NodeTokenSummary(
            node_id=nid,
            attempts=int(nb["attempts"]),
            rework_attempts=int(nb["rework"]),
            input_tokens=int(nb["in_tok"]),
            output_tokens=int(nb["out_tok"]),
            total_tokens=n_total,
            useful_tokens=int(nb["useful"]),
            wasted_tokens=int(nb["wasted"]),
            is_measured=bool(nb["measured_all"]) and int(nb["attempts"]) > 0,
            by_model=dict(nb["by_model"]),  # type: ignore[arg-type]
        )

    measured_coverage = (
        measured_slots / (2.0 * total_attempts) if total_attempts > 0 else 0.0
    )
    useful_ratio: float | None = (
        round(useful_tokens / total_tokens, 4) if total_tokens > 0 else None
    )
    cache_hit: float | None = (
        round(cached_in_tokens / total_in_tokens, 4)
        if cache_ratio_valid and total_in_tokens > 0
        else None
    )

    non_root = [r for r in records if not r.is_root]
    context_isolation: float | None = None
    if repo_code_bytes > 0 and non_root:
        ratios = [1.0 - (r.context_bytes / repo_code_bytes) for r in non_root]
        context_isolation = round(sum(ratios) / len(ratios), 4)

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
        dsh_done = sum(
            1 for r in accepted_non_root if r.model.harness == "dsh"
        )
        dsh_offload = round(dsh_done / len(accepted_non_root), 4)

    baseline_weight = lookup_quota_weight(baseline_model, baseline_effort, weights)
    counterfactual_cost = 0.0
    counterfactual_uses_repo_bytes = False
    for rec in accepted_non_root:
        if repo_code_bytes > 0:
            base_in = estimate_tokens_from_bytes(rec.prompt_bytes + repo_code_bytes)
            counterfactual_uses_repo_bytes = True
        else:
            base_in = rec.effective_input_tokens()[0]
        base_out = rec.effective_output_tokens()[0]
        counterfactual_cost += ((base_in + base_out) / 1000.0) * baseline_weight

    saving_ratio: float | None = None
    if counterfactual_cost > 0.0 and not (
        measured_slots > 0 and counterfactual_uses_repo_bytes
    ):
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
        cached_input_tokens=cached_in_tokens,
        uncached_input_tokens=uncached_in_tokens,
        cache_hit_ratio=cache_hit,
        context_isolation_ratio=context_isolation,
        first_pass_auto_merge_rate=first_pass_rate,
        dsh_offload_ratio=dsh_offload,
        weighted_quota_cost=round(weighted_cost, 4),
        weighted_cost_per_accepted_task=cost_per_task,
        flat_codex_counterfactual_cost=round(counterfactual_cost, 4),
        estimated_quota_saving_ratio=saving_ratio,
        by_model=by_model,
        by_node=by_node,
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
