"""What Blender runs (spec 6.9, ADR-031):

    blender --background --python packages/sidecars/blender-worker/worker.py -- <the 6.1 flags>

Blender's Python has neither the sidecar library nor pydantic. This file puts on the path the
project's own packages, from this checkout, and the folder ``install_deps.py`` filled for this
Python version; nothing is installed into Blender. Then it hands over to
``vfx_blender_worker.main``. The process's exit code is the worker's: Blender would exit 0
after a script that raised.
"""

import sys
import traceback
from pathlib import Path

HERE = Path(__file__).resolve().parent
REPO = HERE.parents[2]


def main() -> int:
    argv = sys.argv[sys.argv.index("--") + 1 :] if "--" in sys.argv else []
    major, minor = sys.version_info[:2]
    deps = HERE / ".deps" / f"py{major}{minor}"
    if not (deps / "pydantic").is_dir():
        print(
            f"blender-worker: its dependencies are not installed for Python {major}.{minor}. "
            "Run: uv run python packages/sidecars/blender-worker/install_deps.py "
            "--blender <this Blender>",
            file=sys.stderr,
        )
        return 1
    sys.path[:0] = [
        str(HERE),
        str(REPO / "packages" / "sidecars" / "common-py" / "src"),
        str(REPO / "packages" / "contracts" / "python"),
        str(deps),
    ]
    from vfx_blender_worker.main import main as run_worker

    return run_worker(argv)


try:
    code = main()
except SystemExit as stop:  # argparse: a wrong flag is exit code 2
    code = stop.code if isinstance(stop.code, int) else 1
except BaseException:  # noqa: BLE001 - whatever it is, the exit code must say it failed
    traceback.print_exc()
    code = 1
sys.stderr.flush()
sys.exit(code)
