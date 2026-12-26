"""Zero-token integration tests for v0.14 multimodal CLI commands."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from baton import discovery
from baton.assets import detect_binary_format, parse_image_dimensions
from baton.cli import main as cli_main
from baton.config import GlobalConfig, MediaProviderSpec, save_global_config


def _write_media_config(tmp_path: Path) -> Path:
    cfg_path = tmp_path / "config.yaml"
    save_global_config(
        GlobalConfig(
            media_providers={
                "local/flux": MediaProviderSpec(
                    modality="image", kind="mock", model="flux-pro"
                ),
                "local/wan": MediaProviderSpec(
                    modality="video", kind="mock", model="wan-2"
                ),
                "local/whisper": MediaProviderSpec(
                    modality="audio", kind="mock", model="whisper-1"
                ),
            }
        ),
        cfg_path,
    )
    return cfg_path


def test_cli_pool_modality_all_and_image_json(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    cfg_path = _write_media_config(tmp_path)
    monkeypatch.setenv("BATON_CONFIG_PATH", str(cfg_path))
    monkeypatch.setenv("BATON_POOL_STATE_PATH", str(tmp_path / "pool_state.json"))
    monkeypatch.setattr(
        discovery,
        "discover_local_ecosystem",
        lambda **kwargs: {
            "cli_providers": [],
            "desktop_harnesses": [],
        },
    )

    rc = cli_main(["pool", "--modality", "all", "--json"])
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    profiles = payload["profiles"]
    by_id = {p["profile_id"]: p for p in profiles}
    assert by_id["local/flux"]["modality"] == "image"
    assert by_id["local/wan"]["modality"] == "video"
    assert by_id["local/whisper"]["modality"] == "audio"
    assert {"image", "video", "audio"}.issubset(
        {p["modality"] for p in profiles}
    )

    rc = cli_main(["pool", "--modality", "image", "--json"])
    assert rc == 0
    image_payload = json.loads(capsys.readouterr().out)
    image_profiles = image_payload["profiles"]
    assert image_profiles
    assert all(p["modality"] == "image" for p in image_profiles)
    assert "local/flux" in {p["profile_id"] for p in image_profiles}

    # Default baton pool stays code-only / backward-compatible.
    rc = cli_main(["pool", "--json"])
    assert rc == 0
    default_payload = json.loads(capsys.readouterr().out)
    assert all(p["modality"] == "code" for p in default_payload["profiles"])


def test_cli_generate_and_verify_mock_png(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setenv("BATON_CONFIG_PATH", str(tmp_path / "config.yaml"))
    logo = tmp_path / "logo.png"

    rc = cli_main(
        [
            "generate",
            "cyberpunk logo",
            "--modality",
            "image",
            "--provider",
            "mock",
            "--out",
            str(logo),
            "--json",
        ]
    )
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["ok"] is True
    assert payload["provider"] == "mock"
    assert payload["modality"] == "image"
    assert payload["output_path"] == str(logo)
    assert logo.is_file()
    data = logo.read_bytes()
    assert detect_binary_format(data) == "png"
    assert parse_image_dimensions(data, "png") == (64, 64)

    rc = cli_main(
        ["verify-asset", str(logo), "--format", "png", "--json"]
    )
    assert rc == 0
    report = json.loads(capsys.readouterr().out)
    assert report["ok"] is True
    assert report["detected_format"] == "png"
    assert report["width"] == 64 and report["height"] == 64


def test_cli_generate_and_verify_mock_mp4(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setenv("BATON_CONFIG_PATH", str(tmp_path / "config.yaml"))
    promo = tmp_path / "promo.mp4"

    rc = cli_main(
        [
            "generate",
            "promo clip",
            "--modality",
            "video",
            "--provider",
            "mock",
            "--out",
            str(promo),
            "--json",
        ]
    )
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["ok"] is True
    assert payload["modality"] == "video"
    assert promo.is_file()
    assert detect_binary_format(promo.read_bytes()) == "mp4"

    rc = cli_main(["verify-asset", str(promo), "--format", "mp4"])
    assert rc == 0
    out = capsys.readouterr().out
    assert "OK" in out
    assert "format=mp4" in out


def test_cli_generate_unknown_provider_reports_failure(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setenv("BATON_CONFIG_PATH", str(tmp_path / "config.yaml"))
    out_path = tmp_path / "missing.png"
    rc = cli_main(
        [
            "generate",
            "no provider",
            "--provider",
            "does-not-exist",
            "--out",
            str(out_path),
            "--json",
        ]
    )
    assert rc == 1
    payload = json.loads(capsys.readouterr().out)
    assert payload["ok"] is False
    assert payload["error_kind"] == "NO_PROVIDER"
    assert not out_path.exists()


def test_generate_quota_failure_preserves_file_and_cools_agy(tmp_path, monkeypatch, capsys):
    from subprocess import CompletedProcess
    from baton import media
    from baton.pool import GlobalComputePool

    monkeypatch.setenv("BATON_CONFIG_PATH", str(tmp_path / "config.yaml"))
    monkeypatch.setenv("BATON_AGY_CMD", "fake-agy")
    out = tmp_path / "cabin.png"
    original = media._minimal_png(99, 99)
    out.write_bytes(original)
    calls = []

    def quota(cmd, **kwargs):
        calls.append(cmd)
        stream = json.dumps({"event": "result", "result": {"status": "ERROR", "error": "429 quota exceeded"}})
        return CompletedProcess(cmd, 0, stream, "")

    monkeypatch.setattr(media, "_default_runner", quota)
    for _ in range(2):
        assert cli_main(["generate", "cabin", "--out", str(out), "--json"]) == 1
        payload = json.loads(capsys.readouterr().out)
        assert payload["provider"] == "agy" and not payload["ok"]
        assert payload["error_kind"] == "QUOTA_COOLDOWN"
        assert out.read_bytes() == original
    assert len(calls) == 1
    assert "antigravity" in GlobalComputePool().get_status(["antigravity"])["cooldown"]


def test_generate_disabled_agy_cannot_be_reenabled_by_discovery(tmp_path, monkeypatch, capsys):
    from baton import media

    path = tmp_path / "config.yaml"
    save_global_config(GlobalConfig(
        antigravity_enabled=False,
        media_providers={"alias": MediaProviderSpec(modality="image", kind="agy_image")},
    ), path)
    monkeypatch.setenv("BATON_CONFIG_PATH", str(path))
    monkeypatch.setenv("BATON_AGY_CMD", "fake-agy")
    monkeypatch.setattr(media, "_default_runner", lambda *a, **kw: pytest.fail("agy disabled"))
    out = tmp_path / "test.png"
    for args in ([], ["--provider", "agy"], ["--provider", "alias"]):
        assert cli_main(["generate", "test", "--out", str(out), "--json", *args]) == 1
        assert json.loads(capsys.readouterr().out)["error_kind"] == "NO_PROVIDER"
        assert not out.exists()


def test_custom_media_cooldown_survives_code_updates_and_reset(tmp_path, monkeypatch, capsys):
    from subprocess import CompletedProcess
    from baton import media
    from baton.pool import GlobalComputePool

    path = tmp_path / "config.yaml"
    save_global_config(GlobalConfig(media_providers={
        "local/flux": MediaProviderSpec(modality="image", kind="cli", command=["fake", "{output}"])
    }), path)
    monkeypatch.setenv("BATON_CONFIG_PATH", str(path))
    calls = []

    def quota(cmd, **kwargs):
        calls.append(cmd)
        return CompletedProcess(cmd, 1, "", "429 rate limit")

    monkeypatch.setattr(media, "_default_runner", quota)
    args = ["generate", "test", "--provider", "local/flux", "--out", str(tmp_path / "test.png")]
    assert cli_main(args) == 1
    GlobalComputePool().record_success("codex")
    assert cli_main(args) == 1 and len(calls) == 1
    assert cli_main(["pool", "--modality", "all", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["media"]["local/flux"]["state"] == "COOLDOWN"
    GlobalComputePool().reset_model()
    assert not GlobalComputePool().media_is_cooling("local/flux")
