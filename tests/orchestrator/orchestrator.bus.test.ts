// One shot's orchestrator on a live JetStream (spec 5.10, ADR-026): it runs its shot's events and
// acks another shot's unrun and unrecorded, as it does a tool's decision (ADR-046), and `harness
// workers` reaches it over core NATS request/reply: status, ping and restart, with silence for a
// shot it does not serve.
//
// Needs `pnpm bus:up`; SKIP_NATS_TESTS=1 skips it (see tests/contract/jetstream.test.ts).
import { randomUUID } from "node:crypto";
import { mkdtempSync, readFileSync, rmSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { join, resolve } from "node:path";
import { createModels } from "@earendil-works/pi-ai/models";
import { fauxAssistantMessage, fauxProvider, fauxText } from "@earendil-works/pi-ai/providers/faux";
import { type ConsumerConfig, type JetStreamClient, type JetStreamManager, jetstream, jetstreamManager } from "@nats-io/jetstream";
import { type NatsConnection, NoRespondersError, connect } from "@nats-io/transport-node";
import { afterAll, beforeAll, describe, expect, test, vi } from "vitest";
import { type Io, harness } from "../../packages/cli/src/cli.ts";
import { listSessionIds } from "../../packages/cli/src/sessions.ts";
import { askWorkers, workersRequest } from "../../packages/cli/src/workers.ts";
import { printableNatsUrl } from "../../packages/cron-bridge/src/index.ts";
import { Agents, AuditLog, type RunningOrchestrator, durableNames, shotSessionId, startOrchestrator } from "../../packages/orchestrator/src/index.ts";
import { approvalMessages, bytes, envelope } from "./envelopes.ts";

const url = process.env.NATS_URL ?? `nats://127.0.0.1:${process.env.NATS_PORT || "4222"}`;
const consumerDefaults: Partial<ConsumerConfig> = JSON.parse(
  readFileSync(new URL("../../infra/nats/consumer-defaults.json", import.meta.url), "utf8"),
);
const python = resolve(
  process.env.VFX_PYTHON ?? (process.platform === "win32" ? ".venv/Scripts/python.exe" : ".venv/bin/python"),
);

describe.skipIf(process.env.SKIP_NATS_TESTS === "1")("one shot's orchestrator on a live bus", { timeout: 120_000 }, () => {
  const run = randomUUID().replaceAll("-", "").slice(0, 12);
  const target = { show: `TEST_${run}`, sequence: "sq010", shot: "sh010" };
  const shot = `${target.show}/${target.sequence}/${target.shot}`;
  const topic = `usd.orchestrator_test_${run}.published`;
  let nc: NatsConnection;
  let js: JetStreamClient;
  let jsm: JetStreamManager;
  let dir: string;
  let orchestrator: RunningOrchestrator;
  /** The approval ids of the tools' requests published here, deleted afterwards (the stream is shared). */
  const toolIds = new Set<string>();
  const ollama = fauxProvider({ provider: "ollama", models: [{ id: "primary-14b" }, { id: "fallback-32b" }] });

  const streams = () => {
    const out: string[] = [];
    const err: string[] = [];
    const io: Io = { out: (line) => out.push(line), err: (line) => err.push(line), env: { NATS_URL: url, HARNESS_USER: "tester" }, now: () => new Date() };
    return { io, out, err };
  };

  beforeAll(async () => {
    try {
      nc = await connect({ servers: url, timeout: 5000, reconnect: false });
    } catch (cause) {
      throw new Error(`NATS is not reachable at ${printableNatsUrl(url)}: run \`pnpm bus:up\` (or set SKIP_NATS_TESTS=1)`, { cause });
    }
    js = jetstream(nc);
    jsm = await jetstreamManager(nc);
    dir = mkdtempSync(join(tmpdir(), "vfx-orchestrator-"));
    const agents = Agents.from({
      agents: {
        usd_agent: {
          dcc: "usd",
          primary_llm: { provider: "ollama", model: "primary-14b" },
          local_fallback_llm: { provider: "ollama", model: "fallback-32b" },
          escalation_llm: { provider: "ollama", model: "fallback-32b" },
          escalate_on: [],
          max_tokens_per_turn: 512,
          max_turns_per_event: 4,
          sidecar_cmd: [python, "-m", "vfx_mock_worker"],
        },
      },
    });
    const models = createModels();
    models.setProvider(ollama.provider);
    orchestrator = await startOrchestrator({
      target,
      agents,
      models,
      nc,
      // Only what is published from here on: the dev bus's history is not this test's.
      consumerConfig: { ...consumerDefaults, deliver_policy: "new" },
      dataDir: join(dir, "sessions"),
      scratchRoot: join(dir, "scratch"),
      jailFlags: ["--allowed-root", join(dir, "shows")],
      audit: new AuditLog({ dir: join(dir, "logs") }),
      supervisor: { socketDir: dir, pingIntervalMs: 60_000 },
      ownerId: `test:${run}`,
      log: () => {},
    });
    // The consumers exist before anything is published (they deliver only what is new).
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
    await jsm?.streams.purge("VFX_EVENTS", { filter: topic }).catch(() => {});
    if (jsm !== undefined) {
      for (const seq of await approvalMessages(js, jsm, (id) => toolIds.has(id))) await jsm.streams.deleteMessage("VFX_APPROVALS", seq).catch(() => {});
    }
    await nc?.close();
    if (dir) rmSync(dir, { recursive: true, force: true });
  }, 60_000);

  test("its own shot's event runs; another shot's is acked without a session", async () => {
    ollama.setResponses([fauxAssistantMessage(fauxText("nothing to change"))]);
    const own = envelope({
      event_id: `evt_${run}_own`,
      topic,
      key: `sh010:layout:usd:${run}:own`,
      session: `pi_sess_usd_${target.show}_sq010_sh010`,
      shot: target,
      workfile: join(dir, "shows", "sh010_layout_v001.usda"),
    });
    const other = envelope({
      event_id: `evt_${run}_other`,
      topic,
      key: `sh010:layout:usd:${run}:other`,
      session: `pi_sess_usd_${target.show}_sq020_sh010`,
      shot: { ...target, sequence: "sq020" },
    });
    await js.publish(topic, bytes(other), { msgID: other.durability.idempotency_key });
    await js.publish(topic, bytes(own), { msgID: own.durability.idempotency_key });

    await vi.waitFor(
      async () => {
        const state = await orchestrator.host.state(own.durability.session_id);
        expect(state?.processed_keys[own.durability.idempotency_key]?.status).toBe("completed");
      },
      { timeout: 30_000, interval: 200 },
    );
    // Both were acked: nothing is left for the consumer to deliver.
    await vi.waitFor(async () => expect((await jsm.consumers.info("VFX_EVENTS", durableNames(target).events)).num_ack_pending).toBe(0), {
      timeout: 10_000,
      interval: 100,
    });
    expect(listSessionIds(join(dir, "sessions"))).toEqual([own.durability.session_id]);
  });

  test("a tool's decision for its shot is acked without a turn, and never dead-lettered (ADR-046)", async () => {
    const record = join(dir, "shot.json");
    writeFileSync(record, JSON.stringify({ content_flags: [] }));
    const cliLogs = join(dir, "cli_logs");
    const ask = streams();
    const asking = ["approval", "request", "--target", shot, "--tool", `orch_test_${run}`, "--subject", "track_v001", "--summary", "track v001"];
    expect(await harness([...asking, "--shot-record", record, "--logs", cliLogs, "--json"], ask.io)).toBe(0);
    const { approval_id: id, trace_id: trace } = JSON.parse(ask.out[0]!) as { approval_id: string; trace_id: string };
    toolIds.add(id);
    const sessions = listSessionIds(join(dir, "sessions"));
    const delivered = (await jsm.consumers.info("VFX_APPROVALS", durableNames(target).decisions)).delivered.consumer_seq;
    expect(await harness(["approve", trace, "--logs", cliLogs], streams().io)).toBe(0);
    // Handled once the decisions consumer delivered it and nothing waits: delivered, and answered.
    await vi.waitFor(
      async () => {
        const info = await jsm.consumers.info("VFX_APPROVALS", durableNames(target).decisions);
        expect(info.delivered.consumer_seq).toBeGreaterThan(delivered);
        expect([info.num_pending, info.num_ack_pending]).toEqual([0, 0]);
      },
      { timeout: 15_000, interval: 100 },
    );
    // No turn, no session, nothing recorded or dead-lettered: the orchestrator wrote no line of it.
    const lines = readFileSync(join(dir, "logs", "audit.jsonl"), "utf8").split("\n").filter(Boolean).map((text) => JSON.parse(text) as { kind: string; idempotency_key?: string; trace_id?: string });
    expect(lines.filter((line) => line.trace_id === trace || line.idempotency_key === `${id}:approved`)).toEqual([]);
    expect(listSessionIds(join(dir, "sessions"))).toEqual(sessions);
    // The tool reads its decision off the stream all the same.
    expect(await harness(["approval", "wait", id], streams().io)).toBe(0);
  });

  test("harness workers status, ping and restart reach it; a shot it does not serve gets silence", async () => {
    const status = streams();
    expect(await harness(["workers", "status", "--target", shot], status.io)).toBe(0);
    expect(status.err).toEqual([]);
    const own = shotSessionId("usd", target);
    expect(status.out).toEqual([expect.stringMatching(new RegExp(`^${shot} \\(test:${run}\\) usd \\(${own}\\): warm, pid [0-9]+, last ping `))]);
    const pid = /pid ([0-9]+)/.exec(status.out[0]!)![1];

    const pinged = streams();
    expect(await harness(["workers", "ping", "--target", shot], pinged.io)).toBe(0);
    // Without a target every orchestrator answers: this one among them. The exit code is then
    // every answerer's, another test file's orchestrator with a sidecar down included (the e2e
    // tests kill theirs while this runs), so it is not judged here.
    const everyone = streams();
    await harness(["workers", "ping"], everyone.io);
    expect(everyone.out.filter((line) => line.startsWith(`${shot} `))).toEqual([expect.stringMatching(/usd \(pi_sess_usd_[^)]+\): warm, .*, ping ok in [0-9]+ ms$/)]);

    const restart = streams();
    expect(await harness(["workers", "restart", "usd", "--target", shot], restart.io)).toBe(0);
    expect(restart.out).toEqual([expect.stringMatching(new RegExp(`^${shot} \\(test:${run}\\) usd \\(${own}\\): warm, pid [0-9]+`))]);
    expect(restart.out[0]).not.toContain(`pid ${pid},`);

    // A second session of the DCC has a sidecar of its own (ADR-027): a restart must say which.
    const alt = "pi_sess_usd_lookdev_alt";
    await orchestrator.supervisor.start({ dcc: "usd", command: [python, "-m", "vfx_mock_worker"], sessionId: alt });
    const both = streams();
    expect(await harness(["workers", "status", "usd", "--target", shot], both.io)).toBe(0);
    expect(both.out.map((line) => /usd \(([^)]+)\)/.exec(line)?.[1])).toEqual([own, alt]);
    const pids = both.out.map((line) => /pid ([0-9]+)/.exec(line)![1]);
    const unnamed = streams();
    expect(await harness(["workers", "restart", "usd", "--target", shot], unnamed.io)).toBe(2);
    expect(unnamed.out).toHaveLength(2); // the two it could mean
    expect(unnamed.err).toEqual([`harness: ${shot} has several usd sidecars: name one with --session <id>`]);
    const named = streams();
    expect(await harness(["workers", "restart", "usd", "--target", shot, "--session", alt], named.io)).toBe(0);
    expect(named.out).toEqual([expect.stringMatching(new RegExp(`usd \\(${alt}\\): warm, pid [0-9]+`))]);
    expect(named.out[0]).not.toContain(`pid ${pids[1]},`);
    // The other session's was left alone, and --session narrows status and ping too.
    const one = streams();
    expect(await harness(["workers", "ping", "--target", shot, "--session", own], one.io)).toBe(0);
    expect(one.out).toEqual([expect.stringMatching(new RegExp(`usd \\(${own}\\): warm, pid ${pids[0]}, .*ping ok`))]);
    const nobody = streams();
    expect(await harness(["workers", "status", "--target", shot, "--session", "pi_sess_usd_nobody"], nobody.io)).toBe(1);
    expect(nobody.out).toEqual([`${shot} (test:${run}): INVALID_PARAMS NO_SUCH_WORKER`]);

    const missing = streams();
    expect(await harness(["workers", "status", "nuke", "--target", shot], missing.io)).toBe(1);
    expect(missing.out).toEqual([`${shot} (test:${run}): INVALID_PARAMS NO_SUCH_WORKER`]);

    const elsewhere = streams();
    expect(await harness(["workers", "status", "--target", `${target.show}/sq010/sh999`], elsewhere.io)).toBe(1);
    expect(elsewhere.out).toEqual([]);
    expect(elsewhere.err).toEqual([`harness: no orchestrator serves ${target.show}/sq010/sh999`]);

    // A restart for a shot no orchestrator serves is refused after the quick status, not after
    // the two minutes a restart may take.
    const started = Date.now();
    const unserved = streams();
    expect(await harness(["workers", "restart", "usd", "--target", `${target.show}/sq010/sh999`], unserved.io)).toBe(1);
    expect(unserved.err).toEqual([`harness: no orchestrator serves ${target.show}/sq010/sh999`]);
    expect(Date.now() - started).toBeLessThan(10_000);
  });

  test("with nothing listening on the subject, the request fails at once with NoRespondersError", async () => {
    const request = workersRequest("status", "tester");
    await expect(askWorkers(nc, request, { maxMs: 5_000, stallMs: 300 }, `harness.control.test_${run}`)).rejects.toBeInstanceOf(NoRespondersError);
  });
});
