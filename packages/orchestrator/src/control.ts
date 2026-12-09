// `harness workers` on the orchestrator's side (spec 5.10, ADR-026): the answer to a
// harness_control.v1 WorkersRequest on `harness.control.workers.<verb>`, from the shot's
// SidecarSupervisor, and the core NATS subscription that serves it.
import { randomBytes } from "node:crypto";
import type { Msg, NatsConnection, Subscription } from "@nats-io/transport-node";
import {
  CONTROL_ERRORS,
  CONTROL_SUBJECT_PREFIX,
  type ControlError,
  type ControlTarget,
  type DccKind,
  type PingOutcome,
  type Sidecar,
  type Worker,
  WorkersReply,
  WorkersRequest,
} from "@vfx-harness/contracts";
import { RpcCallError, type SidecarClient } from "./sidecar_client.ts";
import { SupervisorError } from "./supervisor.ts";

/** `show/sequence/shot`, as `--target` takes it. */
export function parseTarget(text: string): ControlTarget | null {
  const parts = text.split("/");
  if (parts.length !== 3 || parts.some((part) => part.length === 0)) return null;
  const [show, sequence, shot] = parts as [string, string, string];
  return { show, sequence, shot };
}

export const targetText = (target: ControlTarget): string => `${target.show}/${target.sequence}/${target.shot}`;

const sameTarget = (a: ControlTarget, b: ControlTarget): boolean =>
  a.show === b.show && a.sequence === b.sequence && a.shot === b.shot;

/** A fresh `ctl_` request id: 26 hex digits, like an event id's. */
export const controlRequestId = (): string => `ctl_${randomBytes(13).toString("hex")}`;

/** One supervised sidecar, as the answer reads it (a `ManagedSidecar`). */
export interface ControlledSidecar {
  readonly dcc: DccKind;
  readonly halted: boolean;
  state(): Sidecar;
}

/** The shot's sidecars, as the answer drives them (the `SidecarSupervisor`). */
export interface ControlledSupervisor {
  sidecars(): readonly ControlledSidecar[];
  get(dcc: DccKind): ControlledSidecar | undefined;
  client(dcc: DccKind): SidecarClient;
  restart(dcc: DccKind): Promise<void>;
  /** Its crashes within the crash window, as of now. */
  recentCrashes(dcc: DccKind): number;
  readonly shuttingDown: boolean;
}

export interface WorkerControlOptions {
  supervisor: ControlledSupervisor;
  /** The shot this orchestrator serves: a request naming another is not answered. */
  target: ControlTarget;
  /** This orchestrator's id in every reply (`<host>:<pid>`, as its leases). */
  orchestrator: string;
  /** How long `ping` waits for each `worker.ping`. Default 5 s. */
  pingTimeoutMs?: number;
  /** Told why a restart failed or a request was not answered; the reply carries only a token. */
  onProblem?: (message: string) => void;
}

const failure = (code: keyof typeof CONTROL_ERRORS, detail: string): { error: ControlError } => ({
  error: { code: CONTROL_ERRORS[code], message: code, data: { detail } },
});

/** Answers `harness workers` for one shot's supervisor. */
export class WorkerControl {
  readonly #options: WorkerControlOptions;
  /** A restart under way per DCC: a second request for it waits on the same one. */
  readonly #restarting = new Map<DccKind, Promise<void>>();

  constructor(options: WorkerControlOptions) {
    this.#options = options;
  }

  /**
   * The reply to a request that arrived on `subject`, or `null` for none: a request that is not a
   * WorkersRequest (it has no id to answer), or one naming another shot (its orchestrator answers).
   */
  async answer(subject: string, data: Uint8Array): Promise<WorkersReply | null> {
    let request: WorkersRequest;
    try {
      request = WorkersRequest.parse(JSON.parse(new TextDecoder().decode(data)));
    } catch {
      this.#problem(`a request on ${subject} is not a harness_control.v1 WorkersRequest: not answered`);
      return null;
    }
    const { target, supervisor } = this.#options;
    if (request.target !== undefined && !sameTarget(request.target, target)) return null;
    const reply = (body: { workers: Worker[] } | { error: ControlError }): WorkersReply =>
      WorkersReply.parse({ spec_version: "1.0", request_id: request.request_id, orchestrator: this.#options.orchestrator, target, ...body });

    if (subject !== `${CONTROL_SUBJECT_PREFIX}.${request.verb}`) return reply(failure("INVALID_PARAMS", "VERB_MISMATCH"));
    if (supervisor.shuttingDown) return reply(failure("INTERNAL_ERROR", "SHUTTING_DOWN"));
    let named: readonly ControlledSidecar[] = supervisor.sidecars();
    if (request.dcc !== undefined) {
      const sidecar = supervisor.get(request.dcc);
      if (sidecar === undefined) return reply(failure("INVALID_PARAMS", "NO_SUCH_WORKER"));
      named = [sidecar];
    }
    switch (request.verb) {
      case "status":
        return reply({ workers: named.map((sidecar) => this.#worker(sidecar)) });
      case "ping":
        return reply({
          workers: await Promise.all(named.map(async (sidecar) => ({ ...this.#worker(sidecar), ping: await this.#ping(sidecar.dcc, request.request_id) }))),
        });
      case "restart": {
        // The schema makes a restart name its dcc, so `named` is that one sidecar.
        const dcc = request.dcc!;
        try {
          await this.#restart(dcc);
        } catch (error) {
          this.#problem(`could not restart the ${dcc} sidecar (${request.initiator}): ${(error as Error).message}`);
          return reply(supervisor.shuttingDown ? failure("INTERNAL_ERROR", "SHUTTING_DOWN") : failure("INTERNAL_ERROR", "RESTART_FAILED"));
        }
        const restarted = supervisor.get(dcc);
        return restarted === undefined ? reply(failure("INTERNAL_ERROR", "RESTART_FAILED")) : reply({ workers: [this.#worker(restarted)] });
      }
    }
  }

  #worker(sidecar: ControlledSidecar): Worker {
    return {
      dcc: sidecar.dcc,
      sidecar: sidecar.state(),
      halted: sidecar.halted,
      crashes: this.#options.supervisor.recentCrashes(sidecar.dcc),
    };
  }

  async #ping(dcc: DccKind, requestId: string): Promise<PingOutcome> {
    const { target } = this.#options;
    const started = performance.now();
    try {
      await this.#options.supervisor.client(dcc).call("worker.ping", {}, {
        traceId: `trc_control_${requestId}`,
        sessionId: `pi_sess_${dcc}_${target.show}_${target.sequence}_${target.shot}`,
        idempotencyKey: `control:${requestId}:${dcc}:ping`,
        timeoutMs: this.#options.pingTimeoutMs ?? 5_000,
        graceMs: 0,
      });
      return { ok: true, ms: Math.round(performance.now() - started) };
    } catch (error) {
      return { ok: false, detail: pingFailure(error) };
    }
  }

  #restart(dcc: DccKind): Promise<void> {
    const running = this.#restarting.get(dcc);
    if (running !== undefined) return running;
    const restart = this.#options.supervisor.restart(dcc).finally(() => this.#restarting.delete(dcc));
    this.#restarting.set(dcc, restart);
    return restart;
  }

  #problem(message: string): void {
    if (this.#options.onProblem) this.#options.onProblem(message);
    else process.emitWarning(message);
  }
}

/**
 * Why a ping failed, as a token (harness_control.v1 `PingOutcome.detail`): NOT_RUNNING when the
 * supervisor has no ready client (starting, respawning, stopping, halted), TIMEOUT when no answer
 * came in time, DISCONNECTED when the connection went, else the sidecar's own error name.
 */
export function pingFailure(error: unknown): string {
  if (error instanceof SupervisorError) return "NOT_RUNNING";
  if (error instanceof RpcCallError) {
    if (error.code !== 0) return /^[A-Z][A-Z0-9_]*$/.test(error.message) ? error.message : "RPC_ERROR";
    return /^no answer to /.test(error.message) ? "TIMEOUT" : "DISCONNECTED";
  }
  return "RPC_ERROR";
}

/**
 * Serve `harness.control.workers.*` on core NATS until the subscription is drained or closed.
 * Each request is answered as it comes: a slow restart holds up no status query.
 */
export function serveWorkerControl(nc: NatsConnection, control: WorkerControl): Subscription {
  return nc.subscribe(`${CONTROL_SUBJECT_PREFIX}.*`, {
    callback: (error, message: Msg) => {
      if (error !== null) return;
      void control
        .answer(message.subject, message.data)
        .then((reply) => {
          if (reply !== null) message.respond(new TextEncoder().encode(JSON.stringify(reply)));
        })
        .catch((failed: Error) => process.emitWarning(`could not answer ${message.subject}: ${failed.message}`));
    },
  });
}
