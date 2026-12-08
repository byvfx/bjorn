// The stateless cron-to-bus bridge (spec 2, 5.1, 5.3). Each tick publishes every fire in
// (last tick, now], where "last tick" is never older than the lookback: a bridge that restarts
// publishes the last five minutes again, and the bus drops what it already holds (Nats-Msg-Id,
// within VFX_EVENTS's 15-minute duplicate window), so nothing is lost and nothing runs twice.
// A fire whose publish failed is tried again each tick for up to ten minutes, past the lookback.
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

const SERVER = String.raw`\s*(?:[a-z][a-z0-9+.-]*://)?(?:\[[0-9a-f:.]*\]|[a-z0-9._-]*)(?::[0-9]+)?/?\s*`;
const PLAIN_SERVERS = new RegExp(`^${SERVER}(?:,${SERVER})*$`, "i");

/**
 * A NATS server URL fit for a log line: `nats://user:secret@host:4222` prints as
 * `nats://***@host:4222`. A malformed URL is printed too (in the refusal), so nothing is assumed
 * about the secret's characters.
 */
export function printableNatsUrl(url: string): string {
  // A secret may hold anything, a comma or a whole `,nats://` included, so no split of a list is
  // safe. Only what follows the last `@` is surely not secret: everything before it, after the
  // leading scheme, is hidden. Hosts of a list before the last `@` go with it.
  // With no `@` there is no user info, but a password typed without its host (`nats://u:pw`)
  // still is one: only a list of plain host[:port] is printed as it is.
  const at = url.lastIndexOf("@");
  if (at === -1) return PLAIN_SERVERS.test(url) ? url : "(NATS_URL hidden: it is not a list of host:port)";
  const scheme = /^\s*[a-z][a-z0-9+.-]*:\/\//i.exec(url)?.[0] ?? "";
  return `${scheme}***@${url.slice(at + 1)}`;
}

export interface BridgeOptions {
  schedules: readonly Schedule[];
  publisher: Publisher;
  /** Section 5.3: five minutes. It must stay under VFX_EVENTS's duplicate window. */
  lookbackMs?: number;
  /**
   * How long a fire whose publish failed is tried again, though the lookback has moved past it:
   * ten minutes. It must stay under VFX_EVENTS's duplicate window too.
   */
  retryMs?: number;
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
export const RETRY_MS = 10 * MINUTE_MS;

export class CronBridge {
  readonly #options: BridgeOptions;
  readonly #defaults: EnvelopeDefaults;
  readonly #encoder = new TextEncoder();
  /** The newest minute whose fires are all on the bus. */
  #doneUntil: number | null = null;
  /** The minute before a fire whose publish failed: the next tick starts there. */
  #retryAfter: number | null = null;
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
    let afterMs = Math.max(this.#doneUntil ?? floor, floor);
    if (this.#retryAfter !== null) {
      // A failed fire older than the lookback is still due, until the retry limit gives it up.
      afterMs = Math.min(afterMs, Math.max(this.#retryAfter, untilMs - (this.#options.retryMs ?? RETRY_MS)));
    }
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
        this.#retryAfter = fire.fireTimeMs - MINUTE_MS;
        this.#report(() => this.#options.onError?.(error as Error, fire));
        return result;
      }
    }
    // A clock that steps back does not move the mark back with it.
    this.#doneUntil = Math.max(this.#doneUntil ?? untilMs, untilMs);
    this.#retryAfter = null;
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
