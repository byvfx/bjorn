"""agents.json v1 (spec sections 5.6 and 5.9). Mirrors agents_config.v1.json definition for
definition."""

from __future__ import annotations

from typing import Annotated

from pydantic import Field, StringConstraints

from ._base import ContractModel, NonEmptyString, PositiveInt
from .app_state import DccKind
from .schemas import pattern_of

_FILE = "agents_config.v1.json"

Token = Annotated[str, StringConstraints(pattern=pattern_of(_FILE, "Token"))]

__all__ = ["AgentEntry", "AgentsConfig", "DccKind", "LlmRef", "Token"]


class LlmRef(ContractModel):
    provider: NonEmptyString
    model: NonEmptyString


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


class AgentsConfig(ContractModel):
    agents: Annotated[dict[Token, AgentEntry], Field(min_length=1)]
