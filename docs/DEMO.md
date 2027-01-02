# The demo: a client's delivery to a comped shot

The user, 2026-12-15: "create a over all work flow to really demo everything", from them
driving it over MCP, through BjornIO bringing in the plate and the track, the scene being
built, the artist's adjustments and the renders, to a comped shot. Agreed by the user on
2026-12-21 ("Demo first"): it goes ahead of `houdini-worker`. What it asks of Bjorn itself is a
decision row first.

The line it should leave people with: **the artist decides three times (what came in, the
look, the final) and works in their own Blender. The rest runs, is checked, and can be traced.**

## The shot

`SYNTH/s000/sh010`, a new shot, so that making one is part of the show. 24 frames, 640 x 360,
as `sh000`. An invented client sends, under messy names:

- a plate, 24 EXR frames, rendered from a Blender scene without the hero object;
- a matte of the background, to put a new one in;
- an email: which shot it is, "misty forest at dawn behind it", and no track from them.

The track is ours (the user, 2026-12-22): the delivery comes in through our own tools, then
tracking, where the shot needs it, and the models go out at the same time. Rendering the plate
ourselves means we know the camera that shot it, so the solve is measured against it, and
nothing needs a licence. Say on screen that the delivery is invented. A real plate is the
second version, once this one runs clean: the Meta drive (`M:`) has about thirty HD plates
(names only in `C:\BjornLive\meta_scan`). They are client work: never in a repository, and no
frame of them goes to a cloud model.

## The flow

```mermaid
flowchart LR
  you([You, in an MCP client]) --> front[MCP over the bjorn command]
  client[Client's folder and email] --> bio[BjornIO]
  you --> bio
  front --> layout
  front --> comfy
  front --> nuke
  bio --> ok1{{You approve what came in}}
  ok1 --> create[Shot made from the show's template]
  create --> track[Track: Blender solves the camera, lines it up with the set]
  track --> artist([Artist adjusts in Blender])
  artist --> layout[Blender agent: check, publish]
  layout --> usd[USD agent: stage the shot]
  artist --> render[Render the saved scene]
  ok1 --> comfy[ComfyUI agent: background]
  render --> nuke[Nuke agent: comp, preview]
  comfy --> nuke
  nuke --> ok2{{You approve the final}}
  ok2 --> out[BjornIO: out under the client's name]
```

| # | What people see | What does it | Today |
| :-- | :-- | :-- | :-- |
| 1 | You type "a delivery came in for SYNTH, bring it in" | BjornIO's own MCP server, then `bjornio.py scan` with Gemma on this machine | Scan works, typed. **BjornIO has no MCP server** |
| 2 | Messy names beside ours, with the evidence and the pictures. You fix one, tick the rest | BjornIO's review page | Works for plates and mattes. A track (when a client sends one) is its own kind (byvfx/bjornio#7, merged 12-22) |
| 3 | The shot's folders and scenes appear, the camera is solved from the plate, and it sits in the scene with the plate behind it | `shot_create.py`, `track_shot.py`, `import_track.py` in `tools/shot` | Built 12-22 on `sh010`, no model in it. Tracking needs the plate alone; a roto, where one came, checks the line-up |
| 4 | You open the scene, place the hero, save. You leave a scale unapplied, on purpose | Your own Blender, with the cockpit panel | Works |
| 5 | You send it. It is refused, nothing is published. You ask why, apply the scale, save, send again | Blender agent, then the USD agent stages the new version | Works, seen live on 12-11. **The audit log does not say which object failed** |
| 6 | "Render it" | `C:\BjornLive\tools\render_shot.ps1`: renders the saved scene to the next `render/lighting/<version>` | Works, by hand (12-21). The Blender worker refuses to render. **No `bjorn` command starts it,** so a chat cannot |
| 7 | "Misty forest at dawn" becomes a background picture | ComfyUI agent | Works, one frame only |
| 8 | Plate, render and background come together in Nuke, checked for missing files and layers | Nuke agent, `recipes/nuke_shot_comp.yaml` | Works on `sh000` (#75). Approved and published 12-21: Gemma 4 12B's (`publish/comp/v001`) and Haiku 5.5's (`v002`). `sh010`'s script, keyed by the client's roto, has its own recipe, `nuke_shot_comp_roto`: Haiku 5.5's comp with it was approved and published 12-30 (`publish/comp/v001`) |
| 9 | The run stops and waits. You look at the preview and approve | `bjorn approve`, typed by you | Works. The request names the preview, and the cockpit opens it (#77, #79) |
| 10 | The comp goes back under the client's name, and one question traces it to the clip they sent | `bjornio.py send`, `trace` | Works for one file, so send a movie. **The trace stops at our own work** |

Steps 5 to 8 are the part no chat with an application does: nobody is watching, a bad scene is
stopped, and published versions are never written over.

## What has to be made, in this order

The comp comes first because it is the least proven piece, and the one the demo ends on: the
Nuke worker has passed its tests, but no real model has driven it. The expiry the Nuke Indie
build shows (2026-12-21) is a routine quarterly one (user, 2026-12-15), so it sets no deadline.
Renew before rehearsing if it has come round.

1. **The comp, on what `sh000` already has** (its render, the client plate, the ComfyUI plate).
   - Built (#75): `recipes/nuke/shot_comp.py` writes the shot's script in the Nuke that opens
     it (three Reads, two Keymixes, one H.264 Write), and `recipes/nuke_shot_comp.yaml` sets
     the Reads, validates with `read_files`, `expected_aovs` and `frame_range`, renders a
     preview and holds the export for approval. `tests/e2e/nuke_comp.bus.test.ts` publishes
     it after `bjorn approve` with a scripted model. The request names the preview and the
     cockpit opens it (#77, #79).
   - Done 12-21: Gemma 4 12B's comp of render `v001` (18 requests, run
     `2026-12-21_121519_live-run`) was approved with `comp_run.ps1 -Approve`, which plays the
     preview, asks you and publishes: `publish/comp/v001/sh000_comp.mov`. Then Haiku 5.5's comp of render `v002`
     (`comp_run.ps1 -Haiku -RenderVersion v002`, 28 requests, $0.0128): `publish/comp/v002`.
   - *Done when* a real model publishes a comp after your approval.
2. **The render, as a script with no model.** It renders the saved scene with Blender's own
   command line, with a transparent background (`sh000`'s scene has that off).
   - Built (12-21), outside the repo: `C:\BjornLive\tools\render_shot.ps1` (Blender 5.2) runs
     `render_shot.py` in Blender on the saved `.blend`, which it never writes. The frames go to
     `render/lighting/.vNNN.rendering` and the folder is renamed to the first free `vNNN` once
     all of them are there, so a failed render publishes nothing. `-DryRun` names the version;
     `-Comp [-Haiku]` then runs `comp_run.ps1 -RenderVersion vNNN`. About 9 s for 24 frames.
   - Shown on a copy of `sh000`, with no model: Suzanne moved and saved, rendered to a new
     version, and that version's comp (the shot's comp script rendered in Nuke Indie) differs
     at every pixel sampled from the comp of the version before. The transparent background
     changes nothing in this comp: its matte is the cryptomatte's coverage.
   - Blender 5.2 names the diffuse colour layer `Diffuse Color` where 4.2's `v001` has
     `DiffCol`. The comp reads only `Combined` and `CryptoObject00`.
   - Not through the Blender agent yet: every file an agent publishes fires all of its handoffs,
     so a render would also be sent to the USD agent as a layout. Choosing handoffs by what was
     exported is a change to `agents.json`'s contract, so a decision row.
   - *Done when* a saved change shows in the next comp.
3. **The delivery, the shot and its track.** Built 12-22 in `C:\BjornLive\tools`
   (Blender 5.2); `shot_create.py` and the tracking are in `tools/shot` since 12-28, and what makes the
   invented show is still there. A trial of `bjorn shot create` (ADR-036) and of a tracking step:
   - `make_sh010_delivery.py`: the client's plate (`A007C004_261222_R1XX`, 24 RGB EXRs) and roto
     (`A007C004_bg_roto_v2`, 1 on the background) of SYNTH's set (`synth_set.py`: the checker floor
     with a fine noise on it, crate, ball, box, post), on a small dolly; the email; and the camera
     that shot it, outside the delivery (`scratch/sh010_truth`). In `bjorn_link\sh010`. BjornIO's
     scan with Gemma filed both to `sh010` (plate `pl01_v001`, roto `el01_v002`), and the user
     approved and copied them in on 12-22.
   - `make_synth_template.py` wrote `SYNTH/_template` once: a layout scene with the set as the
     survey (the floor catches shadows, the props hold out, the film is transparent), no camera;
     an empty stage; the client-plate ComfyUI workflow. `shot_create.py` copies it into a shot,
     writes the shot record `shot.json` (frames, fps, size, lens, sensor, colour config, flags)
     and sets the facts in Blender and with `pxr`. Since 12-28 it takes them from the file BjornIO writes. It can write the comp script too, with Nuke,
     but the one keyed by the render's cryptomatte.
   - `sh010`'s comp script was written on 12-24 by `recipes/nuke/shot_comp.py --roto forward.v`:
     the background goes in where the client's roto is 1, and the render goes over by its own
     alpha, which has the hero's shadow in it. On the real plate and roto, with stand-ins for the
     render and the background, each pixel of the first frame and the last is what the sum says.
     Nuke reads the roto's one channel, `V`, as `forward.v`, so the channel is said to the
     builder. `recipes/nuke_shot_comp_roto.yaml` sets the four Reads (12-30). On the user's first
     render of the hero (`render/lighting/v001`), the plate and the roto, with `sh000`'s background
     for a stand-in, the script renders right in Nuke. Haiku 5.5 then ran the recipe on render
     `v002` and a background of `sh010`'s own (12-30, $0.0034): `publish/comp/v001`, approved.
   - `track_shot.py`: Blender's own tracker with no window (an area of the background screen
     turned into a Clip Editor, its frame set by hand at each step). It detects, tracks a frame at
     a time, solves (Perspective model, keyframe pairs when Blender cannot choose), drops tracks
     under 12 frames or off by more than half a pixel, and solves again: 0.11 px, 24 of 24
     frames, 6 s. Lining the solve up with the set took most of the day: fitting the bundles to
     the survey alone finds look-alike views (the set from its far side fit at 2.4 cm, the true
     pose at 5), so the floor fixes up and height, a grid of turns, offsets and scales is scored
     against the plate (each prop's colour, both ways: the cells its points land on against the
     plate's cells of that colour), the best are polished, fitted to the survey, and polished
     again with the floor's texture against the plate's brightness. It needs no roto: "in a
     typical work roto shouldn't be needed for tracking", the user, 12-22, and a roto used to
     check it is another matter. A first version scored by the roto's silhouette; on the plate
     alone, the props' points on their own colour (one way only) chose a pose 16 m off. Now
     2.2 cm and 0.14 degrees from the true camera, about 5.5 minutes, and the roto, as a check,
     overlaps the set's silhouette at 0.985. It publishes `track/vNNN` (the camera as Alembic, the
     solve as a `.blend`, `report.json`) only when the error is under 0.5 px, every frame is
     solved, the plate's score passes and the roto's check, where there is a roto, passes;
     otherwise the report says it is for a person to track.
   - On the approved files, `track/v002` (`v001` was the first version's, from the delivery
     folder). `import_track.py` put it in `sh010_layout.blend` as `shotcam` (collection `layout`),
     its Alembic and the plate behind it named relative to the scene (`../track/v002`,
     `../in/plate`). `check_lineup.py` renders the set through it and lays it on the plate: a mean
     difference of 0.006 to 0.011 (display values, 0 to 1), only edges left
     (`scratch/sh010_lineup_v002`).
   - On a real plate it is not there yet: the Meta drive's `CWG0011` (HD, 131 frames) solved 46
     frames at 9 px, `ESTU0001` (HD, 156 frames) all of them but at 1.45 px after 2.9 hours
     (1273 tracks; the probe's cleanup, tracks under 10 frames or over 1 px, raised it from
     0.89), and `TNIS0011` (an undistorted plate, 360 frames) all of them at 37 px after 5.1
     hours. All three with the focal length fixed at 35 mm. Nuke Indie 17.1's CameraTracker,
     headless (`nuke_probe19.py`, its first settings, the focal length refined): all three
     solved, at 1.61, 1.94 and 1.85 px, in under 3 minutes each, focal lengths not checked
     (on `sh010` it refined to 19.9 mm against the true 35 at 0.64 px; told 35 mm, 0.33 px).
     Unknown why without looking at them, and their frames are not to be sent to a cloud
     model; the report's refusal is the right answer for them today. A camera's own data, from
     the vendor's camera reports or the EXR headers, is what the user expects to help (12-22);
     the user has plates with camera info to try it on.
   - Every track version carries a playblast (`playblast_track.py`, 12-22): the plate with the
     survey's wireframe, a ground grid, each marker and its point through the camera as written
     (`<shot>_track_vNNN_playblast.mov`, h264, burned in), and each frame's numbers
     (`playblast.json`: markers, reprojection through the shipped camera, jitter). On `sh010`'s
     track: 0.114 px through the published camera against the solve's 0.113, 6 s. A track that
     passes its checks waits for the user's approval in the cockpit with it as the preview
     (ADR-046, built and merged 12-23, #88; `tools/shot/track_run.ps1`).
   - *Done when* the track's camera lines up with the plate in Blender and in the render: in the
     render, yes; in Blender, `sh010_layout.blend` opens with the camera and the plate behind it
     (looking through it is the user's).
4. **The MCP front.** Decided 12-30 (ADR-050, spec 5.16). Its two commands and the help on a
   recipe's parameters are built; `bjorn mcp`, the server with five tools, is not
   (list recipes, look at a shot, send a recipe, worker status, recent activity).
   - **No tool to approve,** in BjornIO or Bjorn. A person does that outside the chat.
   - It answers only for a shot whose `shot.json` has `content_flags: []`, as `sh010`'s has.
   - *Done when* a chat takes "comp `sh010` with the newest background" to a held export, with
     every file right in 5 of 5 tries.

   Two more parts are needed to run the demo from a chat. ADR-050 leaves them out, and neither is
   designed:
   - **Start a render** (step 6): next, as a `bjorn` command.
   - **Start a scan** (step 1): an MCP server of BjornIO's own. It answers with counts and the
     review page's address, never client names or the email. Your rule is that BjornIO's model is
     local, and an MCP client on a cloud model would send out whatever the tool returns.
   - *Done when* the whole demo runs from the chat but for the approvals and Blender.
5. **Rehearse, time it, record it.** Three clean runs in a row before anyone is shown it.

Pieces 1 and 2 already make a shorter demo: adjust, render, comp, approve.

## On the day

- Start the bus, Ollama, ComfyUI's variables and `sh010`'s orchestrator beforehand. Nothing
  starts an orchestrator by itself yet.
- Use a chat client that has no shell. One that has (Claude Code) could type `bjorn approve` itself.
- Run Gemma, ComfyUI and the render one after the other: the laptop's GPU has 12 GB, and Gemma
  and the image model do not fit together.
- Use Haiku 5.5 for the agents (six requests, under a cent, for the ComfyUI run) and Gemma for
  BjornIO. The all-local version is a second take, not the first.
- Keep a finished run beside the live one, to switch to if a step hangs.
- Keep the camera move small: the background is one still picture, and a big move will show it
  sliding. If it shows, put the picture on a far card in the Blender scene.

## The ideas kept for later, and where they land

| Idea | In the demo |
| :-- | :-- |
| MCP on top, a chat over `bjorn` (ask and send) | Yes, steps 5, 7 and 8. Steps 1 and 6 once the scan and the render can be started from a chat |
| AI ingest | Yes, steps 1 and 2. Comparing two cuts is left out: the local models got 0 of 5 right |
| Local models | BjornIO yes. The agents as a second take |
| Pictures early | Partly: BjornIO's review page has them, the approval does not |
| A readiness check | Step 5 shows it in small |
| Notes from Kitsu | Left out until the trial has run on a real Kitsu |
| Code mode, shorter session history, plan on a strong model | Left out: they save requests, and an audience would not see them |
| A small model in the panel | Left out: the chat replaces it |

Houdini and Resolve are left out too. Neither worker exists, and the shot does not need them.
