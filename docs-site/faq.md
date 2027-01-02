# FAQ

Short answers to the questions that come up first, each with a link to the page that has the
detail. Like every page here, an answer says what the code does today and marks the rest as
planned.

## What it is

### What is Bjorn, in a sentence?

A harness that runs AI agents on shot work in a VFX pipeline: one specialist agent per DCC,
each with a worker process of its own, coordinated over an event bus, with a person approving
what is final. It is the part around the agent: schedules, sessions, retries, rollback,
approvals, model routing and the audit trail. The [overview](overview.md) is the tour.

### Is Bjorn an MCP server?

No, and it does not expose one. An MCP server lets one person's chat client call into one
application while they watch. Bjorn is the layer above that: it starts the work itself, runs
when nobody is at a keyboard, rolls a scene back when a change fails, and holds a publish for a
person. An artist who wants to steer a live session by chat is better served by an MCP server
for that DCC. [How it compares](how-it-compares.md) sets the two side by side.

### Can I type what I want and have an agent do it?

Not today. Work reaches an agent as a [recipe](recipes.md): a named task in YAML with
parameters, run by hand with [`bjorn run`](bjorn-cli.md#bjorn-run), on a
[schedule](schedules.md), from a button in [the cockpit](cockpit.md), or as a
[handoff](sessions-and-dispatch.md#handoffs) from another agent. A recipe's instructions are
free text, so writing a new recipe is how you ask for something new.

!!! note "Planned"
    A box to type a request into is written down as an idea for later, not as part of any
    phase of the [roadmap](roadmap.md).

### Does an agent work inside the scene I have open?

No. Each agent drives a hidden DCC process of its own, on the file on disk. It never touches
the application on your screen. What joins the two is the saved file: when you save a workfile,
the agent's worker [opens it again](sessions-and-dispatch.md#a-sessions-workfile) before its
next event, and what the agents publish is there for you to open. In Blender,
[the cockpit](cockpit.md) is a panel that sends work for the open shot and shows what the
agents do; it changes nothing in your scene.

### I am an artist. How does my day change?

You work in your DCC as you always have. Bjorn takes the chores around your work, not the
work. What is built today, for layout in Blender: you save your scene, and a sweep (a button in
[the cockpit](cockpit.md), or a schedule overnight) has an agent open the saved file in a
Blender of its own, check it (transforms, the camera, the frame range, textures), publish the
layout as a new version, and hand it to the USD agent, which puts it into the shot's stage,
validates that and publishes it. When a check fails, nothing is published and the reason is on
the record: an unapplied scale on an object, say. You fix it, save, and send again.

!!! note "Planned"
    The aim is that chain for the whole shot, overnight: layout, USD assembly, an FX cache, a
    ComfyUI pass, a slapcomp, and then a person's review. You come in to a slapcomp waiting for
    your approval and a record of what was done, or of what stopped and why.

### Will it do an artist's creative work?

It is not built for that. It is built for the work around a shot that happens between artists:
checking, validating, exporting and handing a result from one tool to the next. The
[home page](index.md#what-it-is-for) lists the cases it is shaped around and how far each is
built.

### Which applications does it drive?

| Application | Status |
| :--- | :--- |
| OpenUSD, on the `usd-core` wheel with no DCC installed | <span class="bj-badge bj-badge-built">Built</span> [The USD worker](usd-worker.md) |
| Blender 4.2 LTS, with a smoke test on 5.2 | <span class="bj-badge bj-badge-built">Built</span> [The Blender worker](blender-worker.md) |
| ComfyUI | <span class="bj-badge bj-badge-built">Built</span> [The ComfyUI worker](comfyui-worker.md) |
| Nuke, on Nuke Indie 17 | <span class="bj-badge bj-badge-built">Built</span> [The Nuke worker](nuke-worker.md). Two recipes run on it in a test, `nuke_shot_comp` and `nuke_shot_comp_roto`, and the first by hand with a local model |
| Houdini and DaVinci Resolve | <span class="bj-badge bj-badge-planned">Planned</span> Phase 4 of the [roadmap](roadmap.md) |

There is also the [mock worker](mock-worker.md), a stand-in with a scene in memory, for trying
the control plane with no DCC at all.

### Is it ready for production?

No. It is early. The control plane and four workers are built and tested, and the tests use scripted
stand-ins for the model. A real model has driven Blender, OpenUSD and ComfyUI through the shipped
recipes in runs by hand, on a synthetic shot. On Nuke Indie 17 a local model has run
`nuke_shot_comp` there as far as the approval; the publish after it is run by an end-to-end test
with a scripted model. No full Nuke licence has run the worker. No show has run on Bjorn, the
Houdini worker does not exist, and the chaos tests of the full chain are planned. The [roadmap](roadmap.md) has each phase and what it was accepted on.

## Running it

### What do I need to try it?

A clone, [pnpm](https://pnpm.io), [uv](https://docs.astral.sh/uv/) and Docker with Compose for
the bus. That is enough for the checks, the mock worker, the USD worker and publishing a
recipe. [Getting started](getting-started.md) has the steps.

To run an agent's turn you also need a model the agent can reach (see
[which models](#which-models-can-it-use)), and for a real DCC:

- Blender 4.2 or newer, and
  [the worker's dependencies](blender-worker.md#installing-what-it-needs) installed once per
  Blender version.
- For ComfyUI, a ComfyUI checkout and Python environment
  [of the worker's own](comfyui-worker.md#its-own-comfyui), and a GPU for a real generation.
- For Nuke, a licensed Nuke (the worker is tested on Nuke Indie 17 only) and
  [the worker's dependencies](nuke-worker.md#installing-what-it-needs). Of the shipped Nuke
  recipes, only `nuke_shot_comp` and `nuke_shot_comp_roto` run on it.

### Which operating systems?

The orchestrator runs on Linux, WSL2 and Windows. It does not start on macOS: the
[path map](security.md#cross-os-path-mapping) has no column for it. A worker started by hand
runs on macOS too.

### Do I need a licensed DCC or a GPU?

Not to try it. The mock worker needs neither, the USD worker runs on a Python wheel, and
Blender is free. A GPU matters for a real ComfyUI generation and for local models. The
[Nuke worker](nuke-worker.md) needs a Nuke licence, and Nuke Indie is the one it is tested on.
Houdini comes later in Phase 4.

### Which models can it use?

Two providers are wired in: `ollama` for local models and `openrouter` for cloud models, both
through the OpenAI chat-completions API. Each agent names its own models in
[`agents.json`](configuration.md#agentsjson): a primary model every turn starts on, an
escalation model for when a turn runs into trouble, and a local fallback. The shipped file
starts every agent on a small local model. Bjorn ships no model.
[Model routing and content flags](routing-and-content-flags.md) has the rules.

The model has to call tools reliably: an agent does all its work through four tools.

### Does it need the cloud?

No. With local models for every tier, nothing leaves the machine. The bus runs on
`127.0.0.1`, the workers listen on a Unix socket or the loopback interface, and the ComfyUI
worker refuses a workflow with
[nodes that call outside services](comfyui-worker.md#nodes-that-call-outside-services).

### What does a run cost?

With a cloud model, the cost is the model requests an event takes. Two ceilings in
`agents.json` bound it: `max_turns_per_event` and `max_tokens_per_turn`
([ceilings](routing-and-content-flags.md#ceilings)), and an event that keeps failing stops at
its `max_attempts` and goes to the dead-letter stream. In the runs by hand so far, an event of
a shipped recipe has taken about six model requests when the model made no wrong call. With
local models the cost is the machine's time.

### How do I see what an agent did?

- [`bjorn workers status`](bjorn-cli.md#bjorn-workers) says whether an orchestrator
  serves the shot and how each worker is.
- The [audit log](security.md#audit-log), `logs/audit.jsonl`, has a line for every event,
  call, rollback, approval and dead letter, joined by a trace id.
- [`bjorn sessions`](bjorn-cli.md#bjorn-sessions) lists the sessions and their state.
- In Blender, the cockpit's Activity part shows the shot's latest audit lines.

!!! note "Not there yet"
    No command shows an agent's conversation, and the audit log has no line for a model
    request, so a turn is silent until its first tool call.

### Something failed. Where do I look?

[Getting started](getting-started.md#where-to-look-when-something-breaks) has a table of
symptoms. For an answer from a worker, [error codes](error-codes.md) lists every code and the
token in `data.detail` that says why.

## Safety

### Can an agent overwrite a published file?

No. Under a publish folder a worker's write is refused when the file, or its version folder,
already exists. The way forward is always a new version. The rule is the worker's, not the
model's, so it holds whatever the model asks for. See
[write-once publish](security.md#write-once-publish).

### Can an agent write anywhere on disk?

No. A worker touches files only under its allowed roots and its scratch folder, and every path
a request names is checked before the DCC sees it: the [path jail](security.md#path-jail).

### Does an agent save over my workfile?

The USD and Blender workers never write the file they opened. Edits are held in memory (and,
for Blender, in copies in the scratch folder), and what leaves a worker is a new file an
export writes. See [the stage and the edit layer](usd-worker.md#the-stage-and-the-edit-layer)
and [the file and the copies](blender-worker.md#the-file-and-the-copies).

### What happens when an agent makes a bad change?

Every change is a batch with a [checkpoint](concepts.md#checkpoint-and-rollback) behind it. A
batch that fails leaves the scene as it was, and the checkpoint is the worker's doing: a model
cannot skip it. A recipe names validation rules and tells the agent to roll back, and not to
publish, when one fails.

### What happens when something crashes?

The bus delivers the event again, a replayed call gets its first result back instead of
running twice, and a worker that dies is started again with its latest checkpoint restored.
[Crash recovery](sessions-and-dispatch.md#crash-recovery) has the cases one by one.

### Is anything published without a person looking?

That is the recipe's choice. On an event marked `requires_approval`, an export, a queued
workflow and a final render [are held](approvals.md#when-a-call-is-held) until someone runs
`bjorn approve`, and a request nobody decides expires. The same holds for
[every later event of that session](approvals.md#once-gated-a-session-stays-gated). In a session
that has had no event with the mark nothing is held: validation, the path jail and write-once publish still apply. Of the shipped recipes,
`nightly_slapcomp`, `nuke_shot_comp` and `nuke_shot_comp_roto` ask for approval, and the layout
and plate recipes do not.

### Can a shot under NDA reach a cloud model?

Not if it is marked, and not before somebody has said that it may. An event with a content
flag, or with the routing policy `local_only`, runs on local models only, and so does every
event of a shot whose `shot.json` has a flag, does not say which flags apply, or is not there.
A session that has had such a marked event stays on local models for good.
It is checked twice, when a model is chosen and again just before
each request leaves, and a refusal is a line in the audit log. The shot's preview is also kept
out of messages to outside services. See
[the local-only rule](routing-and-content-flags.md#the-local-only-rule).

### Where do API keys live?

In environment variables, read when a request is made. Never in a config file, an event, a
session's state, a checkpoint or a log line; the audit log redacts anything that looks like
one, and a worker is started without them. See [secrets](configuration.md#secrets).

### What if a scene or a file holds text that tells the model what to do?

The host marks every message it writes to an agent with who wrote it and what the task is, and
says the rest is data. That is a hint, and a model may still follow text it should not. What
limits the harm does not depend on the model: the path jail, write-once publish, and the
approval gate. See [instructions in data](security.md#instructions-in-data).

## The project

### Why does it not speak MCP to its workers?

The workers speak a small JSON-RPC protocol of their own because the control plane needs
things MCP does not standardise: a lock on mutations, a cache that answers a replayed call, a
checkpoint before every change, and one set of error codes across every DCC. Nothing stops a
worker from wrapping a vendor's MCP server behind that protocol. See
[overlap worth watching](how-it-compares.md#overlap-worth-watching).

### Why one process per DCC per shot, and not the DCC I already have open?

A worker the harness started is one it can ping, kill, start again and roll back, and one
whose scene nobody else is changing. A session an artist is working in is none of those.

### Will there be panels for other DCCs?

!!! note "Planned"
    The Blender panel is the first. Panels for other DCCs are planned and not started.

### What comes next?

The rest of Phase 4: the Houdini worker, the rest of the Nuke agent's recipes on the Nuke worker
that is already built, and a DaVinci Resolve worker. Then Phase 5, the whole chain end to end with
chaos tests. There are no dates: a phase is done when its acceptance criteria pass. See the
[roadmap](roadmap.md).

### Where is the design written down?

In the
[architecture spec](https://github.com/byvfx/bjorn/blob/main/docs/ARCHITECTURE_SPEC.md): the
design, the build plan and the log of decisions. These pages explain it. Where the two differ
on the design the spec is right, and on what is built the code is.

### Can I contribute?

Not at this point. The repository is public to read, and the project is not open to
contributions yet. [Developing](developing.md#pull-requests-and-reviews) describes how a
change is made and reviewed.
