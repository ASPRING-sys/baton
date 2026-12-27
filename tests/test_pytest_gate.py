"""Real subprocess tests for baton.pytest_gate."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

SRC_DIR = Path(__file__).resolve().parents[1] / "src"


def _sub_env() -> dict[str, str]:
    env = os.environ.copy()
    existing = env.get("PYTHONPATH", "")
    env["PYTHONPATH"] = f"{SRC_DIR}{os.pathsep}{existing}" if existing else str(SRC_DIR)
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    env["PYTEST_DISABLE_PLUGIN_AUTOLOAD"] = "1"
    return env


def _run_gate(cwd: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-m", "baton.cli", "pytest-gate", *args],
        cwd=str(cwd),
        env=_sub_env(),
        capture_output=True,
        text=True,
        check=False,
    )


def _init_project(tmp_path: Path, test_source: str) -> Path:
    (tmp_path / "pytest.ini").write_text("[pytest]\n", encoding="utf-8")
    test_file = tmp_path / "test_sample.py"
    test_file.write_text(test_source, encoding="utf-8")
    return test_file


def test_import_does_not_require_pytest() -> None:
    proc = subprocess.run(
        [
            sys.executable,
            "-c",
            (
                "import sys; sys.modules['pytest'] = None; "
                "import baton, baton.pytest_gate; "
                "assert sys.modules.get('pytest') is None"
            ),
        ],
        env=_sub_env(),
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr


def test_record_unchanged_failures_and_improvements(tmp_path: Path) -> None:
    test_file = _init_project(
        tmp_path,
        """\
import pytest

@pytest.fixture
def bad_setup():
    raise RuntimeError("setup boom")

@pytest.fixture
def bad_teardown():
    yield
    raise RuntimeError("teardown boom")

def test_pass():
    assert True

def test_fail():
    assert False

def test_setup_err(bad_setup):
    assert True

def test_teardown_err(bad_teardown):
    assert True

@pytest.mark.skip(reason="not ready")
def test_skip():
    assert True
""",
    )
    baseline = tmp_path / "baseline.json"

    rec = _run_gate(tmp_path, "--record", str(baseline), "--", "-q", "test_sample.py")
    assert rec.returncode == 0, rec.stderr

    data = json.loads(baseline.read_text(encoding="utf-8"))
    assert data == {
        "schema_version": 1,
        "outcomes": {
            "test_sample.py::test_fail": "failed",
            "test_sample.py::test_pass": "passed",
            "test_sample.py::test_setup_err": "failed",
            "test_sample.py::test_skip": "skipped",
            "test_sample.py::test_teardown_err": "failed",
        },
    }

    # Unchanged failures and skips are accepted.
    same = _run_gate(tmp_path, "--baseline", str(baseline), "--", "-q", "test_sample.py")
    assert same.returncode == 0, same.stderr

    # Improvements (fail->pass, skip->pass) and a new passing test are accepted.
    test_file.write_text(
        """\
import pytest

@pytest.fixture
def bad_setup():
    raise RuntimeError("setup boom")

@pytest.fixture
def bad_teardown():
    yield
    raise RuntimeError("teardown boom")

def test_pass():
    assert True

def test_fail():
    assert True

def test_setup_err(bad_setup):
    assert True

def test_teardown_err(bad_teardown):
    assert True

def test_skip():
    assert True

def test_new_pass():
    assert True
""",
        encoding="utf-8",
    )
    improved = _run_gate(
        tmp_path, "--baseline", str(baseline), "--", "-q", "test_sample.py"
    )
    assert improved.returncode == 0, improved.stderr


def test_regressions_and_missing_tests(tmp_path: Path) -> None:
    baseline = tmp_path / "baseline.json"
    source = """import pytest
def test_pass(): pass
def test_fail(): assert False
@pytest.mark.skip
def test_skip(): pass
"""
    sample = _init_project(tmp_path, source)
    assert _run_gate(tmp_path, "--record", str(baseline), "--", "-q").returncode == 0
    for changed, expected in [
        (source.replace("test_pass(): pass", "test_pass(): assert False"), "new failures"),
        (source.replace("def test_pass", "@pytest.mark.skip\ndef test_pass"), "pass->skip"),
        (source.replace("def test_fail", "@pytest.mark.skip\ndef test_fail"), "fail->skip"),
        (source + "def test_added_fail(): assert False\n", "test_sample.py::test_added_fail"),
        (source.replace("test_pass", "test_renamed"), "missing tests"),
        (source.replace("@pytest.mark.skip", "").replace("test_skip(): pass", "test_skip(): assert 0"),
         "new failures"),
        (source + """
@pytest.fixture(autouse=True)
def broken_teardown():
    yield
    raise RuntimeError("broken")
""", "new failures"),
    ]:
        sample.write_text(changed, encoding="utf-8")
        result = _run_gate(tmp_path, "--baseline", str(baseline), "--", "-q")
        assert result.returncode != 0
        assert expected in result.stderr


def test_require_red_repeatable_and_strict(tmp_path: Path) -> None:
    source = """import pytest
def test_pass(): pass
def test_red_a(): assert False
def test_red_b(): assert False
@pytest.mark.skip
def test_skip(): pass
"""
    sample = _init_project(tmp_path, source)
    baseline = tmp_path / "baseline.json"
    assert _run_gate(tmp_path, "--record", str(baseline), "--", "-q").returncode == 0

    def check(*names: str) -> int:
        flags = [arg for n in names for arg in ("--require-red", f"test_sample.py::{n}")]
        return _run_gate(tmp_path, "--baseline", str(baseline), *flags, "--", "-q").returncode

    for invalid in ("test_pass", "test_skip", "test_absent"):
        assert check(invalid) != 0
    red = ("test_red_a", "test_red_b")
    assert check(*red) != 0
    for replacement in ("assert False", "pytest.skip()", "pass"):
        updated = source.replace("assert False", "pass", 1).replace("assert False", replacement)
        sample.write_text(updated, encoding="utf-8")
        assert (check(*red) == 0) == (replacement == "pass")
    sample.write_text(source.replace("test_red_a", "test_different"), encoding="utf-8")
    assert check("test_red_a") != 0


def test_fail_closed_on_incomplete_collection_and_internal_errors(tmp_path: Path) -> None:
    test_file = _init_project(
        tmp_path,
        """\
def test_a():
    assert False

def test_b():
    assert True
""",
    )
    baseline = tmp_path / "baseline.json"
    assert _run_gate(tmp_path, "--record", str(baseline), "--", "test_sample.py").returncode == 0

    # Incomplete run via -x stops before test_b executes.
    maxfail = _run_gate(
        tmp_path, "--baseline", str(baseline), "--", "-x", "test_sample.py"
    )
    assert maxfail.returncode != 0
    assert "incomplete" in maxfail.stderr

    # --collect-only is rejected.
    collect_only = _run_gate(
        tmp_path, "--baseline", str(baseline), "--", "--collect-only", "test_sample.py"
    )
    assert collect_only.returncode != 0

    # Usage error is rejected.
    usage_err = _run_gate(
        tmp_path, "--baseline", str(baseline), "--", "--no-such-pytest-flag"
    )
    assert usage_err.returncode != 0

    # Empty collection (exit code 5) is rejected.
    empty_run = _run_gate(
        tmp_path, "--baseline", str(baseline), "--", "-k", "matches_nothing", "test_sample.py"
    )
    assert empty_run.returncode != 0

    # Collection error fails closed (and --record refuses to write baseline).
    broken_file = tmp_path / "test_broken.py"
    broken_file.write_text("def broken(:\n    pass\n", encoding="utf-8")
    unwritten = tmp_path / "should_not_exist.json"
    rec_err = _run_gate(tmp_path, "--record", str(unwritten), "--", ".")
    assert rec_err.returncode != 0
    assert not unwritten.exists()
    base_err = _run_gate(tmp_path, "--baseline", str(baseline), "--", ".")
    assert base_err.returncode != 0
    broken_file.unlink()

    # Premature os._exit(0) produces no report and fails closed.
    test_file.write_text(
        """\
import os

def test_a():
    os._exit(0)

def test_b():
    assert True
""",
        encoding="utf-8",
    )
    early_exit = _run_gate(
        tmp_path, "--baseline", str(baseline), "--", "test_sample.py"
    )
    assert early_exit.returncode != 0

    # Internal error inside a pytest hook fails closed.
    test_file.write_text("def test_a():\n    assert False\ndef test_b():\n    assert True\n", encoding="utf-8")
    conftest = tmp_path / "conftest.py"
    conftest.write_text(
        "def pytest_collection_modifyitems(items):\n    raise RuntimeError('internal boom')\n",
        encoding="utf-8",
    )
    internal_err = _run_gate(
        tmp_path, "--baseline", str(baseline), "--", "test_sample.py"
    )
    assert internal_err.returncode != 0


def test_fail_closed_on_invalid_or_empty_baseline(tmp_path: Path) -> None:
    _init_project(tmp_path, "def test_ok():\n    assert True\n")

    # Missing baseline file.
    missing = _run_gate(
        tmp_path, "--baseline", str(tmp_path / "missing.json"), "--", "test_sample.py"
    )
    assert missing.returncode != 0

    bad_payloads = [
        "{not valid json",
        "{}",
        json.dumps({"schema_version": 1, "outcomes": {}}),
        json.dumps({"schema_version": 2, "outcomes": {"test_sample.py::test_ok": "passed"}}),
        json.dumps({"schema_version": True, "outcomes": {"test_sample.py::test_ok": "passed"}}),
        json.dumps({"schema_version": 1, "outcomes": {"test_sample.py::test_ok": "weird"}}),
    ]
    for idx, payload in enumerate(bad_payloads):
        bad_file = tmp_path / f"bad_{idx}.json"
        bad_file.write_text(payload, encoding="utf-8")
        res = _run_gate(tmp_path, "--baseline", str(bad_file), "--", "test_sample.py")
        assert res.returncode != 0, f"payload {idx} unexpectedly passed"
