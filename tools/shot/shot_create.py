"""Make a shot from its show's template and its facts (a trial of ADR-036's shot creation).

    uv run python tools/shot/shot_create.py --show-root <show root> --shot sh010 \\
        [--blender <blender>] [--nuke <Nuke> --nuke-arg=--indie] [--dry-run]

No model in it. The shot's facts are what BjornIO wrote of the client's delivery,
``<show root>/bjornio/facts/<shot>.facts.json``, in the format of ``shot_record.v1.json``
(ADR-048). They are taken as they are: with that file there, none of them is typed. A shot that
did not come through BjornIO has no such file, and its facts are typed instead:

    --sequence s000 --frames 1001-1024 --size 640x360 [--handles 8] [--fps 23.976]
    [--lens 35] [--sensor 36] [--flags none | --flags gore,talent_nda]

It reads ``<show root>/_template`` and writes ``<show root>/<sequence>/<shot>``:

- the shot's folders, ``folders.txt``'s list, one a line;
- each template file under the shot's name (``template_layout.blend`` becomes
  ``<shot>_layout.blend``), a ``.blend`` set to the shot's frames, rate and size by Blender, a USD
  stage to its time codes and rate by ``pxr``;
- the comp script, written by ``recipes/nuke/shot_comp.py``, when ``--nuke`` is given;
- ``shot.json``, the shot record: the facts, and the show's ``config.ocio`` where it has one.

Content flags are a person's word (ADR-048). Where nobody has said, the record does not say
either, and the shot stays on local models: this never writes an empty list that nobody gave.

A shot is made once. Its folder may be there with ``in/`` in it (BjornIO puts the client's files
there first); anything else there stops this, and it says where the shot's record and the facts
differ. Everything is made in a folder beside the shot and moved into place at the end, the record
last, so a failure leaves no half a shot. The facts are read again before that: flags that a
person set meanwhile stop it.

ADR-036 has the real command set the facts with the workers' own ops. This one runs Blender,
``pxr`` and Nuke itself.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

from pydantic import ValidationError
from vfx_contracts.shot_record import ShotRecord

sys.path.insert(0, str(Path(__file__).resolve().parent))
from rate import blender_rate

REPO = Path(__file__).resolve().parents[2]
NAME = re.compile(r"[A-Za-z0-9_](?:[A-Za-z0-9_.-]*[A-Za-z0-9_-])?")
TYPED = ("sequence", "frames", "handles", "fps", "size", "lens", "sensor", "flags")
STAGES = {".usd", ".usda", ".usdc"}
# Blender clamps a value out of its range without a word, so each is read back before the save.
SET_FACTS = """
import json, sys, bpy
facts = json.loads(sys.argv[sys.argv.index("--") + 1])
if tuple(bpy.data.version[:2]) > tuple(bpy.app.version[:2]):
    raise SystemExit("FACTS_REFUSED the template was saved by Blender %d.%d, newer than this one"
                     % tuple(bpy.data.version[:2]))
for scene in bpy.data.scenes:
    render = scene.render
    scene.frame_start, scene.frame_end = facts["frames"]
    scene.frame_start = facts["frames"][0]
    render.fps, render.fps_base = facts["rate"]
    render.resolution_x, render.resolution_y = facts["size"]
    render.resolution_percentage = 100
    scene.frame_set(facts["frames"][0])
    took = [[scene.frame_start, scene.frame_end], [render.resolution_x, render.resolution_y]]
    if took != [facts["frames"], facts["size"]]:
        raise SystemExit("FACTS_REFUSED Blender holds frames and size as %s" % took)
bpy.ops.wm.save_mainfile()
print("FACTS_SET", bpy.data.filepath)
"""


def number(text: str) -> int | float:
    value = float(text)
    return int(value) if value.is_integer() else value


def arguments(argv: list[str]) -> argparse.Namespace:
    p = argparse.ArgumentParser(prog="shot_create.py")
    p.add_argument("--show-root", type=Path, required=True)
    p.add_argument("--shot", required=True)
    typed = p.add_argument_group("the facts, where BjornIO wrote none for the shot")
    typed.add_argument("--sequence")
    typed.add_argument("--frames", help="first-last with the handles in it, e.g. 1001-1024")
    typed.add_argument("--handles", type=int, help="how many of the frames are handles at each end")
    typed.add_argument("--fps", type=number, help="24 where it is left out")
    typed.add_argument("--size", help="WxH, e.g. 640x360")
    typed.add_argument("--lens", type=number, help="the focal length in mm, where known")
    typed.add_argument("--sensor", type=number, help="the sensor's width in mm, where known")
    typed.add_argument(
        "--flags",
        help="what a person says of the shot's content: its flags with commas between, e.g. "
        "gore,talent_nda, or none; left out, nobody has said and the shot stays on local models",
    )
    p.add_argument("--blender", help="Blender, for the template's .blend files; else the PATH's")
    p.add_argument("--nuke", help="Nuke, to write the comp script; left out, none is written")
    p.add_argument("--nuke-arg", action="append", default=[], help="e.g. --nuke-arg=--indie")
    p.add_argument("--dry-run", action="store_true")
    a = p.parse_args(argv)
    a.show_root = Path(os.path.abspath(a.show_root))
    return a


# ---- the facts ----


def facts_file(show_root: Path, shot: str) -> Path:
    """Where BjornIO keeps a shot's facts (its README, "A shot's facts for Bjorn")."""
    return show_root / "bjornio" / "facts" / f"{shot}.facts.json"


def read_json(path: Path) -> dict | None:
    """The object in a file, None where there is no file."""
    try:
        has = json.loads(path.read_text("utf-8"))
    except FileNotFoundError:
        return None
    except OSError as e:
        raise SystemExit(f"{path} cannot be read: {e.strerror}") from e
    except ValueError as e:
        raise SystemExit(f"{path} is not JSON") from e
    if not isinstance(has, dict):
        raise SystemExit(f"{path} holds no shot record")
    return has


def typed_facts(a: argparse.Namespace) -> dict:
    if lacks := [f"--{k}" for k in ("sequence", "frames", "size") if getattr(a, k) is None]:
        raise SystemExit(
            f"There are no facts at {facts_file(a.show_root, a.shot)}. Write them in BjornIO "
            f'("Facts for Bjorn"), or type them: {", ".join(lacks)} missing.'
        )
    if not (frames := re.fullmatch(r"([0-9]+)-([0-9]+)", a.frames)):
        raise SystemExit(f"--frames is first-last, e.g. 1001-1024, not {a.frames!r}")
    if not (size := re.fullmatch(r"([0-9]+)x([0-9]+)", a.size)):
        raise SystemExit(f"--size is WxH, e.g. 640x360, not {a.size!r}")
    facts = {
        "show": a.show_root.name,
        "sequence": a.sequence,
        "shot": a.shot,
        "frames": [int(frames[1]), int(frames[2])],
        "fps": 24 if a.fps is None else a.fps,
        "size": [int(size[1]), int(size[2])],
    }
    if a.handles is not None:
        facts["handles"] = a.handles
    if a.flags is not None:  # never an empty list that no person gave
        facts["content_flags"] = [] if a.flags == "none" else a.flags.split(",")
        if "none" in facts["content_flags"]:
            raise SystemExit("--flags is none alone, or the flags that apply")
    camera = {"lens_mm": a.lens, "sensor_width_mm": a.sensor}
    if camera := {k: v for k, v in camera.items() if v is not None}:
        facts["camera"] = {**camera, "source": "person"}
    return facts


def the_facts(a: argparse.Namespace) -> tuple[dict, str]:
    """The shot's facts, checked, and where they are from."""
    path = facts_file(a.show_root, a.shot)
    facts = read_json(path)
    if facts is None:
        facts, source = typed_facts(a), "what was typed"
    else:
        source = str(path)
        if typed := [f"--{k}" for k in TYPED if getattr(a, k) is not None]:
            raise SystemExit(
                f"{path} has the shot's facts, so {', '.join(typed)} cannot be typed as well. "
                "Change them in BjornIO and write the facts again."
            )
    check(facts, a, source)
    return facts, source


def check(facts: dict, a: argparse.Namespace, source: str) -> None:
    """That they are a valid shot record of this shot, and what a schema cannot say of one."""
    try:
        ShotRecord.model_validate(facts)
    except ValidationError as e:
        wrong = "; ".join(f"{'.'.join(map(str, x['loc']))}: {x['msg']}" for x in e.errors())
        raise SystemExit(f"{source} is no valid shot record: {wrong}") from e
    if own := sorted(facts.keys() & {"gate", "suggested"}):
        raise SystemExit(f"{source} has {own}: the gate is set in Bjorn, by a person")
    if facts["shot"] != a.shot:
        raise SystemExit(f"{source} is of {facts['shot']}, not {a.shot}")
    if os.path.normcase(facts["show"]) != os.path.normcase(a.show_root.name):
        raise SystemExit(f"{source} is of the show {facts['show']}, not {a.show_root.name}")
    facts["frames"] = [int(f) for f in facts["frames"]]  # 1001.0 is a whole number in JSON, not in Python's range
    for name in (facts["sequence"], facts["shot"]):
        if not NAME.fullmatch(name):
            raise SystemExit(f"{name!r} is in files' names: letters, digits, _, - and . only")
    first, last = facts["frames"]
    if first > last:
        raise SystemExit(f"{source} has frames {first} to {last}: the first comes after the last")
    if last - first + 1 <= 2 * facts.get("handles", 0):
        raise SystemExit(f"{source} has no frame between its handles")


# ---- the template ----


def template_folders(template: Path) -> list[str]:
    """The shot's folders, one a line of ``folders.txt``, each inside the shot."""
    lines = (template / "folders.txt").read_text("utf-8-sig").splitlines()
    folders = [line.strip().replace("\\", "/") for line in lines if line.strip()]
    for folder in folders:
        if folder.startswith("/") or ":" in folder or not {".", ".."}.isdisjoint(folder.split("/")):
            raise SystemExit(f"{template / 'folders.txt'} has {folder}, which is not inside a shot")
    return folders


def template_files(template: Path, shot: str) -> dict[Path, Path]:
    """Each file of the template, and what it is called in the shot, relative to its folder."""
    if not (template / "folders.txt").is_file():
        raise SystemExit(f"no template at {template}: it needs a folders.txt")
    files = {}
    for src in sorted(p for p in template.rglob("*") if p.is_file()):
        to = src.relative_to(template)
        if to == Path("folders.txt") or re.fullmatch(r"\.blend[0-9]+", src.suffix):
            continue
        if to.parts[0] == "in":
            raise SystemExit(f"{src}: in/ is the client's, and a template puts nothing there")
        files[src] = to.with_name(src.name.replace("template", shot))
    taken = {Path("shot.json"): "the shot's record"}
    for src, to in files.items():
        if (same := Path(os.path.normcase(to))) in taken:
            raise SystemExit(f"{src} would be {to} in the shot, and so would {taken[same]}")
        taken[same] = str(src)
    return files


def program(given: str | None, name: str) -> str:
    if not (found := shutil.which(given or name)):
        raise SystemExit(f"{given or name} is not there: name it with --{name}")
    return found


def run(command: list[str], ok: str) -> None:
    done = subprocess.run(
        command, capture_output=True, text=True, encoding="utf-8", errors="replace", check=False
    )
    if done.returncode != 0 or ok not in done.stdout:
        said = f"{done.stdout[-1500:]}\n{done.stderr[-1500:]}"
        raise SystemExit(f"{command[0]} failed ({done.returncode}), and no shot was made:\n{said}")


def set_stage(path: Path, facts: dict) -> None:
    from pxr import Sdf

    layer = Sdf.Layer.FindOrOpen(str(path))
    if layer is None:
        raise SystemExit(f"{path.name} of the template is no USD layer, and no shot was made")
    layer.startTimeCode, layer.endTimeCode = facts["frames"]
    layer.framesPerSecond = layer.timeCodesPerSecond = facts["fps"]
    if not layer.Save():
        raise SystemExit(f"{path.name} could not be saved, and no shot was made")


def build(folder: Path, files: dict[Path, Path], record: dict, a: argparse.Namespace) -> None:
    """The whole shot in `folder`, but for the client's ``in/``."""
    shot, (first, last), (width, height) = record["shot"], record["frames"], record["size"]
    for src, to in files.items():
        (folder / to).parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(src, folder / to)
    facts = {"frames": [first, last], "rate": blender_rate(record["fps"]), "size": [width, height]}
    for to in files.values():
        path = folder / to
        if to.suffix == ".blend":
            opened = [a.blender, "--background", "--factory-startup", str(path)]
            run([*opened, "--python-expr", SET_FACTS, "--", json.dumps(facts)], "FACTS_SET")
            path.with_suffix(".blend1").unlink(missing_ok=True)
        elif to.suffix in STAGES:
            set_stage(path, record)
    if a.nuke:
        comp = [str(REPO / "recipes" / "nuke" / "shot_comp.py"), "--out"]
        comp += [str(folder / "comp" / f"{shot}_comp"), f"--frames={first}-{last}"]
        # "=": Nuke takes a lone number at the end of its command line for a frame range
        comp += ["--size", f"{width}x{height}", f"--fps={record['fps']}"]
        run([a.nuke, *a.nuke_arg, "-t", *comp], "SHOT_COMP_WRITTEN")
    (folder / "shot.json").write_text(json.dumps(record, indent=1, ensure_ascii=False), "utf-8")


# ---- putting it in place ----


def made_already(shot_dir: Path, facts: dict) -> None:
    """Stops where the shot has more than ``in/``, and says how its record differs from the facts."""
    there = sorted(p.name for p in shot_dir.iterdir()) if shot_dir.is_dir() else []
    if not [n for n in there if n != "in"]:
        return
    says = [f"{shot_dir} has {', '.join(there)}: a shot is made once, and nothing was changed."]
    if (was := read_json(shot_dir / "shot.json")) is not None:
        for key in sorted((facts.keys() | was.keys()) - {"colour_config", "gate", "suggested"}):
            if facts.get(key) != was.get(key):
                old, new = (json.dumps(x[key]) if key in x else "not said" for x in (was, facts))
                says.append(f"  {key}: its shot.json has {old}, the facts {new}")
    raise SystemExit("\n".join(says))


def clients_folders(shot_dir: Path, folders: list[str]) -> list[Path]:
    """The template's folders in ``in/``, the client's, none of them where a file of theirs is."""
    clients = [shot_dir / f for f in folders if Path(f).parts[0] == "in"]
    for folder in clients:
        for path in (folder, *folder.parents):
            if path.exists() and not path.is_dir():
                raise SystemExit(f"{path} is a file, where the shot has a folder: no shot was made")
    return clients


def claim(staging: Path) -> None:
    """Makes the folder a shot is built in. It has one name, so one run at a time makes the shot."""
    try:
        staging.mkdir(parents=True)
    except OSError as e:
        if staging.is_dir():
            why = "this shot is being made now, or a run broke off: remove it then"
            raise SystemExit(f"{staging} is there: {why}") from e
        raise SystemExit(f"{staging} could not be made, so no shot was: {e}") from e


def place(staging: Path, shot_dir: Path) -> None:
    """The finished shot where it belongs. All of it or nothing, and its record last."""
    if not shot_dir.exists():
        os.rename(staging, shot_dir)
        return
    names = sorted((p.name for p in staging.iterdir()), key=lambda n: (n == "shot.json", n))
    moved = []
    try:
        for name in names:
            os.rename(staging / name, shot_dir / name)
            moved.append(name)
    except OSError:
        for name in moved:
            os.rename(shot_dir / name, staging / name)
        raise


def main(argv: list[str]) -> int:
    for out in (sys.stdout, sys.stderr):  # a piped one on Windows has no letter outside its code page
        if hasattr(out, "reconfigure"):
            out.reconfigure(errors="backslashreplace")
    a = arguments(argv)
    facts, source = the_facts(a)
    shot_dir = a.show_root / facts["sequence"] / facts["shot"]
    template = a.show_root / "_template"
    files = template_files(template, a.shot)
    folders = template_folders(template)
    made_already(shot_dir, facts)
    ours = [f for f in folders if Path(f).parts[0] != "in"]
    clients = clients_folders(shot_dir, folders)
    record = dict(facts)
    if (a.show_root / "config.ocio").is_file():
        record["colour_config"] = "../../config.ocio"

    print(f"{shot_dir}, from {source}")
    print(f"record: {json.dumps(record, ensure_ascii=False)}")
    print(f"folders: {', '.join(folders)}; files: {', '.join(p.as_posix() for p in files.values())}")
    if "content_flags" not in facts:
        print(
            "content flags: nobody has said, so Bjorn keeps the shot on local models, and "
            "track_run.ps1 stops until its shot.json has them"
        )
    if not (shot_dir / "in" / "plate").is_dir():
        print(
            f"no plate in {shot_dir / 'in' / 'plate'}, where track_shot.py looks for it. BjornIO "
            "puts it there when the show's folder is {sequence}/{shot}/in/{kind}/{name}"
        )
    if a.dry_run:
        return 0

    if any(to.suffix == ".blend" for to in files.values()):
        a.blender = program(a.blender, "blender")
    if a.nuke:
        a.nuke = program(a.nuke, "nuke")
    staging = shot_dir.with_name(f".{a.shot}.creating")  # one name: whoever makes it makes the shot
    claim(staging)
    try:
        build(staging, files, record, a)
        for folder in ours:
            (staging / folder).mkdir(parents=True, exist_ok=True)
        if (read_json(facts_file(a.show_root, a.shot)) or typed_facts(a)) != facts:
            raise SystemExit("The facts changed while the shot was made, so none was. Run it again.")
        made_already(shot_dir, facts)
        place(staging, shot_dir)
    except OSError as e:
        raise SystemExit(f"The shot could not be put at {shot_dir}, and none was made: {e}") from e
    finally:
        shutil.rmtree(staging, ignore_errors=True)
    print("SHOT_CREATED", shot_dir)
    for folder in clients:  # they may be there already
        try:
            folder.mkdir(parents=True, exist_ok=True)
        except OSError as e:
            print(f"The shot is made, but not its folder {folder}: {e}", file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
