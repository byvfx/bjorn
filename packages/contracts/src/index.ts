// @vfx-harness/contracts: the zod models and JSON Schema validators for the three v1 contracts.
import type { z } from "zod";
import * as agentsConfig from "./agents_config.ts";
import * as appState from "./app_state.ts";
import * as auditEntry from "./audit_entry.ts";
import * as common from "./common.ts";
import type { SchemaFile } from "./common.ts";
import * as eventEnvelope from "./event_envelope.ts";
import * as harnessControl from "./harness_control.ts";
import * as pathMap from "./path_map.ts";
import * as recipe from "./recipe.ts";
import * as rpcProtocol from "./rpc_protocol.ts";
import * as shotRecord from "./shot_record.ts";

export {
  AgentEntry,
  AgentsConfig,
  HANDOFF_EVENT_PARAMETERS,
  Handoff,
  HandoffRecipe,
  LlmRef,
  WORKFILE_PLACEHOLDERS,
  WorkfileTemplate,
} from "./agents_config.ts";
export * from "./app_state.ts";
export * from "./audit_entry.ts";
export * from "./common.ts";
export * from "./event_envelope.ts";
export {
  CONTROL_ERRORS,
  CONTROL_SUBJECT_PREFIX,
  ControlError,
  ControlErrorData,
  ControlTarget,
  PingOutcome,
  RequestId,
  Verb,
  Worker,
  WorkersReply,
  WorkersRequest,
} from "./harness_control.ts";
export {
  DEFAULT_PUBLISH_PREFIXES,
  LogicalUri,
  PathMap,
  Platform,
  RootMounts,
} from "./path_map.ts";
export {
  ParameterType,
  Recipe,
  RecipeGovernance,
  RecipeParameter,
} from "./recipe.ts";
export * from "./rpc_protocol.ts";
export * from "./schemas.ts";
export {
  Camera,
  CameraMove,
  CameraSource,
  Gate,
  GeometryNeed,
  Input,
  Inputs,
  PathSegment,
  Millimetres,
  ShotRecord,
  ShotType,
  Size,
  Suggestion,
} from "./shot_record.ts";

const { NonEmptyString, Timestamp, FrameRange, JsonValue, JsonObject } = common;

/**
 * The zod model for every definition in every schema file, under the definition's own name.
 * tests/contract checks that the two sets of names are the same.
 */
export const MODEL_REGISTRY: Record<SchemaFile, Record<string, z.ZodType>> = {
  "event_envelope.v1.json": {
    NonEmptyString,
    Timestamp,
    JsonValue,
    JsonObject,
    Subject: eventEnvelope.Subject,
    RoutingMode: eventEnvelope.RoutingMode,
    RoutingPolicy: eventEnvelope.RoutingPolicy,
    ContentFlags: eventEnvelope.ContentFlags,
    Routing: eventEnvelope.Routing,
    Trace: eventEnvelope.Trace,
    Durability: eventEnvelope.Durability,
    Pipeline: eventEnvelope.Pipeline,
    Governance: eventEnvelope.Governance,
    A2ATaskState: eventEnvelope.A2ATaskState,
    A2ATaskPayload: eventEnvelope.A2ATaskPayload,
    ApprovalGatePayload: eventEnvelope.ApprovalGatePayload,
    EventEnvelope: eventEnvelope.EventEnvelope,
  },
  "app_state.v1.json": {
    NonEmptyString,
    Timestamp,
    FrameRange,
    DccKind: appState.DccKind,
    Lease: appState.Lease,
    PipelineTarget: appState.PipelineTarget,
    SidecarStatus: appState.SidecarStatus,
    Sidecar: appState.Sidecar,
    CheckpointKind: appState.CheckpointKind,
    Checkpoint: appState.Checkpoint,
    InFlightKind: appState.InFlightKind,
    InFlightStatus: appState.InFlightStatus,
    InFlightTask: appState.InFlightTask,
    ProcessedKeyStatus: appState.ProcessedKeyStatus,
    ProcessedKey: appState.ProcessedKey,
    HoudiniContext: appState.HoudiniContext,
    BlenderContext: appState.BlenderContext,
    NukeContext: appState.NukeContext,
    UsdContext: appState.UsdContext,
    ComfyUiBackendMode: appState.ComfyUiBackendMode,
    ComfyUiContext: appState.ComfyUiContext,
    DccContext: appState.DccContext,
    PiDccAppState: appState.PiDccAppState,
  },
  "rpc_protocol.v1.json": {
    NonEmptyString,
    Timestamp,
    FrameRange,
    JsonValue,
    JsonObject,
    JsonRpcId: rpcProtocol.JsonRpcId,
    SidecarDcc: rpcProtocol.SidecarDcc,
    Meta: rpcProtocol.Meta,
    SetParamOp: rpcProtocol.SetParamOp,
    CreateNodeOp: rpcProtocol.CreateNodeOp,
    DeleteNodeOp: rpcProtocol.DeleteNodeOp,
    ConnectOp: rpcProtocol.ConnectOp,
    SublayerPosition: rpcProtocol.SublayerPosition,
    AddSublayerOp: rpcProtocol.AddSublayerOp,
    ReplaceSublayerOp: rpcProtocol.ReplaceSublayerOp,
    ExportOp: rpcProtocol.ExportOp,
    CookOrRenderOp: rpcProtocol.CookOrRenderOp,
    WorkflowPatch: rpcProtocol.WorkflowPatch,
    QueueWorkflowOp: rpcProtocol.QueueWorkflowOp,
    FreeVramOp: rpcProtocol.FreeVramOp,
    MutateOp: rpcProtocol.MutateOp,
    SceneOpenParams: rpcProtocol.SceneOpenParams,
    SceneOpenResult: rpcProtocol.SceneOpenResult,
    SceneInspectParams: rpcProtocol.SceneInspectParams,
    SceneInspectResult: rpcProtocol.SceneInspectResult,
    SceneMutateParams: rpcProtocol.SceneMutateParams,
    SceneMutateResult: rpcProtocol.SceneMutateResult,
    SceneValidateParams: rpcProtocol.SceneValidateParams,
    ValidationIssue: rpcProtocol.ValidationIssue,
    SceneValidateResult: rpcProtocol.SceneValidateResult,
    CheckpointAction: rpcProtocol.CheckpointAction,
    SceneCheckpointParams: rpcProtocol.SceneCheckpointParams,
    CheckpointSummary: rpcProtocol.CheckpointSummary,
    SceneCheckpointResult: rpcProtocol.SceneCheckpointResult,
    WorkerPingParams: rpcProtocol.WorkerPingParams,
    WorkerStatus: rpcProtocol.WorkerStatus,
    WorkerPingResult: rpcProtocol.WorkerPingResult,
    WorkerCancelParams: rpcProtocol.WorkerCancelParams,
    WorkerCancelResult: rpcProtocol.WorkerCancelResult,
    WorkerProgressParams: rpcProtocol.WorkerProgressParams,
    SceneOpenRequest: rpcProtocol.SceneOpenRequest,
    SceneInspectRequest: rpcProtocol.SceneInspectRequest,
    SceneMutateRequest: rpcProtocol.SceneMutateRequest,
    SceneValidateRequest: rpcProtocol.SceneValidateRequest,
    SceneCheckpointRequest: rpcProtocol.SceneCheckpointRequest,
    WorkerPingRequest: rpcProtocol.WorkerPingRequest,
    WorkerCancelRequest: rpcProtocol.WorkerCancelRequest,
    JsonRpcRequest: rpcProtocol.JsonRpcRequest,
    WorkerProgressNotification: rpcProtocol.WorkerProgressNotification,
    ErrorCode: rpcProtocol.ErrorCode,
    IdempotencyHitData: rpcProtocol.IdempotencyHitData,
    RpcErrorObject: rpcProtocol.RpcErrorObject,
    JsonRpcSuccessResponse: rpcProtocol.JsonRpcSuccessResponse,
    JsonRpcErrorResponse: rpcProtocol.JsonRpcErrorResponse,
    JsonRpcResponse: rpcProtocol.JsonRpcResponse,
    JsonRpcMessage: rpcProtocol.JsonRpcMessage,
  },
  "agents_config.v1.json": {
    NonEmptyString,
    Token: agentsConfig.Token,
    DccKind: appState.DccKind,
    FrameRange,
    WorkfileTemplate: agentsConfig.WorkfileTemplate,
    LlmRef: agentsConfig.LlmRef,
    HandoffRecipe: agentsConfig.HandoffRecipe,
    Handoff: agentsConfig.Handoff,
    AgentEntry: agentsConfig.AgentEntry,
    AgentsConfig: agentsConfig.AgentsConfig,
  },
  "path_map.v1.json": {
    NonEmptyString,
    Token: pathMap.Token,
    Platform: pathMap.Platform,
    LogicalUri: pathMap.LogicalUri,
    RootMounts: pathMap.RootMounts,
    PathMap: pathMap.PathMap,
  },
  "audit_entry.v1.json": {
    NonEmptyString,
    Timestamp,
    JsonValue,
    JsonObject,
    DccKind: appState.DccKind,
    AuditKind: auditEntry.AuditKind,
    AuditLevel: auditEntry.AuditLevel,
    AuditOutcome: auditEntry.AuditOutcome,
    AuditEntry: auditEntry.AuditEntry,
  },
  "recipe.v1.json": {
    NonEmptyString,
    Token: recipe.Token,
    OneLine: recipe.OneLine,
    Subject: eventEnvelope.Subject,
    FrameRange,
    RoutingPolicy: eventEnvelope.RoutingPolicy,
    ContentFlags: eventEnvelope.ContentFlags,
    ParameterType: recipe.ParameterType,
    RecipeParameter: recipe.RecipeParameter,
    RecipeGovernance: recipe.RecipeGovernance,
    Recipe: recipe.Recipe,
  },
  "harness_control.v1.json": {
    NonEmptyString,
    Timestamp,
    DccKind: appState.DccKind,
    SidecarStatus: appState.SidecarStatus,
    Sidecar: appState.Sidecar,
    Verb: harnessControl.Verb,
    RequestId: harnessControl.RequestId,
    ControlTarget: harnessControl.ControlTarget,
    WorkersRequest: harnessControl.WorkersRequest,
    PingOutcome: harnessControl.PingOutcome,
    Worker: harnessControl.Worker,
    ControlErrorData: harnessControl.ControlErrorData,
    ControlError: harnessControl.ControlError,
    WorkersReply: harnessControl.WorkersReply,
  },
  "shot_record.v1.json": {
    NonEmptyString,
    Token: shotRecord.Token,
    Timestamp,
    LogicalUri: pathMap.LogicalUri,
    PathSegment: shotRecord.PathSegment,
    FrameRange,
    ContentFlags: eventEnvelope.ContentFlags,
    JsonValue,
    JsonObject,
    Size: shotRecord.Size,
    Millimetres: shotRecord.Millimetres,
    CameraSource: shotRecord.CameraSource,
    Camera: shotRecord.Camera,
    ShotType: shotRecord.ShotType,
    CameraMove: shotRecord.CameraMove,
    GeometryNeed: shotRecord.GeometryNeed,
    Input: shotRecord.Input,
    Inputs: shotRecord.Inputs,
    Suggestion: shotRecord.Suggestion,
    Gate: shotRecord.Gate,
    ShotRecord: shotRecord.ShotRecord,
  },
};

export function validateWithModel(file: SchemaFile, definition: string, data: unknown): boolean {
  const model = MODEL_REGISTRY[file][definition];
  if (!model) throw new Error(`${file}: no model named ${definition}`);
  return model.safeParse(data).success;
}
