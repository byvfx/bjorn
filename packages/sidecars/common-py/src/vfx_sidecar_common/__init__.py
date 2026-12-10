"""vfx_sidecar_common: the NDJSON JSON-RPC 2.0 server every sidecar shares (spec section 6)."""

from .batch import FileBatch
from .checkpoints import Checkpoint, CheckpointStack, utc_now
from .config import (
    AUTH_TOKEN_ENV,
    DCC_CHOICES,
    SidecarConfig,
    build_arg_parser,
    config_from_args,
    parse_config,
)
from .dcc_thread import HEARTBEAT_S, DccThread
from .errors import ErrorCode, RpcError
from .idempotency import CacheSnapshot, IdempotencyCache
from .jail import DEFAULT_PUBLISH_PREFIXES, PathJail
from .runner import run, run_beside, serve
from .server import EXIT_ABANDONED, CallMode, SidecarServer, call_mode
from .worker import CallContext, SidecarWorker

__all__ = [
    "AUTH_TOKEN_ENV",
    "DCC_CHOICES",
    "DEFAULT_PUBLISH_PREFIXES",
    "EXIT_ABANDONED",
    "HEARTBEAT_S",
    "CacheSnapshot",
    "CallContext",
    "CallMode",
    "Checkpoint",
    "CheckpointStack",
    "DccThread",
    "ErrorCode",
    "FileBatch",
    "IdempotencyCache",
    "PathJail",
    "RpcError",
    "SidecarConfig",
    "SidecarServer",
    "SidecarWorker",
    "build_arg_parser",
    "call_mode",
    "config_from_args",
    "parse_config",
    "run",
    "run_beside",
    "serve",
    "utc_now",
]
