"""Tests for zero-config discovery, self-contained DSH profiles, and the live pool."""

from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path

import pytest

from agenttree import discovery
from agenttree.discovery import (
    DiscoveredApp,
    discover_local_ecosystem,
    ensure_self_contained_dsh_profiles,
    register_antigravity_mcp,
    scan_windows_uninstall_registry,
)
from agenttree.models import EffortLevel, ModelKind, NodeRole
from agenttree.pool import (
    GlobalComputePool,
    PoolModelEntry,
    WakeupSelectionResult,
    parse_quota_reset_seconds,
)
from agenttree.resilience import FallbackDecision


def _local_ts(hour: int, minute: int) -> float:
    return datetime(2026, 1, 15, hour, minute, 0).timestamp()


def test_parse_quota_reset_seconds_chinese_clock_and_durations() -> None:
    now = _local_ts(15, 35)
    # "你的使用额度已用完，将于 16:19 重置" -> 44 minutes = 2640s
    assert parse_quota_reset_seconds("你的使用额度已用完，将于 16:19 重置", now=now) == 44 * 60
    assert parse_quota_reset_seconds("额度不足，预计 16：20 恢复", now=now) == 45 * 60
    assert parse_quota_reset_seconds("请 1 小时 30 分钟后重试", now=now) == 5400
    assert parse_quota_reset_seconds("请求过多，25分钟后再试", now=now) == 1500


# --------------------------------------------------------------------- discovery
def test_discovered_app_model_defaults() -> None:
    app = DiscoveredApp(
        name="codex",
        category="cli_provider",
        installed=True,
    )
    assert app.executable is None
    assert app.source == ""
    assert app.notes == ""
    with pytest.raises(Exception):
        DiscoveredApp(
            name="bad",
            category="not-a-category",  # type: ignore[arg-type]
            installed=False,
        )


def test_ensure_self_contained_dsh_profiles(tmp_path: Path) -> None:
    profile_dir = tmp_path / "profiles" / "dsh"
    returned = ensure_self_contained_dsh_profiles(profile_dir)
    assert returned == profile_dir
    assert (profile_dir / "account-low.yml").read_text(encoding="utf-8") == (
        "reasoningEffort: low\n"
    )
    assert (profile_dir / "account.yml").read_text(encoding="utf-8") == (
        "reasoningEffort: high\n"
    )
    assert (profile_dir / "account-max.yml").read_text(encoding="utf-8") == (
        "reasoningEffort: max\n"
    )

    # Existing stale overlays are repaired atomically.
    (profile_dir / "account.yml").write_text("reasoningEffort: low\n", encoding="utf-8")
    ensure_self_contained_dsh_profiles(profile_dir)
    assert (profile_dir / "account.yml").read_text(encoding="utf-8") == (
        "reasoningEffort: high\n"
    )
    # A second call is idempotent and leaves no temp files.
    ensure_self_contained_dsh_profiles(profile_dir)
    assert sorted(p.name for p in profile_dir.iterdir()) == [
        "account-low.yml",
        "account-max.yml",
        "account.yml",
    ]


def test_ensure_self_contained_profiles_env_override(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    env_dir = tmp_path / "env-profiles"
    monkeypatch.setenv("ATREE_DSH_PROFILE_DIR", str(env_dir))
    returned = ensure_self_contained_dsh_profiles()
    assert returned == env_dir
    assert (env_dir / "account-max.yml").is_file()


def test_scan_windows_uninstall_registry_non_windows(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(discovery.sys, "platform", "linux")
    assert scan_windows_uninstall_registry() == []


def _isolate_discovery(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> Path:
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setattr(
        discovery.Path, "home", classmethod(lambda cls: home)
    )
    monkeypatch.setenv("PATH", str(tmp_path / "empty-path"))
    monkeypatch.setenv("APPDATA", str(tmp_path / "appdata"))
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "localappdata"))
    monkeypatch.setenv("ATREE_DSH_PROFILE_DIR", str(tmp_path / "profiles"))
    return home


def test_discover_local_ecosystem_from_extra_dirs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _isolate_discovery(tmp_path, monkeypatch)
    extra = tmp_path / "extra"
    extra.mkdir()
    cli_names = {
        "agy": "agy.cmd",
        "codex": "codex.cmd",
        "claude": "claude.cmd",
        "dsh": "dsh.cmd",
        "dsh_pro": "dsh_pro.cmd",
        "gemini": "gemini.cmd",
        "qwen": "qwen.cmd",
        "kimi": "kimi.cmd",
        "opencode": "opencode.cmd",
    }
    for filename in cli_names.values():
        (extra / filename).write_text("@echo off\n", encoding="utf-8")

    desktop_names = {
        "antigravity": ("antigravity", "Antigravity.exe"),
        "cursor": ("cursor", "Cursor.exe"),
        "dsh_next": ("dsh_next", "DSH NEXT.exe"),
    }
    for folder, filename in desktop_names.values():
        app_dir = extra / folder
        app_dir.mkdir()
        (app_dir / filename).write_text("", encoding="utf-8")

    result = discover_local_ecosystem(
        extra_search_dirs=[extra],
        check_registry=False,
    )
    assert result["dsh_profiles_dir"] == str(tmp_path / "profiles")
    assert (tmp_path / "profiles" / "account.yml").is_file()

    cli_by_name = {item["name"]: item for item in result["cli_providers"]}
    assert set(cli_by_name) == set(cli_names)
    for name in cli_names:
        assert cli_by_name[name]["installed"] is True
        assert cli_by_name[name]["category"] == "cli_provider"
        assert cli_by_name[name]["executable"]
    assert Path(cli_by_name["codex"]["executable"]) == extra / "codex.cmd"
    assert cli_by_name["codex"]["source"] == "extra"

    desktop_by_name = {
        item["name"]: item for item in result["desktop_harnesses"]
    }
    assert set(desktop_by_name) == set(desktop_names)
    for name in desktop_names:
        assert desktop_by_name[name]["installed"] is True
        assert desktop_by_name[name]["category"] == "desktop_harness"
        assert desktop_by_name[name]["executable"]
    assert Path(desktop_by_name["cursor"]["executable"]) == (
        extra / "cursor" / "Cursor.exe"
    )


def test_discover_local_ecosystem_registry_fallback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _isolate_discovery(tmp_path, monkeypatch)
    cursor_dir = tmp_path / "vendor" / "Cursor"
    cursor_dir.mkdir(parents=True)
    cursor_exe = cursor_dir / "Cursor.exe"
    cursor_exe.write_text("", encoding="utf-8")
    monkeypatch.setattr(
        discovery,
        "scan_windows_uninstall_registry",
        lambda: [("Cursor", str(cursor_exe))],
    )
    result = discover_local_ecosystem(extra_search_dirs=[], check_registry=True)
    desktop_by_name = {
        item["name"]: item for item in result["desktop_harnesses"]
    }
    cursor = desktop_by_name["cursor"]
    assert cursor["installed"] is True
    assert cursor["source"] == "registry"
    assert cursor["executable"] == str(cursor_exe)


def test_register_antigravity_mcp_non_destructive_and_atomic(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config_path = tmp_path / "antigravity" / "mcp_config.json"
    config_path.parent.mkdir(parents=True)
    original = {
        "theme": "dark",
        "mcpServers": {
            "other": {"command": "other-tool", "args": ["serve"]},
        },
    }
    config_path.write_text(json.dumps(original), encoding="utf-8")

    changed, returned_path = register_antigravity_mcp(config_path)
    assert changed is True
    assert returned_path == config_path
    data = json.loads(config_path.read_text(encoding="utf-8"))
    assert data["theme"] == "dark"
    assert data["mcpServers"]["other"] == {
        "command": "other-tool",
        "args": ["serve"],
    }
    assert data["mcpServers"]["agenttree"] == {
        "command": "atree",
        "args": ["mcp"],
    }

    changed_again, _ = register_antigravity_mcp(config_path)
    assert changed_again is False

    changed_custom, _ = register_antigravity_mcp(
        config_path,
        command="atree-custom",
        args=["mcp", "--stdio"],
    )
    assert changed_custom is True
    data_custom = json.loads(config_path.read_text(encoding="utf-8"))
    assert data_custom["mcpServers"]["agenttree"] == {
        "command": "atree-custom",
        "args": ["mcp", "--stdio"],
    }
    assert data_custom["mcpServers"]["other"]["command"] == "other-tool"

    malformed = tmp_path / "malformed.json"
    malformed.write_text("{ not valid json", encoding="utf-8")
    changed_bad, path_bad = register_antigravity_mcp(malformed)
    assert changed_bad is False
    assert path_bad == malformed
    assert malformed.read_text(encoding="utf-8") == "{ not valid json"

    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setattr(
        discovery.Path, "home", classmethod(lambda cls: home)
    )
    changed_default, default_path = register_antigravity_mcp()
    assert changed_default is True
    assert default_path == (
        home / ".gemini" / "antigravity" / "mcp_config.json"
    )
    assert default_path.is_file()
    assert not list(default_path.parent.glob("*.tmp"))


# -------------------------------------------------------------------- quota parse
def test_parse_quota_reset_seconds_all_formats() -> None:
    assert parse_quota_reset_seconds("try again in 23 minutes") == 23 * 60
    assert parse_quota_reset_seconds("in 2 hours") == 2 * 3600
    assert parse_quota_reset_seconds("in 1h 30m") == 90 * 60
    assert parse_quota_reset_seconds("in 45 seconds") == 45.0
    assert parse_quota_reset_seconds("Retry-After: 1800") == 1800.0
    assert parse_quota_reset_seconds("rate limited; Retry-After: 45m") == 2700.0

    now = _local_ts(10, 0)
    assert parse_quota_reset_seconds("resets at 14:30", now=now) == 4.5 * 3600
    assert parse_quota_reset_seconds("reset at 2:30 PM", now=now) == 4.5 * 3600
    assert parse_quota_reset_seconds("resets at 09:00", now=now) == 23 * 3600

    # Clamped to [30, 86400].
    assert parse_quota_reset_seconds("in 5 seconds") == 30.0
    assert parse_quota_reset_seconds("in 100 hours") == 86400.0
    assert parse_quota_reset_seconds("Retry-After: 0") == 30.0

    assert parse_quota_reset_seconds("") is None
    assert parse_quota_reset_seconds("quota exceeded") is None


# ------------------------------------------------------------------- pool state
def test_pool_failure_success_persistence_and_reset(tmp_path: Path) -> None:
    state_path = tmp_path / "pool_state.json"
    pool = GlobalComputePool(state_path)
    assert pool.state_path == state_path

    entry = pool.record_failure(
        ModelKind.CODEX,
        "HTTP 429: usage limit reached; try again in 23 minutes",
        now=1000.0,
    )
    assert entry.state == "COOLDOWN"
    assert entry.cooldown_until == 1000.0 + 23 * 60
    assert state_path.is_file()

    status = pool.get_status(
        [ModelKind.CODEX, ModelKind.DSH_PRO], now=1000.0
    )
    assert status["models"]["codex"]["state"] == "COOLDOWN"
    assert status["models"]["codex"]["cooldown_until"] == 2380.0
    assert status["models"]["dsh_pro"]["state"] == "HEALTHY"
    assert status["codex"]["state"] == "COOLDOWN"
    assert status["healthy"] == ["dsh_pro"]
    assert status["cooldown"] == ["codex"]
    assert status["earliest_reset_at"] == 2380.0

    reloaded = GlobalComputePool(state_path)
    status_reloaded = reloaded.get_status([ModelKind.CODEX], now=1100.0)
    assert status_reloaded["models"]["codex"]["state"] == "COOLDOWN"
    status_half_open = reloaded.get_status([ModelKind.CODEX], now=2381.0)
    assert status_half_open["models"]["codex"]["state"] == "HALF_OPEN"

    reloaded.record_success(ModelKind.CODEX, now=2400.0)
    status_healthy = reloaded.get_status([ModelKind.CODEX], now=2400.0)
    codex_status = status_healthy["models"]["codex"]
    assert codex_status["state"] == "HEALTHY"
    assert codex_status["consecutive_failures"] == 0
    assert codex_status["cooldown_until"] is None

    reloaded.record_failure(ModelKind.CODEX, "429", now=2500.0)
    reloaded.reset_model(ModelKind.CODEX)
    status_reset = reloaded.get_status([ModelKind.CODEX], now=2500.0)
    assert status_reset["models"]["codex"]["state"] == "HEALTHY"

    reloaded.reset_model()
    assert reloaded.get_status([ModelKind.CODEX], now=2500.0)["models"][
        "codex"
    ]["state"] == "HEALTHY"


def test_pool_cooldown_threshold_and_explicit_cooldown(
    tmp_path: Path,
) -> None:
    pool = GlobalComputePool(tmp_path / "pool.json")
    explicit = pool.record_failure(
        ModelKind.QWEN,
        "provider error",
        cooldown_seconds=120,
        now=10.0,
    )
    assert explicit.state == "COOLDOWN"
    assert explicit.cooldown_until == 130.0

    for index in range(3):
        entry = pool.record_failure(
            ModelKind.CLAUDE,
            "HTTP 429 rate limit",
            now=float(index),
        )
    assert entry.state == "UNAVAILABLE"
    assert entry.consecutive_failures == 3

    deprecated = pool.record_failure(
        ModelKind.GEMINI,
        "404 model_not_found: model has been deprecated",
        now=20.0,
    )
    assert deprecated.state == "UNAVAILABLE"


def test_pool_env_state_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    env_path = tmp_path / "env_pool_state.json"
    monkeypatch.setenv("ATREE_POOL_STATE_PATH", str(env_path))
    pool = GlobalComputePool()
    assert pool.state_path == env_path
    pool.record_failure(ModelKind.CODEX, "429", now=1.0)
    assert env_path.is_file()


def test_probe_model_updates_health_and_persists(tmp_path: Path) -> None:
    state_path = tmp_path / "probe_pool.json"
    pool = GlobalComputePool(state_path)
    pool.record_failure(
        ModelKind.CODEX,
        "429 usage limit; try again in 5 hours",
        now=0.0,
    )

    calls: list[ModelKind] = []

    def ok_probe(model: ModelKind) -> tuple[bool, str]:
        calls.append(model)
        return True, "woke"

    ok, detail = pool.probe_model(
        ModelKind.CODEX, probe_fn=ok_probe, now=100.0
    )
    assert ok is True
    assert detail == "woke"
    assert calls == [ModelKind.CODEX]
    status = pool.get_status([ModelKind.CODEX], now=100.0)
    assert status["models"]["codex"]["state"] == "HEALTHY"
    assert status["models"]["codex"]["last_probe_at"] == 100.0

    pool.record_failure(ModelKind.CODEX, "429", now=200.0)

    def failing_probe(model: ModelKind) -> tuple[bool, str]:
        return False, f"{model.value} still cooling: try again in 10 minutes"

    ok_fail, detail_fail = pool.probe_model(
        ModelKind.CODEX, probe_fn=failing_probe, now=300.0
    )
    assert ok_fail is False
    assert "10 minutes" in detail_fail
    status_fail = pool.get_status([ModelKind.CODEX], now=300.0)
    codex_status = status_fail["models"]["codex"]
    assert codex_status["state"] == "COOLDOWN"
    assert codex_status["cooldown_until"] == 300.0 + 600.0
    assert codex_status["last_probe_at"] == 300.0

    def raising_probe(_model: ModelKind) -> tuple[bool, str]:
        raise RuntimeError("probe crashed")

    ok_exc, detail_exc = pool.probe_model(
        ModelKind.CODEX, probe_fn=raising_probe, now=500.0
    )
    assert ok_exc is False
    assert "probe crashed" in detail_exc

    reloaded = GlobalComputePool(state_path)
    reloaded_status = reloaded.get_status([ModelKind.CODEX], now=1300.0)
    assert reloaded_status["models"]["codex"]["last_probe_at"] == 500.0


# ------------------------------------------------------------------- selection
def test_select_with_wakeup_healthy_same_tier_peer_uses_zero_probes(
    tmp_path: Path,
) -> None:
    pool = GlobalComputePool(tmp_path / "step1.json")
    pool.record_failure(
        ModelKind.CODEX,
        "429 try again in 5 hours",
        now=0.0,
    )
    probes: list[ModelKind] = []

    def probe(model: ModelKind) -> tuple[bool, str]:
        probes.append(model)
        return True, "should not be called"

    result = pool.select_with_wakeup(
        failed_model=ModelKind.CODEX,
        failed_effort=EffortLevel.HIGH,
        node_role=NodeRole.LEAF,
        available_models=[ModelKind.CODEX, ModelKind.DSH_PRO],
        now=0.0,
        probe_fn=probe,
    )
    assert isinstance(result, WakeupSelectionResult)
    assert isinstance(result.decision, FallbackDecision)
    assert result.decision.strategy == "PEER_SWAP"
    assert result.decision.to_model == ModelKind.DSH_PRO
    assert result.decision.to_effort == EffortLevel.HIGH
    assert result.woke_up_model is None
    assert result.probe_log == []
    assert result.earliest_reset_at is None
    assert probes == []


def test_select_with_wakeup_exact_codex_to_dsh_pro_to_codex_scenario(
    tmp_path: Path,
) -> None:
    state_path = tmp_path / "scenario_pool.json"
    pool = GlobalComputePool(state_path)
    t0 = 1_000_000.0

    # T=0: codex hits its quota and enters cooldown.
    pool.record_failure(
        ModelKind.CODEX,
        "Error 429: 5-hour usage limit reached; try again in 5 hours",
        now=t0,
    )
    initial = pool.select_with_wakeup(
        failed_model=ModelKind.CODEX,
        failed_effort=EffortLevel.HIGH,
        node_role=NodeRole.LEAF,
        available_models=[ModelKind.CODEX, ModelKind.DSH_PRO],
        now=t0,
        probe_fn=lambda _m: (True, "unexpected probe"),
    )
    assert initial.decision.strategy == "PEER_SWAP"
    assert initial.decision.to_model == ModelKind.DSH_PRO
    assert initial.decision.to_effort == EffortLevel.HIGH
    assert initial.woke_up_model is None
    assert initial.probe_log == []

    # T=25m: dsh_pro high hits its own quota.
    t25 = t0 + 25 * 60
    pool.record_failure(
        ModelKind.DSH_PRO,
        "Error 429: usage limit; try again in 23 minutes",
        now=t25,
    )

    probes: list[ModelKind] = []

    def wake_codex(model: ModelKind) -> tuple[bool, str]:
        probes.append(model)
        return True, "codex quota reset verified"

    result = pool.select_with_wakeup(
        failed_model=ModelKind.DSH_PRO,
        failed_effort=EffortLevel.HIGH,
        node_role=NodeRole.LEAF,
        available_models=[ModelKind.CODEX, ModelKind.DSH_PRO],
        now=t25,
        probe_fn=wake_codex,
    )
    assert probes == [ModelKind.CODEX]
    assert result.decision.strategy == "PEER_SWAP"
    assert result.decision.to_model == ModelKind.CODEX
    assert result.decision.to_effort == EffortLevel.HIGH
    assert result.woke_up_model == ModelKind.CODEX
    assert result.earliest_reset_at is None
    assert len(result.probe_log) == 1
    assert result.probe_log[0]["model"] == "codex"
    assert result.probe_log[0]["ok"] is True

    # codex:high must be persisted as HEALTHY.
    status = pool.get_status(
        [ModelKind.CODEX, ModelKind.DSH_PRO], now=t25
    )
    assert status["models"]["codex"]["state"] == "HEALTHY"
    assert status["models"]["dsh_pro"]["state"] == "COOLDOWN"

    reloaded = GlobalComputePool(state_path)
    reloaded_status = reloaded.get_status([ModelKind.CODEX], now=t25)
    assert reloaded_status["models"]["codex"]["state"] == "HEALTHY"


def test_select_with_wakeup_probes_before_downgrade_and_respects_interval(
    tmp_path: Path,
) -> None:
    pool = GlobalComputePool(tmp_path / "wakeup_fallback.json")
    t = 10_000.0
    pool.record_failure(
        ModelKind.CODEX,
        "try again in 10 minutes",
        now=t,
    )
    pool.record_failure(
        ModelKind.DSH_PRO,
        "try again in 10 minutes",
        now=t,
    )

    # dsh:high is healthy but Tier 2 (a downgrade). The pool must first probe
    # the wakeable Tier-1 codex model.
    probe_calls: list[ModelKind] = []

    def failing_probe(model: ModelKind) -> tuple[bool, str]:
        probe_calls.append(model)
        return False, "still cooling; try again in 5 minutes"

    result = pool.select_with_wakeup(
        failed_model=ModelKind.DSH_PRO,
        failed_effort=EffortLevel.HIGH,
        node_role=NodeRole.LEAF,
        available_models=[
            ModelKind.DSH_PRO,
            ModelKind.CODEX,
            ModelKind.DSH,
        ],
        now=t + 10,
        min_probe_interval_s=60.0,
        probe_fn=failing_probe,
    )
    assert probe_calls == [ModelKind.CODEX]
    assert result.decision.strategy == "DOWNGRADE_FALLBACK"
    assert result.decision.to_model == ModelKind.DSH
    assert result.decision.to_effort == EffortLevel.HIGH
    assert result.woke_up_model is None
    assert len(result.probe_log) == 1
    assert result.probe_log[0]["ok"] is False
    assert result.probe_log[0]["model"] == "codex"
    assert result.earliest_reset_at == (t + 10) + 5 * 60

    # Within min_probe_interval_s, codex must not be probed again.
    skipped_calls: list[ModelKind] = []

    def should_not_probe(model: ModelKind) -> tuple[bool, str]:
        skipped_calls.append(model)
        return True, "too soon"

    skipped = pool.select_with_wakeup(
        failed_model=ModelKind.DSH_PRO,
        failed_effort=EffortLevel.HIGH,
        node_role=NodeRole.LEAF,
        available_models=[
            ModelKind.DSH_PRO,
            ModelKind.CODEX,
            ModelKind.DSH,
        ],
        now=t + 20,
        min_probe_interval_s=60.0,
        probe_fn=should_not_probe,
    )
    assert skipped_calls == []
    assert skipped.probe_log == []
    assert skipped.decision.to_model == ModelKind.DSH

    # Once the interval has elapsed, a successful probe wakes codex and upgrades
    # the selection back to the healthy same-tier peer.
    wake_calls: list[ModelKind] = []

    def successful_probe(model: ModelKind) -> tuple[bool, str]:
        wake_calls.append(model)
        return True, "quota reset"

    woke = pool.select_with_wakeup(
        failed_model=ModelKind.DSH_PRO,
        failed_effort=EffortLevel.HIGH,
        node_role=NodeRole.LEAF,
        available_models=[
            ModelKind.DSH_PRO,
            ModelKind.CODEX,
            ModelKind.DSH,
        ],
        now=t + 80,
        min_probe_interval_s=60.0,
        probe_fn=successful_probe,
    )
    assert wake_calls == [ModelKind.CODEX]
    assert woke.decision.strategy == "PEER_SWAP"
    assert woke.decision.to_model == ModelKind.CODEX
    assert woke.decision.to_effort == EffortLevel.HIGH
    assert woke.woke_up_model == ModelKind.CODEX
    assert woke.earliest_reset_at is None


def test_pool_model_entry_model_validation() -> None:
    entry = PoolModelEntry(model=ModelKind.CODEX)
    assert entry.state == "HEALTHY"
    assert entry.consecutive_failures == 0
