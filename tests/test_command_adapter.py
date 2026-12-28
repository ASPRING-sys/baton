"""Unit tests for the generic trusted local CLI CommandAdapter."""

from __future__ import annotations

import shutil
from pathlib import Path

import pytest

from baton.models import (
    AgentNode,
    EffortLevel,
    ModelKind,
    NodeContract,
    NodeRole,
    WriteMode,
)
from baton.supervisor.adapters import AdapterConfigError
from baton.supervisor.command_adapter import CommandAdapter


def _make_node(
    *,
    write_mode: WriteMode = WriteMode.WORKTREE_WRITE,
    effort: EffortLevel | None = EffortLevel.HIGH,
    role: NodeRole = NodeRole.LEAF,
) -> AgentNode:
    return AgentNode(
        node_id="n-cli",
        run_id="run-20261228-4033d3",
        parent_id="root",
        depth=1,
        role=role,
        model=ModelKind.MOCK,
        effort=effort,
        contract=NodeContract(
            title="CLI worker",
            goal="Run generic CLI task",
            write_mode=write_mode,
        ),
    )


def _make_fake_exe(tmp_path: Path, name: str = "fake-cli.exe") -> Path:
    exe = tmp_path / name
    exe.write_text("", encoding="utf-8")
    return exe


def test_stdin_mode_default_verbatim_prompt_and_placeholders(tmp_path: Path) -> None:
    exe = _make_fake_exe(tmp_path)
    worktree = tmp_path / "work"
    worktree.mkdir()
    node = _make_node(write_mode=WriteMode.WORKTREE_WRITE, effort=EffortLevel.HIGH)

    adapter = CommandAdapter(
        command=[
            str(exe),
            "--model",
            "{model}",
            "--effort={effort}",
            "--cwd",
            "{workspace}",
            "--mode",
            "{write_mode}",
        ],
        model_id="custom-model-v1",
    )
    prompt = "Literal prompt with {model} {workspace} $(rm -rf /) ; | && %PATH% `id`"
    inv = adapter.prepare(node, worktree, prompt, base_env={})

    assert inv.cmd == [
        str(exe),
        "--model",
        "custom-model-v1",
        "--effort=high",
        "--cwd",
        str(worktree.resolve()),
        "--mode",
        "worktree-write",
    ]
    assert inv.stdin_text == prompt
    assert inv.suppress_stderr is False


def test_argv_mode_standalone_prompt_literal_and_no_second_expansion(
    tmp_path: Path,
) -> None:
    exe = _make_fake_exe(tmp_path)
    worktree = tmp_path / "work"
    worktree.mkdir()
    node = _make_node(effort=EffortLevel.LOW)

    adapter = CommandAdapter(
        command=[str(exe), "exec", "--model", "{model}", "--prompt", "{prompt}", "--effort", "{effort}"],
        model_id="m-{effort}-{prompt}",
        stdin_mode=False,
    )
    injected_prompt = "--evil-flag {model} {workspace} $(whoami) ; rm -rf / %COMSPEC%"
    inv = adapter.prepare(node, worktree, injected_prompt, base_env={})

    assert inv.stdin_text is None
    assert inv.cmd == [
        str(exe),
        "exec",
        "--model",
        "m-{effort}-{prompt}",
        "--prompt",
        injected_prompt,
        "--effort",
        "low",
    ]


def test_argv_mode_appends_prompt_as_single_arg_when_placeholder_omitted(
    tmp_path: Path,
) -> None:
    exe = _make_fake_exe(tmp_path)
    worktree = tmp_path / "work"
    worktree.mkdir()
    node = _make_node(effort=None)

    adapter = CommandAdapter(
        command=[str(exe), "--effort", "{effort}"],
        model_id="m1",
        stdin_mode=False,
    )
    prompt = "multi word prompt with {model} && $(echo pwned)"
    inv = adapter.prepare(node, worktree, prompt, base_env={})

    assert inv.stdin_text is None
    assert inv.cmd == [str(exe), "--effort", "medium", prompt]


def test_path_resolution_via_which_and_no_env_expansion(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    resolved = _make_fake_exe(tmp_path, "trusted-cli")
    worktree = tmp_path / "work"
    worktree.mkdir()
    node = _make_node()

    monkeypatch.setattr(shutil, "which", lambda name: str(resolved) if name == "trusted-cli" else None)
    adapter = CommandAdapter(command=["trusted-cli", "--flag"], model_id="m1")
    inv = adapter.prepare(node, worktree, "hello", base_env={})
    assert inv.cmd == [str(resolved), "--flag"]

    # Env-like syntax is never expanded to a real binary
    monkeypatch.setenv("FAKE_BIN", str(resolved))
    env_adapter = CommandAdapter(command=["%FAKE_BIN%"], model_id="m1")
    with pytest.raises(AdapterConfigError):
        env_adapter.prepare(node, worktree, "hello", base_env={})


def test_environment_isolation_and_baton_metadata_protection(tmp_path: Path) -> None:
    exe = _make_fake_exe(tmp_path)
    repo_root = tmp_path / "repo"
    worktree = repo_root / ".baton" / "worktrees" / "run-20261228-4033d3" / "n-cli" / "work"
    worktree.mkdir(parents=True)
    node = _make_node(write_mode=WriteMode.READ_ONLY)

    base_env = {
        "EXISTING_VAR": "keep",
        "BATON_MODEL_OVERRIDE": "should-be-stripped",
    }
    static_env = {
        "API_TOKEN": "super-secret-value",
        "BATON_RUN_ID": "spoofed-run",
        "BATON_NODE_ID": "spoofed-node",
        "BATON_WRITE_MODE": "worktree-write",
        "BATON_REPO_ROOT": "/spoofed/root",
        "baton_custom": "spoofed-lower",
    }
    adapter = CommandAdapter(
        command=[str(exe), "--mode", "{write_mode}"],
        model_id="m1",
        env=static_env,
    )
    inv = adapter.prepare(node, worktree, "audit", base_env=base_env)

    # Caller base_env is never mutated
    assert "API_TOKEN" not in base_env
    assert base_env["BATON_MODEL_OVERRIDE"] == "should-be-stripped"

    # Static non-BATON env applied; BATON_* metadata untouched/authoritative
    assert inv.env["EXISTING_VAR"] == "keep"
    assert inv.env["API_TOKEN"] == "super-secret-value"
    assert inv.env["BATON_RUN_ID"] == "run-20261228-4033d3"
    assert inv.env["BATON_NODE_ID"] == "n-cli"
    assert inv.env["BATON_WRITE_MODE"] == "read-only"
    assert inv.env["BATON_REPO_ROOT"] == str(repo_root.resolve())
    assert "BATON_MODEL_OVERRIDE" not in inv.env
    assert "baton_custom" not in inv.env

    # Secrets are never exposed in repr
    assert "super-secret-value" not in repr(adapter)


def test_read_only_contract(tmp_path: Path) -> None:
    exe = _make_fake_exe(tmp_path)
    worktree = tmp_path / "work"
    worktree.mkdir()
    node = _make_node(write_mode=WriteMode.READ_ONLY)

    adapter = CommandAdapter(
        command=[str(exe), "--write-mode", "{write_mode}"],
        model_id="m1",
        env={"BATON_WRITE_MODE": "worktree-write"},
    )
    inv = adapter.prepare(node, worktree, "inspect only", base_env={})

    assert inv.cmd == [str(exe), "--write-mode", "read-only"]
    assert inv.env["BATON_WRITE_MODE"] == "read-only"
    assert list(worktree.iterdir()) == []


@pytest.mark.parametrize(
    "kwargs",
    [
        {"command": [], "model_id": "m1"},
        {"command": "echo hi", "model_id": "m1"},  # type: ignore[dict-item]
        {"command": [""], "model_id": "m1"},
        {"command": ["   "], "model_id": "m1"},
        {"command": ["./relative-cli"], "model_id": "m1"},
        {"command": ["sub/cli"], "model_id": "m1"},
        {"command": ["sub\\cli"], "model_id": "m1"},
        {"command": ["{model}"], "model_id": "m1"},
        {"command": ["cli\x00evil"], "model_id": "m1"},
        {"command": ["cli", "arg\x00bad"], "model_id": "m1"},
        {"command": ["cli", "{unknown}"], "model_id": "m1"},
        {"command": ["cli", "{model!r}"], "model_id": "m1"},
        {"command": ["cli", "{model"], "model_id": "m1"},
        {"command": ["cli", "model}"], "model_id": "m1"},
        {"command": ["cli", "{{model}}"], "model_id": "m1"},
        {"command": ["cli", "{prompt}"], "model_id": "m1", "stdin_mode": True},
        {"command": ["cli", "--p={prompt}"], "model_id": "m1", "stdin_mode": False},
        {"command": ["cli", "{prompt}", "{prompt}"], "model_id": "m1", "stdin_mode": False},
        {"command": ["cli"], "model_id": ""},
        {"command": ["cli"], "model_id": "m\x001"},
        {"command": ["cli"], "model_id": "m1", "stdin_mode": "yes"},  # type: ignore[dict-item]
        {"command": ["cli"], "model_id": "m1", "env": {"BAD=KEY": "1"}},
        {"command": ["cli"], "model_id": "m1", "env": {"OK": "bad\x00secret"}},
    ],
)
def test_invalid_inputs_raise_adapter_config_error(kwargs: dict[str, object]) -> None:
    with pytest.raises(AdapterConfigError) as exc_info:
        CommandAdapter(**kwargs)  # type: ignore[arg-type]
    assert "bad\x00secret" not in str(exc_info.value)


def test_invalid_runtime_prompt_nul_and_missing_binary(tmp_path: Path) -> None:
    exe = _make_fake_exe(tmp_path)
    worktree = tmp_path / "work"
    worktree.mkdir()
    node = _make_node()

    adapter = CommandAdapter(command=[str(exe)], model_id="m1")
    with pytest.raises(AdapterConfigError):
        adapter.prepare(node, worktree, "bad\x00prompt", base_env={})

    missing = tmp_path / "does-not-exist"
    missing_adapter = CommandAdapter(command=[str(missing)], model_id="m1")
    with pytest.raises(AdapterConfigError):
        missing_adapter.prepare(node, worktree, "ok", base_env={}, require_binary=True)

    inv = missing_adapter.prepare(node, worktree, "ok", base_env={}, require_binary=False)
    assert inv.cmd == [str(missing)]
