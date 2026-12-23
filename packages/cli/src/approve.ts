// `harness approve <trace_id> [--reason ...]` and `harness reject <trace_id> --reason ...` (spec
// 5.8, 3.2, ADR-025): read VFX_APPROVALS, find the trace's open request, publish the decision.
import type { JetStreamClient, JetStreamManager } from "@nats-io/jetstream";
import { type ApprovalGatePayload, EventEnvelope, LogicalUri } from "@vfx-harness/contracts";
import {
  APPROVALS_STREAM,
  type Decision,
  PathMapError,
  type PathResolver,
  approvalDecision,
  flat,
  jetStreamApprovals,
} from "@vfx-harness/orchestrator";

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

/** Whether a request's preview is named as a logical URI (`shows://...`), which no program opens as it is. */
export const previewIsLogical = (request: EventEnvelope): boolean =>
  LogicalUri.safeParse(payloadOf(request).preview_uri).success;

/**
 * A request's preview as a path of this machine, where it is named as a logical URI whose root
 * `resolver` mounts here. Undefined for any other: none, one named as a path already (a file in
 * the sidecar's scratch dir, as a rule), and a URI this machine has no mount for.
 */
export function previewPath(request: EventEnvelope, resolver: PathResolver | undefined): string | undefined {
  if (resolver === undefined || !previewIsLogical(request)) return undefined;
  try {
    return resolver.toHost(payloadOf(request).preview_uri!);
  } catch (error) {
    if (error instanceof PathMapError) return undefined;
    throw error;
  }
}

/**
 * An open request as `--json` lists it: what a person choosing is shown, field by field.
 * `preview_uri` is as the request has it, `null` for none; `preview_path` is there when that is
 * a logical URI the path map mounts on this machine.
 */
export function requestSummary(request: EventEnvelope, resolver?: PathResolver) {
  const payload = payloadOf(request);
  const path = previewPath(request, resolver);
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
    preview_uri: payload.preview_uri,
    ...(path === undefined ? {} : { preview_path: path }),
  };
}

/**
 * The line under a listed request that says where its preview is, for a person to open: the
 * path on this machine where the path map gives one, else what the request names. None for a
 * request without a preview. The name is the sidecar's, so it is written on one line.
 */
export function previewLine(request: EventEnvelope, resolver?: PathResolver): string | undefined {
  const named = payloadOf(request).preview_uri;
  return named === null ? undefined : `preview: ${flat(previewPath(request, resolver) ?? named)}`;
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

/**
 * Publish the decision to VFX_APPROVALS; the orchestrator runs or drops the held call. Says
 * whether the bus took it as a duplicate: the same decision sent once already, within its window.
 */
export async function decide(
  js: JetStreamClient,
  request: EventEnvelope,
  decision: Decision,
  decisionBy: string,
  reason: string | null,
  now: Date,
): Promise<{ sent: EventEnvelope; duplicate: boolean }> {
  if (decision === "rejected" && (reason === null || reason.trim() === "")) {
    throw new ApprovalError("a rejection needs --reason");
  }
  const sent = approvalDecision(request, decision, decisionBy, reason, now);
  const { duplicate } = await jetStreamApprovals(js).publish(sent);
  return { sent, duplicate };
}
