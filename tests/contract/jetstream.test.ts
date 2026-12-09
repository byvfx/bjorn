// Acceptance criterion 5: a live NATS JetStream carries the topology of spec section 5.4
// (ADR-011), and a second publish with the same Nats-Msg-Id is dropped as a duplicate.
//
// Needs the local bus: `pnpm bus:up`. NATS_URL points elsewhere (NATS_PORT, as Compose reads it,
// is enough for another local port); SKIP_NATS_TESTS=1 skips the live half where no Linux
// containers can run (the Windows CI runner).
import { randomUUID } from "node:crypto";
import { readFileSync, readdirSync } from "node:fs";
import { fileURLToPath } from "node:url";
import { EventEnvelope } from "@vfx-harness/contracts";
import {
  type ConsumerConfig,
  type JetStreamClient,
  type JetStreamManager,
  type StreamConfig,
  jetstream,
  jetstreamManager,
} from "@nats-io/jetstream";
import { type NatsConnection, connect, headers } from "@nats-io/transport-node";
import { afterAll, beforeAll, describe, expect, test } from "vitest";
import { printableNatsUrl } from "../../packages/cron-bridge/src/bridge.ts";

const url = process.env.NATS_URL ?? `nats://127.0.0.1:${process.env.NATS_PORT || "4222"}`;
const topology = new URL("../../infra/nats/", import.meta.url);
const readJson = (path: string) => JSON.parse(readFileSync(new URL(path, topology), "utf8"));

const streamFiles = readdirSync(fileURLToPath(new URL("streams/", topology))).sort();
const streams: StreamConfig[] = streamFiles.map((file) => readJson(`streams/${file}`));
const consumerDefaults: Partial<ConsumerConfig> = readJson("consumer-defaults.json");

const SECOND = 1_000_000_000; // JetStream durations are nanoseconds
const MINUTE = 60 * SECOND;
const DAY = 24 * 60 * MINUTE;

describe("the topology files state what the spec states", () => {
  const byName = Object.fromEntries(streams.map((stream) => [stream.name, stream]));

  test("three streams: VFX_EVENTS, VFX_APPROVALS, VFX_DLQ", () => {
    expect(Object.keys(byName).sort()).toEqual(["VFX_APPROVALS", "VFX_DLQ", "VFX_EVENTS"]);
    expect(streamFiles).toEqual(["VFX_APPROVALS.json", "VFX_DLQ.json", "VFX_EVENTS.json"]);
  });

  test("VFX_EVENTS", () => {
    expect(byName.VFX_EVENTS).toMatchObject({
      subjects: ["schedule.>", "houdini.>", "blender.>", "nuke.>", "usd.>", "comfyui.>", "a2a.>"],
      retention: "limits",
      storage: "file",
      max_age: 7 * DAY,
      duplicate_window: 15 * MINUTE,
    });
  });

  test("VFX_APPROVALS", () => {
    expect(byName.VFX_APPROVALS).toMatchObject({
      subjects: ["workflow.approval_requested", "workflow.approved", "workflow.rejected"],
      retention: "limits",
      storage: "file",
      max_age: 7 * DAY,
      duplicate_window: 15 * MINUTE,
    });
  });

  test("VFX_DLQ", () => {
    expect(byName.VFX_DLQ).toMatchObject({
      subjects: ["dlq.>"],
      retention: "limits",
      storage: "file",
      max_age: 30 * DAY,
    });
  });

  test("the duplicate window outlasts the cron bridge's 5-minute lookback", () => {
    expect(byName.VFX_EVENTS?.duplicate_window).toBeGreaterThan(5 * MINUTE);
  });

  test("consumers: explicit acks, ack_wait 120s, max_deliver 250 (a backstop, ADR-028)", () => {
    expect(consumerDefaults).toEqual({
      ack_policy: "explicit",
      ack_wait: 120 * SECOND,
      max_deliver: 250,
    });
  });
});

describe.skipIf(process.env.SKIP_NATS_TESTS === "1")("a live JetStream", () => {
  let nc: NatsConnection;
  let jsm: JetStreamManager;
  let js: JetStreamClient;
  const published: number[] = [];
  const consumers: string[] = [];

  beforeAll(async () => {
    try {
      nc = await connect({ servers: url, timeout: 5000, reconnect: false });
    } catch (cause) {
      throw new Error(
        `NATS is not reachable at ${printableNatsUrl(url)}: run \`pnpm bus:up\` (or set SKIP_NATS_TESTS=1)`,
        { cause },
      );
    }
    jsm = await jetstreamManager(nc);
    js = jetstream(nc);
  });

  afterAll(async () => {
    // Leave the dev bus as it was found: no stray events for a Phase 1 consumer to trip on.
    for (const name of consumers) await jsm?.consumers.delete("VFX_EVENTS", name).catch(() => {});
    for (const seq of published) await jsm?.streams.deleteMessage("VFX_EVENTS", seq).catch(() => {});
    await nc?.close();
  });

  test.each(streams)("stream $name is configured as its file says", async (expected) => {
    const { config } = await jsm.streams.info(expected.name);
    expect(config).toMatchObject({
      subjects: expected.subjects,
      retention: expected.retention,
      storage: expected.storage,
      max_age: expected.max_age,
      duplicate_window: expected.duplicate_window,
    });
  });

  test("a publish with a Nats-Msg-Id already seen is deduplicated", async () => {
    const run = randomUUID().replaceAll("-", "");
    const subject = `comfyui.contract_test.${run}`;
    const envelope = EventEnvelope.parse({
      spec_version: "1.0",
      event_id: `evt_${run}`,
      topic: subject,
      timestamp: "2026-12-06T08:12:40Z",
      routing: { source_agent: "contract_test", mode: "pubsub" },
      trace: { trace_id: `trc_${run}`, hop_count: 0, max_hops: 5 },
      durability: {
        idempotency_key: `sh010:comp:comfyui:${run}:smoke`,
        session_id: "pi_sess_comfyui_sh010",
        attempt: 1,
        max_attempts: 3,
        backoff_ms: 5000,
        ttl_sec: 3600,
      },
      pipeline: { show: "TEST_SHOW", sequence: "sq010", shot: "sh010" },
      governance: {
        initiator: "test:contract",
        auth_scope: [],
        requires_approval: false,
        routing_policy: "local_only",
        content_flags: [],
      },
      payload: {},
    });
    const body = new TextEncoder().encode(JSON.stringify(envelope));
    const msgID = envelope.durability.idempotency_key;

    // The header by its own name first, then the client's msgID option: the same mechanism.
    const withHeader = headers();
    withHeader.set("Nats-Msg-Id", msgID);
    const first = await js.publish(subject, body, { headers: withHeader });
    published.push(first.seq);
    expect(first).toMatchObject({ stream: "VFX_EVENTS", duplicate: false });

    const second = await js.publish(subject, body, { msgID });
    expect(second).toMatchObject({ stream: "VFX_EVENTS", duplicate: true, seq: first.seq });

    // A different id is a different event.
    const third = await js.publish(subject, body, { msgID: `${msgID}:retry` });
    published.push(third.seq);
    expect(third.duplicate).toBe(false);
    expect(third.seq).toBeGreaterThan(first.seq);

    // A durable pull consumer built from the defaults sees exactly the two stored events.
    const durable = `contract_test_${run}`;
    consumers.push(durable);
    const info = await jsm.consumers.add("VFX_EVENTS", {
      ...consumerDefaults,
      durable_name: durable,
      filter_subject: subject,
    });
    expect(info.config).toMatchObject({
      ack_policy: "explicit",
      ack_wait: 120 * SECOND,
      max_deliver: 250,
    });

    const consumer = await js.consumers.get("VFX_EVENTS", durable);
    const delivered: number[] = [];
    for await (const message of await consumer.fetch({ max_messages: 5, expires: 2000 })) {
      expect(EventEnvelope.parse(message.json()).event_id).toBe(envelope.event_id);
      message.working(); // the in-flight heartbeat of spec 5.4: extends ack_wait
      message.ack();
      delivered.push(message.seq);
    }
    expect(delivered).toEqual([first.seq, third.seq]);
  });
});
