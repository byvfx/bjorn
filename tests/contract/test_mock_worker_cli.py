"""The sidecar as a process: the startup flags of spec section 6.1 and the mock's fault flags."""

from __future__ import annotations

import asyncio
import os
import secrets
import stat
import subprocess
import sys
from collections.abc import AsyncIterator, Callable
from pathlib import Path
from typing import Any

import pytest
from conftest import TEST_ROOTS, WORKFILE, RpcClient
from vfx_sidecar_common import AUTH_TOKEN_ENV, SidecarConfig

WORKER = [sys.executable, "-m", "vfx_mock_worker"]
ROOT_FLAGS = [flag for root in TEST_ROOTS for flag in ("--allowed-root", root)]


def token_env(token: str | None = None) -> dict[str, str]:
    """The environment without any token of the caller's, plus ``token`` when given."""
    env = {k: v for k, v in os.environ.items() if k != AUTH_TOKEN_ENV}
    return {**env, AUTH_TOKEN_ENV: token} if token else env


def listening_endpoint(process: subprocess.Popen[bytes]) -> str:
    """The endpoint the worker logs once it listens. With ``--tcp-port 0`` that line is the
    only place the port is known, and no free port has to be guessed beforehand."""
    assert process.stderr is not None
    for line in process.stderr:
        if b" listening on " in line:
            return line.rsplit(b" ", 1)[1].strip().decode()
    raise AssertionError("the worker exited before it listened")


@pytest.fixture
async def spawn(tmp_path: Path) -> AsyncIterator[Callable[..., Any]]:
    processes: list[subprocess.Popen[bytes]] = []
    clients: list[RpcClient] = []

    async def start(transport: list[str], *flags: str, env: dict | None = None):
        command = [*WORKER, *transport, "--dcc", "mock", "--shot", "sh010"]
        command += ["--scratch-dir", str(tmp_path), *ROOT_FLAGS, *flags]
        token = secrets.token_urlsafe(24) if "--tcp-port" in transport else None
        process = subprocess.Popen(
            command, env={**token_env(token), **(env or {})}, stderr=subprocess.PIPE
        )
        processes.append(process)
        endpoint = await asyncio.wait_for(asyncio.to_thread(listening_endpoint, process), 60)
        client = await RpcClient.connect(endpoint, token)
        clients.append(client)
        return client, endpoint

    yield start
    for client in clients:
        await client.close()
    for process in processes:
        process.terminate()
        process.wait(timeout=10)
        if process.stderr is not None:
            process.stderr.close()
    violations = [violation for client in clients for violation in client.contract_violations]
    assert not violations, violations


async def test_tcp_worker_opens_its_workfile_and_takes_fault_flags(
    spawn: Callable[..., Any],
) -> None:
    client, endpoint = await spawn(
        ["--tcp-host", "127.0.0.1", "--tcp-port", "0"],
        "--workfile",
        WORKFILE,
        "--fault",
        "vram_oom:1",
        env={"MOCK_WORKER_FAULTS": "validation_failed"},
    )
    assert endpoint.startswith("tcp://127.0.0.1:") and not endpoint.endswith(":0")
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
    client, endpoint = await spawn(["--socket", str(path)])
    assert endpoint == f"unix://{path}"
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    opened = await client.result("scene.open", {"workfile": WORKFILE}, key="open")
    assert opened["dcc"] == "mock"


@pytest.mark.parametrize(
    ("flags", "message"),
    [
        (["--tcp-port", "0", "--tcp-host", "0.0.0.0"], "--tcp-host must be loopback"),
        # A name, not an address: it binds 127.0.0.1 and ::1, on two ports when the port is 0.
        (["--tcp-port", "0", "--tcp-host", "localhost"], "--tcp-host must be loopback"),
        ([], "one of the arguments --socket --tcp-port is required"),
        (["--tcp-port", "0", "--socket", "/tmp/x.sock"], "not allowed with argument"),
        (["--tcp-port", "0", "--fault", "disk_full"], "unknown fault 'disk_full'"),
        (["--tcp-port", "0", "--fault", "vram_oom:0"], "fault count must be a positive integer"),
        (["--tcp-port", "70000"], "--tcp-port must be between 0 and 65535"),
        (["--tcp-port", "0", "--allowed-root", "shows"], "--allowed-root must be an absolute"),
        (["--tcp-port", "0", "--publish-prefix", ""], "--publish-prefix must not be empty"),
    ],
)
def test_bad_flags_are_refused_at_startup(flags: list[str], message: str, tmp_path: Path) -> None:
    command = [*WORKER, "--dcc", "mock", "--shot", "sh010", "--scratch-dir", str(tmp_path), *flags]
    done = subprocess.run(
        command, capture_output=True, text=True, timeout=60, env=token_env("t0ken")
    )
    assert done.returncode == 2
    assert message in done.stderr


@pytest.mark.parametrize("token", [None, "", "  "])
def test_tcp_without_a_token_does_not_start(token: str | None, tmp_path: Path) -> None:
    command = [*WORKER, "--tcp-port", "0", "--dcc", "mock", "--shot", "sh010"]
    command += ["--scratch-dir", str(tmp_path)]
    env = token_env()
    if token is not None:
        env[AUTH_TOKEN_ENV] = token
    done = subprocess.run(command, capture_output=True, text=True, timeout=60, env=env)
    assert done.returncode == 2
    assert f"--tcp-port needs the bearer token in {AUTH_TOKEN_ENV}" in done.stderr


def test_a_workfile_outside_the_jail_stops_startup(tmp_path: Path) -> None:
    command = [*WORKER, "--tcp-port", "0", "--dcc", "mock", "--shot", "sh010"]
    command += ["--scratch-dir", str(tmp_path / "scratch"), "--workfile", str(tmp_path / "x.hip")]
    done = subprocess.run(
        command, capture_output=True, text=True, timeout=60, env=token_env("t0ken")
    )
    assert done.returncode == 1
    assert "--workfile is outside the allowed roots" in done.stderr
    assert "t0ken" not in done.stderr


def test_dcc_flag_takes_the_six_documented_values(tmp_path: Path) -> None:
    command = [*WORKER, "--tcp-port", "0", "--shot", "sh010", "--scratch-dir", str(tmp_path)]
    done = subprocess.run([*command, "--dcc", "maya"], capture_output=True, text=True, timeout=60)
    assert done.returncode == 2
    assert "houdini, blender, nuke, usd, comfyui, mock" in done.stderr.replace("'", "")


def test_endpoint_brackets_an_ipv6_host(tmp_path: Path) -> None:
    config = SidecarConfig(dcc="mock", shot="sh010", scratch_dir=tmp_path, tcp_host="::1")
    assert config.endpoint(9400) == "tcp://[::1]:9400"
    assert SidecarConfig(dcc="mock", shot="sh010", scratch_dir=tmp_path).endpoint(9400) == (
        "tcp://127.0.0.1:9400"
    )
