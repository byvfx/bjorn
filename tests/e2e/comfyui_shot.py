"""Writes the files of a shot that the acceptance tests need and no Blender here makes.

For Phase 3: a render as Blender writes one (half-float layers, ``ViewLayer.Combined`` with HDR
values, depth beside it, no plain R, G, B) and the show's OCIO config, the ACES studio config
with its ``scene_linear`` role set to linear Rec.709, the space Blender renders in.

``python comfyui_shot.py --plate <file.exr> [--size W H] --ocio <config.ocio>``. Either may be
left out. The live run's shot got its config from this script too.

For the Nuke comp (``recipes/nuke_shot_comp.yaml``): the three inputs of
``recipes/nuke/shot_comp.py``'s graph, each of no more than two colours, so a comp of them can
be judged pixel by pixel:

``python comfyui_shot.py --comp-render <a.%04d.exr> --comp-plate <b.%04d.exr>
--comp-background <c.exr> [--comp-roto <d.%04d.exr>] [--clear-film] --frames FIRST LAST
[--missing FRAME] [--size W H]``

- the render, one file a frame, as Blender writes one without a transparent film: the layers
  ``ViewLayer.Combined`` (alpha 1 everywhere, the world's grey around the hero),
  ``ViewLayer.CryptoObject00`` (the hero's coverage split between its two ranks, green and
  alpha) and ``ViewLayer.Depth``. The hero is the left half of the frame. ``--missing`` leaves
  one frame out. With ``--clear-film`` it is one with a transparent film: nothing, alpha 0,
  around the hero;
- the plate, one plain RGBA file a frame; the background, one plain RGBA file;
- the client's roto (``recipes/nuke_shot_comp_roto.yaml``), one file a frame of the one channel
  ``V``, as Blender writes a grey EXR: 1, the background's, on the frame's last quarter.

The colours are ``HERO``, ``WORLD``, ``PLATE`` and ``BACKGROUND`` below, linear.
"""

from __future__ import annotations

import argparse
from pathlib import Path

import numpy as np
import OpenEXR
import PyOpenColorIO as ocio

SCENE_LINEAR = "Linear Rec.709 (sRGB)"
HERO = (0.8, 0.05, 0.05)
WORLD = (0.18, 0.18, 0.18)
PLATE = (0.05, 0.6, 0.05)
BACKGROUND = (0.05, 0.1, 0.7)
COVERAGE = (0.75, 0.25)
"""The hero's coverage in the cryptomatte's first two ranks: together, all of it."""


def write_plate(path: Path, width: int, height: int) -> None:
    rng = np.random.default_rng(11)
    rgb = rng.random((height, width, 3), dtype=np.float32)
    rgb[0, 0] = (16.0, 0.5, 0.25)  # a highlight past 1.0, which the boundary keeps
    channels = {f"ViewLayer.Combined.{c}": rgb[:, :, i].astype(np.float16) for i, c in enumerate("RGB")}
    channels["ViewLayer.Combined.A"] = np.ones((height, width), np.float16)
    channels["ViewLayer.Depth.Z"] = np.full((height, width), 12.5, np.float32)
    _write(path, channels)


def write_config(path: Path) -> None:
    config = ocio.Config.CreateFromFile("ocio://studio-config-latest")
    config.setRole("scene_linear", SCENE_LINEAR)
    config.validate()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(config.serialize(), encoding="utf-8")


def _write(path: Path, channels: dict[str, np.ndarray]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    out = OpenEXR.File({"compression": OpenEXR.ZIP_COMPRESSION, "type": OpenEXR.scanlineimage}, channels)
    out.write(str(path))


def _rgba(colour: tuple[float, float, float], width: int, height: int) -> dict[str, np.ndarray]:
    """One plain RGBA image of one colour."""
    channels = {c: np.full((height, width), v, np.float16) for c, v in zip("RGB", colour, strict=True)}
    channels["A"] = np.ones((height, width), np.float16)
    return channels


def write_roto(path: Path, width: int, height: int) -> None:
    roto = np.zeros((height, width), np.float16)
    roto[:, width * 3 // 4 :] = 1.0
    _write(path, {"V": roto})


def write_render(path: Path, width: int, height: int, clear_film: bool = False) -> None:
    hero = np.zeros((height, width), bool)
    hero[:, : width // 2] = True
    around = (0.0, 0.0, 0.0) if clear_film else WORLD
    channels = {
        f"ViewLayer.Combined.{c}": np.where(hero, inside, outside).astype(np.float16)
        for c, inside, outside in zip("RGB", HERO, around, strict=True)
    }
    alpha = hero if clear_film else np.ones((height, width))
    channels["ViewLayer.Combined.A"] = alpha.astype(np.float16)
    # A cryptomatte rank is an id (red, blue) and its coverage (green, alpha), 32-bit as Blender
    # writes them. The ids are any float: nothing here reads them.
    for c, value in zip("RGBA", (1.5e-12, COVERAGE[0], -2.25e-9, COVERAGE[1]), strict=True):
        channels[f"ViewLayer.CryptoObject00.{c}"] = np.where(hero, value, 0.0).astype(np.float32)
    channels["ViewLayer.Depth.Z"] = np.where(hero, 4.0, 1e10).astype(np.float32)
    _write(path, channels)


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--plate", type=Path)
    parser.add_argument("--size", type=int, nargs=2, default=(64, 48), metavar=("W", "H"))
    parser.add_argument("--ocio", type=Path)
    parser.add_argument("--comp-render", help="a file name with %%04d in it")
    parser.add_argument("--comp-plate", help="a file name with %%04d in it")
    parser.add_argument("--comp-background", type=Path)
    parser.add_argument("--comp-roto", help="a file name with %%04d in it")
    parser.add_argument("--clear-film", action="store_true")
    parser.add_argument("--frames", type=int, nargs=2, metavar=("FIRST", "LAST"))
    parser.add_argument("--missing", type=int)
    args = parser.parse_args()
    width, height = args.size
    if args.plate:
        write_plate(args.plate, width, height)
    if args.ocio:
        write_config(args.ocio)
    if (args.comp_render or args.comp_plate or args.comp_roto) and not args.frames:
        parser.error("--comp-render, --comp-plate and --comp-roto need --frames")
    for frame in range(args.frames[0], args.frames[1] + 1) if args.frames else ():
        if args.comp_render and frame != args.missing:
            write_render(Path(args.comp_render % frame), width, height, args.clear_film)
        if args.comp_plate:
            _write(Path(args.comp_plate % frame), _rgba(PLATE, width, height))
        if args.comp_roto:
            write_roto(Path(args.comp_roto % frame), width, height)
    if args.comp_background:
        _write(args.comp_background, _rgba(BACKGROUND, width, height))
    print("COMFYUI_SHOT_WRITTEN")


if __name__ == "__main__":
    main()
