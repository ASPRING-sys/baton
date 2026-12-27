"""OS-backed process tree lifecycle management (Windows Job Object + POSIX fallback).

Guarantees deterministic, thread-safe, orphan-free termination of agent subtrees
and verify commands:
- On Windows, attaches the child process to a KILL_ON_JOB_CLOSE Job Object and
  validates Win32 API return codes (fail-closed on assignment failure if alive).
- Protects Job handle termination/closing with a per-tree lock to prevent double-close
  or use-after-close races between wait_child and prune_subtree.
- Coordinates single-owner stdin delivery before communicate() and bounds post-kill
  pipe draining so timeouts/KILL never hang indefinitely.
"""

from __future__ import annotations

import os
import signal
import subprocess
import sys
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

IS_WINDOWS = sys.platform == "win32"

if IS_WINDOWS:
    import ctypes
    from ctypes import wintypes

    _kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

    JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE = 0x00002000
    JobObjectExtendedLimitInformation = 9
    PROCESS_SET_QUOTA = 0x0100
    PROCESS_TERMINATE = 0x0001
    PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
    STILL_ACTIVE = 259

    class _IO_COUNTERS(ctypes.Structure):
        _fields_ = [
            ("ReadOperationCount", ctypes.c_uint64),
            ("WriteOperationCount", ctypes.c_uint64),
            ("OtherOperationCount", ctypes.c_uint64),
            ("ReadTransferCount", ctypes.c_uint64),
            ("WriteTransferCount", ctypes.c_uint64),
            ("OtherTransferCount", ctypes.c_uint64),
        ]

    class _JOBOBJECT_BASIC_LIMIT_INFORMATION(ctypes.Structure):
        _fields_ = [
            ("PerProcessUserTimeLimit", ctypes.c_int64),
            ("PerJobUserTimeLimit", ctypes.c_int64),
            ("LimitFlags", wintypes.DWORD),
            ("MinimumWorkingSetSize", ctypes.c_size_t),
            ("MaximumWorkingSetSize", ctypes.c_size_t),
            ("ActiveProcessLimit", wintypes.DWORD),
            ("Affinity", ctypes.c_size_t),
            ("PriorityClass", wintypes.DWORD),
            ("SchedulingClass", wintypes.DWORD),
        ]

    class _JOBOBJECT_EXTENDED_LIMIT_INFORMATION(ctypes.Structure):
        _fields_ = [
            ("BasicLimitInformation", _JOBOBJECT_BASIC_LIMIT_INFORMATION),
            ("IoInfo", _IO_COUNTERS),
            ("ProcessMemoryLimit", ctypes.c_size_t),
            ("JobMemoryLimit", ctypes.c_size_t),
            ("PeakProcessMemoryUsed", ctypes.c_size_t),
            ("PeakJobMemoryUsed", ctypes.c_size_t),
        ]

    _kernel32.CreateJobObjectW.argtypes = [ctypes.c_void_p, wintypes.LPCWSTR]
    _kernel32.CreateJobObjectW.restype = wintypes.HANDLE

    _kernel32.SetInformationJobObject.argtypes = [
        wintypes.HANDLE,
        ctypes.c_int,
        ctypes.c_void_p,
        wintypes.DWORD,
    ]
    _kernel32.SetInformationJobObject.restype = wintypes.BOOL

    _kernel32.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
    _kernel32.AssignProcessToJobObject.restype = wintypes.BOOL

    _kernel32.TerminateJobObject.argtypes = [wintypes.HANDLE, wintypes.UINT]
    _kernel32.TerminateJobObject.restype = wintypes.BOOL

    _kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    _kernel32.OpenProcess.restype = wintypes.HANDLE

    _kernel32.GetExitCodeProcess.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
    _kernel32.GetExitCodeProcess.restype = wintypes.BOOL

    _kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    _kernel32.CloseHandle.restype = wintypes.BOOL


def is_pid_alive(pid: int) -> bool:
    """Return True if an OS process with the given PID is currently running."""
    if pid <= 0:
        return False
    if IS_WINDOWS:
        handle = _kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
        if not handle:
            # ERROR_ACCESS_DENIED (5) means the process exists but is protected
            return ctypes.get_last_error() == 5
        try:
            exit_code = wintypes.DWORD(0)
            if not _kernel32.GetExitCodeProcess(handle, ctypes.byref(exit_code)):
                return False
            return exit_code.value == STILL_ACTIVE
        finally:
            _kernel32.CloseHandle(handle)
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True


class ManagedProcessTree:
    """Wraps a subprocess + descendants inside a thread-safe OS Job Object / process group."""

    def __init__(
        self,
        cmd: list[str] | str,
        *,
        cwd: Path,
        env: dict[str, str] | None = None,
        stdin_text: str | None = None,
        suppress_stderr: bool = False,
        shell: bool = False,
        interactive_stdin: bool = False,
    ) -> None:
        if interactive_stdin and stdin_text is not None:
            raise ValueError("interactive stdin and one-shot payload are mutually exclusive")
        self._state_lock = threading.Lock()
        self._job_handle: Any = None
        self._closed = False
        self._stdin_thread: threading.Thread | None = None
        self.suppress_stderr = suppress_stderr
        self.stdout_guard: Callable[[str], str | None] | None = None
        self.guard_reason: str | None = None

        popen_kwargs: dict[str, Any] = {
            "cwd": str(cwd),
            "env": env,
            "stdout": subprocess.PIPE,
            "stderr": subprocess.DEVNULL if suppress_stderr else subprocess.PIPE,
            "stdin": subprocess.PIPE if interactive_stdin or stdin_text is not None else subprocess.DEVNULL,
            "text": True,
            "encoding": "utf-8",
            "errors": "replace",
            "shell": shell,
        }

        if IS_WINDOWS:
            popen_kwargs["creationflags"] = subprocess.CREATE_NEW_PROCESS_GROUP
            self._job_handle = self._create_kill_on_close_job()
        else:
            popen_kwargs["start_new_session"] = True

        try:
            self.proc = subprocess.Popen(cmd, **popen_kwargs)
        except Exception:
            self.close()
            raise

        if IS_WINDOWS and self._job_handle:
            try:
                self._assign_pid_to_job(self.proc.pid)
            except Exception:
                # Fail-closed: never leave an unmanaged child outside the Job Object
                try:
                    self.proc.kill()
                except OSError:
                    pass
                self.close()
                raise

        # Single-owner stdin writer: detaches self.proc.stdin so communicate() never races it
        if stdin_text is not None and self.proc.stdin is not None:
            pipe = self.proc.stdin
            self.proc.stdin = None
            self._stdin_thread = threading.Thread(
                target=self._feed_stdin,
                args=(pipe, stdin_text),
                daemon=True,
            )
            self._stdin_thread.start()

    @staticmethod
    def _feed_stdin(stream: Any, payload: str) -> None:
        try:
            stream.write(payload)
            stream.flush()
        except (OSError, ValueError):
            pass
        finally:
            try:
                stream.close()
            except (OSError, ValueError):
                pass

    @staticmethod
    def _create_kill_on_close_job() -> Any:
        job = _kernel32.CreateJobObjectW(None, None)
        if not job:
            raise OSError(ctypes.get_last_error(), "CreateJobObjectW failed")
        info = _JOBOBJECT_EXTENDED_LIMIT_INFORMATION()
        info.BasicLimitInformation.LimitFlags = JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
        ok = _kernel32.SetInformationJobObject(
            job,
            JobObjectExtendedLimitInformation,
            ctypes.byref(info),
            ctypes.sizeof(info),
        )
        if not ok:
            err = ctypes.get_last_error()
            _kernel32.CloseHandle(job)
            raise OSError(err, "SetInformationJobObject failed")
        return job

    def _assign_pid_to_job(self, pid: int) -> None:
        proc_handle = _kernel32.OpenProcess(
            PROCESS_SET_QUOTA | PROCESS_TERMINATE, False, pid
        )
        if not proc_handle:
            # If the process already exited before assignment, no leak is possible
            if self.proc.poll() is not None:
                return
            raise OSError(ctypes.get_last_error(), f"OpenProcess({pid}) failed")
        try:
            ok = _kernel32.AssignProcessToJobObject(self._job_handle, proc_handle)
            if not ok and self.proc.poll() is None:
                raise OSError(
                    ctypes.get_last_error(),
                    f"AssignProcessToJobObject({pid}) failed",
                )
        finally:
            _kernel32.CloseHandle(proc_handle)

    @property
    def pid(self) -> int:
        return self.proc.pid

    def is_running(self) -> bool:
        return self.proc.poll() is None

    def _close_pipes(self) -> None:
        for stream in (self.proc.stdin, self.proc.stdout, self.proc.stderr):
            if stream is not None:
                try:
                    stream.close()
                except (OSError, ValueError):
                    pass

    def _collect_guarded(self, timeout_s: float | None) -> tuple[int, str, str, bool]:
        """Consume a single JSONL stream live while keeping usage emitted before a stop."""
        assert self.suppress_stderr and self.proc.stdout is not None
        stream, guard = self.proc.stdout, self.stdout_guard
        assert guard is not None
        lines: list[str] = []

        def drain() -> None:
            with stream:
                for line in stream:
                    lines.append(line)
                    if not self.guard_reason:
                        self.guard_reason = guard(line)
                        if self.guard_reason:
                            self.terminate_tree(exit_code=125, close_pipes=False)

        reader = threading.Thread(target=drain, daemon=True)
        reader.start()
        expired = False
        try:
            self.proc.wait(timeout=timeout_s)
        except subprocess.TimeoutExpired:
            expired = True
            self.terminate_tree(exit_code=124, close_pipes=False)
        reader.join(timeout=2.0)
        if reader.is_alive():
            self.terminate_tree(close_pipes=False)
            reader.join(timeout=2.0)
        code = 124 if expired else (125 if self.guard_reason else self.proc.returncode)
        return code, "".join(lines), "", expired

    def wait_and_collect(self, timeout_s: float | None = None) -> tuple[int, str, str, bool]:
        """Wait for single-owner stdin delivery and process completion; bounded drain on timeout."""
        try:
            if self._stdin_thread is not None:
                self._stdin_thread.join(timeout=timeout_s)
            if self.stdout_guard is not None:
                return self._collect_guarded(timeout_s)
            stdout, stderr = self.proc.communicate(timeout=timeout_s)
            return self.proc.returncode, stdout or "", "" if self.suppress_stderr else (stderr or ""), False
        except subprocess.TimeoutExpired:
            self.terminate_tree(exit_code=124)
            try:
                stdout, stderr = self.proc.communicate(timeout=2.0)
            except subprocess.TimeoutExpired:
                self._close_pipes()
                stdout, stderr = "", ""
            return 124, stdout or "", "" if self.suppress_stderr else (stderr or ""), True
        finally:
            self.close()

    def terminate_tree(self, *, exit_code: int = 137, close_pipes: bool = True) -> None:
        """Atomically terminate the process and EVERY descendant process (thread-safe)."""
        with self._state_lock:
            job_handle = self._job_handle if (IS_WINDOWS and not self._closed) else None
            if job_handle:
                ok = _kernel32.TerminateJobObject(job_handle, exit_code)
                if not ok and self.proc.poll() is None:
                    try:
                        self.proc.kill()
                    except OSError:
                        pass
            elif not IS_WINDOWS:
                try:
                    if hasattr(os, "killpg"):
                        os.killpg(os.getpgid(self.proc.pid), signal.SIGKILL)
                    else:
                        self.proc.kill()
                except (ProcessLookupError, OSError):
                    try:
                        self.proc.kill()
                    except OSError:
                        pass
            else:
                if self.proc.poll() is None:
                    try:
                        self.proc.kill()
                    except OSError:
                        pass

        try:
            self.proc.wait(timeout=3.0)
        except subprocess.TimeoutExpired:
            try:
                self.proc.kill()
            except OSError:
                pass
        if close_pipes:
            self._close_pipes()

    def close(self) -> None:
        with self._state_lock:
            if IS_WINDOWS and self._job_handle and not self._closed:
                _kernel32.CloseHandle(self._job_handle)
                self._job_handle = None
                self._closed = True


@dataclass(frozen=True, slots=True)
class ManagedCommandOutput:
    exit_code: int
    stdout: str
    stderr: str
    timed_out: bool


def run_managed_command(
    cmd: list[str] | str,
    *,
    cwd: Path,
    env: dict[str, str] | None = None,
    stdin_text: str | None = None,
    suppress_stderr: bool = False,
    timeout_s: float | None = 120.0,
    shell: bool = False,
) -> ManagedCommandOutput:
    """Run a command inside a ManagedProcessTree so timeout/errors leave zero orphan children."""
    tree = ManagedProcessTree(
        cmd,
        cwd=cwd,
        env=env,
        stdin_text=stdin_text,
        suppress_stderr=suppress_stderr,
        shell=shell,
    )
    code, out, err, timed_out = tree.wait_and_collect(timeout_s=timeout_s)
    return ManagedCommandOutput(
        exit_code=code,
        stdout=out,
        stderr=err,
        timed_out=timed_out,
    )
