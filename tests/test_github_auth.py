"""Offline tests for noninteractive GitHub release auth fallback."""

from __future__ import annotations

import os
import subprocess
import tempfile
from pathlib import Path

import httpx
import pytest

from baton import delivery_github as dg

HEAD = "a" * 40
SLUG = "acme/widget"
TAG = "v1.0.0"


@pytest.fixture(autouse=True)
def _clear_auth_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("GH_TOKEN", raising=False)
    monkeypatch.delenv("GITHUB_TOKEN", raising=False)
    monkeypatch.delenv("GCM_INTERACTIVE", raising=False)
    monkeypatch.delenv("GIT_TERMINAL_PROMPT", raising=False)


class _ProcResult:
    def __init__(self, stdout: str = "", returncode: int = 0, stderr: str = "") -> None:
        self.stdout = stdout
        self.stderr = stderr
        self.returncode = returncode


def _patch_subprocess(monkeypatch: pytest.MonkeyPatch, result) -> list[dict]:
    calls: list[dict] = []

    def fake_run(args, **kwargs):
        calls.append({"args": args, **kwargs})
        if isinstance(result, BaseException):
            raise result
        return result

    monkeypatch.setattr(dg.subprocess, "run", fake_run)
    return calls


def _patch_transport(monkeypatch: pytest.MonkeyPatch, handler) -> None:
    real_client = httpx.Client

    def factory(**kwargs):
        kwargs["transport"] = httpx.MockTransport(handler)
        return real_client(**kwargs)

    monkeypatch.setattr(dg.httpx, "Client", factory)


def _existing_release_handler(requests: list[httpx.Request]):
    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        if request.url.path.endswith(f"/git/ref/tags/{TAG}"):
            return httpx.Response(200, json={"object": {"type": "commit", "sha": HEAD}})
        if request.url.path.endswith(f"/releases/tags/{TAG}"):
            return httpx.Response(200, json={"tag_name": TAG, "draft": False})
        raise AssertionError(f"unexpected request: {request.method} {request.url}")

    return handler


class TestAuthPrecedence:
    def test_gh_token_beats_github_token_and_gcm(self, monkeypatch):
        monkeypatch.setenv("GH_TOKEN", "gh-primary")
        monkeypatch.setenv("GITHUB_TOKEN", "github-secondary")
        calls = _patch_subprocess(
            monkeypatch,
            _ProcResult(stdout="protocol=https\nhost=github.com\npassword=gcm-tok\n\n"),
        )
        requests: list[httpx.Request] = []
        _patch_transport(monkeypatch, _existing_release_handler(requests))

        assert dg.require_release_auth(SLUG) is None
        dg.ensure_release(SLUG, TAG, HEAD)

        assert calls == []
        assert all(r.headers["authorization"] == "Bearer gh-primary" for r in requests)

    def test_github_token_beats_gcm(self, monkeypatch):
        monkeypatch.setenv("GH_TOKEN", "   ")
        monkeypatch.setenv("GITHUB_TOKEN", "github-secondary")
        calls = _patch_subprocess(
            monkeypatch,
            _ProcResult(stdout="protocol=https\nhost=github.com\npassword=gcm-tok\n\n"),
        )
        requests: list[httpx.Request] = []
        _patch_transport(monkeypatch, _existing_release_handler(requests))

        assert dg.require_release_auth(SLUG) is None
        dg.ensure_release(SLUG, TAG, HEAD)

        assert calls == []
        assert all(
            r.headers["authorization"] == "Bearer github-secondary" for r in requests
        )

    def test_invalid_gh_token_does_not_fall_back(self, monkeypatch):
        monkeypatch.setenv("GH_TOKEN", "bad\ntoken")
        monkeypatch.setenv("GITHUB_TOKEN", "github-secondary")
        calls = _patch_subprocess(
            monkeypatch,
            _ProcResult(stdout="protocol=https\nhost=github.com\npassword=gcm-tok\n\n"),
        )
        _patch_transport(monkeypatch, lambda r: pytest.fail("no network"))

        with pytest.raises(RuntimeError):
            dg.require_release_auth(SLUG)
        assert calls == []


class TestGcmFallback:
    def test_gcm_invocation_contract_and_ensure_release(self, monkeypatch, capsys):
        secret = "gho_gcm_secret_value=="
        calls = _patch_subprocess(
            monkeypatch,
            _ProcResult(
                stdout=(
                    "protocol=https\r\n"
                    "host=github.com\r\n"
                    f"password={secret}\r\n"
                    "\r\n"
                )
            ),
        )
        requests: list[httpx.Request] = []
        _patch_transport(monkeypatch, _existing_release_handler(requests))

        assert dg.require_release_auth(SLUG) is None
        assert len(requests) == 0
        dg.ensure_release(SLUG, TAG, HEAD)

        assert len(calls) == 2
        for call in calls:
            assert call["args"] == [
                "git", "-c", "credential.helper=", "-c", "credential.helper=manager",
                "-c", "credential.interactive=false", "credential", "fill",
            ]
            assert call.get("shell", False) is False
            assert call["input"] == f"protocol=https\nhost=github.com\npath={SLUG}.git\n\n"
            assert "username=" not in call["input"]
            assert call["cwd"] == tempfile.gettempdir()
            assert Path(call["cwd"]).resolve() != Path.cwd().resolve()
            assert call["env"]["GCM_INTERACTIVE"] == "never"
            assert call["env"]["GIT_TERMINAL_PROMPT"] == "0"
            assert call["timeout"] == dg._GIT_TIMEOUT_SECONDS
            assert call["capture_output"] is True
            assert call["text"] is True
            assert call["check"] is False

        assert "GH_TOKEN" not in os.environ
        assert "GITHUB_TOKEN" not in os.environ
        assert "GCM_INTERACTIVE" not in os.environ
        assert "GIT_TERMINAL_PROMPT" not in os.environ

        captured = capsys.readouterr()
        assert secret not in captured.out
        assert secret not in captured.err

        assert len(requests) == 2
        assert all(r.url.scheme == "https" for r in requests)
        assert all(r.url.host == "api.github.com" for r in requests)
        assert all(r.headers["authorization"] == f"Bearer {secret}" for r in requests)

    @pytest.mark.parametrize(
        "result",
        [
            FileNotFoundError("git"),
            PermissionError("denied"),
            subprocess.TimeoutExpired(
                cmd=["git", "credential-manager", "get"],
                timeout=10,
                output="password=leaked-timeout-secret",
                stderr="stderr=leaked-timeout-secret",
            ),
            _ProcResult(returncode=1, stderr="fatal: leaked-stderr-secret"),
            _ProcResult(stdout=""),
            _ProcResult(stdout="protocol=https\nhost=github.com\n\n"),
            _ProcResult(stdout="protocol=https\nhost=github.com\npassword=\n\n"),
            _ProcResult(stdout="protocol=https\nhost=github.com\npassword=   \n\n"),
            _ProcResult(stdout="not-a-valid-line\npassword=leaked-malformed-secret\n"),
            _ProcResult(stdout="=value\npassword=leaked-malformed-secret\n"),
            _ProcResult(
                stdout="protocol=http\nhost=github.com\npassword=leaked-proto-secret\n"
            ),
            _ProcResult(
                stdout="protocol=https\nhost=evil.example\npassword=leaked-host-secret\n"
            ),
            _ProcResult(
                stdout=(
                    "protocol=https\nhost=github.com\n"
                    "password=leaked-dup-1\npassword=leaked-dup-2\n"
                )
            ),
            _ProcResult(stdout="password=bad\x00leaked-ctrl-secret\n"),
            _ProcResult(stdout="password=bad\rleaked-cr-secret\n"),
            _ProcResult(stdout="password=bad leaked-space-secret\n"),
        ],
    )
    def test_malformed_timeout_or_missing_gcm_fails_closed_without_leakage(
        self, monkeypatch, capsys, result
    ):
        _patch_subprocess(monkeypatch, result)
        _patch_transport(monkeypatch, lambda r: pytest.fail("no network"))

        with pytest.raises(RuntimeError) as excinfo:
            dg.require_release_auth(SLUG)

        message = str(excinfo.value)
        assert "token" in message.lower()
        assert "leaked-" not in message
        assert "evil.example" not in message
        assert excinfo.value.__cause__ is None

        captured = capsys.readouterr()
        assert "leaked-" not in captured.out
        assert "leaked-" not in captured.err


class TestNoAccessBeforeValidation:
    @pytest.mark.parametrize(
        "slug",
        [
            "",
            "acme",
            "acme/",
            "/widget",
            "acme/widget/extra",
            "acme/..",
            "-a/b",
            "acme/widget\nhost=evil.example",
            "acme/widget?x=1",
        ],
    )
    def test_invalid_slug_never_invokes_gcm_or_network(self, monkeypatch, slug):
        calls = _patch_subprocess(
            monkeypatch,
            _ProcResult(stdout="protocol=https\nhost=github.com\npassword=tok\n\n"),
        )
        _patch_transport(monkeypatch, lambda r: pytest.fail("no network"))

        with pytest.raises(ValueError):
            dg.require_release_auth(slug)
        with pytest.raises(ValueError):
            dg.ensure_release(slug, TAG, HEAD)
        assert calls == []

    def test_invalid_tag_or_head_never_invokes_gcm(self, monkeypatch):
        calls = _patch_subprocess(
            monkeypatch,
            _ProcResult(stdout="protocol=https\nhost=github.com\npassword=tok\n\n"),
        )
        _patch_transport(monkeypatch, lambda r: pytest.fail("no network"))

        with pytest.raises(ValueError):
            dg.ensure_release(SLUG, "-bad-tag", HEAD)
        with pytest.raises(ValueError):
            dg.ensure_release(SLUG, TAG, "not-a-sha")
        assert calls == []
