// Run one shot's orchestrator (spec 5.10, ADR-026):
//   pnpm orchestrator --target <show>/<sequence>/<shot> [--agents <path>] [--path-map <path>]
//                     [--schedules <path>] [--sessions <dir>] [--logs <dir>]
// (plain Node with tools/workspace-packages.mjs). NATS_URL (or NATS_PORT) says where the bus is.
// The first SIGINT or SIGTERM stops it cleanly; a second kills the sidecars at once.
import { readFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { dirname, join, resolve } from "node:path";
import { fileURLToPath } from "node:url";
import { parseArgs } from "node:util";
import { connect } from "@nats-io/transport-node";
import type { EventEnvelope } from "@vfx-harness/contracts";
import { ScheduleConfigError, loadSchedules, printableNatsUrl } from "@vfx-harness/cron-bridge";
import { Agents, AgentsConfigError } from "./agents.ts";
import { AuditLog } from "./audit_log.ts";
import { parseTarget, targetText } from "./control.ts";
import type { OverlapPolicy } from "./dispatcher.ts";
import { HandoffError, Handoffs } from "./handoffs.ts";
import { ModelCatalogError, createAgentModels } from "./llm_models.ts";
import { type RunningOrchestrator, durableNames, startOrchestrator } from "./orchestrator.ts";
import { PathMapError, PathResolver } from "./path_map.ts";
import { type SidecarSupervisor, killTree } from "./supervisor.ts";

const repo = (path: string) => fileURLToPath(new URL(`../../../${path}`, import.meta.url));
// `pnpm orchestrator` runs in the repo root; INIT_CWD is where the command was typed.
const here = (path: string) => resolve(process.env.INIT_CWD ?? process.cwd(), path);

function refuse(message: string): never {
  console.error(`orchestrator: ${message}`);
  process.exit(2);
}

const { values } = (() => {
  try {
    return parseArgs({
      options: {
        target: { type: "string" },
        agents: { type: "string" },
        "path-map": { type: "string" },
        schedules: { type: "string" },
        sessions: { type: "string" },
        logs: { type: "string" },
      },
    });
  } catch (error) {
    return refuse((error as Error).message);
  }
})();
if (values.target === undefined) refuse("give --target <show>/<sequence>/<shot>: one process serves one shot");
const target = parseTarget(values.target) ?? refuse(`--target ${values.target}: write it as show/sequence/shot`);

const option = (given: string | undefined, fallback: string) => (given === undefined ? fallback : here(given));
let agents: Agents;
let handoffs: Handoffs;
let resolver: PathResolver;
try {
  const agentsPath = option(values.agents, repo("packages/orchestrator/config/agents.json"));
  agents = Agents.load(agentsPath);
  // A handoff's recipe is read now (6.9): a fault in one is refused here, not at the first export.
  handoffs = Handoffs.load(agents, dirname(agentsPath));
  resolver = PathResolver.load(option(values["path-map"], repo("packages/orchestrator/config/path_map.json")));
} catch (error) {
  if (!(error instanceof AgentsConfigError || error instanceof HandoffError || error instanceof PathMapError)) throw error;
  refuse(error.message);
}
// A schedule's overlap_policy (5.1), by the `schedule:<id>` initiator of the events it fires.
// schedules.json is the cron bridge's: a fault in it is the bridge's to refuse, so here it only
// leaves every schedule at the default, skip.
let overlap = new Map<string, OverlapPolicy>();
try {
  const schedules = loadSchedules(option(values.schedules, repo("packages/cron-bridge/schedules.json")));
  overlap = new Map(schedules.map((schedule) => [`schedule:${schedule.id}`, schedule.overlap_policy]));
} catch (error) {
  if (!(error instanceof ScheduleConfigError)) throw error;
  console.error(`orchestrator: every schedule overlaps as skip: ${error.message}`);
}
let models: ReturnType<typeof createAgentModels>;
try {
  models = createAgentModels(agents);
} catch (error) {
  if (!(error instanceof ModelCatalogError)) throw error;
  refuse(error.message);
}
const scratchRoot = resolver.map.roots.scratch?.[resolver.platform] === undefined ? join(tmpdir(), "vfx-harness-scratch") : resolver.mount("scratch");
const consumerConfig = JSON.parse(readFileSync(repo("infra/nats/consumer-defaults.json"), "utf8"));
const audit = new AuditLog({ dir: option(values.logs, repo("logs")) });

const url = process.env.NATS_URL ?? `nats://127.0.0.1:${process.env.NATS_PORT || "4222"}`;
// The URL may carry a user and password: only its printable form goes to a line.
const printableUrl = printableNatsUrl(url);
const nc = await connect({ servers: url }).catch((error: Error) =>
  refuse(`NATS is not reachable at ${printableUrl} (${error.message}): run \`pnpm bus:up\`, or set NATS_URL`),
);

let supervisor: SidecarSupervisor | null = null;
let orchestrator: RunningOrchestrator | null = null;
let stopping = false;
for (const signal of ["SIGINT", "SIGTERM"] as const) {
  process.on(signal, () => {
    if (stopping) {
      // A second signal: kill the sidecar trees now, since they run detached and would outlive
      // this process.
      for (const sidecar of supervisor?.sidecars() ?? []) {
        for (const pid of [sidecar.child?.pid, sidecar.workerPid]) if (pid !== undefined && pid !== null) killTree(pid, "SIGKILL");
      }
      process.exit(signal === "SIGINT" ? 130 : 143);
    }
    stopping = true;
    console.error(`orchestrator: stopping ${targetText(target)} (again to kill the sidecars at once)`);
    if (orchestrator === null) {
      // Still starting: the sidecars under way are reaped, the start fails, and its catch exits.
      void supervisor?.shutdown();
      return;
    }
    void orchestrator
      .stop()
      .then(() => nc.drain())
      .finally(() => process.exit(0));
  });
}

try {
  orchestrator = await startOrchestrator({
    target,
    agents,
    handoffs,
    models,
    nc,
    consumerConfig,
    dataDir: option(values.sessions, repo("data/sessions")),
    scratchRoot,
    jailFlags: resolver.sidecarFlags(),
    paths: resolver,
    audit,
    overlapPolicy: (envelope: EventEnvelope) => overlap.get(envelope.governance.initiator) ?? "skip",
    log: (line) => console.error(`orchestrator: ${line}`),
    onSupervisor: (created) => {
      supervisor = created;
      if (stopping) void created.shutdown();
    },
  });
} catch (error) {
  await nc.close();
  if (stopping) process.exit(0);
  refuse((error as Error).message);
}
if (stopping) {
  // The signal came after the sidecars were up, while the rest started: stop it all now.
  await orchestrator.stop();
  await nc.drain();
  process.exit(0);
}
const durables = durableNames(target);
console.log(`orchestrator ${orchestrator.id} serves ${targetText(target)} with the ${orchestrator.started.join(", ")} sidecar${orchestrator.started.length === 1 ? "" : "s"}`);
console.log(`  events: VFX_EVENTS as ${durables.events}; approval decisions: VFX_APPROVALS as ${durables.decisions}`);
console.log(`  harness workers status --target ${targetText(target)} asks it how its sidecars are`);

orchestrator.done.catch(async (error: Error) => {
  if (stopping) return;
  stopping = true;
  console.error(`orchestrator: a consumer failed: ${error.message}`);
  await orchestrator!.stop();
  await nc.close();
  process.exit(1);
});
