"""Bjorn cockpit: the harness panel in Blender's 3D viewport sidebar (ADR-040).

``core`` has the logic and needs no Blender; ``ui`` draws, and is imported only when Blender
registers the add-on, so the logic's tests import this package under plain Python.
"""

bl_info = {
    "name": "Bjorn Cockpit",
    "description": "Send work to the Bjorn harness's agents for the open shot, and see what they do",
    "author": "Bjorn",
    "version": (0, 1, 0),
    "blender": (4, 2, 0),
    "location": "3D Viewport > Sidebar > Bjorn",
    "category": "Pipeline",
}


def register() -> None:
    from . import ui

    ui.register()


def unregister() -> None:
    from . import ui

    ui.unregister()
