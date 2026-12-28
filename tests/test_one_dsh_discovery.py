"""Regression: DSH NEXT is a single CLI and must not invent a second executable."""

from pathlib import Path

import pytest

from baton import discovery
from baton.discovery import discover_local_ecosystem


def _isolate_discovery(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # Isolate discovery from machine-wide installations on other drives.
    is_file = Path.is_file
    monkeypatch.setattr(Path, "is_file", lambda p: p.is_relative_to(tmp_path) and is_file(p))
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setattr(discovery.Path, "home", classmethod(lambda cls: home))
    monkeypatch.setenv("PATH", str(tmp_path / "empty-path"))
    monkeypatch.setenv("APPDATA", str(tmp_path / "appdata"))
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "localappdata"))
    monkeypatch.setenv("BATON_DSH_PROFILE_DIR", str(tmp_path / "profiles"))


def test_single_dsh_cli_does_not_invent_second_executable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _isolate_discovery(tmp_path, monkeypatch)
    extra = tmp_path / "extra"
    extra.mkdir()
    (extra / "dsh.cmd").write_text("@echo off\n", encoding="utf-8")

    result = discover_local_ecosystem(
        extra_search_dirs=[extra],
        check_registry=False,
    )

    cli_by_name = {item["name"]: item for item in result["cli_providers"]}
    dsh_entries = [
        item
        for item in result["cli_providers"]
        if item["name"] in ("dsh", "dsh_pro")
        or (item["executable"] and "dsh" in Path(item["executable"]).name.casefold())
    ]
    assert set(cli_by_name).isdisjoint({"dsh_pro"})
    assert len(dsh_entries) == 1
    assert dsh_entries[0]["name"] == "dsh"
    assert dsh_entries[0]["installed"] is True
    assert Path(dsh_entries[0]["executable"]) == extra / "dsh.cmd"
    assert "dsh_pro" not in cli_by_name

    desktop_names = {item["name"] for item in result["desktop_harnesses"]}
    assert "dsh_next" not in desktop_names
    assert (tmp_path / "profiles" / "account.yml").is_file()


def test_single_known_dsh_installation_is_cli_only(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _isolate_discovery(tmp_path, monkeypatch)
    localappdata = tmp_path / "localappdata"
    install_dir = localappdata / "Programs" / "DSH NEXT"
    install_dir.mkdir(parents=True)
    binary = install_dir / "DSH NEXT.exe"
    binary.write_text("", encoding="utf-8")

    result = discover_local_ecosystem(check_registry=False)

    installed = [
        item for item in result["cli_providers"] if item["installed"]
    ]
    dsh_installed = [item for item in installed if item["name"] in ("dsh", "dsh_pro")]
    assert [item["name"] for item in dsh_installed] == ["dsh"]
    assert Path(dsh_installed[0]["executable"]) == binary

    shared = [
        item for item in result["cli_providers"] if item["executable"] == str(binary)
    ]
    assert len(shared) == 1
    assert "dsh_pro" not in {item["name"] for item in result["cli_providers"]}
    assert "dsh_next" not in {
        item["name"] for item in result["desktop_harnesses"]
    }
