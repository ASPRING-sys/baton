from __future__ import annotations

import json
import subprocess
from pathlib import Path

from baton.metrics import NodeTelemetry
from baton.models import (
    EffortLevel,
    HandoffReason,
    ModelKind,
    NodeContract,
    NodeRole,
    NodeStatus,
    WriteMode,
)
from baton.supervisor import (
    DshProAdapter,
    ExecutionResult,
    TreeRuntime,
    is_codex_quota_exhausted,
)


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


def _init_repo(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-b", "main")
    _git(repo, "config", "user.name", "Test Bot")
    _git(repo, "config", "user.email", "test@baton.local")
    (repo / "src").mkdir()
    (repo / "src" / "core.py").write_text("X = 1\n", encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "init")
    return repo


def test_dsh_pro_adapter_and_quota_error_detection(tmp_path: Path) -> None:
    assert is_codex_quota_exhausted(1, "", "Error: 429 Too Many Requests - 5-hour usage limit reached")
    assert is_codex_quota_exhausted(1, "insufficient_quota", "")
    assert not is_codex_quota_exhausted(0, "rate limit mentioned in docs", "")
    assert not is_codex_quota_exhausted(1, "SyntaxError: invalid syntax", "")

    from baton.models import AgentNode

    wt = tmp_path / "wt"
    wt.mkdir()
    node = AgentNode(
        node_id="n-pro",
        run_id="run-20261225-aa1122",
        parent_id="root",
        depth=1,
        role=NodeRole.MANAGER,
        model=ModelKind.DSH_PRO,
        effort=EffortLevel.HIGH,
        contract=NodeContract(
            title="Pro Manager",
            goal="Take over from Codex",
            write_mode=WriteMode.WORKTREE_WRITE,
        ),
    )
    inv = DshProAdapter(
        dsh_exe=tmp_path / "DSH NEXT.exe",
        dsh_cli_js=tmp_path / "bin.js",
        overlay_dir=tmp_path / "overlays",
        model_id="deepseek-v4-pro",
    ).prepare(node, wt, "Continue WIP", base_env={}, require_binary=False)

    assert inv.env["ELECTRON_RUN_AS_NODE"] == "1"
    assert inv.env["BATON_DSH_PRO_MODEL"] == "deepseek-v4-pro"
    assert inv.suppress_stderr is True
    assert "workspace-write" in inv.cmd
    patch_file = tmp_path / "overlays" / "dsh-pro-high.yml"
    assert patch_file.is_file()
    patch_text = patch_file.read_text(encoding="utf-8")
    assert "model: deepseek-v4-pro" in patch_text
    assert "reasoningEffort: high" in patch_text


def test_in_place_codex_to_dsh_pro_handoff_preserves_wip_buffer_and_split_ledger(
    tmp_path: Path,
) -> None:
    repo = _init_repo(tmp_path)
    rt = TreeRuntime(repo)
    hs = rt.init_run(goal="Test seamless handoff", workflow_version="v0.3-handoff")
    rid = hs.run_id

    # Spawn manager n-core and child n-core-1 (merges into n-core/buffer)
    rt.spawn_and_run(
        run_id=rid,
        parent_id="root",
        node_id="n-core",
        role=NodeRole.MANAGER,
        model=ModelKind.MOCK,
        contract=NodeContract(title="Core", goal="Build core", allowed_paths=["src/"]),
        prompt=json.dumps({"mode": "noop"}),
    )
    with rt.store._write_tx() as conn:
        conn.execute(
            "UPDATE nodes SET model = ?, effort = ? WHERE run_id = ? AND node_id = ?",
            (ModelKind.CODEX.value, EffortLevel.HIGH.value, rid, "n-core"),
        )
    rt.store.transition_node(rid, "n-core", NodeStatus.WAITING_CHILDREN, reason="spawn children")
    rt.store.record_telemetry(
        NodeTelemetry(
            run_id=rid,
            node_id="n-core",
            attempt=1,
            model=ModelKind.CODEX,
            effort=EffortLevel.HIGH,
            outcome="ACCEPTED",
            measured_input_tokens=1800,
            measured_output_tokens=400,
        )
    )

    rt.spawn_and_run(
        run_id=rid,
        parent_id="n-core",
        node_id="n-core-1",
        role=NodeRole.LEAF,
        model=ModelKind.MOCK,
        contract=NodeContract(title="Leaf", goal="Write helper", allowed_paths=["src/helper.py"]),
        prompt=json.dumps({"mode": "commit", "file": "src/helper.py", "content": "H = 1\n"}),
    )
    assert rt.merge_child(run_id=rid, child_node_id="n-core-1").status == "MERGED"

    # Simulate uncommitted WIP file left by Codex right before hitting 5h quota limit
    core_node = rt.store.get_node(rid, "n-core")
    assert core_node is not None and core_node.worktree_path is not None
    wip_file = Path(core_node.worktree_path) / "src" / "wip.py"
    wip_file.write_text("# half-written by codex\nSTEP = 1\n", encoding="utf-8")

    # Simulate Codex quota failure -> automatic fallback handoff to DeepSeek-V4-Pro
    rt.store.transition_node(rid, "n-core", NodeStatus.FAILED, reason="codex quota limit")
    fallback = rt.handle_codex_quota_fallback(
        run_id=rid,
        node_id="n-core",
        exec_res=ExecutionResult(
            node_id="n-core",
            exit_code=1,
            stdout_tail="",
            stderr_tail="Error 429: 5-hour usage limit reached",
        ),
        fallback_effort=EffortLevel.HIGH,
        resume_with_adapter=False,
    )
    assert fallback is not None
    updated, ho_rec, _ = fallback

    # Same logical node & same buffer_branch preserved, model switched in-place to dsh_pro!
    assert updated.node_id == "n-core"
    assert updated.model == ModelKind.DSH_PRO
    assert updated.effort == EffortLevel.HIGH
    assert updated.status == NodeStatus.RUNNING
    assert updated.buffer_branch == core_node.buffer_branch

    # Handoff record captured WIP savepoint commit, buffer authority, merged child, and Codex spend
    assert ho_rec.reason == HandoffReason.QUOTA_EXHAUSTED
    assert ho_rec.transferred_buffer is True
    assert ho_rec.merged_children_snapshot == ["n-core-1"]
    assert ho_rec.from_tokens == 2200
    assert ho_rec.savepoint_commit is not None
    assert _git(Path(core_node.worktree_path), "status", "--porcelain") == ""

    # Record V4-Pro continuation spend -> per-model & per-node split accounting is exact
    rt.store.record_telemetry(
        NodeTelemetry(
            run_id=rid,
            node_id="n-core",
            attempt=2,
            model=ModelKind.DSH_PRO,
            effort=EffortLevel.HIGH,
            outcome="ACCEPTED",
            measured_input_tokens=900,
            measured_output_tokens=300,
        )
    )
    rep = rt.get_run_metrics(rid)
    assert rep.by_model["codex"].total_tokens == 2200
    assert rep.by_model["dsh/deepseek-v4-pro"].total_tokens == 1200
    assert rep.by_node["n-core"].total_tokens == 3400
    assert rep.by_node["n-core"].by_model == {"codex": 2200, "dsh/deepseek-v4-pro": 1200}
