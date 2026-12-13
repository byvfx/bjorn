"""ComfyUI's HTTP and WebSocket API, as measured on ComfyUI 0.44.0 (spec section 6.12).

One ``ComfyClient`` talks to one ComfyUI. The ComfyUI is the worker's own, with its folders in
the session's scratch dir, so a plate is copied into its input folder and an output read from
its output folder, by the worker. The WebSocket (``/ws?clientId=``) carries a run's progress
and its end; ``run`` waits on it.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import time
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any

import aiohttp

__all__ = [
    "ComfyClient",
    "ComfyGone",
    "ExecutionFailed",
    "HistoryMissing",
    "PromptRefused",
    "RunEnded",
]

HTTP_TIMEOUT_S = 30.0
HISTORY_WAIT_S = 10.0
"""How long a succeeded prompt's history may take to appear."""
HISTORY_POLL_S = 0.05
LATE_INTERRUPT_S = (0.5, 2.0)
"""After a cancel that came while a prompt was being sent: when to ask again that it stop."""


class ComfyGone(Exception):
    """ComfyUI cannot be reached, or its WebSocket closed while a run was waiting on it."""


class PromptRefused(Exception):
    """``POST /prompt`` answered 400: the graph was refused before anything ran. ``body`` is
    ComfyUI's answer, ``{"error": {...}, "node_errors": {...}}``."""

    def __init__(self, body: dict[str, Any]) -> None:
        self.body = body
        error = body.get("error") if isinstance(body.get("error"), dict) else {}
        super().__init__(str(error.get("type") or "prompt refused"))


class HistoryMissing(Exception):
    """ComfyUI said a prompt succeeded and wrote no history for it in time: its outputs are
    unknown."""

    def __init__(self, prompt_id: str) -> None:
        self.prompt_id = prompt_id
        super().__init__(f"no history for {prompt_id}")


class ExecutionFailed(Exception):
    """A run sent ``execution_error``; ``data`` is that message's data."""

    def __init__(self, data: dict[str, Any]) -> None:
        self.data = data
        super().__init__(str(data.get("exception_type") or "execution error"))


@dataclass
class RunEnded:
    """How a run ended, from its WebSocket messages and then its history."""

    prompt_id: str
    status: str
    """``success``, ``error`` or ``interrupted``."""
    outputs: list[dict[str, Any]] = field(default_factory=list)
    """Each file a save node reported: ``{node_id, filename, subfolder, type}``."""
    cached_nodes: list[str] = field(default_factory=list)


Progress = Callable[[int, int, str], Awaitable[None]]
"""``(value, max, node_id)`` for each ``progress`` message of the run."""


class ComfyClient:
    def __init__(self, base_url: str) -> None:
        self.base_url = base_url.rstrip("/")
        self.client_id = uuid.uuid4().hex
        self._session: aiohttp.ClientSession | None = None
        self._ws: aiohttp.ClientWebSocketResponse | None = None
        self._reader: asyncio.Task[None] | None = None
        self._waiters: dict[str, asyncio.Queue[dict[str, Any] | None]] = {}
        self._object_info: dict[str, Any] | None = None
        self._late: set[asyncio.Task[None]] = set()

    async def close(self) -> None:
        for task in list(self._late):
            task.cancel()
        if self._reader is not None:
            self._reader.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await self._reader
            self._reader = None
        if self._ws is not None:
            await self._ws.close()
            self._ws = None
        if self._session is not None:
            await self._session.close()
            self._session = None

    def forget(self) -> None:
        """What ComfyUI said of its nodes may have changed: a model added to its folders."""
        self._object_info = None

    # --- HTTP ---

    def _http(self) -> aiohttp.ClientSession:
        if self._session is None or self._session.closed:
            self._session = aiohttp.ClientSession(
                timeout=aiohttp.ClientTimeout(total=HTTP_TIMEOUT_S)
            )
        return self._session

    async def _json(self, method: str, path: str, **kwargs: Any) -> tuple[int, Any]:
        try:
            async with self._http().request(method, self.base_url + path, **kwargs) as response:
                body = await response.read()
                status = response.status
        except (TimeoutError, aiohttp.ClientError, OSError) as error:
            raise ComfyGone(type(error).__name__) from None
        if not body:
            return status, None
        try:
            return status, json.loads(body)
        except ValueError:
            return status, None

    async def ready(self) -> bool:
        """Whether ComfyUI answers at all, without raising."""
        try:
            status, _ = await self._json("GET", "/system_stats")
        except ComfyGone:
            return False
        return status == 200

    async def system_stats(self) -> dict[str, Any]:
        status, body = await self._json("GET", "/system_stats")
        if status != 200 or not isinstance(body, dict):
            raise ComfyGone(f"/system_stats answered {status}")
        return body

    async def object_info(self) -> dict[str, Any]:
        """Every node class, as ``/object_info`` lists them (2.1 MB measured): read once per
        ComfyUI process and kept."""
        if self._object_info is None:
            status, body = await self._json("GET", "/object_info")
            if status != 200 or not isinstance(body, dict):
                raise ComfyGone(f"/object_info answered {status}")
            self._object_info = body
        return self._object_info

    async def free(self, *, unload_models: bool, free_memory: bool) -> None:
        status, _ = await self._json(
            "POST", "/free", json={"unload_models": unload_models, "free_memory": free_memory}
        )
        if status != 200:
            raise ComfyGone(f"/free answered {status}")

    async def interrupt(self, prompt_id: str) -> None:
        """Stop the prompt if it runs, and take it off the queue if it waits (0.05 s
        measured). Never raises: it is what a cancel does on the way out."""
        with contextlib.suppress(ComfyGone):
            await self._json("POST", "/interrupt", json={"prompt_id": prompt_id})
        with contextlib.suppress(ComfyGone):
            await self._json("POST", "/queue", json={"delete": [prompt_id]})

    async def history(self, prompt_id: str) -> dict[str, Any] | None:
        """The prompt's history entry, or ``None`` while ComfyUI has written none."""
        status, body = await self._json("GET", f"/history/{prompt_id}")
        if status != 200 or not isinstance(body, dict):
            raise ComfyGone(f"/history answered {status}")
        entry = body.get(prompt_id)
        return entry if isinstance(entry, dict) else None

    # --- a run ---

    async def _connect(self) -> None:
        if self._ws is not None and not self._ws.closed and self._reader and not self._reader.done():
            return
        url = self.base_url.replace("http", "ws", 1) + f"/ws?clientId={self.client_id}"
        try:
            self._ws = await self._http().ws_connect(url, heartbeat=10.0)
        except (TimeoutError, aiohttp.ClientError, OSError) as error:
            raise ComfyGone(type(error).__name__) from None
        self._reader = asyncio.create_task(self._read(self._ws))

    async def _read(self, ws: aiohttp.ClientWebSocketResponse) -> None:
        try:
            async for message in ws:
                if message.type != aiohttp.WSMsgType.TEXT:
                    continue  # previews come as binary frames
                try:
                    event = json.loads(message.data)
                except ValueError:
                    continue
                data = event.get("data") if isinstance(event, dict) else None
                prompt_id = data.get("prompt_id") if isinstance(data, dict) else None
                queue = self._waiters.get(prompt_id) if isinstance(prompt_id, str) else None
                if queue is not None:
                    queue.put_nowait(event)
        finally:
            for queue in self._waiters.values():
                queue.put_nowait(None)  # the socket is gone: every run waiting on it ends

    async def run(
        self,
        prompt: dict[str, Any],
        progress: Progress | None = None,
        queued: Callable[[str], None] | None = None,
    ) -> RunEnded:
        """Queue ``prompt`` and wait for its end; ``queued`` is told its prompt id. Raises
        ``PromptRefused`` (nothing ran), ``ExecutionFailed``, or ``ComfyGone``. A cancel of the
        caller interrupts the prompt in ComfyUI before it is passed on."""
        await self._connect()
        # The id is the worker's (ComfyUI 0.44 takes a canonical UUID in `prompt_id`), so the
        # run's messages are listened for before it is queued: a fast run's progress and end
        # would otherwise come before the id they are filed under is known.
        prompt_id = str(uuid.uuid4())
        queue: asyncio.Queue[dict[str, Any] | None] = asyncio.Queue()
        self._waiters[prompt_id] = queue
        cached: list[str] = []
        posted = False
        try:
            status, body = await self._json(
                "POST",
                "/prompt",
                json={"prompt": prompt, "client_id": self.client_id, "prompt_id": prompt_id},
            )
            if status == 400 and isinstance(body, dict):
                raise PromptRefused(body)
            if status != 200 or not isinstance(body, dict) or body.get("prompt_id") != prompt_id:
                raise ComfyGone(f"/prompt answered {status}")
            posted = True
            if queued is not None:
                queued(prompt_id)
            while True:
                event = await queue.get()
                if event is None:
                    raise ComfyGone("the WebSocket closed")
                kind, data = event.get("type"), event.get("data") or {}
                if kind == "execution_cached":
                    cached = [str(node) for node in data.get("nodes") or []]
                elif kind == "progress" and progress is not None:
                    await progress(int(data.get("value", 0)), int(data.get("max", 0)), str(data.get("node")))
                elif kind == "execution_error":
                    raise ExecutionFailed(data)
                elif kind == "execution_interrupted":
                    return RunEnded(prompt_id, "interrupted", cached_nodes=cached)
                elif kind == "execution_success":
                    return self._ended(prompt_id, await self._finished(prompt_id), cached)
        except asyncio.CancelledError:
            await self.interrupt(prompt_id)
            if not posted:
                # Cancelled while the prompt was being sent: ComfyUI may queue it after the
                # interrupt went, and then run it with nobody watching. Asked again shortly.
                self._later(prompt_id)
            raise
        finally:
            self._waiters.pop(prompt_id, None)

    async def _finished(self, prompt_id: str) -> dict[str, Any]:
        """The history of a prompt ComfyUI said succeeded. It sends ``execution_success`` from
        inside the run and writes the history after it (``execution.py``, then ``task_done``
        in ``main.py``), so the entry can be missing for a moment."""
        deadline = time.monotonic() + HISTORY_WAIT_S
        while True:
            entry = await self.history(prompt_id)
            if entry is not None:
                return entry
            if time.monotonic() > deadline:
                raise HistoryMissing(prompt_id)
            await asyncio.sleep(HISTORY_POLL_S)

    def _later(self, prompt_id: str) -> None:
        async def again() -> None:
            for pause in LATE_INTERRUPT_S:
                await asyncio.sleep(pause)
                await self.interrupt(prompt_id)

        task = asyncio.create_task(again())
        self._late.add(task)
        task.add_done_callback(self._late.discard)

    @staticmethod
    def _ended(prompt_id: str, entry: dict[str, Any], cached: list[str]) -> RunEnded:
        status = entry.get("status") or {}
        messages = status.get("messages") or []
        for kind, data in messages:
            if kind == "execution_error":
                raise ExecutionFailed(data)
            if kind == "execution_cached" and not cached:
                cached = [str(node) for node in data.get("nodes") or []]
        if any(kind == "execution_interrupted" for kind, _ in messages):
            return RunEnded(prompt_id, "interrupted", cached_nodes=cached)
        outputs = []
        for node_id, produced in (entry.get("outputs") or {}).items():
            for item in produced.get("images") or []:
                outputs.append({
                    "node_id": str(node_id),
                    "filename": item.get("filename", ""),
                    "subfolder": item.get("subfolder", ""),
                    "type": item.get("type", "output"),
                })
        return RunEnded(prompt_id, "success", outputs=outputs, cached_nodes=cached)
