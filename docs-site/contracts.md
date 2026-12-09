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
| [`rpc_protocol.v1.json`](https://github.com/byvfx/bjorn/blob/main/packages/contracts/rpc_protocol.v1.json) | The sidecar JSON-RPC protocol | `Meta`, the nine `MutateOp` shapes, params and results of the seven methods, `WorkerProgressNotification`, `ErrorCode`, `RpcErrorObject` |
| [`agents_config.v1.json`](https://github.com/byvfx/bjorn/blob/main/packages/contracts/agents_config.v1.json) | `agents.json` | `AgentsConfig`, `AgentEntry`, `LlmRef` |
| [`path_map.v1.json`](https://github.com/byvfx/bjorn/blob/main/packages/contracts/path_map.v1.json) | `path_map.json` | `PathMap`, `RootMounts`, `LogicalUri`, `Platform` |
| [`audit_entry.v1.json`](https://github.com/byvfx/bjorn/blob/main/packages/contracts/audit_entry.v1.json) | One line of the audit log | `AuditEntry`, `AuditKind`, `AuditLevel`, `AuditOutcome` |
| [`recipe.v1.json`](https://github.com/byvfx/bjorn/blob/main/packages/contracts/recipe.v1.json) | A recipe file | `Recipe`, `RecipeParameter`, `RecipeGovernance` |

`schedules.json` has no schema here. Only the cron bridge reads it, and its zod model lives in
`packages/cron-bridge`.

!!! note "Planned"
    The design names one more contract, `harness_control.v1`, for the request and reply of
    `harness workers`. It is not in the package on this checkout.

The pages that explain each shape: [Event bus](event-bus.md),
[Sessions and dispatch](sessions-and-dispatch.md), [Sidecar protocol](sidecar-protocol.md),
[Configuration](configuration.md) and [Recipes](recipes.md).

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
