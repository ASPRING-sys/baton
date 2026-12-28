from concurrent.futures import ProcessPoolExecutor
from pathlib import Path
from subprocess import CompletedProcess

import pytest

from baton import pool
from baton.models import ModelKind
from baton.pool import GlobalComputePool


def _fail_many(path: Path) -> None:
    registry = GlobalComputePool(path)
    for _ in range(5):
        registry.record_failure("codex", "429", now=0)


def test_concurrent_failure_counts(tmp_path):
    path = tmp_path / "pool.json"
    with ProcessPoolExecutor(max_workers=2) as workers:
        list(workers.map(_fail_many, [path, path]))
    entry = GlobalComputePool(path).get_status(None, now=0)["codex"]
    assert entry["failure_count"] == 10
    assert entry["cooldown_until"] == 86400


def test_stale_writers_reads_and_reset(tmp_path):
    path = tmp_path / "pool.json"
    first, second = GlobalComputePool(path), GlobalComputePool(path)
    first.record_failure("codex", "429", now=0)
    second.record_failure("claude", "429", now=1)
    assert first.get_status(None, now=2)["cooldown"] == ["claude", "codex"]
    second.reset_model("codex")
    first.record_failure("claude", "429", now=3)
    status = second.get_status(None, now=4)
    assert "codex" not in status["models"]
    assert status["claude"]["failure_count"] == 2
    second.record_success("claude", now=5)
    assert first.get_status(None, now=6)["healthy"] == ["claude"]


def test_backoff_and_recovery(tmp_path):
    registry = GlobalComputePool(tmp_path / "pool.json")
    for delay in (900, 1800, 3600):
        entry = registry.record_failure("codex", "429", now=0)
        assert entry.cooldown_until == delay
    assert entry.state == "UNAVAILABLE"
    registry.record_failure("claude", "model_not_found", now=0)
    assert registry.get_status(None, now=3599)["earliest_reset_at"] == 3600
    status = registry.get_status(None, now=3600)
    assert status["half_open"] == ["codex"]
    assert status["unavailable"] == ["claude"]
    assert status["claude"]["cooldown_until"] is None
    assert registry.get_status(None, now=100000)["unavailable"] == ["claude"]


def test_probe_releases_lock_and_rejects_stale_success(tmp_path):
    path = tmp_path / "pool.json"
    first, second = GlobalComputePool(path), GlobalComputePool(path)
    first.record_failure("codex", "429", now=0)

    def probe(model):
        assert not second._mutex.locked()
        second.record_failure(model, "429", now=2)
        second.record_success("claude", now=3)
        return True, "OK"

    assert not first.probe_model("codex", probe_fn=probe, now=1)[0]
    status = first.get_status(None, now=4)
    assert status["codex"]["failure_count"] == 2
    assert status["healthy"] == ["claude"]


@pytest.mark.parametrize("binary", [None, Path("dsh")])
def test_missing_or_version_only_is_inconclusive(tmp_path, monkeypatch, binary):
    registry = GlobalComputePool(tmp_path / "pool.json")
    monkeypatch.setattr(pool, "_default_probe_executable", lambda model: binary)
    monkeypatch.setattr(pool.subprocess, "run", lambda cmd, **kw: CompletedProcess(
        cmd, 0, "DSH version 2.0", ""
    ))
    registry.record_failure("dsh", "429", now=0)
    assert not registry.probe_model("dsh", now=1)[0]
    entry = registry.get_status(None, now=1)["dsh"]
    assert entry["failure_count"] == 1
    assert entry["cooldown_until"] == 900
    assert entry["state"] == "COOLDOWN"


@pytest.mark.parametrize("code,reply,state,count", [
    (0, "OK", "HEALTHY", 0),
    (0, "", "COOLDOWN", 1),
    (1, "login required", "COOLDOWN", 1),
    (1, "HTTP 429", "COOLDOWN", 2),
])
def test_agy_prompt_health(tmp_path, monkeypatch, code, reply, state, count):
    registry = GlobalComputePool(tmp_path / "pool.json")
    monkeypatch.setattr(pool.shutil, "which", lambda name: "agy" if name == "agy" else None)
    calls = []

    def run(cmd, **kwargs):
        calls.append((cmd, kwargs["input"]))
        return CompletedProcess(cmd, code, reply, "")

    monkeypatch.setattr(pool.subprocess, "run", run)
    registry.record_failure(ModelKind.ANTIGRAVITY, "429", now=0)
    ok, _ = registry.probe_model("agy", now=1)
    cmd, prompt = calls[0]
    assert cmd == [
        "agy",
        "--model", "gemini-4-neon-low",
        "--mode", "plan",
        "-p", "Reply with OK only. Do not use tools.",
    ]
    assert prompt is None
    assert ok == (state == "HEALTHY")
    entry = registry.get_status(None, now=2)["antigravity"]
    assert entry["state"] == state
    assert entry["failure_count"] == count


def test_expired_dsh_is_eligible_but_only_real_success_restores_it(tmp_path):
    registry = GlobalComputePool(tmp_path / "pool.json")
    registry.record_failure("dsh_pro", "429", cooldown_seconds=60, now=0)
    args = dict(failed_model=ModelKind.CODEX, available_models=[ModelKind.DSH_PRO],
                probe_fn=lambda m: (False, "inconclusive: no quota probe"))
    assert registry.select_with_wakeup(**args, now=20).decision.to_model is None
    assert registry.select_with_wakeup(**args, now=90).decision.to_model == ModelKind.DSH_PRO
    assert registry.get_status(None, now=90)["half_open"] == ["dsh/deepseek-v4-pro"]
    registry.record_success("dsh_pro", only_half_open=True, now=91)
    assert registry.get_status(None, now=92)["healthy"] == ["dsh/deepseek-v4-pro"]
    registry.record_failure("dsh_pro", "429", cooldown_seconds=60, now=93)
    registry.record_success("dsh_pro", only_half_open=True, now=94)
    assert registry.get_status(None, now=95)["cooldown"] == ["dsh/deepseek-v4-pro"]
