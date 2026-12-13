"""The colour boundary (spec 6.12, ADR-009 as ADR-041 narrows it): what ComfyUI cannot do
with a plate, the worker does before the run and after it.

ComfyUI 0.44 reads and writes a float EXR exactly, but it cannot read a multilayer one (a
Blender render has ``ViewLayer.Combined.R`` and no ``R``), and it has only fixed matrices
for colour. So for a plate whose entry in ``<name>.bjorn.json`` asks for it the worker takes
the named layer out into a plain float32 EXR, and converts it with PyOpenColorIO from the
plate's colour space to the one the workflow wants. With ``output_colourspace`` in the list
it converts what the workflow wrote back into the plate's space before anything is hashed.

The show's OCIO config is the authority, named by the worker's ``--ocio-config`` (``$OCIO``
when left out): a file, or a config built into OCIO (``ocio://studio-config-latest``). A
plate's colour space is never an agent's to say: the list names the plate's role
(``plate_role``, ``scene_linear`` when left out) and the show's config says what space that
role is. The TD writes the list, the show writes the config.
"""

from __future__ import annotations

import hashlib
import os
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import numpy as np
import OpenEXR
import PyOpenColorIO as ocio
from vfx_sidecar_common import ErrorCode, RpcError

from .graph import Template

__all__ = [
    "DEFAULT_PLATE_ROLE",
    "OCIO_ENV",
    "ColourPlan",
    "OcioConfig",
    "PlatePlan",
    "convert_output",
    "plan",
    "prepare_plate",
    "plate_layers",
]

OCIO_ENV = "OCIO"
DEFAULT_PLATE_ROLE = "scene_linear"
BUILTIN = "ocio://"
COLOUR = ("R", "G", "B")
WINDOW_KEYS = ("dataWindow", "displayWindow", "pixelAspectRatio", "screenWindowCenter", "screenWindowWidth")
"""What of a source's header a written EXR keeps: where its pixels are."""
DATA = ("X", "Y", "Z")


def _refuse(detail: str, **data: Any) -> RpcError:
    return RpcError(ErrorCode.DCC_SCENE_ERROR, detail, **data)


# --- the config ---


@dataclass(frozen=True)
class OcioConfig:
    uri: str
    sha256: str
    """Of the ``.ocio`` file, or of a built-in config's text. What a config's file points at
    (LUTs) is not in it: a rerun that finds the same hash has the same config file."""
    config: Any

    @classmethod
    def load(cls, uri: str) -> OcioConfig:
        try:
            if uri.startswith(BUILTIN):
                config = ocio.Config.CreateFromFile(uri)
                digest = hashlib.sha256(config.serialize().encode("utf-8")).hexdigest()
            else:
                path = Path(uri)
                digest = hashlib.sha256(path.read_bytes()).hexdigest()
                config = ocio.Config.CreateFromFile(str(path))
            config.validate()
        except (OSError, ocio.Exception) as error:
            raise _refuse(
                "OCIO_CONFIG_INVALID", ocio_config_uri=uri, reason=str(error).splitlines()[0][:300]
            ) from None
        return cls(uri, digest, config)

    def space(self, name: str, **data: Any) -> str:
        """``name`` as the config spells it (an alias is allowed), or refused."""
        found = self.config.getColorSpace(name)
        if found is None:
            raise _refuse("COLOURSPACE_NOT_IN_CONFIG", colourspace=name, **data)
        return str(found.getName())

    def role(self, role: str, **data: Any) -> str:
        if not self.config.hasRole(role):
            raise _refuse("ROLE_NOT_IN_CONFIG", role=role, **data)
        return self.space(self.config.getRoleColorSpace(role), role=role, **data)

    def processor(self, source: str, target: str) -> Any:
        return self.config.getProcessor(source, target).getDefaultCPUProcessor()


def config_uri(flag: str | None) -> str | None:
    """The worker's flag, else ``$OCIO``, else none."""
    if flag:
        return flag
    return os.environ.get(OCIO_ENV, "").strip() or None


# --- what a template asks for, resolved against the config at scene.open ---


@dataclass(frozen=True)
class PlatePlan:
    layer: str | None
    colourspace: str | None
    """The plate's own space (its role in the show's config), where it is converted."""
    workflow_colourspace: str | None

    @property
    def converts(self) -> bool:
        return self.workflow_colourspace is not None

    def digest(self, config_sha256: str | None) -> str:
        """What the copy in ComfyUI's input folder depends on beside the plate itself."""
        text = "\0".join([self.layer or "", self.colourspace or "", self.workflow_colourspace or "", config_sha256 or ""])
        return hashlib.sha256(text.encode("utf-8")).hexdigest()[:8]

    def to_json(self) -> dict[str, Any]:
        record: dict[str, Any] = {"layer": self.layer}
        if self.converts:
            record["colourspace"] = self.colourspace
            record["workflow_colourspace"] = self.workflow_colourspace
        return record


@dataclass(frozen=True)
class ColourPlan:
    config: OcioConfig | None
    """Loaded only where something is converted."""
    plates: dict[str, PlatePlan]
    output: tuple[str, str] | None
    """``(what the workflow writes, what it is converted to)``, where the list asks."""

    def boundary_digest(self, node_id: str) -> str | None:
        """What a plate copied in for ``node_id`` depends on beside the plate itself, or
        ``None`` for a node the boundary does not touch."""
        plate = self.plates.get(node_id)
        if plate is None:
            return None
        return plate.digest(self.config.sha256 if self.config else None)

    def output_digest(self) -> str:
        assert self.output is not None and self.config is not None
        text = "\0".join([*self.output, self.config.sha256])
        return hashlib.sha256(text.encode("utf-8")).hexdigest()[:8]

    def record(self, plates: Iterable[dict[str, Any]]) -> dict[str, Any] | None:
        """The run's ``colour`` in the snapshot, or ``None`` where nothing was converted.
        ``input_colorspace`` is the space of the plates this run converted in (``plates``,
        the run's own records) and ``output_colorspace`` the outputs' as they are kept and
        published: the shot's side of the boundary, both."""
        if self.config is None:
            return None
        inputs = {plate["colourspace"] for plate in plates if plate.get("colourspace")}
        return {
            "ocio_config_uri": self.config.uri,
            "ocio_config_hash": self.config.sha256,
            "input_colorspace": inputs.pop() if len(inputs) == 1 else None,
            "output_colorspace": self.output[1] if self.output else None,
            "workflow_output_colorspace": self.output[0] if self.output else None,
        }


def plan(template: Template, load: Callable[[], OcioConfig | None], **data: Any) -> ColourPlan:
    """The template's colour asks, every space and role checked against the show's config
    now, so a wrong name is refused at ``scene.open`` and not after a run."""
    plates = {node: entry for node, entry in template.plates.items()}
    needs_config = template.output_colourspace is not None or any(
        "workflow_colourspace" in entry for entry in plates.values()
    )
    config = load() if needs_config else None
    if needs_config and config is None:
        raise _refuse("OCIO_CONFIG_MISSING", flag="--ocio-config", env=OCIO_ENV, **data)
    resolved: dict[str, PlatePlan] = {}
    for node_id, entry in sorted(plates.items()):
        at = {"target": f"nodes/{node_id}", **data}
        if "workflow_colourspace" in entry:
            assert config is not None
            resolved[node_id] = PlatePlan(
                layer=entry.get("layer"),
                colourspace=config.role(entry.get("plate_role", DEFAULT_PLATE_ROLE), **at),
                workflow_colourspace=config.space(entry["workflow_colourspace"], **at),
            )
        else:
            if "plate_role" in entry:
                # A role with nothing to convert it to would say a space that nothing uses.
                raise _refuse("PLATE_ROLE_WITHOUT_CONVERSION", **at)
            resolved[node_id] = PlatePlan(entry.get("layer"), None, None)
    output = None
    if template.output_colourspace is not None:
        assert config is not None
        written = config.space(template.output_colourspace, **data)
        spaces = {plate.colourspace for plate in resolved.values() if plate.converts}
        if len(spaces) > 1:
            raise _refuse("OUTPUT_COLOURSPACE_AMBIGUOUS", plate_colourspaces=sorted(spaces), **data)
        target = spaces.pop() if spaces else config.role(DEFAULT_PLATE_ROLE, **data)
        output = (written, target)
    return ColourPlan(config, resolved, output)


# --- pixels ---


def plate_layers(path: Path) -> dict[str, list[str]]:
    """The layers of an EXR and their channels: ``{"ViewLayer.Combined": ["A", "B", "G",
    "R"]}``; a file's own plain channels are the layer ``""``."""
    with OpenEXR.File(str(path), header_only=True) as exr:
        names = [str(getattr(channel, "name", channel)) for channel in exr.header()["channels"]]
    layers: dict[str, list[str]] = {}
    for name in names:
        layer, _, channel = name.rpartition(".")
        layers.setdefault(layer, []).append(channel)
    return {layer: sorted(channels) for layer, channels in layers.items()}


def _choose(layers: dict[str, list[str]], layer: str | None, converts: bool, **data: Any) -> list[str]:
    """The channels to send as R, G, B (and A), from ``layer`` of the file."""
    key = layer or ""
    if key not in layers:
        listed = sorted(name for name in layers if name)
        raise _refuse("LAYER_REQUIRED" if not layer else "LAYER_NOT_FOUND", layer=layer, layers=listed[:50], **data)
    channels = layers[key]
    if set(COLOUR) <= set(channels):
        picked = list(COLOUR) + (["A"] if "A" in channels else [])
    elif converts:
        # Depth, normals and masks are data: a colour transform of them means nothing.
        raise _refuse("NOT_A_COLOUR_LAYER", layer=layer, channels=channels, **data)
    elif set(DATA) <= set(channels):
        picked = list(DATA)
    elif len(channels) == 1:
        picked = channels * 3
    else:
        raise _refuse("LAYER_NOT_AN_IMAGE", layer=layer, channels=channels, **data)
    prefix = f"{layer}." if layer else ""
    return [prefix + channel for channel in picked]


def check_plate(path: Path, plate: PlatePlan, **data: Any) -> None:
    """What ``prepare_plate`` would refuse, from the file's header alone (a dry run)."""
    if path.suffix.lower() != ".exr":
        raise _refuse("PLATE_NOT_EXR", path=path.name, **data)
    _choose(_layers_or_refuse(path, **data), plate.layer, plate.converts, **data)


def _layers_or_refuse(path: Path, **data: Any) -> dict[str, list[str]]:
    try:
        return plate_layers(path)
    except (OSError, RuntimeError, ValueError) as error:
        raise _refuse("PLATE_UNREADABLE", path=path.name, reason=type(error).__name__, **data) from None


def prepare_plate(
    source: Path, destination: Path, plate: PlatePlan, config: OcioConfig | None, **data: Any
) -> None:
    """``source``'s layer as a plain float32 EXR at ``destination``, converted to the
    workflow's space where the plan says. Alpha is carried as it is, never converted."""
    if source.suffix.lower() != ".exr":
        raise _refuse("PLATE_NOT_EXR", path=source.name, **data)
    picked = _choose(_layers_or_refuse(source, **data), plate.layer, plate.converts, **data)
    try:
        channels, header = _read(source)
    except (OSError, RuntimeError, ValueError) as error:
        raise _refuse("PLATE_UNREADABLE", path=source.name, reason=type(error).__name__, **data) from None
    planes = [channels[name].astype(np.float32) for name in picked]
    rgb = np.ascontiguousarray(np.stack(planes[:3], axis=-1))
    if plate.converts:
        assert config is not None and plate.colourspace and plate.workflow_colourspace
        config.processor(plate.colourspace, plate.workflow_colourspace).applyRGB(rgb)
    out = {"R": rgb[:, :, 0], "G": rgb[:, :, 1], "B": rgb[:, :, 2]}
    if len(planes) == 4:
        out["A"] = planes[3]
    _write(destination, out, header)


def convert_output(
    path: Path, destination: Path, source: str, target: str, config: OcioConfig, **data: Any
) -> None:
    """An output EXR converted from the workflow's space to ``target`` into
    ``destination``, its channels kept in the type the workflow wrote them in
    (``output_float`` judges that). ``path`` is left as it is."""
    if path.suffix.lower() != ".exr":
        raise _refuse("OUTPUT_NOT_EXR", file=path.name, **data)
    try:
        channels, header = _read(path)
    except (OSError, RuntimeError, ValueError) as error:
        raise _refuse("OUTPUT_UNREADABLE", file=path.name, reason=type(error).__name__, **data) from None
    if not set(COLOUR) <= set(channels):
        raise _refuse("NOT_A_COLOUR_LAYER", file=path.name, channels=sorted(channels), **data)
    kinds = {name: channels[name].dtype for name in COLOUR}
    rgb = np.ascontiguousarray(np.stack([channels[n].astype(np.float32) for n in COLOUR], axis=-1))
    config.processor(source, target).applyRGB(rgb)
    for index, name in enumerate(COLOUR):
        channels[name] = rgb[:, :, index].astype(kinds[name])
    _write(destination, channels, header)


# The binding's File holds its file open for as long as the object lives, whatever its
# context manager does (measured on Windows, where the file then cannot be replaced): each
# is made and dropped inside a function of its own.


def _read(path: Path) -> tuple[dict[str, np.ndarray], dict[str, Any]]:
    """Every channel, copied out of the file, and the header's windows."""
    exr = OpenEXR.File(str(path), separate_channels=True)
    channels = {name: np.array(channel.pixels, copy=True) for name, channel in exr.channels().items()}
    header = exr.header()
    kept = {key: header[key] for key in WINDOW_KEYS if key in header}
    return channels, kept


def _write_file(path: Path, header: dict[str, Any], channels: dict[str, np.ndarray]) -> None:
    out = OpenEXR.File(header, {name: np.ascontiguousarray(p) for name, p in channels.items()})
    out.write(str(path))


def _write(path: Path, channels: dict[str, np.ndarray], header: dict[str, Any]) -> None:
    """Under a temporary name, then moved over: a reader never sees half a file."""
    out_header = {"compression": OpenEXR.ZIP_COMPRESSION, "type": OpenEXR.scanlineimage, **header}
    partial = path.with_name(path.name + ".tmp.exr")
    path.parent.mkdir(parents=True, exist_ok=True)
    _write_file(partial, out_header, channels)
    os.replace(partial, path)
