from __future__ import annotations

from datetime import datetime

import pytest

from agenttree.catalog import (
    BUILTIN_PROFILES,
    CANONICAL_THINKING_TIERS,
    ComputeProfile,
    default_profile_for_provider,
    format_pool_table,
    list_installed_profiles,
    resolve_profile,
    to_thinking_tier,
    translate_effort,
)
from agenttree.models import EffortLevel, ModelKind


def _profile(profile_id: str) -> ComputeProfile:
    profile = resolve_profile(profile_id, BUILTIN_PROFILES)
    assert profile is not None, profile_id
    return profile


# ---------------------------------------------------------------------------
# Catalog contents
# ---------------------------------------------------------------------------


def test_builtin_catalog_has_expected_profiles() -> None:
    ids = [p.profile_id for p in BUILTIN_PROFILES]
    assert ids == [
        "dsh/deepseek-v4-pro",
        "dsh/deepseek-v4.1-flash",
        "codex/gpt-6.3-astra",
        "codex/gpt-6.2-sol",
        "claude/claude-opus",
        "gemini/gemini-cli",
        "kimi/kimi-code",
        "qwen/qwen-code",
        "agy/gemini-4-neon",
        "agy/gemini-4-carbon",
        "agy/claude-opus-5.5",
        "agy/claude-sonnet-5.5",
        "agy/gemini-helium",
        "agy/gemini-4-hydrogen",
    ]
    assert CANONICAL_THINKING_TIERS == ("fast", "balanced", "deep", "extreme")


def test_profile_display_name_and_native_efforts_label() -> None:
    pro = _profile("dsh/deepseek-v4-pro")
    assert pro.display_name == "dsh / DeepSeek-V4-Pro"
    assert pro.native_efforts_label == "low / high / max"

    gemini = _profile("gemini/gemini-cli")
    assert gemini.display_name == "gemini / Gemini-CLI"
    assert gemini.native_efforts_label == "fixed (no effort flag)"
    assert gemini.supported_efforts == ()
    assert gemini.default_effort is None
    assert gemini.effort_map == {
        "fast": None,
        "balanced": None,
        "deep": None,
        "extreme": None,
    }


def test_codex_sol_provider_model_arg() -> None:
    sol = _profile("codex/gpt-6.2-sol")
    assert sol.provider is ModelKind.CODEX
    assert sol.provider_model_arg == "gpt-6.2-sol"
    assert sol.tier == 2
    assert sol.default_effort is EffortLevel.MEDIUM
    assert _profile("codex/gpt-6.3-astra").provider_model_arg is None


def test_compute_profile_forbids_extra_fields() -> None:
    with pytest.raises(Exception):
        ComputeProfile(
            profile_id="x/y",
            harness="x",
            model_name="Y",
            provider=ModelKind.MOCK,
            tier=2,
            effort_map={"fast": None, "balanced": None, "deep": None, "extreme": None},
            unknown_field=True,
        )


def test_compute_profile_requires_full_effort_map() -> None:
    with pytest.raises(Exception):
        ComputeProfile(
            profile_id="x/y",
            harness="x",
            model_name="Y",
            provider=ModelKind.MOCK,
            tier=2,
            effort_map={"fast": None, "balanced": None, "deep": None},
        )


def test_compute_profile_rejects_effort_outside_supported() -> None:
    with pytest.raises(Exception):
        ComputeProfile(
            profile_id="x/y",
            harness="x",
            model_name="Y",
            provider=ModelKind.MOCK,
            tier=2,
            supported_efforts=(EffortLevel.LOW,),
            effort_map={
                "fast": EffortLevel.LOW,
                "balanced": EffortLevel.LOW,
                "deep": EffortLevel.HIGH,
                "extreme": EffortLevel.LOW,
            },
        )


def test_default_profile_for_provider() -> None:
    assert default_profile_for_provider(ModelKind.DSH_PRO).profile_id == "dsh/deepseek-v4-pro"
    assert default_profile_for_provider(ModelKind.DSH).profile_id == "dsh/deepseek-v4.1-flash"
    assert default_profile_for_provider(ModelKind.CODEX).profile_id == "codex/gpt-6.3-astra"
    assert default_profile_for_provider(ModelKind.CLAUDE).profile_id == "claude/claude-opus"
    assert default_profile_for_provider(ModelKind.GEMINI).profile_id == "gemini/gemini-cli"
    assert default_profile_for_provider(ModelKind.KIMI).profile_id == "kimi/kimi-code"
    assert default_profile_for_provider(ModelKind.QWEN).profile_id == "qwen/qwen-code"
    assert default_profile_for_provider(ModelKind.MOCK) is None
    assert default_profile_for_provider(ModelKind.HUMAN) is None


# ---------------------------------------------------------------------------
# list_installed_profiles
# ---------------------------------------------------------------------------


def test_list_installed_strict_provider_filter() -> None:
    installed = list_installed_profiles(
        [ModelKind.DSH_PRO, ModelKind.DSH, ModelKind.CODEX]
    )
    ids = [p.profile_id for p in installed]
    assert ids == [
        "dsh/deepseek-v4-pro",
        "codex/gpt-6.3-astra",
        "dsh/deepseek-v4.1-flash",
        "codex/gpt-6.2-sol",
    ]
    assert len(installed) == 4
    # Both Codex models are present
    codex_ids = {p.profile_id for p in installed if p.provider is ModelKind.CODEX}
    assert codex_ids == {"codex/gpt-6.3-astra", "codex/gpt-6.2-sol"}
    # Uninstalled providers are excluded
    providers = {p.provider for p in installed}
    assert ModelKind.CLAUDE not in providers
    assert ModelKind.GEMINI not in providers
    assert ModelKind.KIMI not in providers
    assert ModelKind.QWEN not in providers


def test_list_installed_accepts_strings_and_excludes_mock_by_default() -> None:
    installed = list_installed_profiles(["dsh", "gemini", "mock"])
    # mock has no builtin profile; Tier 1 gemini sorts before Tier 2 dsh flash
    assert [p.profile_id for p in installed] == [
        "gemini/gemini-cli",
        "dsh/deepseek-v4.1-flash",
    ]


def test_list_installed_empty_when_nothing_available() -> None:
    assert list_installed_profiles([]) == []
    assert list_installed_profiles([ModelKind.MOCK]) == []


def test_list_installed_orders_by_tier_then_profile_index() -> None:
    all_providers = [
        ModelKind.DSH_PRO,
        ModelKind.DSH,
        ModelKind.CODEX,
        ModelKind.CLAUDE,
        ModelKind.GEMINI,
        ModelKind.KIMI,
        ModelKind.QWEN,
    ]
    installed = list_installed_profiles(all_providers)
    tiers = [p.tier for p in installed]
    assert tiers == sorted(tiers)
    # Within tier 1, profile order follows BUILTIN_PROFILES
    tier1 = [p.profile_id for p in installed if p.tier == 1]
    assert tier1 == [
        "dsh/deepseek-v4-pro",
        "codex/gpt-6.3-astra",
        "claude/claude-opus",
        "gemini/gemini-cli",
    ]
    tier2 = [p.profile_id for p in installed if p.tier == 2]
    assert tier2 == [
        "dsh/deepseek-v4.1-flash",
        "codex/gpt-6.2-sol",
        "kimi/kimi-code",
        "qwen/qwen-code",
    ]


def test_list_installed_appends_custom_providers() -> None:
    class Spec:
        tier = 2

    custom = list_installed_profiles(
        [ModelKind.DSH],
        custom_providers={"local-llm": Spec()},
    )
    assert any(p.profile_id == "local-llm/local-llm" for p in custom)
    assert custom[-1].tier == 2
    assert custom[-1].supported_efforts == ()


# ---------------------------------------------------------------------------
# resolve_profile
# ---------------------------------------------------------------------------


def test_resolve_profile_by_index() -> None:
    assert resolve_profile("1").profile_id == "dsh/deepseek-v4-pro"
    assert resolve_profile("#2").profile_id == "dsh/deepseek-v4.1-flash"
    assert resolve_profile(" 4 ").profile_id == "codex/gpt-6.2-sol"
    assert resolve_profile("0") is None
    assert resolve_profile("99") is None


def test_resolve_profile_by_id_and_display_variants() -> None:
    assert resolve_profile("dsh/deepseek-v4-pro").profile_id == "dsh/deepseek-v4-pro"
    assert resolve_profile("dsh / deepseek-v4-pro").profile_id == "dsh/deepseek-v4-pro"
    assert (
        resolve_profile("dsh / DeepSeek-V4.1-Flash").profile_id
        == "dsh/deepseek-v4.1-flash"
    )
    assert resolve_profile("DeepSeek-V4-Pro").profile_id == "dsh/deepseek-v4-pro"
    assert resolve_profile("GPT-6.3-Astra").profile_id == "codex/gpt-6.3-astra"


def test_resolve_profile_case_insensitive_and_aliases() -> None:
    cases = {
        "dsh_pro": "dsh/deepseek-v4-pro",
        "DSH_PRO": "dsh/deepseek-v4-pro",
        "v4-pro": "dsh/deepseek-v4-pro",
        "v4pro": "dsh/deepseek-v4-pro",
        "dsh": "dsh/deepseek-v4.1-flash",
        "flash": "dsh/deepseek-v4.1-flash",
        "codex": "codex/gpt-6.3-astra",
        "astra": "codex/gpt-6.3-astra",
        "sol": "codex/gpt-6.2-sol",
        "gpt-6.2-sol": "codex/gpt-6.2-sol",
        "claude": "claude/claude-opus",
        "opus": "claude/claude-opus",
        "gemini": "gemini/gemini-cli",
        "kimi": "kimi/kimi-code",
        "qwen": "qwen/qwen-code",
    }
    for spec, expected in cases.items():
        resolved = resolve_profile(spec)
        assert resolved is not None, spec
        assert resolved.profile_id == expected, spec


def test_resolve_profile_unknown_and_custom_list() -> None:
    assert resolve_profile("nope") is None
    assert resolve_profile("") is None
    subset = list_installed_profiles([ModelKind.CODEX])
    assert resolve_profile("1", subset).profile_id == "codex/gpt-6.3-astra"
    assert resolve_profile("#2", subset).profile_id == "codex/gpt-6.2-sol"
    assert resolve_profile("2", subset).profile_id == "codex/gpt-6.2-sol"
    assert resolve_profile("dsh", subset) is None


# ---------------------------------------------------------------------------
# to_thinking_tier
# ---------------------------------------------------------------------------


def test_to_thinking_tier_basic_mapping() -> None:
    assert to_thinking_tier(None) == "balanced"
    assert to_thinking_tier(EffortLevel.LOW) == "fast"
    assert to_thinking_tier(EffortLevel.MEDIUM) == "balanced"
    assert to_thinking_tier(EffortLevel.HIGH) == "deep"
    assert to_thinking_tier(EffortLevel.XHIGH) == "extreme"
    assert to_thinking_tier(EffortLevel.MAX) == "extreme"
    assert to_thinking_tier("low") == "fast"
    assert to_thinking_tier("HIGH") == "deep"
    assert to_thinking_tier("fast") == "fast"
    assert to_thinking_tier("balanced") == "balanced"
    assert to_thinking_tier("deep") == "deep"
    assert to_thinking_tier("extreme") == "extreme"


def test_to_thinking_tier_auto_fallback_clamps_extreme_to_deep() -> None:
    assert to_thinking_tier("xhigh", for_auto_fallback=True) == "deep"
    assert to_thinking_tier("max", for_auto_fallback=True) == "deep"
    assert to_thinking_tier(EffortLevel.XHIGH, for_auto_fallback=True) == "deep"
    assert to_thinking_tier(EffortLevel.MAX, for_auto_fallback=True) == "deep"
    assert to_thinking_tier("extreme", for_auto_fallback=True) == "deep"
    # Non-extreme tiers are unchanged
    assert to_thinking_tier("fast", for_auto_fallback=True) == "fast"
    assert to_thinking_tier("high", for_auto_fallback=True) == "deep"
    assert to_thinking_tier("deep", for_auto_fallback=True) == "deep"


def test_to_thinking_tier_cross_vendor_failover_example() -> None:
    # codex:xhigh fails over to dsh/deepseek-v4-pro -> must translate to high, NOT max
    tier = to_thinking_tier("xhigh", for_auto_fallback=True)
    assert tier == "deep"
    effort, error = translate_effort(_profile("dsh/deepseek-v4-pro"), tier)
    assert error is None
    assert effort is EffortLevel.HIGH


def test_to_thinking_tier_unknown_falls_back_to_balanced() -> None:
    assert to_thinking_tier("bogus") == "balanced"
    assert to_thinking_tier("") == "balanced"


# ---------------------------------------------------------------------------
# translate_effort
# ---------------------------------------------------------------------------


def test_translate_effort_none_uses_default() -> None:
    assert translate_effort(_profile("dsh/deepseek-v4-pro"), None) == (
        EffortLevel.HIGH,
        None,
    )
    assert translate_effort(_profile("dsh/deepseek-v4.1-flash"), None) == (
        EffortLevel.LOW,
        None,
    )
    assert translate_effort(_profile("codex/gpt-6.3-astra"), None) == (
        EffortLevel.HIGH,
        None,
    )
    assert translate_effort(_profile("codex/gpt-6.2-sol"), None) == (
        EffortLevel.MEDIUM,
        None,
    )
    assert translate_effort(_profile("gemini/gemini-cli"), None) == (None, None)


@pytest.mark.parametrize(
    "profile_id, expected",
    [
        (
            "dsh/deepseek-v4-pro",
            {
                "fast": EffortLevel.LOW,
                "balanced": EffortLevel.LOW,
                "deep": EffortLevel.HIGH,
                "extreme": EffortLevel.MAX,
            },
        ),
        (
            "dsh/deepseek-v4.1-flash",
            {
                "fast": EffortLevel.LOW,
                "balanced": EffortLevel.LOW,
                "deep": EffortLevel.HIGH,
                "extreme": EffortLevel.MAX,
            },
        ),
        (
            "codex/gpt-6.3-astra",
            {
                "fast": EffortLevel.LOW,
                "balanced": EffortLevel.MEDIUM,
                "deep": EffortLevel.HIGH,
                "extreme": EffortLevel.XHIGH,
            },
        ),
        (
            "codex/gpt-6.2-sol",
            {
                "fast": EffortLevel.LOW,
                "balanced": EffortLevel.MEDIUM,
                "deep": EffortLevel.HIGH,
                "extreme": EffortLevel.XHIGH,
            },
        ),
        (
            "claude/claude-opus",
            {
                "fast": EffortLevel.LOW,
                "balanced": EffortLevel.MEDIUM,
                "deep": EffortLevel.HIGH,
                "extreme": EffortLevel.MAX,
            },
        ),
    ],
)
def test_translate_effort_canonical_tiers(
    profile_id: str, expected: dict[str, EffortLevel]
) -> None:
    profile = _profile(profile_id)
    for tier in CANONICAL_THINKING_TIERS:
        effort, error = translate_effort(profile, tier)
        assert error is None, (profile_id, tier, error)
        assert effort is expected[tier], (profile_id, tier)


@pytest.mark.parametrize("profile_id", ["gemini/gemini-cli", "kimi/kimi-code", "qwen/qwen-code"])
def test_translate_effort_fixed_cli_canonical_tiers_never_error(profile_id: str) -> None:
    profile = _profile(profile_id)
    for tier in CANONICAL_THINKING_TIERS:
        effort, error = translate_effort(profile, tier)
        assert error is None, (profile_id, tier, error)
        assert effort is None
    # Case-insensitive and plain string forms also work
    assert translate_effort(profile, "DEEP") == (None, None)
    assert translate_effort(profile, " Extreme ") == (None, None)


def test_translate_effort_accepts_valid_native_efforts() -> None:
    pro = _profile("dsh/deepseek-v4-pro")
    assert translate_effort(pro, "low") == (EffortLevel.LOW, None)
    assert translate_effort(pro, "high") == (EffortLevel.HIGH, None)
    assert translate_effort(pro, "max") == (EffortLevel.MAX, None)
    assert translate_effort(pro, EffortLevel.HIGH) == (EffortLevel.HIGH, None)
    assert translate_effort(pro, "HIGH") == (EffortLevel.HIGH, None)

    codex = _profile("codex/gpt-6.3-astra")
    assert translate_effort(codex, "xhigh") == (EffortLevel.XHIGH, None)
    assert translate_effort(codex, "medium") == (EffortLevel.MEDIUM, None)

    claude = _profile("claude/claude-opus")
    assert translate_effort(claude, "max") == (EffortLevel.MAX, None)


def test_translate_effort_rejects_unsupported_native_effort_with_helpful_error() -> None:
    pro = _profile("dsh/deepseek-v4-pro")
    effort, error = translate_effort(pro, "medium")
    assert effort is None
    assert error is not None
    assert "medium" in error
    assert "dsh/deepseek-v4-pro" in error
    assert "low" in error and "high" in error and "max" in error
    assert "fast" in error and "balanced" in error and "deep" in error and "extreme" in error

    # xhigh is a Codex native effort, not a DSH one
    effort, error = translate_effort(pro, "xhigh")
    assert effort is None
    assert error is not None
    assert "xhigh" in error
    assert "valid native efforts" in error


def test_translate_effort_rejects_native_flag_for_fixed_cli() -> None:
    gemini = _profile("gemini/gemini-cli")
    for raw in ("low", "medium", "high", "xhigh", "max"):
        effort, error = translate_effort(gemini, raw)
        assert effort is None, raw
        assert error is not None, raw
        assert "gemini/gemini-cli does not support native effort flags" in error
        assert "use canonical tier or omit effort" in error


def test_translate_effort_rejects_invalid_effort_string() -> None:
    codex = _profile("codex/gpt-6.3-astra")
    effort, error = translate_effort(codex, "turbo")
    assert effort is None
    assert error is not None
    assert "Invalid effort" in error
    assert "turbo" in error
    assert "fast" in error and "balanced" in error and "deep" in error and "extreme" in error
    assert "low" in error and "medium" in error and "high" in error and "xhigh" in error


# ---------------------------------------------------------------------------
# format_pool_table
# ---------------------------------------------------------------------------


def test_format_pool_table_renders_rows_statuses_and_active_marker() -> None:
    profiles = list_installed_profiles(
        [ModelKind.DSH_PRO, ModelKind.DSH, ModelKind.CODEX, ModelKind.GEMINI]
    )
    reset_epoch = 1_700_000_123.0
    reset_label = datetime.fromtimestamp(reset_epoch).strftime("%H:%M")

    pool_status = {
        "models": {
            "dsh": {"state": "COOLDOWN", "cooldown_until": reset_epoch},
            "codex": {"state": "HALF_OPEN"},
            "gemini": {"state": "HEALTHY"},
        },
        "cooldown": ["dsh"],
        "half_open": ["codex"],
        "healthy": ["dsh_pro", "gemini"],
        "earliest_reset_at": reset_epoch,
    }

    table = format_pool_table(
        profiles,
        pool_status,
        active_profile_id="dsh/deepseek-v4-pro",
        active_effort=EffortLevel.HIGH,
        disabled_providers=("codex",),
    )

    lines = table.splitlines()
    assert len(lines) == len(profiles) + 4
    # Header columns present
    assert "#" in lines[1]
    assert "Harness / Model" in lines[1]
    assert "Tier" in lines[1]
    assert "Native Efforts" in lines[1]
    assert "Status" in lines[1]

    row_lines = lines[3:-1]
    # Numbered 1..N
    assert row_lines[0].strip().startswith("| 1")
    assert f"| {len(profiles)} " in row_lines[-1]

    # Active commander marker with effort
    assert "<- active (high)" in row_lines[0]
    assert "dsh / DeepSeek-V4-Pro" in row_lines[0]
    assert "low / high / max" in row_lines[0]

    # DSH flash row shows cooldown with HH:MM reset
    dsh_flash_row = next(r for r in row_lines if "DeepSeek-V4.1-Flash" in r)
    assert f"COOLDOWN (reset {reset_label})" in dsh_flash_row

    # Codex is disabled and overrides pool health
    codex_rows = [r for r in row_lines if "codex /" in r]
    assert len(codex_rows) == 2
    for row in codex_rows:
        assert "DISABLED" in row
        assert "HALF_OPEN" not in row

    # Gemini fixed-effort CLI renders fixed label and healthy state
    gemini_row = next(r for r in row_lines if "gemini / Gemini-CLI" in r)
    assert "fixed (no effort flag)" in gemini_row
    assert "HEALTHY" in gemini_row


def test_format_pool_table_half_open_and_no_status() -> None:
    profiles = list_installed_profiles([ModelKind.CODEX, ModelKind.DSH_PRO])
    pool_status = {
        "cooldown": [],
        "half_open": ["codex"],
        "healthy": ["dsh_pro"],
    }
    table = format_pool_table(
        profiles,
        pool_status,
        active_profile_id="codex/gpt-6.3-astra",
        active_effort=EffortLevel.HIGH,
    )
    astra_row = next(r for r in table.splitlines() if "GPT-6.3-Astra" in r)
    assert "HALF_OPEN" in astra_row
    assert "<- active (high)" in astra_row
    pro_row = next(r for r in table.splitlines() if "DeepSeek-V4-Pro" in r)
    assert "HEALTHY" in pro_row
    assert "<- active" not in pro_row

    # No pool status -> all healthy, table still renders
    plain = format_pool_table(profiles)
    assert plain.count("HEALTHY") == len(profiles)


def test_format_pool_table_disabled_and_active_without_effort() -> None:
    profiles = list_installed_profiles(
        [ModelKind.DSH_PRO, ModelKind.DSH], 
    )
    table = format_pool_table(
        profiles,
        None,
        active_profile_id="dsh/deepseek-v4.1-flash",
        disabled_providers=[ModelKind.DSH_PRO],
    )
    pro_row = next(r for r in table.splitlines() if "DeepSeek-V4-Pro" in r)
    assert "DISABLED" in pro_row
    flash_row = next(r for r in table.splitlines() if "DeepSeek-V4.1-Flash" in r)
    assert "HEALTHY" in flash_row
    assert "<- active" in flash_row
    assert "(" not in flash_row.split("<- active")[1]


def test_format_pool_table_empty_profiles() -> None:
    table = format_pool_table([])
    assert "Harness / Model" in table
    assert "Status" in table
    assert table.count("\n") == 3
