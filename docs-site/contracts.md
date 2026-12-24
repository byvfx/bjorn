# Contracts

The `packages/contracts` package defines every shape that crosses a process boundary. This
page lists the schema files, explains the four-validator rule and the model registry, and gives
the fixture format and the rules that keep a contract change consistent.

## What the package holds

Each contract exists three times, and the JSON Schema is the source:

| Form | Where | Used by |
| :--- | :--- | :--- |
| JSON Schema, draft 2020-12 | `packages/contracts/*.v1.json` | Both languages, as the reference |
| zod models | `packages/contracts/src/*.ts` (`@vfx-harness/contracts`) | The TypeScript control plane |
| pydantic v2 models | `packages/contracts/python/vfx_contracts/` (`vfx_contracts`) | The Python sidecars |

## Schema files

| File | Defines | Main definitions |
| :--- | :--- | :--- |
| [`event_envelope.v1.json`](https://github.com/byvfx/bjorn/blob/main/packages/contracts/event_envelope.v1.json) | Every message on the bus | `EventEnvelope`, `Routing`, `Trace`, `Durability`, `Pipeline`, `Governance`, `A2ATaskPayload`, `ApprovalGatePayload` |
| [`app_state.v1.json`](https://github.com/byvfx/bjorn/blob/main/packages/contracts/app_state.v1.json) | The state a session commits with every turn | `PiDccAppState`, `Lease`, `PipelineTarget`, `Sidecar`, `Checkpoint`, `InFlightTask`, `ProcessedKey`, and one context per DCC |
| [`rpc_protocol.v1.json`](https://github.com/byvfx/bjorn/blob/main/packages/contracts/rpc_protocol.v1.json) | The sidecar JSON-RPC protocol | `Meta`, the ten `MutateOp` shapes, params and results of the seven methods, `WorkerProgressNotification`, `ErrorCode`, `RpcErrorObject` |
| [`agents_config.v1.json`](https://github.com/byvfx/bjorn/blob/main/packages/contracts/agents_config.v1.json) | `agents.json` | `AgentsConfig`, `AgentEntry`, `LlmRef`, `WorkfileTemplate`, `Handoff`, `HandoffRecipe` |
| [`path_map.v1.json`](https://github.com/byvfx/bjorn/blob/main/packages/contracts/path_map.v1.json) | `path_map.json` | `PathMap`, `RootMounts`, `LogicalUri`, `Platform` |
| [`audit_entry.v1.json`](https://github.com/byvfx/bjorn/blob/main/packages/contracts/audit_entry.v1.json) | One line of the audit log | `AuditEntry`, `AuditKind`, `AuditLevel`, `AuditOutcome` |
| [`recipe.v1.json`](https://github.com/byvfx/bjorn/blob/main/packages/contracts/recipe.v1.json) | A recipe file | `Recipe`, `RecipeParameter`, `RecipeGovernance` |
| [`harness_control.v1.json`](https://github.com/byvfx/bjorn/blob/main/packages/contracts/harness_control.v1.json) | The request and reply of `bjorn workers` | `WorkersRequest`, `WorkersReply`, `Worker`, `PingOutcome`, `ControlError`, `ControlTarget` |
| [`shot_record.v1.json`](https://github.com/byvfx/bjorn/blob/main/packages/contracts/shot_record.v1.json) | A shot's `shot.json`: its facts, its camera data and the tracking gate a person sets (proposed, ADR-048) | `ShotRecord`, `Camera`, `Gate`, `Inputs`, `Suggestion` |

That is eight schema files. `schedules.json` has no schema here. It is read only through the
cron bridge's loader, and its zod model lives in `packages/cron-bridge`.

The pages that explain each shape: [Event bus](event-bus.md),
[Sessions and dispatch](sessions-and-dispatch.md), [Sidecar protocol](sidecar-protocol.md),
[Configuration](configuration.md), [Recipes](recipes.md) and, for `harness_control.v1`, the
section below.

### The harness control contract

`harness_control.v1` is the wire format of
[`bjorn workers`](bjorn-cli.md#bjorn-workers). It does not travel in an event envelope
or through a stream. The CLI sends one `WorkersRequest` as a plain NATS request on
`harness.control.workers.<verb>`, and every orchestrator that serves the request's target
answers with one `WorkersReply`. A status query has no session, idempotency key or trace, which
is why it has its own small contract.

| Definition | What it is |
| :--- | :--- |
| `Verb` | `status`, `ping` or `restart`: the last token of the subject. |
| `RequestId` | `ctl_` and 26 lowercase hex digits, made by the CLI. |
| `ControlTarget` | The shot an orchestrator serves: `show`, `sequence` and `shot`, each a non-empty string. |
| `WorkersRequest` | `spec_version` `"1.0"`, `verb`, `request_id` and `initiator` (such as `cli:<user>`), and optionally a `dcc`, a `session_id` and a `target`. |
| `WorkersReply` | `spec_version`, the request's `request_id`, the answering `orchestrator` (`<host>:<pid>`), its `target`, and either `workers` or `error`. |
| `Worker` | One supervised sidecar: `dcc`, `session_id` (the session it belongs to), `sidecar`, `halted` (its circuit is open), `crashes` (in the current crash window), and `ping` in a reply to `ping`. |
| `Sidecar`, `SidecarStatus`, `DccKind` | The `sidecar` block of the app state, as the supervisor sees it now: `endpoint`, `pid` (may be `null`), `status`, `last_ping_at`. The same definitions as in `app_state.v1.json`. |
| `PingOutcome` | How `worker.ping` answered: `ok`, with `ms` when it did and a `detail` token when it did not. |
| `ControlError` | `code`, `message` and optional `data`. Only `-32602` `INVALID_PARAMS` and `-32603` `INTERNAL_ERROR`. |
| `ControlErrorData` | One key, `detail`: an uppercase token. |
| `NonEmptyString`, `Timestamp` | The shared definitions. |

The rules across fields, each with an invalid fixture:

- A `WorkersRequest` with `verb` `restart` must name both `dcc` and `target`. A `session_id`
  narrows any verb to that session's sidecar; with a `dcc`, the two must agree.
- A `PingOutcome` with `ok: true` has `ms` and no `detail`. With `ok: false` it has `detail`
  and no `ms`.
- A `ControlError`'s `message` is its code's name.
- A `WorkersReply` has `workers` or `error`, never both and never neither.

A request, from the fixture `harness_control.WorkersRequest.restart.json`:

```json
{
  "spec_version": "1.0",
  "verb": "restart",
  "request_id": "ctl_0123456789abcdef0123456789",
  "initiator": "cli:tester",
  "dcc": "nuke",
  "target": { "show": "TEST_SHOW", "sequence": "sq010", "shot": "sh010" }
}
```

A reply to a `ping`, trimmed from the fixture `harness_control.WorkersReply.ping.json`:

```json
{
  "spec_version": "1.0",
  "request_id": "ctl_0123456789abcdef0123456789",
  "orchestrator": "render01:5120",
  "target": { "show": "TEST_SHOW", "sequence": "sq010", "shot": "sh010" },
  "workers": [
    {
      "dcc": "nuke",
      "session_id": "pi_sess_nuke_TEST_SHOW_sq010_sh010",
      "sidecar": {
        "endpoint": "tcp://127.0.0.1:9400",
        "pid": 4242,
        "status": "warm",
        "last_ping_at": "2026-12-08T20:15:00Z"
      },
      "halted": false,
      "crashes": 0,
      "ping": { "ok": true, "ms": 12 }
    }
  ]
}
```

The detail tokens of a `ControlError` and of a failed ping are listed under
[Error codes](error-codes.md#control-errors-of-bjorn-workers).

## The four-validator rule

Every piece of data is judged by four validators, and all four must give the same verdict:

| Validator | Language | Checks against |
| :--- | :--- | :--- |
| ajv | TypeScript | The JSON Schema |
| zod | TypeScript | The zod model |
| jsonschema | Python | The JSON Schema |
| pydantic | Python | The pydantic model |

The control plane is TypeScript and the sidecars are Python. If the two sides disagreed about
one message, a valid request could be refused, or an invalid one applied. The tests hold all
four to the same fixtures:
[`tests/contract/schema_parity.test.ts`](https://github.com/byvfx/bjorn/blob/main/tests/contract/schema_parity.test.ts)
for ajv and zod, and
[`tests/contract/test_schema_parity.py`](https://github.com/byvfx/bjorn/blob/main/tests/contract/test_schema_parity.py)
for jsonschema and pydantic.

Both languages expose the same two checks:

```ts
import { validateWithModel, validateWithSchema } from "@vfx-harness/contracts";

validateWithSchema("rpc_protocol.v1.json", "JsonRpcMessage", message);
validateWithModel("rpc_protocol.v1.json", "JsonRpcMessage", message);
```

```python
import vfx_contracts

vfx_contracts.validate_with_schema("rpc_protocol.v1.json", "JsonRpcMessage", message)
vfx_contracts.validate_with_model("rpc_protocol.v1.json", "JsonRpcMessage", message)
```

## The model registry

Each side has a `MODEL_REGISTRY`: for every schema file, one model per name under `$defs`,
stored under that same name. A test on each side compares the registry's names with the
schema's, so a definition with no model, or a model with no definition, fails the tests.

The tests check a few more things that keep the two sides honest:

- A definition that appears in several schema files (`Timestamp`, `NonEmptyString`) is the
  same in each, descriptions aside.
- The error code list and the request method list in code are the schema's lists, name for
  name.
- There is at least one valid and one invalid fixture for every schema file.
- In Python, what a model sends is what it accepts: each valid fixture survives a round trip.

## Fixtures

Fixtures live in `tests/contract/fixtures/valid/` and `tests/contract/fixtures/invalid/`. Both
test suites read the same files. A fixture is one JSON object:

```json
{
  "schema": "rpc_protocol.v1.json",
  "definition": "JsonRpcMessage",
  "why": "A worker.ping request.",
  "data": {
    "jsonrpc": "2.0",
    "id": 7,
    "method": "worker.ping",
    "params": {
      "meta": {
        "trace_id": "trc_nightly_sh010_20261206",
        "session_id": "pi_sess_nuke_sh010",
        "idempotency_key": "sh010:comp:update_read_fx_v014",
        "timeout_ms": 30000
      }
    }
  }
}
```

| Key | Meaning |
| :--- | :--- |
| `schema` | The schema file |
| `definition` | The name under `$defs` the data is judged against |
| `why` | One sentence saying what the fixture shows. It is the failure message. |
| `data` | The data itself |

The file name is `<schema-stem>.<Definition>.<slug>.json`, for example
`rpc_protocol.JsonRpcMessage.request_worker_ping.json`. The folder states the verdict: all four
validators must accept everything in `valid/` and refuse everything in `invalid/`.

## Changing a contract

A contract change is always four edits, made together:

1. The JSON Schema.
2. The zod model.
3. The pydantic model.
4. Fixtures: at least one valid and one invalid.

A change to the wire (a method, an envelope field, an error code) needs a decision record in
the architecture spec first, then the schema, then the code. See
[Developing](developing.md#one-phase-at-a-time-and-decisions-first).

## Rules that keep the validators in agreement

The four validators do not behave the same by default. These rules remove the differences.

| Rule | Why |
| :--- | :--- |
| A string format is a `pattern`, never `format`. | Validators differ on whether they check `format` at all. |
| Character classes are spelled out: `[0-9]`, not `\d`. | In Python `\d` matches digits of other scripts too. |
| Every integer is bounded by ±(2^53 − 1). | TypeScript and Python must read the same number. |
| An integral float (`5.0`) is an integer. | `5` and `5.0` get one verdict from all four. |
| An open value is `JsonValue` and an open object is `JsonObject`, never a bare `{"type": "object"}`. | The numbers inside an open value are bounded too, at any depth. |
| An optional field is left out, never `null`. | One spelling of "absent" on the wire. |
| A field that may be `null` is required, and listed in its pydantic model's `nullable`. | The exception is explicit and visible. |
| Every object is closed: `additionalProperties: false`, `z.strictObject`, `extra="forbid"`. | An unknown key is an error on both sides, not silently dropped on one. |
| A rule across fields is `if`/`then` in the schema, `superRefine` in zod and a `model_validator` in pydantic, with an invalid fixture for it. | Cross-field rules are where hand-written models drift from the schema. |

One consequence for Python code: leave an optional keyword out instead of passing `None`,
because the models refuse `None` for an optional field.

The Python side also re-anchors each schema pattern before use: in Python's `re` a trailing `$`
matches before a final newline, which JavaScript and pydantic do not allow.

## Two helpers worth knowing

- `effectiveRoutingPolicy` (TypeScript) and `effective_routing_policy` (Python) return
  `local_only` whenever an envelope has any content flag, whatever its stated policy. An
  envelope with flags and `allow_cloud_escalation` is schema-valid: the lock is applied by this
  function. See [Model routing and content flags](routing-and-content-flags.md).
- `ERROR_CODES` (TypeScript) and `ErrorCode` (Python) hold the codes listed on
  [Error codes](error-codes.md).
