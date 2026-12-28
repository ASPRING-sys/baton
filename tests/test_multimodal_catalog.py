"""Tests for v0.14 multimodal catalog profiles and MediaProviderSpec config."""

from __future__ import annotations

from pathlib import Path

import pytest

from baton.catalog import (
    BUILTIN_MEDIA_PROFILES,
    BUILTIN_PROFILES,
    VALID_MODALITIES,
    format_pool_table,
    list_installed_profiles,
)
from baton.config import (
    GlobalConfig,
    MediaProviderSpec,
    load_global_config,
    save_global_config,
)
from baton.models import ModelKind


def test_media_provider_spec_and_global_config_roundtrip(tmp_path: Path) -> None:
    cfg = GlobalConfig(
        media_providers={
            "local/flux": MediaProviderSpec(
                modality="image",
                kind="http_openai_image",
                endpoint="http://localhost:8080/v1/images",
                model="flux-pro",
                api_key_env="FLUX_API_KEY",
                tier=2,
                quota_patterns=["429", "rate limit"],
            ),
            "local/wan": MediaProviderSpec(
                modality="video",
                kind="cli",
                command=["wan-cli", "generate"],
                tier=3,
            ),
        }
    )
    cfg_path = tmp_path / "config.yaml"
    save_global_config(cfg, cfg_path)
    loaded = load_global_config(cfg_path)

    assert set(loaded.media_providers.keys()) == {"local/flux", "local/wan"}
    flux = loaded.media_providers["local/flux"]
    assert flux.modality == "image"
    assert flux.kind == "http_openai_image"
    assert flux.endpoint == "http://localhost:8080/v1/images"
    assert flux.model == "flux-pro"
    assert flux.api_key_env == "FLUX_API_KEY"
    assert flux.tier == 2
    assert flux.quota_patterns == ["429", "rate limit"]

    wan = loaded.media_providers["local/wan"]
    assert wan.modality == "video"
    assert wan.kind == "cli"
    assert wan.command == ["wan-cli", "generate"]
    assert wan.tier == 3
    assert wan.endpoint is None
    assert wan.api_key_env is None


def test_media_provider_spec_defaults_and_forbids_extra_fields() -> None:
    spec = MediaProviderSpec(modality="audio")
    assert spec.kind == "http_generic"
    assert spec.endpoint is None
    assert spec.command == []
    assert spec.model == ""
    assert spec.api_key_env is None
    assert spec.tier == 1
    assert spec.quota_patterns == []

    with pytest.raises(Exception):
        MediaProviderSpec(modality="image", unexpected=True)


def test_legacy_config_without_media_providers_remains_valid(tmp_path: Path) -> None:
    legacy_path = tmp_path / "legacy.yaml"
    legacy_path.write_text("default_leaf_model: codex\n", encoding="utf-8")
    loaded = load_global_config(legacy_path)
    assert loaded.media_providers == {}
    assert loaded.custom_providers == {}


def test_modality_constants_and_builtin_profiles() -> None:
    assert VALID_MODALITIES == ("code", "image", "video", "audio")
    assert all(p.modality == "code" for p in BUILTIN_PROFILES)
    assert [p.profile_id for p in BUILTIN_MEDIA_PROFILES] == ["agy/nano-banana"]
    nano = BUILTIN_MEDIA_PROFILES[0]
    assert nano.modality == "image"
    assert nano.provider is ModelKind.ANTIGRAVITY
    assert nano.provider_model_arg == "nano-banana"
    assert nano.tier == 1
    assert nano.display_name == "agy / Nano-Banana (Image)"
    assert nano.aliases == ("nano-banana", "agy-image", "image")


def test_list_installed_profiles_include_media_includes_builtin_and_custom() -> None:
    media_providers = {
        "local/flux": MediaProviderSpec(
            modality="image",
            kind="http_openai_image",
            endpoint="http://localhost:8080/v1/images",
            model="flux-pro",
            tier=2,
        ),
        "local/wan": MediaProviderSpec(
            modality="video",
            kind="cli",
            command=["wan-cli"],
            model="wan-2",
            tier=3,
        ),
    }
    profiles = list_installed_profiles(
        [ModelKind.ANTIGRAVITY, ModelKind.DSH, ModelKind.CODEX],
        media_providers=media_providers,
        include_media=True,
    )
    ids = [p.profile_id for p in profiles]
    assert "agy/nano-banana" in ids
    assert "dsh/deepseek-v4.1-flash" in ids
    assert "codex/gpt-6.3-astra" in ids
    assert "local/flux" in ids
    assert "local/wan" in ids

    by_id = {p.profile_id: p for p in profiles}
    assert by_id["agy/nano-banana"].modality == "image"
    assert by_id["local/flux"].modality == "image"
    assert by_id["local/flux"].harness == "local"
    assert by_id["local/flux"].model_name == "flux-pro"
    assert by_id["local/wan"].modality == "video"
    assert by_id["local/wan"].model_name == "wan-2"


def test_list_installed_profiles_default_excludes_media() -> None:
    media_providers = {
        "local/flux": MediaProviderSpec(modality="image", model="flux-pro"),
    }
    profiles = list_installed_profiles(
        [ModelKind.ANTIGRAVITY, ModelKind.DSH],
        media_providers=media_providers,
    )
    ids = [p.profile_id for p in profiles]
    assert "agy/nano-banana" not in ids
    assert "local/flux" not in ids
    assert all(p.modality == "code" for p in profiles)


def test_list_installed_profiles_filters_by_modality() -> None:
    media_providers = {
        "local/flux": MediaProviderSpec(modality="image", model="flux-pro"),
        "local/wan": MediaProviderSpec(modality="video", model="wan-2"),
        "local/whisper": MediaProviderSpec(modality="audio", command=["whisper"]),
    }
    available = [ModelKind.ANTIGRAVITY, ModelKind.DSH]

    images = list_installed_profiles(
        available, media_providers=media_providers, modality="image"
    )
    assert [p.profile_id for p in images] == ["agy/nano-banana", "local/flux"]
    assert all(p.modality == "image" for p in images)

    videos = list_installed_profiles(
        available, media_providers=media_providers, modality="video"
    )
    assert [p.profile_id for p in videos] == ["local/wan"]
    assert all(p.modality == "video" for p in videos)

    audios = list_installed_profiles(
        available, media_providers=media_providers, modality="audio"
    )
    assert [p.profile_id for p in audios] == ["local/whisper"]
    assert all(p.modality == "audio" for p in audios)

    code_only = list_installed_profiles(
        available, media_providers=media_providers, modality="code"
    )
    assert all(p.modality == "code" for p in code_only)
    assert "agy/nano-banana" not in [p.profile_id for p in code_only]


def test_format_pool_table_modality_column_conditional() -> None:
    code_profiles = list_installed_profiles([ModelKind.DSH])
    code_table = format_pool_table(code_profiles)
    assert "Modality" not in code_table
    assert "Native Efforts" in code_table.splitlines()[1]
    # Explicit show_modality adds the column for code-only lists too.
    forced = format_pool_table(code_profiles, show_modality=True)
    header = forced.splitlines()[1]
    assert "Modality" in header
    assert header.index("Tier") < header.index("Modality") < header.index("Native Efforts")
    assert "code" in forced.splitlines()[3]

    media_profiles = {
        "local/flux": MediaProviderSpec(modality="image", model="flux-pro"),
        "local/wan": MediaProviderSpec(modality="video", model="wan-2"),
    }
    mixed = list_installed_profiles(
        [ModelKind.ANTIGRAVITY, ModelKind.DSH],
        media_providers=media_profiles,
        include_media=True,
    )
    table = format_pool_table(mixed)
    lines = table.splitlines()
    header = lines[1]
    assert "Modality" in header
    assert header.index("Tier") < header.index("Modality") < header.index("Native Efforts")
    row_lines = lines[3:-1]
    nano_row = next(r for r in row_lines if "Nano-Banana (Image)" in r)
    assert "| image" in nano_row
    flux_row = next(r for r in row_lines if "flux-pro" in r)
    assert "| image" in flux_row
    wan_row = next(r for r in row_lines if "wan-2" in r)
    assert "| video" in wan_row
    code_row = next(r for r in row_lines if "DeepSeek-V4.1-Flash" in r)
    assert "| code" in code_row


def test_catalog_billing_tags_distinguish_subscription_and_payg() -> None:
    by_id = {p.profile_id: p for p in BUILTIN_PROFILES}
    assert by_id["dsh/deepseek-v4-pro"].billing == "payg"
    assert by_id["dsh/deepseek-v4.1-flash"].billing == "payg"
    assert by_id["gemini/gemini-cli"].billing == "payg"
    assert by_id["agy/gemini-4-neon"].billing == "subscription"
    assert by_id["codex/gpt-6.3-astra"].billing == "subscription"
    assert by_id["claude/claude-opus"].billing == "subscription"
    assert BUILTIN_MEDIA_PROFILES[0].billing == "subscription"

    custom = list_installed_profiles(
        [ModelKind.ANTIGRAVITY],
        media_providers={
            "api/flux": MediaProviderSpec(
                modality="image", api_key_env="FLUX_KEY", model="flux"
            ),
            "local/wan": MediaProviderSpec(
                modality="video", kind="cli", command=["wan"], model="wan"
            ),
        },
        include_media=True,
    )
    custom_by_id = {p.profile_id: p for p in custom}
    assert custom_by_id["api/flux"].billing == "payg"
    assert custom_by_id["local/wan"].billing == "subscription"


def test_smart_hybrid_routing_and_subscription_preferred_peer_swap(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from baton import discovery
    from baton.config import detect_local_adapters
    from baton.models import EffortLevel, NodeRole, WriteMode
    from baton.resilience import select_handoff_candidate

    monkeypatch.setenv("BATON_POOL_STATE_PATH", str(tmp_path / "pool_state.json"))
    monkeypatch.setattr(
        discovery,
        "discover_local_ecosystem",
        lambda **kwargs: {"cli_providers": [], "desktop_harnesses": []},
    )
    fake_agy = tmp_path / "agy.exe"
    fake_codex = tmp_path / "codex.cmd"
    fake_dsh = tmp_path / "DSH NEXT.exe"
    fake_skills = tmp_path / "dsh-skills"
    fake_skills.mkdir()
    for p in (fake_agy, fake_codex, fake_dsh):
        p.write_text("bin", encoding="utf-8")
    (fake_skills / "account-low.yml").write_text("reasoningEffort: low\n", encoding="utf-8")

    cfg = GlobalConfig(
        routing_strategy="smart_hybrid",
        heavy_task_model="antigravity",
        default_leaf_model="antigravity",
        codex_enabled=True,
        antigravity_enabled=True,
    )
    info = detect_local_adapters(
        cfg,
        codex_cmd=fake_codex,
        dsh_exe=fake_dsh,
        dsh_skills_dir=fake_skills,
        agy_cmd=fake_agy,
        claude_cmd=tmp_path / "missing-claude",
        qwen_cmd=tmp_path / "missing-qwen",
        kimi_cmd=tmp_path / "missing-kimi",
        gemini_cmd=tmp_path / "missing-gemini",
    )
    routing = info["recommended_routing"]
    assert routing["routing_strategy"] == "smart_hybrid"
    # Core / standard work uses subscription; repetitive bulk work uses cheap high-cache PAYG Flash!
    assert routing["heavy"]["model"] == "antigravity"
    assert routing["standard"]["model"] == "antigravity"
    assert routing["bulk"]["model"] == "dsh"
    assert routing["quota_fallback"]["model"] == "codex"

    # Peer swap prefers healthy subscription (ANTIGRAVITY) ahead of PAYG (DSH_PRO).
    swap = select_handoff_candidate(
        failed_model=ModelKind.CODEX,
        failed_effort=EffortLevel.HIGH,
        node_role=NodeRole.LEAF,
        write_mode=WriteMode.WORKTREE_WRITE,
        available_models=[ModelKind.CODEX, ModelKind.ANTIGRAVITY, ModelKind.DSH_PRO],
    )
    assert swap.strategy == "PEER_SWAP"
    assert swap.to_model == ModelKind.ANTIGRAVITY
    assert swap.to_effort == EffortLevel.HIGH


def _setup_mocked_cli_env(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    installed: set[str],
) -> tuple[dict[str, Path], Path]:
    from baton import discovery

    pool_path = tmp_path / "pool_state.json"
    monkeypatch.setenv("BATON_POOL_STATE_PATH", str(pool_path))

    bins = {
        "agy": tmp_path / "agy.exe",
        "codex": tmp_path / "codex.cmd",
        "claude": tmp_path / "claude",
        "dsh": tmp_path / "DSH NEXT.exe",
        "qwen": tmp_path / "qwen",
        "kimi": tmp_path / "kimi",
        "gemini": tmp_path / "gemini",
    }
    cli_providers: list[dict[str, object]] = []
    for name, path in bins.items():
        if name in installed:
            path.write_text("bin", encoding="utf-8")
            cli_providers.append(
                {"name": name, "installed": True, "executable": str(path)}
            )
        else:
            cli_providers.append({"name": name, "installed": False, "executable": None})

    skills_dir = tmp_path / "dsh-skills"
    skills_dir.mkdir(exist_ok=True)
    if "dsh_flash" in installed:
        (skills_dir / "account-low.yml").write_text(
            "reasoningEffort: low\n", encoding="utf-8"
        )

    monkeypatch.setattr(
        discovery,
        "discover_local_ecosystem",
        lambda **kwargs: {"cli_providers": cli_providers, "desktop_harnesses": []},
    )

    kwargs = {
        "agy_cmd": bins["agy"],
        "codex_cmd": bins["codex"],
        "claude_cmd": bins["claude"],
        "dsh_exe": bins["dsh"],
        "dsh_skills_dir": skills_dir,
        "qwen_cmd": bins["qwen"],
        "kimi_cmd": bins["kimi"],
        "gemini_cmd": bins["gemini"],
    }
    return kwargs, pool_path


def test_default_smart_hybrid_and_subscription_first_prefer_ready_subscriptions(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from baton.config import detect_local_adapters
    from baton.pool import GlobalComputePool

    kwargs, pool_path = _setup_mocked_cli_env(
        tmp_path,
        monkeypatch,
        installed={"agy", "codex", "claude", "dsh", "dsh_flash"},
    )

    # 1. Default GlobalConfig() (smart_hybrid): heavy prefers agy over dsh_pro; bulk stays dsh.
    cfg_default = GlobalConfig(codex_enabled=True)
    r_hybrid = detect_local_adapters(cfg_default, **kwargs)["recommended_routing"]
    assert r_hybrid["routing_strategy"] == "smart_hybrid"
    assert r_hybrid["heavy"]["model"] == "antigravity"
    assert r_hybrid["standard"]["model"] == "antigravity"
    assert r_hybrid["leaf"]["model"] == "dsh"
    assert r_hybrid["bulk"]["model"] == "dsh"
    assert r_hybrid["quota_fallback"]["model"] == "codex"
    assert r_hybrid["quota_fallback"]["model"] != r_hybrid["heavy"]["model"]

    # 2. Default subscription_first: both heavy and leaf prefer ready subscriptions.
    cfg_sub = GlobalConfig(routing_strategy="subscription_first", codex_enabled=True)
    r_sub = detect_local_adapters(cfg_sub, **kwargs)["recommended_routing"]
    assert r_sub["heavy"]["model"] == "antigravity"
    assert r_sub["leaf"]["model"] == "antigravity"
    assert r_sub["standard"]["model"] == "antigravity"
    assert r_sub["bulk"]["model"] == "antigravity"
    assert r_sub["quota_fallback"]["model"] == "codex"
    assert r_sub["quota_fallback"]["model"] != r_sub["heavy"]["model"]

    # 3. Skip disabled and cooling subscriptions in order: agy disabled, codex cooling -> claude!
    pool = GlobalComputePool(pool_path)
    pool.record_failure(
        ModelKind.CODEX,
        "QUOTA_COOLDOWN",
        stdout="429 rate limit; try again in 30 minutes",
    )
    cfg_skip = GlobalConfig(
        routing_strategy="subscription_first",
        antigravity_enabled=False,
        codex_enabled=True,
    )
    info_skip = detect_local_adapters(cfg_skip, **kwargs)
    assert "antigravity" in info_skip["disabled_by_config"]
    assert "codex" in info_skip["cooling_models"]
    r_skip = info_skip["recommended_routing"]
    assert r_skip["heavy"]["model"] == "claude"
    assert r_skip["leaf"]["model"] == "claude"
    assert r_skip["quota_fallback"]["model"] == "dsh/deepseek-v4-pro"
    assert r_skip["quota_fallback"]["model"] != r_skip["heavy"]["model"]

    # 4. Also verify smart_hybrid falls through agy -> codex -> claude before dsh_pro.
    cfg_hybrid_skip = GlobalConfig(
        routing_strategy="smart_hybrid",
        antigravity_enabled=False,
        codex_enabled=True,
    )
    r_hybrid_skip = detect_local_adapters(cfg_hybrid_skip, **kwargs)[
        "recommended_routing"
    ]
    assert r_hybrid_skip["heavy"]["model"] == "claude"
    assert r_hybrid_skip["bulk"]["model"] == "dsh"
    assert r_hybrid_skip["quota_fallback"]["model"] == "dsh/deepseek-v4-pro"


def test_old_default_config_and_explicit_saved_overrides(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from baton.config import detect_local_adapters
    from baton.pool import GlobalComputePool

    kwargs, pool_path = _setup_mocked_cli_env(
        tmp_path,
        monkeypatch,
        installed={"agy", "codex", "claude", "dsh", "dsh_flash"},
    )

    # 1. Old generated config with default dsh/dsh_pro (no *_override flags).
    old_cfg_path = tmp_path / "old_config.yaml"
    old_cfg_path.write_text(
        "\n".join(
            [
                "routing_strategy: smart_hybrid",
                "default_leaf_model: dsh",
                "heavy_task_model: dsh_pro",
                "codex_enabled: true",
                "antigravity_enabled: true",
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    old_loaded = load_global_config(old_cfg_path)
    assert old_loaded.default_leaf_model_override is False
    assert old_loaded.heavy_task_model_override is False
    r_old = detect_local_adapters(old_loaded, **kwargs)["recommended_routing"]
    assert r_old["heavy"]["model"] == "antigravity"
    assert r_old["leaf"]["model"] == "dsh"
    assert r_old["bulk"]["model"] == "dsh"
    assert r_old["quota_fallback"]["model"] == "codex"

    # 2. Old generated config with non-default explicit override (heavy=codex) is preserved.
    old_override_path = tmp_path / "old_override.yaml"
    old_override_path.write_text(
        "\n".join(
            [
                "routing_strategy: smart_hybrid",
                "default_leaf_model: dsh",
                "heavy_task_model: codex",
                "codex_enabled: true",
                "antigravity_enabled: true",
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    old_override = load_global_config(old_override_path)
    assert old_override.heavy_task_model_override is True
    assert old_override.default_leaf_model_override is False
    r_old_ov = detect_local_adapters(old_override, **kwargs)["recommended_routing"]
    assert r_old_ov["heavy"]["model"] == "codex"
    assert r_old_ov["quota_fallback"]["model"] == "antigravity"

    # 3. Explicit override to legacy default names survives save/load roundtrip.
    explicit_cfg = GlobalConfig(
        routing_strategy="subscription_first",
        heavy_task_model="dsh_pro",
        default_leaf_model="dsh",
        codex_enabled=True,
    )
    saved_path = tmp_path / "explicit.yaml"
    save_global_config(explicit_cfg, saved_path)
    reloaded = load_global_config(saved_path)
    r_exp = detect_local_adapters(reloaded, **kwargs)["recommended_routing"]
    assert r_exp["heavy"]["model"] == "dsh/deepseek-v4-pro"
    assert r_exp["leaf"]["model"] == "dsh"
    assert r_exp["quota_fallback"]["model"] == "antigravity"

    # 4. If the explicitly overridden model enters cooldown, routing skips it cleanly.
    GlobalComputePool(pool_path).record_failure(
        ModelKind.DSH_PRO,
        "QUOTA_COOLDOWN",
        stdout="429 rate limit; try again in 30 minutes",
    )
    r_cool = detect_local_adapters(reloaded, **kwargs)["recommended_routing"]
    assert r_cool["heavy"]["model"] == "antigravity"
    assert r_cool["quota_fallback"]["model"] == "codex"


def test_preserve_flagship_keeps_dsh_defaults_and_distinct_fallback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from baton.config import detect_local_adapters

    # With dsh + dsh_pro + subscriptions all ready, preserve_flagship keeps dsh_pro/dsh
    # and never recommends dsh_pro as both heavy and quota_fallback.
    kwargs, _ = _setup_mocked_cli_env(
        tmp_path,
        monkeypatch,
        installed={"agy", "codex", "claude", "dsh", "dsh_flash"},
    )
    cfg = GlobalConfig(routing_strategy="preserve_flagship", codex_enabled=True)
    r = detect_local_adapters(cfg, **kwargs)["recommended_routing"]
    assert r["heavy"]["model"] == "dsh/deepseek-v4-pro"
    assert r["leaf"]["model"] == "dsh"
    assert r["standard"]["model"] == "dsh"
    assert r["bulk"]["model"] == "dsh"
    assert r["quota_fallback"]["model"] == "dsh"
    assert r["quota_fallback"]["model"] != r["heavy"]["model"]

    # When dsh flash profiles are absent (only dsh_pro + codex ready), fallback uses codex.
    sub_tmp = tmp_path / "only_pro_and_codex"
    sub_tmp.mkdir()
    kwargs_no_flash, _ = _setup_mocked_cli_env(
        sub_tmp,
        monkeypatch,
        installed={"codex", "dsh"},
    )
    r_no_flash = detect_local_adapters(cfg, **kwargs_no_flash)["recommended_routing"]
    assert r_no_flash["heavy"]["model"] == "dsh/deepseek-v4-pro"
    assert r_no_flash["quota_fallback"]["model"] == "codex"
    assert r_no_flash["quota_fallback"]["model"] != r_no_flash["heavy"]["model"]


def test_subscription_first_uses_catalog_billing_before_payg(tmp_path, monkeypatch):
    from baton.config import detect_local_adapters

    kwargs, _ = _setup_mocked_cli_env(
        tmp_path, monkeypatch, installed={"kimi", "dsh", "dsh_flash"}
    )
    cfg = GlobalConfig(routing_strategy="subscription_first")
    routing = detect_local_adapters(cfg, **kwargs)["recommended_routing"]
    assert routing["heavy"]["model"] == routing["leaf"]["model"] == "kimi"
