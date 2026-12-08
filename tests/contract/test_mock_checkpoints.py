"""The mock's checkpoints outlive its process (OQ-009): what the supervisor's respawn relies on."""

from __future__ import annotations

import json
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
from conftest import WORKFILE
from vfx_mock_worker.worker import CHECKPOINT_FILE

IDEMPOTENCY_HIT = -32006
ROLLBACK_FAILED = -32004


def node(name: str) -> dict[str, Any]:
    return {"op": "create_node", "parent": "/obj", "node_type": "null", "name": name}


async def paths(client: Any) -> list[str]:
    result = await client.result("scene.inspect", {"target": "/"}, key="inspect")
    return sorted(item["path"] for item in result["items"])


async def test_a_respawned_mock_rolls_back_to_its_checkpoints_with_their_keys(
    start_sidecar: Callable[..., Any],
) -> None:
    first = await (await start_sidecar()).connect()
    await first.result("scene.open", {"workfile": WORKFILE}, key="open")
    await first.result("scene.mutate", {"ops": [node("a")]}, key="a")  # auto checkpoint 1
    create = await first.result("scene.checkpoint", {"action": "create"}, key="c")  # 2
    await first.result("scene.mutate", {"ops": [node("b")]}, key="b")  # auto checkpoint 3
    listed = await first.result("scene.checkpoint", {"action": "list"}, key="list")
    refs = [item["checkpoint_ref"] for item in listed["checkpoints"]]
    assert len(refs) == 3 and refs[1] == create["checkpoint_ref"]

    # A new process with the same scratch dir: the scene is gone, the checkpoints are not.
    second = await (await start_sidecar()).connect()
    opened = await second.result("scene.open", {"workfile": WORKFILE}, key="open")
    assert opened["active_checkpoint_ref"] == refs[-1]
    assert await paths(second) == ["/"]
    again = await second.result("scene.checkpoint", {"action": "list"}, key="list")
    assert again["checkpoints"] == listed["checkpoints"]

    rolled = await second.result("scene.checkpoint", {"action": "rollback"}, key="rollback")
    assert rolled == {"checkpoint_ref": refs[-1], "restored": True, "workfile": WORKFILE}
    assert await paths(second) == ["/", "/obj/a"]
    # The keys the restored scene holds are replays; the one it does not hold applies again.
    await second.error(IDEMPOTENCY_HIT, "scene.mutate", {"ops": [node("a")]}, key="a")
    await second.error(IDEMPOTENCY_HIT, "scene.checkpoint", {"action": "create"}, key="c")
    await second.result("scene.mutate", {"ops": [node("b")]}, key="b")
    assert await paths(second) == ["/", "/obj/a", "/obj/b"]
    # New refs do not repeat old ones.
    newest = await second.result("scene.checkpoint", {"action": "list"}, key="list")
    assert len({item["checkpoint_ref"] for item in newest["checkpoints"]}) == len(
        newest["checkpoints"]
    )


async def test_another_workfile_drops_the_checkpoints_on_disk_too(
    start_sidecar: Callable[..., Any], tmp_path: Path
) -> None:
    first = await (await start_sidecar()).connect()
    await first.result("scene.open", {"workfile": WORKFILE}, key="open")
    await first.result("scene.mutate", {"ops": [node("a")]}, key="a")
    other = WORKFILE.replace("v001", "v002")
    await first.result("scene.open", {"workfile": other}, key="open2")
    stored = json.loads((tmp_path / "scratch" / CHECKPOINT_FILE).read_text(encoding="utf-8"))
    assert (stored["workfile"], stored["checkpoints"]) == (other, [])

    second = await (await start_sidecar()).connect()
    opened = await second.result("scene.open", {"workfile": WORKFILE}, key="open")
    assert opened["active_checkpoint_ref"] is None


async def test_a_checkpoint_file_that_cannot_be_written_does_not_fail_the_mutation(
    start_sidecar: Callable[..., Any], tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    # A folder where the temporary file goes: every save fails, as on a full or read-only disk.
    (tmp_path / "scratch" / (CHECKPOINT_FILE + ".tmp")).mkdir(parents=True)
    client = await (await start_sidecar()).connect()
    await client.result("scene.open", {"workfile": WORKFILE}, key="open")
    applied = await client.result("scene.mutate", {"ops": [node("a")]}, key="a")
    assert applied["applied_ops"] == 1
    await client.error(IDEMPOTENCY_HIT, "scene.mutate", {"ops": [node("a")]}, key="a")
    assert not (tmp_path / "scratch" / CHECKPOINT_FILE).exists()
    # The save was tried and failed, rather than never tried.
    assert "the committed() hook failed after scene.mutate" in caplog.text


def _stored(ref: Any = "ckpt_000001", snapshot: Any = None, results: Any = None) -> str:
    item = {
        "ref": ref,
        "created_at": "2026-12-07T10:00:00Z",
        "snapshot": {"nodes": {}, "sublayers": [], "workflows": []}
        if snapshot is None
        else snapshot,
        "results": [] if results is None else results,
    }
    return json.dumps({"workfile": WORKFILE, "count": 1, "checkpoints": [item]})


def _stored_refs(*refs: str) -> str:
    """Several checkpoints, in the order given, each an empty scene."""
    document = json.loads(_stored())
    item = document["checkpoints"][0]
    document["checkpoints"] = [{**item, "ref": ref} for ref in refs]
    document["count"] = len(refs) + 5
    return json.dumps(document)


@pytest.mark.parametrize(
    "content",
    [
        "{not json",
        _stored(ref=5),  # JSON that parses, with a ref no answer may carry
        _stored(snapshot=[]),  # a snapshot that is not a scene
        _stored(snapshot={"nodes": {"a": 5}, "sublayers": [], "workflows": []}),  # nor a node
        _stored(results=[["scene.mutate", "a", 1, {}]]),  # a cached answer no mutate gives
        _stored(results=[["scene.inspect", "a", 1, {}]]),  # a method that is never cached
        _stored(results=[["scene.mutate", "a"]]),  # an entry cut short
        _stored().replace('"count": 1', '"count": 1e999'),  # a count that parses as inf
        _stored().replace('"count": 1', '"count": 0'),  # below the stored ref: it would repeat
        _stored(snapshot={"nodes": {"a": {"node_type": "null", "params": {}, "inputs": {"0": 5}}}, "sublayers": [], "workflows": []}),
        _stored(snapshot={"nodes": {"a": {"node_type": "null", "params": {"x": 2**60}, "inputs": {}}}, "sublayers": [], "workflows": []}),
        _stored(snapshot={"nodes": {"a": {"node_type": "null", "params": {"x": 1.5}, "inputs": {}}}, "sublayers": [], "workflows": []}).replace("1.5", "NaN"),
        _stored_refs("ckpt_000001", "ckpt_000001"),  # a ref twice: a rollback finds the older
        _stored_refs("ckpt_000002", "ckpt_000001"),  # newest first
        _stored(snapshot={"nodes": {"a": {"node_type": "null", "params": {}, "inputs": {"0": {"from": "a", "from_output": 2**53}}}}, "sublayers": [], "workflows": []}),
        # Deeper than the parser recurses: RecursionError, not a ValueError. (A value nested
        # less deeply parses, and JsonObject's own depth limit refuses it.)
        "[" * 100_000 + "]" * 100_000,
    ],
    ids=[
        "not-json",
        "integer-ref",
        "list-snapshot",
        "integer-node",
        "invalid-result",
        "uncached-method",
        "short-entry",
        "infinite-count",
        "count-below-ref",
        "integer-input",
        "unsafe-integer-param",
        "nan-param",
        "repeated-ref",
        "refs-out-of-order",
        "unsafe-input-slot",
        "too-deep-to-parse",
    ],
)
async def test_a_corrupt_checkpoint_file_means_no_checkpoints(
    start_sidecar: Callable[..., Any], tmp_path: Path, content: str
) -> None:
    (tmp_path / "scratch").mkdir()
    (tmp_path / "scratch" / CHECKPOINT_FILE).write_text(content, encoding="utf-8")
    client = await (await start_sidecar()).connect()
    opened = await client.result("scene.open", {"workfile": WORKFILE}, key="open")
    assert opened["active_checkpoint_ref"] is None
    error = await client.error(ROLLBACK_FAILED, "scene.checkpoint", {"action": "rollback"}, key="r")
    assert error["data"]["detail"] == "CHECKPOINT_NOT_FOUND"
