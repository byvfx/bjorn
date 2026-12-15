"""The worker's ``main``: the standard flags, then the server beside Nuke's main thread."""

from __future__ import annotations

import logging
import sys
from collections.abc import Sequence

from vfx_sidecar_common import build_arg_parser, config_from_args, run_beside

from .worker import NukeWorker


def main(argv: Sequence[str]) -> int:
    parser = build_arg_parser(
        "nuke-worker",
        "Nuke sidecar: nodes by name, script checkpoints, Write renders (spec section 6.13).",
    )
    args = parser.parse_args(argv)
    if args.dcc != "nuke":
        parser.error("--dcc must be nuke")
    config = config_from_args(parser, args)
    # Nuke has given Python's root logger a handler of its own by now (measured, 17.0v3: the
    # server's "listening on" line never reached stderr), so the runner's basicConfig would do
    # nothing. The worker's log goes to stderr, as every sidecar's.
    logging.basicConfig(
        stream=sys.stderr,
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
        force=True,
    )
    # A node made off Nuke's main thread cannot be found by name (measured, ADR-044): the main
    # thread runs the DCC calls, the server's loop runs beside it.
    return run_beside(NukeWorker(config), config)
