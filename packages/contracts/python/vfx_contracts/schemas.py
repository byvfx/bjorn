"""The JSON Schema files (draft 2020-12) and validation against them with ``jsonschema``.

The schema files are the source of truth for both the pydantic models here and the zod models
in ``src/``. Patterns are read from them, never retyped.
"""

from __future__ import annotations

import json
from functools import cache
from pathlib import Path
from typing import Any

from jsonschema import Draft202012Validator
from referencing import Registry, Resource

SCHEMA_FILES = (
    "event_envelope.v1.json",
    "app_state.v1.json",
    "rpc_protocol.v1.json",
    "agents_config.v1.json",
    "path_map.v1.json",
    "audit_entry.v1.json",
    "recipe.v1.json",
    "harness_control.v1.json",
    "shot_record.v1.json",
)


def _schema_dir() -> Path:
    packaged = Path(__file__).parent / "schemas"  # a built wheel (pyproject force-include)
    return packaged if packaged.is_dir() else Path(__file__).parents[2]  # the workspace


@cache
def load_schema(file: str) -> dict[str, Any]:
    """The schema document as written. Treat it as read-only."""
    if file not in SCHEMA_FILES:
        raise KeyError(f"unknown schema file {file!r}")
    return json.loads((_schema_dir() / file).read_text(encoding="utf-8"))


def definition_names(file: str) -> list[str]:
    return list(load_schema(file)["$defs"])


def pattern_of(file: str, *path: str) -> str:
    """The ``pattern`` at a path below ``$defs``, e.g. ``pattern_of(f, "ContentFlags", "items")``."""
    node: Any = load_schema(file)["$defs"]
    for key in path:
        node = node[key]
    return node["pattern"]


def _end_anchored(node: Any) -> Any:
    """A copy of a schema whose patterns end at the true end of the string.

    In Python's ``re`` a trailing ``$`` also matches before a final newline; in JavaScript and in
    pydantic's regex engine it does not. ``\\Z`` restores the same meaning here.
    """
    if isinstance(node, dict):
        out = {key: _end_anchored(value) for key, value in node.items()}
        pattern = out.get("pattern")
        if isinstance(pattern, str) and pattern.endswith("$") and not pattern.endswith("\\$"):
            out["pattern"] = pattern[:-1] + "\\Z"
        return out
    if isinstance(node, list):
        return [_end_anchored(item) for item in node]
    return node


@cache
def _registry() -> Registry:
    resources = []
    for file in SCHEMA_FILES:
        document = _end_anchored(load_schema(file))
        Draft202012Validator.check_schema(document)
        resources.append((document["$id"], Resource.from_contents(document)))
    return Registry().with_resources(resources)


@cache
def schema_validator(file: str, definition: str) -> Draft202012Validator:
    document = load_schema(file)
    if definition not in document["$defs"]:
        raise KeyError(f"{file}: no definition named {definition}")
    return Draft202012Validator(
        {"$ref": f"{document['$id']}#/$defs/{definition}"}, registry=_registry()
    )


def validate_with_schema(file: str, definition: str, data: Any) -> bool:
    return schema_validator(file, definition).is_valid(data)
