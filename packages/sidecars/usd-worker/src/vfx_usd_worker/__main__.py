"""``usd-worker``: the OpenUSD sidecar (``uv run usd-worker --help``)."""

from __future__ import annotations

from collections.abc import Sequence

from vfx_sidecar_common import build_arg_parser, config_from_args, run

from .worker import UsdWorker


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_arg_parser(
        "usd-worker",
        "OpenUSD sidecar: edits staged on an anonymous layer, committed as a new file "
        "(spec section 6.9).",
    )
    args = parser.parse_args(argv)
    if args.dcc != "usd":
        parser.error("--dcc must be usd")
    config = config_from_args(parser, args)
    return run(UsdWorker(config), config)


if __name__ == "__main__":
    raise SystemExit(main())
