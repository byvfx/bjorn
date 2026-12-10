// PiDccAppState (spec section 4) as the host keeps it: the processed_keys ledger (FIFO, 200),
// the rollback stack (10), the single-owner lease, and a fresh state for a new session.
import { hostname } from "node:os";
import {
  type Checkpoint,
  type DccContext,
  type DccKind,
  type EventEnvelope,
  type Lease,
  MAX_CHECKPOINTS,
  MAX_PROCESSED_KEYS,
  type PiDccAppState,
  type PipelineTarget,
  type ProcessedKey,
  type Sidecar,
} from "@vfx-harness/contracts";
import { utcTimestamp } from "./audit_log.ts";

/** `hostname:pid` of this harness process (section 4). */
export const processOwnerId = (): string => `${hostname()}:${process.pid}`;

/** Record a key as the newest; the oldest go once there are more than 200. */
export function recordProcessedKey(state: PiDccAppState, key: string, entry: ProcessedKey): void {
  delete state.processed_keys[key]; // re-recording moves it to the end
  state.processed_keys[key] = entry;
  const keys = Object.keys(state.processed_keys);
  for (const old of keys.slice(0, Math.max(0, keys.length - MAX_PROCESSED_KEYS))) delete state.processed_keys[old];
}

/** Push a checkpoint as the newest; the oldest go once there are more than 10. */
export function pushCheckpoint(state: PiDccAppState, checkpoint: Checkpoint): void {
  state.checkpoints = [...state.checkpoints.filter((c) => c.checkpoint_id !== checkpoint.checkpoint_id), checkpoint];
  if (state.checkpoints.length > MAX_CHECKPOINTS) state.checkpoints = state.checkpoints.slice(-MAX_CHECKPOINTS);
}

export function latestVerifiedCheckpoint(state: PiDccAppState): Checkpoint | undefined {
  return state.checkpoints.findLast((checkpoint) => checkpoint.verified);
}

export function leaseExpired(lease: Lease, now: Date): boolean {
  return Date.parse(lease.heartbeat_at) + lease.ttl_sec * 1000 <= now.getTime();
}

export function newLease(ownerId: string, now: Date, ttlSec: number): Lease {
  const at = utcTimestamp(now);
  return { owner_id: ownerId, acquired_at: at, heartbeat_at: at, ttl_sec: ttlSec };
}

const CHECKPOINT_KIND = {
  houdini: "hip",
  blender: "blend",
  nuke: "nk",
  usd: "usd_anon_layer",
  comfyui: "comfy_workflow_json",
} as const satisfies Record<DccKind, Checkpoint["kind"]>;

export const checkpointKind = (dcc: DccKind): Checkpoint["kind"] => CHECKPOINT_KIND[dcc];

/** An empty `dcc_context` of the right kind; the sidecars fill it in from Phase 2. */
export function emptyDccContext(dcc: DccKind): DccContext {
  switch (dcc) {
    case "houdini":
      return { kind: "houdini", hip_dirty: false, active_rop_nodes: [], manual_cook_mode: false };
    case "blender":
      return { kind: "blender", blend_dirty: false, active_scene: "", view_layer: "", export_collections: [], camera_obj: "" };
    case "nuke":
      return { kind: "nuke", nk_dirty: false, read_node_versions: {}, expected_aovs: [], write_node: "" };
    case "usd":
      return { kind: "usd", root_layer_uri: "", sublayer_stack: [], dirty_prims: [] };
    case "comfyui":
      return {
        kind: "comfyui",
        backend_mode: "local",
        server_url: "",
        workflow_template_uri: "",
        loaded_models: [],
        last_output_uris: [],
        auto_free_vram: true,
      };
  }
}

/** Frames an event names in `payload.frame_range`, when it names a valid pair. */
function payloadFrames(envelope: EventEnvelope): [number, number] | undefined {
  const range = envelope.payload.frame_range;
  if (!Array.isArray(range) || range.length !== 2) return undefined;
  const [first, last] = range;
  if (!Number.isSafeInteger(first) || !Number.isSafeInteger(last)) return undefined;
  return (first as number) <= (last as number) ? [first as number, last as number] : undefined;
}

/**
 * The shot an event works on, over what the session knew: the envelope's fields win, a field it
 * leaves out keeps the session's value, and a new session starts from placeholders.
 */
/** What `pipeline_target.workfile` holds while no event has named a workfile. */
export const NO_WORKFILE = "unset";

export function pipelineTargetFor(envelope: EventEnvelope, previous?: PipelineTarget): PipelineTarget {
  const { pipeline } = envelope;
  // The state's own word for "none" is no file an event can move a session to (5.12): the
  // sidecar would keep the old one open under a state that says there is none.
  const named = pipeline.workfile === NO_WORKFILE ? undefined : pipeline.workfile;
  return {
    show: pipeline.show,
    sequence: pipeline.sequence,
    shot: pipeline.shot,
    department: pipeline.department ?? previous?.department ?? "unassigned",
    workfile: named ?? previous?.workfile ?? NO_WORKFILE,
    frame_range: payloadFrames(envelope) ?? previous?.frame_range ?? [1001, 1001],
  };
}

export interface NewStateInput {
  sessionId: string;
  dcc: DccKind;
  envelope: EventEnvelope;
  ownerId: string;
  now: Date;
  leaseTtlSec: number;
  sidecar: Sidecar;
}

export function newAppState(input: NewStateInput): PiDccAppState {
  return {
    schema_version: "1.0",
    session_id: input.sessionId,
    dcc: input.dcc,
    lease: newLease(input.ownerId, input.now, input.leaseTtlSec),
    pipeline_target: pipelineTargetFor(input.envelope),
    sidecar: input.sidecar,
    checkpoints: [],
    in_flight: [],
    processed_keys: {},
    dcc_context: emptyDccContext(input.dcc),
  };
}
