#!/usr/bin/python3 -I
# Copyright (c) 2026 Fahad Yousuf <fahadysf@gmail.com>
# SPDX-License-Identifier: Apache-2.0
"""nova-ve privileged packet-capture helper (#436).

Invoked via ``sudo`` by the un-privileged backend. Two fixed verbs:

    probe
    capture <iface> <ifindex> <seconds> <max-bytes> <max-packets> <snaplen>

``capture`` only accepts nova-ve node TAP and veth host-end names, requires the
interface to still carry the expected ifindex and kind, and runs ``tcpdump``
with a fixed argv. The helper opens no output file: a bounded PCAP is written
to stdout after the capture ends and the interface identity was re-checked.
Closing the helper's stdin (or signalling it) cancels the capture.

The helper limits *what kind* of interface can be captured, not which lab owns
it: lab ownership is checked by the backend, which already controls every node.

On success the last stderr line is a JSON summary; on failure it is
``{"error": <reason>, "message": <text>}`` and stdout stays empty.

Exit codes: 0 success, 2 invalid argument, 3 interface missing/changed,
4 capture tooling unavailable, 5 capture failed, 6 cancelled.
"""

from __future__ import annotations

import functools
import json
import os
import re
import select
import signal
import struct
import subprocess
import sys
import time

PROTOCOL = 1

TCPDUMP_BIN = "/usr/bin/tcpdump"
IP_BINS = ("/usr/sbin/ip", "/usr/bin/ip", "/sbin/ip")
CHILD_ENV = {"PATH": "/usr/sbin:/usr/bin:/sbin:/bin", "LC_ALL": "C"}

# Node TAPs (``nve<hash>d<node>i<iface>``) and docker veth host ends (``...h``).
# Bridges, uplinks, management veths and veth peers never match.
RE_IFACE = re.compile(r"nve[a-f0-9]{4}d[0-9]{1,3}i[0-9]{1,2}h?")
RE_NUMBER = re.compile(r"[0-9]{1,10}")

LIMITS = {
    "ifindex": (1, 2**31 - 1),
    "seconds": (1, 60),
    "max_bytes": (4096, 16 * 1024 * 1024),
    "max_packets": (1, 100_000),
    "snaplen": (64, 65535),
}

STARTUP_TIMEOUT_S = 5.0
DRAIN_TIMEOUT_S = 3.0
# A kernel alarm ends tcpdump even if this helper is killed outright.
BACKSTOP_MARGIN_S = int(STARTUP_TIMEOUT_S) + 2
STDERR_LIMIT = 8192
PCAP_HEADER_LEN = 24
PCAP_RECORD_LEN = 16
PCAP_MAX_RECORD = 262144
PCAP_MAGICS = {
    b"\xd4\xc3\xb2\xa1": "<",
    b"\x4d\x3c\xb2\xa1": "<",
    b"\xa1\xb2\xc3\xd4": ">",
    b"\xa1\xb2\x3c\x4d": ">",
}


class Failure(Exception):
    def __init__(self, code: int, reason: str, message: str):
        super().__init__(message)
        self.code = code
        self.reason = reason


class PcapBuffer:
    """Keep only whole PCAP records, never exceeding ``max_bytes``."""

    def __init__(self, max_bytes: int):
        self.max_bytes = max_bytes
        self.data = bytearray()
        self.packets = 0
        self.full = False
        self._pending = bytearray()
        self._endian = ""

    def feed(self, chunk: bytes) -> None:
        if self.full:
            return
        self._pending += chunk
        offset = 0
        if not self.data:
            if len(self._pending) < PCAP_HEADER_LEN:
                return
            endian = PCAP_MAGICS.get(bytes(self._pending[:4]))
            if endian is None:
                raise Failure(5, "capture_failed", "tcpdump did not produce PCAP data")
            self._endian = endian
            self.data += self._pending[:PCAP_HEADER_LEN]
            offset = PCAP_HEADER_LEN
        while len(self._pending) - offset >= PCAP_RECORD_LEN:
            (length,) = struct.unpack_from(f"{self._endian}I", self._pending, offset + 8)
            if length > PCAP_MAX_RECORD:
                raise Failure(5, "capture_failed", "tcpdump produced a malformed record")
            size = PCAP_RECORD_LEN + length
            if len(self.data) + size > self.max_bytes:
                self.full = True
                self._pending = bytearray()
                return
            if len(self._pending) - offset < size:
                break
            self.data += self._pending[offset:offset + size]
            self.packets += 1
            offset += size
        del self._pending[:offset]


def parse_number(value: str, label: str) -> int:
    low, high = LIMITS[label]
    if not RE_NUMBER.fullmatch(value) or not low <= int(value) <= high:
        raise Failure(2, "invalid_request", f"{label} must be between {low} and {high}")
    return int(value)


def parse_iface(value: str) -> str:
    if len(value) > 15 or not RE_IFACE.fullmatch(value):
        raise Failure(2, "invalid_request", "not a nova-ve node interface")
    return value


def _executable(path: str) -> bool:
    return os.path.isfile(path) and os.access(path, os.X_OK)


def _ip_bin() -> str:
    for path in IP_BINS:
        if _executable(path):
            return path
    raise Failure(4, "ip_unavailable", "ip is not installed")


def require_tools() -> None:
    if not _executable(TCPDUMP_BIN):
        raise Failure(4, "tcpdump_unavailable", "tcpdump is not installed")
    _ip_bin()


def verify_interface(iface: str, ifindex: int) -> None:
    """Require ``iface`` to be the expected TAP/veth object right now."""
    changed = Failure(3, "interface_changed", "the interface is missing or was replaced")
    try:
        proc = subprocess.run(
            [_ip_bin(), "-j", "-d", "link", "show", "dev", iface],
            capture_output=True, text=True, check=False, timeout=5, env=CHILD_ENV,
        )
        if proc.returncode != 0:
            raise changed
        link = json.loads(proc.stdout)[0]
        info = link.get("linkinfo") or {}
        kind = info.get("info_kind")
        if link.get("ifname") != iface or link.get("ifindex") != ifindex:
            raise changed
        if iface.endswith("h"):
            matches = kind == "veth"
        else:
            matches = kind == "tun" and (info.get("info_data") or {}).get("type", "tap") == "tap"
        if not matches or link.get("link_type") != "ether":
            raise Failure(3, "interface_changed", "the interface is not the expected TAP/veth")
    except (OSError, subprocess.SubprocessError, ValueError, IndexError, KeyError, AttributeError) as exc:
        raise changed from exc


def capture_argv(iface: str, max_packets: int, snaplen: int) -> list[str]:
    return [
        TCPDUMP_BIN, "-i", iface, "-p", "-n", "-U", "--immediate-mode",
        "-s", str(snaplen), "-c", str(max_packets), "-w", "-",
    ]


def _arm_backstop(seconds: int) -> None:
    """Runs in the child: the alarm survives exec and tcpdump's privilege drop."""
    signal.signal(signal.SIGALRM, signal.SIG_DFL)
    signal.pthread_sigmask(signal.SIG_UNBLOCK, {signal.SIGALRM, signal.SIGINT})
    signal.alarm(seconds)


def run_capture(
    iface: str,
    ifindex: int,
    seconds: int,
    max_bytes: int,
    max_packets: int,
    snaplen: int,
    *,
    cancel_fd: int,
    cancelled: list[int],
) -> tuple[bytes, dict]:
    require_tools()
    verify_interface(iface, ifindex)
    try:
        proc = subprocess.Popen(
            capture_argv(iface, max_packets, snaplen),
            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            env=CHILD_ENV, start_new_session=True,
            preexec_fn=functools.partial(_arm_backstop, seconds + BACKSTOP_MARGIN_S),
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise Failure(4, "tcpdump_unavailable", "tcpdump could not be started") from exc

    buffer = PcapBuffer(max_bytes)
    errors = bytearray()
    assert proc.stdout is not None and proc.stderr is not None
    out_fd, err_fd = proc.stdout.fileno(), proc.stderr.fileno()
    streams = {out_fd, err_fd}
    ready = False
    stop_reason = ""
    deadline = time.monotonic() + STARTUP_TIMEOUT_S
    kill_at: float | None = None

    def stop(reason: str) -> None:
        nonlocal stop_reason, kill_at
        if not stop_reason:
            stop_reason = reason
            kill_at = time.monotonic() + DRAIN_TIMEOUT_S
            proc.send_signal(signal.SIGINT)

    try:
        while streams:
            watched = list(streams)
            if not stop_reason:
                watched.append(cancel_fd)
            readable, _, _ = select.select(watched, [], [], 0.05)
            if cancelled or cancel_fd in readable:
                # Any byte or EOF on the control stream cancels.
                raise Failure(6, "cancelled", "capture cancelled")
            for fd in readable:
                chunk = os.read(fd, 65536)
                if not chunk:
                    streams.discard(fd)
                    continue
                if fd == out_fd:
                    buffer.feed(chunk)
                    if buffer.full:
                        stop("byte_limit")
                else:
                    errors += chunk
                    del errors[:-STDERR_LIMIT]
                    if not ready and b"listening on " in errors:
                        # The socket is bound now; confirm it bound our interface.
                        verify_interface(iface, ifindex)
                        ready = True
                        if not stop_reason:
                            deadline = time.monotonic() + seconds
            now = time.monotonic()
            if kill_at is not None:
                if now >= kill_at:
                    break
            elif now >= deadline:
                if not ready:
                    raise Failure(5, "capture_failed", "tcpdump did not start in time")
                stop("duration")
        try:
            returncode = proc.wait(timeout=DRAIN_TIMEOUT_S)
        except subprocess.TimeoutExpired as exc:
            raise Failure(5, "capture_failed", "tcpdump did not stop") from exc
    finally:
        proc.kill()  # a no-op once tcpdump has been reaped
        proc.wait()
        proc.stdout.close()
        proc.stderr.close()

    # A node stopped or relinked underneath us invalidates the capture.
    verify_interface(iface, ifindex)
    detail = errors.decode("utf-8", "replace").strip()
    if not stop_reason:
        if returncode != 0 or not ready:
            lines = detail.splitlines()
            raise Failure(5, "capture_failed", lines[-1][:300] if lines else "tcpdump failed")
        stop_reason = "packet_limit" if buffer.packets >= max_packets else "duration"
    if not buffer.data:
        raise Failure(5, "capture_failed", "tcpdump produced no PCAP header")
    dropped = re.search(r"(\d+) packets? dropped by kernel", detail)
    return bytes(buffer.data), {
        "stop_reason": stop_reason,
        "packets": buffer.packets,
        "bytes": len(buffer.data),
        "dropped": int(dropped.group(1)) if dropped else None,
    }


def main(argv: list[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    cancelled: list[int] = []
    try:
        if args == ["probe"]:
            require_tools()
            print(json.dumps({"ok": True, "protocol": PROTOCOL}))
            return 0
        if len(args) != 7 or args[0] != "capture":
            raise Failure(2, "invalid_request", "usage: probe | capture <6 arguments>")
        iface = parse_iface(args[1])
        ifindex, seconds, max_bytes, max_packets, snaplen = (
            parse_number(value, label) for value, label in zip(args[2:], LIMITS)
        )
        for signum in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
            signal.signal(signum, lambda number, _frame: cancelled.append(number))
        data, summary = run_capture(
            iface, ifindex, seconds, max_bytes, max_packets, snaplen,
            cancel_fd=sys.stdin.fileno(), cancelled=cancelled,
        )
        try:
            sys.stdout.buffer.write(data)
            sys.stdout.buffer.flush()
        except BrokenPipeError as exc:
            # Point stdout away so interpreter shutdown does not flush again.
            os.dup2(os.open(os.devnull, os.O_WRONLY), sys.stdout.fileno())
            raise Failure(6, "cancelled", "the caller stopped reading") from exc
        print(json.dumps(summary), file=sys.stderr)
        return 0
    except Failure as exc:
        print(json.dumps({"error": exc.reason, "message": str(exc)}), file=sys.stderr)
        return exc.code


if __name__ == "__main__":
    sys.exit(main())
