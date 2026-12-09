# The harness CLI

Reference for the `harness` command as it exists in `packages/cli`: how it is run, its
subcommands and flags, the environment variables it reads, what each command publishes or
reads, and how it exits.

## How it is run

There is no installed binary. The command is a pnpm script that runs the TypeScript source with
Node:

```sh
pnpm harness <command> [arguments]
pnpm harness --help
```

pnpm runs the script in the repository root, but a relative path on the command line means the
folder the command was typed in: the CLI resolves paths against pnpm's `INIT_CWD`.

| Command | What it does | Needs the bus |
| :--- | :--- | :--- |
| `harness run` | Publishes one run of a recipe | Yes |
| `harness schedule list` | Prints the schedules and their next fire | No |
| `harness schedule add` | Adds a recipe to `schedules.json` | No |
| `harness schedule run-now` | Publishes a schedule's envelopes for the current minute | Yes |
| `harness sessions list` and `inspect` | Reads session state from disk | No |
| `harness approve` and `harness reject` | Lists open approval requests, or decides one | Yes |

!!! note "Planned"
    The design also names `harness workers status | ping | restart <dcc>`. It is not in the CLI
    on this checkout: it arrives with the orchestrator's entry point, which answers it.

## Options and environment

These apply to every command that uses the file or service in question.

| Flag | Environment variable | Default | Meaning |
| :--- | :--- | :--- | :--- |
| `--agents <path>` | `HARNESS_AGENTS` | `packages/orchestrator/config/agents.json` | The agents file, used to find the DCC of a recipe's `target_agent` |
| `--schedules <path>` | `HARNESS_SCHEDULES` | `packages/cron-bridge/schedules.json` | The schedules file |
| `--sessions <dir>` | `HARNESS_SESSIONS` | `data/sessions` | The folder of the orchestrator's session stores |
| | `NATS_URL` | `nats://127.0.0.1:<NATS_PORT>` | Where the bus is |
| | `NATS_PORT` | `4222` | The port, when `NATS_URL` is not set |
| | `HARNESS_USER` | the login name | Who is acting: it becomes `cli:<user>` |
| `--help`, `-h` | | | Prints the usage and exits 0 |

A flag wins over its environment variable.

## Exit codes

| Code | When |
| :--- | :--- |
| `0` | The command did what was asked. |
| `2` | An error a person can act on, printed as one line starting `harness:`. That covers a usage error (followed by the usage text), a recipe, schedules or agents file that does not load, an approval or session that cannot be found, a bus that cannot be reached, and a bus that refuses the request. |

Any other failure is a bug: it is thrown, not caught. A NATS URL that carries a password is
printed with the credentials replaced by `***`.

## harness run

```sh
pnpm harness run --recipe <path> [--param name=value ...] [--session <id>]
```

Loads the [recipe](recipes.md), resolves its parameters and publishes one
`EventEnvelope` to `VFX_EVENTS` on the recipe's `topic`.

| Flag | Meaning |
| :--- | :--- |
| `--recipe <path>` | The recipe file. Required. |
| `--param name=value` | One parameter, repeatable. The value may itself contain `=`. A name given twice is refused. |
| `--session <id>` | The session to run in. Default: `pi_sess_<dcc>_<show>_<sequence>_<shot>`. Only letters, digits, `_`, `.` and `-` are allowed. |

The recipe must declare `show`, `sequence` and `shot`, and the run must give them. The envelope
has `routing.source_agent` `harness_cli`, `governance.initiator` `cli:<user>`, the recipe's own
governance block, and an idempotency key of `<shot>:<recipe>:<dcc>:<run id>:run`. The run id is
random, so running a recipe again runs it again. The key is also the `Nats-Msg-Id`, so a
retried publish of the same envelope is dropped by the bus.

It prints `published <event_id> on <topic>`, then the trace id, session and key. When the
recipe has `requires_approval: true` it adds the `harness approve <trace_id>` command to use
later. It does not wait for the run, and it does not need a running orchestrator to publish.

## harness schedule

```sh
pnpm harness schedule list
pnpm harness schedule add <recipe> --cron "<expr>" --target show/sequence/shot [--target ...] \
  [--timezone <IANA>] [--overlap skip|queue] [--param name=value ...] [--id <id>]
pnpm harness schedule run-now <schedule_id>
```

**`list`** loads the schedules file as the cron bridge does and prints one line per schedule:
its id, the cron expression and timezone, the overlap policy, the topic (or `recipe <path>`),
the targets, and `next <time>` in UTC, or `next none within 8 days`.

**`add`** writes a new entry that runs a recipe.

| Flag | Default | Meaning |
| :--- | :--- | :--- |
| `<recipe>` | | Path to the recipe. Stored relative to the schedules file, with forward slashes. |
| `--cron "<expr>"` | | Five-field cron expression. Required. |
| `--target show/sequence/shot` | | A shot to run for, repeatable. At least one. |
| `--timezone <IANA>` | `UTC` | The timezone the expression is read in. |
| `--overlap <policy>` | `skip` | The overlap policy: `skip` or `queue`. |
| `--param name=value` | | A recipe parameter other than `show`, `sequence` and `shot`, which come from each target. |
| `--id <id>` | the recipe's `name` | The schedule id. |

The entry copies the recipe's topic, agent, `auth_scope` and `requires_approval`. Its session
template is `pi_sess_<dcc>_{{show}}_{{sequence}}_{{shot}}` and its idempotency template is
`{{shot}}:{{show}}_{{sequence}}:{{schedule_id}}:{{fire_iso_minute}}`. The whole file, new entry
included, must load before anything is written. The file is then replaced in one rename, with
the entry inserted into the existing text so the other entries keep their layout. A running
cron bridge reads the file at start: restart it to pick up the new schedule.

**`run-now`** builds the schedule's envelopes for the current minute, one per target, exactly
as the bridge would, and publishes them to `VFX_EVENTS`. Each line says `published` or
`already on the bus`, with the idempotency key and trace id. Because the keys are the bridge's
own, a schedule keyed by hour or day that has already run in that bucket is dropped by the
session as a duplicate. For such a schedule the command prints a reminder of that. To run a
recipe again regardless, use `harness run --recipe`.

## harness sessions

```sh
pnpm harness sessions list
pnpm harness sessions inspect <session_id>
```

Reads the orchestrator's session stores (`<session_id>.sqlite` files in the sessions folder)
read-only. Nothing is written, so a running orchestrator is not disturbed, and none needs to be
running.

- `list` prints one line per session: id, DCC, `show/sequence/shot`, `idle` or the number of
  tasks in flight (and how many await approval), and the lease owner or `lease expired`. A
  store with no state yet prints `(not started)`. An empty folder prints `no sessions in <dir>`.
- `inspect` prints the session's `pipeline_target`, lease, sidecar status and endpoint, the
  latest verified checkpoint, each task in flight, and how many processed keys it holds.

On a checkout where no orchestrator has run, the default folder does not exist and `list`
reports no sessions.

## harness approve and harness reject

```sh
pnpm harness approve [<trace_id>] [--approval <id>] [--reason "..."]
pnpm harness reject <trace_id> --reason "..." [--approval <id>]
```

Both read every message on `VFX_APPROVALS` through an ordered consumer that is gone when the
command ends, and work out which requests are open: not decided yet and not past `expires_at`.

- `harness approve` with no trace id lists the open requests, one per line: approval id, trace
  id, the asking agent and shot, the action summary, the expiry and any content flags.
- With a trace id, the command answers that trace's one open request by publishing
  `workflow.approved` or `workflow.rejected` to `VFX_APPROVALS`, with `decision_by`
  `cli:<user>` and the reason.
- A trace with several open requests needs `--approval <id>` to name one. `--approval` without
  a trace id is refused.
- A rejection needs a non-empty `--reason`. For an approval the reason is optional.

The decision's `Nats-Msg-Id` is `<approval_id>:<decision>`, so approving the same request twice
is a duplicate on the bus. The command publishes the decision and exits: resuming or dropping
the held call is the orchestrator's job. [Approvals](approvals.md) describes the gate.
