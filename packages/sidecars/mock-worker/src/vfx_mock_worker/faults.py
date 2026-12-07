"""Injectable faults: the failures a test wants on demand."""

from __future__ import annotations

import enum
from collections.abc import Iterable


class Fault(enum.Enum):
    VALIDATION_FAILED = "validation_failed"
    """scene.validate fails with -32002."""
    COOK_TIMEOUT = "cook_timeout"
    """A cook, export, render or generation hangs until ``timeout_ms`` runs out: -32003."""
    VRAM_OOM = "vram_oom"
    """A render or generation fails with -32007."""


class FaultPlan:
    """Which faults fire, and how many times.

    A spec is ``name`` (fires every time) or ``name:count`` (fires ``count`` times, then the
    worker behaves): ``vram_oom:1`` fails the first render and lets the retry through.
    """

    def __init__(self, specs: Iterable[str] = ()) -> None:
        self._remaining: dict[Fault, int | None] = {}
        for spec in specs:
            name, _, count = spec.strip().partition(":")
            try:
                fault = Fault(name)
            except ValueError:
                known = ", ".join(f.value for f in Fault)
                raise ValueError(f"unknown fault {name!r} (known: {known})") from None
            if count and (not count.isdigit() or int(count) < 1):
                raise ValueError(f"fault count must be a positive integer, not {count!r}")
            self._remaining[fault] = int(count) if count else None

    def fire(self, fault: Fault) -> bool:
        """True when the fault is armed; uses up one of its firings."""
        if fault not in self._remaining:
            return False
        remaining = self._remaining[fault]
        if remaining is not None:
            if remaining <= 1:
                del self._remaining[fault]
            else:
                self._remaining[fault] = remaining - 1
        return True
