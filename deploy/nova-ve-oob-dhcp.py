#!/usr/bin/env python3
# Copyright (c) 2026 Fahad Yousuf <fahadysf@gmail.com>
# SPDX-License-Identifier: Apache-2.0

"""Pure-Python DHCPv4 client daemon for isolated per-node OOB namespaces."""
from __future__ import annotations

import argparse
import ctypes
import errno
import ctypes.util
import fcntl
import ipaddress
import json
import os
import re
import secrets
import select
import selectors
import signal
import stat
import socket
import struct
import subprocess
import sys
import time
from pathlib import Path
from typing import Any, Callable, Sequence

CLONE_NEWNET = 0x40000000
AF_PACKET = getattr(socket, "AF_PACKET", 17)
ETH_P_IP = 0x0800
SIOCGIFHWADDR = 0x8927
SOL_PACKET = getattr(socket, "SOL_PACKET", 263)
PACKET_AUXDATA = getattr(socket, "PACKET_AUXDATA", 8)
TP_STATUS_CSUMNOTREADY = 1 << 3
TP_STATUS_CSUM_VALID = 1 << 7

BOOTREQUEST = 1
BOOTREPLY = 2
HTYPE_ETHER = 1
HLEN_ETHER = 6
DHCP_MAGIC_COOKIE = b"\x63\x82\x53\x63"

DHCPDISCOVER = 1
DHCPOFFER = 2
DHCPREQUEST = 3
DHCPDECLINE = 4
DHCPACK = 5
DHCPNAK = 6
DHCPRELEASE = 7

DHCP_CLIENT_PORT = 68
DHCP_SERVER_PORT = 67
BROADCAST_MAC = b"\xff\xff\xff\xff\xff\xff"
BROADCAST_IP = "255.255.255.255"
UNSPECIFIED_IP = "0.0.0.0"

MIN_LEASE_SECONDS = 60
MAX_LEASE_SECONDS = 604800
DEFAULT_LEASE_SECONDS = 3600
DISCOVER_BACKOFF_SECONDS = (1.0, 2.0, 4.0, 8.0, 10.0)
REQUEST_BACKOFF_SECONDS = (1.0, 2.0, 4.0)
WATCH_POLL_INTERVAL = 1.0
DEFAULT_PRL = (1, 3, 6, 15, 28, 51, 54)

NETNS_RUN_DIR = Path(os.environ.get("NOVA_VE_NETNS_RUN_DIR", "/var/run/netns"))
IP_BIN = os.environ.get("NOVA_VE_IP_BIN") or "ip"
OOB_LEASE_ROOT = Path(os.environ.get("NOVA_VE_OOB_LEASE_ROOT", "/run/nova-ve/oob-leases"))
_TRUSTED_UID = 0
PROC_ROOT = Path(os.environ.get("NOVA_VE_PROC_ROOT", "/proc"))

RE_SAFE_NAME = re.compile(r"^[A-Za-z0-9._-]{1,128}\Z")
RE_IFACE = re.compile(r"^[A-Za-z0-9_.-]{1,15}\Z")


def _load_libc():
    return ctypes.CDLL(ctypes.util.find_library("c") or "libc.so.6", use_errno=True)


def _setns_fd(fd: int, *, label: str) -> None:
    libc = _load_libc()
    rc = libc.setns(fd, CLONE_NEWNET)
    if rc != 0:
        err = ctypes.get_errno()
        raise OSError(err, f"setns({label}, NEWNET) failed: {os.strerror(err)}")


def _validate_netns_name(netns: str) -> str:
    if not RE_SAFE_NAME.fullmatch(netns) or netns in {".", ".."}:
        raise ValueError(f"invalid netns name: {netns!r}")
    return netns


def _validate_iface_name(iface: str) -> str:
    if not RE_IFACE.fullmatch(iface) or iface in {".", ".."}:
        raise ValueError(f"invalid interface name: {iface!r}")
    return iface


def enter_netns(netns: str, netns_run_dir: Path | None = None) -> None:
    """Enter the named network namespace without following symlinks."""
    name = _validate_netns_name(netns)
    base = netns_run_dir if netns_run_dir is not None else NETNS_RUN_DIR
    ns_path = base / name
    fd = os.open(ns_path, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC)
    try:
        _setns_fd(fd, label=str(ns_path))
    finally:
        os.close(fd)


def _read_proc_start_time(pid: int, proc_root: Path | None = None) -> str | None:
    root = proc_root if proc_root is not None else PROC_ROOT
    try:
        raw = (root / str(pid) / "stat").read_text()
    except OSError:
        return None
    rparen = raw.rfind(")")
    if rparen == -1:
        return None
    fields = raw[rparen + 2 :].split()
    if len(fields) <= 19:
        return None
    return fields[19]


def _open_watch_handle(
    pid: int | None,
    proc_root: Path | None = None,
) -> tuple[int | None, str | None, bool]:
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
    start_time = _read_proc_start_time(pid, proc_root=proc_root)
    root = proc_root if proc_root is not None else PROC_ROOT
    if pidfd is None and start_time is None and root.is_dir():
        return None, None, True
    return pidfd, start_time, False


def _watch_pid_exited(
    pid: int | None,
    pidfd: int | None,
    expected_start_time: str | None,
    already_dead: bool = False,
    proc_root: Path | None = None,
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
        current = _read_proc_start_time(pid, proc_root=proc_root)
        return current is None or current != expected_start_time
    try:
        os.kill(pid, 0)
        return False
    except ProcessLookupError:
        return True
    except PermissionError:
        return False


def parse_mac_address(mac: str) -> bytes:
    cleaned = mac.strip().replace("-", ":")
    parts = cleaned.split(":")
    if len(parts) != 6 or any(len(part) != 2 for part in parts):
        raise ValueError(f"invalid MAC address: {mac!r}")
    try:
        raw = bytes(int(part, 16) for part in parts)
    except ValueError as exc:
        raise ValueError(f"invalid MAC address: {mac!r}") from exc
    if raw == b"\x00" * 6:
        raise ValueError(f"invalid zero MAC address: {mac!r}")
    return raw


def get_iface_mac(iface: str, mac_override: str | None = None) -> bytes:
    """Resolve the 6-byte hardware address for ``iface`` inside the active netns."""
    if mac_override is not None:
        return parse_mac_address(mac_override)
    _validate_iface_name(iface)
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
            ifreq = struct.pack("256s", iface.encode("ascii"))
            info = fcntl.ioctl(sock.fileno(), SIOCGIFHWADDR, ifreq)
            raw = info[18:24]
            if len(raw) == 6 and raw != b"\x00" * 6:
                return raw
    except OSError:
        pass
    proc = subprocess.run(
        [IP_BIN, "-j", "link", "show", "dev", iface],
        capture_output=True,
        text=True,
        shell=False,
        check=True,
    )
    entries = json.loads(proc.stdout)
    if not entries or not entries[0].get("address"):
        raise RuntimeError(f"failed to resolve MAC address for {iface}")
    return parse_mac_address(str(entries[0]["address"]))


def ipv4_checksum(data: bytes) -> int:
    """Compute RFC 1071 16-bit one's complement checksum."""
    if len(data) % 2:
        data = data + b"\x00"
    total = 0
    for i in range(0, len(data), 2):
        total += (data[i] << 8) | data[i + 1]
    while total >> 16:
        total = (total & 0xFFFF) + (total >> 16)
    return (~total) & 0xFFFF


def udp_checksum(src_ip: bytes, dst_ip: bytes, udp_segment: bytes) -> int:
    pseudo = src_ip + dst_ip + struct.pack("!BBH", 0, socket.IPPROTO_UDP, len(udp_segment))
    csum = ipv4_checksum(pseudo + udp_segment)
    return 0xFFFF if csum == 0 else csum


def build_udp_ipv4_eth_frame(
    *,
    src_mac: bytes,
    dst_mac: bytes,
    src_ip: str,
    dst_ip: str,
    src_port: int,
    dst_port: int,
    payload: bytes,
    ip_id: int | None = None,
) -> bytes:
    """Wrap a UDP payload in an Ethernet + IPv4 + UDP frame with valid checksums."""
    if len(src_mac) != 6 or len(dst_mac) != 6:
        raise ValueError("MAC addresses must be 6 bytes")
    src_ip_bytes = socket.inet_aton(src_ip)
    dst_ip_bytes = socket.inet_aton(dst_ip)
    udp_len = 8 + len(payload)
    udp_zero = struct.pack("!HHHH", src_port, dst_port, udp_len, 0) + payload
    udp_csum = udp_checksum(src_ip_bytes, dst_ip_bytes, udp_zero)
    udp_segment = struct.pack("!HHHH", src_port, dst_port, udp_len, udp_csum) + payload

    ident = secrets.randbits(16) if ip_id is None else (ip_id & 0xFFFF)
    total_len = 20 + len(udp_segment)
    ip_header_zero = struct.pack(
        "!BBHHHBBH4s4s",
        0x45,
        0,
        total_len,
        ident,
        0,
        64,
        socket.IPPROTO_UDP,
        0,
        src_ip_bytes,
        dst_ip_bytes,
    )
    ip_csum = ipv4_checksum(ip_header_zero)
    ip_header = struct.pack(
        "!BBHHHBBH4s4s",
        0x45,
        0,
        total_len,
        ident,
        0,
        64,
        socket.IPPROTO_UDP,
        ip_csum,
        src_ip_bytes,
        dst_ip_bytes,
    )
    eth_header = struct.pack("!6s6sH", dst_mac, src_mac, ETH_P_IP)
    return eth_header + ip_header + udp_segment


def parse_udp_ipv4_eth_frame(
    frame: bytes,
    *,
    verify_udp_checksum: bool = True,
) -> tuple[bytes, bytes, str, str, int, int, bytes] | None:
    """Parse an Ethernet + IPv4 + UDP frame, rejecting malformed/corrupted packets."""
    if len(frame) < 14 + 20 + 8:
        return None
    dst_mac, src_mac, ethertype = struct.unpack("!6s6sH", frame[:14])
    if ethertype != ETH_P_IP:
        return None

    ip_bytes = frame[14:]
    ver_ihl = ip_bytes[0]
    if (ver_ihl >> 4) != 4:
        return None
    ihl = ver_ihl & 0x0F
    ip_hdr_len = ihl * 4
    if ihl < 5 or len(ip_bytes) < ip_hdr_len + 8:
        return None

    _v, _tos, total_len, _ident, flags_frag, _ttl, proto, _csum, src_raw, dst_raw = struct.unpack(
        "!BBHHHBBH4s4s", ip_bytes[:20]
    )
    if proto != socket.IPPROTO_UDP:
        return None
    if (flags_frag & 0x3FFF) != 0:
        return None
    if total_len < ip_hdr_len + 8 or len(ip_bytes) < total_len:
        return None
    if ipv4_checksum(ip_bytes[:ip_hdr_len]) != 0:
        return None

    udp_bytes = ip_bytes[ip_hdr_len:total_len]
    src_port, dst_port, udp_len, udp_csum = struct.unpack("!HHHH", udp_bytes[:8])
    if udp_len < 8 or udp_len > len(udp_bytes):
        return None
    udp_segment = udp_bytes[:udp_len]
    if verify_udp_checksum and udp_csum != 0:
        pseudo = src_raw + dst_raw + struct.pack("!BBH", 0, socket.IPPROTO_UDP, udp_len)
        if ipv4_checksum(pseudo + udp_segment) != 0:
            return None

    return (
        src_mac,
        dst_mac,
        socket.inet_ntoa(src_raw),
        socket.inet_ntoa(dst_raw),
        src_port,
        dst_port,
        udp_segment[8:],
    )


def build_dhcp_packet(
    *,
    msg_type: int,
    xid: int,
    mac: bytes,
    ciaddr: str = UNSPECIFIED_IP,
    requested_ip: str | None = None,
    server_id: str | None = None,
    broadcast: bool = True,
    prl: Sequence[int] = DEFAULT_PRL,
    secs: int = 0,
) -> bytes:
    """Build a DHCPv4 BOOTREQUEST packet."""
    if len(mac) != HLEN_ETHER:
        raise ValueError("MAC must be 6 bytes")
    pkt = bytearray(236)
    pkt[0] = BOOTREQUEST
    pkt[1] = HTYPE_ETHER
    pkt[2] = HLEN_ETHER
    pkt[3] = 0
    struct.pack_into("!I", pkt, 4, xid & 0xFFFFFFFF)
    struct.pack_into("!HH", pkt, 8, secs & 0xFFFF, 0x8000 if broadcast else 0)
    pkt[12:16] = socket.inet_aton(ciaddr)
    pkt[28 : 28 + HLEN_ETHER] = mac

    opts = bytearray(DHCP_MAGIC_COOKIE)
    opts += bytes((53, 1, msg_type & 0xFF))
    opts += bytes((61, 7, HTYPE_ETHER)) + mac
    if requested_ip is not None:
        opts += bytes((50, 4)) + socket.inet_aton(requested_ip)
    if server_id is not None:
        opts += bytes((54, 4)) + socket.inet_aton(server_id)
    if prl:
        prl_bytes = bytes(opt & 0xFF for opt in prl)
        opts += bytes((55, len(prl_bytes))) + prl_bytes
    opts.append(255)
    return bytes(pkt + opts)


def _parse_dhcp_options(raw_opts: bytes) -> dict[int, bytes]:
    parsed: dict[int, bytes] = {}
    idx = 0
    length = len(raw_opts)
    while idx < length:
        code = raw_opts[idx]
        idx += 1
        if code == 0:
            continue
        if code == 255:
            break
        if idx >= length:
            break
        opt_len = raw_opts[idx]
        idx += 1
        if idx + opt_len > length:
            break
        value = raw_opts[idx : idx + opt_len]
        idx += opt_len
        if code in parsed:
            parsed[code] += value
        else:
            parsed[code] = value
    return parsed


def parse_dhcp_packet(data: bytes) -> dict[str, Any] | None:
    """Parse a DHCPv4 packet; return None when truncated or malformed."""
    if len(data) < 240:
        return None
    if data[236:240] != DHCP_MAGIC_COOKIE:
        return None
    op, htype, hlen, _hops, xid, secs, flags, ci_raw, yi_raw, si_raw, gi_raw = struct.unpack(
        "!BBBBIHH4s4s4s4s", data[:28]
    )
    chaddr = data[28 : 28 + min(hlen, 16)]
    opts = _parse_dhcp_options(data[240:])

    msg_type_bytes = opts.get(53)
    msg_type = msg_type_bytes[0] if msg_type_bytes and len(msg_type_bytes) >= 1 else None

    subnet_mask: str | None = None
    if 1 in opts and len(opts[1]) >= 4:
        subnet_mask = socket.inet_ntoa(opts[1][:4])

    routers: list[str] = []
    if 3 in opts and len(opts[3]) >= 4:
        raw_routers = opts[3]
        for off in range(0, len(raw_routers) - (len(raw_routers) % 4), 4):
            routers.append(socket.inet_ntoa(raw_routers[off : off + 4]))

    server_id: str | None = None
    if 54 in opts and len(opts[54]) >= 4:
        server_id = socket.inet_ntoa(opts[54][:4])

    lease_time: int | None = None
    if 51 in opts and len(opts[51]) >= 4:
        lease_time = struct.unpack("!I", opts[51][:4])[0]

    return {
        "op": op,
        "htype": htype,
        "hlen": hlen,
        "xid": xid,
        "secs": secs,
        "flags": flags,
        "ciaddr": socket.inet_ntoa(ci_raw),
        "yiaddr": socket.inet_ntoa(yi_raw),
        "siaddr": socket.inet_ntoa(si_raw),
        "giaddr": socket.inet_ntoa(gi_raw),
        "chaddr": chaddr,
        "msg_type": msg_type,
        "subnet_mask": subnet_mask,
        "routers": routers,
        "router_ip": routers[0] if routers else None,
        "server_id": server_id,
        "lease_time": lease_time,
        "options": opts,
    }


def _is_forbidden_unicast(ip: ipaddress.IPv4Address) -> str | None:
    if ip.is_unspecified:
        return "unspecified address"
    if (int(ip) >> 24) == 0:
        return "this-network address (0.0.0.0/8)"
    if ip.is_loopback:
        return "loopback address"
    if ip.is_link_local:
        return "link-local address"
    if ip.is_multicast:
        return "multicast address"
    if ip == ipaddress.IPv4Address(BROADCAST_IP):
        return "broadcast address"
    if ip.is_reserved:
        return "reserved address"
    return None


def _parse_subnet_mask(mask_str: str | None) -> tuple[int, str, str]:
    """Return ``(prefixlen, subnet_mask, diagnostic)``; fallback to /24 only if omitted."""
    if mask_str is None:
        return 24, "255.255.255.0", "option 1 subnet mask omitted; defaulted to /24"
    try:
        net = ipaddress.IPv4Network(f"0.0.0.0/{mask_str}")
    except (ValueError, ipaddress.NetmaskValueError) as exc:
        raise ValueError(f"invalid subnet mask {mask_str!r}") from exc
    if net.prefixlen < 1 or net.prefixlen > 30:
        raise ValueError(f"unsupported subnet prefixlen /{net.prefixlen}")
    return net.prefixlen, str(net.netmask), ""


def _validate_client_ip(yiaddr: str, prefixlen: int) -> ipaddress.IPv4Network:
    ip = ipaddress.IPv4Address(yiaddr)
    reason = _is_forbidden_unicast(ip)
    if reason is not None:
        raise ValueError(f"invalid leased client_ip {yiaddr}: {reason}")
    net = ipaddress.IPv4Interface(f"{ip}/{prefixlen}").network
    if net.prefixlen <= 30 and ip in (net.network_address, net.broadcast_address):
        raise ValueError(f"invalid leased client_ip {yiaddr}: network/broadcast address of {net}")
    return net


def _validate_target_candidate(
    candidate: str,
    client_addr: ipaddress.IPv4Address,
    client_net: ipaddress.IPv4Network,
) -> tuple[str | None, str]:
    try:
        ip = ipaddress.IPv4Address(candidate)
    except (ValueError, ipaddress.AddressValueError):
        return None, "invalid IPv4 syntax"
    reason = _is_forbidden_unicast(ip)
    if reason is not None:
        return None, reason
    if ip == client_addr:
        return None, "cannot equal leased client yiaddr"
    if client_net.prefixlen <= 30 and ip in client_net:
        if ip == client_net.network_address:
            return None, f"subnet network address of {client_net}"
        if ip == client_net.broadcast_address:
            return None, f"subnet broadcast address of {client_net}"
    return str(ip), ""


def _first_valid_router(
    router_ip: str | Sequence[str] | None,
    client_addr: ipaddress.IPv4Address,
    client_net: ipaddress.IPv4Network,
) -> str | None:
    router_candidates: list[str] = []
    if isinstance(router_ip, str):
        router_candidates.append(router_ip)
    elif router_ip is not None:
        router_candidates.extend(router_ip)

    for cand in router_candidates:
        valid, _ = _validate_target_candidate(cand, client_addr, client_net)
        if valid is not None:
            return valid
    return None


def _resolve_valid_server_ip(
    server_id: str | None,
    siaddr: str | None,
    client_addr: ipaddress.IPv4Address,
    client_net: ipaddress.IPv4Network,
) -> str | None:
    for cand in (server_id, siaddr):
        if not cand or cand == UNSPECIFIED_IP:
            continue
        valid, _ = _validate_target_candidate(cand, client_addr, client_net)
        if valid is not None:
            return valid
    return None


def resolve_dhcp_target(
    *,
    client_ip: str,
    prefixlen: int,
    router_ip: str | Sequence[str] | None,
    server_id: str | None,
    siaddr: str | None,
    target_override: str | None = "gateway",
) -> tuple[str | None, str, str]:
    """Resolve validated appliance target IP per spec §5.1; never returns ``yiaddr``."""
    client_addr = ipaddress.IPv4Address(client_ip)
    client_net = ipaddress.IPv4Interface(f"{client_addr}/{prefixlen}").network

    override = (target_override or "gateway").strip()
    if override and override.lower() != "gateway":
        valid, reason = _validate_target_candidate(override, client_addr, client_net)
        if valid is not None:
            return valid, "override", ""
        return None, "none", f"invalid dhcp target override {override!r}: {reason}"

    valid_router = _first_valid_router(router_ip, client_addr, client_net)
    if valid_router is not None:
        return valid_router, "router", ""

    if server_id:
        valid, _ = _validate_target_candidate(server_id, client_addr, client_net)
        if valid is not None:
            return valid, "server_id", ""

    if siaddr and siaddr != UNSPECIFIED_IP:
        valid, _ = _validate_target_candidate(siaddr, client_addr, client_net)
        if valid is not None:
            return valid, "siaddr", ""

    return (
        None,
        "none",
        "missing valid DHCP target (Option 3 router, Option 54 server_id, or siaddr)",
    )


def apply_netns_ip_config(
    iface: str,
    client_ip: str,
    prefixlen: int,
    router_ip: str | None,
    *,
    previous_cidr: str | None = None,
) -> None:
    """Apply leased IPv4 CIDR and optional default route inside the current netns."""
    _validate_iface_name(iface)
    new_cidr = f"{client_ip}/{prefixlen}"
    if previous_cidr and previous_cidr != new_cidr:
        subprocess.run(
            [IP_BIN, "addr", "del", previous_cidr, "dev", iface],
            capture_output=True,
            shell=False,
            check=False,
        )
    subprocess.run(
        [IP_BIN, "addr", "replace", new_cidr, "dev", iface],
        capture_output=True,
        shell=False,
        check=True,
    )
    if router_ip:
        proc = subprocess.run(
            [IP_BIN, "route", "replace", "default", "via", router_ip, "dev", iface],
            capture_output=True,
            shell=False,
            check=False,
        )
        if proc.returncode != 0:
            subprocess.run(
                [IP_BIN, "route", "replace", "default", "via", router_ip, "dev", iface, "onlink"],
                capture_output=True,
                shell=False,
                check=True,
            )
    else:
        subprocess.run(
            [IP_BIN, "route", "del", "default", "dev", iface],
            capture_output=True,
            shell=False,
            check=False,
        )


def flush_netns_ip_config(iface: str) -> None:
    """Clear IPv4 addresses on ``iface`` after lease expiry or DHCPNAK."""
    _validate_iface_name(iface)
    subprocess.run(
        [IP_BIN, "addr", "flush", "dev", iface],
        capture_output=True,
        shell=False,
        check=False,
    )


def _expected_trusted_uids() -> set[int]:
    return {_TRUSTED_UID, os.geteuid()}


def _check_trusted_dir_fd(
    fd: int,
    label: Path,
    *,
    allow_root_sticky: bool = False,
) -> None:
    info = os.fstat(fd)
    if not stat.S_ISDIR(info.st_mode):
        raise OSError(f"refusing to use {label}: not a plain directory")
    if info.st_uid not in _expected_trusted_uids():
        raise OSError(f"refusing to use {label}: untrusted owner uid {info.st_uid}")
    if info.st_mode & 0o022:
        if allow_root_sticky and info.st_uid == _TRUSTED_UID and (info.st_mode & stat.S_ISVTX):
            return
        raise OSError(f"refusing to use {label}: writable by group or others")


def _open_trusted_lease_dir(parent: Path, *, lease_root: Path | None = None) -> int:
    """Traverse and verify ``parent`` component-by-component via ``dir_fd`` with ``O_NOFOLLOW``."""
    root_cfg = lease_root if lease_root is not None else OOB_LEASE_ROOT
    root = Path(os.path.abspath(root_cfg))
    parent_abs = Path(os.path.abspath(parent))

    if os.name == "posix" and sys.platform == "darwin":
        darwin_prefix = {
            "/var": Path("/private/var"),
            "/tmp": Path("/private/tmp"),
            "/etc": Path("/private/etc"),
        }
        for link_prefix, real_prefix in darwin_prefix.items():
            if parent_abs == Path(link_prefix) or str(parent_abs).startswith(f"{link_prefix}/"):
                parent_abs = Path(str(parent_abs).replace(link_prefix, str(real_prefix), 1))
            if root == Path(link_prefix) or str(root).startswith(f"{link_prefix}/"):
                root = Path(str(root).replace(link_prefix, str(real_prefix), 1))

    def _open_step(part: str, cur_fd: int, label: Path, *, allow_root_sticky: bool) -> int:
        fd = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=cur_fd)
        try:
            _check_trusted_dir_fd(fd, label, allow_root_sticky=allow_root_sticky)
        except BaseException:
            os.close(fd)
            raise
        return fd

    try:
        rel = parent_abs.relative_to(root)
        under_root = True
    except ValueError:
        rel = Path()
        under_root = False

    if under_root:
        create_from = max(0, len(root.parts) - 3)
        walk_parts = root.parts[1:] + rel.parts
    else:
        create_from = len(parent_abs.parts)
        walk_parts = parent_abs.parts[1:]

    cur_fd = os.open("/", os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
    cur_path = Path("/")
    try:
        _check_trusted_dir_fd(cur_fd, cur_path)
        last_idx = len(walk_parts) - 1
        for idx, part in enumerate(walk_parts):
            cur_path = cur_path / part
            allow_sticky = idx < create_from and idx < last_idx
            if idx >= create_from:
                try:
                    next_fd = _open_step(part, cur_fd, cur_path, allow_root_sticky=False)
                except FileNotFoundError:
                    try:
                        os.mkdir(part, 0o755, dir_fd=cur_fd)
                    except FileExistsError:
                        pass
                    next_fd = _open_step(part, cur_fd, cur_path, allow_root_sticky=False)
            else:
                next_fd = _open_step(part, cur_fd, cur_path, allow_root_sticky=allow_sticky)
            os.close(cur_fd)
            cur_fd = next_fd
        return cur_fd
    except BaseException:
        os.close(cur_fd)
        raise


def write_lease_file(
    path: Path | str,
    payload: dict[str, Any],
    *,
    lease_root: Path | None = None,
) -> None:
    """Atomically write lease JSON (mode 0644) into a trusted directory without following symlinks."""
    target = Path(path)
    parent = target.parent
    dir_fd = _open_trusted_lease_dir(parent, lease_root=lease_root)
    tmp_name = f".{target.name}.{secrets.token_hex(12)}.tmp"
    fd: int | None = None
    try:
        fd = os.open(
            tmp_name,
            os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC,
            0o644,
            dir_fd=dir_fd,
        )
        os.fchmod(fd, 0o644)
        encoded = (json.dumps(payload, indent=2, sort_keys=True) + "\n").encode("utf-8")
        view = memoryview(encoded)
        while view:
            written = os.write(fd, view)
            view = view[written:]
        os.close(fd)
        fd = None
        os.replace(tmp_name, target.name, src_dir_fd=dir_fd, dst_dir_fd=dir_fd)
    except BaseException:
        if fd is not None:
            try:
                os.close(fd)
            except OSError:
                pass
        try:
            os.unlink(tmp_name, dir_fd=dir_fd)
        except OSError:
            pass
        raise
    finally:
        os.close(dir_fd)


def _open_raw_packet_socket(iface: str) -> socket.socket:
    sock = socket.socket(AF_PACKET, socket.SOCK_RAW, socket.htons(ETH_P_IP))
    try:
        sock.setsockopt(SOL_PACKET, PACKET_AUXDATA, 1)
    except OSError:
        pass
    sock.bind((iface, ETH_P_IP))
    sock.setblocking(False)
    return sock


def _make_lease_payload(
    *,
    status: str,
    netns: str,
    iface: str,
    client_ip: str | None = None,
    prefixlen: int | None = None,
    subnet_mask: str | None = None,
    router_ip: str | None = None,
    server_ip: str | None = None,
    target_ip: str | None = None,
    target_source: str = "none",
    lease_seconds: int | None = None,
    renew_at: float | None = None,
    rebind_at: float | None = None,
    expires_at: float | None = None,
    error: str = "",
) -> dict[str, Any]:
    return {
        "status": status,
        "netns": netns,
        "iface": iface,
        "client_ip": client_ip,
        "prefixlen": prefixlen,
        "subnet_mask": subnet_mask,
        "router_ip": router_ip,
        "server_ip": server_ip,
        "target_ip": target_ip,
        "target_source": target_source,
        "lease_seconds": lease_seconds,
        "renew_at": renew_at,
        "rebind_at": rebind_at,
        "expires_at": expires_at,
        "error": error,
    }


def _drain_socket(sock: socket.socket) -> None:
    while True:
        try:
            data = sock.recv(4096)
        except BlockingIOError:
            return
        except OSError:
            return
        if not data:
            return


def _wait_backoff_or_stop(
    *,
    sock: socket.socket,
    sel: selectors.BaseSelector,
    deadline_mono: float,
    watch_pid: int | None,
    watch_pidfd: int | None,
    watch_start: str | None,
    watch_dead: bool,
    stop_requested: Callable[[], bool],
    now_fn: Callable[[], float],
) -> bool:
    """Wait until ``deadline_mono`` or shutdown signal; return True if stopped."""
    while True:
        if stop_requested() or _watch_pid_exited(watch_pid, watch_pidfd, watch_start, watch_dead):
            return True
        remaining = deadline_mono - now_fn()
        if remaining <= 0:
            return False
        events = sel.select(timeout=min(remaining, WATCH_POLL_INTERVAL))
        if stop_requested() or _watch_pid_exited(watch_pid, watch_pidfd, watch_start, watch_dead):
            return True
        for key, _ in events:
            if key.data == "watch_pidfd":
                return True
            if key.data == "sock":
                _drain_socket(sock)

def _frame_skip_udp_checksum(ancdata: list[tuple[int, int, bytes]]) -> bool:
    for cmsg_level, cmsg_type, cmsg_data in ancdata:
        if cmsg_level == SOL_PACKET and cmsg_type == PACKET_AUXDATA and len(cmsg_data) >= 4:
            tp_status = struct.unpack_from("=I", cmsg_data, 0)[0]
            if tp_status & (TP_STATUS_CSUMNOTREADY | TP_STATUS_CSUM_VALID):
                return True
    return False


def _recv_raw_frame(sock: socket.socket) -> tuple[bytes, bool]:
    recvmsg = getattr(sock, "recvmsg", None)
    if callable(recvmsg):
        try:
            frame, ancdata, _flags, _addr = recvmsg(4096, 256)
            return frame, _frame_skip_udp_checksum(ancdata)
        except OSError as exc:
            if exc.errno in (errno.EOPNOTSUPP, errno.EINVAL):
                return sock.recv(4096), False
            raise
    return sock.recv(4096), False


def _wait_for_reply(
    *,
    sock: socket.socket,
    sel: selectors.BaseSelector,
    mac: bytes,
    xid: int,
    deadline_mono: float,
    watch_pid: int | None,
    watch_pidfd: int | None,
    watch_start: str | None,
    watch_dead: bool,
    stop_requested: Callable[[], bool],
    now_fn: Callable[[], float],
    expected_types: set[int],
) -> tuple[dict[str, Any] | None, bytes | None, str]:
    """Wait until ``deadline_mono`` for a matching DHCP reply or shutdown signal."""
    while True:
        if stop_requested() or _watch_pid_exited(watch_pid, watch_pidfd, watch_start, watch_dead):
            return None, None, "stop"
        now = now_fn()
        remaining = deadline_mono - now
        if remaining <= 0:
            return None, None, "timeout"
        timeout = min(remaining, WATCH_POLL_INTERVAL)
        events = sel.select(timeout=timeout)
        if stop_requested() or _watch_pid_exited(watch_pid, watch_pidfd, watch_start, watch_dead):
            return None, None, "stop"
        for key, _ in events:
            if key.data == "watch_pidfd":
                return None, None, "stop"
            if key.data == "sock":
                while True:
                    try:
                        frame, skip_udp_csum = _recv_raw_frame(sock)
                    except BlockingIOError:
                        break
                    except OSError:
                        break
                    if not frame:
                        break
                    parsed_frame = parse_udp_ipv4_eth_frame(frame, verify_udp_checksum=not skip_udp_csum)
                    if parsed_frame is None:
                        continue
                    src_mac, _dst_mac, _src_ip, _dst_ip, src_port, dst_port, udp_payload = parsed_frame
                    if src_port != DHCP_SERVER_PORT or dst_port != DHCP_CLIENT_PORT:
                        continue
                    dhcp = parse_dhcp_packet(udp_payload)
                    if dhcp is None:
                        continue
                    if dhcp["op"] != BOOTREPLY or dhcp["xid"] != xid:
                        continue
                    if dhcp["chaddr"][:6] != mac:
                        continue
                    if dhcp["msg_type"] in expected_types:
                        return dhcp, src_mac, "reply"
def run_dhcp_loop(
    *,
    netns: str,
    iface: str,
    lease_file: Path | str,
    watch_pid: int | None,
    dhcp_target: str = "gateway",
    mac: bytes | None = None,
    run_once: bool = False,
    sock: socket.socket | None = None,
    now_fn: Callable[[], float] = time.monotonic,
    wall_fn: Callable[[], float] = time.time,
    apply_config_fn: Callable[..., None] = apply_netns_ip_config,
    flush_config_fn: Callable[[str], None] = flush_netns_ip_config,
    stop_requested: Callable[[], bool] | None = None,
) -> int:
    """Run the DHCPv4 client state machine until ``watch_pid`` exits or ``run_once`` binds."""
    lease_path = Path(lease_file)
    hwaddr = mac if mac is not None else get_iface_mac(iface)
    owns_sock = sock is None
    active_sock = _open_raw_packet_socket(iface) if sock is None else sock
    active_sock.setblocking(False)

    watch_pidfd, watch_start, watch_dead = _open_watch_handle(watch_pid)
    sel = selectors.DefaultSelector()
    sel.register(active_sock, selectors.EVENT_READ, data="sock")
    if watch_pidfd is not None:
        sel.register(watch_pidfd, selectors.EVENT_READ, data="watch_pidfd")

    should_stop = stop_requested if stop_requested is not None else (lambda: False)

    state = "SELECTING"
    discover_attempt = 0
    request_attempt = 0
    current_cidr: str | None = None
    xid = 0
    offered_ip: str | None = None
    offer_server_id: str | None = None
    attempt_started_mono: float | None = None

    bound_client_ip: str | None = None
    bound_server_ip: str | None = None
    bound_server_mac: bytes | None = None
    renew_mono = 0.0
    rebind_mono = 0.0
    expire_mono = 0.0

    try:
        if should_stop() or _watch_pid_exited(watch_pid, watch_pidfd, watch_start, watch_dead):
            return 0

        write_lease_file(
            lease_path,
            _make_lease_payload(status="discovering", netns=netns, iface=iface),
        )

        while True:
            if should_stop() or _watch_pid_exited(watch_pid, watch_pidfd, watch_start, watch_dead):
                return 0

            if state == "SELECTING":
                now = now_fn()
                if attempt_started_mono is None:
                    attempt_started_mono = now
                secs = min(65535, max(0, int(now - attempt_started_mono)))
                xid = secrets.randbits(32) or 1
                pkt = build_dhcp_packet(
                    msg_type=DHCPDISCOVER,
                    xid=xid,
                    mac=hwaddr,
                    broadcast=True,
                    secs=secs,
                )
                frame = build_udp_ipv4_eth_frame(
                    src_mac=hwaddr,
                    dst_mac=BROADCAST_MAC,
                    src_ip=UNSPECIFIED_IP,
                    dst_ip=BROADCAST_IP,
                    src_port=DHCP_CLIENT_PORT,
                    dst_port=DHCP_SERVER_PORT,
                    payload=pkt,
                )
                backoff = DISCOVER_BACKOFF_SECONDS[
                    min(discover_attempt, len(DISCOVER_BACKOFF_SECONDS) - 1)
                ]
                discover_attempt += 1
                _drain_socket(active_sock)
                try:
                    active_sock.send(frame)
                except OSError:
                    if _wait_backoff_or_stop(
                        sock=active_sock,
                        sel=sel,
                        deadline_mono=now_fn() + backoff,
                        watch_pid=watch_pid,
                        watch_pidfd=watch_pidfd,
                        watch_start=watch_start,
                        watch_dead=watch_dead,
                        stop_requested=should_stop,
                        now_fn=now_fn,
                    ):
                        return 0
                    continue

                reply, _src_mac, status = _wait_for_reply(
                    sock=active_sock,
                    sel=sel,
                    mac=hwaddr,
                    xid=xid,
                    deadline_mono=now_fn() + backoff,
                    watch_pid=watch_pid,
                    watch_pidfd=watch_pidfd,
                    watch_start=watch_start,
                    watch_dead=watch_dead,
                    stop_requested=should_stop,
                    now_fn=now_fn,
                    expected_types={DHCPOFFER},
                )
                if status == "stop":
                    return 0
                if reply is None:
                    continue
                try:
                    prefixlen, _mask, _diag = _parse_subnet_mask(reply["subnet_mask"])
                    _validate_client_ip(reply["yiaddr"], prefixlen)
                except ValueError:
                    continue
                offered_ip = reply["yiaddr"]
                offer_server_id = reply["server_id"]
                request_attempt = 0
                state = "REQUESTING"

            elif state == "REQUESTING":
                assert offered_ip is not None
                now = now_fn()
                if attempt_started_mono is None:
                    attempt_started_mono = now
                secs = min(65535, max(0, int(now - attempt_started_mono)))
                pkt = build_dhcp_packet(
                    msg_type=DHCPREQUEST,
                    xid=xid,
                    mac=hwaddr,
                    requested_ip=offered_ip,
                    server_id=offer_server_id,
                    broadcast=True,
                    secs=secs,
                )
                frame = build_udp_ipv4_eth_frame(
                    src_mac=hwaddr,
                    dst_mac=BROADCAST_MAC,
                    src_ip=UNSPECIFIED_IP,
                    dst_ip=BROADCAST_IP,
                    src_port=DHCP_CLIENT_PORT,
                    dst_port=DHCP_SERVER_PORT,
                    payload=pkt,
                )
                backoff = REQUEST_BACKOFF_SECONDS[
                    min(request_attempt, len(REQUEST_BACKOFF_SECONDS) - 1)
                ]
                request_attempt += 1
                try:
                    active_sock.send(frame)
                except OSError:
                    if _wait_backoff_or_stop(
                        sock=active_sock,
                        sel=sel,
                        deadline_mono=now_fn() + backoff,
                        watch_pid=watch_pid,
                        watch_pidfd=watch_pidfd,
                        watch_start=watch_start,
                        watch_dead=watch_dead,
                        stop_requested=should_stop,
                        now_fn=now_fn,
                    ):
                        return 0
                    if request_attempt >= len(REQUEST_BACKOFF_SECONDS):
                        state = "SELECTING"
                        discover_attempt = 0
                    continue

                reply, src_mac, status = _wait_for_reply(
                    sock=active_sock,
                    sel=sel,
                    mac=hwaddr,
                    xid=xid,
                    deadline_mono=now_fn() + backoff,
                    watch_pid=watch_pid,
                    watch_pidfd=watch_pidfd,
                    watch_start=watch_start,
                    watch_dead=watch_dead,
                    stop_requested=should_stop,
                    now_fn=now_fn,
                    expected_types={DHCPACK, DHCPNAK},
                )
                if status == "stop":
                    return 0
                if reply is None:
                    if request_attempt >= len(REQUEST_BACKOFF_SECONDS):
                        state = "SELECTING"
                        discover_attempt = 0
                    continue
                if reply["msg_type"] == DHCPNAK:
                    if current_cidr is not None:
                        flush_config_fn(iface)
                        current_cidr = None
                    write_lease_file(
                        lease_path,
                        _make_lease_payload(
                            status="discovering",
                            netns=netns,
                            iface=iface,
                            error="received DHCPNAK",
                        ),
                    )
                    state = "SELECTING"
                    discover_attempt = 0
                    attempt_started_mono = None
                    continue

                applied = _apply_ack_and_write_lease(
                    reply=reply,
                    src_mac=src_mac,
                    netns=netns,
                    iface=iface,
                    lease_path=lease_path,
                    dhcp_target=dhcp_target,
                    previous_cidr=current_cidr,
                    now_fn=now_fn,
                    wall_fn=wall_fn,
                    apply_config_fn=apply_config_fn,
                )
                if applied is None:
                    state = "SELECTING"
                    continue

                (
                    bound_client_ip,
                    current_cidr,
                    bound_server_ip,
                    bound_server_mac,
                    renew_mono,
                    rebind_mono,
                    expire_mono,
                ) = applied
                discover_attempt = 0
                attempt_started_mono = None
                if run_once:
                    return 0
                state = "BOUND"

            elif state == "BOUND":
                while True:
                    if should_stop() or _watch_pid_exited(
                        watch_pid, watch_pidfd, watch_start, watch_dead
                    ):
                        return 0
                    remaining = renew_mono - now_fn()
                    if remaining <= 0:
                        xid = secrets.randbits(32) or 1
                        attempt_started_mono = None
                        state = "RENEWING"
                        break
                    events = sel.select(timeout=min(remaining, WATCH_POLL_INTERVAL))
                    for key, _ in events:
                        if key.data == "watch_pidfd":
                            return 0
                        if key.data == "sock":
                            _drain_socket(active_sock)

            elif state in {"RENEWING", "REBINDING"}:
                assert bound_client_ip is not None
                now = now_fn()
                if attempt_started_mono is None:
                    attempt_started_mono = now
                phase_limit = rebind_mono if state == "RENEWING" else expire_mono
                if now >= phase_limit:
                    if state == "RENEWING":
                        state = "REBINDING"
                        xid = secrets.randbits(32) or 1
                        continue
                    flush_config_fn(iface)
                    current_cidr = None
                    bound_client_ip = None
                    bound_server_ip = None
                    bound_server_mac = None
                    write_lease_file(
                        lease_path,
                        _make_lease_payload(
                            status="expired",
                            netns=netns,
                            iface=iface,
                            error="dhcp lease expired",
                        ),
                    )
                    state = "SELECTING"
                    discover_attempt = 0
                    attempt_started_mono = None
                    continue

                use_unicast = (
                    state == "RENEWING"
                    and bound_server_ip is not None
                    and bound_server_mac is not None
                )
                dst_mac = bound_server_mac if use_unicast else BROADCAST_MAC
                dst_ip = bound_server_ip if use_unicast else BROADCAST_IP
                secs = min(65535, max(0, int(now - attempt_started_mono)))
                pkt = build_dhcp_packet(
                    msg_type=DHCPREQUEST,
                    xid=xid,
                    mac=hwaddr,
                    ciaddr=bound_client_ip,
                    broadcast=not use_unicast,
                    secs=secs,
                )
                frame = build_udp_ipv4_eth_frame(
                    src_mac=hwaddr,
                    dst_mac=dst_mac,
                    src_ip=bound_client_ip,
                    dst_ip=dst_ip,
                    src_port=DHCP_CLIENT_PORT,
                    dst_port=DHCP_SERVER_PORT,
                    payload=pkt,
                )
                step_wait = min(max(1.0, (phase_limit - now) / 2.0), 10.0)
                reply_deadline = min(phase_limit, now + step_wait)
                _drain_socket(active_sock)
                try:
                    active_sock.send(frame)
                except OSError:
                    if _wait_backoff_or_stop(
                        sock=active_sock,
                        sel=sel,
                        deadline_mono=reply_deadline,
                        watch_pid=watch_pid,
                        watch_pidfd=watch_pidfd,
                        watch_start=watch_start,
                        watch_dead=watch_dead,
                        stop_requested=should_stop,
                        now_fn=now_fn,
                    ):
                        return 0
                    continue

                reply, src_mac, status = _wait_for_reply(
                    sock=active_sock,
                    sel=sel,
                    mac=hwaddr,
                    xid=xid,
                    deadline_mono=reply_deadline,
                    watch_pid=watch_pid,
                    watch_pidfd=watch_pidfd,
                    watch_start=watch_start,
                    watch_dead=watch_dead,
                    stop_requested=should_stop,
                    now_fn=now_fn,
                    expected_types={DHCPACK, DHCPNAK},
                )
                if status == "stop":
                    return 0
                if reply is None:
                    continue
                if reply["msg_type"] == DHCPNAK:
                    flush_config_fn(iface)
                    current_cidr = None
                    bound_client_ip = None
                    bound_server_ip = None
                    bound_server_mac = None
                    write_lease_file(
                        lease_path,
                        _make_lease_payload(
                            status="expired",
                            netns=netns,
                            iface=iface,
                            error="received DHCPNAK during renewal",
                        ),
                    )
                    state = "SELECTING"
                    discover_attempt = 0
                    attempt_started_mono = None
                    continue

                applied = _apply_ack_and_write_lease(
                    reply=reply,
                    src_mac=src_mac,
                    netns=netns,
                    iface=iface,
                    lease_path=lease_path,
                    dhcp_target=dhcp_target,
                    previous_cidr=current_cidr,
                    now_fn=now_fn,
                    wall_fn=wall_fn,
                    apply_config_fn=apply_config_fn,
                )
                if applied is None:
                    continue

                (
                    bound_client_ip,
                    current_cidr,
                    bound_server_ip,
                    bound_server_mac,
                    renew_mono,
                    rebind_mono,
                    expire_mono,
                ) = applied
                attempt_started_mono = None
                state = "BOUND"
    finally:
        try:
            sel.close()
        except OSError:
            pass
        if owns_sock:
            try:
                active_sock.close()
            except OSError:
                pass
        if watch_pidfd is not None:
            try:
                os.close(watch_pidfd)
            except OSError:
                pass


def _apply_ack_and_write_lease(
    *,
    reply: dict[str, Any],
    src_mac: bytes | None,
    netns: str,
    iface: str,
    lease_path: Path,
    dhcp_target: str,
    previous_cidr: str | None,
    now_fn: Callable[[], float],
    wall_fn: Callable[[], float],
    apply_config_fn: Callable[..., None],
) -> tuple[str, str, str | None, bytes | None, float, float, float] | None:
    try:
        prefixlen, subnet_mask, mask_diag = _parse_subnet_mask(reply["subnet_mask"])
        _validate_client_ip(reply["yiaddr"], prefixlen)
    except ValueError:
        return None

    client_ip = reply["yiaddr"]
    raw_lease = reply["lease_time"] if reply["lease_time"] is not None else DEFAULT_LEASE_SECONDS
    lease_seconds = max(MIN_LEASE_SECONDS, min(MAX_LEASE_SECONDS, int(raw_lease)))

    routers = reply.get("routers") or ([] if reply.get("router_ip") is None else [reply["router_ip"]])
    server_id = reply["server_id"]
    siaddr = reply["siaddr"] if reply["siaddr"] != UNSPECIFIED_IP else None
    client_addr = ipaddress.IPv4Address(client_ip)
    client_net = ipaddress.IPv4Interface(f"{client_ip}/{prefixlen}").network
    server_ip = _resolve_valid_server_ip(server_id, siaddr, client_addr, client_net)
    valid_router = _first_valid_router(routers, client_addr, client_net)

    target_ip, target_source, target_err = resolve_dhcp_target(
        client_ip=client_ip,
        prefixlen=prefixlen,
        router_ip=routers,
        server_id=server_id,
        siaddr=siaddr,
        target_override=dhcp_target,
    )
    apply_config_fn(
        iface,
        client_ip,
        prefixlen,
        valid_router,
        previous_cidr=previous_cidr,
    )

    mono_now = now_fn()
    wall_now = wall_fn()
    t1 = 0.5 * lease_seconds
    t2 = 0.875 * lease_seconds

    status = "bound" if target_ip is not None else "missing_target"
    errors = [part for part in (target_err, mask_diag) if part]
    write_lease_file(
        lease_path,
        _make_lease_payload(
            status=status,
            netns=netns,
            iface=iface,
            client_ip=client_ip,
            prefixlen=prefixlen,
            subnet_mask=subnet_mask,
            router_ip=valid_router,
            server_ip=server_ip,
            target_ip=target_ip,
            target_source=target_source,
            lease_seconds=lease_seconds,
            renew_at=wall_now + t1,
            rebind_at=wall_now + t2,
            expires_at=wall_now + lease_seconds,
            error="; ".join(errors),
        ),
    )

    return (
        client_ip,
        f"{client_ip}/{prefixlen}",
        server_ip,
        src_mac,
        mono_now + t1,
        mono_now + t2,
        mono_now + lease_seconds,
    )


def _build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="nova-ve-oob-dhcp.py")
    parser.add_argument("--netns", required=True)
    parser.add_argument("--iface", required=True)
    parser.add_argument("--lease-file", required=True)
    parser.add_argument("--watch-pid", type=int, required=True)
    parser.add_argument("--dhcp-target", default="gateway")
    parser.add_argument("--mac", default=None)
    parser.add_argument("--run-once", action="store_true")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = _build_arg_parser()
    try:
        args = parser.parse_args(argv)
    except SystemExit as exc:
        return int(exc.code) if isinstance(exc.code, int) else 2

    try:
        netns = _validate_netns_name(args.netns)
        iface = _validate_iface_name(args.iface)
    except ValueError as exc:
        print(str(exc), file=sys.stderr)
        return 2

    if args.watch_pid <= 1:
        print("watch_pid out of range", file=sys.stderr)
        return 2

    target_arg = (args.dhcp_target or "gateway").strip() or "gateway"
    if target_arg.lower() != "gateway":
        try:
            ip = ipaddress.IPv4Address(target_arg)
        except (ValueError, ipaddress.AddressValueError):
            print("invalid --dhcp-target IPv4 address", file=sys.stderr)
            return 2
        reason = _is_forbidden_unicast(ip)
        if reason is not None:
            print(f"invalid --dhcp-target IPv4 address: {reason}", file=sys.stderr)
            return 2
        target_arg = str(ip)

    mac_bytes: bytes | None = None
    if args.mac is not None:
        try:
            mac_bytes = parse_mac_address(args.mac)
        except ValueError as exc:
            print(str(exc), file=sys.stderr)
            return 2

    stopping = False

    def _handle_stop(_signum: int, _frame: Any) -> None:
        nonlocal stopping
        stopping = True

    signal.signal(signal.SIGTERM, _handle_stop)
    signal.signal(signal.SIGINT, _handle_stop)

    enter_netns(netns)
    return run_dhcp_loop(
        netns=netns,
        iface=iface,
        lease_file=args.lease_file,
        watch_pid=args.watch_pid,
        dhcp_target=target_arg,
        mac=mac_bytes,
        run_once=args.run_once,
        stop_requested=lambda: stopping,
    )


if __name__ == "__main__":
    sys.exit(main())
