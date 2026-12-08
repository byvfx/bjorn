// `harness schedule list | add <recipe> --cron "<expr>" | run-now <schedule_id>` (spec 5.8,
// ADR-025): schedules.json read, a recipe added as an entry, and a schedule fired by hand.
import { readFileSync, renameSync, writeFileSync } from "node:fs";
import { dirname, relative, resolve, sep } from "node:path";
import type { DccKind, EventEnvelope, Recipe } from "@vfx-harness/contracts";
import {
  type Fire,
  MINUTE_MS,
  PIPELINE_PARAMETERS,
  type Schedule,
  ScheduleConfigError,
  type ScheduleEntry,
  compileSchedules,
  envelopeFor,
  firesBetween,
} from "@vfx-harness/cron-bridge";

const DAY_MS = 24 * 60 * MINUTE_MS;

/** The next fire of a schedule within `days` days after `now`, or null. */
export function nextFire(schedule: Schedule, now: Date, days = 8): number | null {
  for (let day = 0; day < days; day++) {
    const after = now.getTime() + day * DAY_MS;
    const fire = firesBetween([schedule], after, after + DAY_MS)[0];
    if (fire !== undefined) return fire.fireTimeMs;
  }
  return null;
}

/** One line per schedule for `schedule list`. */
export function scheduleLine(schedule: Schedule, now: Date): string {
  const next = nextFire(schedule, now);
  const targets = schedule.targets.map((target) => `${target.show}/${target.sequence}/${target.shot}`).join(", ");
  return [
    schedule.id,
    `"${schedule.cron}" ${schedule.timezone}`,
    schedule.overlap_policy,
    schedule.recipe === undefined ? schedule.topic : `recipe ${schedule.recipe.path}`,
    targets,
    `next ${next === null ? "none within 8 days" : new Date(next).toISOString()}`,
  ].join("  ");
}

export interface AddOptions {
  /** The recipe, and the path schedules.json will hold for it. */
  recipe: Recipe;
  recipePath: string;
  /** The DCC of its `target_agent`, for the session template. */
  dcc: DccKind;
  cron: string;
  timezone: string;
  overlap: "skip" | "queue";
  /** `show/sequence/shot`, one or more. */
  targets: readonly string[];
  /** Parameters other than show, sequence and shot, which each target gives. */
  parameters: Record<string, string>;
  id?: string;
  sessionTemplate?: string;
}

/**
 * A schedules.json entry that runs the recipe: its topic, agent and governance copied, a session
 * per agent and shot (the shipped entries' `pi_sess_<dcc>_{{shot}}`), and a key per schedule and
 * minute, so it never collides with another schedule's.
 */
export function entryFor(options: AddOptions, schedulesPath: string): ScheduleEntry {
  const pipeline = new Set<string>(PIPELINE_PARAMETERS);
  const given = Object.keys(options.parameters).filter((name) => pipeline.has(name));
  if (given.length > 0) throw new ScheduleConfigError(schedulesPath, [`${given.join(", ")} come from --target, not --param`]);
  if (options.targets.length === 0) throw new ScheduleConfigError(schedulesPath, ["give at least one --target show/sequence/shot"]);
  const targets = options.targets.map((text) => {
    const parts = text.split("/");
    if (parts.length !== 3 || parts.some((part) => part.length === 0)) {
      throw new ScheduleConfigError(schedulesPath, [`--target ${text}: write it as show/sequence/shot`]);
    }
    const [show, sequence, shot] = parts as [string, string, string];
    return { show, sequence, shot };
  });
  // Relative to the schedules file, with forward slashes, so the file reads the same on every OS.
  const path = relative(dirname(resolve(schedulesPath)), resolve(options.recipePath)).split(sep).join("/");
  return {
    id: options.id ?? options.recipe.name,
    cron: options.cron,
    timezone: options.timezone,
    overlap_policy: options.overlap,
    topic: options.recipe.topic,
    target_agent: options.recipe.target_agent,
    session_template: options.sessionTemplate ?? `pi_sess_${options.dcc}_{{shot}}`,
    idempotency_template: "{{shot}}:{{schedule_id}}:{{fire_iso_minute}}",
    auth_scope: [...options.recipe.governance.auth_scope],
    requires_approval: options.recipe.governance.requires_approval,
    targets,
    recipe: Object.keys(options.parameters).length === 0 ? { path } : { path, parameters: { ...options.parameters } },
  };
}

/**
 * Add the entry to schedules.json: the whole file, entry included, must load as the bridge loads
 * it before anything is written, and it is replaced in one rename.
 */
export function addSchedule(schedulesPath: string, entry: ScheduleEntry): Schedule[] {
  let document: { schedules: unknown[] };
  try {
    document = JSON.parse(readFileSync(schedulesPath, "utf8")) as { schedules: unknown[] };
  } catch (error) {
    // A file that is missing or not JSON: one line, as loadSchedules says it.
    throw new ScheduleConfigError(schedulesPath, [(error as Error).message]);
  }
  if (document === null || typeof document !== "object" || !Array.isArray(document.schedules)) throw new ScheduleConfigError(schedulesPath, ["schedules: not a list"]);
  document.schedules.push(entry);
  const schedules = compileSchedules(document, schedulesPath, dirname(resolve(schedulesPath)));
  const temporary = `${schedulesPath}.${process.pid}.tmp`;
  writeFileSync(temporary, `${JSON.stringify(document, null, 2)}\n`);
  renameSync(temporary, schedulesPath);
  return schedules;
}

/**
 * Fire a schedule now, for every target: the envelopes of the current minute, as the bridge
 * builds them. The same key as the bridge's own tick of this minute, if it has one, so the two
 * never both run.
 */
export function fireNow(schedule: Schedule, now: Date): EventEnvelope[] {
  const minute = Math.floor(now.getTime() / MINUTE_MS) * MINUTE_MS;
  return schedule.targets.map((target) => envelopeFor({ schedule, target, fireTimeMs: minute } satisfies Fire));
}
