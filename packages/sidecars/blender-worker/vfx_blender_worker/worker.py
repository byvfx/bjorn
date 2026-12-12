"""The Blender sidecar's five methods (spec 6.9, ADR-031).

A target names a datablock by kind and name (``objects/<name>``, ``collections/<name>``,
``cameras/<name>``, ``scenes/<name>``); ``/`` is the file. The workfile is opened and never
saved: what the agent changes lives in Blender's memory and in the checkpoints, which are
copies of the file under ``--scratch-dir``, and the commit is a USD export to a new file.

Every method runs whole on the DCC thread, which here is Blender's main thread
(``runner.run_beside``): ``bpy`` is only safe there.
"""

from __future__ import annotations

import contextlib
import logging
import os
import re
import uuid
from collections.abc import Sequence
from pathlib import Path
from typing import Any

import bpy
from pxr import Usd, UsdShade  # Blender's own USD library
from vfx_contracts.rpc_protocol import (
    CreateNodeOp,
    DeleteNodeOp,
    ExportOp,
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
    FileBatch,
    RpcError,
    SidecarConfig,
    SidecarWorker,
)

from . import VERSION, blendfile, rules
from .params import BadValue, Unsupported, convert

log = logging.getLogger("vfx_sidecar")

CHECKPOINT_FILE = "blender-checkpoints.json"
EXTENSIONS = (".usd", ".usda", ".usdc")
KINDS = ("objects", "collections", "cameras", "scenes")
NODE_TYPES = ("EMPTY", "CAMERA")
PATH_SUBTYPES = ("FILE_PATH", "DIR_PATH")
ITEM_FIELDS = ("type", "properties")
DEFAULT_INSPECT_LIMIT = 100
MAX_LISTED = 100
"""The most names one property of an item, or ``export_collections``, lists."""
MAX_SUMMARY_OPS = 20
MAX_ISSUES = 100
MAX_NAME_BYTES = 63
"""Blender cuts a longer datablock name short without a word."""
ROOT_PRIM = "/root"
MAX_NAMED_FILES = 10
"""The prim an export puts everything under (Blender's default, set so that it stays it)."""

_COPY_NAME = re.compile(r"snap_[0-9a-f]{12}\.blend")


def _reason(error: BaseException, *, file: str | None = None) -> str:
    """One line of what Blender said, without its ``Error:`` prefix.

    Of a file it cannot read Blender gives the whole path twice, and what is wrong with it
    last (measured, 4.2: 507 characters for a scene eight folders down, "not a blend file"
    the last of them). So ``file`` is named by its name alone, and the cut keeps the rest."""
    lines = str(error).strip().splitlines() or [type(error).__name__]
    line = lines[0].removeprefix("Error: ")
    if file is not None:
        # Blender spells the path its platform's way, whichever way it was given.
        for spelt in sorted({file, os.path.normpath(file)}, key=len, reverse=True):
            line = line.replace(spelt, os.path.basename(file))
    return line[:300]


def _saved_by_a_newer_blender(workfile: str) -> str | None:
    """Why Blender refused a file a newer Blender saved, ``None`` for any other file.

    Asked only once Blender has refused the file: it opens many a file a newer one saved
    (measured: 4.2 opens one whose header says 4.9, 5.2 one that says 9.7). What it says when
    it does not is no help: 4.2 calls a file saved by 5.x "not a blend file", since the
    header changed in 5.0."""
    saved = blendfile.saved_by(blendfile.head_of(workfile))
    ours = (bpy.app.version[0], bpy.app.version[1])
    if saved is None or saved <= ours:
        return None
    return (
        f"saved by Blender {saved[0]}.{saved[1]}, which is newer than this worker's "
        f"Blender {ours[0]}.{ours[1]}"
    )


_KIND_OF = {
    bpy.types.Object: "objects",
    bpy.types.Collection: "collections",
    bpy.types.Camera: "cameras",
    bpy.types.Scene: "scenes",
}


def _takes_frame_range(scene: Any, frame_range: Sequence[int]) -> bool:
    """Whether the scene holds this range as given. Blender clamps a frame below 0 or an end
    before the start without a word, and would export another range than the answer names:
    only setting it tells. The scene's own range is put back."""
    span = (scene.frame_start, scene.frame_end)
    try:
        scene.frame_start, scene.frame_end = frame_range
        return [scene.frame_start, scene.frame_end] == list(frame_range)
    except (TypeError, ValueError, OverflowError):  # OverflowError: no C int holds it
        return False
    finally:
        scene.frame_start, scene.frame_end = span


def _written(path: Path) -> tuple[bool, list[str]]:
    """What the USD file Blender wrote holds: whether there is an object in it, and the files
    it names that are not there, as it names them.

    An object is an ``Xform`` below the root prim; a material is there without any. A file is
    named by an ``asset`` attribute (a texture's ``inputs:file``). Blender names one for an
    image packed into the ``.blend`` or never saved, which has no file (measured: 4.2 names the
    path the packed image came from, 5.2 ``./textures/<name>`` and writes nothing there)."""
    stage = Usd.Stage.Open(str(path))
    has_object = False
    there: dict[str, bool] = {}  # a file many materials name is looked for once
    for prim in stage.Traverse():
        if prim.GetTypeName() == "Xform" and str(prim.GetPath()) != ROOT_PRIM:
            has_object = True
        for attribute in prim.GetAuthoredAttributes():
            if str(attribute.GetTypeName()) not in ("asset", "asset[]"):
                continue
            value = attribute.Get()
            if value is None:  # animated: the first sample stands for the rest
                samples = attribute.GetTimeSamples()
                value = attribute.Get(samples[0]) if samples else None
            if value is None:
                continue
            for asset in [value] if hasattr(value, "path") else list(value):
                if asset.path and asset.path not in there:
                    there[asset.path] = _is_there(asset.path, stage.GetRootLayer())
    return has_object, [name for name, found in there.items() if not found]


def _is_there(name: str, layer: Any) -> bool:
    """Whether a file a layer names will be there for a reader of the published layer. A name
    relative to the layer never is: the layer is written in one folder and moved to another."""
    file = Path(name)
    if not file.is_absolute():
        return False
    try:
        if not UsdShade.UdimUtils.IsUdimIdentifier(name):
            return file.is_file()
        # A tiled image, which Blender names with the token (measured, 4.2 and 5.2): there
        # when one tile is, by USD's own lookup, which is the reader's. Measured in both: it
        # looks for tiles 1001 to 1100, so 0000 or 1500 is none, and it takes a folder named
        # like a tile for one, so each must be a file as well.
        tiles = UsdShade.UdimUtils.ResolveUdimTilePaths(name, layer)
        return any(Path(tile).is_file() for tile, _ in tiles)
    except (OSError, ValueError):  # a folder that cannot be read, a bad name
        return False


def _refuse_unfit(path: Path, *, wanted: bool, refused: dict[str, Any]) -> None:
    """``EXPORT_FAILED`` for a file Blender wrote and that must not be published: a published
    version is never written again, so this file would be the version for good."""
    try:
        has_object, missing = _written(path)
    except RuntimeError as error:  # pxr's errors are RuntimeErrors: not a file USD reads
        raise RpcError(
            ErrorCode.DCC_SCENE_ERROR, "EXPORT_FAILED", reason=_reason(error), **refused
        ) from None
    if wanted and not has_object:
        # Blender exports what a render of the active scene shows and says FINISHED over an
        # empty file.
        raise RpcError(
            ErrorCode.DCC_SCENE_ERROR, "EXPORT_FAILED",
            reason="Blender wrote none of the objects: they are in another scene, "
            "excluded from the view layer or hidden from renders",
            **refused,
        )
    if missing:
        # The agent reads this: enough names to act on, not a page of them.
        listed = ", ".join(missing[:MAX_NAMED_FILES])
        more = f" and {len(missing) - MAX_NAMED_FILES} more" if len(missing) > MAX_NAMED_FILES else ""
        raise RpcError(
            ErrorCode.DCC_SCENE_ERROR, "EXPORT_FAILED",
            reason=f"the layer would name {len(missing)} file(s) that are not there: "
            f"{listed}{more}. A texture packed into the .blend or never saved has no file to "
            "name: save it beside the scene, or take it off the material",
            **refused,
        )


def _target(block: Any) -> str:
    return f"{_KIND_OF[type(block)]}/{block.name}"


def _names(blocks: Any) -> list[str]:
    return [_target(block) for block in list(blocks)[:MAX_LISTED]]


class BlenderWorker(SidecarWorker):
    version = VERSION

    def __init__(self, config: SidecarConfig) -> None:
        super().__init__(config)
        self.dcc = DccThread()
        """Blender's main thread runs it (``run_beside``): no thread of its own is started."""
        self._scratch = Path(config.scratch_dir)
        self._scratch.mkdir(parents=True, exist_ok=True)
        self._workfile: str | None = None
        """The session's workfile as the host named it. Blender itself names a checkpoint's
        copy after a rollback (``bpy.data.filepath``); the worker goes on answering this."""
        self._read_only = False
        self._dirty = False
        """Whether the scene differs from the workfile: a mutation applied since it was
        opened. A checkpoint keeps the answer of its moment."""
        self._changed = False
        """Whether the batch in hand has changed the scene yet: one that failed before it did
        needs no reload."""
        self._written: set[Path] = set()
        """The paths exports have written, as the jail resolved them (6.6): a path this
        sidecar wrote stays taken whatever the disk shows since."""
        self._checkpoints = CheckpointStack(
            self._scratch / CHECKPOINT_FILE,
            prefix=f"chk_{config.dcc}_{config.shot}",
            decode=self._decode,
        )

    # --- the server's hooks ---

    async def startup(self) -> None:
        if self.config.workfile:
            try:
                await self.dcc.call(
                    None, self._open, self.config.workfile, read_only=False, reset_checkpoints=False
                )
            except RpcError as error:
                raise RuntimeError(f"--workfile cannot be opened: {error}") from None

    def committed(self) -> None:
        self._checkpoints.save()
        # A copy no checkpoint names any more (dropped past the cap, undone by a rollback, or
        # of another workfile) is a whole .blend on disk: remove it.
        kept = {checkpoint.snapshot["file"] for checkpoint in self._checkpoints.items}
        for path in self._scratch.glob("snap_*.blend"):
            if path.name not in kept and _COPY_NAME.fullmatch(path.name):
                with contextlib.suppress(OSError):
                    path.unlink()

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

    # --- files ---

    def _load(self, filepath: str) -> None:
        """Open a .blend. Raises ``RuntimeError`` when Blender cannot, with the scene as it
        was. Scripts inside the file run only if Blender was started to allow it
        (``--enable-autoexec``)."""
        trusted = bpy.context.preferences.filepaths.use_scripts_auto_execute
        result = bpy.ops.wm.open_mainfile(filepath=filepath, load_ui=False, use_scripts=trusted)
        if "FINISHED" not in result:
            raise RuntimeError("the file was not opened")

    def _copy(self) -> str:
        """Save the scene as it is to a new file under the scratch dir; its name."""
        name = f"snap_{uuid.uuid4().hex[:12]}.blend"
        path = self._scratch / name
        try:
            # copy=True: Blender goes on working in the file it has, and its relative paths
            # are rewritten in the copy so they still lead to the same files from here.
            result = bpy.ops.wm.save_as_mainfile(
                filepath=str(path), copy=True, check_existing=False, relative_remap=True
            )
        except RuntimeError as error:
            path.unlink(missing_ok=True)
            raise RpcError(
                ErrorCode.DCC_SCENE_ERROR, "CHECKPOINT_FAILED", reason=_reason(error)
            ) from None
        if "FINISHED" not in result or not path.is_file():
            raise RpcError(ErrorCode.DCC_SCENE_ERROR, "CHECKPOINT_FAILED")
        return name

    def _decode(self, data: Any) -> dict[str, Any]:
        """A checkpoint read back from the file: the name of its copy and the dirty flag.
        ``ValueError`` for anything a rollback could not open."""
        if not (
            isinstance(data, dict)
            and set(data) == {"file", "dirty"}
            and isinstance(data["file"], str)
            and _COPY_NAME.fullmatch(data["file"])
            and type(data["dirty"]) is bool
        ):
            raise ValueError("not a .blend checkpoint")
        if not (self._scratch / data["file"]).is_file():
            raise ValueError("the checkpoint's file is gone")
        return {"file": data["file"], "dirty": data["dirty"]}

    # --- scene.open ---

    def _open(self, workfile: str, *, read_only: bool, reset_checkpoints: bool) -> None:
        path = self.jail.check_read(workfile)
        if not os.path.isfile(workfile):
            raise RpcError(ErrorCode.DCC_SCENE_ERROR, "WORKFILE_NOT_FOUND", workfile=workfile)
        if Path(workfile).suffix.lower() != ".blend":
            raise RpcError(
                ErrorCode.DCC_SCENE_ERROR, "WORKFILE_UNREADABLE", workfile=workfile,
                reason="not a .blend file",
            )
        try:
            self._load(workfile)
        except RuntimeError as error:
            raise RpcError(
                ErrorCode.DCC_SCENE_ERROR, "WORKFILE_UNREADABLE", workfile=workfile,
                reason=_saved_by_a_newer_blender(workfile) or _reason(error, file=workfile),
            ) from None
        # By the file, not by how the request spelt it.
        self._checkpoints.opened(str(path), reset=reset_checkpoints)
        self._workfile, self._read_only, self._dirty = workfile, read_only, False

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

    def _require_open(self) -> str:
        if self._workfile is None:
            raise RpcError(ErrorCode.DCC_SCENE_ERROR, "NO_SCENE_OPEN")
        return self._workfile

    # --- targets ---

    def _block(self, target: str, **data: Any) -> Any:
        """The datablock ``kind/name`` names."""
        kind, slash, name = target.partition("/")
        if kind not in KINDS or not slash or not name:
            raise RpcError(ErrorCode.DCC_SCENE_ERROR, "INVALID_PATH", target=target, **data)
        block = getattr(bpy.data, kind).get(name)
        if block is None:
            raise RpcError(ErrorCode.DCC_SCENE_ERROR, "NODE_NOT_FOUND", target=target, **data)
        return block

    # --- scene.inspect ---

    def _scene_inspect(
        self, params: SceneInspectParams, ctx: CallContext
    ) -> SceneInspectResult:
        workfile = self._require_open()
        if params.target == "/" and params.fields == ["dcc_context"]:
            # The host's read of PiDccAppState.dcc_context (ADR-032).
            listed: list[dict[str, Any]] = [{"dcc_context": self._dcc_context()}]
            total = 1
        else:
            keep = (
                ITEM_FIELDS[:1]
                if params.fields is None
                else [name for name in ITEM_FIELDS if name in params.fields]
            )
            wanted = params.query.upper() if params.query else None
            limit = params.limit or DEFAULT_INSPECT_LIMIT
            listed, total = [], 0
            for block in self._listing(params.target, params.depth):
                kind = self._type(block)
                if wanted is not None and kind != wanted:
                    continue
                total += 1
                if len(listed) < limit:
                    listed.append(self._item(block, kind, keep))
        return SceneInspectResult(
            workfile=workfile,
            dirty=self._dirty,
            truncated=total > len(listed),
            total_matched=total,
            items=listed,
        )

    def _listing(self, target: str, depth: int | None) -> list[Any]:
        """The target, then what is under it, depth first and ``depth`` levels down. Under ``/``,
        the file (``None`` here), is every datablock of the four kinds; under a scene or a
        collection its collections and objects; under an object its children."""
        top = None if target == "/" else self._block(target)
        found: list[Any] = []
        seen: set[tuple[str, str]] = set()

        def visit(block: Any, level: int) -> None:
            key = ("", "") if block is None else (type(block).__name__, block.name)
            if key in seen:  # an object linked into two collections is listed once
                return
            seen.add(key)
            found.append(block)
            if depth is not None and level >= depth:
                return
            for child in self._children(block):
                visit(child, level + 1)

        visit(top, 0)
        return found

    @staticmethod
    def _children(block: Any) -> list[Any]:
        if block is None:
            data = bpy.data
            return [*data.scenes, *data.collections, *data.objects, *data.cameras]
        if isinstance(block, bpy.types.Scene):
            block = block.collection
        if isinstance(block, bpy.types.Collection):
            return [*block.children, *block.objects]
        if isinstance(block, bpy.types.Object):
            return list(block.children)
        return []

    @staticmethod
    def _type(block: Any) -> str:
        if block is None:
            return "FILE"
        if isinstance(block, bpy.types.Object):
            return block.type  # MESH, CAMERA, EMPTY, LIGHT, ...
        return {
            bpy.types.Scene: "SCENE",
            bpy.types.Collection: "COLLECTION",
            bpy.types.Camera: "CAMERA_DATA",
        }[type(block)]

    def _item(self, block: Any, kind: str, keep: list[str] | tuple[str, ...]) -> dict[str, Any]:
        item: dict[str, Any] = {"path": "/" if block is None else _target(block)}
        if "type" in keep:
            item["type"] = kind
        if "properties" in keep:
            item["properties"] = self._properties(block)
        return item

    @staticmethod
    def _properties(block: Any) -> dict[str, Any]:
        """The few properties of each kind an agent asks about first. Any other is one
        ``set_param`` path away, but there is no reading one by path in Phase 2."""
        if block is None:
            return {"blender": bpy.app.version_string}
        if isinstance(block, bpy.types.Object):
            data = block.data
            return {
                "location": list(block.location),
                "rotation_euler": list(block.rotation_euler),
                "scale": list(block.scale),
                "parent": _target(block.parent) if block.parent else None,
                "data": _target(data) if isinstance(data, bpy.types.Camera) else None,
                # A scene's own collection has no path: an object only in one lists none.
                "collections": _names(
                    held
                    for held in block.users_collection
                    if bpy.data.collections.get(held.name) == held
                ),
                "hide_render": block.hide_render,
            }
        if isinstance(block, bpy.types.Collection):
            return {"children": _names(block.children), "objects": _names(block.objects)}
        if isinstance(block, bpy.types.Camera):
            return {
                "type": block.type,
                "lens": block.lens,
                "sensor_width": block.sensor_width,
                "clip_start": block.clip_start,
                "clip_end": block.clip_end,
            }
        return {  # a scene
            "frame_start": block.frame_start,
            "frame_end": block.frame_end,
            "frame_current": block.frame_current,
            "fps": block.render.fps,
            "camera": _target(block.camera) if block.camera else None,
        }

    @staticmethod
    def _scene_collections(scene: Any) -> list[str]:
        return sorted(collection.name for collection in scene.collection.children_recursive)

    def _dcc_context(self) -> dict[str, Any]:
        """Section 4's ``BlenderContext``. ``export_collections`` is the collections of the
        active scene, the ones an ``export`` can name; ``camera_obj`` is empty where the scene
        has no camera."""
        scene = bpy.context.scene
        return {
            "kind": "blender",
            "blend_dirty": self._dirty,
            "active_scene": scene.name,
            "view_layer": bpy.context.view_layer.name,
            "export_collections": self._scene_collections(scene)[:MAX_LISTED],
            "camera_obj": scene.camera.name if scene.camera else "",
        }

    # --- scene.mutate ---

    def _scene_mutate(self, params: SceneMutateParams, ctx: CallContext) -> SceneMutateResult:
        self._require_open()
        dry_run = bool(params.dry_run)
        auto_checkpoint = params.auto_checkpoint is not False
        if not dry_run:
            if self._read_only:
                raise RpcError(ErrorCode.DCC_SCENE_ERROR, "READ_ONLY")
            if not auto_checkpoint and not self._checkpoints.items:
                # Section 1: no mutation without a rollback checkpoint behind it.
                raise RpcError(ErrorCode.DCC_SCENE_ERROR, "CHECKPOINT_REQUIRED")
            if any(isinstance(op, ExportOp) for op in params.ops):
                self.dcc.report(0, 0, "export")

        # The batch is atomic. Blender has no undo to lean on here, so the scene before the
        # batch is saved to a copy: a batch that fails, or a dry run, opens it again, and a
        # batch that succeeds keeps it as its automatic checkpoint.
        before = {"file": self._copy(), "dirty": self._dirty}
        kept = False
        batch = FileBatch(dry_run=dry_run, jail=self.jail)
        notes: list[str] = []
        outputs: list[dict[str, Any]] = []
        self._changed = False
        try:
            try:
                for index, op in enumerate(params.ops):
                    note, output = self._apply(batch, op, index)
                    notes.append(note)
                    if output is not None:
                        outputs.append({"op_index": index, "op": op.op, **output})
                if not dry_run:
                    # A call that was cancelled puts nothing in place (ADR-032): it was
                    # answered "failed", and this process is about to end.
                    self.dcc.commit_point()
                    try:
                        batch.commit()
                    except OSError as error:
                        raise RpcError(
                            ErrorCode.DCC_SCENE_ERROR, "EXPORT_FAILED", reason=type(error).__name__
                        ) from None
            except BaseException:
                batch.discard()
                self._put_back(before, ctx)
                raise
            summary = "; ".join(notes[:MAX_SUMMARY_OPS])
            if len(notes) > MAX_SUMMARY_OPS:
                summary += f"; and {len(notes) - MAX_SUMMARY_OPS} more"
            if dry_run:
                batch.discard()
                self._put_back(before, ctx)
                return SceneMutateResult(
                    applied_ops=0,
                    checkpoint_ref=self._checkpoints.active_ref,
                    diff_summary=f"dry run: {summary}",
                    outputs=[],
                )
            self._dirty = self._dirty or self._changed
            if auto_checkpoint:
                # The copy is the scene before this call, so this call's own result is among
                # those a rollback to it forgets.
                self._checkpoints.push(before, ctx, explicit=False)
                kept = True
            self._written |= batch.written
            return SceneMutateResult(
                applied_ops=len(params.ops),
                checkpoint_ref=self._checkpoints.active_ref,
                diff_summary=summary,
                outputs=outputs,
            )
        finally:
            if not kept:
                with contextlib.suppress(OSError):
                    (self._scratch / before["file"]).unlink(missing_ok=True)

    def _put_back(self, before: dict[str, Any], ctx: CallContext) -> None:
        """The scene as the copy has it, after a batch that failed or only tried."""
        if not self._changed:
            return
        try:
            self._load(str(self._scratch / before["file"]))
        except RuntimeError:
            # The scene is half changed and its copy cannot be opened: only the supervisor's
            # respawn gets back to a checkpoint. The server answers this call, then ends the
            # process (6.9).
            log.exception("could not put the scene back after a failed batch")
            ctx.abandoned = True
        self._changed = False

    def _apply(self, batch: FileBatch, op: Any, index: int) -> tuple[str, dict[str, Any] | None]:
        if isinstance(op, SetParamOp):
            block = self._block(op.target, op_index=index)
            self._set(block, op.target, op.param, op.value, index)
            return f"set {op.target} {op.param}", None
        if isinstance(op, CreateNodeOp):
            return self._create(op, index), None
        if isinstance(op, DeleteNodeOp):
            return self._delete(op, index), None
        if isinstance(op, ExportOp):
            return self._export(batch, op, index)
        # connect, add_sublayer, replace_sublayer, cook_or_render, queue_workflow, free_vram: no meaning in a
        # Blender file in Phase 2 (ADR-032: refused, not passed over).
        raise RpcError(ErrorCode.DCC_SCENE_ERROR, "UNSUPPORTED_OP", op=op.op, op_index=index)

    def _set(self, block: Any, target: str, param: str, value: Any, index: int) -> None:
        refused = {"target": target, "param": param, "op_index": index}
        owner_path, _, name = param.rpartition(".")
        try:
            owner = block.path_resolve(owner_path) if owner_path else block
        except ValueError:
            owner = None
        prop = owner.bl_rna.properties.get(name) if hasattr(owner, "bl_rna") else None
        if prop is None:
            raise RpcError(ErrorCode.DCC_SCENE_ERROR, "PARAM_NOT_FOUND", **refused)
        if prop.is_readonly:
            raise RpcError(ErrorCode.DCC_SCENE_ERROR, "PARAM_READ_ONLY", **refused)
        try:
            converted = convert(prop, value, lambda path: self._block(path, op_index=index))
        except BadValue as error:
            raise RpcError(
                ErrorCode.DCC_SCENE_ERROR, "PARAM_TYPE_MISMATCH", expected=error.expected, **refused
            ) from None
        except Unsupported as error:
            raise RpcError(
                ErrorCode.DCC_SCENE_ERROR, "UNSUPPORTED_PARAM_TYPE", reason=str(error), **refused
            ) from None
        if name == "name" and isinstance(owner, bpy.types.ID):
            # Blender would cut a long name short and number one that is taken, and the
            # datablock would answer to another target than the one the agent set.
            if not 0 < len(converted.encode("utf-8")) <= MAX_NAME_BYTES or "/" in converted:
                raise RpcError(
                    ErrorCode.DCC_SCENE_ERROR, "PARAM_TYPE_MISMATCH",
                    expected=f"a name of 1 to {MAX_NAME_BYTES} bytes without a /", **refused,
                )
            kind = _KIND_OF.get(type(owner))
            taken = getattr(bpy.data, kind).get(converted) if kind else None
            if taken is not None and taken != owner:
                raise RpcError(ErrorCode.DCC_SCENE_ERROR, "NODE_EXISTS", **refused)
        if prop.type == "STRING" and prop.subtype in PATH_SUBTYPES and converted:
            # A file the scene is told to read or write: an absolute host path in the jail
            # (6.6), not one relative to the .blend, which moves with each checkpoint.
            self.jail.check_read(converted, **refused)
        self._changed = True
        try:
            setattr(owner, name, converted)
        except (TypeError, ValueError, AttributeError, RuntimeError, OverflowError) as error:
            # A pointer to the wrong kind of datablock, an enum Blender fills in as it goes,
            # a datablock linked from a library, a number no C int holds.
            raise RpcError(
                ErrorCode.DCC_SCENE_ERROR, "PARAM_TYPE_MISMATCH", reason=_reason(error), **refused
            ) from None

    def _create(self, op: CreateNodeOp, index: int) -> str:
        refused = {"target": op.parent, "name": op.name, "op_index": index}
        parent = self._block(op.parent, op_index=index)
        if isinstance(parent, bpy.types.Scene):
            parent = parent.collection
        if not isinstance(parent, bpy.types.Collection):
            raise RpcError(ErrorCode.DCC_SCENE_ERROR, "UNSUPPORTED_TARGET", **refused)
        if op.node_type not in NODE_TYPES:
            raise RpcError(
                ErrorCode.DCC_SCENE_ERROR, "UNSUPPORTED_NODE_TYPE", node_type=op.node_type, **refused
            )
        if "/" in op.name or len(op.name.encode("utf-8")) > MAX_NAME_BYTES:
            raise RpcError(ErrorCode.DCC_SCENE_ERROR, "INVALID_PATH", **refused)
        if op.name in bpy.data.objects or (
            op.node_type == "CAMERA" and op.name in bpy.data.cameras
        ):
            raise RpcError(ErrorCode.DCC_SCENE_ERROR, "NODE_EXISTS", **refused)
        self._changed = True
        data = bpy.data.cameras.new(op.name) if op.node_type == "CAMERA" else None
        created = bpy.data.objects.new(op.name, data)
        parent.objects.link(created)
        target = f"objects/{op.name}"
        for param, value in (op.params or {}).items():
            self._set(created, target, param, value, index)
        return f"create {op.node_type} {target} in {op.parent}"

    def _delete(self, op: DeleteNodeOp, index: int) -> str:
        block = self._block(op.target, op_index=index)
        if isinstance(block, bpy.types.Object):
            self._changed = True
            data = block.data
            bpy.data.objects.remove(block, do_unlink=True)
            if isinstance(data, bpy.types.Camera) and data.users == 0:
                # Blender drops unused data at the next save. Dropped now, the listing and
                # the names that are taken are the same before a reload and after it.
                bpy.data.cameras.remove(data)
        elif isinstance(block, bpy.types.Collection):
            # As Blender's own delete: what the collection held moves to the collections above
            # it. Left in no collection, an object would be in the scene until the next reload
            # and gone after it, since Blender does not save a datablock nothing uses.
            roots = [scene.collection for scene in bpy.data.scenes]
            above = [held for held in (*bpy.data.collections, *roots) if block in tuple(held.children)]
            if not above:
                # A collection only an instance uses, say. Its objects would have nowhere to
                # go: listed until the next reload and gone after it.
                raise RpcError(
                    ErrorCode.DCC_SCENE_ERROR, "UNSUPPORTED_TARGET",
                    reason="the collection is in no scene's collections",
                    target=op.target, op_index=index,
                )
            self._changed = True
            for parent in above:
                for moved in block.objects:
                    if moved.name not in parent.objects:
                        parent.objects.link(moved)
                for moved in block.children:
                    if moved.name not in parent.children:
                        parent.children.link(moved)
            bpy.data.collections.remove(block)
            return f"delete {op.target} (what it held moved to the collection above)"
        else:
            raise RpcError(
                ErrorCode.DCC_SCENE_ERROR, "UNSUPPORTED_TARGET", target=op.target, op_index=index
            )
        return f"delete {op.target}"

    def _export(
        self, batch: FileBatch, op: ExportOp, index: int
    ) -> tuple[str, dict[str, Any] | None]:
        """A USD file of the active scene (``/``) or of one collection, at a new path."""
        refused = {"target": op.target, "op_index": index}
        collection = None
        if op.target != "/":
            collection = self._block(op.target, op_index=index)
            if not isinstance(collection, bpy.types.Collection):
                raise RpcError(ErrorCode.DCC_SCENE_ERROR, "UNSUPPORTED_TARGET", **refused)
        output = Path(op.output_uri)
        if output.suffix.lower() not in EXTENSIONS:
            raise RpcError(ErrorCode.DCC_SCENE_ERROR, "UNSUPPORTED_EXPORT_FORMAT", **refused)
        resolved = self.jail.check_write(
            op.output_uri, also_written=self._written | batch.written, op_index=index
        )
        batch.written.add(resolved)
        note = f"export {op.target} -> {output.name}"
        scene = bpy.context.scene
        span = (scene.frame_start, scene.frame_end)
        # In a dry run too, which must refuse what the real call refuses.
        if op.frame_range is not None and not _takes_frame_range(scene, op.frame_range):
            raise RpcError(
                ErrorCode.DCC_SCENE_ERROR, "EXPORT_FAILED",
                reason="Blender cannot export this frame range", **refused,
            )
        if batch.dry_run:
            return note, None

        known = bpy.ops.wm.usd_export.get_rna_type().properties
        options: dict[str, Any] = {"check_existing": False}
        if collection is not None:
            options["collection"] = collection.name
        # The file is written under a temporary name and moved: a path relative to it would
        # be wrong after the move, and copied textures would land beside the wrong name. The
        # world is left out for that: Blender writes its colour or image as a dome light's
        # texture into `textures/` beside the file, whatever the texture options say, and
        # names it by a relative path (measured on 4.2 and 5.2).
        for name, value in (
            ("root_prim_path", ROOT_PRIM),
            ("relative_paths", False),
            ("export_textures", False),
            ("export_textures_mode", "KEEP"),
            ("convert_world_material", False),
            ("export_animation", op.frame_range is not None),
        ):
            if name in known:
                options[name] = value
        try:
            partial = batch.partial(output, index, op.output_uri)
            if op.frame_range is not None:
                scene.frame_start, scene.frame_end = op.frame_range  # a range Blender takes
            result = bpy.ops.wm.usd_export(filepath=str(partial), **options)
        except (OSError, RuntimeError, TypeError, ValueError) as error:
            raise RpcError(
                ErrorCode.DCC_SCENE_ERROR, "EXPORT_FAILED", reason=_reason(error), **refused
            ) from None
        finally:
            scene.frame_start, scene.frame_end = span
        if "FINISHED" not in result or not partial.is_file():
            raise RpcError(ErrorCode.DCC_SCENE_ERROR, "EXPORT_FAILED", **refused)
        asked = scene.objects if collection is None else collection.all_objects
        _refuse_unfit(partial, wanted=len(asked) > 0, refused=refused)
        answer: dict[str, Any] = {"artifact_uri": op.output_uri}
        if op.frame_range is not None:
            answer["frame_range"] = list(op.frame_range)
        return note, answer

    # --- scene.validate ---

    def _scene_validate(
        self, params: SceneValidateParams, ctx: CallContext
    ) -> SceneValidateResult:
        """An issue of any rule fails the call with ``-32002`` and every issue in
        ``error.data.issues``. A rule this worker does not have is refused, not passed
        (ADR-032): a misspelt rule would pass."""
        self._require_open()
        for rule in params.rules:
            if rule not in rules.RULES:
                raise RpcError(ErrorCode.DCC_SCENE_ERROR, "UNKNOWN_RULE", rule=rule)
        issues = rules.check(params.rules, params.expected or {})
        if issues:
            data: dict[str, Any] = {"issues": [issue.to_wire() for issue in issues[:MAX_ISSUES]]}
            if len(issues) > MAX_ISSUES:
                data["issues_total"] = len(issues)
            raise RpcError(ErrorCode.VALIDATION_FAILED, issues[0].code, **data)
        return SceneValidateResult(passed=True, issues=[])

    # --- scene.checkpoint ---

    def _scene_checkpoint(
        self, params: SceneCheckpointParams, ctx: CallContext
    ) -> SceneCheckpointResult:
        workfile = self._require_open()
        if params.action == "list":
            return SceneCheckpointResult(
                checkpoint_ref=self._checkpoints.active_ref,
                restored=False,
                workfile=workfile,
                checkpoints=self._checkpoints.summaries(),
            )
        if params.action == "create":
            snapshot = {"file": self._copy(), "dirty": self._dirty}
            checkpoint = self._checkpoints.push(snapshot, ctx, explicit=True)
            return SceneCheckpointResult(
                checkpoint_ref=checkpoint.ref, restored=False, workfile=workfile
            )

        # rollback: to the named checkpoint, or to the newest one
        if self._read_only:
            raise RpcError(ErrorCode.DCC_SCENE_ERROR, "READ_ONLY")
        checkpoint = self._checkpoints.find(params.checkpoint_ref)
        try:
            self._load(str(self._scratch / checkpoint.snapshot["file"]))
        except RuntimeError as error:  # the scene is as it was: Blender reads before it clears
            raise RpcError(
                ErrorCode.ROLLBACK_FAILED,
                "CHECKPOINT_CORRUPT",
                checkpoint_ref=checkpoint.ref,
                reason=_reason(error),
            ) from None
        self._dirty = checkpoint.snapshot["dirty"]
        self._checkpoints.drop_after(checkpoint)
        ctx.restore_results(checkpoint.results)
        return SceneCheckpointResult(checkpoint_ref=checkpoint.ref, restored=True, workfile=workfile)
