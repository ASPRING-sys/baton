"""Tests for baton.assets: binary header detection, verification, LFS, CLI."""

from __future__ import annotations

import os
import struct
import subprocess
import sys
import zlib
from pathlib import Path

import pytest

from baton.assets import (
    AssetReport,
    check_large_binaries,
    detect_binary_format,
    ensure_lfs_gitattributes,
    main,
    parse_image_dimensions,
    verify_asset,
)


def make_png(width: int = 64, height: int = 32) -> bytes:
    def chunk(tag: bytes, payload: bytes) -> bytes:
        crc = zlib.crc32(tag + payload) & 0xFFFFFFFF
        return struct.pack(">I", len(payload)) + tag + payload + struct.pack(">I", crc)

    ihdr = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    raw = b"".join(b"\x00" + b"\x00\x00\x00" * width for _ in range(height))
    return (
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", ihdr)
        + chunk(b"IDAT", zlib.compress(raw, 6))
        + chunk(b"IEND", b"")
    )


def make_jpeg(width: int = 64, height: int = 48) -> bytes:
    payload = (
        bytes([8])
        + struct.pack(">HH", height, width)
        + bytes([3, 1, 0x22, 0, 2, 0x11, 1, 3, 0x11, 1])
    )
    sof = b"\xff\xc0" + struct.pack(">H", len(payload) + 2) + payload
    return b"\xff\xd8" + sof + b"\xff\xd9"


def make_gif(width: int = 120, height: int = 90) -> bytes:
    return b"GIF89a" + struct.pack("<HH", width, height) + b"\x00\x00\x00;" + b"\x00" * 8


def make_webp_vp8(width: int = 320, height: int = 240) -> bytes:
    data = b"\x00\x00\x00" + b"\x9d\x01\x2a" + struct.pack("<HH", width, height)
    chunk = b"VP8 " + struct.pack("<I", len(data)) + data
    return b"RIFF" + struct.pack("<I", 4 + len(chunk)) + b"WEBP" + chunk


def make_webp_vp8l(width: int = 64, height: int = 32) -> bytes:
    bits = (width - 1) | ((height - 1) << 14)
    data = b"\x2f" + struct.pack("<I", bits)
    chunk = b"VP8L" + struct.pack("<I", len(data)) + data
    return b"RIFF" + struct.pack("<I", 4 + len(chunk)) + b"WEBP" + chunk


def make_webp_vp8x(width: int = 800, height: int = 600) -> bytes:
    data = (
        b"\x00"
        + b"\x00\x00\x00"
        + (width - 1).to_bytes(3, "little")
        + (height - 1).to_bytes(3, "little")
    )
    chunk = b"VP8X" + struct.pack("<I", len(data)) + data
    return b"RIFF" + struct.pack("<I", 4 + len(chunk)) + b"WEBP" + chunk


def make_mp4() -> bytes:
    payload = b"isom" + struct.pack(">I", 0x200) + b"isomiso2mp41"
    return struct.pack(">I", 8 + len(payload)) + b"ftyp" + payload


def make_webm() -> bytes:
    return b"\x1a\x45\xdf\xa3" + b"\x01" * 24


def make_wav() -> bytes:
    fmt = struct.pack("<HHIIHH", 1, 1, 16000, 32000, 2, 16)
    body = (
        b"WAVE"
        + b"fmt "
        + struct.pack("<I", len(fmt))
        + fmt
        + b"data"
        + struct.pack("<I", 8)
        + b"\x00" * 8
    )
    return b"RIFF" + struct.pack("<I", len(body)) + body


def make_svg() -> bytes:
    return b'<svg xmlns="http://www.w3.org/2000/svg" width="10" height="10"></svg>'


# ---------------------------------------------------------------------------
# format detection
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("data", "expected"),
    [
        (make_png(), "png"),
        (make_jpeg(), "jpeg"),
        (make_webp_vp8(), "webp"),
        (make_webp_vp8l(), "webp"),
        (make_webp_vp8x(), "webp"),
        (make_gif(), "gif"),
        (make_mp4(), "mp4"),
        (make_webm(), "webm"),
        (make_wav(), "wav"),
        (b"ID3\x03\x00\x00\x00\x00\x00\x00" + b"\x00" * 16, "mp3"),
        (b"\xff\xfb\x90\x00" + b"\x00" * 16, "mp3"),
        (make_svg(), "svg"),
        (b"this is definitely not media", "unknown"),
        (b"", "unknown"),
    ],
)
def test_detect_binary_format(data: bytes, expected: str) -> None:
    assert detect_binary_format(data) == expected


# ---------------------------------------------------------------------------
# dimension parsing
# ---------------------------------------------------------------------------


def test_png_dimensions_parsed_from_ihdr() -> None:
    data = make_png(320, 200)
    assert detect_binary_format(data) == "png"
    assert parse_image_dimensions(data, "png") == (320, 200)


def test_gif_dimensions_parsed_from_screen_descriptor() -> None:
    data = make_gif(120, 90)
    assert detect_binary_format(data) == "gif"
    assert parse_image_dimensions(data, "gif") == (120, 90)


def test_jpeg_dimensions_parsed_from_sof0_and_sof2() -> None:
    data = make_jpeg(64, 48)
    assert detect_binary_format(data) == "jpeg"
    assert parse_image_dimensions(data, "jpeg") == (64, 48)

    # Build a SOF2 (progressive) JPEG with an APP0 segment before it.
    app0 = b"\xff\xe0" + struct.pack(">H", 16) + b"JFIF\x00" + b"\x00" * 9
    payload = bytes([8]) + struct.pack(">HH", 33, 17) + bytes([3, 1, 0x22, 0, 2, 0x11, 1, 3, 0x11, 1])
    sof2 = b"\xff\xc2" + struct.pack(">H", len(payload) + 2) + payload
    progressive = b"\xff\xd8" + app0 + sof2 + b"\xff\xd9"
    assert parse_image_dimensions(progressive, "jpeg") == (17, 33)


def test_webp_dimensions_parsed_for_vp8_vp8l_vp8x() -> None:
    assert parse_image_dimensions(make_webp_vp8(320, 240), "webp") == (320, 240)
    assert parse_image_dimensions(make_webp_vp8l(64, 32), "webp") == (64, 32)
    assert parse_image_dimensions(make_webp_vp8x(800, 600), "webp") == (800, 600)


def test_truncated_headers_do_not_crash() -> None:
    assert parse_image_dimensions(b"\x89PNG\r\n\x1a\n", "png") == (None, None)
    assert parse_image_dimensions(b"GIF89a\x00", "gif") == (None, None)
    assert parse_image_dimensions(b"\xff\xd8\xff\xc0\x00", "jpeg") == (None, None)
    assert parse_image_dimensions(b"RIFF\x00\x00\x00\x00WEBPVP8 ", "webp") == (
        None,
        None,
    )


# ---------------------------------------------------------------------------
# verify_asset
# ---------------------------------------------------------------------------


def test_verify_asset_accepts_valid_png_and_rejects_mismatch(tmp_path: Path) -> None:
    path = tmp_path / "valid.png"
    path.write_bytes(make_png(128, 64))

    report = verify_asset(
        path,
        expected_format="png",
        min_width=64,
        min_height=32,
        max_bytes=10_000,
    )
    assert isinstance(report, AssetReport)
    assert report.ok is True
    assert report.detected_format == "png"
    assert report.width == 128
    assert report.height == 64
    assert report.errors == []

    mismatch = verify_asset(path, expected_format="jpeg")
    assert mismatch.ok is False
    assert mismatch.detected_format == "png"
    assert any("format mismatch" in err for err in mismatch.errors)


def test_verify_asset_rejects_corrupted_and_truncated_files(tmp_path: Path) -> None:
    tiny = tmp_path / "tiny.png"
    tiny.write_bytes(b"\x89PNG\r\n\x1a\n")
    tiny_report = verify_asset(tiny, expected_format="png", min_bytes=16)
    assert tiny_report.ok is False
    assert any("too small" in err for err in tiny_report.errors)

    truncated = tmp_path / "truncated.png"
    truncated.write_bytes(b"\x89PNG\r\n\x1a\n" + b"garbage" * 8)
    truncated_report = verify_asset(truncated, expected_format="png", min_width=1)
    assert truncated_report.ok is False
    assert truncated_report.detected_format == "png"
    assert any("width" in err for err in truncated_report.errors)

    garbage = tmp_path / "garbage.bin"
    garbage.write_bytes(b"\x00\x01\x02\x03" * 10)
    garbage_report = verify_asset(garbage)
    assert garbage_report.ok is False
    assert garbage_report.detected_format == "unknown"
    assert any("unrecognized" in err for err in garbage_report.errors)


def test_verify_asset_missing_and_size_bounds(tmp_path: Path) -> None:
    missing = verify_asset(tmp_path / "does-not-exist.png")
    assert missing.ok is False
    assert missing.size_bytes == 0
    assert any("not found" in err for err in missing.errors)

    path = tmp_path / "ok.png"
    path.write_bytes(make_png(16, 16))
    too_big = verify_asset(path, max_bytes=10)
    assert too_big.ok is False
    assert any("too large" in err for err in too_big.errors)

    too_narrow = verify_asset(path, min_width=32, min_height=1)
    assert too_narrow.ok is False
    assert any("width" in err for err in too_narrow.errors)


def test_verify_asset_handles_non_image_formats(tmp_path: Path) -> None:
    wav_path = tmp_path / "tone.wav"
    wav_path.write_bytes(make_wav())
    ok = verify_asset(wav_path, expected_format="wav", min_bytes=16)
    assert ok.ok is True
    assert ok.detected_format == "wav"

    mp4_path = tmp_path / "clip.mp4"
    mp4_path.write_bytes(make_mp4())
    mp4_report = verify_asset(mp4_path, expected_format="mp4", min_width=10)
    assert mp4_report.ok is False
    assert any("non-image" in err for err in mp4_report.errors)


# ---------------------------------------------------------------------------
# Git LFS helpers and large binary checks
# ---------------------------------------------------------------------------


def test_ensure_lfs_gitattributes_is_idempotent_and_preserves_entries(
    tmp_path: Path,
) -> None:
    attrs = tmp_path / ".gitattributes"
    attrs.write_text("*.png binary\n# keep this comment", encoding="utf-8")

    changed, path = ensure_lfs_gitattributes(tmp_path)
    assert changed is True
    assert path == attrs
    content = attrs.read_text(encoding="utf-8")
    assert "*.png binary" in content
    assert "# keep this comment" in content
    for pattern in ("*.mp4", "*.mov", "*.webm", "*.wav", "*.psd"):
        assert f"{pattern} filter=lfs diff=lfs merge=lfs -text" in content

    snapshot = attrs.read_text(encoding="utf-8")
    changed_again, _ = ensure_lfs_gitattributes(tmp_path)
    assert changed_again is False
    assert attrs.read_text(encoding="utf-8") == snapshot
    assert snapshot.count("*.mp4 filter=lfs") == 1


def test_ensure_lfs_gitattributes_supports_custom_patterns(tmp_path: Path) -> None:
    changed, path = ensure_lfs_gitattributes(
        tmp_path, patterns=("*.bin", "*.mp4")
    )
    assert changed is True
    lines = path.read_text(encoding="utf-8").splitlines()
    assert lines == [
        "*.bin filter=lfs diff=lfs merge=lfs -text",
        "*.mp4 filter=lfs diff=lfs merge=lfs -text",
    ]
    changed_again, _ = ensure_lfs_gitattributes(tmp_path, patterns=("*.bin",))
    assert changed_again is False


def test_check_large_binaries_flags_only_oversized_files(tmp_path: Path) -> None:
    small = tmp_path / "small.bin"
    small.write_bytes(b"x" * 10)
    big = tmp_path / "big.mp4"
    big.write_bytes(b"y" * 100)
    missing = tmp_path / "missing.mp4"

    flagged = check_large_binaries(
        [small, big, missing], warn_threshold_bytes=50
    )
    assert len(flagged) == 1
    entry = flagged[0]
    assert entry["path"] == str(big)
    assert entry["size_bytes"] == 100
    assert entry["threshold_bytes"] == 50
    assert "LFS" in entry["message"]

    assert check_large_binaries([small], warn_threshold_bytes=50) == []


# ---------------------------------------------------------------------------
# CLI entry point
# ---------------------------------------------------------------------------


def _cli_env() -> dict[str, str]:
    env = dict(os.environ)
    src = str(Path(__file__).resolve().parents[1] / "src")
    existing = env.get("PYTHONPATH", "")
    env["PYTHONPATH"] = src + (os.pathsep + existing if existing else "")
    return env


def test_cli_exit_codes_pass_and_fail(tmp_path: Path) -> None:
    png = tmp_path / "asset.png"
    png.write_bytes(make_png(128, 96))

    ok_proc = subprocess.run(
        [
            sys.executable,
            "-m",
            "baton.assets",
            str(png),
            "--format",
            "png",
            "--min-width",
            "64",
        ],
        capture_output=True,
        text=True,
        env=_cli_env(),
        cwd=str(tmp_path),
        check=False,
    )
    assert ok_proc.returncode == 0, ok_proc.stdout + ok_proc.stderr
    assert "OK" in ok_proc.stdout
    assert "128x96" in ok_proc.stdout

    fail_proc = subprocess.run(
        [
            sys.executable,
            "-m",
            "baton.assets",
            str(png),
            "--format",
            "png",
            "--min-width",
            "1000",
        ],
        capture_output=True,
        text=True,
        env=_cli_env(),
        cwd=str(tmp_path),
        check=False,
    )
    assert fail_proc.returncode == 1
    assert "FAIL" in fail_proc.stdout

    mismatch_proc = subprocess.run(
        [
            sys.executable,
            "-m",
            "baton.assets",
            str(png),
            "--format",
            "jpeg",
        ],
        capture_output=True,
        text=True,
        env=_cli_env(),
        cwd=str(tmp_path),
        check=False,
    )
    assert mismatch_proc.returncode == 1


def test_main_in_process_and_json_output(tmp_path: Path, capsys) -> None:
    wav = tmp_path / "tone.wav"
    wav.write_bytes(make_wav())
    code = main([str(wav), "--format", "wav", "--json"])
    assert code == 0
    captured = capsys.readouterr()
    assert '"detected_format": "wav"' in captured.out

    assert main([str(tmp_path / "missing.png")]) == 1
