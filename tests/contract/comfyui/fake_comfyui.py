"""A fake ComfyUI for the ComfyUI worker's tests: started as ComfyUI is (``python main.py
--listen --port ... --output-directory ...``), it answers the shapes measured on ComfyUI 0.44.0
(spec 6.12, ``C:\\BjornLive\\tools\\comfy_probe1.py`` to ``4``) and nothing more.

It knows the node classes of ``object_info.json`` beside it, checks a prompt as ComfyUI does
(an unknown class, a value not in a list, a missing input, a file not in the input folder, no
output node), and "runs" one by writing a small image whose pixels come from the sampler's
seed, so the same graph and seed give the same bytes. A graph sent again unchanged runs
nothing and its history names the earlier file, as measured.

Faults, set by a test with ``POST /fake/faults {"name": count}`` (count -1 is every run):
``oom`` (an ``execution_error`` of ``torch.OutOfMemoryError``), ``error`` (another
``execution_error``), ``slow`` (each step takes 0.2 s), ``exit`` (the process ends in the
middle of a run), ``black`` (the image is solid black), ``nan`` (a NaN pixel),
``slow_prompt`` (``/prompt`` takes 1 s before it queues the prompt), ``late_history`` (the
history is written 0.5 s after ``execution_success``, as ComfyUI can), ``no_history`` (none
is written). ``POST /fake/models
{"name"}`` adds a checkpoint, as a file dropped into a model folder does. ``GET /fake/state`` says what it was
sent. ``FAKE_COMFYUI_START_DELAY`` (seconds) holds its start, as a cold ComfyUI's 40 s does. It
writes its process id to ``fake.pid`` in its user folder.
"""

from __future__ import annotations

import argparse
import asyncio
import copy
import json
import os
import sys
import time
import uuid
from pathlib import Path
from typing import Any

import numpy as np
import OpenEXR
from aiohttp import WSMsgType, web
from PIL import Image

OBJECT_INFO = json.loads((Path(__file__).with_name("object_info.json")).read_text(encoding="utf-8"))
OUTPUT_CLASSES = {"SaveImage", "SaveImageAdvanced"}
DEFAULT_SIZE = (48, 64)  # height, width


def _now_ms() -> int:
    return int(time.time() * 1000)


def _is_link(value: Any) -> bool:
    return isinstance(value, list) and len(value) == 2 and isinstance(value[0], str)


class Fake:
    def __init__(self, folders: dict[str, Path]) -> None:
        self.folders = folders
        self.sockets: dict[str, web.WebSocketResponse] = {}
        self.history: dict[str, dict[str, Any]] = {}
        self.faults: dict[str, int] = {}
        self.prompts: list[dict[str, Any]] = []
        self.frees: list[dict[str, Any]] = []
        self.interrupted: set[str] = set()
        self.known: set[str] = set()
        """Queued or running: what /interrupt can stop, as in ComfyUI."""
        self.last: tuple[str, dict[str, Any]] | None = None
        """The last graph run, and its outputs: ComfyUI's cache."""
        self.counters: dict[str, int] = {}
        self.queue: asyncio.Queue[tuple[str, dict[str, Any], str]] = asyncio.Queue()

    def fault(self, name: str) -> bool:
        left = self.faults.get(name, 0)
        if left == 0:
            return False
        if left > 0:
            self.faults[name] = left - 1
        return True

    # --- checking a prompt, as ComfyUI's validate_prompt does ---

    def refuse(self, prompt: dict[str, Any]) -> dict[str, Any] | None:
        for node_id, node in prompt.items():
            if node.get("class_type") not in OBJECT_INFO:
                return {
                    "error": {
                        "type": "missing_node_type",
                        "message": f"Node '{node.get('class_type')}' not found. The custom node may not be installed.",
                        "details": f"Node ID '#{node_id}'",
                        "extra_info": {"node_id": node_id, "class_type": node.get("class_type"), "node_title": node.get("class_type")},
                    },
                    "node_errors": {},
                }
        outputs = [n for n, node in prompt.items() if node["class_type"] in OUTPUT_CLASSES]
        if not outputs:
            return {"error": {"type": "prompt_no_outputs", "message": "Prompt has no outputs", "details": "", "extra_info": {}}, "node_errors": {}}
        node_errors: dict[str, Any] = {}
        for node_id, node in prompt.items():
            errors = self._node_errors(node)
            if errors:
                node_errors[node_id] = {"errors": errors, "dependent_outputs": outputs, "class_type": node["class_type"]}
        if node_errors:
            return {
                "error": {"type": "prompt_outputs_failed_validation", "message": "Prompt outputs failed validation", "details": "", "extra_info": {}},
                "node_errors": node_errors,
            }
        return None

    def _node_errors(self, node: dict[str, Any]) -> list[dict[str, Any]]:
        info = OBJECT_INFO[node["class_type"]]
        errors = []
        for name, spec in (info["input"].get("required") or {}).items():
            value = node["inputs"].get(name)
            if value is None:
                errors.append({"type": "required_input_missing", "message": "Required input is missing", "details": name, "extra_info": {"input_name": name}})
                continue
            if _is_link(value):
                continue
            options = spec[1] if len(spec) > 1 else {}
            if options.get("image_upload"):
                if not (self.folders["input"] / str(value)).is_file():
                    errors.append({"type": "custom_validation_failed", "message": "Custom validation failed for node", "details": f"{name} - Invalid image file: {value}", "extra_info": {"input_name": name}})
                continue
            listed = spec[0] if isinstance(spec[0], list) else None
            if listed is not None and value not in listed:
                errors.append({"type": "value_not_in_list", "message": "Value not in list", "details": f"{name}: '{value}' not in {listed}", "extra_info": {"input_name": name, "input_config": spec, "received_value": value}})
            if spec[0] in ("INT", "FLOAT") and isinstance(options.get("max"), int | float) and value > options["max"]:
                errors.append({"type": "value_bigger_than_max", "message": "Value bigger than max", "details": name, "extra_info": {"input_name": name}})
        return errors

    # --- running one ---

    async def send(self, client_id: str, kind: str, data: dict[str, Any]) -> None:
        ws = self.sockets.get(client_id)
        if ws is not None and not ws.closed:
            await ws.send_json({"type": kind, "data": data})

    async def worker(self) -> None:
        while True:
            prompt_id, prompt, client_id = await self.queue.get()
            try:
                await self.execute(prompt_id, prompt, client_id)
            except Exception as error:  # noqa: BLE001 - a fake's bug must show, not hang the test
                print(f"fake ComfyUI: {error!r}", file=sys.stderr, flush=True)

    async def execute(self, prompt_id: str, prompt: dict[str, Any], client_id: str) -> None:
        messages: list[list[Any]] = []

        async def say(kind: str, data: dict[str, Any], keep: bool = True) -> None:
            data = {"prompt_id": prompt_id, **data}
            if keep:
                messages.append([kind, {**data, "timestamp": _now_ms()}])
            await self.send(client_id, kind, data)

        def record(status: str, completed: bool, outputs: dict[str, Any]) -> None:
            self.history[prompt_id] = {
                "prompt": [len(self.history), prompt_id, prompt, {"client_id": client_id}, []],
                "outputs": outputs,
                "status": {"status_str": status, "completed": completed, "messages": messages},
                "meta": {},
            }

        await say("execution_start", {})
        key = json.dumps(prompt, sort_keys=True)
        if self.last is not None and self.last[0] == key:
            # Nothing changed: ComfyUI runs nothing and writes no file (measured).
            await say("execution_cached", {"nodes": sorted(prompt)})
            await say("execution_success", {})
            record("success", True, copy.deepcopy(self.last[1]))
            return
        await say("execution_cached", {"nodes": []})
        sampler = next((n for n, node in prompt.items() if node["class_type"] == "KSampler"), None)
        steps = int(prompt[sampler]["inputs"].get("steps", 4)) if sampler else 1
        slow = self.fault("slow")
        for step in range(1, steps + 1):
            if prompt_id in self.interrupted:
                await say("execution_interrupted", {"node_id": sampler, "node_type": "KSampler", "executed": []})
                record("error", False, {})
                return
            if step == 2 and self.fault("exit"):
                os._exit(3)
            if step == 2 and self.fault("oom"):
                await say("execution_error", self._error(sampler, "torch.OutOfMemoryError", "Allocation on device"))
                record("error", False, {})
                return
            if step == 2 and self.fault("error"):
                await say("execution_error", self._error(sampler, "RuntimeError", "mat1 and mat2 shapes cannot be multiplied\n  at line 3"))
                record("error", False, {})
                return
            await say("progress", {"value": step, "max": steps, "node": sampler or "1"}, keep=False)
            await asyncio.sleep(0.2 if slow else 0.001)
        outputs = {}
        seed = int(prompt[sampler]["inputs"].get("seed", 0)) if sampler else 0
        black = self.fault("black")
        for node_id, node in sorted(prompt.items()):
            if node["class_type"] in OUTPUT_CLASSES:
                outputs[node_id] = {"images": [self._save(prompt, node, seed, black)]}
                await say("executed", {"node": node_id, "output": outputs[node_id]}, keep=False)
        await say("execution_success", {})
        # ComfyUI sends this from inside the run and writes the history after (task_done).
        if self.fault("no_history"):
            return
        if self.fault("late_history"):
            await asyncio.sleep(0.5)
        record("success", True, outputs)
        self.last = (key, copy.deepcopy(outputs))

    @staticmethod
    def _error(node_id: str | None, kind: str, message: str) -> dict[str, Any]:
        return {
            "node_id": node_id, "node_type": "KSampler", "executed": [],
            "exception_message": message, "exception_type": kind, "traceback": [], "current_inputs": {}, "current_outputs": {},
        }

    def _size(self, prompt: dict[str, Any]) -> tuple[int, int]:
        for node in prompt.values():
            if node["class_type"] == "EmptyLatentImage":
                return int(node["inputs"]["height"]), int(node["inputs"]["width"])
            if node["class_type"] == "LoadImage":
                path = self.folders["input"] / node["inputs"]["image"]
                if path.suffix.lower() == ".exr":
                    with OpenEXR.File(str(path)) as exr:
                        plane = next(iter(exr.parts[0].channels.values())).pixels
                    return int(plane.shape[0]), int(plane.shape[1])
                with Image.open(path) as image:
                    return image.height, image.width
        return DEFAULT_SIZE

    def _save(self, prompt: dict[str, Any], node: dict[str, Any], seed: int, black: bool) -> dict[str, Any]:
        prefix = str(node["inputs"].get("filename_prefix", "ComfyUI"))
        subfolder, _, stem = prefix.rpartition("/")
        exr = node["class_type"] == "SaveImageAdvanced" and node["inputs"].get("format") == "exr"
        suffix = "exr" if exr else "png"
        count = self.counters.get(prefix, 0) + 1
        self.counters[prefix] = count
        name = f"{stem}_{count:05d}_.{suffix}"
        folder = self.folders["output"] / subfolder
        folder.mkdir(parents=True, exist_ok=True)
        height, width = self._size(prompt)
        rng = np.random.default_rng(seed)
        pixels = np.zeros((height, width, 3), np.float32) if black else rng.random((height, width, 3), dtype=np.float32)
        if self.fault("nan"):
            pixels[0, 0, 0] = np.nan
        if exr:
            half = node["inputs"].get("format.bit_depth") == "16-bit float"
            planes = pixels.astype(np.float16 if half else np.float32)
            channels = {name: planes[:, :, i].copy() for i, name in enumerate("RGB")}
            with OpenEXR.File({"compression": OpenEXR.ZIP_COMPRESSION, "type": OpenEXR.scanlineimage}, channels) as out:
                out.write(str(folder / name))
        else:
            Image.fromarray((pixels * 255).astype(np.uint8)).save(folder / name)
        return {"filename": name, "subfolder": subfolder, "type": "output", "metadata": {"kind": "image", "width": width, "height": height}}


def control_routes(routes: web.RouteTableDef, fake: Fake) -> None:
    """The fake's own endpoints, which a test calls and ComfyUI has not."""

    @routes.post("/fake/faults")
    async def faults(request: web.Request) -> web.Response:
        fake.faults.update({str(k): int(v) for k, v in (await request.json()).items()})
        return web.Response()

    @routes.post("/fake/models")
    async def models(request: web.Request) -> web.Response:
        name = (await request.json())["name"]
        OBJECT_INFO["CheckpointLoaderSimple"]["input"]["required"]["ckpt_name"][0].append(name)
        return web.Response()

    @routes.get("/fake/state")
    async def state(request: web.Request) -> web.Response:
        return web.json_response({"prompts": fake.prompts, "frees": fake.frees, "interrupted": sorted(fake.interrupted)})


def build_app(fake: Fake) -> web.Application:
    routes = web.RouteTableDef()

    @routes.get("/system_stats")
    async def system_stats(request: web.Request) -> web.Response:
        return web.json_response({
            "system": {"os": sys.platform, "comfyui_version": "0.44.0", "python_version": sys.version, "pytorch_version": "fake"},
            "devices": [{"name": "fake", "type": "cuda", "index": 0, "vram_total": 12 * 2**30, "vram_free": 3 * 2**30, "torch_vram_total": 0, "torch_vram_free": 0}],
        })

    @routes.get("/object_info")
    async def object_info(request: web.Request) -> web.Response:
        return web.json_response(OBJECT_INFO)

    @routes.post("/prompt")
    async def prompt(request: web.Request) -> web.Response:
        body = await request.json()
        graph = body.get("prompt") or {}
        fake.prompts.append(graph)
        refusal = fake.refuse(graph)
        if refusal is not None:
            return web.json_response(refusal, status=400)
        prompt_id = str(body.get("prompt_id") or uuid.uuid4())
        if fake.fault("slow_prompt"):
            await asyncio.sleep(1.0)
        fake.known.add(prompt_id)
        fake.queue.put_nowait((prompt_id, graph, str(body.get("client_id", ""))))
        return web.json_response({"prompt_id": prompt_id, "number": len(fake.prompts), "node_errors": {}})

    @routes.get("/history/{prompt_id}")
    async def history(request: web.Request) -> web.Response:
        prompt_id = request.match_info["prompt_id"]
        entry = fake.history.get(prompt_id)
        return web.json_response({prompt_id: entry} if entry else {})

    @routes.post("/interrupt")
    async def interrupt(request: web.Request) -> web.Response:
        body = await request.json()
        if body.get("prompt_id") in fake.known:  # one it has not been sent yet stops nothing
            fake.interrupted.add(str(body["prompt_id"]))
        return web.Response()

    @routes.post("/queue")
    async def queue(request: web.Request) -> web.Response:
        return web.Response()

    @routes.post("/free")
    async def free(request: web.Request) -> web.Response:
        fake.frees.append(await request.json())
        return web.Response()

    @routes.get("/ws")
    async def ws(request: web.Request) -> web.WebSocketResponse:
        socket = web.WebSocketResponse()
        await socket.prepare(request)
        client_id = request.query.get("clientId", "")
        fake.sockets[client_id] = socket
        await socket.send_json({"type": "status", "data": {"status": {"exec_info": {"queue_remaining": 0}}, "sid": client_id}})
        async for message in socket:
            if message.type == WSMsgType.ERROR:
                break
        return socket

    control_routes(routes, fake)
    app = web.Application()
    app.add_routes(routes)
    return app


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--listen", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8188)
    for name in ("input", "output", "temp", "user"):
        parser.add_argument(f"--{name}-directory", type=Path, required=True)
    args, _ = parser.parse_known_args()  # the flags it has no use for are ComfyUI's own
    time.sleep(float(os.environ.get("FAKE_COMFYUI_START_DELAY", "0")))
    fake = Fake({"input": args.input_directory, "output": args.output_directory})
    # For a test that kills the worker and looks for this process after it.
    args.user_directory.mkdir(parents=True, exist_ok=True)
    (args.user_directory / "fake.pid").write_text(str(os.getpid()), encoding="utf-8")

    async def start(app: web.Application) -> None:
        app["worker"] = asyncio.create_task(fake.worker())

    app = build_app(fake)
    app.on_startup.append(start)
    print(f"To see the GUI go to: http://{args.listen}:{args.port}", flush=True)
    web.run_app(app, host=args.listen, port=args.port, print=None)


if __name__ == "__main__":
    main()
