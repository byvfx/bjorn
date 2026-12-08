# Bjorn handoff (current state, 2026-12-08)

This file is the **current state** between sessions: what is built, what the user decided, what
is waiting on them, open work, gotchas. Keep it short: update the sections in place, don't append
diaries here. The session-by-session diary is `docs/log/<YYYY-MM>.md` (`grep "^## " docs/log/*.md`
lists every entry by date). At the end of a session: fix what changed here, then add a dated entry
at the end of the log.

The VFX AI Agent Harness: one specialist agent per DCC, each driving a persistent sidecar over
JSON-RPC 2.0, coordinating over NATS JetStream. Repo `byvfx/bjorn` (private). The spec,
`docs/ARCHITECTURE_SPEC.md`, is the single source of truth; AGENTS.md has the conventions.

## Where the build is

- **Phase 0 (contracts, mock sidecar, local bus): merged to main by the user on 12-07**
  (PR https://github.com/byvfx/bjorn/pull/1, merge `f13a14b`). Its five items are checked off
  in spec section 9. The reviews it went through and what each found are in the 12-07 log
  entry.
- **Reviews (user, 12-07):** the local `code-review` and DeepSeek on every push, Qwen as well
  on a big PR; AGENTS.md (Checks) has the rule and `tools/codereview/run.py` runs it. Copilot
  is out: this private repo drops a review request silently.
- **Phase 1 is under way (user, 12-07), as seven PRs in this order,** each with both reviews
  and the user's word to merge: (1) decisions + the four new contracts + the `@nats-io` client,
  branch `phase-1/decisions-and-contracts`; (2) the sidecar security layer (path jail,
  write-once publish, TCP token, jail flags); (3) `SidecarSupervisor`, path map and audit log;
  (4) the Pi Durable host, dispatcher, compaction and LLM routing; (5) the cron bridge;
  (6) the `harness` CLI, recipes and approvals; (7) the e2e acceptance tests and the section 9
  check-offs. The kickoff prompt is spec section 12.2.
- **Phase 1 progress (12-08):** PR 1 (#6) and PR 2 (#7) merged. PR 3 (#8, supervisor, path map,
  audit log) is open against main with both reviews done, waiting on the user's word. PR 4
  (#9, Pi Durable host, dispatcher, compaction, LLM routing) is open against PR 3's branch;
  my review's findings are fixed and logged, DeepSeek and Qwen run on it. Next: PR 5, the cron
  bridge (it also brings the JetStream adapter for the dispatcher's `BusMessage` and
  `schedules.json`'s overlap policy).
- **Decided for Phase 1 (user, 12-07):** ADR-020 (the NATS client is `@nats-io/transport-node`
  + `@nats-io/jetstream`; OQ-007 closed), ADR-021 (TCP token in `VFX_SIDECAR_AUTH_TOKEN`,
  missing or wrong answers `-32600` detail `UNAUTHORIZED`; OQ-006 closed), ADR-022 (new
  repeatable sidecar flags `--allowed-root` and `--publish-prefix`).
- **Pi Durable is a real package:** `@earendil-works/pi-durable` (1.8.0, MIT, Node >= 22.19,
  "experimental: the API changes without notice"). Pin it exactly. Its SQLite storage uses
  `node:sqlite`, which this repo's Node 22.23 has. One process per storage file, no
  cross-process locking, which is what the spec's per-session lease is for.

## Waiting on the user

- **ADR-023 is proposed:** spec section 5.9 lists what the four new contracts settle that the
  spec's examples leave open (required keys of `agents.json`, the two optional jail keys of
  `path_map.json`, the audit line's required fields and open `data`, recipe parameter types).
  The 5.7 example's `"error_code": null` became "left out", to keep absent-not-null.
- **ADR-019 is still marked proposed.** The user merged Phase 0 but has not said the ADR is
  accepted; its row in section 10 changes only on their word. The spec's prose leaves wire details open that schemas
  can't. Section 6.7 lists every choice made; the contracts and tests already follow it. The ones
  most worth a look: a failed `scene.validate` answers `-32002` (never `passed: false`); a
  cancelled call answers `-32001` detail `CANCELLED` (OQ-008); which calls take the lock and
  which are cached for `-32006`; the lock is checked before the cache, so a replay sent while
  a locking call runs answers `-32005`; the idempotency cache follows the scene (a rollback
  restores the checkpoint's keys, `scene.open` forgets them); the server keeps it in memory, and
  a sidecar that writes its checkpoints to disk (the mock, OQ-009) keeps their keys across a respawn.
- Open questions in spec section 11: OQ-005 (64-bit ComfyUI seeds against the 2^53 − 1
  integer cap), OQ-008 (a code for cancellation), OQ-009 (mock checkpoints are in memory;
  Phase 1 needs them on disk, PR 3).
- **A spec question from PR 4:** busy, queued and lease_held naks count as JetStream
  deliveries, so with `max_deliver: 3` (5.4) a message naked busy twice during a long cook gets
  one real try, and one naked three times is dropped with no dead letter. 5.2 step 2 says to nak
  a busy session, so the code does; the fix (a larger `max_deliver`, holding busy messages in
  process, or counting failures apart from deliveries) is the user's call.
- **A design question from PR 4:** the session lease lives in the session's own Pi Durable
  store, which has no cross-process lock, so two live hosts racing for one expired lease can
  both take it. PR 4 shrinks the window to milliseconds (lease before recovery); closing it
  needs a lock outside the store (a lock file beside it, or NATS KV). Only matters if two
  orchestrator processes ever share a sessions directory.
- Three Dependabot PRs are open with green CI and need the user's word: #2 (NATS 2.12 to
  2.15), #3 (`setup-uv` 10.4.0 to 10.4.2), #4 (TypeScript 5.9.3 to 7.0.2, a major version: CI
  passes, but it changes the compiler under `pnpm typecheck`).
- Where the checkout lives. It is on a network share (`G:`), which costs symlinks, Docker bind
  mounts and speed (see Gotchas). A local drive would remove all three.
- **ADR-024 is proposed (12-08), notes only:** Bjorn is to orchestrate the user's own tools too.
  Spec section 6.8 has the shape: BIF (`byvfx/bif`, the USD scene assembler; Ivar is its
  renderer and lives inside it) as a sixth worker kind `bif` beside `usd`; Floki (`byvfx/floki`,
  the EXR review player) first as a review surface on the approval subjects, later a worker kind
  `floki` for image checks; each behind a Python adapter on `vfx_sidecar_common` (OQ-010 is the
  alternative). Nothing is built for it before Phase 5 and no contract changed. To decide:
  accept the ADR, and OQ-010 before the first adapter.

## What is built

- `packages/contracts`: seven JSON Schemas (the envelope, app state, RPC protocol, and since
  Phase 1 `agents_config`, `path_map`, `audit_entry`, `recipe`) with zod and pydantic mirrors, a `MODEL_REGISTRY` on
  each side, and `effectiveRoutingPolicy` / `effective_routing_policy` (any content flag means
  `local_only`).
- `packages/sidecars/common-py`: the server (lock, idempotency cache, timeout, ping, cancel,
  progress, the standard CLI flags; Unix socket 0600 or loopback TCP).
- `packages/sidecars/mock-worker`: all nine ops on an in-memory scene, checkpoints (last 10),
  rollback, faults `validation_failed`, `cook_timeout`, `vram_oom`.
- `infra/`: NATS 2.12 with `VFX_EVENTS`, `VFX_APPROVALS`, `VFX_DLQ`.
- `packages/orchestrator` (PRs 3 and 4, not on main yet): the supervisor, client, path map,
  audit log and redactor; then agents, routing, model catalog, state helpers, compaction, the
  dispatcher and `PiHost`. The Pi host tests run the real mock worker with pi-ai's faux
  providers standing in for Ollama and OpenRouter.
- Tests: 372 in vitest, 429 in pytest (one skips on Windows: the Unix-socket test). CI runs both
  on ubuntu (Python 3.11, with the live bus) and windows (Python 3.12, live-bus tests skipped).

## Not built yet, on purpose

- The TCP `auth_token` is accepted in `meta` but not checked (Phase 1 PR 2, ADR-021).
- The path jail, write-once `/publish/` (PR 2); loading `path_map.json` and the audit log
  (PR 3). Their contracts exist.
- JetStream consumers: only `consumer-defaults.json` exists; the dispatcher creates them.

## Gotchas

- Network share: pnpm can't link there, so `nodeLinker: hoisted` and no workspace link;
  `@vfx-harness/contracts` resolves through `tsconfig.json` paths and the vitest alias. A new
  TypeScript package that imports another needs the same two entries.
- Docker Desktop can't bind-mount from the share, so `nats-init` is an image built from
  `infra/nats/`. After editing a stream file, `pnpm bus:up` again (it rebuilds and updates).
- `pnpm bus:up` is two commands because `docker compose up --wait` exits 1 when a one-shot
  service exits, even with code 0.
- A Windows venv's `python.exe` is a launcher: the PID a parent sees is not the worker's PID
  (`worker.ping` reports the real one). The Phase 1 supervisor must reap by process tree.
- pydantic models reject `None` for an optional field: leave the keyword out.
- A `-32602` response carries a pydantic message only for the error types listed in
  `_INPUT_FREE_ERRORS` (`server.py`); every other type is named by its type, because pydantic
  quotes the input in some messages. A validator in `vfx_contracts` must not quote a value in
  its `ValueError`.
- pi-durable: a document type must be a `type` alias (an interface fails `JsonObject`); the
  draft `tx.doc()` returns is dead after its commit (copy out with JSON, not `structuredClone`);
  a faux tool call needs `stopReason: "toolUse"`; opening a store to write recovers its tasks,
  so look at a lease with `readOnly: true` first.
- pytest takes ~105 s with `.venv` on the share and ~36 s with `UV_PROJECT_ENVIRONMENT` on a
  local disk.
