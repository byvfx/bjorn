// The session dispatcher (spec section 5.2): one bus message at a time per session, the hop
// ceiling, the processed_keys no-op, the schedule overlap policy, the turn, and retry with
// backoff into the dead-letter queue.
import { EventEnvelope, type JsonObject, type PiDccAppState, type ProcessedKeyStatus } from "@vfx-harness/contracts";
import type { AuditInput, AuditLog } from "./audit_log.ts";

/** A delivered bus message, as the dispatcher needs it (a JetStream `JsMsg` adapts to it). */
export interface BusMessage {
  readonly subject: string;
  readonly data: Uint8Array;
  /** 1 on the first delivery. */
  readonly deliveryCount: number;
  ack(): void;
  nak(delayMs?: number): void;
  /** Extend the ack wait while the turn is still working. */
  working(): void;
  /** Never deliver it again. */
  term(reason?: string): void;
}

/** Where a message that cannot be processed goes (`dlq.>`). */
export interface DeadLetterQueue {
  publish(message: { subject: string; data: Uint8Array }, reason: string, detail: JsonObject): Promise<void>;
}

/** Thrown by `prepare` while another live process holds the session's lease. */
export class LeaseHeldError extends Error {
  override name = "LeaseHeldError";
}

/**
 * Thrown by the host while another session's work holds the sidecar the event needs on another
 * workfile (one sidecar serves every session of its DCC): naked like a busy session.
 */
export class SidecarBusyError extends Error {
  override name = "SidecarBusyError";
}

/** The agent sessions, as the dispatcher drives them (the Pi Durable host). */
export interface SessionHost {
  /** Open the session and take its lease; the state, or `null` for a session not started yet. */
  prepare(envelope: EventEnvelope): Promise<PiDccAppState | null>;
  /** Record a key that ends without a turn (an overlap skip, a dead letter). */
  recordKey(envelope: EventEnvelope, status: ProcessedKeyStatus): Promise<void>;
  /** Run the agent's turn for the event and commit the session's state with the key recorded. */
  runTurn(envelope: EventEnvelope, signals: { working: () => void }): Promise<void>;
}

export type OverlapPolicy = "skip" | "queue";

export interface DispatcherOptions {
  host: SessionHost;
  deadLetters: DeadLetterQueue;
  audit?: AuditLog;
  /** A schedule's `overlap_policy` from schedules.json (section 5.1); default `skip`. */
  overlapPolicy?: (envelope: EventEnvelope) => OverlapPolicy;
  /** How long a queued schedule tick waits; section 5.2 says 15 s. */
  queueDelayMs?: number;
  /** The redelivery delay when the dead-letter queue cannot be reached. */
  defaultBackoffMs?: number;
}

export type Outcome =
  | "dead_lettered"
  | "busy"
  | "duplicate"
  | "skipped"
  | "queued"
  | "completed"
  | "retry"
  | "lease_held";

export class Dispatcher {
  readonly #options: DispatcherOptions;
  readonly #busy = new Set<string>();

  constructor(options: DispatcherOptions) {
    this.#options = options;
  }

  /** Sessions with a message being processed now. */
  get activeSessions(): ReadonlySet<string> {
    return this.#busy;
  }

  async handle(message: BusMessage): Promise<Outcome> {
    const envelope = this.#read(message);
    if (envelope === null) {
      return (await this.#deadLetter(message, null, "invalid_envelope", {})) ? "dead_lettered" : "retry";
    }
    const { trace, durability } = envelope;
    // 1. The hop ceiling (guardrail 1).
    if (trace.hop_count > trace.max_hops) {
      const routed = await this.#deadLetter(message, envelope, "max_hops_exceeded", {
        hop_count: trace.hop_count,
        max_hops: trace.max_hops,
      });
      return routed ? "dead_lettered" : "retry";
    }
    // 2. One message per session at a time; the other sessions are never held up.
    const session = durability.session_id;
    if (this.#busy.has(session)) {
      message.nak(durability.backoff_ms);
      return "busy";
    }
    this.#busy.add(session);
    try {
      return await this.#process(message, envelope);
    } finally {
      this.#busy.delete(session);
    }
  }

  async #process(message: BusMessage, envelope: EventEnvelope): Promise<Outcome> {
    const { durability } = envelope;
    const attempt = durability.attempt + message.deliveryCount - 1;
    this.#write(envelope, { level: "info", kind: "event_received", data: { topic: envelope.topic, attempt } });
    try {
      // 3. A key already processed is a no-op.
      const state = await this.#options.host.prepare(envelope);
      if (state !== null && Object.hasOwn(state.processed_keys, durability.idempotency_key)) {
        message.ack();
        return "duplicate";
      }
      // 4. A schedule tick while work is in flight.
      // A call held for approval (ADR-025) is not work in flight: it waits for a person, perhaps
      // for a day, and the next run of the shot must not queue or skip behind it.
      const working = state?.in_flight.some((task) => task.status !== "awaiting_approval") ?? false;
      if (envelope.topic.startsWith("schedule.") && working) {
        if ((this.#options.overlapPolicy?.(envelope) ?? "skip") === "queue") {
          message.nak(this.#options.queueDelayMs ?? 15_000);
          return "queued";
        }
        await this.#options.host.recordKey(envelope, "skipped");
        message.ack();
        return "skipped";
      }
      // 5. The turn; worker.progress extends the ack wait.
      await this.#options.host.runTurn(envelope, { working: () => message.working() });
      message.ack();
      return "completed";
    } catch (error) {
      if (error instanceof LeaseHeldError) {
        message.nak(durability.backoff_ms);
        return "lease_held";
      }
      if (error instanceof SidecarBusyError) {
        message.nak(durability.backoff_ms);
        return "busy";
      }
      // 6. Back off, then the dead-letter queue.
      const reason = (error as Error).message;
      if (attempt >= durability.max_attempts) {
        if (!(await this.#deadLetter(message, envelope, "max_attempts_exceeded", { attempt, error: reason }))) {
          return "retry";
        }
        try {
          await this.#options.host.recordKey(envelope, "failed");
        } catch {
          // The dead letter is what matters; the key may stay unrecorded.
        }
        return "dead_lettered";
      }
      this.#write(envelope, {
        level: "warn",
        kind: "event_received",
        outcome: "error",
        data: { topic: envelope.topic, attempt, retry_in_ms: durability.backoff_ms * attempt, error: reason },
      });
      message.nak(durability.backoff_ms * attempt);
      return "retry";
    }
  }

  #read(message: BusMessage): EventEnvelope | null {
    try {
      const parsed = EventEnvelope.safeParse(JSON.parse(new TextDecoder().decode(message.data)));
      return parsed.success ? parsed.data : null;
    } catch {
      return null;
    }
  }

  async #deadLetter(
    message: BusMessage,
    envelope: EventEnvelope | null,
    reason: string,
    detail: JsonObject,
  ): Promise<boolean> {
    try {
      await this.#options.deadLetters.publish({ subject: message.subject, data: message.data }, reason, detail);
    } catch (error) {
      // Not dead-lettered: leave the message to the bus, which delivers it again.
      process.emitWarning(`could not dead-letter a message on ${message.subject}: ${(error as Error).message}`);
      message.nak(this.#options.defaultBackoffMs ?? 5_000);
      return false;
    }
    this.#write(envelope, { level: "error", kind: "dlq_routed", data: { subject: message.subject, reason, ...detail } });
    message.term(reason);
    return true;
  }

  #write(envelope: EventEnvelope | null, entry: Omit<AuditInput, "ts">): void {
    const line: AuditInput = { ...entry };
    if (envelope !== null) {
      line.trace_id = envelope.trace.trace_id;
      line.session_id = envelope.durability.session_id;
      line.event_id = envelope.event_id;
      line.idempotency_key = envelope.durability.idempotency_key;
    }
    try {
      this.#options.audit?.write(line);
    } catch (error) {
      process.emitWarning(`could not write the ${entry.kind} audit line: ${(error as Error).message}`);
    }
  }
}
