"""Tests for CommanderSession.refresh_owner() live Root and journal sync."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

from baton.catalog import default_profile_for_provider
from baton.commander import (
    MAX_JOURNAL_TURNS,
    CommanderExecOutcome,
    CommanderFailoverEvent,
    CommanderJournal,
    CommanderSession,
    CommanderTurn,
    _InMemoryFallbackPool,
    build_commander_prompt,
    commander_journal_path,
    load_journal,
    save_journal,
)
from baton.models import EffortLevel, HandoffReason, ModelKind
from baton.store import InvariantViolationError
from baton.supervisor import TreeRuntime


def _git(repo: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", *args],
        cwd=str(repo),
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=True,
    )
    return proc.stdout.strip()


def _init_repo(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-b", "main")
    _git(repo, "config", "user.name", "Test Bot")
    _git(repo, "config", "user.email", "test@baton.local")
    (repo / "src").mkdir()
    (repo / "src" / "core.py").write_text("X = 1\n", encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "init")
    return repo


def _make_turn(
    turn_index: int,
    model: ModelKind = ModelKind.DSH_PRO,
    effort: EffortLevel | None = EffortLevel.MEDIUM,
) -> CommanderTurn:
    return CommanderTurn(
        turn_index=turn_index,
        user_message=f"user-{turn_index}",
        assistant_message=f"assistant-{turn_index}",
        commander_model=model,
        commander_effort=effort,
    )


def test_refresh_owner_cross_instance_swap_restores_config_context_and_preserves_journal(
    tmp_path: Path,
) -> None:
    repo = _init_repo(tmp_path)
    rt_a = TreeRuntime(repo)
    rt_b = TreeRuntime(repo)
    rid = rt_a.init_run(goal="Follow external takeover", root_agent=ModelKind.CODEX).run_id

    calls_a: list[tuple[ModelKind, EffortLevel | None, str]] = []

    def exec_a(model: ModelKind, effort: EffortLevel | None, prompt: str) -> CommanderExecOutcome:
        calls_a.append((model, effort, prompt))
        return CommanderExecOutcome(exit_code=0, stdout=f"reply-a-{len(calls_a)}")

    session_a = CommanderSession(
        rt_a,
        rid,
        executor_fn=exec_a,
        pool=_InMemoryFallbackPool(),
        available_models=[ModelKind.CODEX, ModelKind.DSH_PRO],
    )
    res1 = session_a.run_turn("first turn")
    assert res1.success and res1.turn_index == 1
    assert len(calls_a) == 1

    # Another process/runtime swaps Root and runs turn 2 with failover context.
    dsh_profile = default_profile_for_provider(ModelKind.DSH_PRO)
    assert dsh_profile is not None
    session_b = CommanderSession(
        rt_b,
        rid,
        executor_fn=lambda m, e, p: CommanderExecOutcome(exit_code=0, stdout="reply-b-2"),
        pool=_InMemoryFallbackPool(),
        available_models=[ModelKind.CODEX, ModelKind.DSH_PRO],
    )
    session_b.swap_commander(
        ModelKind.DSH_PRO,
        EffortLevel.MEDIUM,
        reason=HandoffReason.QUOTA_EXHAUSTED,
        note="external takeover",
        profile_id=dsh_profile.profile_id,
    )
    session_b.journal.append_failover(
        CommanderFailoverEvent(
            turn_index=2,
            from_model=ModelKind.CODEX,
            from_effort=EffortLevel.HIGH,
            to_model=ModelKind.DSH_PRO,
            to_effort=EffortLevel.MEDIUM,
            error_kind="QUOTA_COOLDOWN",
            reason="5h limit",
        )
    )
    res2 = session_b.run_turn("second turn from B")
    assert res2.success and res2.turn_index == 2

    journal_file = commander_journal_path(repo, rid)
    before_bytes = journal_file.read_bytes()

    # refresh_owner must not trigger inference or write to disk.
    changed, new_turns = session_a.refresh_owner()
    assert changed is True
    assert [t.turn_index for t in new_turns] == [2]
    assert new_turns[0].assistant_message == "reply-b-2"
    assert len(calls_a) == 1
    assert journal_file.read_bytes() == before_bytes

    assert session_a.commander_model == ModelKind.DSH_PRO
    assert session_a.commander_effort == EffortLevel.MEDIUM
    assert session_a.commander_profile_id == dsh_profile.profile_id
    assert len(session_a.journal.failovers) == 1
    assert session_a.journal.failovers[0].to_model == ModelKind.DSH_PRO

    # Second refresh returns no change and does not duplicate turn 2.
    assert session_a.refresh_owner() == (False, [])

    # Subsequent turn on session_a continues at turn 3 with handoff context and does not clobber turn 2.
    prompt = build_commander_prompt(rt_a, rid, "third turn", session_a.journal)
    assert "reply-b-2" in prompt
    assert "[RECENT FAILOVERS]" in prompt
    res3 = session_a.run_turn("third turn")
    assert res3.success and res3.turn_index == 3
    saved = load_journal(repo, rid)
    assert [t.turn_index for t in saved.turns] == [1, 2, 3]
    assert len(saved.failovers) == 1
    assert session_a.refresh_owner() == (False, [])


def test_refresh_owner_detects_same_model_generation_and_preserves_stale_write_guard(
    tmp_path: Path,
) -> None:
    repo = _init_repo(tmp_path)
    rt_old = TreeRuntime(repo)
    rt_follow = TreeRuntime(repo)
    rt_other = TreeRuntime(repo)
    rid = rt_old.init_run(goal="Round-trip same model", root_agent=ModelKind.CODEX).run_id

    stale = CommanderSession(
        rt_old,
        rid,
        executor_fn=lambda m, e, p: CommanderExecOutcome(exit_code=0, stdout="should not run"),
        available_models=[ModelKind.CODEX, ModelKind.DSH_PRO],
    )
    follower = CommanderSession(
        rt_follow,
        rid,
        executor_fn=lambda m, e, p: CommanderExecOutcome(exit_code=0, stdout="ok"),
        available_models=[ModelKind.CODEX, ModelKind.DSH_PRO],
    )

    # Round-trip CODEX -> DSH_PRO -> CODEX increments retry_count generation.
    rt_other.handoff_node(
        run_id=rid,
        node_id="root",
        to_model=ModelKind.DSH_PRO,
        reason=HandoffReason.MANUAL_HANDOFF,
    )
    rt_other.handoff_node(
        run_id=rid,
        node_id="root",
        to_model=ModelKind.CODEX,
        reason=HandoffReason.MANUAL_HANDOFF,
    )

    # Stale instance that never refreshed stays fail-closed on write/run.
    with pytest.raises(InvariantViolationError, match="Root changed"):
        stale.run_turn("must fail")
    with pytest.raises(InvariantViolationError, match="Root changed"):
        stale.persist_commander_state()

    # Follower detects same-model generation change even though model is still CODEX.
    changed, new_turns = follower.refresh_owner()
    assert changed is True
    assert new_turns == []
    assert follower.commander_model == ModelKind.CODEX
    assert follower.refresh_owner() == (False, [])


def test_refresh_owner_does_not_enable_disabled_model(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path)
    rt_a = TreeRuntime(repo)
    rt_b = TreeRuntime(repo)
    rid = rt_a.init_run(goal="Disabled model guard", root_agent=ModelKind.CODEX).run_id

    session_a = CommanderSession(
        rt_a,
        rid,
        executor_fn=lambda m, e, p: CommanderExecOutcome(exit_code=0, stdout="never"),
        available_models=[ModelKind.CODEX],
    )
    rt_b.handoff_node(
        run_id=rid,
        node_id="root",
        to_model=ModelKind.DSH_PRO,
        to_effort=EffortLevel.HIGH,
        reason=HandoffReason.MANUAL_HANDOFF,
    )

    changed, new_turns = session_a.refresh_owner()
    assert changed is True
    assert new_turns == []
    assert session_a.commander_model == ModelKind.DSH_PRO
    assert session_a.available_models == [ModelKind.CODEX]

    with pytest.raises(ValueError, match="not installed/enabled"):
        session_a.run_turn("cannot run disabled model")


def test_refresh_owner_truncated_journal_returns_ordered_new_turns_once(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path)
    rt = TreeRuntime(repo)
    rid = rt.init_run(goal="Truncated journal", root_agent=ModelKind.DSH_PRO).run_id

    journal = CommanderJournal(
        run_id=rid,
        commander_model=ModelKind.DSH_PRO,
        commander_effort=EffortLevel.HIGH,
    )
    for idx in range(1, MAX_JOURNAL_TURNS + 1):
        journal.append_turn(_make_turn(idx, ModelKind.DSH_PRO, EffortLevel.HIGH))
    save_journal(repo, journal)

    session = CommanderSession(rt, rid, available_models=[ModelKind.DSH_PRO])
    assert session.refresh_owner() == (False, [])

    # Append 6 more turns so journal stays at length 24 (turns 7..30).
    for idx in range(MAX_JOURNAL_TURNS + 1, MAX_JOURNAL_TURNS + 7):
        journal.append_turn(_make_turn(idx, ModelKind.DSH_PRO, EffortLevel.HIGH))
    assert len(journal.turns) == MAX_JOURNAL_TURNS
    save_journal(repo, journal)

    changed, new_turns = session.refresh_owner()
    assert changed is False
    assert [t.turn_index for t in new_turns] == list(range(25, 31))
    assert session.refresh_owner() == (False, [])

    # Append 30 more turns so journal wraps completely past the previous watermark (turns 37..60).
    for idx in range(31, 61):
        journal.append_turn(_make_turn(idx, ModelKind.DSH_PRO, EffortLevel.HIGH))
    save_journal(repo, journal)

    changed, new_turns = session.refresh_owner()
    assert changed is False
    assert [t.turn_index for t in new_turns] == list(range(37, 61))
    assert session.refresh_owner() == (False, [])


def test_refresh_owner_under_daemon_lease_and_busy_run_lock(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path)
    rt_ui = TreeRuntime(repo)
    rt_daemon = TreeRuntime(repo)
    rid = rt_ui.init_run(goal="Daemon lease & run lock", root_agent=ModelKind.CODEX).run_id

    session_ui = CommanderSession(
        rt_ui,
        rid,
        executor_fn=lambda m, e, p: CommanderExecOutcome(exit_code=0, stdout="ui"),
        available_models=[ModelKind.CODEX, ModelKind.DSH_PRO],
    )

    lease = rt_daemon._commander_lease(rid)
    assert lease.acquire(blocking=False)
    try:
        # Daemon swaps Root and writes a turn while holding commander.lease.
        rt_daemon.handoff_node(
            run_id=rid,
            node_id="root",
            to_model=ModelKind.DSH_PRO,
            to_effort=EffortLevel.MEDIUM,
            reason=HandoffReason.QUOTA_EXHAUSTED,
        )
        j = load_journal(repo, rid)
        j.append_turn(_make_turn(1, ModelKind.DSH_PRO, EffortLevel.MEDIUM))
        save_journal(repo, j)

        # While daemon also holds run.lock, refresh_owner returns (False, []) without blocking.
        run_lock = rt_daemon._get_run_lock(rid)
        assert run_lock.acquire(blocking=False)
        try:
            assert session_ui.refresh_owner() == (False, [])
            assert session_ui.commander_model == ModelKind.CODEX
        finally:
            run_lock.release()

        # Once run.lock is released (commander.lease STILL held), read-only refresh succeeds.
        changed, new_turns = session_ui.refresh_owner()
        assert changed is True
        assert [t.turn_index for t in new_turns] == [1]
        assert session_ui.commander_model == ModelKind.DSH_PRO
        assert session_ui.commander_effort == EffortLevel.MEDIUM

        # Write/run operations on session_ui remain blocked while daemon holds commander.lease.
        with pytest.raises(InvariantViolationError, match="Root takeover in progress"):
            session_ui.run_turn("blocked by daemon lease")
        with pytest.raises(InvariantViolationError, match="Root takeover in progress"):
            session_ui.persist_commander_state()
    finally:
        lease.release()


def test_refresh_owner_rejects_corrupt_or_invalid_journal_without_mutating_session(
    tmp_path: Path,
) -> None:
    repo = _init_repo(tmp_path)
    rt = TreeRuntime(repo)
    rid = rt.init_run(goal="Corrupt journal safety", root_agent=ModelKind.CODEX).run_id

    session = CommanderSession(
        rt,
        rid,
        executor_fn=lambda m, e, p: CommanderExecOutcome(exit_code=0, stdout="turn-1"),
        available_models=[ModelKind.CODEX, ModelKind.DSH_PRO],
    )
    assert session.run_turn("seed").success
    journal_file = commander_journal_path(repo, rid)
    valid_snapshot = journal_file.read_text(encoding="utf-8")

    # 1. Corrupt JSON
    journal_file.write_text("{corrupt json", encoding="utf-8")
    with pytest.raises(ValueError):
        session.refresh_owner()
    assert [t.turn_index for t in session.journal.turns] == [1]
    assert session.commander_model == ModelKind.CODEX

    # 2. Mismatched run_id
    wrong_run = CommanderJournal(run_id="run-20261229-000000", turns=[_make_turn(2)])
    journal_file.write_text(wrong_run.model_dump_json(), encoding="utf-8")
    with pytest.raises(ValueError, match="run_id mismatch"):
        session.refresh_owner()
    assert [t.turn_index for t in session.journal.turns] == [1]

    # 3. Duplicate / non-increasing turn_index
    dup_turns = CommanderJournal(
        run_id=rid,
        commander_model=ModelKind.CODEX,
        turns=[_make_turn(1, ModelKind.CODEX), _make_turn(1, ModelKind.CODEX)],
    )
    journal_file.write_text(dup_turns.model_dump_json(), encoding="utf-8")
    with pytest.raises(ValueError, match="strictly increasing"):
        session.refresh_owner()
    assert [t.turn_index for t in session.journal.turns] == [1]

    # 4. Invalid commander_profile_id for root model (rolls back session.journal cleanly)
    bad_profile = json.loads(valid_snapshot)
    dsh_profile = default_profile_for_provider(ModelKind.DSH_PRO)
    assert dsh_profile is not None
    bad_profile["commander_model"] = ModelKind.CODEX.value
    bad_profile["commander_profile_id"] = dsh_profile.profile_id
    journal_file.write_text(json.dumps(bad_profile), encoding="utf-8")
    orig_profile = session.commander_profile_id
    with pytest.raises(ValueError, match="Invalid saved Commander profile"):
        session.refresh_owner()
    assert session.commander_profile_id == orig_profile
    assert [t.turn_index for t in session.journal.turns] == [1]
