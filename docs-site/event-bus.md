# Event bus

The horizontal plane: the envelope every message uses, the three JetStream streams and their
settings, subjects, deduplication, the consumer settings, dead letters, the hop ceiling and
the request/reply subjects `harness workers` uses.
The envelope's source is
[`event_envelope.v1.json`](https://github.com/byvfx/bjorn/blob/main/packages/contracts/event_envelope.v1.json),
the stream settings are the files in
[`infra/nats/`](https://github.com/byvfx/bjorn/tree/main/infra/nats), and the consumer side is
[`bus.ts`](https://github.com/byvfx/bjorn/blob/main/packages/orchestrator/src/bus.ts).

## The envelope

Every event on the bus is one `EventEnvelope v1`. This one is a schedule firing for a
content-flagged shot, taken from a contract fixture (the fixture spells `source_agent` as
`cron-bridge`; the bridge itself sends `cron_bridge`):

```json
{
  "spec_version": "1.0",
  "event_id": "evt_01JFXA0000000000000000000A",
  "topic": "schedule.houdini.fx_cook",
  "timestamp": "2026-12-06T02:00:00-08:00",
  "routing": { "source_agent": "cron-bridge", "target_agent": "houdini_agent", "mode": "pubsub" },
  "trace": { "trace_id": "trc_nightly_houdini_fx_cache_20261206", "hop_count": 0, "max_hops": 5 },
  "durability": {
    "idempotency_key": "sh010:fx_cook:2026-12-06",
    "session_id": "pi_sess_houdini_sh010",
    "attempt": 1,
    "max_attempts": 3,
    "backoff_ms": 5000,
    "ttl_sec": 3600
  },
  "pipeline": { "show": "TEST_SHOW", "sequence": "sq010", "shot": "sh010" },
  "governance": {
    "initiator": "schedule:nightly_houdini_fx_cache",
    "auth_scope": ["houdini:cook", "usd:cache_publish"],
    "requires_approval": false,
    "routing_policy": "local_only",
    "content_flags": ["gore", "talent_nda"]
  },
  "payload": {}
}
```

| Group | Required fields | Optional fields | What it is for |
| :--- | :--- | :--- | :--- |
| top level | `spec_version` (`"1.0"`), `event_id`, `topic`, `timestamp` | | Identity. `topic` is the subject it is published on. `timestamp` is RFC 3339 with an explicit offset. |
| `routing` | `source_agent`, `mode` (`pubsub` or `a2a_task`) | `target_agent`, `reply_to` | Who sent it and which agent it is for. |
| `trace` | `trace_id`, `hop_count`, `max_hops` | `parent_event_id` | Ties a run together and bounds its length. |
| `durability` | `idempotency_key`, `session_id`, `attempt`, `max_attempts`, `backoff_ms`, `ttl_sec` | | Replay safety, the session it belongs to, and its retry budget. |
| `pipeline` | `show`, `sequence`, `shot` | `department`, `workfile`, `checkpoint_ref` | The shot it is about. |
| `governance` | `initiator`, `auth_scope`, `requires_approval`, `routing_policy`, `content_flags` | | Who started it and what it is allowed to do. See [Approvals](approvals.md) and [Model routing and content flags](routing-and-content-flags.md). |
| `payload` | | | An open JSON object. The only part that varies by topic. |

Every object is closed: an unknown field makes the envelope invalid. An optional field is left
out, never `null`. Two kinds of envelope have a fixed payload:

- With `routing.mode: "a2a_task"` the payload is an A2A task: `task_id`, `state`, `goal`,
  `constraints`, `reply_subject`, `result_artifact_uri`.
- On `workflow.approval_requested`, `workflow.approved` and `workflow.rejected` the payload is
  the approval payload described in [Approvals](approvals.md), and a decision must name who
  decided in `decision_by`.

`governance.auth_scope` is given to the agent in its pinned instructions with "act only within
it". Nothing in the host checks a tool call against it yet.

## Streams

Three streams, each defined by a JSON file in the JetStream API's own format (durations in
nanoseconds). All three use file storage, `limits` retention and discard the oldest message
first.

| Stream | Subjects | Kept for | Duplicate window |
| :--- | :--- | :--- | :--- |
| `VFX_EVENTS` | `schedule.>`, `houdini.>`, `blender.>`, `nuke.>`, `usd.>`, `comfyui.>`, `a2a.>` | 7 days | 15 minutes |
| `VFX_APPROVALS` | `workflow.approval_requested`, `workflow.approved`, `workflow.rejected` | 7 days | 15 minutes |
| `VFX_DLQ` | `dlq.>` | 30 days | 2 minutes (the server default) |

A subject is dot-separated tokens of letters, digits, `_` and `-`, with no wildcards. A topic
that no stream takes is refused at publish time: every publisher in the repo names the stream
it expects, so a message cannot land in the wrong one.

`pnpm bus:up` starts NATS 2.15 in Docker with JetStream on, listening on loopback only, and
then runs a one-shot `nats-init` container that creates each stream or brings an existing one
in line with its file. `pnpm bus:down` stops it. `NATS_PORT` and `NATS_MONITOR_PORT` move the
two ports. See [Getting started](getting-started.md).

## Who publishes

| Publisher | Stream | `routing.source_agent` | `governance.initiator` |
| :--- | :--- | :--- | :--- |
| The [cron bridge](schedules.md), one envelope per shot per fire | `VFX_EVENTS` | `cron_bridge` | `schedule:<schedule id>` |
| [`harness run`](harness-cli.md) and `harness schedule run-now` | `VFX_EVENTS` | `harness_cli`, or `cron_bridge` for `run-now` | `cli:<user>`, or `schedule:<schedule id>` |
| The host, when a call is held | `VFX_APPROVALS` | the agent that asked | the event's own initiator |
| The host, for each [handoff](sessions-and-dispatch.md#handoffs) of an agent whose event completed with an exported file | `VFX_EVENTS` | the agent whose event finished | the finished event's initiator |
| `harness approve` and `harness reject` | `VFX_APPROVALS` | `harness_cli` | `cli:<user>` |

An agent has no tool that puts an envelope on the bus. A domain event such as
`blender.layout.published` is published by the host, as a handoff that `agents.json` sets.

## Deduplication

Every envelope is published with its `durability.idempotency_key` as the `Nats-Msg-Id` header
(a dead letter gets an id of its own, below). JetStream drops a second publish with the same id inside the stream's duplicate window and
reports it as a duplicate, which is what lets the cron bridge publish its last five minutes
again after a restart. The window is 15 minutes because it must stay above that five-minute
lookback and above the ten minutes for which the bridge retries a failed publish; JetStream's
default is two minutes.

Past the window, the session's own ledger takes over: the dispatcher acknowledges an event
whose key is already in the session's `processed_keys` without running it. See
[Sessions and dispatch](sessions-and-dispatch.md).

## Consumer settings

The dispatcher reads a stream through a durable pull consumer. Each
[orchestrator process](sessions-and-dispatch.md#the-orchestrator-process) serves one shot and
has two consumers of its own, `orchestrator_<show>_<sequence>_<shot>_<hash>_events` on
`VFX_EVENTS` and the same name ending in `_decisions` on `VFX_APPROVALS`. The hash is taken
over the three names, so `a_b/c/d` and `a/b_c/d` do not share a consumer. The consumer's settings are passed
in by its caller, and the ones the orchestrator passes are
`infra/nats/consumer-defaults.json`:

| Setting | Value | Why |
| :--- | :--- | :--- |
| `ack_policy` | `explicit` | A message is done only when the dispatcher says so. |
| `ack_wait` | 120 seconds | An unacknowledged message is redelivered after this. |
| `max_deliver` | 250 | A backstop. The dispatcher counts an event's failed tries itself and dead-letters a message on its last delivery ([Sessions and dispatch](sessions-and-dispatch.md#handed-back-is-not-failed)). |

`consumeEvents` creates the consumer, or updates an existing one so a change to the file takes
effect, and hands up to five messages at a time to the dispatcher (five is the default). Two
messages for the same session are not run together: the dispatcher hands the second back.

A turn can take longer than `ack_wait`. Every `worker.progress` notification from the sidecar
calls `working()` on the bus message, which restarts its acknowledgement timer, so a long cook
is not redelivered while it is still reporting.

Before the turn, while a session is prepared (its sidecar started, its workfile opened, an
earlier owner's work recovered), the dispatcher calls `working()` on a timer, four times
within `ack_wait`. Each of those steps ends within the wait, and together they need not.
A message that is delivered again under its own event all the same (a model request with
no sidecar call can outlast the wait) is handed back as busy, which is not a failed try.

The same function consumes `VFX_APPROVALS` when given that stream and a filter for
`workflow.approved` and `workflow.rejected`, which is how a decision reaches a held call.

A subject names no shot, so every orchestrator's consumer is delivered every event. An
orchestrator acknowledges an event whose `pipeline` names another shot without running or
recording it, since that shot's own orchestrator gets it too. A message that is not a valid
envelope still goes to the dispatcher, which dead-letters it. If one of an orchestrator's two
consumers fails, the other is stopped and the process exits: a shot is not half served.

!!! note "Open question"
    A shot's consumers are created the first time its orchestrator starts, and a new one
    replays what `VFX_EVENTS` holds, up to seven days. That runs an event published before the
    orchestrator first started, and it also dead-letters again any invalid message in that
    history. Nothing expires an event by `ttl_sec`. HANDOFF.md records the replay policy as
    undecided.

## Dead letters

A message goes to the dead-letter stream for one of four reasons, recorded as `data.reason`
in a `dlq_routed` audit line:

| Reason | When |
| :--- | :--- |
| `invalid_envelope` | The message is not JSON or does not match `EventEnvelope v1`. |
| `max_hops_exceeded` | `trace.hop_count` is above `trace.max_hops`. |
| `max_attempts_exceeded` | The turn failed and the attempt count has reached `durability.max_attempts`. |
| `max_deliveries_exceeded` | The message is on the bus's last delivery (`max_deliver`) and would have been handed back or retried once more. |

The dead letter is published to `dlq.<original subject>` on `VFX_DLQ` as the exact bytes that
arrived, so a TD reads the event as it was sent. The reason is in the audit line, not in the
message. The original is then terminated on its stream, which stops redelivery. A message
dead-lettered twice (its termination lost, then redelivered) is one dead letter: the publish
id is a hash of the subject and the bytes.

If `VFX_DLQ` cannot be reached, nothing is terminated. The message is handed back to the bus
with a five-second delay and tried again.

## The hop ceiling

The first thing the dispatcher checks on a valid envelope is `trace.hop_count > trace.max_hops`.
Such an envelope is schema-valid on purpose, so the dispatcher can read it and dead-letter it
with both numbers in the audit line. An event at exactly `max_hops` still runs.

The cron bridge and `harness run` publish with `hop_count: 0` and `max_hops: 5`, and an
approval request or decision carries the counts of the event it belongs to. A tool's request,
which belongs to no event, has `0` and `5` too. A
[handoff](sessions-and-dispatch.md#handoffs) carries its finished event's `max_hops` and one
more than its `hop_count`, so a chain of handoffs that loops is dead-lettered at the ceiling.

!!! note "Planned"
    The `a2a_task` dispatch, where one agent delegates a task to another, is not built and
    would count a hop the same way.

## Worker control requests

`harness workers` uses the same NATS server and none of its streams. It is core NATS
request/reply on `harness.control.workers.<verb>`, where the verb is `status`, `ping` or
`restart`. Nothing stores these messages, and they are not envelopes: the request is a
`WorkersRequest` and each reply a `WorkersReply`, both from the `harness_control.v1` contract.

- Every running orchestrator subscribes to `harness.control.workers.*`.
- A request may name a `target` (show, sequence, shot), a `dcc` and a `session_id`. `restart`
  must name the target and the DCC, and the session too when the DCC has several sidecars.
- Every orchestrator that serves the target answers with one reply, and any orchestrator
  answers when no target is named. One that serves another shot stays silent, so the CLI
  collects replies for a short time instead of waiting for a fixed number.
- A reply carries the orchestrator's id (`<host>:<pid>`), its target, and either `workers` or
  an `error`. An error uses `-32602` (`INVALID_PARAMS`) or `-32603` (`INTERNAL_ERROR`) with
  the reason in `data.detail`: `VERB_MISMATCH`, `NO_SUCH_WORKER`, `AMBIGUOUS_WORKER`,
  `RESTART_FAILED` or `SHUTTING_DOWN`.
- A request that is not a valid `WorkersRequest` is not answered.

The command's syntax and output are in [The harness CLI](harness-cli.md), and the shapes are
in [Contracts](contracts.md).
