"""Tests for read-only host process identity helpers."""

from __future__ import annotations

import os
import subprocess
import sys

import pytest

from baton import host_process
from baton.host_process import _parse_linux_proc_stat, host_exited, process_token


def test_current_process_token_is_stable():
    pid = os.getpid()
    tok1 = process_token(pid)
    tok2 = process_token(pid)
    assert isinstance(tok1, str) and tok1
    assert tok1 == tok2
    assert host_exited(pid, tok1) is False


@pytest.mark.parametrize("bad_pid", [0, -1, -42, True, False, "123"])
def test_invalid_pid_rejected(bad_pid):
    with pytest.raises(ValueError):
        process_token(bad_pid)  # type: ignore[arg-type]
    assert host_exited(bad_pid, "tok") is False  # type: ignore[arg-type]


def test_subprocess_lifecycle_and_exit():
    proc = subprocess.Popen(
        [
            sys.executable,
            "-c",
            "import sys; print('ready', flush=True); sys.stdin.readline()",
        ],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
    )
    try:
        assert proc.stdout is not None
        assert proc.stdout.readline().strip() == b"ready"
        tok = process_token(proc.pid)
        assert isinstance(tok, str) and tok
        assert host_exited(proc.pid, tok) is False

        assert proc.stdin is not None
        proc.stdin.write(b"\n")
        proc.stdin.flush()
        proc.stdin.close()
        assert proc.wait(timeout=5) == 0

        assert process_token(proc.pid) is None
        assert host_exited(proc.pid, tok) is True
    finally:
        if proc.poll() is None:
            if proc.stdin and not proc.stdin.closed:
                proc.stdin.close()
            proc.wait(timeout=5)
        if proc.stdout and not proc.stdout.closed:
            proc.stdout.close()


def test_pid_reuse_counts_as_exited(monkeypatch):
    pid = os.getpid()
    current = process_token(pid)
    assert current is not None
    assert host_exited(pid, f"{current}:stale") is True

    monkeypatch.setattr(host_process, "process_token", lambda p: f"reused:{p}:999")
    assert host_exited(12345, "reused:12345:111") is True
    assert host_exited(12345, "reused:12345:999") is False


def test_unknown_and_permission_denied_fail_closed(monkeypatch):
    def _deny(_pid: int):
        raise PermissionError("access denied")

    def _unknown(_pid: int):
        raise OSError("unknown error")

    monkeypatch.setattr(host_process, "process_token", _deny)
    assert host_exited(12345, "tok") is False

    monkeypatch.setattr(host_process, "process_token", _unknown)
    assert host_exited(12345, "tok") is False

    assert host_exited(os.getpid(), "") is False


def test_linux_proc_stat_parsing_spaces_and_zombies():
    rest = " ".join(["1"] * 18 + ["987654321", "0"])
    alive_stat = f"42 (my (weird) proc name) S {rest}\n"
    assert _parse_linux_proc_stat(42, alive_stat) == "linux:42:987654321"

    zombie_stat = f"42 (my proc) Z {rest}\n"
    assert _parse_linux_proc_stat(42, zombie_stat) is None

    dead_stat = f"42 (my proc) X {rest}\n"
    assert _parse_linux_proc_stat(42, dead_stat) is None

    with pytest.raises(OSError):
        _parse_linux_proc_stat(42, "42 malformed without parens")
