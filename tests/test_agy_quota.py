"""Unit tests for baton.agy_quota."""

from __future__ import annotations

import json
import subprocess
from unittest.mock import patch

import pytest

from baton.agy_quota import parse_agy_usage, read_agy_usage


def _sample_payload() -> dict:
    return {
        "status": "SUCCESS",
        "secret_top_level": "should-not-leak",
        "command": {
            "name": "usage",
            "data": {
                "groups": [
                    {
                        "name": "Gemini Models",
                        "extra_group_field": "drop-me",
                        "buckets": [
                            {
                                "id": "gemini-5h",
                                "name": "5-hour window",
                                "description": "Short-term quota",
                                "window": "5h",
                                "remaining_fraction": 0.75,
                                "reset_time": "2026-12-27T08:00:00Z",
                            },
                            {
                                "id": "gemini-numeric",
                                "name": "Numeric window",
                                "description": "Numeric fields accepted",
                                "window": 3600,
                                "remaining_fraction": 1,
                                "reset_time": 1798358400,
                            },
                        ],
                    },
                    {
                        "name": "Claude and GPT models",
                        "buckets": [
                            {
                                "id": "claude-gpt-weekly",
                                "name": "Weekly window",
                                "description": "Weekly quota",
                                "window": "7d",
                                "remaining_fraction": 0.0,
                                "reset_time": "2027-01-03T00:00:00Z",
                            }
                        ],
                    },
                ]
            },
        },
    }


def test_parse_agy_usage_valid_and_sanitized() -> None:
    result = parse_agy_usage(_sample_payload())

    assert result == {
        "groups": [
            {
                "name": "Gemini Models",
                "buckets": [
                    {
                        "window": "5h",
                        "remaining_fraction": 0.75,
                        "reset_time": "2026-12-27T08:00:00Z",
                    },
                    {
                        "window": "3600",
                        "remaining_fraction": 1.0,
                        "reset_time": "1798358400",
                    },
                ],
            },
            {
                "name": "Claude and GPT models",
                "buckets": [
                    {
                        "window": "7d",
                        "remaining_fraction": 0.0,
                        "reset_time": "2027-01-03T00:00:00Z",
                    }
                ],
            },
        ]
    }
    assert set(result.keys()) == {"groups"}
    for group in result["groups"]:
        assert set(group.keys()) == {"name", "buckets"}
        for bucket in group["buckets"]:
            assert set(bucket.keys()) == {
                "window",
                "remaining_fraction",
                "reset_time",
            }
            assert isinstance(bucket["window"], str)
            assert isinstance(bucket["remaining_fraction"], float)
            assert isinstance(bucket["reset_time"], str)


@pytest.mark.parametrize(
    "bad_payload",
    [
        "not-a-dict",
        {},
        {"status": "ERROR", "message": "SENSITIVE_ERROR_TOKEN"},
        {"status": "SUCCESS", "command": {}},
        {"status": "SUCCESS", "command": {"data": {}}},
        {"status": "SUCCESS", "command": {"data": {"groups": []}}},
        {
            "status": "SUCCESS",
            "command": {"data": {"groups": [{"name": "Gemini Models", "buckets": []}]}},
        },
        {
            "status": "SUCCESS",
            "command": {
                "data": {
                    "groups": [
                        {
                            "name": "Gemini Models",
                            "buckets": [
                                {
                                    "window": "5h",
                                    "remaining_fraction": 1.5,
                                    "reset_time": "2026-12-27T08:00:00Z",
                                }
                            ],
                        }
                    ]
                }
            },
        },
        {
            "status": "SUCCESS",
            "command": {
                "data": {
                    "groups": [
                        {
                            "name": "Gemini Models",
                            "buckets": [
                                {
                                    "window": "5h",
                                    "remaining_fraction": -0.1,
                                    "reset_time": "2026-12-27T08:00:00Z",
                                }
                            ],
                        }
                    ]
                }
            },
        },
        {
            "status": "SUCCESS",
            "command": {
                "data": {
                    "groups": [
                        {
                            "name": "Gemini Models",
                            "buckets": [
                                {
                                    "window": "5h",
                                    "remaining_fraction": True,
                                    "reset_time": "2026-12-27T08:00:00Z",
                                }
                            ],
                        }
                    ]
                }
            },
        },
        {
            "status": "SUCCESS",
            "command": {
                "data": {
                    "groups": [
                        {
                            "name": "Gemini Models",
                            "buckets": [
                                {
                                    "window": None,
                                    "remaining_fraction": 0.5,
                                    "reset_time": "2026-12-27T08:00:00Z",
                                }
                            ],
                        }
                    ]
                }
            },
        },
    ],
)
def test_parse_agy_usage_invalid_raises_sanitized_value_error(bad_payload: object) -> None:
    with pytest.raises(ValueError) as exc_info:
        parse_agy_usage(bad_payload)  # type: ignore[arg-type]

    assert "SENSITIVE_ERROR_TOKEN" not in str(exc_info.value)


def test_read_agy_usage_valid_subprocess() -> None:
    completed = subprocess.CompletedProcess(
        args=["agy", "usage", "--json"],
        returncode=0,
        stdout=json.dumps(_sample_payload()),
        stderr="",
    )

    with patch("baton.agy_quota.subprocess.run", return_value=completed) as mock_run:
        result = read_agy_usage("agy", timeout_s=15)

    mock_run.assert_called_once_with(
        ["agy", "usage", "--json"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        stdin=subprocess.DEVNULL,
        timeout=15,
        shell=False,
        check=False,
    )
    assert len(result["groups"]) == 2
    assert result["groups"][0]["name"] == "Gemini Models"
    assert result["groups"][1]["name"] == "Claude and GPT models"


def test_read_agy_usage_nonzero_exit_does_not_leak_raw_output() -> None:
    completed = subprocess.CompletedProcess(
        args=["agy", "usage", "--json"],
        returncode=1,
        stdout="RAW_STDOUT_SECRET",
        stderr="RAW_STDERR_SECRET",
    )

    with patch("baton.agy_quota.subprocess.run", return_value=completed):
        with pytest.raises(ValueError) as exc_info:
            read_agy_usage("agy")

    message = str(exc_info.value)
    assert "RAW_STDOUT_SECRET" not in message
    assert "RAW_STDERR_SECRET" not in message


def test_read_agy_usage_invalid_json_does_not_leak_raw_output() -> None:
    completed = subprocess.CompletedProcess(
        args=["agy", "usage", "--json"],
        returncode=0,
        stdout="NOT_JSON_SECRET_TOKEN",
        stderr="",
    )

    with patch("baton.agy_quota.subprocess.run", return_value=completed):
        with pytest.raises(ValueError) as exc_info:
            read_agy_usage("agy")

    assert "NOT_JSON_SECRET_TOKEN" not in str(exc_info.value)


def test_read_agy_usage_timeout_raises_value_error() -> None:
    timeout_err = subprocess.TimeoutExpired(
        cmd=["agy", "usage", "--json"],
        timeout=5,
        output="TIMEOUT_STDOUT_SECRET",
        stderr="TIMEOUT_STDERR_SECRET",
    )

    with patch("baton.agy_quota.subprocess.run", side_effect=timeout_err):
        with pytest.raises(ValueError) as exc_info:
            read_agy_usage("agy", timeout_s=5)

    message = str(exc_info.value)
    assert "TIMEOUT_STDOUT_SECRET" not in message
    assert "TIMEOUT_STDERR_SECRET" not in message


def test_read_agy_usage_oserror_raises_value_error() -> None:
    with patch(
        "baton.agy_quota.subprocess.run",
        side_effect=FileNotFoundError("SECRET_PATH_DETAILS"),
    ):
        with pytest.raises(ValueError) as exc_info:
            read_agy_usage("agy")

    assert "SECRET_PATH_DETAILS" not in str(exc_info.value)
