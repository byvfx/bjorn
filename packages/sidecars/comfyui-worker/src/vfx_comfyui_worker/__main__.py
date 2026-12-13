"""``comfyui-worker``: the ComfyUI sidecar (``uv run comfyui-worker --help``)."""

from __future__ import annotations

import os
from collections.abc import Sequence
from pathlib import Path

from vfx_sidecar_common import build_arg_parser, config_from_args, run

from .process import ComfyOptions
from .worker import ComfyUiWorker

FROM_ENVIRONMENT = {
    "comfyui_main": "VFX_COMFYUI",
    "comfyui_python": "VFX_COMFYUI_PYTHON",
    "comfyui_models_config": "VFX_COMFYUI_MODELS",
}
"""Where a flag left out is read from: the supervisor starts ``sidecar_cmd`` with the 6.1 flags
only, and these paths are the machine's, not the tracked ``agents.json``'s."""


def _from_environment(name: str) -> Path | None:
    value = os.environ.get(FROM_ENVIRONMENT[name], "").strip()
    return Path(value) if value else None


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_arg_parser(
        "comfyui-worker",
        "ComfyUI sidecar: runs a ComfyUI of its own, headless, and drives it over HTTP "
        "(spec section 6.12).",
    )
    parser.add_argument(
        "--comfyui-main",
        type=Path,
        metavar="PATH",
        help="main.py of the harness's own ComfyUI checkout, pinned to one commit "
        "(default: $VFX_COMFYUI)",
    )
    parser.add_argument(
        "--comfyui-python",
        type=Path,
        metavar="PATH",
        help="the Python of that checkout's own environment (default: $VFX_COMFYUI_PYTHON)",
    )
    parser.add_argument(
        "--comfyui-models-config",
        type=Path,
        metavar="PATH",
        help="an extra_model_paths.yaml naming the show's model folders "
        "(default: $VFX_COMFYUI_MODELS)",
    )
    parser.add_argument(
        "--comfyui-node-pack",
        action="append",
        default=[],
        metavar="FOLDER",
        help="a custom node folder reviewed for the show; repeatable. Every other one stays "
        "unloaded",
    )
    parser.add_argument(
        "--ocio-config",
        metavar="PATH",
        help="the show's OCIO config, the colour authority of the boundary: a .ocio file, or "
        "one built into OCIO (ocio://studio-config-latest) (default: $OCIO)",
    )
    args = parser.parse_args(argv)
    if args.dcc != "comfyui":
        parser.error("--dcc must be comfyui")
    for name in FROM_ENVIRONMENT:
        if getattr(args, name) is None:
            setattr(args, name, _from_environment(name))
    for name in ("comfyui_main", "comfyui_python"):
        flag = "--" + name.replace("_", "-")
        path = getattr(args, name)
        if path is None:
            parser.error(f"{flag} is needed, or ${FROM_ENVIRONMENT[name]}")
        if not path.is_file():
            parser.error(f"{flag} names no file")
    config = config_from_args(parser, args)
    # Absolute, every one: ComfyUI runs in its checkout's folder, where a relative path would
    # name another place than the worker's (and its --user-directory must be absolute).
    models_config = args.comfyui_models_config
    options = ComfyOptions(
        main=args.comfyui_main.resolve(),
        python=args.comfyui_python.absolute(),
        folder=Path(config.scratch_dir).resolve() / "comfyui",
        models_config=models_config.resolve() if models_config is not None else None,
        node_packs=tuple(args.comfyui_node_pack),
    )
    return run(ComfyUiWorker(config, options, ocio_config=args.ocio_config), config)


if __name__ == "__main__":
    raise SystemExit(main())
