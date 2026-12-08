// Which ticks fall in a window, and the EventEnvelope v1 each one becomes. Everything here is a
// function of the schedule and the scheduled fire time, never of the clock (spec 5.1, 5.3): the
// same tick evaluated twice, before and after a restart, is the same envelope byte for byte.
import { createHash } from "node:crypto";
import { EventEnvelope, type RoutingPolicy } from "@vfx-harness/contracts";
import { wallClock as wallClockOf } from "./cron.ts";
import { type OverlapPolicy, type Schedule, type ScheduleTarget, renderTemplate, templateValues } from "./schedules.ts";

export const MINUTE_MS = 60_000;
/** A window longer than this is a mistake (a clock far off, a bad argument), not a lookback. */
const MAX_WINDOW_MS = 24 * 60 * MINUTE_MS;

export interface Fire {
  readonly schedule: Schedule;
  readonly target: ScheduleTarget;
  /** The scheduled minute, in ms since the epoch. */
  readonly fireTimeMs: number;
}

/** Every tick whose minute is after `afterMs` and at or before `untilMs`, oldest first. */
export function firesBetween(schedules: readonly Schedule[], afterMs: number, untilMs: number): Fire[] {
  if (untilMs - afterMs > MAX_WINDOW_MS) throw new RangeError(`a window of ${untilMs - afterMs} ms is longer than a day`);
  const fires: Fire[] = [];
  for (let minute = Math.floor(afterMs / MINUTE_MS) * MINUTE_MS + MINUTE_MS; minute <= untilMs; minute += MINUTE_MS) {
    for (const schedule of schedules) {
      if (!schedule.expression.matches(wallClockOf(minute, schedule.timezone))) continue;
      for (const target of schedule.targets) fires.push({ schedule, target, fireTimeMs: minute });
    }
  }
  return fires;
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

/** The tick as an envelope; `durability.idempotency_key` is also its `Nats-Msg-Id`. */
export function envelopeFor(fire: Fire, defaults: EnvelopeDefaults = ENVELOPE_DEFAULTS): EventEnvelope {
  const { schedule, target, fireTimeMs } = fire;
  const values = templateValues(schedule, target, fireTimeMs);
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
      trace_id: `trc_${schedule.id}_${target.shot}_${timestamp.replace(/[-:]/g, "").replace(/00Z$/, "Z")}`,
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
      routing_policy: target.routing_policy ?? defaults.routingPolicy,
      content_flags: target.content_flags ?? [],
    },
    payload: {},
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
