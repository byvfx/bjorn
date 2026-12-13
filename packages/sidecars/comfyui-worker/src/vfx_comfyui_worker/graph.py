"""The workflow the worker holds, the list beside it, and what ``/object_info`` says of both
(spec section 6.12). Nothing here talks to ComfyUI: it is handed ``/object_info`` as read.

A workfile is ComfyUI's API format, ``{node_id: {"class_type", "inputs", "_meta"?}}``, where an
input is a value or a link ``[node_id, output_index]``. Beside ``<name>.json`` may sit
``<name>.bjorn.json``, the template's list of what an agent may change; without it the graph
takes no edits at all.
"""

from __future__ import annotations

import copy
import hashlib
import json
import math
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from vfx_sidecar_common import ErrorCode, RpcError

__all__ = [
    "MAX_SAFE_INTEGER",
    "Graph",
    "Template",
    "check_value",
    "cloud_nodes",
    "derive_seed",
    "input_spec",
    "is_link",
    "missing_dependencies",
    "without_nodes",
]

MAX_SAFE_INTEGER = 2**53 - 1
"""The bound every integer of the contracts has (OQ-005): a workfile with a larger one is
refused, so no seed of a session ever needs more than the wire carries."""
MODEL_SUFFIXES = (".safetensors", ".ckpt", ".pt", ".pth", ".bin", ".gguf", ".sft", ".onnx")
TEMPLATE_KEYS = {"editable", "seeds", "allow_graph_edits", "plates", "output_colourspace"}
PLATE_KEYS = {"layer", "workflow_colourspace", "plate_role"}

Graph = dict[str, dict[str, Any]]


def _refuse_constant(name: str) -> Any:
    raise ValueError(f"{name} is not JSON")


def _finite_float(text: str) -> float:
    value = float(text)
    if not math.isfinite(value):
        raise ValueError("a number too large for a float")
    return value


def read_json(path: Path) -> Any:
    """Only JSON: ``NaN``, ``Infinity`` and numbers past a float's range are refused."""
    return json.loads(
        path.read_text(encoding="utf-8"),
        parse_constant=_refuse_constant,
        parse_float=_finite_float,
    )


def is_link(value: Any) -> bool:
    return (
        isinstance(value, list)
        and len(value) == 2
        and isinstance(value[0], str)
        and type(value[1]) is int
    )


def parse_graph(document: Any, workfile: str) -> Graph:
    """The API-format graph a workfile holds, refused with ``-32001`` unless it is one."""
    refused = {"workfile": workfile}
    if isinstance(document, dict) and isinstance(document.get("nodes"), list):
        # The interface's own format (nodes and links): ComfyUI's /prompt does not take it.
        raise RpcError(ErrorCode.DCC_SCENE_ERROR, "UI_FORMAT_WORKFLOW", **refused)
    if not isinstance(document, dict) or not document:
        raise RpcError(ErrorCode.DCC_SCENE_ERROR, "NOT_API_FORMAT", **refused)
    for node_id, node in document.items():
        if not (
            node_id
            and isinstance(node, dict)
            and isinstance(node.get("class_type"), str)
            and node["class_type"]
            and isinstance(node.get("inputs"), dict)
            and ("_meta" not in node or isinstance(node["_meta"], dict))
        ):
            raise RpcError(ErrorCode.DCC_SCENE_ERROR, "NOT_API_FORMAT", node=node_id, **refused)
    for node_id, node in document.items():
        for name, value in node["inputs"].items():
            if is_link(value) and value[0] not in document:
                raise RpcError(
                    ErrorCode.DCC_SCENE_ERROR, "BROKEN_LINK", node=node_id, input=name, **refused
                )
            if _has_big_number(value):
                raise RpcError(
                    ErrorCode.DCC_SCENE_ERROR,
                    "INTEGER_OUT_OF_RANGE",
                    node=node_id,
                    input=name,
                    bound=MAX_SAFE_INTEGER,
                    **refused,
                )
    return document


def _has_big_number(value: Any) -> bool:
    """Whether ``value`` holds a number past the bound, anywhere inside it. A float counts:
    the wire bounds every number (``JsonValue``), and every float past 2^53 is integral."""
    if isinstance(value, int | float) and not isinstance(value, bool):
        return abs(value) > MAX_SAFE_INTEGER
    if isinstance(value, list):
        return any(_has_big_number(item) for item in value)
    if isinstance(value, dict):
        return any(_has_big_number(item) for item in value.values())
    return False


def split_input(name: str) -> tuple[str, str]:
    """``"3.seed"`` to ``("3", "seed")``; a dynamic input keeps its dots (``9.format.bit_depth``)."""
    node_id, _, input_name = name.partition(".")
    return node_id, input_name


@dataclass(frozen=True)
class Template:
    """``<name>.bjorn.json``: what an agent may change in the workflow beside it. ``None`` of
    it (no file) is a template that takes no edits."""

    editable: frozenset[str] = frozenset()
    seeds: tuple[str, ...] = ()
    allow_graph_edits: bool = False
    plates: dict[str, dict[str, str]] = field(default_factory=dict)
    output_colourspace: str | None = None
    """The colour space the workflow writes its outputs in: given, they are converted back
    into the plates' space (the colour boundary, ``colour.py``)."""
    present: bool = False
    """Whether the file was there: the snapshot says which list a run was made under."""

    @classmethod
    def beside(cls, workfile: Path, graph: Graph, sent: str) -> Template:
        path = workfile.with_name(workfile.stem + ".bjorn.json")
        if not path.is_file():
            return cls()
        refused = {"workfile": sent, "list": path.name}
        try:
            document = read_json(path)
        except (OSError, ValueError, RecursionError):
            raise RpcError(
                ErrorCode.DCC_SCENE_ERROR, "TEMPLATE_LIST_INVALID", reason="not JSON", **refused
            ) from None
        reason = _template_problem(document, graph)
        if reason is not None:
            raise RpcError(
                ErrorCode.DCC_SCENE_ERROR, "TEMPLATE_LIST_INVALID", reason=reason, **refused
            )
        return cls(
            editable=frozenset(document.get("editable", [])),
            seeds=tuple(document.get("seeds", [])),
            allow_graph_edits=document.get("allow_graph_edits", False),
            plates={node: dict(entry) for node, entry in document.get("plates", {}).items()},
            output_colourspace=document.get("output_colourspace"),
            present=True,
        )

    def to_json(self) -> dict[str, Any] | None:
        if not self.present:
            return None
        listed: dict[str, Any] = {
            "editable": sorted(self.editable),
            "seeds": list(self.seeds),
            "allow_graph_edits": self.allow_graph_edits,
            "plates": self.plates,
        }
        if self.output_colourspace is not None:
            listed["output_colourspace"] = self.output_colourspace
        return listed

    def may_set(self, node_id: str, input_name: str) -> bool:
        return f"{node_id}.{input_name}" in self.editable


def _template_problem(document: Any, graph: Graph) -> str | None:
    """Why a list cannot be used, or ``None``. Every input it names is in the graph."""
    if not isinstance(document, dict) or not set(document) <= TEMPLATE_KEYS:
        return f"an object with only {', '.join(sorted(TEMPLATE_KEYS))}"
    for key in ("editable", "seeds"):
        names = document.get(key, [])
        if not (isinstance(names, list) and all(isinstance(name, str) for name in names)):
            return f"{key} is not a list of node inputs"
        for name in names:
            node_id, input_name = split_input(name)
            if not input_name or node_id not in graph:
                return f"{key} names {name!r}, which is no input of a node of the workflow"
    if not isinstance(document.get("allow_graph_edits", False), bool):
        return "allow_graph_edits is not true or false"
    if "output_colourspace" in document and not (
        isinstance(document["output_colourspace"], str) and document["output_colourspace"]
    ):
        return "output_colourspace is not the name of a colour space"
    plates = document.get("plates", {})
    if not isinstance(plates, dict):
        return "plates is not an object of node ids"
    for node_id, entry in plates.items():
        if node_id not in graph:
            return f"plates names node {node_id!r}, which the workflow has not"
        if not (
            isinstance(entry, dict)
            and entry
            and set(entry) <= PLATE_KEYS
            and all(isinstance(value, str) and value for value in entry.values())
        ):
            return f"plates.{node_id} is not a non-empty object of {', '.join(sorted(PLATE_KEYS))}"
    return None


# --- what /object_info says of an input ---


def input_spec(info: dict[str, Any], name: str, inputs: dict[str, Any]) -> list[Any] | None:
    """The ``[type, options]`` of input ``name`` of a node of class ``info``, given the
    node's ``inputs`` (a dynamic input's spec depends on the option chosen above it:
    ``format.bit_depth`` is ``bit_depth`` of the ``format`` the node has, measured)."""
    return _spec_in(info.get("input") or {}, name, inputs, "")


def _spec_in(
    groups: dict[str, Any], name: str, inputs: dict[str, Any], prefix: str
) -> list[Any] | None:
    for group in ("required", "optional"):
        spec = (groups.get(group) or {}).get(name)
        if isinstance(spec, list) and spec:
            return spec
    base, dot, rest = name.partition(".")
    if not dot:
        return None
    for group in ("required", "optional"):
        spec = (groups.get(group) or {}).get(base)
        if not (isinstance(spec, list) and len(spec) > 1 and spec[0] == "COMFY_DYNAMICCOMBO_V3"):
            continue
        chosen = inputs.get(prefix + base)
        for option in spec[1].get("options") or []:
            if isinstance(option, dict) and option.get("key") == chosen:
                return _spec_in(option.get("inputs") or {}, rest, inputs, f"{prefix}{base}.")
    return None


def choices(spec: list[Any]) -> list[Any] | None:
    """The values a combo input takes, or ``None`` for an input that is not one."""
    kind, options = spec[0], spec[1] if len(spec) > 1 and isinstance(spec[1], dict) else {}
    if isinstance(kind, list):
        return kind
    if kind == "COMBO":
        return list(options.get("options") or [])
    if kind == "COMFY_DYNAMICCOMBO_V3":
        return [option.get("key") for option in options.get("options") or [] if isinstance(option, dict)]
    return None


def is_model_input(info: dict[str, Any], spec: list[Any], value: Any, name: str = "") -> bool:
    """A combo that names a model file: a value or a choice with a model file's suffix, or a
    loader's (``model/loaders``, all 17 of ComfyUI 0.44's) input named ``*_name``
    (``ckpt_name``, ``unet_name``), which holds a file even when no file is installed. A
    loader's other combos are settings (``UNETLoader``'s ``weight_dtype``, ``default``), and a
    file a plate is (``image_upload``) is no model."""
    options = spec[1] if len(spec) > 1 and isinstance(spec[1], dict) else {}
    if options.get("image_upload") or not isinstance(value, str):
        return False
    if value.lower().endswith(MODEL_SUFFIXES):
        return True
    if any(isinstance(choice, str) and choice.lower().endswith(MODEL_SUFFIXES) for choice in choices(spec) or []):
        return True
    category = str(info.get("category") or "")
    return "loaders" in category.split("/") and name.endswith("_name")


def check_value(info: dict[str, Any], spec: list[Any], value: Any, name: str = "") -> tuple[Any, str | None, str]:
    """``(value, detail, reason)``: the value as ComfyUI takes it, and a refusal's detail
    (``PARAM_TYPE_MISMATCH``, ``PARAM_OUT_OF_RANGE``, ``DEPENDENCY_MISSING``) or ``None``."""
    kind = spec[0]
    options = spec[1] if len(spec) > 1 and isinstance(spec[1], dict) else {}
    listed = choices(spec)
    if listed is not None:
        if value in listed and not isinstance(value, bool | list | dict):
            return value, None, ""
        if isinstance(value, bool | list | dict) or (
            not isinstance(value, str) and all(isinstance(choice, str) for choice in listed)
        ):
            # A number where a name belongs is the agent's to fix: not a missing model,
            # which halts the event's retries for a TD (6.5).
            return value, "PARAM_TYPE_MISMATCH", "one of its choices, a string"
        if is_model_input(info, spec, value, name):
            return value, "DEPENDENCY_MISSING", "not a model ComfyUI has"
        return value, "PARAM_OUT_OF_RANGE", f"not one of its {len(listed)} choices"
    if kind == "INT":
        if isinstance(value, float) and value.is_integer():
            value = int(value)  # an integral float is an integer (the contracts' rule)
        if type(value) is not int:
            return value, "PARAM_TYPE_MISMATCH", "an integer"
        return value, *_in_bounds(value, options)
    if kind == "FLOAT":
        if isinstance(value, bool) or not isinstance(value, int | float):
            return value, "PARAM_TYPE_MISMATCH", "a number"
        return value, *_in_bounds(value, options)
    if kind == "STRING":
        if not isinstance(value, str):
            return value, "PARAM_TYPE_MISMATCH", "a string"
        return value, None, ""
    if kind == "BOOLEAN":
        if not isinstance(value, bool):
            return value, "PARAM_TYPE_MISMATCH", "true or false"
        return value, None, ""
    # MODEL, IMAGE, LATENT, ...: an input another node's output feeds.
    return value, "PARAM_TYPE_MISMATCH", f"a link from a {kind} output (connect, not set_param)"


def _in_bounds(value: float, options: dict[str, Any]) -> tuple[str | None, str]:
    low, high = options.get("min"), options.get("max")
    if isinstance(low, int | float) and value < low:
        return "PARAM_OUT_OF_RANGE", f"at least {low}"
    if isinstance(high, int | float) and value > high:
        return "PARAM_OUT_OF_RANGE", f"at most {high}"
    return None, ""


# --- what the graph needs, and the nodes it must not have ---


def is_cloud_class(info: dict[str, Any]) -> bool:
    """A node that sends work to a paid outside service: ``api_node``, or a class in the
    ``partner`` or ``comfy cloud`` categories (some helpers there have no flag, measured)."""
    category = str(info.get("category") or "").lower()
    top = category.split("/", 1)[0]
    return info.get("api_node") is True or top in ("partner", "comfy cloud")


def cloud_nodes(graph: Graph, object_info: dict[str, Any]) -> list[dict[str, Any]]:
    """Each node of ``graph`` that is a cloud node: its id, class and the inputs it feeds."""
    found = []
    for node_id, node in graph.items():
        info = object_info.get(node["class_type"])
        if isinstance(info, dict) and is_cloud_class(info):
            fed = [
                f"{other_id}.{name}"
                for other_id, other in graph.items()
                for name, value in other["inputs"].items()
                if is_link(value) and value[0] == node_id
            ]
            found.append({"node_id": node_id, "class_type": node["class_type"], "fed": sorted(fed)})
    return found


def without_nodes(graph: Graph, gone: set[str]) -> Graph:
    """``graph`` with the nodes ``gone`` removed and every input they fed left unset."""
    kept = copy.deepcopy({node_id: node for node_id, node in graph.items() if node_id not in gone})
    for node in kept.values():
        for name in [name for name, value in node["inputs"].items() if is_link(value) and value[0] in gone]:
            del node["inputs"][name]
    return kept


def missing_dependencies(graph: Graph, object_info: dict[str, Any]) -> list[dict[str, Any]]:
    """Each node class ComfyUI has not, and each model a node names that it has not."""
    missing = []
    for node_id, node in graph.items():
        info = object_info.get(node["class_type"])
        if not isinstance(info, dict):
            missing.append({"node_id": node_id, "class_type": node["class_type"]})
            continue
        for name, value in node["inputs"].items():
            if is_link(value):
                continue
            spec = input_spec(info, name, node["inputs"])
            if spec is None:
                continue
            listed = choices(spec)
            if listed is not None and value not in listed and is_model_input(info, spec, value, name):
                missing.append({
                    "node_id": node_id,
                    "class_type": node["class_type"],
                    "input": name,
                    "model": value,
                })
    return missing


def models_of(graph: Graph, object_info: dict[str, Any]) -> list[dict[str, Any]]:
    """Each model a node of ``graph`` loads by name: ``{node_id, input, name}``."""
    found = []
    for node_id, node in sorted(graph.items()):
        info = object_info.get(node["class_type"])
        if not isinstance(info, dict):
            continue
        for name, value in sorted(node["inputs"].items()):
            spec = None if is_link(value) else input_spec(info, name, node["inputs"])
            if spec is not None and choices(spec) is not None and is_model_input(info, spec, value, name):
                found.append({"node_id": node_id, "input": name, "name": value})
    return found


def derive_seed(graph: Graph, seed_inputs: tuple[str, ...], plates: dict[str, str], name: str) -> int:
    """The seed of input ``name`` for a run of ``graph`` that no agent chose: the first 53
    bits of the sha256 of the graph with every listed seed left out, each plate's sha256, and
    the input's name. The same inputs give the same seed, whatever call they came by."""
    content = copy.deepcopy(graph)
    for listed in seed_inputs:
        node_id, input_name = split_input(listed)
        content.get(node_id, {}).get("inputs", {}).pop(input_name, None)
    digest = hashlib.sha256(
        json.dumps(
            {"graph": content, "plates": dict(sorted(plates.items())), "input": name},
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=False,
        ).encode("utf-8")
    ).digest()
    return int.from_bytes(digest[:8], "big") >> 11
