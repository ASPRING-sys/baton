"""Multimodal execution engine (v0.14).

Provides a small, provider-agnostic abstraction for generating images, video,
and audio through declarative provider configurations:

* ``cli``                - run a configured CLI command template.
* ``http_openai_image``  - OpenAI-compatible ``/v1/images/generations``.
* ``http_generic``       - generic JSON HTTP endpoint.
* ``agy_image``          - drive the local Antigravity ``agy`` CLI.
* ``mock``               - deterministic offline media generator.

The module also classifies provider errors (quota walls, transient network
issues, deprecated models) and supports quota-aware failover across providers.
API keys are read from environment variables and are never logged.
"""

from __future__ import annotations

import base64
import binascii
import inspect
import json
from baton.registry import DATA
import os
import re
import shlex
import shutil
import struct
import subprocess
import tempfile
import time
import zlib
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any, Callable, Literal

import httpx
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from baton.assets import AssetReport, verify_asset
from baton.metrics import agy_result_error
from baton.models import ModelKind
from baton.resilience import ProviderErrorKind, classify_provider_error

MediaModality = Literal["image", "video", "audio"]
MediaProviderKind = Literal[
    "cli", "http_openai_image", "http_generic", "agy_image", "mock"
]

_ALL_MODALITIES: tuple[MediaModality, ...] = ("image", "video", "audio")

_REDACT_BEARER_RE = re.compile(
    r"(?i)((?:authorization|x-api-key|api[_-]?key)\s*[:=]\s*(?:bearer\s+)?)\S+"
)


class MediaRequest(BaseModel):
    """A request to generate a single media asset."""

    model_config = ConfigDict(extra="ignore")

    modality: MediaModality
    prompt: str
    output_path: Path
    provider: str | None = None
    model: str | None = None
    aspect_ratio: str | None = None
    duration_s: float | None = None
    extra: dict[str, Any] = Field(default_factory=dict)


class MediaResult(BaseModel):
    """Outcome of a media generation attempt."""

    model_config = ConfigDict(extra="ignore")

    ok: bool
    provider: str
    modality: MediaModality
    output_path: str
    bytes_written: int = 0
    verification: AssetReport | None = None
    duration_ms: int = 0
    error_kind: str | None = None
    error_message: str = ""
    metadata: dict[str, Any] = Field(default_factory=dict)


class MediaProviderConfig(BaseModel):
    """Declarative configuration for one media provider."""

    model_config = ConfigDict(extra="ignore")

    name: str
    kind: MediaProviderKind = "mock"
    modalities: list[MediaModality] = Field(
        default_factory=lambda: list(_ALL_MODALITIES)
    )
    priority: int = 0
    model: str | None = None
    timeout_s: float = 120.0
    # cli
    command: list[str] | str | None = None
    env: dict[str, str] = Field(default_factory=dict)
    # http_openai_image / http_generic
    endpoint: str | None = None
    base_url: str | None = None
    api_key_env: str | None = None
    api_key_header: str | None = None
    headers: dict[str, str] = Field(default_factory=dict)
    # agy_image
    agy_cmd: str | None = None
    # provider-level extra payload / options
    extra: dict[str, Any] = Field(default_factory=dict)

    @model_validator(mode="before")
    @classmethod
    def _normalize_aliases(cls, data: Any) -> Any:
        if not isinstance(data, Mapping):
            return data
        d = dict(data)
        if "id" in d and "name" not in d:
            d["name"] = d.pop("id")
        if "cmd" in d and "command" not in d:
            d["command"] = d.pop("cmd")
        if "url" in d and "endpoint" not in d:
            d["endpoint"] = d.pop("url")
        if "agy_path" in d and "agy_cmd" not in d:
            d["agy_cmd"] = d.pop("agy_path")
        if "modality" in d and "modalities" not in d:
            d["modalities"] = d.pop("modality")
        if isinstance(d.get("modalities"), str):
            d["modalities"] = [d["modalities"]]
        return d

    @field_validator("modalities", mode="before")
    @classmethod
    def _coerce_modalities(cls, value: Any) -> Any:
        if isinstance(value, str):
            return [value]
        return value


class _SubprocessOutcome:
    """Small normalized wrapper around a subprocess result."""

    def __init__(self, returncode: int, stdout: str = "", stderr: str = "") -> None:
        self.returncode = returncode
        self.stdout = stdout
        self.stderr = stderr


def _as_text(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, (bytes, bytearray)):
        return bytes(value).decode("utf-8", errors="replace")
    return str(value)


def _normalize_outcome(result: Any) -> _SubprocessOutcome:
    if isinstance(result, _SubprocessOutcome):
        return result
    return _SubprocessOutcome(
        int(getattr(result, "returncode", 0) or 0),
        _as_text(getattr(result, "stdout", "")),
        _as_text(getattr(result, "stderr", "")),
    )


def _call_runner(
    runner_fn: Callable[..., Any],
    cmd: list[str],
    *,
    stdin_text: str | None,
    timeout_s: float,
    env: dict[str, str] | None,
    cwd: str | None,
) -> _SubprocessOutcome:
    """Invoke a custom runner with a tolerant signature."""

    kwargs = {
        "stdin_text": stdin_text,
        "input": stdin_text,
        "timeout_s": timeout_s,
        "timeout": timeout_s,
        "env": env,
        "cwd": cwd,
    }
    try:
        sig = inspect.signature(runner_fn)
    except (TypeError, ValueError):
        sig = None

    if sig is not None:
        params = sig.parameters
        accepts_var_kw = any(
            p.kind is inspect.Parameter.VAR_KEYWORD for p in params.values()
        )
        selected: dict[str, Any] = {}
        if accepts_var_kw:
            selected = {
                "stdin_text": stdin_text,
                "timeout_s": timeout_s,
                "env": env,
                "cwd": cwd,
            }
        else:
            for key in ("stdin_text", "input", "timeout_s", "timeout", "env", "cwd"):
                if key in params:
                    selected[key] = kwargs[key]
        if accepts_var_kw or "cmd" in params:
            return _normalize_outcome(runner_fn(cmd=cmd, **selected))
        if len(params) >= 1:
            positional = [cmd]
            for key in ("stdin_text", "input", "timeout_s", "timeout", "env", "cwd"):
                if key in params:
                    positional.append(kwargs[key])
            return _normalize_outcome(runner_fn(*positional))

    return _normalize_outcome(
        runner_fn(
            cmd,
            stdin_text=stdin_text,
            timeout_s=timeout_s,
            env=env,
            cwd=cwd,
        )
    )


def _default_runner(
    cmd: list[str],
    *,
    stdin_text: str | None = None,
    timeout_s: float = 120.0,
    env: dict[str, str] | None = None,
    cwd: str | None = None,
) -> _SubprocessOutcome:
    proc = subprocess.run(
        cmd,
        input=stdin_text,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=max(0.1, float(timeout_s)),
        env=env,
        cwd=cwd,
        check=False,
    )
    return _SubprocessOutcome(proc.returncode, proc.stdout or "", proc.stderr or "")


def _redact(text: str, secrets: Sequence[str] = ()) -> str:
    out = _REDACT_BEARER_RE.sub(r"\1***", str(text or ""))
    for secret in secrets:
        if secret and len(secret) >= 3:
            out = out.replace(secret, "***")
    return out


def _tail(text: str, limit: int = 600) -> str:
    text = text.strip()
    return text if len(text) <= limit else text[-limit:]


# ---------------------------------------------------------------------------
# Error classification
# ---------------------------------------------------------------------------


def classify_media_error(
    status_code_or_exit: int | str | None,
    text: str = "",
    extra_patterns: Sequence[str] = (),
) -> ProviderErrorKind:
    """Classify a media provider failure into Baton's resilience taxonomy.

    HTTP status codes (e.g. ``429``) and process exit codes are both accepted.
    Extra provider-specific quota regexes may be supplied via ``extra_patterns``.
    """

    try:
        code = int(status_code_or_exit) if status_code_or_exit is not None else 0
    except (TypeError, ValueError):
        code = 0

    body = "" if text is None else str(text)
    for pattern in extra_patterns or ():
        try:
            if re.search(pattern, body, re.IGNORECASE):
                return "QUOTA_COOLDOWN"
        except re.error:
            if str(pattern).lower() in body.lower():
                return "QUOTA_COOLDOWN"

    if code in (0, 200):
        return "OK"
    if code in (402, 429):
        return "QUOTA_COOLDOWN"
    if code in (408, 502, 503, 504):
        return "TRANSIENT_NETWORK"

    combined = f"{code} {body}".strip()
    exit_like = 1 if code >= 0 else 1
    kind = classify_provider_error(ModelKind.DSH, exit_like, combined, "")
    if kind == "OK":
        return "TASK_ERROR"
    return kind


# ---------------------------------------------------------------------------
# Minimal offline media generators (mock provider)
# ---------------------------------------------------------------------------


def _minimal_png(width: int = 64, height: int = 64) -> bytes:
    width = max(1, int(width))
    height = max(1, int(height))

    def chunk(tag: bytes, payload: bytes) -> bytes:
        crc = zlib.crc32(tag + payload) & 0xFFFFFFFF
        return struct.pack(">I", len(payload)) + tag + payload + struct.pack(">I", crc)

    ihdr = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    raw = b"".join(b"\x00" + b"\x00\x00\x00" * width for _ in range(height))
    return (
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", ihdr)
        + chunk(b"IDAT", zlib.compress(raw, 9))
        + chunk(b"IEND", b"")
    )


def _minimal_mp4() -> bytes:
    major = b"isom"
    minor = struct.pack(">I", 0x200)
    compat = b"isomiso2mp41"
    payload = major + minor + compat
    return struct.pack(">I", 8 + len(payload)) + b"ftyp" + payload


def _minimal_wav() -> bytes:
    sample_rate = 16000
    channels = 1
    bits = 16
    data = b"\x00\x00" * 160  # 10 ms of silence
    block_align = channels * bits // 8
    byte_rate = sample_rate * block_align
    fmt = struct.pack(
        "<HHIIHH", 1, channels, sample_rate, byte_rate, block_align, bits
    )
    body = (
        b"WAVE"
        + b"fmt "
        + struct.pack("<I", len(fmt))
        + fmt
        + b"data"
        + struct.pack("<I", len(data))
        + data
    )
    return b"RIFF" + struct.pack("<I", len(body)) + body


# ---------------------------------------------------------------------------
# Executor
# ---------------------------------------------------------------------------


class MediaExecutor:
    """Executes media requests against declarative provider configurations."""

    def __init__(
        self,
        providers: Sequence[MediaProviderConfig | Mapping[str, Any]] | None = None,
        *,
        runner_fn: Callable[..., Any] | None = None,
        transport: httpx.BaseTransport | None = None,
        client_factory: Callable[..., httpx.Client] | None = None,
    ) -> None:
        self.providers = _normalize_providers(providers or [])
        self.runner_fn = runner_fn
        self._transport = transport
        self._client_factory = client_factory

    # ------------------------------------------------------------ public API
    def run(
        self,
        request: MediaRequest,
        provider: MediaProviderConfig | Mapping[str, Any] | str | None = None,
    ) -> MediaResult:
        return self.execute(request, provider)

    def execute(
        self,
        request: MediaRequest,
        provider: MediaProviderConfig | Mapping[str, Any] | str | None = None,
    ) -> MediaResult:
        if provider is None:
            return self._run_fallback(request, self.providers, pool=None)
        config = self._resolve_provider(provider)
        return self._execute_one(request, config)

    def execute_request(
        self,
        request: MediaRequest,
        provider: MediaProviderConfig | Mapping[str, Any] | str | None = None,
    ) -> MediaResult:
        return self.execute(request, provider)

    # -------------------------------------------------------------- internals
    def _resolve_provider(
        self, provider: MediaProviderConfig | Mapping[str, Any] | str
    ) -> MediaProviderConfig:
        if isinstance(provider, MediaProviderConfig):
            return provider
        if isinstance(provider, str):
            for config in self.providers:
                if config.name == provider:
                    return config
            raise KeyError(f"unknown media provider: {provider}")
        return MediaProviderConfig.model_validate(provider)

    def _client(self, timeout_s: float) -> httpx.Client:
        timeout = httpx.Timeout(max(0.1, float(timeout_s)))
        if self._client_factory is not None:
            return self._client_factory(timeout=timeout)
        kwargs: dict[str, Any] = {"timeout": timeout}
        if self._transport is not None:
            kwargs["transport"] = self._transport
        return httpx.Client(**kwargs)

    def _run_fallback(
        self,
        request: MediaRequest,
        providers: Sequence[MediaProviderConfig | Mapping[str, Any]],
        pool: Any | None,
    ) -> MediaResult:
        configs = _normalize_providers(providers)
        ordered = sorted(
            enumerate(configs), key=lambda pair: (pair[1].priority, pair[0])
        )
        matching = [
            config
            for _idx, config in ordered
            if request.modality in config.modalities
            and (request.provider is None or config.name == request.provider)
            and (config.kind != "mock" or request.provider == config.name)
        ]
        if not matching:
            return MediaResult(
                ok=False,
                provider=request.provider or "",
                modality=request.modality,
                output_path=str(request.output_path),
                error_kind="NO_PROVIDER",
                error_message=(
                    f"no media provider configured for modality {request.modality!r}"
                    + (
                        f" (provider={request.provider!r})"
                        if request.provider
                        else ""
                    )
                ),
            )

        last_failure: MediaResult | None = None
        for config in matching:
            pool_key = "antigravity" if config.kind == "agy_image" else config.name
            if config.kind != "mock" and _pool_is_cooling(pool, pool_key):
                continue
            result = self._execute_one(request, config)
            if result.ok:
                if config.kind != "mock":
                    _pool_record_success(pool, pool_key)
                return result
            last_failure = result
            if result.error_kind == "QUOTA_COOLDOWN":
                _pool_record_failure(
                    pool,
                    pool_key,
                    result.error_message or "media provider quota exhausted",
                )
            elif result.error_kind in ("TRANSIENT_NETWORK", "MODEL_DEPRECATED"):
                _pool_record_failure(
                    pool,
                    pool_key,
                    result.error_message or result.error_kind,
                )

        if last_failure is not None:
            return last_failure
        return MediaResult(
            ok=False,
            provider=matching[0].name,
            modality=request.modality,
            output_path=str(request.output_path),
            error_kind="QUOTA_COOLDOWN",
            error_message="all matching media providers are cooling down",
        )

    def _execute_one(
        self, request: MediaRequest, config: MediaProviderConfig
    ) -> MediaResult:
        # A fresh, initially absent file per attempt prevents stale or partial
        # output from becoming a successful retry. Keep rename on one volume.
        target = request.output_path
        try:
            if target.is_dir():
                raise IsADirectoryError(f"expected a file path, got directory {target}")
            target.parent.mkdir(parents=True, exist_ok=True)
            with tempfile.TemporaryDirectory(
                prefix=".baton-media-", dir=target.parent, ignore_cleanup_errors=True
            ) as folder:
                staged = Path(folder).absolute() / target.name
                result = self._generate(request.model_copy(update={"output_path": staged}), config)
                result.output_path = str(target)
                if not result.ok:
                    return result
                if staged.is_symlink():
                    raise OSError("provider returned a symbolic link")
                report = verify_asset(staged, expected_modality=request.modality)
                report.path = str(target)
                result.verification = report
                if not report.ok:
                    result.ok = False
                    result.error_kind = "TASK_ERROR"
                    result.error_message = "; ".join(report.errors)
                    result.bytes_written = 0
                    return result
                staged.replace(target)
                return result
        except OSError as exc:
            return MediaResult(
                ok=False, provider=config.name, modality=request.modality,
                output_path=str(target), error_kind="TASK_ERROR",
                error_message=f"could not publish media output: {exc}",
            )

    def _generate(
        self, request: MediaRequest, config: MediaProviderConfig
    ) -> MediaResult:
        started = time.perf_counter()

        def elapsed_ms() -> int:
            return int((time.perf_counter() - started) * 1000)

        def fail(
            kind: str,
            message: str,
            *,
            metadata: dict[str, Any] | None = None,
        ) -> MediaResult:
            return MediaResult(
                ok=False,
                provider=config.name,
                modality=request.modality,
                output_path=str(request.output_path),
                bytes_written=0,
                duration_ms=elapsed_ms(),
                error_kind=kind,
                error_message=message,
                metadata=metadata or {},
            )

        try:
            if config.kind == "mock":
                return self._execute_mock(request, config, elapsed_ms)
            if config.kind == "cli":
                return self._execute_cli(request, config, fail, elapsed_ms)
            if config.kind == "http_openai_image":
                return self._execute_openai_image(request, config, fail, elapsed_ms)
            if config.kind == "http_generic":
                return self._execute_http_generic(request, config, fail, elapsed_ms)
            if config.kind == "agy_image":
                return self._execute_agy_image(request, config, fail, elapsed_ms)
            return fail("TASK_ERROR", f"unsupported media provider kind: {config.kind}")
        except Exception as exc:  # defensive: provider must not crash batch runs
            message = _redact(f"{type(exc).__name__}: {exc}", _provider_secrets(config))
            return fail("TASK_ERROR", message)

    # ------------------------------------------------------------------- mock
    def _execute_mock(
        self,
        request: MediaRequest,
        config: MediaProviderConfig,
        elapsed_ms: Callable[[], int],
    ) -> MediaResult:
        width = int(request.extra.get("width", 64) or 64)
        height = int(request.extra.get("height", 64) or 64)
        if request.modality == "image":
            payload = _minimal_png(width, height)
            fmt = "png"
        elif request.modality == "video":
            payload = _minimal_mp4()
            fmt = "mp4"
        else:
            payload = _minimal_wav()
            fmt = "wav"
        try:
            request.output_path.parent.mkdir(parents=True, exist_ok=True)
            request.output_path.write_bytes(payload)
        except OSError as exc:
            return MediaResult(
                ok=False,
                provider=config.name,
                modality=request.modality,
                output_path=str(request.output_path),
                duration_ms=elapsed_ms(),
                error_kind="TASK_ERROR",
                error_message=f"failed to write mock media: {exc}",
            )
        return MediaResult(
            ok=True,
            provider=config.name,
            modality=request.modality,
            output_path=str(request.output_path),
            bytes_written=len(payload),
            duration_ms=elapsed_ms(),
            metadata={"format": fmt, "mock": True},
        )

    # -------------------------------------------------------------------- cli
    def _render_command(
        self,
        request: MediaRequest,
        config: MediaProviderConfig,
        template: list[str] | str,
    ) -> list[str]:
        mapping = {
            "prompt": request.prompt,
            "output": str(request.output_path),
            "model": request.model or config.model or "",
            "modality": request.modality,
            "aspect_ratio": request.aspect_ratio or "",
            "duration_s": "" if request.duration_s is None else str(request.duration_s),
        }
        if isinstance(template, str):
            try:
                tokens = shlex.split(template)
            except ValueError:
                tokens = template.split()
        else:
            tokens = [str(token) for token in template]
        rendered: list[str] = []
        for token in tokens:
            value = token
            for key, replacement in mapping.items():
                value = value.replace("{" + key + "}", replacement)
            rendered.append(value)
        return rendered

    def _run_command(
        self,
        request: MediaRequest,
        config: MediaProviderConfig,
        cmd: list[str],
        *,
        stdin_text: str | None,
        fail: Callable[..., MediaResult],
        secrets: Sequence[str],
        metadata: dict[str, Any] | None = None,
    ) -> tuple[list[str], _SubprocessOutcome | None, MediaResult | None]:
        env: dict[str, str] | None = None
        if config.env:
            env = dict(os.environ)
            env.update({str(k): str(v) for k, v in config.env.items()})
        runner = self.runner_fn or _default_runner
        try:
            outcome = _call_runner(
                runner,
                cmd,
                stdin_text=stdin_text,
                timeout_s=config.timeout_s,
                env=env,
                cwd=None,
            )
        except subprocess.TimeoutExpired:
            return (
                cmd,
                None,
                fail(
                    "TRANSIENT_NETWORK",
                    f"media command timed out after {config.timeout_s}s",
                    metadata=metadata,
                ),
            )
        except Exception as exc:
            message = _redact(f"failed to run media command: {exc}", secrets)
            return cmd, None, fail("TASK_ERROR", message, metadata=metadata)

        if config.kind == "agy_image" and outcome.returncode == 0:
            error = agy_result_error(outcome.stdout)
            if error:
                outcome = _SubprocessOutcome(1, error, outcome.stderr)
        if outcome.returncode != 0:
            combined = _redact(
                f"{outcome.stdout}\n{outcome.stderr}".strip(), secrets
            )
            kind = classify_media_error(
                outcome.returncode,
                combined,
                tuple(str(p) for p in (config.extra.get("quota_patterns") or ())),
            )
            if kind == "OK":
                kind = "TASK_ERROR"
            detail = _tail(combined) or f"exit code {outcome.returncode}"
            return (
                cmd,
                outcome,
                fail(
                    kind,
                    f"media command exited with {outcome.returncode}: {detail}",
                    metadata=metadata,
                ),
            )
        return cmd, outcome, None

    def _verify_output(
        self,
        request: MediaRequest,
        config: MediaProviderConfig,
        fail: Callable[..., MediaResult],
        elapsed_ms: Callable[[], int],
        metadata: dict[str, Any] | None = None,
    ) -> MediaResult:
        path = request.output_path
        if not path.exists() or not path.is_file():
            return fail(
                "TASK_ERROR",
                f"media command succeeded but did not create output file: {path}",
                metadata=metadata,
            )
        size = path.stat().st_size
        if size <= 0:
            return fail(
                "TASK_ERROR",
                f"media command created an empty output file: {path}",
                metadata=metadata,
            )
        return MediaResult(
            ok=True,
            provider=config.name,
            modality=request.modality,
            output_path=str(path),
            bytes_written=size,
            duration_ms=elapsed_ms(),
            metadata=metadata or {},
        )

    def _execute_cli(
        self,
        request: MediaRequest,
        config: MediaProviderConfig,
        fail: Callable[..., MediaResult],
        elapsed_ms: Callable[[], int],
    ) -> MediaResult:
        if not config.command:
            return fail(
                "TASK_ERROR",
                f"cli provider {config.name!r} has no command template configured",
            )
        cmd = self._render_command(request, config, config.command)
        try:
            request.output_path.parent.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            return fail("TASK_ERROR", f"cannot create output directory: {exc}")
        _cmd, _outcome, failure = self._run_command(
            request,
            config,
            cmd,
            stdin_text=None,
            fail=fail,
            secrets=_provider_secrets(config),
            metadata={"kind": "cli", "command": cmd[:12]},
        )
        if failure is not None:
            return failure
        return self._verify_output(
            request,
            config,
            fail,
            elapsed_ms,
            metadata={"kind": "cli", "command": cmd[:12]},
        )

    # ------------------------------------------------------------------- http
    def _auth_headers(
        self, config: MediaProviderConfig
    ) -> tuple[dict[str, str], list[str], str | None]:
        headers = {str(k): str(v) for k, v in config.headers.items()}
        secrets: list[str] = []
        key_env = config.api_key_env
        if key_env is None and config.kind == "http_openai_image":
            key_env = "OPENAI_API_KEY"
        if key_env:
            api_key = os.environ.get(key_env, "").strip()
            if not api_key:
                return headers, secrets, key_env
            secrets.append(api_key)
            header_name = config.api_key_header or "Authorization"
            if header_name.lower() == "authorization":
                headers[header_name] = f"Bearer {api_key}"
            else:
                headers[header_name] = api_key
        return headers, secrets, None

    def _openai_endpoint(self, config: MediaProviderConfig) -> str:
        url = (config.endpoint or config.base_url or "https://api.openai.com/v1").rstrip("/")
        if url.endswith("/images/generations"):
            return url
        if url.endswith("/v1"):
            return url + "/images/generations"
        return url + "/v1/images/generations"

    def _generic_endpoint(self, config: MediaProviderConfig) -> str | None:
        url = config.endpoint or config.base_url
        return url.rstrip("/") if url else None

    def _extract_payload_bytes(
        self,
        payload: Any,
        *,
        client: httpx.Client,
        headers: dict[str, str],
        config: MediaProviderConfig,
        secrets: Sequence[str],
    ) -> bytes:
        """Extract media bytes from b64_json / data / url / raw structures."""

        if isinstance(payload, (bytes, bytearray)):
            return bytes(payload)
        if isinstance(payload, str):
            try:
                return base64.b64decode(payload, validate=False)
            except (binascii.Error, ValueError) as exc:
                raise ValueError(f"invalid base64 media payload: {exc}") from exc
        if isinstance(payload, list):
            for item in payload:
                return self._extract_payload_bytes(
                    item, client=client, headers=headers, config=config, secrets=secrets
                )
            raise ValueError("empty media data list in response")
        if isinstance(payload, Mapping):
            if isinstance(payload.get("b64_json"), str):
                return self._extract_payload_bytes(
                    payload["b64_json"],
                    client=client,
                    headers=headers,
                    config=config,
                    secrets=secrets,
                )
            if isinstance(payload.get("url"), str):
                return self._download_url(
                    payload["url"], client=client, headers=headers, config=config, secrets=secrets
                )
            if "data" in payload:
                data = payload["data"]
                if isinstance(data, str):
                    if data.startswith(("http://", "https://")):
                        return self._download_url(
                            data, client=client, headers=headers, config=config, secrets=secrets
                        )
                    return self._extract_payload_bytes(
                        data, client=client, headers=headers, config=config, secrets=secrets
                    )
                if isinstance(data, (Mapping, list)):
                    return self._extract_payload_bytes(
                        data, client=client, headers=headers, config=config, secrets=secrets
                    )
        raise ValueError("response did not contain b64_json, data, or url media payload")

    def _download_url(
        self,
        url: str,
        *,
        client: httpx.Client,
        headers: dict[str, str],
        config: MediaProviderConfig,
        secrets: Sequence[str],
    ) -> bytes:
        download_headers = dict(headers)
        if config.api_key_header and config.api_key_header.lower() != "authorization":
            download_headers.pop(config.api_key_header, None)
        response = client.get(url, headers=download_headers)
        if response.status_code >= 400:
            text = _redact(
                f"{response.text[:1000]}", secrets
            )
            kind = classify_media_error(
                response.status_code,
                text,
                tuple(str(p) for p in (config.extra.get("quota_patterns") or ())),
            )
            raise _MediaHttpError(kind, f"download failed ({response.status_code}): {_tail(text)}")
        return response.content

    def _post_json(
        self,
        request: MediaRequest,
        config: MediaProviderConfig,
        url: str,
        payload: dict[str, Any],
        fail: Callable[..., MediaResult],
        elapsed_ms: Callable[[], int],
        *,
        kind_label: str,
    ) -> MediaResult:
        headers, secrets, missing_env = self._auth_headers(config)
        if missing_env is not None:
            return fail(
                "TASK_ERROR",
                f"missing API key environment variable: {missing_env}",
                metadata={"kind": kind_label, "endpoint": url},
            )
        quota_patterns = tuple(
            str(p) for p in (config.extra.get("quota_patterns") or ())
        )
        try:
            with self._client(config.timeout_s) as client:
                response = client.post(url, headers=headers, json=payload)
                if response.status_code >= 400:
                    text = _redact(response.text[:2000], secrets)
                    error_kind = classify_media_error(
                        response.status_code, text, quota_patterns
                    )
                    if error_kind == "OK":
                        error_kind = "TASK_ERROR"
                    return fail(
                        error_kind,
                        f"HTTP {response.status_code} from {url}: {_tail(text)}",
                        metadata={"kind": kind_label, "status_code": response.status_code},
                    )
                if kind_label == "http_openai_image":
                    try:
                        body = response.json()
                    except ValueError as exc:
                        return fail(
                            "TASK_ERROR",
                            _redact(f"invalid JSON response from image endpoint: {exc}", secrets),
                            metadata={"kind": kind_label, "status_code": response.status_code},
                        )
                    payload_obj: Any = body
                else:
                    content_type = response.headers.get("content-type", "").lower()
                    stripped = response.content.lstrip()
                    looks_json = (
                        "json" in content_type
                        or stripped[:1] in (b"{", b"[")
                    )
                    payload_obj = None
                    if looks_json:
                        try:
                            payload_obj = json.loads(response.content.decode("utf-8"))
                        except (ValueError, UnicodeDecodeError):
                            payload_obj = None
                    if isinstance(payload_obj, Mapping) and any(
                        key in payload_obj for key in ("data", "b64_json", "url")
                    ):
                        pass
                    elif payload_obj is not None and not isinstance(payload_obj, Mapping):
                        payload_obj = payload_obj
                    elif payload_obj is not None:
                        return fail(
                            "TASK_ERROR",
                            "JSON response did not contain data, b64_json, or url",
                            metadata={"kind": kind_label, "status_code": response.status_code},
                        )
                    else:
                        payload_obj = response.content

                try:
                    media_bytes = self._extract_payload_bytes(
                        payload_obj,
                        client=client,
                        headers=headers,
                        config=config,
                        secrets=secrets,
                    )
                except _MediaHttpError as exc:
                    return fail(
                        exc.kind,
                        _redact(str(exc), secrets),
                        metadata={"kind": kind_label, "status_code": response.status_code},
                    )
                except ValueError as exc:
                    return fail(
                        "TASK_ERROR",
                        _redact(str(exc), secrets),
                        metadata={"kind": kind_label, "status_code": response.status_code},
                    )
        except _MediaHttpError as exc:  # pragma: no cover - defensive
            return fail(exc.kind, _redact(str(exc), secrets))
        except httpx.TimeoutException:
            return fail(
                "TRANSIENT_NETWORK",
                f"media request timed out after {config.timeout_s}s",
                metadata={"kind": kind_label, "endpoint": url},
            )
        except httpx.HTTPError as exc:
            return fail(
                "TRANSIENT_NETWORK",
                _redact(f"HTTP transport error: {exc}", secrets),
                metadata={"kind": kind_label, "endpoint": url},
            )

        if not media_bytes:
            return fail(
                "TASK_ERROR",
                "media endpoint returned an empty payload",
                metadata={"kind": kind_label, "status_code": response.status_code},
            )
        try:
            request.output_path.parent.mkdir(parents=True, exist_ok=True)
            request.output_path.write_bytes(media_bytes)
        except OSError as exc:
            return fail("TASK_ERROR", f"failed to write media output: {exc}")
        return MediaResult(
            ok=True,
            provider=config.name,
            modality=request.modality,
            output_path=str(request.output_path),
            bytes_written=len(media_bytes),
            duration_ms=elapsed_ms(),
            metadata={
                "kind": kind_label,
                "status_code": response.status_code,
                "endpoint": url,
            },
        )

    def _execute_openai_image(
        self,
        request: MediaRequest,
        config: MediaProviderConfig,
        fail: Callable[..., MediaResult],
        elapsed_ms: Callable[[], int],
    ) -> MediaResult:
        url = self._openai_endpoint(config)
        if not url:
            return fail(
                "TASK_ERROR",
                f"http provider {config.name!r} has no endpoint configured",
            )
        payload: dict[str, Any] = {
            "model": request.model or config.model or DATA["media_defaults"][config.kind],
            "prompt": request.prompt,
            "n": 1,
            "response_format": "b64_json",
        }
        if request.aspect_ratio:
            payload["aspect_ratio"] = request.aspect_ratio
        if request.duration_s is not None:
            payload["duration_s"] = request.duration_s
        merged_extra = {**config.extra, **request.extra}
        quota_patterns = merged_extra.pop("quota_patterns", None)
        if quota_patterns:
            config = config.model_copy(
                update={"extra": {**config.extra, "quota_patterns": quota_patterns}}
            )
        payload.update(merged_extra)
        return self._post_json(
            request,
            config,
            url,
            payload,
            fail,
            elapsed_ms,
            kind_label="http_openai_image",
        )

    def _execute_http_generic(
        self,
        request: MediaRequest,
        config: MediaProviderConfig,
        fail: Callable[..., MediaResult],
        elapsed_ms: Callable[[], int],
    ) -> MediaResult:
        url = self._generic_endpoint(config)
        if not url:
            return fail(
                "TASK_ERROR",
                f"http provider {config.name!r} has no endpoint/base_url configured",
            )
        payload: dict[str, Any] = {
            "prompt": request.prompt,
            "model": request.model or config.model,
            "modality": request.modality,
        }
        if request.aspect_ratio:
            payload["aspect_ratio"] = request.aspect_ratio
        if request.duration_s is not None:
            payload["duration_s"] = request.duration_s
        payload.update(config.extra)
        payload.update(request.extra)
        return self._post_json(
            request,
            config,
            url,
            payload,
            fail,
            elapsed_ms,
            kind_label="http_generic",
        )

    # -------------------------------------------------------------------- agy
    def _agy_prompt(self, request: MediaRequest) -> str:
        output = str(request.output_path)
        tool = {
            "image": "generate_image",
            "video": "generate_video",
            "audio": "generate_audio",
        }.get(request.modality, "generate_image")
        lines = [
            f"Use the {tool} tool to generate a {request.modality} for this request:",
            request.prompt.strip(),
            "",
            f"Save the generated file to this exact absolute path: {output}",
        ]
        if request.aspect_ratio:
            lines.append(f"Aspect ratio: {request.aspect_ratio}")
        if request.duration_s is not None:
            lines.append(f"Duration: {request.duration_s} seconds")
        if request.model:
            lines.append(f"Model: {request.model}")
        lines.append(
            "After saving, verify the file exists at the exact path and stop. "
            "Do not write any other files."
        )
        return "\n".join(lines)

    def _execute_agy_image(
        self,
        request: MediaRequest,
        config: MediaProviderConfig,
        fail: Callable[..., MediaResult],
        elapsed_ms: Callable[[], int],
    ) -> MediaResult:
        agy = config.agy_cmd or (config.command if isinstance(config.command, str) else None)
        if not agy:
            agy = shutil.which("agy") or "agy"
        cmd = [
            str(agy),
            "--input-format",
            "stream-json",
            "--output-format",
            "stream-json",
            "--mode",
            "auto",
        ]
        model = request.model or config.model
        if model:
            cmd += ["--model", model]
        prompt = self._agy_prompt(request)
        stdin_text = (
            json.dumps(
                {"event": "user", "message": {"content": prompt}},
                ensure_ascii=False,
            )
            + "\n"
        )
        try:
            request.output_path.parent.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            return fail("TASK_ERROR", f"cannot create output directory: {exc}")
        metadata = {
            "kind": "agy_image",
            "command": cmd,
            "prompt": prompt,
        }
        _cmd, _outcome, failure = self._run_command(
            request,
            config,
            cmd,
            stdin_text=stdin_text,
            fail=fail,
            secrets=_provider_secrets(config),
            metadata=metadata,
        )
        if failure is not None:
            return failure
        return self._verify_output(
            request, config, fail, elapsed_ms, metadata=metadata
        )


class _MediaHttpError(Exception):
    def __init__(self, kind: str, message: str) -> None:
        super().__init__(message)
        self.kind = kind


def _provider_secrets(config: MediaProviderConfig) -> list[str]:
    secrets: list[str] = []
    key_env = config.api_key_env
    if key_env:
        value = os.environ.get(key_env, "").strip()
        if value:
            secrets.append(value)
    return secrets


def _normalize_providers(
    providers: Sequence[MediaProviderConfig | Mapping[str, Any]] | Mapping[str, Any],
) -> list[MediaProviderConfig]:
    if isinstance(providers, Mapping):
        items: list[Any] = []
        for name, raw in providers.items():
            if isinstance(raw, MediaProviderConfig):
                items.append(raw)
            elif isinstance(raw, Mapping):
                payload = dict(raw)
                payload.setdefault("name", str(name))
                items.append(payload)
            else:
                items.append(raw)
        providers = items
    configs: list[MediaProviderConfig] = []
    for item in providers:
        if isinstance(item, MediaProviderConfig):
            configs.append(item)
        else:
            configs.append(MediaProviderConfig.model_validate(item))
    return configs


# ---------------------------------------------------------------------------
# Pool integration (duck-typed for GlobalComputePool or custom pools)
# ---------------------------------------------------------------------------


def _pool_is_cooling(pool: Any | None, provider_name: str) -> bool:
    if pool is None:
        return False
    checker = getattr(pool, "media_is_cooling", None)
    if callable(checker):
        return checker(provider_name)
    checker = getattr(pool, "is_healthy", None)
    if callable(checker):
        try:
            return not bool(checker(provider_name))
        except Exception:
            pass
    getter = getattr(pool, "get_status", None)
    if callable(getter):
        try:
            status = getter([provider_name])
        except Exception:
            return False
        if isinstance(status, Mapping):
            models = status.get("models")
            entry = None
            if isinstance(models, Mapping):
                entry = models.get(provider_name)
            if entry is None:
                entry = status.get(provider_name)
            if isinstance(entry, Mapping):
                return entry.get("state") in ("COOLDOWN", "UNAVAILABLE")
    return False


def _pool_record_failure(pool: Any | None, provider_name: str, text: str) -> None:
    if pool is None:
        return
    for attr in ("record_media_failure", "record_quota_failure", "record_failure"):
        fn = getattr(pool, attr, None)
        if not callable(fn):
            continue
        try:
            fn(provider_name, text)
            return
        except TypeError:
            try:
                fn(provider_name, error=text)
                return
            except Exception:
                continue
        except Exception:
            continue


def _pool_record_success(pool: Any | None, provider_name: str) -> None:
    if pool is None:
        return
    for attr in ("record_media_success", "record_success"):
        fn = getattr(pool, attr, None)
        if not callable(fn):
            continue
        try:
            fn(provider_name)
            return
        except Exception:
            continue


# ---------------------------------------------------------------------------
# Convenience entry point
# ---------------------------------------------------------------------------


def generate_media_with_fallback(
    request: MediaRequest,
    providers: Sequence[MediaProviderConfig | Mapping[str, Any]] | Mapping[str, Any],
    *,
    pool: Any | None = None,
    runner_fn: Callable[..., Any] | None = None,
) -> MediaResult:
    """Try healthy matching-modality providers in priority order with failover."""

    executor = MediaExecutor(runner_fn=runner_fn)
    configs = _normalize_providers(providers)
    return executor._run_fallback(request, configs, pool=pool)


__all__ = [
    "MediaModality",
    "MediaProviderConfig",
    "MediaProviderKind",
    "MediaRequest",
    "MediaResult",
    "MediaExecutor",
    "classify_media_error",
    "generate_media_with_fallback",
]
