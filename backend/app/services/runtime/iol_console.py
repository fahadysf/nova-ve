# SPDX-License-Identifier: Apache-2.0
"""Console process for one IOL/IOU node.

An IOL image is reachable only through its terminal. This process owns that
terminal: it launches the image, serves the node's telnet console and appends
the output to the console log. It runs outside the backend (or compute agent),
so restarting the service leaves the console and the device untouched (#465).

    python -I -S iol_console.py --port PORT --log FILE -- IMAGE [ARG ...]

It reports to its launcher on stdout, one JSON object per line:
``{"pid": N}`` once the image runs, then ``{"ready": true}``; ``{"error": ...}``
in place of either if the launch fails. It exits when the image exits. SIGTERM
stops the image first, and on Linux the image is killed if this process dies
without doing so, so it is never left running without a console.

Standard library only: the launcher runs this file by path, without the
application or its dependencies on ``sys.path``.
"""

from __future__ import annotations

import argparse
import ctypes
import json
import os
import select
import signal
import socket
import subprocess
import sys
import time
from typing import Any, BinaryIO

_TELNET_IAC = 255
_TELNET_WILL = 251
_TELNET_DO = 253
_TELNET_SB = 250
_TELNET_SE = 240
_TELNET_ECHO = 1
_TELNET_SUPPRESS_GO_AHEAD = 3
_TELNET_OPTION_COMMANDS = {251, 252, 253, 254}  # WILL, WONT, DO, DONT
_TELNET_SERVER_NEGOTIATION = bytes(
    [
        _TELNET_IAC,
        _TELNET_WILL,
        _TELNET_ECHO,
        _TELNET_IAC,
        _TELNET_WILL,
        _TELNET_SUPPRESS_GO_AHEAD,
    ]
)

# How long the image must stay up before the launch counts as successful.
_STARTUP_GRACE_SECONDS = 0.1
_STOP_TIMEOUT_SECONDS = 3.0
_PR_SET_PDEATHSIG = 1


class _TelnetInputFilter:
    """Strip telnet command bytes before forwarding client input to IOS."""

    def __init__(self) -> None:
        self._state = "data"

    def feed(self, data: bytes) -> bytes:
        output = bytearray()
        for byte in data:
            if self._state == "data":
                if byte == _TELNET_IAC:
                    self._state = "iac"
                else:
                    output.append(byte)
                continue

            if self._state == "iac":
                if byte == _TELNET_IAC:
                    output.append(_TELNET_IAC)
                    self._state = "data"
                elif byte in _TELNET_OPTION_COMMANDS:
                    self._state = "option"
                elif byte == _TELNET_SB:
                    self._state = "subnegotiation"
                else:
                    self._state = "data"
                continue

            if self._state == "option":
                self._state = "data"
                continue

            if self._state == "subnegotiation":
                if byte == _TELNET_IAC:
                    self._state = "subnegotiation_iac"
                continue

            if self._state == "subnegotiation_iac":
                self._state = "data" if byte == _TELNET_SE else "subnegotiation"

        return bytes(output)


class IolConsoleBridge:
    """Tiny TCP-to-PTY bridge for IOL stdio consoles."""

    def __init__(
        self,
        *,
        process: subprocess.Popen[bytes],
        master_fd: int,
        server: socket.socket,
        log_handle: BinaryIO,
    ) -> None:
        self.process = process
        self.master_fd = master_fd
        self._server = server
        self._log = log_handle
        self._clients: dict[socket.socket, _TelnetInputFilter] = {}
        self._terminal_open = True
        server.setblocking(False)
        os.set_blocking(master_fd, False)

    def close(self) -> None:
        for client in list(self._clients):
            self._drop_client(client)
        self._server.close()
        os.close(self.master_fd)

    def _drop_client(self, client: socket.socket) -> None:
        self._clients.pop(client, None)
        try:
            client.close()
        except OSError:
            pass

    def _forward_output(self) -> bool:
        """Move one chunk of console output to the log and clients."""
        try:
            data = os.read(self.master_fd, 4096)
        except BlockingIOError:
            return False
        except OSError:
            data = b""
        if not data:
            # The image closed its terminal. Stop watching it, or select()
            # would report it readable forever.
            self._terminal_open = False
            return False
        try:
            self._log.write(data)
        except OSError:
            pass  # A full disk must not cost the node its console.
        for client in list(self._clients):
            try:
                client.sendall(data)
            except OSError:
                self._drop_client(client)
        return True

    def drain(self) -> None:
        """Collect whatever the image printed before it exited."""
        deadline = time.monotonic() + 1.0
        while self._terminal_open and time.monotonic() < deadline:
            if not self._forward_output():
                return

    def poll_once(self, timeout: float = 0.2) -> None:
        readables: list[Any] = [self._server, *self._clients]
        if self._terminal_open:
            readables.append(self.master_fd)
        ready, _, _ = select.select(readables, [], [], timeout)
        for item in ready:
            if item is self._server:
                try:
                    client, _ = self._server.accept()
                    client.setblocking(False)
                    client.sendall(_TELNET_SERVER_NEGOTIATION)
                    self._clients[client] = _TelnetInputFilter()
                except OSError:
                    pass
                continue
            if item == self.master_fd:
                self._forward_output()
                continue
            if item not in self._clients:
                continue  # Dropped while handling an earlier item.
            try:
                data = item.recv(4096)
            except OSError:
                self._drop_client(item)
                continue
            if not data:
                self._drop_client(item)
                continue
            data = self._clients[item].feed(data)
            if not data:
                continue
            try:
                os.write(self.master_fd, data)
            except OSError:
                self._drop_client(item)


def _die_with_parent() -> Any:
    """A pre-exec hook that has the kernel kill the image if we die (Linux)."""
    if not sys.platform.startswith("linux"):
        return None
    libc = ctypes.CDLL(None, use_errno=True)
    parent = os.getpid()

    def hook() -> None:
        libc.prctl(_PR_SET_PDEATHSIG, signal.SIGKILL, 0, 0, 0)
        if os.getppid() != parent:  # We died before the request took effect.
            os._exit(1)

    return hook


def _signal_group(process: subprocess.Popen[bytes], signum: int) -> None:
    try:
        os.killpg(process.pid, signum)
    except (ProcessLookupError, PermissionError):
        pass


def _stop_image(process: subprocess.Popen[bytes]) -> None:
    if process.poll() is not None:
        return
    _signal_group(process, signal.SIGTERM)
    try:
        process.wait(timeout=_STOP_TIMEOUT_SECONDS)
    except subprocess.TimeoutExpired:
        _signal_group(process, signal.SIGKILL)
        process.wait()


def _report(message: dict[str, Any]) -> bool:
    """Tell the launcher; ``False`` if it is no longer listening."""
    try:
        os.write(sys.stdout.fileno(), json.dumps(message).encode("utf-8") + b"\n")
    except OSError:
        return False
    return True


def _detach_stdout() -> None:
    """Release the report pipe once the launcher has all it needs."""
    null_fd = os.open(os.devnull, os.O_WRONLY)
    os.dup2(null_fd, sys.stdout.fileno())
    os.close(null_fd)


def _open_listener(port: int) -> socket.socket:
    server = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        server.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        server.bind(("0.0.0.0", port))
        server.listen(4)
    except OSError:
        server.close()
        raise
    return server


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Serve one IOL node's console.")
    parser.add_argument("--port", type=int, required=True)
    parser.add_argument("--log", required=True)
    parser.add_argument("command", nargs="+")
    args = parser.parse_args(argv)

    stop_requested = False

    def request_stop(*_: Any) -> None:
        nonlocal stop_requested
        stop_requested = True

    signal.signal(signal.SIGTERM, request_stop)
    signal.signal(signal.SIGINT, request_stop)

    try:
        server = _open_listener(args.port)
        log_handle = open(args.log, "ab", buffering=0)
        master_fd, slave_fd = os.openpty()
    except OSError as exc:
        _report({"error": f"could not open the IOL console on port {args.port}: {exc}"})
        return 1
    try:
        process = subprocess.Popen(
            args.command,
            stdin=slave_fd,
            stdout=slave_fd,
            stderr=slave_fd,
            start_new_session=True,
            preexec_fn=_die_with_parent(),
        )
    except (OSError, subprocess.SubprocessError) as exc:
        _report({"error": str(exc), "errno": getattr(exc, "errno", None)})
        return 1
    finally:
        os.close(slave_fd)

    bridge = IolConsoleBridge(
        process=process, master_fd=master_fd, server=server, log_handle=log_handle
    )
    try:
        # A launcher that goes away mid-launch never records the node, so the
        # image must not stay up: nothing could find or stop it.
        if not _report({"pid": process.pid}):
            return 1
        grace_ends = time.monotonic() + _STARTUP_GRACE_SECONDS
        while process.poll() is None and time.monotonic() < grace_ends:
            bridge.poll_once(0.02)
        if process.poll() is not None:
            bridge.drain()
            _report({"error": "exited"})
            return 1
        if not _report({"ready": True}):
            return 1
        _detach_stdout()
        while not stop_requested and process.poll() is None:
            bridge.poll_once()
        if process.poll() is not None:
            bridge.drain()
        return 0
    finally:
        _stop_image(process)
        bridge.close()
        log_handle.close()


if __name__ == "__main__":
    sys.exit(main())
