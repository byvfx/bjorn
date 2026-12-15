"""A JSON value for a Nuke knob, strictly, and a knob's text back as a JSON value. No ``nuke``
here: the worker asks Nuke for the knob's class and hands the text over.

By name, a knob is set from text (``nuke.knob("blur.size", "2")``), and Nuke takes almost any
text (measured, Nuke 17.0v3): ``abc`` into a number is kept as the expression ``{abc}``,
``maybe`` into a checkbox is ``false``, a layer that does not exist is ``none``, and a file
name with ``[...]`` or ``$env(...)`` in it is run as TCL each time the knob is read. So a value
is refused here unless its JSON type is what the knob's class holds, and the worker reads the
knob back after setting it (``same``) and refuses what Nuke changed on the way.
"""

from __future__ import annotations

import math
import re
from typing import Any

__all__ = ["BadValue", "Unsupported", "from_text", "same", "to_text"]

NUMBERS = frozenset(
    {
        "Array_Knob", "Int_Knob", "Double_Knob", "WH_Knob", "XY_Knob", "XYZ_Knob", "UV_Knob",
        "Scale_Knob", "Color_Knob", "AColor_Knob", "BBox_Knob",
    }
)  # fmt: skip
"""One number or a row of them. Nuke prints ten significant digits of each."""
WHOLE = frozenset({"Int_Knob"})
SWITCHES = frozenset({"Boolean_Knob", "Disable_Knob"})
TEXTS = frozenset({"String_Knob", "Multiline_Eval_String_Knob", "EvalString_Knob"})
FILE = "File_Knob"
NAMED = frozenset({"Enumeration_Knob", "ChannelMask_Knob", "Channel_Knob", "Format_Knob"})
"""Set by the name of an item, a layer, a channel, or a format."""
CODE = frozenset({"PythonKnob", "PyScript_Knob", "Script_Knob"})
"""Python or TCL Nuke runs by itself (``beforeRender``, ``onScriptLoad``): never set."""

REL_TOLERANCE = 1e-6
_VARIABLE = re.compile(r"\$[A-Za-z0-9_{:]")
"""``$name``, ``${name}``, ``$::name``: what TCL reads as a variable. A ``$`` before
anything else (``100 $``) is a dollar sign to it."""


class BadValue(ValueError):
    """The value does not fit the knob. ``expected`` says what would."""

    def __init__(self, expected: str) -> None:
        super().__init__(expected)
        self.expected = expected


class Unsupported(ValueError):
    """A knob of a class ``set_param`` does not set."""


def _is_number(value: Any) -> bool:
    return type(value) in (int, float) and math.isfinite(value)


def _number(value: Any, *, whole: bool) -> str:
    if not _is_number(value) or (whole and value != int(value)):
        raise BadValue("an integer" if whole else "a number")
    # An integral float is an integer, as everywhere on the wire.
    return str(int(value)) if value == int(value) else repr(float(value))


def _plain(value: Any, what: str) -> str:
    if not isinstance(value, str):
        raise BadValue(what)
    if "[" in value:
        # Nuke would run what is between the brackets as TCL, which reaches Python.
        raise BadValue(f"{what} without a [ (Nuke would run it as TCL)")
    if _VARIABLE.search(value):
        # A knob Nuke evaluates (a Text node's message) reads it as a TCL variable when
        # the node renders: $env(NAME) would draw the worker's environment into a frame
        # (measured).
        raise BadValue(f"{what} without a $name (Nuke would read it as a TCL variable)")
    return value


def to_text(knob_class: str, value: Any) -> str:
    """``value`` as the text Nuke's ``knob`` command sets a knob of this class from."""
    if knob_class in CODE:
        raise Unsupported("a knob that holds code Nuke runs")
    if knob_class in SWITCHES:
        if type(value) is not bool:
            raise BadValue("a boolean")
        return "true" if value else "false"
    if knob_class in NUMBERS:
        whole = knob_class in WHOLE
        if isinstance(value, list):
            if not value:
                raise BadValue("a number or a list of numbers")
            return " ".join(_number(item, whole=whole) for item in value)
        return _number(value, whole=whole)
    if knob_class in TEXTS:
        return _plain(value, "a string")
    if knob_class == FILE:
        text = _plain(value, "a file path")
        if "$" in text:
            raise BadValue("a file path without a $ (Nuke would read it as a TCL variable)")
        # Nuke reads a backslash as an escape: C:\temp\x is C:<tab>empx to it (measured).
        return text.replace("\\", "/")
    if knob_class in NAMED:
        text = _plain(value, "a name")
        if not text.strip():
            raise BadValue("a name")
        return text
    raise Unsupported(f"a {knob_class}")


def _row(text: str) -> list[float] | None:
    """The numbers Nuke printed, ``None`` for anything else (an expression is ``{...}``)."""
    try:
        row = [float(word) for word in text.split()]
    except ValueError:
        return None
    return row if row and all(math.isfinite(number) for number in row) else None


def same(knob_class: str, text: str, read_back: str) -> bool:
    """Whether the knob, read after ``text`` was set, holds what was set."""
    if knob_class in NUMBERS:
        sent, held = _row(text), _row(read_back)
        if sent is None or held is None:
            return False
        if len(held) == 1 and len(sent) > 1:
            # Nuke prints one number for a row that is all the same (a WH of 3 3 is "3").
            held = held * len(sent)
        return len(sent) == len(held) and all(
            math.isclose(a, b, rel_tol=REL_TOLERANCE, abs_tol=1e-9)
            for a, b in zip(sent, held, strict=True)
        )
    if knob_class == "Format_Knob":
        # A format set by its name reads back as its numbers and then the name.
        return read_back == text or read_back.split()[-1:] == [text]
    return read_back == text


def from_text(knob_class: str, text: str) -> Any:
    """A knob's text as a JSON value: a number, a list of numbers, a boolean, or the text as
    Nuke gave it (a string, a name, an expression in braces)."""
    if knob_class in SWITCHES and text in ("true", "false"):
        return text == "true"
    if knob_class in NUMBERS:
        row = _row(text)
        if row is not None:
            numbers = [int(number) if number == int(number) else number for number in row]
            return numbers[0] if len(numbers) == 1 else numbers
    return text
