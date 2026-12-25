// Multi-tier LLM routing (spec section 5.6, guardrail 5): the primary local model, escalation to
// the cloud model on the agent's `escalate_on` triggers, and the local_only lock that hard-blocks
// every cloud model for a flagged or local-only event and logs `cloud_escalation_blocked`.
import { type LlmRef, type RoutingPolicy, effectiveRoutingPolicy } from "@vfx-harness/contracts";
import type { NamedAgent } from "./agents.ts";
import type { AuditInput, AuditLog } from "./audit_log.ts";

/** Providers that run on the studio's own machines. Anything else is a cloud API. */
export const LOCAL_PROVIDERS: readonly string[] = ["ollama"];

export type Tier = "primary" | "local_fallback" | "escalation" | "local_vlm";

export interface Route {
  tier: Tier;
  llm: LlmRef;
  /** The trigger that asked for this route, when one did. */
  trigger?: string;
}

/** What a routing decision needs to know about the event, and what its audit line carries. */
export interface RouteContext {
  agent: NamedAgent;
  governance: RouteGovernance;
  trace_id?: string;
  session_id?: string;
  event_id?: string;
}

/** The two governance fields routing reads, with the shot record's flags (`withShotFlags`) and the session's (`withRestriction`) joined in. */
export interface RouteGovernance {
  routing_policy: RoutingPolicy;
  content_flags: readonly string[];
  /** Why the shot's record is no person's word on its flags, which made this `local_only`: for the audit line. */
  shot_record?: string;
  /** The earlier event of the session that keeps this one `local_only`: for the audit line. */
  session_restricted_by?: string;
}

/** What a `cloud_escalation_blocked` line says of the governance that blocked it. */
export const blockedBy = (governance: RouteGovernance) => ({
  content_flags: [...governance.content_flags],
  ...(governance.shot_record === undefined ? {} : { shot_record: governance.shot_record }),
  ...(governance.session_restricted_by === undefined ? {} : { session_restricted_by: governance.session_restricted_by }),
});

const isLocalOnly = (governance: RouteGovernance): boolean =>
  effectiveRoutingPolicy({ routing_policy: governance.routing_policy, content_flags: [...governance.content_flags] }) ===
  "local_only";

export class RoutingError extends Error {
  override name = "RoutingError";
}

export interface LlmRouterOptions {
  audit?: AuditLog;
  localProviders?: readonly string[];
}

export const llmName = (llm: LlmRef): string => `${llm.provider}/${llm.model}`;

export class LlmRouter {
  readonly #audit: AuditLog | undefined;
  readonly #local: ReadonlySet<string>;

  constructor(options: LlmRouterOptions = {}) {
    this.#audit = options.audit;
    this.#local = new Set(options.localProviders ?? LOCAL_PROVIDERS);
  }

  isLocal(llm: LlmRef): boolean {
    return this.#local.has(llm.provider);
  }

  /** The model an event's turn starts on: escalated when a trigger the agent escalates on is already known. */
  start(ctx: RouteContext, triggers: readonly string[] = []): Route {
    const trigger = triggers.find((token) => ctx.agent.escalate_on.includes(token));
    if (trigger !== undefined) return this.#settle(ctx, { tier: "escalation", llm: ctx.agent.escalation_llm, trigger });
    return this.#settle(ctx, { tier: "primary", llm: ctx.agent.primary_llm });
  }

  /** The route after `trigger` fired mid-turn; `undefined` when the agent does not escalate on it. */
  escalate(ctx: RouteContext, trigger: string): Route | undefined {
    if (!ctx.agent.escalate_on.includes(trigger)) return undefined;
    return this.#settle(ctx, { tier: "escalation", llm: ctx.agent.escalation_llm, trigger });
  }

  /**
   * The model for a visual check (slapcomp QC, artifact detection). On a flagged or local-only
   * event it is `local_vlm` and nothing else: no local vision model means no visual check.
   */
  vision(ctx: RouteContext): Route {
    const vlm = ctx.agent.local_vlm;
    if (vlm === undefined) throw new RoutingError(`${ctx.agent.name} has no local_vlm for a visual check`);
    if (isLocalOnly(ctx.governance) && !this.isLocal(vlm)) {
      this.#blocked(ctx, { tier: "local_vlm", llm: vlm }, null);
      throw new RoutingError(`${ctx.agent.name}'s local_vlm ${llmName(vlm)} is not a local model`);
    }
    return { tier: "local_vlm", llm: vlm };
  }

  #settle(ctx: RouteContext, wanted: Route): Route {
    if (!isLocalOnly(ctx.governance)) {
      if (wanted.tier === "escalation") {
        this.#write(ctx, {
          level: "info",
          kind: "llm_escalation",
          data: { agent: ctx.agent.name, trigger: wanted.trigger ?? null, model: llmName(wanted.llm) },
        });
      }
      return wanted;
    }
    // local_only: the escalation model is blocked whatever its provider, and so is any cloud model.
    if (wanted.tier !== "escalation" && this.isLocal(wanted.llm)) return wanted;
    const fallback: Route = { tier: "local_fallback", llm: ctx.agent.local_fallback_llm };
    if (wanted.trigger !== undefined) fallback.trigger = wanted.trigger;
    const usable = this.isLocal(fallback.llm);
    this.#blocked(ctx, wanted, usable ? fallback : null);
    if (!usable) {
      throw new RoutingError(
        `${ctx.agent.name}: local_only, and local_fallback_llm ${llmName(fallback.llm)} is not a local model`,
      );
    }
    return fallback;
  }

  #blocked(ctx: RouteContext, wanted: Route, routedTo: Route | null): void {
    this.#write(ctx, {
      level: "warn",
      kind: "cloud_escalation_blocked",
      data: {
        agent: ctx.agent.name,
        tier: wanted.tier,
        trigger: wanted.trigger ?? null,
        requested: llmName(wanted.llm),
        routed_to: routedTo === null ? null : llmName(routedTo.llm),
        ...blockedBy(ctx.governance),
      },
    });
  }

  #write(ctx: RouteContext, entry: Pick<AuditInput, "level" | "kind" | "data">): void {
    const line: AuditInput = { ...entry, dcc: ctx.agent.dcc };
    if (ctx.trace_id !== undefined) line.trace_id = ctx.trace_id;
    if (ctx.session_id !== undefined) line.session_id = ctx.session_id;
    if (ctx.event_id !== undefined) line.event_id = ctx.event_id;
    try {
      this.#audit?.write(line);
    } catch (error) {
      process.emitWarning(`could not write the ${entry.kind} audit line: ${(error as Error).message}`);
    }
  }
}

/**
 * Turns the sidecar errors of one event into the `escalate_on` tokens of spec section 5.6. A
 * token fires once per event, when its condition is first met.
 */
export class TriggerCounter {
  readonly #counts = new Map<number, number>();
  readonly #fired = new Set<string>();

  /** Record one error answer (`code`, `data.detail`) and return the tokens it fires. */
  record(code: number, detail?: string): string[] {
    const count = (this.#counts.get(code) ?? 0) + 1;
    this.#counts.set(code, count);
    const tokens: string[] = [];
    if (code === -32001 && count >= 2) tokens.push("dcc_scene_error_twice");
    if (code === -32002 && count >= 2) tokens.push("validation_retry_exceeded");
    if (code === -32007) tokens.push("vram_oom");
    if (code === -32008) tokens.push("dependency_missing");
    if (detail === "MISSING_AOV") tokens.push("missing_aov_a2a");
    const fresh = tokens.filter((token) => !this.#fired.has(token));
    for (const token of fresh) this.#fired.add(token);
    return fresh;
  }
}
