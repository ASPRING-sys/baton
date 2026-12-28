"""Detach a single run monitor without an inherited console or stdio pipes."""
from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys
import time
import uuid

from baton.daemon import Monitor
from baton.supervisor.locks import FileMutex


def _write(path: Path, data: dict) -> None:
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data), encoding="utf-8")
    tmp.replace(path)


def state(monitor: Monitor) -> dict:
    try:
        return json.loads((monitor.directory / "service.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def notify(monitor: Monitor, instance: str | None, event: str | None) -> dict:
    """Accept a terminal quota event from a trusted local host hook, never ambient low quota."""
    from baton.handshake import load_active_session
    from baton.supervisor.runner import TreeRuntime

    with FileMutex(monitor.directory / "start.lock"):
        info = state(monitor)
        if (not instance or instance != info.get("instance") or event != "quota_exhausted"
                or not monitor.lock.locked() or monitor.stop.exists()
                or not info.get("takeover") or not info.get("host_pid") or info.get("turn_id")):
            raise ValueError("Expected a running PID-bound takeover instance and a terminal quota event")
        active = load_active_session(monitor.repo)
        root = TreeRuntime(monitor.repo).store.get_node(monitor.run_id, "root")
        if (not active or active.run_id != monitor.run_id or not root
                or root.model.value != info["owner"] or root.retry_count != info["generation"]):
            raise ValueError("Root changed")
        (monitor.directory / f"{instance}.quota").touch()
        return {"notified": True, "instance": instance}


def _launch(repo: Path, rid: str, nonce: str, options: dict) -> subprocess.Popen:
    return launch_module(repo, "baton.detached", rid, nonce, json.dumps(options))


def launch_module(repo: Path, module: str, *args: str, stdin=subprocess.DEVNULL) -> subprocess.Popen:
    flags = {}
    if os.name == "nt":
        # Give the worker its own hidden console so nested Git commands don't
        # each allocate a visible console. Keep the host's job and permissions.
        flags["creationflags"] = subprocess.CREATE_NO_WINDOW | subprocess.CREATE_NEW_PROCESS_GROUP
    else:
        flags["start_new_session"] = True
    # Use the same checkout and interpreter even when launched via a console-script shim.
    env = os.environ.copy()
    env["PYTHONPATH"] = os.pathsep.join(filter(None, (
        str(Path(__file__).resolve().parents[1]), env.get("PYTHONPATH")
    )))
    return subprocess.Popen(
        [sys.executable, "-B", "-P", "-m", module, *args],
        cwd=repo, env=env, close_fds=True, stdin=stdin,
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, **flags,
    )


def start(monitor: Monitor, args) -> dict:
    from baton.relay import bind

    with FileMutex(monitor.directory / "start.lock"):
        if monitor.lock.locked():
            existing = monitor.status()
            if args.takeover and not existing["service"].get("takeover"):
                raise ValueError("Observer already running. Stop it before arming takeover.")
            return {"started": False, **existing}
        options = bind(monitor, args)
        nonce = uuid.uuid4().hex
        go = monitor.directory / "go"
        go.unlink(missing_ok=True)
        proc = _launch(monitor.repo, monitor.run_id, nonce, options)
        # Never arm a late child after a timeout or a failed start.
        deadline = time.monotonic() + 12
        while time.monotonic() < deadline:
            if proc.poll() is not None:
                break
            info = state(monitor)
            if info.get("instance") == nonce and monitor.lock.locked():
                _write(go, {"instance": nonce})
                return {"started": True, "running": True, "service": info}
            time.sleep(0.05)
        raise ValueError("Detached monitor did not start. Check daemon status or use daemon watch.")


def _serve(monitor: Monitor, nonce: str, options: dict) -> None:
    from baton.relay import Relay

    if not monitor.lock.acquire(blocking=False):
        return
    try:
        monitor.stop.unlink(missing_ok=True)
        info = {"pid": os.getpid(), "instance": nonce, "run_id": monitor.run_id,
                **{k: v for k, v in options.items() if k != "host_token"}}
        _write(monitor.directory / "service.json", info)
        deadline = time.monotonic() + 15
        while time.monotonic() < deadline and not monitor.stop.exists():
            try:
                go = json.loads((monitor.directory / "go").read_text(encoding="utf-8"))
            except (OSError, ValueError):
                time.sleep(0.05)
                continue
            if go.get("instance") == nonce:
                monitor.record("started", **info)
                Relay(monitor, {**options, "instance": nonce}).watch()
            return
    except Exception as exc:
        monitor.record("daemon_error", error_kind=type(exc).__name__)
    finally:
        try:
            monitor.record("stopped", instance=nonce)
        finally:
            monitor.lock.release()


if __name__ == "__main__":
    _serve(Monitor(Path.cwd(), sys.argv[1]), sys.argv[2], json.loads(sys.argv[3]))
