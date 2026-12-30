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
    sidecar server, the supervisor, sessions, the bus, schedules, recipes, the `bjorn` CLI
    and the approval gate. The orchestrator runs as one process per shot
    (`pnpm orchestrator`), and `bjorn workers` reports on the sidecars it supervises. The
    end-to-end acceptance tests of Phase 1 pass against the mock. Four real workers are built.
    Phase 2's acceptance test runs the [Blender](blender-worker.md) and
    [OpenUSD](usd-worker.md) workers in one chain over the bus, and Phase 3's runs the
    [ComfyUI worker](comfyui-worker.md) on a fake ComfyUI, both with a scripted model. A real
    model has driven all three too, in runs by hand. No test has a real model in it. The
    [Nuke worker](nuke-worker.md) is built and tested on Nuke Indie 17 only; two recipes,
    `nuke_shot_comp` and `nuke_shot_comp_roto`, run on it in an end-to-end test with a scripted
    model, and a local model has run the first by hand as far as the approval. Houdini has no worker. The
    [roadmap](roadmap.md) says what is built, what is in progress and what is planned.

```mermaid
flowchart LR
  cron["cron bridge<br/>schedules.json"] --> bus
  cli["bjorn CLI<br/>recipes"] --> bus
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
- [FAQ](faq.md)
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

- [The bjorn CLI](bjorn-cli.md)
- [Recipes](recipes.md)
- [Schedules and the cron bridge](schedules.md)
- [Configuration](configuration.md)
- [The mock worker](mock-worker.md)
- [The USD worker](usd-worker.md)
- [The Blender worker](blender-worker.md)
- [The ComfyUI worker](comfyui-worker.md)
- [The Nuke worker](nuke-worker.md)

</div>

<div class="bj-card" markdown>

### Reference and project

- [Contracts](contracts.md)
- [Error codes](error-codes.md)
- [How it compares](how-it-compares.md)
- [Developing](developing.md)

</div>

</div>

## What it is for

Bjorn is for the pipeline work around a shot that happens between artists: checking,
validating, exporting and handing work from one tool to the next, unattended, with a person
approving anything final. It is not built to do the artist's creative work. These are the
cases its design is shaped around, and how far each is built.

| Case | What it looks like | Today |
| :--- | :--- | :--- |
| Unattended work on a schedule | A nightly layout check, an FX cook, an hourly asset validation, a morning slapcomp for dailies: a [schedule](schedules.md) fires and an agent does the work in its own DCC. | <span class="bj-badge bj-badge-progress">Partly built</span> Schedules and [recipes](recipes.md) are built; the layout sweep in Blender and the plate in ComfyUI run in the real thing. The FX cook and the slapcomp do not yet. |
| A handoff from one tool to the next | One agent publishes, the next picks it up, and nobody carries a file across. The chain it aims at is Blender layout, USD assembly, Houdini FX cache, ComfyUI pass, Nuke slapcomp, review. | <span class="bj-badge bj-badge-progress">Partly built</span> Blender layout to the shot's USD stage is built. ComfyUI's plate is published and handed on, to a Nuke recipe that is still to be written. Houdini has no worker. |
| One agent asking another for something | The Nuke agent finds an AOV missing from a render and asks the Houdini agent for it. | <span class="bj-badge bj-badge-planned">Planned</span> The contract for the request is defined; the [architecture page](architecture.md) says what is there. |
| A person signs off before anything final | An export, a queued workflow or a final render on an event marked for approval waits at the [gate](approvals.md). | <span class="bj-badge bj-badge-built">Built</span> From the command line. Discord and Kitsu adapters are planned. |
| A shot that must not leave the building | A shot under NDA or with a content flag runs on local models only, and its preview stays out of outside messages. | <span class="bj-badge bj-badge-built">Built</span> See [model routing and content flags](routing-and-content-flags.md). |
| Failure that does no damage | A crash, an event delivered twice or a worker out of memory leaves no broken workfile and no second publish. | <span class="bj-badge bj-badge-progress">Partly built</span> Checkpoints, rollback, respawn and the write-once publish folder are built and tested. The chaos tests of the full chain are planned. |
| An artist working beside the agents | The artist keeps their own DCC open: they look at what the agents publish, and what they save is what the agents work on next. | <span class="bj-badge bj-badge-progress">Partly built</span> A [saved workfile is opened again](sessions-and-dispatch.md) before the next event. [A panel in Blender](cockpit.md) sends work and shows what the agents do; panels in other DCCs are planned. |

What it is not built for today: an assistant inside an artist's open session, anything before
the shot exists (ingest, creating shots, setting up a show), and running a render farm.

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
tested, with the mock worker and from the [Blender worker](blender-worker.md) to the
[USD worker](usd-worker.md). The [ComfyUI worker](comfyui-worker.md)'s handoff is tested as far
as a mock in Nuke's place. The [roadmap](roadmap.md) has the detail.
