from __future__ import annotations

from baton.setup_installer import PACKAGED_ROOT_SKILL_MD


def test_generated_root_skill_guidance_for_existing_run_switch() -> None:
    text = PACKAGED_ROOT_SKILL_MD

    assert "root_agent" in text
    assert (
        "baton resume --repo . --run-id <id> --root-agent <actual_cli> "
        "--expect-root <previous_cli>"
    ) in text
    assert "baton tree" in text
    assert "baton report" in text
    assert "agy Gemini" in text
    assert "antigravity" in text
    assert "baton merge --repo . --child <id> --retry-verify" in text
    assert "delegate_repair" in text
    assert "--reason QUOTA_EXHAUSTED" in text
