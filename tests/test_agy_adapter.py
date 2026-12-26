from __future__ import annotations

from pathlib import Path

import pytest

from agenttree.catalog import (
    BUILTIN_PROFILES,
    list_installed_profiles,
    resolve_profile,
)
from agenttree.models import (
    AgentNode,
    EffortLevel,
    ModelKind,
    NodeContract,
    NodeRole,
    WriteMode,
)
from agenttree.resilience import select_handoff_candidate
from agenttree.supervisor import adapters
from agenttree.supervisor.adapters import (
    AgyCliAdapter,
    CodexAdapter,
    get_adapter,
)


def _node(
    *,
    effort: EffortLevel | None = None,
    write_mode: WriteMode = WriteMode.WORKTREE_WRITE,
    node_id: str = "n-agy1",
) -> AgentNode:
    return AgentNode(
        node_id=node_id,
        run_id="run-20261225-abc123",
        parent_id="root",
        depth=1,
        role=NodeRole.LEAF,
        model=ModelKind.ANTIGRAVITY,
        effort=effort,
        contract=NodeContract(
            title="AGY task",
            goal="Implement change",
            write_mode=write_mode,
        ),
    )


def test_agy_adapter_write_mode_default_model(tmp_path: Path) -> None:
    fake_wt = tmp_path / "wt"
    fake_wt.mkdir()
    agy_cmd = tmp_path / "agy.exe"
    adapter = AgyCliAdapter(agy_cmd=agy_cmd)

    inv = adapter.prepare(
        _node(write_mode=WriteMode.WORKTREE_WRITE),
        fake_wt,
        "Implement the feature",
        base_env={},
        require_binary=False,
    )

    assert inv.cmd == [
        str(agy_cmd),
        "--input-format", "stream-json",
        "--output-format", "stream-json",
        "--model",
        "gemini-4-neon-high",
        "--effort",
        "high",
        "--mode",
        "accept-edits",
    ]
    import json
    assert json.loads(inv.stdin_text) == {"event": "user", "message": {"content": "Implement the feature"}}
    assert inv.stdin_text.endswith("\n")
    assert inv.suppress_stderr is False


def test_agy_adapter_read_only_mode_has_no_skip_permissions(tmp_path: Path) -> None:
    fake_wt = tmp_path / "wt"
    fake_wt.mkdir()
    adapter = AgyCliAdapter(agy_cmd=tmp_path / "agy.exe")

    inv = adapter.prepare(
        _node(write_mode=WriteMode.READ_ONLY),
        fake_wt,
        "Review the change",
        base_env={},
        require_binary=False,
    )

    assert "--mode" in inv.cmd
    assert inv.cmd[inv.cmd.index("--mode") + 1] == "plan"
    assert "--dangerously-skip-permissions" not in inv.cmd


def test_agy_adapter_model_override_and_effort(tmp_path: Path) -> None:
    fake_wt = tmp_path / "wt"
    fake_wt.mkdir()
    adapter = AgyCliAdapter(agy_cmd=tmp_path / "agy.exe")

    inv = adapter.prepare(
        _node(effort=EffortLevel.MEDIUM),
        fake_wt,
        "Think carefully",
        base_env={"ATREE_MODEL_OVERRIDE": "claude-opus-5-5"},
        require_binary=False,
    )

    assert "ATREE_MODEL_OVERRIDE" not in inv.env
    model_idx = inv.cmd.index("--model")
    assert inv.cmd[model_idx + 1] == "claude-opus-5-5-medium"
    effort_idx = inv.cmd.index("--effort")
    assert inv.cmd[effort_idx + 1] == "medium"


def test_get_adapter_returns_agy_adapter(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("ATREE_AGY_CMD", str(tmp_path / "agy.exe"))
    adapter = get_adapter(ModelKind.ANTIGRAVITY)
    assert isinstance(adapter, AgyCliAdapter)
    assert adapter.name == "antigravity"
    assert adapter.agy_cmd == tmp_path / "agy.exe"


def test_catalog_resolves_agy_profiles() -> None:
    assert resolve_profile("agy/gemini-4-neon", BUILTIN_PROFILES).profile_id == (
        "agy/gemini-4-neon"
    )
    assert resolve_profile("neon").profile_id == "agy/gemini-4-neon"
    assert resolve_profile("opus-5.5").profile_id == "agy/claude-opus-5.5"
    assert resolve_profile("hydrogen").profile_id == "agy/gemini-4-hydrogen"


def test_catalog_lists_all_six_agy_profiles_when_available() -> None:
    installed = list_installed_profiles([ModelKind.ANTIGRAVITY])
    assert len(installed) == 6
    assert [p.profile_id for p in installed] == [
        "agy/gemini-4-neon",
        "agy/gemini-4-carbon",
        "agy/claude-opus-5.5",
        "agy/claude-sonnet-5.5",
        "agy/gemini-helium",
        "agy/gemini-4-hydrogen",
    ]
    assert all(p.provider is ModelKind.ANTIGRAVITY for p in installed)
    assert all(p.harness == "agy" for p in installed)


def test_handoff_swaps_codex_to_antigravity_peer() -> None:
    decision = select_handoff_candidate(
        failed_model=ModelKind.CODEX,
        failed_effort=EffortLevel.HIGH,
        node_role=NodeRole.LEAF,
        write_mode=WriteMode.WORKTREE_WRITE,
        available_models=[ModelKind.CODEX, ModelKind.ANTIGRAVITY],
    )
    assert decision.strategy == "PEER_SWAP"
    assert decision.to_model == ModelKind.ANTIGRAVITY
    assert decision.to_effort == EffortLevel.HIGH
    assert decision.requires_escalation is False


def test_codex_adapter_inserts_model_override_after_exec(tmp_path: Path) -> None:
    fake_wt = tmp_path / "wt"
    fake_wt.mkdir()
    codex_cmd = tmp_path / "codex.cmd"
    node = AgentNode(
        node_id="n-codex1",
        run_id="run-20261225-abc123",
        parent_id="root",
        depth=1,
        role=NodeRole.LEAF,
        model=ModelKind.CODEX,
        effort=EffortLevel.HIGH,
        contract=NodeContract(
            title="Codex task",
            goal="Implement change",
            write_mode=WriteMode.WORKTREE_WRITE,
        ),
    )
    adapter = CodexAdapter(codex_cmd=codex_cmd)

    inv = adapter.prepare(
        node,
        fake_wt,
        "Fix it",
        base_env={"ATREE_MODEL_OVERRIDE": "gpt-6.2-sol"},
        require_binary=False,
    )
    assert "ATREE_MODEL_OVERRIDE" not in inv.env
    assert inv.cmd[:4] == [str(codex_cmd), "exec", "-m", "gpt-6.2-sol"]

    no_override = adapter.prepare(
        node,
        fake_wt,
        "Fix it",
        base_env={},
        require_binary=False,
    )
    assert no_override.cmd[:2] == [str(codex_cmd), "exec"]
    assert "-m" not in no_override.cmd


def test_agy_adapter_missing_binary_raises(tmp_path: Path) -> None:
    fake_wt = tmp_path / "wt"
    fake_wt.mkdir()
    adapter = AgyCliAdapter(agy_cmd=tmp_path / "missing-agy.exe")
    with pytest.raises(adapters.AdapterConfigError):
        adapter.prepare(_node(), fake_wt, "Do work", base_env={})


def test_agy_stream_final_result_only():
    from agenttree.metrics import parse_provider_token_breakdown, extract_provider_final_text
    stream = (
        '{"event":"step_update","step_update":{"text_delta":"draft"}}\n'
        '{"event":"result","result":{"status":"SUCCESS","response":"done",'
        '"usage":{"input_tokens":132,"output_tokens":17,"cache_read_tokens":40}}}\n'
    )
    assert extract_provider_final_text(stream) == "done"
    assert parse_provider_token_breakdown(stream) == (132, 17, 40)


def test_nested_codex_does_not_inherit_neon_override(tmp_path):
    parent = AgyCliAdapter().prepare(
        _node(), tmp_path, "review", base_env={"ATREE_MODEL_OVERRIDE": "gemini-4-neon"},
        require_binary=False,
    )
    worker = _node().model_copy(update={"model": ModelKind.CODEX})
    cmd = CodexAdapter().prepare(worker, tmp_path, "run", base_env=parent.env, require_binary=False)
    assert "-m" not in cmd.cmd
    assert "--dangerously-skip-permissions" not in parent.cmd


def test_agy_rejects_empty_or_interrupted_stream():
    from agenttree.metrics import agy_result_error
    assert agy_result_error('{"event":"init"}')
    assert agy_result_error('{"event":"result","result":{"status":"SUCCESS","response":""}}')
    assert agy_result_error('{"event":"result","result":{"status":"ERROR","error":"429"}}') == "429"
    assert agy_result_error('{"event":"result","result":{"status":"SUCCESS","response":"OK"}}') is None
