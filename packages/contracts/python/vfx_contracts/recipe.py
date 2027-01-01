"""A recipes/*.yaml file (spec sections 5.8 and 5.9), read as JSON after YAML parsing. Mirrors
recipe.v1.json definition for definition."""

from __future__ import annotations

from typing import Annotated, Literal

from pydantic import StringConstraints, model_validator

from ._base import ContractModel, FrameRange, NonEmptyString
from .event_envelope import ContentFlags, RoutingPolicy, Subject
from .schemas import pattern_of

__all__ = [
    "ContentFlags",
    "OneLine",
    "ParameterType",
    "Recipe",
    "RecipeGovernance",
    "RecipeParameter",
    "RoutingPolicy",
    "Subject",
    "Token",
]

_FILE = "recipe.v1.json"

Token = Annotated[str, StringConstraints(pattern=pattern_of(_FILE, "Token"))]
OneLine = Annotated[str, StringConstraints(pattern=pattern_of(_FILE, "OneLine"))]
ParameterType = Literal["string", "int_pair"]


class RecipeParameter(ContractModel):
    type: ParameterType
    required: bool | None = None
    default: str | FrameRange | None = None
    #: One line for whoever fills it in, a person or a model (ADR-050).
    description: OneLine | None = None

    @model_validator(mode="after")
    def _default_is_of_the_type(self) -> RecipeParameter:
        if self.default is None:
            return self
        if isinstance(self.default, str) != (self.type == "string"):
            raise ValueError("default must be of the parameter's type")
        if self.required is True:
            raise ValueError("a required parameter has no default")
        return self


class RecipeGovernance(ContractModel):
    auth_scope: list[NonEmptyString]
    requires_approval: bool
    routing_policy: RoutingPolicy
    content_flags: ContentFlags


class Recipe(ContractModel):
    schema_version: Literal["1.0"]
    name: Token
    description: NonEmptyString
    target_agent: Token
    topic: Subject
    parameters: dict[Token, RecipeParameter]
    instructions: NonEmptyString
    validation_rules: list[NonEmptyString]
    governance: RecipeGovernance
