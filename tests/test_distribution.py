import os
import shutil
import subprocess
import sys
from email.parser import BytesParser
from pathlib import Path
from tempfile import TemporaryDirectory
from zipfile import ZipFile

from packaging.requirements import Requirement


def test_wheel_excludes_web_gui_and_retains_runtime_dependencies() -> None:
    root = Path(__file__).resolve().parents[1]
    # pytest's configured basetemp is inside the checkout.
    with TemporaryDirectory() as temp:
        project = Path(temp)
        for name in ("pyproject.toml", "README.md", "LICENSE"):
            shutil.copyfile(root / name, project / name)
        shutil.copytree(
            root / "src",
            project / "src",
            ignore=shutil.ignore_patterns("*.egg-info", "__pycache__", "*.pyc"),
        )
        subprocess.run(
            [
                sys.executable,
                "-I",
                "-c",
                "from setuptools.build_meta import build_wheel; build_wheel('dist')",
            ],
            cwd=project,
            env={**os.environ, "HOME": temp, "USERPROFILE": temp, "PIP_NO_INDEX": "1"},
            check=True,
        )

        wheel, = (project / "dist").glob("*.whl")
        with ZipFile(wheel) as archive:
            names = archive.namelist()
            assert "baton/registry.json" in names
            assert "baton/skills/baton-root/SKILL.md" in names
            assert not any(name.startswith("baton/server/") for name in names)
            metadata, = (n for n in names if n.endswith(".dist-info/METADATA"))
            headers = BytesParser().parsebytes(archive.read(metadata))

    requirements = map(Requirement, headers.get_all("Requires-Dist", []))
    runtime = {req.name.lower() for req in requirements if req.marker is None}
    assert {"httpx", "pydantic", "pyyaml"} <= runtime
    assert {"fastapi", "uvicorn", "wsproto"}.isdisjoint(runtime)
