// One shot's orchestrator in a process of its own, for the tests in this folder that kill it or
// signal it: `startOrchestrator` as `main.ts` runs it, with scripted models in place of Ollama.
//
//   node --import ./tools/workspace-packages.mjs tests/e2e/orchestrator_child.ts <config.json>
//
// It prints one JSON object per line on stdout: `{"ready": ...}` once it serves the shot,
// `{"hung": n}` when the model is asked step n of a `hang` step (it never answers), and
// `{"nodes": [...]}` for each `inspect` line on stdin. A `stop` line on stdin, SIGINT or SIGTERM
// stops it as `main.ts` does, and it exits 0.
import { readFileSync } from "node:fs";
import { createModels } from "@earendil-works/pi-ai/models";
import { type FauxResponseStep, fauxAssistantMessage, fauxProvider, fauxText, fauxToolCall } from "@earendil-works/pi-ai/providers/faux";
import { connect } from "@nats-io/transport-node";
import type { ConsumerConfig } from "@nats-io/jetstream";
import type { ControlTarget } from "@vfx-harness/contracts";
import { Agents, AuditLog, startOrchestrator } from "../../packages/orchestrator/src/index.ts";

/** A model answer: a scene_mutate call with these ops, plain text, or no answer at all. */
export type ChildStep = { mutate: unknown[] } | { text: string } | { hang: true };

export interface ChildConfig {
  natsUrl: string;
  target: ControlTarget;
  /** The `agents` object of agents.json. */
  agents: Record<string, unknown>;
  consumerConfig: Partial<ConsumerConfig>;
  dataDir: string;
  scratchRoot: string;
  socketDir: string;
  logsDir: string;
  jailFlags: string[];
  leaseTtlSec: number;
  steps: ChildStep[];
}

const config = JSON.parse(readFileSync(process.argv[2]!, "utf8")) as ChildConfig;
const say = (line: unknown) => process.stdout.write(`${JSON.stringify(line)}\n`);

const ollama = fauxProvider({ provider: "ollama", models: [{ id: "primary-14b" }, { id: "fallback-32b" }] });
ollama.setResponses(
  config.steps.map((step, index): FauxResponseStep => {
    if ("mutate" in step) {
      return () => fauxAssistantMessage(fauxToolCall("scene_mutate", { ops: step.mutate as never }), { stopReason: "toolUse" });
    }
    if ("text" in step) return () => fauxAssistantMessage(fauxText(step.text));
    return (_context, options) =>
      new Promise((_resolve, reject) => {
        say({ hung: index });
        options?.signal?.addEventListener("abort", () => reject(new Error("aborted")));
      });
  }),
);
const models = createModels();
models.setProvider(ollama.provider);

const nc = await connect({ servers: config.natsUrl });
const orchestrator = await startOrchestrator({
  target: config.target,
  agents: Agents.from({ agents: config.agents }),
  models,
  nc,
  consumerConfig: config.consumerConfig,
  dataDir: config.dataDir,
  scratchRoot: config.scratchRoot,
  jailFlags: config.jailFlags,
  audit: new AuditLog({ dir: config.logsDir }),
  supervisor: { socketDir: config.socketDir, pingIntervalMs: 60_000 },
  leaseTtlSec: config.leaseTtlSec,
  log: (line) => process.stderr.write(`${line}\n`),
});
say({
  ready: {
    id: orchestrator.id,
    sidecars: orchestrator.supervisor.sidecars().map((sidecar) => ({
      dcc: sidecar.dcc,
      pids: [sidecar.child?.pid, sidecar.workerPid].filter((pid) => typeof pid === "number"),
      socket: sidecar.socketPath,
    })),
  },
});

let stopping: Promise<unknown> | null = null;
const stop = () => {
  stopping ??= orchestrator
    .stop()
    .then(() => nc.drain())
    .finally(() => process.exit(0));
};
process.on("SIGINT", stop);
process.on("SIGTERM", stop);

let buffered = "";
process.stdin.setEncoding("utf8");
process.stdin.on("data", (chunk: string) => {
  buffered += chunk;
  let newline: number;
  while ((newline = buffered.indexOf("\n")) >= 0) {
    const command = buffered.slice(0, newline).trim();
    buffered = buffered.slice(newline + 1);
    if (command === "stop") stop();
    if (command === "inspect") {
      void orchestrator.supervisor
        .client(orchestrator.supervisor.ownSession(orchestrator.started[0]!))
        .call("scene.inspect", { target: "/" }, { traceId: "trc_e2e_inspect", sessionId: "e2e", idempotencyKey: `inspect:${Date.now()}`, timeoutMs: 10_000 })
        .then((result) => say({ nodes: result.items.map((item) => String(item.path)).sort() }))
        .catch((error: Error) => say({ error: error.message }));
    }
  }
});
