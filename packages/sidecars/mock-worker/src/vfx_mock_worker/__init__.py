"""vfx_mock_worker: the deterministic in-memory sidecar for CI and unit tests."""

from .faults import Fault, FaultPlan
from .worker import MockWorker

__all__ = ["Fault", "FaultPlan", "MockWorker"]
