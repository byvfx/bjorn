"""The files one ``scene.mutate`` writes: nothing is at its final name until the batch commits.

A worker writes each export to the temporary path ``partial`` gives. ``commit`` moves them all
to their names; a batch that fails calls ``discard`` and leaves no file and no folder it made,
and puts back a file it had replaced. A worker killed mid-export leaves a hidden temporary
file and no version folder, so write-once publishing (6.6) does not hold the version against
the retry. (Killed in the commit itself, between making a version folder and moving its
files in, it leaves that folder, empty or part filled, and the version is taken.)

A batch given the worker's jail also holds the write-once rule at the commit. The jail
checked each path when the request named it, and another sidecar may have published the
same version since. A version folder is taken by making it, which only one of two
sidecars can do, and a file moved into a folder this batch made replaces nobody's. The
batch makes no folder and places no file below a version folder it did not make itself:
a folder made inside another sidecar's version, and removed again by this batch's
discard, would go from under that sidecar's file. That goes for every version folder
above the file as the jail resolves it, not only those on the path as sent: a symlinked
folder on that path can lead into a version another sidecar made. A
published file with no version folder above it is put in place whole and never over
another (``_place_new``). Whoever finds the folder or the file there already is answered
``PUBLISH_IMMUTABLE``.
"""

from __future__ import annotations

import contextlib
import os
import shutil
from dataclasses import dataclass, field
from pathlib import Path

from .errors import ErrorCode, RpcError
from .jail import PathJail

__all__ = ["FileBatch"]


def _place_new(partial: Path, output: Path) -> None:
    """``partial`` to ``output``, which must not be there: raises ``FileExistsError`` and
    replaces nothing. A hard link makes the name appear with the whole file behind it, in
    one step. Where the file system has no links (FAT, some shares) the name is taken by
    creating it, which is as exclusive, and then filled: a worker killed between the two
    leaves it empty."""
    try:
        os.link(partial, output)
    except FileExistsError:
        raise
    except OSError:
        with open(output, "xb"):
            pass
        try:
            os.replace(partial, output)
        except OSError:
            with contextlib.suppress(OSError):
                output.unlink()
            raise
        return
    with contextlib.suppress(OSError):
        partial.unlink()


@dataclass
class FileBatch:
    dry_run: bool
    jail: PathJail | None = None
    """The worker's jail: with it the commit holds the write-once rule (6.6) against
    another sidecar that published the same version since the path was checked."""
    pending: dict[Path, Path] = field(default_factory=dict)
    """The temporary file of each final path, by the final path as sent."""
    written: set[Path] = field(default_factory=set)
    """The final paths as the jail resolved them, added by the worker as it checks each
    export: the write-once rule counts them as there before the disk shows them, in a dry run
    too."""
    _folders: list[Path] = field(default_factory=list)
    _made: set[Path] = field(default_factory=set)
    """Each folder this batch made, in both of the jail's forms: a version folder among
    them is this batch's."""
    _moved: list[Path] = field(default_factory=list)
    _replaced: list[tuple[Path, Path]] = field(default_factory=list)
    """A file a move replaced and the copy kept of it until the batch is through."""
    _ops: dict[Path, tuple[int, str]] = field(default_factory=dict)
    """The op each final path is written by and the path as the request sent it, for the
    error a commit answers."""

    def partial(self, output: Path, index: int, sent: str | None = None) -> Path:
        """The temporary path to write op ``index``'s file for ``output`` to: hidden, in the
        first folder on ``output``'s way that exists. Raises ``OSError`` when there is none.
        ``sent`` is the path as the request named it, which an error of the commit repeats."""
        home = next((folder for folder in output.parents if folder.is_dir()), None)
        if home is None:
            raise FileNotFoundError(f"no folder on the way to {output.name}")
        # The suffix is kept: a DCC picks the file format by it.
        partial = home / f".{output.stem}.{os.getpid()}.{index}.tmp{output.suffix}"
        earlier = self.pending.pop(output, None)
        if earlier is not None:  # a later op of the batch exports to the same place
            earlier.unlink(missing_ok=True)
        self.pending[output] = partial
        self._ops[output] = (index, str(output) if sent is None else sent)
        return partial

    def commit(self) -> None:
        """Every file to its final name, in folders made now. Raises ``OSError`` when one
        cannot be moved, and ``-32001`` ``PUBLISH_IMMUTABLE`` when a publish finds its
        file or its version folder made by someone else since the jail checked it:
        ``discard`` then takes back what this batch put in place, and nothing else."""
        last = len(self.pending) - 1
        for position, (output, partial) in enumerate(self.pending.items()):
            guards = set(self.jail.guards(output)) if self.jail is not None else set()
            # The version folders above the file, as sent and as resolved. A symlinked
            # folder on the path as sent hides the resolved ones from `output.parents`.
            forms = PathJail.forms(output) if guards else (output, output)
            versions = guards - set(forms)
            index, sent = self._ops.get(output, (position, str(output)))
            taken = RpcError(
                ErrorCode.DCC_SCENE_ERROR, "PUBLISH_IMMUTABLE", path=sent, op_index=index
            )
            # A version folder of a publish is this batch's only if this batch makes it,
            # and below one that is not this batch's it makes no folder and places no
            # file. So the loser of a race stops at the winner's version folder, and
            # nothing it would take back in its discard is ever inside it.
            for folder in reversed(output.parents):
                if folder in self._folders:
                    continue  # made for an earlier file of this batch
                both = PathJail.forms(folder) if versions else ()
                version = any(form in versions for form in both)
                if folder.exists():
                    if any(form in versions and form not in self._made for form in both):
                        raise taken  # somebody else's version
                    continue
                above = {found for found in versions if any(found in form.parents for form in both)}
                self._own(above, taken)
                try:
                    folder.mkdir()  # atomic: of two sidecars, one makes it
                except FileExistsError:
                    if version:
                        raise taken from None
                    continue  # an ordinary folder, made by someone else this instant
                self._folders.append(folder)
                self._made.update(both or PathJail.forms(folder))
            if guards:
                self._own(versions, taken)
                # Above the file as resolved, which is where another sidecar would look.
                versioned = bool(versions & set(forms[1].parents))
                if versioned:
                    # No other sidecar publishes into a version folder it did not make.
                    os.replace(partial, output)
                else:
                    try:
                        _place_new(partial, output)
                    except FileExistsError:
                        raise taken from None
                self._moved.append(output)
                continue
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
        self._made.clear()
        self._moved.clear()
        self._replaced.clear()
        self._ops.clear()

    def _own(self, versions: set[Path], taken: RpcError) -> None:
        """Every one of these version folders is one this batch made, or the write is
        refused: ``taken`` where one of them is there (it is somebody else's), and
        ``FileNotFoundError`` where none is (a link on the path leads below a version
        folder nobody has made, so there is no way to the file)."""
        others = versions - self._made
        if not others:
            return
        if any(PathJail.exists(folder) for folder in others):
            raise taken
        raise FileNotFoundError(f"no version folder of this batch above {sorted(others)[0].name}")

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
        self._made.clear()
        self._moved.clear()
        self._replaced.clear()
        self._ops.clear()
        self.written.clear()
