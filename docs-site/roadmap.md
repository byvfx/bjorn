# Roadmap

The build plan, phase by phase: what is built, what is in progress, what is planned. The plan
and its acceptance criteria live in section 9 of the
[architecture spec](https://github.com/byvfx/bjorn/blob/main/docs/ARCHITECTURE_SPEC.md); this
page is a readable copy of it. The current state between work sessions is in
[HANDOFF.md](https://github.com/byvfx/bjorn/blob/main/HANDOFF.md).

Each phase stops for review when its acceptance criteria pass, and the next one does not start
before that. There are no dates: a phase is done when its criteria pass.

## At a glance

| Phase | What | Status |
| :--- | :--- | :--- |
| 0 | Contracts, mock sidecar, local bus | <span class="bj-badge bj-badge-built">Built</span> |
| 1 | Host, dispatcher, cron bridge, CLI, security | <span class="bj-badge bj-badge-built">Built</span> |
| 2 | OpenUSD and Blender workers | <span class="bj-badge bj-badge-built">Built</span> |
| 3 | ComfyUI worker | <span class="bj-badge bj-badge-built">Built</span> |
| 4 | Houdini, Nuke and Resolve workers | <span class="bj-badge bj-badge-progress">In progress</span> |
| 5 | The five-worker nightly chain, end to end | <span class="bj-badge bj-badge-planned">Planned</span> |

## Phase 0: contracts, mock sidecar, local bus

<span class="bj-badge bj-badge-built">Built</span>

- The [wire contracts](contracts.md): the event envelope, the application state and the sidecar
  protocol, as JSON Schemas with zod and pydantic models.
- NATS JetStream in Docker Compose, with the [three streams](event-bus.md) as files.
- The common [sidecar server](sidecar-protocol.md): framing, the mutation lock, the idempotency
  cache, timeouts, ping, cancel and progress.
- The [mock worker](mock-worker.md), with injectable faults.

**Accepted when:** the TypeScript and Python models agree on every fixture, a replayed call
returns its cached result, two concurrent mutations are refused, and the bus drops a duplicate
publish inside its window.

## Phase 1: the control plane

<span class="bj-badge bj-badge-built">Built</span>

Built:

- Four more contracts: the agents config, the path map, the audit line and the recipe.
- [Sidecar security](security.md): the path jail, write-once `/publish/`, the TCP token.
- The [supervisor](sessions-and-dispatch.md), the path map, the [audit log](security.md) and
  secret redaction.
- The [Pi Durable host and dispatcher](sessions-and-dispatch.md), context compaction and
  [model routing](routing-and-content-flags.md).
- The [cron bridge](schedules.md).
- The [`bjorn` CLI](bjorn-cli.md), [recipes](recipes.md) and the
  [approval gate](approvals.md).
- The [orchestrator's entry point](sessions-and-dispatch.md#the-orchestrator-process), one
  process per shot (`pnpm orchestrator --target <show>/<sequence>/<shot>`).
- [`bjorn workers`](bjorn-cli.md) to report the status of, ping and restart the sidecars
  an orchestrator supervises, with a fifth new [contract](contracts.md), `harness_control`,
  for its request and reply.
- The end-to-end acceptance tests (`tests/e2e`): the criteria below on a live bus, with the
  mock worker and scripted models. With them the orchestrator opens
  [a session's workfile](sessions-and-dispatch.md#a-sessions-workfile) and translates
  [logical URIs](security.md#cross-os-path-mapping), and the Phase 1 items in section 9 of the
  spec are checked off.

!!! note "Planned"
    One orchestrator process serves one shot. One process for a whole sequence is recorded as
    later work (ADR-026).

**Accepted when:** killing the orchestrator mid-turn recovers without repeating a mutation; a
six-hop loop halts at hop five; a killed mock worker is respawned with its checkpoint restored
and every child process is reaped on shutdown; the path jail refuses a write outside its roots
and an overwrite under `/publish/`; `bjorn run --recipe` dispatches a valid envelope;
`bjorn approve` resumes a held workflow; the audit log holds a trace's whole life with no
secret in it; and an event with a content flag is kept off cloud models and off webhook
previews.

## Phase 2: OpenUSD and Blender workers

<span class="bj-badge bj-badge-built">Built</span>

Built: the decisions (ADR-029 to ADR-033, spec sections 5.12 and 6.9), the two contract
changes they need (the optional keys `handoffs` and `workfile` on an agent's entry in
[`agents.json`](configuration.md#agentsjson)), and the
[handoff](sessions-and-dispatch.md#handoffs) itself: when an agent's event completes with an
exported file, the host publishes the recipe a handoff names as the next agent's event, which
is how `blender.layout.published` reaches the USD agent. It is tested with the mock worker
standing in for both DCCs.

The [USD worker](usd-worker.md) is built too: it stages edits on an anonymous layer, validates
with USD's validation framework, commits by exporting a new file and never by saving over the
open one, and keeps its checkpoints on disk, so the supervisor restores one after a respawn. A
rule or an op it does not have fails instead of passing. It is tested on real USD files and
under the real supervisor.

The [Blender worker](blender-worker.md) is built as well. It runs inside Blender 4.2 LTS in the
background (with a smoke test on 5.2): it lists a file's scenes, collections, objects and
cameras, sets properties strictly, checks transforms, the camera, the frame range and
textures, exports a collection or the scene as USD, and keeps `.blend` checkpoints on disk.
Its tests run inside a real Blender, on Linux in CI.

For both workers a long call now runs beside the server's loop, so the worker keeps answering
pings while the DCC works. A call the DCC cannot interrupt ends the worker once it is cancelled
or times out, and the supervisor's respawn restores the last checkpoint.

Each agent has [a workfile of its own](sessions-and-dispatch.md#a-sessions-workfile) for a
shot, a template in `agents.json` (ADR-033): a schedule, a `bjorn run` and a handoff name no
file, and until this a real agent's session had no scene to work in. The host reads each
worker's own scene context (`dcc_context`) into the session's state.

The acceptance test (`tests/e2e/phase2.bus.test.ts`) runs the criterion below on the assembled
system: the cron bridge's tick, a live bus, the orchestrator, Blender and OpenUSD, and the
shipped recipes, with scripted models that follow them. The broken asset path is a texture
whose file is taken away after Blender published the layer and before the USD agent reads
it: Blender's own export refuses a layer that names a missing file. The Phase 2 items in section 9 of the
spec are checked off.

Since then the same test also shows the workflow with an artist's own DCC beside the harness
(ADR-037): the USD agent publishes the shot's stage once a layout is staged in it and valid,
and a layout scene that is saved in another Blender while the harness runs is what the next
sweep publishes.
A newer version of a layout takes the older one's place in the stage
(`replace_sublayer`, a tenth mutate op, ADR-038), so the published stage holds one version of
the layout and what the newer one dropped does not show from the older.

A real model in place of the scripted ones has run the two recipes by hand, on a show on
disk: the layout layer and the shot's stage were published, and a scene saved with an
unapplied scale was opened again, failed validation, and was not published. No test has a
real model in it.

**Accepted when:** a scheduled Blender sweep exports a layout layer, the bus routes
`blender.layout.published` to the USD agent, and the USD agent stages it, validates it, and
rolls back cleanly when a deliberately broken asset path fails validation.

## Phase 3: ComfyUI worker

<span class="bj-badge bj-badge-built">Built</span>

- A `comfyui-worker` wrapping ComfyUI's HTTP and WebSocket API behind the same protocol.
- Deterministic workflow checkpoints: the graph, the seed, model hashes, input plates and the
  colour configuration.
- Out-of-memory and missing-dependency detection, and VRAM release after a job.
- Colour transforms at the worker's boundary, so ACEScg plates round-trip without Nuke.

Decided before any code (ADR-041, spec section 6.12, from measurements of ComfyUI 0.44): each session's worker starts a ComfyUI of its own, pinned, headless, and never the artist's; a run's checkpoint is a whole JSON snapshot, published beside clean images; a file beside each workflow says what an agent may change; nodes that call outside services are refused, with a cloud-free copy written for a person to fix; seeds stay within 2^53 − 1, and a workflow holding a larger integer is refused.

Built: [the worker](comfyui-worker.md), on a fake ComfyUI in CI and a real one on a
workstation, and [its colour boundary](comfyui-worker.md#the-colour-boundary): a layer taken out
of a multilayer EXR and converted with the show's OCIO config, in and back; and
[the recipe](comfyui-worker.md#the-recipe-and-the-shipped-template), with the acceptance test on
a live bus (`tests/e2e/phase3.bus.test.ts`, with the fake ComfyUI and a scripted model). The
Phase 3 items in section 9 of the spec are checked off.

Real models have run the recipe by hand on a real ComfyUI, on a synthetic shot, and published
its plate. No test has a real model in it, and CI has no GPU. The plate's handoff,
`comfyui.plate.ready`, goes to a Nuke recipe that Phase 4 is still to write.

**Accepted when:** an agent patches a seed, prompt and plate on a test workflow, progress
streams while it runs, the float EXR output and its colour metadata validate, VRAM is released,
and a solid-black or censored frame fails validation before anything is announced.

## Phase 4: Houdini, Nuke and Resolve workers

<span class="bj-badge bj-badge-progress">In progress</span>

Its decisions are written: the three DCCs were measured and the workers' shape is in spec
sections 6.10 and 6.13. The [Nuke worker](nuke-worker.md) is built, on Nuke Indie 17: a
script's nodes by name, script copies as checkpoints, Read patching, the files and layers
its Reads carry, a slapcomp preview and a Write's export. A shot's comp runs on it,
[`nuke_shot_comp`](nuke-worker.md#a-shots-comp): the agent points a shot's comp script at its
background, plate and render, validates, previews, and the movie is published once a person
approves it, tested end to end on Nuke Indie with a scripted model. `nuke_shot_comp_roto` does the
same on a script [keyed by the client's roto](nuke-worker.md#keyed-by-a-clients-roto). The rest is
planned:

- A `houdini-worker` on `hython`: undo groups, temporary `.hip` checkpoints, Karma AOV
  inspection, cache export.
- `nightly_slapcomp` and `nuke_plate_comp` on the Nuke worker, and the worker on a full licence.
- Two settings for a TD to bound licensed sidecars: stop one that sits idle, and cap how many
  run at a time.
- A `resolve-worker` for DaVinci Resolve Studio: the project, its timelines, Fusion
  compositions and the render queue (spec section 6.10).

**Accepted when:** the Nuke agent finds a missing AOV, opens a task to the Houdini agent for
it, and stops at the approval gate before the final publish. The Resolve worker gets a
criterion of its own, which is not agreed yet.

## Phase 5: the full chain

<span class="bj-badge bj-badge-planned">Planned</span>

- The nightly chain end to end: Blender layout, USD assembly, Houdini FX cache, ComfyUI lookdev
  or upscale, Nuke slapcomp, then a person's review.
- Chaos tests: a worker killed mid-cook, duplicate schedule fires, an injected out-of-memory
  error, with no corrupt workfile and no duplicate publish as the result.
- Optionally, a Discord or Kitsu adapter on the approval subjects for remote sign-off.

## After the five phases

Two things are written down and not scheduled:

- **First-party tools.** A proposal (ADR-024, not accepted yet) has Bjorn also drive the
  author's own tools: BIF, a USD scene assembler with its renderer Ivar, as a sixth worker
  kind, and Floki, an EXR review player, as a review surface on the approval subjects. Nothing
  is built for it before Phase 5.
- **Agent quality.** Full traces per run, a scored evaluation set on real local models, a scene
  digest ahead of the first model call, and an optimisation trial on one agent. These are
  tracked as [issues](https://github.com/byvfx/bjorn/issues) and none of them changes the wire.

## Open questions

Section 11 of the spec lists what is undecided. The ones most likely to matter to someone
building on Bjorn:

- **A code for cancellation.** A cancelled call currently answers `-32001` with the detail
  `CANCELLED`. Whether it gets a code of its own is open.
- **Wire details marked proposed.** ADR-019 and ADR-023 record the choices the contracts made
  where the spec's prose left a shape open. The contracts and tests follow them; the records
  are still marked proposed.
