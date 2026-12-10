"""The four rules ``scene.validate`` runs in Blender (spec 6.9, ADR-031). Each looks at the
active scene, the one an export writes."""

from __future__ import annotations

import os
from collections.abc import Callable, Sequence
from typing import Any

import bpy
from vfx_contracts.rpc_protocol import ValidationIssue
from vfx_sidecar_common import ErrorCode, RpcError

__all__ = ["RULES", "check"]

SCALE_TOLERANCE = 1e-6
_FILE_SOURCES = ("FILE", "SEQUENCE", "MOVIE", "TILED")


def _issue(rule: str, code: str, target: str, detail: str) -> ValidationIssue:
    return ValidationIssue(rule=rule, severity="error", target=target, code=code, detail=detail)


def _unapplied_transforms(expected: dict[str, Any]) -> list[ValidationIssue]:
    issues = []
    for obj in bpy.context.scene.objects:
        if obj.type == "MESH" and any(abs(axis - 1.0) > SCALE_TOLERANCE for axis in obj.scale):
            scale = ", ".join(f"{axis:g}" for axis in obj.scale)
            issues.append(
                _issue(
                    "unapplied_transforms",
                    "UNAPPLIED_TRANSFORM",
                    f"objects/{obj.name}",
                    f"the scale is [{scale}], not 1",
                )
            )
    return issues


def _camera(expected: dict[str, Any]) -> list[ValidationIssue]:
    scene = bpy.context.scene
    if scene.camera is not None:
        return []
    return [_issue("camera", "NO_CAMERA", f"scenes/{scene.name}", "the scene has no active camera")]


def _frame_range(expected: dict[str, Any]) -> list[ValidationIssue]:
    wanted = expected.get("frame_range")
    if not (
        isinstance(wanted, list)
        and len(wanted) == 2
        and all(type(frame) in (int, float) and frame == int(frame) for frame in wanted)
    ):
        # A rule that cannot run is refused, as an unknown one is: it must not pass unrun.
        raise RpcError(
            ErrorCode.DCC_SCENE_ERROR,
            "EXPECTED_MISSING",
            rule="frame_range",
            expected="frame_range: [start, end]",
        )
    scene = bpy.context.scene
    start, end = int(wanted[0]), int(wanted[1])
    if (scene.frame_start, scene.frame_end) == (start, end):
        return []
    return [
        _issue(
            "frame_range",
            "FRAME_RANGE_MISMATCH",
            f"scenes/{scene.name}",
            f"the scene's range is {scene.frame_start} to {scene.frame_end}, "
            f"expected {start} to {end}",
        )
    ]


def _image_files(image: Any) -> list[str]:
    path = bpy.path.abspath(image.filepath, library=image.library)
    if image.source == "TILED" and "<UDIM>" in path:
        return [path.replace("<UDIM>", str(tile.number)) for tile in image.tiles]
    return [path]


def _used_by(scene: Any) -> Callable[[Any], bool]:
    """Whether a datablock is used by ``scene``, directly or through what the scene uses (its
    collections, their objects, their materials, a node group inside one)."""
    users = bpy.data.user_map()

    def used(block: Any) -> bool:
        seen, frontier = {block}, [block]
        while frontier:
            current = frontier.pop()
            if current == scene:
                return True
            for user in users.get(current, ()):
                if user not in seen:
                    seen.add(user)
                    frontier.append(user)
        return False

    return used


def _missing_textures(expected: dict[str, Any]) -> list[ValidationIssue]:
    issues = []
    used = _used_by(bpy.context.scene)
    for image in bpy.data.images:
        if image.source not in _FILE_SOURCES or image.packed_file is not None:
            continue  # generated, a render result, or carried inside the .blend
        if not image.filepath or not used(image):
            continue  # another scene's image is not this scene's fault
        missing = [path for path in _image_files(image) if not os.path.isfile(path)]
        if missing:
            issues.append(
                _issue(
                    "missing_textures",
                    "MISSING_TEXTURE",
                    f"images/{image.name}",
                    f"no file at {missing[0]}",
                )
            )
    return issues


RULES: dict[str, Callable[[dict[str, Any]], list[ValidationIssue]]] = {
    "unapplied_transforms": _unapplied_transforms,
    "camera": _camera,
    "frame_range": _frame_range,
    "missing_textures": _missing_textures,
}


def check(names: Sequence[str], expected: dict[str, Any]) -> list[ValidationIssue]:
    """The issues of the named rules, each rule's sorted by target, a rule asked twice run
    once."""
    issues: list[ValidationIssue] = []
    for name in dict.fromkeys(names):
        issues += sorted(RULES[name](expected), key=lambda issue: issue.target)
    return issues
