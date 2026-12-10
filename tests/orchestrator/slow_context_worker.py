"""The OpenUSD worker with one read that fails: what the host's tests of a context read that
fails after a mutation run (spec 6.9, ADR-034).

The second ``dcc_context`` read of a process (the first follows the open, the second the
first mutation) sleeps ``STALL_S`` seconds on the DCC thread, or with ``--crash`` ends the
process there. Once per scratch dir: a marker file says it has been done, so the respawned
worker answers at once.

With ``--gate <file>`` the respawned worker (the one that finds the marker) does not start
listening until that file exists: a test holds the respawn back until the event's try is
over, or lets it through, and so chooses which of the host's two recoveries it sees.

Run as a process: ``python slow_context_worker.py [--crash] [--gate <file>] <the 6.1 flags>``.
"""

from __future__ import annotations

import os
import sys
import time
from pathlib import Path

from vfx_contracts.rpc_protocol import SceneInspectParams, SceneInspectResult
from vfx_sidecar_common import CallContext, build_arg_parser, config_from_args, run
from vfx_usd_worker.worker import UsdWorker

STALL_S = 15.0
GATE_S = 60.0
MARKER = "stalled-once"
CRASH = False


class SlowContextWorker(UsdWorker):
    _context_reads = 0

    def _scene_inspect(self, params: SceneInspectParams, ctx: CallContext) -> SceneInspectResult:
        if params.target == "/" and params.fields == ["dcc_context"]:
            self._context_reads += 1
            marker = self.config.scratch_dir / MARKER
            if self._context_reads == 2 and not marker.exists():
                marker.write_text("stalled", encoding="utf-8")
                if CRASH:
                    os._exit(13)
                time.sleep(STALL_S)
        return super()._scene_inspect(params, ctx)


def main(argv: list[str]) -> int:
    global CRASH
    flags = list(argv)
    CRASH = "--crash" in flags
    gate: Path | None = None
    if "--gate" in flags:
        at = flags.index("--gate")
        gate = Path(flags[at + 1])
        del flags[at : at + 2]
    parser = build_arg_parser("slow-context-worker")
    args = parser.parse_args([flag for flag in flags if flag != "--crash"])
    config = config_from_args(parser, args)
    if gate is not None and (config.scratch_dir / MARKER).exists():
        end = time.monotonic() + GATE_S
        while not gate.exists() and time.monotonic() < end:
            time.sleep(0.05)
    return run(SlowContextWorker(config), config)


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
