// @vfx-harness/contracts: the zod models and JSON Schema validators for the three v1 contracts.
import type { z } from "zod";
import * as appState from "./app_state.ts";
import * as common from "./common.ts";
import type { SchemaFile } from "./common.ts";
import * as eventEnvelope from "./event_envelope.ts";
import * as rpcProtocol from "./rpc_protocol.ts";

export * from "./app_state.ts";
export * from "./common.ts";
export * from "./event_envelope.ts";
export * from "./rpc_protocol.ts";
export * from "./schemas.ts";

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
};

export function validateWithModel(file: SchemaFile, definition: string, data: unknown): boolean {
  const model = MODEL_REGISTRY[file][definition];
  if (!model) throw new Error(`${file}: no model named ${definition}`);
  return model.safeParse(data).success;
}
