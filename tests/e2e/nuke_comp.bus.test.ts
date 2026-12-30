// The Nuke agent comps a shot, and the comp is published only once a person approves it
// (recipes/nuke_shot_comp.yaml on the script recipes/nuke/shot_comp.py writes): the agent points
// the script's three Reads at a background, a plate and a Blender-style render, validates them,
// renders a preview, finds the first free version with a dry run and exports to it, which is
// held. While it waits, a second run points the Reads at a render with a frame missing, which
// fails validation: nothing is published or asked for. The orchestrator is then stopped and a
// new one started over the same sessions and scratch folders, as a person approves later, and
// `bjorn approve`'s decision publishes the comp that was previewed: the held call has the
// three files in it, so what the script was pointed at since does not change the movie.
//
// Then the same shot with a client's roto (recipes/nuke_shot_comp_roto.yaml, on the script
// shot_comp.py --roto writes, which the run names as its workfile): four Reads, and the next
// free version.
//
// Real: `bjorn run`'s envelope of the shipped recipes (on topics of this run's own), JetStream,
// the orchestrator, the nuke-worker inside a real Nuke, the script shot_comp.py builds in that
// Nuke, `bjorn approve`. Stand-in: the model, scripted with the recipe's own ops.
//
// Needs `pnpm bus:up` and VFX_NUKE naming a Nuke (VFX_NUKE_ARGS=--indie on an Indie licence,
// and packages/sidecars/nuke-worker/install_deps.py run for it); skipped with SKIP_NATS_TESTS=1
// or without VFX_NUKE.
import { execFileSync, spawnSync } from "node:child_process";
import { randomUUID } from "node:crypto";
import { existsSync, mkdtempSync, readFileSync, readdirSync, rmSync, statSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { join, resolve } from "node:path";
import type { Message } from "@earendil-works/pi-ai";
import { createModels } from "@earendil-works/pi-ai/models";
import { type FauxResponseStep, fauxAssistantMessage, fauxProvider, fauxText, fauxToolCall } from "@earendil-works/pi-ai/providers/faux";
import { type ConsumerConfig, type JetStreamClient, type JetStreamManager, jetstream, jetstreamManager } from "@nats-io/jetstream";
import { type NatsConnection, connect } from "@nats-io/transport-node";
import { type ApprovalGatePayload, AuditEntry, EventEnvelope } from "@vfx-harness/contracts";
import { afterAll, beforeAll, describe, expect, test, vi } from "vitest";
import { type Io, bjorn } from "../../packages/cli/src/cli.ts";
import { recipeEnvelope } from "../../packages/cli/src/run.ts";
import { loadRecipe, printableNatsUrl, resolveParameters } from "../../packages/cron-bridge/src/index.ts";
import {
  Agents,
  AuditLog,
  PathResolver,
  type RunningOrchestrator,
  currentPlatform,
  durableNames,
  isAlive,
  shotSessionId,
  startOrchestrator,
} from "../../packages/orchestrator/src/index.ts";

const NUKE = process.env.VFX_NUKE;
const NUKE_ARGS = (process.env.VFX_NUKE_ARGS ?? "").split(/\s+/).filter(Boolean);
const url = process.env.NATS_URL ?? `nats://127.0.0.1:${process.env.NATS_PORT || "4222"}`;
const consumerDefaults: Partial<ConsumerConfig> = JSON.parse(
  readFileSync(new URL("../../infra/nats/consumer-defaults.json", import.meta.url), "utf8"),
);
const python = resolve(
  process.env.VFX_PYTHON ?? (process.platform === "win32" ? ".venv/Scripts/python.exe" : ".venv/bin/python"),
);
const slash = (path: string) => path.replaceAll("\\", "/");
const decode = (data: Uint8Array) => new TextDecoder().decode(data);
const RANGE: [number, number] = [1001, 1024];
const SIZE = [64, 48] as const;
const RULES = ["read_files", "expected_aovs", "frame_range"];
const AOVS = ["ViewLayer_Combined", "ViewLayer_CryptoObject00"];
/** The colours tests/e2e/comfyui_shot.py writes, linear: the hero is the frame's left half. */
const HERO = [0.8, 0.05, 0.05];
const PLATE = [0.05, 0.6, 0.05];
const BACKGROUND = [0.05, 0.1, 0.7];
/** A pixel inside the hero, where the matte is 1, and one outside it, where it is 0. */
const IN_HERO = [16, 24] as const;
const OUTSIDE = [48, 24] as const;
/** Outside the hero, a pixel the roto keeps the plate on, and one it gives to the background. */
const ROTO_PLATE = [40, 24] as const;
const ROTO_BACKGROUND = [56, 24] as const;
/** The channel Nuke reads a grey EXR's one channel `V` as. */
const ROTO_CHANNEL = "forward.v";
/** What 8-bit H.264 and its colourspace there and back may move a value by (measured: 0.011). */
const TOLERANCE = 0.03;
/** The lease of a stopped orchestrator runs out this long after its last heartbeat. */
const LEASE_TTL_SEC = 5;

describe.skipIf(process.env.SKIP_NATS_TESTS === "1" || !NUKE)("the Nuke agent comps a shot, published once a person approves it", { timeout: 300_000 }, () => {
  const run = randomUUID().replaceAll("-", "").slice(0, 12);
  const startedAt = new Date();
  const target = { show: `CMP_${run}`, sequence: "sq010", shot: "sh010" };
  const topic = `schedule.nuke.shot_comp_${run}`;
  const session = shotSessionId("nuke", target);
  const shotUri = `shows://${target.show}/sq010/sh010`;
  const backgroundUri = `${shotUri}/publish/plates/comfyui/v001/sh010_plate.exr`;
  const plateUri = `${shotUri}/in/plate/sh010_pl01_v001/sh010_pl01_v001.%04d.exr`;
  const rotoUri = `${shotUri}/in/element/sh010_el01_v001/sh010_el01_v001.%04d.exr`;
  const renderUri = (version: string) => `${shotUri}/render/lighting/${version}/sh010_lighting_${version}.%04d.exr`;
  const publish = (version: string) => `${shotUri}/publish/comp/${version}/sh010_comp.mov`;
  const hostPath = (uri: string) => slash(resolver.toHost(uri));

  let nc: NatsConnection;
  let js: JetStreamClient;
  let jsm: JetStreamManager;
  let dir: string;
  let resolver: PathResolver;
  let audit: AuditLog;
  let agents: Agents;
  /** The workfile shot_comp.py wrote, and its bytes then. Unset where the Nuke runs no script. */
  let workfile: string | undefined;
  let workfileBytes: Buffer;
  /** The first test's export, held for approval: the others go on from it. */
  let held: { trace: string; approval: string } | undefined;
  const running: RunningOrchestrator[] = [];
  const ollama = fauxProvider({ provider: "ollama", models: [{ id: "primary-14b" }, { id: "fallback-32b" }] });
  const seen: Message[][] = [];

  const step = (answer: () => ReturnType<typeof fauxAssistantMessage>): FauxResponseStep => (context) => {
    seen.push([...context.messages]);
    return answer();
  };
  const call = (name: string, args: Parameters<typeof fauxToolCall>[1]) =>
    step(() => fauxAssistantMessage(fauxToolCall(name, args), { stopReason: "toolUse" }));
  const say = (text: string) => step(() => fauxAssistantMessage(fauxText(text)));
  const setFile = (target: string, value: string) => ({ op: "set_param", target, param: "file", value });
  const setFiles = (render: string) => [setFile("background", backgroundUri), setFile("plate", plateUri), setFile("render", render)];
  /** An op as the recipes' instructions show it. */
  const shown = (op: object) => JSON.stringify(op).replaceAll('":', '": ').replaceAll(',"', ', "');
  const validate = { rules: RULES, expected: { expected_aovs: AOVS, frame_range: RANGE } };
  const preview = { op: "cook_or_render", target: "out", frame_range: RANGE, preview: true };
  const exportTo = (version: string) => ({ op: "export", target: "out", output_uri: publish(version), frame_range: RANGE });

  const lines = () =>
    readFileSync(audit.path, "utf8")
      .trimEnd()
      .split("\n")
      .map((line) => AuditEntry.parse(JSON.parse(line)));
  const calls = (traceId: string, method: string) =>
    lines().filter((line) => line.kind === "rpc_call" && line.session_id === session && line.trace_id === traceId && line.method === method);
  const orchestrator = () => running.at(-1)!;
  const processed = async (key: string) => (await orchestrator().host.state(session))?.processed_keys[key];
  /** The event's status; once it failed, with the audit log's errors and the worker's stderr. */
  const settledWhy = async (key: string) => {
    const status = (await processed(key))?.status;
    if (status !== "failed") return status;
    const errors = lines()
      .filter((line) => line.outcome === "error" || line.level === "error")
      .map((line) => `${line.kind} ${line.method ?? ""} ${JSON.stringify(line.data)}`);
    return `failed:\n${errors.join("\n")}\n--- worker stderr\n${orchestrator().supervisor.get(session)?.stderrTail.join("\n") ?? "(no sidecar)"}`;
  };
  /** The run of a shipped recipe, as `bjorn run` sends it. */
  const fire = async (render: string, name = "nuke_shot_comp", more: Record<string, string> = {}, workfile?: string): Promise<EventEnvelope> => {
    const recipe = loadRecipe(join(dir, `${name}.yaml`));
    const values = resolveParameters(recipe, {
      ...target,
      background_uri: backgroundUri,
      plate_uri: plateUri,
      render_uri: render,
      frame_range: `${RANGE[0]}-${RANGE[1]}`,
      ...more,
    });
    const envelope = recipeEnvelope(recipe, values, { dcc: "nuke", user: "acceptance", now: new Date(), ...(workfile === undefined ? {} : { workfile }) });
    await js.publish(envelope.topic, new TextEncoder().encode(JSON.stringify(envelope)), { msgID: envelope.durability.idempotency_key });
    return envelope;
  };
  /** The VFX_APPROVALS messages on `subject` since the test began that are this run's. */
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
  const requestsOf = async (traceId: string) =>
    (await approvals("workflow.approval_requested")).filter(({ envelope }) => (envelope.payload as unknown as ApprovalGatePayload).trace_id === traceId);
  /** The published movie, read back in Nuke: its codec, size, rate, frames and some pixels. */
  const readMovie = (file: string, at: readonly (readonly [number, number])[] = [IN_HERO, OUTSIDE]) => {
    const points = at.map(([x, y]) => `${x}x${y}`);
    const read = spawnSync(NUKE!, [...NUKE_ARGS, "-t", resolve("tests/e2e/nuke_movie.py"), ...points, file], {
      encoding: "utf8",
      windowsHide: true,
      timeout: 120_000,
    });
    if (read.error) throw read.error;
    const found = /NUKE_MOVIE (\{.*\})/.exec(read.stdout ?? "")?.[1];
    if (found === undefined) throw new Error(`Nuke did not read ${file}:\n${read.stdout}\n${read.stderr}`);
    return JSON.parse(found) as { codec: string; width: number; height: number; fps: number; first: number; last: number; pixels: Record<string, number[][]> };
  };
  const near = (pixel: number[], colour: number[]) => pixel.every((value, index) => Math.abs(value - colour[index]!) <= TOLERANCE);

  /** The comp script shot_comp.py writes in this Nuke, beside the shot's others: its answer. */
  const buildScript = (name: string, ...more: string[]) => {
    const built = spawnSync(
      NUKE!,
      [...NUKE_ARGS, "-t", resolve("recipes/nuke/shot_comp.py"), "--out", resolver.toHost(`${shotUri}/comp/${name}`), "--frames", RANGE.join("-"), "--size", SIZE.join("x"), ...more],
      { encoding: "utf8", windowsHide: true, timeout: 120_000 },
    );
    if (built.error) throw built.error; // a Nuke that hangs is a failure, not a skip
    return { path: /SHOT_COMP_WRITTEN (.+)/.exec(built.stdout ?? "")?.[1]?.trim(), output: `${built.stdout}\n${built.stderr}` };
  };
  /** Writes the shot's files with tests/e2e/comfyui_shot.py. */
  const shoot = (...args: string[]) =>
    expect(
      execFileSync(python, [resolve("tests/e2e/comfyui_shot.py"), "--size", ...SIZE.map(String), "--frames", ...RANGE.map(String), ...args], {
        encoding: "utf8",
        timeout: 120_000,
        windowsHide: true,
      }),
    ).toContain("COMFYUI_SHOT_WRITTEN");

  /** The shot's orchestrator, as `pnpm orchestrator` runs one, its owner `label`. */
  const start = async (label: string) => {
    const models = createModels();
    models.setProvider(ollama.provider);
    const started = await startOrchestrator({
      target,
      agents,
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
      ownerId: `comp:${run}:${label}`,
      leaseTtlSec: LEASE_TTL_SEC,
      log: () => {},
    });
    running.push(started);
    expect(started.started).toEqual(["nuke"]);
    const durables = durableNames(target);
    await vi.waitFor(
      async () => {
        await jsm.consumers.info("VFX_EVENTS", durables.events);
        await jsm.consumers.info("VFX_APPROVALS", durables.decisions);
      },
      { timeout: 20_000, interval: 100 },
    );
    return started;
  };

  beforeAll(async () => {
    try {
      nc = await connect({ servers: url, timeout: 5000, reconnect: false });
    } catch (cause) {
      throw new Error(`NATS is not reachable at ${printableNatsUrl(url)}: run \`pnpm bus:up\` (or set SKIP_NATS_TESTS=1)`, { cause });
    }
    js = jetstream(nc);
    jsm = await jetstreamManager(nc);
    dir = mkdtempSync(join(tmpdir(), "vfx-nuke-comp-"));
    resolver = new PathResolver({
      roots: { shows: { [currentPlatform()]: slash(join(dir, "shows")) }, scratch: { [currentPlatform()]: slash(join(dir, "scratch")) } },
    });

    // The shot's comp script, built by the Nuke the worker runs in (Indie writes .nkind). A Nuke
    // that runs no script (no licence, a build past its date) has nothing of the agent's to fail.
    const built = buildScript("sh010_comp");
    workfile = built.path;
    if (workfile === undefined) {
      // The builder's own failure names it (or is a traceback): that fails, and is no skip.
      if (/shot_comp\.py|Traceback/.test(built.output)) throw new Error(`shot_comp.py wrote no script:\n${built.output}`);
      return;
    }
    workfileBytes = readFileSync(workfile);
    const extension = workfile.slice(workfile.lastIndexOf("."));

    // Its inputs, as Blender and the ComfyUI agent would have left them: a whole render, one with
    // a frame missing, the client's plate and the published background.
    shoot("--comp-render", resolver.toHost(renderUri("v001")), "--comp-plate", resolver.toHost(plateUri), "--comp-background", resolver.toHost(backgroundUri));
    shoot("--comp-render", resolver.toHost(renderUri("v002")), "--missing", "1012");

    // The shipped recipes, on this run's topic.
    for (const name of ["nuke_shot_comp.yaml", "nuke_shot_comp_roto.yaml"]) {
      const text = readFileSync(resolve("recipes", name), "utf8");
      const moved = text.replace(/^topic: ".*"$/m, `topic: "${topic}"`);
      expect(moved).not.toBe(text);
      writeFileSync(join(dir, name), moved);
    }

    agents = Agents.from({
      agents: {
        nuke_agent: {
          dcc: "nuke",
          primary_llm: { provider: "ollama", model: "primary-14b" },
          local_fallback_llm: { provider: "ollama", model: "fallback-32b" },
          escalation_llm: { provider: "ollama", model: "fallback-32b" },
          escalate_on: [],
          max_tokens_per_turn: 512,
          max_turns_per_event: 10,
          sidecar_cmd: [NUKE!, ...NUKE_ARGS, "-t", resolve("packages/sidecars/nuke-worker/worker.py")],
          workfile: `shows://{{show}}/{{sequence}}/{{shot}}/comp/{{shot}}_comp${extension}`,
        },
      },
    });
    audit = new AuditLog({ dir: join(dir, "logs") });
    await start("first");
  }, 240_000);

  afterAll(async () => {
    for (const started of running) await started.stop().catch(() => {});
    // Leave the dev bus as it was found.
    const durables = durableNames(target);
    await jsm?.consumers.delete("VFX_EVENTS", durables.events).catch(() => {});
    await jsm?.consumers.delete("VFX_APPROVALS", durables.decisions).catch(() => {});
    await jsm?.streams.purge("VFX_EVENTS", { filter: topic }).catch(() => {});
    for (const subject of ["workflow.approval_requested", "workflow.approved", "workflow.rejected"]) {
      for (const { seq } of await approvals(subject).catch(() => [])) await jsm.streams.deleteMessage("VFX_APPROVALS", seq).catch(() => {});
    }
    await nc?.close();
    if (dir) rmSync(dir, { recursive: true, force: true, maxRetries: 5, retryDelay: 200 });
  }, 120_000);

  test("the agent validates and previews the comp, and its export waits for a person", async (context) => {
    if (workfile === undefined) return context.skip();
    ollama.setResponses([
      call("scene_inspect", { target: "/" }),
      call("scene_mutate", { ops: setFiles(renderUri("v001")) }),
      call("scene_validate", validate),
      call("scene_mutate", { ops: [preview] }),
      // The export carries its own files: the next test points the script at others before it runs.
      call("scene_mutate", { dry_run: true, ops: [...setFiles(renderUri("v001")), exportTo("v001")] }),
      call("scene_mutate", { ops: [...setFiles(renderUri("v001")), exportTo("v001")] }),
      say("the Reads are set, the preview is rendered, and the export of v001 waits for approval"),
    ]);
    const event = await fire(renderUri("v001"));
    const trace = event.trace.trace_id;
    const key = event.durability.idempotency_key;
    await vi.waitFor(async () => expect(await settledWhy(key)).toBe("completed"), { timeout: 120_000, interval: 250 });

    // Every op the model sent is one the recipe's instructions show, word for word.
    const instructions = String(event.payload.instructions);
    for (const op of setFiles(renderUri("v001"))) expect(instructions).toContain(shown(op));
    expect(instructions).toContain("the same three set_param ops as in step 2");
    expect(instructions).toContain(`"output_uri": "shows://${target.show}/sq010/sh010/publish/comp/<version>/sh010_comp.mov"`);
    expect(instructions).toContain(`"expected_aovs": ${JSON.stringify(AOVS).replaceAll(",", ", ")}`);
    expect(JSON.stringify(seen[0])).toContain(backgroundUri);

    // The worker opened the agent's own workfile, took the three files, passed the rules and
    // rendered the preview; the dry run found v001 free, and the export never reached it.
    const state = (await orchestrator().host.state(session))!;
    expect(state.pipeline_target.workfile).toBe(`${shotUri}/comp/sh010_comp${workfile.slice(workfile.lastIndexOf("."))}`);
    expect(state.dcc_context).toMatchObject({
      kind: "nuke",
      read_node_versions: { background: hostPath(backgroundUri), plate: hostPath(plateUri), render: hostPath(renderUri("v001")) },
      expected_aovs: AOVS,
      write_node: "out",
    });
    expect(calls(trace, "scene.validate").map((line) => line.outcome)).toEqual(["ok"]);
    expect(calls(trace, "scene.mutate").map((line) => line.outcome)).toEqual(["ok", "ok", "ok"]); // the files, the preview, the dry run
    const previewFile = (state.dcc_context as { slapcomp_uri?: string }).slapcomp_uri!;
    expect(previewFile).toMatch(/\/slapcomp\/out_[0-9a-f]{8}\/out\.mov$/);
    expect(statSync(previewFile).size).toBeGreaterThan(0);

    // Held: nothing published, one request that names the export, the task waiting on it.
    expect(existsSync(resolver.toHost(`${shotUri}/publish/comp`))).toBe(false);
    const asked = await requestsOf(trace);
    expect(asked).toHaveLength(1);
    expect(asked[0]!.envelope).toMatchObject({
      routing: { source_agent: "nuke_agent" },
      payload: { action_summary: `export out to ${publish("v001")} (${RANGE[0]}-${RANGE[1]})` },
    });
    expect(state.in_flight).toMatchObject([{ kind: "export", status: "awaiting_approval", trace_id: trace }]);

    // The request names the preview the agent rendered in this event, by its logical URI (the
    // scratch folder is a root of this path map), and `bjorn approve` lists it as the movie on
    // this machine: what the person opens before deciding.
    const payload = asked[0]!.envelope.payload as unknown as ApprovalGatePayload;
    expect(payload.preview_uri).toMatch(/^scratch:\/\/.+\/slapcomp\/out_[0-9a-f]{8}\/out\.mov$/);
    expect(hostPath(payload.preview_uri!)).toBe(previewFile);
    const map = join(dir, "path_map.json");
    writeFileSync(map, JSON.stringify(resolver.map));
    const out: string[] = [];
    const io: Io = { out: (line) => out.push(line), err: () => {}, env: { NATS_URL: url, BJORN_USER: "e2e" }, now: () => new Date() };
    expect(await bjorn(["approve", "--path-map", map], io)).toBe(0);
    const listed = out.findIndex((line) => line.includes(payload.approval_id));
    expect(out[listed + 1]).toBe(`      preview: ${previewFile}`);

    held = { trace, approval: payload.approval_id };
  });

  test("with that export still waiting, a render with a frame missing fails validation with MISSING_FILE, and nothing is published or asked for", async (context) => {
    if (workfile === undefined) return context.skip();
    ollama.setResponses([
      call("scene_inspect", { target: "/" }),
      call("scene_mutate", { ops: setFiles(renderUri("v002")) }),
      call("scene_validate", validate),
      say("validation failed: the render has a frame missing, so nothing is published"),
    ]);
    const event = await fire(renderUri("v002"));
    const trace = event.trace.trace_id;
    await vi.waitFor(async () => expect(await settledWhy(event.durability.idempotency_key)).toBe("completed"), { timeout: 120_000, interval: 250 });

    const validations = calls(trace, "scene.validate");
    expect(validations.map((line) => line.outcome)).toEqual(["error"]);
    expect(validations[0]?.data).toMatchObject({ error: "VALIDATION_FAILED", detail: "MISSING_FILE" }); // -32002
    // What the model was told at its next step names the Read and the frame.
    const told = JSON.stringify(seen.at(-1));
    expect(told).toContain("MISSING_FILE");
    expect(told).toContain("sh010_lighting_v002.1012.exr");
    // Only the files were set: no render, no export, no request, nothing published.
    expect(calls(trace, "scene.mutate")).toHaveLength(1);
    expect(await requestsOf(trace)).toEqual([]);
    expect(existsSync(resolver.toHost(`${shotUri}/publish/comp`))).toBe(false);
    expect((await processed(event.durability.idempotency_key))!).not.toHaveProperty("artifact_uri");
  });

  test("approved after a restart, the export publishes the comp that was previewed, whatever the script has been pointed at since", async (context) => {
    if (workfile === undefined || held === undefined) return context.skip();
    // The orchestrator stops (its Nuke with it), and a new one starts over the same sessions and
    // scratch folders. The person approves once the old one's lease has run out.
    const worker = orchestrator().supervisor.get(session)!.workerPid!;
    await orchestrator().stop();
    expect(isAlive(worker)).toBe(false);
    const stoppedAt = Date.now();
    await start("second");
    ollama.setResponses([say("comp v001 is published")]);
    await new Promise((settle) => setTimeout(settle, LEASE_TTL_SEC * 1000 + 1000 - (Date.now() - stoppedAt)));
    const out: string[] = [];
    const err: string[] = [];
    const io: Io = { out: (line) => out.push(line), err: (line) => err.push(line), env: { NATS_URL: url, BJORN_USER: "e2e" }, now: () => new Date() };
    expect(await bjorn(["approve", held.trace, "--reason", "the comp reads right"], io), err.join("\n")).toBe(0);
    await vi.waitFor(async () => expect(await settledWhy(`${held!.approval}:approved`)).toBe("completed"), { timeout: 120_000, interval: 250 });

    // The new orchestrator's worker opened the workfile and rolled back to the script the second
    // run left, then ran the held call: the decision says it ran, and the movie is there.
    const after = lines().filter((line) => Date.parse(line.ts) >= stoppedAt && line.session_id === session);
    expect(after.find((line) => line.kind === "checkpoint_rollback")).toMatchObject({ outcome: "ok" });
    expect(after.find((line) => line.kind === "approval_decision" && line.data?.decision === "approved")?.data).toMatchObject({
      decision_by: "cli:e2e",
      ran: true,
    });
    expect((await orchestrator().host.state(session))!.in_flight).toEqual([]);
    expect(readdirSync(resolver.toHost(`${shotUri}/publish/comp`))).toEqual(["v001"]);

    // The published movie, read back: all 24 frames, and the comp of the Reads the agent set (an
    // empty Read renders black without a word, measured): the render where the matte is 1, the
    // background where it is 0, never the render's own grey world nor the plate under it.
    const movie = readMovie(hostPath(publish("v001")));
    expect(movie).toMatchObject({ codec: "h264", width: SIZE[0], height: SIZE[1], fps: 24, first: 1, last: RANGE[1] - RANGE[0] + 1 });
    for (const [frame, [hero, outside]] of Object.entries(movie.pixels)) {
      expect(near(hero!, HERO), `frame ${frame} in the hero: ${hero}`).toBe(true);
      expect(near(outside!, BACKGROUND), `frame ${frame} outside the hero: ${outside}`).toBe(true);
    }
    // The workfile was opened, never written.
    expect(readFileSync(workfile).equals(workfileBytes)).toBe(true);
  });

  test("a shot with a client's roto: four Reads, and the approved comp has the background in the roto alone", async (context) => {
    if (workfile === undefined) return context.skip();
    const built = buildScript("sh010_comp_roto", "--roto", ROTO_CHANNEL);
    if (built.path === undefined) throw new Error(`shot_comp.py --roto wrote no script:\n${built.output}`);
    const render = renderUri("v003");
    shoot("--comp-render", resolver.toHost(render), "--clear-film", "--comp-roto", resolver.toHost(rotoUri));

    const files = [setFile("background", backgroundUri), setFile("plate", plateUri), setFile("roto", rotoUri), setFile("render", render)];
    const aovs = ["ViewLayer_Combined", `roto.${ROTO_CHANNEL}`];
    // The version after the ones published so far, found as the recipe says: a dry run of each.
    const comp = resolver.toHost(`${shotUri}/publish/comp`);
    const published = existsSync(comp) ? readdirSync(comp).sort() : [];
    const version = `v${String(published.length + 1).padStart(3, "0")}`;
    ollama.setResponses([
      call("scene_inspect", { target: "/" }),
      call("scene_mutate", { ops: files }),
      call("scene_validate", { rules: RULES, expected: { expected_aovs: aovs, frame_range: RANGE } }),
      call("scene_mutate", { ops: [preview] }),
      ...[...published, version].map((each) => call("scene_mutate", { dry_run: true, ops: [...files, exportTo(each)] })),
      call("scene_mutate", { ops: [...files, exportTo(version)] }),
      say("the four Reads are set, the preview is rendered, and the export waits for approval"),
    ]);
    const event = await fire(render, "nuke_shot_comp_roto", { roto_uri: rotoUri, roto_channel: ROTO_CHANNEL }, slash(built.path));
    const trace = event.trace.trace_id;
    await vi.waitFor(async () => expect(await settledWhy(event.durability.idempotency_key)).toBe("completed"), { timeout: 120_000, interval: 250 });

    const instructions = String(event.payload.instructions);
    for (const op of files) expect(instructions).toContain(shown(op));
    expect(instructions).toContain(`"expected_aovs": ${JSON.stringify(aovs).replaceAll(",", ", ")}`);
    expect(calls(trace, "scene.validate").map((line) => line.outcome)).toEqual(["ok"]);
    // The files, the preview, and the dry runs: refused for each version that is published.
    expect(calls(trace, "scene.mutate").map((line) => line.outcome)).toEqual(["ok", "ok", ...published.map(() => "error"), "ok"]);
    expect((await orchestrator().host.state(session))!.dcc_context).toMatchObject({
      read_node_versions: { background: hostPath(backgroundUri), plate: hostPath(plateUri), roto: hostPath(rotoUri), render: hostPath(render) },
    });
    const asked = await requestsOf(trace);
    expect(asked).toHaveLength(1);
    expect(existsSync(resolver.toHost(publish(version)))).toBe(false);

    ollama.setResponses([say(`comp ${version} is published`)]);
    const err: string[] = [];
    const io: Io = { out: () => {}, err: (line) => err.push(line), env: { NATS_URL: url, BJORN_USER: "e2e" }, now: () => new Date() };
    expect(await bjorn(["approve", trace], io), err.join("\n")).toBe(0);
    const { approval_id } = asked[0]!.envelope.payload as unknown as ApprovalGatePayload;
    await vi.waitFor(async () => expect(await settledWhy(`${approval_id}:approved`)).toBe("completed"), { timeout: 120_000, interval: 250 });

    const movie = readMovie(hostPath(publish(version)), [IN_HERO, ROTO_PLATE, ROTO_BACKGROUND]);
    expect(movie).toMatchObject({ width: SIZE[0], height: SIZE[1], first: 1, last: RANGE[1] - RANGE[0] + 1 });
    for (const [frame, pixels] of Object.entries(movie.pixels)) {
      for (const [index, colour] of [HERO, PLATE, BACKGROUND].entries()) {
        expect(near(pixels[index]!, colour), `frame ${frame}, point ${index}: ${pixels[index]}`).toBe(true);
      }
    }
  });
});
