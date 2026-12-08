# VFX AI Agent Harness

A harness that runs one specialist AI agent per DCC (Houdini, Blender, Nuke, OpenUSD, ComfyUI).
Each agent drives its own persistent sidecar worker over JSON-RPC 2.0, and the agents coordinate
through a NATS JetStream event bus with human approval gates.

The design, the build plan and every locked decision live in
[docs/ARCHITECTURE_SPEC.md](docs/ARCHITECTURE_SPEC.md). It is the single source of truth: read it
before changing anything.

## Where it stands

Phase 0 of the spec's build plan (section 9) is done: the wire contracts, a mock sidecar and the
local event bus. Phase 1 is under way: the sidecar security layer and the first part of the
orchestrator (sidecar supervisor, path map, audit log). No agents yet.

| Path | What it is |
| :--- | :--- |
| `packages/contracts` | JSON Schemas (the source) with matching zod and pydantic v2 models: `EventEnvelope v1`, `PiDccAppState v1`, the sidecar JSON-RPC protocol, and the Phase 1 config and log shapes (`agents.json`, `path_map.json`, the audit line, recipes) |
| `packages/sidecars/common-py` | The NDJSON JSON-RPC server every sidecar is built on |
| `packages/sidecars/mock-worker` | A deterministic in-memory sidecar with injectable faults |
| `packages/orchestrator` | The control plane, so far: the sidecar supervisor and client, `config/path_map.json` and its resolver, the audit log, secret redaction |
| `infra/` | NATS JetStream in Docker Compose, with its three streams as files |
| `tests/contract` | The contract tests, in vitest and pytest |
| `tests/orchestrator` | The orchestrator's tests, against the real mock worker |

## Setup

Needs [pnpm](https://pnpm.io) (it fetches Node 22 if yours is another version),
[uv](https://docs.astral.sh/uv/) and Docker.

```sh
pnpm install
uv sync
pnpm bus:up        # NATS JetStream on 127.0.0.1:4222, streams created
```

## Checks

```sh
uv run ruff check packages tests tools
pnpm typecheck
pnpm test          # vitest; the live-bus tests need `pnpm bus:up`
uv run pytest -q
```

[AGENTS.md](AGENTS.md) has the conventions; [HANDOFF.md](HANDOFF.md) the current state.
