#!/usr/bin/env python3
"""nova-ve privileged network helper.

Single privileged binary invoked via ``sudo`` from the un-privileged
``nova-ve`` backend.  Exposes a *fixed* set of verbs — there is no generic
``in-netns`` escape hatch.  Most verbs map to one ``ip`` (or ``nsenter ip``)
invocation; the process-signal verb is limited to registry-authorized QEMU
process groups.  All arguments are validated before any subprocess or signal is
issued.

Authoritative spec: ``.omc/plans/network-runtime-wiring.md`` § US-201.

The helper:

* uses ``subprocess.run([...], shell=False)`` exclusively — argv is never
  spliced into a shell string;
* validates every argv argument against a tight regex (kernel
  ``IFNAMSIZ=16`` → max 15 usable chars, plus argument-specific shape);
* for verbs that take a *pid*, verifies pid ownership against the
  nova-ve runtime registry at ``/var/lib/nova-ve/runtime/pids.json``;
* exits ``2`` on any validation / ownership failure with a structured
  diagnostic on stderr.

Exit codes
----------
0   success
2   argument failed validation OR pid ownership check failed
3   unknown verb (argparse rejection)
1   underlying ``ip`` / ``nsenter`` / process operation failed
"""

from __future__ import annotations

import argparse
import fcntl
import hashlib
import ipaddress
import json
import os
import pwd
import re
import secrets
import select
import shutil
import signal
import stat
import subprocess
import sys
import time
from contextlib import ExitStack, contextmanager
from pathlib import Path
from typing import Callable, Mapping, Sequence


# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------

# Path to the nova-ve runtime pid registry.  Settable via env var so tests
# can point at a tmp_path fixture.
PIDS_JSON_PATH = Path(
    os.environ.get("NOVA_VE_PIDS_JSON", "/var/lib/nova-ve/runtime/pids.json")
)

# Allow tests to override the path the helper uses to inspect /proc.
PROC_ROOT = Path(os.environ.get("NOVA_VE_PROC_ROOT", "/proc"))

# Allow tests to inject a fake ``ip`` / ``nsenter`` binary.  Production
# leaves these as None so we use $PATH.
IP_BIN = os.environ.get("NOVA_VE_IP_BIN") or "ip"
BRIDGE_BIN = os.environ.get("NOVA_VE_BRIDGE_BIN") or "bridge"
SYSFS_NET_ROOT = Path(os.environ.get("NOVA_VE_SYSFS_NET", "/sys/class/net"))
IPV6_CONF_ROOT = Path(os.environ.get("NOVA_VE_IPV6_CONF_ROOT", "/proc/sys/net/ipv6/conf"))
# #436: the durable per-bridge cross-host fence. Root-owned (the service
# account only reads it) and on disk, so it survives agent restarts and reboots.
OVERLAY_STATE_DIR = Path(
    os.environ.get("NOVA_VE_OVERLAY_STATE_DIR", "/var/lib/nova-ve-net/overlay")
)
# Optional root-written allow list of underlay interfaces and peer networks.
OVERLAY_TRUST_PATH = Path(
    os.environ.get("NOVA_VE_OVERLAY_TRUST", "/etc/nova-ve/overlay-trust.json")
)
NSENTER_BIN = os.environ.get("NOVA_VE_NSENTER_BIN") or "nsenter"
NFT_BIN = os.environ.get("NOVA_VE_NFT_BIN") or "nft"
TC_BIN = os.environ.get("NOVA_VE_TC_BIN") or "tc"
DNSMASQ_BIN = os.environ.get("NOVA_VE_DNSMASQ_BIN") or "/usr/sbin/dnsmasq"
DNSMASQ_USER = "nobody"
CAP_NET_RAW = 1 << 13
RUNTIME_ROOT = Path(os.environ.get("NOVA_VE_RUNTIME_ROOT", "/var/lib/nova-ve"))
# #334: root dnsmasq must not read its config — or write its lease file —
# from a directory the service account owns (it could swap in a
# ``dhcp-script`` or point the lease file at a root-owned target through a
# symlink). Config, pid and leases live under /run instead: tmpfs, so the
# helper recreates the tree on every start, and every ancestor is
# root-owned. Not derived from RUNTIME_ROOT, and the backend cannot move it
# through sudo (sudo resets the environment; this is root's own setting).
# ``_check_dnsmasq_root`` refuses the tree unless every directory in it is
# root's alone, whatever this is set to.
DNSMASQ_ROOT = Path(os.environ.get("NOVA_VE_DNSMASQ_ROOT", "/run/nova-ve/dnsmasq"))
IP_FORWARD_PATH = Path(os.environ.get("NOVA_VE_IP_FORWARD_PATH", "/proc/sys/net/ipv4/ip_forward"))
IPV4_CONF_ROOT = Path(os.environ.get("NOVA_VE_IPV4_CONF_ROOT", "/proc/sys/net/ipv4/conf"))
# Root-owned, unlike the service account's state directory.
GUARD_LOCK_PATH = Path(os.environ.get("NOVA_VE_GUARD_LOCK", "/run/nova-ve-bridge-guard.lock"))
OOB_DHCP_BIN = os.environ.get("NOVA_VE_OOB_DHCP_BIN", "/opt/nova-ve/bin/nova-ve-oob-dhcp.py")
OOB_LEASE_ROOT = Path(os.environ.get("NOVA_VE_OOB_LEASE_ROOT", "/run/nova-ve/oob-leases"))
INSTANCE_ID_FILE = Path(
    os.environ.get("NOVA_VE_INSTANCE_ID_FILE")
    or Path(os.environ.get("NOVA_VE_INSTANCE_DIR", "/etc/nova-ve")) / "instance_id"
)

# Lease file of a DHCP client daemon that has not learned an address yet.
_OOB_LEASE_PENDING = {
    "status": "discovering",
    "client_ip": None,
    "prefixlen": None,
    "subnet_mask": None,
    "router_ip": None,
    "server_ip": None,
    "target_ip": None,
    "target_source": "none",
    "lease_seconds": None,
    "renew_at": None,
    "rebind_at": None,
    "expires_at": None,
    "error": "",
}


# ---------------------------------------------------------------------------
# Regex catalogue (single source of truth for argv shape)
# ---------------------------------------------------------------------------

# kernel IFNAMSIZ = 16 (incl NUL) → 15 usable.  Each format below caps to the
# advertised length so overflow is impossible even if the regex is reused.

# Bridge names are capped at 14 characters (IFNAMSIZ is 15). The ``mg`` form is
# the per-lab management bridge (#287); ``m<node id>`` is the bridge of one
# node's isolated management NIC.
RE_BRIDGE_NAME = re.compile(r"^nove[a-f0-9]{4}(n[0-9]{1,5}|mg|m[1-9][0-9]{0,2})\Z")

# Only these bridges can carry a host service such as a gateway or a DHCP
# server: a per-node bridge has no host address.
RE_SERVICE_BRIDGE_NAME = re.compile(r"^nove[a-f0-9]{4}(n[0-9]{1,5}|mg)\Z")

# Lab network bridges only: the guard verbs never touch a management bridge.
RE_NETWORK_BRIDGE_NAME = re.compile(r"^nove[a-f0-9]{4}n[0-9]{1,5}\Z")

# Host-owned bridges created by the provision script for Bridge-Cloud
# networks.  Destructive and lab-side verbs MUST NOT accept these; only
# ``link-master-host`` (attach), ``reconcile-taps`` (with ``host_bridge=True``),
# and ``link-up`` (bring admin-UP) accept them.  Capped to IFNAMSIZ (15 chars).
RE_HOST_BRIDGE_NAME = re.compile(r"^br-eth[0-9]{1,9}\Z")

# #444: forward the kernel-permitted IEEE 802.1D link-local groups (LLDP,
# 802.1X EAPOL, ...) between lab devices instead of letting the bridge
# consume them. 0xfff8 is the largest mask the kernel accepts: bits 0-2
# (STP, MAC control, slow protocols) are always refused — #443 covers those.
# Applied only to lab network bridges (see _is_lab_network_bridge): never to
# the per-lab management bridge or a host-owned Bridge-Cloud bridge, whose
# traffic must not be forwarded onto, or accepted from, a physical segment.
GROUP_FWD_MASK = 0xFFF8

# TAP (QEMU): nve<lab_hash:04x>d<node 1-3>i<iface 1-2>     max 13
# The management NIC of a node uses ``mt`` in place of ``i<iface>``.
RE_TAP_NAME = re.compile(r"^nve[a-f0-9]{4}d[0-9]{1,3}(i[0-9]{1,2}|mt)$")

# Veth host/peer: same as TAP plus h/p suffix                max 14
# An isolated management NIC uses ``m`` for its pair.
RE_VETH_NAME = re.compile(r"^nve[a-f0-9]{4}d[1-9][0-9]{0,2}(i[0-9]{1,2}|mt|m)[hp]\Z")
RE_OOB_NETNS = re.compile(r"^nve-([a-f0-9]{4})-d([1-9][0-9]{0,2})-oob\Z")


# Container netns interface name: ethN where N is 0-99
# ``ethN`` slots plus the #287 management interface (``mgmt0``).
RE_NETNS_IFACE = re.compile(r"^(eth[0-9]{1,2}|mgmt0)$")

# Pid: 1-7 digits.  Additional runtime checks reject pid<10 and pid==1.
RE_PID = re.compile(r"^[0-9]{1,7}$")

# TCP port (numeric, 1-65535).
RE_PORT = re.compile(r"^[0-9]{1,5}$")
RE_MAC = re.compile(r"^[0-9a-f]{2}(:[0-9a-f]{2}){5}\Z")
RE_HOST_IFACE = re.compile(r"^[A-Za-z0-9_.:-]{1,15}$")

# Path to the bundled console TCP forwarder.  Test override via env var.
CONSOLE_PROXY_BIN = os.environ.get(
    "NOVA_VE_CONSOLE_PROXY_BIN", "/opt/nova-ve/bin/nova-ve-console-proxy.py"
)


# Sentinel returned by validate_pid for pids in the kernel/init reserved
# range or non-matching the registry.
class _ValidationError(Exception):
    """Raised by argument validators on regex / ownership failure."""


# ---------------------------------------------------------------------------
# Validators
# ---------------------------------------------------------------------------


def _check_regex(value: str, pattern: re.Pattern[str], label: str) -> str:
    if not isinstance(value, str) or not pattern.match(value):
        raise _ValidationError(label)
    return value


def validate_bridge_name(value: str) -> str:
    return _check_regex(value, RE_BRIDGE_NAME, "bridge_name")


def validate_network_bridge_name(value: str) -> str:
    return _check_regex(value, RE_NETWORK_BRIDGE_NAME, "bridge_name")


def validate_service_bridge_name(value: str) -> str:
    return _check_regex(value, RE_SERVICE_BRIDGE_NAME, "bridge_name")


def validate_host_bridge_name(value: str) -> str:
    """Validate names for host-owned ``br-eth*`` bridges.

    Accepted only by ``link-master-host``, ``reconcile-taps`` (with
    ``host_bridge=True``), and ``link-up``.  Destructive and lab-side verbs
    continue to use ``validate_bridge_name`` / ``validate_iface_name`` (with
    ``allow_host_bridge=False``) and refuse anything matching
    ``RE_HOST_BRIDGE_NAME``.
    """
    return _check_regex(value, RE_HOST_BRIDGE_NAME, "host_bridge_name")


def validate_tap_name(value: str) -> str:
    return _check_regex(value, RE_TAP_NAME, "tap_name")


def validate_veth_name(value: str, *, label: str = "veth_name") -> str:
    return _check_regex(value, RE_VETH_NAME, label)


def validate_iface_name(
    value: str,
    *,
    label: str = "iface_name",
    allow_host_bridge: bool = False,
) -> str:
    """Accept any nova-ve-owned interface name (TAP, veth, or bridge).

    Bridges are accepted so generic verbs like ``link-up`` / ``link-del``
    can target a bridge without needing a bridge-specific verb.  When
    ``allow_host_bridge=True`` (used only by ``cmd_link_up``), host-owned
    ``br-eth*`` bridges are also accepted so Bridge-Cloud paths can ensure
    the bridge is admin-UP without widening destructive or lab-only verbs.
    """
    if (
        RE_TAP_NAME.match(value)
        or RE_VETH_NAME.match(value)
        or RE_BRIDGE_NAME.match(value)
        or (allow_host_bridge and RE_HOST_BRIDGE_NAME.match(value))
    ):
        return value
    raise _ValidationError(label)


def validate_netns_iface(value: str) -> str:
    return _check_regex(value, RE_NETNS_IFACE, "netns_iface")


def validate_unicast_mac(value: str) -> str:
    _check_regex(value, RE_MAC, "mac")
    if int(value[:2], 16) & 1 or value == "00:00:00:00:00:00":
        raise _ValidationError("mac")
    return value


def validate_pid_shape(value: str) -> int:
    """Validate pid *shape* only (regex + reserved-range)."""
    if not RE_PID.match(value or ""):
        raise _ValidationError("pid")
    pid = int(value)
    # pid==1 is init/systemd, pid<10 covers kernel threads and the early
    # systemd init range.  Refuse to operate on these even before
    # consulting the registry.
    if pid < 10 or pid == 1:
        raise _ValidationError("pid")
    return pid


def validate_cidr(value: str) -> str:
    """Accept a single IPv4 CIDR (e.g. 10.99.1.42/24).  IPv6 deferred."""
    try:
        iface = ipaddress.IPv4Interface(value)
    except (ValueError, ipaddress.AddressValueError, ipaddress.NetmaskValueError):
        raise _ValidationError("cidr")
    # ipaddress accepts ``10.0.0.1`` (no /N) — require explicit prefix.
    if "/" not in value:
        raise _ValidationError("cidr")
    # Reject prefix lengths that would be useless for container IPs.
    if iface.network.prefixlen < 0 or iface.network.prefixlen > 32:
        raise _ValidationError("cidr")
    return f"{iface.ip}/{iface.network.prefixlen}"


def validate_network_cidr(value: str) -> str:
    try:
        network = ipaddress.IPv4Network(value, strict=True)
    except (ValueError, ipaddress.AddressValueError, ipaddress.NetmaskValueError):
        raise _ValidationError("network_cidr")
    return str(network)


def validate_ipv4(value: str, *, label: str = "ipv4") -> str:
    try:
        return str(ipaddress.IPv4Address(value))
    except (ValueError, ipaddress.AddressValueError):
        raise _ValidationError(label)


def validate_host_iface(value: str) -> str:
    return _check_regex(value, RE_HOST_IFACE, "host_iface")


# ---------------------------------------------------------------------------
# Pid ownership: registry + cgroup/comm defense-in-depth
# ---------------------------------------------------------------------------


def _load_pid_registry() -> list[dict]:
    """Load the runtime pid registry.

    Missing file or corrupted JSON → return ``[]`` (deny all).  A diagnostic
    is emitted to stderr in the corrupted case so operators can spot it.
    """
    try:
        raw = PIDS_JSON_PATH.read_text()
    except FileNotFoundError:
        return []
    except OSError as exc:
        print(
            f"pids.json read failed: {exc}; denying all pid-taking verbs",
            file=sys.stderr,
        )
        return []
    try:
        data = json.loads(raw)
    except json.JSONDecodeError as exc:
        print(
            f"pids.json corrupted ({exc}); denying all pid-taking verbs",
            file=sys.stderr,
        )
        return []
    if not isinstance(data, list):
        print(
            "pids.json malformed (expected list); denying all pid-taking verbs",
            file=sys.stderr,
        )
        return []
    out: list[dict] = []
    for entry in data:
        if isinstance(entry, dict) and isinstance(entry.get("pid"), int):
            out.append(entry)
    return out


def _registry_lookup(pid: int) -> dict | None:
    for entry in _load_pid_registry():
        if entry.get("pid") == pid:
            return entry
    return None


# Cgroup fingerprint patterns (defense-in-depth secondary check).
RE_CGROUP_DOCKER_V1 = re.compile(r"docker[/\-][0-9a-f]{12,}")
RE_CGROUP_CRIO_V1 = re.compile(r"crio[/\-][0-9a-f]{12,}")
RE_CGROUP_DOCKER_V2_SCOPE = re.compile(r"docker-[0-9a-f]{12,}\.scope")
RE_CGROUP_CONTAINERD_V2_SCOPE = re.compile(r"containerd-[0-9a-f]{12,}\.scope")
RE_COMM_QEMU = re.compile(r"^qemu-system-.+$")
RE_SAFE_LAB_ID = re.compile(r"^[A-Za-z0-9_.-]{1,128}$")


def _read_proc_text(pid: int, name: str) -> str:
    path = PROC_ROOT / str(pid) / name
    try:
        return path.read_text()
    except (FileNotFoundError, ProcessLookupError, PermissionError, OSError):
        return ""


def _read_proc_cmdline(pid: int) -> list[str]:
    path = PROC_ROOT / str(pid) / "cmdline"
    try:
        raw = path.read_bytes()
    except (FileNotFoundError, ProcessLookupError, PermissionError, OSError):
        return []
    return [
        piece.decode("utf-8", errors="surrogateescape")
        for piece in raw.split(b"\0")
        if piece
    ]


def _cgroup_or_comm_matches(pid: int) -> bool:
    cgroup = _read_proc_text(pid, "cgroup")
    if (
        RE_CGROUP_DOCKER_V1.search(cgroup)
        or RE_CGROUP_CRIO_V1.search(cgroup)
        or RE_CGROUP_DOCKER_V2_SCOPE.search(cgroup)
        or RE_CGROUP_CONTAINERD_V2_SCOPE.search(cgroup)
    ):
        return True
    comm = _read_proc_text(pid, "comm").strip()
    if comm and RE_COMM_QEMU.match(comm):
        return True
    return False


def _emit_ownership_diagnostic(pid: int) -> None:
    comm = _read_proc_text(pid, "comm").rstrip("\n")[:80]
    cgroup_lines = _read_proc_text(pid, "cgroup").splitlines()[:5]
    print(f"pid ownership check FAILED for pid={pid}", file=sys.stderr)
    print(f"  /proc/{pid}/comm: {comm}", file=sys.stderr)
    print(f"  /proc/{pid}/cgroup (first 5 lines):", file=sys.stderr)
    for line in cgroup_lines:
        print(f"    {line}", file=sys.stderr)
    print(
        "  expected one of: docker[/-]<hex>, docker-<hex>.scope, "
        "containerd-<hex>.scope, crio[/-]<hex>, or comm matching qemu-system-*",
        file=sys.stderr,
    )


def _qemu_qmp_path_for_entry(entry: Mapping[str, object]) -> str | None:
    lab_id = str(entry.get("lab_id") or "").strip()
    if not RE_SAFE_LAB_ID.match(lab_id):
        return None
    try:
        node_id = int(entry.get("node_id"))
    except (TypeError, ValueError):
        return None
    if node_id <= 0:
        return None
    return str(RUNTIME_ROOT / "tmp" / lab_id / str(node_id) / "qmp.sock")


def _qemu_cmdline_matches_registry_entry(pid: int, entry: Mapping[str, object]) -> bool:
    """Bind QEMU signaling to an immutable /proc cmdline fingerprint.

    ``pids.json`` is writable by the service account so it is not sufficient
    authorization for root-mediated process signals.  The QEMU process argv is
    controlled by the kernel; require the live process to carry the canonical
    nova-ve QMP socket path for the registered lab/node before signaling it.
    """
    argv = _read_proc_cmdline(pid)
    if not argv:
        return False
    if not Path(argv[0]).name.startswith("qemu-system-"):
        return False

    qmp_path = _qemu_qmp_path_for_entry(entry)
    if not qmp_path:
        return False
    qmp_paths = {qmp_path, str(Path(qmp_path).with_name("qmp-control.sock"))}
    for idx, arg in enumerate(argv[:-1]):
        if arg in ("-qmp", "--qmp") and any(
            argv[idx + 1].startswith(f"unix:{path},") for path in qmp_paths
        ):
            return True
        if arg.startswith(("-qmp=", "--qmp=")) and any(
            arg.split("=", 1)[1].startswith(f"unix:{path},") for path in qmp_paths
        ):
            return True
    return False


def _emit_qemu_signal_diagnostic(pid: int, entry: Mapping[str, object]) -> None:
    qmp_path = _qemu_qmp_path_for_entry(entry) or "<invalid registry lab/node>"
    argv = _read_proc_cmdline(pid)
    print(f"qemu process-signal check FAILED for pid={pid}", file=sys.stderr)
    print(f"  expected qmp path: {qmp_path}", file=sys.stderr)
    print(f"  /proc/{pid}/cmdline: {argv[:20]!r}", file=sys.stderr)


def authorize_pid_entry(value: str) -> tuple[int, dict]:
    """Validate pid argv shape and return the matching registry entry.

    Order: regex shape → reserved range → registry lookup → cgroup/comm
    defense-in-depth.  On any failure raises ``_ValidationError`` after
    emitting the structured diagnostic specified in US-201.
    """
    pid = validate_pid_shape(value)
    entry = _registry_lookup(pid)
    if entry is None:
        _emit_ownership_diagnostic(pid)
        raise _ValidationError("pid_not_in_registry")
    if not _cgroup_or_comm_matches(pid):
        _emit_ownership_diagnostic(pid)
        raise _ValidationError("pid_cgroup_mismatch")
    return pid, entry


def authorize_pid(value: str) -> int:
    """Validate pid argv shape AND verify ownership."""
    pid, _entry = authorize_pid_entry(value)
    return pid


# ---------------------------------------------------------------------------
# Subprocess invocation (shell=False, fixed argv)
# ---------------------------------------------------------------------------


def _run(argv: Sequence[str]) -> int:
    """Run ``argv`` with ``shell=False``; return the child exit code.

    stdout/stderr are streamed through to the caller so the wrapping
    backend service can capture diagnostics.
    """
    # Defensive: every element of argv must already be a str.  A non-str
    # element here would be a programming error in this file (not user
    # input — argv values arrived as strings via argparse).  Catch it
    # eagerly so a typo can never bypass validation.
    for piece in argv:
        if not isinstance(piece, str):
            raise TypeError(f"argv element not a str: {piece!r}")
    try:
        proc = subprocess.run(list(argv), shell=False, check=False)
    except FileNotFoundError as exc:
        print(f"required binary not found: {exc}", file=sys.stderr)
        return 1
    return proc.returncode


def _run_capture(argv: Sequence[str]) -> subprocess.CompletedProcess[str]:
    for piece in argv:
        if not isinstance(piece, str):
            raise TypeError(f"argv element not a str: {piece!r}")
    return subprocess.run(
        list(argv),
        shell=False,
        check=False,
        capture_output=True,
        text=True,
    )


def _run_input(argv: Sequence[str], text: str) -> int:
    """Run ``argv`` with ``text`` on stdin (``nft -f -``); return the exit code."""
    for piece in argv:
        if not isinstance(piece, str):
            raise TypeError(f"argv element not a str: {piece!r}")
    try:
        proc = subprocess.run(list(argv), shell=False, check=False, input=text, text=True)
    except FileNotFoundError as exc:
        print(f"required binary not found: {exc}", file=sys.stderr)
        return 1
    return proc.returncode


def _ip(*args: str) -> int:
    return _run([IP_BIN, *args])


def _nft(*args: str) -> int:
    return _run([NFT_BIN, *args])


def _nft_quiet(*args: str) -> int:
    return _run_capture([NFT_BIN, *args]).returncode


def _nsenter_ip_netns(pid: int, *args: str) -> int:
    """``nsenter -t <pid> -n ip <args>`` with shell=False."""
    return _run([NSENTER_BIN, "-t", str(pid), "-n", IP_BIN, *args])


def _nsenter_print_mac(pid: int, iface: str) -> int:
    """Print the MAC of ``iface`` inside ``pid``'s netns.

    Asks ``ip``: entering only the network namespace leaves ``/sys`` showing
    the host's interfaces, so reading sysfs would answer for the host.
    """
    try:
        proc = _run_capture(
            [NSENTER_BIN, "-t", str(pid), "-n", IP_BIN, "-j", "link", "show", "dev", iface]
        )
    except (OSError, UnicodeError) as exc:
        # ``ip`` also prints the alias, which a privileged container can set.
        print(f"could not read interface {iface}: {exc}", file=sys.stderr)
        return 1
    if proc.returncode != 0:
        sys.stderr.write(proc.stderr or f"could not read interface {iface}\n")
        return 1
    try:
        mac = json.loads(proc.stdout)[0]["address"]
    except (ValueError, LookupError, TypeError):
        print(f"no MAC address reported for {iface}", file=sys.stderr)
        return 1
    print(mac)
    return 0


# ---------------------------------------------------------------------------
# Verb implementations (validated arguments and fixed command forms)
# ---------------------------------------------------------------------------


def _is_lab_network_bridge(name: str) -> bool:
    """A lab network bridge (``nove{h}n{id}``) — never the per-lab mgmt
    bridge (``nove{h}mg``) or a host-owned ``br-eth*`` bridge.

    The helper is only ever handed a bridge name, never the backend network
    type, so this name classification is the only distinction available —
    and it is the helper's existing one. A NAT-Cloud owner's bridge shares
    the ``n...`` namespace: it is an isolated lab bridge (its NAT is routed
    L3 through the host, not bridged to a physical segment), so reserved
    groups forwarded on it stay between lab guests. The NAT verbs
    themselves never set the mask.
    """
    return RE_NETWORK_BRIDGE_NAME.match(name) is not None


def _group_fwd_mask_path(bridge: str) -> Path:
    return SYSFS_NET_ROOT / bridge / "bridge" / "group_fwd_mask"


def _group_fwd_mask(bridge: str) -> int | None:
    """The bridge's applied ``group_fwd_mask``, or None when unreadable."""
    try:
        return int(_group_fwd_mask_path(bridge).read_text().strip(), 0)
    except (OSError, ValueError):
        return None


def _set_lab_group_fwd_mask(bridge: str) -> int:
    """Forward link-local groups on a lab network bridge (#444); idempotent.

    No-op (0) for mgmt/host bridges and non-bridge names. Returns 1 with a
    diagnostic when a lab bridge's mask cannot be written.
    """
    if not _is_lab_network_bridge(bridge):
        return 0
    try:
        _group_fwd_mask_path(bridge).write_text(f"{GROUP_FWD_MASK:#x}\n")
    except OSError as exc:
        print(f"failed to set group_fwd_mask on {bridge}: {exc}", file=sys.stderr)
        return 1
    return 0


def cmd_bridge_add(args: argparse.Namespace) -> int:
    name = validate_bridge_name(args.name)
    rc = _ip("link", "add", name, "type", "bridge")
    if rc == 0:
        rc = _set_lab_group_fwd_mask(name)
    return rc


def cmd_bridge_del(args: argparse.Namespace) -> int:
    name = validate_bridge_name(args.name)
    # A cross-host bridge goes away only through ``overlay-remove``.
    return _gated(name, None, (), lambda: _ip("link", "del", name))


def _tap_owner() -> str:
    """The uid that owns the TAPs the helper creates.

    QEMU, IOL and Dynamips run as the service account and attach to their
    TAPs themselves. The kernel lets a process attach to a persistent TAP
    only as the owner of the TAP or with CAP_NET_ADMIN, so the TAP belongs
    to the account that invoked the helper through sudo.
    """
    uid = os.environ.get("SUDO_UID", "")
    if not uid.isdecimal() or int(uid) == 0:
        raise _ValidationError("tap_owner_unavailable")
    return uid


def cmd_tap_add(args: argparse.Namespace) -> int:
    name = validate_tap_name(args.name)
    return _ip("tuntap", "add", "dev", name, "mode", "tap", "user", _tap_owner())


def cmd_tap_del(args: argparse.Namespace) -> int:
    name = validate_tap_name(args.name)
    return _ip("link", "del", name)


def cmd_link_del(args: argparse.Namespace) -> int:
    name = validate_iface_name(args.name)
    return _ip("link", "del", name)


def cmd_veth_pair_add(args: argparse.Namespace) -> int:
    host = validate_veth_name(args.hostend, label="hostend")
    peer = validate_veth_name(args.peerend, label="peerend")
    if host == peer:
        raise _ValidationError("hostend==peerend")
    return _ip("link", "add", host, "type", "veth", "peer", "name", peer)


def cmd_link_master(args: argparse.Namespace) -> int:
    iface = validate_iface_name(args.iface)
    bridge = validate_bridge_name(args.bridge)
    rc = _ip("link", "set", iface, "master", bridge)
    if rc == 0:
        # Reconcile (#444): attaching to a lab bridge also adopts a bridge
        # created before the mask existed. A mgmt bridge is excluded.
        rc = _set_lab_group_fwd_mask(bridge)
    return rc


def cmd_link_master_host(args: argparse.Namespace) -> int:
    """Attach a nova-ve iface (TAP/veth/lab bridge) to a host-owned
    ``br-eth*`` bridge.

    Distinct from ``cmd_link_master`` so the lab-side ``RE_BRIDGE_NAME``
    regex stays exclusive for lab bridges.  Scope creep into the existing
    verb would let lab paths target host bridges; instead this new verb
    has its own ``RE_HOST_BRIDGE_NAME`` regex and is invoked only by
    Bridge-Cloud paths in the backend.
    """
    iface = validate_iface_name(args.iface)
    bridge = validate_host_bridge_name(args.bridge)
    return _ip("link", "set", iface, "master", bridge)


def cmd_link_set_nomaster(args: argparse.Namespace) -> int:
    iface = validate_iface_name(args.iface)
    return _ip("link", "set", iface, "nomaster")


def cmd_link_netns(args: argparse.Namespace) -> int:
    iface = validate_iface_name(args.iface)
    pid = authorize_pid(args.pid)
    return _ip("link", "set", iface, "netns", str(pid))


def cmd_link_up(args: argparse.Namespace) -> int:
    iface = validate_iface_name(args.iface, allow_host_bridge=True)
    rc = _ip("link", "set", iface, "up")
    if rc == 0:
        # Reconcile (#444) for a lab network bridge being raised; TAPs,
        # veths, the mgmt bridge and host bridges are not lab bridges.
        rc = _set_lab_group_fwd_mask(iface)
    return rc


def cmd_reconcile_taps(_args: argparse.Namespace) -> int:
    """Apply a node's TAP changes with one helper invocation."""
    max_bytes = 32768
    raw = sys.stdin.buffer.read(max_bytes + 1)
    if len(raw) > max_bytes:
        raise _ValidationError("TAP batch exceeds input limit")
    try:
        changes = json.loads(raw)
    except (ValueError, RecursionError) as exc:
        raise _ValidationError("invalid TAP batch JSON") from exc
    if not isinstance(changes, dict) or not 1 <= len(changes) <= 100:
        raise _ValidationError("TAP batch must contain 1 to 100 interfaces")

    commands: dict[str, list[list[str]]] = {}
    master_bridge: dict[str, str] = {}
    master_step: dict[str, int] = {}
    for name, change in changes.items():
        tap = validate_tap_name(name)
        flags = {"create", "up", "detach", "host_bridge"}
        if (
            not isinstance(change, dict)
            or not change
            or change.keys() - (flags | {"master"})
            or any(type(change[key]) is not bool for key in flags & change.keys())
            or ("master" in change and not isinstance(change["master"], str))
        ):
            raise _ValidationError("invalid TAP change")
        create = change.get("create", False)
        up = change.get("up", False)
        detach = change.get("detach", False)
        master = change.get("master")
        host_bridge = change.get("host_bridge", False)
        if (
            (detach and (master is not None or create or up))
            or (host_bridge and master is None)
            or not (create or master is not None or up or detach)
        ):
            raise _ValidationError("conflicting or empty TAP change")
        operations = commands[tap] = []
        if create:
            operations.append([IP_BIN, "tuntap", "add", "dev", tap, "mode", "tap", "user", _tap_owner()])
        if master is not None:
            validate = validate_host_bridge_name if host_bridge else validate_bridge_name
            operations.append([IP_BIN, "link", "set", tap, "master", validate(master)])
            master_bridge[tap] = operations[-1][-1]
            master_step[tap] = len(operations) - 1
        if up:
            operations.append([IP_BIN, "link", "set", tap, "up"])
        if detach:
            operations.append([IP_BIN, "link", "set", tap, "nomaster"])

    failures: dict[str, str] = {}
    masked: set[str] = set()
    for tap, operations in commands.items():
        for step, operation in enumerate(operations):
            try:
                result = _run_capture(operation)
            except OSError:
                failures[tap] = "Could not execute the host link command."
                break
            if result.returncode:
                failures[tap] = result.stderr.strip()[:512] or "Host link command failed."
                break
            # #444: adopting/attaching to a lab bridge reconciles its
            # group_fwd_mask once per bridge per batch. Host bridges
            # (host_bridge=True) and the mgmt bridge keep their mask.
            if step == master_step.get(tap) and master_bridge[tap] not in masked:
                bridge = master_bridge[tap]
                if _set_lab_group_fwd_mask(bridge) != 0:
                    failures[tap] = f"Could not set group_fwd_mask on {bridge}."
                    break
                masked.add(bridge)
    print(json.dumps(failures))
    return 0


def cmd_bridge_addr_add(args: argparse.Namespace) -> int:
    bridge = validate_service_bridge_name(args.bridge)
    cidr = validate_cidr(args.cidr)
    return _gated(
        bridge, args.revision, ("nat", "dhcp"),
        lambda: _ip("addr", "replace", cidr, "dev", bridge),
    )


def cmd_bridge_addr_del(args: argparse.Namespace) -> int:
    """Remove one address from a lab bridge; succeed when it is already gone."""
    bridge = validate_network_bridge_name(args.bridge)
    cidr = validate_cidr(args.cidr)
    proc = _run_capture([IP_BIN, "-o", "-4", "addr", "show", "dev", bridge])
    if proc.returncode != 0:
        if "does not exist" in (proc.stderr or ""):
            return 0  # the bridge went, and its addresses with it
        print(proc.stderr or f"ip addr show dev {bridge} failed", file=sys.stderr, end="")
        return 1
    present = any(
        len(parts) >= 4 and parts[2] == "inet" and parts[3] == cidr
        for parts in (line.split() for line in (proc.stdout or "").splitlines())
    )
    if not present:
        return 0
    return _ip("addr", "del", cidr, "dev", bridge)


def cmd_default_egress(args: argparse.Namespace) -> int:
    proc = _run_capture([IP_BIN, "route", "show", "default"])
    if proc.returncode != 0:
        if proc.stderr:
            print(proc.stderr, file=sys.stderr, end="")
        return proc.returncode
    for line in proc.stdout.splitlines():
        parts = line.split()
        if not parts or parts[0] != "default":
            continue
        if "dev" not in parts:
            continue
        iface = parts[parts.index("dev") + 1]
        validate_host_iface(iface)
        print(iface)
        return 0
    print("default route has no dev", file=sys.stderr)
    return 1


def cmd_ipv4_forward_enable(args: argparse.Namespace) -> int:
    try:
        IP_FORWARD_PATH.write_text("1\n")
    except OSError as exc:
        print(f"failed to enable IPv4 forwarding: {exc}", file=sys.stderr)
        return 1
    return 0


def _nat_chain_name(bridge: str) -> str:
    return f"nvc_{bridge}"


def _forward_chain_name(bridge: str) -> str:
    return f"nvf_{bridge}"


def _docker_user_chain_exists() -> bool:
    return _nft_quiet("list", "chain", "ip", "filter", "DOCKER-USER") == 0


def _forward_rule_specs(bridge: str, cidr: str, egress: str) -> list[list[str]]:
    return [
        [
            "iifname",
            bridge,
            "oifname",
            egress,
            "ip",
            "saddr",
            cidr,
            "accept",
            "comment",
            f'"nova-ve {bridge} forward-out"',
        ],
        [
            "iifname",
            egress,
            "oifname",
            bridge,
            "ip",
            "daddr",
            cidr,
            "ct",
            "state",
            "established,related",
            "accept",
            "comment",
            f'"nova-ve {bridge} forward-in"',
        ],
    ]


def _forward_rule_comments(bridge: str) -> list[str]:
    return [
        f"nova-ve {bridge} forward-out",
        f"nova-ve {bridge} forward-in",
    ]


def _nft_delete_rules_by_comment(
    family: str, table: str, chain: str, comments: Sequence[str]
) -> int:
    proc = _run_capture([NFT_BIN, "-a", "list", "chain", family, table, chain])
    if proc.returncode != 0:
        return proc.returncode

    handles: list[str] = []
    for line in proc.stdout.splitlines():
        if not any(f'comment "{comment}"' in line for comment in comments):
            continue
        match = re.search(r"# handle ([0-9]+)\s*$", line)
        if match:
            handles.append(match.group(1))
    for handle in handles:
        rc = _nft("delete", "rule", family, table, chain, "handle", handle)
        if rc != 0:
            return rc
    return 0


def cmd_nat_apply(args: argparse.Namespace) -> int:
    bridge = validate_service_bridge_name(args.bridge)
    cidr = validate_network_cidr(args.cidr)
    egress = validate_host_iface(args.egress_iface)
    return _gated(bridge, args.revision, ("nat",), lambda: _nat_apply(bridge, cidr, egress))


def _nat_apply(bridge: str, cidr: str, egress: str) -> int:
    chain = _nat_chain_name(bridge)
    _nft_quiet("add", "table", "ip", "nova_ve")
    _nft_quiet("flush", "chain", "ip", "nova_ve", chain)
    _nft_quiet("delete", "chain", "ip", "nova_ve", chain)
    rc = _nft(
        "add",
        "chain",
        "ip",
        "nova_ve",
        chain,
        "{ type nat hook postrouting priority srcnat; policy accept; }",
    )
    if rc != 0:
        return rc
    return _nft(
        "add",
        "rule",
        "ip",
        "nova_ve",
        chain,
        "ip",
        "saddr",
        cidr,
        "oifname",
        egress,
        "masquerade",
        "comment",
        f'"nova-ve {bridge}"',
    )


def cmd_nat_remove(args: argparse.Namespace) -> int:
    bridge = validate_bridge_name(args.bridge)
    chain = _nat_chain_name(bridge)
    _nft_quiet("flush", "chain", "ip", "nova_ve", chain)
    _nft_quiet("delete", "chain", "ip", "nova_ve", chain)
    return 0


def cmd_forward_apply(args: argparse.Namespace) -> int:
    bridge = validate_service_bridge_name(args.bridge)
    cidr = validate_network_cidr(args.cidr)
    egress = validate_host_iface(args.egress_iface)
    return _gated(
        bridge, args.revision, ("nat",), lambda: _forward_apply(bridge, cidr, egress)
    )


def _forward_apply(bridge: str, cidr: str, egress: str) -> int:
    specs = _forward_rule_specs(bridge, cidr, egress)

    if _docker_user_chain_exists():
        rc = _nft_delete_rules_by_comment(
            "ip", "filter", "DOCKER-USER", _forward_rule_comments(bridge)
        )
        if rc != 0:
            return rc
        for spec in reversed(specs):
            rc = _nft("insert", "rule", "ip", "filter", "DOCKER-USER", *spec)
            if rc != 0:
                return rc
        return 0

    chain = _forward_chain_name(bridge)
    _nft_quiet("add", "table", "ip", "nova_ve_filter")
    _nft_quiet("flush", "chain", "ip", "nova_ve_filter", chain)
    _nft_quiet("delete", "chain", "ip", "nova_ve_filter", chain)
    rc = _nft(
        "add",
        "chain",
        "ip",
        "nova_ve_filter",
        chain,
        "{ type filter hook forward priority filter; policy accept; }",
    )
    if rc != 0:
        return rc
    for spec in specs:
        rc = _nft("add", "rule", "ip", "nova_ve_filter", chain, *spec)
        if rc != 0:
            return rc
    return 0


def cmd_forward_remove(args: argparse.Namespace) -> int:
    bridge = validate_bridge_name(args.bridge)
    cidr = getattr(args, "cidr", None)
    egress = getattr(args, "egress_iface", None)
    if cidr and egress:
        cidr = validate_network_cidr(cidr)
        validate_host_iface(egress)
    if _docker_user_chain_exists():
        rc = _nft_delete_rules_by_comment(
            "ip", "filter", "DOCKER-USER", _forward_rule_comments(bridge)
        )
        if rc != 0:
            return rc

    chain = _forward_chain_name(bridge)
    _nft_quiet("flush", "chain", "ip", "nova_ve_filter", chain)
    _nft_quiet("delete", "chain", "ip", "nova_ve_filter", chain)
    return 0


# Isolated-bridge guard (#325). A bridge that runs DHCP carries a host
# address, so the host would answer anything that reaches it through the
# bridge and route between the bridge and its other interfaces. These chains
# accept only DHCP from the bridge and drop routed traffic both ways. They sit
# in their own table, one input and one forward chain per bridge, so removal
# is exact and cannot touch Docker's or NAT-Cloud's rules. A drop in any base
# chain is final, so running before Docker's chains (priority 0) keeps a
# later accept elsewhere from letting traffic through.
GUARD_TABLE = "nova_ve_bridge_guard"
GUARD_PRIORITY = "-10"


def _guard_chains(bridge: str) -> tuple[str, str]:
    return f"in_{bridge}", f"fwd_{bridge}"


def _guard_locked(fn: Callable[[str], int], bridge: str) -> int:
    """Serialize guard edits: removal deletes the table once it is empty."""
    # O_NOFOLLOW: never open (and create) a file through a planted symlink.
    try:
        fd = os.open(GUARD_LOCK_PATH, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
    except OSError as exc:
        print(f"cannot open {GUARD_LOCK_PATH}: {exc}", file=sys.stderr)
        return 1
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        return fn(bridge)
    finally:
        os.close(fd)


def _set_arp_ignore(bridge: str, value: str, *, missing_ok: bool) -> int:
    """Answer ARP on the bridge only for the bridge's own address.

    Without it the host answers ARP for every local address, telling lab
    nodes about the host's other networks.
    """
    try:
        (IPV4_CONF_ROOT / bridge / "arp_ignore").write_text(f"{value}\n")
    except FileNotFoundError:
        if missing_ok:
            return 0
        print(f"bridge {bridge} does not exist", file=sys.stderr)
        return 1
    except OSError as exc:
        print(f"failed to set arp_ignore on {bridge}: {exc}", file=sys.stderr)
        return 1
    return 0


def _guard_script(bridge: str) -> str:
    chain_in, chain_fwd = _guard_chains(bridge)
    table = f"inet {GUARD_TABLE}"
    quoted = f'"{bridge}"'
    return "\n".join(
        [
            f"add table {table}",
            f"add chain {table} {chain_in} {{ type filter hook input priority {GUARD_PRIORITY}; policy accept; }}",
            f"add chain {table} {chain_fwd} {{ type filter hook forward priority {GUARD_PRIORITY}; policy accept; }}",
            f"flush chain {table} {chain_in}",
            f"flush chain {table} {chain_fwd}",
            # DHCP from clients is the only host input the bridge may carry,
            # plus echo replies: dnsmasq pings an address before offering
            # it, and the host can check that a node is up.
            f"add rule {table} {chain_in} iifname {quoted} meta nfproto ipv4 udp sport 68 udp dport 67 accept",
            f"add rule {table} {chain_in} iifname {quoted} icmp type echo-reply accept",
            # Everything else is dropped: IPv6 (link-local included), and
            # traffic for any host address, not just the bridge's own.
            f"add rule {table} {chain_in} iifname {quoted} drop",
            # Frames bridged between lab nodes reach this hook only when
            # br_netfilter is loaded, with the bridge as both devices: let
            # them pass to the remaining chains unchanged.
            f"add rule {table} {chain_fwd} iifname {quoted} oifname {quoted} accept",
            f"add rule {table} {chain_fwd} iifname {quoted} drop",
            f"add rule {table} {chain_fwd} oifname {quoted} drop",
            "",
        ]
    )


def _guard_apply(bridge: str) -> int:
    # One transaction: the chains are never half-filled.
    rc = _run_input([NFT_BIN, "-f", "-"], _guard_script(bridge))
    return rc if rc != 0 else _set_arp_ignore(bridge, "1", missing_ok=False)


def _guard_remove(bridge: str) -> int:
    table = f"inet {GUARD_TABLE}"
    rc = _set_arp_ignore(bridge, _claimed_arp_ignore(bridge), missing_ok=True)
    if rc != 0:
        return rc
    for chain in _guard_chains(bridge):
        if _run_capture([NFT_BIN, "list", "chain", "inet", GUARD_TABLE, chain]).returncode != 0:
            continue  # absent already
        rc = _run_input(
            [NFT_BIN, "-f", "-"],
            f"flush chain {table} {chain}\ndelete chain {table} {chain}\n",
        )
        if rc != 0:
            return rc
    listing = _run_capture([NFT_BIN, "list", "table", "inet", GUARD_TABLE])
    if listing.returncode == 0 and not re.search(r"^\s*chain ", listing.stdout or "", re.M):
        return _nft("delete", "table", "inet", GUARD_TABLE)
    return 0


def cmd_bridge_guard_apply(args: argparse.Namespace) -> int:
    bridge = validate_network_bridge_name(args.bridge)
    return _guard_locked(_guard_apply, bridge)


def cmd_bridge_guard_remove(args: argparse.Namespace) -> int:
    bridge = validate_network_bridge_name(args.bridge)
    return _guard_locked(_guard_remove, bridge)


# Cross-host overlay (#436). One VXLAN device per virtual network identifier
# (VNI) is attached to the lab network bridge, with one all-zero FDB entry per
# peer (head-end replication; unicast destinations are learned). Both devices
# carry an interface alias naming the owning logical network, so a bridge-name
# or VNI collision is refused instead of joining two unrelated segments.
#
# Every bridge that was ever part of such a network also has a root-owned fence
# record on disk: owner, desired revision, state and the service this host may
# run. Older revisions are refused, a removal outlives restarts as a tombstone,
# and the service verbs refuse a fenced bridge unless the caller names the
# current revision, so standalone and delayed callers cannot start a second
# DHCP server or gateway on a shared segment.
OVERLAY_PORT = 4789
# Outer IPv4 + UDP + VXLAN + inner Ethernet, plus one guest 802.1Q tag.
OVERLAY_OVERHEAD = 54
OVERLAY_MIN_MTU = 576
OVERLAY_MAX_MTU = 9000
OVERLAY_MAX_PEERS = 64  # argv bound only; the release host limit is the controller's
OVERLAY_ALIAS_PREFIX = "nova-ve-overlay:"
OVERLAY_GUARD_TABLE = "nova_ve_overlay_guard"
# Ordered: at one revision a state may only move to the right.
OVERLAY_STATES = ("active", "left", "released")
OVERLAY_SERVICES = ("none", "nat", "dhcp")
RE_OVERLAY_OWNER = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}\Z")
RE_VNI = re.compile(r"^[1-9][0-9]{0,7}\Z")
RE_MTU = re.compile(r"^[0-9]{3,4}\Z")
RE_REVISION = re.compile(r"^[1-9][0-9]{0,18}\Z")
RE_DIGEST = re.compile(r"^[a-f0-9]{0,64}\Z")
RE_MANAGED_IFACE = re.compile(r"^(nove|nve|novx)")
ZERO_MAC = "00:00:00:00:00:00"
# Ubuntu's iproute2 (6.1, "fan map" patch) prints this bare text inside the JSON
# of every VXLAN device, right after the VNI.
RE_FAN_MAP_NOISE = re.compile(r'("id":[0-9]+)fan-map\s*(?=[,}])')


class _OverlayError(Exception):
    """A refused or failed overlay operation; ``kind`` prefixes the diagnostic."""

    def __init__(self, kind: str, message: str):
        super().__init__(message)
        self.kind = kind


def validate_vni(value: str) -> int:
    _check_regex(value, RE_VNI, "vni")
    if int(value) > 0xFFFFFF:
        raise _ValidationError("vni")
    return int(value)


def validate_overlay_mtu(value: str) -> int:
    _check_regex(value, RE_MTU, "mtu")
    if not OVERLAY_MIN_MTU <= int(value) <= OVERLAY_MAX_MTU:
        raise _ValidationError("mtu")
    return int(value)


def validate_revision(value: str) -> int:
    _check_regex(value, RE_REVISION, "revision")
    return int(value)


def validate_unicast_ipv4(value: str, *, label: str) -> str:
    address = ipaddress.IPv4Address(validate_ipv4(value, label=label))
    if address.is_multicast or address.is_unspecified or address.is_loopback or address.is_reserved:
        raise _ValidationError(label)
    return str(address)


def validate_underlay_iface(value: str) -> str:
    validate_host_iface(value)
    if value.startswith("-") or value in {".", "..", "lo"} or RE_MANAGED_IFACE.match(value):
        raise _ValidationError("underlay_iface")
    return value


def _vxlan_name(vni: int) -> str:
    return f"novx{vni}"


@contextmanager
def _root_lock(path: Path):
    """Hold an exclusive lock on a root-owned file, never following a link."""
    fd = os.open(path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        os.close(fd)


def _overlay_lock():
    return _root_lock(GUARD_LOCK_PATH.with_name("nova-ve-overlay.lock"))


# -- fence records -----------------------------------------------------------


def _record_path(bridge: str) -> Path:
    return OVERLAY_STATE_DIR / f"{bridge}.json"


def _read_record(bridge: str) -> dict | None:
    """The fence of ``bridge``; unreadable or malformed state is an error."""
    path = _record_path(bridge)
    if not os.path.lexists(path):
        return None
    _check_trusted_dir(OVERLAY_STATE_DIR)
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC)
    with os.fdopen(fd, encoding="utf-8") as handle:
        try:
            record = json.loads(handle.read(65536))
        except ValueError as exc:
            raise OSError(f"fence record {path} is malformed") from exc
    if (
        not isinstance(record, dict)
        or record.get("state") not in OVERLAY_STATES
        or record.get("service") not in OVERLAY_SERVICES
        or type(record.get("revision")) is not int
        or not isinstance(record.get("owner"), str)
    ):
        raise OSError(f"fence record {path} is malformed")
    return record


def _write_record(bridge: str, record: Mapping) -> None:
    for directory in (OVERLAY_STATE_DIR.parent, OVERLAY_STATE_DIR):
        if not os.path.lexists(directory):
            os.mkdir(directory, 0o755)
        _check_trusted_dir(directory)
    path = _record_path(bridge)
    temporary = path.with_name(f".{path.name}.tmp")
    temporary.unlink(missing_ok=True)
    fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o644)
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
        handle.write(json.dumps(record, sort_keys=True))
        handle.flush()
        os.fsync(handle.fileno())
    os.replace(temporary, path)
    directory_fd = os.open(OVERLAY_STATE_DIR, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(directory_fd)
    finally:
        os.close(directory_fd)


def _gated(bridge: str, revision: str | None, services: Sequence[str], action: Callable[[], int]) -> int:
    """Run ``action`` unless the cross-host fence of ``bridge`` forbids it.

    An unfenced (or released) bridge is standalone and takes no revision. A
    fenced one needs the current revision and a service this host owns. The
    lock is held throughout, so a newer fence cannot land mid-action.
    """
    wanted = validate_revision(revision) if revision is not None else None
    try:
        with _overlay_lock():
            record = _read_record(bridge)
            if record is None or record["state"] == "released":
                if wanted is None:
                    return action()
                reason = "is not part of a cross-host network"
            elif (
                record["state"] == "active"
                and wanted == record["revision"]
                and record["service"] in services
            ):
                return action()
            else:
                reason = (
                    f"is managed by cross-host network {record['owner']} "
                    f"(revision {record['revision']}, {record['state']}, service {record['service']})"
                )
    except OSError as exc:
        print(f"overlay failed: {exc}", file=sys.stderr)
        return 1
    print(f"overlay stale: bridge {bridge} {reason}", file=sys.stderr)
    return 1


def _claimed_arp_ignore(bridge: str) -> str:
    """The ``arp_ignore`` a bridge keeps once the standalone guard is gone."""
    try:
        record = _read_record(bridge)
    except OSError:
        return "8"
    if record is None or record["state"] == "released":
        return "0"
    return "1" if record["state"] == "active" and record["service"] != "none" else "8"


def _overlay_fence(spec: argparse.Namespace) -> dict:
    current = _read_record(spec.bridge)
    if current is not None:
        if current["owner"] != spec.owner:
            if current["state"] != "released":
                raise _OverlayError("conflict", f"bridge {spec.bridge} belongs to another network")
        else:
            if spec.revision < current["revision"]:
                raise _OverlayError(
                    "stale",
                    f"revision {spec.revision} is older than {current['revision']}",
                )
            if spec.revision == current["revision"]:
                old = OVERLAY_STATES.index(current["state"])
                new = OVERLAY_STATES.index(spec.state)
                same = (current.get("digest"), current["service"], current.get("vni")) == (
                    spec.digest, spec.service, spec.vni,
                )
                if new < old or (new == old and spec.state == "active" and not same):
                    raise _OverlayError(
                        "stale", f"revision {spec.revision} was already used for different state"
                    )
    if spec.state == "active":
        for other in sorted(OVERLAY_STATE_DIR.glob("nove*.json")) if OVERLAY_STATE_DIR.is_dir() else []:
            if other.stem == spec.bridge or not RE_NETWORK_BRIDGE_NAME.fullmatch(other.stem):
                continue
            record = _read_record(other.stem)
            if record and record["state"] == "active" and record.get("vni") == spec.vni:
                raise _OverlayError("conflict", f"VNI {spec.vni} is claimed by bridge {other.stem}")
    record = {
        "owner": spec.owner, "vni": spec.vni, "revision": spec.revision, "state": spec.state,
        "service": spec.service if spec.state == "active" else "none",
        "mtu": spec.mtu if spec.mtu is not None else (current or {}).get("mtu"),
        "digest": spec.digest,
    }
    _write_record(spec.bridge, record)
    return record


def _require_fence(spec: argparse.Namespace, states: Sequence[str]) -> dict:
    record = _read_record(spec.bridge)
    if (
        record is None
        or record["owner"] != spec.owner
        or record.get("vni") != spec.vni
        or record["revision"] != spec.revision
        or record["state"] not in states
    ):
        raise _OverlayError("stale", f"revision {spec.revision} is not the current desired state")
    return record


def _check_trust(spec: argparse.Namespace) -> None:
    """Apply the root-written underlay allow list, when the host has one."""
    if not os.path.lexists(OVERLAY_TRUST_PATH):
        return
    info = os.stat(OVERLAY_TRUST_PATH, follow_symlinks=False)
    if not stat.S_ISREG(info.st_mode) or info.st_uid != _TRUSTED_UID or info.st_mode & 0o022:
        raise _OverlayError("untrusted", f"{OVERLAY_TRUST_PATH} is not a root-owned file")
    try:
        policy = json.loads(OVERLAY_TRUST_PATH.read_text(encoding="utf-8"))
        underlays = set(policy["underlays"])
        networks = [ipaddress.IPv4Network(item) for item in policy["peers"]]
    except (ValueError, KeyError, TypeError) as exc:
        raise _OverlayError("untrusted", f"{OVERLAY_TRUST_PATH} is malformed") from exc
    if spec.underlay not in underlays:
        raise _OverlayError("untrusted", f"underlay {spec.underlay} is not allowed on this host")
    for address in sorted({spec.local, *spec.peers}):
        if not any(ipaddress.IPv4Address(address) in network for network in networks):
            raise _OverlayError("untrusted", f"address {address} is not an allowed overlay peer")


# -- kernel queries and edits ------------------------------------------------


def _query(argv: list[str], *, missing_ok: bool = False) -> list[dict]:
    """Run an iproute2 ``-j`` query; ``[]`` for an absent device when allowed."""
    proc = _run_capture(argv)
    if proc.returncode != 0:
        if missing_ok and "does not exist" in (proc.stderr or ""):
            return []
        raise _OverlayError("failed", (proc.stderr or "").strip()[:512] or "host query failed")
    try:
        data = json.loads(RE_FAN_MAP_NOISE.sub(r"\1", proc.stdout or "[]"))
    except ValueError as exc:
        raise _OverlayError("failed", "host query returned invalid JSON") from exc
    if not isinstance(data, list):
        raise _OverlayError("failed", "host query returned an unexpected shape")
    return [item for item in data if isinstance(item, dict) and item]


def _link_show(name: str) -> dict | None:
    found = _query([IP_BIN, "-j", "-d", "link", "show", "dev", name], missing_ok=True)
    return found[0] if found else None


def _bridge_addresses(name: str) -> list[str]:
    found = _query([IP_BIN, "-j", "-4", "addr", "show", "dev", name], missing_ok=True)
    return [
        f"{info['local']}/{info.get('prefixlen')}"
        for item in found
        for info in item.get("addr_info") or []
        if info.get("local")
    ]


def _mutate(*argv: str) -> None:
    proc = _run_capture(list(argv))
    if proc.returncode != 0:
        raise _OverlayError("failed", (proc.stderr or "").strip()[:512] or "host command failed")


def _link_kind(link: Mapping) -> str | None:
    return (link.get("linkinfo") or {}).get("info_kind")


def _vxlan_data(link: Mapping) -> Mapping:
    return (link.get("linkinfo") or {}).get("info_data") or {}


def _link_is_up(link: Mapping) -> bool:
    return "UP" in (link.get("flags") or [])


def _ipv6_setting(name: str) -> Path | None:
    """``disable_ipv6`` of a link, or ``None`` on a host without IPv6."""
    return IPV6_CONF_ROOT / name / "disable_ipv6" if IPV6_CONF_ROOT.is_dir() else None


def _set_ipv6_disabled(name: str, value: str) -> None:
    path = _ipv6_setting(name)
    # A link with an MTU below 1280 has no IPv6 settings, and no IPv6.
    if path is not None and path.parent.is_dir():
        path.write_text(f"{value}\n")


def _clear_alias(name: str) -> None:
    """Remove an interface alias; iproute2 cannot send the empty value."""
    (SYSFS_NET_ROOT / name / "ifalias").write_text("\n")


def _apply_lab_group_fwd_mask(bridge: str) -> None:
    """Set the lab ``group_fwd_mask`` (#444), raising _OverlayError on failure."""
    if _set_lab_group_fwd_mask(bridge) != 0:
        raise _OverlayError("failed", f"could not set group_fwd_mask on {bridge}")


def _underlay_state(underlay: str, local: str, mtu: int) -> tuple[int | None, tuple[str, str] | None]:
    """``(underlay MTU, problem)`` where a problem is ``(kind, message)``."""
    link = _link_show(underlay)
    if link is None:
        return None, ("underlay", f"underlay interface {underlay} does not exist")
    underlay_mtu = int(link.get("mtu") or 0)
    if not _link_is_up(link) or link.get("operstate") == "DOWN":
        return underlay_mtu, ("underlay", f"underlay interface {underlay} is down")
    addresses = _query([IP_BIN, "-j", "-4", "addr", "show", "dev", underlay], missing_ok=True)
    if not any(
        info.get("local") == local for item in addresses for info in item.get("addr_info") or []
    ):
        return underlay_mtu, ("underlay", f"{local} is not assigned to {underlay}")
    if underlay_mtu < mtu + OVERLAY_OVERHEAD:
        return underlay_mtu, (
            "mtu",
            f"underlay MTU {underlay_mtu} cannot carry guest MTU {mtu} "
            f"plus {OVERLAY_OVERHEAD} bytes of VXLAN and VLAN overhead",
        )
    return underlay_mtu, None


def _vxlan_matches(link: Mapping, underlay: str, local: str) -> bool:
    data = _vxlan_data(link)
    return (
        data.get("local") == local
        and data.get("link") == underlay
        and data.get("port") == OVERLAY_PORT
    )


def _fdb_entries(device: str) -> list[tuple[str, str]]:
    """``(mac, destination)`` of every remote entry on a VXLAN device."""
    return [
        (str(item.get("mac") or ""), str(item["dst"]))
        for item in _query([BRIDGE_BIN, "-j", "fdb", "show", "dev", device])
        if item.get("dst")
    ]


def _flood_peers(device: str) -> set[str]:
    return {dst for mac, dst in _fdb_entries(device) if mac == ZERO_MAC}


def _reconcile_fdb(device: str, peers: set[str]) -> None:
    present: set[str] = set()
    for mac, dst in _fdb_entries(device):
        if mac == ZERO_MAC and dst in peers:
            present.add(dst)
            continue
        if dst in peers:
            continue  # a learned address behind a current peer
        if mac != ZERO_MAC and not RE_MAC.match(mac):
            raise _OverlayError("failed", "unexpected forwarding entry")
        proc = _run_capture([BRIDGE_BIN, "fdb", "del", mac, "dev", device, "dst", dst, "self"])
        # A learned entry can age out between the listing and its removal.
        if proc.returncode != 0 and "No such file" not in (proc.stderr or ""):
            raise _OverlayError("failed", (proc.stderr or "").strip()[:512] or "FDB removal failed")
    for peer in sorted(peers - present):
        _mutate(BRIDGE_BIN, "fdb", "append", ZERO_MAC, "dev", device, "dst", peer, "self", "permanent")


# -- packet filters ----------------------------------------------------------


def _nft_apply(lines: Sequence[str]) -> None:
    if _run_input([NFT_BIN, "-f", "-"], "\n".join([*lines, ""])) != 0:
        raise _OverlayError("failed", "could not install the overlay packet filter")


def _nft_listing(family: str, table: str, chain: str) -> str | None:
    proc = _run_capture([NFT_BIN, "list", "chain", family, table, chain])
    return (proc.stdout or "") if proc.returncode == 0 else None


def _overlay_guard_apply(spec: argparse.Namespace, service: str) -> None:
    """Isolate the host from the segment, opening only what its service needs.

    Without a service nothing from the bridge reaches the host (IPv4, IPv6 and
    routed traffic alike); bridged frames between guests are never filtered.
    """
    bridge = spec.bridge
    table = f"inet {OVERLAY_GUARD_TABLE}"
    chain_in, chain_fwd = _guard_chains(bridge)
    quoted = f'"{bridge}"'
    inbound = f"add rule {table} {chain_in} iifname {quoted}"
    forward = f"add rule {table} {chain_fwd}"
    lines = [
        f"add table {table}",
        f"add chain {table} {chain_in} {{ type filter hook input priority {GUARD_PRIORITY}; policy accept; }}",
        f"add chain {table} {chain_fwd} {{ type filter hook forward priority {GUARD_PRIORITY}; policy accept; }}",
        f"flush chain {table} {chain_in}",
        f"flush chain {table} {chain_fwd}",
    ]
    if service != "none":
        lines += [
            f"{inbound} meta nfproto ipv4 udp sport 68 udp dport 67 accept",
            f"{inbound} icmp type echo-reply accept",
        ]
    if service == "nat" and spec.gateway:
        lines.append(f"{inbound} ip daddr {spec.gateway} icmp type echo-request accept")
    lines += [f"{inbound} drop", f"{forward} iifname {quoted} oifname {quoted} accept"]
    if service == "nat" and spec.egress and spec.cidr:
        lines += [
            f'{forward} iifname {quoted} oifname "{spec.egress}" ip saddr {spec.cidr} accept',
            f'{forward} iifname "{spec.egress}" oifname {quoted} ip daddr {spec.cidr} '
            "ct state established,related accept",
        ]
    lines += [f"{forward} iifname {quoted} drop", f"{forward} oifname {quoted} drop"]
    _nft_apply(lines)
    _set_ipv6_disabled(bridge, "1")
    if _set_arp_ignore(bridge, "8" if service == "none" else "1", missing_ok=False) != 0:
        raise _OverlayError("failed", f"could not restrict ARP on {bridge}")


def _filter_chain(vni: int) -> str:
    return f"vx{vni}"


def _filter_signature(spec: argparse.Namespace) -> str:
    text = " ".join([str(spec.vni), spec.underlay, spec.local, *sorted(spec.peers)])
    return hashlib.sha256(text.encode()).hexdigest()[:32]


def _overlay_filter_apply(spec: argparse.Namespace) -> None:
    """Accept this VNI only from current peers, on the underlay, to this host.

    An unchanged chain is left alone so its per-peer packet counters, which
    prove that encapsulated traffic arrives, keep counting.
    """
    chain = _filter_chain(spec.vni)
    signature = _filter_signature(spec)
    listing = _nft_listing("inet", OVERLAY_GUARD_TABLE, chain)
    if listing is not None and f'"nova-ve sig {signature}"' in listing:
        return
    table = f"inet {OVERLAY_GUARD_TABLE}"
    # VXLAN header: the VNI is the 24 bits that follow UDP (8 bytes) and flags (4).
    match = f"udp dport {OVERLAY_PORT} @th,96,24 {spec.vni}"
    lines = [
        f"add table {table}",
        f"add chain {table} {chain} {{ type filter hook input priority {GUARD_PRIORITY}; policy accept; }}",
        f"flush chain {table} {chain}",
    ]
    for peer in sorted(spec.peers):
        lines.append(
            f'add rule {table} {chain} iifname "{spec.underlay}" ip saddr {peer} '
            f'ip daddr {spec.local} {match} counter accept comment "nova-ve peer {peer}"'
        )
    lines.append(f'add rule {table} {chain} {match} drop comment "nova-ve sig {signature}"')
    _nft_apply(lines)


def _filter_counters(listing: str) -> dict[str, int]:
    counters: dict[str, int] = {}
    for line in listing.splitlines():
        found = re.search(r'counter packets ([0-9]+) .*comment "nova-ve peer ([0-9.]+)"', line)
        if found:
            counters[found.group(2)] = int(found.group(1))
    return counters


def _overlay_chains_remove(chains: Sequence[str]) -> None:
    table = f"inet {OVERLAY_GUARD_TABLE}"
    for chain in chains:
        if _nft_listing("inet", OVERLAY_GUARD_TABLE, chain) is None:
            continue
        _nft_apply([f"flush chain {table} {chain}", f"delete chain {table} {chain}"])


# -- managed service state ---------------------------------------------------


def _nat_facts(bridge: str) -> dict | None:
    listing = _nft_listing("ip", "nova_ve", _nat_chain_name(bridge))
    if listing is None:
        return None
    cidr = re.search(r"ip saddr (\S+)", listing)
    egress = re.search(r'oifname "?([^"\s]+)"?', listing)
    masquerade = "masquerade" in listing
    return {
        "cidr": cidr.group(1) if cidr and masquerade else None,
        "egress": egress.group(1) if egress and masquerade else None,
    }


def _forward_facts(bridge: str) -> list[dict]:
    listings = (
        _nft_listing("ip", "filter", "DOCKER-USER"),
        _nft_listing("ip", "nova_ve_filter", _forward_chain_name(bridge)),
    )
    rules: list[dict] = []
    for line in "\n".join(item for item in listings if item).splitlines():
        for direction, device, field in (("out", "oifname", "saddr"), ("in", "iifname", "daddr")):
            if f'comment "nova-ve {bridge} forward-{direction}"' not in line:
                continue
            egress = re.search(rf'{device} "?([^"\s]+)"?', line)
            cidr = re.search(rf"ip {field} (\S+)", line)
            rules.append({
                "direction": direction,
                "egress": egress.group(1) if egress else None,
                "cidr": cidr.group(1) if cidr else None,
            })
    return rules


def _service_facts(bridge: str) -> dict:
    """What the kernel and process table say this host serves on ``bridge``."""
    try:
        text = _dnsmasq_paths(bridge)[0].read_text(encoding="utf-8")
    except OSError:
        text = ""
    advertised = re.search(r"^dhcp-option=26,([0-9]+)$", text, re.M)
    try:
        forwarding = IP_FORWARD_PATH.read_text().strip() == "1"
    except OSError:
        forwarding = False
    return {
        "addresses": _bridge_addresses(bridge),
        "group_fwd_mask": _group_fwd_mask(bridge),
        "dhcp": bool(_dnsmasq_candidates(_dnsmasq_config_arguments(bridge))),
        "dhcp_mtu": int(advertised.group(1)) if advertised else None,
        "nat": _nat_facts(bridge),
        "forward": _forward_facts(bridge),
        "ip_forward": forwarding,
    }


def _clear_services(bridge: str, keep: str, address: str | None) -> None:
    """Remove the L3 state this host must not have, judged from the host itself.

    ``keep`` is the service this host still owns on ``bridge`` and ``address``
    its only allowed IPv4 address. Nothing is derived from saved settings, so
    state left by an older configuration is found too. The standalone guard
    comes off only after the addresses are verifiably gone.
    """
    if keep == "none":
        with _dnsmasq_turn():
            if not _dnsmasq_stop_bridge(bridge):
                raise _OverlayError("service", f"could not stop the DHCP server on {bridge}")
            _remove_pidfiles(bridge)
    if keep != "nat":
        arguments = argparse.Namespace(bridge=bridge, cidr=None, egress_iface=None)
        if cmd_nat_remove(arguments) != 0 or cmd_forward_remove(arguments) != 0:
            raise _OverlayError("service", f"could not remove NAT rules of {bridge}")
        if _nat_facts(bridge) is not None or _forward_facts(bridge):
            raise _OverlayError("service", f"NAT rules of {bridge} are still present")
    for current in _bridge_addresses(bridge):
        if current != address:
            # Removing a primary address may already have taken its secondaries.
            _run_capture([IP_BIN, "addr", "del", current, "dev", bridge])
    stale = [item for item in _bridge_addresses(bridge) if item != address]
    if stale:
        raise _OverlayError("service", f"{bridge} still carries {', '.join(stale)}")
    if keep != "dhcp" and _guard_locked(_guard_remove, bridge) != 0:
        raise _OverlayError("service", f"could not remove the DHCP guard of {bridge}")


# -- overlay verbs -----------------------------------------------------------


def _overlay_preflight(bridge: str, vni: int, tag: str, underlay: str, local: str) -> tuple[dict | None, dict | None]:
    """Refuse every collision before anything on the host changes."""
    device = _vxlan_name(vni)
    master = _link_show(bridge)
    if master is not None:
        if _link_kind(master) != "bridge":
            raise _OverlayError("conflict", f"{bridge} exists and is not a bridge")
        if master.get("ifalias") not in (None, "", tag):
            raise _OverlayError("conflict", f"bridge {bridge} belongs to another network")
    tunnel = _link_show(device)
    if tunnel is not None:
        if _link_kind(tunnel) != "vxlan" or _vxlan_data(tunnel).get("id") != vni:
            raise _OverlayError("conflict", f"{device} exists and is not the VXLAN device for VNI {vni}")
        if tunnel.get("master") not in (None, bridge):
            raise _OverlayError("conflict", f"VNI {vni} is attached to another bridge")
        alias = tunnel.get("ifalias")
        # Without an alias only an interrupted create of this very device is adopted.
        if alias not in (None, "", tag) or (not alias and not _vxlan_matches(tunnel, underlay, local)):
            raise _OverlayError("conflict", f"VNI {vni} belongs to another network")
    for other in _query([IP_BIN, "-j", "-d", "link", "show", "type", "vxlan"]):
        if other.get("ifname") != device and _vxlan_data(other).get("id") == vni:
            raise _OverlayError("conflict", f"VNI {vni} is already used by {other.get('ifname')}")
    if master is not None:
        for port in _query([IP_BIN, "-j", "-d", "link", "show", "master", bridge]):
            if port.get("ifname") != device and (
                _link_kind(port) == "vxlan" or str(port.get("ifname", "")).startswith("novx")
            ):
                raise _OverlayError("conflict", f"bridge {bridge} already carries another VXLAN device")
    return master, tunnel


def _vxlan_add(device: str, vni: int, local: str, underlay: str, port: int) -> None:
    _mutate(
        IP_BIN, "link", "add", device, "type", "vxlan", "id", str(vni),
        "local", local, "dev", underlay, "dstport", str(port),
    )


def _restore_standalone(bridge: str, mtu: int) -> None:
    """Return a converted bridge to standalone use; it carries no address."""
    _clear_alias(bridge)
    # Still a lab network bridge once released: keep #444 forwarding.
    _apply_lab_group_fwd_mask(bridge)
    _mutate(IP_BIN, "link", "set", "dev", bridge, "mtu", str(mtu))
    _set_ipv6_disabled(bridge, "0")
    _set_arp_ignore(bridge, "0", missing_ok=True)
    _overlay_chains_remove(_guard_chains(bridge))


def _overlay_ensure(spec: argparse.Namespace) -> None:
    """Converge local state first; the tunnel only runs on a sound underlay."""
    device = _vxlan_name(spec.vni)
    tag = OVERLAY_ALIAS_PREFIX + spec.owner
    record = _require_fence(spec, ("active",))
    if record["service"] != spec.service or record.get("mtu") != spec.mtu:
        raise _OverlayError("stale", "service or MTU differs from the fenced desired state")
    _check_trust(spec)
    _, problem = _underlay_state(spec.underlay, spec.local, spec.mtu)
    master, tunnel = _overlay_preflight(spec.bridge, spec.vni, tag, spec.underlay, spec.local)
    converting = master is not None and not master.get("ifalias")
    created: list[str] = []
    replaced: Mapping | None = None
    try:
        if master is None:
            _mutate(IP_BIN, "link", "add", spec.bridge, "type", "bridge")
            created.append(spec.bridge)
        _mutate(IP_BIN, "link", "set", "dev", spec.bridge, "alias", tag)
        # Forward link-local groups (LLDP, 802.1X, #444) on the lab bridge:
        # created, adopted and reconciled alike — also on the underlay-fault
        # path below, which keeps local guests working without the tunnel.
        _apply_lab_group_fwd_mask(spec.bridge)
        # Isolation and cleanup come before anything can join the segment.
        _overlay_guard_apply(spec, spec.service)
        try:
            _clear_services(spec.bridge, spec.service, spec.address)
        except _OverlayError:
            if tunnel is not None:
                _run_capture([IP_BIN, "link", "del", device])
            raise
        _overlay_filter_apply(spec)
        # An explicit bridge MTU stays put when 1500-byte guest ports join.
        if problem:
            # Local guests and services keep working; the tunnel waits.
            _mutate(IP_BIN, "link", "set", "dev", spec.bridge, "mtu", str(spec.mtu))
            _mutate(IP_BIN, "link", "set", spec.bridge, "up")
            if tunnel is not None:
                _mutate(IP_BIN, "link", "set", device, "down")
                _reconcile_fdb(device, spec.peers)
            return
        if tunnel is not None and not _vxlan_matches(tunnel, spec.underlay, spec.local):
            _mutate(IP_BIN, "link", "del", device)  # our own device, with a stale underlay
            replaced, tunnel = tunnel, None
        if tunnel is None:
            _vxlan_add(device, spec.vni, spec.local, spec.underlay, OVERLAY_PORT)
            created.append(device)
        _mutate(IP_BIN, "link", "set", "dev", device, "alias", tag)
        _set_ipv6_disabled(device, "1")
        _mutate(IP_BIN, "link", "set", "dev", device, "mtu", str(spec.mtu))
        _mutate(IP_BIN, "link", "set", device, "master", spec.bridge)
        _mutate(IP_BIN, "link", "set", "dev", spec.bridge, "mtu", str(spec.mtu))
        # Peers go in before the device comes up; stale ones never carry a frame.
        _reconcile_fdb(device, spec.peers)
        _mutate(IP_BIN, "link", "set", spec.bridge, "up")
        _mutate(IP_BIN, "link", "set", device, "up")
    except (_OverlayError, OSError) as exc:
        # Undo what this call created; existing devices keep forwarding.
        for name in reversed(created):
            _run_capture([IP_BIN, "link", "del", name])
        if replaced is not None:
            _restore_tunnel(device, spec.bridge, replaced)
        # A failed conversion leaves the standalone bridge as it was found,
        # unless old services could not be removed: then it stays isolated.
        if converting and getattr(exc, "kind", None) != "service":
            try:
                _restore_standalone(spec.bridge, int(master.get("mtu") or 1500))
            except (_OverlayError, OSError) as restore:
                print(f"could not restore {spec.bridge}: {restore}", file=sys.stderr)
        raise


def _restore_tunnel(device: str, bridge: str, old: Mapping) -> None:
    """Best effort: put a replaced VXLAN device back; its peers follow on retry."""
    data = _vxlan_data(old)
    try:
        _run_capture([IP_BIN, "link", "del", device])
        _vxlan_add(device, int(data["id"]), str(data["local"]), str(data["link"]), int(data["port"]))
        if old.get("ifalias"):
            _mutate(IP_BIN, "link", "set", "dev", device, "alias", str(old["ifalias"]))
        _mutate(IP_BIN, "link", "set", "dev", device, "mtu", str(old["mtu"]))
        _mutate(IP_BIN, "link", "set", device, "master", bridge)
        if _link_is_up(old):
            _mutate(IP_BIN, "link", "set", device, "up")
    except (_OverlayError, KeyError, ValueError, TypeError) as exc:
        print(f"could not restore {device}: {exc}", file=sys.stderr)


def _overlay_status(spec: argparse.Namespace) -> dict:
    """Compare the host with the desired overlay without changing anything."""
    device = _vxlan_name(spec.vni)
    tag = OVERLAY_ALIAS_PREFIX + spec.owner
    underlay_mtu, problem = _underlay_state(spec.underlay, spec.local, spec.mtu)
    issues = [problem[1]] if problem else []
    record = _read_record(spec.bridge)
    try:
        _require_fence(spec, ("active",))
    except _OverlayError as exc:
        issues.append(str(exc))
    master = _link_show(spec.bridge)
    tunnel = _link_show(device)
    group_fwd_mask = _group_fwd_mask(spec.bridge)
    peers: set[str] = set()
    for name, link, kind in ((spec.bridge, master, "bridge"), (device, tunnel, "vxlan")):
        if link is None:
            issues.append(f"{name} is absent")
            continue
        if _link_kind(link) != kind or link.get("ifalias") != tag:
            issues.append(f"{name} is not owned by this network")
        if not _link_is_up(link):
            issues.append(f"{name} is down")
        if link.get("mtu") != spec.mtu:
            issues.append(f"{name} MTU is {link.get('mtu')}, expected {spec.mtu}")
    if tunnel is not None and _link_kind(tunnel) == "vxlan":
        if tunnel.get("master") != spec.bridge:
            issues.append(f"{device} is not attached to {spec.bridge}")
        if _vxlan_data(tunnel).get("id") != spec.vni or not _vxlan_matches(tunnel, spec.underlay, spec.local):
            issues.append(f"{device} settings differ from the desired overlay")
        peers = _flood_peers(device)
        if peers != spec.peers:
            issues.append("peer forwarding entries differ from the desired membership")
    if master is not None:
        inbound = _nft_listing("inet", OVERLAY_GUARD_TABLE, _guard_chains(spec.bridge)[0])
        forward = _nft_listing("inet", OVERLAY_GUARD_TABLE, _guard_chains(spec.bridge)[1])
        if inbound is None or forward is None or " drop" not in inbound or " drop" not in forward:
            issues.append(f"host isolation rules of {spec.bridge} are missing")
        ipv6 = _ipv6_setting(spec.bridge)
        if ipv6 is not None and ipv6.exists() and ipv6.read_text().strip() != "1":
            issues.append(f"IPv6 is enabled on {spec.bridge}")
        try:
            arp = (IPV4_CONF_ROOT / spec.bridge / "arp_ignore").read_text().strip()
        except OSError:
            arp = ""
        if arp != ("8" if spec.service == "none" else "1"):
            issues.append(f"ARP on {spec.bridge} is not restricted")
        if group_fwd_mask != GROUP_FWD_MASK:
            issues.append(
                f"{spec.bridge} group_fwd_mask is {group_fwd_mask}, "
                f"expected {GROUP_FWD_MASK}"
            )
    listing = _nft_listing("inet", OVERLAY_GUARD_TABLE, _filter_chain(spec.vni))
    if listing is None or f'"nova-ve sig {_filter_signature(spec)}"' not in listing:
        issues.append("VXLAN source filter differs from the desired membership")
    state = "absent" if tunnel is None else "degraded" if issues else "ready"
    return {
        "state": state,
        "issues": issues,
        "fault": problem[0] if problem else None,
        "revision": record["revision"] if record else None,
        "peers": sorted(peers),
        "received": _filter_counters(listing or ""),
        "mtu": master.get("mtu") if master else None,
        "group_fwd_mask": group_fwd_mask,
        "underlay_mtu": underlay_mtu,
        "host": _service_facts(spec.bridge),
    }


def _overlay_remove(spec: argparse.Namespace) -> dict:
    """Leave the segment, then remove services; the guard goes last."""
    device = _vxlan_name(spec.vni)
    tag = OVERLAY_ALIAS_PREFIX + spec.owner
    record = _require_fence(spec, ("left", "released"))
    tunnel = _link_show(device)
    if tunnel is not None:
        alias = tunnel.get("ifalias")
        if (
            _link_kind(tunnel) != "vxlan"
            or _vxlan_data(tunnel).get("id") != spec.vni
            or alias not in (None, "", tag)
            or (not alias and tunnel.get("master") not in (None, spec.bridge))
        ):
            raise _OverlayError("conflict", f"{device} belongs to another network")
    master = _link_show(spec.bridge)
    if master is not None:
        alias = str(master.get("ifalias") or "")
        if alias.startswith(OVERLAY_ALIAS_PREFIX) and alias != tag:
            raise _OverlayError("conflict", f"bridge {spec.bridge} belongs to another network")
    owned = master is not None and master.get("ifalias") == tag
    removed = False
    if tunnel is not None:
        _mutate(IP_BIN, "link", "del", device)
        removed = True
    _overlay_chains_remove([_filter_chain(spec.vni)])
    if owned:
        spec.gateway = spec.egress = spec.cidr = None
        _overlay_guard_apply(spec, "none")
    _clear_services(spec.bridge, "none", None)
    bridge_removed = restored = False
    retained = None
    if master is None:
        _overlay_chains_remove(_guard_chains(spec.bridge))
    elif not owned:
        retained = "not_owned"
    else:
        ports = _query([IP_BIN, "-j", "link", "show", "master", spec.bridge])
        if spec.delete_bridge and not ports:
            _mutate(IP_BIN, "link", "del", spec.bridge)
            _overlay_chains_remove(_guard_chains(spec.bridge))
            bridge_removed = True
        else:
            retained = "ports_attached" if ports else "not_requested"
            if record["state"] == "released":
                _restore_standalone(spec.bridge, 1500)
                restored = True
    return {
        "vxlan_removed": removed,
        "bridge_removed": bridge_removed,
        "bridge_restored": restored,
        "bridge_retained_reason": retained,
    }


def _overlay_spec(args: argparse.Namespace) -> argparse.Namespace:
    """Validate the whole desired state before any subprocess runs."""
    local = validate_unicast_ipv4(args.local_ip, label="local_ip")
    if len(args.peer) > OVERLAY_MAX_PEERS:
        raise _ValidationError("too many peers")
    peers = {validate_unicast_ipv4(peer, label="peer") for peer in args.peer}
    if local in peers:
        raise _ValidationError("peer==local_ip")
    return argparse.Namespace(
        bridge=validate_network_bridge_name(args.bridge),
        vni=validate_vni(args.vni),
        owner=_check_regex(args.owner, RE_OVERLAY_OWNER, "owner"),
        mtu=validate_overlay_mtu(args.mtu),
        underlay=validate_underlay_iface(args.underlay_iface),
        local=local,
        peers=peers,
        revision=validate_revision(args.revision),
        service=args.service,
        address=validate_cidr(args.address) if args.address else None,
        gateway=validate_ipv4(args.gateway, label="gateway") if args.gateway else None,
        cidr=validate_network_cidr(args.cidr) if args.cidr else None,
        egress=validate_underlay_iface(args.egress) if args.egress else None,
    )


def _overlay_command(action: Callable[[], dict], *, lock: bool = True) -> int:
    try:
        if lock:
            with _overlay_lock():
                result = action()
        else:
            result = action()
    except _OverlayError as exc:
        print(f"overlay {exc.kind}: {exc}", file=sys.stderr)
        return 1
    except OSError as exc:
        print(f"overlay failed: {exc}", file=sys.stderr)
        return 1
    print(json.dumps(result, sort_keys=True))
    return 0


def cmd_overlay_fence(args: argparse.Namespace) -> int:
    spec = argparse.Namespace(
        bridge=validate_network_bridge_name(args.bridge),
        vni=validate_vni(args.vni),
        owner=_check_regex(args.owner, RE_OVERLAY_OWNER, "owner"),
        revision=validate_revision(args.revision),
        state=args.state,
        service=args.service,
        mtu=validate_overlay_mtu(args.mtu) if args.mtu is not None else None,
        digest=_check_regex(args.digest, RE_DIGEST, "digest"),
    )
    if spec.state == "active" and spec.mtu is None:
        raise _ValidationError("mtu")
    return _overlay_command(lambda: _overlay_fence(spec))


def cmd_overlay_ensure(args: argparse.Namespace) -> int:
    spec = _overlay_spec(args)

    def action() -> dict:
        _overlay_ensure(spec)
        return _overlay_status(spec)

    return _overlay_command(action)


def cmd_overlay_status(args: argparse.Namespace) -> int:
    spec = _overlay_spec(args)
    return _overlay_command(lambda: _overlay_status(spec), lock=False)


def cmd_overlay_remove(args: argparse.Namespace) -> int:
    spec = argparse.Namespace(
        bridge=validate_network_bridge_name(args.bridge),
        vni=validate_vni(args.vni),
        owner=_check_regex(args.owner, RE_OVERLAY_OWNER, "owner"),
        revision=validate_revision(args.revision),
        delete_bridge=args.delete_bridge,
    )
    return _overlay_command(lambda: _overlay_remove(spec))


def cmd_overlay_version(args: argparse.Namespace) -> int:
    """Report overlay support without touching host state."""
    print("vxlan-v2")
    return 0


def _write_private_file(
    path: Path,
    text: str,
    root: Path | None = None,
    *,
    check_dir: Callable[[Path], None] | None = None,
) -> None:
    """Write ``path`` as root without following links the service account made.

    The state directory belongs to the unprivileged service account, so a
    symlink planted there must never redirect a root write. Directories are
    created and checked one by one below ``root``; the file is
    written to a fresh temporary name and renamed into place. ``check_dir``
    sees every one of those directories once it exists, for a tree whose
    trust rules are stricter than "not a link".
    """
    if root is None:
        root = RUNTIME_ROOT
    # The root itself is the operator's choice and may be a link.
    root.mkdir(parents=True, exist_ok=True)
    current = root
    for part in path.parent.relative_to(root).parts:
        current = current / part
        try:
            os.mkdir(current, 0o755)
        except FileExistsError:
            pass
        if current.is_symlink() or not current.is_dir():
            raise OSError(f"refusing to write through {current}: not a plain directory")
        if check_dir is not None:
            check_dir(current)
    tmp = path.with_name(f".{path.name}.{secrets.token_hex(16)}.tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC, 0o644)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(text)
        os.replace(tmp, path)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise


# Owner every directory of the dnsmasq tree must have. Root in production;
# the tests run unprivileged and point this at their own uid, so the
# ownership refusal is exercised without weakening the default.
_TRUSTED_UID = 0


def _check_trusted_dir(path: Path) -> None:
    """Refuse ``path`` unless it is a directory that only root may change.

    Only then can nobody replace what the helper writes below it. The stat
    does not follow links: a link or a plain file where a directory belongs
    is refused rather than used.
    """
    try:
        info = os.stat(path, follow_symlinks=False)
    except OSError as exc:
        raise OSError(f"refusing to use {path}: {exc.strerror}") from exc
    if not stat.S_ISDIR(info.st_mode):
        raise OSError(f"refusing to use {path}: not a plain directory")
    if info.st_uid != _TRUSTED_UID:
        raise OSError(
            f"refusing to use {path}: owned by uid {info.st_uid}, expected {_TRUSTED_UID}"
        )
    if info.st_mode & 0o022:
        raise OSError(f"refusing to use {path}: writable by group or others")


def _ensure_dnsmasq_root() -> None:
    """Create the tree's fixed ancestors when a reboot emptied ``/run``.

    Each level is made only once the level above it passed the trust check,
    so nothing is ever created below a planted link.
    """
    for candidate in (DNSMASQ_ROOT.parent, DNSMASQ_ROOT):
        if not os.path.lexists(candidate):
            try:
                os.mkdir(candidate, 0o755)
            except OSError as exc:
                raise OSError(
                    f"refusing to use {candidate}: cannot create it ({exc.strerror})"
                ) from exc
        _check_trusted_dir(candidate)


def _check_dnsmasq_root(bridge: str | None = None) -> None:
    """Refuse a dnsmasq tree that is not root's alone (#334).

    Covers both fixed ancestors and, when it already exists, the bridge's
    own directory. A missing directory is fine here: ``_ensure_dnsmasq_root``
    creates and checks the ancestors before anything is written, and
    ``_write_private_file`` checks the bridge's directory as it makes it.
    """
    for candidate in (DNSMASQ_ROOT.parent, DNSMASQ_ROOT):
        if os.path.lexists(candidate):
            _check_trusted_dir(candidate)
    if bridge is not None and os.path.lexists(DNSMASQ_ROOT / bridge):
        _check_trusted_dir(DNSMASQ_ROOT / bridge)


def _dnsmasq_paths(bridge: str) -> tuple[Path, Path, Path]:
    root = DNSMASQ_ROOT / bridge
    return root / "dnsmasq.conf", root / "dnsmasq.pid", root / "leases"


def _legacy_dnsmasq_paths(bridge: str) -> tuple[Path, Path, Path]:
    """Pre-#334 locations under the service-owned data directory.

    Only used to find servers started before the upgrade and to carry their
    leases over; nothing new is written there.
    """
    root = RUNTIME_ROOT / "nat-cloud" / bridge
    return root / "dnsmasq.conf", root / "dnsmasq.pid", root / "leases"


def _dnsmasq_identity_matches(entry: Path, executable: Path, allowed_uids: set[int]) -> bool:
    """Verify the executable and kernel credentials of a discovered candidate."""
    proc_exe = entry / "exe"
    target = os.readlink(proc_exe)
    installed = os.fspath(executable)
    if target not in (installed, f"{installed} (deleted)"):
        return False

    # A daemon can keep running a trusted executable inode after the package
    # replaces that file. Check the kernel's target, even in that case.
    info = proc_exe.stat()
    if (
        not stat.S_ISREG(info.st_mode)
        or info.st_uid != _TRUSTED_UID
        or not info.st_mode & 0o111
        or info.st_mode & 0o022
    ):
        raise OSError("dnsmasq process executable ownership or mode could not be verified")

    limit = 16 * 1024
    with (entry / "status").open("rb") as status:
        data = status.read(limit + 1)
    uid_lines = [line for line in data.splitlines() if line.startswith(b"Uid:")]
    if len(data) > limit or len(uid_lines) != 1:
        raise OSError("dnsmasq process credentials could not be verified")
    values = uid_lines[0][4:].split()
    if len(values) != 4 or any(len(value) > 10 or not value.isdigit() for value in values):
        raise OSError("dnsmasq process credentials could not be verified")
    uids = [int(value) for value in values]
    if any(value not in allowed_uids for value in uids):
        return False
    for namespace in ("user", "net", "mnt"):
        expected_ns = (PROC_ROOT / "self" / "ns" / namespace).stat()
        actual_ns = (entry / "ns" / namespace).stat()
        if not os.path.samestat(expected_ns, actual_ns):
            return False

    if uids[1] != _TRUSTED_UID:
        # The Ubuntu DHCP daemon retains NET_RAW after dropping root for
        # address conflict checks. A matching unprivileged account alone
        # is insufficient evidence of a configured host DHCP process.
        caps = [line.split()[1:] for line in data.splitlines() if line.startswith(b"CapEff:")]
        if len(caps) != 1 or len(caps[0]) != 1 or not re.fullmatch(rb"[0-9a-fA-F]{1,16}", caps[0][0]):
            raise OSError("dnsmasq process capabilities could not be verified")
        if not int(caps[0][0], 16) & CAP_NET_RAW:
            raise OSError("dnsmasq process does not have its expected DHCP capability")
    return True


def _dnsmasq_config_arguments(bridge: str, *, include_legacy: bool = True) -> set[bytes]:
    paths = [_dnsmasq_paths(bridge)[0]]
    if include_legacy:
        paths.append(_legacy_dnsmasq_paths(bridge)[0])
    return {f"--conf-file={path}".encode() for path in paths}


def _dnsmasq_cmdline_matches(entry: Path, wanted: set[bytes], *, verify: bool = False) -> bool:
    limit = 16 * 1024
    with (entry / "cmdline").open("rb") as cmdline:
        data = cmdline.read(limit + 1)
    argv = data.split(b"\x00")
    if not wanted.intersection(argv[1:]):
        return False
    if verify and (len(data) > limit or len(argv) != 3 or not argv[0] or argv[2] or argv[1] not in wanted):
        raise OSError("dnsmasq process has an ambiguous configuration invocation")
    return True


def _dnsmasq_candidates(wanted: set[bytes]) -> list[int]:
    """Find config matches for inspection. Command arguments alone confer no authority."""
    pids: list[int] = []
    for entry in PROC_ROOT.iterdir():
        if not entry.name.isascii() or not entry.name.isdigit():
            continue
        try:
            if _dnsmasq_cmdline_matches(entry, wanted):
                pids.append(int(entry.name))
        except (FileNotFoundError, ProcessLookupError):
            continue
    return sorted(pids)


def _dnsmasq_executable() -> Path:
    found = shutil.which(DNSMASQ_BIN)
    if found is None:
        raise OSError("dnsmasq executable could not be found")
    executable = Path(found).resolve(strict=True)
    info = executable.stat()
    if (
        not stat.S_ISREG(info.st_mode)
        or info.st_uid != _TRUSTED_UID
        or not info.st_mode & 0o111
        or info.st_mode & 0o022
    ):
        raise OSError("dnsmasq executable is not trusted")
    return executable


def _dnsmasq_uids() -> set[int]:
    try:
        daemon_uid = pwd.getpwnam(DNSMASQ_USER).pw_uid
    except KeyError as exc:
        raise OSError("dnsmasq runtime account is unavailable") from exc
    if os.environ.get("SUDO_UID") == str(daemon_uid):
        raise OSError("dnsmasq and the invoking service must use different accounts")
    service_user = os.environ.get("NOVA_VE_SERVICE_USER") or os.environ.get("NOVA_VE_OWNER")
    if service_user:
        try:
            if pwd.getpwnam(service_user).pw_uid == daemon_uid:
                raise OSError("dnsmasq and the configured service must use different accounts")
        except KeyError as exc:
            raise OSError("configured Nova VE service account is unavailable") from exc
    return {_TRUSTED_UID, daemon_uid}


def _dnsmasq_pidfd_exited(pidfd: int) -> bool:
    poller = select.poll()
    poller.register(pidfd, select.POLLIN)
    events = poller.poll(0)
    if any(mask & (select.POLLERR | select.POLLNVAL) for _, mask in events):
        raise OSError("dnsmasq process descriptor could not be checked")
    return any(mask & (select.POLLIN | select.POLLHUP) for _, mask in events)


def _require_dnsmasq_pidfds() -> None:
    if not hasattr(os, "pidfd_open") or not hasattr(signal, "pidfd_send_signal"):
        raise OSError("dnsmasq process verification requires Linux PID descriptors")


def _pin_dnsmasq_processes(
    candidates: list[int],
    wanted: set[bytes],
    executable: Path,
    allowed_uids: set[int],
    handles: ExitStack,
) -> list[tuple[int, int]]:
    _require_dnsmasq_pidfds()
    result = []
    for pid in candidates:
        try:
            pidfd = os.pidfd_open(pid)
        except ProcessLookupError:
            continue
        keep_handle = False
        try:
            entry = PROC_ROOT / str(pid)
            try:
                keep_handle = (
                    not _dnsmasq_pidfd_exited(pidfd)
                    and _dnsmasq_cmdline_matches(entry, wanted)
                    and _dnsmasq_identity_matches(entry, executable, allowed_uids)
                    and _dnsmasq_cmdline_matches(entry, wanted, verify=True)
                    and not _dnsmasq_pidfd_exited(pidfd)
                )
            except (FileNotFoundError, ProcessLookupError):
                if not _dnsmasq_pidfd_exited(pidfd):
                    raise
        finally:
            if not keep_handle:
                os.close(pidfd)
        if keep_handle:
            handles.callback(os.close, pidfd)
            result.append((pid, pidfd))
    return result


def _dnsmasq_stop_bridge(bridge: str) -> bool:
    """Signal only verified processes and keep the same handles through escalation."""
    wanted = _dnsmasq_config_arguments(bridge)
    try:
        candidates = _dnsmasq_candidates(wanted)
        if not candidates:
            return True
        executable = _dnsmasq_executable()
        allowed_uids = _dnsmasq_uids()
        with ExitStack() as handles:
            processes = _pin_dnsmasq_processes(candidates, wanted, executable, allowed_uids, handles)
            for sig, attempts in ((signal.SIGTERM, 40), (signal.SIGKILL, 20)):
                for pid, pidfd in processes:
                    if _dnsmasq_pidfd_exited(pidfd):
                        continue
                    entry = PROC_ROOT / str(pid)
                    try:
                        if not (
                            _dnsmasq_identity_matches(entry, executable, allowed_uids)
                            and _dnsmasq_cmdline_matches(entry, wanted, verify=True)
                        ):
                            raise OSError("dnsmasq process identity changed before shutdown")
                    except (FileNotFoundError, ProcessLookupError):
                        if not _dnsmasq_pidfd_exited(pidfd):
                            raise
                        continue
                    try:
                        signal.pidfd_send_signal(pidfd, sig)
                    except ProcessLookupError:
                        pass
                for _attempt in range(attempts):
                    if all(_dnsmasq_pidfd_exited(pidfd) for _, pidfd in processes):
                        # Do not signal a replacement that appeared after pinning.
                        with ExitStack() as verification:
                            remaining = _pin_dnsmasq_processes(
                                _dnsmasq_candidates(wanted), wanted, executable, allowed_uids, verification
                            )
                        if not remaining:
                            return True
                        raise OSError("another managed dnsmasq process is still present")
                    time.sleep(0.05)
    except OSError as exc:
        print(f"Could not stop dnsmasq for {bridge}: {exc}", file=sys.stderr)
        return False
    print(f"dnsmasq for {bridge} did not stop", file=sys.stderr)
    return False


def _remove_pidfiles(bridge: str) -> bool:
    """Unlink both pid files once the server is gone; False when the tree is not trusted.

    Stopping a server only reads ``/proc``, so a tree the helper refuses to
    write must not keep one alive: only the unlink below it is skipped.
    """
    _unlink_legacy_pidfile(bridge)
    try:
        _check_dnsmasq_root(bridge)
    except OSError as exc:
        print(f"{exc}; leaving the pid file of {bridge} in place", file=sys.stderr)
        return False
    _dnsmasq_paths(bridge)[1].unlink(missing_ok=True)
    return True


def _dnsmasq_options(gateway: str, dhcp_start: str, dhcp_end: str, *, no_router: bool) -> list[str]:
    if no_router:
        # Isolated bridge (#325): the host is no gateway and serves no DNS.
        # An option with no value tells dnsmasq not to send it at all. Not
        # authoritative: a lab router may legitimately serve this segment too.
        return [
            f"dhcp-range={dhcp_start},{dhcp_end},12h",
            "dhcp-option=3",
            "dhcp-option=6",
        ]
    return [
        "dhcp-authoritative",
        f"dhcp-range={dhcp_start},{dhcp_end},12h",
        f"dhcp-option=option:router,{gateway}",
    ]


def _overlay_mtu_option(bridge: str) -> list[str]:
    """DHCP option 26 for an overlay bridge below 1500; nothing for other bridges."""
    try:
        alias = (SYSFS_NET_ROOT / bridge / "ifalias").read_text().strip()
        mtu = int((SYSFS_NET_ROOT / bridge / "mtu").read_text().strip())
    except (OSError, ValueError):
        return []
    if alias.startswith(OVERLAY_ALIAS_PREFIX) and OVERLAY_MIN_MTU <= mtu < 1500:
        return [f"dhcp-option=26,{mtu}"]
    return []


def _write_dnsmasq_conf(
    conf: Path,
    pidfile: Path,
    leases: Path,
    bridge: str,
    gateway: str,
    dhcp_start: str,
    dhcp_end: str,
    no_router: bool,
    dhcp_hosts: Sequence[tuple[str, str]] = (),
) -> None:
    host_lines = [f"dhcp-host={mac},{ip}" for mac, ip in dhcp_hosts]
    # The tree itself was checked before anything was stopped or read; this
    # re-checks the bridge's directory at the moment it is made or found.
    _write_private_file(
        conf,
        "\n".join(
            [
                "bind-interfaces",
                f"interface={bridge}",
                f"listen-address={gateway}",
                "port=0",
                f"user={DNSMASQ_USER}",
                *_dnsmasq_options(gateway, dhcp_start, dhcp_end, no_router=no_router),
                *host_lines,
                *_overlay_mtu_option(bridge),
                f"dhcp-leasefile={leases}",
                f"pid-file={pidfile}",
                "",
            ]
        ),
        root=DNSMASQ_ROOT,
        check_dir=_check_trusted_dir,
    )


def _open_legacy_dir(bridge: str) -> int | None:
    """fd for the legacy per-bridge dir, refusing every planted link.

    Each component below ``RUNTIME_ROOT`` is opened relative to the previous
    fd with ``O_NOFOLLOW``, so the service account cannot swap a component
    for a symlink between a check and the use that follows it.
    """
    try:
        fd = os.open(RUNTIME_ROOT, os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
    except OSError:
        return None
    try:
        for part in ("nat-cloud", bridge):
            next_fd = os.open(
                part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=fd
            )
            os.close(fd)
            fd = next_fd
    except OSError:
        os.close(fd)
        return None
    return fd


def _unlink_legacy_pidfile(bridge: str) -> None:
    """Remove the pre-#334 pid file without resolving planted links."""
    fd = _open_legacy_dir(bridge)
    if fd is None:
        return
    try:
        os.unlink("dnsmasq.pid", dir_fd=fd)
    except OSError:
        pass
    finally:
        os.close(fd)


def _migrate_legacy_leases(bridge: str, leases: Path) -> None:
    """Carry pre-#334 leases into the new root-owned location.

    The legacy file lives in a service-owned directory: read it through the
    ``O_NOFOLLOW`` dir-fd chain (never a checked-then-opened path), confirm
    it is a regular file, and cap its size before copying the content
    through the checked writer.
    """
    if leases.exists():
        return
    dir_fd = _open_legacy_dir(bridge)
    if dir_fd is None:
        return
    try:
        fd = os.open(
            "leases",
            os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC,
            dir_fd=dir_fd,
        )
    except OSError:
        os.close(dir_fd)
        return
    os.close(dir_fd)
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_size > 1_048_576:
            return
        with os.fdopen(fd, encoding="utf-8", errors="replace") as fh:
            fd = -1
            text = fh.read(1_048_577)
            if len(text) > 1_048_576:
                return
    except OSError:
        return
    finally:
        if fd >= 0:
            os.close(fd)
    # The legacy file is consumed only once a server runs on this copy, which
    # may be a later attempt: the note says which starts still owe that.
    _write_private_file(_legacy_lease_note(bridge), "", root=DNSMASQ_ROOT, check_dir=_check_trusted_dir)
    _write_private_file(leases, text, root=DNSMASQ_ROOT, check_dir=_check_trusted_dir)
    try:
        os.chmod(leases, 0o644)
    except OSError:
        pass


def _legacy_lease_note(bridge: str) -> Path:
    """Marks leases that were copied from the legacy file, which is still to be consumed."""
    return DNSMASQ_ROOT / bridge / "leases.imported"


def _finish_legacy_leases(bridge: str) -> None:
    """Consume the legacy lease file now that a server runs on its copy.

    /run is tmpfs, so a legacy file that stayed would be imported again on
    every boot. Only a running server makes the move final: a start that
    failed must leave the file, because the copy may be gone with the next
    boot. Only a file the helper copied is ever consumed, so one it refused
    (too large, or not a regular file) is left as it is.
    """
    note = _legacy_lease_note(bridge)
    if not os.path.lexists(note):
        return
    dir_fd = _open_legacy_dir(bridge)
    if dir_fd is None:
        return
    try:
        os.rename("leases", "leases.pre-334", src_dir_fd=dir_fd, dst_dir_fd=dir_fd)
    except FileNotFoundError:
        pass  # consumed already
    except OSError:
        return  # left for the next start
    finally:
        os.close(dir_fd)
    note.unlink(missing_ok=True)


def _validate_dhcp_host(entry: str, gateway: str) -> tuple[str, str]:
    """``(mac, ip)`` of a static reservation inside the ``/24`` around ``gateway``."""
    mac, _, raw_ip = entry.lower().partition(",")
    if RE_MAC.fullmatch(mac) is None:
        raise _ValidationError("dhcp_host")
    try:
        ip_addr = ipaddress.IPv4Address(raw_ip)
    except ipaddress.AddressValueError as exc:
        raise _ValidationError("dhcp_host") from exc
    gw_addr = ipaddress.IPv4Address(gateway)
    subnet = ipaddress.IPv4Network(f"{gw_addr}/24", strict=False)
    if (
        ip_addr not in subnet
        or ip_addr == subnet.network_address
        or ip_addr == subnet.broadcast_address
        or ip_addr == gw_addr
    ):
        raise _ValidationError("dhcp_host")
    return mac, str(ip_addr)


@contextmanager
def _dnsmasq_turn():
    """Concurrent starts and stops take turns, so a bridge ends with one server.

    The lock file lives in the dnsmasq tree and is only made once that tree
    passed the trust check; a refused tree is left untouched, and stopping a
    server there still works.
    """
    try:
        _check_dnsmasq_root()
        trusted = DNSMASQ_ROOT.is_dir()
    except OSError:
        trusted = False
    if not trusted:
        yield
        return
    with _root_lock(DNSMASQ_ROOT / ".lock"):
        yield


def cmd_dnsmasq_start(args: argparse.Namespace) -> int:
    no_router = bool(getattr(args, "no_router", False))
    bridge = validate_service_bridge_name(args.bridge)
    gateway = validate_ipv4(args.gateway, label="gateway")
    dhcp_start = validate_ipv4(args.dhcp_start, label="dhcp_start")
    dhcp_end = validate_ipv4(args.dhcp_end, label="dhcp_end")
    if int(ipaddress.IPv4Address(dhcp_start)) > int(ipaddress.IPv4Address(dhcp_end)):
        raise _ValidationError("dhcp_start>dhcp_end")
    if no_router and (
        int(ipaddress.IPv4Address(dhcp_start))
        <= int(ipaddress.IPv4Address(gateway))
        <= int(ipaddress.IPv4Address(dhcp_end))
    ):
        raise _ValidationError("server inside dhcp range")
    dhcp_hosts: list[tuple[str, str]] = []
    seen_macs: set[str] = set()
    seen_ips: set[str] = set()
    for raw_host in args.dhcp_host:
        mac, ip_str = _validate_dhcp_host(raw_host, gateway)
        if mac in seen_macs or ip_str in seen_ips:
            raise _ValidationError("duplicate_dhcp_host")
        seen_macs.add(mac)
        seen_ips.add(ip_str)
        dhcp_hosts.append((mac, ip_str))

    # #334: fail closed on a tree that is not root's alone, before anything
    # below it is read, written, unlinked or any server is stopped.
    try:
        _ensure_dnsmasq_root()
        _check_dnsmasq_root(bridge)
        _require_dnsmasq_pidfds()
        executable = _dnsmasq_executable()
        allowed_uids = _dnsmasq_uids()
    except OSError as exc:
        print(exc, file=sys.stderr)
        return 1

    def replace() -> int:
        with _dnsmasq_turn():
            return _dnsmasq_replace(
                bridge,
                gateway,
                dhcp_start,
                dhcp_end,
                no_router,
                executable,
                allowed_uids,
                dhcp_hosts=dhcp_hosts,
            )

    try:
        return _gated(bridge, args.revision, ("dhcp",) if no_router else ("nat",), replace)
    except OSError as exc:
        print(f"dnsmasq operation failed for {bridge}: {exc}", file=sys.stderr)
        return 1


def _dnsmasq_replace(
    bridge: str,
    gateway: str,
    dhcp_start: str,
    dhcp_end: str,
    no_router: bool,
    executable: Path,
    allowed_uids: set[int],
    *,
    dhcp_hosts: Sequence[tuple[str, str]] = (),
) -> int:
    if not _dnsmasq_stop_bridge(bridge):
        return 1
    _remove_pidfiles(bridge)
    conf, pidfile, leases = _dnsmasq_paths(bridge)
    try:
        _migrate_legacy_leases(bridge, leases)
        _write_dnsmasq_conf(
            conf, pidfile, leases, bridge, gateway, dhcp_start, dhcp_end, no_router, dhcp_hosts
        )
    except OSError as exc:
        print(f"failed to write {conf}: {exc}", file=sys.stderr)
        return 1
    rc = _run([str(executable), f"--conf-file={conf}"])
    if rc != 0:
        return rc
    # dnsmasq daemonises after binding; confirm the daemon stayed up.
    wanted = _dnsmasq_config_arguments(bridge, include_legacy=False)
    try:
        with ExitStack() as handles:
            processes = _pin_dnsmasq_processes(
                _dnsmasq_candidates(wanted), wanted, executable, allowed_uids, handles
            )
            if not processes:
                raise OSError("daemon exited right after starting or could not be verified")
            if len(processes) != 1:
                raise OSError("expected one verified daemon after startup")
    except OSError as exc:
        print(f"Could not verify dnsmasq for {bridge}: {exc}", file=sys.stderr)
        return 1
    _finish_legacy_leases(bridge)
    print(processes[0][0])
    return 0


def cmd_dnsmasq_stop(args: argparse.Namespace) -> int:
    bridge = validate_bridge_name(args.bridge)

    try:
        with _dnsmasq_turn():
            if not _dnsmasq_stop_bridge(bridge):
                return 1
            # The server is gone either way; a tree the helper refuses still
            # needs an operator, so the verb must not look like a clean stop.
            return 0 if _remove_pidfiles(bridge) else 1
    except OSError as exc:
        print(f"dnsmasq operation failed for {bridge}: {exc}", file=sys.stderr)
        return 1


def cmd_dnsmasq_layout_version(args: argparse.Namespace) -> int:
    """Report the protected DHCP layout without touching host state."""
    print("root-owned-dnsmasq-v1")
    return 0


def cmd_link_set_name_in_netns(args: argparse.Namespace) -> int:
    pid = authorize_pid(args.pid)
    # Inside the netns the *current* name is whatever ``link-netns`` left
    # behind — a veth peer name (``...p``) — and the new name is an
    # ``ethN`` slot.  Both shapes validated.
    oldname = validate_iface_name(args.oldname, label="oldname")
    newname = validate_netns_iface(args.newname)
    # ``ip link set <old> name <new>`` requires the link be DOWN; the
    # caller (host_net) must arrange that.  We expose only the rename.
    return _nsenter_ip_netns(pid, "link", "set", oldname, "name", newname)


def cmd_addr_add_in_netns(args: argparse.Namespace) -> int:
    pid = authorize_pid(args.pid)
    iface = validate_netns_iface(args.iface)
    cidr = validate_cidr(args.cidr)
    return _nsenter_ip_netns(pid, "addr", "add", cidr, "dev", iface)


def cmd_addr_up_in_netns(args: argparse.Namespace) -> int:
    pid = authorize_pid(args.pid)
    iface = validate_netns_iface(args.iface)
    return _nsenter_ip_netns(pid, "link", "set", iface, "up")


def cmd_link_mtu_in_netns(args: argparse.Namespace) -> int:
    """Set a container interface's MTU to a cross-host network's guest MTU."""
    pid = authorize_pid(args.pid)
    iface = validate_netns_iface(args.iface)
    mtu = validate_overlay_mtu(args.mtu)
    return _nsenter_ip_netns(pid, "link", "set", "dev", iface, "mtu", str(mtu))


def cmd_link_mac_in_netns(args: argparse.Namespace) -> int:
    """Give a container interface the MAC address it keeps across restarts."""
    pid, entry = authorize_pid_entry(args.pid)
    # A QEMU pid shares the host's network namespace, and its interfaces.
    if entry.get("kind") != "docker":
        raise _ValidationError("pid_kind")
    iface = validate_netns_iface(args.iface)
    mac = validate_unicast_mac(args.mac)
    return _nsenter_ip_netns(pid, "link", "set", "dev", iface, "address", mac)


def cmd_list_ipv4_addrs(args: argparse.Namespace) -> int:
    """Print every host IPv4 address as ``<iface> <cidr>`` lines (#287).

    Used by the docker mgmt attachment to skip /24 subnets already owned
    by other host interfaces and to reuse an existing bridge's gateway.
    """
    out = _run_capture(["ip", "-o", "-4", "addr", "show"])
    if out.returncode != 0:
        sys.stderr.write(out.stderr or "ip -o -4 addr show failed\n")
        return 1
    for line in (out.stdout or "").splitlines():
        # ``ip -o -4 addr show`` rows look like:
        #   2: eth0    inet 10.0.0.5/24 scope global eth0\ ...
        parts = line.split()
        if len(parts) >= 4 and parts[2] == "inet":
            print(f"{parts[1]} {parts[3]}")
    return 0


def cmd_read_iface_mac(args: argparse.Namespace) -> int:
    pid = authorize_pid(args.pid)
    iface = validate_netns_iface(args.iface)
    return _nsenter_print_mac(pid, iface)


# ---------------------------------------------------------------------------
# Link shaping (#438, #485): typed basic and advanced netem options on one TAP.
#
# The helper owns only netem roots under one of its two reserved handles.
# A root with handle 0: is the kernel's default for the device. Any other
# root was attached by someone else; it is never replaced or removed.
# ---------------------------------------------------------------------------

LINK_SHAPE_LAYOUT = "netem-v2"
SHAPE_HANDLE = "1:"
SHAPE_REPLACE_HANDLE = "b485:"
# The handle the kernel gives a device's default root qdisc.
DEFAULT_ROOT_HANDLE = "0:"
# Queue depth in packets: netem's own default, stated so readback is stable.
NETEM_LIMIT_PACKETS = 1000
MAX_DELAY_MS = 10000
MAX_JITTER_MS = 1000
MAX_LOSS_PCT = 100
MAX_BANDWIDTH_KBPS = 10000000
MAX_QUEUE_LIMIT_PACKETS = 100_000
ADVANCED_IMPAIRMENT_VERSION = 1
JITTER_DISTRIBUTIONS = ("default", "uniform", "normal", "pareto", "paretonormal")
_ADVANCED_PERCENT_FIELDS = (
    "jitter_correlation_pct", "loss_correlation_pct", "duplicate_pct", "corrupt_pct", "reorder_pct",
)
_BURST_FIELDS = ("enter_pct", "exit_pct", "bad_loss_pct", "good_loss_pct")
_ADVANCED_DEFAULTS = {
    "version": ADVANCED_IMPAIRMENT_VERSION,
    "jitter_distribution": "default",
    "burst_loss": None,
    "queue_limit_packets": 0,
    **dict.fromkeys(_ADVANCED_PERCENT_FIELDS, 0),
}
_NETEM_OPTION_GROUPS = {
    "delay": {"delay", "jitter", "correlation"},
    "loss-random": {"loss", "correlation"},
    "loss-gemodel": {"p", "r", "1-h", "1-k"},
    "duplicate": {"duplicate", "correlation"},
    "corrupt": {"corrupt", "correlation"},
    "reorder": {"reorder", "correlation"},
    "rate": {"rate", "packetoverhead", "cellsize", "celloverhead"},
}
# Decimal digits only: no sign, no unit, no separator, nothing for a shell.
RE_MILLISECONDS = re.compile(r"\A[0-9]{1,5}\Z")
RE_LOSS_PERCENT = re.compile(r"\A[0-9]{1,3}\Z")
RE_BANDWIDTH_KBPS = re.compile(r"\A[0-9]{1,8}\Z")
_UINT32_MAX = 0xFFFFFFFF


class _ShapeError(Exception):
    """A shaping step failed; the message is the diagnostic."""


def validate_node_tap(value: str) -> str:
    """A TAP name, with the whole string matched (no trailing newline)."""
    if not isinstance(value, str) or not RE_TAP_NAME.fullmatch(value):
        raise _ValidationError("tap_name")
    return value


def _shape_number(value: str, pattern: re.Pattern[str], top: int, label: str) -> int:
    if not isinstance(value, str) or not pattern.fullmatch(value):
        raise _ValidationError(label)
    number = int(value)
    if number > top:
        raise _ValidationError(label)
    return number


def _validate_percent(value: object, label: str) -> None:
    if type(value) not in (int, float) or not 0 <= value <= 100 or round(value, 2) != value:
        raise _ValidationError(f"{label} must be 0–100 percent with at most two decimal places")


def _advanced_options(value: str | None, *, delay: int, jitter: int, loss: int) -> dict:
    if value is None:
        return _ADVANCED_DEFAULTS
    if len(value) > 1024:
        raise _ValidationError("advanced-json is too long")
    try:
        parsed = json.loads(value)
    except (ValueError, RecursionError) as exc:
        raise _ValidationError("advanced-json must be a JSON object") from exc
    if not isinstance(parsed, dict) or parsed.keys() - _ADVANCED_DEFAULTS.keys():
        raise _ValidationError("advanced-json must contain only known options")
    options = _ADVANCED_DEFAULTS | parsed
    if type(options["version"]) is not int or options["version"] != ADVANCED_IMPAIRMENT_VERSION:
        raise _ValidationError("unsupported advanced impairment version")
    distribution = options["jitter_distribution"]
    if distribution not in JITTER_DISTRIBUTIONS:
        raise _ValidationError("unknown jitter distribution")
    for field in _ADVANCED_PERCENT_FIELDS:
        _validate_percent(options[field], field)
    queue_limit = options["queue_limit_packets"]
    if type(queue_limit) is not int or not 0 <= queue_limit <= MAX_QUEUE_LIMIT_PACKETS:
        raise _ValidationError("queue_limit_packets is out of range")
    burst = options["burst_loss"]
    if burst is not None:
        if not isinstance(burst, dict) or burst.keys() != set(_BURST_FIELDS):
            raise _ValidationError("burst_loss must contain the four burst loss probabilities")
        for field in _BURST_FIELDS:
            _validate_percent(burst[field], field)
        if not burst["exit_pct"]:
            raise _ValidationError("burst_loss.exit_pct must be positive")
    if not jitter and (distribution != "default" or options["jitter_correlation_pct"]):
        raise _ValidationError("jitter distribution and correlation require positive jitter")
    if options["loss_correlation_pct"] and (not loss or burst is not None):
        raise _ValidationError("loss correlation requires positive random loss")
    if options["reorder_pct"] and not delay:
        raise _ValidationError("reordering requires positive delay")
    return options


def _tc_capture(*args: str) -> subprocess.CompletedProcess[str]:
    try:
        return _run_capture([TC_BIN, *args])
    except OSError as exc:
        raise _ShapeError(f"required binary not found: {exc}") from exc


def _qdisc_list(tap: str) -> list[dict]:
    # ``invisible`` lists the implicit noqueue qdisc too, so a device that was
    # never shaped reads as clean instead of as unknown.
    proc = _tc_capture("-j", "qdisc", "show", "dev", tap, "invisible")
    if proc.returncode != 0:
        raise _ShapeError((proc.stderr or "").strip()[:512] or "tc qdisc show failed")
    try:
        items = json.loads(proc.stdout or "")
    except (TypeError, ValueError, RecursionError) as exc:
        raise _ShapeError("tc did not return a qdisc listing as JSON") from exc
    if not isinstance(items, list) or any(not isinstance(item, dict) for item in items):
        raise _ShapeError("tc qdisc listing has an unexpected shape")
    return items


def _root_qdisc(items: list[dict]) -> dict | None:
    """The listing's root qdisc; ``None`` when none is marked as the root."""
    return next((item for item in items if item.get("root") is True), None)


def _owned(root: dict | None) -> bool:
    """Whether ``root`` is the netem qdisc this helper installs."""
    return (
        isinstance(root, dict) and root.get("kind") == "netem"
        and root.get("handle") in (SHAPE_HANDLE, SHAPE_REPLACE_HANDLE)
    )


def _kernel_default(root: dict | None) -> bool:
    """Whether ``root`` is the device's default: none listed, or handle 0:."""
    return root is None or root.get("handle") == DEFAULT_ROOT_HANDLE


def _whole(value: float | None) -> int | None:
    """The integer a reading rounds to, or ``None`` when it is not one."""
    if value is None or value != value or value in (float("inf"), float("-inf")) or value < 0:
        return None
    rounded = round(value)
    return rounded if abs(value - rounded) < 0.01 else None


def _reading(value: object) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value)


def _scaled(value: object, factor: float) -> int | None:
    """A reading times ``factor`` as a whole unit, or ``None``."""
    reading = _reading(value)
    return None if reading is None else _whole(reading * factor)


def _milliseconds(value: object, *, seconds: bool) -> int | None:
    """Milliseconds in a ``tc -j`` time: seconds, or kernel ticks (ns)."""
    return _scaled(value, 1000 if seconds else 1 / 1000000)


def _read_percent(value: object) -> float | None:
    fraction = _reading(value)
    if fraction is None or not 0 <= fraction <= 1:
        return None
    percent = fraction * 100
    rounded = round(percent, 2)
    # tc prints six significant digits. Allow its rounding at that precision,
    # but do not round an out-of-band value into a supported profile.
    return rounded if abs(percent - rounded) <= 0.00006 else None


def _group_percent(options: dict, group: str, key: str) -> float | None:
    values = options.get(group, {})
    return _read_percent(values.get(key, 0)) if isinstance(values, dict) else None


def _read_advanced(options: dict, jitter_ms: int | None) -> dict | None:
    if "loss-state" in options:
        return None
    burst = None
    if "loss-gemodel" in options:
        values = options["loss-gemodel"]
        if not isinstance(values, dict):
            return None
        # iproute2 prints all four as fractions, including the loss probabilities
        # `1-h` and `1-k`. The user-facing fields already use those probabilities.
        burst = {
            field: _read_percent(values.get(key))
            for field, key in zip(_BURST_FIELDS, ("p", "r", "1-h", "1-k"))
        }
        if any(value is None for value in burst.values()):
            return None
    limit = options.get("limit")
    if type(limit) is not int or limit < 0:
        limit = None
    return {
        "version": ADVANCED_IMPAIRMENT_VERSION,
        # The kernel does not dump its configured jitter distribution table.
        "jitter_distribution": "default" if jitter_ms == 0 else None,
        "jitter_correlation_pct": _group_percent(options, "delay", "correlation"),
        "loss_correlation_pct": _group_percent(options, "loss-random", "correlation"),
        "burst_loss": burst,
        "duplicate_pct": _group_percent(options, "duplicate", "duplicate"),
        "corrupt_pct": _group_percent(options, "corrupt", "corrupt"),
        "reorder_pct": _group_percent(options, "reorder", "reorder"),
        "queue_limit_packets": 0 if limit == NETEM_LIMIT_PACKETS else limit,
    }


def _shape_of(qdisc: dict | None) -> dict:
    """Effective shaping of a root qdisc as whole units; ``None`` when unknown.

    Current iproute2 groups the netem options (``delay`` in seconds,
    ``loss-random`` as a share of 1, ``rate`` in bytes per second) and
    omits a group that is not set. Older releases print them flat: delay in
    kernel ticks (nanoseconds) and loss as a share of 2**32. Both are read.
    Only netem shapes, so any other root qdisc means no impairment.
    """
    observed: dict = {
        "qdisc": None, "delay_ms": None, "jitter_ms": None,
        "loss_pct": None, "bandwidth_kbps": None,
    }
    if qdisc is None:
        return observed
    kind = qdisc.get("kind")
    observed["qdisc"] = kind if isinstance(kind, str) and kind else None
    if kind == "netem":
        observed["owned"] = _owned(qdisc)
    options = qdisc.get("options")
    if not isinstance(options, dict):
        return observed
    if kind != "netem":
        observed.update(delay_ms=0, jitter_ms=0, loss_pct=0, bandwidth_kbps=0)
        return observed
    if not options:
        return observed  # a netem listing without options says nothing
    # Current tc always prints ecn as a boolean, including for queue-only profiles.
    nonrandom_loss = "loss-state" in options or "loss-gemodel" in options
    grouped = nonrandom_loss or type(options.get("ecn")) is bool or any(
        isinstance(options.get(key), dict) for key in _NETEM_OPTION_GROUPS
    )
    if grouped:
        delay = options["delay"] if isinstance(options.get("delay"), dict) else {}
        observed["delay_ms"] = _milliseconds(delay.get("delay", 0), seconds=True)
        observed["jitter_ms"] = _milliseconds(delay.get("jitter", 0), seconds=True)
        loss = options["loss-random"] if isinstance(options.get("loss-random"), dict) else {}
        # tc stores the rate in bytes per second; 1 kbit/s is 125 of them.
        observed["loss_pct"] = _scaled(loss.get("loss", 0), 100)
        rate = options["rate"] if isinstance(options.get("rate"), dict) else {}
        observed["bandwidth_kbps"] = _scaled(rate.get("rate", 0), 8 / 1000)
        advanced = _read_advanced(options, observed["jitter_ms"])
        if advanced is not None:
            observed["advanced"] = advanced
        elif nonrandom_loss:
            # An unreadable loss model does not prove that no packets are lost.
            observed["loss_pct"] = None
        return observed
    observed["delay_ms"] = _milliseconds(options.get("delay", 0), seconds=False)
    observed["jitter_ms"] = _milliseconds(options.get("jitter", 0), seconds=False)
    observed["loss_pct"] = _scaled(options.get("loss", 0), 100 / (_UINT32_MAX + 1))
    observed["bandwidth_kbps"] = _scaled(options.get("rate", 0), 8 / 1000)
    return observed


def _shape_matches(
    root: dict, delay: int, jitter: int, loss: int, bandwidth: int, advanced: dict,
) -> bool:
    """Keep the live queue only when its complete supported profile is visible."""
    options = root.get("options")
    # Positive jitter can use a table that the kernel does not dump. In that
    # case a fresh queue may be needed even when every visible value matches.
    if jitter or not isinstance(options, dict) or options.get("ecn") is not False:
        return False
    if options.keys() - (_NETEM_OPTION_GROUPS.keys() | {"limit", "ecn", "gap", "seed"}):
        return False
    gap = options.get("gap")
    if type(gap) is not int or gap != int(bool(advanced["reorder_pct"])):
        return False
    for group, fields in _NETEM_OPTION_GROUPS.items():
        if group in options and (not isinstance(options[group], dict) or options[group].keys() != fields):
            return False
    # These settings are visible in tc but are outside the supported profile.
    for group in ("duplicate", "corrupt", "reorder"):
        correlation = options.get(group, {}).get("correlation", 0)
        if type(correlation) not in (int, float) or correlation != 0:
            return False
    rate = options.get("rate", {})
    overheads = (rate.get(key, 0) for key in ("packetoverhead", "cellsize", "celloverhead"))
    if any(type(value) is not int or value != 0 for value in overheads):
        return False

    expected_advanced = advanced
    if advanced["queue_limit_packets"] == NETEM_LIMIT_PACKETS:
        expected_advanced = advanced | {"queue_limit_packets": 0}
    return _shape_of(root) == {
        "qdisc": "netem",
        "owned": True,
        "delay_ms": delay,
        "jitter_ms": jitter,
        "loss_pct": 0 if advanced["burst_loss"] is not None else loss,
        "bandwidth_kbps": bandwidth,
        "advanced": expected_advanced,
    }


def _apply_shape(tap: str, delay: int, jitter: int, loss: int, bandwidth: int, advanced: dict) -> None:
    """Install the netem root qdisc, or remove it when nothing is impaired.

    Removal deletes only this helper's own qdisc, so it is a no-op on a
    device that has none and can be repeated. Installing replaces only this
    helper's qdisc or the kernel default; a root qdisc attached by anything
    else refuses the change and stays as it is.
    """
    qdiscs = _qdisc_list(tap)
    current = _root_qdisc(qdiscs)
    if not (delay or jitter or loss or bandwidth or advanced != _ADVANCED_DEFAULTS):
        if not _owned(current):
            return
        _tc_capture("qdisc", "del", "dev", tap, "root", "handle", current["handle"])
        if _owned(_root_qdisc(_qdisc_list(tap))):
            raise _ShapeError("the netem qdisc is still attached")
        return
    owned = _owned(current)
    if not (owned or _kernel_default(current)):
        raise _ShapeError(
            f"a root qdisc not installed by nova-ve ({_describe_qdisc(current)}) is attached; "
            "it is left in place"
        )
    if owned and not any(
        str(item.get("parent", "")).startswith(current["handle"]) for item in qdiscs
    ) and _shape_matches(current, delay, jitter, loss, bandwidth, advanced):
        return
    # The kernel may keep omitted options when a same-handle qdisc is updated,
    # including the previous distribution, rate, correlation, and corruption.
    # Alternate handles to graft a fresh qdisc in a single kernel operation.
    handle = SHAPE_HANDLE
    if owned and current["handle"] == SHAPE_HANDLE:
        handle = SHAPE_REPLACE_HANDLE
    argv = [TC_BIN, "qdisc", "replace", "dev", tap, "root", "handle", handle, "netem",
            "limit", str(advanced["queue_limit_packets"] or NETEM_LIMIT_PACKETS)]
    if delay or jitter:
        argv += ["delay", f"{delay}ms"]
        if jitter:
            argv += [f"{jitter}ms"]
            if advanced["jitter_correlation_pct"]:
                argv.append(f"{advanced['jitter_correlation_pct']:g}%")
            distribution = advanced["jitter_distribution"]
            # Netem uses its built-in uniform distribution when no table is sent.
            if distribution not in ("default", "uniform"):
                argv += ["distribution", distribution]
    burst = advanced["burst_loss"]
    if burst is not None:
        argv += ["loss", "gemodel", *(f"{burst[field]:g}%" for field in _BURST_FIELDS)]
    elif loss:
        argv += ["loss", f"{loss}%"]
        if advanced["loss_correlation_pct"]:
            argv.append(f"{advanced['loss_correlation_pct']:g}%")
    for field in ("duplicate", "corrupt", "reorder"):
        percent = advanced[f"{field}_pct"]
        if percent:
            argv += [field, f"{percent:g}%"]
    if bandwidth:
        argv += ["rate", f"{bandwidth}kbit"]
    proc = _run_capture(argv)
    if proc.returncode != 0:
        raise _ShapeError((proc.stderr or "").strip()[:512] or "tc qdisc replace failed")


def _describe_qdisc(qdisc: dict) -> str:
    """``<kind> <handle>`` of a listed qdisc, printable and bounded."""
    parts = []
    for key in ("kind", "handle"):
        value = qdisc.get(key)
        text = value if isinstance(value, str) else "?"
        parts.append("".join(ch for ch in text if ch.isprintable())[:32] or "?")
    return " ".join(parts)


def cmd_link_shape_version(args: argparse.Namespace) -> int:
    """Report link shaping support without touching host state."""
    print(LINK_SHAPE_LAYOUT)
    return 0


def _read_shape(tap: str) -> dict:
    """The root qdisc's shaping; raises :class:`_ShapeError` when unreadable."""
    try:
        return _shape_of(_root_qdisc(_qdisc_list(tap)))
    except _ShapeError:
        raise
    except Exception as exc:  # noqa: BLE001 - an unexpected reply is unknown, never a crash
        raise _ShapeError("tc qdisc listing could not be interpreted") from exc


def cmd_tap_shape_show(args: argparse.Namespace) -> int:
    tap = validate_node_tap(args.tap)
    try:
        observed = _read_shape(tap)
    except _ShapeError as exc:
        print(f"link shaping could not be read: {exc}", file=sys.stderr)
        return 1
    print(json.dumps(observed, sort_keys=True))
    return 0


def cmd_tap_shape_set(args: argparse.Namespace) -> int:
    tap = validate_node_tap(args.tap)
    delay = _shape_number(args.delay_ms, RE_MILLISECONDS, MAX_DELAY_MS, "delay_ms")
    jitter = _shape_number(args.jitter_ms, RE_MILLISECONDS, MAX_JITTER_MS, "jitter_ms")
    loss = _shape_number(args.loss_pct, RE_LOSS_PERCENT, MAX_LOSS_PCT, "loss_pct")
    bandwidth = _shape_number(
        args.bandwidth_kbps, RE_BANDWIDTH_KBPS, MAX_BANDWIDTH_KBPS, "bandwidth_kbps"
    )
    # Jitter varies the delay by plus or minus its value; more would let the
    # kernel see a negative delay.
    if jitter > delay:
        raise _ValidationError("jitter_ms>delay_ms")
    advanced = _advanced_options(args.advanced_json, delay=delay, jitter=jitter, loss=loss)
    try:
        _apply_shape(tap, delay, jitter, loss, bandwidth, advanced)
    except _ShapeError as exc:
        print(f"link shaping failed: {exc}", file=sys.stderr)
        return 1
    try:
        observed = _read_shape(tap)
    except _ShapeError as exc:
        # The setting is in place; only its readback is missing.
        observed = {
            "qdisc": None, "delay_ms": None, "jitter_ms": None,
            "loss_pct": None, "bandwidth_kbps": None, "error": str(exc),
        }
    print(json.dumps(observed, sort_keys=True))
    return 0


def _validate_port(value: str, *, label: str) -> int:
    """Reject anything that isn't a 1-5 digit base-10 port."""
    if not RE_PORT.fullmatch(value):
        raise _ValidationError(f"{label} must match {RE_PORT.pattern}")
    port = int(value)
    if not (1 <= port <= 65535):
        raise _ValidationError(f"{label} out of range: {port}")
    return port


def _validate_bridge_proxy_target(bridge: str, target_ip: str) -> str:
    """``target_ip`` when it names a host inside the bridge's subnet, and not the bridge itself."""
    normalized = validate_ipv4(target_ip, label="target_ip")
    addr = ipaddress.IPv4Address(normalized)
    if (
        addr.is_loopback
        or addr.is_link_local
        or addr.is_multicast
        or addr.is_unspecified
        or str(addr) == "255.255.255.255"
    ):
        raise _ValidationError("target_ip_forbidden_range")
    proc = _run_capture([IP_BIN, "-4", "-o", "addr", "show", "dev", bridge])
    if proc.returncode != 0:
        raise _ValidationError(f"bridge_unavailable:{bridge}")
    interfaces: list[ipaddress.IPv4Interface] = []
    for line in (proc.stdout or "").splitlines():
        parts = line.split()
        if len(parts) >= 4 and parts[2] == "inet":
            interfaces.append(ipaddress.IPv4Interface(parts[3]))
    if not interfaces:
        raise _ValidationError(f"bridge_has_no_ipv4:{bridge}")
    if addr in {iface.ip for iface in interfaces}:
        raise _ValidationError("target_ip_is_bridge_ip")
    for iface in interfaces:
        net = iface.network
        if addr in net:
            if net.prefixlen < 31 and (addr == net.network_address or addr == net.broadcast_address):
                raise _ValidationError("target_ip_is_network_or_broadcast")
            return normalized
    raise _ValidationError("target_ip_outside_bridge_subnet")


def _authorize_dynamips_watch_pid(value: str, *, target_port: int) -> int:
    """The pid of the registered dynamips hypervisor that listens on ``target_port``.

    Owning the listening socket is the control: the proxy may only republish
    a console port of that hypervisor, never an unrelated loopback service
    and never the hypervisor's own ``-H`` control channel.
    """
    pid = validate_pid_shape(value)
    entry = _registry_lookup(pid)
    if entry is None or entry.get("kind") != "dynamips":
        raise _ValidationError("dynamips_watch_pid_not_in_registry")
    if not _read_proc_text(pid, "comm").strip().startswith("dynamips"):
        raise _ValidationError("dynamips_watch_pid_comm_mismatch")
    # dynamips takes one control channel, passed as -H 127.0.0.1:<port>.
    control_specs = re.findall(r"(?:^| )-H ?(\S+)", " ".join(_read_proc_cmdline(pid)))
    if len(control_specs) != 1 or not re.fullmatch(r"127\.0\.0\.1:\d{1,5}", control_specs[0]):
        raise _ValidationError("dynamips_watch_pid_cmdline_mismatch")
    if target_port == int(control_specs[0].partition(":")[2]):
        raise _ValidationError("target_port cannot be the dynamips hypervisor control port")

    owned: set[int] = set()
    try:
        fds = list((PROC_ROOT / str(pid) / "fd").iterdir())
    except OSError:
        fds = []
    for fd in fds:
        try:
            link = os.readlink(fd)
        except OSError:
            continue
        if link.startswith("socket:["):
            owned.add(int(link[8:-1]))
    # /proc/net/tcp spells 127.0.0.1 as 0100007F and 0.0.0.0 as 00000000; 0A is LISTEN.
    listening = {f"0100007F:{target_port:04X}", f"00000000:{target_port:04X}"}
    try:
        rows = [line.split() for line in (PROC_ROOT / "net" / "tcp").read_text().splitlines()[1:]]
    except OSError:
        rows = []
    for row in rows:
        if len(row) >= 10 and row[1].upper() in listening and row[3].upper() == "0A" and int(row[9]) in owned:
            return pid
    raise _ValidationError("dynamips_target_port_not_listening_on_loopback")


def _spawn_detached_process(binary: str, argv: list[str], *, label: str) -> int | None:
    """Double-fork ``argv`` under ``setsid`` and return the daemonized pid, or ``None``.

    The child is reparented to PID 1 with no stdio held open, so it survives
    the helper exiting.
    """
    pipe_r, pipe_w = os.pipe()
    pid = os.fork()
    if pid == 0:
        try:
            os.close(pipe_r)
            os.setsid()
            second = os.fork()
            if second == 0:
                devnull = os.open(os.devnull, os.O_RDWR)
                os.dup2(devnull, 0)
                os.dup2(devnull, 1)
                os.dup2(devnull, 2)
                if devnull > 2:
                    os.close(devnull)
                os.execv(binary, argv)
            else:
                os.write(pipe_w, f"{second}\n".encode("ascii"))
                os._exit(0)
        except Exception as exc:
            try:
                os.write(pipe_w, f"err:{exc}\n".encode("ascii"))
            except OSError:
                pass
            os._exit(1)
    # Both children close the non-inheritable pipe on exit or successful exec.
    # Read through EOF so an exec error also reaches the caller.
    os.close(pipe_w)
    with os.fdopen(pipe_r, "r") as r:
        lines = r.read().splitlines()
    os.waitpid(pid, 0)
    if len(lines) != 1 or not lines[0].isdigit():
        print(f"{label} spawn failed: {' '.join(lines)}", file=sys.stderr)
        return None
    return int(lines[0])


# --- isolated management NIC of one node ------------------------------------
#
# A management NIC with a static address, or one where the node runs the DHCP
# server, gets a segment of its own: a per-node bridge in the host namespace
# and a veth whose peer lives in a network namespace. With the node as the
# DHCP server, a client daemon in that namespace writes the address it learned
# to a lease file.


def _get_instance_id() -> str | None:
    """The instance id, or ``None`` when its file is missing or unusable."""
    try:
        fd = os.open(INSTANCE_ID_FILE, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC)
        with os.fdopen(fd, "r", encoding="ascii") as handle:
            info = os.fstat(handle.fileno())
            if not stat.S_ISREG(info.st_mode) or info.st_size > 1024:
                return None
            return handle.read().strip() or None
    except (OSError, UnicodeDecodeError):
        return None


def _authorize_qemu_watch_pid(value: str) -> tuple[int, dict]:
    """The registered QEMU process named by ``value``, bound to its registry entry by command line."""
    watch_pid, entry = authorize_pid_entry(value)
    if entry.get("kind") != "qemu":
        raise _ValidationError("watch_pid_not_qemu")
    if not _qemu_cmdline_matches_registry_entry(watch_pid, entry):
        _emit_qemu_signal_diagnostic(watch_pid, entry)
        raise _ValidationError("qemu_cmdline_mismatch")
    return watch_pid, entry


def _validate_oob_identity(
    ns: str, bridge: str, host_veth: str, peer_veth: str | None = None,
) -> tuple[str, int]:
    """``(lab hash, node id)`` named by the namespace, once every name belongs to the same node."""
    match = RE_OOB_NETNS.fullmatch(ns)
    if match is None:
        raise _ValidationError("oob_netns")
    h_hex, node_id = match.group(1), int(match.group(2))
    validate_bridge_name(bridge)
    if bridge != f"nove{h_hex}m{node_id}":
        raise _ValidationError("oob_bridge_mismatch")
    validate_veth_name(host_veth, label="host_veth")
    if host_veth != f"nve{h_hex}d{node_id}mh":
        raise _ValidationError("oob_host_veth_mismatch")
    if peer_veth is not None:
        validate_veth_name(peer_veth, label="peer_veth")
        if peer_veth != f"nve{h_hex}d{node_id}mp":
            raise _ValidationError("oob_peer_veth_mismatch")
    return h_hex, node_id


def _authorize_oob_watch_pid(value: str, h_hex: str, node_id: int) -> int:
    """The registered QEMU process of the node the namespace names.

    The lab hash in the namespace is recomputed from the instance id and the
    registry entry's lab id, so a namespace can never be set up for another
    lab's node.
    """
    watch_pid, entry = _authorize_qemu_watch_pid(value)
    instance_id = _get_instance_id()
    lab_id = str(entry.get("lab_id") or "").strip()
    lab_hash = (
        hashlib.blake2b(f"{instance_id}:{lab_id}".encode("utf-8"), digest_size=2).hexdigest()
        if instance_id and lab_id
        else ""
    )
    if lab_hash != h_hex or entry.get("node_id") != node_id:
        raise _ValidationError("oob_identity_mismatch")
    return watch_pid


def _validate_oob_unicast_ipv4(value: str, *, label: str) -> ipaddress.IPv4Address:
    addr = ipaddress.IPv4Address(validate_ipv4(value, label=label))
    if (
        addr.is_loopback
        or addr.is_link_local
        or addr.is_multicast
        or addr.is_unspecified
        or (int(addr) >> 24) == 0
        or addr.is_reserved
        or int(addr) == 0xFFFFFFFF
    ):
        raise _ValidationError(f"{label}_forbidden_range")
    return addr


def _check_oob_lease_root(*, require_exists: bool = False) -> None:
    for candidate in (OOB_LEASE_ROOT.parent, OOB_LEASE_ROOT):
        if require_exists or os.path.lexists(candidate):
            _check_trusted_dir(candidate)


def _ensure_oob_lease_root() -> None:
    for candidate in (OOB_LEASE_ROOT.parent, OOB_LEASE_ROOT):
        if not os.path.lexists(candidate):
            try:
                os.mkdir(candidate, 0o755)
            except OSError as exc:
                raise OSError(f"refusing to use {candidate}: cannot create it ({exc.strerror})") from exc
        _check_trusted_dir(candidate)


def _unlink_oob_lease(ns: str) -> None:
    _check_oob_lease_root()
    lease_file = OOB_LEASE_ROOT / f"{ns}.json"
    try:
        info = os.stat(lease_file, follow_symlinks=False)
    except FileNotFoundError:
        return
    if stat.S_ISLNK(info.st_mode) or not stat.S_ISREG(info.st_mode):
        raise OSError(f"refusing to unlink {lease_file}: not a regular file")
    lease_file.unlink()


def _oob_dhcp_executable() -> Path:
    found = shutil.which(OOB_DHCP_BIN)
    if found is None:
        raise OSError("oob dhcp executable could not be found")
    executable = Path(found).resolve(strict=True)
    info = executable.stat()
    if (
        not stat.S_ISREG(info.st_mode)
        or info.st_uid != _TRUSTED_UID
        or not info.st_mode & 0o111
        or info.st_mode & 0o022
    ):
        raise OSError("oob dhcp executable is not trusted")
    return executable


def _oob_dhcp_cmdline_matches(entry: Path, ns: str, script: str) -> bool:
    """Whether the process was started as the DHCP client daemon of namespace ``ns``."""
    limit = 16 * 1024
    with (entry / "cmdline").open("rb") as handle:
        data = handle.read(limit + 1)
    if len(data) > limit:
        return False
    argv = [arg.decode("utf-8", errors="ignore") for arg in data.split(b"\x00") if arg]
    if not argv or argv[0] != script:
        return False
    return any(arg == "--netns" and argv[index + 1] == ns for index, arg in enumerate(argv[:-1]))


def _oob_dhcp_identity_matches(entry: Path) -> bool:
    """Whether the daemon still runs as the trusted user from an executable only that user may change."""
    limit = 16 * 1024
    with (entry / "status").open("rb") as status:
        data = status.read(limit + 1)
    uid_lines = [line for line in data.splitlines() if line.startswith(b"Uid:")]
    if len(data) > limit or len(uid_lines) != 1:
        return False
    values = uid_lines[0][4:].split()
    if len(values) != 4 or any(not value.isdigit() or int(value) != _TRUSTED_UID for value in values):
        return False

    proc_exe = entry / "exe"
    os.readlink(proc_exe)
    info = proc_exe.stat()
    if (
        not stat.S_ISREG(info.st_mode)
        or info.st_uid != _TRUSTED_UID
        or not info.st_mode & 0o111
        or info.st_mode & 0o022
    ):
        raise OSError("oob dhcp process executable ownership or mode could not be verified")
    return True


def _oob_dhcp_stop_netns(ns: str) -> bool:
    """Signal only verified daemons and keep the same handles through escalation."""
    _require_dnsmasq_pidfds()
    script = str(Path(OOB_DHCP_BIN).resolve())
    try:
        with ExitStack() as handles:
            processes: list[tuple[int, int]] = []
            for entry in PROC_ROOT.iterdir():
                if not entry.name.isascii() or not entry.name.isdigit():
                    continue
                try:
                    pidfd = os.pidfd_open(int(entry.name))
                except ProcessLookupError:
                    continue
                keep = False
                try:
                    keep = (
                        not _dnsmasq_pidfd_exited(pidfd)
                        and _oob_dhcp_cmdline_matches(entry, ns, script)
                        and _oob_dhcp_identity_matches(entry)
                    )
                except (FileNotFoundError, ProcessLookupError, PermissionError):
                    keep = False
                finally:
                    if not keep:
                        os.close(pidfd)
                if keep:
                    handles.callback(os.close, pidfd)
                    processes.append((int(entry.name), pidfd))
            if not processes:
                return True
            for sig, attempts in ((signal.SIGTERM, 40), (signal.SIGKILL, 20)):
                for pid, pidfd in processes:
                    if _dnsmasq_pidfd_exited(pidfd):
                        continue
                    entry = PROC_ROOT / str(pid)
                    try:
                        if not (_oob_dhcp_cmdline_matches(entry, ns, script) and _oob_dhcp_identity_matches(entry)):
                            raise OSError("oob dhcp process identity changed before shutdown")
                    except (FileNotFoundError, ProcessLookupError):
                        if not _dnsmasq_pidfd_exited(pidfd):
                            raise
                        continue
                    try:
                        signal.pidfd_send_signal(pidfd, sig)
                    except ProcessLookupError:
                        pass
                for _ in range(attempts):
                    if all(_dnsmasq_pidfd_exited(pidfd) for _, pidfd in processes):
                        return True
                    time.sleep(0.05)
    except OSError as exc:
        print(f"Could not stop the oob dhcp client for {ns}: {exc}", file=sys.stderr)
        return False
    print(f"The oob dhcp client for {ns} did not stop", file=sys.stderr)
    return False


def _cleanup_oob_objects(ns: str, bridge: str, host_veth: str, *, remove_bridge: bool = True) -> int:
    ok = _oob_dhcp_stop_netns(ns)

    try:
        _unlink_oob_lease(ns)
    except OSError as exc:
        print(f"failed removing oob lease for {ns}: {exc}", file=sys.stderr)
        ok = False

    gone = ("cannot find device", "does not exist")
    targets = [(IP_BIN, "link", "del", host_veth)]
    if remove_bridge:
        if _guard_locked(_guard_remove, bridge) != 0:
            ok = False
        targets.append((IP_BIN, "link", "del", bridge))
    targets.append((IP_BIN, "netns", "del", ns))
    absent = ("cannot remove namespace file", "no such file")
    for argv in targets:
        proc = _run_capture(argv)
        if proc.returncode != 0 and not any(text in (proc.stderr or "").lower() for text in (*gone, *absent)):
            print(proc.stderr or f"{' '.join(argv)} failed", file=sys.stderr)
            ok = False
    return 0 if ok else 1


def cmd_oob_netns_setup(args: argparse.Namespace) -> int:
    """Create the isolated management segment of one node.

    ``--host-cidr`` gives the namespace end a static address next to the
    node's static one. ``--dhcp-client`` instead starts the DHCP client daemon
    that takes its address from the node, and prints the daemon's pid.
    """
    h_hex, node_id = _validate_oob_identity(args.ns, args.bridge, args.host_veth, args.peer_veth)
    if bool(args.host_cidr) == args.dhcp_client:
        raise _ValidationError("oob_mode_conflict")
    if args.dhcp_target is not None and not args.dhcp_client:
        raise _ValidationError("dhcp_target_requires_dhcp_client")

    host_cidr: str | None = None
    if args.host_cidr is not None:
        host_iface = ipaddress.IPv4Interface(validate_cidr(args.host_cidr))
        if not 1 <= host_iface.network.prefixlen <= 30:
            raise _ValidationError("host_cidr_prefix")
        _validate_oob_unicast_ipv4(str(host_iface.ip), label="host_cidr")
        network = host_iface.network
        if host_iface.ip in (network.network_address, network.broadcast_address):
            raise _ValidationError("host_cidr_network_or_broadcast")
        host_cidr = str(host_iface)

    dhcp_target: str | None = None
    if args.dhcp_target is not None:
        if args.dhcp_target.lower() == "gateway":
            dhcp_target = "gateway"
        else:
            dhcp_target = str(_validate_oob_unicast_ipv4(args.dhcp_target, label="dhcp_target"))

    watch_pid = _authorize_oob_watch_pid(args.watch_pid, h_hex, node_id)

    dhcp_executable: Path | None = None
    if args.dhcp_client:
        try:
            dhcp_executable = _oob_dhcp_executable()
            _ensure_oob_lease_root()
            _check_oob_lease_root(require_exists=True)
        except OSError as exc:
            print(str(exc), file=sys.stderr)
            return 1

    if not _oob_dhcp_stop_netns(args.ns):
        return 1
    if not args.dhcp_client:
        try:
            _unlink_oob_lease(args.ns)
        except OSError as exc:
            print(f"failed removing stale oob lease for {args.ns}: {exc}", file=sys.stderr)
            return 1
    _run_capture([IP_BIN, "link", "del", args.host_veth])
    _run_capture([IP_BIN, "netns", "del", args.ns])

    created_bridge = _run_capture([IP_BIN, "link", "show", "dev", args.bridge]).returncode != 0
    if created_bridge and _ip("link", "add", args.bridge, "type", "bridge") != 0:
        return 1
    if _guard_locked(_guard_apply, args.bridge) != 0:
        if created_bridge:
            _cleanup_oob_objects(args.ns, args.bridge, args.host_veth)
        return 1
    if _ip("link", "set", args.bridge, "up") != 0:
        if created_bridge:
            _cleanup_oob_objects(args.ns, args.bridge, args.host_veth)
        return 1

    ns = args.ns
    steps: list[tuple[str, ...]] = [
        ("netns", "add", ns),
        ("link", "add", args.host_veth, "type", "veth", "peer", "name", args.peer_veth),
        ("link", "set", args.host_veth, "master", args.bridge),
        ("link", "set", args.host_veth, "up"),
        ("link", "set", args.peer_veth, "netns", ns),
        ("netns", "exec", ns, IP_BIN, "link", "set", "lo", "up"),
    ]
    steps.append(("netns", "exec", ns, IP_BIN, "link", "set", args.peer_veth, "up"))
    if host_cidr is not None:
        steps.append(("netns", "exec", ns, IP_BIN, "addr", "replace", host_cidr, "dev", args.peer_veth))
    for step in steps:
        if _ip(*step) != 0:
            _cleanup_oob_objects(ns, args.bridge, args.host_veth, remove_bridge=created_bridge)
            return 1

    if not args.dhcp_client:
        return 0
    assert dhcp_executable is not None
    lease_file = OOB_LEASE_ROOT / f"{ns}.json"
    try:
        if os.path.islink(lease_file):
            raise OSError(f"refusing to overwrite symlink {lease_file}")
        lease = {**_OOB_LEASE_PENDING, "netns": ns, "iface": args.peer_veth}
        _write_private_file(lease_file, json.dumps(lease, indent=2) + "\n", root=OOB_LEASE_ROOT, check_dir=_check_trusted_dir)
    except OSError as exc:
        print(f"failed to write initial oob lease {lease_file}: {exc}", file=sys.stderr)
        _cleanup_oob_objects(ns, args.bridge, args.host_veth, remove_bridge=created_bridge)
        return 1
    argv = [
        os.fspath(dhcp_executable), "--netns", ns, "--iface", args.peer_veth,
        "--lease-file", str(lease_file), "--watch-pid", str(watch_pid),
    ]
    if dhcp_target is not None:
        argv.extend(["--dhcp-target", dhcp_target])
    child_pid = _spawn_detached_process(os.fspath(dhcp_executable), argv, label="oob dhcp client")
    if child_pid is None:
        _cleanup_oob_objects(ns, args.bridge, args.host_veth, remove_bridge=created_bridge)
        return 1
    print(child_pid)
    return 0


def cmd_oob_netns_cleanup(args: argparse.Namespace) -> int:
    """Remove the isolated management segment of one node and stop its DHCP client daemon."""
    _validate_oob_identity(args.ns, args.bridge, args.host_veth)
    return _cleanup_oob_objects(args.ns, args.bridge, args.host_veth)


def _validate_netns_proxy_target(ns: str, target_ip: str) -> str:
    """Return ``target_ip`` when the host end of namespace ``ns`` can route to it."""
    target = _validate_oob_unicast_ipv4(target_ip, label="target_ip")
    proc = _run_capture([IP_BIN, "netns", "exec", ns, IP_BIN, "-4", "-o", "addr", "show"])
    if proc.returncode != 0:
        raise _ValidationError("netns_unavailable")
    addresses: list[ipaddress.IPv4Interface] = []
    for line in (proc.stdout or "").splitlines():
        fields = line.split()
        if len(fields) >= 4 and fields[2] == "inet":
            try:
                address = ipaddress.IPv4Interface(fields[3])
            except ValueError:
                continue
            if not address.ip.is_loopback:
                addresses.append(address)
    if not addresses:
        raise _ValidationError("netns_has_no_ipv4")
    if any(target == address.ip for address in addresses):
        raise _ValidationError("target_ip_is_netns_ip")
    for address in addresses:
        network = address.network
        if target in network:
            if network.prefixlen < 31 and target in (network.network_address, network.broadcast_address):
                raise _ValidationError("target_ip_is_network_or_broadcast")
            return str(target)
    raise _ValidationError("target_ip_outside_netns_subnet")


def cmd_console_proxy_start(args: argparse.Namespace) -> int:
    """Spawn the console forwarder for a Docker container, a dynamips console
    or a QEMU node reached through its lab bridge.

    Four target shapes:

      * **pid > 1** — netns-confined target (Docker ``--network=none``). The
        pid is authorized against the runtime registry + cgroup, and its
        network namespace must differ from the host's. The proxy follows the
        container and exits with it.
      * **pid == 0, target on the loopback** — dynamips. ``--watch-pid`` must
        name the registered dynamips hypervisor, and ``target_port`` a port
        that process listens on. The proxy exits with the hypervisor.
      * **pid == 0, target elsewhere** — a QEMU node on its lab bridge.
        ``--bind-bridge`` and ``--watch-pid`` are required: the watch pid
        must be the registered QEMU process, and the target must lie inside
        the bridge's subnet.
      * **pid == 0, ``--netns``** — the host end of a QEMU node's own
        management segment. The proxy dials from inside that namespace;
        ``--watch-pid`` must be the registered QEMU process of the node.
        With ``--lease-mode`` the target is the management target of the
        node's lease; otherwise ``--target-ip`` must lie inside a subnet of
        the namespace.

    Prints the daemonized PID to stdout (caller persists it for later kill).
    """
    proto = args.proto
    listen_port = _validate_port(args.listen_port, label="listen_port")
    target_port = _validate_port(args.target_port, label="target_port")
    if listen_port < 1024:
        raise _ValidationError(
            "listen_port must be a non-privileged port (>=1024)"
        )
    log_id = args.log_id
    if log_id is not None and re.fullmatch(r"[0-9a-f]{32}", log_id) is None:
        raise _ValidationError("invalid console proxy log identifier")
    if args.netns is not None and args.bind_bridge is not None:
        raise _ValidationError("netns and bind_bridge name two different targets")
    if args.netns is not None and proto != "tcp":
        raise _ValidationError("netns proxy requires tcp")
    if args.lease_mode and args.netns is None:
        raise _ValidationError("lease_mode requires netns")

    bind_bridge: str | None = None
    lease_file: str | None = None
    watch_pid: int | None = None
    requested_ip = "127.0.0.1" if args.target_ip is None else validate_ipv4(
        args.target_ip, label="target_ip"
    )
    if str(args.pid).strip() == "0":
        target_pid = 0
        if args.netns is not None:
            match = RE_OOB_NETNS.fullmatch(args.netns)
            if match is None:
                raise _ValidationError("oob_netns")
            if args.watch_pid is None:
                raise _ValidationError("netns proxy requires watch_pid")
            watch_pid = _authorize_oob_watch_pid(args.watch_pid, match.group(1), int(match.group(2)))
            if args.lease_mode:
                try:
                    _check_oob_lease_root(require_exists=True)
                except OSError as exc:
                    print(exc, file=sys.stderr)
                    return 1
                lease_file = str(OOB_LEASE_ROOT / f"{args.netns}.json")
            else:
                if args.target_ip is None:
                    raise _ValidationError("netns proxy requires target_ip or lease_mode")
                requested_ip = _validate_netns_proxy_target(args.netns, args.target_ip)
        elif requested_ip == "127.0.0.1":
            if proto != "tcp":
                raise _ValidationError("dynamips loopback proxy requires tcp")
            if args.bind_bridge is not None:
                raise _ValidationError("bind_bridge not allowed for loopback proxy")
            if args.watch_pid is None:
                raise _ValidationError("watch_pid required for loopback proxy")
            watch_pid = _authorize_dynamips_watch_pid(args.watch_pid, target_port=target_port)
        else:
            if args.bind_bridge is None or args.watch_pid is None:
                raise _ValidationError("bind_bridge and watch_pid required for bridge proxy")
            bind_bridge = validate_service_bridge_name(args.bind_bridge)
            watch_pid, _entry = _authorize_qemu_watch_pid(args.watch_pid)
            _validate_bridge_proxy_target(bind_bridge, requested_ip)
    else:
        if args.bind_bridge is not None:
            raise _ValidationError("bind_bridge not allowed for container netns proxy")
        if args.netns is not None:
            raise _ValidationError("netns not allowed for container netns proxy")
        if args.watch_pid is not None:
            raise _ValidationError("watch_pid not allowed for container netns proxy")
        target_pid, target_entry = authorize_pid_entry(args.pid)
        if target_entry.get("kind") != "docker":
            raise _ValidationError("container netns proxy requires docker pid")
        # A pid in the host's own netns would let the proxy republish any host port.
        try:
            shares_host_netns = os.path.samestat(
                (PROC_ROOT / str(target_pid) / "ns" / "net").stat(),
                (PROC_ROOT / "self" / "ns" / "net").stat(),
            )
        except OSError:
            shares_host_netns = True
        if shares_host_netns:
            raise _ValidationError("container_netns_matches_host")

    if not os.access(CONSOLE_PROXY_BIN, os.X_OK):
        print(
            f"console proxy binary missing or not executable: {CONSOLE_PROXY_BIN}",
            file=sys.stderr,
        )
        return 1

    argv = [CONSOLE_PROXY_BIN, str(target_pid), str(listen_port), str(target_port)]
    if proto != "tcp":
        argv.extend(["--proto", proto])
    if requested_ip != "127.0.0.1":
        argv.extend(["--target-ip", requested_ip])
    if bind_bridge is not None:
        argv.extend(["--bind-bridge", bind_bridge])
    if args.netns is not None:
        argv.extend(["--netns", args.netns])
    if lease_file is not None:
        argv.extend(["--lease-file", lease_file])
    if watch_pid is not None:
        argv.extend(["--watch-pid", str(watch_pid)])
    if log_id is not None:
        argv.extend(["--log-id", log_id])

    spawned_pid = _spawn_detached_process(CONSOLE_PROXY_BIN, argv, label="console proxy")
    if spawned_pid is None:
        return 1
    print(spawned_pid)
    return 0


def cmd_console_proxy_stop(args: argparse.Namespace) -> int:
    """Terminate a previously-spawned console proxy by PID.

    Validates the PID shape, confirms ``/proc/<pid>/comm`` looks like a
    Python interpreter running the bundled proxy script (so we never SIGTERM
    an unrelated process if the registry is stale), then sends SIGTERM
    followed by SIGKILL on a short grace period.
    """
    if not RE_PID.fullmatch(args.pid):
        raise _ValidationError("pid argument failed validation")
    pid = int(args.pid)
    if pid <= 1:
        raise _ValidationError("pid out of range")

    cmdline_path = PROC_ROOT / str(pid) / "cmdline"
    try:
        cmdline = cmdline_path.read_bytes().split(b"\x00")
    except FileNotFoundError:
        return 0  # already gone — idempotent
    except PermissionError:
        cmdline = []
    if not any(b"nova-ve-console-proxy" in arg for arg in cmdline):
        # Refuse to kill an unrelated process (PID recycled or stale registry).
        print(
            f"pid {pid} does not look like nova-ve-console-proxy; refusing to kill",
            file=sys.stderr,
        )
        return 1

    import time
    try:
        os.kill(pid, 15)
    except ProcessLookupError:
        return 0
    for _ in range(20):
        time.sleep(0.05)
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return 0
    try:
        os.kill(pid, 9)
    except ProcessLookupError:
        pass
    return 0


def cmd_qemu_process_signal(args: argparse.Namespace) -> int:
    """Signal a registry-authorized QEMU process group.

    This is the migration-safe fallback for hosts moving the backend from the
    installer user to the dedicated service user: old QEMU processes may still
    be owned by the old account, but the root helper can terminate only pids
    that are both in nova-ve's registry and still look like qemu-system-*.
    """
    pid, entry = authorize_pid_entry(args.pid)
    if entry.get("kind") != "qemu":
        raise _ValidationError("pid_not_qemu")
    if args.lab_id is not None or args.node_id is not None:
        if (
            args.lab_id is None
            or args.node_id is None
            or entry.get("lab_id") != args.lab_id
            or str(entry.get("node_id")) != args.node_id
        ):
            raise _ValidationError("pid_owner_mismatch")
    if not _qemu_cmdline_matches_registry_entry(pid, entry):
        _emit_qemu_signal_diagnostic(pid, entry)
        raise _ValidationError("qemu_cmdline_mismatch")
    if args.signal == "term":
        sig = signal.SIGTERM
    elif args.signal == "kill":
        sig = signal.SIGKILL
    else:
        raise _ValidationError("signal")
    if args.lab_id is not None:
        pidfd_open = getattr(os, "pidfd_open", None)
        pidfd_send_signal = getattr(signal, "pidfd_send_signal", None)
        if not callable(pidfd_open) or not callable(pidfd_send_signal):
            raise _ValidationError("pidfd_unsupported")
        try:
            pidfd = pidfd_open(pid, 0)
        except ProcessLookupError:
            return 0
        except OSError as exc:
            raise _ValidationError("pidfd_open_failed") from exc
        try:
            current_pid, current_entry = authorize_pid_entry(args.pid)
            if (
                current_pid != pid
                or current_entry.get("kind") != "qemu"
                or current_entry.get("lab_id") != args.lab_id
                or str(current_entry.get("node_id")) != args.node_id
                or not _qemu_cmdline_matches_registry_entry(current_pid, current_entry)
            ):
                raise _ValidationError("pid_owner_changed")
            try:
                pidfd_send_signal(pidfd, sig)
            except ProcessLookupError:
                return 0
            return 0
        finally:
            os.close(pidfd)
    try:
        os.killpg(pid, sig)
    except ProcessLookupError:
        return 0
    return 0


# ---------------------------------------------------------------------------
# argparse wiring
# ---------------------------------------------------------------------------


VERB_TABLE: Mapping[str, Callable[[argparse.Namespace], int]] = {
    "bridge-add": cmd_bridge_add,
    "bridge-del": cmd_bridge_del,
    "tap-add": cmd_tap_add,
    "tap-del": cmd_tap_del,
    "link-del": cmd_link_del,
    "veth-pair-add": cmd_veth_pair_add,
    "link-master": cmd_link_master,
    "link-master-host": cmd_link_master_host,
    "link-set-nomaster": cmd_link_set_nomaster,
    "link-netns": cmd_link_netns,
    "link-up": cmd_link_up,
    "reconcile-taps": cmd_reconcile_taps,
    "bridge-addr-add": cmd_bridge_addr_add,
    "bridge-addr-del": cmd_bridge_addr_del,
    "bridge-guard-apply": cmd_bridge_guard_apply,
    "bridge-guard-remove": cmd_bridge_guard_remove,
    "default-egress": cmd_default_egress,
    "ipv4-forward-enable": cmd_ipv4_forward_enable,
    "nat-apply": cmd_nat_apply,
    "nat-remove": cmd_nat_remove,
    "forward-apply": cmd_forward_apply,
    "forward-remove": cmd_forward_remove,
    "dnsmasq-start": cmd_dnsmasq_start,
    "dnsmasq-stop": cmd_dnsmasq_stop,
    "dnsmasq-layout-version": cmd_dnsmasq_layout_version,
    "link-set-name-in-netns": cmd_link_set_name_in_netns,
    "addr-add-in-netns": cmd_addr_add_in_netns,
    "addr-up-in-netns": cmd_addr_up_in_netns,
    "list-ipv4-addrs": cmd_list_ipv4_addrs,
    "read-iface-mac": cmd_read_iface_mac,
    "link-shape-version": cmd_link_shape_version,
    "tap-shape-show": cmd_tap_shape_show,
    "tap-shape-set": cmd_tap_shape_set,
    "overlay-version": cmd_overlay_version,
    "overlay-fence": cmd_overlay_fence,
    "link-mtu-in-netns": cmd_link_mtu_in_netns,
    "link-mac-in-netns": cmd_link_mac_in_netns,
    "overlay-ensure": cmd_overlay_ensure,
    "overlay-status": cmd_overlay_status,
    "overlay-remove": cmd_overlay_remove,
    "oob-netns-setup": cmd_oob_netns_setup,
    "oob-netns-cleanup": cmd_oob_netns_cleanup,
    "console-proxy-start": cmd_console_proxy_start,
    "console-proxy-stop": cmd_console_proxy_stop,
    "qemu-process-signal": cmd_qemu_process_signal,
}


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="nova-ve-net.py",
        description=(
            "Privileged network helper for nova-ve. Commands are "
            "allowlisted and arguments are validated before execution."
        ),
    )
    sub = parser.add_subparsers(dest="verb", required=True, metavar="VERB")

    p = sub.add_parser("bridge-add", help="ip link add <name> type bridge")
    p.add_argument("name")

    p = sub.add_parser("bridge-del", help="ip link del <name>")
    p.add_argument("name")

    p = sub.add_parser("tap-add", help="ip tuntap add dev <name> mode tap user <invoker uid>")
    p.add_argument("name")

    p = sub.add_parser("tap-del", help="ip link del <name>")
    p.add_argument("name")

    p = sub.add_parser(
        "link-del",
        help="ip link del <name> — accepts both TAP and veth host-end names",
    )
    p.add_argument("name")

    p = sub.add_parser("veth-pair-add", help="ip link add <h> type veth peer name <p>")
    p.add_argument("hostend")
    p.add_argument("peerend")

    p = sub.add_parser("link-master", help="ip link set <iface> master <bridge>")
    p.add_argument("iface")
    p.add_argument("bridge")

    p = sub.add_parser(
        "link-master-host",
        help="ip link set <iface> master <br-eth*> — Bridge-Cloud only",
    )
    p.add_argument("iface")
    p.add_argument("bridge")

    p = sub.add_parser("link-set-nomaster", help="ip link set <iface> nomaster")
    p.add_argument("iface")

    p = sub.add_parser("link-netns", help="ip link set <iface> netns <pid>")
    p.add_argument("iface")
    p.add_argument("pid")

    p = sub.add_parser("link-up", help="ip link set <iface> up")
    p.add_argument("iface")

    sub.add_parser("reconcile-taps", help="Apply a bounded set of TAP changes from JSON on stdin")

    p = sub.add_parser("bridge-addr-add", help="ip addr replace <cidr> dev <bridge>")
    p.add_argument("bridge")
    p.add_argument("cidr")

    p = sub.add_parser(
        "bridge-addr-del", help="ip addr del <cidr> dev <bridge> (no-op when absent)"
    )
    p.add_argument("bridge")
    p.add_argument("cidr")

    p = sub.add_parser(
        "bridge-guard-apply",
        help="limit host input from <bridge> to DHCP and drop forwarding to/from it",
    )
    p.add_argument("bridge")

    p = sub.add_parser("bridge-guard-remove", help="remove the guard rules for <bridge>")
    p.add_argument("bridge")

    sub.add_parser("default-egress", help="print the host default-route interface")

    sub.add_parser("ipv4-forward-enable", help="enable /proc/sys/net/ipv4/ip_forward")

    p = sub.add_parser("nat-apply", help="install nova-ve nftables masquerade")
    p.add_argument("bridge")
    p.add_argument("cidr")
    p.add_argument("egress_iface")

    p = sub.add_parser("nat-remove", help="remove nova-ve nftables masquerade")
    p.add_argument("bridge")

    p = sub.add_parser("forward-apply", help="install nova-ve NAT-Cloud forwarding rules")
    p.add_argument("bridge")
    p.add_argument("cidr")
    p.add_argument("egress_iface")

    p = sub.add_parser("forward-remove", help="remove nova-ve NAT-Cloud forwarding rules")
    p.add_argument("bridge")
    p.add_argument("cidr", nargs="?")
    p.add_argument("egress_iface", nargs="?")

    p = sub.add_parser("dnsmasq-start", help="start per-bridge dnsmasq DHCP/DNS")
    p.add_argument("bridge")
    p.add_argument("gateway")
    p.add_argument("dhcp_start")
    p.add_argument("dhcp_end")
    p.add_argument(
        "--no-router",
        action="store_true",
        help="isolated bridge: send no router and no DNS option (lab bridges only)",
    )
    p.add_argument(
        "--dhcp-host",
        action="append",
        default=[],
        help="static DHCP reservation (<mac>,<ipv4>)",
    )

    p = sub.add_parser("dnsmasq-stop", help="stop per-bridge dnsmasq DHCP/DNS")
    p.add_argument("bridge")

    sub.add_parser("dnsmasq-layout-version", help="report the protected DHCP layout version")

    p = sub.add_parser(
        "link-set-name-in-netns",
        help="nsenter -t <pid> -n ip link set <oldname> name <newname>",
    )
    p.add_argument("pid")
    p.add_argument("oldname")
    p.add_argument("newname")

    p = sub.add_parser(
        "addr-add-in-netns",
        help="nsenter -t <pid> -n ip addr add <cidr> dev <iface>",
    )
    p.add_argument("pid")
    p.add_argument("iface")
    p.add_argument("cidr")

    p = sub.add_parser(
        "addr-up-in-netns",
        help="nsenter -t <pid> -n ip link set <iface> up",
    )
    p.add_argument("pid")
    p.add_argument("iface")

    p = sub.add_parser(
        "read-iface-mac",
        help="print the MAC from nsenter -t <pid> -n ip -j link show dev <iface>",
    )
    p.add_argument("pid")
    p.add_argument("iface")

    p = sub.add_parser(
        "list-ipv4-addrs",
        help="print every host IPv4 address as '<iface> <cidr>' lines",
    )
    p = sub.add_parser(
        "oob-netns-setup",
        help="create the bridge, veth and namespace of one node's isolated management NIC",
    )
    p.add_argument("ns")
    p.add_argument("bridge")
    p.add_argument("host_veth")
    p.add_argument("peer_veth")
    p.add_argument("watch_pid")
    p.add_argument("--host-cidr", default=None)
    p.add_argument("--dhcp-client", action="store_true")
    p.add_argument("--dhcp-target", default=None)

    p = sub.add_parser(
        "oob-netns-cleanup",
        help="remove one node's isolated management NIC and stop its DHCP client daemon",
    )
    p.add_argument("ns")
    p.add_argument("bridge")
    p.add_argument("host_veth")


    p = sub.add_parser(
        "console-proxy-start",
        help=(
            "spawn nova-ve-console-proxy.py into the netns of <pid> (Docker), "
            "for a dynamips loopback console, for a QEMU node through its "
            "bridge, or from the host end of a node's management segment "
            "(--netns); prints the spawned proxy PID"
        ),
    )
    p.add_argument("pid")
    p.add_argument("listen_port")
    p.add_argument("target_port")
    p.add_argument("--proto", default="tcp", choices=("tcp", "udp"))
    p.add_argument("--target-ip")
    p.add_argument("--bind-bridge")
    p.add_argument("--watch-pid")
    p.add_argument("--log-id")
    p.add_argument("--netns")
    p.add_argument("--lease-mode", action="store_true")

    p = sub.add_parser(
        "console-proxy-stop",
        help="kill a previously-spawned console proxy by pid (idempotent)",
    )
    p.add_argument("pid")

    p = sub.add_parser(
        "qemu-process-signal",
        help="signal a registry-authorized QEMU process group",
    )
    p.add_argument("pid")
    p.add_argument("signal", choices=("term", "kill"))
    p.add_argument("lab_id", nargs="?")
    p.add_argument("node_id", nargs="?")

    sub.add_parser("overlay-version", help="report the supported overlay layout")

    p = sub.add_parser("overlay-fence", help="record the newest desired revision of a network")
    for name in ("bridge", "vni", "owner"):
        p.add_argument(name)
    p.add_argument("--revision", required=True)
    p.add_argument("--state", required=True, choices=OVERLAY_STATES)
    p.add_argument("--service", default="none", choices=OVERLAY_SERVICES)
    p.add_argument("--mtu", default=None)
    p.add_argument("--digest", default="")

    for verb, text in (
        ("overlay-ensure", "converge a bridge, its guard, VXLAN device and peers"),
        ("overlay-status", "compare the host with a desired overlay (read-only)"),
    ):
        p = sub.add_parser(verb, help=text)
        for name in ("bridge", "vni", "owner", "mtu", "underlay_iface", "local_ip"):
            p.add_argument(name)
        p.add_argument("--peer", action="append", default=[], help="peer IPv4 (repeatable)")
        p.add_argument("--revision", required=True)
        p.add_argument("--service", default="none", choices=OVERLAY_SERVICES)
        for name in ("--address", "--gateway", "--cidr", "--egress"):
            p.add_argument(name, default=None)

    p = sub.add_parser("overlay-remove", help="detach this host from a network (idempotent)")
    for name in ("bridge", "vni", "owner"):
        p.add_argument(name)
    p.add_argument("--revision", required=True)
    p.add_argument(
        "--delete-bridge", action="store_true", help="also delete the owned bridge once it has no ports"
    )

    p = sub.add_parser("link-mtu-in-netns", help="set a container interface MTU")
    for name in ("pid", "iface", "mtu"):
        p.add_argument(name)

    p = sub.add_parser("link-mac-in-netns", help="set a container interface MAC address")
    for name in ("pid", "iface", "mac"):
        p.add_argument(name)

    sub.add_parser("link-shape-version", help="report the supported link shaping layout")

    p = sub.add_parser(
        "tap-shape-set",
        help=(
            "set basic and advanced netem options on a node TAP, or remove "
            "the owned qdisc for an inactive profile; prints the readback as JSON"
        ),
    )
    p.add_argument("tap")
    for name in ("--delay-ms", "--jitter-ms", "--loss-pct", "--bandwidth-kbps"):
        p.add_argument(name, required=True)
    p.add_argument("--advanced-json")

    p = sub.add_parser("tap-shape-show", help="print the effective shaping of a node TAP as JSON")
    p.add_argument("tap")

    # #436: service verbs on a cross-host bridge must name the current revision.
    for verb in ("bridge-addr-add", "nat-apply", "forward-apply", "dnsmasq-start"):
        sub.choices[verb].add_argument("--revision", default=None)

    return parser


def main(argv: Sequence[str] | None = None) -> int:
    # #334: what the helper creates must not depend on who invoked it. A
    # tight umask would lock the backend out of the dnsmasq leases it only
    # reads; a loose one would open the dnsmasq tree to everyone.
    os.umask(0o022)
    parser = build_parser()
    # argparse exits 2 on parse failure (unknown verb, missing args); we
    # let that propagate.  We use exit code 3 only if an unknown verb
    # somehow makes it past argparse — defensive.
    try:
        args = parser.parse_args(argv)
    except SystemExit as exc:
        # argparse already wrote a message; re-raise to honour its code.
        return int(exc.code) if isinstance(exc.code, int) else 2
    handler = VERB_TABLE.get(args.verb)
    if handler is None:
        print(f"unknown verb: {args.verb}", file=sys.stderr)
        return 3
    try:
        return handler(args)
    except _ValidationError as exc:
        print(f"argument failed validation: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
