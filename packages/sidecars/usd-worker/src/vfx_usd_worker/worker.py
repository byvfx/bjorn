"""The OpenUSD sidecar (section 6.9, ADR-030): ``pxr`` from the ``usd-core`` wheel, no GPU.

``scene.open`` opens the root layer a workfile names. Every edit goes to an anonymous layer
that is stronger than the root layer (the stage's session layer); a sublayer added by
``add_sublayer`` is added to the root layer in memory. The root layer's file is never written:
a commit is an ``export`` of ``/`` to a new file.

A checkpoint is the edit layer's text and the root layer's sublayer list (kind
``usd_anon_layer``). The stack is written to ``usd-checkpoints.json`` in ``--scratch-dir`` when
a call commits, so a respawned worker restores the one the supervisor names (section 5.5).

Every ``pxr`` call here runs on the server's loop and blocks it while it runs. Until the worker
runs them beside the loop (ADR-032), nothing is awaited between a batch's first op and its
last, so a read never sees half a batch.
"""

from __future__ import annotations

import json
import math
import os
from collections.abc import Callable
from dataclasses import dataclass
from difflib import SequenceMatcher
from importlib import metadata
from pathlib import Path
from typing import Any

from pxr import Sdf, Tf, Usd
from vfx_contracts.rpc_protocol import (
    AddSublayerOp,
    CreateNodeOp,
    DeleteNodeOp,
    ExportOp,
    ReplaceSublayerOp,
    SceneCheckpointParams,
    SceneCheckpointResult,
    SceneInspectParams,
    SceneInspectResult,
    SceneMutateParams,
    SceneMutateResult,
    SceneOpenParams,
    SceneOpenResult,
    SceneValidateParams,
    SceneValidateResult,
    SetParamOp,
)
from vfx_sidecar_common import (
    CallContext,
    CheckpointStack,
    DccThread,
    ErrorCode,
    RpcError,
    SidecarConfig,
    SidecarWorker,
    utc_now,
)

from . import rules
from .export import EXTENSIONS, Batch, as_sent, commit_layer, relative_assets, subtree_layer
from .values import BadValue, infer_type, to_json, to_usd

CHECKPOINT_FILE = "usd-checkpoints.json"
"""In ``--scratch-dir``: the checkpoints of one workfile, with their idempotency keys."""
DEFAULT_INSPECT_LIMIT = 100
MAX_DIRTY_PRIMS = 100
"""``dcc_context.dirty_prims`` goes into the session's state, which must stay small."""
MAX_SUMMARY_OPS = 20
"""``diff_summary`` names this many ops of a batch, then counts the rest."""
MAX_SUMMARY_LAYERS = 20
"""And it lists the sublayers before and after a batch that changed them whole up to this many;
of a longer list, this many of the places that changed."""
ITEM_FIELDS = ("type", "active", "attributes")
MAX_ISSUES = 100
"""A failed validation lists this many issues and counts the rest: the agent reads them."""


Offset = tuple[float, float]
"""A sublayer's time offset and scale, as the root layer holds them beside its path."""


@dataclass(frozen=True)
class Snapshot:
    """What an edit changes: the edit layer, and the root layer's sublayers with the time
    offset each has. USD keeps the offsets in a list beside the paths and sets one back to
    none when the path at its place is replaced, so the paths alone do not restore a stage
    (measured: ``subLayerPaths[i] = other``, then the old list assigned again, leaves the
    offset at ``i`` gone). ``offsets`` is ``None`` for a checkpoint written before they were
    kept: restoring it leaves the offsets as they are."""

    edit_layer: str
    sublayers: tuple[str, ...]
    offsets: tuple[Offset, ...] | None = None

    @classmethod
    def of(cls, edit: Sdf.Layer, root: Sdf.Layer) -> Snapshot:
        return cls(edit.ExportToString(), tuple(root.subLayerPaths), _offsets(root))

    def to_json(self) -> dict[str, Any]:
        data: dict[str, Any] = {"edit_layer": self.edit_layer, "sublayers": list(self.sublayers)}
        if self.offsets is not None:
            data["sublayer_offsets"] = [list(offset) for offset in self.offsets]
        return data

    def put_sublayers(self, root: Sdf.Layer) -> None:
        """The root layer's sublayers and their offsets as this snapshot has them."""
        if tuple(root.subLayerPaths) != self.sublayers:
            root.subLayerPaths[:] = list(self.sublayers)
        if self.offsets is not None and _offsets(root) != self.offsets:
            for place, (offset, scale) in enumerate(self.offsets):
                root.subLayerOffsets[place] = Sdf.LayerOffset(offset, scale)

    @classmethod
    def from_json(cls, data: Any) -> Snapshot:
        """A snapshot read back from the checkpoint file, refused unless a rollback could
        restore it."""
        if not (
            isinstance(data, dict)
            and {"edit_layer", "sublayers"} <= set(data) <= {"edit_layer", "sublayers", "sublayer_offsets"}
            and isinstance(data["edit_layer"], str)
            and isinstance(data["sublayers"], list)
            and all(isinstance(layer, str) and layer for layer in data["sublayers"])
        ):
            raise TypeError("a checkpoint snapshot is not an edit layer and its sublayers")
        offsets = data.get("sublayer_offsets")
        if offsets is not None and not (
            isinstance(offsets, list)
            and len(offsets) == len(data["sublayers"])
            and all(
                isinstance(pair, list)
                and len(pair) == 2
                and all(_finite(n) for n in pair)
                for pair in offsets
            )
        ):
            raise TypeError("a checkpoint snapshot's sublayer offsets are not one pair of numbers a sublayer")
        try:
            parsed = Sdf.Layer.CreateAnonymous("check.usda").ImportFromString(data["edit_layer"])
        except Tf.ErrorException:
            parsed = False
        if not parsed:
            raise ValueError("a checkpoint's edit layer is not a USD layer")
        return cls(
            data["edit_layer"],
            tuple(data["sublayers"]),
            None if offsets is None else tuple((float(offset), float(scale)) for offset, scale in offsets),
        )


@dataclass
class _Scene:
    """The open stage and the two layers an edit touches."""

    workfile: str
    """As the request named it: what answers carry."""
    path: Path
    """As the jail resolved it: what other paths are compared with."""
    root: Sdf.Layer
    edit: Sdf.Layer
    stage: Usd.Stage
    read_only: bool
    opened: Snapshot

    def snapshot(self) -> Snapshot:
        return Snapshot.of(self.edit, self.root)

    def restore(self, snapshot: Snapshot) -> None:
        snapshot.put_sublayers(self.root)
        if self.edit.ExportToString() != snapshot.edit_layer:
            if not self.edit.ImportFromString(snapshot.edit_layer):
                raise ValueError("the edit layer's text is not a USD layer")


def _valid_path(text: str) -> bool:
    answer = Sdf.Path.IsValidPathString(text)  # True, or (False, why)
    return answer[0] if isinstance(answer, tuple) else bool(answer)


def _reason(error: Exception) -> str:
    """One line of a ``pxr`` error: its text is several lines of source locations."""
    lines = [line.strip() for line in str(error).splitlines() if line.strip()]
    return lines[-1] if lines else type(error).__name__


def _finite(number: Any) -> bool:
    """A number a float holds. A JSON integer can be one no float does (``10**400``), and
    asking whether that is finite raises instead of answering."""
    if isinstance(number, bool) or not isinstance(number, int | float):
        return False
    try:
        return math.isfinite(number)
    except OverflowError:
        return False


def _offsets(root: Sdf.Layer) -> tuple[Offset, ...]:
    return tuple((offset.offset, offset.scale) for offset in root.subLayerOffsets)


def _sublayer_place(scene: _Scene, resolved: Path) -> int | None:
    """Where the file ``resolved`` (as the jail resolves a path) is among the root layer's
    sublayers, however the root layer spells it: relative to itself, or in another case."""
    for place, present in enumerate(scene.root.subLayerPaths):
        anchored = Sdf.ComputeAssetPathRelativeToLayer(scene.root, present)
        if os.path.normcase(os.path.realpath(anchored)) == str(resolved):
            return place
    return None


def _stack_change(before: list[str], after: list[str]) -> str:
    """What a batch did to the sublayers, both lists as the stage spells them. The answer stays
    in the agent's history, while its prompt has only the sublayers there are now: without the
    ones before, an agent takes its own change for a layer that was never there. Of a long list
    only the places that changed are given, or a change past the cut would show as none."""
    if max(len(before), len(after)) <= MAX_SUMMARY_LAYERS:
        return f"; sublayers before: {json.dumps(before, ensure_ascii=False)}, after: {json.dumps(after, ensure_ascii=False)}"

    if len(before) == len(after):  # nothing added: a place changed when it has another layer now
        gone = come = [i for i, layer in enumerate(before) if layer != after[i]]
    else:  # a layer added at the top moves every place: only what is not the old list moved along
        ops = SequenceMatcher(None, before, after, autojunk=False).get_opcodes()
        gone = [i for op, start, end, _, _ in ops if op != "equal" for i in range(start, end)]
        come = [i for op, _, _, start, end in ops if op != "equal" for i in range(start, end)]

    def shown(layers: list[str], places: list[int]) -> str:
        more = f" and {len(places) - MAX_SUMMARY_LAYERS} more" if len(places) > MAX_SUMMARY_LAYERS else ""
        return json.dumps({i: layers[i] for i in places[:MAX_SUMMARY_LAYERS]}, ensure_ascii=False) + more

    return (
        f"; sublayers changed, by place from 0: before ({len(before)}): {shown(before, gone)}"
        f", after ({len(after)}): {shown(after, come)}"
    )


def _version_and_name(path: str) -> str:
    """A layer's file with the folder it is in: two versions of a layer share the name."""
    return "/".join(Path(path).parts[-2:])


class UsdWorker(SidecarWorker):
    def __init__(self, config: SidecarConfig, *, clock: Callable[[], str] = utc_now) -> None:
        super().__init__(config)
        try:
            self.version = metadata.version("vfx-usd-worker")
        except metadata.PackageNotFoundError:
            pass
        self.dcc = DccThread()
        """Every ``pxr`` call of this worker runs on its thread, one request at a time, so
        the server answers ``worker.ping`` and ``worker.cancel`` beside it (6.9)."""
        self._scene: _Scene | None = None
        self._checkpoints = CheckpointStack(
            Path(config.scratch_dir) / CHECKPOINT_FILE,
            prefix=f"chk_{config.dcc}_{config.shot}",
            decode=Snapshot.from_json,
            encode=Snapshot.to_json,
            clock=clock,
        )
        self._written: set[Path] = set()
        """The paths exports have written, as the jail resolved them. Write-once publishing
        (6.6) counts a path this sidecar wrote as taken, whatever the disk shows since: a
        rollback, a reload or a deleted folder does not make it writable again."""

    async def startup(self) -> None:
        self.dcc.start()
        if self.config.workfile:
            try:
                await self.dcc.call(
                    None, self._open, self.config.workfile, read_only=False, reset_checkpoints=False
                )
            except RpcError as error:
                self.dcc.stop()
                raise RuntimeError(f"--workfile cannot be opened: {error}") from None

    def closed(self) -> None:
        self.dcc.stop()

    # The five methods: each runs whole on the DCC thread. A call cancelled before its
    # turn never runs; one cancelled while it runs is answered and the process ends (6.9).

    async def scene_open(self, params: SceneOpenParams, ctx: CallContext) -> SceneOpenResult:
        return await self.dcc.call(ctx, self._scene_open, params, ctx)

    async def scene_inspect(
        self, params: SceneInspectParams, ctx: CallContext
    ) -> SceneInspectResult:
        return await self.dcc.call(ctx, self._scene_inspect, params, ctx)

    async def scene_mutate(self, params: SceneMutateParams, ctx: CallContext) -> SceneMutateResult:
        return await self.dcc.call(ctx, self._scene_mutate, params, ctx)

    async def scene_validate(
        self, params: SceneValidateParams, ctx: CallContext
    ) -> SceneValidateResult:
        return await self.dcc.call(ctx, self._scene_validate, params, ctx)

    async def scene_checkpoint(
        self, params: SceneCheckpointParams, ctx: CallContext
    ) -> SceneCheckpointResult:
        return await self.dcc.call(ctx, self._scene_checkpoint, params, ctx)

    def committed(self) -> None:
        self._checkpoints.save()

    # --- scene.open ---

    def _open(self, workfile: str, *, read_only: bool, reset_checkpoints: bool) -> None:
        """Open or reload ``workfile``. A refusal leaves the scene that was open as it was."""
        path = self.jail.check_read(workfile)
        identifier = as_sent(workfile).as_posix()
        if not os.path.isfile(identifier):
            raise RpcError(ErrorCode.DCC_SCENE_ERROR, "WORKFILE_NOT_FOUND", workfile=workfile)
        edit = Sdf.Layer.CreateAnonymous("edit.usda")
        try:
            root = Sdf.Layer.Find(identifier)
            if root is None:
                root = Sdf.Layer.FindOrOpen(identifier)
            else:
                # Loaded already, and perhaps changed in memory by this worker: read the file
                # again. It is read into a layer of its own first, so a file that has gone bad
                # is refused before the layer the open stage stands on is touched.
                if not Sdf.Layer.CreateAnonymous(Path(identifier).suffix).Import(identifier):
                    root = None
                else:
                    root.Reload(True)
            stage = Usd.Stage.Open(root, edit) if root is not None else None
            if stage is not None:
                # USD holds one layer per file for as long as anything uses it, so a layer
                # this stage refers to may be the one an earlier stage read. Each is read
                # again if its file has changed since (the edit layer is not: it has no file).
                stage.Reload()
        except Tf.ErrorException as error:
            raise RpcError(
                ErrorCode.DCC_SCENE_ERROR,
                "WORKFILE_UNREADABLE",
                workfile=workfile,
                reason=_reason(error),
            ) from None
        if root is None or stage is None:
            raise RpcError(ErrorCode.DCC_SCENE_ERROR, "WORKFILE_UNREADABLE", workfile=workfile)
        root.SetPermissionToSave(False)  # nothing here saves it; now nothing can
        left = self._scene
        if left is not None and left.root != root:
            # The stage being left staged its sublayers on its root layer, in memory, and
            # USD holds one layer per file: a stage that refers to that file would get
            # them. The layer goes back to the list its file has.
            left.opened.put_sublayers(left.root)
        stage.SetEditTarget(Usd.EditTarget(edit))
        # By the file, not by how the request spelt it: the same file under another
        # spelling keeps its checkpoints.
        self._checkpoints.opened(str(path), reset=reset_checkpoints)
        self._scene = _Scene(
            workfile=workfile,
            path=path,
            root=root,
            edit=edit,
            stage=stage,
            read_only=read_only,
            opened=Snapshot.of(edit, root),
        )

    def _scene_open(self, params: SceneOpenParams, ctx: CallContext) -> SceneOpenResult:
        self._open(
            params.workfile,
            read_only=bool(params.read_only),
            reset_checkpoints=bool(params.reset_checkpoints),
        )
        return SceneOpenResult(
            workfile=params.workfile,
            loaded=True,
            dcc=self.config.dcc,
            active_checkpoint_ref=self._checkpoints.active_ref,
        )

    def _require_scene(self) -> _Scene:
        if self._scene is None:
            raise RpcError(ErrorCode.DCC_SCENE_ERROR, "NO_SCENE_OPEN")
        return self._scene

    def _prim(self, scene: _Scene, target: str, *, root_too: bool = False, **data: Any) -> Usd.Prim:
        """The prim a target names. ``/`` is the stage, which only some calls take."""
        if not _valid_path(target):
            raise RpcError(ErrorCode.DCC_SCENE_ERROR, "INVALID_PATH", target=target, **data)
        path = Sdf.Path(target)
        if path == Sdf.Path.absoluteRootPath:
            if root_too:
                return scene.stage.GetPseudoRoot()
            raise RpcError(ErrorCode.DCC_SCENE_ERROR, "INVALID_PATH", target=target, **data)
        if not (path.IsAbsolutePath() and path.IsPrimPath()):
            raise RpcError(ErrorCode.DCC_SCENE_ERROR, "INVALID_PATH", target=target, **data)
        prim = scene.stage.GetPrimAtPath(path)
        if not (prim and prim.IsDefined()):
            raise RpcError(ErrorCode.DCC_SCENE_ERROR, "NODE_NOT_FOUND", target=target, **data)
        return prim

    # --- scene.inspect ---

    def _scene_inspect(
        self, params: SceneInspectParams, ctx: CallContext
    ) -> SceneInspectResult:
        scene = self._require_scene()
        dirty = scene.snapshot() != scene.opened
        if params.target == "/" and params.fields == ["dcc_context"]:
            # The host's read of PiDccAppState.dcc_context (ADR-032).
            return SceneInspectResult(
                workfile=scene.workfile,
                dirty=dirty,
                truncated=False,
                total_matched=1,
                items=[{"dcc_context": self._dcc_context(scene)}],
            )
        top = self._prim(scene, params.target, root_too=True)
        keep = ITEM_FIELDS[:2] if params.fields is None else [f for f in ITEM_FIELDS if f in params.fields]
        matches = self._type_filter(params.query)
        limit = params.limit or DEFAULT_INSPECT_LIMIT
        base = top.GetPath().pathElementCount
        items: list[dict[str, Any]] = []
        total = 0
        # Every defined prim, the deactivated and the instanced ones too: `active` says which.
        walk = iter(Usd.PrimRange(top, Usd.TraverseInstanceProxies(Usd.PrimIsDefined)))
        for prim in walk:
            if params.depth is not None and prim.GetPath().pathElementCount - base >= params.depth:
                walk.PruneChildren()
            if not matches(prim):
                continue
            total += 1
            if len(items) < limit:
                item = self._item(prim, keep)
                if prim.IsPseudoRoot() and "sublayer_stack" in (params.fields or ()):
                    # The stage's own, so on `/` alone, and spelled as `replace_sublayer` takes it.
                    item["sublayer_stack"] = list(scene.root.subLayerPaths)
                items.append(item)
        return SceneInspectResult(
            workfile=scene.workfile,
            dirty=dirty,
            truncated=total > limit,
            total_matched=total,
            items=items,
        )

    @staticmethod
    def _type_filter(query: str | None) -> Callable[[Usd.Prim], bool]:
        """``query`` is a schema type: a prim matches when it is one (``Xformable`` matches a
        mesh). A name USD has no schema for matches the prims typed exactly that."""
        if not query:
            return lambda prim: True
        schema = Usd.SchemaRegistry.GetTypeFromName(query)
        if schema.isUnknown:
            return lambda prim: prim.GetTypeName() == query
        return lambda prim: prim.IsA(schema)

    @staticmethod
    def _item(prim: Usd.Prim, keep: list[str] | tuple[str, ...]) -> dict[str, Any]:
        item: dict[str, Any] = {"path": str(prim.GetPath())}
        if "type" in keep:
            item["type"] = str(prim.GetTypeName())
        if "active" in keep:
            item["active"] = prim.IsActive()
        if "attributes" in keep:
            attributes = {}
            for attribute in prim.GetAuthoredAttributes():
                # Asked first: an animated attribute with no value of its own would answer
                # its schema's fallback, which no frame shows.
                samples = attribute.GetNumTimeSamples()
                if samples:
                    attributes[attribute.GetName()] = {"time_samples": samples}
                else:
                    attributes[attribute.GetName()] = to_json(
                        attribute.Get(), str(attribute.GetTypeName())
                    )
            item["attributes"] = attributes
        return item

    @staticmethod
    def _dcc_context(scene: _Scene) -> dict[str, Any]:
        """``UsdContext`` of section 4, without ``validation_report_uri``: no report is kept."""
        dirty: list[str] = []

        def visit(path: Sdf.Path) -> None:
            if not path.IsPrimPath():
                return
            spec = scene.edit.GetPrimAtPath(path)
            # An `over` that only holds its children's edits is not itself edited.
            bare = spec.specifier == Sdf.SpecifierOver and not spec.properties
            if not (bare and set(spec.ListInfoKeys()) <= {"specifier"}):
                dirty.append(str(path))

        scene.edit.Traverse(Sdf.Path.absoluteRootPath, visit)
        return {
            "kind": "usd",
            "root_layer_uri": scene.workfile,
            "anon_edit_layer_id": scene.edit.identifier,
            "sublayer_stack": list(scene.root.subLayerPaths),
            "dirty_prims": sorted(dirty)[:MAX_DIRTY_PRIMS],
        }

    # --- scene.mutate ---

    def _scene_mutate(self, params: SceneMutateParams, ctx: CallContext) -> SceneMutateResult:
        scene = self._require_scene()
        dry_run = bool(params.dry_run)
        auto_checkpoint = params.auto_checkpoint is not False
        if not dry_run:
            if scene.read_only:
                raise RpcError(ErrorCode.DCC_SCENE_ERROR, "READ_ONLY")
            if not auto_checkpoint and not self._checkpoints.items:
                # Section 1: no mutation without a rollback checkpoint behind it.
                raise RpcError(ErrorCode.DCC_SCENE_ERROR, "CHECKPOINT_REQUIRED")
            if any(isinstance(op, ExportOp) for op in params.ops):
                self.dcc.report(0, 0, "export")

        # The batch is atomic: a failed, timed-out or cancelled one puts the two layers back
        # as they were and leaves no file.
        before = scene.snapshot()
        layers = list(scene.root.subLayerPaths)
        batch = Batch(dry_run=dry_run, jail=self.jail)
        notes: list[str] = []
        outputs: list[dict[str, Any]] = []
        try:
            for index, op in enumerate(params.ops):
                note, output = self._apply(scene, batch, op, index)
                notes.append(note)
                if output is not None:
                    outputs.append({"op_index": index, "op": op.op, **output})
            if not dry_run:
                # A call that was cancelled puts nothing in place (ADR-032): it was answered
                # "failed", and this process is about to end.
                self.dcc.commit_point()
                try:
                    batch.commit()
                except OSError as error:
                    raise RpcError(
                        ErrorCode.DCC_SCENE_ERROR, "EXPORT_FAILED", reason=type(error).__name__
                    ) from None
        except BaseException:
            scene.restore(before)
            batch.discard()
            raise
        summary = "; ".join(notes[:MAX_SUMMARY_OPS])
        if len(notes) > MAX_SUMMARY_OPS:
            summary += f"; and {len(notes) - MAX_SUMMARY_OPS} more"
        if layers != list(scene.root.subLayerPaths):
            summary += _stack_change(layers, list(scene.root.subLayerPaths))

        if dry_run:
            scene.restore(before)
            batch.discard()
            return SceneMutateResult(
                applied_ops=0,
                checkpoint_ref=self._checkpoints.active_ref,
                diff_summary=f"dry run: {summary}",
                outputs=[],
            )
        if auto_checkpoint:
            # The snapshot is the scene before this call, so this call's own result is among
            # those a rollback to it forgets.
            self._checkpoints.push(before, ctx, explicit=False)
        self._written |= batch.written
        return SceneMutateResult(
            applied_ops=len(params.ops),
            checkpoint_ref=self._checkpoints.active_ref,
            diff_summary=summary,
            outputs=outputs,
        )

    def _apply(
        self, scene: _Scene, batch: Batch, op: Any, index: int
    ) -> tuple[str, dict[str, Any] | None]:
        """Apply one op to the stage: what it did, in a few words, and an export's output."""
        try:
            if isinstance(op, SetParamOp):
                prim = self._prim(scene, op.target, op_index=index)
                self._set(prim, op.param, op.value, index)
                return f"set {prim.GetPath()}.{op.param}", None
            if isinstance(op, CreateNodeOp):
                return self._create(scene, op, index), None
            if isinstance(op, DeleteNodeOp):
                return self._delete(scene, op, index), None
            if isinstance(op, AddSublayerOp):
                return self._add_sublayer(scene, op, index), None
            if isinstance(op, ReplaceSublayerOp):
                return self._replace_sublayer(scene, op, index), None
            if isinstance(op, ExportOp):
                return self._export(scene, batch, op, index)
        except Tf.ErrorException as error:
            raise RpcError(
                ErrorCode.DCC_SCENE_ERROR, "USD_ERROR", op_index=index, reason=_reason(error)
            ) from None
        # connect, cook_or_render, queue_workflow, free_vram: a stage has no meaning for them.
        raise RpcError(ErrorCode.DCC_SCENE_ERROR, "UNSUPPORTED_OP", op=op.op, op_index=index)

    def _set(self, prim: Usd.Prim, name: str, value: Any, index: int) -> None:
        refused = {"target": str(prim.GetPath()), "param": name, "op_index": index}
        if not Sdf.Path.IsValidNamespacedIdentifier(name) or prim.GetRelationship(name):
            raise RpcError(ErrorCode.DCC_SCENE_ERROR, "INVALID_PATH", **refused)
        attribute = prim.GetAttribute(name)
        try:
            # An attribute the prim's schema has takes its type; a new one, the value's.
            type_name = attribute.GetTypeName() if attribute.IsDefined() else infer_type(value)
            converted = to_usd(
                value, type_name, lambda path: self.jail.check_read(path, op_index=index)
            )
        except BadValue as error:
            raise RpcError(
                ErrorCode.DCC_SCENE_ERROR, error.detail, reason=error.reason, **refused
            ) from None
        if not attribute.IsDefined():
            attribute = prim.CreateAttribute(name, type_name)
        if not attribute.Set(converted):
            raise RpcError(ErrorCode.DCC_SCENE_ERROR, "USD_ERROR", reason="not set", **refused)

    def _create(self, scene: _Scene, op: CreateNodeOp, index: int) -> str:
        parent = self._prim(scene, op.parent, root_too=True, op_index=index)
        if not Sdf.Path.IsValidIdentifier(op.name):
            raise RpcError(ErrorCode.DCC_SCENE_ERROR, "INVALID_PATH", name=op.name, op_index=index)
        path = parent.GetPath().AppendChild(op.name)
        if scene.stage.GetPrimAtPath(path):  # a deactivated one counts: its path is taken
            raise RpcError(
                ErrorCode.DCC_SCENE_ERROR, "NODE_EXISTS", target=str(path), op_index=index
            )
        if Usd.SchemaRegistry().FindConcretePrimDefinition(op.node_type) is None:
            raise RpcError(
                ErrorCode.DCC_SCENE_ERROR,
                "UNSUPPORTED_NODE_TYPE",
                node_type=op.node_type,
                op_index=index,
            )
        prim = scene.stage.DefinePrim(path, op.node_type)
        for name, value in (op.params or {}).items():
            self._set(prim, name, value, index)
        return f"create {path} ({op.node_type})"

    def _delete(self, scene: _Scene, op: DeleteNodeOp, index: int) -> str:
        prim = self._prim(scene, op.target, op_index=index)
        if not prim.IsActive():  # deleted already
            raise RpcError(
                ErrorCode.DCC_SCENE_ERROR, "NODE_NOT_FOUND", target=op.target, op_index=index
            )
        path = prim.GetPath()
        if scene.edit.GetPrimAtPath(path):
            scene.stage.RemovePrim(path)
        left = scene.stage.GetPrimAtPath(path)
        if left and left.IsDefined():
            # A weaker layer defines it, and a stronger layer cannot delete what a weaker one
            # says: the prim is deactivated instead.
            left.SetActive(False)
            return f"deactivate {path}"
        return f"remove {path}"

    def _add_sublayer(self, scene: _Scene, op: AddSublayerOp, index: int) -> str:
        identifier = self._layer_to_stage(scene, op.layer_uri, index)
        if op.position == "strongest":
            scene.root.subLayerPaths.insert(0, identifier)
        else:
            scene.root.subLayerPaths.append(identifier)
        return f"add sublayer {Path(identifier).name} ({op.position})"

    def _replace_sublayer(self, scene: _Scene, op: ReplaceSublayerOp, index: int) -> str:
        """Put one layer where another is among the root layer's sublayers (ADR-038): the
        place in the order is kept, so a newer version of a layer is as strong as the older
        one was, and what the older one alone said is gone from the stage."""
        # The sublayer that goes is named as the stage's sublayers list it, which is how an
        # agent is shown it (a root layer names its own relative to itself, and that is no
        # path the jail could judge), or by its file, as any path a request names.
        listed = list(scene.root.subLayerPaths)
        if op.layer_uri in listed:
            place: int | None = listed.index(op.layer_uri)
        else:
            going = self.jail.check_read(op.layer_uri, op_index=index)
            place = _sublayer_place(scene, going)
        if place is None:
            raise RpcError(
                ErrorCode.DCC_SCENE_ERROR, "SUBLAYER_NOT_FOUND",
                target=op.layer_uri, op_index=index,
            )
        gone = scene.root.subLayerPaths[place]
        identifier = self._layer_to_stage(scene, op.with_layer_uri, index)
        # The time offset belongs to the place: it is how this stage uses the layer, and USD
        # drops it when the path is replaced.
        offset = scene.root.subLayerOffsets[place]
        scene.root.subLayerPaths[place] = identifier
        scene.root.subLayerOffsets[place] = offset
        return f"replace sublayer {_version_and_name(gone)} with {_version_and_name(identifier)}"

    def _layer_to_stage(self, scene: _Scene, layer_uri: str, index: int) -> str:
        """The name a layer goes among the root layer's sublayers by, once it may: it is in
        the jail, is not the open workfile, can be read, and is not a sublayer already."""
        resolved = self.jail.check_read(layer_uri, op_index=index)
        identifier = as_sent(layer_uri).as_posix()
        refused = {"target": layer_uri, "op_index": index}
        if resolved == scene.path:  # the stage would sublayer itself
            raise RpcError(ErrorCode.DCC_SCENE_ERROR, "SUBLAYER_CYCLE", **refused)
        try:
            layer = Sdf.Layer.FindOrOpen(identifier)
        except Tf.ErrorException as error:
            raise RpcError(
                ErrorCode.DCC_SCENE_ERROR, "LAYER_UNREADABLE", reason=_reason(error), **refused
            ) from None
        if layer is None:
            raise RpcError(ErrorCode.DCC_SCENE_ERROR, "LAYER_NOT_FOUND", **refused)
        if _sublayer_place(scene, resolved) is not None:
            raise RpcError(ErrorCode.DCC_SCENE_ERROR, "SUBLAYER_EXISTS", **refused)
        return identifier

    def _export(
        self, scene: _Scene, batch: Batch, op: ExportOp, index: int
    ) -> tuple[str, dict[str, Any] | None]:
        prim = self._prim(scene, op.target, root_too=True, op_index=index)
        output = as_sent(op.output_uri)
        refused = {"path": op.output_uri, "op_index": index}
        if output.suffix.lower() not in EXTENSIONS:
            raise RpcError(ErrorCode.DCC_SCENE_ERROR, "UNSUPPORTED_EXPORT_FORMAT", **refused)
        resolved = self.jail.resolve(op.output_uri, op_index=index)
        # A commit is a new version, never a save in place: not over the workfile, nor over
        # any layer the open stage is made of.
        used = {os.path.normcase(os.path.realpath(layer.realPath)) for layer in scene.stage.GetUsedLayers() if layer.realPath}
        if resolved == scene.path or str(resolved) in used:
            raise RpcError(ErrorCode.DCC_SCENE_ERROR, "EXPORT_OVER_WORKFILE", **refused)
        self.jail.check_write(
            op.output_uri, also_written=self._written | batch.written, op_index=index
        )
        batch.written.add(resolved)
        note = f"export {prim.GetPath()} -> {output.name}"
        if batch.dry_run:
            return note, None
        if prim.IsPseudoRoot():
            layer = commit_layer(scene.root, scene.edit)
        else:
            layer = subtree_layer(scene.stage, prim.GetPath())
        if op.frame_range is not None:
            layer.startTimeCode, layer.endTimeCode = op.frame_range
        relative_assets(layer, output.parent)
        try:
            batch.write(layer, output, index, op.output_uri)
        except OSError as error:
            raise RpcError(
                ErrorCode.DCC_SCENE_ERROR, "EXPORT_FAILED", reason=type(error).__name__, **refused
            ) from None
        result: dict[str, Any] = {"artifact_uri": op.output_uri}
        if op.frame_range is not None:
            result["frame_range"] = list(op.frame_range)
        return note, result

    # --- scene.validate ---

    def _scene_validate(
        self, params: SceneValidateParams, ctx: CallContext
    ) -> SceneValidateResult:
        """An error of any rule fails the call with ``-32002`` and every issue in
        ``error.data.issues``; a result means no rule found an error. A rule this worker does
        not have is refused, not passed (ADR-032): a misspelt rule would pass."""
        scene = self._require_scene()
        for rule in params.rules:
            if rule not in rules.RULES:
                raise RpcError(ErrorCode.DCC_SCENE_ERROR, "UNKNOWN_RULE", rule=rule)
        try:
            issues = rules.check(scene.stage, params.rules)
        except Tf.ErrorException as error:
            raise RpcError(ErrorCode.DCC_SCENE_ERROR, "USD_ERROR", reason=_reason(error)) from None
        if issues and issues[0].severity == "error":
            # The errors come first, so a cut list keeps them before any warning.
            data: dict[str, Any] = {"issues": [issue.to_wire() for issue in issues[:MAX_ISSUES]]}
            if len(issues) > MAX_ISSUES:
                data["issues_total"] = len(issues)
            raise RpcError(ErrorCode.VALIDATION_FAILED, issues[0].code, **data)
        return SceneValidateResult(passed=True, issues=[])

    # --- scene.checkpoint ---

    def _scene_checkpoint(
        self, params: SceneCheckpointParams, ctx: CallContext
    ) -> SceneCheckpointResult:
        scene = self._require_scene()
        if params.action == "list":
            return SceneCheckpointResult(
                checkpoint_ref=self._checkpoints.active_ref,
                restored=False,
                workfile=scene.workfile,
                checkpoints=self._checkpoints.summaries(),
            )
        if params.action == "create":
            checkpoint = self._checkpoints.push(scene.snapshot(), ctx, explicit=True)
            return SceneCheckpointResult(
                checkpoint_ref=checkpoint.ref, restored=False, workfile=scene.workfile
            )

        # rollback: to the named checkpoint, or to the newest one
        if scene.read_only:
            raise RpcError(ErrorCode.DCC_SCENE_ERROR, "READ_ONLY")
        checkpoint = self._checkpoints.find(params.checkpoint_ref)
        before = scene.snapshot()
        try:
            scene.restore(checkpoint.snapshot)
        except (Tf.ErrorException, ValueError) as error:
            scene.restore(before)
            raise RpcError(
                ErrorCode.ROLLBACK_FAILED,
                "CHECKPOINT_CORRUPT",
                checkpoint_ref=checkpoint.ref,
                reason=_reason(error),
            ) from None
        self._checkpoints.drop_after(checkpoint)
        ctx.restore_results(checkpoint.results)
        return SceneCheckpointResult(
            checkpoint_ref=checkpoint.ref, restored=True, workfile=scene.workfile
        )
