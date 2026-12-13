"""The sidecar's security layer (spec sections 6.1 and 6.6): the TCP bearer token, the path jail
and the write-once publish rule, against the mock worker."""

from __future__ import annotations

import asyncio
import json
import os
import stat
import sys
import threading
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
from conftest import WORKFILE, RpcClient, meta
from vfx_mock_worker import MockWorker
from vfx_sidecar_common import FileBatch, PathJail, RpcError, SidecarConfig, SidecarServer
from vfx_sidecar_common.worker import CallContext

INVALID_REQUEST = -32600
DCC_SCENE_ERROR = -32001

ROP = {"op": "create_node", "parent": "/out", "node_type": "usdrender", "name": "export_fx"}


def export(path: str | Path) -> dict[str, Any]:
    return {"op": "export", "target": "/out/export_fx", "output_uri": str(path)}


def refused(path: str | Path, op_index: int | None = None, *, detail: str) -> dict[str, Any]:
    data: dict[str, Any] = {"detail": detail, "path": str(path)}
    if op_index is not None:
        data["op_index"] = op_index
    return {"code": DCC_SCENE_ERROR, "message": "DCC_SCENE_ERROR", "data": data}


def outside(path: str | Path, op_index: int | None = None) -> dict[str, Any]:
    return refused(path, op_index, detail="PATH_OUTSIDE_SANDBOX")


def immutable(path: str | Path, op_index: int | None = None) -> dict[str, Any]:
    return refused(path, op_index, detail="PUBLISH_IMMUTABLE")


# --- the bearer token on TCP (ADR-021) ---


async def test_a_request_without_the_right_token_is_unauthorized(
    start_sidecar: Callable[..., Any],
) -> None:
    sidecar = await start_sidecar()
    good = await sidecar.connect()
    token = good.auth_token
    assert token
    unauthorized = {
        "code": INVALID_REQUEST,
        "message": "INVALID_REQUEST",
        "data": {"detail": "UNAUTHORIZED"},
    }
    for sent in (None, "", token + "x", token[:-1], token.upper(), 42, [token]):
        client = await sidecar.connect()
        client.auth_token = None
        request_meta = meta("k") if sent is None else {**meta("k"), "auth_token": sent}
        request = {"jsonrpc": "2.0", "id": 1, "method": "worker.ping"}
        await client.send_line(json.dumps({**request, "params": {"meta": request_meta}}).encode())
        response = await client.next_unsolicited()
        assert response == {"jsonrpc": "2.0", "id": 1, "error": unauthorized}
        assert token not in json.dumps(response)

    # Before the method is looked up or the params validated: a caller without the token
    # learns nothing about either.
    stranger = await sidecar.connect()
    stranger.auth_token = None
    assert await stranger.error(INVALID_REQUEST, "scene.save", key="k") == unauthorized
    assert await stranger.error(INVALID_REQUEST, "scene.open", {}, key="k") == unauthorized
    # The right token gets through, on any connection.
    assert (await good.result("worker.ping", key="ping"))["status"] == "warm"


async def test_a_handler_never_sees_the_token(start_sidecar: Callable[..., Any]) -> None:
    sidecar = await start_sidecar()
    client = await sidecar.connect()
    seen: list[Any] = []
    original = sidecar.worker.scene_inspect

    async def spy(params: Any, ctx: CallContext) -> Any:
        seen.append((params.meta.auth_token, ctx.meta.auth_token, ctx.meta.to_wire()))
        return await original(params, ctx)

    sidecar.worker.scene_inspect = spy
    await client.result("scene.open", {"workfile": WORKFILE}, key="open")
    await client.result("scene.inspect", {"target": "/"}, key="inspect")
    ((from_params, from_ctx, wire),) = seen
    assert (from_params, from_ctx) == (None, None)
    assert "auth_token" not in wire


async def test_a_tcp_server_does_not_start_without_a_token(tmp_path: Path) -> None:
    config = SidecarConfig(dcc="mock", shot="sh010", scratch_dir=tmp_path, tcp_port=0)
    server = SidecarServer(MockWorker(config))
    with pytest.raises(RuntimeError, match="needs a bearer token"):
        await server.start(config)
    await server.close()


def test_the_token_is_not_in_the_config_repr(tmp_path: Path) -> None:
    config = SidecarConfig(
        dcc="mock", shot="sh010", scratch_dir=tmp_path, tcp_port=0, auth_token="t0ken-x"
    )
    assert "t0ken-x" not in repr(config)


# --- the path jail (section 6.6) ---


async def test_only_the_scratch_dir_is_allowed_without_allowed_roots(
    start_sidecar: Callable[..., Any], tmp_path: Path
) -> None:
    client = await (await start_sidecar(allowed_roots=())).connect()
    inside = tmp_path / "scratch" / "sh010_v001.hip"
    opened = await client.result("scene.open", {"workfile": str(inside)}, key="open")
    assert opened["workfile"] == str(inside)
    assert await client.error(DCC_SCENE_ERROR, "scene.open", {"workfile": WORKFILE}, key="o") == (
        outside(WORKFILE)
    )


@pytest.mark.parametrize(
    "path",
    [
        "{tmp}/elsewhere/sh010.hip",  # beside the scratch dir, not in it
        "{tmp}/scratch/../elsewhere/sh010.hip",  # out through ..
        "{tmp}/scratch-other/sh010.hip",  # a sibling whose name starts like the root
        "{tmp}/scratch/a/../../elsewhere.hip",
        "relative/sh010.hip",  # no root to place it under
        "shows://TEST_SHOW/sq010/sh010.hip",  # a logical URI: the orchestrator translates it
        "file:///shows/TEST_SHOW/sh010.hip",
        "{tmp}/scratch/nul\u0000.hip",
    ],
)
async def test_a_path_outside_the_roots_is_refused_on_open(
    start_sidecar: Callable[..., Any], tmp_path: Path, path: str
) -> None:
    client = await (await start_sidecar(allowed_roots=())).connect()
    workfile = path.format(tmp=tmp_path.as_posix())
    error = await client.error(DCC_SCENE_ERROR, "scene.open", {"workfile": workfile}, key="o")
    assert error == outside(workfile)


async def test_dot_dot_that_stays_inside_is_allowed(
    start_sidecar: Callable[..., Any], tmp_path: Path
) -> None:
    client = await (await start_sidecar(allowed_roots=())).connect()
    workfile = f"{tmp_path.as_posix()}/scratch/a/../sh010.hip"
    assert (await client.result("scene.open", {"workfile": workfile}, key="o"))["loaded"]


async def test_a_symlink_out_of_the_jail_is_refused(
    start_sidecar: Callable[..., Any], tmp_path: Path
) -> None:
    (tmp_path / "scratch").mkdir()
    (tmp_path / "elsewhere").mkdir()
    link = tmp_path / "scratch" / "link"
    try:
        link.symlink_to(tmp_path / "elsewhere", target_is_directory=True)
    except OSError:
        pytest.skip("this machine cannot make symlinks (Windows without developer mode)")
    client = await (await start_sidecar(allowed_roots=())).connect()
    workfile = str(link / "sh010.hip")
    error = await client.error(DCC_SCENE_ERROR, "scene.open", {"workfile": workfile}, key="o")
    assert error == outside(workfile)


@pytest.mark.parametrize(
    ("op", "path"),
    [
        ({"op": "add_sublayer", "layer_uri": "/etc/layout.usd", "position": "strongest"}, None),
        ({"op": "replace_sublayer", "layer_uri": "/etc/layout.usd", "with_layer_uri": "/usd/b.usd"}, "/etc/layout.usd"),
        ({"op": "replace_sublayer", "layer_uri": "/usd/a.usd", "with_layer_uri": "/etc/layout.usd"}, "/etc/layout.usd"),
        ({"op": "queue_workflow", "workflow_uri": "/etc/upscale.api.json"}, None),
        (
            {
                "op": "queue_workflow",
                "workflow_uri": "/comfy/upscale.api.json",
                "input_plates": {"plate_a": "/plates/in.exr", "plate_b": "/etc/in.exr"},
            },
            "/etc/in.exr",
        ),
        ({**export("/etc/fx_v001.usd")}, None),
        (
            {
                "op": "set_param",
                "target": "/out/export_fx",
                "param": "file",
                "value": "/etc/passwd",
            },
            "/etc/passwd",
        ),
        ({**ROP, "name": "second", "params": {"file": "/etc/fx.exr"}}, "/etc/fx.exr"),
    ],
)
@pytest.mark.parametrize("dry_run", [False, True])
async def test_a_mutation_naming_a_path_outside_is_refused_whole(
    client: RpcClient, op: dict[str, Any], path: str | None, dry_run: bool
) -> None:
    await client.result("scene.mutate", {"ops": [ROP]}, key="rop")
    before = await client.result("scene.inspect", {"target": "/"}, key="inspect")
    named = path or op.get("layer_uri") or op.get("workflow_uri") or op["output_uri"]
    params = {"ops": [{**ROP, "name": "first"}, op], "dry_run": dry_run}
    error = await client.error(DCC_SCENE_ERROR, "scene.mutate", params, key="m")
    assert error == outside(named, 1)
    # The batch is atomic: the first op is not applied either.
    assert await client.result("scene.inspect", {"target": "/"}, key="inspect") == before


@pytest.mark.skipif(sys.platform != "win32", reason="Windows compares paths without case")
async def test_on_windows_the_jail_ignores_case(
    start_sidecar: Callable[..., Any], tmp_path: Path
) -> None:
    client = await (await start_sidecar(allowed_roots=())).connect()
    workfile = str(tmp_path / "SCRATCH" / "sh010.hip").upper()
    assert (await client.result("scene.open", {"workfile": workfile}, key="o"))["loaded"]


def test_a_root_does_not_take_in_siblings_that_start_like_it(tmp_path: Path) -> None:
    jail = PathJail([tmp_path / "shows"])
    assert jail.check_read(str(tmp_path / "shows")) == Path(
        os.path.normcase(os.path.realpath(tmp_path / "shows"))
    )
    jail.check_read(str(tmp_path / "shows" / "a" / "b.usd"))
    for path in (tmp_path / "shows2" / "b.usd", tmp_path / "show", tmp_path):
        with pytest.raises(RpcError, match="PATH_OUTSIDE_SANDBOX"):
            jail.check_read(str(path))


# --- write-once publish (section 6.6) ---


@pytest.fixture
async def publisher(start_sidecar: Callable[..., Any], tmp_path: Path) -> RpcClient:
    """A client whose jail allows all of tmp_path, with a scene open and a node to export."""
    client = await (await start_sidecar(allowed_roots=(str(tmp_path),))).connect()
    await client.result("scene.open", {"workfile": str(tmp_path / "sh010.hip")}, key="open")
    await client.result("scene.mutate", {"ops": [ROP]}, key="rop")
    return client


async def test_an_existing_published_file_is_never_overwritten(
    publisher: RpcClient, tmp_path: Path
) -> None:
    published = tmp_path / "TEST_SHOW" / "publish" / "layout" / "v004" / "layout_v004.usd"
    published.parent.mkdir(parents=True)
    published.write_bytes(b"#usda 1.0\n")
    for dry_run in (False, True):
        params = {"ops": [export(published)], "dry_run": dry_run}
        error = await publisher.error(DCC_SCENE_ERROR, "scene.mutate", params, key="v004")
        assert error == immutable(published, 0)
    assert published.read_bytes() == b"#usda 1.0\n"
    # The agent writes the next version instead.
    v005 = published.parent.parent / "v005" / "layout_v005.usd"
    assert (await publisher.result("scene.mutate", {"ops": [export(v005)]}, key="v005"))[
        "applied_ops"
    ] == 1


async def test_nothing_is_written_into_an_existing_version_folder(
    publisher: RpcClient, tmp_path: Path
) -> None:
    folder = tmp_path / "TEST_SHOW" / "publish" / "fx" / "v014"
    folder.mkdir(parents=True)
    # Not the folder itself, nor a new file inside it, nor one further down.
    for target in (folder, folder / "fx_v014_fix.usd", folder / "cache" / "fx.0001.bgeo"):
        params = {"ops": [export(target)]}
        error = await publisher.error(DCC_SCENE_ERROR, "scene.mutate", params, key=str(target))
        assert error == immutable(target, 0)
    # A version-like name above the publish prefix is not a version folder.
    (tmp_path / "v2" / "publish" / "fx").mkdir(parents=True)
    above = tmp_path / "v2" / "publish" / "fx" / "v001" / "fx_v001.usd"
    assert (await publisher.result("scene.mutate", {"ops": [export(above)]}, key="above"))[
        "applied_ops"
    ] == 1


def test_a_glob_that_names_files_still_guards_their_version_folder(tmp_path: Path) -> None:
    jail = PathJail([tmp_path], ["*/publish/*.usd"])
    folder = tmp_path / "TEST_SHOW" / "publish" / "fx" / "v001"
    folder.mkdir(parents=True)
    with pytest.raises(RpcError, match="PUBLISH_IMMUTABLE"):
        jail.check_write(str(folder / "fx_v001_fix.usd"))
    # A new version folder takes one export; one this sidecar has written into takes no more.
    first = jail.check_write(str(folder.parent / "v002" / "a.usd"))
    with pytest.raises(RpcError, match="PUBLISH_IMMUTABLE"):
        jail.check_write(str(folder.parent / "v002" / "b.usd"), also_written=[first])
    # What the glob does not name is not published, wherever it goes.
    jail.check_write(str(folder / "notes.txt"))


@pytest.mark.parametrize(
    ("glob", "version_folder"),
    [
        ("*.usd", "publish/fx/v001"),  # no folder part: every version folder counts
        ("*/publish/v001/*", "publish/v001"),  # the folder part is the version folder
    ],
)
def test_a_second_export_into_a_version_folder_is_refused_for_any_glob(
    tmp_path: Path, glob: str, version_folder: str
) -> None:
    jail = PathJail([tmp_path], [glob])
    first = jail.check_write(str(tmp_path / version_folder / "a.usd"))
    with pytest.raises(RpcError, match="PUBLISH_IMMUTABLE"):
        jail.check_write(str(tmp_path / version_folder / "b.usd"), also_written=[first])


async def test_a_second_export_into_a_new_version_folder_is_refused(
    publisher: RpcClient, tmp_path: Path
) -> None:
    v005 = tmp_path / "TEST_SHOW" / "publish" / "layout" / "v005"
    layout, camera = v005 / "layout_v005.usd", v005 / "camera_v005.usd"
    # In one batch: the second export is refused, and the batch leaves nothing behind...
    both = {"ops": [export(layout), export(camera)]}
    assert await publisher.error(DCC_SCENE_ERROR, "scene.mutate", both, key="both") == (
        immutable(camera, 1)
    )
    # ...so one export goes through, and a later one into the same folder is refused.
    await publisher.result("scene.mutate", {"ops": [export(layout)]}, key="layout")
    later = {"ops": [export(camera)]}
    assert await publisher.error(DCC_SCENE_ERROR, "scene.mutate", later, key="camera") == (
        immutable(camera, 0)
    )


async def test_what_this_sidecar_published_is_not_written_again(
    publisher: RpcClient, tmp_path: Path
) -> None:
    path = tmp_path / "TEST_SHOW" / "publish" / "fx" / "v001" / "fx_v001.usd"
    # Twice in one batch: refused, and the batch leaves nothing behind...
    twice = {"ops": [export(path), export(path)]}
    assert await publisher.error(DCC_SCENE_ERROR, "scene.mutate", twice, key="twice") == (
        immutable(path, 1)
    )
    # ...so the first export of it goes through, and the next one is refused,
    await publisher.result("scene.mutate", {"ops": [export(path)]}, key="first")
    again = {"ops": [export(path)]}
    assert await publisher.error(DCC_SCENE_ERROR, "scene.mutate", again, key="again") == (
        immutable(path, 0)
    )
    # even after a rollback, which undoes the scene and not the file it wrote.
    await publisher.result("scene.checkpoint", {"action": "rollback"}, key="rollback")
    assert await publisher.error(DCC_SCENE_ERROR, "scene.mutate", again, key="again2") == (
        immutable(path, 0)
    )


async def test_a_path_outside_the_publish_prefixes_may_be_overwritten(
    publisher: RpcClient, tmp_path: Path
) -> None:
    work = tmp_path / "TEST_SHOW" / "work" / "fx_preview.usd"
    work.parent.mkdir(parents=True)
    work.write_bytes(b"old")
    for key in ("one", "two"):
        await publisher.result("scene.mutate", {"ops": [export(work)]}, key=key)


async def test_publish_prefixes_replace_the_default(
    start_sidecar: Callable[..., Any], tmp_path: Path
) -> None:
    sidecar = await start_sidecar(
        allowed_roots=(str(tmp_path),), publish_prefixes=("*/delivery/*",)
    )
    client = await sidecar.connect()
    await client.result("scene.open", {"workfile": str(tmp_path / "sh010.hip")}, key="open")
    await client.result("scene.mutate", {"ops": [ROP]}, key="rop")
    for folder in ("publish", "delivery"):
        existing = tmp_path / folder / "v001" / "plate.exr"
        existing.parent.mkdir(parents=True)
        existing.write_bytes(b"exr")
    await client.result(
        "scene.mutate", {"ops": [export(tmp_path / "publish/v001/plate.exr")]}, key="p"
    )
    delivered = tmp_path / "delivery" / "v001" / "plate.exr"
    error = await client.error(
        DCC_SCENE_ERROR, "scene.mutate", {"ops": [export(delivered)]}, key="d"
    )
    assert error == immutable(delivered, 0)


def symlink_or_skip(link: Path, target: Path, *, directory: bool | None = None) -> None:
    """``directory`` says what a target that is not there yet will be: Windows makes a link
    to a file or to a folder, and one to a file that leads to a folder cannot be read."""
    try:
        link.symlink_to(target, target_is_directory=target.is_dir() if directory is None else directory)
    except OSError:
        pytest.skip("this machine cannot make symlinks (Windows without developer mode)")


async def test_a_published_name_that_is_a_symlink_is_not_written_through(
    publisher: RpcClient, tmp_path: Path
) -> None:
    work = tmp_path / "TEST_SHOW" / "work" / "layout.usd"
    work.parent.mkdir(parents=True)
    work.write_bytes(b"work")
    latest = tmp_path / "TEST_SHOW" / "publish" / "latest.usd"
    latest.parent.mkdir(parents=True)
    symlink_or_skip(latest, work)
    error = await publisher.error(
        DCC_SCENE_ERROR, "scene.mutate", {"ops": [export(latest)]}, key="e"
    )
    assert error == immutable(latest, 0)


async def test_a_glob_is_matched_against_the_path_as_sent_too(
    start_sidecar: Callable[..., Any], tmp_path: Path
) -> None:
    # As a drive letter is to the UNC name realpath gives it: the glob names the path the
    # agent was given, and only that form of it matches.
    (tmp_path / "nas" / "v001").mkdir(parents=True)
    symlink_or_skip(tmp_path / "Z", tmp_path / "nas")
    prefix = f"{tmp_path.as_posix()}/Z/*"
    sidecar = await start_sidecar(allowed_roots=(str(tmp_path),), publish_prefixes=(prefix,))
    client = await sidecar.connect()
    await client.result("scene.open", {"workfile": str(tmp_path / "sh010.hip")}, key="open")
    await client.result("scene.mutate", {"ops": [ROP]}, key="rop")
    new = tmp_path / "Z" / "v002" / "plate.exr"
    await client.result("scene.mutate", {"ops": [export(new)]}, key="first")
    again = await client.error(DCC_SCENE_ERROR, "scene.mutate", {"ops": [export(new)]}, key="2")
    assert again == immutable(new, 0)
    folder = tmp_path / "Z" / "v001"
    error = await client.error(DCC_SCENE_ERROR, "scene.mutate", {"ops": [export(folder)]}, key="3")
    assert error == immutable(folder, 0)


def test_a_published_path_that_cannot_be_looked_at_counts_as_there(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    jail = PathJail([tmp_path])
    target = str(tmp_path / "publish" / "v001" / "a.usd")
    assert jail.check_write(target)

    def no_permission(path: Any) -> Any:
        raise PermissionError(13, "Permission denied")

    monkeypatch.setattr(os, "lstat", no_permission)
    with pytest.raises(RpcError, match="PUBLISH_IMMUTABLE"):
        jail.check_write(target)


# --- the write-once rule at the commit: two sidecars and one version (Copilot on #32) ---


def staged(root: Path, target: Path, text: str, index: int = 0) -> FileBatch:
    """A sidecar's batch with ``target`` checked by its own jail and written, not yet committed."""
    jail = PathJail([root])
    batch = FileBatch(dry_run=False, jail=jail)
    batch.written.add(jail.check_write(str(target)))
    batch.partial(target, index, target.as_posix()).write_text(text, encoding="utf-8")
    return batch


@pytest.mark.parametrize("theirs", ["sh010.usd", "other.usd"])
def test_a_version_folder_another_sidecar_made_since_the_check_takes_no_file(
    tmp_path: Path, theirs: str
) -> None:
    """Both sidecars pass the check before either has made ``v001``. The first to commit has
    the version; the second is refused, whether it wrote the same file name or another."""
    publish = tmp_path / "TEST_SHOW" / "publish" / "fx"
    publish.mkdir(parents=True)
    mine = publish / "v001" / "sh010.usd"
    first = staged(tmp_path, publish / "v001" / theirs, "the first sidecar's", index=0)
    second = staged(tmp_path, mine, "the second sidecar's", index=1)
    first.commit()
    with pytest.raises(RpcError, match="PUBLISH_IMMUTABLE") as refusal:
        second.commit()
    assert refusal.value.data == {"detail": "PUBLISH_IMMUTABLE", "path": mine.as_posix(), "op_index": 1}
    # The loser takes back its own temporary file and nothing of the winner's.
    second.discard()
    assert [path.name for path in publish.iterdir()] == ["v001"]
    assert [path.name for path in (publish / "v001").iterdir()] == [theirs]
    assert (publish / "v001" / theirs).read_text(encoding="utf-8") == "the first sidecar's"


def test_a_symlinked_folder_does_not_lead_a_second_batch_into_a_published_version(tmp_path: Path) -> None:
    """Copilot on #40: the version folder is above the file as the jail resolves it, and not on
    the path as sent. Both sidecars pass the check while the link still dangles."""
    publish = tmp_path / "TEST_SHOW" / "publish"
    publish.mkdir(parents=True)
    alias = tmp_path / "TEST_SHOW" / "cache_alias"
    symlink_or_skip(alias, publish / "v001" / "cache", directory=True)
    first = staged(tmp_path, publish / "v001" / "cache" / "first.usd", "the first sidecar's", index=0)
    through = alias / "sub" / "second.usd"
    second = staged(tmp_path, through, "the second sidecar's", index=1)
    first.commit()
    with pytest.raises(RpcError, match="PUBLISH_IMMUTABLE") as refusal:
        second.commit()
    assert refusal.value.data == {"detail": "PUBLISH_IMMUTABLE", "path": through.as_posix(), "op_index": 1}
    second.discard()
    # Nothing of the second's in the published version, not even a folder on its way.
    assert [path.name for path in (publish / "v001" / "cache").iterdir()] == ["first.usd"]
    assert sorted(path.name for path in alias.parent.iterdir()) == ["cache_alias", "publish"]
    # The link's own version is the first's too: a third batch through it is refused at the check.
    with pytest.raises(RpcError, match="PUBLISH_IMMUTABLE"):
        PathJail([tmp_path]).check_write(str(alias / "third.usd"))


def test_the_loser_makes_no_folder_inside_the_winners_version(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Copilot on #40. Both sidecars find ``v001`` not there. The winner makes it; the loser,
    held until then, must stop at it. Were it to go on and make ``cache`` inside, the winner
    would take that folder for one that was there, and the loser's discard would remove it
    from under the winner's file. Each step below is held until the other side's is done."""
    publish = tmp_path / "TEST_SHOW" / "publish"
    publish.mkdir(parents=True)
    version, cache = publish / "v001", publish / "v001" / "cache"
    winner = staged(tmp_path, cache / "first.usd", "the winner's", index=0)
    loser = staged(tmp_path, cache / "second.usd", "the loser's", index=1)
    version_made, cache_made, cache_seen, discarded = (threading.Event() for _ in range(4))
    who = lambda: threading.current_thread().name  # noqa: E731
    exists, mkdir, replace, discard = Path.exists, Path.mkdir, os.replace, FileBatch.discard

    def held_exists(self: Path, *args: Any, **kwargs: Any) -> bool:
        if who() == "loser" and self == version:
            version_made.wait(5)  # past its first look, the loser meets the winner's v001
        if who() == "winner" and self == cache:
            cache_made.wait(1)  # time for the loser to make a folder here, if it will
            try:
                return exists(self, *args, **kwargs)
            finally:
                cache_seen.set()
        return exists(self, *args, **kwargs)

    def held_mkdir(self: Path, *args: Any, **kwargs: Any) -> None:
        mkdir(self, *args, **kwargs)
        if who() == "winner" and self == version:
            version_made.set()
        if who() == "loser" and self == cache:
            cache_made.set()

    def held_replace(source: Any, target: Any) -> None:
        if who() == "winner":
            discarded.wait(5)  # the loser has taken back whatever it made
        replace(source, target)

    def held_discard(self: FileBatch) -> None:
        cache_seen.wait(5)
        discard(self)
        discarded.set()

    monkeypatch.setattr(Path, "exists", held_exists)
    monkeypatch.setattr(Path, "mkdir", held_mkdir)
    monkeypatch.setattr(os, "replace", held_replace)
    monkeypatch.setattr(FileBatch, "discard", held_discard)
    outcomes: dict[str, str] = {}

    def commit(batch: FileBatch) -> None:
        try:
            batch.commit()
            outcomes[who()] = "published"
        except RpcError as error:
            outcomes[who()] = str(error.data["detail"])
            batch.discard()
        except OSError as error:
            outcomes[who()] = type(error).__name__
            batch.discard()

    threads = [
        threading.Thread(target=commit, args=(loser,), name="loser"),
        threading.Thread(target=commit, args=(winner,), name="winner"),
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    monkeypatch.undo()
    assert outcomes == {"winner": "published", "loser": "PUBLISH_IMMUTABLE"}
    assert [path.name for path in cache.iterdir()] == ["first.usd"]
    assert (cache / "first.usd").read_text(encoding="utf-8") == "the winner's"


def test_a_published_file_outside_a_version_folder_is_created_never_replaced(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    publish = tmp_path / "TEST_SHOW" / "publish"
    publish.mkdir(parents=True)
    target = publish / "sh010_latest.usd"
    first = staged(tmp_path, target, "the first sidecar's", index=0)
    second = staged(tmp_path, target, "the second sidecar's", index=1)
    first.commit()
    with pytest.raises(RpcError, match="PUBLISH_IMMUTABLE"):
        second.commit()
    second.discard()
    assert target.read_text(encoding="utf-8") == "the first sidecar's"
    assert [path.name for path in publish.iterdir()] == [target.name]
    # Where the file system has no hard links, the name is taken by creating it.
    def no_links(*args: Any, **kwargs: Any) -> None:
        raise PermissionError(1, "Operation not permitted")

    other = publish / "sh020_latest.usd"
    first = staged(tmp_path, other, "the first sidecar's", index=0)
    second = staged(tmp_path, other, "the second sidecar's", index=1)
    with monkeypatch.context() as patched:
        patched.setattr(os, "link", no_links)
        first.commit()
        with pytest.raises(RpcError, match="PUBLISH_IMMUTABLE"):
            second.commit()
        second.discard()
    assert other.read_text(encoding="utf-8") == "the first sidecar's"
    assert sorted(path.name for path in publish.iterdir()) == ["sh010_latest.usd", "sh020_latest.usd"]
    # Outside the publish prefixes a file is replaced, with the jail or without it.
    work = tmp_path / "TEST_SHOW" / "work" / "sh010.usd"
    work.parent.mkdir()
    for text in ("one", "two"):
        batch = staged(tmp_path, work, text)
        batch.commit()
        assert work.read_text(encoding="utf-8") == text


@pytest.mark.parametrize("name", ["v001/sh010.usd", "sh010_latest.usd"])
def test_of_many_sidecars_committing_one_publish_at_once_exactly_one_has_it(
    tmp_path: Path, name: str
) -> None:
    """In a new version folder, and with no version folder above the file."""
    sidecars = 8
    for round_ in range(20):
        publish = tmp_path / f"round{round_}" / "publish" / "fx"
        publish.mkdir(parents=True)
        target = publish / name
        batches = [staged(tmp_path, target, f"sidecar {n}", index=n) for n in range(sidecars)]
        together = threading.Barrier(sidecars)
        outcomes: dict[int, str] = {}

        def commit(n: int, batch: FileBatch, together: threading.Barrier, outcomes: dict[int, str]) -> None:
            together.wait()
            try:
                batch.commit()
                outcomes[n] = "published"
            except RpcError as error:
                outcomes[n] = str(error.data["detail"])
                batch.discard()

        threads = [
            threading.Thread(target=commit, args=(n, batch, together, outcomes))
            for n, batch in enumerate(batches)
        ]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        winners = [n for n, outcome in outcomes.items() if outcome == "published"]
        assert len(winners) == 1, outcomes
        assert sorted(outcomes.values()) == ["PUBLISH_IMMUTABLE"] * (sidecars - 1) + ["published"]
        assert target.read_text(encoding="utf-8") == f"sidecar {winners[0]}"
        # The winner's file, and no temporary file of anybody's.
        assert [path.name for path in publish.iterdir()] == [name.split("/")[0]]
        assert [path.name for path in target.parent.iterdir()] == [target.name]


def test_an_ordinary_folder_two_sidecars_make_at_once_fails_neither(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``publish/fx`` is no version folder: the sidecar that finds it made in the instant
    after it looked goes on, and a batch that fails later does not take the folder away."""
    target = tmp_path / "TEST_SHOW" / "publish" / "fx" / "v001" / "sh010.usd"
    (tmp_path / "TEST_SHOW").mkdir()
    batch = staged(tmp_path, target, "mine")
    mkdir = Path.mkdir
    shared = target.parent.parent

    def someone_was_first(self: Path, *args: Any, **kwargs: Any) -> None:
        mkdir(self, *args, **kwargs)
        if self == shared:
            raise FileExistsError(17, "File exists")

    monkeypatch.setattr(Path, "mkdir", someone_was_first)
    batch.commit()
    assert target.read_text(encoding="utf-8") == "mine"
    monkeypatch.undo()
    # The folder is not this batch's to remove: another batch into it that fails leaves it.
    blocked = shared / "v002" / "a.usd"
    later = staged(tmp_path, blocked, "later")
    blocked.parent.mkdir()  # another sidecar took v002 meanwhile
    with pytest.raises(RpcError, match="PUBLISH_IMMUTABLE"):
        later.commit()
    later.discard()
    assert sorted(path.name for path in shared.iterdir()) == ["v001", "v002"]


@pytest.mark.skipif(sys.platform == "win32", reason="Unix sockets: Linux and macOS (section 6.1)")
async def test_no_other_task_runs_under_the_sockets_umask(tmp_path: Path) -> None:
    """The socket is made 0600 under a umask of 0177, which is the process's: a task that runs
    while the server starts (the ComfyUI worker making its folders) made folders of 0600 that
    nothing could be made in, until the umask was held only around the bind."""
    path = str(tmp_path / "w.sock")
    config = SidecarConfig(dcc="mock", shot="sh010", scratch_dir=tmp_path, socket_path=path)
    server = SidecarServer(MockWorker(config))
    made: list[int] = []

    async def make_a_folder() -> None:
        folder = tmp_path / "made_while_starting"
        folder.mkdir()
        made.append(stat.S_IMODE(folder.stat().st_mode))

    beside = asyncio.ensure_future(make_a_folder())
    try:
        await server.start(config)
        await beside
        assert stat.S_IMODE(os.stat(path).st_mode) == 0o600
    finally:
        beside.cancel()
        await server.close()
    assert made and made[0] & 0o700 == 0o700
