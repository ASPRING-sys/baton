"""Exercise the same registry through real local processes and persisted state."""
import json
import subprocess
import sys

import pytest

from baton.catalog import list_installed_profiles, resolve_target
from baton.config import GlobalConfig, detect_local_adapters, load_global_config, save_global_config
from baton.daemon_routing import candidate_models
from baton.models import EffortLevel, ModelKind, NodeContract, NodeRole
from baton.pool import GlobalComputePool
from baton.resilience import classify_provider_error, select_handoff_candidate
from baton.supervisor.adapters import AdapterConfigError, DshAdapter, get_adapter
from baton.supervisor.runner import TreeRuntime


@pytest.fixture
def registry(tmp_path, monkeypatch):
    monkeypatch.setenv("BATON_CONFIG_PATH", str(tmp_path / "registry.yaml"))
    worker = tmp_path / "worker.py"
    worker.write_text(
        "import sys, json\n"
        "print(json.dumps([sys.argv[1:], sys.stdin.read()]))\n",
        encoding="utf-8",
    )
    cfg = GlobalConfig(
        profiles={
            "local/small": {
                "command": [sys.executable, str(worker), "{model}", "{effort}", "{write_mode}"],
                "model": "actual-small",
                "tier": 1,
                "quota_patterns": ["daily ceiling"],
                "env": {"PRIVATE": "never-display"},
            },
            "local/paused": {"command": [sys.executable], "enabled": False},
            "other/missing": {"command": ["baton-no-such-binary-789"]},
            "dsh/extra": {"model": "extra-v2"},
        },
        heavy_task_model="local/small",
    )
    save_global_config(cfg)
    return load_global_config()


@pytest.fixture
def repo(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    for cmd in (["init", "-b", "main"], ["-c", "user.name=Test", "-c", "user.email=test@example.org",
                                        "commit", "--allow-empty", "-m", "init"]):
        subprocess.run(["git", *cmd], cwd=repo, check=True)
    return repo


def test_local_dispatch_and_history(tmp_path, registry, monkeypatch, repo):
    kind = resolve_target("local/small")
    rt = TreeRuntime(repo)
    rid = rt.init_run(goal="local", root_agent=kind).run_id
    _, result = rt.spawn_and_run(
        run_id=rid, parent_id="root", node_id="n-local", role=NodeRole.LEAF,
        model=kind, effort=EffortLevel.HIGH, contract=NodeContract(title="test", goal="test"),
        prompt="hello {model} && echo literal", timeout_s=20,
    )
    assert result.exit_code == 0, result.stderr_tail
    argv, prompt = json.loads(result.stdout_tail)
    assert argv == ["actual-small", "high", "worktree-write"]
    assert "hello {model} && echo literal" in prompt
    monkeypatch.setenv("BATON_CONFIG_PATH", str(tmp_path / "empty.yaml"))
    for node in ["root", "n-local"]:
        assert TreeRuntime(repo).store.get_node(rid, node).model == kind
    with pytest.raises(AdapterConfigError):
        get_adapter(kind)


def test_registered_routing_and_quota(tmp_path, registry, monkeypatch):
    from baton import discovery

    monkeypatch.setattr(discovery, "discover_local_ecosystem", lambda **_: {})
    info = detect_local_adapters(registry, dsh_skills_dir=tmp_path)
    assert "local/small" in info["available_models"]
    assert "local/paused" in info["disabled_by_config"]
    assert "other/missing" not in info["available_models"]
    assert info["recommended_routing"]["heavy"]["model"] == "local/small"
    assert "never-display" not in str(registry.public_config())
    kind = ModelKind("local/small")
    assert list_installed_profiles([kind])[0].provider == kind
    assert classify_provider_error(kind, 1, "", "Daily Ceiling") == "QUOTA_COOLDOWN"
    target = select_handoff_candidate(
        failed_model=ModelKind.CODEX, failed_effort=EffortLevel.HIGH, node_role=NodeRole.LEAF,
        available_models=[kind],
    )
    assert target.to_model == kind
    pool = GlobalComputePool()
    pool.record_failure(kind, "429", cooldown_seconds=60)
    assert kind.value in GlobalComputePool().get_status(None)["cooldown"]
    assert detect_local_adapters(registry, dsh_skills_dir=tmp_path)["recommended_routing"]["heavy"]["model"] != kind.value
    assert candidate_models(kind, [ModelKind("local/paused")], snapshot={}, excluded=set(),
                            available={ModelKind("local/paused")}, blocked=set()) == []
    with pytest.raises(AdapterConfigError):
        get_adapter(ModelKind("local/paused"))


def test_native_and_legacy_targets(registry):
    assert resolve_target("dsh_pro") == resolve_target("v4pro") == ModelKind("dsh/deepseek-v4-pro")
    assert resolve_target("dsh").harness == resolve_target("v4pro").harness == "dsh"
    assert resolve_target("dsh/deepseek-v4.1-flash") == ModelKind.DSH
    assert get_adapter(resolve_target("agy/gemini-4-carbon")).model_id == "gemini-4-carbon"
    for name, expected in [("v4pro", "deepseek-v4-pro"), ("dsh/extra", "extra-v2")]:
        adapter = get_adapter(resolve_target(name))
        assert type(adapter) is DshAdapter
        assert adapter.model_id == expected
    with pytest.raises(ValueError):
        resolve_target("uninstalled/new")


@pytest.mark.parametrize("name", ["dsh_pro", "mock/x", "codex/gpt-6.3-astra", "a/../b", "agy/new"])
def test_no_registry_shadowing(name):
    with pytest.raises(ValueError):
        GlobalConfig(profiles={name: {"command": ["custom-cli"]}})


def test_real_commander_and_auto_route(registry, monkeypatch, repo, capsys):
    from baton import cli, discovery

    monkeypatch.setattr(discovery, "discover_local_ecosystem", lambda **_: {})
    for choice in ("auto", "local/small"):
        rc = cli.main(["run", "--repo", str(repo), "--commander", choice, "--effort", "deep",
                       "--json", "test-local-root"])
        out = json.loads(capsys.readouterr().out)
        assert rc == 0, out
        assert out["commander_model"] == "local/small"
        args, prompt = json.loads(out["assistant_message"])
        assert args[:2] == ["actual-small", "high"]
        assert "test-local-root" in prompt


def test_legacy_pool_rates_and_alias(tmp_path, registry):
    from baton.metrics import load_token_rates

    rates = tmp_path / "rates.json"
    rates.write_text('{"dsh_pro":{"input":1,"cached_input":0.2,"output":2}}', encoding="utf8")
    assert set(load_token_rates(rates)) == {"dsh/deepseek-v4-pro"}
    path = tmp_path / "pool.json"
    path.write_text('{"models":{"dsh_pro":{"state":"COOLDOWN","cooldown_until":120}}}', encoding="utf8")
    status = GlobalComputePool(state_path=path).get_status(None, now=45)
    assert status["cooldown"] == ["dsh/deepseek-v4-pro"]


def test_primary_agy_honors_commander_variant(tmp_path, registry):
    from baton.models import AgentNode

    node = AgentNode(node_id="root", run_id="run-20261228-abcdef", depth=0, role=NodeRole.ROOT,
                     model=ModelKind.ANTIGRAVITY, contract=NodeContract(title="test", goal="test"))
    invocation = get_adapter(node.model).prepare(
        node, tmp_path, "test", base_env={"BATON_MODEL_OVERRIDE": "gemini-4-carbon"},
        require_binary=False,
    )
    assert "gemini-4-carbon-high" in invocation.cmd


def test_unknown_and_disabled_owner_cannot_mutate_run(registry, repo):
    rt = TreeRuntime(repo)
    rid = rt.init_run(goal="ownership", root_agent=ModelKind.DSH).run_id
    for name in ("local/paused", "missing/new"):
        with pytest.raises(ValueError, match="disabled"):
            rt.resume_run(rid, new_root_agent=ModelKind(name))
        assert rt.store.get_node(rid, "root").model == ModelKind.DSH


def test_disabled_native_harness_and_legacy_provider(tmp_path, monkeypatch):
    monkeypatch.setenv("BATON_CONFIG_PATH", str(tmp_path / "config.yaml"))
    cfg = GlobalConfig(custom_providers={
        "local_cli": {"command": [sys.executable]},
        "codex/variant": {"model": "variant"},
    }, codex_enabled=False)
    save_global_config(cfg)
    assert resolve_target("local_cli").value == "local_cli/local_cli"
    assert not cfg.is_enabled(resolve_target("codex/variant"))
    with pytest.raises(AdapterConfigError):
        get_adapter(resolve_target("codex/variant"))


def test_one_table_for_code_and_media_without_cross_dispatch(tmp_path):
    cfg = GlobalConfig(
        profiles={"local/small": {"modality": "code", "command": [sys.executable]}},
        media_providers={"local/picture": {"modality": "image", "kind": "cli",
                                            "command": ["image-worker"]}},
    )
    path = save_global_config(cfg, tmp_path / "profiles.yaml")
    saved = path.read_text(encoding="utf8")
    assert "profiles:" in saved and "media_providers:" not in saved
    loaded = load_global_config(path)
    assert set(loaded.profiles) == {"local/small", "local/picture"}
    assert set(loaded.media_providers) == {"local/picture"}
    assert set(loaded.custom_providers) == {"local/small"}
    with pytest.raises(ValueError):
        resolve_target("local/picture", loaded)
    with pytest.raises(ValueError, match="Duplicate registration"):
        GlobalConfig(profiles=loaded.profiles, media_providers=loaded.media_providers)

def test_cli_mcp_share_public_doctor_and_run_report(repo, registry, monkeypatch, capsys):
    from baton import cli, discovery
    from baton.mcp_server import BatonMCPServer

    monkeypatch.setattr(discovery, "discover_local_ecosystem", lambda **_: {})
    rid = TreeRuntime(repo).init_run(goal="compare reports", root_agent=ModelKind.CODEX).run_id
    server = BatonMCPServer(repo)
    capsys.readouterr()
    assert cli.cmd_doctor(repo) == 0
    info = json.loads(capsys.readouterr().out)
    assert server._tool_doctor() == info
    assert info["active_session"] == {"run_id": rid, "root_agent": "codex"}
    assert "never-display" not in json.dumps(info)
    assert {"command", "env"}.isdisjoint(info["global_config"]["profiles"]["local/small"])

    assert cli.main(["report", "--repo", str(repo), "--json"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload.pop("review_nodes") == {}
    assert not payload["ready_to_finalize"]
    assert server._tool_report({"run_id": rid}) == payload
