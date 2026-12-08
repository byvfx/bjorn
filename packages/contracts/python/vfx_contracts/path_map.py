"""path_map.json v1 (spec sections 6.6 and 5.9). Mirrors path_map.v1.json definition for
definition."""

from __future__ import annotations

from typing import Annotated, Literal

from pydantic import Field, StringConstraints, model_validator

from ._base import ContractModel, NonEmptyString
from .schemas import pattern_of

_FILE = "path_map.v1.json"

Token = Annotated[str, StringConstraints(pattern=pattern_of(_FILE, "Token"))]
Platform = Literal["linux", "wsl2", "win32", "remote_serverless"]
LogicalUri = Annotated[str, StringConstraints(pattern=pattern_of(_FILE, "LogicalUri"))]
"""``<root>://<path relative to the root>``."""

DEFAULT_PUBLISH_PREFIXES = ("*/publish/*",)
"""The write-once globs when ``immutable_publish_prefixes`` is absent."""


class RootMounts(ContractModel):
    linux: NonEmptyString | None = None
    wsl2: NonEmptyString | None = None
    win32: NonEmptyString | None = None
    remote_serverless: NonEmptyString | None = None

    @model_validator(mode="after")
    def _names_a_platform(self) -> RootMounts:
        if not self.model_fields_set:
            raise ValueError("a root names at least one platform")
        return self


class PathMap(ContractModel):
    roots: Annotated[dict[Token, RootMounts], Field(min_length=1)]
    allowed_roots: list[LogicalUri] | None = None
    """The jail, as logical URIs. Absent: every root in ``roots``."""
    immutable_publish_prefixes: list[NonEmptyString] | None = None
    """Absent: ``DEFAULT_PUBLISH_PREFIXES``."""
