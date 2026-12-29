"""Run-scoped conversation. Clients submit input independently of model execution."""
from __future__ import annotations

from collections import deque
from collections.abc import Callable
from dataclasses import dataclass
from threading import Condition, Event, Thread
from typing import Literal

from baton.commander import CommanderSession
from baton.models import ModelKind, NodeStatus


@dataclass(frozen=True, slots=True)
class SessionEvent:
    kind: Literal["owner", "progress", "reply", "error"]
    owner: ModelKind
    text: str


class LiveSession:
    """One serial dispatcher per connected client. No inference while idle.

    The worker emits to a thread-safe sink. The run's commander lease serializes
    model turns across clients and the detached relay, including journal writes.
    """

    def __init__(self, commander: CommanderSession, emit: Callable[[SessionEvent], None],
                 *, poll_interval: float = 0.5):
        self.commander = commander
        self._emit = emit
        self._interval = max(0.01, poll_interval)
        self._pending: deque[str] = deque()
        self._cv = Condition()
        self._cancel: Event | None = None
        self._closing = False
        self._worker = Thread(target=self._loop, name=f"chat-{commander.run_id}")
        self._worker.start()

    def submit(self, message: str) -> bool:
        """Accept input now. Return True if it is waiting behind another turn."""
        if not message.strip():
            raise ValueError("Message cannot be empty")
        with self._cv:
            if self._closing:
                raise RuntimeError("Session closed")
            queued = bool(self._pending or self._cancel or
                          self.commander.rt._commander_lease(self.commander.run_id).locked())
            self._pending.append(message)
            self._cv.notify()
            return queued

    def interrupt(self, correction: str = "") -> bool:
        """Signal only this client's active turn. A correction runs before queued text."""
        with self._cv:
            if self._cancel is None or self._cancel.is_set():
                return False
            if correction.strip():
                self._pending.appendleft(correction.strip())
            self._cancel.set()
            return True

    def status(self) -> str:
        c = self.commander
        with self._cv:
            state = "running" if self._cancel else "idle"
            if not self._cancel and c.rt._commander_lease(c.run_id).locked():
                state = "external"
            return f"Root: {c._active_prompt_label()} | {state} | queued: {len(self._pending)}"

    def command(self, line: str) -> str:
        """Queries stay responsive. Never enqueue a mutation for later execution."""
        cmd, *args = line.strip().split(maxsplit=1)
        cmd = cmd.lower()
        if cmd == "/status":
            return self.status()
        if cmd == "/interrupt":
            if self.interrupt(args[0] if args else ""):
                return "Interrupt requested." + (" Correction queued first." if args else "")
            return "No interruptible local turn. No message sent."
        c = self.commander
        if cmd not in ("/swap", "/finalize"):
            return c.handle_slash_command(line)
        with self._cv:
            if self._closing or self._cancel or self._pending or c.rt._commander_lease(c.run_id).locked():
                return "Session busy. Retry after the current work finishes."
            # The command itself checks the owner again under the runtime lock.
            if not self._refresh():
                return "Session busy. Retry after the current work finishes."
            return c.handle_slash_command(line)

    def close(self) -> None:
        """Drain accepted messages on EOF, without waiting on another process forever."""
        with self._cv:
            self._closing = True
            self._cv.notify()
        self._worker.join()

    def _refresh(self) -> bool:
        c = self.commander
        snapshot = c.try_refresh_owner()
        if snapshot is None:
            return False
        changed, turns = snapshot
        if changed:
            self._emit(SessionEvent("owner", c.current_model, c._active_prompt_label()))
        for turn in turns:
            self._emit(SessionEvent("reply" if turn.success else "error", turn.commander_model,
                                    turn.assistant_message))
        return True

    def _loop(self) -> None:
        c = self.commander
        lease = c.rt._commander_lease(c.run_id)
        last_error = None
        while True:
            claimed = False
            try:
                with self._cv:
                    if self._closing and not self._pending:
                        return
                    # Observe peer turns without the lease, but dispatch only after
                    # reading a consistent owner and journal under our own lease.
                    claimed = bool(self._pending) and lease.acquire(blocking=False)
                    if not self._refresh() or not claimed:
                        if claimed:
                            lease.release()
                            claimed = False
                        if self._closing:
                            self._emit(SessionEvent("error", c.current_model,
                                f"Root busy elsewhere. {len(self._pending)} unsent message(s)."))
                            return
                        self._cv.wait(self._interval)
                        continue
                    message = self._pending.popleft()
                    self._cancel = Event()
                c.rt._check_active_run(c.run_id)
                root = c.rt.store.get_node(c.run_id, "root")
                if not root or root.terminating or root.status != NodeStatus.RUNNING:
                    raise RuntimeError("Root is not running. Message not sent.")
                result = c.run_turn(message, cancel_event=self._cancel, on_event=lambda text:
                    self._emit(SessionEvent("progress", c.current_model, text)))
                self._emit(SessionEvent("reply" if result.success else "error",
                                        result.commander_model, result.assistant_message))
                last_error = None
            except Exception as exc:
                detail = f"{type(exc).__name__}: {exc}"
                if self._cancel or detail != last_error:
                    self._emit(SessionEvent("error", c.current_model, detail))
                last_error = detail
                if not self._cancel:
                    with self._cv:
                        if self._closing:
                            return
                        self._cv.wait(self._interval)
            finally:
                if claimed:
                    with self._cv:
                        self._cancel = None
                        lease.release()
