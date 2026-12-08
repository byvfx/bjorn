"""A deterministic sidecar with the scene in memory: the stand-in for a real DCC in CI.

The scene is a flat table of nodes (a key, a type, params, inputs), a sublayer stack and a list
of queued workflows. The scene lives in memory and is gone when the process is. The checkpoints
are also written to ``mock-checkpoints.json`` in ``--scratch-dir`` after every call that changes
them (OQ-009), with the idempotency keys each one holds: a respawned mock that opens the same
workfile has them back, and a rollback to one restores its scene and its keys, as a real DCC's
checkpoint file on disk would. Nothing else touches disk, and nothing reads a clock except a
checkpoint's ``created_at``.

Every path a request names goes through the path jail (section 6.6): the workfile, a sublayer,
an export's output, a workflow and its input plates. An export writes nothing, but the mock
remembers what it exported, so a second export to the same published path is refused as an
overwrite, as is one to a published file that already exists on disk.
"""

from __future__ import annotations

import asyncio
import copy
import json
import logging
import math
import os
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from importlib import metadata
from pathlib import Path
from typing import Any

from pydantic import TypeAdapter
from vfx_contracts._base import MAX_SAFE_INT, JsonObject
from vfx_contracts.rpc_protocol import (
    AddSublayerOp,
    CheckpointSummary,
    ConnectOp,
    CookOrRenderOp,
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
    ValidationIssue,
)
from vfx_sidecar_common import (
    CacheSnapshot,
    CallContext,
    ErrorCode,
    RpcError,
    SidecarConfig,
    SidecarWorker,
)

from .faults import Fault, FaultPlan

log = logging.getLogger("vfx_mock_worker")

CHECKPOINT_FILE = "mock-checkpoints.json"
"""In ``--scratch-dir``: the checkpoints of one workfile, with their idempotency keys."""
MAX_CHECKPOINTS = 10
"""The rollback stack's cap, as in PiDccAppState.checkpoints."""
DEFAULT_INSPECT_LIMIT = 100
WORK_STEPS = 4
"""worker.progress notifications per cook, export, render or generation."""

Scene = dict[str, Any]


def _empty_scene() -> Scene:
    return {"nodes": {}, "sublayers": [], "workflows": []}


# Params and workflows are open JSON objects: each number within ±(2^53 − 1), as on the wire.
_JSON_OBJECT: TypeAdapter[dict[str, Any]] = TypeAdapter(JsonObject)


def _is_json_object(value: Any) -> bool:
    try:
        _JSON_OBJECT.validate_python(value)
    except ValueError:
        return False
    return True


def _refuse_constant(name: str) -> Any:
    raise ValueError(f"{name} is not JSON")


def _finite_float(text: str) -> float:
    value = float(text)
    if not math.isfinite(value):  # 1e999
        raise ValueError("a number too large for a float")
    return value


def _is_node(node: Any) -> bool:
    """The shape ``create_node`` gives a node."""
    return (
        isinstance(node, dict)
        and set(node) == {"node_type", "params", "inputs"}
        and isinstance(node["node_type"], str)
        and _is_json_object(node["params"])
        and isinstance(node["inputs"], dict)
        and all(_is_input(source) for source in node["inputs"].values())
    )


def _is_input(source: Any) -> bool:
    """The shape ``connect`` gives a node's input."""
    return (
        isinstance(source, dict)
        and set(source) == {"from", "from_output"}
        and isinstance(source["from"], str)
        and type(source["from_output"]) is int
        and 0 <= source["from_output"] <= MAX_SAFE_INT
    )


def _scene_from_json(data: Any) -> Scene:
    """A scene read back from the checkpoint file, refused unless it has the shape
    ``_empty_scene`` gives (a rollback to anything else would break every later call)."""
    if not (
        isinstance(data, dict)
        and set(data) == {"nodes", "sublayers", "workflows"}
        and isinstance(data["nodes"], dict)
        and all(_is_node(node) for node in data["nodes"].values())
        and isinstance(data["sublayers"], list)
        and all(isinstance(layer, str) for layer in data["sublayers"])
        and isinstance(data["workflows"], list)
        and all(_is_json_object(workflow) for workflow in data["workflows"])
    ):
        raise TypeError("a checkpoint snapshot is not a scene")
    return data


# The results the idempotency cache keeps (only these two methods are cached for -32006).
_CACHED_RESULTS = {"scene.mutate": SceneMutateResult, "scene.checkpoint": SceneCheckpointResult}


def _results_from_json(data: Any) -> CacheSnapshot:
    """A checkpoint's cache entries read back from the file, refused unless each is
    ``[method, key, seq, result]`` with a result its method gives: a replay answers it as
    ``cached_result``, so a wrong one would break the caller."""
    if not isinstance(data, list):
        raise TypeError("checkpoint results are not a list")
    for entry in data:
        if not (isinstance(entry, list) and len(entry) == 4):
            raise TypeError("a checkpoint result is not [method, key, seq, result]")
        method, key, seq, result = entry
        model = _CACHED_RESULTS.get(method) if isinstance(method, str) else None
        if model is None or not isinstance(key, str) or type(seq) is not int:
            raise TypeError("a checkpoint result names no cached call")
        model.model_validate(result)  # a pydantic ValidationError is a ValueError
    return CacheSnapshot.from_json(data)


def _utc_now() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


@dataclass
class _Checkpoint:
    ref: str
    snapshot: Scene
    created_at: str
    results: CacheSnapshot
    """The idempotency results of the mutations the snapshot holds. An explicit ``create``
    is among them; an automatic checkpoint is taken before its mutation and does not hold
    that mutation's result."""


PATH_PARAM = "file"
"""The param whose value the mock jails as a file path (section 6.6)."""


class MockWorker(SidecarWorker):
    def __init__(
        self,
        config: SidecarConfig,
        *,
        faults: FaultPlan | None = None,
        step_delay_s: float = 0.0,
        clock: Callable[[], str] = _utc_now,
    ) -> None:
        super().__init__(config)
        try:
            self.version = metadata.version("vfx-mock-worker")
        except metadata.PackageNotFoundError:
            pass
        self._faults = faults or FaultPlan()
        self._step_delay_s = step_delay_s
        self._clock = clock
        self._workfile: str | None = None
        self._read_only = False
        self._scene: Scene = _empty_scene()
        self._opened: Scene = _empty_scene()
        self._checkpoints: list[_Checkpoint] = []
        self._checkpoints_of: str | None = None
        """The workfile the checkpoints belong to."""
        self._checkpoint_count = 0
        self._store = Path(config.scratch_dir) / CHECKPOINT_FILE
        self._load_checkpoints()
        self._exported: set[Path] = set()
        """The paths exports have written, as the jail resolved them. A rollback or a reload
        does not take a written file back."""

    async def startup(self) -> None:
        if self.config.workfile:
            try:
                self.jail.check_read(self.config.workfile)
            except RpcError:
                raise RuntimeError("--workfile is outside the allowed roots") from None
            self._open(self.config.workfile, read_only=False, reset_checkpoints=False)

    # --- scene.open ---

    def _open(self, workfile: str, *, read_only: bool, reset_checkpoints: bool) -> None:
        if reset_checkpoints or workfile != self._checkpoints_of:
            self._checkpoints.clear()  # another file's checkpoints restore nothing here
            self._checkpoints_of = workfile
        self._workfile = workfile
        self._read_only = read_only
        self._scene = _empty_scene()  # a reload: what was not checkpointed is gone
        self._opened = _empty_scene()

    async def scene_open(self, params: SceneOpenParams, ctx: CallContext) -> SceneOpenResult:
        self.jail.check_read(params.workfile)
        self._open(
            params.workfile,
            read_only=bool(params.read_only),
            reset_checkpoints=bool(params.reset_checkpoints),
        )
        return SceneOpenResult(
            workfile=params.workfile,
            loaded=True,
            dcc=self.config.dcc,
            active_checkpoint_ref=self._active_ref(),
        )

    # --- the checkpoint file (OQ-009) ---

    def committed(self) -> None:
        self._save_checkpoints()

    def _save_checkpoints(self) -> None:
        document = {
            "workfile": self._checkpoints_of,
            "count": self._checkpoint_count,
            "checkpoints": [
                {
                    "ref": checkpoint.ref,
                    "created_at": checkpoint.created_at,
                    "snapshot": checkpoint.snapshot,
                    "results": checkpoint.results.to_json(),
                }
                for checkpoint in self._checkpoints
            ],
        }
        self._store.parent.mkdir(parents=True, exist_ok=True)
        partial = self._store.with_name(self._store.name + ".tmp")
        partial.write_text(json.dumps(document), encoding="utf-8")
        os.replace(partial, self._store)  # a kill mid-write leaves the previous file whole

    def _load_checkpoints(self) -> None:
        try:
            # Only JSON: NaN, Infinity and numbers past a float's range are refused here.
            document = json.loads(
                self._store.read_text(encoding="utf-8"),
                parse_constant=_refuse_constant,
                parse_float=_finite_float,
            )
            checkpoints = [
                _Checkpoint(
                    ref=item["ref"],
                    snapshot=_scene_from_json(item["snapshot"]),
                    created_at=item["created_at"],
                    results=_results_from_json(item["results"]),
                )
                for item in document["checkpoints"]
            ]
            for checkpoint in checkpoints:
                # What the list answer will say about it must be valid, or none of it is used.
                CheckpointSummary(
                    checkpoint_ref=checkpoint.ref, created_at=checkpoint.created_at, verified=True
                )
            workfile, count = document["workfile"], document["count"]
            if type(count) is not int:  # 1e999 parses as inf, which int() cannot take
                raise TypeError("count")
            # Oldest first, each ref once: a rollback finds a ref by its first match.
            refs = [c.ref for c in checkpoints]
            if len(set(refs)) != len(refs) or refs != sorted(refs, key=lambda ref: (len(ref), ref)):
                raise ValueError("checkpoint refs repeat or are out of order")
            # The next ref is count + 1: below a stored one's number it would repeat that ref.
            if any(int(c.ref.rsplit("_", 1)[-1]) > count for c in checkpoints if c.ref.rsplit("_", 1)[-1].isdigit()):
                raise ValueError("count is below a stored checkpoint's number")
            if workfile is not None and not isinstance(workfile, str):
                raise TypeError("workfile")
        except FileNotFoundError:
            return
        except (OSError, ValueError, KeyError, TypeError, RecursionError):
            # RecursionError: JSON nested deeper than the parser recurses.
            # A rollback to one of them now answers -32004, as a corrupt checkpoint should.
            log.error("could not read %s; starting without checkpoints", self._store)
            return
        self._checkpoints, self._checkpoints_of, self._checkpoint_count = (
            checkpoints,
            workfile,
            count,
        )

    def _require_scene(self) -> str:
        if self._workfile is None:
            raise RpcError(ErrorCode.DCC_SCENE_ERROR, "NO_SCENE_OPEN")
        return self._workfile

    def _active_ref(self) -> str | None:
        return self._checkpoints[-1].ref if self._checkpoints else None

    # --- scene.inspect ---

    async def scene_inspect(
        self, params: SceneInspectParams, ctx: CallContext
    ) -> SceneInspectResult:
        workfile = self._require_scene()
        items = self._matching_items(params.target, params.depth)
        if not items:
            raise RpcError(ErrorCode.DCC_SCENE_ERROR, "NODE_NOT_FOUND", target=params.target)
        if params.query:
            items = [
                item
                for item in items
                if params.query in item["path"] or params.query in item["node_type"]
            ]
        limit = params.limit or DEFAULT_INSPECT_LIMIT
        if params.fields is not None:
            keep = {"path", *params.fields}
            items = [{k: v for k, v in item.items() if k in keep} for item in items]
        return SceneInspectResult(
            workfile=workfile,
            dirty=self._scene != self._opened,
            truncated=len(items) > limit,
            total_matched=len(items),
            items=copy.deepcopy(items[:limit]),
        )

    def _matching_items(self, target: str, depth: int | None) -> list[dict[str, Any]]:
        """The target and what lies under it, down to ``depth`` levels, sorted by path.

        ``/`` is the scene root: it carries the sublayer stack and the queued workflows, and
        every node lies under it.
        """
        nodes: dict[str, Any] = self._scene["nodes"]
        items: list[dict[str, Any]] = []
        if target == "/":
            items.append(
                {
                    "path": "/",
                    "node_type": "root",
                    "params": {},
                    "inputs": {},
                    "sublayers": self._scene["sublayers"],
                    "workflows": self._scene["workflows"],
                }
            )
        prefix = "" if target == "/" else target.rstrip("/") + "/"
        for key in sorted(nodes):
            if key == target:
                level = 0
            elif target == "/":
                level = len([part for part in key.split("/") if part])
            elif key.startswith(prefix):
                level = key[len(prefix) :].count("/") + 1
            else:
                continue
            if depth is None or level <= depth:
                items.append({"path": key, **nodes[key]})
        return items

    # --- scene.mutate ---

    async def scene_mutate(self, params: SceneMutateParams, ctx: CallContext) -> SceneMutateResult:
        self._require_scene()
        dry_run = bool(params.dry_run)
        auto_checkpoint = params.auto_checkpoint is not False
        if not dry_run:
            if self._read_only:
                raise RpcError(ErrorCode.DCC_SCENE_ERROR, "READ_ONLY")
            if not auto_checkpoint and not self._checkpoints:
                # Section 1: no mutation without a rollback checkpoint behind it.
                raise RpcError(ErrorCode.DCC_SCENE_ERROR, "CHECKPOINT_REQUIRED")

        # The batch is atomic: it runs on a copy, and the copy replaces the scene only when
        # every op went through. A failed, timed-out or cancelled batch leaves no trace.
        work = copy.deepcopy(self._scene)
        writes: set[Path] = set()
        outputs: list[dict[str, Any]] = []
        counts: dict[str, int] = {}
        for index, op in enumerate(params.ops):
            output = await self._apply(work, writes, op, index, ctx, dry_run)
            if output is not None and not dry_run:
                outputs.append({"op_index": index, "op": op.op, **output})
            counts[op.op] = counts.get(op.op, 0) + 1
        summary = ", ".join(f"{name} x{count}" for name, count in counts.items())

        if dry_run:
            return SceneMutateResult(
                applied_ops=0,
                checkpoint_ref=self._active_ref(),
                diff_summary=f"dry run: {summary}",
                outputs=[],
            )
        if auto_checkpoint:
            # The snapshot is the scene before this call, so this call's own result is among
            # those a rollback to it forgets.
            self._push_checkpoint(self._scene, ctx, explicit=False)
        self._scene = work
        self._exported |= writes
        return SceneMutateResult(
            applied_ops=len(params.ops),
            checkpoint_ref=self._active_ref(),
            diff_summary=summary,
            outputs=outputs,
        )

    async def _apply(  # noqa: C901 - one branch per op, nine ops
        self,
        work: Scene,
        writes: set[Path],
        op: Any,
        index: int,
        ctx: CallContext,
        dry_run: bool,
    ) -> dict[str, Any] | None:
        """Apply one op to ``work``. ``writes`` collects the paths this batch exports; they
        count as written only once the whole batch is applied."""
        nodes: dict[str, Any] = work["nodes"]

        def node(key: str) -> dict[str, Any]:
            if key not in nodes:
                raise RpcError(
                    ErrorCode.DCC_SCENE_ERROR, "NODE_NOT_FOUND", target=key, op_index=index
                )
            return nodes[key]

        def jail_params(params: dict[str, Any]) -> None:
            # The one param the mock knows names a file: a Read or Write node's ``file``. It
            # cannot tell a read from a write, so the path need only be in the jail.
            value = params.get(PATH_PARAM)
            if isinstance(value, str):
                self.jail.check_read(value, op_index=index)

        if isinstance(op, SetParamOp):
            jail_params({op.param: op.value})
            node(op.target)["params"][op.param] = copy.deepcopy(op.value)
        elif isinstance(op, CreateNodeOp):
            key = op.name if op.parent == "/" else f"{op.parent.rstrip('/')}/{op.name}"
            if key in nodes:
                raise RpcError(ErrorCode.DCC_SCENE_ERROR, "NODE_EXISTS", target=key, op_index=index)
            jail_params(op.params or {})
            nodes[key] = {
                "node_type": op.node_type,
                "params": copy.deepcopy(op.params or {}),
                "inputs": {},
            }
        elif isinstance(op, DeleteNodeOp):
            node(op.target)
            below = op.target.rstrip("/") + "/"
            gone = {key for key in nodes if key == op.target or key.startswith(below)}
            for key in gone:  # a node goes with everything under it
                del nodes[key]
            for other in nodes.values():
                other["inputs"] = {
                    slot: source
                    for slot, source in other["inputs"].items()
                    if source["from"] not in gone
                }
        elif isinstance(op, ConnectOp):
            node(op.from_)
            node(op.to)["inputs"][str(op.to_input)] = {
                "from": op.from_,
                "from_output": op.from_output,
            }
        elif isinstance(op, AddSublayerOp):
            self.jail.check_read(op.layer_uri, op_index=index)
            if op.layer_uri in work["sublayers"]:
                raise RpcError(
                    ErrorCode.DCC_SCENE_ERROR,
                    "SUBLAYER_EXISTS",
                    target=op.layer_uri,
                    op_index=index,
                )
            if op.position == "strongest":
                work["sublayers"].insert(0, op.layer_uri)
            else:
                work["sublayers"].append(op.layer_uri)
        elif isinstance(op, ExportOp):
            node(op.target)
            output = self.jail.check_write(
                op.output_uri, also_written=self._exported | writes, op_index=index
            )
            writes.add(output)
            if not dry_run:
                await self._work(ctx, f"export {op.target}", gpu=False)
            return self._output(artifact_uri=op.output_uri, frame_range=op.frame_range)
        elif isinstance(op, CookOrRenderOp):
            node(op.target)
            if not dry_run:
                await self._work(ctx, f"cook {op.target}", gpu=True)
            return self._output(
                target=op.target, frame_range=op.frame_range, preview=bool(op.preview)
            )
        elif isinstance(op, QueueWorkflowOp):
            self.jail.check_read(op.workflow_uri, op_index=index)
            for plate in (op.input_plates or {}).values():
                self.jail.check_read(plate, op_index=index)
            if not dry_run:
                await self._work(ctx, f"generate {op.workflow_uri}", gpu=True)
            prompt_id = f"mock_prompt_{len(work['workflows']) + 1:06d}"
            work["workflows"].append(
                {
                    "prompt_id": prompt_id,
                    "workflow_uri": op.workflow_uri,
                    "patches": [patch.to_wire() for patch in op.patches or []],
                    "input_plates": dict(op.input_plates or {}),
                }
            )
            return self._output(prompt_id=prompt_id, workflow_uri=op.workflow_uri)
        elif isinstance(op, FreeVramOp):
            pass  # nothing is loaded in a mock: accepted, and it changes nothing
        return None

    @staticmethod
    def _output(**fields: Any) -> dict[str, Any]:
        return {key: value for key, value in fields.items() if value is not None}

    async def _work(self, ctx: CallContext, label: str, *, gpu: bool) -> None:
        """Stand in for a cook: progress notifications, and the faults that hit one."""
        if gpu and self._faults.fire(Fault.VRAM_OOM):
            raise RpcError(ErrorCode.VRAM_OOM, "INJECTED_FAULT")
        hang = self._faults.fire(Fault.COOK_TIMEOUT)
        for step in range(1, WORK_STEPS + 1):
            await ctx.progress(step * 100 / WORK_STEPS, step, f"{label} {step}/{WORK_STEPS}")
            if hang:
                await asyncio.Event().wait()  # never set: timeout_ms or worker.cancel ends it
            await asyncio.sleep(self._step_delay_s)

    # --- scene.validate ---

    async def scene_validate(
        self, params: SceneValidateParams, ctx: CallContext
    ) -> SceneValidateResult:
        """Any issue fails the call with -32002 and the issues in ``error.data.issues``; a
        result means every rule passed. Rules the mock does not know pass."""
        workfile = self._require_scene()
        if self._faults.fire(Fault.VALIDATION_FAILED):
            issues = [
                ValidationIssue(
                    rule=rule,
                    severity="error",
                    target=workfile,
                    code="INJECTED_FAULT",
                    detail="mock-worker fault validation_failed",
                )
                for rule in params.rules
            ]
        else:
            issues = []
            if "expected_aovs" in params.rules:
                issues += self._missing_aovs(workfile, params.expected or {})
        if issues:
            raise RpcError(
                ErrorCode.VALIDATION_FAILED,
                issues[0].code,
                issues=[issue.to_wire() for issue in issues],
            )
        return SceneValidateResult(passed=True, issues=[])

    def _missing_aovs(self, workfile: str, expected: dict[str, Any]) -> list[ValidationIssue]:
        """``expected_aovs``: each name in ``expected.expected_aovs`` is in some node's
        ``aovs`` param."""
        wanted = expected.get("expected_aovs")
        if not isinstance(wanted, list) or not all(isinstance(name, str) for name in wanted):
            raise RpcError(ErrorCode.DCC_SCENE_ERROR, "EXPECTED_MISSING", rule="expected_aovs")
        written = {
            name
            for node in self._scene["nodes"].values()
            if isinstance(node["params"].get("aovs"), list)
            for name in node["params"]["aovs"]
            if isinstance(name, str)
        }
        return [
            ValidationIssue(
                rule="expected_aovs",
                severity="error",
                target=workfile,
                code="MISSING_AOV",
                detail=f"no node writes the AOV {name}",
            )
            for name in wanted
            if name not in written
        ]

    # --- scene.checkpoint ---

    def _push_checkpoint(self, scene: Scene, ctx: CallContext, *, explicit: bool) -> _Checkpoint:
        self._checkpoint_count += 1
        checkpoint = _Checkpoint(
            ref=f"chk_{self.config.dcc}_{self.config.shot}_{self._checkpoint_count:06d}",
            snapshot=copy.deepcopy(scene),
            created_at=self._clock(),
            results=ctx.results_snapshot(with_this_call=explicit),
        )
        self._checkpoints.append(checkpoint)
        del self._checkpoints[:-MAX_CHECKPOINTS]
        return checkpoint

    async def scene_checkpoint(
        self, params: SceneCheckpointParams, ctx: CallContext
    ) -> SceneCheckpointResult:
        workfile = self._require_scene()
        if params.action == "list":
            return SceneCheckpointResult(
                checkpoint_ref=self._active_ref(),
                restored=False,
                workfile=workfile,
                checkpoints=[
                    CheckpointSummary(
                        checkpoint_ref=checkpoint.ref,
                        created_at=checkpoint.created_at,
                        verified=True,
                    )
                    for checkpoint in self._checkpoints
                ],
            )
        if params.action == "create":
            checkpoint = self._push_checkpoint(self._scene, ctx, explicit=True)
            return SceneCheckpointResult(
                checkpoint_ref=checkpoint.ref, restored=False, workfile=workfile
            )

        # rollback: to the named checkpoint, or to the newest one
        if self._read_only:
            raise RpcError(ErrorCode.DCC_SCENE_ERROR, "READ_ONLY")
        ref = params.checkpoint_ref or self._active_ref()
        position = next((i for i, c in enumerate(self._checkpoints) if c.ref == ref), None)
        if position is None:
            raise RpcError(ErrorCode.ROLLBACK_FAILED, "CHECKPOINT_NOT_FOUND", checkpoint_ref=ref)
        checkpoint = self._checkpoints[position]
        self._scene = copy.deepcopy(checkpoint.snapshot)
        del self._checkpoints[position + 1 :]  # what came after it is undone with the scene
        ctx.restore_results(checkpoint.results)
        return SceneCheckpointResult(
            checkpoint_ref=checkpoint.ref, restored=True, workfile=workfile
        )
