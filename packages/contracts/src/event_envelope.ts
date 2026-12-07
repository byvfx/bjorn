// EventEnvelope v1 (spec section 3), with the A2A task payload (3.1) and the approval gate
// payload (3.2). Mirrors event_envelope.v1.json definition for definition.
import { z } from "zod";
import { JsonObject, NonEmptyString, NonNegativeInt, PositiveInt, Timestamp, patternOf } from "./common.ts";

const FILE = "event_envelope.v1.json";

export const Subject = z.string().regex(patternOf(FILE, "Subject"));

export const RoutingMode = z.enum(["pubsub", "a2a_task"]);
export type RoutingMode = z.infer<typeof RoutingMode>;

export const RoutingPolicy = z.enum(["local_only", "allow_cloud_escalation"]);
export type RoutingPolicy = z.infer<typeof RoutingPolicy>;

export const ContentFlags = z.array(z.string().regex(patternOf(FILE, "ContentFlags", "items")));
export type ContentFlags = z.infer<typeof ContentFlags>;

export const Routing = z.strictObject({
  source_agent: NonEmptyString,
  target_agent: NonEmptyString.optional(),
  reply_to: NonEmptyString.optional(),
  mode: RoutingMode,
});
export type Routing = z.infer<typeof Routing>;

// hop_count > max_hops parses on purpose: the router reads such an envelope to dead-letter it.
export const Trace = z.strictObject({
  trace_id: NonEmptyString,
  parent_event_id: NonEmptyString.optional(),
  hop_count: NonNegativeInt,
  max_hops: PositiveInt,
});
export type Trace = z.infer<typeof Trace>;

export const Durability = z.strictObject({
  idempotency_key: NonEmptyString,
  session_id: NonEmptyString,
  attempt: PositiveInt,
  max_attempts: PositiveInt,
  backoff_ms: NonNegativeInt,
  ttl_sec: PositiveInt,
});
export type Durability = z.infer<typeof Durability>;

export const Pipeline = z.strictObject({
  show: NonEmptyString,
  sequence: NonEmptyString,
  shot: NonEmptyString,
  department: NonEmptyString.optional(),
  workfile: NonEmptyString.optional(),
  checkpoint_ref: NonEmptyString.optional(),
});
export type Pipeline = z.infer<typeof Pipeline>;

export const Governance = z.strictObject({
  initiator: NonEmptyString,
  auth_scope: z.array(NonEmptyString),
  requires_approval: z.boolean(),
  routing_policy: RoutingPolicy,
  content_flags: ContentFlags,
});
export type Governance = z.infer<typeof Governance>;

export const A2ATaskState = z.enum(["submitted", "working", "input_required", "completed", "failed"]);
export type A2ATaskState = z.infer<typeof A2ATaskState>;

export const A2ATaskPayload = z.strictObject({
  task_id: NonEmptyString,
  state: A2ATaskState,
  goal: NonEmptyString,
  constraints: JsonObject,
  reply_subject: Subject,
  result_artifact_uri: NonEmptyString.nullable(),
});
export type A2ATaskPayload = z.infer<typeof A2ATaskPayload>;

export const ApprovalGatePayload = z.strictObject({
  approval_id: NonEmptyString,
  trace_id: NonEmptyString,
  session_id: NonEmptyString,
  action_summary: NonEmptyString,
  preview_uri: NonEmptyString.nullable(),
  content_flags: ContentFlags,
  expires_at: Timestamp,
  decision_by: NonEmptyString.nullable(),
  reason: z.string().nullable(),
});
export type ApprovalGatePayload = z.infer<typeof ApprovalGatePayload>;

/** The three subjects of the VFX_APPROVALS stream. */
export const APPROVAL_TOPICS = [
  "workflow.approval_requested",
  "workflow.approved",
  "workflow.rejected",
] as const;
/** The two that record a decision: `decision_by` must be set. */
export const DECISION_TOPICS = ["workflow.approved", "workflow.rejected"] as const;

const isOneOf = (topics: readonly string[], topic: string) => topics.includes(topic);

export const EventEnvelope = z
  .strictObject({
    spec_version: z.literal("1.0"),
    event_id: NonEmptyString,
    topic: Subject,
    timestamp: Timestamp,
    routing: Routing,
    trace: Trace,
    durability: Durability,
    pipeline: Pipeline,
    governance: Governance,
    payload: JsonObject,
  })
  .superRefine((envelope, ctx) => {
    const requirePayload = (model: z.ZodType) => {
      const parsed = model.safeParse(envelope.payload);
      for (const issue of parsed.error?.issues ?? []) {
        ctx.addIssue({ code: "custom", message: issue.message, path: ["payload", ...issue.path] });
      }
    };
    if (envelope.routing.mode === "a2a_task") requirePayload(A2ATaskPayload);
    if (isOneOf(APPROVAL_TOPICS, envelope.topic)) requirePayload(ApprovalGatePayload);
    if (isOneOf(DECISION_TOPICS, envelope.topic) && typeof envelope.payload.decision_by !== "string") {
      ctx.addIssue({
        code: "custom",
        message: "decision_by must be set on an approval decision",
        path: ["payload", "decision_by"],
      });
    }
  });
export type EventEnvelope = z.infer<typeof EventEnvelope>;

/**
 * Guardrail 5 (ADR-017): any content flag forces `local_only`, whatever the envelope says.
 * Read the policy through this, never from `governance.routing_policy` directly.
 */
export function effectiveRoutingPolicy(
  governance: Pick<Governance, "routing_policy" | "content_flags">,
): RoutingPolicy {
  return governance.content_flags.length > 0 ? "local_only" : governance.routing_policy;
}
