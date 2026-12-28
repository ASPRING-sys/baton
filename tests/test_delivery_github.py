"""Offline tests for baton.delivery_github."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import httpx
import pytest

from baton import delivery_github as dg

HEAD = "a" * 40
TAG_OBJ_SHA = "b" * 40
SLUG = "acme/widget"
TAG = "v1.0.0"


@pytest.fixture(autouse=True)
def _clear_tokens(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("GH_TOKEN", raising=False)
    monkeypatch.delenv("GITHUB_TOKEN", raising=False)


def _patch_transport(monkeypatch: pytest.MonkeyPatch, handler) -> None:
    real_client = httpx.Client

    def factory(**kwargs):
        kwargs["transport"] = httpx.MockTransport(handler)
        return real_client(**kwargs)

    monkeypatch.setattr(dg.httpx, "Client", factory)


def _install_token(monkeypatch: pytest.MonkeyPatch, value: str = "secret-token") -> None:
    monkeypatch.setenv("GH_TOKEN", value)


class _GitResult:
    def __init__(self, stdout: str = "", returncode: int = 0, stderr: str = "") -> None:
        self.stdout = stdout
        self.stderr = stderr
        self.returncode = returncode


def _patch_git(monkeypatch: pytest.MonkeyPatch, result) -> list[dict]:
    calls: list[dict] = []

    def fake_run(args, **kwargs):
        calls.append({"args": args, **kwargs})
        if isinstance(result, BaseException):
            raise result
        return result

    monkeypatch.setattr(dg.subprocess, "run", fake_run)
    return calls


class TestGithubRepo:
    @pytest.mark.parametrize(
        ("url", "expected"),
        [
            ("https://github.com/acme/widget", "acme/widget"),
            ("https://github.com/acme/widget.git\n", "acme/widget"),
            ("git@github.com:acme/widget.git", "acme/widget"),
            ("ssh://git@github.com/acme/widget", "acme/widget"),
            ("https://GitHub.com/acme/widget", "acme/widget"),
            ("https://github.com/a/b.c-d_e", "a/b.c-d_e"),
        ],
    )
    def test_parses_supported_urls(self, monkeypatch, url, expected):
        calls = _patch_git(monkeypatch, _GitResult(stdout=url))
        assert dg.github_repo(Path("repo")) == expected
        assert calls[0]["args"] == ["git", "remote", "get-url", "--push", "origin"]
        assert calls[0]["cwd"] == "repo"
        assert calls[0]["timeout"] == dg._GIT_TIMEOUT_SECONDS
        assert calls[0]["check"] is False

    @pytest.mark.parametrize(
        "url",
        [
            "",
            "http://github.com/acme/widget",
            "git://github.com/acme/widget",
            "https://user:pass@github.com/acme/widget",
            "https://token@github.com/acme/widget",
            "https://github.com.evil.example/acme/widget",
            "https://evil.example/acme/widget",
            "git@gitlab.com:acme/widget.git",
            "git@github.com:acme/widget/extra",
            "https://github.com/acme",
            "https://github.com/acme/widget/extra",
            "https://github.com:443/acme/widget",
            "https://github.com/acme/widget?x=1",
            "https://github.com/acme/widget#frag",
            "ssh://git@github.com:22/acme/widget",
            "ssh://git@github.com.evil.example/acme/widget",
            "ssh://other@github.com/acme/widget",
            "https://github.com/acme/..",
            "https://github.com/acme/.",
            "https://github.com/-bad/widget",
            "https://github.com/acme/bad..name",
            "https://github.com/acme/widget\nnext",
            "https://github.com/acme/",
        ],
    )
    def test_rejects_invalid_or_untrusted_urls(self, monkeypatch, url):
        _patch_git(monkeypatch, _GitResult(stdout=url))
        with pytest.raises(ValueError) as excinfo:
            dg.github_repo(Path("repo"))
        assert "user" not in str(excinfo.value)
        assert "pass" not in str(excinfo.value)

    def test_git_failure_is_sanitized_runtime_error(self, monkeypatch):
        _patch_git(
            monkeypatch,
            _GitResult(
                returncode=2,
                stderr="fatal: https://user:topsecret@github.com/acme/widget",
            ),
        )
        with pytest.raises(RuntimeError) as excinfo:
            dg.github_repo(Path("repo"))
        message = str(excinfo.value)
        assert "topsecret" not in message
        assert "github.com" not in message

    def test_git_timeout_is_sanitized_runtime_error(self, monkeypatch):
        _patch_git(monkeypatch, subprocess.TimeoutExpired("git", 10))
        with pytest.raises(RuntimeError) as excinfo:
            dg.github_repo(Path("repo"))
        assert str(excinfo.value) == "failed to read GitHub remote"

    def test_missing_git_binary_is_sanitized_runtime_error(self, monkeypatch):
        _patch_git(monkeypatch, FileNotFoundError("git"))
        with pytest.raises(RuntimeError):
            dg.github_repo(Path("repo"))


def _tag_ref_handler(requests, *, object_type="commit", sha=HEAD, peel_sha=HEAD):
    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        if request.method == "GET" and request.url.path.endswith(
            f"/git/ref/tags/{TAG}"
        ):
            return httpx.Response(
                200,
                json={"ref": f"refs/tags/{TAG}", "object": {"type": object_type, "sha": sha}},
            )
        if request.method == "GET" and request.url.path.endswith(f"/git/tags/{sha}"):
            return httpx.Response(
                200,
                json={"sha": sha, "object": {"type": "commit", "sha": peel_sha}},
            )
        if request.method == "GET" and request.url.path.endswith(
            f"/releases/tags/{TAG}"
        ):
            return httpx.Response(404, json={"message": "Not Found"})
        if request.method == "POST" and request.url.path == f"/repos/{SLUG}/releases":
            return httpx.Response(
                201,
                json={
                    "tag_name": TAG,
                    "target_commitish": HEAD,
                    "draft": False,
                    "html_url": "https://github.com/acme/widget/releases/tag/v1.0.0",
                },
            )
        raise AssertionError(f"unexpected request: {request.method} {request.url}")

    return handler


class TestEnsureReleaseInputValidation:
    @pytest.mark.parametrize(
        "slug",
        ["", "acme", "acme/", "/widget", "acme/widget/extra", "acme/..", "-a/b", "a /b"],
    )
    def test_rejects_invalid_slug(self, monkeypatch, slug):
        _install_token(monkeypatch)
        _patch_transport(monkeypatch, lambda r: pytest.fail("no network"))
        with pytest.raises(ValueError):
            dg.ensure_release(slug, TAG, HEAD)

    @pytest.mark.parametrize("tag", ["", "-lead", "a b", "a..b", "bad~tag", "bad^tag", "x.lock", "a//b"])
    def test_rejects_invalid_tag(self, monkeypatch, tag):
        _install_token(monkeypatch)
        _patch_transport(monkeypatch, lambda r: pytest.fail("no network"))
        with pytest.raises(ValueError):
            dg.ensure_release(SLUG, tag, HEAD)

    @pytest.mark.parametrize("head", ["", "abc123", "g" * 40, "a" * 39, "a" * 41, "HEAD"])
    def test_rejects_non_full_head(self, monkeypatch, head):
        _install_token(monkeypatch)
        _patch_transport(monkeypatch, lambda r: pytest.fail("no network"))
        with pytest.raises(ValueError):
            dg.ensure_release(SLUG, TAG, head)

    def test_missing_token_fails_before_network(self, monkeypatch):
        _patch_git(monkeypatch, _GitResult(returncode=1))
        _patch_transport(monkeypatch, lambda r: pytest.fail("no network"))
        with pytest.raises(RuntimeError) as excinfo:
            dg.ensure_release(SLUG, TAG, HEAD)
        assert "token" in str(excinfo.value).lower()

    def test_github_token_fallback_and_header(self, monkeypatch):
        requests: list[httpx.Request] = []
        monkeypatch.setenv("GITHUB_TOKEN", "fallback-token")
        _patch_transport(monkeypatch, _tag_ref_handler(requests))
        dg.ensure_release(SLUG, TAG, HEAD)
        assert all(
            r.headers["authorization"] == "Bearer fallback-token" for r in requests
        )

    def test_gh_token_takes_precedence(self, monkeypatch):
        requests: list[httpx.Request] = []
        monkeypatch.setenv("GITHUB_TOKEN", "fallback-token")
        monkeypatch.setenv("GH_TOKEN", "primary-token")
        _patch_transport(monkeypatch, _tag_ref_handler(requests))
        dg.ensure_release(SLUG, TAG, HEAD)
        assert all(r.headers["authorization"] == "Bearer primary-token" for r in requests)


class TestEnsureRelease:
    def test_existing_matching_published_release_succeeds_without_post(self, monkeypatch):
        _install_token(monkeypatch)
        requests: list[httpx.Request] = []

        def handler(request: httpx.Request) -> httpx.Response:
            requests.append(request)
            if request.url.path.endswith(f"/git/ref/tags/{TAG}"):
                return httpx.Response(
                    200, json={"object": {"type": "commit", "sha": HEAD}}
                )
            if request.url.path.endswith(f"/releases/tags/{TAG}"):
                return httpx.Response(
                    200, json={"tag_name": TAG, "draft": False}
                )
            raise AssertionError("POST must not happen")

        _patch_transport(monkeypatch, handler)
        assert dg.ensure_release(SLUG, TAG, HEAD) is None
        assert [r.method for r in requests] == ["GET", "GET"]
        assert all(r.url.host == "api.github.com" for r in requests)
        assert all(r.url.scheme == "https" for r in requests)

    def test_annotated_tag_is_peeled_before_creation(self, monkeypatch):
        _install_token(monkeypatch)
        requests: list[httpx.Request] = []
        _patch_transport(
            monkeypatch,
            _tag_ref_handler(
                requests, object_type="tag", sha=TAG_OBJ_SHA, peel_sha=HEAD
            ),
        )
        dg.ensure_release(SLUG, TAG, HEAD)
        assert [r.method for r in requests] == ["GET", "GET", "GET", "POST"]
        assert requests[1].url.path == f"/repos/{SLUG}/git/tags/{TAG_OBJ_SHA}"
        post_body = json.loads(requests[-1].content)
        assert post_body == {
            "tag_name": TAG,
            "target_commitish": HEAD,
            "generate_release_notes": True,
        }

    def test_lightweight_tag_creates_release(self, monkeypatch):
        _install_token(monkeypatch)
        requests: list[httpx.Request] = []
        _patch_transport(monkeypatch, _tag_ref_handler(requests, object_type="commit"))
        dg.ensure_release(SLUG, TAG, HEAD)
        assert [r.method for r in requests] == ["GET", "GET", "POST"]
        assert requests[-1].headers["accept"] == "application/vnd.github+json"

    def test_tag_mismatch_fails_without_post(self, monkeypatch):
        _install_token(monkeypatch)
        requests: list[httpx.Request] = []
        _patch_transport(monkeypatch, _tag_ref_handler(requests, sha="c" * 40))
        with pytest.raises(RuntimeError):
            dg.ensure_release(SLUG, TAG, HEAD)
        assert all(r.method != "POST" for r in requests)

    def test_annotated_tag_peels_to_wrong_commit_fails(self, monkeypatch):
        _install_token(monkeypatch)
        requests: list[httpx.Request] = []
        _patch_transport(
            monkeypatch,
            _tag_ref_handler(
                requests, object_type="tag", sha=TAG_OBJ_SHA, peel_sha="d" * 40
            ),
        )
        with pytest.raises(RuntimeError):
            dg.ensure_release(SLUG, TAG, HEAD)
        assert all(r.method != "POST" for r in requests)

    def test_missing_tag_ref_fails_without_post(self, monkeypatch):
        _install_token(monkeypatch)
        requests: list[httpx.Request] = []

        def handler(request: httpx.Request) -> httpx.Response:
            requests.append(request)
            return httpx.Response(404, json={"message": "Not Found"})

        _patch_transport(monkeypatch, handler)
        with pytest.raises(RuntimeError):
            dg.ensure_release(SLUG, TAG, HEAD)
        assert len(requests) == 1

    def test_non_tag_object_type_fails(self, monkeypatch):
        _install_token(monkeypatch)
        requests: list[httpx.Request] = []
        _patch_transport(monkeypatch, _tag_ref_handler(requests, object_type="blob"))
        with pytest.raises(RuntimeError):
            dg.ensure_release(SLUG, TAG, HEAD)
        assert all(r.method != "POST" for r in requests)

    def test_existing_draft_release_fails(self, monkeypatch):
        _install_token(monkeypatch)
        requests: list[httpx.Request] = []

        def handler(request: httpx.Request) -> httpx.Response:
            requests.append(request)
            if "/git/ref/tags/" in request.url.path:
                return httpx.Response(
                    200, json={"object": {"type": "commit", "sha": HEAD}}
                )
            return httpx.Response(200, json={"tag_name": TAG, "draft": True})

        _patch_transport(monkeypatch, handler)
        with pytest.raises(RuntimeError):
            dg.ensure_release(SLUG, TAG, HEAD)
        assert all(r.method != "POST" for r in requests)

    def test_existing_release_with_wrong_tag_fails(self, monkeypatch):
        _install_token(monkeypatch)

        def handler(request: httpx.Request) -> httpx.Response:
            if "/git/ref/tags/" in request.url.path:
                return httpx.Response(
                    200, json={"object": {"type": "commit", "sha": HEAD}}
                )
            return httpx.Response(200, json={"tag_name": "other", "draft": False})

        _patch_transport(monkeypatch, handler)
        with pytest.raises(RuntimeError):
            dg.ensure_release(SLUG, TAG, HEAD)

    def test_release_lookup_500_fails_closed(self, monkeypatch):
        _install_token(monkeypatch)
        requests: list[httpx.Request] = []

        def handler(request: httpx.Request) -> httpx.Response:
            requests.append(request)
            if "/git/ref/tags/" in request.url.path:
                return httpx.Response(
                    200, json={"object": {"type": "commit", "sha": HEAD}}
                )
            return httpx.Response(500, json={"message": "boom"})

        _patch_transport(monkeypatch, handler)
        with pytest.raises(RuntimeError):
            dg.ensure_release(SLUG, TAG, HEAD)
        assert all(r.method != "POST" for r in requests)

    def test_post_failure_fails_closed(self, monkeypatch):
        _install_token(monkeypatch)

        def handler(request: httpx.Request) -> httpx.Response:
            if "/git/ref/tags/" in request.url.path:
                return httpx.Response(
                    200, json={"object": {"type": "commit", "sha": HEAD}}
                )
            if request.method == "GET":
                return httpx.Response(404, json={"message": "Not Found"})
            return httpx.Response(422, json={"message": "validation failed"})

        _patch_transport(monkeypatch, handler)
        with pytest.raises(RuntimeError):
            dg.ensure_release(SLUG, TAG, HEAD)

    def test_post_response_draft_fails_closed(self, monkeypatch):
        _install_token(monkeypatch)

        def handler(request: httpx.Request) -> httpx.Response:
            if "/git/ref/tags/" in request.url.path:
                return httpx.Response(
                    200, json={"object": {"type": "commit", "sha": HEAD}}
                )
            if request.method == "GET":
                return httpx.Response(404, json={"message": "Not Found"})
            return httpx.Response(201, json={"tag_name": TAG, "draft": True})

        _patch_transport(monkeypatch, handler)
        with pytest.raises(RuntimeError):
            dg.ensure_release(SLUG, TAG, HEAD)

    def test_post_response_wrong_tag_fails_closed(self, monkeypatch):
        _install_token(monkeypatch)

        def handler(request: httpx.Request) -> httpx.Response:
            if "/git/ref/tags/" in request.url.path:
                return httpx.Response(
                    200, json={"object": {"type": "commit", "sha": HEAD}}
                )
            if request.method == "GET":
                return httpx.Response(404, json={"message": "Not Found"})
            return httpx.Response(201, json={"tag_name": "other", "draft": False})

        _patch_transport(monkeypatch, handler)
        with pytest.raises(RuntimeError):
            dg.ensure_release(SLUG, TAG, HEAD)

    def test_redirect_is_not_followed(self, monkeypatch):
        _install_token(monkeypatch)
        requests: list[httpx.Request] = []

        def handler(request: httpx.Request) -> httpx.Response:
            requests.append(request)
            return httpx.Response(
                301, headers={"Location": "https://evil.example/redirect"}
            )

        _patch_transport(monkeypatch, handler)
        with pytest.raises(RuntimeError):
            dg.ensure_release(SLUG, TAG, HEAD)
        assert len(requests) == 1

    def test_tag_is_url_escaped(self, monkeypatch):
        _install_token(monkeypatch)
        requests: list[httpx.Request] = []

        def handler(request: httpx.Request) -> httpx.Response:
            requests.append(request)
            if b"/git/ref/tags/release%2F1.0" in request.url.raw_path:
                return httpx.Response(
                    200, json={"object": {"type": "commit", "sha": HEAD}}
                )
            if b"/releases/tags/release%2F1.0" in request.url.raw_path:
                return httpx.Response(200, json={"tag_name": "release/1.0", "draft": False})
            raise AssertionError(f"unexpected path: {request.url.raw_path!r}")

        _patch_transport(monkeypatch, handler)
        dg.ensure_release(SLUG, "release/1.0", HEAD)
        assert requests[0].url.raw_path.count(b"/tags/") == 1
        assert b"release/1.0" not in requests[0].url.raw_path

    def test_network_error_does_not_leak_token_or_url(self, monkeypatch):
        secret = "super-secret-token-value"
        _install_token(monkeypatch, secret)

        def handler(request: httpx.Request) -> httpx.Response:
            raise httpx.ConnectError(
                f"failed https://api.github.com/x?token={secret}"
            )

        _patch_transport(monkeypatch, handler)
        with pytest.raises(RuntimeError) as excinfo:
            dg.ensure_release(SLUG, TAG, HEAD)
        message = str(excinfo.value)
        assert secret not in message
        assert "https://" not in message
        assert "api.github.com" not in message

    def test_invalid_json_fails_closed(self, monkeypatch):
        _install_token(monkeypatch)

        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, content=b"not-json")

        _patch_transport(monkeypatch, handler)
        with pytest.raises(RuntimeError):
            dg.ensure_release(SLUG, TAG, HEAD)


class TestClientConfiguration:
    def test_client_is_pinned_to_https_api_without_redirects(self, monkeypatch):
        client = dg._client("tok")
        try:
            assert str(client.base_url) == "https://api.github.com"
            assert client.follow_redirects is False
            assert client.timeout.connect == dg._TIMEOUT_SECONDS
            assert dg._TIMEOUT_SECONDS <= 10.0
            assert client.headers["authorization"] == "Bearer tok"
        finally:
            client.close()

    def test_token_with_control_characters_rejected(self, monkeypatch):
        monkeypatch.setenv("GH_TOKEN", "bad\ntoken")
        _patch_transport(monkeypatch, lambda r: pytest.fail("no network"))
        with pytest.raises(RuntimeError):
            dg.ensure_release(SLUG, TAG, HEAD)

    def test_empty_token_value_rejected(self, monkeypatch):
        monkeypatch.setenv("GH_TOKEN", "   ")
        _patch_git(monkeypatch, _GitResult(returncode=1))
        _patch_transport(monkeypatch, lambda r: pytest.fail("no network"))
        with pytest.raises(RuntimeError):
            dg.ensure_release(SLUG, TAG, HEAD)
