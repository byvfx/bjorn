---
title: Home
template: home.html
hide:
  - toc
---

**Bjorn** is built to run one specialist AI agent per DCC: Houdini, Blender, Nuke, OpenUSD and
ComfyUI. Each agent owns one persistent sidecar worker and talks to it over JSON-RPC 2.0. The
agents never touch each other's tools: work reaches each one as an event on a NATS JetStream
bus, and on an event marked for approval, anything that exports, queues a workflow or renders
for final waits for a person to approve it.

!!! note "Where it stands"

    The parts of the control plane are built and tested against a mock worker: contracts, the
    sidecar server, the supervisor, sessions, the bus, schedules, recipes, the `harness` CLI
    and the approval gate. The orchestrator runs as one process per shot
    (`pnpm orchestrator`), and `harness workers` reports on the sidecars it supervises. The
    end-to-end acceptance tests of Phase 1 pass against the mock. Two real workers are built,
    for OpenUSD and for Blender, and Phase 2's acceptance test runs them in one chain over
    the bus with a scripted model. No real model has driven them yet, and Houdini, Nuke and
    ComfyUI have no worker. The
    [roadmap](roadmap.md) says what is built, what is in progress and what is planned.

```mermaid
flowchart LR
  cron["cron bridge<br/>schedules.json"] --> bus
  cli["harness CLI<br/>recipes"] --> bus
  bus(["NATS JetStream<br/>events · approvals · dead letters"]) --> host
  subgraph host ["Pi Durable host"]
    direction TB
    disp["dispatcher"] --> sess["one session per DCC, per shot"]
  end
  sess -->|"JSON-RPC 2.0"| side["sidecar worker<br/>checkpoint · mutate · validate"]
  sess -. "gated call held" .-> gate{{"approval gate"}}
  gate -. "approved" .-> sess
  person(["a person"]) --> gate
```

<div class="bj-cards" markdown>

<div class="bj-card" markdown>

### Start here

- [Overview](overview.md)
- [Getting started](getting-started.md)
- [Concepts](concepts.md)
- [Roadmap](roadmap.md)

</div>

<div class="bj-card" markdown>

### How it works

- [Architecture](architecture.md)
- [Sidecar protocol](sidecar-protocol.md)
- [Event bus](event-bus.md)
- [Sessions and dispatch](sessions-and-dispatch.md)
- [Approvals](approvals.md)
- [Model routing and content flags](routing-and-content-flags.md)
- [Security](security.md)

</div>

<div class="bj-card" markdown>

### Run it

- [The harness CLI](harness-cli.md)
- [Recipes](recipes.md)
- [Schedules and the cron bridge](schedules.md)
- [Configuration](configuration.md)
- [The mock worker](mock-worker.md)
- [The USD worker](usd-worker.md)

</div>

<div class="bj-card" markdown>

### Reference and project

- [Contracts](contracts.md)
- [Error codes](error-codes.md)
- [How it compares](how-it-compares.md)
- [Developing](developing.md)

</div>

</div>

## What it holds to

These rules come from the [architecture spec](https://github.com/byvfx/bjorn/blob/main/docs/ARCHITECTURE_SPEC.md)
and every phase keeps them.

| Rule | What it means |
| :--- | :--- |
| A checkpoint before every mutation | A scene or workflow is never changed without a verified checkpoint to roll back to. |
| A person on the gate | On an event marked `requires_approval`, a gated call (an export, a queued workflow, a final render) is held until someone approves it. |
| Every mutation is idempotent | A replayed call answers with its first result and a replayed event is not run again. |
| One owner per session | A session has a single-owner lease: one host drives a scene at a time. |
| No agent touches another's sidecar | An agent has one worker, its own. Work crosses between agents only as events on the bus. |
| Loops stop | An event carries a hop count and a ceiling, and one past its ceiling is dead-lettered. |
| Restricted shots stay local | A shot with a content flag never reaches a cloud model, and its preview is left out of webhook messages. |
| Everything is on the record | Calls, rollbacks, approvals and dead letters each append a line to the audit log. |

Not all of this is exercised end to end yet. A handoff from one agent to the next is built and
tested with the mock worker standing in for both DCCs; of the real DCC workers only the
[USD worker](usd-worker.md) is built. The
[roadmap](roadmap.md) has the detail.
