"""The error a sidecar raises to answer a request with a JSON-RPC error object."""

from __future__ import annotations

from typing import Any

from vfx_contracts.rpc_protocol import ErrorCode

__all__ = ["ErrorCode", "RpcError"]


class RpcError(Exception):
    """A structured JSON-RPC error (spec section 6.5).

    ``message`` on the wire is the code's name. ``detail`` is a machine-readable token
    (``NODE_NOT_FOUND``, ``PATH_OUTSIDE_SANDBOX``) and goes in ``error.data.detail``; any other
    keyword becomes a field of ``error.data``. Never put a secret in it.
    """

    def __init__(self, code: ErrorCode, detail: str | None = None, **data: Any) -> None:
        self.code = code
        self.data: dict[str, Any] = dict(data)
        if detail:
            self.data = {"detail": detail, **self.data}
        super().__init__(f"{code.name}: {detail}" if detail else code.name)

    def to_error_object(self) -> dict[str, Any]:
        error: dict[str, Any] = {"code": int(self.code), "message": self.code.name}
        if self.data:
            error["data"] = self.data
        return error
