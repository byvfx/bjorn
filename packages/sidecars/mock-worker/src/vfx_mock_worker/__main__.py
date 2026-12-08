"""``mock-worker``: the deterministic in-memory sidecar (``uv run mock-worker --help``)."""

from __future__ import annotations

import os
from collections.abc import Sequence

from vfx_sidecar_common import build_arg_parser, config_from_args, run

from .faults import Fault, FaultPlan
from .worker import MockWorker

FAULTS_ENV = "MOCK_WORKER_FAULTS"


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_arg_parser(
        "mock-worker",
        "Deterministic in-memory sidecar for CI and unit tests (spec section 6).",
    )
    known = ", ".join(fault.value for fault in Fault)
    parser.add_argument(
        "--fault",
        action="append",
        default=[],
        metavar="NAME[:COUNT]",
        help=f"inject a fault ({known}), every time or COUNT times; repeatable. "
        f"{FAULTS_ENV} takes the same specs, comma-separated",
    )
    parser.add_argument(
        "--step-delay-ms",
        type=int,
        default=0,
        metavar="MS",
        help="pause between a cook's progress steps, to hold the mutation lock (default 0)",
    )
    args = parser.parse_args(argv)
    config = config_from_args(parser, args)
    specs = [spec for spec in os.environ.get(FAULTS_ENV, "").split(",") if spec.strip()]
    try:
        faults = FaultPlan([*specs, *args.fault])
    except ValueError as error:
        parser.error(str(error))
    if args.step_delay_ms < 0:
        parser.error("--step-delay-ms must not be negative")
    worker = MockWorker(config, faults=faults, step_delay_s=args.step_delay_ms / 1000)
    return run(worker, config)


if __name__ == "__main__":
    raise SystemExit(main())
