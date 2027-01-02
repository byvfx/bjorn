// The dispatcher on NATS JetStream (spec 5.2, 5.4): a JsMsg as a BusMessage, VFX_DLQ as the
// dead-letter queue, and the pull-consumer loop that feeds VFX_EVENTS to the dispatcher.
import { createHash } from "node:crypto";
import type { ConsumerConfig, JetStreamClient, JetStreamManager, JsMsg } from "@nats-io/jetstream";
import { DECISION_TOPICS, EventEnvelope, type JsonObject } from "@vfx-harness/contracts";
import { TOOL_AGENT_PREFIX } from "./approvals.ts";
import type { BusMessage, DeadLetterQueue } from "./dispatcher.ts";

export function busMessage(message: JsMsg): BusMessage {
  return {
    subject: message.subject,
    data: message.data,
    deliveryCount: message.info.deliveryCount,
    ack: () => message.ack(),
    nak: (delayMs) => message.nak(delayMs),
    working: () => message.working(),
    term: (reason) => message.term(reason),
  };
}

/**
 * Dead letters go to `dlq.<the original subject>` on VFX_DLQ as the bytes that arrived, so a TD
 * reads the event as it was sent. Why it was dead-lettered is in the `dlq_routed` audit line
 * (5.7), not in the message: the spec gives a dead letter no shape of its own.
 */
export class JetStreamDeadLetters implements DeadLetterQueue {
  readonly #js: JetStreamClient;

  constructor(js: JetStreamClient) {
    this.#js = js;
  }

  async publish(message: { subject: string; data: Uint8Array }, _reason: string, _detail: JsonObject): Promise<void> {
    // The same message dead-lettered again (its term lost, then redelivered) is one dead letter.
    const msgID = `dlq:${createHash("sha256").update(message.subject).update("\n").update(message.data).digest("hex")}`;
    await this.#js.publish(`dlq.${message.subject}`, message.data, { msgID, expect: { streamName: "VFX_DLQ" } });
  }
}

/** What a consumer hands each message to: the `Dispatcher`, or `forShot`'s gate in front of it. */
export interface MessageHandler {
  handle(message: BusMessage): Promise<unknown>;
}

/**
 * One shot's orchestrator in front of its dispatcher (ADR-026). Every orchestrator's durable
 * consumer gets every event, since a subject names no shot: an event for another shot is acked
 * here without running or recording it, as its own orchestrator gets it too. So is a decision
 * for a tool (ADR-046): it holds no call in any session, and the tool reads it from the stream.
 * A message that is not an envelope goes on to the dispatcher, which dead-letters it (VFX_DLQ
 * keeps one copy).
 */
export function forShot(dispatcher: MessageHandler, target: { show: string; sequence: string; shot: string }): MessageHandler {
  return {
    handle: async (message) => {
      const parsed = (() => {
        try {
          return EventEnvelope.safeParse(JSON.parse(new TextDecoder().decode(message.data)));
        } catch {
          return null;
        }
      })();
      if (parsed?.success) {
        const { show, sequence, shot } = parsed.data.pipeline;
        if (show !== target.show || sequence !== target.sequence || shot !== target.shot) {
          message.ack();
          return "other_shot" as const;
        }
        const { topic, routing } = parsed.data;
        if (DECISION_TOPICS.some((decision) => decision === topic) && routing.target_agent?.startsWith(TOOL_AGENT_PREFIX)) {
          message.ack();
          return "tool_decision" as const;
        }
      }
      return dispatcher.handle(message);
    },
  };
}

/**
 * Whether a durable consumer has messages it has not handled: not delivered yet, or delivered and
 * not answered, one handed back for later among them. It throws where there is no such consumer.
 */
export async function hasUnhandled(jsm: JetStreamManager, stream: string, durable: string): Promise<boolean> {
  const { num_pending, num_ack_pending } = await jsm.consumers.info(stream, durable);
  return num_pending + num_ack_pending > 0;
}

export interface ConsumeOptions {
  js: JetStreamClient;
  jsm: JetStreamManager;
  dispatcher: MessageHandler;
  /** The durable consumer's name on the stream. */
  durable: string;
  /**
   * VFX_EVENTS by default; VFX_APPROVALS for the decisions that resume a held call (ADR-025),
   * with `filterSubjects` naming `workflow.approved` and `workflow.rejected`.
   */
  stream?: string;
  /** infra/nats/consumer-defaults.json: explicit acks, ack_wait, max_deliver (5.4). */
  consumerConfig: Partial<ConsumerConfig>;
  filterSubjects?: string[];
  /** Messages handled at once. Two for one session are not: the dispatcher naks the second. */
  maxConcurrent?: number;
  signal?: AbortSignal;
}

/**
 * Create (or update) the durable consumer and hand every message to the dispatcher until
 * `signal` aborts; resolves once the messages under way are handled.
 */
export async function consumeEvents(options: ConsumeOptions): Promise<void> {
  const { js, jsm, dispatcher, durable, signal } = options;
  const stream = options.stream ?? "VFX_EVENTS";
  const config: Partial<ConsumerConfig> = { ...options.consumerConfig, durable_name: durable };
  if (options.filterSubjects !== undefined) config.filter_subjects = options.filterSubjects;
  // `add` refuses a durable that exists with another config ("consumer already exists"), so a
  // change to consumer-defaults.json would stop the orchestrator starting: update that one.
  const existing = await jsm.consumers.info(stream, durable).catch(() => null);
  if (existing === null) {
    await jsm.consumers.add(stream, config);
  } else {
    const { durable_name: _name, ...changes } = config;
    await jsm.consumers.update(stream, durable, changes);
  }
  if (signal?.aborted) return;
  const consumer = await js.consumers.get(stream, durable);
  const maxConcurrent = options.maxConcurrent ?? 5;
  const messages = await consumer.consume({ max_messages: maxConcurrent });
  const stop = () => void messages.stop();
  signal?.addEventListener("abort", stop, { once: true });
  // An abort while the consumer was being fetched has fired already: it calls no listener.
  if (signal?.aborted) stop();
  const running = new Set<Promise<void>>();
  try {
    for await (const message of messages) {
      const handled = dispatcher
        .handle(busMessage(message))
        .then(() => undefined)
        .catch((error: Error) => {
          // The dispatcher answers every message itself; this is a bug, not a bus failure.
          process.emitWarning(`the dispatcher failed on ${message.subject}: ${error.message}`);
          message.nak(5_000);
        });
      running.add(handled);
      void handled.finally(() => running.delete(handled));
      if (running.size >= maxConcurrent) await Promise.race(running);
    }
  } finally {
    signal?.removeEventListener("abort", stop);
    await Promise.allSettled(running);
  }
}
