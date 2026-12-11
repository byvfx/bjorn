"""Run inside Blender to write the files the blender-worker's tests open:

    blender --background --factory-startup --python blender_scene.py -- <folder> [sh010] [heavy] [library] [layout] [packed] [layout_saved]

(every file where none is named).

``<folder>/sh010.blend`` is a small shot with one thing wrong for each validation rule:

- scene ``Scene``, frames 1 to 250, no active camera (``camera``, ``frame_range``);
- collection ``layout`` with the mesh ``crate`` at scale 2, 1, 1 (``unapplied_transforms``), the
  empty ``locator`` and the camera ``shotcam``; collection ``props`` inside it with the mesh
  ``barrel``, whose material reads ``//tex/gone.png``, a file that is not there
  (``missing_textures``), and ``//tex/wood.png``, which is;
- the empty ``loose`` in the scene's own collection, and ``child`` parented to ``locator``.

``<folder>/heavy.blend`` has three hundred dense meshes: an animated export of it takes Blender
about half a millisecond a frame, so a long frame range is a call that runs as long as a test
needs it to.

``<folder>/library.blend`` has what the active scene does not hold: the collection ``lib``
(the mesh ``part``) that only the empty ``inst`` uses, as its instance, and a second scene
``other`` with the collection ``elsewhere`` (the mesh ``far``, whose material reads
``//tex/faraway.png``, a file that is not there). The active scene itself has nothing wrong
with its textures.

``<folder>/sh010_layout.blend`` is the layout scene of Phase 2's acceptance test
(``tests/e2e/phase2.bus.test.ts``). It passes the rules of the layout sweep's recipe: an
active camera (``shotcam``), no scaled mesh, and every texture on disk. It has two
collections to publish: ``layout`` (the mesh ``crate``, whose material's base colour reads
``//tex/planks.png``) and ``dressing`` (the mesh ``banner``, which reads
``//tex/banner.png``). Blender writes a texture's path into the USD file whether the image
is there or not (measured in 4.2 and 5.2), so the test breaks an asset path by deleting
``banner.png`` once ``dressing`` is published and before the USD agent reads the layer.

``layout_saved`` is an artist's save of that scene, made while a session has it open: the
file ``<folder>/sh010_layout.blend`` is opened, the mesh ``tower`` is added to the collection
``layout``, and the file is saved in place.
"""

import sys
from pathlib import Path

import bmesh
import bpy

folder = Path(sys.argv[sys.argv.index("--") + 1])
wanted = sys.argv[sys.argv.index("--") + 2 :] or ["sh010", "heavy", "crowded", "library", "layout", "packed"]
(folder / "tex").mkdir(parents=True, exist_ok=True)


def sphere(name: str, subdivisions: int = 1):
    mesh = bpy.data.meshes.new(name)
    build = bmesh.new()
    bmesh.ops.create_icosphere(build, subdivisions=subdivisions, radius=1.0)
    build.to_mesh(mesh)
    build.free()
    return mesh


def world(scene) -> None:
    """A world with a colour, as a scene made in Blender's window has one. An export turns it
    into a dome light whose texture Blender writes beside the file, unless told not to."""
    made = bpy.data.worlds.new("World")
    made.use_nodes = True
    made.node_tree.nodes["Background"].inputs["Color"].default_value = (0.05, 0.07, 0.1, 1.0)
    scene.world = made


def sh010() -> None:
    bpy.ops.wm.read_factory_settings(use_empty=True)
    scene = bpy.context.scene
    world(scene)
    layout = bpy.data.collections.new("layout")
    props = bpy.data.collections.new("props")
    scene.collection.children.link(layout)
    layout.children.link(props)

    crate = bpy.data.objects.new("crate", sphere("crate"))
    crate.scale = (2.0, 1.0, 1.0)
    locator = bpy.data.objects.new("locator", None)
    shotcam = bpy.data.objects.new("shotcam", bpy.data.cameras.new("shotcam"))
    for obj in (crate, locator, shotcam):
        layout.objects.link(obj)
    child = bpy.data.objects.new("child", None)
    child.parent = locator
    layout.objects.link(child)
    scene.collection.objects.link(bpy.data.objects.new("loose", None))

    wood = bpy.data.images.new("wood", 4, 4)
    wood.filepath_raw = str(folder / "tex" / "wood.png")
    wood.file_format = "PNG"
    wood.save()
    barrel = bpy.data.objects.new("barrel", sphere("barrel"))
    props.objects.link(barrel)
    material = bpy.data.materials.new("barrel")
    material.use_nodes = True
    barrel.data.materials.append(material)
    bpy.ops.wm.save_as_mainfile(filepath=str(folder / "sh010.blend"))
    for name in ("wood", "gone"):
        node = material.node_tree.nodes.new("ShaderNodeTexImage")
        image = bpy.data.images["wood"] if name == "wood" else bpy.data.images.new("gone", 4, 4)
        image.source = "FILE"
        image.filepath = f"//tex/{name}.png"
        node.image = image
    bpy.ops.wm.save_mainfile()


def heavy() -> None:
    bpy.ops.wm.read_factory_settings(use_empty=True)
    mesh = sphere("heavy", subdivisions=5)
    for number in range(300):
        bpy.context.scene.collection.objects.link(bpy.data.objects.new(f"heavy{number}", mesh.copy()))
    bpy.ops.wm.save_as_mainfile(filepath=str(folder / "heavy.blend"))


def crowded() -> None:
    """2,000 collections of ten objects each, on one mesh: what the context read's cost is
    measured on (ADR-034)."""
    bpy.ops.wm.read_factory_settings(use_empty=True)
    scene = bpy.context.scene
    mesh = sphere("crowd")
    for number in range(2000):
        collection = bpy.data.collections.new(f"set_{number:04d}")
        scene.collection.children.link(collection)
        for item in range(10):
            collection.objects.link(bpy.data.objects.new(f"prop_{number:04d}_{item}", mesh))
    bpy.ops.wm.save_as_mainfile(filepath=str(folder / "crowded.blend"))


def library() -> None:
    bpy.ops.wm.read_factory_settings(use_empty=True)
    scene = bpy.context.scene
    held = bpy.data.collections.new("set")
    scene.collection.children.link(held)
    held.objects.link(bpy.data.objects.new("floor", sphere("floor")))
    lib = bpy.data.collections.new("lib")
    lib.objects.link(bpy.data.objects.new("part", sphere("part")))
    inst = bpy.data.objects.new("inst", None)
    inst.instance_type = "COLLECTION"
    inst.instance_collection = lib
    scene.collection.objects.link(inst)
    other = bpy.data.scenes.new("other")
    elsewhere = bpy.data.collections.new("elsewhere")
    other.collection.children.link(elsewhere)
    far = bpy.data.objects.new("far", sphere("far"))
    elsewhere.objects.link(far)
    material = bpy.data.materials.new("far")
    material.use_nodes = True
    far.data.materials.append(material)
    bpy.ops.wm.save_as_mainfile(filepath=str(folder / "library.blend"))
    image = bpy.data.images.new("faraway", 4, 4)
    image.source = "FILE"
    image.filepath = "//tex/faraway.png"
    material.node_tree.nodes.new("ShaderNodeTexImage").image = image
    bpy.ops.wm.save_mainfile()


def layout() -> None:
    bpy.ops.wm.read_factory_settings(use_empty=True)
    scene = bpy.context.scene
    world(scene)
    shotcam = bpy.data.objects.new("shotcam", bpy.data.cameras.new("shotcam"))
    scene.collection.objects.link(shotcam)
    scene.camera = shotcam
    made = []
    for collection_name, name, texture in (("layout", "crate", "planks"), ("dressing", "banner", "banner")):
        collection = bpy.data.collections.new(collection_name)
        scene.collection.children.link(collection)
        obj = bpy.data.objects.new(name, sphere(name))
        collection.objects.link(obj)
        material = bpy.data.materials.new(name)
        material.use_nodes = True
        obj.data.materials.append(material)
        image = bpy.data.images.new(texture, 4, 4)
        image.filepath_raw = str(folder / "tex" / f"{texture}.png")
        image.file_format = "PNG"
        image.save()
        made.append((material, image, texture))
    bpy.ops.wm.save_as_mainfile(filepath=str(folder / "sh010_layout.blend"))
    for material, image, texture in made:
        image.source = "FILE"
        image.filepath = f"//tex/{texture}.png"
        node = material.node_tree.nodes.new("ShaderNodeTexImage")
        node.image = image
        # Linked to the surface: that is the texture an export names.
        surface = next(n for n in material.node_tree.nodes if n.type == "BSDF_PRINCIPLED")
        material.node_tree.links.new(node.outputs["Color"], surface.inputs["Base Color"])
    bpy.ops.wm.save_mainfile()


def packed() -> None:
    """``packed.blend``: collection ``set`` with the mesh ``label``, whose material reads an
    image packed into the ``.blend``. The file it was packed from is gone, as it is on any
    machine but the one that packed it: an export has no file to name for it. And collection
    ``tiled`` with the mesh ``wall``, whose image is the UDIM tiles ``tex/wall.1001.png`` and
    ``tex/wall.1002.png``."""
    bpy.ops.wm.read_factory_settings(use_empty=True)
    scene = bpy.context.scene
    collection = bpy.data.collections.new("set")
    scene.collection.children.link(collection)
    obj = bpy.data.objects.new("label", sphere("label"))
    collection.objects.link(obj)
    material = bpy.data.materials.new("label")
    material.use_nodes = True
    obj.data.materials.append(material)
    image = bpy.data.images.new("label", 4, 4)
    source = folder / "tex" / "label.png"
    image.filepath_raw = str(source)
    image.file_format = "PNG"
    image.save()
    bpy.ops.wm.save_as_mainfile(filepath=str(folder / "packed.blend"))
    image.source = "FILE"
    image.filepath = "//tex/label.png"
    node = material.node_tree.nodes.new("ShaderNodeTexImage")
    node.image = image
    surface = next(n for n in material.node_tree.nodes if n.type == "BSDF_PRINCIPLED")
    material.node_tree.links.new(node.outputs["Color"], surface.inputs["Base Color"])
    image.pack()
    # And collection ``tiled`` with the mesh ``wall``, whose image is two UDIM tiles on disk.
    for number in (1001, 1002):
        tile = bpy.data.images.new(f"tile{number}", 4, 4)
        tile.filepath_raw = str(folder / "tex" / f"wall.{number}.png")
        tile.file_format = "PNG"
        tile.save()
        bpy.data.images.remove(tile)
    tiles = bpy.data.images.load(str(folder / "tex" / "wall.1001.png"))
    tiles.source = "TILED"
    tiles.filepath = "//tex/wall.<UDIM>.png"
    tiles.reload()
    tiled = bpy.data.collections.new("tiled")
    scene.collection.children.link(tiled)
    wall = bpy.data.objects.new("wall", sphere("wall"))
    tiled.objects.link(wall)
    paint = bpy.data.materials.new("wall")
    paint.use_nodes = True
    wall.data.materials.append(paint)
    node = paint.node_tree.nodes.new("ShaderNodeTexImage")
    node.image = tiles
    surface = next(n for n in paint.node_tree.nodes if n.type == "BSDF_PRINCIPLED")
    paint.node_tree.links.new(node.outputs["Color"], surface.inputs["Base Color"])
    bpy.ops.wm.save_mainfile()
    source.unlink()


def layout_saved() -> None:
    bpy.ops.wm.open_mainfile(filepath=str(folder / "sh010_layout.blend"))
    tower = bpy.data.objects.new("tower", sphere("tower"))
    bpy.data.collections["layout"].objects.link(tower)
    bpy.ops.wm.save_mainfile()


for name in wanted:
    {
        "sh010": sh010, "heavy": heavy, "crowded": crowded, "library": library, "layout": layout,
        "packed": packed, "layout_saved": layout_saved,
    }[name]()
print("BLENDER_SCENE_WRITTEN", flush=True)
