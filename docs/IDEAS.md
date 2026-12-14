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

### What else exists (searched 2026-12-14)

Four web searches, one product page and two talk abstracts read; the two GitHub READMEs
and both ACM texts were not (ACM's pages sit behind a bot check). Vendors' own words, none
tried. Search again before a design: this moves fast.

- **Talking to a DCC is common.** Blender ships an MCP server, Houdini 22 adds MCP, and
  open-source gateways put many DCCs behind one (`dcc-mcp/dcc-mcp-core`, by its title
  routing to "live host instances"; `sideshowroberto/vfx-agent-toolkit`, Claude Code
  plugins for Nuke, Houdini, Blender, ComfyUI, Maya, Unreal). Not where Bjorn competes.
- **Foundry Griptape** (<https://www.foundry.com/insights/pipeline-workflows/what-griptape-ai-orchestration-vfx>):
  shipping and paid, AI models and agents in VFX workflows, a node graph, workflows as
  Nuke Gizmos, Mari and Katana hooks. Its page says nothing of unattended runs, rollback,
  approval gates or enforced rules. The one to try by hand before a front end is designed.
- **Autodesk**: an Autodesk University 2026 class on a natural-language layer over Flow
  Production Tracking, Maya and Flame. Not read.
- **Symbiote, DigiPro 2026** (<https://digiproconf.org/program/program-8/>,
  doi 10.1145/3819990.3820032): agents check that a shot is ready to go from Layout to
  Animation (task state, versions, scene integrity, renders, the storyboard) in about 27 s
  and ten cents, where a shots team takes 30 minutes. Studio conventions by retrieval, DCC
  operations on the artist's workstation through a proxy that keeps credentials and
  footage local, a pass/fail report with cited evidence; the same architecture did client
  turnover ingest and asset finding. From a search summary only, not the abstract: about
  70% of production-acceptable out of the box, and writes gated by role.
- **Ubisoft, DigiPro 2026** (<https://digiproconf.org/program/program-4/>,
  doi 10.1145/3819990.3820033): briefs and meeting transcripts become an asset casting
  list with previz images (N8N and ComfyUI); a search over 30k indexed USD assets, each
  embedded from six viewpoints, answers in under a second; an agent on Blender over MCP
  fills a scene by direction. For prototyping and placeholders. By 3DVF's account, they
  say it stands on asset indexing, metadata and the USD infrastructure under it.
- **Not found:** hidden per-shot DCCs run unattended with checkpoints and rollback, rules
  the worker enforces, write-once publishing and handoffs between agents, behind one
  front. That part is still Bjorn's.

Taken from these, none decided:

- **MCP as the front weighs more than it did:** with the vendors on it, the `harness`
  commands as an MCP server let a studio use the client it has, before any chat of ours.
- **A readiness check as a recipe:** between two agents, ending in a report and not a
  publish. Bjorn's handoff fires only on an export today.
- **Cited evidence:** an answer of the chat names the audit line or the file it rests on.
- **A show's conventions as something agents read:** today they are a recipe's text and
  the workers' rules.
- **Finding assets:** a read tool over an index of the show's published files. Bjorn has
  no notion of an asset library; it meets the shot record of ADR-036.
- **A brief into a proposed list a person approves:** the shape ADR-036 gives ingest.
- **Pictures early:** a ComfyUI preview beside a proposal, which is also what the desktop
  app is for.

### An optional MCP layer on top (the user, 2026-12-14)

The user, asking as a production artist how they would work with Bjorn at all: "to really
make this a complete package we will need a mcp contoller layer on top could be optional.
user can bring in thier own mcps etc like pi or we can come up with some thing more
effiecient". What was said back, none of it decided:

- **Two things under one name.** Bjorn offered *as* an MCP server (the front, above), and
  a user's own MCP servers plugged *into* Bjorn. The first is safe as it stands; the
  second depends on where it plugs in.
- **The front, optional by construction.** A handful of tools over the commands that
  exist (`recipes`, `run`, `where`, `workers status`, the activity from the audit log).
  The command line and the cockpit work without it, and it sends work through the same
  door, so nothing new is needed for approvals, the audit log or the workers' rules.
- **Where a user's own MCP may plug in:**
  - *Into the front agent: yes.* A tracker, an asset search, a studio wiki: what helps it
    pick a recipe and fill its parameters. It reads shot names and paths, so it follows
    the local-only lock (spec 5.6) with those tools too: a tool that sends data out is a
    way past it.
  - *Behind a worker: yes.* A vendor's MCP server (Houdini 22's, Blender's) wrapped
    behind the sidecar protocol, the worker still holding the lock, the checkpoint and
    the jail. `docs-site/how-it-compares.md` says as much already.
  - *Into a DCC agent's own tools: no.* An agent has four tools and every guarantee
    hangs on that. A fifth from outside changes a scene with no checkpoint, writes
    outside the jail, leaves no audit line and has no idempotency key.
- **"Something more efficient" is mostly there:** the `harness` command with `--json`,
  which the cockpit drives. An agent with a shell uses it with no tool schemas in every
  request. So one core, the command, and MCP a thin adapter over it; not a third
  protocol. That pi's coding agent leaves MCP out for this reason is from memory: check
  it at the version pinned, as above.
- **To measure before a design:** what tool definitions add to each request of a chat
  with the adapter, and with a user's servers beside it. On the live runs an event's cost
  was its number of requests, not its tool results; the chat's own requests come on top.
- **Unchanged:** no tool to approve, the stages above, what is needed first (the audit
  log's gaps, something that starts a shot's orchestrator), and after Phase 4. The
  smallest slice is stages 1 and 2 (ask, send), which fit the wire as it is.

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
