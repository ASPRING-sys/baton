from __future__ import annotations

from pathlib import Path

from agenttree.handshake import (
    clear_active_session,
    ensure_git_exclude,
    load_active_session,
    write_active_session,
)
from agenttree.models import ModelKind, SessionHandshake


def test_handshake_roundtrip_and_git_exclude(tmp_path: Path) -> None:
    git_info = tmp_path / ".git" / "info"
    git_info.mkdir(parents=True)
    exclude_file = git_info / "exclude"
    exclude_file.write_text("# default exclude\n", encoding="utf-8")

    hs = SessionHandshake(
        run_id="run-20261224-deadbe",
        repo_root=str(tmp_path),
        base_branch="main",
        base_commit="abcdef1",
        root_agent=ModelKind.ANTIGRAVITY,
        db_path=str(tmp_path / ".agenttree" / "state.db"),
    )

    written = write_active_session(tmp_path, hs)
    assert written.is_file()

    # Calling ensure_git_exclude twice must remain idempotent
    assert ensure_git_exclude(tmp_path)
    exclude_lines = exclude_file.read_text(encoding="utf-8").splitlines()
    assert exclude_lines.count(".agenttree/") == 1

    loaded = load_active_session(tmp_path)
    assert loaded is not None
    assert loaded.run_id == hs.run_id
    assert loaded.root_agent == ModelKind.ANTIGRAVITY

    assert clear_active_session(tmp_path)
    assert load_active_session(tmp_path) is None
    assert not clear_active_session(tmp_path)
