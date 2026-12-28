"""Idempotent Git delivery backend for pinned branch and tag pushes."""

from __future__ import annotations

import hashlib
import hmac
import os
import re
import subprocess
from pathlib import Path

__all__ = [
    "validate_tag",
    "origin_id",
    "ensure_tag",
    "ensure_push",
]

_LOCAL_TIMEOUT_S = 15.0
_REMOTE_TIMEOUT_S = 60.0
_MAX_REF_LEN = 255
_OID_RE = re.compile(r"^[0-9a-f]{40}(?:[0-9a-f]{24})?$")
_SAFE_REF_RE = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9._/+-]*$")


def _ensure_repo_dir(repo: Path) -> Path:
    path = Path(repo)
    if not path.is_dir():
        raise ValueError("repository path does not exist")
    return path


def _git_env() -> dict[str, str]:
    env = os.environ.copy()
    env["GIT_TERMINAL_PROMPT"] = "0"
    return env


def _run_git(
    repo: Path,
    args: list[str],
    *,
    timeout: float,
    op: str,
) -> subprocess.CompletedProcess[str]:
    try:
        return subprocess.run(
            ["git", *args],
            cwd=str(repo),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            check=False,
            shell=False,
            env=_git_env(),
        )
    except subprocess.TimeoutExpired:
        raise RuntimeError(f"git {op} timed out") from None
    except OSError:
        raise RuntimeError(f"git {op} failed to execute") from None


def _validate_ref_name(repo: Path, name: str, *, kind: str, prefix: str) -> None:
    repo_dir = _ensure_repo_dir(repo)
    if not isinstance(name, str) or not name or len(name) > _MAX_REF_LEN:
        raise ValueError(f"invalid git {kind} name")
    if name.startswith("refs/") or (kind == "branch" and name == "HEAD"):
        raise ValueError(f"invalid git {kind} name")
    if not _SAFE_REF_RE.fullmatch(name):
        raise ValueError(f"invalid git {kind} name")
    if (
        name.endswith(("/", ".", ".lock"))
        or ".." in name
        or "//" in name
        or "/." in name
        or "./" in name
        or ".lock/" in name
    ):
        raise ValueError(f"invalid git {kind} name")
    proc = _run_git(
        repo_dir,
        ["check-ref-format", f"{prefix}{name}"],
        timeout=_LOCAL_TIMEOUT_S,
        op="check-ref-format",
    )
    if proc.returncode != 0:
        raise ValueError(f"invalid git {kind} name")


def _validate_commit_oid(repo: Path, head: str) -> str:
    if not isinstance(head, str) or not _OID_RE.fullmatch(head):
        raise ValueError("head must be a pinned full commit oid")
    proc = _run_git(repo, ["cat-file", "-t", head], timeout=_LOCAL_TIMEOUT_S, op="cat-file")
    if proc.returncode != 0 or proc.stdout.strip() != "commit":
        raise ValueError("pinned head commit not found in repository")
    return head


def _resolve_origin_push_url(repo: Path) -> tuple[str, str]:
    repo_dir = _ensure_repo_dir(repo)
    mirror = _run_git(
        repo_dir,
        ["config", "--bool", "--get", "remote.origin.mirror"],
        timeout=_LOCAL_TIMEOUT_S,
        op="config",
    )
    if mirror.returncode == 0 and mirror.stdout.strip() == "true":
        raise ValueError("origin mirror remote is not allowed")
    if mirror.returncode not in (0, 1):
        raise ValueError("invalid origin mirror configuration")

    proc = _run_git(
        repo_dir,
        ["remote", "get-url", "--push", "--all", "origin"],
        timeout=_LOCAL_TIMEOUT_S,
        op="remote",
    )
    if proc.returncode != 0:
        raise RuntimeError("origin remote is not configured")

    urls = proc.stdout.splitlines()
    if len(urls) != 1:
        raise ValueError("origin must resolve to a single push url")
    url = urls[0]
    if not url.strip() or url.startswith("-") or "\x00" in url or "\r" in url or "\n" in url:
        raise ValueError("unsafe origin push url")
    fingerprint = hashlib.sha256(url.encode("utf-8")).hexdigest()
    return url, fingerprint


def _local_ref_oid(repo: Path, full_ref: str) -> str | None:
    proc = _run_git(
        repo,
        ["show-ref", "--verify", "--hash", full_ref],
        timeout=_LOCAL_TIMEOUT_S,
        op="show-ref",
    )
    if proc.returncode == 1:
        return None
    if proc.returncode != 0:
        raise RuntimeError("failed to inspect local ref")
    oid = proc.stdout.strip()
    if not _OID_RE.fullmatch(oid):
        raise RuntimeError("unexpected local ref oid")
    return oid


def _peel_to_commit(repo: Path, ref_or_oid: str) -> str | None:
    proc = _run_git(
        repo,
        ["rev-parse", "--verify", "--quiet", f"{ref_or_oid}^{{commit}}"],
        timeout=_LOCAL_TIMEOUT_S,
        op="rev-parse",
    )
    if proc.returncode != 0:
        return None
    oid = proc.stdout.strip()
    return oid if _OID_RE.fullmatch(oid) else None


def _is_ancestor(repo: Path, ancestor_oid: str, descendant_oid: str) -> bool:
    proc = _run_git(
        repo,
        ["merge-base", "--is-ancestor", ancestor_oid, descendant_oid],
        timeout=_LOCAL_TIMEOUT_S,
        op="merge-base",
    )
    return proc.returncode == 0


def _ls_remote_refs(repo: Path, push_url: str, patterns: list[str]) -> dict[str, str]:
    proc = _run_git(
        repo,
        ["ls-remote", "--", push_url, *patterns],
        timeout=_REMOTE_TIMEOUT_S,
        op="ls-remote",
    )
    if proc.returncode != 0:
        raise RuntimeError("failed to inspect origin push destination")
    refs: dict[str, str] = {}
    for line in proc.stdout.splitlines():
        if not line:
            continue
        parts = line.split("\t", 1)
        if len(parts) != 2 or not _OID_RE.fullmatch(parts[0]):
            raise RuntimeError("unexpected ls-remote response")
        refs[parts[1]] = parts[0]
    return refs


def validate_tag(repo: Path, tag: str) -> None:
    """Validate that ``tag`` is a safe Git tag name free of option injection."""
    _validate_ref_name(repo, tag, kind="tag", prefix="refs/tags/")


def origin_id(repo: Path) -> str:
    """Return the SHA-256 fingerprint of the single resolved origin push URL."""
    _, fingerprint = _resolve_origin_push_url(repo)
    return fingerprint


def ensure_tag(repo: Path, tag: str, head: str) -> None:
    """Ensure an annotated tag exists at ``head``; fail closed on conflict."""
    repo_dir = _ensure_repo_dir(repo)
    validate_tag(repo_dir, tag)
    commit_oid = _validate_commit_oid(repo_dir, head)

    tag_ref = f"refs/tags/{tag}"
    existing_oid = _local_ref_oid(repo_dir, tag_ref)
    if existing_oid is not None:
        if _peel_to_commit(repo_dir, existing_oid) != commit_oid:
            raise RuntimeError("existing local tag conflicts with pinned head")
        return

    proc = _run_git(
        repo_dir,
        ["-c", "tag.gpgSign=false", "tag", "-a", "-m", f"Release {tag}", "--", tag, commit_oid],
        timeout=_LOCAL_TIMEOUT_S,
        op="tag",
    )
    if proc.returncode != 0:
        raise RuntimeError("failed to create annotated tag")


def ensure_push(
    repo: Path,
    branch: str,
    head: str,
    tag: str | None,
    expected_origin: str,
) -> None:
    """Idempotently and atomically push pinned ``head`` (and optional tag) to origin."""
    repo_dir = _ensure_repo_dir(repo)
    _validate_ref_name(repo_dir, branch, kind="branch", prefix="refs/heads/")
    commit_oid = _validate_commit_oid(repo_dir, head)
    if not isinstance(expected_origin, str) or not expected_origin:
        raise ValueError("expected_origin must be a non-empty fingerprint")

    local_tag_oid: str | None = None
    tag_ref: str | None = None
    if tag is not None:
        validate_tag(repo_dir, tag)
        tag_ref = f"refs/tags/{tag}"
        local_tag_oid = _local_ref_oid(repo_dir, tag_ref)
        if local_tag_oid is None:
            raise RuntimeError("local tag does not exist")
        if _peel_to_commit(repo_dir, local_tag_oid) != commit_oid:
            raise RuntimeError("local tag does not match pinned head")

    push_url, current_origin = _resolve_origin_push_url(repo_dir)
    if not hmac.compare_digest(current_origin, expected_origin):
        raise RuntimeError("origin fingerprint mismatch")

    branch_ref = f"refs/heads/{branch}"
    patterns = [branch_ref]
    if tag_ref is not None:
        patterns.extend([tag_ref, f"{tag_ref}^{{}}"])

    remote_refs = _ls_remote_refs(repo_dir, push_url, patterns)
    refspecs: list[str] = []

    remote_branch = remote_refs.get(branch_ref)
    if remote_branch is None:
        refspecs.append(f"{commit_oid}:{branch_ref}")
    elif remote_branch != commit_oid:
        if not _is_ancestor(repo_dir, remote_branch, commit_oid):
            raise RuntimeError("remote branch cannot be fast-forwarded to pinned head")
        refspecs.append(f"{commit_oid}:{branch_ref}")

    push_tag = False
    if tag_ref is not None and local_tag_oid is not None:
        remote_tag = remote_refs.get(tag_ref)
        remote_tag_peeled = remote_refs.get(f"{tag_ref}^{{}}")
        if remote_tag is None:
            refspecs.append(f"{local_tag_oid}:{tag_ref}")
            push_tag = True
        else:
            remote_tag_target = remote_tag_peeled or remote_tag
            if remote_tag_target != commit_oid:
                raise RuntimeError("remote tag conflicts with pinned head")

    if not refspecs:
        return

    push_url_now, current_origin_now = _resolve_origin_push_url(repo_dir)
    if not hmac.compare_digest(current_origin_now, expected_origin) or push_url_now != push_url:
        raise RuntimeError("origin fingerprint mismatch")

    proc = _run_git(
        repo_dir,
        [
            "-c",
            "push.followTags=false",
            "push",
            "--atomic",
            "--no-follow-tags",
            "--",
            "origin",
            *refspecs,
        ],
        timeout=_REMOTE_TIMEOUT_S,
        op="push",
    )
    if proc.returncode != 0:
        raise RuntimeError("git push failed")

    post_refs = _ls_remote_refs(repo_dir, push_url, patterns)
    if post_refs.get(branch_ref) != commit_oid:
        raise RuntimeError("post-push branch verification failed")
    if tag_ref is not None and local_tag_oid is not None:
        post_tag = post_refs.get(tag_ref)
        post_tag_peeled = post_refs.get(f"{tag_ref}^{{}}")
        post_tag_target = post_tag_peeled or post_tag
        if post_tag is None or post_tag_target != commit_oid:
            raise RuntimeError("post-push tag verification failed")
        if push_tag and post_tag != local_tag_oid:
            raise RuntimeError("post-push tag object verification failed")
