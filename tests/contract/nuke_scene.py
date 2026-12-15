"""Run inside Nuke to write the files the nuke-worker's tests open:

    nuke [--indie] -t tests/contract/nuke_scene.py <folder>

Everything is made by name through TCL, as the worker does: Nuke Indie hands Python ten
``Node`` objects. The scripts are saved by the Nuke that will open them, since an Indie
licence writes ``.nkind`` and opens nothing else. In ``<folder>``:

- ``plates/plate.1001.exr`` to ``1005``: 64 x 48, the layers ``rgba``, ``depth`` and ``beauty``;
- ``sh010``: the Read ``plate`` of them, ``grade`` on it, the Write ``out`` on that, a Blur
  ``loose`` connected to nothing, and the group ``grp`` with the Blur ``inner`` in it; the
  script's range is 1001 to 1005;
- ``broken``: the same, and the Read ``gone`` of files that are not there;
- ``ranged``: ``sh010`` with the Read's ``first`` and the script's ``last_frame`` written
  as expressions that give the same numbers;
- ``crowded``: 2,000 Reads and a Write;
- ``heavy``: the Write ``slow`` on a blur that takes a good part of a second a frame.

The last line printed is ``NUKE_SCENE_WRITTEN <extension>``.
"""

import os
import sys

import nuke

FOLDER = sys.argv[1].replace("\\", "/")
EXT = ".nkind" if nuke.env["indie"] else ".nk"
PLATE = FOLDER + "/plates/plate.%04d.exr"
TINY = "64 48 0 0 64 48 1 tiny"
os.makedirs(FOLDER + "/plates", exist_ok=True)


def save(name):
    nuke.scriptSaveAs(FOLDER + "/" + name + EXT, overwrite=1)


def start():
    nuke.scriptClear()
    nuke.knob("root.format", TINY)
    nuke.knob("root.first_frame", "1001")
    nuke.knob("root.last_frame", "1005")


# The plates: a checkerboard, its red copied into depth.Z and its colour into a layer made here.
start()
nuke.tcl("add_layer {beauty beauty.red beauty.green beauty.blue}")
nuke.tcl("CheckerBoard2 {inputs 0 name checker}")
nuke.tcl("Shuffle {inputs 0 name to_depth}")
nuke.tcl("input to_depth 0 checker")
nuke.knob("to_depth.out", "depth")
nuke.tcl("Shuffle {inputs 0 name to_beauty}")
nuke.tcl("input to_beauty 0 to_depth")
nuke.knob("to_beauty.out", "beauty")
nuke.tcl("Write {inputs 0 name plates file_type exr}")
nuke.tcl("input plates 0 to_beauty")
nuke.knob("plates.channels", "all")
nuke.knob("plates.file", PLATE)
nuke.execute("plates", 1001, 1005)


def shot():
    start()
    nuke.tcl("Read {inputs 0 name plate}")
    nuke.knob("plate.file", PLATE)
    nuke.knob("plate.first", "1001")
    nuke.knob("plate.last", "1005")
    nuke.tcl("Grade {inputs 0 name grade}")
    nuke.tcl("input grade 0 plate")
    nuke.knob("grade.white", "1.5")
    nuke.tcl("Write {inputs 0 name out file_type exr}")
    nuke.tcl("input out 0 grade")
    nuke.tcl("Blur {inputs 0 name loose}")
    nuke.knob("loose.size", "2")
    nuke.tcl("Group {inputs 0 name grp}")
    nuke.tcl("Blur {inputs 0 name inner}")
    nuke.tcl("end_group")


shot()
save("sh010")
nuke.tcl("Read {inputs 0 name gone}")
nuke.knob("gone.file", FOLDER + "/plates/gone.%04d.exr")
nuke.knob("gone.first", "1")
nuke.knob("gone.last", "3")
save("broken")

shot()
nuke.tcl("knob plate.first {{1000+1}}")
nuke.tcl("knob root.last_frame {{1000+5}}")
save("ranged")

start()
nuke.tcl(
    "for {set i 0} {$i < 2000} {incr i} "
    '{Read "inputs 0 name [format read_%04d $i] file ' + PLATE + ' first 1001 last 1005"}'
)
nuke.tcl("Write {inputs 0 name out file_type exr}")
nuke.tcl("input out 0 read_0000")
save("crowded")

start()
nuke.knob("root.format", "4096 3112 0 0 4096 3112 1 big")
nuke.knob("root.first_frame", "1")
nuke.knob("root.last_frame", "100000")
nuke.tcl("Noise {inputs 0 name noise}")
nuke.tcl("Blur {inputs 0 name blur}")
nuke.tcl("input blur 0 noise")
nuke.knob("blur.size", "300")
nuke.tcl("Write {inputs 0 name slow file_type exr}")
nuke.tcl("input slow 0 blur")
save("heavy")

# Nuke ends a render's progress line without a newline.
print("\nNUKE_SCENE_WRITTEN " + EXT, flush=True)
