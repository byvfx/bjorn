# Error codes

Every error code a sidecar can answer with, what each means, the `data.detail` tokens the code
on this checkout produces, and whether sending the call again makes sense. Then the shape of an
error object and the rule for `-32006`. The last section covers the separate, smaller set of
errors an orchestrator answers `harness workers` with.

## The codes

The list is closed. The contract
([`rpc_protocol.v1.json`](https://github.com/byvfx/bjorn/blob/main/packages/contracts/rpc_protocol.v1.json))
allows the five JSON-RPC 2.0 standard codes and the harness codes `-32001` to `-32008`, and
refuses any other.

### Protocol errors

These come from the common sidecar server. The first four are answered before a worker sees the
request.

| Code | Name | Meaning | `data` | Retry? |
| :--- | :--- | :--- | :--- | :--- |
| `-32700` | `PARSE_ERROR` | The line is not JSON. `NaN`, `Infinity` and `-Infinity` count as not JSON. | None | No. Fix the request. |
| `-32600` | `INVALID_REQUEST` | The message is not a request object: a batch array, an `id` that is not a string or integer, a `jsonrpc` other than `"2.0"`, an unknown top-level key, or a line over the size limit. Also a missing or wrong token on TCP. | `detail` `UNAUTHORIZED` for the token case | No. Fix the request or the token. |
| `-32601` | `METHOD_NOT_FOUND` | The method is not one of the seven. | None | No. |
| `-32602` | `INVALID_PARAMS` | The params do not fit the method's contract. | `errors`: a list of `{ loc, msg }`, where and why. Never the values sent. | No. Fix the params. |
| `-32603` | `INTERNAL_ERROR` | A handler raised an unexpected error, or a result could not be written as JSON. | None | It is a bug in the worker. |

### Harness errors

| Code | Name | Meaning | `data.detail` tokens in the code | Retry? |
| :--- | :--- | :--- | :--- | :--- |
| `-32001` | `DCC_SCENE_ERROR` | The scene refused the call: a bad node path, a path outside the jail, an overwrite of a published file, a cancelled call. | Server and jail: `PATH_OUTSIDE_SANDBOX`, `PUBLISH_IMMUTABLE`, `CANCELLED`. Mock worker: `NO_SCENE_OPEN`, `NODE_NOT_FOUND`, `NODE_EXISTS`, `SUBLAYER_EXISTS`, `SUBLAYER_NOT_FOUND`, `READ_ONLY`, `CHECKPOINT_REQUIRED`, `EXPECTED_MISSING`. [USD worker](usd-worker.md): the mock's first seven, and `WORKFILE_NOT_FOUND`, `WORKFILE_UNREADABLE`, `INVALID_PATH`, `PARAM_TYPE_MISMATCH`, `UNSUPPORTED_PARAM_TYPE`, `UNSUPPORTED_NODE_TYPE`, `LAYER_NOT_FOUND`, `LAYER_UNREADABLE`, `SUBLAYER_CYCLE`, `UNSUPPORTED_OP`, `UNSUPPORTED_EXPORT_FORMAT`, `EXPORT_OVER_WORKFILE`, `EXPORT_FAILED`, `UNKNOWN_RULE`, `USD_ERROR`. [Blender worker](blender-worker.md): `NO_SCENE_OPEN`, `NODE_NOT_FOUND`, `NODE_EXISTS`, `READ_ONLY`, `CHECKPOINT_REQUIRED`, `EXPECTED_MISSING`, `WORKFILE_NOT_FOUND`, `WORKFILE_UNREADABLE`, `INVALID_PATH`, `PARAM_NOT_FOUND`, `PARAM_READ_ONLY`, `PARAM_TYPE_MISMATCH`, `UNSUPPORTED_PARAM_TYPE`, `UNSUPPORTED_NODE_TYPE`, `UNSUPPORTED_TARGET`, `UNSUPPORTED_OP`, `UNSUPPORTED_EXPORT_FORMAT`, `EXPORT_FAILED`, `CHECKPOINT_FAILED`, `UNKNOWN_RULE`. [Nuke worker](nuke-worker.md): `NO_SCENE_OPEN`, `NODE_NOT_FOUND`, `NODE_EXISTS`, `READ_ONLY`, `CHECKPOINT_REQUIRED`, `EXPECTED_MISSING`, `WORKFILE_NOT_FOUND`, `WORKFILE_UNREADABLE`, `INVALID_PATH`, `PARAM_NOT_FOUND`, `PARAM_READ_ONLY`, `PARAM_TYPE_MISMATCH`, `UNSUPPORTED_PARAM_TYPE`, `UNSUPPORTED_NODE_TYPE`, `UNSUPPORTED_TARGET`, `UNSUPPORTED_OP`, `UNSUPPORTED_EXPORT_FORMAT`, `INVALID_CONNECTION`, `DELETE_FAILED`, `RENDER_FAILED`, `EXPORT_FAILED`, `CHECKPOINT_FAILED`, `UNKNOWN_RULE`. [ComfyUI worker](comfyui-worker.md): `NO_SCENE_OPEN`, `NODE_NOT_FOUND`, `NODE_EXISTS`, `READ_ONLY`, `CHECKPOINT_REQUIRED`, `EXPECTED_MISSING`, `WORKFILE_NOT_FOUND`, `WORKFILE_UNREADABLE`, `INVALID_PATH`, `PARAM_TYPE_MISMATCH`, `PARAM_OUT_OF_RANGE`, `UNSUPPORTED_OP`, `UNSUPPORTED_EXPORT_FORMAT`, `EXPORT_OVER_WORKFILE`, `EXPORT_FAILED`, `UNKNOWN_RULE`, `UI_FORMAT_WORKFLOW`, `NOT_API_FORMAT`, `BROKEN_LINK`, `INTEGER_OUT_OF_RANGE`, `TEMPLATE_LIST_INVALID`, `CLOUD_NODE_REFUSED`, `NOT_EDITABLE`, `UNKNOWN_INPUT`, `INPUT_OUT_OF_RANGE`, `OUTPUT_OUT_OF_RANGE`, `WORKFLOW_NOT_OPEN`, `NOT_A_PLATE_INPUT`, `PLATE_NOT_FOUND`, `PROMPT_REFUSED`, `EXECUTION_ERROR`, `RUN_HISTORY_MISSING`, `RUN_INTERRUPTED`, `OUTPUT_MISSING`, `OUTPUT_UNREADABLE`, `OUTPUT_CHANGED`, `NOTHING_TO_EXPORT`, `FRAME_PADDING_REQUIRED`, `COMFYUI_WONT_START`, `COMFYUI_EXITED`, and those of [its colour boundary](comfyui-worker.md#the-colour-boundary). | Not as sent. The error goes back to the agent, which corrects the call. |
| `-32002` | `VALIDATION_FAILED` | A `scene.validate` rule failed. `detail` is the first issue's code, and every issue is in `data.issues`. | Mock worker: `MISSING_AOV`, `INJECTED_FAULT`. USD worker: `COMPLIANCE_FAILED`, `UNRESOLVED_ASSET_PATH`, `BROKEN_ARC`. Blender worker: `UNAPPLIED_TRANSFORM`, `NO_CAMERA`, `FRAME_RANGE_MISMATCH`, `MISSING_TEXTURE`. Nuke worker: `MISSING_FILE`, `MISSING_AOV`, `FRAME_RANGE_MISMATCH`. ComfyUI worker: `NODE_CLASS_MISSING`, `MODEL_MISSING`, `NO_OUTPUTS`, `RESOLUTION_MISMATCH`, `NOT_EXR`, `NOT_FLOAT32`, `SOLID_BLACK_OR_CENSORED_FRAME`, `NON_FINITE_PIXELS`, `COLOUR_METADATA_MISSING` | After the scene is fixed. The design's action is a rollback to the checkpoint or a task for another agent. |
| `-32003` | `COOK_TIMEOUT` | The call outlived `meta.timeout_ms`. The server cancelled it. `data.timeout_ms` holds the limit. | None | Yes, with the same key: a failed call is not cached. The design's action is `worker.cancel`, then a respawn if the worker is hung. A USD, Blender or Nuke worker whose DCC was working on the call ends itself once it has answered, and is respawned. |
| `-32004` | `ROLLBACK_FAILED` | A checkpoint is missing or corrupt on restore. `data.checkpoint_ref` names it. | Mock, USD, Blender, ComfyUI and Nuke workers: `CHECKPOINT_NOT_FOUND`. USD, Blender and Nuke workers: `CHECKPOINT_CORRUPT` | No. The supervisor halts a sidecar whose restore fails after a respawn, for a person to look at. |
| `-32005` | `BUSY_LOCKED` | Another call holds the single-mutation lock. | None | Yes. Back off and send it again. It does not count as a failure. The Pi host does this until the call's own timeout. |
| `-32006` | `IDEMPOTENCY_HIT` | This `idempotency_key` was already applied. | None. `data` holds `idempotency_key` and `cached_result`. | Not needed. Treat it as success and read `cached_result`. |
| `-32007` | `VRAM_OOM` | The GPU ran out of memory during a render or a generation. | Mock worker: `INJECTED_FAULT`. ComfyUI worker: `OUT_OF_MEMORY` | Yes, after freeing VRAM or with a smaller batch. |
| `-32008` | `DEPENDENCY_MISSING` | Something the scene needs is not installed: a ComfyUI custom node or model, a Houdini HDA, a Nuke gizmo. | ComfyUI worker: `NODE_CLASS_MISSING`, `MODEL_MISSING` | No. It is not transient. |

!!! note "Planned"
    The detail tokens above are the ones the common server, the mock worker, the USD worker,
    the Blender worker, the ComfyUI worker and the Nuke worker produce today. Each further DCC worker will add its own for `-32001`, `-32002` and `-32008`. A new token is
    not a contract change. A new code is.

## The error object

An error response has no `result`. Its `error` is `{ code, message, data? }`:

```json
{
  "jsonrpc": "2.0",
  "id": 4,
  "error": {
    "code": -32001,
    "message": "DCC_SCENE_ERROR",
    "data": {
      "detail": "PATH_OUTSIDE_SANDBOX",
      "path": "/etc/passwd"
    }
  }
}
```

| Field | Rule |
| :--- | :--- |
| `code` | One of the thirteen codes above. |
| `message` | The code's name, exactly. The contract refuses `-32005` with any message but `BUSY_LOCKED`. |
| `data` | Optional, except for `-32006`. An open object. |
| `data.detail` | When present, a non-empty string: the machine-readable reason, by convention an uppercase token. |
| `data.reason` | When present, one line for a person: what the DCC said, or the worker's own sentence. The audit log keeps it beside the detail. |
| other `data` keys | Free per code, such as `issues`, `timeout_ms`, `checkpoint_ref`, `op_index` or `path`. |

Code branches on `code` and `data.detail`. The `message` is for people reading a log.

The response's `id` is the request's. It is `null` only when the request's id could not be
read, as with a line that is not JSON. A message with no `id` is a notification and gets no
answer at all.

Error data never carries a secret. A `-32602` lists the location and reason of each problem,
at most ten, and never echoes a value, because params may hold `meta.auth_token`.

## The -32006 cached result

JSON-RPC 2.0 forbids a response with both `result` and `error`. A replay of an applied
mutation is therefore an error response whose `data` carries the first result:

```json
{
  "jsonrpc": "2.0",
  "id": "req_02",
  "error": {
    "code": -32006,
    "message": "IDEMPOTENCY_HIT",
    "data": {
      "idempotency_key": "sh010:comp:update_read_fx_v014",
      "cached_result": {
        "applied_ops": 2,
        "checkpoint_ref": "chk_nuke_20261206_080512"
      }
    }
  }
}
```

The contract requires `data`, with both `idempotency_key` and `cached_result`, and refuses a
`-32006` response that also has `result`. A caller treats it as a successful no-op.

What is cached, and when the answer is something else:

- Only two calls are cached: a successful `scene.mutate` that is not a `dry_run`, and a
  `scene.checkpoint` with `create`.
- The cache is keyed by method and `idempotency_key`. One key sent to two methods is two calls.
- A failed call is not cached, so its key can be retried.
- The lock is checked before the cache. A replay sent while another locking call is in flight
  is answered `-32005`, not `-32006`, because that call may be about to drop keys.
- The cache follows the scene. A rollback brings back exactly the keys the restored checkpoint
  holds, and `scene.open` forgets all of them.
- The cache is in memory and bounded. A worker that writes its checkpoints to disk, as the mock
  does, keeps their keys across a respawn. Beyond that, the host's own `processed_keys` ledger
  is the guard.

## How the host counts errors

The orchestrator turns repeated errors within one event into escalation triggers, the
`escalate_on` tokens of `agents.json`:

| Condition | Trigger |
| :--- | :--- |
| `-32001` twice | `dcc_scene_error_twice` |
| `-32002` twice | `validation_retry_exceeded` |
| `-32007` | `vram_oom` |
| `-32008` | `dependency_missing` |
| `data.detail` is `MISSING_AOV` | `missing_aov_a2a` |

See [Model routing and content flags](routing-and-content-flags.md) for what a trigger does,
[Sidecar protocol](sidecar-protocol.md) for the methods, and
[The mock worker](mock-worker.md#fault-injection) for producing these errors on demand.

## Control errors of harness workers

These are not sidecar answers. They belong to another contract,
[`harness_control.v1`](contracts.md#the-harness-control-contract): an orchestrator that
cannot do what `harness workers` asked answers with a `WorkersReply` whose `error` is a
`ControlError`. That contract adds no code of its own. It allows only two of JSON-RPC's
standard codes and refuses every other, the harness codes `-32001` to `-32008` included.

| Code | Name | `data.detail` | When |
| :--- | :--- | :--- | :--- |
| `-32602` | `INVALID_PARAMS` | `VERB_MISMATCH` | The request's `verb` is not the verb of the subject it arrived on. |
| `-32602` | `INVALID_PARAMS` | `NO_SUCH_WORKER` | The request names a `dcc` the orchestrator supervises no sidecar for. |
| `-32603` | `INTERNAL_ERROR` | `RESTART_FAILED` | The restart did not bring the sidecar up. The reason is on the orchestrator's own stderr, not in the reply. |
| `-32603` | `INTERNAL_ERROR` | `SHUTTING_DOWN` | The orchestrator is stopping, so it starts and restarts nothing. |

The error is `{ code, message, data? }`. `message` is the code's name, and `data`, when
present, holds only `detail`, an uppercase token. The CLI prints the name and the token and
exits 1: see [The harness CLI](harness-cli.md#harness-workers).

Two cases get no answer at all, so there is no error to read: a request that is not a valid
`WorkersRequest`, which has no id to answer, and a request whose `target` is a shot the
orchestrator does not serve.

A failed `ping` is not a `ControlError`. The reply is a normal one, and the sidecar's entry
carries `ping: { ok: false, detail }` with one of these tokens:

| `ping.detail` | Meaning |
| :--- | :--- |
| `NOT_RUNNING` | The supervisor has no ready sidecar: it is starting, respawning, stopping or halted. |
| `TIMEOUT` | The sidecar did not answer `worker.ping` in time. |
| `DISCONNECTED` | The connection to the sidecar went away. |
| A sidecar error's name, from [the codes](#the-codes) above | The sidecar answered the ping with that error. |
| `RPC_ERROR` | Any other failure. |
