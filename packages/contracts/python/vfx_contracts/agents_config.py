"""agents.json v1 (spec sections 5.6, 5.9 and 5.12). Mirrors agents_config.v1.json definition for
definition."""

from __future__ import annotations

from typing import Annotated

from pydantic import AfterValidator, Field, StringConstraints

from ._base import ContractModel, FrameRange, NonEmptyString, PositiveInt
from .app_state import DccKind
from .schemas import pattern_of

_FILE = "agents_config.v1.json"

Token = Annotated[str, StringConstraints(pattern=pattern_of(_FILE, "Token"))]

__all__ = [
    "HANDOFF_EVENT_PARAMETERS",
    "AgentEntry",
    "AgentsConfig",
    "DccKind",
    "Handoff",
    "HandoffRecipe",
    "LlmRef",
    "Token",
    "WorkfileTemplate",
]

WorkfileTemplate = Annotated[str, StringConstraints(pattern=pattern_of(_FILE, "WorkfileTemplate"))]
"""Where an agent's workfile of a shot is (ADR-033): a logical URI or a host path in which
``{{show}}``, ``{{sequence}}`` and ``{{shot}}`` stand for the event's."""


class LlmRef(ContractModel):
    provider: NonEmptyString
    model: NonEmptyString


HANDOFF_EVENT_PARAMETERS = ("show", "sequence", "shot", "artifact_uri")
"""What the finished event gives a handoff's recipe: an entry may not set these itself."""


def _not_given_by_the_event(name: str) -> str:
    if name in HANDOFF_EVENT_PARAMETERS:
        raise ValueError("given by the finished event")
    return name


HandoffParameterName = Annotated[Token, AfterValidator(_not_given_by_the_event)]


class HandoffRecipe(ContractModel):
    """The recipe a handoff runs (ADR-029): its path, relative to agents.json, and the values
    of its parameters other than the four the finished event gives."""

    path: NonEmptyString
    parameters: dict[HandoffParameterName, NonEmptyString | FrameRange] | None = None


class Handoff(ContractModel):
    """What the host publishes when an event of this agent completes with an exported artifact
    (spec section 6.9). An object, so a later key can say when it applies."""

    recipe: HandoffRecipe


class AgentEntry(ContractModel):
    dcc: DccKind
    primary_llm: LlmRef
    local_fallback_llm: LlmRef
    local_vlm: LlmRef | None = None
    escalation_llm: LlmRef
    escalate_on: list[Token]
    max_tokens_per_turn: PositiveInt
    max_turns_per_event: PositiveInt
    sidecar_cmd: Annotated[list[NonEmptyString], Field(min_length=1)]
    """The program and its arguments; the supervisor appends the section 6.1 flags."""
    workfile: WorkfileTemplate | None = None
    """ADR-033. The workfile a session of this agent opens when no event of it has named one."""
    handoffs: list[Handoff] | None = None
    """ADR-029. Each is published once per completed event that exported an artifact."""


class AgentsConfig(ContractModel):
    agents: Annotated[dict[Token, AgentEntry], Field(min_length=1)]
