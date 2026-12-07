"""The worker-side idempotency cache behind ``-32006`` (``IDEMPOTENCY_HIT``)."""

from __future__ import annotations

import copy
from collections import OrderedDict
from typing import Any


class IdempotencyCache:
    """Results of the mutations this worker has applied, by ``idempotency_key``.

    Each entry carries the sequence number of the call that produced it, so a rollback can
    forget the results of the mutations it undid (``forget_after``): replaying one of those
    keys must apply the mutation again, not answer from the cache. Bounded, oldest out first.
    """

    def __init__(self, max_entries: int = 1024) -> None:
        if max_entries < 1:
            raise ValueError("max_entries must be at least 1")
        self._max_entries = max_entries
        self._entries: OrderedDict[str, tuple[int, dict[str, Any]]] = OrderedDict()

    def __len__(self) -> int:
        return len(self._entries)

    def __contains__(self, key: object) -> bool:
        return key in self._entries

    def get(self, key: str) -> dict[str, Any] | None:
        entry = self._entries.get(key)
        return copy.deepcopy(entry[1]) if entry else None

    def put(self, key: str, result: dict[str, Any], seq: int) -> None:
        self._entries.pop(key, None)
        self._entries[key] = (seq, copy.deepcopy(result))
        while len(self._entries) > self._max_entries:
            self._entries.popitem(last=False)

    def forget_after(self, seq: int) -> int:
        """Drop the results of every call numbered above ``seq``; returns how many."""
        undone = [key for key, (entry_seq, _) in self._entries.items() if entry_seq > seq]
        for key in undone:
            del self._entries[key]
        return len(undone)

    def clear(self) -> None:
        self._entries.clear()
