// Phase 2's acceptance criterion (spec section 9), on the assembled system with the two real
// workers: a scheduled Blender sweep exports a `.usd` layout layer, the bus routes its handoff
// to the USD agent, which stages it and validates; and when the layer carries a broken asset
// path the validation fails and the stage is rolled back cleanly.
//
// Real: the cron bridge's tick, JetStream, the orchestrator, Blender (the `blender-worker`) and
// OpenUSD (the `usd-worker`), the shipped recipes and the agents' workfile templates (ADR-033).
// Scripted: the two models, so the run is the same every time. Each follows its recipe: the
// Blender agent validates its scene by the sweep's rules before it exports, and the export
// itself refuses a layer that names a missing file, so the broken asset path is injected after
// the publish, by taking a texture's file away.
//
// Needs `pnpm bus:up` and VFX_BLENDER naming a Blender whose worker dependencies are installed
// (packages/sidecars/blender-worker/install_deps.py); skipped without either.
import { execFileSync } from "node:child_process";
import { randomUUID } from "node:crypto";
import { copyFileSync, existsSync, mkdirSync, mkdtempSync, readFileSync, rmSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { dirname, join, resolve } from "node:path";
import type { Message } from "@earendil-works/pi-ai";
import { createModels } from "@earendil-works/pi-ai/models";
import { type FauxResponseStep, fauxAssistantMessage, fauxProvider, fauxText, fauxToolCall } from "@earendil-works/pi-ai/providers/faux";
import { type ConsumerConfig, type JetStreamClient, type JetStreamManager, jetstream, jetstreamManager } from "@nats-io/jetstream";
import { type NatsConnection, connect } from "@nats-io/transport-node";
import { AuditEntry, type EventEnvelope, PiDccAppState } from "@vfx-harness/contracts";
import { afterAll, beforeAll, describe, expect, test, vi } from "vitest";
import { CronBridge, compileSchedules, jetStreamPublisher, printableNatsUrl } from "../../packages/cron-bridge/src/index.ts";
import {
  Agents,
  AuditLog,
  Handoffs,
  PathResolver,
  type RunningOrchestrator,
  currentPlatform,
  durableNames,
  shotSessionId,
  startOrchestrator,
} from "../../packages/orchestrator/src/index.ts";

const url = process.env.NATS_URL ?? `nats://127.0.0.1:${process.env.NATS_PORT || "4222"}`;
const consumerDefaults: Partial<ConsumerConfig> = JSON.parse(
  readFileSync(new URL("../../infra/nats/consumer-defaults.json", import.meta.url), "utf8"),
);
const python = resolve(
  process.env.VFX_PYTHON ?? (process.platform === "win32" ? ".venv/Scripts/python.exe" : ".venv/bin/python"),
);
const BLENDER = process.env.VFX_BLENDER;
const slash = (path: string) => path.replaceAll("\\", "/");
const HOUR_MS = 3_600_000;

describe.skipIf(process.env.SKIP_NATS_TESTS === "1" || !BLENDER)("Phase 2 acceptance on a live bus, in Blender and OpenUSD", { timeout: 240_000 }, () => {
  const run = randomUUID().replaceAll("-", "").slice(0, 12);
  const target = { show: `ACC_${run}`, sequence: "sq010", shot: "sh010" };
  // The shipped recipes on topics of this run's own, so the dev bus is left as it was found.
  const sweepTopic = `schedule.blender.layout_sweep_${run}`;
  const publishedTopic = `blender.layout_${run}.published`;
  const blender = shotSessionId("blender", target);
  const usd = shotSessionId("usd", target);
  const shotUri = `shows://${target.show}/sq010/sh010`;
  const publish = (version: string) => `${shotUri}/publish/layout/${version}/sh010_layout.usda`;
  /** Where the USD agent publishes the shot's stage once a layout is staged in it and valid. */
  const publishedStage = (version: string) => `${shotUri}/publish/usd/${version}/sh010.usda`;
  /** A logical URI as the sidecars are sent it and report it. */
  const hostPath = (uri: string) => slash(resolver.toHost(uri));
  const STAGE = '#usda 1.0\n(\n    defaultPrim = "World"\n    metersPerUnit = 1\n    upAxis = "Z"\n)\n\ndef Xform "World"\n{\n}\n';

  let nc: NatsConnection;
  let js: JetStreamClient;
  let jsm: JetStreamManager;
  let dir: string;
  let resolver: PathResolver;
  let audit: AuditLog;
  let orchestrator: RunningOrchestrator;
  let bridge: CronBridge;
  let stage: string;
  /** The file of the texture the `dressing` collection's material reads. */
  let banner: string;
  /** The bridge's clock: the top of an hour, moved on by the tests. */
  let clock = Date.UTC(2026, 11, 10, 1, 0, 30);
  const fired: EventEnvelope[] = [];
  const ollama = fauxProvider({ provider: "ollama", models: [{ id: "primary-14b" }, { id: "fallback-32b" }] });
  const seen: Message[][] = [];

  const step = (answer: () => ReturnType<typeof fauxAssistantMessage>): FauxResponseStep => (context) => {
    seen.push([...context.messages]);
    return answer();
  };
  const call = (name: string, args: Parameters<typeof fauxToolCall>[1]) =>
    step(() => fauxAssistantMessage(fauxToolCall(name, args), { stopReason: "toolUse" }));
  const say = (text: string) => step(() => fauxAssistantMessage(fauxText(text)));
  /** The sweep recipe's own rules, which the Blender agent checks before it exports. */
  const SWEEP_RULES = ["camera", "unapplied_transforms", "missing_textures"];
  const blenderValidations = (fire: EventEnvelope) =>
    lines()
      .filter((line) => line.kind === "rpc_call" && line.session_id === blender && line.trace_id === fire.trace.trace_id && line.method === "scene.validate")
      .map((line) => line.outcome);
  const lines = () =>
    readFileSync(audit.path, "utf8")
      .trimEnd()
      .split("\n")
      .map((line) => AuditEntry.parse(JSON.parse(line)));
  /** The USD session's handoff keys that are processed, in the order they were. */
  const handoffs = async () =>
    Object.entries((await orchestrator.host.state(usd))?.processed_keys ?? {}).filter(([key]) =>
      /^sh010:usd_stage_layout:usd:[0-9a-f]{16}:handoff$/.test(key),
    );
  /** The prim paths of the USD agent's stage, as its worker has it now. */
  const prims = async () => {
    const result = await orchestrator.supervisor
      .client(usd)
      .call("scene.inspect", { target: "/", depth: 4, limit: 200 }, { traceId: `trc_${run}_look`, sessionId: usd, idempotencyKey: `look:${randomUUID()}`, timeoutMs: 20_000 });
    return result.items.map((item) => String(item.path)).sort();
  };
  /** One tick of the cron bridge at the clock's hour: the scheduled sweep, published. */
  const sweep = async (): Promise<EventEnvelope> => {
    const before = fired.length;
    const tick = await bridge.tick();
    expect(tick).toMatchObject({ published: 1, failed: false });
    return fired[before]!;
  };

  beforeAll(async () => {
    try {
      nc = await connect({ servers: url, timeout: 5000, reconnect: false });
    } catch (cause) {
      throw new Error(`NATS is not reachable at ${printableNatsUrl(url)}: run \`pnpm bus:up\` (or set SKIP_NATS_TESTS=1)`, { cause });
    }
    js = jetstream(nc);
    jsm = await jetstreamManager(nc);
    dir = mkdtempSync(join(tmpdir(), "vfx-phase2-"));
    resolver = new PathResolver({
      roots: { shows: { [currentPlatform()]: slash(join(dir, "shows")) }, scratch: { [currentPlatform()]: slash(join(dir, "scratch")) } },
    });

    // The shot on disk, where the agents' workfile templates say it is: Blender's layout scene
    // (a camera and two collections, each with a texture on disk) and the shot's USD stage.
    const layoutDir = dirname(resolver.toHost(`${shotUri}/layout/sh010_layout.blend`));
    stage = resolver.toHost(`${shotUri}/usd/sh010.usda`);
    mkdirSync(layoutDir, { recursive: true });
    mkdirSync(dirname(stage), { recursive: true });
    writeFileSync(stage, STAGE);
    const built = execFileSync(
      BLENDER!,
      ["--background", "--factory-startup", "--python", resolve("tests/contract/blender_scene.py"), "--", layoutDir, "layout"],
      { encoding: "utf8", timeout: 120_000, windowsHide: true },
    );
    expect(built).toContain("BLENDER_SCENE_WRITTEN");
    banner = join(layoutDir, "tex", "banner.png");
    expect(existsSync(banner)).toBe(true);

    // The shipped recipes, on this run's topics.
    const shipped = (name: string, topic: string) => {
      const text = readFileSync(resolve("recipes", name), "utf8");
      const moved = text.replace(/^topic: ".*"$/m, `topic: "${topic}"`);
      expect(moved).not.toBe(text);
      writeFileSync(join(dir, name), moved);
    };
    shipped("blender_layout_sweep.yaml", sweepTopic);
    shipped("usd_stage_layout.yaml", publishedTopic);

    const agent = (dcc: string, command: string[], workfile: string) => ({
      dcc,
      primary_llm: { provider: "ollama", model: "primary-14b" },
      local_fallback_llm: { provider: "ollama", model: "fallback-32b" },
      escalation_llm: { provider: "ollama", model: "fallback-32b" },
      escalate_on: [],
      max_tokens_per_turn: 512,
      max_turns_per_event: 6,
      sidecar_cmd: command,
      workfile,
    });
    // The workfile templates are the shipped agents.json's own.
    const shippedAgents = JSON.parse(readFileSync(resolve("packages/orchestrator/config/agents.json"), "utf8")) as {
      agents: Record<string, { workfile?: string }>;
    };
    const agents = Agents.from({
      agents: {
        blender_agent: {
          ...agent(
            "blender",
            [BLENDER!, "--background", "--factory-startup", "--python", resolve("packages/sidecars/blender-worker/worker.py"), "--"],
            shippedAgents.agents.blender_agent!.workfile!,
          ),
          handoffs: [{ recipe: { path: "usd_stage_layout.yaml" } }],
        },
        usd_agent: agent("usd", [python, "-m", "vfx_usd_worker"], shippedAgents.agents.usd_agent!.workfile!),
      },
    });

    // The shipped schedule's shape: hourly here, so two sweeps are two hours of the bridge's clock.
    const schedules = compileSchedules(
      {
        schedules: [
          {
            id: `layout_sweep_${run}`,
            cron: "0 * * * *",
            timezone: "UTC",
            overlap_policy: "skip",
            topic: sweepTopic,
            target_agent: "blender_agent",
            session_template: "pi_sess_blender_{{show}}_{{sequence}}_{{shot}}",
            idempotency_template: "{{shot}}:{{schedule_id}}:{{fire_iso_hour}}",
            auth_scope: ["blender:read", "usd:export"],
            requires_approval: false,
            targets: [target],
            recipe: { path: "blender_layout_sweep.yaml" },
          },
        ],
      },
      "schedules.json",
      dir,
    );
    bridge = new CronBridge({
      schedules,
      publisher: jetStreamPublisher(js),
      lookbackMs: 60_000, // the hour's own fire, not the hours before it
      now: () => clock,
      onPublished: (_fire, envelope) => void fired.push(envelope),
    });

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
      scratchRoot: resolver.mount("scratch"),
      jailFlags: resolver.sidecarFlags(),
      paths: resolver,
      audit,
      supervisor: { socketDir: dir, pingIntervalMs: 60_000 },
      ownerId: `acceptance:${run}`,
      log: () => {},
    });
    // Both real workers came up with the orchestrator.
    expect([...orchestrator.started].sort()).toEqual(["blender", "usd"]);
    const durables = durableNames(target);
    await vi.waitFor(
      async () => {
        await jsm.consumers.info("VFX_EVENTS", durables.events);
        await jsm.consumers.info("VFX_APPROVALS", durables.decisions);
      },
      { timeout: 15_000, interval: 100 },
    );
  }, 180_000);

  afterAll(async () => {
    await orchestrator?.stop();
    const durables = durableNames(target);
    await jsm?.consumers.delete("VFX_EVENTS", durables.events).catch(() => {});
    await jsm?.consumers.delete("VFX_APPROVALS", durables.decisions).catch(() => {});
    await jsm?.streams.purge("VFX_EVENTS", { filter: sweepTopic }).catch(() => {});
    await jsm?.streams.purge("VFX_EVENTS", { filter: publishedTopic }).catch(() => {});
    await nc?.close();
    if (dir) rmSync(dir, { recursive: true, force: true, maxRetries: 5, retryDelay: 200 });
  }, 90_000);

  test("a scheduled Blender sweep exports a USD layout layer, the bus hands it to the USD agent, which stages and validates it", async () => {
    ollama.setResponses([
      // The Blender agent, in the layout scene its workfile template names: check it by the
      // recipe's rules, then publish the layout.
      call("scene_validate", { rules: SWEEP_RULES }),
      call("scene_mutate", { ops: [{ op: "export", target: "collections/layout", output_uri: publish("v001") }] }),
      say("layout v001 published"),
      // The USD agent, for the event the host published: stage the layer, validate the stage.
      call("scene_mutate", { ops: [{ op: "add_sublayer", layer_uri: publish("v001"), position: "strongest" }] }),
      call("scene_validate", { rules: ["composition_arcs", "asset_paths"] }),
      // Valid: the stage is published, so there is one file to open the shot from.
      call("scene_mutate", { ops: [{ op: "export", target: "/", output_uri: publishedStage("v001") }] }),
      say("layout v001 staged and valid, stage v001 published"),
    ]);
    const fire = await sweep();
    expect(fire).toMatchObject({ topic: sweepTopic, governance: { initiator: `schedule:layout_sweep_${run}` } });
    expect(fire.pipeline).not.toHaveProperty("workfile"); // a schedule names none: the agent's own is opened
    expect(fire.payload).toMatchObject({ recipe: "blender_layout_sweep", validation_rules: SWEEP_RULES });

    await vi.waitFor(async () => expect((await handoffs()).map(([, entry]) => entry.status)).toEqual(["completed"]), { timeout: 120_000, interval: 250 });

    // Blender: its own workfile of the shot, opened from the template, the scene valid by the
    // recipe's rules, and the layer on disk.
    expect(blenderValidations(fire)).toEqual(["ok"]);
    const blenderState = (await orchestrator.host.state(blender))!;
    expect(blenderState.pipeline_target.workfile).toBe(`${shotUri}/layout/sh010_layout.blend`);
    // The state records the file as the sidecar reported it, a host path; the handoff names it logically.
    expect(blenderState.processed_keys[fire.durability.idempotency_key]).toMatchObject({ status: "completed", artifact_uri: hostPath(publish("v001")) });
    expect(blenderState.dcc_context).toMatchObject({ kind: "blender", active_scene: "Scene", export_collections: ["dressing", "layout"] });
    const layer = readFileSync(resolver.toHost(publish("v001")), "utf8");
    expect(layer).toContain('def Xform "crate"');
    expect(layer).not.toContain("banner");
    expect(layer).toMatch(/asset inputs:file = @[^@]*planks\.png@/);

    // The USD agent was told which file, by the shipped recipe's words, as a logical URI.
    const asked = JSON.stringify(seen.find((messages) => JSON.stringify(messages).includes("was published as")));
    expect(asked).toContain(`The layout of ${target.show}/sq010/sh010 was published as ${publish("v001")}.`);
    // It staged it in the shot's stage (its own template's file) and the stage validated.
    const usdState = (await orchestrator.host.state(usd))!;
    expect(usdState.pipeline_target.workfile).toBe(`${shotUri}/usd/sh010.usda`);
    expect(usdState.dcc_context).toMatchObject({ kind: "usd", sublayer_stack: [hostPath(publish("v001"))] });
    // The agent was shown the stage's sublayers without asking: none in its first request, the
    // layer once it had staged it. (`scene.inspect` of a prim path does not list them, and in a
    // live run an agent spent half its turns looking.)
    const pinned = (messages: Message[]) =>
      messages.flatMap((message) => Object.values((message as { sections?: Record<string, string> }).sections ?? {})).join("\n");
    const requests = seen.filter((messages) => JSON.stringify(messages).includes("was published as"));
    const shown = `"sublayer_stack":[${JSON.stringify(hostPath(publish("v001")))}]`;
    expect(pinned(requests[0]!)).toContain("Scene, as the usd worker last reported it");
    expect(pinned(requests[0]!)).toContain('"sublayer_stack":[]');
    expect(pinned(requests[0]!)).not.toContain(shown);
    expect(pinned(requests.at(-1)!)).toContain(shown);
    expect(PiDccAppState.safeParse(usdState).success).toBe(true);
    expect(await prims()).toContain("/root/crate");
    const usdCalls = lines().filter((line) => line.kind === "rpc_call" && line.session_id === usd);
    expect(usdCalls.filter((line) => line.method === "scene.validate").map((line) => line.outcome)).toEqual(["ok"]);

    // One trace: the schedule's sweep, then the handoff the bus delivered, one hop on.
    const received = lines().filter((line) => line.kind === "event_received" && line.trace_id === fire.trace.trace_id);
    expect(received.map((line) => line.session_id)).toEqual([blender, usd]);
    expect(received[1]?.data).toMatchObject({ topic: publishedTopic, attempt: 1, delivery: 1 });
    // The stage's own file is never written: staging lives in the worker's edit layer.
    expect(readFileSync(stage, "utf8")).toBe(STAGE);
    // What an artist opens: the published stage, which names the layout layer as its sublayer
    // by a path relative to itself, and composes to the layout's prims.
    const published = resolver.toHost(publishedStage("v001"));
    expect((await handoffs())[0]![1]).toMatchObject({ status: "completed", artifact_uri: hostPath(publishedStage("v001")) });
    const sublayer = /subLayers = \[\s*@([^@]+)@/.exec(readFileSync(published, "utf8"))?.[1];
    expect(sublayer).toBe("../../layout/v001/sh010_layout.usda");
    expect(resolve(dirname(published), sublayer!)).toBe(resolve(resolver.toHost(publish("v001"))));
  });

  test("a layer with a broken asset path fails the USD agent's validation, and the stage is rolled back cleanly", async () => {
    // The next hour's sweep publishes the other collection. The scene passes Blender's own
    // check and its export, and then the injected fault: the texture's file is gone before
    // the USD agent looks. So v002 carries a broken asset path into the handoff.
    clock += HOUR_MS;
    ollama.setResponses([
      call("scene_validate", { rules: SWEEP_RULES }),
      call("scene_mutate", { ops: [{ op: "export", target: "collections/dressing", output_uri: publish("v002") }] }),
      (context) => {
        seen.push([...context.messages]);
        rmSync(banner, { force: true }); // a step may be asked again
        return fauxAssistantMessage(fauxText("layout v002 published"));
      },
      // In v001's place, as the recipe says of a newer version of a layout that is staged
      // (ADR-038): beside v001 what v002 dropped would still show, and under it v002's
      // opinions would be hidden from the validation.
      call("scene_mutate", { ops: [{ op: "replace_sublayer", layer_uri: publish("v001"), with_layer_uri: publish("v002") }] }),
      call("scene_validate", { rules: ["composition_arcs", "asset_paths"] }),
      // Validation failed: back to the checkpoint the mutation made, as the recipe says.
      async (context) => {
        seen.push([...context.messages]);
        const before = (await orchestrator.host.state(usd))!.checkpoints.at(-1)!.checkpoint_id;
        return fauxAssistantMessage(fauxToolCall("scene_checkpoint", { action: "rollback", checkpoint_ref: before }), { stopReason: "toolUse" });
      },
      say("layout v002 failed validation: rolled back"),
    ]);
    const staged = await prims();
    const fire = await sweep();
    await vi.waitFor(async () => expect((await handoffs()).map(([, entry]) => entry.status)).toEqual(["completed", "completed"]), {
      timeout: 120_000,
      interval: 250,
    });

    // Blender's check and its export passed while the file was there, and it did publish
    // v002, with the path of a file that is not there any more.
    expect(blenderValidations(fire)).toEqual(["ok"]);
    expect((await orchestrator.host.state(blender))!.processed_keys[fire.durability.idempotency_key]).toMatchObject({
      status: "completed",
      artifact_uri: hostPath(publish("v002")),
    });
    const broken = /asset inputs:file = @([^@]*banner\.png)@/.exec(readFileSync(resolver.toHost(publish("v002")), "utf8"));
    expect(broken).not.toBeNull();
    expect(slash(broken![1]!)).toBe(slash(banner));
    expect(existsSync(banner)).toBe(false);

    // The USD agent's validation failed on that path (-32002), and it rolled back.
    const calls = lines().filter((line) => line.kind === "rpc_call" && line.session_id === usd && line.trace_id === fire.trace.trace_id);
    const validate = calls.find((line) => line.method === "scene.validate");
    expect(validate).toMatchObject({ outcome: "error", error_code: -32002 });
    const told = JSON.stringify(seen.at(-2)?.at(-1));
    expect(told).toContain("asset_paths");
    expect(told).toContain("banner.png");
    const after = calls.slice(calls.indexOf(validate!) + 1).filter((line) => line.method === "scene.checkpoint");
    expect(after[0]).toMatchObject({ outcome: "ok" });

    // Cleanly: the stage is what it was before v002, v001 back in its place, in the worker
    // and in the session's state.
    expect(await prims()).toEqual(staged);
    expect(staged).toContain("/root/crate");
    expect(staged).not.toContain("/root/banner");
    const usdState = (await orchestrator.host.state(usd))!;
    expect(usdState.dcc_context).toMatchObject({ kind: "usd", sublayer_stack: [hostPath(publish("v001"))] });
    expect(readFileSync(stage, "utf8")).toBe(STAGE);
    // The published layer stays: a publish is never taken back, only not staged.
    expect(existsSync(resolver.toHost(publish("v002")))).toBe(true);
    // And no stage is published with a layer that failed in it.
    expect(existsSync(resolver.toHost(publishedStage("v002")))).toBe(false);

    // Nothing is left for the consumer to deliver, and nothing was dead-lettered.
    await vi.waitFor(async () => expect((await jsm.consumers.info("VFX_EVENTS", durableNames(target).events)).num_ack_pending).toBe(0), {
      timeout: 10_000,
      interval: 100,
    });
    expect(readFileSync(audit.path, "utf8")).not.toContain("dlq_routed");
  });

  test("an artist saves the layout scene while the harness runs: the next sweep publishes what they saved (ADR-037)", async () => {
    // The artist, in a Blender of their own: the missing texture is put back, a tower is added
    // to the layout, and the scene is saved over the file the Blender agent's worker has open.
    const tex = dirname(banner);
    copyFileSync(join(tex, "planks.png"), banner);
    const saved = execFileSync(
      BLENDER!,
      ["--background", "--factory-startup", "--python", resolve("tests/contract/blender_scene.py"), "--", dirname(tex), "layout_saved"],
      { encoding: "utf8", timeout: 120_000, windowsHide: true },
    );
    expect(saved).toContain("BLENDER_SCENE_WRITTEN");
    const opens = (session: string) => lines().filter((line) => line.session_id === session && line.method === "scene.open").length;
    const [blenderOpens, usdOpens] = [opens(blender), opens(usd)];
    const before = seen.length;

    clock += HOUR_MS;
    ollama.setResponses([
      call("scene_validate", { rules: SWEEP_RULES }),
      call("scene_mutate", { ops: [{ op: "export", target: "collections/layout", output_uri: publish("v003") }] }),
      say("layout v003 published"),
      call("scene_mutate", { ops: [{ op: "replace_sublayer", layer_uri: publish("v001"), with_layer_uri: publish("v003") }] }),
      call("scene_validate", { rules: ["composition_arcs", "asset_paths"] }),
      call("scene_mutate", { ops: [{ op: "export", target: "/", output_uri: publishedStage("v002") }] }),
      say("layout v003 staged and valid, stage v002 published"),
    ]);
    const fire = await sweep();
    await vi.waitFor(async () => expect((await handoffs()).map(([, entry]) => entry.status)).toEqual(["completed", "completed", "completed"]), {
      timeout: 120_000,
      interval: 250,
    });

    // The Blender agent's worker had the scene open since the first sweep. It was opened again
    // for this one, and the agent was told why, in its prompt and in the pinned block.
    expect(opens(blender)).toBe(blenderOpens + 1);
    expect(blenderValidations(fire)).toEqual(["ok"]);
    const first = JSON.stringify(seen[before]);
    expect(first.split("saved by someone else since this session last opened it").length - 1).toBe(2);
    // What was published is what the artist saved: v001 has no tower, v003 has.
    expect(readFileSync(resolver.toHost(publish("v001")), "utf8")).not.toContain("tower");
    const layer = readFileSync(resolver.toHost(publish("v003")), "utf8");
    expect(layer).toContain('def Xform "tower"');
    expect(layer).toContain('def Xform "crate"');

    // The shot's stage was not saved by anyone: the USD agent's worker goes on in the stage it
    // has, and is told nothing. The new layer took v001's place in it (ADR-038).
    expect(opens(usd)).toBe(usdOpens);
    expect(JSON.stringify(seen.at(-1))).not.toContain("saved by someone else since this session last opened it");
    expect((await orchestrator.host.state(usd))!.dcc_context).toMatchObject({
      kind: "usd",
      sublayer_stack: [hostPath(publish("v003"))],
    });
    expect(await prims()).toContain("/root/tower");
    // The stage an artist opens is the next free version: v002's layout failed, so none was published as v002 then.
    const stageFile = readFileSync(resolver.toHost(publishedStage("v002")), "utf8");
    expect(stageFile).toContain("../../layout/v003/sh010_layout.usda");
    expect(stageFile).not.toContain("layout/v001"); // one version of the layout, the newest
    expect(readFileSync(audit.path, "utf8")).not.toContain("dlq_routed");
  });
});
