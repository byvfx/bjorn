# Model routing and content flags

Which model an agent's turn runs on, when it escalates to a bigger one, the two ceilings on a
turn, and the hard rule that keeps a content-flagged or `local_only` shot off cloud models. The
config is
[`agents.json`](https://github.com/byvfx/bjorn/blob/main/packages/orchestrator/config/agents.json)
and the code is
[`llm_routing.ts`](https://github.com/byvfx/bjorn/blob/main/packages/orchestrator/src/llm_routing.ts)
and
[`llm_models.ts`](https://github.com/byvfx/bjorn/blob/main/packages/orchestrator/src/llm_models.ts).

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

An event is local-only when either of these holds:

- `governance.routing_policy` is `local_only`.
- `governance.content_flags` is not empty.

The second case overrides the first field. An envelope with a content flag and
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
| `content_flags` | The event's flags. |

If `local_fallback_llm` is not a local model either, there is nothing safe to route to. The
router throws, and the turn fails instead of using a cloud model.

**When a request is about to leave.** Just before every provider request, the host checks the
event in hand again. A request to a non-local provider for a local-only event is refused, and
a `cloud_escalation_blocked` line is written at level `error` with `stage: "request"`.
This is the last line of defence: it holds even if a route was set wrongly earlier.

The consequence for a studio: tagging a shot is enough to keep its turns on local models. A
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
  and `harness run` copies them into the envelope.
- A [schedule](schedules.md) target may set `routing_policy` and `content_flags` for one shot.
  When the schedule runs a recipe, the two join: `local_only` from either side wins, and the
  flags are both lists together.
- An approval request repeats the flags of the event it belongs to. A
  [tool's own request](approvals.md#a-tools-own-request) carries the flags of the shot record
  (`shot.json`) and is always routed `local_only`.

## What else a flag changes

A flag also keeps preview media away from outside services. The message built for an external
webhook about an approval carries no `preview_uri` when the request has any content flag or
its envelope is `local_only`, and its text says to review locally instead. See
[Approvals](approvals.md).
