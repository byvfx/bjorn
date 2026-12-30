"""Write a shot's comp script, the workfile ``recipes/nuke_shot_comp.yaml`` drives (with
``--roto``, ``recipes/nuke_shot_comp_roto.yaml``). Run inside the Nuke that will open it, since
an Indie licence writes ``.nkind`` and opens nothing else:

    nuke [--indie] -t recipes/nuke/shot_comp.py --out <folder>/<shot>_comp --frames 1001-1024
        --size 640x360 [--fps 24] [--beauty ViewLayer_Combined]
        [--matte ViewLayer_CryptoObject00 | --roto forward.v]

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

With ``--roto`` the background is keyed in by the client's roto instead, a matte that is 1 where
the background goes. There is a fourth Read, ``roto``; ``plate_over`` is the plate over the
background everywhere but in the roto; and ``render_over`` is the beauty over that by its own
alpha (Merge), so the render has a transparent film: its alpha has the hero's shadow in it, which
a cryptomatte has not. No cryptomatte is read. ``--roto`` takes the matte's channel as Nuke names
it, since a client's file may have it in any (measured, Nuke Indie 17.1v3): ``forward.v`` for the
one channel ``V`` of a grey EXR from Blender, ``rgba.red`` for ``Y`` or an RGB matte,
``rgba.alpha`` for one in the alpha. A roto without that channel gives the plate with no
background and no error, so name the channel in the ``expected_aovs`` rule, with its Read
(``roto.rgba.red``): another Read may have an ``rgba`` one. The Read is ``raw``: a matte is no
colour, and Nuke would take an 8-bit one for sRGB, which makes 0.22 of an edge's 0.5. The roto has
to be of the plate's size: nothing here scales it, and no rule compares the two.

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
CHANNEL = re.compile(rf"({NAME.pattern})\.{NAME.pattern}")
RGBA = ("red", "green", "blue", "alpha")


def arguments(argv):
    parser = argparse.ArgumentParser(prog="shot_comp.py")
    parser.add_argument("--out", required=True, help="the script's path without its extension")
    parser.add_argument("--frames", required=True, help="FIRST-LAST, e.g. 1001-1024")
    parser.add_argument("--size", required=True, help="WIDTHxHEIGHT, e.g. 640x360")
    parser.add_argument("--fps", default="24")
    parser.add_argument("--beauty", default="ViewLayer_Combined", help="the render's beauty layer")
    keys = parser.add_mutually_exclusive_group()
    keys.add_argument(
        "--matte", default="ViewLayer_CryptoObject00", help="the render's cryptomatte layer"
    )
    keys.add_argument("--roto", help="key by the client's roto: its channel, e.g. forward.v")
    args = parser.parse_args(argv)
    frames, size = FRAMES.fullmatch(args.frames), SIZE.fullmatch(args.size)
    if frames is None or int(frames[1]) > int(frames[2]):
        parser.error(f"--frames is FIRST-LAST with FIRST <= LAST, not {args.frames!r}")
    if size is None:
        parser.error(f"--size is WIDTHxHEIGHT, not {args.size!r}")
    for flag in ("beauty", "matte"):
        if not NAME.fullmatch(getattr(args, flag)):
            parser.error(f"--{flag} is a layer's name: letters, digits and _")
    if args.roto is not None and not CHANNEL.fullmatch(args.roto):
        parser.error(f"--roto is a channel as Nuke names it, e.g. forward.v, not {args.roto!r}")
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
    if args.roto is None:
        over = (
            ("crypto", "Shuffle", ("render",), {"in": args.matte}),
            ("matte", "Expression", ("crypto",), {"expr3": "clamp(green+alpha)"}),
            ("plate_over", "Keymix", ("background", "plate", "matte"), keymix),
            ("render_over", "Keymix", ("plate_over", "beauty", "matte"), keymix),
        )
    else:
        outside = {"channels": "rgb", "maskChannel": args.roto, "invertMask": "true"}
        over = (
            ("roto", "Read", (), {**span, "raw": "true"}),
            ("plate_over", "Keymix", ("background", "plate", "roto"), outside),
            ("render_over", "Merge2", ("plate_over", "beauty"), {"operation": "over"}),
        )
    return (
        ("root", None, (), {
            "first_frame": first, "last_frame": last, "fps": args.fps,
            "format": f"{width} {height} 0 0 {width} {height} 1 shot_{width}x{height}",
        }),
        ("background", "Read", (), span),
        ("plate", "Read", (), span),
        ("render", "Read", (), span),
        ("beauty", "Shuffle", ("render",), {"in": args.beauty}),
        *over,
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
    layers = {args.beauty: [f"{args.beauty}.{c}" for c in RGBA]}
    if args.roto is None:
        layers[args.matte] = [f"{args.matte}.{c}" for c in RGBA]
    else:
        layers.setdefault(CHANNEL.fullmatch(args.roto)[1], []).append(args.roto)
    for layer, channels in layers.items():
        nuke.tcl(f"add_layer {{{layer} {' '.join(channels)}}}")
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
