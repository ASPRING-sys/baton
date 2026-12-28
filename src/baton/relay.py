"""Run-scoped succession. Evidence, ownership and inference are separate steps."""
from __future__ import annotations

import hashlib
import os
import uuid

from baton import daemon
from baton.checkpoint import preflight
from baton.commander import CommanderSession
from baton.config import detect_local_adapters, load_global_config
from baton.daemon_routing import candidate_models
from baton.handshake import load_active_session
from baton.host_process import host_exited, process_token
from baton.models import EffortLevel, HandoffReason, ModelKind, NodeStatus
from baton.supervisor.runner import TreeRuntime


def bind(monitor: daemon.Monitor, args) -> dict:
    """Resolve one specific owner before detachment. Never infer a PID from a short-lived shell."""
    session = load_active_session(monitor.repo)
    rt = TreeRuntime(monitor.repo)
    root = rt.store.get_node(monitor.run_id, "root")
    if (not session or session.run_id != monitor.run_id or not root or root.terminating
            or root.status != NodeStatus.RUNNING or session.root_agent != root.model):
        raise ValueError("An active run with a matching, running Root is required")
    from baton.catalog import resolve_target

    targets = [resolve_target(item.strip()) for item in args.targets.split(",")]
    if any(m in (ModelKind.HUMAN, ModelKind.MOCK) for m in targets):
        raise ValueError("Use real provider names in --targets")
    pid = args.host_pid
    token = None
    if pid is not None:
        if pid <= 1 or pid == os.getpid():
            raise ValueError("Specify the long-lived host PID")
        token = process_token(pid)
        if not token:
            raise ValueError("Host process is not running")
    thread = args.thread_id
    if root.model == ModelKind.CODEX and (not pid or args.turn_id):
        thread = thread or os.getenv("CODEX_THREAD_ID")
    if thread and root.model != ModelKind.CODEX:
        raise ValueError("A Codex thread can only be bound to a Codex Root")
    thread = str(uuid.UUID(thread)) if thread else None
    turn = str(uuid.UUID(args.turn_id)) if args.turn_id else None
    if turn and not thread:
        raise ValueError("--turn-id needs --thread-id or CODEX_THREAD_ID")
    if args.takeover and thread and (not turn or getattr(args, "auto_bind", False)):
        current = daemon.read_codex_usage(thread).get("turn", {})
        # A secondary app-server may call a live Desktop turn 'interrupted'.
        # Binding is safe; this state alone never authorizes inference.
        if (not current.get("id") or current.get("ended") is not False
                or current.get("state") not in ("inProgress", "interrupted")):
            raise ValueError("No active Codex turn to bind. Provide explicit thread and turn IDs.")
        active_turn = str(uuid.UUID(current["id"]))
        if turn and turn != active_turn:
            raise ValueError("Requested turn is not the active Codex turn")
        turn = active_turn
    if args.takeover and not (turn or token):
        raise ValueError("Bind a Codex turn or use --host-pid for a long-lived host")
    return dict(owner=root.model.value, generation=root.retry_count, host_pid=pid, host_token=token,
                thread_id=thread, turn_id=turn, targets=[m.value for m in targets],
                takeover=args.takeover, duration=args.duration, interval=args.interval,
                max_turns=args.max_turns)


def _eligible(rt, rid, current, targets, snapshot, attempted):
    from baton.catalog import list_installed_profiles

    info = detect_local_adapters(load_global_config())
    available = {ModelKind(m) for m in info["available_models"]}
    blocked = rt.get_cooled_down_models(rid) | {ModelKind(m) for m in info["cooling_models"]}
    for profile in list_installed_profiles(list(available)):
        if profile.provider not in blocked:
            available.add(profile.target)
    return candidate_models(
        current, targets, snapshot=snapshot, excluded=attempted,
        available=available, blocked=blocked,
    )


_RETRYABLE = ("busy", "writer_unconfirmed", "buffer_changed")


class Relay:
    def __init__(self, monitor: daemon.Monitor, options: dict):
        self.m, self.opts = monitor, options
        self.rt, self.rid = TreeRuntime(monitor.repo), monitor.run_id
        self.owner = ModelKind(options["owner"])
        root = None if "generation" in options else self.rt.store.get_node(self.rid, "root")
        self.generation = options.get("generation", root.retry_count if root else -1)
        self._initial_generation = self.generation
        duration = options.get("duration")
        self.deadline = options.get(
            "deadline", float("inf") if duration is None else daemon.time.monotonic() + duration
        )
        self.attempted = {self.owner}
        self.targets = [ModelKind(x) for x in options["targets"]]

    def same_owner(self) -> bool:
        session = load_active_session(self.m.repo)
        root = self.rt.store.get_node(self.rid, "root")
        return bool(session and session.run_id == self.rid and session.root_agent == self.owner
                    and root and root.model == self.owner and root.retry_count == self.generation)

    def _inactive_reason(self) -> str | None:
        if self.m.stop.exists():
            return "stopped"
        if daemon.time.monotonic() >= self.deadline:
            return "expired"
        if not self.same_owner():
            return "root_changed"
        root = self.rt.store.get_node(self.rid, "root")
        return "root_not_running" if not root or root.status != NodeStatus.RUNNING or root.terminating else None

    def current(self) -> bool:
        return self._inactive_reason() is None

    def _snapshot(self, thread: str | None) -> dict:
        providers = set()
        if thread or (ModelKind.CODEX in self.targets and ModelKind.CODEX not in self.attempted):
            providers.add("codex")
        if ModelKind.ANTIGRAVITY in self.targets and ModelKind.ANTIGRAVITY not in self.attempted:
            providers.add("agy")
        return daemon.sample(thread, providers=providers)

    def observe(self) -> tuple[str, dict]:
        opt = self.opts
        if (opt["host_pid"] and not opt["turn_id"] and opt.get("instance")
                and (self.m.directory / f"{opt['instance']}.quota").exists()):
            return "quota_exhausted", self._snapshot(None)
        exited = opt["host_pid"] and host_exited(opt["host_pid"], opt["host_token"])
        if not opt["thread_id"] and opt["host_pid"] and not exited:
            return "host_alive", {}
        if not opt["takeover"]:
            return "observing", daemon.sample(opt["thread_id"])
        snapshot = self._snapshot(opt["thread_id"])
        if opt["turn_id"]:
            decision = daemon.decide(snapshot, opt["turn_id"])
            if decision in ("finished", "turn_changed"):
                return decision, snapshot
            if decision in ("confirmed", "gemini_unavailable"):
                return "quota_exhausted", snapshot
            if not exited or decision == "unknown":
                return decision, snapshot
        return ("host_exited" if exited else "observing"), snapshot

    def watch(self) -> None:
        previous = None
        while not self.m.stop.exists() and daemon.time.monotonic() < self.deadline:
            # Finalization clears the active session and removes the Root checkout.
            # A matching approved delivery can still be running at that point.
            if self.opts["takeover"] and self._watch_delivery():
                return
            if not self.current():
                return
            decision, snapshot = self.observe()
            if not self.current():
                continue
            self.m.record("sample", decision=decision, **snapshot)
            if decision in ("finished", "turn_changed"):
                return
            if self.opts["takeover"] and decision in ("host_exited", "quota_exhausted"):
                # Host exit is kernel evidence. A quota failure needs consecutive observations.
                if decision == "host_exited" or not self.opts["turn_id"] or previous == decision:
                    if self.takeover(decision, snapshot, confirmed=True) != "retry":
                        return
            previous = decision
            wake = min(self.deadline, daemon.time.monotonic() + self.opts["interval"])
            while daemon.time.monotonic() < wake and not self.m.stop.exists():
                daemon.time.sleep(min(1, max(0, wake - daemon.time.monotonic())))

    def _watch_delivery(self) -> bool:
        """Wait out a live writer. Only reconcile a verified, orphaned plan."""
        from baton import delivery

        waiting = False
        while not self.m.stop.exists() and daemon.time.monotonic() < self.deadline:
            state = self.rt.delivery_status(self.rid)
            if (not state or state["owner"] != self.owner.value
                    or state["generation"] != self.generation):
                return False
            if state["running"]:
                if not waiting:
                    self.m.record("delivery_wait", delivery_id=state["id"])
                    waiting = True
                daemon.time.sleep(0.25)
                continue
            if state["step"] in ("completed", "failed"):
                if state.get("failure") == "finalize" and self.current():
                    # The active Root can still diagnose a failed gate.
                    return False
                self.m.record("delivery_" + state["step"], delivery_id=state["id"])
                return True
            session = load_active_session(self.m.repo)
            if session and (session.run_id != self.rid or session.root_agent != self.owner):
                self.m.record("delivery_held", reason="session_active")
                return True
            if self.current():
                self.m.record("delivery_held", reason="unverified_finalize")
                return False
            # Fixed steps already have explicit authorization. No new model or
            # quota probe is needed to replace a crashed delivery worker.
            self.m.record("delivery_takeover", delivery_id=state["id"])
            try:
                delivery.execute(self.rt, self.rid, expected=state["id"])
            except (OSError, ValueError, RuntimeError) as exc:
                self.m.record("delivery_held", reason=type(exc).__name__)
            else:
                self.m.record("delivery_completed", delivery_id=state["id"])
            return True
        return True

    def _reconfirm(self, reason: str, dirty: bool) -> bool:
        if self.generation != self._initial_generation:
            # Our own successor CLI returned a terminal quota failure.
            return reason == "quota_exhausted"
        if not self.current() or self.observe()[0] != reason:
            return False
        # A trusted PID-only hook authorizes clean handoff. Before saving files,
        # also require the original host process to have stopped writing.
        if dirty and not self.opts["turn_id"] and reason == "quota_exhausted":
            return bool(self.opts["host_pid"] and host_exited(
                self.opts["host_pid"], self.opts["host_token"]
            ))
        return True

    def _session(self, models: list[ModelKind]) -> CommanderSession:
        from baton.cli import _invoke_commander_cli

        session = CommanderSession(
            self.rt, self.rid, available_models=models, max_failovers=0,
            executor_fn=lambda m, e, p: _invoke_commander_cli(session, m, e, p, timeout_s=300),
        )
        return session

    def _claim(self, reason: str, session: CommanderSession, target: ModelKind,
               *, confirmed: bool, reconfirm=None, note: str | None = None) -> str:
        """Check out-of-process workers under the same lock order as normal merges."""
        rt, rid = self.rt, self.rid
        buf, run = rt._get_buffer_lock(rid, "root"), rt._get_run_lock(rid)
        if not buf.acquire(blocking=False):
            return "busy"
        try:
            if not run.acquire(blocking=False):
                return "busy"
            try:
                if state := self._inactive_reason():
                    return state
                if self.generation == self._initial_generation and self.opts.get("turn_id"):
                    # Same claim as foreground watch, including across daemon restarts.
                    key = self.opts["turn_id"]
                else:
                    ident = f"{self.generation}:{self.owner.value}:{self.opts.get('host_token')}"
                    key = hashlib.sha256(ident.encode()).hexdigest()
                claim = self.m.directory / f"{key}.claim"
                if claim.exists():
                    return "already_claimed"
                if rt.store.pending_merges(rid) or any(rt.has_worker(rid, n) for n in rt.store.list_nodes(rid)):
                    return "busy"
                root = rt.store.get_node(rid, "root")
                check = (reconfirm or (lambda dirty: self._reconfirm(reason, dirty))) if confirmed else None
                hold = preflight(rt, rid, root, lambda: session._require_available(target), check)
                if state := self._inactive_reason():
                    return state
                if hold:
                    return hold
                claim.parent.mkdir(parents=True, exist_ok=True)
                try:
                    claim.touch(exist_ok=False)
                except FileExistsError:
                    return "already_claimed"
                self.m.record("handoff_requested", source=self.owner.value, target=target.value,
                              generation=self.generation, reason=reason)
                node, record = session.swap_commander(
                    target, EffortLevel.LOW,
                    reason=(HandoffReason.HOST_EXITED if reason == "host_exited"
                            else HandoffReason.QUOTA_EXHAUSTED),
                    note=note or f"Detached Baton daemon: {reason}",
                )
                self.owner, self.generation = target, node.retry_count
                self.attempted.add(target)
                self.m.record("root_swapped", handoff_id=record.handoff_id, target=target.value,
                              savepoint_commit=record.savepoint_commit)
                # The dead host may have left worker records without a live process.
                recovered = rt.resume_run(rid, clean_locks=False)["recovered_nodes"]
                if recovered:
                    self.m.record("workers_recovered", nodes=recovered)
                return "claimed"
            finally:
                run.release()
        finally:
            buf.release()

    def takeover(self, reason: str, snapshot: dict, *, confirmed: bool = False) -> str:
        lease = self.rt._commander_lease(self.rid)
        if not lease.acquire(blocking=False):
            self.m.record("handoff_held", reason="busy")
            return "retry"
        try:
            # The daemon alone controls the fallback list. No wake-up probes or implicit retries.
            while self.current():
                choices = _eligible(self.rt, self.rid, self.owner, self.targets, snapshot, self.attempted)
                if not choices:
                    self.m.record("handoff_held", reason="no_successor")
                    return "retry" if len(self.attempted) == 1 else "held"
                session = self._session(choices)
                claim = self._claim(reason, session, choices[0], confirmed=confirmed)
                if claim != "claimed":
                    self.m.record("handoff_held", reason=claim)
                    return "retry" if claim in _RETRYABLE and len(self.attempted) == 1 else "held"
                result = self._continue(session)
                if result != "quota_exhausted":
                    return result
                reason, snapshot = result, self._snapshot(None)
            return "inactive"
        finally:
            lease.release()

    def transfer_once(self, *, confirmed: bool = False, reconfirm=None) -> tuple[str, bool]:
        """Single foreground takeover turn under the shared lease and claim path."""
        def hold(reason: str, retryable: bool = False) -> tuple[str, bool]:
            self.m.record("handoff_held", reason=reason)
            return "held", retryable

        try:
            if state := self._inactive_reason():
                return hold(state)
            if not daemon.load_global_config().antigravity_enabled:
                return hold("disabled")
            lease = self.rt._commander_lease(self.rid)
            if not lease.acquire(blocking=False):
                return hold("busy", retryable=True)
            try:
                target = self.targets[0]
                session = self._session([target])
                claim = self._claim("quota_exhausted", session, target, confirmed=confirmed,
                                    reconfirm=reconfirm, note="Confirmed terminal Codex usage limit")
                if claim != "claimed":
                    return hold(claim, retryable=claim in _RETRYABLE)
                goal = self.rt.store.get_node(self.rid, "root").contract.goal
                # Only the Baton contract and journal are passed, never the host transcript.
                outcome = session.run_turn(
                    "Continue the unfinished Baton task in this root buffer. "
                    "Do not finalize, publish, spawn subagents or change user settings. "
                    "Return a short progress report. Task: " + goal
                )
                state = "handoff_completed" if outcome.success else "handoff_failed"
                self.m.record(state, exit_code=outcome.exit_code)
                return state, False
            finally:
                lease.release()
        except Exception as error:
            # Never automatically retry after a possibly successful ownership change.
            self.m.record("handoff_failed", error_kind=type(error).__name__)
            return "handoff_failed", False

    def _continue(self, session: CommanderSession) -> str:
        root = self.rt.store.get_node(self.rid, "root")
        prompt = (
            f"Continue this existing Baton run in the Root buffer. Repo: {self.m.repo}. "
            "Inspect existing work before editing. Do not repeat completed work, start another Root, "
            "change permissions, publish or finalize. Use Baton only for delegation. "
            "Give a short progress report. Only if more work is needed after concrete progress, "
            "end with a separate line [BATON_CONTINUE]. Task: " + root.contract.goal
        )
        checkout = self.rt.worktrees.buffer_dir(self.rid, "root")
        for number in range(1, self.opts["max_turns"] + 1):
            if not self.current():
                return "inactive"
            before = self.rt.worktrees._rev_parse("HEAD", cwd=checkout)
            self.m.record("successor_turn", model=self.owner.value, number=number)
            outcome = session.run_turn(prompt)
            if not outcome.success:
                self.m.record("handoff_failed", exit_code=outcome.exit_code)
                if outcome.failovers and outcome.failovers[-1].error_kind == "QUOTA_COOLDOWN":
                    return "quota_exhausted"
                return "failed"
            if outcome.assistant_message.rstrip().split("\n")[-1].strip() != "[BATON_CONTINUE]":
                self.m.record("handoff_completed", model=self.owner.value, turns=number)
                return "done"
            if before == self.rt.worktrees._rev_parse("HEAD", cwd=checkout):
                self.m.record("handoff_held", reason="no_progress")
                return "held"
            prompt = (
                "Continue from the committed progress. Do not publish, finalize, start another Root "
                "or change permissions. End with [BATON_CONTINUE] only if needed."
            )
        self.m.record("handoff_held", reason="turn_limit")
        return "held"
