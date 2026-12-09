# Configuration

Every configuration file and environment variable the code reads, in tables, with defaults and
who reads each one. The last section says where secrets may and may not live.

## Configuration files

| File | Format | Read by |
| :--- | :--- | :--- |
| `packages/orchestrator/config/agents.json` | `agents_config.v1` contract | The orchestrator library, and the `harness` CLI to find an agent's DCC |
| `packages/orchestrator/config/path_map.json` | `path_map.v1` contract | The orchestrator's `PathResolver` |
| `packages/cron-bridge/schedules.json` | zod model in the cron bridge | The cron bridge and `harness schedule` |
| `recipes/*.yaml` | `recipe.v1` contract | `harness run`, and a schedule that names a recipe |
| `infra/docker-compose.yml` | Docker Compose | `pnpm bus:up` and `pnpm bus:down` |
| `infra/nats/streams/*.json` | JetStream stream config | The `nats-init` container, and the tests |
| `infra/nats/consumer-defaults.json` | JetStream consumer config | The tests. It is the config the orchestrator's consumer loop is meant to be given. |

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

`provider` and `model` are open strings. The model catalog has built-in settings for two
providers: `ollama` at `http://127.0.0.1:11434/v1`, which needs no key, and `openrouter` at
`https://openrouter.ai/api/v1`, whose key comes from `OPENROUTER_API_KEY`.
[Model routing and content flags](routing-and-content-flags.md) explains how the tiers are used.

!!! note "Planned"
    The shipped file is the design's example. Its `sidecar_cmd` values name workers that are
    not built yet (`usd-worker`, `houdini-worker`, `blender-worker`, `nuke-worker`,
    `comfyui-worker`). Only the mock worker exists.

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
be given a platform explicitly. The resolver turns the two optional keys into `--allowed-root`
and `--publish-prefix` flags for each sidecar. See [Security](security.md).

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
| `infra/nats/consumer-defaults.json` | Durable pull consumers: explicit acks, `ack_wait` 120 seconds, `max_deliver` 3 |

The files are in the JetStream API's own format, so durations are nanoseconds: `900000000000`
is 15 minutes. After editing a stream file, run `pnpm bus:up` again. See
[Event bus](event-bus.md).

## Environment variables

| Variable | Read by | Default | Meaning |
| :--- | :--- | :--- | :--- |
| `NATS_URL` | `harness` CLI, cron bridge, live-bus tests | `nats://127.0.0.1:<NATS_PORT>` | Where the bus is. May carry a user and password, which are never printed. |
| `NATS_PORT` | Compose, `harness` CLI, cron bridge, live-bus tests | `4222` | The bus port on the host. |
| `NATS_MONITOR_PORT` | Compose | `8222` | The NATS monitoring port on the host. |
| `HARNESS_AGENTS` | `harness` CLI | `packages/orchestrator/config/agents.json` | The agents file. `--agents` wins. |
| `HARNESS_SCHEDULES` | `harness` CLI | `packages/cron-bridge/schedules.json` | The schedules file. `--schedules` wins. |
| `HARNESS_SESSIONS` | `harness` CLI | `data/sessions` | The session stores. `--sessions` wins. |
| `HARNESS_USER` | `harness` CLI | The login name | Who is acting, as `cli:<user>`. |
| `INIT_CWD` | `harness` CLI | The working directory | Set by pnpm to the folder the command was typed in. Relative paths resolve against it. |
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
| `<sessions dir>/<session_id>.sqlite` | The orchestrator's Pi host | One store per session. `harness sessions` reads them, by default from `data/sessions`. |
| `<audit dir>/audit.jsonl` | The orchestrator's `AuditLog` | Rotated at the first line of a new UTC day to `audit-YYYY-MM-DD.jsonl`. The design's location is `logs/`, which is git-ignored. |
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
