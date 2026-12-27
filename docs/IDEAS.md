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

## One place to talk to the harness: a chat over the `bjorn` command

For after Phase 4 (the user, 2026-12-14). The user's words: "less surfaces the better unless
it adds value", and "honestly how pi works would be good": a command line where you pick a
model, chat with it and give it instructions, and a desktop app later.

- **What:** one front agent that has no DCC. Its tools are the commands that exist
  (`bjorn recipes`, `run`, `where`, `workers status`, the audit log, with `--json` and
  `--via`), which the cockpit already drives. It sends events through the same door as
  everything else and never talks to a sidecar, so the approvals, the audit log, the
  idempotency keys and the rules the workers enforce hold without new code.
- **In place of a panel per DCC.** The Blender cockpit stays as it is: it knows the open
  file and warns on unsaved changes, which a chat cannot. Nuke, Houdini and ComfyUI get no
  panel.
- **Not MCP in the middle.** The agents reach the DCCs by the sidecar protocol (spec 6),
  whose server holds what MCP does not define: one mutation at a time, idempotency,
  checkpoints and rollback, timeouts, the path jail, write-once publishing. MCP could be
  the front: the `bjorn` commands offered as an MCP server, so that any client (pi, a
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
     approve with a preview (`preview_uri`, which a request carries since 12-18 where the
     event rendered one: the Nuke comp's does), the chat beside.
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

- **MCP as the front weighs more than it did:** with the vendors on it, the `bjorn`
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
- **"Something more efficient" is mostly there:** the `bjorn` command with `--json`,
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

## AI ingest for editorial

The user, 2026-12-14: "i want to get down an ai ingestion for editorial as well, that is
always a headache". A case of the ingest of ADR-036 (spec 6.11), which names an edit as one
of the things that arrive and leaves open how it is read. The rest of this section is a
first shape to argue with, not the user's and not decided.

- **The biggest issue, in the user's words (2026-12-14):** "Client sends files to vendor, the
  name is very different and could be messy, vendor ingests the plates / assets. The vendor
  has to rename for their pipe line then send it back with their deliverables. The issue
  here is that is really hard to programming inconsistent things."
- **So the names are the first slice, both ways** (a suggestion, not decided). *In:* a model
  reads the client's names and the email that came with them, and proposes for each file a
  shot, a kind and a version, or a question; a person approves; code copies and renames. The
  record keeps the client's own name and the file's hash beside ours. *Out:* with that
  record the way back is a lookup and a naming template, so it is code. A model is needed at
  most once per client, to turn their delivery spec into the template, which a person checks.
- **The costly mistake is a wrong answer given as sure**, not a question too many: score that
  apart. Code can catch part of it: a file nobody accounted for, two files on one name, a
  frame count, rate or resolution that does not fit the shot.
- **What:** a turnover arrives from editorial (an edit list, a reference movie, plates,
  sometimes a count sheet or notes) and an agent works out what it says of the show: which
  shots are new, which changed, which went, and what is missing. The second turnover is the
  harder one: the same shots with other handles, a retime, a new order.
- **What is code and what is a model's.** Reading the edit list, the timecode arithmetic and
  the difference between two cuts are exact, so they are code. A model gets what has no rule:
  which plate a badly named clip is, what a note in a comment or a count sheet asks for,
  which of two readings is the likely one. It says which file or line each answer rests on,
  and says when it does not know.
- **What comes out:** the manifest of ADR-036, per shot: the plate, the source and record
  ranges, handles, frame rate, retimes and repositions, what changed since the last
  turnover, and a list of questions to send back to editorial. A person approves it, and a
  step with no model applies it.
- **Where the headaches are likely to be** (to be corrected by the user from real
  turnovers): clip and reel names that match no plate; frame rates that do not agree;
  handles missing or short; retimes and speed ramps an edit list only half describes;
  stacked clips and temp comps; a reference movie that disagrees with the list; a new cut
  that says nothing of what changed.
- **Local by default.** Spec 6.11 already runs an ingest on local models unless the person
  starting it says the delivery is clear, so it depends on a local model that can do this.
  See the trial of 2026-12-14 below.
- **Needed first:** shot creation and the shot record, which ADR-036 puts before ingest; a
  session whose target is a show.
- **To check, not remembered:** what OpenTimelineIO reads of EDL, FCP XML and AAF at its
  current version and what it drops (retimes, effects, markers); what the `resolve` worker's
  conform (spec 6.10) gives already.
- **To measure before a design:** two or three real turnovers the user is free to use, with
  the right answer written down by hand. How much does code alone get right? Only what is
  left is the model's job.

**BjornIO** (user, 2026-12-14: "Let's take what prism is doing make our own"; the name is
the user's): a first trial of the names, both ways, outside this repository in
`C:\bjornio`. Its features follow Prism's IO Tools' public documentation, none of its
code: that plugin is part of Prism's paid plan. Beyond it: the client's names and each file's
hash in a record, the count sheet, a check of the delivery as a whole, and a model for what
code leaves open. It is no part of Bjorn until ADR-036's order says so; the user expects it to
become one (2026-12-14).

**Tried on real names (2026-12-15).** Tears of Steel's published file lists (CC BY 3.0, Blender
Foundation, mango.blender.org): 177,504 files, and 79 shots whose full-size frames still hold
the camera clip they came from, which is an answer key. The count sheets and emails of the
test are invented. Scripts in `C:\BjornLive\open_data\tears_of_steel`. What it showed:

- **Invented names had flattered both the code and Gemma.** The code made 11,883 rows of the
  delivery (frames named by a number alone); it is 624 now. Gemma, sure of itself, placed 33
  of 73 camera rolls that nothing said the shot of (reel `C012` became shot `0120`), and read
  a neighbour's line of the count sheet for 11.
- **So a model's answer needs something to stand on,** checked by code: the file's own name,
  its own line on the sheet, or a sentence of the notes that speaks of it and does not name
  another shot. With that: 0 wrong in both. From five emails that each told of 20 rolls in
  passing, Gemma placed 52 of 100, asked about the other 48, and got none wrong. The rules
  were written on this data, so another show is the real test.
- **One roll can feed two shots** (six do here): a question, never a pick.

**Joined to Bjorn by hand (2026-12-15).** An invented delivery (24 plain EXR frames and an
email) went through BjornIO into `SYNTH/s000/sh000`, one ComfyUI plate run on `gemma4:12b`
made a plate from it, and BjornIO sent that back as `S001_0010_BYV_aiplate_v01.exr`. One run,
scripts in `C:\BjornLive\bjorn_link`. Nothing in Bjorn's code was changed. What was filled in by
hand is what a shot record has to hold, or what a link has to do:

- **What kind of picture the plate is.** The shot's workflow asks for Blender's
  `ViewLayer.Combined`; a client's plate has no such layer, so the run was refused
  (`LAYER_NOT_FOUND`) and published nothing. It took a second workflow file without the layer.
- **The plate's colour space.** Nobody said it: the worker took the config's `scene_linear`,
  which was right only because the plate was made so. Ingest should ask when nothing says.
- **Resolution and frame range,** typed into the command. The recipe makes one frame of the 24,
  and the published name has no frame number.
- **Which plate a result came from.** Bjorn's snapshot beside the result has the plate's path
  and sha256; BjornIO's record of what was sent does not read it, so a trace of the client's
  clip does not reach the delivery by itself.
- **A fault of Bjorn's it showed:** after the refusal Gemma went round in circles until its
  answer was cut off at the token limit (`stopReason: length`), and the event was counted as
  done with nothing published. The host never looks at the stop reason.

### How it is done today (searched 2026-12-14 by an agent)

Pages were read through a fetch tool that summarises, and Netflix's only as search snippets:
check the wording before quoting. What it changes in the shape above:

- **Evidence before the model.** Reel or tape name plus source timecode finds the *footage*;
  a cut list or count sheet says which *shot*. EXR and MOV can carry both
  (<https://openexr.com/en/latest/StandardAttributes.html>), but they go missing in practice.
  So code reads headers, edit list and sheet first, and the model gets what is left and what
  disagrees.
- **Not read once.** Plates are pulled again, shots renumbered, cuts changed. Each delivery
  is compared with the last, and a shot keeps its other names with dates.
- **The way back is more than a lookup.** The shot's name comes from the record; the client's
  task, vendor code, own version count, manifest and resubmit rule come from their spec.
- **Check the set, not only each file:** two files claiming one shot, the count sheet's
  total, frame ranges, handles. One producer's account of a feature with five vendors: the
  first automatic match had 99 new shots claiming 42 listed ones
  (<https://thevfxsupervisor.com/projects/feature-vfx-shot-pipeline/>, a single source).
- **A plate's version and its number differ:** in Netflix's rules a longer tail raises the
  version, a new foreground element the plate number (snippet only).
- **What exists:** Prism's IO Tools is closest (extraction by pattern, an editable table, the
  client's templates, a delivery sheet:
  <https://prism-pipeline.com/docs/latest/plugins/io-tools/>); Flow's Import Cut labels shots
  new, omitted, changed or needing a rescan. Try both by hand before a design. No product was
  found that reads a messy delivery with a model, from a few searches only.
- **OpenTimelineIO** (its feature matrix): EDL gives one video track; FCP 7 XML loses linear
  retimes; none of EDL, XML and AAF gives variable retimes or effects. Whether a loss is
  reported is to be tested.

## A box in the panel to type what you want

Would be replaced by the chat above, if that is built.

- **What:** the artist types a sentence in the cockpit and a tiny local model picks the
  recipe and fills its parameters. Candidate: Cactus Compute's Needle (single-shot
  function calling, tens of megabytes, `cactus-needle` on pip). Not fit to be an agent's
  model: one request in, one set of calls out.
- **Measured (2026-12-14, `C:\BjornLive\needle`): not Needle as it comes.** Needle 3
  (`cactus-compute` 4.3.1 on pip, Apache 2.0) on 12 sentences over 7 stand-in tools, one try
  each: 3 exactly right, 2 more with the shot's name lowercased, 7 wrong, and it fills in a
  shot that was not given. The same sentences on Ollama: `qwen3.5:4b` 11, `qwen3.5:9b` 12,
  `gemma4:12b` 12 (reasoning on; off, 11 each, one of the 4B's misses a capital letter).
  The tools were not Bjorn's real recipes.
- **Open:** whether a small model picks Bjorn's recipes right; whether a sentence is worth a
  model at all beside the cockpit's buttons.

## Local models as the agents' models

- **Measured (2026-12-14, `C:\BjornLive\screen`).** Four decisions of a recorded ComfyUI
  plate run replayed, three tries each, with the real prompt and tool schemas and nothing
  executed. `gemma4:12b` led: with reasoning off 12 of 12, on 10 of 12. `qwen3.5:9b` never got
  the `queue_workflow` call right and `qwen3.5:4b` once in six tries.
- **The recipe's wording mattered more than reasoning.** Gemma's usual fault was `nodes/4`
  for the id `4`. With one worked example of an id ("the node listed as nodes/12 has the id
  "12""), that call had no wrong answers in 20 tries with reasoning on and none in 20 with it
  off (2 and 4 of them asked for a dry run first); as the recipe is worded today, 10 and 2
  were wrong. The recipe is not changed yet.
- **Memory on the 12 GB laptop GPU:** Gemma with a 16k context holds about 9.4 GB; the SDXL
  run took 6.8 GB. They do not fit together, and a whole real run
  still went through: 7 requests, nothing refused, 112 s with the start-up, the same file as
  Haiku's, peak 11.5 GB.
- **The batteries of 2026-12-14 and 15** (invented data; scripts and raw results in
  `C:\BjornLive\screen`). Real plate runs published: Gemma 9 of 9, Qwen 9B 4 of 4, Qwen 4B 2
  of 4. Files of four messy deliveries read right, reasoning off, of 140 (wrong but sure):
  Gemma 131 (9), Haiku 5.5 130 (5), DeepSeek V4.1 Flash 130 (6), Qwen 9B 86 (29), Qwen 4B 57
  (59). Comparing two cuts, of 5: Haiku 5, DeepSeek 2, the local ones 0. Reasoning on made the
  local ones worse at reading deliveries, often with no answer inside the 4,096-token limit.
- **Plain rules work on Gemma:** 18 messages as an artist types them, three times each, went
  from 45 of 54 right with 9 unsafe acts to 54 of 54 with seven rules in the prompt.
- **Two prompt boxes with one title** (a positive and a negative prompt): Gemma wrote the
  prompt into the negative one in 13 of 16 simulated runs. The fix belongs in the worker or
  the workflow's `.bjorn.json` (say which box is which, or refuse), not in a better model.
- **The simulator is stricter than the real run:** with reasoning on, Gemma left out freeing
  the GPU in 33 of 40 simulated runs and in none of 9 real ones. Why is not known.
- **Open:** whether the new wording suits the cloud models; real plate runs with reasoning off;
  a way to turn reasoning off per model (the host sends no such setting today).

## Agents that improve themselves: a video to watch

- **What:** the user, 2026-12-17, to add later: "You Can Learn Self-Improving AI Agents In
  21 Min | Memory, Skills, Code, Model, Eval" (Sean's AI Stories),
  <https://youtu.be/Tx5XOjJhdQ8>. A general talk, not a technical one; read from its
  transcript on 2026-12-17.
- **What it says:** an agent improves in four places: memory (facts it keeps), skills
  (procedures written down from past sessions), code (it writes its own tools; pi is the
  example, which builds extensions for itself and loads them on reload) and the model
  (training). An eval decides whether each change stays: better, keep it; not, revert it.
  It says most harnesses have no such gate. A field suits this when it has a cheap score,
  mistakes that get caught, and work that repeats every day.
- **Where it meets Bjorn:** the score is there (the validation rules, a dry run, the
  checks before an export), the caught mistakes are there (an artist turning down an
  approval, or changing in their own Blender what an agent did, is a label), and shots
  repeat. What Bjorn has not got is the loop: nothing it learns from one event reaches
  the next, past the session's history. A skill or a memory an agent writes for itself
  would go through the same gate an export does, and be measured on real runs first.
  Its examples of agents going wrong (a deleted production database, an inbox deleted
  after being told to confirm) are the speaker's and not checked here.
- **Where such a memory would be kept:** the next section.

## Memory for the agents: Hindsight suggested as the backend, not a store of our own

- **The user (2026-12-26):** "not a requirement, but a heavy suggestion": someone who plans to
  use memory uses Hindsight as its backend, "to keep costs low", and because it "keeps notes
  on a per project level". "There's no sense in really making our own when something like
  that just exists."
- **So, when memory is built:** Bjorn writes no memory store. It is off unless configured, and
  Bjorn with none runs as it does today. With one configured, the host reaches it through one
  small interface (store, recall), so another backend can stand there; Hindsight is the one
  the docs recommend and the tests run against.
- **What Hindsight is** (<https://github.com/hindsightai/hindsight>, MIT; read from its README
  on 2026-12-26): an open-source memory server for agents. Three operations: retain (store),
  recall (search by meaning, by keyword, by its graph of entities and by time, together),
  reflect (a longer answer reasoned over what is stored). Memories live in banks, each a
  store of its own with nothing crossing between two. Self-hosted on PostgreSQL with pgvector
  (a Docker image, or `pip`); clients for Python, Node and Go, a REST API and an MCP server.
  Its LLM is set by the person running it and may be a local one (Ollama, LM Studio,
  llama.cpp, or any OpenAI-compatible endpoint).
- **Where it meets Bjorn:** "per project" is a bank per show as a first guess (a bank per
  agent within a show is the other); not decided. It is the store for the loop the section
  above says Bjorn has not got.
- **What must hold, whatever the backend:**
  - *Routing.* Storing a memory calls a model: retain has an LLM pull the facts out. So what
    a flagged or `local_only` session writes goes to a memory whose model is local, or is not
    written (spec 6.14 holds for the memory's model as for the agent's).
  - *Recalled text is data.* It goes into a session under the provenance header like
    everything else the host writes, and a memory an agent wrote for itself passes a gate
    before another agent reads it (the section above).
  - *Secrets.* What is stored goes through the `Redactor` first.
  - *The wire.* A key in `agents.json` that names a memory is a contract change: an ADR row
    first.
- **To measure before a design:** "costs low" is the case for it, so it is measured: the
  tokens a recall adds to each request against the requests it saves, the model calls retain
  makes, and the time a recall takes (seconds on a small machine, most of it the reranker,
  on the server the user runs for the coding agents of all their projects).
- **To check, not remembered:** the version to pin; whether recall and reflect call the LLM
  (the README does not say); which embedding model a default install uses; how it runs on
  Windows beside the orchestrator.

## Harness²: an optimizer for the harness that learns across tasks

- **What:** the user, 2026-12-18, "would this type of thing work well with bjorn i think
  it would": Harness² (Google Research, <https://github.com/google-research/harness2>,
  paper arXiv 2610.14224, Apache 2.0). Read from its README and source on 2026-12-18.
- **What it does:** keeps the model fixed and edits what is around it, in eight parts:
  system prompt, guardrails, memory, tool guidance, subagents, skills, scripts and plugins.
  On one task it proposes edits, runs the task again under each, and composes a better
  harness from how the runs differed, with no ground-truth score (Propose–Probe–Compose).
  Across tasks it keeps, per domain, every harness it adopted and an `EXPERIENCE.md` of why
  and what was learned, and the next task in the domain starts from them. Its README
  reports up to +11.5 points on WorkBuddy-Bench and +11.8 on LAB's partial pass rate, on
  GLM-5 and Gemini 3.5 Flash; not checked here.
- **Where it meets Bjorn:** it is the method of issue #15 (a Meta-Harness style trial on
  one agent, decided at the end of Phase 2), one step further. The library across tasks is
  the loop the section above says Bjorn has not got, and a domain is an agent (Blender
  layout, Nuke comp, ComfyUI plates). Bjorn has more signal than it assumes: the validation
  rules, dry runs and the checks before an export score a run, and an artist turning down
  an approval is a label.
- **What stands in the way:** #12 (traces per `trace_id`) and #13 (the scored eval set),
  as for #15. One step at `--k 1` runs the agent four times and the proposer three, and a
  run here is a DCC session. Its editable guardrails stay fixed here (path jail, write-once
  publish, `local_only` routing, the wire). Its proposer is a cloud model reading full
  traces, so only synthetic, unflagged shots. Its code is Python on Linux and drives
  OpenCode or Codex; ours is pi under a TypeScript orchestrator, and Nuke runs only on
  this Windows machine. Its `Substrate` protocol (`harness2/substrate/base.py`: materialise
  a harness, execute a task, read a trajectory, preflight) is small enough that a Bjorn one
  driving `bjorn run` against the mock or a DCC worker is worth costing before taking the
  method alone.

## Elsewhere

- The `bjorn` command named after the product: HANDOFF.md, "For later".
- Ingest, shot creation and show setup: ADR-036.
