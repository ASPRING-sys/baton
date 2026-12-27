"""Fail-closed pytest baseline comparison gate.

Isolated stdlib-only module (no pytest import at module import time) providing:
    python -m baton.pytest_gate --record PATH -- PYTEST_ARGS...
    python -m baton.pytest_gate --baseline PATH [--require-red NODEID ...] -- PYTEST_ARGS...
"""

from __future__ import annotations

import argparse
import json
import os
import secrets
import subprocess
import sys
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Sequence

SCHEMA_VERSION = 1
VALID_OUTCOMES = frozenset({"passed", "failed", "skipped"})
_VALID_PHASES = frozenset({"setup", "call", "teardown"})
_REPORT_ENV_VAR = "_BATON_PYTEST_GATE_REPORT"

_PLUGIN_SOURCE = """\
from __future__ import annotations

import json
import os
from pathlib import Path


class _BatonPytestGatePlugin:
    def __init__(self, report_path: Path) -> None:
        self._report_path = report_path
        self._collected: list[str] = []
        self._duplicate_nodeids: list[str] = []
        self._phases: dict[str, dict[str, str]] = {}
        self._collection_errors: list[str] = []
        self._internal_errors: list[str] = []
        self._interrupted: bool = False

    def pytest_collection_finish(self, session) -> None:
        seen: set[str] = set()
        collected: list[str] = []
        for item in session.items:
            nodeid = str(item.nodeid)
            if nodeid in seen:
                self._duplicate_nodeids.append(nodeid)
            else:
                seen.add(nodeid)
            collected.append(nodeid)
        self._collected = collected

    def pytest_collectreport(self, report) -> None:
        if getattr(report, "failed", False):
            nodeid = str(getattr(report, "nodeid", "") or "<collection>")
            self._collection_errors.append(nodeid)

    def pytest_runtest_logreport(self, report) -> None:
        nodeid = str(getattr(report, "nodeid", ""))
        when = str(getattr(report, "when", ""))
        outcome = str(getattr(report, "outcome", ""))
        if not nodeid or not when:
            return
        phases = self._phases.setdefault(nodeid, {})
        if phases.get(when) != "failed":
            phases[when] = outcome

    def pytest_internalerror(self, excrepr, excinfo) -> None:
        self._internal_errors.append(str(excrepr))

    def pytest_keyboard_interrupt(self, excinfo) -> None:
        self._interrupted = True

    def pytest_sessionfinish(self, session, exitstatus) -> None:
        collectonly = bool(getattr(session.config.option, "collectonly", False))
        payload = {
            "session_finished": True,
            "exitstatus": int(exitstatus),
            "collectonly": collectonly,
            "collected": self._collected,
            "duplicate_nodeids": self._duplicate_nodeids,
            "phases": self._phases,
            "collection_errors": self._collection_errors,
            "internal_errors": self._internal_errors,
            "interrupted": self._interrupted,
        }
        tmp_path = self._report_path.with_name(self._report_path.name + ".tmp")
        tmp_path.write_text(json.dumps(payload, sort_keys=True), encoding="utf-8")
        os.replace(tmp_path, self._report_path)


def pytest_configure(config) -> None:
    report_env = os.environ.pop("_BATON_PYTEST_GATE_REPORT", None)
    if not report_env:
        return
    config.pluginmanager.register(
        _BatonPytestGatePlugin(Path(report_env).resolve()),
        name="_baton_pytest_gate_collector",
    )
"""


@dataclass(frozen=True)
class PytestRunResult:
    returncode: int
    outcomes: dict[str, str] = field(default_factory=dict)
    errors: list[str] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return not self.errors


@dataclass(frozen=True)
class GateEvaluation:
    ok: bool
    new_failures: list[str] = field(default_factory=list)
    missing_tests: list[str] = field(default_factory=list)
    pass_to_skip: list[str] = field(default_factory=list)
    fail_to_skip: list[str] = field(default_factory=list)
    require_red_errors: list[str] = field(default_factory=list)
    unchanged_failures: list[str] = field(default_factory=list)
    improvements: list[str] = field(default_factory=list)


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


def _resolve_item_outcome(phases: dict[Any, Any]) -> tuple[str | None, str | None]:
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


def _parse_run_report(returncode: int, raw_report: Any) -> PytestRunResult:
    errors: list[str] = []
    if not isinstance(raw_report, dict):
        return PytestRunResult(returncode, {}, ["pytest gate report must be a JSON object"])

    if raw_report.get("session_finished") is not True:
        errors.append("pytest session did not finish cleanly")

    if raw_report.get("collectonly") is True:
        errors.append("collect-only runs are not valid")

    if raw_report.get("interrupted") is True:
        errors.append("pytest run was interrupted")

    collection_errors = raw_report.get("collection_errors")
    if not isinstance(collection_errors, list):
        errors.append("malformed collection_errors in pytest gate report")
    elif collection_errors:
        errors.append(
            f"pytest collection errors ({len(collection_errors)}): "
            + ", ".join(str(item) for item in collection_errors)
        )

    internal_errors = raw_report.get("internal_errors")
    if not isinstance(internal_errors, list):
        errors.append("malformed internal_errors in pytest gate report")
    elif internal_errors:
        errors.append(f"pytest internal errors ({len(internal_errors)})")

    duplicate_nodeids = raw_report.get("duplicate_nodeids")
    if not isinstance(duplicate_nodeids, list):
        errors.append("malformed duplicate_nodeids in pytest gate report")
    elif duplicate_nodeids:
        errors.append(
            "duplicate collected nodeids: "
            + ", ".join(str(item) for item in duplicate_nodeids)
        )

    exitstatus = raw_report.get("exitstatus")
    if type(exitstatus) is not int:
        errors.append("missing or invalid exitstatus in pytest gate report")
    else:
        if exitstatus != returncode:
            errors.append(
                f"pytest returncode mismatch: subprocess={returncode}, session={exitstatus}"
            )
        if exitstatus not in (0, 1):
            errors.append(f"pytest exited with error status {exitstatus}")

    if returncode not in (0, 1) and exitstatus != returncode:
        errors.append(f"pytest subprocess exited with code {returncode}")

    collected = raw_report.get("collected")
    phases = raw_report.get("phases")
    if not isinstance(collected, list) or not all(
        isinstance(nodeid, str) and nodeid.strip() for nodeid in collected
    ):
        errors.append("malformed collected nodeids in pytest gate report")
        return PytestRunResult(returncode, {}, errors)

    if not collected:
        errors.append("no tests were collected")
        return PytestRunResult(returncode, {}, errors)

    if not isinstance(phases, dict):
        errors.append("malformed test phases in pytest gate report")
        return PytestRunResult(returncode, {}, errors)

    outcomes: dict[str, str] = {}
    incomplete: list[str] = []
    for nodeid in collected:
        item_phases = phases.get(nodeid)
        if not isinstance(item_phases, dict):
            incomplete.append(f"{nodeid} (not executed)")
            continue
        outcome, reason = _resolve_item_outcome(item_phases)
        if outcome is None:
            incomplete.append(f"{nodeid} ({reason})")
            continue
        outcomes[nodeid] = outcome

    if incomplete:
        errors.append(
            f"incomplete test execution ({len(incomplete)}): "
            + ", ".join(incomplete)
        )

    collected_set = set(collected)
    extra_reported = sorted(str(k) for k in phases.keys() if k not in collected_set)
    if extra_reported:
        errors.append(
            "unexpected test outcomes not in collected items: "
            + ", ".join(extra_reported)
        )

    if not errors:
        has_failures = any(outcome == "failed" for outcome in outcomes.values())
        if has_failures and returncode != 1:
            errors.append(
                f"inconsistent pytest exit code: failed tests present but returncode={returncode}"
            )
        elif not has_failures and returncode != 0:
            errors.append(
                f"inconsistent pytest exit code: no failed tests recorded but returncode={returncode}"
            )

    return PytestRunResult(
        returncode=returncode,
        outcomes={} if errors else outcomes,
        errors=errors,
    )


def run_pytest(
    pytest_args: Sequence[str],
    cwd: Path | None = None,
) -> PytestRunResult:
    """Run sys.executable -m pytest from cwd with an ephemeral collector plugin."""
    run_cwd = Path.cwd() if cwd is None else Path(cwd)
    plugin_module = f"_baton_pytest_gate_{secrets.token_hex(8)}"

    with tempfile.TemporaryDirectory(prefix="baton_pytest_gate_") as tmp_dir:
        tmp_path = Path(tmp_dir)
        plugin_file = tmp_path / f"{plugin_module}.py"
        report_file = tmp_path / "report.json"
        plugin_file.write_text(_PLUGIN_SOURCE, encoding="utf-8")

        env = os.environ.copy()
        env[_REPORT_ENV_VAR] = str(report_file)
        existing_pythonpath = env.get("PYTHONPATH", "")
        if existing_pythonpath:
            env["PYTHONPATH"] = f"{tmp_path}{os.pathsep}{existing_pythonpath}"
        else:
            env["PYTHONPATH"] = str(tmp_path)

        cmd = [sys.executable, "-m", "pytest", "-p", plugin_module, *pytest_args]
        proc = subprocess.run(cmd, cwd=str(run_cwd), env=env, check=False)

        if not report_file.is_file():
            return PytestRunResult(
                returncode=proc.returncode,
                outcomes={},
                errors=[
                    f"pytest exited with code {proc.returncode} without producing a gate report"
                ],
            )

        try:
            raw_report = json.loads(report_file.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
            return PytestRunResult(
                returncode=proc.returncode,
                outcomes={},
                errors=[f"failed to parse pytest gate report: {exc}"],
            )

    return _parse_run_report(proc.returncode, raw_report)


def validate_require_red(
    baseline: dict[str, str],
    require_red: Sequence[str],
) -> list[str]:
    """Validate --require-red nodeids against the baseline before running pytest."""
    errors: list[str] = []
    for nodeid in dict.fromkeys(require_red):
        if not nodeid or not nodeid.strip():
            errors.append("--require-red nodeid must not be empty")
        elif nodeid not in baseline:
            errors.append(f"--require-red nodeid missing from baseline: {nodeid}")
        elif baseline[nodeid] != "failed":
            errors.append(
                f"--require-red nodeid is not failing in baseline "
                f"(baseline={baseline[nodeid]}): {nodeid}"
            )
    return errors


def evaluate_gate(
    baseline: dict[str, str],
    current: dict[str, str],
    require_red: Sequence[str] = (),
) -> GateEvaluation:
    """Compare current outcomes to baseline and enforce fail-closed policy."""
    new_failures: list[str] = []
    missing_tests: list[str] = []
    pass_to_skip: list[str] = []
    fail_to_skip: list[str] = []
    unchanged_failures: list[str] = []
    improvements: list[str] = []
    require_red_errors = validate_require_red(baseline, require_red)

    for nodeid, base_outcome in sorted(baseline.items()):
        if nodeid not in current:
            missing_tests.append(nodeid)
            continue
        cur_outcome = current[nodeid]
        if base_outcome == "passed":
            if cur_outcome == "failed":
                new_failures.append(nodeid)
            elif cur_outcome == "skipped":
                pass_to_skip.append(nodeid)
        elif base_outcome == "failed":
            if cur_outcome == "passed":
                improvements.append(nodeid)
            elif cur_outcome == "failed":
                unchanged_failures.append(nodeid)
            elif cur_outcome == "skipped":
                fail_to_skip.append(nodeid)
        elif base_outcome == "skipped":
            if cur_outcome == "passed":
                improvements.append(nodeid)
            elif cur_outcome == "failed":
                new_failures.append(nodeid)

    for nodeid, cur_outcome in sorted(current.items()):
        if nodeid in baseline:
            continue
        if cur_outcome == "failed":
            new_failures.append(nodeid)
        elif cur_outcome == "passed":
            improvements.append(nodeid)

    for nodeid in dict.fromkeys(require_red):
        if not nodeid or not nodeid.strip() or baseline.get(nodeid) != "failed":
            continue
        if nodeid not in current:
            require_red_errors.append(f"--require-red nodeid missing from run: {nodeid}")
        elif current[nodeid] != "passed":
            require_red_errors.append(
                f"--require-red nodeid did not turn green (got {current[nodeid]}): {nodeid}"
            )

    ok = not (
        new_failures
        or missing_tests
        or pass_to_skip
        or fail_to_skip
        or require_red_errors
    )
    return GateEvaluation(
        ok=ok,
        new_failures=new_failures,
        missing_tests=missing_tests,
        pass_to_skip=pass_to_skip,
        fail_to_skip=fail_to_skip,
        require_red_errors=require_red_errors,
        unchanged_failures=unchanged_failures,
        improvements=improvements,
    )


def _format_gate_errors(evaluation: GateEvaluation) -> list[str]:
    lines: list[str] = []
    if evaluation.new_failures:
        lines.append("new failures: " + ", ".join(evaluation.new_failures))
    if evaluation.missing_tests:
        lines.append("missing tests: " + ", ".join(evaluation.missing_tests))
    if evaluation.pass_to_skip:
        lines.append("pass->skip regressions: " + ", ".join(evaluation.pass_to_skip))
    if evaluation.fail_to_skip:
        lines.append("fail->skip regressions: " + ", ".join(evaluation.fail_to_skip))
    lines.extend(evaluation.require_red_errors)
    return lines


def main(argv: Sequence[str] | None = None) -> int:
    raw_args = list(sys.argv[1:] if argv is None else argv)
    has_separator = "--" in raw_args
    if has_separator:
        sep_idx = raw_args.index("--")
        gate_args = raw_args[:sep_idx]
        pytest_args = raw_args[sep_idx + 1 :]
    else:
        gate_args = raw_args
        pytest_args = []

    parser = argparse.ArgumentParser(
        prog="python -m baton.pytest_gate",
        description="Fail-closed pytest baseline comparison gate.",
    )
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument(
        "--baseline",
        type=Path,
        help="Path to recorded JSON baseline to compare against.",
    )
    mode.add_argument(
        "--record",
        type=Path,
        help="Path to write a recorded JSON baseline from a complete pytest run.",
    )
    parser.add_argument(
        "--require-red",
        action="append",
        default=[],
        metavar="NODEID",
        help="Repeatable failing baseline nodeid that must now pass.",
    )
    if not has_separator:
        parser.add_argument(
            "pytest_args",
            nargs="*",
            help="Arguments forwarded to pytest (prefer separating with '--').",
        )

    ns = parser.parse_args(gate_args)
    if not has_separator:
        pytest_args = list(ns.pytest_args)

    if ns.record is not None:
        if ns.require_red:
            print(
                "pytest-gate: --require-red cannot be used with --record",
                file=sys.stderr,
            )
            return 2

        run_result = run_pytest(pytest_args)
        if not run_result.ok:
            for err in run_result.errors:
                print(f"pytest-gate: {err}", file=sys.stderr)
            return 1

        try:
            write_baseline(ns.record, run_result.outcomes)
        except (OSError, ValueError) as exc:
            print(f"pytest-gate: failed to write baseline: {exc}", file=sys.stderr)
            return 1

        passed = sum(1 for v in run_result.outcomes.values() if v == "passed")
        failed = sum(1 for v in run_result.outcomes.values() if v == "failed")
        skipped = sum(1 for v in run_result.outcomes.values() if v == "skipped")
        print(
            f"pytest-gate: recorded {len(run_result.outcomes)} tests "
            f"({passed} passed, {failed} failed, {skipped} skipped) to {ns.record}"
        )
        return 0

    try:
        baseline = load_baseline(ns.baseline)
    except ValueError as exc:
        print(f"pytest-gate: invalid baseline: {exc}", file=sys.stderr)
        return 1

    pre_red_errors = validate_require_red(baseline, ns.require_red)
    if pre_red_errors:
        for err in pre_red_errors:
            print(f"pytest-gate: {err}", file=sys.stderr)
        return 1

    run_result = run_pytest(pytest_args)
    if not run_result.ok:
        for err in run_result.errors:
            print(f"pytest-gate: {err}", file=sys.stderr)
        return 1

    evaluation = evaluate_gate(baseline, run_result.outcomes, ns.require_red)
    if not evaluation.ok:
        for err in _format_gate_errors(evaluation):
            print(f"pytest-gate: {err}", file=sys.stderr)
        return 1

    print(
        f"pytest-gate: OK ({len(run_result.outcomes)} tests, "
        f"{len(evaluation.unchanged_failures)} unchanged failures, "
        f"{len(evaluation.improvements)} improvements)"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
