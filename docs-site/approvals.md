# Approvals

The approval gate as built: which calls are held, what is stored while they wait, the three
bus subjects, the preview a request names, expiry, how `bjorn approve` and `bjorn reject`
decide, what happens to previews on content-flagged shots, and how a tool outside any agent
session asks. The code is
[`approvals.ts`](https://github.com/byvfx/bjorn/blob/main/packages/orchestrator/src/approvals.ts),
the gate inside
[`pi_host.ts`](https://github.com/byvfx/bjorn/blob/main/packages/orchestrator/src/pi_host.ts),
and the CLI's
[`approve.ts`](https://github.com/byvfx/bjorn/blob/main/packages/cli/src/approve.ts) and
[`tool_approval.ts`](https://github.com/byvfx/bjorn/blob/main/packages/cli/src/tool_approval.ts).

## When a call is held

The gate holds at the mutation, not at the event. An event with
`governance.requires_approval: true` runs like any other: the agent inspects, validates and
renders previews freely. The host stops it only when the agent calls `scene_mutate` with an op
that cannot be undone cheaply. In a session where no event has had the flag, nothing is held.
With it:

| Op | Held |
| :--- | :--- |
| `export` | always |
| `queue_workflow` | always |
| `cook_or_render` | unless it has `preview: true` |
| every other op | never |

A `dry_run` holds nothing, since it applies nothing. When a batch contains one held op, the
whole `scene.mutate` call waits, not just that op.

This placement lets the agent do the read and preview work an approver needs to judge, and
asks a person only for what publishes, queues or renders for final.

```mermaid
sequenceDiagram
  participant A as Agent session
  participant H as Pi Durable host
  participant B as VFX_APPROVALS
  participant P as Person with the CLI
  participant S as Sidecar
  A->>H: scene_mutate with an export
  H->>H: store the call
  H->>B: workflow.approval_requested
  H-->>A: held for approval
  P->>B: workflow.approved
  B->>H: the decision
  H->>S: scene.mutate, the stored call
  H->>A: resume with the result
```

## What is stored

The host does not send a held call to the sidecar. It does three things, in this order:

1. **Stores the call** in the session: the approval id, the event's key, the call's task id,
   the `scene.mutate` params as the model gave them, the trace id, a one-line summary and the
   expiry time. It also adds an `in_flight` entry with status `awaiting_approval`.
2. **Publishes `workflow.approval_requested`** to `VFX_APPROVALS`.
3. **Answers the model** that the call is held, that it must not be tried again, and that it
   should finish the rest of the event.

Stored first, a decision cannot arrive before its call is held. If the request cannot be
published, the stored call is taken back and the model gets a tool error, since nobody could
approve it. A host
started without an approval publisher refuses a gated call as a tool error and never runs it;
the orchestrator always gives its host one, on `VFX_APPROVALS`.

The approval id is `apr_` and 26 hex digits of a hash of the event's idempotency key and the
call's task id. A replayed turn therefore asks with the same id, and the bus drops the repeat
inside its duplicate window, unless it has a new expiry. If the repeat cannot be published the
call stays held, since the first may have reached somebody; it is taken back when no request had
been made before.

A held call is not treated as work in flight by the dispatcher's overlap policy: it may wait
for a day, and the next scheduled run of the shot must not queue or skip behind it.

## Once gated, a session stays gated

From the first event with the flag that a session takes up, the calls in the table wait for a
person in every later event of that session, with the flag or without it. This holds for good:
no command lifts it, and a restart does not end it.

A session keeps one transcript. The first event's prompt stays in it however that event ended,
so a later event's model may do the export it asks for, and the host cannot tell which prompt
a call is for.

An agent has one session per shot unless you name another. Of the shipped recipes this concerns
Nuke's: after `nuke_shot_comp` has run for a shot, an export in a `nuke_plate_comp` run on that shot
waits too, although that recipe asks for no approval. To run a recipe outside a gated session,
give it a session of its own with [`bjorn run --session <id>`](bjorn-cli.md#bjorn-run).

!!! note "Sessions from before this rule"
    A session last used by an older version is gated when it is next opened if an event with the
    flag is unfinished in it or a call is held. Where neither is left, it is gated from its next
    event with the flag.

## The three subjects

All three live on the `VFX_APPROVALS` stream and carry the same payload:

| Subject | Published by | Meaning |
| :--- | :--- | :--- |
| `workflow.approval_requested` | the host, or [a tool](#a-tools-own-request) | A call is held, or a tool's step waits, for a person. |
| `workflow.approved` | `bjorn approve` | Run the held call. |
| `workflow.rejected` | `bjorn reject` | Drop the held call. |

The payload, from a contract fixture:

```json
{
  "approval_id": "apr_01JFX9T2U3V4W5X6Y7Z8A9B0C1",
  "trace_id": "trc_nightly_sh010_20261206",
  "session_id": "pi_sess_nuke_sh010",
  "action_summary": "Publish dailies slapcomp v004 and submit full-res comp render (1001-1120)",
  "preview_uri": "/shows/TEST_SHOW/sq010/sh010/preview/sh010_slapcomp_v004.mp4",
  "content_flags": [],
  "expires_at": "2026-12-06T16:00:00Z",
  "decision_by": null,
  "reason": null
}
```

All nine fields are required. `decision_by` and `reason` are `null` on a request. On a
decision `decision_by` must be a string, such as `cli:<user>`; a decision without it fails
the envelope contract and is dead-lettered as `invalid_envelope` before it reaches the
session.

In a request the host builds, `action_summary` has one part per held op
(`export <target> to <output_uri>`, `render <target>` or `queue <workflow_uri>`, with the
frame range where there is one) and is one line: the targets and paths are the model's own
arguments, and a line break in one is written as its escape (`\n`), so the summary cannot
show a person a second line that the host did not write. `preview_uri` is the preview the
event rendered before the hold, or `null` when it rendered none (see
[the preview](#the-preview)), and `content_flags` are the event's,
[its shot record's](routing-and-content-flags.md#the-shots-record) and
[its session's](routing-and-content-flags.md#a-restricted-event-restricts-its-session). The request's envelope
keeps the event's trace, session, pipeline and governance, with those flags joined in,
names the event as
`parent_event_id`, and uses `<approval_id>:requested:<expires_at>` as its idempotency key.

## The preview

A request names the preview the agent rendered, so that the person deciding can open it. The
host takes it from the sidecar's own answers: a `cook_or_render` with `preview: true` reports
where it wrote its file as `preview_uri` in the call's `outputs` (the
[Nuke worker's slapcomp](nuke-worker.md#preview-and-export) does), and the host keeps the
newest one of the event.

| Case | `preview_uri` in the request |
| :--- | :--- |
| The event rendered a preview, then made the held call | That preview: the last one, when it rendered several |
| The event rendered none | `null` |
| An earlier event of the session rendered one | `null`: a request never names another event's preview |
| The event rolled the scene back after the render (`scene_checkpoint` with `rollback`) | `null`: the picture is of a scene that was undone |
| The sidecar restarted, or the workfile was opened again, after the render | `null`, for the same reason |
| Another host took the session over and rolled the scene back after the render | `null`, for the same reason |
| The event failed after the render, and another event of the session changed the scene or rolled it back before its retry | `null`: the picture is of the scene before that |
| The event rendered again after any of these | The new preview |

The value is a logical URI (`shows://...`) where a root of the
[path map](configuration.md) holds the file, and the sidecar's own path otherwise. A preview
is as a rule in the sidecar's scratch dir, which no root holds unless the path map names one,
so it is as a rule a path of the machine the sidecar runs on. A preview that is an image
sequence is named with its frame token (`out.%04d.exr`), as the worker reports it.

`bjorn approve` lists it under its request, and [the cockpit](cockpit.md#the-preview-of-a-request)
shows it there with a button that opens it.

Four limits, as built:

- The preview shows the scene when it was rendered. A change the event made after the render
  and before the held call is not in it, and neither is anything the held call itself changes
  before it exports.
- A request that was sent stands as it was sent. When the scene is rolled back afterwards, the
  open request still names the preview it had. A turn replayed after a crash may send the
  request again under the same approval id, without the preview: the bus drops it within its
  15-minute duplicate window, and `bjorn approve` lists the first whenever it comes.
- The file is the sidecar's, in its scratch dir. The Nuke worker keeps one preview per Write:
  a later preview of the same Write, in the same worker process, removes the file an open
  request names.
- A worker that reports no `preview_uri` gives its requests none. Of the workers built, the
  Nuke worker and the mock report one.

## Deciding with the CLI

```sh
bjorn approve [<trace_id>] [--approval <id>] [--reason "..."]
bjorn reject <trace_id> --reason "..." [--approval <id>]
```

Both commands read `VFX_APPROVALS` from the start with a temporary consumer, find the trace's
open request (not decided, not expired), and publish the decision back to the same stream.

- `bjorn approve` with no trace id lists the open requests and decides nothing. Under a
  request that names a preview it prints a `preview:` line with the file to open: the path on
  this machine for a logical URI the path map (`--path-map`) mounts here, else what the request
  names.
- A rejection needs `--reason`.
- A trace with several open requests needs `--approval <id>` to name one.
- The decision is addressed to the agent that asked, in the same session and trace, with
  `decision_by: "cli:<user>"` (`"<name>:<user>"` when the command is run with `--via <name>`, as the panel in a DCC does). The user is `BJORN_USER`, or the login name.
- The decision's publish id is `<approval_id>:approved` or `<approval_id>:rejected`, so a
  second approve of the same request is a duplicate on the bus inside its duplicate window.
  After the first decision the CLI refuses another for that request as decided already.

`bjorn run` prints the trace id to approve when the recipe it ran has
`requires_approval: true`. Full syntax is in [The bjorn CLI](bjorn-cli.md).

## What a decision does

Decisions reach the host through the same dispatcher as any event, from a consumer on
`VFX_APPROVALS` filtered to `workflow.approved` and `workflow.rejected`. Each shot's
orchestrator runs that consumer under a durable name of its own. A decision carries the
pipeline of the request it answers, so the orchestrator of that shot acts on it and every
other one acknowledges it unrun (see
[the orchestrator process](sessions-and-dispatch.md#the-orchestrator-process)). With no
orchestrator running for the shot, a decision stays on the stream, which keeps messages for
seven days, until one starts.

| Decision | Result |
| :--- | :--- |
| Approved in time | The stored call is sent to the sidecar once, with the idempotency key it would have had. The session then resumes with a turn that tells the model which approval was given, by whom, and what the call returned. |
| Rejected | The call is dropped unrun and its `in_flight` entry removed. |
| Decided after `expires_at` | Treated as expired: dropped unrun. |
| Nothing held for that id | Only the decision's key is recorded. This covers a request already decided or never asked on this host. |

If the approved call fails at the sidecar, the model is told that it failed and with what
error, and the audit line records that it did not run.

## Expiry

A request stays open for 24 hours by default; `expires_at` is set when the call is first
stored. Expiry is judged by the decision's own `timestamp`, so a timely decision that reaches
a busy host late still counts.

A request nobody decides is dropped at the session's next event after `expires_at`, once no
decision is still on its way to the orchestrator: the stored call and its `in_flight` entry go,
and the call never runs. `bjorn approve` no longer lists it. A turn replayed after a crash that
finds its call still stored past `expires_at` asks for it again with a new one, and
`bjorn approve` lists that request in place of the one that ran out.

## The audit trail

Each step is an `approval_decision` line in the [audit log](security.md#audit-log), with the
approval id and one of four values in `data.decision`:

| `data.decision` | Written when |
| :--- | :--- |
| `requested` | The request was published. |
| `approved` | An approval was handled; `data.ran` says whether the call ran. |
| `rejected` | A rejection was handled. |
| `expired` | An undecided request was dropped. |

Decision lines also carry `decision_by` and the reason. A `requested` line has `data.gated_by`
when the event itself asked for no approval: the id of the earlier event that
[gated the session](#once-gated-a-session-stays-gated). In a session an older version left with
only a held call, it is the idempotency key of the event that made the call.

The host writes these lines for an agent's held call. For [a tool's request](#a-tools-own-request)
the CLI writes them, to the audit log of the machine it runs on: `bjorn approval request`
writes `requested` when it published the request, `bjorn approve` and `bjorn reject` write
the decision, and `bjorn approval wait` writes `expired` when it finds the request expired
with no decision.

## Previews on content-flagged shots

The approval payload has the content flags of the event, of
[its shot's record](routing-and-content-flags.md#the-shots-record) and of
[its session](routing-and-content-flags.md#a-restricted-event-restricts-its-session), so that anything showing the request
to a person outside the studio network knows not to show the media.

`webhookMessage` builds what an external adapter may post about an approval message. It
includes `preview_uri` only when `content_flags` is empty and the envelope's `routing_policy`
is not `local_only`. Otherwise the message has no preview, and its text names the flags (or
says the shot is local-only) and says to review locally. `bjorn approve` marks a flagged
request with its flags when it lists open requests, and still lists its preview: the command
runs inside the studio, and the file it names is opened where it lies.

!!! note "Planned"
    No webhook adapter exists yet. Discord and Kitsu adapters on the approval subjects are an
    optional item of Phase 5, and a review surface in the author's EXR player is a proposal.
    The function above is the rule they will have to go through. See
    [Model routing and content flags](routing-and-content-flags.md) for the rest of what a
    content flag does.

## A tool's own request

Some work that needs a person runs outside any agent session. The first is a shot's camera
track, whose playblast a person looks at before the track goes into the shot's layout
(ADR-046, spec section 5.13). Such a tool asks through this same gate with
[`bjorn approval request`](bjorn-cli.md#bjorn-approval), and learns the answer with
`bjorn approval wait`, whose exit code is `0` approved, `1` rejected and `2` expired, timed
out or not there.

The request is `workflow.approval_requested` with the payload above, from `tool:<name>`, in the
session `tool_sess_<name>_<show>_<sequence>_<shot>`, which no host opens. Its approval id is a
hash of the tool, the shot and what is asked about, so asking again about the same thing
sends nothing and reports the request that is there, unless that request expired: then it is
asked again, as a request with an approval id of its own in the same trace. Its preview is a logical URI under a root
of the path map, its content flags are the shot record's, and it is routed `local_only`, so a
webhook adapter sends no media whatever the flags. It stays open for 24 hours by default and
for 7 days at most, the time `VFX_APPROVALS` keeps it.

`bjorn approve` lists it among the open requests and the cockpit shows it with its preview.
It is decided like any other, and its decision goes back to `tool:<name>`. Every orchestrator
acknowledges such a decision without a turn and without recording it, as it does another
shot's event: no session holds a call for it. The tool reads the decision off the stream.

A tool's request holds nothing. Once it is approved, the next step is the tool's, or the
person's who runs it. No host writes its audit lines, so the CLI writes them: see
[the audit trail](#the-audit-trail).
