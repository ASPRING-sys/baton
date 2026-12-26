"""Reentrant, process-shared mutexes backed by persistent lock files."""

from __future__ import annotations

import errno
import os
import threading
import weakref
from pathlib import Path
from typing import BinaryIO

if os.name == "nt":
    import msvcrt
else:
    import fcntl


def _try_lock(file: BinaryIO) -> bool:
    if os.name == "nt":
        # Windows permits locking beyond EOF, including on an empty file.
        file.seek(0)
        try:
            msvcrt.locking(file.fileno(), msvcrt.LK_NBLCK, 1)
        except OSError as exc:
            if exc.errno != errno.EACCES or getattr(exc, "winerror", None) not in (None, 33):
                raise
            return False
    else:
        try:
            fcntl.flock(file.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            if exc.errno not in (errno.EAGAIN, errno.EWOULDBLOCK):
                raise
            return False
    return True


def _unlock(file: BinaryIO) -> None:
    try:
        if os.name == "nt":
            file.seek(0)
            msvcrt.locking(file.fileno(), msvcrt.LK_UNLCK, 1)
        else:
            fcntl.flock(file.fileno(), fcntl.LOCK_UN)
    finally:
        file.close()


class FileMutex:
    """One thread may nest acquisitions. Any thread may release the last level."""

    def __init__(self, path: Path) -> None:
        self._path = path.absolute()
        self._condition = threading.Condition()
        self._file: BinaryIO | None = None
        self._owner: threading.Thread | None = None
        self._depth = 0
        if hasattr(os, "register_at_fork"):
            _instances.add(self)

    def _probe(self) -> BinaryIO | None:
        # Keep open errors (including permission failures) distinct from contention.
        self._path.parent.mkdir(parents=True, exist_ok=True)
        file = self._path.open("a+b", buffering=0)
        try:
            if _try_lock(file):
                return file
        except BaseException:
            file.close()
            raise
        file.close()
        return None

    def acquire(self, blocking: bool = True) -> bool:
        caller = threading.current_thread()
        with self._condition:
            while True:
                if self._owner is caller:
                    self._depth += 1
                    return True
                if self._file is None:
                    self._file = self._probe()
                    if self._file is not None:
                        self._owner = caller
                        self._depth = 1
                        return True
                if not blocking:
                    return False
                # Other instances and processes cannot notify this condition.
                self._condition.wait(timeout=0.025 if self._file is None else None)

    def release(self) -> None:
        with self._condition:
            if self._file is None:
                raise RuntimeError("release of unlocked FileMutex")
            if self._depth > 1:
                if self._owner is not threading.current_thread():
                    raise RuntimeError("only the owner can release a nested FileMutex")
                self._depth -= 1
                return
            try:
                _unlock(self._file)
            finally:
                self._file = self._owner = None
                self._depth = 0
                self._condition.notify_all()

    def locked(self) -> bool:
        with self._condition:
            if self._file is not None:
                return True
            file = self._probe()
            if file is None:
                return True
            _unlock(file)
            return False

    def __enter__(self) -> FileMutex:
        self.acquire()
        return self

    def __exit__(self, exc_type, exc_value, traceback) -> None:
        self.release()


if hasattr(os, "register_at_fork"):
    _instances: weakref.WeakSet[FileMutex] = weakref.WeakSet()

    def _after_fork() -> None:
        for mutex in _instances:
            # LOCK_UN here would also unlock the parent's shared file description.
            mutex._condition = threading.Condition()
            if mutex._file is not None:
                mutex._file.close()
                mutex._file = mutex._owner = None
                mutex._depth = 0

    os.register_at_fork(after_in_child=_after_fork)
