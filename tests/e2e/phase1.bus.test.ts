// Phase 1's acceptance (spec section 9 and the Phase 1 handoff's list) on the assembled system:
// one shot's orchestrator per test, as `pnpm orchestrator` runs it, on a live JetStream, with the
// mock worker as every DCC and scripted models in place of Ollama and OpenRouter. The two tests
// that kill or signal an orchestrator run it as a process of its own (orchestrator_child.ts).
//
//   1. an orchestrator killed mid-turn recovers on restart without applying a mutation twice
//   2. a six-hop loop halts at hop 5 and is dead-lettered to VFX_DLQ
//   3. a killed sidecar is respawned and reloads its checkpoint; SIGTERM reaps every sidecar
//   4. the path jail, write-once publishes and path_map.json's logical URIs
//   5. `bjorn run --recipe` and `bjorn approve` drive a held call to its end
//   6. audit.jsonl holds the trace from end to end, and no secret
//   7. content_flags block the cloud model and strip the preview from a webhook
//
// Needs `pnpm bus:up`; SKIP_NATS_TESTS=1 skips it (see tests/contract/jetstream.test.ts).
import { type ChildProcess, spawn } from "node:child_process";
import { randomBytes, randomUUID } from "node:crypto";
import { existsSync, mkdirSync, mkdtempSync, readFileSync, readdirSync, rmSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { dirname, join, resolve } from "node:path";
import { createInterface } from "node:readline";
import { fileURLToPath, pathToFileURL } from "node:url";
import type { Model } from "@earendil-works/pi-ai";
import { createModels } from "@earendil-works/pi-ai/models";
import { type FauxResponseStep, fauxAssistantMessage, fauxProvider, fauxText, fauxToolCall } from "@earendil-works/pi-ai/providers/faux";
import { type ConsumerConfig, type JetStreamClient, type JetStreamManager, jetstream, jetstreamManager } from "@nats-io/jetstream";
import { type NatsConnection, connect } from "@nats-io/transport-node";
import { AuditEntry, type ControlTarget, type DccKind, EventEnvelope } from "@vfx-harness/contracts";
import { afterAll, beforeAll, describe, expect, test, vi } from "vitest";
import { type Io, bjorn } from "../../packages/cli/src/cli.ts";
import { readSession } from "../../packages/cli/src/sessions.ts";
import { printableNatsUrl } from "../../packages/cron-bridge/src/index.ts";
import { webhookMessage } from "../../packages/orchestrator/src/approvals.ts";
import {
  Agents,
  AuditLog,
  PathResolver,
  type RunningOrchestrator,
  currentPlatform,
  durableNames,
  isAlive,
  killTree,
  shotSessionId,
  startOrchestrator,
} from "../../packages/orchestrator/src/index.ts";
import { bytes, envelope, shotRecord, writeShotRecord } from "../orchestrator/envelopes.ts";
import type { ChildConfig, ChildStep } from "./orchestrator_child.ts";

const url = process.env.NATS_URL ?? `nats://127.0.0.1:${process.env.NATS_PORT || "4222"}`;
const consumerDefaults: Partial<ConsumerConfig> = JSON.parse(
  readFileSync(new URL("../../infra/nats/consumer-defaults.json", import.meta.url), "utf8"),
);
const python = resolve(
  process.env.VFX_PYTHON ?? (process.platform === "win32" ? ".venv/Scripts/python.exe" : ".venv/bin/python"),
);
const MOCK = [python, "-m", "vfx_mock_worker"];
const REPO = fileURLToPath(new URL("../../", import.meta.url));
const CHILD = fileURLToPath(new URL("./orchestrator_child.ts", import.meta.url));
const LOADER = fileURLToPath(new URL("../../tools/workspace-packages.mjs", import.meta.url));
const SLAPCOMP = new URL("../../recipes/nightly_slapcomp.yaml", import.meta.url);
/** Runs the mock worker after writing the token the supervisor gave it to the file named first. */
const TOKEN_TAP = [
  "import os, runpy, sys",
  "open(sys.argv[1], 'w').write(os.environ.get('VFX_SIDECAR_AUTH_TOKEN', ''))",
  "sys.argv = ['vfx_mock_worker', *sys.argv[2:]]",
  "runpy.run_module('vfx_mock_worker', run_name='__main__', alter_sys=True)",
].join("\n");

const agent = (dcc: DccKind, command: readonly string[] = MOCK) => ({
  dcc,
  primary_llm: { provider: "ollama", model: "primary-14b" },
  local_fallback_llm: { provider: "ollama", model: "fallback-32b" },
  escalation_llm: { provider: "openrouter", model: "cloud-model" },
  escalate_on: ["dcc_scene_error_twice"],
  max_tokens_per_turn: 512,
  max_turns_per_event: 8,
  sidecar_cmd: command,
});
const slash = (path: string) => path.replaceAll("\\", "/");
const decode = (data: Uint8Array) => new TextDecoder().decode(data);

describe.skipIf(process.env.SKIP_NATS_TESTS === "1")("Phase 1 acceptance on a live bus", { timeout: 240_000 }, () => {
  const run = randomUUID().replaceAll("-", "").slice(0, 10);
  const startedAt = new Date();
  // A provider key in the environment: it must reach no audit line, session or envelope.
  const secret = `sk-or-v1-e2e-${randomBytes(16).toString("hex")}`;
  let nc: NatsConnection;
  let js: JetStreamClient;
  let jsm: JetStreamManager;
  let dir: string;
  const ollama = fauxProvider({ provider: "ollama", models: [{ id: "primary-14b" }, { id: "fallback-32b" }] });
  const openrouter = fauxProvider({ provider: "openrouter", models: [{ id: "cloud-model" }] });
  /** `<provider>/<model>` of every model request, in order. */
  const asked: string[] = [];
  const targets: ControlTarget[] = [];
  const topics: string[] = [];
  const running: RunningOrchestrator[] = [];
  const children: ChildProcess[] = [];
  /** Sidecars a killed orchestrator left behind, as a real crash does: reaped at the end. */
  const orphans: number[] = [];

  /** A scripted model answer that also records which model was asked. */
  const answer =
    (make: () => ReturnType<typeof fauxAssistantMessage>): FauxResponseStep =>
    (_context, _options, _state, model: Model<string>) => {
      asked.push(`${model.provider}/${model.id}`);
      return make();
    };
  const mutate = (...ops: unknown[]) => answer(() => fauxAssistantMessage(fauxToolCall("scene_mutate", { ops: ops as never }), { stopReason: "toolUse" }));
  const inspect = (target: string) => answer(() => fauxAssistantMessage(fauxToolCall("scene_inspect", { target }), { stopReason: "toolUse" }));
  const say = (text: string) => answer(() => fauxAssistantMessage(fauxText(text)));
  const node = (name: string) => ({ op: "create_node", parent: "/obj", node_type: "null", name });
  const exportTo = (output: string, target = "/obj/fx1") => ({ op: "export", target, output_uri: output, frame_range: [1001, 1010] });

  const streams = () => {
    const out: string[] = [];
    const err: string[] = [];
    const io: Io = { out: (line) => out.push(line), err: (line) => err.push(line), env: { NATS_URL: url, BJORN_USER: "e2e" }, now: () => new Date() };
    return { io, out, err };
  };

  /** A shot of its own, with a path map whose roots are folders of the test's. */
  const shotFor = (label: string) => {
    const target = { show: `E2E_${run}_${label}`, sequence: "sq010", shot: "sh010" };
    targets.push(target);
    const root = join(dir, label);
    const resolver = new PathResolver({
      roots: { shows: { [currentPlatform()]: slash(join(root, "shows")) }, scratch: { [currentPlatform()]: slash(join(root, "scratch")) } },
    });
    mkdirSync(resolver.mount("shows"), { recursive: true });
    const topic = (dcc: string, name: string) => {
      const subject = `${dcc}.e2e_${run}_${label}.${name}`;
      topics.push(subject);
      return subject;
    };
    const logs = join(root, "logs");
    const lines = () =>
      existsSync(join(logs, "audit.jsonl"))
        ? readFileSync(join(logs, "audit.jsonl"), "utf8").trimEnd().split("\n").filter(Boolean).map((line) => AuditEntry.parse(JSON.parse(line)))
        : [];
    const workfile = (dcc: string, name: string) => resolver.toHost(`shows://${target.show}/sq010/sh010/${dcc}/${name}`);
    return { label, target, root, resolver, topic, logs, lines, workfile, sessions: join(root, "sessions"), session: (dcc: DccKind) => shotSessionId(dcc, target) };
  };
  type ShotDir = ReturnType<typeof shotFor>;

  const waitForDurables = (target: ControlTarget) =>
    vi.waitFor(
      async () => {
        const durables = durableNames(target);
        await jsm.consumers.info("VFX_EVENTS", durables.events);
        await jsm.consumers.info("VFX_APPROVALS", durables.decisions);
      },
      { timeout: 20_000, interval: 100 },
    );

  /** The shot's orchestrator in this process. */
  const startShot = async (shot: ShotDir, agents: Record<string, unknown>, consumer: Partial<ConsumerConfig> = {}) => {
    const models = createModels();
    models.setProvider(ollama.provider);
    models.setProvider(openrouter.provider);
    const orchestrator = await startOrchestrator({
      target: shot.target,
      agents: Agents.from({ agents }),
      models,
      nc,
      // Only what is published from here on: the dev bus's history is not this test's.
      consumerConfig: { ...consumerDefaults, deliver_policy: "new", ...consumer },
      dataDir: shot.sessions,
      scratchRoot: shot.resolver.mount("scratch"),
      jailFlags: shot.resolver.sidecarFlags(),
      audit: new AuditLog({ dir: shot.logs }),
      paths: shot.resolver,
      supervisor: { socketDir: shot.root, pingIntervalMs: 60_000, backoffBaseMs: 200 },
      ownerId: `e2e:${shot.label}`,
      log: () => {},
    });
    running.push(orchestrator);
    await waitForDurables(shot.target);
    return orchestrator;
  };

  /** The shot's orchestrator in a process of its own. */
  const startChild = (shot: ShotDir, agents: Record<string, unknown>, steps: ChildStep[], extra: Partial<ChildConfig> = {}) => {
    const config: ChildConfig = {
      natsUrl: url,
      target: shot.target,
      agents,
      // A redelivery after the kill comes in seconds, not ack_wait's two minutes.
      consumerConfig: { ...consumerDefaults, deliver_policy: "new", ack_wait: 10_000_000_000, max_deliver: 10 },
      dataDir: shot.sessions,
      scratchRoot: shot.resolver.mount("scratch"),
      socketDir: shot.root,
      logsDir: shot.logs,
      jailFlags: shot.resolver.sidecarFlags(),
      leaseTtlSec: 5,
      steps,
      ...extra,
    };
    const file = join(shot.root, `child-${children.length}.json`);
    writeFileSync(file, JSON.stringify(config));
    const child = spawn(process.execPath, ["--import", pathToFileURL(LOADER).href, CHILD, file], { cwd: REPO, stdio: ["pipe", "pipe", "pipe"], windowsHide: true });
    children.push(child);
    const said: Record<string, unknown>[] = [];
    const stderr: string[] = [];
    createInterface({ input: child.stdout! }).on("line", (line) => {
      try {
        said.push(JSON.parse(line) as Record<string, unknown>);
      } catch {
        stderr.push(line);
      }
    });
    createInterface({ input: child.stderr! }).on("line", (line) => stderr.push(line));
    const exited = new Promise<number | null>((done) => child.once("exit", (code) => done(code)));
    /** The first line holding `key` from index `from` on. */
    const line = async (key: string, from = 0, timeout = 60_000): Promise<Record<string, unknown>> => {
      let found: Record<string, unknown> | undefined;
      await vi.waitFor(
        () => {
          found = said.slice(from).find((entry) => key in entry);
          if (found === undefined) throw new Error(`no ${key} line yet; stderr: ${stderr.slice(-5).join(" | ")}`);
        },
        { timeout, interval: 100 },
      );
      return found!;
    };
    const ready = async () => (await line("ready")).ready as { id: string; sidecars: { dcc: DccKind; pids: number[]; socket: string | null }[] };
    const nodes = async () => {
      const from = said.length;
      child.stdin!.write("inspect\n");
      return (await line("nodes", from)).nodes as string[];
    };
    return { child, said, stderr, exited, line, ready, nodes };
  };

  const publish = async (topic: string, event: EventEnvelope) => {
    await js.publish(topic, bytes(event), { msgID: event.durability.idempotency_key });
  };
  const processed = async (sessions: string, session: string, key: string) => (await readSession(sessions, session))?.processed_keys[key]?.status;
  const nodesOf = async (orchestrator: RunningOrchestrator, dcc: DccKind) => {
    const result = await orchestrator.supervisor
      .client(orchestrator.supervisor.ownSession(dcc))
      .call("scene.inspect", { target: "/" }, { traceId: "trc_e2e_look", sessionId: "e2e", idempotencyKey: `look:${randomUUID()}`, timeoutMs: 10_000 });
    return result.items.map((item) => String(item.path)).sort();
  };
  /** The VFX_APPROVALS messages on `subject` since the test began that name this run. */
  const approvals = async (subject: string): Promise<{ seq: number; envelope: EventEnvelope }[]> => {
    const consumer = await js.consumers.get("VFX_APPROVALS", { filter_subjects: [subject], opt_start_time: startedAt.toISOString() });
    const found: { seq: number; envelope: EventEnvelope }[] = [];
    const info = await consumer.info(true);
    if (info.num_pending === 0) return found;
    const batch = await consumer.fetch({ max_messages: info.num_pending, expires: 5_000 });
    for await (const message of batch) {
      const text = decode(message.data);
      if (text.includes(run)) found.push({ seq: message.seq, envelope: EventEnvelope.parse(JSON.parse(text)) });
      if (message.info.pending === 0) break;
    }
    return found;
  };

  beforeAll(async () => {
    try {
      nc = await connect({ servers: url, timeout: 5000, reconnect: false });
    } catch (cause) {
      throw new Error(`NATS is not reachable at ${printableNatsUrl(url)}: run \`pnpm bus:up\` (or set SKIP_NATS_TESTS=1)`, { cause });
    }
    js = jetstream(nc);
    jsm = await jetstreamManager(nc);
    dir = mkdtempSync(join(tmpdir(), "vfx-e2e-"));
    process.env.OPENROUTER_API_KEY = secret;
  }, 30_000);

  afterAll(async () => {
    delete process.env.OPENROUTER_API_KEY;
    for (const orchestrator of running) await orchestrator.stop().catch(() => {});
    for (const child of children) if (child.exitCode === null && child.signalCode === null) child.kill("SIGKILL");
    for (const pid of orphans) if (isAlive(pid)) killTree(pid, "SIGKILL");
    // Leave the dev bus as it was found.
    for (const target of targets) {
      const durables = durableNames(target);
      await jsm?.consumers.delete("VFX_EVENTS", durables.events).catch(() => {});
      await jsm?.consumers.delete("VFX_APPROVALS", durables.decisions).catch(() => {});
    }
    for (const topic of topics) {
      await jsm?.streams.purge("VFX_EVENTS", { filter: topic }).catch(() => {});
      await jsm?.streams.purge("VFX_DLQ", { filter: `dlq.${topic}` }).catch(() => {});
    }
    for (const subject of ["workflow.approval_requested", "workflow.approved", "workflow.rejected"]) {
      for (const { seq } of await approvals(subject).catch(() => [])) await jsm.streams.deleteMessage("VFX_APPROVALS", seq).catch(() => {});
    }
    await nc?.close();
    if (dir) rmSync(dir, { recursive: true, force: true, maxRetries: 5, retryDelay: 200 });
  }, 120_000);

  test("1. an orchestrator killed mid-turn recovers on restart without applying the mutation twice", async () => {
    const shot = shotFor("crash");
    const usd = { usd_agent: agent("usd") };
    const first = startChild(shot, usd, [{ mutate: [node("fx1")] }, { hang: true }]);
    const crashed = await first.ready();
    await waitForDurables(shot.target);
    const topic = shot.topic("usd", "layout");
    const key = `sh010:layout:usd:${run}:crash`;
    const event = envelope({
      event_id: `evt_${run}_crash`,
      trace_id: `trc_${run}_crash`,
      topic,
      key,
      session: shot.session("usd"),
      shot: shot.target,
      workfile: shot.workfile("usd", "sh010_layout_v001.usda"),
    });
    await publish(topic, event);
    // fx1 is made, and the process dies while the model works out its next step.
    await first.line("hung");
    expect(shot.lines().filter((line) => line.method === "scene.mutate" && line.outcome === "ok")).toHaveLength(1);
    first.child.kill("SIGKILL");
    await first.exited;
    orphans.push(...crashed.sidecars.flatMap((sidecar) => sidecar.pids));

    // The next process takes the session over once its lease has run out; its sidecar opened the
    // workfile at its last verified checkpoint, from before fx1, so the model is told and redoes it.
    const second = startChild(shot, usd, [{ text: "staged fx1" }, { mutate: [node("fx1")] }, { text: "staged fx1 again" }]);
    const restarted = await second.ready();
    await vi.waitFor(async () => expect(await processed(shot.sessions, shot.session("usd"), key)).toBe("completed"), { timeout: 90_000, interval: 250 });
    expect((await second.nodes()).filter((path) => path.startsWith("/obj/fx"))).toEqual(["/obj/fx1"]);
    const state = await readSession(shot.sessions, shot.session("usd"));
    expect(state?.lease.owner_id).toBe(restarted.id);
    expect(state?.in_flight).toEqual([]);
    // One mutate per sidecar process, and the event acked once and never dead-lettered.
    expect(shot.lines().filter((line) => line.method === "scene.mutate" && line.outcome === "ok")).toHaveLength(2);
    expect(shot.lines().filter((line) => line.kind === "dlq_routed")).toEqual([]);
    await vi.waitFor(async () => expect((await jsm.consumers.info("VFX_EVENTS", durableNames(shot.target).events)).num_ack_pending).toBe(0), {
      timeout: 20_000,
      interval: 200,
    });
    // A replay of the event is a duplicate: received and acked, with no turn and no mutate.
    const received = () => shot.lines().filter((line) => line.kind === "event_received" && line.trace_id === `trc_${run}_crash`).length;
    const before = received();
    await js.publish(topic, bytes(event)); // no msgID: the bus's own dedup would drop it first
    await vi.waitFor(() => expect(received()).toBe(before + 1), { timeout: 20_000, interval: 200 });
    await vi.waitFor(async () => expect((await jsm.consumers.info("VFX_EVENTS", durableNames(shot.target).events)).num_ack_pending).toBe(0), {
      timeout: 20_000,
      interval: 200,
    });
    expect(shot.lines().filter((line) => line.method === "scene.mutate" && line.outcome === "ok")).toHaveLength(2);

    second.child.stdin!.write("stop\n");
    expect(await second.exited).toBe(0);
  });

  test("2. a six-hop loop halts at hop 5: hops 1 to 5 run, hop 6 goes to VFX_DLQ without a turn", async () => {
    const shot = shotFor("loop");
    const orchestrator = await startShot(shot, { usd_agent: agent("usd") });
    const topic = shot.topic("usd", "loop");
    const before = asked.length;
    ollama.setResponses(Array.from({ length: 5 }, (_, hop) => say(`hop ${hop + 1} handed on`)));
    for (let hop = 1; hop <= 6; hop++) {
      const key = `sh010:loop:usd:${run}:hop${hop}`;
      await publish(
        topic,
        envelope({ event_id: `evt_${run}_hop${hop}`, trace_id: `trc_${run}_loop`, topic, key, session: shot.session("usd"), shot: shot.target, hop_count: hop, workfile: shot.workfile("usd", "sh010_layout_v001.usda") }),
      );
      if (hop <= 5) {
        await vi.waitFor(async () => expect((await orchestrator.host.state(shot.session("usd")))?.processed_keys[key]?.status).toBe("completed"), {
          timeout: 30_000,
          interval: 100,
        });
      }
    }
    const dead = await vi.waitFor(
      async () => {
        const stored = await jsm.streams.getMessage("VFX_DLQ", { last_by_subj: `dlq.${topic}` });
        if (stored === null) throw new Error("nothing dead-lettered yet");
        return EventEnvelope.parse(JSON.parse(decode(stored.data)));
      },
      { timeout: 20_000, interval: 200 },
    );
    expect(dead.trace).toMatchObject({ trace_id: `trc_${run}_loop`, hop_count: 6, max_hops: 5 });
    expect(asked.length - before).toBe(5);
    const routed = shot.lines().filter((line) => line.kind === "dlq_routed");
    expect(routed).toMatchObject([{ trace_id: `trc_${run}_loop`, data: { reason: "max_hops_exceeded", hop_count: 6, max_hops: 5 } }]);
    expect((await orchestrator.host.state(shot.session("usd")))?.processed_keys[`sh010:loop:usd:${run}:hop6`]).toBeUndefined();
  });

  test("3. a killed sidecar is respawned, reopens its workfile and reloads its checkpoint; bjorn workers sees the new one", async () => {
    const shot = shotFor("respawn");
    const orchestrator = await startShot(shot, { usd_agent: agent("usd") });
    const topic = shot.topic("usd", "layout");
    const key = `sh010:layout:usd:${run}:respawn`;
    ollama.setResponses([mutate(node("fx1")), say("staged fx1")]);
    await publish(
      topic,
      envelope({ event_id: `evt_${run}_respawn`, topic, key, session: shot.session("usd"), shot: shot.target, workfile: shot.workfile("usd", "sh010_layout_v001.usda") }),
    );
    await vi.waitFor(async () => expect((await orchestrator.host.state(shot.session("usd")))?.processed_keys[key]?.status).toBe("completed"), {
      timeout: 30_000,
      interval: 100,
    });
    const checkpoint = (await orchestrator.host.state(shot.session("usd")))?.checkpoints.at(-1);
    expect(checkpoint?.verified).toBe(true);
    const sidecar = orchestrator.supervisor.get(shot.session("usd"))!;
    const pid = sidecar.workerPid!;

    killTree(pid, "SIGKILL");
    await vi.waitFor(() => expect([sidecar.status, sidecar.workerPid !== pid]).toEqual(["warm", true]), { timeout: 30_000, interval: 100 });
    expect(await nodesOf(orchestrator, "usd")).toContain("/obj/fx1");
    expect(shot.lines().filter((line) => line.kind === "sidecar_respawn")).toMatchObject([{ dcc: "usd", level: "warn", data: { attempt: 1 } }]);
    const rollback = shot.lines().filter((line) => line.kind === "checkpoint_rollback").at(-1);
    expect(rollback).toMatchObject({ checkpoint_ref: checkpoint?.checkpoint_id, data: { reason: "sidecar_respawn" } });

    const status = streams();
    expect(await bjorn(["workers", "status", "--target", `${shot.target.show}/sq010/sh010`], status.io)).toBe(0);
    expect(status.out).toEqual([expect.stringMatching(new RegExp(`usd [(][^)]+[)]: warm, pid ${sidecar.workerPid}, .*1 crash`))]);
  });

  test(`3. ${process.platform === "win32" ? "stop (Ctrl+C's path; Windows sends no SIGTERM)" : "SIGTERM"} to the orchestrator reaps every sidecar process and socket`, async () => {
    const shot = shotFor("sigterm");
    const child = startChild(shot, { usd_agent: agent("usd"), nuke_agent: agent("nuke") }, []);
    const ready = await child.ready();
    const pids = ready.sidecars.flatMap((sidecar) => sidecar.pids);
    expect(ready.sidecars.map((sidecar) => sidecar.dcc).sort()).toEqual(["nuke", "usd"]);
    expect(pids.length).toBeGreaterThanOrEqual(2);
    for (const pid of pids) expect(isAlive(pid)).toBe(true);
    if (process.platform === "win32") child.child.stdin!.write("stop\n");
    else child.child.kill("SIGTERM");
    expect(await child.exited).toBe(0);
    for (const pid of pids) await vi.waitFor(() => expect(isAlive(pid)).toBe(false), { timeout: 15_000, interval: 100 });
    for (const sidecar of ready.sidecars) if (sidecar.socket !== null) expect(existsSync(sidecar.socket)).toBe(false);
  });

  test("4. the path jail refuses a write outside allowed_roots, a published file is never overwritten, and path_map.json's URIs resolve", async () => {
    const shot = shotFor("jail");
    // The shot's record says that no content flag applies: without that word it stays off the cloud.
    writeShotRecord(shot.resolver.mount("shows"), shotRecord(shot.target), shot.target);
    const orchestrator = await startShot(shot, { usd_agent: agent("usd") });
    const topic = shot.topic("usd", "publish");
    // The model and the event name logical URIs; path_map.json makes them this host's paths.
    const uri = (version: string) => `shows://${shot.target.show}/sq010/sh010/publish/fx/sh010_fx_${version}.usd`;
    const published = (version: string) => shot.resolver.toHost(uri(version));
    // An earlier publish, on disk already.
    mkdirSync(dirname(published("v001")), { recursive: true });
    writeFileSync(published("v001"), "#usda 1.0\n");
    const outside = join(tmpdir(), `not-a-root-${run}`, "sh010_fx.usd");
    const before = asked.length;
    ollama.setResponses([mutate(node("fx1"), exportTo(outside)), mutate(node("fx1"), exportTo(uri("v001")))]);
    // Two scene errors: the agent escalates (dcc_scene_error_twice), and the cloud model goes on.
    openrouter.setResponses([
      mutate(node("fx1"), exportTo(uri("v002"))),
      mutate(exportTo(published("v002"))), // the same file, named by its host path
      mutate(node("fx2"), exportTo(`plates://${shot.target.show}/sh010_fx.usd`, "/obj/fx2")), // a root path_map.json lacks
      say("published v002; the rest were refused"),
    ]);
    const key = `sh010:publish:usd:${run}:jail`;
    await publish(
      topic,
      envelope({ event_id: `evt_${run}_jail`, topic, key, session: shot.session("usd"), shot: shot.target, workfile: `shows://${shot.target.show}/sq010/sh010/usd/sh010_layout_v001.usda` }),
    );
    await vi.waitFor(async () => expect((await orchestrator.host.state(shot.session("usd")))?.processed_keys[key]?.status).toBe("completed"), {
      timeout: 30_000,
      interval: 100,
    });
    const mutates = shot.lines().filter((line) => line.method === "scene.mutate");
    expect(mutates.map((line) => [line.error_code ?? null, line.data?.detail ?? null])).toEqual([
      [-32001, "PATH_OUTSIDE_SANDBOX"],
      [-32001, "PUBLISH_IMMUTABLE"],
      [null, null],
      [-32001, "PUBLISH_IMMUTABLE"],
      [-32001, "PATH_OUTSIDE_SANDBOX"],
    ]);
    expect(asked.slice(before)).toEqual([...Array(2).fill("ollama/primary-14b"), ...Array(4).fill("openrouter/cloud-model")]);
    // The session's workfile, opened as this host's path.
    expect(orchestrator.supervisor.get(shot.session("usd"))?.workfile).toBe(shot.workfile("usd", "sh010_layout_v001.usda"));
    // A refused batch changed nothing: only the one that went through made fx1.
    expect((await nodesOf(orchestrator, "usd")).filter((path) => path.startsWith("/obj/fx"))).toEqual(["/obj/fx1"]);
    expect(readFileSync(published("v001"), "utf8")).toBe("#usda 1.0\n");
    // path_map.json: a logical URI to this host and back, and the jail it hands the sidecars.
    const logical = `shows://${shot.target.show}/sq010/sh010/publish/fx/sh010_fx_v002.usd`;
    expect(shot.resolver.toLogical(published("v002"))).toBe(logical);
    expect(shot.resolver.toHost(logical)).toBe(published("v002"));
    expect(shot.resolver.toLogical(outside)).toBeNull();
    expect(shot.resolver.sidecarFlags()).toEqual([
      "--allowed-root",
      shot.resolver.mount("shows"),
      "--allowed-root",
      shot.resolver.mount("scratch"),
      "--publish-prefix",
      "*/publish/*",
    ]);
  });

  test("5 and 6. bjorn run --recipe is held for approval, bjorn approve resumes it, and the audit log has the whole trace and no secret", async () => {
    const shot = shotFor("approve");
    const tokenFile = join(shot.root, "nuke-token.txt");
    const orchestrator = await startShot(shot, { nuke_agent: agent("nuke", [python, "-c", TOKEN_TAP, tokenFile]) });
    const session = shot.session("nuke");
    // The comp's workfile comes with the event that brings the plates; the recipe names none.
    const plates = shot.topic("nuke", "plates");
    ollama.setResponses([say("plates noted")]);
    const platesKey = `sh010:comp:nuke:${run}:plates`;
    await publish(
      plates,
      envelope({
        event_id: `evt_${run}_plates`,
        topic: plates,
        key: platesKey,
        session,
        target_agent: "nuke_agent",
        shot: shot.target,
        workfile: shot.workfile("nuke", "sh010_comp_v001.nk"),
      }),
    );
    await vi.waitFor(async () => expect((await orchestrator.host.state(session))?.processed_keys[platesKey]?.status).toBe("completed"), {
      timeout: 30_000,
      interval: 100,
    });

    const slapcomp = `shows://${shot.target.show}/sq010/sh010/publish/comp/sh010_slapcomp_v001.exr`;
    ollama.setResponses([
      mutate(node("slapcomp"), exportTo(slapcomp, "/obj/slapcomp")),
      say("the slapcomp waits for approval"),
      say("the slapcomp is published"),
    ]);
    const recipe = join(shot.root, "slapcomp.yaml");
    const topic = shot.topic("schedule", "slapcomp");
    writeFileSync(recipe, readFileSync(SLAPCOMP, "utf8").replace('topic: "schedule.nuke.dailies_slapcomp"', `topic: "${topic}"`));
    const ran = streams();
    const params = ["--param", `show=${shot.target.show}`, "--param", "sequence=sq010", "--param", "shot=sh010", "--param", "frame_range=1001-1010"];
    expect(await bjorn(["run", "--recipe", recipe, ...params], ran.io)).toBe(0);
    const trace = /bjorn approve (trc_[A-Za-z0-9_]+)/.exec(ran.out.join("\n"))?.[1];
    expect(trace).toBeDefined();

    // The export is held: asked for on VFX_APPROVALS, and `bjorn approve` lists it.
    const listed = await vi.waitFor(
      async () => {
        const list = streams();
        expect(await bjorn(["approve"], list.io)).toBe(0);
        const line = list.out.find((entry) => entry.includes(trace!));
        if (line === undefined) throw new Error("not asked yet");
        return line;
      },
      { timeout: 30_000, interval: 250 },
    );
    expect(listed).toContain(`nuke_agent on ${shot.target.show}/sq010/sh010: export /obj/slapcomp to ${slapcomp} (1001-1010)`);
    expect((await nodesOf(orchestrator, "nuke")).includes("/obj/slapcomp")).toBe(false);
    expect((await orchestrator.host.state(session))?.in_flight).toMatchObject([{ kind: "export", status: "awaiting_approval", trace_id: trace }]);

    const approved = streams();
    expect(await bjorn(["approve", trace!, "--reason", "e2e"], approved.io)).toBe(0);
    await vi.waitFor(
      () => expect(shot.lines().some((line) => line.kind === "approval_decision" && line.data?.decision === "approved")).toBe(true),
      { timeout: 30_000, interval: 100 },
    );
    await vi.waitFor(async () => expect((await orchestrator.host.state(session))?.in_flight).toEqual([]), { timeout: 30_000, interval: 100 });
    expect(await nodesOf(orchestrator, "nuke")).toContain("/obj/slapcomp");
    // The export is done before the decision's event is: its turn and its checkpoint come after.
    const finished = async () => Object.entries((await orchestrator.host.state(session))?.processed_keys ?? {}).filter(([key, entry]) => key.endsWith(":approved") && entry.status === "completed");
    await vi.waitFor(async () => expect(await finished()).toHaveLength(1), { timeout: 30_000, interval: 100 });

    // 6. The trace from the recipe's event to the approved export's checkpoint.
    const traced = shot.lines().filter((line) => line.trace_id === trace);
    const story = traced.map((line) => (line.kind === "rpc_call" ? `${line.method}${line.outcome === "ok" ? "" : ":error"}` : `${line.kind}${line.data?.decision ? `:${String(line.data.decision)}` : ""}`));
    // The recipe's event asks and runs nothing; the decision's event runs the held export, says
    // it ran, and ends on the event's checkpoint.
    const requested = story.indexOf("approval_decision:requested");
    expect(story.slice(0, requested + 1)).toEqual(["event_received", "approval_decision:requested"]);
    const decided = story.slice(requested + 1);
    expect(decided[0]).toBe("event_received");
    expect(decided.filter((step) => step === "scene.mutate")).toHaveLength(1);
    expect(decided.indexOf("approval_decision:approved")).toBeGreaterThan(decided.indexOf("scene.mutate"));
    expect(decided.at(-1)).toBe("scene.checkpoint");
    expect(story.some((step) => step.endsWith(":error"))).toBe(false);
    expect(traced.find((line) => line.kind === "approval_decision" && line.data?.decision === "approved")?.data).toMatchObject({ decision_by: "cli:e2e", ran: true });
    expect(traced.every((line) => line.session_id === session)).toBe(true);

    // No secret anywhere: the provider key in the environment, nor the token the sidecar was given.
    const token = readFileSync(tokenFile, "utf8");
    const secrets = [secret, ...(token === "" ? [] : [token])];
    if (process.platform === "win32") expect(token.length).toBeGreaterThan(20); // TCP needs one
    const places = [
      ["audit.jsonl", readFileSync(join(shot.logs, "audit.jsonl"), "utf8")],
      ...readdirSync(shot.sessions).map((name) => [name, readFileSync(join(shot.sessions, name)).toString("latin1")]),
      ...(await approvals("workflow.approval_requested")).map(({ envelope }) => ["approval request", JSON.stringify(envelope)]),
      ...(await approvals("workflow.approved")).map(({ envelope }) => ["decision", JSON.stringify(envelope)]),
    ];
    for (const [where, text] of places) for (const value of secrets) expect(text!.includes(value), `a secret in ${where}`).toBe(false);
  });

  test("ADR-027: a second session of the shot gets a sidecar of its own at its first event, and bjorn workers lists both", async () => {
    const shot = shotFor("sessions");
    const orchestrator = await startShot(shot, { usd_agent: agent("usd") });
    const topic = shot.topic("usd", "sessions");
    const alt = `pi_sess_usd_${run}_lookdev`;
    expect(orchestrator.supervisor.sidecars().map((sidecar) => sidecar.sessionId)).toEqual([shot.session("usd")]);
    // Each session's turn makes a node of its own name: whichever asks first, the scenes differ.
    const made: string[] = [];
    const makeOne = answer(() => {
      made.push(`fx${made.length + 1}`);
      return fauxAssistantMessage(fauxToolCall("scene_mutate", { ops: [node(made.at(-1)!)] as never }), { stopReason: "toolUse" });
    });
    ollama.setResponses([makeOne, say("staged"), makeOne, say("staged")]);
    const keys = { own: `sh010:layout:usd:${run}:own`, alt: `sh010:layout:usd:${run}:alt` };
    const workfile = shot.workfile("usd", "sh010_layout_v001.usda");
    await publish(topic, envelope({ event_id: `evt_${run}_own`, trace_id: `trc_${run}_own`, topic, key: keys.own, session: shot.session("usd"), shot: shot.target, workfile }));
    await vi.waitFor(async () => expect((await orchestrator.host.state(shot.session("usd")))?.processed_keys[keys.own]?.status).toBe("completed"), {
      timeout: 30_000,
      interval: 100,
    });
    await publish(topic, envelope({ event_id: `evt_${run}_alt`, trace_id: `trc_${run}_alt`, topic, key: keys.alt, session: alt, shot: shot.target, workfile }));
    await vi.waitFor(async () => expect((await orchestrator.host.state(alt))?.processed_keys[keys.alt]?.status).toBe("completed"), {
      timeout: 60_000,
      interval: 100,
    });
    // One workfile named by both, and each has its own copy of it: fx1 in one, fx2 in the other.
    const paths = async (sessionId: string) =>
      (await orchestrator.supervisor.client(sessionId).call("scene.inspect", { target: "/" }, { traceId: "trc_e2e_look", sessionId, idempotencyKey: `look:${randomUUID()}`, timeoutMs: 10_000 }))
        .items.map((item) => String(item.path)).filter((path) => path.startsWith("/obj/fx"));
    expect(await paths(shot.session("usd"))).toEqual(["/obj/fx1"]);
    expect(await paths(alt)).toEqual(["/obj/fx2"]);
    const status = streams();
    expect(await bjorn(["workers", "status", "--target", `${shot.target.show}/sq010/sh010`], status.io)).toBe(0);
    expect(status.out.map((line) => /usd \(([^)]+)\): warm/.exec(line)?.[1])).toEqual([shot.session("usd"), alt]);
    expect(new Set(status.out.map((line) => /pid ([0-9]+)/.exec(line)?.[1])).size).toBe(2);
  });

  test("ADR-028: an event still failing on the bus's last delivery is dead-lettered as max_deliveries_exceeded, not dropped", async () => {
    const shot = shotFor("deliveries");
    const orchestrator = await startShot(shot, { usd_agent: agent("usd") }, { max_deliver: 2 });
    const topic = shot.topic("usd", "deliveries");
    const key = `sh010:layout:usd:${run}:refused`;
    const before = asked.length;
    // A workfile outside the jail: scene.open refuses it, each try, before any model is asked.
    const outside = join(tmpdir(), `vfx-e2e-outside-${run}`, "x.usda");
    await publish(
      topic,
      envelope({ event_id: `evt_${run}_refused`, trace_id: `trc_${run}_refused`, topic, key, session: shot.session("usd"), shot: shot.target, workfile: outside, max_attempts: 5, backoff_ms: 300 }),
    );
    const dead = await vi.waitFor(
      async () => {
        const stored = await jsm.streams.getMessage("VFX_DLQ", { last_by_subj: `dlq.${topic}` });
        if (stored === null) throw new Error("nothing dead-lettered yet");
        return EventEnvelope.parse(JSON.parse(decode(stored.data)));
      },
      { timeout: 30_000, interval: 200 },
    );
    expect(dead.durability.idempotency_key).toBe(key);
    // Two of its five tries were made: the bus would deliver it no more, so it was not left to drop.
    const routed = shot.lines().filter((line) => line.kind === "dlq_routed");
    expect(routed).toMatchObject([{ data: { reason: "max_deliveries_exceeded", deliveries: 2, outcome: "retry", attempt: 2 } }]);
    const tries = shot.lines().filter((line) => line.kind === "event_received" && line.idempotency_key === key);
    expect(tries.map((line) => line.data?.delivery)).toContain(2);
    await vi.waitFor(async () => expect((await orchestrator.host.state(shot.session("usd")))?.processed_keys[key]?.status).toBe("failed"), {
      timeout: 10_000,
      interval: 100,
    });
    expect(asked.length).toBe(before);
  });

  test("7. a flagged shot never reaches the cloud model: blocked, logged, run on local_fallback_llm, and its webhook has no preview", async () => {
    const shot = shotFor("flags");
    // One flag is the event's, the other is in the shot's record alone (6.14).
    writeShotRecord(shot.resolver.mount("shows"), shotRecord({ ...shot.target, content_flags: ["gore"] }), shot.target);
    const orchestrator = await startShot(shot, { usd_agent: agent("usd") });
    const topic = shot.topic("usd", "lookdev");
    const trace = `trc_${run}_flags`;
    const before = asked.length;
    const cloudBefore = openrouter.state.callCount;
    ollama.setResponses([
      inspect("/obj/missing"),
      inspect("/obj/missing"),
      // Two scene errors: the agent escalates, and the flags send it to the local fallback, which
      // renders a preview (not gated) and asks to export (gated).
      mutate(node("fx1"), { op: "cook_or_render", target: "/obj/fx1", preview: true }),
      mutate(exportTo(shot.resolver.toHost(`shows://${shot.target.show}/sq010/sh010/publish/fx/sh010_fx_v003.usd`))),
      say("the export waits for review"),
    ]);
    openrouter.setResponses([say("the cloud model must never answer")]);
    const key = `sh010:lookdev:usd:${run}:flags`;
    await publish(
      topic,
      envelope({
        event_id: `evt_${run}_flags`,
        trace_id: trace,
        topic,
        key,
        session: shot.session("usd"),
        shot: shot.target,
        workfile: shot.workfile("usd", "sh010_layout_v001.usda"),
        content_flags: ["nudity"],
        requires_approval: true,
      }),
    );
    await vi.waitFor(async () => expect((await orchestrator.host.state(shot.session("usd")))?.processed_keys[key]?.status).toBe("completed"), {
      timeout: 30_000,
      interval: 100,
    });
    expect(asked.slice(before)).toEqual(["ollama/primary-14b", "ollama/primary-14b", "ollama/fallback-32b", "ollama/fallback-32b", "ollama/fallback-32b"]);
    expect(openrouter.state.callCount).toBe(cloudBefore);
    const blocked = shot.lines().filter((line) => line.kind === "cloud_escalation_blocked");
    expect(blocked).toHaveLength(1);
    expect(blocked[0]).toMatchObject({ level: "warn", trace_id: trace, data: { requested: "openrouter/cloud-model", routed_to: "ollama/fallback-32b", content_flags: ["nudity", "gore"] } });
    expect(shot.lines().some((line) => line.kind === "llm_escalation")).toBe(false);

    // The approval request carries the flags and the preview; a webhook made from it drops the preview.
    const request = await vi.waitFor(
      async () => {
        const found = (await approvals("workflow.approval_requested")).find(({ envelope }) => envelope.trace.trace_id === trace);
        if (found === undefined) throw new Error("not asked yet");
        return found.envelope;
      },
      { timeout: 20_000, interval: 250 },
    );
    // The request names the preview this event rendered, as a logical URI under the scratch root
    // (the mock answers where its preview would be, and writes no file there).
    expect(request.payload).toMatchObject({ content_flags: ["nudity", "gore"] });
    const payload = request.payload as Parameters<typeof webhookMessage>[1];
    const preview = payload.preview_uri;
    expect(preview).toMatch(/^scratch:\/\/.+\/previews\/fx1_[0-9]{4}\.mov$/);
    expect(request.governance).toMatchObject({ content_flags: ["nudity", "gore"] });
    const webhook = webhookMessage(request.topic, payload, request.governance.routing_policy);
    expect(webhook).not.toHaveProperty("preview_uri");
    expect(JSON.stringify(webhook)).not.toContain("/previews/");
    // The same request for an open shot keeps it.
    expect(webhookMessage(request.topic, { ...payload, content_flags: [] }, "allow_cloud_escalation")).toHaveProperty("preview_uri", preview);
    expect(webhook.text).toContain("Content-restricted shot (nudity, gore): review locally");

    // Rejected, so nothing is left open on the bus.
    const rejected = streams();
    expect(await bjorn(["reject", trace, "--reason", "e2e cleanup"], rejected.io)).toBe(0);
    await vi.waitFor(async () => expect((await orchestrator.host.state(shot.session("usd")))?.in_flight).toEqual([]), { timeout: 30_000, interval: 100 });
  });
});
