# The ComfyUI worker

<span class="bj-badge bj-badge-progress">Partly built</span>

The ComfyUI worker (`packages/sidecars/comfyui-worker`) is the sidecar for ComfyUI, the node
graph that runs image models. This page covers how it starts its own ComfyUI, the workflow and
the list beside it, what each method and op does, its rules, its checkpoints, and what is not
built yet. The design is section 6.12 of the spec and ADR-041; everything it says of ComfyUI
was measured on ComfyUI 0.44.

## What it is

It is the [sidecar protocol](sidecar-protocol.md) on the same server as the other workers
(`packages/sidecars/common-py`): the framing, the token check, the single-mutation lock, the
idempotency cache, `timeout_ms`, `worker.ping`, `worker.cancel` and the path jail are shared.
ComfyUI is a server spoken to over HTTP and a WebSocket, so nothing of the worker runs inside
it.

## Its own ComfyUI

The worker starts a ComfyUI of its own for its session, headless, and never uses the artist's.
The queue, `/interrupt`, `/free` and the node cache belong to the ComfyUI server and every
client shares them, so a worker attached to the artist's ComfyUI would cancel and unload under
their hands.

- It runs a ComfyUI checkout pinned to one commit, in a Python environment of its own, named by
  `--comfyui-main` and `--comfyui-python`. Not the checkout of an application that updates
  itself: a seed's image repeats only on the same ComfyUI.
- It listens on `127.0.0.1` on a free port, with its input, output, temp and user folders in the
  session's scratch dir (`<scratch>/comfyui/`).
- It writes no graph into the files it saves (`--disable-metadata`): unless told not to, ComfyUI
  puts the whole graph, prompt text included, into every PNG and EXR.
- It loads no custom node pack except those named with `--comfyui-node-pack`
  (`--disable-all-custom-nodes`, then `--whitelist-custom-nodes`). A node pack is arbitrary
  Python with the GPU and the show's files.
- The show's models come from `--comfyui-models-config`, an `extra_model_paths.yaml`.

The worker watches its ComfyUI. If it exits, or its WebSocket closes, the call under way fails
with `-32001` detail `COMFYUI_EXITED` and the worker starts another ComfyUI. The agent can then
run the workflow again. A ComfyUI start took 40 s cold and 10 s warm, so `worker.ping` answers
as soon as the worker's own server is up, and a scene call waits for ComfyUI within its own
`timeout_ms` (`-32003` if ComfyUI is not ready in time). A ComfyUI that exits before it answers three starts in a row, a wrong Python or a missing package, is answered `-32001` `COMFYUI_WONT_START` with its exit code at once; the worker keeps trying, and its output is in `<scratch>/comfyui/comfyui.log`. However the worker ends, even killed,
its ComfyUI ends with it: on Windows the worker is in a job object that kills what is in it,
and on Linux the ComfyUI process asks for a kill when its parent dies.

## Starting it

```sh
export VFX_SIDECAR_AUTH_TOKEN="<any string you make up>"
uv run comfyui-worker --tcp-port 9400 --dcc comfyui --shot sh010 --scratch-dir <dir> \
  --allowed-root <show root> \
  --comfyui-main <checkout>/main.py --comfyui-python <checkout's venv>/python \
  --comfyui-models-config <extra_model_paths.yaml> \
  --ocio-config <show's config.ocio, or ocio://studio-config-latest>
```

The [standard flags](mock-worker.md#starting-it) apply. `--dcc` must be `comfyui`. A ComfyUI
flag left out is read from the environment: `--comfyui-main` from `VFX_COMFYUI`,
`--comfyui-python` from `VFX_COMFYUI_PYTHON`, `--comfyui-models-config` from
`VFX_COMFYUI_MODELS`. That is how the shipped `agents.json` entry, `uv run comfyui-worker`,
finds them: the supervisor adds only the standard flags, and the paths are the machine's.
`--ocio-config` left out is read from `OCIO`, the variable OCIO itself uses; it is needed only
by a workflow whose list converts colour (below).

## The workflow and the list beside it

A workfile is a workflow in ComfyUI's API format: `{node_id: {class_type, inputs}}`, where an
input is a value or a link `[node_id, output_index]`. It is the file ComfyUI's interface
exports with "Export (API)". The worker reads it and never writes it. `scene.open` refuses:

- a workflow in the interface's own format (`UI_FORMAT_WORKFLOW`), or anything else that is
  not an API workflow (`NOT_API_FORMAT`), or a link to a node that is not there (`BROKEN_LINK`);
- an integer past 2^53 − 1, the bound every number on the wire has (`INTEGER_OUT_OF_RANGE`).
  ComfyUI takes seeds up to 2^64 − 1; a template with a larger one is fixed once by whoever made
  it;
- a node class or a model ComfyUI has not: `-32008` `DEPENDENCY_MISSING`, detail
  `NODE_CLASS_MISSING` or `MODEL_MISSING`;
- a node that sends work to an outside service (below).

Beside a workfile `<name>.json` may sit `<name>.bjorn.json`, the template's list of what an
agent may change:

```json
{
  "editable": ["6.text", "3.seed", "3.steps", "1.image"],
  "seeds": ["3.seed"],
  "allow_graph_edits": false,
  "plates": {"1": {"layer": "ViewLayer.Combined", "workflow_colourspace": "Linear Rec.709 (sRGB)"}},
  "output_colourspace": "Linear Rec.709 (sRGB)"
}
```

Every key is optional. An input is `<node id>.<input name>`; a dynamic input keeps ComfyUI's
dotted name (`9.format.bit_depth`). A workfile without the list takes no edits at all. The list
is a file of its own and not a key in the workflow: measured in ComfyUI's interface, a key that
is not a node broke the loader, and a node's `_meta` lost it on the next export. `plates` and
`output_colourspace` are the colour boundary's, below.

## The colour boundary

ComfyUI reads and writes a float EXR exactly, but it cannot read a multilayer one (a Blender
render has `ViewLayer.Combined.R` and no plain `R`), and its own colour conversions are fixed
matrices. So the worker does both, with PyOpenColorIO and the show's OCIO config as the
authority:

- **A layer out of a multilayer EXR.** A plate's entry under `plates` names the `layer`. The
  worker writes it into ComfyUI's input folder as a plain float32 EXR: `R`, `G`, `B` and `A`
  of a colour layer; `X`, `Y`, `Z` of a data layer such as normals as `R`, `G`, `B`; a
  one-channel layer such as depth in all three. Without `layer`, the file's own `R`, `G`, `B`
  are used.
- **Into the workflow's colour space.** With `workflow_colourspace` the layer is converted from
  the plate's own space to that one. The plate's own space is never an agent's to say, nor the
  list's: the list names the plate's OCIO role (`plate_role`, `scene_linear` when left out) and
  the show's config says what space the role is. A depth or normal layer is not converted.
  Alpha is carried as it is.
- **Back out.** With `output_colourspace` (what the workflow writes), every output is converted
  back into the plates' space (the config's `scene_linear` when no plate is converted) before
  it is hashed, in the type the workflow wrote it in. The converted file is the worker's own,
  in `comfyui/converted` of the scratch dir; ComfyUI's file is left as written, because a
  prompt ComfyUI answers from its cache names the same files again. HDR and negative values are kept: nothing
  is clamped. A workflow with converted plates of different spaces cannot say which to go back
  to, and is refused.

Every space and role is checked against the config at `scene.open`, so a wrong name is refused
before anything runs: `OCIO_CONFIG_MISSING` (the list converts and the worker has no config),
`OCIO_CONFIG_INVALID`, `COLOURSPACE_NOT_IN_CONFIG`, `ROLE_NOT_IN_CONFIG`,
`PLATE_ROLE_WITHOUT_CONVERSION`, and `OUTPUT_COLOURSPACE_AMBIGUOUS`. At the run, and in a dry
run from the plate's header alone: `PLATE_NOT_EXR`, `PLATE_UNREADABLE`, `LAYER_NOT_FOUND` (with
the file's layers in `data.layers`), `LAYER_REQUIRED` (a converted plate with no plain `R`,
`G`, `B` and no layer named), `NOT_A_COLOUR_LAYER` (a converted layer that is data),
`LAYER_NOT_AN_IMAGE`, and `PLATE_REQUIRED` (a node that converts given no plate, whose
`LoadImage` would otherwise run the workfile's own image unconverted); after it, `OUTPUT_NOT_EXR` where an output is to be converted back and is
not an EXR.

The run's record keeps the config's URI and the sha256 of its file (of its text, for a config
built into OCIO), the plates' space (`input_colorspace`), the outputs' space as kept and
published (`output_colorspace`), and each plate's layer and both spaces. A plate an earlier run
copied in is run again only if it was prepared as the open list and config would prepare it. The context
(`ComfyUiContext`) carries the first four, and `colour_metadata` checks them.

## Methods

| Method | What the worker does |
| :--- | :--- |
| `scene.open` | Reads the workflow and its list and checks them as above. Checkpoints are kept when the same file is opened again and dropped for another one or with `reset_checkpoints`. |
| `scene.inspect` | At `/`, lists the nodes that have editable inputs (every node when graph edits are allowed); at `nodes/<id>`, that node. A node path may start with `/` (`/nodes/<id>`) wherever one is taken; a path that is not one answers `INVALID_PATH`, its `expected` naming what is. An item is `{path, class_type, title, editable}`, and `fields` adds `inputs`. `query` filters by class. |
| `scene.mutate` | Applies a batch of ops atomically: a failed, cancelled or timed-out batch leaves the session's state as it was. `dry_run` checks the batch and runs nothing. |
| `scene.validate` | Runs the rules asked for (below). |
| `scene.checkpoint` | `create`, `rollback` and `list`. |
| `worker.ping`, `worker.cancel` | Answered by the common server. The ping carries the GPU's free and total VRAM once ComfyUI has reported it. |

An editable input is shown with its type, its bounds or choices (50 at most, then
`choices_total`) and its value, from ComfyUI's `/object_info`. The 2.1 MB of `/object_info`
never reaches the agent. A seed's bound is shown as 2^53 − 1, the most the wire carries.

## Ops

| Op | What it does |
| :--- | :--- |
| `set_param` | Sets one input of a node (`target` `nodes/<id>`, `param` the input). Only an input the list names (`NOT_EDITABLE` otherwise), and only a value its `/object_info` entry allows: `PARAM_TYPE_MISMATCH`, `PARAM_OUT_OF_RANGE`, or `-32008` for a model ComfyUI has not. |
| `create_node`, `delete_node`, `connect` | Only where the list has `allow_graph_edits`. `create_node` takes `node_type` as the class and `name` as the node id, under `/`. `delete_node` leaves the inputs the node fed unset. `connect` checks the output's type against the input's. |
| `queue_workflow` | Runs the open workflow (`workflow_uri` must be the workfile: `WORKFLOW_NOT_OPEN` otherwise). `patches` are applied first, judged as `set_param` is. `input_plates` (`{node_id: plate}`) copies each plate into ComfyUI's input folder under a name of the worker's and sets it on that `LoadImage`; its `<id>.image` must be in the list. Progress is streamed as `worker.progress`, one per sampler step. The result names the files (`files`), the seeds, and which seeds were derived. |
| `export` | Publishes the last run's images to `output_uri`, unchanged, and beside them, in the same batch, the run's snapshot as `<name>.comfy.json`. Several images need `####` in the name, filled from `0001`. Write-once, as every publish. |
| `free_vram` | `POST /free`, unloading the models and freeing memory unless told not to. |
| `add_sublayer`, `replace_sublayer`, `cook_or_render` | `UNSUPPORTED_OP`. |

ComfyUI's own refusals are answered by code: an unknown class or a model not in its list is
`-32008`; a GPU out of memory (`torch.OutOfMemoryError`, or a CUDA error that says "out of
memory") is `-32007` detail `OUT_OF_MEMORY`; any other refusal is `PROMPT_REFUSED` and a failed
run `EXECUTION_ERROR`, both `-32001`. A run ComfyUI says succeeded but writes no history for
within 10 s is `RUN_HISTORY_MISSING` (ComfyUI sends the success before it writes the history,
so the worker waits for it). A cancel interrupts the prompt in ComfyUI and the worker stays up.

## Seeds

A run of the same content makes the same image: measured, the same graph and seed gave a
byte-identical image, also after the models were unloaded and loaded again. For each input the
list names in `seeds` that no agent set, the worker sets a seed derived from the run's content:
the first 53 bits of the sha256 of the graph with the listed seeds left out, each plate's
sha256, and the input's name. A redelivered or retried event then makes the same image again,
whatever call it comes by. A seed an agent set is never replaced. The cost: two events with
the same inputs make the same image, so variation is asked for by setting a seed.

## Nodes that call outside services

ComfyUI ships nodes for paid outside services (331 of 1,044 classes, measured). One in a
workflow sends a plate or a prompt to that service. The worker refuses a workflow with one, at
`scene.open` and before every run, with `-32001` detail `CLOUD_NODE_REFUSED` and the nodes in
`data.removed`. With the refusal it writes `<name>.cloud_free.json` to the scratch dir, the
workflow without those nodes and with the inputs they fed left unset, and names it in
`data.cloud_free_uri`. A person opens that copy in their own ComfyUI, puts local nodes where
the removed ones were, and saves it as the template. The harness never runs the copy itself.

## Rules

| Rule | Fails when |
| :--- | :--- |
| `dependencies` | A node class or a model of the graph is not in ComfyUI. |
| `output_resolution` | An output is not `expected.resolution` (`[width, height]`). |
| `output_float` | An output is not a 32-bit float EXR. |
| `not_blank` | An output is one solid colour, judged per channel so a solid red frame counts (`SOLID_BLACK_OR_CENSORED_FRAME`), or has NaN or infinite pixels (`NON_FINITE_PIXELS`). |
| `colour_metadata` | The last run's record lacks the OCIO config's hash, the plates' space or the outputs' (`COLOUR_METADATA_MISSING`): no plate was converted in, or the outputs were not converted back. |
| `vram_headroom` | A warning, never a failure, below 1 GB free: ComfyUI offloads, so a run is slower, not failed. |

The output rules and `colour_metadata` fail with `NO_OUTPUTS` before any run. A rule the worker
does not have is refused (`UNKNOWN_RULE`), not passed.

## Checkpoints

A checkpoint is the session's whole state as JSON (kind `comfy_workflow_json`): the graph, the
inputs the session set, and the last run. A run's record holds what a rerun needs: the graph as
sent, every seed and whether it was derived, each model with its sha256 (taken once per file
and kept with its size and time of change; `null` where the worker cannot tell which file it
is: a name is unique only within a category, so a core loader's file is looked for in its own,
`checkpoints` for `ckpt_name`, and any other in all of them only when one file has the name),
each plate with its sha256 and the layer and colour spaces of the boundary (a plate copied in
by an earlier run and still set is the run's too), the OCIO config and the colour spaces
(above), the outputs with
theirs, and ComfyUI's version. ComfyUI's own history does not outlive a restart and its files
carry no graph, so this record is the one there is, and a publish carries its own copy. A
rollback restores the state with no ComfyUI call. The stack is kept in
`comfyui-checkpoints.json` in the scratch dir, so a respawned worker has it back.

## The recipe and the shipped template

`recipes/comfyui_plate_generate.yaml` has the ComfyUI agent make a plate from a render: one run
with the render on the plate node and the prompt patched, the rules `output_resolution`,
`output_float`, `not_blank` and `colour_metadata`, a publish to
`publish/plates/comfyui/<version>/<shot>_plate.exr` with its snapshot beside it, and `free_vram`
last; when validation fails it publishes nothing. Its parameters are the shot, `plate_uri`,
`prompt` and `resolution` (`"[width, height]"`). It is run by hand or on a schedule:

```sh
pnpm harness run --recipe recipes/comfyui_plate_generate.yaml \
  --param show=SYNTH --param sequence=s000 --param shot=sh000 \
  --param plate_uri=shows://SYNTH/s000/sh000/render/lighting/v001/sh000_lighting_v001.1001.exr \
  --param "prompt=a misty forest clearing at dawn" --param "resolution=[640, 360]"
```

The agent's workfile is `shows://<show>/<sequence>/<shot>/comfyui/<shot>_plate.json`
(`agents.json`). `recipes/comfyui/plate_img2img.json` and its `.bjorn.json` are the template a
shot's copy starts from: SDXL img2img in four steps, the render's `ViewLayer.Combined` taken out
and converted to sRGB-encoded Rec.709 (what such a model expects), the output converted back to
the plate's space, the prompt, seed and denoise editable, the seed derived. Its model,
`sd_xl_turbo_1.0_fp16.safetensors`, is an example: the show's copy names the file the show has,
whose licence is the show's to check (many SDXL models are for non-commercial use only).

The boundary keeps values past 1.0, but this workflow does not: ComfyUI's VAE decode clamps its
image to 0..1, so the published plate's highlights stop at 1.0 in the plate's space.

The shipped agent's command passes no `--ocio-config`, so the worker reads `OCIO`: set it to the
show's config (as `VFX_COMFYUI` names ComfyUI), or every open of this workfile is refused with
`OCIO_CONFIG_MISSING`, since its list converts colour.

An export hands `comfyui.plate.ready` on to `recipes/nuke_plate_comp.yaml`, the Nuke agent's,
which Phase 4 writes. Until then, and on a machine where the Nuke agent's sidecar cannot start, the
orchestrator takes the handoff, fails to start that sidecar, retries it with backoff and
dead-letters it once its attempts are spent; it waits there for a replay once Nuke can take it.

## Not built yet

<span class="bj-badge bj-badge-planned">Planned</span>

- **The shot's colour from the shot record** (ADR-036): today the show's config comes from
  the worker's flag and the plate's role from the list; once a shot record exists, both can
  come from it.
- **Remote mode**: attaching to a ComfyUI elsewhere. Not measured.
