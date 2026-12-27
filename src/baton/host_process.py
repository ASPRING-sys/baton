"""Read-only host process identity helpers for Baton detached daemons."""

from __future__ import annotations

import ctypes
import functools
import os
import subprocess
import sys

__all__ = ["process_token", "host_exited"]

_PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
_STILL_ACTIVE = 259
_ERROR_INVALID_PARAMETER = 87
_WIN32_MAX_PID = 0xFFFFFFFF


def _validate_pid(pid: int) -> int:
    if isinstance(pid, bool) or not isinstance(pid, int) or pid <= 0:
        raise ValueError(f"pid must be a positive integer, got {pid!r}")
    return pid


@functools.lru_cache(maxsize=1)
def _load_win32_kernel32():
    from ctypes import wintypes

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    kernel32.OpenProcess.restype = wintypes.HANDLE
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel32.CloseHandle.restype = wintypes.BOOL
    kernel32.GetProcessTimes.argtypes = [
        wintypes.HANDLE,
        ctypes.POINTER(wintypes.FILETIME),
        ctypes.POINTER(wintypes.FILETIME),
        ctypes.POINTER(wintypes.FILETIME),
        ctypes.POINTER(wintypes.FILETIME),
    ]
    kernel32.GetProcessTimes.restype = wintypes.BOOL
    kernel32.GetExitCodeProcess.argtypes = [
        wintypes.HANDLE,
        ctypes.POINTER(wintypes.DWORD),
    ]
    kernel32.GetExitCodeProcess.restype = wintypes.BOOL
    return kernel32, wintypes


def _windows_process_token(pid: int) -> str | None:
    if pid > _WIN32_MAX_PID:
        return None
    kernel32, wintypes = _load_win32_kernel32()
    handle = kernel32.OpenProcess(_PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
    if not handle:
        err = ctypes.get_last_error()
        if err == _ERROR_INVALID_PARAMETER:
            return None
        raise ctypes.WinError(err)
    try:
        creation = wintypes.FILETIME()
        exit_time = wintypes.FILETIME()
        kernel_time = wintypes.FILETIME()
        user_time = wintypes.FILETIME()
        if not kernel32.GetProcessTimes(
            handle,
            ctypes.byref(creation),
            ctypes.byref(exit_time),
            ctypes.byref(kernel_time),
            ctypes.byref(user_time),
        ):
            raise ctypes.WinError(ctypes.get_last_error())

        exit_code = wintypes.DWORD()
        if not kernel32.GetExitCodeProcess(handle, ctypes.byref(exit_code)):
            raise ctypes.WinError(ctypes.get_last_error())

        if exit_code.value != _STILL_ACTIVE:
            return None
        if exit_time.dwLowDateTime != 0 or exit_time.dwHighDateTime != 0:
            return None

        created_100ns = (creation.dwHighDateTime << 32) | creation.dwLowDateTime
        if created_100ns == 0:
            raise OSError(f"Missing creation time for pid {pid}")
        return f"win32:{pid}:{created_100ns}"
    finally:
        kernel32.CloseHandle(handle)


def _parse_linux_proc_stat(pid: int, raw: str) -> str | None:
    rparen = raw.rfind(")")
    if rparen == -1:
        raise OSError(f"Malformed /proc/{pid}/stat")
    fields = raw[rparen + 1 :].split()
    if len(fields) <= 19:
        raise OSError(f"Malformed /proc/{pid}/stat")
    state = fields[0]
    if state in ("Z", "X", "x"):
        return None
    starttime = fields[19]
    if not starttime.isdigit():
        raise OSError(f"Invalid starttime in /proc/{pid}/stat")
    return f"linux:{pid}:{starttime}"


def _linux_process_token(pid: int) -> str | None:
    stat_path = f"/proc/{pid}/stat"
    try:
        with open(stat_path, encoding="utf-8", errors="replace") as fh:
            raw = fh.read()
    except (FileNotFoundError, ProcessLookupError):
        if not os.path.isdir("/proc"):
            raise OSError("procfs is unavailable")
        return None
    return _parse_linux_proc_stat(pid, raw)


def _darwin_process_token(pid: int) -> str | None:
    try:
        proc = subprocess.run(
            ["/bin/ps", "-p", str(pid), "-o", "state=,lstart="],
            capture_output=True,
            text=True,
            check=False,
            timeout=5.0,
        )
    except subprocess.TimeoutExpired as exc:
        raise OSError(f"Timed out querying ps for pid {pid}") from exc

    stdout = proc.stdout.strip()
    stderr = proc.stderr.strip()
    if proc.returncode != 0:
        if proc.returncode == 1 and not stdout and not stderr:
            return None
        raise OSError(f"ps failed for pid {pid}: {stderr or proc.returncode}")

    parts = stdout.split(None, 1)
    if len(parts) != 2:
        raise OSError(f"Malformed ps output for pid {pid}")
    state, lstart = parts[0], " ".join(parts[1].split())
    if "Z" in state:
        return None
    if not lstart:
        raise OSError(f"Missing lstart for pid {pid}")
    return f"darwin:{pid}:{lstart}"


def process_token(pid: int) -> str | None:
    """Return a stable opaque creation token for ``pid`` while alive.

    Returns ``None`` only when ``pid`` is confirmed missing or exited
    (including zombies). Raises ``ValueError`` for invalid PIDs and
    ``OSError`` on permission denied or unknown/unsupported errors.
    """
    valid_pid = _validate_pid(pid)
    if sys.platform == "win32":
        return _windows_process_token(valid_pid)
    if sys.platform.startswith("linux"):
        return _linux_process_token(valid_pid)
    if sys.platform == "darwin":
        return _darwin_process_token(valid_pid)
    raise OSError(f"Unsupported platform for process identity: {sys.platform}")


def host_exited(pid: int, token: str) -> bool:
    """Return True only when the original host process is confirmed gone.

    PID reuse (different token) counts as exited. Permission errors,
    invalid inputs, or unknown inspection failures fail closed (False).
    """
    if not isinstance(token, str) or not token:
        return False
    try:
        current = process_token(pid)
    except (OSError, ValueError):
        return False
    if current is None:
        return True
    return current != token
