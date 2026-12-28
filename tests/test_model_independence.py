"""Native upgrades run from user data in a new process with no real inference."""
import json
import os
from pathlib import Path
import subprocess
import sys
import textwrap

import yaml

from baton.registry import DATA


def test_no_model_versions_in_executable_code():
    package = Path(__file__).resolve().parents[1] / "src" / "baton"
    names = set(DATA["media_defaults"].values())
    for key, row in DATA["profiles"].items():
        names.update([key, row["model_name"], key.partition("/")[2]])
        arg = row.get("provider_model_arg")
        if arg and arg != "{model}":
            names.add(arg)
    files = [p for p in package.rglob("*") if p.suffix in {".py", ".html", ".js", ".css"}]
    assert files
    hits = []
    for path in files:
        source = path.read_text(encoding="utf8").casefold()
        for name in names:
            if name.casefold() in source:
                hits.append((path.name, name))
    assert not hits


def test_native_upgrade_from_config_only(tmp_path):
    old = {p["key"]: key for key, p in DATA["profiles"].items()}
    config = {
        "codex_enabled": True,
        "heavy_task_model": old["premium"],
        "heavy_task_model_override": False,
        "profiles": {
            "agy/test-next": {"replaces": old["antigravity"], "model_format": "{model}"},
            "codex/test-code": {"replaces": old["codex"]},
            "dsh/test-deep": {"replaces": old["premium"], "weights": {"high": 7.25},
                              "capabilities": {"high": 2}},
            "dsh/test-lite": {"replaces": old["dsh"]},
        },
    }
    config_path = tmp_path / "user.yaml"
    config_path.write_text(yaml.safe_dump(config), encoding="utf8")
    source = """
    import argparse
    import os
    from pathlib import Path
    import sys
    from unittest.mock import patch
    import yaml
    from baton import daemon, pool
    from baton.catalog import default_profile_for_provider, resolve_target, resolve_profile
    from baton.config import load_global_config, detect_local_adapters, save_global_config
    from baton.metrics import DEFAULT_QUOTA_WEIGHTS
    from baton.models import AgentNode, EffortLevel, ModelKind, NodeRole, NodeContract
    from baton.registry import default_target
    from baton.resilience import CAPABILITY_TIERS
    from baton.supervisor.adapters import get_adapter

    base = Path.cwd()
    cfg = load_global_config()
    before = yaml.safe_load(Path(os.environ['BATON_CONFIG_PATH']).read_text())
    retired = before["profiles"]["dsh/test-deep"]["replaces"]
    assert ModelKind(retired).value == retired
    assert resolve_profile(retired) is None
    assert resolve_target("agy") == ModelKind.ANTIGRAVITY
    deep = resolve_target("dsh/test-deep")
    assert default_target("heavy") == cfg.heavy_task_model == deep.value
    assert DEFAULT_QUOTA_WEIGHTS[deep, EffortLevel.HIGH] == 7.25
    assert CAPABILITY_TIERS[deep, EffortLevel.HIGH] == 2
    assert default_profile_for_provider(ModelKind(default_target("watch"))).profile_id == "agy/test-next"
    parser = argparse.ArgumentParser()
    daemon.add_binding_options(parser)
    targets = parser.parse_args([]).targets.split(",")
    assert deep.value in targets and retired not in targets
    with patch("baton.discovery.discover_local_ecosystem", return_value={}):
        info = detect_local_adapters(cfg, dsh_exe=Path(sys.executable), dsh_skills_dir=base)
    assert deep.value in info["available_models"] and retired not in info["available_models"]
    for alias, expected in [("agy","test-next"), ("codex","test-code"),
                            ("dsh/test-deep","test-deep"), ("dsh","test-lite")]:
        kind = resolve_target(alias)
        node = AgentNode(node_id="root", run_id="run-20261228-ab2345", depth=0, role=NodeRole.ROOT,
                         model=kind, contract=NodeContract(title="t", goal="g"))
        adapter = get_adapter(kind)
        if kind.harness == "dsh":
            adapter.overlay_dir = base
        inv = adapter.prepare(node, base, "test", require_binary=False, base_env={})
        if kind.harness == "dsh":
            rows = yaml.safe_load(Path(inv.cmd[inv.cmd.index("--patch")+1]).read_text())
            assert rows[-1]["config"]["model"] == expected
        else:
            assert expected in inv.cmd, inv.cmd
            with patch.object(pool, "_default_probe_executable", return_value=Path(sys.executable)), \
                 patch.object(pool.subprocess, "run") as run:
                run.return_value.returncode = 0
                run.return_value.stdout = "OK"
                run.return_value.stderr = ""
                pool._default_probe(kind)
                assert expected in run.call_args.args[0], run.call_args
    save_global_config(cfg)
    assert load_global_config().heavy_task_model == deep.value
    """
    package = Path(__file__).resolve().parents[1] / "src"
    env = dict(os.environ, BATON_CONFIG_PATH=str(config_path),
               BATON_POOL_STATE_PATH=str(tmp_path / "pool.json"), PYTHONPATH=str(package))
    env.pop("BATON_DSH_PRO_MODEL", None)
    for _ in range(2):
        subprocess.run([sys.executable, "-B", "-c", textwrap.dedent(source)],
                       cwd=tmp_path, env=env, check=True, timeout=30)
