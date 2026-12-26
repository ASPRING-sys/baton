"""Pure, deterministic state machine, escalation router, pruning planner, and scope guard.

All functions in this module are pure (no filesystem, Git, network, or subprocess I/O),
so they can be directly imported and verified in-process by tests or read-only auditors.
"""

from __future__ import annotations

from collections import deque
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from fnmatch import fnmatchcase
from functools import lru_cache

from agenttree.models import (
    AgentNode,
    ControlAction,
    EscalationEvent,
    NodeContract,
    NodeRole,
    NodeStatus,
    RunPolicy,
    SeverityLevel,
    normalize_repo_rel_pattern,
    validate_git_changed_path,
)

TERMINAL_STATUSES: frozenset[NodeStatus] = frozenset(
    {NodeStatus.COMPLETED, NodeStatus.CANCELLED}
)

SPAWNABLE_STATUSES: frozenset[NodeStatus] = frozenset(
    {NodeStatus.RUNNING, NodeStatus.WAITING_CHILDREN, NodeStatus.READY_TO_MERGE}
)

ALLOWED_TRANSITIONS: dict[NodeStatus, frozenset[NodeStatus]] = {
    NodeStatus.PENDING: frozenset(
        {NodeStatus.RUNNING, NodeStatus.PAUSED, NodeStatus.CANCELLED}
    ),
    NodeStatus.RUNNING: frozenset(
        {
            NodeStatus.WAITING_CHILDREN,
            NodeStatus.PAUSED,
            NodeStatus.ESCALATED,
            NodeStatus.READY_TO_MERGE,
            NodeStatus.COMPLETED,
            NodeStatus.FAILED,
            NodeStatus.CANCELLED,
        }
    ),
    NodeStatus.WAITING_CHILDREN: frozenset(
        {
            NodeStatus.RUNNING,
            NodeStatus.PAUSED,
            NodeStatus.ESCALATED,
            NodeStatus.READY_TO_MERGE,
            NodeStatus.FAILED,
            NodeStatus.CANCELLED,
        }
    ),
    NodeStatus.PAUSED: frozenset(
        {NodeStatus.RUNNING, NodeStatus.WAITING_CHILDREN, NodeStatus.CANCELLED}
    ),
    NodeStatus.ESCALATED: frozenset(
        {
            NodeStatus.RUNNING,
            NodeStatus.WAITING_CHILDREN,
            NodeStatus.PAUSED,
            NodeStatus.FAILED,
            NodeStatus.CANCELLED,
        }
    ),
    NodeStatus.READY_TO_MERGE: frozenset(
        {
            NodeStatus.MERGING, NodeStatus.WAITING_CHILDREN, NodeStatus.PAUSED, NodeStatus.RUNNING,
            NodeStatus.FAILED, NodeStatus.ESCALATED, NodeStatus.CANCELLED,
        }
    ),
    NodeStatus.MERGING: frozenset(
        {
            NodeStatus.COMPLETED,
            NodeStatus.FAILED,
            NodeStatus.ESCALATED,
            NodeStatus.CANCELLED,
        }
    ),
    NodeStatus.FAILED: frozenset(
        {NodeStatus.RUNNING, NodeStatus.ESCALATED, NodeStatus.CANCELLED}
    ),
    NodeStatus.COMPLETED: frozenset(),
    NodeStatus.CANCELLED: frozenset(),
}

PAUSABLE_STATUSES: frozenset[NodeStatus] = frozenset(
    status for status, targets in ALLOWED_TRANSITIONS.items() if NodeStatus.PAUSED in targets
)


@dataclass(frozen=True, slots=True)
class EscalationRoutingDecision:
    target_node_id: str
    cc_node_ids: tuple[str, ...]
    pause_node_ids: tuple[str, ...]
    non_pausable_scope_ids: tuple[str, ...]
    require_human_gate: bool
    grant_mutation_to_source: bool = False  # Skip-level reporting NEVER grants mutation rights


@dataclass(frozen=True, slots=True)
class PrunePlan:
    action: ControlAction
    target_node_id: str
    lock_top_down: tuple[str, ...]
    affected_bottom_up: tuple[str, ...]
    preserved_completed: tuple[str, ...]
    skipped_non_pausable: tuple[str, ...] = ()


def can_transition(
    current: NodeStatus,
    target: NodeStatus,
    *,
    retry_count: int = 0,
    max_retries: int = 0,
    replanned: bool = False,
) -> tuple[bool, str]:
    """Validate whether a node status transition is permitted under PROTOCOL.md."""
    if current == target:
        return False, f"No-op transition {current.value} -> {target.value} is disallowed"
    if target not in ALLOWED_TRANSITIONS[current]:
        return False, f"Illegal transition: {current.value} -> {target.value}"
    if current == NodeStatus.FAILED and target == NodeStatus.RUNNING:
        if not replanned and retry_count >= max_retries:
            return (
                False,
                f"Retry budget exhausted ({retry_count}/{max_retries}) without REPLAN",
            )
    return True, "ok"


def _pattern_to_segments(pattern: str) -> tuple[str, ...]:
    """Convert a normalized contract pattern into segment-level globstar tokens.

    - Trailing `/` (e.g. `src/a/` or `secrets/**/`) means everything inside that directory (`**`).
    - `.` means repository root (`**`).
    - Consecutive `**` segments are collapsed.
    """
    norm = normalize_repo_rel_pattern(pattern)
    if norm in (".", "**", "**/*"):
        return ("**",)
    trailing_dir = norm.endswith("/")
    raw_segs = [s for s in norm.rstrip("/").split("/") if s != ""]
    if trailing_dir:
        raw_segs.append("**")

    collapsed: list[str] = []
    for seg in raw_segs:
        if seg == "**" and collapsed and collapsed[-1] == "**":
            continue
        collapsed.append(seg)
    return tuple(collapsed)


def _match_segments(file_segs: tuple[str, ...], pat_segs: tuple[str, ...]) -> bool:
    """Exact segment-wise globstar matching:
    - `*` and `?` match ONLY within a single path segment (never across `/`).
    - `**` matches zero or more path segments (so `secrets/**/*` matches `secrets/key`).
    """

    @lru_cache(maxsize=None)
    def dp(fi: int, pi: int) -> bool:
        if pi == len(pat_segs):
            return fi == len(file_segs)
        pat = pat_segs[pi]
        if pat == "**":
            # Match 0 segments OR consume 1 file segment and stay on `**`
            if dp(fi, pi + 1):
                return True
            if fi < len(file_segs) and dp(fi + 1, pi):
                return True
            return False
        if fi == len(file_segs):
            return False
        return fnmatchcase(file_segs[fi], pat) and dp(fi + 1, pi + 1)

    return dp(0, 0)


def _pattern_matches_file(rel_file: str, pattern: str) -> bool:
    """Match an exact Git repo-relative file path against a contract pattern."""
    validated = validate_git_changed_path(rel_file)
    file_segs = tuple(validated.split("/"))
    pat_segs = _pattern_to_segments(pattern)
    return _match_segments(file_segs, pat_segs)


def _pattern_is_subset(child_pat: str, parent_pat: str) -> bool:
    """Conservative subset check: True only if every path matched by child_pat is also matched by parent_pat."""
    c_segs = _pattern_to_segments(child_pat)
    p_segs = _pattern_to_segments(parent_pat)
    if p_segs == ("**",):
        return True
    if c_segs == p_segs:
        return True

    # Prefix directory containment: parent is `a/b/**` (or `a/b/**/*`)
    p_prefix = p_segs
    if len(p_segs) >= 2 and p_segs[-1] == "*" and p_segs[-2] == "**":
        p_prefix = p_segs[:-1]
    if p_prefix and p_prefix[-1] == "**":
        fixed_parent = p_prefix[:-1]
        if len(c_segs) >= len(fixed_parent) and all(
            c_segs[i] == fixed_parent[i] for i in range(len(fixed_parent))
        ):
            # If parent was `a/b/**/*` and child is exact `a/b` (not under it), reject;
            # otherwise child is strictly under `a/b/...`
            if p_segs[-1] == "*" and len(c_segs) == len(fixed_parent):
                return False
            return True

    # Exact file or single-segment pattern containment when child has no wildcards
    if not any(any(ch in seg for ch in "*?[") for seg in c_segs):
        return _match_segments(c_segs, p_segs)

    return False


def _patterns_may_overlap(pat_a: str, pat_b: str) -> bool:
    """Conservative intersection test: True if pat_a and pat_b could match a common path."""
    a_segs = _pattern_to_segments(pat_a)
    b_segs = _pattern_to_segments(pat_b)
    if a_segs == ("**",) or b_segs == ("**",):
        return True
    if _pattern_is_subset(pat_a, pat_b) or _pattern_is_subset(pat_b, pat_a):
        return True

    # Compare concrete leading prefixes; if they diverge at a literal segment, they are disjoint.
    for sa, sb in zip(a_segs, b_segs):
        if sa == "**" or sb == "**":
            return True
        a_has_wild = any(ch in sa for ch in "*?[")
        b_has_wild = any(ch in sb for ch in "*?[")
        if not a_has_wild and not b_has_wild:
            if sa != sb:
                return False
        elif not a_has_wild and b_has_wild:
            if not fnmatchcase(sa, sb):
                return False
        elif a_has_wild and not b_has_wild:
            if not fnmatchcase(sb, sa):
                return False
        else:
            return True

    # One is a prefix of the other; check remaining segments for `**`
    rem = a_segs[len(b_segs) :] if len(a_segs) > len(b_segs) else b_segs[len(a_segs) :]
    if not rem:
        return True
    return all(seg == "**" for seg in rem)


def check_changed_files_in_scope(
    changed_files: Sequence[str],
    allowed_paths: Sequence[str],
    forbidden_paths: Sequence[str] = (),
) -> list[str]:
    """Return list of files that violate allowed_paths or hit forbidden_paths."""
    violations: list[str] = []
    for raw_file in changed_files:
        try:
            validated = validate_git_changed_path(raw_file)
        except ValueError:
            violations.append(raw_file)
            continue
        if any(_pattern_matches_file(validated, forb) for forb in forbidden_paths):
            violations.append(validated)
            continue
        if allowed_paths and not any(
            _pattern_matches_file(validated, allow) for allow in allowed_paths
        ):
            violations.append(validated)
    return violations


def validate_spawn(
    parent: AgentNode,
    child_contract: NodeContract,
    policy: RunPolicy,
    *,
    child_role: NodeRole = NodeRole.LEAF,
) -> tuple[bool, str]:
    """Enforce hard Runtime spawn invariants before creating a child node/worktree."""
    if child_role == NodeRole.ROOT:
        return False, "Cannot spawn a child with role ROOT"
    if parent.terminating:
        return False, f"Parent {parent.node_id!r} is terminating; spawning is locked"
    if parent.status not in SPAWNABLE_STATUSES:
        return (
            False,
            f"Parent {parent.node_id!r} in status {parent.status.value} cannot spawn children",
        )
    if parent.role == NodeRole.LEAF:
        return False, f"LEAF node {parent.node_id!r} is forbidden from spawning children"
    if parent.depth + 1 > policy.max_depth:
        return (
            False,
            f"Depth limit exceeded: child depth {parent.depth + 1} > max_depth {policy.max_depth}",
        )

    parent_allowed = parent.contract.allowed_paths
    if parent_allowed:
        if not child_contract.allowed_paths:
            return (
                False,
                "Child must declare explicit allowed_paths within parent's allowed_paths",
            )
        for child_pat in child_contract.allowed_paths:
            if not any(_pattern_is_subset(child_pat, p_pat) for p_pat in parent_allowed):
                return (
                    False,
                    f"Child allowed_path {child_pat!r} escapes parent allowed_paths {parent_allowed!r}",
                )

    # Parent forbidden_paths check:
    # 1. If a child allowed_path falls completely inside a parent forbidden_path, always reject.
    # 2. If a child allowed_path OVERLAPS a parent forbidden_path (e.g., child `src/**` vs parent
    #    forbidden `src/secret/**`), reject unless child.forbidden_paths also covers that parent
    #    forbidden_path (preventing privilege escalation via broader child glob).
    effective_child_allowed = child_contract.allowed_paths or ["**"]
    for child_pat in effective_child_allowed:
        for forb in parent.contract.forbidden_paths:
            if _pattern_is_subset(child_pat, forb):
                return (
                    False,
                    f"Child allowed_path {child_pat!r} falls inside parent forbidden_path {forb!r}",
                )
            if _patterns_may_overlap(child_pat, forb):
                inherited = any(
                    _pattern_is_subset(forb, child_forb)
                    for child_forb in child_contract.forbidden_paths
                )
                if not inherited:
                    return (
                        False,
                        f"Child allowed_path {child_pat!r} overlaps parent forbidden_path {forb!r} "
                        "without preserving it in child.forbidden_paths",
                    )

    return True, "ok"


def get_ancestors(nodes: Mapping[str, AgentNode], node_id: str) -> list[str]:
    """Return ancestor chain [parent, grandparent, ..., root] with cycle detection."""
    if node_id not in nodes:
        raise ValueError(f"Unknown node_id: {node_id!r}")
    ancestors: list[str] = []
    seen: set[str] = {node_id}
    cursor = nodes[node_id].parent_id
    while cursor is not None:
        if cursor in seen:
            raise ValueError(f"Cycle detected in management tree involving {cursor!r}")
        if cursor not in nodes:
            raise ValueError(f"Broken parent link: {cursor!r} not found")
        seen.add(cursor)
        ancestors.append(cursor)
        cursor = nodes[cursor].parent_id
    return ancestors


def find_lca(nodes: Mapping[str, AgentNode], node_a: str, node_b: str) -> str:
    """Compute the Lowest Common Ancestor (LCA) of two nodes in the management tree."""
    chain_a = [node_a, *get_ancestors(nodes, node_a)]
    set_a = set(chain_a)
    chain_b = [node_b, *get_ancestors(nodes, node_b)]
    for candidate in chain_b:
        if candidate in set_a:
            return candidate
    raise ValueError(f"Nodes {node_a!r} and {node_b!r} do not share a common root")


def _find_multi_lca(nodes: Mapping[str, AgentNode], node_ids: Sequence[str]) -> str:
    curr = node_ids[0]
    for other in node_ids[1:]:
        curr = find_lca(nodes, curr, other)
    return curr


def _build_children_map(nodes: Mapping[str, AgentNode]) -> dict[str, list[str]]:
    children: dict[str, list[str]] = {nid: [] for nid in nodes}
    for nid, node in nodes.items():
        if node.parent_id is not None:
            if node.parent_id not in children:
                raise ValueError(f"Broken parent link: {node.parent_id!r} not found")
            children[node.parent_id].append(nid)
    for child_list in children.values():
        child_list.sort()
    return children


def _subtree_bfs(nodes: Mapping[str, AgentNode], start_id: str) -> list[str]:
    if start_id not in nodes:
        raise ValueError(f"Unknown node_id: {start_id!r}")
    children_map = _build_children_map(nodes)
    order: list[str] = []
    visited: set[str] = set()
    queue: deque[str] = deque([start_id])
    while queue:
        curr = queue.popleft()
        if curr in visited:
            raise ValueError(f"Cycle detected in management tree involving {curr!r}")
        visited.add(curr)
        order.append(curr)
        for child_id in children_map[curr]:
            queue.append(child_id)
    return order


def route_escalation(
    nodes: Mapping[str, AgentNode],
    event: EscalationEvent,
    policy: RunPolicy,
) -> EscalationRoutingDecision:
    """Deterministically route an L0-L4 escalation event under PROTOCOL.md rules."""
    if event.source_node_id not in nodes:
        raise ValueError(f"Unknown escalation source node: {event.source_node_id!r}")

    source = nodes[event.source_node_id]
    ancestors = get_ancestors(nodes, source.node_id)
    direct_parent = ancestors[0] if ancestors else source.node_id
    root_id = ancestors[-1] if ancestors else source.node_id

    if event.severity == SeverityLevel.L0:
        return EscalationRoutingDecision(
            target_node_id=source.node_id,
            cc_node_ids=(),
            pause_node_ids=(),
            non_pausable_scope_ids=(),
            require_human_gate=False,
            grant_mutation_to_source=False,
        )

    if event.severity in (SeverityLevel.L1, SeverityLevel.L2):
        # Cross-node conflicts route to LCA(source, scope_nodes) per PROTOCOL.md §3.
        known_scope = [sid for sid in event.scope if sid in nodes]
        if len(set([source.node_id, *known_scope])) >= 2:
            lca = _find_multi_lca(nodes, [source.node_id, *known_scope])
            target = direct_parent if lca == source.node_id else lca
            cc = tuple(a for a in ancestors if a != target and nodes[a].depth > nodes[target].depth)
        else:
            target = direct_parent
            cc = ()
        return EscalationRoutingDecision(
            target_node_id=target,
            cc_node_ids=cc,
            pause_node_ids=(),
            non_pausable_scope_ids=(),
            require_human_gate=event.severity.value in policy.human_gate_levels,
            grant_mutation_to_source=False,
        )

    if event.severity == SeverityLevel.L3:
        if source.can_escalate_root:
            cc = tuple(a for a in ancestors if a != root_id)
            return EscalationRoutingDecision(
                target_node_id=root_id,
                cc_node_ids=cc,
                pause_node_ids=(),
                non_pausable_scope_ids=(),
                require_human_gate="L3" in policy.human_gate_levels,
                grant_mutation_to_source=False,
            )
        return EscalationRoutingDecision(
            target_node_id=direct_parent,
            cc_node_ids=(),
            pause_node_ids=(),
            non_pausable_scope_ids=(),
            require_human_gate="L3" in policy.human_gate_levels,
            grant_mutation_to_source=False,
        )

    # L4: CRITICAL_SAFETY — always route directly to Root + Human Gate + auto-pause pausable scope
    cc = tuple(a for a in ancestors if a != root_id)
    pause_set: list[str] = []
    non_pausable: list[str] = []
    seen: set[str] = set()

    def _consider(nid: str) -> None:
        if nid in seen:
            return
        seen.add(nid)
        st = nodes[nid].status
        if st in TERMINAL_STATUSES or st == NodeStatus.PAUSED:
            return
        if st in PAUSABLE_STATUSES:
            pause_set.append(nid)
        else:
            non_pausable.append(nid)

    for scope_id in event.scope:
        if scope_id in nodes:
            for nid in _subtree_bfs(nodes, scope_id):
                _consider(nid)
    _consider(source.node_id)

    return EscalationRoutingDecision(
        target_node_id=root_id,
        cc_node_ids=cc,
        pause_node_ids=tuple(pause_set),
        non_pausable_scope_ids=tuple(non_pausable),
        require_human_gate=True,
        grant_mutation_to_source=False,
    )


def compute_prune_plan(
    nodes: Mapping[str, AgentNode],
    target_node_id: str,
    action: ControlAction,
) -> PrunePlan:
    """Compute top-down lock order and bottom-up execution order for subtree control."""
    bfs_order = _subtree_bfs(nodes, target_node_id)

    if action == ControlAction.REPLAN:
        descendants = bfs_order[1:]
        preserved = tuple(
            nid for nid in descendants if nodes[nid].status == NodeStatus.COMPLETED
        )
        to_cancel_top_down = tuple(
            nid for nid in descendants if nodes[nid].status not in TERMINAL_STATUSES
        )
        return PrunePlan(
            action=action,
            target_node_id=target_node_id,
            lock_top_down=to_cancel_top_down,
            affected_bottom_up=tuple(reversed(to_cancel_top_down)),
            preserved_completed=preserved,
        )

    if action == ControlAction.PAUSE:
        pausable = tuple(
            nid for nid in bfs_order if nodes[nid].status in PAUSABLE_STATUSES
        )
        skipped = tuple(
            nid
            for nid in bfs_order
            if nodes[nid].status not in TERMINAL_STATUSES
            and nodes[nid].status != NodeStatus.PAUSED
            and nodes[nid].status not in PAUSABLE_STATUSES
        )
        return PrunePlan(
            action=action,
            target_node_id=target_node_id,
            lock_top_down=pausable,
            affected_bottom_up=tuple(reversed(pausable)),
            preserved_completed=tuple(
                nid for nid in bfs_order if nodes[nid].status == NodeStatus.COMPLETED
            ),
            skipped_non_pausable=skipped,
        )

    # CANCEL / KILL: lock top-down first (blocks new spawns), terminate bottom-up
    active = tuple(
        nid for nid in bfs_order if nodes[nid].status not in TERMINAL_STATUSES
    )
    return PrunePlan(
        action=action,
        target_node_id=target_node_id,
        lock_top_down=active,
        affected_bottom_up=tuple(reversed(active)),
        preserved_completed=tuple(
            nid for nid in bfs_order if nodes[nid].status == NodeStatus.COMPLETED
        ),
    )
