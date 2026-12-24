"""Pack the cockpit as a Blender extension (Preferences > Get Extensions > Install from Disk).

    uv run python packages/cockpit/blender/make_zip.py --out <folder> [--agents <file> ...]

The zip holds the package with its ``blender_manifest.toml`` at the top, as Blender's own
``extension build`` lays it out, and ``defaults.json``: the folder settings a fresh install
starts with. The Bjorn folder defaults to the checkout this script is in; the others are
left empty (the checkout's own) unless a flag names them. A value the artist saved in the
add-on's settings wins over its default, and an extension installed over itself keeps them.
"""

from __future__ import annotations

import argparse
import json
import os
import zipfile
from pathlib import Path

PACKAGE = "bjorn_cockpit"
HERE = Path(__file__).resolve().parent
CHECKOUT = HERE.parents[2]
FIELDS = ("repo", "node", "agents", "path_map", "recipes", "logs")


def make_zip(out_dir: Path, defaults: dict[str, str] | None = None) -> Path:
    unknown = sorted(set(defaults or {}) - set(FIELDS))
    if unknown:
        raise ValueError(f"no such setting: {', '.join(unknown)}")
    source = HERE / PACKAGE
    out_dir.mkdir(parents=True, exist_ok=True)
    target = out_dir / f"{PACKAGE}.zip"
    with zipfile.ZipFile(target, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.write(source / "blender_manifest.toml", "blender_manifest.toml")
        for path in sorted(source.rglob("*.py")):
            archive.write(path, path.relative_to(source).as_posix())
        archive.writestr("defaults.json", json.dumps({k: v for k, v in (defaults or {}).items() if v}, indent=2) + "\n")
    return target


def main(argv: list[str] | None = None) -> Path:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--out", required=True, type=Path, help="the folder the zip is written to")
    parser.add_argument("--repo", default=str(CHECKOUT), help="the Bjorn folder (default: this checkout)")
    parser.add_argument("--node", default="", help="the Node that runs the bjorn command (default: node)")
    for name in ("agents", "path_map", "recipes", "logs"):
        parser.add_argument(f"--{name.replace('_', '-')}", dest=name, default="", help=f"the {name} setting")
    args = parser.parse_args(argv)
    # Made whole but not resolved: a link (a version manager's Node shim) is kept as named.
    absolute = lambda value: os.path.abspath(value) if value else ""  # noqa: E731
    defaults = {name: absolute(getattr(args, name)) for name in ("repo", "agents", "path_map", "recipes", "logs")}
    # A name is looked for on the PATH; a path is made whole here, since the command runs in
    # the Bjorn folder and Blender anywhere.
    defaults["node"] = absolute(args.node) if "/" in args.node or os.sep in args.node else args.node
    return make_zip(args.out, defaults)


if __name__ == "__main__":
    print(main())
