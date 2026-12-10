"""The files one ``scene.mutate`` writes: nothing is at its final name until the batch commits.

A worker writes each export to the temporary path ``partial`` gives. ``commit`` moves them all
to their names; a batch that fails calls ``discard`` and leaves no file and no folder it made,
and puts back a file it had replaced. A worker killed mid-export leaves a hidden temporary
file and no version folder, so write-once publishing (6.6) does not hold the version against
the retry.
"""

from __future__ import annotations

import contextlib
import os
import shutil
from dataclasses import dataclass, field
from pathlib import Path

__all__ = ["FileBatch"]


@dataclass
class FileBatch:
    dry_run: bool
    pending: dict[Path, Path] = field(default_factory=dict)
    """The temporary file of each final path, by the final path as sent."""
    written: set[Path] = field(default_factory=set)
    """The final paths as the jail resolved them, added by the worker as it checks each
    export: the write-once rule counts them as there before the disk shows them, in a dry run
    too."""
    _folders: list[Path] = field(default_factory=list)
    _moved: list[Path] = field(default_factory=list)
    _replaced: list[tuple[Path, Path]] = field(default_factory=list)
    """A file a move replaced and the copy kept of it until the batch is through."""

    def partial(self, output: Path, index: int) -> Path:
        """The temporary path to write op ``index``'s file for ``output`` to: hidden, in the
        first folder on ``output``'s way that exists. Raises ``OSError`` when there is none."""
        home = next((folder for folder in output.parents if folder.is_dir()), None)
        if home is None:
            raise FileNotFoundError(f"no folder on the way to {output.name}")
        # The suffix is kept: a DCC picks the file format by it.
        partial = home / f".{output.stem}.{os.getpid()}.{index}.tmp{output.suffix}"
        earlier = self.pending.pop(output, None)
        if earlier is not None:  # a later op of the batch exports to the same place
            earlier.unlink(missing_ok=True)
        self.pending[output] = partial
        return partial

    def commit(self) -> None:
        """Every file to its final name, in folders made now. Raises ``OSError`` when one
        cannot be moved: ``discard`` then takes back the ones that were."""
        last = len(self.pending) - 1
        for position, (output, partial) in enumerate(self.pending.items()):
            for folder in reversed(output.parents):
                if not folder.exists():
                    folder.mkdir()
                    self._folders.append(folder)
            if not output.exists():
                os.replace(partial, output)
                self._moved.append(output)
                continue
            if position < last:
                # A later move may still fail, and a replaced file is gone: keep a copy of it
                # until the batch is through. The last move has nothing after it to fail.
                kept = partial.with_name(partial.name.replace(".tmp", ".old", 1))
                try:
                    shutil.copy2(output, kept)
                except OSError:
                    kept.unlink(missing_ok=True)  # half a copy must never be put back
                    raise
                self._replaced.append((output, kept))
            os.replace(partial, output)
        for _, kept in self._replaced:
            with contextlib.suppress(OSError):
                kept.unlink(missing_ok=True)
        self.pending.clear()
        self._folders.clear()
        self._moved.clear()
        self._replaced.clear()

    def discard(self) -> None:
        """A failed batch: no temporary file stays, nor a new file that reached its name, nor
        a folder made for one, and a file a move replaced is put back."""
        for output, kept in self._replaced:
            with contextlib.suppress(OSError):
                os.replace(kept, output)
        for leftover in (*self.pending.values(), *self._moved):
            with contextlib.suppress(OSError):
                leftover.unlink(missing_ok=True)
        for folder in reversed(self._folders):
            with contextlib.suppress(OSError):
                folder.rmdir()
        self.pending.clear()
        self._folders.clear()
        self._moved.clear()
        self._replaced.clear()
        self.written.clear()
