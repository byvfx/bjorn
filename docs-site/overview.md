# Overview

What Bjorn is, the problem it is shaped around, how its parts fit, and what exists today. The
other pages go into each part; this one is the tour.

## What it is

Bjorn is a harness for running AI agents inside a VFX pipeline. Its design gives each DCC its own
specialist agent (`houdini_agent`, `blender_agent`, `nuke_agent`, `usd_agent`, `comfyui_agent`),
keeps a long-lived worker process open for each one, and coordinates the agents over a durable
event bus. It is the plumbing around the agents: scheduling, sessions, retries, rollback,
approvals, routing and the audit trail.

It is not a model, a DCC plugin with a chat box, or a render farm manager.

## The problem it is shaped around

An agent that can call `hou.node(...)` is easy to build. An agent that can be left running on a
shot overnight is not, because of what goes wrong:

| What goes wrong | What Bjorn does about it |
| :--- | :--- |
| A call half-finishes and the scene is left broken | Every mutation is a batch behind a [checkpoint](concepts.md). A failed batch is to leave the scene as it was (the mock worker's does), and a respawned worker is rolled back to the checkpoint. |
| An event is delivered twice | Every mutating call and event carries an idempotency key. A replayed call gets its first result back, and a replayed event is not run again. |
| The host or the DCC crashes mid-task | State is committed with each turn, the [supervisor](sessions-and-dispatch.md) respawns the worker, and the bus redelivers. |
| Two agents ping-pong forever | Every event carries a hop count and a ceiling. Each [handoff](sessions-and-dispatch.md#handoffs) adds one to the count, and an event past its ceiling goes to the [dead-letter stream](event-bus.md#the-hop-ceiling). |
| An agent publishes something nobody looked at | On an event marked `requires_approval`, gated calls are [held for a person](approvals.md). |
| An NDA shot ends up in a cloud API | A content flag forces [local models only](routing-and-content-flags.md). |
| A path outside the show gets written | Workers are [jailed](security.md) to allowed roots, and `/publish/` is write-once. |
| Nobody can say what happened last night | Every call, rollback and decision is a line in the [audit log](security.md). |

## How the parts fit

There are two planes, kept apart on purpose.

**Vertical: an agent and its own worker.** A sidecar is a headless DCC process
(or, for ComfyUI, an adapter in front of its HTTP API) that speaks one small
[JSON-RPC 2.0 protocol](sidecar-protocol.md): open a scene, inspect it, mutate it in a batch,
validate it, checkpoint it. Every sidecar answers the same methods with the same
[error codes](error-codes.md), so the control plane does not need to know which DCC it is
talking to. Four are built, for OpenUSD, Blender, ComfyUI and Nuke, beside the mock worker the
tests use. Houdini's is planned.

**Horizontal: agent to agent.** Agents never call each other's workers. In the design, one
publishes an event (`blender.layout.published`) and another subscribes to it. Every message on
the [bus](event-bus.md) is one envelope shape, carrying its trace, its retry budget, the shot it
is about and its governance rules. An agent's finished export becomes the next agent's event
through a [handoff](sessions-and-dispatch.md#handoffs) set in `agents.json`, which the host
publishes. It is tested with the mock worker standing in for both DCCs, in Phase 2's
acceptance test with Blender handing a layout to the USD worker, and in Phase 3's with the
ComfyUI worker handing a plate to a mock in Nuke's place.

Around those two planes:

- The [cron bridge](schedules.md) turns `schedules.json` into events, using each fire's
  scheduled time and never the wall clock, so a restart publishes the same envelopes again and
  the bus drops them.
- The [dispatcher and Pi Durable host](sessions-and-dispatch.md) take an event, find its
  session, check it has not been handled already, run the agent's turn, and commit the result.
- The [supervisor](sessions-and-dispatch.md) owns the worker processes: spawn, ping, respawn
  with backoff, restore the last checkpoint, reap on shutdown.
- The [orchestrator process](sessions-and-dispatch.md#the-orchestrator-process) wires the
  dispatcher, the host and the supervisor together for one shot: it starts the shot's sidecars, consumes the bus, and answers
  `bjorn workers` when a person asks how the sidecars are.
- [Recipes](recipes.md) are named, parameterised tasks in YAML, run by hand with the
  [`bjorn` CLI](bjorn-cli.md) or on a schedule.
- The [contracts](contracts.md) package is the source of every shape on the wire: JSON Schemas
  with matching TypeScript and Python models, judged by four validators that must agree.

## What exists today

| Part | Status |
| :--- | :--- |
| Wire contracts, in JSON Schema, zod and pydantic | <span class="bj-badge bj-badge-built">Built</span> |
| The common sidecar server and the mock worker | <span class="bj-badge bj-badge-built">Built</span> |
| Local NATS JetStream with its three streams | <span class="bj-badge bj-badge-built">Built</span> |
| Sidecar security: path jail, write-once publish, token | <span class="bj-badge bj-badge-built">Built</span> |
| Supervisor, path map, audit log, redaction | <span class="bj-badge bj-badge-built">Built</span> |
| Pi Durable host, dispatcher, compaction, model routing | <span class="bj-badge bj-badge-built">Built</span> |
| Cron bridge | <span class="bj-badge bj-badge-built">Built</span> |
| `bjorn` CLI, recipes, the approval gate | <span class="bj-badge bj-badge-built">Built</span> |
| The orchestrator's entry point and `bjorn workers` | <span class="bj-badge bj-badge-built">Built</span> |
| End-to-end acceptance tests for Phase 1 | <span class="bj-badge bj-badge-built">Built</span> |
| OpenUSD worker | <span class="bj-badge bj-badge-built">Built</span> |
| Blender worker | <span class="bj-badge bj-badge-built">Built</span> |
| End-to-end acceptance test for Phase 2, in Blender and OpenUSD | <span class="bj-badge bj-badge-built">Built</span> |
| ComfyUI worker | <span class="bj-badge bj-badge-built">Built</span> |
| End-to-end acceptance test for Phase 3, on a fake ComfyUI | <span class="bj-badge bj-badge-built">Built</span> |
| Nuke worker, on Nuke Indie 17 | <span class="bj-badge bj-badge-built">Built</span> |
| The Nuke agent's recipes on that worker | <span class="bj-badge bj-badge-progress">Partly built</span> `nuke_shot_comp` and `nuke_shot_comp_roto`, tested end to end with a scripted model |
| Houdini worker | <span class="bj-badge bj-badge-planned">Planned</span> |
| The full five-worker nightly chain | <span class="bj-badge bj-badge-planned">Planned</span> |

Everything marked built is exercised by tests. Where a test needs a sidecar it is mostly the
mock worker, a deterministic in-memory sidecar with injectable faults. The four real workers
have tests of their own on real files, and Phase 2's acceptance test runs the Blender and USD
workers under the orchestrator. CI has no GPU and no Nuke: the ComfyUI worker's tests there,
Phase 3's acceptance test included, run against a fake ComfyUI, with a few on a real one on a
workstation, and the tests inside Nuke run only on the development machine, on Nuke Indie 17.
In every test the model is a scripted stand-in. A real model has driven Blender, OpenUSD and
ComfyUI through their recipes in runs by hand, and no test repeats that.
The orchestrator is a program that can be started, one process per shot:
`pnpm orchestrator --target <show>/<sequence>/<shot>` (see
[the orchestrator process](sessions-and-dispatch.md#the-orchestrator-process)). The shipped
`agents.json` names the launch commands of five workers, of which all but Houdini's are built.
A run of an agent whose worker is missing, or whose DCC is not installed, needs an agents file
whose `sidecar_cmd` starts the mock worker. Phase 1's end-to-end acceptance tests (`tests/e2e`) run the assembled system
that way. The
[roadmap](roadmap.md) has the phases and their acceptance criteria.

## How it is built

- **Contract first.** A shape exists as a schema, two model sets and fixtures before any code
  uses it. A change to the wire is a decision record first, then the schema, then the code.
- **One phase at a time.** Each phase of the build plan has acceptance criteria, and the next
  phase does not start until they pass.
- **TypeScript for the control plane, Python for the workers.** The host library is TypeScript,
  and Houdini, Blender and Nuke embed Python.
- **The spec is the source of truth.** The
  [architecture spec](https://github.com/byvfx/bjorn/blob/main/docs/ARCHITECTURE_SPEC.md) holds
  the design, the build plan and the decision log. These pages explain it; where they differ on
  the design, the spec is right, and on what is built, the code is.

## Where to go next

- To run what exists: [Getting started](getting-started.md).
- To learn the vocabulary: [Concepts](concepts.md).
- To see the design in one diagram: [Architecture](architecture.md).
- To see how it differs from MCP servers and other tools: [How it compares](how-it-compares.md).
