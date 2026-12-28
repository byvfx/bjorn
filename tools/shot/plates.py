"""Which of a shot's plates the tracking scripts take. No ``bpy`` in it, so it is tested outside Blender."""

from __future__ import annotations

import re
from pathlib import Path

NUMBERED = re.compile(r"(?<=[._])[0-9]+(?=\.exr$)", re.IGNORECASE)


def came(shot: Path, kind: str, short: str) -> dict[Path, tuple[int, int]]:
    """The folders ``in/<kind>/<shot>_<short>NN_vNNN``, each with its number and version."""
    name = re.compile(rf"{re.escape(shot.name)}_{short}([0-9]+)_v([0-9]+)")
    folder = shot / "in" / kind
    inside = folder.iterdir() if folder.is_dir() else ()
    return {p: (int(m[1]), int(m[2])) for p in inside if (m := name.fullmatch(p.name))}


def newest(shot: Path) -> Path:
    """The first frame of the newest version of the shot's plate. A shot with plates of more than
    one number has a hero, and the shot record does not say which it is: a person names it
    (``--plate``), and nothing is taken for it here."""
    found = came(shot, "plate", "pl")
    if not found:
        raise SystemExit(f"no plate in {shot / 'in' / 'plate'}: approve the delivery first")
    if len({number for number, _ in found.values()}) > 1:
        raise SystemExit(f"{', '.join(sorted(p.name for p in found))}: which is the hero? Name its first frame with --plate")
    return first_of(max(found, key=lambda p: found[p][1]))


def roto(shot: Path) -> Path | None:
    """The first frame of the newest version of element 01, which is taken for the roto, or None
    where no such element came. One that came and holds no frames stops the track: it was to be a
    check of it."""
    found = {p: version for p, (number, version) in came(shot, "element", "el").items() if number == 1}
    return first_of(max(found, key=lambda p: found[p])) if found else None


def first_of(last: Path) -> Path:
    frames = [p for p in last.iterdir() if NUMBERED.search(p.name)]
    if not frames:
        raise SystemExit(f"{last} has no numbered EXR")
    return min(frames, key=number)


def frame_of(first: Path, frame: int) -> Path:
    """Another frame of the sequence that ``first`` is of, its number as wide: 0001, not 1."""
    return first.with_name(NUMBERED.sub(lambda n: f"{frame:0{len(n[0])}d}", first.name))


def number(file: Path) -> int:
    if not (found := NUMBERED.search(file.name)):
        raise SystemExit(f"{file.name} has no frame number before .exr")
    return int(found[0])


def whole(plate: Path, frames: list[int], otherwise: str = "") -> Path:
    """The shot's first frame of the sequence that ``plate`` is of, once every frame of the shot is
    there. Blender counts a sequence up to its first gap and says nothing, so a track of half a
    plate would look finished."""
    number(plate)
    first, last = frames
    gone = [f for f in range(first, last + 1) if not frame_of(plate, f).is_file()]
    if gone:
        some = ", ".join(map(str, gone[:5])) + (f" and {len(gone) - 5} more" if len(gone) > 5 else "")
        raise SystemExit(f"{plate.parent} lacks frames of the shot ({first}-{last}): {some}" + (f". {otherwise}" if otherwise else ""))
    return frame_of(plate, first)
