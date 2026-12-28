"""Tests for Chat-First global config, auto-Git empty-folder bootstrap, doctor routing, and report CLI."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from baton import discovery
from baton.cli import main as cli_main
from baton.config import (
    GlobalConfig,
    detect_local_adapters,
    ensure_global_config,
    load_global_config,
    save_global_config,
)
from baton.worktree import GitWorktreeManager


def test_global_config_roundtrip_and_quota_routing(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    cfg_path = tmp_path / "home_cfg" / "config.yaml"
    monkeypatch.setenv("BATON_CONFIG_PATH", str(cfg_path))
    monkeypatch.setenv("BATON_POOL_STATE_PATH", str(tmp_path / "pool_state.json"))
    monkeypatch.setattr(
        discovery,
        "discover_local_ecosystem",
        lambda **kwargs: {"cli_providers": [], "desktop_harnesses": []},
    )

    cfg, created_path = ensure_global_config()
    assert created_path == cfg_path.resolve()
    assert cfg_path.is_file()
    assert cfg.codex_enabled is False
    assert cfg.default_leaf_model == "dsh"
    assert cfg.heavy_task_model == "dsh/deepseek-v4-pro"

    # Simulate both Codex and DSH binaries installed locally (no other CLIs)
    fake_codex = tmp_path / "codex.cmd"
    fake_codex.write_text("@echo off\n", encoding="utf-8")
    fake_dsh = tmp_path / "DSH NEXT.exe"
    fake_dsh.write_text("exe", encoding="utf-8")
    fake_skills = tmp_path / "dsh-skill"
    fake_skills.mkdir()
    (fake_skills / "account-low.yml").write_text("reasoningEffort: low\n", encoding="utf-8")
    missing_others = {
        "claude_cmd": tmp_path / "missing-claude",
        "qwen_cmd": tmp_path / "missing-qwen",
        "kimi_cmd": tmp_path / "missing-kimi",
        "gemini_cmd": tmp_path / "missing-gemini",
        "agy_cmd": tmp_path / "missing-agy",
    }

    # With codex_enabled=False, Codex must appear in disabled_by_config and NOT in available_models
    info_off = detect_local_adapters(
        cfg,
        codex_cmd=fake_codex,
        dsh_exe=fake_dsh,
        dsh_skills_dir=fake_skills,
        **missing_others,
    )
    assert "codex" in info_off["disabled_by_config"]
    assert "codex" not in info_off["available_models"]
    assert "dsh" in info_off["available_models"]
    assert "dsh/deepseek-v4-pro" in info_off["available_models"]
    assert info_off["recommended_routing"]["leaf"]["model"] == "dsh"
    assert info_off["recommended_routing"]["heavy"]["model"] == "dsh/deepseek-v4-pro"
    assert info_off["recommended_routing"]["quota_fallback"]["model"] == "dsh"

    # Enable Codex via CLI `baton config --enable-codex`
    rc = cli_main(["config", "--enable-codex", "--heavy-model", "codex"])
    assert rc == 0
    reloaded = load_global_config()
    assert reloaded.codex_enabled is True
    assert reloaded.heavy_task_model == "codex"
    assert reloaded.heavy_task_model_override is True

    info_on = detect_local_adapters(
        reloaded,
        codex_cmd=fake_codex,
        dsh_exe=fake_dsh,
        dsh_skills_dir=fake_skills,
        **missing_others,
    )
    assert "codex" in info_on["available_models"]
    assert info_on["recommended_routing"]["heavy"]["model"] == "codex"
    assert info_on["recommended_routing"]["quota_fallback"]["model"] == "dsh/deepseek-v4-pro"


def test_cli_config_preserves_saved_default_named_overrides_and_upgrades_old_config(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    cfg_path = tmp_path / "cfg" / "config.yaml"
    cfg_path.parent.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("BATON_CONFIG_PATH", str(cfg_path))
    monkeypatch.setenv("BATON_POOL_STATE_PATH", str(tmp_path / "pool_state.json"))

    fake_agy = tmp_path / "agy.exe"
    fake_codex = tmp_path / "codex.cmd"
    fake_dsh = tmp_path / "DSH NEXT.exe"
    fake_skills = tmp_path / "dsh-skill"
    fake_skills.mkdir()
    for p in (fake_agy, fake_codex, fake_dsh):
        p.write_text("bin", encoding="utf-8")
    (fake_skills / "account-low.yml").write_text("reasoningEffort: low\n", encoding="utf-8")

    monkeypatch.setattr(
        discovery,
        "discover_local_ecosystem",
        lambda **kwargs: {
            "cli_providers": [
                {"name": "agy", "installed": True, "executable": str(fake_agy)},
                {"name": "codex", "installed": True, "executable": str(fake_codex)},
                {"name": "dsh", "installed": True, "executable": str(fake_dsh)},
            ],
            "desktop_harnesses": [],
        },
    )
    adapter_kwargs = {
        "codex_cmd": fake_codex,
        "dsh_exe": fake_dsh,
        "dsh_skills_dir": fake_skills,
        "agy_cmd": fake_agy,
        "claude_cmd": tmp_path / "missing-claude",
        "qwen_cmd": tmp_path / "missing-qwen",
        "kimi_cmd": tmp_path / "missing-kimi",
        "gemini_cmd": tmp_path / "missing-gemini",
    }

    # Simulate an old pre-v0.14.1 config generated with default dsh/dsh_pro.
    cfg_path.write_text(
        "\n".join(
            [
                "routing_strategy: smart_hybrid",
                "default_leaf_model: dsh",
                "default_leaf_effort: low",
                "heavy_task_model: dsh_pro",
                "heavy_task_effort: high",
                "codex_enabled: false",
                "antigravity_enabled: true",
                "dsh_enabled: true",
                "dsh_pro_enabled: true",
            ]
        )
        + "\n",
        encoding="utf-8",
    )

    # Switching strategy without explicit model flags must prefer ready subscription.
    assert cli_main(["config", "--routing-strategy", "subscription_first"]) == 0
    capsys.readouterr()
    loaded = load_global_config(cfg_path)
    info_sub = detect_local_adapters(loaded, **adapter_kwargs)
    assert info_sub["recommended_routing"]["heavy"]["model"] == "antigravity"
    assert info_sub["recommended_routing"]["leaf"]["model"] == "antigravity"

    # Explicit CLI overrides matching legacy default names (dsh_pro / dsh) must stick across reloads.
    assert (
        cli_main(
            ["config", "--heavy-model", "dsh_pro", "--default-leaf", "dsh"]
        )
        == 0
    )
    capsys.readouterr()
    # A subsequent unrelated CLI toggle must not erase the saved explicit overrides.
    assert cli_main(["config", "--enable-codex"]) == 0
    capsys.readouterr()

    reloaded = load_global_config(cfg_path)
    assert reloaded.heavy_task_model == "dsh/deepseek-v4-pro"
    assert reloaded.heavy_task_model_override is True
    assert reloaded.default_leaf_model == "dsh"
    assert reloaded.default_leaf_model_override is True

    info_pinned = detect_local_adapters(reloaded, **adapter_kwargs)
    assert info_pinned["recommended_routing"]["heavy"]["model"] == "dsh/deepseek-v4-pro"
    assert info_pinned["recommended_routing"]["leaf"]["model"] == "dsh"
    assert info_pinned["recommended_routing"]["quota_fallback"]["model"] == "antigravity"

    assert cli_main(["config", "--heavy-model", "auto", "--default-leaf", "auto"]) == 0
    unpinned = detect_local_adapters(load_global_config(cfg_path), **adapter_kwargs)
    for role in ("heavy", "leaf"):
        assert unpinned["recommended_routing"][role]["model"] == "antigravity"


def test_init_run_auto_bootstraps_empty_non_git_folder_and_generates_chat_report(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    cfg_path = tmp_path / "global" / "config.yaml"
    monkeypatch.setenv("BATON_CONFIG_PATH", str(cfg_path))
    save_global_config(GlobalConfig(auto_init_git=True, max_depth=4), cfg_path)

    brand_new_dir = tmp_path / "fresh_project"
    brand_new_dir.mkdir()
    assert not (brand_new_dir / ".git").exists()

    # 1. `baton init-run` on brand-new empty non-git dir succeeds automatically!
    rc_init = cli_main(
        [
            "init-run",
            "--repo",
            str(brand_new_dir),
            "--goal",
            "Chat-First zero-friction bootstrap in empty dir",
            "--root-agent",
            "codex",
        ]
    )
    assert rc_init == 0
    init_out = json.loads(capsys.readouterr().out)
    run_id = init_out["run_id"]
    assert init_out["root_agent"] == "codex"
    assert init_out["policy"]["max_depth"] == 4
    assert (brand_new_dir / ".git").is_dir()

    # 2. Spawn a Mock write_only child -> auto-commit -> 4-gate merge -> `baton report`
    rc_spawn = cli_main(
        [
            "spawn",
            "--repo",
            str(brand_new_dir),
            "--run-id",
            run_id,
            "--node-id",
            "n-hello",
            "--role",
            "leaf",
            "--model",
            "mock",
            "--title",
            "Create hello module",
            "--goal",
            "Write hello.py",
            "--allow",
            "hello.py",
            "--prompt",
            json.dumps({"mode": "write_only", "file": "hello.py", "content": "MSG = 'hi'\n"}),
        ]
    )
    assert rc_spawn == 0
    capsys.readouterr()

    rc_merge = cli_main(["merge", "--repo", str(brand_new_dir), "--run-id", run_id, "--child", "n-hello"])
    assert rc_merge == 0
    capsys.readouterr()

    # 3. `baton report` renders clean Markdown ready for chat summary
    rc_rep = cli_main(["report", "--repo", str(brand_new_dir), "--run-id", run_id])
    assert rc_rep == 0
    md = capsys.readouterr().out
    assert f"Baton Run Report · `{run_id}`" in md
    assert "`n-hello`" in md
    assert "hello.py" in md
    assert "Ready — ask user for confirmation" in md
    assert "### Workflow Efficiency Trend" in md

    # 4. Human confirms in chat -> `baton finalize` merges onto main
    rc_fin = cli_main(["finalize", "--repo", str(brand_new_dir), "--run-id", run_id])
    assert rc_fin == 0
    capsys.readouterr()
    assert (brand_new_dir / "hello.py").read_text(encoding="utf-8") == "MSG = 'hi'\n"


def test_ensure_git_repo_handles_existing_empty_git_without_commits(tmp_path: Path) -> None:
    import subprocess

    repo = tmp_path / "empty_git"
    repo.mkdir()
    subprocess.run(["git", "init", "-b", "main"], cwd=repo, check=True, capture_output=True)

    info = GitWorktreeManager.ensure_git_repo(repo)
    assert info["initialized_git"] is False
    assert info["created_initial_commit"] is True
    assert info["branch"] == "main"
    assert len(info["head"]) == 40
