# Getting started

How to install Bjorn from a clone, start the local bus, run the checks, talk to the mock worker
by hand, publish a recipe and start the orchestrator for one shot. The steps here need no DCC:
they use the mock worker, which keeps its scene in memory. The workers for OpenUSD, Blender,
ComfyUI and Nuke are built, and each has a page that says what it needs.

## What runs today

| Thing | Status |
| :--- | :--- |
| The five checks (ruff, oxlint, typecheck, vitest, pytest) | <span class="bj-badge bj-badge-built">Built</span> |
| Local NATS JetStream with its three streams (`pnpm bus:up`) | <span class="bj-badge bj-badge-built">Built</span> |
| The mock worker, started by hand | <span class="bj-badge bj-badge-built">Built</span> |
| `pnpm bjorn ...`, `bjorn workers` included, and `pnpm cron-bridge` | <span class="bj-badge bj-badge-built">Built</span> |
| `pnpm orchestrator --target show/sequence/shot`: one shot's orchestrator, which consumes that shot's events and runs its agents | <span class="bj-badge bj-badge-built">Built</span> |
| The end-to-end acceptance tests of Phase 1 (`tests/e2e`, on the live bus with the mock worker) | <span class="bj-badge bj-badge-built">Built</span> |
| The end-to-end acceptance test of Phase 2 (`tests/e2e`, on the live bus with Blender and OpenUSD) | <span class="bj-badge bj-badge-built">Built</span> |
| The end-to-end acceptance test of Phase 3 (`tests/e2e`, on the live bus with the ComfyUI worker on a fake ComfyUI) | <span class="bj-badge bj-badge-built">Built</span> |
| One orchestrator process for a whole sequence | <span class="bj-badge bj-badge-planned">Planned</span> |
| The [USD worker](usd-worker.md), on `usd-core` with no DCC installed | <span class="bj-badge bj-badge-built">Built</span> |
| The [Blender worker](blender-worker.md), inside Blender 4.2 LTS or 5.2 | <span class="bj-badge bj-badge-built">Built</span> |
| The [ComfyUI worker](comfyui-worker.md), on a ComfyUI of its own | <span class="bj-badge bj-badge-built">Built</span> |
| The [Nuke worker](nuke-worker.md), inside Nuke Indie 17 | <span class="bj-badge bj-badge-built">Built</span> |
| The Nuke agent's recipes on that worker | <span class="bj-badge bj-badge-progress">Partly built</span> `nuke_shot_comp` and `nuke_shot_comp_roto`, tested end to end with a scripted model |
| Houdini worker | <span class="bj-badge bj-badge-planned">Planned</span> |

The host, the dispatcher and the supervisor live in `packages/orchestrator`, and
`pnpm orchestrator` runs them as one process per shot. That process starts the sidecars named
in `agents.json`. Of the shipped file's five workers all but Houdini's are built, and the
Blender, ComfyUI and Nuke ones start only where their DCC is installed. A hands-on run of an
agent whose worker cannot start needs an agents file that starts the mock worker in its place,
and any run of an event needs a model the agent can reach.
[Start the orchestrator for one shot](#start-the-orchestrator-for-one-shot) has the steps.
Phase 1's acceptance tests pass against the mock worker, Phase 2's against Blender and OpenUSD,
and Phase 3's against a fake ComfyUI, all with a scripted model. A real model has driven
Blender, OpenUSD and a real ComfyUI by hand, outside the tests, and none has driven Nuke. The
[roadmap](roadmap.md) has the order of what comes next.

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

These are the same five commands CI runs:

```sh
uv run ruff check packages tests tools recipes
pnpm lint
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

`bjorn run` compiles a recipe and its parameters into one event and publishes it to
`VFX_EVENTS`:

```sh
pnpm bjorn run --recipe recipes/nightly_slapcomp.yaml \
  --param show=TEST_SHOW --param sequence=sq010 --param shot=sh010
```

What it needs: the bus up with its streams, and `packages/orchestrator/config/agents.json` (the
default), which says which DCC the recipe's `target_agent` drives. Publishing does not need a
running orchestrator. On success it prints three lines:

- `published evt_<26 hex digits> on schedule.nuke.dailies_slapcomp`
- the trace id, the session (`pi_sess_nuke_TEST_SHOW_sq010_sh010`) and the idempotency key
  (`sh010:nightly_slapcomp:nuke:<26 hex digits>:run`)
- because this recipe has `requires_approval: true`, a reminder that an export or final render
  in it waits for `bjorn approve <trace_id>`

`bjorn run` does not wait for the run. On its own it proves that the recipe, its parameters
and the envelope are valid, and that the bus accepts the publish. The envelope stays in
`VFX_EVENTS` until the orchestrator of its shot consumes it, which is the next section.

Two more commands work without an orchestrator: `pnpm bjorn schedule list` reads
`schedules.json` and prints each schedule with its next fire time, and `pnpm cron-bridge --once`
publishes whatever fired in the last five minutes and exits. See
[The bjorn CLI](bjorn-cli.md) and [Schedules and the cron bridge](schedules.md).

## Start the orchestrator for one shot

One orchestrator process serves one shot:

```sh
pnpm orchestrator --target TEST_SHOW/sq010/sh010
```

It loads `agents.json` and `path_map.json`, connects to the bus, and starts one sidecar per
agent in `agents.json` by running the agent's `sidecar_cmd` with the sidecar flags appended.
Then it opens the Pi Durable host, creates two durable consumers of its own (one on
`VFX_EVENTS`, one on the decisions in `VFX_APPROVALS`) and answers `bjorn workers`.
[Configuration](configuration.md#the-orchestrator) lists its flags, what it writes and how it
exits.

### What it needs

- **The bus**, started with `pnpm bus:up`.
- **Linux, WSL2 or Windows.** `path_map.json` has no column for macOS, and the orchestrator
  refuses to start there.
- **An agents file whose sidecars can start.** Of the five `sidecar_cmd` values in the
  shipped `agents.json` four name a worker that is built. The USD agent's starts anywhere. The
  Blender agent's starts where `blender` is on the `PATH` and
  [its dependencies are installed](blender-worker.md#installing-what-it-needs), the ComfyUI
  agent's where [`VFX_COMFYUI` and `VFX_COMFYUI_PYTHON`](comfyui-worker.md#starting-it) name a
  ComfyUI, and the Nuke agent's where `nuke` is on the `PATH` with
  [its dependencies](nuke-worker.md#installing-what-it-needs). The Houdini agent's names a
  worker that is not built. With that file the orchestrator serves the shot with the sidecars that start and reports the others
  as not started. With a file none of whose sidecars start, it exits with code 2 and
  `orchestrator: no sidecar of agents.json started for TEST_SHOW/sq010/sh010`.
- **A model for the agent, to run an event.** Starting the orchestrator and asking it about
  its sidecars need no model. A turn does: it is a request to the agent's `primary_llm`. The
  shipped agents use the `ollama` provider at `http://127.0.0.1:11434/v1`, so a real turn
  needs Ollama running on the machine with the model the agents file names. A new clone does
  not have that, and nothing in the repository installs it.

### Against the mock worker

To try it without a DCC, write an agents file whose `sidecar_cmd` is the mock worker. This one
keeps the shipped `nuke_agent`, which is the agent the `nightly_slapcomp` recipe targets, and
swaps its command:

```json
{
  "agents": {
    "nuke_agent": {
      "dcc": "nuke",
      "primary_llm": { "provider": "ollama", "model": "qwen2.5-coder:14b" },
      "local_fallback_llm": { "provider": "ollama", "model": "qwen2.5-coder:32b" },
      "escalation_llm": { "provider": "openrouter", "model": "anthropic/claude-sonnet-4" },
      "escalate_on": [],
      "max_tokens_per_turn": 8192,
      "max_turns_per_event": 10,
      "sidecar_cmd": ["uv", "run", "mock-worker"]
    }
  }
}
```

```sh
pnpm orchestrator --target TEST_SHOW/sq010/sh010 --agents <that file>
```

The supervisor adds the flags itself: the transport (a Unix socket, or a loopback TCP port
with a token it generates on Windows), `--dcc nuke`, `--shot sh010`, a scratch folder, and the
`--allowed-root` and `--publish-prefix` flags from `path_map.json`. The live-bus test
[`tests/orchestrator/orchestrator.bus.test.ts`](https://github.com/byvfx/bjorn/blob/main/tests/orchestrator/orchestrator.bus.test.ts)
does the same with the `.venv` Python and `-m vfx_mock_worker`.

Once the sidecars are up it prints three lines:

- `orchestrator <host>:<pid> serves TEST_SHOW/sq010/sh010 with the nuke sidecar`
- the two durable consumers, named
  `orchestrator_TEST_SHOW_sq010_sh010_<8 hex digits>_events` on `VFX_EVENTS` and
  `..._decisions` on `VFX_APPROVALS`
- a reminder that `bjorn workers status --target TEST_SHOW/sq010/sh010` asks it how its
  sidecars are

That last command needs no model, so it is the quickest check that the process is up:

```sh
pnpm bjorn workers status --target TEST_SHOW/sq010/sh010
```

It prints one line per sidecar, starting
`TEST_SHOW/sq010/sh010 (<host>:<pid>) nuke: warm, pid <pid>, last ping <time>`. See
[The bjorn CLI](bjorn-cli.md#bjorn-workers).

### What happens to a bjorn run event

With the orchestrator up, the event from [Publish a recipe](#publish-a-recipe) is delivered to
its events consumer. An event published before the orchestrator first started is delivered too:
a new shot's consumer starts from what `VFX_EVENTS` still holds.

1. An event for another shot is acknowledged without being run or recorded. Its own
   orchestrator gets it too.
2. For its own shot, the dispatcher appends an `event_received` line to `logs/audit.jsonl`.
3. The host opens the session's store, here
   `data/sessions/pi_sess_nuke_TEST_SHOW_sq010_sh010.sqlite`. From then on
   `pnpm bjorn sessions list` shows the session.
4. The host runs the agent's turn on the agent's `primary_llm`. The agent's tools are the
   sidecar's `scene.inspect`, `scene.validate`, `scene.mutate` and `scene.checkpoint`.
5. A turn that completes records the event's idempotency key as `completed` in the session,
   and the message is acknowledged.
6. A turn that fails is sent back to the bus with a backoff. After the envelope's
   `max_attempts` it goes to `VFX_DLQ` and a `dlq_routed` line goes to the audit log.

Without a reachable model, step 4 cannot complete. The repository's tests run this path with a
scripted stand-in for the model, not a real one.

!!! note "A scene needs a workfile"
    The orchestrator opens the workfile an event names in `pipeline.workfile`, and the session
    keeps it for its later events (see
    [a session's workfile](sessions-and-dispatch.md#a-sessions-workfile)). A session no event
    has given one opens its agent's `workfile` from
    [`agents.json`](configuration.md#agentsjson). The agents file written above gives its
    agent none, so either add a `workfile` to it or name one for the run with
    `bjorn run --workfile`: a path under one of the roots in `path_map.json`, which the
    mock worker checks and does not read. Without either, the mock worker answers every scene
    call the agent makes with `-32001` and detail `NO_SCENE_OPEN`.

Stop the orchestrator with Ctrl+C. It stops consuming, lets the messages under way finish,
closes the sessions and reaps the sidecars. A second Ctrl+C kills the sidecars at once.

## Where to look when something breaks

| Symptom | What to do |
| :--- | :--- |
| `bjorn: NATS is not reachable at ...` | Run `pnpm bus:up`, or set `NATS_URL` to where the bus is. |
| `bjorn: the bus refused it: ...` | The server answered but a stream is missing. `pnpm bus:up` creates the streams. |
| Port 4222 or 8222 is taken | Set `NATS_PORT` or `NATS_MONITOR_PORT` before `pnpm bus:up`. The CLI, the cron bridge and the tests read `NATS_PORT` too, so set it in their shell as well. |
| The bus holds stale data | `pnpm bus:down`, then `docker compose -f infra/docker-compose.yml down -v` drops the volume. |
| A stream file in `infra/nats/streams/` was edited | Run `pnpm bus:up` again. It rebuilds `nats-init` and updates the stream. |
| vitest reports `no Python environment at ...` | Run `uv sync`, or set `VFX_PYTHON`. |
| The mock worker exits with `--tcp-port needs the bearer token in VFX_SIDECAR_AUTH_TOKEN` | Set the variable in the shell that starts it. |
| A request is answered `-32600` `UNAUTHORIZED` | `meta.auth_token` is missing or differs from the worker's token. |
| A request is answered with another error | [Error codes](error-codes.md) lists every code and its detail tokens. |
| `orchestrator: NATS is not reachable at ...` | Run `pnpm bus:up`, or set `NATS_URL`. |
| `orchestrator: the <dcc> sidecar (<agent>) did not start: ...` | That agent's `sidecar_cmd` did not produce a listening sidecar. The orchestrator goes on with the others. |
| `orchestrator: no sidecar of agents.json started for ...` | No `sidecar_cmd` worked. Give `--agents` a file whose commands exist, such as the mock worker's. |
| `bjorn: no orchestrator is running: ...` | `bjorn workers` found nothing listening. Start an orchestrator. |
| `bjorn: no orchestrator serves <show>/<sequence>/<shot>` | Orchestrators are running, but none for that `--target`. |
| An agent does not use its cloud model, and `audit.jsonl` has `cloud_escalation_blocked` with a `shot_record` | The shot has no `shot.json` that says which content flags apply. [The shot's record](routing-and-content-flags.md#the-shots-record) says what to write. |
| The same, with a `session_restricted_by` | An earlier event of the session had a content flag or was `local_only`. [Its session stays local](routing-and-content-flags.md#a-restricted-event-restricts-its-session); a new one starts with `bjorn run --session <id>`, but on the same workfile it opens the same scene: if that must stay local too, put the flag in `shot.json`. |
| An event is dead-lettered with `session <id> ... holds an unfinished event of <another shot>` | Two shots shared that session in an earlier build, and one left an event unfinished in it. Nothing more is run there. Stop the orchestrator, move `<session_id>.sqlite` and the `-wal` and `-shm` files beside it out of its data directory, and send the event again: [the session starts anew](sessions-and-dispatch.md#the-pi-durable-host). |

The audit trail is `audit.jsonl`, written by the orchestrator's `AuditLog`. `pnpm orchestrator`
writes it to `logs/` in the repository root unless `--logs` names another folder. The mock
worker started by hand and `bjorn run` on its own write no audit file. The mock worker's own
log lines go to stderr.

## Working from a network share

A checkout on a network share has no symlinks, and Docker Desktop cannot bind-mount it. The
repository is set up for that: pnpm copies dependencies with `nodeLinker: hoisted`, and
`nats-init` is a built image, not a mounted folder. Two settings help on a share:

- Set `UV_LINK_MODE=copy`.
- Point `UV_PROJECT_ENVIRONMENT` at a folder on a local disk. pytest runs about three times
  faster that way. Then set `VFX_PYTHON` to that environment's interpreter for `pnpm test`.

[Configuration](configuration.md) lists every file and environment variable.
