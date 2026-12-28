"""Tests for v0.11 Single-Terminal Meta-Harness Commander Loop."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

from baton.commander import (
    MAX_JOURNAL_TURNS,
    CommanderExecOutcome,
    CommanderJournal,
    CommanderSession,
    CommanderTurn,
    _InMemoryFallbackPool,
    _default_pool,
    load_journal,
    save_journal,
)
from baton.handshake import load_active_session
from baton.models import EffortLevel, HandoffReason, ModelKind, NodeStatus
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


def _quota_failure() -> CommanderExecOutcome:
    return CommanderExecOutcome(
        exit_code=1,
        stderr="Error 429 Too Many Requests: 5-hour usage limit reached",
    )


def test_finalize_slash_preserves_only_on_request(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path)
    rt = TreeRuntime(repo)
    for keep in (True, False):
        rid = rt.init_run(goal="finish").run_id
        buf = rt.worktrees.buffer_dir(rid, "root")
        _git(buf, "commit", "--allow-empty", "-m", "verified")
        session = CommanderSession(rt, rid)
        assert "Usage" in session.handle_slash_command("/finalize --typo")
        assert not session.exit_requested and buf.is_dir()
        reply = session.handle_slash_command("/finalize --keep-worktrees" if keep else "/finalize")
        assert reply.startswith("Finalized:") and session.exit_requested
        assert buf.exists() == keep
        if keep:
            previous = buf
    assert previous.exists()


def test_single_terminal_live_root_failover_swaps_state_and_session(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path)
    rt = TreeRuntime(repo)
    hs = rt.init_run(goal="Commander live failover", root_agent=ModelKind.CODEX)
    rid = hs.run_id

    calls: list[tuple[ModelKind, EffortLevel | None]] = []
    prompts: list[str] = []

    def executor(model: ModelKind, effort: EffortLevel | None, prompt: str) -> CommanderExecOutcome:
        calls.append((model, effort))
        prompts.append(prompt)
        if model == ModelKind.CODEX:
            return _quota_failure()
        return CommanderExecOutcome(exit_code=0, stdout="implemented by dsh_pro")

    session = CommanderSession(
        rt,
        rid,
        executor_fn=executor,
        pool=_InMemoryFallbackPool(),
        available_models=[ModelKind.CODEX, ModelKind.DSH_PRO],
    )
    assert (session.commander_model, session.commander_effort) == (
        ModelKind.CODEX,
        EffortLevel.HIGH,
    )

    result = session.run_turn("Build the feature")

    assert result.success is True
    assert result.all_exhausted is False
    assert result.assistant_message == "implemented by dsh_pro"
    assert result.commander_model == ModelKind.DSH_PRO
    assert result.commander_effort == EffortLevel.HIGH
    assert calls == [
        (ModelKind.CODEX, EffortLevel.HIGH),
        (ModelKind.DSH_PRO, EffortLevel.HIGH),
    ]
    assert "[ROOT FAILOVER TAKEOVER]" in prompts[1]

    # state.db Root was swapped in-place and stayed RUNNING
    root = rt.store.get_node(rid, "root")
    assert root is not None
    assert root.model == ModelKind.DSH_PRO
    assert root.effort == EffortLevel.HIGH
    assert root.status == NodeStatus.RUNNING

    # active_session.json mirrors the new Root agent
    active = load_active_session(repo)
    assert active is not None
    assert active.run_id == rid
    assert active.root_agent == ModelKind.DSH_PRO

    handoffs = rt.store.list_handoffs(rid, "root")
    assert len(handoffs) == 1
    assert handoffs[0].from_model == ModelKind.CODEX
    assert handoffs[0].to_model == ModelKind.DSH_PRO
    assert handoffs[0].reason == HandoffReason.QUOTA_EXHAUSTED

    # Codex is cooling down; journal recorded the takeover and completed turn.
    assert ModelKind.CODEX in rt.get_cooled_down_models(rid)
    journal = load_journal(repo, rid)
    assert len(journal.turns) == 1
    assert journal.turns[0].assistant_message == "implemented by dsh_pro"
    assert journal.turns[0].commander_model == ModelKind.DSH_PRO
    assert len(journal.failovers) == 1
    assert journal.failovers[0].from_model == ModelKind.CODEX
    assert journal.failovers[0].to_model == ModelKind.DSH_PRO
    assert journal.failovers[0].all_exhausted is False


def test_double_failover_with_wakeup_resurrection_hands_command_back(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path)
    rt = TreeRuntime(repo)
    hs = rt.init_run(goal="Commander wake-up resurrection", root_agent=ModelKind.CODEX)
    rid = hs.run_id

    counts: dict[ModelKind, int] = {}
    calls: list[tuple[ModelKind, str]] = []
    probe_calls: list[ModelKind] = []

    def executor(model: ModelKind, effort: EffortLevel | None, prompt: str) -> CommanderExecOutcome:
        counts[model] = counts.get(model, 0) + 1
        calls.append((model, prompt))
        if model == ModelKind.CODEX:
            if counts[model] == 1:
                return _quota_failure()
            return CommanderExecOutcome(exit_code=0, stdout="turn 2 completed by codex")
        # DSH_PRO completes turn 1, then hits quota on turn 2.
        if counts[model] == 1:
            return CommanderExecOutcome(exit_code=0, stdout="turn 1 completed by dsh_pro")
        return _quota_failure()

    def probe_fn(model: ModelKind) -> bool:
        probe_calls.append(model)
        return model == ModelKind.CODEX

    session = CommanderSession(
        rt,
        rid,
        executor_fn=executor,
        pool=_InMemoryFallbackPool(),
        probe_fn=probe_fn,
        available_models=[ModelKind.CODEX, ModelKind.DSH_PRO],
    )

    first = session.run_turn("Start turn 1")
    assert first.success is True
    assert first.commander_model == ModelKind.DSH_PRO
    assert first.assistant_message == "turn 1 completed by dsh_pro"
    # Healthy DSH_PRO was selected directly; no wake-up probe was needed yet.
    assert probe_calls == []

    second = session.run_turn("Continue with turn 2")
    assert second.success is True
    assert second.commander_model == ModelKind.CODEX
    assert second.commander_effort == EffortLevel.HIGH
    assert second.assistant_message == "turn 2 completed by codex"
    assert ModelKind.CODEX in probe_calls
    assert "[ROOT FAILOVER TAKEOVER]" in calls[-1][1]
    assert "DSH_PRO" in calls[-1][1] or "dsh/deepseek-v4-pro" in calls[-1][1]
    assert "CODEX" in calls[-1][1] or "codex" in calls[-1][1]

    assert [m for m, _ in calls].count(ModelKind.CODEX) == 2
    assert [m for m, _ in calls].count(ModelKind.DSH_PRO) == 2
    assert [ev.to_model for ev in session.journal.failovers] == [
        ModelKind.DSH_PRO,
        ModelKind.CODEX,
    ]
    assert [ev.error_kind for ev in session.journal.failovers] == [
        "QUOTA_COOLDOWN",
        "QUOTA_COOLDOWN",
    ]

    # Root and handshake are back on Codex; Codex is awake again, DSH_PRO cooled.
    root = rt.store.get_node(rid, "root")
    assert root is not None and root.model == ModelKind.CODEX
    active = load_active_session(repo)
    assert active is not None and active.root_agent == ModelKind.CODEX
    cooled = rt.get_cooled_down_models(rid)
    assert ModelKind.CODEX not in cooled
    assert ModelKind.DSH_PRO in cooled
    assert len(session.journal.turns) == 2
    assert [t.commander_model for t in session.journal.turns] == [
        ModelKind.DSH_PRO,
        ModelKind.CODEX,
    ]


def test_slash_commands_and_journal_resume_across_restart(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path)
    rt = TreeRuntime(repo)
    hs = rt.init_run(goal="Commander slash commands", root_agent=ModelKind.CODEX)
    rid = hs.run_id

    calls: list[ModelKind] = []

    def executor(model: ModelKind, effort: EffortLevel | None, prompt: str) -> CommanderExecOutcome:
        calls.append(model)
        return CommanderExecOutcome(exit_code=0, stdout="noted")

    session = CommanderSession(
        rt,
        rid,
        executor_fn=executor,
        pool=_InMemoryFallbackPool(),
        available_models=[ModelKind.CODEX, ModelKind.DSH_PRO],
    )

    help_out = session.handle_slash_command("/help")
    for cmd in ("/pool", "/tree", "/swap", "/report", "/finalize", "/exit"):
        assert cmd in help_out

    tree_out = session.handle_slash_command("/tree")
    tree_data = json.loads(tree_out)
    assert tree_data["run_id"] == rid
    assert any(node["node_id"] == "root" for node in tree_data["nodes"])

    pool_out = json.loads(session.handle_slash_command("/pool --json"))
    assert pool_out["commander"].startswith("codex")
    assert "dsh/deepseek-v4-pro" in pool_out["available_models"]
    pool_table = session.handle_slash_command("/pool")
    assert "Harness / Model" in pool_table
    assert "1" in pool_table and "dsh / DeepSeek-V4-Pro" in pool_table
    assert "2" in pool_table and "codex / GPT-6.3-Astra" in pool_table

    swap_out = session.handle_slash_command("/swap dsh_pro:high")
    assert "dsh/deepseek-v4-pro" in swap_out.lower()
    root = rt.store.get_node(rid, "root")
    assert root is not None
    assert root.model == ModelKind.DSH_PRO
    assert root.effort == EffortLevel.HIGH
    active = load_active_session(repo)
    assert active is not None and active.root_agent == ModelKind.DSH_PRO
    assert session.commander_model == ModelKind.DSH_PRO

    turn = session.run_turn("remember alpha")
    assert turn.success is True
    assert calls == [ModelKind.DSH_PRO]

    report_out = session.handle_slash_command("/report")
    assert "Run Report" in report_out
    assert rid in report_out
    assert "dsh/deepseek-v4-pro" in report_out

    journal_path = repo / ".baton" / f"commander_journal_{rid}.json"
    assert journal_path.is_file()
    saved = load_journal(repo, rid)
    assert len(saved.turns) == 1
    assert saved.turns[0].user_message == "remember alpha"

    # Simulate process restart: a brand new session restores journal + root state.
    prompts: list[str] = []

    def executor_restarted(
        model: ModelKind, effort: EffortLevel | None, prompt: str
    ) -> CommanderExecOutcome:
        prompts.append(prompt)
        return CommanderExecOutcome(exit_code=0, stdout="you said remember alpha")

    session2 = CommanderSession(
        rt,
        rid,
        executor_fn=executor_restarted,
        pool=_InMemoryFallbackPool(),
        available_models=[ModelKind.CODEX, ModelKind.DSH_PRO],
    )
    assert session2.commander_model == ModelKind.DSH_PRO
    assert len(session2.journal.turns) == 1
    assert session2.journal.turns[0].assistant_message == "noted"

    second = session2.run_turn("what did I say?")
    assert second.success is True
    assert "remember alpha" in prompts[-1]
    assert "noted" in prompts[-1]
    assert len(session2.journal.turns) == 2

    exit_out = session2.handle_slash_command("/exit")
    assert session2.exit_requested is True
    assert "exit" in exit_out.lower() or "closed" in exit_out.lower()


def test_all_exhausted_returns_graceful_summary_without_crash(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path)
    rt = TreeRuntime(repo)
    hs = rt.init_run(goal="Commander exhaustion", root_agent=ModelKind.CODEX)
    rid = hs.run_id

    calls: list[ModelKind] = []

    def executor(model: ModelKind, effort: EffortLevel | None, prompt: str) -> CommanderExecOutcome:
        calls.append(model)
        return _quota_failure()

    session = CommanderSession(
        rt,
        rid,
        executor_fn=executor,
        pool=_InMemoryFallbackPool(),
        available_models=[ModelKind.CODEX, ModelKind.DSH_PRO],
        probe_fn=None,
    )

    result = session.run_turn("Do the impossible")

    assert calls == [ModelKind.CODEX, ModelKind.DSH_PRO]
    assert result.all_exhausted is True
    assert result.success is False
    assert result.commander_model == ModelKind.DSH_PRO
    assert result.commander_effort == EffortLevel.HIGH
    assert "exhaust" in result.summary.lower() or "exhaust" in result.assistant_message.lower()
    assert "/swap" in result.summary
    assert len(result.failovers) == 2
    assert result.failovers[0].to_model == ModelKind.DSH_PRO
    assert result.failovers[0].all_exhausted is False
    assert result.failovers[1].to_model is None
    assert result.failovers[1].all_exhausted is True

    # Last active Root remains safely persisted (no crash / no broken handoff).
    root = rt.store.get_node(rid, "root")
    assert root is not None and root.model == ModelKind.DSH_PRO
    assert root.status == NodeStatus.RUNNING

    journal = load_journal(repo, rid)
    assert len(journal.turns) == 1
    assert journal.turns[0].success is False
    assert len(journal.failovers) == 2
    assert journal.failovers[-1].all_exhausted is True


def test_journal_roundtrip_trims_to_24_turns_and_default_pool_fallback(tmp_path: Path) -> None:
    run_id = "run-20261226-abcdef"
    journal = CommanderJournal(run_id=run_id)
    for i in range(1, 31):
        journal.append_turn(
            CommanderTurn(
                turn_index=i,
                user_message=f"msg {i}",
                assistant_message=f"reply {i}",
                commander_model=ModelKind.CODEX,
                commander_effort=EffortLevel.HIGH,
            )
        )
    assert len(journal.turns) == MAX_JOURNAL_TURNS == 24
    assert journal.turns[0].turn_index == 7
    assert journal.turns[-1].turn_index == 30

    path = save_journal(tmp_path, journal)
    assert path == tmp_path.resolve() / ".baton" / f"commander_journal_{run_id}.json"
    loaded = load_journal(tmp_path, run_id)
    assert loaded.run_id == run_id
    assert len(loaded.turns) == 24
    assert loaded.turns[-1].assistant_message == "reply 30"

    # Standalone fallback pool exposes the compute-pool protocol surface.
    pool = _default_pool()
    assert hasattr(pool, "record_failure")
    assert hasattr(pool, "select_with_wakeup")


def test_commander_strips_dsh_ndjson_thinking_and_status_lines(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path)
    rt = TreeRuntime(repo)
    hs = rt.init_run(goal="Test NDJSON clean output", root_agent=ModelKind.DSH_PRO)

    raw_ndjson = "\n".join(
        [
            '{"type":"session","sessionId":"s-1","cwd":"D:\\\\test"}',
            '{"type":"status","phase":"turn_start","turn":1}',
            '{"type":"thinking","text":"Internal chain of thought should never be shown"}',
            '{"type":"text","text":"Hello! Ready to build."}',
            '{"type":"status","phase":"step_end","usage":{"inputTokens":900,"outputTokens":20}}',
            '{"type":"final","text":"Hello! Ready to build."}',
        ]
    )

    session = CommanderSession(
        rt,
        hs.run_id,
        executor_fn=lambda m, e, p: CommanderExecOutcome(exit_code=0, stdout=raw_ndjson),
    )
    res = session.run_turn("hello?")
    assert res.success is True
    assert res.assistant_message == "Hello! Ready to build."
    assert "thinking" not in res.assistant_message
    assert '"type"' not in res.assistant_message


def test_swap_rejects_uninstalled_model_and_pool_shows_global_cooldown(tmp_path: Path) -> None:
    from baton.pool import GlobalComputePool

    repo = _init_repo(tmp_path)
    rt = TreeRuntime(repo)
    hs = rt.init_run(goal="Test swap guard and pool snapshot", root_agent=ModelKind.DSH_PRO)

    pool = GlobalComputePool(tmp_path / "pool.json")
    pool.record_failure(ModelKind.CODEX, "QUOTA_COOLDOWN", stdout="Try again in 2 hours.")

    events: list[str] = []
    session = CommanderSession(
        rt,
        hs.run_id,
        pool=pool,
        available_models=[ModelKind.DSH_PRO, ModelKind.DSH, ModelKind.CODEX],
        executor_fn=lambda m, e, p: CommanderExecOutcome(exit_code=0, stdout="ok"),
    )

    msg = session.handle_slash_command("/swap gemini")
    assert "not installed" in msg.lower()
    assert session.commander_model == ModelKind.DSH_PRO

    pool_out = json.loads(session.handle_slash_command("/pool --json"))
    assert pool_out["installed_pool"] == ["dsh/deepseek-v4-pro", "dsh", "codex"]
    assert "codex" in pool_out["cooled_down_models"]
    assert pool_out["pool_states"]["codex"] == "COOLDOWN"
    pool_table = session.handle_slash_command("/pool")
    assert "Harness / Model" in pool_table
    assert "1" in pool_table and "dsh / DeepSeek-V4-Pro" in pool_table
    assert "COOLDOWN" in pool_table

    res = session.run_turn("ping", on_event=events.append)
    assert res.success is True
    assert any("dsh/deepseek-v4-pro" in e for e in events)
