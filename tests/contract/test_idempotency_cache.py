"""The worker-side cache behind -32006, on its own."""

from __future__ import annotations

import pytest
from vfx_sidecar_common import IdempotencyCache


def test_get_returns_what_was_put_and_nothing_else() -> None:
    cache = IdempotencyCache()
    cache.put("k1", {"applied_ops": 2}, seq=1)
    assert cache.get("k1") == {"applied_ops": 2}
    assert cache.get("k2") is None
    assert "k1" in cache and "k2" not in cache


def test_a_cached_result_cannot_be_changed_from_outside() -> None:
    cache = IdempotencyCache()
    result = {"outputs": [{"artifact_uri": "/a.exr"}]}
    cache.put("k", result, seq=1)
    result["outputs"].append({"artifact_uri": "/b.exr"})
    cache.get("k")["outputs"].clear()
    assert cache.get("k") == {"outputs": [{"artifact_uri": "/a.exr"}]}


def test_the_oldest_entry_goes_first() -> None:
    cache = IdempotencyCache(max_entries=2)
    for seq, key in enumerate(["a", "b", "c"], start=1):
        cache.put(key, {"seq": seq}, seq=seq)
    assert (cache.get("a"), len(cache)) == (None, 2)
    assert cache.get("b") == {"seq": 2}


def test_forget_after_drops_only_the_later_calls() -> None:
    cache = IdempotencyCache()
    for seq, key in enumerate(["a", "b", "c", "d"], start=1):
        cache.put(key, {"seq": seq}, seq=seq)
    assert cache.forget_after(2) == 2
    assert [key in cache for key in "abcd"] == [True, True, False, False]
    cache.clear()
    assert len(cache) == 0


def test_a_cache_holds_at_least_one_entry() -> None:
    with pytest.raises(ValueError):
        IdempotencyCache(max_entries=0)
