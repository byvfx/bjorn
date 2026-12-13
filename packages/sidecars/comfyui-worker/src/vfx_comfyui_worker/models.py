"""The model files a run loads, and their sha256 for the snapshot (spec 6.12).

ComfyUI names a model by its path below one of its model folders (``ckpt_name``), and says
nothing of where that folder is. The worker knows the folders it gave ComfyUI: the checkout's
own ``models/`` and those of ``--extra-model-paths-config``, read as ComfyUI reads them. A
model's hash is taken once per file and kept with its size and time of change (5.4 s for a
6.6 GB checkpoint, measured), in a file in the scratch dir that outlives a respawn.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
from pathlib import Path
from typing import Any

import yaml

__all__ = ["ModelFiles"]

log = logging.getLogger("vfx_sidecar")

HASH_FILE = "model-hashes.json"
CHUNK = 8 * 1024 * 1024


ALIASES = {"unet": "diffusion_models", "clip": "text_encoders"}
"""ComfyUI's old names of two categories (``folder_paths.map_legacy``)."""

CATEGORIES_OF_INPUT = {
    "ckpt_name": ("checkpoints",),
    "vae_name": ("vae",),
    "lora_name": ("loras",),
    "unet_name": ("diffusion_models",),
    "clip_name": ("text_encoders", "clip_vision"),
    "control_net_name": ("controlnet",),
    "model_name": ("upscale_models",),
    "style_model_name": ("style_models",),
    "gligen_name": ("gligen",),
    "hypernetwork_name": ("hypernetworks",),
}
"""The model categories a core loader's input names its file in. ComfyUI's ``/object_info``
does not say; a name is only unique within its category (``checkpoints/m.safetensors`` and
``vae/m.safetensors`` are two files)."""


def category(name: str) -> str:
    return ALIASES.get(name, name)


def model_folders(checkout: Path, config: Path | None) -> list[tuple[str, Path]]:
    """Every folder ComfyUI looks for models in, with its category, the checkout's own first."""
    folders: list[tuple[str, Path]] = []
    models = checkout / "models"
    if models.is_dir():
        folders += sorted((category(entry.name), entry) for entry in models.iterdir() if entry.is_dir())
    if config is None:
        return folders
    try:
        document = yaml.safe_load(config.read_text(encoding="utf-8"))
    except (OSError, yaml.YAMLError):
        log.error("could not read the model paths config %s", config)
        return folders
    if not isinstance(document, dict):
        return folders
    for entry in document.values():
        if not isinstance(entry, dict):
            continue
        base = Path(str(entry.get("base_path") or config.parent))
        if not base.is_absolute():
            base = config.parent / base
        for key, value in entry.items():
            if key in ("base_path", "is_default") or not isinstance(value, str):
                continue
            # One folder a line, as ComfyUI splits them (`controlnet: |- controlnet/ t2i/`).
            folders += [(category(key), base / line.strip()) for line in value.splitlines() if line.strip()]
    return folders


class ModelFiles:
    def __init__(self, checkout: Path, config: Path | None, scratch: Path) -> None:
        self._folders = model_folders(checkout, config)
        self._store = scratch / HASH_FILE
        self._hashes: dict[str, dict[str, Any]] = {}
        try:
            stored = json.loads(self._store.read_text(encoding="utf-8"))
            if isinstance(stored, dict):
                self._hashes = {
                    key: value
                    for key, value in stored.items()
                    if isinstance(value, dict)
                    and type(value.get("size")) is int
                    and type(value.get("mtime_ns")) is int
                    and isinstance(value.get("sha256"), str)
                }
        except (OSError, ValueError):
            pass

    def find(self, name: str, input_name: str | None = None) -> Path | None:
        """The file a model name is, or ``None`` where no folder has it or where it cannot be
        told which of several it is. Looked for in the categories of ``input_name``
        (``CATEGORIES_OF_INPUT``) first; in any other category only when one file has the
        name, since a hash of the wrong file is worse than none. A name with ``..`` or a root
        is no model ComfyUI lists, and is not looked for."""
        relative = Path(name)
        if relative.is_absolute() or ".." in relative.parts or not relative.parts:
            return None
        found = [(kind, folder / relative) for kind, folder in self._folders if (folder / relative).is_file()]
        wanted = CATEGORIES_OF_INPUT.get(re.sub(r"[0-9]+$", "", input_name or ""), ())
        # In ComfyUI's order the first folder of a category wins. An input of two categories
        # (``clip_name``: a text encoder or a CLIP vision model) with the name in both is
        # one that cannot be told.
        firsts = [next(path for found_kind, path in found if found_kind == kind) for kind in wanted
                  if any(found_kind == kind for found_kind, _ in found)]
        candidates = firsts or [path for _, path in found]
        files = {os.path.normcase(str(path.resolve())): path for path in candidates}
        return next(iter(files.values())) if len(files) == 1 else None

    def sha256(self, path: Path) -> str:
        """The file's sha256, from the kept hashes while its size and time of change are the
        same. Blocking: run it on a thread."""
        stat = path.stat()
        key = os.path.normcase(str(path.resolve()))
        kept = self._hashes.get(key)
        if kept and kept["size"] == stat.st_size and kept["mtime_ns"] == stat.st_mtime_ns:
            return str(kept["sha256"])
        sha256 = file_sha256(path)
        self._hashes[key] = {"size": stat.st_size, "mtime_ns": stat.st_mtime_ns, "sha256": sha256}
        self._save()
        return sha256

    def _save(self) -> None:
        try:
            self._store.parent.mkdir(parents=True, exist_ok=True)
            partial = self._store.with_name(self._store.name + ".tmp")
            partial.write_text(json.dumps(self._hashes), encoding="utf-8")
            os.replace(partial, self._store)
        except OSError:
            log.error("could not write %s", self._store)


def file_sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as stream:
        while chunk := stream.read(CHUNK):
            digest.update(chunk)
    return digest.hexdigest()
