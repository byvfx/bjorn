"""Run a sidecar process until it is told to stop."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import signal
import sys
import threading

from .config import SidecarConfig
from .server import SidecarServer
from .worker import SidecarWorker

log = logging.getLogger("vfx_sidecar")


async def serve(
    worker: SidecarWorker, config: SidecarConfig, *, stop: asyncio.Event | None = None
) -> None:
    """Listen until SIGINT or SIGTERM (or until ``stop`` is set, where the caller hears the
    signals itself), then cancel what is in flight and clean up."""
    server = SidecarServer(worker)
    if stop is None:
        stop = asyncio.Event()
        loop = asyncio.get_running_loop()
        for signum in (signal.SIGINT, signal.SIGTERM):
            # Windows has no loop signal handlers: Ctrl+C arrives as KeyboardInterrupt
            # instead.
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


def run_beside(worker: SidecarWorker, config: SidecarConfig) -> int:
    """``run`` for a DCC whose API is only safe on the process's main thread (Blender): the
    main thread runs the worker's DCC calls (``worker.dcc.run_forever``) and the server's loop
    runs on a thread beside it. Returns when the server has stopped."""
    logging.basicConfig(
        stream=sys.stderr,
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    dcc = worker.dcc
    if dcc is None:
        raise TypeError("run_beside needs a worker with a DccThread")
    ready = threading.Event()
    loops: list[tuple[asyncio.AbstractEventLoop, asyncio.Event]] = []
    codes: list[int] = []

    async def main() -> None:
        stop = asyncio.Event()
        loops.append((asyncio.get_running_loop(), stop))
        ready.set()
        await serve(worker, config, stop=stop)

    def server_thread() -> None:
        try:
            asyncio.run(main())
            codes.append(0)
        except (OSError, RuntimeError) as error:
            log.error("could not serve: %s", error)
            codes.append(1)
        except BaseException:
            log.exception("the server's thread ended on an error")
            codes.append(1)
        finally:
            ready.set()
            dcc.stop()  # the main thread leaves run_forever

    def request_stop(*_: object) -> None:
        for loop, stop in loops:
            with contextlib.suppress(RuntimeError):  # the loop is already closed
                loop.call_soon_threadsafe(stop.set)

    thread = threading.Thread(target=server_thread, name="sidecar-server")
    thread.start()
    ready.wait()
    with contextlib.suppress(ValueError, OSError):  # not the main thread, or no such signal
        signal.signal(signal.SIGTERM, request_stop)
    try:
        dcc.run_forever()
    except KeyboardInterrupt:
        pass
    finally:
        request_stop()
        thread.join(timeout=10.0)
    return codes[0] if codes else 1
