# Concepts

The vocabulary used across these pages, one short definition per term, each with a link to the
page that covers it in full. Read it once before the "How it works" pages, or use it as a
glossary.

## Agents and workers

### Agent

A specialist LLM session that drives exactly one DCC. The agents are named in `agents.json`
(`houdini_agent`, `blender_agent`, `nuke_agent`, `usd_agent`, `comfyui_agent`), and the loader
refuses a config where two agents claim the same DCC. An agent has four tools and no others:
`scene_inspect`, `scene_validate`, `scene_mutate` and `scene_checkpoint`. See
[Model routing and content flags](routing-and-content-flags.md) for its models and
[Sessions and dispatch](sessions-and-dispatch.md) for how its turns run.

### DCC

A digital content creation application. Bjorn knows five kinds: `houdini`, `blender`, `nuke`,
`usd` and `comfyui`. A sixth value, `mock`, exists only on the sidecar side (the `--dcc` flag
and the `dcc` a `scene.open` result reports), for the [mock worker](mock-worker.md). Four of the
five have a worker: [`usd`](usd-worker.md), [`blender`](blender-worker.md),
[`comfyui`](comfyui-worker.md) and [`nuke`](nuke-worker.md). `houdini` is planned; see the
[roadmap](roadmap.md).

### Sidecar (worker)

A long-lived process that holds one scene open and answers a small JSON-RPC 2.0 protocol:
open, inspect, mutate, validate, checkpoint. "Sidecar" and "worker" mean the same process: the
first is the role (it runs beside its agent), the second is the name used in package names and
in the `worker.*` methods. Every sidecar is built on the same server, so locking, replay safety
and the path jail behave the same for every DCC. See [Sidecar protocol](sidecar-protocol.md).

### Session

One Pi Durable session per `durability.session_id`, stored in its own SQLite file. It holds
the agent's conversation and one typed state object, `PiDccAppState`, committed together. The
`bjorn` CLI names a session `pi_sess_<dcc>_<show>_<sequence>_<shot>` by default, which gives
one session per DCC per shot. See [Sessions and dispatch](sessions-and-dispatch.md).

### Lease

The record inside a session's state that says which host process owns it: an owner id
(`hostname:pid`), a heartbeat time and a time to live. A host that finds a live lease held by
another process leaves the session alone and hands the message back to the bus. A lease whose
heartbeat is older than its time to live can be taken over. See
[the lease](sessions-and-dispatch.md#the-lease).

### Orchestrator

The long-running process of the control plane, one per shot. Started with
`pnpm orchestrator --target <show>/<sequence>/<shot>`, it starts the shot's sidecars under a
supervisor, runs the Pi Durable host and the dispatcher, consumes the bus for that shot's
events and approval decisions, and answers `bjorn workers`. See
[the orchestrator process](sessions-and-dispatch.md#the-orchestrator-process).

## Events

### Envelope

The one shape every bus message has, `EventEnvelope v1`. Its field groups are `routing`,
`trace`, `durability`, `pipeline` and `governance`, and only `payload` varies by topic. An
envelope that does not match the contract is never handed to an agent. See
[Event bus](event-bus.md).

### Topic

The NATS subject an envelope is published on: dot-separated tokens such as
`schedule.nuke.dailies_slapcomp` or `workflow.approved`. The first token decides the stream
that stores it. See [Event bus](event-bus.md).

### Trace and hop count

`trace.trace_id` ties together the events, sidecar calls and audit lines of one run, so one
`grep` over the audit log shows its life. `trace.hop_count` counts the
[handoffs](sessions-and-dispatch.md#handoffs) behind an event: each one publishes the next
agent's event with a count one higher. An event whose count is above `trace.max_hops` is
dead-lettered instead of run, which is what stops two agents from handing work back and forth
forever. Agent-to-agent delegation, which is planned, would count a hop the same way. See
[the hop ceiling](event-bus.md#the-hop-ceiling).

### Idempotency key

A string that names one piece of work, carried by every event (`durability.idempotency_key`)
and every sidecar call (`meta.idempotency_key`). Three layers use it: the bus drops a second
publish of the same key inside its duplicate window, the session keeps a ledger of the keys it
has processed, and the sidecar answers a replayed mutation with its first result. See
[Event bus](event-bus.md) and
[the idempotency cache](sidecar-protocol.md#the-idempotency-cache).

### Dead letter

A message that cannot be processed: it is not a valid envelope, it is past its hop ceiling, or
its turn failed on every allowed attempt. The dispatcher copies it to `dlq.<original subject>`
on the `VFX_DLQ` stream, writes a `dlq_routed` audit line, and tells the bus never to deliver
it again. See [dead letters](event-bus.md#dead-letters).

## Scene safety

### Checkpoint and rollback

A checkpoint is a snapshot of the scene that the sidecar can return to, named by a
`checkpoint_ref`. `scene.checkpoint` creates, lists and rolls back to checkpoints, and a
session's state lists the newest ten. The host ends every event that changed the scene on a
checkpoint, and the supervisor rolls a respawned sidecar back to the latest verified one. See
[Sidecar protocol](sidecar-protocol.md) and
[crash recovery](sessions-and-dispatch.md#crash-recovery).

### Approval gate

The rule that an event marked `requires_approval` cannot export, queue a workflow or run a
final render until a person says so, and neither can any later event of its session. The host stores the call instead of sending it, publishes
a request, and runs the call once when the approval that `bjorn approve` publishes reaches
it. See
[Approvals](approvals.md).

### Path map and allowed roots

`path_map.json` maps logical roots (`shows`, as in `shows://TEST_SHOW/sq010/sh010`) to the
mount of each platform. The allowed roots are the folders a sidecar may touch: its `--allowed-root` flags
plus its scratch directory. A path outside them is refused, and a path under `/publish/` that
already exists is never written again. See [Security](security.md).

### Audit log

An append-only JSONL file, `audit.jsonl`, rotated daily; the orchestrator writes it in `logs/`
unless told otherwise. Every sidecar call, rollback,
escalation, approval step, respawn and dead letter is one line, redacted for secrets and
checked against its contract before it is written. See [the audit log](security.md#audit-log).

## Tasks

### Recipe

A named, parameterised task in YAML under `recipes/`: the agent it is for, the topic it is
published on, its parameters, the instructions the agent receives, the validation rules and
its governance. `bjorn run --recipe` compiles a recipe into one envelope, and a schedule can
run the same recipe on a timer. See [Recipes](recipes.md).

### Schedule

An entry in `schedules.json`: a cron expression in a timezone, a topic, an agent, an overlap
policy and the shots it runs for. The cron bridge publishes one envelope per shot per fire,
built from the scheduled fire time and never from the clock, so a restart publishes the same
envelopes again and the bus drops them. See [Schedules and the cron bridge](schedules.md).

## Governance

### Routing policy and content flags

`governance.routing_policy` is `local_only` or `allow_cloud_escalation`.
`governance.content_flags` is a list of lowercase tokens such as `nudity`, `gore` or
`talent_nda`. Any flag makes the effective policy `local_only`, whatever the envelope says,
and a `local_only` event is never sent to a cloud model. The flags in the shot's own
`shot.json` count too, and a shot whose file does not say which apply is `local_only`. An event
restricted by its own envelope restricts every later event of its session. See
[Model routing and content flags](routing-and-content-flags.md).
