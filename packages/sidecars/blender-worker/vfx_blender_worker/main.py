"""The worker's ``main``: the standard flags, then the server beside Blender's main thread."""

from __future__ import annotations

from collections.abc import Sequence

from vfx_sidecar_common import build_arg_parser, config_from_args, run_beside

from .worker import BlenderWorker


def main(argv: Sequence[str]) -> int:
    parser = build_arg_parser(
        "blender-worker",
        "Blender sidecar: datablocks by kind and name, .blend checkpoints, USD export "
        "(spec section 6.9).",
    )
    args = parser.parse_args(argv)
    if args.dcc != "blender":
        parser.error("--dcc must be blender")
    config = config_from_args(parser, args)
    # bpy belongs to the main thread: it runs the DCC calls, the server's loop runs beside it.
    return run_beside(BlenderWorker(config), config)
