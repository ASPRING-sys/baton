"""Fail-closed pytest baseline comparison gate.

Isolated stdlib-only module (no pytest import at module import time) providing:
    python -m baton.pytest_gate --record PATH -- PYTEST_ARGS...
    python -m baton.pytest_gate --baseline PATH [--require-red NODEID ...] -- PYTEST_ARGS...
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import tempfile
from collections.abc import Sequence
from pathlib import Path

SCHEMA_VERSION = 1
VALID_OUTCOMES = frozenset({"passed", "failed", "skipped"})
_VALID_PHASES = frozenset({"setup", "call", "teardown"})
_REPORT_ENV_VAR = "_BATON_PYTEST_GATE_REPORT"


def load_baseline(path: Path) -> dict[str, str]:
    """Load and strictly validate a recorded baseline JSON file."""
    if not path.is_file():
        raise ValueError(f"baseline file not found: {path}")
    try:
        raw_text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        raise ValueError(f"failed to read baseline file {path}: {exc}") from exc

    try:
        data = json.loads(raw_text)
    except json.JSONDecodeError as exc:
        raise ValueError(f"invalid JSON in baseline file {path}: {exc}") from exc

    if not isinstance(data, dict):
        raise ValueError("baseline root must be a JSON object")

    unknown_keys = set(data.keys()) - {"schema_version", "outcomes"}
    if unknown_keys:
        raise ValueError(f"unexpected keys in baseline: {sorted(unknown_keys)}")

    version = data.get("schema_version")
    if type(version) is not int or version != SCHEMA_VERSION:
        raise ValueError(
            f"unsupported baseline schema_version: {version!r} (expected {SCHEMA_VERSION})"
        )

    outcomes = data.get("outcomes")
    if not isinstance(outcomes, dict):
        raise ValueError("baseline 'outcomes' must be a JSON object")
    if not outcomes:
        raise ValueError("baseline 'outcomes' must not be empty")

    validated: dict[str, str] = {}
    for nodeid, outcome in outcomes.items():
        if not isinstance(nodeid, str) or not nodeid.strip():
            raise ValueError(f"invalid baseline nodeid: {nodeid!r}")
        if not isinstance(outcome, str) or outcome not in VALID_OUTCOMES:
            raise ValueError(
                f"invalid baseline outcome for {nodeid!r}: {outcome!r}"
            )
        validated[nodeid] = outcome
    return validated


def write_baseline(path: Path, outcomes: dict[str, str]) -> None:
    """Atomically write a validated baseline JSON file."""
    if not outcomes:
        raise ValueError("refusing to write empty baseline")
    for nodeid, outcome in outcomes.items():
        if not isinstance(nodeid, str) or not nodeid.strip():
            raise ValueError(f"invalid nodeid: {nodeid!r}")
        if outcome not in VALID_OUTCOMES:
            raise ValueError(f"invalid outcome for {nodeid!r}: {outcome!r}")

    payload = {
        "schema_version": SCHEMA_VERSION,
        "outcomes": {nodeid: outcomes[nodeid] for nodeid in sorted(outcomes)},
    }
    encoded = json.dumps(payload, indent=2, sort_keys=True) + "\n"
    path.parent.mkdir(parents=True, exist_ok=True)

    tmp_name: str | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=str(path.parent),
            prefix=f".{path.name}.",
            suffix=".tmp",
            delete=False,
        ) as handle:
            tmp_name = handle.name
            handle.write(encoded)
        os.replace(tmp_name, path)
    except BaseException:
        if tmp_name is not None:
            try:
                os.unlink(tmp_name)
            except OSError:
                pass
        raise


def _resolve_item_outcome(phases: dict[str, str]) -> tuple[str | None, str | None]:
    for phase_name, value in phases.items():
        if not isinstance(phase_name, str) or phase_name not in _VALID_PHASES:
            return None, f"unexpected phase {phase_name!r}"
        if not isinstance(value, str) or value not in VALID_OUTCOMES:
            return None, f"unexpected outcome {value!r} in phase {phase_name!r}"

    setup = phases.get("setup")
    call = phases.get("call")
    teardown = phases.get("teardown")

    if setup is None:
        return None, "missing setup phase"
    if teardown is None:
        return None, "missing teardown phase"
    if setup == "passed" and call is None:
        return None, "missing call phase after passed setup"

    if "failed" in (setup, call, teardown):
        return "failed", None
    if "skipped" in (setup, call, teardown):
        return "skipped", None
    if setup == "passed" and call == "passed" and teardown == "passed":
        return "passed", None
    return None, f"incomplete phases {phases!r}"


def _parse_run_report(code: int, report: dict) -> dict[str, str]:
    """Only normal, complete sessions may be used as evidence."""
    if (code not in (0, 1) or report.get("exitstatus") != code
            or not report.get("session_finished") or report.get("collectonly")
            or report.get("interrupted") or report.get("collection_errors")
            or report.get("internal_errors") or report.get("duplicate_nodeids")):
        raise ValueError(f"incomplete or invalid pytest session (exit {code})")
    collected, phases = report["collected"], report["phases"]
    if not collected or set(collected) != set(phases):
        raise ValueError("incomplete pytest run or empty collection")
    outcomes = {}
    for nodeid in collected:
        outcome, reason = _resolve_item_outcome(phases[nodeid])
        if outcome is None:
            raise ValueError(f"incomplete test execution for {nodeid}: {reason}")
        outcomes[nodeid] = outcome
    if ("failed" in outcomes.values()) != (code == 1):
        raise ValueError("pytest exit code disagrees with recorded outcomes")
    return outcomes


def run_pytest(args: Sequence[str]) -> dict[str, str]:
    with tempfile.TemporaryDirectory(prefix="baton_pytest_gate_") as tmp:
        report = Path(tmp) / "report.json"
        env = {**os.environ, _REPORT_ENV_VAR: str(report)}
        proc = subprocess.run(
            [sys.executable, "-m", "pytest", "-p", "baton._pytest_gate_plugin", *args],
            env=env, check=False,
        )
        if not report.is_file():
            raise ValueError(f"pytest exited with code {proc.returncode} without a report")
        return _parse_run_report(proc.returncode, json.loads(report.read_text(encoding="utf-8")))


def compare(
    baseline: dict[str, str], current: dict[str, str], required: set[str]
) -> list[str]:
    problems = []
    for key in sorted(baseline.keys() | current.keys()):
        old, new = baseline.get(key), current.get(key)
        if new is None:
            problems.append(f"missing tests: {key}")
        elif new == "failed" and old != "failed":
            problems.append(f"new failures: {key}")
        elif new == "skipped" and old in ("passed", "failed"):
            problems.append(f"{'pass' if old == 'passed' else 'fail'}->skip: {key}")
        elif key in required and new != "passed":
            problems.append(f"--require-red did not turn green: {key}")
    return problems


def configure_parser(parser: argparse.ArgumentParser) -> None:
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--record", type=Path, help="Save the original outcomes to a JSON file")
    mode.add_argument("--baseline", type=Path, help="Compare against an existing JSON file")
    parser.add_argument("--require-red", action="append", default=[], metavar="NODEID",
                        help="Require this failing baseline test to pass. Repeatable.")
    parser.add_argument("pytest_args", nargs=argparse.REMAINDER, help="Pass pytest arguments after --")


def run(opts: argparse.Namespace) -> int:
    args = opts.pytest_args
    if args[:1] == ["--"]:
        args = args[1:]
    required = set(opts.require_red)
    if required and opts.record:
        print("--require-red requires --baseline", file=sys.stderr)
        return 2
    try:
        baseline = load_baseline(opts.baseline) if opts.baseline else {}
        for key in sorted(required):
            if baseline.get(key) != "failed":
                raise ValueError(f"--require-red needs a failing baseline test: {key}")
        current = run_pytest(args)
        if opts.record:
            write_baseline(opts.record, current)
            print(f"pytest-gate: recorded {len(current)} tests in {opts.record}")
            return 0
        errors = compare(baseline, current, required)
        if errors:
            raise ValueError("\n".join(errors))
        fixed = sum(current[key] == "passed" and old == "failed" for key, old in baseline.items())
        remaining = sum(v == "failed" for v in current.values())
        print(f"pytest-gate: OK ({len(current)} tests, {remaining} unchanged failures, {fixed} fixed)")
        return 0
    except (OSError, ValueError, KeyError, TypeError) as exc:
        print(f"pytest-gate: {exc}", file=sys.stderr)
        return 1


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Record or compare complete pytest runs.")
    configure_parser(parser)
    return run(parser.parse_args(argv))


if __name__ == "__main__":
    raise SystemExit(main())
