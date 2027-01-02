// One shot's orchestrator (spec 5.10, 5.11, ADR-026): the shot's sidecars under a SidecarSupervisor, the
// Pi Durable host, durable consumers of its own on VFX_EVENTS and on the decisions on
// VFX_APPROVALS, and the `bjorn workers` responder. `main.ts` runs it from the command line.
import { createHash } from "node:crypto";
import type { Models } from "@earendil-works/pi-ai/models";
import { type ConsumerConfig, type JetStreamManager, jetstream, jetstreamManager } from "@nats-io/jetstream";
import type { NatsConnection, Subscription } from "@nats-io/transport-node";
import type { ControlTarget, DccKind } from "@vfx-harness/contracts";
import type { Agents } from "./agents.ts";
import { processOwnerId } from "./app_state.ts";
import { APPROVALS_STREAM, jetStreamApprovals } from "./approvals.ts";
import { type Handoffs, jetStreamEvents } from "./handoffs.ts";
import type { AuditLog } from "./audit_log.ts";
import { JetStreamDeadLetters, consumeEvents, forShot, hasUnhandled } from "./bus.ts";
import { WorkerControl, serveWorkerControl, targetText } from "./control.ts";
import { Dispatcher, type DispatcherOptions } from "./dispatcher.ts";
import type { PathResolver } from "./path_map.ts";
import { PiHost } from "./pi_host.ts";
import { SidecarSupervisor, type SupervisorOptions } from "./supervisor.ts";

export interface OrchestratorOptions {
  target: ControlTarget;
  agents: Agents;
  /** The agents' handoffs (`Handoffs.load`): needed when agents.json has any. */
  handoffs?: Handoffs;
  models: Models;
  nc: NatsConnection;
  /** infra/nats/consumer-defaults.json. */
  consumerConfig: Partial<ConsumerConfig>;
  /** The session stores, one `<session_id>.sqlite` each (shared by every shot's orchestrator). */
  dataDir: string;
  /** Each sidecar's scratch dir is `<scratchRoot>/<session_id>_<hash>` (`sidecarName`). */
  scratchRoot: string;
  /** `PathResolver.sidecarFlags()`. */
  jailFlags?: readonly string[];
  /** path_map.json: the host sends a sidecar host paths for the logical URIs it is given. */
  paths?: PathResolver;
  audit?: AuditLog;
  overlapPolicy?: DispatcherOptions["overlapPolicy"];
  /** The supervisor's timings, socket dir and env; the rest comes from the options above. */
  supervisor?: Omit<SupervisorOptions, "shot" | "instance" | "scratchRoot" | "jailFlags" | "audit" | "sessionId">;
  ownerId?: string;
  /**
   * How long a session's lease outlives this process (default 120 s): a restart after a crash
   * takes its sessions over once their leases run out.
   */
  leaseTtlSec?: number;
  /** Lines for the person running it: a sidecar that did not start, a halted circuit. */
  log?: (line: string) => void;
  /** Handed the supervisor before any sidecar starts, so a signal meanwhile can reap them. */
  onSupervisor?: (supervisor: SidecarSupervisor) => void;
}

export interface RunningOrchestrator {
  /** `<host>:<pid>`, as in its leases and its `bjorn workers` replies. */
  readonly id: string;
  readonly supervisor: SidecarSupervisor;
  readonly host: PiHost;
  /** The DCCs whose own session's sidecar started with the orchestrator. */
  readonly started: readonly DccKind[];
  /** Settles when the consumers end: after `stop()`, or rejected when one fails. */
  readonly done: Promise<void>;
  /** Stop consuming, let the messages under way finish, close the sessions, reap the sidecars. */
  stop(): Promise<void>;
}

/**
 * The durable consumer names of a shot: readable, and unique per target even when a name holds
 * an `_` or a character a durable name may not (`.`, `*`, `>`, a space, a slash).
 */
export function durableNames(target: ControlTarget): { events: string; decisions: string } {
  const base = `orchestrator_${shotInstance(target)}`;
  return { events: `${base}_events`, decisions: `${base}_decisions` };
}

/**
 * The shot's name in its durables, and what tells its sidecars' scratch dirs and sockets from
 * another shot's (`sidecarName`): `<show>_<sequence>_<shot>_<hash>`. `_` joins the parts and may be in one, so `a_b/c/d` and
 * `a/b_c/d` would be one name without the hash of the three parts; a character a file or
 * durable name may not hold (`.`, `*`, `>`, a space) becomes `-`.
 */
export function shotInstance(target: ControlTarget): string {
  const safe = (part: string) => part.replace(/[^A-Za-z0-9_-]/g, "-");
  const hash = createHash("sha256").update(JSON.stringify([target.show, target.sequence, target.shot])).digest("hex").slice(0, 8);
  return `${safe(target.show)}_${safe(target.sequence)}_${safe(target.shot)}_${hash}`;
}

/** The shot's session id for a DCC, as `bjorn run` and the shipped schedules name it. */
export const shotSessionId = (dcc: DccKind, target: ControlTarget): string =>
  `pi_sess_${dcc}_${target.show}_${target.sequence}_${target.shot}`;

/**
 * Start the sidecar of each agent's own session of the shot (one that fails to start is logged
 * and tried again at that session's next event; none starting is an error), then the host, the
 * consumers and the `bjorn workers` responder. Any other session's sidecar starts at its first
 * event (ADR-027).
 */
export async function startOrchestrator(options: OrchestratorOptions): Promise<RunningOrchestrator> {
  const { target, agents, nc, audit } = options;
  const log = options.log ?? ((line: string) => console.error(line));
  const id = options.ownerId ?? processOwnerId();
  const supervisor = new SidecarSupervisor({
    ...options.supervisor,
    shot: target.shot,
    instance: shotInstance(target),
    scratchRoot: options.scratchRoot,
    sessionId: (dcc) => shotSessionId(dcc, target),
    onHalt: (sessionId, reason, dcc) => {
      log(`the ${dcc} sidecar of session ${sessionId} (${targetText(target)}) is halted: ${reason} (bjorn workers restart ${dcc} --target ${targetText(target)} --session ${sessionId})`);
      options.supervisor?.onHalt?.(sessionId, reason, dcc);
    },
    ...(options.jailFlags === undefined ? {} : { jailFlags: options.jailFlags }),
    ...(audit === undefined ? {} : { audit }),
  });
  options.onSupervisor?.(supervisor);
  const all = agents.all();
  const results = await Promise.allSettled(all.map((agent) => supervisor.start({ dcc: agent.dcc, command: agent.sidecar_cmd })));
  if (supervisor.shuttingDown) {
    await supervisor.shutdown();
    throw new Error(`stopped while the sidecars of ${targetText(target)} started`);
  }
  const started: DccKind[] = [];
  results.forEach((result, index) => {
    const agent = all[index]!;
    if (result.status === "fulfilled") started.push(agent.dcc);
    else log(`the ${agent.dcc} sidecar (${agent.name}) did not start: ${(result.reason as Error).message}`);
  });
  if (started.length === 0) {
    await supervisor.shutdown();
    throw new Error(`no sidecar of agents.json started for ${targetText(target)}`);
  }

  const js = jetstream(nc);
  const durables = durableNames(target);
  let jsm: JetStreamManager;
  let host: PiHost | undefined;
  let control: Subscription;
  try {
    // Whatever fails from here (the bus, a session dir that cannot be made, a closed
    // connection) reaps the sidecars, which run detached and would outlive the process.
    jsm = await jetstreamManager(nc);
    // A handoff on a topic VFX_EVENTS does not take could only fail at the first export, after
    // the event's work is done and on every try: refused here, with the sidecars reaped.
    for (const { agent, handoff } of options.handoffs?.all() ?? []) {
      const { name, topic } = handoff.recipe;
      let stream: string;
      try {
        stream = await jsm.streams.find(topic);
      } catch (error) {
        throw new Error(`the handoff ${name} of ${agent} publishes on ${topic}, which no stream takes (${(error as Error).message})`);
      }
      if (stream !== "VFX_EVENTS") throw new Error(`the handoff ${name} of ${agent} publishes on ${topic}, which ${stream} takes, not VFX_EVENTS`);
    }
    host = new PiHost({
      agents,
      models: options.models,
      sidecars: supervisor,
      dataDir: options.dataDir,
      ownerId: id,
      approvals: jetStreamApprovals(js),
      decisionsWaiting: () => hasUnhandled(jsm, APPROVALS_STREAM, durables.decisions),
      events: jetStreamEvents(js),
      ...(options.handoffs === undefined ? {} : { handoffs: options.handoffs }),
      ...(options.leaseTtlSec === undefined ? {} : { leaseTtlSec: options.leaseTtlSec }),
      ...(options.paths === undefined ? {} : { paths: options.paths }),
      ...(audit === undefined ? {} : { audit }),
    });
    control = serveWorkerControl(nc, new WorkerControl({ supervisor, target, orchestrator: id, onProblem: log }));
  } catch (error) {
    await host?.close();
    await supervisor.shutdown();
    throw error;
  }
  const dispatcher = forShot(
    new Dispatcher({
      host,
      deadLetters: new JetStreamDeadLetters(js),
      ...(audit === undefined ? {} : { audit }),
      ...(options.overlapPolicy === undefined ? {} : { overlapPolicy: options.overlapPolicy }),
      // The last delivery the bus makes is dead-lettered, not handed back to be dropped (5.11).
      ...(typeof options.consumerConfig.max_deliver === "number" ? { maxDeliver: options.consumerConfig.max_deliver } : {}),
      // A session being prepared keeps its message's ack wait extended, four times within it.
      ...(typeof options.consumerConfig.ack_wait === "number" && options.consumerConfig.ack_wait > 0
        ? { workingIntervalMs: options.consumerConfig.ack_wait / 1_000_000 / 4 }
        : {}),
    }),
    target,
  );
  const abort = new AbortController();
  const consuming = [
    consumeEvents({ js, jsm, dispatcher, durable: durables.events, consumerConfig: options.consumerConfig, signal: abort.signal }),
    consumeEvents({
      js,
      jsm,
      dispatcher,
      durable: durables.decisions,
      stream: APPROVALS_STREAM,
      consumerConfig: options.consumerConfig,
      filterSubjects: ["workflow.approved", "workflow.rejected"],
      signal: abort.signal,
    }),
  ];
  // One consumer failing (its stream gone, the bus refusing) ends the other: the shot is not
  // half served. `done` rejects with the first failure.
  const done = Promise.all(consuming.map((consumer) => consumer.catch((error: unknown) => {
    abort.abort();
    throw error;
  }))).then(() => undefined);
  done.catch(() => {}); // the caller awaits it; an unhandled rejection must not end the process first

  let stopping: Promise<void> | null = null;
  const stop = () => {
    stopping ??= (async () => {
      abort.abort();
      await Promise.allSettled(consuming);
      await host!.close();
      await supervisor.shutdown();
      // Last: until here a `bjorn workers status` is still answered (SHUTTING_DOWN once the
      // supervisor's shutdown began).
      control.unsubscribe();
    })();
    return stopping;
  };
  return { id, supervisor, host: host!, started, done, stop };
}
