"""Run inside Nuke to read a movie back: what it is and the colour at some of its pixels.

    nuke [--indie] -t tests/e2e/nuke_movie.py <x>x<y> [<x>x<y> ...] <movie>

The movie goes last: Nuke keeps for itself the arguments at the end of the command line that
read as a frame range. The last line printed is ``NUKE_MOVIE <json>``: the codec, the size, the
frame rate, the frames (first and last as the file has them) and, at the first frame and at the
last, the red, green and blue at each pixel asked for, as Nuke's Read gives them back (in its
default colourspace for the file, so close to the linear values the movie was written from).
"""

import json
import sys

import nuke

*POINTS, MOVIE = sys.argv[1:]
points = [tuple(int(n) for n in point.split("x")) for point in POINTS]

nuke.scriptClear()
nuke.tcl("Read {inputs 0 name movie}")
nuke.knob("movie.file", MOVIE.replace("\\", "/"))
# One Node object, for what TCL does not give: the file's own frames and its metadata. (Nuke
# Indie hands out ten.)
read = nuke.toNode("movie")
frames = read.frameRange()
first, last = frames.first(), frames.last()
# A Read given its file by name keeps its frame range 1 to 1 (measured): the file's goes in.
nuke.knob("movie.first", str(first))
nuke.knob("movie.last", str(last))
meta = read.metadata()


def pixels(frame):
    nuke.frame(frame)
    rgb = ("red", "green", "blue")
    return [[float(nuke.tcl(f"sample movie {c} {x} {y}")) for c in rgb] for x, y in points]


found = {
    "codec": meta.get("quicktime/codec_name"),
    "width": meta.get("input/width"),
    "height": meta.get("input/height"),
    "fps": meta.get("input/frame_rate"),
    "first": first,
    "last": last,
    "pixels": {str(first): pixels(first), str(last): pixels(last)},
}
print("\nNUKE_MOVIE " + json.dumps(found), flush=True)
