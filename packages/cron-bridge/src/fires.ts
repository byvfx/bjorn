// Which ticks fall in a window, and the EventEnvelope v1 each one becomes. Everything here is a
// function of the schedule and the scheduled fire time, never of the clock (spec 5.1, 5.3): the
// same tick evaluated twice, before and after a restart, is the same envelope byte for byte.
import { createHash } from "node:crypto";
import { EventEnvelope, type RoutingPolicy } from "@vfx-harness/contracts";
import { type WallClock, wallClock as wallClockOf } from "./cron.ts";
import { recipePayload } from "./recipes.ts";
import { type OverlapPolicy, type Schedule, type ScheduleTarget, recipeValues, renderTemplate, templateValues } from "./schedules.ts";

export const MINUTE_MS = 60_000;
/** A window longer than this is a mistake (a clock far off, a bad argument), not a lookback. */
const MAX_WINDOW_MS = 24 * 60 * MINUTE_MS;

export interface Fire {
  readonly schedule: Schedule;
  readonly target: ScheduleTarget;
  /** The scheduled minute, in ms since the epoch. */
  readonly fireTimeMs: number;
  /**
   * For a run caught up after a spring jump, the local time it was set for (which never
   * happened): its fire buckets come from that time, not from the minute it runs in.
   */
  readonly skippedLocal?: WallClock;
}

/** Every tick whose minute is after `afterMs` and at or before `untilMs`, oldest first. */
export function firesBetween(schedules: readonly Schedule[], afterMs: number, untilMs: number): Fire[] {
  if (untilMs - afterMs > MAX_WINDOW_MS) throw new RangeError(`a window of ${untilMs - afterMs} ms is longer than a day`);
  const fires: Fire[] = [];
  for (let minute = Math.floor(afterMs / MINUTE_MS) * MINUTE_MS + MINUTE_MS; minute <= untilMs; minute += MINUTE_MS) {
    for (const schedule of schedules) {
      const fire = firesAt(schedule, minute);
      if (fire === null) continue;
      for (const target of schedule.targets) {
        fires.push(fire === "now" ? { schedule, target, fireTimeMs: minute } : { schedule, target, fireTimeMs: minute, skippedLocal: fire });
      }
    }
  }
  return fires;
}

/** The wall-clock time as a count of minutes, to measure the step from one minute to the next. */
function localMinutes(time: WallClock): number {
  return Date.UTC(time.year, time.month - 1, time.day, time.hour, time.minute) / MINUTE_MS;
}

/**
 * Whether a schedule fires at this minute: `"now"` when its own wall-clock time matches; the
 * skipped local time when this is the first minute after a forward jump (spring daylight saving)
 * and a time the jump skipped matches; otherwise null. As in vixie cron, only a job set for a
 * time of day (no `*` in the minute or hour) is caught up, once, right after the gap; one with
 * a wildcard there just runs at its next time. The caught-up run keys by the time it was set
 * for, so an hourly-keyed `30 2,3 * * *` still runs twice. When the first minute after the
 * gap is one of the job's own times (`0 2,3 * * *`), it runs once, as that time: a second
 * envelope in the same minute would need another event_id and trace_id scheme for a case this
 * rare.
 */
function firesAt(schedule: Schedule, minuteMs: number): "now" | WallClock | null {
  const now = wallClockOf(minuteMs, schedule.timezone);
  if (schedule.expression.matches(now)) return "now";
  if (!schedule.expression.fixedTime) return null;
  const to = localMinutes(now);
  const from = localMinutes(wallClockOf(minuteMs - MINUTE_MS, schedule.timezone));
  for (let skipped = from + 1; skipped < to; skipped += 1) {
    const time = new Date(skipped * MINUTE_MS);
    const local: WallClock = {
      year: time.getUTCFullYear(),
      month: time.getUTCMonth() + 1,
      day: time.getUTCDate(),
      hour: time.getUTCHours(),
      minute: time.getUTCMinutes(),
      weekday: time.getUTCDay(),
    };
    if (schedule.expression.matches(local)) return local;
  }
  return null;
}

/** What schedules.json does not say about an envelope; section 3's example values. */
export interface EnvelopeDefaults {
  sourceAgent: string;
  maxHops: number;
  maxAttempts: number;
  backoffMs: number;
  ttlSec: number;
  /** For a target that names none; 5.1 lets a target say `local_only`. */
  routingPolicy: RoutingPolicy;
}

export const ENVELOPE_DEFAULTS: EnvelopeDefaults = {
  sourceAgent: "cron_bridge",
  maxHops: 5,
  maxAttempts: 3,
  backoffMs: 5000,
  ttlSec: 3600,
  routingPolicy: "allow_cloud_escalation",
};

/** RFC 3339 to the second, in UTC. */
export function fireTimestamp(fireTimeMs: number): string {
  return new Date(fireTimeMs).toISOString().replace(/\.[0-9]{3}Z$/, "Z");
}

/**
 * The tick as an envelope; `durability.idempotency_key` is also its `Nats-Msg-Id`. A schedule
 * that runs a recipe carries the recipe's payload, and its routing and content flags join the
 * target's: `local_only` from either wins, and the flags are the two lists together.
 */
export function envelopeFor(fire: Fire, defaults: EnvelopeDefaults = ENVELOPE_DEFAULTS): EventEnvelope {
  const { schedule, target, fireTimeMs } = fire;
  const recipe = schedule.definition;
  const routing =
    target.routing_policy === "local_only" || recipe?.governance.routing_policy === "local_only"
      ? "local_only"
      : (target.routing_policy ?? recipe?.governance.routing_policy ?? defaults.routingPolicy);
  const flags = [...new Set([...(recipe?.governance.content_flags ?? []), ...(target.content_flags ?? [])])];
  const values = templateValues(schedule, target, fireTimeMs, fire.skippedLocal);
  const timestamp = fireTimestamp(fireTimeMs);
  const digest = createHash("sha256")
    .update([schedule.id, target.show, target.sequence, target.shot, timestamp].join("\n"))
    .digest("hex");
  return EventEnvelope.parse({
    spec_version: "1.0",
    event_id: `evt_${digest.slice(0, 26)}`,
    topic: schedule.topic,
    timestamp,
    routing: { source_agent: defaults.sourceAgent, target_agent: schedule.target_agent, mode: "pubsub" },
    trace: {
      // Show and sequence too: one schedule may run for sh010 of two shows in the same minute.
      trace_id: `trc_${schedule.id}_${target.show}_${target.sequence}_${target.shot}_${timestamp.replace(/[-:]/g, "").replace(/00Z$/, "Z")}`,
      hop_count: 0,
      max_hops: defaults.maxHops,
    },
    durability: {
      idempotency_key: renderTemplate(schedule.idempotency_template, values),
      session_id: renderTemplate(schedule.session_template, values),
      attempt: 1,
      max_attempts: defaults.maxAttempts,
      backoff_ms: defaults.backoffMs,
      ttl_sec: defaults.ttlSec,
    },
    pipeline: { show: target.show, sequence: target.sequence, shot: target.shot },
    governance: {
      initiator: `schedule:${schedule.id}`, // 5.9: whoever runs it, schedule:<id> for a tick
      auth_scope: schedule.auth_scope,
      requires_approval: schedule.requires_approval,
      routing_policy: routing,
      content_flags: flags,
    },
    payload: recipe === undefined ? {} : recipePayload(recipe, recipeValues(schedule, recipe, target)),
  });
}

/**
 * The dispatcher's overlap policy (5.2 step 4) for an envelope: its schedule's, found through
 * `governance.initiator` (`schedule:<id>`); `skip` for anything else.
 */
export function overlapPolicyFor(schedules: readonly Schedule[]): (envelope: EventEnvelope) => OverlapPolicy {
  const byId = new Map(schedules.map((schedule) => [schedule.id, schedule.overlap_policy]));
  return (envelope) => {
    const { initiator } = envelope.governance;
    if (!initiator.startsWith("schedule:")) return "skip";
    return byId.get(initiator.slice("schedule:".length)) ?? "skip";
  };
}
