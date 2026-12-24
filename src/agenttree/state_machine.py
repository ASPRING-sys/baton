"""Pure, deterministic state machine, escalation router, pruning planner, and scope guard.

All functions in this module are pure (no filesystem, Git, network, or subprocess I/O),
so they can be directly imported and verified in-process by tests or read-only auditors.
"""

from __future__ import annotations

from collections import deque
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from fnmatch import fnmatchcase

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
)

TERMINAL_STATUSES: frozenset[NodeStatus] = frozenset(
    {NodeStatus.COMPLETED, NodeStatus.CANCELLED}
)

SPAWNABLE_STATUSES: frozenset[NodeStatus] = frozenset(
    {NodeStatus.RUNNING, NodeStatus.WAITING_CHILDREN}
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
            NodeStatus.MERGING,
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
            NodeStatus.MERGING,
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


@dataclass(frozen=True, slots=True)
class EscalationRoutingDecision:
    target_node_id: str
    cc_node_ids: tuple[str, ...]
    pause_node_ids: tuple[str, ...]
    require_human_gate: bool
    grant_mutation_to_source: bool = False  # Skip-level reporting NEVER grants mutation rights


@dataclass(frozen=True, slots=True)
class PrunePlan:
    action: ControlAction
    target_node_id: str
    lock_top_down: tuple[str, ...]
    affected_bottom_up: tuple[str, ...]
    preserved_completed: tuple[str, ...]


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


def _pattern_matches_file(rel_file: str, pattern: str) -> bool:
    """Match a normalized repo-relative file path against a directory prefix or glob."""
    norm_file = normalize_repo_rel_pattern(rel_file).rstrip("/")
    norm_pat = normalize_repo_rel_pattern(pattern)
    if norm_pat in (".", "*", "**", "**/*"):
        return True
    if norm_pat.endswith("/"):
        prefix = norm_pat.rstrip("/")
        return norm_file == prefix or norm_file.startswith(prefix + "/")
    if norm_pat.endswith("/**"):
        prefix = norm_pat[:-3].rstrip("/")
        return norm_file == prefix or norm_file.startswith(prefix + "/")
    return fnmatchcase(norm_file, norm_pat) or norm_file == norm_pat


def _pattern_is_subset(child_pat: str, parent_pat: str) -> bool:
    """Conservative subset check ensuring a child path pattern stays inside a parent pattern."""
    c = normalize_repo_rel_pattern(child_pat)
    p = normalize_repo_rel_pattern(parent_pat)
    if p in (".", "*", "**", "**/*"):
        return True
    if c == p:
        return True
    p_dir = p.rstrip("/")
    if p.endswith("/") or p.endswith("/**"):
        if p.endswith("/**"):
            p_dir = p[:-3].rstrip("/")
        c_clean = c.rstrip("/")
        return c_clean == p_dir or c_clean.startswith(p_dir + "/")
    return fnmatchcase(c.rstrip("/"), p)


def check_changed_files_in_scope(
    changed_files: Sequence[str],
    allowed_paths: Sequence[str],
    forbidden_paths: Sequence[str] = (),
) -> list[str]:
    """Return list of files that violate allowed_paths or hit forbidden_paths."""
    violations: list[str] = []
    for raw_file in changed_files:
        norm = normalize_repo_rel_pattern(raw_file).rstrip("/")
        if any(_pattern_matches_file(norm, forb) for forb in forbidden_paths):
            violations.append(norm)
            continue
        if allowed_paths and not any(
            _pattern_matches_file(norm, allow) for allow in allowed_paths
        ):
            violations.append(norm)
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

    for child_pat in child_contract.allowed_paths:
        for forb in parent.contract.forbidden_paths:
            if _pattern_is_subset(child_pat, forb):
                return (
                    False,
                    f"Child allowed_path {child_pat!r} overlaps parent forbidden_path {forb!r}",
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
            require_human_gate=False,
            grant_mutation_to_source=False,
        )

    if event.severity in (SeverityLevel.L1, SeverityLevel.L2):
        # If multiple known nodes are in scope, route to direct parent first
        # (parent escalates upward toward LCA if it cannot resolve locally).
        return EscalationRoutingDecision(
            target_node_id=direct_parent,
            cc_node_ids=(),
            pause_node_ids=(),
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
                require_human_gate="L3" in policy.human_gate_levels,
                grant_mutation_to_source=False,
            )
        return EscalationRoutingDecision(
            target_node_id=direct_parent,
            cc_node_ids=(),
            pause_node_ids=(),
            require_human_gate="L3" in policy.human_gate_levels,
            grant_mutation_to_source=False,
        )

    # L4: CRITICAL_SAFETY — always route directly to Root + Human Gate + auto-pause scope
    cc = tuple(a for a in ancestors if a != root_id)
    pause_set: list[str] = []
    seen_pause: set[str] = set()
    for scope_id in event.scope:
        if scope_id in nodes:
            for nid in _subtree_bfs(nodes, scope_id):
                if nid not in seen_pause and nodes[nid].status not in TERMINAL_STATUSES:
                    seen_pause.add(nid)
                    pause_set.append(nid)
    if source.node_id not in seen_pause and source.status not in TERMINAL_STATUSES:
        pause_set.append(source.node_id)

    return EscalationRoutingDecision(
        target_node_id=root_id,
        cc_node_ids=cc,
        pause_node_ids=tuple(pause_set),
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
        # Keep target node alive; preserve already-COMPLETED children; cancel active descendants.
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
