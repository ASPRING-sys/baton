"""Skill updates must not touch permissions, settings, or user-authored skills."""
import json
from pathlib import Path

import pytest

from baton import cli, setup_installer as skills


def _write(root: Path, name: str, text: str) -> Path:
    path = root / name / "SKILL.md"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf8")
    return path


def test_auto_migrates_known_legacy_only_after_install(tmp_path, monkeypatch):
    root = tmp_path / ".agents" / "skills"
    legacy = _write(root, "agent-tree-root", "original")
    monkeypatch.setattr(skills, "_LEGACY", {skills._digest("original")})
    (tmp_path / ".codex").mkdir()
    result = skills.sync_root_skills(home=tmp_path)
    assert not legacy.exists()
    assert Path(result["backups"][0]).read_text() == "original"
    entry = root / "baton-root" / "SKILL.md"
    assert result["updated"] == [str(entry)]
    assert not (tmp_path / ".codex/skills").exists()
    body = entry.read_text(encoding="utf8")
    for phrase in ("--push --release", "atree_finalize", "--resume-delivery", "无需重复确认"):
        assert phrase in body
    stamp = entry.stat().st_mtime_ns
    assert not skills.sync_root_skills(home=tmp_path)["updated"]
    assert entry.stat().st_mtime_ns == stamp


def test_install_failure_keeps_previous_entry(tmp_path, monkeypatch):
    legacy = _write(tmp_path / ".agents/skills", "agent-tree-root", "original")
    monkeypatch.setattr(skills, "_LEGACY", {skills._digest("original")})

    def denied(*args):
        raise PermissionError("no write")

    monkeypatch.setattr(skills, "_atomic_write_text", denied)
    assert skills.sync_root_skills(home=tmp_path)["errors"]
    assert legacy.read_text() == "original"


@pytest.mark.parametrize("name", ["agent-tree-root", "baton-root"])
def test_custom_entries_survive_setup_and_refresh(tmp_path, name):
    root = tmp_path / ".codex/skills"
    path = _write(root, name, skills._render() + "local policy")
    old = path.read_bytes()
    for install in (False, True):
        assert str(path) in skills.sync_root_skills(home=tmp_path, install=install)["skipped"]
        assert old == path.read_bytes()
        assert list(root.glob("*/SKILL.md")) == [path]


def test_older_cli_does_not_downgrade(tmp_path, monkeypatch):
    root = tmp_path / ".agents/skills"
    with monkeypatch.context() as patch:
        patch.setattr(skills, "__version__", "99.2.3")
        path = _write(root, "baton-root", skills._render())
    assert skills.sync_root_skills(home=tmp_path)["skipped"] == [str(path)]


def test_custom_dir_cli_refresh_without_config_or_mcp_changes(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    conf = tmp_path / ".baton/config.yaml"
    monkeypatch.setenv("BATON_CONFIG_PATH", str(conf))
    root = tmp_path / "custom skills"
    cmd = ["setup", "--skills-only", "--json", "--skill-dir", str(root)]
    assert cli.main(cmd) == 0
    path = Path(json.loads(capsys.readouterr().out)["installed"][0])
    before = path.read_bytes()
    monkeypatch.setattr(skills, "PACKAGED_ROOT_SKILL_MD", skills.PACKAGED_ROOT_SKILL_MD + "\nnew instructions")
    cli.main(["session", "--repo", str(tmp_path), "--json"])
    assert path.read_bytes() == before
    monkeypatch.delenv("BATON_SKILL_AUTO_SYNC")
    cli.main(["session", "--repo", str(tmp_path), "--json"])
    assert "new instructions" in path.read_text(encoding="utf8")
    assert not conf.exists()
    assert not (tmp_path / ".agents").exists()


def test_discover_includes_ide_cli_shared_path(tmp_path):
    for name in (".agents", ".codex", ".claude", ".gemini"):
        (tmp_path / name).mkdir()
    paths = skills.discover_harness_skill_roots(tmp_path)
    assert len(paths) == 4
    assert tmp_path / ".gemini/config/skills" in paths
