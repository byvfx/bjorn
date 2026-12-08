// The cron bridge without a bus (spec 5.1, 5.3): cron matching, schedules.json, the envelope a
// tick becomes, the lookback window, and the overlap policy it gives the dispatcher.
import { mkdtempSync, rmSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { fileURLToPath } from "node:url";
import { EventEnvelope } from "@vfx-harness/contracts";
import { afterEach, describe, expect, test } from "vitest";
import {
  CronBridge,
  CronExpression,
  CronSyntaxError,
  type Publisher,
  ScheduleConfigError,
  type ScheduleEntry,
  compileSchedules,
  envelopeFor,
  firesBetween,
  loadSchedules,
  overlapPolicyFor,
  printableNatsUrl,
  wallClock,
} from "../../packages/cron-bridge/src/index.ts";
import {
  AuditLog,
  type BusMessage,
  Dispatcher,
  type SessionHost,
  newAppState,
} from "../../packages/orchestrator/src/index.ts";

const SCHEDULES = fileURLToPath(new URL("../../packages/cron-bridge/schedules.json", import.meta.url));
const at = (iso: string) => Date.parse(iso);
const MINUTE = 60_000;

function entry(overrides: Partial<ScheduleEntry> = {}): ScheduleEntry {
  return {
    id: "tick",
    cron: "* * * * *",
    timezone: "UTC",
    overlap_policy: "skip",
    topic: "schedule.usd.tick",
    target_agent: "usd_agent",
    session_template: "pi_sess_usd_{{shot}}",
    idempotency_template: "{{shot}}:tick:{{fire_iso_minute}}",
    auth_scope: ["usd:stage_read"],
    requires_approval: false,
    targets: [{ show: "TEST_SHOW", sequence: "sq010", shot: "sh010" }],
    ...overrides,
  };
}

const problems = (document: unknown): string[] => {
  try {
    compileSchedules(document);
  } catch (error) {
    if (error instanceof ScheduleConfigError) return [...error.problems];
    throw error;
  }
  return [];
};

test("a NATS URL is logged without its user, password or token", () => {
  expect(printableNatsUrl("nats://user:s3cret@127.0.0.1:4222")).toBe("nats://***@127.0.0.1:4222");
  expect(printableNatsUrl("nats://t0ken@nats.local:4222")).toBe("nats://***@nats.local:4222");
  expect(printableNatsUrl("user:s3cret@127.0.0.1:4222")).toBe("***@127.0.0.1:4222");
  // A secret may hold a slash, a comma, or what looks like the next server of a list.
  expect(printableNatsUrl("nats://user:pa/ss@127.0.0.1:4222")).toBe("nats://***@127.0.0.1:4222");
  expect(printableNatsUrl("nats://ab+c/d==@127.0.0.1:4222")).toBe("nats://***@127.0.0.1:4222");
  expect(printableNatsUrl("nats://user:sec,ret@127.0.0.1:4222")).toBe("nats://***@127.0.0.1:4222");
  expect(printableNatsUrl("nats://user:secret,@127.0.0.1:4222")).toBe("nats://***@127.0.0.1:4222");
  expect(printableNatsUrl("nats://user:pa,nats://ss@host:4222")).toBe("nats://***@host:4222");
  // Servers after the last `@` are printed; those before it are hidden with the secret.
  expect(printableNatsUrl("nats://t0,ken@a:4222,nats://b:4222")).toBe("nats://***@a:4222,nats://b:4222");
  expect(printableNatsUrl("tls://u:p@ss@a:4222,nats://b:4222,nats://u:p@c:4222")).toBe("tls://***@c:4222");
  expect(printableNatsUrl("a:4222,u:pw@b:4222")).toBe("***@b:4222");
  expect(printableNatsUrl("nats://127.0.0.1:4222,nats://127.0.0.1:4223")).toBe("nats://127.0.0.1:4222,nats://127.0.0.1:4223");
  expect(printableNatsUrl("nats://[::1]:4222, localhost")).toBe("nats://[::1]:4222, localhost");
  // No `@` and not a list of host[:port]: a password typed without its host is not printed.
  expect(printableNatsUrl("nats://user:s3cret")).toBe("(NATS_URL hidden: it is not a list of host:port)");
  expect(printableNatsUrl("user:s3cret")).toBe("(NATS_URL hidden: it is not a list of host:port)");
  expect(printableNatsUrl("nats://a:4222,nats://user:s3cret")).toBe("(NATS_URL hidden: it is not a list of host:port)");
  // All digits but no port (above 65535, or longer than five digits): hidden too.
  expect(printableNatsUrl("nats://user:123456")).toBe("(NATS_URL hidden: it is not a list of host:port)");
  expect(printableNatsUrl("nats://user:65536")).toBe("(NATS_URL hidden: it is not a list of host:port)");
  expect(printableNatsUrl("nats://user:00004222")).toBe("(NATS_URL hidden: it is not a list of host:port)");
  expect(printableNatsUrl("nats://u:p@ss:99999")).toBe("(NATS_URL hidden: it is not a list of host:port)");
  expect(printableNatsUrl("nats://host:65535")).toBe("nats://host:65535");
  // What follows the last `@` is held to the same shape: a path, or a password's tail with a colon.
  expect(printableNatsUrl("nats://user:pass@host:4222/s3cret")).toBe("(NATS_URL hidden: it is not a list of host:port)");
  expect(printableNatsUrl("nats://user:p@ss:w0rd")).toBe("(NATS_URL hidden: it is not a list of host:port)");
});

describe("cron expressions", () => {
  const clock = (iso: string, timeZone = "UTC") => wallClock(at(iso), timeZone);

  test("fields, lists, ranges and steps", () => {
    const every15 = new CronExpression("*/15 9-17 * * 1-5");
    expect(every15.matches(clock("2026-12-07T09:45:00Z"))).toBe(true); // a Monday
    expect(every15.matches(clock("2026-12-07T09:44:00Z"))).toBe(false);
    expect(every15.matches(clock("2026-12-07T18:00:00Z"))).toBe(false);
    expect(every15.matches(clock("2026-12-06T10:00:00Z"))).toBe(false); // a Sunday
    const list = new CronExpression("0,30 1,13 1-7/3 6,12 *");
    expect(list.matches(clock("2026-12-04T13:30:00Z"))).toBe(true);
    expect(list.matches(clock("2026-12-05T13:30:00Z"))).toBe(false); // 1-7/3 is 1, 4, 7
  });

  test("7 is Sunday as well as 0", () => {
    expect(new CronExpression("0 0 * * 7").matches(clock("2026-12-06T00:00:00Z"))).toBe(true);
    expect(new CronExpression("0 0 * * 0").matches(clock("2026-12-06T00:00:00Z"))).toBe(true);
  });

  test("with both day fields restricted either matches (vixie cron); with one, only it", () => {
    const either = new CronExpression("0 0 1 * 1"); // the 1st, or a Monday
    expect(either.matches(clock("2026-12-01T00:00:00Z"))).toBe(true); // a Tuesday, the 1st
    expect(either.matches(clock("2026-12-07T00:00:00Z"))).toBe(true); // a Monday
    expect(either.matches(clock("2026-12-08T00:00:00Z"))).toBe(false);
    const mondays = new CronExpression("0 0 */1 * 1"); // a star with a step is still a star
    expect(mondays.matches(clock("2026-12-01T00:00:00Z"))).toBe(false);
  });

  test.each([
    ["0 1 * *", /4 fields/],
    ["60 * * * *", /minute: 60 is outside 0-59/],
    ["* 24 * * *", /hour: 24/],
    ["* * 0 * *", /day of month: 0/],
    ["* * * 13 *", /month: 13/],
    ["* * * * 8", /day of week: 8/],
    ["5-1 * * * *", /runs backwards/],
    ["*/0 * * * *", /step/],
    ["5/15 * * * *", /write "5-59\/15"/],
    ["MON * * * *", /not a number/],
    ["1,,2 * * * *", /not a value/],
  ])("%s is refused", (source, message) => {
    expect(() => new CronExpression(source)).toThrow(CronSyntaxError);
    expect(() => new CronExpression(source)).toThrow(message);
  });

  test("a local minute skipped by the spring change fires right after the jump; one repeated in autumn fires twice", () => {
    const [schedule] = compileSchedules({
      schedules: [entry({ cron: "30 1-2 * * *", timezone: "America/Los_Angeles", idempotency_template: "{{shot}}:x:{{fire_iso_hour}}" })],
    });
    // 2026-03-08: 01:59 PST is followed by 03:00 PDT, so 02:30 never happens: like vixie cron,
    // it runs at the first minute after the jump, 03:00 PDT (10:00Z), not never.
    const spring = firesBetween([schedule!], at("2026-03-08T08:00:00Z"), at("2026-03-08T12:00:00Z"));
    expect(spring.map((fire) => new Date(fire.fireTimeMs).toISOString())).toEqual([
      "2026-03-08T09:30:00.000Z",
      "2026-03-08T10:00:00.000Z",
    ]);
    // Once, however many skipped minutes match, and not again where a minute matches anyway.
    const [quarterly] = compileSchedules({
      schedules: [entry({ cron: "*/15 * * * *", timezone: "America/Los_Angeles", idempotency_template: "{{shot}}:q:{{fire_iso_minute}}" })],
    });
    const around = firesBetween([quarterly!], at("2026-03-08T09:44:00Z"), at("2026-03-08T10:15:00Z"));
    expect(around.map((fire) => new Date(fire.fireTimeMs).toISOString())).toEqual([
      "2026-03-08T09:45:00.000Z",
      "2026-03-08T10:00:00.000Z",
      "2026-03-08T10:15:00.000Z",
    ]);
    // The shipped 02:00 FX cook runs that night, at 03:00 PDT.
    const fx = loadSchedules(SCHEDULES).filter((s) => s.id === "nightly_houdini_fx_cache");
    const night = firesBetween(fx, at("2026-03-08T08:00:00Z"), at("2026-03-09T08:00:00Z"));
    expect(night.map((fire) => new Date(fire.fireTimeMs).toISOString())).toEqual(["2026-03-08T10:00:00.000Z"]);
    // 2026-11-01: 02:00 PDT becomes 01:00 PST, so 01:30 happens twice, and 02:30 once.
    const autumn = firesBetween([schedule!], at("2026-11-01T07:00:00Z"), at("2026-11-01T12:00:00Z"));
    expect(autumn.map((fire) => new Date(fire.fireTimeMs).toISOString())).toEqual([
      "2026-11-01T08:30:00.000Z",
      "2026-11-01T09:30:00.000Z",
      "2026-11-01T10:30:00.000Z",
    ]);
    // An hour bucket makes the two 01:30s one event. They are an hour apart, past the bus's
    // 15-minute duplicate window, so the bus takes both; the session's processed_keys drops the
    // second. 02:30 is its own.
    const [first, second, third] = autumn.map((fire) => envelopeFor(fire));
    expect(first!.durability.idempotency_key).toBe(second!.durability.idempotency_key);
    expect(first!.event_id).not.toBe(second!.event_id);
    expect(third!.durability.idempotency_key).not.toBe(first!.durability.idempotency_key);
  });

  test("a fixed-time job that several skipped minutes match is caught up once, as the first of them", () => {
    const [twice] = compileSchedules({
      schedules: [entry({ cron: "0,30 2 * * *", timezone: "America/Los_Angeles", idempotency_template: "{{shot}}:x:{{fire_iso_minute}}" })],
    });
    // 2026-03-08: 02:00 and 02:30 are both skipped; one run, at 03:00 PDT (10:00Z), keyed 02:00.
    const spring = firesBetween([twice!], at("2026-03-08T08:00:00Z"), at("2026-03-08T12:00:00Z"));
    expect(spring.map((fire) => new Date(fire.fireTimeMs).toISOString())).toEqual(["2026-03-08T10:00:00.000Z"]);
    expect(envelopeFor(spring[0]!).durability.idempotency_key).toBe("sh010:x:2026-03-08T02:00");
  });

  test("a key bucket that holds two of the schedule's own fires is refused", () => {
    expect(problems({ schedules: [entry({ cron: "30 1-2 * * *", idempotency_template: "{{shot}}:x:{{fire_iso_day}}" })] })).toEqual([
      'schedules.0 (tick).idempotency_template keys by {{fire_iso_day}}, but "30 1-2 * * *" fires up to 2 times in one; ' +
        "every run after the first would be dropped as a duplicate: use a finer bucket",
    ]);
    expect(problems({ schedules: [entry({ cron: "0,30 * * * *", idempotency_template: "{{shot}}:x:{{fire_iso_hour}}" })] })[0]).toContain(
      "keys by {{fire_iso_hour}}",
    );
    expect(problems({ schedules: [entry({ cron: "0 */6 * * *", idempotency_template: "{{shot}}:x:{{fire_iso_hour}}" })] })).toEqual([]);
    expect(problems({ schedules: [entry({ cron: "15 3 * * 1-5", idempotency_template: "{{shot}}:x:{{fire_iso_day}}" })] })).toEqual([]);
  });

  test("a run caught up after the spring jump keys by the time it was set for, and a wildcard hour is not caught up", () => {
    const keys = (cron: string) => {
      const [schedule] = compileSchedules({
        schedules: [entry({ cron, timezone: "America/Los_Angeles", idempotency_template: "{{shot}}:x:{{fire_iso_hour}}" })],
      });
      return firesBetween([schedule!], at("2026-03-08T09:00:00Z"), at("2026-03-08T11:00:00Z")).map(
        (fire) => `${new Date(fire.fireTimeMs).toISOString()} ${envelopeFor(fire).durability.idempotency_key}`,
      );
    };
    // 02:30 is caught up at 03:00 PDT and keyed by its own hour, so 03:30 is not its duplicate.
    expect(keys("30 2,3 * * *")).toEqual([
      "2026-03-08T10:00:00.000Z sh010:x:2026-03-08T02",
      "2026-03-08T10:30:00.000Z sh010:x:2026-03-08T03",
    ]);
    // The shipped hourly check (`15 * * * *`): vixie cron catches up no wildcard-hour job, so
    // 02:15 is not run at 03:00 and 03:15 runs as itself (it used to share a key with the catch-up).
    expect(keys("15 * * * *")).toEqual([
      "2026-03-08T09:15:00.000Z sh010:x:2026-03-08T01",
      "2026-03-08T10:15:00.000Z sh010:x:2026-03-08T03",
    ]);
  });
});

describe("schedules.json", () => {
  test("the shipped file is the spec's 5.1 example and loads", () => {
    const schedules = loadSchedules(SCHEDULES);
    expect(schedules.map((schedule) => schedule.id)).toEqual([
      "nightly_blender_layout_check",
      "nightly_houdini_fx_cache",
      "hourly_usd_compliance",
      "nightly_comfyui_lookdev_plates",
      "morning_nuke_slapcomp",
    ]);
  });

  test.each([
    [{ schedules: [entry({ cron: "0 25 * * *" })] }, /\.cron: hour: 25/],
    [{ schedules: [entry({ timezone: "Mars/Olympus" })] }, /not an IANA timezone/],
    [{ schedules: [entry({ idempotency_template: "{{shot}}:x:{{fire_iso_week}}" })] }, /\{\{fire_iso_week\}\}, which is not one of/],
    [{ schedules: [entry({ idempotency_template: "{{shot}}:x" })] }, /must use a fire bucket/],
    [{ schedules: [entry({ idempotency_template: "{{shot}:x:{{fire_iso_day}}" })] }, /brace outside/],
    [{ schedules: [entry({ session_template: "pi_sess_{{fire_iso_day}}" })] }, /session_template must not use a fire bucket/],
    [{ schedules: [entry(), entry()] }, /the id is used twice/],
    [{ schedules: [entry({ topic: "usd.tick" })] }, /starts with schedule\./],
    [{ schedules: [entry({ targets: [] })] }, /targets/],
    [{ schedules: [{ ...entry(), extra: 1 }] }, /extra/],
    [{ schedules: [entry({ overlap_policy: "drop" as "skip" })] }, /overlap_policy/],
    [
      {
        schedules: [
          entry({
            cron: "0 6 * * *",
            idempotency_template: "{{shot}}:x:{{fire_iso_day}}",
            targets: [
              { show: "A", sequence: "sq010", shot: "sh010" },
              { show: "B", sequence: "sq010", shot: "sh010" },
            ],
          }),
        ],
      },
      /render the same idempotency key "sh010:x:<day>"/,
    ],
    [
      // The same key in two timezones: at most instants they share a day, whatever one sample says.
      {
        schedules: [
          entry({ id: "utc", cron: "0 6 * * *", idempotency_template: "{{shot}}:qc:{{fire_iso_day}}" }),
          entry({ id: "la", cron: "0 6 * * *", timezone: "America/Los_Angeles", idempotency_template: "{{shot}}:qc:{{fire_iso_day}}" }),
        ],
      },
      /la for TEST_SHOW\/sq010\/sh010 and utc for TEST_SHOW\/sq010\/sh010 render the same idempotency key "sh010:qc:<day>"; put \{\{schedule_id\}\}/,
    ],
    [
      // Stricter than it must be: 06:00 and 18:00 never share a minute bucket, but the same key
      // text in two schedules is refused (see compileSchedules); the next test shows the remedy.
      { schedules: [entry({ id: "morning", cron: "0 6 * * *" }), entry({ id: "evening", cron: "0 18 * * *" })] },
      /evening for TEST_SHOW\/sq010\/sh010 and morning for TEST_SHOW\/sq010\/sh010 render the same idempotency key/,
    ],
    [
      // Two shots in one session: the second shot's run would be judged by the first's state.
      {
        schedules: [
          entry({
            session_template: "pi_sess_usd",
            targets: [
              { show: "A", sequence: "q", shot: "sh010" },
              { show: "B", sequence: "q", shot: "sh020" },
            ],
          }),
        ],
      },
      /tick \(usd_agent on B\/q\/sh020\) and tick \(usd_agent on A\/q\/sh010\) render the same session id "pi_sess_usd"; a session belongs to one agent and one shot/,
    ],
    [
      // Two agents in one session.
      {
        schedules: [
          entry({ id: "usd", idempotency_template: "{{shot}}:usd:{{fire_iso_minute}}" }),
          entry({ id: "nuke", target_agent: "nuke_agent", idempotency_template: "{{shot}}:nuke:{{fire_iso_minute}}" }),
        ],
      },
      /nuke \(nuke_agent on TEST_SHOW\/sq010\/sh010\) and usd \(usd_agent on TEST_SHOW\/sq010\/sh010\) render the same session id "pi_sess_usd_sh010"/,
    ],
  ])("refused: %#", (document, message) => {
    expect(problems(document).join("\n")).toMatch(message);
  });

  test("two schedules of one agent for one shot may share its session", () => {
    const document = {
      schedules: [
        entry({ id: "usd", idempotency_template: "{{shot}}:usd:{{fire_iso_minute}}" }),
        entry({ id: "usd_hourly", cron: "0 * * * *", idempotency_template: "{{shot}}:usd_hourly:{{fire_iso_hour}}" }),
      ],
    };
    expect(problems(document)).toEqual([]);
  });

  test("two schedules that share a key text are accepted once {{schedule_id}} tells them apart", () => {
    const template = "{{shot}}:{{schedule_id}}:{{fire_iso_minute}}";
    const document = {
      schedules: [
        entry({ id: "morning", cron: "0 6 * * *", idempotency_template: template }),
        entry({ id: "evening", cron: "0 18 * * *", idempotency_template: template }),
      ],
    };
    expect(problems(document)).toEqual([]);
  });

  test("a file that is not JSON names its path", () => {
    const dir = mkdtempSync(join(tmpdir(), "vfx-sched-"));
    try {
      expect(() => loadSchedules(join(dir, "missing.json"))).toThrow(/missing\.json/);
    } finally {
      rmSync(dir, { recursive: true, force: true });
    }
  });
});

describe("a tick as an envelope", () => {
  const schedules = loadSchedules(SCHEDULES);

  test("a day of the shipped schedules: each tick once, at its local time", () => {
    // Monday 2026-12-07 in Los Angeles (PST, UTC-8): 08:00Z to 08:00Z.
    const fires = firesBetween(schedules, at("2026-12-07T08:00:00Z"), at("2026-12-08T08:00:00Z"));
    const count = (id: string) => fires.filter((fire) => fire.schedule.id === id).length;
    expect(count("hourly_usd_compliance")).toBe(24);
    for (const id of ["nightly_blender_layout_check", "nightly_houdini_fx_cache", "nightly_comfyui_lookdev_plates", "morning_nuke_slapcomp"]) {
      expect(count(id)).toBe(1);
    }
    const nuke = fires.find((fire) => fire.schedule.id === "morning_nuke_slapcomp")!;
    expect(new Date(nuke.fireTimeMs).toISOString()).toBe("2026-12-07T15:30:00.000Z");
    // Saturday: no slapcomp (1-5).
    const saturday = firesBetween(schedules, at("2026-12-12T08:00:00Z"), at("2026-12-13T08:00:00Z"));
    expect(saturday.some((fire) => fire.schedule.id === "morning_nuke_slapcomp")).toBe(false);
  });

  test("the 01:00 layout sweep, field by field, and the same again when evaluated again", () => {
    const [fire] = firesBetween(
      schedules.filter((schedule) => schedule.id === "nightly_blender_layout_check"),
      at("2026-12-07T08:59:00Z"),
      at("2026-12-07T09:00:00Z"),
    );
    const envelope = envelopeFor(fire!);
    expect(EventEnvelope.safeParse(envelope).success).toBe(true);
    expect(envelope).toMatchObject({
      topic: "schedule.blender.layout_sweep",
      timestamp: "2026-12-07T09:00:00Z",
      routing: { source_agent: "cron_bridge", target_agent: "blender_agent", mode: "pubsub" },
      trace: { trace_id: "trc_nightly_blender_layout_check_TEST_SHOW_sq010_sh010_20261207T0900Z", hop_count: 0, max_hops: 5 },
      durability: {
        idempotency_key: "sh010:layout_sweep:2026-12-07T01", // the local hour, not 09 UTC
        session_id: "pi_sess_blender_TEST_SHOW_sq010_sh010",
        attempt: 1,
        max_attempts: 3,
        backoff_ms: 5000,
        ttl_sec: 3600,
      },
      pipeline: { show: "TEST_SHOW", sequence: "sq010", shot: "sh010" },
      governance: {
        initiator: "schedule:nightly_blender_layout_check",
        auth_scope: ["blender:read", "usd:export"],
        requires_approval: false,
        routing_policy: "allow_cloud_escalation",
        content_flags: [],
      },
      payload: {},
    });
    expect(envelope.event_id).toMatch(/^evt_[0-9a-f]{26}$/);
    expect(JSON.stringify(envelopeFor(fire!))).toBe(JSON.stringify(envelope));
  });

  test("sh010 of two shows in the same minute are two traces", () => {
    const [schedule] = compileSchedules({
      schedules: [
        entry({
          session_template: "pi_sess_usd_{{show}}_{{shot}}",
          idempotency_template: "{{show}}:{{shot}}:tick:{{fire_iso_minute}}",
          targets: [
            { show: "A", sequence: "q", shot: "sh010" },
            { show: "B", sequence: "q", shot: "sh010" },
          ],
        }),
      ],
    });
    const traces = firesBetween([schedule!], at("2026-12-07T09:59:00Z"), at("2026-12-07T10:00:00Z")).map(
      (fire) => envelopeFor(fire).trace.trace_id,
    );
    expect(traces).toEqual(["trc_tick_A_q_sh010_20261207T1000Z", "trc_tick_B_q_sh010_20261207T1000Z"]);
  });

  test("a target's routing_policy and content_flags override the defaults", () => {
    const [schedule] = compileSchedules({
      schedules: [entry({ targets: [{ show: "S", sequence: "q", shot: "sh020", routing_policy: "local_only", content_flags: ["gore"] }] })],
    });
    const [fire] = firesBetween([schedule!], at("2026-12-07T09:59:00Z"), at("2026-12-07T10:00:00Z"));
    expect(envelopeFor(fire!).governance).toMatchObject({ routing_policy: "local_only", content_flags: ["gore"] });
  });

  test("a window takes the minutes after its start and up to its end; a day is the longest", () => {
    const [schedule] = compileSchedules({ schedules: [entry()] });
    const times = firesBetween([schedule!], at("2026-12-07T10:00:00Z"), at("2026-12-07T10:03:00Z")).map((fire) => fire.fireTimeMs);
    expect(times).toEqual([at("2026-12-07T10:01:00Z"), at("2026-12-07T10:02:00Z"), at("2026-12-07T10:03:00Z")]);
    expect(firesBetween([schedule!], at("2026-12-07T10:00:30Z"), at("2026-12-07T10:00:59Z"))).toEqual([]);
    expect(() => firesBetween([schedule!], 0, 24 * 60 * MINUTE + 1)).toThrow(RangeError);
  });
});

/** A bus that remembers every Nats-Msg-Id, as JetStream does within its duplicate window. */
class FakeBus implements Publisher {
  readonly seen = new Set<string>();
  readonly sent: string[] = [];
  failOn: ((count: number) => boolean) | null = null;
  calls = 0;

  async publish(subject: string, data: Uint8Array, msgId: string): Promise<{ duplicate: boolean }> {
    this.calls += 1;
    if (this.failOn?.(this.calls)) throw new Error("no responders");
    EventEnvelope.parse(JSON.parse(new TextDecoder().decode(data)));
    const duplicate = this.seen.has(msgId);
    this.seen.add(msgId);
    if (!duplicate) this.sent.push(msgId);
    return { duplicate };
  }
}

describe("the bridge's window", () => {
  const [schedule] = compileSchedules({ schedules: [entry()] }); // every minute
  const minuteKey = (iso: string) => `sh010:tick:${iso}`;

  function bridge(bus: FakeBus, clock: { now: number }) {
    return new CronBridge({ schedules: [schedule!], publisher: bus, now: () => clock.now });
  }

  test("a start publishes the last five minutes; later ticks only what is new", async () => {
    const bus = new FakeBus();
    const clock = { now: at("2026-12-07T12:00:30Z") };
    const first = bridge(bus, clock);
    expect(await first.tick()).toMatchObject({ published: 5, duplicates: 0, failed: false });
    expect(bus.sent).toEqual(["11:56", "11:57", "11:58", "11:59", "12:00"].map((t) => minuteKey(`2026-12-07T${t}`)));
    clock.now = at("2026-12-07T12:00:50Z");
    expect(await first.tick()).toMatchObject({ published: 0, duplicates: 0 });
    clock.now = at("2026-12-07T12:02:10Z");
    expect(await first.tick()).toMatchObject({ published: 2, duplicates: 0 });
  });

  test("a restart publishes the lookback again and the bus drops it; ticks older than it are lost", async () => {
    const bus = new FakeBus();
    const clock = { now: at("2026-12-07T12:02:10Z") };
    await bridge(bus, clock).tick();
    expect(await bridge(bus, clock).tick()).toMatchObject({ published: 0, duplicates: 5 });
    // Down for ten minutes: 12:03 to 12:07 are past the lookback (5.3), 12:08 to 12:12 are not.
    clock.now = at("2026-12-07T12:12:00Z");
    const back = bridge(bus, clock);
    expect(await back.tick()).toMatchObject({ published: 5, duplicates: 0 });
    expect(bus.sent.slice(-5)).toEqual(["12:08", "12:09", "12:10", "12:11", "12:12"].map((t) => minuteKey(`2026-12-07T${t}`)));
  });

  test("a failed publish keeps the window for the next tick", async () => {
    const bus = new FakeBus();
    bus.failOn = (count) => count === 3;
    const clock = { now: at("2026-12-07T12:00:30Z") };
    const errors: string[] = [];
    const reporting = new CronBridge({ schedules: [schedule!], publisher: bus, now: () => clock.now, onError: (e) => errors.push(e.message) });
    // The rest of the window is still tried; the failed minute is tried again next tick.
    expect(await reporting.tick()).toMatchObject({ published: 4, failed: true });
    expect(errors).toEqual(["no responders"]);
    expect(await reporting.tick()).toMatchObject({ published: 1, duplicates: 2, failed: false });
    expect(bus.sent).toHaveLength(5);
  });

  test("a schedule whose publish always fails holds up no other schedule's fires", async () => {
    const [refused, other] = compileSchedules({
      schedules: [
        entry({ id: "refused", topic: "schedule.usd.refused", idempotency_template: "{{shot}}:refused:{{fire_iso_minute}}" }),
        entry({ id: "other", topic: "schedule.usd.other", idempotency_template: "{{shot}}:other:{{fire_iso_minute}}" }),
      ],
    });
    const bus = new FakeBus();
    const publisher: Publisher = {
      publish: async (subject, data, msgId) => {
        if (subject === "schedule.usd.refused") throw new Error("permissions violation");
        return bus.publish(subject, data, msgId);
      },
    };
    const clock = { now: at("2026-12-07T12:00:30Z") };
    const b = new CronBridge({ schedules: [refused!, other!], publisher, now: () => clock.now, onError: () => {} });
    for (const minute of ["12:00:30", "12:05:30", "12:10:30", "12:15:30"]) {
      clock.now = at(`2026-12-07T${minute}Z`);
      expect(await b.tick()).toMatchObject({ failed: true });
    }
    // Every minute of the other schedule, 11:56 to 12:15, reached the bus once.
    expect(bus.sent).toHaveLength(20);
    expect(bus.sent.every((key) => key.includes(":other:"))).toBe(true);
  });

  test("a failed fire at the window's oldest minute is retried after the lookback has moved past it", async () => {
    const bus = new FakeBus();
    bus.failOn = (count) => count === 1;
    const clock = { now: at("2026-12-07T12:00:50Z") };
    const b = new CronBridge({ schedules: [schedule!], publisher: bus, now: () => clock.now, onError: () => {} });
    expect(await b.tick()).toMatchObject({ published: 4, failed: true });
    clock.now = at("2026-12-07T12:01:05Z");
    expect(await b.tick()).toMatchObject({ published: 2, duplicates: 4, failed: false });
    expect(bus.sent.at(-2)).toContain("2026-12-07T11:56");
  });

  test("a clock that steps back after a failed publish does not settle the retry", async () => {
    const bus = new FakeBus();
    bus.failOn = (count) => count === 5;
    const clock = { now: at("2026-12-07T12:00:30Z") };
    const b = new CronBridge({ schedules: [schedule!], publisher: bus, now: () => clock.now, onError: () => {} });
    expect(await b.tick()).toMatchObject({ published: 4, failed: true });
    clock.now = at("2026-12-07T11:59:00Z");
    expect(await b.tick()).toMatchObject({ untilMs: at("2026-12-07T11:59:00Z"), failed: false });
    clock.now = at("2026-12-07T12:05:00Z");
    await b.tick();
    expect(bus.sent.filter((key) => key.includes("2026-12-07T12:00"))).toHaveLength(1);
  });

  test("a publish that keeps failing is given up past the retry limit, with the bus's duplicate window to spare", async () => {
    const bus = new FakeBus();
    bus.failOn = () => true;
    const clock = { now: at("2026-12-07T12:00:30Z") };
    const b = new CronBridge({ schedules: [schedule!], publisher: bus, now: () => clock.now, onError: () => {} });
    await b.tick();
    clock.now = at("2026-12-07T12:20:30Z");
    expect(await b.tick()).toMatchObject({ afterMs: at("2026-12-07T12:10:00Z"), failed: true });
  });

  test("a clock that steps back publishes nothing twice and nothing early", async () => {
    const bus = new FakeBus();
    const clock = { now: at("2026-12-07T12:10:00Z") };
    const b = bridge(bus, clock);
    await b.tick();
    clock.now = at("2026-12-07T12:05:00Z");
    expect(await b.tick()).toMatchObject({ published: 0, duplicates: 0 });
    clock.now = at("2026-12-07T12:11:00Z");
    expect(await b.tick()).toMatchObject({ published: 1, duplicates: 0 });
  });

  test("start ticks until stop, and a hook that throws stops nothing", async () => {
    const bus = new FakeBus();
    const b = new CronBridge({
      schedules: [schedule!],
      publisher: bus,
      intervalMs: 10,
      now: () => at("2026-12-07T12:00:30Z"),
      onPublished: () => {
        throw new Error("a broken logger");
      },
    });
    const warnings: string[] = [];
    const warn = (warning: Error) => warnings.push(warning.message);
    process.on("warning", warn);
    try {
      b.start();
      await new Promise((resolve) => setTimeout(resolve, 100));
      await b.stop();
    } finally {
      process.off("warning", warn);
    }
    expect(bus.sent).toHaveLength(5);
    expect(bus.calls).toBe(5); // later ticks had nothing new
    // Every throw was reported (warnings are emitted on the next tick of the event loop).
    expect(warnings.filter((text) => /a cron bridge hook failed: a broken logger/.test(text))).toHaveLength(5);
    const calls = bus.calls;
    await new Promise((resolve) => setTimeout(resolve, 50));
    expect(bus.calls).toBe(calls);
  });
});

describe("the overlap policy the dispatcher gets (5.2 step 4)", () => {
  const schedules = loadSchedules(SCHEDULES);
  const policy = overlapPolicyFor(schedules);
  const tick = (id: string) => {
    const schedule = schedules.find((s) => s.id === id)!;
    return envelopeFor({ schedule, target: schedule.targets[0]!, fireTimeMs: at("2026-12-07T11:30:00Z") });
  };

  test("found through the initiator; skip for anything else", () => {
    expect(policy(tick("nightly_comfyui_lookdev_plates"))).toBe("queue");
    expect(policy(tick("nightly_blender_layout_check"))).toBe("skip");
    const adHoc = tick("nightly_comfyui_lookdev_plates");
    expect(policy({ ...adHoc, governance: { ...adHoc.governance, initiator: "cli:td" } })).toBe("skip");
    expect(policy({ ...adHoc, governance: { ...adHoc.governance, initiator: "schedule:gone" } })).toBe("skip");
  });

  test("a queued schedule waits 15 s while work is in flight; a skipped one is recorded and acked", async () => {
    const dir = mkdtempSync(join(tmpdir(), "vfx-overlap-"));
    try {
      const recorded: string[] = [];
      const host: SessionHost = {
        async prepare(envelope) {
          const state = newAppState({
            sessionId: envelope.durability.session_id,
            dcc: "comfyui",
            envelope,
            ownerId: "host:1",
            now: new Date("2026-12-07T11:30:00Z"),
            leaseTtlSec: 120,
            sidecar: { endpoint: "tcp://127.0.0.1:1", pid: null, status: "busy", last_ping_at: "2026-12-07T11:30:00Z" },
          });
          state.in_flight.push({ task_id: "t", trace_id: "trc", kind: "cook", started_at: "2026-12-07T11:00:00Z", timeout_sec: 600, status: "running" });
          return state;
        },
        async recordKey(envelope, status) {
          recorded.push(`${envelope.durability.idempotency_key}=${status}`);
        },
        async runTurn() {
          throw new Error("no turn while work is in flight");
        },
      };
      const dispatcher = new Dispatcher({
        host,
        deadLetters: { publish: async () => {} },
        audit: new AuditLog({ dir }),
        overlapPolicy: policy,
      });
      const message = (envelope: EventEnvelope) => {
        const calls: string[] = [];
        const bus: BusMessage = {
          subject: envelope.topic,
          data: new TextEncoder().encode(JSON.stringify(envelope)),
          deliveryCount: 1,
          ack: () => calls.push("ack"),
          nak: (delay) => calls.push(`nak:${delay}`),
          working: () => calls.push("working"),
          term: () => calls.push("term"),
        };
        return { bus, calls };
      };
      const queued = message(tick("nightly_comfyui_lookdev_plates"));
      expect(await dispatcher.handle(queued.bus)).toBe("queued");
      expect(queued.calls).toEqual(["nak:15000"]);
      const skipped = message(tick("nightly_blender_layout_check"));
      expect(await dispatcher.handle(skipped.bus)).toBe("skipped");
      expect(skipped.calls).toEqual(["ack"]);
      expect(recorded).toEqual(["sh010:layout_sweep:2026-12-07T03=skipped"]);
    } finally {
      rmSync(dir, { recursive: true, force: true });
    }
  });
});
