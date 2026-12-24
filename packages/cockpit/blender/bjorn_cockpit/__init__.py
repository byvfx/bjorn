"""Bjorn cockpit: the harness panel in Blender's 3D viewport sidebar (ADR-040).

A Blender extension: what Blender shows of it is in ``blender_manifest.toml``. ``core`` has
the logic and needs no Blender; ``ui`` draws, and is imported only when Blender registers the
add-on, so the logic's tests import this package under plain Python.
"""


def register() -> None:
    from . import ui

    ui.register()


def unregister() -> None:
    from . import ui

    ui.unregister()
