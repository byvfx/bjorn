"""The NDJSON JSON-RPC 2.0 server every sidecar shares (spec section 6).

One JSON object per line, in both directions. Each request runs as its own task, so
``worker.ping`` and ``worker.cancel`` are answered while a cook is in flight.

Four rules live here and nowhere else:

- On TCP, ``meta.auth_token`` must be the process's bearer token, or the request is answered
  ``-32600`` with detail ``UNAUTHORIZED`` (ADR-021). A Unix socket is 0600 and needs none.

- One mutating call in flight per sidecar; a second fails fast with ``-32005`` (BUSY_LOCKED).
- A mutation already applied under an ``idempotency_key`` is not applied again: the replay
  gets ``-32006`` (IDEMPOTENCY_HIT) with the first result in ``error.data.cached_result``, and
  no ``result`` (ADR-010).
- A call that outlives ``meta.timeout_ms`` is cancelled and answered ``-32003`` (COOK_TIMEOUT).

And one more since Phase 2 (6.9, ADR-032): a call cancelled while its DCC work ran and could
not be stopped is answered, and then the process ends (exit code ``EXIT_ABANDONED``): the
supervisor's respawn restores the checkpoint, which is the only way back to the scene as it
was.
"""

from __future__ import annotations

import asyncio
import contextlib
import enum
import hmac
import json
import logging
import os
import socket
import stat
from collections.abc import Callable, Coroutine
from dataclasses import dataclass
from typing import Any

from pydantic import TypeAdapter, ValidationError
from vfx_contracts._base import ContractModel
from vfx_contracts.rpc_protocol import (
    PARAMS_MODELS,
    RESULT_MODELS,
    JsonRpcId,
    WorkerCancelParams,
    WorkerCancelResult,
    WorkerPingResult,
)

from .config import SidecarConfig
from .errors import ErrorCode, RpcError
from .idempotency import IdempotencyCache
from .worker import CallContext, Send, SidecarWorker

log = logging.getLogger("vfx_sidecar")

MAX_LINE_BYTES = 16 * 1024 * 1024
"""One message may be this long: a USD prim listing or a workflow graph is one line."""

EXIT_ABANDONED = 70
"""The exit code of a process that ended itself after a cancelled call it could not stop."""

_SCENE_HANDLERS = {
    "scene.open": "scene_open",
    "scene.inspect": "scene_inspect",
    "scene.mutate": "scene_mutate",
    "scene.validate": "scene_validate",
    "scene.checkpoint": "scene_checkpoint",
}
_REQUEST_KEYS = frozenset({"jsonrpc", "id", "method", "params"})


class CallMode(enum.Enum):
    READ = "read"
    """No lock: answered even while a mutation is in flight."""
    EXCLUSIVE = "exclusive"
    """Holds the mutation lock. Runs every time it is asked."""
    IDEMPOTENT = "idempotent"
    """Holds the mutation lock, and its result is cached by ``idempotency_key``."""


def call_mode(method: str, params: Any) -> CallMode:
    """How a request is run.

    scene.open reloads, and a rollback restores, whenever asked: repeating either lands on the
    same state, so neither is cached. A dry run applies nothing, so there is nothing to replay.
    """
    if method == "scene.open":
        return CallMode.EXCLUSIVE
    if method == "scene.mutate":
        return CallMode.EXCLUSIVE if params.dry_run else CallMode.IDEMPOTENT
    if method == "scene.checkpoint":
        return {
            "create": CallMode.IDEMPOTENT,
            "rollback": CallMode.EXCLUSIVE,
            "list": CallMode.READ,
        }[params.action]
    return CallMode.READ


@dataclass
class _ActiveTask:
    task_id: str
    seq: int
    method: str
    task: asyncio.Future[Any] | None = None


_REQUEST_ID = TypeAdapter(JsonRpcId)


def _request_id(value: Any) -> str | int:
    """The id as the contract reads it (``1.0`` is ``1``), or INVALID_REQUEST."""
    try:
        return _REQUEST_ID.validate_python(value, strict=True)
    except ValidationError:
        raise RpcError(ErrorCode.INVALID_REQUEST) from None


def _not_json(constant: str) -> Any:
    # json.loads would take NaN, Infinity and -Infinity. They are not JSON: a host written in
    # another language can't read them back, and no response holding one could be sent.
    raise ValueError(f"{constant} is not JSON")


# The pydantic error types whose message is made of the model's side alone (what was expected),
# or is written by a validator in vfx_contracts (value_error): those must never quote a value.
_INPUT_FREE_ERRORS = frozenset(
    {
        "missing",
        "extra_forbidden",
        "value_error",
        "string_type",
        "int_type",
        "float_type",
        "bool_type",
        "dict_type",
        "list_type",
        "model_type",
        "none_required",
        "too_short",
        "too_long",
        "string_too_short",
        "string_too_long",
        "string_pattern_mismatch",
        "greater_than",
        "greater_than_equal",
        "less_than",
        "less_than_equal",
        "multiple_of",
        "finite_number",
        "literal_error",
        "int_parsing",
        "int_from_float",
        "float_parsing",
        "bool_parsing",
        "union_tag_not_found",
    }
)


def _params_errors(error: ValidationError) -> list[dict[str, str]]:
    # Where and why, never the offending value: params may carry meta.auth_token. Dropping
    # `input` is not enough, because pydantic writes some messages from what was sent (an
    # unknown `op` is quoted in union_tag_invalid). So a message goes out only for the types
    # known to be free of input; any other error is named by its type.
    errors = []
    for item in error.errors(include_input=False, include_url=False)[:10]:
        kind = item["type"]
        if kind in _INPUT_FREE_ERRORS:
            message = item["msg"]
        elif kind == "union_tag_invalid":
            expected = item.get("ctx", {}).get("expected_tags", "")
            message = f"Input tag is not one of the expected tags: {expected}"
        else:
            message = kind
        errors.append({"loc": ".".join(str(part) for part in item["loc"]), "msg": message})
    return errors


class SidecarServer:
    def __init__(
        self,
        worker: SidecarWorker,
        *,
        cache: IdempotencyCache | None = None,
        end_process: Callable[[int], Any] = os._exit,
    ) -> None:
        self.worker = worker
        self._end_process = end_process
        """How the process ends after an abandoned call. ``os._exit`` and not ``sys.exit``:
        a thread is still inside the DCC and would keep the interpreter from leaving."""
        self._doomed: set[asyncio.Task[Any]] = set()
        """The request tasks whose answer is the last thing this process sends."""
        self.cache = cache if cache is not None else IdempotencyCache()
        self.endpoint: str | None = None
        self._active: _ActiveTask | None = None
        self._seq = 0
        self._calls: set[asyncio.Task[None]] = set()
        self._writers: set[asyncio.StreamWriter] = set()
        self._server: asyncio.Server | None = None
        self._socket_path: str | None = None
        self._auth_token: str | None = None

    @property
    def active_task_id(self) -> str | None:
        return self._active.task_id if self._active else None

    # --- lifecycle ---

    async def start(self, config: SidecarConfig) -> str:
        """Listen as the config says; returns the endpoint (``unix://...`` or ``tcp://...``)."""
        if config.socket_path:
            self._auth_token = None  # the socket's 0600 mode keeps other users out
        elif config.auth_token:
            self._auth_token = config.auth_token
        else:
            raise RuntimeError("a sidecar on TCP needs a bearer token (VFX_SIDECAR_AUTH_TOKEN)")
        await self.worker.startup()
        if config.socket_path:
            self._server = await self._listen_unix(config.socket_path)
            self.endpoint = config.endpoint()
        else:
            self._server = await asyncio.start_server(
                self._on_connection,
                host=config.tcp_host,
                port=config.tcp_port,
                limit=MAX_LINE_BYTES,
            )
            self.endpoint = config.endpoint(self._server.sockets[0].getsockname()[1])
        return self.endpoint

    async def _listen_unix(self, path: str) -> asyncio.Server:
        if not hasattr(asyncio, "start_unix_server"):
            raise RuntimeError("Unix sockets are not available here: use --tcp-port")
        with contextlib.suppress(FileNotFoundError):
            if stat.S_ISSOCK(os.stat(path).st_mode):
                os.unlink(path)  # a stale socket from a run that did not clean up
        # 0600 from the moment it exists (section 6.1). The umask is the process's: it is
        # held only around the bind, which does not await, so no other task (a worker making
        # its folders) runs under it.
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        try:
            previous_umask = os.umask(0o177)
            try:
                sock.bind(path)
            finally:
                os.umask(previous_umask)
            os.chmod(path, 0o600)
            server = await asyncio.start_unix_server(self._on_connection, sock=sock, limit=MAX_LINE_BYTES)
        except BaseException:
            sock.close()
            raise
        self._socket_path = path
        return server

    async def close(self) -> None:
        if self._server is not None:
            self._server.close()
        calls = list(self._calls)
        for call in calls:
            call.cancel()
        await asyncio.gather(*calls, return_exceptions=True)
        for writer in list(self._writers):
            writer.close()  # ends that connection's read loop
        if self._server is not None:
            with contextlib.suppress(asyncio.CancelledError):
                await self._server.wait_closed()
            self._server = None
        if self._socket_path:
            with contextlib.suppress(OSError):
                os.unlink(self._socket_path)
            self._socket_path = None
        self.worker.closed()

    # --- one connection ---

    async def _on_connection(
        self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        write_lock = asyncio.Lock()
        pending: set[asyncio.Task[None]] = set()
        self._writers.add(writer)

        async def send(message: dict[str, Any]) -> None:
            line = json.dumps(message, allow_nan=False, separators=(",", ":")).encode() + b"\n"
            async with write_lock:
                if writer.is_closing():
                    return  # the host went away; the call itself still runs to its end
                with contextlib.suppress(ConnectionError, OSError):
                    writer.write(line)
                    await writer.drain()

        try:
            while True:
                try:
                    line = await reader.readline()
                except ValueError:  # a line over MAX_LINE_BYTES: the stream can't be resynced
                    await send(self._error_response(None, RpcError(ErrorCode.INVALID_REQUEST)))
                    break
                except (ConnectionError, OSError):
                    break
                if not line:
                    break
                if not line.strip():
                    continue
                call = asyncio.create_task(self._handle_line(line, send))
                for registry in (pending, self._calls):
                    registry.add(call)
                    call.add_done_callback(registry.discard)
            # The host stopped sending. Answer what it already asked before hanging up.
            if pending:
                await asyncio.gather(*pending, return_exceptions=True)
        finally:
            self._writers.discard(writer)
            writer.close()
            with contextlib.suppress(ConnectionError, OSError):
                await writer.wait_closed()

    # --- one request ---

    @staticmethod
    def _error_response(request_id: Any, error: RpcError) -> dict[str, Any]:
        return {"jsonrpc": "2.0", "id": request_id, "error": error.to_error_object()}

    async def _handle_line(self, line: bytes, send: Send) -> None:
        response = await self._respond(line, send)
        if response is None:
            return
        try:
            await send(response)
        except ValueError:  # a NaN or an infinity in a result: it can't go on the wire
            log.error("the response to request %r was not JSON", response["id"])
            await send(self._error_response(response["id"], RpcError(ErrorCode.INTERNAL_ERROR)))
        if asyncio.current_task() in self._doomed:
            await self._end()

    async def _end(self) -> None:
        """After the answer to an abandoned call: a thread is still inside a DCC call nothing
        can stop, with the scene half changed. Ending the process is the 6.3 and 6.5 answer
        (kill and reload the checkpoint), done from inside since only the worker knows."""
        log.error(
            "ending the process: a cancelled call left DCC work running that cannot be "
            "stopped; the supervisor's respawn restores the checkpoint"
        )
        for writer in list(self._writers):
            writer.close()  # what was written is sent before the socket closes
            with contextlib.suppress(ConnectionError, OSError, TimeoutError):
                await asyncio.wait_for(writer.wait_closed(), timeout=2.0)
        for handler in logging.getLogger().handlers:
            with contextlib.suppress(Exception):
                handler.flush()
        self._end_process(EXIT_ABANDONED)

    async def _respond(self, line: bytes, send: Send) -> dict[str, Any] | None:
        """The response to one line, or ``None`` for a notification."""
        request_id: Any = None
        try:
            try:
                message = json.loads(line, parse_constant=_not_json)
            except ValueError:
                raise RpcError(ErrorCode.PARSE_ERROR) from None
            if not isinstance(message, dict):  # batches are not part of the NDJSON framing
                raise RpcError(ErrorCode.INVALID_REQUEST)
            if "id" not in message:
                return None  # a notification: JSON-RPC forbids answering it
            request_id = _request_id(message["id"])
            if (
                message.get("jsonrpc") != "2.0"
                or not isinstance(message.get("method"), str)
                or not _REQUEST_KEYS.issuperset(message)
            ):
                raise RpcError(ErrorCode.INVALID_REQUEST)
            result = await self._call(message["method"], message.get("params"), send)
        except RpcError as error:
            return self._error_response(request_id, error)
        except Exception:  # a handler bug answers the host; it does not drop the connection
            log.exception("unhandled error in a request handler")
            return self._error_response(request_id, RpcError(ErrorCode.INTERNAL_ERROR))
        return {"jsonrpc": "2.0", "id": request_id, "result": result}

    def _authenticate(self, raw_params: Any) -> None:
        """On TCP, ``meta.auth_token`` must be this process's token (ADR-021). Checked on the
        raw params, before the method is looked up or the params validated, so a caller
        without the token learns nothing about either."""
        if self._auth_token is None:
            return
        meta = raw_params.get("meta") if isinstance(raw_params, dict) else None
        sent = meta.get("auth_token") if isinstance(meta, dict) else None
        if not isinstance(sent, str) or not hmac.compare_digest(
            sent.encode("utf-8", "surrogatepass"), self._auth_token.encode("utf-8")
        ):
            raise RpcError(ErrorCode.INVALID_REQUEST, "UNAUTHORIZED")

    async def _call(self, method: str, raw_params: Any, send: Send) -> dict[str, Any]:
        self._authenticate(raw_params)
        params_model = PARAMS_MODELS.get(method)
        if params_model is None:
            raise RpcError(ErrorCode.METHOD_NOT_FOUND)
        try:
            params: Any = params_model.model_validate(raw_params)
        except ValidationError as error:
            raise RpcError(ErrorCode.INVALID_PARAMS, errors=_params_errors(error)) from None
        if params.meta.auth_token is not None:
            # Checked; a handler has no use for it, and one that logs its meta must not leak it.
            params = params.model_copy(
                update={"meta": params.meta.model_copy(update={"auth_token": None})}
            )
        meta = params.meta

        if method == "worker.ping":
            return self._ping().to_wire()
        if method == "worker.cancel":
            return self._cancel(params).to_wire()

        handler = getattr(self.worker, _SCENE_HANDLERS[method])
        mode = call_mode(method, params)
        if mode is CallMode.READ:
            ctx = CallContext(meta=meta, cache=self.cache)
            try:
                return self._wire(
                    method, await self._run(handler(params, ctx), meta.timeout_ms, None)
                )
            finally:
                self._note_abandoned(ctx)

        # The lock first, then the cache. The call in flight may be about to drop keys (a
        # scene.open, a rollback): a replay answered from the cache now could say "applied"
        # for work that call is discarding. BUSY_LOCKED makes the host ask again afterwards.
        # No await between this check and taking the lock: the two are one step.
        if self._active is not None:
            raise RpcError(ErrorCode.BUSY_LOCKED)
        if mode is CallMode.IDEMPOTENT:
            cached = self.cache.get(method, meta.idempotency_key)
            if cached is not None:
                raise RpcError(
                    ErrorCode.IDEMPOTENCY_HIT,
                    idempotency_key=meta.idempotency_key,
                    cached_result=cached,
                )
        self._seq += 1
        active = _ActiveTask(task_id=f"tsk_{self._seq:06d}", seq=self._seq, method=method)
        self._active = active
        ctx = CallContext(
            meta=meta, cache=self.cache, task_id=active.task_id, seq=active.seq, send=send
        )
        try:
            result = self._wire(
                method, await self._run(handler(params, ctx), meta.timeout_ms, active)
            )
            if method == "scene.open":
                # The scene was reloaded: nothing applied before is in it. A rollback to a
                # checkpoint the worker kept brings that checkpoint's keys back with its scene.
                self.cache.clear()
            if mode is CallMode.IDEMPOTENT:
                self.cache.put(method, meta.idempotency_key, result, active.seq)
            try:
                self.worker.committed()
            except Exception:
                # The mutation is applied and cached: answering an error now would make the
                # host treat done work as failed. The checkpoint file stays one call behind.
                log.exception("the committed() hook failed after %s", method)
        finally:
            self._active = None
            self._note_abandoned(ctx)
        return result

    def _note_abandoned(self, ctx: CallContext) -> None:
        if ctx.abandoned:
            task = asyncio.current_task()
            if task is not None:
                self._doomed.add(task)

    @staticmethod
    def _wire(method: str, result: Any) -> dict[str, Any]:
        model = RESULT_MODELS[method]
        if not isinstance(result, ContractModel):
            result = model.model_validate(result)
        elif not isinstance(result, model):
            raise TypeError(f"{method} returned {type(result).__name__}, not {model.__name__}")
        return result.to_wire()

    async def _run(
        self, handler: Coroutine[Any, Any, Any], timeout_ms: int, active: _ActiveTask | None
    ) -> Any:
        task = asyncio.ensure_future(handler)
        if active is not None:
            active.task = task
        try:
            done, _ = await asyncio.wait({task}, timeout=timeout_ms / 1000)
            if not done:
                task.cancel()
                await asyncio.wait({task})
                if task.cancelled() or task.exception() is not None:
                    raise RpcError(ErrorCode.COOK_TIMEOUT, timeout_ms=timeout_ms)
                return task.result()  # it finished while being cancelled: the work stands
            if task.cancelled():  # worker.cancel
                raise RpcError(ErrorCode.DCC_SCENE_ERROR, "CANCELLED")
            return task.result()
        finally:
            if not task.done():
                task.cancel()

    # --- worker.* ---

    def _ping(self) -> WorkerPingResult:
        vram = self.worker.vram_mb()
        # Left out, not None, where there is no GPU to report: the models refuse a null there.
        gpu = {"vram_free_mb": vram[0], "vram_total_mb": vram[1]} if vram else {}
        return WorkerPingResult(
            status="busy" if self._active else "warm",
            version=self.worker.version,
            pid=os.getpid(),
            active_task_id=self.active_task_id,
            **gpu,
        )

    def _cancel(self, params: WorkerCancelParams) -> WorkerCancelResult:
        """Cooperative: asks the task to stop. The cancelled call itself answers its host with
        ``-32001`` (detail ``CANCELLED``) once it has put the scene back."""
        active = self._active
        cancelled = bool(
            active
            and active.task_id == params.task_id
            and active.task is not None
            and not active.task.done()
            and active.task.cancel()
        )
        return WorkerCancelResult(task_id=params.task_id, cancelled=cancelled)
