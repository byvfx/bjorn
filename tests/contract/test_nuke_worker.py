"""The Nuke sidecar (spec 6.13, ADR-044), over the wire, inside a real Nuke.

Skipped unless ``VFX_NUKE`` names a Nuke; ``VFX_NUKE_ARGS`` has the flags that Nuke needs to
start (``--indie`` on an Indie licence). Skipped too where that Nuke runs no script: no
licence, or a build past its date. The scripts the tests open are written by the Nuke they run
on (``nuke_scene.py``), since an Indie licence saves ``.nkind`` and opens nothing else. Most
tests share one worker process and open a workfile of their own; the ones about the process
itself start their own.
"""

from __future__ import annotations

import asyncio
import importlib.util
import json
import os
import secrets
import shutil
import subprocess
import threading
import time
from collections import deque
from collections.abc import AsyncIterator, Callable, Iterator
from pathlib import Path
from typing import Any

import numpy as np
import OpenEXR
import pytest
from conftest import CONTEXT_READ_BUDGET_S, RpcClient
from PIL import Image
from test_mock_worker_cli import listening_endpoint, token_env
from vfx_contracts.app_state import NukeContext
from vfx_sidecar_common import EXIT_ABANDONED

REPO = Path(__file__).resolve().parents[2]
WORKER = REPO / "packages" / "sidecars" / "nuke-worker"
NUKE = os.environ.get("VFX_NUKE")

pytestmark = pytest.mark.skipif(NUKE is None, reason="no Nuke (set VFX_NUKE)")

ALL_PATHS = ["/", "grade", "grp", "grp.inner", "loose", "out", "plate"]
LAYERS = ["rgba", "depth", "beauty"]


def _installer() -> Any:
    spec = importlib.util.spec_from_file_location("nuke_install_deps", WORKER / "install_deps.py")
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def nuke_command() -> list[str]:
    assert NUKE is not None
    return [NUKE, *_installer().nuke_args()]


@pytest.fixture(scope="session")
def ready() -> list[str]:
    """How this Nuke is started, with the worker's dependencies installed for its Python.
    A Nuke that runs no script skips the tests: there is nothing of the worker's to fail."""
    installer = _installer()
    command = nuke_command()
    try:
        version = installer.nuke_python(command[0], command[1:])
    except RuntimeError as error:
        pytest.skip(f"this Nuke runs no script: {error}")
    if not (installer.deps_dir(version) / "pydantic").is_dir():
        installer.install(command[0], command[1:])
    return command


@pytest.fixture(scope="session")
def scenes(ready: list[str], tmp_path_factory: pytest.TempPathFactory) -> tuple[Path, str]:
    """The folder with the scripts ``nuke_scene.py`` writes, and the extension this licence
    gave them."""
    folder = tmp_path_factory.mktemp("nuke-scenes")
    script = Path(__file__).with_name("nuke_scene.py")
    done = subprocess.run(
        [*ready, "-t", str(script), str(folder)],
        capture_output=True, text=True, timeout=600, check=False, stdin=subprocess.DEVNULL,
    )  # fmt: skip
    marker = [line for line in done.stdout.splitlines() if line.startswith("NUKE_SCENE_WRITTEN ")]
    assert marker, done.stdout[-2000:] + done.stderr[-2000:]
    return folder, marker[-1].split()[1]


class Shot:
    """One test's show folder with a copy of a test script in it."""

    def __init__(self, root: Path, scenes: tuple[Path, str], scene: str = "sh010") -> None:
        folder, self.ext = scenes
        self.root = root
        self.plates = folder / "plates"
        self.plate = (self.plates / "plate.%04d.exr").as_posix()
        self.folder = root / "TEST_SHOW" / "sq010" / "sh010" / "nuke"
        self.folder.mkdir(parents=True)
        self.workfile = self.folder / f"sh010{self.ext}"
        shutil.copyfile(folder / f"{scene}{self.ext}", self.workfile)

    def publish(self, version: str, name: str = "sh010_comp.####.exr") -> str:
        return (self.folder.parent / "comp" / "publish" / version / name).as_posix()


class Process:
    def __init__(self, nuke: list[str], scratch: Path, root: Path, *flags: str) -> None:
        self.token = secrets.token_urlsafe(24)
        self.scratch = scratch
        sidecar = ["--tcp-port", "0", "--dcc", "nuke", "--shot", "sh010"]
        self.popen = subprocess.Popen(
            [
                *nuke, "-t", str(WORKER / "worker.py"), *sidecar,
                "--scratch-dir", str(scratch), "--allowed-root", str(root), *flags,
            ],
            env=token_env(self.token),
            stderr=subprocess.PIPE,
            stdout=subprocess.DEVNULL,
            stdin=subprocess.DEVNULL,
        )  # fmt: skip
        self.endpoint = listening_endpoint(self.popen)
        # Nuke and the worker go on writing to stderr: a pipe nobody reads fills up, and the
        # worker would stop at its next line.
        self.log: deque[bytes] = deque(maxlen=200)
        assert self.popen.stderr is not None
        self._reader = threading.Thread(target=self.log.extend, args=(self.popen.stderr,), daemon=True)
        self._reader.start()

    def stop(self) -> None:
        self.popen.kill()
        self.popen.wait(timeout=30)
        self._reader.join(timeout=10)
        assert self.popen.stderr is not None
        self.popen.stderr.close()


@pytest.fixture(scope="module")
def shared(
    ready: list[str], tmp_path_factory: pytest.TempPathFactory
) -> Iterator[tuple[Process, Path]]:
    """One worker for the tests that only need a script: starting Nuke takes seconds."""
    root = tmp_path_factory.mktemp("nuke-shows")
    process = Process(ready, tmp_path_factory.mktemp("nuke-scratch"), root)
    yield process, root
    process.stop()


@pytest.fixture
async def nuke(
    shared: tuple[Process, Path], scenes: tuple[Path, str]
) -> AsyncIterator[tuple[RpcClient, Shot]]:
    """A client of the shared worker with this test's own workfile open, its checkpoints
    reset."""
    process, root = shared
    shot = Shot(root / secrets.token_hex(4), scenes)
    client = await RpcClient.connect(process.endpoint, process.token)
    await client.result(
        "scene.open", {"workfile": shot.workfile.as_posix(), "reset_checkpoints": True}, key="open"
    )
    yield client, shot
    await client.close()
    assert not client.contract_violations, client.contract_violations


@pytest.fixture
async def spawn(ready: list[str], tmp_path: Path) -> AsyncIterator[Callable[..., Any]]:
    """Start a worker of the test's own: ``await spawn()`` gives ``(process, client)``."""
    processes: list[Process] = []
    clients: list[RpcClient] = []

    async def start(*flags: str) -> tuple[Process, RpcClient]:
        scratch = tmp_path / "scratch"
        process = await asyncio.to_thread(Process, ready, scratch, tmp_path, *flags)
        processes.append(process)
        client = await RpcClient.connect(process.endpoint, process.token)
        clients.append(client)
        return process, client

    yield start
    for client in clients:
        await client.close()
    for process in processes:
        process.stop()
    violations = [violation for client in clients for violation in client.contract_violations]
    assert not violations, violations


async def mutate(client: RpcClient, *ops: dict[str, Any], key: str, **more: Any) -> dict[str, Any]:
    meta = {name: more.pop(name) for name in ("timeout_ms",) if name in more}
    meta.setdefault("timeout_ms", 60_000)
    return await client.result("scene.mutate", {"ops": list(ops), **more}, key=key, **meta)


async def refused(client: RpcClient, *ops: dict[str, Any], **more: Any) -> dict[str, Any]:
    key = secrets.token_hex(4)
    error = await client.error(
        -32001, "scene.mutate", {"ops": list(ops), **more}, key=key, timeout_ms=60_000
    )
    return error["data"]


async def items(client: RpcClient, target: str = "/", **params: Any) -> list[dict[str, Any]]:
    result = await client.result("scene.inspect", {"target": target, **params}, key="inspect")
    return result["items"]


async def paths(client: RpcClient, target: str = "/", **params: Any) -> list[str]:
    return [item["path"] for item in await items(client, target, **params)]


async def properties(client: RpcClient, target: str) -> dict[str, Any]:
    return (await items(client, target, depth=0, fields=["properties"]))[0]["properties"]


async def knob(client: RpcClient, target: str, name: str) -> Any:
    return (await properties(client, target))["knobs"][name]


async def context(client: RpcClient) -> dict[str, Any]:
    listed = await items(client, "/", fields=["dcc_context"])
    NukeContext.model_validate(listed[0]["dcc_context"])
    return listed[0]["dcc_context"]


def set_param(target: str, param: str, value: Any) -> dict[str, Any]:
    return {"op": "set_param", "target": target, "param": param, "value": value}


def create(name: str, node_type: str = "NoOp", parent: str = "/", **params: Any) -> dict[str, Any]:
    op = {"op": "create_node", "parent": parent, "node_type": node_type, "name": name}
    return {**op, "params": params} if params else op


def delete(target: str) -> dict[str, Any]:
    return {"op": "delete_node", "target": target}


def connect(source: str, to: str, to_input: int = 0, from_output: int = 0) -> dict[str, Any]:
    return {"op": "connect", "from": source, "from_output": from_output, "to": to, "to_input": to_input}


def export(output_uri: str, target: str = "out", **more: Any) -> dict[str, Any]:
    return {"op": "export", "target": target, "output_uri": output_uri, **more}


def render(target: str = "out", **more: Any) -> dict[str, Any]:
    return {"op": "cook_or_render", "target": target, **more}


def tree(folder: Path) -> list[str]:
    return sorted(path.relative_to(folder).as_posix() for path in folder.rglob("*"))


# --- scene.open ---


async def test_open_answers_the_workfile_and_refuses_what_it_cannot_open(
    nuke: tuple[RpcClient, Shot],
) -> None:
    client, shot = nuke
    workfile = shot.workfile.as_posix()
    opened = await client.result("scene.open", {"workfile": workfile}, key="again")
    assert opened == {
        "workfile": workfile, "loaded": True, "dcc": "nuke", "active_checkpoint_ref": None
    }  # fmt: skip
    await mutate(client, create("marker"), key="mark")

    garbage = shot.folder / f"garbage{shot.ext}"
    garbage.write_text("not a script at all", encoding="utf-8")
    cut = shot.folder / f"cut{shot.ext}"
    cut.write_bytes(shot.workfile.read_bytes()[:200])
    other = shot.folder / ("plain.nk" if shot.ext == ".nkind" else "indie.nkind")
    other.write_text("Root {\n inputs 0\n}\n", encoding="utf-8")
    bracket = shot.folder / f"a[b]{shot.ext}"
    shutil.copyfile(shot.workfile, bracket)
    for path, detail in [
        (shot.folder / f"gone{shot.ext}", "WORKFILE_NOT_FOUND"),
        (garbage, "WORKFILE_UNREADABLE"),
        (cut, "WORKFILE_UNREADABLE"),
        (other, "WORKFILE_UNREADABLE"),
        (bracket, "WORKFILE_UNREADABLE"),
        (shot.root.parent.parent / f"outside{shot.ext}", "PATH_OUTSIDE_SANDBOX"),
    ]:
        error = await client.error(
            -32001, "scene.open", {"workfile": path.as_posix()}, key=secrets.token_hex(4)
        )
        assert error["data"]["detail"] == detail, (path.name, error)
        if detail == "WORKFILE_UNREADABLE":
            assert error["data"]["reason"] and len(error["data"]["reason"]) <= 300
        # Nuke empties its script before it reads another: the session's own is opened again.
        assert "marker" in await paths(client), path.name
        assert (await context(client))["nk_dirty"] is True


async def test_nothing_answers_before_a_scene_is_open(spawn: Callable[..., Any]) -> None:
    _, client = await spawn()
    for method, params in [
        ("scene.inspect", {"target": "/"}),
        ("scene.mutate", {"ops": [create("a")]}),
        ("scene.validate", {"rules": ["frame_range"]}),
        ("scene.checkpoint", {"action": "list"}),
    ]:
        error = await client.error(-32001, method, params, key=secrets.token_hex(4))
        assert error["data"]["detail"] == "NO_SCENE_OPEN"
    assert (await client.result("worker.ping", key="ping"))["active_task_id"] is None


# --- scene.inspect ---


async def test_inspect_lists_the_nodes_by_name_with_their_class(
    nuke: tuple[RpcClient, Shot],
) -> None:
    client, _ = nuke
    listed = await items(client)
    assert [item["path"] for item in listed] == ALL_PATHS
    kinds = {item["path"]: item["type"] for item in listed}
    assert kinds == {
        "/": "Root", "grade": "Grade", "grp": "Group", "grp.inner": "Blur", "loose": "Blur",
        "out": "Write", "plate": "Read",
    }  # fmt: skip
    assert await paths(client, depth=0) == ["/"]
    assert await paths(client, depth=1) == [path for path in ALL_PATHS if path != "grp.inner"]
    assert await paths(client, "grp") == ["grp", "grp.inner"]
    assert await paths(client, "grp.inner") == ["grp.inner"]
    assert await paths(client, query="blur") == ["grp.inner", "loose"]
    result = await client.result("scene.inspect", {"target": "/", "limit": 3}, key="limited")
    assert result["truncated"] is True and result["total_matched"] == 7
    assert len(result["items"]) == 3 and result["dirty"] is False

    for target, detail in [
        ("nope", "NODE_NOT_FOUND"),
        ("loose.size", "NODE_NOT_FOUND"),  # a knob is no node
        ("a b", "INVALID_PATH"),
        ("loose; delete loose", "INVALID_PATH"),
        ("[nodes]", "INVALID_PATH"),
        ("root", "INVALID_PATH"),
    ]:
        error = await client.error(-32001, "scene.inspect", {"target": target}, key=target)
        assert error["data"]["detail"] == detail, target
    assert await paths(client) == ALL_PATHS


async def test_inspect_gives_a_nodes_inputs_and_knobs_as_json_values(
    nuke: tuple[RpcClient, Shot],
) -> None:
    client, shot = nuke
    grade = await properties(client, "grade")
    assert grade["inputs"] == ["plate"]
    assert grade["knobs"]["white"] == 1.5 and grade["knobs"]["channels"] == "rgb"
    plate = await properties(client, "plate")
    assert plate["inputs"] == []
    assert plate["knobs"]["file"] == shot.plate
    assert (plate["knobs"]["first"], plate["knobs"]["last"]) == (1001, 1005)
    assert (await properties(client, "loose"))["knobs"]["size"] == 2
    script = await properties(client, "/")
    assert script["knobs"]["first_frame"] == 1001 and script["knobs"]["last_frame"] == 1005
    assert script["knobs"]["format"].endswith(" tiny")
    assert isinstance(script["nuke"], str) and script["indie"] is (shot.ext == ".nkind")


async def test_the_context_is_read_by_name(nuke: tuple[RpcClient, Shot]) -> None:
    client, shot = nuke
    assert await context(client) == {
        "kind": "nuke",
        "nk_dirty": False,
        "read_node_versions": {"plate": shot.plate},
        "expected_aovs": [],
        "write_node": "out",
    }
    await mutate(client, set_param("loose", "size", 3), key="dirty")
    assert (await context(client))["nk_dirty"] is True
    await client.error(
        -32002, "scene.validate",
        {"rules": ["expected_aovs"], "expected": {"expected_aovs": ["rgba", "crypto"]}}, key="v",
    )  # fmt: skip
    assert (await context(client))["expected_aovs"] == ["rgba", "crypto"]


async def test_the_context_of_a_crowded_script_is_read_within_its_budget(
    spawn: Callable[..., Any], scenes: tuple[Path, str], tmp_path: Path
) -> None:
    shot = Shot(tmp_path, scenes, "crowded")
    _, client = await spawn()
    await client.result(
        "scene.open", {"workfile": shot.workfile.as_posix()}, key="open", timeout_ms=60_000
    )
    started = time.perf_counter()
    result = await client.result(
        "scene.inspect", {"target": "/", "fields": ["dcc_context"]}, key="ctx", timeout_ms=30_000
    )
    took = time.perf_counter() - started
    read = result["items"][0]["dcc_context"]
    assert list(read["read_node_versions"]) == [f"read_{number:04d}" for number in range(100)]
    assert read["write_node"] == "out"  # of the 2,000 Reads and one Write
    assert took < CONTEXT_READ_BUDGET_S, took


# --- scene.mutate ---


async def test_set_param_sets_a_knob_by_name(nuke: tuple[RpcClient, Shot]) -> None:
    client, shot = nuke
    v002 = shot.folder / "plates" / "v002"
    shutil.copytree(shot.plates, v002)
    patched = (v002 / "plate.####.exr").as_posix()
    result = await mutate(
        client,
        set_param("loose", "size", [3, 4.5]),
        set_param("grade", "white", 2),
        set_param("grade", "mix", 0.25),
        set_param("loose", "disable", True),
        set_param("loose", "filter", "box"),
        set_param("loose", "channels", "rgb"),
        set_param("loose", "label", "two\nlines {and a brace"),
        set_param("plate", "file", patched),  # a Read patched to another version
        set_param("plate", "last", 1004.0),  # an integral float is an integer
        set_param("/", "last_frame", 1004),
        set_param("/", "format", "HD_1080"),
        set_param("grade", "name", "grade"),  # its own name is not taken
        set_param("loose", "name", "soft"),
        set_param("grp.inner", "size", 7),
        key="set",
    )
    assert result["applied_ops"] == 14 and result["checkpoint_ref"]
    soft = (await properties(client, "soft"))["knobs"]
    assert soft["size"] == [3, 4.5] and soft["filter"] == "box" and soft["channels"] == "rgb"
    assert await knob(client, "grade", "white") == 2
    assert await knob(client, "grade", "mix") == 0.25
    assert await knob(client, "plate", "last") == 1004
    assert await knob(client, "grp.inner", "size") == 7
    script = (await properties(client, "/"))["knobs"]
    assert script["last_frame"] == 1004 and script["format"].endswith("HD_1080")
    assert "loose" not in await paths(client)
    assert (await context(client))["read_node_versions"] == {"plate": patched}


@pytest.mark.parametrize(
    ("target", "param", "value", "detail"),
    [
        ("loose", "nope", 1, "PARAM_NOT_FOUND"),
        ("grp", "inner", 1, "PARAM_NOT_FOUND"),  # a node in the group, no knob of it
        ("loose", "size; delete loose", 1, "PARAM_NOT_FOUND"),
        ("loose", "size", "abc", "PARAM_TYPE_MISMATCH"),  # Nuke would keep the expression {abc}
        ("loose", "size", "frame*2", "PARAM_TYPE_MISMATCH"),
        ("loose", "size", True, "PARAM_TYPE_MISMATCH"),
        ("loose", "size", [1, 2, 3, 4, 5, 6], "PARAM_TYPE_MISMATCH"),
        ("loose", "disable", "maybe", "PARAM_TYPE_MISMATCH"),  # Nuke would make it false
        ("loose", "disable", 1, "PARAM_TYPE_MISMATCH"),
        ("loose", "filter", "nosuch", "PARAM_TYPE_MISMATCH"),
        ("loose", "channels", "nosuchlayer", "PARAM_TYPE_MISMATCH"),  # Nuke would make it none
        ("/", "format", "nosuchformat", "PARAM_TYPE_MISMATCH"),  # Nuke would keep the old one
        ("loose", "label", 3, "PARAM_TYPE_MISMATCH"),
        ("loose", "label", "[python {1+41}]", "PARAM_TYPE_MISMATCH"),
        ("plate", "file", "[python {'x'}].exr", "PARAM_TYPE_MISMATCH"),
        ("plate", "file", "$env(TEMP)/x.exr", "PARAM_TYPE_MISMATCH"),
        ("plate", "last", 1004.5, "PARAM_TYPE_MISMATCH"),
        ("plate", "file", "plates/relative.exr", "PATH_OUTSIDE_SANDBOX"),
        ("out", "beforeRender", "import os", "UNSUPPORTED_PARAM_TYPE"),
        ("/", "onScriptLoad", "import os", "UNSUPPORTED_PARAM_TYPE"),
        ("loose", "name", "grade", "NODE_EXISTS"),  # Nuke would leave two nodes named grade
        ("loose", "name", "9lives", "PARAM_TYPE_MISMATCH"),
        ("loose", "name", "a.b", "PARAM_TYPE_MISMATCH"),
        ("/", "name", "C:/elsewhere.nk", "PARAM_READ_ONLY"),
        ("nope", "size", 1, "NODE_NOT_FOUND"),
    ],
)
async def test_set_param_refuses_what_nuke_would_take_and_change(
    nuke: tuple[RpcClient, Shot], target: str, param: str, value: Any, detail: str
) -> None:
    client, _ = nuke
    # The refused op comes after one that changed the script: the batch is put back whole.
    data = await refused(client, set_param("grade", "white", 9), set_param(target, param, value))
    assert data["detail"] == detail and data["op_index"] == 1, data
    assert await knob(client, "grade", "white") == 1.5
    assert await paths(client) == ALL_PATHS
    assert (await context(client))["nk_dirty"] is False


async def test_a_file_outside_the_jail_is_not_set(nuke: tuple[RpcClient, Shot]) -> None:
    client, shot = nuke
    outside = (shot.root.parent.parent / "elsewhere" / "plate.####.exr").as_posix()
    data = await refused(client, set_param("plate", "file", outside))
    assert data["detail"] == "PATH_OUTSIDE_SANDBOX" and data["path"] == outside
    assert await knob(client, "plate", "file") == shot.plate


async def test_nodes_are_made_connected_and_deleted_by_name(nuke: tuple[RpcClient, Shot]) -> None:
    client, _ = nuke
    result = await mutate(
        client,
        create("soften", "Blur", size=4, channels="rgb"),
        connect("grade", "soften"),
        connect("soften", "out"),
        create("over", "Merge2"),
        connect("soften", "over", 1),
        connect("plate", "over", 0),
        delete("loose"),
        key="build",
    )
    assert result["applied_ops"] == 7
    assert result["diff_summary"].startswith("create Blur soften; connect grade -> soften[0]")
    soften = await properties(client, "soften")
    assert soften["inputs"] == ["grade"] and soften["knobs"]["size"] == 4
    assert (await properties(client, "out"))["inputs"] == ["soften"]
    assert (await properties(client, "over"))["inputs"] == ["plate", "soften"]
    assert "loose" not in await paths(client)
    # Nuke joins what a deleted node fed to what fed it.
    await mutate(client, delete("soften"), key="cut")
    assert (await properties(client, "out"))["inputs"] == ["grade"]

    # Well past the ten Node objects Indie hands out: none is asked for.
    made = [create(f"n{number}") for number in range(30)]
    assert (await mutate(client, *made, key="many"))["applied_ops"] == 30
    assert len(await paths(client, query="NoOp")) == 30


async def test_a_name_nuke_already_answers_for_is_taken(nuke: tuple[RpcClient, Shot]) -> None:
    client, _ = nuke
    for op in [
        create("grade"),
        # A knob of the script: a node of that name could not be found by it (measured).
        create("fps"),
        set_param("loose", "name", "format"),
        set_param("grp.inner", "name", "disable"),  # a knob of the group
    ]:
        assert (await refused(client, op))["detail"] == "NODE_EXISTS", op
    assert await paths(client) == ALL_PATHS
    # A name among a new node's params renames it, and the params after it are its own.
    made = {**create("b", "Blur"), "params": {"name": "b2", "size": 3}}
    await mutate(client, made, key="b2")
    assert await knob(client, "b2", "size") == 3
    assert "b" not in await paths(client)


async def test_a_text_nuke_would_read_a_variable_in_is_not_set(
    nuke: tuple[RpcClient, Shot],
) -> None:
    client, _ = nuke
    # A Text node's message is evaluated when it renders: $env(NAME) would draw the worker's
    # environment, its token with it, into a frame (measured).
    data = await refused(
        client, create("burn", "Text2"), set_param("burn", "message", "$env(VFX_SIDECAR_AUTH_TOKEN)")
    )
    assert data["detail"] == "PARAM_TYPE_MISMATCH" and data["op_index"] == 1
    assert "$name" in data["expected"]
    await mutate(client, create("burn", "Text2", message="100 $"), key="burn")
    assert await knob(client, "burn", "message") == "100 $"


@pytest.mark.parametrize(
    ("op", "detail"),
    [
        (create("grade", "Blur"), "NODE_EXISTS"),  # Nuke would name it grade1
        (create("x", "NoSuchClass"), "UNSUPPORTED_NODE_TYPE"),
        (create("x", "python"), "UNSUPPORTED_NODE_TYPE"),  # a TCL command, not a class
        (create("x", "delete"), "UNSUPPORTED_NODE_TYPE"),
        (create("x", "Blur {inputs 0 name y}; delete loose; NoOp"), "UNSUPPORTED_NODE_TYPE"),
        (create("x", "Group"), "UNSUPPORTED_NODE_TYPE"),
        (create("x", "Root"), "UNSUPPORTED_NODE_TYPE"),
        (create("a b"), "INVALID_PATH"),
        (create("x}; delete loose; NoOp {name y"), "INVALID_PATH"),
        (create("root"), "INVALID_PATH"),
        (create("x", parent="grp"), "UNSUPPORTED_TARGET"),
        (create("x", parent="nope"), "NODE_NOT_FOUND"),
        (create("x", "Blur", size="abc"), "PARAM_TYPE_MISMATCH"),
        (create("x", "Blur", nosuchknob=3), "PARAM_NOT_FOUND"),  # Nuke would only warn
        (connect("plate", "loose", from_output=1), "INVALID_CONNECTION"),
        (connect("plate", "loose", 7), "INVALID_CONNECTION"),
        (connect("loose", "loose"), "INVALID_CONNECTION"),
        (connect("out", "plate"), "INVALID_CONNECTION"),  # a Read has no input
        (connect("nope", "loose"), "NODE_NOT_FOUND"),
        (connect("plate", "/"), "UNSUPPORTED_TARGET"),
        (delete("nope"), "NODE_NOT_FOUND"),
        (delete("/"), "UNSUPPORTED_TARGET"),
        ({"op": "add_sublayer", "layer_uri": "/x.usda", "position": "strongest"}, "UNSUPPORTED_OP"),
        ({"op": "replace_sublayer", "layer_uri": "/a.usda", "with_layer_uri": "/b.usda"}, "UNSUPPORTED_OP"),
        ({"op": "queue_workflow", "workflow_uri": "/w.json"}, "UNSUPPORTED_OP"),
        ({"op": "free_vram"}, "UNSUPPORTED_OP"),
    ],
)
async def test_a_refused_op_leaves_the_script_as_it_was(
    nuke: tuple[RpcClient, Shot], op: dict[str, Any], detail: str
) -> None:
    client, _ = nuke
    data = await refused(client, create("before"), set_param("grade", "white", 9), op)
    assert data["detail"] == detail and data["op_index"] == 2, data
    assert await paths(client) == ALL_PATHS
    listed = await client.result("scene.checkpoint", {"action": "list"}, key="list")
    assert listed["checkpoints"] == []


async def test_a_dry_run_reports_and_changes_nothing(nuke: tuple[RpcClient, Shot]) -> None:
    client, shot = nuke
    ops = [create("x", "Blur", size=3), delete("loose"), render(), export(shot.publish("v001"))]
    result = await mutate(client, *ops, key="dry", dry_run=True)
    assert result["applied_ops"] == 0 and result["outputs"] == []
    assert result["checkpoint_ref"] is None
    assert result["diff_summary"].startswith("dry run: create Blur x; delete loose; render out")
    assert await paths(client) == ALL_PATHS
    assert not (shot.folder.parent / "comp").exists()
    assert (await context(client))["nk_dirty"] is False
    # What the real call refuses, the dry run refuses.
    data = await refused(client, export(shot.publish("v001"), "grade"), dry_run=True)
    assert data["detail"] == "UNSUPPORTED_TARGET"


async def test_a_mutation_needs_a_checkpoint_behind_it_and_a_script_not_read_only(
    nuke: tuple[RpcClient, Shot],
) -> None:
    client, shot = nuke
    data = await refused(client, create("x"), auto_checkpoint=False)
    assert data["detail"] == "CHECKPOINT_REQUIRED"
    await client.result("scene.checkpoint", {"action": "create"}, key="c1")
    result = await mutate(client, create("x"), key="m1", auto_checkpoint=False)
    assert result["applied_ops"] == 1
    params = {"workfile": shot.workfile.as_posix(), "read_only": True}
    await client.result("scene.open", params, key="ro")
    assert (await refused(client, create("y")))["detail"] == "READ_ONLY"
    error = await client.error(-32001, "scene.checkpoint", {"action": "rollback"}, key="rb")
    assert error["data"]["detail"] == "READ_ONLY"


# --- renders ---


async def test_cook_or_render_writes_a_preview_into_the_scratch_dir(
    nuke: tuple[RpcClient, Shot], shared: tuple[Process, Path]
) -> None:
    client, shot = nuke
    scratch = shared[0].scratch
    own = (shot.folder / "final.####.exr").as_posix()
    await mutate(client, set_param("out", "file", own), key="own")
    result = await mutate(client, render(frame_range=[1001, 1002], preview=True), key="p1")
    (output,) = result["outputs"]
    assert output["op"] == "cook_or_render" and output["op_index"] == 0
    assert output["frame_range"] == [1001, 1002] and output["preview"] is True
    assert "artifact_uri" not in output  # a preview is no export
    first = Path(output["preview_uri"])
    assert first.parent.parent == scratch / "slapcomp" and first.name == "out.%04d.exr"
    assert sorted(path.name for path in first.parent.iterdir()) == ["out.1001.exr", "out.1002.exr"]
    assert (await context(client))["slapcomp_uri"] == output["preview_uri"]
    # The Write's own file is as the script has it, and nothing was written there.
    assert await knob(client, "out", "file") == own
    assert tree(shot.folder) == [shot.workfile.name]

    # Without a range it is the script's own; the Write's older preview is removed.
    again = (await mutate(client, render(), key="p2"))["outputs"][0]
    assert again["frame_range"] == [1001, 1005]
    assert len(list(Path(again["preview_uri"]).parent.iterdir())) == 5
    assert not first.parent.exists()
    assert (await context(client))["slapcomp_uri"] == again["preview_uri"]

    for op, detail in [
        (render("grade"), "UNSUPPORTED_TARGET"),
        (render("/"), "UNSUPPORTED_TARGET"),
        (render("nope"), "NODE_NOT_FOUND"),
        (render(frame_range=[1005, 1001]), "RENDER_FAILED"),
    ]:
        assert (await refused(client, op))["detail"] == detail, op
    assert Path(again["preview_uri"]).parent.exists()


async def test_a_render_that_fails_says_what_nuke_said_and_leaves_no_preview(
    spawn: Callable[..., Any], scenes: tuple[Path, str], tmp_path: Path
) -> None:
    shot = Shot(tmp_path, scenes, "broken")
    process, client = await spawn()
    await client.result("scene.open", {"workfile": shot.workfile.as_posix()}, key="open")
    data = await refused(client, connect("gone", "out"), render(frame_range=[1, 1]))
    assert data["detail"] == "RENDER_FAILED" and data["op_index"] == 1
    assert "No such file or directory" in data["reason"], data
    assert not any((process.scratch / "slapcomp").glob("*"))
    assert (await properties(client, "out"))["inputs"] == ["grade"]
    assert "slapcomp_uri" not in await context(client)


async def test_export_renders_a_write_to_a_new_path(nuke: tuple[RpcClient, Shot]) -> None:
    client, shot = nuke
    before = shot.workfile.read_bytes()
    output = shot.publish("v001")
    result = await mutate(client, export(output, frame_range=[1001, 1003]), key="x1")
    assert result["outputs"] == [
        {"op_index": 0, "op": "export", "artifact_uri": output, "frame_range": [1001, 1003]}
    ]
    version = Path(output).parent
    # Every frame under its final name, and no temporary file beside them.
    assert tree(version) == [f"sh010_comp.{frame}.exr" for frame in (1001, 1002, 1003)]
    assert all((version / name).stat().st_size > 0 for name in tree(version))
    assert await knob(client, "out", "file") == ""  # the Write's own file is as it was
    assert (await context(client))["nk_dirty"] is False  # an export changes no script

    # A published version is never written again (6.6), by any name in it.
    for taken in (output, shot.publish("v001", "other.%04d.exr"), shot.publish("v001", "still.exr")):
        data = await refused(client, export(taken, frame_range=[1001, 1001]))
        assert data["detail"] == "PUBLISH_IMMUTABLE", taken
    assert len(tree(version)) == 3

    # One file: no token in the name, one frame. And a printf token with the script's range.
    still = (shot.folder / "still.exr").as_posix()
    printf = shot.publish("v002", "sh010_comp.%04d.exr")
    both = await mutate(
        client, export(still, frame_range=[1002, 1002]), export(printf), key="x2"
    )
    assert [made["frame_range"] for made in both["outputs"]] == [[1002, 1002], [1001, 1005]]
    assert Path(still).is_file() and len(tree(Path(printf).parent)) == 5
    # What was written is read back: the layers of the exported frames.
    await mutate(client, create("back", "Read", file=printf, first=1001, last=1005), key="back")
    passed = await client.result(
        "scene.validate",
        {"rules": ["read_files", "expected_aovs"], "expected": {"expected_aovs": ["rgba"]}},
        key="v",
    )
    assert passed["passed"] is True
    # The workfile is opened and never written.
    assert shot.workfile.read_bytes() == before


async def test_export_refuses_what_it_cannot_write_and_leaves_nothing(
    nuke: tuple[RpcClient, Shot],
) -> None:
    client, shot = nuke
    output = shot.publish("v001")
    outside = (shot.root.parent.parent / "elsewhere" / "x.####.exr").as_posix()
    for op, detail in [
        (export(output, "grade"), "UNSUPPORTED_TARGET"),
        (export(output, "/"), "UNSUPPORTED_TARGET"),
        (export(output, "nope"), "NODE_NOT_FOUND"),
        (export(outside), "PATH_OUTSIDE_SANDBOX"),
        (export(shot.publish("v001", "comp.mov")), "UNSUPPORTED_EXPORT_FORMAT"),  # file_type exr
        (export(shot.publish("v001", "comp")), "UNSUPPORTED_EXPORT_FORMAT"),
        (export(output, frame_range=[1003, 1001]), "EXPORT_FAILED"),
        # One file for three frames: Nuke's own refusal.
        (export(shot.publish("v001", "still.exr"), frame_range=[1001, 1003]), "EXPORT_FAILED"),
    ]:
        data = await refused(client, create("before"), op)
        assert data["detail"] == detail and data["op_index"] == 1, (op, data)
        assert await paths(client) == ALL_PATHS
    # A batch whose second export fails publishes nothing of its first.
    data = await refused(
        client,
        export(output, frame_range=[1001, 1002]),
        set_param("out", "channels", "depth"),
        connect("loose", "out"),  # a Blur with no input: nothing to write
        export(shot.publish("v002"), frame_range=[1001, 1001]),
    )
    assert data["detail"] in ("EXPORT_FAILED", "PARAM_TYPE_MISMATCH"), data
    assert not (shot.folder.parent / "comp").exists()
    assert tree(shot.folder) == [shot.workfile.name]
    # The version was not taken by the attempt.
    assert (await mutate(client, export(output, frame_range=[1001, 1001]), key="ok"))["applied_ops"]


async def test_a_preview_goes_by_the_writes_file_type_and_a_batch_keeps_its_newest(
    nuke: tuple[RpcClient, Shot],
) -> None:
    client, shot = nuke
    # The Write's file says .mov and its file_type says exr: Nuke writes exr (measured), and
    # one .mov name would be refused for two frames.
    await mutate(client, set_param("out", "file", (shot.folder / "final.mov").as_posix()), key="mov")
    result = await mutate(
        client,
        render(frame_range=[1001, 1002]),
        set_param("grade", "white", 3),
        render(frame_range=[1001, 1001]),
        key="twice",
    )
    first, second = (Path(output["preview_uri"]) for output in result["outputs"])
    assert first.name == second.name == "out.%04d.exr"
    # The Write keeps its newest preview, of the same batch too.
    assert not first.parent.exists() and tree(second.parent) == ["out.1001.exr"]
    assert (await context(client))["slapcomp_uri"] == second.as_posix()
    # A rollback undoes the script that preview shows: the context names none.
    await client.result("scene.checkpoint", {"action": "rollback"}, key="rb")
    assert "slapcomp_uri" not in await context(client)


async def test_a_frame_range_nuke_does_not_count_to_is_refused_at_once(
    nuke: tuple[RpcClient, Shot],
) -> None:
    client, shot = nuke
    still = (shot.folder / "still.exr").as_posix()
    frames = (shot.folder / "f.####.exr").as_posix()
    movie = (shot.folder / "m.mov").as_posix()
    as_movie = set_param("out", "file_type", "mov")
    past = "a frame number Nuke does not count to"
    # Nuke lists every frame of a range before it looks at the Write (measured: 8 GB and five
    # to ten seconds for 2**30 frames), so the worker's own sentence is what each answer has:
    # Nuke's would mean the range reached it.
    render_most = "more than 1000000 frames in one render"
    export_most = "more than 1000000 frames in one export"
    files_most = "more than 100000 frames in one export"  # a file a frame, moved into place
    started = time.monotonic()
    for ops, detail, reason in [
        ([render(frame_range=[1, 2**40])], "RENDER_FAILED", past),
        ([render(frame_range=[2**40, 2**40])], "RENDER_FAILED", past),
        ([render(frame_range=[1, 2**30])], "RENDER_FAILED", render_most),
        ([render(frame_range=[1, 1_000_001])], "RENDER_FAILED", render_most),
        # Both ends are frames Nuke counts to, 2**32 of them.
        ([render(frame_range=[-(2**31), 2**31 - 1])], "RENDER_FAILED", render_most),
        # One file: no list of a name a frame is made for it.
        ([export(still, frame_range=[1, 2**53 - 1])], "EXPORT_FAILED", past),
        ([export(still, frame_range=[1, 2**30])], "EXPORT_FAILED", export_most),
        ([as_movie, export(movie, frame_range=[1, 2**30])], "EXPORT_FAILED", export_most),
        ([export(frames, frame_range=[2**40, 2**40])], "EXPORT_FAILED", past),
        # The limit that applies is the one named: an agent shortens the range once.
        ([export(frames, frame_range=[1, 2**30])], "EXPORT_FAILED", files_most),
        ([export(frames, frame_range=[1, 100_001])], "EXPORT_FAILED", files_most),
    ]:
        for more in ({}, {"dry_run": True}):
            data = await refused(client, *ops, **more)
            assert (data["detail"], data["reason"]) == (detail, reason), (ops, more)
    assert time.monotonic() - started < 30
    # Under the limit the range is Nuke's to judge: a name with no frame in it takes one.
    data = await refused(client, export(still, frame_range=[1001, 1005]))
    assert data["detail"] == "EXPORT_FAILED"
    assert "cannot be executed for multiple frames" in data["reason"]
    assert tree(shot.folder) == [shot.workfile.name]


async def test_an_export_takes_the_extension_nuke_gives_a_file_type(
    nuke: tuple[RpcClient, Shot],
) -> None:
    client, shot = nuke
    output = (shot.folder / "t.####.tga").as_posix()
    # The knob's name for the type is targa, the file's is tga (measured).
    await mutate(
        client,
        set_param("out", "file_type", "targa"),
        export(output, frame_range=[1001, 1001]),
        key="tga",
    )
    assert (shot.folder / "t.1001.tga").stat().st_size > 0


async def test_a_range_written_as_an_expression_is_worked_out(
    spawn: Callable[..., Any], scenes: tuple[Path, str], tmp_path: Path
) -> None:
    shot = Shot(tmp_path, scenes, "ranged")
    _, client = await spawn()
    await client.result("scene.open", {"workfile": shot.workfile.as_posix()}, key="open")
    # The knobs' text is {1000+1} and {1000+5}: what they give is 1001 and 1005.
    expected = {"expected_aovs": LAYERS, "frame_range": [1001, 1005]}
    result = await client.result(
        "scene.validate",
        {"rules": ["read_files", "expected_aovs", "frame_range"], "expected": expected},
        key="v",
    )
    assert result == {"passed": True, "issues": []}
    made = (await mutate(client, render(), key="p"))["outputs"][0]
    assert made["frame_range"] == [1001, 1005]
    assert len(list(Path(made["preview_uri"]).parent.iterdir())) == 5


# --- scene.validate ---


async def test_validate_passes_a_script_whose_reads_are_there(nuke: tuple[RpcClient, Shot]) -> None:
    client, _ = nuke
    expected = {"expected_aovs": LAYERS, "frame_range": [1001, 1005]}
    result = await client.result(
        "scene.validate",
        {"rules": ["read_files", "expected_aovs", "frame_range"], "expected": expected},
        key="v",
    )
    assert result == {"passed": True, "issues": []}
    assert (await context(client))["expected_aovs"] == LAYERS


async def test_a_layer_no_read_carries_is_a_missing_aov(nuke: tuple[RpcClient, Shot]) -> None:
    client, _ = nuke
    params = {
        "rules": ["expected_aovs"],
        "expected": {"expected_aovs": ["rgba", "crypto_object", "depth", "N"]},
    }
    error = await client.error(-32002, "scene.validate", params, key="v")
    assert error["message"] == "VALIDATION_FAILED" and error["data"]["detail"] == "MISSING_AOV"
    issues = error["data"]["issues"]
    assert [(issue["rule"], issue["code"], issue["target"]) for issue in issues] == [
        ("expected_aovs", "MISSING_AOV", "/")
    ] * 2
    assert "crypto_object" in issues[0]["detail"] and "N" in issues[1]["detail"]
    assert "beauty, depth, rgba" in issues[0]["detail"]  # what the Reads do carry
    # A Read that is switched off carries nothing.
    await mutate(client, set_param("plate", "disable", True), key="off")
    params["expected"] = {"expected_aovs": ["rgba"]}
    error = await client.error(-32002, "scene.validate", params, key="v2")
    assert error["data"]["detail"] == "MISSING_AOV"


async def test_reads_of_files_that_are_not_there_and_a_wrong_range_are_issues(
    spawn: Callable[..., Any], scenes: tuple[Path, str], tmp_path: Path
) -> None:
    shot = Shot(tmp_path, scenes, "broken")
    _, client = await spawn()
    await client.result("scene.open", {"workfile": shot.workfile.as_posix()}, key="open")
    await mutate(client, set_param("plate", "last", 1007), create("empty", "Read"), key="m")
    params = {"rules": ["frame_range", "read_files"], "expected": {"frame_range": [1001, 1100]}}
    error = await client.error(-32002, "scene.validate", params, key="v")
    assert error["data"]["detail"] == "FRAME_RANGE_MISMATCH"
    found = [(issue["code"], issue["target"]) for issue in error["data"]["issues"]]
    assert found == [
        ("FRAME_RANGE_MISMATCH", "/"),
        ("MISSING_FILE", "empty"),
        ("MISSING_FILE", "gone"),
        ("MISSING_FILE", "plate"),
    ]
    details = {issue["target"]: issue["detail"] for issue in error["data"]["issues"]}
    assert details["/"] == "the script's range is 1001 to 1005, expected 1001 to 1100"
    assert details["gone"].startswith("3 of 3 file(s) not there, the first ")
    assert details["gone"].endswith("/plates/gone.0001.exr")
    assert details["plate"].startswith("2 of 7 file(s) not there") and "plate.1006.exr" in details["plate"]
    assert details["empty"] == "the Read names no file"


async def test_a_rule_that_cannot_run_is_refused(nuke: tuple[RpcClient, Shot]) -> None:
    client, _ = nuke
    for params, detail in [
        ({"rules": ["read_files", "nope"]}, "UNKNOWN_RULE"),
        ({"rules": ["expected_aovs"]}, "EXPECTED_MISSING"),
        ({"rules": ["expected_aovs"], "expected": {"expected_aovs": "rgba"}}, "EXPECTED_MISSING"),
        ({"rules": ["frame_range"], "expected": {"frame_range": [1001]}}, "EXPECTED_MISSING"),
    ]:
        error = await client.error(-32001, "scene.validate", params, key=secrets.token_hex(4))
        assert error["data"]["detail"] == detail, params


# --- scene.checkpoint ---


async def test_a_rollback_puts_the_script_and_its_keys_back(nuke: tuple[RpcClient, Shot]) -> None:
    client, _ = nuke
    first = await mutate(client, create("a"), key="a")
    made = await client.result("scene.checkpoint", {"action": "create"}, key="c1")
    await mutate(client, create("b"), set_param("grade", "white", 3), key="b")
    await mutate(client, delete("loose"), key="c")
    listed = await client.result("scene.checkpoint", {"action": "list"}, key="list")
    refs = [checkpoint["checkpoint_ref"] for checkpoint in listed["checkpoints"]]
    assert len(refs) == 4 and refs[0] == first["checkpoint_ref"] and refs[1] == made["checkpoint_ref"]

    back = await client.result(
        "scene.checkpoint", {"action": "rollback", "checkpoint_ref": made["checkpoint_ref"]}, key="rb"
    )
    assert back["restored"] is True and back["checkpoint_ref"] == made["checkpoint_ref"]
    assert await paths(client) == sorted([*ALL_PATHS, "a"])
    assert await knob(client, "grade", "white") == 1.5
    assert (await context(client))["nk_dirty"] is True
    # "a" is in the script that was restored: its key answers as done. "b" is not: it runs.
    replay = await client.error(-32006, "scene.mutate", {"ops": [create("a")]}, key="a")
    assert replay["data"]["cached_result"]["applied_ops"] == 1
    assert (await mutate(client, create("b"), key="b"))["applied_ops"] == 1

    # To the newest, and then to the script as the workfile has it.
    await client.result("scene.checkpoint", {"action": "rollback"}, key="rb2")
    assert "b" not in await paths(client)
    await client.result(
        "scene.checkpoint", {"action": "rollback", "checkpoint_ref": refs[0]}, key="rb3"
    )
    assert await paths(client) == ALL_PATHS
    assert (await context(client))["nk_dirty"] is False
    error = await client.error(
        -32004, "scene.checkpoint", {"action": "rollback", "checkpoint_ref": "chk_nuke_sh010_99"}, key="x"
    )
    assert error["data"]["detail"] == "CHECKPOINT_NOT_FOUND"


async def test_a_checkpoint_that_cannot_be_opened_leaves_the_script_as_it_is(
    nuke: tuple[RpcClient, Shot], shared: tuple[Process, Path]
) -> None:
    client, _ = nuke
    made = await client.result("scene.checkpoint", {"action": "create"}, key="c1")
    await mutate(client, create("later"), key="later")
    copies = sorted(shared[0].scratch.glob("snap_*"), key=lambda path: path.stat().st_mtime)
    copies[-2].write_bytes(b"no script any more")  # the copy the explicit checkpoint made
    error = await client.error(
        -32004, "scene.checkpoint", {"action": "rollback", "checkpoint_ref": made["checkpoint_ref"]}, key="rb"
    )
    assert error["data"]["detail"] == "CHECKPOINT_CORRUPT" and error["data"]["reason"]
    # Nuke emptied its script to read the copy: the script of a moment ago is opened again.
    assert await paths(client) == sorted([*ALL_PATHS, "later"])
    assert (await mutate(client, create("after"), key="after"))["applied_ops"] == 1


# --- the process ---


async def test_a_workfile_given_at_startup_is_open_and_a_respawn_has_the_checkpoints_back(
    spawn: Callable[..., Any], scenes: tuple[Path, str], tmp_path: Path
) -> None:
    shot = Shot(tmp_path, scenes)
    before = shot.workfile.read_bytes()
    first, client = await spawn("--workfile", str(shot.workfile))
    assert await paths(client) == ALL_PATHS
    await mutate(client, create("a"), key="a")
    await mutate(client, create("b"), key="b")
    await client.close()
    first.stop()

    # A new process on the same scratch dir: the workfile as saved, and the checkpoints.
    _, again = await spawn("--workfile", str(shot.workfile))
    assert await paths(again) == ALL_PATHS
    listed = await again.result("scene.checkpoint", {"action": "list"}, key="list")
    assert len(listed["checkpoints"]) == 2
    await again.result("scene.checkpoint", {"action": "rollback"}, key="rb")
    assert await paths(again) == sorted([*ALL_PATHS, "a"])  # the script before "b"
    replay = await again.error(-32006, "scene.mutate", {"ops": [create("a")]}, key="a")
    assert replay["data"]["cached_result"]["applied_ops"] == 1
    assert shot.workfile.read_bytes() == before


async def test_a_workfile_that_cannot_be_opened_at_startup_ends_the_process(
    ready: list[str], tmp_path: Path
) -> None:
    command = [
        *ready, "-t", str(WORKER / "worker.py"), "--tcp-port", "0", "--dcc", "nuke",
        "--shot", "sh010", "--scratch-dir", str(tmp_path / "scratch"),
        "--allowed-root", str(tmp_path),
    ]  # fmt: skip
    for flags, code in [(["--workfile", str(tmp_path / "gone.nkind")], 1), (["--nope"], 2)]:
        done = await asyncio.to_thread(
            subprocess.run, [*command, *flags], env=token_env("t"), capture_output=True,
            timeout=120, check=False, stdin=subprocess.DEVNULL,
        )  # fmt: skip
        assert done.returncode == code, done.stderr[-1500:]
    wrong = [flag if flag != "nuke" else "blender" for flag in command]
    done = await asyncio.to_thread(
        subprocess.run, wrong, env=token_env("t"), capture_output=True, timeout=120, check=False,
        stdin=subprocess.DEVNULL,
    )  # fmt: skip
    assert done.returncode == 2 and b"--dcc must be nuke" in done.stderr


async def test_ping_is_answered_while_nuke_renders(
    spawn: Callable[..., Any], scenes: tuple[Path, str], tmp_path: Path
) -> None:
    shot = Shot(tmp_path, scenes, "heavy")
    _, client = await spawn()
    await client.result("scene.open", {"workfile": shot.workfile.as_posix()}, key="open")
    working = client.send(
        "scene.mutate", {"ops": [render("slow", frame_range=[1, 12])]}, key="x", timeout_ms=300_000
    )
    reading = client.send("scene.checkpoint", {"action": "list"}, key="list", timeout_ms=300_000)
    ping = await client.result("worker.ping", key="ping")
    assert ping["status"] == "busy" and not working.done()
    # Nuke does one thing at a time: a read is answered when the render is done.
    assert not reading.done()
    assert (await asyncio.wait_for(working, 300))["result"]["applied_ops"] == 1
    assert len((await asyncio.wait_for(reading, 60))["result"]["checkpoints"]) == 1


async def test_a_render_that_outlives_its_timeout_is_answered_and_the_process_ends(
    spawn: Callable[..., Any], scenes: tuple[Path, str], tmp_path: Path
) -> None:
    shot = Shot(tmp_path, scenes, "heavy")
    workfile = shot.workfile.as_posix()
    first, client = await spawn()
    await client.result("scene.open", {"workfile": workfile}, key="open")
    await mutate(client, create("kept"), key="kept")
    # Hours of render, which nothing stops (ADR-044: nuke.cancel() does not), in a call given
    # half a second.
    output = shot.publish("v001")
    lost = [create("lost"), export(output, "slow", frame_range=[1, 90_000])]
    answer = await client.call("scene.mutate", {"ops": lost}, key="lost", timeout_ms=500)
    assert answer["error"]["code"] == -32003
    assert await asyncio.wait_for(asyncio.to_thread(first.popen.wait), 60) == EXIT_ABANDONED
    # Nothing was published: the frames it got to are temporary files, and no version folder
    # was made, so the retry can have v001.
    assert not Path(output).parent.exists()

    _, again = await spawn()
    opened = await again.result("scene.open", {"workfile": workfile}, key="open")
    assert opened["active_checkpoint_ref"]
    await again.result("scene.checkpoint", {"action": "rollback"}, key="rb")
    assert "lost" not in await paths(again)
    retry = [create("lost"), export(output, "slow", frame_range=[1, 1])]
    assert (await mutate(again, *retry, key="lost"))["applied_ops"] == 2
    assert tree(Path(output).parent) == ["sh010_comp.0001.exr"]


# --- a comp keyed by the client's roto (recipes/nuke/shot_comp.py --roto) ---

HERO, PLATE, BACKGROUND = (0.8, 0.05, 0.05), (0.05, 0.6, 0.05), (0.05, 0.1, 0.7)
ROTO = {16: 0.0, 48: 0.5, 80: 1.0}
"""The roto by column (a 32 pixel column, by its middle): the plate's set, its edge, the
background."""
RENDER = {42: (HERO, 1.0), 30: (HERO, 0.5), 18: ((0.0, 0.0, 0.0), 0.5), 6: ((0.0, 0.0, 0.0), 0.0)}
"""The render's colour and alpha by row (a 12 pixel row, by its middle, counted from the bottom
as Nuke does): the hero, its edge, its shadow, nothing."""


def write_exr(path: Path, channels: dict[str, np.ndarray]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    header = {"compression": OpenEXR.ZIP_COMPRESSION, "type": OpenEXR.scanlineimage}
    OpenEXR.File(header, channels).write(str(path))


def comp_inputs(folder: Path, roto_channel: str) -> dict[str, str]:
    """The four files of a roto comp, 96 x 48, frames 1001 and 1002, by the Read they go in.
    ``roto_channel`` is the roto's one channel, or ``png`` for an 8-bit PNG.
    (Nuke 17.1v3 crashes writing an H.264 movie 56, 64 or 72 pixels high: measured.)"""

    def flat(value: float) -> np.ndarray:
        return np.full((48, 96), value, np.float16)

    roto = np.repeat(np.array([list(ROTO.values())], np.float16), 48, axis=0).repeat(32, axis=1)
    alpha = np.array([a for _, a in RENDER.values()], np.float16).repeat(12)[:, None].repeat(96, 1)
    render = {"ViewLayer.Combined.A": alpha}
    for index, c in enumerate("RGB"):  # premultiplied, as Blender writes a transparent film
        rows = np.array([colour[index] * a for colour, a in RENDER.values()], np.float16)
        render[f"ViewLayer.Combined.{c}"] = rows.repeat(12)[:, None].repeat(96, 1)
    for frame in (1001, 1002):
        plate = {c: flat(v) for c, v in zip("RGB", PLATE, strict=True)}
        write_exr(folder / f"plate.{frame}.exr", plate)
        if roto_channel == "png":
            Image.fromarray(np.rint(roto * 255.0).astype(np.uint8)).save(folder / f"roto.{frame}.png")
        else:
            write_exr(folder / f"roto.{frame}.exr", {roto_channel: roto})
        write_exr(folder / f"render.{frame}.exr", render)
    background = {c: flat(v) for c, v in zip("RGB", BACKGROUND, strict=True)}
    write_exr(folder / "background.exr", background)
    files = {name: f"{name}.%04d.exr" for name in ("plate", "roto", "render")}
    if roto_channel == "png":
        files["roto"] = "roto.%04d.png"
    return {n: (folder / f).as_posix() for n, f in {**files, "background": "background.exr"}.items()}


async def run_in_nuke(ready: list[str], script: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return await asyncio.to_thread(
        subprocess.run, [*ready, "-t", str(script), *args],
        capture_output=True, text=True, timeout=120, check=False, stdin=subprocess.DEVNULL,
    )  # fmt: skip


@pytest.mark.parametrize(
    ("in_file", "in_nuke"),
    # Nuke reads the one channel of a grey EXR from Blender as a motion vector's, and an 8-bit
    # file as sRGB unless it is told that the values are data.
    [("V", "forward.v"), ("matte.bg", "matte.bg"), ("png", "rgba.red")],
)
async def test_a_roto_comp_keys_the_background_in_and_puts_the_render_over_by_its_alpha(
    in_file: str, in_nuke: str, ready: list[str], shared: tuple[Process, Path]
) -> None:
    process, root = shared
    folder = root / secrets.token_hex(4)
    built = await run_in_nuke(
        ready, REPO / "recipes" / "nuke" / "shot_comp.py", "--out", str(folder / "sh010_comp"),
        "--frames", "1001-1002", "--size", "96x48", "--roto", in_nuke,
    )  # fmt: skip
    marker = [line for line in built.stdout.splitlines() if line.startswith("SHOT_COMP_WRITTEN ")]
    assert marker, built.stdout[-2000:] + built.stderr[-2000:]
    files = comp_inputs(folder / "in", in_file)

    client = await RpcClient.connect(process.endpoint, process.token)
    opened = {"workfile": marker[-1].split(" ", 1)[1], "reset_checkpoints": True}
    await client.result("scene.open", opened, key="open")
    rules = {
        "rules": ["read_files", "expected_aovs", "frame_range"],
        "expected": {
            "expected_aovs": ["ViewLayer_Combined", f"roto.{in_nuke}"],
            "frame_range": [1001, 1002],
        },
    }
    # A roto the agent leaves out stops the comp, and so does one with its matte elsewhere:
    # Nuke renders both without an error, the plate with no background in it.
    others = [set_param(n, "file", f) for n, f in files.items() if n != "roto"]
    await mutate(client, *others, key="three")
    error = await client.error(-32002, "scene.validate", rules, key="v1")
    found = {(issue["code"], issue["target"]) for issue in error["data"]["issues"]}
    assert found == {("MISSING_FILE", "roto"), ("MISSING_AOV", "/")}
    # Named with its Read, the channel has to be the roto's own: the plate and the background
    # have an rgba.red too.
    elsewhere = folder / "in" / "elsewhere.%04d.exr"
    for frame in (1001, 1002):
        matte = np.ones((48, 96), np.float16)
        write_exr(Path(str(elsewhere) % frame), {"other.matte": matte})
    await mutate(client, set_param("roto", "file", elsewhere.as_posix()), key="elsewhere")
    error = await client.error(-32002, "scene.validate", rules, key="v2")
    assert [issue["code"] for issue in error["data"]["issues"]] == ["MISSING_AOV"]
    assert f"roto.{in_nuke}" in error["data"]["issues"][0]["detail"]
    await mutate(client, set_param("roto", "file", files["roto"]), key="roto")
    assert await client.result("scene.validate", rules, key="v3") == {"passed": True, "issues": []}

    preview = {**render(preview=True), "frame_range": [1001, 1002]}
    movie = (await mutate(client, preview, key="preview"))["outputs"][0]["preview_uri"]
    await client.close()
    points = [f"{x}x{y}" for x in ROTO for y in RENDER]
    read = await run_in_nuke(ready, REPO / "tests" / "e2e" / "nuke_movie.py", *points, movie)
    line = [line for line in read.stdout.splitlines() if line.startswith("NUKE_MOVIE ")]
    assert line, read.stdout[-2000:] + read.stderr[-2000:]
    shown = json.loads(line[-1].removeprefix("NUKE_MOVIE "))
    assert (shown["width"], shown["height"], shown["first"], shown["last"]) == (96, 48, 1, 2)
    assert list(shown["pixels"]) == ["1", "2"]
    wanted = [
        [c * a + (p * (1 - key) + b * key) * (1 - a) for c, p, b in zip(colour, PLATE, BACKGROUND, strict=True)]
        for key in ROTO.values()
        for colour, a in RENDER.values()
    ]
    for frame, pixels in shown["pixels"].items():
        for point, pixel, want in zip(points, pixels, wanted, strict=True):
            # What 8-bit H.264 may move a value by, as in tests/e2e/nuke_comp.bus.test.ts.
            assert pixel == pytest.approx(want, abs=0.03), f"frame {frame} at {point}"


async def test_a_roto_comp_is_refused_a_channel_that_is_none_and_a_cryptomatte_beside_it(
    ready: list[str], tmp_path: Path
) -> None:
    script = REPO / "recipes" / "nuke" / "shot_comp.py"
    shot = ["--out", str(tmp_path / "comp" / "sh010_comp"), "--frames", "1001-1002", "--size", "96x48"]
    layer, both = await asyncio.gather(
        run_in_nuke(ready, script, *shot, "--roto", "forward"),
        run_in_nuke(ready, script, *shot, "--roto", "forward.v", "--matte", "ViewLayer_CryptoObject00"),
    )
    assert layer.returncode == 2 and "--roto is a channel as Nuke names it" in layer.stderr
    assert both.returncode == 2 and "not allowed with argument" in both.stderr
    assert tree(tmp_path) == []
