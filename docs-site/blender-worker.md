# The Blender worker

The Blender worker (`packages/sidecars/blender-worker`) is the sidecar that runs inside
Blender. This page covers what it needs, how to start it, what each method and op does in a
`.blend` file, its four validation rules, and its checkpoints.

## What it is

It is the [sidecar protocol](sidecar-protocol.md) on top of `bpy`, Blender's Python API, and it
runs inside Blender itself, started in the background with no window. It is built on the same
server as the [mock worker](mock-worker.md) and the [USD worker](usd-worker.md)
(`packages/sidecars/common-py`): the framing, the token check, the single-mutation lock, the
idempotency cache, `timeout_ms`, `worker.ping`, `worker.cancel` and the path jail are shared.

It is built against Blender 4.2 LTS, whose Python is 3.11, and a smoke test runs the whole path
once on Blender 5.2 (Python 3.13).

## Installing what it needs

Blender brings its own Python, which has neither pydantic nor the project's packages. One
command installs what is missing into a folder beside the worker, one folder per Python
version (`packages/sidecars/blender-worker/.deps/py311`):

```sh
uv run python packages/sidecars/blender-worker/install_deps.py --blender <path to blender>
```

Without `--blender` it uses the Blender that `VFX_BLENDER` names, or `blender` on the `PATH`.
It installs `pydantic` and `jsonschema` at the versions `uv.lock` pins for the rest of the
project, with what they depend on. Nothing inside the Blender install is changed, and the
project's own packages are read from the checkout. Run it once for each Blender version you
use, and again after `uv.lock` changes those versions.

A worker started without that folder exits with code 1 and prints this command.

## Starting it

```sh
export VFX_SIDECAR_AUTH_TOKEN="<any string you make up>"
blender --background --python packages/sidecars/blender-worker/worker.py -- \
  --tcp-port 9400 --dcc blender --shot sh010 --scratch-dir <dir> --allowed-root <show root>
```

What follows `--` are the [standard flags](mock-worker.md#starting-it), without the two that
are mock only. `--dcc` must be `blender`: anything else exits with code 2. Every file the
worker reads or writes must lie under `--scratch-dir` or an `--allowed-root`, so the show's
root is one.

Under the orchestrator, the shipped [`agents.json`](configuration.md#agentsjson) names this
command as the Blender agent's `sidecar_cmd`, and the supervisor adds the flags. `blender` must
be on the `PATH` of the orchestrator, or the command must name it by its full path.

Two choices are left to the command line:

- Add `--factory-startup` after `--background` to keep the user's add-ons and startup file out
  of the worker. The tests do.
- Python scripts inside a `.blend` file run only if Blender was started with
  `--enable-autoexec`. By default they do not, and a workfile that comes from elsewhere should
  stay that way.

## The file and the copies

`scene.open` opens the `.blend` file that `workfile` names. Nothing the worker does afterwards
writes that file: a mutation changes the scene in memory, and what leaves the worker is a USD
file that an `export` writes.

Blender in the background has no undo the worker could lean on, so every `scene.mutate` first
saves the scene to a copy in `--scratch-dir`. A batch that fails, and a dry run, open that copy
again when they had changed the scene. A batch that succeeds keeps the copy as its
[checkpoint](#checkpoints). So a mutation costs one save of the file, and a rollback one load.

A workfile that is not there is answered `-32001` with detail `WORKFILE_NOT_FOUND`, and one
that is not a `.blend` file Blender can read with `WORKFILE_UNREADABLE`. Either leaves the
scene that was open as it was.

A file a newer Blender saved is the usual unreadable one, and Blender does not say so: 4.2
calls a scene saved by 5.x "not a blend file", because the start of the file changed in
5.0. The first bytes of a `.blend` name the Blender that wrote it, so when Blender has
refused a file the worker reads them, and the refusal's `reason` is then "saved by Blender
5.1, which is newer than this worker's Blender 4.2". A file Blender opens is never
second-guessed: it opens many that a newer one saved. The cure is a worker on that Blender
or a newer one (`sidecar_cmd` in `agents.json`).

## Methods

| Method | What the worker does |
| :--- | :--- |
| `scene.open` | Opens the `.blend` file. Checkpoints are kept when the same file is opened again, however its path is spelt, and dropped for another workfile or with `reset_checkpoints`. |
| `scene.inspect` | Lists the datablocks at and under the target, down to `depth`. `limit` (default 100) caps the list. |
| `scene.mutate` | Applies a batch of ops atomically. A failed batch leaves the scene as it was and no file. `dry_run` checks the batch, applies nothing and writes nothing. |
| `scene.validate` | Runs the rules asked for: `unapplied_transforms`, `camera`, `frame_range`, `missing_textures`. |
| `scene.checkpoint` | `create`, `rollback` and `list`. |
| `worker.ping`, `worker.cancel` | Answered by the common server, also while Blender works. |

A target names a datablock by its kind and name: `objects/<name>`, `collections/<name>`,
`cameras/<name>` (a camera's data, not the object that carries it) or `scenes/<name>`. `/` is
the file. A target of another shape is answered `-32001` with detail `INVALID_PATH`, and a
datablock that is not there with `NODE_NOT_FOUND`. Any scene call before a file is open is
`NO_SCENE_OPEN`.

### Inspect

An item is `{ "path", "type" }`.

- `type` is `FILE`, `SCENE`, `COLLECTION`, `CAMERA_DATA`, or for an object its own type
  (`MESH`, `CAMERA`, `EMPTY`, `LIGHT` and so on). `query` filters by it, in either case.
- Under `/` every scene, collection, object and camera of the file is listed. Under a scene or
  a collection, its collections and objects; under an object, its children. An object linked
  into two collections is listed once.
- `fields` picks what an item carries besides `path`, among `type` and `properties`.
  `properties` is a few values of each kind:

    | Kind | Properties |
    | :--- | :--- |
    | Object | `location`, `rotation_euler`, `scale`, `parent`, `data` (its camera, as a target), `collections`, `hide_render` |
    | Collection | `children`, `objects` |
    | Camera | `type`, `lens`, `sensor_width`, `clip_start`, `clip_end` |
    | Scene | `frame_start`, `frame_end`, `frame_current`, `fps`, `camera` |

- With `target` `/` and `fields` `["dcc_context"]`, the answer is one item,
  `{ "dcc_context": ... }`: the file's `BlenderContext` (see [Contracts](contracts.md)), with
  the active scene, its view layer, its camera object (empty where it has none) and
  `export_collections`, the collections of the active scene that an `export` can name. The
  list holds the first hundred by name, to keep a session's state small. For a scene with
  more, inspect `scenes/<name>` with `query` `COLLECTION` and a `limit`: that listing says
  when it is cut short (`truncated`, `total_matched`).

  The host asks for it after it opens the workfile and after each mutation or rollback, and
  keeps the answer in the session's state. So it evaluates nothing: about 1 ms on a scene of
  2,000 collections.

!!! note "Planned"
    There is no reading a property by its path: only the ones in the table are answered.

### Mutate ops

| Op | What it does in Blender | Refused with `-32001` when |
| :--- | :--- | :--- |
| `set_param` | Sets the property `param` of the datablock `target` | `NODE_NOT_FOUND`, `PARAM_NOT_FOUND`, `PARAM_READ_ONLY`, `PARAM_TYPE_MISMATCH`, `UNSUPPORTED_PARAM_TYPE`, `NODE_EXISTS` (a name that is taken) |
| `create_node` | Adds an object named `name` to the collection `parent`, or to a scene's own collection, and sets `params` as its properties. `node_type` is `EMPTY` or `CAMERA` | `NODE_NOT_FOUND` (the parent), `UNSUPPORTED_TARGET` (a parent that is no collection or scene), `UNSUPPORTED_NODE_TYPE`, `NODE_EXISTS`, `INVALID_PATH` (the name) |
| `delete_node` | Removes an object or a collection | `NODE_NOT_FOUND`, `UNSUPPORTED_TARGET` (a scene, a camera's data, or a collection in no scene's collections) |
| `export` | Writes a USD file (see below) | `NODE_NOT_FOUND`, `UNSUPPORTED_TARGET`, `UNSUPPORTED_EXPORT_FORMAT`, `PUBLISH_IMMUTABLE`, `EXPORT_FAILED` |
| `connect`, `add_sublayer`, `replace_sublayer`, `cook_or_render`, `queue_workflow`, `free_vram` | Nothing: a Blender file has no meaning for them in this phase | Always, with `UNSUPPORTED_OP` |

Any op that names a path outside the jail is refused with `PATH_OUTSIDE_SANDBOX`. A mutation on
a file opened `read_only` is refused with `READ_ONLY`, and one that cannot save its copy first
with `CHECKPOINT_FAILED`. `error.data.op_index` says which op of the batch was refused.

**Setting a value.** `param` is the property's path from the datablock: `location`,
`data.lens` on a camera object, `frame_start` or `render.filepath` on a scene. The value must
fit the property as Blender declares it:

- A number inside the property's hard limits. Blender by itself would clamp a lens of `0.5` to
  `1.0` and say nothing; the worker refuses it with `PARAM_TYPE_MISMATCH`, and
  `error.data.expected` says what fits. A whole-number float is an integer, and a boolean is
  not a number.
- A list of numbers of the property's length, for a vector such as `location`.
- A string, or one of an enum's names (`rotation_mode: "ZXY"`).
- For a property that points at a datablock, its target: `camera: "objects/shotcam"` on a
  scene.
- A file path (`render.filepath`) goes through the jail like every other path, so it is an
  absolute path inside an allowed root.
- `name` renames the datablock, and its target changes with it. The name must be one Blender
  would keep as sent: 1 to 63 bytes, no `/`, and not taken by another datablock of the kind
  (`NODE_EXISTS`).

A property that is not there is `PARAM_NOT_FOUND`, one Blender does not let be set
`PARAM_READ_ONLY`, and a matrix or a set of flags `UNSUPPORTED_PARAM_TYPE`.
Setting `frame_start` past `frame_end` moves the end with it, as Blender does: set the end
first, or both in one batch and read them back.

**Creating.** A camera object gets camera data of the same name (`cameras/<name>`). A name
that an object already has is `NODE_EXISTS`: Blender would number the duplicate. It would also
shorten a name over 63 bytes, so the worker refuses such a name with `INVALID_PATH` rather
than answer a path that does not exist.

**Deleting.** A deleted collection hands its objects and collections to the collections above
it, as deleting one in Blender's outliner does. The objects stay in the scene. A deleted
camera object takes its camera data with it when no other object uses that data, so the name
is free again. A collection that is in no scene's collections (one that only an instance uses,
say) is not deleted: its objects would have no collection to move to.

### Export

`export` writes a USD file with Blender's own exporter (`wm.usd_export`). The target is a
collection, or `/` for the whole active scene.

- `output_uri` ends in `.usd`, `.usda` or `.usdc`. Anything else is
  `UNSUPPORTED_EXPORT_FORMAT`.
- `frame_range` makes it an animated export of those frames. The scene's own frame range is
  left as it was. A range Blender would clamp (a negative frame, an end before the start) is
  refused with `EXPORT_FAILED`, in a dry run as in the real call.
- The jail and write-once publishing apply, as for the
  [USD worker](usd-worker.md#export): a second file into a published version folder is
  `PUBLISH_IMMUTABLE`, and a published path this worker wrote stays taken for as long as the
  worker runs. Outside the publish prefixes a file already at `output_uri` is replaced.
- The file is written under a temporary name and moved to its place when the whole batch went
  through. A failed batch leaves no file and no folder it made.
- The file names its textures by absolute path and copies none of them. An export whose
  layer would name a file that is not there is refused with `EXPORT_FAILED`, and its
  `reason` lists the files: a texture whose file is missing, or one packed into the
  `.blend` or never saved, which has no file (Blender writes a path for it all the same).
  The `missing_textures` rule does not see the last two, and a dry run does not foresee
  the refusal: it is read from the file Blender wrote.
- The scene's world is left out. Blender would write its colour or image as a dome light
  with a texture file of its own beside the export, named by a relative path: a file
  outside the version folder, and a path that is wrong once the export is moved into place.
  A layout layer carries no world lighting.
- Blender exports what a render of the active scene shows. An object in another scene, in a
  collection the view layer excludes, or hidden from renders is left out. An export that
  wrote none of the target's objects is refused with `EXPORT_FAILED`, so an empty file is
  never published.

The result's `outputs` has one entry per export, with `artifact_uri` (the `output_uri` as
sent) and `frame_range` when one was given. That entry is what a
[handoff](sessions-and-dispatch.md#handoffs) publishes to the next agent.

### Validation

Four rules. Each looks at the active scene, the one an export writes.

| Rule | What it checks | Issue code | Issue `target` |
| :--- | :--- | :--- | :--- |
| `unapplied_transforms` | A mesh object whose scale is not 1 | `UNAPPLIED_TRANSFORM` | The object |
| `camera` | The scene has no active camera | `NO_CAMERA` | The scene |
| `frame_range` | The scene's frame range is not `expected.frame_range` | `FRAME_RANGE_MISMATCH` | The scene |
| `missing_textures` | An image the active scene uses (through its objects, their materials, a node group in one) whose file is not there. An image packed into the `.blend` is not checked, nor one only another scene uses | `MISSING_TEXTURE` | `images/<name>` |

An issue fails the call with `-32002`: `data.detail` is the first issue's code and
`data.issues` has the issues, at most 100, with the count in `data.issues_total` when there
were more.

Two things are refused with `-32001` rather than passed, since a check that did not run must
not look like one that passed: a rule name the worker does not have (`UNKNOWN_RULE`), and
`frame_range` without an `expected.frame_range` of `[start, end]` (`EXPECTED_MISSING`).

## Checkpoints

A checkpoint is a copy of the scene, saved as a `.blend` file in `--scratch-dir` (kind
`blend`). The rest is as for the [mock worker](mock-worker.md#checkpoints), by the same code:

- A `scene.mutate` keeps the copy it saved before the batch as its checkpoint, unless
  `auto_checkpoint` is `false`; `scene.checkpoint` with `create` saves one of the scene as it
  is. Named `chk_blender_<shot>_<6-digit counter>`, the last 10 kept. A copy that no checkpoint
  names any more is deleted.
- `rollback` opens the named checkpoint's copy, or the newest, and drops the ones made after
  it. An unknown name is `-32004` with detail `CHECKPOINT_NOT_FOUND`, and a copy Blender cannot
  open `CHECKPOINT_CORRUPT`, with the scene left as it was.
- A checkpoint holds the idempotency results of the mutations its scene contains, so after a
  rollback the undone work can be sent again with the same keys.
- They are listed in `blender-checkpoints.json` in `--scratch-dir`. A respawned worker that
  opens the same workfile has them back, and the supervisor rolls it back to the newest. A
  checkpoint whose copy is gone is not used.

After a rollback Blender itself names the copy as its open file. The worker keeps the session's
workfile and goes on answering that, and paths the workfile held relative to itself are
rewritten in each copy, so a texture is still found. A rollback does not take back a file an
export wrote.

## While Blender works

Blender cannot be interrupted in the middle of an operator, and `bpy` belongs to Blender's main
thread. So the worker runs the server beside that thread:

- `worker.ping` and `worker.cancel` are answered while Blender saves, loads or exports, and the
  worker sends `worker.progress` every five seconds, which keeps the supervisor's watchdog and
  the bus message's deadline from running out.
- Blender does one thing at a time: a second call, a read too, waits for the one that runs.
- A call that is cancelled or times out while it waits is dropped, and the worker goes on.
- A call that is cancelled or times out while Blender is working on it cannot be stopped. The
  worker answers it (`-32001` `CANCELLED`, or `-32003`) and then ends its own process with
  exit code 70. The supervisor respawns it and rolls it back to the newest checkpoint, as
  after any crash. That checkpoint is the scene before the last mutation that succeeded, so
  that mutation is undone too and its idempotency key forgotten: the host can send it again.
  Such an exit counts as a crash toward the supervisor's limit.
- A call that was cancelled moves no exported file into place. Once a batch has begun moving
  its files, a cancel waits for it and the call answers with its result.

## Testing it

The tests (`tests/contract/test_blender_worker.py`, and one under the real supervisor in
`tests/orchestrator/supervisor.test.ts`) run inside a real Blender and build their `.blend`
files with it. They are skipped where no Blender is found:

| Variable | What it names |
| :--- | :--- |
| `VFX_BLENDER` | The Blender to test with. The pytest suite also takes `blender` from the `PATH`. |
| `VFX_BLENDER_SMOKE` | A newer Blender for the smoke test |

CI runs them on Ubuntu, against Blender 4.2 LTS and 5.2, and skips them on Windows.
