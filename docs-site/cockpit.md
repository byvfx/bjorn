# The cockpit (the panel in Blender)

The cockpit is a panel in the artist's own Blender that sends work to the agents for the open
shot and shows what they do (ADR-040). It is an add-on, `packages/cockpit/blender`, and the
first of its kind: panels for other DCCs are planned.

It is a remote control, not an agent. It holds no API key and asks no model. It never changes
the scene that is open: the agents work in their own hidden Blender, on the file on disk, and
the one thing the panel may do to that file is save it when the artist says so.

## What it shows

The panel is a tab named **Bjorn** in the sidebar of the 3D viewport (press `N`).

| Part | What it shows | Where it comes from |
| :--- | :--- | :--- |
| The shot | The show, sequence and shot the open file belongs to | [`bjorn where`](bjorn-cli.md#bjorn-where) on the file's path |
| Status | Whether an orchestrator serves the shot, and each sidecar's state | [`bjorn workers status`](bjorn-cli.md#bjorn-workers) for the shot |
| Send work | A button for each recipe written for the Blender agent | [`bjorn recipes`](bjorn-cli.md#bjorn-recipes), sent with [`bjorn run`](bjorn-cli.md#bjorn-run) |
| Approvals | The shot's open approval requests, each with its content flags, its [preview](#the-preview-of-a-request) where it names one, and Approve and Reject | [`bjorn approve`](bjorn-cli.md#bjorn-approve-and-bjorn-reject) |
| Activity | The shot's latest lines of the audit log, newest first: the events, the calls that open, check or change a scene, approvals, and whatever failed. The host's routine calls that went well (pings, checkpoints, inspections) are left out. A logs folder with no audit log in it is said | The file `audit.jsonl` in the logs folder |

A file that is not the Blender agent's workfile of a shot (see `workfile` in
[Configuration](configuration.md)) shows "this file is not a Blender workfile of a shot", and
nothing can be sent from it.

A recipe that needs a parameter besides the shot's is listed greyed out with what it needs:
the panel has no fields for parameters yet, so run it with `bjorn run`. A recipe with a lock
beside it has an export or render that will wait for approval.

## Unsaved changes

The agent reads the saved file, not what is on screen
([a saved workfile is opened again](sessions-and-dispatch.md) before the next event). So when
the scene has unsaved changes, a click on a recipe asks each time:

Every send names the open file as the run's workfile (`bjorn run --workfile`), so the
agent works in this file even where an earlier run of the session named another.

- **Save and send** saves the scene, then sends.
- **Send without saving** sends; the agent sees the file as it was last saved.
- Clicking away sends nothing.

## The preview of a request

An approval request [names the preview](approvals.md#the-preview) its event rendered, if it
rendered one. The panel shows it under the request as a path: this machine's where the path map
gives one, else as the request has it. A request without a preview shows nothing of one. A shot
with content flags shows its preview too, with its flags: this is the local review they ask for.

**Open the preview** opens the file in your own viewer, outside Blender: whatever your system
opens that type of file with. Nothing is loaded into your scene. For an image sequence the
button is **Open the preview's first frame**, and opens the lowest frame on disk.

The path comes from a message, and opening hands it to the operating system, so the button is
there only when all of this holds:

- the file is in a folder the path map mounts on this machine, or in the orchestrator's scratch
  folder (the path map's `scratch`, else `vfx-harness-scratch` in the temporary folder);
- its type is a picture or a movie the panel knows: `.avi`, `.bmp`, `.cin`, `.dpx`, `.exr`,
  `.gif`, `.hdr`, `.jpeg`, `.jpg`, `.m4v`, `.mkv`, `.mov`, `.mp4`, `.mxf`, `.png`, `.tif`,
  `.tiff`, `.webm`, `.webp`;
- the file is there;
- where the path is a link, what it leads to passes the same tests.

Otherwise the panel says why the preview cannot be opened from there. A path outside the
folders is refused by its name alone and never looked for, so a request cannot make your
machine reach for a share of someone else's. The file is looked at on each refresh, and again at
the click.

## How it talks to the harness

The panel runs the `bjorn` command of the checkout as a separate process, with `--json` and
`--via cockpit`, and reads the one document it prints
([Output for a program](bjorn-cli.md#output-for-a-program)). It has no bus client of its
own, and nothing is installed into Blender's Python. What follows from that:

- A run sent from the panel is signed `cockpit:<user>`, and an approval decided from it has
  `decision_by` `cockpit:<user>`: the audit log tells the panel's from a terminal's.
- The command is started with Node directly (`node --import ./tools/workspace-packages.mjs
  packages/cli/src/main.ts ...`), never through a shell, so a file path is one argument
  whatever characters it holds.
- The command's process is given the panel's environment without any variable whose name holds
  `KEY`, `TOKEN`, `SECRET`, `PASSWORD` or `CREDENTIAL`. `NATS_URL` is kept: the command needs
  it. `BJORN_USER` names you, as on the command line.
- Each asking starts Node, which takes a second or two. The panel never waits for it: a
  button queues the work on a background thread and the panel redraws when it ends. While the
  panel is open it asks again every 10 seconds (a setting); a panel nobody has open asks
  nothing.

## Installing it

It needs Blender 4.2 or newer, a Bjorn checkout with `pnpm install` done, and Node 22 or newer
on the `PATH`.

1. Pack it: `uv run python packages/cockpit/blender/make_zip.py --out <folder>`. The zip is a
   Blender extension (its `blender_manifest.toml` at the top), and holds the folder settings a
   fresh install starts with, so a new build need not be told them again. The Bjorn folder is
   the checkout the script is in; name the others with `--agents`, `--path-map`, `--recipes`,
   `--logs` and `--node`, the files the orchestrator runs with:

    ```
    uv run python packages/cockpit/blender/make_zip.py --out <folder> --agents <agents.json> --path-map <path_map.json> --logs <logs folder>
    ```

2. In Blender: Edit, Preferences, Get Extensions, the arrow at the top right, **Install from
   Disk**, and pick `bjorn_cockpit.zip` (or drop the zip on Blender's window). It is enabled
   as it installs. A new build installed over the one there keeps the settings typed in; over
   a version that is enabled, restart Blender afterwards, since until then it keeps running
   the modules it loaded first. A cockpit installed before it was an extension shows under
   Add-ons as **Legacy**: remove that one first.
3. In the extension's settings (Add-ons, **Bjorn Cockpit**), check what was packed and change
   what applies. A setting typed in wins over the packed one; a setting left empty means:

| Setting | Meaning | Empty means |
| :--- | :--- | :--- |
| Bjorn folder | The checkout, where the command is run | Nothing works until it is set |
| Node | The Node that runs the command: a name on the `PATH`, or a path | `node` |
| agents.json | The agents file the orchestrator was started with | The checkout's own |
| path_map.json | The path map the orchestrator was started with, which also says what folders a preview may be opened from | The checkout's own |
| Recipes folder | The recipes to offer | The checkout's `recipes` |
| Logs folder | The folder of the orchestrator's `audit.jsonl` | The checkout's `logs` |
| Refresh every (s) | How often an open panel asks again | 10 |
| Activity lines | How many lines of activity to show | 12 |

The files must be the ones the orchestrator runs with: the panel finds the shot from
`agents.json` and the path map, and reads the audit log the orchestrator writes.

## What it does not do yet

- It does not start the bus or an orchestrator: status says when none serves the shot.
- It has no fields for a recipe's own parameters.
- It shows today's audit file only, and of that the last 256 KB.
- It opens a preview's first frame, not the sequence, and shows no picture in the panel itself.
- It does not show the agents' conversations, or reload the scene when an agent's work is
  published.

## Testing it

`tests/cockpit/test_cockpit_core.py` tests the logic under plain Python
(`packages/cockpit/blender/bjorn_cockpit/core.py` imports no `bpy`), and runs the real command
where Node 22 is on the `PATH`. `tests/cockpit/test_cockpit_blender.py` has Blender validate the zip, installs it as an
extension in a real Blender with its user folders pointed at a temporary folder, checks the
packed settings and that a reinstall keeps the typed ones, enables the add-on and
presses its buttons with the command replaced by a function; it is skipped unless
`VFX_BLENDER` names a Blender, and `VFX_BLENDER_SMOKE` a newer one.

Two things no test covers, because a Blender without a window has neither: the panel's
drawing, and the question about unsaved changes (a background Blender reports unsaved changes
always in 4.2 and never in 5.2, measured). Those are checked by hand.
