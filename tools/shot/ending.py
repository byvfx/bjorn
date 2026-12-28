"""How a tracking script that Blender runs ends. No ``bpy`` in it, so it is tested outside Blender."""

from __future__ import annotations

import sys
import traceback
from collections.abc import Callable


def end(main: Callable[[list[str]], int]) -> None:
    """Runs ``main`` on what comes after ``--`` and leaves with its code. Left to itself, Blender
    leaves with 0 after a script's error. What stopped a script is on a line of its own that starts
    with ``STOPPED``, which ``track_run.ps1`` shows."""
    try:
        code = main(sys.argv[sys.argv.index("--") + 1 :] if "--" in sys.argv else [])
    except SystemExit as stop:
        print(f"STOPPED: {stop}", file=sys.stderr)
        code = 1
    except Exception as error:  # noqa: BLE001 - any of them, or the exit code would say it went well
        traceback.print_exc()
        print(f"STOPPED: {type(error).__name__}: {error}", file=sys.stderr)
        code = 1
    sys.stdout.flush()
    sys.exit(code)
