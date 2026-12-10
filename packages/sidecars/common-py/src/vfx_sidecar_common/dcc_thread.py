"""The one thread a worker's DCC calls run on (spec 6.9, ADR-032).

``bpy`` and ``pxr`` calls block: one may run for minutes and nothing can stop it. Run on the
server's event loop it would hold ``worker.ping`` and ``worker.cancel`` back with it, and the
supervisor's watchdog would kill a worker that is only busy. So a worker hands its DCC work to
a :class:`DccThread`, one call at a time in the order asked, and the loop stays free:

- a handler awaits ``dcc.call(ctx, function, ...)`` and gets what the function returns or
  raises;
- while the function runs, ``worker.progress`` goes out every :data:`HEARTBEAT_S`, with what the
  function last passed to ``dcc.report``;
- when the call is cancelled (``worker.cancel``, or its ``timeout_ms`` ran out) before the
  function started, the function never runs. Cancelled while it runs, the call is marked
  ``abandoned``: the server answers it and then ends the process, since the scene is in a state
  only the supervisor's respawn can undo (it restores the checkpoint);
- the function calls ``dcc.commit_point()`` before the step it cannot take back (moving its
  exported files into place). That raises :class:`CallAbandoned` in a call that was cancelled,
  so a call answered "failed" publishes nothing in the moment before the process ends. Past
  the point a cancel waits for the function instead, and the call's answer is its result:
  what is left is quick, and its files are in place.

This helps where the DCC lets other Python threads run while it works. Blender's operators do
(a USD export, opening and saving a file). Some of ``pxr`` does not (a layer's export, a
flatten): the loop waits out such a call, which is fine for seconds and is a missed ping past
the watchdog's patience. Only a process of its own would lift that.

The thread is the worker's own (``start``), or the one that calls ``run_forever``: Blender's
API is only safe on the process's main thread, so there the main thread runs the DCC calls and
the server's loop runs beside it (``runner.run_beside``).
"""

from __future__ import annotations

import asyncio
import contextlib
import enum
import logging
import queue
import threading
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any, TypeVar

from .worker import CallContext

__all__ = ["COMMIT_GRACE_S", "HEARTBEAT_S", "CallAbandoned", "DccThread"]

log = logging.getLogger("vfx_sidecar")

HEARTBEAT_S = 5.0
"""Seconds between two ``worker.progress`` of a running call: 6.9 asks for ten at most."""

COMMIT_GRACE_S = 30.0
"""Seconds a cancelled call waits for a function past its commit point (a disk that hangs)
before the call is abandoned after all. Nothing can stop a thread inside a file move: should
the move come through between that answer and the end of the process, the file is in place
though the call was answered as failed. That takes a disk that hangs this long and then
recovers within the next two seconds."""

T = TypeVar("T")


class CallAbandoned(Exception):
    """Raised by ``commit_point`` in a function whose call was cancelled while it ran."""


class _State(enum.Enum):
    QUEUED = "queued"
    RUNNING = "running"
    COMMITTING = "committing"
    DONE = "done"
    DROPPED = "dropped"


@dataclass
class _Job:
    function: Callable[[], Any]
    ctx: CallContext | None
    loop: asyncio.AbstractEventLoop
    finished: asyncio.Future[None]
    state: _State = _State.QUEUED
    lock: threading.Lock = field(default_factory=threading.Lock)
    result: Any = None
    error: BaseException | None = None
    progress: tuple[float, int, str] = (0.0, 0, "")
    abandoned: bool = False
    """The call was cancelled while the function ran: read and written under ``lock``."""

    def outcome(self) -> Any:
        if self.error is not None:
            raise self.error
        return self.result


class DccThread:
    def __init__(
        self, *, heartbeat_s: float = HEARTBEAT_S, commit_grace_s: float = COMMIT_GRACE_S
    ) -> None:
        self._heartbeat_s = heartbeat_s
        self._commit_grace_s = commit_grace_s
        self._jobs: queue.SimpleQueue[_Job | None] = queue.SimpleQueue()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._running: _Job | None = None
        """The job the thread is in: only that thread reads it (``report``)."""

    # --- the thread ---

    def start(self) -> None:
        """Run the calls on a thread of this object's own (a DCC any thread may call)."""
        if self._thread is None:
            self._stop.clear()
            self._thread = threading.Thread(target=self.run_forever, name="dcc", daemon=True)
            self._thread.start()

    def stop(self) -> None:
        """No call runs after the one in hand. A thread of this object's own ends."""
        self._stop.set()
        self._jobs.put(None)  # wakes a thread that waits for a call
        thread, self._thread = self._thread, None
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout=1.0)  # one stuck in a DCC call is a daemon: it dies with us

    def run_forever(self) -> None:
        """Run the calls on the calling thread until ``stop``."""
        while not self._stop.is_set():
            try:
                # A short wait and not a blocking one: on Windows nothing else lets Ctrl+C
                # reach a main thread that waits here.
                job = self._jobs.get(timeout=0.2)
            except queue.Empty:
                continue
            if job is not None:
                self._run(job)

    def _run(self, job: _Job) -> None:
        with job.lock:
            if job.state is _State.DROPPED:
                return
            job.state = _State.RUNNING
        self._running = job
        try:
            job.result = job.function()
        except Exception as error:  # noqa: BLE001 - handed to the call that waits for it
            job.error = error
        except BaseException as error:  # Ctrl+C, or the DCC asking to quit
            job.error = error
            raise
        finally:
            self._running = None
            with job.lock:
                job.state = _State.DONE
            with contextlib.suppress(RuntimeError):  # the loop is closed: nobody waits
                job.loop.call_soon_threadsafe(_finish, job.finished)

    def report(self, percent: float, frame_or_step: int, message: str = "") -> None:
        """From the function a call runs: how far it is. Sent as ``worker.progress`` now, and
        again with each heartbeat until the next report."""
        job = self._running
        if job is None or job.ctx is None:
            return
        job.progress = (percent, frame_or_step, message)
        with contextlib.suppress(RuntimeError):
            asyncio.run_coroutine_threadsafe(job.ctx.progress(*job.progress), job.loop)

    def commit_point(self) -> None:
        """From the function a call runs, before the step it cannot take back. Raises
        :class:`CallAbandoned` when the call was cancelled: the function undoes what it did
        and leaves. Otherwise a cancel from here on waits for the function."""
        job = self._running
        if job is None:
            return
        with job.lock:
            if job.abandoned:
                raise CallAbandoned
            job.state = _State.COMMITTING

    # --- the loop's side ---

    async def call(
        self, ctx: CallContext | None, function: Callable[..., T], *args: Any, **kwargs: Any
    ) -> T:
        """Run ``function`` on the DCC thread. ``ctx`` is the request it works for, or ``None``
        outside one (startup)."""
        loop = asyncio.get_running_loop()
        job = _Job(lambda: function(*args, **kwargs), ctx, loop, loop.create_future())
        self._jobs.put(job)
        try:
            while not job.finished.done():
                await asyncio.wait({job.finished}, timeout=self._heartbeat_s)
                if ctx is not None and job.state in (_State.RUNNING, _State.COMMITTING):
                    await ctx.progress(*job.progress)
        except asyncio.CancelledError:
            with job.lock:
                if job.state is _State.QUEUED:
                    job.state = _State.DROPPED
                elif job.state is _State.RUNNING:
                    job.abandoned = True
                state = job.state
            if state is _State.COMMITTING:
                state = await self._past_the_point(job, loop)
            if state is not _State.DONE:
                if state is not _State.DROPPED:
                    if ctx is not None:
                        ctx.abandoned = True
                    log.error("a DCC call that cannot be stopped was cancelled while it ran")
                raise
            # It finished while being cancelled: the work stands, as the server says of a
            # handler that outruns its own timeout.
        return job.outcome()

    async def _past_the_point(self, job: _Job, loop: asyncio.AbstractEventLoop) -> _State:
        """Wait for a function that is past its commit point, whatever cancels this call
        meanwhile. Its state when it is through, or when the wait has been too long."""
        end = loop.time() + self._commit_grace_s
        while not job.finished.done():
            left = end - loop.time()
            if left <= 0:
                with job.lock:
                    return job.state
            with contextlib.suppress(asyncio.CancelledError):
                await asyncio.wait({job.finished}, timeout=left)
        return _State.DONE


def _finish(finished: asyncio.Future[None]) -> None:
    if not finished.done():
        finished.set_result(None)
