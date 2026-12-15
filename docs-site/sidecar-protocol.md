# Sidecar protocol

The JSON-RPC 2.0 contract between an agent and its own sidecar: transport and framing, the
startup flags, the methods, the ten `scene.mutate` ops, locking, replay safety, timeouts,
progress and the shape of an error. The source is
[`rpc_protocol.v1.json`](https://github.com/byvfx/bjorn/blob/main/packages/contracts/rpc_protocol.v1.json)
and the server in
[`packages/sidecars/common-py`](https://github.com/byvfx/bjorn/tree/main/packages/sidecars/common-py),
which every sidecar shares. The [mock worker](mock-worker.md) and the
[USD worker](usd-worker.md) implement it today.

## Transport and framing

A sidecar listens on one of two transports, chosen by its flags:

| Transport | Endpoint | Who may connect |
| :--- | :--- | :--- |
| Unix domain socket (Linux, macOS) | `unix://<path>` | The socket file is created with mode 0600, so only its owner. |
| Loopback TCP (the Windows fallback) | `tcp://127.0.0.1:<port>` or `tcp://[::1]:<port>` | Any local process that sends the sidecar's bearer token in `meta.auth_token`. |

Both are covered in [Security](security.md). The framing is NDJSON: one JSON-RPC 2.0 object
per line, in both directions.

- A line may be up to 16 MiB, since a USD prim listing or a workflow graph is one line.
- A request `id` is a string or an integer within ±(2^53 − 1). A message with no `id` is a
  notification and is never answered.
- Batches (a JSON array) are not part of the framing and answer `-32600`.
- `NaN`, `Infinity` and `-Infinity` are not JSON and answer `-32700`.
- Each request runs as its own task, so `worker.ping` and `worker.cancel` are answered while a
  cook is in flight.

Every request carries a `meta` object in its params:

| Field | Required | Meaning |
| :--- | :--- | :--- |
| `trace_id` | yes | The trace the call belongs to. |
| `session_id` | yes | The session that made the call. |
| `idempotency_key` | yes | Names this piece of work, for the idempotency cache. |
| `timeout_ms` | yes | How long the call may run, enforced by the sidecar. |
| `auth_token` | on TCP | The sidecar's bearer token. |

## Startup flags

Every sidecar takes the same flags. One of `--socket` and `--tcp-port` is required, and they
cannot be combined.

| Flag | Meaning |
| :--- | :--- |
| `--socket <path>` | Unix domain socket to listen on. |
| `--tcp-port <port>` | TCP port to listen on. `0` picks a free one. Needs `VFX_SIDECAR_AUTH_TOKEN` in the environment. |
| `--tcp-host <host>` | Host to bind with `--tcp-port`: `127.0.0.1` (the default) or `::1`, never a name. |
| `--dcc <kind>` | Required. One of `houdini`, `blender`, `nuke`, `usd`, `comfyui`, `mock`. |
| `--shot <shot_id>` | Required. |
| `--scratch-dir <path>` | Required. Always inside the path jail. |
| `--workfile <path>` | Optional. Opened at startup; without it the sidecar waits for `scene.open`. |
| `--allowed-root <path>` | Optional, repeatable. An absolute path the jail allows besides the scratch directory. |
| `--publish-prefix <glob>` | Optional, repeatable. A glob of write-once paths. Default `*/publish/*`. |

A sidecar writes its log to stderr and leaves stdout unused. Once it is ready it logs a line
ending in `listening on <endpoint>`, which is how the supervisor learns the port that
`--tcp-port 0` picked.

## Method surface

Seven request methods and one notification. The server dispatches these and nothing else; an
unknown method answers `-32601`.

| Method | Params besides `meta` | Result | Takes the lock |
| :--- | :--- | :--- | :--- |
| `scene.open` | `workfile`, `read_only`?, `reset_checkpoints`? | `workfile`, `loaded: true`, `dcc`, `active_checkpoint_ref` | yes |
| `scene.inspect` | `target`, `query`?, `depth`?, `limit`?, `fields`? | `workfile`, `dirty`, `truncated`, `total_matched`, `items` | no |
| `scene.mutate` | `ops` (at least one), `auto_checkpoint`?, `dry_run`? | `applied_ops`, `checkpoint_ref`, `diff_summary`, `outputs` | yes |
| `scene.validate` | `rules` (at least one), `expected`? | `passed: true`, `issues: []` | no |
| `scene.checkpoint` | `action`, `checkpoint_ref`? | `checkpoint_ref`, `restored`, `workfile`, and `checkpoints` on `list` | `create` and `rollback` |
| `worker.ping` | none | `status`, `version`, `pid`, `active_task_id`, and `vram_free_mb`, `vram_total_mb` from a worker with a GPU | no |
| `worker.cancel` | `task_id` | `task_id`, `cancelled` | no |
| `worker.progress` | notification from the sidecar | none | |

Details the table leaves out:

- **Results are complete.** Every result field is required, except `checkpoints` (on `list`
  only) and the two `vram_*` fields of `worker.ping`. `active_checkpoint_ref` and
  `checkpoint_ref` are `null` when there is no checkpoint. `items` and `outputs` are arrays of
  open, DCC-specific objects.
- **`scene.validate` never returns a failure.** A failed rule answers `-32002` with
  `data.detail` set to the first issue's code and every issue in `data.issues`. A result is
  therefore always `passed: true` with no issues.
- **`scene.checkpoint`** takes `action` `create`, `rollback` or `list`. `list` adds
  `checkpoints`, oldest first, each with `checkpoint_ref`, `created_at` and `verified`.
  `rollback` without a `checkpoint_ref` restores the newest; an unknown ref answers `-32004`
  with detail `CHECKPOINT_NOT_FOUND`.
- **`worker.ping`** reports `status` `warm` or `busy`. Every DCC answers the same shape, and
  the server answers it itself: the DCC adapter only supplies its version and VRAM figures.
  `harness workers ping` has the orchestrator send one to each sidecar it supervises and
  reports how long the answer took; see [The harness CLI](harness-cli.md).

A `scene.mutate` request, trimmed from a contract fixture:

```json
{
  "jsonrpc": "2.0", "id": "req_02", "method": "scene.mutate",
  "params": {
    "meta": {
      "trace_id": "trc_nightly_sh010_20261206",
      "session_id": "pi_sess_nuke_sh010",
      "idempotency_key": "sh010:comp:update_read_fx_v014",
      "timeout_ms": 30000
    },
    "auto_checkpoint": true,
    "dry_run": false,
    "ops": [
      { "op": "set_param", "target": "Read_FX_Smoke", "param": "file",
        "value": "/shows/TEST_SHOW/sq010/sh010/publish/fx/fx_v014.%04d.exr" },
      { "op": "cook_or_render", "target": "/out/karma_fx", "frame_range": [1001, 1120], "preview": true }
    ]
  }
}
```

## The ten mutate ops

`scene.mutate` applies its `ops` as one batch. Each op is an object discriminated by `op`, and
no op takes a field that is not listed here.

| `op` | Required fields | Optional fields |
| :--- | :--- | :--- |
| `set_param` | `target`, `param`, `value` | |
| `create_node` | `parent`, `node_type`, `name` | `params` |
| `delete_node` | `target` | |
| `connect` | `from`, `from_output`, `to`, `to_input` | |
| `add_sublayer` | `layer_uri`, `position` (`strongest` or `weakest`) | |
| `replace_sublayer` | `layer_uri` (the sublayer that goes), `with_layer_uri` (the layer that takes its place) | |
| `export` | `target`, `output_uri` | `frame_range` |
| `cook_or_render` | `target` | `frame_range`, `preview` |
| `queue_workflow` | `workflow_uri` | `patches` (each `node_id`, `input`, `value`), `input_plates` |
| `free_vram` | | `unload_models`, `free_memory` |

The ops are uniform across DCCs: an agent uses the same ten primitives whether the scene is a
Nuke script or a ComfyUI workflow, and each sidecar is to map them to its own API. An `export`,
a `queue_workflow` and a `cook_or_render` without `preview: true` are the ops the
[approval gate](approvals.md) holds on an event marked `requires_approval`.

`replace_sublayer` is the tenth, added when a published shot stage turned out to hold two
versions of one layout: it puts a layer where another is, at the same place in the order,
so a newer version is as strong as the older one was and what the older one alone said is
gone. `add_sublayer` can only put a layer at one end.

## The single-mutation lock

One mutating call is in flight per sidecar. `scene.open`, `scene.mutate` (a dry run included)
and `scene.checkpoint` with `create` or `rollback` take the lock. A second locking call sent
while one runs fails at once with `-32005` (`BUSY_LOCKED`); it is not queued. Everything else
is a read and is answered while a mutation runs.

The sidecar gives each locking call a `task_id` (`tsk_000004`), which `worker.ping` reports as
`active_task_id` and `worker.progress` carries. The host treats `-32005` as "ask again", not
as a failure: it backs off for one to five seconds and retries until the call's own timeout.

## The idempotency cache

A successful `scene.mutate` that is not a dry run, and a successful `scene.checkpoint`
`create`, are cached by method and `idempotency_key`. A replay of either is not applied again.
It answers `-32006` (`IDEMPOTENCY_HIT`) with the first result in `error.data.cached_result`,
and the response has no `result` key:

```json
{
  "jsonrpc": "2.0", "id": "req_02",
  "error": {
    "code": -32006, "message": "IDEMPOTENCY_HIT",
    "data": {
      "idempotency_key": "sh010:comp:update_read_fx_v014",
      "cached_result": {
        "applied_ops": 2, "checkpoint_ref": "chk_nuke_20261206_080512",
        "diff_summary": "set_param x1, cook_or_render x1", "outputs": []
      }
    }
  }
}
```

- A failed call is not cached, so its key can be retried.
- The lock is checked before the cache. A replay sent while another locking call runs answers
  `-32005`, because that call may be about to drop keys.
- The cache follows the scene. A rollback brings back exactly the keys the restored checkpoint
  holds and forgets those applied after it, so undone work can be replayed. `scene.open`
  forgets all of them.
- The cache is in memory and holds up to 1024 entries, oldest out first. A sidecar that writes
  its checkpoints to disk can keep each checkpoint's keys with it; the mock and USD workers
  do.

The orchestrator's client reads `-32006` as a success and returns the cached result.

## Timeouts and cancel

`meta.timeout_ms` is enforced by the sidecar. A call that outlives it is cancelled and answers
`-32003` (`COOK_TIMEOUT`) with `data.timeout_ms`. The host sends 600 seconds for a
`scene.mutate` and 30 seconds for other calls by default.

`worker.cancel` asks the task named by `task_id` to stop and answers `{ task_id, cancelled }`
straight away; `cancelled: false` means no such task is running. The cancelled call then
answers its own caller with `-32001` and detail `CANCELLED`. A handler that is cancelled, by
`worker.cancel` or by its timeout, must leave the scene as it was before the call.

### A call the DCC cannot interrupt

A call into `pxr` or `bpy` blocks until it returns, and nothing can stop it part-way. The
[USD worker](usd-worker.md) and the [Blender worker](blender-worker.md) therefore run their DCC
calls on one thread beside the server's loop (`DccThread` in the common library), one call at
a time (the [Nuke worker](nuke-worker.md#while-nuke-works) the other way round: Nuke on the
main thread and the server beside it):

- The loop goes on answering `worker.ping` and `worker.cancel`, and sends `worker.progress`
  every five seconds while a DCC call runs.
- A call that is cancelled or times out while it waits its turn is dropped. Nothing ran, and
  the worker goes on.
- A call that is cancelled or times out while the DCC is working on it is answered as above,
  and then the worker ends its own process with exit code 70. The supervisor respawns it and
  rolls it back to the newest checkpoint, as after any crash: nothing of the cancelled call
  stays. The newest checkpoint is the scene before the last mutation that succeeded, so that
  mutation is undone with it and its idempotency key forgotten. It counts as a crash toward
  the supervisor's limit.
- That holds for a read too, and the host reads the worker's `dcc_context` after every
  mutation. So a worker answers that read without cooking, rendering or evaluating anything,
  from lists it bounds, and has a test of its cost on a crowded scene
  ([what it costs when it fails](sessions-and-dispatch.md#a-context-read-that-fails)).
- Such a call publishes nothing. A worker passes a commit point before it moves its exported
  files into place, and a call that was cancelled stops there. A cancel or a timeout that
  arrives after the commit point waits for the call instead, and the answer is the call's
  result: the files are in place, and what is left takes milliseconds. If that wait lasts 30
  seconds (a disk that hangs), the call is given up after all and the worker ends.

## Progress notifications

A call that holds the lock can report progress. The sidecar sends `worker.progress` on the
same connection, with no `id`:

```json
{
  "jsonrpc": "2.0",
  "method": "worker.progress",
  "params": { "task_id": "tsk_000004", "percent": 37.5, "frame_or_step": 1045, "message": "rendering 1045/1120" }
}
```

All four fields are required and `percent` is 0 to 100. The host uses each notification to
extend the bus message's acknowledgement deadline, so a long cook is not redelivered
mid-flight, and the supervisor skips its health ping while progress keeps arriving.

## The error object

An error response is `{ "code", "message", "data"? }` and never carries a `result`:

```json
{
  "jsonrpc": "2.0", "id": 4,
  "error": {
    "code": -32001, "message": "DCC_SCENE_ERROR",
    "data": { "detail": "PATH_OUTSIDE_SANDBOX", "path": "/etc/passwd" }
  }
}
```

- `message` is always the code's name. The schema rejects any other pairing.
- The machine-readable reason is an uppercase token in `data.detail` (`NODE_NOT_FOUND`,
  `MISSING_AOV`, `CANCELLED`). Other `data` keys are free per code.
- `-32602` (invalid params) lists up to ten problems in `data.errors`, each `{ loc, msg }`. It
  never echoes the values sent, because params may hold `meta.auth_token`.
- `id` is `null` only when the request's id could not be read.

The codes and what the harness does about each are in [Error codes](error-codes.md).
