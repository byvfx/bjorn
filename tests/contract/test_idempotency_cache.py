"""The worker-side cache behind -32006, on its own."""

from __future__ import annotations

import pytest
from vfx_sidecar_common import IdempotencyCache

MUTATE = "scene.mutate"


def test_get_returns_what_was_put_and_nothing_else() -> None:
    cache = IdempotencyCache()
    cache.put(MUTATE, "k1", {"applied_ops": 2}, seq=1)
    assert cache.get(MUTATE, "k1") == {"applied_ops": 2}
    assert cache.get(MUTATE, "k2") is None


def test_one_key_under_two_methods_is_two_entries() -> None:
    cache = IdempotencyCache()
    cache.put(MUTATE, "k", {"applied_ops": 1}, seq=1)
    assert cache.get("scene.checkpoint", "k") is None
    cache.put("scene.checkpoint", "k", {"restored": False}, seq=2)
    assert cache.get(MUTATE, "k") == {"applied_ops": 1}
    assert len(cache) == 2


def test_a_cached_result_cannot_be_changed_from_outside() -> None:
    cache = IdempotencyCache()
    result = {"outputs": [{"artifact_uri": "/a.exr"}]}
    cache.put(MUTATE, "k", result, seq=1)
    result["outputs"].append({"artifact_uri": "/b.exr"})
    cache.get(MUTATE, "k")["outputs"].clear()
    assert cache.get(MUTATE, "k") == {"outputs": [{"artifact_uri": "/a.exr"}]}


def test_the_oldest_entry_goes_first() -> None:
    cache = IdempotencyCache(max_entries=2)
    for seq, key in enumerate(["a", "b", "c"], start=1):
        cache.put(MUTATE, key, {"seq": seq}, seq=seq)
    assert (cache.get(MUTATE, "a"), len(cache)) == (None, 2)
    assert cache.get(MUTATE, "b") == {"seq": 2}


def test_restore_goes_back_to_the_snapshot() -> None:
    cache = IdempotencyCache()
    cache.put(MUTATE, "a", {"seq": 1}, seq=1)
    snapshot = cache.snapshot()
    cache.put(MUTATE, "b", {"seq": 2}, seq=2)
    cache.put(MUTATE, "c", {"seq": 3}, seq=3)

    cache.restore(snapshot)
    assert [cache.get(MUTATE, key) is not None for key in "abc"] == [True, False, False]

    # After a reload emptied the cache, the snapshot still brings its keys back.
    cache.clear()
    assert len(cache) == 0
    cache.restore(snapshot)
    assert cache.get(MUTATE, "a") == {"seq": 1}


def test_restore_can_keep_the_call_that_made_the_checkpoint() -> None:
    cache = IdempotencyCache()
    cache.put(MUTATE, "a", {"seq": 1}, seq=1)
    snapshot = cache.snapshot()  # taken inside call 2, before its own result is stored
    cache.put("scene.checkpoint", "cp", {"seq": 2}, seq=2)
    cache.put(MUTATE, "later", {"seq": 3}, seq=3)

    cache.restore(snapshot, keep_seq=2)
    assert cache.get("scene.checkpoint", "cp") == {"seq": 2}
    assert cache.get(MUTATE, "a") == {"seq": 1}
    assert cache.get(MUTATE, "later") is None


def test_a_cache_holds_at_least_one_entry() -> None:
    with pytest.raises(ValueError):
        IdempotencyCache(max_entries=0)
