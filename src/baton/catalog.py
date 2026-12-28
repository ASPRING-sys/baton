"""Unified Harness/Model Catalog & 4-Tier Canonical Thinking Translator (v0.12).

Separates the *canonical* thinking tiers a user thinks in (fast / balanced /
deep / extreme) from the *native* effort flags a particular harness/model
accepts (e.g. DSH has low/high/max, Codex has low/medium/high/xhigh, Gemini and
other fixed-effort CLIs expose no effort flag at all).
"""

from __future__ import annotations

import re
from datetime import datetime
from typing import Any, Collection, Literal, Mapping, Sequence

from pydantic import BaseModel, ConfigDict, Field, model_validator

from baton.models import EffortLevel, ModelKind

ThinkingTier = Literal["fast", "balanced", "deep", "extreme"]
CANONICAL_THINKING_TIERS: tuple[ThinkingTier, ...] = (
    "fast",
    "balanced",
    "deep",
    "extreme",
)
Modality = Literal["code", "image", "video", "audio"]
VALID_MODALITIES: tuple[Modality, ...] = ("code", "image", "video", "audio")
BillingMode = Literal["subscription", "payg"]

_LOW = EffortLevel.LOW
_MEDIUM = EffortLevel.MEDIUM
_HIGH = EffortLevel.HIGH
_XHIGH = EffortLevel.XHIGH
_MAX = EffortLevel.MAX

_FIXED_EFFORT_MAP: dict[ThinkingTier, EffortLevel | None] = {
    "fast": None,
    "balanced": None,
    "deep": None,
    "extreme": None,
}


class ComputeProfile(BaseModel):
    """A single addressable harness/model compute target in the catalog."""

    model_config = ConfigDict(extra="forbid")

    profile_id: str = Field(min_length=1)
    harness: str = Field(min_length=1)
    model_name: str = Field(min_length=1)
    provider: ModelKind
    provider_model_arg: str | None = None
    tier: Literal[1, 2, 3]
    modality: Modality = "code"
    billing: BillingMode = "subscription"
    supported_efforts: tuple[EffortLevel, ...] = ()
    effort_map: dict[ThinkingTier, EffortLevel | None]
    default_effort: EffortLevel | None = None
    aliases: tuple[str, ...] = ()

    @model_validator(mode="after")
    def _validate_effort_contract(self) -> ComputeProfile:
        missing = [t for t in CANONICAL_THINKING_TIERS if t not in self.effort_map]
        if missing:
            raise ValueError(
                f"effort_map for {self.profile_id!r} must define all canonical tiers; "
                f"missing: {missing}"
            )
        for tier in CANONICAL_THINKING_TIERS:
            effort = self.effort_map[tier]
            if effort is not None and effort not in self.supported_efforts:
                raise ValueError(
                    f"effort_map[{tier!r}]={effort.value!r} is not in supported_efforts "
                    f"{[e.value for e in self.supported_efforts]} for {self.profile_id!r}"
                )
        if self.default_effort is not None and self.default_effort not in self.supported_efforts:
            raise ValueError(
                f"default_effort={self.default_effort.value!r} is not in supported_efforts "
                f"for {self.profile_id!r}"
            )
        return self

    @property
    def target(self) -> ModelKind:
        """Primary targets retain their short persistent key. Variants keep the full ID."""
        primary = next((p for p in BUILTIN_PROFILES if p.provider == self.provider), None)
        if primary and primary.profile_id != self.profile_id:
            return ModelKind(self.profile_id)
        return self.provider

    @property
    def display_name(self) -> str:
        return f"{self.harness} / {self.model_name}"

    @property
    def native_efforts_label(self) -> str:
        if self.supported_efforts:
            return " / ".join(e.value for e in self.supported_efforts)
        return "fixed (no effort flag)"


BUILTIN_PROFILES: tuple[ComputeProfile, ...] = (
    ComputeProfile(
        profile_id="dsh/deepseek-v4-pro",
        harness="dsh",
        model_name="DeepSeek-V4-Pro",
        provider=ModelKind.DEEPSEEK_V4_PRO,
        provider_model_arg="deepseek-v4-pro",
        tier=1,
        billing="payg",
        supported_efforts=(_LOW, _HIGH, _MAX),
        effort_map={"fast": _LOW, "balanced": _LOW, "deep": _HIGH, "extreme": _MAX},
        default_effort=_HIGH,
        aliases=("dsh_pro", "v4-pro", "v4pro"),
    ),
    ComputeProfile(
        profile_id="dsh/deepseek-v4.1-flash",
        harness="dsh",
        model_name="DeepSeek-V4.1-Flash",
        provider=ModelKind.DSH,
        tier=2,
        billing="payg",
        supported_efforts=(_LOW, _HIGH, _MAX),
        effort_map={"fast": _LOW, "balanced": _LOW, "deep": _HIGH, "extreme": _MAX},
        default_effort=_LOW,
        aliases=("dsh", "v4.1-flash", "flash"),
    ),
    ComputeProfile(
        profile_id="codex/gpt-6.3-astra",
        harness="codex",
        model_name="GPT-6.3-Astra",
        provider=ModelKind.CODEX,
        tier=1,
        supported_efforts=(_LOW, _MEDIUM, _HIGH, _XHIGH),
        effort_map={"fast": _LOW, "balanced": _MEDIUM, "deep": _HIGH, "extreme": _XHIGH},
        default_effort=_HIGH,
        aliases=("codex", "gpt-6.3-astra", "astra"),
    ),
    ComputeProfile(
        profile_id="codex/gpt-6.2-sol",
        harness="codex",
        model_name="GPT-6.2-Sol",
        provider=ModelKind.CODEX,
        provider_model_arg="gpt-6.2-sol",
        tier=2,
        supported_efforts=(_LOW, _MEDIUM, _HIGH, _XHIGH),
        effort_map={"fast": _LOW, "balanced": _MEDIUM, "deep": _HIGH, "extreme": _XHIGH},
        default_effort=_MEDIUM,
        aliases=("gpt-6.2-sol", "sol"),
    ),
    ComputeProfile(
        profile_id="claude/claude-opus",
        harness="claude",
        model_name="Claude-Opus",
        provider=ModelKind.CLAUDE,
        tier=1,
        supported_efforts=(_LOW, _MEDIUM, _HIGH, _MAX),
        effort_map={"fast": _LOW, "balanced": _MEDIUM, "deep": _HIGH, "extreme": _MAX},
        default_effort=_HIGH,
        aliases=("claude", "opus"),
    ),
    ComputeProfile(
        profile_id="gemini/gemini-cli",
        harness="gemini",
        model_name="Gemini-CLI",
        provider=ModelKind.GEMINI,
        tier=1,
        billing="payg",
        supported_efforts=(),
        effort_map=dict(_FIXED_EFFORT_MAP),
        default_effort=None,
        aliases=("gemini",),
    ),
    ComputeProfile(
        profile_id="kimi/kimi-code",
        harness="kimi",
        model_name="Kimi-Code",
        provider=ModelKind.KIMI,
        tier=2,
        supported_efforts=(),
        effort_map=dict(_FIXED_EFFORT_MAP),
        default_effort=None,
        aliases=("kimi",),
    ),
    ComputeProfile(
        profile_id="qwen/qwen-code",
        harness="qwen",
        model_name="Qwen-Code",
        provider=ModelKind.QWEN,
        tier=2,
        supported_efforts=(),
        effort_map=dict(_FIXED_EFFORT_MAP),
        default_effort=None,
        aliases=("qwen",),
    ),
    ComputeProfile(
        profile_id="agy/gemini-4-neon",
        harness="agy",
        model_name="Gemini-4-Neon",
        provider=ModelKind.ANTIGRAVITY,
        provider_model_arg="gemini-4-neon",
        tier=1,
        supported_efforts=(_LOW, _MEDIUM, _HIGH, _XHIGH),
        effort_map={"fast": _LOW, "balanced": _MEDIUM, "deep": _HIGH, "extreme": _XHIGH},
        default_effort=_HIGH,
        aliases=("agy", "antigravity", "neon", "gemini-neon", "gemini-4-neon"),
    ),
    ComputeProfile(
        profile_id="agy/gemini-4-carbon",
        harness="agy",
        model_name="Gemini-4-Carbon",
        provider=ModelKind.ANTIGRAVITY,
        provider_model_arg="gemini-4-carbon",
        tier=1,
        supported_efforts=(_LOW, _MEDIUM, _HIGH),
        effort_map={"fast": _LOW, "balanced": _MEDIUM, "deep": _HIGH, "extreme": _HIGH},
        default_effort=_HIGH,
        aliases=("carbon", "gemini-carbon", "gemini-4-carbon"),
    ),
    ComputeProfile(
        profile_id="agy/claude-opus-5.5",
        harness="agy",
        model_name="Claude-Opus-5.5",
        provider=ModelKind.ANTIGRAVITY,
        provider_model_arg="claude-opus-5-5",
        tier=1,
        supported_efforts=(_LOW, _MEDIUM, _HIGH),
        effort_map={"fast": _LOW, "balanced": _MEDIUM, "deep": _HIGH, "extreme": _HIGH},
        default_effort=_HIGH,
        aliases=("opus-5.5", "agy-opus", "claude-opus-5.5"),
    ),
    ComputeProfile(
        profile_id="agy/claude-sonnet-5.5",
        harness="agy",
        model_name="Claude-Sonnet-5.5",
        provider=ModelKind.ANTIGRAVITY,
        provider_model_arg="claude-sonnet-5-5",
        tier=2,
        supported_efforts=(_LOW, _MEDIUM, _HIGH),
        effort_map={"fast": _LOW, "balanced": _MEDIUM, "deep": _HIGH, "extreme": _HIGH},
        default_effort=_MEDIUM,
        aliases=("sonnet-5.5", "agy-sonnet", "claude-sonnet-5.5"),
    ),
    ComputeProfile(
        profile_id="agy/gemini-helium",
        harness="agy",
        model_name="Gemini-Helium",
        provider=ModelKind.ANTIGRAVITY,
        provider_model_arg="gemini-helium",
        tier=2,
        supported_efforts=(_LOW, _MEDIUM, _HIGH, _XHIGH),
        effort_map={"fast": _LOW, "balanced": _MEDIUM, "deep": _HIGH, "extreme": _XHIGH},
        default_effort=_MEDIUM,
        aliases=("helium", "gemini-helium"),
    ),
    ComputeProfile(
        profile_id="agy/gemini-4-hydrogen",
        harness="agy",
        model_name="Gemini-4-Hydrogen",
        provider=ModelKind.ANTIGRAVITY,
        provider_model_arg="gemini-4-hydrogen",
        tier=3,
        supported_efforts=(_LOW, _MEDIUM, _HIGH, _XHIGH),
        effort_map={"fast": _LOW, "balanced": _MEDIUM, "deep": _HIGH, "extreme": _XHIGH},
        default_effort=_LOW,
        aliases=("hydrogen", "gemini-hydrogen", "gemini-4-hydrogen"),
    ),
)

BUILTIN_MEDIA_PROFILES: tuple[ComputeProfile, ...] = (
    ComputeProfile(
        profile_id="agy/nano-banana",
        harness="agy",
        model_name="Nano-Banana (Image)",
        provider=ModelKind.ANTIGRAVITY,
        provider_model_arg="nano-banana",
        tier=1,
        modality="image",
        supported_efforts=(),
        effort_map=dict(_FIXED_EFFORT_MAP),
        default_effort=None,
        aliases=("nano-banana", "agy-image", "image"),
    ),
)

def default_profile_for_provider(provider: ModelKind) -> ComputeProfile | None:
    for profile in BUILTIN_PROFILES:
        if profile.provider == provider or profile.profile_id == provider.value:
            return profile
    if "/" in provider.value:
        return resolve_profile(provider.value)
    return None


def _coerce_available_models(
    available_models: Sequence[ModelKind | str],
) -> set[str]:
    values: set[str] = set()
    for item in available_models:
        if isinstance(item, ModelKind):
            values.add(item.value.casefold())
        else:
            key = str(item).strip().casefold()
            try:
                key = ModelKind(key).value
            except ValueError:
                pass
            values.add(key)
    values.discard("")
    return values


def _custom_profile_from_spec(name: str, spec: Any) -> ComputeProfile:
    if isinstance(spec, ComputeProfile):
        return spec
    from baton.config import CustomProviderSpec

    row = CustomProviderSpec.model_validate(spec, from_attributes=True)
    profile_id = name if "/" in name else f"{name}/{name}"
    harness, model = profile_id.split("/", 1)
    native = next((p for p in BUILTIN_PROFILES if p.harness == harness), None)
    accepts_effort = any("{effort}" in arg for arg in row.command or [])
    effort_map = dict(_FIXED_EFFORT_MAP)
    if accepts_effort:
        effort_map.update(fast=_LOW, balanced=_MEDIUM, deep=_HIGH, extreme=_XHIGH)
    return ComputeProfile(
        profile_id=profile_id,
        harness=harness,
        model_name=model,
        provider=ModelKind(profile_id),
        provider_model_arg=row.model or model,
        tier=row.tier,
        billing=row.billing,
        supported_efforts=native.supported_efforts if native else (tuple(EffortLevel) if accepts_effort else ()),
        effort_map=dict(native.effort_map) if native else effort_map,
        default_effort=native.default_effort if native else (_MEDIUM if accepts_effort else None),
        aliases=(name,) if name != profile_id else (),
    )


def registered_profiles(cfg=None) -> list[ComputeProfile]:
    """Bind machine-local rows to the same contract as built-in code profiles."""
    if cfg is None:
        from baton.config import load_global_config

        cfg = load_global_config()
    custom = [_custom_profile_from_spec(name, row) for name, row in cfg.custom_providers.items()]
    return [*BUILTIN_PROFILES, *custom]


def resolve_target(name: str, cfg=None) -> ModelKind:
    """Validate new dispatches separately from historical deserialization."""
    key = name.strip().casefold()
    if key in ("human", "mock"):
        return ModelKind(key)
    profiles = registered_profiles(cfg)
    profile = resolve_profile(key, profiles)
    if profile is None or _INDEX_RE.match(key):
        raise ValueError(f"Unknown model {name!r}. Choose a registered harness/model.")
    return profile.target


def validate_assignment(target: ModelKind, *, root: bool) -> None:
    """Validate new assignments before changing the run, independently of history reads."""
    if (root and target == ModelKind.MOCK) or (not root and target == ModelKind.HUMAN):
        raise ValueError(f"Invalid {'root' if root else 'worker'} target {target.value!r}")
    if "/" not in target.value or target == ModelKind.DEEPSEEK_V4_PRO:
        return
    from baton.config import load_global_config

    cfg = load_global_config()
    profile = resolve_profile(target.value, registered_profiles(cfg))
    if profile is None or not cfg.is_enabled(profile.target):
        raise ValueError(f"Unknown or disabled profile {target.value!r}")


def _media_profile_from_spec(name: str, spec: Any) -> ComputeProfile | None:
    if isinstance(spec, ComputeProfile):
        return spec
    if isinstance(spec, Mapping):
        modality_raw = spec.get("modality", "image")
        kind_raw = spec.get("kind", "http_generic")
        tier_raw: Any = spec.get("tier", 1)
        model_raw = spec.get("model", "")
        api_key_env = spec.get("api_key_env")
    else:
        modality_raw = getattr(spec, "modality", "image")
        kind_raw = getattr(spec, "kind", "http_generic")
        tier_raw = getattr(spec, "tier", 1)
        model_raw = getattr(spec, "model", "")
        api_key_env = getattr(spec, "api_key_env", None)

    modality = str(modality_raw) if str(modality_raw) in VALID_MODALITIES else "image"
    if modality == "code":
        return None
    kind = str(kind_raw)
    try:
        tier = int(tier_raw)
    except (TypeError, ValueError):
        tier = 1
    if tier not in (1, 2, 3):
        tier = 1

    if kind == "agy_image":
        provider = ModelKind.ANTIGRAVITY
    elif kind == "mock":
        provider = ModelKind.MOCK
    else:
        try:
            provider = ModelKind(name.split("/", 1)[0])
        except ValueError:
            provider = ModelKind.MOCK

    model_text = str(model_raw).strip()
    harness = name.split("/", 1)[0] if "/" in name else "media"
    model_name = model_text or (name.split("/", 1)[-1] if "/" in name else name)
    return ComputeProfile(
        profile_id=name,
        harness=harness,
        model_name=model_name,
        provider=provider,
        provider_model_arg=model_text or None,
        tier=tier,  # type: ignore[arg-type]
        modality=modality,  # type: ignore[arg-type]
        billing="payg" if api_key_env else "subscription",
        supported_efforts=(),
        effort_map=dict(_FIXED_EFFORT_MAP),
        default_effort=None,
        aliases=(name,) if name != model_name else (),
    )


def list_installed_profiles(
    available_models: Sequence[ModelKind | str],
    *,
    custom_providers: Mapping[str, Any] | None = None,
    media_providers: Mapping[str, Any] | None = None,
    include_media: bool = False,
    modality: Modality | None = None,
) -> list[ComputeProfile]:
    """Return installed builtin profiles ordered by ``(tier, profile_index)``.

    ``MOCK`` is excluded unless explicitly requested; custom providers (declared
    machine-level CLI additions) are appended after the builtin profiles.
    """

    installed = _coerce_available_models(available_models)
    include_media = include_media or modality in ("image", "video", "audio")
    indexed: list[tuple[int, int, ComputeProfile]] = []
    for index, profile in enumerate(BUILTIN_PROFILES):
        if profile.provider is ModelKind.MOCK and "mock" not in installed:
            continue
        if profile.provider.value.casefold() in installed:
            indexed.append((profile.tier, index, profile))
    if include_media:
        offset = len(BUILTIN_PROFILES)
        for index, profile in enumerate(BUILTIN_MEDIA_PROFILES):
            if profile.provider.value.casefold() in installed:
                indexed.append((profile.tier, offset + index, profile))
    indexed.sort(key=lambda item: (item[0], item[1]))
    result = [profile for _tier, _index, profile in indexed]

    known = {p.provider.value for p in BUILTIN_PROFILES} | {"mock", "human"}
    if custom_providers is None and installed - known:
        for profile in registered_profiles():
            if profile.profile_id in installed and profile not in result:
                result.append(profile)
    if custom_providers:
        for name, spec in custom_providers.items():
            custom = _custom_profile_from_spec(str(name), spec)
            if custom is not None and custom not in result:
                result.append(custom)
    if include_media and media_providers:
        for name, spec in media_providers.items():
            media = _media_profile_from_spec(str(name), spec)
            if media is not None and media not in result:
                result.append(media)
    if modality is not None:
        result = [p for p in result if p.modality == modality]
    return result


_INDEX_RE = re.compile(r"^#?\s*(\d+)\s*$")


def _normalize_spec_text(text: str) -> str:
    collapsed = re.sub(r"\s*/\s*", "/", text.strip())
    return collapsed.casefold()


def resolve_profile(
    spec: str,
    profiles: Sequence[ComputeProfile] | None = None,
) -> ComputeProfile | None:
    """Resolve a profile by 1-based index, profile id, model name, or alias."""

    if spec is None:
        return None
    text = str(spec).strip()
    if not text:
        return None
    candidates = registered_profiles() if profiles is None else list(profiles)

    index_match = _INDEX_RE.match(text)
    if index_match:
        idx = int(index_match.group(1))
        if 1 <= idx <= len(candidates):
            return candidates[idx - 1]
        return None

    normalized = _normalize_spec_text(text)
    if not normalized:
        return None

    # Priority 1: exact profile_id (with optional spaces around "/").
    for profile in candidates:
        if _normalize_spec_text(profile.profile_id) == normalized:
            return profile
    # A user row such as local/codex must not shadow a built-in CLI alias.
    for profile in candidates:
        if normalized in profile.aliases:
            return profile
    matches = [
        p for p in candidates
        if normalized in (_normalize_spec_text(p.display_name), p.model_name.strip().casefold())
    ]
    return matches[0] if len(matches) == 1 else None


def to_thinking_tier(
    effort: str | EffortLevel | None,
    *,
    for_auto_fallback: bool = False,
) -> ThinkingTier:
    """Map any effort/canonical tier onto one of the 4 canonical thinking tiers."""

    if effort is None:
        return "balanced"
    if isinstance(effort, EffortLevel):
        raw = effort.value
    else:
        raw = str(effort).strip().casefold()
        if raw in CANONICAL_THINKING_TIERS:
            tier = raw
            if for_auto_fallback and tier == "extreme":
                return "deep"
            return tier  # type: ignore[return-value]
        if raw == "":
            return "balanced"

    try:
        level = effort if isinstance(effort, EffortLevel) else EffortLevel(raw)
    except ValueError:
        return "balanced"

    if level is EffortLevel.LOW:
        return "fast"
    if level is EffortLevel.MEDIUM:
        return "balanced"
    if level is EffortLevel.HIGH:
        return "deep"
    # XHIGH / MAX
    if for_auto_fallback:
        return "deep"
    return "extreme"


def _canonical_tiers_label() -> str:
    return ", ".join(CANONICAL_THINKING_TIERS)


def translate_effort(
    profile: ComputeProfile,
    requested: str | EffortLevel | None,
) -> tuple[EffortLevel | None, str | None]:
    """Translate a canonical tier or native effort into the profile's effort."""

    if requested is None:
        return profile.default_effort, None

    if isinstance(requested, EffortLevel):
        raw = requested.value
    else:
        raw = str(requested).strip().casefold()

    if raw in CANONICAL_THINKING_TIERS:
        return profile.effort_map[raw], None  # type: ignore[index]

    native_label = (
        ", ".join(e.value for e in profile.supported_efforts)
        if profile.supported_efforts
        else "none (fixed, no effort flag)"
    )
    try:
        effort = EffortLevel(raw)
    except ValueError:
        return None, (
            f"Invalid effort {requested!r} for {profile.profile_id}: expected one of "
            f"canonical tiers [{_canonical_tiers_label()}] or native efforts "
            f"[{native_label}]"
        )

    if not profile.supported_efforts:
        return None, (
            f"{profile.profile_id} does not support native effort flags "
            f"(use canonical tier or omit effort)"
        )

    if effort not in profile.supported_efforts:
        valid_native = [e.value for e in profile.supported_efforts]
        return None, (
            f"Effort {effort.value!r} is not supported by {profile.profile_id}; "
            f"valid native efforts: {valid_native}; "
            f"canonical tiers: [{_canonical_tiers_label()}]"
        )

    return effort, None


def _coerce_state(value: Any) -> str | None:
    if value is None:
        return None
    if isinstance(value, str):
        return value.strip().upper()
    state = getattr(value, "state", None)
    if state is not None:
        return str(state).strip().upper()
    if isinstance(value, Mapping):
        inner = value.get("state") or value.get("status")
        if inner is not None:
            return str(inner).strip().upper()
    return None


def _coerce_reset_epoch(value: Any) -> float | None:
    if value is None:
        return None
    if isinstance(value, (int, float)):
        return float(value)
    if isinstance(value, datetime):
        return value.timestamp()
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return None
        try:
            return float(text)
        except ValueError:
            pass
        try:
            return datetime.fromisoformat(text.replace("Z", "+00:00")).timestamp()
        except ValueError:
            return None
    return None


def _format_reset_hm(epoch: float | None) -> str | None:
    if epoch is None:
        return None
    try:
        return datetime.fromtimestamp(epoch).strftime("%H:%M")
    except (OverflowError, OSError, ValueError):
        return None


def _pool_lookup(
    profile: ComputeProfile,
    pool_status: Mapping[str, Any] | None,
) -> tuple[str, float | None]:
    """Return (state, cooldown_reset_epoch) for a profile from pool status."""

    if not pool_status:
        return "HEALTHY", None

    keys = [
        profile.provider.value,
        profile.provider.value.casefold(),
        profile.profile_id,
        profile.profile_id.casefold(),
    ]

    state: str | None = None
    reset_epoch: float | None = None

    models = pool_status.get("models")
    if isinstance(models, Mapping):
        for key in keys:
            entry = models.get(key)
            if entry is None:
                continue
            detected_state = _coerce_state(entry)
            if detected_state:
                state = detected_state
                if isinstance(entry, Mapping):
                    reset_epoch = _coerce_reset_epoch(
                        entry.get("cooldown_until")
                        or entry.get("reset_at")
                        or entry.get("until")
                    )
                else:
                    reset_epoch = _coerce_reset_epoch(
                        getattr(entry, "cooldown_until", None)
                        or getattr(entry, "reset_at", None)
                    )
                break
        if reset_epoch is None and state == "COOLDOWN":
            reset_epoch = _coerce_reset_epoch(pool_status.get("earliest_reset_at"))

    if state is None:
        for key in keys:
            entry = pool_status.get(key)
            if entry is None:
                continue
            if isinstance(entry, str):
                state = entry.strip().upper()
                break
            if isinstance(entry, Mapping):
                detected_state = _coerce_state(entry)
                if detected_state:
                    state = detected_state
                    reset_epoch = _coerce_reset_epoch(
                        entry.get("cooldown_until")
                        or entry.get("reset_at")
                        or entry.get("until")
                    )
                    break
            else:
                detected_state = _coerce_state(entry)
                if detected_state:
                    state = detected_state
                    reset_epoch = _coerce_reset_epoch(
                        getattr(entry, "cooldown_until", None)
                        or getattr(entry, "reset_at", None)
                    )
                    break

    if state is None:
        for group_key, group_state in (
            ("cooldown", "COOLDOWN"),
            ("half_open", "HALF_OPEN"),
            ("unavailable", "COOLDOWN"),
        ):
            members = pool_status.get(group_key)
            if not isinstance(members, Collection) or isinstance(members, (str, bytes, Mapping)):
                continue
            member_set = {str(m).strip().casefold() for m in members}
            if any(k.casefold() in member_set for k in keys):
                state = group_state
                break

    if state is None:
        healthy = pool_status.get("healthy")
        if isinstance(healthy, Collection) and not isinstance(healthy, (str, bytes, Mapping)):
            healthy_set = {str(m).strip().casefold() for m in healthy}
            if any(k.casefold() in healthy_set for k in keys):
                state = "HEALTHY"

    if state is None:
        state = "HEALTHY"

    if state == "UNAVAILABLE":
        state = "COOLDOWN"

    if state == "COOLDOWN" and reset_epoch is None:
        reset_epoch = _coerce_reset_epoch(pool_status.get("earliest_reset_at"))

    return state, reset_epoch


def _status_label(
    profile: ComputeProfile,
    pool_status: Mapping[str, Any] | None,
    active_profile_id: str | None,
    active_effort: EffortLevel | str | None,
    disabled_set: set[str],
) -> str:
    keys = {
        profile.provider.value.casefold(),
        profile.profile_id.casefold(),
        profile.harness.casefold(),
        profile.display_name.casefold(),
    }
    disabled = any(key in disabled_set for key in keys)

    if disabled:
        label = "DISABLED"
    else:
        state, reset_epoch = _pool_lookup(profile, pool_status)
        if state == "COOLDOWN":
            hm = _format_reset_hm(reset_epoch)
            label = f"COOLDOWN (reset {hm})" if hm else "COOLDOWN"
        elif state == "HALF_OPEN":
            label = "HALF_OPEN"
        elif state == "DISABLED":
            label = "DISABLED"
        else:
            label = "HEALTHY"

    if active_profile_id is not None and profile.profile_id == active_profile_id:
        if active_effort is not None:
            effort_text = (
                active_effort.value
                if isinstance(active_effort, EffortLevel)
                else str(active_effort)
            )
            label = f"{label} <- active ({effort_text})"
        else:
            label = f"{label} <- active"
    return label


def format_pool_table(
    profiles: Sequence[ComputeProfile],
    pool_status: Mapping[str, Any] | None = None,
    *,
    active_profile_id: str | None = None,
    active_effort: EffortLevel | None = None,
    disabled_providers: Collection[str] = (),
    show_modality: bool = False,
) -> str:
    """Render a crisp aligned table of catalog profiles and live pool status."""

    disabled_set = {
        (p.value if isinstance(p, ModelKind) else str(p)).strip().casefold()
        for p in disabled_providers
        if (p.value if isinstance(p, ModelKind) else str(p)).strip()
    }

    include_modality = show_modality or any(p.modality != "code" for p in profiles)
    if include_modality:
        header = ("#", "Harness / Model", "Tier", "Modality", "Native Efforts", "Status")
    else:
        header = ("#", "Harness / Model", "Tier", "Native Efforts", "Status")
    rows: list[tuple[str, ...]] = []
    for idx, profile in enumerate(profiles, start=1):
        status = _status_label(
            profile,
            pool_status,
            active_profile_id,
            active_effort,
            disabled_set,
        )
        cells: tuple[str, ...] = (
            str(idx),
            profile.display_name,
            str(profile.tier),
        )
        if include_modality:
            cells = cells + (profile.modality,)
        cells = cells + (
            profile.native_efforts_label,
            status,
        )
        rows.append(cells)

    widths = [len(col) for col in header]
    for row in rows:
        for i, cell in enumerate(row):
            widths[i] = max(widths[i], len(cell))

    def _sep() -> str:
        return "+" + "+".join("-" * (w + 2) for w in widths) + "+"

    def _fmt(cells: Sequence[str]) -> str:
        parts = []
        for i, cell in enumerate(cells):
            if i == 0:
                parts.append(f" {cell.rjust(widths[i])} ")
            else:
                parts.append(f" {cell.ljust(widths[i])} ")
        return "|" + "|".join(parts) + "|"

    lines = [_sep(), _fmt(header), _sep()]
    for row in rows:
        lines.append(_fmt(row))
    lines.append(_sep())
    return "\n".join(lines)
