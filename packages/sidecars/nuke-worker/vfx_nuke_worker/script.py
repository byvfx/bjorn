"""Nuke's script, asked and changed by name (spec 6.13, ADR-044). No ``Node`` object is asked
for anywhere: Nuke Indie hands Python ten of them and then ``None``, and by name every licence
answers the same. Each function here is one or two of ``nuke.tcl``, ``nuke.knob``,
``nuke.exists``; each behaviour noted was measured in Nuke Indie 17.0v3.

A name reaches TCL as part of a command, so no function here takes one that ``NAME`` or
``PATH`` has not matched: the worker checks every name a request carries first.
"""

from __future__ import annotations

import re

import nuke

NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
"""A node's or a knob's name as this worker takes one. Nuke itself warns of a dot or a leading
digit in a node's name and numbers a name that is taken."""
PATH = re.compile(r"[A-Za-z_][A-Za-z0-9_]*(\.[A-Za-z_][A-Za-z0-9_]*)*")
"""A node by name from the script's top: ``Blur1``, or ``Group1.Blur1`` inside a group."""
CLASS = re.compile(r"[A-Z][A-Za-z0-9_]*")
"""A node class. In a script a node is made by the TCL command of its class's name, so the
class a request names is a command to run: one with a capital first, which no command of TCL's
or Nuke's own has (``python``, ``delete``, ``script_save``, ``exit``)."""
ROOT = "root"

_LIST = 'set r ""; foreach n [nodes%s] {append r [knob $n.name] " " [class $n] "\n"}; return $r'
_INPUTS = (
    'set r ""; for {set i 0} {$i < [inputs %(n)s]} {incr i} {set m [input %(n)s $i]; '
    'if {$m == 0} {append r "- "} else {append r [knob $m.name] " "}}; return $r'
)


def tcl(command: str) -> str:
    """``nuke.tcl``, with ``""`` for the ``None`` it gives where the answer is empty."""
    return nuke.tcl(command) or ""


def version() -> str:
    return str(nuke.NUKE_VERSION_STRING)


def indie() -> bool:
    try:
        return bool(nuke.env["indie"])
    except (KeyError, TypeError):
        return False


def extension() -> str:
    """What this licence saves and opens: Indie writes an encrypted ``.nkind`` whatever name
    is asked for, and refuses to open a plain ``.nk`` in terminal mode."""
    return ".nkind" if indie() else ".nk"


def nodes(group: str | None = None) -> list[tuple[str, str]]:
    """The name and class of each node at the script's top, or inside one group, sorted by
    name. (Nuke lists the newest first.)"""
    listed = tcl(_LIST % ("" if group is None else f" {group}"))
    found = [tuple(line.split(" ", 1)) for line in listed.splitlines() if " " in line]
    return sorted((name, kind) for name, kind in found)


def taken(path: str) -> bool:
    """Whether Nuke already answers for this name: a node, or a knob. A node made at the top
    with the name of a knob of the script (``fps``, ``format``) cannot be found by name
    afterwards: ``fps`` goes on meaning the knob (measured)."""
    return bool(nuke.exists(path))


def exists(path: str) -> bool:
    """Whether ``path`` names a node. ``nuke.exists`` is true of a knob too (``Blur1.size``):
    only a node has a knob called ``name``."""
    return bool(nuke.exists(path)) and bool(nuke.exists(f"{path}.name"))


def class_of(path: str) -> str:
    """The class of a node that exists. Of anything else TCL's ``class`` returns a sentence
    ("x is not a node") and raises nothing: ask ``exists`` first."""
    return tcl(f"class {path}")


def knob_names(path: str, *, every: bool = False) -> list[str]:
    """The node's own knobs, or with ``every`` the ones all nodes have as well."""
    return tcl(f"knobs {'-a ' if every else ''}{path}").split()


def has_knob(path: str, knob: str) -> bool:
    """Whether the node has this knob. A node inside a group is named the same way
    (``Group1.Blur1``), and is no knob."""
    return bool(NAME.fullmatch(knob)) and bool(nuke.exists(f"{path}.{knob}")) and not exists(
        f"{path}.{knob}"
    )


def knob_class(path: str, knob: str) -> str:
    return tcl(f"knob -c {path}.{knob}")


def get(path: str, knob: str) -> str:
    """The knob's text as the script holds it: a number, a name, an expression in braces, a
    file name with its frame token and any TCL in it unrun."""
    return nuke.knob(f"{path}.{knob}") or ""


def put(path: str, knob: str, text: str) -> None:
    nuke.knob(f"{path}.{knob}", text)


def filename(path: str) -> str:
    """A Read's or a Write's file with the TCL in it run and the frame token kept."""
    return tcl(f"filename {path}")


def inputs(path: str) -> list[str | None]:
    """The node at each input, ``None`` at one that is not connected."""
    listed = tcl(_INPUTS % {"n": path}).split()
    return [None if name == "-" else name for name in listed]


def create(kind: str, name: str) -> None:
    """A node of class ``kind`` named ``name``, connected to nothing. Without ``inputs 0`` Nuke
    connects it to whatever was made last."""
    tcl(f"{kind} {{inputs 0 name {name}}}")


def delete(path: str) -> None:
    tcl(f"delete {path}")


def connect(to: str, number: int, source: str) -> None:
    tcl(f"input {to} {number} {source}")


def channels(path: str) -> list[str]:
    """The channels a node gives, each ``layer.channel``, with nothing rendered. A Read asks
    its file's header; one whose file is not there answers ``rgba``'s four and an error line."""
    return tcl(f"channels {path}").split()


def whole(path: str, knob: str) -> int:
    """A knob's value as a whole number, an expression in it worked out: the knob's text is
    ``{1000+1}`` for one, and TCL's ``value`` answers ``1001`` (measured). ``ValueError``
    where there is no number to give."""
    try:
        return int(float(tcl(f"value {path}.{knob}")))
    except (RuntimeError, OverflowError) as error:
        raise ValueError(str(error)) from None


def frame_range() -> tuple[int, int]:
    """The script's own range. ``ValueError`` where it cannot be read."""
    return whole(ROOT, "first_frame"), whole(ROOT, "last_frame")


def clear() -> None:
    nuke.scriptClear()


def load(path: str) -> None:
    """Open a script in place of the one in memory. Raises ``RuntimeError`` when Nuke cannot,
    and then the script in memory is empty or half read: ``scriptOpen`` without a
    ``scriptClear`` before it loads nothing and says nothing, and with it the old script is
    gone before the new one is read."""
    nuke.scriptClear()
    nuke.scriptOpen(path)


def save(path: str, name: str) -> None:
    """The script as it is to ``path``, and its own name back to ``name``: a save moves
    ``root.name`` to the file written, and an expression of the artist's may read it."""
    try:
        nuke.scriptSaveAs(path, overwrite=1)
    finally:
        put(ROOT, "name", name)


def execute(path: str, first: int, last: int) -> None:
    """Render a Write. Raises ``RuntimeError`` with Nuke's sentence, or ``ValueError`` for a
    range it does not take."""
    nuke.execute(path, first, last)
