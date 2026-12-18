// harness: the task-first CLI (spec 5.8, ADR-018, ADR-025). Every command returns an exit code;
// nothing here exits the process, so tests drive it as a function.
import { userInfo } from "node:os";
import { resolve } from "node:path";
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
import { DccKind, Verb, type WorkersReply } from "@vfx-harness/contracts";
import { Agents, AgentsConfigError, PathMapError, PathResolver, parseTarget, targetText } from "@vfx-harness/orchestrator";
import {
  ApprovalError,
  chooseRequest,
  decide,
  describeRequest,
  openRequests,
  previewIsLogical,
  previewLine,
  readApprovals,
  requestSummary,
} from "./approve.ts";
import { listRecipes, recipeLine } from "./recipes.ts";
import { parseParams, recipeEnvelope } from "./run.ts";
import { addSchedule, entryFor, fireNow, scheduleLine } from "./schedule.ts";
import { SessionError, listSessionIds, readSession, sessionDetail, sessionLine } from "./sessions.ts";
import { whereLine, whereOnDisk } from "./where.ts";
import { askWorkers, replyLines, workersRequest } from "./workers.ts";

const repo = (path: string) => fileURLToPath(new URL(`../../../${path}`, import.meta.url));

export const USAGE = `usage:
  harness run --recipe <path> [--param name=value ...] [--session <id>] [--workfile <uri>]
  harness schedule list
  harness schedule add <recipe> --cron "<expr>" --target show/sequence/shot [--target ...]
                       [--timezone <IANA>] [--overlap skip|queue] [--param name=value ...] [--id <id>]
  harness schedule run-now <schedule_id>
  harness sessions list | inspect <session_id>
  harness approve [<trace_id>] [--approval <id>] [--reason "..."]
  harness reject <trace_id> --reason "..." [--approval <id>]
  harness workers status|ping [<dcc>] [--target show/sequence/shot] [--session <id>]
  harness workers restart <dcc> --target show/sequence/shot [--session <id>]
  harness where <file> [--path-map <path>]
  harness recipes [--dir <folder>] [--agent <name>]

  --json              one JSON document on stdout in place of the lines (run, approve, reject, workers,
                      where, recipes): what a panel or a script reads
  --via <name>        what you act through, when it is not this command typed by hand: a run, a
                      decision or a request is then <name>:<user>'s (default cli)
  --agents <path>     agents.json (default packages/orchestrator/config/agents.json, or HARNESS_AGENTS)
  --schedules <path>  schedules.json (default packages/cron-bridge/schedules.json, or HARNESS_SCHEDULES)
  --sessions <dir>    the orchestrator's session stores (default data/sessions, or HARNESS_SESSIONS)
  --path-map <path>   path_map.json (default packages/orchestrator/config/path_map.json, or HARNESS_PATH_MAP)
  --dir <folder>      the recipes \`harness recipes\` lists (default recipes, or HARNESS_RECIPES)
  NATS_URL or NATS_PORT say where the bus is; HARNESS_USER names you (default: your login).
  Exit 2 is a command to fix; \`workers\` exits 1 when no orchestrator answers, one answers with an
  error, or a ping fails; \`where\` exits 1 for a file that is no agent's workfile of a shot, and
  \`recipes\` when a file of the folder is not a recipe.`;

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
const KNOWN = [UsageError, RecipeError, ScheduleConfigError, AgentsConfigError, ApprovalError, SessionError, PathMapError];

/** The commands whose answer `--json` gives as one document. */
const JSON_COMMANDS = ["run", "approve", "reject", "workers", "where", "recipes"];
/** What `--via` may name: short and lowercase, and not the cron bridge's own word. */
const VIA = /^[a-z][a-z0-9_]{0,31}$/;

export async function harness(argv: readonly string[], io: Io = processIo): Promise<number> {
  try {
    return await dispatch(argv, io);
  } catch (error) {
    if (KNOWN.some((kind) => error instanceof kind)) {
      io.err(`harness: ${(error as Error).message}`);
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
  reason: { type: "string" },
  agents: { type: "string" },
  schedules: { type: "string" },
  sessions: { type: "string" },
  "path-map": { type: "string" },
  dir: { type: "string" },
  agent: { type: "string" },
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

async function dispatch(argv: readonly string[], io: Io): Promise<number> {
  const { values, positionals } = parse(argv);
  const option = (
    name: "recipe" | "session" | "workfile" | "cron" | "timezone" | "overlap" | "id" | "approval" | "reason" | "agents" | "schedules" | "sessions" | "path-map" | "dir" | "agent" | "via",
  ) => values[name];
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
  // `pnpm harness` runs in the repo root; INIT_CWD is the folder the command was typed in, which
  // is what a relative path on the command line means.
  const here = (path: string) => resolve(io.env.INIT_CWD ?? process.cwd(), path);
  const given = (name: "agents" | "schedules" | "sessions" | "path-map" | "dir", variable: string) => {
    const path = option(name) ?? io.env[variable];
    return path === undefined ? undefined : here(path);
  };
  const agentsPath = given("agents", "HARNESS_AGENTS") ?? repo("packages/orchestrator/config/agents.json");
  const schedulesPath = given("schedules", "HARNESS_SCHEDULES") ?? repo("packages/cron-bridge/schedules.json");
  const sessionsDir = given("sessions", "HARNESS_SESSIONS") ?? repo("data/sessions");
  const user = io.env.HARNESS_USER ?? userInfo().username;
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
              ? [`  an export or final render in it waits for approval: harness approve ${envelope.trace.trace_id}`]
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
            io.out("  (harness run --recipe runs a recipe again whatever its schedule did)");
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
          let resolver: PathResolver | undefined;
          if (open.some(previewIsLogical)) {
            const mapPath = given("path-map", "HARNESS_PATH_MAP") ?? repo("packages/orchestrator/config/path_map.json");
            try {
              resolver = PathResolver.load(mapPath);
            } catch (error) {
              io.err(`harness: cannot read ${mapPath} (${(error as Error).message.split("\n")[0]}): a preview is listed as its request names it`);
            }
          }
          say({ open: open.map((request) => requestSummary(request, resolver)) }, [
            open.length === 0 ? "no open approval requests" : "open approval requests (harness approve <trace_id>):",
            ...open.flatMap((request) => {
              const preview = previewLine(request, resolver);
              return [`  ${describeRequest(request)}`, ...(preview === undefined ? [] : [`      ${preview}`])];
            }),
          ]);
          return 0;
        }
        const request = chooseRequest(envelopes, trace, io.now(), option("approval"));
        const sent = await decide(js, request, decision, `${via}:${user}`, reason, io.now());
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
        if (malformed > 0) io.err(`harness: ${malformed} answer${malformed === 1 ? " was" : "s were"} not a harness_control.v1 reply to this request`);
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
              if (refusal === undefined) io.err(`harness: no orchestrator serves ${targetText(target!)}`);
              return 1;
            }
            // A restart drops what no checkpoint holds, so it restarts the one sidecar it names:
            // with several sessions of the DCC, say which (the orchestrator refuses it too).
            const several = served.replies.find((reply) => (reply.workers?.length ?? 0) > 1);
            if (several !== undefined) {
              report([several], served.malformed);
              notReplies(served.malformed);
              io.err(`harness: ${targetText(target!)} has several ${dcc} sidecars: name one with --session <id>`);
              return 2;
            }
          }
          answers = await askWorkers(nc, request);
        } catch (error) {
          if (!(error instanceof NoRespondersError)) throw error;
          report([]);
          io.err("harness: no orchestrator is running: start one with `pnpm orchestrator --target show/sequence/shot`");
          return 1;
        }
        const { replies, malformed } = answers;
        report(replies, malformed);
        if (replies.length === 0 && malformed === 0) {
          io.err(`harness: no orchestrator ${target === undefined ? "answered" : `serves ${targetText(target)}`}`);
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
      const mapPath = given("path-map", "HARNESS_PATH_MAP") ?? repo("packages/orchestrator/config/path_map.json");
      let resolver: PathResolver;
      try {
        resolver = PathResolver.load(mapPath);
      } catch (error) {
        throw new PathMapError(`cannot read ${mapPath}: ${(error as Error).message}`);
      }
      const matches = whereOnDisk(file, Agents.load(agentsPath).all(), resolver);
      say({ file, matches }, matches.map(whereLine));
      if (matches.length === 0) {
        io.err(`harness: ${file} is no agent's workfile of a shot (the \`workfile\` templates of ${agentsPath}, under ${mapPath})`);
        return 1;
      }
      return 0;
    }
    case "recipes": {
      if (verb !== undefined) throw new UsageError(`recipes takes no ${verb}: name a folder with --dir`);
      const list = listRecipes(given("dir", "HARNESS_RECIPES") ?? repo("recipes"), option("agent"));
      say(list, list.recipes.map(recipeLine));
      for (const file of list.unreadable) io.err(`harness: ${file.message}`);
      return list.unreadable.length > 0 ? 1 : 0;
    }
    default:
      throw new UsageError(`unknown command ${command}`);
  }
}

const bytes = (value: unknown) => new TextEncoder().encode(JSON.stringify(value));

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
    io.err(`harness: NATS is not reachable at ${printableNatsUrl(url)} (${(error as Error).message}): run \`pnpm bus:up\`, or set NATS_URL`);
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
      io.err(`harness: the bus refused it: ${error.message} (are the streams set up? \`pnpm bus:up\` creates them)`);
      return 2;
    }
    throw error;
  } finally {
    await nc.close();
  }
}
