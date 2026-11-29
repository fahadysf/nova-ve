# Copyright (c) 2026 Fahad Yousuf
# SPDX-License-Identifier: Apache-2.0

"""Constants and errors shared by the controller and the compute agent (#436)."""

from __future__ import annotations

import hashlib
import hmac
import json
from typing import Any

PROTOCOL_VERSION = 1
RELEASE_VERSION = "0.1.0-alpha"
# Release limit: controller plus two further compute hosts. The data model and
# the APIs are collections, so raising it needs qualification, not new shapes.
HOST_LIMIT = 3

# Placement states that hold a CPU/RAM reservation. ``unknown`` is included: a
# lost heartbeat never frees capacity.
ACTIVE_STATES = ("reserved", "running", "unknown")


class ClusterError(Exception):
    """A refusal with a machine-readable reason."""

    def __init__(self, reason: str, message: str, *, status: int = 409, data: Any = None) -> None:
        super().__init__(message)
        self.reason = reason
        self.message = message
        self.status = status
        self.data = data

    def envelope(self) -> dict[str, Any]:
        body = {"code": self.status, "status": "fail", "reason": self.reason, "message": self.message}
        if self.data is not None:
            body["data"] = self.data
        return body


class HostUnreachable(ClusterError):
    """The outcome on the host is not known."""

    def __init__(self, message: str) -> None:
        super().__init__("host_unreachable", message, status=503)


def token_key(secret: str) -> str:
    """What the controller stores for a one-time secret, and the HMAC key."""
    return hashlib.sha256(secret.encode()).hexdigest()


def enrollment_proof(key: str, payload: dict[str, Any]) -> str:
    """MAC over an enrollment request, so the secret never crosses the wire."""
    encoded = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()
    return hmac.new(bytes.fromhex(key), encoded, hashlib.sha256).hexdigest()
