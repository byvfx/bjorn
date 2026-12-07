"""The worker-side idempotency cache behind ``-32006`` (``IDEMPOTENCY_HIT``)."""

from __future__ import annotations

import copy
from collections import OrderedDict
from typing import Any

_Key = tuple[str, str]
_Entry = tuple[int, dict[str, Any]]


class CacheSnapshot:
    """The cache's entries at one moment, to keep beside a checkpoint. Opaque."""

    __slots__ = ("_entries",)

    def __init__(self, entries: OrderedDict[_Key, _Entry]) -> None:
        self._entries = entries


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

    def __len__(self) -> int:
        return len(self._entries)

    def get(self, method: str, key: str) -> dict[str, Any] | None:
        entry = self._entries.get((method, key))
        return copy.deepcopy(entry[1]) if entry else None

    def put(self, method: str, key: str, result: dict[str, Any], seq: int) -> None:
        """Record the result of the call numbered ``seq``."""
        self._entries.pop((method, key), None)
        self._entries[(method, key)] = (seq, copy.deepcopy(result))
        while len(self._entries) > self._max_entries:
            self._entries.popitem(last=False)

    def snapshot(self) -> CacheSnapshot:
        # A shallow copy is enough: a stored result is never changed (get and put both copy).
        return CacheSnapshot(OrderedDict(self._entries))

    def restore(self, snapshot: CacheSnapshot, *, keep_seq: int | None = None) -> None:
        """Go back to a snapshot. ``keep_seq`` also keeps the result of the call with that
        number: the call that made the checkpoint, which the snapshot was taken too early to
        hold."""
        kept = [
            (key, entry)
            for key, entry in self._entries.items()
            if keep_seq is not None and entry[0] == keep_seq
        ]
        self._entries = OrderedDict(snapshot._entries)
        self._entries.update(kept)

    def clear(self) -> None:
        self._entries.clear()
