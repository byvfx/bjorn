"""vfx_nuke_worker: the Nuke sidecar (spec 6.13, ADR-044). It runs inside Nuke's terminal mode
(``worker.py`` beside this package is what ``nuke -t`` is given). ``frames`` and ``knobs`` have
no ``nuke`` in them and import anywhere; the other modules import ``nuke``."""

VERSION = "0.1.0"
