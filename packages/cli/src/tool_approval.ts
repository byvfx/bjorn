// A tool outside any agent session asks a person for approval through the gate (spec 5.13,
// ADR-046): the request `harness approval request` publishes, what became of a request on
// VFX_APPROVALS, and the audit lines the CLI writes for a tool's. Nothing here reads or writes:
// the command does, with what these give it.
import { createHash } from "node:crypto";
import type { ApprovalGatePayload, ControlTarget, EventEnvelope, JsonObject } from "@vfx-harness/contracts";
import { type AuditInput, TOOL_AGENT_PREFIX, approvalRequest, flat, utcTimestamp } from "@vfx-harness/orchestrator";
import { askedById } from "./approve.ts";

/** What a tool's name and the thing it asks about are made of: `track_shot`, `track_v003`. */
export const TOKEN = /^[a-z0-9_]+$/;
/** VFX_APPROVALS's `max_age`: a request never outlives the only record of it. */
export const MAX_TTL_SEC = 7 * 24 * 60 * 60;

const payloadOf = (envelope: EventEnvelope) => envelope.payload as unknown as ApprovalGatePayload;

const digest = (parts: readonly string[]) => createHash("sha256").update(JSON.stringify(parts)).digest("hex").slice(0, 26);
const askedAbout = (tool: string, target: ControlTarget, subject: string) => [`${TOOL_AGENT_PREFIX}${tool}`, target.show, target.sequence, target.shot, subject];

/**
 * `apr_` and 26 hex digits of a hash of the tool, the shot and the subject, so asking again about
 * the same thing is the same request. The parts are hashed as a JSON list: `a_b/c/d` and
 * `a/b_c/d`, which read alike once joined with `_`, never share an id. A request asked again once
 * `expired` (the event id of the one before) ran out is a request of its own, with an id of its
 * own: a decision made on the one before, and a wait for it, are never taken for it.
 */
export function toolApprovalId(tool: string, target: ControlTarget, subject: string, expired?: string): string {
  return `apr_${digest([...askedAbout(tool, target, subject), ...(expired === undefined ? [] : [expired])])}`;
}

/**
 * The trace of everything asked about one thing: `trc_` and the digits of its first approval id,
 * the same for every request asked again, so the latest of them is found by it.
 */
export function toolTraceId(tool: string, target: ControlTarget, subject: string): string {
  return `trc_${digest(askedAbout(tool, target, subject))}`;
}

/** The latest request of `traceId` on the stream (oldest first), the one asking again starts from. */
export function latestRequest(envelopes: readonly EventEnvelope[], traceId: string): EventEnvelope | undefined {
  return envelopes.findLast((envelope) => envelope.topic === "workflow.approval_requested" && payloadOf(envelope).trace_id === traceId);
}

/** What a tool asks, as the command line gave it, checked. */
export interface ToolAsk {
  tool: string;
  target: ControlTarget;
  subject: string;
  /** What a person approves, on one line. */
  summary: string;
  /** A logical URI under a root of the path map, or null for none. */
  preview_uri: string | null;
  ttl_sec: number;
  /** The shot record's. */
  content_flags: string[];
  /** `<via>:<user>`. */
  initiator: string;
}

/**
 * `workflow.approval_requested` for a tool: from `tool:<name>`, in a session no host opens, in
 * the trace of what it asks about. Routed `local_only` whatever the flags: the
 * preview is the shot's own frames, and nothing in the request calls a model. `expired` is the
 * request it is asked in place of, when that one ran out.
 */
export function toolApprovalRequest(ask: ToolAsk, now: Date, expired?: EventEnvelope): EventEnvelope {
  const approvalId = toolApprovalId(ask.tool, ask.target, ask.subject, expired?.event_id);
  const { show, sequence, shot } = ask.target;
  return approvalRequest(
    {
      approval_id: approvalId,
      agent: `${TOOL_AGENT_PREFIX}${ask.tool}`,
      trace_id: toolTraceId(ask.tool, ask.target, ask.subject),
      hop_count: 0,
      max_hops: 5,
      session_id: `tool_sess_${ask.tool}_${show}_${sequence}_${shot}`,
      max_attempts: 1,
      backoff_ms: 0,
      ttl_sec: ask.ttl_sec,
      pipeline: { show, sequence, shot },
      governance: {
        initiator: ask.initiator,
        auth_scope: [],
        requires_approval: true,
        routing_policy: "local_only",
        content_flags: [...ask.content_flags],
      },
      action_summary: ask.summary,
      preview_uri: ask.preview_uri,
      expires_at: utcTimestamp(new Date(now.getTime() + ask.ttl_sec * 1000)),
    },
    now,
  );
}

/** What became of one approval id on VFX_APPROVALS. */
export type ApprovalState =
  | { state: "unknown" }
  | { state: "pending"; request: EventEnvelope }
  | { state: "approved" | "rejected"; request: EventEnvelope; decision: EventEnvelope }
  /** Undecided at `expires_at`, or decided after it (`decision` is then that decision). */
  | { state: "expired"; request: EventEnvelope; decision: EventEnvelope | null };

/**
 * The state of `approvalId` among the stream's envelopes, oldest first, at `now`: its request and
 * the decision after it on the stream (`askedById`), judged as the host judges one (5.10), by the
 * decision's own `timestamp`, so a decision at or after `expires_at` is an expiry.
 */
export function approvalState(envelopes: readonly EventEnvelope[], approvalId: string, now: Date): ApprovalState {
  const asked = askedById(envelopes).get(approvalId);
  if (asked === undefined) return { state: "unknown" };
  const { request, decision } = asked;
  const expiresAt = Date.parse(payloadOf(request).expires_at);
  if (decision === null) {
    return expiresAt <= now.getTime() ? { state: "expired", request, decision: null } : { state: "pending", request };
  }
  if (expiresAt <= Date.parse(decision.timestamp)) return { state: "expired", request, decision };
  return { state: decision.topic === "workflow.approved" ? "approved" : "rejected", request, decision };
}

/** A request a tool made, not an agent's held call. */
export const isToolRequest = (request: EventEnvelope): boolean => request.routing.source_agent.startsWith(TOOL_AGENT_PREFIX);

/** The state as `--json` gives it: the request's ids and expiry, and who decided, when someone did. */
export function approvalReport(approvalId: string, found: ApprovalState) {
  if (found.state === "unknown") return { approval_id: approvalId, state: found.state };
  const asked = payloadOf(found.request);
  const decision = found.state === "pending" ? null : found.decision;
  return {
    approval_id: approvalId,
    trace_id: asked.trace_id,
    state: found.state,
    action_summary: asked.action_summary,
    expires_at: asked.expires_at,
    ...(decision === null
      ? {}
      : { decision_by: payloadOf(decision).decision_by, reason: payloadOf(decision).reason, decided_at: decision.timestamp }),
  };
}

/** The state on one line, for a person. What the bus holds is others' text: kept to one line. */
export function approvalLine(approvalId: string, found: ApprovalState): string {
  if (found.state === "unknown") return `no approval request ${approvalId} on VFX_APPROVALS`;
  const asked = payloadOf(found.request);
  const what = `${approvalId} (trace ${asked.trace_id}, open until ${asked.expires_at}): ${flat(asked.action_summary)}`;
  if (found.state === "pending") return `${what}: waiting for a decision`;
  if (found.decision === null) return `${what}: expired undecided`;
  const { decision_by, reason } = payloadOf(found.decision);
  const by = flat(decision_by ?? "");
  if (found.state === "expired") {
    const late = found.decision.topic === "workflow.approved" ? "approved" : "rejected";
    return `${what}: expired, ${late} too late by ${by} at ${found.decision.timestamp}`;
  }
  return `${what}: ${found.state} by ${by}${reason ? `: ${flat(reason)}` : ""}`;
}

const line = (request: EventEnvelope, level: "info" | "warn", data: JsonObject, event?: EventEnvelope): AuditInput => ({
  level,
  kind: "approval_decision",
  trace_id: request.trace.trace_id,
  session_id: request.durability.session_id,
  ...(event === undefined ? {} : { event_id: event.event_id, idempotency_key: event.durability.idempotency_key }),
  data: { approval_id: payloadOf(request).approval_id, ...data },
});

/**
 * The `approval_decision` audit lines of a tool's request, which no host writes (5.13): shaped as
 * the host writes an agent's, with the request's trace and session.
 */
export const auditLines = {
  requested: (request: EventEnvelope): AuditInput =>
    line(request, "info", { decision: "requested", action: payloadOf(request).action_summary, expires_at: payloadOf(request).expires_at }, request),
  decided: (request: EventEnvelope, decision: EventEnvelope): AuditInput => {
    const { decision_by, reason } = payloadOf(decision);
    return line(
      request,
      "info",
      {
        decision: decision.topic === "workflow.approved" ? "approved" : "rejected",
        decision_by: decision_by ?? "",
        ...(reason === null ? {} : { reason }),
        action: payloadOf(request).action_summary,
      },
      decision,
    );
  },
  expired: (request: EventEnvelope): AuditInput =>
    line(request, "warn", { decision: "expired", action: payloadOf(request).action_summary, expires_at: payloadOf(request).expires_at }),
};
