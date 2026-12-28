# Bjorn handoff (current state, 2026-12-28)

This file is the **current state** between sessions: what is built, what the user decided, what
is waiting on them, open work, gotchas. Keep it short: update the sections in place, don't append
diaries here. The session-by-session diary is `docs/log/<YYYY-MM>.md` (`grep "^## " docs/log/*.md`
lists every entry by date). At the end of a session: fix what changed here, then add a dated entry
at the end of the log.

The VFX AI Agent Harness: one specialist agent per DCC, each driving a persistent sidecar over
JSON-RPC 2.0, coordinating over NATS JetStream. Repo `byvfx/bjorn` (public; pull
requests from collaborators only, set 12-08; "not open to collaboration at this point", the
user, 12-14, and the docs' FAQ says so). The spec,
`docs/ARCHITECTURE_SPEC.md`, is the single source of truth; AGENTS.md has the conventions.

## Where the build is

- **Start here (12-21): the demo comes first (user, 12-21: "Demo first"), ahead of
  `houdini-worker`.** `docs/DEMO.md` is the plan: a client's delivery to a comped shot. Its
  order: (1) the comp, built (#75 the recipe `nuke_shot_comp` and its script builder, #77 the
  preview in the approval request, #79 the cockpit's Open button, #78 the range limit); done
  12-21: the user approved Gemma 4 12B's comp of render `v001`, and it published
  `publish/comp/v001/sh000_comp.mov` (24 frames, h264 640x360); then Haiku 5.5's comp of
  render `v002`, approved and published as `publish/comp/v002` (28 requests, $0.0128).
  (2) The render: built 12-21, outside the repo,
  `C:\BjornLive\tools\render_shot.ps1` (the next free `render/lighting/vNNN`, `-Comp` to comp
  it after); a saved change was shown to reach the comp on a copy of `sh000`. The live shot has
  `v002` (12-21), rendered by it and comped. (3) The delivery, `sh010` and its track: built
  12-22 in `C:\BjornLive\tools` (DEMO.md piece 3 has the whole of it). The user's flow
  (12-22): the client sends no track; their delivery comes in through BjornIO, then our
  tracking where the shot needs it and the models, side by side. `track_shot.py` solves the
  camera with Blender's own tracker headless and lines it up with the set's survey by the
  plate alone (user, 12-22: roto is not needed for tracking; using it to check is fine): 2.2 cm
  and 0.14 degrees from the camera that shot the invented plate, the set rendered through it
  lies on the plate to the edges, and the client's roto, as the check, overlaps at 0.985. The user approved the batch;
  `track/v002`, from `in/`, is in `sh010_layout.blend` as `shotcam` with the plate behind it.
  Nuke is Indie 17.1v3 since 12-22 (the 17.0v3 build stopped on 12-21). **`sh010`'s comp
  script is written (12-24): `comp/sh010_comp.nkind`, by `shot_comp.py --roto forward.v`**, which
  keys the background in by the client's roto and puts the render over by its own alpha. No
  render of `sh010` yet (user, 12-24: "no render yet"). Next: the hero placed and saved by the
  user, the render, the background, then the comp. The recipe `nuke_shot_comp` sets three Reads
  and this script has a fourth, `roto`, so the recipe stops at `read_files` on it: it needs a
  `roto_uri`, not built. `shot_create.py --nuke` writes the cryptomatte script still (it and the
  tracking scripts are in `tools/shot` since 12-28, below), and
  `comp_run.ps1` is `sh000`'s alone. BjornIO's `track` kind is merged
  (byvfx/bjornio#7, 12-22, after seven Astra looks; the user stopped the reviews there, so its
  last push was not looked at); the worktree `C:\bjornio-track` can go. BjornIO's own
  `frame-checks` branch (three commits, in `C:\bjornio`) is not pushed. On the client's real
  plates the track is not there yet: Blender solved `CWG0011` 46 of 131 frames at 9 px,
  `ESTU0001` all 156 at 1.45 px in 2.9 hours, `TNIS0011` all 360 at 37 px in 5.1 hours, all
  refused by its gates; Nuke Indie's CameraTracker, headless, solved all three at 1.6 to 1.9
  px in under 3 minutes (focal lengths not checked). **The tracker bake-off (12-23, the
  log):** Blender's hours were the track count (100 to 200 tracks spread over the frame
  solve in seconds; the longest tracks alone solve wrong); COLMAP 4.2.1's global mapper
  (GLOMAP, in `C:\BjornLive\colmap`) solved ESTU0001 in 7 minutes on its defaults, but no two
  solves of that plate agree on the camera (its move is too small to fix the lens and the
  path together). On sh010's invented plate both are right against the true camera (0.02 to
  0.08 deg, 0.15 to 0.4 cm), COLMAP finding the lens itself (35.8 mm against 35). Probes and
  `compare_paths.py` in `C:\BjornLive\tools`. On three anamorphic car shots with the vendor's camera
  (`Y:`, 12-24, the log) no tool gets the camera: the car fills the frame, and with the
  vendor's mattes as a mask only Nuke solves one shot, at one setting. On fourteen plates
  from `M:` with delivered cameras (12-24, the log), given the delivered focal, Nuke's
  CameraTracker gets the camera back within a few tenths of a degree on the easy moving
  shots in minutes, COLMAP on some; long lenses, nodal pans and WHAL0001 and LIBR0001 (their
  delivered cameras disagree with every solver) fail. On twenty-two plates from `G:` (12-24,
  the log) Nuke gets StaticChair's cameras back within 0.03 to 0.45 deg; COLMAP has no answer
  for a camera that does not travel, and a rotation-only solve (`nodal_solve.py`) does, so
  the gate's camera move (ADR-048) picks the solver; TPLS2's delivered cameras disagree with
  every solver, not explained until a frame is looked at on the user's word. Every track version now
  carries a playblast and per-frame numbers (`playblast_track.py`). ADR-046 is merged
  (https://github.com/byvfx/bjorn/pull/88): `bjorn approval request` and `wait`, and
  `tools/shot/track_run.ps1`, which tracks, asks with the playblast as the preview, waits
  for the user's decision in the cockpit and only then runs `import_track.py`, which now
  refuses a track without an approval and writes its id and `decision_by` on `shotcam`.
  (4) The MCP front. Houdini waits for a heavy scene
  from the user.
- **The Nuke worker (12-14) is merged; `houdini-worker` follows the demo.** Phase 4's
  first two pull requests are in `main` on the user's word: the decisions (#68) and the Nuke
  worker (https://github.com/byvfx/bjorn/pull/70, reviewed by me and by Grok 4.7; Copilot's
  review never registered). The branches `phase-4/decisions` and `phase-4/nuke-worker` are
  still on the remote. Before the Houdini worker's pull request, ask the user for a heavy
  scene (below). The Nuke worker is built as 6.13
  and ADR-044 say, with no change to the wire: `packages/sidecars/nuke-worker`, everything
  by name, Nuke on the main thread, a script copy for the batch and the checkpoint, Write
  renders through `FileBatch`. Its tests pass on Nuke Indie 17.1v3 here (12-22; built on
  17.0v3) (`VFX_NUKE="C:/Program Files/Nuke17.1v3/Nuke17.1.exe"`, `VFX_NUKE_ARGS=--indie`;
  once a build, `install_deps.py`), and are skipped in CI.
  What to know: `scriptOpen` without `scriptClear` first starts a second, GUI Nuke with a
  frame server (after an interrupted run, look for a `Nuke17.1.exe` of the run left over);
  `nuke.cancel()` does not stop a main-thread render, so a cancel ends the worker; a
  knob takes any text by name, so `set_param` is strict and reads back; opening a script
  runs its Python. The shipped `agents.json` entry is unchanged: a TD adds `--indie` and
  a `workfile` template. Not done: the Nuke agent's recipes on the worker (the
  acceptance pull request), a full licence, nodes inside groups. Probes:
  `C:\BjornLive\tools\nuke_probe7.py` to `15`, outputs in
  `C:\BjornLive\scratch\nuke_probe`. Next in the order: `houdini-worker`.
- **Phase 4 started 12-14 with its decisions.** The user: "build
  on indie, leave sidecars to TD we cna put in some good defaults, resolve put into phase
  4". So: the Nuke worker is built and tested on Nuke Indie; OQ-011 is the TD's, with
  defaults shipped; the Resolve worker (ADR-035) is in Phase 4. **ADR-042 has those three,
  accepted.** Accepted too (user, 12-14: "adrs are good"), in spec section 6.13 and the
  pull request from `phase-4/decisions` (https://github.com/byvfx/bjorn/pull/68, merged 12-14,
  on the user's word): **ADR-043** (the Houdini worker),
  **ADR-044** (the Nuke worker, by name with no `Node` objects, Nuke on the main thread, a
  copy for the batch), **ADR-045** (`idle_stop_sec` and `max_sessions` on an agent's
  `agents.json` entry, defaults 900 s and 2 for Houdini and Nuke, 1 for Resolve: the
  numbers are a first guess). **The user's worry: huge scenes under the `hython`
  worker ("will have to really test some stuff").** Measured so far
  (`houdini_probe6.py`): the weight of a `.hip` is geometry held in it (5M points in a
  Stash and a locked SOP: 328 MB, 1.6 s a save, 1.6 s a load), so each mutation's copy is
  seconds and the scratch dir is what grows. Owed in the Houdini worker's pull request,
  listed in 6.13: a real production scene of the user's, a simulation (its caches are not
  in the `.hip`), a bound on a session's checkpoints in scratch, a cook that meets the
  timeout. Ask the user for a heavy scene when that pull request starts. The order: decisions, `nuke-worker` (first: the
  Indie build here expires 2026-12-21 and its tests are skipped after), `houdini-worker`,
  ADR-045's keys, the acceptance test, then Resolve (OQ-013 first, and an acceptance
  criterion of its own: section 9 has none for it). Houdini here is 21.0.671 and 21.0.440,
  a commercial licence, `hython` at
  `C:\Program Files\Side Effects Software\Houdini 21.0.671\bin\hython.exe`; measured with
  `C:\BjornLive\tools\houdini_probe1.py` to `6` (outputs in
  `C:\BjornLive\scratch\houdini_probe\probe1.txt` to `6`), and Nuke's threads with
  `nuke_probe5.py` and `6`. What to remember when building (6.13 has the rest): a `hou` read from
  another thread waits for a cook; a save moves the session's name and `setName` moves it
  back; a junk `.hip` empties the scene; `performUndo()` after a batch that recorded nothing
  takes back the batch before it (check the label first); `hasUnsavedChanges()` is always
  true in `hython`; a killed `hython` leaves `husk.exe` rendering; a
  Karma render with no camera reports nothing and writes a file; a render var's prim name
  is not the EXR layer's name (`hitN` is `N`); Nuke's TCL is `Class {name x knob value}`,
  and a node made on a second thread could not be found by name. Not measured: which
  licence `hython` holds, `pydantic` inside Houdini's Python. The merged branch still has its
  worktree, `.claude/worktrees/phase-4-decisions`; the main folder is back on `main`.
- **Phase 3 is done (12-13).** Its four pull requests are merged (#61 decisions,
  #62 the worker, #63 the colour boundary, #64 the recipe and acceptance, the user merging
  #64 on green CI). Phase 4 is what the user chose next (above). Still candidates:
  the audit-log gaps, and the list "Next, after Phase 3's acceptance" in
  spec 6.12 (plate sequences, resolution, a starved GPU, model licences, the machine in the
  snapshot, scratch cleanup). For a live ComfyUI run on SYNTH, set `OCIO` to
  `C:\BjornLive\shows\SYNTH\config.ocio` first (not set yet). Found on #64 and fixed in
  `vfx_sidecar_common`: the Unix socket's umask was held across an await, so on Linux the
  ComfyUI worker made its folders 0600 and ComfyUI never started under the orchestrator.
- **The first live ComfyUI run (12-14) published SYNTH's plate v001** with a real model
  and real ComfyUI (`C:\BjornLive\runs\2026-12-14_112614_live-run`; 11 requests, $0.038).
  The run is `live_run.ps1 -ComfyUI [-Param 'prompt=...']` in a window with `OCIO` and the
  three `VFX_COMFYUI*` vars set (the user set them for the session only; the log entry has
  the values). It wasted 5 requests on guesses and hit the turn limit by one; the fixes
  (worker takes `/nodes/<id>`, recipe names the shapes, turn limit 12) are a pull request
  from `phase-3/comfyui-live-run-fixes` (https://github.com/byvfx/bjorn/pull/66, merged 12-14).
- **Run again from that branch, on eight models (12-14): the fixes hold.** Haiku 5.5 and
  Grok 4.7 took the 6 requests expected, GPT-6 Luna, Qwen 4 Max and Astra 6.3 took 7, and no
  model guessed a path or a shape; all published the same plate (one seed, one EXR hash).
  `deepseek/deepseek-v4-pro` (the live config's model; 21 requests, and a second run given
  up) and `qwen/qwen4-35b-a3b` (14) lose part of their own tool call: `patches` written
  after `input_plates` does not arrive. The cause is not known (a guess: the upstream
  provider's handling of the open `input_plates` object). The log's entry on the third run has
  the table. `C:\BjornLive\tools\model_sweep.ps1` runs the same event once per model.
  **Open, for the user:** the live config's model (Haiku 5.5 and GPT-6 Luna did the run
  right for under a cent); measuring the lost field; and what a `queue_workflow` result
  says of its run (it names files and seeds, not the prompt or plates in effect, so a model
  that doubts its call runs the workflow again). Local models were looked at and held off
  (the log has what is installed).
- **Phase 3, as it was built (12-12 to 12-13): the ComfyUI worker.** ComfyUI was
  measured (0.44.0, the Comfy Desktop install's checkout and Python, started headless by
  hand on 127.0.0.1:8199 with its folders under `C:\BjornLive\scratch\comfy_probe`; the
  scripts are `C:\BjornLive\tools\comfy_probe1.py` to `3`; outputs `probe1.txt`,
  `probe2.txt` there). The design is spec section 6.12, **ADR-041 (accepted, below)** and
  **OQ-016**, in https://github.com/byvfx/bjorn/pull/61 (branch `phase-3/comfyui-decisions`). **Decided by
  the user (12-12):** OQ-005, keep the 2^53 − 1 bound and refuse a workfile with a larger
  integer ("let's limit the int"); OQ-016, each session its own ComfyUI, as Blender; the
  checkpoint a whole JSON snapshot ("a true snapshot with all the JSON needed"), the one
  record of a run; ComfyUI started with `--disable-metadata` so its images are clean as
  written ("a cleaned image", "client ready"), and `export` publishes the snapshot beside
  them (`<name>.comfy.json`). The images-as-backup idea was weighed and dropped by the
  user. **ADR-041 accepted (12-12, "Mark adr 14 approved").** Added to it on the user's
  word the same day ("add 1-5 to the PR and list 6-11 as next"): a pinned ComfyUI of the
  harness's own with a reviewed list of node packs (not Comfy Desktop's checkout, which
  the app moves); the worker watches its ComfyUI (`COMFYUI_EXITED`, ping says when it is
  ready); a file beside the template (`<name>.bjorn.json`, not a key in it: ComfyUI's
  interface breaks on one) lists what an agent may change (`NOT_EDITABLE`);
  cloud nodes refused (`CLOUD_NODE_REFUSED`: 331 classes with `api_node`, plus the
  `partner/` and `comfy cloud` categories) with a cloud-free copy written for the user
  to open and fix (never run by the harness); a seed the agent did not set comes from the
  run's content (graph without seeds, plate hashes; not the call's key, which a retry
  changes), and a workflow with no `.bjorn.json` beside it takes no edits. Items 6 to 11 (sequences, resolution, starved GPU, model
  licences, the machine in the snapshot, scratch cleanup) are a "Next" list in 6.12, not
  decided. The decisions PR, https://github.com/byvfx/bjorn/pull/61, is merged. **PR 2, the worker,
  is merged** (https://github.com/byvfx/bjorn/pull/62; `packages/sidecars/comfyui-worker`,
  docs page `docs-site/comfyui-worker.md`): 47 tests on a fake ComfyUI, and 2 on the real one
  here (`test_comfyui_real.py`, env vars in AGENTS.md: the Comfy Desktop checkout and Python
  above, its model yaml, and `VFX_COMFYUI_CHECKPOINT` the SDXL turbo file). Reviews: mine (10
  findings), Copilot's first (8), Qwen's in place of Copilot's second, which never came (4);
  all in the log, 12-12. The shipped `agents.json` entry `uv run comfyui-worker` takes its
  ComfyUI from `VFX_COMFYUI` and `VFX_COMFYUI_PYTHON` (and `VFX_COMFYUI_MODELS`). **PR 4, the
  recipe and Phase 3's acceptance, is merged (13-12), https://github.com/byvfx/bjorn/pull/64** (branch
  `phase-3/comfyui-recipe-acceptance`): `recipes/comfyui_plate_generate.yaml`, the stub
  `recipes/nuke_plate_comp.yaml` the handoff `comfyui.plate.ready` goes to, the template
  `recipes/comfyui/plate_img2img.json` + `.bjorn.json` (SDXL img2img), the agent's workfile
  `shows://.../comfyui/<shot>_plate.json`, and `tests/e2e/phase3.bus.test.ts` (live bus, fake
  ComfyUI, scripted model: passes). **Decided by the user (12-13):** a recipe (bjorn run or
  cron), a stub Nuke recipe for the handoff, and the SYNTH show's own OCIO config. Done on
  this machine: `C:\BjornLive\shows\SYNTH\config.ocio` (studio config, `scene_linear` =
  Linear Rec.709, written by `tests/e2e/comfyui_shot.py`) and SYNTH's workfile
  `s000/sh000/comfyui/sh000_plate.json` (the template, model the local SDXL turbo file).
  **Not done: `OCIO` is not set** in the user's environment (the shipped agent reads it);
  a live run needs it. Measured: with no Nuke here, the handoff is retried and
  dead-lettered (documented, kept); the VAE decode clamps highlights to 1.0. **PR 3, the
  colour boundary, is merged (13-12), https://github.com/byvfx/bjorn/pull/63** (branch
  `phase-3/colour-boundary`; `colour.py`): a plate's layer out of a multilayer EXR into a
  plain float32 EXR, converted with PyOpenColorIO, in and back. **Decided by the user
  (12-13):** with no shot record yet, the show's config is the worker's `--ocio-config`
  (`$OCIO` if left out; `ocio://studio-config-latest` works), the plate's space its
  `plate_role` (`scene_linear` by default) in the template, and the outputs go back to the
  plates' space when the template names `output_colourspace`. My review's 6 findings are
  fixed; Qwen's 2 too (Copilot's never came). Gotchas
  found building it: ComfyUI sends `execution_success` before it writes the history, so the
  worker waits for it; the worker chooses ComfyUI's `prompt_id` and listens before it posts;
  a killed worker takes its ComfyUI along (a job object on Windows, `PR_SET_PDEATHSIG` on
  Linux, nothing on macOS); `inspect` clips ComfyUI's 2^64 − 1 seed bound to 2^53 − 1, the
  wire's; a model name is unique only within its category; asking Copilot for a second
  review left no request on #62 by any of three routes. The PRs of Phase 3, agreed by the
  user (12-12): (1) decisions (this branch), (2) `comfyui-worker` with a fake ComfyUI for
  CI, (3) the boundary (layer extraction and OCIO), (4) the recipe and the acceptance
  test. No contract change is needed for
  the shape drafted (kind, `ComfyUiContext`, `queue_workflow`, `free_vram`, `-32007`,
  `-32008`, `comfyui.>` are all there since Phase 0). Where ComfyUI is here: the source is
  `C:\Users\brand\AppData\Local\Comfy-Desktop\ComfyUI-Installs\ComfyUI\ComfyUI`, its
  Python `C:\Users\brand\Documents\ComfyUI\.venv\Scripts\python.exe` (no OpenEXR or OCIO
  in it), the models through `--extra-model-paths-config` with
  `%APPDATA%\Comfy Desktop\instance-model-paths\inst-1793942515955.yaml`; the one model
  that fits the 12 GB GPU for a generation is the SDXL turbo checkpoint. The candidates not
  picked, still open: the audit
  log's gaps from the panel's test, and the smaller items (the user's test of an object
  outside the layout collection, the USD worker's UDIM folder gap, OQ-013, issue 13).
- **The vision, checked with the user (12-12), who said it "is aligned":** the phases left
  are the workers (3 and 4) and the five-worker chain (5). New recipes can be written and
  tried today for the Blender and USD agents, and the cockpit lists them. Typing a request
  and an agent driving the artist's open application are in no phase: the first is an idea
  in `docs/IDEAS.md`, the second is written nowhere and goes against the rule that an agent
  never edits the artist's open scene. Bringing either forward is a spec change agreed
  first. Asked how Bjorn differs from "an MCP": an MCP is one person letting a model use
  one app while they watch; Bjorn is the part around the call (unattended runs, checkpoints
  and rollback, rules the worker enforces, approvals, respawn, the audit log, many shots).
  The workers behind an MCP server would be one way to a chat front end later; not designed.
- **The Architecture page has a diagram of the whole system with the planned parts dashed
  and faded** ("What is built and what is planned", https://github.com/byvfx/bjorn/pull/59,
  merged 12-12). Keep it in step when a worker or one of the three later features is built.
  The home page's status line (`overrides/home.html`) names the phase: it says Phase 4 now.
- **The docs site has a FAQ** (`docs-site/faq.md`, https://github.com/byvfx/bjorn/pull/69,
  merged 12-14). **What is built is said in many places:** when a worker or its recipes land,
  search all of `docs-site/`, `overrides/home.html` and `README.md` for it
  (https://github.com/byvfx/bjorn/pull/73 had to correct fifteen files after the ComfyUI and
  Nuke workers).
- **GitHub Actions stopped for a few hours on 12-12 (the account was locked for billing;
  the user settled it).** A job that fails in a second or two with no steps is that, not
  the code: its annotation says so.

- **Two live runs happened (the user's, 12-10, `deepseek/deepseek-v4-pro` on
  `SYNTH/s000/sh000`). The first found that the model was never told an op's fields, fixed in
  https://github.com/byvfx/bjorn/pull/42 (merged, `94c532e`, after a run with the real provider
  from its branch).
  The second, from that branch, ran the whole chain: the Blender agent published `v001` (and
  `v002` for an event sent twice), the handoff reached the USD agent, which staged the
  layer, failed validation on a broken texture path, rolled back and said so.**
  - **The texture path the second run broke on: fixed in
    https://github.com/byvfx/bjorn/pull/43 (merged on the user's word, 12-10, after the
    third live run).** Blender wrote the world's colour as a
    dome light's texture beside the worker's temporary file and named it by a relative
    path; the worker now leaves the world out (`convert_world_material: False`, measured on
    4.2 and 5.2). The test scenes have a world now, and the chain's test fails without the
    fix as the live run did. **The user's third live run, on its branch, ran the chain
    clean: one version published, no stray file, the USD agent's validation passed and
    the layer stayed staged.**
  - **Two more from the runs, in https://github.com/byvfx/bjorn/pull/44 (merged 12-11 on the
    user's word, "Yes, merge both"), on the
    user's word ("fix the texture and agent tyrn"):**
    - *A texture with no file.* The Blender worker's export now refuses (`EXPORT_FAILED`,
      the files in `reason`) a layer that would name a file that is not there: a missing
      texture, one packed into the `.blend`, one never saved. Read from the file Blender
      wrote, so a dry run does not foresee it. `missing_textures` is as it was. Phase 2's
      acceptance test takes its texture away after the publish now, not before the export.
    - *The USD agent's turns.* The model's pinned block now carries the worker's own account
      of the scene (`dcc_context`: a stage's sublayers and edited prims, a Blender file's
      scene, camera and collections), which the host already held. And the layout recipe
      says what "the checkpoint the mutation returned" holds. **Not shown: that a real model
      then stops asking.** The next live run shows it.
    - **The open-DCC workflow, decided by the user (12-10): "Viewer, then cockpit."** Of
      three pictures put to them (the DCC as a viewer of what agents publish; a harness
      panel in the DCC that sends events and shows progress, the agents still in their own
      hidden DCCs; an agent inside the artist's open session), they took the first two in
      that order. The third is not chosen: it comes up again with Resolve, which only
      scripts a running app. **Nothing of it is built or specified yet.**
    - **The viewer picture's two gaps, built on the user's word ("Yes, build both"), in the
      https://github.com/byvfx/bjorn/pull/45 (merged 12-11 on the same word; it was
      stacked on #44's): ADR-037, written as accepted on that word; the user has not read
      its text.**
      (1) *A workfile saved under a session is opened again.* The host keeps the file's time
      of change and size from each open in the session (`workfile_stamp` in the host's own
      `TurnDoc`, no contract change) and reads them before each event; a file that differs
      is opened with `reset_checkpoints`, nothing restored, and the agent is told in its
      prompt and in the pinned block. The file wins over staged work. No change to the
      wire. Shown with real Blender in the chain's test: a scene saved by another Blender
      is what the next sweep publishes. (2) *The layout recipe publishes the stage*
      (`publish/usd/<version>/<shot>.usda`, its sublayers the layout layers by relative
      paths), so there is one file to open. The USD agent's turn limit is 12 now (8 before;
      it used 7 without the export), in the shipped config, the spec's copy and
      `C:\BjornLive\agents.json`.
      **To see it live:** `live_run.ps1`, then save a change to the `.blend` in Blender,
      then `live_run.ps1 -KeepLast` (the same sessions): layout v002 and stage v002 should
      hold the change. The first half is done: the user's fourth live run (12-11, on this
      branch) ran to the end and published `usd/v001/sh000.usda`, the USD agent in 7
      requests. **The second half, the fifth live run (12-11): the user saved the scene
      in Blender 5.1; the live config's Blender agent runs 4.2, which cannot read a 5.x
      file.** The host saw the save and sent `scene.open`; the worker refused it three
      times (`WORKFILE_UNREADABLE`), the event was dead-lettered, nothing was published
      from the older scene. Put to the user: switch `C:\BjornLive\agents.json` to Blender
      5.2, or edit in 4.2 (the 4.2 scene is in the worker's copies under
      `C:\BjornLive\scratch`; the `.blend1` beside the file is 5.x too). The user chose
      5.2: `C:\BjornLive\agents.json` starts the Blender agent with Blender 5.2 now.
      **The sixth live run (12-11, `-KeepLast`, Blender 5.2, a real model): the save was
      opened again, the agent was told and inspected the scene, and validation refused it:
      the user had scaled `hero` to 2.34 without applying it (`UNAPPLIED_TRANSFORM`).
      Nothing was published, which is right.** The report calls that event DONE.
      **The seventh (12-11): the scale applied and saved, and the save was published:
      `layout/v002` (hero at its new place, scale 1) and `usd/v002/sh000.usda`. The viewer
      picture has now been seen live, end to end, with a real model.** That run's stage
      v002 kept layout v001 as a sublayer under v002 (the recipe could only add), so an
      object deleted from a later layout would still show. **Built on the user's word
      ("Yes, build it", 12-11): ADR-038, a tenth mutate op `replace_sublayer`
      `{layer_uri, with_layer_uri}` that puts a layer where another is, at the same
      place in the order; the USD worker and the mock have it, Blender answers
      `UNSUPPORTED_OP`, and the layout recipe replaces an older staged version and adds
      only when none is staged. https://github.com/byvfx/bjorn/pull/49, merged 12-11 on the
      user's word (`a5331c5`), after three findings of Copilot's, all real: a sublayer the
      root layer names by a relative path, a sublayer's time offset lost by a replacement,
      a rollback and (older) every export, and a checkpoint offset no float holds. Tried
      live 12-11 (runs `2026-12-11_135158` fresh and `_135927` kept): the model replaced
      layout v001 with v002 and stage v002 names v002 alone. And shown
      whole in run twelve (`2026-12-11_162439`, kept): `ground` deleted and saved between
      two runs, layout v003 has the camera alone, the model replaced v002 with v003, and
      stage v003 names v003 alone and has no ground (v001 and v002 still have it).** Next after it, the user's order
      (12-11): the unreadable-file message, then the cockpit. **The message is built
      and merged (12-11, https://github.com/byvfx/bjorn/pull/54, `e20bb2e`, on the user's word):** a scene a newer Blender saved
      is refused with the reason "saved by Blender 5.1, which is newer than this worker's
      Blender 4.2" (read from the file's first bytes, only once Blender has refused it),
      Blender's own message names the file by its name alone so the cut keeps the cause, and
      a refused call's audit line carries the worker's reason (ADR-039, the user: "Yes, log
      the reason"), redacted whole before its first line is taken and cut (Copilot's two
      findings). `C:\BjornLive\tools\live_run.ps1` prints it as a `why:` line. Seen
      in a live run the same day (`2026-12-11_195413`, the agent on 4.2 for it, a scene
      saved by 5.2; the agent is back on 5.2). Next: the cockpit, a design
      first (ADR-037's second half).
      Left: no audit line says why a workfile was opened again (a kind for it is a contract
      change); only the workfile is watched, not what it links; an mtime that is not stable
      on a share would reopen with no save.
    - **The cockpit is built and merged (ADR-040; 12-12, on the user's word).** A Blender
      add-on, a sidebar tab in the 3D viewport, with four parts: status, send work (a button
      per recipe), activity (from the audit log's file), approvals. It holds no API key,
      never edits the artist's open scene, and asks each time when the scene has unsaved
      changes. It talks to the harness by running the `bjorn` command and reading the
      audit log, not the bus. Two pull requests: the command's additions (`--json`,
      `bjorn where <file>`, `bjorn recipes`, `--via <name>`;
      https://github.com/byvfx/bjorn/pull/56) and the add-on (`packages/cockpit/blender`;
      https://github.com/byvfx/bjorn/pull/57). **The user tried it in their own Blender 5.2
      on `SYNTH/s000/sh000`:** the shot found, three sweeps sent from the button, the
      unsaved-changes question and the wrapped lines seen working; a run stopped by a
      failed validation, then a `v002` layer published with the object they added. The
      zip they install is `C:\BjornLive\cockpit\bjorn_cockpit.zip` (pack it again after a
      change to the add-on). **What the panel cannot say, from that test** (each needs the
      orchestrator to write more to the audit log, so each is a change of its own, not
      asked for yet): which objects failed a validation, that a call was an export, that
      an event is done. It reads the current `audit.jsonl` only, which rolls over at
      midnight UTC (16:00 for the user). A dry run that finds a version taken shows as a
      red "scene.mutate failed" line though nothing is wrong. It is a Blender
      extension with a manifest since https://github.com/byvfx/bjorn/pull/92 (12-24).
    - **Ideas for later are in `docs/IDEAS.md` (the user, 12-12): "we stay the course ship
      Bjorn to a good production testing point then we can branch off from there to do all
      these ideas".** Code mode (measured on the live runs: the cost is the number of model
      requests, 6.2 an event), a session's history growing with every event, a strong
      model to plan and a local one to execute, a box in the panel to type what you want.
      Since 12-14 also a chat over the `bjorn` command (for after Phase 4), and the user's
      optional MCP layer on top: a user's own MCP servers fit the front agent or behind a
      worker, not a DCC agent's own four tools. Since 12-26: memory for the agents, when it
      is built, is not a store of our own; Hindsight is the backend the docs will suggest
      heavily, not require (the user, 12-26), and what it costs is measured first.
      None is decided or started; do not build one before the user says so.
    - The user's question of 12-11, "later can we change the name to bjorn?", is answered: the
      command is `bjorn` since 12-23 (ADR-047, below).
  - The first run, for the record: thirty `scene_mutate` calls with `{"op": "export"}`
    alone, three attempts at the turn limit, the dead-letter queue. The host had told the
    model an op has the one field `op`; the tools' parameters are now built from
    `rpc_protocol.v1.json` (`src/tool_schema.ts`), and a call that does not fit is answered
    with the contract's own issues.
  - **Seen in the runs and left as they are:** a tool call the host refuses writes no audit
    line; a retry goes on in the same conversation; `bjorn sessions inspect` shows no
    conversation (I read the session's SQLite file read-only); the export has no frame
    range, so the camera's move is not in the layer.
  - **The live run is one command now:** `pwsh -File C:\BjornLive\tools\live_run.ps1`, in a
    window where the user has set the key. It puts the last run aside (`reset_run.ps1`,
    nothing deleted), starts the orchestrator, sends one event, shows the audit log as it
    comes, stops the orchestrator with Ctrl+C when every event is done or given up, and
    writes a report and the conversations to `C:\BjornLive\runs\<date>_<time>_live-run`.
    Its first real run (the third live run) ended well but the script called it "TIMED
    OUT": its watch was left early, most likely by Ctrl+C in its window. It now says how
    the watch ended and how the events stand; a run it itself calls finished is still to
    be seen.
- **Phase 0 (contracts, mock sidecar, local bus): merged to main by the user on 12-07**
  (PR https://github.com/byvfx/bjorn/pull/1, merge `f13a14b`). Its five items are checked off
  in spec section 9. The reviews it went through and what each found are in the 12-07 log
  entry.
- **Reviews (user, 12-07; the outside one changed 12-08, 12-09 and 12-18; its rounds 12-26):**
  the local `code-review` on every push, and Astra 6.3 (user, 12-18: "we use astra 6.3 for
  code review") on the first push that changes code, run with
  `uv run python tools/codereview/run.py --pr N`, which posts it as one comment. Since 12-26
  (user: "My main concern with code review is cost. It's my biggest expense") a finding gets a
  tier and an origin, Astra reviews again only after a Blocker or Major was fixed and three
  times at most without the user's word, a Minor is fixed only when its fix is small, and a
  ledger comment on the PR has a row for each finding. AGENTS.md (Checks) has the rule
  (https://github.com/byvfx/bjorn/pull/100, merged on the user's word 12-27, merge `df96fcf`).
  The label `found-in-review` exists. A second pass before the first push (user, 12-27: "add
  fable 5.2 at high"): a fresh agent on Fable 5.2 at high effort with the reviewer's prompt
  and the checkout to read (https://github.com/byvfx/bjorn/pull/102, merged on the user's
  word 12-27, merge `79c55b8`; the user kept Fable after its one measured run found one of
  the twelve). Not built: a
  reviewer prompt that labels its own findings and is told the settled ones (clippa cannot add
  text after the files yet), and sending less than the whole spec (38% of a review's cost on
  #95, untested). **Two shots in one session (three reviewers on #95's first push; a test on
  `main` showed it 12-27):** the default session id joins the names with `_`, and `bjorn run
  --session` takes any id, so an open shot's cloud request carried a flagged shot's
  transcript. https://github.com/byvfx/bjorn/pull/104 refuses an event of another shot than
  the session's, and runs nothing more in a session two shots shared before that still
  holds an unfinished event of the other one (its files moved away start it anew). Both
  reviews are handled: Astra's three rounds are used ($5.67, five Major findings, all
  fixed), the ledger is on the pull request, and what is left is
  https://github.com/byvfx/bjorn/issues/105. **It waits for green CI and the user's word.**
  OpenRouter refuses a run whose worst case (the input and 200,000 tokens out, about $10
  here) is more than the credit, though a run costs about $1.90. Copilot was the
  second reviewer from 12-09
  (PR #34 was that changeover) to 12-18: its review did not start on #67, #68, #70 and #75
  when asked for. Grok, DeepSeek and Qwen stay in the runner for a review the user asks for
  (`--model`, printed, not posted).
- **Phase 2 (the OpenUSD and Blender sidecars) started on the user's word, 12-09.** Four PRs,
  as the user agreed: (1) decisions and contracts (ADR rows first, `usd-core` as a
  dependency), (2) `usd-worker`, (3) `blender-worker`, (4) the acceptance test of section 9
  and its check-offs. Built against Blender 4.2 LTS (its Python is 3.11, the project's floor)
  with a smoke test on 5.2 (Python 3.13); both and 5.1 are installed on this machine. What
  the sidecar library needs inside Blender (pydantic) goes into a folder of its own per
  Blender version that the worker puts on its path: nothing under Program Files is touched.
  The licensed DCCs and the GPU are on the user's Windows machine, so development stays there
  (the user has a Mac too; not used). **Five PRs now**: reading for PR 1 found that Phase 1 gave an
  agent no way to publish the next agent's event, so the handoff is a PR of its own in the
  host, before the two workers. **PR 1 is merged** (12-09,
  https://github.com/byvfx/bjorn/pull/26): ADR-029 to ADR-032 are spec section 6.9, and
  `agents_config.v1` has the optional `handoffs` key. **PR 2, the handoff in the host, is
  merged** (12-09 on the user's word, https://github.com/byvfx/bjorn/pull/27, merge
  `95ede61`): `packages/orchestrator/src/handoffs.ts` reads each
  handoff's recipe at start (`Handoffs.load`, called by `main.ts`) and builds its event
  (`handoffEnvelope`); `PiHost.#finish` publishes it after the event's checkpoint and before
  its key is recorded; `startOrchestrator` asks the bus that each topic is one `VFX_EVENTS`
  takes. Tested on the mock worker (`pi_host.test.ts`, "handoffs") and on a live bus
  (`handoff.bus.test.ts`). A handoff that cannot be published fails its own event's try only,
  also when the next event of the session finishes a crashed event's turn
  (`HandoffNotPublishedError`). **PR 3, the `usd-worker`, is merged**
  (12-09 on the user's word, https://github.com/byvfx/bjorn/pull/28, merge `9fd78e0`): `packages/sidecars/usd-worker` on `usd-core==26.11`, the
  checkpoint stack moved from the mock into `vfx_sidecar_common.CheckpointStack`, tests on
  real `.usda` files and one under the real supervisor, a docs page. **PR 4, the
  `blender-worker`, is merged** (12-09 on the user's word,
  https://github.com/byvfx/bjorn/pull/29, merge `f92bd88`): `packages/sidecars/blender-worker`, ADR-032's blocking
  calls beside the loop for both workers (`DccThread`, `run_beside`, exit code 70), the
  export batch moved into the library (`FileBatch`), the two things left from PR 3's reviews
  (a USD reopen rereads every layer; a test pins `target: "/"` for a sublayer that does not
  load), Blender 4.2.23 and 5.2.5 in Ubuntu CI, a docs page. **PR 5, the acceptance test, was
  merged by the user on 12-09 (https://github.com/byvfx/bjorn/pull/34, merge `e0c4a7d`;
  the notes of #30 went in with it), so Phase 2 is on main**: `tests/e2e/phase2.bus.test.ts` runs section 9's criterion on the assembled system
  (the cron bridge's tick, a live bus, the orchestrator, Blender and OpenUSD, scripted
  models), and the Phase 2 items are checked off. It needed three things first: each agent's
  own workfile (ADR-033, spec 5.12: `agents.json`'s `workfile` template, `agentWorkfile`,
  `bjorn run --workfile`), the host's read of `dcc_context` (`PiHost.#readDccContext`,
  after an open, a mutation and a rollback), and the shipped pieces of the chain
  (`recipes/blender_layout_sweep.yaml` on its schedule, `recipes/usd_stage_layout.yaml` as
  the Blender agent's handoff). No real model has driven it: that run is next, no rush
  (user, 12-09: "no rush in having a live run I wanna make sure we do things correctly and
  pragmatically").
- **The first live run is the user's own to do (12-10: "id like to do it myself so i can
  understand the harness better").** They were given the steps and run them by hand; nothing
  with a model has been run yet. What is set up, outside the repo in `C:\BjornLive`: `shows\`
  (the `shows://` root), `scratch\`, and the synthetic shot `SYNTH/s000/sh000` (the user's
  naming): `layout\sh000_layout.blend` (frames 1001 to 1024, the camera `shotcam` keyed on
  every frame, the passes combined, depth, normal, diffuse colour, mist, object cryptomatte
  and the shader AOVs `hero_mask` and `checker`), `render\lighting\v001\` (its 24 multilayer
  EXRs), `usd\sh000.usda`, and empty `comp\nuke`, `comp\fusion`, `resolve`, `publish`.
  `C:\BjornLive\tools\build_sh000_blender.py` rebuilds it (Blender 4.2, about 9 s with the
  render). The real Blender worker was run on a copy of it: the sweep's rules pass, a dry
  run writes nothing, `v001` publishes once. The user writes `agents.json` and
  `path_map.json` there themselves (the shipped ones need `Z:\shows` and `blender` on the
  PATH, neither here) and passes them with `--agents`, `--path-map`, `--sessions`, `--logs`.
  **The model, decided 12-10: a strong one on OpenRouter first (`deepseek/deepseek-v4-pro`),
  then smaller ones, each on a shot of its own, until one fails; the local run after.** The
  user sets `OPENROUTER_API_KEY` in their own shell: never ask for it. For a local run:
  Ollama 0.40.21 is installed with no model that calls tools, and on a GPU under 24 GB its
  context defaults to 4k where the catalog assumes 32,768 (`OLLAMA_CONTEXT_LENGTH`). What
  the steps showed of the harness, none fixed: the audit log has no line for a model
  request, so a turn is silent until the first tool call; an event counts as completed when
  the model answers, whether or not it did what the recipe asks; the sweep's export names
  no frame range, so the published layout has the camera and not its move (with
  `frame_range: [1001, 1024]` the file has its 24 samples).
- **What PR 3 changed in ADR-030's text** (in the PR's description; the user accepted the
  first, the validation API, on 12-09: "ComplianceChecker -> pxr.UsdValidation is good").
  (1) `UsdUtils.ComplianceChecker` is not in `usd-core` 26.11; the `compliance` rule runs
  `pxr.UsdValidation`'s validators instead. The rule's name and code are unchanged. (2) The
  three rules share no ground: `composition_arcs` is USD's composition errors, `asset_paths`
  the asset-typed attributes, `compliance` every other validator; a validator's warning is
  listed but does not fail the call; at most 100 issues are listed (`issues_total`). (3) As
  built, in 6.9: the `data.detail` tokens the worker adds (docs: error-codes), asset values
  must be absolute paths in the jail, a new attribute is `bool`, `double`, `string` or an
  array of one, `EXPORT_OVER_WORKFILE` also covers every layer the open stage uses, written
  files name other files by relative path, `frame_range` sets the file's time codes, and
  `usd-core` is pinned to one release.
- **Two things PR 2 changed in ADR-029's text** (told to the user before the merge). (1) The
  handoff's key names the finished event (a hash of its session and key), not the artifact's
  file name: with the file name, `sh010` of two sequences shared a key and the bus dropped
  the second as a duplicate (a live-bus test's second run lost its handoff that way). So a
  later event that writes a file of the same name is handed on again. (2) For an export that
  ran on an approval, the handoff's initiator is the event's that asked, not the approver's.
- **ADR-034, on the host's context read: accepted by the user on 12-09 ("A, go with your
  recommendation"), built, and merged by the user on 12-10**
  (https://github.com/byvfx/bjorn/pull/35, merge `29d9e39`). The read stays a call of
  its own after an open and after each mutation or rollback, an ordinary read under ADR-032.
  What keeps it one: a worker answers it without cooking or evaluating anything and has a
  test of its cost on a crowded scene (`CONTEXT_READ_BUDGET_S`, 3 s, in
  `tests/contract/conftest.py`; Blender's `crowded.blend` is 2,000 collections and 20,000
  objects, the USD test stages 10,000 prims); the recovery is pinned on the real USD worker
  (`tests/orchestrator/slow_context_worker.py`: a read that times out, and a worker that
  dies during it, both end in a redo: on the next try where the worker is not back before
  the try ends, in the same try where it is; the test worker's `--gate` flag holds the
  respawn back so that a test chooses which); and `PiHost.#afterCall`
  takes the worker's identity before its reads, which a test showed losing the change
  silently where the worker's exit is seen before the failed read's answer. From Copilot's
  second review of #35, a second fix: `#rolledBack` throws (the try fails) where the event
  changed the scene and its sidecar is not up, because the supervisor shows the respawned
  process's pid before its handshake, and the host took that for a worker it could ask the
  redo of; the redo's call failed and the event completed without the change. Rejected, with
  their reasons in the ADR row: carrying `dcc_context` in the results (the one to take when
  a DCC cannot answer cheaply: think of it for Houdini and Nuke in Phase 4), and a copy the
  worker keeps.
- **Open, for the user (wider since PR 4; ADR-034 settles the part of it that is the
  host's own `dcc_context` read, not the rest):** since ADR-032 a
  timeout or a cancel while the DCC works ends the worker, so this is no longer only a crash's
  cost: a slow read that times out undoes the last mutation that succeeded, which may be an
  earlier event's. A fix is a design change (an ADR): keep a copy of the scene after each
  mutation and have the respawn restore that, at the price of a second save per mutation in
  Blender. As it stands: a respawn restores the newest
  checkpoint, which is the stage before the last mutation, and forgets that mutation's key.
  If that mutation published a file, the file stays: the stage no longer has the edits, and
  the same export sent again answers `PUBLISH_IMMUTABLE`. The agent must then publish a new
  version. Write-once meets at-least-once here; the mock has it too. Whether a replayed
  publish should be recognised is a design question (an ADR), not decided.
- **What PR 4 changed in ADR-031's and ADR-032's text (the user merged #29 with these in
  its description, but has not said the amendment is accepted: the ADR-031 row still says
  "not yet accepted" and changes only on their word).** (1) ADR-031 had a rollback keep "the session's workfile as the
  file's name". Blender cannot: after opening a checkpoint's copy it names the copy, and
  nothing in `bpy` renames an open file. The worker keeps the workfile's name and answers it.
  (2) A batch is made atomic by a copy: every `scene.mutate` saves the scene to the scratch
  dir first (background Blender has no undo to lean on), reopens it after a failed batch or
  a dry run, and keeps it as the checkpoint otherwise. So a mutation costs one save of the
  file. (3) Tokens the worker adds under `-32001`: `PARAM_NOT_FOUND`, `PARAM_READ_ONLY`,
  `UNSUPPORTED_TARGET`, `CHECKPOINT_FAILED`; `frame_range` without its expected range answers
  `EXPECTED_MISSING` (the mock's token). (4) `set_param` is strict where Blender is silent (a
  number outside the hard limits, a name it would change), a file-path property goes through
  the jail, a deleted collection hands its contents up, `export` names textures by absolute
  path and copies none. (5) Under ADR-032 as built, a read whose DCC work has started and
  that times out ends the worker too: the wording covers it, and the cost is the same as any
  crash (the respawn restores the newest checkpoint, the scene before the last mutation).
  The alternative, letting a read finish unanswered, leaves a hung read holding the DCC
  thread for good with pings still answered. (6) From Grok's first round: a commit point.
  A cancelled call moves no exported file into place, and a cancel that arrives while the
  files are being moved waits for the call (30 s at most) and gets its result, so "failed"
  never leaves a published version behind. (7) `export` refuses a file with none of the
  target's objects in it, and `delete_node` a collection in no scene's collections.
- **Known limits of PR 4, by measurement:** `pxr`'s `Layer.Export`, `Flatten` and their like
  hold Python's lock for the whole call (0.3 to 1 s per 100,000 prims), so the USD worker
  answers nothing during one and a single such call of about 90 s would get it killed by the
  watchdog; only a process of its own would lift that. Blender's operators release the lock.
  A cancel waits 30 s for a call that is moving its exported files into place; a disk that
  hangs longer and then recovers in the two seconds before the worker exits still leaves a
  published file behind a "failed" answer (Grok's second round; nothing stops a thread inside
  a file move).
  Not measured: a `--scratch-dir` on another drive than the workfile (no relative path
  exists between the two on Windows; what a checkpoint's copy then holds for a `//` texture
  path is untested: the probe needed a folder on `G:` and was not run).
- **The provenance header (user, 12-09: "Yes, build it after 34 is settled"; 12-10: "yes
  start that now"): built, and merged by the user on 12-10
  (https://github.com/byvfx/bjorn/pull/36, merge `4dbceac`).** (Copilot's first review:
  one comment, real, fixed: see below. Its second, on the last code push `3cbdf8b`: "No
  open issues". CI green on it on both runners.) Every message the host
  writes into an agent's session opens with two lines marked `[harness]`
  (`packages/orchestrator/src/provenance.ts`): the host wrote it, not a person, and its
  cause (the schedule or the person of `governance.initiator` and the publisher, a handoff's
  agent and the event it follows, an A2A task's agent, the host itself for the rollback
  notice, the approval and who gave it for a resume); then the task (a recipe's
  `payload.instructions`, an A2A task's `payload.goal`, otherwise only what the host asks)
  and that everything else quoted, and what a scene tool reports of a scene or a file, is
  data. Names from an envelope are quoted, escaped and cut (`named`, 120 characters), the
  event's id in the prompt's first line too, and the JSON block has U+0085, U+2028 and
  U+2029 escaped, so no string of an envelope begins a line of a message. From Copilot's
  review: a held call's `action_summary` is one line where it is built (`actionSummary`,
  `flat`), which is also what a person approves in the CLI and a webhook, and the resume
  quotes it and puts the call's result on one line. Prompt text only:
  no contract or wire change; spec section 7 has a paragraph on it. A hint to the model,
  not a control: scripted models do not read it, so the tests pin the text, not what a model
  does with it. A new message the host writes goes through `withProvenance` (AGENTS.md says
  so). The idea came from a Hermes gateway log line the user saw.
- **Where a session's workfile comes from (ADR-033, user 12-09: "Per agent"):** no producer
  of events named one, so a real agent's session had no scene. Now: the event's own
  `pipeline.workfile`, else the session's latest, else the agent's `workfile` template filled
  with the event's show, sequence and shot, else none. As built, for the user to know: the
  template fills in once, where the session has no workfile, and is then the session's like
  any other, so a template changed in `agents.json` reaches only sessions without one
  (telling the two apart would need a field in the state, a contract change);
  `bjorn run --workfile` moves a session; the word `unset` is refused there (it is the
  state's word for none), and an event that names it names none, so the session keeps its
  own (from Grok's round); a template that is that word does not load and one that fills
  in to it fails the event's try (from Copilot's review); a template has no version in it
  (one file per shot).

- **Phase 1 is on main (12-09).** It was built
  (user, 12-07) as seven PRs in this order, each with both reviews and the user's word to
  merge: (1) decisions + the four new contracts + the `@nats-io` client,
  branch `phase-1/decisions-and-contracts`; (2) the sidecar security layer (path jail,
  write-once publish, TCP token, jail flags); (3) `SidecarSupervisor`, path map and audit log;
  (4) the Pi Durable host, dispatcher, compaction and LLM routing; (5) the cron bridge;
  (6) the `bjorn` CLI, recipes and approvals; (7) the e2e acceptance tests and the section 9
  check-offs. The kickoff prompt is spec section 12.2.
- **Phase 1 progress (12-08):** PRs 1 to 6b merged to main (#6, #7, #8, #10, #11 the cron
  bridge, #17 the CLI, recipes and approval gate, #18 `bjorn workers` and `pnpm orchestrator
  --target show/sequence/shot`, ADR-026: one process per shot, a sequence later). **PR 7**
  (branch `phase-1/e2e-acceptance`): `tests/e2e`, every Phase 1 item checked off in section 9,
  and two gaps the tests found, fixed: the orchestrator never opened a workfile (now
  `SidecarSupervisor.attach` when a session attaches, 5.5) and never translated logical URIs
  (now `PathResolver.hostPaths` on every sidecar call, 6.6). It is PR #19, **merged on the
  user's word on 12-09** (merge `30a9a89`). Its last review round: mine found one bug, fixed;
  Grok's two findings are logged under the stop rule and belong to the next PR (below).
- **After Phase 1: PR #22, merged 12-09 on the user's word.** One sidecar per
  session (ADR-027) and an event's failed tries counted apart from the bus's deliveries
  (ADR-028), both accepted by the user on 12-09; spec section 5.11 has the detail and 5.2, 5.4,
  5.5, 5.10 and 6.1 are amended. It also takes the four leftovers of #19's reviews. Both
  reviews (mine, and three rounds of Grok's) are in the 12-09 log entry.
- **Session ids carry show and sequence now:** `pi_sess_<dcc>_<show>_<sequence>_<shot>` for
  `bjorn run`, the shipped schedules and the orchestrator's supervisor (fixed in #17).
- **Decided for Phase 1 (user, 12-07):** ADR-020 (the NATS client is `@nats-io/transport-node`
  + `@nats-io/jetstream`; OQ-007 closed), ADR-021 (TCP token in `VFX_SIDECAR_AUTH_TOKEN`,
  missing or wrong answers `-32600` detail `UNAUTHORIZED`; OQ-006 closed), ADR-022 (new
  repeatable sidecar flags `--allowed-root` and `--publish-prefix`).
- **Pi Durable is a real package:** `@earendil-works/pi-durable` (1.8.0, MIT, Node >= 22.19,
  "experimental: the API changes without notice"). Pin it exactly. Its SQLite storage uses
  `node:sqlite`, which this repo's Node 22.23 has. One process per storage file, no
  cross-process locking, which is what the spec's per-session lease is for.

## Waiting on the user

- **ADR-048, the shot record's schema and the tracking gate, is accepted (user, 12-24: "Accept
  ADR-048"; spec 6.14); the schema and the joining of its flags are built, the gate is not.**
  The schema is merged (https://github.com/byvfx/bjorn/pull/93). The orchestrator adds the
  record's `content_flags` to every run of the shot, and one that is missing, unreadable or
  invalid means local only (user, 12-24: "Local only for all three"), merged in
  https://github.com/byvfx/bjorn/pull/95. With it a shot with
  no `shot.json`, such as `SYNTH/s000/sh000`, runs on local models only until a person writes one
  with `content_flags: []`, and the live `agents.json`'s local fallback, `qwen3:14b`, is not
  installed in Ollama there. A flag or
  `local_only` on one event's own envelope stays on its session for good (user, 12-24: "For
  good, no lift"; 6.14): in https://github.com/byvfx/bjorn/pull/96; the merge waits on the user's
  word. What to know: a handoff made while the shot has no
  valid record is `local_only`, so it restricts the next agent's session for good; write the
  record before a shot's first run. A tool's `suggested`
  sits beside `gate`, not in it (user, 12-24), so a gate is always a person's. `frames` includes
  the handles and `handles` says how many; `content_flags` left out means nobody has said, and
  is read as flagged. BjornIO stays a repository of its own for now (user, 12-24), and the two are
  kept in step by this record: BjornIO writes each shot's facts in it (byvfx/bjornio#10) and
  tests them against this contract (byvfx/bjornio#11), and `tools/shot/shot_create.py` makes the
  shot from them (branch `shots/create-from-facts`, 12-28). What to know: a shot is made once, so
  flags said in BjornIO afterwards are put in its `shot.json` by hand (run again, the script lists
  the differences); a facts file is never typed over; the plate must be in
  `<sequence>/<shot>/in/plate`, BjornIO's folder setting `{sequence}/{shot}/in/{kind}/{name}`; and
  a shot with more than one plate is tracked only with `-Plate`, since the record does
  not say which is the hero; `track_run.ps1` stops where nobody has said the content flags; and a
  track made before 12-28 is taken as one at 24 fps, so it comes into no layout at another rate. It is
  still the trial, a script: `bjorn shot create`, by the workers' ops (6.11), is not built. The old
  copies in `C:\BjornLive\tools` can go once this is merged.
- **An agent took its own sublayer swap for a wrong guess** (12-26): the pinned scene line,
  `sublayer_stack` in `scene.inspect` on `/`, and the sublayers before and after in
  `diff_summary`. Merged by the user, 12-26 (https://github.com/byvfx/bjorn/pull/98).
  Code mode (ADR-049) is a draft the user parked ("much later", if at all), not in the repo.
- **ADR-047, the `bjorn` command and its page, is accepted (user, 12-23: "accept adr
  -047"; spec 5.14); the command is built, the page is not.** The rename from `harness` to
  `bjorn` is merged (12-23, https://github.com/byvfx/bjorn/pull/90; OQ-017: "rename out right"):
  script, usage, `HARNESS_*` as `BJORN_*` with no fallback (an old one set is warned of), the
  cockpit, the docs site, AGENTS.md, `codereview_v2.md`, and `C:\BjornLive\tools`'s scripts; the
  wire's names stay (`harness.control.workers.*`, `harness_control.v1`, `source_agent`
  `harness_cli`). Not decided: whether the page comes before or after the rest of the demo. The
  page is local, one person on one machine, for now (OQ-018). OQ-019 and OQ-020 left to "the
  most pragmatic approach": a release brings `nats-server` (Docker stays for development and
  CI), and `bjorn_cli.v1` comes with the first page that reads `--json`. Pi Roam, the model,
  is in `C:\Users\brand\AppData\Local\Pi\install`; not forked.
- **Plates with camera info (user, 12-22: "i should have some plates with camera info around
  we could test").** Where they are, so their EXR headers can be read (Nuke's Read metadata
  and the `OpenEXR` package both work here) and `track_shot.py` can take the lens and sensor
  from them. The Meta drive's headers are not read: they are client work.
- **ADR-036 is accepted as a direction (user, 12-10: "accept the shape and the file
  first", with a note that it may change with testing and hardening), and is not to be
  built now.** The user, as a user of the harness: it should "not just only do shots" but
  help with "the ingestion and pipeline creation, shot creation", and "I'm not asking now.
  Right now we're getting down the foundations". Spec section 6.11 has the shape: shot
  creation first, as a command with no model in it; ingest second, an agent that proposes
  a manifest a person approves and a step with no model applies; show setup last, proposed
  by an agent and never applied by one; a shot record for a shot's facts (today an event
  that names no frames gives its session `[1001, 1001]`), which is a file in the show's
  tree first and a tracker adapter later (OQ-014, answered, open to change); a target
  above the shot for ingest. A shot's first workfile is a file copied from the show's
  template, then set to the shot's facts by the ops the workers have, so no wire change
  (OQ-015, answered 2026-12-10, open to change; Resolve's template is settled when it is
  built). Still open: when any of it is built (no phase is in section 9 for it).
  Because the user expects it to change, each part is put to them again when it is built
  and is not built from the section alone. What it asks of the work in hand is in the
  section's last item (do not assume a target is a shot where a show would do; a missing
  workfile stays a named reason).

- **ADR-035 is accepted (user, 12-10: "adr is good, resolve only"): DaVinci Resolve as a
  worker kind, `resolve`, and no kind for Fusion Studio (OQ-012 resolved). It is built in
  Phase 4 (user, 12-14, ADR-042), after Nuke and Houdini. Still the user's: OQ-013, and
  what its acceptance criterion is. Nothing is built.** The user
  asked for Resolve in the stack (a Studio licence is on this machine) and for the probes
  and a draft. Spec section 6.10 has the shape and every measurement (Resolve Studio
  21.2.0.6): it runs with `-nogui` and an outside Python 3.12 attaches 27 s after the
  launch; with its interface a software-update dialog made the API answer `None` with no
  error; a second instance exits; the workfile would be an exported project (`.drp`), and
  the same export the batch's copy and the checkpoint (0.17 s to write, 2.8 s to restore, on
  a 42 KB project); Fusion sees the EXR's layers; a missing file imports without a word.
  To decide: OQ-013 (a second Resolve session on a machine: refused, which is what the
  ADR does until told otherwise, queued, or its own machine), and where the worker sits in
  section 9 (a phase of its own, or with Phase 4's licensed DCCs); the ADR has it after the
  first live run. The contract change (`resolve` in the four kind enums, `resolve.>` in
  `VFX_EVENTS`, a `ResolveContext`) is made when the worker is built. The probe's project was
  deleted from the user's local database and Resolve was quit.
- **Nuke on this machine is Nuke Indie 17.1v3 since 12-22 (the measurements below are of
  17.0v3, which it replaced; the worker's tests pass on both). 17.0v3: the user reactivated its licence on 12-10
  and it was probed in terminal mode (`Nuke17.0.exe --indie -t script.py`, Python 3.11.11,
  about 3 s a start). Decided (user, 12-14: "build on indie"): the Nuke worker is built
  and tested on Indie, given the limit below.** The build says it expires on 2026-12-21: a
  routine quarterly expiry on Indie (user, 12-15), not a deadline to plan around. Measured, with
  the scripts in `C:\BjornLive\tools` (`nuke_probe.py` and `nuke_probe2` to `4`):
  - **Indie hands Python 10 `Node` objects, then `None`** ("The Indie mode 10-node limit
    for Node objects accessible in Python has been reached. Returning None." on stderr,
    no exception). It counts every object handed out, the same node twice counts twice,
    and dropping the references, `gc.collect()` and waiting give none back. The nodes are
    still made: 25 asked for, 10 objects, 25 in the script. `nuke.allNodes()` answers 10
    of 15 and then an empty list; `nuke.root()` is not counted. A `nuke.tcl()` call
    starts the count again. That is a licence limit, so a worker that calls TCL to get
    round it is the user's call and Foundry's terms', not a design choice of mine.
  - Without `Node` objects everything a worker needs answered, by name: `nuke.tcl` creates,
    connects, lists (`nodes`, `class`, `knobs`, `channels`, `input`) and deletes,
    `nuke.knob("node.knob")` reads and sets, `nuke.execute("name", first, last)` renders.
  - Reads: the shot's EXRs give 8 layers and 21 channels (`ViewLayer_Combined`, ...,
    `ViewLayer_hero_mask`), and `rgba` is empty: a Blender multilayer EXR needs a Shuffle
    of `ViewLayer_Combined` before a Write of `rgba`, or the Write fails with "No channels
    selected". A Read of a file that is not there fails at render ("Read error: No such
    file or directory").
  - Renders: 24 EXR frames in 0.55 s, a 24-frame `.mov` in 0.58 s, all 21 channels to one
    EXR and back. 4096 x 3112 renders, 4097 x 3112 is refused ("not allowed in Indie
    mode. Maximum allowed pixel count is: 12746752").
  - Scripts: a save asked for as `.nk` is written as `.nkind`, encrypted ("Nuke Indie mode
    encrypted text"); `scriptSaveAs(overwrite=0)` refuses a file that exists; reopening
    took 0.04 s. `scriptOpen` of a plain `.nk` is refused in Indie's terminal mode,
    `scriptSource` of one works. So a checkpoint is a `.nkind` here and a `.nk` on a full
    licence: a worker's tests cannot share workfiles between the two.
  - Undo is off in terminal mode (`nuke.Undo.disabled()` is true, and `undo()` then does
    nothing, silently). After `nuke.Undo.enable()`, `begin`, edits, `end`, `undo()` takes
    back a batch made by TCL or by Python. One run ended in a segmentation fault at exit
    after undoing a node whose Python object was still held.
  - Not measured: a full Nuke licence (none here), a cancel during a render, a script of a
    real size, the frame server.

- **The review bake-off is decided (user, 12-09): Copilot, Grok off.** Its replays
  (https://github.com/byvfx/bjorn/pull/31, /32 and /33) are closed unmerged and their
  `eval/*` branches deleted, on the user's word (12-09); the closed pull requests keep the
  commits and Copilot's comments. **The two findings left of it were run on 12-10, both are
  real, and both are fixed in https://github.com/byvfx/bjorn/pull/40, merged (`6eae71b`, the
  user's word 12-10) after Copilot's four reviews: its first two each found one real bug
  in the publish fix, both fixed, the last two nothing.**
  (1) The ack wait running out during a long preparation (#31): on a live bus, a start and
  an open that each end within the wait and together outlast it got the event delivered a
  second time. Harmless as it was (handed back as busy, the first delivery's ack settled
  it), but 5.11 says `prepare` extends the wait: the dispatcher now signals on a timer
  while `prepare` runs, a quarter of the consumer's `ack_wait` (`workingIntervalMs`). A
  model request longer than the wait still gets the same harmless second delivery: the
  timer is `prepare`'s alone, and widening it to the turn is the user's call. (2) Two
  sidecars into one publish version (#32): the second one's file landed in the first's
  version folder, or over its file. `FileBatch.commit`, given the worker's jail, now takes
  a version folder by making it and places an unversioned published file whole and never
  over another; the loser answers `PUBLISH_IMMUTABLE`. The Claude cloud review was never
  run. The scores are in the 12-09 log entry "Copilot's reviews of the replays".
- **PR 5 (https://github.com/byvfx/bjorn/pull/34) is merged (`e0c4a7d`, the user's word
  12-09), and #30 with it.** Grok's last round and Copilot's three reviews were handled
  first (the third, on the last code push `d9be3f1`: "No open issues"), on green CI. It
  also fixes the bug Copilot's replay review found: a dry run of an `export`
  in the Blender worker now refuses the `frame_range` the real call refuses.

- **Two things the header's review turned up and left, for the user to weigh.** (1) The
  pinned system block (`pinnedInvariants`, `compaction.ts`) repeats the current event's id
  and each `auth_scope` entry unquoted, and the contract lets both be any non-empty string.
  Whoever can publish an event can already set its instructions, so it adds little today;
  putting them through `named` is a small change of its own. (2) A handoff writes the
  finished event's artifact path into the next recipe's instructions (the `{artifact_uri}`
  placeholder), so one agent's choice of file name is text in the next agent's task. The
  path jail bounds where the file is, not how it is named.

- **Superseding an older staged version (from Copilot's review of #34):** each sweep
  publishes a new version of the layout and the USD agent stages it beside the older ones.
  The recipe now stages it as the strongest sublayer, so the new version's opinions are the
  ones validated (staged weakest, an older version hid a broken path in a newer one: pinned
  in `test_usd_worker.py`). The older versions still pile up in the session's stage, and a
  prim a newer version dropped is still there. Taking a sublayer out needs an op the wire
  does not have (an ADR row first): the user's call. Nothing is exported from that stage
  today, so the cost is a stage that grows and is not what a commit should hold.

- **An audit line for a published handoff?** The audit log has none: `AuditKind` has no kind
  for it and a new one is a contract change (an ADR row first). Today the next agent's
  `event_received` line, in the same trace, is the record. Not proposed yet.

- **ADR-023 is proposed:** spec section 5.9 lists what the four new contracts settle that the
  spec's examples leave open (required keys of `agents.json`, the two optional jail keys of
  `path_map.json`, the audit line's required fields and open `data`, recipe parameter types).
  The 5.7 example's `"error_code": null` became "left out", to keep absent-not-null.
- **ADR-019 is still marked proposed.** The user merged Phase 0 but has not said the ADR is
  accepted; its row in section 10 changes only on their word. The spec's prose leaves wire details open that schemas
  can't. Section 6.7 lists every choice made; the contracts and tests already follow it. The ones
  most worth a look: a failed `scene.validate` answers `-32002` (never `passed: false`); a
  cancelled call answers `-32001` detail `CANCELLED` (OQ-008); which calls take the lock and
  which are cached for `-32006`; the lock is checked before the cache, so a replay sent while
  a locking call runs answers `-32005`; the idempotency cache follows the scene (a rollback
  restores the checkpoint's keys, `scene.open` forgets them); the server keeps it in memory, and
  a sidecar that writes its checkpoints to disk (the mock, OQ-009) keeps their keys across a respawn.
- Open questions in spec section 11: OQ-005 (64-bit ComfyUI seeds against the 2^53 − 1
  integer cap), OQ-008 (a code for cancellation), OQ-009 (mock checkpoints are in memory;
  Phase 1 needs them on disk, PR 3).
- **Left open by #22's last review:** the dispatcher knows "the event under way, delivered
  again" by its idempotency key, not by the bus's message. A second message with the same key
  (a publish past the stream's duplicate window) that reaches its last delivery while the
  first is in its turn is handed back and dropped without a dead letter, and a failure of the
  first is then dead-lettered early. The fix is the stream sequence on `BusMessage`.
- **OQ-011, opened by ADR-027:** every session named by `bjorn run --session` keeps a DCC
  process (and a licence) until the orchestrator stops. Decided (user, 12-14): left to the
  TD, with good defaults shipped. The keys and the defaults are ADR-045, accepted the same day, not built.
- **Left open by ADR-028:** a message whose last delivery (the 250th) ends with the host dying
  or with the dead-letter stream out of reach is still dropped by the bus; events are not
  expired by `ttl_sec`.
- **The retry bug found while building #22 (older than it), fixed in PR #23 (merged 12-09 on
  the user's word):** an event that
  failed after its prompt was placed (a turn limit, say) and whose session completed another
  event before its retry ended `nothing_to_answer` on every retry, until it was dead-lettered
  at `max_attempts`. A single-session shot can hit it. With #23, `PiHost.#runEvent` sends the
  prompt again when a continue finds nothing to answer, and says what the host knows of the
  changes the event had made: no rollback dropped them (a later event may have changed them,
  which the host does not track), or a rollback did (then redone once, counted as a redo). No
  change to the wire. Still open from its reviews: the host does not track what a later
  event did to the scene, so the note has the model inspect it first.
- **A design question from PR 4:** the session lease lives in the session's own Pi Durable
  store, which has no cross-process lock, so two live hosts racing for one expired lease can
  both take it. PR 4 shrinks the window to milliseconds (lease before recovery); closing it
  needs a lock outside the store (a lock file beside it, or NATS KV). Only matters if two
  orchestrator processes ever share a sessions directory.
- **From PR 5:** the loader refuses two schedules with the same idempotency template even
  when their crons never meet (kept on purpose; the message says to add `{{schedule_id}}`).
- **From PR 6b, the replay policy:** each shot's orchestrator has its own durables, and a new
  one replays VFX_EVENTS' seven days. That runs an event sent before the shot's orchestrator
  first started, but also dead-letters again any non-envelope in that history (VFX_DLQ dedups
  for 15 min only), and nothing expires an event by `ttl_sec`. The fix (a start time for new
  durables, expiry by `ttl_sec`) is the user's call.
- **Also from PR 6b (Qwen):** `pi_sess_<dcc>_<show>_<sequence>_<shot>` joins with `_`, which a
  name may hold, so `a_b/c/d` and `a/b_c/d` name one session. Scratch dirs, sockets and durables
  carry a hash now; the session id is #17's convention, so changing it is the user's call.
- **From PR 7, where a workfile comes from:** a session's workfile is the latest an event named
  in `pipeline.workfile`. `bjorn run --recipe` and the cron bridge name none (recipe.v1 and
  schedules.json have no field for one), so a shot whose first event is a recipe or a schedule
  has no scene open, and its scene calls answer `NO_SCENE_OPEN`. Adding a workfile (template) to
  recipe.v1 or schedules.json is a contract change, so an ADR first: the user's call.
  Since #22 such a session has no scene at all, never another session's, and two sessions on
  one workfile each have their own copy and checkpoints.
- The old checkout. Work is in `C:\Bjorn` since 12-08 (the app cannot make a worktree on a
  network drive). The copy on the `G:` share is still there, on the merged branch
  `phase-1/e2e-acceptance`, and on 12-09 two sessions pushed to #19 at once, one from each
  copy: deleting the G: copy is the user's call. The share's
  workarounds (`nodeLinker: hoisted`, the built `nats-init` image, see Gotchas) are harmless
  on C: and still in place.
- **ADR-024 is proposed (12-08), notes only:** Bjorn is to orchestrate the user's own tools too.
  Spec section 6.8 has the shape: BIF (`byvfx/bif`, the USD scene assembler; Ivar is its
  renderer and lives inside it) as a sixth worker kind `bif` beside `usd`; Floki (`byvfx/floki`,
  the EXR review player) first as a review surface on the approval subjects, later a worker kind
  `floki` for image checks; each behind a Python adapter on `vfx_sidecar_common` (OQ-010 is the
  alternative). Nothing is built for it before Phase 5 and no contract changed. To decide:
  accept the ADR, and OQ-010 before the first adapter.

## What is built

- `packages/contracts`: seven JSON Schemas (the envelope, app state, RPC protocol, and since
  Phase 1 `agents_config`, `path_map`, `audit_entry`, `recipe`) with zod and pydantic mirrors, a `MODEL_REGISTRY` on
  each side, and `effectiveRoutingPolicy` / `effective_routing_policy` (any content flag means
  `local_only`).
- `packages/sidecars/common-py`: the server (lock, idempotency cache, timeout, ping, cancel,
  progress, the standard CLI flags; Unix socket 0600 or loopback TCP). Since Phase 2's PR 3
  also `CheckpointStack` (`checkpoints.py`): the checkpoints of one workfile, their
  idempotency keys and their file in `--scratch-dir`, for the mock and the USD worker.
- `packages/sidecars/usd-worker` (Phase 2's PR 3): the OpenUSD sidecar. `worker.py` (open,
  inspect, the five ops a stage has, validate, checkpoints), `values.py` (JSON to typed USD
  values, strictly), `rules.py` (the three rules), `export.py` (the commit merge, the
  flattened subtree, relative asset paths, the batch's temporary files). The shipped
  `agents.json` starts it: `pnpm orchestrator` comes up with the `usd` sidecar, and with the
  `blender` one where `blender` is on the PATH and its dependencies are installed.
- `packages/sidecars/blender-worker` (Phase 2's PR 4): the sidecar inside
  Blender. `worker.py` is the bootstrap Blender runs, `install_deps.py` fills
  `.deps/py<XY>` (gitignored) with pydantic and jsonschema at `uv.lock`'s versions,
  `vfx_blender_worker/` has the worker, `params.py` (JSON to an RNA property, strictly) and
  `rules.py` (the four rules). In common-py with it: `dcc_thread.py` (`DccThread`),
  `runner.run_beside`, `batch.py` (`FileBatch`), `EXIT_ABANDONED`.
- `packages/sidecars/mock-worker`: all ten ops on an in-memory scene, checkpoints (last 10),
  rollback, faults `validation_failed`, `cook_timeout`, `vram_oom`.
- The sidecar security layer (PR 2, on main): path jail, write-once `/publish/`, the TCP token
  checked (ADR-021), `--allowed-root` and `--publish-prefix`.
- `infra/`: NATS 2.15 (Dependabot #2, merged) with `VFX_EVENTS`, `VFX_APPROVALS`, `VFX_DLQ`.
- `packages/orchestrator`: the supervisor, client, path map, audit log and redactor (PR 3, on
  main); agents, routing, model catalog, state helpers, compaction, the dispatcher and `PiHost`
  (PR 4, #10); `bus.ts`, the JetStream side of the dispatcher: `busMessage`,
  `JetStreamDeadLetters`, `consumeEvents` (PR 5, #11). The Pi host tests run the real mock
  worker with pi-ai's faux providers standing in for Ollama and OpenRouter.
- `packages/cron-bridge` (PR 5, #11): `schedules.json` (5.1's example), its own cron matcher
  in each schedule's timezone, the deterministic envelope per fire, the 5-minute lookback (a
  fire whose publish failed is retried for 10);
- `packages/cli` (#17): `pnpm bjorn run|schedule|sessions|approve|reject`, `recipes/*.yaml`
  with a `recipe` key in schedules.json, and the approval gate in `PiHost` (section 5.10). The
  workspace packages resolve by name through `tsconfig.json` paths, the vitest alias and
  `tools/workspace-packages.mjs`: add a new package to all three. `pnpm cron-bridge [--once]`
  runs the bridge.
- An approval request names the preview its event rendered (12-18, https://github.com/byvfx/bjorn/pull/77,
  merged 12-20; no change to the wire). `PiHost` keeps the newest `preview_uri` a mutation of the
  event answered in its `outputs` (`PendingEvent.preview`, with the process that rendered it; the Nuke worker and
  the mock answer one) and puts it in the request as a logical URI where the path map holds it. It
  is dropped when the scene it shows is gone: a `scene.checkpoint` rollback, a sidecar
  restart, the workfile opened again, a takeover's rollback, another event's mutation or
  rollback while the event waits for its retry. A request already sent keeps the preview it had. `bjorn approve` lists it on a `preview:` line under the
  request (this machine's path through `--path-map`), and `--json` has `preview_uri` and
  `preview_path`. The cockpit shows it under the request with a button that opens it
  (https://github.com/byvfx/bjorn/pull/79, merged 12-21; the user, 12-20: "Guarded Open button";
  the guard is `core.look_at`, ADR-040 has it). The user pressed it in Blender 5.2 on a live Nuke
  comp's `out.mov` (12-21): it opened.
  Not done: after a sidecar restart mid-event
  the redo holds a second call, so one trace has two open requests; a retried event whose
  session moved to another workfile meanwhile has its held call run in the old one (a bug
  older than this, log 12-20); the Nuke worker removes
  the file an open request names when the same Write is previewed again. The timeouts of
  `test_a_frame_range_nuke_does_not_count_to_is_refused_at_once` seen here were the worker's
  fault, fixed in https://github.com/byvfx/bjorn/pull/78: a range of more than 1,000,000
  frames is refused before Nuke lists it (Gotchas has the measurement).
- #18 (on main): `harness_control.v1`, `WorkerControl` (`control.ts`),
  `startOrchestrator` and `main.ts` (`pnpm orchestrator --target ...`), `bjorn workers`.
- The docs site (#20, merged 12-09): 27 pages in `docs-site/`, MkDocs Material with a
  provisional look (`tokens.css`; the user is doing the brand: the mark is the 9G paw "for now", its sources in the untracked `brand/current`), `docs.yml` builds it strictly
  and publishes to <https://byvfx.github.io/bjorn/> from main (Pages is set to "GitHub
  Actions" since 12-08). The README was rewritten with it. Not decided: a LICENSE (the repo
  has none).
- PR 7 (#19, on main): `tests/e2e` (the seven acceptance criteria on a live bus; the
  kill-mid-turn and SIGTERM tests run the orchestrator as a child process),
  `SidecarSupervisor.attach`, `PathResolver.hostPaths`, `OrchestratorOptions.leaseTtlSec` and
  `paths`.
- PR #22: `SidecarSupervisor` keeps a sidecar per session (`ensure` starts one at a
  session's first event; `sidecarName` names its scratch dir and socket), `PiHost` drives the
  session's own, the dispatcher counts failed tries in memory and hands back busy, lease-held
  and queued messages uncounted (`max_deliver: 250`, `max_deliveries_exceeded` on the last
  delivery), and `bjorn workers` takes `--session` (`Worker.session_id`, `AMBIGUOUS_WORKER`).
- CI runs vitest and pytest on ubuntu (Python 3.11, with the live bus, so the e2e tests run
  there; since PR 4 with Blender 4.2.23 and 5.2.5, downloaded, checked against Blender's
  checksums and cached) and windows (Python 3.12, live-bus and Blender tests skipped). So on
  Windows the Blender tests only run on this machine: set `VFX_BLENDER` and
  `VFX_BLENDER_SMOKE` (AGENTS.md has the paths' shape) before `uv run pytest` and `pnpm test`.

## Not built yet, on purpose

- One orchestrator process for a whole sequence (ADR-026: later).
- A real orchestrator restart waits out its sessions' leases (120 s) before it takes them over:
  a new process is a new owner. The e2e test sets `leaseTtlSec: 5`.
- Agent harness optimization (user, 12-08: in the plans, not in Phase 1). Four issues: #12
  (full agent traces per `trace_id`; its check is done, 12-09: Pi Durable keeps every entry
  after a compaction and `Conversation.entries` reads them, an entry does not name its event
  and the messages as sent after pruning are not stored, so it is a reader to write, after
  Phase 2's first sidecar), #13 (a scored eval set on real
  local models), #14 (a scene digest before the first model call), #15 (a Meta-Harness style
  optimization trial on one agent, go or no-go at the end of Phase 2). None changes the wire.
  Until then: when an agent misbehaves, look for a gate in host code before a prompt change.

## Gotchas

- `pxr` (usd-core 26.11), each found by running it: `attribute.Get()` answers the schema's
  fallback for an attribute that only has time samples (ask `GetNumTimeSamples()` first);
  `attr.Set(True)` on a double stores `1.0` without a word; `UsdUtils.StitchLayers` unions
  time samples and has no per-field callback in Python; `Sdf.NamespaceEdit.Reorder` raises
  and applies anyway (not used); `stage.Flatten()` turns instances into references to
  `over "Flattened_Prototype_N"` root prims; `Usd.Stage.Open(path)` answers from the layer
  the process already holds, so a test that reads a file written twice drops its first stage
  before the second read; `Sdf.Layer.FindOrOpen` of a missing file is `None`, of a file that
  is not a layer a `Tf.ErrorException`. `pxr` prints composition warnings to stderr
  (`Warning: in _ReportErrors`): noise in pytest's output, not failures.
- `bpy` (4.2 and 5.2 behave the same here), each found by running it: `bpy.ops.*` operators
  release Python's lock while they work, `bpy.data.libraries.write` does not;
  `save_as_mainfile(copy=True)` leaves `bpy.data.filepath` alone and rewrites the copy's
  relative paths; after `open_mainfile` of a copy the copy is the file, for good; a failed
  `open_mainfile` raises `RuntimeError` and leaves the scene; a datablock nothing uses is not
  saved (an image, an object in no collection, a camera's data); a number outside a
  property's hard limits is clamped silently and a taken name numbered; setting
  `frame_start` past `frame_end` moves the end too; a script Blender runs with `--python`
  that raises still exits 0 (the bootstrap calls `sys.exit` itself); `wm.usd_export` has
  `export_textures` in 4.2 and `export_textures_mode` in 5.2; an animated export costs about
  0.5 ms a frame on a scene of 300 dense meshes, which is how the tests make a call that
  runs as long as they need.
- Nuke (Indie 17.0v3), each found by running it (12-18): `nuke.execute` lists every frame of
  its range before it looks at the Write, about 8 bytes a frame, so `[1, 2^30]` cost 8 GB and
  5 to 10 s to refuse a file that takes one frame; the worker gives it no range of more than
  1,000,000 frames (`MAX_RENDER_FRAMES`). **Not fixed, for the user to weigh:** a Read's
  `last` knob costs by the range too (2.45 s to set it to 2^20, 58.8 s to 2^24, no answer in
  90 s at 2^28), and `set_param` passes the number on as it is. A bare number as the last
  word of Nuke's command line is taken as a frame range and never reaches `sys.argv`.
  On 17.1v3 (12-24): an EXR whose one channel is `V`, as Blender writes a grey image, is read as
  `forward.v`, with nothing in `rgba`; a Keymix whose mask channel is not there renders without
  an error; an H.264 movie 56, 64 or 72 pixels high ends the process (`0xC0000094`), of a
  Constant too, where 48, 128 and the sizes from 360 to 2160 tried are written.
- A shell heredoc that writes a Python script halves its backslashes on this machine: write
  an edit script with the Write tool, not `cat <<EOF`, when it holds `\n` in a string.
- Network share: pnpm can't link there, so `nodeLinker: hoisted` and no workspace link;
  `@vfx-harness/contracts` resolves through `tsconfig.json` paths and the vitest alias. A new
  TypeScript package that imports another needs the same two entries. An entry point run by
  plain Node (`pnpm cron-bridge`) needs `--import ./tools/workspace-packages.mjs`, a resolve
  hook that does the same mapping.
- Stacked PRs: retarget one to main as soon as its base merges, or it can be merged into the
  dead base (#9). Open new ones against main.
- Docker Desktop can't bind-mount from the share, so `nats-init` is an image built from
  `infra/nats/`. After editing a stream file, `pnpm bus:up` again (it rebuilds and updates).
- `pnpm bus:up` is two commands because `docker compose up --wait` exits 1 when a one-shot
  service exits, even with code 0.
- A Windows venv's `python.exe` is a launcher: the PID a parent sees is not the worker's PID
  (`worker.ping` reports the real one). The Phase 1 supervisor must reap by process tree.
- pydantic models reject `None` for an optional field: leave the keyword out.
- A `-32602` response carries a pydantic message only for the error types listed in
  `_INPUT_FREE_ERRORS` (`server.py`); every other type is named by its type, because pydantic
  quotes the input in some messages. A validator in `vfx_contracts` must not quote a value in
  its `ValueError`.
- pi-durable: a document type must be a `type` alias (an interface fails `JsonObject`); the
  draft `tx.doc()` returns is dead after its commit (copy out with JSON, not `structuredClone`);
  a faux tool call needs `stopReason: "toolUse"`; opening a store to write recovers its tasks,
  so look at a lease with `readOnly: true` first.
- Since #22 a sidecar's scratch dir is `<scratch root>/<session_id>_<hash>`. A folder named
  `<dcc>-<show>_<sequence>_<shot>_<hash>` is from before and can be deleted (its checkpoints
  are not read any more).
- Several orchestrators share `logs/audit.jsonl`: on a new day's first write a process whose
  remembered day is stale may append the other's first lines to yesterday's rotated file.
- Windows has no signals: only Ctrl+C in the orchestrator's own console stops it cleanly; a
  `taskkill` without `/T` leaves its sidecars running.
- pytest takes ~105 s with `.venv` on the share and ~36 s with `UV_PROJECT_ENVIRONMENT` on a
  local disk.
