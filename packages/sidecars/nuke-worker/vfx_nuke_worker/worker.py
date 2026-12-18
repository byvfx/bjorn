"""The Nuke sidecar's five methods (spec 6.13, ADR-044).

A target is a node's name (``Read_FX_Smoke``, or ``Group1.Blur1`` inside a group); ``/`` is
the script itself, Nuke's Root. The workfile is opened and never saved: what the agent changes
lives in Nuke's memory and in the checkpoints, which are copies of the script under
``--scratch-dir``, and the commit is a Write rendered to a new path.

Every method runs whole on the DCC thread, which here is Nuke's main thread
(``runner.run_beside``): a node made on another thread cannot be found by name. Nothing here
holds, or asks for, a ``Node`` object (``script.py`` has why).
"""

from __future__ import annotations

import contextlib
import logging
import os
import re
import shutil
import uuid
from pathlib import Path
from typing import Any

from vfx_contracts.rpc_protocol import (
    ConnectOp,
    CookOrRenderOp,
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

from . import VERSION, frames, knobs, rules, script
from .script import ROOT

log = logging.getLogger("vfx_sidecar")

CHECKPOINT_FILE = "nuke-checkpoints.json"
PREVIEWS = "slapcomp"
"""The folder under the scratch dir a ``cook_or_render`` writes its preview into."""
ITEM_FIELDS = ("type", "properties")
DEFAULT_INSPECT_LIMIT = 100
MAX_LISTED = 100
"""The most knobs one item lists, and the most Reads ``read_node_versions`` names."""
MAX_SUMMARY_OPS = 20
MAX_ISSUES = 100
MAX_EXPORT_FRAMES = 100_000
"""The longest range one ``export`` writes: each frame is a file the batch moves into place."""
GROUPS = ("Group", "LiveGroup")
REFUSED_CLASSES = frozenset(
    {"Root", "Group", "LiveGroup", "Gizmo", "Precomp", "Preferences", "PanelNode"}
)
"""Classes ``create_node`` does not make. ``Root`` as a command sets the script's own knobs; a
group leaves every node made after it inside the group (measured); a Precomp reads another
script, with the code in it; the last two make no node."""
MOVIES = frozenset({"mov", "mp4", "mxf"})
"""File types that are one file for the whole range."""
TYPE_ALIASES = {
    "jpg": "jpeg", "tif": "tiff", "tiff16": "tiff", "ftif": "tiff", "ftiff": "tiff",
    "tga": "targa", "mp4": "mov",
}  # fmt: skip
"""A file name's extension as the Write's ``file_type`` names the type (measured: the knob
set to ``tga`` reads back ``targa``, ``mp4`` reads back ``mov``)."""
FRAME_LIMIT = 2**31
"""Past it ``nuke.execute`` raises ``OverflowError``: its frames are C integers (measured)."""
MAX_RENDER_FRAMES = 1_000_000
"""The longest range one ``nuke.execute`` is given. Nuke lists every frame of a range before
it looks at the Write, about 8 bytes a frame (measured): for ``[1, 2**30]`` it took 8 GB and
five to ten seconds to answer that a file with no frame token "cannot be executed for
multiple frames", which it says of two frames at once."""
ROOT_PROPERTIES = ("first_frame", "last_frame", "fps", "format")
PANEL_STATE = "_panelDropped"
"""The end of a knob Nuke keeps beside each colour knob for its panel: not listed."""

_COPY_NAME = re.compile(r"snap_[0-9a-f]{12}\.(nk|nkind)")
_FILE_TYPE = re.compile(r"[a-z0-9]+")


def _reason(error: BaseException, *, file: str | None = None) -> str:
    """One line of what Nuke said. A path it repeats is named by its name alone: the line is
    cut, and what is wrong comes after the path."""
    lines = str(error).strip().splitlines() or [type(error).__name__]
    line = lines[0].strip()
    if file is not None:
        for spelt in sorted({file, file.replace("\\", "/")}, key=len, reverse=True):
            line = line.replace(spelt, os.path.basename(file))
    return line[:300]


def _runs_as_tcl(path: str) -> bool:
    """Whether Nuke, given this path in a file knob, would run part of it."""
    return "[" in path or "$" in path


class NukeWorker(SidecarWorker):
    version = VERSION

    def __init__(self, config: SidecarConfig) -> None:
        super().__init__(config)
        self.dcc = DccThread()
        """Nuke's main thread runs it (``run_beside``): no thread of its own is started."""
        self._scratch = Path(config.scratch_dir)
        self._scratch.mkdir(parents=True, exist_ok=True)
        self._ext = script.extension()
        """``.nkind`` on an Indie licence, ``.nk`` otherwise: the one kind of script this Nuke
        opens, so the workfile's and the checkpoints'."""
        self._workfile: str | None = None
        """The session's workfile as the host named it."""
        self._root_name = ""
        """The workfile as the script's own ``root.name`` has it: put back after every save,
        which moves it to the copy."""
        self._read_only = False
        self._dirty = False
        """Whether the script differs from the workfile: a mutation applied since it was
        opened. A checkpoint keeps the answer of its moment. (``nuke.modified()`` stays false
        in terminal mode, measured.)"""
        self._changed = False
        """Whether the batch in hand has changed the script yet: one that failed before it did
        needs no reload."""
        self._written: set[Path] = set()
        """The paths exports have written, as the jail resolved them (6.6)."""
        self._expected_aovs: list[str] = []
        """The layers the last ``expected_aovs`` rule was asked for (``dcc_context``)."""
        self._slapcomp: str | None = None
        """The newest preview a ``cook_or_render`` wrote."""
        self._previews: dict[str, Path] = {}
        """The folder of each Write's newest preview: an older one is removed."""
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
                    None,
                    self._open,
                    self.config.workfile,
                    None,
                    read_only=False,
                    reset_checkpoints=False,
                )
            except RpcError as error:
                raise RuntimeError(f"--workfile cannot be opened: {error}") from None

    def committed(self) -> None:
        self._checkpoints.save()
        # A copy no checkpoint names any more (dropped past the cap, undone by a rollback, or
        # of another workfile) is a script on disk: remove it.
        kept = {checkpoint.snapshot["file"] for checkpoint in self._checkpoints.items}
        for path in self._scratch.glob("snap_*"):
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

    def _copy(self) -> str:
        """Save the script as it is to a new file under the scratch dir; its name."""
        name = f"snap_{uuid.uuid4().hex[:12]}{self._ext}"
        path = self._scratch / name
        try:
            script.save(path.as_posix(), self._root_name)
        except RuntimeError as error:
            path.unlink(missing_ok=True)
            raise RpcError(
                ErrorCode.DCC_SCENE_ERROR, "CHECKPOINT_FAILED", reason=_reason(error)
            ) from None
        if not path.is_file():
            raise RpcError(ErrorCode.DCC_SCENE_ERROR, "CHECKPOINT_FAILED")
        return name

    def _load(self, path: Path | str, root_name: str) -> None:
        """Open a script in place of the one in memory, under the name the session's script
        goes by. Raises ``RuntimeError`` when Nuke cannot: the script in memory is then empty
        or half read, and the caller opens another."""
        script.load(Path(path).as_posix())
        script.put(ROOT, "name", root_name)

    def _decode(self, data: Any) -> dict[str, Any]:
        """A checkpoint read back from the file: the name of its copy and the dirty flag.
        ``ValueError`` for anything a rollback could not open, a copy another licence saved
        among them."""
        if not (
            isinstance(data, dict)
            and set(data) == {"file", "dirty"}
            and isinstance(data["file"], str)
            and _COPY_NAME.fullmatch(data["file"])
            and type(data["dirty"]) is bool
        ):
            raise ValueError("not a Nuke checkpoint")
        if not data["file"].endswith(self._ext):
            raise ValueError("a checkpoint saved under another licence")
        if not (self._scratch / data["file"]).is_file():
            raise ValueError("the checkpoint's file is gone")
        return {"file": data["file"], "dirty": data["dirty"]}

    # --- scene.open ---

    def _open(
        self, workfile: str, ctx: CallContext | None, *, read_only: bool, reset_checkpoints: bool
    ) -> None:
        path = self.jail.check_read(workfile)
        if not os.path.isfile(workfile):
            raise RpcError(ErrorCode.DCC_SCENE_ERROR, "WORKFILE_NOT_FOUND", workfile=workfile)
        unreadable = {"workfile": workfile}
        if Path(workfile).suffix.lower() != self._ext:
            reason = f"not a {self._ext} script"
            if self._ext == ".nkind":
                reason += ": Nuke Indie opens no other kind"
            raise RpcError(
                ErrorCode.DCC_SCENE_ERROR, "WORKFILE_UNREADABLE", reason=reason, **unreadable
            )
        root_name = workfile.replace("\\", "/")
        if _runs_as_tcl(root_name):
            raise RpcError(
                ErrorCode.DCC_SCENE_ERROR, "WORKFILE_UNREADABLE",
                reason="a [ or a $ in the path, which Nuke would run as TCL", **unreadable,
            )  # fmt: skip
        # Nuke clears the script in memory before it reads the new one, so the one in memory
        # is saved first and opened again should the new one not open.
        fallback = self._copy() if self._workfile is not None else None
        try:
            try:
                self._load(root_name, root_name)
            except RuntimeError as error:
                self._back_to(fallback, ctx)
                raise RpcError(
                    ErrorCode.DCC_SCENE_ERROR, "WORKFILE_UNREADABLE",
                    reason=_reason(error, file=workfile), **unreadable,
                ) from None  # fmt: skip
        finally:
            if fallback is not None:
                with contextlib.suppress(OSError):
                    (self._scratch / fallback).unlink(missing_ok=True)
        # By the file, not by how the request spelt it.
        self._checkpoints.opened(str(path), reset=reset_checkpoints)
        self._workfile, self._root_name = workfile, root_name
        self._read_only, self._dirty = read_only, False
        self._expected_aovs, self._slapcomp = [], None

    def _back_to(self, copy: str | None, ctx: CallContext | None) -> None:
        """The script a copy holds, after an open that failed: without it the session would go
        on with an empty script under its old workfile's name."""
        try:
            if copy is None:
                script.clear()
            else:
                self._load(self._scratch / copy, self._root_name)
        except RuntimeError:
            # Only the supervisor's respawn gets back to a checkpoint now: the server answers
            # this call, then ends the process (6.9).
            log.exception("could not put the script back")
            if ctx is not None:
                ctx.abandoned = True

    def _scene_open(self, params: SceneOpenParams, ctx: CallContext) -> SceneOpenResult:
        self._open(
            params.workfile,
            ctx,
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

    def _node(self, target: str, **data: Any) -> str:
        """The node ``target`` names, as Nuke's commands take it: ``root`` for ``/``."""
        if target == "/":
            return ROOT
        # "root" itself is not a target: `delete root` does nothing and says nothing.
        if not script.PATH.fullmatch(target) or target.split(".")[0] == ROOT:
            raise RpcError(ErrorCode.DCC_SCENE_ERROR, "INVALID_PATH", target=target, **data)
        if not script.exists(target):
            raise RpcError(ErrorCode.DCC_SCENE_ERROR, "NODE_NOT_FOUND", target=target, **data)
        return target

    def _write(self, target: str, index: int) -> str:
        """The Write node an ``export`` or a ``cook_or_render`` names."""
        name = self._node(target, op_index=index)
        if name == ROOT or script.class_of(name) != "Write":
            raise RpcError(
                ErrorCode.DCC_SCENE_ERROR, "UNSUPPORTED_TARGET",
                reason="not a Write node", target=target, op_index=index,
            )  # fmt: skip
        return name

    # --- scene.inspect ---

    def _scene_inspect(
        self, params: SceneInspectParams, ctx: CallContext
    ) -> SceneInspectResult:
        workfile = self._require_open()
        if params.target == "/" and params.fields == ["dcc_context"]:
            # The host's read of PiDccAppState.dcc_context (ADR-034): names and knobs' text,
            # no file opened and nothing rendered.
            listed: list[dict[str, Any]] = [{"dcc_context": self._dcc_context()}]
            total = 1
        else:
            keep = (
                ITEM_FIELDS[:1]
                if params.fields is None
                else [name for name in ITEM_FIELDS if name in params.fields]
            )
            wanted = params.query.lower() if params.query else None
            limit = params.limit or DEFAULT_INSPECT_LIMIT
            listed, total = [], 0
            for path, kind in self._listing(params.target, params.depth):
                if wanted is not None and kind.lower() != wanted:
                    continue
                total += 1
                if len(listed) < limit:
                    listed.append(self._item(path, kind, keep))
        return SceneInspectResult(
            workfile=workfile,
            dirty=self._dirty,
            truncated=total > len(listed),
            total_matched=total,
            items=listed,
        )

    def _listing(self, target: str, depth: int | None) -> list[tuple[str, str]]:
        """The target, then what is under it, ``depth`` levels down, each with its class.
        Under ``/`` are the nodes at the script's top; under a group, the nodes inside it."""
        top = self._node(target)
        found: list[tuple[str, str]] = []

        def visit(path: str, kind: str, level: int) -> None:
            found.append((path, kind))
            if depth is not None and level >= depth:
                return
            if path == ROOT:
                inside = script.nodes()
            elif kind in GROUPS and script.PATH.fullmatch(path):
                try:
                    inside = [(f"{path}.{name}", held) for name, held in script.nodes(path)]
                except RuntimeError:
                    inside = []
            else:
                return
            for child, held in inside:
                visit(child, held, level + 1)

        visit(top, "Root" if top == ROOT else script.class_of(top), 0)
        return found

    def _item(self, path: str, kind: str, keep: list[str] | tuple[str, ...]) -> dict[str, Any]:
        item: dict[str, Any] = {"path": "/" if path == ROOT else path}
        if "type" in keep:
            item["type"] = kind
        if "properties" in keep:
            item["properties"] = self._properties(path)
        return item

    def _properties(self, path: str) -> dict[str, Any]:
        """What a node is connected to and its own knobs, each as ``knobs.from_text`` reads
        Nuke's text: a number, a list, a boolean, or the text. Of the script, the Nuke it is
        open in and its range, rate and format."""
        if path == ROOT:
            return {
                "nuke": script.version(),
                "indie": script.indie(),
                "knobs": self._values(ROOT, ROOT_PROPERTIES),
            }
        if not script.PATH.fullmatch(path):  # a name Nuke allowed and no command here takes
            return {"inputs": [], "knobs": {}}
        try:
            names = script.knob_names(path)
        except RuntimeError:
            names = []
        return {"inputs": script.inputs(path), "knobs": self._values(path, names[:MAX_LISTED])}

    @staticmethod
    def _values(path: str, names: Any) -> dict[str, Any]:
        values: dict[str, Any] = {}
        for name in names:
            if not script.NAME.fullmatch(name) or name.endswith(PANEL_STATE):
                continue  # a knob of Roto's with a quote in its name; a panel's folded state
            try:
                values[name] = knobs.from_text(
                    script.knob_class(path, name), script.get(path, name)
                )
            except RuntimeError:
                continue
        return values

    def _dcc_context(self) -> dict[str, Any]:
        """Section 4's ``NukeContext``. ``read_node_versions`` is each Read at the script's
        top and the file it names, as its knob has it; ``write_node`` the first Write by name,
        empty where there is none; ``expected_aovs`` the layers the last ``expected_aovs``
        rule was asked for."""
        listed = script.nodes()
        reads = [name for name, kind in listed if kind == "Read" and script.NAME.fullmatch(name)]
        writes = [name for name, kind in listed if kind == "Write"]
        context: dict[str, Any] = {
            "kind": "nuke",
            "nk_dirty": self._dirty,
            "read_node_versions": {name: script.get(name, "file") for name in reads[:MAX_LISTED]},
            "expected_aovs": list(self._expected_aovs),
            "write_node": writes[0] if writes else "",
        }
        if self._slapcomp is not None:
            context["slapcomp_uri"] = self._slapcomp
        return context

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
            if any(isinstance(op, ExportOp | CookOrRenderOp) for op in params.ops):
                self.dcc.report(0, 0, "render")

        # The batch is atomic. Nuke's undo is off in terminal mode and is not leant on
        # (ADR-044), so the script before the batch is saved to a copy: a batch that fails, or
        # a dry run, opens it again, and a batch that succeeds keeps it as its automatic
        # checkpoint.
        before = {"file": self._copy(), "dirty": self._dirty}
        kept = False
        batch = FileBatch(dry_run=dry_run, jail=self.jail)
        notes: list[str] = []
        outputs: list[dict[str, Any]] = []
        previews: list[tuple[str, Path]] = []
        self._changed = False
        try:
            try:
                for index, op in enumerate(params.ops):
                    note, output = self._apply(batch, previews, op, index)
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
                for _, folder in previews:
                    shutil.rmtree(folder, ignore_errors=True)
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
                # The copy is the script before this call, so this call's own result is among
                # those a rollback to it forgets.
                self._checkpoints.push(before, ctx, explicit=False)
                kept = True
            self._written |= batch.written
            self._keep_previews(previews, outputs)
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

    def _keep_previews(
        self, previews: list[tuple[str, Path]], outputs: list[dict[str, Any]]
    ) -> None:
        """The batch's previews are now each Write's newest: the one it had before goes,
        an earlier one of this batch among them."""
        for name, folder in previews:
            older = self._previews.get(name)
            if older is not None and older != folder:
                shutil.rmtree(older, ignore_errors=True)
            self._previews[name] = folder
        shown = [output["preview_uri"] for output in outputs if "preview_uri" in output]
        if shown:
            self._slapcomp = shown[-1]

    def _put_back(self, before: dict[str, Any], ctx: CallContext) -> None:
        """The script as the copy has it, after a batch that failed or only tried."""
        if not self._changed:
            return
        try:
            self._load(self._scratch / before["file"], self._root_name)
        except RuntimeError:
            # The script is half changed and its copy cannot be opened: only the supervisor's
            # respawn gets back to a checkpoint. The server answers this call, then ends the
            # process (6.9).
            log.exception("could not put the script back after a failed batch")
            ctx.abandoned = True
        self._changed = False

    def _apply(
        self, batch: FileBatch, previews: list[tuple[str, Path]], op: Any, index: int
    ) -> tuple[str, dict[str, Any] | None]:
        if isinstance(op, SetParamOp):
            name = self._node(op.target, op_index=index)
            self._set(name, op.target, op.param, op.value, index)
            return f"set {op.target} {op.param}", None
        if isinstance(op, CreateNodeOp):
            return self._create(op, index), None
        if isinstance(op, DeleteNodeOp):
            return self._delete(op, index), None
        if isinstance(op, ConnectOp):
            return self._connect(op, index), None
        if isinstance(op, CookOrRenderOp):
            return self._preview(batch, previews, op, index)
        if isinstance(op, ExportOp):
            return self._export(batch, op, index)
        # add_sublayer, replace_sublayer, queue_workflow, free_vram: no meaning in a Nuke
        # script (ADR-032: refused, not passed over).
        raise RpcError(ErrorCode.DCC_SCENE_ERROR, "UNSUPPORTED_OP", op=op.op, op_index=index)

    def _set(self, name: str, target: str, param: str, value: Any, index: int) -> None:
        refused = {"target": target, "param": param, "op_index": index}
        if not script.has_knob(name, param):
            raise RpcError(ErrorCode.DCC_SCENE_ERROR, "PARAM_NOT_FOUND", **refused)
        if name == ROOT and param == "name":
            # The script's name is the workfile: the worker holds it there.
            raise RpcError(ErrorCode.DCC_SCENE_ERROR, "PARAM_READ_ONLY", **refused)
        kind = script.knob_class(name, param)
        try:
            text = knobs.to_text(kind, value)
        except knobs.BadValue as error:
            raise RpcError(
                ErrorCode.DCC_SCENE_ERROR, "PARAM_TYPE_MISMATCH", expected=error.expected, **refused
            ) from None
        except knobs.Unsupported as error:
            raise RpcError(
                ErrorCode.DCC_SCENE_ERROR, "UNSUPPORTED_PARAM_TYPE", reason=str(error), **refused
            ) from None
        renamed = name
        if param == "name":
            # Nuke would take a name that is taken and leave two nodes answering to it, and
            # warn of a dot or a leading digit and take those too (measured).
            if not script.NAME.fullmatch(text):
                raise RpcError(
                    ErrorCode.DCC_SCENE_ERROR, "PARAM_TYPE_MISMATCH",
                    expected="a name of letters, digits and _ that starts with no digit", **refused,
                )  # fmt: skip
            renamed = ".".join([*name.split(".")[:-1], text])
            if renamed != name and (script.taken(renamed) or renamed == ROOT):
                raise RpcError(ErrorCode.DCC_SCENE_ERROR, "NODE_EXISTS", **refused)
        if kind == knobs.FILE and text:
            # A file the script is told to read or write: an absolute host path in the jail
            # (6.6), not one relative to wherever Nuke was started.
            self.jail.check_read(text, **refused)
        self._changed = True
        try:
            script.put(name, param, text)
            held = script.get(renamed, param)
        except RuntimeError as error:  # an item an enumeration does not have, too many numbers
            raise RpcError(
                ErrorCode.DCC_SCENE_ERROR, "PARAM_TYPE_MISMATCH", reason=_reason(error), **refused
            ) from None
        if not knobs.same(kind, text, held):
            # Nuke took the text and holds something else: a layer it does not know is
            # "none", a format it does not know leaves the old one. The batch is put back.
            raise RpcError(
                ErrorCode.DCC_SCENE_ERROR, "PARAM_TYPE_MISMATCH",
                reason=f"Nuke holds {held[:80]!r} after it was set", **refused,
            )  # fmt: skip

    def _create(self, op: CreateNodeOp, index: int) -> str:
        refused = {"target": op.parent, "name": op.name, "op_index": index}
        if self._node(op.parent, op_index=index) != ROOT:
            # A node is made where Nuke's commands stand, which is the script's top.
            raise RpcError(
                ErrorCode.DCC_SCENE_ERROR, "UNSUPPORTED_TARGET",
                reason="a node is made at the script's top: the parent is /", **refused,
            )  # fmt: skip
        unsupported = {"node_type": op.node_type, **refused}
        if not script.CLASS.fullmatch(op.node_type) or op.node_type in REFUSED_CLASSES:
            raise RpcError(ErrorCode.DCC_SCENE_ERROR, "UNSUPPORTED_NODE_TYPE", **unsupported)
        if not script.NAME.fullmatch(op.name) or op.name == ROOT:
            raise RpcError(ErrorCode.DCC_SCENE_ERROR, "INVALID_PATH", **refused)
        if script.taken(op.name):
            # Nuke would number the name (Blur1 for a second Blur) without a word, and a
            # node named as a knob of the script is (fps) could not be found by name.
            raise RpcError(ErrorCode.DCC_SCENE_ERROR, "NODE_EXISTS", **refused)
        self._changed = True
        try:
            script.create(op.node_type, op.name)
        except RuntimeError as error:  # "<class>: Unknown command"
            raise RpcError(
                ErrorCode.DCC_SCENE_ERROR, "UNSUPPORTED_NODE_TYPE", reason=_reason(error),
                **unsupported,
            ) from None  # fmt: skip
        if not script.exists(op.name):
            # The command ran and made no node of that name at the top. The batch is put back.
            raise RpcError(
                ErrorCode.DCC_SCENE_ERROR, "UNSUPPORTED_NODE_TYPE",
                reason="Nuke made no node of that name", **unsupported,
            )  # fmt: skip
        name = op.name
        for param, value in (op.params or {}).items():
            self._set(name, name, param, value, index)
            if param == "name":  # the params after it are the renamed node's
                name = value
        return f"create {op.node_type} {op.name}"

    def _delete(self, op: DeleteNodeOp, index: int) -> str:
        name = self._node(op.target, op_index=index)
        if name == ROOT:
            raise RpcError(
                ErrorCode.DCC_SCENE_ERROR, "UNSUPPORTED_TARGET", target=op.target, op_index=index
            )
        self._changed = True
        try:
            script.delete(name)
        except RuntimeError as error:
            raise RpcError(
                ErrorCode.DCC_SCENE_ERROR, "DELETE_FAILED", reason=_reason(error),
                target=op.target, op_index=index,
            ) from None  # fmt: skip
        return f"delete {op.target}"

    def _connect(self, op: ConnectOp, index: int) -> str:
        refused = {"from": op.from_, "to": op.to, "op_index": index}
        source = self._node(op.from_, op_index=index)
        to = self._node(op.to, op_index=index)
        if ROOT in (source, to):
            raise RpcError(ErrorCode.DCC_SCENE_ERROR, "UNSUPPORTED_TARGET", **refused)
        if op.from_output != 0:
            raise RpcError(
                ErrorCode.DCC_SCENE_ERROR, "INVALID_CONNECTION",
                reason="a Nuke node has one output: from_output is 0", **refused,
            )  # fmt: skip
        self._changed = True
        try:
            script.connect(to, op.to_input, source)
        except RuntimeError as error:  # no such input, a loop, another group's node
            raise RpcError(
                ErrorCode.DCC_SCENE_ERROR, "INVALID_CONNECTION", reason=_reason(error), **refused
            ) from None
        return f"connect {op.from_} -> {op.to}[{op.to_input}]"

    # --- renders ---

    def _span(
        self,
        frame_range: Any,
        detail: str,
        refused: dict[str, Any],
        *,
        most: int = MAX_RENDER_FRAMES,
    ) -> tuple[int, int]:
        """The frames to render: the op's, else the script's own range. Every range that
        reaches ``nuke.execute`` comes from here, so here is where one Nuke cannot count to, or
        would only list at a cost, is refused: ``most`` is the longest the caller takes."""
        try:
            first, last = frame_range if frame_range is not None else script.frame_range()
        except ValueError:  # an expression in the script's range that gives no number
            raise RpcError(
                ErrorCode.DCC_SCENE_ERROR, detail,
                reason="the script's frame range cannot be read: give a frame_range", **refused,
            ) from None  # fmt: skip
        if not (-FRAME_LIMIT <= first < FRAME_LIMIT and -FRAME_LIMIT <= last < FRAME_LIMIT):
            raise RpcError(
                ErrorCode.DCC_SCENE_ERROR, detail,
                reason="a frame number Nuke does not count to", **refused,
            )  # fmt: skip
        if first > last:
            raise RpcError(
                ErrorCode.DCC_SCENE_ERROR, detail,
                reason="a frame range that ends before it starts", **refused,
            )  # fmt: skip
        if last - first >= most:
            what = "export" if detail == "EXPORT_FAILED" else "render"
            raise RpcError(
                ErrorCode.DCC_SCENE_ERROR, detail,
                reason=f"more than {most} frames in one {what}", **refused,
            )  # fmt: skip
        return int(first), int(last)

    def _execute(
        self, name: str, file: str, span: tuple[int, int], detail: str, refused: dict[str, Any]
    ) -> None:
        """Render the Write to ``file`` and leave its own ``file`` as it was. A render writes
        each frame under the name the knob gives it (measured), so the knob is what moves."""
        if _runs_as_tcl(file):
            raise RpcError(
                ErrorCode.DCC_SCENE_ERROR, detail,
                reason="a [ or a $ in the path, which Nuke would run as TCL", **refused,
            )  # fmt: skip
        kept = script.get(name, "file")
        try:
            script.put(name, "file", file)
            script.execute(name, *span)
        except (RuntimeError, ValueError, OverflowError) as error:
            # Nuke's own sentence: no channels to write, a Read's file that is not there, a
            # format Indie does not render.
            raise RpcError(
                ErrorCode.DCC_SCENE_ERROR, detail, reason=_reason(error), **refused
            ) from None
        finally:
            script.put(name, "file", kept)

    def _preview(
        self, batch: FileBatch, previews: list[tuple[str, Path]], op: CookOrRenderOp, index: int
    ) -> tuple[str, dict[str, Any] | None]:
        """The slapcomp preview: a Write rendered into the scratch dir, never to the path its
        own ``file`` names. It is no export: the answer has a ``preview_uri`` and no
        ``artifact_uri``."""
        refused = {"target": op.target, "op_index": index}
        name = self._write(op.target, index)
        span = self._span(op.frame_range, "RENDER_FAILED", refused)
        # Nuke goes by the Write's file_type where it is set, whatever its file is called.
        kind = script.get(name, "file_type").strip() or frames.suffix(script.get(name, "file"))
        if not _FILE_TYPE.fullmatch(kind):
            kind = "exr"
        note = f"render {op.target} {span[0]}-{span[1]} (preview)"
        if batch.dry_run:
            return note, None
        leaf = name.replace(".", "_")
        folder = self._scratch / PREVIEWS / f"{leaf}_{uuid.uuid4().hex[:8]}"
        file = folder / (f"{leaf}.{kind}" if kind in MOVIES else f"{leaf}.%04d.{kind}")
        try:
            folder.mkdir(parents=True)
        except OSError as error:
            raise RpcError(
                ErrorCode.DCC_SCENE_ERROR, "RENDER_FAILED", reason=type(error).__name__, **refused
            ) from None
        previews.append((name, folder))
        self._execute(name, file.as_posix(), span, "RENDER_FAILED", refused)
        if not os.path.isfile(frames.expand(file.as_posix(), span[0])):
            raise RpcError(
                ErrorCode.DCC_SCENE_ERROR, "RENDER_FAILED", reason="Nuke wrote no file", **refused
            )
        return note, {
            "target": op.target,
            "preview_uri": file.as_posix(),
            "frame_range": list(span),
            "preview": True,
        }

    def _export(
        self, batch: FileBatch, op: ExportOp, index: int
    ) -> tuple[str, dict[str, Any] | None]:
        """A Write rendered to ``output_uri``, a new path: one file, or with a frame token in
        the name (``####`` or ``%04d``) one file a frame. The Write is pointed at the batch's
        temporary names, and the batch moves them into place together."""
        refused = {"target": op.target, "op_index": index}
        name = self._write(op.target, index)
        sent = op.output_uri.replace("\\", "/")
        kind = frames.suffix(sent)
        own = script.get(name, "file_type").strip()
        if not kind or (own and TYPE_ALIASES.get(own, own) != TYPE_ALIASES.get(kind, kind)):
            # Nuke goes by the Write's file_type where it is set, whatever the name ends in:
            # an .exr name would hold a movie.
            raise RpcError(
                ErrorCode.DCC_SCENE_ERROR, "UNSUPPORTED_EXPORT_FORMAT",
                reason=f"the Write's file_type is {own or 'not set'}", **refused,
            )  # fmt: skip
        many = frames.has_token(sent)
        most = MAX_EXPORT_FRAMES if many else MAX_RENDER_FRAMES
        span = self._span(op.frame_range, "EXPORT_FAILED", refused, most=most)
        # One name a frame only where the name has a token: the cap above bounds this list.
        finals = (
            [frames.expand(sent, frame) for frame in range(span[0], span[1] + 1)]
            if many
            else [sent]
        )
        # Each frame against what was written before this op: the frames of one export share
        # a version folder, and are no reason to refuse each other.
        earlier = self._written | batch.written
        batch.written.update(
            self.jail.check_write(final, also_written=earlier, op_index=index) for final in finals
        )
        note = f"export {op.target} -> {Path(sent).name}"
        if batch.dry_run:
            return note, None
        try:
            partials = [batch.partial(Path(final), index, final) for final in finals]
        except OSError as error:
            raise RpcError(
                ErrorCode.DCC_SCENE_ERROR, "EXPORT_FAILED", reason=_reason(error), **refused
            ) from None
        file = partials[0].as_posix()
        if many:
            # The one name with a token that gives every frame its temporary name: the
            # batch's name for the first frame, with that frame's number made the token again.
            first = Path(finals[0]).stem
            token = Path(frames.printf(sent)).stem
            head, start, tail = partials[0].name.partition(first)
            file = partials[0].with_name(head + token + tail).as_posix()
            if start != first or any(
                frames.expand(file, frame) != partial.as_posix()
                for frame, partial in zip(range(span[0], span[1] + 1), partials, strict=True)
            ):
                raise RpcError(
                    ErrorCode.DCC_SCENE_ERROR, "EXPORT_FAILED",
                    reason="no one name gives each frame its temporary file", **refused,
                )  # fmt: skip
        self._execute(name, file, span, "EXPORT_FAILED", refused)
        if not all(partial.is_file() for partial in partials):
            raise RpcError(
                ErrorCode.DCC_SCENE_ERROR, "EXPORT_FAILED",
                reason="Nuke did not write every file", **refused,
            )  # fmt: skip
        return note, {"artifact_uri": op.output_uri, "frame_range": list(span)}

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
        expected = params.expected or {}
        issues = rules.check(params.rules, expected)
        if "expected_aovs" in params.rules:
            self._expected_aovs = list(dict.fromkeys(expected["expected_aovs"]))[:MAX_LISTED]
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
        # Nuke clears the script before it reads the copy: the script as it is now is saved
        # first, and opened again should the checkpoint's copy not open.
        now = self._copy()
        try:
            try:
                self._load(self._scratch / checkpoint.snapshot["file"], self._root_name)
            except RuntimeError as error:
                self._back_to(now, ctx)
                raise RpcError(
                    ErrorCode.ROLLBACK_FAILED,
                    "CHECKPOINT_CORRUPT",
                    checkpoint_ref=checkpoint.ref,
                    reason=_reason(error, file=str(self._scratch / checkpoint.snapshot["file"])),
                ) from None
        finally:
            with contextlib.suppress(OSError):
                (self._scratch / now).unlink(missing_ok=True)
        self._dirty = checkpoint.snapshot["dirty"]
        # A preview is a picture of the script it was rendered from, which may be one this
        # rollback has just undone: the context names none until the next is rendered.
        self._slapcomp = None
        self._checkpoints.drop_after(checkpoint)
        ctx.restore_results(checkpoint.results)
        return SceneCheckpointResult(checkpoint_ref=checkpoint.ref, restored=True, workfile=workfile)
