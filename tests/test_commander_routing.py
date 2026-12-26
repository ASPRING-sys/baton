from argparse import Namespace
from types import SimpleNamespace

import pytest

from agenttree import cli
from agenttree.commander import CommanderSession
from agenttree.config import GlobalConfig
from agenttree.models import EffortLevel, ModelKind


@pytest.fixture
def prepare(tmp_path, monkeypatch):
    """Exercise real run storage and journal without Git or provider processes."""
    cfg = GlobalConfig(auto_init_git=False, codex_enabled=True)
    info = {
        "available_models": ["codex", "dsh", "mock"],
        "recommended_routing": {"heavy": {"model": "dsh"}},
    }
    monkeypatch.setenv("ATREE_CONFIG_PATH", str(tmp_path / "config.yaml"))
    monkeypatch.setattr(cli, "load_global_config", lambda: cfg)
    monkeypatch.setattr(cli, "detect_local_adapters", lambda cfg: info)
    monkeypatch.setattr(cli.TreeRuntime, "_current_branch_and_head", lambda self: ("main", "a"*40))
    monkeypatch.setattr("agenttree.supervisor.runner._measure_repo_tracked_bytes", lambda repo: (0, {}))
    buffer = SimpleNamespace(worktree_path=tmp_path, branch_name="buffer")
    manager = SimpleNamespace(ensure_merge_buffer=lambda **kw: buffer)
    monkeypatch.setattr("agenttree.supervisor.runner.GitWorktreeManager", lambda *a, **kw: manager)
    monkeypatch.setattr(cli.TreeRuntime, "_create_handoff_savepoint", lambda *args: (None, ""))

    def start(commander="auto", effort=None):
        args = Namespace(repo=tmp_path, command="run", commander=commander, effort=effort)
        return cli._prepare_commander_session(args, goal="offline")[0]

    return start, cfg, info


@pytest.mark.parametrize("choice", ["auto", "codex", "sol", "claude", "dsh"])
def test_no_ready_provider(prepare, choice):
    start, cfg, info = prepare
    cfg.codex_enabled = False
    info["cooling_models"] = ["dsh"]
    with pytest.raises(SystemExit, match="available"):
        start(choice)


def test_mock_stays_offline(prepare, monkeypatch):
    start, _, _ = prepare
    monkeypatch.setattr(cli, "detect_local_adapters", lambda cfg: pytest.fail("unexpected detection"))
    session = start("mock", "low")
    assert session.run_turn("offline").assistant_message.startswith("[mock commander]")
    resumed = start()
    assert resumed.commander_model == ModelKind.MOCK
    assert resumed.commander_effort == EffortLevel.LOW
    assert not resumed.available_models
    assert resumed._select_with_wakeup(ModelKind.MOCK, None, "error") is None


def test_profile_and_effort_survive_restart_and_swap(prepare):
    start, _, _ = prepare
    session = start("sol", "fast")
    resumed = start()
    assert resumed.run_id == session.run_id
    assert resumed.commander_profile_id == "codex/gpt-6.2-sol"
    assert resumed.commander_effort == EffortLevel.LOW
    assert "Swapped" in resumed.handle_slash_command("/swap astra:deep")
    assert "Swapped" in resumed.handle_slash_command("/swap sol:extreme")
    again = start()
    assert again.commander_profile_id == "codex/gpt-6.2-sol"
    assert again.commander_effort == EffortLevel.XHIGH


def test_auto_replaces_disabled_root_and_rejects_cooling_swap(prepare):
    start, cfg, _ = prepare
    start("sol")
    cfg.codex_enabled = False
    assert start().commander_model == ModelKind.DSH
    cfg.codex_enabled = True
    session = start()
    session.pool.record_failure(ModelKind.CODEX, "QUOTA_COOLDOWN", stdout="Try again in 2 hours.")
    assert "cooling" in session.handle_slash_command("/swap sol")
    assert session.commander_model == ModelKind.DSH


def test_failed_handoff_does_not_execute(prepare, monkeypatch):
    start, _, _ = prepare
    start("dsh")

    def fail(*args, **kwargs):
        raise RuntimeError("handoff denied")

    monkeypatch.setattr(CommanderSession, "swap_commander", fail)
    with pytest.raises(RuntimeError, match="handoff denied"):
        start("sol")
    assert start().commander_model == ModelKind.DSH


def test_agy_resume_preserves_opus_and_translates_against_its_limits(prepare):
    start, _, info = prepare
    info["available_models"].append("antigravity")
    start("opus-5.5", "fast")
    resumed = start()
    assert resumed.commander_profile_id == "agy/claude-opus-5.5"
    assert resumed.commander_effort == EffortLevel.LOW
    assert start(effort="extreme").commander_effort == EffortLevel.HIGH
    assert "Swapped" in start().handle_slash_command("/swap neon fast")
    assert start().commander_profile_id == "agy/gemini-4-neon"


def test_automatic_selection_does_not_forget_temporarily_cooling_providers(prepare):
    start, _, info = prepare
    info["cooling_models"] = ["dsh"]
    session = start()
    assert session.commander_model == ModelKind.CODEX
    assert ModelKind.DSH in session.available_models
