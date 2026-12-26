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
    from baton.config import detect_local_adapters
    from baton.models import EffortLevel, NodeRole, WriteMode
    from baton.resilience import select_handoff_candidate

    monkeypatch.setenv("BATON_POOL_STATE_PATH", str(tmp_path / "pool_state.json"))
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

