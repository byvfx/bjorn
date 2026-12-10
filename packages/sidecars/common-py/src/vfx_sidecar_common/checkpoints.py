"""A sidecar's rollback stack, and its file in ``--scratch-dir``.

A worker's scene dies with its process, and the supervisor's respawn (section 5.5) restores a
checkpoint by name. So the stack is written to one JSON file after every call that changes it,
with the idempotency results each checkpoint holds, and a new process that opens the same
workfile has it back: a rollback to one restores its scene and its keys (section 6.7).

The worker says what a snapshot is: ``encode`` turns one into JSON for the file and ``decode``
reads it back, raising ``TypeError`` or ``ValueError`` for anything a rollback could not
restore. A file that cannot be read, or that holds one such snapshot, is not used at all: the
worker starts without checkpoints, and a rollback to one of them answers ``-32004``.
"""

from __future__ import annotations

import json
import logging
import math
import os
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from vfx_contracts.app_state import MAX_CHECKPOINTS
from vfx_contracts.rpc_protocol import CheckpointSummary, SceneCheckpointResult, SceneMutateResult

from .errors import ErrorCode, RpcError
from .idempotency import CacheSnapshot
from .worker import CallContext

__all__ = ["Checkpoint", "CheckpointStack", "utc_now"]

log = logging.getLogger("vfx_sidecar")

# The results the idempotency cache keeps (only these two methods are cached for -32006).
_CACHED_RESULTS = {"scene.mutate": SceneMutateResult, "scene.checkpoint": SceneCheckpointResult}


def utc_now() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _refuse_constant(name: str) -> Any:
    raise ValueError(f"{name} is not JSON")


def _finite_float(text: str) -> float:
    value = float(text)
    if not math.isfinite(value):  # 1e999
        raise ValueError("a number too large for a float")
    return value


def _results_from_json(data: Any) -> CacheSnapshot:
    """A checkpoint's cache entries read back from the file, refused unless each is
    ``[method, key, seq, result]`` with a result its method gives: a replay answers it as
    ``cached_result``, so a wrong one would break the caller."""
    if not isinstance(data, list):
        raise TypeError("checkpoint results are not a list")
    for entry in data:
        if not (isinstance(entry, list) and len(entry) == 4):
            raise TypeError("a checkpoint result is not [method, key, seq, result]")
        method, key, seq, result = entry
        model = _CACHED_RESULTS.get(method) if isinstance(method, str) else None
        if model is None or not isinstance(key, str) or type(seq) is not int:
            raise TypeError("a checkpoint result names no cached call")
        model.model_validate(result)  # a pydantic ValidationError is a ValueError
    return CacheSnapshot.from_json(data)


def _number_of(ref: str) -> int | None:
    tail = ref.rsplit("_", 1)[-1]
    return int(tail) if tail.isdigit() else None


@dataclass
class Checkpoint:
    ref: str
    snapshot: Any
    """The scene as the worker snapshots it. The stack never copies it: the worker hands over
    one nothing else changes, and copies what it restores from."""
    created_at: str
    results: CacheSnapshot
    """The idempotency results of the mutations the snapshot holds. An explicit ``create``
    is among them; an automatic checkpoint is taken before its mutation and does not hold
    that mutation's result."""


class CheckpointStack:
    """The checkpoints of one workfile, oldest first, kept in ``store``."""

    def __init__(
        self,
        store: Path,
        *,
        prefix: str,
        decode: Callable[[Any], Any],
        encode: Callable[[Any], Any] = lambda snapshot: snapshot,
        clock: Callable[[], str] = utc_now,
    ) -> None:
        self._store = store
        self._prefix = prefix
        """A ref is ``<prefix>_<number>``, the number six digits and never used twice."""
        self._decode = decode
        self._encode = encode
        self._clock = clock
        self.items: list[Checkpoint] = []
        self.workfile: str | None = None
        """The workfile the checkpoints belong to."""
        self._count = 0
        self._load()

    @property
    def active_ref(self) -> str | None:
        return self.items[-1].ref if self.items else None

    def opened(self, workfile: str, *, reset: bool) -> None:
        """A workfile was opened: another file's checkpoints restore nothing in it, and
        ``reset_checkpoints`` drops its own."""
        if reset or workfile != self.workfile:
            self.items.clear()
            self.workfile = workfile

    def push(self, snapshot: Any, ctx: CallContext, *, explicit: bool) -> Checkpoint:
        """A new checkpoint of ``snapshot``. ``explicit`` is a ``scene.checkpoint`` ``create``,
        which holds its own result; the automatic one before a mutation does not."""
        self._count += 1
        checkpoint = Checkpoint(
            ref=f"{self._prefix}_{self._count:06d}",
            snapshot=snapshot,
            created_at=self._clock(),
            results=ctx.results_snapshot(with_this_call=explicit),
        )
        self.items.append(checkpoint)
        del self.items[:-MAX_CHECKPOINTS]  # the cap PiDccAppState.checkpoints has
        return checkpoint

    def find(self, ref: str | None) -> Checkpoint:
        """The checkpoint a rollback names, or the newest one; ``-32004`` when it is not
        there."""
        ref = ref or self.active_ref
        for checkpoint in self.items:
            if checkpoint.ref == ref:
                return checkpoint
        raise RpcError(ErrorCode.ROLLBACK_FAILED, "CHECKPOINT_NOT_FOUND", checkpoint_ref=ref)

    def drop_after(self, checkpoint: Checkpoint) -> None:
        """After a rollback to ``checkpoint``: what came after it is undone with the scene."""
        del self.items[self.items.index(checkpoint) + 1 :]

    def summaries(self) -> list[CheckpointSummary]:
        return [
            CheckpointSummary(
                checkpoint_ref=checkpoint.ref, created_at=checkpoint.created_at, verified=True
            )
            for checkpoint in self.items
        ]

    def save(self) -> None:
        document = {
            "workfile": self.workfile,
            "count": self._count,
            "checkpoints": [
                {
                    "ref": checkpoint.ref,
                    "created_at": checkpoint.created_at,
                    "snapshot": self._encode(checkpoint.snapshot),
                    "results": checkpoint.results.to_json(),
                }
                for checkpoint in self.items
            ],
        }
        self._store.parent.mkdir(parents=True, exist_ok=True)
        partial = self._store.with_name(self._store.name + ".tmp")
        partial.write_text(json.dumps(document), encoding="utf-8")
        os.replace(partial, self._store)  # a kill mid-write leaves the previous file whole

    def _load(self) -> None:
        try:
            # Only JSON: NaN, Infinity and numbers past a float's range are refused here.
            document = json.loads(
                self._store.read_text(encoding="utf-8"),
                parse_constant=_refuse_constant,
                parse_float=_finite_float,
            )
            checkpoints = [
                Checkpoint(
                    ref=item["ref"],
                    snapshot=self._decode(item["snapshot"]),
                    created_at=item["created_at"],
                    results=_results_from_json(item["results"]),
                )
                for item in document["checkpoints"]
            ]
            for checkpoint in checkpoints:
                # What the list answer will say about it must be valid, or none of it is used.
                CheckpointSummary(
                    checkpoint_ref=checkpoint.ref, created_at=checkpoint.created_at, verified=True
                )
            workfile, count = document["workfile"], document["count"]
            if type(count) is not int:  # 1e999 parses as inf, which int() cannot take
                raise TypeError("count")
            # Oldest first, each ref once: a rollback finds a ref by its first match.
            refs = [checkpoint.ref for checkpoint in checkpoints]
            if len(set(refs)) != len(refs) or refs != sorted(refs, key=lambda ref: (len(ref), ref)):
                raise ValueError("checkpoint refs repeat or are out of order")
            # The next ref is count + 1: below a stored one's number it would repeat that ref.
            if any((_number_of(ref) or 0) > count for ref in refs):
                raise ValueError("count is below a stored checkpoint's number")
            if workfile is not None and not isinstance(workfile, str):
                raise TypeError("workfile")
        except FileNotFoundError:
            return
        except (OSError, ValueError, KeyError, TypeError, RecursionError):
            # RecursionError: JSON nested deeper than the parser recurses.
            # A rollback to one of them now answers -32004, as a corrupt checkpoint should.
            log.error("could not read %s; starting without checkpoints", self._store)
            return
        self.items, self.workfile, self._count = checkpoints, workfile, count
