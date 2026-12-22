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
- the camera track, as Alembic;
- an email: which shot it is, and "we want a misty forest at dawn behind it".

Rendering the plate ourselves means the track is exact and nothing needs a licence. Say on
screen that the delivery is invented. A real plate with a real track is the second version,
once this one runs clean.

## The flow

```mermaid
flowchart LR
  you([You, in an MCP client]) --> front[MCP over the harness command]
  client[Client's folder and email] --> bio[BjornIO]
  front --> bio
  bio --> ok1{{You approve what came in}}
  ok1 --> create[Shot made, track in the scene]
  create --> artist([Artist adjusts in Blender])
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
| 1 | You type "a delivery came in for SYNTH, bring it in" | MCP front, then `bjornio.py scan` with Gemma on this machine | Scan works. **No MCP front** |
| 2 | Messy names beside ours, with the evidence and the pictures. You fix one, tick the rest | BjornIO's review page | Works for plates and mattes. **A track is filed as "other"** |
| 3 | The shot's folders and scenes appear, with the tracked camera and the plate behind it | A script: copy templates, set the shot's facts, import the track | **Not built.** Blender 5.2 has the Alembic and USD importers |
| 4 | You open the scene, place the hero, save. You leave a scale unapplied, on purpose | Your own Blender, with the cockpit panel | Works |
| 5 | You send it. It is refused, nothing is published. You ask why, apply the scale, save, send again | Blender agent, then the USD agent stages the new version | Works, seen live on 12-11. **The audit log does not say which object failed** |
| 6 | "Render it" | `C:\BjornLive\tools\render_shot.ps1`: renders the saved scene to the next `render/lighting/<version>` | Works, by hand (12-21). The Blender worker refuses to render |
| 7 | "Misty forest at dawn" becomes a background picture | ComfyUI agent | Works, one frame only |
| 8 | Plate, render and background come together in Nuke, checked for missing files and layers | Nuke agent, `recipes/nuke_shot_comp.yaml` | Works on `sh000` (#75). Approved and published 12-21: Gemma 4 12B's (`publish/comp/v001`) and Haiku 5.5's (`v002`) |
| 9 | The run stops and waits. You look at the preview and approve | `harness approve`, typed by you | Works. The request names the preview, and the cockpit opens it (#77, #79) |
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
     it after `harness approve` with a scripted model. The request names the preview and the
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
3. **The delivery and the shot.** The invented delivery; BjornIO learning a `track` kind; the
   script that makes `sh010`. The script is a trial of `harness shot create` (ADR-036), kept in
   `C:\BjornLive\tools`.
   - *Done when* the track's camera lines up with the plate in Blender and in the render.
4. **The MCP front,** a thin layer over commands that exist: list recipes, run one, where is
   this file, worker status, recent activity, plus start a scan and start a render.
   - **No tool to approve,** in BjornIO or Bjorn. A person does that outside the chat.
   - The scan tool answers with counts and the review page's address, never client names or the
     email. Your rule is that BjornIO's model is local, and an MCP client on a cloud model would
     send out whatever the tool returns.
   - *Done when* the whole demo runs from the chat but for the approvals and Blender.
5. **Rehearse, time it, record it.** Three clean runs in a row before anyone is shown it.

Pieces 1 and 2 already make a shorter demo: adjust, render, comp, approve.

## On the day

- Start the bus, Ollama, ComfyUI's variables and `sh010`'s orchestrator beforehand. Nothing
  starts an orchestrator by itself yet.
- Run Gemma, ComfyUI and the render one after the other: the laptop's GPU has 12 GB, and Gemma
  and the image model do not fit together.
- Use Haiku 5.5 for the agents (six requests, under a cent, for the ComfyUI run) and Gemma for
  BjornIO. The all-local version is a second take, not the first.
- Keep a finished run beside the live one, to switch to if a step hangs.
- Keep the camera move small: the background is one still picture, and a big move will show it
  sliding. If it shows, put the picture on a far card in the Blender scene.

## The ideas in `IDEAS.md`, and where they land

| Idea | In the demo |
| :-- | :-- |
| MCP on top, a chat over `harness` (ask and send) | Yes, steps 1, 5 and 6 |
| AI ingest | Yes, steps 1 and 2. Comparing two cuts is left out: the local models got 0 of 5 right |
| Local models | BjornIO yes. The agents as a second take |
| Pictures early | Partly: BjornIO's review page has them, the approval does not |
| A readiness check | Step 5 shows it in small |
| Notes from Kitsu | Left out until the trial has run on a real Kitsu |
| Code mode, shorter session history, plan on a strong model | Left out: they save requests, and an audience would not see them |
| A small model in the panel | Left out: the chat replaces it |

Houdini and Resolve are left out too. Neither worker exists, and the shot does not need them.
