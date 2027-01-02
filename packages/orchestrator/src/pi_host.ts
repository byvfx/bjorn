// The Pi Durable host (spec sections 4, 5.2, 5.3, 5.6, 5.11 and 7): one Pi Durable session per
// `durability.session_id`, each in its own SQLite file, driving its own DCC sidecar (ADR-027)
// through four tools.
// It keeps PiDccAppState in a session document, holds the session's lease, runs each event as a
// submission deduplicated by its idempotency key, and routes every model call through LlmRouter.
import { randomUUID } from "node:crypto";
import { mkdirSync } from "node:fs";
import { stat } from "node:fs/promises";
import { join } from "node:path";
import { BACKGROUND_CONTEXT } from "@earendil-works/chord/context";
import type { Models } from "@earendil-works/pi-ai/models";
import { validateToolArguments } from "@earendil-works/pi-ai/utils/validation";
import {
  type Conversation,
  CompactionTask,
  GenerationTask,
  Harness,
  type HarnessSettings,
  createRegistry,
  defineDoc,
  defineEntry,
  defineExtension,
  defineTool,
  hook,
  section,
  type SettledSubmissionRecord,
  UserEntry,
} from "@earendil-works/pi-durable";
import { openNodeSqliteStorage } from "@earendil-works/pi-durable/storage/sqlite/node";
import {
  APPROVAL_TOPICS,
  ApprovalGatePayload,
  type Checkpoint,
  DccContext,
  type DccKind,
  type EventEnvelope,
  type InFlightKind,
  type JsonObject,
  type LlmRef,
  MAX_CHECKPOINTS,
  type MutateOp,
  type PiDccAppState,
  type Pipeline,
  type ProcessedKey,
  type ProcessedKeyStatus,
  type RequestMethod,
  SceneCheckpointParams,
  SceneInspectParams,
  SceneMutateParams,
  SceneValidateParams,
  type Sidecar,
  ERROR_CODES,
  errorCodeName,
} from "@vfx-harness/contracts";
import { ENVELOPE_DEFAULTS } from "@vfx-harness/cron-bridge";
import type { z } from "zod";
import { type Agents, type NamedAgent, agentWorkfile } from "./agents.ts";
import {
  APPROVAL_TTL_SEC,
  type ApprovalPublisher,
  actionSummary,
  approvalId,
  approvalRequest,
  decisionEventId,
  gatedOps,
} from "./approvals.ts";
import {
  checkpointKind,
  latestVerifiedCheckpoint,
  leaseExpired,
  newAppState,
  newLease,
  pipelineTargetFor,
  processOwnerId,
  recordProcessedKey,
} from "./app_state.ts";
import { utcTimestamp, type AuditInput, type AuditLog } from "./audit_log.ts";
import { type CycleRecord, WORKFILE_CHANGED_NOTICE, cycleSummary, pinnedInvariants, pruneToolResults } from "./compaction.ts";
import { LeaseHeldError, type SessionHost, SidecarBusyError } from "./dispatcher.ts";
import { type EventPublisher, type Handoffs, handoffEnvelope } from "./handoffs.ts";
import { guardedModels } from "./llm_models.ts";
import { LlmRouter, type Route, type RouteContext, type RouteGovernance, RoutingError, TriggerCounter, blockedBy, llmName } from "./llm_routing.ts";
import { PathMapError, type PathResolver } from "./path_map.ts";
import {
  HOST_NOTICE,
  type Provenance,
  REASON_MAX,
  SUMMARY_MAX,
  approvalProvenance,
  eventProvenance,
  flat,
  named,
  oneLine,
  withProvenance,
} from "./provenance.ts";
import { ASKED_UNKNOWN, NOTHING_ASKED, type OwnGovernance, type SessionRestriction, askedWith, restrictedBy, withRestriction } from "./session_restriction.ts";
import { readShotFlags, withShotFlags } from "./shot_record.ts";
import { type ParamsOf, RpcCallError, type SidecarClient } from "./sidecar_client.ts";
import { attachReplacedScene, sameHostPath } from "./supervisor.ts";
import { type ToolSchema, toolParameters } from "./tool_schema.ts";

const context = BACKGROUND_CONTEXT;

/** The sidecars, one per session (ADR-027), as the host reaches them (`SidecarSupervisor` is one). */
export interface SidecarAccess {
  /** The client of a session's sidecar; throws while it has none that is up. */
  client(sessionId: string): SidecarClient;
  get(sessionId: string): { state(): Sidecar } | undefined;
  /**
   * Starts the session's sidecar when it has none: a session other than its DCC's own gets one
   * at its first event that needs a scene, and one whose start failed is tried again. Without it
   * a session has the sidecar it was started with, or none.
   */
  ensure?(spec: { dcc: DccKind; command: readonly string[]; sessionId: string }): Promise<unknown>;
  /**
   * Opens the session's workfile in its sidecar, kept for its respawns (`SidecarSupervisor`):
   * true when it opened it, false when it was open already. Without it the sidecar works on
   * whatever scene it has open.
   */
  attach?(sessionId: string, workfile: string, fresh?: boolean): Promise<boolean>;
}

/** What the host remembers of an event until its submission settles. */
export type PendingEvent = {
  event_id: string;
  topic: string;
  trace_id: string;
  idempotency_key: string;
  agent: string;
  auth_scope: string[];
  /** The envelope's own two: what the event runs under is `#governance`, with the shot's record and the session's restriction joined in. */
  routing_policy: "local_only" | "allow_cloud_escalation";
  content_flags: string[];
  /** 1, then one more for each failed run: it names the submission (`<key>#<tries>`). */
  tries: number;
  /** The event's prompt is in the transcript: a retry continues the run, unless another event's prompt came after it (`#goesOn`). */
  placed?: boolean;
  /**
   * A retry had nothing of its own to continue (another event's prompt came after the event's, or
   * the transcript ended with an answer): the prompt is sent again, and says this of the changes
   * the event had made. Until it is placed.
   */
  again?: AskedAgain;
  /** A scene.mutate went through: the event ends on a checkpoint of its own. */
  mutated?: boolean;
  /** The sidecar process the event's changes were made in (`<pid>@<endpoint>`). */
  sidecar?: string;
  /** The session's workfile when the event's latest try was admitted: a crashed turn goes on in it, and its held call runs there. */
  workfile?: string;
  /** Its workfile was opened again after its changes, which rolled them back: the model redoes them. */
  reopened?: boolean;
  /** Its workfile was written again by someone else and opened again as it is on disk (ADR-037): the model is told. */
  workfile_changed?: boolean;
  /** Times the scene was rolled back under the event (a restart, a reopen) and the model asked to redo its changes. */
  restarts?: number;
  /** A redo prompt is owed or out: its number, so a crash before it settles sends the same one. */
  redo?: number;
  artifact_uri?: string;
  /**
   * The newest preview a mutation of this event answered (`preview_uri` in its `outputs`), as the
   * sidecar named it, and the process that rendered it (as `sidecar` has it, which is the first
   * the event changed): what a request for one of the event's calls shows the person who decides.
   * Gone once the scene it is a picture of was rolled back or opened again, or changed by another event.
   */
  preview?: { uri: string; sidecar?: string };
  /** A scene.validate failed after that export: the file is not handed on (6.9). A new export clears it. */
  artifact_failed?: boolean;
  /**
   * What a handoff's event takes from this one's envelope (6.9), kept since a crashed turn is
   * finished without it. It names the shot whose record `#governance` reads, and is what a request
   * is built from where an earlier build kept no `gate` (`gateKept`).
   */
  origin?: HandoffOrigin;
  /** Set for an event taken up in a session that is `gated_by` one: what a request for one of its calls is built from. */
  gate?: GateContext;
  /**
   * What the event says of itself is on the session (6.14). Not set by an earlier build, which
   * kept none and may have had the session since: see `restrictByUnfinished`.
   */
  restriction_kept?: true;
  /**
   * What the requests of its held calls that are gone had asked with, by approval id. A crash can
   * undo the turn's step that made such a call but not its request, which may be answered yet: the
   * call made again takes this over (`asked_before`).
   */
  asked?: Record<string, OwnGovernance>;
};

/** The parts of an event's envelope its handoffs repeat (ADR-029). */
type HandoffOrigin = {
  initiator: string;
  show: string;
  sequence: string;
  shot: string;
  hop_count: number;
  max_hops: number;
};

/**
 * What an event asked again is told of its earlier changes: it had made none, no rollback has
 * dropped them (a later event may have changed them all the same), or a rollback dropped them.
 */
type AskedAgain = "plain" | "kept" | "gone";

/** The parts of an event's envelope an approval request repeats (ADR-025). */
type GateContext = {
  initiator: string;
  pipeline: Pipeline;
  hop_count: number;
  max_hops: number;
  max_attempts: number;
  backoff_ms: number;
  ttl_sec: number;
  /** The event the session is `gated_by`, where this one's own envelope asks for no approval: why its calls wait. */
  gated_by?: string;
};

/** A scene.mutate held for approval (guardrail 4): it runs on `workflow.approved`, or never. */
export type HeldCall = {
  approval_id: string;
  /** The event that made the call, and the call's task id: its idempotency key is `<key>:<task_id>`. */
  key: string;
  task_id: string;
  /** The scene.mutate params, as the model gave them. */
  params: JsonObject;
  trace_id: string;
  action_summary: string;
  expires_at: string;
  /** Once approved and run: what the sidecar answered, told to the model when the session resumes. */
  ran?: string;
  /** The initiator of the event that made the call: a handoff of what it exports carries it on (6.9). */
  initiator?: string;
  /**
   * What its requests went out with, which its decision repeats: none of that is the decision's own
   * (6.14). `null` until there is one; not set by an earlier build. See `askedBy`.
   */
  asked?: OwnGovernance | null;
  /** What the requests of the same call went out with before it was made again. */
  asked_before?: OwnGovernance;
};

type TurnState = {
  /** Events admitted and not settled. A failed one stays until its retry or dead letter. */
  pending: Record<string, PendingEvent>;
  /** The key of the event whose run goes on now: what tools, the pinned block and the guard act for. */
  current: string | null;
  /** Tier 2's records, newest last. */
  cycles: CycleRecord[];
  /** A takeover's recovery (5.3) is still owed: the owner whose in_flight work it reconciles. */
  recover_from?: string;
  /** Calls waiting for a decision, by approval id. */
  held?: Record<string, HeldCall>;
  /**
   * The session's workfile as its file was when the host last had it opened (ADR-037). A file
   * that differs was written again since: by an artist, as a rule, in a DCC of their own.
   */
  workfile_stamp?: WorkfileStamp;
  /** The workfile was opened again because its file had changed: the next event admitted is told. */
  workfile_changed?: boolean;
  /** An event with a content flag, or a `local_only` one, was taken up: so is every later one, for good (6.14). */
  restricted?: SessionRestriction;
  /**
   * The first event that needed approval: the gated calls of every event from then on wait for a
   * person, for good (5.10). Its prompt stays in the transcript however it ended, so a later
   * event's model may do its work, and nothing in a call says which event it is for. The event's
   * id, or its key where an earlier build left only its held call (`gateByUnfinished`).
   */
  gated_by?: string;
};

/** What tells a file written again from the one that was opened: where it is, when it was last written, how long it is. */
export type WorkfileStamp = { path: string; mtime_ms: number; size: number };

/** A file's stamp, or `undefined` for one this host cannot read (not there, not a path of this machine). */
export async function workfileStamp(path: string): Promise<WorkfileStamp | undefined> {
  try {
    const found = await stat(path);
    return found.isFile() ? { path, mtime_ms: found.mtimeMs, size: found.size } : undefined;
  } catch {
    return undefined;
  }
}

/**
 * Whether the file was written again since `had` was read. A file that cannot be read now says
 * nothing: a DCC that saves takes its file away for a moment, and a session is not failed for it.
 */
export function workfileChanged(had: WorkfileStamp | undefined, now: WorkfileStamp | undefined): boolean {
  if (had === undefined || now === undefined || !sameHostPath(had.path, now.path)) return false;
  return had.mtime_ms !== now.mtime_ms || had.size !== now.size;
}

/**
 * What the host does with a workfile before an event (ADR-037), from the stamp it kept and the
 * file's now. The stamp kept is what vouches that the sidecar's scene is the file's.
 *
 * - `fresh`: open it as it is on disk, whether or not it is open, and restore no checkpoint.
 *   For a file written again, and for one no stamp of this file vouches for (a first open, an
 *   open whose stamp was never committed, a stamp of another file): its checkpoints may be an
 *   older file's, and the scene a sidecar holds may be too.
 * - `changed`: the session had this file open and it was written again. The agent is told.
 */
export function workfilePlan(had: WorkfileStamp | undefined, now: WorkfileStamp | undefined): { fresh: boolean; changed: boolean } {
  if (now === undefined) return { fresh: false, changed: false };
  const changed = workfileChanged(had, now);
  const vouched = had !== undefined && sameHostPath(had.path, now.path) && !changed;
  return { fresh: !vouched, changed };
}

/**
 * The stamp to keep once `path` was opened: the file's as it was read before the open. For a
 * file that could not be read then, the stamp of the same file stays: the open may have
 * restored a checkpoint of the file that stamp is of, and a save made meanwhile is met at the
 * next read. One of another file vouches for nothing here.
 */
export function stampAfterOpen(had: WorkfileStamp | undefined, now: WorkfileStamp | undefined, path: string): WorkfileStamp | undefined {
  if (now !== undefined) return now;
  return had !== undefined && sameHostPath(had.path, path) ? had : undefined;
}

/** The event the session's run goes on for now. */
export function currentEvent(turns: Readonly<TurnState> | undefined): Readonly<PendingEvent> | undefined {
  return turns?.current == null ? undefined : turns.pending[turns.current];
}

/** Tier 2 keeps this many cycle records. */
export const MAX_CYCLES = 50;

export const AppStateDoc = defineDoc<{ state: PiDccAppState | null }>({
  kind: "vfx.app_state",
  version: 1,
  scope: "session",
  initial: () => ({ state: null }),
  checkpointWhen: (_value, _ops, info) => info.deltasSinceBase >= 20,
});

export const TurnDoc = defineDoc<TurnState>({
  kind: "vfx.turns",
  version: 1,
  scope: "session",
  initial: () => ({ pending: {}, current: null, cycles: [] }),
  checkpointWhen: (_value, _ops, info) => info.deltasSinceBase >= 20,
});

export class TurnFailedError extends Error {
  override name = "TurnFailedError";
}

/** The session is another shot's than the event's (`refuseOtherShot`); `owner` holds, or held, its lease. */
export class OtherShotError extends TurnFailedError {
  override name = "OtherShotError";
  readonly owner: string;
  constructor(message: string, owner: string) {
    super(message);
    this.owner = owner;
  }
}

/** An event's turn is answered and its handoff could not be published (6.9): the event's own try fails. */
export class HandoffNotPublishedError extends TurnFailedError {
  override name = "HandoffNotPublishedError";
}

export interface PiHostOptions {
  agents: Agents;
  /** The pi-ai catalog holding every model agents.json names (`createAgentModels`). */
  models: Models;
  sidecars: SidecarAccess;
  /** One `<session_id>.sqlite` per session. */
  dataDir: string;
  audit?: AuditLog;
  router?: LlmRouter;
  ownerId?: string;
  leaseTtlSec?: number;
  /** How long a scene.mutate may run (a cook, a render); other calls get `rpcTimeoutMs`. */
  mutateTimeoutMs?: number;
  rpcTimeoutMs?: number;
  /**
   * How long a session's `scene.open` waits out a lock a call of its own still holds (a cook
   * that outlived its turn) before the event is handed back as busy. Default 120 s, the
   * supervisor's own timeout for the call.
   */
  openWaitMs?: number;
  settings?: HarnessSettings;
  now?: () => Date;
  /**
   * Where `workflow.approval_requested` goes (VFX_APPROVALS). Without it, a call that needs
   * approval is refused, never run.
   */
  approvals?: ApprovalPublisher;
  /**
   * Whether a decision is still on its way to this host: not delivered yet, or handed back for
   * later. While one is, no held call is dropped for having expired, since a decision made in
   * time counts however late it comes. Without it, expiry goes by the clock alone.
   */
  decisionsWaiting?: () => Promise<boolean>;
  /** How long a request stays open: `expires_at`. Default 24 hours. */
  approvalTtlSec?: number;
  /** agents.json's handoffs, their recipes read (`Handoffs.load`). Needs `events`. */
  handoffs?: Handoffs;
  /** Where a handoff's event goes (VFX_EVENTS). */
  events?: EventPublisher;
  /**
   * path_map.json: a logical URI (`shows://…`) in a call's params or the session's workfile is
   * sent to the sidecar as this host's path (6.6). Without it, sent as it is, and no shot's
   * record is found (6.14): every event is then `local_only`.
   */
  paths?: PathResolver;
}

interface OpenSession {
  sessionId: string;
  agent: NamedAgent;
  harness: Harness;
  root: Conversation;
  /** Set while an event's turn runs: extends the bus message's ack wait. */
  working: (() => void) | null;
  /** The held call that the event being run approves, in time, while it runs: see #hold. */
  approving?: string | undefined;
  triggers: TriggerCounter;
  route: Route | null;
  /** The sidecar process whose checkpoints the state last listed (`<pid>@<endpoint>`). */
  listedOn?: string;
  /**
   * The workfile was opened again and the unfinished events that changed the scene are not yet
   * marked to redo their changes: kept until the mark is committed, so a commit that fails is
   * made again at the session's next event.
   */
  reopenOwed?: boolean;
}

const SESSION_ID = /^[A-Za-z0-9_.-]+$/;
const SESSION_DCC = /^pi_sess_(houdini|blender|nuke|usd|comfyui)_/;

/**
 * A session is one agent's work on one shot (section 1): the shot of its first event. Its
 * transcript and its scene are that shot's, and an event's governance is read from the record of
 * the event's own shot (6.14), so an event of another shot would send what a flagged shot left in
 * the session by its own shot's word. Two shots get to one session id by `bjorn run --session`,
 * or by names that join to the same default id (`a_b/c/d` and `a/b_c/d`).
 */
function refuseOtherShot(sessionId: string, state: PiDccAppState | null | undefined, envelope: EventEnvelope): void {
  if (state === null || state === undefined || sameShot(state.pipeline_target, envelope.pipeline)) return;
  throw new OtherShotError(
    `session ${sessionId} belongs to ${shotName(state.pipeline_target)}, not ${shotName(envelope.pipeline)}`,
    state.lease.owner_id,
  );
}

/**
 * A session two shots shared before `refuseOtherShot`, with an event of the other one unfinished in
 * it: that event's route, its approval, its gate and what it hands on are all read by its own
 * shot, in a transcript and a scene that are both shots'. Nothing more is run in such a session.
 */
function refuseShared(sessionId: string, state: PiDccAppState | null | undefined, pending: Readonly<Record<string, PendingEvent>>): void {
  if (state === null || state === undefined) return;
  for (const event of Object.values(pending)) {
    // Its origin, or its gate from a build that kept no origin: what says whose event it is.
    const shot = event.origin ?? event.gate?.pipeline;
    if (shot === undefined || sameShot(state.pipeline_target, shot)) continue;
    throw new TurnFailedError(
      `session ${sessionId} is ${shotName(state.pipeline_target)}'s and holds an unfinished event of ${shotName(shot)} (${event.event_id}): ` +
        "two shots shared it before a session was one shot's, and nothing more is run in it",
    );
  }
}

type ShotName = { show: string; sequence: string; shot: string };
const sameShot = (a: ShotName, b: ShotName): boolean => a.show === b.show && a.sequence === b.sequence && a.shot === b.shot;
const shotName = (of: ShotName): string => `${of.show}/${of.sequence}/${of.shot}`;

/** The last `:` segment of `{shot}:{department}:{dcc}:{version}:{action}` (guardrail 2). */
const actionOf = (key: string): string => key.slice(key.lastIndexOf(":") + 1) || key;

/** -32005 backoff: 1 s, 2 s, ... up to 5 s between tries. */
const BUSY_BACKOFF_MS = 1_000;
const BUSY_BACKOFF_MAX_MS = 5_000;

/** How long an attach waits out a lock a call still holds, unless `openWaitMs` says: the supervisor's own scene.open timeout. */
const OPEN_TIMEOUT_MS = 120_000;
/** Restarts under one event the model is asked to redo; past that the event fails and retries. */
const MAX_REDOS = 2;

/**
 * Told to the model when its scene was rolled back after the event's changes: the sidecar
 * restarted (5.3: a respawn rolls back), or the workfile was opened again (6.2: so does an attach).
 */
const RESTART_NOTICE = [
  "The DCC scene was rolled back to its latest verified checkpoint during this event: its sidecar restarted, or its workfile was opened again.",
  "The changes you made earlier in this event are gone. Inspect the scene, make them again, then answer with what you did.",
].join(" ");

/** A prompt the host sent, and the event it is for. Stored with the prompt, so no crash parts the two. */
const PromptEntry = defineEntry<{ key: string }>("bjorn.prompt");

/**
 * Put before an event's prompt when it is sent again: its run ended unanswered, and by its retry
 * the transcript ended with another event's turn or an answer, so a continue would not have gone
 * on with it. An event that had changed the scene is told whether its changes are still there, as
 * after a restart. It goes by the message and not by the event: an approval's message is to carry
 * on with another event, the one its call was held for.
 */
const ASKED_AGAIN = [
  "This event is asked again: your earlier run for it ended before the event was finished.",
  "Do only what this message asks, and leave any other unfinished work in this conversation alone.",
].join(" ");
const AGAIN_NOTICE: Readonly<Record<AskedAgain, string>> = {
  plain: ASKED_AGAIN,
  // Only what the host knows: no rollback. What a later event did to the scene, it does not.
  kept: `${ASKED_AGAIN} The scene was not rolled back since, so the changes you made earlier in this event should still be there, unless a later event changed them. Inspect the scene first and make only what is missing, then answer with what you did.`,
  gone: `${ASKED_AGAIN} ${RESTART_NOTICE}`,
};

/** Events that run nothing in a scene: a rejection settles a held call, a request is for a person. */
const sceneless = (envelope: EventEnvelope): boolean =>
  envelope.topic === "workflow.rejected" || envelope.topic === "workflow.approval_requested";

/**
 * The workfile itself was refused: by the sidecar (outside the jail, unreadable) or here (a root
 * path_map.json does not mount on this platform), not "not now".
 */
const refusedWorkfile = (error: unknown): boolean =>
  error instanceof PathMapError ||
  (error instanceof RpcCallError &&
  (error.code === ERROR_CODES.INVALID_PARAMS || (error.code === ERROR_CODES.DCC_SCENE_ERROR && error.detail !== "CANCELLED")));

/** The in_flight work a sidecar was given: a call held for approval never reached one. */
const sent = (tasks: PiDccAppState["in_flight"]) => tasks.filter((task) => task.status !== "awaiting_approval");
/** The approval id a `workflow.approved` or `workflow.rejected` answers, or undefined. */
const decidedCall = (envelope: EventEnvelope): string | undefined => {
  if (envelope.topic !== "workflow.approved" && envelope.topic !== "workflow.rejected") return undefined;
  const parsed = ApprovalGatePayload.safeParse(envelope.payload);
  return parsed.success ? parsed.data.approval_id : undefined;
};
/** The approval id an approval answers that was given while its own request was open, or undefined. */
const approvedInTime = (envelope: EventEnvelope): string | undefined => {
  if (envelope.topic !== "workflow.approved") return undefined;
  const parsed = ApprovalGatePayload.safeParse(envelope.payload);
  return parsed.success && Date.parse(parsed.data.expires_at) > Date.parse(envelope.timestamp) ? parsed.data.approval_id : undefined;
};
/**
 * An event that will run nothing in a scene: `sceneless`, or an approval whose call is no longer
 * held or was decided after it expired (#runDecision drops it unrun), so it moves nothing either.
 */
const runsNothing = (envelope: EventEnvelope, held: Record<string, HeldCall> | undefined): boolean => {
  if (sceneless(envelope)) return true;
  if (envelope.topic !== "workflow.approved") return false;
  const id = decidedCall(envelope);
  const call = id === undefined ? undefined : held?.[id];
  return call === undefined || Date.parse(call.expires_at) <= Date.parse(envelope.timestamp);
};

/**
 * What a request for approval, or the decision on one, has of what this host asked with, which is
 * none of its own (6.14); `undefined` for any other event. Its payload has the flags of the
 * request, for a decision the one it answers, which may be another than the last one sent: one
 * sent again is dropped by the bus as a duplicate. So a flag is the request's when the payload
 * has it and the held call's requests asked with it. A call that is gone (decided already, or run
 * out) leaves the payload alone to say so.
 */
function askedOf(turns: Readonly<TurnState>, envelope: EventEnvelope): Readonly<OwnGovernance> | undefined {
  if (!(APPROVAL_TOPICS as readonly string[]).includes(envelope.topic)) return undefined;
  const { approval_id, content_flags } = ApprovalGatePayload.parse(envelope.payload);
  const call = turns.held?.[approval_id];
  if (call === undefined) return { ...ASKED_UNKNOWN, content_flags };
  const asked = askedBy(call);
  return { routing_policy: asked.routing_policy, content_flags: asked.content_flags.filter((flag) => content_flags.includes(flag)) };
}

/**
 * Keep what the envelope's own governance leaves on the session: its restriction (6.14), and that
 * it needed approval (5.10), which a request or a decision only repeats. In the commit that takes
 * anything of the event into the session, its workfile and its cycle record too, so no state of it
 * has the one without the other.
 */
function restrictSession(turns: TurnState, envelope: EventEnvelope): void {
  const had = turns.restricted;
  const now = restrictedBy(had, envelope.event_id, envelope.governance, askedOf(turns, envelope));
  if (now !== undefined && now !== had) turns.restricted = now;
  const own = !(APPROVAL_TOPICS as readonly string[]).includes(envelope.topic);
  if (own && envelope.governance.requires_approval) turns.gated_by ??= envelope.event_id;
}

/** What the requests of a held call have asked with so far, those before it was made again too. */
function askedBy(call: HeldCall): Readonly<OwnGovernance> {
  if (call.asked === undefined) return ASKED_UNKNOWN; // an earlier build's
  return call.asked ?? call.asked_before ?? NOTHING_ASKED;
}

/** Held call `id` goes. What its requests asked with stays on the event that made it, while that is unfinished. */
function dropHeld(turns: TurnState, id: string): void {
  const call = turns.held?.[id];
  if (call === undefined) return;
  const event = turns.pending[call.key];
  if (event !== undefined) event.asked = { ...event.asked, [id]: askedWith(NOTHING_ASKED, askedBy(call)) };
  delete turns.held?.[id];
}

/** The key of the event a submission is of: one goes out as `<key>#<tries>`, or `<key>#redo<n>`. */
const eventOf = (requestId = ""): string => requestId.slice(0, Math.max(requestId.lastIndexOf("#"), 0));

/** The events an earlier build left unfinished, of which it wrote no restriction down. */
const unkept = (turns: Readonly<TurnState> | undefined) => Object.values(turns?.pending ?? {}).filter((event) => event.restriction_kept !== true);

/**
 * An earlier build kept no restriction, and may have left events it had not finished, whose
 * messages may be in the transcript: what they say of themselves is written down as the session
 * is opened, before any turn of it can go on or be finished. Each event says whether that was
 * done, not the session: that build may be put back, and take up more of them.
 */
function restrictByUnfinished(turns: TurnState): void {
  for (const event of unkept(turns)) {
    // What is kept of an approval has its governance and not its payload, so its flags are taken
    // for its own; a bare `local_only` only when no request of its call had one, or when its key
    // names no call that is held and `approvalDecision`, which repeats the request's, did not make it.
    const call = Object.values(turns.held ?? {}).find((held) => `${held.approval_id}:approved` === event.idempotency_key);
    const known = event.topic === "workflow.approved" && (call !== undefined || event.event_id === decisionEventId(event.idempotency_key));
    const asked = known ? { ...ASKED_UNKNOWN, routing_policy: (call === undefined ? ASKED_UNKNOWN : askedBy(call)).routing_policy } : undefined;
    const now = restrictedBy(turns.restricted, event.event_id, event, asked);
    if (now !== undefined && now !== turns.restricted) turns.restricted = now;
    event.restriction_kept = true;
  }
}

/** The event an earlier build left that needed approval, where it is still to be found: unfinished, or with its call held. */
const unmarkedGate = (turns: Readonly<TurnState> | undefined): string | undefined =>
  turns === undefined || turns.gated_by !== undefined
    ? undefined
    : (Object.values(turns.pending).find((event) => event.gate !== undefined)?.event_id ?? Object.values(turns.held ?? {})[0]?.key);

/** An earlier build kept no `gated_by`: written down as the session is opened, before the event or its call can go. */
function gateByUnfinished(turns: TurnState): void {
  const by = unmarkedGate(turns);
  if (by !== undefined) turns.gated_by = by;
}

/** What a request for one of the event's calls is built from, in a session `gated_by` that event. */
const gateOf = (envelope: EventEnvelope, gatedBy: string): GateContext => ({
  initiator: envelope.governance.initiator,
  pipeline: envelope.pipeline,
  hop_count: envelope.trace.hop_count,
  max_hops: envelope.trace.max_hops,
  max_attempts: envelope.durability.max_attempts,
  backoff_ms: envelope.durability.backoff_ms,
  ttl_sec: envelope.durability.ttl_sec,
  ...(envelope.governance.requires_approval ? {} : { gated_by: gatedBy }),
});

/**
 * The same for an event whose turn an earlier build left and the host finishes without its envelope:
 * from what that build kept of it, with the retry settings `bjorn run` gives. Refused instead, its
 * export would be lost, since the event is then recorded as completed.
 */
const gateKept = ({ origin }: PendingEvent, gatedBy: string): GateContext | undefined =>
  origin && {
    initiator: origin.initiator,
    pipeline: { show: origin.show, sequence: origin.sequence, shot: origin.shot },
    hop_count: origin.hop_count,
    max_hops: origin.max_hops,
    max_attempts: ENVELOPE_DEFAULTS.maxAttempts,
    backoff_ms: ENVELOPE_DEFAULTS.backoffMs,
    ttl_sec: ENVELOPE_DEFAULTS.ttlSec,
    gated_by: gatedBy,
  };

const LONG_OPS: Readonly<Record<string, InFlightKind>> = {
  cook_or_render: "cook",
  export: "export",
  queue_workflow: "generate",
};

export class PiHost implements SessionHost {
  readonly #options: PiHostOptions;
  readonly #router: LlmRouter;
  readonly #ownerId: string;
  readonly #sessions = new Map<string, OpenSession>();
  readonly #opening = new Map<string, Promise<OpenSession>>();
  /** Keeps the lease of every open session alive, between events too, until it is closed. */
  #heartbeat: ReturnType<typeof setInterval> | null = null;
  #closed = false;

  constructor(options: PiHostOptions) {
    this.#options = options;
    this.#router = options.router ?? new LlmRouter(options.audit === undefined ? {} : { audit: options.audit });
    this.#ownerId = options.ownerId ?? processOwnerId();
    // A handoff nobody publishes would stall the pipeline without a word: refused at the start.
    const handing = options.agents.all().filter((agent) => (agent.handoffs ?? []).length > 0);
    if (handing.length > 0 && (options.handoffs === undefined || options.events === undefined)) {
      const names = handing.map((agent) => agent.name).join(", ");
      throw new Error(`agents.json has handoffs for ${names}: the host needs \`handoffs\` (Handoffs.load) and \`events\` to publish them`);
    }
    mkdirSync(options.dataDir, { recursive: true });
  }

  get ownerId(): string {
    return this.#ownerId;
  }

  /** The agent an event is for: `routing.target_agent`, else the dcc in `pi_sess_<dcc>_…`. */
  agentFor(envelope: EventEnvelope): NamedAgent {
    const name = envelope.routing.target_agent;
    if (name !== undefined) {
      const agent = this.#options.agents.get(name);
      if (agent === undefined) throw new TurnFailedError(`no agent named ${name} in agents.json`);
      const named = SESSION_DCC.exec(envelope.durability.session_id)?.[1];
      if (named !== undefined && named !== agent.dcc) {
        throw new TurnFailedError(`${name} drives ${agent.dcc}, not the ${named} session ${envelope.durability.session_id}`);
      }
      return agent;
    }
    const dcc = SESSION_DCC.exec(envelope.durability.session_id)?.[1] as DccKind | undefined;
    const agent = dcc === undefined ? undefined : this.#options.agents.forDcc(dcc);
    if (agent === undefined) {
      throw new TurnFailedError(`no target_agent, and no agent for session ${envelope.durability.session_id}`);
    }
    return agent;
  }

  async prepare(envelope: EventEnvelope, signals?: { working: () => void }): Promise<PiDccAppState | null> {
    const session = await this.#open(envelope);
    // A wait in here (a lock, a recovery) extends the bus message's ack wait, as a turn's does.
    session.working = signals?.working ?? null;
    try {
      return await this.#prepare(session, envelope);
    } finally {
      session.working = null;
    }
  }

  async #prepare(session: OpenSession, envelope: EventEnvelope): Promise<PiDccAppState | null> {
    const now = this.#now();
    const previous = (await session.harness.snapshot(AppStateDoc, context))?.state ?? null;
    if (previous !== null && previous.dcc !== session.agent.dcc) {
      throw new TurnFailedError(`session ${session.sessionId} belongs to ${previous.dcc}, not ${session.agent.dcc}`);
    }
    // Before the lease, as where the session is opened: another host may have made it for its shot since.
    await this.#refuseOtherShot(session, previous, envelope);
    const takeover = previous !== null && previous.lease.owner_id !== this.#ownerId;
    if (takeover && !leaseExpired(previous.lease, now)) {
      // Taken while this process had it open: let go of the session, so a later takeover reads it afresh.
      await this.#evict(session);
      throw new LeaseHeldError(`session ${session.sessionId} is leased to ${previous.lease.owner_id}`);
    }
    // The lease first, re-checked in the commit, and only then the recovery: the sidecar calls a
    // recovery makes are slow, and a window that long would let a second host take the same
    // expired lease. (The store has no cross-process lock, so this narrows the race, no more.)
    const acquire = (current: PiDccAppState | null, quiet: boolean): PiDccAppState => {
      if (current === null) {
        const fresh = newAppState({
          sessionId: session.sessionId,
          dcc: session.agent.dcc,
          envelope,
          ownerId: this.#ownerId,
          now,
          leaseTtlSec: this.#leaseTtl(),
          sidecar: this.#sidecarState(session, now),
        });
        // An event that runs nothing moves the session nowhere, a new one neither: a decision that
        // is a store's first event names the workfile of a request this session never made.
        if (quiet) fresh.pipeline_target.workfile = "unset";
        else fresh.pipeline_target.workfile = this.#workfileOr(session, fresh.pipeline_target);
        return fresh;
      }
      // Again, in the commit: an event of another shot may have made the session since `#open` looked.
      refuseOtherShot(session.sessionId, current, envelope);
      if (current.lease.owner_id !== this.#ownerId) {
        if (!leaseExpired(current.lease, now)) {
          throw new LeaseHeldError(`session ${session.sessionId} is leased to ${current.lease.owner_id}`);
        }
        current.lease = newLease(this.#ownerId, now, this.#leaseTtl());
      } else {
        current.lease.heartbeat_at = utcTimestamp(now);
      }
      // A key already processed is a duplicate the dispatcher acks: it moves the session nowhere.
      if (!Object.hasOwn(current.processed_keys, envelope.durability.idempotency_key) && !quiet) {
        current.pipeline_target = pipelineTargetFor(envelope, current.pipeline_target);
        current.pipeline_target.workfile = this.#workfileOr(session, current.pipeline_target);
      }
      return current;
    };
    let state: PiDccAppState;
    let quiet = false;
    try {
      state = await session.root.commit(async (tx) => {
        const doc = await tx.doc(AppStateDoc);
        const turns = await tx.doc(TurnDoc);
        quiet = runsNothing(envelope, turns.held);
        const next = acquire(doc.state as PiDccAppState | null, quiet);
        if (next !== doc.state) doc.state = next;
        // Here and not first when it is admitted: the session is on the event's target from now on,
        // and the scene opened for it is what the next event finds, whether or not this one runs.
        // For one that runs nothing too: it may be the first, and the session is made from it.
        if (!Object.hasOwn(next.processed_keys, envelope.durability.idempotency_key)) restrictSession(turns, envelope);
        // Owed in the same commit as the lease, so a recovery that fails is tried again on the next event.
        if (takeover && sent(previous.in_flight).length > 0) turns.recover_from = previous.lease.owner_id;
        return JSON.parse(JSON.stringify(next)) as PiDccAppState;
      }, context);
    } catch (error) {
      if (error instanceof LeaseHeldError || this.#othersSession(error)) await this.#evict(session);
      throw error;
    }
    // A duplicate the dispatcher acks, a rejection, a request or an approval that finds nothing to
    // run runs nothing in a scene: it starts no sidecar and waits for none, and a recovery waits
    // for the next event. What ran out of time is dropped all the same.
    if (Object.hasOwn(state.processed_keys, envelope.durability.idempotency_key) || quiet) {
      return await this.#settleOwed(session, state, envelope, now, false);
    }
    // The scene comes first (6.2: scene.open on the session's attach): a recovery or a turn on a
    // sidecar with no workfile open would meet NO_SCENE_OPEN. The workfile is the latest an
    // event named; when none has, the agent's own of the shot (ADR-033), or "unset".
    const workfile = state.pipeline_target.workfile;
    try {
      await this.#openWorkfile(session, workfile, envelope.trace.trace_id);
    } catch (error) {
      // A workfile the sidecar refuses is not the session's: the next event that names none (a
      // recipe's) goes on with the one it had. One it could not open for now (busy, a rollback
      // that failed) stays, and the event is tried again.
      const had = previous?.pipeline_target.workfile ?? "unset";
      // Refused by scene.open itself: one opened whose rollback then failed is the sidecar's now.
      if (refusedWorkfile(error) && !attachReplacedScene(error) && had !== workfile) {
        await this.#commitState(session, (current) => {
          if (current !== null && current.pipeline_target.workfile === workfile) current.pipeline_target.workfile = had;
          return current;
        });
      }
      throw error;
    }
    // An open lists the workfile's own checkpoints into the state: a recovery rolls back to one.
    state = (await session.harness.snapshot(AppStateDoc, context))?.state ?? state;
    return await this.#settleOwed(session, state, envelope, now);
  }

  /**
   * The session's workfile where no event has named one (ADR-033, 5.12): the agent's own of the
   * shot, by its template in agents.json. "unset" stays for an agent that has none.
   */
  #workfileOr(session: OpenSession, target: PiDccAppState["pipeline_target"]): string {
    if (target.workfile !== "unset") return target.workfile;
    return agentWorkfile(session.agent, target) ?? "unset";
  }

  /** What `prepare` owes once the scene is open: expired holds dropped, an earlier owner's work recovered. */
  async #settleOwed(
    session: OpenSession,
    state: PiDccAppState,
    envelope: EventEnvelope,
    now: Date,
    recover = true,
  ): Promise<PiDccAppState | null> {
    const turns = await session.harness.snapshot(TurnDoc, context);
    // The decision being handled is left for #runDecision, which judges it by when it was made.
    const deciding = decidedCall(envelope);
    const due = (held: HeldCall) => Date.parse(held.expires_at) <= now.getTime() && held.approval_id !== deciding;
    if (Object.values(turns?.held ?? {}).some(due) && !(await this.#decisionsWaiting())) {
      await this.#dropExpired(session, due);
      state = (await session.harness.snapshot(AppStateDoc, context))?.state ?? state;
    }
    const owed = turns?.recover_from;
    if (owed === undefined || !recover) return state; // not recovered now: still owed, to the next event
    await this.#recover(session, state, envelope, owed);
    return (await session.harness.snapshot(AppStateDoc, context))?.state ?? null;
  }

  /**
   * Whether a decision may still be on its way: it may be one made in time, on a call that is due.
   * Where that cannot be found out the answer is yes: a call kept until the session's next event
   * costs less than an approved one that never runs.
   */
  async #decisionsWaiting(): Promise<boolean> {
    try {
      return (await this.#options.decisionsWaiting?.()) ?? false;
    } catch (error) {
      process.emitWarning(`could not find out whether a decision is waiting, so no expired call is dropped: ${String(error)}`);
      return true;
    }
  }

  /** Requests nobody decided in time: the call never runs, and its in_flight entry goes. */
  async #dropExpired(session: OpenSession, due: (held: HeldCall) => boolean): Promise<void> {
    const dropped = await session.root.commit(async (tx) => {
      const turns = await tx.doc(TurnDoc);
      const expired = Object.values(turns.held ?? {}).filter(due);
      const copies = JSON.parse(JSON.stringify(expired)) as HeldCall[];
      for (const held of copies) dropHeld(turns, held.approval_id);
      const doc = await tx.doc(AppStateDoc);
      const tasks = new Set(copies.map((held) => held.task_id));
      if (doc.state !== null) doc.state.in_flight = doc.state.in_flight.filter((task) => !tasks.has(task.task_id));
      return copies;
    }, context);
    for (const held of dropped) {
      // A call that was approved and ran (its resume turn never finished, dead-lettered) is
      // cleared, not expired: its approval line already says it ran.
      if (held.ran !== undefined) continue;
      this.#write(session, held.trace_id, {
        level: "warn",
        kind: "approval_decision",
        data: { approval_id: held.approval_id, decision: "expired", action: held.action_summary, expires_at: held.expires_at },
      });
    }
  }

  async recordKey(envelope: EventEnvelope, status: ProcessedKeyStatus): Promise<void> {
    const session = await this.#open(envelope);
    const key = envelope.durability.idempotency_key;
    try {
      await session.root.commit(async (tx) => {
        const doc = await tx.doc(AppStateDoc);
        // Again, in the commit: another shot's event may have made the session since `#open` looked.
        refuseOtherShot(session.sessionId, doc.state as PiDccAppState | null, envelope);
        if (doc.state !== null) recordProcessedKey(doc.state, key, { status, completed_at: utcTimestamp(this.#now()) });
        const turns = await tx.doc(TurnDoc);
        restrictSession(turns, envelope);
        delete turns.pending[key];
        pushCycle(turns, { event_id: envelope.event_id, action: actionOf(key), status });
      }, context);
    } catch (error) {
      if (this.#othersSession(error)) await this.#evict(session);
      throw error;
    }
  }

  /**
   * The session's own sidecar (ADR-027), started here when the session has none, with `workfile`
   * (a logical URI or a host path) open in it (6.2). A no-op while it is open; "unset" (no event
   * has named one) opens none, so the sidecar has the scene it had, or none. A sidecar whose lock
   * a call still holds when the open's wait is over is busy (SidecarBusyError), not failed.
   */
  async #openWorkfile(session: OpenSession, workfile: string, traceId: string): Promise<void> {
    const { sidecars } = this.#options;
    const { dcc } = session.agent;
    if (sidecars.ensure !== undefined && sidecars.get(session.sessionId) === undefined) {
      // A first start takes as long as the DCC takes to come up: the message is not redelivered meanwhile.
      session.working?.();
      await sidecars.ensure({ dcc, command: session.agent.sidecar_cmd, sessionId: session.sessionId });
      // The state was committed before the process existed: it names the one that is up now,
      // whatever becomes of this event.
      await this.#commitState(session, (current) => {
        if (current !== null) current.sidecar = this.#sidecarState(session, this.#now(), current.sidecar);
        return current;
      });
    } else {
      await sidecars.ensure?.({ dcc, command: session.agent.sidecar_cmd, sessionId: session.sessionId });
    }
    let opened = false;
    if (sidecars.attach !== undefined && workfile !== "unset") {
      const sent = this.#options.paths?.hostPaths(workfile) ?? workfile;
      // Read before the open: a save that lands between the two is then met at the next event,
      // where one read after it would take the older scene for the newer file.
      const stamp = await workfileStamp(sent);
      const had = (await session.harness.snapshot(TurnDoc, context))?.workfile_stamp;
      const { fresh, changed } = workfilePlan(had, stamp);
      try {
        opened = await this.#attach(session, sent, fresh);
      } catch (error) {
        // Opened (or perhaps opened: no answer), then its checkpoint not restored: the scene was
        // replaced all the same. A refused or busy open left it as it was.
        if (attachReplacedScene(error)) {
          session.reopenOwed = true;
          await this.#markReopened(session).catch(() => {}); // still owed: the next event marks
        }
        throw error;
      }
      if (opened) session.reopenOwed = true;
      // A stamp is kept only with an open, never taken for a scene that was open already
      // (Copilot on #45): that scene may be older than the file. Not committed (a crash, a
      // storage error), no stamp vouches for this file at the next event, which opens it again.
      const keep = stampAfterOpen(had, stamp, sent);
      if (opened && (keep !== had || changed)) {
        await session.root.commit(async (tx) => {
          const turns = await tx.doc(TurnDoc);
          if (keep === undefined) delete turns.workfile_stamp;
          else turns.workfile_stamp = keep;
          if (!changed) return;
          // Told to the event this open is for (the next one admitted) and to every event
          // still unfinished, whose turn goes on in the scene that was opened.
          turns.workfile_changed = true;
          for (const entry of Object.values(turns.pending)) entry.workfile_changed = true;
        }, context);
      }
    }
    if (session.reopenOwed === true) await this.#markReopened(session);
    if (sidecars.attach === undefined || workfile === "unset") return;
    // The state's checkpoints are the sidecar's stack: listed again after an open, and when the
    // sidecar is another process than the one last listed (a respawn keeps only what it can restore).
    const on = this.#sidecarIdentity(session) ?? "?";
    if (opened || session.listedOn !== on) {
      const checkpoints = await this.#listCheckpoints(session, traceId);
      // What the worker says of the scene it has now (6.9): read after an open, and from a
      // respawned sidecar, whose scene is the checkpoint's.
      const dccContext = await this.#readDccContext(session, traceId);
      if (checkpoints !== undefined || dccContext !== undefined) {
        await this.#commitState(session, (current) => {
          if (current !== null && checkpoints !== undefined) current.checkpoints = checkpoints;
          if (current !== null && dccContext !== undefined) current.dcc_context = dccContext;
          return current;
        });
      }
      if (checkpoints !== undefined) session.listedOn = on;
    }
  }

  /**
   * `scene.open` through the supervisor. It takes the single-mutation lock: met while a call of
   * this session still holds it (-32005: a cook that outlived its turn), it is backed off and
   * tried again until the open's own timeout. After that the event is handed back as busy, which
   * no more counts as a failure than the lock does (6.5, 5.11).
   */
  async #attach(session: OpenSession, workfile: string, fresh: boolean): Promise<boolean> {
    const deadline = Date.now() + (this.#options.openWaitMs ?? OPEN_TIMEOUT_MS);
    for (let tries = 1; ; tries++) {
      try {
        return await this.#options.sidecars.attach!(session.sessionId, workfile, fresh);
      } catch (error) {
        const locked = error instanceof RpcCallError && error.code === ERROR_CODES.BUSY_LOCKED && !attachReplacedScene(error);
        if (!locked) throw error;
        const wait = Math.min(BUSY_BACKOFF_MS * tries, BUSY_BACKOFF_MAX_MS);
        if (Date.now() + wait >= deadline) {
          throw new SidecarBusyError(`the ${session.agent.dcc} sidecar of ${session.sessionId} is still locked by a call under way`);
        }
        session.working?.();
        await new Promise((done) => setTimeout(done, wait));
      }
    }
  }

  /**
   * The session's workfile was opened again, which drops whatever no checkpoint holds: each of
   * its unfinished events that changed the scene has its changes redone. Owed until committed.
   */
  async #markReopened(session: OpenSession): Promise<void> {
    await session.root.commit(async (tx) => {
      for (const entry of Object.values((await tx.doc(TurnDoc)).pending)) {
        if (entry.mutated === true) entry.reopened = true;
        delete entry.preview; // of the scene before; one rendered from here on is shown
      }
    }, context);
    session.reopenOwed = false;
  }

  async runTurn(envelope: EventEnvelope, signals: { working: () => void }): Promise<void> {
    const session = await this.#open(envelope);
    session.working = signals.working;
    session.approving = approvedInTime(envelope);
    try {
      // The scene again: a no-op when `prepare` just opened it, and the sidecar's start for a
      // host driven without one. A rejection, a request or an approval that finds nothing to run
      // needs none, nor the drain of a crashed turn, which needs its own workfile: that waits for
      // the session's next event. (Judged as `prepare` judged it: nothing was held since.)
      if (!runsNothing(envelope, (await session.harness.snapshot(TurnDoc, context))?.held)) {
        const workfile = (await session.harness.snapshot(AppStateDoc, context))?.state?.pipeline_target.workfile ?? "unset";
        await this.#openWorkfile(session, workfile, envelope.trace.trace_id);
        await this.#drainOthers(session, envelope.durability.idempotency_key, workfile, envelope.trace.trace_id);
      }
      if (envelope.topic === "workflow.approved" || envelope.topic === "workflow.rejected") {
        await this.#runDecision(session, envelope);
      } else if (envelope.topic === "workflow.approval_requested") {
        // A request is for a person, not an agent: nothing to run.
        await this.recordKey(envelope, "skipped");
      } else {
        await this.#runEvent(session, envelope);
      }
    } finally {
      session.working = null;
      session.approving = undefined;
    }
  }

  /** The current state of a session this host has open. */
  async state(sessionId: string): Promise<PiDccAppState | null> {
    const session = this.#sessions.get(sessionId);
    return session === undefined ? null : ((await session.harness.snapshot(AppStateDoc, context))?.state ?? null);
  }

  async #evict(session: OpenSession): Promise<void> {
    this.#sessions.delete(session.sessionId);
    this.#stopHeartbeatIfIdle();
    await session.harness.close(context);
  }

  async close(): Promise<void> {
    this.#closed = true;
    // A session still opening is closed too, once it is open, so none outlives this.
    await Promise.allSettled([...this.#opening.values()]);
    const sessions = [...this.#sessions.values()];
    this.#sessions.clear();
    this.#stopHeartbeatIfIdle();
    await Promise.all(sessions.map((session) => session.harness.close(context)));
  }

  // --- one event ---

  /** The event's pending record, made current; created on its first run. */
  async #admit(session: OpenSession, envelope: EventEnvelope): Promise<PendingEvent> {
    const key = envelope.durability.idempotency_key;
    return session.root.commit(async (tx) => {
      const turns = await tx.doc(TurnDoc);
      turns.current = key;
      restrictSession(turns, envelope); // as `prepare` has, for a host driven without one
      // The event a changed workfile was opened again for (ADR-037) is the one admitted next,
      // new or not: an event after it is not told of an open made before this one's work.
      const changed = turns.workfile_changed === true;
      delete turns.workfile_changed;
      const gate = turns.gated_by === undefined ? undefined : gateOf(envelope, turns.gated_by);
      const known = turns.pending[key];
      if (known !== undefined && changed) known.workfile_changed = true;
      if (known !== undefined && gate !== undefined) known.gate ??= gate; // taken up before the session was gated
      // A new try runs in the session's workfile, which another event may have changed since the last one.
      const workfile = (await tx.doc(AppStateDoc)).state?.pipeline_target.workfile;
      if (known !== undefined && workfile !== undefined && workfile !== "unset") known.workfile = workfile;
      // A deep copy: the draft and everything in it are only valid inside the commit.
      if (known !== undefined) return JSON.parse(JSON.stringify(known)) as PendingEvent;
      // An approval goes on with the chain its held call belongs to: what the call exports is
      // handed on in the name of whoever started that chain, not of the person who decided.
      const approved =
        envelope.topic === "workflow.approved" ? turns.held?.[String((envelope.payload as JsonObject).approval_id)] : undefined;
      const fresh: PendingEvent = {
        event_id: envelope.event_id,
        topic: envelope.topic,
        trace_id: envelope.trace.trace_id,
        idempotency_key: key,
        agent: session.agent.name,
        auth_scope: [...envelope.governance.auth_scope],
        routing_policy: envelope.governance.routing_policy,
        content_flags: [...envelope.governance.content_flags],
        tries: 1,
        origin: {
          initiator: approved?.initiator ?? envelope.governance.initiator,
          show: envelope.pipeline.show,
          sequence: envelope.pipeline.sequence,
          shot: envelope.pipeline.shot,
          hop_count: envelope.trace.hop_count,
          max_hops: envelope.trace.max_hops,
        },
        restriction_kept: true,
      };
      if (workfile !== undefined && workfile !== "unset") fresh.workfile = workfile;
      if (changed) fresh.workfile_changed = true;
      if (gate !== undefined) fresh.gate = gate;
      turns.pending[key] = structuredClone(fresh);
      return fresh;
    }, context);
  }

  /**
   * Run the event's turn to its end. `content` replaces the event's own prompt (a resumed
   * session is told what was approved), under the header `provenance` gives it.
   */
  async #runEvent(session: OpenSession, envelope: EventEnvelope, resume?: { content: string; provenance: Provenance }): Promise<void> {
    const key = envelope.durability.idempotency_key;
    let pending = await this.#admit(session, envelope);
    session.triggers = new TriggerCounter();
    const triggers = envelope.routing.mode === "a2a_task" ? ["a2a_negotiation"] : [];
    session.route = this.#router.start(await this.#routeContext(session, pending), triggers);
    await session.root.configure(
      { model: modelRef(session.route), maxTurns: session.agent.max_turns_per_event },
      context,
    );
    // A prompt that never reached the transcript (withdrawn before it was placed) is sent again.
    const ask = async (entry: PendingEvent) => {
      // Every message opens with who wrote it, what caused it and what the task is; asked
      // again, an event has the header it had.
      const of = resume?.provenance ?? eventProvenance(envelope);
      const body = resume?.content ?? prompt(envelope);
      const submission = await session.root.submit(
        {
          type: "input",
          content: withProvenance(
            of,
            ...(entry.workfile_changed === true ? [WORKFILE_CHANGED_NOTICE] : []),
            ...(entry.again === undefined ? [] : [AGAIN_NOTICE[entry.again]]),
            body,
          ),
          requestId: `${key}#${entry.tries}`,
          entry: { kind: PromptEntry.kind, data: { key } },
        },
        context,
      );
      return submission.wait(context);
    };
    if (pending.placed === true && !(await this.#goesOn(session, key, `${key}#${pending.tries}`))) {
      pending = await this.#askAgain(session, key, pending);
    }
    let waited: Awaited<ReturnType<typeof ask>>;
    if (pending.placed === true) {
      const continued = await session.root.submit({ type: "continue", requestId: `${key}#${pending.tries}` }, context);
      waited = await continued.wait(context);
      // Nothing to continue: the transcript ends with an answer (the event's own, cut off). The
      // event is asked anew, under its next request id.
      if (waited.status === "unanswered" && waited.reason === "nothing_to_answer") {
        pending = await this.#askAgain(session, key, pending);
        waited = await ask(pending);
      }
    } else {
      waited = await ask(pending);
    }
    // Its answer stands, and its changes do not (a restart). A redo's notice names no event, so it
    // is sent only where the event's own prompt is the last; otherwise the event is asked again.
    const owed = waited.status === "done" ? (await session.harness.snapshot(TurnDoc, context))?.pending[key] : undefined;
    if (owed !== undefined && (owed.redo !== undefined || this.#rolledBack(session, owed))) {
      const redo = owed.redo ?? (owed.restarts ?? 0) + 1;
      if (!(await this.#goesOn(session, key, `${key}#redo${redo}`))) {
        pending = await this.#askAgain(session, key, owed);
        waited = await ask(pending);
      }
    }
    const settled = await this.#redoAfterRestarts(session, key, waited);
    if (settled.status === "done") {
      await this.#finish(session, key, "completed");
      return;
    }
    await this.#unanswered(session, key, pending, settled);
    throw new TurnFailedError(`the turn for ${key} ended unanswered: ${settled.reason ?? "unknown"}`);
  }

  /**
   * A continue, or a redo's notice, would go on with this event's own turn. It is read after
   * whatever the transcript ends with, under the gate of the event that sends it, so the newest
   * prompt has to be this event's.
   * One that went out before the host died has its own outcome, whatever came after it.
   */
  async #goesOn(session: OpenSession, key: string, requestId: string): Promise<boolean> {
    const { root } = session;
    if (await root.commit(async (tx) => (await tx.submissionByRequest(root.id, requestId)) !== undefined, context)) return true;
    let page = await root.entries({}, 50, undefined, context); // newest first
    for (;;) {
      // A plain user entry is a prompt of an earlier build, which does not say whose it is.
      const prompt = page.items.find((entry) => PromptEntry.is(entry) || UserEntry.is(entry));
      if (prompt !== undefined) return PromptEntry.is(prompt) && prompt.data.key === key;
      if (page.next === undefined) return false;
      page = await root.entries({}, 50, page.next, context);
    }
  }

  /**
   * The event's run, or its redo, ended with no answer: the next try has a request id of its own,
   * so that it is not judged by what settled before it. In one commit, for a host that dies here.
   */
  async #unanswered(session: OpenSession, key: string, pending: PendingEvent, settled: SettledSubmissionRecord): Promise<void> {
    const placed = settled.type === "input" ? settled.entry !== undefined : pending.placed === true;
    await session.root.commit(async (tx) => {
      const entry = (await tx.doc(TurnDoc)).pending[key];
      if (entry === undefined) return;
      entry.tries = pending.tries + 1;
      delete entry.redo;
      if (placed) {
        entry.placed = true;
        delete entry.again; // said, in the transcript
      }
    }, context);
  }

  /**
   * The event's continue found nothing to answer: its prompt goes out again as a new submission
   * (`tries` names it), saying what holds of the changes its earlier run made. Rolled back since
   * (a restart, a reopen), they are redone on this prompt: counted and marked as a redo is, so the
   * answer is not taken for one made before the rollback. So are those of a redo that was asked
   * and never got to change the scene. Committed before the prompt is sent, so a host that dies
   * in between sends the same one.
   */
  async #askAgain(session: OpenSession, key: string, pending: PendingEvent): Promise<PendingEvent> {
    const rolledBack = this.#rolledBack(session, pending);
    const restarts = (pending.restarts ?? 0) + 1;
    if (rolledBack && restarts > MAX_REDOS) throw this.#tooManyRollbacks(session, key, restarts);
    // A redo asked earlier and cut short before it changed anything (a rollback counted, nothing
    // mutated since) left the scene without the event's changes too: said again, not counted again.
    const redoOwed = pending.mutated !== true && (pending.restarts ?? 0) > 0;
    const again: AskedAgain = rolledBack || redoOwed ? "gone" : pending.mutated === true ? "kept" : "plain";
    return session.root.commit(async (tx) => {
      // A deep copy when the entry is gone (settled meanwhile): nothing is written for it.
      const entry = (await tx.doc(TurnDoc)).pending[key] ?? (JSON.parse(JSON.stringify(pending)) as PendingEvent);
      entry.tries = pending.tries + 1;
      entry.again = again;
      delete entry.placed;
      delete entry.redo; // this prompt is the redo
      if (rolledBack) {
        entry.restarts = restarts;
        delete entry.mutated;
        delete entry.sidecar;
        delete entry.reopened;
      }
      // A copy: the draft is only valid inside the commit.
      return JSON.parse(JSON.stringify(entry)) as PendingEvent;
    }, context);
  }

  /**
   * `workflow.approved` or `workflow.rejected` for a held call (ADR-025). Approved: the call runs
   * with the idempotency key it would have had, then the session resumes with a turn that tells
   * the model what ran. Rejected, or decided after it expired: the call is dropped, unrun.
   * A decision with nothing held (decided already, expired, or never asked here) only records its key.
   */
  async #runDecision(session: OpenSession, envelope: EventEnvelope): Promise<void> {
    const payload = ApprovalGatePayload.parse(envelope.payload);
    const decision = envelope.topic === "workflow.approved" ? "approved" : "rejected";
    const id = payload.approval_id;
    const held = (await session.harness.snapshot(TurnDoc, context))?.held?.[id];
    const audit = (level: "info" | "warn", extra: JsonObject) =>
      this.#write(session, envelope.trace.trace_id, {
        level,
        kind: "approval_decision",
        event_id: envelope.event_id,
        idempotency_key: envelope.durability.idempotency_key,
        data: {
          approval_id: id,
          decision,
          decision_by: payload.decision_by ?? "",
          ...(payload.reason === null ? {} : { reason: payload.reason }),
          ...extra,
        },
      });
    // Expired if decided after it ran out (5.10), by the decision's own time: a timely decision
    // that reaches a busy host late still counts.
    const expired = held !== undefined && Date.parse(held.expires_at) <= Date.parse(envelope.timestamp);
    if (held === undefined || decision === "rejected" || expired) {
      audit(held === undefined || expired ? "warn" : "info", held === undefined ? { held: false } : { action: held.action_summary, ran: false, ...(expired ? { expired: true } : {}) });
      await this.#settleDecision(session, envelope, held);
      return;
    }
    let ran = held.ran;
    if (ran === undefined) {
      const pending = await this.#admit(session, envelope);
      const answer = await this.#execute(
        session,
        pending,
        "scene.mutate",
        held.params as unknown as ParamsOf<"scene.mutate">,
        held.task_id,
        undefined,
        `${held.key}:${held.task_id}`,
      );
      const text = answer.output.map((part) => part.text).join("");
      const failed = "isError" in answer && answer.isError === true;
      ran = failed ? `it failed: ${text}` : text;
      // Written once the call has answered, so a failed call is not recorded as run.
      audit(failed ? "warn" : "info", { action: held.action_summary, ran: !failed });
      const result = ran;
      await session.root.commit(async (tx) => {
        const entry = (await tx.doc(TurnDoc)).held?.[id];
        if (entry !== undefined) entry.ran = result;
      }, context);
    }
    // Who approved and why are a person's words, and the summary is of the model's own
    // arguments: quoted, as the header's names are. The call's result is the worker's: one line.
    const approver = payload.decision_by ?? "someone";
    const by = `${named(approver)}${payload.reason ? ` (reason: ${named(payload.reason, REASON_MAX)})` : ""}`;
    const content = [
      `Approval ${id} was given by ${by}. The scene.mutate held for it (${named(held.action_summary, SUMMARY_MAX)}) has now run, with this result:`,
      flat(ran),
      `Carry on with event ${named(held.key)} from there: finish what it still needs, then answer with what you did.`,
    ].join("\n");
    await this.#runEvent(session, envelope, { content, provenance: approvalProvenance(id, approver) });
  }

  /** A decision that runs nothing: drop the held call and its in_flight entry, record the key. */
  async #settleDecision(session: OpenSession, envelope: EventEnvelope, held: HeldCall | undefined): Promise<void> {
    const key = envelope.durability.idempotency_key;
    const now = this.#now();
    await session.root.commit(async (tx) => {
      const turns = await tx.doc(TurnDoc);
      restrictSession(turns, envelope); // before its call goes, which knows what was asked
      if (held !== undefined) dropHeld(turns, held.approval_id);
      delete turns.pending[key];
      pushCycle(turns, { event_id: envelope.event_id, action: actionOf(key), status: "completed" });
      const doc = await tx.doc(AppStateDoc);
      if (doc.state !== null) {
        if (held !== undefined) doc.state.in_flight = doc.state.in_flight.filter((task) => task.task_id !== held.task_id);
        recordProcessedKey(doc.state, key, { status: "completed", completed_at: utcTimestamp(now) });
      }
    }, context);
  }

  /**
   * What an earlier process left unfinished (a crash), before this event's turn: the next submit
   * goes on with all of it, and its calls would be this event's, with this event's gate. Each
   * event still pending settles first, in order. A turn whose event was given up is aborted.
   */
  async #drainOthers(session: OpenSession, key: string, workfile: string, traceId: string): Promise<void> {
    const turns = await session.harness.snapshot(TurnDoc, context);
    const inspection = await session.harness.inspect(context);
    const known = [key, ...Object.keys(turns?.pending ?? {})];
    // A write is Pi Durable's own (a compaction's summary, queued behind a run): no event's, and it runs nothing.
    const givenUp = inspection.submissions.some((s) => s.type !== "write" && !known.includes(eventOf(s.requestId)));
    if (givenUp) await session.root.abort(context);
    let moved = false;
    for (const [other, pending] of Object.entries(turns?.pending ?? {})) {
      if (other === key) continue;
      const record = inspection.submissions.find((s) => eventOf(s.requestId) === other);
      if (record === undefined) continue; // never admitted, or settled: its own redelivery handles it
      // Its turn goes on in the workfile it was given, not in the one this event names.
      // (Opening it again drops its changes, which no checkpoint holds: #markReopened.) Opened
      // whatever the last turn left open; a no-op when it is open.
      if (pending.workfile !== undefined) {
        await this.#openWorkfile(session, pending.workfile, pending.trace_id);
        moved = true;
      }
      await session.root.commit(async (tx) => {
        (await tx.doc(TurnDoc)).current = other;
      }, context);
      const submission = await session.harness.submission(record.id, context);
      const waited = await submission?.wait(context);
      const settled = waited === undefined ? undefined : await this.#redoAfterRestarts(session, other, waited);
      if (settled === undefined) continue;
      if (settled.status !== "done") {
        await this.#unanswered(session, other, pending, settled);
        continue;
      }
      try {
        await this.#finish(session, other, "completed");
      } catch (error) {
        // Its handoff is its own to publish (6.9): the event that drained it is not failed for
        // it. The key stays unrecorded, so its own redelivery finds the turn answered and
        // publishes.
        if (!(error instanceof HandoffNotPublishedError)) throw error;
        process.emitWarning(`${error.message}: left to the event's own retry`);
      }
    }
    if (moved) await this.#openWorkfile(session, workfile, traceId);
  }

  /**
   * A run that answered, but whose changes a sidecar restart rolled back (the respawn's handshake
   * reloads the latest verified checkpoint), is not done: the model is told and redoes them.
   */
  async #redoAfterRestarts<T extends { status: "done" | "unanswered" }>(
    session: OpenSession,
    key: string,
    first: T,
  ): Promise<T> {
    let settled = first;
    while (settled.status === "done") {
      const pending = (await session.harness.snapshot(TurnDoc, context))?.pending[key];
      if (pending === undefined) return settled;
      let redo = pending.redo;
      if (redo === undefined) {
        if (!this.#rolledBack(session, pending)) return settled;
        const next = (pending.restarts ?? 0) + 1;
        if (next > MAX_REDOS) throw this.#tooManyRollbacks(session, key, next);
        redo = next;
        await session.root.commit(async (tx) => {
          const entry = (await tx.doc(TurnDoc)).pending[key];
          if (entry === undefined) return;
          entry.redo = next;
          entry.restarts = next;
          delete entry.mutated;
          delete entry.sidecar;
          delete entry.reopened;
        }, context);
      }
      const submission = await session.root.submit(
        {
          type: "input",
          content: withProvenance(HOST_NOTICE, RESTART_NOTICE),
          requestId: `${key}#redo${redo}`,
          entry: { kind: PromptEntry.kind, data: { key } },
        },
        context,
      );
      settled = (await submission.wait(context)) as unknown as T;
      if (settled.status !== "done") return settled; // still owed, until #unanswered counts the try
      await session.root.commit(async (tx) => {
        const entry = (await tx.doc(TurnDoc)).pending[key];
        if (entry !== undefined) delete entry.redo;
      }, context);
    }
    return settled;
  }

  /**
   * The scene was rolled back under the event's changes: its sidecar is another process than the
   * one they were made in (a respawn reloads the latest verified checkpoint), or its workfile was
   * opened again.
   *
   * Throws where the event changed the scene and its sidecar is not up: the worker the changes
   * were made in is gone, and the one started in its place has a pid and takes no call yet. A
   * redo asked now would fail in it and be spent, so the try fails and the next finds the
   * worker (ADR-034).
   */
  #rolledBack(session: OpenSession, pending: Readonly<PendingEvent>): boolean {
    if (pending.mutated !== true) return false;
    const status = this.#options.sidecars.get(session.sessionId)?.state().status;
    if (pending.sidecar !== undefined && status !== undefined && status !== "warm" && status !== "busy") {
      throw new TurnFailedError(
        `the ${session.agent.dcc} sidecar of ${session.sessionId} is not up (${status}): the changes ${pending.event_id} made are redone once it is`,
      );
    }
    const now = this.#sidecarIdentity(session);
    const restarted = pending.sidecar !== undefined && now !== undefined && pending.sidecar !== now;
    return restarted || pending.reopened === true;
  }

  #tooManyRollbacks(session: OpenSession, key: string, times: number): TurnFailedError {
    return new TurnFailedError(`the ${session.agent.dcc} scene was rolled back under ${key} ${times} times (a sidecar restart or a workfile opened again)`);
  }

  #sidecarIdentity(session: OpenSession): string | undefined {
    const state = this.#options.sidecars.get(session.sessionId)?.state();
    return state === undefined || state.pid === null ? undefined : `${state.pid}@${state.endpoint}`;
  }

  async #finish(session: OpenSession, key: string, status: ProcessedKeyStatus): Promise<void> {
    const before = await session.harness.snapshot(TurnDoc, context);
    const pending = before?.pending[key];
    // An event that changed the scene ends on a checkpoint of its result, so no later rollback
    // undoes it. Its key is the event's: a retry of this step makes no second one.
    let eventCheckpoint: string | undefined;
    let checkpoints: Checkpoint[] | undefined;
    if (status === "completed" && pending?.mutated === true) {
      // Through #request: another call's lock (-32005) is waited out, not taken for a failed turn,
      // for as long as a mutate may hold it, since a create waits on the same lock.
      const created = await this.#request(session, "scene.checkpoint", { action: "create" }, {
        traceId: pending.trace_id,
        idempotencyKey: `${key}:event_checkpoint`,
        timeoutMs: this.#options.mutateTimeoutMs ?? 600_000,
        signal: undefined,
      });
      eventCheckpoint = created.result.checkpoint_ref ?? undefined;
      checkpoints = await this.#listCheckpoints(session, pending.trace_id);
    }
    // Published before the key is recorded: a host that dies in between publishes again, and the
    // bus drops the duplicate. One that cannot be published fails this try, and the retry finds
    // the turn answered and comes straight back here.
    const emitted = status === "completed" ? await this.#handOff(session, key, pending, before?.held) : [];
    const now = this.#now();
    await session.root.commit(async (tx) => {
      const turns = await tx.doc(TurnDoc);
      delete turns.pending[key];
      // An approval's resume turn done, however it got finished (its own run, or another event
      // draining it after a crash): its held call goes in the commit that records the key.
      for (const held of Object.values(turns.held ?? {})) {
        if (`${held.approval_id}:approved` === key) dropHeld(turns, held.approval_id);
      }
      const doc = await tx.doc(AppStateDoc);
      if (doc.state !== null) {
        const entry: ProcessedKey = { status, completed_at: utcTimestamp(now) };
        if (pending?.artifact_uri !== undefined) entry.artifact_uri = pending.artifact_uri;
        recordProcessedKey(doc.state, key, entry);
        if (checkpoints !== undefined) doc.state.checkpoints = checkpoints;
        doc.state.lease.heartbeat_at = utcTimestamp(now);
        doc.state.sidecar = this.#sidecarState(session, now, doc.state.sidecar);
      }
      const cycle: CycleRecord = { event_id: pending?.event_id ?? key, action: actionOf(key), status };
      if (eventCheckpoint !== undefined) cycle.checkpoint_ref = eventCheckpoint;
      if (pending?.artifact_uri !== undefined) cycle.artifact_uri = pending.artifact_uri;
      if (emitted.length > 0) cycle.emitted_topic = [...new Set(emitted)].join(", ");
      pushCycle(turns, cycle);
    }, context);
  }

  /**
   * The agent's handoffs for an event that completed with an exported file (6.9): one event each,
   * the topics returned. None while a call of the event is held for approval (the decision's own
   * event hands on what it exports), and none for a file a validation failed after.
   */
  async #handOff(
    session: OpenSession,
    key: string,
    pending: PendingEvent | undefined,
    held: Readonly<Record<string, HeldCall>> | undefined,
  ): Promise<string[]> {
    const handoffs = this.#options.handoffs?.of(session.agent.name) ?? [];
    const publisher = this.#options.events;
    if (handoffs.length === 0 || publisher === undefined) return [];
    if (pending?.artifact_uri === undefined || pending.artifact_failed === true) return [];
    if (Object.values(held ?? {}).some((call) => call.key === key)) return [];
    const origin = pending.origin;
    if (origin === undefined) {
      // Admitted by a build that kept no origin, and finished by this one.
      process.emitWarning(`${key} was admitted without what its handoffs need: none is published`);
      return [];
    }
    const artifact = pending.artifact_uri;
    const topics: string[] = [];
    for (const handoff of handoffs) {
      // For each one: a person may set a flag while the one before is published.
      const { routing_policy, content_flags } = await this.#governance(session.harness, pending);
      try {
        const envelope = handoffEnvelope(
          handoff,
          {
            agent: session.agent.name,
            session_id: session.sessionId,
            event_id: pending.event_id,
            idempotency_key: key,
            trace_id: pending.trace_id,
            ...origin,
            routing_policy,
            content_flags,
            // The sidecar reports the host's path; the next agent is told the logical one.
            artifact_uri: this.#options.paths?.toLogical(artifact) ?? artifact,
          },
          this.#now(),
        );
        await publisher.publish(envelope);
        topics.push(envelope.topic);
      } catch (error) {
        throw new HandoffNotPublishedError(`the handoff ${handoff.recipe.name} of ${key} was not published: ${(error as Error).message}`);
      }
    }
    return topics;
  }

  // --- the session ---

  async #open(envelope: EventEnvelope): Promise<OpenSession> {
    const sessionId = envelope.durability.session_id;
    // Every event names its agent, whether the session is open already or not.
    const agent = this.agentFor(envelope);
    let session = this.#sessions.get(sessionId);
    if (session === undefined) {
      if (this.#closed) throw new TurnFailedError("the Pi host is closed");
      let opening = this.#opening.get(sessionId);
      if (opening === undefined) {
        opening = this.#start(sessionId, agent, envelope).finally(() => this.#opening.delete(sessionId));
        this.#opening.set(sessionId, opening);
      }
      session = await opening;
    }
    if (session.agent.name !== agent.name) {
      throw new TurnFailedError(`session ${sessionId} is ${session.agent.name}'s, not ${agent.name}'s`);
    }
    // One this host has open already: `#start` looked at one it opened for this event.
    await this.#refuseOtherShot(session, (await session.harness.snapshot(AppStateDoc, context))?.state, envelope);
    return session;
  }

  /** `refuseOtherShot` for a session this host has open. */
  async #refuseOtherShot(session: OpenSession, state: PiDccAppState | null | undefined, envelope: EventEnvelope): Promise<void> {
    try {
      refuseOtherShot(session.sessionId, state, envelope);
    } catch (error) {
      if (this.#othersSession(error)) await this.#evict(session);
      throw error;
    }
  }

  /** Refused as another shot's, and another host's: made there while this host was opening it, so this one lets go of it. */
  #othersSession(error: unknown): boolean {
    return error instanceof OtherShotError && error.owner !== this.#ownerId;
  }

  async #start(sessionId: string, agent: NamedAgent, envelope: EventEnvelope): Promise<OpenSession> {
    if (!SESSION_ID.test(sessionId)) throw new TurnFailedError(`session_id ${sessionId} cannot name a file`);
    const file = join(this.#options.dataDir, `${sessionId}.sqlite`);
    // Opening to write recovers the session's tasks, which is a write: look at the lease first, as
    // a viewer, so nothing is touched while another live process owns it (one process per file).
    const viewer = await Harness.open(
      await openNodeSqliteStorage(file),
      { models: this.#options.models, registry: createRegistry(), readOnly: true },
      context,
    );
    let state: PiDccAppState | null | undefined;
    let pending: Readonly<Record<string, PendingEvent>>;
    try {
      state = (await viewer.snapshot(AppStateDoc, context))?.state;
      pending = (await viewer.snapshot(TurnDoc, context))?.pending ?? {};
    } finally {
      await viewer.close(context);
    }
    // Before the lease, and before anything of the session is touched: no wait makes it this shot's.
    // What two shots shared first, and here alone: it is told to either shot's event, and opening
    // to write goes on with an interrupted turn, the other shot's too.
    refuseShared(sessionId, state, pending);
    refuseOtherShot(sessionId, state, envelope);
    const lease = state?.lease;
    if (lease !== undefined && lease.owner_id !== this.#ownerId && !leaseExpired(lease, this.#now())) {
      throw new LeaseHeldError(`session ${sessionId} is leased to ${lease.owner_id}`);
    }
    const storage = await openNodeSqliteStorage(file);
    const session: OpenSession = {
      sessionId,
      agent,
      harness: undefined as unknown as Harness,
      root: undefined as unknown as Conversation,
      working: null,
      triggers: new TriggerCounter(),
      route: null,
    };
    // An interrupted turn may go on, and ask its model or run its tool, once the harness is open:
    // both wait until what an earlier build's events say of themselves is written down.
    let opened: (harness: Harness) => void = () => {};
    let failed: (error: unknown) => void = () => {};
    const opening = new Promise<Harness>((done, fail) => ((opened = done), (failed = fail)));
    opening.catch(() => {}); // told to whoever waits for it, and by this method's own throw
    const registry = createRegistry();
    registry.install(this.#extension(session, opening));
    const models = guardedModels(this.#options.models, async (llm) => this.#checkRequest(session, await opening, llm));
    const harness = await Harness.open(
      storage,
      { models, registry, ...(this.#options.settings ? { settings: this.#options.settings } : {}) },
      context,
    );
    session.harness = harness;
    try {
      session.root = await harness.root(context, {
        agent: { model: modelRef({ tier: "primary", llm: agent.primary_llm }), maxTurns: agent.max_turns_per_event },
      });
      const left = await harness.snapshot(TurnDoc, context);
      if (unkept(left).length > 0 || unmarkedGate(left) !== undefined) {
        await session.root.commit(async (tx) => {
          const turns = await tx.doc(TurnDoc);
          restrictByUnfinished(turns);
          gateByUnfinished(turns);
        }, context);
      }
      if (this.#closed) throw new TurnFailedError("the Pi host is closed");
    } catch (error) {
      // Nothing else knows of this harness: left open, it would hold the store's file.
      failed(error);
      await harness.close(context);
      throw error;
    }
    opened(harness);
    this.#sessions.set(sessionId, session);
    this.#heartbeat ??= setInterval(() => void this.#beatAll(), (this.#leaseTtl() * 1000) / 3);
    this.#heartbeat.unref?.();
    return session;
  }

  /** 5.3: the lease ran out under another owner. Reconcile in_flight work with the sidecar. */
  async #recover(session: OpenSession, state: PiDccAppState, envelope: EventEnvelope, previousOwner: string): Promise<void> {
    const settle = () =>
      session.root.commit(async (tx) => {
        delete (await tx.doc(TurnDoc)).recover_from;
      }, context);
    const running = sent(state.in_flight);
    if (running.length === 0) return settle(); // Pi Durable resumes the interrupted turn itself
    const options = (key: string) => ({
      traceId: envelope.trace.trace_id,
      sessionId: session.sessionId,
      idempotencyKey: `recover:${session.sessionId}:${key}:${Date.now()}`,
      timeoutMs: this.#options.rpcTimeoutMs ?? 30_000,
    });
    const client = this.#options.sidecars.client(session.sessionId);
    const ping = await client.call("worker.ping", {}, options("ping"));
    if (ping.status === "busy") return settle(); // still working: leave in_flight for the resumed turn
    const checkpoint = latestVerifiedCheckpoint(state);
    if (checkpoint !== undefined) {
      await client.call("scene.checkpoint", { action: "rollback", checkpoint_ref: checkpoint.checkpoint_id }, options("rollback"));
    }
    const checkpoints = await this.#listCheckpoints(session, envelope.trace.trace_id);
    const dccContext = checkpoint === undefined ? undefined : await this.#readDccContext(session, envelope.trace.trace_id);
    this.#write(session, envelope.trace.trace_id, {
      level: "warn",
      kind: "checkpoint_rollback",
      ...(checkpoint === undefined ? {} : { checkpoint_ref: checkpoint.checkpoint_id }),
      data: {
        reason: "lease_expired",
        previous_owner: previousOwner,
        in_flight: running.map((task) => task.task_id),
        rolled_back: checkpoint !== undefined,
      },
    });
    // One commit: in_flight is reconciled and the recovery no longer owed, or neither.
    await session.root.commit(async (tx) => {
      const doc = await tx.doc(AppStateDoc);
      if (doc.state !== null) {
        // A call held for approval was never sent, so there is nothing of it to reconcile: it stays.
        doc.state.in_flight = doc.state.in_flight.filter((task) => task.status === "awaiting_approval");
        if (checkpoints !== undefined) doc.state.checkpoints = checkpoints;
        if (dccContext !== undefined) doc.state.dcc_context = dccContext;
      }
      const turns = await tx.doc(TurnDoc);
      // Rolled back, the scene is no longer the one an event's preview is a picture of.
      if (checkpoint !== undefined) for (const pending of Object.values(turns.pending)) delete pending.preview;
      delete turns.recover_from;
    }, context);
  }

  async #beatAll(): Promise<void> {
    await Promise.all([...this.#sessions.values()].map((session) => this.#beat(session)));
  }

  #stopHeartbeatIfIdle(): void {
    if (this.#sessions.size > 0 || this.#heartbeat === null) return;
    clearInterval(this.#heartbeat);
    this.#heartbeat = null;
  }

  async #beat(session: OpenSession): Promise<void> {
    try {
      await this.#commitState(session, (state) => {
        if (state !== null && state.lease.owner_id === this.#ownerId) state.lease.heartbeat_at = utcTimestamp(this.#now());
        return state;
      });
    } catch (error) {
      process.emitWarning(`lease heartbeat for ${session.sessionId} failed: ${(error as Error).message}`);
    }
  }

  async #commitState(
    session: OpenSession,
    change: (state: PiDccAppState | null) => PiDccAppState | null,
  ): Promise<PiDccAppState | null> {
    return session.root.commit(async (tx) => {
      const doc = await tx.doc(AppStateDoc);
      const next = change(doc.state as PiDccAppState | null);
      if (next !== doc.state) doc.state = next;
      // A copy: the draft is only valid inside the commit.
      return next === null ? null : (JSON.parse(JSON.stringify(next)) as PiDccAppState);
    }, context);
  }

  // --- the extension: tools, the pinned block, compaction, the ceilings ---

  #extension(session: OpenSession, opening: Promise<unknown>) {
    const tool = <M extends ToolMethod>(
      name: string,
      method: M,
      description: string,
      model: z.ZodObject,
    ) => {
      const params = model.omit({ meta: true });
      const parameters: object = TOOL_PARAMETERS[method];
      return defineTool({
        name,
        description,
        parameters,
        replay: "safe",
        // The harness checks a call against `parameters` before `execute`, and what it says of
        // a call that fits none of the ops names the fields of whichever op it tried last. So
        // the contract's model judges first, and its issues are what the model is told. A call
        // it refuses may still be one the harness repairs (`"3"` for 3, one rule for a list of
        // one): that is tried before the call is refused.
        prepareArguments: (args) => {
          const parsed = params.safeParse(args);
          if (parsed.success) return args as object;
          const call = { type: "toolCall", id: "", name, arguments: args } as Parameters<typeof validateToolArguments>[1];
          try {
            return validateToolArguments({ name, description, parameters }, call) as object;
          } catch {
            throw new Error(argumentIssues(method, parsed.error));
          }
        },
        execute: async (args, api, invocation) => {
          const parsed = params.safeParse(args);
          if (!parsed.success) return errorResult(argumentIssues(method, parsed.error));
          await opening;
          return this.#call(session, method, parsed.data as ParamsOf<M>, String(api.taskId), invocation.abortSignal);
        },
      });
    };
    return defineExtension({
      name: "vfx",
      tools: [
        tool("scene_inspect", "scene.inspect", "Read part of the open scene: `target` is a node or prim path.", SceneInspectParams),
        tool("scene_validate", "scene.validate", "Run validation rules on the scene. Fails with the issues found.", SceneValidateParams),
        tool("scene_mutate", "scene.mutate", "Apply a batch of ops to the scene atomically (set_param, create_node, delete_node, connect, add_sublayer, replace_sublayer, export, cook_or_render, queue_workflow, free_vram). Each op is an object with `op` and that op's own fields, all in one object. `dry_run: true` reports what the batch would do and changes nothing.", SceneMutateParams),
        tool("scene_checkpoint", "scene.checkpoint", "Create, list or roll back to a scene checkpoint.", SceneCheckpointParams),
      ],
      sections: [
        section("vfx_invariants", async (input) => {
          const state = (await input.read.snapshot(AppStateDoc, context))?.state ?? null;
          const event = currentEvent(await input.read.snapshot(TurnDoc, context));
          return pinnedInvariants(state, event);
        }),
      ],
      hooks: [
        hook(GenerationTask, {
          beforeRequest: (request) => {
            const pruned = pruneToolResults(request.messages);
            return pruned === undefined ? undefined : { messages: pruned };
          },
          beforeProviderRequest: (request) => {
            // Both formats name the output cap max_tokens (or max_completion_tokens); others are left alone.
            if (request.model.api !== "openai-completions" && request.model.api !== "anthropic-messages") return undefined;
            const field = (request.model.compat as { maxTokensField?: string } | undefined)?.maxTokensField;
            return { payload: capTokens(request.payload, session.agent.max_tokens_per_turn, field === "max_completion_tokens" ? field : "max_tokens") };
          },
        }),
        hook(CompactionTask, {
          beforeCompact: async (_compaction, api) => {
            const turns = await api.snapshot(TurnDoc, context);
            return { kind: "summary", summary: cycleSummary(turns?.cycles ?? []) };
          },
        }),
      ],
    });
  }

  async #call<M extends RequestMethod>(
    session: OpenSession,
    method: M,
    params: ParamsOf<M>,
    taskId: string,
    signal: AbortSignal | undefined,
  ) {
    const turns = await session.harness.snapshot(TurnDoc, context);
    const found = currentEvent(turns);
    if (found === undefined) return errorResult(`${method}: no event is being handled`);
    const event = JSON.parse(JSON.stringify(found)) as PendingEvent;
    if (method === "scene.mutate" && turns?.gated_by !== undefined) {
      const mutate = params as unknown as ParamsOf<"scene.mutate">;
      const held = gatedOps(mutate);
      const gate = event.gate ?? gateKept(event, turns.gated_by);
      if (held.length > 0 && gate !== undefined) return this.#hold(session, event, gate, mutate, held, taskId);
      // Left by a build that kept nothing of its envelope: there is nothing to make a request from.
      if (held.length > 0) return errorResult(`scene.mutate needs approval (${actionSummary(held)}), and this event cannot ask for it: it was not sent`);
    }
    // Stable when a crashed turn replays the call, so the sidecar answers -32006 instead of applying
    // it twice; SidecarClient.request turns that answer into the cached result, never an error.
    return this.#execute(session, event, method, params, taskId, signal, `${event.idempotency_key}:${taskId}`);
  }

  /**
   * Guardrail 4: hold the call, ask for approval on VFX_APPROVALS, and tell the model it waits.
   * The call never reaches the sidecar here; `#runDecision` runs it once approved.
   */
  async #hold(
    session: OpenSession,
    event: PendingEvent,
    gate: GateContext,
    params: ParamsOf<"scene.mutate">,
    held: MutateOp[],
    taskId: string,
  ) {
    const id = approvalId(event.idempotency_key, taskId);
    const summary = actionSummary(held);
    const answer = () => ({
      output: [
        {
          type: "text" as const,
          text: [
            `Held for approval ${id}: ${summary}. In this session a person approves what publishes, renders for final or queues;`,
            "the call runs only once it is approved, so do not try it again. Finish the rest of the event,",
            "then answer with what you did and what waits for approval.",
          ].join(" "),
        },
      ],
    });
    // A replayed turn finds its call held already: the same request again (the bus drops it as a
    // duplicate if it was sent; if the host died before sending it, this is its first send).
    const stored = (await session.harness.snapshot(TurnDoc, context))?.held?.[id];
    const publisher = this.#options.approvals;
    if (publisher === undefined) {
      if (stored !== undefined) return answer();
      return errorResult(`scene.mutate needs approval (${summary}), and this host has no approval gate: it was not run`);
    }
    const now = this.#now();
    const ttl = this.#options.approvalTtlSec ?? APPROVAL_TTL_SEC;
    // One that ran out is still held where a decision waits (#settleOwed). Asked for with the expiry
    // it had, no approval could run it: it is open as long as a new one. One that ran has had its approval.
    const ranOut = stored !== undefined && stored.ran === undefined && Date.parse(stored.expires_at) <= now.getTime();
    const expiresAt = stored !== undefined && !ranOut ? stored.expires_at : utcTimestamp(new Date(now.getTime() + ttl * 1000));
    const openUntil = (until: string) =>
      session.root.commit(async (tx) => {
        const call = (await tx.doc(TurnDoc)).held?.[id];
        if (call !== undefined) call.expires_at = until;
        const task = (await tx.doc(AppStateDoc)).state?.in_flight.find((entry) => entry.task_id === taskId);
        if (task !== undefined) Object.assign(task, { started_at: utcTimestamp(new Date(Date.parse(until) - ttl * 1000)), timeout_sec: ttl });
      }, context);
    if (ranOut) await openUntil(expiresAt);
    // Made as it is sent: a person may set a flag, or the sidecar restart, while the call is stored.
    const request = async () => {
      const { routing_policy, content_flags } = await this.#ask(session, id, event);
      return approvalRequest(
        {
          approval_id: id,
          agent: session.agent.name,
          parent_event_id: event.event_id,
          trace_id: event.trace_id,
          hop_count: gate.hop_count,
          max_hops: gate.max_hops,
          session_id: session.sessionId,
          max_attempts: gate.max_attempts,
          backoff_ms: gate.backoff_ms,
          ttl_sec: gate.ttl_sec,
          // The workfile the call was held in, which the event may not have named: the decision
          // opens it, so the call runs there however far the session has moved on meanwhile.
          pipeline: event.workfile === undefined ? gate.pipeline : { ...gate.pipeline, workfile: event.workfile },
          governance: {
            initiator: gate.initiator,
            auth_scope: event.auth_scope,
            requires_approval: true,
            routing_policy,
            content_flags: [...content_flags],
          },
          action_summary: summary,
          // A replayed turn asks with the preview the event has by then, which counts only if
          // this is the request's first send: one sent before stands as it was (the bus drops a
          // second within its duplicate window, and `bjorn approve` lists an approval id's first that is open).
          preview_uri: this.#previewOf(session, event) ?? null,
          expires_at: expiresAt,
        },
        now,
      );
    };
    const requested = () =>
      this.#write(session, event.trace_id, {
        level: "info",
        kind: "approval_decision",
        event_id: event.event_id,
        idempotency_key: event.idempotency_key,
        data: {
          approval_id: id,
          decision: "requested",
          action: summary,
          expires_at: expiresAt,
          ...(gate.gated_by === undefined ? {} : { gated_by: gate.gated_by }),
        },
      });
    if (stored !== undefined && stored.asked !== null) {
      try {
        await publisher.publish(await request());
        if (ranOut) requested(); // a request of its own, with its own expiry
      } catch (error) {
        // It may have been sent before the replay: the call stays held, as asked. One that ran out
        // has only a decision made in time to wait for: it is open no longer than it was.
        if (ranOut) await openUntil(stored.expires_at);
        process.emitWarning(`the approval request ${id} could not be sent again: ${(error as Error).message}`);
      }
      return answer();
    }
    // Stored first, then published: a decision can only ever find its call held. A request
    // that could not be sent is taken back, since nobody could approve it: so is one of a call
    // stored before a crash, of which no request had been made.
    if (stored === undefined) {
      const kind = LONG_OPS[held[0]!.op] ?? "export";
      const call: HeldCall = {
        approval_id: id,
        key: event.idempotency_key,
        task_id: taskId,
        params: JSON.parse(JSON.stringify(params)) as JsonObject,
        trace_id: event.trace_id,
        action_summary: summary,
        expires_at: expiresAt,
        initiator: gate.initiator,
        asked: null, // nothing yet: #ask
      };
      await session.root.commit(async (tx) => {
        const turns = await tx.doc(TurnDoc);
        const before = turns.pending[call.key]?.asked?.[id];
        if (before !== undefined) call.asked_before = askedWith(NOTHING_ASKED, before);
        turns.held = { ...(turns.held ?? {}), [id]: call };
        const doc = await tx.doc(AppStateDoc);
        if (doc.state !== null) {
          doc.state.in_flight = doc.state.in_flight.filter((task) => task.task_id !== taskId);
          doc.state.in_flight.push({
            task_id: taskId,
            trace_id: event.trace_id,
            kind,
            started_at: utcTimestamp(now),
            timeout_sec: ttl,
            status: "awaiting_approval",
          });
        }
      }, context);
    }
    try {
      await publisher.publish(await request());
    } catch (error) {
      if (id === session.approving) {
        // A person had an earlier request of it, and the host has the approval in hand: it runs next.
        process.emitWarning(`the approval request ${id} could not be sent again: ${(error as Error).message}`);
        return answer();
      }
      await session.root.commit(async (tx) => {
        dropHeld(await tx.doc(TurnDoc), id);
        const doc = await tx.doc(AppStateDoc);
        if (doc.state !== null) doc.state.in_flight = doc.state.in_flight.filter((task) => task.task_id !== taskId);
      }, context);
      return errorResult(`scene.mutate needs approval (${summary}), and the request could not be sent: ${(error as Error).message}`);
    }
    requested();
    return answer();
  }

  /**
   * The preview a request for one of the event's calls names (3.2's `preview_uri`): the newest one
   * a mutation of this same event answered, as a logical URI where a root of the path map holds
   * it and as the sidecar's own path otherwise (a preview is as a rule in the scratch dir, which
   * no root holds). Never an earlier event's, and none once the scene it shows is gone: what
   * takes the scene away deletes it, but for a sidecar's respawn, which reloads a checkpoint and
   * is found here by the process the preview was rendered in.
   */
  #previewOf(session: OpenSession, event: Readonly<PendingEvent>): string | undefined {
    const { preview } = event;
    if (preview?.sidecar === undefined) return undefined; // none, or its worker was gone before it was noted
    if (preview.sidecar !== this.#sidecarIdentity(session)) return undefined;
    return this.#options.paths?.toLogical(preview.uri) ?? preview.uri;
  }

  /** The call itself: in_flight for a long op, the sidecar, then the bookkeeping. */
  async #execute<M extends RequestMethod>(
    session: OpenSession,
    event: PendingEvent,
    method: M,
    params: ParamsOf<M>,
    taskId: string,
    signal: AbortSignal | undefined,
    idempotencyKey: string,
  ) {
    const longOp =
      method === "scene.mutate"
        ? (params as unknown as ParamsOf<"scene.mutate">).ops.map((op) => LONG_OPS[op.op]).find((kind) => kind !== undefined)
        : undefined;
    const timeoutMs =
      method === "scene.mutate" ? (this.#options.mutateTimeoutMs ?? 600_000) : (this.#options.rpcTimeoutMs ?? 30_000);
    if (longOp !== undefined) {
      await this.#commitState(session, (state) => {
        if (state === null) return state;
        state.in_flight = state.in_flight.filter((task) => task.task_id !== taskId);
        state.in_flight.push({
          task_id: taskId,
          trace_id: event.trace_id,
          kind: longOp,
          started_at: utcTimestamp(this.#now()),
          timeout_sec: Math.ceil(timeoutMs / 1000),
          status: "running",
        });
        return state;
      });
    }
    let answer: { result: unknown };
    try {
      answer = await this.#request(session, method, params, {
        traceId: event.trace_id,
        idempotencyKey,
        timeoutMs,
        signal,
      });
    } catch (error) {
      // The host is going down while the sidecar still works: in_flight stays for the next owner (5.3).
      if (error instanceof CallAbandoned) throw error;
      await this.#clearInFlight(session, longOp, taskId);
      if (!(error instanceof RpcCallError)) return errorResult(`${method} failed: ${(error as Error).message}`);
      if (method === "scene.validate" && error.code === ERROR_CODES.VALIDATION_FAILED) {
        // Not caught, unlike the bookkeeping of a call that worked: a failure that could not be
        // noted must fail the turn, not let the file through to the next agent.
        await this.#markArtifactFailed(session, event);
      }
      await this.#onError(session, event, error);
      const name = errorCodeName(error.code) ?? (error.code === 0 ? "NO_ANSWER" : String(error.code));
      const detail = error.detail === undefined ? "" : ` ${error.detail}`;
      return errorResult(`${method} failed: ${error.code} ${name}${detail}${error.data ? ` ${JSON.stringify(error.data)}` : ""}`);
    }
    // The sidecar did it: the model is told so even when the bookkeeping below fails, or it would do it again.
    try {
      await this.#afterCall(session, method, params, answer.result as JsonObject, event);
    } catch (error) {
      process.emitWarning(`could not record the ${method} result for ${event.idempotency_key}: ${(error as Error).message}`);
    }
    await this.#clearInFlight(session, longOp, taskId);
    return { output: [{ type: "text" as const, text: JSON.stringify(answer.result) }] };
  }

  /**
   * One sidecar call. -32005 (another mutation holds the lock, e.g. a cook the previous owner
   * started) is backed off and retried until the call's own timeout, and counts as no failure (6.5).
   */
  async #request<M extends RequestMethod>(
    session: OpenSession,
    method: M,
    params: ParamsOf<M>,
    call: { traceId: string; idempotencyKey: string; timeoutMs: number; signal: AbortSignal | undefined },
  ) {
    const client = this.#options.sidecars.client(session.sessionId);
    const deadline = Date.now() + call.timeoutMs;
    // The sidecar's jail sees host paths only (6.6); the model may name logical URIs.
    const sent = this.#options.paths?.hostPaths(params) ?? params;
    for (let tries = 1; ; tries++) {
      const request = client.request(method, sent, {
        traceId: call.traceId,
        sessionId: session.sessionId,
        idempotencyKey: call.idempotencyKey,
        timeoutMs: Math.max(1, deadline - Date.now()),
        onProgress: () => session.working?.(),
      });
      try {
        return await untilAborted(request, call.signal);
      } catch (error) {
        const wait = Math.min(BUSY_BACKOFF_MS * tries, BUSY_BACKOFF_MAX_MS);
        if (!(error instanceof RpcCallError) || error.code !== ERROR_CODES.BUSY_LOCKED || Date.now() + wait >= deadline) {
          throw error;
        }
        session.working?.();
        await untilAborted(new Promise((done) => setTimeout(done, wait)), call.signal);
      }
    }
  }

  async #clearInFlight(session: OpenSession, longOp: InFlightKind | undefined, taskId: string): Promise<void> {
    if (longOp === undefined) return;
    try {
      await this.#commitState(session, (state) => {
        if (state !== null) state.in_flight = state.in_flight.filter((task) => task.task_id !== taskId);
        return state;
      });
    } catch (error) {
      process.emitWarning(`could not clear in_flight task ${taskId}: ${(error as Error).message}`);
    }
  }

  /**
   * Keep the rollback stack, the worker's account of the scene, and the event's artifact and
   * whether it changed the scene, in step with the sidecar.
   */
  async #afterCall<M extends RequestMethod>(
    session: OpenSession,
    method: M,
    params: ParamsOf<M>,
    result: JsonObject,
    event: PendingEvent,
  ): Promise<void> {
    const mutated = method === "scene.mutate" && (params as { dry_run?: boolean }).dry_run !== true;
    const stackChanged =
      (mutated && typeof result.checkpoint_ref === "string") ||
      (method === "scene.checkpoint" && (params as { action?: string }).action !== "list");
    const artifact = mutated ? artifactOf(result) : undefined;
    const preview = mutated ? previewOf(result) : undefined;
    if (!mutated && !stackChanged) return;
    // The worker that answered: taken before the reads below, which a worker may not live
    // through (ADR-034). The one that is there after them may be its respawn, or none.
    const sidecar = mutated ? this.#sidecarIdentity(session) : undefined;
    const checkpoints = stackChanged ? await this.#listCheckpoints(session, event.trace_id) : undefined;
    // After each mutation and each rollback (6.9); a checkpoint made changes nothing in the scene.
    const rolledBack = method === "scene.checkpoint" && (params as { action?: string }).action === "rollback";
    const sceneChanged = mutated || rolledBack;
    const dccContext = sceneChanged ? await this.#readDccContext(session, event.trace_id) : undefined;
    await session.root.commit(async (tx) => {
      const doc = await tx.doc(AppStateDoc);
      if (doc.state !== null && checkpoints !== undefined) doc.state.checkpoints = checkpoints;
      if (doc.state !== null && dccContext !== undefined) doc.state.dcc_context = dccContext;
      const turns = await tx.doc(TurnDoc);
      const pending = turns.pending[event.idempotency_key];
      if (pending !== undefined && mutated) pending.mutated = true;
      if (pending !== undefined && sidecar !== undefined) pending.sidecar ??= sidecar;
      if (pending !== undefined && artifact !== undefined) {
        pending.artifact_uri = artifact;
        delete pending.artifact_failed; // a new export: what failed before it says nothing of this file
      }
      // A preview is a picture of the scene it was rendered from (the Nuke worker drops its
      // `slapcomp_uri` on a rollback for the same reason). A rollback undoes that scene for every
      // event of the session; a mutation changes it for the others, and an event that waits for
      // its retry asks with a preview of its own again, or with none.
      if (sceneChanged) {
        for (const [key, entry] of Object.entries(turns.pending)) {
          if (rolledBack || key !== event.idempotency_key) delete entry.preview;
        }
      }
      if (pending !== undefined && preview !== undefined) {
        pending.preview = { uri: preview, ...(sidecar === undefined ? {} : { sidecar }) };
      }
    }, context);
  }

  /** A validation failed: what the event exported before it is not handed on (6.9). */
  async #markArtifactFailed(session: OpenSession, event: PendingEvent): Promise<void> {
    await session.root.commit(async (tx) => {
      const pending = (await tx.doc(TurnDoc)).pending[event.idempotency_key];
      if (pending?.artifact_uri !== undefined) pending.artifact_failed = true;
    }, context);
  }

  /**
   * The worker's own account of its scene, for `PiDccAppState.dcc_context` (6.9, ADR-032):
   * `scene.inspect` on `/` with `fields: ["dcc_context"]`, which a real worker answers with one
   * item, `{ dcc_context }`. Undefined when the worker answers no such item (the mock), one that
   * is not this DCC's context, or nothing at all: the stored one then stays as it is.
   */
  async #readDccContext(session: OpenSession, traceId: string): Promise<DccContext | undefined> {
    const { dcc } = session.agent;
    try {
      const result = await this.#options.sidecars.client(session.sessionId).call(
        "scene.inspect",
        { target: "/", fields: ["dcc_context"], limit: 1 },
        {
          traceId,
          sessionId: session.sessionId,
          idempotencyKey: `context:${session.sessionId}:${randomUUID()}`, // a read: never answered from the cache
          timeoutMs: this.#options.rpcTimeoutMs ?? 30_000,
        },
      );
      const item = result.items.find((entry) => Object.hasOwn(entry, "dcc_context"));
      if (item === undefined) return undefined;
      const parsed = DccContext.safeParse(item.dcc_context);
      if (!parsed.success || parsed.data.kind !== dcc) {
        // The message names no value: a context may hold paths, and a warning is not the audit log.
        process.emitWarning(`the ${dcc} sidecar answered a dcc_context that is not a ${dcc} context: left as it was`);
        return undefined;
      }
      return parsed.data;
    } catch (error) {
      process.emitWarning(`could not read the ${dcc} context: ${(error as Error).message}`);
      return undefined;
    }
  }

  /** The sidecar's own rollback stack (it says which checkpoints are verified), as PiDccAppState holds it. */
  async #listCheckpoints(session: OpenSession, traceId: string): Promise<Checkpoint[] | undefined> {
    try {
      const result = await this.#options.sidecars.client(session.sessionId).call(
        "scene.checkpoint",
        { action: "list" },
        {
          traceId,
          sessionId: session.sessionId,
          idempotencyKey: `list:${session.sessionId}:${randomUUID()}`, // a read: never answered from the cache
          timeoutMs: this.#options.rpcTimeoutMs ?? 30_000,
        },
      );
      const kind = checkpointKind(session.agent.dcc);
      return (result.checkpoints ?? []).slice(-MAX_CHECKPOINTS).map((summary) => ({
        checkpoint_id: summary.checkpoint_ref,
        kind,
        ref: summary.checkpoint_ref,
        created_at: summary.created_at,
        verified: summary.verified,
      }));
    } catch (error) {
      process.emitWarning(`could not list the ${session.agent.dcc} checkpoints: ${(error as Error).message}`);
      return undefined;
    }
  }

  /** A sidecar error may fire an escalation trigger: the rest of the turn runs on the new route. */
  async #onError(session: OpenSession, event: PendingEvent, error: RpcCallError): Promise<void> {
    for (const trigger of session.triggers.record(error.code, error.detail)) {
      const route = this.#router.escalate(await this.#routeContext(session, event), trigger);
      if (route === undefined || (session.route !== null && llmName(route.llm) === llmName(session.route.llm))) continue;
      session.route = route;
      await session.root.configure({ model: modelRef(route) }, context);
    }
  }

  /**
   * What a request of held call `id` goes out with (`#governance`), joined on the call to what
   * earlier ones had before it is out: the person may answer any of them, and the decision
   * repeats that one's. Until then the call says that nothing was asked, so all that a decision
   * brings counts as its own, and a replay's request is the first. What an earlier build sent is
   * not on the call.
   *
   * The record is read once, in the commit that writes it down: a flag set while that waits for
   * its turn is in it, and no reading is on the call that another took the place of.
   */
  async #ask(session: OpenSession, id: string, event: Readonly<PendingEvent>): Promise<OwnGovernance> {
    return session.root.commit(async (tx) => {
      const turns = await tx.doc(TurnDoc); // first: it waits until the commits before are stored
      const shot = await readShotFlags(this.#options.paths, event.origin);
      const { routing_policy, content_flags } = withRestriction(withShotFlags(event, shot), turns.restricted, event.event_id);
      const held = turns.held?.[id];
      if (held !== undefined) held.asked = askedWith(askedBy(held), { routing_policy, content_flags });
      return { routing_policy, content_flags: [...content_flags] };
    }, context);
  }

  /**
   * The governance an event runs under: its envelope's, with the shot record's flags and the
   * session's restriction joined in (6.14). The record is read from the file at each use and kept
   * nowhere, so a flag set while an event waits, runs or is retried holds from then on, for its
   * route, its requests and what it hands on. The restriction is what earlier events of the
   * session left: their messages are in the transcript and their work is in the scene, so it
   * holds for all of these too.
   */
  async #governance(harness: Harness, event: Readonly<PendingEvent>): Promise<RouteGovernance> {
    const shot = await readShotFlags(this.#options.paths, event.origin);
    const restricted = (await harness.snapshot(TurnDoc, context))?.restricted;
    return withRestriction(withShotFlags(event, shot), restricted, event.event_id);
  }

  /**
   * Guardrail 5, last line: nothing leaves for a cloud API while a local-only event runs. Throws
   * before the provider is handed the request (`guardedModels`). The shot's record is read again
   * here, so a flag set while the event runs holds from its next request on: that one is
   * refused, its turn fails, and the retry is routed by the flag. With no event in hand nobody
   * has said that the session's transcript may leave, so nothing does.
   */
  async #checkRequest(session: OpenSession, harness: Harness, llm: LlmRef): Promise<void> {
    if (this.#router.isLocal(llm)) return;
    const event = currentEvent(await harness.snapshot(TurnDoc, context));
    const governance: RouteGovernance =
      event === undefined ? { routing_policy: "local_only", content_flags: [] } : await this.#governance(harness, event);
    if (governance.routing_policy !== "local_only") return;
    this.#write(session, event?.trace_id, {
      level: "error",
      kind: "cloud_escalation_blocked",
      ...(event === undefined ? {} : { event_id: event.event_id }),
      data: {
        agent: session.agent.name,
        requested: llmName(llm),
        stage: "request",
        ...blockedBy(governance),
      },
    });
    throw new RoutingError(`refused to send ${event === undefined ? "a session with no event in hand" : "a local_only event"} to ${llm.provider}`);
  }

  async #routeContext(session: OpenSession, event: PendingEvent): Promise<RouteContext> {
    return {
      agent: session.agent,
      governance: await this.#governance(session.harness, event),
      trace_id: event.trace_id,
      session_id: session.sessionId,
      event_id: event.event_id,
    };
  }

  #sidecarState(session: OpenSession, now: Date, previous?: Sidecar): Sidecar {
    return (
      this.#options.sidecars.get(session.sessionId)?.state() ??
      previous ?? { endpoint: "tcp://127.0.0.1:0", pid: null, status: "stopped", last_ping_at: utcTimestamp(now) }
    );
  }

  #write(session: OpenSession, traceId: string | undefined, entry: Omit<AuditInput, "ts" | "dcc" | "session_id" | "trace_id">): void {
    try {
      this.#options.audit?.write({ ...entry, ...(traceId === undefined ? {} : { trace_id: traceId }), session_id: session.sessionId, dcc: session.agent.dcc });
    } catch (error) {
      process.emitWarning(`could not write the ${entry.kind} audit line: ${(error as Error).message}`);
    }
  }

  #leaseTtl(): number {
    return this.#options.leaseTtlSec ?? 120;
  }

  #now(): Date {
    return this.#options.now?.() ?? new Date();
  }
}

class CallAbandoned extends Error {
  override name = "CallAbandoned";
}

/** The call's answer, or `CallAbandoned` once `signal` aborts; the call itself is left to finish. */
function untilAborted<T>(request: Promise<T>, signal: AbortSignal | undefined): Promise<T> {
  if (signal === undefined) return request;
  if (signal.aborted) {
    request.catch(() => {});
    return Promise.reject(new CallAbandoned("aborted"));
  }
  return new Promise<T>((resolve, reject) => {
    const abort = () => {
      request.catch(() => {});
      reject(new CallAbandoned("aborted"));
    };
    signal.addEventListener("abort", abort, { once: true });
    request.then(
      (value) => {
        signal.removeEventListener("abort", abort);
        resolve(value);
      },
      (error: unknown) => {
        signal.removeEventListener("abort", abort);
        reject(error);
      },
    );
  });
}

function pushCycle(turns: TurnState, cycle: CycleRecord): void {
  turns.cycles.push(cycle);
  if (turns.cycles.length > MAX_CYCLES) turns.cycles.splice(0, turns.cycles.length - MAX_CYCLES);
}

const modelRef = (route: Route) => ({ provider: route.llm.provider, modelId: route.llm.model });

const errorResult = (text: string) => ({ output: [{ type: "text" as const, text }], isError: true });

/**
 * The user message that starts an event's turn, under its header: the envelope, minus nothing
 * the model may not see. No string of the envelope begins a line of it.
 */
function prompt(envelope: EventEnvelope): string {
  return [
    `Bus event ${named(envelope.event_id)} on ${envelope.topic}.`,
    "Handle it with the scene tools, then answer with what you did.",
    "```json",
    oneLine(
      JSON.stringify(
        {
          topic: envelope.topic,
          pipeline: envelope.pipeline,
          governance: envelope.governance,
          routing: envelope.routing,
          payload: envelope.payload,
        },
        null,
        2,
      ),
    ),
    "```",
  ].join("\n");
}

/** The first output a mutate reports as written. */
function artifactOf(result: JsonObject): string | undefined {
  const outputs = Array.isArray(result.outputs) ? result.outputs : [];
  for (const output of outputs) {
    if (output === null || typeof output !== "object" || Array.isArray(output)) continue;
    for (const field of ["artifact_uri", "output_uri", "uri"]) {
      const value = (output as JsonObject)[field];
      if (typeof value === "string" && value.length > 0) return value;
    }
  }
  return undefined;
}

/**
 * The newest preview a mutate reports: the last output with a `preview_uri`, which is what a
 * worker keeps of a Write rendered twice in one batch (6.13).
 */
function previewOf(result: JsonObject): string | undefined {
  const outputs = Array.isArray(result.outputs) ? result.outputs : [];
  for (const output of outputs.toReversed()) {
    if (output === null || typeof output !== "object" || Array.isArray(output)) continue;
    const value = (output as JsonObject).preview_uri;
    if (typeof value === "string" && value.length > 0) return value;
  }
  return undefined;
}

/**
 * `max_tokens_per_turn`: no request asks for more output than the agent's ceiling. A request
 * with no cap gets one in `field`, the name the model's API takes.
 */
export function capTokens(
  payload: unknown,
  ceiling: number,
  field: "max_tokens" | "max_completion_tokens" = "max_tokens",
): unknown {
  if (payload === null || typeof payload !== "object" || Array.isArray(payload)) return payload;
  const body = { ...(payload as Record<string, unknown>) };
  let capped = false;
  for (const field of ["max_tokens", "max_completion_tokens"]) {
    const value = body[field];
    if (typeof value === "number") {
      body[field] = Math.min(value, ceiling);
      capped = true;
    }
  }
  if (!capped) body[field] = ceiling;
  return body;
}

/** What the model is told each scene tool takes: the contract's definition of the method's
 *  params, built once (`tool_schema.ts`). A method with no tool has no entry. */
const TOOL_PARAMETERS = {
  "scene.inspect": toolParameters("SceneInspectParams"),
  "scene.validate": toolParameters("SceneValidateParams"),
  "scene.mutate": toolParameters("SceneMutateParams"),
  "scene.checkpoint": toolParameters("SceneCheckpointParams"),
} satisfies Partial<Record<RequestMethod, ToolSchema>>;
type ToolMethod = keyof typeof TOOL_PARAMETERS;

/** What is wrong with a tool call's arguments, as the contract's model has it: one line the
 *  model can act on (`ops.0.target: Invalid input: expected string, received undefined`). */
function argumentIssues(method: string, error: z.ZodError): string {
  const issues = error.issues.map((issue) => `${issue.path.join(".")}: ${issue.message}`);
  return `invalid arguments for ${method}: ${issues.join("; ")}`;
}
