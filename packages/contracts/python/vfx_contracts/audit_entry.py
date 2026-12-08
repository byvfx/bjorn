"""One line of logs/audit.jsonl (spec sections 5.7 and 5.9). Mirrors audit_entry.v1.json
definition for definition."""

from __future__ import annotations

from typing import Literal

from pydantic import model_validator

from ._base import AnyInt, ContractModel, JsonObject, NonEmptyString, NonNegativeInt, Timestamp
from .app_state import DccKind

__all__ = ["RPC_CALL_FIELDS", "AuditEntry", "AuditKind", "AuditLevel", "AuditOutcome", "DccKind"]

AuditKind = Literal[
    "event_received",
    "rpc_call",
    "checkpoint_rollback",
    "llm_escalation",
    "approval_decision",
    "sidecar_respawn",
    "dlq_routed",
    "cloud_escalation_blocked",
]
AuditLevel = Literal["info", "warn", "error"]
AuditOutcome = Literal["ok", "error"]

RPC_CALL_FIELDS = (
    "trace_id",
    "session_id",
    "dcc",
    "method",
    "idempotency_key",
    "duration_ms",
    "outcome",
)
"""What an ``rpc_call`` line must carry."""


class AuditEntry(ContractModel):
    ts: Timestamp
    level: AuditLevel
    kind: AuditKind
    trace_id: NonEmptyString | None = None
    session_id: NonEmptyString | None = None
    event_id: NonEmptyString | None = None
    dcc: DccKind | None = None
    method: NonEmptyString | None = None
    idempotency_key: NonEmptyString | None = None
    checkpoint_ref: NonEmptyString | None = None
    duration_ms: NonNegativeInt | None = None
    outcome: AuditOutcome | None = None
    error_code: AnyInt | None = None
    data: JsonObject | None = None
    """What is specific to one kind; redacted like the rest of the line."""

    @model_validator(mode="after")
    def _rpc_call_is_complete(self) -> AuditEntry:
        if self.error_code is not None and self.outcome != "error":
            raise ValueError("a line with an error_code has outcome error")
        if self.kind == "rpc_call":
            missing = [field for field in RPC_CALL_FIELDS if getattr(self, field) is None]
            if missing:
                raise ValueError(f"an rpc_call line needs {', '.join(missing)}")
        return self
