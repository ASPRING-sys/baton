from __future__ import annotations

import errno
import multiprocessing
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from agenttree.supervisor.locks import FileMutex


def test_nested_and_independent_instances(tmp_path: Path) -> None:
    path = tmp_path / "runtime.lock"
    mutex, other = FileMutex(path), FileMutex(path)
    assert not mutex.locked()
    with mutex:
        with mutex:
            assert mutex.locked() and other.locked()
            assert not other.acquire(False)
        assert not other.acquire(False)
    assert other.acquire(False)
    other.release()
    assert path.is_file()


def test_thread_contention_and_collector_release(tmp_path: Path) -> None:
    mutex = FileMutex(tmp_path / "runtime.lock")
    with ThreadPoolExecutor(max_workers=1) as worker:
        assert mutex.acquire(False)
        with mutex:
            assert not worker.submit(mutex.acquire, False).result(timeout=5)
            with pytest.raises(RuntimeError):
                worker.submit(mutex.release).result(timeout=5)
        worker.submit(mutex.release).result(timeout=5)
        assert not mutex.locked()
        with mutex:
            waiting = worker.submit(mutex.acquire)
        assert waiting.result(timeout=5)
        mutex.release()


def _hold_until_killed(path: Path, pipe) -> None:
    with FileMutex(path):
        pipe.send("locked")
        pipe.recv()


def test_process_contention_and_death(tmp_path: Path) -> None:
    path = tmp_path / "runtime.lock"
    mutex = FileMutex(path)
    ctx = multiprocessing.get_context("spawn")
    parent, child = ctx.Pipe()
    with parent, child:
        process = ctx.Process(target=_hold_until_killed, args=(path, child))
        process.start()
        try:
            assert parent.poll(15) and parent.recv() == "locked"
            assert mutex.locked()
            assert not mutex.acquire(False)
        finally:
            process.kill()
            process.join(timeout=10)
            assert process.exitcode is not None
            process.close()
    assert path.is_file()
    assert mutex.acquire(False)
    mutex.release()


def test_open_error_is_not_contention(tmp_path: Path, monkeypatch) -> None:
    mutex = FileMutex(tmp_path / "runtime.lock")

    def denied(*args, **kwargs):
        raise PermissionError(errno.EACCES, "access denied")

    monkeypatch.setattr(Path, "open", denied)
    with pytest.raises(PermissionError):
        mutex.acquire(False)
    with pytest.raises(PermissionError):
        mutex.locked()
