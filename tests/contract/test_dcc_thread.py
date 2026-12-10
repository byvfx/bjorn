"""A worker's blocking DCC calls beside the server's loop (spec 6.9, ADR-032): the server
answers while one runs, progress goes out, and a call cancelled while its DCC work runs is
answered before the process ends."""

from __future__ import annotations

import asyncio
import secrets
import subprocess
import sys
import threading
from collections.abc import AsyncIterator, Callable
from pathlib import Path
from typing import Any

import pytest
from conftest import RpcClient
from stalling_worker import WORKFILE, StallingWorker
from test_mock_worker_cli import listening_endpoint, token_env
from vfx_sidecar_common import EXIT_ABANDONED, SidecarConfig, SidecarServer

CHILD = Path(__file__).with_name("stalling_worker.py")


def hold(seconds: float, what: str = "hold") -> dict[str, Any]:
    return {"ops": [{"op": "set_param", "target": "/hold", "param": what, "value": seconds}]}


class Started:
    def __init__(self, worker: StallingWorker, server: SidecarServer, client: RpcClient) -> None:
        self.worker, self.server, self.client = worker, server, client
        self.ended: list[int] = []
        """The exit codes the server asked to end the process with."""


@pytest.fixture
async def stalling(tmp_path: Path) -> AsyncIterator[Started]:
    config = SidecarConfig(
        dcc="mock",
        shot="sh010",
        scratch_dir=tmp_path / "scratch",
        tcp_port=0,
        auth_token=secrets.token_urlsafe(24),
    )
    worker = StallingWorker(config, heartbeat_s=0.05, commit_grace_s=1.0)
    ended: list[int] = []
    server = SidecarServer(worker, end_process=ended.append)
    client = await RpcClient.connect(await server.start(config), config.auth_token)
    started = Started(worker, server, client)
    started.ended = ended
    yield started
    worker.release.set()
    worker.finish.set()
    await client.close()
    await server.close()
    assert not client.contract_violations, client.contract_violations


async def running(started: Started) -> None:
    await asyncio.wait_for(asyncio.to_thread(started.worker.started.wait), 10)


async def reached(event: threading.Event) -> None:
    await asyncio.wait_for(asyncio.to_thread(event.wait), 10)


async def cancel_the_running_call(started: Started) -> None:
    task_id = (await started.client.result("worker.ping", key="ping"))["active_task_id"]
    cancelled = await started.client.result("worker.cancel", {"task_id": task_id}, key="cancel")
    assert cancelled == {"task_id": task_id, "cancelled": True}


async def test_ping_and_a_read_of_the_server_are_answered_while_a_dcc_call_blocks(
    stalling: Started,
) -> None:
    client = stalling.client
    held = client.send("scene.mutate", hold(30), key="held", timeout_ms=60_000)
    await running(stalling)
    ping = await client.result("worker.ping", key="ping")
    assert ping["status"] == "busy" and ping["active_task_id"]
    listed = await client.result("scene.checkpoint", {"action": "list"}, key="list")
    assert listed["workfile"] == WORKFILE
    stalling.worker.release.set()
    assert (await asyncio.wait_for(held, 10))["result"]["diff_summary"] == "held hold"
    assert stalling.worker.threads == {"dcc"} and not stalling.ended


async def test_progress_goes_out_while_a_dcc_call_runs_with_what_it_last_reported(
    stalling: Started,
) -> None:
    client = stalling.client
    held = client.send("scene.mutate", hold(30, "export"), key="held", timeout_ms=60_000)
    notes = [await client.next_notification() for _ in range(3)]  # the report, then heartbeats
    task_id = (await client.result("worker.ping", key="ping"))["active_task_id"]
    for note in notes:
        assert note["method"] == "worker.progress"
        assert note["params"] == {
            "task_id": task_id, "percent": 25.0, "frame_or_step": 1, "message": "export"
        }
    stalling.worker.release.set()
    await asyncio.wait_for(held, 10)


async def test_an_error_the_dcc_call_raises_is_the_calls_answer(stalling: Started) -> None:
    error = await stalling.client.error(-32001, "scene.mutate", hold(0, "fail"), key="fail")
    assert error["data"]["detail"] == "HELD_AND_FAILED"
    assert (await stalling.client.result("scene.mutate", hold(0), key="next"))["applied_ops"] == 1


async def test_a_call_cancelled_while_its_dcc_work_runs_is_answered_and_then_the_process_ends(
    stalling: Started,
) -> None:
    client = stalling.client
    held = client.send("scene.mutate", hold(30), key="held", timeout_ms=60_000)
    await running(stalling)
    task_id = (await client.result("worker.ping", key="ping"))["active_task_id"]
    assert not stalling.ended  # an answered ping ends nothing
    cancelled = await client.result("worker.cancel", {"task_id": task_id}, key="cancel")
    assert cancelled == {"task_id": task_id, "cancelled": True}
    answer = await asyncio.wait_for(held, 10)
    assert answer["error"]["code"] == -32001 and answer["error"]["data"]["detail"] == "CANCELLED"
    await asyncio.sleep(0.2)
    assert stalling.ended == [EXIT_ABANDONED]


async def test_a_call_that_times_out_while_its_dcc_work_runs_ends_the_process_too(
    stalling: Started,
) -> None:
    answer = await stalling.client.call("scene.mutate", hold(30), key="held", timeout_ms=200)
    assert answer["error"]["code"] == -32003
    await asyncio.sleep(0.2)
    assert stalling.ended == [EXIT_ABANDONED]


async def test_a_cancelled_call_puts_nothing_in_place_in_the_moment_before_the_process_ends(
    stalling: Started,
) -> None:
    """Between the answer and the exit the DCC work goes on. Without a commit point an export
    that finished just then moved its file to its published name, after the host had been
    told the call failed: write-once then held the version against the retry."""
    client, worker = stalling.client, stalling.worker
    held = client.send("scene.mutate", hold(30, "commit"), key="held", timeout_ms=60_000)
    await running(stalling)
    await cancel_the_running_call(stalling)
    answer = await asyncio.wait_for(held, 10)
    assert answer["error"]["data"]["detail"] == "CANCELLED"
    worker.release.set()  # the DCC work reaches its commit, as an export that ends just now
    await reached(worker.left)
    assert worker.committed == [] and not worker.at_commit.is_set()
    await asyncio.sleep(0.2)
    assert stalling.ended == [EXIT_ABANDONED]


async def test_a_call_cancelled_past_its_commit_point_is_answered_with_its_result(
    stalling: Started,
) -> None:
    client, worker = stalling.client, stalling.worker
    held = client.send("scene.mutate", hold(0, "commit"), key="held", timeout_ms=60_000)
    await reached(worker.at_commit)
    await cancel_the_running_call(stalling)
    await asyncio.sleep(0.2)
    assert not held.done()  # the cancel waits for what is being put in place
    worker.finish.set()
    answer = await asyncio.wait_for(held, 10)
    assert answer["result"]["diff_summary"] == "held commit"
    assert worker.committed == ["commit"] and not stalling.ended


async def test_a_call_that_times_out_past_its_commit_point_is_answered_with_its_result(
    stalling: Started,
) -> None:
    client, worker = stalling.client, stalling.worker
    held = client.send("scene.mutate", hold(0, "commit"), key="held", timeout_ms=200)
    await reached(worker.at_commit)
    await asyncio.sleep(0.5)
    assert not held.done()
    worker.finish.set()
    answer = await asyncio.wait_for(held, 10)
    assert answer["result"]["applied_ops"] == 1
    assert worker.committed == ["commit"] and not stalling.ended


async def test_a_commit_that_hangs_is_abandoned_once_its_grace_is_over(
    stalling: Started,
) -> None:
    """A disk that hangs must not hold the worker for good: pings would still be answered."""
    client = stalling.client
    answer = await asyncio.wait_for(
        client.call("scene.mutate", hold(0, "commit"), key="held", timeout_ms=200), 10
    )
    assert answer["error"]["code"] == -32003
    await asyncio.sleep(0.2)
    assert stalling.ended == [EXIT_ABANDONED]


async def test_a_call_that_times_out_before_its_dcc_work_starts_never_runs_it(
    stalling: Started,
) -> None:
    client = stalling.client
    held = client.send("scene.mutate", hold(30), key="held", timeout_ms=60_000)
    await running(stalling)
    # A read has no lock to wait for, but the DCC has one thread: it waits behind the hold.
    answer = await client.call("scene.inspect", {"target": "/"}, key="read", timeout_ms=200)
    assert answer["error"]["code"] == -32003
    stalling.worker.release.set()
    await asyncio.wait_for(held, 10)
    await client.result("scene.inspect", {"target": "/"}, key="read2")
    assert stalling.worker.ran == ["hold", "inspect"]  # the timed-out read is not among them
    assert not stalling.ended


@pytest.fixture
async def spawn(tmp_path: Path) -> AsyncIterator[Callable[..., Any]]:
    processes: list[subprocess.Popen[bytes]] = []
    clients: list[RpcClient] = []

    async def start(*flags: str) -> tuple[subprocess.Popen[bytes], RpcClient]:
        token = secrets.token_urlsafe(24)
        command = [sys.executable, str(CHILD), *flags, "--tcp-port", "0", "--dcc", "mock"]
        command += ["--shot", "sh010", "--scratch-dir", str(tmp_path)]
        process = subprocess.Popen(command, env=token_env(token), stderr=subprocess.PIPE)
        processes.append(process)
        endpoint = await asyncio.wait_for(asyncio.to_thread(listening_endpoint, process), 60)
        client = await RpcClient.connect(endpoint, token)
        clients.append(client)
        return process, client

    yield start
    for client in clients:
        await client.close()
    for process in processes:
        process.kill()
        process.wait(timeout=10)
        assert process.stderr is not None
        process.stderr.close()


@pytest.mark.parametrize("flags", [(), ("--beside",)], ids=["own thread", "beside the main thread"])
async def test_the_process_ends_itself_after_answering_a_cancelled_call_it_cannot_stop(
    spawn: Callable[..., Any], flags: tuple[str, ...]
) -> None:
    process, client = await spawn(*flags)
    await client.result("scene.mutate", hold(0), key="quick")
    held = client.send("scene.mutate", hold(120), key="held", timeout_ms=600_000)
    await client.next_notification()  # it runs
    task_id = (await client.result("worker.ping", key="ping"))["active_task_id"]
    await client.result("worker.cancel", {"task_id": task_id}, key="cancel")
    answer = await asyncio.wait_for(held, 10)
    assert answer["error"]["data"]["detail"] == "CANCELLED"  # the answer arrives first
    assert await asyncio.wait_for(asyncio.to_thread(process.wait), 20) == EXIT_ABANDONED
    assert not client.contract_violations, client.contract_violations


async def test_a_worker_beside_the_main_thread_runs_its_dcc_calls_there_and_stops_cleanly(
    spawn: Callable[..., Any],
) -> None:
    process, client = await spawn("--beside")
    assert (await client.result("scene.mutate", hold(0), key="quick"))["applied_ops"] == 1
    assert (await client.result("worker.ping", key="ping"))["status"] == "warm"
    assert process.poll() is None
