"""The sidecar JSON-RPC 2.0 protocol (spec section 6). Mirrors rpc_protocol.v1.json definition
for definition."""

from __future__ import annotations

from enum import IntEnum
from typing import Annotated, ClassVar, Literal

from pydantic import Field, model_validator

from ._base import (
    AnyInt,
    ContractModel,
    FrameRange,
    JsonObject,
    JsonValue,
    NonEmptyString,
    NonNegativeInt,
    PositiveInt,
    Timestamp,
)


class ErrorCode(IntEnum):
    """Every code a sidecar may return: JSON-RPC 2.0's own plus -32001 to -32008 (section 6.5)."""

    PARSE_ERROR = -32700
    INVALID_REQUEST = -32600
    METHOD_NOT_FOUND = -32601
    INVALID_PARAMS = -32602
    INTERNAL_ERROR = -32603
    DCC_SCENE_ERROR = -32001
    VALIDATION_FAILED = -32002
    COOK_TIMEOUT = -32003
    ROLLBACK_FAILED = -32004
    BUSY_LOCKED = -32005
    IDEMPOTENCY_HIT = -32006
    VRAM_OOM = -32007
    DEPENDENCY_MISSING = -32008


ErrorCodeValue = Literal[
    -32700, -32600, -32601, -32602, -32603,
    -32001, -32002, -32003, -32004, -32005, -32006, -32007, -32008,
]  # fmt: skip

JsonRpcId = str | AnyInt
SidecarDcc = Literal["houdini", "blender", "nuke", "usd", "comfyui", "mock"]
SublayerPosition = Literal["strongest", "weakest"]
CheckpointAction = Literal["create", "rollback", "list"]
WorkerStatus = Literal["warm", "busy"]


class Meta(ContractModel):
    trace_id: NonEmptyString
    session_id: NonEmptyString
    idempotency_key: NonEmptyString
    timeout_ms: PositiveInt
    auth_token: NonEmptyString | None = None


# --- scene.mutate ops (section 6.2.1) ---


class SetParamOp(ContractModel):
    nullable: ClassVar[frozenset[str]] = frozenset({"value"})

    op: Literal["set_param"]
    target: NonEmptyString
    param: NonEmptyString
    value: JsonValue


class CreateNodeOp(ContractModel):
    op: Literal["create_node"]
    parent: NonEmptyString
    node_type: NonEmptyString
    name: NonEmptyString
    params: JsonObject | None = None


class DeleteNodeOp(ContractModel):
    op: Literal["delete_node"]
    target: NonEmptyString


class ConnectOp(ContractModel):
    op: Literal["connect"]
    from_: NonEmptyString = Field(alias="from")
    from_output: NonNegativeInt
    to: NonEmptyString
    to_input: NonNegativeInt


class AddSublayerOp(ContractModel):
    op: Literal["add_sublayer"]
    layer_uri: NonEmptyString
    position: SublayerPosition


class ReplaceSublayerOp(ContractModel):
    """One layer put where another is among the stage's sublayers (ADR-038)."""

    op: Literal["replace_sublayer"]
    layer_uri: NonEmptyString
    with_layer_uri: NonEmptyString


class ExportOp(ContractModel):
    op: Literal["export"]
    target: NonEmptyString
    output_uri: NonEmptyString
    frame_range: FrameRange | None = None


class CookOrRenderOp(ContractModel):
    op: Literal["cook_or_render"]
    target: NonEmptyString
    frame_range: FrameRange | None = None
    preview: bool | None = None


class WorkflowPatch(ContractModel):
    nullable: ClassVar[frozenset[str]] = frozenset({"value"})

    node_id: NonEmptyString
    input: NonEmptyString
    value: JsonValue


class QueueWorkflowOp(ContractModel):
    op: Literal["queue_workflow"]
    workflow_uri: NonEmptyString
    patches: list[WorkflowPatch] | None = None
    input_plates: dict[str, NonEmptyString] | None = None


class FreeVramOp(ContractModel):
    op: Literal["free_vram"]
    unload_models: bool | None = None
    free_memory: bool | None = None


MutateOp = Annotated[
    SetParamOp
    | CreateNodeOp
    | DeleteNodeOp
    | ConnectOp
    | AddSublayerOp
    | ReplaceSublayerOp
    | ExportOp
    | CookOrRenderOp
    | QueueWorkflowOp
    | FreeVramOp,
    Field(discriminator="op"),
]

# --- params and results (section 6.2) ---


class SceneOpenParams(ContractModel):
    meta: Meta
    workfile: NonEmptyString
    read_only: bool | None = None
    reset_checkpoints: bool | None = None


class SceneOpenResult(ContractModel):
    nullable: ClassVar[frozenset[str]] = frozenset({"active_checkpoint_ref"})

    workfile: NonEmptyString
    loaded: Literal[True]
    dcc: SidecarDcc
    active_checkpoint_ref: NonEmptyString | None


class SceneInspectParams(ContractModel):
    meta: Meta
    target: NonEmptyString
    query: str | None = None
    depth: NonNegativeInt | None = None
    limit: PositiveInt | None = None
    fields: list[NonEmptyString] | None = None


class SceneInspectResult(ContractModel):
    workfile: NonEmptyString
    dirty: bool
    truncated: bool
    total_matched: NonNegativeInt
    items: list[JsonObject]


class SceneMutateParams(ContractModel):
    meta: Meta
    auto_checkpoint: bool | None = None
    dry_run: bool | None = None
    ops: Annotated[list[MutateOp], Field(min_length=1)]


class SceneMutateResult(ContractModel):
    nullable: ClassVar[frozenset[str]] = frozenset({"checkpoint_ref"})

    applied_ops: NonNegativeInt
    checkpoint_ref: NonEmptyString | None
    diff_summary: str
    outputs: list[JsonObject]


class SceneValidateParams(ContractModel):
    meta: Meta
    rules: Annotated[list[NonEmptyString], Field(min_length=1)]
    expected: JsonObject | None = None


class ValidationIssue(ContractModel):
    rule: NonEmptyString
    severity: NonEmptyString
    target: str
    code: NonEmptyString
    detail: str


class SceneValidateResult(ContractModel):
    """A result is a pass: a failed rule is answered with ``-32002``, its issues in
    ``error.data.issues`` (section 6.7)."""

    passed: Literal[True]
    issues: Annotated[list[ValidationIssue], Field(max_length=0)]


class SceneCheckpointParams(ContractModel):
    meta: Meta
    action: CheckpointAction
    checkpoint_ref: NonEmptyString | None = None


class CheckpointSummary(ContractModel):
    checkpoint_ref: NonEmptyString
    created_at: Timestamp
    verified: bool


class SceneCheckpointResult(ContractModel):
    """``checkpoints`` (oldest first) is present on action ``list`` only."""

    nullable: ClassVar[frozenset[str]] = frozenset({"checkpoint_ref"})

    checkpoint_ref: NonEmptyString | None
    restored: bool
    workfile: NonEmptyString
    checkpoints: list[CheckpointSummary] | None = None


class WorkerPingParams(ContractModel):
    meta: Meta


class WorkerPingResult(ContractModel):
    nullable: ClassVar[frozenset[str]] = frozenset({"active_task_id"})

    status: WorkerStatus
    version: NonEmptyString
    pid: NonNegativeInt
    active_task_id: NonEmptyString | None
    vram_free_mb: NonNegativeInt | None = None
    vram_total_mb: NonNegativeInt | None = None


class WorkerCancelParams(ContractModel):
    meta: Meta
    task_id: NonEmptyString


class WorkerCancelResult(ContractModel):
    task_id: NonEmptyString
    cancelled: bool


class WorkerProgressParams(ContractModel):
    task_id: NonEmptyString
    percent: Annotated[float, Field(ge=0, le=100)]
    frame_or_step: AnyInt
    message: str


# --- wire messages ---


class SceneOpenRequest(ContractModel):
    jsonrpc: Literal["2.0"]
    id: JsonRpcId
    method: Literal["scene.open"]
    params: SceneOpenParams


class SceneInspectRequest(ContractModel):
    jsonrpc: Literal["2.0"]
    id: JsonRpcId
    method: Literal["scene.inspect"]
    params: SceneInspectParams


class SceneMutateRequest(ContractModel):
    jsonrpc: Literal["2.0"]
    id: JsonRpcId
    method: Literal["scene.mutate"]
    params: SceneMutateParams


class SceneValidateRequest(ContractModel):
    jsonrpc: Literal["2.0"]
    id: JsonRpcId
    method: Literal["scene.validate"]
    params: SceneValidateParams


class SceneCheckpointRequest(ContractModel):
    jsonrpc: Literal["2.0"]
    id: JsonRpcId
    method: Literal["scene.checkpoint"]
    params: SceneCheckpointParams


class WorkerPingRequest(ContractModel):
    jsonrpc: Literal["2.0"]
    id: JsonRpcId
    method: Literal["worker.ping"]
    params: WorkerPingParams


class WorkerCancelRequest(ContractModel):
    jsonrpc: Literal["2.0"]
    id: JsonRpcId
    method: Literal["worker.cancel"]
    params: WorkerCancelParams


JsonRpcRequest = Annotated[
    SceneOpenRequest
    | SceneInspectRequest
    | SceneMutateRequest
    | SceneValidateRequest
    | SceneCheckpointRequest
    | WorkerPingRequest
    | WorkerCancelRequest,
    Field(discriminator="method"),
]

REQUEST_METHODS = (
    "scene.open",
    "scene.inspect",
    "scene.mutate",
    "scene.validate",
    "scene.checkpoint",
    "worker.ping",
    "worker.cancel",
)
"""The seven request methods. worker.progress is a notification, not a request."""

PARAMS_MODELS: dict[str, type[ContractModel]] = {
    "scene.open": SceneOpenParams,
    "scene.inspect": SceneInspectParams,
    "scene.mutate": SceneMutateParams,
    "scene.validate": SceneValidateParams,
    "scene.checkpoint": SceneCheckpointParams,
    "worker.ping": WorkerPingParams,
    "worker.cancel": WorkerCancelParams,
}

RESULT_MODELS: dict[str, type[ContractModel]] = {
    "scene.open": SceneOpenResult,
    "scene.inspect": SceneInspectResult,
    "scene.mutate": SceneMutateResult,
    "scene.validate": SceneValidateResult,
    "scene.checkpoint": SceneCheckpointResult,
    "worker.ping": WorkerPingResult,
    "worker.cancel": WorkerCancelResult,
}


class WorkerProgressNotification(ContractModel):
    jsonrpc: Literal["2.0"]
    method: Literal["worker.progress"]
    params: WorkerProgressParams


class IdempotencyHitData(ContractModel):
    idempotency_key: NonEmptyString
    cached_result: JsonObject


class RpcErrorObject(ContractModel):
    """``message`` is the code's name; ``data.detail``, when present, is a machine-readable
    token (e.g. ``PATH_OUTSIDE_SANDBOX``)."""

    code: ErrorCodeValue
    message: NonEmptyString
    data: JsonObject | None = None

    @model_validator(mode="after")
    def _data_matches_code(self) -> RpcErrorObject:
        detail = (self.data or {}).get("detail", "-")
        if not isinstance(detail, str) or not detail:
            raise ValueError("data.detail must be a non-empty string")
        if self.message != ErrorCode(self.code).name:
            raise ValueError("message must be the code's name")
        if self.code == ErrorCode.IDEMPOTENCY_HIT:
            # ADR-010: the cached response rides in error.data.cached_result.
            IdempotencyHitData.model_validate(self.data)
        return self


class JsonRpcSuccessResponse(ContractModel):
    nullable: ClassVar[frozenset[str]] = frozenset({"result"})

    jsonrpc: Literal["2.0"]
    id: JsonRpcId
    result: JsonValue


class JsonRpcErrorResponse(ContractModel):
    """Never carries ``result`` (ADR-010). ``id`` is null only when the request's id could not
    be read."""

    nullable: ClassVar[frozenset[str]] = frozenset({"id"})

    jsonrpc: Literal["2.0"]
    id: JsonRpcId | None
    error: RpcErrorObject


JsonRpcResponse = JsonRpcSuccessResponse | JsonRpcErrorResponse
JsonRpcMessage = JsonRpcRequest | WorkerProgressNotification | JsonRpcResponse
