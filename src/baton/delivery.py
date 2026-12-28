"""Handoff of a human-approved finalize to a run-scoped, model-free worker.

Only the original worker receives the verify command. Recovery can reconcile
fixed delivery steps, never re-run a shell command or infer authority from a goal.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys
import uuid

from baton import delivery_git as git
from baton import delivery_github as github
from baton.handshake import clear_active_session, load_active_session
from baton.models import NodeStatus
from baton.supervisor.runner import TreeRuntime


def _latest(rt, rid, kind):
    with rt.store._read_conn() as conn:
        row = conn.execute(
            "SELECT payload_json FROM events WHERE run_id=? AND event_type=? ORDER BY seq DESC LIMIT 1",
            (rid, kind),
        ).fetchone()
    return json.loads(row[0]) if row else {}


def status(rt, rid):
    lock = rt._mutex(rid, "delivery.lock")
    running = lock.locked()
    state = _latest(rt, rid, "DELIVERY_UPDATED")
    if state:
        state["running"] = running or lock.locked()
    return state


def _save(rt, rid, state, step):
    state["step"] = step
    with rt.store._write_tx() as conn:
        rt.store._append_event(conn, run_id=rid, node_id="root",
                               event_type="DELIVERY_UPDATED", payload=state)


def plan(rt, rid, *, tag, push, release):
    if release and not (push and tag):
        raise ValueError("--release requires --tag and --push")
    repo = rt.repo_root
    if tag is not None:
        git.validate_tag(repo, tag)
    root = rt.store.get_node(rid, "root")
    if not root or root.status != NodeStatus.RUNNING:
        raise ValueError("Delivery requires a running Root")
    return dict(id=uuid.uuid4().hex, owner=root.model.value, generation=root.retry_count,
                tag=tag, origin=git.origin_id(repo) if push else None,
                github=github.github_repo(repo) if release else None)


def _check_origin(repo, state):
    if state["origin"] and git.origin_id(repo) != state["origin"]:
        raise ValueError("Push destination changed")
    if state["github"] and github.github_repo(repo) != state["github"]:
        raise ValueError("Release repository changed")


def _recover_cleanup(rt, rid, state, finalized):
    """RUN_FINALIZED is durable before the session and worktrees are retired."""
    with rt._get_run_lock(rid):
        session = load_active_session(rt.repo_root)
        if session:
            if session.run_id != rid or session.root_agent.value != state["owner"]:
                raise ValueError("Another session is active")
            clear_active_session(rt.repo_root)
        result = {k: v for k, v in finalized.items() if k != "delivery_id"}
        if state["cleanup"]:
            cleaned = _latest(rt, rid, "RUN_CLEANED")
            if not cleaned:
                warnings = {}
                nodes = rt.cleanup_run_worktrees(
                    rid, delete_branches=True, force_cancel_active=False,
                    merged_into=finalized["new_head"], warnings=warnings,
                )
                cleaned = dict(cleaned_nodes=nodes, cleanup_warnings=warnings)
            result["cleaned_nodes"] = cleaned["cleaned_nodes"]
            if cleaned.get("cleanup_warnings"):
                result["cleanup_warnings"] = cleaned["cleanup_warnings"]
        return result


def _deliver(rt, rid, state):
    finalized = _latest(rt, rid, "RUN_FINALIZED")
    root = rt.store.get_node(rid, "root")
    if (not root or root.status != NodeStatus.COMPLETED
            or finalized.get("delivery_id") != state["id"]
            or (root.model.value, root.retry_count) != (state["owner"], state["generation"])):
        raise ValueError("No matching verified finalization. Inspect the run before retrying.")
    repo, head, branch = rt.repo_root, finalized["new_head"], finalized["base_branch"]
    if "result" not in state:
        _save(rt, rid, state, "cleanup")
        state["result"] = _recover_cleanup(rt, rid, state, finalized)
    state.pop("failure", None)
    state.pop("error", None)
    # Reconcile from Git even if the previous process died between I/O and journaling.
    _save(rt, rid, state, "check")
    if rt.worktrees._rev_parse(f"refs/heads/{branch}") != head:
        raise ValueError("Finalized branch moved")
    _check_origin(repo, state)
    tag = state["tag"]
    if tag:
        _save(rt, rid, state, "tag")
        git.ensure_tag(repo, tag, head)
    if state["origin"]:
        _save(rt, rid, state, "push")
        git.ensure_push(repo, branch, head, tag, state["origin"])
    if state["github"]:
        _save(rt, rid, state, "release")
        github.ensure_release(state["github"], tag, head)
    _save(rt, rid, state, "completed")


def execute(rt, rid, *, request=None, expected=None):
    """Single writer across foreground, detached service and manual recovery."""
    lock = rt._mutex(rid, "delivery.lock")
    if not lock.acquire(blocking=False):
        raise ValueError("Delivery already running")
    try:
        state = _latest(rt, rid, "DELIVERY_UPDATED")
        if request is None:
            if not state or (expected and (state["id"] != expected or state["step"] == "failed")):
                raise ValueError("No matching pending delivery")
            if state["step"] == "completed":
                return state
        else:
            state = request["plan"]
            state["cleanup"] = request["cleanup"]
            with rt._get_run_lock(rid):
                session = load_active_session(rt.repo_root)
                root = rt.store.get_node(rid, "root")
                if (not session or session.run_id != rid or not root or root.terminating
                        or root.status != NodeStatus.RUNNING or session.root_agent != root.model
                        or (root.model.value, root.retry_count) != (state["owner"], state["generation"])):
                    raise ValueError("Root changed before delivery")
                _check_origin(rt.repo_root, state)
                _save(rt, rid, state, "finalize")
                try:
                    state["result"] = rt.finalize_run_to_base(
                        rid, delivery_id=state["id"], cleanup=request["cleanup"],
                        verify_cmd=request["verify_cmd"],
                    )
                except Exception as exc:
                    state.update(failure="finalize", error=type(exc).__name__)
                    _save(rt, rid, state, "failed")
                    raise
        try:
            _deliver(rt, rid, state)
        except Exception as exc:
            if state["step"] not in ("failed", "finalize"):
                state.update(failure=state["step"], error=type(exc).__name__)
                _save(rt, rid, state, "failed")
            raise
        return state
    finally:
        lock.release()


def start(rt, rid, args):
    from baton.detached import launch_module

    approved = plan(rt, rid, tag=args.tag, push=args.push, release=args.release)
    if args.release and not (os.getenv("GH_TOKEN") or os.getenv("GITHUB_TOKEN")):
        raise ValueError("--release requires GH_TOKEN or GITHUB_TOKEN")
    request = dict(plan=approved, cleanup=args.cleanup, verify_cmd=args.verify_cmd)
    # One-shot stdin avoids storing/replaying the verification command. The child
    # has no output pipes that could break if its calling harness disappears.
    proc = launch_module(rt.repo_root, "baton.delivery", rid, stdin=subprocess.PIPE)
    proc.communicate(json.dumps(request).encode("utf-8"))
    state = status(rt, rid)
    if state.get("id") != approved["id"] or state["step"] != "completed":
        step = state.get("failure", state.get("step", "startup"))
        raise RuntimeError(f"Delivery stopped at {step}. Check baton report --run-id {rid}")
    return state


if __name__ == "__main__":
    request = json.loads(sys.stdin.buffer.read())
    # Do not pass the caller's pipe on to Git or verification subprocesses.
    with open(os.devnull, "rb") as empty:
        os.dup2(empty.fileno(), sys.stdin.fileno())
    execute(TreeRuntime(Path.cwd()), sys.argv[1], request=request)
