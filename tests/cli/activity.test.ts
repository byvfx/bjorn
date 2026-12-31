// `bjorn activity` without a bus (spec 5.16, ADR-050): the end of the audit log, whose session a
// line is, how a run stands by its session's ledger, and the words of a line. The open approvals
// need the bus: tests/cli/bus.test.ts.
import { mkdirSync, mkdtempSync, readFileSync, rmSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { type AuditEntry, MAX_PROCESSED_KEYS, PiDccAppState } from "@vfx-harness/contracts";
import { afterEach, beforeEach, describe, expect, test } from "vitest";
import { activityLines, activityReport, activityText, readAuditLog, runOf, sessionsOf } from "../../packages/cli/src/activity.ts";
import { decidedInTime } from "../../packages/cli/src/approve.ts";
import { bjorn } from "../../packages/cli/src/cli.ts";
import { AuditLog, Dispatcher, approvalDecision, approvalRequest } from "../../packages/orchestrator/src/index.ts";
import { bytes, envelope } from "../orchestrator/envelopes.ts";

const NOW = new Date("2026-12-30T12:00:00Z");
const SHOT = { show: "SYNTH", sequence: "s000", shot: "sh010" };
const SESSION = "pi_sess_nuke_SYNTH_s000_sh010";
const TRACE = "trc_run";

let dir: string;
beforeEach(() => {
  dir = mkdtempSync(join(tmpdir(), "bjorn-activity-"));
});
afterEach(() => rmSync(dir, { recursive: true, force: true }));

const line = (change: Partial<AuditEntry> = {}): AuditEntry => ({ ts: "2026-12-30T11:00:00Z", level: "info", kind: "event_received", session_id: SESSION, trace_id: TRACE, ...change });
const received = (key = "k1", change: Partial<AuditEntry> = {}) => line({ idempotency_key: key, data: { topic: "schedule.nuke.shot_comp", attempt: 1 }, outcome: "ok", ...change });
const asked = (expires_at: string) => line({ kind: "approval_decision", data: { decision: "requested", approval_id: "apr_1", action: "export out", expires_at } });

const ASK: Parameters<typeof approvalRequest>[0] = {
  approval_id: "apr_1",
  agent: "nuke_agent",
  parent_event_id: "evt_1",
  trace_id: TRACE,
  hop_count: 1,
  max_hops: 5,
  session_id: SESSION,
  max_attempts: 3,
  backoff_ms: 5000,
  ttl_sec: 3600,
  pipeline: { ...SHOT },
  governance: { initiator: "cli:t", auth_scope: [], requires_approval: true, routing_policy: "local_only", content_flags: [] },
  action_summary: "export out",
  preview_uri: null,
  expires_at: "2026-12-30T13:00:00Z",
};

function state(change: Partial<PiDccAppState> = {}): PiDccAppState {
  const fixture = JSON.parse(readFileSync(new URL("../contract/fixtures/valid/app_state.PiDccAppState.nuke.json", import.meta.url), "utf8")) as { data: PiDccAppState };
  return PiDccAppState.parse({
    ...fixture.data,
    pipeline_target: { ...fixture.data.pipeline_target, ...SHOT },
    lease: { ...fixture.data.lease, heartbeat_at: "2026-12-30T11:59:59Z", ttl_sec: 60 },
    in_flight: [],
    processed_keys: {},
    ...change,
  });
}
const done = (status: "completed" | "failed" | "skipped" = "completed", artifact_uri?: string) => ({
  status,
  completed_at: "2026-12-30T11:05:00Z",
  ...(artifact_uri === undefined ? {} : { artifact_uri }),
});
const held = (): PiDccAppState["in_flight"] => [
  { task_id: "tsk_1", trace_id: TRACE, kind: "export", started_at: "2026-12-30T11:00:00Z", timeout_sec: 900, status: "awaiting_approval" },
];
const stands = (entries: AuditEntry[], of: PiDccAppState | null) => runOf(TRACE, entries, new Map([[SESSION, of]]), NOW).state;

describe("how a run stands", () => {
  test("not answered yet: working, retrying after a failed try, interrupted with nobody on the session", () => {
    expect(stands([received()], state())).toBe("working");
    const failed = received("k1", { outcome: "error", level: "error", data: { topic: "t", attempt: 1, retry_in_ms: 5000, error: "no answer" } });
    expect(stands([received(), failed], state())).toBe("retrying");
    expect(stands([received(), failed, received()], state())).toBe("working");
    const dead = { ...state().lease, heartbeat_at: "2026-12-30T10:00:00Z" };
    expect(stands([received()], state({ lease: dead }))).toBe("interrupted");
  });

  test("a held call's event is answered already: the run waits for the approval, until that expires", () => {
    const waiting = state({ processed_keys: { k1: done() }, in_flight: held() });
    expect(stands([received(), asked("2026-12-30T13:00:00Z")], waiting)).toBe("waiting_for_approval");
    expect(stands([received(), asked("2026-12-30T11:30:00Z")], waiting)).toBe("approval_expired");
    // The host drops the held call at its session's next event, and a decision that comes late runs nothing.
    const dropped = state({ processed_keys: { k1: done() } });
    const decided = (data: Record<string, string | boolean>) => line({ kind: "approval_decision", data: { approval_id: "apr_1", ...data } });
    expect(stands([received(), asked("2026-12-30T11:30:00Z"), decided({ decision: "expired" })], dropped)).toBe("approval_expired");
    expect(stands([received(), asked("2026-12-30T11:30:00Z"), decided({ decision: "approved", expired: true })], dropped)).toBe("approval_expired");
    expect(stands([received(), asked("2026-12-30T11:30:00Z"), decided({ decision: "rejected" })], dropped)).toBe("finished");
  });

  test("a decision made in time that no host has taken up yet: the held call is still to run", () => {
    const asks = (expires_at: string) => approvalRequest({ ...ASK, expires_at }, new Date("2026-12-30T11:00:00Z"));
    const request = asks("2026-12-30T11:30:00Z");
    const decided = (at: string) => decidedInTime([request, approvalDecision(request, "approved", "cli:t", null, new Date(at))]);
    const stand = (expires_at: string, taken: ReadonlySet<string>, change: Partial<PiDccAppState> = {}, ...more: AuditEntry[]) =>
      runOf(TRACE, [received(), asked(expires_at), ...more], new Map([[SESSION, state({ processed_keys: { k1: done() }, in_flight: held(), ...change })]]), NOW, { decided: taken }).state;
    // Past the expiry and before it: neither expired nor waiting for a person.
    expect(stand("2026-12-30T11:30:00Z", decided("2026-12-30T11:25:00Z"))).toBe("working");
    expect(stand("2026-12-30T13:00:00Z", decided("2026-12-30T11:25:00Z"))).toBe("working");
    const dead = { ...state().lease, heartbeat_at: "2026-12-30T10:00:00Z" };
    expect(stand("2026-12-30T11:30:00Z", decided("2026-12-30T11:25:00Z"), { lease: dead })).toBe("interrupted");
    // The host goes by when the decision was made: one made too late runs nothing.
    expect(stand("2026-12-30T11:30:00Z", decided("2026-12-30T11:30:00Z"))).toBe("approval_expired");
    // Another call of the run that nobody has decided still waits, and a decision taken up is the host's to tell.
    const second = line({ kind: "approval_decision", data: { decision: "requested", approval_id: "apr_2", action: "export", expires_at: "2026-12-30T13:00:00Z" } });
    expect(stand("2026-12-30T11:30:00Z", decided("2026-12-30T11:25:00Z"), {}, second)).toBe("waiting_for_approval");
    const ran = line({ kind: "approval_decision", data: { decision: "approved", approval_id: "apr_1", action: "export", ran: true } });
    expect(stand("2026-12-30T11:30:00Z", decided("2026-12-30T11:25:00Z"), { in_flight: [] }, ran)).toBe("finished");
  });

  test("a decision whose own event was given up runs nothing: failed, whether or not the bus says it was made in time", () => {
    // As the host leaves it when the sidecar does not start: the call still held, and no line of the approval.
    const gone = (key: string) => [received(key), line({ kind: "dlq_routed", idempotency_key: key, level: "error", data: { reason: "max_attempts_exceeded" } })];
    const stand = (entries: AuditEntry[], decided: string[], keys: PiDccAppState["processed_keys"] = {}) =>
      runOf(TRACE, [received(), ...entries], new Map([[SESSION, state({ processed_keys: { k1: done(), ...keys }, in_flight: held() })]]), NOW, { decided: new Set(decided) }).state;
    for (const expires_at of ["2026-12-30T11:30:00Z", "2026-12-30T13:00:00Z"]) {
      for (const key of ["apr_1:approved", "apr_1:rejected"]) {
        expect(stand([asked(expires_at), ...gone(key)], ["apr_1"], { [key]: done("failed") })).toBe("failed");
        expect(stand([asked(expires_at), ...gone(key)], ["apr_1"])).toBe("failed");
        expect(stand([asked(expires_at), ...gone(key)], [])).toBe("failed");
      }
    }
    // Its request can be out of the part of the log that was read.
    expect(stand(gone("apr_1:approved"), ["apr_1"])).toBe("failed");
    // Another call of the run is still to be decided, or to be run.
    const second = line({ kind: "approval_decision", data: { decision: "requested", approval_id: "apr_2", action: "export", expires_at: "2026-12-30T13:00:00Z" } });
    expect(stand([asked("2026-12-30T13:00:00Z"), second, ...gone("apr_1:approved")], ["apr_1"])).toBe("waiting_for_approval");
    expect(stand([asked("2026-12-30T13:00:00Z"), second, ...gone("apr_1:approved")], ["apr_1", "apr_2"])).toBe("working");
  });

  test("answered is finished; given up is failed, in the ledger or only in the log", () => {
    expect(stands([received()], state({ processed_keys: { k1: done() } }))).toBe("finished");
    expect(stands([received()], state({ processed_keys: { k1: done("failed") } }))).toBe("failed");
    expect(stands([received(), line({ kind: "dlq_routed", idempotency_key: "k1" })], state())).toBe("failed");
  });

  test("skipped is a run whose every event was dropped unrun: a scheduled one behind work in flight", () => {
    expect(stands([received()], state({ processed_keys: { k1: done("skipped") } }))).toBe("skipped");
    expect(stands([received(), received("k2")], state({ processed_keys: { k1: done(), k2: done("skipped") } }))).toBe("finished");
  });

  test("one event of several still open keeps the run open, in whichever session it is", () => {
    const usd = "pi_sess_usd_SYNTH_s000_sh010";
    const sessions = new Map([
      [SESSION, state({ processed_keys: { k1: done("completed", "a.mov") } })],
      [usd, state()],
    ]);
    expect(runOf(TRACE, [received(), received("k2", { session_id: usd })], sessions, NOW)).toMatchObject({ state: "working", artifacts: ["a.mov"] });
  });

  test("a handoff that waits behind another event of the next session keeps the run open", async () => {
    const usd = "pi_sess_usd_SYNTH_s000_sh010";
    const states: Record<string, PiDccAppState> = { [SESSION]: state(), [usd]: state() };
    let release = () => {};
    const gate = new Promise<void>((open) => (release = open));
    const dispatcher = new Dispatcher({
      audit: new AuditLog({ dir, now: () => NOW }),
      deadLetters: { publish: async () => {} },
      host: {
        prepare: async (event) => states[event.durability.session_id]!,
        recordKey: async () => {},
        runTurn: async ({ durability: { session_id, idempotency_key } }) => {
          if (idempotency_key === "long") await gate;
          states[session_id]!.processed_keys[idempotency_key] = done();
        },
      },
    });
    const send = (key: string, session: string, trace_id: string, deliveryCount = 1) =>
      dispatcher.handle({ subject: "t", data: bytes(envelope({ key, session, trace_id, shot: SHOT })), deliveryCount, ack() {}, nak() {}, working() {}, term() {} });
    const stand = () => runOf(TRACE, readAuditLog(dir)!.filter((entry) => entry.trace_id === TRACE), new Map(Object.entries(states)), NOW).state;
    const long = send("long", usd, "trc_other");
    expect(await send("first", SESSION, TRACE)).toBe("completed");
    expect(await send("handoff", usd, TRACE)).toBe("busy");
    expect(stand()).toBe("working");
    release();
    await long;
    expect(await send("handoff", usd, TRACE, 2)).toBe("completed");
    expect(stand()).toBe("finished");
  });

  test("what the ledger cannot say is unknown: no store, or a key older than all it holds", () => {
    expect(stands([received()], null)).toBe("unknown");
    const full = Object.fromEntries(Array.from({ length: MAX_PROCESSED_KEYS }, (_, at) => [`other_${at}`, done()]));
    expect(stands([received()], state({ processed_keys: full }))).toBe("unknown");
    expect(stands([received("k1", { ts: "2026-12-30T11:30:00Z" })], state({ processed_keys: full }))).toBe("working");
    // Times are whole seconds: the oldest key kept can be of the second the dropped one was written in.
    expect(stands([received("k1", { ts: done().completed_at })], state({ processed_keys: full }))).toBe("unknown");
    expect(stands([], state())).toBe("not_seen");
  });
});

describe("whose session a line is", () => {
  const from = (id: string) => line({ session_id: id });

  test("by its store, whatever its id; by its id where there is no store; a tool's is left out", async () => {
    const opened: string[] = [];
    const other = state({ pipeline_target: { ...state().pipeline_target, shot: "sh020" } });
    // `bjorn run --session` may give a run any id, one that reads like an agent's own too.
    const stores: Record<string, PiDccAppState> = {
      mine: state(),
      theirs: other,
      [`${SESSION}_test`]: state(),
      pi_sess_nuke_sh010: state(),
      pi_sess_usd_sh010: other,
    };
    const ids = [SESSION, ...Object.keys(stores), "unknown", "pi_sess_nuke_SYNTH_s000_sh020"];
    const found = await sessionsOf(SHOT, [...ids, "tool_sess_track_SYNTH_s000_sh010"].map(from), async (id) => (opened.push(id), stores[id] ?? null));
    expect([...found.keys()]).toEqual([SESSION, "mine", `${SESSION}_test`, "pi_sess_nuke_sh010"]);
    expect(opened).toEqual(ids);
  });

  test("a store settles an id that two shots spell alike", async () => {
    const id = "pi_sess_nuke_a_b_c_d";
    const its = state({ pipeline_target: { ...state().pipeline_target, show: "a", sequence: "b_c", shot: "d" } });
    const names = async (show: string, sequence: string) => [...(await sessionsOf({ show, sequence, shot: "d" }, [from(id)], async () => its)).keys()];
    expect(await names("a", "b_c")).toEqual([id]);
    expect(await names("a_b", "c")).toEqual([]);
  });
});

describe("the report", () => {
  const sessions = new Map([[SESSION, state({ processed_keys: { k1: done("completed", "C:/x/a.mov"), k2: done() } })]]);

  test("the latest first, one trace on request, routine calls left out, a file under its address", () => {
    const entries = [
      received("k1"),
      line({ kind: "rpc_call", method: "worker.ping", outcome: "ok" }),
      line({ kind: "rpc_call", method: "scene.inspect", outcome: "error", error_code: -32004, level: "error", data: { error: "x", detail: "NODE_NOT_FOUND", reason: "no Read1" } }),
      received("k2", { trace_id: "trc_later", ts: "2026-12-30T11:10:00Z" }),
      received("k3", { session_id: "pi_sess_nuke_SYNTH_s000_sh020", trace_id: "trc_other_shot" }),
    ];
    const report = activityReport(SHOT, entries, sessions, NOW, { named: () => "shows://a.mov" });
    expect(report.runs.map((run) => [run.trace_id, run.state, run.artifacts])).toEqual([
      ["trc_later", "finished", []],
      [TRACE, "finished", ["shows://a.mov"]],
    ]);
    expect(report.lines.map((one) => one.text)).toEqual([
      "event received: schedule.nuke.shot_comp",
      "scene.inspect failed: NODE_NOT_FOUND no Read1",
      "event received: schedule.nuke.shot_comp",
    ]);
    expect(activityReport(SHOT, entries, sessions, NOW, { trace: TRACE }).lines).toHaveLength(2);
    expect(activityReport(SHOT, entries, sessions, NOW, { trace: "nope" })).toMatchObject({ runs: [{ trace_id: "nope", state: "not_seen" }], lines: [] });
  });

  test("what is left out is counted", () => {
    const entries = Array.from({ length: 45 }, (_, at) => received(`k${at}`, { trace_id: `trc_${at}` }));
    const report = activityReport(SHOT, entries, sessions, NOW);
    expect(report.left_out).toEqual({ runs: 35, lines: 15 });
    expect(report.runs[0]!.trace_id).toBe("trc_44");
    expect(activityLines(report)).toContain("  and 35 older");
    expect(activityLines(report).at(-1)).toBe("  and 15 older");
  });

  test("a line's words are one line, cut to a length", () => {
    const words = activityText(line({ kind: "rpc_call", method: "scene.mutate", outcome: "error", level: "error", dcc: "nuke", data: { reason: `a\nb\u2028${"c".repeat(900)}` } }));
    expect(words).toMatch(/^nuke: scene\.mutate failed: a\\nb\\u2028c+…$/);
    expect(words).toHaveLength(400);
  });

  test("an event that waits says so", () => {
    expect(activityText(received("k1", { data: { topic: "t", waits: true } }))).toBe("event waits, its session is busy: t");
  });

  test("a decision says who, why and what became of the call", () => {
    const said = (data: Record<string, string | boolean>) => activityText(line({ kind: "approval_decision", data }));
    expect(said({ decision: "requested", action: "export" })).toBe("approval requested: export");
    expect(said({ decision: "rejected", decision_by: "cli:b", reason: "too dark", action: "export" })).toBe("approval rejected by cli:b (too dark): export");
    expect(said({ decision: "approved", action: "export", ran: false })).toBe("approval approved, but it failed: export");
    expect(said({ decision: "approved", action: "export", expired: true })).toContain("too late");
    expect(said({ decision: "approved", held: false })).toContain("nothing was waiting for it");
  });
});

describe("the end of the audit log", () => {
  const write = (name: string, ...entries: (AuditEntry | string)[]) =>
    writeFileSync(join(dir, name), entries.map((entry) => `${typeof entry === "string" ? entry : JSON.stringify(entry)}\n`).join(""));
  const keys = (entries: AuditEntry[] | null) => entries?.map((entry) => entry.idempotency_key);

  test("the days in order, other files and broken lines passed over, null for no log", () => {
    expect(readAuditLog(dir)).toBeNull();
    expect(readAuditLog(join(dir, "nope"))).toBeNull();
    write("audit-2026-12-28.jsonl", received("a"));
    write("audit-2026-12-29.jsonl", received("b"));
    write("audit.jsonl", received("c"), '{"half', received("d"));
    write("other.jsonl", received("x"));
    expect(keys(readAuditLog(dir))).toEqual(["a", "b", "c", "d"]);
  });

  test("a bound in bytes keeps the end, from the start of a line", () => {
    const one = JSON.stringify(received("a")).length + 1;
    write("audit-2026-12-29.jsonl", received("a"), received("b"));
    write("audit.jsonl", received("c"), received("d"));
    expect(keys(readAuditLog(dir, one))).toEqual(["d"]);
    expect(keys(readAuditLog(dir, one + 5))).toEqual(["d"]);
    expect(keys(readAuditLog(dir, one * 3))).toEqual(["b", "c", "d"]);
  });
});

describe("bjorn activity", () => {
  const run = async (...argv: string[]) => {
    const out: string[] = [];
    const err: string[] = [];
    const io = { out: (one: string) => out.push(one), err: (one: string) => err.push(one), env: { NATS_URL: "nats://127.0.0.1:1" }, now: () => NOW };
    return { code: await bjorn(["activity", "--logs", dir, "--sessions", join(dir, "sessions"), ...argv], io), out, err };
  };

  test("without the bus and the session's store it tells what the log has, says what is missing, and exits 1", async () => {
    mkdirSync(join(dir, "sessions"));
    writeFileSync(join(dir, "audit.jsonl"), `${JSON.stringify(received())}\n`);
    const { code, out, err } = await run("SYNTH/s000/sh010", "--json");
    expect(code).toBe(1);
    const document = JSON.parse(out[0]!) as Record<string, unknown>;
    expect(document).toMatchObject({ ...SHOT, runs: [{ trace_id: TRACE, state: "unknown" }], lines: [{ text: "event received: schedule.nuke.shot_comp" }] });
    expect(document).not.toHaveProperty("approvals");
    expect(err.join("\n")).toContain(`no session ${SESSION}`);
    expect(err.at(-1)).toBe("bjorn: without the bus the open approvals are not known, nor a decision no orchestrator has taken up: its run may read as waiting or expired");
  });

  test("a session without a store is missed unless its id reads as another shot's", async () => {
    // The second is a person's own --session: it reads as another shot's too, which docs-site/bjorn-cli.md says.
    const others = ["pi_sess_nuke_SYNTH_s000_sh020", "pi_sess_nuke_my_test_run", `${SESSION}_test`].map((session_id, at) => `${JSON.stringify(received(`k${at}`, { session_id }))}\n`);
    writeFileSync(join(dir, "audit.jsonl"), others.join(""));
    const err = (await run("SYNTH/s000/sh010")).err.join("\n");
    expect(err).toContain(`no session ${SESSION}_test in ${join(dir, "sessions")}: which shot it is of is not known, nor how its runs stand (`);
    expect(err).not.toContain("sh020");
    expect(err).not.toContain("my_test_run");
  });

  test("a log that cannot be read is said, and the rest is still told", async () => {
    writeFileSync(join(dir, "audit.jsonl"), "");
    const { code, out, err } = await run("SYNTH/s000/sh010", "--trace", TRACE, "--json", "--logs", join(dir, "audit.jsonl"));
    expect(code).toBe(1);
    expect(JSON.parse(out[0]!)).toMatchObject({ runs: [{ trace_id: TRACE, state: "not_seen" }], lines: [] });
    expect(err[0]).toMatch(/^bjorn: cannot read the audit log in .*audit\.jsonl \(ENOTDIR\)$/);
  });

  test("a session with no event in the log is not missed, no log is said, and a usage error is 2", async () => {
    writeFileSync(join(dir, "audit.jsonl"), `${JSON.stringify(line({ kind: "rpc_call", method: "worker.ping", outcome: "ok" }))}\n`);
    expect((await run("SYNTH/s000/sh010")).err.join("\n")).not.toContain("no session");
    rmSync(join(dir, "audit.jsonl"));
    expect((await run("SYNTH/s000/sh010")).err.join("\n")).toContain("no audit log in");
    for (const argv of [[], ["SYNTH/s000"], ["SYNTH/s000/sh010", "extra"]]) expect((await run(...argv)).code).toBe(2);
  });
});
