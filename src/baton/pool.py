"""Global Live Compute Pool with quota-aware circuit breakers and wake-up probes.

The pool persists per-model health in a small JSON file and coordinates with the
existing resilience/fallback router:

1. Prefer a healthy same-tier peer swap (zero probes).
2. Before downgrading, probe cooling-down / half-open same-tier or stronger
   models (respecting a per-model minimum probe interval).
3. Fall back through the standard router and report the earliest known reset.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import tempfile
import time
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Callable, Literal, Sequence

from pydantic import BaseModel, ConfigDict, Field

from baton.models import EffortLevel, ModelKind, NodeRole, WriteMode
from baton.catalog import BUILTIN_PROFILES, native_default
from baton.resilience import (
    CAPABILITY_TIERS,
    FallbackDecision,
    classify_provider_error,
    select_handoff_candidate,
)

ModelHealthState = Literal["HEALTHY", "COOLDOWN", "HALF_OPEN", "UNAVAILABLE"]

ProbeFn = Callable[[ModelKind], tuple[bool, str]]


_MIN_RESET_SECONDS = 30.0
_MAX_RESET_SECONDS = 86400.0
_DEFAULT_COOLDOWN_SECONDS = 900.0
_DEFAULT_PROBE_INTERVAL_SECONDS = 60.0
_MAX_CONSECUTIVE_FAILURES = 3

_DURATION_TOKEN_RE = re.compile(
    r"(\d+(?:\.\d+)?)\s*(hours?|hrs?|h|minutes?|mins?|m|seconds?|secs?|s)\b",
    re.IGNORECASE,
)
_ZH_DURATION_TOKEN_RE = re.compile(
    r"(\d+(?:\.\d+)?)\s*(小时|分钟|分|秒)"
)
_RETRY_AFTER_RE = re.compile(
    r"retry[-\s_]?after\s*[:=]?\s*(\d+(?:\.\d+)?)\s*"
    r"(hours?|hrs?|h|minutes?|mins?|m|seconds?|secs?|s)?\b",
    re.IGNORECASE,
)
_CLOCK_RESET_RE = re.compile(
    r"\b(?:resets?|reset|try\s+again|available|retry)\s+(?:at|around)\s+"
    r"(\d{1,2})(?::(\d{2}))?\s*(am|pm)?\b",
    re.IGNORECASE,
)
_ZH_CLOCK_RESET_RE = re.compile(
    r"(?:将于|预计|在|于)?\s*(\d{1,2})\s*[:：]\s*(\d{2})\s*(?:重置|恢复|解锁|可用)"
)
_IN_DURATION_RE = re.compile(r"\bin\s+([^.;\n]{1,80})", re.IGNORECASE)
_ELIGIBLE_MODELS = frozenset(model for model, _effort in CAPABILITY_TIERS)
_EFFORT_STRENGTH: dict[EffortLevel, int] = {
    EffortLevel.MAX: 4,
    EffortLevel.XHIGH: 3,
    EffortLevel.HIGH: 2,
    EffortLevel.MEDIUM: 1,
    EffortLevel.LOW: 0,
}
_MODEL_PREF = {p.provider: p.probe_preference for p in BUILTIN_PROFILES if p.capabilities}


def _clamp_reset(value: float) -> float:
    return max(_MIN_RESET_SECONDS, min(_MAX_RESET_SECONDS, float(value)))


def _unit_multiplier(unit: str | None) -> float:
    if not unit:
        return 1.0
    if unit == "小时":
        return 3600.0
    if unit in ("分钟", "分"):
        return 60.0
    if unit == "秒":
        return 1.0
    lowered = unit.casefold()
    if lowered.startswith("h"):
        return 3600.0
    if lowered.startswith("m"):
        return 60.0
    return 1.0


def _parse_duration_seconds(text: str) -> float | None:
    total = 0.0
    matched = False
    for number, unit in _DURATION_TOKEN_RE.findall(text):
        try:
            total += float(number) * _unit_multiplier(unit)
            matched = True
        except ValueError:
            continue
    for number, unit in _ZH_DURATION_TOKEN_RE.findall(text):
        try:
            total += float(number) * _unit_multiplier(unit)
            matched = True
        except ValueError:
            continue
    return total if matched else None


def parse_quota_reset_seconds(
    text: str, *, now: float | None = None
) -> float | None:
    """Parse a provider quota reset hint into seconds, clamped to [30, 86400]."""
    if not isinstance(text, str) or not text.strip():
        return None
    now_ts = time.time() if now is None else float(now)
    raw = text.strip()

    retry_match = _RETRY_AFTER_RE.search(raw)
    if retry_match:
        value = float(retry_match.group(1)) * _unit_multiplier(
            retry_match.group(2)
        )
        return _clamp_reset(value)

    in_match = _IN_DURATION_RE.search(raw)
    if in_match:
        duration = _parse_duration_seconds(in_match.group(1))
        if duration is not None:
            return _clamp_reset(duration)

    clock_match = _CLOCK_RESET_RE.search(raw)
    if clock_match:
        hour = int(clock_match.group(1))
        minute = int(clock_match.group(2) or 0)
        ampm = (clock_match.group(3) or "").casefold()
        if minute > 59:
            return None
        if ampm:
            if hour < 1 or hour > 12:
                return None
            hour = (hour % 12) + (12 if ampm == "pm" else 0)
        elif hour > 23:
            return None
        try:
            current = datetime.fromtimestamp(now_ts)
            target = current.replace(
                hour=hour, minute=minute, second=0, microsecond=0
            )
            if target <= current:
                target += timedelta(days=1)
            return _clamp_reset((target - current).total_seconds())
        except (OverflowError, OSError, ValueError):
            return None

    zh_clock_match = _ZH_CLOCK_RESET_RE.search(raw)
    if zh_clock_match:
        hour = int(zh_clock_match.group(1))
        minute = int(zh_clock_match.group(2))
        if hour <= 23 and minute <= 59:
            try:
                current = datetime.fromtimestamp(now_ts)
                target = current.replace(
                    hour=hour, minute=minute, second=0, microsecond=0
                )
                if target <= current:
                    target += timedelta(days=1)
                return _clamp_reset((target - current).total_seconds())
            except (OverflowError, OSError, ValueError):
                return None

    # Fall back to an explicit duration phrase even without an "in" prefix,
    # e.g. "retry after 15 minutes" / "cooldown 1h".
    duration = _parse_duration_seconds(raw)
    if duration is not None:
        return _clamp_reset(duration)
    return None


class _PoolHealth(BaseModel):
    """Circuit breaker state shared by code and custom media providers."""

    model_config = ConfigDict(extra="ignore")

    state: ModelHealthState = "HEALTHY"
    consecutive_failures: int = 0
    failure_count: int = 0
    last_failure_at: float | None = None
    last_success_at: float | None = None
    last_probe_at: float | None = None
    cooldown_until: float | None = None
    last_error: str = ""
    notes: str = ""

    def is_deprecated(self, text: str) -> bool:
        # Generic media errors use the same classifier as classify_media_error.
        kind = self.model if isinstance(self, PoolModelEntry) else ModelKind.DSH
        return _is_deprecated(kind, text)


class PoolModelEntry(_PoolHealth):
    model: ModelKind


class WakeupSelectionResult(BaseModel):
    model_config = ConfigDict(extra="forbid")

    decision: FallbackDecision
    woke_up_model: ModelKind | None = None
    probe_log: list[dict[str, Any]] = Field(default_factory=list)
    earliest_reset_at: float | None = None


def _coerce_model(value: ModelKind | str) -> ModelKind:
    if isinstance(value, ModelKind):
        return value
    text = str(value).strip()
    if ":" in text:
        text = text.split(":", 1)[0]
    return ModelKind.ANTIGRAVITY if text.casefold() == "agy" else ModelKind(text.casefold())


def _normalize_models(
    values: Sequence[ModelKind | str] | ModelKind | str | None,
) -> list[ModelKind]:
    if values is None:
        return []
    if isinstance(values, (ModelKind, str)):
        raw_items: Sequence[ModelKind | str] = [values]
    else:
        raw_items = list(values)
    out: list[ModelKind] = []
    seen: set[ModelKind] = set()
    for item in raw_items:
        try:
            model = _coerce_model(item)
        except (ValueError, TypeError):
            continue
        if model not in seen:
            seen.add(model)
            out.append(model)
    return out


def _coerce_now(now: float | int | datetime | None) -> float:
    if now is None:
        return time.time()
    if isinstance(now, datetime):
        return now.timestamp()
    return float(now)


def _coerce_effort(value: EffortLevel | str | None) -> EffortLevel | None:
    if value is None or isinstance(value, EffortLevel):
        return value
    return EffortLevel(str(value).casefold())


def _coerce_role(value: NodeRole | str) -> NodeRole:
    if isinstance(value, NodeRole):
        return value
    return NodeRole(str(value).casefold())


def _coerce_write_mode(value: WriteMode | str) -> WriteMode:
    if isinstance(value, WriteMode):
        return value
    return WriteMode(str(value).casefold())


def _atomic_write_json(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(
        prefix=f".{path.name}-", suffix=".tmp", dir=str(path.parent)
    )
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fh:
            json.dump(payload, fh, indent=2, ensure_ascii=False, sort_keys=True)
            fh.write("\n")
        os.replace(tmp_name, path)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def _resolve_binary(names: tuple[str, ...]) -> Path | None:
    for name in names:
        found = shutil.which(name)
        if found:
            return Path(found)
    for name in names:
        for suffix in (".cmd", ".exe", ".bat"):
            if name.casefold().endswith(suffix):
                continue
            found = shutil.which(f"{name}{suffix}")
            if found:
                return Path(found)
    return None


def _default_probe_executable(model: ModelKind) -> Path | None:
    if "/" in model.value:
        from baton.config import load_global_config

        row = load_global_config().row_for(model)
        if row and row.command:
            return _resolve_binary((row.command[0],))
        if model.harness in ("agy", "codex"):
            model = ModelKind.ANTIGRAVITY if model.harness == "agy" else ModelKind.CODEX
    if model == ModelKind.CODEX:
        found = _resolve_binary(("codex", "codex.cmd"))
        if found is not None:
            return found
        appdata = os.environ.get("APPDATA", "").strip()
        if appdata:
            candidate = Path(appdata) / "npm" / "codex.cmd"
            if candidate.is_file():
                return candidate
        return None
    if model.harness == "dsh":
        found = _resolve_binary(("dsh", "dsh.cmd"))
        if found is not None:
            return found
        candidates: list[Path] = []
        localappdata = os.environ.get("LOCALAPPDATA", "").strip()
        if localappdata:
            candidates.append(
                Path(localappdata) / "Programs" / "DSH NEXT" / "DSH NEXT.exe"
            )
        candidates.append(Path(r"D:\DSH\DSH NEXT\DSH NEXT.exe"))
        for candidate in candidates:
            if candidate.is_file():
                return candidate
        return None
    if model == ModelKind.ANTIGRAVITY:
        found = _resolve_binary(("agy", "agy.exe", "agy.cmd"))
        local = os.environ.get("LOCALAPPDATA")
        if found is None and local:
            candidate = Path(local) / "agy" / "bin" / "agy.exe"
            if candidate.is_file():
                return candidate
        return found
    by_model = {
        ModelKind.CLAUDE: ("claude", "claude.cmd"),
        ModelKind.GEMINI: ("gemini", "gemini.cmd"),
        ModelKind.QWEN: ("qwen", "qwen.cmd"),
        ModelKind.KIMI: ("kimi", "kimi.cmd"),
    }
    names = by_model.get(model)
    return _resolve_binary(names) if names is not None else None


def _is_deprecated(model: ModelKind, text: str) -> bool:
    return (
        re.search(r"\bmodel[\s_-]?deprecated\b", text, re.I) is not None
        or classify_provider_error(model, 1, text, "") == "MODEL_DEPRECATED"
    )


def _default_probe(
    model: ModelKind,
    *,
    workdir: Path | None = None,
    timeout_s: float = 20.0,
) -> tuple[bool, str]:
    executable = _default_probe_executable(model)
    if executable is None:
        return False, f"inconclusive: {model.value} executable not found for wake-up probe"

    prompt: str | None = None
    if model == ModelKind.CODEX:
        cmd = [
            str(executable),
            "exec",
            "-c",
            'approval_policy="never"',
            "--ephemeral",
            "-",
        ]
        selector = native_default(model).provider_model_arg
        if selector:
            cmd[2:2] = ["-m", selector]
        prompt = "Reply with OK only. Do not use tools."
    elif model == ModelKind.CLAUDE:
        cmd = [str(executable), "-p", "Reply with OK only. Do not use tools."]
    elif model == ModelKind.ANTIGRAVITY:
        cmd = [
            str(executable),
            "--model", native_default(model).invocation_model(EffortLevel.LOW),
            "--mode", "plan",
            "-p", "Reply with OK only. Do not use tools.",
        ]
    else:
        return False, f"inconclusive: {model.value} has no quota probe"

    try:
        proc = subprocess.run(
            cmd,
            cwd=str(workdir) if workdir is not None else None,
            input=prompt,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=max(1.0, float(timeout_s)),
            check=False,
        )
    except subprocess.TimeoutExpired:
        return False, f"inconclusive: {model.value} wake-up probe timed out after {timeout_s}s"
    except Exception as exc:
        return False, f"inconclusive: {model.value} wake-up probe failed to start: {exc}"

    combined = f"{proc.stdout or ''}\n{proc.stderr or ''}".strip()
    if proc.returncode == 0:
        if (proc.stdout or "").strip().casefold() == "ok":
            return True, f"{model.value} probe succeeded"
        if classify_provider_error(model, 1, combined, "") not in (
            "QUOTA_COOLDOWN", "MODEL_DEPRECATED"
        ):
            return False, f"inconclusive: {model.value} did not reply OK"
    detail = combined[-300:] if combined else f"exit code {proc.returncode}"
    return False, f"{model.value} probe failed: {detail}"


class GlobalComputePool:
    """Persistent health registry and wake-up aware model selector."""

    def __init__(self, state_path: Path | str | None = None) -> None:
        if state_path is not None:
            path = Path(state_path).expanduser()
        else:
            env_path = os.environ.get("BATON_POOL_STATE_PATH", "").strip()
            if env_path:
                path = Path(env_path).expanduser()
            else:
                path = Path.home() / ".baton" / "pool_state.json"
        self.state_path = path
        self._models: dict[str, PoolModelEntry] = {}
        self._media: dict[str, _PoolHealth] = {}
        # supervisor imports pool via its adapters during package initialization.
        from baton.supervisor.locks import FileMutex

        self._mutex = FileMutex(path.with_name(path.name + ".lock"))

    # ------------------------------------------------------------------ state I/O
    def _load(self) -> None:
        self._models.clear()
        self._media.clear()
        try:
            raw = json.loads(self.state_path.read_text(encoding="utf-8"))
        except (FileNotFoundError, ValueError):
            return
        if not isinstance(raw, dict):
            return
        raw_media = raw.get("media", {})
        if isinstance(raw_media, dict):
            for name, entry in raw_media.items():
                try:
                    self._media[name] = _PoolHealth.model_validate(entry)
                except ValueError:
                    continue
        raw_models = raw.get("models", raw)
        if not isinstance(raw_models, dict):
            return
        for key, value in raw_models.items():
            if not isinstance(value, dict):
                continue
            payload = dict(value)
            payload.setdefault("model", key)
            try:
                entry = PoolModelEntry.model_validate(payload)
            except Exception:
                continue
            self._models[entry.model.value] = entry

    def _save(self) -> None:
        payload = {
            "version": 1,
            "updated_at": time.time(),
            "media": {name: entry.model_dump(mode="json") for name, entry in self._media.items()},
            "models": {
                key: entry.model_dump(mode="json")
                for key, entry in sorted(self._models.items())
            },
        }
        _atomic_write_json(self.state_path, payload)

    def _get_or_create(self, model: ModelKind) -> PoolModelEntry:
        key = model.value
        entry = self._models.get(key)
        if entry is None:
            entry = PoolModelEntry(model=model)
            self._models[key] = entry
        return entry

    def _refresh_entry(self, entry: _PoolHealth, now_ts: float) -> bool:
        if (
            entry.state in ("COOLDOWN", "UNAVAILABLE")
            and entry.cooldown_until is not None
        ):
            # Older state files also assigned a timer to deprecated models.
            if entry.state == "UNAVAILABLE" and entry.is_deprecated(entry.last_error):
                entry.cooldown_until = None
                return True
            if now_ts < entry.cooldown_until:
                return False
            entry.state = "HALF_OPEN"
            return True
        return False

    def _apply_failure(
        self,
        entry: _PoolHealth,
        text: str,
        now_ts: float,
        *,
        explicit_cooldown_s: float | None = None,
    ) -> None:
        if explicit_cooldown_s is None:
            parsed = parse_quota_reset_seconds(text, now=now_ts)
            cooldown_s = (
                parsed if parsed is not None else min(
                    _MAX_RESET_SECONDS,
                    _DEFAULT_COOLDOWN_SECONDS * 2 ** min(entry.consecutive_failures, 7),
                )
            )
        else:
            cooldown_s = max(0.0, float(explicit_cooldown_s))

        entry.consecutive_failures += 1
        entry.failure_count += 1
        entry.last_failure_at = now_ts
        entry.cooldown_until = now_ts + cooldown_s
        entry.last_error = text[:800]
        if entry.is_deprecated(text):
            entry.cooldown_until = None
            entry.state = "UNAVAILABLE"
        elif entry.consecutive_failures >= _MAX_CONSECUTIVE_FAILURES:
            entry.state = "UNAVAILABLE"
        else:
            entry.state = "COOLDOWN"

    # --------------------------------------------------------------- recording
    def record_failure(
        self,
        model: ModelKind | str,
        *args: Any,
        effort: EffortLevel | str | None = None,
        error: str = "",
        error_text: str = "",
        message: str = "",
        reason: str = "",
        retry_after_s: float | None = None,
        retry_after: float | None = None,
        cooldown_seconds: float | None = None,
        reset_seconds: float | None = None,
        now: float | datetime | None = None,
        **extra: Any,
    ) -> PoolModelEntry:
        del effort
        model_kind = _coerce_model(model)
        now_ts = _coerce_now(now)
        positional = list(args)
        text_parts: list[str] = []
        if positional and isinstance(positional[0], str):
            text_parts.append(positional.pop(0))
        if positional and isinstance(positional[0], (int, float)) and now is None:
            now_ts = float(positional.pop(0))
        for item in positional:
            if isinstance(item, str):
                text_parts.append(item)
        for value in (
            error,
            error_text,
            message,
            reason,
        ):
            if value:
                text_parts.append(str(value))
        for key, value in extra.items():
            if isinstance(value, str) and value:
                text_parts.append(value)
        text = "\n".join(part for part in text_parts if part)

        explicit: float | None = None
        for candidate in (
            cooldown_seconds,
            retry_after_s,
            retry_after,
            reset_seconds,
        ):
            if candidate is not None:
                explicit = float(candidate)
                break

        with self._mutex:
            self._load()
            entry = self._get_or_create(model_kind)
            self._apply_failure(
                entry,
                text,
                now_ts,
                explicit_cooldown_s=explicit,
            )
            self._save()
            return entry

    def record_success(
        self,
        model: ModelKind | str,
        *args: Any,
        effort: EffortLevel | str | None = None,
        now: float | datetime | None = None,
        detail: str = "",
        only_half_open: bool = False,
        **extra: Any,
    ) -> PoolModelEntry:
        del effort, detail, extra
        model_kind = _coerce_model(model)
        now_ts = _coerce_now(now)
        if args:
            first = args[0]
            if isinstance(first, (int, float, datetime)):
                now_ts = _coerce_now(first)
        with self._mutex:
            self._load()
            entry = self._get_or_create(model_kind)
            if only_half_open:
                self._refresh_entry(entry, now_ts)
                if entry.state != "HALF_OPEN":
                    return entry
            self._apply_success(entry, now_ts)
            self._save()
            return entry

    @staticmethod
    def _apply_success(entry: _PoolHealth, now_ts: float) -> None:
        entry.state = "HEALTHY"
        entry.consecutive_failures = 0
        entry.failure_count = 0
        entry.cooldown_until = None
        entry.last_error = ""
        entry.last_success_at = now_ts

    def _media_entry(self, name: str) -> _PoolHealth:
        # Built-in harnesses share quota with code. Keep arbitrary provider
        # names separate from ModelKind so they never become Commander candidates.
        normalized = name.strip().casefold()
        if normalized == "agy" or normalized in ModelKind:
            return self._get_or_create(_coerce_model(normalized))
        return self._media.setdefault(name, _PoolHealth())

    def media_is_cooling(self, name: str) -> bool:
        with self._mutex:
            self._load()
            entry = self._media_entry(name)
            if self._refresh_entry(entry, time.time()):
                self._save()
            return entry.state in ("COOLDOWN", "UNAVAILABLE")

    def record_media_failure(self, name: str, text: str) -> None:
        with self._mutex:
            self._load()
            self._apply_failure(self._media_entry(name), text, time.time())
            self._save()

    def record_media_success(self, name: str) -> None:
        with self._mutex:
            self._load()
            self._apply_success(self._media_entry(name), time.time())
            self._save()

    def reset_model(
        self,
        model: ModelKind | str | None = None,
        *,
        now: float | datetime | None = None,
    ) -> None:
        del now
        with self._mutex:
            self._load()
            if model is None:
                self._models.clear()
                self._media.clear()
            else:
                model_kind = _coerce_model(model)
                self._models.pop(model_kind.value, None)
            self._save()

    def get_status(
        self,
        available_models: Sequence[ModelKind | str] | ModelKind | str | None,
        now: float | datetime | None = None,
    ) -> dict[str, Any]:
        now_ts = _coerce_now(now)
        models = _normalize_models(available_models)
        with self._mutex:
            self._load()
            return self._status(models, now_ts)

    def _status(self, models: list[ModelKind], now_ts: float) -> dict[str, Any]:
        changed = False
        all_models = list(models)
        for key in self._models:
            try:
                stored_model = ModelKind(key)
            except ValueError:
                continue
            if stored_model not in all_models:
                all_models.append(stored_model)

        status_models: dict[str, dict[str, Any]] = {}
        groups: dict[str, list[str]] = {
            "HEALTHY": [],
            "COOLDOWN": [],
            "HALF_OPEN": [],
            "UNAVAILABLE": [],
        }
        earliest: float | None = None
        for model in all_models:
            entry = self._get_or_create(model)
            if self._refresh_entry(entry, now_ts):
                changed = True
            dumped = entry.model_dump(mode="json")
            status_models[model.value] = dumped
            groups[entry.state].append(model.value)
            if (
                entry.cooldown_until is not None
                and entry.state in ("COOLDOWN", "HALF_OPEN", "UNAVAILABLE")
                and entry.cooldown_until > now_ts
            ):
                if earliest is None or entry.cooldown_until < earliest:
                    earliest = entry.cooldown_until
        for entry in self._media.values():
            if self._refresh_entry(entry, now_ts):
                changed = True
        if changed:
            self._save()

        status: dict[str, Any] = {
            "timestamp": now_ts,
            "models": status_models,
            "media": {name: entry.model_dump(mode="json") for name, entry in self._media.items()},
            "healthy": sorted(groups["HEALTHY"]),
            "cooldown": sorted(groups["COOLDOWN"]),
            "half_open": sorted(groups["HALF_OPEN"]),
            "unavailable": sorted(groups["UNAVAILABLE"]),
            "earliest_reset_at": earliest,
        }
        # Also expose each model at the top level for convenient direct lookup.
        for model_name, dumped in status_models.items():
            status[model_name] = dumped
        return status

    # ------------------------------------------------------------------- probes
    def probe_model(
        self,
        model: ModelKind | str,
        *,
        workdir: Path | str | None = None,
        timeout_s: float = 20.0,
        probe_fn: ProbeFn | None = None,
        now: float | datetime | None = None,
    ) -> tuple[bool, str]:
        model_kind = _coerce_model(model)
        now_ts = _coerce_now(now)
        return self._probe(model_kind, now_ts, workdir, timeout_s, probe_fn)

    def _probe(
        self, model_kind: ModelKind, now_ts: float, workdir: Path | str | None,
        timeout_s: float, probe_fn: ProbeFn | None,
        *, automatic: bool = False, interval: float | None = None,
    ) -> tuple[bool, str]:
        with self._mutex:
            self._load()
            entry = self._get_or_create(model_kind)
            self._refresh_entry(entry, now_ts)
            if automatic and (
                entry.state not in ("HALF_OPEN", "COOLDOWN")
                or (interval is not None and entry.last_probe_at is not None
                    and now_ts - entry.last_probe_at < interval)
            ):
                return False, ""
            entry.last_probe_at = now_ts
            reserved = entry.model_copy()
            self._save()

        if probe_fn is None:
            workdir_path = Path(workdir) if workdir is not None else None

            def runner(m: ModelKind) -> tuple[bool, str]:
                return _default_probe(
                    m, workdir=workdir_path, timeout_s=timeout_s
                )

        else:
            runner = probe_fn

        try:
            result = runner(model_kind)
            ok = bool(result[0])
            detail = str(result[1]) if len(result) > 1 else ""
        except Exception as exc:
            ok = False
            detail = f"probe exception: {exc}"

        with self._mutex:
            self._load()
            entry = self._models.get(model_kind.value)
            if entry is None or entry != reserved:
                return False, "probe superseded by a newer pool update"
            entry.notes = detail[:300]
            if ok:
                self._apply_success(entry, now_ts)
            elif not detail.startswith(("inconclusive:", "probe exception:")):
                kind = classify_provider_error(model_kind, 1, detail, "")
                if kind == "QUOTA_COOLDOWN" or _is_deprecated(model_kind, detail) or (
                    kind == "TASK_ERROR"
                    and re.search(r"still cooling|retry-after", detail, re.I)
                ):
                    self._apply_failure(entry, detail, now_ts)
            self._save()
            return ok, detail or ("probe succeeded" if ok else "probe inconclusive")

    # ---------------------------------------------------------------- selection
    def _model_tier_for(
        self, model: ModelKind, failed_effort: EffortLevel
    ) -> tuple[int, EffortLevel] | None:
        exact_tier = CAPABILITY_TIERS.get((model, failed_effort))
        tiers = [
            (effort, tier)
            for (candidate_model, effort), tier in CAPABILITY_TIERS.items()
            if candidate_model == model
        ]
        if not tiers:
            return None
        if exact_tier is not None:
            return exact_tier, failed_effort
        best_tier = min(tier for _effort, tier in tiers)
        same_tier = [
            effort for effort, tier in tiers if tier == best_tier
        ]
        same_tier.sort(
            key=lambda effort: (
                1
                if (
                    effort == EffortLevel.MAX
                    and failed_effort != EffortLevel.MAX
                )
                else 0,
                abs(
                    _EFFORT_STRENGTH[effort]
                    - _EFFORT_STRENGTH[failed_effort]
                ),
                -_EFFORT_STRENGTH[effort],
            )
        )
        return best_tier, same_tier[0]

    def select_with_wakeup(
        self,
        failed_model: ModelKind | str | None = None,
        failed_effort: EffortLevel | str | None = None,
        node_role: NodeRole | str = NodeRole.LEAF,
        available_models: Sequence[ModelKind | str] | None = None,
        *,
        write_mode: WriteMode | str = WriteMode.WORKTREE_WRITE,
        now: float | datetime | None = None,
        min_probe_interval_s: float | None = _DEFAULT_PROBE_INTERVAL_SECONDS,
        workdir: Path | str | None = None,
        timeout_s: float = 20.0,
        probe_fn: ProbeFn | None = None,
        allow_upgrade: bool = True,
        allow_downgrade_manager: bool = False,
    ) -> WakeupSelectionResult:
        if failed_model is None:
            raise ValueError("failed_model is required")
        if available_models is None:
            raise ValueError("available_models is required")

        failed_kind = _coerce_model(failed_model)
        effort = _coerce_effort(failed_effort)
        if effort is None:
            effort = (
                EffortLevel.LOW
                if failed_kind == ModelKind.DSH
                else EffortLevel.HIGH
            )
        role = _coerce_role(node_role)
        write = _coerce_write_mode(write_mode)
        available = _normalize_models(available_models)
        now_ts = _coerce_now(now)

        snapshot = self.get_status(available, now_ts)["models"]
        model_states = {model: snapshot[model.value]["state"] for model in available}

        failed_tier = CAPABILITY_TIERS.get((failed_kind, effort), 2)
        non_healthy = {
            model for model, state in model_states.items() if state != "HEALTHY"
        }
        probe_log: list[dict[str, Any]] = []

        # Step 1: healthy same-tier peer swap, zero probes.
        step1 = select_handoff_candidate(
            failed_model=failed_kind,
            failed_effort=effort,
            node_role=role,
            write_mode=write,
            available_models=available,
            cooled_down_models=non_healthy,
            allow_upgrade=allow_upgrade,
            allow_downgrade_manager=allow_downgrade_manager,
        )
        if (
            step1.strategy == "PEER_SWAP"
            and step1.to_model is not None
            and model_states.get(step1.to_model, "HEALTHY") == "HEALTHY"
        ):
            return WakeupSelectionResult(
                decision=step1,
                woke_up_model=None,
                probe_log=[],
                earliest_reset_at=None,
            )

        # Step 2: probe wakeable HALF_OPEN / COOLDOWN same-tier or stronger models
        # BEFORE allowing any downgrade.
        wakeable: list[tuple[int, int, EffortLevel, ModelKind]] = []
        for model in available:
            if model == failed_kind or model not in _ELIGIBLE_MODELS:
                continue
            if model_states[model] not in ("HALF_OPEN", "COOLDOWN"):
                continue
            tier_info = self._model_tier_for(model, effort)
            if tier_info is None:
                continue
            candidate_tier, candidate_effort = tier_info
            if candidate_tier > failed_tier:
                continue
            wakeable.append(
                (
                    0 if candidate_tier == failed_tier else 1,
                    candidate_tier,
                    candidate_effort,
                    model,
                )
            )
        wakeable.sort(
            key=lambda item: (
                item[0],
                item[1],
                _MODEL_PREF.get(item[3], 99),
            )
        )

        for _same_tier_rank, candidate_tier, candidate_effort, model in wakeable:
            ok, detail = self._probe(
                model, now_ts, workdir, timeout_s, probe_fn,
                automatic=True, interval=min_probe_interval_s,
            )
            if not detail:
                continue
            state = self.get_status(model, now_ts)["models"][model.value]["state"]
            probe_log.append(
                {
                    "model": model.value,
                    "ok": ok,
                    "detail": detail,
                    "message": detail,
                    "timestamp": now_ts,
                    "state": state,
                }
            )
            if ok and state == "HEALTHY":
                strategy = (
                    "PEER_SWAP"
                    if candidate_tier == failed_tier
                    else "UPGRADE_FALLBACK"
                )
                decision = FallbackDecision(
                    strategy=strategy,
                    to_model=model,
                    to_effort=candidate_effort,
                    requires_escalation=False,
                    reason_text=(
                        f"Wake-up probe succeeded for {model.value}:"
                        f"{candidate_effort.value} after {failed_kind.value}:"
                        f"{effort.value} failure; model restored to HEALTHY."
                    ),
                )
                return WakeupSelectionResult(
                    decision=decision,
                    woke_up_model=model,
                    probe_log=probe_log,
                    earliest_reset_at=None,
                )

        # Step 3: standard fallback after probes, plus earliest known quota reset.
        # Re-read effective states because failed probes may have changed them.
        snapshot = self.get_status(available, now_ts)["models"]
        # CLIs without a verified quota probe can rejoin after the deadline.
        # Their first real task is the health check. Keep the state HALF_OPEN
        # until that succeeds and never count a version string as evidence.
        unprobed = set(available) - {ModelKind.CODEX, ModelKind.CLAUDE, ModelKind.ANTIGRAVITY}
        cooled_for_fallback = {
            model for model in available
            if snapshot[model.value]["state"] != "HEALTHY"
            and not (model in unprobed and snapshot[model.value]["state"] == "HALF_OPEN")
        }
        fallback = select_handoff_candidate(
            failed_model=failed_kind,
            failed_effort=effort,
            node_role=role,
            write_mode=write,
            available_models=available,
            cooled_down_models=cooled_for_fallback,
            allow_upgrade=allow_upgrade,
            allow_downgrade_manager=allow_downgrade_manager,
        )

        earliest = min(
            (reset for model in cooled_for_fallback
             if (reset := snapshot[model.value]["cooldown_until"]) is not None
             and reset > now_ts),
            default=None,
        )

        return WakeupSelectionResult(
            decision=fallback,
            woke_up_model=None,
            probe_log=probe_log,
            earliest_reset_at=earliest,
        )
