"""Install what the sidecar library needs and Nuke's Python lacks (spec 6.13, ADR-044).

    uv run python packages/sidecars/nuke-worker/install_deps.py [--nuke PATH] [--nuke-arg=--indie]

The packages go into ``.deps/py<major><minor>`` beside this file, one folder per Python
version, which ``worker.py`` puts on its path. Nothing in the Nuke install is changed. The
versions are the ones ``uv.lock`` pins for the rest of the project, theirs and those of the
packages they bring with them, so both ends of the wire read a message with the same pydantic.

Nuke is ``--nuke``, else ``VFX_NUKE``, else ``nuke`` on the PATH. The flags Nuke itself needs
to start (``--indie`` on an Indie licence) are ``--nuke-arg``, else ``VFX_NUKE_ARGS``. Nuke is
started once, to ask its Python's version: the wheels are chosen for that version, and no
interpreter of Nuke's installs anything (measured, Nuke 17.0v3: Python 3.11.11, and the
packages import inside ``Nuke -t``).
"""

from __future__ import annotations

import argparse
import os
import shlex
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
MARK = "VFX_NUKE_PYTHON "


def deps_dir(version: tuple[int, int]) -> Path:
    return HERE / ".deps" / f"py{version[0]}{version[1]}"


def find_nuke(given: str | None = None) -> str | None:
    return given or os.environ.get("VFX_NUKE") or shutil.which("nuke")


def nuke_args(given: list[str] | None = None) -> list[str]:
    """The flags this Nuke needs to start at all: ``--indie`` where the licence is Indie's."""
    if given:
        return list(given)
    return shlex.split(os.environ.get("VFX_NUKE_ARGS", ""))


def nuke_python(nuke: str, args: list[str]) -> tuple[int, int]:
    """The version of the Python inside ``nuke``. Raises ``RuntimeError``, with the last of
    what Nuke said, when Nuke does not run a script: no licence, or a build past its date."""
    with tempfile.TemporaryDirectory() as folder:
        script = Path(folder) / "python_version.py"
        script.write_text(
            f"import sys\nprint('{MARK}%d|%d' % sys.version_info[:2], flush=True)\n",
            encoding="utf-8",
        )
        try:
            done = subprocess.run(
                [nuke, *args, "-t", str(script)],
                capture_output=True,
                text=True,
                check=False,
                timeout=180,
                stdin=subprocess.DEVNULL,
            )
        except subprocess.TimeoutExpired:
            raise RuntimeError(f"{nuke} did not answer in 180 s") from None
    for line in done.stdout.splitlines():
        if line.startswith(MARK):
            major, minor = line[len(MARK) :].split("|")
            return int(major), int(minor)
    said = " | ".join((done.stdout + done.stderr).strip().splitlines()[-4:])
    raise RuntimeError(f"{nuke} ran no script (exit code {done.returncode}): {said[:400]}")


def locked() -> dict[str, str]:
    """Every package ``uv.lock`` gives a version, by name."""
    lock = tomllib.loads((REPO / "uv.lock").read_text(encoding="utf-8"))
    return {
        package["name"]: package["version"] for package in lock["package"] if "version" in package
    }


def pinned() -> list[str]:
    versions = locked()
    return [f"{name}=={versions[name]}" for name in PACKAGES]


def install(nuke: str, args: list[str]) -> Path:
    version = nuke_python(nuke, args)
    target = deps_dir(version)
    uv = shutil.which("uv")
    if uv is None:
        raise RuntimeError("uv is not on the PATH")
    with tempfile.TemporaryDirectory() as folder:
        # The lock as constraints: what pydantic and jsonschema depend on is pinned too.
        constraints = Path(folder) / "constraints.txt"
        lines = [f"{name}=={pin}" for name, pin in sorted(locked().items())]
        constraints.write_text("".join(f"{line}\n" for line in lines), encoding="utf-8")
        command = [
            uv, "pip", "install", "--quiet",
            "--python-version", f"{version[0]}.{version[1]}",
            "--target", str(target),
        ]  # fmt: skip
        subprocess.run([*command, "--constraint", str(constraints), *pinned()], check=True)
    return target


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n", 1)[0])
    parser.add_argument("--nuke", help="the Nuke executable (else VFX_NUKE, else PATH)")
    parser.add_argument(
        "--nuke-arg",
        action="append",
        default=[],
        metavar="FLAG",
        help="a flag Nuke needs to start, as --nuke-arg=--indie; repeatable (else VFX_NUKE_ARGS)",
    )
    args = parser.parse_args(argv)
    nuke = find_nuke(args.nuke)
    if nuke is None:
        parser.error("no Nuke: pass --nuke, set VFX_NUKE, or put nuke on the PATH")
    try:
        target = install(nuke, nuke_args(args.nuke_arg))
    except (OSError, RuntimeError, subprocess.SubprocessError) as error:
        print(f"could not install: {error}", file=sys.stderr)
        return 1
    print(f"installed {', '.join(pinned())} into {target}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
