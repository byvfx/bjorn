"""What a ``.blend`` file says of itself in its first bytes: the Blender that saved it.

Measured on files saved by 4.2 and 5.2 (2026-12-11). Until 4.x a file starts ``BLENDER``,
the pointer size (``_`` or ``-``), the byte order (``v`` or ``V``) and the version in three
digits: ``BLENDER-v402``. From 5.0 it starts ``BLENDER``, the header's size, ``-``, the
format's version, the byte order and the version in four digits: ``BLENDER17-01v0502``. A file
saved compressed is one zstd stream with the same bytes inside.

A Blender older than 5.0 does not know the second form and says of such a file that it is
"not a blend file". This module has no ``bpy`` in it: it reads bytes.
"""

from __future__ import annotations

import re
from typing import BinaryIO

_ZSTD = b"\x28\xb5\x2f\xfd"
_LENGTH = 17
_UNTIL_4 = re.compile(rb"BLENDER[_-][vV]([0-9]{3})")
_FROM_5 = re.compile(rb"BLENDER[0-9]{2}-[0-9]{2}[vV]([0-9]{4})")


def saved_by(head: bytes) -> tuple[int, int] | None:
    """The version of the Blender that wrote a file starting with ``head``, as (major,
    minor): ``(5, 2)``. ``None`` when the bytes are not the start of a ``.blend`` file."""
    match = _FROM_5.match(head) or _UNTIL_4.match(head)
    if match is None:
        return None
    major, minor = divmod(int(match[1]), 100)
    return major, minor


def _inflated(file: BinaryIO) -> bytes:
    """The first bytes of a zstd stream. ``b""`` where they cannot be had: Blender's Python
    has the ``zstandard`` module (measured, 4.2 and 5.2), another Python may not."""
    try:
        import zstandard
    except ImportError:
        return b""
    try:
        reader = zstandard.ZstdDecompressor().stream_reader(file)
        head = b""
        while len(head) < _LENGTH:
            more = reader.read(_LENGTH - len(head))
            if not more:
                break
            head += more
    except zstandard.ZstdError:
        return b""
    return head


def head_of(path: str) -> bytes:
    """The first bytes of the file as Blender would read them, ``b""`` when it cannot be
    read."""
    try:
        with open(path, "rb") as file:
            head = file.read(_LENGTH)
            if not head.startswith(_ZSTD):
                return head
            file.seek(0)
            return _inflated(file)
    except OSError:
        return b""
