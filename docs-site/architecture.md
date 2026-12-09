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
| Sidecar workers | One process per DCC per shot. Each holds a scene open and answers the same JSON-RPC 2.0 methods. |
| Approval gate | Part of the host. On an event marked `requires_approval`, it holds the calls that export, queue a workflow or render for final until a person approves them over the bus. |

## The flow of one event

```mermaid
flowchart LR
  cron[Cron bridge] -->|envelope| events[(VFX_EVENTS)]
  cli[harness CLI] -->|"harness run"| events
  events --> disp[Dispatcher]
  disp --> host[Pi Durable host]
  host --> session[Agent session]
  session -->|"JSON-RPC 2.0, NDJSON"| sidecar[Sidecar worker]
  sup[Sidecar supervisor] -.->|"spawn, ping, respawn"| sidecar
  host -->|"gated call: approval_requested"| approvals[(VFX_APPROVALS)]
  cli -->|"harness approve or reject"| approvals
  approvals -->|decision| disp
  disp -->|"cannot be processed"| dlq[(VFX_DLQ)]
```

A schedule or a `harness run` puts an envelope on `VFX_EVENTS`. The dispatcher hands it to the
host, which runs one turn of the agent the envelope names. The agent reads and changes its
scene through its own sidecar. A call that needs approval is stored instead of sent, and a
request goes to `VFX_APPROVALS`; the decision comes back through the same dispatcher and the
stored call runs or is dropped. Everything after the bus runs only in tests today: the
orchestrator has no entry point yet (see the note under the package table below).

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
    Agents have no tool that publishes an event, so nothing yet sends one agent's work to
    another or increments `trace.hop_count`.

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
| `harness` CLI | `packages/cli` | TypeScript | <span class="bj-badge bj-badge-built">Built</span> |
| Common sidecar server | `packages/sidecars/common-py` | Python | <span class="bj-badge bj-badge-built">Built</span> |
| Mock worker | `packages/sidecars/mock-worker` | Python | <span class="bj-badge bj-badge-built">Built</span> |
| Orchestrator entry point | `packages/orchestrator` | TypeScript | <span class="bj-badge bj-badge-progress">In progress</span> |
| Houdini, Blender, Nuke, USD, ComfyUI workers | `packages/sidecars/` | Python | <span class="bj-badge bj-badge-planned">Planned</span> |

The control plane is TypeScript because Pi Durable is, and it shares `packages/contracts` with
the cron bridge and the CLI. The sidecars are Python because Houdini, Blender and Nuke embed
Python.

!!! note "In progress"
    The orchestrator has no long-running entry point yet. The dispatcher, the host, the
    supervisor and the bus consumer are libraries, exercised by tests against the
    [mock worker](mock-worker.md) and a live NATS server. The cron bridge (`pnpm cron-bridge`)
    and the CLI (`pnpm harness`) are the two programs that run today. The CLI's
    `harness workers` command waits on the same entry point.

## Core invariants

These are the rules of section 1 of the spec. A change that breaks one is a bug, whatever
phase it lands in.

- **One owner per session.** A session's store has no cross-process lock, so the dispatcher
  runs one message per session at a time and the host holds a
  [lease](sessions-and-dispatch.md#the-lease) on each session it opens.
- **Every mutating call and every event is idempotent.** Each carries an `idempotency_key`.
  A replayed call answers with its first result, and a replayed event is acknowledged without
  running.
- **Every agent-to-agent dispatch counts a hop.** An event with `hop_count` above `max_hops`
  is dead-lettered. The check is built; the dispatch that increments the count comes with
  agent-to-agent delegation.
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
- **Flagged shots stay local.** An event with any content flag, or with `local_only` routing,
  is never sent to a cloud model, and its preview is never attached to a message for an
  outside service. See [Model routing and content flags](routing-and-content-flags.md).
