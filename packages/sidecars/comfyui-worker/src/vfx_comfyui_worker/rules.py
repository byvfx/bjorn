"""The rules ``scene.validate`` runs on the graph and the last run's outputs (spec 6.12).

``dependencies`` asks ComfyUI's ``/object_info``; ``colour_metadata`` reads the last run's
record of the colour boundary; the others read the output files, which are the worker's own
in the scratch dir.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import numpy as np
import OpenEXR
from PIL import Image
from vfx_contracts.rpc_protocol import ValidationIssue
from vfx_sidecar_common import ErrorCode, RpcError

from .graph import Graph, missing_dependencies

__all__ = ["RULES", "RuleInput", "check"]

RULES = ("dependencies", "output_resolution", "output_float", "not_blank", "colour_metadata", "vram_headroom")
COLOUR_FIELDS = ("ocio_config_hash", "input_colorspace", "output_colorspace")
"""What ``colour_metadata`` wants in the run's record: the config and both sides' spaces."""
BLANK_STD = 1e-4
"""A frame whose pixels vary by less than this is solid (ADR-017's black or censored frame)."""
VRAM_HEADROOM_MB = 1024


@dataclass(frozen=True)
class RuleInput:
    graph: Graph
    object_info: dict[str, Any]
    outputs: list[Path]
    """The last run's files, or none when nothing ran."""
    vram_free_mb: int | None
    expected: dict[str, Any]
    colour: dict[str, Any] | None = None
    """The last run's colour record, ``None`` where nothing was converted."""


def _issue(rule: str, code: str, target: str, detail: str, severity: str = "error") -> ValidationIssue:
    return ValidationIssue(rule=rule, severity=severity, target=target, code=code, detail=detail)


def read_image(path: Path) -> tuple[np.ndarray, str]:
    """The pixels of an output, ``height x width x channels``, and how they are stored
    (``float32``, ``float16``, ``uint8``, ``uint16``)."""
    if path.suffix.lower() == ".exr":
        with OpenEXR.File(str(path)) as exr:
            channels = exr.parts[0].channels
            names = [name for name in ("R", "G", "B", "A") if name in channels] or sorted(channels)
            planes = [channels[name].pixels for name in names]
        kinds = {plane.dtype.name for plane in planes}
        stack = np.stack(planes, axis=-1) if planes[0].ndim == 2 else planes[0]
        return stack, kinds.pop() if len(kinds) == 1 else "mixed"
    with Image.open(path) as image:
        pixels = np.asarray(image)
    if pixels.ndim == 2:
        pixels = pixels[:, :, None]
    return pixels, pixels.dtype.name


def _need_outputs(rule: str, given: RuleInput) -> list[ValidationIssue]:
    if given.outputs:
        return []
    return [_issue(rule, "NO_OUTPUTS", "/", "no run has produced an output to check")]


def _dependencies(given: RuleInput) -> list[ValidationIssue]:
    issues = []
    for entry in missing_dependencies(given.graph, given.object_info):
        target = f"nodes/{entry['node_id']}"
        if "model" in entry:
            issues.append(_issue(
                "dependencies", "MODEL_MISSING", target,
                f"{entry['class_type']}.{entry['input']} names a model ComfyUI has not",
            ))
        else:
            issues.append(_issue(
                "dependencies", "NODE_CLASS_MISSING", target,
                f"ComfyUI has no node class {entry['class_type']}",
            ))
    return issues


def _output_resolution(given: RuleInput) -> list[ValidationIssue]:
    wanted = given.expected.get("resolution")
    if not (
        isinstance(wanted, list)
        and len(wanted) == 2
        and all(type(n) in (int, float) and n == int(n) and n > 0 for n in wanted)
    ):
        # A rule that cannot run is refused, as an unknown one is: it must not pass unrun.
        raise RpcError(
            ErrorCode.DCC_SCENE_ERROR,
            "EXPECTED_MISSING",
            rule="output_resolution",
            expected="resolution: [width, height]",
        )
    width, height = int(wanted[0]), int(wanted[1])
    issues = _need_outputs("output_resolution", given)
    for path in given.outputs:
        pixels, _ = read_image(path)
        if pixels.shape[1] != width or pixels.shape[0] != height:
            issues.append(_issue(
                "output_resolution", "RESOLUTION_MISMATCH", path.name,
                f"{pixels.shape[1]}x{pixels.shape[0]}, expected {width}x{height}",
            ))
    return issues


def _output_float(given: RuleInput) -> list[ValidationIssue]:
    issues = _need_outputs("output_float", given)
    for path in given.outputs:
        if path.suffix.lower() != ".exr":
            issues.append(_issue("output_float", "NOT_EXR", path.name, "not an EXR"))
            continue
        _, kind = read_image(path)
        if kind != "float32":
            issues.append(_issue(
                "output_float", "NOT_FLOAT32", path.name, f"its channels are {kind}, not float32"
            ))
    return issues


def _not_blank(given: RuleInput) -> list[ValidationIssue]:
    issues = _need_outputs("not_blank", given)
    for path in given.outputs:
        pixels, _ = read_image(path)
        colour = pixels[:, :, :3].astype(np.float64)
        if not np.isfinite(colour).all():
            issues.append(_issue(
                "not_blank", "NON_FINITE_PIXELS", path.name, "the frame has NaN or infinite pixels",
            ))
            continue
        # Per channel, across the frame: a solid red frame varies between its channels, not
        # across its pixels, and is as blank as a black one.
        if float(colour.reshape(-1, 3).std(axis=0).max()) < BLANK_STD * _scale(pixels):
            issues.append(_issue(
                "not_blank", "SOLID_BLACK_OR_CENSORED_FRAME", path.name,
                "the frame is one solid colour or has no detail",
            ))
    return issues


def _scale(pixels: np.ndarray) -> float:
    """What 1.0 is in this file's numbers: 255 for 8-bit, 65535 for 16-bit integer."""
    if np.issubdtype(pixels.dtype, np.integer):
        return float(np.iinfo(pixels.dtype).max)
    return 1.0


def _colour_metadata(given: RuleInput) -> list[ValidationIssue]:
    issues = _need_outputs("colour_metadata", given)
    if issues:
        return issues
    missing = [name for name in COLOUR_FIELDS if not (given.colour or {}).get(name)]
    if missing:
        return [_issue(
            "colour_metadata", "COLOUR_METADATA_MISSING", "/",
            f"the run's record has no {', '.join(missing)}: no plate was converted in, "
            "or no output_colourspace converted the outputs back",
        )]
    return []


def _vram_headroom(given: RuleInput) -> list[ValidationIssue]:
    if given.vram_free_mb is None or given.vram_free_mb >= VRAM_HEADROOM_MB:
        return []
    # A warning: ComfyUI offloads where the GPU is short, so a run is slower, not failed.
    return [_issue(
        "vram_headroom", "LOW_VRAM", "/",
        f"{given.vram_free_mb} MB of VRAM free", severity="warning",
    )]


_RUN = {
    "dependencies": _dependencies,
    "output_resolution": _output_resolution,
    "output_float": _output_float,
    "not_blank": _not_blank,
    "colour_metadata": _colour_metadata,
    "vram_headroom": _vram_headroom,
}


def check(names: Sequence[str], given: RuleInput) -> list[ValidationIssue]:
    """The issues of the named rules, errors first, a rule asked twice run once."""
    issues: list[ValidationIssue] = []
    for name in dict.fromkeys(names):
        issues += sorted(_RUN[name](given), key=lambda issue: issue.target)
    return sorted(issues, key=lambda issue: issue.severity != "error")
