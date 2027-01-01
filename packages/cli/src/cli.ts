// bjorn: the task-first CLI (spec 5.8, ADR-018, ADR-025). Every command returns an exit code;
// nothing here exits the process, so tests drive it as a function.
import { readFileSync } from "node:fs";
import { userInfo } from "node:os";
import { resolve } from "node:path";
import { setTimeout as sleep } from "node:timers/promises";
import { fileURLToPath } from "node:url";
import { parseArgs } from "node:util";
import {
  JetStreamApiError,
  type JetStreamClient,
  JetStreamError,
  type JetStreamManager,
  jetstream,
  jetstreamManager,
} from "@nats-io/jetstream";
import { type NatsConnection, NoRespondersError, PermissionViolationError, RequestError, connect } from "@nats-io/transport-node";
import {
  RecipeError,
  ScheduleConfigError,
  jetStreamPublisher,
  loadRecipe,
  loadSchedules,
  printableNatsUrl,
  resolveParameters,
} from "@vfx-harness/cron-bridge";
import { ContentFlags, type ControlTarget, DccKind, type EventEnvelope, LogicalUri, Verb, type WorkersReply } from "@vfx-harness/contracts";
import {
  APPROVAL_TTL_SEC,
  Agents,
  AgentsConfigError,
  AuditLog,
  type AuditInput,
  PathMapError,
  PathResolver,
  Redactor,
  flat,
  jetStreamApprovals,
  parseTarget,
  targetText,
} from "@vfx-harness/orchestrator";
import { activityLines, activityReport, readAuditLog, sessionsOf } from "./activity.ts";
import {
  ApprovalError,
  askedById,
  chooseRequest,
  decide,
  decidedInTime,
  describeRequest,
  openRequests,
  previewIsLogical,
  previewLine,
  readApprovals,
  requestSummary,
} from "./approve.ts";
import { listRecipes, parameterLines, recipeLine } from "./recipes.ts";
import { parseParams, recipeEnvelope } from "./run.ts";
import { addSchedule, entryFor, fireNow, scheduleLine } from "./schedule.ts";
import { SessionError, listSessionIds, readSession, sessionDetail, sessionLine } from "./sessions.ts";
import { ShotError, shotLines, shotReport, shotTarget } from "./shot.ts";
import {
  MAX_TTL_SEC,
  TOKEN,
  type ApprovalState,
  approvalLine,
  approvalReport,
  approvalState,
  auditLines,
  isToolRequest,
  latestRequest,
  toolApprovalRequest,
  toolTraceId,
} from "./tool_approval.ts";
import { whereLine, whereOnDisk } from "./where.ts";
import { askWorkers, replyLines, workersRequest } from "./workers.ts";

const repo = (path: string) => fileURLToPath(new URL(`../../../${path}`, import.meta.url));

export const USAGE = `usage:
  bjorn run --recipe <path> [--param name=value ...] [--session <id>] [--workfile <uri>]
  bjorn schedule list
  bjorn schedule add <recipe> --cron "<expr>" --target show/sequence/shot [--target ...]
                       [--timezone <IANA>] [--overlap skip|queue] [--param name=value ...] [--id <id>]
  bjorn schedule run-now <schedule_id>
  bjorn sessions list | inspect <session_id>
  bjorn approve [<trace_id>] [--approval <id>] [--reason "..."]
  bjorn reject <trace_id> --reason "..." [--approval <id>]
  bjorn approval request --target show/sequence/shot --tool <name> --subject <what> --summary "..."
                           [--preview <file or uri>] [--ttl <sec>] [--shot-record <path>]
  bjorn approval wait <approval_id> [--timeout <sec>]
  bjorn workers status|ping [<dcc>] [--target show/sequence/shot] [--session <id>]
  bjorn workers restart <dcc> --target show/sequence/shot [--session <id>]
  bjorn where <file> [--path-map <path>]
  bjorn recipes [--dir <folder>] [--agent <name>]
  bjorn shot show/sequence/shot [--path-map <path>]
  bjorn activity show/sequence/shot [--trace <trace_id>]

  --json              one JSON document on stdout in place of the lines (run, approve, reject, approval,
                      workers, where, recipes, shot, activity): what a panel or a script reads
  --via <name>        what you act through, when it is not this command typed by hand: a run, a
                      decision or a request is then <name>:<user>'s (default cli)
  --agents <path>     agents.json (default packages/orchestrator/config/agents.json, or BJORN_AGENTS)
  --schedules <path>  schedules.json (default packages/cron-bridge/schedules.json, or BJORN_SCHEDULES)
  --sessions <dir>    the orchestrator's session stores (default data/sessions, or BJORN_SESSIONS)
  --path-map <path>   path_map.json (default packages/orchestrator/config/path_map.json, or BJORN_PATH_MAP)
  --dir <folder>      the recipes \`bjorn recipes\` lists (default recipes, or BJORN_RECIPES)
  --logs <dir>        the audit log \`activity\` reads, and a tool's request and its decision are written
                      to (default logs, or BJORN_LOGS)
  NATS_URL or NATS_PORT say where the bus is; BJORN_USER names you (default: your login).
  Exit 2 is a command to fix; \`workers\` exits 1 when no orchestrator answers, one answers with an
  error, or a ping fails; \`where\` exits 1 for a file that is no agent's workfile of a shot, and
  \`recipes\` when a file of the folder is not a recipe; \`shot\` when the shot has no folder;
  \`activity\` when the log, a session or the open approvals could not be read. \`approval wait\`
  exits 0 when the request was approved, 1 when it was rejected, and 2 when it expired, the wait
  timed out, or there is none.`;

/** Where the CLI writes; a test passes its own. */
export interface Io {
  out(line: string): void;
  err(line: string): void;
  env: Readonly<Record<string, string | undefined>>;
  now(): Date;
}

export const processIo: Io = {
  out: (line) => console.log(line),
  err: (line) => console.error(line),
  env: process.env,
  now: () => new Date(),
};

class UsageError extends Error {
  override name = "UsageError";
}

/** The errors a person can act on: one line, exit 2. Anything else is a bug and is thrown. */
const KNOWN = [UsageError, RecipeError, ScheduleConfigError, AgentsConfigError, ApprovalError, SessionError, PathMapError, ShotError];

/** The commands whose answer `--json` gives as one document. */
const JSON_COMMANDS = ["run", "approve", "reject", "approval", "workers", "where", "recipes", "shot", "activity"];
/** How often `approval wait` reads VFX_APPROVALS again. */
const WAIT_POLL_MS = 3000;
/** The variables `harness` read before ADR-047 renamed them `BJORN_*`. */
const OLD_VARIABLES = ["AGENTS", "SCHEDULES", "SESSIONS", "PATH_MAP", "LOGS", "RECIPES", "USER"] as const;
/** What `--via` may name: short and lowercase, and not the cron bridge's own word. */
const VIA = /^[a-z][a-z0-9_]{0,31}$/;

export async function bjorn(argv: readonly string[], io: Io = processIo): Promise<number> {
  try {
    return await dispatch(argv, io);
  } catch (error) {
    if (KNOWN.some((kind) => error instanceof kind)) {
      io.err(`bjorn: ${(error as Error).message}`);
      if (error instanceof UsageError) io.err(USAGE);
      return 2;
    }
    throw error;
  }
}

const OPTIONS = {
  recipe: { type: "string" },
  param: { type: "string", multiple: true },
  session: { type: "string" },
  workfile: { type: "string" },
  cron: { type: "string" },
  target: { type: "string", multiple: true },
  timezone: { type: "string" },
  overlap: { type: "string" },
  id: { type: "string" },
  approval: { type: "string" },
  trace: { type: "string" },
  reason: { type: "string" },
  agents: { type: "string" },
  schedules: { type: "string" },
  sessions: { type: "string" },
  "path-map": { type: "string" },
  dir: { type: "string" },
  agent: { type: "string" },
  tool: { type: "string" },
  subject: { type: "string" },
  summary: { type: "string" },
  preview: { type: "string" },
  ttl: { type: "string" },
  "shot-record": { type: "string" },
  timeout: { type: "string" },
  logs: { type: "string" },
  via: { type: "string" },
  json: { type: "boolean" },
  help: { type: "boolean", short: "h" },
} as const;

function parse(argv: readonly string[]) {
  try {
    return parseArgs({ args: [...argv], allowPositionals: true, options: OPTIONS });
  } catch (error) {
    // An unknown flag, or one missing its value: node's message, as a usage error.
    throw new UsageError((error as Error).message);
  }
}

// oxlint-disable-next-line complexity -- one flat case per command
async function dispatch(argv: readonly string[], io: Io): Promise<number> {
  const { values, positionals } = parse(argv);
  const option = (name: Exclude<keyof typeof OPTIONS, "param" | "target" | "json" | "help">) => values[name];
  const list = (name: "param" | "target") => values[name] ?? [];
  const [command, verb, argument] = positionals;
  if (values.help === true) {
    io.out(USAGE);
    return 0;
  }
  if (command === undefined) throw new UsageError("no command");
  const json = values.json === true;
  if (json && !JSON_COMMANDS.includes(command)) throw new UsageError(`--json is for ${JSON_COMMANDS.join(", ")}`);
  /** The answer: one document with `--json`, else the lines a person reads. */
  const say = (document: unknown, lines: readonly string[]) => {
    if (json) io.out(JSON.stringify(document));
    else for (const line of lines) io.out(line);
  };
  const via = option("via") ?? "cli";
  if (!VIA.test(via) || via === "schedule") {
    throw new UsageError(`--via ${via}: a short lowercase name for what you act through, such as cockpit`);
  }
  // `pnpm bjorn` runs in the repo root; INIT_CWD is the folder the command was typed in, which
  // is what a relative path on the command line means.
  const here = (path: string) => resolve(io.env.INIT_CWD ?? process.cwd(), path);
  const given = (name: "agents" | "schedules" | "sessions" | "path-map" | "dir" | "logs", variable: string) => {
    const path = option(name) ?? io.env[variable];
    return path === undefined ? undefined : here(path);
  };
  const agentsPath = given("agents", "BJORN_AGENTS") ?? repo("packages/orchestrator/config/agents.json");
  const schedulesPath = given("schedules", "BJORN_SCHEDULES") ?? repo("packages/cron-bridge/schedules.json");
  const sessionsDir = given("sessions", "BJORN_SESSIONS") ?? repo("data/sessions");
  const mapPath = given("path-map", "BJORN_PATH_MAP") ?? repo("packages/orchestrator/config/path_map.json");
  const user = io.env.BJORN_USER ?? userInfo().username;
  // ADR-047 renamed the variables with the command and reads none of the old names: one still
  // set (an older cockpit, a script, a profile) is said, so a default is never taken in silence.
  for (const name of OLD_VARIABLES) {
    if (io.env[`HARNESS_${name}`] !== undefined) io.err(`bjorn: warning: HARNESS_${name} is no longer read: set BJORN_${name} (ADR-047)`);
  }
  /**
   * A line in the orchestrator's audit log (its default folder too), for what no host writes: a
   * tool's request, its decision, its expiry (ADR-046). The step it records has happened, so a
   * line that cannot be written is said, and the command's answer stands.
   */
  const record = (line: AuditInput) => {
    const dir = given("logs", "BJORN_LOGS") ?? repo("logs");
    try {
      new AuditLog({ dir, redactor: new Redactor(io.env), now: () => io.now() }).write(line);
    } catch (error) {
      io.err(`bjorn: the ${String(line.data?.decision)} line could not be written to the audit log in ${dir}: ${(error as Error).message}`);
    }
  };
  const dccOf = (agent: string) => {
    const found = Agents.load(agentsPath).get(agent);
    if (found === undefined) throw new UsageError(`no agent ${agent} in ${agentsPath}`);
    return found.dcc;
  };

  switch (command) {
    case "run": {
      const path = option("recipe");
      if (path === undefined) throw new UsageError("run needs --recipe <path>");
      const recipe = loadRecipe(here(path));
      const parameters = resolveParameters(recipe, parseParams(list("param")));
      const session = option("session");
      const workfile = option("workfile");
      const envelope = recipeEnvelope(recipe, parameters, {
        dcc: dccOf(recipe.target_agent),
        user,
        via,
        now: io.now(),
        ...(session === undefined ? {} : { session }),
        ...(workfile === undefined ? {} : { workfile }),
      });
      return withBus(io, async ({ js }) => {
        await jetStreamPublisher(js).publish(envelope.topic, bytes(envelope), envelope.durability.idempotency_key);
        say(
          {
            event_id: envelope.event_id,
            topic: envelope.topic,
            trace_id: envelope.trace.trace_id,
            session_id: envelope.durability.session_id,
            idempotency_key: envelope.durability.idempotency_key,
            requires_approval: envelope.governance.requires_approval,
          },
          [
            `published ${envelope.event_id} on ${envelope.topic}`,
            `  trace ${envelope.trace.trace_id}, session ${envelope.durability.session_id}, key ${envelope.durability.idempotency_key}`,
            ...(envelope.governance.requires_approval
              ? [`  an export or final render in it waits for approval: bjorn approve ${envelope.trace.trace_id}`]
              : []),
          ],
        );
        return 0;
      });
    }
    case "schedule": {
      if (verb === "list") {
        for (const schedule of loadSchedules(schedulesPath)) io.out(scheduleLine(schedule, io.now()));
        return 0;
      }
      if (verb === "add") {
        if (argument === undefined) throw new UsageError("schedule add needs a recipe path");
        const cron = option("cron");
        if (cron === undefined) throw new UsageError('schedule add needs --cron "<expr>"');
        const overlap = option("overlap") ?? "skip";
        if (overlap !== "skip" && overlap !== "queue") throw new UsageError("--overlap is skip or queue");
        const recipePath = here(argument);
        const recipe = loadRecipe(recipePath);
        const id = option("id");
        const entry = entryFor(
          {
            recipe,
            recipePath,
            dcc: dccOf(recipe.target_agent),
            cron,
            timezone: option("timezone") ?? "UTC",
            overlap,
            targets: list("target"),
            parameters: parseParams(list("param")),
            ...(id === undefined ? {} : { id }),
          },
          schedulesPath,
        );
        const schedules = addSchedule(schedulesPath, entry);
        const added = schedules.find((schedule) => schedule.id === entry.id)!;
        io.out(`added ${entry.id} to ${schedulesPath}`);
        io.out(`  ${scheduleLine(added, io.now())}`);
        io.out("  a running cron bridge reads schedules.json at start: restart it to pick this up");
        return 0;
      }
      if (verb === "run-now") {
        if (argument === undefined) throw new UsageError("schedule run-now needs a schedule id");
        const schedule = loadSchedules(schedulesPath).find((candidate) => candidate.id === argument);
        if (schedule === undefined) throw new UsageError(`no schedule ${argument} in ${schedulesPath}`);
        const envelopes = fireNow(schedule, io.now());
        return withBus(io, async ({ js }) => {
          const publisher = jetStreamPublisher(js);
          for (const envelope of envelopes) {
            const { duplicate } = await publisher.publish(envelope.topic, bytes(envelope), envelope.durability.idempotency_key);
            io.out(`${duplicate ? "already on the bus" : "published"}: ${envelope.durability.idempotency_key} (trace ${envelope.trace.trace_id})`);
          }
          // The bridge's own key: a schedule keyed by hour or day that has run in this bucket
          // already is dropped by the session as a duplicate. Say so, rather than seem to run.
          if (!schedule.idempotency_template.includes("{{fire_iso_minute}}")) {
            io.out("  it keys by hour or day: where it has run in this one already, the session drops it as a duplicate");
            io.out("  (bjorn run --recipe runs a recipe again whatever its schedule did)");
          }
          return 0;
        });
      }
      throw new UsageError(`schedule ${verb ?? ""}: list, add or run-now`);
    }
    case "sessions": {
      if (verb === "list") {
        const ids = listSessionIds(sessionsDir);
        if (ids.length === 0) io.out(`no sessions in ${sessionsDir}`);
        for (const id of ids) io.out(sessionLine(id, await readSession(sessionsDir, id), io.now()));
        return 0;
      }
      if (verb === "inspect") {
        if (argument === undefined) throw new UsageError("sessions inspect needs a session id");
        io.out(sessionDetail(argument, await readSession(sessionsDir, argument), io.now()));
        return 0;
      }
      throw new UsageError(`sessions ${verb ?? ""}: list or inspect`);
    }
    case "approve":
    case "reject": {
      const decision = command === "approve" ? "approved" : "rejected";
      const trace = verb;
      const reason = option("reason") ?? null;
      if (trace === undefined && decision === "rejected") throw new UsageError("reject needs a trace id");
      // `--approval` names the request; without the trace it would only list, and seem to approve.
      if (trace === undefined && option("approval") !== undefined) throw new UsageError("--approval goes with a trace id");
      return withBus(io, async ({ js, jsm }) => {
        const envelopes = await readApprovals(js, jsm);
        if (trace === undefined) {
          const open = openRequests(envelopes, io.now());
          // A preview named as a logical URI is shown as this machine's path, where the path map
          // has one: read only then, and a map that does not load leaves the URI as it is.
          const resolver = open.some(previewIsLogical) ? pathMapFor(io, mapPath, "a preview is listed as its request names it") : undefined;
          say({ open: open.map((request) => requestSummary(request, resolver)) }, [
            open.length === 0 ? "no open approval requests" : "open approval requests (bjorn approve <trace_id>):",
            ...open.flatMap((request) => requestLines(request, resolver)),
          ]);
          return 0;
        }
        // Stamped with the time it was found open, so a decision sent is never one past its expiry.
        const now = io.now();
        const request = chooseRequest(envelopes, trace, now, option("approval"));
        const { sent, duplicate } = await decide(js, request, decision, `${via}:${user}`, reason, now);
        // What counts is the first decision after the request on the stream: another sent at the
        // same moment, or one the bus dropped as a duplicate (the same decision by someone else,
        // or an older one's key), is not this one.
        let counted: EventEnvelope | null;
        try {
          counted = askedById(await readApprovals(js, jsm)).get(String(request.payload.approval_id))?.decision ?? null;
        } catch (error) {
          // Sent, and not read back: its line is still owed, since no host writes a tool's.
          if (isToolRequest(request) && !duplicate) record(auditLines.decided(request, sent));
          throw error;
        }
        // The same decision by two people has one event id: whose it is, is its stamp and its name.
        const theirs = counted !== null && (counted.timestamp !== sent.timestamp || counted.payload.decision_by !== sent.payload.decision_by);
        if (counted === null || counted.event_id !== sent.event_id || duplicate || theirs) {
          throw new ApprovalError(
            counted === null
              ? `the bus took the ${decision} decision for ${String(request.payload.approval_id)} as one it had already: nothing was sent; try again in 15 minutes`
              : `${String(request.payload.approval_id)} was ${counted.topic === "workflow.approved" ? "approved" : "rejected"} by ${flat(String(counted.payload.decision_by))} first: that decision stands`,
          );
        }
        // An agent's decision line is its host's to write; a tool's has no host (ADR-046).
        if (isToolRequest(request) && !duplicate) record(auditLines.decided(request, sent));
        say(
          {
            decision,
            approval_id: sent.payload.approval_id,
            trace_id: trace,
            action_summary: sent.payload.action_summary,
            decision_by: sent.payload.decision_by,
          },
          [`${decision} ${String(sent.payload.approval_id)} for trace ${trace}: ${String(sent.payload.action_summary)}`],
        );
        return 0;
      });
    }
    case "approval": {
      if (verb === "request") {
        if (argument !== undefined) throw new UsageError(`approval request takes no ${argument}: name what is asked about with --subject`);
        const targets = list("target");
        const target = targets.length === 1 ? parseTarget(targets[0]!) : null;
        if (target === null) throw new UsageError("approval request needs one --target show/sequence/shot");
        const token = (name: "tool" | "subject") => {
          const value = option(name);
          if (value !== undefined && new Redactor(io.env).redact(value) !== value) {
            throw new UsageError(`approval request --${name}: the value of a secret of the environment, and it would go on the bus`);
          }
          if (value === undefined || !TOKEN.test(value)) {
            throw new UsageError(`approval request needs --${name} <name> of lowercase letters, digits and _${value === undefined ? "" : `, not "${flat(value)}"`}`);
          }
          return value;
        };
        const tool = token("tool");
        const subject = token("subject");
        const summary = option("summary");
        if (summary === undefined || summary.trim() === "") throw new UsageError('approval request needs --summary "<what a person approves>"');
        const ttl = seconds("ttl", option("ttl"), 1, MAX_TTL_SEC) ?? APPROVAL_TTL_SEC;
        // The path map is read only where it is needed: for a preview, and for the default record.
        let resolver: PathResolver | undefined;
        const paths = () => (resolver ??= loadPathMap(mapPath));
        // The cockpit opens a preview only under a root of the path map (ADR-040): nothing else is asked with.
        const previewGiven = option("preview");
        // A name with a secret of the environment in it is refused, not sent, changed or echoed (6.6).
        if (previewGiven !== undefined && new Redactor(io.env).redact(previewGiven) !== previewGiven) {
          throw new UsageError("--preview: the name holds the value of a secret of the environment, and it would go on the bus");
        }
        let preview: string | null = null;
        if (previewGiven !== undefined && LogicalUri.safeParse(previewGiven).success) {
          const root = previewGiven.slice(0, previewGiven.indexOf("://"));
          if (!Object.hasOwn(paths().map.roots, root)) {
            throw new UsageError(`--preview ${previewGiven}: ${mapPath} has no root ${root}, and the cockpit opens nothing else`);
          }
          preview = previewGiven;
        } else if (previewGiven !== undefined) {
          preview = paths().toLogical(here(previewGiven));
          if (preview === null) throw new UsageError(`--preview ${flat(previewGiven)}: no root of ${mapPath} holds it, and the cockpit opens nothing else`);
        }
        const recordGiven = option("shot-record");
        let recordPath: string;
        if (recordGiven !== undefined) {
          recordPath = here(recordGiven);
        } else {
          const uri = `shows://${target.show}/${target.sequence}/${target.shot}/shot.json`;
          try {
            recordPath = paths().toHost(uri);
          } catch (error) {
            if (!(error instanceof PathMapError)) throw error;
            throw new UsageError(`the shot record ${uri} has no path here (${error.message}): name it with --shot-record <path>`);
          }
        }
        // A secret of the environment never reaches the bus in the text a person approves (6.6).
        const ask = {
          tool,
          target,
          subject,
          summary: new Redactor(io.env).redact(flat(summary)),
          preview_uri: preview,
          ttl_sec: ttl,
          content_flags: shotFlags(recordPath),
          initiator: `${via}:${user}`,
        };
        const trace = toolTraceId(tool, target, subject);
        const answer = (found: Exclude<ApprovalState, { state: "unknown" }>, published: boolean) => {
          const id = String(found.request.payload.approval_id);
          say({ ...approvalReport(id, found), published }, [
            `${published ? "asked" : "asked already"}: ${approvalLine(id, found)}`,
            ...(found.state === "pending"
              ? [
                  `  bjorn approve ${found.request.trace.trace_id} --approval ${id} or bjorn reject ${found.request.trace.trace_id} --approval ${id} --reason "..." decides it; bjorn approval wait ${id} waits for it`,
                ]
              : []),
          ]);
          return 0;
        };
        return withBus(io, async ({ js, jsm }) => {
          // Asked already, maybe after the bus's duplicate window: that request stands, with its
          // expiry. One that expired is asked again, with a new expiry.
          // Built at the moment it was judged, so one asked in place of an expired request is
          // stamped at or after that one's expiry, and stands in its place (askedById).
          // The latest request asked about this thing (its trace) stands, unless it expired: then
          // it is asked again as a request of its own, with an id of its own.
          const envelopes = await readApprovals(js, jsm);
          const now = io.now();
          const latest = latestRequest(envelopes, trace);
          const before: ApprovalState = latest === undefined ? { state: "unknown" } : approvalState(envelopes, String(latest.payload.approval_id), now);
          if (before.state !== "unknown" && before.state !== "expired") return answer(before, false);
          const request = toolApprovalRequest(ask, now, before.state === "expired" ? before.request : undefined);
          const { duplicate } = await jetStreamApprovals(js).publish(request);
          if (!duplicate) record(auditLines.requested(request));
          // What stands is what the stream says: another asked the same at the same moment.
          const asked = approvalState(await readApprovals(js, jsm), String(request.payload.approval_id), io.now());
          return answer(asked.state === "unknown" ? { state: "pending", request } : asked, !duplicate);
        });
      }
      if (verb === "wait") {
        const id = argument;
        if (id === undefined || !/^apr_[0-9a-f]{26}$/.test(id)) {
          throw new UsageError(`approval wait needs an approval id, apr_ and 26 hex digits${id === undefined ? "" : `, not "${flat(id)}"`}`);
        }
        const timeout = seconds("timeout", option("timeout"), 0, MAX_TTL_SEC);
        return withBus(io, async ({ js, jsm }) => {
          const deadline = timeout === undefined ? Number.POSITIVE_INFINITY : io.now().getTime() + timeout * 1000;
          let found: ApprovalState = { state: "unknown" };
          try {
            found = approvalState(await readApprovals(js, jsm), id, io.now());
            // The request this wait is for; one with its id asked since it aged off is another.
            const waitedFor = found.state === "pending" ? found.request : undefined;
            while (found.state === "pending") {
              const now = io.now().getTime();
              if (now >= deadline) break;
              // Awake at its expiry too, which is then read as one.
              const expires = Date.parse(String(found.request.payload.expires_at));
              await sleep(Math.max(0, Math.min(WAIT_POLL_MS, deadline - now, expires - now)));
              found = approvalState(await readApprovals(js, jsm), id, io.now());
              if (waitedFor !== undefined && found.state !== "unknown" && found.request.payload.expires_at !== waitedFor.payload.expires_at) {
                found = { state: "expired", request: waitedFor, decision: null };
              }
            }
          } catch (error) {
            // The bus gone mid-wait (a restart; the connection does not reconnect) is no decision:
            // exit 2, never the 1 of a rejection an uncaught error would give.
            io.err(`bjorn: lost the bus while waiting for ${id} (${(error as Error).message}): no decision seen`);
            return 2;
          }
          // An expiry nobody decided has no host to write its line when the request is a tool's.
          if (found.state === "expired" && found.decision === null && isToolRequest(found.request)) record(auditLines.expired(found.request));
          say(approvalReport(id, found), [found.state === "pending" ? `timed out after ${timeout} s: ${approvalLine(id, found)}` : approvalLine(id, found)]);
          return found.state === "approved" ? 0 : found.state === "rejected" ? 1 : 2;
        });
      }
      throw new UsageError(`approval ${verb ?? ""}: request or wait`);
    }
    case "workers": {
      const parsedVerb = Verb.safeParse(verb);
      if (!parsedVerb.success) throw new UsageError(`workers ${verb ?? ""}: status, ping or restart`);
      const dcc = argument === undefined ? undefined : DccKind.safeParse(argument).data;
      if (argument !== undefined && dcc === undefined) throw new UsageError(`workers: ${argument} is not a dcc (${DccKind.options.join(", ")})`);
      const targets = list("target");
      if (targets.length > 1) throw new UsageError("workers takes one --target");
      const target = targets[0] === undefined ? undefined : parseTarget(targets[0]);
      if (target === null) throw new UsageError(`--target ${targets[0]}: write it as show/sequence/shot`);
      // Without a target, every shot's orchestrator would restart its sidecar (ADR-026).
      if (parsedVerb.data === "restart" && (dcc === undefined || target === undefined)) {
        throw new UsageError("workers restart needs a dcc and --target show/sequence/shot");
      }
      // A sidecar serves one session (ADR-027): --session names the one meant.
      const session = option("session");
      if (session !== undefined && !/^[A-Za-z0-9_.-]+$/.test(session)) {
        throw new UsageError(`workers --session "${session}": a session id holds only letters, digits, _ . -`);
      }
      const request = workersRequest(parsedVerb.data, user, dcc, target, session, via);
      /** The replies: with `--json` as the contract has them, and how many answers were not one. */
      const report = (replies: readonly WorkersReply[], malformed = 0) =>
        say({ replies, malformed }, replies.flatMap(replyLines));
      const notReplies = (malformed: number) => {
        if (malformed > 0) io.err(`bjorn: ${malformed} answer${malformed === 1 ? " was" : "s were"} not a harness_control.v1 reply to this request`);
      };
      return withBus(io, async ({ nc }) => {
        let answers;
        try {
          if (request.verb === "restart") {
            // A restart's answer comes once the sidecar is up again, perhaps a minute later, and an
            // orchestrator that does not serve the target never answers: ask first whether one
            // does, so a mistyped target is not a two-minute wait.
            const served = await askWorkers(nc, workersRequest("status", user, dcc, target, session, via));
            const refusal = served.replies.find((reply) => reply.error !== undefined);
            if (served.replies.length === 0 || refusal !== undefined) {
              report(refusal === undefined ? [] : [refusal], served.malformed);
              notReplies(served.malformed);
              if (refusal === undefined) io.err(`bjorn: no orchestrator serves ${targetText(target!)}`);
              return 1;
            }
            // A restart drops what no checkpoint holds, so it restarts the one sidecar it names:
            // with several sessions of the DCC, say which (the orchestrator refuses it too).
            const several = served.replies.find((reply) => (reply.workers?.length ?? 0) > 1);
            if (several !== undefined) {
              report([several], served.malformed);
              notReplies(served.malformed);
              io.err(`bjorn: ${targetText(target!)} has several ${dcc} sidecars: name one with --session <id>`);
              return 2;
            }
          }
          answers = await askWorkers(nc, request);
        } catch (error) {
          if (!(error instanceof NoRespondersError)) throw error;
          report([]);
          io.err("bjorn: no orchestrator is running: start one with `pnpm orchestrator --target show/sequence/shot`");
          return 1;
        }
        const { replies, malformed } = answers;
        report(replies, malformed);
        if (replies.length === 0 && malformed === 0) {
          io.err(`bjorn: no orchestrator ${target === undefined ? "answered" : `serves ${targetText(target)}`}`);
          return 1;
        }
        notReplies(malformed);
        const failed = malformed > 0 || replies.some((reply) => reply.error !== undefined || reply.workers?.some((worker) => worker.ping?.ok === false));
        return failed ? 1 : 0;
      });
    }
    case "where": {
      if (verb === undefined) throw new UsageError("where needs a file");
      const file = here(verb);
      const matches = whereOnDisk(file, Agents.load(agentsPath).all(), loadPathMap(mapPath));
      say({ file, matches }, matches.map(whereLine));
      if (matches.length === 0) {
        io.err(`bjorn: ${file} is no agent's workfile of a shot (the \`workfile\` templates of ${agentsPath}, under ${mapPath})`);
        return 1;
      }
      return 0;
    }
    case "recipes": {
      if (verb !== undefined) throw new UsageError(`recipes takes no ${verb}: name a folder with --dir`);
      const list = listRecipes(given("dir", "BJORN_RECIPES") ?? repo("recipes"), option("agent"));
      say(list, list.recipes.flatMap((recipe) => [recipeLine(recipe), ...parameterLines(recipe)]));
      for (const file of list.unreadable) io.err(`bjorn: ${file.message}`);
      return list.unreadable.length > 0 ? 1 : 0;
    }
    case "shot": {
      const target = shotTarget(verb);
      if (target === null || argument !== undefined) throw new UsageError("shot needs one shot, as show/sequence/shot");
      const report = await shotReport(loadPathMap(mapPath), target);
      if (report === null) {
        io.err(`bjorn: no folder for ${flat(targetText(target))} (shows://, by ${mapPath})`);
        return 1;
      }
      say(report, shotLines(report));
      return 0;
    }
    case "activity": {
      const target = shotTarget(verb);
      if (target === null || argument !== undefined) throw new UsageError("activity needs one shot, as show/sequence/shot");
      return activity(io, { target, trace: option("trace"), logsDir: given("logs", "BJORN_LOGS") ?? repo("logs"), sessionsDir, mapPath, say });
    }
    default:
      throw new UsageError(`unknown command ${command}`);
  }
}

interface ActivityOptions {
  target: ControlTarget;
  trace: string | undefined;
  logsDir: string;
  sessionsDir: string;
  mapPath: string;
  say(document: unknown, lines: readonly string[]): void;
}

/** `bjorn activity`: what can be read is told, and what could not is a line on stderr and exit 1. */
async function activity(io: Io, { target, trace, logsDir, sessionsDir, mapPath, say }: ActivityOptions): Promise<number> {
  let code = 0;
  const lacks = (what: string) => {
    io.err(`bjorn: ${what}`);
    code = 1;
  };
  let entries: ReturnType<typeof readAuditLog> = null;
  try {
    entries = readAuditLog(logsDir);
    if (entries === null) lacks(`no audit log in ${logsDir}: name the orchestrator's with --logs`);
  } catch (error) {
    lacks(`cannot read the audit log in ${logsDir} (${(error as NodeJS.ErrnoException).code ?? (error as Error).message})`);
  }
  const sessions = await sessionsOf(target, entries ?? [], async (id, hadEvent, reads) => {
    try {
      return await readSession(sessionsDir, id);
    } catch (error) {
      const unknown = reads === "own" ? "how its runs stand is not known" : "which shot it is of is not known, nor how its runs stand";
      if (hadEvent && reads !== "another") lacks(`${(error as Error).message.split("\n")[0]}: ${unknown} (name the orchestrator's folder with --sessions)`);
      return null;
    }
  });
  const resolver = pathMapFor(io, mapPath, "files and previews are listed as they were recorded");
  let open: EventEnvelope[] | undefined;
  let decided: ReadonlySet<string> = new Set();
  const asked = await withBus(io, async ({ js, jsm }) => {
    const approvals = await readApprovals(js, jsm);
    decided = decidedInTime(approvals);
    open = openRequests(approvals, io.now(), trace).filter(({ pipeline }) => targetText(pipeline) === targetText(target));
    return 0;
  });
  const report = activityReport(target, entries ?? [], sessions, io.now(), { trace, decided, named: (file) => resolver?.toLogical(file) ?? file });
  if (asked !== 0 || open === undefined) {
    lacks("without the bus the open approvals are not known, nor a decision no orchestrator has taken up: its run may read as waiting or expired");
    say(report, activityLines(report));
    return code;
  }
  say({ ...report, approvals: open.map((request) => requestSummary(request, resolver)) }, [
    ...activityLines(report),
    ...(open.length === 0 ? ["no open approval requests"] : ["open approval requests (bjorn approve <trace_id>):", ...open.flatMap((request) => requestLines(request, resolver))]),
  ]);
  return code;
}

/** An open request as it is listed, with its preview under it. */
function requestLines(request: EventEnvelope, resolver: PathResolver | undefined): string[] {
  const preview = previewLine(request, resolver);
  return [`  ${describeRequest(request)}`, ...(preview === undefined ? [] : [`      ${preview}`])];
}

/** The path map for what a list names; one that does not load is said, with what is listed `instead`. */
function pathMapFor(io: Io, mapPath: string, instead: string): PathResolver | undefined {
  try {
    return PathResolver.load(mapPath);
  } catch (error) {
    io.err(`bjorn: cannot read ${mapPath} (${(error as Error).message.split("\n")[0]}): ${instead}`);
    return undefined;
  }
}

const bytes = (value: unknown) => new TextEncoder().encode(JSON.stringify(value));

function loadPathMap(path: string): PathResolver {
  try {
    return PathResolver.load(path);
  } catch (error) {
    throw new PathMapError(`cannot read ${path}: ${(error as Error).message}`);
  }
}

/** `--ttl` or `--timeout`: whole seconds from `min` to `max`; undefined when not given. */
function seconds(name: string, value: string | undefined, min: number, max: number): number | undefined {
  if (value === undefined) return undefined;
  const count = /^[0-9]+$/.test(value) ? Number(value) : Number.NaN;
  if (!(count >= min && count <= max)) throw new UsageError(`--${name} ${value}: whole seconds, ${min} to ${max}`);
  return count;
}

/** The shot record's `content_flags` (ADR-017), which a tool's request carries as the shot's own. */
function shotFlags(path: string): string[] {
  let record: unknown;
  try {
    record = JSON.parse(readFileSync(path, "utf8"));
  } catch (error) {
    throw new UsageError(`cannot read the shot record ${path} (${(error as Error).message.split("\n")[0]}): name it with --shot-record <path>`);
  }
  const given = (record as { content_flags?: unknown } | null)?.content_flags;
  if (given === undefined) {
    // A valid record (6.14): nobody has said, which is never sent as "none".
    throw new UsageError(
      `the shot record ${path} has no content_flags, so nobody has said what applies to the shot: set them there ([] when none does), or name another record with --shot-record <path>`,
    );
  }
  const flags = ContentFlags.safeParse(given);
  if (!flags.success) {
    throw new UsageError(`the shot record ${path} has content_flags that are not a list of lowercase tokens: name the shot's record with --shot-record <path>`);
  }
  return flags.data;
}

/** Connect, run, close. An unreachable bus is one line and exit 2, with any password hidden. */
async function withBus(
  io: Io,
  run: (bus: { nc: NatsConnection; js: JetStreamClient; jsm: JetStreamManager }) => Promise<number>,
): Promise<number> {
  const url = io.env.NATS_URL ?? `nats://127.0.0.1:${io.env.NATS_PORT || "4222"}`;
  let nc: NatsConnection;
  try {
    nc = await connect({ servers: url, timeout: 5000, reconnect: false });
  } catch (error) {
    io.err(`bjorn: NATS is not reachable at ${printableNatsUrl(url)} (${(error as Error).message}): run \`pnpm bus:up\`, or set NATS_URL`);
    return 2;
  }
  try {
    return await run({ nc, js: jetstream(nc), jsm: await jetstreamManager(nc) });
  } catch (error) {
    // The bus answered but refused: JetStream off, a stream not created, a subject no stream
    // takes, a permission. One line; the server's message carries no credentials. A publish to a
    // subject no stream takes throws JetStreamNotEnabled, which the package does not export.
    const refused =
      error instanceof JetStreamError ||
      error instanceof JetStreamApiError ||
      error instanceof RequestError ||
      error instanceof PermissionViolationError ||
      error instanceof NoRespondersError ||
      (error instanceof Error && error.name === "JetStreamNotEnabled");
    if (refused) {
      io.err(`bjorn: the bus refused it: ${error.message} (are the streams set up? \`pnpm bus:up\` creates them)`);
      return 2;
    }
    throw error;
  } finally {
    await nc.close();
  }
}
