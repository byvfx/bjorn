"""The OpenUSD sidecar over the wire (spec section 6.9, ADR-030 and ADR-032), on real USD files
in a show tree under the test's folder. conftest.py's client checks every message the worker
sends against the JSON Schema and the pydantic models."""

from __future__ import annotations

import asyncio
import json
import os
import secrets
import shutil
import subprocess
import sys
import time
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest
from conftest import CONTEXT_READ_BUDGET_S, RpcClient
from pxr import Sdf, Usd, UsdGeom
from test_mock_worker_cli import listening_endpoint, token_env
from vfx_contracts.app_state import UsdContext
from vfx_sidecar_common import SidecarConfig, SidecarServer
from vfx_usd_worker import CHECKPOINT_FILE, UsdWorker
from vfx_usd_worker.__main__ import main
from vfx_usd_worker.export import Batch

DCC_SCENE_ERROR = -32001
VALIDATION_FAILED = -32002
ROLLBACK_FAILED = -32004
IDEMPOTENCY_HIT = -32006

HEADER = '#usda 1.0\n(\n    defaultPrim = "World"\n    metersPerUnit = 1\n    upAxis = "Y"\n)\n'
ROOT_LAYER = (
    HEADER
    + 'def Xform "World"\n{\n'
    + '    def Xform "Set" (\n        references = @../../../assets/chair.usda@\n    )\n    {\n    }\n'
    + '    def Xform "old"\n    {\n    }\n'
    + "}\n"
)
CHAIR = '#usda 1.0\n(\n    defaultPrim = "chair"\n)\ndef Xform "chair"\n{\n    def Cube "seat"\n    {\n    }\n}\n'
LAYOUT = HEADER + 'def Xform "World"\n{\n    def Xform "Layout"\n    {\n        def Cube "box"\n        {\n        }\n    }\n}\n'


@dataclass
class Show:
    """A show tree on disk: the shot's stage, an asset it references, a published layout."""

    root: Path
    workfile: Path
    layout: Path
    scratch: Path

    @property
    def shot(self) -> Path:
        return self.root / "TEST_SHOW" / "sq010" / "sh010"

    def publish(self, version: str, name: str = "sh010_usd.usda") -> str:
        return (self.shot / "usd" / "publish" / version / name).as_posix()


@pytest.fixture
def show(tmp_path: Path) -> Show:
    root = tmp_path / "shows"
    shot = root / "TEST_SHOW" / "sq010" / "sh010"
    workfile = shot / "usd" / "sh010.usda"
    layout = shot / "layout" / "publish" / "v001" / "sh010_layout_v001.usda"
    chair = root / "TEST_SHOW" / "assets" / "chair.usda"
    for path, text in ((workfile, ROOT_LAYER), (layout, LAYOUT), (chair, CHAIR)):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    return Show(root=root, workfile=workfile, layout=layout, scratch=tmp_path / "scratch")


@pytest.fixture
async def start_usd(show: Show) -> AsyncIterator[Callable[..., Any]]:
    """``await start_usd()`` starts a usd-worker in this process and returns a client of it.
    Workers started in one test share the scratch dir, as a respawned one does."""
    servers: list[SidecarServer] = []
    clients: list[RpcClient] = []

    async def start() -> RpcClient:
        config = SidecarConfig(
            dcc="usd",
            shot="sh010",
            scratch_dir=show.scratch,
            tcp_port=0,
            allowed_roots=(show.root,),
            auth_token=secrets.token_urlsafe(24),
        )
        server = SidecarServer(UsdWorker(config))
        endpoint = await server.start(config)
        servers.append(server)
        client = await RpcClient.connect(endpoint, config.auth_token)
        clients.append(client)
        return client

    yield start
    for client in clients:
        await client.close()
    for server in servers:
        await server.close()
    violations = [violation for client in clients for violation in client.contract_violations]
    assert not violations, violations


@pytest.fixture
async def usd(start_usd: Callable[..., Any], show: Show) -> RpcClient:
    """A client of a usd-worker with the shot's stage open."""
    client = await start_usd()
    await client.result("scene.open", {"workfile": show.workfile.as_posix()}, key="open")
    return client


async def mutate(client: RpcClient, *ops: dict[str, Any], key: str, **params: Any) -> dict[str, Any]:
    return await client.result("scene.mutate", {"ops": list(ops), **params}, key=key)


async def refused(client: RpcClient, *ops: dict[str, Any], key: str = "refused") -> dict[str, Any]:
    """A mutation that must answer -32001; returns its ``error.data``."""
    error = await client.error(DCC_SCENE_ERROR, "scene.mutate", {"ops": list(ops)}, key=key)
    return error["data"]


async def prims(client: RpcClient, target: str = "/", **params: Any) -> dict[str, dict[str, Any]]:
    result = await client.result("scene.inspect", {"target": target, **params}, key="inspect")
    return {item["path"]: item for item in result["items"]}


def create(name: str, node_type: str = "Xform", parent: str = "/World", **params: Any) -> dict[str, Any]:
    op = {"op": "create_node", "parent": parent, "node_type": node_type, "name": name}
    return {**op, "params": params} if params else op


def set_param(target: str, param: str, value: Any) -> dict[str, Any]:
    return {"op": "set_param", "target": target, "param": param, "value": value}


def export(output: str, target: str = "/", **fields: Any) -> dict[str, Any]:
    return {"op": "export", "target": target, "output_uri": output, **fields}


# --- scene.open ---


async def test_open_loads_the_stage_and_inspect_lists_its_prims(
    start_usd: Callable[..., Any], show: Show
) -> None:
    client = await start_usd()
    error = await client.error(DCC_SCENE_ERROR, "scene.inspect", {"target": "/"}, key="early")
    assert error["data"]["detail"] == "NO_SCENE_OPEN"

    workfile = show.workfile.as_posix()
    opened = await client.result("scene.open", {"workfile": workfile}, key="open")
    assert opened == {"workfile": workfile, "loaded": True, "dcc": "usd", "active_checkpoint_ref": None}
    inspected = await client.result("scene.inspect", {"target": "/"}, key="inspect")
    assert inspected["dirty"] is False and inspected["truncated"] is False
    assert inspected["total_matched"] == 5
    # The referenced asset's prims are there: the stage is composed, not the file listed.
    assert inspected["items"] == [
        {"path": "/", "type": "", "active": True},
        {"path": "/World", "type": "Xform", "active": True},
        {"path": "/World/Set", "type": "Xform", "active": True},
        {"path": "/World/Set/seat", "type": "Cube", "active": True},
        {"path": "/World/old", "type": "Xform", "active": True},
    ]


async def test_a_workfile_that_cannot_be_opened_leaves_the_open_stage_as_it_was(
    usd: RpcClient, show: Show
) -> None:
    await mutate(usd, create("kept"), key="kept")
    missing = await usd.error(
        DCC_SCENE_ERROR, "scene.open", {"workfile": (show.shot / "usd" / "nope.usda").as_posix()}, key="o1"
    )
    assert missing["data"]["detail"] == "WORKFILE_NOT_FOUND"
    garbage = show.shot / "usd" / "garbage.usda"
    garbage.write_text("not a layer", encoding="utf-8")
    unreadable = await usd.error(DCC_SCENE_ERROR, "scene.open", {"workfile": garbage.as_posix()}, key="o2")
    assert unreadable["data"]["detail"] == "WORKFILE_UNREADABLE"
    outside = await usd.error(
        DCC_SCENE_ERROR, "scene.open", {"workfile": (show.root.parent / "elsewhere.usda").as_posix()}, key="o3"
    )
    assert outside["data"]["detail"] == "PATH_OUTSIDE_SANDBOX"
    # The supervisor reads a -32001 from scene.open as "the scene is as it was".
    assert "/World/kept" in await prims(usd)

    # The open file itself gone bad: refused too, and the stage still stands.
    good = show.workfile.read_text(encoding="utf-8")
    show.workfile.write_text("not a layer", encoding="utf-8")
    again = await usd.error(DCC_SCENE_ERROR, "scene.open", {"workfile": show.workfile.as_posix()}, key="o4")
    assert again["data"]["detail"] == "WORKFILE_UNREADABLE"
    assert "/World/kept" in await prims(usd)
    show.workfile.write_text(good, encoding="utf-8")


async def test_opening_again_reloads_the_file_and_drops_what_was_staged(
    usd: RpcClient, show: Show
) -> None:
    await mutate(
        usd,
        create("staged"),
        {"op": "add_sublayer", "layer_uri": show.layout.as_posix(), "position": "strongest"},
        key="staged",
    )
    assert {"/World/staged", "/World/Layout"} <= set(await prims(usd))
    show.workfile.write_text(ROOT_LAYER.replace('"old"', '"renamed"'), encoding="utf-8")
    opened = await usd.result("scene.open", {"workfile": show.workfile.as_posix()}, key="again")
    assert opened["active_checkpoint_ref"] is not None  # the checkpoints are the workfile's
    now = set(await prims(usd))
    assert "/World/renamed" in now and not {"/World/staged", "/World/Layout", "/World/old"} & now


async def test_opening_again_reads_a_referenced_file_again_too(usd: RpcClient, show: Show) -> None:
    """USD keeps a layer it has read: the reference's file, changed on disk, would otherwise
    stay as the first open read it."""
    assert "/World/Set/seat" in await prims(usd)
    chair = show.root / "TEST_SHOW" / "assets" / "chair.usda"
    changed = chair.stat().st_mtime + 10  # a rewrite within the clock's tick is still a change
    chair.write_text(CHAIR.replace('"seat"', '"stool"'), encoding="utf-8")
    os.utime(chair, (changed, changed))
    assert "/World/Set/seat" in await prims(usd)  # not under a stage that is open
    await usd.result("scene.open", {"workfile": show.workfile.as_posix()}, key="again")
    now = set(await prims(usd))
    assert "/World/Set/stool" in now and "/World/Set/seat" not in now


# --- scene.inspect ---


async def test_a_stage_that_was_left_does_not_leave_its_staged_sublayers_to_the_next(
    usd: RpcClient, show: Show
) -> None:
    """USD holds one layer per file: what the left stage staged on its root layer in memory
    would show in a stage that refers to that file."""
    await mutate(
        usd, {"op": "add_sublayer", "layer_uri": show.layout.as_posix(), "position": "weakest"}, key="stage"
    )
    over = show.workfile.with_name("over.usda")
    over.write_text(
        '#usda 1.0\n(\n    defaultPrim = "Top"\n)\ndef Xform "Top" (\n    references = @./sh010.usda@\n)\n{\n}\n',
        encoding="utf-8",
    )
    await usd.result("scene.open", {"workfile": over.as_posix()}, key="over")
    assert list(await prims(usd)) == ["/", "/Top", "/Top/Set", "/Top/Set/seat", "/Top/old"]


async def test_inspect_is_bounded_by_depth_limit_query_and_fields(usd: RpcClient) -> None:
    assert list(await prims(usd, "/World", depth=1)) == ["/World", "/World/Set", "/World/old"]
    assert list(await prims(usd, "/World/Set", depth=0)) == ["/World/Set"]
    # A schema type matches what is one: a cube is a Gprim and Xformable, an Xform is no Gprim.
    assert list(await prims(usd, query="Gprim")) == ["/World/Set/seat"]
    assert list(await prims(usd, query="Xform")) == ["/World", "/World/Set", "/World/old"]
    assert len(await prims(usd, query="Xformable")) == 4
    assert await prims(usd, query="NoSuchType") == {}

    limited = await usd.result("scene.inspect", {"target": "/", "limit": 2}, key="limit")
    assert limited["truncated"] is True and limited["total_matched"] == 5
    assert [item["path"] for item in limited["items"]] == ["/", "/World"]

    # `fields` picks what an item carries besides its path.
    assert (await prims(usd, "/World/old", fields=["type"]))["/World/old"] == {"path": "/World/old", "type": "Xform"}
    await mutate(
        usd,
        set_param("/World/Set/seat", "size", 3),
        set_param("/World/Set/seat", "note", "hero"),
        set_param("/World/Set/seat", "weights", list(range(40))),
        key="attrs",
    )
    seat = (await prims(usd, "/World/Set/seat", fields=["attributes"]))["/World/Set/seat"]
    assert seat == {
        "path": "/World/Set/seat",
        # An array too long for an answer is its type and length.
        "attributes": {"size": 3.0, "note": "hero", "weights": {"array": "double[]", "count": 40}},
    }
    assert (await usd.result("scene.inspect", {"target": "/"}, key="dirty"))["dirty"] is True

    for target, detail in (("/World/nope", "NODE_NOT_FOUND"), ("World//", "INVALID_PATH"), ("/World.size", "INVALID_PATH")):
        error = await usd.error(DCC_SCENE_ERROR, "scene.inspect", {"target": target}, key="bad")
        assert error["data"] == {"detail": detail, "target": target}


async def test_dcc_context_is_the_usd_context_of_the_app_state(usd: RpcClient, show: Show) -> None:
    async def context() -> dict[str, Any]:
        result = await usd.result("scene.inspect", {"target": "/", "fields": ["dcc_context"]}, key="ctx")
        assert result["total_matched"] == 1 and list(result["items"][0]) == ["dcc_context"]
        UsdContext.model_validate(result["items"][0]["dcc_context"])
        return result["items"][0]["dcc_context"]

    clean = await context()
    assert clean["kind"] == "usd" and clean["root_layer_uri"] == show.workfile.as_posix()
    assert clean["sublayer_stack"] == [] and clean["dirty_prims"] == []
    assert clean["anon_edit_layer_id"].startswith("anon:")

    await mutate(
        usd,
        create("chair_01", parent="/World/Set"),
        set_param("/World/old", "visibility", "invisible"),
        {"op": "add_sublayer", "layer_uri": show.layout.as_posix(), "position": "weakest"},
        key="edit",
    )
    edited = await context()
    assert edited["sublayer_stack"] == [show.layout.as_posix()]
    # The same list for an agent that asks by the name its prompt shows, on the stage alone.
    asked = await usd.result("scene.inspect", {"target": "/", "fields": ["sublayer_stack"]}, key="stack")
    assert asked["items"][0] == {"path": "/", "sublayer_stack": [show.layout.as_posix()]}
    assert len(asked["items"]) > 1
    assert all(list(item) == ["path"] for item in asked["items"][1:])
    plain = await usd.result("scene.inspect", {"target": "/"}, key="plain")
    assert "sublayer_stack" not in plain["items"][0]
    # The prims the edit layer says something about, not the ones it only passes through.
    assert edited["dirty_prims"] == ["/World/Set/chair_01", "/World/old"]


# --- scene.mutate: the ops ---


async def test_set_param_takes_the_attributes_type_and_refuses_what_does_not_fit(
    usd: RpcClient, show: Show
) -> None:
    await mutate(usd, create("cam", "Camera"), create("dome", "DomeLight"), key="make")
    hdri = (show.root / "TEST_SHOW" / "assets" / "sky.exr").as_posix()
    await mutate(
        usd,
        set_param("/World/cam", "focalLength", 35),  # a float, sent as an integer
        set_param("/World/cam", "clippingRange", [0.1, 5000]),  # float2
        set_param("/World/cam", "projection", "orthographic"),  # token
        set_param("/World/dome", "inputs:texture:file", hdri),  # asset
        set_param("/World/cam", "xformOpOrder", ["xformOp:translate"]),  # token[]
        set_param("/World/cam", "shotgrid:id", 4211),  # new: a double
        set_param("/World/cam", "tags", ["hero", "wide"]),  # new: string[]
        key="set",
    )
    stage_attributes = (await prims(usd, "/World", fields=["attributes"]))
    assert stage_attributes["/World/cam"]["attributes"] == {
        "focalLength": 35.0,
        "clippingRange": [pytest.approx(0.1), 5000.0],
        "projection": "orthographic",
        "xformOpOrder": ["xformOp:translate"],
        "shotgrid:id": 4211.0,
        "tags": ["hero", "wide"],
    }
    assert stage_attributes["/World/dome"]["attributes"] == {"inputs:texture:file": hdri}

    for op, detail in (
        (set_param("/World/cam", "focalLength", True), "PARAM_TYPE_MISMATCH"),  # USD would store 1.0
        (set_param("/World/cam", "focalLength", "35"), "PARAM_TYPE_MISMATCH"),
        (set_param("/World/cam", "clippingRange", [1, 2, 3]), "PARAM_TYPE_MISMATCH"),
        (set_param("/World/cam", "projection", 5), "PARAM_TYPE_MISMATCH"),
        (set_param("/World/cam", "new", None), "UNSUPPORTED_PARAM_TYPE"),
        (set_param("/World/cam", "new", {"a": 1}), "UNSUPPORTED_PARAM_TYPE"),
        (set_param("/World/cam", "new", [1, "a"]), "UNSUPPORTED_PARAM_TYPE"),
        (set_param("/World/cam", "not a name", 1), "INVALID_PATH"),
        (set_param("/World/nope", "size", 1), "NODE_NOT_FOUND"),
        (set_param("/", "size", 1), "INVALID_PATH"),  # the stage has no attributes
        # A file an attribute names goes through the jail like any other path.
        (set_param("/World/dome", "inputs:texture:file", (show.root.parent / "x.exr").as_posix()), "PATH_OUTSIDE_SANDBOX"),
        (set_param("/World/dome", "inputs:texture:file", "./sky.exr"), "PATH_OUTSIDE_SANDBOX"),
    ):
        data = await refused(usd, op)
        assert data["detail"] == detail and data["op_index"] == 0, (op, data)
    # Not one of them left a trace.
    after = (await prims(usd, "/World/cam", fields=["attributes"]))["/World/cam"]["attributes"]
    assert after == stage_attributes["/World/cam"]["attributes"]


async def test_create_and_delete_node(usd: RpcClient) -> None:
    made = await mutate(
        usd,
        create("Layout2"),
        create("ball", "Sphere", parent="/World/Layout2", radius=2.5),
        key="make",
    )
    assert made["applied_ops"] == 2
    assert made["diff_summary"] == "create /World/Layout2 (Xform); create /World/Layout2/ball (Sphere)"
    ball = (await prims(usd, "/World/Layout2/ball", fields=["type", "attributes"]))["/World/Layout2/ball"]
    assert ball == {"path": "/World/Layout2/ball", "type": "Sphere", "attributes": {"radius": 2.5}}

    for op, detail in (
        (create("Layout2"), "NODE_EXISTS"),
        (create("x", "NoSuchSchema"), "UNSUPPORTED_NODE_TYPE"),
        (create("x", "Imageable"), "UNSUPPORTED_NODE_TYPE"),  # abstract: nothing to define
        (create("not a name"), "INVALID_PATH"),
        (create("x", parent="/World/nope"), "NODE_NOT_FOUND"),
        ({"op": "delete_node", "target": "/World/nope"}, "NODE_NOT_FOUND"),
        ({"op": "delete_node", "target": "/"}, "INVALID_PATH"),
    ):
        assert (await refused(usd, op))["detail"] == detail, op

    # What the edit layer defined is removed; what a weaker layer defined can only be
    # deactivated, and the summary says which.
    gone = await mutate(
        usd,
        {"op": "delete_node", "target": "/World/Layout2"},
        {"op": "delete_node", "target": "/World/old"},
        {"op": "delete_node", "target": "/World/Set/seat"},
        key="delete",
    )
    assert gone["diff_summary"] == "remove /World/Layout2; deactivate /World/old; deactivate /World/Set/seat"
    left = await prims(usd)
    assert "/World/Layout2" not in left and "/World/Layout2/ball" not in left
    assert left["/World/old"]["active"] is False and left["/World/Set/seat"]["active"] is False
    again = await refused(usd, {"op": "delete_node", "target": "/World/old"})
    assert again["detail"] == "NODE_NOT_FOUND"  # deleted already
    assert (await refused(usd, create("old")))["detail"] == "NODE_EXISTS"  # its path is taken


async def test_add_sublayer_stages_a_layer_without_writing_the_root(usd: RpcClient, show: Show) -> None:
    before = show.workfile.read_bytes()
    other = show.layout.with_name("sh010_layout_v001_b.usda")
    other.write_text(LAYOUT.replace('"box"', '"crate"'), encoding="utf-8")
    added = await mutate(
        usd,
        {"op": "add_sublayer", "layer_uri": show.layout.as_posix(), "position": "weakest"},
        {"op": "add_sublayer", "layer_uri": other.as_posix(), "position": "strongest"},
        key="add",
    )
    assert added["diff_summary"] == (
        "add sublayer sh010_layout_v001.usda (weakest); add sublayer sh010_layout_v001_b.usda (strongest)"
        f'; sublayers before: [], after: ["{other.as_posix()}", "{show.layout.as_posix()}"]'
    )
    assert {"/World/Layout/box", "/World/Layout/crate"} <= set(await prims(usd))
    context = await usd.result("scene.inspect", {"target": "/", "fields": ["dcc_context"]}, key="ctx")
    assert context["items"][0]["dcc_context"]["sublayer_stack"] == [other.as_posix(), show.layout.as_posix()]
    assert show.workfile.read_bytes() == before

    for uri, detail in (
        (show.layout.as_posix(), "SUBLAYER_EXISTS"),
        (str(show.layout), "SUBLAYER_EXISTS"),  # the same file, written the platform's way
        (show.layout.with_name("nope.usda").as_posix(), "LAYER_NOT_FOUND"),
        (show.workfile.as_posix(), "SUBLAYER_CYCLE"),  # the stage's own root layer
        ((show.root.parent / "x.usda").as_posix(), "PATH_OUTSIDE_SANDBOX"),
    ):
        data = await refused(usd, {"op": "add_sublayer", "layer_uri": uri, "position": "weakest"})
        assert data["detail"] == detail, uri
    bad = show.layout.with_name("bad.usda")
    bad.write_text("not a layer", encoding="utf-8")
    data = await refused(usd, {"op": "add_sublayer", "layer_uri": bad.as_posix(), "position": "weakest"})
    assert data["detail"] == "LAYER_UNREADABLE"


async def test_add_sublayer_reads_a_file_as_it_is_now_and_never_one_the_stage_already_uses(
    usd: RpcClient, show: Show
) -> None:
    add = {"op": "add_sublayer", "layer_uri": show.layout.as_posix(), "position": "weakest"}
    await mutate(usd, add, key="first")
    await usd.result("scene.checkpoint", {"action": "rollback"}, key="rb")
    show.layout.write_text(LAYOUT.replace('"box"', '"crate"'), encoding="utf-8")
    await mutate(usd, add, key="second")
    assert "/World/Layout/crate" in await prims(usd)  # the file as it is now

    # A file the stage already reads is not read again by a batch that changes nothing: a
    # dry run, or one that is refused, would otherwise change what the stage shows.
    chair = show.root / "TEST_SHOW" / "assets" / "chair.usda"
    chair.write_text(CHAIR.replace('"seat"', '"stool"'), encoding="utf-8")
    again = {"op": "add_sublayer", "layer_uri": chair.as_posix(), "position": "weakest"}
    await mutate(usd, again, key="dry", dry_run=True)
    assert (await refused(usd, again, {"op": "free_vram"}))["detail"] == "UNSUPPORTED_OP"
    assert "/World/Set/seat" in await prims(usd)


async def test_a_change_far_down_a_long_list_of_sublayers_is_in_the_summary(usd: RpcClient, show: Show) -> None:
    def as_json(places: dict[str, str]) -> str:  # as the worker writes it: a path keeps its letters
        return json.dumps(places, ensure_ascii=False)

    folder = show.layout.parent
    layers = [folder / f"layer_{i:02}.usda" for i in range(25)]
    newer = folder / "newer.usda"
    for path in (*layers, newer, folder / "ten.usda"):
        path.write_text(LAYOUT, encoding="utf-8")
    added = await mutate(
        usd, *({"op": "add_sublayer", "layer_uri": path.as_posix(), "position": "weakest"} for path in layers), key="add"
    )
    # Every place changed, and the summary still names twenty.
    listed = as_json({str(i): path.as_posix() for i, path in enumerate(layers[:20])})
    assert added["diff_summary"].endswith(
        f"; sublayers changed, by place from 0: before (0): {{}}, after (25): {listed} and 5 more"
    )
    replaced = await mutate(
        usd, {"op": "replace_sublayer", "layer_uri": layers[22].as_posix(), "with_layer_uri": newer.as_posix()}, key="replace"
    )
    assert replaced["diff_summary"].endswith(
        "; sublayers changed, by place from 0: "
        f'before (25): {{"22": "{layers[22].as_posix()}"}}, after (25): {{"22": "{newer.as_posix()}"}}'
    )
    # A layer moved from place 0 to 3 in one batch: those two places, and none between them.
    a, d = layers[0].as_posix(), layers[3].as_posix()
    moved = await mutate(
        usd,
        {"op": "replace_sublayer", "layer_uri": a, "with_layer_uri": layers[22].as_posix()},
        {"op": "replace_sublayer", "layer_uri": d, "with_layer_uri": a},
        key="move",
    )
    assert moved["diff_summary"].endswith(
        f"before (25): {as_json({'0': a, '3': d})}, after (25): {as_json({'0': layers[22].as_posix(), '3': a})}"
    )
    # One added at the top moves every other place: it is named, with what changed below it.
    top = await mutate(
        usd,
        {"op": "replace_sublayer", "layer_uri": layers[10].as_posix(), "with_layer_uri": layers[10].with_name("ten.usda").as_posix()},
        {"op": "add_sublayer", "layer_uri": d, "position": "strongest"},
        key="top",
    )
    ten = layers[10].with_name("ten.usda").as_posix()
    assert top["diff_summary"].endswith(
        f"before (25): {as_json({'10': layers[10].as_posix()})}, after (26): {as_json({'0': d, '11': ten})}"
    )
    # Most of the list moved down one by replacing, and a layer added at the bottom: nothing was
    # added at the top, though most layers are now one place further down.
    await usd.result("scene.open", {"workfile": show.workfile.as_posix()}, key="again")
    await mutate(
        usd, *({"op": "add_sublayer", "layer_uri": path.as_posix(), "position": "weakest"} for path in layers[:21]), key="add2"
    )
    names = [path.as_posix() for path in layers[:21]]
    down = [newer.as_posix(), *names[:11]]
    shifted = await mutate(
        usd,
        *({"op": "replace_sublayer", "layer_uri": old, "with_layer_uri": new} for old, new in zip(names, down, strict=False)),
        {"op": "add_sublayer", "layer_uri": ten, "position": "weakest"},
        key="shift",
    )
    was = as_json({str(i): name for i, name in enumerate(names[:12])})
    now = as_json({**{str(i): name for i, name in enumerate(down)}, "21": ten})
    assert shifted["diff_summary"].endswith(f"before (21): {was}, after (22): {now}")


async def test_replace_sublayer_puts_a_newer_layer_where_the_older_one_was(usd: RpcClient, show: Show) -> None:
    """ADR-038. The stage of the seventh live run kept layout v001 under v002: what the newer
    layout had deleted still showed, and the layout had gone above everything else staged."""
    before = show.workfile.read_bytes()
    lights = show.shot / "lighting" / "publish" / "v001" / "sh010_lighting.usda"
    lights.parent.mkdir(parents=True)
    lights.write_text(HEADER + 'over "World"\n{\n    def Xform "Lights"\n    {\n    }\n}\n', encoding="utf-8")
    newer = show.shot / "layout" / "publish" / "v002" / "sh010_layout_v001.usda"  # the name v001 has
    newer.parent.mkdir(parents=True)
    newer.write_text(LAYOUT.replace('"box"', '"tower"'), encoding="utf-8")  # the box was deleted

    async def stack() -> list[str]:
        context = await usd.result("scene.inspect", {"target": "/", "fields": ["dcc_context"]}, key="ctx")
        return context["items"][0]["dcc_context"]["sublayer_stack"]

    await mutate(
        usd,
        {"op": "add_sublayer", "layer_uri": show.layout.as_posix(), "position": "weakest"},
        {"op": "add_sublayer", "layer_uri": lights.as_posix(), "position": "strongest"},
        key="stage",
    )
    replace = {"op": "replace_sublayer", "layer_uri": show.layout.as_posix(), "with_layer_uri": newer.as_posix()}
    replaced = await mutate(usd, replace, key="replace")
    # The sublayers before as well as after: the agent's prompt only has the ones there are now.
    assert replaced["diff_summary"] == (
        "replace sublayer v001/sh010_layout_v001.usda with v002/sh010_layout_v001.usda"
        f'; sublayers before: ["{lights.as_posix()}", "{show.layout.as_posix()}"]'
        f', after: ["{lights.as_posix()}", "{newer.as_posix()}"]'
    )
    assert await stack() == [lights.as_posix(), newer.as_posix()]  # the place in the order is kept
    seen = set(await prims(usd))
    assert "/World/Layout/tower" in seen and "/World/Lights" in seen
    assert "/World/Layout/box" not in seen  # what only the older layer said is gone
    assert show.workfile.read_bytes() == before

    # The commit holds the newer layer and not the older one.
    output = show.publish("v001")
    await mutate(usd, export(output), key="commit")
    assert list(Sdf.Layer.FindOrOpen(output).subLayerPaths) == [
        "../../../lighting/publish/v001/sh010_lighting.usda",
        "../../../layout/publish/v002/sh010_layout_v001.usda",
    ]
    stage = Usd.Stage.Open(output)
    assert not stage.GetCompositionErrors() and not stage.GetPrimAtPath("/World/Layout/box")

    # The checkpoint a replacement returns is the stage before it.
    await usd.result(
        "scene.checkpoint", {"action": "rollback", "checkpoint_ref": replaced["checkpoint_ref"]}, key="rb"
    )
    assert await stack() == [lights.as_posix(), show.layout.as_posix()]
    assert "/World/Layout/box" in await prims(usd)

    # Refused, and the batch with it: nothing is replaced.
    for layer_uri, with_layer_uri, detail in (
        (newer.as_posix(), lights.as_posix(), "SUBLAYER_NOT_FOUND"),  # not a sublayer (any more)
        (show.layout.as_posix(), lights.as_posix(), "SUBLAYER_EXISTS"),
        (show.layout.as_posix(), show.layout.as_posix(), "SUBLAYER_EXISTS"),  # by itself
        (show.layout.as_posix(), newer.with_name("nope.usda").as_posix(), "LAYER_NOT_FOUND"),
        (show.layout.as_posix(), show.workfile.as_posix(), "SUBLAYER_CYCLE"),
        (show.layout.as_posix(), (show.root.parent / "x.usda").as_posix(), "PATH_OUTSIDE_SANDBOX"),
        ((show.root.parent / "x.usda").as_posix(), newer.as_posix(), "PATH_OUTSIDE_SANDBOX"),
    ):
        data = await refused(usd, {"op": "replace_sublayer", "layer_uri": layer_uri, "with_layer_uri": with_layer_uri})
        assert data["detail"] == detail, (layer_uri, with_layer_uri)
    assert await stack() == [lights.as_posix(), show.layout.as_posix()]
    dry = await mutate(usd, replace, key="dry", dry_run=True)  # says what it would do, does nothing
    assert dry["diff_summary"].startswith("dry run: replace sublayer v001/")
    assert dry["diff_summary"].endswith(f'after: ["{lights.as_posix()}", "{newer.as_posix()}"]')
    assert await stack() == [lights.as_posix(), show.layout.as_posix()]

    # The sublayer that goes is found by its file, however the request spells the path, and
    # though the file is gone: a sublayer that cannot be read any more can be replaced.
    show.layout.unlink()
    await mutate(usd, {**replace, "layer_uri": str(show.layout)}, key="gone")
    assert await stack() == [lights.as_posix(), newer.as_posix()]


async def test_replace_sublayer_takes_the_place_of_a_sublayer_the_root_layers_file_names(
    start_usd: Callable[..., Any], show: Show
) -> None:
    """A root layer names its own sublayers relative to itself."""
    show.workfile.write_text(
        ROOT_LAYER.replace(
            '    upAxis = "Y"\n', '    subLayers = [\n        @../layout/publish/v001/sh010_layout_v001.usda@\n    ]\n    upAxis = "Y"\n'
        ),
        encoding="utf-8",
    )
    before = show.workfile.read_bytes()
    newer = show.layout.with_name("sh010_layout_v002.usda")
    newer.write_text(LAYOUT.replace('"box"', '"tower"'), encoding="utf-8")
    usd = await start_usd()
    await usd.result("scene.open", {"workfile": show.workfile.as_posix()}, key="open")
    assert "/World/Layout/box" in await prims(usd)

    async def stack() -> list[str]:
        context = await usd.result("scene.inspect", {"target": "/", "fields": ["dcc_context"]}, key="ctx")
        return context["items"][0]["dcc_context"]["sublayer_stack"]

    # By the entry itself, as the stage's sublayers list it (Copilot on #49): that is what an
    # agent is shown, and a relative path is no path the jail could judge.
    listed = "../layout/publish/v001/sh010_layout_v001.usda"
    assert await stack() == [listed]
    replace = {"op": "replace_sublayer", "layer_uri": listed, "with_layer_uri": newer.as_posix()}
    replaced = await mutate(usd, replace, key="r")
    assert await stack() == [newer.as_posix()]
    seen = set(await prims(usd))
    assert "/World/Layout/tower" in seen and "/World/Layout/box" not in seen
    assert show.workfile.read_bytes() == before  # the root layer's file is never written

    # And by the file it names, as an absolute path.
    await usd.result(
        "scene.checkpoint", {"action": "rollback", "checkpoint_ref": replaced["checkpoint_ref"]}, key="rb"
    )
    await mutate(usd, {**replace, "layer_uri": show.layout.as_posix()}, key="by-file")
    assert await stack() == [newer.as_posix()]
    # A relative path that is no entry of the list is a path like any other: outside the jail.
    data = await refused(usd, {**replace, "layer_uri": "../layout/publish/v009/x.usda", "with_layer_uri": show.layout.as_posix()})
    assert data["detail"] == "PATH_OUTSIDE_SANDBOX"


async def test_a_replaced_sublayer_keeps_its_time_offset_and_a_rollback_brings_both_back(
    start_usd: Callable[..., Any], show: Show
) -> None:
    """Copilot on #49. USD keeps a sublayer's time offset beside its path and drops it when
    the path is replaced: the newer layer would play at other frames than the older one did,
    and a stage put back by its paths alone would have lost the offset for good."""
    show.workfile.write_text(
        ROOT_LAYER.replace(
            '    upAxis = "Y"\n',
            '    subLayers = [\n        @../layout/publish/v001/sh010_layout_v001.usda@ (offset = 10; scale = 2)\n    ]\n    upAxis = "Y"\n',
        ),
        encoding="utf-8",
    )
    older = "../layout/publish/v001/sh010_layout_v001.usda"
    newer = show.layout.with_name("sh010_layout_v002.usda")
    newer.write_text(LAYOUT.replace('"box"', '"tower"'), encoding="utf-8")
    replace = {"op": "replace_sublayer", "layer_uri": older, "with_layer_uri": newer.as_posix()}
    usd = await start_usd()
    await usd.result("scene.open", {"workfile": show.workfile.as_posix()}, key="open")

    async def committed(client: RpcClient, version: str) -> list[tuple[str, float, float]]:
        """The stage's sublayers with their offsets, as a commit of it writes them."""
        output = show.publish(version)
        await mutate(client, export(output), key=f"commit-{version}")
        layer = Sdf.Layer.FindOrOpen(output)
        return [
            (Path(path).name, offset.offset, offset.scale)
            for path, offset in zip(layer.subLayerPaths, layer.subLayerOffsets, strict=True)
        ]

    # Nothing is replaced by a dry run or by a batch that fails, and the offset is as it was.
    await mutate(usd, replace, key="dry", dry_run=True)
    assert (await refused(usd, replace, {"op": "free_vram"}))["detail"] == "UNSUPPORTED_OP"
    assert await committed(usd, "v001") == [("sh010_layout_v001.usda", 10.0, 2.0)]

    # The newer layer has the place and the offset of the older one.
    replaced = await mutate(usd, replace, key="replace")
    assert await committed(usd, "v002") == [("sh010_layout_v002.usda", 10.0, 2.0)]

    # A sidecar started again restores a checkpoint from its file: the path and the offset.
    held = await usd.result("scene.checkpoint", {"action": "create"}, key="held")
    await usd.result(
        "scene.checkpoint", {"action": "rollback", "checkpoint_ref": replaced["checkpoint_ref"]}, key="rb"
    )
    assert await committed(usd, "v003") == [("sh010_layout_v001.usda", 10.0, 2.0)]
    snapshots = json.loads((show.scratch / CHECKPOINT_FILE).read_text(encoding="utf-8"))["checkpoints"]
    assert snapshots[0]["snapshot"]["sublayer_offsets"] == [[10.0, 2.0]]
    del held  # rolled back over: the checkpoints after the restored one are dropped


async def test_a_checkpoint_written_before_offsets_were_kept_is_still_restored(
    start_usd: Callable[..., Any], show: Show
) -> None:
    usd = await start_usd()
    await usd.result("scene.open", {"workfile": show.workfile.as_posix()}, key="open")
    await mutate(usd, {"op": "add_sublayer", "layer_uri": show.layout.as_posix(), "position": "weakest"}, key="add")
    made = await usd.result("scene.checkpoint", {"action": "create"}, key="made")
    file = show.scratch / CHECKPOINT_FILE
    document = json.loads(file.read_text(encoding="utf-8"))
    for checkpoint in document["checkpoints"]:
        del checkpoint["snapshot"]["sublayer_offsets"]  # as the worker wrote them before
    file.write_text(json.dumps(document), encoding="utf-8")

    second = await start_usd()
    opened = await second.result("scene.open", {"workfile": show.workfile.as_posix()}, key="open")
    assert opened["active_checkpoint_ref"] == made["checkpoint_ref"]
    await second.result("scene.checkpoint", {"action": "rollback"}, key="rb")
    assert "/World/Layout/box" in await prims(second)

async def test_an_op_a_stage_has_no_meaning_for_is_refused_and_the_batch_with_it(usd: RpcClient) -> None:
    for op in (
        {"op": "connect", "from": "/World/Set", "from_output": 0, "to": "/World/old", "to_input": 0},
        {"op": "cook_or_render", "target": "/World"},
        {"op": "queue_workflow", "workflow_uri": "/shows/x.json"},
        {"op": "free_vram"},
    ):
        data = await refused(usd, create("partial"), op)
        assert data == {"detail": "UNSUPPORTED_OP", "op": op["op"], "op_index": 1}
    # Atomic: the op before the refused one is not there, and no checkpoint was taken.
    assert "/World/partial" not in await prims(usd)
    listed = await usd.result("scene.checkpoint", {"action": "list"}, key="list")
    assert listed["checkpoints"] == [] and listed["checkpoint_ref"] is None


async def test_a_read_only_stage_and_a_mutation_without_a_checkpoint_are_refused(
    start_usd: Callable[..., Any], show: Show
) -> None:
    client = await start_usd()
    workfile = show.workfile.as_posix()
    await client.result("scene.open", {"workfile": workfile}, key="open")
    error = await client.error(
        DCC_SCENE_ERROR, "scene.mutate", {"ops": [create("a")], "auto_checkpoint": False}, key="bare"
    )
    assert error["data"]["detail"] == "CHECKPOINT_REQUIRED"
    await client.result("scene.open", {"workfile": workfile, "read_only": True}, key="ro")
    assert (await refused(client, create("a")))["detail"] == "READ_ONLY"
    dry = await mutate(client, create("a"), key="dry", dry_run=True)  # a dry run changes nothing
    assert dry["applied_ops"] == 0


# --- scene.mutate: export ---


async def test_export_of_the_stage_is_the_commit_a_new_file_with_the_edits_merged_in(
    usd: RpcClient, show: Show
) -> None:
    root_before = show.workfile.read_bytes()
    output = show.publish("v001")
    result = await mutate(
        usd,
        {"op": "add_sublayer", "layer_uri": show.layout.as_posix(), "position": "strongest"},
        create("chair_01", parent="/World/Set"),
        set_param("/World/Set/seat", "size", 4),
        {"op": "delete_node", "target": "/World/old"},
        export(output, frame_range=[1001, 1120]),
        key="commit",
    )
    assert result["applied_ops"] == 5
    assert result["outputs"] == [
        {"op_index": 4, "op": "export", "artifact_uri": output, "frame_range": [1001, 1120]}
    ]
    assert "; export / -> sh010_usd.usda; sublayers before: [], after: [" in result["diff_summary"]
    assert show.workfile.read_bytes() == root_before  # the root layer's file is never written
    folder = Path(output).parent
    assert [path.name for path in folder.iterdir()] == ["sh010_usd.usda"]  # no temporary file

    # One layer: the root's content and the edits, its sublayer still a sublayer, and every
    # file it names written relative to the new file.
    layer = Sdf.Layer.FindOrOpen(output)
    assert list(layer.subLayerPaths) == ["../../../layout/publish/v001/sh010_layout_v001.usda"]
    assert layer.startTimeCode == 1001 and layer.endTimeCode == 1120
    text = Path(output).read_text(encoding="utf-8")
    assert "@../../../../../assets/chair.usda@" in text and show.root.as_posix() not in text
    stage = Usd.Stage.Open(output)
    assert not stage.GetCompositionErrors()
    assert stage.GetPrimAtPath("/World/Set/chair_01").IsDefined()
    assert stage.GetPrimAtPath("/World/Layout/box").IsDefined()  # through the sublayer
    assert stage.GetPrimAtPath("/World/Set/seat").GetAttribute("size").Get() == 4.0  # through the reference
    assert stage.GetPrimAtPath("/World/old").IsActive() is False
    assert UsdGeom.GetStageUpAxis(stage) == "Y" and stage.GetDefaultPrim().GetPath() == "/World"


async def test_export_of_a_prim_is_its_subtree_flattened(usd: RpcClient, show: Show) -> None:
    output = (show.shot / "usd" / "work" / "set_only.usdc").as_posix()
    await mutate(usd, set_param("/World/Set/seat", "size", 4), key="edit")
    result = await mutate(usd, export(output, "/World/Set"), key="subtree")
    assert result["outputs"] == [{"op_index": 0, "op": "export", "artifact_uri": output}]
    stage = Usd.Stage.Open(output)
    paths = [str(prim.GetPath()) for prim in stage.TraverseAll()]
    # The prims above it are bare definitions, so it keeps its path; its siblings are not there.
    assert paths == ["/World", "/World/Set", "/World/Set/seat"]
    assert stage.GetPrimAtPath("/World").GetTypeName() == "Xform"
    assert not stage.GetPrimAtPath("/World/Set").HasAuthoredReferences()  # flattened
    assert stage.GetPrimAtPath("/World/Set/seat").GetAttribute("size").Get() == 4.0
    assert stage.GetDefaultPrim().GetPath() == "/World" and UsdGeom.GetStageUpAxis(stage) == "Y"
    del stage  # or USD answers the next open from the layer it still holds
    # Outside the publish prefixes a second export to the same place replaces the file.
    await mutate(usd, set_param("/World/Set/seat", "size", 5), export(output, "/World/Set"), key="again")
    assert Usd.Stage.Open(output).GetPrimAtPath("/World/Set/seat").GetAttribute("size").Get() == 5.0


async def test_an_export_is_never_a_save_in_place_and_a_published_version_is_written_once(
    usd: RpcClient, show: Show
) -> None:
    await mutate(usd, {"op": "add_sublayer", "layer_uri": show.layout.as_posix(), "position": "weakest"}, key="add")
    chair = (show.root / "TEST_SHOW" / "assets" / "chair.usda").as_posix()
    for output, detail in (
        (show.workfile.as_posix(), "EXPORT_OVER_WORKFILE"),
        (str(show.workfile), "EXPORT_OVER_WORKFILE"),
        (chair, "EXPORT_OVER_WORKFILE"),  # a layer the open stage is made of
        (show.publish("v001", "sh010_usd.usdz"), "UNSUPPORTED_EXPORT_FORMAT"),
        (show.publish("v001", "sh010_usd.txt"), "UNSUPPORTED_EXPORT_FORMAT"),
        ((show.root.parent / "out.usda").as_posix(), "PATH_OUTSIDE_SANDBOX"),
        (show.layout.with_name("second.usda").as_posix(), "PUBLISH_IMMUTABLE"),  # v001 is there
    ):
        data = await refused(usd, export(output))
        assert data["detail"] == detail and data["path"] == output, output
    assert (await refused(usd, export(show.publish("v001"), "/World/nope")))["detail"] == "NODE_NOT_FOUND"

    await mutate(usd, export(show.publish("v001")), key="v001")
    data = await refused(usd, export(show.publish("v001", "more.usda")))
    assert data["detail"] == "PUBLISH_IMMUTABLE"  # a second export into the version folder
    await mutate(usd, export(show.publish("v002")), key="v002")
    # What this worker published stays published for it, whatever the disk shows since.
    shutil.rmtree(Path(show.publish("v002")).parent)
    data = await refused(usd, export(show.publish("v002")))
    assert data["detail"] == "PUBLISH_IMMUTABLE"


async def test_a_version_another_sidecar_published_since_the_check_is_refused_at_the_commit(
    usd: RpcClient, show: Show, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Copilot on #32: two sessions' sidecars pass the write-once check before either has made
    the version folder. The one that commits second is answered as it would have been a moment
    later, and its batch is undone."""
    theirs = Path(show.publish("v001", "theirs.usda"))
    commit = Batch.commit

    def after_another_sidecar(batch: Batch) -> None:
        # Between this worker's check and its commit, another one publishes v001.
        theirs.parent.mkdir(parents=True)
        theirs.write_text("#usda 1.0\n", encoding="utf-8")
        commit(batch)

    monkeypatch.setattr(Batch, "commit", after_another_sidecar)
    output = show.publish("v001")
    data = await refused(usd, create("late"), export(output))
    assert data == {"detail": "PUBLISH_IMMUTABLE", "path": output, "op_index": 1}
    monkeypatch.undo()
    assert [path.name for path in theirs.parent.iterdir()] == ["theirs.usda"]
    assert not [path for path in theirs.parent.parent.parent.iterdir() if ".tmp" in path.name]
    assert "/World/late" not in await prims(usd)
    # The next version is this worker's to publish.
    await mutate(usd, create("late"), export(show.publish("v002")), key="v002")
    assert Usd.Stage.Open(show.publish("v002")).GetPrimAtPath("/World/late")


async def test_a_failed_or_dry_batch_leaves_no_file_and_no_folder(usd: RpcClient, show: Show) -> None:
    output = show.publish("v001")
    publish = Path(output).parent.parent
    data = await refused(usd, create("a"), export(output), {"op": "free_vram"})
    assert data["detail"] == "UNSUPPORTED_OP"
    # Not even the version folder: left empty, it would make the next export an overwrite.
    assert not publish.exists()
    dry = await mutate(usd, create("a"), export(output), key="dry", dry_run=True)
    assert dry == {
        "applied_ops": 0,
        "checkpoint_ref": None,
        "diff_summary": "dry run: create /World/a (Xform); export / -> sh010_usd.usda",
        "outputs": [],
    }
    assert not publish.exists() and "/World/a" not in await prims(usd)
    # A dry run reports what the real one would: the same refusals.
    error = await usd.error(
        DCC_SCENE_ERROR, "scene.mutate", {"ops": [export(show.workfile.as_posix())], "dry_run": True}, key="dry2"
    )
    assert error["data"]["detail"] == "EXPORT_OVER_WORKFILE"
    await mutate(usd, create("a"), export(output), key="real")
    assert Path(output).is_file()


ANIMATED = (
    HEADER
    + 'def Xform "World"\n{\n'
    + '    def Camera "cam"\n    {\n        float focalLength.timeSamples = {\n            1001: 20,\n            1010: 50,\n        }\n    }\n'
    + '    def Xform "chair_a" (\n        instanceable = true\n        references = @../../../assets/chair.usda@\n    )\n    {\n    }\n'
    + '    def Xform "chair_b" (\n        instanceable = true\n        references = @../../../assets/chair.usda@\n    )\n    {\n    }\n'
    + '    def DomeLight "dome"\n    {\n        asset inputs:texture:file.timeSamples = {\n'
    + "            1001: @../../../assets/sky.1001.exr@,\n            1002: @../../../assets/sky.1002.exr@,\n        }\n    }\n"
    + "}\n"
)


@pytest.fixture
async def animated(start_usd: Callable[..., Any], show: Show) -> RpcClient:
    """A stage with an animated camera, an animated texture and two instances of one asset."""
    workfile = show.workfile.with_name("animated.usda")
    workfile.write_text(ANIMATED, encoding="utf-8")
    (show.root / "TEST_SHOW" / "assets" / "sky.1001.exr").write_bytes(b"exr")
    client = await start_usd()
    await client.result("scene.open", {"workfile": workfile.as_posix()}, key="open")
    return client


async def test_a_value_set_over_an_animated_one_is_what_the_commit_holds(
    animated: RpcClient, show: Show
) -> None:
    cam = (await prims(animated, "/World/cam", fields=["attributes"]))["/World/cam"]
    assert cam["attributes"] == {"focalLength": {"time_samples": 2}}
    output = (show.shot / "usd" / "work" / "still.usda").as_posix()
    await mutate(
        animated,
        create("added"),
        set_param("/World/dome", "inputs:intensity", 2),
        set_param("/World/cam", "focalLength", 35),
        export(output),
        key="still",
    )
    # On the stage the edit hides the root layer's samples.
    cam = (await prims(animated, "/World/cam", fields=["attributes"]))["/World/cam"]
    assert cam["attributes"] == {"focalLength": 35.0}
    # And in the file: merged into one layer, the samples would win over the value set.
    stage = Usd.Stage.Open(output)
    focal = stage.GetPrimAtPath("/World/cam").GetAttribute("focalLength")
    assert focal.GetNumTimeSamples() == 0 and focal.Get(1005) == 35.0
    # What the edit did not touch is still animated.
    dome = stage.GetPrimAtPath("/World/dome").GetAttribute("inputs:texture:file")
    assert dome.GetTimeSamples() == [1001.0, 1002.0]
    # The file keeps the root layer's order, with what the edits added after it.
    world = stage.GetRootLayer().GetPrimAtPath("/World")
    assert [child.name for child in world.nameChildren] == ["cam", "chair_a", "chair_b", "dome", "added"]


async def test_export_of_an_instance_takes_the_prototype_it_refers_to(animated: RpcClient, show: Show) -> None:
    output = (show.shot / "usd" / "work" / "chair_a.usda").as_posix()
    await mutate(animated, export(output, "/World/chair_a"), key="instance")
    stage = Usd.Stage.Open(output)
    assert not stage.GetCompositionErrors()
    seen = [str(prim.GetPath()) for prim in stage.Traverse(Usd.TraverseInstanceProxies())]
    assert seen == ["/World", "/World/chair_a", "/World/chair_a/seat"]
    assert stage.GetPrimAtPath("/World/chair_a").IsInstance()
    # Flattened, the prototype is a root prim that is not itself part of the scene.
    assert [spec.name for spec in stage.GetRootLayer().rootPrims] == ["World", "Flattened_Prototype_1"]


async def test_a_killed_export_would_leave_no_version_folder(show: Show) -> None:
    """The file is written where a folder already is and moved into its version folder at the
    end: a version folder left by a worker killed while it wrote would count as published."""
    layer = Sdf.Layer.CreateAnonymous("x.usda")
    Sdf.CreatePrimInLayer(layer, "/World")
    publish = show.shot / "usd" / "publish"
    first, second = publish / "v001" / "a.usda", publish / "v001" / "b.usda"
    batch = Batch(dry_run=False)
    batch.write(layer, first, 0)
    batch.write(layer, second, 1)
    assert not publish.exists()
    waiting = sorted(path.name for path in publish.parent.iterdir() if ".tmp" in path.name)
    assert len(waiting) == 2 and all(name.startswith(".") and name.endswith(".usda") for name in waiting)
    batch.commit()
    assert sorted(path.name for path in first.parent.iterdir()) == ["a.usda", "b.usda"]
    assert not [path for path in publish.parent.iterdir() if ".tmp" in path.name]

    # A commit that fails part-way takes back the file that had reached its name.
    # and puts back the file it had replaced.
    third, blocked = publish / "v002" / "c.usda", publish / "v003" / "d.usda"
    blocked.mkdir(parents=True)  # a folder where the file should go
    work = show.shot / "usd" / "work.usda"
    work.write_text("the artist's file", encoding="utf-8")
    batch = Batch(dry_run=False)
    batch.write(layer, third, 0)
    batch.write(layer, work, 1)
    batch.write(layer, blocked, 2)
    with pytest.raises(OSError):
        batch.commit()
    batch.discard()
    assert not third.parent.exists() and blocked.is_dir()
    assert work.read_text(encoding="utf-8") == "the artist's file"
    assert sorted(path.name for path in publish.parent.iterdir()) == ["publish", "sh010.usda", "work.usda"]


# --- scene.validate ---

ALL_RULES = ["compliance", "asset_paths", "composition_arcs"]


async def test_validate_passes_a_sound_stage_and_refuses_a_rule_it_does_not_have(usd: RpcClient) -> None:
    passed = await usd.result("scene.validate", {"rules": ALL_RULES}, key="ok")
    assert passed == {"passed": True, "issues": []}
    error = await usd.error(DCC_SCENE_ERROR, "scene.validate", {"rules": ["compliance", "asset_path"]}, key="typo")
    assert error["data"] == {"detail": "UNKNOWN_RULE", "rule": "asset_path"}  # not passed (ADR-032)


async def test_each_rule_reports_its_own_ground_once(usd: RpcClient, show: Show) -> None:
    missing = (show.root / "TEST_SHOW" / "assets" / "missing.exr").as_posix()
    await mutate(
        usd,
        create("dome", "DomeLight"),
        set_param("/World/dome", "inputs:texture:file", missing),  # an asset path naming no file
        key="break",
    )
    # A reference to a file that is not there: authored by hand, since no op makes one.
    bad_ref = show.workfile.read_text(encoding="utf-8").replace("chair.usda", "nochair.usda")
    broken = show.workfile.with_name("broken.usda")
    broken.write_text(bad_ref.replace('upAxis = "Y"\n', ""), encoding="utf-8")  # and no up axis

    error = await usd.error(VALIDATION_FAILED, "scene.validate", {"rules": ["asset_paths"]}, key="v1")
    assert error["data"]["detail"] == "UNRESOLVED_ASSET_PATH"
    assert error["data"]["issues"] == [
        {
            "rule": "asset_paths",
            "severity": "error",
            "target": "/World/dome.inputs:texture:file",
            "code": "UNRESOLVED_ASSET_PATH",
            "detail": f"the asset path {missing} does not resolve to a file",
        }
    ]
    # The other two rules have nothing to say about it.
    await usd.result("scene.validate", {"rules": ["compliance", "composition_arcs"]}, key="v2")

    await usd.result("scene.open", {"workfile": broken.as_posix()}, key="open-broken")
    error = await usd.error(VALIDATION_FAILED, "scene.validate", {"rules": ALL_RULES}, key="v3")
    by_rule = {issue["rule"]: issue for issue in error["data"]["issues"]}
    assert len(error["data"]["issues"]) == 2 and set(by_rule) == {"compliance", "composition_arcs"}
    assert by_rule["compliance"]["code"] == "COMPLIANCE_FAILED" and "upAxis" in by_rule["compliance"]["detail"]
    assert by_rule["composition_arcs"]["code"] == "BROKEN_ARC" and by_rule["composition_arcs"]["target"] == "/World/Set"
    assert "nochair.usda" in by_rule["composition_arcs"]["detail"]
    assert error["data"]["detail"] == "COMPLIANCE_FAILED"  # the first issue's code, in the order asked


async def test_a_sublayer_that_does_not_load_is_reported_at_the_stage(usd: RpcClient, show: Show) -> None:
    """No prim holds a sublayer, so the issue's target is ``/``."""
    gone = show.workfile.with_name("gone.usda")
    holed = show.workfile.with_name("holed.usda")
    holed.write_text(
        ROOT_LAYER.replace('upAxis = "Y"', 'subLayers = [@./gone.usda@]\n    upAxis = "Y"'),
        encoding="utf-8",
    )
    await usd.result("scene.open", {"workfile": holed.as_posix()}, key="open-holed")
    error = await usd.error(VALIDATION_FAILED, "scene.validate", {"rules": ALL_RULES}, key="v")
    issues = error["data"]["issues"]
    assert [(issue["rule"], issue["code"], issue["target"]) for issue in issues] == [
        ("composition_arcs", "BROKEN_ARC", "/")
    ]
    assert gone.name in issues[0]["detail"]


async def test_every_sample_of_an_animated_asset_path_is_checked(animated: RpcClient, show: Show) -> None:
    error = await animated.error(VALIDATION_FAILED, "scene.validate", {"rules": ALL_RULES}, key="v")
    issues = error["data"]["issues"]
    assert [(issue["rule"], issue["target"]) for issue in issues] == [
        ("asset_paths", "/World/dome.inputs:texture:file")
    ]
    assert "sky.1002.exr" in issues[0]["detail"]  # the first sample's file is there
    (show.root / "TEST_SHOW" / "assets" / "sky.1002.exr").write_bytes(b"exr")
    await animated.result("scene.validate", {"rules": ALL_RULES}, key="v2")


async def test_a_failed_validation_is_undone_by_a_rollback(usd: RpcClient, show: Show) -> None:
    """Phase 2's acceptance in small: stage, validate, and roll back when a broken asset path
    fails the validation."""
    staged = await mutate(
        usd, {"op": "add_sublayer", "layer_uri": show.layout.as_posix(), "position": "strongest"}, key="stage"
    )
    await usd.result("scene.validate", {"rules": ALL_RULES}, key="v-ok")
    missing = (show.shot / "layout" / "textures" / "missing.exr").as_posix()
    injected = await mutate(
        usd, create("dome", "DomeLight", **{"inputs:texture:file": missing}), key="inject"
    )
    error = await usd.error(VALIDATION_FAILED, "scene.validate", {"rules": ALL_RULES}, key="v-bad")
    assert error["data"]["detail"] == "UNRESOLVED_ASSET_PATH"

    # The checkpoint a mutation answers is the stage before it.
    rolled = await usd.result(
        "scene.checkpoint", {"action": "rollback", "checkpoint_ref": injected["checkpoint_ref"]}, key="rb"
    )
    assert rolled["restored"] is True
    now = await prims(usd)
    assert "/World/dome" not in now and "/World/Layout/box" in now  # the staged layer stays
    await usd.result("scene.validate", {"rules": ALL_RULES}, key="v-again")
    # And to the one before the staging: the sublayer goes too.
    await usd.result(
        "scene.checkpoint", {"action": "rollback", "checkpoint_ref": staged["checkpoint_ref"]}, key="rb2"
    )
    assert "/World/Layout" not in await prims(usd)
    assert (await usd.result("scene.inspect", {"target": "/"}, key="clean"))["dirty"] is False


async def test_a_version_staged_under_an_older_one_is_hidden_from_validation(
    usd: RpcClient, show: Show
) -> None:
    """Why the layout recipe never leaves a newer version of a layout under an older one
    (it replaces the older one, ADR-038, or stages the first as the strongest sublayer). Two
    versions of one layout say something of the same prim, and validation reads the stage as
    composed: under the older version the newer one's broken path is never seen."""
    texture = show.shot / "layout" / "textures" / "planks.png"
    texture.parent.mkdir(parents=True)
    texture.write_bytes(b"png")

    def version(name: str, file: Path) -> str:
        path = show.shot / "layout" / "publish" / name / "sh010_layout.usda"
        path.parent.mkdir(parents=True)
        path.write_text(
            '#usda 1.0\n\nover "World"\n{\n    def DomeLight "dome"\n    {\n'
            f"        asset inputs:texture:file = @{file.as_posix()}@\n    }}\n}}\n",
            encoding="utf-8",
        )
        return path.as_posix()

    older = version("v010", texture)
    newer = version("v011", texture.with_name("gone.png"))
    rules = {"rules": ["composition_arcs", "asset_paths"]}
    await mutate(usd, {"op": "add_sublayer", "layer_uri": older, "position": "weakest"}, key="older")
    await usd.result("scene.validate", rules, key="v-older")

    under = await mutate(usd, {"op": "add_sublayer", "layer_uri": newer, "position": "weakest"}, key="under")
    await usd.result("scene.validate", rules, key="v-hidden")  # passes: the older path wins

    await usd.result(
        "scene.checkpoint", {"action": "rollback", "checkpoint_ref": under["checkpoint_ref"]}, key="rb"
    )
    await mutate(usd, {"op": "add_sublayer", "layer_uri": newer, "position": "strongest"}, key="over")
    error = await usd.error(VALIDATION_FAILED, "scene.validate", rules, key="v-seen")
    assert error["data"]["detail"] == "UNRESOLVED_ASSET_PATH"
    assert "gone.png" in error["data"]["issues"][0]["detail"]


async def test_the_context_read_of_a_stage_with_many_edits_is_far_inside_its_timeout(
    usd: RpcClient,
) -> None:
    """ADR-034: the read follows every mutation, so it must stay small beside its timeout. It
    grows with the staged edits (every inspect compares them with the opened stage): measured
    at 44 to 78 ms with these 10,000 prims."""
    for batch in range(10):
        await mutate(usd, *[create(f"p{batch}_{n}") for n in range(1000)], key=f"crowd{batch}")
    started = time.perf_counter()
    result = await usd.result(
        "scene.inspect", {"target": "/", "fields": ["dcc_context"], "limit": 1}, key="ctx"
    )
    took = time.perf_counter() - started
    assert len(result["items"][0]["dcc_context"]["dirty_prims"]) > 0
    assert took < CONTEXT_READ_BUDGET_S, took


# --- scene.checkpoint ---


async def test_checkpoints_roll_back_the_edits_and_their_idempotency_keys(usd: RpcClient) -> None:
    first = await mutate(usd, create("a"), key="a")  # auto checkpoint 1: before a
    assert first["checkpoint_ref"] == "chk_usd_sh010_000001"
    made = await usd.result("scene.checkpoint", {"action": "create"}, key="c")  # 2: with a
    await mutate(usd, create("b"), key="b")  # 3: before b
    replay = await usd.error(IDEMPOTENCY_HIT, "scene.mutate", {"ops": [create("a")]}, key="a")
    assert replay["data"]["cached_result"] == first
    listed = await usd.result("scene.checkpoint", {"action": "list"}, key="list")
    assert [item["checkpoint_ref"] for item in listed["checkpoints"]] == [
        "chk_usd_sh010_000001",
        made["checkpoint_ref"],
        "chk_usd_sh010_000003",
    ]

    rolled = await usd.result(
        "scene.checkpoint", {"action": "rollback", "checkpoint_ref": made["checkpoint_ref"]}, key="rb"
    )
    assert rolled["checkpoint_ref"] == made["checkpoint_ref"] and rolled["restored"] is True
    now = await prims(usd)
    assert "/World/a" in now and "/World/b" not in now
    await usd.error(IDEMPOTENCY_HIT, "scene.mutate", {"ops": [create("a")]}, key="a")  # still held
    await mutate(usd, create("b"), key="b")  # undone, so it applies again
    error = await usd.error(
        ROLLBACK_FAILED, "scene.checkpoint", {"action": "rollback", "checkpoint_ref": "chk_usd_sh010_000003"}, key="rb3"
    )
    assert error["data"]["detail"] == "CHECKPOINT_NOT_FOUND"  # dropped with what it followed


async def test_a_respawned_worker_restores_the_checkpoint_it_is_named(
    start_usd: Callable[..., Any], show: Show
) -> None:
    workfile = show.workfile.as_posix()
    first = await start_usd()
    await first.result("scene.open", {"workfile": workfile}, key="open")
    await mutate(
        first,
        create("a"),
        {"op": "add_sublayer", "layer_uri": show.layout.as_posix(), "position": "strongest"},
        key="a",
    )
    made = await first.result("scene.checkpoint", {"action": "create"}, key="c")
    await mutate(first, create("b"), key="b")
    listed = await first.result("scene.checkpoint", {"action": "list"}, key="list")
    stored = json.loads((show.scratch / CHECKPOINT_FILE).read_text(encoding="utf-8"))
    assert len(stored["checkpoints"]) == 3

    # A new process with the same scratch dir: the edits are gone, the checkpoints are not.
    second = await start_usd()
    # The checkpoints are the file's, however the request spells its path.
    spelt = (show.workfile.parent / ".." / "usd" / "sh010.usda").as_posix()
    opened = await second.result("scene.open", {"workfile": spelt}, key="respelt")
    assert opened["active_checkpoint_ref"] == listed["checkpoints"][-1]["checkpoint_ref"]
    opened = await second.result("scene.open", {"workfile": workfile}, key="open")
    assert opened["active_checkpoint_ref"] == listed["checkpoints"][-1]["checkpoint_ref"]
    assert "/World/a" not in await prims(second)
    assert await second.result("scene.checkpoint", {"action": "list"}, key="list") == listed
    await second.result(
        "scene.checkpoint", {"action": "rollback", "checkpoint_ref": made["checkpoint_ref"]}, key="rb"
    )
    now = await prims(second)
    assert "/World/a" in now and "/World/Layout/box" in now and "/World/b" not in now
    await second.error(IDEMPOTENCY_HIT, "scene.mutate", {"ops": [create("a")]}, key="a")
    after = await mutate(second, create("b"), key="b")
    assert after["checkpoint_ref"] not in {item["checkpoint_ref"] for item in listed["checkpoints"]}


@pytest.mark.parametrize(
    "snapshot",
    [
        {"edit_layer": "not a layer", "sublayers": []},
        {"edit_layer": "#usda 1.0\n", "sublayers": [5]},
        {"edit_layer": "#usda 1.0\n"},
        {"edit_layer": "#usda 1.0\n", "sublayers": ["/a.usda"], "sublayer_offsets": []},
        {"edit_layer": "#usda 1.0\n", "sublayers": ["/a.usda"], "sublayer_offsets": [[0, "1"]]},
        # An integer no float holds (Copilot on #49): read as corrupt, not a crash at start.
        {"edit_layer": "#usda 1.0\n", "sublayers": ["/a.usda"], "sublayer_offsets": [[10**400, 1]]},
        {"edit_layer": "#usda 1.0\n", "sublayers": [], "more": 1},
        [],
    ],
)
async def test_a_checkpoint_file_whose_snapshot_could_not_be_restored_is_not_used(
    start_usd: Callable[..., Any], show: Show, snapshot: Any
) -> None:
    show.scratch.mkdir(parents=True)
    document = {
        "workfile": show.workfile.as_posix(),
        "count": 1,
        "checkpoints": [
            {"ref": "chk_usd_sh010_000001", "created_at": "2026-12-09T10:00:00Z", "snapshot": snapshot, "results": []}
        ],
    }
    (show.scratch / CHECKPOINT_FILE).write_text(json.dumps(document), encoding="utf-8")
    client = await start_usd()
    opened = await client.result("scene.open", {"workfile": show.workfile.as_posix()}, key="open")
    assert opened["active_checkpoint_ref"] is None
    error = await client.error(
        ROLLBACK_FAILED, "scene.checkpoint", {"action": "rollback", "checkpoint_ref": "chk_usd_sh010_000001"}, key="rb"
    )
    assert error["data"]["detail"] == "CHECKPOINT_NOT_FOUND"


# --- the process ---


def test_the_command_serves_usd_only(capsys: pytest.CaptureFixture[str], tmp_path: Path) -> None:
    with pytest.raises(SystemExit) as exit_info:
        main(["--socket", str(tmp_path / "s"), "--dcc", "blender", "--shot", "sh010", "--scratch-dir", str(tmp_path)])
    assert exit_info.value.code == 2 and "--dcc must be usd" in capsys.readouterr().err


async def test_the_worker_runs_as_a_process_and_opens_its_workfile(show: Show) -> None:
    token = secrets.token_urlsafe(24)
    command = [sys.executable, "-m", "vfx_usd_worker", "--tcp-port", "0", "--dcc", "usd", "--shot", "sh010"]
    command += ["--scratch-dir", str(show.scratch), "--allowed-root", str(show.root)]
    command += ["--workfile", show.workfile.as_posix()]
    process = subprocess.Popen(command, env=token_env(token), stderr=subprocess.PIPE)
    try:
        endpoint = await asyncio.wait_for(asyncio.to_thread(listening_endpoint, process), 120)
        client = await RpcClient.connect(endpoint, token)
        try:
            ping = await client.result("worker.ping", key="ping")
            assert ping["status"] == "warm" and ping["pid"] > 0
            assert "/World/Set/seat" in await prims(client)  # --workfile was opened at startup
        finally:
            await client.close()
        assert not client.contract_violations
    finally:
        process.terminate()
        process.wait(timeout=10)
        if process.stderr is not None:
            process.stderr.close()
