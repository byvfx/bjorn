// The approval gate's messages (spec 3.2, guardrail 4, ADR-025): which scene.mutate ops wait for
// a person, the `workflow.approval_requested` the host publishes for them, the decision
// `harness approve|reject` publishes back, and what a webhook adapter may post about either.
import { createHash } from "node:crypto";
import type { JetStreamClient } from "@nats-io/jetstream";
import {
  type ApprovalGatePayload,
  EventEnvelope,
  type JsonObject,
  type MutateOp,
  type Pipeline,
  type RoutingPolicy,
} from "@vfx-harness/contracts";
import { utcTimestamp } from "./audit_log.ts";
import { flat } from "./provenance.ts";

export const APPROVALS_STREAM = "VFX_APPROVALS";
/** How long a request stays open by default: a night's dailies sign-off. */
export const APPROVAL_TTL_SEC = 24 * 60 * 60;
/** Who `harness approve|reject` publishes as (`routing.source_agent`). */
export const CLI_AGENT = "harness_cli";
/**
 * How a tool outside any agent session names itself when it asks (`tool:<name>`, ADR-046): its
 * decision goes back to that name, which no host serves.
 */
export const TOOL_AGENT_PREFIX = "tool:";

/**
 * Guardrail 4's "final publish, farm submission, or high-cost remote GPU batch run": an export,
 * a render or cook that is not a preview, and a ComfyUI queue. Everything else runs at once.
 */
export function isGated(op: MutateOp): boolean {
  return op.op === "export" || op.op === "queue_workflow" || (op.op === "cook_or_render" && op.preview !== true);
}

/** The ops of a scene.mutate that wait for approval; none for a dry run, which applies nothing. */
export function gatedOps(params: { ops: readonly MutateOp[]; dry_run?: boolean | undefined }): MutateOp[] {
  return params.dry_run === true ? [] : params.ops.filter(isGated);
}

const frames = (range: readonly [number, number] | undefined) => (range === undefined ? "" : ` (${range[0]}-${range[1]})`);

/**
 * What a person approves, for `action_summary`: the held ops, on one line. The targets and
 * paths are the model's own arguments, so a line break in one is written as its escape: the
 * summary is shown to a person (the CLI's list, a webhook's text) and repeated to the model.
 */
export function actionSummary(ops: readonly MutateOp[]): string {
  return flat(
    ops
      .map((op) => {
        switch (op.op) {
          case "export":
            return `export ${op.target} to ${op.output_uri}${frames(op.frame_range)}`;
          case "cook_or_render":
            return `render ${op.target}${frames(op.frame_range)}`;
          case "queue_workflow":
            return `queue ${op.workflow_uri}`;
          default:
            return op.op;
        }
      })
      .join("; "),
  );
}

const hex = (text: string) => createHash("sha256").update(text).digest("hex").slice(0, 26);

/** Deterministic, so a replayed turn asks again with the same id and the bus drops the repeat. */
export function approvalId(idempotencyKey: string, taskId: string): string {
  return `apr_${hex(`${idempotencyKey}\n${taskId}`)}`;
}

/** What a request is built from: the held call and the event it belongs to, or a tool's ask. */
export interface ApprovalSource {
  approval_id: string;
  /** The agent asking (`routing.source_agent`); a decision goes back to it. */
  agent: string;
  /** The event the call was held in; a tool's request comes from no event. */
  parent_event_id?: string;
  /**
   * The request's idempotency key (its `Nats-Msg-Id`), `<approval_id>:requested` when left out:
   * a tool's request asked again once the one before expired has a key of its own (ADR-046), so
   * the bus does not drop it as that one, and its decision is told apart from that one's.
   */
  idempotency_key?: string;
  trace_id: string;
  hop_count: number;
  max_hops: number;
  session_id: string;
  max_attempts: number;
  backoff_ms: number;
  ttl_sec: number;
  pipeline: Pipeline;
  governance: {
    initiator: string;
    auth_scope: string[];
    requires_approval: boolean;
    routing_policy: RoutingPolicy;
    content_flags: string[];
  };
  action_summary: string;
  preview_uri: string | null;
  expires_at: string;
}

/** `workflow.approval_requested` for a held call (3.2: no decision yet). */
export function approvalRequest(source: ApprovalSource, now: Date): EventEnvelope {
  const key = source.idempotency_key ?? `${source.approval_id}:requested`;
  const payload: ApprovalGatePayload = {
    approval_id: source.approval_id,
    trace_id: source.trace_id,
    session_id: source.session_id,
    action_summary: source.action_summary,
    preview_uri: source.preview_uri,
    content_flags: [...source.governance.content_flags],
    expires_at: source.expires_at,
    decision_by: null,
    reason: null,
  };
  return EventEnvelope.parse({
    spec_version: "1.0",
    event_id: `evt_${hex(key)}`,
    topic: "workflow.approval_requested",
    timestamp: utcTimestamp(now),
    routing: { source_agent: source.agent, mode: "pubsub" },
    trace: {
      trace_id: source.trace_id,
      ...(source.parent_event_id === undefined ? {} : { parent_event_id: source.parent_event_id }),
      hop_count: source.hop_count,
      max_hops: source.max_hops,
    },
    durability: {
      idempotency_key: key,
      session_id: source.session_id,
      attempt: 1,
      max_attempts: source.max_attempts,
      backoff_ms: source.backoff_ms,
      ttl_sec: source.ttl_sec,
    },
    pipeline: source.pipeline,
    governance: source.governance,
    payload: payload as unknown as JsonObject,
  });
}

export type Decision = "approved" | "rejected";

/**
 * The answer to a request: its payload with `decision_by` and `reason`, sent back to the agent
 * that asked, in the same session and trace. `initiator` is whoever decided.
 */
export function approvalDecision(
  request: EventEnvelope,
  decision: Decision,
  decisionBy: string,
  reason: string | null,
  now: Date,
  sourceAgent: string = CLI_AGENT,
): EventEnvelope {
  const asked = request.payload as unknown as ApprovalGatePayload;
  // `<approval_id>:<decision>` for the first request of an id; one asked again answers in its own key.
  const requested = request.durability.idempotency_key;
  const key = requested === `${asked.approval_id}:requested` ? `${asked.approval_id}:${decision}` : `${requested}:${decision}`;
  return EventEnvelope.parse({
    spec_version: "1.0",
    event_id: `evt_${hex(key)}`,
    topic: `workflow.${decision}`,
    timestamp: utcTimestamp(now),
    routing: { source_agent: sourceAgent, target_agent: request.routing.source_agent, mode: "pubsub" },
    trace: {
      trace_id: request.trace.trace_id,
      parent_event_id: request.event_id,
      hop_count: request.trace.hop_count,
      max_hops: request.trace.max_hops,
    },
    durability: { ...request.durability, idempotency_key: key, attempt: 1 },
    pipeline: request.pipeline,
    governance: { ...request.governance, initiator: decisionBy },
    payload: { ...asked, decision_by: decisionBy, reason } as unknown as JsonObject,
  });
}

/** Where the host's requests go; what the publish answers is not the host's concern. */
export interface ApprovalPublisher {
  publish(envelope: EventEnvelope): Promise<unknown>;
}

/**
 * Publish to VFX_APPROVALS with the idempotency key as `Nats-Msg-Id`, and nowhere else. Says
 * whether the bus took it as a duplicate (the same key within its window), for a caller that
 * must not record a request it did not send.
 */
export function jetStreamApprovals(js: JetStreamClient): { publish(envelope: EventEnvelope): Promise<{ duplicate: boolean }> } {
  return {
    async publish(envelope) {
      const ack = await js.publish(envelope.topic, new TextEncoder().encode(JSON.stringify(envelope)), {
        msgID: envelope.durability.idempotency_key,
        expect: { streamName: APPROVALS_STREAM },
      });
      return { duplicate: ack.duplicate };
    },
  };
}

/** What a webhook adapter (Discord, Kitsu) posts about an approval message. */
export interface WebhookMessage {
  text: string;
  /** Left out for a content-restricted shot: no media leaves for an outside service. */
  preview_uri?: string;
}

/**
 * Guardrail 5, section 1 and 3.2: with any `content_flags`, or an envelope routed `local_only`,
 * the preview is never attached, and the text points to a local review instead; the flags
 * themselves are named, so the reviewer knows why. `routingPolicy` is the envelope's
 * `governance.routing_policy` (the payload does not carry it).
 */
export function webhookMessage(
  topic: string,
  payload: ApprovalGatePayload,
  routingPolicy: RoutingPolicy,
): WebhookMessage {
  const what =
    topic === "workflow.approval_requested"
      ? `Approval needed (${payload.approval_id}): ${payload.action_summary}. Expires ${payload.expires_at}.`
      : `${topic === "workflow.approved" ? "Approved" : "Rejected"} by ${payload.decision_by ?? "unknown"} (${payload.approval_id}): ${payload.action_summary}.${payload.reason ? ` Reason: ${payload.reason}` : ""}`;
  if (payload.content_flags.length > 0) {
    return { text: `${what} Content-restricted shot (${payload.content_flags.join(", ")}): review locally in Nuke/RV/Kitsu.` };
  }
  if (routingPolicy === "local_only") {
    return { text: `${what} Local-only shot: review locally in Nuke/RV/Kitsu.` };
  }
  return payload.preview_uri === null ? { text: what } : { text: what, preview_uri: payload.preview_uri };
}
