"""The startup flags every sidecar supports (spec section 6.1)."""

from __future__ import annotations

import argparse
import os
from collections.abc import Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import get_args

from vfx_contracts.rpc_protocol import SidecarDcc

from .jail import DEFAULT_PUBLISH_PREFIXES

AUTH_TOKEN_ENV = "VFX_SIDECAR_AUTH_TOKEN"
"""The bearer token a sidecar on TCP requires in ``meta.auth_token`` (ADR-021). The supervisor
generates one per process. It is never a flag, so it does not show in the process list."""
DCC_CHOICES: tuple[str, ...] = get_args(SidecarDcc)
LOOPBACK_HOSTS = ("127.0.0.1", "::1")
"""Addresses, not names: ``localhost`` binds both, and with port 0 each gets its own port."""


@dataclass(frozen=True)
class SidecarConfig:
    dcc: str
    shot: str
    scratch_dir: Path
    workfile: str | None = None
    socket_path: str | None = None
    tcp_host: str = "127.0.0.1"
    tcp_port: int | None = None
    allowed_roots: tuple[Path, ...] = ()
    """``--allowed-root``: with ``scratch_dir``, the roots of the path jail (section 6.6)."""
    publish_prefixes: tuple[str, ...] = DEFAULT_PUBLISH_PREFIXES
    """``--publish-prefix``: globs of the write-once paths. Given ones replace the default."""
    auth_token: str | None = field(default=None, repr=False)
    """From ``VFX_SIDECAR_AUTH_TOKEN``, and required on TCP. Never in a repr or a log line."""

    def jail_roots(self) -> tuple[Path, ...]:
        return (*self.allowed_roots, self.scratch_dir)

    def endpoint(self, bound_port: int | None = None) -> str:
        """``unix://<path>`` or ``tcp://<host>:<port>``, as PiDccAppState.sidecar.endpoint."""
        if self.socket_path:
            return f"unix://{self.socket_path}"
        host = f"[{self.tcp_host}]" if ":" in self.tcp_host else self.tcp_host
        return f"tcp://{host}:{bound_port if bound_port is not None else self.tcp_port}"


def build_arg_parser(prog: str, description: str | None = None) -> argparse.ArgumentParser:
    """The parser with the standard flags. A worker may add flags of its own before parsing."""
    parser = argparse.ArgumentParser(
        prog=prog,
        description=description,
        epilog=f"On TCP the bearer token comes from {AUTH_TOKEN_ENV}; without it the sidecar "
        "does not start.",
    )
    transport = parser.add_mutually_exclusive_group(required=True)
    transport.add_argument(
        "--socket",
        metavar="PATH",
        help="Unix domain socket to listen on, created 0600 (Linux, macOS)",
    )
    transport.add_argument(
        "--tcp-port",
        type=int,
        metavar="PORT",
        help="TCP port to listen on (the Windows fallback); 0 picks a free one",
    )
    parser.add_argument(
        "--tcp-host",
        default="127.0.0.1",
        metavar="HOST",
        help="TCP host to bind with --tcp-port; loopback only (default 127.0.0.1)",
    )
    parser.add_argument("--dcc", required=True, choices=DCC_CHOICES)
    parser.add_argument("--shot", required=True, metavar="SHOT_ID")
    parser.add_argument("--scratch-dir", required=True, type=Path, metavar="PATH")
    parser.add_argument(
        "--workfile", metavar="PATH", help="workfile to open at startup (else wait for scene.open)"
    )
    parser.add_argument(
        "--allowed-root",
        action="append",
        default=[],
        type=Path,
        metavar="PATH",
        help="a root the path jail allows besides --scratch-dir; repeatable",
    )
    parser.add_argument(
        "--publish-prefix",
        action="append",
        default=[],
        metavar="GLOB",
        help="a glob of write-once paths; repeatable (default */publish/*)",
    )
    return parser


def config_from_args(parser: argparse.ArgumentParser, args: argparse.Namespace) -> SidecarConfig:
    auth_token = None
    if args.tcp_port is not None:
        if args.tcp_host not in LOOPBACK_HOSTS:
            # The token keeps out other local users, not the network: loopback only.
            parser.error(f"--tcp-host must be loopback ({', '.join(LOOPBACK_HOSTS)})")
        if not 0 <= args.tcp_port <= 65535:
            parser.error("--tcp-port must be between 0 and 65535")
        auth_token = os.environ.get(AUTH_TOKEN_ENV) or None
        if auth_token is None or not auth_token.strip():
            parser.error(f"--tcp-port needs the bearer token in {AUTH_TOKEN_ENV}")
    if any(not str(root) or not Path(root).root for root in args.allowed_root):
        parser.error("--allowed-root must be an absolute path")
    if any(not prefix for prefix in args.publish_prefix):
        parser.error("--publish-prefix must not be empty")
    return SidecarConfig(
        dcc=args.dcc,
        shot=args.shot,
        scratch_dir=args.scratch_dir,
        workfile=args.workfile,
        socket_path=args.socket,
        tcp_host=args.tcp_host,
        tcp_port=args.tcp_port,
        allowed_roots=tuple(args.allowed_root),
        publish_prefixes=tuple(args.publish_prefix) or DEFAULT_PUBLISH_PREFIXES,
        auth_token=auth_token,
    )


def parse_config(prog: str, argv: Sequence[str] | None = None) -> SidecarConfig:
    parser = build_arg_parser(prog)
    return config_from_args(parser, parser.parse_args(argv))
