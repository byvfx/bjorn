# The bjorn CLI

Reference for the `bjorn` command as it exists in `packages/cli`: how it is run, its
subcommands and flags, the environment variables it reads, what each command publishes or
reads, and how it exits.

## How it is run

There is no installed binary. The command is a pnpm script that runs the TypeScript source with
Node:

```sh
pnpm bjorn <command> [arguments]
pnpm bjorn --help
```

pnpm runs the script in the repository root, but a relative path on the command line means the
folder the command was typed in: the CLI resolves paths against pnpm's `INIT_CWD`.

| Command | What it does | Needs the bus |
| :--- | :--- | :--- |
| `bjorn run` | Publishes one run of a recipe | Yes |
| `bjorn schedule list` | Prints the schedules and their next fire | No |
| `bjorn schedule add` | Adds a recipe to `schedules.json` | No |
| `bjorn schedule run-now` | Publishes a schedule's envelopes for the current minute | Yes |
| `bjorn sessions list` and `inspect` | Reads session state from disk | No |
| `bjorn approve` and `bjorn reject` | Lists open approval requests, or decides one | Yes |
| `bjorn approval request` and `wait` | Asks for approval for a tool outside any agent session, and waits for the decision | Yes |
| `bjorn workers status`, `ping` and `restart` | Asks the running orchestrators about their sidecars, or restarts one | Yes |
| `bjorn where` | Says which agent's workfile of which shot a file is | No |
| `bjorn recipes` | Lists the recipes of a folder | No |
| `bjorn shot` | Gives a shot's facts and the newest version of each of its files | No |
| `bjorn activity` | Says what happened on a shot and how its runs stand | For the open approvals |

Only `bjorn workers` needs a running orchestrator, started with
`pnpm orchestrator --target show/sequence/shot`: see
[Getting started](getting-started.md#start-the-orchestrator-for-one-shot). The other commands
publish to the bus or read files, whether or not one is running.

## Options and environment

These apply to every command that uses the file or service in question.

| Flag | Environment variable | Default | Meaning |
| :--- | :--- | :--- | :--- |
| `--agents <path>` | `BJORN_AGENTS` | `packages/orchestrator/config/agents.json` | The agents file, used to find the DCC of a recipe's `target_agent` |
| `--schedules <path>` | `BJORN_SCHEDULES` | `packages/cron-bridge/schedules.json` | The schedules file |
| `--sessions <dir>` | `BJORN_SESSIONS` | `data/sessions` | The folder of the orchestrator's session stores |
| `--path-map <path>` | `BJORN_PATH_MAP` | `packages/orchestrator/config/path_map.json` | The path map, for `bjorn where` and `bjorn shot`, for the files and previews `bjorn activity` and `bjorn approve` list, and for a tool's preview and shot record |
| `--dir <folder>` | `BJORN_RECIPES` | `recipes` | The folder `bjorn recipes` lists |
| `--logs <dir>` | `BJORN_LOGS` | `logs` | The audit log folder that [bjorn activity](#bjorn-activity) reads, and that gets the lines of a tool's request: see [bjorn approval](#bjorn-approval) |
| `--json` | | | One JSON document on stdout in place of the lines: see [Output for a program](#output-for-a-program) |
| `--via <name>` | | `cli` | What you act through, when it is not the command typed by hand: see [Output for a program](#output-for-a-program) |
| | `NATS_URL` | `nats://127.0.0.1:<NATS_PORT>` | Where the bus is |
| | `NATS_PORT` | `4222` | The port, when `NATS_URL` is not set |
| | `BJORN_USER` | the login name | Who is acting: it becomes `cli:<user>` |
| `--help`, `-h` | | | Prints the usage and exits 0 |

A flag wins over its environment variable. The command was `harness` before ADR-047, and its variables were `HARNESS_*`: they are not read any more, and one that is still set gets a `bjorn: warning:` line on stderr naming the `BJORN_` variable to set in its place.

## Exit codes

| Code | When |
| :--- | :--- |
| `0` | The command did what was asked. |
| `1` | `bjorn workers`: no orchestrator answered, one answered with an error, an answer was not a valid reply, or a ping failed. `bjorn where`: the file is no agent's workfile of a shot. `bjorn recipes`: a file of the folder is not a recipe. `bjorn shot`: the shot has no folder. `bjorn activity`: the log, a session or the open approvals could not be read, and the rest is still printed. `bjorn approval wait`: the request was rejected. |
| `2` | An error a person can act on, printed as one line starting `bjorn:`. That covers a usage error (followed by the usage text), a recipe, schedules or agents file that does not load, an approval or session that cannot be found, a bus that cannot be reached, and a bus that refuses the request. `bjorn approval wait` also exits 2 when the request expired, the wait timed out, or there is no such request. |

Any other failure is a bug: it is thrown, not caught. A NATS URL that carries a password is
printed with the credentials replaced by `***`.

## Output for a program

A program that runs the command (the panel in a DCC is the one it was made for, ADR-040) passes
`--json` and reads one JSON document, on one line of stdout, in place of the lines a person
reads. The exit code means the same, and an error is still a line starting `bjorn:` on
stderr. `--json` is taken by `run`, `approve`, `reject`, `approval`, `workers`, `where`,
`recipes`, `shot` and `activity`; with another command it is a usage error.

| Command | The document |
| :--- | :--- |
| `run` | `event_id`, `topic`, `trace_id`, `session_id`, `idempotency_key`, `requires_approval` |
| `approve` with no trace id | `open`: a list of `approval_id`, `trace_id`, `agent`, `show`, `sequence`, `shot`, `action_summary`, `expires_at`, `content_flags`, `preview_uri` (as the request has it, `null` for none), and `preview_path` where that is a logical URI the path map mounts on this machine |
| `approve <trace_id>`, `reject <trace_id>` | `decision` (`approved` or `rejected`), `approval_id`, `trace_id`, `action_summary`, `decision_by` |
| `approval request`, `approval wait` | `approval_id` and `state` (`pending`, `approved`, `rejected`, `expired`, or for `wait` `unknown`); for a request that is there, `trace_id`, `action_summary` and `expires_at`; once decided, `decision_by`, `reason` and `decided_at`. `approval request` adds `published`: `false` when the request was there already |
| `workers` | `replies`: the [`WorkersReply`](contracts.md) of each orchestrator as it came, and `malformed`: how many answers were not one (of a restart that went no further than asking who serves the shot, the answers to that asking). Both are there when no orchestrator answered (`replies` is then empty and the exit code 1) |
| `where` | `file` and `matches`: see [bjorn where](#bjorn-where) |
| `recipes` | `recipes` and `unreadable`: see [bjorn recipes](#bjorn-recipes) |
| `shot` | See [bjorn shot](#bjorn-shot) |
| `activity` | See [bjorn activity](#bjorn-activity) |

These documents are the command's own output, not a contract of the wire: no schema in
`packages/contracts` describes them.

`--via <name>` says what the command was run through. A run, a decision, a tool's approval
request and a workers request are signed `<name>:<user>` in place of `cli:<user>`: the panel
passes `--via cockpit`, so the audit log and the agent's own account of an event tell a run
sent from a panel from one typed in a terminal. The name is lowercase letters, digits and
`_`, 32 characters at most, starting with a letter, and not `schedule`, which is the cron
bridge's word. It is a label, not a credential: like `BJORN_USER`, the command takes the
caller's word for it.

## bjorn run

```sh
pnpm bjorn run --recipe <path> [--param name=value ...] [--session <id>] [--workfile <uri>]
```

Loads the [recipe](recipes.md), resolves its parameters and publishes one
`EventEnvelope` to `VFX_EVENTS` on the recipe's `topic`.

| Flag | Meaning |
| :--- | :--- |
| `--recipe <path>` | The recipe file. Required. |
| `--param name=value` | One parameter, repeatable. The value may itself contain `=`. A name given twice is refused. |
| `--session <id>` | The session to run in. Default: `pi_sess_<dcc>_<show>_<sequence>_<shot>`. Only letters, digits, `_`, `.` and `-` are allowed. A session belongs to the shot of its first event: the orchestrator refuses a run for another shot that names it. |
| `--workfile <uri>` | The file the session works in from this run on: a logical URI or a host path, put in the event's `pipeline.workfile`. Default: none, and the session keeps its own, or opens its agent's (see [a session's workfile](sessions-and-dispatch.md#a-sessions-workfile)). The word `unset` is refused: it is what a session's state says while it has no workfile. |

The recipe must declare `show`, `sequence` and `shot`, and the run must give them. The envelope
has `routing.source_agent` `harness_cli`, `governance.initiator` `cli:<user>`, the recipe's own
governance block, and an idempotency key of `<shot>:<recipe>:<dcc>:<run id>:run`. The run id is
random, so running a recipe again runs it again. The key is also the `Nats-Msg-Id`, so a
retried publish of the same envelope is dropped by the bus.

It prints `published <event_id> on <topic>`, then the trace id, session and key. When the
recipe has `requires_approval: true` it adds the `bjorn approve <trace_id>` command to use
later. It goes by the recipe alone: in a session that
[an earlier event gated](approvals.md#once-gated-a-session-stays-gated) an export waits too, and
this is not said. It does not wait for the run, and it does not need a running orchestrator to publish.
The orchestrator that serves the envelope's `show`, `sequence` and `shot` consumes it, also
when that orchestrator starts later, as long as `VFX_EVENTS` still holds the event.

## bjorn schedule

```sh
pnpm bjorn schedule list
pnpm bjorn schedule add <recipe> --cron "<expr>" --target show/sequence/shot [--target ...] \
  [--timezone <IANA>] [--overlap skip|queue] [--param name=value ...] [--id <id>]
pnpm bjorn schedule run-now <schedule_id>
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
recipe again regardless, use `bjorn run --recipe`.

## bjorn sessions

```sh
pnpm bjorn sessions list
pnpm bjorn sessions inspect <session_id>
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
reports no sessions. `pnpm orchestrator` writes its stores to `data/sessions` unless its own
`--sessions` flag names another folder. It does not read `BJORN_SESSIONS`, so give the CLI
the same folder in that case.

## bjorn approve and bjorn reject

```sh
pnpm bjorn approve [<trace_id>] [--approval <id>] [--reason "..."]
pnpm bjorn reject <trace_id> --reason "..." [--approval <id>]
```

Both read every message on `VFX_APPROVALS` through an ordered consumer that is gone when the
command ends, and work out which requests are open: not decided yet and not past `expires_at`.

- `bjorn approve` with no trace id lists the open requests, one per line: approval id, trace
  id, the asking agent and shot, the action summary, the expiry and any content flags. A request
  that names [a preview](approvals.md#the-preview) has a second, indented line under it,
  `preview: <file>`: the file to open before deciding. A preview named as a logical URI is
  printed as its path on this machine when the path map mounts its root here; a path map that
  cannot be read is said on stderr, and the URI is printed as it is.
- With a trace id, the command answers that trace's one open request by publishing
  `workflow.approved` or `workflow.rejected` to `VFX_APPROVALS`, with `decision_by`
  `cli:<user>` and the reason.
- A trace with several open requests needs `--approval <id>` to name one. `--approval` without
  a trace id is refused.
- A rejection needs a non-empty `--reason`. For an approval the reason is optional.

The decision's `Nats-Msg-Id` is `<approval_id>:<decision>`, so approving the same request twice
is a duplicate on the bus. The command publishes the decision and exits: resuming or dropping
the held call is the orchestrator's job. [Approvals](approvals.md) describes the gate.

After it publishes, the command reads `VFX_APPROVALS` again. When another decision for the
request came first, or the bus dropped this one as the same as an older one, it says so and
exits 2.

A request a tool made with [`bjorn approval request`](#bjorn-approval) is decided the same
way. No host writes its audit lines, so for such a request the command writes the decision's
`approval_decision` line itself, to the [`--logs`](#options-and-environment) folder. An
agent's decision line stays the host's to write.

## bjorn approval

```sh
pnpm bjorn approval request --target show/sequence/shot --tool <name> --subject <what> --summary "..." \
  [--preview <file or uri>] [--ttl <sec>] [--shot-record <path>]
pnpm bjorn approval wait <approval_id> [--timeout <sec>]
```

A tool that runs outside any agent session, such as a shot's camera track, asks a person for
approval through the [same gate](approvals.md#a-tools-own-request) and waits for the answer.

**`request`** publishes one `workflow.approval_requested` to `VFX_APPROVALS`.

| Flag | Default | Meaning |
| :--- | :--- | :--- |
| `--target show/sequence/shot` | | The shot the request is about. Required, given once. |
| `--tool <name>` | | Who asks. Lowercase letters, digits and `_`, such as `track_shot`. Required. |
| `--subject <what>` | | What is asked about, in the same characters, such as `track_v003`. Required. |
| `--summary "..."` | | What a person approves, on one line. Required. |
| `--preview <file or uri>` | none | The file to look at before deciding. A path must lie under a root of the path map and is sent as its logical URI. A logical URI must name a root of the path map. Anything else is refused, since the cockpit opens nothing else, and so is a name that holds the value of a secret of the environment. |
| `--ttl <sec>` | `86400` | How long the request stays open: 1 to 604800 seconds, the 7 days `VFX_APPROVALS` keeps a message. |
| `--shot-record <path>` | `shows://<show>/<sequence>/<shot>/shot.json` through the path map | The shot record whose `content_flags` the request carries. A record that cannot be read, or has no list of lowercase tokens there, is refused. A record without `content_flags` is one whose flags nobody has set: set them first, `[]` when none applies. |

The approval id is `apr_` and 26 hex digits of a hash of the tool, the shot and the subject.
The trace id is `trc_` and the same digits. Asking again about the same subject is the same
request: when the latest request of that trace is on `VFX_APPROVALS`, the command publishes
nothing and prints that request, with its own expiry and its decision if it has one. A request
that expired is asked again as a request of its own, in the same trace, with a new expiry and
a new approval id, so a decision made on the one before, or a wait for it, is never taken for
it. A decision answers the request it names, after it on the stream: one left by a request
that has aged off the stream answers no request asked after it. The summary has any secret of
the environment redacted before it is sent, and a tool, subject or preview name that holds one
is refused. The request
comes from `tool:<name>` in the session `tool_sess_<name>_<show>_<sequence>_<shot>`, is routed
`local_only`, and has an empty `auth_scope`. The command prints the approval id, the trace id
and the expiry, and how to decide the request and wait for it.

**`wait`** reads `VFX_APPROVALS` every 3 seconds until the request is decided or expires, or
until `--timeout` seconds have passed (0 to 604800; default: until it expires). It prints the
outcome and exits by it.

| Exit | Outcome |
| :--- | :--- |
| `0` | Approved. |
| `1` | Rejected. |
| `2` | Expired, timed out, or no request with that id. A decision made at or after `expires_at` counts as an expiry, as the host judges one. |

Both commands write `approval_decision` lines to the audit log of the machine they run on, in
the `--logs` folder (`BJORN_LOGS`, default `logs`, the orchestrator's own default).

| `data.decision` | Written by |
| :--- | :--- |
| `requested` | `approval request`, when it published the request. Not for a request that was there already. |
| `approved`, `rejected` | `bjorn approve` and `bjorn reject`, for a tool's request. |
| `expired` | `approval wait`, when it finds the request expired with no decision: each wait that does writes one. |

The lines carry the request's trace and session ids. A line that cannot be written is said on
stderr, and the exit code stays what it was: the step it records has happened.

## bjorn workers

```sh
pnpm bjorn workers status [<dcc>] [--target show/sequence/shot] [--session <id>]
pnpm bjorn workers ping [<dcc>] [--target show/sequence/shot] [--session <id>]
pnpm bjorn workers restart <dcc> --target show/sequence/shot [--session <id>]
```

Asks the running orchestrators about the sidecars they supervise, one per session. The command sends one
`WorkersRequest` of the [`harness_control.v1` contract](contracts.md#the-harness-control-contract) on the
subject `harness.control.workers.<verb>`. This is plain NATS request and reply: no stream is
involved and nothing is stored. Every orchestrator that serves the target answers with one
`WorkersReply`. An orchestrator that serves another shot stays silent. With no `--target`,
every running orchestrator answers.

| Argument | Meaning |
| :--- | :--- |
| `<dcc>` | `houdini`, `blender`, `nuke`, `usd` or `comfyui`. Optional for `status` and `ping`, which then cover every sidecar. Required for `restart`. |
| `--target show/sequence/shot` | The shot whose orchestrator is asked. Three non-empty parts, given once. Required for `restart`, so that one command cannot restart every shot's worker. |
| `--session <id>` | The one session whose sidecar is meant. With a `<dcc>` too, the session must be that DCC's. Required for `restart` when the shot has several sidecars of the DCC. |

The request carries a fresh id (`ctl_` and 26 hex digits) and the initiator `cli:<user>` (`<name>:<user>` with `--via`).

**`status`** reports each sidecar as its supervisor sees it now. No call goes to the sidecar.
The command waits at most 3 seconds, and stops 500 ms after the last answer.

**`ping`** also sends `worker.ping` to each sidecar and reports how long the answer took. The
orchestrator gives each ping 5 seconds. Asked of every orchestrator, the command collects
answers for 6.5 seconds. Asked of one target, it stops 300 ms after the last answer.

**`restart`** kills the sidecar and starts it again at once, without the crash backoff. It
also clears a halted sidecar's open circuit and its crash count.

- The command first asks for the target's `status`. If no orchestrator serves the target, or
  that answer is an error, it stops there instead of waiting out a restart.
- The answer comes when the sidecar is up again. The command waits up to 120 seconds.
- Two restarts of one sidecar at the same time are one restart.
- A restart drops whatever no checkpoint holds, so it restarts one sidecar. When the shot has
  several sidecars of the DCC (a second session from `bjorn run --session`), the command
  lists them, prints `bjorn: <target> has several <dcc> sidecars: name one with --session <id>`
  and exits 2. An orchestrator asked directly answers `AMBIGUOUS_WORKER`.
- It acts only on a sidecar the orchestrator supervises. A sidecar that failed to start is
  not supervised, and the answer is `NO_SUCH_WORKER`: its session's next event starts it.

### Output

One line per sidecar per orchestrator, on stdout. These two are from the CLI's tests:

```text
S/q/h (host:7) usd (pi_sess_usd_S_q_h): warm, pid 4242, last ping 2026-12-08T10:00:00Z, ping ok in 3 ms
S/q/h (host:7) nuke (nuke_alt): HALTED, last ping 2026-12-08T10:00:00Z, 5 crashes in the window, ping failed: NOT_RUNNING
```

| Part | Meaning |
| :--- | :--- |
| `S/q/h` | The shot the answering orchestrator serves. |
| `(host:7)` | The orchestrator's id, `<host>:<pid>`. |
| `usd` | The sidecar's DCC. |
| `(pi_sess_usd_S_q_h)` | The session the sidecar belongs to. |
| `warm` | The sidecar's status: `warm`, `busy`, `crashed` or `stopped`. `HALTED` stands in its place when the circuit is open: the sidecar crashed too often, or its scene could not be restored, and it is not respawned until a `restart`. |
| `pid 4242` | The sidecar's process id. Left out when there is none. |
| `last ping ...` | When the supervisor's own watchdog `worker.ping` was last answered or, before the first answer, when the supervisor took the sidecar on. |
| `5 crashes in the window` | Crashes in the supervisor's current crash window. Left out at zero. |
| `ping ok in 3 ms`, `ping failed: NOT_RUNNING` | Only for `ping`. A failure names why in a token: `NOT_RUNNING` (no ready sidecar: starting, respawning, stopping or halted), `TIMEOUT`, `DISCONNECTED`, the sidecar's own error name, or `RPC_ERROR`. |

An orchestrator that answers with an error prints one line, the error's name and its detail
token, such as `S/q/h (host:7): INVALID_PARAMS NO_SUCH_WORKER`. The four tokens are listed
under [Error codes](error-codes.md#control-errors-of-bjorn-workers). An orchestrator with no
sidecars prints `S/q/h (host:7): no sidecars`.

### When it exits 1

| Line on stderr, if any | When |
| :--- | :--- |
| `bjorn: no orchestrator is running: start one with ...` | Nothing listens on the subject. |
| `bjorn: no orchestrator serves <show>/<sequence>/<shot>` | Orchestrators are running, but none serves the `--target`. |
| `bjorn: no orchestrator answered` | No `--target` was given and no answer came in time. |
| `bjorn: 1 answer was not a harness_control.v1 reply to this request`, or `<n> answers were ...` | An answer did not fit the contract or carried another request's id. |
| None | An orchestrator answered with an error, or a ping failed. The lines on stdout say which. |

A usage error exits 2 before the bus is touched: a verb other than `status`, `ping` or
`restart`, a name that is not a DCC, a `--target` that is not `show/sequence/shot`, more than
one `--target`, or a `restart` without both a DCC and a `--target`.

## bjorn where

```sh
pnpm bjorn where <file> [--agents <path>] [--path-map <path>] [--json]
```

Says which agent's workfile of which shot a file is. It reads no bus and opens no file: it
holds the file's path against the `workfile` template of each agent in `agents.json`
([Configuration](configuration.md)), a template that is a logical URI through the mount of
the root it names in the path map (so a root mounted inside another hides nothing).
`{{show}}`, `{{sequence}}` and `{{shot}}` each stand for one folder or file name part, and a
name a template has twice must be the same both times. A `.` between slashes, in the
template or in the file's path, names no folder and is left out. On Windows the path matches without
regard to case and with either slash. The names come out as the disk spells them when the
file is there (a path typed as `shows\synth` still names the show `SYNTH`), and as the path
spells them when it is not.

```text
blender_agent (blender) SYNTH/s000/sh000  shows://SYNTH/s000/sh000/layout/sh000_layout.blend  session pi_sess_blender_SYNTH_s000_sh000
```

With `--json`, `matches` is a list of `agent`, `dcc`, `show`, `sequence`, `shot`, `workfile`
and `session_id` (the agent's own session of the shot, where `bjorn run` sends a recipe for
it). A file that fits no template prints nothing but one line on stderr, and the command exits
1; with `--json` the document is still there, with `matches` empty. A template that does not
name all three of show, sequence and shot matches no file.

## bjorn recipes

```sh
pnpm bjorn recipes [--dir <folder>] [--agent <name>] [--json]
```

Lists the `.yaml` and `.yml` files of a folder (not of the folders inside it) that are [recipes](recipes.md), by file name:
each with the agent it is for, whether a run of it waits for approval, and the parameters a
run must give besides the shot's. A line under it has each parameter's own `description`, where
the recipe gives one. `--agent` keeps the recipes for one agent.

```text
usd_stage_layout  for usd_agent, needs artifact_uri: Stage a published layout layer in the shot's USD stage, ...
    artifact_uri: The published layout layer to stage: a .usda of publish/layout
```

With `--json`, `recipes` is a list of `name`, `path`, `target_agent`, `topic`, `description`,
`requires_approval` and `parameters` (each `name`, `type`, `required` and, where it has one,
`description`, without `show`, `sequence` and `shot`), and `unreadable` a list of `path` and `message` for the files that did
not load. Such a file is also one line on stderr, and the command then exits 1: the recipes
that did load are still listed.

## bjorn shot

```sh
pnpm bjorn shot show/sequence/shot [--path-map <path>] [--json]
```

Gives what a recipe's parameters need: the shot's frames, rate, size and content flags from its
`shot.json`, and the newest version of each of its files as a `shows://` address. It reads folders
and that one record, and opens no other file.

```text
SYNTH/s000/sh010  frames 1001-1024  24 fps  640x360  content flags: none
  plate  sh010_pl01 v001  shows://SYNTH/s000/sh010/in/plate/sh010_pl01_v001/sh010_pl01_v001.####.exr  1001-1024
  render  lighting v002  shows://SYNTH/s000/sh010/render/lighting/v002/sh010_lighting_v002.####.exr  1001-1024  (before it: v001)
  publish  comp v001  shows://SYNTH/s000/sh010/publish/comp/v001/sh010_comp.mov
```

- What came in is listed by its folder under `in/` (`plate`, `element` and so on; `in/render` and
  `in/publish` in full, apart from the shot's own). What was made is a `vNNN` folder under
  `render/` or `publish/`, at most four folders down.
- The newest version is the highest number with a file in it, however many folders down, with
  every file of that number: a sequence and its movie are both listed. A version still empty is
  passed over, and so are links, names that start with a dot (a sidecar's files before they are
  moved into place) and `.json` files (how a picture was made).
- Two or more files that differ only in their frame number are one sequence, with its first and
  last frame and how many between them are missing.
- At most 8 files of one version and 80 in all are listed. The rest are counted.
- With no valid `shot.json`, or one that does not say its content flags, a line says why, and that
  such a shot [runs on local models only](routing-and-content-flags.md).

With `--json`, the document has `show`, `sequence`, `shot`, `files` and `left_out`; `record`
(`frames`, `handles` where it has them, `fps`, `size`) where the shot has a valid one;
`content_flags`, `[]` for none and left out where nobody has said; and `record_problem` with the
reason. A file is `kind`, `name`, `version`, `uri`, and for a sequence `frames` and `missing`;
`older` names the versions before it.

## bjorn activity

```sh
pnpm bjorn activity show/sequence/shot [--trace <trace_id>] [--logs <dir>] [--sessions <dir>] [--json]
```

Says how the shot's runs stand and what happened on it, the latest first, and lists its open
approval requests as [`bjorn approve`](#bjorn-approve-and-bjorn-reject) does. `--trace` keeps one
run. Give it the `--logs` and `--sessions` folders of the orchestrator that serves the shot.

| State | Meaning |
| :--- | :--- |
| `working` | An event of the run, a handoff's too, is not answered yet, or waits behind another in its session. So does a decision until its orchestrator takes it up. |
| `retrying` | Its last try failed and another is to come. |
| `interrupted` | It is not answered, and no orchestrator holds its session. |
| `waiting_for_approval` | A call is held until a person decides. |
| `approval_expired` | Nobody decided in time, so the held call will not run. |
| `finished` | Every event was answered. It does not say that all went well: the lines and the published files do. |
| `skipped` | Nothing was run: the schedule fired while its session had work in flight, and its overlap policy is `skip`. |
| `failed` | An event was given up. What ran before that is in the lines. |
| `unknown` | The session's ledger cannot tell: its store is not in the sessions folder, or the event is older than the last 200 it keeps. |
| `not_seen` | No line that was read names the trace: no orchestrator has taken it up yet, or it is older than what was read. |

- The lines come from the end of the audit log, the last 8 MB of it over all its days. A call that
  failed has the worker's reason. The host's own calls around each step (`worker.ping`,
  `scene.checkpoint`, `scene.inspect`) are left out when they went well.
- At most 30 lines and 10 runs are listed. The rest are counted.
- A tool's request ([bjorn approval](#bjorn-approval)) is listed while it is open, and has no lines
  here: its session id does not tell for certain which shot it is of.
- What cannot be read is a line on stderr and exit code 1, with everything else still printed.
  Without the bus, that is the open approvals and any decision no orchestrator has taken up yet,
  so a run may still read as waiting or expired. A session named with `--session` whose store is not
  in the sessions folder gets such a line for any shot: nothing else says which shot it is of. The
  exception is an id that reads as another shot's own, `pi_sess_<dcc>_` and three or more names
  joined by `_` that do not start with this shot's: it is taken for that shot's and passed over
  without a line, so give a run of your own another kind of id.

With `--json`, the document has `show`, `sequence`, `shot`; `runs` (`trace_id`, `state`, `topic`,
`started_at`, and `artifacts`, the files it published); `lines` (`ts`, `level`, `session_id`,
`trace_id`, `text`); `left_out` (`runs`, `lines`); and `approvals`, as `open` of `bjorn approve`,
left out when the bus could not be asked.
