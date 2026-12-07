"""The startup flags every sidecar supports (spec section 6.1)."""

from __future__ import annotations

import argparse
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import get_args

from vfx_contracts.rpc_protocol import SidecarDcc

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

    def endpoint(self, bound_port: int | None = None) -> str:
        """``unix://<path>`` or ``tcp://<host>:<port>``, as PiDccAppState.sidecar.endpoint."""
        if self.socket_path:
            return f"unix://{self.socket_path}"
        host = f"[{self.tcp_host}]" if ":" in self.tcp_host else self.tcp_host
        return f"tcp://{host}:{bound_port if bound_port is not None else self.tcp_port}"


def build_arg_parser(prog: str, description: str | None = None) -> argparse.ArgumentParser:
    """The parser with the standard flags. A worker may add flags of its own before parsing."""
    parser = argparse.ArgumentParser(prog=prog, description=description)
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
    return parser


def config_from_args(parser: argparse.ArgumentParser, args: argparse.Namespace) -> SidecarConfig:
    if args.tcp_port is not None:
        if args.tcp_host not in LOOPBACK_HOSTS:
            # The bearer token of section 6.1 arrives in Phase 1; until then nothing but
            # loopback may reach a sidecar.
            parser.error(f"--tcp-host must be loopback ({', '.join(LOOPBACK_HOSTS)})")
        if not 0 <= args.tcp_port <= 65535:
            parser.error("--tcp-port must be between 0 and 65535")
    return SidecarConfig(
        dcc=args.dcc,
        shot=args.shot,
        scratch_dir=args.scratch_dir,
        workfile=args.workfile,
        socket_path=args.socket,
        tcp_host=args.tcp_host,
        tcp_port=args.tcp_port,
    )


def parse_config(prog: str, argv: Sequence[str] | None = None) -> SidecarConfig:
    parser = build_arg_parser(prog)
    return config_from_args(parser, parser.parse_args(argv))
