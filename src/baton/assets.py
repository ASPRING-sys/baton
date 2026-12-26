"""Zero-dependency binary asset verification and Git LFS helpers (v0.14).

Pure-Python header inspection for common image/video/audio formats. No Pillow
or ffprobe required. Usable as a library or as a CLI:

    python -m baton.assets <path> --format png --min-width 64
"""

from __future__ import annotations

import argparse
import json
import struct
import sys
import zlib
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from pydantic import BaseModel, ConfigDict, Field

_PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"
_EBML_MAGIC = b"\x1a\x45\xdf\xa3"
_SOF_MARKERS = frozenset(
    {0xC0, 0xC1, 0xC2, 0xC3, 0xC5, 0xC6, 0xC7, 0xC9, 0xCA, 0xCB, 0xCD, 0xCE, 0xCF}
)

_FORMAT_ALIASES = {
    "jpg": "jpeg",
    "jpe": "jpeg",
    "jfif": "jpeg",
    "m4v": "mp4",
    "mp4v": "mp4",
    "mov": "mp4",
    "mpeg": "mp4",
    "webp": "webp",
    "webm": "webm",
    "mkv": "webm",
}

_IMAGE_FORMATS = frozenset({"png", "jpeg", "gif", "webp"})


_MODALITY_FORMATS = {
    "image": _IMAGE_FORMATS | {"svg"},
    "video": {"mp4", "webm"},
    "audio": {"wav", "mp3"},
}


class AssetReport(BaseModel):
    """Result of inspecting a single media asset."""

    model_config = ConfigDict(extra="ignore")

    ok: bool
    path: str
    detected_format: str
    size_bytes: int
    width: int | None = None
    height: int | None = None
    errors: list[str] = Field(default_factory=list)


def _normalize_format(value: str | None) -> str | None:
    if value is None:
        return None
    normalized = str(value).strip().lower().lstrip(".")
    return _FORMAT_ALIASES.get(normalized, normalized)


def detect_binary_format(data: bytes) -> str:
    """Detect a media file format purely from its magic bytes/header."""

    if not isinstance(data, (bytes, bytearray)):
        return "unknown"
    raw = bytes(data)
    if raw.startswith(_PNG_SIGNATURE):
        return "png"
    if raw.startswith(b"\xff\xd8\xff"):
        return "jpeg"
    if len(raw) >= 12 and raw[:4] == b"RIFF" and raw[8:12] == b"WEBP":
        return "webp"
    if raw.startswith((b"GIF87a", b"GIF89a")):
        return "gif"
    if len(raw) >= 8 and raw[4:8] == b"ftyp":
        return "mp4"
    if raw.startswith(_EBML_MAGIC):
        return "webm"
    if len(raw) >= 12 and raw[:4] == b"RIFF" and raw[8:12] == b"WAVE":
        return "wav"
    if raw.startswith(b"ID3"):
        return "mp3"
    if len(raw) >= 2 and raw[0] == 0xFF and (raw[1] & 0xE0) == 0xE0:
        # MPEG audio sync word (covers 0xFFFB / 0xFFF3 / 0xFFFA ...).
        return "mp3"
    head = raw[:2048].decode("utf-8", errors="ignore").lstrip("\ufeff \t\r\n").lower()
    if head.startswith("<svg") or (head.startswith("<?xml") and "<svg" in head):
        return "svg"
    return "unknown"


def _parse_png_dimensions(data: bytes) -> tuple[int | None, int | None]:
    if len(data) < 24 or not data.startswith(_PNG_SIGNATURE):
        return None, None
    # First chunk must be IHDR: length(4) + type(4) + width(4) + height(4).
    if data[12:16] != b"IHDR":
        return None, None
    chunk_len = int.from_bytes(data[8:12], "big")
    if chunk_len < 8:
        return None, None
    width, height = struct.unpack_from(">II", data, 16)
    if width <= 0 or height <= 0:
        return None, None
    return width, height


def _parse_gif_dimensions(data: bytes) -> tuple[int | None, int | None]:
    if len(data) < 10 or not data.startswith((b"GIF87a", b"GIF89a")):
        return None, None
    width, height = struct.unpack_from("<HH", data, 6)
    if width <= 0 or height <= 0:
        return None, None
    return width, height


def _parse_jpeg_dimensions(data: bytes) -> tuple[int | None, int | None]:
    if len(data) < 4 or not data.startswith(b"\xff\xd8"):
        return None, None
    pos = 2
    length = len(data)
    while pos < length:
        if data[pos] != 0xFF:
            pos += 1
            continue
        # Skip fill bytes.
        while pos < length and data[pos] == 0xFF:
            pos += 1
        if pos >= length:
            break
        marker = data[pos]
        pos += 1
        if marker == 0x00 or marker == 0xD8 or 0xD0 <= marker <= 0xD7:
            continue
        if marker == 0xD9:  # EOI
            break
        if pos + 2 > length:
            break
        seg_len = int.from_bytes(data[pos : pos + 2], "big")
        if seg_len < 2:
            break
        if marker in _SOF_MARKERS:
            if pos + 7 > length:
                break
            # pos+0..1 = seg_len, pos+2 = precision, pos+3..4 height, pos+5..6 width
            height = int.from_bytes(data[pos + 3 : pos + 5], "big")
            width = int.from_bytes(data[pos + 5 : pos + 7], "big")
            if width <= 0 or height <= 0:
                return None, None
            return width, height
        if marker == 0xDA:  # SOS: entropy-coded data follows
            break
        pos += seg_len
    return None, None


def _parse_webp_dimensions(data: bytes) -> tuple[int | None, int | None]:
    if len(data) < 20 or data[:4] != b"RIFF" or data[8:12] != b"WEBP":
        return None, None
    fourcc = data[12:16]
    if fourcc == b"VP8X":
        if len(data) < 30:
            return None, None
        width = 1 + int.from_bytes(data[24:27], "little")
        height = 1 + int.from_bytes(data[27:30], "little")
        return width, height
    if fourcc == b"VP8L":
        if len(data) < 25 or data[20] != 0x2F:
            return None, None
        bits = int.from_bytes(data[21:25], "little")
        width = 1 + (bits & 0x3FFF)
        height = 1 + ((bits >> 14) & 0x3FFF)
        return width, height
    if fourcc == b"VP8 ":
        if len(data) < 30:
            return None, None
        if data[23:26] != b"\x9d\x01\x2a":
            return None, None
        width = int.from_bytes(data[26:28], "little") & 0x3FFF
        height = int.from_bytes(data[28:30], "little") & 0x3FFF
        if width <= 0 or height <= 0:
            return None, None
        return width, height
    return None, None


def parse_image_dimensions(
    data: bytes, fmt: str
) -> tuple[int | None, int | None]:
    """Parse exact ``(width, height)`` from PNG/GIF/JPEG/WebP binary headers."""

    if not isinstance(data, (bytes, bytearray)):
        return None, None
    raw = bytes(data)
    normalized = _normalize_format(fmt) or ""
    if normalized == "png":
        return _parse_png_dimensions(raw)
    if normalized == "gif":
        return _parse_gif_dimensions(raw)
    if normalized == "jpeg":
        return _parse_jpeg_dimensions(raw)
    if normalized == "webp":
        return _parse_webp_dimensions(raw)
    return None, None


def _complete_png(data: bytes) -> bool:
    """Check chunk boundaries and CRCs without decoding untrusted pixel data."""
    offset = len(_PNG_SIGNATURE)
    has_pixels = False
    while offset + 12 <= len(data):
        size, kind = struct.unpack_from(">I4s", data, offset)
        if offset == len(_PNG_SIGNATURE) and (kind != b"IHDR" or size != 13):
            return False
        end = offset + 8 + size
        if end + 4 > len(data):
            return False
        crc = struct.unpack_from(">I", data, end)[0]
        if zlib.crc32(memoryview(data)[offset + 4:end]) != crc:
            return False
        if kind == b"IEND":
            return has_pixels and size == 0
        if kind == b"IDAT" and size:
            has_pixels = True
        offset = end + 4
    return False


def verify_asset(
    path: Path | str,
    *,
    expected_format: str | None = None,
    expected_modality: str | None = None,
    min_bytes: int = 16,
    max_bytes: int | None = None,
    min_width: int | None = None,
    min_height: int | None = None,
) -> AssetReport:
    """Validate existence, size bounds, format match, and minimum dimensions."""

    asset_path = Path(path)
    errors: list[str] = []
    if not asset_path.exists():
        return AssetReport(
            ok=False,
            path=str(asset_path),
            detected_format="unknown",
            size_bytes=0,
            errors=[f"file not found: {asset_path}"],
        )
    if not asset_path.is_file():
        return AssetReport(
            ok=False,
            path=str(asset_path),
            detected_format="unknown",
            size_bytes=0,
            errors=[f"not a regular file: {asset_path}"],
        )
    try:
        data = asset_path.read_bytes()
    except OSError as exc:
        return AssetReport(
            ok=False,
            path=str(asset_path),
            detected_format="unknown",
            size_bytes=0,
            errors=[f"failed to read file: {exc}"],
        )

    size = len(data)
    detected = detect_binary_format(data)
    if detected == "unknown":
        errors.append("unrecognized or corrupted binary format")
    if size < max(0, int(min_bytes)):
        errors.append(f"file too small: {size} bytes < min_bytes {min_bytes}")
    if max_bytes is not None and size > int(max_bytes):
        errors.append(f"file too large: {size} bytes > max_bytes {max_bytes}")

    if expected_modality is not None:
        if detected == "png" and not _complete_png(data):
            errors.append("incomplete or corrupt PNG chunks")
        if detected not in _MODALITY_FORMATS[expected_modality]:
            errors.append(f"expected {expected_modality} asset, detected {detected}")
        # Allow neutral extensions such as .bin, but never mislabel known formats.
        suffix = _normalize_format(asset_path.suffix)
        if expected_format is None and any(suffix in group for group in _MODALITY_FORMATS.values()):
            expected_format = suffix
    expected = _normalize_format(expected_format)
    if expected is not None and detected != expected:
        errors.append(
            f"format mismatch: detected {detected!r}, expected {expected!r}"
        )

    width: int | None = None
    height: int | None = None
    if detected in _IMAGE_FORMATS:
        width, height = parse_image_dimensions(data, detected)
        if expected_modality and (not width or not height):
            errors.append("invalid or unreadable image dimensions")
        if min_width is not None and (width is None or width < int(min_width)):
            errors.append(
                f"width too small or unreadable: {width} < min_width {min_width}"
            )
        if min_height is not None and (height is None or height < int(min_height)):
            errors.append(
                f"height too small or unreadable: {height} < min_height {min_height}"
            )
    else:
        if min_width is not None:
            errors.append(
                f"cannot verify min_width for non-image format {detected!r}"
            )
        if min_height is not None:
            errors.append(
                f"cannot verify min_height for non-image format {detected!r}"
            )

    return AssetReport(
        ok=not errors,
        path=str(asset_path),
        detected_format=detected,
        size_bytes=size,
        width=width,
        height=height,
        errors=errors,
    )


def _lfs_line(pattern: str) -> str:
    return f"{pattern} filter=lfs diff=lfs merge=lfs -text"


def ensure_lfs_gitattributes(
    repo_root: Path | str,
    *,
    patterns: Sequence[str] = ("*.mp4", "*.mov", "*.webm", "*.wav", "*.psd"),
) -> tuple[bool, Path]:
    """Non-destructively add Git LFS tracking lines to ``.gitattributes``.

    Returns ``(changed, gitattributes_path)``. Existing entries are preserved
    and repeated calls are idempotent.
    """

    root = Path(repo_root)
    attr_path = root / ".gitattributes"
    existing = ""
    if attr_path.exists():
        try:
            existing = attr_path.read_text(encoding="utf-8")
        except OSError:
            existing = ""
    lines = existing.splitlines()
    tracked: set[tuple[str, bool]] = set()
    for line in lines:
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        fields = stripped.split()
        if not fields:
            continue
        tracked.add((fields[0], "filter=lfs" in fields[1:]))

    additions: list[str] = []
    for pattern in patterns:
        key = (str(pattern), True)
        if key in tracked:
            continue
        # If the exact LFS line already exists anywhere, skip.
        line = _lfs_line(str(pattern))
        if line in lines:
            continue
        additions.append(line)
        tracked.add(key)

    if not additions:
        return False, attr_path

    try:
        root.mkdir(parents=True, exist_ok=True)
        prefix = existing
        if prefix and not prefix.endswith(("\n", "\r")):
            prefix += "\n"
        content = prefix + "\n".join(additions) + "\n"
        attr_path.write_text(content, encoding="utf-8", newline="\n")
    except OSError:
        return False, attr_path
    return True, attr_path


def check_large_binaries(
    paths: Sequence[Path | str],
    *,
    warn_threshold_bytes: int = 5 * 1024 * 1024,
) -> list[dict[str, Any]]:
    """Return details for files at or above ``warn_threshold_bytes``."""

    threshold = int(warn_threshold_bytes)
    flagged: list[dict[str, Any]] = []
    for item in paths:
        path = Path(item)
        try:
            if not path.is_file():
                continue
            size = path.stat().st_size
        except OSError:
            continue
        if size >= threshold:
            flagged.append(
                {
                    "path": str(path),
                    "size_bytes": size,
                    "threshold_bytes": threshold,
                    "size_mb": round(size / (1024 * 1024), 3),
                    "message": (
                        f"{path} is {size} bytes, exceeding threshold {threshold} bytes; "
                        "track it with Git LFS before commit/merge"
                    ),
                }
            )
    return flagged


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m baton.assets",
        description="Verify binary media assets without external dependencies.",
    )
    parser.add_argument("paths", nargs="+", help="asset file path(s) to verify")
    parser.add_argument(
        "--format",
        dest="expected_format",
        default=None,
        help="expected format (png, jpeg, gif, webp, mp4, webm, wav, mp3, svg)",
    )
    parser.add_argument(
        "--min-bytes", type=int, default=16, help="minimum allowed file size"
    )
    parser.add_argument(
        "--max-bytes", type=int, default=None, help="maximum allowed file size"
    )
    parser.add_argument(
        "--min-width", type=int, default=None, help="minimum image width"
    )
    parser.add_argument(
        "--min-height", type=int, default=None, help="minimum image height"
    )
    parser.add_argument(
        "--json", action="store_true", help="emit reports as JSON"
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(list(argv) if argv is not None else None)
    reports: list[AssetReport] = []
    for raw_path in args.paths:
        report = verify_asset(
            Path(raw_path),
            expected_format=args.expected_format,
            min_bytes=args.min_bytes,
            max_bytes=args.max_bytes,
            min_width=args.min_width,
            min_height=args.min_height,
        )
        reports.append(report)
        if not args.json:
            dims = (
                f"{report.width}x{report.height}"
                if report.width is not None and report.height is not None
                else "-"
            )
            status = "OK" if report.ok else "FAIL"
            line = (
                f"{status} {report.path} format={report.detected_format} "
                f"size={report.size_bytes} dims={dims}"
            )
            if report.errors:
                line += " errors=" + "; ".join(report.errors)
            print(line)
    if args.json:
        print(
            json.dumps(
                [report.model_dump(mode="json") for report in reports],
                ensure_ascii=False,
                indent=2,
            )
        )
    return 0 if all(report.ok for report in reports) else 1


if __name__ == "__main__":  # pragma: no cover - exercised via subprocess
    raise SystemExit(main())
