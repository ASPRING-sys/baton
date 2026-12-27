"""Tests for per-checkout Python and pytest environment isolation."""

from __future__ import annotations

import os
import shlex
import subprocess
import sys
from pathlib import Path

from baton.models import AgentNode, ModelKind, NodeContract, NodeRole, WriteMode
from baton.python_env import (
    BATON_PYTEST_ADDOPTS_MARKER,
    BATON_PYTHONPATH_MARKER,
    apply_checkout_pythonpath,
    verification_python_env,
)
from baton.supervisor.adapters import MockAdapter, _inject_atree_env
from baton.worktree.git_manager import GitWorktreeManager
from tests.test_worktree_manager import _git, _init_temp_git_repo


def _make_node(write_mode: WriteMode = WriteMode.WORKTREE_WRITE) -> AgentNode:
    return AgentNode(
        run_id="run-20261227-a1b2c3",
        node_id="n-1",
        parent_id="root",
        depth=1,
        role=NodeRole.LEAF,
        model=ModelKind.MOCK,
        contract=NodeContract(
            title="worker",
            goal="check env",
            allowed_paths=["src/**"],
            write_mode=write_mode,
        ),
    )


def test_pythonpath_prepends_src_then_root_and_strips_nested_marker(tmp_path: Path):
    co1 = tmp_path / "co1"
    (co1 / "src").mkdir(parents=True)
    co2 = tmp_path / "co2"
    co2.mkdir()
    unrelated = str((tmp_path / "extra_lib").resolve())

    base = {"PYTHONPATH": unrelated}
    env_before = dict(os.environ)

    env1 = apply_checkout_pythonpath(co1, base)
    assert base == {"PYTHONPATH": unrelated}
    assert os.environ == env_before
    assert env1["PYTHONPATH"].split(os.pathsep) == [
        str((co1 / "src").resolve()),
        str(co1.resolve()),
        unrelated,
    ]
    assert env1[BATON_PYTHONPATH_MARKER].split(os.pathsep) == [
        str((co1 / "src").resolve()),
        str(co1.resolve()),
    ]

    # Nested checkout without src/ strips inherited co1 paths and preserves unrelated paths.
    env2 = apply_checkout_pythonpath(co2, env1)
    assert env2["PYTHONPATH"].split(os.pathsep) == [str(co2.resolve()), unrelated]
    assert env2[BATON_PYTHONPATH_MARKER] == str(co2.resolve())


def test_real_python_import_selects_checkout_over_installed_copy(tmp_path: Path):
    installed = tmp_path / "site_packages"
    (installed / "demo_iso").mkdir(parents=True)
    (installed / "demo_iso" / "__init__.py").write_text('SOURCE = "installed"\n', encoding="utf-8")

    co1 = tmp_path / "checkout_src"
    (co1 / "src" / "demo_iso").mkdir(parents=True)
    (co1 / "src" / "demo_iso" / "__init__.py").write_text('SOURCE = "checkout-src"\n', encoding="utf-8")

    co2 = tmp_path / "checkout_root"
    (co2 / "demo_iso").mkdir(parents=True)
    (co2 / "demo_iso" / "__init__.py").write_text('SOURCE = "checkout-root"\n', encoding="utf-8")

    base_env = dict(os.environ)
    base_env.pop(BATON_PYTHONPATH_MARKER, None)
    base_env["PYTHONPATH"] = str(installed.resolve())

    env1 = apply_checkout_pythonpath(co1, base_env)
    proc1 = subprocess.run(
        [sys.executable, "-B", "-c", "import demo_iso; print(demo_iso.SOURCE); print(demo_iso.__file__)"],
        cwd=str(co1),
        env=env1,
        capture_output=True,
        text=True,
        check=True,
    )
    src1, file1 = proc1.stdout.strip().splitlines()
    assert src1 == "checkout-src"
    assert Path(file1).resolve().is_relative_to((co1 / "src").resolve())

    # Nested invocation in co2 must ignore co1's inherited injected paths.
    env2 = apply_checkout_pythonpath(co2, env1)
    proc2 = subprocess.run(
        [sys.executable, "-B", "-c", "import demo_iso; print(demo_iso.SOURCE); print(demo_iso.__file__)"],
        cwd=str(co2),
        env=env2,
        capture_output=True,
        text=True,
        check=True,
    )
    src2, file2 = proc2.stdout.strip().splitlines()
    assert src2 == "checkout-root"
    assert Path(file2).resolve().is_relative_to(co2.resolve())


def test_verification_env_unique_pytest_temp_cleanup_and_explicit_options(tmp_path: Path):
    checkout = tmp_path / "proj"
    checkout.mkdir()
    (checkout / "pyproject.toml").write_text(
        '[tool.pytest.ini_options]\naddopts = "-q --basetemp=.pytest_tmp"\n',
        encoding="utf-8",
    )
    (checkout / "test_probe.py").write_text(
        "import os\n"
        "from pathlib import Path\n"
        "def test_probe(tmp_path):\n"
        "    assert Path(os.environ['TEMP']).is_dir()\n"
        "    assert not tmp_path.resolve().is_relative_to(Path.cwd().resolve() / '.pytest_tmp')\n",
        encoding="utf-8",
    )

    seen_roots: list[Path] = []
    for _ in range(2):
        with verification_python_env(checkout, command="pytest test_probe.py") as venv:
            tmp_dir = Path(venv["TEMP"])
            assert venv["TMP"] == venv["TEMP"] == venv["TMPDIR"]
            assert tmp_dir.is_dir()
            seen_roots.append(tmp_dir.parent)
            proc = subprocess.run(
                [sys.executable, "-B", "-m", "pytest", "test_probe.py"],
                cwd=str(checkout),
                env=venv,
                capture_output=True,
                text=True,
                check=False,
            )
            assert proc.returncode == 0, proc.stdout + proc.stderr
        assert not seen_roots[-1].exists()

    assert seen_roots[0] != seen_roots[1]
    assert not (checkout / ".pytest_tmp").exists()
    assert not (checkout / ".pytest_cache").exists()

    # Respect explicit command and user PYTEST_ADDOPTS options.
    with verification_python_env(
        checkout,
        command="pytest --basetemp=custom_bt -o cache_dir=custom_cache",
        base_env={"PYTEST_ADDOPTS": "-k smoke"},
    ) as venv:
        assert venv["PYTEST_ADDOPTS"] == "-k smoke"
        assert BATON_PYTEST_ADDOPTS_MARKER not in venv

    with verification_python_env(
        checkout,
        command="pytest",
        base_env={"PYTEST_ADDOPTS": "--basetemp=/user/bt -p no:cacheprovider"},
    ) as venv:
        assert venv["PYTEST_ADDOPTS"] == "--basetemp=/user/bt -p no:cacheprovider"
        assert BATON_PYTEST_ADDOPTS_MARKER not in venv


def test_worker_env_checkout_scoped_nested_and_no_files_created(tmp_path: Path):
    co1 = tmp_path / "wt1"
    (co1 / "src").mkdir(parents=True)
    co2 = tmp_path / "wt2"
    (co2 / "src").mkdir(parents=True)

    ro_node = _make_node(WriteMode.READ_ONLY)
    rw_node = _make_node(WriteMode.WORKTREE_WRITE)

    env1 = _inject_atree_env({"PYTEST_ADDOPTS": "-k unit"}, ro_node, co1)
    assert not (co1 / ".pytest_tmp").exists()
    assert not (co1 / ".pytest_cache").exists()
    tokens1 = shlex.split(env1["PYTEST_ADDOPTS"])
    assert f"--basetemp={(co1.resolve() / '.pytest_tmp').as_posix()}" in tokens1
    assert f"cache_dir={(co1.resolve() / '.pytest_cache').as_posix()}" in tokens1
    assert "-k" in tokens1 and "unit" in tokens1

    # Nested worker replaces inherited Baton pytest/pythonpath markers and keeps user flags.
    env2 = _inject_atree_env(env1, rw_node, co2)
    tokens2 = shlex.split(env2["PYTEST_ADDOPTS"])
    assert f"--basetemp={(co2.resolve() / '.pytest_tmp').as_posix()}" in tokens2
    assert f"--basetemp={(co1.resolve() / '.pytest_tmp').as_posix()}" not in tokens2
    assert "-k" in tokens2 and "unit" in tokens2
    assert env2["PYTHONPATH"].split(os.pathsep)[:2] == [
        str((co2 / "src").resolve()),
        str(co2.resolve()),
    ]
    assert str((co1 / "src").resolve()) not in env2["PYTHONPATH"].split(os.pathsep)
    assert not (co2 / ".pytest_tmp").exists()
    assert not (co2 / ".pytest_cache").exists()

    prepared = MockAdapter().prepare(rw_node, co2, "ping", base_env={})
    assert prepared.env["PYTHONPATH"].split(os.pathsep)[0] == str((co2 / "src").resolve())


def test_merge_gate4_and_finalize_verify_isolate_checkout_imports(tmp_path: Path, monkeypatch):
    repo, _ = _init_temp_git_repo(tmp_path)
    (repo / "src").mkdir(exist_ok=True)
    (repo / "src" / "iso_mod.py").write_text('VAL = "base"\n', encoding="utf-8")
    (repo / "check_iso.py").write_text(
        "import os\n"
        "from pathlib import Path\n"
        "import iso_mod\n"
        "assert iso_mod.VAL == 'child'\n"
        "assert Path(iso_mod.__file__).resolve().is_relative_to(Path.cwd().resolve() / 'src')\n"
        "assert Path(os.environ['TEMP']).is_dir()\n",
        encoding="utf-8",
    )
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "add iso_mod")
    base_commit = _git(repo, "rev-parse", "HEAD")

    stale = tmp_path / "stale_site"
    stale.mkdir()
    (stale / "iso_mod.py").write_text('VAL = "stale"\n', encoding="utf-8")
    monkeypatch.setenv("PYTHONPATH", str(stale.resolve()))

    mgr = GitWorktreeManager(repo)
    run_id = "run-20261227-a1b2c3"
    mgr.ensure_merge_buffer(run_id=run_id, parent_node_id="root", base_ref=base_commit)
    wt = mgr.create_node_worktree(run_id=run_id, node_id="n-1", base_ref=base_commit)
    (wt.worktree_path / "src" / "iso_mod.py").write_text('VAL = "child"\n', encoding="utf-8")
    _git(wt.worktree_path, "commit", "-am", "update iso_mod")

    verify_cmd = f'"{sys.executable}" -B check_iso.py'
    res = mgr.merge_child_to_parent_buffer(
        run_id=run_id,
        parent_node_id="root",
        child_node_id="n-1",
        child_branch=wt.branch_name,
        child_base_commit=base_commit,
        contract=NodeContract(
            title="iso",
            goal="iso",
            allowed_paths=["src/iso_mod.py"],
            write_mode=WriteMode.WORKTREE_WRITE,
            verify_cmd=verify_cmd,
        ),
    )
    assert res.status == "MERGED", res.verify_output_tail

    out = mgr.finalize_root_buffer_to_base(
        run_id=run_id,
        base_branch=_git(repo, "rev-parse", "--abbrev-ref", "HEAD"),
        verify_commands=[verify_cmd],
    )
    assert out["strategy"] == "ff-only"
