# Architecture

The layers of Bjorn, the two planes they communicate on, the package that implements each
layer, and the invariants every phase of the build has to keep. The design is section 2 of the
[architecture spec](https://github.com/byvfx/bjorn/blob/main/docs/ARCHITECTURE_SPEC.md); this
page describes it as it stands in the code.

## The layers

| Layer | What it does |
| :--- | :--- |
| Cron bridge | Reads `schedules.json`, works out which schedules fired, and publishes one envelope per shot. It keeps no state that matters: a restart publishes the last five minutes again and the bus drops the repeats. |
| Event bus | NATS JetStream with three streams. It stores every envelope, drops duplicate publishes by `Nats-Msg-Id`, redelivers unacknowledged messages and holds the dead letters. |
| Dispatcher | Takes each delivered message, checks the envelope and its hop count, lets one message per session run at a time, and acknowledges, retries or dead-letters it. |
| Pi Durable host | Owns the agent sessions. It opens the session an event names, takes its lease, runs the agent's turn, and commits the session's typed state with the turn. |
| Sidecar supervisor | Owns the sidecar processes: spawn, health check, respawn with backoff, restore the last checkpoint, reap on shutdown. |
| Sidecar workers | One process per session: one per DCC per shot, and one more for each extra session. Each holds a scene open and answers the same JSON-RPC 2.0 methods. |
| Approval gate | Part of the host. On an event marked `requires_approval`, it holds the calls that export, queue a workflow or render for final until a person approves them over the bus. |

## The flow of one event

```mermaid
flowchart LR
  cron[Cron bridge] -->|envelope| events[(VFX_EVENTS)]
  cli[bjorn CLI] -->|"bjorn run"| events
  events --> disp[Dispatcher]
  disp --> host[Pi Durable host]
  host --> session[Agent session]
  session -->|"JSON-RPC 2.0, NDJSON"| sidecar[Sidecar worker]
  sup[Sidecar supervisor] -.->|"spawn, ping, respawn"| sidecar
  host -->|"gated call: approval_requested"| approvals[(VFX_APPROVALS)]
  cli -->|"bjorn approve or reject"| approvals
  approvals -->|decision| disp
  disp -->|"cannot be processed"| dlq[(VFX_DLQ)]
```

A schedule or a `bjorn run` puts an envelope on `VFX_EVENTS`. The dispatcher hands it to the
host, which runs one turn of the agent the envelope names. The agent reads and changes its
scene through its own sidecar. A call that needs approval is stored instead of sent, and a
request goes to `VFX_APPROVALS`; the decision comes back through the same dispatcher and the
stored call runs or is dropped. Everything after the bus runs inside one orchestrator process
per shot (see [the orchestrator process](#the-orchestrator-process) below).

## What is built and what is planned

The whole system as it stands. A box with a dashed, faded outline is designed and not built;
the [roadmap](roadmap.md) has the phase each one belongs to.

```mermaid
flowchart TB
  cockpit["Cockpit<br/>(panel in Blender)"] -->|"runs bjorn"| cli[bjorn CLI]
  cron[Cron bridge] --> bus
  cli --> bus[("Event bus, NATS JetStream<br/>events, approvals, dead letters")]

  subgraph orch [Orchestrator, one process per shot]
    direction LR
    disp[Dispatcher] --> host["Pi Durable host<br/>agent sessions, approval gate"]
    sup[Sidecar supervisor]
  end
  bus --> orch

  subgraph workers [Sidecar workers, one per agent per shot]
    direction LR
    blender[Blender] ~~~ usd[USD] ~~~ mock[Mock] ~~~ comfy[ComfyUI] ~~~ nuke[Nuke] ~~~ houdini[Houdini]:::planned
  end
  orch -->|"JSON-RPC 2.0; spawn, ping, respawn"| workers

  subgraph later [Planned beyond the workers]
    direction LR
    a2a[Agent-to-agent tasks]:::planned ~~~ seq[One process for a whole sequence]:::planned ~~~ chain[The five-worker nightly chain]:::planned
  end
  workers ~~~ later

  classDef planned stroke-dasharray: 6 4,opacity:0.5
```

The cockpit holds no connection to the bus: it runs the `bjorn` command, which publishes
for it, and reads the orchestrator's audit log (not drawn) for its activity. The host makes
the JSON-RPC calls to a worker; the supervisor starts, pings and restarts it. The mock worker is the
in-memory stand-in the tests run against.

## Two communication planes

Vertical control of a DCC and horizontal coordination between agents are kept apart, so each
agent stays small and sees only its own tool.

| Plane | Between | Protocol | Used for |
| :--- | :--- | :--- | :--- |
| Vertical | An agent and its own sidecar | JSON-RPC 2.0 over NDJSON, on a Unix socket or loopback TCP | Bounded scene reads, atomic batch edits, validation, checkpoint and rollback. See [Sidecar protocol](sidecar-protocol.md). |
| Horizontal, asynchronous | Publishers and the sessions that receive | `EventEnvelope v1` on NATS JetStream | Scheduled triggers, recipe runs, approval requests and decisions. See [Event bus](event-bus.md). |
| Horizontal, stateful | Agent to agent | An envelope with `routing.mode: "a2a_task"` | A targeted request from one agent to another. <span class="bj-badge bj-badge-planned">Planned</span> |

No agent ever connects to another agent's sidecar. The supervisor gives each sidecar its own
endpoint, and the host only ever uses the endpoint of the DCC a session belongs to.

!!! note "Planned"
    Agent-to-agent delegation is designed but not built. The contracts define the `a2a_task`
    mode, its payload and its five task states, and `VFX_EVENTS` takes `a2a.>` subjects. The
    host treats an incoming `a2a_task` event as an escalation trigger (`a2a_negotiation`).
    An agent's finished export does reach the next agent, as a
    [handoff](sessions-and-dispatch.md#handoffs) the host publishes; a task one agent
    delegates to another does not.

## Which package implements what

| Layer | Path | Language | Status |
| :--- | :--- | :--- | :--- |
| Wire contracts | `packages/contracts` | JSON Schema, TypeScript, Python | <span class="bj-badge bj-badge-built">Built</span> |
| Cron bridge | `packages/cron-bridge` | TypeScript | <span class="bj-badge bj-badge-built">Built</span> |
| Event bus | `infra/docker-compose.yml`, `infra/nats/` | NATS 2.15, config as JSON | <span class="bj-badge bj-badge-built">Built</span> |
| Dispatcher, bus consumer | `packages/orchestrator/src/dispatcher.ts`, `bus.ts` | TypeScript | <span class="bj-badge bj-badge-built">Built</span> |
| Pi Durable host, approval gate | `packages/orchestrator/src/pi_host.ts`, `approvals.ts` | TypeScript | <span class="bj-badge bj-badge-built">Built</span> |
| Model routing, compaction | `packages/orchestrator/src/llm_routing.ts`, `compaction.ts` | TypeScript | <span class="bj-badge bj-badge-built">Built</span> |
| Supervisor, sidecar client | `packages/orchestrator/src/supervisor.ts`, `sidecar_client.ts` | TypeScript | <span class="bj-badge bj-badge-built">Built</span> |
| Path map, audit log, redaction | `packages/orchestrator/src/path_map.ts`, `audit_log.ts`, `redact.ts` | TypeScript | <span class="bj-badge bj-badge-built">Built</span> |
| `bjorn` CLI | `packages/cli` | TypeScript | <span class="bj-badge bj-badge-built">Built</span> |
| Common sidecar server | `packages/sidecars/common-py` | Python | <span class="bj-badge bj-badge-built">Built</span> |
| Mock worker | `packages/sidecars/mock-worker` | Python | <span class="bj-badge bj-badge-built">Built</span> |
| Orchestrator entry point, worker control | `packages/orchestrator/src/main.ts`, `orchestrator.ts`, `control.ts` | TypeScript | <span class="bj-badge bj-badge-built">Built</span> |
| USD worker | `packages/sidecars/usd-worker` | Python | <span class="bj-badge bj-badge-built">Built</span> |
| Blender worker | `packages/sidecars/blender-worker` | Python, inside Blender | <span class="bj-badge bj-badge-built">Built</span> |
| Cockpit (the panel in Blender) | `packages/cockpit/blender` | Python, inside Blender | <span class="bj-badge bj-badge-built">Built</span> |
| ComfyUI worker | `packages/sidecars/comfyui-worker` | Python, beside a ComfyUI it starts | <span class="bj-badge bj-badge-built">Built</span> |
| Nuke worker | `packages/sidecars/nuke-worker` | Python, inside Nuke | <span class="bj-badge bj-badge-built">Built</span> |
| Houdini worker | `packages/sidecars/` | Python | <span class="bj-badge bj-badge-planned">Planned</span> |

The control plane is TypeScript because Pi Durable is, and it shares `packages/contracts` with
the cron bridge and the CLI. The sidecars are Python because Houdini, Blender and Nuke embed
Python.

## The orchestrator process

Three programs run today: the cron bridge (`pnpm cron-bridge`), the CLI (`pnpm bjorn`) and
the orchestrator (`pnpm orchestrator --target <show>/<sequence>/<shot>`). One orchestrator
process serves one shot. It holds the layers from the dispatcher down:

- It starts a sidecar for each agent in `agents.json` under one supervisor. A sidecar that
  cannot start is reported and left out; if none starts, the orchestrator does not start.
- It runs the Pi Durable host and one dispatcher, fed by two durable consumers of its own:
  one on `VFX_EVENTS` and one on the decisions on `VFX_APPROVALS`.
- A subject names no shot, so every orchestrator receives every event. It acknowledges an
  event for another shot without running or recording it.
- It answers `bjorn workers status`, `ping` and `restart` over core NATS request/reply,
  with no stream behind it. See [Event bus](event-bus.md#worker-control-requests).
- The first SIGINT or SIGTERM stops it cleanly: the consumers stop, the messages under way
  finish, the sessions close and the sidecars are reaped.

[Sessions and dispatch](sessions-and-dispatch.md#the-orchestrator-process) has the detail, and
[The bjorn CLI](bjorn-cli.md) has the syntax of `bjorn workers`.

!!! note "Planned"
    One process for a whole sequence is recorded as later work (ADR-026). Most tests of
    what is here run against the [mock worker](mock-worker.md), the end-to-end acceptance
    tests of Phase 1 included. Phase 2's acceptance test runs the [USD worker](usd-worker.md)
    and the [Blender worker](blender-worker.md) in one chain, and Phase 3's the
    [ComfyUI worker](comfyui-worker.md) on a fake ComfyUI. The [Nuke worker](nuke-worker.md)
    is built and has no acceptance test yet. The Houdini worker, also Phase 4's, is not
    built.

## Core invariants

These are the rules of section 1 of the spec. A change that breaks one is a bug, whatever
phase it lands in.

- **One owner per session.** A session's store has no cross-process lock, so the dispatcher
  runs one message per session at a time and the host holds a
  [lease](sessions-and-dispatch.md#the-lease) on each session it opens.
- **Every mutating call and every event is idempotent.** Each carries an `idempotency_key`.
  A replayed call answers with its first result, and a replayed event is acknowledged without
  running.
- **Every agent-to-agent dispatch counts a hop.** A handoff publishes the next agent's event
  with a `hop_count` one higher, and an event with `hop_count` above `max_hops` is
  dead-lettered. Agent-to-agent delegation, which is planned, would count a hop the same way.
- **Every mutation has a checkpoint behind it.** A scene change is backed by a `checkpoint_ref`
  that a rollback can return to. The mock worker refuses a mutation with `auto_checkpoint`
  off when no checkpoint exists.
- **No agent touches another DCC's sidecar.** Collaboration between DCCs goes through the bus.
- **Paths and secrets are fenced.** Sidecars are jailed to their allowed roots, `/publish/` is
  write-once, a Unix socket is mode 0600 and loopback TCP needs a token. The rule is that no
  key or token is written to session state, an envelope, a checkpoint or a log line; the code
  enforces it on audit lines, which are redacted. See [Security](security.md).
- **Everything is audited.** Every sidecar call, rollback, approval step and dead letter is a
  line in the [audit log](security.md#audit-log).
- **Flagged shots stay local.** An event with any content flag, its own or its shot's, or with
  `local_only` routing, is never sent to a cloud model, and its preview is never attached to a message for an
  outside service. The same then holds for every later event of its session. See
  [Model routing and content flags](routing-and-content-flags.md).
