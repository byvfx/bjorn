"""A JSON value for a Blender property, strictly: Blender itself would clamp a number that is
out of range and turn a bool into a float without a word, and the agent would read back a
value it never set."""

from __future__ import annotations

import math
from collections.abc import Callable
from typing import Any

__all__ = ["BadValue", "Unsupported", "convert"]


class BadValue(ValueError):
    """The value does not fit the property. ``expected`` says what would."""

    def __init__(self, expected: str) -> None:
        super().__init__(expected)
        self.expected = expected


class Unsupported(ValueError):
    """A property of a kind ``set_param`` does not set."""


def _is_number(value: Any) -> bool:
    return type(value) in (int, float) and math.isfinite(value)


def _float(prop: Any, value: Any) -> float:
    if not _is_number(value) or not prop.hard_min <= value <= prop.hard_max:
        raise BadValue(_range(prop, "a number"))
    return float(value)


def _int(prop: Any, value: Any) -> int:
    # An integral float is an integer, as everywhere on the wire.
    if not _is_number(value) or value != int(value) or not prop.hard_min <= value <= prop.hard_max:
        raise BadValue(_range(prop, "an integer"))
    return int(value)


def _bool(prop: Any, value: Any) -> bool:
    if type(value) is not bool:
        raise BadValue("a boolean")
    return value


def _range(prop: Any, what: str) -> str:
    # A float's hard limits default to ±FLT_MAX: no limit worth naming.
    low, high = prop.hard_min, prop.hard_max
    if abs(low) > 1e30 and abs(high) > 1e30:
        return what
    if abs(high) > 1e30:
        return f"{what}, at least {low:g}"
    if abs(low) > 1e30:
        return f"{what}, at most {high:g}"
    return f"{what} from {low:g} to {high:g}"


_SCALARS: dict[str, Callable[[Any, Any], Any]] = {"FLOAT": _float, "INT": _int, "BOOLEAN": _bool}


def convert(prop: Any, value: Any, resolve: Callable[[str], Any]) -> Any:
    """``value`` as ``prop`` (an RNA property) takes it. ``resolve`` turns a target such as
    ``objects/cam`` into its datablock, for a property that points at one."""
    kind = prop.type
    if kind in _SCALARS:
        one = _SCALARS[kind]
        length = prop.array_length
        if length == 0:
            return one(prop, value)
        if any(prop.array_dimensions[1:]):
            raise Unsupported("an array of more than one dimension")
        if not isinstance(value, list) or len(value) != length:
            raise BadValue(f"a list of {length}")
        return [one(prop, item) for item in value]
    if kind == "STRING":
        if not isinstance(value, str):
            raise BadValue("a string")
        return value
    if kind == "ENUM":
        if prop.is_enum_flag:
            raise Unsupported("a set of flags")
        names = [item.identifier for item in prop.enum_items]
        if not isinstance(value, str) or (names and value not in names):
            raise BadValue("one of " + ", ".join(names[:20]) if names else "a string")
        return value
    if kind == "POINTER":
        if not isinstance(value, str):
            raise BadValue(f"the target of a {prop.fixed_type.identifier}, such as objects/<name>")
        return resolve(value)
    raise Unsupported(f"a {kind.lower()} property")
