"""The frame token in a file name: ``plate.####.exr`` or ``plate.%04d.exr``. No ``nuke`` here.

Nuke takes both spellings in a Read's or a Write's ``file``. A run of ``#`` is a frame number
padded to that many digits; ``%04d`` and ``%d`` are C's. The token is looked for in the file's
name only: one in a folder's name is left alone, and such a path has no token here. A ``%d``
at the start of a word is a token to Nuke too: it wrote ``plate_%depth.exr`` as
``plate_7epth.exr`` for frame 7 (measured).
"""

from __future__ import annotations

import re
from pathlib import PurePath

__all__ = ["expand", "has_token", "printf", "suffix"]

_TOKEN = re.compile(r"#+|%0?[0-9]*d")


def _split(pattern: str) -> tuple[str, str]:
    cut = max(pattern.rfind("/"), pattern.rfind("\\")) + 1
    return pattern[:cut], pattern[cut:]


def has_token(pattern: str) -> bool:
    return _TOKEN.search(_split(pattern)[1]) is not None


def printf(pattern: str) -> str:
    """``pattern`` with each run of ``#`` in its name spelt ``%0Nd``."""
    folder, name = _split(pattern)
    return folder + _TOKEN.sub(
        lambda found: f"%0{len(found[0])}d" if found[0].startswith("#") else found[0], name
    )


def expand(pattern: str, frame: int) -> str:
    """The file of one frame. A pattern without a token is its own file, whatever the frame."""
    folder, name = _split(printf(pattern))
    return folder + _TOKEN.sub(lambda found: found[0] % frame, name)


def suffix(pattern: str) -> str:
    """The file type a name asks for: ``exr`` of ``plate.%04d.exr``, lowercase, ``""`` for none."""
    return PurePath(_split(pattern)[1]).suffix.lower().lstrip(".")
