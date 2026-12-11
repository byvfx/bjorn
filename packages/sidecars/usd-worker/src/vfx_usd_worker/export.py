"""What an ``export`` writes, and how it reaches its place (section 6.9, ADR-030).

``/`` is the commit: the root layer with the staged edits merged in, its sublayers still
sublayers. A prim path is that subtree, flattened. Either is written to a temporary file and
moved to its place once the whole batch went through, so a reader never sees half a file and a
failed batch leaves none. The temporary file is in the nearest folder that is already there,
and a folder the export needs is only made when the file moves into it: a worker killed while
it writes leaves no version folder behind, which write-once publishing would count as taken.

An asset path that names a file is written relative to the new file where both are on one
drive, so a show tree can move and be read from another operating system. The root layer's own
relative paths are anchored to the root layer first: the new file is in another folder.
"""

from __future__ import annotations

import os
from collections.abc import Callable
from pathlib import Path, PurePath

from pxr import Sdf, Usd, UsdUtils
from vfx_sidecar_common import FileBatch

__all__ = ["EXTENSIONS", "Batch", "as_sent", "commit_layer", "relative_assets", "subtree_layer"]

EXTENSIONS = (".usd", ".usda", ".usdc")

_STAGE_METADATA = (
    "upAxis",
    "metersPerUnit",
    "startTimeCode",
    "endTimeCode",
    "timeCodesPerSecond",
    "framesPerSecond",
)


def as_sent(path: str) -> Path:
    """A request's path, absolute, in the case it was sent. The jail's canonical form is for
    comparing: on Windows it is lower case, which a new file or folder must not be named in."""
    return Path(os.path.abspath(path))


def _names_a_file(path: str) -> bool:
    return "://" not in path and PurePath(path).is_absolute()


def _respell_asset_paths(layer: Sdf.Layer, respell: Callable[[str], str]) -> None:
    """Every asset path of ``layer`` as ``respell`` gives it, a sublayer's time offset kept.
    USD holds the offsets in a list beside the sublayer paths and sets one back to none when
    the path at its place is written again (measured), which respelling every path does."""
    offsets = list(layer.subLayerOffsets)
    UsdUtils.ModifyAssetPaths(layer, respell)
    if len(layer.subLayerOffsets) != len(offsets):  # a respelling took a sublayer out: none does
        return
    for place, offset in enumerate(offsets):
        if layer.subLayerOffsets[place] != offset:
            layer.subLayerOffsets[place] = offset


def commit_layer(root: Sdf.Layer, edit: Sdf.Layer) -> Sdf.Layer:
    """The root layer with the edit layer's opinions over it, as one layer: what the stage
    showed, in the root layer's order with what the edits added after it."""
    merged = Sdf.Layer.CreateAnonymous("commit.usda")
    merged.TransferContent(root)
    # A path relative to the root layer's folder means another file from the new one's.
    _respell_asset_paths(
        merged, lambda path: Sdf.ComputeAssetPathRelativeToLayer(root, path) if path else path
    )
    # Stitching brings in every spec the root layer does not have and keeps the root layer's
    # value where both have one. The edit layer is the stronger of the two, so each field it
    # authored is then written over that. An edit authors plain values (a default, `active`,
    # a specifier, a type), never a list of arcs, so writing over is what composing would give.
    UsdUtils.StitchLayers(merged, edit)

    def stronger(path: Sdf.Path) -> None:
        if not (path.IsPrimPath() or path.IsPropertyPath()):
            return
        spec, target = edit.GetObjectAtPath(path), merged.GetObjectAtPath(path)
        for key in spec.ListInfoKeys():
            if key == "specifier":
                if spec.specifier == Sdf.SpecifierDef:  # an `over` does not undefine a prim
                    target.specifier = Sdf.SpecifierDef
            elif key != "timeSamples":
                target.SetInfo(key, spec.GetInfo(key))
        if path.IsPropertyPath() and (spec.HasInfo("timeSamples") or spec.HasInfo("default")):
            # On the stage a value of the edit layer, whichever kind, hides the root layer's
            # samples. In one layer samples win over a default: they must go.
            for time in merged.ListTimeSamplesForPath(path):
                merged.EraseTimeSample(path, time)
            for time in edit.ListTimeSamplesForPath(path):
                merged.SetTimeSample(path, time, edit.QueryTimeSample(path, time))

    edit.Traverse(Sdf.Path.absoluteRootPath, stronger)
    return merged


def _internal_targets(layer: Sdf.Layer, top: Sdf.Path) -> set[Sdf.Path]:
    """The root prims that the prims at and under ``top`` reach by an arc within the layer."""
    found: set[Sdf.Path] = set()

    def visit(path: Sdf.Path) -> None:
        spec = layer.GetPrimAtPath(path) if path.IsPrimPath() else None
        if spec is None:
            return
        for key in ("references", "payload"):
            if spec.HasInfo(key):
                for arc in spec.GetInfo(key).GetAddedOrExplicitItems():
                    if not arc.assetPath and not arc.primPath.isEmpty:
                        found.add(arc.primPath.GetPrefixes()[0])
        for key in ("inheritPaths", "specializes"):
            if spec.HasInfo(key):
                for target in spec.GetInfo(key).GetAddedOrExplicitItems():
                    found.add(target.GetPrefixes()[0])

    layer.Traverse(top, visit)
    return found


def subtree_layer(stage: Usd.Stage, path: Sdf.Path) -> Sdf.Layer:
    """The prim at ``path`` and what lies under it, composed, in a layer of their own. The
    prims above it are there as bare definitions, so the subtree keeps its path and the layer
    can be sublayered where it came from."""
    flat = stage.Flatten(False)  # no comment naming the source: the same stage, the same file
    layer = Sdf.Layer.CreateAnonymous("subtree.usda")
    for ancestor in path.GetParentPath().GetPrefixes():
        spec = Sdf.CreatePrimInLayer(layer, ancestor)
        spec.specifier = Sdf.SpecifierDef
        spec.typeName = flat.GetPrimAtPath(ancestor).typeName
    Sdf.CopySpec(flat, path, layer, path)
    # Flattening turns an instance into a reference to a prototype at the root of the layer
    # (`over "Flattened_Prototype_1"`): the subtree is not whole without the ones it reaches.
    top = path.GetPrefixes()[0]
    reached = _internal_targets(layer, path)
    while reached:
        target = reached.pop()
        if target == top or layer.GetPrimAtPath(target) or not flat.GetPrimAtPath(target):
            continue
        Sdf.CopySpec(flat, target, layer, target)
        reached |= _internal_targets(layer, target)
    for key in _STAGE_METADATA:
        if flat.pseudoRoot.HasInfo(key):
            layer.pseudoRoot.SetInfo(key, flat.pseudoRoot.GetInfo(key))
    layer.defaultPrim = path.GetPrefixes()[0].name
    return layer


def relative_assets(layer: Sdf.Layer, folder: Path) -> None:
    """Rewrite each asset path of ``layer`` that names a file as a path from ``folder``."""

    def relative(path: str) -> str:
        if not _names_a_file(path):
            return path  # a search path, a URI, an anonymous layer
        try:
            found = os.path.relpath(path, folder)
        except ValueError:  # another drive: there is no path from here to there
            return path
        found = found.replace(os.sep, "/")
        return found if found.startswith("../") else f"./{found}"

    _respell_asset_paths(layer, relative)


class Batch(FileBatch):
    """The files one ``scene.mutate`` writes (``vfx_sidecar_common.FileBatch``), written from
    layers."""

    def write(self, layer: Sdf.Layer, output: Path, index: int, sent: str | None = None) -> None:
        """Write ``layer`` to a temporary file on ``output``'s way. Raises ``OSError`` when it
        cannot be written. ``sent`` is the path as the request named it."""
        partial = self.partial(output, index, sent)
        if not layer.Export(str(partial)):
            raise OSError(f"could not write {partial.name}")
