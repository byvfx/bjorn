# Bjorn handoff (current state, 2026-12-07)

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
- **Phase 1 has not started.** Start it on the user's word, on a new branch off main; its
  kickoff prompt is spec section 12.2.

## Waiting on the user

- **ADR-019 is still marked proposed.** The user merged Phase 0 but has not said the ADR is
  accepted; its row in section 10 changes only on their word. The spec's prose leaves wire details open that schemas
  can't. Section 6.7 lists every choice made; the contracts and tests already follow it. The ones
  most worth a look: a failed `scene.validate` answers `-32002` (never `passed: false`); a
  cancelled call answers `-32001` detail `CANCELLED` (OQ-008); which calls take the lock and
  which are cached for `-32006`; the lock is checked before the cache, so a replay sent while
  a locking call runs answers `-32005`; the idempotency cache follows the scene (a rollback
  restores the checkpoint's keys, `scene.open` forgets them) and is lost with the process.
- Open questions added to spec section 11: OQ-005 (64-bit ComfyUI seeds against the 2^53 − 1
  integer cap), OQ-006 (TCP `auth_token`: no env var name or error code in the spec), OQ-007 (the
  `nats` npm package is deprecated upstream), OQ-008 (a code for cancellation), OQ-009 (mock
  checkpoints are in memory; Phase 1 needs them on disk).
- Three Dependabot PRs are open with green CI and need the user's word: #2 (NATS 2.12 to
  2.15), #3 (`setup-uv` 10.4.0 to 10.4.2), #4 (TypeScript 5.9.3 to 7.0.2, a major version: CI
  passes, but it changes the compiler under `pnpm typecheck`).
- Where the checkout lives. It is on a network share (`G:`), which costs symlinks, Docker bind
  mounts and speed (see Gotchas). A local drive would remove all three.

## What is built

- `packages/contracts`: three JSON Schemas with zod and pydantic mirrors, a `MODEL_REGISTRY` on
  each side, and `effectiveRoutingPolicy` / `effective_routing_policy` (any content flag means
  `local_only`).
- `packages/sidecars/common-py`: the server (lock, idempotency cache, timeout, ping, cancel,
  progress, the standard CLI flags; Unix socket 0600 or loopback TCP).
- `packages/sidecars/mock-worker`: all nine ops on an in-memory scene, checkpoints (last 10),
  rollback, faults `validation_failed`, `cook_timeout`, `vram_oom`.
- `infra/`: NATS 2.12 with `VFX_EVENTS`, `VFX_APPROVALS`, `VFX_DLQ`.
- Tests: 300 in vitest, 357 in pytest (one skips on Windows: the Unix-socket test). CI runs both
  on ubuntu (Python 3.11, with the live bus) and windows (Python 3.12, live-bus tests skipped).

## Not built yet, on purpose

- The TCP `auth_token` is accepted in `meta` but not checked (Phase 1 security layer, OQ-006).
- The path jail, write-once `/publish/`, `path_map.json` and the audit log (all Phase 1).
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
- pytest takes ~105 s with `.venv` on the share and ~36 s with `UV_PROJECT_ENVIRONMENT` on a
  local disk.
