// The handoff between agents (spec section 6.9, ADR-029): what `agents.json` says to publish
// when one of an agent's events completes with an exported file. Each handoff names a recipe; it
// is read and checked when the orchestrator starts, and compiled into the next agent's event as
// `harness run` compiles a recipe, with the finished event's shot and the exported file.
import { createHash } from "node:crypto";
import { resolve } from "node:path";
import { type DccKind, EventEnvelope, type Recipe } from "@vfx-harness/contracts";
import {
  ENVELOPE_DEFAULTS,
  type ParameterValue,
  RecipeError,
  SESSION_ID,
  loadRecipe,
  recipePayload,
  resolveParameters,
} from "@vfx-harness/cron-bridge";
import type { JetStreamClient } from "@nats-io/jetstream";
import type { Agents } from "./agents.ts";
import { utcTimestamp } from "./audit_log.ts";

export class HandoffError extends Error {
  override name = "HandoffError";
}

/** One handoff of an agent, its recipe read. */
export interface AgentHandoff {
  recipe: Recipe;
  /** The entry's own parameter values, as written. */
  parameters: Readonly<Record<string, ParameterValue>>;
  /** The recipe's `target_agent`, and the DCC it drives. */
  target: { name: string; dcc: DccKind };
}

/** What a handoff takes from the event that finished. */
export interface FinishedEvent {
  /** The agent whose event it was, and the session it ran in. */
  agent: string;
  session_id: string;
  event_id: string;
  idempotency_key: string;
  trace_id: string;
  hop_count: number;
  max_hops: number;
  show: string;
  sequence: string;
  shot: string;
  initiator: string;
  routing_policy: "local_only" | "allow_cloud_escalation";
  content_flags: readonly string[];
  /** The exported file: a logical URI where path_map.json has its root. */
  artifact_uri: string;
}

/** Where the host's handoffs go. */
export interface EventPublisher {
  publish(envelope: EventEnvelope): Promise<void>;
}

/** Publish to VFX_EVENTS with the idempotency key as `Nats-Msg-Id`, and nowhere else. */
export function jetStreamEvents(js: JetStreamClient, streamName = "VFX_EVENTS"): EventPublisher {
  return {
    async publish(envelope) {
      await js.publish(envelope.topic, new TextEncoder().encode(JSON.stringify(envelope)), {
        msgID: envelope.durability.idempotency_key,
        expect: { streamName },
      });
    },
  };
}

/** What stands in for the finished event's values when a recipe is checked at start. */
const SAMPLE = { show: "show", sequence: "sequence", shot: "shot", artifact_uri: "artifact" } as const;

/** The handoffs of every agent in an agents.json, read and checked. */
export class Handoffs {
  readonly #byAgent: Map<string, AgentHandoff[]>;

  private constructor(byAgent: Map<string, AgentHandoff[]>) {
    this.#byAgent = byAgent;
  }

  /**
   * Read each handoff's recipe (`path` is relative to `baseDir`, the folder agents.json is in)
   * and check what would otherwise fail when the first event completes: that the file is a
   * recipe, that its agent is in agents.json, that it takes the exported file and the shot, and
   * that the entry's parameters are the recipe's. Every problem is reported, not only the first.
   */
  static load(agents: Agents, baseDir: string): Handoffs {
    const byAgent = new Map<string, AgentHandoff[]>();
    const problems: string[] = [];
    for (const agent of agents.all()) {
      const loaded: AgentHandoff[] = [];
      (agent.handoffs ?? []).forEach((entry, index) => {
        const at = `agents.${agent.name}.handoffs.${index}`;
        let recipe: Recipe;
        try {
          recipe = loadRecipe(resolve(baseDir, entry.recipe.path));
        } catch (error) {
          if (!(error instanceof RecipeError)) throw error;
          problems.push(`${at}.recipe: ${error.message}`);
          return;
        }
        const target = agents.get(recipe.target_agent);
        if (target === undefined) {
          problems.push(`${at}.recipe: the recipe's agent ${recipe.target_agent} is not in agents.json`);
          return;
        }
        // The key of a handoff's event is built from the recipe's name: two of one name would
        // publish one event, the second dropped as a duplicate of the first.
        if (loaded.some((other) => other.recipe.name === recipe.name)) {
          problems.push(`${at}.recipe: ${agent.name} already hands off with the recipe ${recipe.name}`);
          return;
        }
        const parameters = entry.recipe.parameters ?? {};
        if (recipe.parameters.artifact_uri?.type !== "string") {
          problems.push(`${at}.recipe: ${recipe.name} has no string parameter artifact_uri, which a handoff gives the exported file`);
          return;
        }
        try {
          resolveParameters(recipe, { ...parameters, ...SAMPLE });
        } catch (error) {
          if (!(error instanceof RecipeError)) throw error;
          problems.push(`${at}.recipe: ${error.message}`);
          return;
        }
        loaded.push({ recipe, parameters, target: { name: target.name, dcc: target.dcc } });
      });
      if (loaded.length > 0) byAgent.set(agent.name, loaded);
    }
    if (problems.length > 0) throw new HandoffError(`agents.json: ${problems.join("; ")}`);
    return new Handoffs(byAgent);
  }

  of(agent: string): readonly AgentHandoff[] {
    return this.#byAgent.get(agent) ?? [];
  }

  /** Every handoff, with the agent it is set for. */
  all(): { agent: string; handoff: AgentHandoff }[] {
    return [...this.#byAgent].flatMap(([agent, handoffs]) => handoffs.map((handoff) => ({ agent, handoff })));
  }
}

const digest = (...parts: string[]) => createHash("sha256").update(parts.join("\n")).digest("hex");

/**
 * The event a handoff publishes for a finished one (6.9). Its idempotency key names the finished
 * event (its session and key, hashed), not the file. So the same finished event gives the same
 * key and `event_id`, and a second publish is the first one again; a later event that exports a
 * file of the same name hands it on anew; and `sh010` of two sequences never share a key, which
 * the bus would drop as a duplicate.
 */
export function handoffEnvelope(handoff: AgentHandoff, finished: FinishedEvent, now: Date): EventEnvelope {
  const { recipe, target } = handoff;
  const fail = (reason: string) => new HandoffError(`the handoff ${recipe.name} of ${finished.event_id}: ${reason}`);
  const session = `pi_sess_${target.dcc}_${finished.show}_${finished.sequence}_${finished.shot}`; // as `shotSessionId`
  if (!SESSION_ID.test(session)) throw fail(`the session id "${session}" may hold only letters, digits, _ . -`);
  let values: ReturnType<typeof resolveParameters>;
  try {
    // The event's four last: an entry cannot set them (the contract refuses it).
    values = resolveParameters(recipe, {
      ...handoff.parameters,
      show: finished.show,
      sequence: finished.sequence,
      shot: finished.shot,
      artifact_uri: finished.artifact_uri,
    });
  } catch (error) {
    if (!(error instanceof RecipeError)) throw error;
    throw fail(error.message);
  }
  const of = digest(finished.session_id, finished.idempotency_key).slice(0, 16);
  const key = `${finished.shot}:${recipe.name}:${target.dcc}:${of}:handoff`;
  const id = digest(finished.event_id, key).slice(0, 26);
  const parsed = EventEnvelope.safeParse({
    spec_version: "1.0",
    event_id: `evt_${id}`,
    topic: recipe.topic,
    timestamp: utcTimestamp(now),
    routing: { source_agent: finished.agent, target_agent: target.name, mode: "pubsub" },
    trace: {
      trace_id: finished.trace_id,
      parent_event_id: finished.event_id,
      hop_count: finished.hop_count + 1,
      max_hops: finished.max_hops,
    },
    durability: {
      idempotency_key: key,
      session_id: session,
      attempt: 1,
      max_attempts: ENVELOPE_DEFAULTS.maxAttempts,
      backoff_ms: ENVELOPE_DEFAULTS.backoffMs,
      ttl_sec: ENVELOPE_DEFAULTS.ttlSec,
    },
    pipeline: { show: finished.show, sequence: finished.sequence, shot: finished.shot },
    governance: {
      // Whoever started the chain stays its initiator (user, 2026-12-09).
      initiator: finished.initiator,
      // The recipe's: a handoff is the TD's rule, not a task one agent delegates to another.
      auth_scope: [...recipe.governance.auth_scope],
      requires_approval: recipe.governance.requires_approval,
      // Never looser than the finished event's: a restricted shot stays restricted across agents.
      routing_policy:
        finished.routing_policy === "local_only" || recipe.governance.routing_policy === "local_only"
          ? "local_only"
          : "allow_cloud_escalation",
      content_flags: [...new Set([...finished.content_flags, ...recipe.governance.content_flags])],
    },
    payload: recipePayload(recipe, values),
  });
  if (!parsed.success) {
    const where = parsed.error.issues.map((issue) => `${issue.path.join(".")}: ${issue.message}`);
    throw fail(`its envelope is not valid: ${where.join("; ")}`);
  }
  return parsed.data;
}
