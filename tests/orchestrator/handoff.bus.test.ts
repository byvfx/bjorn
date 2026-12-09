// A handoff on a live JetStream (spec section 6.9, ADR-029): one agent's export becomes the next
// agent's event, published by the host to VFX_EVENTS and run in the next agent's own session of
// the shot. Both agents drive the mock worker here; Phase 2's acceptance does it with real ones.
//
// Needs `pnpm bus:up`; SKIP_NATS_TESTS=1 skips it (see tests/contract/jetstream.test.ts).
import { randomUUID } from "node:crypto";
import { mkdtempSync, readFileSync, rmSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { join, resolve } from "node:path";
import type { Message } from "@earendil-works/pi-ai";
import { createModels } from "@earendil-works/pi-ai/models";
import { type FauxResponseStep, fauxAssistantMessage, fauxProvider, fauxText, fauxToolCall } from "@earendil-works/pi-ai/providers/faux";
import { type ConsumerConfig, type JetStreamClient, type JetStreamManager, jetstream, jetstreamManager } from "@nats-io/jetstream";
import { type NatsConnection, connect } from "@nats-io/transport-node";
import { AuditEntry } from "@vfx-harness/contracts";
import { afterAll, beforeAll, describe, expect, test, vi } from "vitest";
import { printableNatsUrl } from "../../packages/cron-bridge/src/index.ts";
import {
  Agents,
  AuditLog,
  Handoffs,
  type RunningOrchestrator,
  durableNames,
  shotSessionId,
  startOrchestrator,
} from "../../packages/orchestrator/src/index.ts";
import { bytes, envelope } from "./envelopes.ts";

const url = process.env.NATS_URL ?? `nats://127.0.0.1:${process.env.NATS_PORT || "4222"}`;
const consumerDefaults: Partial<ConsumerConfig> = JSON.parse(
  readFileSync(new URL("../../infra/nats/consumer-defaults.json", import.meta.url), "utf8"),
);
const python = resolve(
  process.env.VFX_PYTHON ?? (process.platform === "win32" ? ".venv/Scripts/python.exe" : ".venv/bin/python"),
);

describe.skipIf(process.env.SKIP_NATS_TESTS === "1")("a handoff on a live bus", { timeout: 120_000 }, () => {
  const run = randomUUID().replaceAll("-", "").slice(0, 12);
  const target = { show: `TEST_${run}`, sequence: "sq010", shot: "sh010" };
  const sweep = `blender.handoff_test_${run}.sweep`;
  const published = `blender.handoff_test_${run}.published`;
  let nc: NatsConnection;
  let js: JetStreamClient;
  let jsm: JetStreamManager;
  let dir: string;
  let audit: AuditLog;
  let orchestrator: RunningOrchestrator;
  const ollama = fauxProvider({ provider: "ollama", models: [{ id: "primary-14b" }, { id: "fallback-32b" }] });
  const seen: Message[][] = [];

  /** A Blender agent that hands its exports to the USD agent on `topic`; both drive the mock worker. */
  const agentsHandingTo = (file: string, topic: string): Agents => {
    writeFileSync(
      join(dir, file),
      [
        'schema_version: "1.0"',
        'name: "usd_stage_layout"',
        'description: "Stage a published layout layer."',
        'target_agent: "usd_agent"',
        `topic: "${topic}"`,
        "parameters:",
        '  show: { type: "string", required: true }',
        '  sequence: { type: "string", required: true }',
        '  shot: { type: "string", required: true }',
        '  artifact_uri: { type: "string", required: true }',
        "instructions: |",
        "  Stage the layout layer {{artifact_uri}} for {{show}}/{{sequence}}/{{shot}}.",
        "validation_rules: []",
        "governance:",
        '  auth_scope: ["usd:stage_write"]',
        "  requires_approval: false",
        '  routing_policy: "allow_cloud_escalation"',
        "  content_flags: []",
        "",
      ].join("\n"),
    );
    const agent = (dcc: string) => ({
      dcc,
      primary_llm: { provider: "ollama", model: "primary-14b" },
      local_fallback_llm: { provider: "ollama", model: "fallback-32b" },
      escalation_llm: { provider: "ollama", model: "fallback-32b" },
      escalate_on: [],
      max_tokens_per_turn: 512,
      max_turns_per_event: 4,
      sidecar_cmd: [python, "-m", "vfx_mock_worker"],
    });
    return Agents.from({
      agents: {
        blender_agent: { ...agent("blender"), handoffs: [{ recipe: { path: file } }] },
        usd_agent: agent("usd"),
      },
    });
  };

  beforeAll(async () => {
    try {
      nc = await connect({ servers: url, timeout: 5000, reconnect: false });
    } catch (cause) {
      throw new Error(`NATS is not reachable at ${printableNatsUrl(url)}: run \`pnpm bus:up\` (or set SKIP_NATS_TESTS=1)`, { cause });
    }
    js = jetstream(nc);
    jsm = await jetstreamManager(nc);
    dir = mkdtempSync(join(tmpdir(), "vfx-handoff-"));
    const agents = agentsHandingTo("usd_stage_layout.yaml", published);
    const models = createModels();
    models.setProvider(ollama.provider);
    audit = new AuditLog({ dir: join(dir, "logs") });
    orchestrator = await startOrchestrator({
      target,
      agents,
      handoffs: Handoffs.load(agents, dir),
      models,
      nc,
      // Only what is published from here on: the dev bus's history is not this test's.
      consumerConfig: { ...consumerDefaults, deliver_policy: "new" },
      dataDir: join(dir, "sessions"),
      scratchRoot: join(dir, "scratch"),
      jailFlags: ["--allowed-root", join(dir, "shows")],
      audit,
      supervisor: { socketDir: dir, pingIntervalMs: 60_000 },
      ownerId: `test:${run}`,
      log: () => {},
    });
    const durables = durableNames(target);
    await vi.waitFor(
      async () => {
        await jsm.consumers.info("VFX_EVENTS", durables.events);
        await jsm.consumers.info("VFX_APPROVALS", durables.decisions);
      },
      { timeout: 15_000, interval: 100 },
    );
  }, 90_000);

  afterAll(async () => {
    await orchestrator?.stop();
    // Leave the dev bus as it was found.
    const durables = durableNames(target);
    await jsm?.consumers.delete("VFX_EVENTS", durables.events).catch(() => {});
    await jsm?.consumers.delete("VFX_APPROVALS", durables.decisions).catch(() => {});
    await jsm?.streams.purge("VFX_EVENTS", { filter: sweep }).catch(() => {});
    await jsm?.streams.purge("VFX_EVENTS", { filter: published }).catch(() => {});
    await nc?.close();
    if (dir) rmSync(dir, { recursive: true, force: true });
  }, 60_000);

  test("the Blender agent's export is published and run as the USD agent's event, in one trace", async () => {
    const layout = join(dir, "shows", "layout", "sh010_layout_v003.usd");
    const step = (answer: () => ReturnType<typeof fauxAssistantMessage>): FauxResponseStep => (context) => {
      seen.push([...context.messages]);
      return answer();
    };
    ollama.setResponses([
      // The Blender agent's sweep: export the layout, then say so.
      step(() =>
        fauxAssistantMessage(
          fauxToolCall("scene_mutate", {
            ops: [
              { op: "create_node", parent: "/obj", node_type: "null", name: "layout" },
              { op: "export", target: "/obj/layout", output_uri: layout, frame_range: [1001, 1120] },
            ],
          }),
          { stopReason: "toolUse" },
        ),
      ),
      step(() => fauxAssistantMessage(fauxText("layout v003 exported"))),
      // The USD agent's turn, for the event the host published.
      step(() => fauxAssistantMessage(fauxText("layout v003 staged"))),
    ]);
    const blender = shotSessionId("blender", target);
    const usd = shotSessionId("usd", target);
    const first = envelope({
      event_id: `evt_${run}_sweep`,
      trace_id: `trc_${run}`,
      topic: sweep,
      key: `sh010:layout:blender:${run}:sweep`,
      session: blender,
      target_agent: "blender_agent",
      shot: target,
      hop_count: 0,
      workfile: join(dir, "shows", "sh010_layout_v001.blend"),
    });
    await js.publish(sweep, bytes(first), { msgID: first.durability.idempotency_key });

    // The handoff's key names the finished event, hashed: found here by its form.
    let handoffKey = "";
    await vi.waitFor(
      async () => {
        const keys = Object.entries((await orchestrator.host.state(usd))?.processed_keys ?? {});
        const [key, entry] = keys.find(([name]) => /^sh010:usd_stage_layout:usd:[0-9a-f]{16}:handoff$/.test(name)) ?? [];
        expect(entry?.status).toBe("completed");
        handoffKey = key!;
      },
      { timeout: 60_000, interval: 200 },
    );
    expect((await orchestrator.host.state(blender))?.processed_keys[first.durability.idempotency_key]).toMatchObject({
      status: "completed",
      artifact_uri: layout,
    });
    // The USD agent was asked to stage the file the Blender agent wrote.
    const asked = JSON.stringify(seen[2]?.find((message) => message.role === "user"));
    expect(asked).toContain("Stage the layout layer ");
    expect(asked).toContain(`sh010_layout_v003.usd for ${target.show}/sq010/sh010.`);

    // One trace holds both events: the sweep, then the handoff the bus delivered, one hop on.
    const received = readFileSync(audit.path, "utf8")
      .trimEnd()
      .split("\n")
      .map((line) => AuditEntry.parse(JSON.parse(line)))
      .filter((line) => line.kind === "event_received" && line.trace_id === `trc_${run}`);
    expect(received.map((line) => line.session_id)).toEqual([blender, usd]);
    expect(received[1]?.idempotency_key).toBe(handoffKey);
    expect(received[1]?.data).toMatchObject({ topic: published, attempt: 1, delivery: 1 });
    // Nothing is left for the consumer to deliver, and nothing was dead-lettered.
    await vi.waitFor(async () => expect((await jsm.consumers.info("VFX_EVENTS", durableNames(target).events)).num_ack_pending).toBe(0), {
      timeout: 10_000,
      interval: 100,
    });
    expect(readFileSync(audit.path, "utf8")).not.toContain("dlq_routed");
  });

  test("a handoff on a topic VFX_EVENTS does not take stops the orchestrator at the start", async () => {
    const models = createModels();
    models.setProvider(ollama.provider);
    const start = (file: string, topic: string, name: string) => {
      const agents = agentsHandingTo(file, topic);
      return startOrchestrator({
        target: { ...target, shot: name },
        agents,
        handoffs: Handoffs.load(agents, dir),
        models,
        nc,
        consumerConfig: { ...consumerDefaults, deliver_policy: "new" },
        dataDir: join(dir, "sessions"),
        scratchRoot: join(dir, "scratch"),
        jailFlags: ["--allowed-root", join(dir, "shows")],
        supervisor: { socketDir: dir, pingIntervalMs: 60_000 },
        ownerId: `test:${run}:${name}`,
        log: () => {},
      });
    };
    // No stream takes it: it could never be published.
    await expect(start("nowhere.yaml", `nowhere.handoff_test_${run}.published`, "sh020")).rejects.toThrow(
      /the handoff usd_stage_layout of blender_agent publishes on nowhere\.handoff_test_[0-9a-f]+\.published, which no stream takes/,
    );
    // The approvals stream takes it: an agent's export is not a decision.
    await expect(start("decision.yaml", "workflow.approved", "sh030")).rejects.toThrow(/which VFX_APPROVALS takes, not VFX_EVENTS/);
  });
});
