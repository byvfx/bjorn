// The cron bridge and the dispatcher on a live JetStream (spec 5.2 to 5.4): ticks published
// with their idempotency key as Nats-Msg-Id, a restarted bridge's republish dropped by the bus,
// each tick handed to the dispatcher once, and a message past its hop ceiling on VFX_DLQ as sent.
//
// Needs `pnpm bus:up`; SKIP_NATS_TESTS=1 skips it (see tests/contract/jetstream.test.ts).
import { randomUUID } from "node:crypto";
import { mkdtempSync, readFileSync, rmSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { type ConsumerConfig, type JetStreamClient, type JetStreamManager, jetstream, jetstreamManager } from "@nats-io/jetstream";
import { type NatsConnection, connect } from "@nats-io/transport-node";
import { EventEnvelope } from "@vfx-harness/contracts";
import { afterAll, beforeAll, describe, expect, test, vi } from "vitest";
import { CronBridge, compileSchedules, jetStreamPublisher, printableNatsUrl } from "../../packages/cron-bridge/src/index.ts";
import {
  AuditLog,
  Dispatcher,
  JetStreamDeadLetters,
  type SessionHost,
  busMessage,
  consumeEvents,
} from "../../packages/orchestrator/src/index.ts";

const url = process.env.NATS_URL ?? `nats://127.0.0.1:${process.env.NATS_PORT || "4222"}`;
const consumerDefaults: Partial<ConsumerConfig> = JSON.parse(
  readFileSync(new URL("../../infra/nats/consumer-defaults.json", import.meta.url), "utf8"),
);

describe("busMessage", () => {
  test("passes each call through to the JetStream message", () => {
    const calls: string[] = [];
    const message = busMessage({
      subject: "schedule.usd.tick",
      data: new Uint8Array([1]),
      info: { deliveryCount: 2 },
      ack: () => calls.push("ack"),
      nak: (delay?: number) => calls.push(`nak:${delay}`),
      working: () => calls.push("working"),
      term: (reason?: string) => calls.push(`term:${reason}`),
    } as unknown as Parameters<typeof busMessage>[0]);
    expect(message.deliveryCount).toBe(2);
    message.ack();
    message.nak(15_000);
    message.working();
    message.term("max_hops_exceeded");
    expect(calls).toEqual(["ack", "nak:15000", "working", "term:max_hops_exceeded"]);
  });
});

describe.skipIf(process.env.SKIP_NATS_TESTS === "1")("the bridge and the dispatcher on a live bus", { timeout: 30_000 }, () => {
  let nc: NatsConnection;
  let js: JetStreamClient;
  let jsm: JetStreamManager;
  let dir: string;
  const run = randomUUID().replaceAll("-", "").slice(0, 12);
  const topic = `schedule.cron_test_${run}.tick`;
  const loop = `a2a.cron_test_${run}.loop`;
  const durable = `cron_test_${run}`;

  beforeAll(async () => {
    try {
      nc = await connect({ servers: url, timeout: 5000, reconnect: false });
    } catch (cause) {
      throw new Error(`NATS is not reachable at ${printableNatsUrl(url)}: run \`pnpm bus:up\` (or set SKIP_NATS_TESTS=1)`, { cause });
    }
    js = jetstream(nc);
    jsm = await jetstreamManager(nc);
    dir = mkdtempSync(join(tmpdir(), "vfx-bus-"));
  });

  afterAll(async () => {
    // Leave the dev bus as it was found.
    await jsm?.consumers.delete("VFX_EVENTS", durable).catch(() => {});
    for (const subject of [topic, loop]) await jsm?.streams.purge("VFX_EVENTS", { filter: subject }).catch(() => {});
    await jsm?.streams.purge("VFX_DLQ", { filter: `dlq.${loop}` }).catch(() => {});
    await nc?.close();
    if (dir) rmSync(dir, { recursive: true, force: true });
  });

  test("five ticks run once each, a restart's republish is dropped, and a hop-6 event is dead-lettered", async () => {
    const shots = ["sh010", "sh020", "sh030", "sh040", "sh050"];
    const schedules = compileSchedules({
      schedules: [
        {
          id: `cron_test_${run}`,
          cron: "0 12 * * *",
          timezone: "UTC",
          overlap_policy: "skip",
          topic,
          target_agent: "usd_agent",
          session_template: `pi_sess_usd_{{shot}}_${run}`,
          idempotency_template: `{{shot}}:cron_test_${run}:{{fire_iso_minute}}`,
          auth_scope: ["usd:stage_read"],
          requires_approval: false,
          // A session each: none waits on another, so no tick depends on a busy nak (which
          // counts against max_deliver; see HANDOFF.md).
          targets: shots.map((shot) => ({ show: "TEST_SHOW", sequence: "sq010", shot })),
        },
      ],
    });
    const now = () => Date.parse("2026-12-07T12:00:30Z"); // any fixed time: the window is what counts
    const options = { schedules, publisher: jetStreamPublisher(js), now };
    const first = await new CronBridge(options).tick();
    expect(first).toMatchObject({ published: 5, duplicates: 0, failed: false });
    // A restart publishes the same five minutes again: the bus holds them already.
    const again = await new CronBridge(options).tick();
    expect(again).toMatchObject({ published: 0, duplicates: 5, failed: false });

    // A message past its hop ceiling, beside the ticks.
    const tick = EventEnvelope.parse(JSON.parse(new TextDecoder().decode((await jsm.streams.getMessage("VFX_EVENTS", { last_by_subj: topic }))!.data)));
    const looping = { ...tick, topic: loop, trace: { ...tick.trace, hop_count: 6 }, durability: { ...tick.durability, idempotency_key: `loop:${run}` } };
    const loopBytes = new TextEncoder().encode(JSON.stringify(looping));
    await js.publish(loop, loopBytes, { msgID: `loop:${run}` });

    const turns: string[] = [];
    const host: SessionHost = {
      prepare: async () => null,
      recordKey: async () => {},
      runTurn: async (envelope) => void turns.push(envelope.durability.idempotency_key),
    };
    const dispatcher = new Dispatcher({ host, deadLetters: new JetStreamDeadLetters(js), audit: new AuditLog({ dir }) });
    const stop = new AbortController();
    const consuming = consumeEvents({
      js,
      jsm,
      dispatcher,
      durable,
      consumerConfig: consumerDefaults,
      filterSubjects: [topic, loop],
      signal: stop.signal,
    });
    const letter = async () => (await jsm.streams.getMessage("VFX_DLQ", { last_by_subj: `dlq.${loop}` }).catch(() => null)) ?? null;
    await vi.waitFor(
      async () => {
        expect(turns).toHaveLength(5);
        expect(await letter()).not.toBeNull();
      },
      { timeout: 15_000, interval: 100 },
    );
    // Give a stray redelivery time to show, then stop.
    await new Promise((resolve) => setTimeout(resolve, 500));
    stop.abort();
    await consuming;

    // Each once (handled side by side, so in no set order).
    expect([...turns].sort()).toEqual(shots.map((shot) => `${shot}:cron_test_${run}:2026-12-07T12:00`));
    expect((await letter())!.data).toEqual(loopBytes);
    // Dead-lettered for its hop count, not for anything else wrong with it.
    const routed = readFileSync(join(dir, "audit.jsonl"), "utf8")
      .split("\n")
      .filter((line) => line !== "")
      .map((line) => JSON.parse(line) as { kind: string; data?: { subject?: string; reason?: string } })
      .filter((line) => line.kind === "dlq_routed");
    expect(routed).toMatchObject([{ data: { subject: loop, reason: "max_hops_exceeded", hop_count: 6, max_hops: 5 } }]);
    // Every message was acked or termed: nothing is left for the consumer.
    const info = await jsm.consumers.info("VFX_EVENTS", durable);
    expect(info.num_pending).toBe(0);
    expect(info.num_ack_pending).toBe(0);
    expect(info.config).toMatchObject({ ack_policy: "explicit", max_deliver: 3 });

    // The orchestrator started again after consumer-defaults.json changed: the durable is
    // updated, not refused as "consumer already exists".
    await consumeEvents({
      js,
      jsm,
      dispatcher,
      durable,
      consumerConfig: { ...consumerDefaults, max_deliver: 4 },
      filterSubjects: [topic, loop],
      signal: AbortSignal.abort(),
    });
    expect((await jsm.consumers.info("VFX_EVENTS", durable)).config.max_deliver).toBe(4);
  });

  test("a shutdown that aborts while the consumer is starting still ends the loop", async () => {
    const dispatcher = new Dispatcher({
      host: { prepare: async () => null, recordKey: async () => {}, runTurn: async () => {} },
      deadLetters: new JetStreamDeadLetters(js),
    });
    const stop = new AbortController();
    // Abort after the aborted check, while the consumer is being fetched: the abort event has
    // fired before the loop can listen for it.
    const racing = new Proxy(js, {
      get(target, property, receiver) {
        if (property !== "consumers") return Reflect.get(target, property, receiver);
        return {
          get: async (...args: Parameters<JetStreamClient["consumers"]["get"]>) => {
            const consumer = await target.consumers.get(...args);
            stop.abort();
            return consumer;
          },
        };
      },
    });
    const ended = consumeEvents({
      js: racing,
      jsm,
      dispatcher,
      durable,
      consumerConfig: consumerDefaults,
      filterSubjects: [topic, loop],
      signal: stop.signal,
    }).then(() => "ended");
    let timer: NodeJS.Timeout | undefined;
    const hung = new Promise((resolve) => {
      timer = setTimeout(() => resolve("still consuming after 5 s"), 5_000);
    });
    try {
      expect(await Promise.race([ended, hung])).toBe("ended");
    } finally {
      clearTimeout(timer);
    }
  });
});
