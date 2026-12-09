# Getting started

How to install Bjorn from a clone, start the local bus, run the checks, talk to the mock worker
by hand and publish a recipe. One thing first: there is no real DCC to drive yet. What runs
today is the control plane and its tests, against a mock worker that keeps its scene in memory.

## What runs today

| Thing | Status |
| :--- | :--- |
| The four checks (lint, typecheck, vitest, pytest) | <span class="bj-badge bj-badge-built">Built</span> |
| Local NATS JetStream with its three streams (`pnpm bus:up`) | <span class="bj-badge bj-badge-built">Built</span> |
| The mock worker, started by hand | <span class="bj-badge bj-badge-built">Built</span> |
| `pnpm harness ...` and `pnpm cron-bridge` | <span class="bj-badge bj-badge-built">Built</span> |
| A long-running orchestrator process that consumes events and runs agents | <span class="bj-badge bj-badge-progress">In progress</span> |
| Houdini, Blender, Nuke, OpenUSD and ComfyUI workers | <span class="bj-badge bj-badge-planned">Planned</span> |

The host, the dispatcher and the supervisor exist as libraries in `packages/orchestrator` and
are exercised by the tests. Nothing starts them as a process yet, so an event published by hand
is stored on the bus and waits. The [roadmap](roadmap.md) has the order of what comes next.

## Prerequisites

- [pnpm](https://pnpm.io). The version is pinned by `packageManager` in `package.json`. pnpm
  fetches Node 22 for the scripts when the machine's own Node is another major version.
- [uv](https://docs.astral.sh/uv/). It creates `.venv` and installs the Python workspace.
  Python 3.11 is the floor.
- Docker with Compose, for the bus.

## Install

```sh
git clone https://github.com/byvfx/bjorn.git
cd bjorn
pnpm install
uv sync
```

## Start the bus

```sh
pnpm bus:up
```

This starts NATS with JetStream on `127.0.0.1:4222` (monitoring on `127.0.0.1:8222`), waits for
it to be healthy, then runs a one-shot `nats-init` container that creates or updates the three
streams: `VFX_EVENTS`, `VFX_APPROVALS` and `VFX_DLQ`. Running it again is safe. `pnpm bus:down`
stops it. The [event bus](event-bus.md) page describes the streams.

## Run the checks

These are the same four commands CI runs:

```sh
uv run ruff check packages tests tools
pnpm typecheck
pnpm test
uv run pytest -q
```

`pnpm test` includes tests against the live bus, so it needs `pnpm bus:up` first. Setting
`SKIP_NATS_TESTS=1` skips those tests. The vitest suites start the mock worker with the Python
in `.venv`. `VFX_PYTHON` names another interpreter when the environment lives elsewhere.

## Run the mock worker by hand

On TCP the worker requires a bearer token, read from `VFX_SIDECAR_AUTH_TOKEN`. Any string you
make up will do:

```sh
export VFX_SIDECAR_AUTH_TOKEN="<any string you make up>"
uv run mock-worker --tcp-port 9400 --dcc mock --shot sh010 --scratch-dir <dir>
```

In PowerShell, set the variable with `$env:VFX_SIDECAR_AUTH_TOKEN = "<the string>"`. On Linux
and macOS, `--socket <path>` in place of `--tcp-port 9400` listens on a Unix socket, which needs
no token. The worker logs to stderr. A line ending in `listening on tcp://127.0.0.1:9400` says
it is up.

The protocol is one JSON object per line. Connect to the port with any client that can write a
line to a TCP socket and read one back, and send a `worker.ping`. The request below is the
`worker.ping` fixture from `tests/contract/fixtures/valid/`, on one line, with the token added
to `meta`:

```json
{"jsonrpc":"2.0","id":7,"method":"worker.ping","params":{"meta":{"trace_id":"trc_nightly_sh010_20261206","session_id":"pi_sess_nuke_sh010","idempotency_key":"sh010:comp:update_read_fx_v014","timeout_ms":30000,"auth_token":"<the string you set>"}}}
```

The answer is one line with the same `id` and a `result` holding `status` (`warm` for an idle
worker), `version`, `pid` and `active_task_id` (`null` when nothing is running). A request with
no token, or another one, is answered with error `-32600`, message `INVALID_REQUEST` and
`data.detail` `UNAUTHORIZED`.

The next call is usually `scene.open` with a `workfile`. Every path a request names must be
absolute and lie under `--scratch-dir` or an `--allowed-root`, or the answer is `-32001` with
detail `PATH_OUTSIDE_SANDBOX`. [The mock worker](mock-worker.md) lists the flags, the ops and
the faults, and [Sidecar protocol](sidecar-protocol.md) has every method.

## Publish a recipe

`harness run` compiles a recipe and its parameters into one event and publishes it to
`VFX_EVENTS`:

```sh
pnpm harness run --recipe recipes/nightly_slapcomp.yaml \
  --param show=TEST_SHOW --param sequence=sq010 --param shot=sh010
```

What it needs: the bus up with its streams, and `packages/orchestrator/config/agents.json` (the
default), which says which DCC the recipe's `target_agent` drives. It does not need a running
orchestrator. On success it prints three lines:

- `published evt_<26 hex digits> on schedule.nuke.dailies_slapcomp`
- the trace id, the session (`pi_sess_nuke_TEST_SHOW_sq010_sh010`) and the idempotency key
  (`sh010:nightly_slapcomp:nuke:<26 hex digits>:run`)
- because this recipe has `requires_approval: true`, a reminder that an export or final render
  in it waits for `harness approve <trace_id>`

!!! note "Planned"
    Nothing consumes the event yet. With no orchestrator entry point on this checkout, the
    envelope stays in `VFX_EVENTS` and no agent turn runs. `harness run` proves the recipe, its
    parameters and the envelope are valid, and that the bus accepts the publish.

Two more commands work without an orchestrator: `pnpm harness schedule list` reads
`schedules.json` and prints each schedule with its next fire time, and `pnpm cron-bridge --once`
publishes whatever fired in the last five minutes and exits. See
[The harness CLI](harness-cli.md) and [Schedules and the cron bridge](schedules.md).

## Where to look when something breaks

| Symptom | What to do |
| :--- | :--- |
| `harness: NATS is not reachable at ...` | Run `pnpm bus:up`, or set `NATS_URL` to where the bus is. |
| `harness: the bus refused it: ...` | The server answered but a stream is missing. `pnpm bus:up` creates the streams. |
| Port 4222 or 8222 is taken | Set `NATS_PORT` or `NATS_MONITOR_PORT` before `pnpm bus:up`. The CLI, the cron bridge and the tests read `NATS_PORT` too, so set it in their shell as well. |
| The bus holds stale data | `pnpm bus:down`, then `docker compose -f infra/docker-compose.yml down -v` drops the volume. |
| A stream file in `infra/nats/streams/` was edited | Run `pnpm bus:up` again. It rebuilds `nats-init` and updates the stream. |
| vitest reports `no Python environment at ...` | Run `uv sync`, or set `VFX_PYTHON`. |
| The mock worker exits with `--tcp-port needs the bearer token in VFX_SIDECAR_AUTH_TOKEN` | Set the variable in the shell that starts it. |
| A request is answered `-32600` `UNAUTHORIZED` | `meta.auth_token` is missing or differs from the worker's token. |
| A request is answered with another error | [Error codes](error-codes.md) lists every code and its detail tokens. |

The design's audit trail is `logs/audit.jsonl`, written by the orchestrator's `AuditLog`. Since
the orchestrator does not run as a process yet, a hands-on session today produces no audit file.
The mock worker's own log lines go to stderr.

## Working from a network share

A checkout on a network share has no symlinks, and Docker Desktop cannot bind-mount it. The
repository is set up for that: pnpm copies dependencies with `nodeLinker: hoisted`, and
`nats-init` is a built image, not a mounted folder. Two settings help on a share:

- Set `UV_LINK_MODE=copy`.
- Point `UV_PROJECT_ENVIRONMENT` at a folder on a local disk. pytest runs about three times
  faster that way. Then set `VFX_PYTHON` to that environment's interpreter for `pnpm test`.

[Configuration](configuration.md) lists every file and environment variable.
