# Schedules and the cron bridge

The cron bridge (`packages/cron-bridge`) turns the entries of `schedules.json` into events on
the bus. This page covers the file format, cron and timezone handling, how a fire becomes a
deterministic envelope, the idempotency and session templates, the lookback window, and how to
run the bridge.

## What the bridge does

Every tick, the bridge works out which schedules fired since its last tick and publishes one
`EventEnvelope` per fire and target to `VFX_EVENTS`. It keeps no state on disk. A bridge that
restarts looks back five minutes and publishes those fires again, and the bus drops what it
already holds, because each envelope's idempotency key is also its `Nats-Msg-Id` and
`VFX_EVENTS` has a 15-minute duplicate window.

The bridge only publishes. Running the agent's turn for a tick is the orchestrator's job. An
orchestrator serves one shot (`pnpm orchestrator --target show/sequence/shot`), so a tick is
run by the orchestrator of its target's shot, and waits in `VFX_EVENTS` while none is running.
See [Getting started](getting-started.md#start-the-orchestrator-for-one-shot).

!!! note "Planned"
    One orchestrator process for a whole sequence is later work. Today a schedule with several
    targets needs one orchestrator per shot.

## The schedules file

`packages/cron-bridge/schedules.json` holds one object with a `schedules` list. This is one of
the five shipped entries (a second, `nightly_blender_layout_check`, runs
`recipes/blender_layout_sweep.yaml`):

```json
{
  "id": "morning_nuke_slapcomp",
  "cron": "30 7 * * 1-5",
  "timezone": "America/Los_Angeles",
  "overlap_policy": "queue",
  "topic": "schedule.nuke.dailies_slapcomp",
  "target_agent": "nuke_agent",
  "session_template": "pi_sess_nuke_{{show}}_{{sequence}}_{{shot}}",
  "idempotency_template": "{{shot}}:slapcomp:{{fire_iso_day}}",
  "auth_scope": ["nuke:read_update", "nuke:preview_render"],
  "requires_approval": true,
  "targets": [{ "show": "TEST_SHOW", "sequence": "sq010", "shot": "sh010" }],
  "recipe": { "path": "../../recipes/nightly_slapcomp.yaml" }
}
```

| Key | Required | Meaning |
| :--- | :--- | :--- |
| `id` | Yes | Lowercase token (`^[a-z0-9_]+$`), unique in the file. |
| `cron` | Yes | Five-field cron expression. |
| `timezone` | Yes | IANA timezone the expression is read in. |
| `overlap_policy` | Yes | `skip` or `queue`. |
| `topic` | Yes | The subject to publish on. It must start with `schedule.`. |
| `target_agent` | Yes | The agent the event is for. |
| `session_template` | Yes | Template of the session id. |
| `idempotency_template` | Yes | Template of the idempotency key. |
| `auth_scope` | Yes | List of scope strings for the envelope's governance. |
| `requires_approval` | Yes | `true` makes gated calls in the run wait for a person, and those of [every later run in its session](approvals.md#once-gated-a-session-stays-gated) too. `false` holds nothing unless an earlier run gated the session. |
| `targets` | Yes | One or more shots: `show`, `sequence`, `shot`, and the optional overrides below. |
| `recipe` | No | A recipe to run: `path` and optional `parameters`. |

Unknown keys are refused. The file has no JSON Schema in the contracts package, since only the
bridge reads it: its definition is the zod model in
[`packages/cron-bridge/src/schedules.ts`](https://github.com/byvfx/bjorn/blob/main/packages/cron-bridge/src/schedules.ts).

## Cron expressions

The bridge has its own matcher for five fields: minute, hour, day of month, month, day of week.

- A field is `*`, a number, a range (`1-5`), a list (`2,3`), or a step over `*` or a range
  (`*/15`, `0-30/10`). Names such as `MON` are not accepted.
- A bare value with a step (`5/15`) is refused, because crons disagree on what it means.
- Day of week runs 0 to 7, and both 0 and 7 are Sunday.
- When both day fields are restricted, a time matches if either matches, as in vixie cron.

## Timezones and daylight saving

An expression is matched against the wall-clock time of each minute in the schedule's timezone.

- **Autumn, when a local hour happens twice.** The minute matches twice. Whether that is one
  event or two is decided by the idempotency template, whose buckets are local time: a daily
  01:30 job keyed by day runs once, and an hourly job keyed by `fire_iso_hour` runs 24 times in
  that 25-hour day. For a job that must run every hour regardless, use a schedule in UTC keyed
  by `fire_iso_minute`.
- **Spring, when a local hour is skipped.** A job set for a time of day (no `*` in its minute
  or hour) whose time was skipped runs once, at the first minute after the jump, keyed by the
  time it was set for. A job with a wildcard there runs at its next time.

## Fire time and determinism

Everything in a tick's envelope is a function of the schedule and the scheduled minute, never
of the clock. The same tick evaluated before and after a restart is the same envelope, byte for
byte.

| Envelope field | Value |
| :--- | :--- |
| `timestamp` | The scheduled minute, RFC 3339 in UTC |
| `event_id` | `evt_` and 26 hex digits of a hash of the schedule id, the target and the fire time |
| `trace.trace_id` | `trc_<schedule id>_<show>_<sequence>_<shot>_<fire time>` |
| `routing` | `source_agent` `cron_bridge`, the entry's `target_agent`, mode `pubsub` |
| `durability` | The two rendered templates, `attempt` 1, `max_attempts` 3, `backoff_ms` 5000, `ttl_sec` 3600 |
| `governance` | `initiator` `schedule:<id>`, the entry's `auth_scope` and `requires_approval`, and the routing policy and flags described below |
| `payload` | `{}`, or the recipe's payload when the entry names a recipe |

## Idempotency and session templates

Both templates take `{{placeholder}}` names. The fire buckets are wall-clock time in the
schedule's timezone.

| Placeholder | Renders as |
| :--- | :--- |
| `{{show}}`, `{{sequence}}`, `{{shot}}` | The target's values |
| `{{schedule_id}}` | The entry's `id` |
| `{{fire_iso_day}}` | `YYYY-MM-DD` |
| `{{fire_iso_hour}}` | `YYYY-MM-DDTHH` |
| `{{fire_iso_minute}}` | `YYYY-MM-DDTHH:MM` |

The loader enforces these rules:

- An `idempotency_template` must use a fire bucket. Without one every tick would have the same
  key, and all but the first would be dropped as duplicates.
- The finest bucket in the key must hold at most one fire of the cron. `*/15 * * * *` keyed by
  `fire_iso_hour` is refused.
- No two targets, in one schedule or across schedules, may render the same key text. The fix
  is to put `{{schedule_id}}` in one of the templates. The check compares templates, not
  times, so two schedules whose crons never meet are refused too.
- A `session_template` must not use a fire bucket: a session is one agent's work on one shot,
  and a new id per tick would be a new session each time.
- A rendered session id may hold only letters, digits, `_`, `.` and `-`, because it names the
  session's files. Two different agents or shots may not render the same session id.

## Overlap policy

`overlap_policy` says what happens when a tick arrives while its session still has work in
flight. The dispatcher applies it: `skip` records the tick's key as skipped and acknowledges
the message, and `queue` asks the bus to redeliver it after 15 seconds. The policy applies to
events on a `schedule.` topic only. One of those that did not come from a schedule, such as a
`bjorn run` of a recipe, is treated as `skip`. A call held for approval does not count as
work in flight.

The orchestrator learns the policies from the schedules file. It reads the file once at start
(`--schedules`, default `packages/cron-bridge/schedules.json`) and looks a tick's policy up by
its `schedule:<id>` initiator. If the file does not load, the orchestrator says so on stderr,
starts anyway and treats every schedule as `skip`. Restart it after changing a policy.

## Lookback and retry

- A tick evaluates every minute after the last one it finished, and never further back than
  the five-minute lookback.
- A fire whose publish failed is tried again on each tick for up to ten minutes, even after
  the lookback has moved past it. One schedule that keeps failing does not hold up the others.
- Both windows stay under the 15-minute duplicate window of `VFX_EVENTS`, which is what makes
  republishing safe.

## Running the bridge

```sh
pnpm cron-bridge [--schedules <path>] [--interval-ms <ms>] [--once]
```

| Flag | Default | Meaning |
| :--- | :--- | :--- |
| `--schedules <path>` | `packages/cron-bridge/schedules.json` | The schedules file |
| `--interval-ms <ms>` | `15000` | Time between ticks, an integer of 1000 or more |
| `--once` | off | Run one tick and exit |

A relative `--schedules` path is read from the process's working directory, which is the
repository root under pnpm. Unlike the `bjorn` CLI, the bridge does not resolve it against
`INIT_CWD`, and it does not read `BJORN_SCHEDULES`.

`NATS_URL`, or `NATS_PORT` with the default host `127.0.0.1`, says where the bus is. For each
fire the bridge prints `published:` or `already on the bus:` with the schedule id, the key and
the fire time. A failed publish is reported on stderr as `could not publish <schedule id>`.

| Exit code | When |
| :--- | :--- |
| `0` | `--once` finished with every publish accepted, or the bridge was stopped with Ctrl+C or SIGTERM after finishing its tick |
| `1` | `--once` finished and a publish failed |
| `2` | The schedules file does not load, `--interval-ms` is invalid, or NATS is not reachable |

The bridge reads the file once, at start. Restart it after changing `schedules.json`.

## Per-target overrides

A target may add `routing_policy` (`local_only` or `allow_cloud_escalation`) and
`content_flags` (a list of lowercase tokens) next to `show`, `sequence` and `shot`. They apply
to that shot's events only. A target that names no policy gets the recipe's when the entry names
a recipe, and `allow_cloud_escalation` otherwise. See
[Model routing and content flags](routing-and-content-flags.md).

## Running a recipe on a schedule

The `recipe` key makes each tick carry what `bjorn run` would: the [recipe's](recipes.md)
name, its filled instructions, its parameters and its validation rules.

- `path` is relative to the schedules file.
- `show`, `sequence` and `shot` come from each target. Any other parameter goes in
  `recipe.parameters`, a string or a two-integer array per name.
- The entry's `topic`, `target_agent`, `requires_approval` and `auth_scope` must agree with
  the recipe's, and every target's parameters must resolve, or the file does not load.
- Routing joins the target's: `local_only` from either the recipe or the target wins, and the
  content flags are the two lists together.

`pnpm bjorn schedule add` writes such an entry, `schedule list` prints every schedule with
its next fire, and `schedule run-now` publishes a schedule's envelopes for the current minute.
See [The bjorn CLI](bjorn-cli.md#bjorn-schedule).
