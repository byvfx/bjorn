# Configuration

Every configuration file and environment variable the code reads, in tables, with defaults and
who reads each one. The last section says where secrets may and may not live.

## Configuration files

| File | Format | Read by |
| :--- | :--- | :--- |
| `packages/orchestrator/config/agents.json` | `agents_config.v1` contract | The orchestrator, for its agents, their models and the sidecars it starts, and the `harness` CLI to find an agent's DCC |
| `packages/orchestrator/config/path_map.json` | `path_map.v1` contract | The orchestrator's `PathResolver`, for each sidecar's jail flags and scratch folder |
| `packages/cron-bridge/schedules.json` | zod model in the cron bridge | The cron bridge, `harness schedule`, and the orchestrator for each schedule's overlap policy |
| `recipes/*.yaml` | `recipe.v1` contract | `harness run`, and a schedule that names a recipe |
| `infra/docker-compose.yml` | Docker Compose | `pnpm bus:up` and `pnpm bus:down` |
| `infra/nats/streams/*.json` | JetStream stream config | The `nats-init` container, and the tests |
| `infra/nats/consumer-defaults.json` | JetStream consumer config | The orchestrator, for its two durable consumers, and the tests |

The first, second and fourth are checked against their [contracts](contracts.md) when loaded:
an unknown key or a missing required key refuses the file.

## agents.json

One entry per agent under `agents`, keyed by a lowercase name. A trimmed entry from the shipped
file:

```json
{
  "agents": {
    "nuke_agent": {
      "dcc": "nuke",
      "primary_llm": { "provider": "ollama", "model": "qwen2.5-coder:14b" },
      "local_fallback_llm": { "provider": "ollama", "model": "qwen2.5-coder:32b" },
      "local_vlm": { "provider": "ollama", "model": "qwen2.5-vl:7b" },
      "escalation_llm": { "provider": "openrouter", "model": "anthropic/claude-sonnet-4" },
      "escalate_on": ["missing_aov_a2a", "dcc_scene_error_twice"],
      "max_tokens_per_turn": 8192,
      "max_turns_per_event": 10,
      "sidecar_cmd": ["nuke", "-t", "packages/sidecars/nuke-worker/worker.py"]
    }
  }
}
```

| Key | Required | Meaning |
| :--- | :--- | :--- |
| `dcc` | Yes | `houdini`, `blender`, `nuke`, `usd` or `comfyui`. One agent per DCC: the loader refuses two agents with the same one. |
| `primary_llm` | Yes | `{ provider, model }` for routine turns. |
| `local_fallback_llm` | Yes | The local model used when cloud escalation is blocked. |
| `local_vlm` | No | A local vision model. |
| `escalation_llm` | Yes | The model escalated to. |
| `escalate_on` | Yes | Lowercase trigger tokens. May be empty. |
| `max_tokens_per_turn` | Yes | Integer, 1 or more. |
| `max_turns_per_event` | Yes | Integer, 1 or more. |
| `sidecar_cmd` | Yes | The program and its arguments, at least one element. The supervisor appends the sidecar flags. |
| `workfile` | No | The file this agent keeps of a shot, as a template: a logical URI or a host path in which `{{show}}`, `{{sequence}}` and `{{shot}}` stand for the event's. A session that no event has given a workfile opens it. See [a session's workfile](sessions-and-dispatch.md#a-sessions-workfile). |
| `handoffs` | No | What to publish when one of the agent's events completes with an exported file: a list of `{ "recipe": { "path", "parameters"? } }`, the path relative to this file. See [Handoffs](sessions-and-dispatch.md#handoffs). |

`provider` and `model` are open strings. The model catalog has built-in settings for two
providers: `ollama` at `http://127.0.0.1:11434/v1`, which needs no key, and `openrouter` at
`https://openrouter.ai/api/v1`, whose key comes from `OPENROUTER_API_KEY`.
[Model routing and content flags](routing-and-content-flags.md) explains how the tiers are used.

A `workfile` template may use those three placeholders and no other, each as often as the
path needs. A single brace, another name in braces, an empty string, or the word `unset`
(what a session's state says while it has no workfile) does not load. The
shipped file gives the USD agent `shows://{{show}}/{{sequence}}/{{shot}}/usd/{{shot}}.usda`
and the Blender agent `shows://{{show}}/{{sequence}}/{{shot}}/layout/{{shot}}_layout.blend`:
change them to where your show keeps those files. A template names one file per shot, with no
version in it; `harness run --workfile` names another file for a run.

The shipped Blender agent hands its exports to the USD agent with
`recipes/usd_stage_layout.yaml`. A handoff's recipe is read when the orchestrator starts, and a fault in one stops it there with
every problem listed: a file that is not a recipe, a recipe whose `target_agent` is not in this
file, one without a string parameter `artifact_uri`, a parameter the recipe does not have, two
handoffs of one agent that name the same recipe, or a topic that `VFX_EVENTS` does not take. `parameters` gives the recipe's other
values, a string or a pair of integers each. It may not set `show`, `sequence`, `shot` or
`artifact_uri`, which come from the event that finished.

!!! note "Planned"
    The shipped file is the design's example. Of its `sidecar_cmd` values four name a worker
    that is built: the USD agent's (`uv run usd-worker`, the [USD worker](usd-worker.md)), the
    Blender agent's (`blender --background --python ...`, the
    [Blender worker](blender-worker.md), which needs a Blender on the `PATH` and
    [its dependencies installed](blender-worker.md#installing-what-it-needs)), and the ComfyUI
    agent's (`uv run comfyui-worker`, the [ComfyUI worker](comfyui-worker.md)), which starts
    where `VFX_COMFYUI` and `VFX_COMFYUI_PYTHON` name a ComfyUI checkout and its Python and
    exits at once where they don't; it has no recipe yet. The Nuke agent's (`nuke -t ...`,
    the [Nuke worker](nuke-worker.md)) is built too: it needs `nuke` on the `PATH`,
    [its dependencies installed](nuke-worker.md#installing-what-it-needs), `"--indie"`
    before `"-t"` on an Indie licence, and a `workfile` template or an event that names
    the script. The `houdini-worker` is not built. So `pnpm orchestrator` with the shipped
    file starts the USD and Blender sidecars, the ComfyUI and Nuke ones where it can, and
    reports the others as not started. To drive another agent, give it an agents file whose
    `sidecar_cmd` starts the mock worker, as in
    [Getting started](getting-started.md#start-the-orchestrator-for-one-shot).

## path_map.json

Maps logical URIs such as `shows://TEST_SHOW/sq010/sh010` to host paths on each platform. The
shipped file:

```json
{
  "roots": {
    "shows": {
      "linux": "/shows",
      "wsl2": "/mnt/z/shows",
      "win32": "Z:/shows",
      "remote_serverless": "/mnt/shows"
    },
    "scratch": {
      "linux": "/tmp/vfx-harness-scratch",
      "wsl2": "/tmp/vfx-harness-scratch",
      "win32": "C:/Temp/vfx-harness-scratch",
      "remote_serverless": "/tmp/scratch"
    }
  }
}
```

| Key | Required | Meaning |
| :--- | :--- | :--- |
| `roots` | Yes | Root name (lowercase token) to its mount on `linux`, `wsl2`, `win32` and `remote_serverless`. A root names at least one platform. |
| `allowed_roots` | No | The path jail, as a list of logical URIs. Absent: every root in `roots` that is mounted on the platform. |
| `immutable_publish_prefixes` | No | Write-once globs. Absent: `["*/publish/*"]`. A glob may start with a logical root. |

The resolver picks the platform itself: `win32` on Windows, `wsl2` on Linux under WSL2 (seen
from `WSL_DISTRO_NAME` or the kernel release), otherwise `linux`. macOS has no column and must
be given a platform explicitly. `pnpm orchestrator` gives none, so it refuses to start on
macOS. The resolver turns the two optional keys into `--allowed-root` and `--publish-prefix`
flags for each sidecar. See [Security](security.md).

The orchestrator also takes its scratch root from this file: the mount of the root named
`scratch` on the platform, or `vfx-harness-scratch` in the OS temp folder when the file has no
such mount.

## schedules.json and recipes

Both have their own pages: [Schedules and the cron bridge](schedules.md) and
[Recipes](recipes.md).

## The bus

| File | What it sets |
| :--- | :--- |
| `infra/docker-compose.yml` | The `nats` server (JetStream, data in the `nats-data` volume, both ports on loopback only) and the one-shot `nats-init` |
| `infra/nats/streams/VFX_EVENTS.json` | Subjects `schedule.>`, `houdini.>`, `blender.>`, `nuke.>`, `usd.>`, `comfyui.>`, `a2a.>`; kept 7 days; duplicate window 15 minutes |
| `infra/nats/streams/VFX_APPROVALS.json` | Subjects `workflow.approval_requested`, `workflow.approved`, `workflow.rejected`; kept 7 days; duplicate window 15 minutes |
| `infra/nats/streams/VFX_DLQ.json` | Subject `dlq.>`; kept 30 days |
| `infra/nats/consumer-defaults.json` | Durable pull consumers: explicit acks, `ack_wait` 120 seconds, `max_deliver` 250 |

The files are in the JetStream API's own format, so durations are nanoseconds: `900000000000`
is 15 minutes. After editing a stream file, run `pnpm bus:up` again. See
[Event bus](event-bus.md).

## The orchestrator

```sh
pnpm orchestrator --target <show>/<sequence>/<shot> [--agents <path>] [--path-map <path>] \
  [--schedules <path>] [--sessions <dir>] [--logs <dir>]
```

One process serves one shot. Like `harness`, it is a pnpm script that runs the TypeScript
source (`packages/orchestrator/src/main.ts`) with Node.

| Flag | Default | Meaning |
| :--- | :--- | :--- |
| `--target <show>/<sequence>/<shot>` | None. Required. | The shot this process serves: three non-empty parts. |
| `--agents <path>` | `packages/orchestrator/config/agents.json` | The agents file. |
| `--path-map <path>` | `packages/orchestrator/config/path_map.json` | The path map. |
| `--schedules <path>` | `packages/cron-bridge/schedules.json` | The schedules file, read only for each schedule's `overlap_policy`. A file that does not load is reported, and every schedule is treated as `skip`. |
| `--sessions <dir>` | `data/sessions` | Where the session stores are written. |
| `--logs <dir>` | `logs` | Where `audit.jsonl` is written. |

The defaults are in the repository, wherever the command is typed. A relative path on the
command line resolves against `INIT_CWD`, the folder the command was typed in. `NATS_URL`, or
`NATS_PORT` with the host `127.0.0.1`, says where the bus is. The entry point does not read
the `HARNESS_*` variables: its files are set by flags only. The path map reads
`WSL_DISTRO_NAME`, and the model catalog reads `OPENROUTER_API_KEY` when a request to
`openrouter` is made.

### What it starts

1. It loads the files above, builds the model catalog and connects to the bus. A provider in
   `agents.json` other than `ollama` and `openrouter` has no settings and refuses the start.
2. It starts one sidecar per agent in `agents.json`, for the agent's own session of the shot
   (another session gets its own at its first event): the agent's `sidecar_cmd`, then the
   transport flags, `--dcc`, `--shot`, `--scratch-dir`, and the path map's `--allowed-root`
   and `--publish-prefix` flags. On Windows the transport is loopback TCP on a free port
   (`--tcp-host 127.0.0.1 --tcp-port 0`) with a token the supervisor generates. Elsewhere it
   is `--socket` with a Unix socket in the OS temp folder. A sidecar has 60 seconds to say
   where it listens.
3. A sidecar that does not start is reported on stderr and left out until the orchestrator is
   started again. If none starts, the orchestrator exits.
4. It opens the Pi Durable host on the sessions folder and answers `harness workers` on
   `harness.control.workers.*`.
5. It creates, or updates, two durable consumers from `infra/nats/consumer-defaults.json`: one
   on `VFX_EVENTS`, and one on `VFX_APPROVALS` filtered to `workflow.approved` and
   `workflow.rejected`. Each handles up to five messages at once.

Every orchestrator's consumer gets every event, because a subject names no shot. An event whose
`pipeline` is another shot is acknowledged without being run or recorded.

| Thing | Name |
| :--- | :--- |
| Durable consumers | `orchestrator_<show>_<sequence>_<shot>_<hash>_events` and `..._decisions` |
| A sidecar's scratch folder | `<scratch root>/<session_id>_<hash>`, the hash taken over the shot and the session id |
| A sidecar's Unix socket | `pi-<session_id>_<hash>.sock`, or `pi-<16 hex digits>.sock` when that path would be longer than 103 bytes |
| A DCC's session | `pi_sess_<dcc>_<show>_<sequence>_<shot>` |

`<hash>` is the first 8 hex digits of a SHA-256 over the three parts, so two different shots
do not share a name even when a part holds an `_`. In the first three rows a character other
than a letter, a digit, `_` or `-` becomes `-`. The session id has no hash.

The consumers are durable: they keep their place between runs of a shot's orchestrator. A shot
served for the first time gets what the streams still hold.

### Output, stopping and exit codes

Once it is serving, the orchestrator prints three lines on stdout: its id (`<host>:<pid>`),
the shot and the DCCs whose sidecars started; the names of its two consumers; and the
`harness workers status --target ...` command that asks it how its sidecars are. Everything
else goes to stderr as lines starting `orchestrator:`, such as a sidecar that did not start or
one whose circuit has opened.

The first SIGINT or SIGTERM stops it cleanly: it stops consuming, lets the messages under way
finish, closes the sessions, then stops the sidecars. A second signal kills the sidecar
process trees at once. On Windows, which has no signals, only Ctrl+C in the orchestrator's own
console stops it cleanly, and a `taskkill` without `/T` leaves its sidecars running.

| Exit code | When |
| :--- | :--- |
| `0` | Stopped cleanly after one SIGINT or SIGTERM. |
| `1` | A consumer failed, for example because its stream is gone. The orchestrator stops the rest and exits. |
| `2` | It could not start: a bad flag, a missing or malformed `--target`, an agents file or path map that does not load, a provider without settings, a bus that cannot be reached, or no sidecar started. The reason is one line on stderr. |
| `130`, `143` | A second SIGINT or SIGTERM arrived while it was stopping. |

!!! note "Planned"
    One orchestrator process for a whole sequence is later work. Today each shot needs its own
    process.

## Environment variables

| Variable | Read by | Default | Meaning |
| :--- | :--- | :--- | :--- |
| `NATS_URL` | `harness` CLI, orchestrator, cron bridge, live-bus tests | `nats://127.0.0.1:<NATS_PORT>` | Where the bus is. May carry a user and password, which are never printed. |
| `NATS_PORT` | Compose, `harness` CLI, orchestrator, cron bridge, live-bus tests | `4222` | The bus port on the host. |
| `NATS_MONITOR_PORT` | Compose | `8222` | The NATS monitoring port on the host. |
| `HARNESS_AGENTS` | `harness` CLI | `packages/orchestrator/config/agents.json` | The agents file. `--agents` wins. The orchestrator takes `--agents` only. |
| `HARNESS_SCHEDULES` | `harness` CLI | `packages/cron-bridge/schedules.json` | The schedules file. `--schedules` wins. The orchestrator takes `--schedules` only. |
| `HARNESS_SESSIONS` | `harness` CLI | `data/sessions` | The session stores. `--sessions` wins. The orchestrator takes `--sessions` only. |
| `HARNESS_USER` | `harness` CLI | The login name | Who is acting, as `cli:<user>`. |
| `INIT_CWD` | `harness` CLI, orchestrator | The working directory | Set by pnpm to the folder the command was typed in. Relative paths resolve against it. |
| `VFX_SIDECAR_AUTH_TOKEN` | Every sidecar on TCP | None: the sidecar does not start without it | The bearer token requests must carry in `meta.auth_token`. The supervisor generates one per process. By hand, any string you make up. |
| `MOCK_WORKER_FAULTS` | Mock worker | Empty | Fault specs, comma-separated. See [The mock worker](mock-worker.md#fault-injection). |
| `OPENROUTER_API_KEY` | Orchestrator's model catalog | None | The key for the `openrouter` provider, read when a request is made. |
| `WSL_DISTRO_NAME` | Orchestrator's path map | Set by WSL | Marks Linux as `wsl2`. |
| `VFX_PYTHON` | vitest suites | `.venv/bin/python`, or `.venv/Scripts/python.exe` on Windows | The Python that runs the mock worker in tests. |
| `SKIP_NATS_TESTS` | vitest suites | Unset | `1` skips the tests that need a live bus. |
| `UV_LINK_MODE` | uv | uv's own | Set to `copy` on a network share. |
| `UV_PROJECT_ENVIRONMENT` | uv | `.venv` | Put the environment on a local disk for faster tests. |
| `UV_PYTHON` | uv | uv's own | CI sets it to pick the Python version of each runner. |

The review runner `tools/codereview/run.py` reads `GITHUB_TOKEN` or `GH_TOKEN` when it posts a
review. It is a development tool, not part of the harness.

## Files written at run time

| Path | Written by | Notes |
| :--- | :--- | :--- |
| `<sessions dir>/<session_id>.sqlite` | The orchestrator's Pi host | One store per session. `pnpm orchestrator` writes them to `data/sessions` unless `--sessions` names another folder, and `harness sessions` reads them, by default from the same place. |
| `<audit dir>/audit.jsonl` | The orchestrator's `AuditLog` | `pnpm orchestrator` writes it to `logs/`, which is git-ignored, unless `--logs` names another folder. Rotated at the first line of a new UTC day to `audit-YYYY-MM-DD.jsonl`. Several orchestrators append to the one file. |
| `<scratch root>/<session_id>_<hash>/` | The orchestrator's supervisor | Each supervised sidecar's `--scratch-dir`, created before the sidecar starts. |
| `<scratch dir>/mock-checkpoints.json` | The mock worker | Its checkpoints and their idempotency keys. |

## Secrets

Secrets are API keys, tokens and `meta.auth_token`.

- They come from environment variables or the OS keychain. The code on this checkout reads
  environment variables only.
- They never go in a tracked file, a fixture, a state object, an envelope, a checkpoint or a
  log line. `.env` files and a `secrets/` folder are git-ignored, and nothing loads a `.env`
  file for you.
- The sidecar token is never a command-line flag, so it does not show in the process list.
- The orchestrator's redactor treats every environment variable whose name contains `KEY`,
  `TOKEN`, `SECRET`, `PASSWORD`, `PASSWD`, `CREDENTIAL` or `PRIVATE` as a secret. Their values
  (of eight characters or more) are replaced with `[REDACTED]` in every audit line, and so is
  any field named like a credential (`auth_token`, `api_key`, `password` and similar).
- A sidecar is spawned without those variables. It gets only its own token.
- A `-32602` error lists where the parameters were wrong, never the values that were sent.
