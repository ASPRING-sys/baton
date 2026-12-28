from __future__ import annotations

from baton.setup_installer import PACKAGED_ROOT_SKILL_MD


def test_generated_root_skill_guidance_for_detached_daemon() -> None:
    text = PACKAGED_ROOT_SKILL_MD

    assert "baton daemon start --repo . --takeover" in text
    assert "CODEX_THREAD_ID" in text
    assert "--no-daemon" in text and "daemon=false" in text
    assert "默认在能可靠绑定时启动" in text
    assert "--turn-id" in text
    assert "--host-pid <actual long-lived host PID>" in text
    assert "--targets antigravity,dsh/deepseek-v4-pro" in text
    assert "baton daemon status --repo ." in text
    assert "baton daemon stop --repo ." in text
    assert "root_agent" in text
    assert "第二个 Root" in text
    assert "takeover" in text
    assert "绝不触发推理调用" in text
    assert "baton resume --repo . --run-id <id> --root-agent <actual_cli> " in text
