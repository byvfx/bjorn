"""The ComfyUI worker on a real ComfyUI (spec 6.12): skipped unless ``VFX_COMFYUI`` names a
ComfyUI checkout's ``main.py`` and ``VFX_COMFYUI_PYTHON`` its Python. CI has no GPU and no
models, so these run on a workstation only. ``VFX_COMFYUI_MODELS`` names an
``extra_model_paths.yaml`` and ``VFX_COMFYUI_CHECKPOINT`` a checkpoint in it, for the run that
loads a model (an SDXL turbo one: 4 steps)."""

from __future__ import annotations

import asyncio
import json
import os
import secrets
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import numpy as np
import OpenEXR
import pytest
from conftest import RpcClient
from vfx_comfyui_worker import ComfyOptions, ComfyUiWorker
from vfx_sidecar_common import SidecarConfig, SidecarServer

MAIN = os.environ.get("VFX_COMFYUI")
PYTHON = os.environ.get("VFX_COMFYUI_PYTHON")
MODELS = os.environ.get("VFX_COMFYUI_MODELS")
CHECKPOINT = os.environ.get("VFX_COMFYUI_CHECKPOINT")
START_S = 180

pytestmark = pytest.mark.skipif(
    not (MAIN and PYTHON), reason="VFX_COMFYUI and VFX_COMFYUI_PYTHON name no ComfyUI"
)


@pytest.fixture
async def real(tmp_path: Path) -> AsyncIterator[tuple[RpcClient, ComfyUiWorker, Path]]:
    assert MAIN and PYTHON
    shows = tmp_path / "shows"
    config = SidecarConfig(
        dcc="comfyui",
        shot="sh010",
        scratch_dir=tmp_path / "scratch",
        tcp_port=0,
        allowed_roots=(shows,),
        auth_token=secrets.token_urlsafe(24),
    )
    options = ComfyOptions(
        main=Path(MAIN),
        python=Path(PYTHON),
        folder=tmp_path / "scratch" / "comfyui",
        models_config=Path(MODELS) if MODELS else None,
    )
    # The ACES studio config built into OCIO, for the colour boundary's run.
    worker = ComfyUiWorker(config, options, ocio_config="ocio://studio-config-latest")
    server = SidecarServer(worker)
    endpoint = await server.start(config)
    client = await RpcClient.connect(endpoint, config.auth_token)
    await asyncio.wait_for(worker.comfy.ready(), START_S)  # 40 s cold, measured
    yield client, worker, shows / "TEST_SHOW" / "sq010" / "sh010"
    await client.close()
    await server.close()
    assert not client.contract_violations, client.contract_violations


async def slow(client: RpcClient, method: str, params: dict[str, Any], key: str) -> dict[str, Any]:
    """A call that may take longer than the test client's 10 s: a cold model load took 9 s
    and the first hash of a 6.6 GB checkpoint 5.4 s, measured."""
    response = await asyncio.wait_for(client.send(method, params, key=key, timeout_ms=170000), 180)
    assert "error" not in response, response
    return response["result"]


def write(path: Path, document: Any) -> str:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(document), encoding="utf-8")
    return path.as_posix()


async def test_a_float_plate_runs_and_publishes_clean(real: tuple[RpcClient, ComfyUiWorker, Path]) -> None:
    client, _, shot = real
    plate = shot / "plates" / "sh010_plate.exr"
    plate.parent.mkdir(parents=True)
    pixels = np.full((48, 64), 0.25, np.float32)
    pixels[0, 0], pixels[0, 1] = 16.0, -0.1  # past 0 to 1: a float boundary keeps them
    with OpenEXR.File({"type": OpenEXR.scanlineimage}, {c: pixels.copy() for c in "RGB"}) as exr:
        exr.write(str(plate))
    graph = {
        "1": {"class_type": "LoadImage", "inputs": {"image": "placeholder.exr"}},
        "2": {
            "class_type": "SaveImageAdvanced",
            "inputs": {
                "images": ["1", 0], "filename_prefix": "bjorn/plate", "format": "exr",
                "format.bit_depth": "32-bit float", "format.input_color_space": "linear",
            },
        },
    }
    workfile = write(shot / "comfyui" / "plate.json", graph)
    write(shot / "comfyui" / "plate.bjorn.json", {"editable": ["1.image"]})
    await client.result("scene.open", {"workfile": workfile}, key="open")
    queue = {"op": "queue_workflow", "workflow_uri": workfile, "input_plates": {"1": plate.as_posix()}}
    run = await slow(client, "scene.mutate", {"ops": [queue]}, "run")
    out = Path(run["outputs"][0]["files"][0])
    await client.result(
        "scene.validate",
        {"rules": ["dependencies", "output_float", "output_resolution", "not_blank"], "expected": {"resolution": [64, 48]}},
        key="validate",
    )
    with OpenEXR.File(str(out)) as exr:
        assert "prompt" not in exr.header()  # --disable-metadata: no graph in the file
        red = exr.parts[0].channels["RGB"].pixels[:, :, 0]  # read back as one RGB channel
    assert red[0, 0] == 16.0 and red[0, 1] == np.float32(-0.1)
    target = (shot / "comfyui" / "publish" / "v001" / "sh010_plate_v001.exr").as_posix()
    export = {"op": "export", "target": "/", "output_uri": target}
    await client.result("scene.mutate", {"ops": [export]}, key="export")
    assert Path(target).read_bytes() == out.read_bytes()


async def test_a_multilayer_plate_goes_through_the_boundary_and_back(
    real: tuple[RpcClient, ComfyUiWorker, Path],
) -> None:
    """A plate as Blender writes one (half-float layers, no plain R, G, B, which ComfyUI's
    LoadImage cannot read), its Combined layer taken out and converted from ACEScg to linear
    Rec.709, through ComfyUI unchanged, and converted back: the published file is the layer
    again, HDR and negative values kept."""
    client, _, shot = real
    plate = shot / "plates" / "sh010_render.exr"
    plate.parent.mkdir(parents=True)
    rng = np.random.default_rng(5)
    rgb = (rng.random((48, 64, 3), dtype=np.float32) * 4 - 0.5).astype(np.float16)
    rgb[0, 0] = (16.0, -0.1, 0.5)
    channels = {f"ViewLayer.Combined.{c}": rgb[:, :, i].copy() for i, c in enumerate("RGB")}
    channels["ViewLayer.Depth.Z"] = np.full((48, 64), 3.0, np.float32)
    with OpenEXR.File({"type": OpenEXR.scanlineimage}, channels) as exr:
        exr.write(str(plate))
    graph = {
        "1": {"class_type": "LoadImage", "inputs": {"image": "placeholder.exr"}},
        "2": {
            "class_type": "SaveImageAdvanced",
            "inputs": {
                "images": ["1", 0], "filename_prefix": "bjorn/boundary", "format": "exr",
                "format.bit_depth": "32-bit float", "format.input_color_space": "linear",
            },
        },
    }
    workfile = write(shot / "comfyui" / "boundary.json", graph)
    write(shot / "comfyui" / "boundary.bjorn.json", {
        "editable": ["1.image"],
        "plates": {"1": {"layer": "ViewLayer.Combined", "workflow_colourspace": "Linear Rec.709 (sRGB)"}},
        "output_colourspace": "Linear Rec.709 (sRGB)",
    })
    await client.result("scene.open", {"workfile": workfile}, key="open")
    queue = {"op": "queue_workflow", "workflow_uri": workfile, "input_plates": {"1": plate.as_posix()}}
    run = await slow(client, "scene.mutate", {"ops": [queue]}, "run")
    out = Path(run["outputs"][0]["files"][0])
    await client.result(
        "scene.validate",
        {"rules": ["output_float", "output_resolution", "not_blank", "colour_metadata"], "expected": {"resolution": [64, 48]}},
        key="validate",
    )
    with OpenEXR.File(str(out), separate_channels=True) as exr:
        back = np.stack([np.array(exr.channels()[c].pixels) for c in "RGB"], axis=-1)
    assert back.dtype == np.float32
    np.testing.assert_allclose(back, rgb.astype(np.float32), rtol=1e-4, atol=1e-5)


@pytest.mark.skipif(not CHECKPOINT, reason="VFX_COMFYUI_CHECKPOINT names no checkpoint")
async def test_a_derived_seed_makes_the_same_image_again(real: tuple[RpcClient, ComfyUiWorker, Path]) -> None:
    client, _, shot = real
    graph = {
        "1": {"class_type": "CheckpointLoaderSimple", "inputs": {"ckpt_name": CHECKPOINT}},
        "2": {"class_type": "CLIPTextEncode", "inputs": {"text": "a red chair in an empty room", "clip": ["1", 1]}},
        "3": {"class_type": "CLIPTextEncode", "inputs": {"text": "", "clip": ["1", 1]}},
        "4": {"class_type": "EmptyLatentImage", "inputs": {"width": 512, "height": 512, "batch_size": 1}},
        "5": {
            "class_type": "KSampler",
            "inputs": {
                "model": ["1", 0], "seed": 0, "steps": 4, "cfg": 1.0, "sampler_name": "euler",
                "scheduler": "normal", "positive": ["2", 0], "negative": ["3", 0],
                "latent_image": ["4", 0], "denoise": 1.0,
            },
        },
        "6": {"class_type": "VAEDecode", "inputs": {"samples": ["5", 0], "vae": ["1", 2]}},
        "7": {"class_type": "SaveImage", "inputs": {"images": ["6", 0], "filename_prefix": "bjorn/sdxl"}},
    }
    workfile = write(shot / "comfyui" / "sdxl.json", graph)
    write(shot / "comfyui" / "sdxl.bjorn.json", {"editable": ["2.text"], "seeds": ["5.seed"]})
    await client.result("scene.open", {"workfile": workfile}, key="open")
    queue = {"op": "queue_workflow", "workflow_uri": workfile}
    first = await slow(client, "scene.mutate", {"ops": [queue]}, "first")
    # The same graph again: freed first, so ComfyUI runs it rather than answer from its cache
    # (measured: nothing cached after /free). Its seed is derived from the same content.
    second = await slow(client, "scene.mutate", {"ops": [{"op": "free_vram"}, queue]}, "second")
    runs = [first["outputs"][0], second["outputs"][0]]
    assert runs[0]["derived_seeds"] == ["5.seed"] and runs[0]["seeds"] == runs[1]["seeds"]
    files = [Path(run["files"][0]) for run in runs]
    assert files[0] != files[1] and files[0].read_bytes() == files[1].read_bytes()
    await client.result("scene.validate", {"rules": ["not_blank"]}, key="validate")
    await client.result("scene.mutate", {"ops": [{"op": "free_vram"}]}, key="free")


@pytest.mark.skipif(not CHECKPOINT, reason="VFX_COMFYUI_CHECKPOINT names no checkpoint")
async def test_the_shipped_plate_template_makes_a_plate(real: tuple[RpcClient, ComfyUiWorker, Path]) -> None:
    """The template PR 4 ships (``recipes/comfyui/plate_img2img.json``), its model this
    machine's: a render's Combined layer, sRGB-encoded for the model, through SDXL img2img, and
    back to scene-linear, passing the recipe's rules."""
    client, _, shot = real
    repo = Path(__file__).resolve().parents[2]
    graph = json.loads((repo / "recipes" / "comfyui" / "plate_img2img.json").read_text(encoding="utf-8"))
    graph["1"]["inputs"]["ckpt_name"] = CHECKPOINT
    workfile = write(shot / "comfyui" / "sh010_plate.json", graph)
    (shot / "comfyui" / "sh010_plate.bjorn.json").write_text(
        (repo / "recipes" / "comfyui" / "plate_img2img.bjorn.json").read_text(encoding="utf-8"), encoding="utf-8"
    )
    plate = shot / "render" / "sh010_lighting.1001.exr"
    plate.parent.mkdir(parents=True)
    rng = np.random.default_rng(2)
    rgb = (rng.random((384, 512, 3), dtype=np.float32) * 0.6).astype(np.float16)
    channels = {f"ViewLayer.Combined.{c}": rgb[:, :, i].copy() for i, c in enumerate("RGB")}
    channels["ViewLayer.Combined.A"] = np.ones((384, 512), np.float16)
    with OpenEXR.File({"type": OpenEXR.scanlineimage}, channels) as exr:
        exr.write(str(plate))
    await client.result("scene.open", {"workfile": workfile}, key="open")
    queue = {
        "op": "queue_workflow", "workflow_uri": workfile, "input_plates": {"4": plate.as_posix()},
        "patches": [{"node_id": "2", "input": "text", "value": "a misty forest clearing at dawn"}],
    }
    run = await slow(client, "scene.mutate", {"ops": [queue]}, "run")
    assert run["outputs"][0]["derived_seeds"] == ["6.seed"]
    await client.result(
        "scene.validate",
        {"rules": ["output_resolution", "output_float", "not_blank", "colour_metadata"], "expected": {"resolution": [512, 384]}},
        key="validate",
    )
    await client.result("scene.mutate", {"ops": [{"op": "free_vram"}]}, key="free")
