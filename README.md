<p align="center">
  <a href="https://byvfx.github.io/bjorn/">
    <picture>
      <source media="(prefers-color-scheme: dark)" srcset="docs-site/assets/bjorn-mark.svg">
      <img src="docs-site/assets/bjorn-mark-light.svg" width="72" height="72" alt="Bjorn docs">
    </picture>
  </a>
</p>

<h1 align="center">Bjorn</h1>

<p align="center">
  <b>Every mutation has a checkpoint. Every publish has a person.</b><br>
  A harness for running AI agents inside a VFX pipeline.
</p>

<p align="center">
  <a href="https://github.com/byvfx/bjorn/actions/workflows/check.yml"><img src="https://github.com/byvfx/bjorn/actions/workflows/check.yml/badge.svg?branch=main" alt="check"></a>
  <a href="https://github.com/byvfx/bjorn/actions/workflows/docs.yml"><img src="https://github.com/byvfx/bjorn/actions/workflows/docs.yml/badge.svg?branch=main" alt="docs"></a>
  <a href="https://ko-fi.com/byvfx"><img src="https://img.shields.io/badge/Ko--fi-Support%20Bjorn-ff5e5b?logo=ko-fi&logoColor=white" alt="Ko-fi"></a>
</p>

**Bjorn** is designed to run one specialist AI agent per DCC: Houdini, Blender, Nuke, OpenUSD and
ComfyUI. Each agent drives its own persistent sidecar worker over JSON-RPC 2.0,
the agents coordinate over a NATS JetStream event bus, and an export, a queued workflow or a
final render is held until a person approves it.

It is the plumbing around the agents: schedules, sessions, retries, rollback, approvals, model
routing and the audit trail.

> [!NOTE]
> **Where it stands.** It is early, and no show has run on it. The control plane is built, and
> `pnpm orchestrator --target show/sequence/shot` runs it for one shot. The OpenUSD, Blender and
> ComfyUI workers are built, and a real model has driven each in runs by hand. The Nuke worker is
> built and tested on Nuke Indie 17 only, and two recipes run on it in an end-to-end test:
> `nuke_shot_comp`, which a local model has also run by hand as far as the approval, and
> `nuke_shot_comp_roto`, for a shot with a client's roto. The Houdini and
> DaVinci Resolve workers are planned, both in Phase 4 of the
> [roadmap](https://byvfx.github.io/bjorn/roadmap/).

**The docs are at [byvfx.github.io/bjorn](https://byvfx.github.io/bjorn/).** New here:
[Overview](https://byvfx.github.io/bjorn/overview/), then
[Getting started](https://byvfx.github.io/bjorn/getting-started/).

```mermaid
flowchart LR
  cron["cron bridge<br/>schedules.json"] --> bus
  cli["bjorn CLI<br/>recipes"] --> bus
  bus(["NATS JetStream<br/>events · approvals · dead letters"]) --> host
  subgraph host ["Pi Durable host"]
    direction TB
    disp["dispatcher"] --> sess["one session per DCC, per shot"]
  end
  sess -->|"JSON-RPC 2.0"| side["sidecar worker<br/>checkpoint · mutate · validate"]
  sess -. "gated call held" .-> gate{{"approval gate"}}
  gate -. "approved" .-> sess
  person(["a person"]) --> gate
```

## What it holds to

- **A checkpoint before every mutation.** A scene is never changed without a verified checkpoint
  to roll back to.
- **A person on the gate.** In an event that requires approval, a gated call (an export, a
  queued workflow, a final render) waits for `bjorn approve`.
- **Every mutation is idempotent.** A replayed event is dropped and a replayed call returns the
  first result. Neither changes anything.
- **No agent touches another's sidecar.** Work crosses between agents only as events on the bus,
  and an event past its hop ceiling is dead-lettered.
- **Restricted shots stay local.** A shot with a content flag never reaches a cloud model, and
  its preview is left out of webhook messages.
- **Everything is on the record.** Calls, rollbacks, approvals and dead letters each append a
  line to the audit log, with secrets redacted.

## What is built

| Part | Where | Status |
| :--- | :--- | :--- |
| Wire contracts: JSON Schema, zod and pydantic, four validators that must agree | `packages/contracts` | Built |
| The NDJSON JSON-RPC server every sidecar uses | `packages/sidecars/common-py` | Built |
| A deterministic mock worker with injectable faults | `packages/sidecars/mock-worker` | Built |
| Supervisor, dispatcher, Pi Durable host, model routing, audit log, approval gate | `packages/orchestrator` | Built |
| The orchestrator's entry point, one process per shot (`pnpm orchestrator`) | `packages/orchestrator` | Built |
| Schedules as deterministic bus events | `packages/cron-bridge` | Built |
| `bjorn run`, `schedule`, `sessions`, `approve`, `reject`, `workers`, and YAML recipes | `packages/cli`, `recipes/` | Built |
| NATS JetStream in Docker Compose, its three streams as files | `infra/` | Built |
| End-to-end acceptance of Phase 1, on a live bus with the mock worker | `tests/e2e` | Built |
| The OpenUSD worker, on the `usd-core` wheel | `packages/sidecars/usd-worker` | Built |
| The Blender worker, inside Blender 4.2 LTS or 5.2 | `packages/sidecars/blender-worker` | Built |
| The ComfyUI worker, on a ComfyUI of its own | `packages/sidecars/comfyui-worker` | Built |
| The Nuke worker, inside Nuke Indie 17 | `packages/sidecars/nuke-worker` | Built |
| End-to-end acceptance of Phase 2 (Blender and OpenUSD) and Phase 3 (the ComfyUI worker on a fake ComfyUI) | `tests/e2e` | Built |
| The cockpit, a panel in the artist's own Blender | `packages/cockpit/blender` | Built |
| The Nuke agent's shot comp, published once a person approves it, tested end to end on Nuke Indie with a scripted model | `recipes/nuke_shot_comp.yaml`, `recipes/nuke_shot_comp_roto.yaml`, `recipes/nuke/shot_comp.py` | Built |
| The Nuke agent's other recipes on the Nuke worker | | Planned |
| Houdini and DaVinci Resolve workers | | Planned |
| One orchestrator process for a whole sequence | | Planned |

## Quick start

Needs [pnpm](https://pnpm.io) (it fetches Node 22 if yours is another version),
[uv](https://docs.astral.sh/uv/) and Docker.

```sh
pnpm install
uv sync
pnpm bus:up        # NATS JetStream on 127.0.0.1:4222, streams created
```

Then the checks, the same five CI runs:

```sh
uv run ruff check packages tests tools recipes
pnpm lint
pnpm typecheck
pnpm test          # vitest; the live-bus tests need `pnpm bus:up`
uv run pytest -q
```

[Getting started](https://byvfx.github.io/bjorn/getting-started/) goes on from there: the mock
worker by hand, a recipe through the `bjorn` CLI, one shot's orchestrator against the mock
worker, and where to look when something breaks. The orchestrator is not in the block above
because the Blender, ComfyUI and Nuke workers it starts need their applications installed (to try
it without them, give it an agents file that starts the mock worker), and running an event needs
a model for the agent to call.

## In the repo

- `docs/ARCHITECTURE_SPEC.md`: the design, the build plan and every decision. The single source
  of truth: read it before changing anything.
- `docs-site/`: the docs site's pages (MkDocs Material, `mkdocs.yml`). Edit them in the same
  pull request as the code they describe.
- `packages/`, `infra/`, `recipes/`: the code, as in the table above.
- `tests/contract`: vitest and pytest side by side. `tests/orchestrator`, `tests/cron-bridge`,
  `tests/cli`: vitest, mostly against the mock worker. `tests/e2e`: each phase's acceptance on a
  live bus. `tests/cockpit`: the panel in Blender.
- `AGENTS.md`: the conventions and the review process. `HANDOFF.md`: the current state between
  work sessions. `docs/log/`: the dated diary.

## Contributing

Issues are open. Pull requests are limited to collaborators. A change to the wire is a decision record in the
spec first, then the schema, then the code:
[Developing](https://byvfx.github.io/bjorn/developing/) has the rest.

## Related projects

- [BIF](https://github.com/byvfx/bif) — Compose USD layers and render scenes in Rust.
- [Comfyless](https://github.com/byvfx/comfyless) — Switch ComfyUI workflows between local and cloud GPUs.

[More experiments and software](https://byvfx.github.io/)

## License

Copyright (C) Brandon Young.

Licensed under the [GNU Affero General Public License v3.0 or later](LICENSE) (AGPL-3.0-or-later).
You may use, change and share it, commercially too, provided that whatever you distribute, or run
for others over a network, with this code in it is released under the same licence, with its source.

Releases made before 2026-12-30 were under the MIT licence, and those copies stay MIT.

Commercial licences, for use in a closed-source product or service, are available: contact
Brandon Young through [byvfx.com](https://byvfx.com).
