// The handoff between agents (spec section 6.9, ADR-029), without a sidecar: agents.json's
// handoffs read and checked at the start, and the envelope one publishes for a finished event.
import { mkdtempSync, rmSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { EventEnvelope } from "@vfx-harness/contracts";
import { afterAll, describe, expect, test } from "vitest";
import {
  Agents,
  type FinishedEvent,
  HandoffError,
  Handoffs,
  handoffEnvelope,
  shotSessionId,
} from "../../packages/orchestrator/src/index.ts";

const dir = mkdtempSync(join(tmpdir(), "vfx-handoffs-"));
afterAll(() => rmSync(dir, { recursive: true, force: true }));

const entry = (dcc: string, handoffs?: unknown) => ({
  dcc,
  primary_llm: { provider: "ollama", model: "primary-14b" },
  local_fallback_llm: { provider: "ollama", model: "fallback-32b" },
  escalation_llm: { provider: "openrouter", model: "cloud-model" },
  escalate_on: [],
  max_tokens_per_turn: 512,
  max_turns_per_event: 6,
  sidecar_cmd: ["worker"],
  ...(handoffs === undefined ? {} : { handoffs }),
});

interface RecipeOptions {
  name?: string;
  target?: string;
  parameters?: string;
  instructions?: string;
  routing_policy?: string;
  content_flags?: string;
}
/** Write a recipe file and return its name: the layout a Blender export hands to the USD agent. */
function recipe(file: string, options: RecipeOptions = {}): string {
  const parameters =
    options.parameters ??
    [
      '  show: { type: "string", required: true }',
      '  sequence: { type: "string", required: true }',
      '  shot: { type: "string", required: true }',
      '  artifact_uri: { type: "string", required: true }',
      '  department: { type: "string", default: "layout" }',
      '  frame_range: { type: "int_pair", default: [1001, 1120] }',
    ].join("\n");
  writeFileSync(
    join(dir, file),
    [
      'schema_version: "1.0"',
      `name: "${options.name ?? "usd_stage_layout"}"`,
      'description: "Stage a published layout layer."',
      `target_agent: "${options.target ?? "usd_agent"}"`,
      'topic: "blender.layout.published"',
      "parameters:",
      parameters,
      "instructions: |",
      `  ${options.instructions ?? "Stage {{artifact_uri}} for {{show}}/{{sequence}}/{{shot}} ({{department}}), frames {{frame_range}}."}`,
      'validation_rules: ["asset_paths"]',
      "governance:",
      '  auth_scope: ["usd:stage_write", "usd:validate"]',
      "  requires_approval: false",
      `  routing_policy: "${options.routing_policy ?? "allow_cloud_escalation"}"`,
      `  content_flags: ${options.content_flags ?? "[]"}`,
      "",
    ].join("\n"),
  );
  return file;
}

const agentsWith = (handoffs: unknown) =>
  Agents.from({ agents: { blender_agent: entry("blender", handoffs), usd_agent: entry("usd") } });

const finished = (overrides: Partial<FinishedEvent> = {}): FinishedEvent => ({
  agent: "blender_agent",
  session_id: "pi_sess_blender_TEST_SHOW_sq010_sh010",
  event_id: "evt_sweep_0001",
  idempotency_key: "sh010:layout:blender:2026-12-09:sweep",
  trace_id: "trc_sweep_sh010",
  hop_count: 0,
  max_hops: 5,
  show: "TEST_SHOW",
  sequence: "sq010",
  shot: "sh010",
  initiator: "schedule:blender_layout_sweep",
  routing_policy: "allow_cloud_escalation",
  content_flags: [],
  artifact_uri: "shows://TEST_SHOW/sq010/sh010/layout/sh010_layout_v003.usd",
  ...overrides,
});

describe("agents.json's handoffs, read at the start", () => {
  test("a handoff's recipe is read from beside agents.json, with the agent it names", () => {
    const agents = agentsWith([{ recipe: { path: recipe("stage.yaml"), parameters: { department: "anim" } } }]);
    const handoffs = Handoffs.load(agents, dir);
    expect(handoffs.of("usd_agent")).toEqual([]);
    expect(handoffs.of("nobody")).toEqual([]);
    const [handoff] = handoffs.of("blender_agent");
    expect(handoff?.recipe.name).toBe("usd_stage_layout");
    expect(handoff?.target).toEqual({ name: "usd_agent", dcc: "usd" });
    expect(handoff?.parameters).toEqual({ department: "anim" });
    expect(handoffs.all().map((each) => [each.agent, each.handoff.recipe.topic])).toEqual([["blender_agent", "blender.layout.published"]]);
  });

  test("every fault is reported at once, each with the entry it is in", () => {
    recipe("stage.yaml");
    recipe("elsewhere.yaml", { name: "to_nuke", target: "nuke_agent" });
    recipe("no_artifact.yaml", {
      name: "no_artifact",
      parameters: ['  show: { type: "string" }', '  sequence: { type: "string" }', '  shot: { type: "string" }'].join("\n"),
      instructions: "Look at {{show}}/{{sequence}}/{{shot}}.",
    });
    const agents = Agents.from({
      agents: {
        blender_agent: entry("blender", [
          { recipe: { path: "missing.yaml" } },
          { recipe: { path: "elsewhere.yaml" } },
          { recipe: { path: "no_artifact.yaml" } },
          { recipe: { path: "stage.yaml", parameters: { colour: "red" } } },
          { recipe: { path: "stage.yaml", parameters: { frame_range: "1120-1001" } } },
        ]),
        usd_agent: entry("usd", [{ recipe: { path: "stage.yaml" } }, { recipe: { path: "stage.yaml" } }]),
      },
    });
    let message = "";
    try {
      Handoffs.load(agents, dir);
    } catch (error) {
      expect(error).toBeInstanceOf(HandoffError);
      message = (error as Error).message;
    }
    expect(message).toMatch(/agents\.blender_agent\.handoffs\.0\.recipe: .*missing\.yaml/);
    expect(message).toContain("agents.blender_agent.handoffs.1.recipe: the recipe's agent nuke_agent is not in agents.json");
    expect(message).toContain("agents.blender_agent.handoffs.2.recipe: no_artifact has no string parameter artifact_uri");
    expect(message).toContain("agents.blender_agent.handoffs.3.recipe: usd_stage_layout: colour is not a parameter of usd_stage_layout");
    expect(message).toContain("agents.blender_agent.handoffs.4.recipe: usd_stage_layout: frame_range: 1120-1001 runs backwards");
    // The same recipe twice would publish one event: the second is a duplicate of the first.
    expect(message).toContain("agents.usd_agent.handoffs.1.recipe: usd_agent already hands off with the recipe usd_stage_layout");
  });

  test("a recipe that needs a value the entry does not give is refused", () => {
    recipe("needs.yaml", {
      parameters: [
        '  show: { type: "string", required: true }',
        '  sequence: { type: "string", required: true }',
        '  shot: { type: "string", required: true }',
        '  artifact_uri: { type: "string", required: true }',
        '  department: { type: "string", required: true }',
        '  frame_range: { type: "int_pair" }',
      ].join("\n"),
    });
    expect(() => Handoffs.load(agentsWith([{ recipe: { path: "needs.yaml" } }]), dir)).toThrow(/department is required/);
    expect(Handoffs.load(agentsWith([{ recipe: { path: "needs.yaml", parameters: { department: "layout" } } }]), dir).of("blender_agent")).toHaveLength(1);
  });
});

describe("the event a handoff publishes", () => {
  const load = (parameters?: Record<string, unknown>, options?: RecipeOptions) => {
    const agents = agentsWith([{ recipe: { path: recipe("stage.yaml", options), ...(parameters === undefined ? {} : { parameters }) } }]);
    return Handoffs.load(agents, dir).of("blender_agent")[0]!;
  };
  const now = new Date("2026-12-09T03:00:07.512Z");

  test("is the recipe's event for the next agent, in the finished event's trace and shot", () => {
    const envelope = handoffEnvelope(load({ frame_range: [1001, 1060] }), finished(), now);
    expect(EventEnvelope.safeParse(envelope).success).toBe(true);
    expect(envelope).toMatchObject({
      topic: "blender.layout.published",
      timestamp: "2026-12-09T03:00:07Z",
      routing: { source_agent: "blender_agent", target_agent: "usd_agent", mode: "pubsub" },
      trace: { trace_id: "trc_sweep_sh010", parent_event_id: "evt_sweep_0001", hop_count: 1, max_hops: 5 },
      durability: {
        idempotency_key: expect.stringMatching(/^sh010:usd_stage_layout:usd:[0-9a-f]{16}:handoff$/),
        session_id: shotSessionId("usd", { show: "TEST_SHOW", sequence: "sq010", shot: "sh010" }),
        attempt: 1,
      },
      pipeline: { show: "TEST_SHOW", sequence: "sq010", shot: "sh010" },
      governance: {
        initiator: "schedule:blender_layout_sweep",
        auth_scope: ["usd:stage_write", "usd:validate"],
        requires_approval: false,
        routing_policy: "allow_cloud_escalation",
        content_flags: [],
      },
      payload: {
        recipe: "usd_stage_layout",
        parameters: {
          show: "TEST_SHOW",
          sequence: "sq010",
          shot: "sh010",
          artifact_uri: "shows://TEST_SHOW/sq010/sh010/layout/sh010_layout_v003.usd",
          department: "layout",
          frame_range: [1001, 1060],
        },
        validation_rules: ["asset_paths"],
      },
    });
    expect(String(envelope.payload.instructions)).toContain(
      "Stage shows://TEST_SHOW/sq010/sh010/layout/sh010_layout_v003.usd for TEST_SHOW/sq010/sh010 (layout), frames 1001-1060.",
    );
    expect(envelope.pipeline).not.toHaveProperty("workfile");
  });

  test("is keyed by the finished event: the same one again, and another for any other event", () => {
    const handoff = load();
    const first = handoffEnvelope(handoff, finished(), now);
    expect(first.event_id).toMatch(/^evt_[0-9a-f]{26}$/);
    const key = (overrides: Partial<FinishedEvent>) => handoffEnvelope(handoff, finished(overrides), now).durability.idempotency_key;
    // Published again (a retry, a host that died before recording): the bus drops the duplicate.
    const again = handoffEnvelope(handoff, finished(), new Date("2026-12-09T03:05:00Z"));
    expect(again.event_id).toBe(first.event_id);
    expect(again.durability.idempotency_key).toBe(first.durability.idempotency_key);
    // One finished event hands on once, whatever its retry exported.
    expect(key({ artifact_uri: "shows://TEST_SHOW/sq010/sh010/layout/sh010_layout_v004.usd" })).toBe(first.durability.idempotency_key);
    // The next night's sweep writes a file of the same name: it is handed on anew.
    expect(key({ idempotency_key: "sh010:layout:blender:2026-12-10:sweep" })).not.toBe(first.durability.idempotency_key);
    // sh010 of another sequence, with the same event key and file name, is not this one's duplicate.
    const other = { session_id: "pi_sess_blender_TEST_SHOW_sq020_sh010", sequence: "sq020" };
    expect(key(other)).not.toBe(first.durability.idempotency_key);
    expect(handoffEnvelope(handoff, finished(other), now).event_id).not.toBe(first.event_id);
  });

  test("never loosens the finished event's governance, and takes its scope from the recipe", () => {
    const open = load();
    const restricted = handoffEnvelope(open, finished({ routing_policy: "local_only", content_flags: ["nda"] }), now);
    expect(restricted.governance).toMatchObject({ routing_policy: "local_only", content_flags: ["nda"] });
    const strict = load(undefined, { routing_policy: "local_only", content_flags: '["unreleased_ip"]' });
    const both = handoffEnvelope(strict, finished({ content_flags: ["nda", "unreleased_ip"] }), now);
    expect(both.governance.routing_policy).toBe("local_only");
    expect([...both.governance.content_flags].sort()).toEqual(["nda", "unreleased_ip"]);
    expect(handoffEnvelope(strict, finished(), now).governance).toMatchObject({ routing_policy: "local_only", content_flags: ["unreleased_ip"] });
  });

  test("counts a hop, so a chain of handoffs ends at guardrail 1", () => {
    const last = handoffEnvelope(load(), finished({ hop_count: 5 }), now);
    // Past max_hops it still parses: the dispatcher reads it to dead-letter it.
    expect(last.trace).toMatchObject({ hop_count: 6, max_hops: 5 });
  });

  test("is refused for a shot whose session id could not name a file", () => {
    const handoff = load();
    expect(() => handoffEnvelope(handoff, finished({ shot: "sh 010" }), now)).toThrow(HandoffError);
    expect(() => handoffEnvelope(handoff, finished({ shot: "sh 010" }), now)).toThrow(/session id/);
  });
});
