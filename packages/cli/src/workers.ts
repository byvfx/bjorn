// harness workers status|ping|restart (spec 5.10, 5.11, ADR-026, ADR-027): a harness_control.v1 WorkersRequest
// on `harness.control.workers.<verb>`, and the replies of every orchestrator that serves the
// target, collected for a quiet spell.
import type { NatsConnection } from "@nats-io/transport-node";
import {
  CONTROL_SUBJECT_PREFIX,
  type ControlTarget,
  type DccKind,
  type Verb,
  type Worker,
  WorkersReply,
  WorkersRequest,
} from "@vfx-harness/contracts";
import { controlRequestId, targetText } from "@vfx-harness/orchestrator";

/** How long to wait for answers: in all, and after the last one before giving up on more. */
export interface Wait {
  maxMs: number;
  stallMs?: number;
}

/**
 * `status` answers at once. `ping` waits on each sidecar's `worker.ping` (5 s at most on the
 * orchestrator's side): asked of every orchestrator it takes every answer in that time, with no
 * quiet spell cutting off a slow one; asked of one target it ends soon after that one answers.
 * `restart` starts a sidecar again, which may take a minute; it names its target, so the first
 * answer is the one.
 */
export function waitFor(request: WorkersRequest): Wait {
  switch (request.verb) {
    case "status":
      return { maxMs: 3_000, stallMs: 500 };
    case "ping":
      return request.target === undefined ? { maxMs: 6_500 } : { maxMs: 6_500, stallMs: 300 };
    case "restart":
      return { maxMs: 120_000, stallMs: 500 };
  }
}

export function workersRequest(verb: Verb, user: string, dcc?: DccKind, target?: ControlTarget, sessionId?: string, via = "cli"): WorkersRequest {
  return WorkersRequest.parse({
    spec_version: "1.0",
    verb,
    request_id: controlRequestId(),
    initiator: `${via}:${user}`,
    ...(dcc === undefined ? {} : { dcc }),
    ...(target === undefined ? {} : { target }),
    ...(sessionId === undefined ? {} : { session_id: sessionId }),
  });
}

/** What came back: the replies, and how many answers were not WorkersReplies to this request. */
export interface Answers {
  replies: WorkersReply[];
  malformed: number;
}

/** Send the request and collect the replies; NoRespondersError when no orchestrator listens. */
export async function askWorkers(
  nc: NatsConnection,
  request: WorkersRequest,
  wait: Wait = waitFor(request),
  prefix: string = CONTROL_SUBJECT_PREFIX,
): Promise<Answers> {
  const answers: Answers = { replies: [], malformed: 0 };
  const messages = await nc.requestMany(`${prefix}.${request.verb}`, new TextEncoder().encode(JSON.stringify(request)), {
    strategy: wait.stallMs === undefined ? "timer" : "stall",
    maxWait: wait.maxMs,
    ...(wait.stallMs === undefined ? {} : { stall: wait.stallMs }),
  });
  for await (const message of messages) {
    let parsed;
    try {
      parsed = WorkersReply.safeParse(JSON.parse(new TextDecoder().decode(message.data)));
    } catch {
      parsed = null;
    }
    if (parsed?.success && parsed.data.request_id === request.request_id) answers.replies.push(parsed.data);
    else answers.malformed += 1;
  }
  return answers;
}

function workerLine(worker: Worker): string {
  const { sidecar } = worker;
  const parts = [`${worker.dcc} (${worker.session_id}): ${worker.halted ? "HALTED" : sidecar.status}`];
  if (sidecar.pid !== null) parts.push(`pid ${sidecar.pid}`);
  parts.push(`last ping ${sidecar.last_ping_at}`);
  if (worker.crashes > 0) parts.push(`${worker.crashes} crash${worker.crashes === 1 ? "" : "es"} in the window`);
  if (worker.ping !== undefined) parts.push(worker.ping.ok ? `ping ok in ${worker.ping.ms} ms` : `ping failed: ${worker.ping.detail}`);
  return parts.join(", ");
}

/** One line per worker per orchestrator; an error is one line too. */
export function replyLines(reply: WorkersReply): string[] {
  const who = `${targetText(reply.target)} (${reply.orchestrator})`;
  if (reply.error !== undefined) {
    const detail = reply.error.data?.detail;
    return [`${who}: ${reply.error.message}${detail === undefined ? "" : ` ${detail}`}`];
  }
  const workers = reply.workers ?? [];
  if (workers.length === 0) return [`${who}: no sidecars`];
  return workers.map((worker) => `${who} ${workerLine(worker)}`);
}
