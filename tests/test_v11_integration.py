"""Fast zero-token integration tests for v0.11 CLI, config, adapter, and runner wiring."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

from baton import discovery
from baton.cli import main as cli_main
from baton.commander import CommanderExecOutcome, CommanderSession
from baton.config import (
    CustomProviderSpec,
    GlobalConfig,
    load_global_config,
    save_global_config,
)
from baton.models import EffortLevel, ModelKind
from baton.pool import GlobalComputePool
from baton.supervisor.adapters import AdapterConfigError, DshAdapter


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


def test_dsh_adapter_auto_fallback_to_self_contained_profiles(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: home))
    profile_dir = tmp_path / "profiles"
    monkeypatch.setenv("BATON_DSH_PROFILE_DIR", str(profile_dir))

    adapter = DshAdapter(
        dsh_exe=tmp_path / "DSH NEXT.exe",
        dsh_cli_js=tmp_path / "bin.js",
    )
    assert adapter._explicit_skills_dir is False
    patch = adapter.resolve_patch_file(EffortLevel.HIGH)
    assert patch == profile_dir / "account.yml"
    assert patch.is_file()
    assert patch.read_text(encoding="utf-8") == "reasoningEffort: high\n"

    explicit = DshAdapter(
        dsh_exe=tmp_path / "DSH NEXT.exe",
        dsh_cli_js=tmp_path / "bin.js",
        skills_dir=tmp_path / "missing-skills",
    )
    assert explicit._explicit_skills_dir is True
    with pytest.raises(AdapterConfigError):
        explicit.resolve_patch_file(EffortLevel.LOW)


def test_global_config_custom_providers_roundtrip(tmp_path: Path) -> None:
    cfg = GlobalConfig(
        custom_providers={
            "local_cli": CustomProviderSpec(
                tier=1,
                command=["local-cli", "--headless"],
                stdin_mode=False,
                env={"LOCAL_API_KEY": "test"},
                quota_patterns=["429", "usage limit"],
            )
        }
    )
    cfg_path = tmp_path / "config.yaml"
    save_global_config(cfg, cfg_path)
    loaded = load_global_config(cfg_path)
    spec = loaded.custom_providers["local_cli"]
    assert spec.tier == 1
    assert spec.command == ["local-cli", "--headless"]
    assert spec.stdin_mode is False
    assert spec.env == {"LOCAL_API_KEY": "test"}
    assert spec.quota_patterns == ["429", "usage limit"]

    legacy_path = tmp_path / "legacy.yaml"
    legacy_path.write_text("default_leaf_model: codex\n", encoding="utf-8")
    legacy = load_global_config(legacy_path)
    assert legacy.custom_providers == {}


def test_cli_pool_status_and_reset(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    state_path = tmp_path / "pool_state.json"
    monkeypatch.setenv("BATON_POOL_STATE_PATH", str(state_path))
    monkeypatch.setattr(
        discovery,
        "discover_local_ecosystem",
        lambda **kwargs: {
            "cli_providers": [],
            "desktop_harnesses": [
                {
                    "name": "dsh_next",
                    "category": "desktop_harness",
                    "installed": True,
                    "executable": "/fake/DSH NEXT.exe",
                    "source": "test",
                    "notes": "",
                }
            ],
            "dsh_profiles_dir": str(tmp_path / "profiles"),
        },
    )
    pool = GlobalComputePool(state_path)
    pool.record_failure(
        ModelKind.CODEX,
        "429 usage limit reached; try again in 10 minutes",
    )

    rc = cli_main(["pool", "--json"])
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["models"]["codex"]["state"] == "COOLDOWN"
    assert "codex" in payload["cooldown"]
    assert payload["earliest_reset_at"] is not None
    assert "dsh_next" in payload["desktop_harnesses"]

    rc_reset = cli_main(["pool", "--reset", "--json"])
    assert rc_reset == 0
    reset_payload = json.loads(capsys.readouterr().out)
    assert reset_payload["models"]["codex"]["state"] == "HEALTHY"
    assert reset_payload["cooldown"] == []


def test_cli_setup_json_backward_compatible_with_desktop_harnesses(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    cfg_path = tmp_path / "config.yaml"
    monkeypatch.setenv("BATON_CONFIG_PATH", str(cfg_path))
    auto_profiles = tmp_path / "auto_profiles"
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
            "cli_providers": [],
            "desktop_harnesses": [
                {
                    "name": "dsh_next",
                    "category": "desktop_harness",
                    "installed": True,
                    "executable": "/fake/DSH NEXT.exe",
                    "source": "test",
                    "notes": "",
                }
            ],
            "dsh_profiles_dir": str(auto_profiles),
        },
    )
    monkeypatch.setattr(
        discovery,
        "register_antigravity_mcp",
        lambda *a, **k: (True, tmp_path / "mcp_config.json"),
    )
    skill_dir = tmp_path / "skills"
    rc = cli_main(
        [
            "setup",
            "--json",
            "--skill-dir",
            str(skill_dir),
            "--install-mcp",
        ]
    )
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    assert set(payload) >= {
        "config_path",
        "installed_skills",
        "available_models",
        "disabled_by_config",
        "recommended_routing",
        "desktop_harnesses",
        "mcp_registered",
    }
    assert isinstance(payload["desktop_harnesses"], dict)
    assert "dsh_next" in payload["desktop_harnesses"]
    assert payload["mcp_registered"] is True
    assert (skill_dir / "baton-root" / "SKILL.md").is_file()


def test_cli_run_mock_commander_end_to_end(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setenv("BATON_CONFIG_PATH", str(tmp_path / "config.yaml"))
    monkeypatch.setenv("BATON_POOL_STATE_PATH", str(tmp_path / "pool_state.json"))
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-b", "main")
    _git(repo, "config", "user.name", "Test Bot")
    _git(repo, "config", "user.email", "test@baton.local")
    (repo / "README.md").write_text("hello\n", encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "init")

    calls: list[tuple[ModelKind, EffortLevel | None, str]] = []

    def fake_invoke(
        self: CommanderSession,
        model: ModelKind,
        effort: EffortLevel | None,
        prompt: str,
        **kwargs: object,
    ) -> CommanderExecOutcome:
        calls.append((model, effort, prompt))
        return CommanderExecOutcome(exit_code=0, stdout="Hello from mocked commander")

    monkeypatch.setattr(
        CommanderSession, "_invoke_cli_commander", fake_invoke
    )
    rc = cli_main(
        [
            "run",
            "Say hello",
            "--repo",
            str(repo),
            "--commander",
            "mock",
            "--json",
        ]
    )
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["success"] is True
    assert payload["assistant_message"] == "Hello from mocked commander"
    assert payload["commander_model"] == "mock"
    assert calls and calls[0][0] == ModelKind.MOCK
    assert "Say hello" in calls[0][2]


def test_routing_automatically_skips_cooling_model_and_rejoins_on_expiry(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import time

    from baton.config import detect_local_adapters

    state_path = tmp_path / "pool_state.json"
    monkeypatch.setenv("BATON_POOL_STATE_PATH", str(state_path))
    fake_codex = tmp_path / "codex.cmd"
    fake_dsh = tmp_path / "DSH NEXT.exe"
    fake_skills = tmp_path / "dsh-skills"
    fake_skills.mkdir()
    fake_codex.write_text("@echo off\n", encoding="utf-8")
    fake_dsh.write_text("exe", encoding="utf-8")
    (fake_skills / "account-low.yml").write_text("reasoningEffort: low\n", encoding="utf-8")

    cfg = GlobalConfig(codex_enabled=True, heavy_task_model="codex")
    now = time.time()
    pool = GlobalComputePool(state_path)

    # 1. Codex hits quota -> enters COOLDOWN (try again in 30 minutes).
    pool.record_failure(
        ModelKind.CODEX,
        "QUOTA_COOLDOWN",
        stdout="You've hit your usage limit. Try again in 30 minutes.",
        now=now,
    )
    during_cooldown = detect_local_adapters(
        cfg,
        codex_cmd=fake_codex,
        dsh_exe=fake_dsh,
        dsh_skills_dir=fake_skills,
        claude_cmd=tmp_path / "missing-claude",
        qwen_cmd=tmp_path / "missing-qwen",
        kimi_cmd=tmp_path / "missing-kimi",
        gemini_cmd=tmp_path / "missing-gemini",
        agy_cmd=tmp_path / "missing-agy",
    )
    assert "codex" in during_cooldown["cooling_models"]
    assert during_cooldown["recommended_routing"]["heavy"]["model"] == "dsh/deepseek-v4-pro"

    # 2. Simulate cooldown expiry (no manual --enable-codex needed!).
    pool.record_failure(
        ModelKind.CODEX,
        "QUOTA_COOLDOWN",
        stdout="Try again in 30 seconds.",
        now=now - 120.0,
    )
    after_expiry = detect_local_adapters(
        cfg,
        codex_cmd=fake_codex,
        dsh_exe=fake_dsh,
        dsh_skills_dir=fake_skills,
        claude_cmd=tmp_path / "missing-claude",
        qwen_cmd=tmp_path / "missing-qwen",
        kimi_cmd=tmp_path / "missing-kimi",
        gemini_cmd=tmp_path / "missing-gemini",
        agy_cmd=tmp_path / "missing-agy",
    )
    assert "codex" not in after_expiry["cooling_models"]
    assert after_expiry["recommended_routing"]["heavy"]["model"] == "codex"
