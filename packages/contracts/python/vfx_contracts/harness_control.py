"""``harness workers`` over NATS request/reply (spec sections 5.10 and 5.11, ADR-026, ADR-027). Mirrors
harness_control.v1.json definition for definition."""

from __future__ import annotations

from typing import Annotated, Literal

from pydantic import StringConstraints, model_validator

from ._base import ContractModel, NonEmptyString, NonNegativeInt
from .app_state import DccKind, Sidecar, SidecarStatus
from .schemas import pattern_of

__all__ = [
    "CONTROL_ERRORS",
    "ControlError",
    "ControlErrorData",
    "ControlTarget",
    "DccKind",
    "PingOutcome",
    "RequestId",
    "Sidecar",
    "SidecarStatus",
    "Verb",
    "Worker",
    "WorkersReply",
    "WorkersRequest",
]

_FILE = "harness_control.v1.json"

Verb = Literal["status", "ping", "restart"]
RequestId = Annotated[str, StringConstraints(pattern=pattern_of(_FILE, "RequestId"))]

CONTROL_ERRORS = {"INVALID_PARAMS": -32602, "INTERNAL_ERROR": -32603}
"""JSON-RPC's own codes only, ``message`` the code's name."""


class ControlTarget(ContractModel):
    show: NonEmptyString
    sequence: NonEmptyString
    shot: NonEmptyString


class WorkersRequest(ContractModel):
    spec_version: Literal["1.0"]
    verb: Verb
    request_id: RequestId
    initiator: NonEmptyString
    dcc: DccKind | None = None
    target: ControlTarget | None = None
    session_id: NonEmptyString | None = None

    @model_validator(mode="after")
    def _restart_names_its_worker(self) -> WorkersRequest:
        if self.verb == "restart" and (self.dcc is None or self.target is None):
            raise ValueError("restart needs a dcc and a target")
        return self


class PingOutcome(ContractModel):
    ok: bool
    ms: NonNegativeInt | None = None
    detail: (
        Annotated[str, StringConstraints(pattern=pattern_of(_FILE, "PingOutcome", "properties", "detail"))]
        | None
    ) = None

    @model_validator(mode="after")
    def _ms_or_detail(self) -> PingOutcome:
        if self.ok and (self.ms is None or self.detail is not None):
            raise ValueError("an answered ping has ms and no detail")
        if not self.ok and (self.detail is None or self.ms is not None):
            raise ValueError("an unanswered ping has a detail and no ms")
        return self


class Worker(ContractModel):
    dcc: DccKind
    session_id: NonEmptyString
    sidecar: Sidecar
    halted: bool
    crashes: NonNegativeInt
    ping: PingOutcome | None = None


class ControlErrorData(ContractModel):
    detail: Annotated[
        str,
        StringConstraints(pattern=pattern_of(_FILE, "ControlErrorData", "properties", "detail")),
    ]


class ControlError(ContractModel):
    code: Literal[-32602, -32603]
    message: Literal["INVALID_PARAMS", "INTERNAL_ERROR"]
    data: ControlErrorData | None = None

    @model_validator(mode="after")
    def _message_names_the_code(self) -> ControlError:
        if CONTROL_ERRORS[self.message] != self.code:
            raise ValueError("message must be the code's name")
        return self


class WorkersReply(ContractModel):
    spec_version: Literal["1.0"]
    request_id: RequestId
    orchestrator: NonEmptyString
    target: ControlTarget
    workers: list[Worker] | None = None
    error: ControlError | None = None

    @model_validator(mode="after")
    def _workers_or_error(self) -> WorkersReply:
        if (self.workers is None) == (self.error is None):
            raise ValueError("a reply has workers or an error, not both or neither")
        return self
