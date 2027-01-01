// The session dispatcher (spec sections 5.2 and 5.11): one bus message at a time per session, the
// hop ceiling, the processed_keys no-op, the schedule overlap policy, the turn, and retry with
// backoff into the dead-letter queue. A try that failed is counted here; a message handed back
// because its session is busy is not (ADR-028).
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
 * Thrown by the host while a call still under way holds the lock of the session's sidecar past
 * the wait of the `scene.open` the event needs (-32005): handed back like a busy session, and
 * no more counted as a failure than the lock is (6.5).
 */
export class SidecarBusyError extends Error {
  override name = "SidecarBusyError";
}

/** The agent sessions, as the dispatcher drives them (the Pi Durable host). */
export interface SessionHost {
  /**
   * Open the session and take its lease; the state, or `null` for a session not started yet.
   * `working` extends the message's ack wait while this waits (a lock, a recovery).
   */
  prepare(envelope: EventEnvelope, signals: { working: () => void }): Promise<PiDccAppState | null>;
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
  /**
   * The consumer's `max_deliver` (5.4): on a message's last delivery, what would be handed back
   * to the bus is dead-lettered instead, since the bus would deliver it no more and drop it
   * without a word. Left out: no delivery is taken for the last.
   */
  maxDeliver?: number;
  /**
   * How often a message's ack wait is extended while its session is prepared: well inside the
   * consumer's `ack_wait` (5.4), a quarter of it as the orchestrator sets it. Default 30 s,
   * which is also what a value that is no positive number gets; never under 50 ms.
   */
  workingIntervalMs?: number;
}

/** A busy or lease-held hand-back waits `backoff_ms` times the delivery count, within these. */
const HAND_BACK_MIN_MS = 1_000;
const HAND_BACK_MAX_MS = 60_000;
/** Failure counts kept at most: a message naked for a retry and never delivered again leaves one. */
const MAX_COUNTED = 10_000;
/** A quarter of the shipped `ack_wait` (120 s): three signals may be lost before the bus delivers again. */
const WORKING_INTERVAL_MS = 30_000;
/** No oftener than this, whatever is asked: a timer of 0 ms would flood the bus. */
const WORKING_INTERVAL_MIN_MS = 50;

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
  /**
   * The event each busy session is on, and the highest delivery of that event's message seen so
   * far: the bus delivers a message again when its ack wait runs out under a long turn.
   */
  readonly #busy = new Map<string, { key: string; deliveries: number }>();
  /**
   * Tries that failed, by session and idempotency key, until the message is acked or
   * dead-lettered. In memory: a restart forgets them, and the event gets its tries again.
   */
  readonly #failures = new Map<string, number>();

  constructor(options: DispatcherOptions) {
    this.#options = options;
  }

  /** Sessions with a message being processed now. */
  get activeSessions(): ReadonlySet<string> {
    return new Set(this.#busy.keys());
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
    const running = this.#busy.get(session);
    if (running?.key === durability.idempotency_key) {
      // The event under way, delivered again: its turn answers for the message, with an ack or
      // with what a failure gets. It is never dead-lettered from under that turn; the turn is
      // told how often the bus has delivered it, so a failure on the last delivery is not naked
      // into nothing.
      running.deliveries = Math.max(running.deliveries, message.deliveryCount);
      message.nak(this.#handBackDelay(message, envelope));
      return "busy";
    }
    if (running !== undefined) {
      const outcome = await this.#handBack(message, envelope, "busy");
      // Said once, at the first delivery: without a line nothing tells that the event is still to come.
      if (outcome === "busy" && message.deliveryCount === 1) {
        this.#write(envelope, { level: "info", kind: "event_received", data: { topic: envelope.topic, delivery: 1, waits: true } });
      }
      return outcome;
    }
    this.#busy.set(session, { key: durability.idempotency_key, deliveries: message.deliveryCount });
    try {
      return await this.#process(message, envelope);
    } finally {
      this.#busy.delete(session);
    }
  }

  async #process(message: BusMessage, envelope: EventEnvelope): Promise<Outcome> {
    const { durability } = envelope;
    // The tries that failed, not the bus's deliveries: a hand-back is no try (5.11).
    const counted = `${durability.session_id}\n${durability.idempotency_key}`;
    const attempt = durability.attempt + (this.#failures.get(counted) ?? 0);
    const settled = <T extends Outcome>(outcome: T): T => {
      this.#failures.delete(counted);
      return outcome;
    };
    this.#write(envelope, {
      level: "info",
      kind: "event_received",
      data: { topic: envelope.topic, attempt, delivery: message.deliveryCount },
    });
    try {
      // 3. A key already processed is a no-op.
      const state = await this.#whilePreparing(message, () =>
        this.#options.host.prepare(envelope, { working: () => message.working() }),
      );
      if (state !== null && Object.hasOwn(state.processed_keys, durability.idempotency_key)) {
        message.ack();
        return settled("duplicate");
      }
      // 4. A schedule tick while work is in flight.
      // A call held for approval (ADR-025) is not work in flight: it waits for a person, perhaps
      // for a day, and the next run of the shot must not queue or skip behind it.
      const working = state?.in_flight.some((task) => task.status !== "awaiting_approval") ?? false;
      if (envelope.topic.startsWith("schedule.") && working) {
        if ((this.#options.overlapPolicy?.(envelope) ?? "skip") === "queue") {
          return await this.#handBack(message, envelope, "queued");
        }
        await this.#options.host.recordKey(envelope, "skipped");
        message.ack();
        return settled("skipped");
      }
      // 5. The turn; worker.progress extends the ack wait.
      await this.#options.host.runTurn(envelope, { working: () => message.working() });
      message.ack();
      return settled("completed");
    } catch (error) {
      if (error instanceof LeaseHeldError) return this.#handBack(message, envelope, "lease_held");
      if (error instanceof SidecarBusyError) return this.#handBack(message, envelope, "busy");
      // 6. Back off, then the dead-letter queue.
      const reason = (error as Error).message;
      if (attempt >= durability.max_attempts) {
        return (await this.#giveUp(message, envelope, "max_attempts_exceeded", { attempt, error: reason }))
          ? settled("dead_lettered")
          : "retry";
      }
      this.#failures.delete(counted); // set again below: the newest count is the last to be dropped
      this.#failures.set(counted, attempt - durability.attempt + 1);
      if (this.#failures.size > MAX_COUNTED) this.#failures.delete(this.#failures.keys().next().value!);
      if (this.#lastDelivery(message, envelope)) {
        const detail = { deliveries: this.#deliveries(message, envelope), outcome: "retry", attempt, error: reason };
        return (await this.#giveUp(message, envelope, "max_deliveries_exceeded", detail)) ? settled("dead_lettered") : "retry";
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

  /**
   * `prepare`, with the message's ack wait extended on a timer for as long as it takes (5.11).
   * The host's own signals mark single waits (a start, a lock); a sidecar's start, its
   * `scene.open` and a recovery each end within the ack wait and together need not, and the
   * bus would deliver the event again under its own preparation.
   */
  async #whilePreparing<T>(message: BusMessage, prepare: () => Promise<T>): Promise<T> {
    const asked = this.#options.workingIntervalMs;
    const every =
      asked !== undefined && Number.isFinite(asked) && asked > 0 ? Math.max(asked, WORKING_INTERVAL_MIN_MS) : WORKING_INTERVAL_MS;
    const beat = setInterval(() => {
      try {
        message.working();
      } catch {
        // The connection is gone: the bus delivers the message again, which is what it is for.
      }
    }, every);
    try {
      return await prepare();
    } finally {
      clearInterval(beat);
    }
  }

  /** How often the bus has delivered the message: this delivery, or a later one seen while its turn ran. */
  #deliveries(message: BusMessage, envelope: EventEnvelope): number {
    const running = this.#busy.get(envelope.durability.session_id);
    const later = running?.key === envelope.durability.idempotency_key ? running.deliveries : 0;
    return Math.max(message.deliveryCount, later);
  }

  /** The bus delivers this message no more (`max_deliver`, 5.4). */
  #lastDelivery(message: BusMessage, envelope: EventEnvelope): boolean {
    const max = this.#options.maxDeliver;
    return max !== undefined && max > 0 && this.#deliveries(message, envelope) >= max;
  }

  /** A busy or lease-held hand-back waits longer each time: `backoff_ms` times the delivery count, 1 s to 60 s. */
  #handBackDelay(message: BusMessage, envelope: EventEnvelope): number {
    return Math.min(Math.max(envelope.durability.backoff_ms * message.deliveryCount, HAND_BACK_MIN_MS), HAND_BACK_MAX_MS);
  }

  /**
   * Hand a message back to the bus for later, which is no failed try: its session is busy with
   * another event or its sidecar's lock, another process holds its lease, or a schedule tick
   * queues behind work in flight. Each busy or lease-held hand-back waits longer than the last,
   * so a long cook costs few deliveries. On the last delivery it is dead-lettered instead.
   */
  async #handBack(message: BusMessage, envelope: EventEnvelope, outcome: "busy" | "lease_held" | "queued"): Promise<Outcome> {
    const { durability } = envelope;
    if (this.#lastDelivery(message, envelope)) {
      const detail = { deliveries: this.#deliveries(message, envelope), outcome };
      // A session leased to another process is that process's to write: the key is not recorded.
      if (!(await this.#giveUp(message, envelope, "max_deliveries_exceeded", detail, outcome !== "lease_held"))) return "retry";
      this.#failures.delete(`${durability.session_id}\n${durability.idempotency_key}`);
      return "dead_lettered";
    }
    message.nak(outcome === "queued" ? (this.#options.queueDelayMs ?? 15_000) : this.#handBackDelay(message, envelope));
    return outcome;
  }

  /**
   * Dead-letter an event that gets no more tries and, with `record`, record its key as failed;
   * false when the queue could not be reached.
   */
  async #giveUp(message: BusMessage, envelope: EventEnvelope, reason: string, detail: JsonObject, record = true): Promise<boolean> {
    if (!(await this.#deadLetter(message, envelope, reason, detail))) return false;
    if (!record) return true;
    try {
      await this.#options.host.recordKey(envelope, "failed");
    } catch {
      // The dead letter is what matters; the key may stay unrecorded.
    }
    return true;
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
