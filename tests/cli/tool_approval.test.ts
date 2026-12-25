// A tool's own approval request without a bus (spec 5.13, ADR-046): the ids, the request
// `bjorn approval request` publishes, what became of a request on VFX_APPROVALS, and the
// command lines refused before the bus is reached.
import { mkdirSync, mkdtempSync, rmSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { EventEnvelope } from "@vfx-harness/contracts";
import { afterEach, describe, expect, test } from "vitest";
import { bjorn } from "../../packages/cli/src/cli.ts";
import { type ToolAsk, approvalState, latestRequest, toolApprovalId, toolApprovalRequest } from "../../packages/cli/src/tool_approval.ts";
import { approvalDecision } from "../../packages/orchestrator/src/approvals.ts";
import { currentPlatform } from "../../packages/orchestrator/src/path_map.ts";

const NOW = new Date("2026-12-08T20:15:42Z");
const SHOT = { show: "SYNTH", sequence: "s000", shot: "sh010" };
const ASK: ToolAsk = {
  tool: "track_shot",
  target: SHOT,
  subject: "track_v003",
  summary: "track v003 of sh010: 0.11 px, 24 of 24 frames",
  preview_uri: "shows://SYNTH/s000/sh010/track/v003/playblast.mov",
  ttl_sec: 86_400,
  content_flags: ["client_nda"],
  initiator: "cli:tester",
};
const at = (iso: string) => new Date(iso);

const temporary: string[] = [];
afterEach(() => {
  for (const dir of temporary.splice(0)) rmSync(dir, { recursive: true, force: true });
});

describe("the ids of a tool's request", () => {
  test("the same ask is the same id; two shots that read alike once joined are two", () => {
    const id = toolApprovalId("track_shot", SHOT, "track_v003");
    expect(id).toMatch(/^apr_[0-9a-f]{26}$/);
    expect(toolApprovalId("track_shot", { ...SHOT }, "track_v003")).toBe(id);
    expect(toolApprovalId("track_shot", SHOT, "track_v004")).not.toBe(id);
    expect(toolApprovalId("other_tool", SHOT, "track_v003")).not.toBe(id);
    const joined = (show: string, sequence: string) => toolApprovalId("t", { show, sequence, shot: "d" }, "s");
    expect(joined("a_b", "c")).not.toBe(joined("a", "b_c"));
    const trace = (show: string, sequence: string) => toolApprovalRequest({ ...ASK, target: { show, sequence, shot: "d" } }, NOW).trace.trace_id;
    expect(trace("a_b", "c")).not.toBe(trace("a", "b_c"));
  });
});

describe("the request a tool publishes", () => {
  test("from tool:<name> in a session no host opens, local_only with the shot's flags, open for its ttl", () => {
    const request = toolApprovalRequest(ASK, NOW);
    const id = toolApprovalId("track_shot", SHOT, "track_v003");
    expect(EventEnvelope.safeParse(request).success).toBe(true);
    expect(request).toMatchObject({
      topic: "workflow.approval_requested",
      routing: { source_agent: "tool:track_shot", mode: "pubsub" },
      trace: { trace_id: `trc_${id.slice(4)}`, hop_count: 0, max_hops: 5 },
      durability: { idempotency_key: `${id}:requested`, session_id: "tool_sess_track_shot_SYNTH_s000_sh010", max_attempts: 1, ttl_sec: 86_400 },
      pipeline: SHOT,
      governance: { initiator: "cli:tester", auth_scope: [], requires_approval: true, routing_policy: "local_only", content_flags: ["client_nda"] },
      payload: {
        approval_id: id,
        trace_id: `trc_${id.slice(4)}`,
        session_id: "tool_sess_track_shot_SYNTH_s000_sh010",
        action_summary: ASK.summary,
        preview_uri: ASK.preview_uri,
        content_flags: ["client_nda"],
        expires_at: "2026-12-09T20:15:42Z",
        decision_by: null,
        reason: null,
      },
    });
    // It comes from no event: no parent, and no agent to answer but the tool.
    expect(request.trace).not.toHaveProperty("parent_event_id");
    expect(request.routing).not.toHaveProperty("target_agent");
    // Local-only even on a shot without flags: the preview is the shot's own frames.
    expect(toolApprovalRequest({ ...ASK, content_flags: [], preview_uri: null }, NOW)).toMatchObject({
      governance: { routing_policy: "local_only", content_flags: [] },
      payload: { preview_uri: null },
    });
  });
});

describe("what became of a request (as the host judges one, 5.10)", () => {
  const request = toolApprovalRequest(ASK, NOW); // open until 2026-12-09T20:15:42Z
  const id = String(request.payload.approval_id);
  const decided = (decision: "approved" | "rejected", when: string, reason: string | null = null) =>
    approvalDecision(request, decision, "cli:maya", reason, at(when));
  const other = toolApprovalRequest({ ...ASK, subject: "track_v002" }, NOW);

  test("unknown: no request with that id", () => {
    expect(approvalState([], id, NOW)).toEqual({ state: "unknown" });
    expect(approvalState([other, decided("approved", "2026-12-08T21:00:00Z")], id, NOW)).toEqual({ state: "unknown" });
  });

  test("pending until expires_at, then expired undecided", () => {
    expect(approvalState([other, request], id, at("2026-12-09T20:15:41Z"))).toEqual({ state: "pending", request });
    expect(approvalState([request], id, at("2026-12-09T20:15:42Z"))).toEqual({ state: "expired", request, decision: null });
    expect(approvalState([request], id, at("2026-12-20T00:00:00Z"))).toEqual({ state: "expired", request, decision: null });
  });

  test("approved or rejected by its first decision, which stands once the request has run out", () => {
    const approved = decided("approved", "2026-12-08T21:00:00Z");
    const rejected = decided("rejected", "2026-12-08T22:00:00Z", "the floor slides");
    expect(approvalState([request, approved], id, NOW)).toEqual({ state: "approved", request, decision: approved });
    expect(approvalState([request, rejected], id, NOW)).toEqual({ state: "rejected", request, decision: rejected });
    expect(approvalState([request, approved, rejected], id, NOW)).toMatchObject({ state: "approved", decision: approved });
    // Read a week on, a timely decision still counts.
    expect(approvalState([request, approved], id, at("2026-12-15T00:00:00Z"))).toMatchObject({ state: "approved" });
    // A request asked again (a replay) is still the one request.
    expect(approvalState([request, request, rejected], id, NOW)).toMatchObject({ state: "rejected", request });
  });

  test("a decision older than the request is not its decision: the same id asked again after its request aged off", () => {
    // The first request aged off the 7-day stream; its decision, made later, is still there.
    const firstAnswer = approvalDecision(toolApprovalRequest(ASK, at("2026-12-01T09:00:00Z")), "approved", "cli:maya", null, at("2026-12-01T10:00:00Z"));
    expect(String(firstAnswer.payload.approval_id)).toBe(id);
    expect(approvalState([firstAnswer, request], id, NOW)).toEqual({ state: "pending", request });
    const answer = decided("rejected", "2026-12-08T21:00:00Z", "the floor slides");
    expect(approvalState([firstAnswer, request, answer], id, NOW)).toEqual({ state: "rejected", request, decision: answer });
  });

  test("a decision counts by its place on the stream, not by its clock", () => {
    // Stamped before the request by a machine whose clock is behind, but published after it.
    const behind = decided("approved", "2026-12-08T20:15:30Z");
    expect(approvalState([request, behind], id, NOW)).toEqual({ state: "approved", request, decision: behind });
  });

  test("asked again once expired: a request of its own in the same trace; the first's answer and its wait are not its", () => {
    const again = toolApprovalRequest(ASK, at("2026-12-10T08:00:00Z"), request); // open until 2026-12-11T08:00:00Z
    const againId = String(again.payload.approval_id);
    expect(againId).toBe(toolApprovalId(ASK.tool, SHOT, ASK.subject, request.event_id));
    expect(againId).not.toBe(id);
    expect(again.trace.trace_id).toBe(request.trace.trace_id);
    expect(latestRequest([request, again], request.trace.trace_id)).toBe(again);
    const later = at("2026-12-10T09:00:00Z");
    // An answer to the first, sent before it ran out but on the stream after the second: the first's only.
    const delayed = decided("approved", "2026-12-09T20:15:00Z");
    expect(approvalState([request, again, delayed], againId, later)).toEqual({ state: "pending", request: again });
    expect(approvalState([request, again, delayed], id, later)).toEqual({ state: "approved", request, decision: delayed });
    const answer = approvalDecision(again, "rejected", "cli:maya", "the floor slides", at("2026-12-10T08:30:00Z"));
    expect(approvalState([request, again, delayed, answer], againId, later)).toEqual({ state: "rejected", request: again, decision: answer });
    // Asked fresh with the first's id once the first aged off the stream: an answer to the first
    // that reached the stream late repeats the first one's expiry, and answers none.
    const late = decided("approved", "2026-12-09T21:00:00Z");
    const fresh = toolApprovalRequest(ASK, at("2026-12-16T00:00:00Z"));
    expect(fresh.event_id).toBe(request.event_id);
    expect(approvalState([fresh, late], id, at("2026-12-16T01:00:00Z"))).toEqual({ state: "pending", request: fresh });
    // The first asked again while it is open: a replay of it.
    expect(approvalState([request, toolApprovalRequest(ASK, at("2026-12-09T08:00:00Z"))], id, NOW)).toMatchObject({ state: "pending", request });
  });

  test("a decision made at or after expires_at is an expiry, whatever it says", () => {
    const late = decided("approved", "2026-12-09T20:15:42Z");
    expect(approvalState([request, late], id, at("2026-12-09T20:15:43Z"))).toEqual({ state: "expired", request, decision: late });
    expect(approvalState([request, decided("rejected", "2026-12-10T00:00:00Z", "late")], id, NOW)).toMatchObject({ state: "expired" });
  });
});

describe("bjorn approval: what is refused before the bus", () => {
  const run = async (argv: string[]) => {
    const out: string[] = [];
    const err: string[] = [];
    // A bus nobody listens on: a command that got as far as the bus would say so.
    const code = await bjorn(argv, { out: (line) => out.push(line), err: (line) => err.push(line), env: { NATS_URL: "nats://127.0.0.1:1" }, now: () => NOW });
    return { code, out, err };
  };
  const shotFolder = () => {
    const dir = mkdtempSync(join(tmpdir(), "harness-tool-"));
    temporary.push(dir);
    const shows = join(dir, "shows").replaceAll("\\", "/");
    mkdirSync(join(shows, "SYNTH", "s000", "sh010", "track"), { recursive: true });
    writeFileSync(join(shows, "SYNTH", "s000", "sh010", "shot.json"), JSON.stringify({ show: "SYNTH", content_flags: [] }));
    const map = join(dir, "path_map.json");
    writeFileSync(map, JSON.stringify({ roots: { shows: { [currentPlatform()]: shows } } }));
    return { dir, shows, map };
  };
  const ask = (map: string, ...more: string[]) => [
    "approval", "request", "--target", "SYNTH/s000/sh010", "--tool", "track_shot", "--subject", "track_v003", "--summary", "track v003", "--path-map", map, ...more,
  ];

  test("a request that would reach the bus gets there: the checks below are what stops the others", async () => {
    const { map, shows } = shotFolder();
    const reached = await run(ask(map, "--preview", `${shows}/SYNTH/s000/sh010/track/playblast.mov`, "--ttl", "604800"));
    expect(reached.code).toBe(2);
    expect(reached.err[0]).toMatch(/^bjorn: NATS is not reachable/);
  });

  test("a ttl past the stream's 7 days, or no whole number of seconds", async () => {
    const { map } = shotFolder();
    for (const ttl of ["604801", "0", "1.5", "a day"]) {
      const refused = await run(ask(map, "--ttl", ttl));
      expect(refused.code, ttl).toBe(2);
      expect(refused.err[0], ttl).toBe(`bjorn: --ttl ${ttl}: whole seconds, 1 to 604800`);
    }
  });

  test("a tool or a subject that is no token, a missing summary, and a target that is no shot", async () => {
    const { map } = shotFolder();
    const cases: [string[], RegExp][] = [
      [ask(map, "--tool", "Track"), /^bjorn: approval request needs --tool <name> of lowercase letters, digits and _, not "Track"$/],
      [ask(map, "--subject", "track v3"), /^bjorn: approval request needs --subject <name> .*, not "track v3"$/],
      [["approval", "request", "--target", "SYNTH/s000/sh010", "--subject", "s", "--summary", "x"], /needs --tool <name>/],
      [ask(map, "--summary", "  "), /needs --summary/],
      [["approval", "request", "--target", "SYNTH/s000", "--tool", "t", "--subject", "s", "--summary", "x"], /needs one --target show\/sequence\/shot/],
      [ask(map, "--target", "SYNTH/s000/sh020"), /needs one --target/],
      [["approval", "ask"], /^bjorn: approval ask: request or wait$/],
    ];
    for (const [argv, message] of cases) {
      const refused = await run(argv);
      expect(refused.code, argv.join(" ")).toBe(2);
      expect(refused.err[0], argv.join(" ")).toMatch(message);
    }
  });

  test("a preview whose name holds a secret of the environment is refused, not sent", async () => {
    const { map } = shotFolder();
    const secret = "sk-or-in-a-file-name-0000";
    const err: string[] = [];
    const code = await bjorn([...ask(map, "--preview", `shows://SYNTH/s000/sh010/track/${secret}.mov`)], {
      out: () => {},
      err: (line) => err.push(line),
      env: { NATS_URL: "nats://127.0.0.1:1", OPENROUTER_API_KEY: secret },
      now: () => NOW,
    });
    expect(code).toBe(2);
    expect(err[0]).toBe("bjorn: --preview: the name holds the value of a secret of the environment, and it would go on the bus");
    // Refused before any other check, so no error repeats the name: a root the map lacks too.
    const unmapped: string[] = [];
    await bjorn([...ask(map, "--preview", `plates://SYNTH/${secret}.mov`)], {
      out: () => {},
      err: (line) => unmapped.push(line),
      env: { NATS_URL: "nats://127.0.0.1:1", OPENROUTER_API_KEY: secret },
      now: () => NOW,
    });
    expect(unmapped.join("\n")).not.toContain(secret);
    expect(unmapped[0]).toBe(err[0]);
  });

  test("a preview outside every root of the path map, or a URI of a root it lacks", async () => {
    const { dir, map } = shotFolder();
    const outside = join(dir, "elsewhere", "playblast.mov");
    const refused = await run(ask(map, "--preview", outside));
    expect(refused.code).toBe(2);
    expect(refused.err[0]).toContain("no root of");
    expect(refused.err[0]).toContain("the cockpit opens nothing else");
    const unknownRoot = await run(ask(map, "--preview", "plates://SYNTH/sh010/playblast.mov"));
    expect(unknownRoot.code).toBe(2);
    expect(unknownRoot.err[0]).toContain("has no root plates");
  });

  test("a shot record that cannot be read, or holds no content flags, names --shot-record", async () => {
    const { dir, map } = shotFolder();
    const missing = await run(ask(map, "--shot-record", join(dir, "nope.json")));
    expect(missing.code).toBe(2);
    expect(missing.err[0]).toMatch(/^bjorn: cannot read the shot record .*nope\.json .*--shot-record <path>$/);
    const flagless = join(dir, "flagless.json");
    writeFileSync(flagless, JSON.stringify({ show: "SYNTH", content_flags: ["Not A Token"] }));
    const bad = await run(ask(map, "--shot-record", flagless));
    expect(bad.code).toBe(2);
    expect(bad.err[0]).toContain("content_flags that are not a list");
    // Flags nobody has set (6.14) are not "none": the request never goes out as an unflagged shot's.
    writeFileSync(flagless, JSON.stringify({ show: "SYNTH" }));
    const unset = await run(ask(map, "--shot-record", flagless));
    expect(unset.code).toBe(2);
    expect(unset.err[0]).toContain("nobody has said what applies to the shot: set them there ([] when none does)");
    // The default record is the shot's own, through the path map: one with no `shows` root has none.
    const bare = join(dir, "bare_map.json");
    writeFileSync(bare, JSON.stringify({ roots: { scratch: { [currentPlatform()]: dir.replaceAll("\\", "/") } } }));
    const unmapped = await run(ask(bare));
    expect(unmapped.code).toBe(2);
    expect(unmapped.err[0]).toMatch(/^bjorn: the shot record shows:\/\/SYNTH\/s000\/sh010\/shot\.json has no path here .*--shot-record <path>$/);
  });

  test("approval wait takes an approval id and a whole number of seconds", async () => {
    for (const argv of [["approval", "wait"], ["approval", "wait", "trc_0123456789abcdef0123456789"], ["approval", "wait", "apr_0123456789abcdef0123456789", "--timeout", "-1"]]) {
      const refused = await run(argv);
      expect(refused.code, argv.join(" ")).toBe(2);
      expect(refused.err[0], argv.join(" ")).not.toMatch(/NATS/);
    }
  });
});
