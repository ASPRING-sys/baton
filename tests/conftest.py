"""Global pytest safeguards for AgentTree tests."""

from __future__ import annotations

from pathlib import Path

import pytest


@pytest.fixture(autouse=True)
def _isolate_global_pool_state(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Prevent unit/integration tests from mutating the user's real ~/.agenttree/pool_state.json."""
    monkeypatch.setenv("ATREE_POOL_STATE_PATH", str(tmp_path / "test_pool_state.json"))
    monkeypatch.setenv("ATREE_DISABLE_LIVE_PROBE", "1")
