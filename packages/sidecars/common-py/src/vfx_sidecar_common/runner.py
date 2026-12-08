"""Run a sidecar process until it is told to stop."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import signal
import sys

from .config import SidecarConfig
from .server import SidecarServer
from .worker import SidecarWorker

log = logging.getLogger("vfx_sidecar")


async def serve(worker: SidecarWorker, config: SidecarConfig) -> None:
    """Listen until SIGINT or SIGTERM, then cancel what is in flight and clean up."""
    server = SidecarServer(worker)
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for signum in (signal.SIGINT, signal.SIGTERM):
        # Windows has no loop signal handlers: Ctrl+C arrives as KeyboardInterrupt instead.
        with contextlib.suppress(NotImplementedError):
            loop.add_signal_handler(signum, stop.set)
    endpoint = await server.start(config)
    log.info("%s sidecar for %s listening on %s", config.dcc, config.shot, endpoint)
    try:
        await stop.wait()
    finally:
        await server.close()
        log.info("%s sidecar for %s stopped", config.dcc, config.shot)


def run(worker: SidecarWorker, config: SidecarConfig) -> int:
    """The body of a sidecar's ``main()``. Logs go to stderr; stdout stays unused."""
    logging.basicConfig(
        stream=sys.stderr,
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    try:
        asyncio.run(serve(worker, config))
    except KeyboardInterrupt:
        pass
    except (OSError, RuntimeError) as error:  # the address is taken, no Unix sockets here, ...
        log.error("could not serve: %s", error)
        return 1
    return 0
