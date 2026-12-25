from __future__ import annotations

import json
import subprocess
import sys
import time
from pathlib import Path

import pytest

from agenttree.cli import main as cli_main
from agenttree.models import (
    AgentNode,
    ControlAction,
    EffortLevel,
    ModelKind,
    NodeContract,
    NodeRole,
    NodeStatus,
    WriteMode,
)
from agenttree.supervisor import (
    AdapterConfigError,
    CodexAdapter,
    DshAdapter,
    TreeRuntime,
    is_pid_alive,
)
from agenttree.supervisor.adapters import CODEX_STRIP_ENV_VARS


def _git(repo: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", *args],
        cwd=str(repo),
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=True,
    )
    return proc.stdout.strip()


def _init_temp_repo(tmp_path: Path) -> tuple[Path, str]:
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-b", "main")
    _git(repo, "config", "user.name", "Test Bot")
    _git(repo, "config", "user.email", "test@agenttree.local")
    (repo / "src" / "a").mkdir(parents=True)
    (repo / "src" / "b").mkdir(parents=True)
    (repo / "src" / "a" / "alpha.py").write_text("X = 1\n", encoding="utf-8")
    (repo / "src" / "b" / "beta.py").write_text("Y = 2\n", encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "init")
    return repo, _git(repo, "rev-parse", "HEAD")


def test_codex_and_dsh_adapter_contracts(tmp_path: Path) -> None:
    fake_wt = tmp_path / "wt"
    fake_wt.mkdir()

    # CodexAdapter strips all 5 IPC env vars and passes literal stdin + --ephemeral
    codex_node = AgentNode(
        node_id="n-codex1",
        run_id="run-20261225-a1b2c3",
        parent_id="root",
        depth=1,
        role=NodeRole.LEAF,
        model=ModelKind.CODEX,
        effort=EffortLevel.HIGH,
        contract=NodeContract(
            title="Core",
            goal="Implement",
            write_mode=WriteMode.WORKTREE_WRITE,
        ),
    )
    dirty_env = {k: "should-be-removed" for k in CODEX_STRIP_ENV_VARS}
    dirty_env["PATH"] = "C:\\Windows"
    codex_inv = CodexAdapter(codex_cmd=tmp_path / "codex.cmd").prepare(
        codex_node,
        fake_wt,
        "Fix bug safely",
        base_env=dirty_env,
        require_binary=False,
    )
    for forbidden_key in CODEX_STRIP_ENV_VARS:
        assert forbidden_key not in codex_inv.env
    assert codex_inv.env["ATREE_NODE_ID"] == "n-codex1"
    assert "--ephemeral" in codex_inv.cmd
    assert "model_reasoning_effort=high" in codex_inv.cmd
    assert "workspace-write" in codex_inv.cmd
    assert codex_inv.stdin_text == "Fix bug safely"

    # DshAdapter sets ELECTRON_RUN_AS_NODE=1, validates overlay, defaults read-only, suppresses stderr
    skills_dir = tmp_path / "dsh-skill"
    skills_dir.mkdir()
    (skills_dir / "account.yml").write_text("reasoningEffort: high\n", encoding="utf-8")
    (skills_dir / "account-low.yml").write_text("reasoningEffort: low\n", encoding="utf-8")

    dsh_node = AgentNode(
        node_id="n-dsh1",
        run_id="run-20261225-a1b2c3",
        parent_id="root",
        depth=1,
        role=NodeRole.LEAF,
        model=ModelKind.DSH,
        effort=EffortLevel.HIGH,
        contract=NodeContract(
            title="Audit",
            goal="Check invariants",
            write_mode=WriteMode.READ_ONLY,
        ),
    )
    dsh_inv = DshAdapter(
        dsh_exe=tmp_path / "DSH NEXT.exe",
        dsh_cli_js=tmp_path / "bin.js",
        skills_dir=skills_dir,
    ).prepare(
        dsh_node,
        fake_wt,
        "Audit state machine",
        base_env={},
        require_binary=False,
    )
    assert dsh_inv.env["ELECTRON_RUN_AS_NODE"] == "1"
    assert "--profile" in dsh_inv.cmd and "headless" in dsh_inv.cmd
    assert "--permission-mode" in dsh_inv.cmd and "read-only" in dsh_inv.cmd
    assert dsh_inv.suppress_stderr is True

    # Mismatched effort inside overlay must fail fast
    (skills_dir / "account-low.yml").write_text("reasoningEffort: high\n", encoding="utf-8")
    bad_dsh = dsh_node.model_copy(update={"effort": EffortLevel.LOW})
    with pytest.raises(AdapterConfigError, match="effort mismatch"):
        DshAdapter(
            dsh_exe=tmp_path / "DSH NEXT.exe",
            dsh_cli_js=tmp_path / "bin.js",
            skills_dir=skills_dir,
        ).prepare(bad_dsh, fake_wt, "Audit", base_env={}, require_binary=False)


def test_job_object_prune_kill_leaves_zero_orphan_grandchildren(tmp_path: Path) -> None:
    repo, _ = _init_temp_repo(tmp_path)
    rt = TreeRuntime(repo)
    hs = rt.init_run(goal="Test orphan-free pruning", root_agent=ModelKind.ANTIGRAVITY)

    pid_file = tmp_path / "pids.json"
    prompt = json.dumps({"mode": "sleep_with_child", "pid_file": str(pid_file), "duration_s": 30.0})

    _, _tree = rt.spawn_child_async(
        run_id=hs.run_id,
        parent_id="root",
        node_id="n-sleep",
        role=NodeRole.LEAF,
        model=ModelKind.MOCK,
        contract=NodeContract(title="Sleeper", goal="Spawn grandchild", allowed_paths=["src/a/"]),
        prompt=prompt,
    )

    # Wait until the worker writes both parent_pid and grandchild_pid
    deadline = time.monotonic() + 10.0
    while not pid_file.is_file() and time.monotonic() < deadline:
        time.sleep(0.05)
    assert pid_file.is_file(), "Mock worker did not start and record PIDs in time"

    pids = json.loads(pid_file.read_text(encoding="utf-8"))
    parent_pid = int(pids["parent_pid"])
    grandchild_pid = int(pids["grandchild_pid"])
    assert is_pid_alive(parent_pid)
    assert is_pid_alive(grandchild_pid)

    # Prune with KILL -> Windows Job Object MUST terminate BOTH parent and grandchild!
    affected = rt.prune_subtree(
        run_id=hs.run_id,
        target_node_id="n-sleep",
        action=ControlAction.KILL,
        reason="verify orphan-free kill",
    )
    assert affected == ("n-sleep",)

    wait_dead = time.monotonic() + 3.0
    while (is_pid_alive(parent_pid) or is_pid_alive(grandchild_pid)) and time.monotonic() < wait_dead:
        time.sleep(0.05)

    assert not is_pid_alive(parent_pid), f"Parent PID {parent_pid} survived KILL"
    assert not is_pid_alive(grandchild_pid), f"Orphan grandchild PID {grandchild_pid} survived KILL"

    node = rt.store.get_node(hs.run_id, "n-sleep")
    assert node is not None
    assert node.status == NodeStatus.CANCELLED
    assert node.dirty_worktree is True


def test_zero_token_cli_end_to_end_tree_merge_escalate_and_metrics(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo, base_sha = _init_temp_repo(tmp_path)

    # 1. init-run
    rc = cli_main(
        [
            "init-run",
            "--repo",
            str(repo),
            "--goal",
            "End-to-end Mock bootstrap",
            "--root-agent",
            "antigravity",
            "--workflow-version",
            "v0.1-kernel",
        ]
    )
    assert rc == 0
    hs = json.loads(capsys.readouterr().out)
    run_id = hs["run_id"]

    # 2. spawn two isolated Mock children
    prompt_a = json.dumps({"mode": "commit", "file": "src/a/alpha.py", "content": "X = 100\n"})
    prompt_b = json.dumps({"mode": "commit", "file": "src/b/beta.py", "content": "Y = 200\n"})

    assert (
        cli_main(
            [
                "spawn",
                "--repo",
                str(repo),
                "--node-id",
                "n-a",
                "--model",
                "mock",
                "--title",
                "Update alpha",
                "--goal",
                "Set X=100",
                "--allow",
                "src/a/",
                "--prompt",
                prompt_a,
            ]
        )
        == 0
    )
    capsys.readouterr()

    assert (
        cli_main(
            [
                "spawn",
                "--repo",
                str(repo),
                "--node-id",
                "n-b",
                "--model",
                "mock",
                "--title",
                "Update beta",
                "--goal",
                "Set Y=200",
                "--allow",
                "src/b/",
                "--prompt",
                prompt_b,
            ]
        )
        == 0
    )
    capsys.readouterr()

    # 3. merge both children into root Merge Buffer (main stays untouched!)
    assert cli_main(["merge", "--repo", str(repo), "--child", "n-a"]) == 0
    res_a = json.loads(capsys.readouterr().out)
    assert res_a["status"] == "MERGED"

    assert cli_main(["merge", "--repo", str(repo), "--child", "n-b"]) == 0
    res_b = json.loads(capsys.readouterr().out)
    assert res_b["status"] == "MERGED"

    assert _git(repo, "rev-parse", "main") == base_sha
    assert _git(repo, "status", "--porcelain") == ""

    # 4. tree --json shows both COMPLETED
    assert cli_main(["tree", "--repo", str(repo), "--json"]) == 0
    tree_view = json.loads(capsys.readouterr().out)
    statuses = {n["node_id"]: n["status"] for n in tree_view["nodes"]}
    assert statuses == {"root": "RUNNING", "n-a": "COMPLETED", "n-b": "COMPLETED"}

    # 5. metrics & trend work passively with zero extra quota
    assert cli_main(["metrics", "--repo", str(repo)]) == 0
    rep = json.loads(capsys.readouterr().out)
    assert rep["run_id"] == run_id
    assert rep["accepted_attempts"] == 2
    assert rep["first_pass_auto_merge_rate"] == 1.0
    assert rep["context_isolation_ratio"] is not None

    assert cli_main(["metrics", "--repo", str(repo), "--trend"]) == 0
    trend = json.loads(capsys.readouterr().out)
    assert len(trend) == 1
    assert trend[0]["workflow_version"] == "v0.1-kernel"


def test_dsh_audit_regressions_packet_c_quota_readonly_telemetry_and_cleanup(
    tmp_path: Path,
) -> None:
    from agenttree.models import RunPolicy
    from agenttree.store import InvariantViolationError

    repo, _ = _init_temp_repo(tmp_path)
    rt = TreeRuntime(repo)
    hs = rt.init_run(
        goal="Packet C regression suite",
        policy=RunPolicy(max_parallel_codex=0, max_parallel_dsh=0),
    )

    # 1. Parallel quota cap blocks spawn BEFORE creating worktree
    with pytest.raises(InvariantViolationError, match="Codex parallel quota exceeded"):
        rt.spawn_child_async(
            run_id=hs.run_id,
            parent_id="root",
            node_id="n-codex-blocked",
            role=NodeRole.LEAF,
            model=ModelKind.CODEX,
            contract=NodeContract(title="C", goal="Blocked"),
            prompt="hello",
        )
    assert rt.store.get_node(hs.run_id, "n-codex-blocked") is None

    # 2. Read-only Mock task transitions to COMPLETED and records ACCEPTED telemetry automatically
    node_ro, res_ro = rt.spawn_and_run(
        run_id=hs.run_id,
        parent_id="root",
        node_id="n-ro",
        role=NodeRole.LEAF,
        model=ModelKind.MOCK,
        contract=NodeContract(
            title="ReadOnly Audit",
            goal="Inspect",
            allowed_paths=["src/a/"],
            write_mode=WriteMode.READ_ONLY,
        ),
        prompt=json.dumps({"mode": "noop"}),
    )
    assert res_ro.exit_code == 0
    assert node_ro.status == NodeStatus.COMPLETED
    assert node_ro.base_commit is not None

    tele = rt.store.list_telemetry(hs.run_id)
    assert len(tele) == 1
    assert tele[0].outcome == "ACCEPTED"
    assert tele[0].prompt_bytes > 0
    assert tele[0].output_bytes > 0

    # 3. Pruned async node cleans live_trees and records CANCELLED telemetry directly
    pid_file = tmp_path / "pids2.json"
    rt.spawn_child_async(
        run_id=hs.run_id,
        parent_id="root",
        node_id="n-pruned",
        role=NodeRole.LEAF,
        model=ModelKind.MOCK,
        contract=NodeContract(title="Sleeper", goal="Cancel me", allowed_paths=["src/b/"]),
        prompt=json.dumps({"mode": "sleep_with_child", "pid_file": str(pid_file), "duration_s": 20.0}),
    )
    rt.prune_subtree(
        run_id=hs.run_id,
        target_node_id="n-pruned",
        action=ControlAction.CANCEL,
        reason="abort test",
    )
    view = rt.get_tree_view(hs.run_id)
    pruned_item = next(n for n in view["nodes"] if n["node_id"] == "n-pruned")
    assert pruned_item["live_process"] is False
    assert pruned_item["status"] == "CANCELLED"

    tele2 = rt.store.list_telemetry(hs.run_id)
    assert any(t.node_id == "n-pruned" and t.outcome == "CANCELLED" for t in tele2)

    # 4. Persisted base_commit survives fresh TreeRuntime restart for merge_child
    node_w, res_w = rt.spawn_and_run(
        run_id=hs.run_id,
        parent_id="root",
        node_id="n-write",
        role=NodeRole.LEAF,
        model=ModelKind.MOCK,
        contract=NodeContract(title="Write", goal="Commit", allowed_paths=["src/b/"]),
        prompt=json.dumps({"mode": "commit", "file": "src/b/beta.py", "content": "Y = 300\n"}),
    )
    assert res_w.exit_code == 0
    rt_restarted = TreeRuntime(repo)
    mres = rt_restarted.merge_child(run_id=hs.run_id, child_node_id="n-write")
    assert mres.status == "MERGED"
    assert rt_restarted.store.get_node(hs.run_id, "n-write").status == NodeStatus.COMPLETED
