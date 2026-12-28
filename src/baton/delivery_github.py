"""Offline-testable GitHub release reconciliation helpers."""

from __future__ import annotations

import os
import re
import subprocess
import tempfile
from pathlib import Path
from urllib.parse import quote

import httpx

_API_BASE = "https://api.github.com"
_TIMEOUT_SECONDS = 10.0
_GIT_TIMEOUT_SECONDS = 10.0
_OWNER_RE = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9-]{0,37}[A-Za-z0-9])?$")
_REPO_RE = re.compile(r"^[A-Za-z0-9._-]{1,100}$")
_SHA_RE = re.compile(r"^[0-9a-fA-F]{40}$")
_MAX_TAG_DEPTH = 8


def _validate_owner(name: str) -> str:
    if not _OWNER_RE.fullmatch(name):
        raise ValueError("invalid GitHub owner name")
    return name


def _validate_repo(name: str) -> str:
    if (
        not _REPO_RE.fullmatch(name)
        or name in {".", ".."}
        or ".." in name
    ):
        raise ValueError("invalid GitHub repository name")
    return name


def _parse_slug(slug: str) -> tuple[str, str]:
    if not isinstance(slug, str) or slug.count("/") != 1:
        raise ValueError("invalid GitHub repository slug")
    owner, repo = slug.split("/", 1)
    return _validate_owner(owner), _validate_repo(repo)


def _parse_remote(raw: str) -> str:
    if not isinstance(raw, str):
        raise ValueError("invalid GitHub remote URL")
    url = raw.strip()
    if not url or any(ch.isspace() or ord(ch) < 32 for ch in url):
        raise ValueError("invalid GitHub remote URL")
    if "?" in url or "#" in url:
        raise ValueError("invalid GitHub remote URL")

    if url.lower().startswith("https://"):
        rest = url[len("https://") :]
        if "/" not in rest:
            raise ValueError("invalid GitHub remote URL")
        netloc, path = rest.split("/", 1)
        if netloc.lower() != "github.com":
            raise ValueError("unsupported GitHub remote URL")
        parts = path.split("/")
    elif url.lower().startswith("git@github.com:"):
        path = url[len("git@github.com:") :]
        parts = path.split("/")
    elif url.lower().startswith("ssh://"):
        rest = url[len("ssh://") :]
        if "/" not in rest:
            raise ValueError("invalid GitHub remote URL")
        netloc, path = rest.split("/", 1)
        if netloc != "git@github.com":
            raise ValueError("unsupported GitHub remote URL")
        parts = path.split("/")
    else:
        raise ValueError("unsupported GitHub remote URL")

    if len(parts) != 2 or any(not part for part in parts):
        raise ValueError("invalid GitHub remote URL")
    owner, repo = parts
    if repo.endswith(".git"):
        repo = repo[:-4]
    if not repo:
        raise ValueError("invalid GitHub remote URL")
    _validate_owner(owner)
    _validate_repo(repo)
    return f"{owner}/{repo}"


def github_repo(repo: Path) -> str:
    """Return ``OWNER/REPO`` for the push remote ``origin`` of *repo*."""
    try:
        proc = subprocess.run(
            ["git", "remote", "get-url", "--push", "origin"],
            cwd=str(repo),
            capture_output=True,
            text=True,
            timeout=_GIT_TIMEOUT_SECONDS,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        raise RuntimeError("failed to read GitHub remote") from None
    if proc.returncode != 0:
        raise RuntimeError("failed to read GitHub remote")
    return _parse_remote(proc.stdout)


def _validate_tag(tag: str) -> str:
    if (
        not isinstance(tag, str)
        or not tag
        or len(tag) > 255
        or tag.startswith("-")
        or tag.startswith("/")
        or tag.endswith("/")
        or tag.endswith(".lock")
        or "//" in tag
        or ".." in tag
        or "@{" in tag
        or any(ch.isspace() or ord(ch) < 32 or ord(ch) == 127 for ch in tag)
        or any(ch in tag for ch in "~^:?*[\\")
    ):
        raise ValueError("invalid git tag")
    return tag


def _validate_head(head: str) -> str:
    if not isinstance(head, str) or not _SHA_RE.fullmatch(head):
        raise ValueError("invalid pinned commit head")
    return head.lower()


def _validate_token(token: str) -> str:
    token = token.strip()
    if not token:
        raise RuntimeError("GitHub token is not configured")
    if not token.isascii() or any(ch.isspace() or ord(ch) < 32 or ord(ch) == 127 for ch in token):
        raise RuntimeError("GitHub token is invalid")
    return token


def _parse_gcm_output(output: str) -> str:
    password: str | None = None
    for raw_line in output.split("\n"):
        line = raw_line[:-1] if raw_line.endswith("\r") else raw_line
        if not line:
            continue
        if "=" not in line:
            raise RuntimeError("GitHub token is invalid")
        key, value = line.split("=", 1)
        if not key or any(
            ch.isspace() or ord(ch) < 32 or ord(ch) == 127 for ch in key
        ):
            raise RuntimeError("GitHub token is invalid")
        if key == "protocol" and value.lower() != "https":
            raise RuntimeError("GitHub token is invalid")
        if key == "host" and value.lower() != "github.com":
            raise RuntimeError("GitHub token is invalid")
        if key == "password":
            if password is not None:
                raise RuntimeError("GitHub token is invalid")
            password = value
    if password is None:
        raise RuntimeError("GitHub token is not configured")
    return _validate_token(password)


def _read_gcm_token(slug: str) -> str:
    _parse_slug(slug)
    env = os.environ.copy()
    env["GCM_INTERACTIVE"] = "never"
    env["GIT_TERMINAL_PROMPT"] = "0"
    env["GIT_ASKPASS"] = ""
    payload = f"protocol=https\nhost=github.com\npath={slug}.git\n\n"
    try:
        # Let Git apply credential.useHttpPath. Calling GCM directly with
        # a path misses the default host-wide GitHub login. Limit this
        # invocation to GCM without changing any stored helper settings.
        proc = subprocess.run(
            ["git", "-c", "credential.helper=", "-c", "credential.helper=manager",
             "-c", "credential.interactive=false", "credential", "fill"],
            input=payload,
            cwd=tempfile.gettempdir(),
            env=env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=_GIT_TIMEOUT_SECONDS,
            check=False,
        )
    except (OSError, subprocess.SubprocessError, UnicodeError):
        raise RuntimeError("GitHub token is not configured") from None
    if proc.returncode != 0 or not isinstance(proc.stdout, str):
        raise RuntimeError("GitHub token is not configured")
    return _parse_gcm_output(proc.stdout)


def _read_token(slug: str) -> str:
    for env_name in ("GH_TOKEN", "GITHUB_TOKEN"):
        raw = os.environ.get(env_name)
        if raw is None:
            continue
        if raw.strip():
            return _validate_token(raw)
    return _read_gcm_token(slug)


def require_release_auth(slug: str) -> None:
    """Verify noninteractive GitHub release auth is available for *slug*."""
    owner, repo = _parse_slug(slug)
    _read_token(f"{owner}/{repo}")


def _client(token: str) -> httpx.Client:
    return httpx.Client(
        base_url=_API_BASE,
        headers={
            "Authorization": f"Bearer {token}",
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
            "User-Agent": "baton-release",
        },
        timeout=httpx.Timeout(_TIMEOUT_SECONDS),
        follow_redirects=False,
    )


def _request(
    client: httpx.Client,
    method: str,
    path: str,
    **kwargs: object,
) -> httpx.Response:
    try:
        return client.request(method, path, **kwargs)
    except httpx.HTTPError:
        raise RuntimeError("GitHub API request failed") from None


def _json_object(response: httpx.Response) -> dict:
    try:
        data = response.json()
    except ValueError:
        raise RuntimeError("GitHub API returned invalid JSON") from None
    if not isinstance(data, dict):
        raise RuntimeError("GitHub API returned unexpected response")
    return data


def _peel_commit(client: httpx.Client, slug: str, ref_object: object) -> str:
    obj = ref_object
    for _ in range(_MAX_TAG_DEPTH):
        if not isinstance(obj, dict):
            raise RuntimeError("GitHub tag ref returned unexpected response")
        obj_type = obj.get("type")
        sha = obj.get("sha")
        if not isinstance(sha, str) or not _SHA_RE.fullmatch(sha):
            raise RuntimeError("GitHub tag ref returned invalid object")
        sha = sha.lower()
        if obj_type == "commit":
            return sha
        if obj_type != "tag":
            raise RuntimeError("GitHub tag ref does not resolve to a commit")
        response = _request(client, "GET", f"/repos/{slug}/git/tags/{sha}")
        if response.status_code != 200:
            raise RuntimeError(
                f"GitHub tag peel failed (status {response.status_code})"
            )
        obj = _json_object(response).get("object")
    raise RuntimeError("GitHub annotated tag nesting is too deep")


def _verify_release(data: dict, tag: str) -> None:
    if data.get("tag_name") != tag or data.get("draft") is not False:
        raise RuntimeError("GitHub release response is not a matching published release")


def ensure_release(slug: str, tag: str, head: str) -> None:
    """Ensure a published, non-draft GitHub release exists at *tag* for *head*."""
    owner, repo = _parse_slug(slug)
    slug = f"{owner}/{repo}"
    tag = _validate_tag(tag)
    pinned_head = _validate_head(head)
    token = _read_token(slug)
    encoded_tag = quote(tag, safe="")

    with _client(token) as client:
        ref_response = _request(
            client,
            "GET",
            f"/repos/{slug}/git/ref/tags/{encoded_tag}",
        )
        if ref_response.status_code != 200:
            raise RuntimeError(
                f"GitHub tag ref lookup failed (status {ref_response.status_code})"
            )
        ref_data = _json_object(ref_response)
        commit_sha = _peel_commit(client, slug, ref_data.get("object"))
        if commit_sha != pinned_head:
            raise RuntimeError("GitHub tag does not point at pinned head")

        release_response = _request(
            client,
            "GET",
            f"/repos/{slug}/releases/tags/{encoded_tag}",
        )
        if release_response.status_code == 200:
            release = _json_object(release_response)
            _verify_release(release, tag)
            return
        if release_response.status_code != 404:
            raise RuntimeError(
                "GitHub release lookup failed "
                f"(status {release_response.status_code})"
            )

        created_response = _request(
            client,
            "POST",
            f"/repos/{slug}/releases",
            json={
                "tag_name": tag,
                "target_commitish": pinned_head,
                "generate_release_notes": True,
            },
        )
        if created_response.status_code != 201:
            raise RuntimeError(
                "GitHub release creation failed "
                f"(status {created_response.status_code})"
            )
        created = _json_object(created_response)
        _verify_release(created, tag)
