"""v0.11 Single-Terminal Meta-Harness Commander Loop.

The commander is the live Root agent driven from one terminal REPL.  When the
active Root provider fails (for example Codex hits its 5-hour quota), the
session performs an in-place Root Failover inside the *same* terminal:
classify the error, ask the compute pool for a healthy commander (with wake-up
resurrection of previously cooled providers), swap Root in SQLite +
``active_session.json``, inject a ``[ROOT FAILOVER TAKEOVER]`` banner into the
prompt, and immediately retry the user's turn on the new commander.
"""

from __future__ import annotations

import inspect
import json
import os
import re
import subprocess
from functools import partial
from datetime import datetime, timezone
from pathlib import Path
from threading import Event
from typing import Any, Callable, Protocol, Sequence, runtime_checkable

from pydantic import BaseModel, ConfigDict, Field

from baton.catalog import (
    ComputeProfile,
    default_profile_for_provider,
    format_pool_table,
    list_installed_profiles,
    resolve_profile,
    translate_effort,
)
from baton.store import InvariantViolationError
from baton.models import (
    EffortLevel,
    HandoffReason,
    HandoffRecord,
    ModelKind,
    NodeRole,
    utc_now,
    validate_run_id_str,
)
from baton.pool import GlobalComputePool
from baton.resilience import (
    FallbackDecision,
    classify_provider_error,
    headless_tool_denied,
)

MAX_JOURNAL_TURNS = 24
MAX_JOURNAL_FAILOVERS = 48

# ---------------------------------------------------------------------------
# Compute pool protocol + standalone fallback
# ---------------------------------------------------------------------------


@runtime_checkable
class ComputePoolProtocol(Protocol):
    """Minimal compute-pool contract used by the commander failover loop."""

    def record_failure(self, model: ModelKind, error_kind: str = "", reason: str = "") -> None: ...

    def select_with_wakeup(
        self,
        *,
        failed_model: ModelKind,
        failed_effort: EffortLevel | None = None,
        available_models: Sequence[ModelKind] = (),
        cooled_down_models: Any = frozenset(),
        probe_fn: Callable[[ModelKind], bool] | None = None,
        node_role: NodeRole = NodeRole.ROOT,
    ) -> Any: ...


def _default_pool() -> ComputePoolProtocol:
    """Construct the single GlobalComputePool implementation."""
    return GlobalComputePool()


# Backward-compatible alias for callers importing the former shadow-pool name.
# GlobalComputePool is the only compute-pool implementation.
_InMemoryFallbackPool = GlobalComputePool


# ---------------------------------------------------------------------------
# Pydantic contracts
# ---------------------------------------------------------------------------


class CommanderTurn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    turn_index: int = Field(default=1, ge=1)
    user_message: str
    assistant_message: str = ""
    commander_model: ModelKind
    commander_effort: EffortLevel | None = None
    success: bool = True
    exit_code: int = 0
    created_at: datetime = Field(default_factory=utc_now)


class CommanderFailoverEvent(BaseModel):
    model_config = ConfigDict(extra="forbid")

    turn_index: int = Field(default=1, ge=1)
    from_model: ModelKind
    from_effort: EffortLevel | None = None
    to_model: ModelKind | None = None
    to_effort: EffortLevel | None = None
    error_kind: str = ""
    reason: str = ""
    all_exhausted: bool = False
    created_at: datetime = Field(default_factory=utc_now)


class CommanderJournal(BaseModel):
    model_config = ConfigDict(extra="forbid")

    run_id: str
    turns: list[CommanderTurn] = Field(default_factory=list)
    failovers: list[CommanderFailoverEvent] = Field(default_factory=list)
    commander_model: ModelKind | None = None
    commander_effort: EffortLevel | None = None
    commander_profile_id: str | None = None

    def append_turn(self, turn: CommanderTurn) -> None:
        self.turns.append(turn)
        if len(self.turns) > MAX_JOURNAL_TURNS:
            self.turns = self.turns[-MAX_JOURNAL_TURNS:]

    def append_failover(self, event: CommanderFailoverEvent) -> None:
        self.failovers.append(event)
        if len(self.failovers) > MAX_JOURNAL_FAILOVERS:
            self.failovers = self.failovers[-MAX_JOURNAL_FAILOVERS:]


class CommanderExecOutcome(BaseModel):
    model_config = ConfigDict(extra="forbid")

    exit_code: int = 0
    stdout: str = ""
    stderr: str = ""
    timed_out: bool = False
    cancelled: bool = False

    @property
    def ok(self) -> bool:
        return self.exit_code == 0 and not self.timed_out and not self.cancelled


class CommanderTurnResult(BaseModel):
    model_config = ConfigDict(extra="forbid")

    turn_index: int = 1
    user_message: str
    assistant_message: str = ""
    commander_model: ModelKind
    commander_effort: EffortLevel | None = None
    success: bool = True
    all_exhausted: bool = False
    exit_code: int = 0
    error: str | None = None
    summary: str = ""
    failovers: list[CommanderFailoverEvent] = Field(default_factory=list)


# ---------------------------------------------------------------------------
# Journal persistence
# ---------------------------------------------------------------------------


def commander_journal_path(repo_root: str | Path, run_id: str) -> Path:
    rid = validate_run_id_str(run_id)
    return Path(repo_root).resolve() / ".baton" / f"commander_journal_{rid}.json"


def load_journal(repo_root: str | Path, run_id: str) -> CommanderJournal:
    rid = validate_run_id_str(run_id)
    path = commander_journal_path(repo_root, rid)
    if not path.is_file():
        return CommanderJournal(run_id=rid)
    raw = path.read_text(encoding="utf-8")
    journal = CommanderJournal.model_validate_json(raw)
    if journal.run_id != rid:
        raise ValueError(
            f"Commander journal run_id mismatch: expected {rid!r}, got {journal.run_id!r}"
        )
    if any(b.turn_index <= a.turn_index for a, b in zip(journal.turns, journal.turns[1:])):
        raise ValueError("Commander journal turns must have strictly increasing turn_index")
    return journal


def save_journal(repo_root: str | Path, journal: CommanderJournal) -> Path:
    path = commander_journal_path(repo_root, journal.run_id)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = path.with_name(
        f"{path.name}.{os.getpid()}.{datetime.now(timezone.utc).timestamp():.6f}.tmp"
    )
    tmp_path.write_text(journal.model_dump_json(indent=2) + "\n", encoding="utf-8")
    os.replace(tmp_path, path)
    return path


# ---------------------------------------------------------------------------
# Prompt builder
# ---------------------------------------------------------------------------


def _model_label(model: ModelKind, effort: EffortLevel | None) -> str:
    return f"{model.value}:{effort.value if effort else 'default'}"


def build_commander_prompt(
    rt: Any,
    run_id: str,
    user_message: str,
    journal: CommanderJournal,
    *,
    failover_banner: str | None = None,
) -> str:
    """Build the single-terminal commander prompt from live tree state + journal."""
    lines: list[str] = ["[BATON COMMANDER SESSION]", f"- run_id: {run_id}"]
    try:
        tree = rt.get_tree_view(run_id)
    except Exception as exc:  # pragma: no cover - defensive prompt construction
        tree = {"run_id": run_id, "nodes": [], "error": str(exc)}
    root_node = None
    for node in tree.get("nodes", []):
        if node.get("node_id") == "root":
            root_node = node
            break
    if root_node is not None:
        lines.append(
            f"- active_root: {_model_label(ModelKind(root_node['model']), None)} "
            f"| status: {root_node.get('status')}"
        )
    if tree.get("base_branch"):
        lines.append(f"- base_branch: {tree.get('base_branch')}")

    if failover_banner:
        lines.append("")
        lines.append(failover_banner.strip())

    lines.append("")
    lines.append("[ACTIVE TREE]")
    if tree.get("nodes"):
        for node in tree["nodes"]:
            lines.append(
                f"- {node.get('node_id')} ({node.get('role')}) "
                f"model={node.get('model')} effort={node.get('effort')} "
                f"status={node.get('status')} parent={node.get('parent_id')}"
            )
    else:
        lines.append("- (no nodes)")

    if any(n.get("status") == "FAILED" for n in tree.get("nodes", [])):
        for repair in rt.recovery_actions(run_id):
            lines.extend([
                "[VERIFY_FAILED] Fix only the child checkout. Never merge manually or cancel to accept.",
                f"- child: {repair['node_id']} | checkout: {repair['worktree']}",
                f"- allowed: {repair['allowed_paths']} | forbidden: {repair['forbidden_paths']}",
                f"- gate: {repair['verify_cmd']}",
                f"- after repair, run from {rt.repo_root}: {repair['after_repair']}",
                "- If this host cannot edit the child, ask the operator to run from the repo:",
                f"  {repair['delegate_repair']} and then merge normally once READY_TO_MERGE.",
            ])

    recent_turns = journal.turns[-8:]
    lines.append("")
    lines.append("[RECENT CONVERSATION]")
    if recent_turns:
        for turn in recent_turns:
            user_text = turn.user_message[:600]
            assistant_text = turn.assistant_message[:600]
            lines.append(
                f"Turn {turn.turn_index} "
                f"({_model_label(turn.commander_model, turn.commander_effort)}):"
            )
            lines.append(f"  User: {user_text}")
            lines.append(f"  Commander: {assistant_text}")
    else:
        lines.append("- (fresh session)")

    if journal.failovers:
        recent_failovers = journal.failovers[-5:]
        lines.append("")
        lines.append("[RECENT FAILOVERS]")
        for ev in recent_failovers:
            target = (
                _model_label(ev.to_model, ev.to_effort)
                if ev.to_model is not None
                else "ALL_EXHAUSTED"
            )
            lines.append(
                f"- turn {ev.turn_index}: "
                f"{_model_label(ev.from_model, ev.from_effort)} -> {target} "
                f"[{ev.error_kind}]"
            )

    lines.append("")
    lines.append("[USER MESSAGE]")
    lines.append(user_message)
    lines.append("")
    lines.append(
        "Respond as the live Root Commander. You may delegate children with `baton spawn` "
        "and inspect state with slash commands in the terminal. "
        "Terminal delivery uses one /finalize command with only approved options "
        "(--tag NAME, --push, --release, --keep-worktrees). Release requires a tag and push. "
        "Never publish from the worker checkout."
    )
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# Commander session
# ---------------------------------------------------------------------------


def _normalize_selection(choice: Any) -> tuple[ModelKind, EffortLevel | None] | None:
    if choice is None:
        return None
    if isinstance(choice, tuple) and len(choice) == 2:
        raw_model, raw_effort = choice
        if raw_model is None:
            return None
        model = raw_model if isinstance(raw_model, ModelKind) else ModelKind(str(raw_model))
        effort = None
        if raw_effort is not None:
            effort = raw_effort if isinstance(raw_effort, EffortLevel) else EffortLevel(str(raw_effort))
        return model, effort
    if isinstance(choice, ModelKind):
        return choice, None
    if isinstance(choice, str):
        try:
            return ModelKind(choice), None
        except ValueError:
            return None
    if isinstance(choice, FallbackDecision):
        if choice.strategy == "EXHAUSTED_NO_CANDIDATE" or choice.to_model is None:
            return None
        return choice.to_model, choice.to_effort
    if isinstance(choice, dict):
        if choice.get("all_exhausted") or choice.get("exhausted"):
            return None
        raw_model = choice.get("to_model", choice.get("model"))
        raw_effort = choice.get("to_effort", choice.get("effort"))
        return _normalize_selection((raw_model, raw_effort))
    raw_model = getattr(choice, "to_model", None)
    if raw_model is None:
        raw_model = getattr(choice, "model", None)
    if raw_model is None:
        return None
    raw_effort = getattr(choice, "to_effort", None)
    if raw_effort is None:
        raw_effort = getattr(choice, "effort", None)
    return _normalize_selection((raw_model, raw_effort))


def _coerce_exec_outcome(raw: Any) -> CommanderExecOutcome:
    if isinstance(raw, CommanderExecOutcome):
        return raw
    if isinstance(raw, tuple):
        parts = list(raw) + [None, None, None]
        exit_code = int(parts[0] if parts[0] is not None else 1)
        stdout = str(parts[1] or "")
        stderr = str(parts[2] or "")
        return CommanderExecOutcome(exit_code=exit_code, stdout=stdout, stderr=stderr)
    if isinstance(raw, dict):
        return CommanderExecOutcome(
            exit_code=int(raw.get("exit_code", 1)),
            stdout=str(raw.get("stdout", raw.get("stdout_tail", "")) or ""),
            stderr=str(raw.get("stderr", raw.get("stderr_tail", "")) or ""),
            timed_out=bool(raw.get("timed_out", False)),
            cancelled=bool(raw.get("cancelled", False)),
        )
    exit_code = int(getattr(raw, "exit_code", 1))
    stdout = getattr(raw, "stdout", None)
    if stdout is None:
        stdout = getattr(raw, "stdout_tail", "")
    stderr = getattr(raw, "stderr", None)
    if stderr is None:
        stderr = getattr(raw, "stderr_tail", "")
    return CommanderExecOutcome(
        exit_code=exit_code,
        stdout=str(stdout or ""),
        stderr=str(stderr or ""),
        timed_out=bool(getattr(raw, "timed_out", False)),
        cancelled=bool(getattr(raw, "cancelled", False)),
    )


def _call_supported(fn: Callable[..., Any], kwargs: dict[str, Any]) -> Any:
    """Call ``fn`` with the subset of kwargs its signature accepts."""
    try:
        sig = inspect.signature(fn)
    except (TypeError, ValueError):
        return fn(**kwargs)
    params = sig.parameters
    if any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values()):
        return fn(**kwargs)
    filtered = {k: v for k, v in kwargs.items() if k in params}
    return fn(**filtered)


def _extract_commander_user_text(prompt: str) -> str:
    marker = "[USER MESSAGE]\n"
    if marker in prompt:
        tail = prompt.split(marker, 1)[1]
        end = tail.find("\n\nRespond as the live Root Commander")
        if end != -1:
            tail = tail[:end]
        if tail.strip():
            return tail.strip()
    return prompt


class CommanderSession:
    """Single-terminal live Root Commander with same-terminal Root Failover."""

    def __init__(
        self,
        rt: Any,
        run_id: str,
        *,
        executor_fn: Callable[[ModelKind, EffortLevel | None, str], Any] | None = None,
        pool: ComputePoolProtocol | None = None,
        probe_fn: Callable[[ModelKind], bool] | None = None,
        available_models: Sequence[ModelKind] | None = None,
        default_effort: EffortLevel | None = EffortLevel.HIGH,
        journal: CommanderJournal | None = None,
        max_failovers: int = 8,
    ) -> None:
        self.rt = rt
        self.run_id = validate_run_id_str(run_id)
        self.repo_root = Path(rt.repo_root).resolve()
        self.executor_fn = executor_fn
        self.pool: ComputePoolProtocol = pool if pool is not None else _default_pool()
        self.probe_fn = probe_fn
        self.default_effort = default_effort
        self.max_failovers = max(0, int(max_failovers))
        self.journal = journal if journal is not None else load_journal(self.repo_root, self.run_id)
        self._seen_turn_index = max((t.turn_index for t in self.journal.turns), default=0)
        self.exit_requested = False
        self.commander_profile_id: str | None = None
        self.commander_model, self.commander_effort = self.pick_initial_commander()
        self.available_models = (
            [self.commander_model] if available_models is None
            else [ModelKind(m) for m in available_models]
        )

    @classmethod
    def for_cli(cls, rt, run_id: str, *, timeout_s: float = 300.0, **options) -> CommanderSession:
        """Opt in to live execution. Plain sessions still require an explicit executor."""
        session = cls(rt, run_id, **options)
        session.executor_fn = partial(cls._invoke_cli_commander, session, timeout_s=timeout_s)
        return session

    def _invoke_cli_commander(
        self,
        model: ModelKind,
        effort: EffortLevel | None,
        prompt: str,
        *,
        timeout_s: float = 300.0,
        cancel_event: Event | None = None,
    ) -> CommanderExecOutcome:
        """Run a single supervised turn in the current Root worktree."""
        if cancel_event is not None and cancel_event.is_set():
            return CommanderExecOutcome(
                exit_code=1,
                stderr="Root command cancelled before start",
                cancelled=True,
            )
        if model == ModelKind.MOCK:
            user_text = _extract_commander_user_text(prompt)
            return CommanderExecOutcome(
                exit_code=0,
                stdout=f"[mock commander] {user_text}",
            )
        try:
            from baton.supervisor.adapters import get_adapter

            root = self.rt.store.get_node(self.run_id, "root")
            if root is None:
                return CommanderExecOutcome(
                    exit_code=1, stderr=f"Root node missing for run {self.run_id}"
                )
            self._assert_owner()
            worktree = Path(root.worktree_path) if root.worktree_path else self.repo_root
            exec_node = root.model_copy(
                update={"model": model, "effort": effort, "role": NodeRole.ROOT}
            )
            adapter = get_adapter(model)
            base_env: dict[str, str] | None = None
            profile_id = self.commander_profile_id
            if profile_id:
                profile = resolve_profile(str(profile_id))
                if profile is not None and profile.provider_model_arg:
                    base_env = {
                        **os.environ,
                        "BATON_MODEL_OVERRIDE": profile.provider_model_arg,
                    }
            prepared = adapter.prepare(exec_node, worktree, prompt, base_env=base_env)
            try:
                result = self.rt.execute_commander(
                    exec_node,
                    prepared,
                    max(1.0, float(timeout_s)),
                    cancel_event=cancel_event,
                )
            except (OSError, subprocess.SubprocessError, RuntimeError, ValueError) as exc:
                # A local precondition/commit failure must not start a model handoff.
                return CommanderExecOutcome(exit_code=1, stderr=str(exc), cancelled=True)
            return CommanderExecOutcome(
                exit_code=result.exit_code, stdout=result.stdout_tail, stderr=result.stderr_tail,
                timed_out=result.timed_out, cancelled=result.cancelled,
            )
        except subprocess.TimeoutExpired:
            return CommanderExecOutcome(
                exit_code=1,
                stderr=f"Commander {model.value} timed out after {timeout_s}s",
                timed_out=True,
            )
        except Exception as exc:
            return CommanderExecOutcome(
                exit_code=1,
                stderr=f"{type(exc).__name__}: {exc}",
            )

    # -- properties ---------------------------------------------------------

    @property
    def current_model(self) -> ModelKind:
        return self.commander_model

    @property
    def current_effort(self) -> EffortLevel | None:
        return self.commander_effort

    # -- commander selection / swap ----------------------------------------

    def pick_initial_commander(self) -> tuple[ModelKind, EffortLevel | None]:
        root = self.rt.store.get_node(self.run_id, "root")
        if root is None:
            raise RuntimeError(f"Root node not found for run {self.run_id!r}")
        self._owner_generation = root.retry_count
        model = root.model
        profile = default_profile_for_provider(model)
        effort = root.effort or self.default_effort
        if self.journal.commander_model == model:
            if self.journal.commander_profile_id:
                profile = resolve_profile(self.journal.commander_profile_id)
                if profile is None or model not in (profile.provider, profile.target):
                    raise ValueError("Invalid saved Commander profile for root model")
            if root.effort is None:
                effort = self.journal.commander_effort
        self.commander_profile_id = profile.profile_id if profile else None
        return model, effort

    def refresh_owner(self) -> tuple[bool, list[CommanderTurn]]:
        """Read-only sync of live Root owner, generation, config, and new journal turns."""
        run_lock = self.rt._get_run_lock(self.run_id)
        if not run_lock.acquire(blocking=False):
            return False, []
        try:
            journal_path = commander_journal_path(self.repo_root, self.run_id)
            disk_journal = (
                load_journal(self.repo_root, self.run_id)
                if journal_path.is_file()
                else None
            )
            seen_turn_index = max(
                self._seen_turn_index,
                max((t.turn_index for t in self.journal.turns), default=0),
            )
            prev_state = (
                self.commander_model,
                self._owner_generation,
                self.commander_effort,
                self.commander_profile_id,
            )
            prev_journal = self.journal
            prev_generation = self._owner_generation
            prev_profile_id = self.commander_profile_id
            try:
                if disk_journal is not None:
                    self.journal = disk_journal
                model, effort = self.pick_initial_commander()
            except Exception:
                self.journal = prev_journal
                self._owner_generation = prev_generation
                self.commander_profile_id = prev_profile_id
                raise

            self.commander_model = model
            self.commander_effort = effort
            new_turns = (
                [t for t in disk_journal.turns if t.turn_index > seen_turn_index]
                if disk_journal is not None
                else []
            )
            self._seen_turn_index = new_turns[-1].turn_index if new_turns else seen_turn_index
            changed = (
                self.commander_model,
                self._owner_generation,
                self.commander_effort,
                self.commander_profile_id,
            ) != prev_state
            return changed, new_turns
        finally:
            run_lock.release()

    def _assert_owner(self) -> None:
        self.rt._check_commander_lease(self.run_id)
        root = self.rt.store.get_node(self.run_id, "root")
        if not root or root.model != self.commander_model or root.retry_count != self._owner_generation:
            raise InvariantViolationError("Root changed. Reload the Commander session.")

    def persist_commander_state(self) -> None:
        with self.rt._get_run_lock(self.run_id):
            self._assert_owner()
            self.journal.commander_model = self.commander_model
            self.journal.commander_effort = self.commander_effort
            self.journal.commander_profile_id = self.commander_profile_id
            save_journal(self.repo_root, self.journal)

    def _require_available(self, model: ModelKind) -> None:
        if model == ModelKind.MOCK:
            return
        if model not in self.available_models:
            raise ValueError(f"{model.value} is not installed/enabled")
        if model in self.rt.get_cooled_down_models(self.run_id):
            raise ValueError(f"{model.value} is cooling down")
        status_fn = getattr(self.pool, "get_status", None)
        if status_fn:
            status = status_fn([model])
            if model.value in status.get("cooldown", ()) or model.value in status.get("unavailable", ()):
                raise ValueError(f"{model.value} is cooling down or unavailable")

    def swap_commander(
        self,
        to_model: ModelKind,
        to_effort: EffortLevel | None = None,
        *,
        reason: HandoffReason = HandoffReason.QUOTA_EXHAUSTED,
        note: str = "",
        profile_id: str | None = None,
    ) -> tuple[Any, HandoffRecord]:
        """Swap Root model in-place in state.db and mirror it into active_session.json."""
        target_model = to_model if isinstance(to_model, ModelKind) else ModelKind(str(to_model))
        target_effort = to_effort
        if target_effort is not None and not isinstance(target_effort, EffortLevel):
            target_effort = EffortLevel(str(target_effort))

        if reason == HandoffReason.MANUAL_HANDOFF:
            self._require_available(target_model)
        elif target_model not in self.available_models:
            raise ValueError(f"{target_model.value} is not installed/enabled")
        profile = resolve_profile(profile_id) if profile_id else default_profile_for_provider(target_model)
        if profile_id and (profile is None or target_model not in (profile.provider, profile.target)):
            raise ValueError(f"Invalid Commander profile {profile_id!r}")

        with self.rt._get_run_lock(self.run_id):
            self._assert_owner()
            updated_node, record, _ = self.rt.handoff_node(
                run_id=self.run_id,
                node_id="root",
                to_model=target_model,
                to_effort=target_effort,
                reason=reason,
                note=note,
                clean_rollback=False,
                resume_with_adapter=False,
            )

            # A successful wake-up can supersede a run-local cooldown.
            if reason != HandoffReason.MANUAL_HANDOFF:
                with self.rt.store._write_tx() as conn:
                    conn.execute(
                        "DELETE FROM model_cooldowns WHERE run_id=? AND model=?",
                        (self.run_id, target_model.value),
                    )

            self._owner_generation = updated_node.retry_count
            self.commander_model = target_model
            self.commander_effort = target_effort
            self.commander_profile_id = profile.profile_id if profile is not None else None
            self.persist_commander_state()
        return updated_node, record

    # -- pool helpers -------------------------------------------------------

    def installed_profiles(self) -> list[ComputeProfile]:
        return list_installed_profiles(self.available_models)

    def _active_prompt_label(self) -> str:
        if self.commander_profile_id:
            for profile in self.installed_profiles():
                if profile.profile_id == self.commander_profile_id:
                    eff = self.commander_effort.value if self.commander_effort else "default"
                    return f"{profile.harness}/{profile.model_name}:{eff}"
        return _model_label(self.commander_model, self.commander_effort)

    def _record_pool_failure(self, model: ModelKind, error_kind: str, reason: str) -> None:
        try:
            _call_supported(
                self.pool.record_failure,
                {
                    "model": model,
                    "failed_model": model,
                    "error_kind": error_kind,
                    "kind": error_kind,
                    "reason": reason,
                    "message": reason,
                    "run_id": self.run_id,
                },
            )
        except Exception:
            pass

    def _select_with_wakeup(
        self,
        failed_model: ModelKind,
        failed_effort: EffortLevel | None,
        error_kind: str,
    ) -> tuple[ModelKind, EffortLevel | None] | None:
        if failed_model == ModelKind.MOCK or not self.available_models:
            return None
        cooled = set(self.rt.get_cooled_down_models(self.run_id))
        # Keep run-local cooldowns visible to the shared global pool.
        if cooled and hasattr(self.pool, "get_status"):
            for cooled_model in cooled:
                try:
                    state = (
                        self.pool.get_status([cooled_model])
                        .get("models", {})
                        .get(cooled_model.value, {})
                        .get("state", "HEALTHY")
                    )
                    if state == "HEALTHY":
                        self._record_pool_failure(
                            cooled_model, "QUOTA_COOLDOWN", "run-local cooldown"
                        )
                except Exception:
                    continue

        probe_fn: Callable[[ModelKind], Any] | None = self.probe_fn
        if probe_fn is not None:
            user_probe = probe_fn

            def _adapted_probe(model: ModelKind) -> tuple[bool, str]:
                try:
                    raw = user_probe(model)
                except Exception as exc:
                    return False, f"probe exception: {exc}"
                if isinstance(raw, tuple):
                    ok = bool(raw[0]) if raw else False
                    detail = str(raw[1]) if len(raw) > 1 else ""
                    return ok, detail
                return bool(raw), ""

            probe_fn = _adapted_probe
        elif os.environ.get("BATON_DISABLE_LIVE_PROBE", "").strip() == "1":
            def _disabled_probe(model: ModelKind) -> tuple[bool, str]:
                return False, "live wake-up probe disabled by BATON_DISABLE_LIVE_PROBE=1"

            probe_fn = _disabled_probe
        try:
            raw = _call_supported(
                self.pool.select_with_wakeup,
                {
                    "failed_model": failed_model,
                    "model": failed_model,
                    "failed_effort": failed_effort,
                    "effort": failed_effort,
                    "available_models": list(self.available_models),
                    "cooled_down_models": cooled,
                    "probe_fn": probe_fn,
                    "node_role": NodeRole.ROOT,
                    "error_kind": error_kind,
                    "run_id": self.run_id,
                },
            )
        except Exception:
            return None
        raw = getattr(raw, "decision", raw)
        return _normalize_selection(raw)

    def _execute(
        self,
        model: ModelKind,
        effort: EffortLevel | None,
        prompt: str,
        *,
        cancel_event: Event | None = None,
    ) -> CommanderExecOutcome:
        if self.executor_fn is None:
            return CommanderExecOutcome(
                exit_code=1,
                stderr="No commander executor_fn configured for this session",
            )
        try:
            kwargs: dict[str, Any] = {}
            if cancel_event is not None:
                try:
                    sig = inspect.signature(self.executor_fn)
                except (TypeError, ValueError):
                    sig = None
                if sig is not None:
                    params = sig.parameters
                    if "cancel_event" in params or any(
                        p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values()
                    ):
                        kwargs["cancel_event"] = cancel_event
            raw = self.executor_fn(model, effort, prompt, **kwargs)
        except Exception as exc:
            return CommanderExecOutcome(
                exit_code=1,
                stderr=f"{type(exc).__name__}: {exc}",
            )
        return _coerce_exec_outcome(raw)

    # -- live turn loop -----------------------------------------------------

    def run_turn(
        self,
        user_message: str,
        *,
        max_failovers: int | None = None,
        on_event: Callable[[str], Any] | None = None,
        cancel_event: Event | None = None,
    ) -> CommanderTurnResult:
        self._assert_owner()
        self._require_available(self.commander_model)
        turn_index = (self.journal.turns[-1].turn_index + 1) if self.journal.turns else 1
        max_swaps = self.max_failovers if max_failovers is None else max(0, int(max_failovers))
        turn_failovers: list[CommanderFailoverEvent] = []
        failover_banner: str | None = None
        last_outcome = CommanderExecOutcome(exit_code=1, stderr="turn did not execute")

        while True:
            if cancel_event is not None and cancel_event.is_set():
                message = "Root command cancelled"
                return CommanderTurnResult(
                    turn_index=turn_index, user_message=user_message, assistant_message=message,
                    commander_model=self.commander_model, commander_effort=self.commander_effort,
                    success=False, exit_code=1, error=message,
                    summary=message, failovers=turn_failovers,
                )
            if on_event is not None:
                try:
                    on_event(
                        f"... running {_model_label(self.commander_model, self.commander_effort)}"
                    )
                except Exception:
                    pass
            prompt = build_commander_prompt(
                self.rt,
                self.run_id,
                user_message,
                self.journal,
                failover_banner=failover_banner,
            )
            outcome = self._execute(
                self.commander_model,
                self.commander_effort,
                prompt,
                cancel_event=cancel_event,
            )
            last_outcome = outcome
            if outcome.cancelled:
                message = outcome.stderr or "Root command cancelled"
                return CommanderTurnResult(
                    turn_index=turn_index, user_message=user_message, assistant_message=message,
                    commander_model=self.commander_model, commander_effort=self.commander_effort,
                    success=False, exit_code=outcome.exit_code or 1, error=message,
                    summary=message, failovers=turn_failovers,
                )
            self._assert_owner()
            if outcome.ok:
                from baton.metrics import extract_provider_final_text

                cleaned = extract_provider_final_text(outcome.stdout or "").strip()
                assistant_message = (
                    cleaned or outcome.stderr.strip() or "(no output)"
                )
                try:
                    record_ok = getattr(self.pool, "record_success", None)
                    if self.commander_model != ModelKind.MOCK and callable(record_ok):
                        record_ok(self.commander_model)
                except Exception:
                    pass
                turn = CommanderTurn(
                    turn_index=turn_index,
                    user_message=user_message,
                    assistant_message=assistant_message,
                    commander_model=self.commander_model,
                    commander_effort=self.commander_effort,
                    success=True,
                    exit_code=0,
                )
                self.journal.append_turn(turn)
                self.persist_commander_state()
                return CommanderTurnResult(
                    turn_index=turn_index,
                    user_message=user_message,
                    assistant_message=assistant_message,
                    commander_model=self.commander_model,
                    commander_effort=self.commander_effort,
                    success=True,
                    all_exhausted=False,
                    exit_code=0,
                    summary=assistant_message,
                    failovers=turn_failovers,
                )

            failed_model = self.commander_model
            failed_effort = self.commander_effort
            kind = classify_provider_error(
                failed_model,
                outcome.exit_code,
                outcome.stdout,
                outcome.stderr,
            )
            reason_text = (
                (outcome.stderr or outcome.stdout).strip()[:500]
                or ("timed out" if outcome.timed_out else f"exit={outcome.exit_code}")
            )

            if kind == "TASK_ERROR" and headless_tool_denied(failed_model, outcome.stdout, outcome.stderr):
                # Changing model cannot grant the current host access to a sibling checkout.
                summary = (
                    "Antigravity denied a tool in headless mode. Root retained. "
                    "For a failed verification, use the child-local handoff in baton report --json."
                )
                self.journal.append_turn(CommanderTurn(
                    turn_index=turn_index, user_message=user_message, assistant_message=summary,
                    commander_model=failed_model, commander_effort=failed_effort,
                    success=False, exit_code=outcome.exit_code,
                ))
                self.persist_commander_state()
                return CommanderTurnResult(
                    turn_index=turn_index, user_message=user_message, assistant_message=summary,
                    commander_model=failed_model, commander_effort=failed_effort,
                    success=False, exit_code=outcome.exit_code, error=summary,
                    summary=summary, failovers=turn_failovers,
                )

            if kind in ("QUOTA_COOLDOWN", "MODEL_DEPRECATED"):
                try:
                    self.rt.mark_model_cooled_down(
                        self.run_id,
                        failed_model,
                        error_kind=kind,
                        stdout=outcome.stdout or "",
                        stderr=outcome.stderr or "",
                    )
                except Exception:
                    pass
            else:
                # `mark_model_cooled_down` already records quota/deprecation to the
                # global pool; recording again here would double-count the failure.
                self._record_pool_failure(failed_model, kind, reason_text)

            selection: tuple[ModelKind, EffortLevel | None] | None = None
            if len(turn_failovers) < max_swaps:
                selection = self._select_with_wakeup(failed_model, failed_effort, kind)
            else:
                reason_text = f"Failover limit reached ({max_swaps}) after: {reason_text}"

            if selection is None or selection[0] is None:
                summary = (
                    f"[ROOT FAILOVER EXHAUSTED] Commander {_model_label(failed_model, failed_effort)} "
                    f"failed ({kind}: {reason_text}). No eligible commander remains: all providers "
                    "are cooling down or exhausted. The run is safely paused on the current root; "
                    "wait for quota reset, use `/swap <model>[:<effort>]`, or finalize after recovery."
                )
                if max_swaps == 0:
                    summary = f"Commander stopped ({kind}). Automatic retries disabled for this turn."
                event = CommanderFailoverEvent(
                    turn_index=turn_index,
                    from_model=failed_model,
                    from_effort=failed_effort,
                    to_model=None,
                    to_effort=None,
                    error_kind=kind,
                    reason=reason_text,
                    all_exhausted=max_swaps != 0,
                )
                self.journal.append_failover(event)
                turn_failovers.append(event)
                self.journal.append_turn(
                    CommanderTurn(
                        turn_index=turn_index,
                        user_message=user_message,
                        assistant_message=summary,
                        commander_model=self.commander_model,
                        commander_effort=self.commander_effort,
                        success=False,
                        exit_code=outcome.exit_code,
                    )
                )
                self.persist_commander_state()
                return CommanderTurnResult(
                    turn_index=turn_index,
                    user_message=user_message,
                    assistant_message=summary,
                    commander_model=self.commander_model,
                    commander_effort=self.commander_effort,
                    success=False,
                    all_exhausted=max_swaps != 0,
                    exit_code=outcome.exit_code,
                    error=reason_text,
                    summary=summary,
                    failovers=turn_failovers,
                )

            to_model, to_effort = selection
            if to_effort is None:
                to_effort = failed_effort or self.default_effort
            handoff_reason = (
                HandoffReason.MODEL_DEPRECATED
                if kind == "MODEL_DEPRECATED"
                else (
                    HandoffReason.QUOTA_EXHAUSTED
                    if kind == "QUOTA_COOLDOWN"
                    else HandoffReason.ERROR_FALLBACK
                )
            )
            note = (
                f"Same-terminal Root Failover ({kind}) from "
                f"{_model_label(failed_model, failed_effort)} to "
                f"{_model_label(to_model, to_effort)}: {reason_text}"
            )
            try:
                _node, _record = self.swap_commander(
                    to_model,
                    to_effort,
                    reason=handoff_reason,
                    note=note,
                )
            except Exception as exc:
                # Swapping failed (e.g. invariant): surface as exhausted rather than crashing REPL.
                summary = (
                    f"[ROOT FAILOVER EXHAUSTED] Could not swap commander to "
                    f"{_model_label(to_model, to_effort)}: {type(exc).__name__}: {exc}"
                )
                event = CommanderFailoverEvent(
                    turn_index=turn_index,
                    from_model=failed_model,
                    from_effort=failed_effort,
                    to_model=None,
                    to_effort=None,
                    error_kind=kind,
                    reason=str(exc)[:500],
                    all_exhausted=True,
                )
                self.journal.append_failover(event)
                turn_failovers.append(event)
                self.journal.append_turn(
                    CommanderTurn(
                        turn_index=turn_index,
                        user_message=user_message,
                        assistant_message=summary,
                        commander_model=self.commander_model,
                        commander_effort=self.commander_effort,
                        success=False,
                        exit_code=outcome.exit_code,
                    )
                )
                self.persist_commander_state()
                return CommanderTurnResult(
                    turn_index=turn_index,
                    user_message=user_message,
                    assistant_message=summary,
                    commander_model=self.commander_model,
                    commander_effort=self.commander_effort,
                    success=False,
                    all_exhausted=True,
                    exit_code=outcome.exit_code,
                    error=str(exc)[:500],
                    summary=summary,
                    failovers=turn_failovers,
                )

            event = CommanderFailoverEvent(
                turn_index=turn_index,
                from_model=failed_model,
                from_effort=failed_effort,
                to_model=to_model,
                to_effort=to_effort,
                error_kind=kind,
                reason=reason_text,
                all_exhausted=False,
            )
            self.journal.append_failover(event)
            turn_failovers.append(event)
            if on_event is not None:
                try:
                    on_event(
                        f"[Root Failover] {_model_label(failed_model, failed_effort)} -> "
                        f"{_model_label(to_model, to_effort)} ({kind})"
                    )
                except Exception:
                    pass
            failover_banner = (
                f"[ROOT FAILOVER TAKEOVER] "
                f"{_model_label(failed_model, failed_effort)} -> "
                f"{_model_label(to_model, to_effort)} | reason={kind} | {reason_text}"
            )
            # Immediate retry on the new commander in the same terminal.
            continue

    # -- slash commands -----------------------------------------------------

    def _pool_snapshot(self) -> dict[str, Any]:
        cooled: set[str] = set()
        try:
            cooled.update(m.value for m in self.rt.get_cooled_down_models(self.run_id))
        except Exception:
            pass
        pool_models: dict[str, Any] = {}
        try:
            get_status = getattr(self.pool, "get_status", None)
            if callable(get_status):
                status = get_status(self.available_models)
                if isinstance(status, dict):
                    cooled.update(str(m) for m in status.get("cooldown", []))
                    cooled.update(str(m) for m in status.get("unavailable", []))
                    raw_models = status.get("models", {})
                    if isinstance(raw_models, dict):
                        pool_models = raw_models
        except Exception:
            pass
        snapshot: dict[str, Any] = {
            "commander": _model_label(self.commander_model, self.commander_effort),
            "installed_pool": [m.value for m in self.available_models],
            "available_models": [m.value for m in self.available_models],
            "cooled_down_models": sorted(cooled),
            "max_failovers": self.max_failovers,
        }
        if pool_models:
            snapshot["pool_states"] = {
                name: (entry.get("state") if isinstance(entry, dict) else str(entry))
                for name, entry in pool_models.items()
            }
        failures = getattr(self.pool, "failures", None)
        if isinstance(failures, dict):
            snapshot["pool_failures"] = {
                (k.value if isinstance(k, ModelKind) else str(k)): v
                for k, v in failures.items()
            }
        return snapshot

    def handle_slash_command(self, line: str) -> str:
        text = (line or "").strip()
        if not text.startswith("/"):
            return text
        parts = text.split()
        cmd = parts[0].lower()
        args = parts[1:]

        if cmd == "/help":
            return (
                "Commander slash commands:\n"
                "  /help                 Show this help\n"
                "  /pool [--json]        Show numbered harness/model pool table (or JSON)\n"
                "  /tree                 Show live Baton state as JSON\n"
                "  /swap <# | harness/model> [fast|balanced|deep|extreme|<native>]  "
                "Manually hand off Root to another model\n"
                "  /report               Show run efficiency report\n"
                "  /finalize [--keep-worktrees] [--detach] [--tag NAME] [--push] [--release] [--verify-cmd CMD] or --resume-delivery\n"
                "  /exit                 Close the commander REPL"
            )

        if cmd == "/pool":
            if "--json" in args:
                return json.dumps(self._pool_snapshot(), indent=2, ensure_ascii=False)
            pool_status: dict[str, Any] | None = None
            try:
                get_status = getattr(self.pool, "get_status", None)
                if callable(get_status):
                    raw_status = get_status(self.available_models)
                    if isinstance(raw_status, dict):
                        pool_status = raw_status
            except Exception:
                pool_status = None
            profiles = self.installed_profiles()
            table = format_pool_table(
                profiles,
                pool_status,
                active_profile_id=self.commander_profile_id,
                active_effort=self.commander_effort,
            )
            return (
                f"{table}\n"
                "Tip: /swap <#> [fast|balanced|deep|extreme|<native>]"
            )

        if cmd == "/tree":
            return json.dumps(self.rt.get_tree_view(self.run_id), indent=2, ensure_ascii=False)

        if cmd == "/swap":
            if not args:
                return (
                    f"Current commander: "
                    f"{_model_label(self.commander_model, self.commander_effort)}"
                )
            spec = args[0]
            raw_effort: str | None = None
            model_part = spec
            if ":" in spec:
                model_part, effort_part = spec.split(":", 1)
                if effort_part:
                    raw_effort = effort_part
                elif len(args) > 1:
                    raw_effort = args[1]
            elif len(args) > 1:
                raw_effort = args[1]

            profiles = self.installed_profiles()
            target_profile = resolve_profile(model_part, profiles)
            effort: EffortLevel | None = None
            if target_profile is None:
                if model_part.strip().casefold() == "mock":
                    target_model = ModelKind.MOCK
                    if raw_effort is not None:
                        try:
                            effort = EffortLevel(raw_effort.strip().casefold())
                        except ValueError:
                            return (
                                f"Invalid effort {raw_effort!r}. "
                                f"Valid: {[e.value for e in EffortLevel]}"
                            )
                    else:
                        effort = self.commander_effort or self.default_effort
                else:
                    known_builtin = resolve_profile(model_part, None)
                    valid_kind: ModelKind | None = None
                    try:
                        valid_kind = ModelKind(model_part)
                    except ValueError:
                        try:
                            valid_kind = ModelKind(model_part.strip().casefold())
                        except ValueError:
                            valid_kind = None
                    if known_builtin is not None or (
                        valid_kind is not None and valid_kind != ModelKind.MOCK
                    ):
                        return (
                            f"Model {model_part!r} is not installed/enabled in the local pool. "
                            f"Available: "
                            f"{[f'{i}:{p.profile_id}' for i, p in enumerate(profiles, 1)]}"
                        )
                    return (
                        f"Invalid model {model_part!r}. "
                        f"Valid: {[m.value for m in ModelKind]}"
                    )
            else:
                translated_effort, err = translate_effort(target_profile, raw_effort)
                if err:
                    return err
                target_model = target_profile.provider
                effort = translated_effort
            old_label = _model_label(self.commander_model, self.commander_effort)
            try:
                _node, record = self.swap_commander(
                    target_model,
                    effort,
                    reason=HandoffReason.MANUAL_HANDOFF,
                    note=f"Manual /swap from {old_label}",
                    profile_id=target_profile.profile_id if target_profile else None,
                )
            except Exception as exc:
                return f"/swap failed: {type(exc).__name__}: {exc}"
            return (
                f"Swapped commander {old_label} -> "
                f"{_model_label(target_model, effort)} (handoff {record.handoff_id})"
            )

        if cmd == "/report":
            try:
                tree = self.rt.get_tree_view(self.run_id)
                metrics = self.rt.get_run_metrics(self.run_id)
                lines = [
                    f"# Baton Run Report · `{self.run_id}`",
                    "",
                    f"- Base branch: `{tree.get('base_branch')}`",
                    f"- Commander: `{_model_label(self.commander_model, self.commander_effort)}`",
                    f"- Nodes: {len(tree.get('nodes', []))}",
                    f"- Journal turns: {len(self.journal.turns)}",
                    f"- Failovers: {len(self.journal.failovers)}",
                    f"- Attempts: {metrics.total_attempts} "
                    f"(accepted {metrics.accepted_attempts}, rework {metrics.rework_attempts})",
                    f"- Total tokens: {metrics.total_tokens}",
                    "",
                    "## Nodes",
                ]
                for node in tree.get("nodes", []):
                    lines.append(
                        f"- `{node.get('node_id')}` ({node.get('role')}) "
                        f"{node.get('model')}:{node.get('effort')} — {node.get('status')}"
                    )
                return "\n".join(lines)
            except Exception as exc:
                return f"Report unavailable: {type(exc).__name__}: {exc}"

        if cmd == "/finalize":
            from baton.finalization import finalize, slash_options

            try:
                options = slash_options(text[len(cmd):])
            except ValueError as exc:
                return f"Usage: /finalize (see /help). {exc}"
            try:
                result = finalize(self.rt, self.run_id, check_owner=self._assert_owner, **options)
            except Exception as exc:
                return f"Finalize failed: {type(exc).__name__}: {exc}"
            self.exit_requested = True
            return "Finalized: " + json.dumps(result, indent=2, ensure_ascii=False, default=str)

        if cmd == "/exit":
            self.exit_requested = True
            return "Commander session closed."

        return f"Unknown command {cmd!r}. Type /help for the command list."

    # -- interactive REPL ---------------------------------------------------

    def run_interactive_repl(
        self,
        input_fn: Callable[[str], str] | None = None,
        output_fn: Callable[[str], Any] | None = None,
    ) -> int:
        read_line = input_fn if input_fn is not None else input
        emit = output_fn if output_fn is not None else print
        self.exit_requested = False
        while not self.exit_requested:
            prompt_label = f"[{self._active_prompt_label()}] you> "
            try:
                raw = read_line(prompt_label)
            except (EOFError, KeyboardInterrupt):
                break
            line = (raw or "").strip()
            if not line:
                continue
            if line.startswith("/"):
                output = self.handle_slash_command(line)
                if output:
                    emit(output)
                continue
            def _emit_live(msg: str) -> None:
                if emit is print:
                    print(msg, flush=True)
                else:
                    emit(msg)

            try:
                result = self.run_turn(line, on_event=_emit_live)
            except KeyboardInterrupt:
                emit("\n[Interrupted] Turn cancelled. You can continue chatting or type /exit.")
                continue
            emit(result.assistant_message)
        return 0
