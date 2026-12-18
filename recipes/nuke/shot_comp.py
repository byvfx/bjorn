"""Write a shot's comp script, the workfile ``recipes/nuke_shot_comp.yaml`` drives. Run inside
the Nuke that will open it, since an Indie licence writes ``.nkind`` and opens nothing else:

    nuke [--indie] -t recipes/nuke/shot_comp.py --out <folder>/<shot>_comp --frames 1001-1024
        --size 640x360 [--fps 24] [--beauty ViewLayer_Combined] [--matte ViewLayer_CryptoObject00]

writes ``<out>.nkind`` on Indie, ``<out>.nk`` otherwise, makes its folder, and refuses to write
over a file that is there. The last line printed is ``SHOT_COMP_WRITTEN <path>``; on a failure
the exit code is 1, and 2 for a flag it cannot read. Nuke keeps for itself the arguments at the
end of the command line that read as a frame range (``1001-1024``, ``24``: measured), so such a
value goes before another flag, or as ``--frames=1001-1024``.

The graph: the Reads ``background``, ``plate`` and ``render``; the render's beauty layer and its
cryptomatte layer each shuffled to rgba (``beauty``, ``crypto``); the matte, the coverage of the
cryptomatte's first two ranks (green and alpha), as an Expression on ``crypto`` (``matte``),
since a Blender render without a transparent film has no alpha to use; the plate over the
background through the matte (Keymix ``plate_over``), the beauty over that through it
(``render_over``); and one Write ``out``, an H.264 movie, so the preview a person approves and
the movie published come from one node with the same settings.

The Reads name no file and read the shot's range: an agent that leaves one out fails the
``read_files`` rule instead of comping an old version. Without a file Nuke knows none of the
render's layers, and a Shuffle set to a layer Nuke does not know holds ``none``, so both layers
are declared first; the Shuffles' knobs then keep them declared in the saved script. An
Expression's channel names would not, which is why the matte is worked out on ``crypto``'s rgba
(measured, Nuke Indie 17.0v3: with the matte an Expression on the render's own channels, the
script opened again does not know the cryptomatte layer, the matte logs an error until the
render's channels are read, and a ``sample`` of it gives no matte; a render of ``out`` is right
either way).

Everything is made by name through TCL, as the nuke-worker does: Indie hands Python ten
``Node`` objects (``packages/sidecars/nuke-worker/vfx_nuke_worker/script.py``).
"""

import argparse
import os
import re
import sys

import nuke

NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
FRAMES = re.compile(r"(-?[0-9]+)-(-?[0-9]+)")
SIZE = re.compile(r"([1-9][0-9]*)x([1-9][0-9]*)")
RGBA = ("red", "green", "blue", "alpha")


def arguments(argv):
    parser = argparse.ArgumentParser(prog="shot_comp.py")
    parser.add_argument("--out", required=True, help="the script's path without its extension")
    parser.add_argument("--frames", required=True, help="FIRST-LAST, e.g. 1001-1024")
    parser.add_argument("--size", required=True, help="WIDTHxHEIGHT, e.g. 640x360")
    parser.add_argument("--fps", default="24")
    parser.add_argument("--beauty", default="ViewLayer_Combined", help="the render's beauty layer")
    parser.add_argument(
        "--matte", default="ViewLayer_CryptoObject00", help="the render's cryptomatte layer"
    )
    args = parser.parse_args(argv)
    frames, size = FRAMES.fullmatch(args.frames), SIZE.fullmatch(args.size)
    if frames is None or int(frames[1]) > int(frames[2]):
        parser.error(f"--frames is FIRST-LAST with FIRST <= LAST, not {args.frames!r}")
    if size is None:
        parser.error(f"--size is WIDTHxHEIGHT, not {args.size!r}")
    for flag in ("beauty", "matte"):
        if not NAME.fullmatch(getattr(args, flag)):
            parser.error(f"--{flag} is a layer's name: letters, digits and _")
    try:
        if float(args.fps) <= 0:
            raise ValueError
    except ValueError:
        parser.error(f"--fps is a number above 0, not {args.fps!r}")
    return args, (frames[1], frames[2]), (size[1], size[2])


def graph(args, frames, size):
    """Each node as (name, class, inputs, knobs), in the order it is made."""
    first, last = frames
    width, height = size
    span = {"first": first, "last": last}
    keymix = {"channels": "rgb", "maskChannel": "rgba.alpha"}
    return (
        ("root", None, (), {
            "first_frame": first, "last_frame": last, "fps": args.fps,
            "format": f"{width} {height} 0 0 {width} {height} 1 shot_{width}x{height}",
        }),
        ("background", "Read", (), span),
        ("plate", "Read", (), span),
        ("render", "Read", (), span),
        ("beauty", "Shuffle", ("render",), {"in": args.beauty}),
        ("crypto", "Shuffle", ("render",), {"in": args.matte}),
        ("matte", "Expression", ("crypto",), {"expr3": "clamp(green+alpha)"}),
        ("plate_over", "Keymix", ("background", "plate", "matte"), keymix),
        ("render_over", "Keymix", ("plate_over", "beauty", "matte"), keymix),
        ("out", "Write", ("render_over",), {
            "file_type": "mov", "mov64_codec": "h264", "mov64_fps": args.fps,
        }),
    )  # fmt: skip


def put(name, knob, value):
    nuke.knob(f"{name}.{knob}", value)
    held = nuke.knob(f"{name}.{knob}")
    if held != value:
        raise RuntimeError(f"{name}.{knob} holds {held!r} after it was set to {value!r}")


def build(args, frames, size):
    nuke.scriptClear()
    for layer in (args.beauty, args.matte):
        channels = " ".join(f"{layer}.{c}" for c in RGBA)
        nuke.tcl(f"add_layer {{{layer} {channels}}}")
    for name, kind, inputs, knobs in graph(args, frames, size):
        if kind is not None:
            nuke.tcl(f"{kind} {{inputs 0 name {name}}}")
            if nuke.tcl(f"class {name}") != kind:
                raise RuntimeError(f"Nuke made no {kind} named {name}")
        for index, source in enumerate(inputs):
            nuke.tcl(f"input {name} {index} {source}")
        for knob, value in knobs.items():
            put(name, knob, value)


def main(argv):
    args, frames, size = arguments(argv)
    path = args.out.replace("\\", "/") + (".nkind" if nuke.env["indie"] else ".nk")
    if os.path.exists(path):
        raise RuntimeError(f"{path} is there already: a comp script is not written over")
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    build(args, frames, size)
    nuke.scriptSaveAs(path, overwrite=1)
    # Nuke ends a progress line without a newline.
    print(f"\nSHOT_COMP_WRITTEN {path}", flush=True)


try:
    main(sys.argv[1:])
except SystemExit:
    raise
except BaseException as error:  # noqa: BLE001 - any failure is the exit code's to say
    print(f"\nshot_comp.py: {error}", file=sys.stderr, flush=True)
    sys.exit(1)
