"""What Nuke runs (spec 6.13, ADR-044):

    nuke -t packages/sidecars/nuke-worker/worker.py <the 6.1 flags>

with ``--indie`` before ``-t`` where the licence is Nuke Indie's. Nuke's Python has neither the
sidecar library nor pydantic. This file puts on the path the project's own packages, from this
checkout, and the folder ``install_deps.py`` filled for this Python version; nothing is
installed into Nuke. Then it hands over to ``vfx_nuke_worker.main``. The process's exit code is
the worker's (measured: ``sys.exit(7)`` in a ``-t`` script is Nuke's exit code 7).
"""

import sys
import traceback
from pathlib import Path

HERE = Path(__file__).resolve().parent
REPO = HERE.parents[2]


def main() -> int:
    argv = sys.argv[1:]
    major, minor = sys.version_info[:2]
    deps = HERE / ".deps" / f"py{major}{minor}"
    if not (deps / "pydantic").is_dir():
        print(
            f"nuke-worker: its dependencies are not installed for Python {major}.{minor}. "
            "Run: uv run python packages/sidecars/nuke-worker/install_deps.py --nuke <this Nuke>",
            file=sys.stderr,
        )
        return 1
    sys.path[:0] = [
        str(HERE),
        str(REPO / "packages" / "sidecars" / "common-py" / "src"),
        str(REPO / "packages" / "contracts" / "python"),
        str(deps),
    ]
    from vfx_nuke_worker.main import main as run_worker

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
