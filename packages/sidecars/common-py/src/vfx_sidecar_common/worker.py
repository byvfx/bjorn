"""What a sidecar implements: the five ``scene.*`` methods. The server owns the rest."""

from __future__ import annotations

from abc import ABC, abstractmethod
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from vfx_contracts.rpc_protocol import (
    Meta,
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
    WorkerProgressParams,
)

from .config import SidecarConfig
from .idempotency import CacheSnapshot, IdempotencyCache
from .jail import PathJail

if TYPE_CHECKING:
    from .dcc_thread import DccThread

Send = Callable[[dict[str, Any]], Awaitable[None]]


@dataclass
class CallContext:
    """One request, as its handler sees it.

    ``task_id`` and ``seq`` are set on a call that holds the mutation lock (scene.open, a
    scene.mutate, a checkpoint create or rollback) and ``None`` on a read. ``seq`` numbers
    those calls in the order they ran.
    """

    meta: Meta
    cache: IdempotencyCache
    task_id: str | None = None
    seq: int | None = None
    send: Send | None = None
    abandoned: bool = False
    """Set by ``DccThread.call`` when this request was cancelled while its DCC call ran and
    could not be stopped: the server answers the request and then ends the process (6.9)."""

    async def progress(self, percent: float, frame_or_step: int, message: str = "") -> None:
        """Emit a ``worker.progress`` notification to the host that made this call."""
        if self.task_id is None or self.send is None:
            return
        params = WorkerProgressParams(
            task_id=self.task_id, percent=percent, frame_or_step=frame_or_step, message=message
        )
        await self.send({"jsonrpc": "2.0", "method": "worker.progress", "params": params.to_wire()})

    def results_snapshot(self, *, with_this_call: bool = False) -> CacheSnapshot:
        """The idempotency results as they stand: keep it with the checkpoint being made.
        ``with_this_call`` adds this call's own result once it succeeds: an explicit
        ``scene.checkpoint`` ``create`` is part of the state it captures, where the automatic
        checkpoint taken before a mutation must not hold that mutation's result."""
        return self.cache.snapshot(made_by=self.seq if with_this_call else None)

    def restore_results(self, snapshot: CacheSnapshot) -> None:
        """After a rollback, with the restored checkpoint's snapshot: the keys that scene
        holds answer ``-32006`` again, and the keys of what was undone are forgotten, so
        replaying one applies it again."""
        self.cache.restore(snapshot)


class SidecarWorker(ABC):
    """A DCC adapter. One instance serves one sidecar process.

    The method surface is fixed by the spec (section 6.2): the server dispatches the seven
    request methods and nothing else, and answers ``worker.ping`` and ``worker.cancel`` itself.
    A handler raises :class:`~vfx_sidecar_common.errors.RpcError` to return an error. A handler
    that is cancelled (``worker.cancel``, or its ``timeout_ms`` ran out) must leave the scene as
    it was before the call.
    """

    version = "0.0.0"
    dcc: DccThread | None = None
    """Where a worker whose DCC calls block runs them (6.9, ADR-032). ``None`` for one
    that has none (the mock)."""

    def __init__(self, config: SidecarConfig) -> None:
        self.config = config
        self.jail = PathJail(config.jail_roots(), config.publish_prefixes)
        """Every file path a request names goes through ``jail.check_read`` or
        ``jail.check_write`` before the DCC sees it (section 6.6). That includes the paths a
        DCC knows hide in params, such as a Write node's ``file`` knob."""

    async def startup(self) -> None:  # noqa: B027 - an optional hook, not an abstract method
        """Runs once before the server listens, e.g. to open ``--workfile``."""

    def closed(self) -> None:  # noqa: B027 - an optional hook, not an abstract method
        """Runs once when the server has stopped, e.g. to end a thread ``startup`` began."""

    def committed(self) -> None:  # noqa: B027 - an optional hook, not an abstract method
        """Runs after a call that holds the mutation lock has succeeded and its result is
        cached, with nothing awaited in between: the moment to write checkpoints to disk, since
        an explicit checkpoint ``create`` only now holds its own result. An exception here is
        logged, not answered: the call's result stands."""

    def vram_mb(self) -> tuple[int, int] | None:
        """``(free, total)`` VRAM in MB for ``worker.ping``, or ``None`` where it doesn't apply."""
        return None

    @abstractmethod
    async def scene_open(self, params: SceneOpenParams, ctx: CallContext) -> SceneOpenResult: ...

    @abstractmethod
    async def scene_inspect(
        self, params: SceneInspectParams, ctx: CallContext
    ) -> SceneInspectResult: ...

    @abstractmethod
    async def scene_mutate(
        self, params: SceneMutateParams, ctx: CallContext
    ) -> SceneMutateResult: ...

    @abstractmethod
    async def scene_validate(
        self, params: SceneValidateParams, ctx: CallContext
    ) -> SceneValidateResult: ...

    @abstractmethod
    async def scene_checkpoint(
        self, params: SceneCheckpointParams, ctx: CallContext
    ) -> SceneCheckpointResult: ...
