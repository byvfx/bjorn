"""The path jail and the write-once publish rule (spec section 6.6).

A sidecar checks every file path a request names before it touches the file. A path is
canonicalized with ``realpath`` (``..`` folded, symlinks followed) and must then lie under one of
the allowed roots: the ``--allowed-root`` flags plus ``--scratch-dir``. Anything else answers
``-32001`` with detail ``PATH_OUTSIDE_SANDBOX``.

A path the sidecar writes is also held against the publish prefixes (``--publish-prefix``,
default ``*/publish/*``): a published file or version folder that already exists is never
written again, and the write answers ``-32001`` with detail ``PUBLISH_IMMUTABLE``.

The jail sees host paths only. A logical URI (``shows://...``) is translated by the orchestrator
through ``path_map.json`` before it is sent, so a path with a scheme, or a relative path, is
refused rather than guessed at.
"""

from __future__ import annotations

import fnmatch
import os
from collections.abc import Iterable
from pathlib import Path, PurePath
from typing import Any

from .errors import ErrorCode, RpcError

__all__ = ["DEFAULT_PUBLISH_PREFIXES", "PathJail"]

DEFAULT_PUBLISH_PREFIXES: tuple[str, ...] = ("*/publish/*",)
"""Used when no ``--publish-prefix`` is given, as in path_map.v1."""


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
        """A path the sidecar writes: in the jail and, under a publish prefix, not there yet.
        ``also_written`` names paths this sidecar has already written that the disk may not
        show (a mock that writes nothing, a batch that has not committed), as ``resolve``
        returned them.

        The path is judged in two forms: resolved, and as sent (made absolute, ``..`` folded,
        no symlink followed). A glob written with a drive letter only matches the second, since
        realpath turns a mapped drive into its UNC name; a published name that is a symlink is
        only seen in the second, since realpath follows it out of the publish folder."""
        resolved = self.resolve(path, **data)
        as_sent = Path(os.path.normcase(os.path.abspath(path)))
        forms = (as_sent, resolved)
        written = set(also_written)
        if any(self.is_published(form) for form in forms) and any(
            form in written or _exists(form) for form in forms
        ):
            raise RpcError(ErrorCode.DCC_SCENE_ERROR, "PUBLISH_IMMUTABLE", path=path, **data)
        return resolved

    def is_published(self, resolved: Path) -> bool:
        """Whether a canonical path matches a publish prefix. The globs are matched against
        the path with forward slashes, in the case the file system compares in."""
        posix = resolved.as_posix()
        return any(
            fnmatch.fnmatchcase(posix, os.path.normcase(pattern).replace("\\", "/"))
            for pattern in self.publish_prefixes
        )

    @staticmethod
    def _within(path: str, root: str) -> bool:
        return path == root or path.startswith(root.rstrip(os.sep) + os.sep)
