# Developing

How the repository is laid out, which tools it uses, the checks every change must pass, the
language rules, how a new package is registered, and the project's process for decisions, pull
requests and reviews. The last section covers editing these docs.

## Repository layout

| Path | What it is |
| :--- | :--- |
| `packages/contracts` | The wire contracts: JSON Schemas with zod and pydantic models. See [Contracts](contracts.md). |
| `packages/sidecars/common-py` | `vfx_sidecar_common`, the NDJSON JSON-RPC server every sidecar is built on. |
| `packages/sidecars/mock-worker` | `vfx_mock_worker`, the in-memory sidecar. See [The mock worker](mock-worker.md). |
| `packages/sidecars/usd-worker` | `vfx_usd_worker`, the OpenUSD sidecar, on the `usd-core` wheel. See [The USD worker](usd-worker.md). |
| `packages/sidecars/blender-worker` | `vfx_blender_worker`, the sidecar that runs inside Blender, and `install_deps.py` for what Blender's Python lacks. See [The Blender worker](blender-worker.md). |
| `packages/sidecars/comfyui-worker` | `vfx_comfyui_worker`, the ComfyUI sidecar, which starts a ComfyUI of its own. See [The ComfyUI worker](comfyui-worker.md). |
| `packages/sidecars/nuke-worker` | `vfx_nuke_worker`, the sidecar that runs inside Nuke, and `install_deps.py` for what Nuke's Python lacks. See [The Nuke worker](nuke-worker.md). |
| `packages/cockpit/blender` | `bjorn_cockpit`, the panel in Blender, and `make_zip.py` that packs it. See [The cockpit](cockpit.md). |
| `packages/orchestrator` | The control plane: supervisor, sidecar client, path map, audit log, redactor, dispatcher, Pi host, model routing, the `bjorn workers` responder, and the per-shot entry point `src/main.ts` that `pnpm orchestrator` runs. Its config is in `config/`. |
| `packages/cron-bridge` | The cron bridge and `schedules.json`. See [Schedules and the cron bridge](schedules.md). |
| `packages/cli` | The `bjorn` command. See [The bjorn CLI](bjorn-cli.md). |
| `recipes/` | YAML recipes. See [Recipes](recipes.md). |
| `infra/` | Docker Compose for NATS, and the stream and consumer settings as JSON files. |
| `tests/contract` | Contract tests, vitest (`*.test.ts`) and pytest (`test_*.py`) side by side, and the shared fixtures. |
| `tests/orchestrator`, `tests/cron-bridge`, `tests/cli` | The TypeScript packages' tests. |
| `tools/codereview` | A runner and a prompt that send a pull request to another model: the second review of a pull request that changes code. `--slice` cuts its long files to what is near the diff. |
| `tools/shot` | Scripts with no model in them: `shot_create.py` makes a shot from the show's template and its facts, and the rest track its plate in Blender and bring the approved camera into its layout. A trial: there is no `bjorn` command for them yet. |
| `tools/workspace-packages.mjs` | A Node resolve hook that maps the workspace package names to their sources. |
| `docs/ARCHITECTURE_SPEC.md` | The architecture spec: the design, the build plan and the decision log. |
| `docs/log/` | The session diary, one file per month. |
| `docs-site/`, `mkdocs.yml` | This site. |
| `AGENTS.md`, `HANDOFF.md` | Conventions for contributors and coding agents, and the current state of the build. |

## Toolchain

| Side | Tools |
| :--- | :--- |
| TypeScript | pnpm (pinned by `packageManager`), Node 22, TypeScript in strict mode, oxlint, vitest, zod, ajv, and the `@nats-io/transport-node` and `@nats-io/jetstream` clients |
| Python | uv workspaces, Python 3.11 or newer, pydantic v2, jsonschema, pytest with pytest-asyncio, ruff |
| Bus | NATS JetStream in Docker Compose |

```sh
pnpm install
uv sync
pnpm bus:up
```

ruff's version and rule set are pinned in the root `pyproject.toml`, and oxlint's in
`package.json` and `.oxlintrc.json`, so lint is the same on every machine and in CI. The
Pi Durable packages are pinned to an exact version.

## Checks

These five commands are what CI runs
([`.github/workflows/check.yml`](https://github.com/byvfx/bjorn/blob/main/.github/workflows/check.yml)).
Run them before pushing:

```sh
uv run ruff check packages tests tools recipes
pnpm lint
pnpm typecheck
pnpm test
uv run pytest -q
```

- `pnpm lint` runs oxlint with one rule, a limit on a function's branches, as ruff has for
  Python. A file with a function that was over the limit when it was set has a ceiling of its
  own in `.oxlintrc.json`, which is lowered and never raised; the CLI's `dispatch`, one flat case
  per command, is excused by a comment and is the only one. `pnpm typecheck` also refuses
  unused variables, parameters and imports; an unused parameter an interface asks for starts
  with `_`.
- `pnpm test` needs `pnpm bus:up` for its live-bus tests. `SKIP_NATS_TESTS=1` skips them.
- `VFX_PYTHON` names the Python that runs the mock worker in the vitest suites when it is not
  the one in `.venv`.
- The Blender worker's tests run inside a real Blender and are skipped where none is found.
  `VFX_BLENDER` names one (pytest also takes `blender` from the `PATH`), and
  `VFX_BLENDER_SMOKE` a newer one for the smoke test. See
  [The Blender worker](blender-worker.md#testing-it).
- The ComfyUI worker's tests run against a fake ComfyUI, in CI too. The few on a real one are
  skipped unless `VFX_COMFYUI` and `VFX_COMFYUI_PYTHON` name it; CI has no GPU and skips them.
- The Nuke worker's tests run inside a real Nuke and are skipped unless `VFX_NUKE` names
  one that runs a script, with `VFX_NUKE_ARGS` for the flags it needs (`--indie`). CI has
  no Nuke and skips them. See [The Nuke worker](nuke-worker.md#testing-it).
- CI runs on Ubuntu with Python 3.11, the live bus and Blender 4.2 LTS and 5.2, and on Windows
  with Python 3.12 and the live-bus and Blender tests skipped. Both must stay green.
- A change that touches only Markdown in the repository root or under `docs/` does not start
  the check workflow.

## Language rules

**TypeScript is run as written.** There is no build step: Node runs the `.ts` files directly
and `tsc` only typechecks.

- Relative imports end in `.ts`.
- Only erasable syntax: no enums, no parameter properties. `tsconfig.json` enforces it with
  `erasableSyntaxOnly`.

**Python targets 3.11.** That is the floor in the root `pyproject.toml`, ruff's target version,
and what Linux CI runs.

The contracts add their own rules for schemas and models. They are listed under
[Contracts](contracts.md#rules-that-keep-the-validators-in-agreement).

## Registering a new workspace package

Workspace packages are not linked into `node_modules`. `pnpm-workspace.yaml` uses
`nodeLinker: hoisted` and does not hoist workspace packages, so that a checkout on a network
share works. A TypeScript package that others import by name is therefore registered in three
places, all mapping the name to its `src/index.ts`:

| File | Entry | Used by |
| :--- | :--- | :--- |
| `tsconfig.json` | `compilerOptions.paths` | `pnpm typecheck` and editors |
| `vitest.config.ts` | `resolve.alias` | `pnpm test` |
| `tools/workspace-packages.mjs` | `PACKAGES` | Entry points run by plain Node |

An entry point run by plain Node needs the hook on its command line, as the three scripts in
the root `package.json` have it (`cron-bridge`, `bjorn` and `orchestrator`):

```sh
node --import ./tools/workspace-packages.mjs packages/cli/src/main.ts
```

A Python package is added to the uv workspace in the root `pyproject.toml`: under
`[tool.uv.workspace]` `members`, under `[tool.uv.sources]`, and in the `dev` dependency group.

## One phase at a time and decisions first

The [architecture spec](https://github.com/byvfx/bjorn/blob/main/docs/ARCHITECTURE_SPEC.md) is
the single source of truth. Two rules follow from it.

- **One phase at a time.** The spec's build plan is a list of phases, each with acceptance
  criteria. Work stops for review when a phase's criteria pass, and the next phase does not
  start before that. The [roadmap](roadmap.md) shows where the build is.
- **Decisions first.** Nobody invents an RPC method, an envelope field or an error code. A
  change to the wire is a row in the spec's decision log (an ADR) first, agreed with the
  maintainer, then the schema, then the code.

A contract change is then four edits: the schema, the zod model, the pydantic model, and
fixtures. See [Contracts](contracts.md#changing-a-contract).

## Pull requests and reviews

This is the project's own process, as `AGENTS.md` states it. Pull requests are open to
collaborators only.

- Code changes go through a pull request, never straight to `main`.
- A pull request gets two reviews. The first is the author's own code review: before the first
  push it covers the whole branch against `main` and its findings are fixed before the pull
  request opens, and on a later push it covers what that push adds. Before the first push
  another reviewer of the author's own reads the branch too: a fresh agent (Fable 5.2 at high
  effort) that knows nothing of the session, with the prompt named below and the checkout to
  read. The Claude Code workflow `.claude/workflows/review-loop.js` runs the two together, runs
  each finding, fixes what is fixed and reviews the fixes again, three rounds at most.
- The second is another model's review (`openai/gpt-6.3-astra`, through OpenRouter), run once
  the first push that changes code is up. The runner sends the diff against `main` and the
  changed files to the model, with the prompt beside it (`tools/codereview/codereview_v2.md`),
  and posts the review as a single comment on the pull request, edited in place on a later
  run:

    ```sh
    uv run python tools/codereview/run.py --pr <number>
    ```

- `--slice` sends the long files cut to the parts near the diff, with their line numbers, and
  the spec cut to the sections the diff names or changes: about half the cost where long files
  change in places (nothing where they are new or rewritten, which go whole), on trial. A
  sliced review says so in its last line.

- `--model grok`, `--model deepseek` or `--model qwen` prints another model's review and posts
  nothing.
- Each finding is checked by running it, not by reading it, and then gets a tier and an origin
  (the change as first pushed, a fix made for an earlier round, or `main`):

    | Tier | What it is |
    |---|---|
    | Blocker | Restricted content or a secret gets out, work is lost without a word, or stored state is corrupted, on a path the repository ships |
    | Major | The same where it takes a narrow moment, a crash or an upgrade with work unfinished; or a wrong result, crash or hang a person meets on a shipped path |
    | Minor | Any other real finding, anything that takes an input nothing shipped makes, and a test that checks less than it claims |
    | Note | `main` has it too, or it cannot happen on the pinned dependencies |

- A Blocker and a Major are always fixed. A Minor is fixed only when its fix is small and adds
  no loop, retry or stored state; any other Minor, and a Note about `main`, becomes an issue
  labelled `found-in-review`.
- A finding that turns a new corner is left to an issue whatever the size of its fix: one in
  code the pull request does not change, about behaviour it is not for, or whose fix needs a
  new loop, retry, stored state, contract change or file. A Blocker or a Major there still gets
  the smallest fix that closes the hole, and the proper design becomes an issue.
- Such issues are filed with `tools/codereview/file_issue.py`, which labels each with its area
  (`tools/codereview/areas.json`, by the file it is about) and gives it the milestone of the
  phase it was found in. They are fixed by area, not one by one: an area is due at the end of
  its phase, or once it has three open issues, and one pull request then closes that area's
  issues after its findings are run again and the cause they share is looked for.
  `file_issue.py --due` lists the open ones by area.
- The other model reviews again only after a push that fixes a Blocker or a Major, or one that
  adds work of its own to the pull request, and three times on a pull request at most: a
  fourth round is the maintainer's to ask for. When two
  rounds running find most of their bugs in the fix of the round before, the fixing stops and
  that code is made simpler.
- One ledger comment on the pull request has a row for each finding: its tier, its origin and
  what became of it. The row of a Blocker or a Major also names the test, type or lint rule that
  catches it from now on, or says why nothing can. Every finding also goes in the log under
  `docs/log/`, with each run's time and cost.
- A pull request merges only when both reviews are handled, CI is green and the maintainer
  says so. Green CI alone is not enough.
- A pull request with no code in it (notes, docs, a decision in the spec) gets no review, nor does
  a Dependabot one. A schema, a recipe, a config file and CI count as code.

The runner needs the `clippa` command and its OpenRouter key on the machine. `--dry-run` makes
no model call and reports the size and cost.

## Commit messages

Commit messages are plain descriptive sentences that say what the change does, with no
prefixes.

## Secrets

Secrets come from environment variables or the OS keychain, and never go in a tracked file, a
fixture, a state object, an envelope, a checkpoint or a log line. That includes test code: a
token in a fixture is a made-up string. See [Configuration](configuration.md#secrets).

## Editing these docs

The pages live in `docs-site/`, one flat folder of lowercase file names. The site is MkDocs
with the Material theme, configured in `mkdocs.yml`.

Build it with every warning treated as an error:

```sh
uv run --no-project --python 3.12 --with-requirements requirements-docs.txt mkdocs build --strict
```

Preview it locally with the same command, using `serve`:

```sh
uv run --no-project --python 3.12 --with-requirements requirements-docs.txt mkdocs serve
```

- A new page must be added to `nav` in `mkdocs.yml`. A page left out of the nav is a warning,
  and so fails the strict build.
- Link to another page by file name, as `[text](file.md)`. A link to a page or an anchor that
  does not exist fails the strict build.
- Link to source files on GitHub, not by relative path.
- CI runs the strict build on every pull request that touches the site, and a push to `main`
  publishes it.
- The docs tools are listed in `requirements-docs.txt` and are separate from the application's
  lockfiles.

Keep the pages accurate about what is built. A statement should be checkable in a file, and a
feature that exists only in the spec is marked as planned.
