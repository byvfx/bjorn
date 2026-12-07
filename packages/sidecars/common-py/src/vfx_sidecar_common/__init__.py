"""vfx_sidecar_common: the NDJSON JSON-RPC 2.0 server every sidecar shares (spec section 6)."""

from .config import DCC_CHOICES, SidecarConfig, build_arg_parser, config_from_args, parse_config
from .errors import ErrorCode, RpcError
from .idempotency import CacheSnapshot, IdempotencyCache
from .runner import run, serve
from .server import CallMode, SidecarServer, call_mode
from .worker import CallContext, SidecarWorker

__all__ = [
    "DCC_CHOICES",
    "CacheSnapshot",
    "CallContext",
    "CallMode",
    "ErrorCode",
    "IdempotencyCache",
    "RpcError",
    "SidecarConfig",
    "SidecarServer",
    "SidecarWorker",
    "build_arg_parser",
    "call_mode",
    "config_from_args",
    "parse_config",
    "run",
    "serve",
]
