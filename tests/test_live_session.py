"""Offline end-to-end conversation tests with real locks, journals and Git."""
from pathlib import Path
from queue import Queue
from threading import Event
import time

import pytest

from baton import cli, relay
from baton.commander import CommanderExecOutcome, CommanderSession, load_journal
from baton.live_session import LiveSession
from baton.models import ModelKind
from baton.supervisor import TreeRuntime, adapters
from tests.test_bootstrap_runtime import _init_repo
from tests.test_daemon import confirmed
from tests.test_detached import setup
from tests.test_root_supervision import _program


@pytest.fixture
def chat(tmp_path, monkeypatch):
    monkeypatch.setenv("BATON_POOL_STATE_PATH", str(tmp_path / "pool.json"))
    rt = TreeRuntime(_init_repo(tmp_path))
    rid = rt.init_run(goal="test", root_agent=ModelKind.CODEX).run_id
    return CommanderSession.for_cli(rt, rid, available_models=[ModelKind.CODEX, ModelKind.ANTIGRAVITY])


def test_input_remains_live_and_turns_are_serial(chat):
    entered, release = Event(), Event()
    seen, output = [], []

    def execute(model, effort, prompt):
        seen.append(prompt)
        if len(seen) == 1:
            entered.set()
            assert release.wait(6)
        return CommanderExecOutcome(stdout="answer" + str(len(seen)))

    chat.executor_fn = execute

    def commands():
        yield "one"
        assert entered.wait(5)
        yield "two"
        yield "three"
        yield "/status"
        yield "/tree"
        yield "/report"
        yield "/finalize"
        yield "/swap codex"
        assert any("queued: 2" in line for line in output)
        assert any("Baton Run Report" in line for line in output)
        assert any(chat.run_id in line for line in output)
        assert sum("Session busy" in line for line in output) == 2
        assert len(seen) == 1
        release.set()
        yield "/exit"

    lines = commands()
    try:
        cli.run_chat(chat, lambda _: next(lines), output.append)
    finally:
        release.set()
    assert [turn.user_message for turn in chat.journal.turns] == ["one", "two", "three"]
    assert len(seen) == 3 and "answer1" in seen[1] and "answer2" in seen[2]
    assert sum("answer3" in line for line in output) == 1


def test_daemon_reply_and_queued_input_follow_new_owner(setup, monkeypatch):
    monitor, rt, args, calls = setup
    rid = monitor.run_id
    attached = CommanderSession(TreeRuntime(rt.repo_root), rid, available_models=[
        ModelKind.CODEX, ModelKind.ANTIGRAVITY,
    ])
    prompts = []

    def execute(model, effort, prompt):
        prompts.append((model, prompt))
        return CommanderExecOutcome(stdout="received")

    attached.executor_fn = execute
    events = Queue()
    live = LiveSession(attached, events.put, poll_interval=.03)
    daemon = relay.Relay(monitor, relay.bind(monitor, args))
    try:
        with daemon.rt._commander_lease(rid):
            assert daemon.takeover("quota_exhausted", confirmed()) == "done"
            owner = events.get(timeout=5)
            assert owner.kind == "owner" and owner.owner == ModelKind.ANTIGRAVITY
            reply = events.get(timeout=5)
            assert reply.kind == "reply" and reply.text == "done"
            assert live.submit("how did it go?")
            assert "external" in live.command("/status")
            assert "busy" in live.command("/swap codex")
            assert not live.interrupt("never kill a different owner")
            assert not prompts
        assert events.get(timeout=5).kind == "progress"
        assert events.get(timeout=5).text == "received"
    finally:
        live.close()
    assert calls == [ModelKind.ANTIGRAVITY]
    assert len(prompts) == 1 and prompts[0][0] == ModelKind.ANTIGRAVITY
    assert "Commander: done" in prompts[0][1]
    assert [t.assistant_message for t in load_journal(rt.repo_root, rid).turns] == ["done", "received"]
    assert events.empty()


def test_interrupt_redirects_real_local_process_without_failover(chat, monkeypatch):
    rt, rid = chat.rt, chat.run_id
    buf = Path(rt.store.get_node(rid, "root").worktree_path)
    calls = []

    def prepare(self, node, worktree, prompt, **kwargs):
        calls.append(prompt)
        if len(calls) == 1:
            return _program("from pathlib import Path; import time; Path('draft').write_text('v1'); time.sleep(30)")
        return _program("from pathlib import Path; print(Path('draft').read_text())")

    monkeypatch.setattr(adapters.CodexAdapter, "prepare", prepare)
    events = Queue()
    live = LiveSession(chat, events.put, poll_interval=.03)
    try:
        assert not live.interrupt()
        live.submit("original task")
        deadline = time.monotonic() + 8
        while not (buf / "draft").exists() and time.monotonic() < deadline:
            time.sleep(.03)
        assert (buf / "draft").exists()
        assert live.submit("later")
        assert "Correction queued" in live.command("/interrupt change direction")
    finally:
        live.close()
    assert len(calls) == 3
    assert "change direction" in calls[1] and "later" in calls[2]
    assert chat.journal.turns[-1].assistant_message == "v1"
    assert not rt.store.list_handoffs(rid) and not rt.has_worker(rid, "root")
    assert not (rt.repo_root / "draft").exists()
    assert not rt._commander_lease(rid).locked()
    with pytest.raises(RuntimeError, match="closed"):
        live.submit("late")
