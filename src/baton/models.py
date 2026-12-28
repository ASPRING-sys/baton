"""Frozen v0.1 data contracts for Baton.

This module intentionally has zero local I/O or subprocess dependencies so that
all contracts can be imported and audited in-process (including in read-only
subagent sandboxes).
"""

from __future__ import annotations

import re
from datetime import datetime, timezone
from enum import Enum
from pathlib import Path, PurePosixPath
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

# Use \Z (not $) so trailing newlines are strictly rejected in Python regexes.
RUN_ID_PATTERN = re.compile(r"^run-([0-9]{8})-[0-9a-f]{6}\Z")
COMMIT_SHA_PATTERN = re.compile(r"^[0-9a-f]{7,40}\Z")
NODE_ID_PATTERN = re.compile(r"^(root|n-[a-z0-9][a-z0-9_-]{0,31})\Z")


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def validate_run_id_str(value: str) -> str:
    """Validate Run ID format including real calendar YYYYMMDD date and no trailing newline."""
    match = RUN_ID_PATTERN.match(value)
    if not match:
        raise ValueError(f"Invalid run_id format: {value!r}")
    date_part = match.group(1)
    try:
        datetime.strptime(date_part, "%Y%m%d")
    except ValueError as exc:
        raise ValueError(f"Invalid calendar date in run_id: {value!r}") from exc
    return value


def validate_node_id_str(value: str) -> str:
    if not NODE_ID_PATTERN.match(value):
        raise ValueError(f"Invalid node_id format: {value!r}")
    return value


def normalize_repo_rel_pattern(raw: str) -> str:
    """Normalize a contract path/glob pattern and reject absolute paths, escapes, or control chars."""
    if "\x00" in raw or "\n" in raw or "\r" in raw:
        raise ValueError(f"Control characters are forbidden in pattern: {raw!r}")
    text = raw.strip().replace("\\", "/")
    if not text:
        raise ValueError("Path pattern must not be empty")
    if text.startswith("/") or re.match(r"^[A-Za-z]:", text):
        raise ValueError(f"Path pattern must be repository-relative, got: {raw!r}")
    parts = [part for part in text.split("/") if part not in ("", ".")]
    if any(part == ".." for part in parts):
        raise ValueError(f"Path traversal '..' is forbidden in pattern: {raw!r}")
    normalized = str(PurePosixPath(*parts)) if parts else "."
    if text.endswith("/") and normalized != ".":
        normalized += "/"
    return normalized


def validate_git_changed_path(raw: str) -> str:
    """Strictly validate an actual changed file path from Git without stripping whitespace or rewriting backslashes."""
    if not raw or "\x00" in raw or "\n" in raw or "\r" in raw:
        raise ValueError(f"Invalid changed file path: {raw!r}")
    if raw.startswith("/") or re.match(r"^[A-Za-z]:", raw):
        raise ValueError(f"Changed file path must be repository-relative: {raw!r}")
    parts = raw.split("/")
    if any(part in ("..", "") for part in parts):
        raise ValueError(f"Malformed or escaping changed file path: {raw!r}")
    return raw


class ModelKind(str, Enum):
    ANTIGRAVITY = "antigravity"
    CLAUDE = "claude"
    CODEX = "codex"
    DSH = "dsh"
    DEEPSEEK_V4_PRO = "dsh/deepseek-v4-pro"
    DSH_PRO = DEEPSEEK_V4_PRO  # Python compatibility for pre-registry clients
    QWEN = "qwen"
    KIMI = "kimi"
    GEMINI = "gemini"
    MOCK = "mock"
    HUMAN = "human"

    @classmethod
    def _missing_(cls, value: object) -> ModelKind | None:
        # Persist identifiers, never commands. History remains readable after uninstall.
        if not isinstance(value, str):
            return None
        key = value.strip().casefold()
        if key in ("dsh_pro", "v4pro", "v4-pro", "deepseek-v4-pro"):
            return cls.DEEPSEEK_V4_PRO
        if not re.fullmatch(r"[a-z0-9][a-z0-9_.-]*/[a-z0-9][a-z0-9_.+-]*", key):
            return None
        target = str.__new__(cls, key)
        target._name_ = key
        target._value_ = key
        return target

    @property
    def harness(self) -> str:
        return "agy" if self == ModelKind.ANTIGRAVITY else self.value.partition("/")[0]

    @classmethod
    def __get_pydantic_json_schema__(cls, schema, handler):
        return {"type": "string", "description": "Registered harness/model or built-in alias"}


class EffortLevel(str, Enum):
    LOW = "low"
    MEDIUM = "medium"
    HIGH = "high"
    XHIGH = "xhigh"
    MAX = "max"


DSH_SUPPORTED_EFFORTS: frozenset[EffortLevel] = frozenset(
    {EffortLevel.LOW, EffortLevel.HIGH, EffortLevel.MAX}
)


class NodeRole(str, Enum):
    ROOT = "root"
    MANAGER = "manager"
    LEAF = "leaf"


class NodeStatus(str, Enum):
    PENDING = "PENDING"
    RUNNING = "RUNNING"
    WAITING_CHILDREN = "WAITING_CHILDREN"
    PAUSED = "PAUSED"
    ESCALATED = "ESCALATED"
    READY_TO_MERGE = "READY_TO_MERGE"
    MERGING = "MERGING"
    COMPLETED = "COMPLETED"
    FAILED = "FAILED"
    CANCELLED = "CANCELLED"


class WriteMode(str, Enum):
    READ_ONLY = "read-only"
    WORKTREE_WRITE = "worktree-write"


class SeverityLevel(str, Enum):
    L0 = "L0"
    L1 = "L1"
    L2 = "L2"
    L3 = "L3"
    L4 = "L4"


class EscalationErrorType(str, Enum):
    COMPILE_OR_TEST_ERROR = "COMPILE_OR_TEST_ERROR"
    TASK_BLOCKED = "TASK_BLOCKED"
    SCOPE_VIOLATION = "SCOPE_VIOLATION"
    MERGE_CONFLICT = "MERGE_CONFLICT"
    CONTRACT_VIOLATION = "CONTRACT_VIOLATION"
    ARCH_DEFECT = "ARCH_DEFECT"
    SECURITY_OR_DATA_RISK = "SECURITY_OR_DATA_RISK"


class RequestedAction(str, Enum):
    RETRY = "RETRY"
    ADJUST_SCOPE = "ADJUST_SCOPE"
    RESOLVE_CONFLICT = "RESOLVE_CONFLICT"
    PAUSE = "PAUSE"
    REPLAN = "REPLAN"
    CANCEL = "CANCEL"
    KILL = "KILL"
    HUMAN_REVIEW = "HUMAN_REVIEW"


class ControlAction(str, Enum):
    PAUSE = "PAUSE"
    CANCEL = "CANCEL"
    KILL = "KILL"
    REPLAN = "REPLAN"


class HandoffReason(str, Enum):
    TRANSIENT_NETWORK = "TRANSIENT_NETWORK"
    MODEL_DEPRECATED = "MODEL_DEPRECATED"
    QUOTA_EXHAUSTED = "QUOTA_EXHAUSTED"
    AUTO_ESCALATE = "AUTO_ESCALATE"
    MANUAL_HANDOFF = "MANUAL_HANDOFF"
    HOST_EXITED = "HOST_EXITED"
    ERROR_FALLBACK = "ERROR_FALLBACK"


class HandoffRecord(BaseModel):
    """Immutable audit record of an in-place model handoff on a single logical node."""

    model_config = ConfigDict(extra="forbid")

    handoff_id: str = Field(min_length=1)
    run_id: str
    node_id: str
    from_model: ModelKind
    from_effort: EffortLevel | None = None
    to_model: ModelKind
    to_effort: EffortLevel | None = None
    reason: HandoffReason
    savepoint_commit: str | None = None
    transferred_buffer: bool = False
    merged_children_snapshot: list[str] = Field(default_factory=list)
    context_summary: str = Field(default="", max_length=4000)
    from_tokens: int = Field(default=0, ge=0)
    created_at: datetime = Field(default_factory=utc_now)

    @field_validator("run_id")
    @classmethod
    def _validate_run_id(cls, value: str) -> str:
        return validate_run_id_str(value)

    @field_validator("node_id")
    @classmethod
    def _validate_node_id(cls, value: str) -> str:
        return validate_node_id_str(value)


class NodeContract(BaseModel):
    model_config = ConfigDict(extra="forbid")

    title: str = Field(min_length=1, max_length=120)
    goal: str = Field(min_length=1, max_length=4000)
    allowed_paths: list[str] = Field(default_factory=list)
    forbidden_paths: list[str] = Field(default_factory=list)
    verify_cmd: str | None = None
    context_budget: int | None = Field(default=None, gt=0, strict=True)
    write_mode: WriteMode = WriteMode.WORKTREE_WRITE
    max_retries: int = Field(default=1, ge=0, le=5)
    budget_hint: str | None = None
    depends_on: list[str] = Field(default_factory=list)

    @field_validator("allowed_paths", "forbidden_paths")
    @classmethod
    def _validate_path_patterns(cls, patterns: list[str]) -> list[str]:
        return [normalize_repo_rel_pattern(p) for p in patterns]


class AgentNode(BaseModel):
    model_config = ConfigDict(extra="forbid")

    node_id: str
    run_id: str
    parent_id: str | None = None
    depth: int = Field(ge=0, le=8)
    role: NodeRole
    model: ModelKind
    effort: EffortLevel | None = None
    status: NodeStatus = NodeStatus.PENDING
    terminating: bool = False
    dirty_worktree: bool = False
    can_escalate_root: bool = False
    retry_count: int = Field(default=0, ge=0)
    worktree_path: str | None = None
    work_branch: str | None = None
    buffer_branch: str | None = None
    base_commit: str | None = None
    contract: NodeContract
    created_at: datetime = Field(default_factory=utc_now)
    updated_at: datetime = Field(default_factory=utc_now)

    @field_validator("node_id")
    @classmethod
    def _validate_node_id(cls, value: str) -> str:
        return validate_node_id_str(value)

    @field_validator("run_id")
    @classmethod
    def _validate_run_id(cls, value: str) -> str:
        return validate_run_id_str(value)

    @model_validator(mode="after")
    def _validate_invariants(self) -> AgentNode:
        if self.role == NodeRole.ROOT:
            if self.node_id != "root":
                raise ValueError("ROOT node must have node_id == 'root'")
            if self.parent_id is not None:
                raise ValueError("ROOT node must not have parent_id")
            if self.depth != 0:
                raise ValueError("ROOT node must have depth == 0")
        else:
            if self.node_id == "root":
                raise ValueError("Non-ROOT node must not use node_id == 'root'")
            if not self.parent_id:
                raise ValueError("Non-ROOT node must specify parent_id")
            if self.depth < 1:
                raise ValueError("Non-ROOT node must have depth >= 1")

        if self.model.harness == "dsh" and self.effort is not None:
            if self.effort not in DSH_SUPPORTED_EFFORTS:
                raise ValueError(
                    f"DSH does not support effort={self.effort.value!r}; "
                    f"supported: {[e.value for e in sorted(DSH_SUPPORTED_EFFORTS, key=lambda x: x.value)]}"
                )

        return self


class EscalationEvent(BaseModel):
    model_config = ConfigDict(extra="forbid")

    event_id: str = Field(min_length=1)
    run_id: str
    source_node_id: str = Field(min_length=1)
    severity: SeverityLevel
    error_type: EscalationErrorType
    scope: list[str] = Field(min_length=1)
    summary: str = Field(min_length=1, max_length=2000)
    evidence_paths: list[str] = Field(default_factory=list)
    local_resolution_failed: bool = True
    requested_action: RequestedAction
    routed_target_id: str | None = None
    cc_node_ids: list[str] = Field(default_factory=list)
    auto_pause_scope: bool = False
    created_at: datetime = Field(default_factory=utc_now)

    @field_validator("run_id")
    @classmethod
    def _validate_run_id(cls, value: str) -> str:
        return validate_run_id_str(value)


class RunPolicy(BaseModel):
    model_config = ConfigDict(extra="forbid")

    max_depth: int = Field(default=3, ge=1, le=8)
    max_parallel_codex: int = Field(default=2, ge=0, le=16)
    max_parallel_dsh: int = Field(default=4, ge=0, le=32)
    max_parallel_dsh_pro: int = Field(default=2, ge=0, le=16)
    human_gate_levels: list[Literal["L1", "L2", "L3", "L4"]] = Field(
        default_factory=lambda: ["L3", "L4"]
    )
    verify_timeout_s: int | None = Field(default=None, gt=0)
    auto_merge_on_clean_pass: bool = True
    auto_handoff_codex_to_dsh_pro: bool = True


class SessionHandshake(BaseModel):
    model_config = ConfigDict(extra="forbid")

    schema_version: Literal["0.1"] = "0.1"
    run_id: str
    repo_root: str = Field(min_length=1)
    base_branch: str = Field(min_length=1)
    base_commit: str
    root_agent: ModelKind = ModelKind.ANTIGRAVITY
    runtime_url: str = Field(default="http://127.0.0.1:18731")
    db_path: str = Field(min_length=1)
    policy: RunPolicy = Field(default_factory=RunPolicy)
    created_at: datetime = Field(default_factory=utc_now)

    @field_validator("run_id")
    @classmethod
    def _validate_run_id(cls, value: str) -> str:
        return validate_run_id_str(value)

    @field_validator("repo_root")
    @classmethod
    def _validate_repo_root(cls, value: str) -> str:
        if "\x00" in value or "\n" in value or "\r" in value:
            raise ValueError(f"Invalid control character in repo_root: {value!r}")
        normalized = value.replace("\\", "/")
        is_abs = Path(value).is_absolute() or normalized.startswith("/") or bool(
            re.match(r"^[A-Za-z]:/", normalized)
        )
        if not is_abs:
            raise ValueError(f"repo_root must be an absolute path, got: {value!r}")
        parts = [p for p in normalized.split("/") if p != ""]
        if any(p in (".", "..") for p in parts):
            raise ValueError(f"repo_root must be normalized without '.' or '..', got: {value!r}")
        return value

    @field_validator("root_agent")
    @classmethod
    def _validate_root_agent(cls, value: ModelKind) -> ModelKind:
        if value == ModelKind.MOCK:
            raise ValueError("root_agent requires a registered target or human")
        return value

    @field_validator("base_commit")
    @classmethod
    def _validate_base_commit(cls, value: str) -> str:
        if not COMMIT_SHA_PATTERN.match(value):
            raise ValueError(f"Invalid commit SHA: {value!r}")
        return value

    @field_validator("runtime_url")
    @classmethod
    def _validate_runtime_url(cls, value: str) -> str:
        if not (value.startswith("http://") or value.startswith("https://")):
            raise ValueError(f"runtime_url must start with http:// or https://, got: {value!r}")
        return value
