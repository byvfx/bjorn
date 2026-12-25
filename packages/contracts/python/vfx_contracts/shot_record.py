"""shot.json v1 (spec sections 6.11 and 6.14, ADR-048): a shot's facts, its camera data and the
tracking gate a person sets. Mirrors shot_record.v1.json definition for definition."""

from __future__ import annotations

from typing import Annotated, Literal

from pydantic import BeforeValidator, Field, StringConstraints, model_validator

from ._base import (
    ContractModel,
    FrameRange,
    JsonObject,
    NonEmptyString,
    NonNegativeInt,
    Timestamp,
)
from .event_envelope import ContentFlags
from .path_map import LogicalUri
from .schemas import pattern_of

__all__ = [
    "Camera",
    "CameraMove",
    "CameraSource",
    "ContentFlags",
    "FrameRange",
    "Gate",
    "GeometryNeed",
    "Input",
    "Inputs",
    "JsonObject",
    "LogicalUri",
    "Millimetres",
    "PathSegment",
    "ShotRecord",
    "ShotType",
    "Size",
    "Suggestion",
    "Token",
]

_FILE = "shot_record.v1.json"


def _integral_float_to_int(value: object) -> object:
    if isinstance(value, float) and value.is_integer():
        return int(value)
    return value


Token = Annotated[str, StringConstraints(pattern=pattern_of(_FILE, "Token"))]
PathSegment = Annotated[str, StringConstraints(pattern=pattern_of(_FILE, "PathSegment"))]
"""A name that is one folder of the record's own path: a segment of a ``LogicalUri``."""
_Pixels = Annotated[int, BeforeValidator(_integral_float_to_int), Field(ge=1, le=1_000_000)]
Size = Annotated[list[_Pixels], Field(min_length=2, max_length=2)]
"""``[width, height]`` of the plate in pixels."""
Millimetres = Annotated[float, Field(gt=0, le=100_000)]
"""A length in millimetres: a focal length or a sensor's side."""
CameraSource = Literal[
    "camera_report", "exr_header", "delivered_camera", "lens_grid", "person", "estimate"
]
ShotType = Literal["cg_addition", "full_cg", "2_5d", "other"]
CameraMove = Literal["locked_off", "nodal", "pan_tilt", "free", "other"]
GeometryNeed = Literal["supplied", "to_build", "not_needed"]


class Camera(ContractModel):
    lens_mm: Millimetres | None = None
    sensor_width_mm: Millimetres | None = None
    sensor_height_mm: Millimetres | None = None
    pixel_aspect: Annotated[float, Field(gt=0, le=10)] | None = None
    """Width over height of one pixel: 2 for a 2x anamorphic plate read unsqueezed."""
    source: CameraSource | None = None


class Input(ContractModel):
    """Something the shot has. Present means it is there; ``uri`` says where, when known."""

    uri: LogicalUri | None = None
    note: NonEmptyString | None = None


class Inputs(ContractModel):
    """An input left out is one the shot does not have."""

    plate: Input | None = None
    lens_grid: Input | None = None
    survey: Input | None = None
    set_photos: Input | None = None
    scan: Input | None = None
    geometry: Input | None = None


class Suggestion(ContractModel):
    """What a tool measured and suggests: shown beside the person's choice, never in its place."""

    shot_type: ShotType | None = None
    camera_move: CameraMove | None = None
    geometry: GeometryNeed | None = None
    by: Token
    at: Timestamp
    evidence: Annotated[JsonObject, Field(min_length=1)] | None = None

    @model_validator(mode="after")
    def _suggests_something(self) -> Suggestion:
        if not self.model_fields_set - {"by", "at"}:
            raise ValueError("a suggestion holds a choice or its evidence")
        return self


class Gate(ContractModel):
    set_by: NonEmptyString
    set_at: Timestamp
    shot_type: ShotType
    camera_move: CameraMove
    zoom: bool | None = None
    """The focal length changes during the shot. Left out: it does not."""
    geometry: GeometryNeed
    inputs: Inputs
    note: NonEmptyString | None = None

    @model_validator(mode="after")
    def _other_has_a_note(self) -> Gate:
        if "other" in (self.shot_type, self.camera_move) and self.note is None:
            raise ValueError("a choice of other needs a note")
        return self


class ShotRecord(ContractModel):
    show: PathSegment
    sequence: PathSegment
    shot: PathSegment
    frames: FrameRange
    """The first and the last frame, handles included."""
    handles: NonNegativeInt | None = None
    """How many of ``frames`` at each end are handles. 0: there are none. ``None``: nobody has
    said."""
    fps: Annotated[float, Field(gt=0, le=1000)]
    """Frames a second: 24, 25, 23.976."""
    size: Size
    colour_config: NonEmptyString | None = None
    """The OCIO config, as a path relative to the record or a logical URI."""
    content_flags: ContentFlags | None = None
    """``[]``: a person said that none applies. ``None``: nobody has said, so the shot is treated
    as a flagged one."""
    camera: Camera | None = None
    gate: Gate | None = None
    """``None``: no person has looked at the shot yet, whatever a tool suggested."""
    suggested: Suggestion | None = None
    """A tool's suggestion for the gate, there before a person sets it or after."""

