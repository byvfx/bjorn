"""The worker's own ComfyUI: started headless as a child, watched, restarted (spec 6.12).

ComfyUI is a second process behind the worker, so its crash is the worker's to see. ``run``
keeps one ComfyUI alive: it starts it, waits until ``/system_stats`` answers, and when the
process ends starts another after a pause that grows while starts keep failing. A call waits
for ``ready`` within its own ``timeout_ms``; the server's timeout answers ``-32003`` for it.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import signal
import socket
import subprocess
import sys
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

from .client import ComfyClient, ComfyGone

__all__ = ["ComfyOptions", "ComfyProcess", "ComfyWontStart"]

log = logging.getLogger("vfx_sidecar")

READY_POLL_S = 0.25
RESTART_PAUSE_S = (1.0, 30.0)
"""The pause before a restart, doubled after each start that never became ready, up to the
second number."""
STOP_GRACE_S = 5.0
GIVE_UP_STARTS = 3
"""After this many starts in a row that never answered, a call waiting for ComfyUI is told so
instead of waiting out its timeout. The watcher keeps trying."""


class ComfyWontStart(ComfyGone):
    """ComfyUI exited before it answered, several times in a row."""

    def __init__(self, starts: int, exit_code: int | None) -> None:
        self.starts, self.exit_code = starts, exit_code
        super().__init__(f"ComfyUI exited {starts} times before it answered")


@dataclass(frozen=True)
class ComfyOptions:
    """Where the worker's ComfyUI is and what it may load: a checkout at one commit and a
    Python of its own (6.12), never an application a person updates."""

    main: Path
    """The checkout's ``main.py``."""
    python: Path
    folder: Path
    """The session's ComfyUI folders go below it: ``input``, ``output``, ``temp``, ``user``."""
    models_config: Path | None = None
    """``--extra-model-paths-config``: the show's model folders."""
    node_packs: tuple[str, ...] = ()
    """The custom node folders reviewed for the show; every other one stays unloaded."""
    extra_args: tuple[str, ...] = field(default=())

    @property
    def input_dir(self) -> Path:
        return self.folder / "input"

    @property
    def output_dir(self) -> Path:
        return self.folder / "output"

    def command(self, port: int) -> list[str]:
        command = [
            str(self.python),
            str(self.main),
            "--listen",
            "127.0.0.1",
            "--port",
            str(port),
            "--input-directory",
            str(self.input_dir),
            "--output-directory",
            str(self.output_dir),
            "--temp-directory",
            str(self.folder / "temp"),
            "--user-directory",
            str(self.folder / "user"),
            # No graph in the files it writes: they are the client's as written (6.12).
            "--disable-metadata",
            "--disable-auto-launch",
            # Only the reviewed packs: a node pack is arbitrary Python with the GPU.
            "--disable-all-custom-nodes",
        ]
        if self.node_packs:
            command += ["--whitelist-custom-nodes", *self.node_packs]
        if self.models_config is not None:
            command += ["--extra-model-paths-config", str(self.models_config)]
        return command + list(self.extra_args)


def free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
        probe.bind(("127.0.0.1", 0))
        return int(probe.getsockname()[1])


_tied = False


def tie_children_to_this_process() -> None:
    """Every process this one starts from now on ends when this one does, however it ends.

    A ComfyUI left behind by a worker that was killed holds its GPU memory and its port, and
    nothing else would stop it: the supervisor's reap (taskkill /T) finds it only while the
    worker is alive to be its parent. On Windows this process joins a job object that kills
    what is in it when its last handle closes, which is this process's own at its exit; a
    child started after that is in the job from its start, and so is the interpreter a venv's
    launcher starts in turn. On Linux each child asks for SIGKILL when its parent dies
    (``prctl``, in ``preexec``). Elsewhere nothing is done."""
    global _tied
    if _tied or sys.platform != "win32":
        return
    import ctypes
    from ctypes import wintypes

    class _Limits(ctypes.Structure):
        _fields_ = [
            ("PerProcessUserTimeLimit", ctypes.c_int64),
            ("PerJobUserTimeLimit", ctypes.c_int64),
            ("LimitFlags", wintypes.DWORD),
            ("MinimumWorkingSetSize", ctypes.c_size_t),
            ("MaximumWorkingSetSize", ctypes.c_size_t),
            ("ActiveProcessLimit", wintypes.DWORD),
            ("Affinity", ctypes.c_size_t),
            ("PriorityClass", wintypes.DWORD),
            ("SchedulingClass", wintypes.DWORD),
        ]

    class _IoCounters(ctypes.Structure):
        _fields_ = [(name, ctypes.c_uint64) for name in (
            "ReadOperationCount", "WriteOperationCount", "OtherOperationCount",
            "ReadTransferCount", "WriteTransferCount", "OtherTransferCount",
        )]

    class _ExtendedLimits(ctypes.Structure):
        _fields_ = [
            ("BasicLimitInformation", _Limits),
            ("IoInfo", _IoCounters),
            ("ProcessMemoryLimit", ctypes.c_size_t),
            ("JobMemoryLimit", ctypes.c_size_t),
            ("PeakProcessMemoryUsed", ctypes.c_size_t),
            ("PeakJobMemoryUsed", ctypes.c_size_t),
        ]

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.CreateJobObjectW.restype = wintypes.HANDLE
    kernel32.GetCurrentProcess.restype = wintypes.HANDLE
    job = kernel32.CreateJobObjectW(None, None)
    if not job:
        log.error("could not create a job object; a ComfyUI may outlive a killed worker")
        return
    limits = _ExtendedLimits()
    limits.BasicLimitInformation.LimitFlags = 0x2000  # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
    extended_limit_information = 9
    if not kernel32.SetInformationJobObject(
        wintypes.HANDLE(job), extended_limit_information, ctypes.byref(limits), ctypes.sizeof(limits)
    ) or not kernel32.AssignProcessToJobObject(
        wintypes.HANDLE(job), wintypes.HANDLE(kernel32.GetCurrentProcess())
    ):
        log.error("could not join a job object; a ComfyUI may outlive a killed worker")
        return
    _tied = True  # the handle is left open on purpose: its closing at exit is the kill


def _parent_death_signal() -> Callable[[], None] | None:
    """What the child runs before ComfyUI (Linux): ``SIGKILL`` when the worker dies. Looked
    up here, in the parent: a forked child of a process with threads must import nothing and
    load nothing, or it can hang on a lock another thread held at the fork."""
    if sys.platform != "linux":
        return None
    import ctypes

    prctl = ctypes.CDLL(None, use_errno=True).prctl
    kill = int(signal.SIGKILL)

    def die_with_parent() -> None:
        prctl(1, kill)  # PR_SET_PDEATHSIG

    return die_with_parent


_DIE_WITH_PARENT = _parent_death_signal()


def _child_environment() -> dict[str, str]:
    """The worker's environment without its bearer token: ComfyUI has no use for it, and a
    node pack would read it."""
    environment = dict(os.environ)
    environment.pop("VFX_SIDECAR_AUTH_TOKEN", None)
    return environment


class ComfyProcess:
    def __init__(self, options: ComfyOptions) -> None:
        self.options = options
        self.client: ComfyClient | None = None
        self.port: int | None = None
        self.starts = 0
        """How many ComfyUI processes this worker has started."""
        self.exits = 0
        self.failed_starts = 0
        """Starts in a row that exited before ComfyUI answered."""
        self.last_exit_code: int | None = None
        self._process: subprocess.Popen[bytes] | None = None
        self._ready = asyncio.Event()
        self._stopping = False
        self._task: asyncio.Task[None] | None = None
        self._log: Path = options.folder / "comfyui.log"

    @property
    def server_url(self) -> str:
        return f"http://127.0.0.1:{self.port}" if self.port is not None else ""

    @property
    def is_ready(self) -> bool:
        return self._ready.is_set()

    def start(self) -> None:
        tie_children_to_this_process()
        self._task = asyncio.create_task(self._keep_alive())

    async def ready(self) -> ComfyClient:
        """The client of a ComfyUI that answers, once there is one. Raises ``ComfyWontStart``
        while ComfyUI keeps exiting before it answers (a wrong Python, a missing package)."""
        while True:
            if not self._ready.is_set() and self.failed_starts >= GIVE_UP_STARTS:
                raise ComfyWontStart(self.failed_starts, self.last_exit_code)
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(self._ready.wait(), READY_POLL_S * 4)
            if self._ready.is_set() and self.client is not None:
                return self.client

    def gone(self) -> None:
        """A call found ComfyUI gone (a request failed, or its WebSocket closed): calls wait
        until the watcher has a ComfyUI that answers again, this one if it still does. Not
        judged by the process: on Windows a venv's launcher outlives its interpreter."""
        self._ready.clear()

    async def stop(self) -> None:
        self._stopping = True
        self._ready.clear()
        if self._task is not None:
            self._task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._task
        await asyncio.to_thread(self.end_now)

    async def _keep_alive(self) -> None:
        pause = RESTART_PAUSE_S[0]
        while not self._stopping:
            began = time.monotonic()
            became_ready = await self._run_once()
            if self._stopping:
                return
            self.exits += 1
            self.failed_starts = 0 if became_ready else self.failed_starts + 1
            self.last_exit_code = self._process.returncode if self._process is not None else None
            log.error(
                "ComfyUI exited (code %s) after %.1f s; starting it again",
                self.last_exit_code,
                time.monotonic() - began,
            )
            pause = RESTART_PAUSE_S[0] if became_ready else min(pause * 2, RESTART_PAUSE_S[1])
            await asyncio.sleep(pause)

    async def _run_once(self) -> bool:
        """Start one ComfyUI and return once it has exited: whether it ever answered."""
        try:
            self._spawn()
        except OSError as error:
            # A Python that cannot run, a folder that cannot be made: a start that failed,
            # counted as one, so calls are told (``ComfyWontStart``) and the watcher retries.
            log.error("could not start ComfyUI: %s", error)
            self._process = None
            self.starts += 1
            return False
        self.starts += 1
        client = ComfyClient(self.server_url)
        became_ready = False
        try:
            while self._process.poll() is None:
                if not self._ready.is_set() and await client.ready():
                    became_ready = True
                    self.client = client
                    self._ready.set()
                await asyncio.sleep(READY_POLL_S)
        finally:
            self._ready.clear()
            self.client = None
            await client.close()
        return became_ready

    def _spawn(self) -> None:
        for folder in ("input", "output", "temp", "user"):
            (self.options.folder / folder).mkdir(parents=True, exist_ok=True)
        self.port = free_port()
        command = self.options.command(self.port)
        flags = subprocess.CREATE_NEW_PROCESS_GROUP if sys.platform == "win32" else 0
        with open(self._log, "ab") as out:
            self._process = subprocess.Popen(
                command,
                cwd=self.options.main.parent,
                stdin=subprocess.DEVNULL,
                stdout=out,
                stderr=subprocess.STDOUT,
                env=_child_environment(),
                creationflags=flags,
                start_new_session=sys.platform != "win32",
                preexec_fn=_DIE_WITH_PARENT,
            )

    def close_now(self) -> None:
        """From a hook that cannot await (``closed``): no restart, and the ComfyUI gone."""
        self._stopping = True
        self._ready.clear()
        if self._task is not None:
            self._task.cancel()
        self.end_now()

    def end_now(self) -> None:
        """Stop the ComfyUI and every process it started (on Windows a venv's ``python.exe``
        is a launcher with the real interpreter as its child). Blocking: ``closed`` cannot
        await."""
        process, self._process = self._process, None
        if process is None or process.poll() is not None:
            return
        if sys.platform == "win32":
            subprocess.run(
                ["taskkill", "/T", "/F", "/PID", str(process.pid)],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                check=False,
            )
        else:
            with contextlib.suppress(ProcessLookupError):
                os.killpg(process.pid, signal.SIGKILL)
        with contextlib.suppress(subprocess.TimeoutExpired):
            process.wait(STOP_GRACE_S)

