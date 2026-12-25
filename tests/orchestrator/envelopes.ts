// A valid EventEnvelope v1 for the orchestrator tests, changed per test through `overrides`; the
// shot's record; and the messages of VFX_APPROVALS a test on the live bus wrote, to delete them after.
import { mkdirSync, writeFileSync } from "node:fs";
import { join } from "node:path";
import type { JetStreamClient, JetStreamManager } from "@nats-io/jetstream";
import { type EventEnvelope, EventEnvelope as Model } from "@vfx-harness/contracts";

export interface EnvelopeOverrides {
  topic?: string;
  event_id?: string;
  trace_id?: string;
  key?: string;
  session?: string;
  target_agent?: string | null;
  hop_count?: number;
  attempt?: number;
  max_attempts?: number;
  backoff_ms?: number;
  content_flags?: string[];
  routing_policy?: "local_only" | "allow_cloud_escalation";
  mode?: "pubsub" | "a2a_task";
  payload?: Record<string, unknown>;
  requires_approval?: boolean;
  /** The show, sequence and shot (default TEST_SHOW/sq010/sh010). */
  shot?: { show: string; sequence: string; shot: string };
  /** The workfile the session's sidecar opens (default under /shows/TEST_SHOW). */
  workfile?: string;
}

export function envelope(overrides: EnvelopeOverrides = {}): EventEnvelope {
  const data = {
    spec_version: "1.0",
    event_id: overrides.event_id ?? "evt_test_0001",
    topic: overrides.topic ?? "blender.layout.published",
    timestamp: "2026-12-08T10:00:00Z",
    routing: {
      source_agent: "blender_agent",
      ...(overrides.target_agent === null ? {} : { target_agent: overrides.target_agent ?? "usd_agent" }),
      mode: overrides.mode ?? "pubsub",
    },
    trace: { trace_id: overrides.trace_id ?? "trc_test_sh010", hop_count: overrides.hop_count ?? 1, max_hops: 5 },
    durability: {
      idempotency_key: overrides.key ?? "sh010:layout:usd:v001:stage_layout",
      session_id: overrides.session ?? "pi_sess_usd_sh010",
      attempt: overrides.attempt ?? 1,
      max_attempts: overrides.max_attempts ?? 3,
      backoff_ms: overrides.backoff_ms ?? 5000,
      ttl_sec: 3600,
    },
    pipeline: {
      show: "TEST_SHOW",
      sequence: "sq010",
      shot: "sh010",
      ...overrides.shot,
      department: "layout",
      workfile: overrides.workfile ?? "/shows/TEST_SHOW/sq010/sh010/usd/sh010_layout_v001.usda",
    },
    governance: {
      initiator: "a2a:blender_agent",
      auth_scope: ["usd:stage_read", "usd:validate"],
      requires_approval: overrides.requires_approval ?? false,
      routing_policy: overrides.routing_policy ?? "allow_cloud_escalation",
      content_flags: overrides.content_flags ?? [],
    },
    payload:
      overrides.payload ??
      (overrides.mode === "a2a_task"
        ? {
            task_id: "a2a_test",
            state: "submitted",
            goal: "Stage the layout",
            constraints: {},
            reply_subject: "a2a.reply.blender_agent.sh010",
            result_artifact_uri: null,
          }
        : { artifact_uri: "/shows/TEST_SHOW/sq010/sh010/publish/layout/sh010_layout_v001.usd" }),
  };
  return Model.parse(data);
}

/** The envelopes' own shot. */
export const SHOT = { show: "TEST_SHOW", sequence: "sq010", shot: "sh010" };

/** A shot's record (6.14) on which a person said that no content flag applies, changed through `overrides`. */
export const shotRecord = (overrides: Record<string, unknown> = {}): Record<string, unknown> => ({
  ...SHOT,
  frames: [1001, 1120],
  fps: 24,
  size: [1920, 1080],
  content_flags: [],
  ...overrides,
});

/** Write `record` (text as it is) where the path map finds the record of `shot`; the file's path. */
export function writeShotRecord(showsRoot: string, record: unknown = shotRecord(), shot = SHOT): string {
  const folder = join(showsRoot, shot.show, shot.sequence, shot.shot);
  mkdirSync(folder, { recursive: true });
  const file = join(folder, "shot.json");
  writeFileSync(file, typeof record === "string" ? record : JSON.stringify(record));
  return file;
}

export const bytes = (value: unknown): Uint8Array => new TextEncoder().encode(JSON.stringify(value));

/**
 * The sequence numbers of the VFX_APPROVALS messages whose approval id `mine` says is the
 * test's: a request or a decision the CLI published, whose number the test never saw. The
 * stream is shared, so a test deletes these and nothing else.
 */
export async function approvalMessages(js: JetStreamClient, jsm: JetStreamManager, mine: (approvalId: string) => boolean): Promise<number[]> {
  if ((await jsm.streams.info("VFX_APPROVALS")).state.messages === 0) return [];
  const messages = await (await js.consumers.get("VFX_APPROVALS")).consume();
  const seqs: number[] = [];
  try {
    for await (const message of messages) {
      try {
        if (mine(String(JSON.parse(new TextDecoder().decode(message.data))?.payload?.approval_id))) seqs.push(message.seq);
      } catch {
        // not JSON: not the test's
      }
      if (message.info.pending === 0) break;
    }
  } finally {
    await messages.close();
  }
  return seqs;
}
