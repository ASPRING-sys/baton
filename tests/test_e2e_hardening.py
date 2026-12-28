"""Exercise the installed CLI protocol across fresh processes and real Git worktrees."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest
from fastapi.testclient import TestClient


@pytest.fixture(autouse=True)
def isolated_environment(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # Both the CLI subprocesses and the in-process demo inherit this environment.
    for key in list(os.environ):
        # Windows cannot restore an empty GIT_CONFIG_VALUE_n via os.environ.
        # Leave inherited indexed Git configuration intact across the test suite.
        if key.startswith(("GIT_CONFIG_KEY_", "GIT_CONFIG_VALUE_", "GIT_CONFIG_COUNT")):
            continue
        if key.startswith(("BATON_", "GIT_")):
            monkeypatch.delenv(key)
    # Restore the isolation guards removed by the environment reset above.
    monkeypatch.setenv("BATON_SKILL_AUTO_SYNC", "0")
    monkeypatch.setenv("BATON_POOL_STATE_PATH", str(tmp_path / "pool.json"))
    monkeypatch.setenv("BATON_DISABLE_LIVE_PROBE", "1")
    monkeypatch.setenv("BATON_CONFIG_PATH", str(tmp_path / "config.yaml"))
    monkeypatch.setenv("BATON_WORKTREES_ROOT", str(tmp_path / "wt"))
    monkeypatch.setenv("PYTHONPATH", str(Path(__file__).resolve().parents[1] / "src"))
    monkeypatch.setenv("PYTHONIOENCODING", "utf-8")
    monkeypatch.setenv("PATH", str(Path(sys.executable).parent), prepend=os.pathsep)
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(tmp_path / "gitconfig"))
    for role in ("AUTHOR", "COMMITTER"):
        monkeypatch.setenv(f"GIT_{role}_NAME", "Baton Tests")
        monkeypatch.setenv(f"GIT_{role}_EMAIL", "tests@example.invalid")


def _git(directory: Path, *args: str) -> str:
    return subprocess.run(
        ["git", *args], cwd=directory, capture_output=True, text=True,
        encoding="utf-8", check=True, timeout=30,
    ).stdout.strip()


def _cli(repo: Path, command: str, *args: str, code: int = 0) -> str:
    env = os.environ.copy()
    proc = subprocess.run(
        [sys.executable, "-m", "baton.cli", command, "--repo", str(repo), *args],
        cwd=repo, env=env, capture_output=True, text=True, encoding="utf-8", timeout=120,
    )
    assert proc.returncode == code, (proc.args, proc.stdout, proc.stderr)
    return proc.stdout


class _Run:
    def __init__(self, tmp_path: Path):
        self.repo = tmp_path / "repo"
        self.repo.mkdir(exist_ok=True)
        session = json.loads(_cli(
            self.repo, "init-run", "--goal", "Test real Git integration", "--root-agent", "codex",
        ))
        assert session["root_agent"] == "codex"
        self.rid = session["run_id"]
        self.buffer = tmp_path / "wt" / self.rid / "root" / "buffer"
        assert self.buffer.is_dir()

    def command(self, command: str, *args: str, code: int = 0) -> dict:
        return json.loads(_cli(self.repo, command, "--run-id", self.rid, *args, code=code))

    def spawn(
        self, node: str, path: str, content: str, *,
        allow: str | None = None, verify: str | None = None,
    ) -> Path:
        prompt = json.dumps({"mode": "write_only", "file": path, "content": content})
        result = self.command(
            "spawn", "--node-id", node, "--model", "mock", "--role", "leaf",
            "--title", node, "--goal", f"Write {path}", "--allow", allow or path,
            "--prompt", prompt, *(["--verify-cmd", verify] if verify else []),
        )
        assert result["exit_code"] == 0 and not result["timed_out"]
        work = Path(result["worktree_path"])
        assert _git(work, "show", f"HEAD:{path}") == content.strip()
        assert not _git(work, "status", "--porcelain")
        return work

    def merge(self, node: str, expected: str = "MERGED") -> dict:
        result = self.command("merge", "--child", node, code=0 if expected == "MERGED" else 1)
        assert result["status"] == expected, result
        assert result["child_node_id"] == node
        return result

    def assert_unchanged(self, before: str, result: dict) -> None:
        assert result["savepoint_commit"] == before
        assert _git(self.buffer, "rev-parse", "HEAD") == before
        assert not _git(self.buffer, "status", "--porcelain")


def test_e2e_cli_empty_dir_full_lifecycle_and_cleanup(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    assert not list(repo.iterdir())
    run = _Run(tmp_path)
    assert (repo / ".git").is_dir()
    content = "def add(a, b):\n    return a + b\n"
    work = run.spawn("n-calc", "app/calc.py", content)
    result = run.merge("n-calc")
    assert result["merge_commit"] == _git(run.buffer, "rev-parse", "HEAD")
    assert not (repo / "app/calc.py").exists()

    report = _cli(repo, "report", "--run-id", run.rid)
    assert "app/calc.py" in report
    assert "### Workflow Efficiency Trend" in report
    assert "Ready" in report
    assert run.command("report", "--json", "--review-lines", "1")["review_nodes"]["n-calc"] == 2

    finalized = run.command("finalize")
    assert set(finalized["cleaned_nodes"]) == {"root", "n-calc"}
    assert _git(repo, "branch", "--show-current") == "main"
    assert _git(repo, "show", "main:app/calc.py") == content.strip()
    assert (repo / "app/calc.py").read_text(encoding="utf-8") == content
    assert not work.exists() and not run.buffer.exists()
    assert not run.buffer.parent.parent.exists()
    assert not _git(repo, "branch", "--list", f"baton/{run.rid}/*")
    assert _git(repo, "worktree", "list", "--porcelain").count("worktree ") == 1


def test_finalize_keep_worktrees_and_invalid_flags(tmp_path: Path) -> None:
    run = _Run(tmp_path)
    work = run.spawn("n-keep", "feature.py", "value = 7\n")
    run.merge("n-keep")
    _cli(run.repo, "finalize", "--keep-worktrees", "--cleanup", code=2)
    assert not (run.repo / "feature.py").exists()
    result = run.command("finalize", "--keep-worktrees")
    assert "cleaned_nodes" not in result
    assert (run.repo / "feature.py").exists()
    assert work.is_dir() and run.buffer.is_dir()
    assert len(_git(run.repo, "branch", "--list", f"baton/{run.rid}/*").splitlines()) == 2


def test_e2e_cli_scope_violation_rejected_and_buffer_untouched(tmp_path: Path) -> None:
    run = _Run(tmp_path)
    before = _git(run.buffer, "rev-parse", "HEAD")
    run.spawn("n-scope", "src/forbidden.py", "X = 1\n", allow="src/ok.py")
    result = run.merge("n-scope", "SCOPE_VIOLATION")
    assert "src/forbidden.py" in result["violating_files"]
    run.assert_unchanged(before, result)
    assert not (run.buffer / "src/forbidden.py").exists()


def test_e2e_cli_verify_failed_rolls_back_buffer_to_savepoint(tmp_path: Path) -> None:
    run = _Run(tmp_path)
    before = _git(run.buffer, "rev-parse", "HEAD")
    run.spawn("n-bad", "src/bad.py", "BAD = True\n", verify='python -c "import sys; sys.exit(1)"')
    result = run.merge("n-bad", "VERIFY_FAILED")
    assert result["verify_exit_code"] == 1
    run.assert_unchanged(before, result)
    assert not (run.buffer / "src/bad.py").exists()


def test_e2e_cli_merge_conflict_aborts_cleanly_without_corrupting_buffer(tmp_path: Path) -> None:
    seed = _Run(tmp_path)
    seed.spawn("n-seed", "shared.txt", "original\n")
    seed.merge("n-seed")
    seed.command("finalize", "--cleanup")
    assert _git(seed.repo, "show", "main:shared.txt") == "original"

    run = _Run(tmp_path)
    a = run.spawn("n-a", "shared.txt", "from A\n")
    b = run.spawn("n-b", "shared.txt", "from B\n")
    base = _git(run.repo, "rev-parse", "main")
    assert _git(a, "rev-parse", "HEAD^") == _git(b, "rev-parse", "HEAD^") == base
    first = run.merge("n-a")
    before = _git(run.buffer, "rev-parse", "HEAD")
    assert before == first["merge_commit"]
    result = run.merge("n-b", "MERGE_CONFLICT")
    assert "shared.txt" in result["conflict_files"]
    run.assert_unchanged(before, result)
    assert not Path(_git(run.buffer, "rev-parse", "--absolute-git-dir"), "MERGE_HEAD").exists()
    assert (run.buffer / "shared.txt").read_text(encoding="utf-8") == "from A\n"


def test_e2e_cli_resume_recovers_crashed_node_stale_lock_and_switches_root(tmp_path: Path) -> None:
    run = _Run(tmp_path)
    run.spawn("n-done", "done.txt", "finished\n")
    run.merge("n-done")
    work = run.spawn("n-crashed", "pending.txt", "pending\n")
    # Simulate a later interrupted execution after the first successful attempt.
    run.command("handoff", "--node", "n-crashed", "--to-model", "mock", "--keep-wip")
    dirty = work / "unfinished.txt"
    dirty.write_text("interrupted", encoding="utf-8")
    assert _git(work, "status", "--porcelain")
    lock = run.repo / ".git" / "index.lock"
    lock.touch(exist_ok=False)

    result = run.command("resume", "--root-agent", "dsh_pro")
    assert not lock.exists()
    assert "n-done" in result["preserved_completed"]
    assert "n-crashed" in result["recovered_nodes"]
    assert result["root_agent"] == "dsh/deepseek-v4-pro"
    assert dirty.read_text(encoding="utf-8") == "interrupted"
    assert _git(work, "show", "HEAD:pending.txt") == "pending"
    assert _git(run.buffer, "show", "HEAD:done.txt") == "finished"
    nodes = {n["node_id"]: n for n in run.command("tree", "--json")["nodes"]}
    assert nodes["root"]["model"] == "dsh/deepseek-v4-pro"
    assert nodes["n-done"]["status"] == "COMPLETED"
    assert nodes["n-crashed"]["status"] == "PAUSED"


def test_e2e_cli_handoff_clean_rollback_vs_keep_wip_and_demo_api(tmp_path: Path) -> None:
    from baton.server import create_app

    run = _Run(tmp_path)
    work = run.spawn("n-wip", "draft.txt", "initial\n")
    base = _git(work, "rev-parse", "HEAD^")
    wip = work / "draft.txt"
    wip.write_text("discard me\n", encoding="utf-8")
    clean = run.command("handoff", "--node", "n-wip", "--to-model", "codex", "--clean-rollback")
    assert clean["active_model"] == "codex"
    assert clean["handoff"]["savepoint_commit"] == _git(work, "rev-parse", "HEAD") == base
    assert not wip.exists() and not _git(work, "status", "--porcelain")

    wip.write_text("keep me\n", encoding="utf-8")
    kept = run.command("handoff", "--node", "n-wip", "--to-model", "dsh_pro", "--keep-wip")
    assert kept["active_model"] == "dsh/deepseek-v4-pro"
    assert kept["handoff"]["savepoint_commit"] == _git(work, "rev-parse", "HEAD")
    assert _git(work, "rev-parse", "HEAD^") == base
    assert _git(work, "show", "HEAD:draft.txt") == "keep me"
    assert not _git(work, "status", "--porcelain")

    before = _git(run.repo, "worktree", "list", "--porcelain")
    with TestClient(create_app(run.repo)) as client:
        response = client.post("/api/demo/mock-tree")
        assert response.status_code == 200, response.text
        demo = response.json()
        assert demo["run_id"] != run.rid
        nodes = {n["node_id"]: n for n in demo["nodes"]}
        assert len(nodes) == 7
        assert {n["depth"] for n in nodes.values()} == {0, 1, 2}
        assert nodes["root"]["parent_id"] is None
        for node in nodes.values():
            if node["depth"]:
                assert nodes[node["parent_id"]]["depth"] == node["depth"] - 1
        cleanup = client.post(f"/api/runs/{demo['run_id']}/cleanup")
        assert cleanup.status_code == 200, cleanup.text
        assert set(cleanup.json()["cleaned_nodes"]) == set(nodes)
    assert _git(run.repo, "worktree", "list", "--porcelain") == before


def test_process_death_during_verify_blocks_finalize_and_recovers_parent(tmp_path: Path) -> None:
    run = _Run(tmp_path)
    run.spawn("n-good", "ok.txt", "accepted")
    before = run.merge("n-good")["merge_commit"]
    work = run.spawn("n-pending", "pending.txt", "incomplete", verify="exit 0")
    source = _git(work, "rev-parse", "HEAD")
    # Exit after real Git merge but before recording a verification result.
    crash = subprocess.run(
        [sys.executable, "-c", (
            "import os; import baton.supervisor.job_windows as j; "
            "j.run_managed_command = lambda *a, **kw: os._exit(75); "
            "from baton.cli import main; main(['merge','--child','n-pending'])"
        )], cwd=run.repo, timeout=30,
    )
    assert crash.returncode == 75
    assert (run.buffer / "pending.txt").exists()
    assert not run.command("report", "--json")["ready_to_finalize"]
    _cli(run.repo, "finalize", code=1)
    assert not (run.repo / "pending.txt").exists()
    assert run.command("resume")["recovered_nodes"] == ["n-pending"]
    assert run.command("resume")["recovered_nodes"] == []
    assert _git(run.buffer, "rev-parse", "HEAD") == before
    assert not (run.buffer / "pending.txt").exists()
    assert _git(work, "rev-parse", "HEAD") == source
    _cli(run.repo, "finalize", code=1)  # FAILED requires an explicit decision
    run.command("prune", "--node", "n-pending", "--action", "CANCEL")
    run.command("finalize")
    assert (run.repo / "ok.txt").exists() and not (run.repo / "pending.txt").exists()


@pytest.mark.parametrize("action", ["PAUSE", "CANCEL"])
def test_finalize_rejects_inactive_root_before_modifying_base(tmp_path: Path, action: str) -> None:
    run = _Run(tmp_path)
    before = _git(run.repo, "rev-parse", "HEAD")
    run.spawn("n-done", "file.txt", "accepted")
    run.merge("n-done")
    run.command("prune", "--node", "root", "--action", action)
    assert not run.command("report", "--json")["ready_to_finalize"]
    _cli(run.repo, "finalize", code=1)
    assert _git(run.repo, "rev-parse", "HEAD") == before
