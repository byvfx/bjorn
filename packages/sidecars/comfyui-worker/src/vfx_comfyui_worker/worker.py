"""The ComfyUI sidecar (spec section 6.12, ADR-041): a worker of its own on
``vfx_sidecar_common`` that drives a ComfyUI of its own over HTTP and its WebSocket.

The workfile is an API-format workflow, read by ``scene.open`` and never written. The open
graph is the worker's, in memory: an edit changes a copy of the session's state and the copy
replaces it when the whole batch has gone through, so a failed, cancelled or timed-out batch
leaves the state as it was. A run (``queue_workflow``) sends the graph to ComfyUI and keeps
what it made in the state. That state is the checkpoint snapshot (``comfy_workflow_json``):
the graph, the inputs the session set, and the last run with everything a rerun needs. The
stack is written to ``comfyui-checkpoints.json`` in ``--scratch-dir`` when a call commits.

Nothing here blocks the server's loop on ComfyUI: every call to it is awaited, so a ping is
answered while a run goes on, and a cancel interrupts the prompt in ComfyUI and leaves the
worker up (no ``DccThread``: there is no DCC call that cannot be stopped).
"""

from __future__ import annotations

import asyncio
import contextlib
import copy
import json
import math
import os
import re
import shutil
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass, field, replace
from importlib import metadata
from pathlib import Path
from typing import Any

from vfx_contracts.rpc_protocol import (
    ConnectOp,
    CreateNodeOp,
    DeleteNodeOp,
    ExportOp,
    FreeVramOp,
    QueueWorkflowOp,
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
    ErrorCode,
    FileBatch,
    RpcError,
    SidecarConfig,
    SidecarWorker,
    utc_now,
)

from . import colour, rules
from .client import ComfyClient, ComfyGone, ExecutionFailed, HistoryMissing, PromptRefused, RunEnded
from .graph import (
    MAX_SAFE_INTEGER,
    Graph,
    Template,
    check_value,
    choices,
    cloud_nodes,
    derive_seed,
    input_spec,
    is_cloud_class,
    is_link,
    missing_dependencies,
    models_of,
    parse_graph,
    read_json,
    split_input,
    without_nodes,
)
from .models import ModelFiles, file_sha256
from .process import ComfyOptions, ComfyProcess, ComfyWontStart

__all__ = ["CHECKPOINT_FILE", "ComfyUiWorker", "State"]

CHECKPOINT_FILE = "comfyui-checkpoints.json"
DEFAULT_INSPECT_LIMIT = 100
MAX_SUMMARY_OPS = 20
MAX_ISSUES = 100
MAX_CHOICES = 50
"""An editable combo lists this many of its choices to an agent, then counts the rest."""
MAX_PROBLEMS = 20
CONTEXT_STATS_TIMEOUT_S = 1.0
"""The ``/system_stats`` read of ``dcc_context``: it answered in 49 ms measured, and the read
of the context must stay cheap (ADR-034)."""
ITEM_FIELDS = ("class_type", "title", "editable", "inputs")
DEFAULT_FIELDS = ("class_type", "title", "editable")
COLOUR_CONTEXT_FIELDS = ("ocio_config_uri", "ocio_config_hash", "input_colorspace", "output_colorspace")
"""What of a run's colour record ``ComfyUiContext`` carries (section 4)."""
FRAME_PADDING = "####"


@dataclass(frozen=True)
class State:
    """The session's state in the open workflow, and a checkpoint's snapshot: the graph as
    it stands, the inputs the session set (a seed among them is never derived), and the last
    run. Never changed in place: an edit makes a new one."""

    graph: Graph
    set_inputs: frozenset[str] = frozenset()
    run: dict[str, Any] | None = None

    def draft(self) -> State:
        return State(copy.deepcopy(self.graph), self.set_inputs, self.run)

    def to_json(self) -> dict[str, Any]:
        return {"graph": self.graph, "set_inputs": sorted(self.set_inputs), "run": self.run}

    @classmethod
    def from_json(cls, data: Any) -> State:
        """A snapshot read back from the checkpoint file, refused unless a rollback could
        restore it."""
        if not (isinstance(data, dict) and set(data) == {"graph", "set_inputs", "run"}):
            raise TypeError("a checkpoint snapshot is not a graph, its set inputs and a run")
        try:
            graph = parse_graph(data["graph"], "checkpoint")
        except RpcError as error:
            raise ValueError(f"a checkpoint's graph is not a workflow: {error}") from None
        names = data["set_inputs"]
        if not (isinstance(names, list) and all(isinstance(name, str) for name in names)):
            raise TypeError("a checkpoint's set inputs are not a list of names")
        run = data["run"]
        if run is not None and not (
            isinstance(run, dict)
            and isinstance(run.get("outputs"), list)
            and all(isinstance(o, dict) and isinstance(o.get("uri"), str) for o in run["outputs"])
        ):
            raise TypeError("a checkpoint's run is not a run")
        return cls(graph, frozenset(names), run)


@dataclass
class _Scene:
    workfile: str
    """As the request named it: what answers carry."""
    path: Path
    """As the jail resolved it: what other paths are compared with."""
    template: Template
    read_only: bool
    opened: State
    state: State
    plan: colour.ColourPlan
    """What the colour boundary does for this workflow, its spaces checked at open."""


@dataclass
class _Batch:
    """One ``scene.mutate`` on its way: the state it changes and the files it writes."""

    scene: _Scene
    draft: State
    files: FileBatch
    ctx: CallContext
    dry_run: bool
    notes: list[str] = field(default_factory=list)


ROOT_OR_NODE = "/ or nodes/<id>"
"""What a refused path names where ``/`` is a target too."""


def _node_id(target: str, expected: str = "nodes/<id>", **data: Any) -> str:
    """``nodes/<id>``, or ``/nodes/<id>``: the other workers' paths start at ``/``, and a model
    on the first live run (12-14) wrote this one so too, refused three times. ``expected`` is
    what a refusal names: ``/`` too where the caller takes it (inspect, export)."""
    path = target[1:] if target.startswith("/nodes/") else target
    if not path.startswith("nodes/") or not path[len("nodes/"):]:
        raise RpcError(ErrorCode.DCC_SCENE_ERROR, "INVALID_PATH", target=target, expected=expected, **data)
    return path[len("nodes/"):]


def _first_line(text: str, limit: int = 300) -> str:
    line = next((line.strip() for line in text.splitlines() if line.strip()), "")
    return line[:limit]


def _sort_key(node_id: str) -> tuple[int, int, str]:
    # isdecimal, not isdigit: "²" is a digit that int() refuses.
    return (0, int(node_id), "") if node_id.isdecimal() else (1, 0, node_id)


class ComfyUiWorker(SidecarWorker):
    def __init__(
        self,
        config: SidecarConfig,
        options: ComfyOptions,
        *,
        ocio_config: str | None = None,
        clock: Callable[[], str] = utc_now,
    ) -> None:
        super().__init__(config)
        self.ocio_config = colour.config_uri(ocio_config)
        """The show's OCIO config (``--ocio-config``, else ``$OCIO``): a file or ``ocio://``."""
        try:
            self.version = metadata.version("vfx-comfyui-worker")
        except metadata.PackageNotFoundError:
            pass
        self.options = options
        self.comfy = ComfyProcess(options)
        self.models = ModelFiles(options.main.parent, options.models_config, config.scratch_dir)
        self._scene: _Scene | None = None
        self._checkpoints = CheckpointStack(
            Path(config.scratch_dir) / CHECKPOINT_FILE,
            prefix=f"chk_{config.dcc}_{config.shot}",
            decode=State.from_json,
            encode=State.to_json,
            clock=clock,
        )
        self._written: set[Path] = set()
        """The paths exports have written, as the jail resolved them (write-once, 6.6)."""
        self._active_prompt: str | None = None
        self._loaded_models: list[str] = []
        self._vram: tuple[int, int] | None = None

    async def startup(self) -> None:
        self.comfy.start()
        if self.config.workfile:
            try:
                await self._open(self.config.workfile, read_only=False, reset=False)
            except RpcError as error:
                await self.comfy.stop()
                raise RuntimeError(f"--workfile cannot be opened: {error}") from None

    def closed(self) -> None:
        self.comfy.close_now()

    def committed(self) -> None:
        self._checkpoints.save()

    def vram_mb(self) -> tuple[int, int] | None:
        return self._vram

    # --- talking to ComfyUI ---

    @contextlib.asynccontextmanager
    async def _comfy(self, **data: Any) -> AsyncIterator[None]:
        """Around every call to ComfyUI: one that finds it gone answers ``COMFYUI_EXITED``,
        and the watcher starts another (6.12)."""
        try:
            yield
        except ComfyWontStart as error:
            raise RpcError(
                ErrorCode.DCC_SCENE_ERROR,
                "COMFYUI_WONT_START",
                starts=error.starts,
                **({"exit_code": error.exit_code} if error.exit_code is not None else {}),
                **data,
            ) from None
        except ComfyGone as error:
            self.comfy.gone()
            raise RpcError(
                ErrorCode.DCC_SCENE_ERROR, "COMFYUI_EXITED", reason=str(error), **data
            ) from None

    async def _client(self, **data: Any) -> ComfyClient:
        async with self._comfy(**data):
            return await self.comfy.ready()

    async def _object_info(self, *, fresh: bool = False) -> dict[str, Any]:
        """``/object_info``, kept per ComfyUI process. ``fresh`` reads it again: ComfyUI lists
        its model folders again for each prompt, so a model added since is in a fresh one."""
        client = await self._client()
        if fresh:
            client.forget()
        async with self._comfy():
            return await client.object_info()

    async def _stats(self, timeout: float | None = None) -> dict[str, Any] | None:
        """``/system_stats``, keeping the GPU's free and total MB for ``worker.ping``."""
        client = self.comfy.client
        if client is None or not self.comfy.is_ready:
            return None
        try:
            stats = await asyncio.wait_for(client.system_stats(), timeout)
        except (ComfyGone, TimeoutError):
            return None
        devices = stats.get("devices") or []
        if devices and isinstance(devices[0], dict):
            free, total = devices[0].get("vram_free"), devices[0].get("vram_total")
            if type(free) is int and type(total) is int and total > 0:
                self._vram = (free // 2**20, total // 2**20)
        return stats

    # --- scene.open ---

    async def scene_open(self, params: SceneOpenParams, ctx: CallContext) -> SceneOpenResult:
        await self._open(
            params.workfile,
            read_only=bool(params.read_only),
            reset=bool(params.reset_checkpoints),
        )
        return SceneOpenResult(
            workfile=params.workfile,
            loaded=True,
            dcc=self.config.dcc,
            active_checkpoint_ref=self._checkpoints.active_ref,
        )

    async def _open(self, workfile: str, *, read_only: bool, reset: bool) -> None:
        """Open or reload ``workfile``. A refusal leaves the scene that was open as it was."""
        path = self.jail.check_read(workfile)
        if not path.is_file():
            raise RpcError(ErrorCode.DCC_SCENE_ERROR, "WORKFILE_NOT_FOUND", workfile=workfile)
        try:
            document = read_json(path)
        except (OSError, ValueError, RecursionError):
            raise RpcError(
                ErrorCode.DCC_SCENE_ERROR, "WORKFILE_UNREADABLE", workfile=workfile
            ) from None
        graph = parse_graph(document, workfile)
        template = Template.beside(path, graph, workfile)
        object_info = await self._object_info()
        self._refuse_cloud(graph, object_info, path)
        object_info = await self._known(graph, object_info)
        self._refuse_missing(graph, object_info)
        self._check_template(template, graph, object_info, workfile, path)
        plan = await asyncio.to_thread(colour.plan, template, self._load_ocio, workfile=workfile)
        # By the file, not by how the request spelt it.
        self._checkpoints.opened(str(path), reset=reset)
        state = State(graph)
        self._scene = _Scene(workfile, path, template, read_only, opened=state, state=state, plan=plan)

    def _load_ocio(self) -> colour.OcioConfig | None:
        """Read again at every open: a show's config edited since is the one a run uses."""
        return colour.OcioConfig.load(self.ocio_config) if self.ocio_config else None

    def _refuse_cloud(self, graph: Graph, object_info: dict[str, Any], workfile: Path) -> None:
        """No node that sends work off the machine (6.12): refused, and a copy without them
        written for a person to fix, which the harness never runs itself."""
        found = cloud_nodes(graph, object_info)
        if not found:
            return
        copy_path = Path(self.config.scratch_dir) / f"{workfile.stem}.cloud_free.json"
        cleaned = without_nodes(graph, {entry["node_id"] for entry in found})
        copy_path.parent.mkdir(parents=True, exist_ok=True)
        partial = copy_path.with_name(copy_path.name + ".tmp")
        partial.write_text(json.dumps(cleaned, indent=2), encoding="utf-8")
        os.replace(partial, copy_path)
        raise RpcError(
            ErrorCode.DCC_SCENE_ERROR,
            "CLOUD_NODE_REFUSED",
            removed=found,
            cloud_free_uri=copy_path.as_posix(),
        )

    async def _known(self, graph: Graph, object_info: dict[str, Any]) -> dict[str, Any]:
        """``object_info``, read again once if it lacks something ``graph`` needs, before
        anything is refused for it."""
        if missing_dependencies(graph, object_info):
            return await self._object_info(fresh=True)
        return object_info

    @staticmethod
    def _refuse_missing(graph: Graph, object_info: dict[str, Any], **data: Any) -> None:
        missing = missing_dependencies(graph, object_info)
        if missing:
            detail = "MODEL_MISSING" if all("model" in m for m in missing) else "NODE_CLASS_MISSING"
            raise RpcError(
                ErrorCode.DEPENDENCY_MISSING, detail, missing=missing[:MAX_PROBLEMS], **data
            )

    @staticmethod
    def _check_template(
        template: Template, graph: Graph, object_info: dict[str, Any], sent: str, path: Path
    ) -> None:
        """Every input the list names is one its node's class has."""
        for name in sorted(template.editable | set(template.seeds)):
            node_id, input_name = split_input(name)
            node = graph[node_id]
            spec = input_spec(object_info[node["class_type"]], input_name, node["inputs"])
            if spec is None:
                raise RpcError(
                    ErrorCode.DCC_SCENE_ERROR,
                    "TEMPLATE_LIST_INVALID",
                    workfile=sent,
                    list=path.with_name(path.stem + ".bjorn.json").name,
                    reason=f"{name!r} is no input of {node['class_type']}",
                )

    def _require_scene(self) -> _Scene:
        if self._scene is None:
            raise RpcError(ErrorCode.DCC_SCENE_ERROR, "NO_SCENE_OPEN")
        return self._scene

    # --- scene.inspect ---

    async def scene_inspect(
        self, params: SceneInspectParams, ctx: CallContext
    ) -> SceneInspectResult:
        scene = self._require_scene()
        dirty = scene.state.graph != scene.opened.graph
        if params.target == "/" and params.fields == ["dcc_context"]:
            # The host's read of PiDccAppState.dcc_context after every mutation (ADR-034).
            return SceneInspectResult(
                workfile=scene.workfile,
                dirty=dirty,
                truncated=False,
                total_matched=1,
                items=[{"dcc_context": await self._dcc_context(scene)}],
            )
        graph = scene.state.graph
        if params.target == "/":
            listed = sorted(graph, key=_sort_key)
            if not scene.template.allow_graph_edits:
                # The inputs an agent may set, not the graph's every node (6.12).
                listed = [n for n in listed if any(split_input(e)[0] == n for e in scene.template.editable)]
        else:
            node_id = _node_id(params.target, ROOT_OR_NODE)
            if node_id not in graph:
                raise RpcError(ErrorCode.DCC_SCENE_ERROR, "NODE_NOT_FOUND", target=params.target)
            listed = [node_id]
        if params.query:
            listed = [n for n in listed if graph[n]["class_type"] == params.query]
        keep = DEFAULT_FIELDS if params.fields is None else [f for f in ITEM_FIELDS if f in params.fields]
        object_info = await self._object_info() if "editable" in keep else {}
        limit = params.limit or DEFAULT_INSPECT_LIMIT
        items = [self._item(scene, n, keep, object_info) for n in listed[:limit]]
        return SceneInspectResult(
            workfile=scene.workfile,
            dirty=dirty,
            truncated=len(listed) > limit,
            total_matched=len(listed),
            items=items,
        )

    @staticmethod
    def _item(
        scene: _Scene, node_id: str, keep: Any, object_info: dict[str, Any]
    ) -> dict[str, Any]:
        node = scene.state.graph[node_id]
        item: dict[str, Any] = {"path": f"nodes/{node_id}"}
        if "class_type" in keep:
            item["class_type"] = node["class_type"]
        if "title" in keep:
            title = (node.get("_meta") or {}).get("title")
            if isinstance(title, str):
                item["title"] = title
        if "editable" in keep:
            info = object_info.get(node["class_type"]) or {}
            editable: dict[str, Any] = {}
            for name in sorted(scene.template.editable):
                owner, input_name = split_input(name)
                if owner != node_id:
                    continue
                spec = input_spec(info, input_name, node["inputs"])
                editable[input_name] = _describe(spec, node["inputs"].get(input_name))
                if name in scene.template.seeds:
                    editable[input_name]["seed"] = True
            item["editable"] = editable
        if "inputs" in keep:
            item["inputs"] = node["inputs"]
        return item

    async def _dcc_context(self, scene: _Scene) -> dict[str, Any]:
        """``ComfyUiContext`` of section 4, from the worker's own record and ``/system_stats``,
        never by running anything (ADR-034)."""
        await self._stats(CONTEXT_STATS_TIMEOUT_S)
        run = scene.state.run or {}
        context: dict[str, Any] = {
            "kind": "comfyui",
            "backend_mode": "local",
            "server_url": self.comfy.server_url,
            "workflow_template_uri": scene.workfile,
            "loaded_models": list(self._loaded_models),
            "last_output_uris": [output["uri"] for output in run.get("outputs", [])],
            "auto_free_vram": False,
        }
        if self._active_prompt is not None:
            context["active_prompt_id"] = self._active_prompt
        if self._vram is not None:
            context["vram_free_mb"] = self._vram[0]
        seeds = [s["value"] for s in run.get("seeds", []) if type(s.get("value")) is int]
        if seeds:
            context["last_seed"] = seeds[0]
        for key, value in (run.get("colour") or {}).items():
            if key in COLOUR_CONTEXT_FIELDS and value is not None:
                context[key] = value
        return context

    # --- scene.mutate ---

    async def scene_mutate(self, params: SceneMutateParams, ctx: CallContext) -> SceneMutateResult:
        scene = self._require_scene()
        dry_run = bool(params.dry_run)
        auto_checkpoint = params.auto_checkpoint is not False
        if not dry_run:
            if scene.read_only:
                raise RpcError(ErrorCode.DCC_SCENE_ERROR, "READ_ONLY")
            if not auto_checkpoint and not self._checkpoints.items:
                # Section 1: no mutation without a rollback checkpoint behind it.
                raise RpcError(ErrorCode.DCC_SCENE_ERROR, "CHECKPOINT_REQUIRED")
        before = scene.state
        batch = _Batch(scene, before.draft(), FileBatch(dry_run=dry_run, jail=self.jail), ctx, dry_run)
        outputs: list[dict[str, Any]] = []
        try:
            for index, op in enumerate(params.ops):
                output = await self._apply(batch, op, index)
                if output is not None:
                    outputs.append({"op_index": index, "op": op.op, **output})
            if not dry_run:
                try:
                    batch.files.commit()
                except OSError as error:
                    raise RpcError(
                        ErrorCode.DCC_SCENE_ERROR, "EXPORT_FAILED", reason=type(error).__name__
                    ) from None
        except BaseException:
            batch.files.discard()
            raise
        summary = "; ".join(batch.notes[:MAX_SUMMARY_OPS])
        if len(batch.notes) > MAX_SUMMARY_OPS:
            summary += f"; and {len(batch.notes) - MAX_SUMMARY_OPS} more"
        if dry_run:
            return SceneMutateResult(
                applied_ops=0,
                checkpoint_ref=self._checkpoints.active_ref,
                diff_summary=f"dry run: {summary}",
                outputs=[],
            )
        if auto_checkpoint:
            # The state before this call, so this call's own result is among those a
            # rollback to it forgets.
            self._checkpoints.push(before, ctx, explicit=False)
        scene.state = batch.draft
        self._written |= batch.files.written
        return SceneMutateResult(
            applied_ops=len(params.ops),
            checkpoint_ref=self._checkpoints.active_ref,
            diff_summary=summary,
            outputs=outputs,
        )

    async def _apply(self, batch: _Batch, op: Any, index: int) -> dict[str, Any] | None:
        """Apply one op to the batch's draft: an output for the result, or ``None``."""
        if isinstance(op, SetParamOp):
            node_id = _node_id(op.target, op_index=index)
            await self._set_checked(batch, node_id, op.param, op.value, index)
            batch.notes.append(f"set {node_id}.{op.param}")
            return None
        if isinstance(op, CreateNodeOp | DeleteNodeOp | ConnectOp):
            if not batch.scene.template.allow_graph_edits:
                raise RpcError(ErrorCode.DCC_SCENE_ERROR, "NOT_EDITABLE", op=op.op, op_index=index)
            object_info = await self._object_info()
            if isinstance(op, CreateNodeOp):
                self._create(batch, op, index, object_info)
            elif isinstance(op, DeleteNodeOp):
                self._delete(batch, op, index)
            else:
                self._connect(batch, op, index, object_info)
            return None
        if isinstance(op, QueueWorkflowOp):
            return await self._queue(batch, op, index)
        if isinstance(op, ExportOp):
            return await self._export(batch, op, index)
        if isinstance(op, FreeVramOp):
            return await self._free(batch, op, index)
        # add_sublayer, replace_sublayer, cook_or_render: a workflow has no meaning for them.
        raise RpcError(ErrorCode.DCC_SCENE_ERROR, "UNSUPPORTED_OP", op=op.op, op_index=index)

    async def _set_checked(self, batch: _Batch, node_id: str, name: str, value: Any, index: int) -> None:
        """``_set_input``, with ``/object_info`` read again once before a model is refused."""
        try:
            self._set_input(batch, node_id, name, value, index, await self._object_info())
        except RpcError as error:
            if error.code != ErrorCode.DEPENDENCY_MISSING:
                raise
            self._set_input(batch, node_id, name, value, index, await self._object_info(fresh=True))

    def _set_input(
        self,
        batch: _Batch,
        node_id: str,
        name: str,
        value: Any,
        index: int,
        object_info: dict[str, Any],
        *,
        listed: bool = True,
    ) -> None:
        """Set one input of a node, as ``set_param`` and a ``queue_workflow`` patch do:
        judged by the same list and the same bounds, so a patch is no way round them."""
        refused = {"target": f"nodes/{node_id}", "param": name, "op_index": index}
        graph = batch.draft.graph
        if node_id not in graph:
            raise RpcError(ErrorCode.DCC_SCENE_ERROR, "NODE_NOT_FOUND", **refused)
        if listed and not batch.scene.template.may_set(node_id, name):
            raise RpcError(ErrorCode.DCC_SCENE_ERROR, "NOT_EDITABLE", **refused)
        node = graph[node_id]
        info = object_info.get(node["class_type"]) or {}
        spec = input_spec(info, name, node["inputs"])
        if spec is None:
            raise RpcError(ErrorCode.DCC_SCENE_ERROR, "UNKNOWN_INPUT", **refused)
        converted, detail, reason = check_value(info, spec, value, name)
        if detail == "DEPENDENCY_MISSING":
            raise RpcError(ErrorCode.DEPENDENCY_MISSING, "MODEL_MISSING", reason=reason, **refused)
        if detail is not None:
            raise RpcError(ErrorCode.DCC_SCENE_ERROR, detail, reason=reason, **refused)
        node["inputs"][name] = converted
        batch.draft = replace(batch.draft, set_inputs=batch.draft.set_inputs | {f"{node_id}.{name}"})

    def _create(
        self, batch: _Batch, op: CreateNodeOp, index: int, object_info: dict[str, Any]
    ) -> None:
        if op.parent != "/":
            raise RpcError(ErrorCode.DCC_SCENE_ERROR, "INVALID_PATH", target=op.parent, op_index=index)
        if "." in op.name or "/" in op.name:
            raise RpcError(ErrorCode.DCC_SCENE_ERROR, "INVALID_PATH", name=op.name, op_index=index)
        graph = batch.draft.graph
        if op.name in graph:
            raise RpcError(
                ErrorCode.DCC_SCENE_ERROR, "NODE_EXISTS", target=f"nodes/{op.name}", op_index=index
            )
        info = object_info.get(op.node_type)
        if not isinstance(info, dict):
            raise RpcError(
                ErrorCode.DEPENDENCY_MISSING, "NODE_CLASS_MISSING", node_type=op.node_type, op_index=index
            )
        if is_cloud_class(info):
            raise RpcError(
                ErrorCode.DCC_SCENE_ERROR, "CLOUD_NODE_REFUSED", node_type=op.node_type, op_index=index
            )
        graph[op.name] = {"class_type": op.node_type, "inputs": {}}
        for name, value in (op.params or {}).items():
            self._set_input(batch, op.name, name, value, index, object_info, listed=False)
        batch.notes.append(f"create {op.name} ({op.node_type})")

    @staticmethod
    def _delete(batch: _Batch, op: DeleteNodeOp, index: int) -> None:
        node_id = _node_id(op.target, op_index=index)
        if node_id not in batch.draft.graph:
            raise RpcError(ErrorCode.DCC_SCENE_ERROR, "NODE_NOT_FOUND", target=op.target, op_index=index)
        graph = without_nodes(batch.draft.graph, {node_id})
        kept = frozenset(name for name in batch.draft.set_inputs if split_input(name)[0] != node_id)
        batch.draft = replace(batch.draft, graph=graph, set_inputs=kept)
        batch.notes.append(f"delete {node_id}")

    @staticmethod
    def _connect(batch: _Batch, op: ConnectOp, index: int, object_info: dict[str, Any]) -> None:
        graph = batch.draft.graph
        source, sink = _node_id(op.from_, op_index=index), _node_id(op.to, op_index=index)
        for target, node_id in ((op.from_, source), (op.to, sink)):
            if node_id not in graph:
                raise RpcError(ErrorCode.DCC_SCENE_ERROR, "NODE_NOT_FOUND", target=target, op_index=index)
        out_info = object_info.get(graph[source]["class_type"]) or {}
        in_info = object_info.get(graph[sink]["class_type"]) or {}
        produced = out_info.get("output") or []
        if op.from_output >= len(produced):
            raise RpcError(
                ErrorCode.DCC_SCENE_ERROR, "OUTPUT_OUT_OF_RANGE", target=op.from_, op_index=index
            )
        order = in_info.get("input_order") or {}
        names = [*order.get("required", []), *order.get("optional", [])]
        if op.to_input >= len(names):
            raise RpcError(ErrorCode.DCC_SCENE_ERROR, "INPUT_OUT_OF_RANGE", target=op.to, op_index=index)
        name = names[op.to_input]
        spec = input_spec(in_info, name, graph[sink]["inputs"]) or ["*"]
        wanted, given = spec[0], produced[op.from_output]
        if not (wanted == given or "*" in (wanted, given) or (isinstance(wanted, str) and given in wanted.split(","))):
            raise RpcError(
                ErrorCode.DCC_SCENE_ERROR,
                "PARAM_TYPE_MISMATCH",
                target=op.to,
                param=name,
                reason=f"a {given} output into a {wanted if isinstance(wanted, str) else 'COMBO'} input",
                op_index=index,
            )
        graph[sink]["inputs"][name] = [source, op.from_output]
        batch.notes.append(f"connect {source}:{op.from_output} -> {sink}.{name}")

    # --- a run ---

    async def _queue(self, batch: _Batch, op: QueueWorkflowOp, index: int) -> dict[str, Any] | None:
        scene = batch.scene
        if self.jail.check_read(op.workflow_uri, op_index=index) != scene.path:
            # Another file would be a graph no list and no check of this session has seen.
            raise RpcError(
                ErrorCode.DCC_SCENE_ERROR, "WORKFLOW_NOT_OPEN", workflow_uri=op.workflow_uri, op_index=index
            )
        object_info = await self._object_info()
        for patch in op.patches or []:
            await self._set_checked(batch, patch.node_id, patch.input, patch.value, index)
        object_info = await self._object_info()
        plates = await self._plates(batch, op, index, object_info)
        graph = batch.draft.graph
        unplated = sorted(
            n for n, p in scene.plan.plates.items() if p.converts and n in graph and n not in plates
        )
        if unplated:
            # Its LoadImage would run the workfile's own image, never converted, and the
            # run's record would say it had been.
            raise RpcError(
                ErrorCode.DCC_SCENE_ERROR, "PLATE_REQUIRED", target=f"nodes/{unplated[0]}", op_index=index
            )
        graph = batch.draft.graph
        self._refuse_cloud(graph, object_info, scene.path)
        object_info = await self._known(graph, object_info)
        self._refuse_missing(graph, object_info, op_index=index)
        seeds = self._seeds(batch, plates, object_info)
        batch.notes.append("queue_workflow" + (f" ({len(plates)} plates)" if plates else ""))
        if batch.dry_run:
            return None
        models = await self._model_record(graph, object_info)
        ended = await self._run(graph, batch.ctx, index)
        outputs = await self._outputs(ended, index, scene.plan)
        stats = await self._stats() or {}
        system = stats.get("system") or {}
        run = {
            "prompt_id": ended.prompt_id,
            "graph": copy.deepcopy(graph),
            "template_list": scene.template.to_json(),
            "seeds": seeds,
            "models": models,
            "plates": [{"node_id": n, **plate} for n, plate in sorted(plates.items())],
            "outputs": outputs,
            "colour": scene.plan.record(plates.values()),
            "cached_nodes": ended.cached_nodes,
            "comfyui": {
                "version": str(system.get("comfyui_version", "")),
                "python": str(system.get("python_version", "")),
                "pytorch": str(system.get("pytorch_version", "")),
                "node_packs": list(self.options.node_packs),
            },
            "finished_at": utc_now(),
        }
        batch.draft = replace(batch.draft, run=run)
        self._loaded_models = sorted({model["name"] for model in models})
        return {
            "prompt_id": ended.prompt_id,
            # Not `artifact_uri`: these are the session's, in the scratch dir. Only an
            # export publishes, and only it names the event's artifact.
            "files": [output["uri"] for output in outputs],
            "seeds": {s["input"]: s["value"] for s in seeds},
            "derived_seeds": [s["input"] for s in seeds if s["derived"]],
        }

    async def _plates(
        self, batch: _Batch, op: QueueWorkflowOp, index: int, object_info: dict[str, Any]
    ) -> dict[str, dict[str, Any]]:
        """Each plate copied into ComfyUI's input folder under a name of the worker's and
        set on its ``LoadImage``: ``{node_id: {uri, sha256, layer}}``."""
        plates, stale = self._kept_plates(batch)
        graph = batch.draft.graph
        for node_id, uri in sorted((op.input_plates or {}).items()):
            refused = {"target": f"nodes/{node_id}", "op_index": index}
            if node_id not in graph:
                raise RpcError(ErrorCode.DCC_SCENE_ERROR, "NODE_NOT_FOUND", **refused)
            info = object_info.get(graph[node_id]["class_type"]) or {}
            spec = input_spec(info, "image", graph[node_id]["inputs"])
            if not (spec and len(spec) > 1 and isinstance(spec[1], dict) and spec[1].get("image_upload")):
                raise RpcError(ErrorCode.DCC_SCENE_ERROR, "NOT_A_PLATE_INPUT", **refused)
            if not batch.scene.template.may_set(node_id, "image"):
                raise RpcError(ErrorCode.DCC_SCENE_ERROR, "NOT_EDITABLE", param="image", **refused)
            source = self.jail.check_read(uri, op_index=index)
            if not source.is_file():
                raise RpcError(ErrorCode.DCC_SCENE_ERROR, "PLATE_NOT_FOUND", path=uri, op_index=index)
            sha256 = await asyncio.to_thread(file_sha256, source)
            boundary = batch.scene.plan.plates.get(node_id)
            if boundary is None:
                name = f"bjorn_{node_id}_{sha256[:16]}{source.suffix.lower()}"
                if not batch.dry_run:
                    await asyncio.to_thread(_copy_in, source, self.options.input_dir / name)
            else:
                # The colour boundary (6.12): the layer taken out, converted where the list
                # asks, into a plain float EXR named for all it depends on.
                digest = batch.scene.plan.boundary_digest(node_id)
                name = f"bjorn_{node_id}_{sha256[:16]}_{digest}.exr"
                if batch.dry_run:
                    await asyncio.to_thread(colour.check_plate, source, boundary, **refused)
                else:
                    await asyncio.to_thread(
                        colour.prepare_plate, source, self.options.input_dir / name, boundary,
                        batch.scene.plan.config, **refused,
                    )
            graph[node_id]["inputs"]["image"] = name
            batch.draft = replace(batch.draft, set_inputs=batch.draft.set_inputs | {f"{node_id}.image"})
            plates[node_id] = {"uri": uri, "sha256": sha256, "file": name}
            if boundary is not None:
                plates[node_id].update(boundary.to_json(), boundary=batch.scene.plan.boundary_digest(node_id))
        stale -= set(op.input_plates or {})
        if stale:
            # The graph still names a plate prepared under another list or config: run as it
            # is, it would go unrecorded; it is sent again or not run.
            raise RpcError(
                ErrorCode.DCC_SCENE_ERROR, "PLATE_REQUIRED", target=f"nodes/{min(stale)}", op_index=index
            )
        return plates

    @staticmethod
    def _kept_plates(batch: _Batch) -> tuple[dict[str, dict[str, Any]], set[str]]:
        """The plates of the last run still set on their nodes: a run that sends no plate
        for a node still runs the one copied before, so its seed and snapshot name it. Only
        one prepared as the open list and config would prepare it now: a rollback past a
        reopen can bring back a plate converted under another config or list. Such a one is
        returned apart (``stale``): its node must be given its plate again."""
        run = batch.draft.run or {}
        graph = batch.draft.graph
        plan = batch.scene.plan
        kept = {}
        stale = set()
        for plate in run.get("plates") or []:
            node_id = plate.get("node_id")
            if not (node_id in graph and plate.get("file") and graph[node_id]["inputs"].get("image") == plate["file"]):
                continue
            if plate.get("boundary") != plan.boundary_digest(node_id):
                stale.add(node_id)
                continue
            kept[node_id] = {key: value for key, value in plate.items() if key != "node_id"}
        return kept, stale

    def _seeds(
        self, batch: _Batch, plates: dict[str, dict[str, Any]], object_info: dict[str, Any]
    ) -> list[dict[str, Any]]:
        """Every listed seed: derived from the run's content where no agent set it (6.12),
        and kept where one did."""
        template = batch.scene.template
        graph = batch.draft.graph
        shas = {node_id: plate["sha256"] for node_id, plate in plates.items()}
        seeds = []
        for name in template.seeds:
            node_id, input_name = split_input(name)
            if node_id not in graph or input_name not in graph[node_id]["inputs"] or is_link(
                graph[node_id]["inputs"][input_name]
            ):
                continue  # deleted or connected by a graph edit: no seed of the list's to set
            derived = name not in batch.draft.set_inputs
            if derived:
                value = derive_seed(graph, template.seeds, shas, name)
                node = graph[node_id]
                spec = input_spec(object_info[node["class_type"]], input_name, node["inputs"]) or []
                options = spec[1] if len(spec) > 1 and isinstance(spec[1], dict) else {}
                low, high = options.get("min", 0), options.get("max")
                if isinstance(high, int) and isinstance(low, int) and not low <= value <= high:
                    value = low + value % (high - low + 1)
                node["inputs"][input_name] = value
            seeds.append({"input": name, "value": graph[node_id]["inputs"].get(input_name), "derived": derived})
        return seeds

    async def _model_record(self, graph: Graph, object_info: dict[str, Any]) -> list[dict[str, Any]]:
        record = []
        for model in models_of(graph, object_info):
            path = self.models.find(model["name"], model["input"])
            # None where the file is in no folder the worker knows: ComfyUI found it, so it
            # is in one of its own the worker was not told of.
            sha256 = await asyncio.to_thread(self.models.sha256, path) if path else None
            record.append({**model, "sha256": sha256})
        return record

    async def _run(self, graph: Graph, ctx: CallContext, index: int) -> RunEnded:
        client = await self._client(op_index=index)

        async def progress(value: int, maximum: int, node: str) -> None:
            percent = 100.0 * value / maximum if maximum > 0 else 0.0
            await ctx.progress(min(max(percent, 0.0), 100.0), value, f"node {node}")

        def queued(prompt_id: str) -> None:
            self._active_prompt = prompt_id

        try:
            async with self._comfy(op_index=index):
                ended = await client.run(graph, progress, queued)
        except PromptRefused as error:
            raise _refused(error, index) from None
        except ExecutionFailed as error:
            raise _failed(error, index) from None
        except HistoryMissing as error:
            # Ran, but where its files are is unknown: nothing to record or to export.
            raise RpcError(
                ErrorCode.DCC_SCENE_ERROR, "RUN_HISTORY_MISSING", prompt_id=error.prompt_id, op_index=index
            ) from None
        finally:
            self._active_prompt = None
        if ended.status != "success":
            raise RpcError(
                ErrorCode.DCC_SCENE_ERROR, "RUN_INTERRUPTED", prompt_id=ended.prompt_id, op_index=index
            )
        return ended

    async def _outputs(self, ended: RunEnded, index: int, plan: colour.ColourPlan) -> list[dict[str, Any]]:
        """What the run's history names, as files in the worker's output folder, converted
        back into the plates' space where the list asks before they are hashed."""
        folder = self.options.output_dir.resolve()
        found = []
        for item in ended.outputs:
            if item["type"] != "output":
                continue  # previews in the temp folder are not what a run produced
            path = (folder / item["subfolder"] / item["filename"]).resolve()
            if folder not in path.parents or not path.is_file():
                raise RpcError(
                    ErrorCode.DCC_SCENE_ERROR, "OUTPUT_MISSING", filename=item["filename"], op_index=index
                )
            if plan.output is not None and path.suffix.lower() != ".exr":
                # Before any file is converted: none is left half done by a refusal.
                raise RpcError(ErrorCode.DCC_SCENE_ERROR, "OUTPUT_NOT_EXR", file=path.name, op_index=index)
            found.append((item, path))
        outputs = []
        for item, path in found:
            if plan.output is not None:
                # Into a file of the worker's, never ComfyUI's own: a prompt ComfyUI answers
                # from its cache names the same files again, which must still be unconverted.
                assert plan.config is not None
                written = await asyncio.to_thread(file_sha256, path)
                converted = (
                    self.options.folder / "converted" / item["subfolder"]
                    / f"{path.stem}_{written[:16]}_{plan.output_digest()}.exr"
                )
                await asyncio.to_thread(
                    colour.convert_output, path, converted, *plan.output, plan.config, op_index=index
                )
                path = converted.resolve()
            sha256 = await asyncio.to_thread(file_sha256, path)
            outputs.append({"node_id": item["node_id"], "uri": path.as_posix(), "sha256": sha256})
        return outputs

    async def _free(self, batch: _Batch, op: FreeVramOp, index: int) -> None:
        unload = op.unload_models is not False
        free = op.free_memory is not False
        batch.notes.append("free_vram")
        if batch.dry_run:
            return None
        client = await self._client(op_index=index)
        async with self._comfy(op_index=index):
            await client.free(unload_models=unload, free_memory=free)
        if unload:
            self._loaded_models = []
        return None

    # --- export ---

    async def _export(self, batch: _Batch, op: ExportOp, index: int) -> dict[str, Any] | None:
        """The last run's outputs to ``output_uri``, clean, and beside them in the same batch
        the snapshot of how they were made (``<name>.comfy.json``)."""
        run = batch.draft.run
        refused = {"path": op.output_uri, "op_index": index}
        files = list((run or {}).get("outputs", []))
        if op.target != "/":
            node_id = _node_id(op.target, ROOT_OR_NODE, op_index=index)
            files = [f for f in files if f.get("node_id") == node_id]
        if not files:
            raise RpcError(ErrorCode.DCC_SCENE_ERROR, "NOTHING_TO_EXPORT", target=op.target, op_index=index)
        sent = Path(op.output_uri)
        if any(Path(f["uri"]).suffix.lower() != sent.suffix.lower() for f in files):
            raise RpcError(ErrorCode.DCC_SCENE_ERROR, "UNSUPPORTED_EXPORT_FORMAT", **refused)
        padded = FRAME_PADDING in sent.name
        if len(files) > 1 and not padded:
            raise RpcError(
                ErrorCode.DCC_SCENE_ERROR, "FRAME_PADDING_REQUIRED", files=len(files), **refused
            )
        targets = [
            op.output_uri.replace(FRAME_PADDING, f"{number:04d}") if padded else op.output_uri
            for number in range(1, len(files) + 1)
        ]
        stem = re.sub(r"[._]?" + re.escape(FRAME_PADDING), "", sent.stem) or "snapshot"
        snapshot_uri = sent.with_name(f"{stem}.comfy.json").as_posix()
        # The images and the snapshot are one publish, into one version folder: each is
        # judged against what was written before this op, and all are counted as written
        # once all have passed (the jail counts a version folder holding one as taken).
        earlier = self._written | batch.files.written
        resolved_targets = []
        for target in [*targets, snapshot_uri]:
            resolved = self.jail.resolve(target, op_index=index)
            if resolved == batch.scene.path:
                raise RpcError(ErrorCode.DCC_SCENE_ERROR, "EXPORT_OVER_WORKFILE", path=target, op_index=index)
            resolved_targets.append(self.jail.check_write(target, also_written=earlier, op_index=index))
        batch.files.written.update(resolved_targets)
        batch.notes.append(f"export {len(files)} file(s) -> {sent.name}")
        if batch.dry_run:
            return None
        published = []
        for number, (output, target) in enumerate(zip(files, targets, strict=True)):
            source = Path(output["uri"])
            try:
                if await asyncio.to_thread(file_sha256, source) != output["sha256"]:
                    raise RpcError(
                        ErrorCode.DCC_SCENE_ERROR, "OUTPUT_CHANGED", file=source.name, op_index=index
                    )
                partial = batch.files.partial(Path(target), index * 10_000 + number, target)
                await asyncio.to_thread(shutil.copyfile, source, partial)
            except OSError as error:
                raise RpcError(
                    ErrorCode.DCC_SCENE_ERROR, "EXPORT_FAILED", reason=type(error).__name__, **refused
                ) from None
            published.append({"uri": target, "sha256": output["sha256"], "from_node": output["node_id"]})
        snapshot = {
            "workfile": batch.scene.workfile,
            "run": run,
            "published": published,
            "exported_at": utc_now(),
        }
        try:
            partial = batch.files.partial(Path(snapshot_uri), index * 10_000 + len(files), snapshot_uri)
            partial.write_text(json.dumps(snapshot, indent=2), encoding="utf-8")
        except OSError as error:
            raise RpcError(
                ErrorCode.DCC_SCENE_ERROR, "EXPORT_FAILED", reason=type(error).__name__, **refused
            ) from None
        return {"artifact_uri": targets[0], "artifact_uris": targets, "snapshot_uri": snapshot_uri}

    # --- scene.validate ---

    async def scene_validate(
        self, params: SceneValidateParams, ctx: CallContext
    ) -> SceneValidateResult:
        """An error of any rule fails the call with ``-32002`` and every issue in
        ``error.data.issues``. A rule this worker does not have is refused, not passed."""
        scene = self._require_scene()
        for rule in params.rules:
            if rule not in rules.RULES:
                raise RpcError(ErrorCode.DCC_SCENE_ERROR, "UNKNOWN_RULE", rule=rule)
        object_info = await self._object_info(fresh=True) if "dependencies" in params.rules else {}
        if "vram_headroom" in params.rules:
            await self._stats(CONTEXT_STATS_TIMEOUT_S)
        run = scene.state.run or {}
        given = rules.RuleInput(
            graph=scene.state.graph,
            object_info=object_info,
            outputs=[Path(output["uri"]) for output in run.get("outputs", [])],
            vram_free_mb=self._vram[0] if self._vram else None,
            expected=dict(params.expected or {}),
            colour=run.get("colour"),
        )
        try:
            issues = await asyncio.to_thread(rules.check, params.rules, given)
        except (OSError, RuntimeError, ValueError) as error:
            # A file gone or cut short: PIL raises an OSError, the OpenEXR binding others.
            raise RpcError(
                ErrorCode.DCC_SCENE_ERROR, "OUTPUT_UNREADABLE", reason=type(error).__name__
            ) from None
        if issues and issues[0].severity == "error":
            data: dict[str, Any] = {"issues": [issue.to_wire() for issue in issues[:MAX_ISSUES]]}
            if len(issues) > MAX_ISSUES:
                data["issues_total"] = len(issues)
            raise RpcError(ErrorCode.VALIDATION_FAILED, issues[0].code, **data)
        return SceneValidateResult(passed=True, issues=[])

    # --- scene.checkpoint ---

    async def scene_checkpoint(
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
            checkpoint = self._checkpoints.push(scene.state, ctx, explicit=True)
            return SceneCheckpointResult(
                checkpoint_ref=checkpoint.ref, restored=False, workfile=scene.workfile
            )
        if scene.read_only:
            raise RpcError(ErrorCode.DCC_SCENE_ERROR, "READ_ONLY")
        # A rollback is the state restored, with no ComfyUI call (6.12).
        checkpoint = self._checkpoints.find(params.checkpoint_ref)
        scene.state = checkpoint.snapshot
        self._checkpoints.drop_after(checkpoint)
        ctx.restore_results(checkpoint.results)
        return SceneCheckpointResult(
            checkpoint_ref=checkpoint.ref, restored=True, workfile=scene.workfile
        )


def _describe(spec: list[Any] | None, value: Any) -> dict[str, Any]:
    """An editable input as an agent is shown it: its type, bounds or choices, and value."""
    described: dict[str, Any] = {"value": {"link": value} if is_link(value) else value}
    if spec is None:
        return described
    options = spec[1] if len(spec) > 1 and isinstance(spec[1], dict) else {}
    listed = choices(spec)
    if listed is not None:
        # A choice the wire cannot carry is one no call could send: it is not shown.
        sendable = [choice for choice in listed if _on_the_wire(choice)]
        described["type"] = "COMBO"
        described["choices"] = sendable[:MAX_CHOICES]
        if len(sendable) > MAX_CHOICES:
            described["choices_total"] = len(sendable)
        return described
    described["type"] = str(spec[0])
    for key in ("min", "max", "step"):
        value = options.get(key)
        if isinstance(value, bool) or not isinstance(value, int | float):
            continue
        if not math.isfinite(value):
            continue  # ComfyUI's JSON may say Infinity: no bound the wire can carry
        # A seed's max is 2^64 - 1 (measured); no value past the wire's bound can be set
        # (OQ-005), so that bound is the one shown.
        described[key] = max(-MAX_SAFE_INTEGER, min(value, MAX_SAFE_INTEGER))
    if isinstance(options.get("multiline"), bool):
        described["multiline"] = options["multiline"]
    return described


def _on_the_wire(value: Any) -> bool:
    """A value the contracts carry: a string, a bool, or a finite number within the bound."""
    if isinstance(value, str | bool):
        return True
    if isinstance(value, int | float):
        return math.isfinite(value) and abs(value) <= MAX_SAFE_INTEGER
    return False


def _copy_in(source: Path, destination: Path) -> None:
    """A plate into ComfyUI's input folder: whole, or not at all. Named by its content, so a
    file there by that name is the same file."""
    if destination.is_file():
        return
    destination.parent.mkdir(parents=True, exist_ok=True)
    partial = destination.with_name(f".{destination.name}.{os.getpid()}.tmp")
    shutil.copyfile(source, partial)
    os.replace(partial, destination)


def _refused(error: PromptRefused, index: int) -> RpcError:
    """ComfyUI's 400 to ``/prompt``, measured: an unknown class and a model not in the list
    are ``-32008``; any other refusal ``-32001`` with each node's problem."""
    top = error.body.get("error") if isinstance(error.body.get("error"), dict) else {}
    if top.get("type") == "missing_node_type":
        extra = top.get("extra_info") if isinstance(top.get("extra_info"), dict) else {}
        return RpcError(
            ErrorCode.DEPENDENCY_MISSING,
            "NODE_CLASS_MISSING",
            missing=[{"node_id": str(extra.get("node_id", "")), "class_type": str(extra.get("class_type", ""))}],
            op_index=index,
        )
    problems = []
    node_errors = error.body.get("node_errors")
    for node_id, entry in (node_errors if isinstance(node_errors, dict) else {}).items():
        if not isinstance(entry, dict):
            continue
        for item in entry.get("errors") or []:
            if not isinstance(item, dict):
                continue
            extra = item.get("extra_info") if isinstance(item.get("extra_info"), dict) else {}
            problems.append({
                "node_id": str(node_id),
                "class_type": str(entry.get("class_type", "")),
                "type": str(item.get("type", "")),
                "input": str(extra.get("input_name", "")),
            })
    models = [problem for problem in problems if problem["type"] == "value_not_in_list"]
    if models:
        return RpcError(
            ErrorCode.DEPENDENCY_MISSING, "MODEL_MISSING", missing=models[:MAX_PROBLEMS], op_index=index
        )
    return RpcError(
        ErrorCode.DCC_SCENE_ERROR,
        "PROMPT_REFUSED",
        comfy_error=str(top.get("type", "")),
        problems=problems[:MAX_PROBLEMS],
        op_index=index,
    )


def _failed(error: ExecutionFailed, index: int) -> RpcError:
    """``execution_error``: a GPU out of memory (ComfyUI's ``is_oom``: the exception, or a
    CUDA error that says so) is ``-32007``; any other ``-32001``."""
    data = error.data
    kind = str(data.get("exception_type", ""))
    message = str(data.get("exception_message", ""))
    where = {"node_id": str(data.get("node_id", "")), "node_type": str(data.get("node_type", ""))}
    if kind.endswith("OutOfMemoryError") or "out of memory" in message.lower():
        return RpcError(ErrorCode.VRAM_OOM, "OUT_OF_MEMORY", op_index=index, **where)
    return RpcError(
        ErrorCode.DCC_SCENE_ERROR,
        "EXECUTION_ERROR",
        exception_type=kind,
        reason=_first_line(message),
        op_index=index,
        **where,
    )
