"""``comfyui-worker``: the ComfyUI sidecar (``uv run comfyui-worker --help``)."""

from __future__ import annotations

from collections.abc import Sequence
from pathlib import Path

from vfx_sidecar_common import build_arg_parser, config_from_args, run

from .process import ComfyOptions
from .worker import ComfyUiWorker


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_arg_parser(
        "comfyui-worker",
        "ComfyUI sidecar: runs a ComfyUI of its own, headless, and drives it over HTTP "
        "(spec section 6.12).",
    )
    parser.add_argument(
        "--comfyui-main",
        required=True,
        type=Path,
        metavar="PATH",
        help="main.py of the harness's own ComfyUI checkout, pinned to one commit",
    )
    parser.add_argument(
        "--comfyui-python",
        required=True,
        type=Path,
        metavar="PATH",
        help="the Python of that checkout's own environment",
    )
    parser.add_argument(
        "--comfyui-models-config",
        type=Path,
        metavar="PATH",
        help="an extra_model_paths.yaml naming the show's model folders",
    )
    parser.add_argument(
        "--comfyui-node-pack",
        action="append",
        default=[],
        metavar="FOLDER",
        help="a custom node folder reviewed for the show; repeatable. Every other one stays "
        "unloaded",
    )
    args = parser.parse_args(argv)
    if args.dcc != "comfyui":
        parser.error("--dcc must be comfyui")
    for flag, path in (("--comfyui-main", args.comfyui_main), ("--comfyui-python", args.comfyui_python)):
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
    return run(ComfyUiWorker(config, options), config)


if __name__ == "__main__":
    raise SystemExit(main())
