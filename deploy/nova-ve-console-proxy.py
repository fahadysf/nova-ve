#!/usr/bin/env python3
# Copyright (c) 2026 Fahad Yousuf <fahadysf@gmail.com>
# SPDX-License-Identifier: Apache-2.0

"""TCP/UDP forwarder from host:LISTEN_PORT to a target IP:TARGET_PORT."""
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
_NETNS_RUN_DIR = Path(os.environ.get("NOVA_VE_NETNS_RUN_DIR", "/var/run/netns"))
_NETNS_RE = re.compile(r"^nve-[0-9a-f]{4}-d[0-9]{1,3}-oob\Z")
_MAX_LEASE_BYTES = 16384
_PENDING_LOG_INTERVAL = 5.0
_LOG_ID = re.compile(r"[0-9a-f]{32}")
_MAX_UDP_SESSIONS = 256
_UDP_IDLE_TIMEOUT = 60.0


class NetnsRestoreError(RuntimeError):
    """Raised when restoring the host network namespace after setns fails."""
_WATCH_POLL_INTERVAL = 1.0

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


def _load_libc():
    return ctypes.CDLL(ctypes.util.find_library("c") or "libc.so.6", use_errno=True)


def _setns_fd(fd: int, *, label: str) -> None:
    libc = _load_libc()
    rc = libc.setns(fd, CLONE_NEWNET)
    if rc != 0:
        err = ctypes.get_errno()
        raise OSError(err, f"setns({label}, NEWNET) failed: {os.strerror(err)}")


def _validate_netns_name(netns_name: str) -> str:
    if _NETNS_RE.fullmatch(netns_name) is None:
        raise ValueError(f"invalid netns name: {netns_name!r}")
    return netns_name


def _open_netns_fd(netns_name: str) -> tuple[int, Path]:
    _validate_netns_name(netns_name)
    ns_path = _NETNS_RUN_DIR / netns_name
    fd = os.open(ns_path, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC)
    return fd, ns_path


def _setns_to_netns(netns_name: str) -> None:
    fd, ns_path = _open_netns_fd(netns_name)
    try:
        _setns_fd(fd, label=str(ns_path))
    finally:
        os.close(fd)


def _validate_oob_target_ip(
    candidate: str,
    *,
    client_ip: str | None = None,
    prefixlen: int | None = None,
) -> tuple[str | None, str]:
    try:
        ip = ipaddress.IPv4Address(candidate)
    except (ValueError, ipaddress.AddressValueError):
        return None, "invalid IPv4 address"
    if (
        ip.is_unspecified
        or (int(ip) >> 24) == 0
        or ip.is_loopback
        or ip.is_link_local
        or ip.is_multicast
        or ip.is_reserved
        or ip == ipaddress.IPv4Address("255.255.255.255")
    ):
        return None, "forbidden IPv4 target address"
    if client_ip:
        try:
            client_addr = ipaddress.IPv4Address(client_ip)
        except (ValueError, ipaddress.AddressValueError):
            client_addr = None
        if client_addr is not None:
            if ip == client_addr:
                return None, "target IP cannot equal client IP"
            if isinstance(prefixlen, int) and not isinstance(prefixlen, bool) and 1 <= prefixlen <= 30:
                net = ipaddress.IPv4Interface(f"{client_addr}/{prefixlen}").network
                if ip in (net.network_address, net.broadcast_address):
                    return None, "target IP is subnet network or broadcast"
    return str(ip), ""


def _resolve_dynamic_target_with_client(
    lease_file: str | Path | None,
    explicit_target_ip: str | None,
    fallback_ip: str,
) -> tuple[str | None, str | None, str]:
    if lease_file is None:
        return (explicit_target_ip if explicit_target_ip is not None else fallback_ip), None, ""
    try:
        fd = os.open(lease_file, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC)
    except OSError as exc:
        return None, None, f"lease open failed: errno={exc.errno}"
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            return None, None, "lease file is not a regular file"
        if info.st_size > _MAX_LEASE_BYTES:
            return None, None, "lease file exceeds size limit"
        chunks: list[bytes] = []
        total = 0
        while total <= _MAX_LEASE_BYTES:
            chunk = os.read(fd, (_MAX_LEASE_BYTES + 1) - total)
            if not chunk:
                break
            chunks.append(chunk)
            total += len(chunk)
        if total > _MAX_LEASE_BYTES:
            return None, None, "lease file exceeds size limit"
        raw = b"".join(chunks)
    except OSError as exc:
        return None, None, f"lease read failed: errno={exc.errno}"
    finally:
        os.close(fd)

    try:
        payload = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return None, None, "invalid lease JSON"
    if not isinstance(payload, dict):
        return None, None, "invalid lease JSON structure"
    if payload.get("status") != "bound":
        return None, None, f"lease status={payload.get('status')!r}"

    candidate = explicit_target_ip if explicit_target_ip is not None else payload.get("target_ip")
    if not isinstance(candidate, str) or not candidate:
        return None, None, "missing target_ip in bound lease"
    client_ip = payload.get("client_ip") if isinstance(payload.get("client_ip"), str) else None
    prefixlen = payload.get("prefixlen") if isinstance(payload.get("prefixlen"), int) else None
    validated, reason = _validate_oob_target_ip(candidate, client_ip=client_ip, prefixlen=prefixlen)
    if validated is None:
        return None, None, reason
    return validated, client_ip, ""


def _resolve_dynamic_target(
    lease_file: str | Path | None,
    explicit_target_ip: str | None,
    fallback_ip: str,
) -> tuple[str | None, str]:
    target, _client_ip, reason = _resolve_dynamic_target_with_client(
        lease_file,
        explicit_target_ip,
        fallback_ip,
    )
    return target, reason


def _setns_to_pid(pid: int) -> None:
    fd = os.open(f"/proc/{pid}/ns/net", os.O_RDONLY)
    try:
        _setns_fd(fd, label=f"/proc/{pid}/ns/net")
    finally:
        os.close(fd)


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
        if poller.poll(0):
            return True
        return False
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


def _serve_one(
    client: socket.socket,
    target_pid: int,
    target_ip: str,
    target_port: int,
    bind_bridge: str | None,
    log_id: str | None,
    netns: str | None = None,
) -> NoReturn:
    """Worker: dial ``target_ip:target_port`` and splice bytes to the client."""
    try:
        if target_pid > 0:
            _setns_to_pid(target_pid)
        elif netns is not None:
            _setns_to_netns(netns)
        upstream = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        _bind_to_device(upstream, bind_bridge)
        upstream.connect((target_ip, target_port))
    except OSError as exc:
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

def _build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="nova-ve-console-proxy.py")
    parser.add_argument("pid", type=int)
    parser.add_argument("listen_port", type=int)
    parser.add_argument("target_port", type=int)
    parser.add_argument("legacy_log_id", nargs="?")
    parser.add_argument("--proto", default="tcp", choices=("tcp", "udp"))
    parser.add_argument("--target-ip", default=None)
    parser.add_argument("--bind-bridge", default=None)
    parser.add_argument("--netns", default=None)
    parser.add_argument("--lease-file", default=None)
    parser.add_argument("--watch-pid", type=int, default=None)
    parser.add_argument("--log-id", dest="flag_log_id", default=None)
    return parser


def main() -> int:
    parser = _build_arg_parser()
    try:
        args = parser.parse_args()
    except SystemExit as exc:
        return int(exc.code) if isinstance(exc.code, int) else 2

    log_id = args.flag_log_id if args.flag_log_id is not None else args.legacy_log_id
    if log_id is not None and _LOG_ID.fullmatch(log_id) is None:
        print("invalid console proxy log identifier", file=sys.stderr)
        return 2

    explicit_target_ip: str | None = None
    if args.target_ip is not None:
        try:
            explicit_target_ip = str(ipaddress.IPv4Address(args.target_ip))
        except (ValueError, ipaddress.AddressValueError):
            print("invalid target ip", file=sys.stderr)
            return 2
    target_ip = explicit_target_ip if explicit_target_ip is not None else "127.0.0.1"

    target_pid = args.pid
    listen_port = args.listen_port
    target_port = args.target_port
    watch_pid = args.watch_pid
    netns: str | None = args.netns
    lease_file: str | None = args.lease_file

    # pid=0 is the no-setns sentinel; >1 is a real pid; pid=1 (init) is rejected.
    if (target_pid != 0 and target_pid <= 1) or not (
        1024 <= listen_port <= 65535
    ) or not (1 <= target_port <= 65535):
        print("argument out of range", file=sys.stderr)
        return 2
    if watch_pid is not None and watch_pid <= 1:
        print("watch_pid out of range", file=sys.stderr)
        return 2
    if lease_file is not None and netns is None:
        print("--lease-file requires --netns", file=sys.stderr)
        return 2
    if netns is not None:
        if target_pid != 0:
            print("--netns requires pid 0", file=sys.stderr)
            return 2
        if args.bind_bridge is not None:
            print("--netns and --bind-bridge are mutually exclusive", file=sys.stderr)
            return 2
        try:
            _validate_netns_name(netns)
        except ValueError as exc:
            print(str(exc), file=sys.stderr)
            return 2
        if lease_file is None and explicit_target_ip is None:
            print("--netns requires --lease-file or --target-ip", file=sys.stderr)
            return 2
        if explicit_target_ip is not None:
            validated, reason = _validate_oob_target_ip(explicit_target_ip)
            if validated is None:
                print(f"invalid target ip: {reason}", file=sys.stderr)
                return 2

    try:
        if args.proto == "udp":
            return _serve_udp(
                target_pid,
                listen_port,
                target_ip,
                target_port,
                args.bind_bridge,
                watch_pid,
                log_id,
                netns=netns,
                lease_file=lease_file,
                explicit_target_ip=explicit_target_ip,
            )
        return _serve_tcp(
            target_pid,
            listen_port,
            target_ip,
            target_port,
            args.bind_bridge,
            watch_pid,
            log_id,
            netns=netns,
            lease_file=lease_file,
            explicit_target_ip=explicit_target_ip,
        )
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
    if _watch_pid_exited(watch_pid, watch_pidfd, watch_start, already_dead):
        return True
    return False


def _serve_tcp(
    target_pid: int,
    listen_port: int,
    target_ip: str,
    target_port: int,
    bind_bridge: str | None,
    watch_pid: int | None,
    log_id: str | None,
    *,
    netns: str | None = None,
    lease_file: str | None = None,
    explicit_target_ip: str | None = None,
) -> int:
    listener: socket.socket | None = None
    sel: selectors.BaseSelector | None = None
    watch_pidfd: int | None = None
    last_pending_log: float | None = None
    try:
        listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        listener.bind(("0.0.0.0", listen_port))
        listener.listen(64)
        listener.setblocking(False)
        _log_event(log_id, "listening")

        signal.signal(signal.SIGCHLD, signal.SIG_IGN)

        effective_watch = watch_pid if watch_pid is not None else (target_pid if target_pid > 0 else None)
        watch_pidfd, watch_start, watch_dead = _open_watch_handle(effective_watch)
        sel = selectors.DefaultSelector()
        sel.register(listener, selectors.EVENT_READ, data="listener")
        if watch_pidfd is not None:
            sel.register(watch_pidfd, selectors.EVENT_READ, data="watch_pidfd")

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
                resolved_ip = target_ip
                if lease_file is not None:
                    resolved_ip_opt, _reason = _resolve_dynamic_target(
                        lease_file,
                        explicit_target_ip,
                        target_ip,
                    )
                    if resolved_ip_opt is None:
                        try:
                            client.close()
                        except OSError:
                            pass
                        now = time.monotonic()
                        if last_pending_log is None or (now - last_pending_log) >= _PENDING_LOG_INTERVAL:
                            _log_event(log_id, "upstream-lease-pending")
                            last_pending_log = now
                        continue
                    resolved_ip = resolved_ip_opt
                worker = os.fork()
                if worker == 0:
                    try:
                        sel.close()
                        listener.close()
                        if watch_pidfd is not None:
                            os.close(watch_pidfd)
                    except OSError:
                        pass
                    _serve_one(
                        client,
                        target_pid,
                        resolved_ip,
                        target_port,
                        bind_bridge,
                        log_id,
                        netns=netns,
                    )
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
        if watch_pidfd is not None:
            try:
                os.close(watch_pidfd)
            except OSError:
                pass


def _open_udp_upstream(
    target_pid: int,
    host_ns_fd: int | None,
    target_ns_fd: int | None,
    target_ip: str,
    target_port: int,
    bind_bridge: str | None,
    *,
    ns_label: str | None = None,
) -> socket.socket:
    upstream: socket.socket | None = None
    if target_ns_fd is not None:
        assert host_ns_fd is not None
        label = ns_label or f"/proc/{target_pid}/ns/net"
        _setns_fd(target_ns_fd, label=label)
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
    *,
    netns: str | None = None,
    lease_file: str | None = None,
    explicit_target_ip: str | None = None,
) -> int:
    host_ns_fd: int | None = None
    target_ns_fd: int | None = None
    target_ns_label: str | None = None
    watch_pidfd: int | None = None
    listener: socket.socket | None = None
    sel: selectors.BaseSelector | None = None
    sessions: OrderedDict[tuple[str, int], tuple[socket.socket, float]] = OrderedDict()
    last_pending_log: float | None = None
    last_bound_key: tuple[str, str | None] | None = None
    try:
        if target_pid > 0:
            host_ns_fd = os.open("/proc/self/ns/net", os.O_RDONLY)
            target_ns_fd = os.open(f"/proc/{target_pid}/ns/net", os.O_RDONLY)
            target_ns_label = f"/proc/{target_pid}/ns/net"
        elif netns is not None:
            host_ns_fd = os.open("/proc/self/ns/net", os.O_RDONLY)
            target_ns_fd, ns_path = _open_netns_fd(netns)
            target_ns_label = str(ns_path)

        listener = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        listener.bind(("0.0.0.0", listen_port))
        listener.setblocking(False)
        _log_event(log_id, "listening")

        effective_watch = watch_pid if watch_pid is not None else (target_pid if target_pid > 0 else None)
        watch_pidfd, watch_start, watch_dead = _open_watch_handle(effective_watch)
        sel = selectors.DefaultSelector()
        sel.register(listener, selectors.EVENT_READ, data=("listener", None))
        if watch_pidfd is not None:
            sel.register(watch_pidfd, selectors.EVENT_READ, data=("watch_pidfd", None))

        def _clear_sessions() -> None:
            for _a, (sock, _ts) in list(sessions.items()):
                _close_udp_session(sock, sel)
            sessions.clear()

        while True:
            events = sel.select(timeout=_WATCH_POLL_INTERVAL)
            now = time.monotonic()
            _udp_evict_idle(sessions, sel, now=now)
            if _target_dead(target_pid, effective_watch, watch_pidfd, watch_start, watch_dead):
                _log_event(log_id, "target-namespace-missing")
                return 0
            if lease_file is not None and sessions:
                tick_target, tick_client, _ = _resolve_dynamic_target_with_client(
                    lease_file,
                    explicit_target_ip,
                    target_ip,
                )
                tick_key = (tick_target, tick_client) if tick_target is not None else None
                if tick_key is None or (last_bound_key is not None and tick_key != last_bound_key):
                    _clear_sessions()
                    last_bound_key = tick_key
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
                    resolved_ip = target_ip
                    if lease_file is not None:
                        resolved_opt, client_opt, _reason = _resolve_dynamic_target_with_client(
                            lease_file,
                            explicit_target_ip,
                            target_ip,
                        )
                        if resolved_opt is None:
                            if sessions:
                                _clear_sessions()
                            last_bound_key = None
                            if last_pending_log is None or (now - last_pending_log) >= _PENDING_LOG_INTERVAL:
                                _log_event(log_id, "upstream-lease-pending")
                                last_pending_log = now
                            continue
                        bound_key = (resolved_opt, client_opt)
                        if last_bound_key is not None and bound_key != last_bound_key and sessions:
                            _clear_sessions()
                        last_bound_key = bound_key
                        resolved_ip = resolved_opt
                    if addr in sessions:
                        upstream, _ = sessions[addr]
                        _udp_touch_or_evict(sessions, addr, upstream, sel, now=now)
                    else:
                        try:
                            upstream = _open_udp_upstream(
                                target_pid,
                                host_ns_fd,
                                target_ns_fd,
                                resolved_ip,
                                target_port,
                                bind_bridge,
                                ns_label=target_ns_label,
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
        if watch_pidfd is not None:
            try:
                os.close(watch_pidfd)
            except OSError:
                pass
        if host_ns_fd is not None:
            try:
                os.close(host_ns_fd)
            except OSError:
                pass
        if target_ns_fd is not None:
            try:
                os.close(target_ns_fd)
            except OSError:
                pass
if __name__ == "__main__":
    sys.exit(main())
