# Bjorn handoff (current state, 2027-01-01)

This file is the **current state** between sessions: what is next, what is waiting on the user,
what is open, gotchas. A thing that is done leaves this file: its story is in
`docs/log/<YYYY-MM>.md` (`grep "^## " docs/log/*.md` lists every entry by date), its design in the
spec's section and ADR row, how to work on it in AGENTS.md. At the end of a session: change what
changed here, take out what is finished, then add a dated entry at the end of the log. Keep it
under 25 KB; it is read whole at the start of every session.

The VFX AI Agent Harness: one specialist agent per DCC, each driving a persistent sidecar over
JSON-RPC 2.0, coordinating over NATS JetStream. Repo `byvfx/bjorn` (public, AGPL-3.0-or-later since
12-30, MIT before; pull requests from collaborators only, "not open to collaboration at this
point", the user, 12-14).

## Where the build is

| Phase (spec section 9) | State |
| :-- | :-- |
| 0 contracts, 1 orchestrator, 2 USD and Blender, 3 ComfyUI | Done, on `main` |
| 4 Houdini, Nuke, Resolve | The Nuke worker and its comp recipe are on `main`. Next here: `houdini-worker` |
| 5 the five-worker chain | Not started |

**The demo comes first (user, 12-21: "Demo first"), ahead of `houdini-worker`.** `docs/DEMO.md` is
the plan and has each piece's detail: a client's delivery to a comped shot.

1. The comp: done. Real models' comps of `sh000` (two) and `sh010` (one) were approved and
   published.
2. The render: done, `C:\BjornLive\tools\render_shot.ps1`.
3. The delivery, `sh010` and its track: built, and the shot is comped (12-30): hero render `v002`,
   background `publish/plates/comfyui/v002` (`v001` is a wrong picture: do not comp with it), and
   `publish/comp/v001`, by Haiku 5.5 with `recipes/nuke_shot_comp_roto.yaml`. Its
   `roto_channel=forward.v` must be the script's `--roto`: the recipe does not compare them, #120.
4. **Next: the MCP front**, decided (ADR-050, spec 5.16, accepted 12-30). Two pull requests. The
   first is merged (#134): a `description` on a recipe's parameter (`recipe.v1`), `bjorn shot`,
   `bjorn activity`. The second is `bjorn mcp`,
   which calls `shotReport` and `activityReport` in process; the gate on the shot's record and
   leaving out sessions restricted for good are its own to add. Look at #133, #136 and #137 first:
   they are what `bjorn activity` gets wrong, and `bjorn mcp` would say the same. The demo also
   needs a render started by a `bjorn` command and a BjornIO scan started by BjornIO's own MCP
   server: neither is in ADR-050, neither is designed. Then rehearsing and recording it (`docs/DEMO.md`, 5).

After the demo, Phase 4's order: `houdini-worker` (ADR-043), ADR-045's two keys, the acceptance
test, then Resolve (ADR-035). For `houdini-worker`:

- **Ask the user for a heavy production scene when its pull request starts.** Their worry: "will
  have to really test some stuff". Spec 6.13 lists the tests owed: that scene, a simulation (its
  caches are not in the `.hip`), a bound on a session's checkpoints in scratch, a cook that meets
  the timeout.
- 6.13 also has what was measured of `hou`. Not measured: which licence `hython` holds, `pydantic`
  inside Houdini's Python.

**The course (user, 12-12):** "ship Bjorn to a good production testing point then we can branch off
from there to do all these ideas". The ideas are kept in Hindsight, not in this repository (user,
2027-01-01): a document each, titled "Idea: ...", and the page "Ideas for later". None is to be built
before the user says so; which run counts as that point is not named yet (#130). ADR-024 (BIF and Floki) waits for Phase 5; ADR-036's ingest, shot creation and show
setup is a direction, each part put to the user again when it is built.

## Waiting on the user

Decisions, each open until the user answers:

- **ADR-019 and ADR-023 are still marked proposed** (6.7 and 5.9: the wire and config details the
  contracts already follow), and so is **ADR-024**, with OQ-010 to answer before the first adapter.
  An ADR's row changes only on the user's word.
- **ADR-031's amendment** (12-09: after a rollback the worker keeps the workfile's name, a batch is
  made atomic by a copy, the added tokens) was merged with #29 and never said to be accepted.
- **ADR-037** (a workfile saved under a session is opened again) was written as accepted on "Yes, build
  both" (12-11); the user has not read its text.
- **ADR-047's page:** before or after the rest of the demo. The command is built, the page is not.
- **The tracking gate of ADR-048** is accepted and not built; the schema and the joining of its
  flags are.
- **The live config's model.** Haiku 5.5 and GPT-6 Luna did the ComfyUI run right for under a cent;
  `deepseek/deepseek-v4-pro` and `qwen/qwen4-35b-a3b` lose `patches` written after `input_plates`
  from their own tool call, cause unknown (log, 12-14). With it: a `queue_workflow` result names
  files and seeds, not the prompt or plates in effect, so a model that doubts its call runs it again
  (#127).
- **A crash after a mutation costs that mutation.** A respawn restores the newest checkpoint, the
  scene before the last mutation, and since ADR-032 a slow read that times out does it too. If that
  mutation published a file, the same export again answers `PUBLISH_IMMUTABLE`. A fix is an ADR: a
  copy after each mutation, at a second save each. Whether a replayed publish should be recognised
  is a question of its own (#125).
- **The replay policy:** a new shot's durables replay `VFX_EVENTS`' seven days, which dead-letters
  any non-envelope in it again, and nothing expires an event by `ttl_sec`. A start time for new
  durables, and expiry, are the user's call. (The docs' event bus page points here.)
- **OQ-013:** a second Resolve session on one machine: refused until told otherwise. Resolve also
  needs an acceptance criterion; section 9 has none for it.
- **OQ-008:** a code of its own for a cancelled call.
- **Audit lines that do not exist** (each an `AuditKind`, so a contract change): a published
  handoff; why a workfile was opened again; a tool call the host refused; a model request; and what
  the cockpit cannot say (which objects failed a validation, that a call was an export, that an
  event is done).
- **Names in a prompt:** the pinned block (`compaction.ts`) repeats the event's id and `auth_scope`
  unquoted, and a handoff puts the artifact's path, which an agent chose, in the next recipe's
  instructions.
- **Plates with camera info** the user may have, to take the lens and sensor from. The Meta drive's
  headers are not read: they are client work.
- **Things that can be deleted, on the user's word:** the old checkout on the `G:` share, the
  worktree `C:\bjornio-track`, merged branches on the remote, the copies of `tools/shot`'s scripts in
  `C:\BjornLive\tools`.

What the user decided and a session has to know:

- **A shot with no valid `shot.json` runs on local models only** (12-24), `SYNTH/s000/sh000` among
  them until a person writes one with `content_flags: []`; the live config's local fallback,
  `qwen3:14b`, is not installed in Ollama. A handoff made meanwhile is `local_only` and restricts
  the next agent's session for good ("For good, no lift"), so write the record before a shot's
  first run. A warning from `bjorn run` where it is missing is proposed in #126.
- `frames` includes the handles, `handles` says how many. `content_flags` left out means nobody has
  said, and is read as flagged. A tool's `suggested` sits beside `gate`, never in it: a gate is a
  person's.
- **A shot is made by `tools/shot/shot_create.py`** (12-28, a trial of ADR-036; `bjorn shot create` is
  not built) from the facts BjornIO writes, whose format is the shot record; BjornIO stays a
  repository of its own for now. A shot is made once: flags said in BjornIO afterwards go in its
  `shot.json` by hand (run again, the script lists the differences). The plate must be in
  `<sequence>/<shot>/in/plate`. A shot with more than one plate is tracked only with `-Plate`,
  `track_run.ps1` stops where nobody has said the content flags, and a track made before 12-28 is
  taken as one at 24 fps, so it comes into no layout at another rate.
- **Review cost is the user's biggest expense** (12-26): AGENTS.md, Checks, has the rounds' rule.
  OpenRouter refuses a run whose worst case (about $10) is more than the credit, though a run costs
  about $1.90. Open from reviews: https://github.com/byvfx/bjorn/issues/105. A size budget on a pull request
  before its first review is proposed in #128.
- **`run.py --slice` is on trial** (12-29, merged in #110): about half of Astra's cost on #95 and
  #96, finding about what a full look did (each lost one the full looks had); $0.41 and $0.43 a round
  on #110. A pull request whose long files are new or rewritten saves nothing. Whether it becomes the
  default is the user's. The Claude reviews before a push are one workflow
  (`.claude/workflows/review-loop.js`, the `review-loop` skill), on the Max plan; its first run on
  #110 found a Major in a fix of mine. Open from it: #111, #112, #113. No local model reviews
  (12-29: none found anything real).
- **A saved workflow edited in a session is not the one that runs** until the session loads it
  again: on 12-29 the Workflow tool ran the copy of `review-loop.js` it had loaded before
  `1ed1d17`, though the file on disk no longer parsed. `tests/contract/review_loop.test.ts` is what
  catches a broken script.
- **The review loop gets the `code-review` skill's report back** (#119; its first run with the change,
  `wf_7ec58e07-f13` on 12-30, had no `no_skill_review` and no `code_review_text`). Where the skill
  gives none, the result's `no_skill_review` names the round and the range to run the skill on.
- **A finding at a new corner is left to an issue, and issues are fixed by area** (user, 12-30,
  #131): AGENTS.md, Checks. File with `tools/codereview/file_issue.py`, which adds
  `area:<name>` (`areas.json`) and the phase's milestone (`Phase 4` exists; a new phase's is made by
  hand). `--due` lists the open issues by area: `review-tooling` (#111, #112, #113, #138) is due, and is
  the pilot for the sweep workflow, `.claude/workflows/area-sweep.js`, the next pull request (not
  built).
- **A pull request with no code gets no review** (12-28: "No code should get no review"), a decision
  in the spec among them.
- **Code mode (ADR-049)** is a draft the user parked ("much later", if at all), not in the repo.
- **No session looks at a frame of the client plates** (the `M:`, `G:`, `Y:` and Meta drives) without
  the user's word: a picture a session opens goes to a cloud model.
- **Never ask for the OpenRouter key:** the user sets it in their own shell.

## Open, not started

- **An export that needs approval can still run with none, where the model strays (#145).** A failed
  event's prompt stays in the session's transcript, and a call has the gate of the event whose turn
  runs. The host's own ways into this are closed (#140, #142, #146; log, 2027-01-01). The issue has
  two directions, neither tried: put a plan to the user before code. How often a real model does it
  is not measured.
- **The orchestrator area's pass is due:** #105, #136, #137, #141, #144, and #145 above. Of #144,
  what is left is that the next event runs on a scene without the changes; a redo that was recorded
  and not sent is asked for by its own event's prompt since #146.
- **A bug in the approval gate** (log, 12-20): an event keeps the workfile it was admitted in, so one
  that is retried after another event moved its session works and previews in the new workfile, and
  its approved export then runs in the old one (`PendingEvent.workfile`, `pi_host.ts`): #124.
- **A docs page that follows `sh010`'s comp run end to end**, for learning the harness: #129.
- **Known gaps:** a session's lease has no cross-process lock, so two orchestrators on one sessions
  folder could both take an expired one. A message whose last delivery (the 250th) ends with the
  host dying is dropped by the bus. The dispatcher knows "the event under way, delivered again" by
  its key and not by the bus's message. A single `pxr` call of about 90 s would get the USD worker
  killed by the watchdog. A Nuke Read's `last` knob costs by its range (58.8 s at 2^24) and
  `set_param` passes the number on. After a sidecar restart mid-event one trace can have two open
  approval requests; the Nuke worker removes the file an open request names when the same Write is
  previewed again. Several orchestrators on one `logs/audit.jsonl` may put a new day's first lines
  in the day before's rotated file (the docs' security page points here).
- **An event counts as completed when the model answers**, whether or not it did what the recipe asks.
- **Nothing checks what a ComfyUI plate shows.** The rules look at size, format, colour and blank
  frames, and the recipe publishes with no approval: `sh010`'s first background passed as the plate
  repainted, with no forest in it (log, 12-30). A person looks at a background before it is comped.
  The shipped template (`recipes/comfyui/plate_img2img.json`) has the `denoise` of 0.5 that did it;
  on `sh010` a misty forest took 0.85 or more.
- **The recipes:** the layout sweep's export names no frame range, so the published layout has the
  camera and not its move. A render cannot come from the Blender agent yet: every exported file
  fires all of its agent's handoffs.
- **The USD worker** has a gap with a UDIM texture's folder; the user's test of an object outside the
  layout collection is not done.
- **ComfyUI:** the list "Next, after Phase 3's acceptance" in spec 6.12.
- **Nuke:** a full licence, nodes inside groups, a script of a real size.
- **Not measured:** a `--scratch-dir` on another drive than the workfile.
- **The outside review:** not built, a prompt that is told the settled findings (clippa cannot add
  text after the files yet), and clippa sending the parts that stay the same first, so a later
  round could get the cached price (an exact repeat costs $0.16 to $0.28; a changed one, full).
- **A cancel** waits 30 s for a call that is moving its files into place: a disk that hangs longer and
  then recovers leaves a published file behind an answer that says it failed.
- **Not built, on purpose:** one orchestrator for a whole sequence (ADR-026). A restarted
  orchestrator waits out its sessions' leases (120 s).
- **Agent optimization** (user, 12-08): issues #12 to #15. Until then: when an agent misbehaves, look
  for a gate in host code before a prompt change.
- **Tracking:** no tool is trusted on every plate yet. Nuke's CameraTracker is the best of three
  given the delivered focal, COLMAP has no answer for a camera that does not travel, a rotation-only
  solve does (`nodal_solve.py`): the gate's camera move picks the solver. The numbers are in the log,
  12-22 to 12-24.
- **`pi_host.ts` is the largest file of the source** (2,487 lines on 2027-01-01; changed 17 times on
  `main` from 12-08 to 12-27). The complexity limit does not see its length.

## What is on this machine

- **`C:\BjornLive`**: the live setup, outside the repo. `shows\SYNTH\s000` has the synthetic shots
  `sh000` and `sh010`; `agents.json` and `path_map.json` are passed with `--agents` and
  `--path-map`; runs are kept in `runs\`. `pwsh -File C:\BjornLive\tools\live_run.ps1` in a window
  with the key set is one live run (`-KeepLast` keeps the sessions, `-ComfyUI` the ComfyUI recipe);
  `comp_run.ps1` (`sh000`'s alone) and `model_sweep.ps1` are beside it (`track_run.ps1` is in
  `tools/shot` now). `sh010` has its own: `sh010_background.ps1` and `sh010_comp.ps1` (`-Check`
  starts nothing, `-Approve` publishes). Those two keep the last run and take the key from the
  machine's variable `OPENROUTER` when `OPENROUTER_API_KEY` is not set. `live_run.ps1` on `sh010`
  without `-KeepLast` puts all of `scratch\` aside, the tracking work with it.
  `reset_run.ps1` puts a run aside and deletes nothing. The cockpit's zip is packed again after a change to the add-on.
- **DCCs:** Blender 4.2 LTS, 5.1 and 5.2 (the live Blender agent runs 5.2: 4.2 cannot read a file 5.x
  saved). Nuke Indie 17.1v3, renewed each quarter. Houdini 21.0.671, commercial, `hython` at
  `C:\Program Files\Side Effects Software\Houdini 21.0.671\bin\hython.exe`. Resolve Studio 21.2.
- **ComfyUI:** the source is
  `C:\Users\brand\AppData\Local\Comfy-Desktop\ComfyUI-Installs\ComfyUI\ComfyUI`, its Python
  `C:\Users\brand\Documents\ComfyUI\.venv\Scripts\python.exe`, its model paths
  `%APPDATA%\Comfy Desktop\instance-model-paths\inst-1793942515955.yaml`. Only the SDXL turbo
  checkpoint fits the 12 GB GPU. A live run needs `OCIO` set to
  `C:\BjornLive\shows\SYNTH\config.ocio` and the three `VFX_COMFYUI*` variables, for the session.
- **Ollama** defaults its context to 4k on this GPU where the catalog assumes 32,768
  (`OLLAMA_CONTEXT_LENGTH`).

## Gotchas

Each was found by running it.

- **`pxr` (usd-core 26.11):** `attribute.Get()` answers the schema's fallback for an attribute that
  only has time samples (ask `GetNumTimeSamples()` first); `attr.Set(True)` on a double stores
  `1.0`; `Sdf.NamespaceEdit.Reorder` raises and applies anyway; `stage.Flatten()` turns instances
  into references to `over "Flattened_Prototype_N"`; `Usd.Stage.Open(path)` answers from the layer
  the process already holds, so a test that reads a file written twice drops its first stage;
  `Sdf.Layer.FindOrOpen` of a missing file is `None`, of a file that is no layer a
  `Tf.ErrorException`. Composition warnings on stderr are noise in pytest's output.
- **`bpy` (4.2 and 5.2 alike):** `bpy.ops.*` release Python's lock while they work,
  `bpy.data.libraries.write` does not; after `open_mainfile` of a copy the copy is the file, for
  good; a failed `open_mainfile` leaves the scene; a datablock nothing uses is not saved; a number
  outside a property's hard limits is clamped and a taken name numbered, both silently; setting
  `frame_start` past `frame_end` moves the end; a `--python` script that raises still exits 0;
  `wm.usd_export` has `export_textures` in 4.2 and `export_textures_mode` in 5.2.
- **Nuke (Indie):** `scriptOpen` without `scriptClear` starts a second, GUI Nuke; `nuke.execute`
  lists every frame of its range first, 8 bytes a frame, so the worker refuses more than 1,000,000;
  a bare number as the last word of the command line is taken as a frame range; an EXR whose one
  channel is `V` is read as `forward.v` with nothing in `rgba`; a Keymix whose mask channel is not
  there renders without an error; an H.264 movie 56, 64 or 72 pixels high ends the process; a
  Blender multilayer EXR has nothing in `rgba` until a Shuffle; Indie saves `.nkind` and cannot
  `scriptOpen` a plain `.nk`; undo is off in terminal mode.
- **ComfyUI** sends `execution_success` before it writes the history; its seed bound is 2^64 − 1 and
  the wire's 2^53 − 1; a model name is unique only within its category.
- **Pi Durable:** a document type is a `type` alias, not an interface; the draft `tx.doc()` returns
  is dead after its commit (copy out with JSON); a faux tool call needs `stopReason: "toolUse"`;
  opening a store to write recovers its tasks, so look at a lease with `readOnly: true` first. A
  `continue` answers whatever the transcript ends with, another event's prompt too, so the host's
  prompts carry their event's key (`bjorn.prompt`) and `#goesOn` looks before one is sent.
- **pydantic** rejects `None` for an optional field: leave the keyword out. A `-32602` carries its
  message only for the types in `_INPUT_FREE_ERRORS` (`server.py`), because it quotes the input in
  others: a validator in `vfx_contracts` never quotes a value in its `ValueError`.
- **Windows:** no signals, so only Ctrl+C in the orchestrator's own console stops it cleanly, and a
  `taskkill` without `/T` leaves its sidecars. A venv's `python.exe` is a launcher: `worker.ping`
  reports the real PID. A shell heredoc that writes a Python script halves its backslashes here: use
  the Write tool for one with `\n` in a string.
- **The network share** is why `nodeLinker` is hoisted and `nats-init` is a built image. A new
  TypeScript package goes in `tsconfig.json`, the vitest alias and `tools/workspace-packages.mjs`.
  After editing a stream file, `pnpm bus:up` again.
- **CI:** a job that fails in a second or two with no steps is the account's billing, not the code.
  `test_dcc_thread.py::test_the_process_ends_itself_after_answering_a_cancelled_call_it_cannot_stop`
  timed out once on Windows (12-27) and passed on a rerun.
- **Pull requests:** retarget a stacked one to `main` as soon as its base merges (#9 was merged into
  a dead base). `run.py` takes a stacked one's base as `--base origin/<its base>`, and posts its
  review on every issue the pull request's body names, not only the one it closes.
- **`pi_host.test.ts` alone takes many minutes** in one go. Run it in parts side by side, by
  `-t` patterns, and the other files after them: the supervisor's shutdown test failed once when all
  ran together (log, 2027-01-01).
- **What is built is said in many places:** when a worker or its recipes land, search all of
  `docs-site/`, `overrides/home.html` and `README.md`, and keep the Architecture page's diagram in
  step (#73 had to correct fifteen files).
