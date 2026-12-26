"""Read and sanitize agy usage quota groups without inference."""

from __future__ import annotations

import json
import math
import subprocess
from typing import Any


def _to_nonempty_str(value: Any, field_name: str) -> str:
    if isinstance(value, bool) or not isinstance(value, (str, int, float)):
        raise ValueError(f"Invalid agy usage {field_name}")
    if isinstance(value, float) and not math.isfinite(value):
        raise ValueError(f"Invalid agy usage {field_name}")
    text = str(value)
    if not text.strip():
        raise ValueError(f"Empty agy usage {field_name}")
    return text


def _to_fraction(value: Any) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError("Invalid agy usage remaining_fraction")
    fraction = float(value)
    if not math.isfinite(fraction) or fraction < 0.0 or fraction > 1.0:
        raise ValueError("Invalid agy usage remaining_fraction")
    return fraction


def parse_agy_usage(payload: dict) -> dict:
    """Validate and sanitize an agy 1.6.4 usage JSON payload."""
    if not isinstance(payload, dict):
        raise ValueError("Invalid agy usage payload")

    if payload.get("status") != "SUCCESS":
        raise ValueError("agy usage status is not SUCCESS")

    command = payload.get("command")
    if not isinstance(command, dict):
        raise ValueError("Missing agy usage command data")

    data = command.get("data")
    if not isinstance(data, dict):
        raise ValueError("Missing agy usage data")

    raw_groups = data.get("groups")
    if not isinstance(raw_groups, list) or not raw_groups:
        raise ValueError("Missing agy usage groups")

    sanitized_groups: list[dict[str, Any]] = []
    for raw_group in raw_groups:
        if not isinstance(raw_group, dict):
            raise ValueError("Invalid agy usage group")

        group_name = raw_group.get("name")
        if not isinstance(group_name, str) or not group_name.strip():
            raise ValueError("Invalid agy usage group name")

        raw_buckets = raw_group.get("buckets")
        if not isinstance(raw_buckets, list) or not raw_buckets:
            raise ValueError("Missing agy usage buckets")

        sanitized_buckets: list[dict[str, Any]] = []
        for raw_bucket in raw_buckets:
            if not isinstance(raw_bucket, dict):
                raise ValueError("Invalid agy usage bucket")

            sanitized_buckets.append(
                {
                    "window": _to_nonempty_str(raw_bucket.get("window"), "window"),
                    "remaining_fraction": _to_fraction(
                        raw_bucket.get("remaining_fraction")
                    ),
                    # A full, unused bucket may not yet have a reset schedule.
                    "reset_time": (
                        _to_nonempty_str(raw_bucket["reset_time"], "reset_time")
                        if raw_bucket.get("reset_time") is not None else None
                    ),
                }
            )

        sanitized_groups.append(
            {
                "name": group_name,
                "buckets": sanitized_buckets,
            }
        )

    return {"groups": sanitized_groups}


def read_agy_usage(executable: str, timeout_s: float = 20) -> dict:
    """Invoke `agy usage --json` and return sanitized quota groups."""
    if not isinstance(executable, str) or not executable.strip():
        raise ValueError("Invalid agy executable")
    if (
        isinstance(timeout_s, bool)
        or not isinstance(timeout_s, (int, float))
        or not math.isfinite(timeout_s)
        or timeout_s <= 0
    ):
        raise ValueError("Invalid agy usage timeout")

    try:
        completed = subprocess.run(
            [executable, "usage", "--json"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            stdin=subprocess.DEVNULL,
            timeout=timeout_s,
            shell=False,
            check=False,
        )
    except subprocess.TimeoutExpired:
        raise ValueError("agy usage command timed out") from None
    except OSError:
        raise ValueError("Failed to execute agy usage command") from None

    if completed.returncode != 0:
        raise ValueError("agy usage command failed")

    stdout = completed.stdout
    if not isinstance(stdout, str) or not stdout.strip():
        raise ValueError("Empty agy usage output")

    try:
        payload = json.loads(stdout)
    except (json.JSONDecodeError, ValueError):
        raise ValueError("Invalid agy usage JSON") from None

    return parse_agy_usage(payload)
