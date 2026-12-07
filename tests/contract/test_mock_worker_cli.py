"""The sidecar as a process: the startup flags of spec section 6.1 and the mock's fault flags."""

from __future__ import annotations

import asyncio
import os
import socket
import stat
import subprocess
import sys
from collections.abc import AsyncIterator, Callable
from pathlib import Path
from typing import Any

import pytest
from conftest import WORKFILE, RpcClient

WORKER = [sys.executable, "-m", "vfx_mock_worker"]


def free_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


async def connect(endpoint: str, process: subprocess.Popen[bytes]) -> RpcClient:
    for _ in range(200):
        try:
            return await RpcClient.connect(endpoint)
        except OSError:
            assert process.poll() is None, "the worker exited before it listened"
            await asyncio.sleep(0.05)
    raise AssertionError(f"nothing listening on {endpoint}")


@pytest.fixture
async def spawn(tmp_path: Path) -> AsyncIterator[Callable[..., Any]]:
    processes: list[subprocess.Popen[bytes]] = []
    clients: list[RpcClient] = []

    async def start(transport: list[str], endpoint: str, *flags: str, env: dict | None = None):
        command = [*WORKER, *transport, "--dcc", "mock", "--shot", "sh010"]
        command += ["--scratch-dir", str(tmp_path), *flags]
        process = subprocess.Popen(command, env={**os.environ, **(env or {})})
        processes.append(process)
        client = await connect(endpoint, process)
        clients.append(client)
        return client

    yield start
    for client in clients:
        await client.close()
    for process in processes:
        process.terminate()
        process.wait(timeout=10)
    violations = [violation for client in clients for violation in client.contract_violations]
    assert not violations, violations


async def test_tcp_worker_opens_its_workfile_and_takes_fault_flags(
    spawn: Callable[..., Any],
) -> None:
    port = free_port()
    client = await spawn(
        ["--tcp-host", "127.0.0.1", "--tcp-port", str(port)],
        f"tcp://127.0.0.1:{port}",
        "--workfile",
        WORKFILE,
        "--fault",
        "vram_oom:1",
        env={"MOCK_WORKER_FAULTS": "validation_failed"},
    )
    ping = await client.result("worker.ping", key="ping")
    assert (ping["status"], ping["version"], ping["active_task_id"]) == ("warm", "0.0.0", None)
    assert ping["pid"] != os.getpid()

    # --workfile was opened at startup: no scene.open needed.
    inspected = await client.result("scene.inspect", {"target": "/"}, key="inspect")
    assert inspected["workfile"] == WORKFILE

    queue = {"op": "queue_workflow", "workflow_uri": "/comfy/upscale.api.json"}
    await client.error(-32007, "scene.mutate", {"ops": [queue]}, key="gen")
    assert (await client.result("scene.mutate", {"ops": [queue]}, key="gen"))["applied_ops"] == 1
    await client.error(-32006, "scene.mutate", {"ops": [queue]}, key="gen")
    await client.error(-32002, "scene.validate", {"rules": ["missing_frames"]}, key="validate")


@pytest.mark.skipif(sys.platform == "win32", reason="Unix sockets: Linux and macOS (section 6.1)")
async def test_unix_socket_is_created_0600(spawn: Callable[..., Any], tmp_path: Path) -> None:
    path = tmp_path / "pi-mock-sh010.sock"
    client = await spawn(["--socket", str(path)], f"unix://{path}")
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    opened = await client.result("scene.open", {"workfile": WORKFILE}, key="open")
    assert opened["dcc"] == "mock"


@pytest.mark.parametrize(
    ("flags", "message"),
    [
        (["--tcp-port", "0", "--tcp-host", "0.0.0.0"], "--tcp-host must be loopback"),
        ([], "one of the arguments --socket --tcp-port is required"),
        (["--tcp-port", "0", "--socket", "/tmp/x.sock"], "not allowed with argument"),
        (["--tcp-port", "0", "--fault", "disk_full"], "unknown fault 'disk_full'"),
        (["--tcp-port", "0", "--fault", "vram_oom:0"], "fault count must be a positive integer"),
        (["--tcp-port", "70000"], "--tcp-port must be between 0 and 65535"),
    ],
)
def test_bad_flags_are_refused_at_startup(flags: list[str], message: str, tmp_path: Path) -> None:
    command = [*WORKER, "--dcc", "mock", "--shot", "sh010", "--scratch-dir", str(tmp_path), *flags]
    done = subprocess.run(command, capture_output=True, text=True, timeout=60)
    assert done.returncode == 2
    assert message in done.stderr


def test_dcc_flag_takes_the_six_documented_values(tmp_path: Path) -> None:
    command = [*WORKER, "--tcp-port", "0", "--shot", "sh010", "--scratch-dir", str(tmp_path)]
    done = subprocess.run([*command, "--dcc", "maya"], capture_output=True, text=True, timeout=60)
    assert done.returncode == 2
    assert "houdini, blender, nuke, usd, comfyui, mock" in done.stderr.replace("'", "")
