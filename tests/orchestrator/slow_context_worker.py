"""The OpenUSD worker with one read that fails: what the host's tests of a context read that
fails after a mutation run (spec 6.9, ADR-034).

The second ``dcc_context`` read of a process (the first follows the open, the second the
first mutation) sleeps ``STALL_S`` seconds on the DCC thread, or with ``--crash`` ends the
process there. Once per scratch dir: a marker file says it has been done, so the respawned
worker answers at once.

Run as a process: ``python slow_context_worker.py [--crash] <the 6.1 flags>``.
"""

from __future__ import annotations

import os
import sys
import time

from vfx_contracts.rpc_protocol import SceneInspectParams, SceneInspectResult
from vfx_sidecar_common import CallContext, build_arg_parser, config_from_args, run
from vfx_usd_worker.worker import UsdWorker

STALL_S = 15.0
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
    CRASH = "--crash" in argv
    parser = build_arg_parser("slow-context-worker")
    args = parser.parse_args([flag for flag in argv if flag != "--crash"])
    config = config_from_args(parser, args)
    return run(SlowContextWorker(config), config)


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
