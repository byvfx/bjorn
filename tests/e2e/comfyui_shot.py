"""Writes what Phase 3's acceptance needs of a shot that has no Blender here: a render as
Blender writes one (half-float layers, ``ViewLayer.Combined`` with HDR values, depth beside
it, no plain R, G, B) and the show's OCIO config, the ACES studio config with its
``scene_linear`` role set to linear Rec.709, the space Blender renders in.

``python comfyui_shot.py --plate <file.exr> [--size W H] --ocio <config.ocio>``. Either may be
left out. The live run's shot got its config from this script too."""

from __future__ import annotations

import argparse
from pathlib import Path

import numpy as np
import OpenEXR
import PyOpenColorIO as ocio

SCENE_LINEAR = "Linear Rec.709 (sRGB)"


def write_plate(path: Path, width: int, height: int) -> None:
    rng = np.random.default_rng(11)
    rgb = rng.random((height, width, 3), dtype=np.float32)
    rgb[0, 0] = (16.0, 0.5, 0.25)  # a highlight past 1.0, which the boundary keeps
    channels = {f"ViewLayer.Combined.{c}": rgb[:, :, i].astype(np.float16) for i, c in enumerate("RGB")}
    channels["ViewLayer.Combined.A"] = np.ones((height, width), np.float16)
    channels["ViewLayer.Depth.Z"] = np.full((height, width), 12.5, np.float32)
    path.parent.mkdir(parents=True, exist_ok=True)
    out = OpenEXR.File({"compression": OpenEXR.ZIP_COMPRESSION, "type": OpenEXR.scanlineimage}, channels)
    out.write(str(path))


def write_config(path: Path) -> None:
    config = ocio.Config.CreateFromFile("ocio://studio-config-latest")
    config.setRole("scene_linear", SCENE_LINEAR)
    config.validate()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(config.serialize(), encoding="utf-8")


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--plate", type=Path)
    parser.add_argument("--size", type=int, nargs=2, default=(64, 48), metavar=("W", "H"))
    parser.add_argument("--ocio", type=Path)
    args = parser.parse_args()
    if args.plate:
        write_plate(args.plate, *args.size)
    if args.ocio:
        write_config(args.ocio)
    print("COMFYUI_SHOT_WRITTEN")


if __name__ == "__main__":
    main()
