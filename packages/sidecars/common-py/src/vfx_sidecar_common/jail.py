"""The path jail and the write-once publish rule (spec section 6.6).

A sidecar checks every file path a request names before it touches the file. A path is
canonicalized with ``realpath`` (``..`` folded, symlinks followed) and must then lie under one of
the allowed roots: the ``--allowed-root`` flags plus ``--scratch-dir``. Anything else answers
``-32001`` with detail ``PATH_OUTSIDE_SANDBOX``.

A path the sidecar writes is also held against the publish prefixes (``--publish-prefix``,
default ``*/publish/*``). Under a prefix, a file that already exists is never written again,
and neither is anything inside a version folder (``v`` and digits, as ``v004``) that already
exists: the agent writes ``v005`` instead. Such a write answers ``-32001`` with detail
``PUBLISH_IMMUTABLE``. One export may write many files into a new version folder, but a
second export into it is refused, in the same batch or a later one.

That check is made when a request names the path, and the file is written later, when
its batch commits. Another sidecar may publish the same version in between, so the commit
holds the rule again, by steps the file system makes atomic (``FileBatch.commit``, with
``guards`` and ``forms`` here): the losing writer is the one answered ``PUBLISH_IMMUTABLE``.

The jail sees host paths only. A logical URI (``shows://...``) is translated by the orchestrator
through ``path_map.json`` before it is sent, so a path with a scheme, or a relative path, is
refused rather than guessed at.
"""

from __future__ import annotations

import fnmatch
import os
import re
from collections.abc import Iterable
from pathlib import Path, PurePath
from typing import Any

from .errors import ErrorCode, RpcError

__all__ = ["DEFAULT_PUBLISH_PREFIXES", "PathJail"]

DEFAULT_PUBLISH_PREFIXES: tuple[str, ...] = ("*/publish/*",)
"""Used when no ``--publish-prefix`` is given, as in path_map.v1."""

_VERSION_FOLDER = re.compile(r"v[0-9]+", re.IGNORECASE)


def _folder_globs(pattern: str) -> tuple[str, ...]:
    """The folders a publish glob writes into: its folder part (``*/publish/v001`` of
    ``*/publish/v001/*``) and anything below it (``*/publish/*`` of ``*/publish/*.usd``). A
    glob with no folder part (``*.usd``) says nothing about where publishes live, so every
    folder counts: a version folder anywhere above a published file is guarded."""
    head = pattern.rpartition("/")[0]
    return (head, head + "/*") if head else ("*",)


def _canonical(path: str | os.PathLike[str]) -> str:
    """``realpath``, then ``normcase``: on Windows the comparison ignores case, as the file
    system does."""
    return os.path.normcase(os.path.realpath(path))


def _exists(path: Path) -> bool:
    """Whether anything, a dangling symlink included, is at ``path``. A path that can't be
    looked at (a folder without search permission) counts as there: a published file must
    never be overwritten because its folder could not be read."""
    try:
        os.lstat(path)
    except (FileNotFoundError, NotADirectoryError):
        return False
    except OSError:
        return True
    return True


class PathJail:
    def __init__(
        self,
        allowed_roots: Iterable[str | os.PathLike[str]],
        publish_prefixes: Iterable[str] = DEFAULT_PUBLISH_PREFIXES,
    ) -> None:
        self.roots: tuple[str, ...] = tuple(dict.fromkeys(_canonical(r) for r in allowed_roots))
        self.publish_prefixes: tuple[str, ...] = tuple(publish_prefixes)
        # The folders a glob publishes into. A glob that names files (``*/publish/*.usd``)
        # does not match the version folder holding them, yet a new file in an existing one is
        # an overwrite all the same.
        self._publish_folders: tuple[str, ...] = tuple(
            dict.fromkeys(
                folder
                for pattern in self.publish_prefixes
                for folder in _folder_globs(pattern.replace("\\", "/"))
            )
        )

    def resolve(self, path: str, **data: Any) -> Path:
        """The canonical form of ``path`` if it is inside an allowed root; otherwise
        ``-32001`` ``PATH_OUTSIDE_SANDBOX``. ``data`` (an ``op_index``, say) goes into the
        error with the path as it was sent."""
        refused = RpcError(ErrorCode.DCC_SCENE_ERROR, "PATH_OUTSIDE_SANDBOX", path=path, **data)
        if "://" in path or not PurePath(path).root:
            raise refused  # a URI or a relative path: there is no file to place
        if "\0" in path:
            # C code in a DCC stops reading at a NUL, so it would open another path than the
            # one checked. Windows' realpath passes it through rather than failing.
            raise refused
        try:
            resolved = _canonical(path)
        except (OSError, ValueError):  # a NUL byte, a symlink loop, a path too long
            raise refused from None
        if not any(self._within(resolved, root) for root in self.roots):
            raise refused
        return Path(resolved)

    def check_read(self, path: str, **data: Any) -> Path:
        """A path the sidecar opens or references: it must be in the jail."""
        return self.resolve(path, **data)

    def check_write(self, path: str, *, also_written: Iterable[Path] = (), **data: Any) -> Path:
        """A path the sidecar writes: in the jail and, under a publish prefix, neither there
        yet nor inside a version folder that is. ``also_written`` names paths this sidecar
        has already written that the disk may not show (a mock that writes nothing, a batch
        that has not committed), as ``resolve`` returned them: a version folder holding one
        counts as there.

        The path is judged in two forms: resolved, and as sent (made absolute, ``..`` folded,
        no symlink followed). A glob written with a drive letter only matches the second, since
        realpath turns a mapped drive into its UNC name; a published name that is a symlink is
        only seen in the second, since realpath follows it out of the publish folder."""
        resolved = self.resolve(path, **data)
        guards = self._guards((Path(os.path.normcase(os.path.abspath(path))), resolved))
        if not guards:
            return resolved
        written = set(also_written)
        holding = {folder for done in written for folder in done.parents}
        if any(taken in written or taken in holding or _exists(taken) for taken in guards):
            raise RpcError(ErrorCode.DCC_SCENE_ERROR, "PUBLISH_IMMUTABLE", path=path, **data)
        return resolved

    @staticmethod
    def forms(path: str | os.PathLike[str]) -> tuple[Path, Path]:
        """The two forms a written path is judged in: as sent (absolute, ``..`` folded, no
        symlink followed) and resolved, both in the case the file system compares in."""
        return Path(os.path.normcase(os.path.abspath(path))), Path(_canonical(path))

    @staticmethod
    def exists(path: Path) -> bool:
        """Whether anything is at ``path``, as the write-once rule counts it: a dangling
        symlink is, and so is a path that cannot be looked at."""
        return _exists(path)

    def guards(self, path: str | os.PathLike[str]) -> tuple[Path, ...]:
        """What must not be there before ``path`` is written, when it is a publish: the
        path itself and every version folder above it, each in both of its ``forms``.
        Empty for a path no publish prefix matches, which may be written again."""
        return self._guards(self.forms(path))

    def _guards(self, forms: tuple[Path, Path]) -> tuple[Path, ...]:
        if not any(self.is_published(form) for form in forms):
            return ()
        version_folders = [
            folder
            for form in forms
            for folder in form.parents
            if _VERSION_FOLDER.fullmatch(folder.name)
            and (self.is_published(folder) or self._matches(folder, self._publish_folders))
        ]
        return (*forms, *version_folders)

    def is_published(self, resolved: Path) -> bool:
        """Whether a canonical path matches a publish prefix. The globs are matched against
        the path with forward slashes, in the case the file system compares in."""
        return self._matches(resolved, self.publish_prefixes)

    @staticmethod
    def _matches(resolved: Path, patterns: Iterable[str]) -> bool:
        posix = resolved.as_posix()
        return any(
            fnmatch.fnmatchcase(posix, os.path.normcase(pattern).replace("\\", "/"))
            for pattern in patterns
        )

    @staticmethod
    def _within(path: str, root: str) -> bool:
        return path == root or path.startswith(root.rstrip(os.sep) + os.sep)
