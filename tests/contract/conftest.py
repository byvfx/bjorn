"""Shared pieces of the Python contract tests: the fixture files, and a small NDJSON client that
checks every message a sidecar sends against the contracts."""

from __future__ import annotations

import asyncio
import contextlib
import itertools
import json
import secrets
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest
import vfx_contracts
from vfx_contracts.rpc_protocol import RESULT_MODELS
from vfx_mock_worker import FaultPlan, MockWorker
from vfx_sidecar_common import SidecarConfig, SidecarServer
from vfx_sidecar_common.server import MAX_LINE_BYTES

FIXTURES = Path(__file__).parent / "fixtures"
RPC = "rpc_protocol.v1.json"
CONTEXT_READ_BUDGET_S = 3.0
"""ADR-034: what the host's read of ``dcc_context`` may take on a crowded scene in a real
worker's test, a tenth of the 30 s the host gives the read. One that outlives that timeout
ends the worker (ADR-032)."""


@dataclass(frozen=True)
class Fixture:
    name: str
    kind: str
    schema: str
    definition: str
    why: str
    data: Any


def load_fixtures() -> list[Fixture]:
    """tests/contract/fixtures/{valid,invalid}/*.json; fixtures.ts reads the same files."""
    fixtures = []
    for kind in ("valid", "invalid"):
        for path in sorted((FIXTURES / kind).glob("*.json")):
            document = json.loads(path.read_text(encoding="utf-8"))
            fixtures.append(Fixture(name=path.stem, kind=kind, **document))
    return fixtures


def meta(key: str, *, timeout_ms: int = 5000) -> dict[str, Any]:
    return {
        "trace_id": "trc_contract_tests",
        "session_id": "pi_sess_mock_sh010",
        "idempotency_key": key,
        "timeout_ms": timeout_ms,
    }


class RpcClient:
    """One connection to a sidecar. Every line it receives must be a valid JsonRpcMessage for
    both the JSON Schema and the pydantic model; a result must also fit its method's model."""

    def __init__(
        self,
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
        auth_token: str | None = None,
    ) -> None:
        self.auth_token = auth_token
        """Sent in every request's ``meta.auth_token``: a sidecar on TCP requires it."""
        self._reader = reader
        self._writer = writer
        self._ids = itertools.count(1)
        self._methods: dict[Any, str] = {}
        self._waiting: dict[Any, asyncio.Future[dict[str, Any]]] = {}
        self.notifications: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
        self.unsolicited: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
        self.contract_violations: list[str] = []
        self._pump = asyncio.create_task(self._read())

    @classmethod
    async def connect(cls, endpoint: str, auth_token: str | None = None) -> RpcClient:
        scheme, _, address = endpoint.partition("://")
        if scheme == "unix":
            reader, writer = await asyncio.open_unix_connection(address, limit=MAX_LINE_BYTES)
        else:
            host, _, port = address.rpartition(":")
            reader, writer = await asyncio.open_connection(
                host.strip("[]"), int(port), limit=MAX_LINE_BYTES
            )
        return cls(reader, writer, auth_token)

    def meta(self, key: str, **meta_fields: Any) -> dict[str, Any]:
        """The common ``meta``, with this client's token when it has one."""
        token = {"auth_token": self.auth_token} if self.auth_token else {}
        return {**meta(key, **meta_fields), **token}

    async def _read(self) -> None:
        while line := await self._reader.readline():
            message = json.loads(line)
            for check in (vfx_contracts.validate_with_schema, vfx_contracts.validate_with_model):
                if not check(RPC, "JsonRpcMessage", message):
                    self.contract_violations.append(f"{check.__name__}: {message}")
            if "method" in message:
                await self.notifications.put(message)
                continue
            method = self._methods.pop(message.get("id"), None)
            if method and "result" in message:
                try:
                    RESULT_MODELS[method].model_validate(message["result"])
                except ValueError as error:
                    self.contract_violations.append(f"{method} result: {error}")
            waiter = self._waiting.pop(message.get("id"), None)
            if waiter is not None and not waiter.done():
                waiter.set_result(message)
            else:
                await self.unsolicited.put(message)

    def send(
        self, method: str, params: dict[str, Any] | None = None, *, key: str, **meta_fields: Any
    ):
        """Send a request without waiting; returns the future of its response."""
        request_id = next(self._ids)
        future: asyncio.Future[dict[str, Any]] = asyncio.get_running_loop().create_future()
        self._methods[request_id] = method
        self._waiting[request_id] = future
        request = {
            "jsonrpc": "2.0",
            "id": request_id,
            "method": method,
            "params": {"meta": self.meta(key, **meta_fields), **(params or {})},
        }
        self._writer.write(json.dumps(request).encode() + b"\n")
        return future

    async def call(
        self, method: str, params: dict[str, Any] | None = None, *, key: str, **meta_fields: Any
    ) -> dict[str, Any]:
        """Send a request and return its whole response object."""
        return await asyncio.wait_for(self.send(method, params, key=key, **meta_fields), 10)

    async def result(
        self, method: str, params: dict[str, Any] | None = None, *, key: str, **meta_fields: Any
    ) -> dict[str, Any]:
        """Send a request that must succeed; returns its result."""
        response = await self.call(method, params, key=key, **meta_fields)
        assert "error" not in response, response
        return response["result"]

    async def error(
        self,
        code: int,
        method: str,
        params: dict[str, Any] | None = None,
        *,
        key: str,
        **meta_fields: Any,
    ) -> dict[str, Any]:
        """Send a request that must fail with exactly this code; returns its error object."""
        response = await self.call(method, params, key=key, **meta_fields)
        assert "result" not in response, response
        assert response["error"]["code"] == code, response
        return response["error"]

    async def send_line(self, line: bytes) -> None:
        self._writer.write(line + b"\n")
        await self._writer.drain()

    async def next_notification(self) -> dict[str, Any]:
        return await asyncio.wait_for(self.notifications.get(), 10)

    async def next_unsolicited(self) -> dict[str, Any]:
        return await asyncio.wait_for(self.unsolicited.get(), 10)

    async def close(self) -> None:
        self._writer.close()
        with contextlib.suppress(ConnectionError, OSError):
            await self._writer.wait_closed()
        self._pump.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await self._pump


@dataclass
class Sidecar:
    worker: MockWorker
    server: SidecarServer
    endpoint: str
    connect: Callable[[], Any]


WORKFILE = "/shows/TEST_SHOW/sq010/sh010/mock/sh010_v001.mock"
TEST_ROOTS = ("/shows", "/usd", "/plates", "/comfy")
"""The jail's roots for the tests' made-up paths, besides the scratch dir. Nothing is written
under them: the mock only checks where a path resolves to."""


@pytest.fixture
async def start_sidecar(tmp_path: Path) -> AsyncIterator[Callable[..., Any]]:
    """Start a mock worker in this process on a free loopback port.

    ``await start_sidecar(faults=["vram_oom"], step_delay_s=0.05)`` returns a Sidecar;
    ``await sidecar.connect()`` opens a client. Everything is closed at teardown, and any
    message that broke the contracts fails the test there.
    """
    servers: list[SidecarServer] = []
    clients: list[RpcClient] = []

    async def start(
        *,
        faults: list[str] | None = None,
        step_delay_s: float = 0.0,
        allowed_roots: tuple[str, ...] = TEST_ROOTS,
        publish_prefixes: tuple[str, ...] | None = None,
    ) -> Sidecar:
        config = SidecarConfig(
            dcc="mock",
            shot="sh010",
            scratch_dir=tmp_path / "scratch",
            tcp_port=0,
            allowed_roots=tuple(Path(root) for root in allowed_roots),
            auth_token=secrets.token_urlsafe(24),
            **({"publish_prefixes": publish_prefixes} if publish_prefixes else {}),
        )
        worker = MockWorker(config, faults=FaultPlan(faults or []), step_delay_s=step_delay_s)
        server = SidecarServer(worker)
        endpoint = await server.start(config)
        servers.append(server)

        async def connect() -> RpcClient:
            client = await RpcClient.connect(endpoint, config.auth_token)
            clients.append(client)
            return client

        return Sidecar(worker=worker, server=server, endpoint=endpoint, connect=connect)

    yield start
    for client in clients:
        await client.close()
    for server in servers:
        await server.close()
    violations = [violation for client in clients for violation in client.contract_violations]
    assert not violations, violations


@pytest.fixture
async def client(start_sidecar: Callable[..., Any]) -> RpcClient:
    """A client of a plain mock worker with the test workfile open."""
    sidecar = await start_sidecar()
    rpc = await sidecar.connect()
    await rpc.result("scene.open", {"workfile": WORKFILE}, key="open")
    return rpc
