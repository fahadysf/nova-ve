#!/usr/bin/env python3
# Copyright (c) 2026 Fahad Yousuf <fahadysf@gmail.com>
# SPDX-License-Identifier: Apache-2.0

"""TCP/UDP forwarder from 0.0.0.0:LISTEN_PORT to TARGET_IP:TARGET_PORT.

Used by the nova-ve runtime in three shapes:

1. **Docker / netns-confined target** — when the container was started with
   ``--network none`` (Wave-6 manual-veth path) the ``docker run -p`` flag
   does nothing because Docker only spawns its userland ``docker-proxy`` for
   containers with at least one Docker-managed network. Pass the container's
   init pid as ``<node_pid>`` and the worker enters that netns via setns(2)
   before dialing ``TARGET_IP:TARGET_PORT``.

2. **Dynamips console (pid=0)** — dynamips binds its console on ``127.0.0.1``
   only, which guacd (in its own compose container) cannot reach via
   ``host.docker.internal``. Pass ``0`` as ``<node_pid>`` and the worker
   skips setns and dials ``127.0.0.1:TARGET_PORT`` in the default netns — a
   plain TCP-to-TCP forwarder.

3. **Guest on a lab bridge (pid=0, ``--bind-bridge``)** — the target is a
   node on that bridge; the upstream socket is bound to the bridge device.

Listens on ``0.0.0.0:LISTEN_PORT`` in the default netns — the wildcard bind
the stock ``docker-proxy`` uses, so guacd (running in its own compose
container) reaches the listener via ``host.docker.internal``. For each
accepted TCP connection the parent forks a worker that splices bytes both
ways with select(2). The worker exits when either side closes; the parent
keeps accepting until the target process exits, or until the process named
by ``--watch-pid`` exits. ``--watch-pid`` ties a pid=0 proxy to the lifetime
of the process that owns its target.

UDP mode (``--proto udp``) keeps one connected upstream socket per client
address, bounded by a session cap and an idle timeout.

Invocation (root):
    nova-ve-console-proxy.py <node_pid> <listen_port> <target_port>
        [--proto tcp|udp] [--target-ip IPv4] [--bind-bridge NAME]
        [--watch-pid PID] [--log-id ID]
        node_pid = 0 → no setns (default-netns target)
        node_pid > 1 → setns into /proc/<node_pid>/ns/net

The script blocks. The privileged helper detaches it with a double fork and
``setsid`` and returns the spawned PID.
"""
from __future__ import annotations

import argparse
import ctypes
import ctypes.util
import fcntl
import ipaddress
import json
import os
import re
import select
import selectors
import signal
import socket
import stat
import sys
import time
from collections import OrderedDict
from datetime import datetime, timezone
from pathlib import Path
from typing import NoReturn

CLONE_NEWNET = 0x40000000
SO_BINDTODEVICE = getattr(socket, "SO_BINDTODEVICE", 25)
_LOG_DIR = Path("/var/log/nova-ve-console-proxy")
_MAX_LOG_BYTES = 64 * 1024
_MAX_LOG_FILES = 1024
_LOG_ID = re.compile(r"[0-9a-f]{32}")
NETNS_RUN_DIR = Path("/run/netns")
_OOB_NETNS = re.compile(r"nve-[0-9a-f]{4}-d[1-9][0-9]{0,2}-oob\Z")
_LEASE_LIMIT = 16 * 1024
_MAX_UDP_SESSIONS = 256
_UDP_IDLE_TIMEOUT = 60.0
_WATCH_POLL_INTERVAL = 1.0


class NetnsRestoreError(RuntimeError):
    """Raised when restoring the host network namespace after setns fails."""


def _make_log_room(directory: int) -> None:
    logs = []
    for name in os.listdir(directory):
        if not name.endswith(".log") or _LOG_ID.fullmatch(name[:-4]) is None:
            continue
        info = os.stat(name, dir_fd=directory, follow_symlinks=False)
        if stat.S_ISREG(info.st_mode) and info.st_uid == os.geteuid() and info.st_nlink == 1:
            logs.append((info.st_mtime_ns, name))
    for _, name in sorted(logs)[:max(0, len(logs) + 1 - _MAX_LOG_FILES)]:
        os.unlink(name, dir_fd=directory)


def _log_event(log_id: str | None, event: str, error: BaseException | None = None) -> None:
    """Best-effort diagnostics with no guest payload or caller-supplied path."""
    if log_id is None or _LOG_ID.fullmatch(log_id) is None:
        return
    suffix = ""
    if isinstance(error, OSError) and error.errno is not None:
        suffix = f" errno={error.errno}"
    elif error is not None:
        suffix = f" error={type(error).__name__}"
    stamp = datetime.now(timezone.utc).isoformat(timespec="seconds")
    record = f"{stamp} {event}{suffix}\n".encode("ascii")
    try:
        _LOG_DIR.mkdir(mode=0o700, exist_ok=True)
        directory = os.open(_LOG_DIR, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            info = os.fstat(directory)
            if info.st_uid != os.geteuid() or info.st_mode & 0o077:
                return
            fcntl.flock(directory, fcntl.LOCK_EX | fcntl.LOCK_NB)
            flags = os.O_WRONLY | os.O_APPEND | os.O_NOFOLLOW | os.O_NONBLOCK
            name = f"{log_id}.log"
            try:
                fd = os.open(name, flags, dir_fd=directory)
            except FileNotFoundError:
                _make_log_room(directory)
                fd = os.open(name, flags | os.O_CREAT | os.O_EXCL, mode=0o600, dir_fd=directory)
            try:
                info = os.fstat(fd)
                if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid()
                        or info.st_nlink != 1 or info.st_mode & 0o077):
                    return
                if os.fstat(fd).st_size + len(record) > _MAX_LOG_BYTES:
                    os.ftruncate(fd, 0)
                os.write(fd, record)
            finally:
                os.close(fd)
        finally:
            os.close(directory)
    except BlockingIOError:
        return
    except OSError:
        print("console proxy diagnostics unavailable", file=sys.stderr)


def _setns_fd(fd: int, *, label: str) -> None:
    libc = ctypes.CDLL(ctypes.util.find_library("c") or "libc.so.6", use_errno=True)
    rc = libc.setns(fd, CLONE_NEWNET)
    if rc != 0:
        err = ctypes.get_errno()
        raise OSError(err, f"setns({label}, NEWNET) failed: {os.strerror(err)}")


def _bind_to_device(sock: socket.socket, bridge: str | None) -> None:
    if not bridge:
        return
    sock.setsockopt(socket.SOL_SOCKET, SO_BINDTODEVICE, bridge.encode("ascii") + b"\0")


def _read_proc_start_time(pid: int) -> str | None:
    try:
        raw = Path(f"/proc/{pid}/stat").read_text()
    except OSError:
        return None
    rparen = raw.rfind(")")
    if rparen == -1:
        return None
    fields = raw[rparen + 2 :].split()
    if len(fields) <= 19:
        return None
    return fields[19]


def _open_watch_handle(pid: int | None) -> tuple[int | None, str | None, bool]:
    """``(pidfd, start time, already exited)`` for the process a proxy watches.

    A pidfd cannot be fooled by a recycled pid. The start time is the fallback
    for kernels without ``pidfd_open``.
    """
    if pid is None:
        return None, None, False
    pidfd: int | None = None
    if hasattr(os, "pidfd_open"):
        try:
            pidfd = os.pidfd_open(pid)
        except ProcessLookupError:
            return None, None, True
        except OSError:
            pidfd = None
    start_time = _read_proc_start_time(pid)
    if pidfd is None and start_time is None and Path("/proc").is_dir():
        return None, None, True
    return pidfd, start_time, False


def _watch_pid_exited(
    pid: int | None,
    pidfd: int | None,
    expected_start_time: str | None,
    already_dead: bool = False,
) -> bool:
    if pid is None:
        return False
    if already_dead:
        return True
    if pidfd is not None:
        poller = select.poll()
        poller.register(pidfd, select.POLLIN)
        return bool(poller.poll(0))
    if expected_start_time is not None:
        current = _read_proc_start_time(pid)
        return current is None or current != expected_start_time
    try:
        os.kill(pid, 0)
        return False
    except ProcessLookupError:
        return True
    except PermissionError:
        return False


def _splice(a: socket.socket, b: socket.socket) -> None:
    """Bidirectionally forward bytes between two sockets until either closes."""
    socks = [a, b]
    try:
        while True:
            readable, _, errored = select.select(socks, [], socks, None)
            if errored:
                return
            for src in readable:
                try:
                    chunk = src.recv(65536)
                except OSError:
                    return
                if not chunk:
                    return
                dst = b if src is a else a
                try:
                    dst.sendall(chunk)
                except OSError:
                    return
    finally:
        for s in socks:
            try:
                s.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            try:
                s.close()
            except OSError:
                pass


def _is_routable(ip: ipaddress.IPv4Address) -> bool:
    return not (
        ip.is_loopback
        or ip.is_link_local
        or ip.is_multicast
        or ip.is_unspecified
        or ip.is_reserved
        or (int(ip) >> 24) == 0
        or int(ip) == 0xFFFFFFFF
    )


def _lease_target(lease_file: str) -> str:
    """The management target recorded in the lease of a node's management segment.

    The lease comes from the DHCP client the helper started for that segment
    and is read again for every connection, because the node may hand out
    another address on renewal.
    """
    fd = os.open(lease_file, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC)
    if not stat.S_ISREG(os.fstat(fd).st_mode):
        os.close(fd)
        raise ValueError("lease file is not a regular file")
    with os.fdopen(fd, "rb") as handle:
        raw = handle.read(_LEASE_LIMIT + 1)
    if len(raw) > _LEASE_LIMIT:
        raise ValueError("lease file is too large")
    lease = json.loads(raw)
    if not isinstance(lease, dict) or lease.get("status") != "bound":
        raise ValueError("lease is not bound")
    target = lease.get("target_ip")
    if not isinstance(target, str):
        raise ValueError("lease has no target")
    ip = ipaddress.IPv4Address(target)
    client = lease.get("client_ip")
    if not _is_routable(ip) or (isinstance(client, str) and ip == ipaddress.IPv4Address(client)):
        raise ValueError("lease target is not a routable peer address")
    return str(ip)


def _serve_one(
    client: socket.socket,
    target_pid: int,
    target_ip: str,
    target_port: int,
    bind_bridge: str | None,
    log_id: str | None,
    netns: str | None = None,
    lease_file: str | None = None,
) -> NoReturn:
    """Worker: dial ``target_ip:target_port`` and splice bytes to the client.

    The dial happens in the network namespace of ``target_pid``'s container,
    in the named namespace ``netns``, or in the host's own. ``lease_file``
    names the lease whose management target is dialled instead of
    ``target_ip``.
    """
    try:
        if lease_file is not None:
            target_ip = _lease_target(lease_file)
        ns_path = (
            str(NETNS_RUN_DIR / netns) if netns is not None
            else f"/proc/{target_pid}/ns/net" if target_pid > 0
            else None
        )
        if ns_path is not None:
            ns_fd = os.open(ns_path, os.O_RDONLY)
            try:
                _setns_fd(ns_fd, label=ns_path)
            finally:
                os.close(ns_fd)
        upstream = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        _bind_to_device(upstream, bind_bridge)
        upstream.connect((target_ip, target_port))
    except (OSError, ValueError) as exc:
        _log_event(log_id, "upstream-connect-failed", exc)
        try:
            client.close()
        except OSError:
            pass
        os._exit(1)
    _splice(client, upstream)
    os._exit(0)


def _close_udp_session(
    sock: socket.socket,
    sel: selectors.BaseSelector | None = None,
) -> None:
    if sel is not None:
        try:
            sel.unregister(sock)
        except (KeyError, ValueError, OSError):
            pass
    try:
        sock.close()
    except OSError:
        pass


def _udp_touch_or_evict(
    sessions: OrderedDict[tuple[str, int], tuple[socket.socket, float]],
    client_addr: tuple[str, int],
    upstream_sock: socket.socket,
    sel: selectors.BaseSelector | None = None,
    *,
    now: float | None = None,
) -> None:
    """Record traffic from ``client_addr``; drop the least recent sessions past the cap."""
    stamp = time.monotonic() if now is None else now
    if client_addr in sessions:
        sessions[client_addr] = (upstream_sock, stamp)
        sessions.move_to_end(client_addr)
        return
    while len(sessions) >= _MAX_UDP_SESSIONS:
        _old_addr, (old_sock, _last_seen) = sessions.popitem(last=False)
        _close_udp_session(old_sock, sel)
    sessions[client_addr] = (upstream_sock, stamp)
    sessions.move_to_end(client_addr)


def _udp_evict_idle(
    sessions: OrderedDict[tuple[str, int], tuple[socket.socket, float]],
    sel: selectors.BaseSelector | None = None,
    *,
    now: float | None = None,
) -> None:
    stamp = time.monotonic() if now is None else now
    expired = [
        addr
        for addr, (_sock, last_seen) in sessions.items()
        if stamp - last_seen >= _UDP_IDLE_TIMEOUT
    ]
    for addr in expired:
        sock, _ = sessions.pop(addr)
        _close_udp_session(sock, sel)


def main() -> int:
    parser = argparse.ArgumentParser(prog="nova-ve-console-proxy.py")
    parser.add_argument("pid", type=int)
    parser.add_argument("listen_port", type=int)
    parser.add_argument("target_port", type=int)
    parser.add_argument("--proto", default="tcp", choices=("tcp", "udp"))
    parser.add_argument("--target-ip", default=None)
    parser.add_argument("--bind-bridge", default=None)
    parser.add_argument("--watch-pid", type=int, default=None)
    parser.add_argument("--log-id", default=None)
    parser.add_argument("--netns", default=None)
    parser.add_argument("--lease-file", default=None)
    try:
        args = parser.parse_args()
    except SystemExit as exc:
        return int(exc.code) if isinstance(exc.code, int) else 2

    log_id = args.log_id
    if log_id is not None and _LOG_ID.fullmatch(log_id) is None:
        print("invalid console proxy log identifier", file=sys.stderr)
        return 2

    target_ip = "127.0.0.1"
    if args.target_ip is not None:
        try:
            target_ip = str(ipaddress.IPv4Address(args.target_ip))
        except ValueError:
            print("invalid target ip", file=sys.stderr)
            return 2

    target_pid = args.pid
    listen_port = args.listen_port
    target_port = args.target_port
    watch_pid = args.watch_pid

    # pid=0 is the no-setns sentinel; >1 is a real pid; pid=1 (init) is rejected.
    if (target_pid != 0 and target_pid <= 1) or not (
        1024 <= listen_port <= 65535
    ) or not (1 <= target_port <= 65535):
        print("argument out of range", file=sys.stderr)
        return 2
    if watch_pid is not None and watch_pid <= 1:
        print("watch_pid out of range", file=sys.stderr)
        return 2

    netns = args.netns
    if netns is not None and (
        target_pid != 0 or args.proto != "tcp" or _OOB_NETNS.fullmatch(netns) is None
    ):
        print("--netns needs pid 0, tcp and a nova-ve management namespace", file=sys.stderr)
        return 2
    lease_file = args.lease_file
    if lease_file is not None and netns is None:
        print("--lease-file needs --netns", file=sys.stderr)
        return 2

    serve = _serve_udp if args.proto == "udp" else _serve_tcp
    options = (netns, lease_file) if args.proto == "tcp" else ()
    try:
        return serve(target_pid, listen_port, target_ip, target_port, args.bind_bridge, watch_pid, log_id, *options)
    except Exception as exc:
        _log_event(log_id, "proxy-failed", exc)
        raise


def _target_dead(
    target_pid: int,
    watch_pid: int | None,
    watch_pidfd: int | None,
    watch_start: str | None,
    already_dead: bool = False,
) -> bool:
    if target_pid > 0 and not os.path.exists(f"/proc/{target_pid}/ns/net"):
        return True
    return _watch_pid_exited(watch_pid, watch_pidfd, watch_start, already_dead)


def _open_watch(listener: socket.socket, target_pid: int, watch_pid: int | None, listener_data):
    """Register the listener and the watch handle on a fresh selector."""
    sel = selectors.DefaultSelector()
    sel.register(listener, selectors.EVENT_READ, data=listener_data)
    # Without an explicit watch pid the proxy follows the target process.
    effective_watch = watch_pid if watch_pid is not None else (target_pid if target_pid > 0 else None)
    watch_pidfd, watch_start, watch_dead = _open_watch_handle(effective_watch)
    if watch_pidfd is not None:
        sel.register(watch_pidfd, selectors.EVENT_READ, data="watch_pidfd")
    return sel, effective_watch, watch_pidfd, watch_start, watch_dead


def _close_watch(watch_pidfd: int | None) -> None:
    if watch_pidfd is not None:
        try:
            os.close(watch_pidfd)
        except OSError:
            pass


def _serve_tcp(
    target_pid: int,
    listen_port: int,
    target_ip: str,
    target_port: int,
    bind_bridge: str | None,
    watch_pid: int | None,
    log_id: str | None,
    netns: str | None = None,
    lease_file: str | None = None,
) -> int:
    listener: socket.socket | None = None
    sel: selectors.BaseSelector | None = None
    watch_pidfd: int | None = None
    try:
        listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        # Bind 0.0.0.0 so guacd (in its own compose container) can reach this
        # listener via host.docker.internal — matches stock docker-proxy.
        listener.bind(("0.0.0.0", listen_port))
        listener.listen(64)
        listener.setblocking(False)
        _log_event(log_id, "listening")

        # Reap zombie workers.
        signal.signal(signal.SIGCHLD, signal.SIG_IGN)

        sel, effective_watch, watch_pidfd, watch_start, watch_dead = _open_watch(
            listener, target_pid, watch_pid, "listener"
        )

        while True:
            events = sel.select(timeout=_WATCH_POLL_INTERVAL)
            if _target_dead(target_pid, effective_watch, watch_pidfd, watch_start, watch_dead):
                _log_event(log_id, "target-namespace-missing")
                return 0
            for key, _mask in events:
                if key.data == "watch_pidfd":
                    _log_event(log_id, "target-namespace-missing")
                    return 0
                try:
                    client, _addr = listener.accept()
                except (BlockingIOError, InterruptedError, ConnectionAbortedError):
                    continue
                client.setblocking(True)
                if _target_dead(target_pid, effective_watch, watch_pidfd, watch_start, watch_dead):
                    try:
                        client.close()
                    except OSError:
                        pass
                    _log_event(log_id, "target-namespace-missing")
                    return 0
                worker = os.fork()
                if worker == 0:
                    try:
                        sel.close()
                        listener.close()
                        _close_watch(watch_pidfd)
                    except OSError:
                        pass
                    _serve_one(client, target_pid, target_ip, target_port, bind_bridge, log_id, netns, lease_file)
                else:
                    try:
                        client.close()
                    except OSError:
                        pass
    finally:
        if sel is not None:
            try:
                sel.close()
            except OSError:
                pass
        if listener is not None:
            try:
                listener.close()
            except OSError:
                pass
        _close_watch(watch_pidfd)


def _open_udp_upstream(
    host_ns_fd: int | None,
    target_ns_fd: int | None,
    target_pid: int,
    target_ip: str,
    target_port: int,
    bind_bridge: str | None,
) -> socket.socket:
    """A non-blocking UDP socket connected to the target.

    The TCP path forks a worker per connection that enters the target
    namespace and exits. This server handles every client in one process, so
    it enters the target namespace, creates the connected socket, which keeps
    that namespace, and returns to the host namespace.
    """
    if target_ns_fd is not None:
        assert host_ns_fd is not None
        label = f"/proc/{target_pid}/ns/net"
        _setns_fd(target_ns_fd, label=label)
        upstream: socket.socket | None = None
        try:
            upstream = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            upstream.setblocking(False)
            upstream.connect((target_ip, target_port))
        except BaseException:
            if upstream is not None:
                try:
                    upstream.close()
                except OSError:
                    pass
            try:
                _setns_fd(host_ns_fd, label="/proc/self/ns/net")
            except OSError as restore_exc:
                raise NetnsRestoreError("failed to restore host network namespace") from restore_exc
            raise
        try:
            _setns_fd(host_ns_fd, label="/proc/self/ns/net")
        except OSError as restore_exc:
            try:
                upstream.close()
            except OSError:
                pass
            raise NetnsRestoreError("failed to restore host network namespace") from restore_exc
        return upstream
    upstream = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        upstream.setblocking(False)
        _bind_to_device(upstream, bind_bridge)
        upstream.connect((target_ip, target_port))
        return upstream
    except BaseException:
        try:
            upstream.close()
        except OSError:
            pass
        raise


def _serve_udp(
    target_pid: int,
    listen_port: int,
    target_ip: str,
    target_port: int,
    bind_bridge: str | None,
    watch_pid: int | None,
    log_id: str | None,
) -> int:
    host_ns_fd: int | None = None
    target_ns_fd: int | None = None
    watch_pidfd: int | None = None
    listener: socket.socket | None = None
    sel: selectors.BaseSelector | None = None
    sessions: OrderedDict[tuple[str, int], tuple[socket.socket, float]] = OrderedDict()
    try:
        if target_pid > 0:
            host_ns_fd = os.open("/proc/self/ns/net", os.O_RDONLY)
            target_ns_fd = os.open(f"/proc/{target_pid}/ns/net", os.O_RDONLY)

        listener = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        listener.bind(("0.0.0.0", listen_port))
        listener.setblocking(False)
        _log_event(log_id, "listening")

        # Every key carries its kind; upstream keys also carry the client address.
        sel, effective_watch, watch_pidfd, watch_start, watch_dead = _open_watch(
            listener, target_pid, watch_pid, ("listener", None)
        )

        while True:
            events = sel.select(timeout=_WATCH_POLL_INTERVAL)
            now = time.monotonic()
            _udp_evict_idle(sessions, sel, now=now)
            if _target_dead(target_pid, effective_watch, watch_pidfd, watch_start, watch_dead):
                _log_event(log_id, "target-namespace-missing")
                return 0
            for key, _mask in events:
                kind, client_addr = key.data
                if kind == "watch_pidfd":
                    _log_event(log_id, "target-namespace-missing")
                    return 0
                if kind == "listener":
                    try:
                        payload, addr = listener.recvfrom(65535)
                    except OSError:
                        continue
                    if addr in sessions:
                        upstream, _ = sessions[addr]
                        _udp_touch_or_evict(sessions, addr, upstream, sel, now=now)
                    else:
                        try:
                            upstream = _open_udp_upstream(
                                host_ns_fd,
                                target_ns_fd,
                                target_pid,
                                target_ip,
                                target_port,
                                bind_bridge,
                            )
                        except OSError as exc:
                            _log_event(log_id, "upstream-connect-failed", exc)
                            continue
                        try:
                            sel.register(upstream, selectors.EVENT_READ, data=("upstream", addr))
                        except BaseException:
                            _close_udp_session(upstream, sel)
                            raise
                        _udp_touch_or_evict(sessions, addr, upstream, sel, now=now)
                    try:
                        upstream.send(payload)
                    except OSError as exc:
                        _log_event(log_id, "upstream-connect-failed", exc)
                elif kind == "upstream" and client_addr is not None:
                    entry = sessions.get(client_addr)
                    if entry is None:
                        continue
                    upstream, _ = entry
                    try:
                        reply = upstream.recv(65535)
                    except OSError:
                        continue
                    _udp_touch_or_evict(sessions, client_addr, upstream, sel, now=now)
                    try:
                        listener.sendto(reply, client_addr)
                    except OSError:
                        pass
    finally:
        if sel is not None:
            try:
                sel.close()
            except OSError:
                pass
        if listener is not None:
            try:
                listener.close()
            except OSError:
                pass
        for _addr, (sock, _ts) in list(sessions.items()):
            _close_udp_session(sock)
        _close_watch(watch_pidfd)
        for ns_fd in (host_ns_fd, target_ns_fd):
            if ns_fd is not None:
                try:
                    os.close(ns_fd)
                except OSError:
                    pass


if __name__ == "__main__":
    sys.exit(main())
