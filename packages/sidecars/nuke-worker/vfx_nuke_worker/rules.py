"""The three rules ``scene.validate`` runs in Nuke (spec 6.13, ADR-044). Each looks at the
Read nodes at the script's top, by name, and renders nothing."""

from __future__ import annotations

import os
from collections.abc import Callable, Sequence
from typing import Any

from vfx_contracts.rpc_protocol import ValidationIssue
from vfx_sidecar_common import ErrorCode, RpcError

from . import frames, script

__all__ = ["RULES", "check", "reads"]

MAX_FRAMES = 1_000_000
"""The longest range ``read_files`` looks for, a frame at a time."""
MAX_NAMED = 20


def _issue(rule: str, code: str, target: str, detail: str) -> ValidationIssue:
    return ValidationIssue(rule=rule, severity="error", target=target, code=code, detail=detail)


def reads() -> list[str]:
    """The Read nodes at the script's top, by name."""
    return [name for name, kind in script.nodes() if kind == "Read" and script.NAME.fullmatch(name)]


def _in_use(name: str) -> bool:
    return script.get(name, "disable") != "true"


def _file(name: str) -> str:
    """The Read's file as Nuke would open it, frame token kept."""
    try:
        return script.filename(name)
    except RuntimeError:  # an expression in it that fails
        return script.get(name, "file")


def _span(name: str) -> tuple[int, int] | None:
    """The frames a Read reads, ``None`` where neither its own range nor the script's can
    be read (an expression that gives no number)."""
    try:
        return script.whole(name, "first"), script.whole(name, "last")
    except ValueError:
        pass
    try:
        return script.frame_range()
    except ValueError:
        return None


def _missing(pattern: str, first: int, last: int) -> tuple[int, str | None]:
    """How many of the frames have no file, and the first of those."""
    if not frames.has_token(pattern):
        return (0, None) if os.path.isfile(pattern) else (1, pattern)
    folder = os.path.dirname(pattern)
    try:
        there = {os.path.normcase(entry) for entry in os.listdir(folder)}
    except OSError:
        there = set()
    count, earliest = 0, None
    for frame in range(first, last + 1):
        file = frames.expand(pattern, frame)
        if os.path.normcase(os.path.basename(file)) not in there:
            count += 1
            earliest = earliest or file
    return count, earliest


def _read_files(expected: dict[str, Any]) -> list[ValidationIssue]:
    issues = []
    for name in reads():
        if not _in_use(name):
            continue
        pattern = _file(name)
        if not pattern:
            issues.append(_issue("read_files", "MISSING_FILE", name, "the Read names no file"))
            continue
        span = _span(name)
        if span is None:
            # Not passed unlooked at: which files it reads is not known.
            detail = "the Read's frame range cannot be read"
            issues.append(_issue("read_files", "MISSING_FILE", name, detail))
            continue
        first, last = span
        if last - first >= MAX_FRAMES:
            detail = f"a range of {last - first + 1} frames is more than this rule looks for"
            issues.append(_issue("read_files", "MISSING_FILE", name, detail))
            continue
        count, earliest = _missing(pattern, first, last)
        if count:
            total = max(last - first + 1, 1) if frames.has_token(pattern) else 1
            issues.append(
                _issue(
                    "read_files",
                    "MISSING_FILE",
                    name,
                    f"{count} of {total} file(s) not there, the first {earliest}",
                )
            )
    return issues


def _layers() -> set[str]:
    """Every layer, and every channel, a Read in use gives, and each channel under its Read's
    name too (``roto.rgba.red``), for one that has to come from that Read. A Read whose first
    file is not there is left out: Nuke answers ``rgba`` for it, which the file may not have."""
    found: set[str] = set()
    for name in reads():
        if not _in_use(name):
            continue
        pattern, span = _file(name), _span(name)
        if not pattern or span is None or not os.path.isfile(frames.expand(pattern, span[0])):
            continue
        for channel in script.channels(name):
            found.add(channel)
            found.add(f"{name}.{channel}")
            found.add(channel.rpartition(".")[0] or channel)
    return found


def _expected_aovs(expected: dict[str, Any]) -> list[ValidationIssue]:
    wanted = expected.get("expected_aovs")
    if not isinstance(wanted, list) or not all(isinstance(name, str) and name for name in wanted):
        # A rule that cannot run is refused, as an unknown one is: it must not pass unrun.
        raise RpcError(
            ErrorCode.DCC_SCENE_ERROR,
            "EXPECTED_MISSING",
            rule="expected_aovs",
            expected="expected_aovs: [layer, ...]",
        )
    found = _layers()
    layers = sorted(name for name in found if "." not in name)
    carried = ", ".join(layers[:MAX_NAMED]) or "none"
    if len(layers) > MAX_NAMED:
        carried += f" and {len(layers) - MAX_NAMED} more"
    return [
        _issue(
            "expected_aovs",
            "MISSING_AOV",
            "/",
            f"no Read carries the layer {name}; the layers read are: {carried}",
        )
        for name in dict.fromkeys(wanted)
        if name not in found
    ]


def _frame_range(expected: dict[str, Any]) -> list[ValidationIssue]:
    wanted = expected.get("frame_range")
    if not (
        isinstance(wanted, list)
        and len(wanted) == 2
        and all(type(frame) in (int, float) and frame == int(frame) for frame in wanted)
    ):
        raise RpcError(
            ErrorCode.DCC_SCENE_ERROR,
            "EXPECTED_MISSING",
            rule="frame_range",
            expected="frame_range: [start, end]",
        )
    start, end = int(wanted[0]), int(wanted[1])
    try:
        first, last = script.frame_range()
    except ValueError:
        detail = f"the script's range cannot be read, expected {start} to {end}"
        return [_issue("frame_range", "FRAME_RANGE_MISMATCH", "/", detail)]
    if (first, last) == (start, end):
        return []
    return [
        _issue(
            "frame_range",
            "FRAME_RANGE_MISMATCH",
            "/",
            f"the script's range is {first} to {last}, expected {start} to {end}",
        )
    ]


RULES: dict[str, Callable[[dict[str, Any]], list[ValidationIssue]]] = {
    "read_files": _read_files,
    "expected_aovs": _expected_aovs,
    "frame_range": _frame_range,
}


def check(names: Sequence[str], expected: dict[str, Any]) -> list[ValidationIssue]:
    """The issues of the named rules, each rule's sorted by target, a rule asked twice run
    once."""
    issues: list[ValidationIssue] = []
    for name in dict.fromkeys(names):
        issues += sorted(RULES[name](expected), key=lambda issue: issue.target)
    return issues
