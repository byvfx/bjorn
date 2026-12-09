"""JSON values to USD attribute values and back (``vfx_usd_worker.values``): what ``set_param``
may set, what it refuses, and what ``scene.inspect`` answers."""

from __future__ import annotations

from typing import Any

import pytest
from pxr import Gf, Sdf, Vt
from pydantic import TypeAdapter
from vfx_contracts._base import MAX_SAFE_INT, JsonValue
from vfx_usd_worker.values import MAX_INLINE_ARRAY, BadValue, infer_type, to_json, to_usd

T = Sdf.ValueTypeNames
JSON = TypeAdapter(JsonValue)


def convert(value: Any, type_name: Sdf.ValueTypeName) -> Any:
    return to_usd(value, type_name, lambda path: None)


@pytest.mark.parametrize(
    ("value", "type_name", "expected"),
    [
        (True, T.Bool, True),
        (7, T.Int, 7),
        (7.0, T.Int, 7),  # an integral float is an integer on this wire
        (255, T.UChar, 255),
        (2**40, T.Int64, 2**40),
        (3, T.Float, 3.0),
        (0.25, T.Double, 0.25),
        (0.5, T.Half, 0.5),
        ("a", T.String, "a"),
        ("Y", T.Token, "Y"),
        (1001, T.TimeCode, Sdf.TimeCode(1001)),
        ([1, 2.5], T.Float2, Gf.Vec2f(1, 2.5)),
        ([1, 2, 3], T.Double3, Gf.Vec3d(1, 2, 3)),
        ([1, 0.5, 0], T.Color3f, Gf.Vec3f(1, 0.5, 0)),
        ([1, 2, 3], T.Int3, Gf.Vec3i(1, 2, 3)),
        ([1, 2, 3, 4], T.Float4, Gf.Vec4f(1, 2, 3, 4)),
        ([[1, 0], [0, 1]], T.Matrix2d, Gf.Matrix2d(1)),
        (list(range(16)), T.Matrix4d, Gf.Matrix4d(*range(16))),
        ([[1, 0, 0, 0], [0, 1, 0, 0], [0, 0, 1, 0], [5, 6, 7, 1]], T.Matrix4d, Gf.Matrix4d().SetTranslate((5, 6, 7))),
        ([1, 2, 3], T.DoubleArray, Vt.DoubleArray([1, 2, 3])),
        ([], T.IntArray, Vt.IntArray()),
        (["a", "b"], T.TokenArray, Vt.TokenArray(["a", "b"])),
        ([[0, 0, 0], [1, 1, 1]], T.Point3fArray, Vt.Vec3fArray([Gf.Vec3f(0), Gf.Vec3f(1)])),
        ([True, False], T.BoolArray, Vt.BoolArray([True, False])),
    ],
)
def test_a_value_that_fits_is_converted_to_the_attributes_type(
    value: Any, type_name: Sdf.ValueTypeName, expected: Any
) -> None:
    converted = convert(value, type_name)
    assert converted == expected and type(converted) is type(expected)
    # And USD takes it for an attribute of that type, unchanged.
    layer = Sdf.Layer.CreateAnonymous()
    spec = Sdf.AttributeSpec(Sdf.CreatePrimInLayer(layer, "/p"), "a", type_name)
    spec.default = converted
    assert spec.default == expected


@pytest.mark.parametrize(
    ("value", "type_name"),
    [
        (1, T.Bool),
        ("true", T.Bool),
        (True, T.Int),  # a boolean is not a number here, though Python says it is one
        (True, T.Double),
        (1.5, T.Int),
        (2**31 + 5, T.Int),
        (-1, T.UInt),
        (256, T.UChar),
        ("1", T.Double),
        (None, T.Double),
        (float("nan"), T.Double),
        (float("inf"), T.Float),
        (1, T.String),
        ([1, 2], T.Double3),
        ([1, 2, "3"], T.Double3),
        ([1.5, 2, 3], T.Int3),
        ([1, 2, 3], T.Matrix2d),
        ([[1, 2], [3]], T.Matrix2d),
        (5, T.DoubleArray),
        ([1, "a"], T.DoubleArray),
        ([[1, 2]], T.Point3fArray),
        (5, T.Asset),
    ],
)
def test_a_value_that_does_not_fit_is_refused(value: Any, type_name: Sdf.ValueTypeName) -> None:
    with pytest.raises(BadValue) as refused:
        convert(value, type_name)
    assert refused.value.detail == "PARAM_TYPE_MISMATCH"
    assert repr(value) not in refused.value.reason  # what was expected, never what was sent


@pytest.mark.parametrize("type_name", [T.Quatf, T.Quatd, T.QuatfArray, T.Opaque, T.Find("pathExpression")])
def test_a_type_the_worker_does_not_set_says_so(type_name: Sdf.ValueTypeName) -> None:
    with pytest.raises(BadValue) as refused:
        convert([1, 0, 0, 0], type_name)
    assert refused.value.detail == "UNSUPPORTED_PARAM_TYPE"


def test_every_asset_path_goes_through_the_check_before_it_is_set() -> None:
    seen: list[str] = []
    assert to_usd("/shows/a.exr", T.Asset, seen.append) == Sdf.AssetPath("/shows/a.exr")
    array = to_usd(["/shows/b.exr", "/shows/c.exr"], T.AssetArray, seen.append)
    assert type(array) is Sdf.AssetPathArray and len(array) == 2
    assert to_usd("", T.Asset, seen.append) == Sdf.AssetPath()  # clearing names no file
    assert seen == ["/shows/a.exr", "/shows/b.exr", "/shows/c.exr"]

    def refuse(path: str) -> None:
        raise PermissionError(path)

    with pytest.raises(PermissionError):
        to_usd("/etc/passwd", T.Asset, refuse)


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        (True, T.Bool),
        (2, T.Double),  # 2 and 2.0 are one number on the wire
        (2.5, T.Double),
        ("a", T.String),
        ([1, 2.5], T.DoubleArray),
        (["a"], T.StringArray),
        ([True], T.BoolArray),
    ],
)
def test_a_new_attributes_type_comes_from_its_value(value: Any, expected: Sdf.ValueTypeName) -> None:
    assert infer_type(value) == expected
    convert(value, expected)


@pytest.mark.parametrize("value", [None, {}, {"a": 1}, [], [1, "a"], [True, 1], [[1, 2]], [None]])
def test_a_value_no_type_can_be_read_from_is_refused(value: Any) -> None:
    with pytest.raises(BadValue) as refused:
        infer_type(value)
    assert refused.value.detail == "UNSUPPORTED_PARAM_TYPE"


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        (None, None),
        (True, True),
        (3, 3),
        (0.5, 0.5),
        ("a", "a"),
        (Sdf.AssetPath("/shows/a.exr"), "/shows/a.exr"),
        (Sdf.TimeCode(1001), 1001.0),
        (Gf.Vec3f(1, 2, 3), [1.0, 2.0, 3.0]),
        (Gf.Vec2i(1, 2), [1, 2]),
        (Gf.Matrix2d(1, 2, 3, 4), [[1.0, 2.0], [3.0, 4.0]]),
        (Gf.Quatf(1, 0, 0, 0), [1.0, 0.0, 0.0, 0.0]),
        (Vt.DoubleArray([1, 2]), [1.0, 2.0]),
        (Vt.Vec3fArray([Gf.Vec3f(1)]), [[1.0, 1.0, 1.0]]),
        (Sdf.AssetPathArray([Sdf.AssetPath("a.exr")]), ["a.exr"]),
        (Vt.TokenArray(["a"]), ["a"]),
        (Sdf.Path("/World"), "/World"),
        # Past what the wire carries: as text, so the answer is still valid.
        (2**60, str(2**60)),
        (1e300, "1e+300"),
        (float("inf"), "inf"),
        (Vt.DoubleArray([float("nan")]), ["nan"]),
    ],
)
def test_a_usd_value_is_answered_as_json_the_wire_carries(value: Any, expected: Any) -> None:
    answer = to_json(value)
    assert answer == expected
    JSON.validate_python(answer)


def test_a_long_array_is_answered_as_its_type_and_length() -> None:
    points = Vt.Vec3fArray([Gf.Vec3f(i) for i in range(MAX_INLINE_ARRAY + 1)])
    assert to_json(points, "point3f[]") == {"array": "point3f[]", "count": MAX_INLINE_ARRAY + 1}
    assert len(to_json(Vt.IntArray(range(MAX_INLINE_ARRAY)), "int[]")) == MAX_INLINE_ARRAY
    assert MAX_SAFE_INT == 2**53 - 1
