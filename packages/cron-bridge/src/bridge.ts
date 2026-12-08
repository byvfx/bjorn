// The stateless cron-to-bus bridge (spec 2, 5.1, 5.3). Each tick publishes every fire in
// (last tick, now], where "last tick" is never older than the lookback: a bridge that restarts
// publishes the last five minutes again, and the bus drops what it already holds (Nats-Msg-Id,
// within VFX_EVENTS's 15-minute duplicate window), so nothing is lost and nothing runs twice.
// What it remembers between ticks is only how far it got, and only to save the bus the repeats.
import type { JetStreamClient } from "@nats-io/jetstream";
import type { EventEnvelope } from "@vfx-harness/contracts";
import { ENVELOPE_DEFAULTS, type EnvelopeDefaults, type Fire, MINUTE_MS, envelopeFor, firesBetween } from "./fires.ts";
import type { Schedule } from "./schedules.ts";

/** Where the bridge publishes; a JetStream client in production, a fake in unit tests. */
export interface Publisher {
  /** `msgId` is the `Nats-Msg-Id`: a second publish of it within the window is a duplicate. */
  publish(subject: string, data: Uint8Array, msgId: string): Promise<{ duplicate: boolean }>;
}

/** Publish to VFX_EVENTS, and fail rather than land in another stream. */
export function jetStreamPublisher(js: JetStreamClient, streamName = "VFX_EVENTS"): Publisher {
  return {
    async publish(subject, data, msgId) {
      const ack = await js.publish(subject, data, { msgID: msgId, expect: { streamName } });
      return { duplicate: ack.duplicate };
    },
  };
}

/**
 * A NATS server URL fit for a log line: a user, password or token before the `@` is dropped, so
 * `nats://user:secret@host:4222` prints as `nats://host:4222`. Everything up to the last `@` goes,
 * since a malformed URL is printed too (in the refusal) and a raw token may hold a `/`. Each
 * server of a comma-separated list is cleaned.
 */
export function printableNatsUrl(url: string): string {
  // Split only where a scheme follows the comma: a comma may sit inside a password, and a split
  // there would leave the part before it, which has no `@`, uncleaned. A list without schemes is
  // one piece, cleaned up to its last `@`: less of it printed, nothing secret.
  return url
    .split(/,(?=\s*[a-z][a-z0-9+.-]*:\/\/)/i)
    .map((server) => server.replace(/^(\s*(?:[a-z][a-z0-9+.-]*:\/\/)?).*@/is, "$1"))
    .join(",");
}

export interface BridgeOptions {
  schedules: readonly Schedule[];
  publisher: Publisher;
  /** Section 5.3: five minutes. It must stay under VFX_EVENTS's duplicate window. */
  lookbackMs?: number;
  intervalMs?: number;
  /** The clock decides only which window is due; nothing published is derived from it. */
  now?: () => number;
  envelopeDefaults?: Partial<EnvelopeDefaults>;
  onPublished?: (fire: Fire, envelope: EventEnvelope, duplicate: boolean) => void;
  onError?: (error: Error, fire: Fire | null) => void;
}

export interface TickResult {
  /** The window evaluated: minutes after `afterMs`, up to and including `untilMs`. */
  afterMs: number;
  untilMs: number;
  published: number;
  duplicates: number;
  /** A publish failed: the window is evaluated again next tick. */
  failed: boolean;
}

export const LOOKBACK_MS = 5 * MINUTE_MS;

export class CronBridge {
  readonly #options: BridgeOptions;
  readonly #defaults: EnvelopeDefaults;
  readonly #encoder = new TextEncoder();
  /** The newest minute whose fires are all on the bus. */
  #doneUntil: number | null = null;
  #timer: NodeJS.Timeout | null = null;
  #running: Promise<unknown> | null = null;
  #stopped = false;

  constructor(options: BridgeOptions) {
    this.#options = options;
    this.#defaults = { ...ENVELOPE_DEFAULTS, ...options.envelopeDefaults };
  }

  async tick(): Promise<TickResult> {
    const now = (this.#options.now ?? Date.now)();
    const untilMs = Math.floor(now / MINUTE_MS) * MINUTE_MS;
    const floor = untilMs - (this.#options.lookbackMs ?? LOOKBACK_MS);
    const afterMs = Math.max(this.#doneUntil ?? floor, floor);
    const result: TickResult = { afterMs, untilMs, published: 0, duplicates: 0, failed: false };
    for (const fire of firesBetween(this.#options.schedules, afterMs, untilMs)) {
      try {
        const envelope = envelopeFor(fire, this.#defaults);
        const data = this.#encoder.encode(JSON.stringify(envelope));
        const { duplicate } = await this.#options.publisher.publish(envelope.topic, data, envelope.durability.idempotency_key);
        if (duplicate) result.duplicates += 1;
        else result.published += 1;
        this.#report(() => this.#options.onPublished?.(fire, envelope, duplicate));
      } catch (error) {
        // Keep the window: the next tick publishes it again, and the bus drops what got through.
        result.failed = true;
        this.#report(() => this.#options.onError?.(error as Error, fire));
        return result;
      }
    }
    // A clock that steps back does not move the mark back with it.
    this.#doneUntil = Math.max(this.#doneUntil ?? untilMs, untilMs);
    return result;
  }

  /** Tick now and then every `intervalMs` (15 s by default) until `stop()`. */
  start(): void {
    if (this.#timer !== null || this.#running !== null) return;
    this.#stopped = false;
    const loop = () => {
      this.#running = this.tick()
        .catch((error: Error) => this.#report(() => this.#options.onError?.(error, null)))
        .finally(() => {
          this.#running = null;
          if (!this.#stopped) this.#timer = setTimeout(loop, this.#options.intervalMs ?? 15_000);
        });
    };
    loop();
  }

  /** Stop ticking; resolves once a tick under way has finished. */
  async stop(): Promise<void> {
    this.#stopped = true;
    if (this.#timer !== null) clearTimeout(this.#timer);
    this.#timer = null;
    await this.#running;
  }

  #report(hook: () => void): void {
    try {
      hook();
    } catch (error) {
      process.emitWarning(`a cron bridge hook failed: ${(error as Error).message}`);
    }
  }
}
