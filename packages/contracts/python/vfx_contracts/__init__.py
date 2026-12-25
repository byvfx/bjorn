"""vfx_contracts: the pydantic models and JSON Schema validators for the v1 contracts."""

from __future__ import annotations

from functools import cache
from typing import Any

from pydantic import TypeAdapter, ValidationError

from . import (
    _base,
    agents_config,
    app_state,
    audit_entry,
    event_envelope,
    harness_control,
    path_map,
    recipe,
    rpc_protocol,
    shot_record,
)
from .schemas import (
    SCHEMA_FILES,
    definition_names,
    load_schema,
    schema_validator,
    validate_with_schema,
)

__all__ = [
    "MODEL_REGISTRY",
    "SCHEMA_FILES",
    "agents_config",
    "app_state",
    "audit_entry",
    "definition_names",
    "event_envelope",
    "harness_control",
    "load_schema",
    "model_adapter",
    "path_map",
    "recipe",
    "rpc_protocol",
    "schema_validator",
    "shot_record",
    "validate_with_model",
    "validate_with_schema",
]

_SHARED = ("NonEmptyString", "Timestamp", "FrameRange", "JsonValue", "JsonObject")


def _models(module: Any, names: list[str]) -> dict[str, Any]:
    return {name: getattr(_base if name in _SHARED else module, name) for name in names}


MODEL_REGISTRY: dict[str, dict[str, Any]] = {
    "event_envelope.v1.json": _models(event_envelope, definition_names("event_envelope.v1.json")),
    "app_state.v1.json": _models(app_state, definition_names("app_state.v1.json")),
    "rpc_protocol.v1.json": _models(rpc_protocol, definition_names("rpc_protocol.v1.json")),
    "agents_config.v1.json": _models(agents_config, definition_names("agents_config.v1.json")),
    "path_map.v1.json": _models(path_map, definition_names("path_map.v1.json")),
    "audit_entry.v1.json": _models(audit_entry, definition_names("audit_entry.v1.json")),
    "recipe.v1.json": _models(recipe, definition_names("recipe.v1.json")),
    "harness_control.v1.json": _models(
        harness_control, definition_names("harness_control.v1.json")
    ),
    "shot_record.v1.json": _models(shot_record, definition_names("shot_record.v1.json")),
}
"""The pydantic type for every definition in every schema file, under the definition's own name.

Built from the schema files' own names, so a definition with no model fails at import. The one
exception is ``ErrorCode``: the wire type is ``ErrorCodeValue``, and ``ErrorCode`` the enum."""

MODEL_REGISTRY["rpc_protocol.v1.json"]["ErrorCode"] = rpc_protocol.ErrorCodeValue


@cache
def model_adapter(file: str, definition: str) -> TypeAdapter[Any]:
    return TypeAdapter(MODEL_REGISTRY[file][definition])


def validate_with_model(file: str, definition: str, data: Any) -> bool:
    try:
        # strict here too: a bare union or scalar has no model config to take it from
        model_adapter(file, definition).validate_python(data, strict=True)
    except ValidationError:
        return False
    return True
