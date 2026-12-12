// `harness run --recipe <path> [--param key=value ...] [--workfile <uri>]` (spec 5.8, ADR-025):
// a recipe and its parameters compiled into one EventEnvelope v1 for VFX_EVENTS.
import { randomBytes } from "node:crypto";
import { type DccKind, EventEnvelope } from "@vfx-harness/contracts";
import {
  ENVELOPE_DEFAULTS,
  PIPELINE_PARAMETERS,
  type ParameterValues,
  RecipeError,
  SESSION_ID,
  recipePayload,
} from "@vfx-harness/cron-bridge";
import type { Recipe } from "@vfx-harness/contracts";
import { CLI_AGENT } from "@vfx-harness/orchestrator";

export interface RunOptions {
  /** The DCC of the recipe's `target_agent` (agents.json): it names the session and the key. */
  dcc: DccKind;
  /** `governance.initiator` is `cli:<user>` (5.9), or `<via>:<user>` for a run sent through something else (ADR-040). */
  user: string;
  via?: string;
  now: Date;
  /**
   * Default `pi_sess_<dcc>_<show>_<sequence>_<shot>`, the session `schedule add`'s template gives
   * the same shot: sh010 of two shows are two sessions.
   */
  session?: string;
  /** 26 hex digits naming this run; random by default. */
  runId?: string;
  /**
   * `pipeline.workfile`: the file the session works in from this run on, in place of the
   * agent's own (ADR-033). A logical URI or a host path.
   */
  workfile?: string;
}

/** What `PiDccAppState.pipeline_target.workfile` holds while no event has named one. */
const NO_WORKFILE = "unset";

/** `key=value` pairs from the command line; a name given twice is refused. */
export function parseParams(pairs: readonly string[]): Record<string, string> {
  const params: Record<string, string> = {};
  for (const pair of pairs) {
    const at = pair.indexOf("=");
    if (at <= 0) throw new RecipeError(`--param ${pair}: write it as name=value`);
    const name = pair.slice(0, at);
    if (Object.hasOwn(params, name)) throw new RecipeError(`--param ${name} is given twice`);
    params[name] = pair.slice(at + 1);
  }
  return params;
}

const compact = (date: Date) => date.toISOString().replace(/\.[0-9]{3}Z$/, "Z").replace(/[-:]/g, "");

/**
 * The run as an envelope. A run is its own event: the event id and idempotency key carry the
 * run id (`{shot}:{recipe}:{dcc}:{run id}:run`, guardrail 2's order), so running the recipe
 * again runs it again, while a retried publish of this envelope is dropped by the bus.
 */
export function recipeEnvelope(recipe: Recipe, values: ParameterValues, options: RunOptions): EventEnvelope {
  const missing = PIPELINE_PARAMETERS.filter((name) => typeof values[name] !== "string");
  if (missing.length > 0) {
    throw new RecipeError(`${recipe.name}: a run needs ${missing.join(", ")}; declare them as parameters and give them with --param`);
  }
  const [show, sequence, shot] = PIPELINE_PARAMETERS.map((name) => values[name] as string) as [string, string, string];
  const runId = options.runId ?? randomBytes(13).toString("hex");
  const timestamp = options.now.toISOString().replace(/\.[0-9]{3}Z$/, "Z");
  const session = options.session ?? `pi_sess_${options.dcc}_${show}_${sequence}_${shot}`;
  if (!SESSION_ID.test(session)) {
    // The envelope takes any string, but the orchestrator fails every turn of a session whose id
    // cannot name its files: refused here, where it can still be said in one line.
    throw new RecipeError(`${recipe.name}: the session id "${session}" may hold only letters, digits, _ . - (give --session, or other show, sequence and shot names)`);
  }
  if (options.workfile === NO_WORKFILE) {
    // The session's state says "unset" for no workfile: the host would read this one as none
    // and open the agent's own, without a word.
    throw new RecipeError(`${recipe.name}: "${NO_WORKFILE}" is the harness's word for a session without a workfile, not a file it can open (give --workfile a path)`);
  }
  const parsed = EventEnvelope.safeParse({
    spec_version: "1.0",
    event_id: `evt_${runId}`,
    topic: recipe.topic,
    timestamp,
    routing: { source_agent: CLI_AGENT, target_agent: recipe.target_agent, mode: "pubsub" },
    trace: {
      trace_id: `trc_${recipe.name}_${show}_${sequence}_${shot}_${compact(options.now)}_${runId.slice(0, 6)}`,
      hop_count: 0,
      max_hops: ENVELOPE_DEFAULTS.maxHops,
    },
    durability: {
      idempotency_key: `${shot}:${recipe.name}:${options.dcc}:${runId}:run`,
      session_id: session,
      attempt: 1,
      max_attempts: ENVELOPE_DEFAULTS.maxAttempts,
      backoff_ms: ENVELOPE_DEFAULTS.backoffMs,
      ttl_sec: ENVELOPE_DEFAULTS.ttlSec,
    },
    pipeline: { show, sequence, shot, ...(options.workfile === undefined ? {} : { workfile: options.workfile }) },
    governance: { initiator: `${options.via ?? "cli"}:${options.user}`, ...recipe.governance },
    payload: recipePayload(recipe, values),
  });
  if (!parsed.success) {
    // A value the envelope refuses (a topic, an agent name): say which.
    const where = parsed.error.issues.map((issue) => `${issue.path.join(".")}: ${issue.message}`);
    throw new RecipeError(`${recipe.name}: the run's envelope is not valid: ${where.join("; ")}`);
  }
  return parsed.data;
}
