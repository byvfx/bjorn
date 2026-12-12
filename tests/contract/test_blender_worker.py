"""The Blender sidecar (spec 6.9, ADR-031), over the wire, inside a real Blender.

Skipped where no Blender is found: ``VFX_BLENDER`` names one, else ``blender`` on the PATH.
``VFX_BLENDER_SMOKE`` names a newer one for the smoke test (5.2 beside the 4.2 LTS the worker
is built against). Most tests share one worker process and open a workfile of their own; the
ones about the process itself start their own.
"""

from __future__ import annotations

import asyncio
import importlib.util
import os
import re
import secrets
import shutil
import subprocess
import threading
import time
from collections import deque
from collections.abc import AsyncIterator, Callable, Iterator
from pathlib import Path
from typing import Any

import pytest
from conftest import CONTEXT_READ_BUDGET_S, RpcClient
from pxr import Usd
from test_mock_worker_cli import listening_endpoint, token_env
from vfx_contracts.app_state import MAX_CHECKPOINTS, BlenderContext
from vfx_sidecar_common import EXIT_ABANDONED

REPO = Path(__file__).resolve().parents[2]
WORKER = REPO / "packages" / "sidecars" / "blender-worker"
BLENDER = os.environ.get("VFX_BLENDER") or shutil.which("blender")
SMOKE = os.environ.get("VFX_BLENDER_SMOKE")

pytestmark = pytest.mark.skipif(BLENDER is None, reason="no Blender (set VFX_BLENDER)")

ALL_PATHS = {
    "/",
    "scenes/Scene",
    "collections/layout",
    "collections/props",
    "objects/barrel",
    "objects/child",
    "objects/crate",
    "objects/locator",
    "objects/loose",
    "objects/shotcam",
    "cameras/shotcam",
}


def _installer() -> Any:
    spec = importlib.util.spec_from_file_location("install_deps", WORKER / "install_deps.py")
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def ready(blender: str) -> str:
    """``blender``, with the worker's dependencies installed for its Python."""
    installer = _installer()
    _, version = installer.blender_python(blender)
    if not (installer.deps_dir(version) / "pydantic").is_dir():
        installer.install(blender)
    return blender


@pytest.fixture(scope="session")
def scenes(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """The folder with ``sh010.blend``, ``heavy.blend``, ``crowded.blend``, ``library.blend``,
    ``sh010_layout.blend`` and ``packed.blend``, written once by Blender."""
    assert BLENDER is not None
    folder = tmp_path_factory.mktemp("blender-scenes")
    script = Path(__file__).with_name("blender_scene.py")
    command = [ready(BLENDER), "--background", "--factory-startup", "--python", str(script)]
    done = subprocess.run(
        [*command, "--", str(folder)], capture_output=True, text=True, timeout=300, check=False
    )
    assert "BLENDER_SCENE_WRITTEN" in done.stdout, done.stdout[-2000:] + done.stderr[-2000:]
    return folder


class Shot:
    """One test's show folder with a copy of the test scene in it."""

    def __init__(self, root: Path, scenes: Path, scene: str = "sh010.blend") -> None:
        self.root = root
        self.folder = root / "TEST_SHOW" / "sq010" / "sh010" / "blender"
        shutil.copytree(scenes / "tex", self.folder / "tex")
        self.workfile = self.folder / "sh010.blend"
        shutil.copyfile(scenes / scene, self.workfile)

    def publish(self, version: str, name: str = "sh010_layout.usda") -> str:
        return (self.folder.parent / "layout" / "publish" / version / name).as_posix()


def command(blender: str, scratch: Path, root: Path, *flags: str) -> list[str]:
    worker = [blender, "--background", "--factory-startup", "--python", str(WORKER / "worker.py")]
    sidecar = ["--tcp-port", "0", "--dcc", "blender", "--shot", "sh010"]
    return [
        *worker, "--", *sidecar, "--scratch-dir", str(scratch), "--allowed-root", str(root), *flags
    ]


class Process:
    def __init__(self, blender: str, scratch: Path, root: Path, *flags: str) -> None:
        self.token = secrets.token_urlsafe(24)
        self.scratch = scratch
        self.popen = subprocess.Popen(
            command(blender, scratch, root, *flags),
            env=token_env(self.token),
            stderr=subprocess.PIPE,
            stdout=subprocess.DEVNULL,
        )
        self.endpoint = listening_endpoint(self.popen)
        # Blender and the worker go on writing to stderr: a pipe nobody reads fills up, and
        # the worker would stop at its next line.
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
def shared(scenes: Path, tmp_path_factory: pytest.TempPathFactory) -> Iterator[tuple[Process, Path]]:
    """One worker for the tests that only need a scene: starting Blender takes seconds."""
    assert BLENDER is not None
    root = tmp_path_factory.mktemp("blender-shows")
    process = Process(ready(BLENDER), tmp_path_factory.mktemp("blender-scratch"), root)
    yield process, root
    process.stop()


@pytest.fixture
async def blender(
    shared: tuple[Process, Path], scenes: Path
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
async def spawn(scenes: Path, tmp_path: Path) -> AsyncIterator[Callable[..., Any]]:
    """Start a worker of the test's own: ``await spawn()`` gives ``(process, client)``."""
    processes: list[Process] = []
    clients: list[RpcClient] = []

    async def start(*flags: str, blender: str | None = BLENDER) -> tuple[Process, RpcClient]:
        assert blender is not None
        scratch = tmp_path / "scratch"
        process = await asyncio.to_thread(Process, ready(blender), scratch, tmp_path, *flags)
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
    return await client.result("scene.mutate", {"ops": list(ops), **more}, key=key, **meta)


async def refused(client: RpcClient, *ops: dict[str, Any], **more: Any) -> dict[str, Any]:
    key = secrets.token_hex(4)
    error = await client.error(-32001, "scene.mutate", {"ops": list(ops), **more}, key=key)
    return error["data"]


async def items(client: RpcClient, target: str = "/", **params: Any) -> list[dict[str, Any]]:
    result = await client.result("scene.inspect", {"target": target, **params}, key="inspect")
    return result["items"]


async def paths(client: RpcClient, target: str = "/", **params: Any) -> list[str]:
    return [item["path"] for item in await items(client, target, **params)]


async def properties(client: RpcClient, target: str) -> dict[str, Any]:
    return (await items(client, target, depth=0, fields=["properties"]))[0]["properties"]


def set_param(target: str, param: str, value: Any) -> dict[str, Any]:
    return {"op": "set_param", "target": target, "param": param, "value": value}


def create(
    name: str, node_type: str = "EMPTY", parent: str = "collections/layout", **params: Any
) -> dict[str, Any]:
    op = {"op": "create_node", "parent": parent, "node_type": node_type, "name": name}
    return {**op, "params": params} if params else op


def export(output_uri: str, target: str = "collections/layout", **more: Any) -> dict[str, Any]:
    return {"op": "export", "target": target, "output_uri": output_uri, **more}


def prims(path: str) -> set[str]:
    stage = Usd.Stage.Open(path)
    return {str(prim.GetPath()) for prim in stage.Traverse()}


def asset_paths(path: str) -> list[str]:
    """Every file a layer names in an attribute, as written in it."""
    stage = Usd.Stage.Open(path)
    return [
        attribute.Get().path
        for prim in stage.Traverse()
        for attribute in prim.GetAttributes()
        if str(attribute.GetTypeName()) == "asset" and attribute.Get() is not None
    ]


# --- scene.open ---


async def test_open_answers_the_workfile_and_refuses_what_it_cannot_open(
    blender: tuple[RpcClient, Shot],
) -> None:
    client, shot = blender
    workfile = shot.workfile.as_posix()
    opened = await client.result("scene.open", {"workfile": workfile}, key="again")
    assert opened == {
        "workfile": workfile, "loaded": True, "dcc": "blender", "active_checkpoint_ref": None
    }
    await mutate(client, create("marker"), key="mark")

    garbage = shot.folder / "garbage.blend"
    garbage.write_text("not a blend file", encoding="utf-8")
    text = shot.folder / "notes.txt"
    text.write_text("notes", encoding="utf-8")
    for path, detail in [
        (shot.folder / "gone.blend", "WORKFILE_NOT_FOUND"),
        (garbage, "WORKFILE_UNREADABLE"),
        (text, "WORKFILE_UNREADABLE"),
        (shot.root.parent.parent / "elsewhere.blend", "PATH_OUTSIDE_SANDBOX"),
    ]:
        error = await client.error(-32001, "scene.open", {"workfile": path.as_posix()}, key="bad")
        assert error["data"]["detail"] == detail, path
    # A refused open leaves the scene that was open, with what was done to it.
    listed = await client.result("scene.inspect", {"target": "objects/marker"}, key="still")
    assert listed["workfile"] == workfile and listed["dirty"] is True

    # Opening the workfile again reads the file again.
    await client.result("scene.open", {"workfile": workfile}, key="reopen")
    error = await client.error(-32001, "scene.inspect", {"target": "objects/marker"}, key="gone")
    assert error["data"]["detail"] == "NODE_NOT_FOUND"


SAVED_BY_NEWER = re.compile(
    r"saved by Blender ([0-9]+\.[0-9]+), which is newer than this worker's Blender [0-9]+\.[0-9]+"
)


async def test_a_file_a_newer_blender_saved_is_refused_by_that_name(
    blender: tuple[RpcClient, Shot],
) -> None:
    """Live run five: a scene saved by Blender 5.1, a worker on 4.2, and "not a blend file"
    for a reason. The first bytes of a .blend name the Blender that wrote it."""
    client, shot = blender

    async def reason(name: str, content: bytes) -> str:
        path = shot.folder / name
        path.write_bytes(content)
        error = await client.error(-32001, "scene.open", {"workfile": path.as_posix()}, key=name)
        assert error["data"]["detail"] == "WORKFILE_UNREADABLE", name
        return error["data"]["reason"]

    rest = b"and then nothing a Blender could read"
    # The header since 5.0, and the one until 4.x, each from a Blender no worker is yet.
    said = SAVED_BY_NEWER.fullmatch(await reason("since5.blend", b"BLENDER17-01v9901" + rest))
    assert said is not None and said[1] == "99.1"
    said = SAVED_BY_NEWER.fullmatch(await reason("until4.blend", b"BLENDER-v999REND" + rest))
    assert said is not None and said[1] == "9.99"
    # A file no newer than the worker, or none at all, keeps what Blender said of it.
    for name, content in [
        ("older.blend", b"BLENDER-v279REND" + rest),
        ("garbage.blend", b"not a blend file"),
        ("cut.blend", b"BLENDER17"),
        ("squeezed.blend", b"\x28\xb5\x2f\xfd" + rest),
        ("empty.blend", b""),
    ]:
        assert SAVED_BY_NEWER.fullmatch(await reason(name, content)) is None, name
    # What Blender says of a file comes after the file's whole path, given twice: in a deep
    # folder the cut at 300 characters left the path and nothing of what was wrong.
    deep = "a_folder_as_deep_as_a_show_has_them/sequence_0100/shot_0100_0010"
    (shot.folder / deep).mkdir(parents=True)
    said = await reason(f"{deep}/deep.blend", b"BLENDER-v279REND" + rest)
    assert "deep.blend" in said and "a_folder_as_deep" not in said and "shot_0100_0010" not in said
    assert not said.endswith("deep.blend'"), said  # what is wrong with it is there, after the name
    # The scene that was open is still the one open.
    assert (await client.result("scene.inspect", {"target": "/"}, key="still"))["workfile"] == (
        shot.workfile.as_posix()
    )


@pytest.mark.skipif(SMOKE is None, reason="no newer Blender (set VFX_BLENDER_SMOKE)")
async def test_a_scene_the_newer_blender_saved_is_refused_by_its_version_or_opened(
    blender: tuple[RpcClient, Shot], tmp_path: Path
) -> None:
    """The real thing where there are two Blenders: files the newer one saved, plain and
    compressed, opened by the worker's. Refused, they are refused by the version."""
    assert SMOKE is not None
    client, shot = blender
    script = tmp_path / "save.py"
    script.write_text(
        "import sys, bpy\n"
        "out = sys.argv[sys.argv.index('--') + 1]\n"
        "for name, compress in (('plain', False), ('compressed', True)):\n"
        "    bpy.ops.wm.save_as_mainfile(filepath=f'{out}/{name}.blend', compress=compress)\n"
        "print('SAVED_BY', '%d.%d' % bpy.app.version[:2])\n",
        encoding="utf-8",
    )
    done = subprocess.run(
        [SMOKE, "--background", "--factory-startup", "--python", str(script), "--", shot.folder.as_posix()],
        capture_output=True, text=True, timeout=300, check=False,
    )
    found = re.search(r"SAVED_BY ([0-9]+\.[0-9]+)", done.stdout)
    assert found is not None, done.stdout[-2000:] + done.stderr[-2000:]
    for name in ("plain", "compressed"):
        params = {"workfile": (shot.folder / f"{name}.blend").as_posix()}
        answer = await client.call("scene.open", params, key=name)
        if "error" in answer:
            said = SAVED_BY_NEWER.fullmatch(answer["error"]["data"]["reason"])
            assert said is not None and said[1] == found[1], answer["error"]
        else:  # a Blender that reads the newer one's files: nothing to explain
            assert answer["result"]["loaded"] is True


# --- scene.inspect ---


async def test_inspect_lists_the_file_and_is_bounded_by_depth_query_limit_and_fields(
    blender: tuple[RpcClient, Shot],
) -> None:
    client, _ = blender
    everything = await items(client)
    assert {item["path"] for item in everything} == ALL_PATHS
    assert len(everything) == len(ALL_PATHS)  # an object in a collection is listed once
    types = {item["path"]: item["type"] for item in everything}
    assert types["/"] == "FILE" and types["scenes/Scene"] == "SCENE"
    assert types["collections/layout"] == "COLLECTION" and types["cameras/shotcam"] == "CAMERA_DATA"
    assert types["objects/crate"] == "MESH" and types["objects/shotcam"] == "CAMERA"

    assert await paths(client, "collections/layout", depth=0) == ["collections/layout"]
    assert set(await paths(client, "collections/layout", depth=1)) == {
        "collections/layout",
        "collections/props",
        "objects/crate",
        "objects/locator",
        "objects/shotcam",
        "objects/child",
    }
    assert "objects/barrel" in await paths(client, "collections/layout")
    assert await paths(client, "objects/locator") == ["objects/locator", "objects/child"]
    assert set(await paths(client, query="mesh")) == {"objects/crate", "objects/barrel"}

    cut = await client.result("scene.inspect", {"target": "/", "limit": 2}, key="cut")
    assert len(cut["items"]) == 2 and cut["truncated"] is True
    assert cut["total_matched"] == len(ALL_PATHS)

    camera = (await items(client, "cameras/shotcam", fields=["properties"]))[0]
    assert set(camera) == {"path", "properties"} and camera["properties"]["lens"] == 50.0
    crate = await properties(client, "objects/crate")
    assert crate["scale"] == [2.0, 1.0, 1.0] and crate["collections"] == ["collections/layout"]
    assert (await properties(client, "objects/child"))["parent"] == "objects/locator"
    assert (await properties(client, "objects/shotcam"))["data"] == "cameras/shotcam"
    assert (await properties(client, "scenes/Scene"))["camera"] is None

    for target, detail in [
        ("objects/nope", "NODE_NOT_FOUND"),
        ("images/wood", "INVALID_PATH"),
        ("objects", "INVALID_PATH"),
        ("objects/", "INVALID_PATH"),
    ]:
        error = await client.error(-32001, "scene.inspect", {"target": target}, key="bad")
        assert error["data"]["detail"] == detail, target


async def test_dcc_context_is_section_4s_blender_context(blender: tuple[RpcClient, Shot]) -> None:
    client, _ = blender
    result = await client.result(
        "scene.inspect", {"target": "/", "fields": ["dcc_context"]}, key="ctx"
    )
    assert result["total_matched"] == 1 and result["dirty"] is False
    context = result["items"][0]["dcc_context"]
    BlenderContext.model_validate(context)
    assert context == {
        "kind": "blender",
        "blend_dirty": False,
        "active_scene": "Scene",
        "view_layer": "ViewLayer",
        "export_collections": ["layout", "props"],
        "camera_obj": "",
    }
    await mutate(client, set_param("scenes/Scene", "camera", "objects/shotcam"), key="cam")
    context = (await items(client, fields=["dcc_context"]))[0]["dcc_context"]
    assert context["blend_dirty"] is True and context["camera_obj"] == "shotcam"


async def test_the_context_read_of_a_crowded_scene_is_far_inside_its_timeout(
    shared: tuple[Process, Path], scenes: Path
) -> None:
    """ADR-034: the read follows every mutation, so it names the scene and lists the first
    hundred collections, and evaluates nothing. Measured at about 1 ms on this scene."""
    process, root = shared
    shot = Shot(root / secrets.token_hex(4), scenes, "crowded.blend")
    client = await RpcClient.connect(process.endpoint, process.token)
    try:
        await client.result(
            "scene.open", {"workfile": shot.workfile.as_posix(), "reset_checkpoints": True}, key="open"
        )
        started = time.perf_counter()
        result = await client.result(
            "scene.inspect", {"target": "/", "fields": ["dcc_context"]}, key="ctx"
        )
        took = time.perf_counter() - started
    finally:
        await client.close()
    assert not client.contract_violations, client.contract_violations
    listed = result["items"][0]["dcc_context"]["export_collections"]
    assert listed == [f"set_{number:04d}" for number in range(100)]  # of the 2,000
    assert took < CONTEXT_READ_BUDGET_S, took


# --- scene.mutate ---


async def test_set_param_sets_a_property_by_its_path_from_the_datablock(
    blender: tuple[RpcClient, Shot],
) -> None:
    client, shot = blender
    result = await mutate(
        client,
        set_param("objects/crate", "location", [1, 2.5, 3]),
        set_param("objects/shotcam", "data.lens", 35),
        set_param("cameras/shotcam", "clip_end", 500.0),
        set_param("scenes/Scene", "frame_start", 1001.0),  # an integral float is an integer
        set_param("scenes/Scene", "camera", "objects/shotcam"),
        set_param("objects/crate", "hide_render", True),
        set_param("objects/crate", "rotation_mode", "ZXY"),
        set_param("scenes/Scene", "render.filepath", (shot.folder / "render").as_posix() + "/"),
        set_param("objects/locator", "name", "anchor"),
        set_param("objects/crate", "name", "crate"),  # its own name is not taken
        key="set",
    )
    assert result["applied_ops"] == 10 and result["checkpoint_ref"]
    assert await paths(client, "objects/anchor") == ["objects/anchor", "objects/child"]
    crate = await properties(client, "objects/crate")
    assert crate["location"] == [1.0, 2.5, 3.0] and crate["hide_render"] is True
    camera = await properties(client, "cameras/shotcam")
    assert camera["lens"] == 35.0 and camera["clip_end"] == 500.0
    scene = await properties(client, "scenes/Scene")
    assert scene["frame_start"] == 1001 and scene["camera"] == "objects/shotcam"


@pytest.mark.parametrize(
    ("target", "param", "value", "detail"),
    [
        ("objects/crate", "location", [1, 2], "PARAM_TYPE_MISMATCH"),
        ("objects/crate", "location", [1, 2, "3"], "PARAM_TYPE_MISMATCH"),
        ("objects/crate", "location", 1, "PARAM_TYPE_MISMATCH"),
        ("cameras/shotcam", "lens", True, "PARAM_TYPE_MISMATCH"),  # Blender would store 1.0
        ("cameras/shotcam", "lens", 0.5, "PARAM_TYPE_MISMATCH"),  # Blender would store 1.0
        ("cameras/shotcam", "lens", None, "PARAM_TYPE_MISMATCH"),
        ("scenes/Scene", "frame_start", 1.5, "PARAM_TYPE_MISMATCH"),
        ("objects/crate", "hide_render", 1, "PARAM_TYPE_MISMATCH"),
        ("objects/crate", "rotation_mode", "SIDEWAYS", "PARAM_TYPE_MISMATCH"),
        ("objects/crate", "name", 5, "PARAM_TYPE_MISMATCH"),
        ("scenes/Scene", "camera", "collections/layout", "PARAM_TYPE_MISMATCH"),
        ("scenes/Scene", "camera", "objects/nope", "NODE_NOT_FOUND"),
        ("objects/crate", "nope", 1, "PARAM_NOT_FOUND"),
        ("objects/locator", "data.lens", 35, "PARAM_NOT_FOUND"),  # an empty has no data
        ("objects/crate", "location.x", 1, "PARAM_NOT_FOUND"),
        ("objects/crate", "type", "EMPTY", "PARAM_READ_ONLY"),
        ("objects/crate", "matrix_world", [1, 0, 0, 0], "UNSUPPORTED_PARAM_TYPE"),
        ("objects/crate", "modifiers", "x", "PARAM_READ_ONLY"),
        ("objects/nope", "location", [0, 0, 0], "NODE_NOT_FOUND"),
        ("scenes/Scene", "frame_start", 2**40, "PARAM_TYPE_MISMATCH"),
        # Blender would number a name that is taken and cut a long one short.
        ("objects/crate", "name", "barrel", "NODE_EXISTS"),
        ("objects/crate", "name", "n" * 64, "PARAM_TYPE_MISMATCH"),
        ("objects/crate", "name", "", "PARAM_TYPE_MISMATCH"),
        # A file a property names is an absolute path inside the jail (6.6).
        ("scenes/Scene", "render.filepath", "//render/", "PATH_OUTSIDE_SANDBOX"),
        ("scenes/Scene", "render.filepath", "C:/elsewhere/render/", "PATH_OUTSIDE_SANDBOX"),
    ],
)
async def test_set_param_refuses_a_value_that_does_not_fit(
    blender: tuple[RpcClient, Shot], target: str, param: str, value: Any, detail: str
) -> None:
    client, _ = blender
    data = await refused(client, set_param(target, param, value))
    assert data["detail"] == detail and data["op_index"] == 0


async def test_create_node_adds_an_empty_or_a_camera_and_delete_node_removes(
    blender: tuple[RpcClient, Shot],
) -> None:
    client, _ = blender
    await mutate(
        client,
        create("marker", location=[1, 2, 3]),
        create("witness", "CAMERA", "scenes/Scene", **{"data.lens": 24}),
        key="create",
    )
    marker = await properties(client, "objects/marker")
    assert marker["location"] == [1.0, 2.0, 3.0] and marker["collections"] == ["collections/layout"]
    witness = await properties(client, "objects/witness")
    assert witness["data"] == "cameras/witness" and witness["collections"] == []  # the scene's own
    assert (await properties(client, "cameras/witness"))["lens"] == 24.0

    for op, detail in [
        (create("marker"), "NODE_EXISTS"),
        (create("ball", "MESH"), "UNSUPPORTED_NODE_TYPE"),
        (create("x", parent="objects/crate"), "UNSUPPORTED_TARGET"),
        (create("x", parent="collections/nope"), "NODE_NOT_FOUND"),
        (create("a/b"), "INVALID_PATH"),
        (create("n" * 64), "INVALID_PATH"),  # Blender would cut the name short
        (create("x", location=[1]), "PARAM_TYPE_MISMATCH"),
        ({"op": "delete_node", "target": "scenes/Scene"}, "UNSUPPORTED_TARGET"),
        ({"op": "delete_node", "target": "objects/nope"}, "NODE_NOT_FOUND"),
    ]:
        assert (await refused(client, op))["detail"] == detail, op

    await mutate(
        client,
        {"op": "delete_node", "target": "objects/marker"},
        {"op": "delete_node", "target": "collections/props"},
        {"op": "delete_node", "target": "objects/witness"},
        key="delete",
    )
    listed = set(await paths(client))
    assert "objects/marker" not in listed and "collections/props" not in listed
    # A deleted camera's data goes with it, so its name is free again.
    assert "objects/witness" not in listed and "cameras/witness" not in listed
    await mutate(client, create("witness", "CAMERA"), key="again")
    # The collection went, and what it held moved to the collection above it.
    assert (await properties(client, "objects/barrel"))["collections"] == ["collections/layout"]
    # So a reload (here a rollback to a checkpoint made after it) still has the object.
    made = await client.result("scene.checkpoint", {"action": "create"}, key="made")
    await client.result(
        "scene.checkpoint", {"action": "rollback", "checkpoint_ref": made["checkpoint_ref"]}, key="rb"
    )
    assert (await properties(client, "objects/barrel"))["collections"] == ["collections/layout"]


@pytest.mark.parametrize(
    "op",
    [
        {"op": "connect", "from": "objects/crate", "from_output": 0, "to": "objects/barrel", "to_input": 0},
        {"op": "add_sublayer", "layer_uri": "/shows/x.usda", "position": "weakest"},
        {"op": "replace_sublayer", "layer_uri": "/shows/x.usda", "with_layer_uri": "/shows/y.usda"},
        {"op": "cook_or_render", "target": "scenes/Scene"},
        {"op": "queue_workflow", "workflow_uri": "/shows/w.json"},
        {"op": "free_vram"},
    ],
    ids=lambda op: op["op"],
)
async def test_an_op_blender_has_no_meaning_for_is_refused_and_the_batch_with_it(
    blender: tuple[RpcClient, Shot], op: dict[str, Any]
) -> None:
    client, _ = blender
    data = await refused(client, create("marker"), op)
    assert data["detail"] == "UNSUPPORTED_OP" and data["op"] == op["op"] and data["op_index"] == 1
    assert "objects/marker" not in await paths(client)


async def test_a_failed_batch_and_a_dry_run_leave_the_scene_and_the_disk_as_they_were(
    blender: tuple[RpcClient, Shot],
) -> None:
    client, shot = blender
    before = await properties(client, "objects/crate")
    ops = [
        set_param("objects/crate", "location", [9, 9, 9]),
        create("marker"),
        {"op": "delete_node", "target": "objects/barrel"},
        export(shot.publish("v001")),
    ]
    data = await refused(client, *ops, set_param("cameras/shotcam", "lens", 0.5))
    assert data["detail"] == "PARAM_TYPE_MISMATCH" and data["op_index"] == 4

    dry = await mutate(client, *ops, key="dry", dry_run=True)
    assert dry["applied_ops"] == 0 and dry["outputs"] == [] and dry["checkpoint_ref"] is None
    assert dry["diff_summary"].startswith("dry run: set objects/crate location; create EMPTY")

    assert await properties(client, "objects/crate") == before
    assert set(await paths(client)) == ALL_PATHS
    assert not (shot.folder.parent / "layout").exists()  # no file, no folder made for one
    listed = await client.result("scene.checkpoint", {"action": "list"}, key="list")
    assert listed["checkpoints"] == [] and listed["checkpoint_ref"] is None
    assert (await client.result("scene.inspect", {"target": "/"}, key="i"))["dirty"] is False
    # The dry run did not take the path: the real export may.
    await mutate(client, export(shot.publish("v001")), key="real", timeout_ms=60_000)


async def test_a_read_only_scene_and_a_mutation_without_a_checkpoint_are_refused(
    blender: tuple[RpcClient, Shot],
) -> None:
    client, shot = blender
    data = await refused(client, create("marker"), auto_checkpoint=False)
    assert data["detail"] == "CHECKPOINT_REQUIRED"
    made = await client.result("scene.checkpoint", {"action": "create"}, key="first")
    result = await mutate(client, create("marker"), key="bare", auto_checkpoint=False)
    assert result["checkpoint_ref"] == made["checkpoint_ref"]  # none was added
    listed = await client.result("scene.checkpoint", {"action": "list"}, key="list")
    assert len(listed["checkpoints"]) == 1

    workfile = shot.workfile.as_posix()
    await client.result("scene.open", {"workfile": workfile, "read_only": True}, key="ro")
    assert (await refused(client, create("marker")))["detail"] == "READ_ONLY"
    error = await client.error(-32001, "scene.checkpoint", {"action": "rollback"}, key="rb")
    assert error["data"]["detail"] == "READ_ONLY"
    await mutate(client, create("marker"), key="dry", dry_run=True)  # a dry run changes nothing


# --- export ---


async def test_export_writes_a_collection_or_the_scene_as_usd_and_never_the_workfile(
    blender: tuple[RpcClient, Shot],
) -> None:
    client, shot = blender
    original = shot.workfile.read_bytes()
    layout, whole = shot.publish("v001"), shot.publish("v002", "sh010_scene.usdc")
    await mutate(client, create("marker"), key="edit")
    result = await mutate(
        client, export(layout), export(whole, "/"), key="export", timeout_ms=60_000
    )
    assert result["outputs"] == [
        {"op_index": 0, "op": "export", "artifact_uri": layout},
        {"op_index": 1, "op": "export", "artifact_uri": whole},
    ]
    in_layout = prims(layout)
    assert {"/root/crate", "/root/marker", "/root/barrel", "/root/shotcam"} <= in_layout
    assert "/root/loose" not in in_layout  # it is in the scene's own collection
    assert "/root/loose" in prims(whole)
    folder = Path(layout).parent
    assert [path.name for path in folder.iterdir()] == ["sh010_layout.usda"]  # no temporary file
    assert shot.workfile.read_bytes() == original
    # The two layers are all the export wrote. Blender would write the world's colour as a
    # dome light's texture in `textures/` beside the temporary file, in a folder above the
    # version, and the layer would name it by a path relative to where it no longer is (the
    # second live run: the USD agent's validation found `.\textures\color_121725.hdr`).
    publish = folder.parent
    assert sorted(path.relative_to(publish).as_posix() for path in publish.rglob("*") if path.is_file()) == [
        "v001/sh010_layout.usda",
        "v002/sh010_scene.usdc",
    ]
    assert not [path for path in shot.root.rglob("textures") if path.is_dir()]
    for layer in (layout, whole):
        # Nothing a layer names is relative to it (this scene's textures are on no surface,
        # so it names none; the layout scene's are, in the test of the whole chain).
        assert all(Path(name).is_absolute() for name in asset_paths(layer))
        assert not [prim for prim in prims(layer) if "env_light" in prim]


async def test_an_export_with_a_frame_range_is_animated_and_leaves_the_scenes_range(
    blender: tuple[RpcClient, Shot],
) -> None:
    client, shot = blender
    output = shot.publish("v001")
    result = await mutate(
        client, export(output, frame_range=[1001, 1005]), key="anim", timeout_ms=60_000
    )
    assert result["outputs"][0]["frame_range"] == [1001, 1005]
    stage = Usd.Stage.Open(output)
    assert (stage.GetStartTimeCode(), stage.GetEndTimeCode()) == (1001.0, 1005.0)
    scene = await properties(client, "scenes/Scene")
    assert (scene["frame_start"], scene["frame_end"]) == (1, 250)
    assert scene["frame_current"] == 1  # Blender puts the frame back after the export too


async def test_export_refuses_a_wrong_target_format_or_place_and_publishes_once(
    blender: tuple[RpcClient, Shot],
) -> None:
    client, shot = blender
    work = (shot.folder / "work.usda").as_posix()
    for op, detail in [
        (export(work, "objects/crate"), "UNSUPPORTED_TARGET"),
        (export(work, "collections/nope"), "NODE_NOT_FOUND"),
        (export((shot.folder / "layout.abc").as_posix()), "UNSUPPORTED_EXPORT_FORMAT"),
        (export((shot.root.parent.parent / "out.usda").as_posix()), "PATH_OUTSIDE_SANDBOX"),
        (export("layout.usda"), "PATH_OUTSIDE_SANDBOX"),
        # Blender would clamp these and export another range than the answer names.
        (export(work, frame_range=[10, 5]), "EXPORT_FAILED"),
        (export(work, frame_range=[-5, 5]), "EXPORT_FAILED"),
        (export(work, frame_range=[1, 2**40]), "EXPORT_FAILED"),
    ]:
        assert (await refused(client, op))["detail"] == detail, op
        # A dry run refuses what the real call refuses.
        assert (await refused(client, op, dry_run=True))["detail"] == detail, op
    scene = await properties(client, "scenes/Scene")
    assert (scene["frame_start"], scene["frame_end"]) == (1, 250)
    assert not Path(work).exists() and list(shot.folder.glob(".*")) == []

    await mutate(client, export(shot.publish("v001")), key="v001", timeout_ms=60_000)
    for again in (shot.publish("v001"), shot.publish("v001", "other.usda")):
        assert (await refused(client, export(again)))["detail"] == "PUBLISH_IMMUTABLE"
    # What this worker published stays published for it, whatever the disk shows since.
    shutil.rmtree(Path(shot.publish("v001")).parent)
    assert (await refused(client, export(shot.publish("v001"))))["detail"] == "PUBLISH_IMMUTABLE"
    # Outside the publish prefixes a file is replaced.
    await mutate(client, export(work), key="work1", timeout_ms=60_000)
    await mutate(client, export(work), key="work2", timeout_ms=60_000)


async def test_an_export_that_wrote_none_of_its_objects_is_refused(
    blender: tuple[RpcClient, Shot], scenes: Path
) -> None:
    """Blender exports what a render of the active scene shows, and answers FINISHED over an
    empty file: a published one would be the version for good."""
    client, shot = blender
    work = (shot.folder / "work.usda").as_posix()
    hidden = await refused(
        client,
        set_param("objects/barrel", "hide_render", True),
        export(work, "collections/props"),
    )
    assert hidden["detail"] == "EXPORT_FAILED" and hidden["op_index"] == 1
    assert (await properties(client, "objects/barrel"))["hide_render"] is False
    assert not Path(work).exists() and list(shot.folder.glob(".*")) == []
    # The same temporary name, written again: each file is read for itself, not remembered.
    shown = set_param("objects/barrel", "hide_render", False)
    await mutate(client, shown, export(work, "collections/props"), key="shown", timeout_ms=60_000)
    assert "/root/barrel" in prims(work)
    again = await refused(
        client,
        set_param("objects/barrel", "hide_render", True),
        export(work, "collections/props"),
    )
    assert again["detail"] == "EXPORT_FAILED" and "/root/barrel" in prims(work)

    library = Shot(shot.root.parent / secrets.token_hex(4), scenes, "library.blend")
    await client.result(
        "scene.open", {"workfile": library.workfile.as_posix(), "reset_checkpoints": True}, key="lib"
    )
    out = (library.folder / "out.usda").as_posix()
    # A collection of another scene than the active one.
    far = await refused(client, export(out, "collections/elsewhere"))
    assert far["detail"] == "EXPORT_FAILED"
    await mutate(client, export(out, "collections/set"), key="set", timeout_ms=60_000)
    assert "/root/floor" in prims(out)


async def test_an_export_that_would_name_a_file_that_is_not_there_is_refused(
    blender: tuple[RpcClient, Shot], scenes: Path
) -> None:
    """A published layer is never written again, so one that names a missing texture would be
    broken for good. Blender writes the path whether the file is there or not, and writes one
    for an image packed into the ``.blend``, which has no file."""
    client, first = blender
    shot = Shot(first.root.parent / secrets.token_hex(4), scenes, "sh010_layout.blend")
    await client.result(
        "scene.open", {"workfile": shot.workfile.as_posix(), "reset_checkpoints": True}, key="lay"
    )
    banner = shot.folder / "tex" / "banner.png"
    there = shot.publish("v001")
    await mutate(client, export(there, "collections/dressing"), key="there", timeout_ms=60_000)
    assert [Path(name) for name in asset_paths(there)] == [banner]

    banner.unlink()
    gone = shot.publish("v002")
    answer = await refused(client, export(gone, "collections/dressing"))
    assert answer["detail"] == "EXPORT_FAILED" and "banner.png" in answer["reason"], answer
    assert not Path(gone).parent.exists()  # no file and no folder: v002 is not taken
    # The other collection's texture is there, and the version is still free for it.
    await mutate(client, export(gone), key="layout", timeout_ms=60_000)
    assert "/root/crate" in prims(gone)

    packed = Shot(first.root.parent / secrets.token_hex(4), scenes, "packed.blend")
    await client.result(
        "scene.open", {"workfile": packed.workfile.as_posix(), "reset_checkpoints": True}, key="pack"
    )
    # The scene's own check passes: a packed image is not a missing one.
    checked = await client.result("scene.validate", {"rules": ["missing_textures"]}, key="check")
    assert checked["passed"] is True
    out = packed.publish("v001")
    answer = await refused(client, export(out, "collections/set"))
    assert answer["detail"] == "EXPORT_FAILED" and "label.png" in answer["reason"], answer
    assert not Path(out).parent.exists()

    # A tiled image is named once, with the token for its tiles: there while a tile is.
    await mutate(client, export(out, "collections/tiled"), key="tiled", timeout_ms=60_000)
    assert [Path(name).name for name in asset_paths(out)] == ["wall.<UDIM>.png"]
    for tile in (packed.folder / "tex").glob("wall.*.png"):
        tile.unlink()
    (packed.folder / "tex" / "wall.1001.png").mkdir()  # a folder named like a tile is not one
    (packed.folder / "tex" / "wall.0000.png").write_bytes(b"")  # nor is a number below 1001
    answer = await refused(client, export(packed.publish("v002"), "collections/tiled"))
    assert answer["detail"] == "EXPORT_FAILED" and "wall.<UDIM>.png" in answer["reason"], answer


async def test_a_collection_in_no_scenes_tree_is_not_deleted(
    blender: tuple[RpcClient, Shot], scenes: Path
) -> None:
    """Only an instance uses it: its objects would have no collection to move to, and would
    be listed until the next reload and gone after it."""
    client, shot = blender
    library = Shot(shot.root.parent / secrets.token_hex(4), scenes, "library.blend")
    await client.result(
        "scene.open", {"workfile": library.workfile.as_posix(), "reset_checkpoints": True}, key="lib"
    )
    data = await refused(client, {"op": "delete_node", "target": "collections/lib"})
    assert data["detail"] == "UNSUPPORTED_TARGET"
    assert {"collections/lib", "objects/part"} <= set(await paths(client))
    await mutate(client, {"op": "delete_node", "target": "collections/set"}, key="set")
    assert "objects/floor" in await paths(client)


# --- scene.validate ---


async def test_each_rule_fails_on_its_own_ground_and_passes_once_it_is_put_right(
    blender: tuple[RpcClient, Shot],
) -> None:
    client, _ = blender
    expected = {"frame_range": [1001, 1100]}

    async def issues(*rules: str) -> list[tuple[str, str, str]]:
        params = {"rules": list(rules), "expected": expected}
        error = await client.error(-32002, "scene.validate", params, key="v")
        assert error["data"]["detail"] == error["data"]["issues"][0]["code"]
        found = error["data"]["issues"]
        assert all(issue["severity"] == "error" for issue in found)
        return [(issue["rule"], issue["code"], issue["target"]) for issue in found]

    assert await issues("unapplied_transforms") == [
        ("unapplied_transforms", "UNAPPLIED_TRANSFORM", "objects/crate")
    ]
    assert await issues("camera") == [("camera", "NO_CAMERA", "scenes/Scene")]
    assert await issues("frame_range") == [("frame_range", "FRAME_RANGE_MISMATCH", "scenes/Scene")]
    assert await issues("missing_textures") == [
        ("missing_textures", "MISSING_TEXTURE", "images/gone")  # wood.png is there
    ]
    assert len(await issues("camera", "frame_range", "camera", "unapplied_transforms")) == 3

    await mutate(
        client,
        set_param("objects/crate", "scale", [1, 1, 1]),
        set_param("scenes/Scene", "camera", "objects/shotcam"),
        set_param("scenes/Scene", "frame_end", 1100),
        set_param("scenes/Scene", "frame_start", 1001),
        key="fix",
    )
    params = {"rules": ["unapplied_transforms", "camera", "frame_range"], "expected": expected}
    assert await client.result("scene.validate", params, key="ok") == {"passed": True, "issues": []}


async def test_a_rule_the_worker_does_not_have_or_cannot_run_is_refused_not_passed(
    blender: tuple[RpcClient, Shot],
) -> None:
    client, _ = blender
    params: dict[str, Any] = {"rules": ["camera", "camra"]}
    error = await client.error(-32001, "scene.validate", params, key="typo")
    assert error["data"] == {"detail": "UNKNOWN_RULE", "rule": "camra"}
    for expected in ({}, {"frame_range": [1, "250"]}, {"frame_range": [1]}, {"frame_range": 250}):
        params = {"rules": ["frame_range"], "expected": expected}
        error = await client.error(-32001, "scene.validate", params, key="noexp")
        assert error["data"]["detail"] == "EXPECTED_MISSING"
        assert error["data"]["rule"] == "frame_range"
    error = await client.error(-32001, "scene.validate", {"rules": ["frame_range"]}, key="none")
    assert error["data"]["detail"] == "EXPECTED_MISSING"


async def test_missing_textures_looks_at_the_active_scene_only(
    blender: tuple[RpcClient, Shot], scenes: Path
) -> None:
    """Another scene's material reads a file that is not there: not this scene's issue, and
    not in what an export of it writes."""
    client, shot = blender
    library = Shot(shot.root.parent / secrets.token_hex(4), scenes, "library.blend")
    await client.result(
        "scene.open", {"workfile": library.workfile.as_posix(), "reset_checkpoints": True}, key="lib"
    )
    result = await client.result("scene.validate", {"rules": ["missing_textures"]}, key="rule")
    assert result == {"passed": True, "issues": []}


# --- scene.checkpoint ---


async def test_checkpoints_are_copies_a_rollback_opens_with_the_keys_they_hold(
    blender: tuple[RpcClient, Shot],
) -> None:
    client, shot = blender
    workfile = shot.workfile.as_posix()
    first = await mutate(client, create("one"), key="one")
    made = await client.result("scene.checkpoint", {"action": "create"}, key="made")
    assert made["restored"] is False and made["workfile"] == workfile
    await mutate(client, create("two"), set_param("objects/crate", "location", [5, 5, 5]), key="two")

    listed = await client.result("scene.checkpoint", {"action": "list"}, key="list")
    refs = [entry["checkpoint_ref"] for entry in listed["checkpoints"]]
    # The shared worker never gives a ref twice, so the numbers go on from the tests before.
    assert refs[:2] == [first["checkpoint_ref"], made["checkpoint_ref"]]
    assert len(refs) == 3 and refs == sorted(set(refs)) and listed["checkpoint_ref"] == refs[2]
    assert all(ref.startswith("chk_blender_sh010_") for ref in refs)

    # A replay of what the scene holds is a hit; the server answers it without Blender.
    hit = await client.error(-32006, "scene.mutate", {"ops": [create("two")]}, key="two")
    assert hit["data"]["cached_result"]["applied_ops"] == 2

    back = await client.result(
        "scene.checkpoint", {"action": "rollback", "checkpoint_ref": refs[1]}, key="rb"
    )
    assert back == {"checkpoint_ref": refs[1], "restored": True, "workfile": workfile}
    listed_paths = set(await paths(client))
    assert "objects/one" in listed_paths and "objects/two" not in listed_paths
    assert (await properties(client, "objects/crate"))["location"] == [0.0, 0.0, 0.0]
    inspected = await client.result("scene.inspect", {"target": "/"}, key="i")
    assert inspected["workfile"] == workfile and inspected["dirty"] is True
    # The undone mutation's key is forgotten and applies again; the kept one's is a hit.
    await mutate(client, create("two"), key="two")
    await client.error(-32006, "scene.mutate", {"ops": [create("one")]}, key="one")

    # The first automatic checkpoint is the file as it was opened.
    await client.result(
        "scene.checkpoint", {"action": "rollback", "checkpoint_ref": refs[0]}, key="r0"
    )
    assert set(await paths(client)) == ALL_PATHS
    assert (await client.result("scene.inspect", {"target": "/"}, key="i"))["dirty"] is False
    # A texture the workfile names by a relative path is still found from the copy.
    error = await client.error(-32002, "scene.validate", {"rules": ["missing_textures"]}, key="tex")
    assert [issue["target"] for issue in error["data"]["issues"]] == ["images/gone"]

    error = await client.error(
        -32004, "scene.checkpoint", {"action": "rollback", "checkpoint_ref": refs[2]}, key="rb3"
    )
    assert error["data"]["detail"] == "CHECKPOINT_NOT_FOUND"


async def test_a_checkpoint_blender_cannot_open_fails_the_rollback_and_leaves_the_scene(
    shared: tuple[Process, Path], blender: tuple[RpcClient, Shot]
) -> None:
    client, _ = blender
    await mutate(client, create("one"), key="one")
    made = await client.result("scene.checkpoint", {"action": "create"}, key="made")
    await mutate(client, create("two"), key="two")
    newest = max(shared[0].scratch.glob("snap_*.blend"), key=lambda path: path.stat().st_mtime_ns)
    newest.write_text("not a blend file", encoding="utf-8")  # the copy saved before "two"
    error = await client.error(-32004, "scene.checkpoint", {"action": "rollback"}, key="rb")
    assert error["data"]["detail"] == "CHECKPOINT_CORRUPT"
    listed = set(await paths(client))
    assert {"objects/one", "objects/two"} <= listed  # the scene is as it was
    # An older checkpoint still restores.
    await client.result(
        "scene.checkpoint", {"action": "rollback", "checkpoint_ref": made["checkpoint_ref"]}, key="rb2"
    )
    listed = set(await paths(client))
    assert "objects/one" in listed and "objects/two" not in listed


async def test_only_the_copies_the_checkpoints_name_stay_in_the_scratch_dir(
    shared: tuple[Process, Path], blender: tuple[RpcClient, Shot]
) -> None:
    client, _ = blender
    for number in range(MAX_CHECKPOINTS + 2):
        await mutate(client, create(f"marker{number}"), key=f"m{number}")
    await refused(client, create("marker0"))
    await mutate(client, create("tried"), key="dry", dry_run=True)
    await client.result("scene.checkpoint", {"action": "create"}, key="made")
    listed = await client.result("scene.checkpoint", {"action": "list"}, key="list")
    assert len(listed["checkpoints"]) == MAX_CHECKPOINTS
    assert len(list(shared[0].scratch.glob("snap_*.blend"))) == MAX_CHECKPOINTS


# --- the process ---


async def test_before_any_open_the_worker_answers_ping_and_no_scene(
    spawn: Callable[..., Any],
) -> None:
    _, client = await spawn()
    ping = await client.result("worker.ping", key="ping")
    assert ping["status"] == "warm" and ping["pid"] > 0
    for method, params in [
        ("scene.inspect", {"target": "/"}),
        ("scene.validate", {"rules": ["camera"]}),
        ("scene.checkpoint", {"action": "list"}),
        ("scene.mutate", {"ops": [create("x")]}),
    ]:
        error = await client.error(-32001, method, params, key="early")
        assert error["data"]["detail"] == "NO_SCENE_OPEN", method


async def test_a_respawned_worker_has_its_checkpoints_and_their_keys_back(
    spawn: Callable[..., Any], scenes: Path, tmp_path: Path
) -> None:
    shot = Shot(tmp_path, scenes)
    workfile = shot.workfile.as_posix()
    original = shot.workfile.read_bytes()
    first, client = await spawn()
    await client.result("scene.open", {"workfile": workfile}, key="open")
    await mutate(client, create("one"), key="one")
    await mutate(client, create("two"), key="two")
    await client.close()
    first.popen.kill()
    first.popen.wait(timeout=30)

    # The supervisor's handshake: open the workfile, list, roll back to the newest.
    _, client = await spawn()
    opened = await client.result("scene.open", {"workfile": workfile}, key="open")
    assert opened["active_checkpoint_ref"] == "chk_blender_sh010_000002"
    back = await client.result("scene.checkpoint", {"action": "rollback"}, key="rb")
    assert back["restored"] is True
    listed = set(await paths(client))
    assert "objects/one" in listed and "objects/two" not in listed  # the scene before "two"
    await client.error(-32006, "scene.mutate", {"ops": [create("one")]}, key="one")
    result = await mutate(client, create("two"), key="two")
    assert result["checkpoint_ref"] == "chk_blender_sh010_000003"  # a ref is never used twice
    assert shot.workfile.read_bytes() == original


async def test_a_worker_whose_checkpoint_copy_is_gone_starts_without_checkpoints(
    spawn: Callable[..., Any], scenes: Path, tmp_path: Path
) -> None:
    shot = Shot(tmp_path, scenes)
    first, client = await spawn()
    await client.result("scene.open", {"workfile": shot.workfile.as_posix()}, key="open")
    await mutate(client, create("one"), key="one")
    await client.close()
    first.popen.kill()
    first.popen.wait(timeout=30)
    for copy in first.scratch.glob("snap_*.blend"):
        copy.unlink()

    _, client = await spawn()
    opened = await client.result("scene.open", {"workfile": shot.workfile.as_posix()}, key="open")
    assert opened["active_checkpoint_ref"] is None
    error = await client.error(-32004, "scene.checkpoint", {"action": "rollback"}, key="rb")
    assert error["data"]["detail"] == "CHECKPOINT_NOT_FOUND"


async def test_ping_is_answered_while_blender_works(
    spawn: Callable[..., Any], scenes: Path, tmp_path: Path
) -> None:
    shot = Shot(tmp_path, scenes, "heavy.blend")
    _, client = await spawn()
    await client.result(
        "scene.open", {"workfile": shot.workfile.as_posix()}, key="open", timeout_ms=60_000
    )
    output = (shot.folder / "heavy.usdc").as_posix()
    # Blender steps through every frame of an animated export: a second or more of one call.
    ops = [export(output, "/", frame_range=[1, 4000])]
    working = client.send("scene.mutate", {"ops": ops}, key="x", timeout_ms=300_000)
    reading = client.send("scene.checkpoint", {"action": "list"}, key="list", timeout_ms=300_000)
    ping = await client.result("worker.ping", key="ping")
    assert ping["status"] == "busy" and not working.done()
    # Blender does one thing at a time: a read is answered when the export is done.
    assert not reading.done()
    assert (await asyncio.wait_for(working, 300))["result"]["applied_ops"] == 1
    assert len((await asyncio.wait_for(reading, 60))["result"]["checkpoints"]) == 1


async def test_a_call_that_times_out_while_blender_works_is_answered_and_the_process_ends(
    spawn: Callable[..., Any], scenes: Path, tmp_path: Path
) -> None:
    shot = Shot(tmp_path, scenes, "heavy.blend")
    workfile = shot.workfile.as_posix()
    first, client = await spawn()
    await client.result("scene.open", {"workfile": workfile}, key="open", timeout_ms=60_000)
    await mutate(client, create("kept", parent="scenes/Scene"), key="kept", timeout_ms=60_000)
    # Minutes of export, which Blender cannot be told to stop, in a call given half a second.
    output = (shot.folder / "heavy.usdc").as_posix()
    lost = [create("lost", parent="scenes/Scene"), export(output, "/", frame_range=[1, 500_000])]
    answer = await client.call("scene.mutate", {"ops": lost}, key="lost", timeout_ms=500)
    assert answer["error"]["code"] == -32003
    assert await asyncio.wait_for(asyncio.to_thread(first.popen.wait), 60) == EXIT_ABANDONED
    assert not Path(output).exists()

    _, client = await spawn()
    opened = await client.result(
        "scene.open", {"workfile": workfile}, key="open", timeout_ms=60_000
    )
    assert opened["active_checkpoint_ref"] == "chk_blender_sh010_000001"
    # The handshake's rollback. The newest checkpoint is the scene before the last mutation
    # that succeeded, so "kept" goes with "lost", as after any crash (5.5), and both keys
    # apply afresh.
    await client.result("scene.checkpoint", {"action": "rollback"}, key="rb", timeout_ms=60_000)
    # Asked for by name: a listing of this scene is cut short at its first hundred objects.
    for gone in ("objects/lost", "objects/kept"):
        error = await client.error(-32001, "scene.inspect", {"target": gone}, key=gone)
        assert error["data"]["detail"] == "NODE_NOT_FOUND"
    await mutate(client, create("kept", parent="scenes/Scene"), key="kept", timeout_ms=60_000)
    await mutate(client, *lost[:1], key="lost", timeout_ms=60_000)
    for back in ("objects/kept", "objects/lost"):
        assert await paths(client, back, depth=0) == [back]


async def test_the_command_line_refuses_another_dcc_and_opens_a_workfile_it_is_given(
    spawn: Callable[..., Any], scenes: Path, tmp_path: Path
) -> None:
    assert BLENDER is not None
    wrong = command(BLENDER, tmp_path / "s", tmp_path)
    wrong[wrong.index("--dcc") + 1] = "usd"
    done = subprocess.run(
        wrong, env=token_env("t"), capture_output=True, text=True, timeout=120, check=False
    )
    assert done.returncode == 2 and "--dcc must be blender" in done.stderr

    missing = command(BLENDER, tmp_path / "s", tmp_path, "--workfile", str(tmp_path / "no.blend"))
    done = subprocess.run(
        missing, env=token_env("t"), capture_output=True, text=True, timeout=120, check=False
    )
    assert done.returncode == 1 and "--workfile cannot be opened" in done.stderr

    shot = Shot(tmp_path, scenes)
    _, client = await spawn("--workfile", shot.workfile.as_posix())
    assert set(await paths(client)) == ALL_PATHS


def test_a_worker_without_its_dependencies_says_how_to_install_them(tmp_path: Path) -> None:
    """The bootstrap looks beside itself: a copy of it alone has no ``.deps`` folder."""
    assert BLENDER is not None
    alone = tmp_path / "packages" / "sidecars" / "blender-worker" / "worker.py"
    alone.parent.mkdir(parents=True)
    shutil.copyfile(WORKER / "worker.py", alone)
    started = [BLENDER, "--background", "--factory-startup", "--python", str(alone), "--"]
    done = subprocess.run(
        [*started, "--tcp-port", "0", "--dcc", "blender", "--shot", "sh010"],
        env=token_env("t"), capture_output=True, text=True, timeout=120, check=False,
    )
    assert done.returncode == 1
    assert "dependencies are not installed" in done.stderr and "install_deps.py" in done.stderr


@pytest.mark.skipif(SMOKE is None, reason="no newer Blender (set VFX_BLENDER_SMOKE)")
async def test_smoke_on_the_newer_blender(
    spawn: Callable[..., Any], scenes: Path, tmp_path: Path
) -> None:
    """The whole path once, on the Blender the worker is not built against."""
    shot = Shot(tmp_path, scenes)
    _, client = await spawn(blender=SMOKE)
    await client.result("scene.open", {"workfile": shot.workfile.as_posix()}, key="open")
    assert set(await paths(client)) == ALL_PATHS
    params = {
        "rules": ["unapplied_transforms", "camera", "frame_range", "missing_textures"],
        "expected": {"frame_range": [1, 100]},
    }
    error = await client.error(-32002, "scene.validate", params, key="v")
    assert len(error["data"]["issues"]) == 4
    await mutate(
        client,
        set_param("objects/crate", "scale", [1, 1, 1]),
        create("witness", "CAMERA", **{"data.lens": 24}),
        set_param("scenes/Scene", "camera", "objects/witness"),
        key="fix",
    )
    output = shot.publish("v001")
    result = await mutate(
        client, export(output, frame_range=[1, 3]), key="export", timeout_ms=120_000
    )
    assert result["outputs"][0]["artifact_uri"] == output and "/root/witness" in prims(output)
    assert (await refused(client, set_param("cameras/witness", "lens", 0.5)))["op_index"] == 0
    back = await client.result("scene.checkpoint", {"action": "rollback"}, key="rb")
    assert back["restored"] is True
    context = (await items(client, fields=["dcc_context"]))[0]["dcc_context"]
    BlenderContext.model_validate(context)
    assert context["camera_obj"] == "witness"
