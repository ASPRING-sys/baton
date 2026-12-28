"""Run-scoped quota observer. Only a confirmed, bound, failed turn may transfer Root."""
from __future__ import annotations

import argparse
import json
import os
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path

from baton.agy_quota import read_agy_usage
from baton.checkpoint import preflight
from baton.codex_quota import read_codex_usage
from baton.config import load_global_config
from baton.handshake import load_active_session
from baton.models import EffortLevel, HandoffReason, ModelKind, NodeStatus, validate_run_id_str
from baton.catalog import native_default
from baton.registry import default_target, routing_order
from baton.supervisor.adapters import AgyCliAdapter
from baton.supervisor.locks import FileMutex


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def sample(thread_id: str | None, *, providers: set[str] | None = None) -> dict:
    """A provider outage must not discard the other provider's data."""
    cfg = load_global_config()
    result = {}
    for name, enabled, query in (
        ("codex", cfg.codex_enabled, lambda: read_codex_usage(thread_id)),
        ("agy", cfg.antigravity_enabled, lambda: read_agy_usage(str(AgyCliAdapter().agy_cmd))),
    ):
        if providers is not None and name not in providers:
            result[name] = {"state": "skipped"}
            continue
        if not enabled:
            result[name] = {"state": "disabled"}
            continue
        try:
            result[name] = {"state": "ok", **query()}
        except (OSError, ValueError, RuntimeError, OverflowError) as error:
            # Do not persist CLI output, exception messages, identity, or prompts.
            result[name] = {"state": "unknown", "error_kind": type(error).__name__}
    return result


def decide(snapshot: dict, turn_id: str | None) -> str:
    codex = snapshot["codex"]
    if codex["state"] != "ok":
        return "unknown"
    turn = codex.get("turn", {})
    if turn_id and turn.get("id") != turn_id:
        return "turn_changed" if turn.get("id") else "unknown"
    if turn.get("state") == "completed":
        return "finished"
    if codex.get("ordinary_allowed") is not False:
        if codex.get("ordinary_allowed") is not True:
            return "unknown"
        return "low" if any(
            (codex.get(slot) or {}).get("used_percent", 0) >= 80
            for slot in ("primary", "secondary")
        ) else "available"
    # A second app-server can report a *live* Desktop turn as interrupted.
    if not (turn_id and turn.get("state") == "failed" and turn.get("ended") is True
            and turn.get("quota_error") is True):
        return "blocked_unconfirmed"
    agy = snapshot["agy"]
    group = native_default(ModelKind(default_target("watch"))).quota_group
    groups = [g for g in agy.get("groups", []) if group and g["name"].casefold() == group.casefold()]
    if (agy["state"] != "ok" or len(groups) != 1 or not groups[0]["buckets"]
            or any(b["remaining_fraction"] <= 0 for b in groups[0]["buckets"])):
        return "gemini_unavailable"
    return "confirmed"


class Monitor:
    def __init__(self, repo: Path, run_id: str):
        self.repo = repo.resolve()
        self.run_id = validate_run_id_str(run_id)
        self.directory = self.repo / ".baton" / "daemon" / self.run_id
        self.events = self.directory / "events.jsonl"
        self.lock = FileMutex(self.directory / "watch.lock")
        self.stop = self.directory / "stop"

    def record(self, kind: str, **data) -> None:
        event = {"time": _now(), "run_id": self.run_id, "event": kind, **data}
        with self.events.open("a", encoding="utf-8") as f:
            f.write(json.dumps(event, ensure_ascii=False, allow_nan=False) + "\n")
            f.flush()
            os.fsync(f.fileno())

    def active(self) -> bool:
        session = load_active_session(self.repo)
        return bool(session and session.run_id == self.run_id and session.root_agent == ModelKind.CODEX)

    def watch(self, thread_id: str | None, turn_id: str | None, takeover: bool,
              interval: int, duration: int, once: bool = False) -> dict:
        if not self.active():
            raise ValueError("An active Codex-rooted run is required")
        if takeover and (not thread_id or not turn_id or once):
            raise ValueError("Automatic handoff requires watch, --thread-id and --turn-id")
        if not self.lock.acquire(blocking=False):
            raise ValueError("Monitor already running")
        try:
            self.stop.unlink(missing_ok=True)
            (self.directory / "service.json").unlink(missing_ok=True)
            deadline = time.monotonic() + duration
            self.record("started", thread_id=thread_id, turn_id=turn_id, takeover=takeover)
            previous = None
            held_busy = False
            result = {"decision": "inactive"}
            while self.active() and not self.stop.exists() and time.monotonic() < deadline:
                snapshot = sample(thread_id)
                decision = decide(snapshot, turn_id)
                result = {"decision": decision, **snapshot}
                self.record("sample", **result)
                if decision != previous:
                    self.record("transition", old=previous, new=decision)
                if once or (turn_id and decision in ("turn_changed", "finished")):
                    held_busy = False
                    break
                if takeover and decision == previous == "confirmed":
                    if self.stop.exists() or not self.active() or time.monotonic() >= deadline:
                        break
                    handoff, retryable = self._attempt_transfer(thread_id, turn_id, deadline, confirmed=True)
                    if not retryable:
                        result["handoff"] = handoff
                        held_busy = False
                        break
                    held_busy = True
                elif decision != "confirmed":
                    held_busy = False
                previous = decision
                wake = min(deadline, time.monotonic() + interval)
                while time.monotonic() < wake and not self.stop.exists():
                    time.sleep(min(1, max(0, wake - time.monotonic())))
            if held_busy and self.active() and (self.stop.exists() or time.monotonic() >= deadline):
                result["handoff"] = "held"
            return result
        finally:
            try:
                self.record("stopped")
            finally:
                self.lock.release()

    def status(self) -> dict:
        from baton.detached import state

        latest = {}
        last = {}
        action = {}
        if self.events.exists():
            with self.events.open(encoding="utf-8") as f:
                for line in f:
                    try:
                        event = json.loads(line)
                    except ValueError:
                        continue
                    last = event
                    if event.get("event") == "started":
                        action = {}
                        latest = {}
                    elif event.get("event") == "sample":
                        latest = event
                    elif event.get("event") != "stopped":
                        action = event
        service = state(self)
        session = load_active_session(self.repo)
        from baton.commander import commander_journal_path
        from baton.supervisor.runner import TreeRuntime

        return {"running": self.lock.locked(), "latest": latest, "last": last,
                "delivery": TreeRuntime(self.repo).delivery_status(self.run_id) or None,
                "journal": str(commander_journal_path(self.repo, self.run_id)),
                "service": service, "last_action": action, "stop_requested": self.stop.exists(),
                "root_agent": session.root_agent.value if session and session.run_id == self.run_id else None,
                "events": str(self.events)}

    def transfer(self, thread_id: str, turn_id: str) -> str:
        """One attempt, never a chain of agents. Claim under Baton locks, then run."""
        return self._attempt_transfer(thread_id, turn_id)[0]

    def _attempt_transfer(
        self, thread_id: str, turn_id: str, deadline: float | None = None,
        *, confirmed: bool = False,
    ) -> tuple[str, bool]:
        """Return the public handoff result and whether another poll is safe."""
        from baton.cli import _invoke_commander_cli
        from baton.commander import CommanderSession
        from baton.supervisor.runner import TreeRuntime

        rt = TreeRuntime(self.repo)
        rid = self.run_id
        target = ModelKind(default_target("watch"))

        def hold(reason: str, retryable: bool = False) -> tuple[str, bool]:
            self.record("handoff_held", reason=reason)
            return "held", retryable

        try:
            if not self.active():
                return hold("root_changed")
            if self.stop.exists() or not load_global_config().antigravity_enabled:
                return hold("disabled")
            buf_lock = rt._get_buffer_lock(rid, "root")
            if not buf_lock.acquire(blocking=False):
                return hold("busy", retryable=True)
            try:
                run_lock = rt._get_run_lock(rid)
                if not run_lock.acquire(blocking=False):
                    return hold("busy", retryable=True)
                try:
                    root = rt.store.get_node(rid, "root")
                    if not self.active() or not root or root.model != ModelKind.CODEX:
                        return hold("root_changed")
                    if root.status != NodeStatus.RUNNING or root.terminating:
                        return hold("root_not_running")
                    if self.stop.exists() or not load_global_config().antigravity_enabled:
                        return hold("disabled")
                    claim = self.directory / f"{turn_id}.claim"
                    if claim.exists():
                        return hold("already_claimed")
                    if (rt.store.pending_merges(rid)
                            or any(rt.has_worker(rid, n) for n in rt.store.list_nodes(rid))):
                        return hold("busy", retryable=True)
                    session = CommanderSession(
                        rt, rid, available_models=[target], max_failovers=0,
                        executor_fn=lambda model, effort, prompt: _invoke_commander_cli(
                            session, model, effort, prompt, timeout_s=300
                        ),
                    )
                    def reconfirm(_dirty: bool) -> bool:
                        return decide(sample(thread_id), turn_id) == "confirmed"

                    reason = preflight(rt, rid, root, lambda: session._require_available(target),
                                       reconfirm if confirmed else None)
                    if reason:
                        return hold(reason, retryable=reason in ("busy", "buffer_changed"))
                    # Git and provider checks can outlive the watch or a stop request.
                    if self.stop.exists() or not self.active():
                        return hold("stopped" if self.stop.exists() else "root_changed")
                    if deadline is not None and time.monotonic() >= deadline:
                        return hold("expired")
                    try:
                        claim.touch(exist_ok=False)
                    except FileExistsError:
                        return hold("already_claimed")
                    self.record("handoff_requested", thread_id=thread_id, turn_id=turn_id,
                                model=native_default(target).profile_id)
                    _, record = session.swap_commander(
                        target, EffortLevel.LOW, reason=HandoffReason.QUOTA_EXHAUSTED,
                        profile_id=native_default(target).profile_id, note="Confirmed terminal Codex usage limit",
                    )
                    self.record("root_swapped", handoff_id=record.handoff_id,
                                savepoint_commit=record.savepoint_commit)
                finally:
                    run_lock.release()
            finally:
                buf_lock.release()
            # Only the Baton contract and journal are passed, never the host transcript.
            outcome = session.run_turn(
                "Continue the unfinished Baton task in this root buffer. "
                "Do not finalize, publish, spawn subagents or change user settings. "
                "Return a short progress report. Task: " + root.contract.goal
            )
            state = "handoff_completed" if outcome.success else "handoff_failed"
            self.record(state, exit_code=outcome.exit_code)
            return state, False
        except Exception as error:
            # Never automatically retry after a possibly successful ownership change.
            self.record("handoff_failed", error_kind=type(error).__name__)
            return "handoff_failed", False


def add_binding_options(parser) -> None:
    parser.add_argument("--thread-id", help="Codex thread UUID (defaults to CODEX_THREAD_ID)")
    parser.add_argument("--turn-id", help="Bind to one Codex turn UUID")
    parser.add_argument("--interval", type=int, help="Seconds between observations (default: start 30, watch 120)")
    parser.add_argument("--host-pid", type=int, help="Authorize takeover after this long-lived host exits")
    parser.add_argument("--targets", default=",".join(routing_order("daemon")),
                        help="Ordered successor allow-list for detached takeover")
    parser.add_argument("--max-turns", type=int, default=3, help="Progress turns per successor (1 to 10)")
    parser.add_argument("--duration", type=int, help="Lifetime in seconds (default: start 86400, watch 3600)")


def start_service(monitor: Monitor, args: argparse.Namespace) -> dict:
    from baton.detached import start

    pid_only = args.host_pid is not None and not args.thread_id and not args.turn_id
    if args.interval is None:
        args.interval = 5 if pid_only else 30
    if args.duration is None:
        args.duration = 86400
    if args.interval < (1 if pid_only else 30) or args.duration <= 0 or not 1 <= args.max_turns <= 10:
        raise ValueError("Use a positive duration, interval >=30 (PID only >=1), max-turns 1..10")
    return start(monitor, args)


def add_parser(sub) -> None:
    parser = sub.add_parser("daemon", help="Monitor Codex and agy quotas for a Baton run")
    parser.add_argument("action", choices=("once", "watch", "start", "status", "stop", "notify"))
    parser.add_argument("--repo", type=Path, default=Path.cwd())
    parser.add_argument("--run-id")
    parser.add_argument("--instance", help="Detached instance UUID for a trusted terminal failure hook")
    parser.add_argument("--event", choices=["quota_exhausted"], help="Confirmed terminal failure only")
    add_binding_options(parser)
    parser.add_argument("--takeover", action="store_true",
                        help="Enable confirmed takeover (watch: one Gemini turn; start: detached succession)")


def run(args: argparse.Namespace) -> int:
    try:
        session = load_active_session(args.repo)
        rid = args.run_id or (session.run_id if session else None)
        if not rid:
            raise ValueError("Pass --run-id or start a Baton run")
        monitor = Monitor(args.repo, rid)
        if args.action == "notify":
            from baton.detached import notify

            result = notify(monitor, args.instance, args.event)
        elif args.action == "start":
            result = start_service(monitor, args)
        elif args.action == "stop":
            with FileMutex(monitor.directory / "start.lock"):
                if monitor.lock.locked():
                    monitor.stop.touch()
                result = {"stop_requested": monitor.stop.exists()}
        elif args.action == "status":
            result = monitor.status()
        else:
            if args.host_pid is not None:
                raise ValueError("--host-pid requires daemon start")
            args.interval = 120 if args.interval is None else args.interval
            args.duration = 3600 if args.duration is None else args.duration
            if args.interval < 30 or args.duration <= 0:
                raise ValueError("Use --interval >= 30 and a positive --duration")
            thread = args.thread_id or os.getenv("CODEX_THREAD_ID")
            result = monitor.watch(
                str(uuid.UUID(thread)) if thread else None,
                str(uuid.UUID(args.turn_id)) if args.turn_id else None,
                args.takeover, args.interval, args.duration, once=args.action == "once",
            )
        print(json.dumps(result, indent=2))
        return 1 if result.get("handoff") in ("held", "handoff_failed") else 0
    except (OSError, ValueError, RuntimeError) as exc:
        print(json.dumps({"error": str(exc) if isinstance(exc, ValueError) else type(exc).__name__}))
        return 1
