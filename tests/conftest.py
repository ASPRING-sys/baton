"""Global pytest safeguards for Baton tests."""

from __future__ import annotations

from pathlib import Path

import pytest


@pytest.fixture(autouse=True)
def _isolate_global_pool_state(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Prevent unit/integration tests from mutating the user's real ~/.baton/pool_state.json."""
    monkeypatch.setenv("BATON_POOL_STATE_PATH", str(tmp_path / "test_pool_state.json"))
    monkeypatch.setenv("BATON_DISABLE_LIVE_PROBE", "1")
    monkeypatch.setenv("BATON_SKILL_AUTO_SYNC", "0")
    monkeypatch.delenv("CODEX_THREAD_ID", raising=False)
