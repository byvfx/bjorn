// `bjorn activity show/sequence/shot [--trace <id>]` (spec 5.16, ADR-050): what happened on a shot,
// from the audit log, and how its runs stand, from the sessions' ledgers. Read-only, as
// `bjorn sessions` is. The words of a line follow the cockpit's (`_activity_text` in its core.py).
import { closeSync, fstatSync, openSync, readSync, readdirSync } from "node:fs";
import { join } from "node:path";
import { AuditEntry, type ControlTarget, DccKind, type JsonObject, MAX_PROCESSED_KEYS, type PiDccAppState } from "@vfx-harness/contracts";
import { AUDIT_FILE, flat, leaseExpired, targetText } from "@vfx-harness/orchestrator";
import type { requestSummary } from "./approve.ts";

/**
 * How a run stands:
 * - `working`: an event of it is not answered yet, or waits behind another event of its session;
 *   a decision that the host has not taken up yet is one
 * - `retrying`: its last try failed and another is to come
 * - `interrupted`: not answered, and no orchestrator holds its session
 * - `waiting_for_approval`: a call is held until a person decides
 * - `approval_expired`: nobody decided in time, so the held call will not run
 * - `finished`: every event was answered. Not that it went well: `artifacts` and the lines say that
 * - `skipped`: no event of it was run: the schedule's overlap policy dropped it behind work in flight
 * - `failed`: an event was given up; the lines say what ran before that
 * - `unknown`: the session's ledger cannot tell (no store here, or the event is older than it)
 * - `not_seen`: no line that was read names it: not taken up yet, or older than what was read
 */
export type RunState =
  | "working"
  | "retrying"
  | "interrupted"
  | "waiting_for_approval"
  | "approval_expired"
  | "finished"
  | "skipped"
  | "failed"
  | "unknown"
  | "not_seen";

export interface Run {
  trace_id: string;
  state: RunState;
  /** The topic of its first event. */
  topic?: string;
  started_at?: string;
  /** What its events exported: `shows://` addresses where the path map has the file, else as the session recorded it. */
  artifacts: string[];
}

export interface ActivityLine {
  ts: string;
  level: AuditEntry["level"];
  trace_id?: string;
  session_id: string;
  text: string;
}

export interface ActivityReport extends ControlTarget {
  /** The latest first. */
  runs: Run[];
  /** The latest first. */
  lines: ActivityLine[];
  /** How many runs and lines that were read are not in the lists. */
  left_out: { runs: number; lines: number };
  /** The open requests; left out when the bus could not be asked. */
  approvals?: ReturnType<typeof requestSummary>[];
}

const MAX_LINES = 30;
const MAX_RUNS = 10;
const TEXT_MAX = 400;
/** How much of the log is read, from its end: some 20,000 lines. */
export const LOG_BYTES = 8 * 1024 * 1024;
const ROTATED = /^audit-[0-9]{4}-[0-9]{2}-[0-9]{2}\.jsonl$/;

/** The last `max` bytes of a file, from the start of a line; null where it is not there. */
function tail(path: string, max: number): { text: string; bytes: number } | null {
  let file: number;
  try {
    file = openSync(path, "r");
  } catch (error) {
    if ((error as NodeJS.ErrnoException).code === "ENOENT") return null;
    throw error;
  }
  try {
    const { size } = fstatSync(file);
    // From one byte before: where that is a line's end, the line after it is a whole one.
    const start = Math.max(0, size - max - 1);
    const buffer = Buffer.alloc(size - start);
    let read = 0;
    while (read < buffer.length) {
      const count = readSync(file, buffer, read, buffer.length - read, start + read);
      if (count === 0) break;
      read += count;
    }
    const whole = start === 0 ? 0 : buffer.indexOf(0x0a) + 1;
    return { text: buffer.toString("utf8", whole, read), bytes: read };
  } finally {
    closeSync(file);
  }
}

/**
 * The end of the audit log in `dir`, oldest line first: today's file, then the days before it
 * until `max` bytes are read. Null where there is no log. A line that is no audit entry (the one
 * being written, one of a later version) is passed over.
 */
export function readAuditLog(dir: string, max = LOG_BYTES): AuditEntry[] | null {
  let names: string[];
  try {
    names = readdirSync(dir);
  } catch (error) {
    if ((error as NodeJS.ErrnoException).code === "ENOENT") return null;
    throw error;
  }
  const files = [...(names.includes(AUDIT_FILE) ? [AUDIT_FILE] : []), ...names.filter((name) => ROTATED.test(name)).sort().reverse()];
  if (files.length === 0) return null;
  const days: AuditEntry[][] = [];
  let left = max;
  for (const name of files) {
    if (left <= 0) break;
    const end = tail(join(dir, name), left);
    if (end === null) continue; // moved to its day's name since the folder was read
    left -= end.bytes;
    days.push(
      end.text.split("\n").flatMap((line) => {
        try {
          const parsed = AuditEntry.safeParse(JSON.parse(line));
          return parsed.success ? [parsed.data] : [];
        } catch {
          return [];
        }
      }),
    );
  }
  return days.reverse().flat();
}

const text = (value: unknown): string => (typeof value === "string" ? value : "");

function decisionText(data: JsonObject): string {
  const decision = text(data.decision) || "decision";
  const by = text(data.decision_by);
  const reason = text(data.reason);
  const said = `approval ${decision}${by ? ` by ${by}` : ""}${reason ? ` (${reason})` : ""}`;
  if (data.held === false) return `${said}: nothing was waiting for it`;
  const action = text(data.action);
  if (data.expired === true) return `${said}, too late (it had expired), not run: ${action}`;
  if (decision === "approved" && data.ran === false) return `${said}, but it failed: ${action}`;
  return `${said}: ${action}`;
}

function eventText(entry: AuditEntry, data: JsonObject): string {
  const topic = text(data.topic) || "?";
  const attempt = typeof data.attempt === "number" ? data.attempt : undefined;
  if (entry.outcome === "error") {
    const wait = typeof data.retry_in_ms === "number" ? `, retry in ${data.retry_in_ms / 1000} s` : "";
    return `event failed${attempt === undefined ? "" : ` (attempt ${attempt})`}${wait}: ${text(data.error) || topic}`;
  }
  if (data.waits === true) return `event waits, its session is busy: ${topic}`;
  return `event received${attempt !== undefined && attempt > 1 ? ` again (attempt ${attempt})` : ""}: ${topic}`;
}

function respawnText(entry: AuditEntry, data: JsonObject): string {
  const why = text(data.reason) ? ` (${text(data.reason)})` : "";
  if (data.halted === true || data.circuit_open === true || entry.outcome === "error") return `sidecar halted${why}: not restarted`;
  return `sidecar crashed${why}, restart to come`;
}

function rollbackText(entry: AuditEntry, data: JsonObject): string {
  if (entry.outcome === "error") return "the rollback to the last checkpoint failed";
  if (data.rolled_back === false) return "session taken over, with no checkpoint to roll back to";
  return "rolled back to the last checkpoint";
}

function callText(entry: AuditEntry, data: JsonObject): string {
  if (entry.outcome !== "error") return `${entry.method} ok`;
  // The worker's reason (ADR-039); a call that failed without one has the error's name.
  const why = [text(data.detail), text(data.reason)].filter(Boolean).join(" ") || text(data.error);
  return `${entry.method} failed${why ? `: ${why}` : ""}`;
}

function wordsOf(entry: AuditEntry): string {
  const data = entry.data ?? {};
  switch (entry.kind) {
    case "event_received":
      return eventText(entry, data);
    case "rpc_call":
      return callText(entry, data);
    case "approval_decision":
      return decisionText(data);
    case "dlq_routed":
      return `given up: ${[text(data.reason), text(data.error)].filter(Boolean).join(": ") || "see the audit log"}`;
    case "sidecar_respawn":
      return respawnText(entry, data);
    case "checkpoint_rollback":
      return rollbackText(entry, data);
    case "llm_escalation":
      return `escalated to ${text(data.model) || "another model"}`;
    case "cloud_escalation_blocked":
      return "a cloud model was asked for and refused";
  }
}

/** An entry in words, on one line and cut to a length. */
export function activityText(entry: AuditEntry): string {
  const words = flat(`${entry.dcc === undefined ? "" : `${entry.dcc}: `}${wordsOf(entry)}`);
  return words.length <= TEXT_MAX ? words : `${words.slice(0, TEXT_MAX - 1)}…`;
}

/** The host's calls around every step: one that went well says nothing anybody asks about. */
const ROUTINE: ReadonlySet<string | undefined> = new Set(["worker.ping", "scene.checkpoint", "scene.inspect"]);
const routine = (entry: AuditEntry) => entry.kind === "rpc_call" && entry.outcome === "ok" && ROUTINE.has(entry.method);

const AGENTS_OWN = new RegExp(`^pi_sess_(?:${DccKind.options.join("|")})_`);

/** Whose an id reads as, by itself: the shot's own, another shot's in full, or no telling. */
export type IdReads = "own" | "another" | "unsaid";

function idReads(id: string, { show, sequence, shot }: ControlTarget): IdReads {
  const agents = AGENTS_OWN.exec(id);
  if (agents === null) return "unsaid";
  const names = id.slice(agents[0].length);
  const own = `${show}_${sequence}_${shot}`;
  if (names === own) return "own";
  return names.startsWith(`${own}_`) || names.split("_").length < 3 ? "unsaid" : "another";
}

/**
 * The sessions of the shot among those the log names, each with its state (null where its store
 * is not there or has none yet). A session's state names its shot and settles it: a session id
 * joins the names with `_`, so `a_b/c` and `a/b_c` spell one alike, and `bjorn run --session` may
 * give a run any id. Without a state the id is taken at its word. A tool's (ADR-046) is left out:
 * its id does not say where the tool's name ends, and nothing here can.
 * `read` is told whether the log has an event of the session (one whose sidecar was only started
 * has no store yet) and whose its id reads as.
 */
export async function sessionsOf(
  target: ControlTarget,
  entries: readonly AuditEntry[],
  read: (sessionId: string, hadEvent: boolean, reads: IdReads) => Promise<PiDccAppState | null>,
): Promise<Map<string, PiDccAppState | null>> {
  const found = new Map<string, PiDccAppState | null>();
  const eventful = new Set(eventsOf(entries).map((event) => event.session));
  for (const id of new Set(entries.flatMap((entry) => (entry.session_id === undefined ? [] : [entry.session_id])))) {
    if (id.startsWith("tool_sess_")) continue;
    const reads = idReads(id, target);
    const state = await read(id, eventful.has(id), reads);
    const at = state?.pipeline_target;
    const shots = at === undefined ? reads === "own" : at.show === target.show && at.sequence === target.sequence && at.shot === target.shot;
    if (shots) found.set(id, state);
  }
  return found;
}

/** An event as the log has it: the last thing that was written of it. */
interface Seen {
  key: string;
  session: string;
  ts: string;
  last: "received" | "failed" | "given_up";
}

type Standing = "processed" | "skipped" | "failed" | "retrying" | "interrupted" | "working" | "unknown";

function standing(event: Seen, state: PiDccAppState | null, now: Date): Standing {
  if (event.last === "given_up") return "failed";
  if (state === null) return "unknown";
  const entry = Object.hasOwn(state.processed_keys, event.key) ? state.processed_keys[event.key] : undefined;
  if (entry !== undefined) return entry.status === "completed" ? "processed" : entry.status;
  // The ledger holds the last keys only: one older than all of them was dropped, not left open.
  const kept = Object.values(state.processed_keys);
  if (kept.length >= MAX_PROCESSED_KEYS && kept.every((other) => Date.parse(other.completed_at) >= Date.parse(event.ts))) return "unknown";
  if (leaseExpired(state.lease, now)) return "interrupted";
  return event.last === "failed" ? "retrying" : "working";
}

/** What `bjorn activity` knows besides the log and the sessions. */
export interface RunOptions {
  /** An exported file as an address, where it has one: a sidecar names it by its path. */
  named?: (file: string) => string;
  /** The approval ids a person decided in time (`decidedInTime`): the log has a decision only once the host takes it up. */
  decided?: ReadonlySet<string>;
}

/**
 * How the approvals of the trace stand, the most open first: one still waits for a person, one is
 * decided and the host has yet to take that up, one was decided and its decision's event given up
 * (`givenUp` has the keys of such events), one ran out, or none does. One runs out past its
 * expiry, when the host drops its call for that, and when the decision comes too late.
 */
function approvalsOf(
  entries: readonly AuditEntry[],
  now: Date,
  decided: ReadonlySet<string>,
  givenUp: ReadonlySet<string>,
): "open" | "decided" | "given_up" | "expired" | "none" {
  const requests = new Map<string, "open" | "decided" | "given_up" | "expired" | "taken_up">();
  for (const { kind, data } of entries) {
    if (kind !== "approval_decision" || data === undefined || data.held === false) continue;
    const id = text(data.approval_id);
    if (data.decision !== "requested") requests.set(id, data.decision === "expired" || data.expired === true ? "expired" : "taken_up");
    else if (decided.has(id)) requests.set(id, "decided");
    else requests.set(id, Date.parse(text(data.expires_at)) <= now.getTime() ? "expired" : "open");
  }
  // The keys `approvalDecision` gives. A call still held then has nothing left to run it.
  for (const key of givenUp) {
    const [, id] = /^(.+):(?:approved|rejected)$/.exec(key) ?? [];
    if (id !== undefined) requests.set(id, "given_up");
  }
  const states = new Set(requests.values());
  return (["open", "decided", "given_up", "expired"] as const).find((one) => states.has(one)) ?? "none";
}

/** How a run stands whose session `holder` holds a call of it; undefined where the call will not run. */
function heldState(approvals: ReturnType<typeof approvalsOf>, holder: PiDccAppState, now: Date): RunState | undefined {
  if (approvals === "expired" || approvals === "given_up") return undefined;
  if (approvals !== "decided") return "waiting_for_approval";
  return leaseExpired(holder.lease, now) ? "interrupted" : "working";
}

/** The events that `entries` tell of, by session and key. */
function eventsOf(entries: readonly AuditEntry[]): Seen[] {
  const events = new Map<string, Seen>();
  for (const { kind, session_id: session, idempotency_key: key, ts, outcome } of entries) {
    if ((kind !== "event_received" && kind !== "dlq_routed") || session === undefined || key === undefined) continue;
    const last = kind === "dlq_routed" ? "given_up" : outcome === "error" ? "failed" : "received";
    events.set(JSON.stringify([session, key]), { key, session, ts, last });
  }
  return [...events.values()];
}

/** How the run `traceId` stands, from its lines (oldest first) and the sessions they name. */
export function runOf(
  traceId: string,
  entries: readonly AuditEntry[],
  sessions: ReadonlyMap<string, PiDccAppState | null>,
  now: Date,
  { named = (file) => file, decided = new Set() }: RunOptions = {},
): Run {
  const events = eventsOf(entries);
  if (events.length === 0) return { trace_id: traceId, state: "not_seen", artifacts: [] };
  const states = events.map((event) => sessions.get(event.session) ?? null);
  const stands = events.map((event, at) => standing(event, states[at]!, now));
  const standings = new Set(stands);
  const holder = states.find((state) => state?.in_flight.some((task) => task.trace_id === traceId && task.status === "awaiting_approval"));
  const givenUp = new Set(events.filter((_, at) => stands[at] === "failed").map((event) => event.key));
  const approvals = approvalsOf(entries, now, decided, givenUp);
  const first = (...wanted: Exclude<Standing, "processed">[]) => wanted.find((one) => standings.has(one));
  const state: RunState =
    first("working", "retrying", "interrupted") ??
    (holder ? heldState(approvals, holder, now) : undefined) ??
    first("failed", "unknown") ??
    (approvals === "expired" ? "approval_expired" : standings.has("processed") ? "finished" : "skipped");
  const artifacts = events.flatMap(({ key }, at) => {
    const ledger = states[at]?.processed_keys ?? {};
    const uri = Object.hasOwn(ledger, key) ? ledger[key]!.artifact_uri : undefined;
    return uri === undefined ? [] : [named(uri)];
  });
  const topic = text(entries.find((entry) => entry.kind === "event_received")?.data?.topic);
  return { trace_id: traceId, state, ...(topic === "" ? {} : { topic }), started_at: entries[0]!.ts, artifacts: [...new Set(artifacts)] };
}

/** What happened on `target`: its runs and its lines, or one run's with `traceId`. */
export function activityReport(
  target: ControlTarget,
  entries: readonly AuditEntry[],
  sessions: ReadonlyMap<string, PiDccAppState | null>,
  now: Date,
  options: RunOptions & { trace?: string | undefined } = {},
): ActivityReport {
  const { trace: traceId } = options;
  const mine = entries.filter(
    (entry) => entry.session_id !== undefined && sessions.has(entry.session_id) && (traceId === undefined || entry.trace_id === traceId),
  );
  const traces = new Map<string, AuditEntry[]>();
  for (const entry of mine) {
    if (entry.trace_id === undefined) continue;
    const held = traces.get(entry.trace_id) ?? [];
    traces.delete(entry.trace_id); // put back at the end: the run with the latest line is last
    held.push(entry);
    traces.set(entry.trace_id, held);
  }
  // The supervisor's own calls have a trace and no event: they are nobody's run.
  const seen = [...traces].reverse().filter(([, lines]) => eventsOf(lines).length > 0);
  const runs = seen.slice(0, MAX_RUNS).map(([id, lines]) => runOf(id, lines, sessions, now, options));
  if (traceId !== undefined && runs.length === 0) runs.push(runOf(traceId, [], sessions, now));
  const told = mine.filter((entry) => !routine(entry)).reverse();
  return {
    ...target,
    runs,
    lines: told.slice(0, MAX_LINES).map((entry) => ({
      ts: entry.ts,
      level: entry.level,
      ...(entry.trace_id === undefined ? {} : { trace_id: entry.trace_id }),
      session_id: entry.session_id!,
      text: activityText(entry),
    })),
    left_out: { runs: Math.max(0, seen.length - MAX_RUNS), lines: Math.max(0, told.length - MAX_LINES) },
  };
}

const STATES: Record<RunState, string> = {
  working: "working",
  retrying: "failed a try, another is to come",
  interrupted: "interrupted: no orchestrator holds its session",
  waiting_for_approval: "waiting for approval",
  approval_expired: "its approval expired undecided: the held call will not run",
  finished: "finished",
  skipped: "skipped, nothing was run: its session had work in flight",
  failed: "failed: given up",
  unknown: "not known: its session's ledger does not say",
  not_seen: "not seen: not taken up yet, or older than the log that was read",
};

/** The report for a person, without the open approvals, which `bjorn approve` words. */
export function activityLines(report: ActivityReport): string[] {
  const { runs, lines, left_out: more } = report;
  return [
    `${targetText(report)}: ${runs.length === 0 ? "no runs" : "runs, the latest first"}`,
    ...runs.map((run) => {
      const made = run.artifacts.length === 0 ? "" : `, published ${run.artifacts.join(", ")}`;
      return flat(`  ${run.trace_id}  ${STATES[run.state]}${made}`);
    }),
    ...(more.runs === 0 ? [] : [`  and ${more.runs} older`]),
    ...(lines.length === 0 ? [] : ["what happened, the latest first:"]),
    ...lines.map((line) => `  ${line.ts}  ${line.level === "info" ? "" : `${line.level}  `}${line.text}`),
    ...(more.lines === 0 ? [] : [`  and ${more.lines} older`]),
  ];
}
