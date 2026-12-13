// Phase 3's acceptance criterion (spec section 9, 6.12) on the assembled system: an event gives
// the ComfyUI agent a layer of a multilayer render and the shot's workflow; the agent patches
// the prompt, runs it (progress streams), validates the output (resolution, float EXR, the
// colour record of the boundary, not blank), publishes it with its snapshot, frees the GPU,
// and the host hands `comfyui.plate.ready` on; a solid black frame fails validation with
// -32002 before anything is published or handed on.
//
// Real: `harness run`'s envelope, JetStream, the orchestrator, the `comfyui-worker` with its
// colour boundary and the show's OCIO config, the shipped recipes, the shipped workflow
// template and the agent's workfile template. Stand-ins: ComfyUI is the fake of the worker's
// own tests (no GPU in CI), the Nuke agent (Phase 4) is the mock worker, and the models are
// scripted, so the run is the same every time.
//
// Needs `pnpm bus:up`; skipped with SKIP_NATS_TESTS=1.
import { execFileSync } from "node:child_process";
import { randomUUID } from "node:crypto";
import { copyFileSync, existsSync, mkdirSync, mkdtempSync, readFileSync, readdirSync, rmSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { dirname, join, resolve } from "node:path";
import type { Message } from "@earendil-works/pi-ai";
import { createModels } from "@earendil-works/pi-ai/models";
import { type FauxResponseStep, fauxAssistantMessage, fauxProvider, fauxText, fauxToolCall } from "@earendil-works/pi-ai/providers/faux";
import { type ConsumerConfig, type JetStreamClient, type JetStreamManager, jetstream, jetstreamManager } from "@nats-io/jetstream";
import { type NatsConnection, connect } from "@nats-io/transport-node";
import { AuditEntry, EventEnvelope } from "@vfx-harness/contracts";
import { afterAll, beforeAll, describe, expect, test, vi } from "vitest";
import { recipeEnvelope } from "../../packages/cli/src/run.ts";
import { loadRecipe, printableNatsUrl, resolveParameters } from "../../packages/cron-bridge/src/index.ts";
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
const FAKE_COMFYUI = resolve("tests/contract/comfyui/fake_comfyui.py");
const slash = (path: string) => path.replaceAll("\\", "/");
/** The model the fake ComfyUI has; the shipped template names the show's own. */
const FAKE_MODEL = "model_a.safetensors";
const PLATE_SIZE = [64, 48] as const;
const SCENE_LINEAR = "Linear Rec.709 (sRGB)";
const PROMPT = "a misty forest clearing at dawn";
const RULES = ["output_resolution", "output_float", "not_blank", "colour_metadata"];

describe.skipIf(process.env.SKIP_NATS_TESTS === "1")("Phase 3 acceptance on a live bus, through the ComfyUI worker", { timeout: 240_000 }, () => {
  const run = randomUUID().replaceAll("-", "").slice(0, 12);
  const target = { show: `ACC_${run}`, sequence: "sq010", shot: "sh010" };
  // The shipped recipes on topics of this run's own, so the dev bus is left as it was found.
  const generateTopic = `schedule.comfyui.plate_generate_${run}`;
  const readyTopic = `comfyui.plate_${run}.ready`;
  const comfy = shotSessionId("comfyui", target);
  const nuke = shotSessionId("nuke", target);
  const shotUri = `shows://${target.show}/sq010/sh010`;
  const renderUri = `${shotUri}/render/lighting/v001/sh010_lighting_v001.1001.exr`;
  const publish = (version: string) => `${shotUri}/publish/plates/comfyui/${version}/sh010_plate.exr`;
  const hostPath = (uri: string) => slash(resolver.toHost(uri));

  let nc: NatsConnection;
  let js: JetStreamClient;
  let jsm: JetStreamManager;
  let dir: string;
  let resolver: PathResolver;
  let audit: AuditLog;
  let orchestrator: RunningOrchestrator;
  let config: string;
  const ollama = fauxProvider({ provider: "ollama", models: [{ id: "primary-14b" }, { id: "fallback-32b" }] });
  const seen: Message[][] = [];

  const step = (answer: () => ReturnType<typeof fauxAssistantMessage>): FauxResponseStep => (context) => {
    seen.push([...context.messages]);
    return answer();
  };
  const call = (name: string, args: Parameters<typeof fauxToolCall>[1]) =>
    step(() => fauxAssistantMessage(fauxToolCall(name, args), { stopReason: "toolUse" }));
  const say = (text: string) => step(() => fauxAssistantMessage(fauxText(text)));
  const lines = () =>
    readFileSync(audit.path, "utf8")
      .trimEnd()
      .split("\n")
      .map((line) => AuditEntry.parse(JSON.parse(line)));
  /** The audit log's errors, to say why an event did not complete. */
  const failures = () =>
    lines()
      .filter((line) => line.outcome === "error" || line.level === "error")
      .map((line) => `${line.kind} ${line.method ?? ""} ${JSON.stringify(line.data)}`)
      .join("\n") + comfyLogs() + `\n--- worker stderr\n${orchestrator.supervisor.get(comfy)?.stderrTail.join("\n") ?? "(no sidecar)"}`;
  /** ComfyUI's own logs, the worker's record of why it would not start. */
  const comfyLogs = () => {
    try {
      return readdirSync(join(dir, "scratch"), { recursive: true, encoding: "utf8" })
        .filter((name) => name.endsWith("comfyui.log"))
        .map((name) => `\n--- ${name}\n${readFileSync(join(dir, "scratch", name), "utf8").slice(-3000)}`)
        .join("");
    } catch (error) {
      return `\n(ComfyUI's logs could not be read: ${(error as Error).message})`;
    }
  };
  const comfyCalls = (traceId: string, method: string) =>
    lines().filter((line) => line.kind === "rpc_call" && line.session_id === comfy && line.trace_id === traceId && line.method === method);
  /** The ComfyUI agent's run of the shipped recipe, as `harness run` sends it. */
  const generate = async (): Promise<EventEnvelope> => {
    const recipe = loadRecipe(join(dir, "comfyui_plate_generate.yaml"));
    const values = resolveParameters(recipe, {
      ...target,
      plate_uri: renderUri,
      prompt: PROMPT,
      resolution: `[${PLATE_SIZE.join(", ")}]`,
    });
    const envelope = recipeEnvelope(recipe, values, { dcc: "comfyui", user: "acceptance", now: new Date() });
    await js.publish(envelope.topic, new TextEncoder().encode(JSON.stringify(envelope)), {
      msgID: envelope.durability.idempotency_key,
    });
    return envelope;
  };
  const processed = async (envelope: EventEnvelope) =>
    (await orchestrator.host.state(comfy))?.processed_keys[envelope.durability.idempotency_key];
  /** The event's status; once it failed, with why, read only then. */
  const settledWhy = async (envelope: EventEnvelope) => {
    const status = (await processed(envelope))?.status;
    return status === "failed" ? `failed:\n${failures()}` : status;
  };
  /** How many handoffs are on the bus, and the newest. */
  const readyEvents = async (): Promise<{ count: number; last: EventEnvelope | undefined }> => {
    const info = await jsm.streams.info("VFX_EVENTS", { subjects_filter: readyTopic });
    const count = info.state.subjects?.[readyTopic] ?? 0;
    if (count === 0) return { count, last: undefined };
    const message = await jsm.streams.getMessage("VFX_EVENTS", { last_by_subj: readyTopic });
    return { count, last: EventEnvelope.parse(message!.json()) };
  };
  const fake = async (path: string, body?: unknown) => {
    const server = (await orchestrator.host.state(comfy))!.dcc_context as { server_url: string };
    const response = await fetch(server.server_url + path, {
      method: body === undefined ? "GET" : "POST",
      ...(body === undefined ? {} : { body: JSON.stringify(body), headers: { "content-type": "application/json" } }),
    });
    const text = await response.text();
    return (text ? JSON.parse(text) : {}) as Record<string, unknown>;
  };

  beforeAll(async () => {
    try {
      nc = await connect({ servers: url, timeout: 5000, reconnect: false });
    } catch (cause) {
      throw new Error(`NATS is not reachable at ${printableNatsUrl(url)}: run \`pnpm bus:up\` (or set SKIP_NATS_TESTS=1)`, { cause });
    }
    js = jetstream(nc);
    jsm = await jetstreamManager(nc);
    dir = mkdtempSync(join(tmpdir(), "vfx-phase3-"));
    resolver = new PathResolver({
      roots: { shows: { [currentPlatform()]: slash(join(dir, "shows")) }, scratch: { [currentPlatform()]: slash(join(dir, "scratch")) } },
    });

    // The shot on disk: a render as Blender writes one, the show's OCIO config (scene_linear is
    // linear Rec.709, the space Blender renders in), and the shipped workflow template where the
    // agent's workfile template says it is, its model the fake's.
    config = join(dir, "shows", target.show, "config.ocio");
    const written = execFileSync(
      python,
      [resolve("tests/e2e/comfyui_shot.py"), "--plate", resolver.toHost(renderUri), "--size", ...PLATE_SIZE.map(String), "--ocio", config],
      { encoding: "utf8", timeout: 60_000, windowsHide: true },
    );
    expect(written).toContain("COMFYUI_SHOT_WRITTEN");
    const workfile = resolver.toHost(`${shotUri}/comfyui/sh010_plate.json`);
    mkdirSync(dirname(workfile), { recursive: true });
    const template = JSON.parse(readFileSync(resolve("recipes/comfyui/plate_img2img.json"), "utf8"));
    template["1"].inputs.ckpt_name = FAKE_MODEL;
    writeFileSync(workfile, JSON.stringify(template, null, 2));
    copyFileSync(resolve("recipes/comfyui/plate_img2img.bjorn.json"), workfile.replace(/\.json$/, ".bjorn.json"));

    // The shipped recipes, on this run's topics.
    const shipped = (name: string, topic: string) => {
      const text = readFileSync(resolve("recipes", name), "utf8");
      const moved = text.replace(/^topic: ".*"$/m, `topic: "${topic}"`);
      expect(moved).not.toBe(text);
      writeFileSync(join(dir, name), moved);
    };
    shipped("comfyui_plate_generate.yaml", generateTopic);
    shipped("nuke_plate_comp.yaml", readyTopic);

    const agent = (dcc: string, command: string[]) => ({
      dcc,
      primary_llm: { provider: "ollama", model: "primary-14b" },
      local_fallback_llm: { provider: "ollama", model: "fallback-32b" },
      escalation_llm: { provider: "ollama", model: "fallback-32b" },
      escalate_on: [],
      max_tokens_per_turn: 512,
      max_turns_per_event: 8,
      sidecar_cmd: command,
    });
    // The workfile template and the handoff are the shipped agents.json's own.
    const shippedAgents = JSON.parse(readFileSync(resolve("packages/orchestrator/config/agents.json"), "utf8")) as {
      agents: Record<string, { workfile?: string; handoffs?: { recipe: { path: string } }[] }>;
    };
    const shippedComfy = shippedAgents.agents.comfyui_agent!;
    expect(shippedComfy.handoffs?.map((handoff) => handoff.recipe.path)).toEqual(["../../../recipes/nuke_plate_comp.yaml"]);
    const agents = Agents.from({
      agents: {
        comfyui_agent: {
          ...agent("comfyui", [
            python, "-m", "vfx_comfyui_worker",
            "--comfyui-main", FAKE_COMFYUI, "--comfyui-python", python, "--ocio-config", slash(config),
          ]),
          workfile: shippedComfy.workfile!,
          handoffs: [{ recipe: { path: "nuke_plate_comp.yaml" } }],
        },
        nuke_agent: agent("nuke", [python, "-m", "vfx_mock_worker"]),
      },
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
    expect([...orchestrator.started].sort()).toEqual(["comfyui", "nuke"]);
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
    await jsm?.streams.purge("VFX_EVENTS", { filter: generateTopic }).catch(() => {});
    await jsm?.streams.purge("VFX_EVENTS", { filter: readyTopic }).catch(() => {});
    await nc?.close();
    if (dir) rmSync(dir, { recursive: true, force: true, maxRetries: 5, retryDelay: 200 });
  }, 90_000);

  test("the ComfyUI agent makes a plate from a render's layer, validates and publishes it, frees the GPU, and hands comfyui.plate.ready on", async () => {
    const workflow = `${shotUri}/comfyui/sh010_plate.json`;
    ollama.setResponses([
      // The ComfyUI agent, in the workflow its workfile template names: one run with the
      // render on the plate node and the prompt patched, then the recipe's rules.
      call("scene_mutate", {
        ops: [{ op: "queue_workflow", workflow_uri: workflow, input_plates: { "4": renderUri }, patches: [{ node_id: "2", input: "text", value: PROMPT }] }],
      }),
      call("scene_validate", { rules: RULES, expected: { resolution: [...PLATE_SIZE] } }),
      call("scene_mutate", { ops: [{ op: "export", target: "/", output_uri: publish("v001") }] }),
      call("scene_mutate", { ops: [{ op: "free_vram" }] }),
      say("plate v001 published, GPU freed"),
      // The Nuke agent (a stand-in until Phase 4), for the handoff the host published.
      say("plate received"),
    ]);
    const started = Date.now();
    const fire = await generate();
    expect(fire).toMatchObject({ topic: generateTopic, governance: { initiator: "cli:acceptance" } });
    expect(fire.payload).toMatchObject({ recipe: "comfyui_plate_generate", validation_rules: RULES });

    await vi.waitFor(async () => expect(await settledWhy(fire)).toBe("completed"), { timeout: 120_000, interval: 250 });

    // The agent was told the render, the prompt and where to publish, by the recipe's words.
    const asked = JSON.stringify(seen[0]);
    expect(asked).toContain(`from the render ${renderUri}`);
    expect(asked).toContain(PROMPT);
    // Its own workfile, opened from the template; the run streamed progress to the host.
    const state = (await orchestrator.host.state(comfy))!;
    expect(state.pipeline_target.workfile).toBe(workflow);
    expect(orchestrator.supervisor.client(comfy).lastProgressAt).toBeGreaterThan(started);
    // ComfyUI was sent the prompt and a plate the worker made from the render's Combined layer.
    const sent = (await fake("/fake/state")) as { prompts: Record<string, { inputs: Record<string, unknown> }>[]; frees: unknown[] };
    const prompt = sent.prompts.at(-1)!;
    expect(prompt["2"]!.inputs.text).toBe(PROMPT);
    expect(String(prompt["4"]!.inputs.image)).toMatch(/^bjorn_4_[0-9a-f]{16}_[0-9a-f]{8}\.exr$/);
    // Validated by every rule, the colour record among them; then published and the GPU freed.
    expect(comfyCalls(fire.trace.trace_id, "scene.validate").map((line) => line.outcome)).toEqual(["ok"]);
    expect(sent.frees).toHaveLength(1);
    expect(state.dcc_context).toMatchObject({
      kind: "comfyui",
      loaded_models: [],
      input_colorspace: SCENE_LINEAR,
      output_colorspace: SCENE_LINEAR,
      ocio_config_uri: slash(config),
    });
    expect(state.processed_keys[fire.durability.idempotency_key]).toMatchObject({ status: "completed", artifact_uri: hostPath(publish("v001")) });

    // The plate, and beside it the snapshot of how it was made: the boundary's record included.
    const plate = resolver.toHost(publish("v001"));
    expect(existsSync(plate)).toBe(true);
    const snapshot = JSON.parse(readFileSync(plate.replace(/sh010_plate\.exr$/, "sh010_plate.comfy.json"), "utf8"));
    expect(snapshot.run.colour).toMatchObject({
      ocio_config_uri: slash(config),
      input_colorspace: SCENE_LINEAR,
      output_colorspace: SCENE_LINEAR,
      workflow_output_colorspace: "sRGB Encoded Rec.709 (sRGB)",
    });
    expect(snapshot.run.plates).toEqual([
      expect.objectContaining({ node_id: "4", uri: hostPath(renderUri), layer: "ViewLayer.Combined", colourspace: SCENE_LINEAR }),
    ]);
    expect(snapshot.run.seeds).toEqual([expect.objectContaining({ input: "6.seed", derived: true })]);

    // The handoff: comfyui.plate.ready on the bus, one hop on, naming the plate logically, and
    // delivered to the Nuke agent's session.
    await vi.waitFor(async () => expect((await readyEvents()).count).toBe(1), { timeout: 30_000, interval: 250 });
    const ready = (await readyEvents()).last;
    expect(ready).toMatchObject({
      topic: readyTopic,
      routing: { source_agent: "comfyui_agent", target_agent: "nuke_agent" },
      trace: { trace_id: fire.trace.trace_id, hop_count: 1 },
      durability: { session_id: nuke },
      payload: { recipe: "nuke_plate_comp", parameters: { artifact_uri: publish("v001") } },
    });
    await vi.waitFor(
      async () => expect(lines().some((line) => line.kind === "event_received" && line.session_id === nuke && line.trace_id === fire.trace.trace_id)).toBe(true),
      { timeout: 30_000, interval: 250 },
    );
  });

  test("a solid black frame fails validation with -32002 before anything is published or handed on", async () => {
    await fake("/fake/faults", { black: 1 });
    const workflow = `${shotUri}/comfyui/sh010_plate.json`;
    ollama.setResponses([
      // Another seed, so ComfyUI runs the graph again rather than answer from its cache.
      call("scene_mutate", {
        ops: [{
          op: "queue_workflow", workflow_uri: workflow, input_plates: { "4": renderUri },
          patches: [{ node_id: "2", input: "text", value: PROMPT }, { node_id: "6", input: "seed", value: 99 }],
        }],
      }),
      call("scene_validate", { rules: RULES, expected: { resolution: [...PLATE_SIZE] } }),
      // The recipe: publish nothing, free the GPU, report.
      call("scene_mutate", { ops: [{ op: "free_vram" }] }),
      say("the plate is a solid black frame: nothing published"),
    ]);
    const before = (await readyEvents()).count;
    const fire = await generate();
    await vi.waitFor(async () => expect(await settledWhy(fire)).toBe("completed"), { timeout: 120_000, interval: 250 });

    const validations = comfyCalls(fire.trace.trace_id, "scene.validate");
    expect(validations.map((line) => line.outcome)).toEqual(["error"]);
    expect(validations[0]?.data).toMatchObject({ error: "VALIDATION_FAILED", detail: "SOLID_BLACK_OR_CENSORED_FRAME" }); // -32002
    // What the model saw at its next step, right after the validation (its free_vram).
    const told = JSON.stringify(seen[seen.length - 2]);
    expect(told).toContain("SOLID_BLACK_OR_CENSORED_FRAME");
    // Nothing published, nothing handed on.
    expect(existsSync(resolver.toHost(publish("v002")))).toBe(false);
    expect(comfyCalls(fire.trace.trace_id, "scene.mutate").length).toBe(2); // the run and free_vram
    const record = (await processed(fire))!;
    expect(record).not.toHaveProperty("artifact_uri");
    await new Promise((settle) => setTimeout(settle, 1500));
    expect((await readyEvents()).count).toBe(before);
  });
});
