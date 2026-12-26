"""Tests for baton.media: offline mock, CLI, HTTP, agy, failover, key safety."""

from __future__ import annotations

import base64
import json
import struct
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import pytest

from baton.assets import detect_binary_format, parse_image_dimensions
from baton.media import (
    MediaExecutor,
    MediaProviderConfig,
    MediaRequest,
    classify_media_error,
    generate_media_with_fallback,
)
from baton.pool import GlobalComputePool


def _png_bytes() -> bytes:
    from baton.media import _minimal_png

    return _minimal_png(1, 1)


class RecordingRunner:
    """Fake subprocess runner that records invocations."""

    def __init__(self, handler=None) -> None:
        self.calls: list[dict[str, Any]] = []
        self.handler = handler

    def __call__(
        self,
        cmd=None,
        stdin_text=None,
        timeout_s=None,
        env=None,
        cwd=None,
    ):
        self.calls.append(
            {
                "cmd": list(cmd or []),
                "stdin_text": stdin_text,
                "timeout_s": timeout_s,
                "env": env,
                "cwd": cwd,
            }
        )
        if self.handler is not None:
            return self.handler(cmd, stdin_text)
        return SimpleNamespace(returncode=0, stdout="", stderr="")


# ---------------------------------------------------------------------------
# mock provider
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("modality", "fmt"),
    [("image", "png"), ("video", "mp4"), ("audio", "wav")],
)
def test_mock_provider_writes_valid_offline_media(
    tmp_path: Path, modality: str, fmt: str
) -> None:
    out = tmp_path / "nested" / f"out.{fmt}"
    request = MediaRequest(
        modality=modality, prompt="a test asset", output_path=out, provider="mock"
    )
    result = generate_media_with_fallback(
        request, [{"name": "mock", "kind": "mock"}]
    )
    assert result.ok is True
    assert result.provider == "mock"
    assert result.modality == modality
    assert result.bytes_written == out.stat().st_size > 0
    assert result.error_kind is None
    data = out.read_bytes()
    assert detect_binary_format(data) == fmt
    if modality == "image":
        assert parse_image_dimensions(data, "png") == (64, 64)
    elif modality == "video":
        assert data[4:8] == b"ftyp"
    else:
        assert data[:4] == b"RIFF" and data[8:12] == b"WAVE"


# ---------------------------------------------------------------------------
# cli provider
# ---------------------------------------------------------------------------


def test_cli_provider_substitutes_template_placeholders(tmp_path: Path) -> None:
    out = tmp_path / "cli-out.bin"

    def handler(cmd, _stdin):
        payload = _png_bytes()
        Path(cmd[-1]).write_bytes(payload)
        return SimpleNamespace(returncode=0, stdout="done", stderr="")

    runner = RecordingRunner(handler)
    executor = MediaExecutor(runner_fn=runner)
    request = MediaRequest(
        modality="image",
        prompt="a red fox",
        output_path=out,
        model="my-model",
    )
    provider = MediaProviderConfig(
        name="my-cli",
        kind="cli",
        command=[
            "media-cli",
            "--prompt",
            "{prompt}",
            "--model",
            "{model}",
            "--modality",
            "{modality}",
            "{output}",
        ],
        timeout_s=33,
    )
    result = executor.execute(request, provider)
    assert result.ok is True
    assert result.bytes_written == out.stat().st_size == len(_png_bytes())
    call = runner.calls[0]
    assert call["cmd"][:-1] == [
        "media-cli",
        "--prompt",
        "a red fox",
        "--model",
        "my-model",
        "--modality",
        "image",
    ]
    staged = Path(call["cmd"][-1])
    assert staged.name == out.name and staged != out and not staged.exists()
    assert call["timeout_s"] == 33


def test_cli_provider_real_subprocess_and_missing_output(tmp_path: Path) -> None:
    out = tmp_path / "real.bin"
    from baton.media import _minimal_wav

    audio = _minimal_wav()
    script = (
        "import base64, pathlib, sys; "
        f"pathlib.Path(sys.argv[1]).write_bytes(base64.b64decode({base64.b64encode(audio)!r}))"
    )
    request = MediaRequest(modality="audio", prompt="tone", output_path=out)
    executor = MediaExecutor()
    ok = executor.execute(
        request,
        {
            "name": "py-cli",
            "kind": "cli",
            "command": [sys.executable, "-c", script, "{output}"],
        },
    )
    assert ok.ok is True
    assert out.read_bytes() == audio

    skipped = tmp_path / "not-created.bin"
    noop = executor.execute(
        MediaRequest(modality="audio", prompt="x", output_path=skipped),
        {
            "name": "noop-cli",
            "kind": "cli",
            "command": [sys.executable, "-c", "pass"],
        },
    )
    assert noop.ok is False
    assert noop.error_kind == "TASK_ERROR"
    assert "did not create output file" in noop.error_message


# ---------------------------------------------------------------------------
# http_openai_image provider
# ---------------------------------------------------------------------------


def test_openai_image_provider_decodes_b64_json(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    secret = "sk-test-secret-key-12345"
    monkeypatch.setenv("TEST_IMAGE_API_KEY", secret)
    png = _png_bytes()
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(
            200,
            json={
                "created": 1,
                "data": [{"b64_json": base64.b64encode(png).decode("ascii")}],
            },
        )

    out = tmp_path / "openai.png"
    request = MediaRequest(
        modality="image",
        prompt="a lighthouse at dusk",
        output_path=out,
        aspect_ratio="16:9",
    )
    executor = MediaExecutor(transport=httpx.MockTransport(handler))
    provider = MediaProviderConfig(
        name="openai-images",
        kind="http_openai_image",
        base_url="https://api.example.test/v1",
        api_key_env="TEST_IMAGE_API_KEY",
        model="gpt-image-1",
    )
    result = executor.execute(request, provider)
    assert result.ok is True
    assert out.read_bytes() == png
    assert result.bytes_written == len(png)
    assert len(seen) == 1
    http_request = seen[0]
    assert str(http_request.url) == "https://api.example.test/v1/images/generations"
    assert http_request.headers["authorization"] == f"Bearer {secret}"
    body = json.loads(http_request.content)
    assert body["prompt"] == "a lighthouse at dusk"
    assert body["model"] == "gpt-image-1"
    assert body["aspect_ratio"] == "16:9"
    # The API key must never appear in the result payload.
    assert secret not in result.model_dump_json()


def test_openai_image_provider_downloads_url_payload(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("TEST_IMAGE_API_KEY", "sk-url-secret")
    png = _png_bytes()
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        if request.method == "POST":
            return httpx.Response(
                200,
                json={"data": [{"url": "https://cdn.example.test/asset.png"}]},
            )
        assert str(request.url) == "https://cdn.example.test/asset.png"
        return httpx.Response(200, content=png, headers={"content-type": "image/png"})

    out = tmp_path / "downloaded.png"
    executor = MediaExecutor(transport=httpx.MockTransport(handler))
    result = executor.execute(
        MediaRequest(modality="image", prompt="cat", output_path=out),
        {
            "name": "openai",
            "kind": "http_openai_image",
            "endpoint": "https://api.example.test/v1/images/generations",
            "api_key_env": "TEST_IMAGE_API_KEY",
        },
    )
    assert result.ok is True
    assert out.read_bytes() == png
    assert [r.method for r in requests] == ["POST", "GET"]


def test_openai_image_provider_redacts_key_on_quota_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    secret = "sk-super-secret-leak-check"
    monkeypatch.setenv("TEST_IMAGE_API_KEY", secret)

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            429,
            json={
                "error": {
                    "message": f"rate limit exceeded for key {secret}",
                    "type": "insufficient_quota",
                }
            },
        )

    out = tmp_path / "never.png"
    executor = MediaExecutor(transport=httpx.MockTransport(handler))
    result = executor.execute(
        MediaRequest(modality="image", prompt="x", output_path=out),
        {
            "name": "openai",
            "kind": "http_openai_image",
            "base_url": "https://api.example.test/v1",
            "api_key_env": "TEST_IMAGE_API_KEY",
        },
    )
    assert result.ok is False
    assert result.error_kind == "QUOTA_COOLDOWN"
    assert secret not in result.error_message
    assert secret not in result.model_dump_json()
    assert "***" in result.error_message
    assert not out.exists()


# ---------------------------------------------------------------------------
# http_generic provider
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("response_style", ["base64", "raw"])
def test_http_generic_provider_saves_payload(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, response_style: str
) -> None:
    secret = "generic-secret-key"
    monkeypatch.setenv("GENERIC_API_KEY", secret)
    png = _png_bytes()
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        if response_style == "base64":
            return httpx.Response(
                200,
                json={"data": base64.b64encode(png).decode("ascii")},
            )
        return httpx.Response(
            200, content=png, headers={"content-type": "application/octet-stream"}
        )

    out = tmp_path / f"generic-{response_style}.png"
    request = MediaRequest(
        modality="image",
        prompt="mountain lake",
        output_path=out,
        model="generic-model",
        aspect_ratio="1:1",
        extra={"seed": 42},
    )
    executor = MediaExecutor(transport=httpx.MockTransport(handler))
    result = executor.execute(
        request,
        {
            "name": "generic",
            "kind": "http_generic",
            "endpoint": "https://vendor.example.test/generate",
            "api_key_env": "GENERIC_API_KEY",
            "api_key_header": "X-API-Key",
        },
    )
    assert result.ok is True
    assert out.read_bytes() == png
    sent = seen[0]
    assert sent.headers["x-api-key"] == secret
    body = json.loads(sent.content)
    assert body["prompt"] == "mountain lake"
    assert body["model"] == "generic-model"
    assert body["modality"] == "image"
    assert body["aspect_ratio"] == "1:1"
    assert body["seed"] == 42
    assert secret not in result.model_dump_json()


# ---------------------------------------------------------------------------
# agy_image provider
# ---------------------------------------------------------------------------


def test_agy_image_command_construction(tmp_path: Path) -> None:
    out = tmp_path / "agy-out.png"
    payload = _png_bytes()

    def handler(cmd, _stdin):
        prompt = json.loads(_stdin)["message"]["content"]
        staged = Path(prompt.split("exact absolute path: ")[1].splitlines()[0])
        assert staged.is_absolute() and staged != out
        staged.write_bytes(payload)
        return SimpleNamespace(returncode=0, stdout='{"status":"SUCCESS","response":"done"}', stderr="")

    runner = RecordingRunner(handler)
    executor = MediaExecutor(runner_fn=runner)
    provider = MediaProviderConfig(
        name="agy",
        kind="agy_image",
        agy_cmd="agy-bin",
        model="gemini-image-pro",
    )
    request = MediaRequest(
        modality="image",
        prompt="a watercolor dragon",
        output_path=out,
        aspect_ratio="4:3",
    )
    result = executor.execute(request, provider)
    assert result.ok is True
    assert out.read_bytes() == payload
    call = runner.calls[0]
    cmd = call["cmd"]
    assert cmd[:7] == [
        "agy-bin",
        "--input-format",
        "stream-json",
        "--output-format",
        "stream-json",
        "--mode",
        "auto",
    ]
    assert cmd[7:] == ["--model", "gemini-image-pro"]
    envelope = json.loads(call["stdin_text"].strip())
    assert envelope["event"] == "user"
    content = envelope["message"]["content"]
    assert "generate_image" in content
    assert out.name in content and str(out) not in content
    assert "a watercolor dragon" in content


# ---------------------------------------------------------------------------
# error classification and quota failover
# ---------------------------------------------------------------------------


def test_classify_media_error_taxonomy() -> None:
    assert classify_media_error(0, "fine") == "OK"
    assert classify_media_error(200, "fine") == "OK"
    assert classify_media_error(429, "slow down") == "QUOTA_COOLDOWN"
    assert classify_media_error(1, "insufficient_quota") == "QUOTA_COOLDOWN"
    assert classify_media_error(503, "service unavailable") == "TRANSIENT_NETWORK"
    assert classify_media_error(400, "bad request") == "TASK_ERROR"
    assert classify_media_error(404, "model_not_found") == "MODEL_DEPRECATED"
    assert (
        classify_media_error(
            1, "daily generation cap reached", extra_patterns=[r"daily generation cap"]
        )
        == "QUOTA_COOLDOWN"
    )


def test_quota_wall_fails_over_to_next_provider_and_records_pool(
    tmp_path: Path,
) -> None:
    pool = GlobalComputePool(state_path=tmp_path / "pool_state.json")
    calls: list[list[str]] = []

    def handler(cmd, _stdin):
        if cmd[0] == "b-provider":
            Path(cmd[-1]).write_bytes(_png_bytes())
            return SimpleNamespace(returncode=0, stdout="", stderr="")
        calls.append(list(cmd))
        return SimpleNamespace(
            returncode=1,
            stdout="",
            stderr="HTTP 429 Too Many Requests: quota exceeded, retry after 1 hour",
        )

    runner = RecordingRunner(handler)
    providers = [
        {
            "name": "antigravity",
            "kind": "cli",
            "priority": 0,
            "modalities": ["image"],
            "command": ["a-provider", "{prompt}"],
        },
        {
            "name": "dsh",
            "kind": "cli",
            "command": ["b-provider", "{output}"],
            "priority": 1,
            "modalities": ["image"],
        },
    ]
    out = tmp_path / "failover.png"
    request = MediaRequest(modality="image", prompt="retry me", output_path=out)
    result = generate_media_with_fallback(
        request, providers, pool=pool, runner_fn=runner
    )
    assert result.ok is True
    assert result.provider == "dsh"
    assert len(calls) == 1
    assert detect_binary_format(out.read_bytes()) == "png"

    status = pool.get_status(["antigravity"])["models"]["antigravity"]
    assert status["state"] == "COOLDOWN"
    assert status["failure_count"] == 1

    # A second request should skip the cooling-down provider entirely.
    out2 = tmp_path / "failover-2.png"
    result2 = generate_media_with_fallback(
        MediaRequest(modality="image", prompt="again", output_path=out2),
        providers,
        pool=pool,
        runner_fn=runner,
    )
    assert result2.ok is True
    assert result2.provider == "dsh"
    assert len(calls) == 1


def test_fallback_filters_modality_and_reports_no_provider(tmp_path: Path) -> None:
    out = tmp_path / "audio.wav"
    request = MediaRequest(modality="audio", prompt="sound", output_path=out)
    result = generate_media_with_fallback(
        request,
        [
            {"name": "img-only", "kind": "mock", "modalities": ["image"]},
            {"name": "vid-only", "kind": "mock", "modalities": ["video"]},
        ],
    )
    assert result.ok is False
    assert result.error_kind == "NO_PROVIDER"
    assert not out.exists()


def test_fallback_returns_last_failure_when_all_providers_fail(
    tmp_path: Path,
) -> None:
    def always_quota(cmd, _stdin):
        return SimpleNamespace(returncode=1, stdout="", stderr="429 rate limit")

    runner = RecordingRunner(always_quota)
    result = generate_media_with_fallback(
        MediaRequest(modality="image", prompt="x", output_path=tmp_path / "x.png"),
        [
            {"name": "p1", "kind": "cli", "command": ["a"], "modalities": ["image"]},
            {"name": "p2", "kind": "cli", "command": ["b"], "modalities": ["image"]},
        ],
        runner_fn=runner,
    )
    assert result.ok is False
    assert result.provider == "p2"
    assert result.error_kind == "QUOTA_COOLDOWN"
    assert len(runner.calls) == 2


def test_missing_api_key_env_reports_error_without_secret(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("ABSENT_MEDIA_KEY", raising=False)
    executor = MediaExecutor()
    result = executor.execute(
        MediaRequest(modality="image", prompt="x", output_path=tmp_path / "x.png"),
        {
            "name": "openai",
            "kind": "http_openai_image",
            "api_key_env": "ABSENT_MEDIA_KEY",
        },
    )
    assert result.ok is False
    assert "ABSENT_MEDIA_KEY" in result.error_message
    assert result.error_kind == "TASK_ERROR"

@pytest.mark.parametrize("mode", ["noop", "wrong_modality", "partial", "wrong_extension"])
def test_failed_output_never_replaces_existing_file(tmp_path: Path, mode: str) -> None:
    from baton.media import _minimal_wav

    out = tmp_path / ("asset.jpg" if mode == "wrong_extension" else "asset.png")
    original = _png_bytes()
    out.write_bytes(original)

    def handler(cmd, _stdin):
        staged = Path(cmd[-1])
        assert staged != out and not staged.exists()
        if mode == "wrong_modality":
            staged.write_bytes(_minimal_wav())
        if mode == "wrong_extension":
            staged.write_bytes(_png_bytes())
        if mode == "partial":
            staged.write_bytes(original[:-15])
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    result = MediaExecutor(runner_fn=RecordingRunner(handler)).execute(
        MediaRequest(modality="image", prompt="test", output_path=out),
        {"name": "local", "kind": "cli", "command": ["generate", "{output}"]},
    )
    assert not result.ok and result.error_kind == "TASK_ERROR"
    assert result.bytes_written == 0 and result.output_path == str(out)
    assert out.read_bytes() == original and list(tmp_path.iterdir()) == [out]


def test_invalid_http_asset_retries_before_publish(tmp_path: Path) -> None:
    out = tmp_path / "scene.png"
    out.write_bytes(b"original")

    def handler(request):
        assert out.read_bytes() == b"original"
        body = b"invalid output" if request.url.path == "/first" else _png_bytes()
        return httpx.Response(200, content=body)

    providers = [
        {"name": name, "kind": "http_generic", "endpoint": f"https://media.test/{name}"}
        for name in ["first", "second"]
    ]
    result = MediaExecutor(providers, transport=httpx.MockTransport(handler)).execute(
        MediaRequest(modality="image", prompt="test", output_path=out)
    )
    assert result.ok and result.provider == "second"
    assert result.verification.ok and result.verification.path == str(out)
    assert out.read_bytes() == _png_bytes()


def test_no_implicit_mock_even_under_an_alias(tmp_path: Path) -> None:
    out = tmp_path / "test.png"
    result = generate_media_with_fallback(
        MediaRequest(modality="image", prompt="test", output_path=out),
        [{"name": "offline", "kind": "mock"}],
    )
    assert result.error_kind == "NO_PROVIDER" and not out.exists()


def test_replace_failure_keeps_old_asset_and_cleans_staging(tmp_path, monkeypatch):
    out = tmp_path / "existing.png"
    out.write_bytes(b"previous content")

    def locked(self, target):
        assert self.parent.parent == tmp_path and target == out
        raise PermissionError("destination in use")

    monkeypatch.setattr(Path, "replace", locked)
    result = MediaExecutor().execute(
        MediaRequest(modality="image", prompt="test", output_path=out),
        {"name": "mock", "kind": "mock"},
    )
    assert not result.ok and result.error_kind == "TASK_ERROR"
    assert out.read_bytes() == b"previous content"
    assert list(tmp_path.iterdir()) == [out]


def test_directory_target_does_not_invoke_provider(tmp_path):
    runner = RecordingRunner()
    result = MediaExecutor(runner_fn=runner).execute(
        MediaRequest(modality="image", prompt="test", output_path=tmp_path),
        {"name": "cli", "kind": "cli", "command": ["generate", "{output}"]},
    )
    assert not result.ok and result.error_kind == "TASK_ERROR"
    assert not runner.calls
