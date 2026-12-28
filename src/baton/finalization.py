"""Human-approved delivery shared by the CLI, interactive sessions and MCP."""
from __future__ import annotations

import argparse
import shlex
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from baton.supervisor.runner import TreeRuntime


def add_options(parser: argparse.ArgumentParser) -> None:
    parser.allow_abbrev = False
    parser.add_argument("--verify-cmd", help="Additional test command for the final combined commit")
    parser.add_argument("--detach", action="store_true", help="Run in an independent worker and wait")
    parser.add_argument("--tag", help="Create a local annotated tag on the verified commit")
    parser.add_argument("--push", action="store_true", help="Push the base branch and selected tag to origin")
    parser.add_argument("--release", action="store_true", help="Publish a GitHub Release (requires --tag and --push)")
    parser.add_argument("--resume-delivery", action="store_true", help="Reconcile the original approved delivery")
    cleanup = parser.add_mutually_exclusive_group()
    cleanup.add_argument("--keep-worktrees", dest="cleanup", action="store_false",
                         help="Retain this run's worktrees and temporary branches")
    cleanup.add_argument("--cleanup", action="store_true", help=argparse.SUPPRESS)
    parser.set_defaults(cleanup=True)


class _SlashParser(argparse.ArgumentParser):
    def error(self, message):
        raise ValueError(message)


def slash_options(text: str) -> dict:
    parser = _SlashParser(prog="/finalize", add_help=False)
    add_options(parser)
    return vars(parser.parse_args(shlex.split(text)))


def finalize(rt: TreeRuntime, run_id: str, *, tag: str | None = None, push: bool = False,
             release: bool = False, cleanup: bool = True, verify_cmd: str | None = None,
             detach: bool = False, resume_delivery: bool = False, check_owner=None) -> dict:
    from baton import delivery
    from baton.daemon import Monitor
    from baton.detached import state as service_state

    if not all(type(flag) is bool for flag in (push, release, cleanup, detach, resume_delivery)):
        raise ValueError("Delivery flags must be booleans")
    if resume_delivery:
        if tag is not None or push or release or verify_cmd is not None or not cleanup or detach:
            raise ValueError("Use --resume-delivery with --run-id and no new delivery options")
        if check_owner:
            check_owner()
        state = delivery.execute(rt, run_id)
    else:
        if rt.delivery_status(run_id).get("running"):
            raise ValueError("Delivery already running")
        monitor = Monitor(rt.repo_root, run_id)
        armed = (service_state(monitor).get("takeover") and monitor.lock.locked()
                 and not monitor.stop.exists())
        with rt._get_run_lock(run_id):
            if check_owner:
                check_owner()
            if not (armed or detach or tag is not None or push or release):
                result = rt.finalize_run_to_base(run_id, cleanup=cleanup, verify_cmd=verify_cmd)
                return {"run_id": run_id, **result}
            approved = delivery.plan(rt, run_id, tag=tag, push=push, release=release)
        # The worker rechecks the owner and generation. Never wait for it
        # while holding the run lock that it needs for final verification.
        state = delivery.start(rt, run_id, approved, cleanup=cleanup, verify_cmd=verify_cmd)
    return {"run_id": run_id, **state["result"], "delivery": state["step"]}
