// The ack wait under a long preparation, on a live JetStream (spec 5.4, 5.11): a sidecar's start
// and its `scene.open` each end within the consumer's `ack_wait`, and together outlast it. The
// dispatcher keeps the message's wait extended the whole time, so the bus does not deliver the
// event a second time under its own preparation.
//
// Needs `pnpm bus:up`; SKIP_NATS_TESTS=1 skips it (see tests/contract/jetstream.test.ts).
import { randomUUID } from "node:crypto";
import { mkdtempSync, readFileSync, rmSync } from "node:fs";
import { tmpdir } from "node:os";
import { join, resolve } from "node:path";
import { createModels } from "@earendil-works/pi-ai/models";
import { fauxAssistantMessage, fauxProvider, fauxText } from "@earendil-works/pi-ai/providers/faux";
import { type ConsumerConfig, type JetStreamClient, type JetStreamManager, jetstream, jetstreamManager } from "@nats-io/jetstream";
import { type NatsConnection, connect } from "@nats-io/transport-node";
import { afterAll, beforeAll, describe, expect, test, vi } from "vitest";
import { printableNatsUrl } from "../../packages/cron-bridge/src/index.ts";
import {
  Agents,
  AuditLog,
  Dispatcher,
  type MessageHandler,
  PiHost,
  type PiHostOptions,
  SidecarSupervisor,
  consumeEvents,
} from "../../packages/orchestrator/src/index.ts";
import { bytes, envelope } from "./envelopes.ts";

const url = process.env.NATS_URL ?? `nats://127.0.0.1:${process.env.NATS_PORT || "4222"}`;
const consumerDefaults: Partial<ConsumerConfig> = JSON.parse(
  readFileSync(new URL("../../infra/nats/consumer-defaults.json", import.meta.url), "utf8"),
);
const python = resolve(
  process.env.VFX_PYTHON ?? (process.platform === "win32" ? ".venv/Scripts/python.exe" : ".venv/bin/python"),
);
const SECOND_NS = 1_000_000_000;
const pause = (ms: number) => new Promise((done) => setTimeout(done, ms));

describe.skipIf(process.env.SKIP_NATS_TESTS === "1")("the ack wait under a long preparation", { timeout: 120_000 }, () => {
  const run = randomUUID().replaceAll("-", "").slice(0, 12);
  const subject = `blender.ack_wait_test_${run}.published`;
  const durable = `ack_wait_test_${run}`;
  const session = `pi_sess_usd_ackwait_${run}`;
  let nc: NatsConnection;
  let js: JetStreamClient;
  let jsm: JetStreamManager;
  let dir: string;
  let supervisor: SidecarSupervisor;
  let host: PiHost;
  let consuming: Promise<void>;
  const stop = new AbortController();
  /** Each delivery the bus made, and what the dispatcher answered it. */
  const deliveries: { count: number; outcome: unknown }[] = [];

  beforeAll(async () => {
    try {
      nc = await connect({ servers: url, timeout: 5000, reconnect: false });
    } catch (cause) {
      throw new Error(`NATS is not reachable at ${printableNatsUrl(url)}: run \`pnpm bus:up\` (or set SKIP_NATS_TESTS=1)`, { cause });
    }
    js = jetstream(nc);
    jsm = await jetstreamManager(nc);
    dir = mkdtempSync(join(tmpdir(), "vfx-ackwait-"));
    const audit = new AuditLog({ dir: join(dir, "logs") });
    supervisor = new SidecarSupervisor({
      shot: "sh010",
      scratchRoot: join(dir, "scratch"),
      socketDir: dir,
      jailFlags: ["--allowed-root", join(dir, "shows")],
      audit,
      pingIntervalMs: 60_000,
    });
    // A DCC that is slow to come up and slow to open its scene: 2 s and 3.5 s on top of the
    // mock's own, each inside the 5 s ack wait below, the two together past it. Only the start
    // and the open themselves are slow: asked again by the turn, both answer at once. (The
    // turn has the 4 s left of the wait after the timer's last signal, and takes a fraction.)
    let started = false;
    let opened = false;
    const sidecars: PiHostOptions["sidecars"] = {
      client: (id) => supervisor.client(id),
      get: (id) => supervisor.get(id),
      ensure: async (spec) => {
        const sidecar = await supervisor.ensure(spec);
        if (!started) await pause(2_000);
        started = true;
        return sidecar;
      },
      attach: async (id, workfile) => {
        if (!opened) await pause(3_500);
        opened = true;
        return supervisor.attach(id, workfile);
      },
    };
    const ollama = fauxProvider({ provider: "ollama", models: [{ id: "primary-14b" }] });
    ollama.setResponses([() => fauxAssistantMessage(fauxText("nothing to stage"))]);
    const models = createModels();
    models.setProvider(ollama.provider);
    const llm = { provider: "ollama", model: "primary-14b" };
    const agents = Agents.from({
      agents: {
        usd_agent: {
          dcc: "usd",
          primary_llm: llm,
          local_fallback_llm: llm,
          escalation_llm: llm,
          escalate_on: [],
          max_tokens_per_turn: 512,
          max_turns_per_event: 4,
          sidecar_cmd: [python, "-m", "vfx_mock_worker"],
        },
      },
    });
    host = new PiHost({ agents, models, sidecars, dataDir: join(dir, "sessions"), audit });
    // As the orchestrator sets it: a quarter of the consumer's ack wait.
    const dispatcher = new Dispatcher({ host, audit, deadLetters: { publish: async () => {} }, workingIntervalMs: 1_000 });
    const recording: MessageHandler = {
      handle: async (message) => {
        const outcome = await dispatcher.handle(message);
        deliveries.push({ count: message.deliveryCount, outcome });
        return outcome;
      },
    };
    consuming = consumeEvents({
      js,
      jsm,
      dispatcher: recording,
      durable,
      consumerConfig: { ...consumerDefaults, deliver_policy: "new", ack_wait: 5 * SECOND_NS },
      filterSubjects: [subject],
      signal: stop.signal,
    });
    await vi.waitFor(async () => void (await jsm.consumers.info("VFX_EVENTS", durable)), { timeout: 15_000, interval: 100 });
  }, 60_000);

  afterAll(async () => {
    stop.abort();
    await consuming?.catch(() => {});
    await host?.close();
    await supervisor?.shutdown();
    // Leave the dev bus as it was found.
    await jsm?.consumers.delete("VFX_EVENTS", durable).catch(() => {});
    await jsm?.streams.purge("VFX_EVENTS", { filter: subject }).catch(() => {});
    await nc?.close();
    if (dir !== undefined) rmSync(dir, { recursive: true, force: true });
  });

  test("a start and an open that together outlast the ack wait get the event delivered once", async () => {
    const event = envelope({
      topic: subject,
      session,
      key: `sh010:ack_wait:${run}`,
      event_id: `evt_ackwait_${run}`,
      workfile: join(dir, "shows", "sh010_layout_v001.usda"),
    });
    await js.publish(subject, bytes(event), { msgID: `ack_wait:${run}` });
    await vi.waitFor(() => expect(deliveries.some((delivery) => delivery.outcome === "completed")).toBe(true), {
      timeout: 60_000,
      interval: 100,
    });
    // Long enough for a delivery the bus still owed (a nak's delay, the ack wait) to show.
    await pause(7_000);
    expect(deliveries).toEqual([{ count: 1, outcome: "completed" }]);
    const consumer = await jsm.consumers.info("VFX_EVENTS", durable);
    expect(consumer.num_ack_pending).toBe(0);
    expect(consumer.num_redelivered).toBe(0);
  });
});
