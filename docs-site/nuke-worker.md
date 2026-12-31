# The Nuke worker

The Nuke worker (`packages/sidecars/nuke-worker`) is the sidecar that runs inside Nuke. This
page covers what it needs, how to start it, what each method and op does in a Nuke script, its
three validation rules, its checkpoints, and the shot's comp the Nuke agent's recipe runs.

## What it is

It is the [sidecar protocol](sidecar-protocol.md) on top of Nuke's Python and TCL, and it runs
inside Nuke's terminal mode (`nuke -t`), with no window. It is built on the same server as the
[mock worker](mock-worker.md) and the [Blender worker](blender-worker.md)
(`packages/sidecars/common-py`): the framing, the token check, the single-mutation lock, the
idempotency cache, `timeout_ms`, `worker.ping`, `worker.cancel` and the path jail are shared.

It is built on **Nuke Indie 17.0v3** and tested on it and on **17.1v3** (Python 3.11), the Nuke
on the development machine. Two things follow from that:

- **Everything is done by name.** Nuke Indie hands Python ten `Node` objects and then `None`.
  So the worker asks for none: it lists, reads, sets, connects and renders by node name,
  through `nuke.tcl`, `nuke.knob` and `nuke.execute`. A full licence takes the same calls, so
  one code path runs on every licence.
- **No full licence has run it.** What this page says was measured on Indie. On a full Nuke
  the worker opens `.nk` scripts where Indie opens `.nkind`; nothing else differs in the code,
  and none of it has been run there.

Whether an agent may run on an Indie licence at all is a studio's own reading of Foundry's
terms.

## Installing what it needs

Nuke brings its own Python, which has neither pydantic nor the project's packages. One command
installs what is missing into a folder beside the worker, one folder per Python version
(`packages/sidecars/nuke-worker/.deps/py311`):

```sh
uv run python packages/sidecars/nuke-worker/install_deps.py --nuke <path to Nuke> --nuke-arg=--indie
```

Without `--nuke` it uses the Nuke that `VFX_NUKE` names, or `nuke` on the `PATH`. `--nuke-arg`
is a flag Nuke itself needs to start, `--indie` on an Indie licence; without it the flags are
read from `VFX_NUKE_ARGS`. The command starts Nuke once, to ask which Python it has, and
installs `pydantic` and `jsonschema` at the versions `uv.lock` pins for the rest of the
project, with what they depend on. Nothing inside the Nuke install is changed, and the
project's own packages are read from the checkout. Run it once for each Nuke version you use,
and again after `uv.lock` changes those versions.

A worker started without that folder exits with code 1 and prints this command.

## Starting it

```sh
export VFX_SIDECAR_AUTH_TOKEN="<any string you make up>"
nuke --indie -t packages/sidecars/nuke-worker/worker.py \
  --tcp-port 9400 --dcc nuke --shot sh010 --scratch-dir <dir> --allowed-root <show root>
```

What follows the script are the [standard flags](mock-worker.md#starting-it), without the two
that are mock only. `--dcc` must be `nuke`: anything else exits with code 2. Leave `--indie`
out on a full licence. Every file the worker reads or writes must lie under `--scratch-dir` or
an `--allowed-root`, so the show's root is one. A start takes about three seconds.

Under the orchestrator, the shipped [`agents.json`](configuration.md#agentsjson) names
`nuke -t packages/sidecars/nuke-worker/worker.py` as the Nuke agent's `sidecar_cmd`, and the
supervisor adds the flags. `nuke` must be on the `PATH` of the orchestrator, or the command
must name it by its full path; on an Indie licence add `"--indie"` before `"-t"`. The shipped
entry has no `workfile` template, since the script's extension depends on the licence: add one
for your site (`.nk` or `.nkind`), or let an event name the workfile.

!!! warning "A script is code"
    A Nuke script can hold Python that Nuke runs when it opens the script or renders it
    (`onScriptLoad`, a Write's `beforeRender`), and Nuke has no switch for that. A workfile is
    as trusted as a program. The worker itself never sets such a knob, and refuses text Nuke
    would run (see [Setting a value](#mutate-ops)).

## The script and the copies

`scene.open` opens the script that `workfile` names: a `.nkind` on an Indie licence, a `.nk`
on a full one. Indie saves every script encrypted as `.nkind` and opens nothing else in
terminal mode, so a script cannot be shared between the two. Nothing the worker does afterwards
writes the workfile: a mutation changes the script in memory, and what leaves the worker is
what an `export` renders.

Nuke's undo is off in terminal mode, so every `scene.mutate` first saves the script to a copy
in `--scratch-dir`. A batch that fails, and a dry run, open that copy again when they had
changed the script. A batch that succeeds keeps the copy as its [checkpoint](#checkpoints). A
save takes about 10 ms and a reopen about 20 ms on a small script.

A workfile that is not there is answered `-32001` with detail `WORKFILE_NOT_FOUND`, and one
Nuke cannot open with `WORKFILE_UNREADABLE` and Nuke's own sentence as the `reason`: a script
of the other licence's kind, a file that is no script, a path with a `[` or a `$` in it (Nuke
would run it as TCL). Nuke empties its script before it reads another, so after a refusal the
worker opens the session's own script again, from a copy it saved first.

## Methods

| Method | What the worker does |
| :--- | :--- |
| `scene.open` | Opens the script. Checkpoints are kept when the same file is opened again, however its path is spelt, and dropped for another workfile or with `reset_checkpoints`. |
| `scene.inspect` | Lists the nodes at and under the target, down to `depth`. `limit` (default 100) caps the list. |
| `scene.mutate` | Applies a batch of ops atomically. A failed batch leaves the script as it was and no file. `dry_run` checks the batch, applies nothing and writes nothing. |
| `scene.validate` | Runs the rules asked for: `read_files`, `expected_aovs`, `frame_range`. |
| `scene.checkpoint` | `create`, `rollback` and `list`. |
| `worker.ping`, `worker.cancel` | Answered by the common server, also while Nuke works. |

A target is a node's name: `Read_FX_Smoke`, or `Group1.Blur1` for a node inside a group. `/` is
the script itself, Nuke's Root. A name is letters, digits and `_`, starting with no digit;
anything else is answered `-32001` with detail `INVALID_PATH`, and a node that is not there with
`NODE_NOT_FOUND`. Any scene call before a script is open is `NO_SCENE_OPEN`.

### Inspect

An item is `{ "path", "type" }`.

- `type` is the node's class (`Read`, `Grade`, `Write`, `Group`), and `Root` for `/`. `query`
  filters by it, in either case.
- Under `/` are the nodes at the script's top, by name; under a group, the nodes inside it.
- `fields` picks what an item carries besides `path`, among `type` and `properties`. A node's
  `properties` are `inputs`, the node at each input (`null` at one that is not connected), and
  `knobs`, the node's own knobs with their values (the first hundred). Of `/` they are the
  Nuke version, whether it is Indie, and the script's `first_frame`, `last_frame`, `fps` and
  `format`.
- A knob's value is what Nuke prints for it, made a JSON value: a number, a list of numbers, a
  boolean, or text (a name, a file, an expression in braces). Nuke prints ten significant
  digits.
- With `target` `/` and `fields` `["dcc_context"]`, the answer is one item,
  `{ "dcc_context": ... }`: the script's `NukeContext` (see [Contracts](contracts.md)).

    | Field | What it holds |
    | :--- | :--- |
    | `nk_dirty` | Whether a mutation has changed the script since it was opened |
    | `read_node_versions` | Each Read at the script's top and the file its `file` knob names, the first hundred by name |
    | `write_node` | The first Write at the top by name, empty where there is none |
    | `expected_aovs` | The layers the last `expected_aovs` rule was asked for |
    | `slapcomp_uri` | The newest preview a `cook_or_render` wrote, once there is one. A rollback takes it out: the preview may show the script it undid |

  The host asks for it after it opens the workfile and after each mutation or rollback. It
  reads names and knobs' text, opens no file and renders nothing: well under a second on a
  script of 2,000 Reads.

### Mutate ops

| Op | What it does in Nuke | Refused with `-32001` when |
| :--- | :--- | :--- |
| `set_param` | Sets the knob `param` of the node `target` (patching a Read to another version is this op on its `file`) | `NODE_NOT_FOUND`, `PARAM_NOT_FOUND`, `PARAM_READ_ONLY` (the script's own `name`), `PARAM_TYPE_MISMATCH`, `UNSUPPORTED_PARAM_TYPE`, `NODE_EXISTS` (a name that is taken) |
| `create_node` | Makes a node of class `node_type` named `name` at the script's top, connected to nothing, and sets `params` as its knobs. `parent` is `/` | `UNSUPPORTED_TARGET` (another parent), `UNSUPPORTED_NODE_TYPE`, `NODE_EXISTS`, `INVALID_PATH` (the name) |
| `delete_node` | Deletes a node. Nuke joins what it fed to what fed it | `NODE_NOT_FOUND`, `UNSUPPORTED_TARGET` (`/`) |
| `connect` | Connects the node `from` to input `to_input` of the node `to` | `NODE_NOT_FOUND`, `INVALID_CONNECTION` (a `from_output` other than 0, an input the node does not have, a loop) |
| `cook_or_render` | Renders a Write into the scratch dir: the slapcomp preview (see below) | `NODE_NOT_FOUND`, `UNSUPPORTED_TARGET` (no Write), `RENDER_FAILED` |
| `export` | Renders a Write to `output_uri` (see below) | `NODE_NOT_FOUND`, `UNSUPPORTED_TARGET`, `UNSUPPORTED_EXPORT_FORMAT`, `PUBLISH_IMMUTABLE`, `EXPORT_FAILED` |
| `add_sublayer`, `replace_sublayer`, `queue_workflow`, `free_vram` | Nothing: a Nuke script has no meaning for them | Always, with `UNSUPPORTED_OP` |

Any op that names a path outside the jail is refused with `PATH_OUTSIDE_SANDBOX`. A mutation on
a script opened `read_only` is refused with `READ_ONLY`, and one that cannot save its copy first
with `CHECKPOINT_FAILED`. `error.data.op_index` says which op of the batch was refused.

**Setting a value.** By name a knob is set from text, and Nuke takes almost any text: `abc`
into a number is kept as an expression, `maybe` into a checkbox becomes `false`, a layer that
does not exist becomes `none`. So the value must be of the JSON type the knob's class holds,
and the worker reads the knob back after setting it and refuses what Nuke changed on the way
(`PARAM_TYPE_MISMATCH`, with what fits in `error.data.expected` or what Nuke holds in
`error.data.reason`):

- A number, or a list of numbers, for a numeric knob (`size`, `white`, `translate`, the
  script's `first_frame`). A whole-number float is an integer, and a boolean is not a number.
  Text is refused, so an expression cannot be set.
- A boolean for a checkbox (`disable`).
- A string for a text knob (`label`). One with a `[` in it is refused: Nuke would run what the
  brackets hold as TCL, which reaches Python. So is one with a TCL variable in it (`$name`,
  `${name}`): a Text node's message is evaluated when it renders, and `$env(NAME)` would
  draw the worker's environment into a frame. A `$` before anything else is a dollar sign.
- The name of an item, a layer, a channel or a format for the knobs set that way (`filter`,
  `channels`, `format`). A name Nuke does not know is refused.
- A file path for a file knob (a Read's or a Write's `file`): absolute and inside the jail,
  with the frame token as `####` or `%04d`. A `[` or a `$` is refused, for the same reason,
  and a backslash is written as `/`, since Nuke reads it as an escape.
- `name` renames the node, and its target changes with it. A name that is taken is
  `NODE_EXISTS`: Nuke would leave two nodes answering to it. A name that a knob beside it
  has is taken too (`fps`, `format` at the script's top): Nuke would go on reading it as
  the knob, and the node could not be found.

A knob that holds code Nuke runs by itself (`beforeRender`, `knobChanged`, `onScriptLoad`) is
never set: `UNSUPPORTED_PARAM_TYPE`, as for the knob classes with no plain value (a roto
shape, a lookup curve).

**Creating.** In a script a node is made by the TCL command of its class's name, so
`node_type` must be a class name with a capital first letter (`Blur`, `Merge2`, `Shuffle`),
which no TCL command of Nuke's own has. `Group`, `LiveGroup`, `Gizmo`, `Precomp` and `Root` are
refused. A name that a node or a knob of the script already has is `NODE_EXISTS`: Nuke would
number the duplicate. A
knob in `params` that the node does not have is `PARAM_NOT_FOUND`, where Nuke would only warn.

### Preview and export

Both render a Write node with `nuke.execute`, over `frame_range` or, without one, the script's
own range (an expression in it worked out). A frame number past 2,147,483,647 is refused:
Nuke does not count that far. So is a range of more than 1,000,000 frames: Nuke lists every
frame of a range before it looks at the Write, and for a billion frames that took 8 GB and
five to ten seconds, measured, to refuse a file that takes one frame. The Write's own `file`
knob is left as it was: the worker points the Write at its own path for the render and puts
the knob back.

`cook_or_render` writes the slapcomp preview into the scratch dir, as an image sequence of the
Write's own file type: its `file_type` knob where that is set, as Nuke goes by it, else its
file's extension, else EXR. Its entry in `outputs` has `preview_uri` (the
files, with `%04d` for the frame), `frame_range` and `preview: true`, and no `artifact_uri`: a
preview is no export, and starts no [handoff](sessions-and-dispatch.md#handoffs). A Write keeps
its newest preview; the one before is removed. When a later call of the same event is held for
approval, the request [names that preview](approvals.md#the-preview).

`export` renders to `output_uri`:

- With a frame token in the file's name (`sh010_comp.####.exr` or `sh010_comp.%04d.exr`) it is
  one file a frame. Without one it is one file, for one frame or a movie.
- The file type is the name's extension. A Write whose `file_type` knob is set to another type
  is refused with `UNSUPPORTED_EXPORT_FORMAT`: Nuke goes by the knob, and the name would lie.
  (`jpg` is the knob's `jpeg`, `tif` its `tiff`, `tga` its `targa`, `mp4` its `mov`.)
- At most 100,000 frames in one export of a file a frame; a movie has the limit of any
  render, 1,000,000.
- The jail and write-once publishing apply, as for the [USD worker](usd-worker.md#export): a
  second export into a published version folder is `PUBLISH_IMMUTABLE`. Outside the publish
  prefixes a file already there is replaced.
- Every frame is written under a temporary name and moved to its place when the whole batch
  went through. A failed batch leaves no frame and no folder it made, and a worker that was
  killed mid-render leaves no version folder, so a retry can have the version. What a
  killed worker does leave is the frames it had rendered, as hidden files
  (`.<name>.<pid>.<op>.tmp.<ext>`) in the nearest folder that was there before the export:
  nothing removes them yet.
- A render that fails is `EXPORT_FAILED` (or `RENDER_FAILED` for a preview) with Nuke's own
  sentence as the `reason`: a Read whose file is not there, no channels to write, a format
  larger than Nuke Indie renders.

The result's `outputs` has one entry per export, with `artifact_uri` (the `output_uri` as sent)
and `frame_range`.

!!! note "A Blender render has an empty `rgba`"
    A multilayer EXR from Blender holds its beauty pass in the layer `ViewLayer_Combined`, and
    its `rgba` is empty. A Write of `rgba` on such a Read fails with "No channels selected"
    until a Shuffle brings that layer into `rgba`. Set the Shuffle's `in` after it is
    connected: Nuke knows a layer only once a Read has shown it.

### Validation

Three rules. Each looks at the Read nodes at the script's top that are not disabled, and
renders nothing. A range written as an expression is worked out; a Read whose range gives no
number is a `MISSING_FILE` issue, and such a script range a `FRAME_RANGE_MISMATCH`.

| Rule | What it checks | Issue code | Issue `target` |
| :--- | :--- | :--- | :--- |
| `read_files` | Every file a Read names is there, for each frame from its `first` to its `last` | `MISSING_FILE` | The Read |
| `expected_aovs` | Each layer or channel in `expected.expected_aovs` is carried by some Read, or by the Read it is named with (`roto.rgba.red`). The layers are read from the files' headers | `MISSING_AOV` | `/` |
| `frame_range` | The script's frame range is `expected.frame_range` | `FRAME_RANGE_MISMATCH` | `/` |

An issue fails the call with `-32002`: `data.detail` is the first issue's code and
`data.issues` has the issues, at most 100, with the count in `data.issues_total` when there
were more. A `MISSING_AOV` issue names the layer that is missing and the layers the Reads do
carry.

A Read whose file is not there is left out of `expected_aovs`: Nuke answers `rgba` for it,
which the file may not have. Ask for `read_files` beside it.

Two things are refused with `-32001` rather than passed, since a check that did not run must
not look like one that passed: a rule name the worker does not have (`UNKNOWN_RULE`), and a
rule without its `expected` value (`EXPECTED_MISSING`).

## Checkpoints

A checkpoint is a copy of the script, saved in `--scratch-dir`. The rest is as for the
[mock worker](mock-worker.md#checkpoints), by the same code:

- A `scene.mutate` keeps the copy it saved before the batch as its checkpoint, unless
  `auto_checkpoint` is `false`; `scene.checkpoint` with `create` saves one of the script as it
  is. Named `chk_nuke_<shot>_<6-digit counter>`, the last 10 kept. A copy that no checkpoint
  names any more is deleted.
- `rollback` opens the named checkpoint's copy, or the newest, and drops the ones made after
  it. An unknown name is `-32004` with detail `CHECKPOINT_NOT_FOUND`, and a copy Nuke cannot
  open `CHECKPOINT_CORRUPT`, with the script left as it was.
- A checkpoint holds the idempotency results of the mutations its script contains, so after a
  rollback the undone work can be sent again with the same keys.
- They are listed in `nuke-checkpoints.json` in `--scratch-dir`. A respawned worker that opens
  the same workfile has them back, and the supervisor rolls it back to the newest. A
  checkpoint whose copy is gone, or was saved under the other kind of licence, is not used.

Every save moves the script's own name to the file written; the worker puts it back to the
workfile each time, so an expression that reads the script's name or folder goes on working. A
rollback does not take back a file an export wrote.

## While Nuke works

A node made on a second thread cannot be found by name, so Nuke's calls stay on its main
thread and the worker runs the server beside it:

- `worker.ping` and `worker.cancel` are answered while Nuke saves, opens or renders, and the
  worker sends `worker.progress` every five seconds, which keeps the supervisor's watchdog and
  the bus message's deadline from running out.
- Nuke does one thing at a time: a second call, a read too, waits for the one that runs.
- A call that is cancelled or times out while it waits is dropped, and the worker goes on.
- A render cannot be stopped: `nuke.cancel()` from the server's thread returned at once and
  the render wrote every frame. So a call that is cancelled or times out while Nuke works on
  it is answered (`-32001` `CANCELLED`, or `-32003`), and then the worker ends its own process
  with exit code 70. The supervisor respawns it and rolls it back to the newest checkpoint, as
  after any crash.
- A call that was cancelled moves no rendered frame into place.

## A shot's comp

`recipes/nuke/shot_comp.py` writes a shot's comp script. It runs inside the Nuke that will open
the script, since an Indie licence writes `.nkind` and opens nothing else:

```sh
nuke --indie -t recipes/nuke/shot_comp.py --out <folder>/sh010_comp --frames 1001-1024 --size 640x360
```

It writes `<out>.nkind` on Indie and `<out>.nk` otherwise, and does not write over a file that is
there. `--fps` (24), `--beauty` (`ViewLayer_Combined`) and `--matte` (`ViewLayer_CryptoObject00`)
name the rate and the render's two layers. `--roto` takes the place of `--matte` where the client
sent a roto ([below](#keyed-by-a-clients-roto)). Nuke keeps for itself a frame range at the end of
its command line, so `--frames 1001-1024` goes before another flag.

In the script:

- the Reads `background`, `plate` and `render`, with no file and the shot's range;
- the render's beauty and cryptomatte layers shuffled to rgba (`beauty`, `crypto`);
- the matte, the coverage of the cryptomatte's first two ranks (`matte`), since a Blender
  render without a transparent film has no alpha;
- the plate over the background, and the beauty over that, both through the matte
  (`plate_over`, `render_over`);
- the Write `out`, an H.264 movie: the preview and the published movie come from it.

A Read with no file renders black without an error, so the `read_files` rule is what catches
a Read the agent did not set.

`recipes/nuke_shot_comp.yaml` drives it. The agent sets the three Reads' `file`, validates
(`read_files`, `expected_aovs`, `frame_range`), renders the preview of `out`, finds the first
free version under `publish/comp/` with a dry run, and exports the movie there. The recipe asks
for approval, so the export waits for a person (`bjorn approve`), after an orchestrator restart
too. The request names the preview's movie, and `bjorn approve` lists it under the request.
The held call sets the three files again before it exports, since a run in between may have
pointed the script at others. It sets nothing else: any other knob changed in between reaches
the movie. The agent opens the script as its workfile where its entry in `agents.json` names
it, for example
`"workfile": "shows://{{show}}/{{sequence}}/{{shot}}/comp/{{shot}}_comp.nkind"` on Indie. The
shipped entry names none.

A local model (`gemma4:12b`, on Ollama) has run the recipe by hand on the synthetic shot, as far as
the approval: seven requests, nothing refused, the export held with its three files. Given a render
version that does not exist, it stopped at the failed validation and published nothing. That is
three runs of one model on one shot.

### Keyed by a client's roto

A client's roto is a matte of the part of the plate a new background goes into: 1 there, 0 on
what stays. `--roto <channel>` writes a script that is keyed by it:

```sh
nuke --indie -t recipes/nuke/shot_comp.py --out <folder>/sh010_comp --frames 1001-1024 --size 640x360 --roto forward.v
```

- There is a fourth Read, `roto`. It reads the file's values as they are (`raw`), so the soft
  edge of an 8-bit roto keeps its value.
- The plate goes over the background everywhere but in the roto (`plate_over`).
- The render goes over that by its own alpha (`render_over`), so it has to be rendered with a
  transparent film. Its alpha has the hero's shadow in it, which a cryptomatte has not.

`<channel>` is the matte's channel as Nuke names it:

| The matte in the file | `--roto` |
| :-- | :-- |
| One channel `V`, a grey EXR from Blender | `forward.v` |
| One channel `Y`, or red, green and blue alike | `rgba.red` |
| The alpha | `rgba.alpha` |
| A layer of its own, for example `matte.bg` | `matte.bg` |

A roto without that channel gives the plate with no background, and no error. The
`expected_aovs` rule catches it when the channel is among the names it is given with its Read, as
`roto.rgba.red`. Without the Read, an `rgba` channel that another Read has would pass.

The roto has to be the plate's size. Nothing scales it, and no rule compares the two: a roto of
half the size keys the background in at the wrong place, with no error.

`recipes/nuke_shot_comp_roto.yaml` drives this script, step for step as `nuke_shot_comp` drives the
other: it sets four Reads, and the held export carries all four. It takes `roto_uri`, and
`roto_channel`, the channel the script was written with, which it puts among the `expected_aovs`
as the roto's own (`roto.<channel>`), with the render's beauty layer (`beauty`, default `ViewLayer_Combined`). `nuke_shot_comp` sets no
`roto`, so on this script it stops at `read_files`. The end-to-end test runs the recipe on a real
Nuke with a scripted model, to the published movie. A real model has run it by hand, to a published comp.

## What is not built or not measured

!!! note "Planned"
    - A full Nuke licence, Linux and macOS: none has run the worker.
    - A script of a production's size, gizmos, and a missing plugin (`-32008`).
    - Nodes are made at the script's top only, and the rules and the context look at the Reads
      there, not at those inside groups.
    - The frame server is not used: a render runs in the worker's own Nuke.
    - `nightly_slapcomp` and `nuke_plate_comp` on the worker, and Phase 4's acceptance test.

## Testing it

The tests (`tests/contract/test_nuke_worker.py`, and one under the real supervisor in
`tests/orchestrator/supervisor.test.ts`) run inside a real Nuke and build their scripts with
it. They are skipped where `VFX_NUKE` is not set, and where the Nuke it names runs no script
(no licence, or a build past its date):

| Variable | What it names |
| :--- | :--- |
| `VFX_NUKE` | The Nuke to test with |
| `VFX_NUKE_ARGS` | The flags that Nuke needs to start: `--indie` on an Indie licence |

`tests/e2e/nuke_comp.bus.test.ts` runs [the comp's recipe](#a-shots-comp) on the whole system
with a scripted model, in the same Nuke and on the live bus (`pnpm bus:up`), and reads the
published movie back in Nuke.

`tests/contract/test_nuke_values.py` tests the parts with no Nuke in them (a value for a knob,
a frame token in a file name) and runs everywhere. CI has no Nuke: the tests inside one run on
the development machine only.
