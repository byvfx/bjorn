// `harness approve <trace_id> [--reason ...]` and `harness reject <trace_id> --reason ...` (spec
// 5.8, 3.2, ADR-025): read VFX_APPROVALS, find the trace's open request, publish the decision.
import type { JetStreamClient, JetStreamManager } from "@nats-io/jetstream";
import { type ApprovalGatePayload, EventEnvelope } from "@vfx-harness/contracts";
import { APPROVALS_STREAM, type Decision, approvalDecision, jetStreamApprovals } from "@vfx-harness/orchestrator";

export class ApprovalError extends Error {
  override name = "ApprovalError";
}

const payloadOf = (envelope: EventEnvelope) => envelope.payload as unknown as ApprovalGatePayload;

/** Every message on VFX_APPROVALS, oldest first; one that is not an envelope is passed over. */
export async function readApprovals(js: JetStreamClient, jsm: JetStreamManager, idleMs = 5000): Promise<EventEnvelope[]> {
  const info = await jsm.streams.info(APPROVALS_STREAM);
  if (info.state.messages === 0) return [];
  // An ordered consumer: ephemeral, from the first message, gone when this is done.
  const consumer = await js.consumers.get(APPROVALS_STREAM);
  const messages = await consumer.consume();
  const envelopes: EventEnvelope[] = [];
  // The stream may empty between the count and the first delivery (max_age, a purge): with
  // nothing to deliver the loop would wait forever, so a quiet spell ends it.
  let quiet: NodeJS.Timeout | undefined;
  const wait = () => {
    clearTimeout(quiet);
    quiet = setTimeout(() => void messages.stop(), idleMs);
  };
  wait();
  try {
    for await (const message of messages) {
      wait();
      try {
        const parsed = EventEnvelope.safeParse(JSON.parse(new TextDecoder().decode(message.data)));
        if (parsed.success) envelopes.push(parsed.data);
      } catch {
        // not JSON: not ours to judge here
      }
      if (message.info.pending === 0) break;
    }
  } finally {
    clearTimeout(quiet);
    await messages.close();
  }
  return envelopes;
}

/** Requests with no decision yet, still open at `now`; for one trace when it is given. */
export function openRequests(envelopes: readonly EventEnvelope[], now: Date, traceId?: string): EventEnvelope[] {
  const decided = new Set(
    envelopes.filter((envelope) => envelope.topic !== "workflow.approval_requested").map((envelope) => payloadOf(envelope).approval_id),
  );
  const seen = new Set<string>();
  return envelopes.filter((envelope) => {
    if (envelope.topic !== "workflow.approval_requested") return false;
    const payload = payloadOf(envelope);
    if (traceId !== undefined && payload.trace_id !== traceId) return false;
    if (decided.has(payload.approval_id) || seen.has(payload.approval_id)) return false;
    seen.add(payload.approval_id);
    return Date.parse(payload.expires_at) > now.getTime();
  });
}

/** An open request as `--json` lists it: what a person choosing is shown, field by field. */
export function requestSummary(request: EventEnvelope) {
  const payload = payloadOf(request);
  return {
    approval_id: payload.approval_id,
    trace_id: payload.trace_id,
    agent: request.routing.source_agent,
    show: request.pipeline.show,
    sequence: request.pipeline.sequence,
    shot: request.pipeline.shot,
    action_summary: payload.action_summary,
    expires_at: payload.expires_at,
    content_flags: payload.content_flags,
  };
}

/** One line per open request, for a person choosing. */
export function describeRequest(request: EventEnvelope): string {
  const payload = payloadOf(request);
  const flags = payload.content_flags.length > 0 ? ` [content: ${payload.content_flags.join(", ")}]` : "";
  return `${payload.approval_id}  ${payload.trace_id}  ${request.routing.source_agent} on ${request.pipeline.show}/${request.pipeline.sequence}/${request.pipeline.shot}: ${payload.action_summary} (expires ${payload.expires_at})${flags}`;
}

/**
 * The request a decision answers: the trace's one open request, or the one `approvalId` names.
 * Refused when there is none, when the trace has several and none is named, and when the named
 * one was decided already or has expired.
 */
export function chooseRequest(
  envelopes: readonly EventEnvelope[],
  traceId: string,
  now: Date,
  approvalId?: string,
): EventEnvelope {
  const open = openRequests(envelopes, now, traceId);
  if (approvalId !== undefined) {
    const named = open.find((request) => payloadOf(request).approval_id === approvalId);
    if (named !== undefined) return named;
    const known = envelopes.some((envelope) => payloadOf(envelope).approval_id === approvalId && payloadOf(envelope).trace_id === traceId);
    throw new ApprovalError(
      known ? `${approvalId} is decided already or has expired` : `no approval request ${approvalId} for trace ${traceId}`,
    );
  }
  if (open.length === 1) return open[0]!;
  if (open.length === 0) {
    const asked = envelopes.some((envelope) => envelope.topic === "workflow.approval_requested" && payloadOf(envelope).trace_id === traceId);
    throw new ApprovalError(
      asked ? `trace ${traceId} has no open approval request: decided already, or expired` : `no approval request for trace ${traceId}`,
    );
  }
  throw new ApprovalError(
    `trace ${traceId} has ${open.length} open requests; name one with --approval:\n${open.map(describeRequest).join("\n")}`,
  );
}

/** Publish the decision to VFX_APPROVALS; the orchestrator runs or drops the held call. */
export async function decide(
  js: JetStreamClient,
  request: EventEnvelope,
  decision: Decision,
  decisionBy: string,
  reason: string | null,
  now: Date,
): Promise<EventEnvelope> {
  if (decision === "rejected" && (reason === null || reason.trim() === "")) {
    throw new ApprovalError("a rejection needs --reason");
  }
  const envelope = approvalDecision(request, decision, decisionBy, reason, now);
  await jetStreamApprovals(js).publish(envelope);
  return envelope;
}
