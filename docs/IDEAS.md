# Ideas for later

Ideas the user wants kept, not built. The user's word (2026-12-12): "we stay the course ship
Bjorn to a good production testing point then we can branch off from there to do all these
ideas". Nothing here is decided: each becomes a decision row in
`docs/ARCHITECTURE_SPEC.md` section 10, agreed with the user, before any code. An idea whose
case is speed, tokens or cost is measured on real runs first (the user: "1000% measure
first").

## Code mode: the model writes one script that calls the scene tools

- **What:** pi's code mode (`@earendil-works/pi-durable/codemode`, with the sandbox
  `@earendil-works/pi-codemode`; both are in `node_modules` at 1.8.0 already, as
  dependencies of what Bjorn uses). The model is offered one tool and writes JavaScript
  that calls the scene tools; only what the script prints goes back to the model. The
  sandbox (QuickJS) has no files, network, timers or process. Each call in a script is a
  nested tool call, and a script survives a restart.
- **Measured (2026-12-12)** on 25 events of the live runs of 12-10 and 12-11, all on
  DeepSeek through OpenRouter, none on a local model: 6.2 model requests and 6.2 tool
  calls per event; about 31,600 input tokens per event summed over its requests, where
  the conversation read once is about 5,800 (read 5.5 times over; 47% of the input came
  from the provider's cache); all tool results of an event together about 280 tokens;
  16.6 s waiting on the model per event and 0.1 s inside the tools.
- **What that says:** the cost is the number of requests, not the tool results. At 3
  requests per event the input would be about half, at 2 about a third (arithmetic on
  these runs, not a test; code mode's own prompt section is not counted). The steps of a
  typical event (inspect, validate, dry run of v001, of v002, export) are a script: 7 of
  the 17 tool errors were dry runs finding a version taken.
- **Open before a decision:** `models.*` in scripts must be off (`models: false`), or a
  script could reach a cloud model past the local-only lock; what a script does while an
  export waits on approval; whether the host's checks, approvals and audit lines hold per
  nested call (to be run, not read); whether a small local model writes working scripts
  (a trial on a local model, with and without).

## A session's history grows with every event

- **Measured in the same runs:** the first request of an event was about 2,700 tokens for
  a session's first event, 5,500 for its second and 7,200 for its third. Every later
  request of the event carries that too. On a long-running shot this outgrows the rest,
  and code mode does not touch it.
- **Open:** what an agent needs of earlier events (a summary, the scene's state, nothing).

## Plan on a strong model, execute on a cheap local one

- **What:** the first request of an event goes to a strong model, which plans; the rest
  go to a local one. From pi's virtual models (a model name that picks a physical model
  per request; in pi's coding agent only, not in `pi-ai` or `pi-durable`), whose example
  router does this with one switch and one lost prompt cache.
- **Where it would live:** in Bjorn's own routing (`llm_routing.ts`, spec 5.6), which
  holds the local-only lock; not in a virtual model. A change to the spec's tiers.
- **The user (2026-12-12):** "Let's explore this later."

## One place to talk to the harness: a chat over the `harness` command

For after Phase 4 (the user, 2026-12-14). The user's words: "less surfaces the better unless
it adds value", and "honestly how pi works would be good": a command line where you pick a
model, chat with it and give it instructions, and a desktop app later.

- **What:** one front agent that has no DCC. Its tools are the commands that exist
  (`harness recipes`, `run`, `where`, `workers status`, the audit log, with `--json` and
  `--via`), which the cockpit already drives. It sends events through the same door as
  everything else and never talks to a sidecar, so the approvals, the audit log, the
  idempotency keys and the rules the workers enforce hold without new code.
- **In place of a panel per DCC.** The Blender cockpit stays as it is: it knows the open
  file and warns on unsaved changes, which a chat cannot. Nuke, Houdini and ComfyUI get no
  panel.
- **Not MCP in the middle.** The agents reach the DCCs by the sidecar protocol (spec 6),
  whose server holds what MCP does not define: one mutation at a time, idempotency,
  checkpoints and rollback, timeouts, the path jail, write-once publishing. MCP could be
  the front: the `harness` commands offered as an MCP server, so that any client (pi, a
  desktop app) lists recipes, sends work and reads status. Not designed.
- **Stages, each a decision of its own:**
  1. *Ask.* Read only: "what happened on sh000 last night, and why did it fail?", answered
     from the audit log, and a refusal explained (`UNAPPLIED_TRANSFORM` on `hero`: apply
     the scale, save, send again).
  2. *Send.* It picks a recipe and fills its parameters. Fits the wire as it is.
  3. *Instruct.* A sentence becomes an agent's task. A new producer of events: a decision
     row first.
  4. *Draft.* It writes a recipe's YAML for a TD to review; nothing unreviewed is run.
  5. *The desktop app.* Its case is pictures, which a terminal cannot show: review and
     approve with a preview (`preview_uri`, which no recipe fills today), the chat beside.
- **What it must not become:**
  - a way to approve: the chat draws the question and a person's keystroke answers it; the
    model has no tool for it, or it approves its own publish;
  - a way past the local-only lock: it reads shot names, paths and audit lines, so it
    follows the routing of spec 5.6 as the agents do;
  - a second "orchestrator": that word is the per-shot process. It needs a name of its own.
- **Needed first, whatever the surface:** the audit log's gaps (no line says an event is
  done, which objects failed a validation, or that a call was an export), so that the chat
  can send, return, and say when the work lands; an event is about 6 model requests and
  17 s of waiting on the model, and the chat adds its own. And something that starts a
  shot's orchestrator: today a person does (ADR-026, one process per shot).
- **To measure before a design:** on SYNTH, whether a model picks the right recipe and
  parameters from a sentence, and in how many requests; what a chat's requests add to an
  event's cost.
- **To check, not remembered:** what pi's coding agent gives at the version pinned (the
  model picker, sessions, tools of our own, a mode another program can embed), against
  writing the loop on `pi-ai`.

## A box in the panel to type what you want

Would be replaced by the chat above, if that is built.

- **What:** the artist types a sentence in the cockpit and a tiny local model picks the
  recipe and fills its parameters. Candidate: Cactus Compute's Needle (single-shot
  function calling, tens of megabytes, `cactus-needle` on pip). Not fit to be an agent's
  model: one request in, one set of calls out.
- **Open:** whether it picks Bjorn's recipes right (a trial outside the repo); which
  version and licence (the sources read on 2026-12-12 disagree); how Blender's Python
  gets the package.

## Elsewhere

- The `harness` command named after the product: HANDOFF.md, "For later".
- Ingest, shot creation and show setup: ADR-036.
