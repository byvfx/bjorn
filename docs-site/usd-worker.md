# The USD worker

The USD worker (`packages/sidecars/usd-worker`) is the sidecar for OpenUSD, and the first
worker that drives real scene data. This page covers how to start it, how it stages edits, what
each method and op does on a stage, its three validation rules, and its checkpoints.

## What it is

It is the [sidecar protocol](sidecar-protocol.md) on top of `pxr`, the Python API of OpenUSD,
installed from the `usd-core` wheel. It needs no DCC, no licence and no GPU, so the tests and
CI run it on Linux and Windows. `usd-core` is pinned to one release (26.11), because the
validation framework the worker uses is new and has changed between releases.

It is built on the same server as the [mock worker](mock-worker.md)
(`packages/sidecars/common-py`): the framing, the token check, the single-mutation lock, the
idempotency cache, `timeout_ms`, `worker.ping`, `worker.cancel` and the path jail are shared.

## Starting it

```sh
export VFX_SIDECAR_AUTH_TOKEN="<any string you make up>"
uv run usd-worker --tcp-port 9400 --dcc usd --shot sh010 --scratch-dir <dir> --allowed-root <show root>
```

The flags are the [standard ones](mock-worker.md#starting-it), without the two that are
mock only. `--dcc` must be `usd`: anything else exits with code 2. Every file the worker reads
or writes must lie under `--scratch-dir` or an `--allowed-root`, so the show's root is one.

Under the orchestrator, the shipped [`agents.json`](configuration.md#agentsjson) names it as
the USD agent's `sidecar_cmd` (`uv run usd-worker`), and the supervisor adds the flags.

## The stage and the edit layer

`scene.open` opens the USD file that `workfile` names as the stage's root layer. Nothing the
worker does afterwards writes that file.

- **Edits** go to an anonymous layer that is stronger than the root layer (the stage's session
  layer). It exists only in memory.
- **A sublayer** added by `add_sublayer` is added to the root layer's sublayer list in memory,
  and `replace_sublayer` changes that list in memory too.
- **A commit** is an `export` of `/` to a new file: the root layer with the edits merged in.

So the open file is always what it was on disk, a rollback is a matter of putting two things
back (the edit layer and the sublayer list), and a published version is a new file each time.
Opening the same workfile again reads the file again and drops what was staged. A file it
references or sublayers is read again too if it changed on disk since. A file that changes
under a stage that is open is not picked up until the next `scene.open`.

A workfile that is not there is answered `-32001` with detail `WORKFILE_NOT_FOUND`, and one
that is not a USD layer with `WORKFILE_UNREADABLE`. Either leaves the stage that was open as it
was.

## Methods

| Method | What the worker does |
| :--- | :--- |
| `scene.open` | Opens the root layer and starts an empty edit layer. Checkpoints are kept when the same file is opened again, however its path is spelt, and dropped for another workfile or with `reset_checkpoints`. |
| `scene.inspect` | Lists the defined prims at and under the target, down to `depth`, in the stage's order. `limit` (default 100) caps the list. |
| `scene.mutate` | Applies a batch of ops atomically. A failed, timed-out or cancelled batch puts the edit layer and the sublayer list back and leaves no file. `dry_run` checks the batch, applies nothing and writes nothing. |
| `scene.validate` | Runs the rules asked for: `compliance`, `asset_paths`, `composition_arcs`. |
| `scene.checkpoint` | `create`, `rollback` and `list`. |
| `worker.ping`, `worker.cancel` | Answered by the common server. |

A target is a prim path such as `/World/Layout/chair_01`, and `/` is the stage. A target that
is not a prim path, or `/` where an op needs a prim, is answered `-32001` with detail
`INVALID_PATH`. A prim that is not there is `NODE_NOT_FOUND`. Any scene call before a stage is
open is `NO_SCENE_OPEN`.

### Inspect

An item is `{ "path", "type", "active" }`: the prim's path, its schema type (`Xform`, `Mesh`,
empty for a prim with none) and whether it is active. A deactivated prim is listed, with
`active: false`.

- `fields` picks what an item carries besides `path`, among `type`, `active` and `attributes`.
  `attributes` is an object of the attributes that have an authored value. A vector is a list
  of numbers and a matrix a list of rows. An array longer than 16 is answered as
  `{ "array": "<type>", "count": <length> }`, and an animated attribute as
  `{ "time_samples": <count> }`.
- On the item of `/`, `fields` may also name `sublayer_stack`: the root layer's sublayers,
  strongest first, spelled as `replace_sublayer` takes them.
- `query` filters by schema type. A prim matches when it is one, so `Xformable` matches a mesh
  and a camera, and `Mesh` matches only meshes.
- With `target` `/` and `fields` `["dcc_context"]`, the answer is one item,
  `{ "dcc_context": ... }`: the stage's `UsdContext` (see [Contracts](contracts.md)), with the
  root layer, the edit layer's identifier, the sublayers and the prims the edit layer says
  something about (the first hundred). The host asks for it after it opens the workfile and
  after each mutation or rollback, and keeps the answer in the session's state. Its cost
  grows with the staged edits: 44 to 78 ms with 10,000 staged prims.

### Mutate ops

| Op | What it does on a stage | Refused with `-32001` when |
| :--- | :--- | :--- |
| `set_param` | Sets the attribute `param` of the prim `target` | `NODE_NOT_FOUND`, `INVALID_PATH` (not an attribute name), `PARAM_TYPE_MISMATCH`, `UNSUPPORTED_PARAM_TYPE` |
| `create_node` | Defines a prim named `name` under `parent`, of schema type `node_type`, and sets `params` as its attributes | `NODE_NOT_FOUND` (the parent), `NODE_EXISTS`, `INVALID_PATH` (the name), `UNSUPPORTED_NODE_TYPE` |
| `delete_node` | Removes a prim the edit layer defined. Deactivates one a weaker layer defined | `NODE_NOT_FOUND` (also for a prim already deactivated) |
| `add_sublayer` | Adds `layer_uri` to the root layer's sublayers: first for `strongest`, last for `weakest` | `LAYER_NOT_FOUND`, `LAYER_UNREADABLE`, `SUBLAYER_EXISTS`, `SUBLAYER_CYCLE` (the open workfile itself) |
| `replace_sublayer` | Puts `with_layer_uri` where `layer_uri` is among the root layer's sublayers, at the same place in the order and with the time offset the root layer gives that place. `layer_uri` is the sublayer as `sublayer_stack` lists it (a root layer names its own relative to itself), or a path, found by the file it names however it is spelt. Its file may be gone | `SUBLAYER_NOT_FOUND` (`layer_uri` is not a sublayer), and for `with_layer_uri` what `add_sublayer` refuses: `LAYER_NOT_FOUND`, `LAYER_UNREADABLE`, `SUBLAYER_EXISTS` (also a layer replaced by itself), `SUBLAYER_CYCLE` |
| `export` | Writes a new USD file (see below) | `NODE_NOT_FOUND`, `UNSUPPORTED_EXPORT_FORMAT`, `EXPORT_OVER_WORKFILE`, `PUBLISH_IMMUTABLE`, `EXPORT_FAILED` |
| `connect`, `cook_or_render`, `queue_workflow`, `free_vram` | Nothing: a stage has no meaning for them | Always, with `UNSUPPORTED_OP` |

Any op that names a path outside the jail is refused with `PATH_OUTSIDE_SANDBOX`. A mutation on
a stage opened `read_only` is refused with `READ_ONLY`. An error from USD itself while an op
runs is `USD_ERROR`. `error.data.op_index` says which op of the batch was refused.

**Deleting.** A stronger layer cannot delete what a weaker layer says, so a prim that comes
from the root layer, a sublayer or a reference is deactivated instead. `diff_summary` says
which happened (`remove /World/a; deactivate /World/old`). A deactivated prim's path is still
taken: creating a prim there is `NODE_EXISTS`.

**Changed sublayers.** After a batch that changed the stage's sublayers, `diff_summary` ends with
the list before it and the list after it. Where either is longer than twenty, it gives only the
places that changed, twenty at most, counted from 0. A dry run says what they would be.

**Setting a value.** The value takes the type of the attribute:

- An attribute the prim's schema has, or one already authored, keeps its type. The value must
  fit it, or the op is refused with `PARAM_TYPE_MISMATCH`. A boolean is not a number, and a
  string is not one either, though USD by itself would store `true` as `1.0`.
- A list of numbers is a vector (`[0.1, 5000]` for a `float2`) and a list of rows, or the same
  numbers flat, is a matrix. An array attribute takes a list of such values.
- An `asset` attribute takes the absolute path of a file. The path goes through the jail like
  every other path, so a relative one is refused.
- A new attribute is a `bool`, a `double` or a `string`, or an array of one of them, read from
  the JSON value. A number is a `double` whether it was sent as `2` or `2.0`. `null`, an
  object, an empty list and a mixed list are refused with `UNSUPPORTED_PARAM_TYPE`, and so is
  a value for a quaternion attribute or another type with no JSON form.

### Export

`export` with target `/` is the commit. It writes the root layer with the staged edits merged
in, as one layer, to `output_uri`: the root layer's content in its own order, with what the
edits added after it. The root layer's sublayers, the added ones too, stay sublayers of the new
file. Where an edit set a value on an animated attribute, the file holds that value and not
the animation, as the stage showed it. With a prim path as the target it writes that prim and what is under
it, flattened (references and sublayers resolved into plain values), with the prims above it
as bare definitions so that it keeps its path. Flattening turns each instance into a reference
to a prototype prim at the root of the file (`Flattened_Prototype_1`), and those are written
too.

- `output_uri` ends in `.usd`, `.usda` or `.usdc`. Anything else is
  `UNSUPPORTED_EXPORT_FORMAT`.
- `output_uri` naming the open workfile, or any layer the open stage is made of, is refused
  with `EXPORT_OVER_WORKFILE`. A commit is a new version, never a save in place.
- The jail and write-once publishing apply: a second file into a published version folder is
  `PUBLISH_IMMUTABLE`, and a published path this worker wrote stays taken for as long as the
  worker runs, even if the file is deleted since. Outside the publish prefixes a file already
  at `output_uri` is replaced.
- The file is written under a temporary name and moved to its place when the whole batch went
  through. A failed batch leaves no file and no folder it made, and puts back a file it had
  replaced. The temporary file is put in
  the nearest folder that already exists, and the version folder is made only at the move, so
  a worker killed while it writes does not leave a version folder that write-once publishing
  would count as taken.
- In the written file, a path to another file is relative to the new file where both are on
  the same drive, so a show tree can be moved or mounted elsewhere.
- `frame_range` sets the file's `startTimeCode` and `endTimeCode`.

The result's `outputs` has one entry per export, with `artifact_uri` (the `output_uri` as
sent) and `frame_range` when one was given. That entry is what a
[handoff](sessions-and-dispatch.md#handoffs) publishes to the next agent.

### Validation

Three rules, each with its own ground, so one problem is reported once however many rules are
asked for:

| Rule | What it checks | Issue code | Issue `target` |
| :--- | :--- | :--- | :--- |
| `composition_arcs` | A reference, payload or sublayer that cannot be loaded, as USD reports its composition errors | `BROKEN_ARC` | The prim, or `/` for a sublayer |
| `asset_paths` | An `asset` attribute whose path does not resolve to a file, at any frame of an animated one (a UDIM pattern resolves when one tile is there; a path that the instances of one asset share is reported once) | `UNRESOLVED_ASSET_PATH` | The attribute |
| `compliance` | Every other validator of USD's validation framework (`pxr.UsdValidation`): stage metadata such as `upAxis` and `metersPerUnit`, schema and shading rules | `COMPLIANCE_FAILED` | The prim, property or layer |

The rules look at the stage as it composes, so a deactivated prim is not checked: deleting a
prim whose texture is missing is one way to make `asset_paths` pass.

An error fails the call with `-32002`: `data.detail` is the first issue's code and
`data.issues` has the issues, errors first: at most 100, with the count in `data.issues_total`
when there were more. A validator's warning is listed among them with
`severity: "warning"`, but warnings alone do not fail the call, and a result always means no
rule found an error. A rule name the worker does not have is refused with `-32001` and detail
`UNKNOWN_RULE`, since a misspelt rule that passed would look like a check that was made.

## Checkpoints

A checkpoint is the edit layer's text and the root layer's sublayer list with each sublayer's
time offset (kind `usd_anon_layer`). The rest is as for the [mock worker](mock-worker.md#checkpoints), by the
same code:

- A `scene.mutate` takes a checkpoint of the stage as it was before the batch, unless
  `auto_checkpoint` is `false`; `scene.checkpoint` with `create` takes one of the stage as it
  is. Named `chk_usd_<shot>_<6-digit counter>`, the last 10 kept.
- `rollback` restores the named checkpoint, or the newest, and drops the ones made after it.
  An unknown name is `-32004` with detail `CHECKPOINT_NOT_FOUND`.
- A checkpoint holds the idempotency results of the mutations its stage contains, so after a
  rollback the undone work can be sent again with the same keys.
- They are written to `usd-checkpoints.json` in `--scratch-dir` after each successful call that
  takes the mutation lock. A respawned worker that opens the same workfile has them back, and
  the supervisor rolls it back to the newest: the edit layer died with the process, the
  checkpoint did not. A file that cannot be read, or whose edit layer is not a USD layer, is
  logged and ignored.

A rollback does not take back a file an export wrote.

## While USD works

The worker runs its `pxr` calls on a thread of its own, beside the server's loop, as the
[sidecar protocol](sidecar-protocol.md#a-call-the-dcc-cannot-interrupt) describes: one call at
a time, `worker.progress` every five seconds, and a call that is cancelled or times out while
USD is working on it ends the worker once it is answered, so that the supervisor's respawn
restores the newest checkpoint (the stage before the last mutation that succeeded, as after
any crash). Such a call moves no exported file into place.

One limit is USD's own. Opening a stage and validating it let other Python threads run, but
writing or flattening a layer (`export`) holds Python's lock for the whole call: about 0.3 to
1 second per 100,000 prims, measured. During such a call the worker answers nothing, a ping
included. The supervisor does not ping a worker whose call has sent progress in the last 45
seconds, and after that gives it three missed pings, so only a single write of about a minute
and a half would get the worker taken for hung. Running USD in a process of its own would lift
the limit; nothing in Phase 2 needs it.
