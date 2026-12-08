"""The worker-side idempotency cache behind ``-32006`` (``IDEMPOTENCY_HIT``)."""

from __future__ import annotations

import copy
import weakref
from collections import OrderedDict
from typing import Any

_Key = tuple[str, str]
_Entry = tuple[int, dict[str, Any]]


class CacheSnapshot:
    """The cache's entries at one moment, to keep beside a checkpoint. Opaque, but it can be
    written to disk and read back with :meth:`to_json` and :meth:`from_json`, so a checkpoint
    that outlives its process keeps its keys."""

    __slots__ = ("__weakref__", "_entries")

    def __init__(self, entries: OrderedDict[_Key, _Entry]) -> None:
        self._entries = entries

    def to_json(self) -> list[list[Any]]:
        """``[[method, key, seq, result], ...]``, oldest first."""
        return [[m, k, seq, copy.deepcopy(r)] for (m, k), (seq, r) in self._entries.items()]

    @classmethod
    def from_json(cls, data: list[list[Any]]) -> CacheSnapshot:
        return cls(OrderedDict(((m, k), (seq, r)) for m, k, seq, r in data))


class IdempotencyCache:
    """Results of the mutations whose effect is in the scene, by method and ``idempotency_key``.

    The cache follows the scene. A checkpoint keeps a :meth:`snapshot` of it, and a rollback
    hands that back to :meth:`restore`: the keys the restored scene holds answer ``-32006``
    again, and the keys of what the rollback undid are forgotten, so replaying one of those
    applies it again. Reloading the scene (scene.open) is :meth:`clear`.

    Keyed by method too: one key sent to two methods is two calls, not a replay.
    Bounded, oldest out first. In memory: it does not outlive the process.
    """

    def __init__(self, max_entries: int = 1024) -> None:
        if max_entries < 1:
            raise ValueError("max_entries must be at least 1")
        self._max_entries = max_entries
        self._entries: OrderedDict[_Key, _Entry] = OrderedDict()
        # The snapshot waiting for the result of the call that took it, and that call's seq.
        self._awaiting: tuple[weakref.ref[CacheSnapshot], int] | None = None

    def __len__(self) -> int:
        return len(self._entries)

    def get(self, method: str, key: str) -> dict[str, Any] | None:
        entry = self._entries.get((method, key))
        return copy.deepcopy(entry[1]) if entry else None

    def put(self, method: str, key: str, result: dict[str, Any], seq: int) -> None:
        """Record the result of the call numbered ``seq``."""
        entry = (seq, copy.deepcopy(result))
        self._entries.pop((method, key), None)
        self._entries[(method, key)] = entry
        self._trim(self._entries)
        if self._awaiting is not None and self._awaiting[1] == seq:
            waiting = self._awaiting[0]()
            if waiting is not None:
                waiting._entries[(method, key)] = entry
            self._awaiting = None

    def snapshot(self, *, made_by: int | None = None) -> CacheSnapshot:
        """The entries as they stand. ``made_by`` is the ``seq`` of the call taking the
        snapshot, given when that call's own result belongs in it (an explicit checkpoint
        ``create``): the snapshot is taken before that result exists, so :meth:`put` adds it
        when the call succeeds. It is then in the snapshot itself, and a rollback brings it
        back even after a :meth:`clear`."""
        # A shallow copy is enough: a stored result is never changed (get and put both copy).
        taken = CacheSnapshot(OrderedDict(self._entries))
        if made_by is not None:
            # A plain snapshot taken meanwhile leaves this one waiting.
            self._awaiting = (weakref.ref(taken), made_by)
        return taken

    def restore(self, snapshot: CacheSnapshot) -> None:
        """Go back to a snapshot."""
        self._entries = OrderedDict(snapshot._entries)
        self._trim(self._entries)

    def clear(self) -> None:
        self._entries.clear()

    def _trim(self, entries: OrderedDict[_Key, _Entry]) -> None:
        while len(entries) > self._max_entries:
            entries.popitem(last=False)
