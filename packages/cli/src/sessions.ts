// `harness sessions list | inspect <session_id>` (spec 5.8, ADR-025): PiDccAppState read from the
// orchestrator's session stores, read-only, as the host itself looks at a lease before it opens
// a session to write. Nothing is changed, so a running orchestrator is not disturbed.
import { existsSync, readdirSync } from "node:fs";
import { join } from "node:path";
import { BACKGROUND_CONTEXT } from "@earendil-works/chord/context";
import { createModels } from "@earendil-works/pi-ai/models";
import { Harness, createRegistry } from "@earendil-works/pi-durable";
import { openNodeSqliteStorage } from "@earendil-works/pi-durable/storage/sqlite/node";
import type { PiDccAppState } from "@vfx-harness/contracts";
import { AppStateDoc, leaseExpired, latestVerifiedCheckpoint } from "@vfx-harness/orchestrator";

const SESSION_ID = /^[A-Za-z0-9_.-]+$/;

export class SessionError extends Error {
  override name = "SessionError";
}

/** The session ids with a store in `dataDir`, sorted. */
export function listSessionIds(dataDir: string): string[] {
  if (!existsSync(dataDir)) return [];
  return readdirSync(dataDir)
    .filter((name) => name.endsWith(".sqlite"))
    .map((name) => name.slice(0, -".sqlite".length))
    .filter((id) => SESSION_ID.test(id))
    .sort();
}

/** A session's state, read without writing; `null` for a store that has none yet. */
export async function readSession(dataDir: string, sessionId: string): Promise<PiDccAppState | null> {
  if (!SESSION_ID.test(sessionId)) throw new SessionError(`${sessionId} is not a session id`);
  const file = join(dataDir, `${sessionId}.sqlite`);
  if (!existsSync(file)) throw new SessionError(`no session ${sessionId} in ${dataDir}`);
  const viewer = await Harness.open(
    await openNodeSqliteStorage(file),
    { models: createModels(), registry: createRegistry(), readOnly: true },
    BACKGROUND_CONTEXT,
  );
  try {
    return ((await viewer.snapshot(AppStateDoc, BACKGROUND_CONTEXT))?.state ?? null) as PiDccAppState | null;
  } finally {
    await viewer.close(BACKGROUND_CONTEXT);
  }
}

/** One line for `sessions list`. */
export function sessionLine(sessionId: string, state: PiDccAppState | null, now: Date): string {
  if (state === null) return `${sessionId}  (not started)`;
  const target = state.pipeline_target;
  const lease = leaseExpired(state.lease, now) ? "lease expired" : `leased to ${state.lease.owner_id}`;
  const waiting = state.in_flight.filter((task) => task.status === "awaiting_approval").length;
  const flight = state.in_flight.length === 0 ? "idle" : `${state.in_flight.length} in flight${waiting > 0 ? ` (${waiting} awaiting approval)` : ""}`;
  return `${sessionId}  ${state.dcc}  ${target.show}/${target.sequence}/${target.shot}  ${flight}  ${lease}`;
}

/** What `sessions inspect` shows: the target, in_flight, the latest verified checkpoint, the lease. */
export function sessionDetail(sessionId: string, state: PiDccAppState | null, now: Date): string {
  if (state === null) return `${sessionId}: not started`;
  const checkpoint = latestVerifiedCheckpoint(state);
  const keys = Object.keys(state.processed_keys);
  return [
    `session ${sessionId} (${state.dcc})`,
    `pipeline_target: ${JSON.stringify(state.pipeline_target)}`,
    `lease: ${state.lease.owner_id}, heartbeat ${state.lease.heartbeat_at}${leaseExpired(state.lease, now) ? " (expired)" : ""}`,
    `sidecar: ${state.sidecar.status} at ${state.sidecar.endpoint}`,
    `latest verified checkpoint_ref: ${checkpoint?.checkpoint_id ?? "none"}`,
    `in_flight: ${state.in_flight.length === 0 ? "none" : ""}`,
    ...state.in_flight.map((task) => `  ${task.task_id} ${task.kind} ${task.status} since ${task.started_at} (trace ${task.trace_id})`),
    `processed_keys: ${keys.length}${keys.length > 0 ? `, latest ${keys.at(-1)}` : ""}`,
  ].join("\n");
}
