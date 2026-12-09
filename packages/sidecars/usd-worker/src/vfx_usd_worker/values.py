"""JSON values to USD attribute values and back.

``set_param`` and ``create_node`` send JSON; an attribute has a type. ``to_usd`` turns a JSON
value into the value an attribute of that type takes, and refuses one that does not fit: USD's
own ``Set`` casts too freely for a wire (``true`` becomes ``1.0`` on a double). ``to_json``
goes the other way for ``scene.inspect``, and keeps the answer bounded.
"""

from __future__ import annotations

import math
import os
from collections.abc import Callable
from typing import Any

from pxr import Gf, Sdf
from vfx_contracts._base import MAX_SAFE_INT

__all__ = ["MAX_INLINE_ARRAY", "BadValue", "infer_type", "to_json", "to_usd"]

MAX_INLINE_ARRAY = 16
"""An array longer than this is answered as its type and length: a mesh's points would fill
the model's context."""

_VECTORS = (
    Gf.Vec2d, Gf.Vec2f, Gf.Vec2h, Gf.Vec2i,
    Gf.Vec3d, Gf.Vec3f, Gf.Vec3h, Gf.Vec3i,
    Gf.Vec4d, Gf.Vec4f, Gf.Vec4h, Gf.Vec4i,
)  # fmt: skip
_INT_VECTORS = (Gf.Vec2i, Gf.Vec3i, Gf.Vec4i)
_MATRICES = (Gf.Matrix2d, Gf.Matrix3d, Gf.Matrix4d)
_QUATERNIONS = (Gf.Quatd, Gf.Quatf, Gf.Quath)

_INT32 = (-(2**31), 2**31 - 1)
# An integer type's range, cut to what the wire carries (every integer within ±(2^53 − 1)).
_INT_RANGES = {
    "int": _INT32,
    "uint": (0, 2**32 - 1),
    "int64": (-MAX_SAFE_INT, MAX_SAFE_INT),
    "uint64": (0, MAX_SAFE_INT),
    "uchar": (0, 255),
}

AssetCheck = Callable[[str], None]
"""Called with every asset path a value holds, before it is set: the worker's path jail."""


class BadValue(Exception):
    """A value an attribute cannot take. ``detail`` is the token for ``error.data.detail``."""

    def __init__(self, detail: str, reason: str) -> None:
        super().__init__(reason)
        self.detail = detail
        self.reason = reason


def _mismatch(expected: str) -> BadValue:
    # The value itself is never quoted: it may be large, and an error names what was expected.
    return BadValue("PARAM_TYPE_MISMATCH", f"expected {expected}")


def _number(value: Any) -> float:
    if isinstance(value, bool) or not isinstance(value, int | float) or not math.isfinite(value):
        raise _mismatch("a number")
    return float(value)


def _integer(value: Any, low: int, high: int) -> int:
    if isinstance(value, float) and value.is_integer():
        value = int(value)  # 5.0 is an integer on this wire
    if isinstance(value, bool) or not isinstance(value, int) or not low <= value <= high:
        raise _mismatch(f"an integer from {low} to {high}")
    return value


def _vector(value: Any, kind: Any) -> Any:
    size = kind.dimension
    if not isinstance(value, list) or len(value) != size:
        raise _mismatch(f"a list of {size} numbers")
    if kind in _INT_VECTORS:
        return kind(*(_integer(part, *_INT32) for part in value))
    return kind(*(_number(part) for part in value))


def _matrix(value: Any, kind: Any) -> Any:
    size = kind.dimension[0]
    expected = f"{size} rows of {size} numbers, or {size * size} numbers"
    if not isinstance(value, list):
        raise _mismatch(expected)
    if len(value) == size and all(isinstance(row, list) and len(row) == size for row in value):
        value = [part for row in value for part in row]
    if len(value) != size * size:
        raise _mismatch(expected)
    return kind(*(_number(part) for part in value))


def _asset(value: Any, check: AssetCheck) -> Sdf.AssetPath:
    if not isinstance(value, str):
        raise _mismatch("a file path")
    if not value:
        return Sdf.AssetPath()  # an empty path clears the opinion's file
    check(value)
    # USD separates with "/" on every platform; a backslash is only a separator on Windows.
    return Sdf.AssetPath(value.replace("\\", "/") if os.name == "nt" else value)


def _scalar(value: Any, scalar: Sdf.ValueTypeName, check: AssetCheck) -> Any:
    kind = type(scalar.defaultValue)
    if kind is bool:
        if not isinstance(value, bool):
            raise _mismatch("true or false")
        return value
    if kind is int:
        limits = _INT_RANGES.get(str(scalar))
        if limits is None:
            raise BadValue("UNSUPPORTED_PARAM_TYPE", f"the type {scalar} is not set by this worker")
        return _integer(value, *limits)
    if kind is float:
        return _number(value)
    if kind is str:
        if not isinstance(value, str):
            raise _mismatch("a string")
        return value
    if kind is Sdf.AssetPath:
        return _asset(value, check)
    if kind is Sdf.TimeCode:
        return Sdf.TimeCode(_number(value))
    if kind in _VECTORS:
        return _vector(value, kind)
    if kind in _MATRICES:
        return _matrix(value, kind)
    raise BadValue("UNSUPPORTED_PARAM_TYPE", f"the type {scalar} is not set by this worker")


def to_usd(value: Any, type_name: Sdf.ValueTypeName, check: AssetCheck) -> Any:
    """``value`` as an attribute of ``type_name`` takes it, or :class:`BadValue`."""
    if not type_name.isArray:
        return _scalar(value, type_name, check)
    if not isinstance(value, list):
        raise _mismatch("a list")
    items = [_scalar(item, type_name.scalarType, check) for item in value]
    return type(type_name.defaultValue)(items)  # the VtArray class of this type


def infer_type(value: Any) -> Sdf.ValueTypeName:
    """The type of a new attribute, from the JSON value it is created with. A number is a
    ``double`` whether it was written ``2`` or ``2.0``: the wire does not keep the two apart."""

    def kind(item: Any) -> type | None:
        if isinstance(item, bool):
            return bool
        if isinstance(item, int | float):
            return float
        return str if isinstance(item, str) else None

    names = {bool: Sdf.ValueTypeNames.Bool, float: Sdf.ValueTypeNames.Double, str: Sdf.ValueTypeNames.String}
    if isinstance(value, list):
        kinds = {kind(item) for item in value}
        if len(kinds) == 1 and None not in kinds:
            return names[kinds.pop()].arrayType
    elif kind(value) is not None:
        return names[kind(value)]
    raise BadValue(
        "UNSUPPORTED_PARAM_TYPE",
        "a new attribute takes a boolean, a number, a string, or a list of one of them",
    )


def _json_number(value: int | float) -> int | float | str:
    """A number the wire carries, or its text: every number in an answer is finite and
    within ±(2^53 − 1)."""
    if isinstance(value, float) and not math.isfinite(value):
        return str(value)
    return value if -MAX_SAFE_INT <= value <= MAX_SAFE_INT else str(value)


def to_json(value: Any, type_name: str = "") -> Any:
    """An attribute's value as JSON. ``type_name`` labels an array too long to send."""
    if value is None or isinstance(value, bool | str):
        return value
    if isinstance(value, int | float):
        return _json_number(value)
    if isinstance(value, Sdf.AssetPath):
        return value.path
    if isinstance(value, Sdf.TimeCode):
        return _json_number(value.GetValue())
    if isinstance(value, _VECTORS):
        return [_json_number(part) for part in value]
    if isinstance(value, _MATRICES):
        size = value.dimension[0]
        return [[_json_number(value[row, column]) for column in range(size)] for row in range(size)]
    if isinstance(value, _QUATERNIONS):
        return [_json_number(part) for part in (value.GetReal(), *value.GetImaginary())]
    if hasattr(value, "__len__"):  # a VtArray, or a list of the above
        if len(value) > MAX_INLINE_ARRAY:
            return {"array": type_name, "count": len(value)}
        return [to_json(item, type_name) for item in value]
    return str(value)  # a path, a token, anything else: as USD prints it
