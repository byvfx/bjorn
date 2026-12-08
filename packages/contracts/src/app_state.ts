// PiDccAppState v1 (spec section 4). Mirrors app_state.v1.json definition for definition.
import { z } from "zod";
import { FrameRange, NonEmptyString, NonNegativeInt, PositiveInt, Timestamp, patternOf } from "./common.ts";

export const MAX_CHECKPOINTS = 10;
export const MAX_PROCESSED_KEYS = 200;

export const DccKind = z.enum(["houdini", "blender", "nuke", "usd", "comfyui"]);
export type DccKind = z.infer<typeof DccKind>;

export const Lease = z.strictObject({
  owner_id: NonEmptyString,
  acquired_at: Timestamp,
  heartbeat_at: Timestamp,
  ttl_sec: PositiveInt,
});
export type Lease = z.infer<typeof Lease>;

export const PipelineTarget = z.strictObject({
  show: NonEmptyString,
  sequence: NonEmptyString,
  shot: NonEmptyString,
  department: NonEmptyString,
  workfile: NonEmptyString,
  frame_range: FrameRange,
});
export type PipelineTarget = z.infer<typeof PipelineTarget>;

export const SidecarStatus = z.enum(["warm", "busy", "crashed", "stopped"]);
export type SidecarStatus = z.infer<typeof SidecarStatus>;

export const Sidecar = z.strictObject({
  endpoint: z.string().regex(patternOf("app_state.v1.json", "Sidecar", "properties", "endpoint")),
  pid: NonNegativeInt.nullable(),
  status: SidecarStatus,
  last_ping_at: Timestamp,
});
export type Sidecar = z.infer<typeof Sidecar>;

export const CheckpointKind = z.enum(["hip", "blend", "nk", "usd_anon_layer", "comfy_workflow_json"]);
export type CheckpointKind = z.infer<typeof CheckpointKind>;

export const Checkpoint = z.strictObject({
  checkpoint_id: NonEmptyString,
  kind: CheckpointKind,
  ref: NonEmptyString,
  created_at: Timestamp,
  verified: z.boolean(),
});
export type Checkpoint = z.infer<typeof Checkpoint>;

export const InFlightKind = z.enum(["cook", "render", "export", "generate", "a2a_delegation"]);
export type InFlightKind = z.infer<typeof InFlightKind>;

export const InFlightStatus = z.enum(["running", "awaiting_approval", "stalled"]);
export type InFlightStatus = z.infer<typeof InFlightStatus>;

export const InFlightTask = z.strictObject({
  task_id: NonEmptyString,
  trace_id: NonEmptyString,
  kind: InFlightKind,
  started_at: Timestamp,
  timeout_sec: PositiveInt,
  status: InFlightStatus,
});
export type InFlightTask = z.infer<typeof InFlightTask>;

export const ProcessedKeyStatus = z.enum(["completed", "failed", "skipped"]);
export type ProcessedKeyStatus = z.infer<typeof ProcessedKeyStatus>;

export const ProcessedKey = z.strictObject({
  status: ProcessedKeyStatus,
  artifact_uri: NonEmptyString.optional(),
  completed_at: Timestamp,
});
export type ProcessedKey = z.infer<typeof ProcessedKey>;

export const HoudiniContext = z.strictObject({
  kind: z.literal("houdini"),
  hip_dirty: z.boolean(),
  active_rop_nodes: z.array(z.string()),
  manual_cook_mode: z.boolean(),
  last_cache_uri: z.string().optional(),
});
export type HoudiniContext = z.infer<typeof HoudiniContext>;

export const BlenderContext = z.strictObject({
  kind: z.literal("blender"),
  blend_dirty: z.boolean(),
  active_scene: z.string(),
  view_layer: z.string(),
  export_collections: z.array(z.string()),
  camera_obj: z.string(),
});
export type BlenderContext = z.infer<typeof BlenderContext>;

export const NukeContext = z.strictObject({
  kind: z.literal("nuke"),
  nk_dirty: z.boolean(),
  read_node_versions: z.record(z.string(), z.string()),
  expected_aovs: z.array(z.string()),
  write_node: z.string(),
  slapcomp_uri: z.string().optional(),
});
export type NukeContext = z.infer<typeof NukeContext>;

export const UsdContext = z.strictObject({
  kind: z.literal("usd"),
  root_layer_uri: z.string(),
  anon_edit_layer_id: z.string().optional(),
  sublayer_stack: z.array(z.string()),
  dirty_prims: z.array(z.string()),
  validation_report_uri: z.string().optional(),
});
export type UsdContext = z.infer<typeof UsdContext>;

export const ComfyUiBackendMode = z.enum(["local", "remote_serverless"]);
export type ComfyUiBackendMode = z.infer<typeof ComfyUiBackendMode>;

export const ComfyUiContext = z.strictObject({
  kind: z.literal("comfyui"),
  backend_mode: ComfyUiBackendMode,
  server_url: z.string(),
  workflow_template_uri: z.string(),
  active_prompt_id: z.string().optional(),
  loaded_models: z.array(z.string()),
  vram_free_mb: NonNegativeInt.optional(),
  // Capped at 2^53-1: a larger seed does not survive JSON in this runtime (OQ-005).
  last_seed: NonNegativeInt.optional(),
  last_output_uris: z.array(z.string()),
  ocio_config_uri: z.string().optional(),
  ocio_config_hash: z.string().optional(),
  input_colorspace: z.string().optional(),
  output_colorspace: z.string().optional(),
  auto_free_vram: z.boolean(),
});
export type ComfyUiContext = z.infer<typeof ComfyUiContext>;

export const DccContext = z.discriminatedUnion("kind", [
  HoudiniContext,
  BlenderContext,
  NukeContext,
  UsdContext,
  ComfyUiContext,
]);
export type DccContext = z.infer<typeof DccContext>;

export const PiDccAppState = z
  .strictObject({
    schema_version: z.literal("1.0"),
    session_id: NonEmptyString,
    dcc: DccKind,
    lease: Lease,
    pipeline_target: PipelineTarget,
    sidecar: Sidecar,
    checkpoints: z.array(Checkpoint).max(MAX_CHECKPOINTS),
    in_flight: z.array(InFlightTask),
    processed_keys: z
      .record(z.string(), ProcessedKey)
      .refine((keys) => Object.keys(keys).length <= MAX_PROCESSED_KEYS, {
        message: `processed_keys holds at most ${MAX_PROCESSED_KEYS} entries`,
      }),
    dcc_context: DccContext,
  })
  .superRefine((state, ctx) => {
    if (state.dcc_context.kind !== state.dcc) {
      ctx.addIssue({
        code: "custom",
        message: `dcc_context.kind "${state.dcc_context.kind}" does not match dcc "${state.dcc}"`,
        path: ["dcc_context", "kind"],
      });
    }
  });
export type PiDccAppState = z.infer<typeof PiDccAppState>;
