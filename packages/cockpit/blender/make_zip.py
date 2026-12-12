"""Pack the cockpit add-on as a zip Blender installs (Preferences > Add-ons > Install from Disk).

    uv run python packages/cockpit/blender/make_zip.py --out <folder>
"""

from __future__ import annotations

import argparse
import zipfile
from pathlib import Path

PACKAGE = "bjorn_cockpit"


def make_zip(out_dir: Path) -> Path:
    source = Path(__file__).resolve().parent / PACKAGE
    out_dir.mkdir(parents=True, exist_ok=True)
    target = out_dir / f"{PACKAGE}.zip"
    with zipfile.ZipFile(target, "w", zipfile.ZIP_DEFLATED) as archive:
        for path in sorted(source.rglob("*.py")):
            archive.write(path, Path(PACKAGE) / path.relative_to(source))
    return target


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", required=True, type=Path, help="the folder the zip is written to")
    print(make_zip(parser.parse_args().out))
