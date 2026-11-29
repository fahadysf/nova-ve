# Copyright (c) 2026 Fahad Yousuf <fahadysf@gmail.com>
# SPDX-License-Identifier: Apache-2.0

"""Bounded packet capture of one lab node interface on this host (#436).

Runs on the execution host. Callers authorize the lab first, then name only
``(lab_data, node_id, interface_index)``: the host interface is derived from
the node's live runtime record, never taken from the request. The privileged
``nova-ve-capture.py`` helper returns the PCAP on stdout, so a capture is held
in memory and leaves no file behind.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import subprocess
import threading
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from app.services import host_net
from app.services.node_runtime_service import NodeRuntimeError, NodeRuntimeService

_logger = logging.getLogger("nova-ve.capture")

_HELPER_BIN_DEFAULT = "/opt/nova-ve/bin/nova-ve-capture.py"
_SYSFS_NET = Path("/sys/class/net")
_SAFE_LAB_ID = re.compile(r"[A-Za-z0-9_.-]{1,128}")
_PCAP_MAGICS = (b"\xd4\xc3\xb2\xa1", b"\x4d\x3c\xb2\xa1", b"\xa1\xb2\xc3\xd4", b"\xa1\xb2\x3c\x4d")
_TAP_KINDS = frozenset({"qemu", "iol", "dynamips"})
_MAX_INTERFACE_INDEX = 99
_MIB = 1024 * 1024

# name -> (default, minimum, maximum). The helper enforces the same maxima.
CAPTURE_LIMITS: dict[str, tuple[int, int, int]] = {
    "duration_s": (10, 1, 60),
    "max_bytes": (8 * _MIB, 4096, 16 * _MIB),
    "max_packets": (10_000, 1, 100_000),
    "snaplen": (65535, 64, 65535),
}
# Captures are buffered in memory, so concurrency bounds memory use too.
MAX_CONCURRENT_CAPTURES = 2

# Helper startup + drain allowance on top of the requested duration.
_HELPER_GRACE_S = 30.0
_CANCEL_GRACE_S = 8.0
_PROBE_TIMEOUT_S = 5.0
_PROBE_TTL_S = 60.0

_slots_lock = threading.Lock()
_active: list["_Slot"] = []
_probe_cache: tuple[float, dict[str, Any]] | None = None


class CaptureError(RuntimeError):
    """A refused or failed capture; ``reason`` is machine readable."""

    def __init__(self, reason: str, message: str, status: int = 409):
        super().__init__(message)
        self.reason = reason
        self.message = message
        self.status = status

    def envelope(self) -> dict[str, Any]:
        return {"code": self.status, "status": "fail", "reason": self.reason, "message": self.message}


@dataclass(frozen=True)
class CaptureTarget:
    lab_id: str
    node_id: int
    interface_index: int
    interface: str
    ifindex: int
    generation: str


@dataclass(frozen=True)
class CaptureResult:
    pcap: bytes
    filename: str
    node_id: int
    interface_index: int
    stop_reason: str  # duration | packet_limit | byte_limit
    packets: int
    dropped: int | None

    def metadata(self) -> dict[str, Any]:
        return {
            "filename": self.filename,
            "node_id": self.node_id,
            "interface_index": self.interface_index,
            "stop_reason": self.stop_reason,
            "packets": self.packets,
            "bytes": len(self.pcap),
            "dropped": self.dropped,
        }

    def headers(self) -> dict[str, str]:
        return {
            "Content-Disposition": f'attachment; filename="{self.filename}"',
            "Cache-Control": "private, no-store",
            "X-Content-Type-Options": "nosniff",
            "X-Capture-Stop-Reason": self.stop_reason,
            "X-Capture-Packets": str(self.packets),
        }


def _helper_bin() -> str:
    return os.environ.get("NOVA_VE_CAPTURE_HELPER_BIN", _HELPER_BIN_DEFAULT)


def _helper_argv(*args: str) -> list[str]:
    return [host_net._sudo_bin(), "-n", _helper_bin(), *args]


def _limits_description() -> dict[str, dict[str, int]]:
    return {
        name: {"default": default, "min": low, "max": high}
        for name, (default, low, high) in CAPTURE_LIMITS.items()
    }


def normalize_limits(**requested: Any) -> dict[str, int]:
    """Apply defaults and refuse (rather than clamp) out-of-range values."""
    unknown = requested.keys() - CAPTURE_LIMITS.keys()
    if unknown:
        raise CaptureError("invalid_request", "Unknown capture setting.", 400)
    limits: dict[str, int] = {}
    for name, (default, low, high) in CAPTURE_LIMITS.items():
        value = requested.get(name)
        if value is None:
            value = default
        if type(value) is not int or not low <= value <= high:
            raise CaptureError(
                "invalid_request", f"{name} must be an integer from {low} to {high}.", 400
            )
        limits[name] = value
    return limits


def capture_capability(*, refresh: bool = False) -> dict[str, Any]:
    """Whether this host can capture now (blocking; cached for a minute)."""
    global _probe_cache

    def answer(reason: str | None, message: str | None) -> dict[str, Any]:
        return {
            "available": reason is None,
            "reason": reason,
            "message": message,
            "limits": _limits_description(),
        }

    if host_net.sandbox_mode():
        return answer("sandbox", "Packet capture is unavailable in sandbox mode.")
    cached = _probe_cache
    if not refresh and cached and time.monotonic() - cached[0] < _PROBE_TTL_S:
        return cached[1]
    try:
        proc = subprocess.run(
            _helper_argv("probe"),
            shell=False, check=False, capture_output=True, timeout=_PROBE_TIMEOUT_S,
            stdin=subprocess.DEVNULL,
        )
    except (OSError, subprocess.SubprocessError):
        result = answer("helper_unavailable", "The capture helper could not be run.")
    else:
        if proc.returncode == 0:
            result = answer(None, None)
        else:
            report = _helper_report(proc.stderr)
            if report.get("error"):
                result = answer(str(report["error"]), str(report.get("message") or ""))
            else:
                result = answer(
                    "helper_unavailable",
                    "The capture helper is not installed or not permitted on this host.",
                )
    _probe_cache = (time.monotonic(), result)
    return result


def _record_interfaces(runtime: dict[str, Any]) -> set[str]:
    """Every host interface name a runtime record claims."""
    names: set[str] = set()
    for key in ("tap_names", "veth_host_ends"):
        values = runtime.get(key)
        if isinstance(values, list):
            names.update(value for value in values if isinstance(value, str))
    attachments = runtime.get("interface_attachments")
    if isinstance(attachments, list):
        for entry in attachments:
            if isinstance(entry, dict):
                names.update(
                    value for value in (entry.get("tap_name"), entry.get("host_end"))
                    if isinstance(value, str)
                )
    return names


def _owned_interface(runtime: dict[str, Any], lab_id: str, node_id: int, index: int) -> str:
    """The host interface the live runtime holds for ``index``."""
    kind = runtime.get("kind")
    missing = CaptureError(
        "interface_not_found", "This interface has no capture point on the running node."
    )
    attachments = runtime.get("interface_attachments")
    matching = [
        entry for entry in (attachments if isinstance(attachments, list) else [])
        if isinstance(entry, dict) and entry.get("interface_index") == index
    ]
    if kind == "docker":
        name = host_net.veth_host_name(lab_id, node_id, index)
        if not any(entry.get("host_end") == name for entry in matching):
            raise missing
    elif kind in _TAP_KINDS:
        name = host_net.tap_name(lab_id, node_id, index)
        taps = runtime.get("tap_names")
        if not isinstance(taps, list) or name not in taps:
            raise missing
        if any(entry.get("tap_name") not in (None, name) for entry in matching):
            raise missing
    else:
        raise CaptureError("capture_unsupported", "This node runtime does not support capture.")
    return name


def _read_ifindex(name: str) -> int:
    try:
        return int((_SYSFS_NET / name / "ifindex").read_text(encoding="ascii").strip())
    except (OSError, ValueError) as exc:
        raise CaptureError(
            "interface_not_found", "The interface does not exist on this host."
        ) from exc


def resolve_capture_target(
    lab_data: dict[str, Any],
    node_id: int,
    interface_index: int,
    *,
    runtime_service: NodeRuntimeService | None = None,
) -> CaptureTarget:
    """Map a lab interface to the exact live host interface owned by it (blocking)."""
    if type(node_id) is not int or not 1 <= node_id <= host_net.MAX_NODE_ID:
        raise CaptureError("invalid_request", "Invalid node id.", 400)
    if type(interface_index) is not int or not 0 <= interface_index <= _MAX_INTERFACE_INDEX:
        raise CaptureError("invalid_request", "Invalid interface index.", 400)
    lab_id = lab_data.get("id") if isinstance(lab_data, dict) else None
    if not isinstance(lab_id, str) or not _SAFE_LAB_ID.fullmatch(lab_id):
        raise CaptureError("invalid_request", "Invalid lab.", 400)
    nodes = lab_data.get("nodes")
    if not isinstance(nodes, dict) or not isinstance(nodes.get(str(node_id)), dict):
        raise CaptureError("node_not_found", "The node is not part of this lab.", 404)

    service = runtime_service or NodeRuntimeService()
    try:
        runtime = service._runtime_record(lab_id, node_id, require_valid=True)
        generation = service.runtime_generation(lab_id, node_id) if runtime else None
    except NodeRuntimeError as exc:
        raise CaptureError("node_state_invalid", str(exc)) from exc
    if (
        not runtime
        or not generation
        or runtime.get("lab_id") != lab_id
        or runtime.get("node_id") != node_id
    ):
        raise CaptureError("node_not_running", "The node is not running on this host.")

    try:
        name = _owned_interface(runtime, lab_id, node_id, interface_index)
    except host_net.HostNetInstanceIdMissing as exc:
        raise CaptureError("capture_unavailable", "This host has no instance identity.", 503) from exc

    # Interface names carry a 16-bit lab hash. Refuse a name that another live
    # node also claims instead of guessing whose traffic it carries.
    for state_path in service.runtime_dir.glob("*.json"):
        other = service._read_runtime_record(state_path)
        if (
            other
            and (other["lab_id"], other["node_id"]) != (lab_id, node_id)
            and name in _record_interfaces(other)
            and service._is_runtime_alive(other)
        ):
            raise CaptureError(
                "ownership_conflict", "Another running node claims this host interface."
            )

    return CaptureTarget(
        lab_id, node_id, interface_index, name, _read_ifindex(name), generation
    )


class _Slot:
    """A bounded admission slot; one capture per host interface."""

    interface: str | None = None

    def __enter__(self) -> "_Slot":
        with _slots_lock:
            if len(_active) >= MAX_CONCURRENT_CAPTURES:
                raise CaptureError(
                    "capture_busy", "Too many captures are running. Retry shortly.", 429
                )
            _active.append(self)
        return self

    def claim(self, interface: str) -> None:
        with _slots_lock:
            if any(slot.interface == interface for slot in _active):
                raise CaptureError(
                    "capture_busy", "A capture is already running on this interface.", 429
                )
            self.interface = interface

    def __exit__(self, *_exc: object) -> None:
        with _slots_lock:
            _active.remove(self)


def _helper_report(stderr: bytes) -> dict[str, Any]:
    """The JSON object on the helper's last stderr line, or ``{}``."""
    lines = stderr.decode("utf-8", "replace").strip().splitlines()
    try:
        report = json.loads(lines[-1]) if lines else {}
    except ValueError:
        return {}
    return report if isinstance(report, dict) else {}


async def _read_bounded(stream: asyncio.StreamReader, limit: int) -> tuple[bytes, bool]:
    """Drain ``stream``, keeping at most ``limit`` bytes."""
    data = bytearray()
    overflow = False
    while chunk := await stream.read(65536):
        if len(data) + len(chunk) > limit:
            overflow = True
        else:
            data += chunk
    return bytes(data), overflow


async def _stop_helper(process: asyncio.subprocess.Process, io: "asyncio.Future[Any]") -> None:
    """Cancel through stdin EOF and reap the helper, even if cancelled again."""

    async def stop() -> None:
        if process.stdin is not None:
            process.stdin.close()
        for escalate in (process.terminate, process.kill, None):
            try:
                await asyncio.wait_for(asyncio.shield(io), _CANCEL_GRACE_S)
                return
            except asyncio.TimeoutError:
                if escalate is None:
                    break
                try:
                    escalate()
                except (ProcessLookupError, PermissionError):
                    pass
            except Exception:  # noqa: BLE001 - the original error wins
                return
        io.cancel()
        _logger.error("capture helper pid=%s did not exit", process.pid)

    cleanup = asyncio.ensure_future(stop())
    cancelled = False
    while not cleanup.done():
        try:
            await asyncio.shield(cleanup)
        except asyncio.CancelledError:
            cancelled = True
    if cancelled:
        raise asyncio.CancelledError


async def _run_helper(target: CaptureTarget, limits: dict[str, int]) -> tuple[bytes, dict[str, Any]]:
    argv = _helper_argv(
        "capture",
        target.interface,
        str(target.ifindex),
        str(limits["duration_s"]),
        str(limits["max_bytes"]),
        str(limits["max_packets"]),
        str(limits["snaplen"]),
    )
    try:
        # stdin stays open for the capture's lifetime: EOF cancels it, also
        # when this backend process exits.
        process = await asyncio.create_subprocess_exec(
            *argv,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
    except OSError as exc:
        raise CaptureError("capture_unavailable", "The capture helper could not be run.", 503) from exc

    assert process.stdout is not None and process.stderr is not None
    io = asyncio.gather(
        _read_bounded(process.stdout, limits["max_bytes"]),
        _read_bounded(process.stderr, 65536),
        process.wait(),
    )
    try:
        (stdout, overflow), (stderr, _), returncode = await asyncio.wait_for(
            asyncio.shield(io), limits["duration_s"] + _HELPER_GRACE_S
        )
    except asyncio.TimeoutError as exc:
        await _stop_helper(process, io)
        raise CaptureError("capture_failed", "The capture did not finish in time.", 502) from exc
    except BaseException:
        await _stop_helper(process, io)
        raise
    if process.stdin is not None:
        process.stdin.close()

    report = _helper_report(stderr)
    if returncode != 0:
        reason = report.get("error")
        if not reason:
            raise CaptureError(
                "capture_unavailable",
                "The capture helper is not installed or not permitted on this host.",
                503,
            )
        if reason == "interface_changed":
            raise CaptureError(reason, "The interface changed during the capture. Retry.")
        if str(reason).endswith("_unavailable"):
            raise CaptureError("capture_unavailable", str(report.get("message") or reason), 503)
        _logger.warning("capture helper failed on %s: %s", target.interface, report.get("message"))
        raise CaptureError("capture_failed", "The packet capture failed on this host.", 502)
    if (
        overflow
        or stdout[:4] not in _PCAP_MAGICS
        or report.get("stop_reason") not in ("duration", "packet_limit", "byte_limit")
        or type(report.get("packets")) is not int
    ):
        raise CaptureError("capture_failed", "The capture helper returned invalid data.", 502)
    return stdout, report


async def capture_interface(
    lab_data: dict[str, Any],
    node_id: int,
    interface_index: int,
    *,
    duration_s: int | None = None,
    max_bytes: int | None = None,
    max_packets: int | None = None,
    snaplen: int | None = None,
    runtime_service: NodeRuntimeService | None = None,
) -> CaptureResult:
    """Capture one authorized lab interface and return the PCAP.

    Cancelling the awaiting task stops the capture and reaps the helper.
    """
    limits = normalize_limits(
        duration_s=duration_s, max_bytes=max_bytes, max_packets=max_packets, snaplen=snaplen
    )
    if host_net.sandbox_mode():
        raise CaptureError("capture_unavailable", "Packet capture is unavailable in sandbox mode.", 503)

    def resolve() -> CaptureTarget:
        return resolve_capture_target(
            lab_data, node_id, interface_index, runtime_service=runtime_service
        )

    with _Slot() as slot:
        target = await asyncio.to_thread(resolve)
        slot.claim(target.interface)
        pcap, report = await _run_helper(target, limits)
        try:
            unchanged = await asyncio.to_thread(resolve) == target
        except CaptureError:
            unchanged = False
        if not unchanged:
            raise CaptureError("interface_changed", "The interface changed during the capture. Retry.")

    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    _logger.info(
        "captured lab=%s node=%s interface=%s bytes=%d stop=%s",
        target.lab_id, node_id, interface_index, len(pcap), report["stop_reason"],
    )
    dropped = report.get("dropped")
    return CaptureResult(
        pcap=pcap,
        filename=f"node{node_id}-if{interface_index}-{stamp}.pcap",
        node_id=node_id,
        interface_index=interface_index,
        stop_reason=report["stop_reason"],
        packets=report["packets"],
        dropped=dropped if type(dropped) is int else None,
    )
