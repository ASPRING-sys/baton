from __future__ import annotations

import re
from pathlib import Path

import yaml

REPO_ROOT = Path(__file__).resolve().parents[1]
SKILLS_DRAFT_DIR = REPO_ROOT / "skills-draft"
SKILL_NAME_RE = re.compile(r"^[a-z0-9]+(-[a-z0-9]+)*$")


def _parse_frontmatter(md_path: Path) -> tuple[dict[str, str], str]:
    text = md_path.read_text(encoding="utf-8")
    assert text.startswith("---\n"), f"{md_path} must start with YAML frontmatter"
    _, fm_raw, body = text.split("---\n", 2)
    meta = yaml.safe_load(fm_raw)
    assert isinstance(meta, dict)
    return meta, body


def test_three_role_skills_match_skilldesk_rules() -> None:
    expected = ("baton-root", "baton-manager", "baton-leaf")
    for skill_name in expected:
        base = REPO_ROOT / "src/baton/skills" if skill_name == "baton-root" else SKILLS_DRAFT_DIR
        skill_dir = base / skill_name
        skill_md = skill_dir / "SKILL.md"
        assert skill_md.is_file(), f"Missing skill: {skill_md}"

        meta, body = _parse_frontmatter(skill_md)
        assert meta.get("name") == skill_name
        assert 1 <= len(skill_name) <= 64
        assert SKILL_NAME_RE.match(skill_name)
        assert isinstance(meta.get("description"), str) and meta["description"].strip()

        # Every layer must explicitly prohibit bypassing baton via raw subagent skills
        assert "codex-subagent" in body
        assert "dsh-subagent" in body


def test_role_spawn_permissions_clearly_differentiated() -> None:
    _, manager_body = _parse_frontmatter(SKILLS_DRAFT_DIR / "baton-manager" / "SKILL.md")
    _, leaf_body = _parse_frontmatter(SKILLS_DRAFT_DIR / "baton-leaf" / "SKILL.md")

    assert "baton spawn" in manager_body
    assert "role=MANAGER" in manager_body
    assert "禁止调用 `baton spawn`" in leaf_body
    assert "越级上报 ≠ 越级管理" in leaf_body
