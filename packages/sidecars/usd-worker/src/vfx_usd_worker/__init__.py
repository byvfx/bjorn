"""vfx_usd_worker: the OpenUSD sidecar (spec section 6.9, ADR-030)."""

from .worker import CHECKPOINT_FILE, UsdWorker

__all__ = ["CHECKPOINT_FILE", "UsdWorker"]
