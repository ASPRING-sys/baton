"""Tests for OSS setup CLI, Claude Code adapter, and cross-vendor handoff."""

from __future__ import annotations

import json
import re
from pathlib import Path

import pytest
import yaml

from baton.cli import main as cli_main
from baton import __version__
from baton.config import GlobalConfig, detect_local_adapters
from baton.models import (
    AgentNode,
    EffortLevel,
    ModelKind,
    NodeContract,
    NodeRole,
    WriteMode,
)
from baton.resilience import select_handoff_candidate
from baton.supervisor.adapters import ClaudeCodeAdapter


def _parse_frontmatter(md_path: Path) -> tuple[dict[str, object], str]:
    text = md_path.read_text(encoding="utf-8")
    assert text.startswith("---\n")
    _, fm_raw, body = text.split("---\n", 2)
    meta = yaml.safe_load(fm_raw)
    assert isinstance(meta, dict)
    return meta, body


def test_atree_setup_creates_config_and_installs_root_skill(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    cfg_path = tmp_path / "config.yaml"
    monkeypatch.setenv("BATON_CONFIG_PATH", str(cfg_path))
    skill_dir = tmp_path / "skills"

    rc = cli_main(["setup", "--json", "--skill-dir", str(skill_dir)])
    assert rc == 0

    payload = json.loads(capsys.readouterr().out)
    assert set(payload) >= {
        "config_path",
        "installed_skills",
        "available_models",
        "disabled_by_config",
        "recommended_routing",
    }
    assert Path(payload["config_path"]).resolve() == cfg_path.resolve()
    assert cfg_path.is_file()

    skill_md = skill_dir / "baton-root" / "SKILL.md"
    assert skill_md.is_file()
    installed = {Path(p).resolve() for p in payload["installed_skills"]}
    assert skill_md.resolve() in installed

    meta, body = _parse_frontmatter(skill_md)
    assert meta.get("name") == "baton-root"
    assert isinstance(meta.get("description"), str) and meta["description"].strip()
    for token in (
        "antigravity",
        "claude",
        "codex",
        "dsh/deepseek-v4-pro",
        "dsh",
        "baton doctor",
        "baton init-run",
        "baton spawn",
        "baton merge",
        "baton handoff",
        "baton report",
        "baton finalize",
        "codex-subagent",
        "dsh-subagent",
    ):
        assert token in body


def test_claude_code_adapter_prepare_and_env_isolation(tmp_path: Path) -> None:
    fake_wt = tmp_path / ".baton" / "worktrees" / "run-20261225-abc123" / "n-claude" / "work"
    fake_wt.mkdir(parents=True)
    adapter = ClaudeCodeAdapter(claude_cmd=tmp_path / "claude")

    read_only_node = AgentNode(
        node_id="n-claude",
        run_id="run-20261225-abc123",
        parent_id="root",
        depth=1,
        role=NodeRole.LEAF,
        model=ModelKind.CLAUDE,
        effort=EffortLevel.HIGH,
        contract=NodeContract(
            title="Claude audit",
            goal="Review contracts",
            write_mode=WriteMode.READ_ONLY,
        ),
    )
    ro_inv = adapter.prepare(
        read_only_node,
        fake_wt,
        "Review this change",
        base_env={"CLAUDECODE": "1", "KEEP_ME": "yes"},
        require_binary=False,
    )
    assert all(k.upper() != "CLAUDECODE" for k in ro_inv.env)
    assert ro_inv.env["KEEP_ME"] == "yes"
    assert ro_inv.stdin_text == "Review this change"
    assert "--output-format" in ro_inv.cmd
    assert "json" in ro_inv.cmd
    assert "plan" in ro_inv.cmd
    assert "acceptEdits" not in ro_inv.cmd

    write_node = read_only_node.model_copy(
        update={
            "contract": NodeContract(
                title="Claude edit",
                goal="Apply edits",
                write_mode=WriteMode.WORKTREE_WRITE,
            )
        }
    )
    rw_inv = adapter.prepare(
        write_node,
        fake_wt,
        "Apply the patch",
        base_env={"CLAUDECODE": "1"},
        require_binary=False,
    )
    assert rw_inv.stdin_text == "Apply the patch"
    assert "--output-format" in rw_inv.cmd
    assert "json" in rw_inv.cmd
    assert "acceptEdits" in rw_inv.cmd
    assert "plan" not in rw_inv.cmd

    manager_node = write_node.model_copy(update={"role": NodeRole.MANAGER})
    mgr_inv = adapter.prepare(
        manager_node,
        fake_wt,
        "Coordinate the work",
        base_env={"CLAUDECODE": "1"},
        require_binary=False,
    )
    assert "--add-dir" in mgr_inv.cmd
    assert str(tmp_path.resolve()) in mgr_inv.cmd
    assert mgr_inv.stdin_text == "Coordinate the work"


def test_claude_participates_in_cross_vendor_peer_swap() -> None:
    codex_to_claude = select_handoff_candidate(
        failed_model=ModelKind.CODEX,
        failed_effort=EffortLevel.HIGH,
        node_role=NodeRole.LEAF,
        write_mode=WriteMode.WORKTREE_WRITE,
        available_models=[ModelKind.CODEX, ModelKind.CLAUDE],
    )
    assert codex_to_claude.strategy == "PEER_SWAP"
    assert codex_to_claude.to_model == ModelKind.CLAUDE
    assert codex_to_claude.to_effort == EffortLevel.HIGH
    assert codex_to_claude.requires_escalation is False

    claude_to_dsh_pro = select_handoff_candidate(
        failed_model=ModelKind.CLAUDE,
        failed_effort=EffortLevel.HIGH,
        node_role=NodeRole.LEAF,
        write_mode=WriteMode.WORKTREE_WRITE,
        available_models=[ModelKind.CLAUDE, ModelKind.DSH_PRO, ModelKind.DSH],
    )
    assert claude_to_dsh_pro.strategy == "PEER_SWAP"
    assert claude_to_dsh_pro.to_model == ModelKind.DSH_PRO
    assert claude_to_dsh_pro.to_effort == EffortLevel.HIGH
    assert claude_to_dsh_pro.requires_escalation is False


def test_detect_local_adapters_recognizes_claude_toggle(tmp_path: Path) -> None:
    fake_claude = tmp_path / "claude"
    fake_claude.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    missing_codex = tmp_path / "codex-missing.cmd"
    missing_dsh = tmp_path / "dsh-missing.exe"
    missing_skills = tmp_path / "dsh-skill-missing"

    enabled_cfg = GlobalConfig(claude_enabled=True)
    info_on = detect_local_adapters(
        enabled_cfg,
        codex_cmd=missing_codex,
        dsh_exe=missing_dsh,
        dsh_skills_dir=missing_skills,
        claude_cmd=fake_claude,
    )
    assert "claude" in info_on["available_models"]
    assert "claude" not in info_on["disabled_by_config"]

    disabled_cfg = GlobalConfig(claude_enabled=False)
    info_off = detect_local_adapters(
        disabled_cfg,
        codex_cmd=missing_codex,
        dsh_exe=missing_dsh,
        dsh_skills_dir=missing_skills,
        claude_cmd=fake_claude,
    )
    assert "claude" in info_off["disabled_by_config"]
    assert "claude" not in info_off["available_models"]


def test_bare_atree_prints_quickstart_and_version_matches_pyproject(
    capsys: pytest.CaptureFixture[str],
) -> None:
    import tomllib

    pyproject = Path(__file__).resolve().parents[1] / "pyproject.toml"
    expected_version = tomllib.loads(pyproject.read_text(encoding="utf-8"))["project"]["version"]
    assert __version__ == expected_version
    assert cli_main([]) == 0
    out = capsys.readouterr().out
    for token in (
        "baton chat",
        "baton run --commander <model>",
        "baton pool",
        "baton setup",
        "baton --help",
    ):
        assert token in out
    assert "baton demo" not in out
    assert "baton serve" not in out


@pytest.mark.parametrize("removed_cmd", ["demo", "serve"])
def test_removed_web_gui_commands_are_rejected(
    removed_cmd: str,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setenv("BATON_SKILL_AUTO_SYNC", "0")
    with pytest.raises(SystemExit) as exc:
        cli_main([removed_cmd])
    assert exc.value.code == 2
    assert "invalid choice" in capsys.readouterr().err

    with pytest.raises(SystemExit) as help_exc:
        cli_main(["--help"])
    assert help_exc.value.code == 0
    help_out = capsys.readouterr().out
    assert re.search(r"\b(?:demo|serve)\b", help_out) is None
