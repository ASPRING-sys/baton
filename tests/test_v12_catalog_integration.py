"""Fast zero-token integration tests for v0.12 catalog wiring."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

from agenttree import discovery
from agenttree.cli import main as cli_main
from agenttree.commander import (
    CommanderExecOutcome,
    CommanderSession,
    _InMemoryFallbackPool,
)
from agenttree.config import GlobalConfig, save_global_config
from agenttree.models import EffortLevel, ModelKind
from agenttree.supervisor import TreeRuntime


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
    _git(repo, "config", "user.email", "test@agenttree.local")
    (repo / "README.md").write_text("hello\n", encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "init")
    return repo


def _dsh_session(tmp_path: Path) -> tuple[TreeRuntime, CommanderSession, str]:
    repo = _init_repo(tmp_path)
    rt = TreeRuntime(repo)
    hs = rt.init_run(goal="v0.12 catalog wiring", root_agent=ModelKind.DSH_PRO)
    session = CommanderSession(
        rt,
        hs.run_id,
        executor_fn=lambda m, e, p: CommanderExecOutcome(exit_code=0, stdout="ok"),
        pool=_InMemoryFallbackPool(),
        available_models=[ModelKind.DSH_PRO, ModelKind.DSH],
    )
    return rt, session, hs.run_id


def test_commander_pool_renders_numbered_table_and_json(
    tmp_path: Path,
) -> None:
    _rt, session, run_id = _dsh_session(tmp_path)

    table = session.handle_slash_command("/pool")
    pro_row = next(r for r in table.splitlines() if "DeepSeek-V4-Pro" in r)
    flash_row = next(r for r in table.splitlines() if "DeepSeek-V4.1-Flash" in r)
    assert "Harness / Model" in table
    assert "1" in pro_row and "dsh / DeepSeek-V4-Pro" in pro_row
    assert "2" in flash_row and "dsh / DeepSeek-V4.1-Flash" in flash_row
    assert "Tip: /swap <#>" in table

    payload = json.loads(session.handle_slash_command("/pool --json"))
    assert payload["commander"].startswith("dsh_pro")
    assert payload["installed_pool"] == ["dsh_pro", "dsh"]
    assert run_id


def test_commander_swap_by_index_and_tier_translation(tmp_path: Path) -> None:
    rt, session, run_id = _dsh_session(tmp_path)

    out = session.handle_slash_command("/swap 2")
    assert "Swapped commander" in out
    assert session.commander_model == ModelKind.DSH
    assert session.commander_effort == EffortLevel.LOW
    assert session.commander_profile_id == "dsh/deepseek-v4.1-flash"

    out_deep = session.handle_slash_command("/swap 1 deep")
    assert "Swapped commander" in out_deep
    assert session.commander_model == ModelKind.DSH_PRO
    assert session.commander_effort == EffortLevel.HIGH
    assert session.commander_profile_id == "dsh/deepseek-v4-pro"

    out_fast = session.handle_slash_command("/swap 1 fast")
    assert "Swapped commander" in out_fast
    assert session.commander_model == ModelKind.DSH_PRO
    assert session.commander_effort == EffortLevel.LOW
    assert session.commander_profile_id == "dsh/deepseek-v4-pro"

    handoffs_before = len(rt.store.list_handoffs(run_id, "root"))
    rejected = session.handle_slash_command("/swap 1 medium")
    assert "medium" in rejected
    assert "dsh/deepseek-v4-pro" in rejected
    assert session.commander_model == ModelKind.DSH_PRO
    assert session.commander_effort == EffortLevel.LOW
    assert session.commander_profile_id == "dsh/deepseek-v4-pro"
    assert len(rt.store.list_handoffs(run_id, "root")) == handoffs_before
    root = rt.store.get_node(run_id, "root")
    assert root is not None and root.effort == EffortLevel.LOW


def test_cli_pool_plain_text_renders_numbered_table(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    state_path = tmp_path / "pool_state.json"
    cfg_path = tmp_path / "config.yaml"
    monkeypatch.setenv("ATREE_POOL_STATE_PATH", str(state_path))
    monkeypatch.setenv("ATREE_CONFIG_PATH", str(cfg_path))
    save_global_config(GlobalConfig(codex_enabled=True), cfg_path)

    fake_dsh = tmp_path / "DSH NEXT.exe"
    fake_dsh.write_text("exe", encoding="utf-8")
    fake_codex = tmp_path / "codex.cmd"
    fake_codex.write_text("@echo off\n", encoding="utf-8")
    auto_profiles = tmp_path / "profiles"
    auto_profiles.mkdir()
    (auto_profiles / "account-low.yml").write_text(
        "reasoningEffort: low\n", encoding="utf-8"
    )
    monkeypatch.setattr(
        discovery,
        "ensure_self_contained_dsh_profiles",
        lambda profile_dir=None: auto_profiles,
    )
    monkeypatch.setattr(
        discovery,
        "discover_local_ecosystem",
        lambda **kwargs: {
            "cli_providers": [
                {
                    "name": "codex",
                    "installed": True,
                    "executable": str(fake_codex),
                },
                {
                    "name": "dsh",
                    "installed": True,
                    "executable": str(fake_dsh),
                },
            ],
            "desktop_harnesses": [
                {
                    "name": "dsh_next",
                    "category": "desktop_harness",
                    "installed": True,
                    "executable": str(fake_dsh),
                    "source": "test",
                    "notes": "",
                }
            ],
            "dsh_profiles_dir": str(auto_profiles),
        },
    )

    rc = cli_main(["pool"])
    assert rc == 0
    out = capsys.readouterr().out
    assert "Harness / Model" in out
    assert "Tier" in out and "Native Efforts" in out and "Status" in out
    pro_row = next(r for r in out.splitlines() if "DeepSeek-V4-Pro" in r)
    flash_row = next(
        r for r in out.splitlines() if "DeepSeek-V4.1-Flash" in r
    )
    assert "1" in pro_row and "dsh / DeepSeek-V4-Pro" in pro_row
    assert "2" in flash_row and "dsh / DeepSeek-V4.1-Flash" in flash_row
    assert "codex / GPT-6.3-Astra" in out
    assert "Desktop harnesses:" in out and "dsh_next" in out


def test_cli_run_resolves_harness_model_and_translates_tier(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setenv("ATREE_CONFIG_PATH", str(tmp_path / "config.yaml"))
    monkeypatch.setenv("ATREE_POOL_STATE_PATH", str(tmp_path / "pool_state.json"))
    repo = _init_repo(tmp_path)

    monkeypatch.setattr("agenttree.cli.detect_local_adapters", lambda cfg: {"available_models": ["dsh"]})
    calls: list[tuple[ModelKind, EffortLevel | None, str]] = []

    def fake_invoke(
        self: CommanderSession,
        model: ModelKind,
        effort: EffortLevel | None,
        prompt: str,
        **kwargs: object,
    ) -> CommanderExecOutcome:
        calls.append((model, effort, prompt))
        return CommanderExecOutcome(exit_code=0, stdout="hello from flash")

    monkeypatch.setattr(CommanderSession, "_invoke_cli_commander", fake_invoke)
    rc = cli_main(
        [
            "run",
            "--commander",
            "dsh/deepseek-v4.1-flash",
            "--effort",
            "fast",
            "hello",
            "--repo",
            str(repo),
            "--json",
        ]
    )
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["success"] is True
    assert payload["assistant_message"] == "hello from flash"
    assert payload["commander_model"] == "dsh"
    assert payload["commander_effort"] == "low"
    assert calls and calls[0][0] == ModelKind.DSH
    assert calls[0][1] == EffortLevel.LOW
    assert "hello" in calls[0][2]
