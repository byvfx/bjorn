"""Install what the sidecar library needs and Blender's Python lacks (spec 6.9, ADR-031).

    uv run python packages/sidecars/blender-worker/install_deps.py [--blender PATH]

The packages go into ``.deps/py<major><minor>`` beside this file, one folder per Python
version, which ``worker.py`` puts on its path. Nothing in the Blender install is changed. The
versions are the ones ``uv.lock`` pins for the rest of the project, theirs and those of the
packages they bring with them, so both ends of the wire read a message with the same pydantic
and two machines install the same files.

Blender is ``--blender``, else ``VFX_BLENDER``, else ``blender`` on the PATH.
"""

from __future__ import annotations

import argparse
import os
import shutil
import subprocess
import sys
import tempfile
import tomllib
from pathlib import Path

HERE = Path(__file__).resolve().parent
REPO = HERE.parents[2]
PACKAGES = ("pydantic", "jsonschema")
"""What ``vfx_contracts`` imports; their own dependencies come with them."""
MARK = "VFX_BLENDER_PYTHON "


def deps_dir(version: tuple[int, int]) -> Path:
    return HERE / ".deps" / f"py{version[0]}{version[1]}"


def find_blender(given: str | None = None) -> str | None:
    return given or os.environ.get("VFX_BLENDER") or shutil.which("blender")


def blender_python(blender: str) -> tuple[str, tuple[int, int]]:
    """The Python inside ``blender``: its executable and its version."""
    expr = f"import sys; print('{MARK}' + sys.executable + '|%d|%d' % sys.version_info[:2])"
    done = subprocess.run(
        [blender, "--background", "--factory-startup", "--python-expr", expr],
        capture_output=True,
        text=True,
        check=False,
        timeout=120,
    )
    for line in done.stdout.splitlines():
        if line.startswith(MARK):
            executable, major, minor = line[len(MARK) :].rsplit("|", 2)
            return executable, (int(major), int(minor))
    raise RuntimeError(f"{blender} did not report its Python (exit code {done.returncode})")


def locked() -> dict[str, str]:
    """Every package ``uv.lock`` gives a version, by name."""
    lock = tomllib.loads((REPO / "uv.lock").read_text(encoding="utf-8"))
    return {
        package["name"]: package["version"] for package in lock["package"] if "version" in package
    }


def pinned() -> list[str]:
    versions = locked()
    return [f"{name}=={versions[name]}" for name in PACKAGES]


def install(blender: str) -> Path:
    executable, version = blender_python(blender)
    target = deps_dir(version)
    uv = shutil.which("uv")
    if uv is None:
        raise RuntimeError("uv is not on the PATH")
    with tempfile.TemporaryDirectory() as folder:
        # The lock as constraints: what pydantic and jsonschema depend on is pinned too.
        constraints = Path(folder) / "constraints.txt"
        lines = [f"{name}=={version}" for name, version in sorted(locked().items())]
        constraints.write_text("".join(f"{line}\n" for line in lines), encoding="utf-8")
        command = [uv, "pip", "install", "--quiet", "--python", executable, "--target", str(target)]
        subprocess.run([*command, "--constraint", str(constraints), *pinned()], check=True)
    return target


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n", 1)[0])
    parser.add_argument("--blender", help="the Blender executable (else VFX_BLENDER, else PATH)")
    args = parser.parse_args(argv)
    blender = find_blender(args.blender)
    if blender is None:
        parser.error("no Blender: pass --blender, set VFX_BLENDER, or put blender on the PATH")
    try:
        target = install(blender)
    except (OSError, RuntimeError, subprocess.SubprocessError) as error:
        print(f"could not install: {error}", file=sys.stderr)
        return 1
    print(f"installed {', '.join(pinned())} into {target}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
