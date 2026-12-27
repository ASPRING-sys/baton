"""Baton core package (v0.1 Stage 0 foundation)."""

from baton.models import (
    AgentNode,
    ControlAction,
    EffortLevel,
    EscalationErrorType,
    EscalationEvent,
    ModelKind,
    NodeContract,
    NodeRole,
    NodeStatus,
    RequestedAction,
    RunPolicy,
    SessionHandshake,
    SeverityLevel,
    WriteMode,
)

__all__ = [
    "AgentNode",
    "ControlAction",
    "EffortLevel",
    "EscalationErrorType",
    "EscalationEvent",
    "ModelKind",
    "NodeContract",
    "NodeRole",
    "NodeStatus",
    "RequestedAction",
    "RunPolicy",
    "SessionHandshake",
    "SeverityLevel",
    "WriteMode",
]

__version__ = "0.16.3"
