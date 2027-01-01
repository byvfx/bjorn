# Security

The fences around a sidecar and around the harness's own records: the path jail, write-once
publish folders, who may connect to a sidecar, cross-OS path mapping, secret redaction and the
audit log. The sidecar side is in
[`packages/sidecars/common-py`](https://github.com/byvfx/bjorn/tree/main/packages/sidecars/common-py);
the orchestrator side is
[`path_map.ts`](https://github.com/byvfx/bjorn/blob/main/packages/orchestrator/src/path_map.ts),
[`redact.ts`](https://github.com/byvfx/bjorn/blob/main/packages/orchestrator/src/redact.ts)
and
[`audit_log.ts`](https://github.com/byvfx/bjorn/blob/main/packages/orchestrator/src/audit_log.ts).

## Path jail

A sidecar may only touch files under its allowed roots: every `--allowed-root` flag plus its
`--scratch-dir`. With no `--allowed-root`, only the scratch directory is inside the jail.

Before a file is touched, its path is canonicalized with `realpath` (`..` folded, symlinks
followed, case folded on Windows) and must then lie under one of the roots. Refused without a
guess:

- a path outside every root, including one that only gets outside through a symlink or `..`;
- a path with a scheme, such as `shows://...`;
- a relative path;
- a path holding a NUL byte, or one that cannot be resolved (a symlink loop, a path too long).

The answer is `-32001` (`DCC_SCENE_ERROR`) with the detail `PATH_OUTSIDE_SANDBOX`. The error
names the path as it was sent in `data.path`, and the op's position in `data.op_index` when it
came from a `scene.mutate`. The shape of an error response is shown in
[Sidecar protocol](sidecar-protocol.md#the-error-object).

The jail is built once, in the worker base class of the common package, so every worker has
it, with the rule that every file path a request names goes through it before the DCC sees it. The
[mock worker](mock-worker.md) checks the workfile it opens, a node's `file` param, a sublayer's
`layer_uri`, an export's `output_uri`, and a workflow's `workflow_uri` and input plates. The
[USD worker](usd-worker.md) checks the workfile, a sublayer's `layer_uri`, an export's
`output_uri`, and the file an `asset` attribute is set to.

## Write-once publish

A path the sidecar writes is also held against the publish prefixes: the `--publish-prefix`
globs, `*/publish/*` when none is given. Flags that are given replace the default.

Under a prefix, a write is refused with `-32001` and the detail `PUBLISH_IMMUTABLE` when any of
these is true:

- the target already exists;
- this sidecar has already written the target;
- the target lies inside a version folder (`v` and digits, such as `v004`) that already
  exists or already holds a file this sidecar wrote.

One export may write many files into a new version folder. A second export into that folder
is refused, in the same batch or a later one. The agent's way forward is always a new version:
`v005`, not another write into `v004`.

The rule also holds between two sidecars that publish the same version at the same moment.
A path is checked when the request names it, and the file is moved into place later, when
the whole batch went through. At that point the USD and Blender workers take the version
folder by creating it and a published file by creating it, which the file system lets only
one of them do. The other is answered `PUBLISH_IMMUTABLE`, its batch is undone, and it
leaves the winner's files alone.

The path is judged in two forms, as resolved and as sent, so a glob written with a drive
letter still matches a mapped drive, and a published name that is a symlink is not written
through even where it points outside the publish folder.

## Socket mode and the TCP token

| Transport | Protection |
| :--- | :--- |
| Unix socket | Created with mode 0600 from the moment it exists, so only the owning user can connect. No token is needed. |
| Loopback TCP | Bound to `127.0.0.1` or `::1` only, and every request must carry the sidecar's bearer token in `meta.auth_token`. |

The token works like this:

- The supervisor generates 32 random bytes for each sidecar process and passes them in the
  child's `VFX_SIDECAR_AUTH_TOKEN` environment variable. The token is never a flag, so it does
  not show in the process list.
- A sidecar started with `--tcp-port` and without that variable does not start.
- The check runs on the raw params, in constant time, before the method is looked up or the
  params are validated. A caller without the token learns nothing about either.
- A missing or wrong token is answered with `-32600` (`INVALID_REQUEST`) and
  `data.detail: "UNAUTHORIZED"`.
- Once checked, the token is removed from `meta` before the handler sees it, so a worker that
  logs its `meta` cannot leak it. An invalid-params error (`-32602`) lists locations and
  messages only, never the values sent.

The token keeps out other local users. It is not a network control: a sidecar refuses any
`--tcp-host` that is not a loopback address.

## Cross-OS path mapping

Shows are mounted at different paths on different machines. `path_map.json` maps a logical
root to its mount on each platform. This is the shipped file:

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

A logical URI is `<root>://<relative path>`, for example `shows://TEST_SHOW/sq010/sh010`. Its
segments are separated by `/`, and none may be `..`, empty or hold a backslash, so a URI can
never leave its root. `PathResolver` turns a logical URI into a host path for the current
platform and a host path back into a logical URI. It detects `win32`, `linux` and `wsl2`;
macOS has no column in the file, so the platform has to be named there. The orchestrator's
entry point names none, so it does not start on macOS.

Two optional keys say what the jail gets:

| Key | Meaning | When absent |
| :--- | :--- | :--- |
| `allowed_roots` | A list of logical URIs, such as `shows://TEST_SHOW` and `scratch://`. | Every root mounted on this platform. |
| `immutable_publish_prefixes` | A list of globs. One that starts with a logical root has the root's mount put in its place. | `*/publish/*` |

`PathResolver.sidecarFlags()` resolves both for the current platform into `--allowed-root` and
`--publish-prefix` flags. The supervisor appends the jail flags it is given to a sidecar's
command.

The orchestrator's entry point loads the path map when it starts
(`packages/orchestrator/config/path_map.json`, or the file `--path-map` names) and gives those
flags to its supervisor, so every sidecar it starts is jailed to the map's allowed roots. A
path map that does not load stops the orchestrator before any sidecar is spawned. The map's
`scratch` root, when it has a mount on the platform, is also where the sidecars' scratch
directories go.

The jail only sees host paths, so the orchestrator translates before it sends. The host runs
the params of every sidecar call, and a session's workfile, through `PathResolver.hostPaths`:
every logical URI in them, at any depth, becomes the host path for the current platform. A URI
under a root with no mount on this platform is not sent: the call fails in the host. One under
a root the map does not name is sent as written, and the sidecar's jail refuses it. A call
waiting for approval keeps its logical URI, so the approval reads
`export /obj/slapcomp to shows://...`.

## Instructions in data

A scene, a file or an event's payload can hold text that reads as an order to the model. The
host opens every message it writes to an agent with
[a header](sessions-and-dispatch.md#what-an-agent-is-sent) that says who wrote the message,
what the task is, and that everything else is data. That is a hint: a model may still follow
text it should not. What limits the harm is on this page and in
[Approvals](approvals.md), and none of it depends on what the model reads: a call can only
write inside the path jail, cannot overwrite a published version, and waits for a person
where the event requires approval.

## Secret redaction

The project rule is that keys and tokens come from environment variables and never appear in
a tracked file, a fixture, session state, an envelope, a checkpoint or a log line. In code,
the `Redactor` enforces the last of these: every audit line passes through it before it is
written.

- It starts with the value of every environment variable whose name contains `KEY`, `TOKEN`,
  `SECRET`, `PASSWORD`, `PASSWD`, `CREDENTIAL` or `PRIVATE`.
- The supervisor adds each sidecar token it generates.
- It replaces every occurrence of a known secret, in keys and values at any depth, with
  `[REDACTED]`. Values shorter than eight characters are not hunted for inside text.
- A field named `auth_token`, `api_key`, `apikey`, `token`, `access_token`, `password`,
  `secret` or `authorization` is redacted whatever its value.

Two more measures limit where a secret can travel. A sidecar's environment is the
orchestrator's with every secret-named variable removed, plus its own token: a DCC process
never receives a provider key. And a NATS URL that carries a user and password is printed with
the credentials hidden.

## Audit log

The audit log is an append-only JSONL file, one JSON object per line, so a multi-agent run can
be followed with `grep` on a `trace_id`.

- **File.** `audit.jsonl` in the directory the `AuditLog` is given. The orchestrator gives it
  `logs` at the repo root, which is the spec's `logs/audit.jsonl`, or the directory `--logs`
  names. Every shot's orchestrator writes to the same file by default.
- **Rotation.** Daily, by UTC date. The first line of a new day moves the old file to
  `audit-YYYY-MM-DD.jsonl`. With several orchestrators on one file, the first lines of a new
  day can land in the previous day's rotated file; HANDOFF.md records this, and no line is
  lost.
- **Writing.** Each line is redacted, then checked against the `audit_entry.v1` contract, then
  appended in one write. A line that breaks the contract is an error, not a malformed log.
- **Failure.** A line that cannot be written never fails the work it describes: a sidecar call
  that succeeded stays a success.

One line, from a contract fixture:

```json
{"ts":"2026-12-06T08:12:41Z","level":"info","kind":"rpc_call","trace_id":"trc_nightly_sh010_20261206","session_id":"pi_sess_nuke_sh010","event_id":"evt_01JFX9K2M8N7Q4R5T6V8W9X0Y1","dcc":"nuke","method":"scene.mutate","idempotency_key":"sh010:comp:update_read_fx_v014","checkpoint_ref":"chk_nuke_20261206_080512","duration_ms":418,"outcome":"ok"}
```

`ts`, `level` (`info`, `warn`, `error`) and `kind` are always present. Every other field is
left out when it does not apply. What is specific to one kind goes in an open `data` object.

| `kind` | Written by | Records |
| :--- | :--- | :--- |
| `event_received` | dispatcher | An event taken up, with its topic and attempt; one that has to wait behind another of its session, once, with `waits`; again at `warn` when a turn fails and is retried. |
| `rpc_call` | sidecar client | Every sidecar call: method, key, duration, outcome, and on failure the error code, the detail and the worker's reason. A replay is marked `replayed`. |
| `checkpoint_rollback` | supervisor, host | A rollback after a sidecar start or respawn, or after a lease takeover. |
| `llm_escalation` | model router | A turn moved to the escalation model, with the trigger. |
| `cloud_escalation_blocked` | model router, host | A cloud model refused for a local-only event. See [Model routing and content flags](routing-and-content-flags.md). |
| `approval_decision` | host; the CLI for a tool's request | A request, approval, rejection or expiry. See [Approvals](approvals.md#the-audit-trail). |
| `sidecar_respawn` | supervisor | A respawn with its attempt and backoff, or a halt. |
| `dlq_routed` | dispatcher | A dead letter, with its subject and reason. See [Event bus](event-bus.md). |

An `rpc_call` line always has `trace_id`, `session_id`, `dcc`, `method`, `idempotency_key`,
`duration_ms` and `outcome`. A line with an `error_code` always has `outcome: "error"`. A
refused call's `data` has `error` (the code's name), `detail` (the token) and, when the worker
gave one, `reason`: one line of what the DCC said or the worker's own sentence, such as
"saved by Blender 5.1, which is newer than this worker's Blender 4.2". It is the first line
only, cut to 300 characters. The whole reason is redacted before the line is taken and cut,
so that no part of a secret is left by either, a secret of several lines included; it can name a file or repeat a value an agent sent. A worker cuts its own reasons
before the host sees them, and must put no secret in one. The
last lines a sidecar wrote to stderr are kept in memory for a TD and never written to the
audit log. A restart asked for with `bjorn workers restart` writes no line of its own.
