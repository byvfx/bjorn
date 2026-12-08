"""EventEnvelope v1 (spec section 3), with the A2A task payload (3.1) and the approval gate
payload (3.2). Mirrors event_envelope.v1.json definition for definition."""

from __future__ import annotations

from typing import Annotated, ClassVar, Literal

from pydantic import StringConstraints, model_validator

from ._base import (
    ContractModel,
    JsonObject,
    NonEmptyString,
    NonNegativeInt,
    PositiveInt,
    Timestamp,
)
from .schemas import pattern_of

_FILE = "event_envelope.v1.json"

Subject = Annotated[str, StringConstraints(pattern=pattern_of(_FILE, "Subject"))]
RoutingMode = Literal["pubsub", "a2a_task"]
RoutingPolicy = Literal["local_only", "allow_cloud_escalation"]
ContentFlags = list[
    Annotated[str, StringConstraints(pattern=pattern_of(_FILE, "ContentFlags", "items"))]
]
A2ATaskState = Literal["submitted", "working", "input_required", "completed", "failed"]

APPROVAL_TOPICS = ("workflow.approval_requested", "workflow.approved", "workflow.rejected")
"""The three subjects of the VFX_APPROVALS stream."""
DECISION_TOPICS = ("workflow.approved", "workflow.rejected")
"""The two that record a decision: ``decision_by`` must be set."""


class Routing(ContractModel):
    source_agent: NonEmptyString
    target_agent: NonEmptyString | None = None
    reply_to: NonEmptyString | None = None
    mode: RoutingMode


class Trace(ContractModel):
    """``hop_count > max_hops`` parses on purpose: the router reads such an envelope to
    dead-letter it."""

    trace_id: NonEmptyString
    parent_event_id: NonEmptyString | None = None
    hop_count: NonNegativeInt
    max_hops: PositiveInt


class Durability(ContractModel):
    idempotency_key: NonEmptyString
    session_id: NonEmptyString
    attempt: PositiveInt
    max_attempts: PositiveInt
    backoff_ms: NonNegativeInt
    ttl_sec: PositiveInt


class Pipeline(ContractModel):
    show: NonEmptyString
    sequence: NonEmptyString
    shot: NonEmptyString
    department: NonEmptyString | None = None
    workfile: NonEmptyString | None = None
    checkpoint_ref: NonEmptyString | None = None


class Governance(ContractModel):
    initiator: NonEmptyString
    auth_scope: list[NonEmptyString]
    requires_approval: bool
    routing_policy: RoutingPolicy
    content_flags: ContentFlags


class A2ATaskPayload(ContractModel):
    nullable: ClassVar[frozenset[str]] = frozenset({"result_artifact_uri"})

    task_id: NonEmptyString
    state: A2ATaskState
    goal: NonEmptyString
    constraints: JsonObject
    reply_subject: Subject
    result_artifact_uri: NonEmptyString | None


class ApprovalGatePayload(ContractModel):
    nullable: ClassVar[frozenset[str]] = frozenset({"preview_uri", "decision_by", "reason"})

    approval_id: NonEmptyString
    trace_id: NonEmptyString
    session_id: NonEmptyString
    action_summary: NonEmptyString
    preview_uri: NonEmptyString | None
    content_flags: ContentFlags
    expires_at: Timestamp
    decision_by: NonEmptyString | None
    reason: str | None


class EventEnvelope(ContractModel):
    spec_version: Literal["1.0"]
    event_id: NonEmptyString
    topic: Subject
    timestamp: Timestamp
    routing: Routing
    trace: Trace
    durability: Durability
    pipeline: Pipeline
    governance: Governance
    payload: JsonObject

    @model_validator(mode="after")
    def _payload_matches_topic(self) -> EventEnvelope:
        if self.routing.mode == "a2a_task":
            A2ATaskPayload.model_validate(self.payload)
        if self.topic in APPROVAL_TOPICS:
            ApprovalGatePayload.model_validate(self.payload)
        if self.topic in DECISION_TOPICS and not isinstance(self.payload.get("decision_by"), str):
            raise ValueError("payload.decision_by must be set on an approval decision")
        return self


def effective_routing_policy(governance: Governance) -> RoutingPolicy:
    """Guardrail 5 (ADR-017): any content flag forces ``local_only``, whatever the envelope says.

    Read the policy through this, never from ``governance.routing_policy`` directly.
    """
    return "local_only" if governance.content_flags else governance.routing_policy
