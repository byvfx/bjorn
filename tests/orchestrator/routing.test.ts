// agents.json loading and multi-tier LLM routing (spec 5.6, 5.9, guardrail 5).
import { mkdtempSync, readFileSync, rmSync } from "node:fs";
import { createServer } from "node:http";
import type { AddressInfo } from "node:net";
import { tmpdir } from "node:os";
import { dirname, join } from "node:path";
import { AuditEntry } from "@vfx-harness/contracts";
import { afterEach, describe, expect, test } from "vitest";
import {
  Agents,
  AgentsConfigError,
  agentWorkfile,
  AuditLog,
  Handoffs,
  LlmRouter,
  ModelCatalogError,
  RoutingError,
  TriggerCounter,
  agentLlms,
  capTokens,
  createAgentModels,
  guardedModels,
} from "../../packages/orchestrator/src/index.ts";

const CONFIG = "packages/orchestrator/config/agents.json";
const config = () => JSON.parse(readFileSync(CONFIG, "utf8")) as { agents: Record<string, Record<string, unknown>> };

const dirs: string[] = [];
afterEach(() => {
  for (const dir of dirs.splice(0)) rmSync(dir, { recursive: true, force: true });
});

function audited(): { audit: AuditLog; lines: () => AuditEntry[] } {
  const dir = mkdtempSync(join(tmpdir(), "vfx-route-"));
  dirs.push(dir);
  const audit = new AuditLog({ dir });
  return {
    audit,
    lines: () => {
      try {
        return readFileSync(audit.path, "utf8")
          .trimEnd()
          .split("\n")
          .map((line) => AuditEntry.parse(JSON.parse(line)));
      } catch {
        return [];
      }
    },
  };
}

const open = { routing_policy: "allow_cloud_escalation", content_flags: [] } as const;
const localOnly = { routing_policy: "local_only", content_flags: [] } as const;
const flagged = { routing_policy: "allow_cloud_escalation", content_flags: ["gore"] } as const;

describe("agents.json", () => {
  test("the shipped config loads: five agents, one per dcc", () => {
    const agents = Agents.load(CONFIG);
    expect(agents.all().map((agent) => agent.dcc).sort()).toEqual(["blender", "comfyui", "houdini", "nuke", "usd"]);
    expect(agents.forDcc("nuke")?.name).toBe("nuke_agent");
    expect(agents.get("usd_agent")?.max_turns_per_event).toBe(12);
  });

  test("the shipped config's handoff and workfiles are ones the orchestrator starts with", () => {
    // What `pnpm orchestrator` does with the file at its start: a recipe path that is wrong, or a
    // recipe that disagrees with the file, stops it there.
    const agents = Agents.load(CONFIG);
    expect(() => Handoffs.load(agents, dirname(CONFIG))).not.toThrow();
    const shot = { show: "TEST_SHOW", sequence: "sq010", shot: "sh010" };
    expect(agentWorkfile(agents.get("blender_agent")!, shot)).toBe("shows://TEST_SHOW/sq010/sh010/layout/sh010_layout.blend");
    expect(agentWorkfile(agents.get("usd_agent")!, shot)).toBe("shows://TEST_SHOW/sq010/sh010/usd/sh010.usda");
  });

  test('a workfile template that is, or fills in to, "unset" is refused: it is the word for no workfile', () => {
    const entry = config().agents.usd_agent!;
    expect(() => Agents.from({ agents: { usd_agent: { ...entry, workfile: "unset" } } })).toThrow(/usd_agent\.workfile is "unset"/);
    const named = { show: "TEST_SHOW", sequence: "sq010", shot: "unset" };
    expect(() => agentWorkfile({ workfile: "{{shot}}" }, named)).toThrow(AgentsConfigError);
    expect(() => agentWorkfile({ workfile: "{{shot}}" }, named)).toThrow(/TEST_SHOW\/sq010\/unset/);
    // Only the whole path: the word inside one is a name like any other.
    expect(agentWorkfile({ workfile: "shows://{{show}}/{{shot}}/{{shot}}.usda" }, named)).toBe("shows://TEST_SHOW/unset/unset.usda");
  });

  test("an agent's workfile template names its workfile of a shot (ADR-033)", () => {
    const shot = { show: "TEST_SHOW", sequence: "sq010", shot: "sh010" };
    expect(agentWorkfile({ workfile: "shows://{{show}}/{{sequence}}/{{shot}}/layout/{{shot}}_layout.blend" }, shot)).toBe(
      "shows://TEST_SHOW/sq010/sh010/layout/sh010_layout.blend",
    );
    expect(agentWorkfile({ workfile: "Z:/lookdev/turntable.blend" }, shot)).toBe("Z:/lookdev/turntable.blend");
    expect(agentWorkfile({}, shot)).toBeUndefined();
    // A name is put in as it is, never read as a template again.
    expect(agentWorkfile({ workfile: "shows://{{show}}/{{shot}}.usda" }, { ...shot, show: "{{shot}}" })).toBe("shows://{{shot}}/sh010.usda");
    // The contract keeps any other placeholder out of agents.json.
    const data = config();
    data.agents.usd_agent = { ...data.agents.usd_agent, workfile: "shows://{{show}}/{{department}}/{{shot}}.usda" };
    expect(() => Agents.from(data)).toThrow(/usd_agent\.workfile/);
  });

  test("two agents for one dcc are refused (ADR-001)", () => {
    const data = config();
    data.agents.second_usd = { ...data.agents.usd_agent };
    expect(() => Agents.from(data)).toThrow(/usd_agent and second_usd both drive usd/);
  });

  test("a config the schema refuses is refused, naming where", () => {
    const data = config();
    delete data.agents.nuke_agent?.sidecar_cmd;
    expect(() => Agents.from(data)).toThrow(AgentsConfigError);
    expect(() => Agents.from({ agents: {} })).toThrow(/at least one agent/);
    expect(() => Agents.load(join(tmpdir(), "no-such-agents.json"))).toThrow(/cannot read/);
  });

  test("the model catalog holds every model the agents name, and refuses an unknown provider", () => {
    const agents = Agents.load(CONFIG);
    const models = createAgentModels(agents);
    for (const llm of agentLlms(agents)) expect(models.getModel(llm.provider, llm.model)).toBeDefined();
    // Only a local_vlm takes images; a text model is never handed one.
    const vlms = new Set(agents.all().flatMap((agent) => (agent.local_vlm ? [`${agent.local_vlm.provider}/${agent.local_vlm.model}`] : [])));
    expect(vlms.size).toBeGreaterThan(0);
    for (const llm of agentLlms(agents)) {
      const input = models.getModel(llm.provider, llm.model)?.input;
      expect(input).toEqual(vlms.has(`${llm.provider}/${llm.model}`) ? ["text", "image"] : ["text"]);
    }
    const data = config();
    (data.agents.usd_agent as Record<string, unknown>).primary_llm = { provider: "lmstudio", model: "x" };
    expect(() => createAgentModels(Agents.from(data))).toThrow(ModelCatalogError);
  });
});

describe("LlmRouter", () => {
  const agents = Agents.load(CONFIG);
  const usd = agents.get("usd_agent");
  if (usd === undefined) throw new Error("no usd_agent");
  const ctx = (governance: typeof open | typeof localOnly | typeof flagged) => ({
    agent: usd,
    governance,
    trace_id: "trc_route",
    session_id: "pi_sess_usd_sh010",
    event_id: "evt_route",
  });

  test("a turn starts on the primary model; a trigger the agent escalates on moves it to the cloud model", () => {
    const { audit, lines } = audited();
    const router = new LlmRouter({ audit });
    expect(router.start(ctx(open))).toEqual({ tier: "primary", llm: usd.primary_llm });
    expect(router.start(ctx(open), ["a2a_negotiation"])).toMatchObject({ tier: "escalation", llm: usd.escalation_llm });
    expect(router.escalate(ctx(open), "vram_oom")).toBeUndefined(); // not one of usd_agent's triggers
    expect(lines().map((line) => line.kind)).toEqual(["llm_escalation"]);
    expect(lines()[0]?.data).toMatchObject({ trigger: "a2a_negotiation", model: "openrouter/anthropic/claude-sonnet-4" });
  });

  test.each([
    ["local_only", localOnly],
    ["a content flag", flagged],
  ])("%s hard-blocks the escalation model, falls back to local_fallback_llm and logs it", (_name, governance) => {
    const { audit, lines } = audited();
    const router = new LlmRouter({ audit });
    const route = router.escalate(ctx(governance), "validation_retry_exceeded");
    expect(route).toEqual({ tier: "local_fallback", llm: usd.local_fallback_llm, trigger: "validation_retry_exceeded" });
    const [line] = lines();
    expect(line).toMatchObject({ kind: "cloud_escalation_blocked", level: "warn", trace_id: "trc_route", dcc: "usd" });
    expect(line?.data).toMatchObject({
      requested: "openrouter/anthropic/claude-sonnet-4",
      routed_to: "ollama/qwen2.5-coder:32b",
    });
    expect(lines().some((entry) => entry.kind === "llm_escalation")).toBe(false);
  });

  test("local_only never routes to a cloud model, even a misconfigured primary or fallback", () => {
    const { audit, lines } = audited();
    const router = new LlmRouter({ audit });
    const cloudPrimary = { ...usd, primary_llm: usd.escalation_llm };
    expect(router.start({ ...ctx(localOnly), agent: cloudPrimary })).toMatchObject({ tier: "local_fallback" });
    const allCloud = { ...cloudPrimary, local_fallback_llm: usd.escalation_llm };
    expect(() => router.start({ ...ctx(flagged), agent: allCloud })).toThrow(RoutingError);
    expect(lines().filter((line) => line.kind === "cloud_escalation_blocked")).toHaveLength(2);
  });

  test("a visual check runs on local_vlm, and on nothing else for a flagged shot", () => {
    const router = new LlmRouter();
    const nuke = agents.get("nuke_agent");
    if (nuke === undefined) throw new Error("no nuke_agent");
    expect(router.vision({ agent: nuke, governance: flagged })).toEqual({ tier: "local_vlm", llm: nuke.local_vlm });
    expect(() => router.vision({ agent: usd, governance: flagged })).toThrow(/no local_vlm/);
    const cloudVlm = { ...nuke, local_vlm: { provider: "openrouter", model: "some/vlm" } };
    expect(() => router.vision({ agent: cloudVlm, governance: flagged })).toThrow(/not a local model/);
  });

  test("TriggerCounter turns sidecar errors into escalate_on tokens, each once", () => {
    const counter = new TriggerCounter();
    expect(counter.record(-32001)).toEqual([]);
    expect(counter.record(-32001)).toEqual(["dcc_scene_error_twice"]);
    expect(counter.record(-32001)).toEqual([]);
    expect(counter.record(-32002)).toEqual([]);
    expect(counter.record(-32002)).toEqual(["validation_retry_exceeded"]);
    expect(counter.record(-32007)).toEqual(["vram_oom"]);
    expect(counter.record(-32008)).toEqual(["dependency_missing"]);
    expect(new TriggerCounter().record(-32001, "MISSING_AOV")).toEqual(["missing_aov_a2a"]);
  });

  test("capTokens holds every request to the agent's max_tokens_per_turn", () => {
    expect(capTokens({ model: "m" }, 8192)).toEqual({ model: "m", max_tokens: 8192 });
    expect(capTokens({ max_tokens: 100_000 }, 8192)).toEqual({ max_tokens: 8192 });
    expect(capTokens({ max_completion_tokens: 512 }, 8192)).toEqual({ max_completion_tokens: 512 });
    expect(capTokens("raw", 8192)).toBe("raw");
    // A model whose API takes max_completion_tokens gets its cap under that name.
    expect(capTokens({ model: "m" }, 8192, "max_completion_tokens")).toEqual({ model: "m", max_completion_tokens: 8192 });
  });
});

test("guardedModels refuses a request before its provider is connected to, and lets the others through as they are", async () => {
  // The provider the orchestrator uses, against a server of the test's own that counts what reaches it.
  const reached: string[] = [];
  const marks: unknown[] = [];
  const server = createServer((request, response) => {
    let body = "";
    request.on("data", (chunk) => (body += chunk));
    request.on("end", () => {
      reached.push((JSON.parse(body) as { model: string }).model);
      marks.push(request.headers["x-mark"]);
      response.writeHead(400, { "content-type": "application/json" }).end('{"error":{"message":"no model here"}}');
    });
  });
  let connections = 0;
  server.on("connection", () => (connections += 1));
  await new Promise<void>((done) => server.listen(0, "127.0.0.1", done));
  try {
    const settings = { baseUrl: `http://127.0.0.1:${(server.address() as AddressInfo).port}/v1`, contextWindow: 1000, maxTokens: 100 };
    const shipped = Agents.from(config());
    const catalog = createAgentModels(shipped, { ollama: settings, openrouter: settings });
    const asked: string[] = [];
    const models = guardedModels(catalog, async ({ provider, model }) => {
      asked.push(`${provider}/${model}`);
      if (provider !== "ollama") throw new RoutingError(`refused ${provider}`);
    });
    expect(models.getProviders().map((provider) => provider.id)).toEqual(catalog.getProviders().map((provider) => provider.id));
    const [cloud, local] = [models.getModels("openrouter")[0]!, models.getModels("ollama")[0]!];
    const context = { messages: [{ role: "user" as const, content: "a frame of a flagged shot", timestamp: 0 }] };
    for (const answer of [await models.streamSimple(cloud, context).result(), await models.completeSimple(cloud, context), await models.stream(cloud, context).result(), await models.complete(cloud, context)]) {
      expect(answer).toMatchObject({ stopReason: "error", errorMessage: "refused openrouter" });
    }
    expect(reached).toEqual([]);
    expect(connections).toBe(0);
    // A request let through is sent, with the caller's own last step on its headers kept.
    await models.streamSimple(local, context, { transformHeaders: (headers) => ({ ...headers, "x-mark": "the caller's" }) }).result();
    expect(reached).toEqual([local.id]);
    expect(connections).toBe(1);
    expect(marks).toEqual(["the caller's"]);
    expect(asked).toEqual([...Array(4).fill(`openrouter/${cloud.id}`), `ollama/${local.id}`]);
    // The check comes after the caller's step: what a person says while that one waits still holds.
    let cleared = true;
    const late = guardedModels(catalog, async () => {
      if (!cleared) throw new RoutingError("refused since");
    });
    const answer = await late.completeSimple(cloud, context, { transformHeaders: async (headers) => ((cleared = false), headers) });
    expect(answer).toMatchObject({ stopReason: "error", errorMessage: "refused since" });
    expect(reached).toEqual([local.id]);
  } finally {
    server.closeAllConnections();
    await new Promise((done) => server.close(done));
  }
});

test("the shipped config file is the spec's example", () => {
  // Spec 5.6 shows the whole file; a later edit to one should show up as a change to the other.
  const spec = readFileSync("docs/ARCHITECTURE_SPEC.md", "utf8");
  const block = spec.slice(spec.indexOf('{\n  "agents"'), spec.indexOf("```", spec.indexOf('{\n  "agents"')));
  expect(JSON.parse(block)).toEqual(config());
});
