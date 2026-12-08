"""PiDccAppState v1 (spec section 4). Mirrors app_state.v1.json definition for definition."""

from __future__ import annotations

from typing import Annotated, ClassVar, Literal

from pydantic import Field, StringConstraints, model_validator

from ._base import (
    ContractModel,
    FrameRange,
    NonEmptyString,
    NonNegativeInt,
    PositiveInt,
    Timestamp,
)
from .schemas import pattern_of

MAX_CHECKPOINTS = 10
MAX_PROCESSED_KEYS = 200

DccKind = Literal["houdini", "blender", "nuke", "usd", "comfyui"]
SidecarStatus = Literal["warm", "busy", "crashed", "stopped"]
CheckpointKind = Literal["hip", "blend", "nk", "usd_anon_layer", "comfy_workflow_json"]
InFlightKind = Literal["cook", "render", "export", "generate", "a2a_delegation"]
InFlightStatus = Literal["running", "awaiting_approval", "stalled"]
ProcessedKeyStatus = Literal["completed", "failed", "skipped"]
ComfyUiBackendMode = Literal["local", "remote_serverless"]


class Lease(ContractModel):
    owner_id: NonEmptyString
    acquired_at: Timestamp
    heartbeat_at: Timestamp
    ttl_sec: PositiveInt


class PipelineTarget(ContractModel):
    show: NonEmptyString
    sequence: NonEmptyString
    shot: NonEmptyString
    department: NonEmptyString
    workfile: NonEmptyString
    frame_range: FrameRange


class Sidecar(ContractModel):
    nullable: ClassVar[frozenset[str]] = frozenset({"pid"})

    endpoint: Annotated[
        str,
        StringConstraints(
            pattern=pattern_of("app_state.v1.json", "Sidecar", "properties", "endpoint")
        ),
    ]
    pid: NonNegativeInt | None
    status: SidecarStatus
    last_ping_at: Timestamp


class Checkpoint(ContractModel):
    checkpoint_id: NonEmptyString
    kind: CheckpointKind
    ref: NonEmptyString
    created_at: Timestamp
    verified: bool


class InFlightTask(ContractModel):
    task_id: NonEmptyString
    trace_id: NonEmptyString
    kind: InFlightKind
    started_at: Timestamp
    timeout_sec: PositiveInt
    status: InFlightStatus


class ProcessedKey(ContractModel):
    status: ProcessedKeyStatus
    artifact_uri: NonEmptyString | None = None
    completed_at: Timestamp


class HoudiniContext(ContractModel):
    kind: Literal["houdini"]
    hip_dirty: bool
    active_rop_nodes: list[str]
    manual_cook_mode: bool
    last_cache_uri: str | None = None


class BlenderContext(ContractModel):
    kind: Literal["blender"]
    blend_dirty: bool
    active_scene: str
    view_layer: str
    export_collections: list[str]
    camera_obj: str


class NukeContext(ContractModel):
    kind: Literal["nuke"]
    nk_dirty: bool
    read_node_versions: dict[str, str]
    expected_aovs: list[str]
    write_node: str
    slapcomp_uri: str | None = None


class UsdContext(ContractModel):
    kind: Literal["usd"]
    root_layer_uri: str
    anon_edit_layer_id: str | None = None
    sublayer_stack: list[str]
    dirty_prims: list[str]
    validation_report_uri: str | None = None


class ComfyUiContext(ContractModel):
    kind: Literal["comfyui"]
    backend_mode: ComfyUiBackendMode
    server_url: str
    workflow_template_uri: str
    active_prompt_id: str | None = None
    loaded_models: list[str]
    vram_free_mb: NonNegativeInt | None = None
    # Capped at 2^53-1: a larger seed does not survive JSON in the control plane (OQ-005).
    last_seed: NonNegativeInt | None = None
    last_output_uris: list[str]
    ocio_config_uri: str | None = None
    ocio_config_hash: str | None = None
    input_colorspace: str | None = None
    output_colorspace: str | None = None
    auto_free_vram: bool


DccContext = Annotated[
    HoudiniContext | BlenderContext | NukeContext | UsdContext | ComfyUiContext,
    Field(discriminator="kind"),
]


class PiDccAppState(ContractModel):
    schema_version: Literal["1.0"]
    session_id: NonEmptyString
    dcc: DccKind
    lease: Lease
    pipeline_target: PipelineTarget
    sidecar: Sidecar
    checkpoints: Annotated[list[Checkpoint], Field(max_length=MAX_CHECKPOINTS)]
    in_flight: list[InFlightTask]
    processed_keys: Annotated[dict[str, ProcessedKey], Field(max_length=MAX_PROCESSED_KEYS)]
    dcc_context: DccContext

    @model_validator(mode="after")
    def _context_matches_dcc(self) -> PiDccAppState:
        if self.dcc_context.kind != self.dcc:
            # No values in the message: a validator's message can reach a -32602 response.
            raise ValueError("dcc_context.kind does not match dcc")
        return self
