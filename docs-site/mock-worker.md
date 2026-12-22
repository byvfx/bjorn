# The mock worker

The mock worker (`packages/sidecars/mock-worker`) is a deterministic sidecar that keeps its
scene in memory. This page covers what it is for, how to start it, the methods and ops it
implements, its scene model, its checkpoints, and fault injection.

## What it is for

It stands in for a real DCC wherever the protocol has to be exercised without one: in the
contract tests, in the orchestrator's tests, by hand, and under `pnpm orchestrator` when an
agents file names it as a `sidecar_cmd`. It is built on the same server every
real sidecar uses (`packages/sidecars/common-py`), so the framing, the token check, the
single-mutation lock, the idempotency cache, `timeout_ms`, `worker.ping` and `worker.cancel`
are the real ones. Only the scene is fake.

The real workers built so far are the [USD worker](usd-worker.md), the
[Blender worker](blender-worker.md), the [ComfyUI worker](comfyui-worker.md) and the
[Nuke worker](nuke-worker.md). No Houdini worker is built yet.

## Starting it

```sh
export VFX_SIDECAR_AUTH_TOKEN="<any string you make up>"
uv run mock-worker --tcp-port 9400 --dcc mock --shot sh010 --scratch-dir <dir>
```

On Linux and macOS it can listen on a Unix socket instead, which needs no token:

```sh
uv run mock-worker --socket <path> --dcc mock --shot sh010 --scratch-dir <dir>
```

| Flag | Required | Meaning |
| :--- | :--- | :--- |
| `--socket PATH` | One of the two | Unix domain socket to listen on, created with mode 0600. |
| `--tcp-port PORT` | One of the two | TCP port to listen on. `0` picks a free one. Needs the token in `VFX_SIDECAR_AUTH_TOKEN`. |
| `--tcp-host HOST` | No | `127.0.0.1` (default) or `::1`. Loopback addresses only. |
| `--dcc` | Yes | `houdini`, `blender`, `nuke`, `usd`, `comfyui` or `mock`. It appears in results and checkpoint names. |
| `--shot SHOT_ID` | Yes | The shot the worker serves. |
| `--scratch-dir PATH` | Yes | Scratch folder. It is inside the path jail, and holds the checkpoint file. |
| `--workfile PATH` | No | A workfile to open at startup. Otherwise the worker waits for `scene.open`. |
| `--allowed-root PATH` | No | An absolute root the path jail allows besides the scratch folder. Repeatable. |
| `--publish-prefix GLOB` | No | A glob of write-once paths. Repeatable. Default `*/publish/*`. |
| `--fault NAME[:COUNT]` | No | Inject a fault. Repeatable. Mock only. |
| `--step-delay-ms MS` | No | Pause between a cook's progress steps, to hold the mutation lock. Default 0. Mock only. |

Logs go to stderr, and stdout stays unused. Once it listens it logs a line ending in
`listening on <endpoint>`, such as `tcp://127.0.0.1:9400`. A bad flag exits with code 2. A
worker that cannot serve (the address is taken, `--workfile` is outside the allowed roots)
exits with code 1.

Requests are one JSON object per line. On TCP each one carries the token in `meta.auth_token`.
[Getting started](getting-started.md) has a first request, and
[Sidecar protocol](sidecar-protocol.md) the full method surface.

### Under the orchestrator

`pnpm orchestrator` starts one sidecar per agent by running the agent's `sidecar_cmd` from
`agents.json`, so an entry with `"sidecar_cmd": ["uv", "run", "mock-worker"]` puts the mock
worker in a DCC's place. The supervisor appends the flags after the command's own arguments:

- the transport: `--socket` with a path in the OS temp folder, or on Windows
  `--tcp-host 127.0.0.1 --tcp-port 0` with a token it generates and passes in
  `VFX_SIDECAR_AUTH_TOKEN`
- `--dcc` with the agent's DCC, which is one of the five real kinds and never `mock`
- `--shot` and `--scratch-dir`
- the path map's `--allowed-root` and `--publish-prefix` flags

A mock-only flag such as `--fault` can go in `sidecar_cmd` itself. The supervisor reads the
`listening on <endpoint>` line from the worker's stderr to find it, then sends `worker.ping`.

The entry point passes no `--workfile`. The orchestrator sends `scene.open` when an event of
the session names a workfile in `pipeline.workfile`, or when the agent's entry has a
`workfile` of its own (see
[a session's workfile](sessions-and-dispatch.md#a-sessions-workfile)); until then a mock worker
started this way has no scene open and answers scene calls with `NO_SCENE_OPEN`.

## The scene

The scene is three things in memory:

- **Nodes**: a flat table keyed by path (`/out/karma_fx`). Each node has a `node_type`, a
  `params` object and its `inputs`.
- **Sublayers**: an ordered list of layer paths.
- **Workflows**: a list of queued workflows, each with a generated `prompt_id`.

`/` is the scene root: inspecting it returns an item that carries the sublayers and the queued
workflows, and every node lies under it. The scene is gone when the process exits. Only the
checkpoints are written to disk.

Every path a request names goes through the path jail: the workfile, a sublayer, an export's
output, a workflow, its input plates, and a node's `file` param. An export writes nothing, but
the mock remembers what it exported, so a second export to the same published path is refused.

## Methods

| Method | What the mock does |
| :--- | :--- |
| `scene.open` | Checks the workfile path and starts an empty scene. Checkpoints are kept when the same workfile is opened again, and dropped for another workfile or with `reset_checkpoints`. |
| `scene.inspect` | Returns the target and what lies under it, down to `depth`, sorted by path. `query` filters on path or node type, `fields` trims each item, and `limit` (default 100) caps the list. |
| `scene.mutate` | Applies a batch of ops atomically on a copy of the scene. A failed, timed-out or cancelled batch leaves no trace. `dry_run` checks the batch and applies nothing. |
| `scene.validate` | Knows one rule, `expected_aovs`. Every other rule name passes. |
| `scene.checkpoint` | `create`, `rollback` and `list`. |
| `worker.ping`, `worker.cancel` | Answered by the common server. |

An inspect, mutate, validate or checkpoint call before any scene is open is answered `-32001`
with detail `NO_SCENE_OPEN`. An inspect whose target matches nothing is answered `-32001` with
detail `NODE_NOT_FOUND`.

### Mutate ops

| Op | Effect in the mock | Refused with `-32001` when |
| :--- | :--- | :--- |
| `set_param` | Sets one param of a node | `NODE_NOT_FOUND` |
| `create_node` | Adds a node under `parent` | `NODE_EXISTS` |
| `delete_node` | Removes a node, everything under it, and connections from them | `NODE_NOT_FOUND` |
| `connect` | Records an input on the `to` node | `NODE_NOT_FOUND` |
| `add_sublayer` | Inserts a layer at the `strongest` or `weakest` end | `SUBLAYER_EXISTS` |
| `replace_sublayer` | Puts `with_layer_uri` where `layer_uri` is in the stack. A layer is known by the string it was staged under | `SUBLAYER_NOT_FOUND`, `SUBLAYER_EXISTS` |
| `export` | Emits progress and records the output path as written | `NODE_NOT_FOUND`, `PUBLISH_IMMUTABLE` |
| `cook_or_render` | Emits progress. With `preview: true` its output has a `preview_uri`, a path under `previews/` in the scratch dir numbered by the process's previews, as a real worker reports one; no file is written | `NODE_NOT_FOUND` |
| `queue_workflow` | Emits progress and appends a workflow with a `mock_prompt_NNNNNN` id | |
| `free_vram` | Accepted, changes nothing | |

Any op that names a path outside the jail is refused with `PATH_OUTSIDE_SANDBOX`. A mutation
on a scene opened `read_only` is refused with `READ_ONLY`. An `export`, a `cook_or_render` and
a `queue_workflow` each send four `worker.progress` notifications (25, 50, 75 and 100 percent).

### Validation

With `expected_aovs` among the rules, the mock reads a list of AOV names from
`expected.expected_aovs` and checks that each is in some node's `aovs` param. Each missing name
is one issue with code `MISSING_AOV`, and any issue fails the call with `-32002`: the issues
are in `error.data.issues`. A call without that list is answered `-32001` with detail
`EXPECTED_MISSING`. A result always means every rule passed.

## Checkpoints

- A `scene.mutate` takes a checkpoint of the scene as it was before the batch, unless
  `auto_checkpoint` is `false`. With `auto_checkpoint: false` and no checkpoint yet, the call
  is refused with `CHECKPOINT_REQUIRED`: no mutation without a checkpoint behind it.
- `scene.checkpoint` with `create` takes one of the current scene.
- A checkpoint is named `chk_<dcc>_<shot>_<6-digit counter>`.
- The mock keeps the last 10. Older ones fall off.
- `rollback` restores the named checkpoint, or the newest when none is named, and drops the
  checkpoints made after it. An unknown name is answered `-32004` with detail
  `CHECKPOINT_NOT_FOUND`.
- `list` returns them oldest first, each with `created_at` and `verified: true`.

A checkpoint also holds the idempotency results of the mutations its scene contains. After a
rollback, the keys the restored scene holds answer `-32006` again, and the keys of what was
undone are forgotten, so that work can be replayed.

The checkpoints are written to `mock-checkpoints.json` in `--scratch-dir` after each successful
call that takes the mutation lock. A respawned mock that opens the same workfile has them back,
keys included, as a real DCC's checkpoint files on disk would be. The file is replaced
atomically. A file that cannot be read is logged and ignored: the worker starts without
checkpoints.

## Fault injection

A fault makes the mock fail on demand, so the control plane's handling of each failure can be
tested.

```sh
uv run mock-worker --tcp-port 9400 --dcc mock --shot sh010 --scratch-dir <dir> --fault vram_oom:1
```

A spec is `NAME`, which fires every time, or `NAME:COUNT`, which fires `COUNT` times and then
lets the worker behave. `vram_oom:1` fails the first render and lets the retry through.
`MOCK_WORKER_FAULTS` takes the same specs, comma-separated. When the variable and a flag name
the same fault, the flag's spec is the one used. An unknown name or a count below 1 stops the
worker at startup.

| Fault | Hits | The error it produces |
| :--- | :--- | :--- |
| `validation_failed` | `scene.validate` | `-32002` `VALIDATION_FAILED`, with one issue per rule asked for, each with code `INJECTED_FAULT`. `data.detail` is `INJECTED_FAULT`. |
| `cook_timeout` | An `export`, `cook_or_render` or `queue_workflow` | The op sends its first progress notification, then hangs. The call ends with `-32003` `COOK_TIMEOUT` when `meta.timeout_ms` runs out, or with `-32001` detail `CANCELLED` if `worker.cancel` reaches it first. |
| `vram_oom` | A `cook_or_render` or `queue_workflow` | `-32007` `VRAM_OOM` with detail `INJECTED_FAULT`, before any progress. |

A dry run does no work, so no fault fires in one. A failed call is not cached for `-32006`, so
the same idempotency key can be sent again. [Error codes](error-codes.md) lists every code.
