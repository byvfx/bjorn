// The bjorn CLI without a bus (spec 5.8, 5.10, ADR-025): recipes read and resolved, the
// envelope `bjorn run` publishes, schedules.json entries that run a recipe, and the choice of
// approval request a decision answers.
import { spawnSync } from "node:child_process";
import { existsSync, mkdirSync, mkdtempSync, readFileSync, rmSync, symlinkSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { fileURLToPath } from "node:url";
import { EventEnvelope, type Recipe } from "@vfx-harness/contracts";
import { afterEach, describe, expect, test } from "vitest";
import {
  ApprovalError,
  askedById,
  chooseRequest,
  decidedInTime,
  describeRequest,
  openRequests,
  previewLine,
  previewPath,
  requestSummary,
} from "../../packages/cli/src/approve.ts";
import { type Io, USAGE, bjorn } from "../../packages/cli/src/cli.ts";
import { listRecipes, parameterLines, recipeLine } from "../../packages/cli/src/recipes.ts";
import { parseParams, recipeEnvelope } from "../../packages/cli/src/run.ts";
import { whereIs } from "../../packages/cli/src/where.ts";
import { replyLines, workersRequest } from "../../packages/cli/src/workers.ts";
import { addSchedule, entryFor, fireNow, nextFire, scheduleLine } from "../../packages/cli/src/schedule.ts";
import {
  RecipeError,
  ScheduleConfigError,
  type ScheduleEntry,
  checkRecipe,
  compileSchedules,
  envelopeFor,
  loadRecipe,
  loadSchedules,
  recipePayload,
  resolveParameters,
} from "../../packages/cron-bridge/src/index.ts";
import { Agents } from "../../packages/orchestrator/src/agents.ts";
import { type ApprovalSource, approvalDecision, approvalRequest } from "../../packages/orchestrator/src/approvals.ts";
import { PathResolver, currentPlatform } from "../../packages/orchestrator/src/path_map.ts";

const REPO = fileURLToPath(new URL("../../", import.meta.url));
const SLAPCOMP = join(REPO, "recipes", "nightly_slapcomp.yaml");
const NOW = new Date("2026-12-08T20:15:42Z");

const temporary: string[] = [];
const scratch = () => {
  const dir = mkdtempSync(join(tmpdir(), "harness-cli-"));
  temporary.push(dir);
  return dir;
};
afterEach(() => {
  for (const dir of temporary.splice(0)) rmSync(dir, { recursive: true, force: true });
});

const recipeError = (run: () => unknown): string => {
  try {
    run();
  } catch (error) {
    if (error instanceof RecipeError) return error.message;
    throw error;
  }
  throw new Error("no RecipeError");
};

function writeRecipe(dir: string, text: string, name = "r.yaml"): string {
  const path = join(dir, name);
  writeFileSync(path, text);
  return path;
}

describe("recipes (recipe.v1)", () => {
  test("the shipped recipe loads, and its parameters resolve with the frame range's default", () => {
    const recipe = loadRecipe(SLAPCOMP);
    expect(recipe).toMatchObject({ name: "nightly_slapcomp", target_agent: "nuke_agent", topic: "schedule.nuke.dailies_slapcomp" });
    expect(resolveParameters(recipe, { show: "TEST_SHOW", sequence: "sq010", shot: "sh010" })).toEqual({
      show: "TEST_SHOW",
      sequence: "sq010",
      shot: "sh010",
      frame_range: [1001, 1120],
    });
  });

  test("an int_pair is first-last, first,last or two integers, and never runs backwards", () => {
    const recipe = loadRecipe(SLAPCOMP);
    const base = { show: "S", sequence: "q", shot: "s" };
    expect(resolveParameters(recipe, { ...base, frame_range: "1001-1050" }).frame_range).toEqual([1001, 1050]);
    expect(resolveParameters(recipe, { ...base, frame_range: " 1, 24 " }).frame_range).toEqual([1, 24]);
    expect(resolveParameters(recipe, { ...base, frame_range: "-10--1" }).frame_range).toEqual([-10, -1]);
    expect(resolveParameters(recipe, { ...base, frame_range: [5, 5] }).frame_range).toEqual([5, 5]);
    expect(recipeError(() => resolveParameters(recipe, { ...base, frame_range: "1120-1001" }))).toContain("runs backwards");
    expect(recipeError(() => resolveParameters(recipe, { ...base, frame_range: "1001" }))).toContain("first-last");
    expect(recipeError(() => resolveParameters(recipe, { ...base, frame_range: [1, 2.5] }))).toContain("two integers");
    expect(recipeError(() => resolveParameters(recipe, { ...base, frame_range: [1, 2 ** 53] }))).toContain("two integers");
  });

  test("a required parameter, an unknown one and an empty string are refused, all at once", () => {
    const recipe = loadRecipe(SLAPCOMP);
    const message = recipeError(() => resolveParameters(recipe, { show: "", sequence: "q", colour: "red" }));
    expect(message).toContain("colour is not a parameter of nightly_slapcomp");
    expect(message).toContain("shot is required");
    expect(message).toContain("show is a string");
  });

  test("the payload is the recipe's name, its filled instructions, its parameters and rules", () => {
    const recipe = loadRecipe(SLAPCOMP);
    const values = resolveParameters(recipe, { show: "TEST_SHOW", sequence: "sq010", shot: "sh010" });
    const payload = recipePayload(recipe, values);
    expect(payload).toMatchObject({
      recipe: "nightly_slapcomp",
      parameters: { show: "TEST_SHOW", sequence: "sq010", shot: "sh010", frame_range: [1001, 1120] },
      validation_rules: ["expected_aovs", "missing_frames", "frame_range_match"],
    });
    expect(payload.instructions).toContain("Read nodes for TEST_SHOW/sq010/sh010,");
    expect(payload.instructions).not.toContain("{{");
  });

  test("instructions may name only the recipe's own parameters", () => {
    const document = { ...loadRecipe(SLAPCOMP), instructions: "Render {{shot}} at {{resolution}}." };
    expect(recipeError(() => checkRecipe(document, "x.yaml"))).toBe("x.yaml: instructions use {{resolution}}, which are not parameters");
  });

  test("YAML that is not plain data is refused: a tag, a key given twice, an alias bomb, a bad shape", () => {
    const dir = scratch();
    const good = readFileSync(SLAPCOMP, "utf8");
    const tagged = good.replace('description: "', 'description: !!js/function "');
    expect(recipeError(() => loadRecipe(writeRecipe(dir, tagged)))).toMatch(/not a plain YAML recipe: .*tag/i);
    expect(recipeError(() => loadRecipe(writeRecipe(dir, `${good}name: "again"\n`)))).toMatch(/not a plain YAML recipe: .*unique/i);
    let bomb = 'a: &a ["x","x","x","x","x","x","x","x","x","x"]\n';
    for (let level = 0, previous = "a"; level < 8; level++) {
      bomb += `b${level}: &b${level} [${Array(10).fill(`*${previous}`).join(",")}]\n`;
      previous = `b${level}`;
    }
    expect(recipeError(() => loadRecipe(writeRecipe(dir, bomb)))).toMatch(/not a plain YAML recipe: .*alias/i);
    expect(recipeError(() => loadRecipe(writeRecipe(dir, good.replace('target_agent: "nuke_agent"', 'target_agent: "Nuke Agent"'))))).toContain(
      "target_agent",
    );
    expect(recipeError(() => loadRecipe(join(dir, "missing.yaml")))).toContain("missing.yaml");
  });
});

describe("bjorn run", () => {
  const recipe = (): Recipe => loadRecipe(SLAPCOMP);
  const values = () => resolveParameters(recipe(), { show: "TEST_SHOW", sequence: "sq010", shot: "sh010" });

  test("the run is one envelope: the CLI as source, cli:<user> as initiator, the recipe's governance", () => {
    const envelope = recipeEnvelope(recipe(), values(), { dcc: "nuke", user: "brandon", now: NOW, runId: "0123456789abcdef0123456789" });
    expect(EventEnvelope.safeParse(envelope).success).toBe(true);
    expect(envelope).toMatchObject({
      event_id: "evt_0123456789abcdef0123456789",
      topic: "schedule.nuke.dailies_slapcomp",
      timestamp: "2026-12-08T20:15:42Z",
      routing: { source_agent: "harness_cli", target_agent: "nuke_agent", mode: "pubsub" },
      trace: { trace_id: "trc_nightly_slapcomp_TEST_SHOW_sq010_sh010_20261208T201542Z_012345", hop_count: 0 },
      durability: {
        idempotency_key: "sh010:nightly_slapcomp:nuke:0123456789abcdef0123456789:run",
        session_id: "pi_sess_nuke_TEST_SHOW_sq010_sh010",
        attempt: 1,
      },
      pipeline: { show: "TEST_SHOW", sequence: "sq010", shot: "sh010" },
      governance: {
        initiator: "cli:brandon",
        auth_scope: ["nuke:read_update", "nuke:preview_render"],
        requires_approval: true,
        routing_policy: "allow_cloud_escalation",
        content_flags: [],
      },
      payload: { recipe: "nightly_slapcomp", parameters: { frame_range: [1001, 1120] } },
    });
  });

  test("--workfile names the file the session works in from this run on (ADR-033)", () => {
    const options = { dcc: "nuke" as const, user: "u", now: NOW };
    expect(recipeEnvelope(recipe(), values(), options).pipeline).not.toHaveProperty("workfile");
    const comp = "shows://TEST_SHOW/sq010/sh010/comp/sh010_comp_v004.nk";
    expect(recipeEnvelope(recipe(), values(), { ...options, workfile: comp }).pipeline.workfile).toBe(comp);
    // An empty one names no file: the envelope refuses it, and the run says where.
    expect(recipeError(() => recipeEnvelope(recipe(), values(), { ...options, workfile: "" }))).toContain("pipeline.workfile");
    // Nor is the state's own word for "none" a file: the host would open the agent's own instead.
    expect(recipeError(() => recipeEnvelope(recipe(), values(), { ...options, workfile: "unset" }))).toContain("without a workfile");
    expect(USAGE).toContain("[--workfile <uri>]");
  });

  test("two runs are two events; --session names another session", () => {
    const a = recipeEnvelope(recipe(), values(), { dcc: "nuke", user: "u", now: NOW });
    const b = recipeEnvelope(recipe(), values(), { dcc: "nuke", user: "u", now: NOW, session: "pi_sess_nuke_sh010_lookdev" });
    expect(a.event_id).not.toBe(b.event_id);
    expect(a.durability.idempotency_key).not.toBe(b.durability.idempotency_key);
    expect(a.trace.trace_id).not.toBe(b.trace.trace_id);
    expect(b.durability.session_id).toBe("pi_sess_nuke_sh010_lookdev");
    // A session id the orchestrator could not store is refused here, in one line.
    const spaced = resolveParameters(recipe(), { show: "TEST SHOW", sequence: "sq010", shot: "sh010" });
    expect(recipeError(() => recipeEnvelope(recipe(), spaced, { dcc: "nuke", user: "u", now: NOW }))).toContain('session id "pi_sess_nuke_TEST SHOW_sq010_sh010"');
    expect(recipeEnvelope(recipe(), spaced, { dcc: "nuke", user: "u", now: NOW, session: "pi_sess_nuke_test_show" }).durability.session_id).toBe("pi_sess_nuke_test_show");
    // sh010 of another show is another session.
    const other = recipeEnvelope(recipe(), resolveParameters(recipe(), { show: "OTHER", sequence: "sq020", shot: "sh010" }), { dcc: "nuke", user: "u", now: NOW });
    expect(other.durability.session_id).toBe("pi_sess_nuke_OTHER_sq020_sh010");
    expect(other.durability.session_id).not.toBe(a.durability.session_id);
  });

  test("a recipe that does not declare show, sequence and shot cannot be run", () => {
    const narrow = { ...recipe(), parameters: { shot: { type: "string" as const, required: true } }, instructions: "Check {{shot}}." };
    expect(recipeError(() => recipeEnvelope(narrow, { shot: "sh010" }, { dcc: "nuke", user: "u", now: NOW }))).toContain(
      "a run needs show, sequence",
    );
  });

  test("--param pairs: name=value, the value may hold '=', a name only once", () => {
    expect(parseParams(["shot=sh010", "note=a=b"])).toEqual({ shot: "sh010", note: "a=b" });
    expect(recipeError(() => parseParams(["shot"]))).toContain("name=value");
    expect(recipeError(() => parseParams(["=x"]))).toContain("name=value");
    expect(recipeError(() => parseParams(["shot=a", "shot=b"]))).toContain("given twice");
  });
});

describe("scheduled recipes (schedules.json `recipe`)", () => {
  function scheduleEntry(overrides: Partial<ScheduleEntry> = {}): ScheduleEntry {
    return {
      id: "slapcomp",
      cron: "0 2 * * *",
      timezone: "America/Los_Angeles",
      overlap_policy: "skip",
      topic: "schedule.nuke.dailies_slapcomp",
      target_agent: "nuke_agent",
      session_template: "pi_sess_nuke_{{shot}}",
      idempotency_template: "{{shot}}:{{schedule_id}}:{{fire_iso_day}}",
      auth_scope: ["nuke:preview_render", "nuke:read_update"],
      requires_approval: true,
      targets: [{ show: "TEST_SHOW", sequence: "sq010", shot: "sh010" }],
      recipe: { path: "recipes/nightly_slapcomp.yaml", parameters: { frame_range: "1001-1060" } },
      ...overrides,
    };
  }
  const problems = (entry: ScheduleEntry): string[] => {
    try {
      compileSchedules({ schedules: [entry] }, "schedules.json", REPO);
    } catch (error) {
      if (error instanceof ScheduleConfigError) return [...error.problems];
      throw error;
    }
    return [];
  };

  test("a tick carries what `bjorn run` would, for each target's shot", () => {
    const [schedule] = compileSchedules({ schedules: [scheduleEntry()] }, "schedules.json", REPO);
    expect(schedule?.definition?.name).toBe("nightly_slapcomp");
    const envelope = envelopeFor({ schedule: schedule!, target: schedule!.targets[0]!, fireTimeMs: Date.parse("2026-12-08T10:00:00Z") });
    const recipe = loadRecipe(SLAPCOMP);
    const values = resolveParameters(recipe, { show: "TEST_SHOW", sequence: "sq010", shot: "sh010", frame_range: "1001-1060" });
    expect(envelope.payload).toEqual(recipePayload(recipe, values));
    expect(envelope.governance.initiator).toBe("schedule:slapcomp");
  });

  test("the entry must agree with its recipe, and show, sequence and shot come from the target", () => {
    expect(problems(scheduleEntry({ topic: "schedule.nuke.other" }))).toEqual([
      "schedules.0 (slapcomp).topic: the recipe's topic is schedule.nuke.dailies_slapcomp",
    ]);
    expect(problems(scheduleEntry({ target_agent: "usd_agent" }))[0]).toContain("the recipe's agent is nuke_agent");
    expect(problems(scheduleEntry({ requires_approval: false }))[0]).toContain("the recipe says true");
    expect(problems(scheduleEntry({ auth_scope: ["nuke:read_update"] }))[0]).toContain("auth_scope");
    // A target whose session id could not name the session's files: refused when loaded.
    const spaced = scheduleEntry({ session_template: "pi_sess_nuke_{{show}}_{{shot}}", targets: [{ show: "TEST SHOW", sequence: "sq010", shot: "sh010" }] });
    expect(problems(spaced)).toEqual([
      'slapcomp (nuke_agent on TEST SHOW/sq010/sh010) renders the session id "pi_sess_nuke_TEST SHOW_sh010": use only letters, digits, _ . -',
    ]);
    expect(problems(scheduleEntry({ recipe: { path: "recipes/nightly_slapcomp.yaml", parameters: { shot: "sh020" } } }))[0]).toContain(
      "shot come from each target",
    );
    expect(problems(scheduleEntry({ recipe: { path: "recipes/nightly_slapcomp.yaml", parameters: { frame_range: "9-1" } } }))[0]).toContain(
      "runs backwards",
    );
    expect(problems(scheduleEntry({ recipe: { path: "recipes/none.yaml" } }))[0]).toContain("schedules.0 (slapcomp).recipe:");
  });

  test("a target's routing and flags join the recipe's: local_only wins, flags add up", () => {
    const dir = scratch();
    const text = readFileSync(SLAPCOMP, "utf8").replace("content_flags: []", 'content_flags: ["client_nda"]');
    writeRecipe(dir, text, "flagged.yaml");
    const [schedule] = compileSchedules(
      {
        schedules: [
          scheduleEntry({
            recipe: { path: "flagged.yaml" },
            targets: [{ show: "S", sequence: "q", shot: "a", routing_policy: "local_only", content_flags: ["unreleased_ip", "client_nda"] }],
          }),
        ],
      },
      "schedules.json",
      dir,
    );
    const envelope = envelopeFor({ schedule: schedule!, target: schedule!.targets[0]!, fireTimeMs: Date.parse("2026-12-08T10:00:00Z") });
    expect(envelope.governance.routing_policy).toBe("local_only");
    expect(envelope.governance.content_flags).toEqual(["client_nda", "unreleased_ip"]);
  });

  test("schedule add writes an entry the bridge loads, and refuses one it would not", () => {
    const dir = scratch();
    const schedulesPath = join(dir, "schedules.json");
    // The shipped file in its own layout, its recipe paths made absolute so they still resolve from the copy.
    const shipped = readFileSync(join(REPO, "packages", "cron-bridge", "schedules.json"), "utf8");
    const recipes = join(REPO, "recipes").replaceAll("\\", "/");
    expect(shipped).toContain('"../../recipes/nightly_slapcomp.yaml"');
    writeFileSync(schedulesPath, shipped.replaceAll('"../../recipes/', `"${recipes}/`));
    const before = readFileSync(schedulesPath, "utf8");
    const options = {
      recipe: loadRecipe(SLAPCOMP),
      recipePath: SLAPCOMP,
      dcc: "nuke" as const,
      cron: "30 22 * * 1-5",
      timezone: "Europe/London",
      overlap: "skip" as const,
      // sh010 of a second show beside the first: its own session and key, not a collision.
      targets: ["TEST_SHOW/sq010/sh010", "TEST_SHOW/sq010/sh020", "OTHER/sq020/sh010"],
      parameters: { frame_range: "1001-1100" },
    };
    const entry = entryFor(options, schedulesPath);
    // Relative to the schedules file with forward slashes (absolute when they are on two drives).
    expect(entry.recipe?.path).toMatch(/recipes\/nightly_slapcomp\.yaml$/);
    expect(entry.recipe?.path).not.toContain("\\");
    const schedules = addSchedule(schedulesPath, entry);
    // The other entries keep their layout: the file is the old text up to its last entry, then the new one.
    const written = readFileSync(schedulesPath, "utf8");
    const lastEntryEnd = before.lastIndexOf("}", before.lastIndexOf("]")) + 1;
    expect(written.slice(0, lastEntryEnd)).toBe(before.slice(0, lastEntryEnd));
    expect(written.slice(lastEntryEnd)).toMatch(/^,\n {4}\{\n {6}"id": "nightly_slapcomp",/);
    expect(written.endsWith("    }\n  ]\n}\n")).toBe(true);
    const added = loadSchedules(schedulesPath).find((schedule) => schedule.id === "nightly_slapcomp");
    expect(added?.definition?.name).toBe("nightly_slapcomp");
    expect(schedules).toHaveLength(loadSchedules(schedulesPath).length);
    expect(scheduleLine(added!, NOW)).toContain("recipe ");
    expect(new Date(nextFire(added!, NOW)!).toISOString()).toBe("2026-12-08T22:30:00.000Z");

    // run-now: the current minute's envelopes, one per target, the bridge's own keys.
    const envelopes = fireNow(added!, NOW);
    expect(envelopes.map((envelope) => envelope.durability.idempotency_key)).toEqual([
      "sh010:TEST_SHOW_sq010:nightly_slapcomp:2026-12-08T20:15",
      "sh020:TEST_SHOW_sq010:nightly_slapcomp:2026-12-08T20:15",
      "sh010:OTHER_sq020:nightly_slapcomp:2026-12-08T20:15",
    ]);
    expect(envelopes.map((envelope) => envelope.durability.session_id)).toEqual([
      "pi_sess_nuke_TEST_SHOW_sq010_sh010",
      "pi_sess_nuke_TEST_SHOW_sq010_sh020",
      "pi_sess_nuke_OTHER_sq020_sh010",
    ]);
    expect(envelopes[1]?.payload.instructions).toContain("TEST_SHOW/sq010/sh020");

    // The same id again, or show as a --param: nothing written.
    const after = readFileSync(schedulesPath, "utf8");
    expect(() => addSchedule(schedulesPath, entry)).toThrow(/the id is used twice/);
    expect(() => entryFor({ ...options, parameters: { shot: "x" } }, schedulesPath)).toThrow(/come from --target/);
    expect(() => entryFor({ ...options, targets: ["TEST_SHOW/sh010"] }, schedulesPath)).toThrow(/show\/sequence\/shot/);
    expect(readFileSync(schedulesPath, "utf8")).toBe(after);
    expect(after).not.toBe(before);

    // A file that is missing or not JSON is a ScheduleConfigError (one line, exit 2), not a stack.
    expect(() => addSchedule(join(dir, "none.json"), entry)).toThrow(ScheduleConfigError);
    writeFileSync(join(dir, "broken.json"), "{ not json");
    expect(() => addSchedule(join(dir, "broken.json"), entry)).toThrow(ScheduleConfigError);
    writeFileSync(join(dir, "null.json"), "null");
    expect(() => addSchedule(join(dir, "null.json"), entry)).toThrow(/schedules: not a list/);
  });
});

describe("bjorn approve / reject: which request a decision answers", () => {
  const source = (approval: string, trace: string, expires = "2026-12-09T20:00:00Z", flags: string[] = []): ApprovalSource => ({
    approval_id: approval,
    agent: "nuke_agent",
    parent_event_id: "evt_1",
    trace_id: trace,
    hop_count: 0,
    max_hops: 5,
    session_id: "pi_sess_nuke_sh010",
    max_attempts: 3,
    backoff_ms: 5000,
    ttl_sec: 3600,
    pipeline: { show: "TEST_SHOW", sequence: "sq010", shot: "sh010" },
    governance: {
      initiator: "cli:u",
      auth_scope: ["nuke:preview_render"],
      requires_approval: true,
      routing_policy: "allow_cloud_escalation",
      content_flags: flags,
    },
    action_summary: "render /Write1 (1001-1120)",
    preview_uri: null,
    expires_at: expires,
  });
  const request = (approval: string, trace: string, expires?: string, flags?: string[]) =>
    approvalRequest(source(approval, trace, expires, flags), NOW);

  test("the trace's one open request; decided, expired and other traces' are passed over", () => {
    const decided = request("apr_decided", "trc_a");
    const envelopes = [
      decided,
      request("apr_open", "trc_a"),
      request("apr_old", "trc_a", "2026-12-08T20:00:00Z"),
      request("apr_other", "trc_b"),
      approvalDecision(decided, "approved", "cli:u", null, NOW),
      request("apr_open", "trc_a"), // asked again on a replay: still one request
    ];
    expect(openRequests(envelopes, NOW).map((r) => r.payload.approval_id)).toEqual(["apr_open", "apr_other"]);
    expect(chooseRequest(envelopes, "trc_a", NOW).payload.approval_id).toBe("apr_open");
    expect(() => chooseRequest(envelopes, "trc_a", NOW, "apr_decided")).toThrow("apr_decided is decided already or has expired");
    expect(() => chooseRequest(envelopes, "trc_a", NOW, "apr_nope")).toThrow("no approval request apr_nope for trace trc_a");
    expect(() => chooseRequest(envelopes, "trc_c", NOW)).toThrow("no approval request for trace trc_c");
    expect(() => chooseRequest([decided, envelopes[4]!], "trc_a", NOW)).toThrow("decided already, or expired");
  });

  test("a decision answers the request before it on the stream, not one asked since with its id", () => {
    const first = request("apr_again", "trc_a");
    const answeredOff = approvalDecision(first, "approved", "cli:u", null, NOW);
    // The first request aged off the stream; its decision is still there, then the id is asked again.
    const again = request("apr_again", "trc_a");
    expect(openRequests([answeredOff, again], NOW)).toEqual([again]);
    expect(chooseRequest([answeredOff, again], "trc_a", NOW)).toBe(again);
  });

  test("a request asked again with a new expiry once the first ran out undecided is the open one", () => {
    const first = request("apr_again", "trc_a", "2026-12-08T10:00:00Z");
    const renewed = approvalRequest(source("apr_again", "trc_a", "2026-12-09T12:00:00Z"), new Date("2026-12-08T12:00:00Z"));
    const now = new Date("2026-12-08T13:00:00Z");
    expect(openRequests([first, renewed], now)).toEqual([renewed]);
    const answer = approvalDecision(chooseRequest([first, renewed], "trc_a", now, "apr_again"), "approved", "cli:u", null, now);
    expect(askedById([first, renewed, answer]).get("apr_again")).toEqual({ request: renewed, decision: answer });
    expect(openRequests([first, renewed, answer], now)).toEqual([]);
    // One decided in time stands, though the host asked again before it had the decision.
    const intime = approvalDecision(first, "approved", "cli:u", null, new Date("2026-12-08T09:00:00Z"));
    expect(openRequests([first, intime, renewed], now)).toEqual([]);
    expect([...decidedInTime([first, intime, renewed])]).toEqual(["apr_again"]);
  });

  test("a trace with two open requests needs --approval", () => {
    const envelopes = [request("apr_1", "trc_a"), request("apr_2", "trc_a", undefined, ["client_nda"])];
    expect(() => chooseRequest(envelopes, "trc_a", NOW)).toThrow(ApprovalError);
    expect(() => chooseRequest(envelopes, "trc_a", NOW)).toThrow(/2 open requests; name one with --approval/);
    expect(chooseRequest(envelopes, "trc_a", NOW, "apr_2").payload.approval_id).toBe("apr_2");
    expect(describeRequest(envelopes[1]!)).toBe(
      "apr_2  trc_a  nuke_agent on TEST_SHOW/sq010/sh010: render /Write1 (1001-1120) (expires 2026-12-09T20:00:00Z) [content: client_nda]",
    );
  });

  test("a request's preview is listed where a person can open it; a request without one lists none", () => {
    const withPreview = (preview: string | null, flags: string[] = []) =>
      approvalRequest({ ...source("apr_p", "trc_p", undefined, flags), preview_uri: preview }, NOW);
    // None rendered (the gate's `null`): no line, and the document says so.
    const none = withPreview(null);
    expect(previewLine(none)).toBeUndefined();
    expect(requestSummary(none)).toMatchObject({ approval_id: "apr_p", preview_uri: null });
    expect(requestSummary(none)).not.toHaveProperty("preview_path");

    // A file in the sidecar's scratch dir, as the Nuke worker names its slapcomp: listed as it is.
    const scratchFile = "C:/BjornLive/scratch/pi_sess_nuke_SYNTH_s000_sh000_1a2b3c4d/slapcomp/out_0f9e8d7c/out.mov";
    const inScratch = withPreview(scratchFile);
    expect(previewLine(inScratch)).toBe(`preview: ${scratchFile}`);
    expect(requestSummary(inScratch)).toMatchObject({ preview_uri: scratchFile });
    expect(requestSummary(inScratch)).not.toHaveProperty("preview_path");

    // A logical URI is this machine's path once the path map mounts its root, and stays the URI
    // with no map, with one that has no such root, and with a root not mounted on this platform.
    const uri = "shows://TEST_SHOW/sq010/sh010/preview/sh010_slapcomp_v004.mp4";
    const logical = withPreview(uri);
    const mounted = new PathResolver({ roots: { shows: { [currentPlatform()]: "/mnt/shows" } } });
    const elsewhere = new PathResolver({ roots: { plates: { [currentPlatform()]: "/mnt/plates" } } });
    const other = currentPlatform() === "win32" ? "linux" : "win32";
    const notHere = new PathResolver({ roots: { shows: { [other]: "/mnt/shows" } } });
    const path = "/mnt/shows/TEST_SHOW/sq010/sh010/preview/sh010_slapcomp_v004.mp4";
    expect(previewPath(logical, mounted)).toBe(path);
    expect(previewLine(logical, mounted)).toBe(`preview: ${path}`);
    expect(requestSummary(logical, mounted)).toMatchObject({ preview_uri: uri, preview_path: path });
    for (const resolver of [undefined, elsewhere, notHere]) {
      expect(previewPath(logical, resolver)).toBeUndefined();
      expect(previewLine(logical, resolver)).toBe(`preview: ${uri}`);
      expect(requestSummary(logical, resolver)).not.toHaveProperty("preview_path");
    }

    // The CLI is a local review path (3.2): a flagged shot's preview is listed too, with its flags.
    const flagged = withPreview(scratchFile, ["client_nda"]);
    expect(describeRequest(flagged)).toContain("[content: client_nda]");
    expect(previewLine(flagged)).toBe(`preview: ${scratchFile}`);

    // The name is a sidecar's, and a request is whatever is on the bus: it stays one line.
    expect(previewLine(withPreview("/scratch/out.mov\napr_fake  trc_fake  approved"))).toBe("preview: /scratch/out.mov\\napr_fake  trc_fake  approved");
  });
});

describe("the bjorn command", () => {
  function io(env: Record<string, string> = {}) {
    const out: string[] = [];
    const err: string[] = [];
    const value: Io = { out: (line) => out.push(line), err: (line) => err.push(line), env, now: () => NOW };
    return { io: value, out, err };
  }

  test("no command, an unknown one, or an unknown flag: the usage and exit 2", async () => {
    for (const argv of [[], ["frobnicate"], ["run", "--nope"], ["schedule", "teleport"], ["run"]]) {
      const { io: streams, err } = io();
      expect(await bjorn(argv, streams)).toBe(2);
      expect(err.join("\n")).toContain("usage:");
    }
    const { io: streams, out } = io();
    expect(await bjorn(["--help"], streams)).toBe(0);
    expect(out.join("\n")).toContain("bjorn approve");
  });

  test("an old HARNESS_ variable is not read, and says so: the default is used and BJORN_ named (ADR-047)", async () => {
    const stale = io({ HARNESS_PATH_MAP: "/nowhere/path_map.json", HARNESS_USER: "old" });
    expect(await bjorn(["schedule", "list"], stale.io)).toBe(0);
    expect(stale.err).toEqual([
      "bjorn: warning: HARNESS_PATH_MAP is no longer read: set BJORN_PATH_MAP (ADR-047)",
      "bjorn: warning: HARNESS_USER is no longer read: set BJORN_USER (ADR-047)",
    ]);
    const current = io({ BJORN_USER: "new" });
    expect(await bjorn(["schedule", "list"], current.io)).toBe(0);
    expect(current.err).toEqual([]);
  });

  test("schedule list reads schedules.json; a recipe it cannot read is one line and exit 2", async () => {
    const { io: streams, out } = io();
    expect(await bjorn(["schedule", "list"], streams)).toBe(0);
    expect(out.length).toBeGreaterThan(0);
    expect(out.every((line) => /next /.test(line))).toBe(true);
    const bad = io();
    expect(await bjorn(["run", "--recipe", join(REPO, "recipes", "none.yaml")], bad.io)).toBe(2);
    expect(bad.err).toHaveLength(1);
    expect(bad.err[0]).toMatch(/^bjorn: .*none\.yaml/);
  });

  test("a bus it cannot reach is one line, exit 2, with the password hidden", async () => {
    const { io: streams, err } = io({ NATS_URL: "nats://user:s3cret@127.0.0.1:1", BJORN_USER: "tester" });
    const argv = ["run", "--recipe", SLAPCOMP, "--param", "show=TEST_SHOW", "--param", "sequence=sq010", "--param", "shot=sh010"];
    expect(await bjorn(argv, streams)).toBe(2);
    expect(err.join("\n")).toContain("NATS is not reachable at nats://***@127.0.0.1:1");
    expect(err.join("\n")).not.toContain("s3cret");
  });

  test("a relative path means the folder the command was typed in (pnpm's INIT_CWD), not the repo root", async () => {
    // A missing recipe names the path it looked for: resolved from INIT_CWD.
    const dir = scratch();
    const { io: streams, err } = io({ INIT_CWD: dir });
    expect(await bjorn(["run", "--recipe", "mine.yaml"], streams)).toBe(2);
    expect(err[0]).toContain(join(dir, "mine.yaml"));
    const listed = io({ INIT_CWD: join(REPO, "packages", "cron-bridge") });
    expect(await bjorn(["schedule", "list", "--schedules", "schedules.json"], listed.io)).toBe(0);
    expect(listed.out.some((line) => line.startsWith("morning_nuke_slapcomp"))).toBe(true);
  });

  test("--approval without a trace id is refused, not taken as a list", async () => {
    const { io: streams, err } = io();
    expect(await bjorn(["approve", "--approval", "apr_x"], streams)).toBe(2);
    expect(err[0]).toBe("bjorn: --approval goes with a trace id");
  });

  test("sessions list in an empty folder says so", async () => {
    const dir = scratch();
    const { io: streams, out } = io();
    expect(await bjorn(["sessions", "list", "--sessions", dir], streams)).toBe(0);
    expect(out).toEqual([`no sessions in ${dir}`]);
    const missing = io();
    expect(await bjorn(["sessions", "inspect", "pi_sess_nuke_sh010", "--sessions", dir], missing.io)).toBe(2);
    expect(missing.err[0]).toContain("no session pi_sess_nuke_sh010");
  });

  test("workers: a restart needs a dcc and one --target, and a bad verb, dcc or target is refused before the bus", async () => {
    // NATS_URL points nowhere: each of these is refused before the CLI connects.
    const env = { NATS_URL: "nats://127.0.0.1:1", BJORN_USER: "tester" };
    const cases: [string[], string][] = [
      [["workers", "restart", "usd"], "bjorn: workers restart needs a dcc and --target show/sequence/shot"],
      [["workers", "restart", "--target", "TEST_SHOW/sq010/sh010"], "bjorn: workers restart needs a dcc and --target show/sequence/shot"],
      [["workers", "reboot"], "bjorn: workers reboot: status, ping or restart"],
      [["workers", "status", "--session", ""], 'bjorn: workers --session "": a session id holds only letters, digits, _ . -'],
      [["workers", "ping", "--session", "a/b"], 'bjorn: workers --session "a/b": a session id holds only letters, digits, _ . -'],
      [["workers", "status", "maya"], "bjorn: workers: maya is not a dcc (houdini, blender, nuke, usd, comfyui)"],
      [["workers", "status", "--target", "TEST_SHOW/sh010"], "bjorn: --target TEST_SHOW/sh010: write it as show/sequence/shot"],
      [["workers", "ping", "--target", "a/b/c", "--target", "d/e/f"], "bjorn: workers takes one --target"],
    ];
    for (const [argv, message] of cases) {
      const { io: streams, err } = io(env);
      expect(await bjorn(argv, streams)).toBe(2);
      expect(err[0]).toBe(message);
    }
  });
});

describe("bjorn workers' lines", () => {
  const sidecar = { endpoint: "tcp://127.0.0.1:9400", pid: 4242, status: "warm", last_ping_at: "2026-12-08T10:00:00Z" } as const;
  const base = { spec_version: "1.0", request_id: `ctl_${"a".repeat(26)}`, orchestrator: "host:7", target: { show: "S", sequence: "q", shot: "h" } } as const;

  test("one line per worker per orchestrator, with its ping; an error is one line with its reason", () => {
    expect(
      replyLines({
        ...base,
        workers: [
          { dcc: "usd", session_id: "pi_sess_usd_S_q_h", sidecar, halted: false, crashes: 0, ping: { ok: true, ms: 3 } },
          { dcc: "nuke", session_id: "nuke_alt", sidecar: { ...sidecar, pid: null, status: "crashed" }, halted: true, crashes: 5, ping: { ok: false, detail: "NOT_RUNNING" } },
        ],
      }),
    ).toEqual([
      "S/q/h (host:7) usd (pi_sess_usd_S_q_h): warm, pid 4242, last ping 2026-12-08T10:00:00Z, ping ok in 3 ms",
      "S/q/h (host:7) nuke (nuke_alt): HALTED, last ping 2026-12-08T10:00:00Z, 5 crashes in the window, ping failed: NOT_RUNNING",
    ]);
    expect(replyLines({ ...base, error: { code: -32602, message: "INVALID_PARAMS", data: { detail: "NO_SUCH_WORKER" } } })).toEqual([
      "S/q/h (host:7): INVALID_PARAMS NO_SUCH_WORKER",
    ]);
    expect(replyLines({ ...base, workers: [] })).toEqual(["S/q/h (host:7): no sidecars"]);
  });

  test("the request names the verb, a fresh ctl_ id and cli:<user>; restart's dcc and target go with it", () => {
    const first = workersRequest("status", "tester");
    expect(first).toEqual({ spec_version: "1.0", verb: "status", request_id: expect.stringMatching(/^ctl_[0-9a-f]{26}$/), initiator: "cli:tester" });
    expect(workersRequest("status", "tester").request_id).not.toBe(first.request_id);
    expect(workersRequest("restart", "tester", "usd", { show: "S", sequence: "q", shot: "h" })).toMatchObject({ dcc: "usd", target: { show: "S" } });
    expect(workersRequest("ping", "tester", undefined, undefined, "pi_sess_usd_alt")).toMatchObject({ verb: "ping", session_id: "pi_sess_usd_alt" });
    expect(workersRequest("status", "tester")).not.toHaveProperty("session_id");
    expect(() => workersRequest("restart", "tester", "usd")).toThrow();
    // Asked through a panel (ADR-040): the same request, signed with what it came through.
    expect(workersRequest("status", "tester", undefined, undefined, undefined, "cockpit").initiator).toBe("cockpit:tester");
  });
});

describe("bjorn where: the shot a file is an agent's workfile of (ADR-040)", () => {
  const llm = { provider: "ollama", model: "m" };
  const agent = (dcc: string, workfile?: string) => ({
    dcc,
    primary_llm: llm,
    local_fallback_llm: llm,
    escalation_llm: llm,
    escalate_on: [],
    max_tokens_per_turn: 1024,
    max_turns_per_event: 4,
    sidecar_cmd: ["x"],
    ...(workfile === undefined ? {} : { workfile }),
  });
  const agents = Agents.from({
    agents: {
      blender_agent: agent("blender", "shows://{{show}}/{{sequence}}/{{shot}}/layout/{{shot}}_layout.blend"),
      usd_agent: agent("usd", "shows://{{show}}/{{sequence}}/{{shot}}/usd/{{shot}}.usda"),
      nuke_agent: agent("nuke"),
      houdini_agent: agent("houdini", "/mnt/fx/{{show}}/{{sequence}}/{{shot}}/fx.hip"),
      comfyui_agent: agent("comfyui", "shows://{{show}}/graphs/{{shot}}.json"),
    },
  }).all();
  const map = { roots: { shows: { win32: "Z:/Shows", linux: "/mnt/shows" } } };
  const linux = new PathResolver(map, "linux");
  const win32 = new PathResolver(map, "win32");

  test("the file names the agent, the shot and the agent's own session of it", () => {
    expect(whereIs("/mnt/shows/SYNTH/s000/sh000/layout/sh000_layout.blend", agents, linux)).toEqual([
      {
        agent: "blender_agent",
        dcc: "blender",
        show: "SYNTH",
        sequence: "s000",
        shot: "sh000",
        workfile: "shows://SYNTH/s000/sh000/layout/sh000_layout.blend",
        session_id: "pi_sess_blender_SYNTH_s000_sh000",
      },
    ]);
    expect(whereIs("/mnt/shows/SYNTH/s000/sh000/usd/sh000.usda", agents, linux)).toMatchObject([{ agent: "usd_agent", shot: "sh000" }]);
    // A template that is a host path is held against the path itself.
    expect(whereIs("/mnt/fx/SYNTH/s000/sh000/fx.hip", agents, linux)).toMatchObject([{ agent: "houdini_agent", workfile: "/mnt/fx/SYNTH/s000/sh000/fx.hip" }]);
  });

  test("a file that is no agent's workfile of a shot matches nothing", () => {
    for (const file of [
      "/mnt/shows/SYNTH/s000/sh000/layout/sh010_layout.blend", // the two {{shot}}s disagree
      "/mnt/shows/SYNTH/s000/sh000/layout/extra/sh000_layout.blend", // a name is one folder
      "/mnt/shows/SYNTH/s000/sh000/layout/sh000_layout.blend1",
      "/mnt/shows/SYNTH/s000/sh000/layout/SH000_layout.blend", // names keep their case off Windows
      "/elsewhere/SYNTH/s000/sh000/layout/sh000_layout.blend", // under no root
      "/mnt/shows/SYNTH/graphs/sh000.json", // a template that does not name a sequence
      "/mnt/shows/SYNTH/s000/sh.000/layout/sh.000_layout.blendx",
    ]) {
      expect(whereIs(file, agents, linux), file).toEqual([]);
    }
  });

  test("on Windows a path matches without case and with either slash, and the names are the path's", () => {
    const [found] = whereIs("z:\\shows\\SYNTH\\s000\\sh000\\Layout\\SH000_layout.blend", agents, win32);
    expect(found).toMatchObject({ agent: "blender_agent", show: "SYNTH", sequence: "s000", shot: "sh000" });
  });

  test("a root mounted inside another does not hide the outer root's workfiles", () => {
    // The path map answers with the innermost root; a template is held against its own.
    const nested = new PathResolver({ roots: { shows: { linux: "/mnt/shows" }, shows_hi: { linux: "/mnt/shows/hi" }, other: { win32: "X:/" } } }, "linux");
    expect(whereIs("/mnt/shows/hi/q/h/layout/h_layout.blend", agents, nested)).toMatchObject([
      { agent: "blender_agent", show: "hi", sequence: "q", shot: "h", workfile: "shows://hi/q/h/layout/h_layout.blend" },
    ]);
    // A template of a root with no mount here, or of no root at all, matches nothing and breaks nothing.
    const elsewhere = Agents.from({ agents: { usd_agent: agent("usd", "other://{{show}}/{{sequence}}/{{shot}}.usda"), nuke_agent: agent("nuke", "nowhere://{{show}}/{{sequence}}/{{shot}}.nk") } }).all();
    expect(whereIs("/mnt/shows/S/q/h.usda", elsewhere, nested)).toEqual([]);
  });

  test("a `.` between slashes names no folder, in a template or in the file", () => {
    // The contract takes such a template, and the orchestrator opens the file it fills in to.
    const dotted = Agents.from({
      agents: {
        usd_agent: agent("usd", "shows://./{{show}}/./{{sequence}}/{{shot}}/usd/./{{shot}}.usda"),
        houdini_agent: agent("houdini", "/mnt/./fx/{{show}}/{{sequence}}/{{shot}}/fx.hip"),
        blender_agent: agent("blender", "Z:\\Shows\\.\\{{show}}\\{{sequence}}\\{{shot}}.blend"),
      },
    }).all();
    expect(whereIs("/mnt/shows/S/q/h/usd/h.usda", dotted, linux)).toMatchObject([{ agent: "usd_agent", show: "S", sequence: "q", shot: "h", workfile: "shows://S/q/h/usd/h.usda" }]);
    expect(whereIs("/mnt/fx/S/q/h/fx.hip", dotted, linux)).toMatchObject([{ agent: "houdini_agent", shot: "h", workfile: "/mnt/fx/S/q/h/fx.hip" }]);
    expect(whereIs("/mnt/shows/./S/q/./h/usd/h.usda", dotted, linux)).toMatchObject([{ agent: "usd_agent", workfile: "shows://S/q/h/usd/h.usda" }]);
    expect(whereIs("z:\\shows\\S\\q\\h.blend", dotted, win32)).toMatchObject([{ agent: "blender_agent", show: "S", shot: "h" }]);
    // And in a root's mount in the path map, with the file's path given either way.
    const dottedMounts = { roots: { shows: { linux: "/mnt/./shows/.", win32: "Z:\\.\\Shows\\." } } };
    for (const file of ["/mnt/shows/S/q/h/usd/h.usda", "/mnt/./shows/S/q/h/usd/h.usda"]) {
      expect(whereIs(file, dotted, new PathResolver(dottedMounts, "linux")), file).toMatchObject([{ agent: "usd_agent", shot: "h", workfile: "shows://S/q/h/usd/h.usda" }]);
    }
    expect(whereIs("z:\\shows\\S\\q\\h\\usd\\h.usda", dotted, new PathResolver(dottedMounts, "win32"))).toMatchObject([
      { agent: "usd_agent", show: "S", workfile: "shows://S/q/h/usd/h.usda" },
    ]);
    // A name that only has a dot in it, or two dots, is a name as before.
    const names = Agents.from({ agents: { usd_agent: agent("usd", "shows://{{show}}/{{sequence}}/{{shot}}/v./.usd/{{shot}}.usda") } }).all();
    expect(whereIs("/mnt/shows/S/q/h/v./.usd/h.usda", names, linux)).toMatchObject([{ shot: "h" }]);
    expect(whereIs("/mnt/shows/S/q/h/v/usd/h.usda", names, linux)).toEqual([]);
    expect(whereIs("/mnt/shows/S/q/../q/h/usd/h.usda", agents, linux)).toEqual([]);
  });

  test("a name with a regex's characters in it is a name, not a pattern", () => {
    const odd = Agents.from({ agents: { usd_agent: agent("usd", "shows://{{show}}/{{sequence}}/{{shot}}/usd(1)/{{shot}}.usda") } }).all();
    expect(whereIs("/mnt/shows/S/q/sh+1/usd(1)/sh+1.usda", odd, linux)).toMatchObject([{ shot: "sh+1" }]);
    expect(whereIs("/mnt/shows/S/q/sh+1/usd1/sh+1.usda", odd, linux)).toEqual([]);
    expect(whereIs("/mnt/shows/S/q/sh1/usd(1)/sh1xusda", odd, linux)).toEqual([]);
  });

  test("the command: one line or one document, and exit 1 for a file that is nobody's", async () => {
    const dir = scratch();
    const shows = join(dir, "shows");
    const agentsPath = join(dir, "agents.json");
    const mapPath = join(dir, "path_map.json");
    writeFileSync(agentsPath, JSON.stringify({ agents: { usd_agent: agent("usd", "shows://{{show}}/{{sequence}}/{{shot}}/usd/{{shot}}.usda") } }));
    writeFileSync(mapPath, JSON.stringify({ roots: { shows: { win32: shows, linux: shows, wsl2: shows } } }));
    const run = async (argv: string[]) => {
      const out: string[] = [];
      const err: string[] = [];
      const code = await bjorn([...argv, "--agents", agentsPath, "--path-map", mapPath], { out: (line) => out.push(line), err: (line) => err.push(line), env: {}, now: () => NOW });
      return { code, out, err };
    };
    const file = join(shows, "S", "q", "h", "usd", "h.usda");
    const lines = await run(["where", file]);
    expect(lines).toMatchObject({ code: 0, err: [] });
    expect(lines.out).toEqual(["usd_agent (usd) S/q/h  shows://S/q/h/usd/h.usda  session pi_sess_usd_S_q_h"]);
    const document = await run(["where", file, "--json"]);
    expect(document.out).toHaveLength(1);
    expect(JSON.parse(document.out[0]!)).toEqual({
      file,
      matches: [{ agent: "usd_agent", dcc: "usd", show: "S", sequence: "q", shot: "h", workfile: "shows://S/q/h/usd/h.usda", session_id: "pi_sess_usd_S_q_h" }],
    });
    // A file that is there gives its names as the disk spells them: on Windows a path typed in
    // another case opens the same file, and must not name another show.
    mkdirSync(join(shows, "S", "q", "h", "usd"), { recursive: true });
    writeFileSync(file, "#usda 1.0\n");
    if (process.platform === "win32") {
      const typed = join(shows, "s", "Q", "H", "USD", "h.usda");
      expect(JSON.parse((await run(["where", typed, "--json"])).out[0]!).matches).toMatchObject([{ show: "S", sequence: "q", shot: "h", session_id: "pi_sess_usd_S_q_h" }]);
      // And where a folder inside the shot is a junction to another place: the names above
      // it are still the disk's, though the file's real path shares only its last name.
      const shared = join(dir, "elsewhere", "SharedUsd");
      mkdirSync(shared, { recursive: true });
      writeFileSync(join(shared, "j.usda"), "#usda 1.0\n");
      mkdirSync(join(shows, "SYNTH", "q", "j"), { recursive: true });
      symlinkSync(shared, join(shows, "SYNTH", "q", "j", "usd"), "junction");
      const through = await run(["where", join(shows, "synth", "Q", "J", "USD", "J.usda"), "--json"]);
      expect(JSON.parse(through.out[0]!).matches).toMatchObject([{ show: "SYNTH", sequence: "q", shot: "j", session_id: "pi_sess_usd_SYNTH_q_j" }]);
      // Also where the folder is reached under another name than its real one (a drive
      // letter for a folder, as a mapped drive or a short name is): the root is as given.
      const letter = "PQRSTUVW".split("").find((candidate) => !existsSync(`${candidate}:/`));
      if (letter !== undefined && spawnSync("subst", [`${letter}:`, shows]).status === 0) {
        try {
          writeFileSync(mapPath, JSON.stringify({ roots: { shows: { win32: `${letter}:/` } } }));
          const mapped = await run(["where", `${letter}:\\s\\Q\\H\\usd\\H.USDA`, "--json"]);
          expect(JSON.parse(mapped.out[0]!).matches).toMatchObject([{ show: "S", sequence: "q", shot: "h", workfile: "shows://S/q/h/usd/h.usda" }]);
        } finally {
          spawnSync("subst", [`${letter}:`, "/D"]);
          writeFileSync(mapPath, JSON.stringify({ roots: { shows: { win32: shows, linux: shows, wsl2: shows } } }));
        }
      }
    }
    expect((await run(["where", file])).out).toEqual(lines.out);
    const nobody = await run(["where", join(dir, "notes.txt"), "--json"]);
    expect(nobody.code).toBe(1);
    expect(JSON.parse(nobody.out[0]!)).toEqual({ file: join(dir, "notes.txt"), matches: [] });
    expect(nobody.err[0]).toContain("is no agent's workfile of a shot");
    // No file, or a path map that is not there: a command to fix.
    expect((await run(["where"])).code).toBe(2);
    const out: string[] = [];
    const err: string[] = [];
    expect(await bjorn(["where", file, "--agents", agentsPath, "--path-map", join(dir, "nope.json")], { out: (line) => out.push(line), err: (line) => err.push(line), env: {}, now: () => NOW })).toBe(2);
    expect(err[0]).toContain("cannot read");
  });
});

describe("the shot comp recipes, on the scripts recipes/nuke/shot_comp.py writes", () => {
  const uris = { background: "shows://S/q/s/bg.exr", plate: "shows://S/q/s/plate.####.exr", render: "shows://S/q/s/render.####.exr" };
  test.each([
    { name: "nuke_shot_comp", files: uris, more: {}, aovs: ["ViewLayer_Combined", "ViewLayer_CryptoObject00"] },
    { name: "nuke_shot_comp_roto", files: { ...uris, roto: "shows://S/q/s/roto.####.exr" }, more: { roto_channel: "forward.v" }, aovs: ["ViewLayer_Combined", "roto.forward.v"] },
  ])("$name shows an op for each Read, the layers to validate, and no placeholder left over", ({ name, files, more, aovs }) => {
    const recipe = loadRecipe(join(REPO, "recipes", `${name}.yaml`));
    const given = Object.fromEntries(Object.entries(files).map(([read, uri]) => [`${read}_uri`, uri]));
    const values = resolveParameters(recipe, { show: "S", sequence: "q", shot: "s", frame_range: "1001-1024", ...given, ...more });
    const instructions = String(recipePayload(recipe, values).instructions);
    expect(instructions).not.toContain("{{");
    const ops = [...instructions.matchAll(/\{"op": "set_param"[^}]*\}/g)].map(([op]) => JSON.parse(op));
    const byRead = (a: { target: string }, b: { target: string }) => a.target.localeCompare(b.target);
    expect(ops.sort(byRead)).toEqual(Object.entries(files).map(([read, value]) => ({ op: "set_param", target: read, param: "file", value })).sort(byRead));
    const layers = /"expected_aovs": (\[[^\]]*\])/.exec(instructions)?.[1];
    expect(JSON.parse(layers ?? "null")).toEqual(aovs);
  });
});

describe("bjorn recipes: the recipes of a folder (ADR-040)", () => {
  test("the shipped recipes, by name, each with its agent, its gate and what a run must give", () => {
    const list = listRecipes(join(REPO, "recipes"));
    expect(list.unreadable).toEqual([]);
    expect(list.recipes.map((recipe) => recipe.name)).toEqual([
      "blender_layout_sweep", "comfyui_plate_generate", "nightly_slapcomp", "nuke_plate_comp", "nuke_shot_comp", "nuke_shot_comp_roto", "usd_stage_layout",
    ]);
    const sweep = list.recipes[0]!;
    expect(sweep).toMatchObject({
      target_agent: "blender_agent",
      requires_approval: false,
      path: join(REPO, "recipes", "blender_layout_sweep.yaml"),
      // show, sequence and shot are the shot's: not listed. A parameter with a default is not required.
      parameters: [{ name: "collection", type: "string", required: false, description: expect.stringContaining("collection") }],
    });
    expect(recipeLine(sweep)).toMatch(/^blender_layout_sweep  for blender_agent: Check the shot's layout scene/);
    expect(recipeLine(list.recipes[1]!)).toContain("for comfyui_agent, needs plate_uri, prompt, resolution");
    expect(recipeLine(list.recipes[2]!)).toContain("for nuke_agent, waits for approval");
    expect(recipeLine(list.recipes[4]!)).toContain("for nuke_agent, waits for approval, needs background_uri, plate_uri, render_uri, frame_range");
    expect(recipeLine(list.recipes[5]!)).toContain(
      "for nuke_agent, waits for approval, needs background_uri, plate_uri, roto_uri, render_uri, frame_range, roto_channel",
    );
    expect(recipeLine(list.recipes[6]!)).toContain("needs artifact_uri");
    expect(listRecipes(join(REPO, "recipes"), "usd_agent").recipes.map((recipe) => recipe.name)).toEqual(["usd_stage_layout"]);
    expect(listRecipes(join(REPO, "recipes"), "nobody").recipes).toEqual([]);
  });

  test("each shipped parameter says what it takes, on a line under its recipe (ADR-050)", () => {
    for (const recipe of listRecipes(join(REPO, "recipes")).recipes) {
      for (const parameter of recipe.parameters) expect(parameter.description, `${recipe.name}: ${parameter.name}`).toBeDefined();
      expect(parameterLines(recipe)).toHaveLength(recipe.parameters.length);
    }
    const [sweep, plate] = listRecipes(join(REPO, "recipes")).recipes;
    expect(parameterLines(sweep!)[0]).toMatch(/^ {4}collection \(optional\): /);
    expect(parameterLines(plate!)[0]).toMatch(/^ {4}plate_uri: /);
  });

  test("a file that is not a recipe is listed apart with why, and the command exits 1; a folder that is not there, 2", async () => {
    const dir = scratch();
    writeFileSync(join(dir, "a.yaml"), readFileSync(SLAPCOMP, "utf8"));
    writeFileSync(join(dir, "b.yml"), "name: [not, a, recipe]\n");
    writeFileSync(join(dir, "notes.txt"), "not yaml");
    mkdirSync(join(dir, "old.yaml")); // a folder is not a recipe that failed to load
    const list = listRecipes(dir);
    expect(list.recipes.map((recipe) => recipe.name)).toEqual(["nightly_slapcomp"]);
    expect(list.unreadable).toEqual([{ path: join(dir, "b.yml"), message: expect.any(String) }]);

    const run = async (argv: string[]) => {
      const out: string[] = [];
      const err: string[] = [];
      const code = await bjorn(argv, { out: (line) => out.push(line), err: (line) => err.push(line), env: {}, now: () => NOW });
      return { code, out, err };
    };
    const listed = await run(["recipes", "--dir", dir, "--json"]);
    expect(listed.code).toBe(1);
    expect(JSON.parse(listed.out[0]!)).toMatchObject({ recipes: [{ name: "nightly_slapcomp" }], unreadable: [{ path: join(dir, "b.yml") }] });
    expect(listed.err).toHaveLength(1);
    expect(await run(["recipes", "--dir", join(dir, "nope")])).toMatchObject({ code: 2, out: [] });
    expect(await run(["recipes", "extra"])).toMatchObject({ code: 2 });
  });
});

describe("--json and --via (ADR-040)", () => {
  const run = async (argv: string[]) => {
    const out: string[] = [];
    const err: string[] = [];
    const code = await bjorn(argv, { out: (line) => out.push(line), err: (line) => err.push(line), env: { NATS_URL: "nats://127.0.0.1:1" }, now: () => NOW });
    return { code, out, err };
  };

  test("--json is for the commands that answer with a document", async () => {
    for (const argv of [["sessions", "list", "--json"], ["schedule", "list", "--json"]]) {
      const refused = await run(argv);
      expect(refused.code).toBe(2);
      expect(refused.err[0]).toBe("bjorn: --json is for run, approve, reject, approval, workers, where, recipes, shot, activity");
    }
  });

  test("--via is a short lowercase name, and never the schedule's", async () => {
    for (const via of ["Cockpit", "schedule", "a:b", "", "x".repeat(33), "cock pit"]) {
      const refused = await run(["recipes", "--via", via]);
      expect(refused.code, via).toBe(2);
      expect(refused.err[0]).toContain("--via");
    }
    expect((await run(["recipes", "--via", "cockpit"])).code).toBe(0);
  });

  test("a run sent through a panel is that panel's person's", () => {
    const recipe = loadRecipe(SLAPCOMP);
    const values = resolveParameters(recipe, { show: "S", sequence: "q", shot: "h", frame_range: "1001-1010" });
    expect(recipeEnvelope(recipe, values, { dcc: "nuke", user: "maya", via: "cockpit", now: NOW }).governance.initiator).toBe("cockpit:maya");
    expect(recipeEnvelope(recipe, values, { dcc: "nuke", user: "maya", now: NOW }).governance.initiator).toBe("cli:maya");
  });
});
