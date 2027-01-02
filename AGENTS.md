# Bjorn (VFX AI Agent Harness): notes for coding agents

Read HANDOFF.md first: the current state between sessions (which phase is built, what the user
decided, what is waiting on them, gotchas), kept short. The session diary is
`docs/log/<YYYY-MM>.md`: grep it for history, don't read it whole. At the end of a session update
HANDOFF.md in place (no diaries there) and add a dated entry at the end of the month's log.

`docs/ARCHITECTURE_SPEC.md` is the single source of truth (sections 1 to 11). Build one phase of
section 9 at a time and stop for review when its acceptance criteria pass. Never invent an RPC
method, an envelope field or an error code: a change to the wire is an ADR row in section 10
first, agreed with the user, then the schema, then the code.

## Shape

- `packages/contracts`: the wire contracts. The JSON Schemas (`*.v1.json`, draft 2020-12) are the
  source; `src/*.ts` holds the zod models and `python/vfx_contracts/` the pydantic v2 models.
  Each side has a `MODEL_REGISTRY` with one model per `$defs` name, and a test fails when a name
  has no model. A contract change is always four edits: the schema, the zod model, the pydantic
  model, and fixtures in `tests/contract/fixtures/` (at least one valid, one invalid).
- A fixture is `{"schema", "definition", "why", "data"}`, named
  `<schema-stem>.<Definition>.<slug>.json`. Every fixture is judged by four validators (ajv, zod,
  jsonschema, pydantic) and all four must agree with the folder it is in.
- `packages/sidecars/common-py` (`vfx_sidecar_common`): the NDJSON JSON-RPC server every sidecar
  uses. It owns framing, params validation, the single-mutation lock (`-32005`), the idempotency
  cache (`-32006`), `timeout_ms` (`-32003`), `worker.ping`/`worker.cancel` and the standard CLI
  flags. A sidecar subclasses `SidecarWorker` and raises `RpcError`; it never writes to the
  socket itself except through `CallContext.progress`. `CheckpointStack` is the checkpoints of
  one workfile with the idempotency keys each holds, and their file in `--scratch-dir`: a
  worker gives it a snapshot and how to write and read one. `DccThread` (ADR-032) runs a
  worker's blocking DCC calls one at a time beside the server's loop: its handlers are
  `return await self.dcc.call(ctx, self._scene_x, ...)`, and everything that touches the DCC
  runs inside such a call. A call cancelled while the DCC works on it sets
  `ctx.abandoned`, and the server ends the process (exit code 70) once it has answered. A
  worker calls `self.dcc.commit_point()` before the step it cannot take back (`batch.commit()`):
  it raises in a cancelled call, and past it a cancel waits for the call's result.
  `run_beside` is the runner for a DCC that owns the main thread. The host reads a worker's
  `dcc_context` after every mutation (ADR-034): a worker answers that read without cooking
  or evaluating anything, and has a test of its cost (`CONTEXT_READ_BUDGET_S`). `FileBatch`
  is the files of one batch of exports: written under temporary names, moved into place or
  discarded together. Given the worker's jail (`FileBatch(dry_run=..., jail=self.jail)`), its
  commit holds the write-once rule against another sidecar publishing the same version.
- `packages/sidecars/mock-worker` (`vfx_mock_worker`): the deterministic in-memory sidecar the
  contract tests and (from Phase 1) the orchestrator's tests run against. Faults are injected with
  `--fault NAME[:COUNT]` or `MOCK_WORKER_FAULTS`. Its checkpoints, with their idempotency keys,
  are written to `mock-checkpoints.json` in `--scratch-dir`, so a respawned mock has them back.
- `packages/sidecars/usd-worker` (`vfx_usd_worker`, Phase 2, spec 6.9): the OpenUSD sidecar,
  on `pxr` from the `usd-core` wheel (pinned to one release in its own `pyproject.toml`).
  `worker.py` has the methods, `values.py` JSON to USD values and back, `rules.py` the three
  validation rules on `pxr.UsdValidation`, `export.py` the commit. Edits go to an anonymous
  layer; the root layer's file is never written. Its tests are `tests/contract/test_usd_*.py`,
  on real `.usda` files, and one under the supervisor in `tests/orchestrator`.
- `packages/sidecars/blender-worker` (Phase 2, spec 6.9): the sidecar that runs inside Blender
  (`blender --background --python worker.py -- <flags>`), built against 4.2 LTS. It is not a
  uv workspace member: Blender's own Python runs it. `worker.py` is the bootstrap that puts the
  checkout's packages and `.deps/py<XY>` on the path, `install_deps.py` fills that folder
  (`pydantic` and `jsonschema` at `uv.lock`'s versions), and `vfx_blender_worker/` has the
  worker (`worker.py`), the strict JSON-to-property conversion (`params.py`) and the four rules
  (`rules.py`). Every mutation saves a copy of the scene to `--scratch-dir` first: that copy
  is what a failed batch reopens and what a checkpoint is. `bpy` is measured, not remembered:
  check a behaviour with a script in Blender before writing code on it. Its tests
  (`tests/contract/test_blender_worker.py`, one in `tests/orchestrator/supervisor.test.ts`)
  build their `.blend` files with `tests/contract/blender_scene.py`.
- `packages/sidecars/nuke-worker` (Phase 4, spec 6.13, ADR-044): the sidecar that runs inside
  Nuke's terminal mode (`nuke -t worker.py <flags>`, `--indie` before `-t` on an Indie
  licence), built and tested on Nuke Indie 17. Not a uv workspace member, and laid out as
  the Blender worker is: `worker.py` the bootstrap, `install_deps.py` for `.deps/py<XY>`.
  In `vfx_nuke_worker/`, `script.py` is the only module that calls Nuke, and it does
  everything by name (`nuke.tcl`, `nuke.knob`, `nuke.execute`): Indie hands out ten `Node`
  objects, so the worker asks for none, and a test scans the source for a call that
  returns one. `knobs.py` is the strict JSON-to-knob text (Nuke takes almost any text, so
  `set_param` checks the JSON type against the knob's class, refuses `[` and `$`, and
  reads the knob back), `frames.py` the frame tokens, `rules.py` the three rules,
  `worker.py` the methods. Nuke's calls stay on the main thread (`run_beside`). Every
  mutation saves a copy of the script to `--scratch-dir` first, the failed batch's way
  back and the checkpoint; always `scriptClear` before `scriptOpen` (without it Nuke
  starts a second, GUI Nuke). A render cannot be stopped, so a cancelled one ends the
  worker. Nuke is measured, not remembered: check a behaviour with a script before writing
  code on it. Its tests (`tests/contract/test_nuke_worker.py`, `test_nuke_values.py` with
  no Nuke in it, one in `tests/orchestrator/supervisor.test.ts`) build their scripts with
  `tests/contract/nuke_scene.py`, in the Nuke they run on (`.nkind` on Indie, `.nk`
  otherwise). `recipes/nuke/shot_comp.py`, run in Nuke the same way, builds the shot's comp script
  that `recipes/nuke_shot_comp.yaml` drives (`recipes/nuke_shot_comp_roto.yaml` for one written
  with `--roto`), and `tests/e2e/nuke_comp.bus.test.ts` runs both recipes on it in a real Nuke.
- `packages/sidecars/comfyui-worker` (`vfx_comfyui_worker`, Phase 3, spec 6.12, ADR-041): the
  ComfyUI sidecar. It starts a ComfyUI of its own (`process.py`: a pinned checkout named by
  `--comfyui-main` and `--comfyui-python`, headless, its folders in the scratch dir, watched
  and restarted, and tied to the worker so a killed worker takes it along) and speaks to it
  over HTTP and its WebSocket (`client.py`). `graph.py` has the API workflow, the
  `<name>.bjorn.json` list of what an agent may change, the `/object_info` checks, cloud nodes
  and derived seeds; `worker.py` the methods; `rules.py` the rules on the outputs; `models.py`
  the model files' hashes; `colour.py` the colour boundary (a layer out of a multilayer EXR,
  and PyOpenColorIO conversions in and back by the show's config, `--ocio-config` or `$OCIO`). No `DccThread`: every ComfyUI call is awaited, and a cancel
  interrupts the prompt. Its tests (`tests/contract/test_comfyui_worker.py`) run against a
  fake ComfyUI (`tests/contract/comfyui/fake_comfyui.py`, started as ComfyUI is, with faults
  set over HTTP); `test_comfyui_real.py` runs a real one where `VFX_COMFYUI` and
  `VFX_COMFYUI_PYTHON` name it.
- `packages/cockpit/blender` (ADR-040): the cockpit, an add-on that is a panel in the artist's
  own Blender (`bjorn_cockpit`, a Blender extension with its `blender_manifest.toml`, packed by
  `make_zip.py` with the folder settings a fresh install starts with). Not a uv workspace member. `core.py`
  has the logic and no `bpy`: it runs the `bjorn` command (Node on the source, never a
  shell, `--json --via cockpit`, an environment without anything named like a secret) and
  reads `audit.jsonl`; `ui.py` draws the snapshot `core.Cockpit` leaves and queues work on its
  thread, never running the command while Blender draws. It holds no API key and changes no
  scene. The one thing it hands to the operating system is an approval request's preview, at a
  click, and only what `core.look_at` passes (in a folder of the path map or the scratch
  folder, a known picture or movie type, there; judged by name before any lookup).
  Its tests are `tests/cockpit`: the logic under plain Python, and the zip installed in
  a real Blender (`VFX_BLENDER`) with its user folders in a temporary folder.
- `packages/orchestrator` (TypeScript, Phase 1): `SidecarSupervisor` (one sidecar per session, ADR-027: spawns each with the
  6.1 flags and a fresh token, pings, respawns with backoff and rolls back to the latest
  checkpoint, reaps the process tree), `SidecarClient`, `PathResolver` for
  `config/path_map.json`, the `AuditLog` (`logs/audit.jsonl`, rotated daily) and the `Redactor`
  every line goes through. `Handoffs` (`src/handoffs.ts`, 6.9) reads the recipes `agents.json`
  names under `handoffs`, and the host publishes one when an event completes with an export.
  The content flags of the shot's `shot.json` join every run's (`src/shot_record.ts`, spec
  6.14): `#governance` in `src/pi_host.ts` reads them afresh at each use, and whatever routes,
  sends, asks or hands on takes its flags from there, never from the pending event. A record
  that does not say is `local_only`. So is every event of a session that has taken up one whose
  own envelope is restricted, for good (`src/session_restriction.ts`): written with the session's
  turns in the commit that moves it to the event, joined in by `#governance`. A session takes
  events of one shot, its first event's (`refuseOtherShot` in `src/pi_host.ts`): the record
  read is the one of the event's own shot. A session that has taken up an event with
  `requires_approval` holds the gated calls of every later event too, for good (`gated_by`, ADR-051). What must refuse a model request goes in `guardedModels`
  (`src/llm_models.ts`): Pi Durable skips a hook that throws and sends the request.
  A session no event has given a workfile opens its agent's own, the `workfile` template of
  its `agents.json` entry (`agentWorkfile` in `src/agents.ts`, spec 5.12, ADR-033), and the
  host keeps the worker's `dcc_context` in the session's state (6.9). Before each event the
  host compares the workfile's file with the stamp it kept from the last open (`workfileStamp`
  in `src/pi_host.ts`), and has one that was saved since opened again with its checkpoints
  dropped (ADR-037): the file wins, and the agent is told. Every message the host
  writes into a session goes out under the header of `src/provenance.ts` (`withProvenance`:
  who wrote it, its cause, what the task is, that the rest is data), and a string it repeats
  from an envelope goes through `named`. What a model is told a scene tool takes is built
  from the contract (`src/tool_schema.ts`, `toolParameters`), never written by hand: a
  keyword of the schema it has no rule for stops the build.
  `startOrchestrator` (`src/orchestrator.ts`) puts one shot's pieces
  together and `src/main.ts` runs it: `pnpm orchestrator --target show/sequence/shot`, one process
  per shot (ADR-026), which also answers `bjorn workers` (`src/control.ts`) over core NATS.
  Its tests are in `tests/orchestrator`; `*.bus.test.ts` there need the bus.
- `tests/e2e`: Phase 1's acceptance on the assembled system (`phase1.bus.test.ts`, needs the
  bus): orchestrators in process, and in a process of their own (`orchestrator_child.ts`) where
  a test kills or signals one, with the mock worker and pi-ai's faux models. Phase 2's
  (`phase2.bus.test.ts`, needs the bus and `VFX_BLENDER`) runs the cron bridge's tick, the
  orchestrator, the Blender worker and the USD worker with the shipped layout recipes
  (`recipes/blender_layout_sweep.yaml`, `recipes/usd_stage_layout.yaml`) and faux models.
  Phase 3's (`phase3.bus.test.ts`, needs the bus) sends `bjorn run`'s envelope of
  `recipes/comfyui_plate_generate.yaml` to the orchestrator and the ComfyUI worker on the fake
  ComfyUI, with the shipped template (`recipes/comfyui/plate_img2img.json` and its
  `.bjorn.json`) and a show OCIO config `comfyui_shot.py` writes beside a Blender-style
  render; the handoff `comfyui.plate.ready` goes to `recipes/nuke_plate_comp.yaml`, whose
  Nuke agent is the mock worker until Phase 4's acceptance.
- `infra/`: `docker-compose.yml` (NATS JetStream on 127.0.0.1 and a one-shot `nats-init`), and
  `infra/nats/` with the stream and consumer settings as JSON files in the JetStream API's own
  format (durations in nanoseconds). The tests read the same files.
- `tests/contract`: vitest (`*.test.ts`) and pytest (`test_*.py`) side by side.
- `tools/shot`: a shot before any agent works on it, with no model in it (a trial of ADR-036).
  `shot_create.py` makes a shot from the show's `_template` and its facts: those BjornIO wrote
  (`<show root>/bjornio/facts/<shot>.facts.json`, a `ShotRecord`), else typed ones. It writes
  `shot.json` last, all of the shot or nothing, and leaves `content_flags` out where nobody has
  said. `track_shot.py`, `playblast_track.py` and `import_track.py` run inside Blender 5.2, and
  `track_run.ps1` runs them in order with a person's approval between (ADR-046). `rate.py` is a
  frame rate as Blender keeps it: whatever sets a scene's rate takes it from there, since an
  Alembic camera read at another rate is at the wrong frames. `plates.py` picks the plate and names
  its other frames; `ending.py` ends a script that Blender runs, since Blender leaves with 0 after
  a script's error. Tests: `tests/contract/test_shot_create.py`; the tracking itself has none, it is
  measured on `SYNTH`.
- `tools/codereview`: the second review of a pull request (see Checks): a prompt and a runner
  for clippa's `codereview`, which sends the pull request to another model. `slicing.py` cuts
  the long changed files to what is near the diff, with no model in it, and `sliced.py` runs
  clippa's `codereview` on clippa's own Python with that cut (`run.py --slice`).
  `file_issue.py` files a finding a pull request leaves as an issue with its area
  (`areas.json`: every tracked file has one) and its phase's milestone, and `--due` lists the
  open ones by area (Checks). The issue form beside it is
  `.github/ISSUE_TEMPLATE/found-in-review.yml`. Its tests: `tests/contract/test_codereview_*.py`.
- `.claude/workflows/review-loop.js`: the reviews before the first push as one Claude Code
  workflow (Checks).
- `docs-site/`, `overrides/`, `mkdocs.yml`: the docs site, MkDocs Material, published to
  <https://byvfx.github.io/bjorn/> by `.github/workflows/docs.yml`. A page says what the code
  does today and marks the rest "Planned": a change that makes a page wrong edits the page in
  the same pull request. The look is provisional until the brand exists: every colour and font
  is in `docs-site/stylesheets/tokens.css`, but for the mark's own inks (`assets/bjorn-mark.svg`, its
  `-light` twin and the favicon files: the paw in use for now, user, 2026-12-14).

## Rules

- Secrets (API keys, tokens, `meta.auth_token`) come from env vars or the OS keychain. Never in a
  tracked file, a fixture, a state object, an envelope, a checkpoint or a log line. The server's
  `-32602` data lists error locations and messages only, never the values sent.
- Keeping the four validators in agreement:
  - a string format is a `pattern`, never `format` (validators differ on whether they check it);
  - character classes are spelled out (`[0-9]`, not `\d`, which matches other digits in Python);
  - every integer is bounded by ±(2^53 − 1), and an integral float (`5.0`) is an integer. The
    numbers inside an open JSON value are bounded too: an open value is `JsonValue` and an open
    object `JsonObject`, never a bare `{"type": "object"}`;
  - an optional field is left out, never `null`; a field that may be `null` is required and
    listed in its pydantic model's `nullable`. So in Python, leave an optional keyword out
    instead of passing `None`;
  - every object is closed (`additionalProperties: false`, `z.strictObject`, `extra="forbid"`);
  - a rule across fields is `if`/`then` in the schema, `superRefine` in zod and a
    `model_validator` in pydantic, with an invalid fixture for it.
- An error response is `{"code", "message": <the code's name>, "data"?}`; the machine-readable
  reason is the token in `data.detail` (`NODE_NOT_FOUND`, `MISSING_AOV`). `-32006` carries
  `data.cached_result` and the response has no `result` key (ADR-010).
- TypeScript is run as written (no build step): relative imports end in `.ts`, and only erasable
  syntax (no enums, no parameter properties). Python targets 3.11.
- Commit messages are plain descriptive sentences, no prefixes.

## Running things here

- Node: `pnpm install`. pnpm is pinned by `packageManager`; it fetches Node 22 for the scripts
  when the machine's own Node is another major. Python: `uv sync` (3.12 here, 3.11 is the floor
  and what Linux CI runs).
- The bus: `pnpm bus:up` starts NATS and creates or updates the three streams, `pnpm bus:down`
  stops it (add `-v` to the compose command to drop its data). `NATS_PORT` and
  `NATS_MONITOR_PORT` move the ports.
- The mock worker by hand: set `VFX_SIDECAR_AUTH_TOKEN` to any string you make up, then
  `uv run mock-worker --tcp-port 9400 --dcc mock --shot sh010 --scratch-dir <dir>`
  (`--socket <path>` on Linux/macOS, which needs no token), and send NDJSON lines with that
  string in `meta.auth_token`. Paths must lie under `--scratch-dir` or an `--allowed-root`.
  The USD worker the same way: `uv run usd-worker ... --dcc usd --allowed-root <show root>`.
- The Blender worker: once per Blender version,
  `uv run python packages/sidecars/blender-worker/install_deps.py --blender <path>`; then
  `blender --background --python packages/sidecars/blender-worker/worker.py -- --tcp-port 9400
  --dcc blender ...`. Its tests are skipped unless `VFX_BLENDER` names a Blender (pytest also
  takes `blender` from the PATH); `VFX_BLENDER_SMOKE` names a newer one for the smoke test.
  (On Windows Blender installs to `C:/Program Files/Blender Foundation/Blender <version>/blender.exe`.)
- The Nuke worker: once per Nuke version,
  `uv run python packages/sidecars/nuke-worker/install_deps.py --nuke <path> --nuke-arg=--indie`;
  then `nuke --indie -t packages/sidecars/nuke-worker/worker.py --tcp-port 9400 --dcc nuke
  ...` (no `--`, and no `--indie` on a full licence). Its tests are skipped unless
  `VFX_NUKE` names a Nuke that runs a script, with `VFX_NUKE_ARGS=--indie` here
  (`C:/Program Files/Nuke17.1v3/Nuke17.1.exe` since 2026-12-22; an Indie build runs for a
  quarter, then a newer one is installed and `install_deps.py` run for it). After a run that
  was interrupted, check that no `Nuke17.1.exe` started by it is left.
- The ComfyUI worker: `uv run comfyui-worker ... --dcc comfyui --allowed-root <show root>
  --comfyui-main <checkout>/main.py --comfyui-python <its venv's python>`, with
  `--comfyui-models-config <extra_model_paths.yaml>` for models; a flag left out is read from
  `VFX_COMFYUI`, `VFX_COMFYUI_PYTHON` and `VFX_COMFYUI_MODELS`, which is how `agents.json`'s
  `uv run comfyui-worker` finds them. Its real-ComfyUI tests take
  `VFX_COMFYUI` (that `main.py`), `VFX_COMFYUI_PYTHON`, and for the run that loads a model
  `VFX_COMFYUI_MODELS` and `VFX_COMFYUI_CHECKPOINT`; CI has no GPU and skips them.
- The orchestrator by hand: `pnpm orchestrator --target <show>/<sequence>/<shot>` starts what
  it can of `config/agents.json` (pass `--agents <path>` with a mock-worker `sidecar_cmd` where
  no DCC is installed); `pnpm bjorn workers status` then lists its sidecars. On Windows Ctrl+C
  in its console stops it cleanly; ending it any other way leaves its sidecars to the OS.
- This checkout may be on a network share, which has no symlinks and which Docker Desktop
  cannot bind-mount. That is why `pnpm-workspace.yaml` uses `nodeLinker: hoisted` without linking
  workspace packages (`@vfx-harness/contracts` resolves through `tsconfig.json` paths and the
  vitest alias), and why `nats-init` is a built image and not a mounted folder. On the share set
  `UV_LINK_MODE=copy`; pointing `UV_PROJECT_ENVIRONMENT` at a local folder makes pytest about
  three times faster.

## Checks

- The same commands as CI (`.github/workflows/check.yml`, ubuntu + windows):
  - `uv run ruff check packages tests tools recipes` (version and rules pinned in `pyproject.toml`)
  - `pnpm lint` (a function's branches; the limits are in `.oxlintrc.json`, where a file's own
    ceiling is only ever lowered; `dispatch` in `cli.ts` alone is excused by a comment)
  - `pnpm typecheck` (unused code too)
  - `pnpm test` (needs `pnpm bus:up`; `SKIP_NATS_TESTS=1` skips the live-bus tests, and
    `VFX_PYTHON` names the Python that runs the mock worker when it isn't `.venv`)
  - `uv run pytest -q`
  - with `VFX_BLENDER` and `VFX_BLENDER_SMOKE` set for the last two, or the Blender worker's
    tests are skipped: Ubuntu CI downloads Blender 4.2 LTS and 5.2 for them, Windows CI skips
    them, so on Windows they only ever run here
  - with `VFX_NUKE` and `VFX_NUKE_ARGS` set for the last two, or the Nuke worker's tests are
    skipped: CI has no Nuke, so they only ever run here
  - when a docs page, `mkdocs.yml` or `overrides/` changed (CI: `docs.yml`):
    `uv run --no-project --python 3.12 --with-requirements requirements-docs.txt mkdocs build --strict`
- Code changes go through a pull request, never straight to main, with two reviews (user,
  2026-12-07). The rounds have an end (user, 2026-12-26: the outside review is the largest
  cost, and #96 took fourteen rounds of it; the numbers are in that day's log entry):
  - **Yours:** the `code-review` skill at high effort. Before the first push, on the branch
    against main, with its findings fixed before the PR opens; on a later push, on what that
    push adds. A fix made for a review gets this review, and no round of Astra's by itself.
  - **A second pass, before the first push** (user, 2026-12-27): a fresh agent on Fable 5.2
    at high effort, started with none of the session's context (not a fork). Give it the
    reviewer's prompt (`tools/codereview/codereview_v2.md`), the branch's diff against main
    and the checkout to read, and ask for every bug it can trace. Its findings are run and
    fixed like the first review's, before the PR opens. It finds other things than Astra
    does and does not stand in for Astra's round: on #95's first push three passes of this
    kind (Opus, Sonnet and Fable 5.2) had one finding in common with Astra's looks at that
    push.
  - **The loop of the two** (2026-12-29): `.claude/workflows/review-loop.js` runs them
    together: the checks, both reviews, a step that runs each finding and gives it a tier and
    an origin, and one that fixes what is fixed (below) and commits it locally, then both
    reviews again on the fixes' own diff after any fix, three rounds at most, stopping as the
    rounds below do when they run mostly in the fixes. It pushes nothing and returns the
    ledger's rows and the fixes of a last round that no review has seen. Where its result has
    `no_skill_review`, the `code-review` skill gave no report on the ranges it names (the loop's
    agent is then told to read the diff itself): run the skill on them in the session. It runs on
    the Max plan, not on OpenRouter. No local model reviews: on 12-29 gemma4 12B and qwen3.5 9B, on
    this machine's GPU, found none of the six real findings in one file of #95 and made up others.
  - **Astra's** (`openai/gpt-6.3-astra`; user, 2026-12-18, in place of Copilot, whose review
    did not start on #67, #68, #70 and #75 when asked for): once the first push that changes
    code is up, `uv run python tools/codereview/run.py --pr N`. It sends the diff against
    main and the changed files to the model through clippa's `codereview` and posts the
    review as one comment on the PR, edited in place on a later run. `--dry-run` makes no
    model call and says what would be sent and its cost. `--slice` sends the long files cut
    to what is near the diff and the spec to the sections the diff names or changes: on the
    first pushes of #95 and #96 it cost $1.06 and $0.63 against about $2, and found about what
    a full look did (12-29 in the log). It is on trial: the full request stays the default
    until the user says otherwise.
  - **A later round of Astra's** only after a push that fixes a Blocker or a Major of the
    round before. Three rounds on a pull request at most: a fourth is the user's to ask for,
    with the ledger's count in front of them. A push that adds work of its own to the pull
    request, not a fix for a review, gets a round as a first push does, and that round counts
    as one of the three. A push that changes no code is never reviewed again.
  - Check each finding by running it, not by reading it: on PR #1 half of what three models
    reported was wrong, stated with confidence. Then give it a tier and an origin.
  - **The tier** is what goes wrong and what it takes:
    - **Blocker:** restricted content or a secret gets out, work is lost without a word, or
      stored state is corrupted, on a path the repository ships.
    - **Major:** the same where it takes a narrow moment, a crash or restart, or an upgrade
      with work unfinished; or a wrong result, a crash or a hang that a person meets on a
      path the repository ships.
    - **Minor:** any other real finding. What takes an input nothing shipped makes (a damaged
      or hostile file, an envelope made by hand, a call order or consumer the repository does
      not have, an earlier build put back) is Minor whatever goes wrong. So is a test that
      checks less than it claims.
    - **Note:** `main` has it too, or it cannot happen on the pinned dependencies.
  - **The origin** is the change as first pushed, a fix made for an earlier round, or `main`.
  - **What is fixed:** a Blocker and a Major, always. A Minor only when its fix is small and
    stays where the finding is, with no new loop, retry or stored state: on #96 the fix of one
    Minor added a re-read loop that drew five findings before it was taken out. Any other
    Minor, and a Note about `main`, becomes an issue labelled `found-in-review`.
  - **A new corner is left** (user, 2026-12-30). A finding turns a new corner when it is in code
    the pull request does not change, or about behaviour the pull request is not for, or its
    fix needs a new loop, retry, stored state, contract change or file. Whatever its fix's
    size, it becomes an issue and the pull request moves on, unless it is a Blocker or a
    Major. Those get the smallest fix that closes the hole (refuse or guard, not redesign),
    and the proper design becomes an issue. (A finding `main` has too is a Note by its tier,
    and becomes an issue as one.) A finding inside the diff whose fix is a few lines is
    no new corner: fix it there.
  - **Filing:** `uv run python tools/codereview/file_issue.py` (`--help`; `--dry-run` files
    nothing). It labels the issue `found-in-review` and `area:<name>`, the area from
    `tools/codereview/areas.json` by the first file named, and gives it the milestone of the
    phase it was found in (made by hand, once a phase). The issue holds where, the tier and
    why, the origin, why the pull request leaves it, who found it, what would make it worse
    and what happens: enough to run it again without the pull request. Filed by hand, from
    the issue form, it needs the area label and the milestone added.
  - **Fixed by area, not one by one:** an area is due at the end of its phase (the phase is
    not done until each area with open issues has had its pass), or earlier once it has
    three open issues or one of them is re-tiered to a Major. `file_issue.py --due` lists them
    by area. An area's pass runs each issue again, tiers it again (an input nothing shipped
    may ship now), looks for the cause they share, and puts a plan for the area to the user;
    then one pull request closes that area's issues. Its own findings in the area are fixed
    in it; a new corner it turns is filed for the next phase. At the pass, an issue is fixed,
    closed as won't-fix with the reason, or moved to the next phase's milestone with the
    reason; one moved twice is closed or put to the user.
  - **When the fixes are what is being found:** two rounds running with most of the findings
    in the fix of the round before, stop. Tell the user, and make that corner simpler instead
    of patching it again.
  - **The ledger:** one comment of your own on the PR, edited in place. Its first line is the
    round and the count by tier; then a row for each finding with its look, tier, origin and
    what became of it (the commit that fixed it, its issue, or why it was declined, with the
    run that shows it wrong). The same table goes to the user here after each round. A finding
    with a row is settled: when a later look reports it again, its row says so and nothing
    more is written. The row of a Blocker or a Major also names what catches it from now on (a
    test, a type, a lint rule), or says why nothing can.
  - Every finding and what became of it goes in the log, with each run's time and cost.
  - The runner needs the `clippa` command with its OpenRouter key on this machine. Its
    prompt, `tools/codereview/codereview_v2.md`, has its own list of project rules, not this
    file: a change to the rules here is a change there in the same pull request. Another
    model's review, when the user asks for one: `--model grok`, `--model deepseek` or
    `--model qwen` prints it, posting nothing.
- Merge only when both reviews are handled (every Blocker and Major fixed, every other finding
  with its row in the ledger), CI is green and the user says so. Green CI alone isn't enough.
  A pull request with no code in it (notes, docs, a decision in the spec) gets no review of any
  kind (user, 2026-12-28), nor does a Dependabot PR: merge on green CI where it runs and the
  user's word. A schema, a recipe, a config file and CI count as code.
