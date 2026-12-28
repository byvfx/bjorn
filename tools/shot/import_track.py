"""Put a shot's published track into its layout scene, with the plate behind the camera (demo piece 3).
Blender 5.2, on the shot's layout scene:

    blender --background --factory-startup <shot>/layout/<shot>_layout.blend --python import_track.py -- \
        <shot folder> --approval <approval id> --approved-by <who> [--track vNNN] [--plate <first frame>]

Imports ``track/<version>/<shot>_track_<version>.abc`` (the newest version unless ``--track``) as the
camera ``shotcam``, the scene's camera, its Alembic file named relative to the scene; and the plate
the track was solved on (its ``report.json`` names it; ``--plate`` where it has moved since) as that
camera's background picture, frame for frame. Saves the scene. A track comes in only once a person
has approved it (ADR-046): ``track_run.ps1`` asks with the track's playblast and passes the
approval's id and ``decision_by`` here, and they are written on the camera (``bjorn_approval_id``,
``bjorn_approved_by``, with ``bjorn_track_version``), so the scene says who approved the track it
uses. Without them it refuses, and where the layout is not at the shot's and the track's frame
rate. A scene that has a ``shotcam`` already is left as it is: a newer track is the artist's to
bring in, since their work may sit on the old one.
"""
from __future__ import annotations

import json
import re
import sys
from pathlib import Path

import bpy

sys.path.insert(0, str(Path(__file__).resolve().parent))
from ending import end
from plates import number, whole
from rate import blender_rate

VERSION = re.compile(r"^v([0-9]{3})$")


def main(argv: list[str]) -> int:
    shot = Path(argv[0]).resolve()
    if "--approval" not in argv or "--approved-by" not in argv:
        raise SystemExit("a track comes in only once it is approved: pass --approval <id> --approved-by <who> (track_run.ps1 does)")
    approval, approved_by = argv[argv.index("--approval") + 1], argv[argv.index("--approved-by") + 1]
    if "shotcam" in bpy.data.objects:
        raise SystemExit("the scene has a shotcam already: nothing changed")
    versions = sorted(p.name for p in (shot / "track").iterdir() if VERSION.match(p.name))
    version = argv[argv.index("--track") + 1] if "--track" in argv else (versions[-1] if versions else None)
    if version is None:
        raise SystemExit(f"no track in {shot / 'track'}")
    abc = shot / "track" / version / f"{shot.name}_track_{version}.abc"
    report = json.loads((abc.parent / "report.json").read_text("utf-8"))
    plate = Path(argv[argv.index("--plate") + 1] if "--plate" in argv else report["plate"]).absolute()
    if not plate.is_file():
        raise SystemExit(f"{plate}, the plate of track {version}, is not there: name its first frame with --plate")

    record = json.loads((shot / "shot.json").read_text("utf-8"))
    plate = whole(plate, record["frames"])  # as the track took it: from the shot's first frame
    first_number = number(plate)

    # An Alembic file keeps seconds: at another rate its camera would be at the wrong frames.
    scene = bpy.context.scene
    rates = {"its shot.json": record["fps"],
             f"track {version}": report.get("fps", 24)}  # a report from before 2026-12-28 has none: all were at 24
    here = scene.render.fps, scene.render.fps_base
    for what, fps in rates.items():
        rate, base = blender_rate(fps)
        if here[0] != rate or abs(here[1] - base) > 1e-4:
            raise SystemExit(f"the layout is at {here[0] / here[1]:.3f} fps and {what} at {fps}: nothing changed")
    before = set(bpy.data.objects)
    bpy.ops.wm.alembic_import(filepath=str(abc), relative_path=True, set_frame_range=False)
    cams = [o for o in set(bpy.data.objects) - before if o.type == "CAMERA"]
    if len(cams) != 1:
        raise SystemExit(f"{abc} holds {len(cams)} cameras, not one")
    cam = cams[0]
    cam.name = cam.data.name = "shotcam"
    cam["bjorn_track_version"], cam["bjorn_approval_id"], cam["bjorn_approved_by"] = version, approval, approved_by
    for collection in list(cam.users_collection):
        collection.objects.unlink(cam)
    bpy.data.collections["layout"].objects.link(cam)
    scene.camera = cam

    image = bpy.data.images.load(str(plate))
    image.source = "SEQUENCE"
    image.colorspace_settings.name = "Linear Rec.709"
    count = sum(p.suffix.lower() == ".exr" for p in plate.parent.iterdir())
    background = cam.data.background_images.new()
    background.source, background.image = "IMAGE", image
    background.image_user.frame_start = scene.frame_start
    background.image_user.frame_offset = first_number - 1
    background.image_user.frame_duration = count
    background.image_user.use_auto_refresh = True
    background.alpha = 1.0
    cam.data.show_background_images = True
    bpy.ops.file.make_paths_relative()
    bpy.ops.wm.save_mainfile()
    print(f"TRACK_IMPORTED {version} from {abc.name}, plate {plate.name}, into {bpy.data.filepath}, approved by {approved_by} ({approval})")
    return 0


if __name__ == "__main__":
    end(main)
