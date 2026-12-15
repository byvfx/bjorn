"""The ComfyUI sidecar over the wire (spec section 6.12, ADR-041), against the fake ComfyUI in
``comfyui/fake_comfyui.py``, which the worker starts and watches as it does a real one.
conftest.py's client checks every message the worker sends against the contracts."""

from __future__ import annotations

import asyncio
import json
import os
import secrets
import subprocess
import sys
import time
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import aiohttp
import numpy as np
import pytest
from conftest import CONTEXT_READ_BUDGET_S, RpcClient
from test_mock_worker_cli import listening_endpoint, token_env
from vfx_comfyui_worker import CHECKPOINT_FILE, ComfyOptions, ComfyProcess, ComfyUiWorker
from vfx_contracts.app_state import ComfyUiContext
from vfx_sidecar_common import SidecarConfig, SidecarServer

DCC_SCENE_ERROR = -32001
VALIDATION_FAILED = -32002
COOK_TIMEOUT = -32003
VRAM_OOM = -32007
DEPENDENCY_MISSING = -32008

FAKE = Path(__file__).parent / "comfyui" / "fake_comfyui.py"

TXT2IMG = {
    "1": {"class_type": "CheckpointLoaderSimple", "inputs": {"ckpt_name": "model_a.safetensors"}},
    "2": {"class_type": "CLIPTextEncode", "inputs": {"text": "a red chair", "clip": ["1", 1]}},
    "3": {"class_type": "CLIPTextEncode", "inputs": {"text": "", "clip": ["1", 1]}},
    "4": {"class_type": "EmptyLatentImage", "inputs": {"width": 64, "height": 64, "batch_size": 1}},
    "5": {
        "class_type": "KSampler",
        "inputs": {
            "model": ["1", 0], "seed": 7, "steps": 4, "cfg": 1.0, "sampler_name": "euler",
            "scheduler": "normal", "positive": ["2", 0], "negative": ["3", 0],
            "latent_image": ["4", 0], "denoise": 1.0,
        },
        "_meta": {"title": "Sampler"},
    },
    "6": {"class_type": "VAEDecode", "inputs": {"samples": ["5", 0], "vae": ["1", 2]}},
    "7": {"class_type": "SaveImage", "inputs": {"images": ["6", 0], "filename_prefix": "bjorn/out"}},
}
LIST = {"editable": ["2.text", "5.seed", "5.steps", "1.ckpt_name"], "seeds": ["5.seed"]}
PLATE_GRAPH = {
    "1": {"class_type": "LoadImage", "inputs": {"image": "placeholder.png"}},
    "2": {"class_type": "ImageInvert", "inputs": {"image": ["1", 0]}},
    "3": {
        "class_type": "SaveImageAdvanced",
        "inputs": {
            "images": ["2", 0], "filename_prefix": "bjorn/plate", "format": "exr",
            "format.bit_depth": "32-bit float", "format.input_color_space": "linear",
        },
    },
}


@dataclass
class Show:
    root: Path
    scratch: Path

    @property
    def shot(self) -> Path:
        return self.root / "TEST_SHOW" / "sq010" / "sh010"

    def workflow(self, name: str, graph: dict[str, Any], template: dict[str, Any] | None = None) -> str:
        path = self.shot / "comfyui" / f"{name}.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(graph), encoding="utf-8")
        if template is not None:
            path.with_name(f"{name}.bjorn.json").write_text(json.dumps(template), encoding="utf-8")
        return path.as_posix()

    def publish(self, name: str, version: str = "v001") -> str:
        return (self.shot / "comfyui" / "publish" / version / name).as_posix()


@pytest.fixture
def show(tmp_path: Path) -> Show:
    return Show(root=tmp_path / "shows", scratch=tmp_path / "scratch")


def options(show: Show) -> ComfyOptions:
    return ComfyOptions(main=FAKE, python=Path(sys.executable), folder=show.scratch / "comfyui")


@pytest.fixture
async def start(show: Show) -> AsyncIterator[Callable[..., Any]]:
    """``client, worker = await start()``: a comfyui-worker in this process, which starts a
    fake ComfyUI of its own. Workers of one test share the scratch dir, as a respawn does."""
    servers: list[SidecarServer] = []
    clients: list[RpcClient] = []

    async def begin(ocio_config: str | None = None) -> tuple[RpcClient, ComfyUiWorker]:
        config = SidecarConfig(
            dcc="comfyui",
            shot="sh010",
            scratch_dir=show.scratch,
            tcp_port=0,
            allowed_roots=(show.root,),
            auth_token=secrets.token_urlsafe(24),
        )
        worker = ComfyUiWorker(config, options(show), ocio_config=ocio_config)
        server = SidecarServer(worker)
        endpoint = await server.start(config)
        servers.append(server)
        client = await RpcClient.connect(endpoint, config.auth_token)
        clients.append(client)
        return client, worker

    yield begin
    for client in clients:
        await client.close()
    for server in servers:
        await server.close()
    violations = [violation for client in clients for violation in client.contract_violations]
    assert not violations, violations


@pytest.fixture
async def comfy(start: Callable[..., Any], show: Show) -> tuple[RpcClient, ComfyUiWorker]:
    """A worker with the text-to-image workflow and its list open."""
    client, worker = await start()
    workfile = show.workflow("txt2img", TXT2IMG, LIST)
    await client.result("scene.open", {"workfile": workfile}, key="open", timeout_ms=30000)
    return client, worker


async def fake(worker: ComfyUiWorker, method: str, path: str, body: Any = None) -> Any:
    """A call to the fake ComfyUI's own control endpoints."""
    await worker.comfy.ready()
    async with aiohttp.ClientSession() as session:
        async with session.request(method, worker.comfy.server_url + path, json=body) as response:
            return await response.json() if response.content_type == "application/json" else None


async def mutate(client: RpcClient, *ops: dict[str, Any], key: str, **params: Any) -> dict[str, Any]:
    return await client.result("scene.mutate", {"ops": list(ops), **params}, key=key, timeout_ms=30000)


async def refused(client: RpcClient, code: int, *ops: dict[str, Any], key: str = "refused") -> dict[str, Any]:
    error = await client.error(code, "scene.mutate", {"ops": list(ops)}, key=key, timeout_ms=30000)
    return error["data"]


def set_param(node: str, param: str, value: Any) -> dict[str, Any]:
    return {"op": "set_param", "target": f"nodes/{node}", "param": param, "value": value}


def queue(workfile: str, **extra: Any) -> dict[str, Any]:
    return {"op": "queue_workflow", "workflow_uri": workfile, **extra}


def workfile_of(show: Show, name: str = "txt2img") -> str:
    return (show.shot / "comfyui" / f"{name}.json").as_posix()


async def context(client: RpcClient) -> dict[str, Any]:
    result = await client.result(
        "scene.inspect", {"target": "/", "fields": ["dcc_context"]}, key="context"
    )
    return result["items"][0]["dcc_context"]


# --- the ComfyUI process ---


async def test_ping_answers_while_comfyui_starts(
    start: Callable[..., Any], show: Show, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("FAKE_COMFYUI_START_DELAY", "2")
    client, worker = await start()
    began = time.monotonic()
    ping = await client.result("worker.ping", key="ping")
    assert ping["status"] == "warm" and time.monotonic() - began < 1
    assert not worker.comfy.is_ready
    # A scene call waits for ComfyUI within its own timeout_ms...
    workfile = show.workflow("txt2img", TXT2IMG, LIST)
    await client.result("scene.open", {"workfile": workfile}, key="open", timeout_ms=30000)
    assert worker.comfy.is_ready


async def test_a_call_that_comfyui_is_not_ready_for_in_time_times_out(
    start: Callable[..., Any], show: Show, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("FAKE_COMFYUI_START_DELAY", "5")
    client, _ = await start()
    workfile = show.workflow("txt2img", TXT2IMG, LIST)
    await client.error(COOK_TIMEOUT, "scene.open", {"workfile": workfile}, key="open", timeout_ms=500)


async def test_comfyui_is_started_headless_with_the_sessions_folders(
    comfy: tuple[RpcClient, ComfyUiWorker], show: Show
) -> None:
    _, worker = comfy
    command = worker.options.command(8188)
    for flag in ("--disable-metadata", "--disable-auto-launch", "--disable-all-custom-nodes"):
        assert flag in command
    assert command[command.index("--listen") + 1] == "127.0.0.1"
    for flag in ("--input-directory", "--output-directory", "--temp-directory", "--user-directory"):
        assert Path(command[command.index(flag) + 1]).parent == show.scratch / "comfyui"
    packs = ComfyOptions(main=FAKE, python=Path(sys.executable), folder=show.scratch, node_packs=("reviewed",))
    assert packs.command(1)[-2:] == ["--whitelist-custom-nodes", "reviewed"]


async def test_comfyui_exiting_mid_run_fails_the_call_and_comes_back(
    comfy: tuple[RpcClient, ComfyUiWorker], show: Show
) -> None:
    client, worker = comfy
    await fake(worker, "POST", "/fake/faults", {"exit": 1})
    data = await refused(client, DCC_SCENE_ERROR, queue(workfile_of(show)), key="run1")
    assert data["detail"] == "COMFYUI_EXITED"
    # The worker started another ComfyUI; the agent's rerun goes through on it.
    result = await mutate(client, queue(workfile_of(show)), key="run2")
    assert result["outputs"][0]["files"]
    assert worker.comfy.starts == 2
    assert (await client.result("worker.ping", key="ping"))["status"] == "warm"


# --- scene.open ---


async def test_open_refuses_what_is_no_api_workflow(start: Callable[..., Any], show: Show) -> None:
    client, _ = await start()
    ui = show.workflow("ui", {"nodes": [], "links": []})
    error = await client.error(DCC_SCENE_ERROR, "scene.open", {"workfile": ui}, key="ui", timeout_ms=30000)
    assert error["data"]["detail"] == "UI_FORMAT_WORKFLOW"
    broken = show.workflow("broken", {"1": {"class_type": "VAEDecode", "inputs": {"samples": ["9", 0]}}})
    error = await client.error(DCC_SCENE_ERROR, "scene.open", {"workfile": broken}, key="broken", timeout_ms=30000)
    assert error["data"]["detail"] == "BROKEN_LINK"


async def test_open_refuses_an_integer_past_the_bound(start: Callable[..., Any], show: Show) -> None:
    client, _ = await start()
    graph = json.loads(json.dumps(TXT2IMG))
    for slug, big in (("int", 2**53), ("float", 9007199254740992.0)):  # an integral float is an integer
        graph["5"]["inputs"]["seed"] = big
        workfile = show.workflow(f"big_{slug}", graph)
        error = await client.error(DCC_SCENE_ERROR, "scene.open", {"workfile": workfile}, key=slug, timeout_ms=30000)
        assert error["data"] == {
            "detail": "INTEGER_OUT_OF_RANGE", "node": "5", "input": "seed",
            "bound": 2**53 - 1, "workfile": workfile,
        }


async def test_open_answers_dependency_missing(start: Callable[..., Any], show: Show) -> None:
    client, _ = await start()
    graph = json.loads(json.dumps(TXT2IMG))
    graph["1"]["inputs"]["ckpt_name"] = "nope.safetensors"
    error = await client.error(
        DEPENDENCY_MISSING, "scene.open", {"workfile": show.workflow("m", graph)}, key="m", timeout_ms=30000
    )
    assert error["data"]["detail"] == "MODEL_MISSING"
    assert error["data"]["missing"] == [{
        "node_id": "1", "class_type": "CheckpointLoaderSimple",
        "input": "ckpt_name", "model": "nope.safetensors",
    }]
    graph = {**TXT2IMG, "8": {"class_type": "NoSuchNode", "inputs": {}}}
    error = await client.error(
        DEPENDENCY_MISSING, "scene.open", {"workfile": show.workflow("n", graph)}, key="n", timeout_ms=30000
    )
    assert error["data"]["detail"] == "NODE_CLASS_MISSING"


async def test_a_cloud_node_is_refused_with_a_cloud_free_copy(
    start: Callable[..., Any], show: Show
) -> None:
    client, worker = await start()
    graph = {
        **TXT2IMG,
        "8": {"class_type": "RecraftVectorizeImageNode", "inputs": {"image": ["6", 0]}},
        # A partner helper with no api_node flag: refused by its category.
        "9": {"class_type": "LumaReferenceNode", "inputs": {"image": ["6", 0], "weight": 1.0}},
        "10": {"class_type": "ImageInvert", "inputs": {"image": ["8", 0]}},
    }
    workfile = show.workflow("cloud", graph, LIST)
    error = await client.error(DCC_SCENE_ERROR, "scene.open", {"workfile": workfile}, key="o", timeout_ms=30000)
    data = error["data"]
    assert data["detail"] == "CLOUD_NODE_REFUSED"
    assert data["removed"] == [
        {"node_id": "8", "class_type": "RecraftVectorizeImageNode", "fed": ["10.image"]},
        {"node_id": "9", "class_type": "LumaReferenceNode", "fed": []},
    ]
    copy = json.loads(Path(data["cloud_free_uri"]).read_text(encoding="utf-8"))
    assert Path(data["cloud_free_uri"]).parent == show.scratch
    assert set(copy) == set(TXT2IMG) | {"10"}
    assert copy["10"]["inputs"] == {}  # the input the removed node fed is left unset
    # Nothing was opened, and nothing was sent to ComfyUI to run.
    await client.error(DCC_SCENE_ERROR, "scene.inspect", {"target": "/"}, key="i")
    assert (await fake(worker, "GET", "/fake/state"))["prompts"] == []


async def test_a_bad_list_is_refused(start: Callable[..., Any], show: Show) -> None:
    client, _ = await start()
    for name, template in (
        ("unknown_key", {"editable": [], "extra": 1}),
        ("missing_node", {"editable": ["99.seed"]}),
        ("unknown_input", {"editable": ["5.nope"]}),
        ("bad_plates", {"plates": {"1": {"gamma": "2.2"}}}),
    ):
        workfile = show.workflow(name, TXT2IMG, template)
        error = await client.error(DCC_SCENE_ERROR, "scene.open", {"workfile": workfile}, key=name, timeout_ms=30000)
        assert error["data"]["detail"] == "TEMPLATE_LIST_INVALID", name


async def test_the_context_read_is_cheap_and_valid(comfy: tuple[RpcClient, ComfyUiWorker], show: Show) -> None:
    client, worker = comfy
    began = time.monotonic()
    found = await context(client)
    assert time.monotonic() - began < CONTEXT_READ_BUDGET_S
    ComfyUiContext.model_validate(found)
    assert found == {
        "kind": "comfyui",
        "backend_mode": "local",
        "server_url": worker.comfy.server_url,
        "workflow_template_uri": workfile_of(show),
        "loaded_models": [],
        "last_output_uris": [],
        "auto_free_vram": False,
        "vram_free_mb": 3 * 1024,
    }
    assert (await client.result("worker.ping", key="ping"))["vram_total_mb"] == 12 * 1024


# --- what an agent may change ---


async def test_without_a_list_nothing_is_editable(start: Callable[..., Any], show: Show) -> None:
    client, _ = await start()
    workfile = show.workflow("bare", TXT2IMG)
    await client.result("scene.open", {"workfile": workfile}, key="open", timeout_ms=30000)
    assert (await refused(client, DCC_SCENE_ERROR, set_param("5", "seed", 1)))["detail"] == "NOT_EDITABLE"
    patch = queue(workfile, patches=[{"node_id": "5", "input": "seed", "value": 1}])
    assert (await refused(client, DCC_SCENE_ERROR, patch, key="p"))["detail"] == "NOT_EDITABLE"
    create = {"op": "create_node", "parent": "/", "node_type": "ImageInvert", "name": "8"}
    assert (await refused(client, DCC_SCENE_ERROR, create, key="c"))["detail"] == "NOT_EDITABLE"


async def test_inspect_shows_the_editable_inputs_with_their_bounds(
    comfy: tuple[RpcClient, ComfyUiWorker],
) -> None:
    client, _ = comfy
    result = await client.result("scene.inspect", {"target": "/"}, key="inspect")
    items = {item["path"]: item for item in result["items"]}
    assert list(items) == ["nodes/1", "nodes/2", "nodes/5"]
    sampler = items["nodes/5"]
    assert sampler["class_type"] == "KSampler" and sampler["title"] == "Sampler"
    assert sampler["editable"]["seed"] == {
        "value": 7, "type": "INT", "min": 0, "max": 2**53 - 1, "seed": True,
    }
    assert sampler["editable"]["steps"]["max"] == 10000
    assert items["nodes/1"]["editable"]["ckpt_name"]["choices"] == ["model_a.safetensors", "sub/model_b.safetensors"]
    assert "inputs" not in sampler  # not the graph's every input


async def test_a_node_path_may_start_at_the_root(comfy: tuple[RpcClient, ComfyUiWorker]) -> None:
    """``/nodes/<id>`` is ``nodes/<id>``, as the other workers' paths start at ``/`` (a model on
    the first live run wrote it so, three times); a path that is neither says what is."""
    client, _ = comfy
    slashed = await client.result("scene.inspect", {"target": "/nodes/5"}, key="slashed")
    plain = await client.result("scene.inspect", {"target": "nodes/5"}, key="plain")
    assert slashed["items"] == plain["items"] and plain["items"][0]["path"] == "nodes/5"
    await mutate(client, {"op": "set_param", "target": "/nodes/5", "param": "seed", "value": 3}, key="set")
    after = await client.result("scene.inspect", {"target": "nodes/5"}, key="after")
    assert after["items"][0]["editable"]["seed"]["value"] == 3
    for index, target in enumerate(["/workflow", "/nodes", "/nodes/", "nodes"]):
        error = await client.error(DCC_SCENE_ERROR, "scene.inspect", {"target": target}, key=f"bad{index}")
        assert error["data"] == {"detail": "INVALID_PATH", "target": target, "expected": "/ or nodes/<id>"}, target
    missing = await client.error(DCC_SCENE_ERROR, "scene.inspect", {"target": "/nodes/99"}, key="missing")
    assert missing["data"]["detail"] == "NODE_NOT_FOUND"
    # Where / is no target, the refusal does not offer it.
    root = await refused(client, DCC_SCENE_ERROR, {"op": "set_param", "target": "/", "param": "seed", "value": 1}, key="root")
    assert root["detail"] == "INVALID_PATH" and root["expected"] == "nodes/<id>"


async def test_set_param_is_checked_against_the_list_and_object_info(
    comfy: tuple[RpcClient, ComfyUiWorker],
) -> None:
    client, _ = comfy
    cases = [
        (set_param("5", "cfg", 2.0), DCC_SCENE_ERROR, "NOT_EDITABLE"),
        (set_param("5", "steps", 0), DCC_SCENE_ERROR, "PARAM_OUT_OF_RANGE"),
        (set_param("5", "steps", "four"), DCC_SCENE_ERROR, "PARAM_TYPE_MISMATCH"),
        (set_param("2", "text", 3), DCC_SCENE_ERROR, "PARAM_TYPE_MISMATCH"),
        (set_param("1", "ckpt_name", "nope.safetensors"), DEPENDENCY_MISSING, "MODEL_MISSING"),
        (set_param("99", "seed", 1), DCC_SCENE_ERROR, "NODE_NOT_FOUND"),
        ({"op": "set_param", "target": "5", "param": "seed", "value": 1}, DCC_SCENE_ERROR, "INVALID_PATH"),
    ]
    for index, (op, code, detail) in enumerate(cases):
        assert (await refused(client, code, op, key=f"r{index}"))["detail"] == detail, op
    result = await mutate(client, set_param("5", "steps", 6.0), set_param("1", "ckpt_name", "sub/model_b.safetensors"), key="ok")
    assert result["applied_ops"] == 2
    inspected = await client.result("scene.inspect", {"target": "nodes/5", "fields": ["inputs"]}, key="i")
    assert inspected["items"][0]["inputs"]["steps"] == 6 and inspected["dirty"] is True


async def test_graph_edits_where_the_list_allows_them(start: Callable[..., Any], show: Show) -> None:
    client, _ = await start()
    workfile = show.workflow("edits", TXT2IMG, {**LIST, "allow_graph_edits": True})
    await client.result("scene.open", {"workfile": workfile}, key="open", timeout_ms=30000)
    await mutate(
        client,
        {"op": "create_node", "parent": "/", "node_type": "ImageInvert", "name": "8"},
        {"op": "connect", "from": "nodes/6", "from_output": 0, "to": "nodes/8", "to_input": 0},
        {"op": "connect", "from": "nodes/8", "from_output": 0, "to": "nodes/7", "to_input": 0},
        key="edit",
    )
    nodes = await client.result("scene.inspect", {"target": "/", "fields": ["inputs"]}, key="i")
    inputs = {item["path"]: item["inputs"] for item in nodes["items"]}
    assert inputs["nodes/8"] == {"image": ["6", 0]} and inputs["nodes/7"]["images"] == ["8", 0]
    wrong = {"op": "connect", "from": "nodes/4", "from_output": 0, "to": "nodes/8", "to_input": 0}
    assert (await refused(client, DCC_SCENE_ERROR, wrong))["detail"] == "PARAM_TYPE_MISMATCH"
    cloud = {"op": "create_node", "parent": "/", "node_type": "RecraftVectorizeImageNode", "name": "9"}
    assert (await refused(client, DCC_SCENE_ERROR, cloud, key="c"))["detail"] == "CLOUD_NODE_REFUSED"
    await mutate(client, {"op": "delete_node", "target": "nodes/8"}, key="delete")
    nodes = await client.result("scene.inspect", {"target": "nodes/7", "fields": ["inputs"]}, key="i2")
    assert "images" not in nodes["items"][0]["inputs"]


# --- a run ---


async def test_a_run_streams_progress_and_derives_its_seed(
    comfy: tuple[RpcClient, ComfyUiWorker], show: Show
) -> None:
    client, worker = comfy
    result = await mutate(client, queue(workfile_of(show)), key="run1")
    output = result["outputs"][0]
    assert output["op"] == "queue_workflow" and output["derived_seeds"] == ["5.seed"]
    assert "artifact_uri" not in output  # a run's files are the session's, not a publish
    seed = output["seeds"]["5.seed"]
    assert seed != 7 and 0 <= seed < 2**53
    progress = [(await client.next_notification())["params"] for _ in range(4)]
    assert [p["frame_or_step"] for p in progress] == [1, 2, 3, 4]
    assert [p["percent"] for p in progress] == [25, 50, 75, 100]
    file = Path(output["files"][0])
    assert file.is_file() and file.parent.parent == show.scratch / "comfyui" / "output"
    sent = (await fake(worker, "GET", "/fake/state"))["prompts"][-1]
    assert sent["5"]["inputs"]["seed"] == seed

    found = await context(client)
    assert found["last_seed"] == seed and found["last_output_uris"] == [file.as_posix()]
    assert found["loaded_models"] == ["model_a.safetensors"]

    # The same content gives the same seed, whatever call it comes by...
    again = await mutate(client, queue(workfile_of(show)), key="run2")
    assert again["outputs"][0]["seeds"]["5.seed"] == seed
    # ...other content another...
    other = await mutate(client, queue(workfile_of(show), patches=[{"node_id": "2", "input": "text", "value": "a blue chair"}]), key="run3")
    assert other["outputs"][0]["seeds"]["5.seed"] != seed
    # ...and a seed an agent set is never replaced.
    chosen = await mutate(client, set_param("5", "seed", 42), queue(workfile_of(show)), key="run4")
    ran = chosen["outputs"][0]
    assert ran["op_index"] == 1 and ran["seeds"] == {"5.seed": 42} and ran["derived_seeds"] == []


async def test_a_patch_is_judged_as_set_param_is(comfy: tuple[RpcClient, ComfyUiWorker], show: Show) -> None:
    client, worker = comfy
    before = len((await fake(worker, "GET", "/fake/state"))["prompts"])
    for index, (patch, code, detail) in enumerate([
        ({"node_id": "5", "input": "cfg", "value": 3.0}, DCC_SCENE_ERROR, "NOT_EDITABLE"),
        ({"node_id": "5", "input": "steps", "value": 99999}, DCC_SCENE_ERROR, "PARAM_OUT_OF_RANGE"),
        ({"node_id": "1", "input": "ckpt_name", "value": "x.safetensors"}, DEPENDENCY_MISSING, "MODEL_MISSING"),
    ]):
        data = await refused(client, code, queue(workfile_of(show), patches=[patch]), key=f"p{index}")
        assert data["detail"] == detail
    assert len((await fake(worker, "GET", "/fake/state"))["prompts"]) == before  # nothing ran
    other = show.workflow("other", TXT2IMG, LIST)
    assert (await refused(client, DCC_SCENE_ERROR, queue(other), key="o"))["detail"] == "WORKFLOW_NOT_OPEN"


async def test_a_dry_run_sends_nothing(comfy: tuple[RpcClient, ComfyUiWorker], show: Show) -> None:
    client, worker = comfy
    result = await mutate(client, queue(workfile_of(show)), key="dry", dry_run=True)
    assert result["applied_ops"] == 0 and result["outputs"] == []
    assert (await fake(worker, "GET", "/fake/state"))["prompts"] == []


async def test_comfyuis_errors_are_answered_by_code(comfy: tuple[RpcClient, ComfyUiWorker], show: Show) -> None:
    client, worker = comfy
    await fake(worker, "POST", "/fake/faults", {"oom": 1})
    data = await refused(client, VRAM_OOM, queue(workfile_of(show)), key="oom")
    assert data == {"detail": "OUT_OF_MEMORY", "op_index": 0, "node_id": "5", "node_type": "KSampler"}
    await fake(worker, "POST", "/fake/faults", {"error": 1})
    data = await refused(client, DCC_SCENE_ERROR, queue(workfile_of(show)), key="error")
    assert data["detail"] == "EXECUTION_ERROR"
    assert data["exception_type"] == "RuntimeError" and data["reason"] == "mat1 and mat2 shapes cannot be multiplied"
    # A failed run leaves the state as it was: no run, no outputs.
    assert (await context(client))["last_output_uris"] == []


async def test_a_cancel_interrupts_the_prompt_and_the_worker_stays_up(
    comfy: tuple[RpcClient, ComfyUiWorker], show: Show
) -> None:
    client, worker = comfy
    await fake(worker, "POST", "/fake/faults", {"slow": 1})
    hung = client.send(
        "scene.mutate",
        {"ops": [set_param("5", "steps", 60), queue(workfile_of(show))]},
        key="slow",
        timeout_ms=60000,
    )
    task_id = (await client.next_notification())["params"]["task_id"]
    prompt_id = (await context(client))["active_prompt_id"]
    assert (await client.result("worker.cancel", {"task_id": task_id}, key="cancel"))["cancelled"] is True
    response = await asyncio.wait_for(hung, 10)
    assert response["error"]["data"] == {"detail": "CANCELLED"}
    assert (await fake(worker, "GET", "/fake/state"))["interrupted"] == [prompt_id]
    # The batch is undone, the ComfyUI is the same one, and the next run goes through.
    inspected = await client.result("scene.inspect", {"target": "nodes/5", "fields": ["inputs"]}, key="i")
    assert inspected["items"][0]["inputs"]["steps"] == 4
    assert worker.comfy.starts == 1
    assert (await mutate(client, queue(workfile_of(show)), key="next"))["outputs"][0]["files"]


async def test_a_run_past_its_timeout_is_interrupted(comfy: tuple[RpcClient, ComfyUiWorker], show: Show) -> None:
    client, worker = comfy
    await fake(worker, "POST", "/fake/faults", {"slow": 1})
    await client.result("scene.mutate", {"ops": [set_param("5", "steps", 60)]}, key="steps")
    await client.error(COOK_TIMEOUT, "scene.mutate", {"ops": [queue(workfile_of(show))]}, key="t", timeout_ms=1000)
    assert len((await fake(worker, "GET", "/fake/state"))["interrupted"]) == 1


async def test_free_vram_asks_comfyui_to_unload(comfy: tuple[RpcClient, ComfyUiWorker], show: Show) -> None:
    client, worker = comfy
    await mutate(client, queue(workfile_of(show)), key="run")
    assert (await context(client))["loaded_models"] == ["model_a.safetensors"]
    await mutate(client, {"op": "free_vram"}, key="free")
    assert (await fake(worker, "GET", "/fake/state"))["frees"] == [{"unload_models": True, "free_memory": True}]
    assert (await context(client))["loaded_models"] == []


async def test_ops_a_workflow_has_no_meaning_for(comfy: tuple[RpcClient, ComfyUiWorker]) -> None:
    client, _ = comfy
    op = {"op": "add_sublayer", "layer_uri": "/x.usda", "position": "strongest"}
    assert (await refused(client, DCC_SCENE_ERROR, op))["detail"] == "UNSUPPORTED_OP"


# --- plates ---


async def test_a_plate_is_copied_in_under_a_name_of_the_workers(
    start: Callable[..., Any], show: Show
) -> None:
    from PIL import Image

    client, worker = await start()
    workfile = show.workflow("plate", PLATE_GRAPH, {"editable": ["1.image"]})
    await client.result("scene.open", {"workfile": workfile}, key="open", timeout_ms=30000)
    plate = show.shot / "plates" / "sh010_plate.png"
    plate.parent.mkdir(parents=True)
    Image.new("RGB", (32, 24), (200, 30, 30)).save(plate)
    result = await mutate(client, queue(workfile, input_plates={"1": plate.as_posix()}), key="run")
    sent = (await fake(worker, "GET", "/fake/state"))["prompts"][-1]
    name = sent["1"]["inputs"]["image"]
    assert name.startswith("bjorn_1_") and name.endswith(".png")
    assert (show.scratch / "comfyui" / "input" / name).read_bytes() == plate.read_bytes()
    exr = Path(result["outputs"][0]["files"][0])
    assert exr.suffix == ".exr"
    await client.result(
        "scene.validate", {"rules": ["output_float", "output_resolution", "not_blank"], "expected": {"resolution": [32, 24]}}, key="v"
    )
    outside = show.root.parent / "elsewhere.png"
    outside.write_bytes(plate.read_bytes())
    data = await refused(client, DCC_SCENE_ERROR, queue(workfile, input_plates={"1": outside.as_posix()}), key="out")
    assert data["detail"] == "PATH_OUTSIDE_SANDBOX"


# --- the colour boundary ---

STUDIO = "ocio://studio-config-latest"
"""The ACES studio config built into OCIO: its ``scene_linear`` role is ACEScg."""
LIN_709 = "Linear Rec.709 (sRGB)"


def multilayer_plate(show: Show, name: str = "sh010_render.exr", size: tuple[int, int] = (24, 32)) -> tuple[str, np.ndarray, np.ndarray]:
    """A plate as Blender writes one: half-float layers, no plain R, G, B. Its Combined has
    HDR and negative values, which the boundary must keep. ``(uri, rgb, alpha)``."""
    import OpenEXR

    height, width = size
    rng = np.random.default_rng(3)
    rgb = rng.random((height, width, 3), dtype=np.float32) * 4 - 0.5
    rgb[0, 0] = (16.0, -0.1, 0.5)
    alpha = rng.random((height, width), dtype=np.float32)
    channels = {f"ViewLayer.Combined.{c}": rgb[:, :, i].astype(np.float16) for i, c in enumerate("RGB")}
    channels["ViewLayer.Combined.A"] = alpha.astype(np.float16)
    channels["ViewLayer.Depth.Z"] = np.full((height, width), 7.0, np.float32)
    channels["ViewLayer.Normal.X"] = np.zeros((height, width), np.float16)
    channels["ViewLayer.Normal.Y"] = np.ones((height, width), np.float16)
    channels["ViewLayer.Normal.Z"] = np.zeros((height, width), np.float16)
    path = show.shot / "plates" / name
    path.parent.mkdir(parents=True, exist_ok=True)
    with OpenEXR.File({"compression": OpenEXR.ZIP_COMPRESSION, "type": OpenEXR.scanlineimage}, channels) as out:
        out.write(str(path))
    # What the worker reads: the half floats, as float32.
    return path.as_posix(), rgb.astype(np.float16).astype(np.float32), alpha.astype(np.float16).astype(np.float32)


def read_exr(path: Path) -> dict[str, np.ndarray]:
    import OpenEXR

    with OpenEXR.File(str(path), separate_channels=True) as exr:
        return {name: np.asarray(channel.pixels) for name, channel in exr.channels().items()}


def converted(rgb: np.ndarray, source: str, target: str) -> np.ndarray:
    import PyOpenColorIO as ocio

    config = ocio.Config.CreateFromFile(STUDIO)
    out = np.ascontiguousarray(rgb.astype(np.float32))
    config.getProcessor(source, target).getDefaultCPUProcessor().applyRGB(out)
    return out


async def test_a_layer_is_taken_out_and_converted_to_the_workflows_space(
    start: Callable[..., Any], show: Show
) -> None:
    client, worker = await start(ocio_config=STUDIO)
    template = {
        "editable": ["1.image"],
        "plates": {"1": {"layer": "ViewLayer.Combined", "workflow_colourspace": "lin_rec709"}},
    }
    workfile = show.workflow("layered", PLATE_GRAPH, template)
    await client.result("scene.open", {"workfile": workfile}, key="open", timeout_ms=30000)
    uri, rgb, alpha = multilayer_plate(show)
    await mutate(client, queue(workfile, input_plates={"1": uri}), key="run")
    name = (await fake(worker, "GET", "/fake/state"))["prompts"][-1]["1"]["inputs"]["image"]
    assert name.startswith("bjorn_1_") and name.endswith(".exr")
    sent = read_exr(show.scratch / "comfyui" / "input" / name)
    assert sorted(sent) == ["A", "B", "G", "R"]
    assert all(plane.dtype == np.float32 for plane in sent.values())
    got = np.stack([sent[c] for c in "RGB"], axis=-1)
    # From the shot's scene_linear (ACEScg in this config) to the workflow's, by OCIO: the
    # HDR value and the negative one are kept, nothing clamped. Alpha is not converted.
    np.testing.assert_allclose(got, converted(rgb, "ACEScg", LIN_709), atol=1e-6)
    assert got.max() > 10 and got.min() < 0
    np.testing.assert_array_equal(sent["A"], alpha)
    run = worker._scene.state.run
    assert name.endswith(f"_{run['plates'][0]['boundary']}.exr")
    assert run["plates"][0] | {"sha256": "-", "boundary": "-"} == {
        "node_id": "1", "uri": uri, "sha256": "-", "file": name, "boundary": "-",
        "layer": "ViewLayer.Combined", "colourspace": "ACEScg", "workflow_colourspace": LIN_709,
    }
    assert run["colour"]["ocio_config_uri"] == STUDIO and len(run["colour"]["ocio_config_hash"]) == 64
    assert run["colour"]["input_colorspace"] == "ACEScg"
    assert run["colour"]["output_colorspace"] is None  # no output_colourspace: left as written
    # Not converted back: the rule says the record lacks the outputs' space.
    error = await client.error(VALIDATION_FAILED, "scene.validate", {"rules": ["colour_metadata"]}, key="v")
    assert error["data"]["detail"] == "COLOUR_METADATA_MISSING"


async def test_the_outputs_are_converted_back_into_the_plates_space(
    start: Callable[..., Any], show: Show
) -> None:
    client, worker = await start(ocio_config=STUDIO)
    template = {
        "editable": ["1.image"],
        "plates": {"1": {"layer": "ViewLayer.Combined", "workflow_colourspace": LIN_709, "plate_role": "scene_linear"}},
        "output_colourspace": LIN_709,
    }
    workfile = show.workflow("roundtrip", PLATE_GRAPH, template)
    await client.result("scene.open", {"workfile": workfile}, key="open", timeout_ms=30000)
    uri, _, _ = multilayer_plate(show)
    result = await mutate(client, queue(workfile, input_plates={"1": uri}), key="run")
    output = Path(result["outputs"][0]["files"][0])
    written = read_exr(output)
    # The fake writes rng(0) pixels for a graph with no sampler; the worker has converted
    # them from the workflow's space back into ACEScg, still float32.
    fake_pixels = np.random.default_rng(0).random((24, 32, 3), dtype=np.float32)
    got = np.stack([written[c] for c in "RGB"], axis=-1)
    assert got.dtype == np.float32
    np.testing.assert_allclose(got, converted(fake_pixels, LIN_709, "ACEScg"), atol=1e-6)
    # Into a file of the worker's: ComfyUI's own is left as written, so a prompt it answers
    # from its cache, naming that file again, is not converted twice.
    assert output.parent.parent.name == "converted"
    own = read_exr(show.scratch / "comfyui" / "output" / "bjorn" / "plate_00001_.exr")
    np.testing.assert_array_equal(np.stack([own[c] for c in "RGB"], axis=-1), fake_pixels)
    run = worker._scene.state.run
    assert run["outputs"][0]["sha256"] == __import__("hashlib").sha256(output.read_bytes()).hexdigest()
    assert run["colour"] | {"ocio_config_hash": "-"} == {
        "ocio_config_uri": STUDIO, "ocio_config_hash": "-", "input_colorspace": "ACEScg",
        "output_colorspace": "ACEScg", "workflow_output_colorspace": LIN_709,
    }
    await client.result("scene.validate", {"rules": ["colour_metadata", "output_float", "not_blank"]}, key="v")
    shown = await context(client)
    assert shown["ocio_config_uri"] == STUDIO and shown["input_colorspace"] == shown["output_colorspace"] == "ACEScg"
    assert shown["ocio_config_hash"] == run["colour"]["ocio_config_hash"]
    # The snapshot published beside the image carries the colour record.
    exported = await mutate(client, {"op": "export", "target": "/", "output_uri": show.publish("plate.exr")}, key="pub")
    snapshot = json.loads(Path(exported["outputs"][0]["snapshot_uri"]).read_text(encoding="utf-8"))
    assert snapshot["run"]["colour"] == run["colour"]


async def test_a_layer_alone_needs_no_config_and_data_is_sent_as_it_is(
    start: Callable[..., Any], show: Show, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("OCIO", raising=False)
    client, worker = await start()
    template = {"editable": ["1.image"], "plates": {"1": {"layer": "ViewLayer.Normal"}}}
    workfile = show.workflow("normals", PLATE_GRAPH, template)
    await client.result("scene.open", {"workfile": workfile}, key="open", timeout_ms=30000)
    uri, _, _ = multilayer_plate(show)
    await mutate(client, queue(workfile, input_plates={"1": uri}), key="run")
    name = (await fake(worker, "GET", "/fake/state"))["prompts"][-1]["1"]["inputs"]["image"]
    sent = read_exr(show.scratch / "comfyui" / "input" / name)
    assert sorted(sent) == ["B", "G", "R"]  # X, Y, Z as R, G, B
    assert float(sent["G"].min()) == 1.0 and float(sent["R"].max()) == 0.0
    assert worker._scene.state.run["colour"] is None


async def test_what_the_boundary_refuses(
    start: Callable[..., Any], show: Show, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("OCIO", raising=False)
    asks = {"editable": ["1.image"], "plates": {"1": {"workflow_colourspace": LIN_709}}}
    # At open: no config to convert by, and names the show's config has not.
    client, _ = await start()
    error = await client.error(DCC_SCENE_ERROR, "scene.open", {"workfile": show.workflow("a", PLATE_GRAPH, asks)}, key="o1", timeout_ms=30000)
    assert error["data"]["detail"] == "OCIO_CONFIG_MISSING"
    client, _ = await start(ocio_config=STUDIO)
    for name, template, detail in [
        ("b", {"plates": {"1": {"workflow_colourspace": "no such space"}}}, "COLOURSPACE_NOT_IN_CONFIG"),
        ("c", {"plates": {"1": {"workflow_colourspace": LIN_709, "plate_role": "no_such_role"}}}, "ROLE_NOT_IN_CONFIG"),
        ("d", {"plates": {"1": {"plate_role": "scene_linear"}}}, "PLATE_ROLE_WITHOUT_CONVERSION"),
        ("e", {"output_colourspace": "no such space"}, "COLOURSPACE_NOT_IN_CONFIG"),
        ("e2", {"plates": {"1": {}}}, "TEMPLATE_LIST_INVALID"),
    ]:
        error = await client.error(DCC_SCENE_ERROR, "scene.open", {"workfile": show.workflow(name, PLATE_GRAPH, template)}, key=f"o-{name}", timeout_ms=30000)
        assert error["data"]["detail"] == detail, name
    bad = show.root / "broken.ocio"
    bad.parent.mkdir(parents=True, exist_ok=True)
    bad.write_text("not a config", encoding="utf-8")
    client, _ = await start(ocio_config=bad.as_posix())
    error = await client.error(DCC_SCENE_ERROR, "scene.open", {"workfile": show.workflow("f", PLATE_GRAPH, asks)}, key="o-f", timeout_ms=30000)
    assert error["data"]["detail"] == "OCIO_CONFIG_INVALID"
    # At the run: the layer, and what it holds.
    client, worker = await start(ocio_config=STUDIO)
    uri, _, _ = multilayer_plate(show)
    png = show.shot / "plates" / "plate.png"
    __import__("PIL.Image").Image.new("RGB", (8, 8)).save(png)
    for name, entry, plate, detail in [
        ("g", {"layer": "ViewLayer.Nope"}, uri, "LAYER_NOT_FOUND"),
        ("h", {"workflow_colourspace": LIN_709}, uri, "LAYER_REQUIRED"),
        ("i", {"layer": "ViewLayer.Depth", "workflow_colourspace": LIN_709}, uri, "NOT_A_COLOUR_LAYER"),
        ("j", {"layer": "ViewLayer.Combined"}, png.as_posix(), "PLATE_NOT_EXR"),
    ]:
        workfile = show.workflow(name, PLATE_GRAPH, {"editable": ["1.image"], "plates": {"1": entry}})
        await client.result("scene.open", {"workfile": workfile}, key=f"open-{name}", timeout_ms=30000)
        for dry_run in (True, False):
            # A dry run reads the header and refuses as the run would, writing nothing.
            error = await client.error(
                DCC_SCENE_ERROR, "scene.mutate",
                {"ops": [queue(workfile, input_plates={"1": plate})], "dry_run": dry_run},
                key=f"run-{name}-{dry_run}",
            )
            assert error["data"]["detail"] == detail, (name, dry_run)
            if detail == "LAYER_NOT_FOUND":
                assert error["data"]["layers"] == ["ViewLayer.Combined", "ViewLayer.Depth", "ViewLayer.Normal"]
    assert not list((show.scratch / "comfyui" / "input").glob("bjorn_*"))
    # A node that converts and is given no plate would run the workfile's own image, never
    # converted, under a record saying it was.
    workfile = show.workflow("k", PLATE_GRAPH, {"editable": ["1.image"], "plates": {"1": {"workflow_colourspace": LIN_709}}})
    await client.result("scene.open", {"workfile": workfile}, key="open-k", timeout_ms=30000)
    data = await refused(client, DCC_SCENE_ERROR, queue(workfile), key="run-k")
    assert data["detail"] == "PLATE_REQUIRED" and data["target"] == "nodes/1"


async def test_a_plate_prepared_under_another_list_is_not_kept(start: Callable[..., Any], show: Show) -> None:
    """A rollback past a reopen brings back a run whose plate was converted under the list
    as it was then: it is not run again under the list as it is now."""
    client, _ = await start(ocio_config=STUDIO)
    entry = {"layer": "ViewLayer.Combined", "workflow_colourspace": LIN_709}
    workfile = show.workflow("kept", PLATE_GRAPH, {"editable": ["1.image"], "plates": {"1": entry}})
    await client.result("scene.open", {"workfile": workfile}, key="open", timeout_ms=30000)
    uri, _, _ = multilayer_plate(show)
    await mutate(client, queue(workfile, input_plates={"1": uri}), key="first")
    # The same plate kept: no input_plates, and the list unchanged.
    second = await mutate(client, queue(workfile), key="second")
    show.workflow("kept", PLATE_GRAPH, {"editable": ["1.image"], "plates": {"1": entry | {"workflow_colourspace": "ACES2065-1"}}})
    await client.result("scene.open", {"workfile": workfile}, key="reopen", timeout_ms=30000)
    await client.result("scene.checkpoint", {"action": "rollback", "checkpoint_ref": second["checkpoint_ref"]}, key="rb")
    data = await refused(client, DCC_SCENE_ERROR, queue(workfile), key="third")
    assert data["detail"] == "PLATE_REQUIRED"
    # Nor when the list now converts nothing for that node (Qwen's review of #63): the graph
    # still names the converted copy, which would run unrecorded.
    show.workflow("kept", PLATE_GRAPH, {"editable": ["1.image"], "plates": {"1": {"layer": "ViewLayer.Combined"}}})
    await client.result("scene.open", {"workfile": workfile}, key="reopen2", timeout_ms=30000)
    await client.result("scene.checkpoint", {"action": "rollback", "checkpoint_ref": second["checkpoint_ref"]}, key="rb2")
    data = await refused(client, DCC_SCENE_ERROR, queue(workfile), key="fourth")
    assert data["detail"] == "PLATE_REQUIRED"
    # Sent again, it runs.
    await mutate(client, queue(workfile, input_plates={"1": uri}), key="fifth")


async def test_a_deleted_converting_node_needs_no_plate(start: Callable[..., Any], show: Show) -> None:
    """Qwen's review of #63: a node the graph no longer has is no node to give a plate."""
    client, _ = await start(ocio_config=STUDIO)
    graph = {**PLATE_GRAPH, "9": {"class_type": "LoadImage", "inputs": {"image": "other.png"}}}
    template = {
        "editable": ["1.image"], "allow_graph_edits": True,
        "plates": {"9": {"workflow_colourspace": LIN_709}},
    }
    workfile = show.workflow("deleted", graph, template)
    await client.result("scene.open", {"workfile": workfile}, key="open", timeout_ms=30000)
    plate = show.shot / "plates" / "p.png"
    plate.parent.mkdir(parents=True, exist_ok=True)
    __import__("PIL.Image").Image.new("RGB", (8, 8), (9, 90, 200)).save(plate)
    data = await refused(client, DCC_SCENE_ERROR, queue(workfile, input_plates={"1": plate.as_posix()}), key="needs")
    assert data["detail"] == "PLATE_REQUIRED" and data["target"] == "nodes/9"
    await mutate(
        client, {"op": "delete_node", "target": "nodes/9"},
        queue(workfile, input_plates={"1": plate.as_posix()}), key="run",
    )


# --- validate ---


async def test_the_rules(comfy: tuple[RpcClient, ComfyUiWorker], show: Show) -> None:
    client, worker = comfy
    await client.result("scene.validate", {"rules": ["dependencies"]}, key="deps")
    error = await client.error(VALIDATION_FAILED, "scene.validate", {"rules": ["not_blank"]}, key="none")
    assert error["data"]["detail"] == "NO_OUTPUTS"
    await mutate(client, queue(workfile_of(show)), key="run")
    await client.result(
        "scene.validate", {"rules": ["output_resolution", "not_blank", "vram_headroom"], "expected": {"resolution": [64, 64]}}, key="ok"
    )
    error = await client.error(
        VALIDATION_FAILED, "scene.validate", {"rules": ["output_resolution", "output_float"], "expected": {"resolution": [32, 32]}}, key="bad"
    )
    assert [issue["code"] for issue in error["data"]["issues"]] == ["RESOLUTION_MISMATCH", "NOT_EXR"]
    missing = await client.error(DCC_SCENE_ERROR, "scene.validate", {"rules": ["output_resolution"]}, key="m")
    assert missing["data"]["detail"] == "EXPECTED_MISSING"
    unknown = await client.error(DCC_SCENE_ERROR, "scene.validate", {"rules": ["no_such_rule"]}, key="u")
    assert unknown["data"] == {"detail": "UNKNOWN_RULE", "rule": "no_such_rule"}

    await fake(worker, "POST", "/fake/faults", {"black": 1})
    await mutate(client, set_param("5", "seed", 3), queue(workfile_of(show)), key="black")
    error = await client.error(VALIDATION_FAILED, "scene.validate", {"rules": ["not_blank"]}, key="blank")
    assert error["data"]["detail"] == "SOLID_BLACK_OR_CENSORED_FRAME"


# --- export ---


async def test_export_publishes_the_images_and_the_snapshot_once(
    comfy: tuple[RpcClient, ComfyUiWorker], show: Show
) -> None:
    client, _ = comfy
    nothing = await refused(client, DCC_SCENE_ERROR, {"op": "export", "target": "/", "output_uri": show.publish("out.png")})
    assert nothing["detail"] == "NOTHING_TO_EXPORT"
    run = await mutate(client, queue(workfile_of(show)), key="run")
    target = show.publish("sh010_comfy_v001.png")
    result = await mutate(client, {"op": "export", "target": "/", "output_uri": target}, key="export")
    output = result["outputs"][0]
    assert output["artifact_uri"] == target
    snapshot_uri = show.publish("sh010_comfy_v001.comfy.json")
    assert output["snapshot_uri"] == snapshot_uri
    assert Path(target).read_bytes() == Path(run["outputs"][0]["files"][0]).read_bytes()
    snapshot = json.loads(Path(snapshot_uri).read_text(encoding="utf-8"))
    assert snapshot["run"]["graph"]["5"]["inputs"]["seed"] == run["outputs"][0]["seeds"]["5.seed"]
    assert snapshot["run"]["seeds"] == [{"input": "5.seed", "value": run["outputs"][0]["seeds"]["5.seed"], "derived": True}]
    assert snapshot["run"]["models"] == [{"node_id": "1", "input": "ckpt_name", "name": "model_a.safetensors", "sha256": None}]
    assert snapshot["run"]["template_list"]["seeds"] == ["5.seed"]
    assert snapshot["published"][0]["uri"] == target
    again = await refused(client, DCC_SCENE_ERROR, {"op": "export", "target": "/", "output_uri": target}, key="again")
    assert again["detail"] == "PUBLISH_IMMUTABLE"
    # What the recipe tells the agent: a dry run is refused for a version that is taken.
    # Under another name, so that it is the folder that refuses it and not the file.
    another = show.publish("another.png")
    dry = await client.error(
        DCC_SCENE_ERROR, "scene.mutate",
        {"ops": [{"op": "export", "target": "/", "output_uri": another}], "dry_run": True},
        key="dry", timeout_ms=30000,
    )
    assert dry["data"]["detail"] == "PUBLISH_IMMUTABLE"
    wrong = await refused(client, DCC_SCENE_ERROR, {"op": "export", "target": "/", "output_uri": show.publish("x.exr", "v002")}, key="w")
    assert wrong["detail"] == "UNSUPPORTED_EXPORT_FORMAT"


# --- checkpoints ---


async def test_rollback_restores_the_graph_and_a_respawn_has_the_checkpoints(
    comfy: tuple[RpcClient, ComfyUiWorker], start: Callable[..., Any], show: Show
) -> None:
    client, worker = comfy
    first = await mutate(client, set_param("2", "text", "a green chair"), key="text")
    await mutate(client, queue(workfile_of(show)), key="run")
    await client.result("scene.checkpoint", {"action": "rollback", "checkpoint_ref": first["checkpoint_ref"]}, key="rb")
    inspected = await client.result("scene.inspect", {"target": "nodes/2", "fields": ["inputs"]}, key="i")
    assert inspected["items"][0]["inputs"]["text"] == "a red chair"
    assert (await context(client))["last_output_uris"] == []
    assert (show.scratch / CHECKPOINT_FILE).is_file()

    await mutate(client, set_param("2", "text", "kept"), key="kept")
    respawned, _ = await start()
    await respawned.result("scene.open", {"workfile": workfile_of(show)}, key="open2", timeout_ms=30000)
    listed = await respawned.result("scene.checkpoint", {"action": "list"}, key="list")
    assert len(listed["checkpoints"]) == 2
    await respawned.result("scene.checkpoint", {"action": "rollback"}, key="rb2")
    inspected = await respawned.result("scene.inspect", {"target": "nodes/2", "fields": ["inputs"]}, key="i2")
    assert inspected["items"][0]["inputs"]["text"] == "a red chair"


# --- the command ---


def test_the_command_refuses_another_dcc(tmp_path: Path) -> None:
    command = [
        sys.executable, "-m", "vfx_comfyui_worker", "--tcp-port", "0", "--dcc", "usd", "--shot", "sh010",
        "--scratch-dir", str(tmp_path), "--comfyui-main", str(FAKE), "--comfyui-python", sys.executable,
    ]
    done = subprocess.run(command, env=token_env("t"), capture_output=True, timeout=60, check=False)
    assert done.returncode == 2 and b"--dcc must be comfyui" in done.stderr


def alive(pid: int) -> bool:
    if sys.platform == "win32":
        listed = subprocess.run(
            ["tasklist", "/FI", f"PID eq {pid}", "/NH"], capture_output=True, text=True, check=False
        )
        return str(pid) in listed.stdout
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    return True


@pytest.mark.skipif(sys.platform == "darwin", reason="nothing ties a child to its parent on macOS")
def test_a_killed_worker_takes_its_comfyui_with_it(tmp_path: Path) -> None:
    """However the worker ends: a ComfyUI left behind would hold its GPU memory and port."""
    command = [
        sys.executable, "-m", "vfx_comfyui_worker", "--tcp-port", "0", "--dcc", "comfyui", "--shot", "sh010",
        "--scratch-dir", str(tmp_path), "--comfyui-main", str(FAKE), "--comfyui-python", sys.executable,
    ]
    process = subprocess.Popen(command, env=token_env("t"), stderr=subprocess.PIPE)
    pid_file = tmp_path / "comfyui" / "user" / "fake.pid"
    try:
        assert listening_endpoint(process).startswith("tcp://127.0.0.1:")
        deadline = time.monotonic() + 30
        while not pid_file.is_file() and time.monotonic() < deadline:
            time.sleep(0.1)
        comfyui = int(pid_file.read_text(encoding="utf-8"))
        assert alive(comfyui)
    finally:
        process.kill()  # TerminateProcess on Windows, SIGKILL elsewhere: no cleanup runs
        process.wait(30)
    deadline = time.monotonic() + 10
    while alive(comfyui) and time.monotonic() < deadline:
        time.sleep(0.1)
    assert not alive(comfyui)


# --- found in review ---


async def test_a_cancel_while_the_prompt_is_sent_still_stops_it(
    comfy: tuple[RpcClient, ComfyUiWorker], show: Show
) -> None:
    """Cancelled before ComfyUI queued the prompt: the first interrupt stops nothing, and the
    prompt must not then run with nobody watching."""
    client, worker = comfy
    await client.result("scene.mutate", {"ops": [set_param("5", "steps", 60)]}, key="steps")
    await fake(worker, "POST", "/fake/faults", {"slow_prompt": 1, "slow": 1})
    await client.error(COOK_TIMEOUT, "scene.mutate", {"ops": [queue(workfile_of(show))]}, key="t", timeout_ms=300)
    deadline = time.monotonic() + 8
    while time.monotonic() < deadline:
        state = await fake(worker, "GET", "/fake/state")
        if state["interrupted"]:
            break
        await asyncio.sleep(0.2)
    assert len(state["interrupted"]) == 1


async def test_a_comfyui_that_never_starts_is_said_so(
    start: Callable[..., Any], show: Show, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import vfx_comfyui_worker.process as process

    monkeypatch.setattr(process, "GIVE_UP_STARTS", 1)
    broken = tmp_path / "broken_main.py"
    broken.write_text("raise SystemExit(3)\n", encoding="utf-8")
    monkeypatch.setattr(sys.modules[__name__], "FAKE", broken)
    client, _ = await start()
    workfile = show.workflow("txt2img", TXT2IMG, LIST)
    error = await client.error(DCC_SCENE_ERROR, "scene.open", {"workfile": workfile}, key="o", timeout_ms=9000)
    assert error["data"] == {"detail": "COMFYUI_WONT_START", "starts": 1, "exit_code": 3}


async def test_a_model_added_since_comfyui_started_is_found(comfy: tuple[RpcClient, ComfyUiWorker]) -> None:
    client, worker = comfy
    await client.result("scene.inspect", {"target": "/"}, key="read")  # /object_info is kept now
    await fake(worker, "POST", "/fake/models", {"name": "added.safetensors"})
    await mutate(client, set_param("1", "ckpt_name", "added.safetensors"), key="added")


async def test_a_frame_with_nan_is_not_called_black(start: Callable[..., Any], show: Show) -> None:
    from PIL import Image

    client, worker = await start()
    workfile = show.workflow("plate", PLATE_GRAPH, {"editable": ["1.image"]})
    await client.result("scene.open", {"workfile": workfile}, key="open", timeout_ms=30000)
    plate = show.shot / "plates" / "sh010_plate.png"
    plate.parent.mkdir(parents=True)
    Image.new("RGB", (8, 8), (200, 30, 30)).save(plate)
    await fake(worker, "POST", "/fake/faults", {"nan": 1})
    result = await mutate(client, queue(workfile, input_plates={"1": plate.as_posix()}), key="run")
    error = await client.error(VALIDATION_FAILED, "scene.validate", {"rules": ["not_blank"]}, key="nan")
    assert error["data"]["detail"] == "NON_FINITE_PIXELS"
    Path(result["outputs"][0]["files"][0]).write_bytes(b"not an exr")
    error = await client.error(DCC_SCENE_ERROR, "scene.validate", {"rules": ["output_float"]}, key="cut")
    assert error["data"]["detail"] == "OUTPUT_UNREADABLE"


async def test_a_padding_only_name_gets_a_snapshot_name(comfy: tuple[RpcClient, ComfyUiWorker], show: Show) -> None:
    client, _ = comfy
    await mutate(client, queue(workfile_of(show)), key="run")
    result = await mutate(client, {"op": "export", "target": "/", "output_uri": show.publish("####.png")}, key="e")
    assert result["outputs"][0]["artifact_uri"] == show.publish("0001.png")
    assert result["outputs"][0]["snapshot_uri"] == show.publish("snapshot.comfy.json")


def test_a_bound_or_choice_the_wire_cannot_carry_is_not_shown() -> None:
    from vfx_comfyui_worker.worker import _describe

    floats = _describe(["FLOAT", {"min": -float("inf"), "max": 1e20, "step": 0.5}], 1.0)
    assert floats == {"value": 1.0, "type": "FLOAT", "max": 2**53 - 1, "step": 0.5}
    combo = _describe([[1, 2**60, "a", float("nan")], {}], "a")
    assert combo == {"value": "a", "type": "COMBO", "choices": [1, "a"]}


async def test_the_command_takes_relative_paths(tmp_path: Path, show: Show) -> None:
    """ComfyUI runs in its checkout's folder, so a relative scratch dir must still name the
    worker's own."""
    command = [
        sys.executable, "-m", "vfx_comfyui_worker", "--tcp-port", "0", "--dcc", "comfyui", "--shot", "sh010",
        "--scratch-dir", "scratch", "--allowed-root", str(show.root),
        "--comfyui-main", str(FAKE), "--comfyui-python", sys.executable,
    ]
    process = subprocess.Popen(command, env=token_env("t"), stderr=subprocess.PIPE, cwd=tmp_path)
    try:
        client = await RpcClient.connect(await asyncio.to_thread(listening_endpoint, process), "t")
        workfile = show.workflow("txt2img", TXT2IMG, LIST)
        deadline = time.monotonic() + 30
        while True:  # the client waits 10 s a call; ComfyUI's start is the worker's to wait for
            response = await client.call("scene.open", {"workfile": workfile}, key="open", timeout_ms=5000)
            if "result" in response or time.monotonic() > deadline:
                break
        assert "result" in response, response
        result = await client.result("scene.mutate", {"ops": [queue(workfile)]}, key="run", timeout_ms=9000)
        file = Path(result["outputs"][0]["files"][0])
        assert file.is_file() and (tmp_path / "scratch" / "comfyui" / "output") in file.parents
        await client.close()
    finally:
        process.kill()
        process.wait(30)



# --- found in Copilot's review ---


async def test_a_run_waits_for_its_history(comfy: tuple[RpcClient, ComfyUiWorker], show: Show) -> None:
    """ComfyUI says a run succeeded before it writes the run's history."""
    client, worker = comfy
    await fake(worker, "POST", "/fake/faults", {"late_history": 1})
    result = await mutate(client, queue(workfile_of(show)), key="late")
    assert len(result["outputs"][0]["files"]) == 1


async def test_a_run_with_no_history_is_said_so(
    comfy: tuple[RpcClient, ComfyUiWorker], show: Show, monkeypatch: pytest.MonkeyPatch
) -> None:
    import vfx_comfyui_worker.client as client_module

    monkeypatch.setattr(client_module, "HISTORY_WAIT_S", 0.5)
    client, worker = comfy
    await fake(worker, "POST", "/fake/faults", {"no_history": 1})
    error = await refused(client, DCC_SCENE_ERROR, queue(workfile_of(show)), key="none")
    assert error["detail"] == "RUN_HISTORY_MISSING" and error["op_index"] == 0


async def test_a_python_that_cannot_run_is_a_failed_start(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import vfx_comfyui_worker.process as process

    monkeypatch.setattr(process, "GIVE_UP_STARTS", 2)
    monkeypatch.setattr(process, "RESTART_PAUSE_S", (0.05, 0.1))
    not_a_program = tmp_path / "python.txt"
    not_a_program.write_text("not a program\n", encoding="utf-8")
    comfy = ComfyProcess(ComfyOptions(main=FAKE, python=not_a_program, folder=tmp_path / "comfyui"))
    comfy.start()
    try:
        with pytest.raises(process.ComfyWontStart) as raised:
            await asyncio.wait_for(comfy.ready(), 10)
        assert raised.value.starts >= 2 and raised.value.exit_code is None
    finally:
        await comfy.stop()


def test_a_solid_colour_is_blank_whatever_the_colour(tmp_path: Path) -> None:
    from PIL import Image
    from vfx_comfyui_worker.rules import RuleInput, check

    red, noise = tmp_path / "red.png", tmp_path / "noise.png"
    Image.new("RGB", (16, 16), (255, 0, 0)).save(red)
    Image.effect_noise((16, 16), 64).convert("RGB").save(noise)
    given = RuleInput(graph={}, object_info={}, outputs=[red, noise], vram_free_mb=None, expected={})
    issues = check(["not_blank"], given)
    assert [(issue.code, issue.target) for issue in issues] == [("SOLID_BLACK_OR_CENSORED_FRAME", "red.png")]


def test_a_model_is_looked_for_in_its_loader_s_category(tmp_path: Path) -> None:
    from vfx_comfyui_worker.models import ModelFiles

    checkout = tmp_path / "comfy"
    for kind, body in (("checkpoints", b"ckpt"), ("vae", b"vae"), ("clip", b"te"), ("clip_vision", b"cv")):
        (checkout / "models" / kind).mkdir(parents=True)
        (checkout / "models" / kind / "m.safetensors").write_bytes(body)
    (checkout / "models" / "loras").mkdir()
    (checkout / "models" / "loras" / "only.safetensors").write_bytes(b"lora")
    files = ModelFiles(checkout, None, tmp_path)
    assert files.find("m.safetensors", "ckpt_name").read_bytes() == b"ckpt"
    assert files.find("m.safetensors", "vae_name").read_bytes() == b"vae"
    assert files.find("m.safetensors", "clip_name") is None  # a text encoder or a CLIP vision model
    assert files.find("m.safetensors", "some_custom_input") is None  # four files of that name
    assert files.find("only.safetensors", "some_custom_input").read_bytes() == b"lora"


async def test_a_plate_copied_before_is_still_the_run_s(start: Callable[..., Any], show: Show) -> None:
    from PIL import Image

    client, _ = await start()
    workfile = show.workflow("plate", PLATE_GRAPH, {"editable": ["1.image"], "seeds": []})
    await client.result("scene.open", {"workfile": workfile}, key="open", timeout_ms=30000)
    plate = show.shot / "plates" / "sh010_plate.png"
    plate.parent.mkdir(parents=True)
    Image.new("RGB", (8, 8), (200, 30, 30)).save(plate)
    await mutate(client, queue(workfile, input_plates={"1": plate.as_posix()}), key="first")
    await mutate(client, queue(workfile), key="again")
    result = await mutate(client, {"op": "export", "target": "/", "output_uri": show.publish("plate.exr")}, key="e")
    snapshot = json.loads(Path(result["outputs"][0]["snapshot_uri"]).read_text(encoding="utf-8"))
    assert [p["uri"] for p in snapshot["run"]["plates"]] == [plate.as_posix()]


async def test_a_deleted_seed_node_is_no_seed_to_set(start: Callable[..., Any], show: Show) -> None:
    client, _ = await start()
    workfile = show.workflow("edits", TXT2IMG, {**LIST, "allow_graph_edits": True})
    await client.result("scene.open", {"workfile": workfile}, key="open", timeout_ms=30000)
    params = {"seed": 3, "steps": 4, "cfg": 1.0, "sampler_name": "euler", "scheduler": "normal", "denoise": 1.0}
    links = [("1", 0, 0), ("2", 0, 6), ("3", 0, 7), ("4", 0, 8)]
    await mutate(
        client,
        {"op": "delete_node", "target": "nodes/5"},
        {"op": "create_node", "parent": "/", "node_type": "KSampler", "name": "9", "params": params},
        *({"op": "connect", "from": f"nodes/{a}", "from_output": o, "to": "nodes/9", "to_input": i} for a, o, i in links),
        {"op": "connect", "from": "nodes/9", "from_output": 0, "to": "nodes/6", "to_input": 0},
        key="swap",
    )
    result = await mutate(client, queue(workfile), key="run")
    assert result["outputs"][0]["seeds"] == {} and len(result["outputs"][0]["files"]) == 1


# --- found in Qwen's review ---


async def test_a_number_for_a_model_name_is_a_type_mismatch(comfy: tuple[RpcClient, ComfyUiWorker]) -> None:
    """Not -32008: a missing model halts the event's retries for a TD, a wrong type is the
    agent's to fix."""
    client, _ = comfy
    for slug, value in (("int", 5), ("bool", True), ("list", ["model_a.safetensors"])):
        error = await refused(client, DCC_SCENE_ERROR, set_param("1", "ckpt_name", value), key=slug)
        assert error["detail"] == "PARAM_TYPE_MISMATCH"


def test_a_loader_s_setting_is_no_model() -> None:
    from vfx_comfyui_worker.graph import check_value, models_of

    info = {
        "category": "model/loaders",
        "input": {"required": {
            "unet_name": [["flux.safetensors"], {}],
            "weight_dtype": [["default", "fp8_e4m3fn"], {"advanced": True}],
        }},
        "input_order": {"required": ["unet_name", "weight_dtype"]},
    }
    graph = {"1": {"class_type": "UNETLoader", "inputs": {"unet_name": "flux.safetensors", "weight_dtype": "default"}}}
    assert models_of(graph, {"UNETLoader": info}) == [{"node_id": "1", "input": "unet_name", "name": "flux.safetensors"}]
    spec = info["input"]["required"]["weight_dtype"]
    assert check_value(info, spec, "fp16", "weight_dtype")[1] == "PARAM_OUT_OF_RANGE"
    empty = [[], {}]  # no model installed: a loader's *_name is still a model
    assert check_value(info, empty, "flux.safetensors", "unet_name")[1] == "DEPENDENCY_MISSING"


async def test_a_node_id_that_is_a_digit_but_no_number_is_listed(start: Callable[..., Any], show: Show) -> None:
    client, _ = await start()
    graph = json.loads(json.dumps(TXT2IMG))
    graph["²"] = graph.pop("7")
    workfile = show.workflow("superscript", graph, {**LIST, "allow_graph_edits": True})
    await client.result("scene.open", {"workfile": workfile}, key="open", timeout_ms=30000)
    nodes = await client.result("scene.inspect", {"target": "/"}, key="i")
    assert [item["path"] for item in nodes["items"]][-1] == "nodes/²"


def test_the_comfyui_paths_come_from_the_environment(tmp_path: Path, show: Show) -> None:
    """agents.json's sidecar_cmd is `uv run comfyui-worker`: the supervisor adds only the 6.1
    flags, so the machine's paths come from the environment."""
    base = [
        sys.executable, "-m", "vfx_comfyui_worker", "--tcp-port", "0", "--dcc", "comfyui", "--shot", "sh010",
        "--scratch-dir", str(tmp_path / "scratch"), "--allowed-root", str(show.root),
    ]
    env = {k: v for k, v in token_env("t").items() if not k.startswith("VFX_COMFYUI")}
    missing = subprocess.run(base, env=env, capture_output=True, text=True, timeout=60)
    assert missing.returncode == 2 and "$VFX_COMFYUI" in missing.stderr
    env |= {"VFX_COMFYUI": str(FAKE), "VFX_COMFYUI_PYTHON": sys.executable}
    process = subprocess.Popen(base, env=env, stderr=subprocess.PIPE)
    try:
        assert listening_endpoint(process)
    finally:
        process.kill()
        process.wait(30)
