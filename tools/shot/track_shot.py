"""Track a shot's plate and solve its camera, with no model and no window (demo piece 3). Blender 5.2:

    blender --background --factory-startup --python track_shot.py -- <shot folder>
        [--plate <first frame>] [--matte <first frame>|none] [--truth <camera.json>] [--max-error 0.5] [--dry-run]

What it does, in Blender's own motion tracker (the Clip Editor's operators, run on an area of the
background screen turned into a Clip Editor: measured in track_probe2.py). It needs the plate and
nothing else from the client: a roto, where one came, is a check, never an input (the user,
2026-12-22).

1. Loads the plate (the newest in ``in/plate``, ``plates.py``, unless ``--plate``), with the lens and
   sensor from ``shot.json`` where it has both (else 35 mm on 36 mm for what it lacks, and the
   focal length refined). Every frame of the shot has to be there.
2. Finds features on the first frame and every 48th after, follows them a frame at a time, solves,
   drops tracks shorter than 12 frames or off by more than half a pixel, and solves again. When
   Blender cannot choose its keyframes it is given pairs, widest first.
3. Lines the solve up with the set's survey, the ``set`` collection of the shot's layout scene
   (``line_up``): the floor is the plane most bundles lie on and the camera starts 1.6 m above it;
   a grid of turns, offsets and scales is scored against the plate (each prop's colour, both ways),
   the best polished, fitted to the survey, and polished again with the floor's texture against
   the plate's brightness.
4. Writes ``track/vNNN/`` once: ``<shot>_track_vNNN.abc`` (the camera, lined up, one key a frame),
   ``<shot>_track_vNNN.blend`` (the clip, its tracks and the solve, for a person to go on with) and
   ``report.json`` (the numbers below), and the playblast (``playblast_track.py``: the plate with the
   survey, a ground grid, the markers and their points through the camera as written, as
   ``<shot>_track_vNNN_playblast.mov``, and each frame's numbers in ``playblast.json``) for a person
   to approve the track and for a check to read. The frames go to ``track/.vNNN.<token>.tracking`` and the folder is
   renamed into place at the end, as ``render_shot.py`` does.

It publishes nothing when the solve's error is above ``--max-error`` px, a frame is left out, the
set seen through the track matches the plate under ``MIN_PLATE_SCORE``, or a roto came (the newest
``in/element/<shot>_el01_v*`` unless ``--matte``) and the set's silhouette overlaps it under
``MIN_ROTO_OVERLAP``: the report goes to the temporary folder and the exit code is 1. That is the
shot handed to a person to track. With ``--truth`` (the camera that shot an invented plate) the
report also says how far the solved camera is from it, after the survey's alignment and no other.
"""
from __future__ import annotations

import json
import math
import os
import random
import re
import secrets
import shutil
import sys
import tempfile
import time
from pathlib import Path

import bpy
import numpy as np
from mathutils import Matrix, Vector, kdtree

sys.path.insert(0, str(Path(__file__).resolve().parent))
from ending import end
from plates import frame_of, newest, roto, whole
from playblast_track import playblast
from rate import blender_rate

VERSION = re.compile(r"^v([0-9]{3})$")
SETTINGS = {"pattern_size": 21, "search_size": 71, "motion_model": "Perspective", "correlation_min": 0.85,
            "detect_threshold": 0.002, "detect_min_distance": 15, "detect_every": 48,
            "clean_frames": 12, "clean_error_px": 0.5}
CAMERA_HEIGHT_M = 1.6
MIN_PLATE_SCORE = 0.5  # each prop's colour against the plate, times the floor's texture: 0.647 on the invented plate (2026-12-22)
MIN_ROTO_OVERLAP = 0.90  # a check, where a roto came: the true camera of the invented plate scores 0.947 (2026-12-22)


def options(argv: list[str]) -> dict:
    o = {"shot": Path(argv[0]).resolve(), "plate": None, "matte": None, "truth": None, "max_error": 0.5, "dry_run": "--dry-run" in argv}
    for flag, key, kind in (("--plate", "plate", Path), ("--matte", "matte", Path), ("--truth", "truth", Path),
                            ("--max-error", "max_error", float)):
        if flag in argv:
            o[key] = kind(argv[argv.index(flag) + 1])
    return o


# ---- tracking ----

def track_and_solve(plate: Path, record: dict) -> tuple[bpy.types.MovieClip, dict]:
    first, last = record["frames"]
    clip = bpy.data.movieclips.load(str(plate))
    clip.frame_start = first
    scene = bpy.context.scene
    n = last - first + 1  # the shot's frames: the plate may have more
    scene.frame_start, scene.frame_end = first, first + n - 1
    # An Alembic file keeps seconds: written at another rate than the layout scene's, the camera
    # would be read there at the wrong frames.
    scene.render.fps, scene.render.fps_base = blender_rate(record["fps"])
    win = bpy.context.window
    area = win.screen.areas[0]
    area.type = "CLIP_EDITOR"
    space = area.spaces.active
    space.clip, space.mode = clip, "TRACKING"
    region = next(r for r in area.regions if r.type == "WINDOW")
    tracking, s = clip.tracking, clip.tracking.settings
    s.default_pattern_size, s.default_search_size = SETTINGS["pattern_size"], SETTINGS["search_size"]
    s.default_motion_model, s.default_correlation_min = SETTINGS["motion_model"], SETTINGS["correlation_min"]
    camera = record.get("camera", {})
    tracking.camera.sensor_width = camera.get("sensor_width_mm", 36.0)
    tracking.camera.focal_length = camera.get("lens_mm", 35.0)
    if not {"lens_mm", "sensor_width_mm"} <= camera.keys():  # one without the other says no angle of view
        s.refine_intrinsics_focal_length = True

    def at(frame: int) -> None:
        scene.frame_set(frame)
        space.clip_user.frame_current = frame  # not followed in --background: set by hand (track_probe2.py)

    obj = tracking.objects.active
    started = time.monotonic()
    with bpy.context.temp_override(window=win, area=area, region=region, space_data=space, edit_movieclip=clip):
        for start in range(first, first + n - 1, SETTINGS["detect_every"]):
            at(start)
            bpy.ops.clip.select_all(action="DESELECT")
            bpy.ops.clip.detect_features(placement="FRAME", margin=16, threshold=SETTINGS["detect_threshold"],
                                         min_distance=SETTINGS["detect_min_distance"])
        for frame in range(first, first + n - 1):
            at(frame)
            bpy.ops.clip.select_all(action="SELECT")
            bpy.ops.clip.track_markers(backwards=False, sequence=False)
        detected = len(tracking.tracks)

        def solve() -> str:
            s.use_keyframe_selection = True
            try:
                bpy.ops.clip.solve_camera()
                return "chosen by Blender"
            except RuntimeError:
                s.use_keyframe_selection = False
                for gap in range(n - 1, 7, -4):
                    for a in range(first, first + n - gap, 4):
                        obj.keyframe_a, obj.keyframe_b = a, a + gap
                        try:
                            bpy.ops.clip.solve_camera()
                            return f"{a} and {a + gap}"
                        except RuntimeError:
                            continue
            raise SystemExit("the camera could not be solved from any pair of keyframes")

        solve()
        first_error = obj.reconstruction.average_error
        bpy.ops.clip.select_all(action="SELECT")
        bpy.ops.clip.clean_tracks(frames=SETTINGS["clean_frames"], error=SETTINGS["clean_error_px"], action="DELETE_TRACK")
        keyframes = solve()
    rec = obj.reconstruction
    return clip, {"frames": n, "tracks_detected": detected, "tracks_kept": len(tracking.tracks),
                  "first_solve_error_px": round(first_error, 4), "error_px": round(rec.average_error, 4),
                  "frames_solved": len(rec.cameras), "keyframes": keyframes,
                  "focal_length_mm": round(tracking.camera.focal_length, 3), "seconds": round(time.monotonic() - started, 1)}


# ---- lining up with the survey ----

def chroma(rgb: np.ndarray) -> np.ndarray:
    """Colour without brightness: r, g, b over their sum. Shading and exposure change little of it."""
    return rgb[..., :3] / (rgb[..., :3].sum(-1, keepdims=True) + 1e-4)


def material_colour(obj: bpy.types.Object) -> tuple[float, float, float]:
    made = obj.active_material
    bsdf = made.node_tree.nodes.get("Principled BSDF") if made and made.node_tree else None
    if bsdf is None or bsdf.inputs["Base Color"].is_linked:
        return (0.5, 0.5, 0.5)
    return tuple(bsdf.inputs["Base Color"].default_value[:3])


def material_texture(obj: bpy.types.Object):
    """The pixels (h x w x 4) of the image that drives the Base Color, or None."""
    made = obj.active_material
    bsdf = made.node_tree.nodes.get("Principled BSDF") if made and made.node_tree else None
    if bsdf is None or not bsdf.inputs["Base Color"].is_linked:
        return None
    node = bsdf.inputs["Base Color"].links[0].from_node
    if node.type != "TEX_IMAGE" or node.image is None:
        return None
    w, h = node.image.size
    px = np.empty(w * h * 4, dtype=np.float32)
    node.image.pixels.foreach_get(px)
    return px.reshape(h, w, 4)


def survey_points(layout: Path, count: int = 40000) -> tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray]:
    """Points on the set's surfaces; which of them are on the floor (its shadow catcher); the
    chromaticity of each one's material (its Base Color; grey where a texture drives it); and the
    brightness of its albedo (from that texture where there is one)."""
    with bpy.data.libraries.load(str(layout), link=False) as (src, dst):
        dst.collections = [c for c in src.collections if c == "set"]
    if not dst.collections or dst.collections[0] is None:
        raise SystemExit(f"{layout} has no collection 'set' to line the track up with")
    # An appended object in no scene has matrix_world at the origin, whatever its location
    # (seen 2026-12-22: every prop at 0, 0, 0, and the fit "found" them there): link, then update.
    bpy.context.scene.collection.children.link(dst.collections[0])
    bpy.context.view_layer.update()
    rng = random.Random(1)
    tris = []
    for obj in dst.collections[0].all_objects:
        if obj.type != "MESH":
            continue
        mesh, world = obj.data, obj.matrix_world
        colour, texture = material_colour(obj), material_texture(obj)
        uv_layer = mesh.uv_layers.active.data if mesh.uv_layers.active else None
        mesh.calc_loop_triangles()
        for tri in mesh.loop_triangles:
            a, b, c = (world @ mesh.vertices[i].co for i in tri.vertices)
            uvs = [Vector(uv_layer[i].uv) for i in tri.loops] if uv_layer and texture is not None else None
            tris.append((a, b, c, ((b - a).cross(c - a)).length / 2, obj.is_shadow_catcher, colour, texture, uvs))
    total = sum(t[3] for t in tris)
    points, floor, colours, albedo = [], [], [], []
    for a, b, c, area, is_floor, colour, texture, uvs in tris:
        for _ in range(max(1, round(count * area / total))):
            u, v = rng.random(), rng.random()
            if u + v > 1:
                u, v = 1 - u, 1 - v
            points.append(list(a + (b - a) * u + (c - a) * v))
            floor.append(is_floor)
            colours.append(colour)
            if uvs:
                uv = uvs[0] + (uvs[1] - uvs[0]) * u + (uvs[2] - uvs[0]) * v
                th, tw = texture.shape[:2]
                albedo.append(float(texture[int((uv.y % 1) * th) % th, int((uv.x % 1) * tw) % tw, :3].mean()))
            else:
                albedo.append(sum(colour) / 3)
    return np.array(points), np.array(floor), chroma(np.array(colours)), np.array(albedo)


def umeyama(src: np.ndarray, dst: np.ndarray) -> tuple[float, np.ndarray, np.ndarray]:
    ms, md = src.mean(0), dst.mean(0)
    a, b = src - ms, dst - md
    u, sv, vt = np.linalg.svd(b.T @ a / len(src))
    d = np.eye(3)
    d[2, 2] = np.sign(np.linalg.det(u @ vt))
    r = u @ d @ vt
    scale = (sv * np.diag(d)).sum() / ((a ** 2).sum() / len(src))
    return scale, r, md - scale * r @ ms


def floor_frame(bundles: np.ndarray, cameras: np.ndarray) -> tuple[float, np.ndarray, np.ndarray]:
    """A first guess: the plane most bundles lie on becomes z = 0, the cameras 1.6 m above it."""
    rng = np.random.default_rng(1)
    spread = np.linalg.norm(bundles - bundles.mean(0), axis=1).mean()
    best, normal, point = -1, None, None
    for _ in range(500):
        p = bundles[rng.choice(len(bundles), 3, replace=False)]
        nrm = np.cross(p[1] - p[0], p[2] - p[0])
        if np.linalg.norm(nrm) < 1e-9:
            continue
        nrm /= np.linalg.norm(nrm)
        inliers = (np.abs((bundles - p[0]) @ nrm) < 0.02 * spread).sum()
        if inliers > best:
            best, normal, point = inliers, nrm, p[0]
    if ((cameras - point) @ normal).mean() < 0:
        normal = -normal
    axis = np.cross(normal, [0, 0, 1.0])
    angle = math.acos(max(-1.0, min(1.0, normal[2])))
    r = np.array(Matrix.Rotation(angle, 3, Vector(axis)) if np.linalg.norm(axis) > 1e-9 else Matrix.Identity(3))
    height = ((cameras - point) @ normal).mean()
    scale = CAMERA_HEIGHT_M / height
    return scale, r, -scale * r @ point


def refine(bundles: np.ndarray, tree: kdtree.KDTree, s: float, r: np.ndarray, t: np.ndarray) -> tuple[float, np.ndarray, np.ndarray]:
    """Fit the bundles to the survey's surfaces from (s, r, t), up kept up. Only from a pose already
    near: from far away this finds the set's look-alike views (see ``line_up``)."""
    for _ in range(30):
        moved = (s * (r @ bundles.T)).T + t
        near = np.array([tree.find(p)[0] for p in moved])
        dist = np.linalg.norm(moved - near, axis=1)
        keep = dist <= np.quantile(dist, 0.9)
        ds, dr, _ = umeyama(moved[keep], near[keep])
        dr = np.array(Matrix.Rotation(math.atan2(dr[1, 0], dr[0, 0]), 3, "Z"))  # up stays up
        dt = near[keep].mean(0) - ds * dr @ moved[keep].mean(0)
        s, r, t = ds * s, dr @ r, ds * dr @ t + dt
    return s, r, t


def line_up(bundles: np.ndarray, cameras: np.ndarray, survey: np.ndarray, score, fine=None) -> tuple[float, float, float, np.ndarray, np.ndarray, int]:  # noqa: C901 - one search, its steps in order
    """Where the solve sits on the set. Fitting bundles to the survey alone is not enough: most are
    on the floor, and the set seen from its far side fit its own floor and props better (2.4 cm)
    than the true pose (5 cm, measured 2026-12-22). So: the floor fixes up and the height, then a
    turn, an offset on the floor and a scale are searched on a grid, each pose that puts the
    floor's bundles off the survey's floor dropped, the rest scored by ``score`` (the silhouette
    against the roto), the best twenty polished on that score in steps that halve, and the
    best of those polished again on ``fine``. Returns (score, the bundles' median distance to the
    survey, s, r, t, poses scored)."""
    s0, r0, t0 = floor_frame(bundles, cameras)
    base = (s0 * (r0 @ bundles.T)).T + t0
    on_floor = np.abs(base[:, 2]) < 0.05 * CAMERA_HEIGHT_M
    lo, hi = survey[:, :2].min(0), survey[:, :2].max(0)
    tried = []
    for yaw in range(0, 360, 5):
        rz = np.array(Matrix.Rotation(math.radians(yaw), 3, "Z"))
        for k in (0.8, 0.9, 1.0, 1.1, 1.25):
            turned = k * (rz @ base[on_floor].T).T
            for dx in np.arange(lo[0], hi[0] + 0.01, 0.5):
                for dy in np.arange(lo[1], hi[1] + 0.01, 0.5):
                    xy = turned[:, :2] + (dx, dy)
                    if ((xy >= lo) & (xy <= hi)).all(1).mean() < 0.95:
                        continue
                    s, r = k * s0, rz @ r0
                    tried.append((score(s, r, k * rz @ t0 + (dx, dy, 0)), s, r, k * rz @ t0 + (dx, dy, 0)))
    if not tried:
        raise SystemExit("the solve's floor does not fit on the set's at any scale tried: this shot is for a person to track")
    tried.sort(key=lambda c: -c[0])

    def polish(start, score_, tilt=False):
        """Pattern search on the score, in steps that halve: a turn, an offset on the floor and a scale;
        with ``tilt`` also a tilt about X and Y and a lift, since the floor's plane is fitted once from
        the bundles and a degree off there is 12 cm at 7 m."""
        value, sc, r, t = start
        step = 1.0
        while step > 0.02:
            better = False
            moves = [("z", 2.5), ("x", 0.25), ("y", 0.25), ("k", 0.05)] + ([("rx", 0.5), ("ry", 0.5), ("h", 0.05)] if tilt else [])
            for what, size in moves:
                for sign in (1, -1):
                    d = sign * size * step
                    rot, off, k = np.eye(3), np.zeros(3), 0.0
                    if what in ("z", "rx", "ry"):
                        rot = np.array(Matrix.Rotation(math.radians(d), 3, {"z": "Z", "rx": "X", "ry": "Y"}[what]))
                    elif what == "k":
                        k = d
                    else:
                        off[{"x": 0, "y": 1, "h": 2}[what]] = d
                    c = (sc * (1 + k), rot @ r, (1 + k) * rot @ t + off)
                    v = score_(*c)
                    if v > value:
                        value, (sc, r, t), better = v, c, True
            if not better:
                step /= 2
        return value, sc, r, t

    polished = sorted((polish(c, score) for c in tried[:20]), key=lambda c: -c[0])
    value, s, r, t = polished[0]
    tree = kdtree.KDTree(len(survey))
    for i, p in enumerate(survey):
        tree.insert(p, i)
    tree.balance()
    # The coarse score is judged on 8 px cells: the bundles bring it nearer, the fine score finishes it.
    s, r, t = refine(bundles, tree, s, r, t)
    if fine:
        value, s, r, t = polish((fine(s, r, t), s, r, t), fine, tilt=True)
    moved = (s * (r @ bundles.T)).T + t
    dist = np.linalg.norm(moved - np.array([tree.find(p)[0] for p in moved]), axis=1)
    return value, float(np.median(dist)), s, r, t, len(tried)


def read_image(first: Path, frame: int, size: tuple[int, int]) -> np.ndarray:
    """One frame of a sequence as h x w x 4, rows from the bottom as Blender keeps them."""
    w, h = size
    image = bpy.data.images.load(str(frame_of(first, frame)))
    px = np.empty(w * h * 4, dtype=np.float32)
    image.pixels.foreach_get(px)
    bpy.data.images.remove(image)
    return px.reshape(h, w, 4)


def read_frames(plate: Path, matte: Path | None, frames: list[int], size: tuple[int, int]) -> dict:
    """For each frame: the roto as true where the background is (None without one), the plate's
    chromaticity and its brightness."""
    out = {}
    for f in frames:
        rgb = read_image(plate, f, size)
        out[f] = (read_image(matte, f, size)[:, :, 0] > 0.5 if matte else None, chroma(rgb), rgb[:, :, :3].mean(2))
    return out


def overlap(clip: bpy.types.MovieClip, s: float, r: np.ndarray, t: np.ndarray, survey: tuple[np.ndarray, np.ndarray, np.ndarray],
            matte: dict, first: int, cell: int = 8, texture: bool = False, silhouette=False) -> float:
    """How well the survey, seen from the lined-up cameras, matches what the roto says is the set, on
    a grid of `cell` px over the roto's frames: the intersection over the union of the two, times the
    share of the props' points that land on a pixel of their own colour. The floor is most of the
    silhouette, so the union alone scored a pose 5 m off at 0.916 and the true one at 0.947, and
    with the props' cells on the set as the second term a view from behind still beat the true
    pose (0.845 to 0.833, 2026-12-22): this set looks much the same from several sides. A blue
    ball's points landing on grey floor does not."""
    w, h = clip.size
    f_px = clip.tracking.camera.focal_length / clip.tracking.camera.sensor_width * w
    cams = {c.frame + first - 1: c.matrix for c in clip.tracking.objects.active.reconstruction.cameras}
    points, floor, colours, albedo = survey
    inter = union = 0
    agree, seen_floor, lum_floor = [], [], []
    colour_inter = colour_union = 0
    kinds = np.unique(np.round(colours[~floor], 3), axis=0)
    for frame, (background, plate, lum) in matte.items():
        m = cams.get(frame)
        if m is None:
            continue
        location = s * r @ np.array(m.to_translation()) + t
        rot = r @ np.array(m.to_3x3())
        p = (points - location) @ rot  # into the camera: -Z forward, +Y up
        ahead = p[:, 2] < -0.05
        u = w / 2 + f_px * p[ahead, 0] / -p[ahead, 2]
        v = h / 2 + f_px * p[ahead, 1] / -p[ahead, 2]
        inside = (u >= 0) & (u < w) & (v >= 0) & (v < h)
        if background is not None and silhouette:
            set_cells = ~background[::cell, ::cell]
            seen = np.zeros((h // cell + 1, w // cell + 1), dtype=bool)
            seen[(v[inside] // cell).astype(int), (u[inside] // cell).astype(int)] = True
            seen = seen[: set_cells.shape[0], : set_cells.shape[1]]
            inter += int((seen & set_cells).sum())
            union += int((seen | set_cells).sum())
        prop = ~floor[ahead][inside]
        # Each prop's colour, both ways: the cells its points land on against the plate's cells of
        # that colour. The plate is its own roto here, so a camera that sees half the set and gets
        # that half right does not pass.
        pu, pv, pc = u[inside][prop], v[inside][prop], colours[ahead][inside][prop]
        cells = plate[::cell, ::cell]
        for c in kinds:
            mine = np.abs(pc - c).sum(1) < 0.02
            want = np.abs(cells - c).sum(2) < 0.15
            got = np.zeros(want.shape, dtype=bool)
            rr, cc = (pv[mine] // cell).astype(int), (pu[mine] // cell).astype(int)
            keep = (rr < got.shape[0]) & (cc < got.shape[1])
            got[rr[keep], cc[keep]] = True
            colour_inter += int((got & want).sum())
            colour_union += int((got | want).sum())
        under = plate[v[inside][prop].astype(int), u[inside][prop].astype(int)]
        agree.append(np.abs(under - colours[ahead][inside][prop]).sum(1) < 0.15)
        if texture:
            on = floor[ahead][inside]
            seen_floor.append(albedo[ahead][inside][on])
            lum_floor.append(lum[v[inside][on].astype(int), u[inside][on].astype(int)])
    agree = np.concatenate(agree) if agree else np.zeros(0, bool)
    if not len(agree) or (silhouette and not union):
        return 0.0
    if silhouette == "only":
        return inter / union
    score = (inter / union if silhouette else 1.0) * (colour_inter / colour_union if colour_union else 0.0)
    if texture and seen_floor:
        # The floor has no shape to fit, only its texture: how its albedo and the plate's brightness
        # go together (a correlation, so the plate's light and exposure do not count).
        a_, b_ = np.concatenate(seen_floor), np.concatenate(lum_floor)
        if len(a_) > 50 and a_.std() > 0 and b_.std() > 0:
            score *= (1 + float(np.corrcoef(a_, b_)[0, 1])) / 2
    return score


# ---- writing ----

def lined_up_camera(clip: bpy.types.MovieClip, s: float, r: np.ndarray, t: np.ndarray, record: dict) -> bpy.types.Object:
    scene = bpy.context.scene
    data = bpy.data.cameras.new("shotcam")
    data.sensor_width, data.sensor_fit = clip.tracking.camera.sensor_width, "HORIZONTAL"
    data.lens = clip.tracking.camera.focal_length
    cam = bpy.data.objects.new("shotcam", data)
    scene.collection.objects.link(cam)
    scene.camera = cam
    rot = Matrix(r.tolist())
    first = record["frames"][0]
    for solved in clip.tracking.objects.active.reconstruction.cameras:
        frame = solved.frame + first - 1
        m = solved.matrix
        location = Vector((s * r @ np.array(m.to_translation())) + t)
        orientation = (rot @ m.to_3x3()).normalized()
        cam.matrix_world = Matrix.Translation(location) @ orientation.to_4x4()
        cam.keyframe_insert("location", frame=frame)
        cam.keyframe_insert("rotation_euler", frame=frame)
    return cam


def against_truth(cam: bpy.types.Object, truth: Path) -> dict:
    keys = json.loads(truth.read_text("utf-8"))
    pos, ang = [], []
    for k in keys["frames"]:
        bpy.context.scene.frame_set(k["frame"])
        pos.append((cam.matrix_world.to_translation() - Vector(k["location"])).length)
        q = cam.matrix_world.to_quaternion()
        ang.append(math.degrees(q.rotation_difference(type(q)(k["rotation_wxyz"])).angle))
    return {"position_error_cm": {"mean": round(100 * sum(pos) / len(pos), 3), "max": round(100 * max(pos), 3)},
            "rotation_error_deg": {"mean": round(sum(ang) / len(ang), 4), "max": round(max(ang), 4)}}


def main(argv: list[str]) -> int:
    o = options(argv)
    shot: Path = o["shot"]
    record = json.loads((shot / "shot.json").read_text("utf-8"))
    plate = whole((o["plate"] or newest(shot)).absolute(), record["frames"])  # the report names it, for the import
    layout = shot / "layout" / f"{shot.name}_layout.blend"
    track_dir = shot / "track"
    taken = [int(m[1]) for p in track_dir.iterdir() if (m := VERSION.match(p.name))] if track_dir.is_dir() else []
    version = f"v{max(taken, default=0) + 1:03d}"
    if len(version) > 4:
        raise SystemExit(f"{track_dir} has v999, the last number there is")
    matte_first = None if str(o["matte"]) == "none" else o["matte"] or roto(shot)
    if matte_first:  # a roto is a check of the line-up when there is one, never needed for it
        matte_first = whole(matte_first, record["frames"], "--matte none tracks without it")
    print(f"plate {plate}; next track {version}")
    if o["dry_run"]:
        return 0

    clip, report = track_and_solve(plate, record)
    report = {"plate": str(plate), "fps": record["fps"], "settings": SETTINGS, **report}
    tracks = [tr for tr in clip.tracking.tracks if tr.has_bundle]
    bundles = np.array([list(tr.bundle) for tr in tracks])
    cameras = np.array([list(c.matrix.to_translation()) for c in clip.tracking.objects.active.reconstruction.cameras])
    survey = survey_points(layout, 120000)
    first = record["frames"][0]
    matte = read_frames(plate, matte_first, list(range(first, first + report["frames"], 4)), clip.size)
    pick = np.random.default_rng(2).choice(len(survey[0]), 6000, replace=False)
    coarse = tuple(a[pick] for a in survey)
    few = {f: matte[f] for f in list(matte)[:: max(1, len(matte) // 3)]}
    started = time.monotonic()
    _, fit, s, r, t, tried = line_up(bundles, cameras, survey[0], lambda s_, r_, t_: overlap(clip, s_, r_, t_, coarse, few, first),
                                     lambda s_, r_, t_: overlap(clip, s_, r_, t_, survey, matte, first, 4, texture=True))
    plate_score = overlap(clip, s, r, t, survey, matte, first, 4, texture=True)
    roto_check = overlap(clip, s, r, t, survey, matte, first, silhouette="only") if matte_first else None
    report.update(plate_score=round(plate_score, 4), roto=str(matte_first) if matte_first else None,
                  roto_overlap=None if roto_check is None else round(roto_check, 4), survey_fit_cm=round(100 * fit, 3),
                  poses_scored=tried, line_up_seconds=round(time.monotonic() - started, 1))
    cam = lined_up_camera(clip, s, r, t, record)
    if o["truth"]:
        report["against_truth"] = against_truth(cam, o["truth"])

    failed = [why for ok, why in (
        (clip.tracking.objects.active.reconstruction.average_error <= o["max_error"], f"error {report['error_px']} px is above {o['max_error']}"),
        (report["frames_solved"] == report["frames"], f"{report['frames_solved']} of {report['frames']} frames solved"),
        (plate_score >= MIN_PLATE_SCORE, f"the set seen through the track matches the plate {plate_score:.3f}, under {MIN_PLATE_SCORE}"),
        (roto_check is None or roto_check >= MIN_ROTO_OVERLAP, f"the set's silhouette overlaps the roto {roto_check or 0:.3f}, under {MIN_ROTO_OVERLAP}"),
    ) if not ok]
    report["status"] = "published" if not failed else "for a person to track: " + "; ".join(failed)
    print("REPORT", json.dumps(report))
    if failed:
        out = Path(os.environ.get("TEMP", ".")) / f"{shot.name}_track_failed.json"
        out.write_text(json.dumps(report, indent=1), "utf-8")
        print(f"NOT PUBLISHED: {report['status']} (report in {out})", file=sys.stderr)
        return 1

    staging = track_dir / f".{version}.{secrets.token_hex(4)}.tracking"  # its own: two runs may take one number
    try:
        staging.mkdir(parents=True)
        name = f"{shot.name}_track_{version}"
        scene = bpy.context.scene
        for o_ in scene.objects:
            o_.select_set(o_ is cam)
        bpy.context.view_layer.objects.active = cam
        bpy.ops.wm.alembic_export(filepath=str(staging / f"{name}.abc"), start=scene.frame_start, end=scene.frame_end,
                                  selected=True)
        (staging / "report.json").write_text(json.dumps(report, indent=1), "utf-8")
        bpy.ops.wm.save_as_mainfile(filepath=str(staging / f"{name}.blend"), copy=True)
        # the playblast, through the camera as it was just written (the file that ships), for a person
        # to approve the track and for a check to read; in the version before it is in place. It reads
        # a copy of the .abc from outside the version: Blender keeps an imported Alembic open until it
        # quits, removing its cache file does not let go, and Windows then refuses the rename (seen
        # 2026-12-22).
        shipped_copy = Path(tempfile.mkdtemp(prefix=f"{name}_")) / f"{name}.abc"
        shutil.copy2(staging / f"{name}.abc", shipped_copy)
        before = set(bpy.data.objects)
        bpy.ops.wm.alembic_import(filepath=str(shipped_copy))
        shipped = next(o for o in set(bpy.data.objects) - before if o.type == "CAMERA")
        note = f"{shot.name} track {version}  solve {report['error_px']} px  focal {report['focal_length_mm']} mm"
        blast = playblast(clip, shipped, bpy.data.collections.get("set"), plate, record, staging, name, note)
        report["playblast"] = {k: v for k, v in blast.items() if k != "frames_detail"}
        (staging / "report.json").write_text(json.dumps(report, indent=1), "utf-8")
        os.rename(staging, track_dir / version)
    finally:
        shutil.rmtree(staging, ignore_errors=True)
    print(f"TRACKED {version} {track_dir / version}")
    return 0


if __name__ == "__main__":
    end(main)
