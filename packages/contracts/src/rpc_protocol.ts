// The sidecar JSON-RPC 2.0 protocol (spec section 6). Mirrors rpc_protocol.v1.json definition
// for definition.
import { z } from "zod";
import {
  AnyInt,
  FrameRange,
  JsonObject,
  JsonValue,
  MAX_SAFE_INT,
  NonEmptyString,
  NonNegativeInt,
  PositiveInt,
  Timestamp,
} from "./common.ts";

/** Every code a sidecar may return: JSON-RPC 2.0's own plus -32001 to -32008 (section 6.5). */
export const ERROR_CODES = {
  PARSE_ERROR: -32700,
  INVALID_REQUEST: -32600,
  METHOD_NOT_FOUND: -32601,
  INVALID_PARAMS: -32602,
  INTERNAL_ERROR: -32603,
  DCC_SCENE_ERROR: -32001,
  VALIDATION_FAILED: -32002,
  COOK_TIMEOUT: -32003,
  ROLLBACK_FAILED: -32004,
  BUSY_LOCKED: -32005,
  IDEMPOTENCY_HIT: -32006,
  VRAM_OOM: -32007,
  DEPENDENCY_MISSING: -32008,
} as const;
export type ErrorCodeName = keyof typeof ERROR_CODES;

const errorCodeValues = Object.values(ERROR_CODES);
export const ErrorCode = z.union(errorCodeValues.map((code) => z.literal(code)));
export type ErrorCode = (typeof ERROR_CODES)[ErrorCodeName];

export function errorCodeName(code: number): ErrorCodeName | undefined {
  return (Object.keys(ERROR_CODES) as ErrorCodeName[]).find((name) => ERROR_CODES[name] === code);
}

export const JsonRpcId = z.union([z.string(), z.int().min(-MAX_SAFE_INT).max(MAX_SAFE_INT)]);
export type JsonRpcId = z.infer<typeof JsonRpcId>;

export const SidecarDcc = z.enum(["houdini", "blender", "nuke", "usd", "comfyui", "mock"]);
export type SidecarDcc = z.infer<typeof SidecarDcc>;

export const Meta = z.strictObject({
  trace_id: NonEmptyString,
  session_id: NonEmptyString,
  idempotency_key: NonEmptyString,
  timeout_ms: PositiveInt,
  auth_token: NonEmptyString.optional(),
});
export type Meta = z.infer<typeof Meta>;

// --- scene.mutate ops (section 6.2.1) ---

export const SetParamOp = z.strictObject({
  op: z.literal("set_param"),
  target: NonEmptyString,
  param: NonEmptyString,
  value: JsonValue,
});
export type SetParamOp = z.infer<typeof SetParamOp>;

export const CreateNodeOp = z.strictObject({
  op: z.literal("create_node"),
  parent: NonEmptyString,
  node_type: NonEmptyString,
  name: NonEmptyString,
  params: JsonObject.optional(),
});
export type CreateNodeOp = z.infer<typeof CreateNodeOp>;

export const DeleteNodeOp = z.strictObject({
  op: z.literal("delete_node"),
  target: NonEmptyString,
});
export type DeleteNodeOp = z.infer<typeof DeleteNodeOp>;

export const ConnectOp = z.strictObject({
  op: z.literal("connect"),
  from: NonEmptyString,
  from_output: NonNegativeInt,
  to: NonEmptyString,
  to_input: NonNegativeInt,
});
export type ConnectOp = z.infer<typeof ConnectOp>;

export const SublayerPosition = z.enum(["strongest", "weakest"]);
export type SublayerPosition = z.infer<typeof SublayerPosition>;

export const AddSublayerOp = z.strictObject({
  op: z.literal("add_sublayer"),
  layer_uri: NonEmptyString,
  position: SublayerPosition,
});
export type AddSublayerOp = z.infer<typeof AddSublayerOp>;

/** One layer put where another is among the stage's sublayers (ADR-038). */
export const ReplaceSublayerOp = z.strictObject({
  op: z.literal("replace_sublayer"),
  layer_uri: NonEmptyString,
  with_layer_uri: NonEmptyString,
});
export type ReplaceSublayerOp = z.infer<typeof ReplaceSublayerOp>;

export const ExportOp = z.strictObject({
  op: z.literal("export"),
  target: NonEmptyString,
  output_uri: NonEmptyString,
  frame_range: FrameRange.optional(),
});
export type ExportOp = z.infer<typeof ExportOp>;

export const CookOrRenderOp = z.strictObject({
  op: z.literal("cook_or_render"),
  target: NonEmptyString,
  frame_range: FrameRange.optional(),
  preview: z.boolean().optional(),
});
export type CookOrRenderOp = z.infer<typeof CookOrRenderOp>;

export const WorkflowPatch = z.strictObject({
  node_id: NonEmptyString,
  input: NonEmptyString,
  value: JsonValue,
});
export type WorkflowPatch = z.infer<typeof WorkflowPatch>;

export const QueueWorkflowOp = z.strictObject({
  op: z.literal("queue_workflow"),
  workflow_uri: NonEmptyString,
  patches: z.array(WorkflowPatch).optional(),
  input_plates: z.record(z.string(), NonEmptyString).optional(),
});
export type QueueWorkflowOp = z.infer<typeof QueueWorkflowOp>;

export const FreeVramOp = z.strictObject({
  op: z.literal("free_vram"),
  unload_models: z.boolean().optional(),
  free_memory: z.boolean().optional(),
});
export type FreeVramOp = z.infer<typeof FreeVramOp>;

export const MutateOp = z.discriminatedUnion("op", [
  SetParamOp,
  CreateNodeOp,
  DeleteNodeOp,
  ConnectOp,
  AddSublayerOp,
  ReplaceSublayerOp,
  ExportOp,
  CookOrRenderOp,
  QueueWorkflowOp,
  FreeVramOp,
]);
export type MutateOp = z.infer<typeof MutateOp>;

// --- params and results (section 6.2) ---

export const SceneOpenParams = z.strictObject({
  meta: Meta,
  workfile: NonEmptyString,
  read_only: z.boolean().optional(),
  reset_checkpoints: z.boolean().optional(),
});
export type SceneOpenParams = z.infer<typeof SceneOpenParams>;

export const SceneOpenResult = z.strictObject({
  workfile: NonEmptyString,
  loaded: z.literal(true),
  dcc: SidecarDcc,
  active_checkpoint_ref: NonEmptyString.nullable(),
});
export type SceneOpenResult = z.infer<typeof SceneOpenResult>;

export const SceneInspectParams = z.strictObject({
  meta: Meta,
  target: NonEmptyString,
  query: z.string().optional(),
  depth: NonNegativeInt.optional(),
  limit: PositiveInt.optional(),
  fields: z.array(NonEmptyString).optional(),
});
export type SceneInspectParams = z.infer<typeof SceneInspectParams>;

export const SceneInspectResult = z.strictObject({
  workfile: NonEmptyString,
  dirty: z.boolean(),
  truncated: z.boolean(),
  total_matched: NonNegativeInt,
  items: z.array(JsonObject),
});
export type SceneInspectResult = z.infer<typeof SceneInspectResult>;

export const SceneMutateParams = z.strictObject({
  meta: Meta,
  auto_checkpoint: z.boolean().optional(),
  dry_run: z.boolean().optional(),
  ops: z.array(MutateOp).min(1),
});
export type SceneMutateParams = z.infer<typeof SceneMutateParams>;

export const SceneMutateResult = z.strictObject({
  applied_ops: NonNegativeInt,
  checkpoint_ref: NonEmptyString.nullable(),
  diff_summary: z.string(),
  outputs: z.array(JsonObject),
});
export type SceneMutateResult = z.infer<typeof SceneMutateResult>;

export const SceneValidateParams = z.strictObject({
  meta: Meta,
  rules: z.array(NonEmptyString).min(1),
  expected: JsonObject.optional(),
});
export type SceneValidateParams = z.infer<typeof SceneValidateParams>;

export const ValidationIssue = z.strictObject({
  rule: NonEmptyString,
  severity: NonEmptyString,
  target: z.string(),
  code: NonEmptyString,
  detail: z.string(),
});
export type ValidationIssue = z.infer<typeof ValidationIssue>;

// A result is a pass: a failed rule is answered with -32002, its issues in error.data.issues
// (section 6.7).
export const SceneValidateResult = z.strictObject({
  passed: z.literal(true),
  issues: z.array(ValidationIssue).max(0),
});
export type SceneValidateResult = z.infer<typeof SceneValidateResult>;

export const CheckpointAction = z.enum(["create", "rollback", "list"]);
export type CheckpointAction = z.infer<typeof CheckpointAction>;

export const SceneCheckpointParams = z.strictObject({
  meta: Meta,
  action: CheckpointAction,
  checkpoint_ref: NonEmptyString.optional(),
});
export type SceneCheckpointParams = z.infer<typeof SceneCheckpointParams>;

export const CheckpointSummary = z.strictObject({
  checkpoint_ref: NonEmptyString,
  created_at: Timestamp,
  verified: z.boolean(),
});
export type CheckpointSummary = z.infer<typeof CheckpointSummary>;

export const SceneCheckpointResult = z.strictObject({
  checkpoint_ref: NonEmptyString.nullable(),
  restored: z.boolean(),
  workfile: NonEmptyString,
  checkpoints: z.array(CheckpointSummary).optional(),
});
export type SceneCheckpointResult = z.infer<typeof SceneCheckpointResult>;

export const WorkerPingParams = z.strictObject({ meta: Meta });
export type WorkerPingParams = z.infer<typeof WorkerPingParams>;

export const WorkerStatus = z.enum(["warm", "busy"]);
export type WorkerStatus = z.infer<typeof WorkerStatus>;

export const WorkerPingResult = z.strictObject({
  status: WorkerStatus,
  version: NonEmptyString,
  pid: NonNegativeInt,
  active_task_id: NonEmptyString.nullable(),
  vram_free_mb: NonNegativeInt.optional(),
  vram_total_mb: NonNegativeInt.optional(),
});
export type WorkerPingResult = z.infer<typeof WorkerPingResult>;

export const WorkerCancelParams = z.strictObject({ meta: Meta, task_id: NonEmptyString });
export type WorkerCancelParams = z.infer<typeof WorkerCancelParams>;

export const WorkerCancelResult = z.strictObject({ task_id: NonEmptyString, cancelled: z.boolean() });
export type WorkerCancelResult = z.infer<typeof WorkerCancelResult>;

export const WorkerProgressParams = z.strictObject({
  task_id: NonEmptyString,
  percent: z.number().min(0).max(100),
  frame_or_step: AnyInt,
  message: z.string(),
});
export type WorkerProgressParams = z.infer<typeof WorkerProgressParams>;

// --- wire messages ---

const request = <M extends string, P extends z.ZodType>(method: M, params: P) =>
  z.strictObject({
    jsonrpc: z.literal("2.0"),
    id: JsonRpcId,
    method: z.literal(method),
    params,
  });

export const SceneOpenRequest = request("scene.open", SceneOpenParams);
export const SceneInspectRequest = request("scene.inspect", SceneInspectParams);
export const SceneMutateRequest = request("scene.mutate", SceneMutateParams);
export const SceneValidateRequest = request("scene.validate", SceneValidateParams);
export const SceneCheckpointRequest = request("scene.checkpoint", SceneCheckpointParams);
export const WorkerPingRequest = request("worker.ping", WorkerPingParams);
export const WorkerCancelRequest = request("worker.cancel", WorkerCancelParams);

export const JsonRpcRequest = z.discriminatedUnion("method", [
  SceneOpenRequest,
  SceneInspectRequest,
  SceneMutateRequest,
  SceneValidateRequest,
  SceneCheckpointRequest,
  WorkerPingRequest,
  WorkerCancelRequest,
]);
export type JsonRpcRequest = z.infer<typeof JsonRpcRequest>;

/** The seven request methods. worker.progress is a notification, not a request. */
export const REQUEST_METHODS = [
  "scene.open",
  "scene.inspect",
  "scene.mutate",
  "scene.validate",
  "scene.checkpoint",
  "worker.ping",
  "worker.cancel",
] as const satisfies readonly JsonRpcRequest["method"][];
export type RequestMethod = (typeof REQUEST_METHODS)[number];

/** Each method's result model, for parsing a success response once its request is known. */
export const RESULT_MODELS = {
  "scene.open": SceneOpenResult,
  "scene.inspect": SceneInspectResult,
  "scene.mutate": SceneMutateResult,
  "scene.validate": SceneValidateResult,
  "scene.checkpoint": SceneCheckpointResult,
  "worker.ping": WorkerPingResult,
  "worker.cancel": WorkerCancelResult,
} as const satisfies Record<RequestMethod, z.ZodType>;

export const WorkerProgressNotification = z.strictObject({
  jsonrpc: z.literal("2.0"),
  method: z.literal("worker.progress"),
  params: WorkerProgressParams,
});
export type WorkerProgressNotification = z.infer<typeof WorkerProgressNotification>;

export const IdempotencyHitData = z.strictObject({
  idempotency_key: NonEmptyString,
  cached_result: JsonObject,
});
export type IdempotencyHitData = z.infer<typeof IdempotencyHitData>;

export const RpcErrorObject = z
  .strictObject({
    code: ErrorCode,
    message: NonEmptyString,
    data: JsonObject.optional(),
  })
  .superRefine((error, ctx) => {
    const detail = error.data?.detail;
    if (detail !== undefined && (typeof detail !== "string" || detail.length === 0)) {
      ctx.addIssue({ code: "custom", message: "data.detail must be a non-empty string", path: ["data", "detail"] });
    }
    if (error.message !== errorCodeName(error.code)) {
      ctx.addIssue({ code: "custom", message: "message must be the code's name", path: ["message"] });
    }
    if (error.code !== ERROR_CODES.IDEMPOTENCY_HIT) return;
    // ADR-010: the cached response rides in error.data.cached_result.
    for (const issue of IdempotencyHitData.safeParse(error.data).error?.issues ?? []) {
      ctx.addIssue({ code: "custom", message: issue.message, path: ["data", ...issue.path] });
    }
  });
export type RpcErrorObject = z.infer<typeof RpcErrorObject>;

export const JsonRpcSuccessResponse = z.strictObject({
  jsonrpc: z.literal("2.0"),
  id: JsonRpcId,
  result: JsonValue,
});
export type JsonRpcSuccessResponse = z.infer<typeof JsonRpcSuccessResponse>;

// strictObject: an error response never carries `result` (ADR-010).
export const JsonRpcErrorResponse = z.strictObject({
  jsonrpc: z.literal("2.0"),
  id: JsonRpcId.nullable(),
  error: RpcErrorObject,
});
export type JsonRpcErrorResponse = z.infer<typeof JsonRpcErrorResponse>;

export const JsonRpcResponse = z.union([JsonRpcSuccessResponse, JsonRpcErrorResponse]);
export type JsonRpcResponse = z.infer<typeof JsonRpcResponse>;

export const JsonRpcMessage = z.union([JsonRpcRequest, WorkerProgressNotification, JsonRpcResponse]);
export type JsonRpcMessage = z.infer<typeof JsonRpcMessage>;
