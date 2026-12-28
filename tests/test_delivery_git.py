"""Offline tests for baton.delivery_git using real local bare origins."""

from __future__ import annotations

import hashlib
import subprocess
from pathlib import Path

import pytest

from baton import delivery_git
from baton.delivery_git import ensure_push, ensure_tag, origin_id, validate_tag


def _git(cwd: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", *args],
        cwd=str(cwd),
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=True,
    )
    return proc.stdout.strip()


def _init_bare(path: Path) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    _git(path, "init", "--bare", "-b", "main")
    return path


def _init_repo(repo: Path, origin: Path | None = None) -> str:
    repo.mkdir(parents=True, exist_ok=True)
    _git(repo, "init", "-b", "main")
    _git(repo, "config", "user.name", "Test Bot")
    _git(repo, "config", "user.email", "test@baton.local")
    if origin is not None:
        _git(repo, "remote", "add", "origin", str(origin))
    return _commit(repo, "file.txt", "v1\n", "initial commit")


def _commit(repo: Path, rel_path: str, content: str, msg: str) -> str:
    target = repo / rel_path
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(content, encoding="utf-8")
    _git(repo, "add", rel_path)
    _git(repo, "commit", "-m", msg)
    return _git(repo, "rev-parse", "HEAD")


def test_validate_tag_accepts_safe_and_rejects_injection(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _init_repo(repo)

    for valid in ("v1.0.0", "v0.18.0-rc.1", "v1.0.0+build.42", "release/2026.12.28", "_v1"):
        validate_tag(repo, valid)

    invalid_tags = [
        "",
        "-f",
        "--force",
        "--delete",
        "--",
        "+v1.0.0",
        "refs/tags/v1.0.0",
        "v1..0",
        ".v1.0",
        "v1.0.",
        "v1.0.lock",
        "release/v1.lock/x",
        "v1.0:refs/heads/main",
        "v1 0",
        "v1\nv2",
        "v1@{0}",
        "@",
        "v1*0",
        "v1~1",
        "v1^1",
        "v1\\0",
        "a//b",
        "a/.b",
    ]
    for bad in invalid_tags:
        with pytest.raises(ValueError):
            validate_tag(repo, bad)


def test_origin_id_fingerprint_and_config_guards(tmp_path: Path) -> None:
    bare_a = _init_bare(tmp_path / "secret-url-marker" / "bare_a.git")
    bare_b = _init_bare(tmp_path / "bare_b.git")
    repo = tmp_path / "repo"
    _init_repo(repo, origin=bare_a)

    fp_a = origin_id(repo)
    assert fp_a == hashlib.sha256(str(bare_a).encode("utf-8")).hexdigest()
    assert "secret-url-marker" not in fp_a

    # Separate single pushurl controls fingerprint
    _git(repo, "remote", "set-url", "--push", "origin", str(bare_b))
    fp_b = origin_id(repo)
    assert fp_b == hashlib.sha256(str(bare_b).encode("utf-8")).hexdigest()
    assert fp_b != fp_a

    # Multiple push URLs rejected
    _git(repo, "remote", "set-url", "--add", "--push", "origin", str(bare_a))
    with pytest.raises(ValueError):
        origin_id(repo)

    # Reset to single URL, test mirror rejection
    _git(repo, "config", "--unset-all", "remote.origin.pushurl")
    _git(repo, "config", "remote.origin.mirror", "true")
    with pytest.raises(ValueError):
        origin_id(repo)

    # Multiple fetch URLs without pushurl rejected (all act as push URLs)
    _git(repo, "config", "--unset-all", "remote.origin.mirror")
    _git(repo, "remote", "set-url", "--add", "origin", str(bare_b))
    with pytest.raises(ValueError):
        origin_id(repo)

    # Missing origin rejected
    _git(repo, "remote", "remove", "origin")
    with pytest.raises(RuntimeError):
        origin_id(repo)


def test_origin_id_resolves_push_instead_of_offline(tmp_path: Path) -> None:
    bare_rewritten = _init_bare(tmp_path / "rewritten" / "repo.git")
    repo = tmp_path / "repo"
    c1 = _init_repo(repo)
    _git(repo, "remote", "add", "origin", "https://offline.invalid/repo.git")
    prefix = (tmp_path / "rewritten").as_posix() + "/"
    _git(repo, "config", f"url.{prefix}.pushInsteadOf", "https://offline.invalid/")

    expected = hashlib.sha256(f"{prefix}repo.git".encode("utf-8")).hexdigest()
    assert origin_id(repo) == expected

    ensure_push(repo, "main", c1, None, expected)
    assert _git(bare_rewritten, "rev-parse", "refs/heads/main") == c1


def test_ensure_tag_annotated_idempotent_and_conflict(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    c1 = _init_repo(repo)
    c2 = _commit(repo, "file.txt", "v2\n", "second commit")

    ensure_tag(repo, "v1.0.0", c1)
    assert _git(repo, "cat-file", "-t", "refs/tags/v1.0.0") == "tag"
    tag_oid = _git(repo, "show-ref", "--verify", "--hash", "refs/tags/v1.0.0")
    assert tag_oid != c1
    assert _git(repo, "rev-parse", "refs/tags/v1.0.0^{commit}") == c1

    # Idempotent retry preserves existing annotated tag object
    ensure_tag(repo, "v1.0.0", c1)
    assert _git(repo, "show-ref", "--verify", "--hash", "refs/tags/v1.0.0") == tag_oid

    # Conflicting head fails closed without overwriting
    with pytest.raises(RuntimeError):
        ensure_tag(repo, "v1.0.0", c2)
    assert _git(repo, "rev-parse", "refs/tags/v1.0.0^{commit}") == c1

    # Short/symbolic or unknown head rejected
    with pytest.raises(ValueError):
        ensure_tag(repo, "v1.0.1", "HEAD")
    with pytest.raises(ValueError):
        ensure_tag(repo, "v1.0.1", c1[:12])
    with pytest.raises(ValueError):
        ensure_tag(repo, "v1.0.1", "0" * 40)


def test_ensure_push_initial_retry_and_partial_reconcile(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    bare = _init_bare(tmp_path / "origin.git")
    repo = tmp_path / "repo"
    c1 = _init_repo(repo, origin=bare)
    oid = origin_id(repo)

    ensure_tag(repo, "v1.0.0", c1)
    local_tag_oid = _git(repo, "show-ref", "--verify", "--hash", "refs/tags/v1.0.0")

    ensure_push(repo, "main", c1, "v1.0.0", oid)
    assert _git(bare, "rev-parse", "refs/heads/main") == c1
    assert _git(bare, "show-ref", "--verify", "--hash", "refs/tags/v1.0.0") == local_tag_oid
    assert _git(bare, "cat-file", "-t", "refs/tags/v1.0.0") == "tag"
    assert _git(bare, "rev-parse", "refs/tags/v1.0.0^{commit}") == c1

    # Full retry skips git push completely
    calls: list[tuple[str, list[str]]] = []
    real_run_git = delivery_git._run_git

    def _spy(repo_arg: Path, args: list[str], *, timeout: float, op: str):
        calls.append((op, list(args)))
        return real_run_git(repo_arg, args, timeout=timeout, op=op)

    monkeypatch.setattr(delivery_git, "_run_git", _spy)
    ensure_push(repo, "main", c1, "v1.0.0", oid)
    assert not any(op == "push" for op, _ in calls)

    # Partial retry: fast-forward branch first, then push only newly added tag
    calls.clear()
    c2 = _commit(repo, "file.txt", "v2\n", "release 2")
    ensure_push(repo, "main", c2, None, oid)
    assert _git(bare, "rev-parse", "refs/heads/main") == c2

    calls.clear()
    ensure_tag(repo, "v1.1.0", c2)
    tag2_oid = _git(repo, "show-ref", "--verify", "--hash", "refs/tags/v1.1.0")
    ensure_push(repo, "main", c2, "v1.1.0", oid)
    push_cmds = [args for op, args in calls if op == "push"]
    assert len(push_cmds) == 1
    assert f"{c2}:refs/heads/main" not in push_cmds[0]
    assert f"{tag2_oid}:refs/tags/v1.1.0" in push_cmds[0]
    assert _git(bare, "show-ref", "--verify", "--hash", "refs/tags/v1.1.0") == tag2_oid


def test_ensure_push_pins_exact_head_and_disables_follow_tags(tmp_path: Path) -> None:
    bare = _init_bare(tmp_path / "origin.git")
    repo = tmp_path / "repo"
    c1 = _init_repo(repo, origin=bare)
    _git(repo, "config", "push.followTags", "true")
    ensure_tag(repo, "v0.1.0-unrequested", c1)
    c2 = _commit(repo, "file.txt", "v2\n", "local ahead commit")
    assert _git(repo, "rev-parse", "refs/heads/main") == c2

    oid = origin_id(repo)
    ensure_push(repo, "main", c1, None, oid)

    # Origin received pinned c1 (not local main c2) and did NOT receive unrequested tag
    assert _git(bare, "rev-parse", "refs/heads/main") == c1
    assert _git(bare, "tag", "--list") == ""


def test_ensure_push_rejects_non_fast_forward_without_partial_tag(tmp_path: Path) -> None:
    bare = _init_bare(tmp_path / "origin.git")
    repo = tmp_path / "repo"
    c1 = _init_repo(repo, origin=bare)
    oid = origin_id(repo)
    ensure_push(repo, "main", c1, None, oid)

    # Another clone advances bare origin
    peer = tmp_path / "peer"
    _git(tmp_path, "clone", str(bare), str(peer))
    _git(peer, "config", "user.name", "Peer Bot")
    _git(peer, "config", "user.email", "peer@baton.local")
    c_remote = _commit(peer, "peer.txt", "remote\n", "peer commit")
    _git(peer, "push", "origin", "main")

    # Local repo diverges
    c_local = _commit(repo, "local.txt", "local\n", "local diverged commit")
    ensure_tag(repo, "v2.0.0", c_local)

    with pytest.raises(RuntimeError):
        ensure_push(repo, "main", c_local, "v2.0.0", oid)

    assert _git(bare, "rev-parse", "refs/heads/main") == c_remote
    assert _git(bare, "tag", "--list") == ""


def test_ensure_push_rejects_conflicting_remote_tag_without_advancing_branch(
    tmp_path: Path,
) -> None:
    bare = _init_bare(tmp_path / "origin.git")
    repo = tmp_path / "repo"
    c1 = _init_repo(repo, origin=bare)
    oid = origin_id(repo)
    ensure_tag(repo, "v1.0.0", c1)
    ensure_push(repo, "main", c1, "v1.0.0", oid)

    # Local advances main and forcibly points local v1.0.0 to c2
    c2 = _commit(repo, "file.txt", "v2\n", "second commit")
    _git(repo, "tag", "-f", "-a", "-m", "conflict", "v1.0.0", c2)

    with pytest.raises(RuntimeError):
        ensure_push(repo, "main", c2, "v1.0.0", oid)

    # Branch must stay at c1 and remote tag must remain at c1
    assert _git(bare, "rev-parse", "refs/heads/main") == c1
    assert _git(bare, "rev-parse", "refs/tags/v1.0.0^{commit}") == c1


def test_ensure_push_refuses_moved_origin_and_uses_pushurl(tmp_path: Path) -> None:
    bare_fetch = _init_bare(tmp_path / "fetch.git")
    bare_push = _init_bare(tmp_path / "push.git")
    bare_moved = _init_bare(tmp_path / "moved.git")
    repo = tmp_path / "repo"
    c1 = _init_repo(repo, origin=bare_fetch)
    _git(repo, "remote", "set-url", "--push", "origin", str(bare_push))

    oid_push = origin_id(repo)
    ensure_push(repo, "main", c1, None, oid_push)
    assert _git(bare_push, "rev-parse", "refs/heads/main") == c1
    assert _git(bare_fetch, "for-each-ref") == ""

    # Move push destination and verify refusal with stale fingerprint
    c2 = _commit(repo, "file.txt", "v2\n", "after move")
    _git(repo, "remote", "set-url", "--push", "origin", str(bare_moved))
    with pytest.raises(RuntimeError):
        ensure_push(repo, "main", c2, None, oid_push)
    assert _git(bare_moved, "for-each-ref") == ""


def test_errors_and_timeouts_never_leak_url_or_raw_stderr(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    missing = tmp_path / "secret-cred-token-999" / "missing.git"
    repo = tmp_path / "repo"
    c1 = _init_repo(repo, origin=missing)
    oid = origin_id(repo)

    with pytest.raises(RuntimeError) as exc_info:
        ensure_push(repo, "main", c1, None, oid)
    assert "secret-cred-token-999" not in str(exc_info.value)

    def _timeout_run(*args, **kwargs):
        raise subprocess.TimeoutExpired(
            cmd=["git", "ls-remote", "--", "https://secret-cred-token-999@offline.invalid/r.git"],
            timeout=1.0,
            stderr="fatal: secret-cred-token-999",
        )

    monkeypatch.setattr(subprocess, "run", _timeout_run)
    with pytest.raises(RuntimeError) as timeout_exc:
        delivery_git._ls_remote_refs(repo, "https://secret-cred-token-999@offline.invalid/r.git", ["refs/heads/main"])
    assert "secret-cred-token-999" not in str(timeout_exc.value)
    assert timeout_exc.value.__cause__ is None
