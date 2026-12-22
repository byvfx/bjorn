"""Acceptance criteria 2 to 4, over the wire against the mock worker: scene.open, idempotent
replay (-32006), the single-mutation lock (-32005), the injectable faults (-32002, -32003,
-32007) and checkpoint rollback. conftest.py's client also checks every message the sidecar
sends against the JSON Schema and the pydantic models."""

from __future__ import annotations

import asyncio
import json
import os
from collections.abc import Callable
from typing import Any
from uuid import UUID

import pytest
from conftest import WORKFILE, RpcClient
from pydantic import TypeAdapter, ValidationError
from vfx_sidecar_common import ErrorCode, RpcError
from vfx_sidecar_common.server import _params_errors

DCC_SCENE_ERROR = -32001
VALIDATION_FAILED = -32002
COOK_TIMEOUT = -32003
ROLLBACK_FAILED = -32004
BUSY_LOCKED = -32005
IDEMPOTENCY_HIT = -32006
VRAM_OOM = -32007

ROP = {"op": "create_node", "parent": "/out", "node_type": "karma", "name": "karma_fx"}
COOK = {"op": "cook_or_render", "target": "/out/karma_fx", "frame_range": [1001, 1120]}
QUEUE = {"op": "queue_workflow", "workflow_uri": "/shows/TEST_SHOW/comfy/upscale.api.json"}


def node(name: str) -> dict[str, Any]:
    return {"op": "create_node", "parent": "/obj", "node_type": "null", "name": name}


async def scene(client: RpcClient) -> dict[str, dict[str, Any]]:
    """Everything in the scene, by path."""
    result = await client.result("scene.inspect", {"target": "/"}, key="inspect")
    return {item["path"]: item for item in result["items"]}


async def paths(client: RpcClient) -> list[str]:
    return sorted(await scene(client))


# --- scene.open ---


async def test_scene_open_initializes_the_session(start_sidecar: Callable[..., Any]) -> None:
    client = await (await start_sidecar()).connect()
    result = await client.result("scene.open", {"workfile": WORKFILE}, key="open")
    assert result == {
        "workfile": WORKFILE,
        "loaded": True,
        "dcc": "mock",
        "active_checkpoint_ref": None,
    }
    inspected = await client.result("scene.inspect", {"target": "/"}, key="inspect")
    assert inspected["workfile"] == WORKFILE
    assert inspected["dirty"] is False
    assert [item["path"] for item in inspected["items"]] == ["/"]


async def test_scene_methods_need_an_open_scene(start_sidecar: Callable[..., Any]) -> None:
    client = await (await start_sidecar()).connect()
    for method, params in [
        ("scene.inspect", {"target": "/"}),
        ("scene.mutate", {"ops": [node("a")]}),
        ("scene.validate", {"rules": ["expected_aovs"]}),
        ("scene.checkpoint", {"action": "list"}),
    ]:
        error = await client.error(DCC_SCENE_ERROR, method, params, key=f"early:{method}")
        assert error == {
            "code": DCC_SCENE_ERROR,
            "message": "DCC_SCENE_ERROR",
            "data": {"detail": "NO_SCENE_OPEN"},
        }


async def test_reopening_reloads_the_scene_and_keeps_its_checkpoints(client: RpcClient) -> None:
    first = await client.result("scene.mutate", {"ops": [node("a")]}, key="m1")
    reopened = await client.result("scene.open", {"workfile": WORKFILE}, key="open")
    assert reopened["active_checkpoint_ref"] == first["checkpoint_ref"]
    assert await paths(client) == ["/"]
    reset = await client.result(
        "scene.open", {"workfile": WORKFILE, "reset_checkpoints": True}, key="open"
    )
    assert reset["active_checkpoint_ref"] is None


async def test_read_only_scene_refuses_mutation(start_sidecar: Callable[..., Any]) -> None:
    client = await (await start_sidecar()).connect()
    await client.result("scene.open", {"workfile": WORKFILE, "read_only": True}, key="open")
    error = await client.error(DCC_SCENE_ERROR, "scene.mutate", {"ops": [node("a")]}, key="m1")
    assert error["data"]["detail"] == "READ_ONLY"
    assert await paths(client) == ["/"]


# --- scene.mutate and scene.inspect ---


async def test_all_ten_ops_apply_in_one_batch(client: RpcClient) -> None:
    ops = [
        {"op": "create_node", "parent": "/", "node_type": "Read", "name": "Read_FX_Smoke"},
        {"op": "create_node", "parent": "/", "node_type": "Merge2", "name": "Merge1"},
        {"op": "create_node", "parent": "/obj/geo1", "node_type": "null", "name": "temp_null"},
        {**ROP, "params": {"aovs": ["rgba", "Z"]}},
        {
            "op": "set_param",
            "target": "Read_FX_Smoke",
            "param": "file",
            "value": "/plates/fx_v014.exr",
        },
        {"op": "connect", "from": "Read_FX_Smoke", "from_output": 0, "to": "Merge1", "to_input": 1},
        {"op": "delete_node", "target": "/obj/geo1/temp_null"},
        {"op": "add_sublayer", "layer_uri": "/usd/layout_v004.usd", "position": "strongest"},
        {"op": "replace_sublayer", "layer_uri": "/usd/layout_v004.usd", "with_layer_uri": "/usd/layout_v005.usd"},
        {"op": "export", "target": "/out/karma_fx", "output_uri": "/usd/fx_v001.usd"},
        COOK,
        {
            **QUEUE,
            "patches": [{"node_id": "3", "input": "seed", "value": 847291}],
            "input_plates": {"plate_a": "/plates/in.exr"},
        },
        {"op": "free_vram", "unload_models": True, "free_memory": True},
    ]
    result = await client.result("scene.mutate", {"ops": ops}, key="ten")
    assert result["applied_ops"] == len(ops)
    assert result["checkpoint_ref"] == "chk_mock_sh010_000001"
    assert result["diff_summary"] == (
        "create_node x4, set_param x1, connect x1, delete_node x1, add_sublayer x1, "
        "replace_sublayer x1, export x1, cook_or_render x1, queue_workflow x1, free_vram x1"
    )
    assert result["outputs"] == [
        {"op_index": 9, "op": "export", "artifact_uri": "/usd/fx_v001.usd"},
        {
            "op_index": 10,
            "op": "cook_or_render",
            "target": "/out/karma_fx",
            "frame_range": [1001, 1120],
            "preview": False,
        },
        {
            "op_index": 11,
            "op": "queue_workflow",
            "prompt_id": "mock_prompt_000001",
            "workflow_uri": QUEUE["workflow_uri"],
        },
    ]
    items = await scene(client)
    assert sorted(items) == ["/", "/out/karma_fx", "Merge1", "Read_FX_Smoke"]
    assert items["Read_FX_Smoke"]["params"] == {"file": "/plates/fx_v014.exr"}
    assert items["Merge1"]["inputs"] == {"1": {"from": "Read_FX_Smoke", "from_output": 0}}
    assert items["/"]["sublayers"] == ["/usd/layout_v005.usd"]
    assert items["/"]["workflows"][0]["patches"] == [
        {"node_id": "3", "input": "seed", "value": 847291}
    ]


async def test_a_preview_render_answers_where_its_preview_is(client: RpcClient) -> None:
    """As the Nuke worker's slapcomp does (6.13): `preview_uri`, and no `artifact_uri`. The
    host reads it for the approval request of a call it holds later in the same event."""
    preview = {**COOK, "preview": True}
    first = await client.result("scene.mutate", {"ops": [ROP, preview, preview]}, key="p1")
    files = [output["preview_uri"] for output in first["outputs"]]
    assert [file.rsplit("/", 2)[1:] for file in files] == [
        ["previews", "karma_fx_0001.mov"],
        ["previews", "karma_fx_0002.mov"],
    ]
    assert all("artifact_uri" not in output for output in first["outputs"])
    # A dry run renders nothing, and a render that is not a preview has no preview to name.
    tried = await client.result("scene.mutate", {"ops": [preview], "dry_run": True}, key="p2")
    assert tried["outputs"] == []
    final = await client.result("scene.mutate", {"ops": [COOK, preview]}, key="p3")
    assert "preview_uri" not in final["outputs"][0]
    assert final["outputs"][1]["preview_uri"].endswith("/previews/karma_fx_0003.mov")


async def test_replace_sublayer_keeps_the_place_in_the_stack(client: RpcClient) -> None:
    """ADR-038: one layer where another was, as strong as that one was."""
    def add(uri: str, position: str) -> dict[str, Any]:
        return {"op": "add_sublayer", "layer_uri": uri, "position": position}

    def replace(uri: str, with_uri: str) -> dict[str, Any]:
        return {"op": "replace_sublayer", "layer_uri": uri, "with_layer_uri": with_uri}

    await client.result(
        "scene.mutate",
        {"ops": [add("/usd/layout_v001.usd", "weakest"), add("/usd/light_v001.usd", "strongest"), add("/usd/set.usd", "weakest")]},
        key="stage",
    )
    replaced = await client.result(
        "scene.mutate", {"ops": [replace("/usd/layout_v001.usd", "/usd/layout_v002.usd")]}, key="replace"
    )
    assert replaced["diff_summary"] == "replace_sublayer x1"
    stack = ["/usd/light_v001.usd", "/usd/layout_v002.usd", "/usd/set.usd"]
    assert (await scene(client))["/"]["sublayers"] == stack

    for op, data in (
        (replace("/usd/layout_v001.usd", "/usd/layout_v003.usd"), {"detail": "SUBLAYER_NOT_FOUND", "target": "/usd/layout_v001.usd"}),
        (replace("/usd/layout_v002.usd", "/usd/set.usd"), {"detail": "SUBLAYER_EXISTS", "target": "/usd/set.usd"}),
        (replace("/usd/layout_v002.usd", "/usd/layout_v002.usd"), {"detail": "SUBLAYER_EXISTS", "target": "/usd/layout_v002.usd"}),
    ):
        error = await client.error(DCC_SCENE_ERROR, "scene.mutate", {"ops": [op]}, key="refused")
        assert error["data"] == {**data, "op_index": 0}
    assert (await scene(client))["/"]["sublayers"] == stack

    await client.result(
        "scene.checkpoint", {"action": "rollback", "checkpoint_ref": replaced["checkpoint_ref"]}, key="rb"
    )
    assert (await scene(client))["/"]["sublayers"] == ["/usd/light_v001.usd", "/usd/layout_v001.usd", "/usd/set.usd"]


async def test_a_failed_batch_applies_nothing(client: RpcClient) -> None:
    ops = [node("a"), {"op": "set_param", "target": "/obj/missing", "param": "tx", "value": 1}]
    error = await client.error(DCC_SCENE_ERROR, "scene.mutate", {"ops": ops}, key="atomic")
    assert error["data"] == {"detail": "NODE_NOT_FOUND", "target": "/obj/missing", "op_index": 1}
    assert await paths(client) == ["/"]
    listed = await client.result("scene.checkpoint", {"action": "list"}, key="list")
    assert listed["checkpoints"] == []


async def test_dry_run_applies_nothing_and_is_not_cached(client: RpcClient) -> None:
    dry = await client.result("scene.mutate", {"ops": [node("a")], "dry_run": True}, key="dry")
    assert dry == {
        "applied_ops": 0,
        "checkpoint_ref": None,
        "diff_summary": "dry run: create_node x1",
        "outputs": [],
    }
    assert await paths(client) == ["/"]
    real = await client.result("scene.mutate", {"ops": [node("a")]}, key="dry")
    assert real["applied_ops"] == 1
    assert await paths(client) == ["/", "/obj/a"]


async def test_no_mutation_without_a_checkpoint_behind_it(client: RpcClient) -> None:
    """Section 1: every mutation is backed by a rollback checkpoint."""
    params = {"ops": [node("a")], "auto_checkpoint": False}
    error = await client.error(DCC_SCENE_ERROR, "scene.mutate", params, key="bare")
    assert error["data"]["detail"] == "CHECKPOINT_REQUIRED"
    created = await client.result("scene.checkpoint", {"action": "create"}, key="cp")
    result = await client.result("scene.mutate", params, key="bare")
    assert result["checkpoint_ref"] == created["checkpoint_ref"]


async def test_inspect_is_bounded(client: RpcClient) -> None:
    ops = [node(f"n{i:02d}") for i in range(12)] + [
        {"op": "create_node", "parent": "/obj/n00", "node_type": "light", "name": "key"}
    ]
    await client.result("scene.mutate", {"ops": ops}, key="many")
    limited = await client.result("scene.inspect", {"target": "/obj", "limit": 5}, key="i")
    assert (limited["truncated"], limited["total_matched"], len(limited["items"])) == (True, 13, 5)
    assert limited["dirty"] is True
    shallow = await client.result("scene.inspect", {"target": "/obj", "depth": 1}, key="i")
    assert shallow["total_matched"] == 12
    queried = await client.result(
        "scene.inspect", {"target": "/", "query": "light", "fields": ["node_type"]}, key="i"
    )
    assert queried["items"] == [{"path": "/obj/n00/key", "node_type": "light"}]
    error = await client.error(DCC_SCENE_ERROR, "scene.inspect", {"target": "/nowhere"}, key="i")
    assert error["data"] == {"detail": "NODE_NOT_FOUND", "target": "/nowhere"}


# --- criterion 2: idempotent replay ---


async def test_replaying_a_mutation_hits_32006_without_applying_it_again(
    client: RpcClient,
) -> None:
    first = await client.result("scene.mutate", {"ops": [QUEUE]}, key="sh010:comp:queue_v001")
    response = await client.call("scene.mutate", {"ops": [QUEUE]}, key="sh010:comp:queue_v001")

    # ADR-010: an error object only, with the first result in error.data.cached_result.
    assert set(response) == {"jsonrpc", "id", "error"}
    assert "result" not in response
    assert response["error"] == {
        "code": IDEMPOTENCY_HIT,
        "message": "IDEMPOTENCY_HIT",
        "data": {"idempotency_key": "sh010:comp:queue_v001", "cached_result": first},
    }
    # queue_workflow appends a workflow each time it is applied: there is still one.
    root = (await scene(client))["/"]
    assert [w["prompt_id"] for w in root["workflows"]] == ["mock_prompt_000001"]
    listed = await client.result("scene.checkpoint", {"action": "list"}, key="list")
    assert len(listed["checkpoints"]) == 1

    # A new key is a new mutation.
    await client.result("scene.mutate", {"ops": [QUEUE]}, key="sh010:comp:queue_v002")
    assert len((await scene(client))["/"]["workflows"]) == 2


async def test_a_failed_mutation_is_not_cached(client: RpcClient) -> None:
    ops = [{"op": "set_param", "target": "/obj/a", "param": "tx", "value": 1}]
    await client.error(DCC_SCENE_ERROR, "scene.mutate", {"ops": ops}, key="retry")
    await client.result("scene.mutate", {"ops": [node("a")]}, key="create")
    result = await client.result("scene.mutate", {"ops": ops}, key="retry")
    assert result["applied_ops"] == 1


async def test_checkpoint_create_is_idempotent(client: RpcClient) -> None:
    created = await client.result("scene.checkpoint", {"action": "create"}, key="cp:before_fx")
    error = await client.error(
        IDEMPOTENCY_HIT, "scene.checkpoint", {"action": "create"}, key="cp:before_fx"
    )
    assert error["data"]["cached_result"] == created
    listed = await client.result("scene.checkpoint", {"action": "list"}, key="list")
    assert [c["checkpoint_ref"] for c in listed["checkpoints"]] == [created["checkpoint_ref"]]


async def test_scene_open_forgets_what_was_applied_before_it(client: RpcClient) -> None:
    await client.result("scene.mutate", {"ops": [node("a")]}, key="m1")
    await client.result("scene.open", {"workfile": WORKFILE}, key="open")
    # The reload dropped /obj/a, so the same key must apply it again rather than hit.
    result = await client.result("scene.mutate", {"ops": [node("a")]}, key="m1")
    assert result["applied_ops"] == 1
    assert await paths(client) == ["/", "/obj/a"]


async def test_one_key_sent_to_two_methods_is_two_calls(client: RpcClient) -> None:
    await client.result("scene.mutate", {"ops": [node("a")]}, key="shared")
    # Not a replay of the mutation: the checkpoint is made, and answers as a checkpoint.
    created = await client.result("scene.checkpoint", {"action": "create"}, key="shared")
    assert created["checkpoint_ref"] and created["restored"] is False
    await client.error(IDEMPOTENCY_HIT, "scene.mutate", {"ops": [node("a")]}, key="shared")


# --- criterion 3: the single-mutation lock ---


async def test_a_second_mutation_while_one_is_in_flight_is_busy_locked(
    start_sidecar: Callable[..., Any],
) -> None:
    sidecar = await start_sidecar(step_delay_s=0.3)  # the cook holds the lock for 1.2 s
    client = await sidecar.connect()
    await client.result("scene.open", {"workfile": WORKFILE}, key="open")
    await client.result("scene.mutate", {"ops": [ROP]}, key="rop")

    cooking = client.send("scene.mutate", {"ops": [COOK, node("first")]}, key="cook")
    progress = await client.next_notification()  # the cook holds the lock from here on
    task_id = progress["params"]["task_id"]

    error = await client.error(BUSY_LOCKED, "scene.mutate", {"ops": [node("second")]}, key="m2")
    assert error == {"code": BUSY_LOCKED, "message": "BUSY_LOCKED"}
    # Every call that takes the lock is refused, whatever it is...
    await client.error(BUSY_LOCKED, "scene.open", {"workfile": WORKFILE}, key="open2")
    await client.error(BUSY_LOCKED, "scene.checkpoint", {"action": "create"}, key="cp")
    await client.error(BUSY_LOCKED, "scene.checkpoint", {"action": "rollback"}, key="rb")
    await client.error(BUSY_LOCKED, "scene.mutate", {"ops": [node("x")], "dry_run": True}, key="d")
    # ...and every read is answered.
    ping = await client.result("worker.ping", key="ping")
    assert (ping["status"], ping["active_task_id"]) == ("busy", task_id)
    assert await paths(client) == ["/", "/out/karma_fx"]
    await client.result("scene.checkpoint", {"action": "list"}, key="list")
    await client.result("scene.validate", {"rules": ["missing_frames"]}, key="v")

    assert (await asyncio.wait_for(cooking, 10))["result"]["applied_ops"] == 2
    assert await paths(client) == ["/", "/obj/first", "/out/karma_fx"]
    # The refused mutation was never applied, and its key is free to retry.
    await client.result("scene.mutate", {"ops": [node("second")]}, key="m2")
    ping = await client.result("worker.ping", key="ping")
    assert (ping["status"], ping["active_task_id"]) == ("warm", None)


async def test_a_replay_while_the_lock_is_held_is_busy_locked_too(
    start_sidecar: Callable[..., Any],
) -> None:
    sidecar = await start_sidecar(step_delay_s=0.05)
    client = await sidecar.connect()
    await client.result("scene.open", {"workfile": WORKFILE}, key="open")
    await client.result("scene.mutate", {"ops": [ROP]}, key="rop")
    cooking = client.send("scene.mutate", {"ops": [COOK]}, key="cook")
    await client.next_notification()  # the cook holds the lock from here on

    # "rop" is in the cache, but the call in flight could be one that drops it (a reload, a
    # rollback), so a replay is not answered from the cache until the lock is free.
    await client.error(BUSY_LOCKED, "scene.mutate", {"ops": [ROP]}, key="rop")
    await asyncio.wait_for(cooking, 10)
    await client.error(IDEMPOTENCY_HIT, "scene.mutate", {"ops": [ROP]}, key="rop")


async def test_concurrent_mutations_from_two_connections(
    start_sidecar: Callable[..., Any],
) -> None:
    sidecar = await start_sidecar(step_delay_s=0.05)
    setup = await sidecar.connect()
    await setup.result("scene.open", {"workfile": WORKFILE}, key="open")
    await setup.result("scene.mutate", {"ops": [ROP]}, key="rop")

    clients = [await sidecar.connect() for _ in range(4)]
    pending = [
        c.send("scene.mutate", {"ops": [COOK, node(f"from_{i}")]}, key=f"concurrent:{i}")
        for i, c in enumerate(clients)
    ]
    responses = await asyncio.wait_for(asyncio.gather(*pending), 10)
    succeeded = [r for r in responses if "result" in r]
    refused = [r for r in responses if "error" in r]
    assert len(succeeded) == 1
    assert [r["error"]["code"] for r in refused] == [BUSY_LOCKED] * 3
    assert len([p for p in await paths(setup) if p.startswith("/obj/from_")]) == 1


# --- criterion 4: injectable faults ---


async def test_fault_validation_failed_returns_32002(start_sidecar: Callable[..., Any]) -> None:
    client = await (await start_sidecar(faults=["validation_failed"])).connect()
    await client.result("scene.open", {"workfile": WORKFILE}, key="open")
    error = await client.error(
        VALIDATION_FAILED, "scene.validate", {"rules": ["expected_aovs", "missing_frames"]}, key="v"
    )
    assert (error["code"], error["message"]) == (-32002, "VALIDATION_FAILED")
    assert error["data"]["detail"] == "INJECTED_FAULT"
    assert [issue["rule"] for issue in error["data"]["issues"]] == [
        "expected_aovs",
        "missing_frames",
    ]


async def test_fault_cook_timeout_returns_32003_and_leaves_the_scene_alone(
    start_sidecar: Callable[..., Any],
) -> None:
    client = await (await start_sidecar(faults=["cook_timeout:1"])).connect()
    await client.result("scene.open", {"workfile": WORKFILE}, key="open")
    await client.result("scene.mutate", {"ops": [ROP]}, key="rop")

    ops = [node("before_cook"), COOK]
    error = await client.error(
        COOK_TIMEOUT, "scene.mutate", {"ops": ops}, key="cook", timeout_ms=150
    )
    assert error == {"code": -32003, "message": "COOK_TIMEOUT", "data": {"timeout_ms": 150}}
    # Nothing of the batch stayed, the lock is free, and the key was not burned.
    assert await paths(client) == ["/", "/out/karma_fx"]
    assert (await client.result("worker.ping", key="ping"))["status"] == "warm"
    retried = await client.result("scene.mutate", {"ops": ops}, key="cook", timeout_ms=5000)
    assert retried["applied_ops"] == 2


async def test_fault_vram_oom_returns_32007(start_sidecar: Callable[..., Any]) -> None:
    client = await (await start_sidecar(faults=["vram_oom:2"])).connect()
    await client.result("scene.open", {"workfile": WORKFILE}, key="open")
    await client.result("scene.mutate", {"ops": [ROP]}, key="rop")

    error = await client.error(VRAM_OOM, "scene.mutate", {"ops": [QUEUE]}, key="gen")
    assert error == {"code": -32007, "message": "VRAM_OOM", "data": {"detail": "INJECTED_FAULT"}}
    await client.error(VRAM_OOM, "scene.mutate", {"ops": [COOK]}, key="cook")
    assert (await scene(client))["/"]["workflows"] == []
    # The fault was armed for two firings: the retry goes through.
    assert (await client.result("scene.mutate", {"ops": [QUEUE]}, key="gen"))["applied_ops"] == 1


async def test_faults_do_not_fire_on_a_dry_run(start_sidecar: Callable[..., Any]) -> None:
    client = await (await start_sidecar(faults=["vram_oom", "cook_timeout"])).connect()
    await client.result("scene.open", {"workfile": WORKFILE}, key="open")
    result = await client.result("scene.mutate", {"ops": [ROP, COOK], "dry_run": True}, key="dry")
    assert result["diff_summary"] == "dry run: create_node x1, cook_or_render x1"


async def test_expected_aovs_rule_reports_missing_aov(client: RpcClient) -> None:
    await client.result("scene.mutate", {"ops": [{**ROP, "params": {"aovs": ["rgba"]}}]}, key="rop")
    params = {"rules": ["expected_aovs"], "expected": {"expected_aovs": ["rgba", "crypto_object"]}}
    error = await client.error(VALIDATION_FAILED, "scene.validate", params, key="v")
    assert error["data"]["detail"] == "MISSING_AOV"
    assert error["data"]["issues"] == [
        {
            "rule": "expected_aovs",
            "severity": "error",
            "target": WORKFILE,
            "code": "MISSING_AOV",
            "detail": "no node writes the AOV crypto_object",
        }
    ]
    fix = {"op": "set_param", "target": "/out/karma_fx", "param": "aovs"}
    await client.result(
        "scene.mutate", {"ops": [{**fix, "value": ["rgba", "crypto_object"]}]}, key="fix"
    )
    assert await client.result("scene.validate", params, key="v") == {"passed": True, "issues": []}


# --- criterion 4: checkpoint and rollback ---


async def test_rollback_restores_the_prior_state(client: RpcClient) -> None:
    await client.result("scene.mutate", {"ops": [node("a")]}, key="m1")
    checkpoint = await client.result("scene.checkpoint", {"action": "create"}, key="cp")
    before = await scene(client)

    ops = [
        node("b"),
        {"op": "set_param", "target": "/obj/a", "param": "tx", "value": 5},
        {"op": "delete_node", "target": "/obj/a"},
        {"op": "add_sublayer", "layer_uri": "/usd/broken.usd", "position": "weakest"},
        QUEUE,
    ]
    await client.result("scene.mutate", {"ops": ops}, key="m2")
    await client.result("scene.mutate", {"ops": [node("c")]}, key="m3")
    assert await scene(client) != before

    restored = await client.result(
        "scene.checkpoint",
        {"action": "rollback", "checkpoint_ref": checkpoint["checkpoint_ref"]},
        key="rollback",
    )
    assert restored == {
        "checkpoint_ref": checkpoint["checkpoint_ref"],
        "restored": True,
        "workfile": WORKFILE,
    }
    assert await scene(client) == before
    # The checkpoints taken after it went with the state they belonged to.
    listed = await client.result("scene.checkpoint", {"action": "list"}, key="list")
    assert listed["checkpoint_ref"] == checkpoint["checkpoint_ref"]
    assert listed["checkpoints"][-1]["checkpoint_ref"] == checkpoint["checkpoint_ref"]
    assert listed["checkpoints"][-1]["verified"] is True


async def test_rollback_to_the_auto_checkpoint_of_a_mutation(client: RpcClient) -> None:
    await client.result("scene.mutate", {"ops": [node("a")]}, key="m1")
    second = await client.result("scene.mutate", {"ops": [node("b")]}, key="m2")
    # With no checkpoint_ref the newest one is used: the state just before m2.
    restored = await client.result("scene.checkpoint", {"action": "rollback"}, key="rollback")
    assert restored["checkpoint_ref"] == second["checkpoint_ref"]
    assert await paths(client) == ["/", "/obj/a"]


async def test_rollback_makes_the_undone_keys_replayable(client: RpcClient) -> None:
    await client.result("scene.mutate", {"ops": [node("kept")]}, key="kept")
    checkpoint = await client.result("scene.checkpoint", {"action": "create"}, key="cp")
    await client.result("scene.mutate", {"ops": [node("undone")]}, key="undone")
    await client.result(
        "scene.checkpoint",
        {"action": "rollback", "checkpoint_ref": checkpoint["checkpoint_ref"]},
        key="rollback",
    )
    # What the rollback undid is applied again when replayed, not answered from the cache...
    replayed = await client.result("scene.mutate", {"ops": [node("undone")]}, key="undone")
    assert replayed["applied_ops"] == 1
    assert await paths(client) == ["/", "/obj/kept", "/obj/undone"]
    # ...while what it kept still hits.
    await client.error(IDEMPOTENCY_HIT, "scene.mutate", {"ops": [node("kept")]}, key="kept")
    await client.error(IDEMPOTENCY_HIT, "scene.checkpoint", {"action": "create"}, key="cp")


async def test_rollback_after_a_reload_brings_the_checkpoints_keys_back(
    client: RpcClient,
) -> None:
    await client.result("scene.mutate", {"ops": [QUEUE]}, key="queued")
    checkpoint = await client.result("scene.checkpoint", {"action": "create"}, key="cp")
    await client.result("scene.mutate", {"ops": [node("later")]}, key="later")
    # A reload (what a host does after a respawn), then back to the checkpoint.
    await client.result("scene.open", {"workfile": WORKFILE}, key="open")
    await client.result(
        "scene.checkpoint",
        {"action": "rollback", "checkpoint_ref": checkpoint["checkpoint_ref"]},
        key="rollback",
    )
    # The restored scene holds the queued workflow, so its key hits: it is not queued twice.
    await client.error(IDEMPOTENCY_HIT, "scene.mutate", {"ops": [QUEUE]}, key="queued")
    assert len((await scene(client))["/"]["workflows"]) == 1
    # What came after the checkpoint is not in the scene, and is applied when replayed.
    replayed = await client.result("scene.mutate", {"ops": [node("later")]}, key="later")
    assert replayed["applied_ops"] == 1
    assert await paths(client) == ["/", "/obj/later"]


async def test_rollback_after_a_reload_keeps_the_checkpoints_own_key(client: RpcClient) -> None:
    checkpoint = await client.result("scene.checkpoint", {"action": "create"}, key="cp")
    await client.result("scene.open", {"workfile": WORKFILE}, key="open")
    await client.result(
        "scene.checkpoint",
        {"action": "rollback", "checkpoint_ref": checkpoint["checkpoint_ref"]},
        key="rollback",
    )
    # The create is part of the state that was restored: replaying it makes no second one.
    error = await client.error(IDEMPOTENCY_HIT, "scene.checkpoint", {"action": "create"}, key="cp")
    assert error["data"]["cached_result"]["checkpoint_ref"] == checkpoint["checkpoint_ref"]
    listed = await client.result("scene.checkpoint", {"action": "list"}, key="list")
    assert [c["checkpoint_ref"] for c in listed["checkpoints"]] == [checkpoint["checkpoint_ref"]]


async def test_delete_node_takes_what_is_under_it(client: RpcClient) -> None:
    child = {"op": "create_node", "parent": "/obj/geo", "node_type": "null", "name": "child"}
    wire = {
        "op": "connect",
        "from": "/obj/geo/child",
        "from_output": 0,
        "to": "/obj/other",
        "to_input": 0,
    }
    ops = [node("geo"), child, node("geometry"), node("other"), wire]
    await client.result("scene.mutate", {"ops": ops}, key="build")
    delete = {"op": "delete_node", "target": "/obj/geo"}
    await client.result("scene.mutate", {"ops": [delete]}, key="delete")
    state = await scene(client)
    # /obj/geometry only shares a prefix with /obj/geo: it stays.
    assert sorted(state) == ["/", "/obj/geometry", "/obj/other"]
    assert state["/obj/other"]["inputs"] == {}


async def test_rollback_to_an_unknown_checkpoint_is_32004(client: RpcClient) -> None:
    await client.result("scene.mutate", {"ops": [node("a")]}, key="m1")
    error = await client.error(
        ROLLBACK_FAILED,
        "scene.checkpoint",
        {"action": "rollback", "checkpoint_ref": "chk_missing"},
        key="rollback",
    )
    assert error == {
        "code": -32004,
        "message": "ROLLBACK_FAILED",
        "data": {"detail": "CHECKPOINT_NOT_FOUND", "checkpoint_ref": "chk_missing"},
    }
    assert await paths(client) == ["/", "/obj/a"]


async def test_the_checkpoint_stack_is_capped_at_ten(client: RpcClient) -> None:
    for i in range(12):
        await client.result("scene.mutate", {"ops": [node(f"n{i:02d}")]}, key=f"m{i}")
    listed = await client.result("scene.checkpoint", {"action": "list"}, key="list")
    refs = [c["checkpoint_ref"] for c in listed["checkpoints"]]
    assert refs == [f"chk_mock_sh010_{n:06d}" for n in range(3, 13)]


# --- worker.ping, worker.cancel, worker.progress ---


async def test_ping_reports_health(client: RpcClient) -> None:
    ping = await client.result("worker.ping", key="ping")
    assert ping == {
        "status": "warm",
        "version": "0.0.0",
        "pid": os.getpid(),
        "active_task_id": None,
    }


async def test_a_cook_streams_progress(client: RpcClient) -> None:
    await client.result("scene.mutate", {"ops": [ROP]}, key="rop")
    await client.result("scene.mutate", {"ops": [COOK]}, key="cook")
    progress = [(await client.next_notification())["params"] for _ in range(4)]
    assert [p["percent"] for p in progress] == [25, 50, 75, 100]
    assert [p["frame_or_step"] for p in progress] == [1, 2, 3, 4]
    assert len({p["task_id"] for p in progress}) == 1
    assert progress[0]["message"] == "cook /out/karma_fx 1/4"
    assert client.notifications.empty()


async def test_cancel_aborts_the_task_and_restores_the_scene(
    start_sidecar: Callable[..., Any],
) -> None:
    client = await (await start_sidecar(faults=["cook_timeout"])).connect()
    await client.result("scene.open", {"workfile": WORKFILE}, key="open")
    await client.result("scene.mutate", {"ops": [ROP]}, key="rop")

    hung = client.send(
        "scene.mutate", {"ops": [node("doomed"), COOK]}, key="cook", timeout_ms=60000
    )
    task_id = (await client.next_notification())["params"]["task_id"]

    other = await client.result("worker.cancel", {"task_id": "tsk_999999"}, key="cancel")
    assert other == {"task_id": "tsk_999999", "cancelled": False}
    cancelled = await client.result("worker.cancel", {"task_id": task_id}, key="cancel")
    assert cancelled == {"task_id": task_id, "cancelled": True}

    response = await asyncio.wait_for(hung, 10)
    assert response["error"] == {
        "code": DCC_SCENE_ERROR,
        "message": "DCC_SCENE_ERROR",
        "data": {"detail": "CANCELLED"},
    }
    assert await paths(client) == ["/", "/out/karma_fx"]
    assert (await client.result("worker.ping", key="ping"))["active_task_id"] is None


# --- JSON-RPC 2.0 itself ---


async def test_protocol_errors(client: RpcClient) -> None:
    async def reply(line: bytes) -> dict[str, Any]:
        await client.send_line(line)
        return await client.next_unsolicited()

    ping = {
        "jsonrpc": "2.0",
        "id": "p1",
        "method": "worker.ping",
        "params": {"meta": client.meta("k")},
    }

    assert await reply(b"{not json") == {
        "jsonrpc": "2.0",
        "id": None,
        "error": {"code": -32700, "message": "PARSE_ERROR"},
    }
    assert (await reply(b"[1, 2]"))["error"]["code"] == -32600
    assert (await reply(json.dumps({**ping, "jsonrpc": "1.0"}).encode()))["error"]["code"] == -32600
    assert (await reply(json.dumps({**ping, "id": None}).encode()))["id"] is None
    for bad_id in (True, 2**53, 1.5, [1]):  # an id is a string or an integer JSON can carry
        refused = await reply(json.dumps({**ping, "id": bad_id}).encode())
        assert (refused["id"], refused["error"]["code"]) == (None, -32600)
    # 1.0 is the integer 1, as it is for every validator of the contract.
    whole = await reply(json.dumps({**ping, "id": 1.0}).encode())
    assert (whole["id"], whole["result"]["status"]) == (1, "warm")
    # NaN and Infinity are not JSON, whatever Python's parser would make of them.
    for constant in (b"NaN", b"Infinity", b"-Infinity"):
        line = json.dumps({**ping, "id": "n1"}).encode().replace(b'"n1"', constant)
        assert await reply(line) == {
            "jsonrpc": "2.0",
            "id": None,
            "error": {"code": -32700, "message": "PARSE_ERROR"},
        }
    assert (await reply(json.dumps({**ping, "extra": 1}).encode()))["error"]["code"] == -32600

    unknown = await reply(json.dumps({**ping, "method": "scene.save"}).encode())
    assert unknown == {
        "jsonrpc": "2.0",
        "id": "p1",
        "error": {"code": -32601, "message": "METHOD_NOT_FOUND"},
    }

    # A notification gets no answer at all; the next request is answered as usual.
    await client.send_line(json.dumps({k: v for k, v in ping.items() if k != "id"}).encode())
    assert (await reply(json.dumps(ping).encode()))["result"]["status"] == "warm"


async def test_a_response_that_is_not_json_is_answered_as_an_internal_error(
    start_sidecar: Callable[..., Any],
) -> None:
    sidecar = await start_sidecar()
    client = await sidecar.connect()
    await client.result("scene.open", {"workfile": WORKFILE}, key="open")
    await client.result("scene.mutate", {"ops": [node("a")]}, key="create")
    # A float no JSON document can hold, in a result: sent as null, as JSON.stringify would.
    sidecar.worker._scene["nodes"]["/obj/a"]["params"]["gain"] = float("inf")
    inspected = await client.result("scene.inspect", {"target": "/obj/a"}, key="inspect")
    assert inspected["items"][0]["params"] == {"gain": None}

    # In an error's data nothing converts it: the host still gets an answer, not silence.
    async def broken(params: Any, ctx: Any) -> Any:
        raise RpcError(ErrorCode.DCC_SCENE_ERROR, "BAD_GAIN", gain=float("nan"))

    sidecar.worker.scene_validate = broken
    error = await client.error(-32603, "scene.validate", {"rules": ["gain"]}, key="validate")
    assert error == {"code": -32603, "message": "INTERNAL_ERROR"}
    # The connection is still good.
    assert (await client.result("worker.ping", key="ping"))["status"] == "warm"


async def test_invalid_params_name_the_field_and_never_echo_the_value(client: RpcClient) -> None:
    secret = client.auth_token
    assert secret
    request = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "scene.mutate",
        "params": {"meta": {**client.meta("k"), "timeout_ms": "soon"}, "ops": []},
    }
    await client.send_line(json.dumps(request).encode())
    response = await client.next_unsolicited()
    assert response["error"]["code"] == -32602
    assert {error["loc"] for error in response["error"]["data"]["errors"]} == {
        "meta.timeout_ms",
        "ops",
    }
    assert secret not in json.dumps(response)


@pytest.mark.parametrize(
    ("method", "params", "loc"),
    [
        # pydantic quotes an unknown union tag in its own message
        ("scene.mutate", {"ops": [{"op": "SECRET"}]}, "ops.0"),
        ("scene.mutate", {"ops": [{"op": "set_param", "node": "/obj/a", "parm": "SECRET"}]}, None),
        ("scene.mutate", {"ops": ["SECRET"]}, "ops.0"),
        ("scene.mutate", {"ops": [{"op": "export", "target": "/a", "format": "SECRET"}]}, None),
        ("scene.checkpoint", {"action": "SECRET"}, "action"),
        ("scene.checkpoint", {"action": "rollback", "checkpoint_ref": {"SECRET": 1}}, None),
        ("scene.inspect", {"target": "/", "depth": "SECRET"}, "depth"),
        ("scene.open", {"workfile": ["SECRET"]}, "workfile"),
        ("worker.cancel", {"task_id": ["SECRET"]}, "task_id"),
    ],
)
async def test_no_kind_of_bad_params_echoes_what_was_sent(
    client: RpcClient, method: str, params: dict[str, Any], loc: str | None
) -> None:
    secret = "test-token-that-must-not-be-echoed"
    sent = json.loads(json.dumps(params).replace("SECRET", secret))
    response = await client.call(method, sent, key="k")
    assert response["error"]["code"] == -32602
    errors = response["error"]["data"]["errors"]
    assert errors and all(error["msg"] for error in errors)
    if loc is not None:
        assert loc in {error["loc"] for error in errors}
    assert secret not in json.dumps(response)


async def test_an_unknown_op_is_answered_with_the_ops_that_exist(client: RpcClient) -> None:
    response = await client.call("scene.mutate", {"ops": [{"op": "paint"}]}, key="k")
    (error,) = response["error"]["data"]["errors"]
    assert error["loc"] == "ops.0"
    assert "'set_param'" in error["msg"] and "paint" not in error["msg"]


async def test_a_64_bit_seed_in_a_patch_is_invalid_params(client: RpcClient) -> None:
    # OQ-005: TypeScript cannot hold this seed, so no sidecar takes it from anyone.
    seed = 2**64 - 1
    patch = {"node_id": "3", "input": "seed", "value": seed}
    op = {"op": "queue_workflow", "workflow_uri": "/comfy/upscale.api.json", "patches": [patch]}
    response = await client.call("scene.mutate", {"ops": [op]}, key="k")
    assert response["error"]["code"] == -32602
    (error,) = response["error"]["data"]["errors"]
    assert error["loc"] == "ops.0.queue_workflow.patches.0.value"
    assert "2^53 - 1" in error["msg"]
    assert str(seed) not in json.dumps(response)


def test_an_error_type_that_may_quote_its_input_is_named_by_its_type() -> None:
    # pydantic's uuid_parsing message quotes the character it stopped at. No params model has
    # a UUID today; this is the fallback for every type the server does not know to be safe.
    secret = "test-token-that-must-not-be-echoed"
    with pytest.raises(ValidationError) as caught:
        TypeAdapter(dict[str, UUID]).validate_python({"id": secret}, strict=False)
    assert secret[:1] in caught.value.errors()[0]["msg"]
    assert _params_errors(caught.value) == [{"loc": "id", "msg": "uuid_parsing"}]


async def test_requests_sent_before_the_host_hangs_up_still_complete(
    start_sidecar: Callable[..., Any],
) -> None:
    sidecar = await start_sidecar(step_delay_s=0.02)
    first = await sidecar.connect()
    await first.result("scene.open", {"workfile": WORKFILE}, key="open")
    await first.result("scene.mutate", {"ops": [ROP]}, key="rop")
    first.send("scene.mutate", {"ops": [COOK, node("survivor")]}, key="cook")
    await first.next_notification()
    await first.close()  # the host goes away mid-cook

    second = await sidecar.connect()
    for _ in range(100):
        if (await second.result("worker.ping", key="ping"))["status"] == "warm":
            break
        await asyncio.sleep(0.02)
    assert "/obj/survivor" in await paths(second)
    # The host can find out what happened by replaying its key.
    await second.error(IDEMPOTENCY_HIT, "scene.mutate", {"ops": [COOK]}, key="cook")


@pytest.mark.parametrize("size", [1, 300_000])
async def test_large_params_fit_on_one_line(client: RpcClient, size: int) -> None:
    value = "x" * size
    await client.result("scene.mutate", {"ops": [node("a")]}, key="create")
    op = {"op": "set_param", "target": "/obj/a", "param": "blob", "value": value}
    await client.result("scene.mutate", {"ops": [op]}, key="blob")
    assert (await scene(client))["/obj/a"]["params"]["blob"] == value
