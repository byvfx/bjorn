"""A track's playblast, for a person to approve it and for a check to read (demo piece 3). Blender 5.2:

    blender --background --factory-startup <track .blend> --python playblast_track.py -- \
        <shot folder> <track version folder> [--out <folder>] [--keep-frames]

Opens on the track's own ``.blend`` (its clip, tracks and solve). Through the camera the track
published (``<shot>_track_vNNN.abc``, imported here, so what is checked is the file that ships), for
every frame of the plate it draws over the plate:

- the set's survey as a wireframe (cyan) and a ground grid every metre (yellow), so the line-up is
  seen where it holds and where it slides;
- each track's marker (green) and its 3D point projected back through that camera (red, a cross):
  apart, the camera does not see the point where the tracker saw it.

The frames are written as ``<shot>_track_vNNN_playblast.mov`` (h264, the shot's fps, the shot,
version, error and frame burned in), and ``playblast.json`` beside it has each frame's numbers:
markers seen, reprojection error (mean and worst, px, through the published camera), and the
camera's jitter (the change of its velocity, cm, and of its turn, degrees). It writes only into
``--out`` (the version's folder when not given; ``track_shot.py`` gives it its staging folder before
the version is in place, as a published version is never written over). It never saves the scene.

The plate is shown as linear Rec.709 through the sRGB curve (Standard view), not the show's look.
"""
from __future__ import annotations

import json
import math
import shutil
import sys
from pathlib import Path

import bpy
import numpy as np
from bpy_extras.object_utils import world_to_camera_view
from mathutils import Matrix, Vector

sys.path.insert(0, str(Path(__file__).resolve().parent))
from ending import end
from plates import frame_of
from rate import blender_rate

CYAN, YELLOW, GREEN, RED = (0.2, 0.9, 1.0), (1.0, 0.85, 0.2), (0.2, 1.0, 0.3), (1.0, 0.2, 0.2)
GRID_HALF_M = 10


def srgb(linear: np.ndarray) -> np.ndarray:
    x = np.clip(linear, 0.0, 1.0)
    return np.where(x <= 0.0031308, 12.92 * x, 1.055 * np.power(x, 1 / 2.4) - 0.055)


def plate_frame(first: Path, frame: int, size: tuple[int, int]) -> np.ndarray:
    w, h = size
    image = bpy.data.images.load(str(frame_of(first, frame)))
    image.colorspace_settings.name = "Linear Rec.709"
    px = np.empty(w * h * 4, dtype=np.float32)
    image.pixels.foreach_get(px)
    bpy.data.images.remove(image)
    px = px.reshape(h, w, 4)
    px[:, :, :3] = srgb(px[:, :, :3])
    px[:, :, 3] = 1.0
    return px


def dot(img: np.ndarray, x: float, y: float, colour, r: int = 2) -> None:
    h, w = img.shape[:2]
    xi, yi = int(round(x)), int(round(y))
    img[max(0, yi - r):min(h, yi + r + 1), max(0, xi - r):min(w, xi + r + 1), :3] = colour


def clip_to_frame(a, b, w: int, h: int):
    """The part of the segment a-b inside the frame (Liang-Barsky), or None."""
    (x0, y0), (x1, y1) = a, b
    dx, dy = x1 - x0, y1 - y0
    lo, hi = 0.0, 1.0
    for p, q in ((-dx, x0 + 1), (dx, w - x0), (-dy, y0 + 1), (dy, h - y0)):
        if p == 0:
            if q < 0:
                return None
            continue
        r = q / p
        if p < 0:
            lo = max(lo, r)
        else:
            hi = min(hi, r)
        if lo > hi:
            return None
    return (x0 + lo * dx, y0 + lo * dy), (x0 + hi * dx, y0 + hi * dy)


def line(img: np.ndarray, a, b, colour, mix: float = 1.0) -> None:
    h, w = img.shape[:2]
    inside = clip_to_frame(a, b, w, h)  # an edge cut at the near plane can end thousands of pixels away
    if inside is None:
        return
    a, b = inside
    n = int(max(abs(b[0] - a[0]), abs(b[1] - a[1]))) + 1
    xs = np.rint(np.linspace(a[0], b[0], n)).astype(int)
    ys = np.rint(np.linspace(a[1], b[1], n)).astype(int)
    keep = (xs >= 0) & (xs < w) & (ys >= 0) & (ys < h)
    xs, ys = xs[keep], ys[keep]
    img[ys, xs, :3] = (1 - mix) * img[ys, xs, :3] + mix * np.array(colour)


def cross(img: np.ndarray, x: float, y: float, colour, r: int = 4) -> None:
    line(img, (x - r, y), (x + r, y), colour)
    line(img, (x, y - r), (x, y + r), colour)


def to_pixels(scene, cam, points: list[Vector], size) -> list[tuple[float, float, float]]:
    w, h = size
    out = []
    for p in points:
        v = world_to_camera_view(scene, cam, p)
        out.append((v.x * w, v.y * h, v.z))
    return out


def edges_of(collection) -> list[tuple[Vector, Vector]]:
    edges = []
    for obj in collection.all_objects:
        if obj.type != "MESH":
            continue
        m, verts = obj.matrix_world, obj.data.vertices
        edges += [(m @ verts[e.vertices[0]].co, m @ verts[e.vertices[1]].co) for e in obj.data.edges]
    return edges


def grid_edges() -> list[tuple[Vector, Vector]]:
    g = GRID_HALF_M
    return ([(Vector((i, -g, 0)), Vector((i, g, 0))) for i in range(-g, g + 1)]
            + [(Vector((-g, i, 0)), Vector((g, i, 0))) for i in range(-g, g + 1)])


def draw_edges(img, scene, cam, edges, size, colour, mix, near: float = 0.05) -> None:
    """Each edge cut where it passes the camera's near plane, so a line running from in front of
    the camera to behind it is drawn for its part in front."""
    to_cam, to_world = cam.matrix_world.inverted(), cam.matrix_world
    for a, b in edges:
        ca, cb = to_cam @ a, to_cam @ b  # the camera looks down -z
        if ca.z > -near and cb.z > -near:
            continue
        if ca.z > -near or cb.z > -near:
            k = (-near - ca.z) / (cb.z - ca.z)
            cut = ca.lerp(cb, k)
            ca, cb = (cut, cb) if ca.z > -near else (ca, cut)
        (ax, ay, _), (bx, by, _) = to_pixels(scene, cam, [to_world @ ca, to_world @ cb], size)
        line(img, (ax, ay), (bx, by), colour, mix)


def solve_to_world(clip, cam, first: int) -> tuple[float, Matrix, Vector]:
    """The similarity that takes the solve's space to the published camera's: its turn from the
    first solved frame, its scale and offset from the cameras' positions."""
    scene = bpy.context.scene
    solved = list(clip.tracking.objects.active.reconstruction.cameras)
    src, dst, turns = [], [], []
    for c in solved:
        scene.frame_set(c.frame + first - 1)
        src.append(np.array(c.matrix.to_translation()))
        dst.append(np.array(cam.matrix_world.to_translation()))
        turns.append(cam.matrix_world.to_3x3().normalized() @ c.matrix.to_3x3().normalized().inverted())
    rot = turns[0]
    src, dst = np.array(src), np.array(dst)
    spread = np.linalg.norm(src - src.mean(0), axis=1).mean()
    r = np.array(rot)
    s = float(np.linalg.norm(dst - dst.mean(0), axis=1).mean() / spread) if spread > 1e-9 else 1.0
    t = dst.mean(0) - s * (r @ src.mean(0))
    return s, rot, Vector(t)


def playblast(clip, cam, set_collection, plate: Path, record: dict, out: Path, name: str, note: str,
              keep_frames: bool = False) -> dict:
    scene = bpy.context.scene
    size = tuple(clip.size)
    first = record["frames"][0]
    scene.render.resolution_x, scene.render.resolution_y = size
    scene.render.resolution_percentage = 100
    scene.render.pixel_aspect_x = scene.render.pixel_aspect_y = 1.0
    s, rot, t = solve_to_world(clip, cam, first)
    tracks = [tr for tr in clip.tracking.tracks if tr.has_bundle]
    bundles = [s * (rot @ Vector(tr.bundle)) + t for tr in tracks]
    set_edges = edges_of(set_collection) if set_collection else []
    grid = grid_edges()
    frames_dir = out / f".{name}_playblast_frames"
    if frames_dir.exists():
        shutil.rmtree(frames_dir)
    frames_dir.mkdir(parents=True)
    solved = {c.frame for c in clip.tracking.objects.active.reconstruction.cameras}
    per_frame, positions, turns = [], [], []
    for local in range(1, clip.frame_duration + 1):
        frame = local + first - 1
        scene.frame_set(frame)
        positions.append(np.array(cam.matrix_world.to_translation()))
        turns.append(cam.matrix_world.to_quaternion())
        img = plate_frame(plate, frame, size)
        draw_edges(img, scene, cam, grid, size, YELLOW, 0.45)
        draw_edges(img, scene, cam, set_edges, size, CYAN, 0.8)
        errors = []
        projected = to_pixels(scene, cam, bundles, size)
        for tr, (px, py, pz) in zip(tracks, projected, strict=True):
            marker = tr.markers.find_frame(local)
            if marker is None or marker.mute or pz <= 0:
                continue
            mx, my = marker.co[0] * size[0], marker.co[1] * size[1]
            errors.append(math.hypot(px - mx, py - my))
            dot(img, mx, my, GREEN, 1)
            cross(img, px, py, RED, 3)
        image = bpy.data.images.new(f"pb_{frame}", size[0], size[1])
        image.pixels.foreach_set(img.ravel())
        image.filepath_raw = str(frames_dir / f"pb.{frame:04d}.png")
        image.file_format = "PNG"
        image.save()
        bpy.data.images.remove(image)
        per_frame.append({"frame": frame, "solved": local in solved, "markers": len(errors),
                          "reprojection_px": {"mean": round(float(np.mean(errors)), 4) if errors else None,
                                              "max": round(float(np.max(errors)), 4) if errors else None}})
    p = np.array(positions)
    for i, row in enumerate(per_frame):
        if 0 < i < len(per_frame) - 1:
            row["jitter_cm"] = round(float(100 * np.linalg.norm(p[i + 1] - 2 * p[i] + p[i - 1])), 4)
            a, b = turns[i - 1].rotation_difference(turns[i]), turns[i].rotation_difference(turns[i + 1])
            d = a.rotation_difference(b)  # small: the angle from the vector part (acos of w is 0 in float32)
            row["jitter_deg"] = round(math.degrees(2 * math.asin(min(1.0, Vector((d.x, d.y, d.z)).length))), 5)
    movie = encode(frames_dir, out / f"{name}_playblast.mov", first, len(per_frame), size, record["fps"], note)
    if keep_frames:
        frames_dir.rename(out / f"{name}_playblast_frames")
    else:
        shutil.rmtree(frames_dir)
    means = [r["reprojection_px"]["mean"] for r in per_frame if r["reprojection_px"]["mean"] is not None]
    worst = max(per_frame, key=lambda r: r["reprojection_px"]["max"] or 0)
    jit = [r["jitter_cm"] for r in per_frame if "jitter_cm" in r]
    jdeg = [r["jitter_deg"] for r in per_frame if "jitter_deg" in r]
    summary = {"movie": movie.name, "frames": len(per_frame), "tracks": len(tracks),
               "markers_min": min(r["markers"] for r in per_frame),
               "reprojection_px": {"mean": round(float(np.mean(means)), 4) if means else None,
                                   "worst": worst["reprojection_px"]["max"], "worst_frame": worst["frame"]},
               "jitter_cm": {"median": round(float(np.median(jit)), 4), "max": max(jit),
                             "max_frame": per_frame[1 + int(np.argmax(jit))]["frame"]} if jit else None,
               "jitter_deg": {"median": round(float(np.median(jdeg)), 4), "max": max(jdeg)} if jdeg else None,
               "solve_to_world_scale": round(s, 6), "frames_detail": per_frame}
    (out / "playblast.json").write_text(json.dumps(summary, indent=1), "utf-8")
    return summary


def encode(frames_dir: Path, movie: Path, first: int, count: int, size, fps: float, note: str) -> Path:
    """The PNG frames to an h264 movie through the sequencer of a scene of its own, burned in."""
    main = bpy.context.window.scene
    pb = bpy.data.scenes.new("playblast")
    pb.render.resolution_x, pb.render.resolution_y = (side + side % 2 for side in size)  # h264 takes no odd side
    pb.render.resolution_percentage = 100
    pb.render.fps, pb.render.fps_base = blender_rate(fps)
    pb.frame_start, pb.frame_end = first, first + count - 1
    pb.view_settings.view_transform = "Standard"
    pb.sequence_editor_create()
    names = [p.name for p in sorted(frames_dir.iterdir(), key=lambda p: int(p.name.split(".")[1]))]
    strip = pb.sequence_editor.strips.new_image("plate", str(frames_dir / names[0]), 1, first)
    for n in names[1:]:
        strip.elements.append(n)
    strip.colorspace_settings.name = "sRGB"
    r = pb.render
    r.image_settings.media_type = "VIDEO"
    r.image_settings.file_format = "FFMPEG"
    r.ffmpeg.format, r.ffmpeg.codec, r.ffmpeg.constant_rate_factor = "QUICKTIME", "H264", "HIGH"
    r.use_stamp = True
    for k in ("date", "time", "render_time", "camera", "lens", "scene", "filename", "memory", "hostname",
              "marker", "sequencer_strip", "frame_range"):
        setattr(r, f"use_stamp_{k}", False)
    r.use_stamp_frame = r.use_stamp_note = True
    r.stamp_note_text = note
    r.stamp_font_size = max(12, size[1] // 30)
    r.filepath = str(movie)
    bpy.context.window.scene = pb
    bpy.ops.render.render(animation=True, scene=pb.name)
    bpy.context.window.scene = main
    written = movie if movie.exists() else next(movie.parent.glob(movie.stem + "*" + movie.suffix))
    if written != movie:
        written.rename(movie)
    return movie


def main(argv: list[str]) -> int:
    shot, folder = Path(argv[0]).resolve(), Path(argv[1]).resolve()
    out = Path(argv[argv.index("--out") + 1]).resolve() if "--out" in argv else folder
    out.mkdir(parents=True, exist_ok=True)
    record = json.loads((shot / "shot.json").read_text("utf-8"))
    report = json.loads((folder / "report.json").read_text("utf-8"))
    version = folder.name
    name = f"{shot.name}_track_{version}"
    before = set(bpy.data.objects)
    bpy.ops.wm.alembic_import(filepath=str(folder / f"{name}.abc"))
    cam = next(o for o in set(bpy.data.objects) - before if o.type == "CAMERA")
    bpy.context.scene.camera = cam
    clip = bpy.data.movieclips[0]
    note = f"{shot.name} track {version}  solve {report['error_px']} px  focal {report['focal_length_mm']} mm"
    summary = playblast(clip, cam, bpy.data.collections.get("set"), Path(report["plate"]), record, out, name, note,
                        keep_frames="--keep-frames" in argv)
    print("PLAYBLAST", json.dumps({k: v for k, v in summary.items() if k != "frames_detail"}))
    return 0


if __name__ == "__main__":
    end(main)
