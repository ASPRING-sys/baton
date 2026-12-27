"""Tests for `baton tree` text display grouping and ordering."""

from __future__ import annotations

import argparse
import json

import pytest

from baton import cli


def _item(node_id, parent_id, depth, *, effort=None, dirty=False):
    return {
        "node_id": node_id,
        "parent_id": parent_id,
        "depth": depth,
        "role": "LEAF" if node_id != "root" else "ROOT",
        "model": "mock",
        "effort": effort,
        "status": "RUNNING",
        "terminating": False,
        "dirty_worktree": dirty,
        "live_process": False,
    }


# A view whose flat order interleaves managers and leaves by depth, so a naive
# depth-driven render would mis-attribute every leaf to the last manager.
STUB_VIEW = {
    "run_id": "run-1",
    "workflow_version": "v1",
    "base_branch": "main",
    "base_commit": "abc",
    "nodes": [
        _item("root", None, 0),
        _item("n-mgr-a", "root", 1),
        _item("n-mgr-b", "root", 1),
        _item("n-direct", "root", 1),
        _item("n-a1", "n-mgr-a", 2),
        _item("n-b1", "n-mgr-b", 2),
        _item("n-a2", "n-mgr-a", 2, effort="high"),
    ],
}


class _StubRuntime:
    def __init__(self, repo):
        self.repo = repo

    def get_tree_view(self, run_id):
        assert run_id == "run-1"
        return STUB_VIEW


def _run_tree(capsys, monkeypatch, *, json_mode):
    monkeypatch.setattr(cli, "TreeRuntime", _StubRuntime)
    monkeypatch.setattr(cli, "_resolve_run_id", lambda repo, run_id: "run-1")
    args = argparse.Namespace(repo=".", run_id=None, json=json_mode)
    rc = cli.cmd_tree(args)
    return rc, capsys.readouterr().out


def test_tree_text_groups_leaves_under_their_manager(capsys, monkeypatch):
    rc, out = _run_tree(capsys, monkeypatch, json_mode=False)
    assert rc == 0

    lines = [ln for ln in out.splitlines() if ln.strip().startswith("- ")]
    ids = [ln.strip().split()[1] for ln in lines]

    # Parent-before-child depth-first, siblings in view order.
    assert ids == [
        "root",
        "n-mgr-a",
        "n-a1",
        "n-a2",
        "n-mgr-b",
        "n-b1",
        "n-direct",
    ]

    def idx(node_id):
        return ids.index(node_id)

    # Each manager's leaves sit between that manager and the next sibling.
    assert idx("n-mgr-a") < idx("n-a1") < idx("n-a2") < idx("n-mgr-b")
    assert idx("n-mgr-b") < idx("n-b1") < idx("n-direct")

    # Indentation matches tree depth, not the flat input order.
    by_id = {node["node_id"]: node for node in STUB_VIEW["nodes"]}
    for node_id in ids:
        node = by_id[node_id]
        line = next(ln for ln in lines if ln.strip().split()[1] == node_id)
        assert line.startswith("  " * node["depth"] + "- ")


def test_tree_json_is_unchanged(capsys, monkeypatch):
    rc, out = _run_tree(capsys, monkeypatch, json_mode=True)
    assert rc == 0
    assert json.loads(out) == STUB_VIEW


def test_tree_display_order_emits_orphans_and_cycles_once():
    items = [
        _item("root", None, 0),
        _item("n-mgr", "root", 1),
        _item("n-leaf", "n-mgr", 2),
        _item("n-orphan", "n-missing", 1),
        # Cyclic pair: neither can reach the root, still must be emitted.
        _item("n-cycle-a", "n-cycle-b", 3),
        _item("n-cycle-b", "n-cycle-a", 3),
    ]
    ordered = cli._tree_display_order(items)
    ids = [item["node_id"] for item, _depth in ordered]

    # No drops, no duplicates, no infinite loop.
    assert sorted(ids) == sorted(item["node_id"] for item in items)
    assert len(ids) == len(set(ids))

    # Root subtree is parent-before-child; orphans/cycles still appear after.
    assert ids.index("root") < ids.index("n-mgr") < ids.index("n-leaf")
    assert "n-orphan" in ids
    assert "n-cycle-a" in ids and "n-cycle-b" in ids


def test_tree_display_order_preserves_sibling_view_order():
    items = [
        _item("root", None, 0),
        _item("n-late", "root", 1),
        _item("n-early", "root", 1),
    ]
    ordered = cli._tree_display_order(items)
    ids = [item["node_id"] for item, _depth in ordered]
    assert ids == ["root", "n-late", "n-early"]


@pytest.mark.parametrize("json_mode", [False, True])
def test_tree_return_code(capsys, monkeypatch, json_mode):
    rc, _ = _run_tree(capsys, monkeypatch, json_mode=json_mode)
    assert rc == 0
