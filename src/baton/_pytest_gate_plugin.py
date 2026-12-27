"""Pytest hooks loaded explicitly by the subprocess in baton.pytest_gate."""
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
