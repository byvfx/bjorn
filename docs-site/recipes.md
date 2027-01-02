# Recipes

A recipe is a named, parameterised task for one agent, kept as a YAML file in `recipes/`. This
page covers the file format, parameter types and templating, the governance block, and how
`bjorn run` and a schedule turn a recipe into an event.

## What a recipe is

A recipe says which agent gets the task, on which bus topic, with what instructions, and under
which governance rules. It is not a script: the instructions are text for the agent, and the
agent decides which sidecar calls to make. Running by hand and running on a schedule use the
same file, so both carry the same definition.

The format is fixed by a contract,
[`packages/contracts/recipe.v1.json`](https://github.com/byvfx/bjorn/blob/main/packages/contracts/recipe.v1.json),
with matching zod and pydantic models (see [Contracts](contracts.md)).

## The shipped recipes

Seven recipes ship today. `recipes/comfyui_plate_generate.yaml` has the ComfyUI agent make a
plate from a render's layer, and `recipes/nuke_plate_comp.yaml` is where its handoff,
`comfyui.plate.ready`, goes (Phase 4's Nuke agent; see the
[ComfyUI worker](comfyui-worker.md#the-recipe-and-the-shipped-template)).
`recipes/blender_layout_sweep.yaml` has the Blender agent check a
shot's layout scene and publish its layout collection as a USD layer, and
`recipes/usd_stage_layout.yaml` is the [handoff](#running-one-as-a-handoff) that has the USD
agent stage that layer, in the place of an older version of the layout when one is staged
(`replace_sublayer`), validate the stage, publish the stage when it passes
(`publish/usd/<version>/<shot>.usda`, the one file to open the shot from, with the layout
layer as its sublayer) and roll back when it fails. `recipes/nuke_shot_comp.yaml` has the Nuke
agent comp a shot in the script `recipes/nuke/shot_comp.py` writes, and publish the movie once a
person approves it (see [the Nuke worker](nuke-worker.md#a-shots-comp)).
`recipes/nuke_shot_comp_roto.yaml` does the same for a shot whose script is
[keyed by the client's roto](nuke-worker.md#keyed-by-a-clients-roto). The last is
`recipes/nightly_slapcomp.yaml`:

```yaml
schema_version: "1.0"
name: "nightly_slapcomp"
description: "Update Nuke Read nodes from latest published FX/ComfyUI plates, validate AOVs, and queue dailies slapcomp."
target_agent: "nuke_agent"
topic: "schedule.nuke.dailies_slapcomp"
parameters:
  show: { type: "string", required: true }
  sequence: { type: "string", required: true }
  shot: { type: "string", required: true }
  frame_range: { type: "int_pair", default: [1001, 1120] }
instructions: |
  Inspect current Read nodes for {{show}}/{{sequence}}/{{shot}}, update paths to the latest published plates without overwriting /publish/, validate expected AOVs, and render a preview slapcomp.
validation_rules:
  - "expected_aovs"
  - "missing_frames"
  - "frame_range_match"
governance:
  auth_scope: ["nuke:read_update", "nuke:preview_render"]
  requires_approval: true
  routing_policy: "allow_cloud_escalation"
  content_flags: []
```

## Fields

Every top-level key is required, and no other key is allowed.

| Key | Type | Meaning |
| :--- | :--- | :--- |
| `schema_version` | `"1.0"` | The contract version. |
| `name` | lowercase token (`^[a-z0-9_]+$`) | The recipe's name. It appears in the payload, the trace id and the idempotency key. |
| `description` | non-empty string | What the recipe is for. |
| `target_agent` | lowercase token | The agent that gets the event. `bjorn run` and `bjorn schedule add` look it up in `agents.json` and refuse a name that is not there. |
| `topic` | NATS subject, no wildcards | The subject the event is published on. A stream must take it, or the bus refuses the publish. |
| `parameters` | map of name to parameter | What a run may or must supply. Names are lowercase tokens. May be empty. |
| `instructions` | non-empty string | The task, with `{{parameter}}` placeholders. |
| `validation_rules` | list of non-empty strings | Rule names, carried in the event's payload. |
| `governance` | object | See [Governance](#governance). |

## Parameters

A parameter is `{ type, required?, default?, description? }`. The `description` is one line for
whoever fills it in, a person or a model: what it takes and how it is written.
[`bjorn recipes`](bjorn-cli.md#bjorn-recipes) prints it, and it is not sent with a run. Every
parameter of the shipped recipes but `show`, `sequence` and `shot` has one.

| Type | Value | On the command line |
| :--- | :--- | :--- |
| `string` | A non-empty string | `--param shot=sh010` |
| `int_pair` | Two integers, `[first, last]`, with `first` not above `last` | `--param frame_range=1001-1120` or `--param frame_range=1001,1120` |

The rules, checked by the contract and by the loader:

- A `default` must be of the parameter's `type`.
- A parameter with a `default` cannot be `required: true`.
- A name that is given but not declared is refused.
- A required parameter with no value is refused.
- An optional parameter with no default and no value is left out of the run.
- Either integer of an `int_pair` may be negative (`-10--1`), and each stays within
  ±(2^53 − 1). A pair that runs backwards (`1120-1001`) is refused.

All problems with a run's parameters are reported together, in one line.

A run from the CLI also needs `show`, `sequence` and `shot` among the recipe's parameters: they
say which shot the event is for and name the session. A recipe that does not declare all three
loads, but `bjorn run` refuses it. On a schedule the three come from each target, which fills
the ones the recipe declares.

## Templating

`{{name}}` in `instructions` is replaced by the parameter's value when the run is built. A
string is inserted as it is, and an `int_pair` as `first-last`. Templating applies to
`instructions` only.

- A placeholder that names something other than one of the recipe's own parameters is refused
  when the recipe is loaded.
- A placeholder for an optional parameter that has no value stays in the text as written.

## Governance

The `governance` block holds the four fields a recipe can set. All four are required.

| Field | Meaning |
| :--- | :--- |
| `auth_scope` | List of scope strings copied to the envelope. |
| `requires_approval` | `true` makes the run stop at the [approval gate](approvals.md) before an export, a workflow queue, or a cook or render that is not a preview, and [every later run in its session](approvals.md#once-gated-a-session-stays-gated) with it. `false` holds nothing unless an earlier run gated the session. |
| `routing_policy` | `local_only` or `allow_cloud_escalation`. `local_only` blocks cloud model escalation. |
| `content_flags` | List of lowercase tokens such as `nudity`, `gore` or `talent_nda`. Any flag forces local-only routing. The flags in the [shot's record](routing-and-content-flags.md#the-shots-record) are added to these. |

The fifth governance field of an envelope, `initiator`, is not in the recipe. Whoever runs it
sets it: `cli:<user>` for `bjorn run`, `schedule:<id>` for a tick.
[Model routing and content flags](routing-and-content-flags.md) explains the last two fields.

## How a recipe is read

The file is parsed with YAML's core schema only, then checked against the contract.

- A custom tag (`!!js/function`, `!custom`) refuses the file.
- A key given twice refuses the file.
- Aliases are capped, so an alias bomb is refused.
- A file that breaks the contract is reported with the path of each offending field.

## What a run carries

Both ways of running a recipe build the same `payload` for the event:

| Payload key | Content |
| :--- | :--- |
| `recipe` | The recipe's `name` |
| `instructions` | The instructions with the placeholders filled in |
| `parameters` | The resolved values, an `int_pair` as a two-integer array |
| `validation_rules` | The recipe's list |

For the shipped recipe run with `show=TEST_SHOW`, `sequence=sq010`, `shot=sh010`, the
parameters resolve to those three plus `frame_range: [1001, 1120]` from the default.

## Running one by hand

```sh
pnpm bjorn run --recipe recipes/nightly_slapcomp.yaml \
  --param show=TEST_SHOW --param sequence=sq010 --param shot=sh010 \
  --param frame_range=1001-1010
```

`bjorn run` publishes one envelope to `VFX_EVENTS` on the recipe's topic, with the recipe's
governance and `initiator` `cli:<user>`. Each run has a fresh random run id in its event id and
idempotency key, so running the same recipe twice is two events. The flags and the output are
in [The bjorn CLI](bjorn-cli.md#bjorn-run).

## Running one on a schedule

An entry in `schedules.json` may name a recipe with a `recipe` key. Each tick then carries the
same payload `bjorn run` would, for each of the entry's targets:

```json
"recipe": { "path": "../../recipes/nightly_slapcomp.yaml" }
```

The path is relative to the schedules file. `show`, `sequence` and `shot` come from each
target, and any other parameter from `recipe.parameters`. The entry's `topic`, `target_agent`,
`requires_approval` and `auth_scope` must agree with the recipe's, or the file does not load.
`bjorn schedule add` writes such an entry. The details are in
[Schedules and the cron bridge](schedules.md#running-a-recipe-on-a-schedule).

## Running one as a handoff

An agent's entry in `agents.json` may name a recipe under `handoffs`. The host then runs it
for the recipe's `target_agent` each time one of that agent's events completes with an
exported file. Such a recipe needs a string parameter `artifact_uri`, which is given the
exported file, beside `show`, `sequence` and `shot`, which are the finished event's.
[Handoffs](sessions-and-dispatch.md#handoffs) has the event it publishes.

## Who runs a published recipe

A published run is consumed by the orchestrator that serves its shot, started with
`pnpm orchestrator --target show/sequence/shot`. The host puts the event's topic, pipeline,
governance, routing and payload in the prompt of the `target_agent`'s turn, under
[a header](sessions-and-dispatch.md#what-an-agent-is-sent) that names the recipe's
`instructions` as the task and the rest as data.
[Getting started](getting-started.md#start-the-orchestrator-for-one-shot) walks through it and
says what a run needs.

A recipe has no field for a workfile. Its turn works in the session's workfile: the one an
earlier event named, or else the agent's own from `agents.json` (see
[a session's workfile](sessions-and-dispatch.md#a-sessions-workfile)).
`bjorn run --workfile <uri>` names another for a run, and for the session from then on. A
session with neither has no scene open, and its scene calls are answered `NO_SCENE_OPEN`.

!!! note "Planned"
    The two layout recipes are run by Phase 2's acceptance test, in Blender and OpenUSD, with
    a scripted model following them. A real model has run both by hand, to a published
    layout layer and shot stage; no test has a real model in it. `comfyui_plate_generate` is
    run by Phase 3's acceptance test, on the fake ComfyUI, with a scripted model.
    `nuke_shot_comp` is run by an end-to-end test on a real Nuke, with a scripted model, and a
    local model (`gemma4:12b`) has run it by hand as far as the approval. The same test runs
    `nuke_shot_comp_roto`, which a real model has run by hand to a published comp. `nightly_slapcomp` and
    `nuke_plate_comp` have not been run on the [Nuke worker](nuke-worker.md).
