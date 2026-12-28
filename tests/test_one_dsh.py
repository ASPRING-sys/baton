"""Focused unit tests for unified DshAdapter and thin DshProAdapter compatibility shim."""

from __future__ import annotations

from pathlib import Path

import pytest

from baton.models import AgentNode, EffortLevel, ModelKind, NodeContract, NodeRole, WriteMode
from baton.supervisor.adapters import (
    AdapterConfigError,
    DEFAULT_DSH_PRO_MODEL,
    DshAdapter,
    DshProAdapter,
)


def _make_node(
    *,
    model: ModelKind = ModelKind.DSH,
    effort: EffortLevel | None = None,
    write_mode: WriteMode = WriteMode.READ_ONLY,
    role: NodeRole = NodeRole.LEAF,
    node_id: str = "n-dsh1",
    run_id: str = "run-20261228-abc123",
) -> AgentNode:
    return AgentNode(
        node_id=node_id,
        run_id=run_id,
        parent_id="root",
        depth=1,
        role=role,
        model=model,
        effort=effort,
        contract=NodeContract(
            title="DSH unit test",
            goal="Verify unified DSH adapter behavior",
            write_mode=write_mode,
        ),
    )


def _make_fake_dsh(tmp_path: Path) -> tuple[Path, Path]:
    exe = tmp_path / "dsh.exe"
    cli = tmp_path / "bin.js"
    exe.write_text("fake", encoding="utf-8")
    cli.write_text("fake", encoding="utf-8")
    return exe, cli


def _write_account_patches(skills_dir: Path) -> None:
    skills_dir.mkdir(parents=True, exist_ok=True)
    for fname, effort in (
        ("account-low.yml", "low"),
        ("account.yml", "high"),
        ("account-max.yml", "max"),
    ):
        (skills_dir / fname).write_text(
            f"- id: agent-default-model\n  config:\n    reasoningEffort: {effort}\n",
            encoding="utf-8",
        )


def test_single_prepare_implementation() -> None:
    assert issubclass(DshProAdapter, DshAdapter)
    assert DshProAdapter.prepare is DshAdapter.prepare
    assert "prepare" not in DshProAdapter.__dict__


def test_dsh_default_account_patch_and_permissions(tmp_path: Path) -> None:
    exe, cli = _make_fake_dsh(tmp_path)
    skills = tmp_path / "skills"
    _write_account_patches(skills)
    worktree = tmp_path / "wt"
    worktree.mkdir()

    adapter = DshAdapter(dsh_exe=exe, dsh_cli_js=cli, skills_dir=skills)

    ro_inv = adapter.prepare(
        _make_node(effort=None, write_mode=WriteMode.READ_ONLY),
        worktree,
        "hello",
        base_env={},
    )
    patch_idx = ro_inv.cmd.index("--patch") + 1
    assert Path(ro_inv.cmd[patch_idx]) == skills / "account-low.yml"
    assert ro_inv.cmd[ro_inv.cmd.index("--permission-mode") + 1] == "read-only"
    assert ro_inv.cmd[ro_inv.cmd.index("--approval-policy") + 1] == "never"
    assert ro_inv.cmd[ro_inv.cmd.index("--profile") + 1] == "headless"
    assert "--json" in ro_inv.cmd
    assert ro_inv.cmd[-1] == "-"
    assert ro_inv.env["ELECTRON_RUN_AS_NODE"] == "1"
    assert "BATON_DSH_PRO_MODEL" not in ro_inv.env
    assert ro_inv.suppress_stderr is True
    assert ro_inv.stdin_text == "hello"

    rw_inv = adapter.prepare(
        _make_node(effort=EffortLevel.MAX, write_mode=WriteMode.WORKTREE_WRITE, role=NodeRole.MANAGER),
        worktree,
        "edit",
        base_env={"BATON_REPO_ROOT": str(tmp_path)},
    )
    assert Path(rw_inv.cmd[rw_inv.cmd.index("--patch") + 1]) == skills / "account-max.yml"
    assert rw_inv.cmd[rw_inv.cmd.index("--permission-mode") + 1] == "workspace-write"
    assert rw_inv.cmd[rw_inv.cmd.index("--add-dir") + 1] == str(tmp_path)


def test_dsh_explicit_v4_pro_uses_legacy_filename_and_isolated_overlay(tmp_path: Path) -> None:
    exe, cli = _make_fake_dsh(tmp_path)
    worktree = tmp_path / "repo" / ".baton" / "worktrees" / "run-20261228-abc123" / "n-dsh1" / "work"
    worktree.mkdir(parents=True)

    adapter = DshAdapter(dsh_exe=exe, dsh_cli_js=cli, model_id=DEFAULT_DSH_PRO_MODEL)
    inv = adapter.prepare(
        _make_node(effort=EffortLevel.HIGH, write_mode=WriteMode.WORKTREE_WRITE),
        worktree,
        "plan",
        base_env={},
    )
    patch_path = Path(inv.cmd[inv.cmd.index("--patch") + 1])
    expected_dir = tmp_path / "repo" / ".baton" / "overlays" / "run-20261228-abc123" / "n-dsh1"
    assert patch_path == expected_dir / "dsh-pro-high.yml"
    assert worktree not in patch_path.parents
    text = patch_path.read_text(encoding="utf-8")
    assert f"    model: {DEFAULT_DSH_PRO_MODEL}\n" in text
    assert "    reasoningEffort: high\n" in text
    assert inv.env["BATON_DSH_PRO_MODEL"] == DEFAULT_DSH_PRO_MODEL
    assert inv.cmd[inv.cmd.index("--permission-mode") + 1] == "workspace-write"


def test_dsh_other_explicit_model_same_harness(tmp_path: Path) -> None:
    exe, cli = _make_fake_dsh(tmp_path)
    overlay_dir = tmp_path / "overlays"
    worktree = tmp_path / "wt"
    worktree.mkdir()

    adapter = DshAdapter(
        dsh_exe=exe,
        dsh_cli_js=cli,
        model_id="deepseek-reasoner",
        overlay_dir=overlay_dir,
    )
    inv = adapter.prepare(
        _make_node(effort=EffortLevel.MAX, write_mode=WriteMode.READ_ONLY),
        worktree,
        "analyze",
        base_env={},
    )
    patch_path = Path(inv.cmd[inv.cmd.index("--patch") + 1])
    assert patch_path == overlay_dir / "dsh-deepseek-reasoner-max.yml"
    text = patch_path.read_text(encoding="utf-8")
    assert "    model: deepseek-reasoner\n" in text
    assert "    reasoningEffort: max\n" in text
    assert "BATON_DSH_PRO_MODEL" not in inv.env
    assert inv.cmd[inv.cmd.index("--permission-mode") + 1] == "read-only"
    assert inv.cmd[inv.cmd.index("--approval-policy") + 1] == "never"


def test_dsh_pro_adapter_legacy_shim_defaults_and_env(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    exe, cli = _make_fake_dsh(tmp_path)
    overlay_dir = tmp_path / "pro-overlays"
    worktree = tmp_path / "wt"
    worktree.mkdir()

    monkeypatch.setenv("BATON_DSH_PRO_MODEL", "deepseek-v4-pro-exp")
    adapter = DshProAdapter(dsh_exe=exe, dsh_cli_js=cli, overlay_dir=overlay_dir)
    assert adapter.name == "dsh_pro"
    assert adapter.model_id == "deepseek-v4-pro-exp"

    inv = adapter.prepare(
        _make_node(model=ModelKind.DSH_PRO, effort=None, write_mode=WriteMode.READ_ONLY),
        worktree,
        "review",
        base_env={},
    )
    patch_path = Path(inv.cmd[inv.cmd.index("--patch") + 1])
    assert patch_path == overlay_dir / "dsh-pro-high.yml"
    text = patch_path.read_text(encoding="utf-8")
    assert "    model: deepseek-v4-pro-exp\n" in text
    assert "    reasoningEffort: high\n" in text
    assert inv.env["BATON_DSH_PRO_MODEL"] == "deepseek-v4-pro-exp"
    assert inv.env["ELECTRON_RUN_AS_NODE"] == "1"


@pytest.mark.parametrize(
    "bad_model",
    [
        "",
        "   ",
        "deepseek-v4-pro\n",
        "deepseek-v4-pro\n    disabled: true",
        "deepseek: injected",
        "deepseek # comment",
        "\"deepseek-v4-pro\"",
        "../evil",
        "deepseek..v4",
        "a/b",
        "-leading-dash",
        ".leading-dot",
        "{provider: evil}",
        "a" * 129,
    ],
)
def test_dsh_model_id_rejects_yaml_injection_and_invalid_values(
    tmp_path: Path, bad_model: str
) -> None:
    exe, cli = _make_fake_dsh(tmp_path)
    with pytest.raises(AdapterConfigError):
        DshAdapter(dsh_exe=exe, dsh_cli_js=cli, model_id=bad_model)
    with pytest.raises(AdapterConfigError):
        DshProAdapter(dsh_exe=exe, dsh_cli_js=cli, model_id=bad_model)


def test_dsh_revalidates_mutated_model_id_before_writing_overlay(tmp_path: Path) -> None:
    exe, cli = _make_fake_dsh(tmp_path)
    overlay_dir = tmp_path / "overlays"
    worktree = tmp_path / "wt"
    worktree.mkdir()

    adapter = DshAdapter(
        dsh_exe=exe,
        dsh_cli_js=cli,
        model_id="deepseek-v4-pro",
        overlay_dir=overlay_dir,
    )
    adapter.model_id = "deepseek-v4-pro\n    injected: true"
    with pytest.raises(AdapterConfigError):
        adapter.prepare(_make_node(effort=EffortLevel.HIGH), worktree, "x", base_env={})
    assert not overlay_dir.exists()
