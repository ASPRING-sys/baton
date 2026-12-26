"""Tests for Qwen/Kimi/Gemini CLI adapters and provider error classification."""

from __future__ import annotations

from pathlib import Path

import pytest

from agenttree.config import GlobalConfig, detect_local_adapters
from agenttree.models import (
    AgentNode,
    EffortLevel,
    ModelKind,
    NodeContract,
    NodeRole,
    WriteMode,
)
from agenttree.resilience import classify_provider_error, select_handoff_candidate
from agenttree.supervisor.adapters import (
    GeminiCliAdapter,
    KimiCodeAdapter,
    QwenCodeAdapter,
    get_adapter,
)


def test_classify_provider_error_distinguishes_404_429_network_and_task() -> None:
    assert classify_provider_error(ModelKind.QWEN, 0, "ok", "") == "OK"
    assert (
        classify_provider_error(
            ModelKind.GEMINI,
            1,
            "",
            "HTTP 404: model_not_found for gemini-2.0-pro",
        )
        == "MODEL_DEPRECATED"
    )
    assert (
        classify_provider_error(
            ModelKind.KIMI,
            1,
            "HTTP 429: too many requests",
            "",
        )
        == "QUOTA_COOLDOWN"
    )
    assert (
        classify_provider_error(
            ModelKind.QWEN,
            1,
            "",
            "Error: connection reset by peer (ECONNRESET)",
        )
        == "TRANSIENT_NETWORK"
    )
    assert (
        classify_provider_error(
            ModelKind.QWEN,
            1,
            "Traceback: SyntaxError: invalid syntax",
            "",
        )
        == "TASK_ERROR"
    )


def test_qwen_kimi_gemini_adapters_and_git_prompt_guard(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake_wt = tmp_path / ".agenttree" / "worktrees" / "run-20261226-abc123" / "n-cli" / "work"
    fake_wt.mkdir(parents=True)

    write_node = AgentNode(
        node_id="n-cli",
        run_id="run-20261226-abc123",
        parent_id="root",
        depth=1,
        role=NodeRole.LEAF,
        model=ModelKind.QWEN,
        effort=EffortLevel.HIGH,
        contract=NodeContract(
            title="Multi CLI edit",
            goal="Apply edits",
            write_mode=WriteMode.WORKTREE_WRITE,
        ),
    )
    read_only_node = write_node.model_copy(
        update={
            "contract": NodeContract(
                title="Multi CLI audit",
                goal="Review code",
                write_mode=WriteMode.READ_ONLY,
            )
        }
    )

    qwen = QwenCodeAdapter(qwen_cmd=tmp_path / "qwen")
    kimi = KimiCodeAdapter(kimi_cmd=tmp_path / "kimi")
    gemini = GeminiCliAdapter(gemini_cmd=tmp_path / "gemini")
    assert (qwen.name, kimi.name, gemini.name) == ("qwen", "kimi", "gemini")

    qwen_inv = qwen.prepare(write_node, fake_wt, "Edit it", require_binary=False)
    assert qwen_inv.cmd == [
        str(tmp_path / "qwen"),
        "-p",
        "",
        "--output-format",
        "json",
        "--yolo",
    ]
    assert qwen_inv.stdin_text == "Edit it"
    assert qwen_inv.env["GIT_TERMINAL_PROMPT"] == "0"
    assert qwen_inv.env["GIT_ASKPASS"] == ""

    kimi_inv = kimi.prepare(write_node, fake_wt, "Edit it", require_binary=False)
    assert kimi_inv.cmd == [
        str(tmp_path / "kimi"),
        "--print",
        "--output-format",
        "stream-json",
        "--auto",
    ]
    assert kimi_inv.stdin_text == "Edit it"

    gemini_inv = gemini.prepare(write_node, fake_wt, "Edit it", require_binary=False)
    assert gemini_inv.cmd == [
        str(tmp_path / "gemini"),
        "-p",
        "",
        "--output-format",
        "json",
        "--yolo",
    ]
    assert gemini_inv.env["GIT_TERMINAL_PROMPT"] == "0"
    assert gemini_inv.env["GIT_ASKPASS"] == ""

    ro_inv = gemini.prepare(read_only_node, fake_wt, "Review it", require_binary=False)
    assert "--yolo" not in ro_inv.cmd
    assert ro_inv.stdin_text == "Review it"

    qwen_ro_inv = qwen.prepare(read_only_node, fake_wt, "Review it", require_binary=False)
    assert qwen_ro_inv.cmd == [str(tmp_path / "qwen"), "-p", "", "--output-format", "json"]
    kimi_ro_inv = kimi.prepare(read_only_node, fake_wt, "Review it", require_binary=False)
    assert kimi_ro_inv.cmd == [
        str(tmp_path / "kimi"),
        "--print",
        "--output-format",
        "stream-json",
    ]
    assert "--auto" not in kimi_ro_inv.cmd

    monkeypatch.setenv("ATREE_QWEN_CMD", str(tmp_path / "qwen"))
    monkeypatch.setenv("ATREE_KIMI_CMD", str(tmp_path / "kimi"))
    monkeypatch.setenv("ATREE_GEMINI_CMD", str(tmp_path / "gemini"))
    assert isinstance(get_adapter(ModelKind.QWEN), QwenCodeAdapter)
    assert isinstance(get_adapter(ModelKind.KIMI), KimiCodeAdapter)
    assert isinstance(get_adapter(ModelKind.GEMINI), GeminiCliAdapter)


def test_qwen_kimi_gemini_participate_in_tier_fallback() -> None:
    decision = select_handoff_candidate(
        failed_model=ModelKind.QWEN,
        failed_effort=EffortLevel.HIGH,
        node_role=NodeRole.LEAF,
        write_mode=WriteMode.WORKTREE_WRITE,
        available_models=[ModelKind.QWEN, ModelKind.KIMI, ModelKind.GEMINI],
    )
    assert decision.strategy == "PEER_SWAP"
    assert decision.to_model == ModelKind.KIMI
    assert decision.to_effort == EffortLevel.HIGH
    assert decision.requires_escalation is False

    downgrade = select_handoff_candidate(
        failed_model=ModelKind.GEMINI,
        failed_effort=EffortLevel.HIGH,
        node_role=NodeRole.LEAF,
        write_mode=WriteMode.WORKTREE_WRITE,
        available_models=[ModelKind.GEMINI, ModelKind.KIMI, ModelKind.QWEN],
    )
    assert downgrade.strategy == "DOWNGRADE_FALLBACK"
    assert downgrade.to_model in (ModelKind.KIMI, ModelKind.QWEN)
    assert downgrade.requires_escalation is False

    only_mock = select_handoff_candidate(
        failed_model=ModelKind.QWEN,
        failed_effort=EffortLevel.HIGH,
        node_role=NodeRole.LEAF,
        write_mode=WriteMode.WORKTREE_WRITE,
        available_models=[ModelKind.QWEN],
    )
    assert only_mock.strategy == "EXHAUSTED_NO_CANDIDATE"
    assert only_mock.requires_escalation is True


def test_detect_local_adapters_discovers_qwen_kimi_gemini(tmp_path: Path) -> None:
    fake_qwen = tmp_path / "qwen"
    fake_kimi = tmp_path / "kimi"
    fake_gemini = tmp_path / "gemini"
    for path in (fake_qwen, fake_kimi, fake_gemini):
        path.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")

    missing_codex = tmp_path / "codex-missing.cmd"
    missing_dsh = tmp_path / "dsh-missing.exe"
    missing_skills = tmp_path / "dsh-skill-missing"

    enabled_cfg = GlobalConfig(
        qwen_enabled=True, kimi_enabled=True, gemini_enabled=True
    )
    info_on = detect_local_adapters(
        enabled_cfg,
        codex_cmd=missing_codex,
        dsh_exe=missing_dsh,
        dsh_skills_dir=missing_skills,
        qwen_cmd=fake_qwen,
        kimi_cmd=fake_kimi,
        gemini_cmd=fake_gemini,
    )
    for name in ("qwen", "kimi", "gemini"):
        assert name in info_on["available_models"]
        assert name not in info_on["disabled_by_config"]
    assert info_on["detected"]["qwen_cmd"] == str(fake_qwen)
    assert info_on["detected"]["kimi_cmd"] == str(fake_kimi)
    assert info_on["detected"]["gemini_cmd"] == str(fake_gemini)

    disabled_cfg = GlobalConfig(
        qwen_enabled=False, kimi_enabled=False, gemini_enabled=False
    )
    info_off = detect_local_adapters(
        disabled_cfg,
        codex_cmd=missing_codex,
        dsh_exe=missing_dsh,
        dsh_skills_dir=missing_skills,
        qwen_cmd=fake_qwen,
        kimi_cmd=fake_kimi,
        gemini_cmd=fake_gemini,
    )
    for name in ("qwen", "kimi", "gemini"):
        assert name in info_off["disabled_by_config"]
        assert name not in info_off["available_models"]
