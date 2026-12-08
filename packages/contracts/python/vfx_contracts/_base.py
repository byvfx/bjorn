"""Shared building blocks for the pydantic models.

The models validate exactly what the JSON Schemas and the zod models validate, so each default
of pydantic that would differ is switched off here:

- ``strict``: no coercion (``"5"`` is not an integer, ``1`` is not a boolean).
- ``extra="forbid"``: an undocumented field is an error.
- an optional field may be absent but not ``null``, unless the model lists it in ``nullable``.
- an integer may arrive as an integral float (``1001.0``): JSON has one number type, and the
  other validators accept it.
- a number inside an open JSON value is bounded like every declared integer.
"""

from __future__ import annotations

import math
from typing import Annotated, Any, ClassVar

import pydantic
from pydantic import (
    AfterValidator,
    BaseModel,
    BeforeValidator,
    ConfigDict,
    Field,
    StringConstraints,
    model_serializer,
    model_validator,
)

from .schemas import pattern_of

MAX_SAFE_INT = 2**53 - 1
"""The largest integer the TypeScript control plane carries through JSON unchanged."""


def _integral_float_to_int(value: Any) -> Any:
    if isinstance(value, float) and value.is_integer():
        return int(value)
    return value


_INT = BeforeValidator(_integral_float_to_int)
NonNegativeInt = Annotated[int, _INT, Field(ge=0, le=MAX_SAFE_INT)]
PositiveInt = Annotated[int, _INT, Field(ge=1, le=MAX_SAFE_INT)]
AnyInt = Annotated[int, _INT, Field(ge=-MAX_SAFE_INT, le=MAX_SAFE_INT)]

NonEmptyString = Annotated[str, StringConstraints(min_length=1)]
Timestamp = Annotated[
    str, StringConstraints(pattern=pattern_of("event_envelope.v1.json", "Timestamp"))
]

FrameRange = Annotated[list[AnyInt], Field(min_length=2, max_length=2)]
"""``[first_frame, last_frame]``. A list, since strict mode takes a tuple only from a tuple."""


def _numbers_within_safe_range(value: Any) -> Any:
    """Refuse a number past ±(2^53 − 1) at any depth of a JSON value.

    A loop, not recursion: the depth is the sender's choice. The message names no value, since
    it can reach a ``-32602`` answer. ``inf`` and ``nan`` pass: they are not JSON, no document
    on the wire holds one, and the sidecar server sends one in a result as ``null``.
    """
    pending = [value]
    while pending:
        item = pending.pop()
        if isinstance(item, dict):
            pending.extend(item.values())
        elif isinstance(item, list):
            pending.extend(item)
        elif isinstance(item, bool) or (isinstance(item, float) and not math.isfinite(item)):
            continue
        elif isinstance(item, int | float) and not -MAX_SAFE_INT <= item <= MAX_SAFE_INT:
            raise ValueError("a number is outside the range of -(2^53 - 1) to 2^53 - 1")
    return value


_SAFE_NUMBERS = AfterValidator(_numbers_within_safe_range)

JsonValue = Annotated[pydantic.JsonValue, _SAFE_NUMBERS]
"""Any JSON value. A number at any depth is within ±(2^53 − 1), so TypeScript and Python read
the same number (OQ-005)."""

JsonObject = Annotated[dict[str, pydantic.JsonValue], _SAFE_NUMBERS]
"""An open JSON object: any keys, each value a ``JsonValue``."""


class ContractModel(BaseModel):
    # hide_input_in_errors: a ValidationError that reaches a log must not carry the values it
    # refused (params may hold meta.auth_token).
    model_config = ConfigDict(strict=True, extra="forbid", hide_input_in_errors=True)

    nullable: ClassVar[frozenset[str]] = frozenset()
    """The fields whose value may be ``null`` on the wire."""

    @model_validator(mode="before")
    @classmethod
    def _null_only_where_nullable(cls, data: Any) -> Any:
        if isinstance(data, dict):
            for key, value in data.items():
                if value is None and key not in cls.nullable:
                    raise ValueError(f"{key}: null is not allowed (leave the field out)")
        return data

    @model_serializer(mode="wrap")
    def _leave_out_absent(self, handler: Any) -> dict[str, Any]:
        data = handler(self)
        return {k: v for k, v in data.items() if v is not None or k in self.nullable}

    def to_wire(self) -> dict[str, Any]:
        """The JSON object that goes on the wire: aliases applied, absent fields left out."""
        return self.model_dump(mode="json", by_alias=True)
