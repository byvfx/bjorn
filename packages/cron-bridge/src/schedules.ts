// schedules.json (spec 5.1): the model and the loader. Section 5.9 gives it no contract of its
// own, since only the bridge reads it; the zod model here is its only definition.
import { readFileSync } from "node:fs";
import { dirname, resolve } from "node:path";
import { ContentFlags, type Recipe, RoutingPolicy, Subject } from "@vfx-harness/contracts";
import { z } from "zod";
import { CronExpression, CronSyntaxError, type WallClock, checkTimeZone, wallClock } from "./cron.ts";
import { PIPELINE_PARAMETERS, type ParameterValues, RecipeError, loadRecipe, resolveParameters } from "./recipes.ts";

const Token = z.string().regex(/^[a-z0-9_]+$/);
const NonEmpty = z.string().min(1);
/** What the orchestrator accepts as a session id: it names the session's files (PiHost). */
export const SESSION_ID = /^[A-Za-z0-9_.-]+$/;

export const OverlapPolicy = z.enum(["skip", "queue"]);
export type OverlapPolicy = z.infer<typeof OverlapPolicy>;

/** One shot a schedule runs for; the two governance keys override the defaults for it (5.1). */
export const ScheduleTarget = z.strictObject({
  show: NonEmpty,
  sequence: NonEmpty,
  shot: NonEmpty,
  routing_policy: RoutingPolicy.optional(),
  content_flags: ContentFlags.optional(),
});
export type ScheduleTarget = z.infer<typeof ScheduleTarget>;

const SafeInt = z.number().int().min(-Number.MAX_SAFE_INTEGER).max(Number.MAX_SAFE_INTEGER);

/**
 * The recipe a schedule runs (ADR-025): its path, relative to schedules.json, and the values of
 * its parameters other than show, sequence and shot, which each target gives. Each tick then
 * carries what `harness run` would: the recipe's name, its filled instructions, its parameters
 * and its validation rules.
 */
export const ScheduleRecipe = z.strictObject({
  path: NonEmpty,
  parameters: z.record(Token, z.union([NonEmpty, z.tuple([SafeInt, SafeInt])])).optional(),
});
export type ScheduleRecipe = z.infer<typeof ScheduleRecipe>;

export const ScheduleEntry = z.strictObject({
  id: Token,
  cron: NonEmpty,
  timezone: NonEmpty,
  overlap_policy: OverlapPolicy,
  topic: Subject.refine((topic) => topic.startsWith("schedule."), "a schedule's topic starts with schedule."),
  target_agent: Token,
  session_template: NonEmpty,
  idempotency_template: NonEmpty,
  auth_scope: z.array(NonEmpty),
  requires_approval: z.boolean(),
  targets: z.array(ScheduleTarget).min(1),
  recipe: ScheduleRecipe.optional(),
});
export type ScheduleEntry = z.infer<typeof ScheduleEntry>;

export const SchedulesFile = z.strictObject({ schedules: z.array(ScheduleEntry) });
export type SchedulesFile = z.infer<typeof SchedulesFile>;

/** A schedule with its cron expression compiled, and its recipe read when it names one. */
export interface Schedule extends ScheduleEntry {
  readonly expression: CronExpression;
  readonly definition?: Recipe;
}

/**
 * The recipe's parameter values for one target: the schedule's own, and show, sequence and
 * shot from the target for those the recipe declares.
 */
export function recipeValues(schedule: ScheduleEntry, definition: Recipe, target: ScheduleTarget): ParameterValues {
  const given: Record<string, unknown> = { ...schedule.recipe?.parameters };
  for (const name of PIPELINE_PARAMETERS) {
    if (Object.hasOwn(definition.parameters, name)) given[name] = target[name];
  }
  return resolveParameters(definition, given);
}

const sameSet = (a: readonly string[], b: readonly string[]) =>
  new Set(a).size === new Set(b).size && a.every((item) => b.includes(item));

/** Read the entry's recipe, and what in the entry disagrees with it. */
function readRecipe(entry: ScheduleEntry, at: string, baseDir: string): { definition?: Recipe; problems: string[] } {
  if (entry.recipe === undefined) return { problems: [] };
  let definition: Recipe;
  try {
    definition = loadRecipe(resolve(baseDir, entry.recipe.path));
  } catch (error) {
    if (!(error instanceof RecipeError)) throw error;
    return { problems: [`${at}.recipe: ${error.message}`] };
  }
  const problems: string[] = [];
  // The entry says what the dispatcher and the gate read; the recipe must say the same.
  if (entry.topic !== definition.topic) problems.push(`${at}.topic: the recipe's topic is ${definition.topic}`);
  if (entry.target_agent !== definition.target_agent) {
    problems.push(`${at}.target_agent: the recipe's agent is ${definition.target_agent}`);
  }
  if (entry.requires_approval !== definition.governance.requires_approval) {
    problems.push(`${at}.requires_approval: the recipe says ${definition.governance.requires_approval}`);
  }
  if (!sameSet(entry.auth_scope, definition.governance.auth_scope)) {
    problems.push(`${at}.auth_scope: the recipe's is ${JSON.stringify(definition.governance.auth_scope)}`);
  }
  const pipeline = Object.keys(entry.recipe.parameters ?? {}).filter((name) => (PIPELINE_PARAMETERS as readonly string[]).includes(name));
  if (pipeline.length > 0) problems.push(`${at}.recipe.parameters: ${pipeline.join(", ")} come from each target`);
  if (problems.length === 0) {
    for (const target of entry.targets) {
      try {
        recipeValues(entry, definition, target);
      } catch (error) {
        if (!(error instanceof RecipeError)) throw error;
        problems.push(`${at}.recipe for ${target.show}/${target.sequence}/${target.shot}: ${error.message}`);
      }
    }
  }
  return { definition, problems };
}

export class ScheduleConfigError extends Error {
  override name = "ScheduleConfigError";
  readonly problems: readonly string[];

  constructor(source: string, problems: readonly string[]) {
    super(`${source}: ${problems.join("; ")}`);
    this.problems = problems;
  }
}

// --- templates ---

/**
 * The fire time, bucketed, as wall-clock time in the schedule's timezone: what a studio means
 * by "the 01:00 run of 7 December". On the autumn change a local hour happens twice, and both
 * render the same bucket, so the second is a duplicate: a daily 01:30 job runs once, and an
 * hourly job keyed by `fire_iso_hour` runs 24 times in that 25-hour day. Key by `fire_iso_minute` with a
 * schedule in UTC for a job that must run every hour regardless.
 */
const FIRE_VARIABLES = ["fire_iso_day", "fire_iso_hour", "fire_iso_minute"] as const;
const TARGET_VARIABLES = ["show", "sequence", "shot", "schedule_id"] as const;
const PLACEHOLDER = /\{\{([^{}]*)\}\}/g;

export type TemplateValues = Record<(typeof FIRE_VARIABLES)[number] | (typeof TARGET_VARIABLES)[number], string>;

function placeholders(template: string): string[] {
  return [...template.matchAll(PLACEHOLDER)].map((match) => match[1] ?? "");
}

/** What is wrong with a template: unknown names, stray braces, a missing or forbidden fire bucket. */
function templateProblems(template: string, field: string, fire: "required" | "forbidden"): string[] {
  const problems: string[] = [];
  const names = placeholders(template);
  const known: readonly string[] = [...FIRE_VARIABLES, ...TARGET_VARIABLES];
  for (const name of names) {
    if (!known.includes(name)) problems.push(`${field} uses {{${name}}}, which is not one of ${known.join(", ")}`);
  }
  if (/[{}]/.test(template.replace(PLACEHOLDER, ""))) problems.push(`${field} has a brace outside a {{placeholder}}`);
  const usesFire = names.some((name) => (FIRE_VARIABLES as readonly string[]).includes(name));
  if (fire === "required" && !usesFire) {
    // Without one every tick has the same key, and processed_keys would drop all but the first.
    problems.push(`${field} must use a fire bucket (${FIRE_VARIABLES.join(", ")})`);
  }
  if (fire === "forbidden" && usesFire) {
    // A session is the shot's one owner (section 1): a new id per tick would be a new session.
    problems.push(`${field} must not use a fire bucket`);
  }
  return problems;
}

export function renderTemplate(template: string, values: TemplateValues): string {
  return template.replace(PLACEHOLDER, (_, name: keyof TemplateValues) => values[name]);
}

const pad = (value: number) => String(value).padStart(2, "0");

/** `local` overrides the fire time's own wall-clock time (a run caught up after a spring jump). */
export function templateValues(
  schedule: ScheduleEntry,
  target: ScheduleTarget,
  fireTimeMs: number,
  local?: WallClock,
): TemplateValues {
  const time = local ?? wallClock(fireTimeMs, schedule.timezone);
  const day = `${time.year}-${pad(time.month)}-${pad(time.day)}`;
  return {
    show: target.show,
    sequence: target.sequence,
    shot: target.shot,
    schedule_id: schedule.id,
    fire_iso_day: day,
    fire_iso_hour: `${day}T${pad(time.hour)}`,
    fire_iso_minute: `${day}T${pad(time.hour)}:${pad(time.minute)}`,
  };
}

// --- loading ---

/**
 * Validate a parsed schedules.json; `source` names it in errors, and a recipe path is read
 * relative to `baseDir` (the file's folder; the working directory when not given).
 */
export function compileSchedules(document: unknown, source = "schedules.json", baseDir = process.cwd()): Schedule[] {
  const parsed = SchedulesFile.safeParse(document);
  if (!parsed.success) {
    throw new ScheduleConfigError(
      source,
      parsed.error.issues.map((issue) => `${issue.path.join(".") || "(top)"}: ${issue.message}`),
    );
  }
  const problems: string[] = [];
  const schedules: Schedule[] = [];
  const ids = new Set<string>();
  for (const [index, entry] of parsed.data.schedules.entries()) {
    const at = `schedules.${index} (${entry.id})`;
    if (ids.has(entry.id)) problems.push(`${at}: the id is used twice`);
    ids.add(entry.id);
    let expression: CronExpression | null = null;
    try {
      expression = new CronExpression(entry.cron);
    } catch (error) {
      if (!(error instanceof CronSyntaxError)) throw error;
      problems.push(`${at}.cron: ${error.message}`);
    }
    try {
      checkTimeZone(entry.timezone);
    } catch {
      problems.push(`${at}.timezone: "${entry.timezone}" is not an IANA timezone`);
    }
    problems.push(...templateProblems(entry.idempotency_template, `${at}.idempotency_template`, "required"));
    if (expression !== null) {
      // One schedule's own fires must not share a key either: the finest bucket the key uses
      // must hold one fire at most (the autumn repeat of a local hour aside, on purpose).
      const names = placeholders(entry.idempotency_template);
      const fires = names.includes("fire_iso_minute")
        ? 1
        : names.includes("fire_iso_hour")
          ? expression.timesPerHour
          : names.includes("fire_iso_day")
            ? expression.timesPerDay
            : 1;
      if (fires > 1) {
        const bucket = names.includes("fire_iso_hour") ? "fire_iso_hour" : "fire_iso_day";
        problems.push(
          `${at}.idempotency_template keys by {{${bucket}}}, but "${entry.cron}" fires up to ${fires} times in one; ` +
            "every run after the first would be dropped as a duplicate: use a finer bucket",
        );
      }
    }
    problems.push(...templateProblems(entry.session_template, `${at}.session_template`, "forbidden"));
    const recipe = readRecipe(entry, at, baseDir);
    problems.push(...recipe.problems);
    if (expression !== null) {
      schedules.push(recipe.definition === undefined ? { ...entry, expression } : { ...entry, expression, definition: recipe.definition });
    }
  }
  if (problems.length === 0) {
    // Two targets whose keys can be equal would make one of them a duplicate. The fire buckets
    // are compared as names, not as the values of one instant: two schedules in different
    // timezones share a day at most instants even when a sample instant falls between their days.
    // This is stricter than it has to be: two schedules whose crons never land in one bucket
    // (06:00 and 18:00, keyed by minute) are refused too. Proving they never do would take a
    // year of minutes per schedule; giving each its own key text ({{schedule_id}}) is one word.
    const symbolic = { fire_iso_day: "<day>", fire_iso_hour: "<day>T<hour>", fire_iso_minute: "<day>T<hour>:<minute>" };
    const owners = new Map<string, string>();
    // A session is one agent's work on one shot (section 1): schedules may share it, shots and
    // agents may not, or one shot's run would land in another's session.
    const sessions = new Map<string, { shot: string; schedule: string }>();
    for (const schedule of schedules) {
      for (const target of schedule.targets) {
        const session = renderTemplate(schedule.session_template, templateValues(schedule, target, 0));
        const shot = `${schedule.target_agent} on ${target.show}/${target.sequence}/${target.shot}`;
        if (!SESSION_ID.test(session)) {
          // The orchestrator stores a session under its id and fails every turn of one that cannot
          // name a file, so the schedule would only ever dead-letter.
          problems.push(`${schedule.id} (${shot}) renders the session id "${session}": use only letters, digits, _ . -`);
        }
        const holder = sessions.get(session);
        if (holder === undefined) {
          sessions.set(session, { shot, schedule: schedule.id });
        } else if (holder.shot !== shot) {
          problems.push(
            `${schedule.id} (${shot}) and ${holder.schedule} (${holder.shot}) render the same session id "${session}"; ` +
              "a session belongs to one agent and one shot",
          );
        }
        const values = { ...templateValues(schedule, target, 0), ...symbolic };
        const key = renderTemplate(schedule.idempotency_template, values);
        const owner = `${schedule.id} for ${target.show}/${target.sequence}/${target.shot}`;
        const other = owners.get(key);
        if (other !== undefined) {
          problems.push(
            `${owner} and ${other} render the same idempotency key "${key}"` +
              (other.startsWith(`${schedule.id} for `) ? "" : "; put {{schedule_id}} in one of their idempotency templates"),
          );
        }
        owners.set(key, owner);
      }
    }
  }
  if (problems.length > 0) throw new ScheduleConfigError(source, problems);
  return schedules;
}

export function loadSchedules(path: string): Schedule[] {
  let document: unknown;
  try {
    document = JSON.parse(readFileSync(path, "utf8"));
  } catch (error) {
    throw new ScheduleConfigError(path, [(error as Error).message]);
  }
  return compileSchedules(document, path, dirname(resolve(path)));
}
