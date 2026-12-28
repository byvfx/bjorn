# Model routing and content flags

Which model an agent's turn runs on, when it escalates to a bigger one, the two ceilings on a
turn, and the hard rule that keeps a content-flagged or `local_only` shot off cloud models. The
config is
[`agents.json`](https://github.com/byvfx/bjorn/blob/main/packages/orchestrator/config/agents.json)
and the code is
[`llm_routing.ts`](https://github.com/byvfx/bjorn/blob/main/packages/orchestrator/src/llm_routing.ts),
[`llm_models.ts`](https://github.com/byvfx/bjorn/blob/main/packages/orchestrator/src/llm_models.ts),
[`shot_record.ts`](https://github.com/byvfx/bjorn/blob/main/packages/orchestrator/src/shot_record.ts)
and
[`session_restriction.ts`](https://github.com/byvfx/bjorn/blob/main/packages/orchestrator/src/session_restriction.ts).

## Model tiers in agents.json

Each agent has its own entry. This is the shipped file, trimmed to `nuke_agent`:

```json
{
  "agents": {
    "nuke_agent": {
      "dcc": "nuke",
      "primary_llm": { "provider": "ollama", "model": "qwen2.5-coder:14b" },
      "local_fallback_llm": { "provider": "ollama", "model": "qwen2.5-coder:32b" },
      "local_vlm": { "provider": "ollama", "model": "qwen2.5-vl:7b" },
      "escalation_llm": { "provider": "openrouter", "model": "anthropic/claude-sonnet-4" },
      "escalate_on": ["missing_aov_a2a", "dcc_scene_error_twice"],
      "max_tokens_per_turn": 8192,
      "max_turns_per_event": 10,
      "sidecar_cmd": ["nuke", "-t", "packages/sidecars/nuke-worker/worker.py"]
    }
  }
}
```

| Key | Tier | Used for |
| :--- | :--- | :--- |
| `primary_llm` | primary | Every turn starts here. In the shipped config it is a small local model. |
| `escalation_llm` | escalation | The rest of a turn after an escalation trigger fires. In the shipped config it is a cloud model. |
| `local_fallback_llm` | local fallback | Stands in for the escalation model when the event is local-only. |
| `local_vlm` | local vision | Optional. The model for visual checks of frames. |
| `escalate_on` | | The trigger tokens this agent escalates on. |
| `max_tokens_per_turn`, `max_turns_per_event` | | The two ceilings, below. |
| `sidecar_cmd` | | The worker's launch command. See [Sessions and dispatch](sessions-and-dispatch.md). |

A model reference is `{ provider, model }`, both open strings: routing does not depend on any
one provider. All keys except `local_vlm` are required. The full file format is in
[Configuration](configuration.md).

## Local and cloud providers

A provider is either local, meaning it runs on the studio's own machines, or it is a cloud
API. The router's list of local providers is `ollama`; every other provider is treated as
cloud.

| Provider | Base URL | Key |
| :--- | :--- | :--- |
| `ollama` | `http://127.0.0.1:11434/v1` | none |
| `openrouter` | `https://openrouter.ai/api/v1` | the `OPENROUTER_API_KEY` environment variable |

Both are called through the OpenAI chat-completions API. A key is read from the environment
only when a request is made, and the host does not keep it in config or session state. A provider that
`agents.json` names and the catalog has no settings for is an error when the model catalog is
built, not at the first call. The orchestrator builds the catalog as it starts, so it refuses
to start on such a file.

## Escalation triggers

A turn starts on `primary_llm`. Sidecar errors during the event are counted, and when a
condition below is first met its token fires. If the agent lists that token in `escalate_on`,
the rest of the event runs on `escalation_llm`. A token fires at most once per event.

| Token | Fires when |
| :--- | :--- |
| `dcc_scene_error_twice` | The sidecar has answered `-32001` twice in this event. |
| `validation_retry_exceeded` | The sidecar has answered `-32002` twice in this event. |
| `vram_oom` | The sidecar answers `-32007`. |
| `dependency_missing` | The sidecar answers `-32008`. |
| `missing_aov_a2a` | An error's `data.detail` is `MISSING_AOV`. |
| `a2a_negotiation` | The event arrived with `routing.mode: "a2a_task"`. Known at the start, so the turn begins on the escalation model. |

Each escalation that goes ahead writes an `llm_escalation` line to the
[audit log](security.md#audit-log) with the agent, the trigger and the model. The codes are
explained in [Error codes](error-codes.md).

The shipped agents escalate on different things: the USD agent on repeated validation
failures, the Houdini and Blender agents on repeated scene errors (those three also on an
incoming A2A task), the Nuke agent on a missing AOV and on repeated scene errors, and the
ComfyUI agent on out-of-memory and missing dependencies.

## Ceilings

| Key | Effect |
| :--- | :--- |
| `max_turns_per_event` | The turn limit (`maxTurns`) the session is given before each event runs. |
| `max_tokens_per_turn` | The most output tokens one model request may ask for. A request that asks for more is lowered to it, and one that names no cap gets it. |

An event whose turn ends without an answer is a failed turn: the dispatcher retries it with
backoff and dead-letters it at `max_attempts`.

## The local-only rule

An event is local-only when any of these holds:

- `governance.routing_policy` is `local_only`.
- `governance.content_flags` is not empty.
- [The shot's record](#the-shots-record) has a content flag, or does not say which flags apply.
- [Its session](#a-restricted-event-restricts-its-session) has had an event that was local-only by
  one of the first two.

The second case overrides the first field, and the last two override both. An envelope with a content flag and
`allow_cloud_escalation` is valid on the wire, and the router and the host compute the
effective policy with one shared function (`effectiveRoutingPolicy` in TypeScript,
`effective_routing_policy` in Python) that returns `local_only` whenever any flag is set.

For a local-only event the rule is enforced in two places.

**When a route is chosen.** The escalation tier is blocked whatever its provider, and so is
any model whose provider is not local. The router falls back to `local_fallback_llm` and
writes a `cloud_escalation_blocked` audit line at level `warn`. Its `data` holds:

| Key | Value |
| :--- | :--- |
| `agent` | The agent's name. |
| `tier` | The tier that was asked for. |
| `trigger` | The trigger that asked for it, or `null`. |
| `requested` | The blocked model, as `provider/model`. |
| `routed_to` | The fallback model, or `null` when there is none to use. |
| `content_flags` | The event's flags, its shot record's and its session's together. |
| `shot_record` | Why the shot's record does not say which flags apply, such as `shows://TEST_SHOW/sq010/sh010/shot.json is not there`. Left out when it does say. |
| `session_restricted_by` | The `event_id` of the earlier event that restricted the session. Left out when none did. |

If `local_fallback_llm` is not a local model either, there is nothing safe to route to. The
router throws, and the turn fails instead of using a cloud model.

**When a request is about to leave.** Before a non-local provider is handed a request, the host
checks the event in hand again and reads the shot's record again. For a local-only event the
request is refused, and a `cloud_escalation_blocked` line is written at level `error` with
`stage: "request"`, `agent`, `requested`, `content_flags`, `shot_record` and
`session_restricted_by`. The turn fails and
its retry is routed afresh. This is the last line of defence: it holds even if a route was set
wrongly earlier, or if a person flags the shot while the event runs.

The consequence for a studio: a flag in the shot's `shot.json` is enough to keep its turns on
local models, whoever starts them and whatever the recipe says. A
model request for that shot to any provider outside the local list is refused before it is
sent, and each refusal is an audit line.

!!! note "Planned"
    Two parts of the design are not wired yet. The spec has a local-only event whose local
    retries are exhausted pause at the [approval gate](approvals.md); today it fails and goes
    the way of any failed turn. And the router has a route for visual checks that only ever
    returns `local_vlm`, but no agent tool runs a visual check yet, so no frame is sent to any
    vision model.

## Where the flags come from

Content flags are open lowercase tokens (`^[a-z0-9_]+$`), not a fixed list. The spec's examples
are `nudity`, `gore` and `talent_nda`. They are set where the work is defined:

- A [recipe](recipes.md) sets `routing_policy` and `content_flags` in its `governance` block,
  and `bjorn run` copies them into the envelope.
- A [schedule](schedules.md) target may set `routing_policy` and `content_flags` for one shot.
  When the schedule runs a recipe, the two join: `local_only` from either side wins, and the
  flags are both lists together.
- The shot's record, below, holds the flags of the shot itself.
- An approval request carries the flags of the event it belongs to and the shot record's. A
  [tool's own request](approvals.md#a-tools-own-request) carries the shot record's and is
  always routed `local_only`.

### The shot's record

`shows://<show>/<sequence>/<shot>/shot.json` is the
[shot record](contracts.md#schema-files), a file in the shot's folder. The orchestrator adds its
`content_flags` to those of every event of the shot. They only ever add: nothing in the record
loosens what an envelope says.

| The record | The shot's runs |
| :--- | :--- |
| `"content_flags": ["gore"]` | Local only, with the flag. |
| `"content_flags": []` | As the envelope says: a person's word that no flag applies. |
| No `content_flags` in it | Local only. Nobody has said. |
| Not there, unreadable, not valid, or another shot's | Local only. Nobody has said. |

!!! warning "A shot needs a record before it can use a cloud model"
    A shot without a `shot.json` runs on local models only. To let its agents escalate to a
    cloud model, a person who knows that no flag applies writes one that says so. The least it
    can hold:

    ```json
    {
      "show": "TEST_SHOW",
      "sequence": "sq010",
      "shot": "sh010",
      "frames": [1001, 1024],
      "fps": 24,
      "size": [1920, 1080],
      "content_flags": []
    }
    ```

`tools/shot/shot_create.py` writes the record when it makes a shot from the show's template:

```bash
uv run python tools/shot/shot_create.py --show-root <show root> --shot sh010 --blender <blender>
```

It takes the shot's facts from `<show root>/bjornio/facts/sh010.facts.json`, the file BjornIO
writes of a client's delivery, or from its own flags where there is no such file (`--help` lists
them). Where nobody has said which content flags apply, it leaves `content_flags` out and says so.
It makes a shot once: facts that change later do not reach the record by themselves. Run again, it
changes nothing and lists where the two differ.

The file is read again each time it matters: when a model is chosen, before each request to a
cloud model, when an approval is asked for and when an export is handed on. An edit needs no
restart. It is found through [`path_map.json`](configuration.md#path_mapjson).

### A restricted event restricts its session

A session keeps one transcript and one scene for all its events. So once it has taken up an
event whose own envelope has a content flag or is `local_only`, every later event of that
session is local-only too, with the first one's flags. This holds for good:

- A restart of the orchestrator does not end it.
- [Context compaction](sessions-and-dispatch.md#context-compaction) does not end it. The event's
  record stays in the summary, and what it made is in the scene the next event inspects.
- No command lifts it, and neither does `"content_flags": []` in the shot's record.

Approval requests and handoffs of the later events are restricted with them: a preview or an
export may show the restricted event's work.

A decision on an approval request counts only by what it adds to the request. One that brings a
flag the request did not have restricts the session, whether it approves or rejects.

An agent has one session per shot unless you name another, so one such event keeps that agent
on local models for that shot. To use a cloud model again, start a new session with
[`bjorn run --session <id>`](bjorn-cli.md#bjorn-run). Its transcript is empty. A handoff
always goes to the next agent's own session, so there is no such choice for one.

A new session is no clean way out for the scene itself. On the same workfile it opens the same
saved scene, so a cloud model may see what the restricted event built there. What keeps the
scene on local models is the flag in the shot's `shot.json`.

What the shot's record says is not kept on the session. When a person clears a flag there, or
writes the record that was missing, the sessions that only the record kept local may use a
cloud model again. One case stays: a handoff made while the shot had no valid record is
`local_only`, and restricts the next agent's session for good.

The record that counts is the one of the event's own shot, so a session takes events of one
shot only. An event of another shot that names the session is
[refused](sessions-and-dispatch.md#the-pi-durable-host): otherwise it would send the
session's transcript to a cloud model by its own shot's record. Two shots whose names join to
the same default session id (`a_b/c/d` and `a/b_c/d`) meet this too: give the second one
another id with `--session`.

!!! warning "Write the shot's record first, and flag the shot, not one event"
    The restriction follows the session, not the files. Another session that opens a workfile
    or an export of the restricted one is not restricted by it. A flag in `shot.json` covers
    every event and every session of the shot, and a record that is there before the first run
    keeps a handoff from restricting a session for want of one.

## What else a flag changes

A flag also keeps preview media away from outside services. The message built for an external
webhook about an approval carries no `preview_uri` when the request has any content flag or
its envelope is `local_only`, and its text says to review locally instead. The request has the
flags of the shot's record and of its session too, so a shot nobody has spoken for keeps its
previews in. See
[Approvals](approvals.md).
