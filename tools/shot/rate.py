"""A shot record's frame rate as Blender keeps it: a whole number over a base. No ``bpy`` in it, so
``shot_create.py`` uses it outside Blender and the tracking scripts beside it inside."""

from __future__ import annotations


def blender_rate(fps: float) -> tuple[int, float]:
    """``(fps, fps_base)``: 24 is 24 over 1, and 23.976 is 24 over 1.001, as Blender's own preset
    has it. Any other rate is the nearest whole number over what makes it exact."""
    whole = max(1, round(fps))
    base = whole / fps
    return whole, 1.001 if abs(base - 1.001) < 5e-5 else base
