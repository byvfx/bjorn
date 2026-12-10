"""A worker whose "DCC" is ``time.sleep``: what the tests of ``DccThread`` and of the
abandoned-call exit run (spec 6.9, ADR-032). It keeps no scene.

``scene.mutate`` with ``set_param`` on ``/hold`` sleeps ``value`` seconds on the DCC thread,
or until ``release`` is set where a test holds the worker itself; ``scene.inspect`` goes
through the DCC thread too, so it queues behind a mutation that sleeps. A hold named
``commit`` then passes its commit point, waits for ``finish`` and notes itself in
``committed``, as a worker that moves its exported files into place.

Run as a process: ``python stalling_worker.py [--beside] <the 6.1 flags>``. ``--beside`` puts
the DCC calls on the main thread and the server beside it, as the Blender worker runs.
"""

from __future__ import annotations

import sys
import threading
import time

from vfx_contracts.rpc_protocol import (
    SceneCheckpointResult,
    SceneInspectResult,
    SceneMutateResult,
    SceneOpenResult,
    SceneValidateResult,
)
from vfx_sidecar_common import (
    CallContext,
    DccThread,
    ErrorCode,
    RpcError,
    SidecarConfig,
    SidecarWorker,
    build_arg_parser,
    config_from_args,
    run,
    run_beside,
)

WORKFILE = "stalling"


class StallingWorker(SidecarWorker):
    version = "0.0.1"

    def __init__(
        self,
        config: SidecarConfig,
        *,
        heartbeat_s: float = 5.0,
        commit_grace_s: float = 30.0,
        own_thread: bool = True,
    ):
        super().__init__(config)
        self.dcc = DccThread(heartbeat_s=heartbeat_s, commit_grace_s=commit_grace_s)
        self._own_thread = own_thread
        self.release = threading.Event()
        """Set by a test to end a hold before its seconds are over."""
        self.started = threading.Event()
        """Set when a hold has begun on the DCC thread."""
        self.ran: list[str] = []
        self.threads: set[str] = set()
        self.at_commit = threading.Event()
        """Set when a ``commit`` hold is past its commit point."""
        self.finish = threading.Event()
        """Set by a test to let a hold that is past its commit point finish."""
        self.committed: list[str] = []
        self.left = threading.Event()
        """Set when a hold has left the DCC thread, however it ended."""

    async def startup(self) -> None:
        if self._own_thread:
            self.dcc.start()

    def closed(self) -> None:
        self.release.set()
        self.finish.set()
        self.dcc.stop()

    def _hold(self, seconds: float, what: str) -> None:
        self.threads.add(threading.current_thread().name)
        self.ran.append(what)
        if what == "fail":
            raise RpcError(ErrorCode.DCC_SCENE_ERROR, "HELD_AND_FAILED")
        assert self.dcc is not None
        self.dcc.report(25.0, 1, what)
        self.started.set()
        try:
            end = time.monotonic() + seconds
            while time.monotonic() < end and not self.release.is_set():
                time.sleep(0.01)
            if what == "commit":
                self.dcc.commit_point()
                self.at_commit.set()
                self.finish.wait(30)
                self.committed.append(what)
        finally:
            self.left.set()

    async def scene_open(self, params, ctx: CallContext) -> SceneOpenResult:
        return SceneOpenResult(
            workfile=params.workfile, loaded=True, dcc=self.config.dcc, active_checkpoint_ref=None
        )

    async def scene_inspect(self, params, ctx: CallContext) -> SceneInspectResult:
        assert self.dcc is not None
        await self.dcc.call(ctx, self._hold, 0.0, "inspect")
        return SceneInspectResult(
            workfile=WORKFILE, dirty=False, truncated=False, total_matched=0, items=[]
        )

    async def scene_mutate(self, params, ctx: CallContext) -> SceneMutateResult:
        assert self.dcc is not None
        op = params.ops[0]
        await self.dcc.call(ctx, self._hold, float(op.value), op.param)
        return SceneMutateResult(
            applied_ops=1, checkpoint_ref=None, diff_summary=f"held {op.param}", outputs=[]
        )

    async def scene_validate(self, params, ctx: CallContext) -> SceneValidateResult:
        return SceneValidateResult(passed=True, issues=[])

    async def scene_checkpoint(self, params, ctx: CallContext) -> SceneCheckpointResult:
        return SceneCheckpointResult(checkpoint_ref=None, restored=False, workfile=WORKFILE)


def main(argv: list[str]) -> int:
    beside = "--beside" in argv
    parser = build_arg_parser("stalling-worker")
    args = parser.parse_args([flag for flag in argv if flag != "--beside"])
    config = config_from_args(parser, args)
    worker = StallingWorker(config, heartbeat_s=0.1, own_thread=not beside)
    return run_beside(worker, config) if beside else run(worker, config)


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
