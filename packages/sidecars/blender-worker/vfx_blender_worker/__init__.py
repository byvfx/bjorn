"""vfx_blender_worker: the Blender sidecar (spec 6.9, ADR-031). It runs inside Blender
(``worker.py`` beside this package is what ``blender --background --python`` is given), so
``bpy`` is imported by its modules and nothing here can be imported outside Blender."""

VERSION = "0.1.0"
