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
from pathlib import Path
from typing import Any

import yaml

__all__ = ["ModelFiles"]

log = logging.getLogger("vfx_sidecar")

HASH_FILE = "model-hashes.json"
CHUNK = 8 * 1024 * 1024


def model_folders(checkout: Path, config: Path | None) -> list[Path]:
    """Every folder ComfyUI looks for models in, the checkout's own first."""
    folders: list[Path] = []
    models = checkout / "models"
    if models.is_dir():
        folders += sorted(entry for entry in models.iterdir() if entry.is_dir())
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
            folders += [base / line.strip() for line in value.splitlines() if line.strip()]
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

    def find(self, name: str) -> Path | None:
        """The file a model name is in ComfyUI's folders, or ``None``. A name with ``..`` or
        a root is no model ComfyUI lists, and is not looked for."""
        relative = Path(name)
        if relative.is_absolute() or ".." in relative.parts or not relative.parts:
            return None
        for folder in self._folders:
            candidate = folder / relative
            if candidate.is_file():
                return candidate
        return None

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
