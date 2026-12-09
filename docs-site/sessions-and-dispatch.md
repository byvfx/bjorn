# Sessions and dispatch

How an event becomes one turn of an agent: the Pi Durable host and its sessions, the
dispatcher's algorithm, the state each session keeps, the lease, crash recovery, context
compaction and the supervisor that owns the sidecar processes. The code is
[`dispatcher.ts`](https://github.com/byvfx/bjorn/blob/main/packages/orchestrator/src/dispatcher.ts),
[`pi_host.ts`](https://github.com/byvfx/bjorn/blob/main/packages/orchestrator/src/pi_host.ts),
[`compaction.ts`](https://github.com/byvfx/bjorn/blob/main/packages/orchestrator/src/compaction.ts)
and
[`supervisor.ts`](https://github.com/byvfx/bjorn/blob/main/packages/orchestrator/src/supervisor.ts).

!!! note "In progress"
    Everything on this page is built and tested as a library against the
    [mock worker](mock-worker.md). The long-running process that wires the bus consumer, the
    dispatcher, the host and the supervisor together is not built yet.

## The Pi Durable host

The host runs agent sessions on Pi Durable (the `@earendil-works/pi-durable` package), a
library that commits an agent's conversation and typed documents atomically, so a crashed turn
can be resumed. `PiHost` keeps one session per `durability.session_id`, each in its own
file, `<session_id>.sqlite`, in the host's data directory. A session id may hold only letters,
digits, `_`, `.` and `-`, because it names that file.

The agent for an event is `routing.target_agent`, looked up in `agents.json`. Without one, the
host reads the DCC from an id of the form `pi_sess_<dcc>_...`. An event whose agent drives a
different DCC than the session's is refused. The convention `harness run` and
`harness schedule add` use is `pi_sess_<dcc>_<show>_<sequence>_<shot>`: one session per DCC per
shot.

Each session's agent has four tools, one per scene method except `scene.open`:
`scene_inspect`, `scene_validate`, `scene_mutate` and `scene_checkpoint`. Each tool call becomes one
[sidecar call](sidecar-protocol.md) whose idempotency key is `<event key>:<task id>`. A
crashed turn that replays a call therefore gets the sidecar's cached result instead of
applying it twice.

## The dispatcher algorithm

`Dispatcher.handle` answers every bus message itself. In order:

1. **Parse.** A message that is not a valid envelope is dead-lettered as `invalid_envelope`.
2. **Hop ceiling.** `hop_count > max_hops` is dead-lettered as `max_hops_exceeded`.
3. **One message per session.** If the session already has a message in progress, this one is
   handed back with a delay of `backoff_ms`. Other sessions are never held up.
4. **Prepare.** An `event_received` audit line is written, then the host opens the session and
   takes its lease.
5. **Duplicate check.** If the event's key is in `processed_keys`, the message is acknowledged
   and nothing runs.
6. **Overlap policy.** For a `schedule.` topic while the session has work in flight, the
   dispatcher's `overlapPolicy` option decides (`overlapPolicyFor` in the cron bridge reads the
   schedule's `overlap_policy`; without the option it is `skip`): `skip` records the key as
   skipped and acknowledges, `queue` hands the message back for 15 seconds. A call waiting for
   approval does not count as work in flight.
7. **The turn.** The host runs the agent's turn and commits the state with the key recorded.
   The message is acknowledged.
8. **Failure.** A failure in steps 4 to 7 is handed back with a delay of
   `backoff_ms × attempt`. When the attempt reaches `max_attempts`, the message is
   dead-lettered as `max_attempts_exceeded` and the key is recorded as failed.

The attempt number is `durability.attempt` plus the bus's delivery count minus one. Dead
letters are described in [Event bus](event-bus.md#dead-letters).

!!! note "Open question"
    Handing a message back because the session is busy, queued or leased elsewhere still
    counts as a delivery on the bus. With `max_deliver: 3`, a message handed back twice during
    a long cook gets one real try, and one handed back three times is dropped by the bus with
    no dead letter. HANDOFF.md records this as undecided.

## What a session's state holds

`PiDccAppState` is one JSON object per session, committed with each turn. It separates durable
pipeline facts from the conversation.

| Field | Holds |
| :--- | :--- |
| `session_id`, `dcc` | Which session this is and the one DCC it drives. |
| `lease` | The owning host process, its heartbeat and time to live. |
| `pipeline_target` | Show, sequence, shot, department, workfile and frame range. Updated from each event's `pipeline`. |
| `sidecar` | Endpoint, PID, status (`warm`, `busy`, `crashed`, `stopped`) and last ping time. |
| `checkpoints` | The rollback stack as the sidecar reports it, newest last, capped at 10. |
| `in_flight` | Long work under way: a cook, an export, a generation, or a call `awaiting_approval`. |
| `processed_keys` | The replay ledger: each key's status (`completed`, `failed`, `skipped`) and time, capped at 200, oldest out first. |
| `dcc_context` | A per-DCC block. It starts empty; the real workers fill it in from Phase 2. |

The full shape is in [Contracts](contracts.md). `harness sessions inspect` reads the store
read-only and prints a summary of it, without disturbing a running host; see
[The harness CLI](harness-cli.md).

## The lease

A session's store has no cross-process lock, so the state carries a lease: `owner_id`
(`hostname:pid`), `acquired_at`, `heartbeat_at` and `ttl_sec` (120 by default). The host
refreshes the heartbeat of every open session every third of the time to live, between events
too.

- A lease is expired when `heartbeat_at + ttl_sec` has passed.
- A live lease held by another owner makes the host let go of the session and hand the message
  back with `backoff_ms`. That is not counted as a failure.
- An expired lease is taken over, and if the previous owner left work in flight, a recovery is
  owed (below).
- Before opening a store to write, the host reads the lease through a read-only view, so a
  session another process owns is not touched.

Two hosts racing for the same expired lease can still both take it. The window is narrow and
only matters when two orchestrator processes share a sessions directory.

## Crash recovery

| Failure | What happens |
| :--- | :--- |
| The cron bridge restarts | It publishes the last five minutes of fires again. The bus drops the duplicates, and `processed_keys` drops any that arrive after the bus's window. |
| The host dies mid-turn | The unacknowledged message is redelivered. The next host waits for the lease to expire, takes it, and settles any event the old process left pending before the new one. Replayed tool calls answer from the sidecar's cache. |
| The host dies with work in flight | The new owner pings the sidecar. If it is still `busy`, the work is left to finish. Otherwise the scene is rolled back to the latest verified checkpoint (when there is one), `in_flight` is cleared (calls awaiting approval stay), and a `checkpoint_rollback` line with reason `lease_expired` is written. |
| A sidecar hangs or crashes | The supervisor kills and respawns it and restores the latest verified checkpoint. If that undid changes the current event had made, the host tells the model so and asks it to redo them, up to twice. |

An event that changed the scene ends with the host creating a checkpoint of its result, so a
later rollback never undoes a finished event.

## Context compaction

Scene listings fill a context window quickly. The host applies three tiers:

1. **Tool output pruning.** Before each model request, every `scene_inspect` and
   `scene_validate` result with three or more assistant messages after it is replaced by a
   one-line digest, such as `scene.inspect(/World/FX) -> 12 items, dirty=false`.
2. **Cycle summaries.** When Pi Durable compacts the conversation, the summary is the
   session's list of finished event cycles, one JSON record each (event id, action, status,
   checkpoint, artifact). The newest 50 are kept.
3. **Pinned invariants.** A block rendered from `PiDccAppState` goes into every request and is
   never compacted away: the pipeline target, the latest verified checkpoint, the tasks in
   flight, the current event and trace, the `auth_scope`, and three studio guardrails (never
   overwrite a published version, validate before publishing, change the scene only through
   `scene_mutate`).

## The supervisor

`SidecarSupervisor` owns every sidecar process of one shot.

**Start.** It runs the command it is given (an agent's `sidecar_cmd` from `agents.json`) with
the [standard flags](sidecar-protocol.md) appended: a Unix socket on Linux and macOS, loopback TCP
with a fresh random token on Windows, a scratch directory `<scratch root>/<dcc>-<shot>`, and
the jail flags it was given (the [path map](security.md#cross-os-path-mapping) produces them).
Variables that look like secrets are removed from the child's environment. The supervisor
waits up to 60 seconds for the sidecar to log where it listens, connects, and runs a
handshake: `worker.ping`, then, if it was given a workfile, `scene.open` and a rollback to the
latest verified checkpoint when there is one. Only then is the sidecar `warm` and its client
handed out.

**Watch.** An idle sidecar is pinged every 15 seconds with a 5-second timeout. A sidecar with
a call in flight is not pinged while its progress notifications keep arriving. Three missed
pings in a row get it killed.

**Respawn.** A crashed sidecar is respawned after 1, 2, 4, 8 seconds and so on, capped at 30,
and its handshake puts the scene back. Five crashes within ten minutes open the circuit: the
sidecar is halted and the `onHalt` hook is called so a TD can be told. A respawn whose rollback
fails with `-32004` halts at once, since trying again would only fail the same way. Each
respawn and halt is a `sidecar_respawn` audit line.

**Shutdown.** The supervisor cancels the active task, lets calls in flight answer for up to
two seconds, sends SIGTERM to each process tree, and SIGKILL to whatever is left after five
seconds. Unix socket files are removed. On Windows the tree is ended with `taskkill`, because a
virtual environment's `python.exe` is a launcher and killing only its PID would orphan the
worker. `installSignalHandlers` runs the same shutdown on SIGINT or SIGTERM and exits with 130
or 143.

!!! note "Planned"
    `harness workers status`, `ping` and `restart` will reach the supervisor over NATS
    request/reply once the orchestrator's entry point exists. The supervisor's `restart`
    method is already there.
