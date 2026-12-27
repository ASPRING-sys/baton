"""Tests for CLI spawn node-id validation and spawn help."""

from __future__ import annotations

from pathlib import Path

import pytest

from baton.cli import main as cli_main


def _spawn_args(repo: Path, node_id: str) -> list[str]:
    return [
        "spawn",
        "--repo",
        str(repo),
        "--node-id",
        node_id,
        "--model",
        "mock",
        "--title",
        "Test node",
        "--goal",
        "Test goal",
        "--prompt",
        "{}",
    ]


@pytest.mark.parametrize("node_id", ["root", "bad id", "foo"])
def test_spawn_rejects_invalid_node_id_without_side_effects(
    node_id: str,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    with pytest.raises(SystemExit) as exc_info:
        cli_main(_spawn_args(tmp_path, node_id))

    assert exc_info.value.code == 2
    err = capsys.readouterr().err
    assert "n-foo" in err
    assert "Traceback" not in err
    assert not (tmp_path / ".baton").exists()
    assert not list(tmp_path.iterdir())


def test_spawn_help_shows_node_id_format(
    capsys: pytest.CaptureFixture[str],
) -> None:
    with pytest.raises(SystemExit) as exc_info:
        cli_main(["spawn", "--help"])

    assert exc_info.value.code == 0
    out = capsys.readouterr().out
    assert "--node-id" in out
    assert "n-foo" in out
