# Copyright (c) 2026 Fahad Yousuf <fahadysf@gmail.com>
# SPDX-License-Identifier: Apache-2.0
"""Node runtime adapter for QEMU and Docker labs.

US-301 — pcie-root-port slot policy
------------------------------------
QEMU PCI hot-plug requires pre-allocated ``pcie-root-port`` chassis on q35.
At VM start we pre-allocate ``template.capabilities.max_nics`` root ports.
Slot 0 is reserved on q35 (the root complex itself); the first usable slot
is ``1``. Initial NICs declared at boot occupy ``rp0..rp{N-1}`` in
``interface_index`` order. Hot-add (US-303) scans for free slots starting
from ``rp{max_nics-1}`` downward so additions never collide with the
boot-time positional layout. Hot-remove (US-304) frees the matching slot.

Machine-type discrimination:
- ``node.machine_override`` (set by ``scripts/migrate_runtime_network.py``
  on pre-Wave-7 QEMU nodes) wins if present.
- Otherwise the launcher reads ``template.capabilities.machine`` (default
  ``q35`` for new templates, ``pc`` for legacy YAMLs that omit the field
  via inferred defaults).
- Templates with ``capabilities.machine='pc' AND hotplug=true`` are
  rejected at template-load time (template_service._validate_capabilities).
"""

import asyncio
import base64
import contextvars
import hashlib
import ipaddress
import json
import logging
import math
import os
import posixpath
import re
import shlex
import shutil
import signal
import socket
import stat
import subprocess
import sys
import threading
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Any, BinaryIO, Callable, Coroutine, Iterator, Optional

import psutil

from app.services.lab_paths import (
    FOLDER_DELETIONS,
    find_runtime_lab_path,
    iter_lab_json_files,
    lab_identity,
    publish_runtime_event,
    read_canonical_lab,
    runtime_lab_paths,
)
from app.config import get_settings
from app.services import host_net, qemu_versions, runtime_pids
from app.services.console_recording import RECORDINGS_FOLDER
from app.services.runtime_mutex import RuntimeMutexContention, runtime_mutex
from app.services.mac_address import is_unicast_mac
from app.services.cloud_inventory_service import bridge_dhcp_enabled
from app.services.shared_network_service import bridge_identity, is_member


_DOCKER_RESTART_POLICIES = {"no", "on-failure", "unless-stopped", "always"}

# US-287: truthy spellings accepted for the docker node ``mgmt_access``
# extras flag (opt-in per-lab management attachment, ``mgmt0``).
_MGMT_ACCESS_TRUTHY = {"1", "true", "yes", "on"}
# ``mgmt0`` host octets handed to nodes start at 2 (``.1`` is the gateway).
_MGMT_FIRST_OCTET = 2
_MGMT_OCTET_COUNT = 250
_HEARTBEAT_INTERVAL_S: float = 5.0
_TRANSITION_SUPPRESS_S: float = 30.0

# #468: last-polled per-node usage, written by the background metrics
# poller (one cycle at a time) and served read-only to API requests, so
# the hot path never touches psutil. Values are whole dicts, replaced
# atomically per key; readers can never see a torn sample.
_METRICS_CACHE: dict[tuple[str, int], dict[str, Any]] = {}
# psutil keeps the cpu_percent baseline on the Process object itself, so
# the sampler must reuse one instance per pid — a fresh object's first
# cpu_percent call is a baseline (0.0) with nothing to diff against,
# which is exactly why request-time sampling always reported 0% CPU.
_METRICS_PROCESSES: dict[int, psutil.Process] = {}
# A cached sample older than this is ignored and requests fall back to a
# live point-in-time read (cpu stays 0 there; the poller fills it in).
# The poll interval is capped at 60s in settings, so two missed cycles
# still land inside the window.
_METRICS_CACHE_TTL_S: float = 120.0


def _allocated_file_bytes(info: os.stat_result) -> int:
    """Actual on-disk allocated bytes for a regular file (matches ``du``)."""
    blocks = getattr(info, "st_blocks", None)
    return int(blocks) * 512 if blocks is not None else int(info.st_size)


def _dir_tree_bytes(path: Path) -> int:
    """Total allocated disk bytes of regular files under *path* (#477, #521).

    Uses ``st_blocks * 512`` so sparse files (overlays, flash/NVRAM) report
    actual allocated storage rather than apparent virtual size. Symlinks are
    never followed and hardlinks are deduplicated by ``(st_dev, st_ino)``.
    Files that vanish mid-walk are skipped.
    """
    total = 0
    try:
        if path.is_symlink():
            return 0
    except OSError:
        return 0
    seen: set[tuple[int, int]] = set()
    for root, dirs, files in os.walk(path, followlinks=False):
        dirs[:] = [d for d in dirs if not os.path.islink(os.path.join(root, d))]
        for name in files:
            try:
                info = os.lstat(os.path.join(root, name))
            except OSError:
                continue
            if stat.S_ISREG(info.st_mode) and (info.st_dev, info.st_ino) not in seen:
                seen.add((info.st_dev, info.st_ino))
                total += _allocated_file_bytes(info)
    return total

_logger = logging.getLogger("nova-ve.heartbeat")
_discovery_logger = logging.getLogger("nova-ve.discovery")


def iter_qemu_media_candidates(
    images_dir: Path, image_name: str, *, iso: bool = False,
) -> Iterator[Path]:
    if not image_name:
        return
    filename, pattern = ("cdrom.iso", "*.iso") if iso else ("hda.qcow2", "*.qcow2")
    directory = images_dir / "qemu" / image_name
    path = directory / filename
    if path.exists():
        yield path
    if directory.exists():
        yield from sorted(directory.glob(pattern))


def _resolve_qemu_media(images_dir: Path, image_name: str, *, iso: bool = False) -> Path | None:
    return next(iter_qemu_media_candidates(images_dir, image_name, iso=iso), None)


def _node_extras(node: dict[str, Any]) -> dict[str, Any]:
    extras = node.get("extras")
    return dict(extras) if isinstance(extras, dict) else {}


def _extra_str(extras: dict[str, Any], key: str, default: str = "") -> str:
    value = extras.get(key, default)
    return "" if value is None else str(value).strip()


def _extra_int(
    extras: dict[str, Any],
    key: str,
    default: int,
    *,
    min_value: int | None = None,
    max_value: int | None = None,
) -> int:
    value = extras.get(key, default)
    try:
        parsed = int(str(value).strip())
    except (TypeError, ValueError):
        return default
    if min_value is not None and parsed < min_value:
        return default
    if max_value is not None and parsed > max_value:
        return default
    return parsed


def _extra_bool(extras: dict[str, Any], key: str, default: bool = False) -> bool:
    value = extras.get(key, default)
    if isinstance(value, bool):
        return value
    return str(value).strip().lower() in {"1", "true", "yes", "on"}


_DOCKER_VOLUME_LAB_LABEL = "nova-ve.lab"
_DOCKER_VOLUME_NODE_LABEL = "nova-ve.node"
_DOCKER_VOLUME_PATH_LABEL = "nova-ve.path"
# The path goes into a comma-separated ``--mount`` value, so keep it plain.
_DOCKER_PERSIST_PATH = re.compile(r"/[A-Za-z0-9._+/-]*")


def _docker_persist_paths(extras: dict[str, Any]) -> list[str]:
    """Container paths a docker node keeps across stop and start (#551).

    ``persist_paths`` is one absolute path per line, or a list of them.
    """
    raw = extras.get("persist_paths")
    if raw is None:
        return []
    if isinstance(raw, str):
        entries = raw.splitlines()
    elif isinstance(raw, list) and all(isinstance(entry, str) for entry in raw):
        entries = raw
    else:
        raise NodeRuntimeError("extras.persist_paths must be a string or list of strings")
    paths: list[str] = []
    for entry in entries:
        text = entry.strip()
        if not text:
            continue
        path = posixpath.normpath(text)
        if (
            _DOCKER_PERSIST_PATH.fullmatch(text) is None
            or ".." in text.split("/")
            or path == "/"
            or path.startswith("//")
        ):
            raise NodeRuntimeError(
                f"Invalid persist_paths entry {text!r}: use an absolute container path below /."
            )
        if path not in paths:
            paths.append(path)
    return paths


def _docker_volume_name(lab_id: str, node_id: int, path: str) -> str:
    """A volume name that is stable for one path of one node.

    Unlike the container name it carries the whole lab id, so two labs can
    never share a volume. An id with characters Docker does not take in a
    name is told apart by a hash of the id as written.
    """
    safe_lab_id = re.sub(r"[^A-Za-z0-9_.-]", "_", lab_id)
    if safe_lab_id != lab_id:
        safe_lab_id += "-" + hashlib.sha256(lab_id.encode()).hexdigest()[:8]
    digest = hashlib.sha256(path.encode()).hexdigest()[:12]
    return f"nova-ve-{safe_lab_id}-{node_id}-{digest}"


def _mgmt_access_enabled(node: dict[str, Any]) -> bool:
    """Whether a node opted into the per-lab OOB management NIC."""
    extras = _node_extras(node)
    return _extra_str(extras, "mgmt_access").strip().lower() in _MGMT_ACCESS_TRUTHY


def _mgmt_host_octet(node_id: int) -> int:
    """A node's preferred mgmt host octet: its number, folded into 2..251."""
    return _MGMT_FIRST_OCTET + (max(int(node_id), 1) - 1) % _MGMT_OCTET_COUNT
_PLATFORM_DESKTOP_IMAGES = {
    "nova-ve/browser": "browser",
    "nova-ve/desktop": "desktop",
    "nova-ve-lab/nova-ve_browser": "browser",
    "nova-ve-lab/nova-ve_desktop": "desktop",
    "ghcr.io/fahadysf/nova-ve-browser": "browser",
    "ghcr.io/fahadysf/nova-ve-desktop": "desktop",
}


def _platform_desktop_kind(node: dict[str, Any]) -> str | None:
    image = str(node.get("image") or "").split("@", 1)[0]
    prefix, sep, name = image.rpartition("/")
    return _PLATFORM_DESKTOP_IMAGES.get(f"{prefix}{sep}{name.split(':', 1)[0]}")


def _qemu_accel() -> str:
    """Host acceleration selector: kvm when /dev/kvm exists, else tcg."""
    return "kvm" if Path("/dev/kvm").exists() else "tcg"


# Console port ranges (#276): settings key plus the documented default, per
# protocol. "serial" and any other non-graphical mode share the telnet range
# — they all expose a telnet server on the serial line.
_CONSOLE_PORT_RANGE_SETTINGS: dict[str, tuple[str, int, int]] = {
    "telnet": ("CONSOLE_PORT_RANGE_TELNET", 15000, 20000),
    "vnc": ("CONSOLE_PORT_RANGE_VNC", 25000, 30000),
    "rdp": ("CONSOLE_PORT_RANGE_RDP", 35000, 40000),
    "ssh": ("CONSOLE_PORT_RANGE_SSH", 20001, 24999),
    "http": ("CONSOLE_PORT_RANGE_HTTP", 30001, 34999),
    "https": ("CONSOLE_PORT_RANGE_HTTP", 30001, 34999),
}

_DEFAULT_CONSOLE_FORWARD_PORTS: dict[str, int] = {
    "rdp": 3389,
    "ssh": 22,
    "http": 80,
    "https": 443,
}


def _range_from_setting(key: str, default_lo: int, default_hi: int) -> tuple[int, int]:
    raw = str(getattr(get_settings(), key, "") or "").strip()
    try:
        lo_text, hi_text = raw.split("-", 1)
        lo, hi = int(lo_text), int(hi_text)
        if 1 <= lo <= hi <= 65535:
            return lo, hi
    except ValueError:
        pass
    return default_lo, default_hi


def _console_port_range(console_mode: str) -> tuple[int, int]:
    """Public host-port range for a console mode (#276), as (lo, hi)."""
    key, default_lo, default_hi = _CONSOLE_PORT_RANGE_SETTINGS.get(
        console_mode, _CONSOLE_PORT_RANGE_SETTINGS["telnet"]
    )
    return _range_from_setting(key, default_lo, default_hi)


def _port_forward_range() -> tuple[int, int]:
    return _range_from_setting("PORT_FORWARD_RANGE", 40001, 45000)


def _parse_qemu_major_version(qemu_binary: str, qemu_version: str = "") -> int | None:
    version_text = str(qemu_version or "").strip()
    if not version_text:
        version_text = qemu_versions._cached_binary_version(qemu_binary)
    if not version_text or version_text == "unknown":
        return None
    head = version_text.split(".", 1)[0]
    return int(head) if head.isdigit() else None


def _parse_qemu_tokens(tokens: list[str]) -> list[tuple[str, list[str]]]:
    """Group a QEMU argv list into [(flag, [value_tokens...]), ...].

    Tokens starting with '-' are flags; following non-flag tokens are their
    values. Multiple occurrences of the same flag are kept as separate entries.
    Leading non-flag tokens (e.g. the binary path) are represented as (token, []).
    """
    groups: list[tuple[str, list[str]]] = []
    current_flag: str | None = None
    current_vals: list[str] = []
    for tok in tokens:
        if tok.startswith("-"):
            if current_flag is not None:
                groups.append((current_flag, current_vals))
            current_flag = tok
            current_vals = []
        else:
            if current_flag is None:
                groups.append((tok, []))
            else:
                current_vals.append(tok)
    if current_flag is not None:
        groups.append((current_flag, current_vals))
    return groups


def _merge_qemu_args(base_cmd: list[str], extra_str: str) -> list[str]:
    """Merge user extra_str into base_cmd with flag-level override semantics.

    If the user supplies any instance of flag F, ALL default instances of F
    are removed and replaced by the user's instance(s). Flags not present in
    extra_str pass through unchanged.
    """
    if not extra_str:
        return base_cmd
    extra_tokens = shlex.split(extra_str)
    base_groups = _parse_qemu_tokens(base_cmd)
    extra_groups = _parse_qemu_tokens(extra_tokens)
    override_flags = {flag for flag, _ in extra_groups if flag.startswith("-")}
    merged = [g for g in base_groups if g[0] not in override_flags]
    merged.extend(extra_groups)
    result: list[str] = []
    for flag, vals in merged:
        result.append(flag)
        result.extend(vals)
    return result



# Set while this process executes a request as the owning compute host (#436),
# so cluster routing never forwards a host's own work again.
_LOCAL_EXECUTION: contextvars.ContextVar[bool] = contextvars.ContextVar(
    "nova_ve_local_execution", default=False
)


@contextmanager
def local_execution() -> Iterator[None]:
    token = _LOCAL_EXECUTION.set(True)
    try:
        yield
    finally:
        _LOCAL_EXECUTION.reset(token)


class NodeRuntimeError(Exception):
    pass


def _option_value(tokens: list[str], *names: str) -> str | None:
    value = None
    for index, token in enumerate(tokens):
        for name in names:
            if token == name and index + 1 < len(tokens):
                value = tokens[index + 1]
            elif token.startswith(name + "="):
                value = token.split("=", 1)[1]
    return value


def _quota_cpu(value: Any, *, default: Any = 1) -> int | float:
    raw = str(default if value is None else value).strip()
    first = raw.split(",", 1)[0]
    if first.startswith("cpus="):
        first = first.split("=", 1)[1]
    try:
        parsed = float(first)
    except (TypeError, ValueError) as exc:
        raise NodeRuntimeError(f"Invalid CPU allocation: {raw}") from exc
    if not math.isfinite(parsed) or parsed <= 0:
        raise NodeRuntimeError(f"Invalid CPU allocation: {raw}")
    return int(parsed) if parsed.is_integer() else parsed


def _qemu_smp_cpus(value: Any, *, default: Any = 1) -> int | float:
    if value is None:
        return _quota_cpu(default)
    fields = str(value).strip().split(",")
    options = dict(
        field.split("=", 1) for field in fields[1 if "=" not in fields[0] else 0:] if "=" in field
    )
    if "=" not in fields[0]:
        return _quota_cpu(fields[0])
    if "cpus" in options:
        return _quota_cpu(options["cpus"])
    if "maxcpus" in options:
        return _quota_cpu(options["maxcpus"])
    topology = 1
    for name in ("sockets", "dies", "clusters", "cores", "threads"):
        if name in options:
            topology *= _quota_cpu(options[name])
    return topology


def _quota_ram_mb(value: Any, *, default: Any = 1024, bare_bytes: bool = False) -> int:
    raw = str(default if value is None else value).strip().lower().split(",", 1)[0]
    if raw.startswith("size="):
        raw = raw.split("=", 1)[1]
    match = re.fullmatch(r"(\d+(?:\.\d+)?)([kmgtp]?)(?:i?b)?", raw)
    if match is None:
        raise NodeRuntimeError(f"Invalid RAM allocation: {raw}")
    number = float(match.group(1))
    if not math.isfinite(number) or number <= 0:
        raise NodeRuntimeError(f"Invalid RAM allocation: {raw}")
    unit = match.group(2)
    if not unit and (bare_bytes or raw.endswith("b")):
        factor = 1 / (1024 * 1024)
    else:
        factor = 1024 ** ("kmgtp".index(unit) - 1) if unit else 1
    return max(1, math.ceil(number * factor))


def _command_quota_cpu(command: list[str], node: dict[str, Any], *, docker: bool = False) -> int | float:
    if docker:
        return _quota_cpu(_option_value(command, "--cpus"), default=node.get("cpu", 1))
    return _qemu_smp_cpus(_option_value(command, "-smp"), default=node.get("cpu", 1))


def _command_quota_ram(command: list[str], node: dict[str, Any], *, docker: bool = False) -> int:
    names = ("--memory", "-m") if docker else ("-m",)
    value = _option_value(command, *names)
    return _quota_ram_mb(
        value,
        default=node.get("ram", 1024),
        bare_bytes=docker and value is not None,
    )


class NodeRuntimeQMPTimeout(NodeRuntimeError):
    """US-303 codex iter1 HIGH-1: raised when a QMP transport-level
    error or socket timeout is observed while sending a command.

    Subclass of :class:`NodeRuntimeError` so existing
    ``except NodeRuntimeError`` clauses still catch it. The distinct
    subclass lets the rollback dispatcher in
    ``_attach_qemu_interface_locked`` recognise the "may have succeeded
    in QEMU" case and run the FULL rollback chain (both ``device_del``
    AND ``netdev_del``) regardless of which step the timeout fired on,
    because after a transport-level failure we cannot tell whether QEMU
    applied the command.
    """

    pass


def _default_qmp_client(socket_path: str, command: str) -> dict:
    """Connect to a QEMU QMP socket, send `command`, and return the parsed response.

    Performs a minimal QMP handshake (read greeting, send qmp_capabilities, send command).
    Raises FileNotFoundError or OSError when the socket is missing/unreachable.
    """
    return _qmp_send_with_args(socket_path, command, None)


def _qmp_send_with_args(
    socket_path: str, command: str, arguments: dict[str, Any] | None
) -> dict:
    """Connect to a QEMU QMP socket, send `command` with optional `arguments`,
    return the parsed response.

    Used by US-303 hot-add (which needs ``netdev_add`` / ``device_add``
    arguments) and as the implementation backing the bare-2-arg
    :func:`_default_qmp_client` for the simple ``query-rx-filter`` /
    ``query-pci`` path.
    """
    if not Path(socket_path).exists():
        raise FileNotFoundError(f"qmp socket not found: {socket_path}")

    sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    sock.settimeout(2.0)
    try:
        sock.connect(socket_path)
        buffer = b""

        def _read_line() -> dict:
            nonlocal buffer
            while b"\n" not in buffer:
                chunk = sock.recv(4096)
                if not chunk:
                    raise OSError("qmp socket closed during read")
                buffer += chunk
            line, _, buffer = buffer.partition(b"\n")
            return json.loads(line.decode("utf-8"))

        # Greeting (QMP banner)
        _read_line()
        sock.sendall(json.dumps({"execute": "qmp_capabilities"}).encode("utf-8") + b"\n")
        _read_line()
        payload: dict[str, Any] = {"execute": command}
        if arguments:
            payload["arguments"] = arguments
        sock.sendall(json.dumps(payload).encode("utf-8") + b"\n")
        response = _read_line()
        return response if isinstance(response, dict) else {}
    finally:
        try:
            sock.close()
        except OSError:
            pass


def _default_docker_inspect(docker_binary: str, docker_host: str, container_name: str) -> dict:
    result = subprocess.run(
        [
            docker_binary,
            "--host",
            docker_host,
            "inspect",
            container_name,
            "--format",
            "{{json .NetworkSettings}}",
        ],
        capture_output=True,
        text=True,
    )
    if result.returncode != 0:
        raise NodeRuntimeError(result.stderr.strip() or "docker inspect failed")
    return json.loads(result.stdout.strip() or "{}")




# Upper bound on one node-liveness probe in the discovery divergence check.
_DIVERGENCE_LIVENESS_TIMEOUT_SECONDS = 10.0


def _link_node_endpoint(link: Any) -> tuple[int, int, int] | None:
    """``(node_id, interface_index, network_id)`` for a node-to-network link.

    Either end may be the node, depending on the direction the link was
    drawn. Returns None for anything else (e.g. network-to-network).
    """
    if not isinstance(link, dict):
        return None
    ends = [e for e in (link.get("from"), link.get("to")) if isinstance(e, dict)]
    node = next((e for e in ends if e.get("node_id") is not None), None)
    network = next((e for e in ends if e.get("network_id") is not None), None)
    if node is None or network is None or node.get("interface_index") is None:
        return None
    try:
        return (
            int(node["node_id"]),
            int(node["interface_index"]),
            int(network["network_id"]),
        )
    except (TypeError, ValueError):
        return None

def _bridge_only_network(network: Any) -> bool:
    """True when a network needs nothing on the host but its own bridge.

    That is a plain lab bridge: an implicit node-to-node network, or an
    explicit one (including a promoted implicit network) that runs no DHCP,
    is not a host-owned Bridge-Cloud and does not share a bridge across labs.
    """
    if not isinstance(network, dict):
        return False
    if str(network.get("type") or "linux_bridge") != "linux_bridge":
        return False
    runtime = network.get("runtime") or {}
    if isinstance(runtime, dict) and runtime.get("driver") not in (None, "linux_bridge"):
        return False
    if network.get("shared") is True or is_member(network):
        return False
    return not bridge_dhcp_enabled(network)

class NodeRuntimeService:
    _registry: dict[str, dict[str, Any]] = {}
    _observed_inactive: set[str] = set()
    _reserved_console_ports: set[tuple[str, int]] = set()
    _console_port_scope = threading.local()
    _loaded = False
    _lock = threading.Lock()
    _runtime_loop: asyncio.AbstractEventLoop | None = None
    # Maps (lab_id, node_id) -> monotonic timestamp of last deliberate start/stop.
    # Heartbeat skips reconciliation for entries younger than _TRANSITION_SUPPRESS_S.
    _transition_timestamps: dict[tuple[str, int], float] = {}
    # Per-lab discovery generation counter (US-403 MEDIUM-3 gen-token fix).
    # Incremented at the start of each _discover_lab call so every emitted
    # link_divergent / link_divergence_cleared event carries the generation that produced
    # it.  lab_topology snapshots include the current value so the frontend can
    # reject events from older generations (gen <= topology_generation is stale).
    _discovery_generation: dict[str, int] = {}
    # Link ids each lab's last discovery cycle reported divergent, so the next
    # cycle can publish ``link_divergence_cleared`` for links that recovered.
    _divergent_links: dict[str, set[str]] = {}
    def __init__(self) -> None:
        self.settings = get_settings()
        self.runtime_dir = self.settings.TMP_DIR / "node-runtime"
        self.runtime_dir.mkdir(parents=True, exist_ok=True)
        # Dependency-injectable hooks so tests can monkey-patch QMP/docker IO.
        self._qmp_client: Callable[[str, str], dict] = _default_qmp_client
        self._docker_inspect: Callable[[str, str, str], dict] = _default_docker_inspect
        # US-205b: read MAC from inside the container's netns via the privileged
        # helper.  After US-207 containers run with ``--network=none`` so
        # ``docker inspect .NetworkSettings.Networks`` is empty; sysfs is the
        # only source of truth for the live MAC.
        self._read_iface_mac: Callable[[int, str], str] = host_net.read_iface_mac
        self._load_registry()

    @classmethod
    def reset_registry(cls) -> None:
        with cls._lock:
            cls._registry.clear()
            cls._observed_inactive.clear()
            cls._loaded = False
        cls._transition_timestamps.clear()
        cls._discovery_generation.clear()
        cls._divergent_links.clear()

    @classmethod
    def reset_metrics_cache(cls) -> None:
        """Clear the #468 last-polled usage cache (tests, backend resets)."""
        _METRICS_CACHE.clear()
        _METRICS_PROCESSES.clear()

    @classmethod
    def get_discovery_generation(cls, lab_id: str) -> int:
        """Return the current discovery generation for *lab_id*.

        Used by the WS reconnect handler (``ws.py``) to include the generation
        in ``lab_topology`` snapshots so the frontend can reject
        ``link_divergent`` / ``link_divergence_cleared`` events from older cycles.
        """
        return cls._discovery_generation.get(lab_id, 0)

    @classmethod
    def _record_transition(cls, lab_id: str, node_id: int) -> None:
        """Mark that a deliberate start/stop just happened; suppresses heartbeat reconcile."""
        cls._transition_timestamps[(lab_id, node_id)] = time.monotonic()

    @classmethod
    def _is_suppressed(cls, lab_id: str, node_id: int) -> bool:
        """Return True if the node is within the post-transition suppression window."""
        ts = cls._transition_timestamps.get((lab_id, node_id))
        if ts is None:
            return False
        return (time.monotonic() - ts) < _TRANSITION_SUPPRESS_S

    @staticmethod
    @contextmanager
    def _node_lifecycle_lock(lab_id: str, node_id: int):
        try:
            with runtime_mutex.acquire_node_sync(lab_id, node_id, timeout=0):
                yield
        except RuntimeMutexContention as exc:
            raise NodeRuntimeError("A node operation is in progress. Retry the request.") from exc

    # -- cluster routing (#436) ----------------------------------------

    @staticmethod
    def _cluster():
        """The controller's cluster mirror, or ``None`` while executing as a host."""
        if _LOCAL_EXECUTION.get():
            return None
        from app.services.cluster.registry import cluster_registry

        return cluster_registry

    def remote_placement(self, lab_id: str, node_id: int) -> dict[str, Any] | None:
        """Set when another compute host owns the node's runtime or disks."""
        cluster = self._cluster()
        return cluster.remote(lab_id, node_id) if cluster else None

    def _routed(self, lab_data: dict[str, Any], node_id: int) -> dict[str, Any] | None:
        """:meth:`remote_placement`, refusing to guess before state is loaded."""
        cluster = self._cluster()
        if cluster is None:
            return None
        node = (lab_data.get("nodes") or {}).get(str(node_id)) or {}
        if node.get("assigned_host_id") and not cluster.loaded:
            raise NodeRuntimeError("Cluster state is not loaded yet. Retry the request.")
        return cluster.remote(self._lab_id(lab_data), node_id)

    @staticmethod
    @contextmanager
    def _cluster_errors() -> Iterator[None]:
        from app.services.cluster.protocol import ClusterError

        try:
            yield
        except ClusterError as exc:
            raise NodeRuntimeError(exc.message) from exc

    def _note_local_change(self, lab_id: str, node_id: int, *, wiped: bool) -> None:
        """Release a cluster reservation on this host as soon as it is confirmed."""
        cluster = self._cluster()
        if cluster is None or cluster.local_id is None:
            return
        entry = cluster.get(lab_id, node_id)
        if entry is None or cluster.target(entry) != cluster.local_id:
            return
        changes: dict[str, Any] = {
            "state": "stopped", "networks": [], "revision": int(entry["revision"]) + 1,
        }
        if wiped:
            changes["data_host_id"] = None
        cluster.update((lab_id, int(node_id)), **changes)

    def start_node(
        self, lab_data: dict[str, Any], node_id: int, *, quota: Any | None = None,
    ) -> dict[str, Any]:
        lab_id = self._lab_id(lab_data)
        if self._routed(lab_data, node_id) is not None:
            raise NodeRuntimeError(
                "This node belongs to another compute host; start it through cluster placement."
            )
        with self._node_lifecycle_lock(lab_id, node_id), self._reserve_console_ports():
            return self._start_node(lab_data, lab_id, node_id, quota=quota)

    @contextmanager
    def _reserve_console_ports(self):
        """Keep first-free choices reserved until this synchronous launch exits."""
        if getattr(self._console_port_scope, "ports", None) is not None:
            yield
            return
        ports: set[tuple[str, int]] = set()
        self._console_port_scope.ports = ports
        try:
            yield
        finally:
            with self._lock:
                self._reserved_console_ports.difference_update(ports)
            del self._console_port_scope.ports

    def _start_node(
        self, lab_data: dict[str, Any], lab_id: str, node_id: int, *, quota: Any | None = None,
    ) -> dict[str, Any]:
        node = self._node_data(lab_data, node_id)
        key = self._key(lab_id, node_id)
        saved = self._runtime_record(lab_id, node_id, include_stopped=True, require_valid=True)
        if saved and saved.get("lab_cleanup_pending"):
            raise NodeRuntimeError("Retry the pending lab deletion before starting this node.")
        if saved and saved.get("iol_start_incomplete"):
            raise NodeRuntimeError(
                "A previous IOL launch did not complete and its process identity is retained. "
                "Stop the node to confirm cleanup before retrying."
            )
        if (
            node.get("type") in ("iol", "iou")
            and saved
            and saved.get("kind") == "iol"
            and saved.get("work_dir") is not None
        ):
            self._reconcile_iol_runtime_source(self._work_dir(lab_id, node_id), saved)
        runtime = self._runtime_record(lab_id, node_id, require_valid=True)
        if not runtime and node.get("type") == "docker":
            runtime = self._reconcile_docker_node_runtime(lab_data, node)
        if runtime:
            return runtime
        if node.get("type") in ("iol", "iou"):
            self._ensure_iol_durable_source_stopped(self._work_dir(lab_id, node_id))

        quota_cpu, quota_ram = self.node_quota_resources(node, quota=quota)
        if quota is not None:
            self._enforce_node_quota(quota, quota_cpu, quota_ram)

        # Sandbox mode (#253): nodes are createable/editable data but never
        # launch — fail with a clear, typed message instead of leaking the
        # first missing host dependency (sudo/qemu/docker CLI).
        if host_net.sandbox_mode():
            raise NodeRuntimeError(
                "Sandbox mode: node processes are not started in the UI sandbox "
                "(no hypervisor/docker runtime available). The node remains on "
                "the canvas as stopped."
            )

        iol_record = None
        mgmt_enabled, mgmt_pos, mgmt_idx = self._resolve_mgmt_nic_config(node)
        node_type = node.get("type")
        if node_type in ("qemu", "docker") and mgmt_enabled:
            mgmt_cfg = self._resolve_mgmt_mode_config(node)
            mgmt_mode = mgmt_cfg["mode"]
            self._validate_mgmt_start_conflicts(lab_data, node, mgmt_idx)
            if mgmt_mode == "dhcp_client":
                from app.services.lab_lock import LabLockTimeout, lab_lock

                lock_name = "mgmt-" + hashlib.sha256(lab_id.encode()).hexdigest()
                try:
                    with lab_lock(lock_name, self.runtime_dir, timeout_s=60, namespace=False):
                        self._check_mgmt_address_available(lab_id, node_id)
                        if node_type == "qemu":
                            runtime = self._start_qemu_node(lab_data, node)
                        else:
                            runtime = self._start_docker_node(lab_data, node)
                        runtime["quota_cpu"] = quota_cpu
                        runtime["quota_ram"] = quota_ram
                        self._record_transition(lab_id, node_id)
                        with self._lock:
                            self._registry[key] = runtime
                            self._observed_inactive.discard(key)
                        self._persist_runtime(runtime)
                        if node_type == "qemu" and runtime.get("mgmt"):
                            try:
                                self._sync_mgmt_dnsmasq_locked(
                                    lab_id,
                                    runtime["mgmt"]["bridge_name"],
                                    runtime["mgmt"]["gateway_cidr"],
                                )
                            except Exception as exc:
                                try:
                                    self._stop_qemu_runtime(runtime)
                                finally:
                                    self._delete_runtime(lab_id, node_id)
                                if isinstance(exc, host_net.HostNetError):
                                    raise NodeRuntimeError(
                                        f"Failed to configure management DHCP: {exc}"
                                    ) from exc
                                raise
                except LabLockTimeout as exc:
                    raise NodeRuntimeError("Timed out waiting for management address allocation") from exc
            else:
                runtime = self._start_qemu_node(lab_data, node)
                runtime["quota_cpu"] = quota_cpu
                runtime["quota_ram"] = quota_ram
                self._record_transition(lab_id, node_id)
                with self._lock:
                    self._registry[key] = runtime
                    self._observed_inactive.discard(key)
                self._persist_runtime(runtime)
        else:
            if node_type == "qemu":
                runtime = self._start_qemu_node(lab_data, node)
            elif node_type == "docker":
                runtime = self._start_docker_node(lab_data, node)
            elif node_type in ("iol", "iou"):
                runtime, iol_record = self._start_iol_node(lab_data, node)
            elif node_type == "dynamips":
                runtime = self._start_dynamips_node(lab_data, node)
            else:
                raise NodeRuntimeError(f"Unsupported node type: {node_type}")

            runtime["quota_cpu"] = quota_cpu
            runtime["quota_ram"] = quota_ram
            self._record_transition(lab_id, node_id)
            with self._lock:
                self._registry[key] = runtime
                self._observed_inactive.discard(key)
            try:
                self._persist_runtime(runtime)
            except Exception:
                if iol_record is not None:
                    if self._rollback_iol_start(iol_record):
                        self._restore_iol_runtime(lab_id, node_id, saved, persisted=True)
                        from app.services.runtime.iol import IolLauncher

                        IolLauncher.discard_owned_work(iol_record)
                    else:
                        self._track_failed_iol_start(runtime)
                raise
            if iol_record is not None:
                from app.services.runtime.iol import IolError, IolLauncher

                work_dir = self._work_dir(lab_id, node_id)
                try:
                    previous_source = IolLauncher.publish_source(work_dir, iol_record)
                except IolError as exc:
                    if self._rollback_iol_start(iol_record):
                        self._restore_iol_runtime(lab_id, node_id, saved, persisted=True)
                        IolLauncher.discard_owned_work(iol_record)
                    raise NodeRuntimeError("Failed to record the IOL launch source.") from exc
                self._cleanup_superseded_iol_work(work_dir, previous_source, iol_record)

        # Cadence: schedule live-MAC reads at t=1s/3s/8s after start. No steady-state poll.
        interfaces = node.get("interfaces") or []
        if interfaces:
            self._schedule_live_mac_cadence(lab_data, lab_id, node_id, interfaces)

        return runtime

    def node_quota_resources(
        self, node: dict[str, Any], *, quota: Any | None = None,
    ) -> tuple[int | float | None, int | None]:
        kind = str(node.get("type") or "")
        extras = _node_extras(node)
        tokens: list[str] = []
        if kind in {"qemu", "docker"}:
            option_name = "qemu_options" if kind == "qemu" else "extra_args"
            try:
                tokens = shlex.split(_extra_str(extras, option_name))
            except ValueError as exc:
                if quota is not None and (quota.cpu_limit != -1 or quota.ram_limit != -1):
                    raise NodeRuntimeError(f"Invalid {option_name}: {exc}") from exc

        template: dict[str, Any] = {}
        if kind == "dynamips":
            template = self._dynamips_template_for_node(node)

        try:
            if kind in {"qemu", "docker"}:
                cpu = _command_quota_cpu(tokens, node, docker=kind == "docker")
            else:
                cpu = _quota_cpu(node.get("cpu", 1))
        except NodeRuntimeError:
            if quota is not None and quota.cpu_limit != -1:
                raise
            cpu = None

        try:
            if kind in {"qemu", "docker"}:
                ram = _command_quota_ram(tokens, node, docker=kind == "docker")
            elif kind == "dynamips":
                from app.services.runtime.dynamips import DynamipsError, DynamipsLauncher

                try:
                    dynamips_ram = DynamipsLauncher.configured_ram_mib(template)
                except DynamipsError as exc:
                    raise NodeRuntimeError(str(exc)) from exc
                ram = _quota_ram_mb(dynamips_ram)
            else:
                node_ram = node.get("ram")
                if kind == "iol" and node_ram is None:
                    node_ram = extras.get("ram", 1024)
                ram = _quota_ram_mb(node_ram)
        except NodeRuntimeError:
            if quota is not None and quota.ram_limit != -1:
                raise
            ram = None
        return cpu, ram

    def _quota_lab_node(self, runtime: dict[str, Any], quota: Any) -> dict[str, Any]:
        filename = quota.lab_files.get(str(runtime.get("lab_id") or ""))
        if not filename:
            return {}
        root = self.settings.LABS_DIR.resolve()
        data = read_canonical_lab(root, root / filename)
        candidate = (data or {}).get("nodes", {}).get(str(runtime.get("node_id")))
        return candidate if isinstance(candidate, dict) else {}

    def _docker_state_quota_resources(
        self, state: dict[str, Any], node: dict[str, Any],
    ) -> tuple[int | float | None, int | None]:
        cpu, ram = self.node_quota_resources(node)
        nano_cpus = state.get("nano_cpus")
        memory_bytes = state.get("memory_bytes")
        if type(nano_cpus) in (int, float):
            cpu = nano_cpus / 1_000_000_000 if nano_cpus > 0 else None
        if type(memory_bytes) is int:
            ram = math.ceil(memory_bytes / (1024 * 1024)) if memory_bytes > 0 else None
        return cpu, ram

    def _runtime_quota_resources(
        self, runtime: dict[str, Any], quota: Any,
    ) -> tuple[int | float | None, int | None]:
        if "quota_cpu" in runtime and "quota_ram" in runtime:
            try:
                cpu = _quota_cpu(runtime["quota_cpu"]) if runtime["quota_cpu"] is not None else None
            except NodeRuntimeError:
                cpu = None
            try:
                ram = _quota_ram_mb(runtime["quota_ram"]) if runtime["quota_ram"] is not None else None
            except NodeRuntimeError:
                ram = None
            return cpu, ram
        node = self._quota_lab_node(runtime, quota)
        if runtime.get("kind") == "docker":
            try:
                state = self.docker_network_state(
                    str(runtime["lab_id"]), int(runtime["node_id"]),
                    container_name=runtime.get("container_name") or None,
                )
            except NodeRuntimeError:
                state = None
            if state is not None:
                return self._docker_state_quota_resources(state, node)
            try:
                cpu = _quota_cpu(runtime["quota_cpu"]) if runtime.get("quota_cpu") is not None else None
            except NodeRuntimeError:
                cpu = None
            try:
                ram = _quota_ram_mb(runtime["quota_ram"]) if runtime.get("quota_ram") is not None else None
            except NodeRuntimeError:
                ram = None
            return cpu, ram
        command = runtime.get("command")
        if not (isinstance(command, list) and all(isinstance(arg, str) for arg in command)):
            command = []
        kind = runtime.get("kind")

        try:
            if "quota_cpu" in runtime:
                cpu = _quota_cpu(runtime["quota_cpu"]) if runtime["quota_cpu"] is not None else None
            elif kind in {"qemu", "docker"}:
                cpu = _command_quota_cpu(command, node, docker=kind == "docker")
            else:
                cpu = _quota_cpu(node.get("cpu", 1))
        except NodeRuntimeError:
            cpu = None

        try:
            if "quota_ram" in runtime:
                ram = _quota_ram_mb(runtime["quota_ram"]) if runtime["quota_ram"] is not None else None
            elif kind in {"qemu", "docker"}:
                ram = _command_quota_ram(command, node, docker=kind == "docker")
            elif kind == "iol":
                ram = _quota_ram_mb(_option_value(command, "-m"), default=node.get("ram", 1024))
            elif kind == "dynamips" and node:
                _, ram = self.node_quota_resources(node)
            else:
                ram = _quota_ram_mb(node.get("ram", 1024))
        except NodeRuntimeError:
            ram = None
        return cpu, ram

    def _quota_runtime_liveness(self, runtime: dict[str, Any]) -> bool | None:
        kind = runtime.get("kind")
        if kind == "dynamips":
            from app.services.runtime.dynamips import DynamipsLauncher

            return DynamipsLauncher.instance().quota_liveness(runtime)
        return self._check_alive_sync(runtime, kind, self.settings, True)

    def _ledger_docker_runtimes(
        self, quota: Any, known_keys: set[str],
    ) -> list[dict[str, Any]]:
        recovered = []
        for entry in runtime_pids.list_entries():
            lab_id = str(entry.get("lab_id") or "")
            node_id = entry.get("node_id")
            pid = entry.get("pid")
            if (
                entry.get("kind") != "docker"
                or quota.lab_owners.get(lab_id) != quota.owner
                or type(node_id) is not int
                or type(pid) is not int
                or pid <= 0
                or self._key(lab_id, node_id) in known_keys
            ):
                continue
            runtime = dict(entry)
            try:
                state = self.docker_network_state(lab_id, node_id)
            except NodeRuntimeError:
                state = None
                identity_unverified = True
            else:
                identity_unverified = state is not None and state.get("pid") != pid
            if state is None and not identity_unverified:
                continue
            if identity_unverified:
                runtime["quota_cpu"] = None
                runtime["quota_ram"] = None
                recovered.append(runtime)
                continue
            cpu, ram = self._docker_state_quota_resources(
                state, self._quota_lab_node(runtime, quota)
            )
            runtime["quota_cpu"] = cpu
            runtime["quota_ram"] = ram
            recovered.append(runtime)
        return recovered

    def _enforce_node_quota(
        self,
        quota: Any,
        requested_cpu: int | float | None,
        requested_ram: int | None,
    ) -> None:
        if quota.cpu_limit != -1 and requested_cpu is None:
            raise NodeRuntimeError("CPU allocation could not be determined for quota enforcement.")
        if quota.ram_limit != -1 and requested_ram is None:
            raise NodeRuntimeError("RAM allocation could not be determined for quota enforcement.")
        if quota.cpu_limit == -1 and quota.ram_limit == -1:
            return
        used_cpu: int | float = 0
        used_ram = 0
        with self._lock:
            records = list(self._registry.values())
        accounted_docker_keys: set[str] = set()

        def account(runtime: dict[str, Any]) -> None:
            nonlocal used_cpu, used_ram
            cpu, ram = self._runtime_quota_resources(runtime, quota)
            if quota.cpu_limit != -1:
                if cpu is None:
                    raise NodeRuntimeError("Existing CPU usage could not be determined for quota enforcement.")
                used_cpu += cpu
            if quota.ram_limit != -1:
                if ram is None:
                    raise NodeRuntimeError("Existing RAM usage could not be determined for quota enforcement.")
                used_ram += ram

        for runtime in records:
            lab_id = str(runtime.get("lab_id") or "")
            if quota.lab_owners.get(lab_id) != quota.owner:
                continue
            node_id = runtime.get("node_id")
            if type(node_id) is not int:
                continue
            live = self._runtime_record(
                lab_id, node_id, include_stopped=True, require_valid=True,
            )
            if live is None or self._quota_runtime_liveness(live) is False:
                continue
            account(live)
            if live.get("kind") == "docker":
                accounted_docker_keys.add(self._key(lab_id, node_id))
        for runtime in self._ledger_docker_runtimes(quota, accounted_docker_keys):
            account(runtime)
        # Reservations and runtimes of this owner on other compute hosts.
        cluster = self._cluster()
        for entry in cluster.remote_active() if cluster else []:
            if quota.lab_owners.get(entry["lab_id"]) == quota.owner:
                account({"quota_cpu": entry.get("cpu"), "quota_ram": entry.get("ram_mb")})
        if quota.cpu_limit != -1 and used_cpu + requested_cpu > quota.cpu_limit:
            raise NodeRuntimeError(
                f"CPU quota exceeded for the lab owner: {used_cpu} in use plus "
                f"{requested_cpu} requested exceeds the {quota.cpu_limit} vCPU limit."
            )
        if quota.ram_limit != -1 and used_ram + requested_ram > quota.ram_limit:
            raise NodeRuntimeError(
                f"RAM quota exceeded for the lab owner: {used_ram} MiB in use plus "
                f"{requested_ram} MiB requested exceeds the {quota.ram_limit} MiB limit."
            )

    def _schedule_live_mac_cadence(
        self,
        lab_data: dict[str, Any],
        lab_id: str,
        node_id: int,
        interfaces: list[dict[str, Any]],
    ) -> None:
        async def _run_cadence() -> None:
            for delay in (1.0, 3.0, 8.0):
                await asyncio.sleep(delay)
                path = await find_runtime_lab_path(self.settings.LABS_DIR, lab_id)
                if path is None:
                    continue
                for index, iface in enumerate(interfaces):
                    if not isinstance(iface, dict):
                        continue
                    interface_index = int(iface.get("index", index))
                    result = await asyncio.to_thread(
                        self.read_live_mac, lab_id, node_id, interface_index, lab_data=lab_data
                    )
                    await self._publish_live_mac(lab_id, node_id, interface_index, result, path=path)

        self._schedule_runtime_task(_run_cadence)

    @classmethod
    def _schedule_runtime_task(cls, make_task: Callable[[], Coroutine[Any, Any, None]]) -> None:
        loop = cls._runtime_loop
        if loop is None or not loop.is_running():
            return
        try:
            loop.call_soon_threadsafe(lambda: loop.create_task(make_task()))
        except RuntimeError:
            # The backend loop shut down before the callback could be queued.
            return

    async def _publish_live_mac(
        self,
        lab_id: str,
        node_id: int,
        interface_index: int,
        result: dict[str, Any],
        *,
        path: str | None = None,
    ) -> None:
        try:
            from app.services.ws_hub import ws_hub  # local import to avoid cycles
        except ImportError:
            return
        payload = {
            "node_id": node_id,
            "interface_index": interface_index,
            "state": result.get("state"),
            "planned_mac": result.get("planned_mac"),
            "live_mac": result.get("live_mac"),
            "reason": result.get("reason"),
        }
        try:
            await publish_runtime_event(
                ws_hub, self.settings.LABS_DIR, lab_id, "interface_live_mac", payload,
                path=path, rev=lab_id,
            )
        except Exception:
            return

    def read_live_mac(
        self,
        lab_id: str,
        node_id: int,
        interface_index: int,
        lab_data: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Return the live MAC state for a single interface. Never raises."""
        try:
            entry = self.remote_placement(lab_id, node_id)
            if entry is not None:
                return self._cluster().query(
                    "live_mac", entry, lab=lab_data, interface_index=interface_index
                )
            return self._read_live_mac_inner(lab_id, node_id, interface_index, lab_data)
        except Exception as exc:  # never raise — degrade to "unavailable"
            runtime_type = "unknown"
            if lab_data is not None:
                try:
                    node = self._node_data(lab_data, node_id)
                    runtime_type = str(node.get("type", "unknown"))
                except NodeRuntimeError:
                    pass
            if runtime_type == "unknown":
                runtime = self._registry.get(self._key(lab_id, node_id))
                if runtime:
                    runtime_type = str(runtime.get("kind", "unknown"))
            return {
                "state": "unavailable",
                "planned_mac": "",
                "live_mac": None,
                "runtime_type": runtime_type,
                "reason": f"live-mac read failed: {exc}",
            }

    def _read_live_mac_inner(
        self,
        lab_id: str,
        node_id: int,
        interface_index: int,
        lab_data: dict[str, Any] | None,
    ) -> dict[str, Any]:
        node: dict[str, Any] = {}
        if lab_data is not None:
            try:
                node = self._node_data(lab_data, node_id)
            except NodeRuntimeError:
                node = {}

        runtime = self._runtime_record(lab_id, node_id, include_stopped=True) or {}
        runtime_type = (
            str(node.get("type", ""))
            or str(runtime.get("kind", ""))
            or "qemu"
        )

        interface = self._lookup_interface(node, interface_index)
        planned_mac = ""
        if interface and interface.get("planned_mac"):
            planned_mac = str(interface["planned_mac"])

        if runtime_type in ("iol", "dynamips"):
            return {
                "state": "unavailable",
                "planned_mac": planned_mac,
                "live_mac": None,
                "runtime_type": runtime_type,
                "reason": f"{runtime_type} live-mac read is not supported",
            }

        if runtime_type == "qemu":
            return self._read_qemu_live_mac(runtime, planned_mac, interface_index)

        if runtime_type == "docker":
            if interface is not None:
                planned_mac = self.docker_interface_mac(
                    lab_id, node_id, interface_index, planned_mac
                )
            return self._read_docker_live_mac(
                runtime,
                planned_mac,
                lab_id,
                lab_data,
                interface,
            )

        return {
            "state": "unavailable",
            "planned_mac": planned_mac,
            "live_mac": None,
            "runtime_type": runtime_type,
            "reason": f"unsupported runtime type: {runtime_type}",
        }

    def _read_qemu_live_mac(
        self,
        runtime: dict[str, Any],
        planned_mac: str,
        interface_index: int,
    ) -> dict[str, Any]:
        socket_path = runtime.get("qmp_socket") or ""
        if not socket_path:
            work_dir = runtime.get("work_dir")
            socket_path = str(Path(work_dir) / "qmp.sock") if work_dir else ""
        if not socket_path:
            return {
                "state": "unavailable",
                "planned_mac": planned_mac,
                "live_mac": None,
                "runtime_type": "qemu",
                "reason": "qmp unreachable: no socket path",
            }
        try:
            response = self._qmp_client(socket_path, "query-rx-filter")
        except Exception as exc:
            return {
                "state": "unavailable",
                "planned_mac": planned_mac,
                "live_mac": None,
                "runtime_type": "qemu",
                "reason": f"qmp unreachable: {exc}",
            }

        entries = response.get("return") if isinstance(response, dict) else None
        if not isinstance(entries, list):
            return {
                "state": "unavailable",
                "planned_mac": planned_mac,
                "live_mac": None,
                "runtime_type": "qemu",
                "reason": "qmp returned no rx-filter data",
            }

        target_id = f"net{interface_index}"
        match = next(
            (entry for entry in entries if isinstance(entry, dict) and entry.get("name") == target_id),
            None,
        )
        if match is None and entries:
            match = entries[interface_index] if 0 <= interface_index < len(entries) else None

        if not isinstance(match, dict) or not match.get("main-mac"):
            return {
                "state": "unavailable",
                "planned_mac": planned_mac,
                "live_mac": None,
                "runtime_type": "qemu",
                "reason": "qmp returned no main-mac for interface",
            }

        live_mac = str(match["main-mac"])
        state = "confirmed" if planned_mac.lower() == live_mac.lower() else "mismatch"
        return {
            "state": state,
            "planned_mac": planned_mac,
            "live_mac": live_mac,
            "runtime_type": "qemu",
            "reason": None if state == "confirmed" else "live mac differs from planned",
        }

    def _read_docker_live_mac(
        self,
        runtime: dict[str, Any],
        planned_mac: str,
        lab_id: str,
        lab_data: dict[str, Any] | None,
        interface: dict[str, Any] | None,
    ) -> dict[str, Any]:
        """Read the live MAC of a Docker container's NIC from inside its netns.

        US-205b: after US-207 containers start with ``--network=none`` so
        ``docker inspect .NetworkSettings.Networks`` is permanently empty.
        ``eth{interface_index}`` (created by US-204's veth + nsenter rename
        path) exists only inside the container's netns.  We invoke the
        privileged helper's ``read-iface-mac`` verb which asks ``ip`` inside
        that namespace after validating that ``pid`` is a runtime nova-ve
        registered.

        The PID is resolved fresh on every call via ``docker inspect
        {{.State.Pid}}`` (``_docker_container_pid``) — never from the cached
        ``runtime["pid"]`` recorded at start time.  Docker restart policies
        are explicitly supported (cf. start_node), so the kernel PID can
        change after ``docker restart`` / crash-restart / PID rollover; using
        the cached value risks reading a stale netns or, worst case, an
        unrelated process's namespace if the PID was reused.
        """
        container_name = runtime.get("container_name")
        if not container_name:
            return {
                "state": "unavailable",
                "planned_mac": planned_mac,
                "live_mac": None,
                "runtime_type": "docker",
                "reason": "docker runtime not started",
            }

        docker_binary = self._resolve_binary("docker")
        if not docker_binary:
            return {
                "state": "unavailable",
                "planned_mac": planned_mac,
                "live_mac": None,
                "runtime_type": "docker",
                "reason": "docker binary not found",
            }

        # Resolve PID fresh on every read — see docstring.
        try:
            pid = self._docker_container_pid(docker_binary, container_name) or 0
        except Exception as exc:
            return {
                "state": "unavailable",
                "planned_mac": planned_mac,
                "live_mac": None,
                "runtime_type": "docker",
                "reason": f"docker inspect pid failed: {exc}",
            }
        if pid <= 0:
            return {
                "state": "unavailable",
                "planned_mac": planned_mac,
                "live_mac": None,
                "runtime_type": "docker",
                "reason": "docker inspect returned no pid",
            }

        if not interface:
            return {
                "state": "unavailable",
                "planned_mac": planned_mac,
                "live_mac": None,
                "runtime_type": "docker",
                "reason": "interface metadata missing",
            }
        try:
            interface_index = int(interface.get("index", 0))
        except (TypeError, ValueError):
            interface_index = 0
        mgmt_info = runtime.get("mgmt")
        if (
            isinstance(mgmt_info, dict)
            and runtime.get("mgmt_nic_index") is not None
            and int(runtime["mgmt_nic_index"]) == interface_index
            and mgmt_info.get("iface")
        ):
            iface_name = str(mgmt_info["iface"])
        else:
            iface_name = f"eth{interface_index}"

        try:
            live_mac_raw = self._read_iface_mac(pid, iface_name)
        except Exception as exc:
            return {
                "state": "unavailable",
                "planned_mac": planned_mac,
                "live_mac": None,
                "runtime_type": "docker",
                "reason": f"read-iface-mac failed: {exc}",
            }

        live_mac = (live_mac_raw or "").strip()
        if not live_mac:
            return {
                "state": "unavailable",
                "planned_mac": planned_mac,
                "live_mac": None,
                "runtime_type": "docker",
                "reason": "read-iface-mac returned empty MAC",
            }

        state = "confirmed" if planned_mac.lower() == live_mac.lower() else "mismatch"
        return {
            "state": state,
            "planned_mac": planned_mac,
            "live_mac": live_mac,
            "runtime_type": "docker",
            "reason": None if state == "confirmed" else "live mac differs from planned",
        }

    @staticmethod
    def _lookup_interface(node: dict[str, Any], interface_index: int) -> dict[str, Any] | None:
        interfaces = node.get("interfaces") if isinstance(node, dict) else None
        if not isinstance(interfaces, list):
            return None
        if 0 <= interface_index < len(interfaces):
            iface = interfaces[interface_index]
            if isinstance(iface, dict):
                return iface
        for iface in interfaces:
            if isinstance(iface, dict) and int(iface.get("index", -1)) == interface_index:
                return iface
        return None

    def lab_runtime_node_ids(self, lab_id: str) -> set[int]:
        """Include saved and in-memory nodes that no longer appear in the topology."""
        with self._lock:
            node_ids = {row["node_id"] for row in self._registry.values() if row.get("lab_id") == lab_id}
        prefix = f"{lab_id}-"
        for record in self.runtime_dir.glob("*.json"):
            if record.stem.startswith(prefix):
                suffix = record.stem[len(prefix):]
                if suffix.isascii() and suffix.isdecimal():
                    node_ids.add(int(suffix))
        for record in (self.settings.TMP_DIR / lab_id).glob("*/dynamips.json"):
            name = record.parent.name
            if name.isascii() and name.isdecimal():
                node_ids.add(int(name))
        cluster = self._cluster()
        if cluster:
            node_ids.update(cluster.remote_node_ids(lab_id))
        return node_ids

    def stop_node(self, lab_data: dict[str, Any], node_id: int, *, confirm_stopped: bool = False) -> None:
        lab_id = self._lab_id(lab_data)
        entry = self._routed(lab_data, node_id)
        if entry is not None:
            if entry["state"] == "stopped" and not confirm_stopped:
                return
            with self._node_lifecycle_lock(lab_id, node_id), self._cluster_errors():
                cluster = self._cluster()
                if confirm_stopped:
                    # Lab deletion removes the node's disks with it.
                    cluster.run_operation("wipe", lab_data, entry)
                else:
                    cluster.run_operation("stop", lab_data, entry)
            return
        with self._node_lifecycle_lock(lab_id, node_id):
            self._stop_node(lab_data, lab_id, node_id, confirm_stopped=confirm_stopped)
        self._note_local_change(lab_id, node_id, wiped=False)

    def _stop_node(
        self, lab_data: dict[str, Any], lab_id: str, node_id: int, *, confirm_stopped: bool,
    ) -> None:
        runtime = self._runtime_record(lab_id, node_id, include_stopped=True, require_valid=True)
        if runtime and not confirm_stopped and runtime.get("lab_cleanup_pending"):
            raise NodeRuntimeError("Retry the pending lab deletion to finish node cleanup.")
        if runtime and runtime.get("iol_start_incomplete"):
            from app.services.runtime.iol import IolLauncher

            work_dir = self._work_dir(lab_id, node_id)
            runtime_work = Path(runtime.get("work_dir") or work_dir)
            self._record_transition(lab_id, node_id)
            self._stop_iol_runtime(runtime, confirm_stopped=True)
            self._delete_runtime(lab_id, node_id)
            if runtime_work.parent == work_dir:
                IolLauncher._remove_saved_work(runtime_work)
            return
        if runtime and not confirm_stopped:
            runtime = self._runtime_record(lab_id, node_id, require_valid=True)
        if not runtime:
            if confirm_stopped:
                if (self._work_dir(lab_id, node_id) / "dynamips.json").exists():
                    raise NodeRuntimeError("The Dynamips node has no verified runtime record. Resolve its hypervisor state before retrying.")
                if str(node_id) not in (lab_data.get("nodes") or {}):
                    return
            node = self._node_data(lab_data, node_id)
            if node.get("type") == "docker":
                if confirm_stopped:
                    if not host_net.sandbox_mode():
                        docker = self._resolve_binary("docker")
                        if not docker or not self._docker_container_absent(docker, self._container_name(lab_id, node_id)):
                            raise NodeRuntimeError("A Docker node could not be verified without its runtime record.")
                    return
                state = self.docker_network_state(lab_id, node_id)
                if state and state["network_mode"] != "none":
                    raise NodeRuntimeError(self.legacy_docker_message(node, state))
            return

        if confirm_stopped and not runtime.get("lab_cleanup_pending"):
            runtime = {**runtime, "lab_cleanup_pending": True}
            with self._lock:
                self._persist_runtime(runtime)
                self._registry[self._key(lab_id, node_id)] = runtime
        self._record_transition(lab_id, node_id)
        kind = runtime.get("kind")
        stop_options = {"confirm_stopped": True} if confirm_stopped else {}
        mgmt_info = runtime.get("mgmt") if isinstance(runtime.get("mgmt"), dict) else None
        mgmt_mode = str(mgmt_info.get("mode") or "dhcp_client") if mgmt_info else ""
        if kind in ("qemu", "docker") and mgmt_info and mgmt_mode == "dhcp_client":
            from app.services.lab_lock import LabLockTimeout, lab_lock

            lock_name = "mgmt-" + hashlib.sha256(lab_id.encode()).hexdigest()
            try:
                with lab_lock(lock_name, self.runtime_dir, timeout_s=60, namespace=False):
                    if kind == "qemu":
                        self._stop_qemu_runtime(runtime, **stop_options)
                    else:
                        self._stop_docker_runtime(runtime, **stop_options)
                    self._delete_runtime(lab_id, node_id)
                    if kind == "qemu":
                        self._sync_mgmt_dnsmasq_locked(
                            lab_id,
                            str(mgmt_info.get("bridge_name") or host_net.mgmt_bridge_name(lab_id)),
                            str(mgmt_info.get("gateway_cidr") or ""),
                        )
            except LabLockTimeout as exc:
                raise NodeRuntimeError("Timed out waiting for management address release") from exc
        else:
            if kind == "qemu":
                self._stop_qemu_runtime(runtime, **stop_options)
            elif kind == "docker":
                self._stop_docker_runtime(runtime, **stop_options)
            elif kind == "iol":
                self._stop_iol_runtime(runtime, **stop_options)
            elif kind == "dynamips":
                self._stop_dynamips_runtime(runtime, **stop_options)
            elif confirm_stopped:
                raise NodeRuntimeError("The node runtime cannot be identified for cleanup.")

            if kind == "iol" and runtime.get("work_dir") is not None:
                self._reconcile_iol_runtime_source(self._work_dir(lab_id, node_id), runtime)
            self._delete_runtime(lab_id, node_id)
        self._clear_guacamole_connection_passwords(lab_id, node_id)

    def capture_iol_snapshot(self, lab_data: dict[str, Any], node_id: int) -> None:
        from app.services.runtime.iol import IolError, IolLauncher

        lab_id = self._lab_id(lab_data)
        entry = self._routed(lab_data, node_id)
        if entry is not None:
            with self._node_lifecycle_lock(lab_id, node_id), self._cluster_errors():
                self._cluster().run_operation("iol_snapshot", lab_data, entry)
            return
        with self._node_lifecycle_lock(lab_id, node_id):
            node = self._node_data(lab_data, node_id)
            if node.get("type") not in ("iol", "iou"):
                raise NodeRuntimeError("IOL snapshots are available only for IOL/IOU nodes.")
            runtime = self._runtime_record(
                lab_id, node_id, include_stopped=True, require_valid=True
            )
            if runtime and runtime.get("lab_cleanup_pending"):
                raise NodeRuntimeError("Retry the pending lab deletion before capturing this node.")
            if runtime and runtime.get("iol_start_incomplete"):
                raise NodeRuntimeError(
                    "A previous IOL launch did not complete. Stop the node to confirm "
                    "cleanup before capturing a snapshot."
                )
            if runtime:
                self._ensure_iol_capture_stopped(
                    runtime.get("pid"), runtime.get("pid_create_time")
                )
            work_dir = self._work_dir(lab_id, node_id)
            try:
                if (
                    runtime
                    and runtime.get("kind") == "iol"
                    and runtime.get("work_dir") is not None
                ):
                    source = self._reconcile_iol_runtime_source(work_dir, runtime)
                else:
                    source = IolLauncher.read_source(work_dir)
                self._ensure_iol_capture_stopped(source.pid, source.pid_create_time)
                IolLauncher.capture_snapshot(work_dir, source)
            except IolError as exc:
                raise NodeRuntimeError(str(exc)) from exc

    def open_iol_snapshot(self, lab_data: dict[str, Any], node_id: int) -> BinaryIO:
        from app.services.runtime.iol import IolError, IolLauncher

        lab_id = self._lab_id(lab_data)
        entry = self._routed(lab_data, node_id)
        if entry is not None:
            with self._cluster_errors():
                return self._cluster().open_iol_snapshot(lab_data, entry)
        with self._node_lifecycle_lock(lab_id, node_id):
            node = self._node_data(lab_data, node_id)
            if node.get("type") not in ("iol", "iou"):
                raise NodeRuntimeError("IOL snapshots are available only for IOL/IOU nodes.")
            try:
                handle, _ = IolLauncher.open_snapshot(self._work_dir(lab_id, node_id))
                return handle
            except IolError as exc:
                raise NodeRuntimeError(
                    "No valid IOL snapshot is available. Capture a snapshot while the node is stopped."
                ) from exc

    def _ensure_iol_capture_stopped(
        self, pid: int | None, expected_create_time: float | None
    ) -> None:
        if pid and self._cleanup_process(pid, expected_create_time) is not None:
            raise NodeRuntimeError("The IOL node must be stopped before capturing a snapshot.")
    def wipe_node(self, lab_data: dict[str, Any], node_id: int) -> None:
        lab_id = self._lab_id(lab_data)
        entry = self._routed(lab_data, node_id)
        if entry is not None:
            with self._node_lifecycle_lock(lab_id, node_id), self._cluster_errors():
                self._cluster().run_operation("wipe", lab_data, entry)
            return
        with self._node_lifecycle_lock(lab_id, node_id):
            self.stop_node(lab_data, node_id)

            # Volumes go before the work directory: if they cannot be removed
            # the node must still count as holding data.
            node = (lab_data.get("nodes") or {}).get(str(node_id))
            is_docker = isinstance(node, dict) and node.get("type") == "docker"
            if is_docker or not isinstance(node, dict):
                self.remove_docker_volumes(lab_id, node_id, required=is_docker)

            work_dir = self._work_dir(lab_id, node_id)
            if work_dir.exists():
                shutil.rmtree(work_dir)
        self._note_local_change(lab_id, node_id, wiped=True)

    def enrich_nodes(self, lab_data: dict[str, Any]) -> dict[str, Any]:
        lab_id = self._lab_id(lab_data)
        enriched: dict[str, Any] = {}
        for key, node in lab_data.get("nodes", {}).items():
            node_id = int(key)
            enriched[key] = self.enrich_node(lab_id, node_id, node)
        return enriched

    @staticmethod
    def _sanitized_runtime_summary(runtime: dict[str, Any]) -> dict[str, Any]:
        summary: dict[str, Any] = {}
        if runtime.get("pid") is not None:
            summary["pid"] = runtime.get("pid")
        if runtime.get("ip_addresses") is not None:
            summary["ip_addresses"] = runtime.get("ip_addresses")
        raw_mgmt = runtime.get("mgmt")
        resolved_dhcp_target_ip: str | None = None
        dhcp_lease_bound = False
        is_dhcp_server_mode = isinstance(raw_mgmt, dict) and raw_mgmt.get("mode") == "dhcp_server"
        if isinstance(raw_mgmt, dict):
            mgmt_summary = {
                key: raw_mgmt[key]
                for key in (
                    "mode",
                    "iface",
                    "bridge_name",
                    "netns",
                    "host_cidr",
                    "ip",
                    "cidr",
                    "container_ip",
                    "lease_status",
                    "host_ip",
                    "router_ip",
                    "server_ip",
                    "lease_error",
                )
                if raw_mgmt.get(key) not in (None, "")
            }
            if raw_mgmt.get("mode") == "dhcp_server":
                lab_id = runtime.get("lab_id")
                node_id = runtime.get("node_id")
                lease = (
                    host_net.read_oob_lease(str(lab_id), int(node_id))
                    if lab_id and node_id is not None
                    else None
                )
                if isinstance(lease, dict):
                    status = str(lease.get("status") or "").strip()
                    if status:
                        mgmt_summary["lease_status"] = status
                    client_ip = lease.get("client_ip")
                    if isinstance(client_ip, str) and client_ip.strip():
                        mgmt_summary["host_ip"] = client_ip.strip()
                    for src_key, dst_key in (
                        ("router_ip", "router_ip"),
                        ("server_ip", "server_ip"),
                        ("error", "lease_error"),
                    ):
                        val = lease.get(src_key)
                        if isinstance(val, str) and val.strip():
                            mgmt_summary[dst_key] = val.strip()
                    if status == "bound":
                        dhcp_lease_bound = True
                        override = raw_mgmt.get("target_override")
                        lease_target = lease.get("target_ip")
                        bound_ip = (
                            str(override).strip()
                            if isinstance(override, str) and override.strip()
                            else (str(lease_target).strip() if isinstance(lease_target, str) and lease_target.strip() else None)
                        )
                        if bound_ip:
                            mgmt_summary["ip"] = bound_ip
                            resolved_dhcp_target_ip = bound_ip
                    else:
                        mgmt_summary.pop("ip", None)
                else:
                    mgmt_summary.setdefault("lease_status", "discovering")
                    mgmt_summary.pop("ip", None)
            if mgmt_summary:
                summary["mgmt"] = mgmt_summary
        raw_forwards = runtime.get("port_forwards")
        if isinstance(raw_forwards, list):
            forwards_summary = []
            for entry in raw_forwards:
                if not isinstance(entry, dict):
                    continue
                item = {
                    key: entry.get(key)
                    for key in (
                        "id",
                        "protocol",
                        "host_port",
                        "target_port",
                        "target_ip",
                        "interface_index",
                        "console_role",
                        "mode",
                    )
                }
                if item.get("mode") == "oob_netns":
                    if is_dhcp_server_mode and not dhcp_lease_bound:
                        item["target_ip"] = ""
                    elif not str(item.get("target_ip") or "").strip() and resolved_dhcp_target_ip:
                        item["target_ip"] = resolved_dhcp_target_ip
                forwards_summary.append(item)
            summary["port_forwards"] = forwards_summary
        return summary

    def enrich_node(
        self,
        lab_id: str,
        node_id: int,
        node: dict[str, Any],
        *,
        lab_file: Path | None = None,
    ) -> dict[str, Any]:
        cluster = self._cluster()
        entry = cluster.get(lab_id, node_id) if cluster else None
        placement: dict[str, Any] = {}
        if entry is not None:
            target = cluster.target(entry)
            placement = {
                "assigned_host_id": target,
                "assigned_host_name": cluster.host_name(target) if target else None,
                "data_host_id": entry.get("data_host_id"),
                "runtime_state": entry["state"],
                "runtime_error": entry.get("error"),
            }
            if target not in (None, cluster.local_id):
                metrics = entry.get("metrics") or {}
                running = entry["state"] in ("running", "unknown", "reserved")
                return {
                    **node, **placement,
                    # While unknown or reserved this is the last known intent;
                    # clients read ``runtime_state`` for the truth.
                    "status": 2 if running else 0,
                    "url": "",
                    "cpu_usage": metrics.get("cpu_usage", 0),
                    "ram_usage": metrics.get("ram_usage", 0),
                    "disk_usage": metrics.get("disk_usage"),
                }
        runtime = self._runtime_record(lab_id, node_id)
        enriched = {**node, **placement}
        if placement:
            enriched["runtime_state"] = "running" if runtime else (
                "stopped" if entry["state"] == "running" else entry["state"]
            )
        enriched["status"] = 2 if runtime else 0
        enriched["url"] = self._console_url(runtime)
        if runtime:
            metrics = self._runtime_metrics(runtime)
            enriched.update(metrics)
            summary = self._sanitized_runtime_summary(runtime)
            if summary:
                enriched["runtime"] = summary
        else:
            enriched.setdefault("cpu_usage", 0)
            enriched.setdefault("ram_usage", 0)
            # #477, #521: whole-node footprint in allocated bytes across all node types.
            lab_files = {lab_id: lab_file} if lab_file is not None else None
            enriched["disk_usage"] = self._node_storage_bytes(lab_id, node_id, lab_files)
        return enriched
    def runtime_counts(self) -> dict[str, int]:
        counts = {"qemu": 0, "docker": 0, "iol": 0, "dynamips": 0, "vpcs": 0}
        for runtime in list(self._registry.values()):
            lab_id, node_id = runtime["lab_id"], runtime["node_id"]
            try:
                live_runtime = self._runtime_record(lab_id, node_id)
            except (TypeError, ValueError, OverflowError):
                _logger.warning(
                    "Ignoring invalid liveness data in runtime file %r", self._state_path(lab_id, node_id).name
                )
                continue
            if not live_runtime:
                continue
            kind = live_runtime.get("kind")
            if kind in counts:
                counts[kind] += 1
        return counts

    def running_nodes_by_lab(self) -> dict[str, int]:
        """Running node count per lab id; only labs with something running.

        Use heartbeat observations and lifecycle updates without probing
        individual nodes on every lab listing (#365).
        """
        with self._lock:
            records = [
                record for key, record in self._registry.items()
                if key not in self._observed_inactive and not record.get("lab_cleanup_pending")
            ]
        running: dict[str, int] = {}
        for record in records:
            lab_id = record["lab_id"]
            running[lab_id] = running.get(lab_id, 0) + 1
        cluster = self._cluster()
        for entry in cluster.remote_active() if cluster else []:
            if entry["state"] != "reserved":
                running[entry["lab_id"]] = running.get(entry["lab_id"], 0) + 1
        return running

    def is_node_running(self, lab_id: str, node_id: int) -> bool:
        """Registry-authoritative liveness check (#262).

        ``lab.json`` node status can go stale (heartbeat reconciles only
        nodes the registry knows about), so management views must ask the
        runtime registry, not the persisted status field.
        """
        entry = self.remote_placement(lab_id, node_id)
        if entry is not None:
            # An unknown node may still be running; never treat it as stopped.
            return entry["state"] in ("running", "unknown", "reserved")
        return self._runtime_record(lab_id, node_id) is not None

    def runtime_generation(self, lab_id: str, node_id: int) -> str | None:
        """Identity of the node's current runtime instance (#429).

        A token over the record fields that change on every start (process
        and its creation time, start time, console ports, container), or
        ``None`` while the node is stopped. A console snippet run bound to
        one generation ends when the node stops or restarts underneath it.
        """
        entry = self.remote_placement(lab_id, node_id)
        if entry is not None:
            if entry["state"] != "running":
                return None
            token = f"{entry['host_id']}:{entry['operation_id']}:{entry.get('generation')}"
            return hashlib.sha256(token.encode()).hexdigest()[:16]
        runtime = self._runtime_record(lab_id, node_id)
        if not runtime:
            return None
        identity = {
            key: runtime.get(key)
            for key in ("kind", "pid", "pid_create_time", "started_at", "console_port", "second_console_port", "container_id")
        }
        encoded = json.dumps(identity, sort_keys=True, default=str).encode("utf-8")
        return hashlib.sha256(encoded).hexdigest()[:16]

    def read_logs(self, lab_id: str, node_id: int, tail: int = 200) -> str:
        entry = self.remote_placement(lab_id, node_id)
        if entry is not None:
            with self._cluster_errors():
                return self._cluster().query("logs", entry, tail=tail)["logs"]
        runtime = self._runtime_record(lab_id, node_id, include_stopped=True)
        if not runtime:
            return ""

        if runtime.get("kind") == "docker":
            return self._read_docker_logs(runtime, tail=tail)

        return self._read_qemu_logs(runtime, tail=tail)

    def console_info(
        self,
        lab_data: dict[str, Any],
        node_id: int,
        host: str = "127.0.0.1",
        mode: str = "primary",
    ) -> dict[str, Any]:
        """Console connection details for *node_id*.

        ``mode="primary"`` (default) keeps the single-console behavior;
        ``mode="second"`` resolves the secondary console session declared on
        the template/node (#268) from the runtime record.
        """
        lab_id = self._lab_id(lab_data)
        node = self._node_data(lab_data, node_id)
        entry = self._routed(lab_data, node_id)
        if entry is not None:
            if entry["state"] == "stopped":
                raise NodeRuntimeError(f"Node is not running: {node_id}")
            with self._cluster_errors():
                return self._cluster().console(lab_data, entry, mode)
        runtime = self._runtime_record(lab_id, node_id)
        if not runtime:
            raise NodeRuntimeError(f"Node is not running: {node_id}")
        if runtime.get("kind") in {"docker", "qemu"}:
            with self._node_lifecycle_lock(lab_id, node_id):
                runtime = self._runtime_record(lab_id, node_id)
                if not runtime or runtime.get("kind") not in {"docker", "qemu"}:
                    raise NodeRuntimeError(f"Node is not running: {node_id}")
                runtime = self._ensure_console_proxy(lab_id, node_id, runtime, mode=mode, node_extras=_node_extras(node))
        node_name = node.get("name", f"node-{node_id}")

        if mode == "second":
            second_mode = runtime.get("second_console")
            second_port = int(runtime.get("second_console_port") or 0)
            if not second_mode or not second_port:
                raise NodeRuntimeError(f"Node has no secondary console session: {node_id}")
            console_mode = str(second_mode)
            console_port = second_port
            connection_name = f"{node_name}-second"
        else:
            console_mode = str(runtime.get("console", node.get("console", "telnet")))
            console_port = int(runtime.get("console_port", 0))
            connection_name = node_name

        return {
            "lab_id": lab_id,
            "node_id": node_id,
            "mode": mode,
            "name": connection_name,
            "console": console_mode,
            "host": host,
            "port": console_port,
            "url": self._console_url(runtime),
        }

    def platform_rdp_password(self, lab_data: dict[str, Any], node_id: int) -> str | None:
        """Read the per-container login only for Nova VE desktop images."""
        node = self._node_data(lab_data, node_id)
        if node.get("type") != "docker" or _platform_desktop_kind(node) is None:
            return None
        entry = self._routed(lab_data, node_id)
        if entry is not None:
            with self._cluster_errors():
                return self._cluster().query("rdp_password", entry, lab=lab_data)["password"]

        runtime = self._runtime_record(self._lab_id(lab_data), node_id)
        container_id = (runtime or {}).get("container_id")
        docker_binary = self._resolve_binary("docker")
        if not container_id or not docker_binary:
            raise NodeRuntimeError("Could not resolve the running desktop container.")
        try:
            result = subprocess.run(
                [
                    docker_binary, "--host", self.settings.DOCKER_HOST, "exec",
                    "--user", "0", str(container_id), "cat", "/run/nova-ve/rdp-password",
                ],
                capture_output=True, text=True, timeout=5,
            )
        except (OSError, subprocess.TimeoutExpired, UnicodeError):
            raise NodeRuntimeError("Could not read the desktop RDP login.") from None
        password = result.stdout.removesuffix("\n")
        if result.returncode or not password or "\n" in password or "\r" in password:
            raise NodeRuntimeError("Desktop RDP login is unavailable. Start the node with an RDP-capable image.")
        return password
    def console_credentials(
        self,
        lab_data: dict[str, Any],
        node_id: int,
        console_mode: str,
    ) -> dict[str, str]:
        node = self._node_data(lab_data, node_id)
        extras = _node_extras(node)
        mode = str(console_mode or "").strip().lower()
        credentials: dict[str, str] = {}

        if mode == "rdp":
            username = _extra_str(extras, "rdp_username")
            password = extras.get("rdp_password")
            domain = _extra_str(extras, "rdp_domain")
            if username:
                credentials["username"] = username
            if isinstance(password, str) and password != "":
                credentials["password"] = password
            if domain:
                credentials["domain"] = domain
            if "username" not in credentials and "password" not in credentials:
                desktop_pw = self.platform_rdp_password(lab_data, node_id)
                if desktop_pw is not None:
                    credentials["username"] = "lab"
                    credentials["password"] = desktop_pw
            return credentials

        if mode == "vnc":
            username = _extra_str(extras, "vnc_username")
            password = extras.get("vnc_password")
            if username:
                credentials["username"] = username
            if isinstance(password, str) and password != "":
                credentials["password"] = password
            return credentials

        if mode == "ssh":
            username = _extra_str(extras, "ssh_username")
            password = extras.get("ssh_password")
            if username:
                credentials["username"] = username
            if isinstance(password, str) and password != "":
                credentials["password"] = password
            if (
                "password" not in credentials
                and str(node.get("type") or "").lower() == "docker"
                and str(node.get("template") or "").lower() == "mgmt-server"
            ):
                credentials.setdefault("username", "root")
                env_pw = ""
                for entry in extras.get("environment") or []:
                    if isinstance(entry, dict) and entry.get("key") == "NOVA_VE_MGMT_PASSWORD":
                        raw_val = entry.get("value")
                        if isinstance(raw_val, str) and raw_val:
                            env_pw = raw_val
                if not env_pw:
                    env_pw = os.environ.get("NOVA_VE_MGMT_PASSWORD", "") or "nova"
                credentials["password"] = env_pw
            return credentials

        if mode == "telnet":
            username = _extra_str(extras, "telnet_username")
            password = extras.get("telnet_password")
            username_regex = _extra_str(extras, "telnet_username_regex")
            password_regex = _extra_str(extras, "telnet_password_regex")
            if username:
                credentials["username"] = username
            if isinstance(password, str) and password != "":
                credentials["password"] = password
            if username_regex:
                credentials["username-regex"] = username_regex
            if password_regex:
                credentials["password-regex"] = password_regex
            return credentials

        return credentials

    @staticmethod
    def _log_task_exception(task: asyncio.Task[Any]) -> None:
        if task.cancelled():
            return
        exc = task.exception()
        if exc is not None:
            _logger.debug("Background Guacamole cleanup task failed", exc_info=exc)

    def _clear_guacamole_connection_passwords(self, lab_id: str, node_id: int) -> None:
        db_url = str(getattr(self.settings, "GUACAMOLE_DATABASE_URL", "") or "").strip()
        if not db_url:
            return
        try:
            from app.services.guacamole_db_service import GuacamoleDatabaseService

            service = GuacamoleDatabaseService()
            try:
                loop = asyncio.get_running_loop()
            except RuntimeError:
                asyncio.run(service.clear_connection_passwords(lab_id, node_id))
            else:
                task = loop.create_task(service.clear_connection_passwords(lab_id, node_id))
                task.add_done_callback(self._log_task_exception)
        except Exception:  # noqa: BLE001 — best-effort stop cleanup
            _logger.debug(
                "Failed to clear Guacamole DB connection passwords for %s:%s",
                lab_id,
                node_id,
                exc_info=True,
            )

    def _ensure_console_proxy(
        self,
        lab_id: str,
        node_id: int,
        runtime: dict[str, Any],
        mode: str = "primary",
        *,
        node_extras: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Re-spawn a dead console or port_forwards proxy for a running Docker/QEMU node."""
        kind = str(runtime.get("kind") or "")
        forwards = runtime.get("port_forwards")
        if isinstance(forwards, list) and forwards:
            role = "second" if mode == "second" else "primary"
            updated_forwards: list[Any] | None = None
            role_matched = False
            role_pid: int | None = None
            for idx, entry in enumerate(forwards):
                if not isinstance(entry, dict):
                    continue
                entry_role = entry.get("console_role")
                if entry_role == role:
                    role_matched = True
                elif entry_role is not None:
                    continue
                entry_mode = entry.get("mode")
                if entry_mode not in {"proxy", "oob_netns"}:
                    continue
                proxy_pid = entry.get("proxy_pid")
                if proxy_pid and host_net.console_proxy_alive(int(proxy_pid)):
                    continue
                if kind == "docker":
                    if entry_mode != "proxy":
                        continue
                    target_pid = runtime.get("pid")
                    if not target_pid or not Path(f"/proc/{target_pid}").is_dir():
                        continue
                    node_pid = int(target_pid)
                    watch_pid = None
                    bind_bridge = None
                    oob_netns = None
                    lease_mode = False
                    target_ip: str | None = str(entry.get("target_ip") or "127.0.0.1")
                elif kind == "qemu":
                    qemu_pid = runtime.get("pid")
                    if not qemu_pid or not Path(f"/proc/{qemu_pid}").is_dir():
                        continue
                    node_pid = 0
                    watch_pid = int(qemu_pid)
                    if entry_mode == "oob_netns":
                        oob_netns = entry.get("oob_netns")
                        if not oob_netns:
                            continue
                        bind_bridge = None
                        lease_mode = bool(entry.get("oob_dhcp_lease"))
                        raw_tip = str(entry.get("target_ip") or "").strip()
                        if not lease_mode and not raw_tip:
                            continue
                        target_ip = raw_tip or None
                    else:
                        bind_bridge = entry.get("bind_bridge")
                        raw_tip = str(entry.get("target_ip") or "").strip()
                        if not bind_bridge or not raw_tip:
                            continue
                        oob_netns = None
                        lease_mode = False
                        target_ip = raw_tip
                else:
                    continue

                if proxy_pid:
                    try:
                        host_net.console_proxy_stop(int(proxy_pid))
                    except Exception:
                        pass
                try:
                    new_pid = host_net.console_proxy_start(
                        node_pid=node_pid,
                        listen_port=int(entry["host_port"]),
                        target_port=int(entry["target_port"]),
                        log_id=host_net.console_proxy_log_id(
                            lab_id, node_id, f"pf-{entry.get('id') or idx}"
                        ),
                        protocol=str(entry.get("protocol") or "tcp"),
                        target_ip=target_ip,
                        bind_bridge=bind_bridge,
                        watch_pid=watch_pid,
                        oob_netns=oob_netns,
                        lease_mode=lease_mode,
                    )
                except Exception as exc:
                    _logger.warning(
                        "%s forward proxy respawn failed for lab=%s node=%s: %s",
                        mode,
                        lab_id,
                        node_id,
                        exc,
                    )
                    continue
                if updated_forwards is None:
                    updated_forwards = [dict(item) if isinstance(item, dict) else item for item in forwards]
                updated_forwards[idx] = {**entry, "proxy_pid": new_pid}
                if entry_role == role:
                    role_pid = new_pid
            if updated_forwards is not None:
                pid_key = "second_console_proxy_pid" if mode == "second" else "console_proxy_pid"
                runtime = {
                    **runtime,
                    "port_forwards": updated_forwards,
                    "forward_proxy_pids": [
                        int(item["proxy_pid"])
                        for item in updated_forwards
                        if isinstance(item, dict) and item.get("proxy_pid")
                    ],
                }
                if role_pid is not None:
                    runtime[pid_key] = role_pid
                key = self._key(lab_id, node_id)
                with self._lock:
                    self._registry[key] = runtime
                self._persist_runtime(runtime)
            if role_matched:
                return runtime

        if kind and kind != "docker":
            return runtime
        pid_key = "second_console_proxy_pid" if mode == "second" else "console_proxy_pid"
        proxy_pid = runtime.get(pid_key)
        if proxy_pid and host_net.console_proxy_alive(int(proxy_pid)):
            return runtime

        if mode == "second":
            console_mode = runtime.get("second_console") or None
            listen_port = int(runtime.get("second_console_port") or 0)
            if not console_mode or not listen_port:
                return runtime
        else:
            console_mode = runtime.get("console", "telnet")
            listen_port = int(runtime.get("console_port", 0))
        if not listen_port:
            return runtime

        container_pid = runtime.get("pid")
        if not container_pid:
            return runtime

        if not Path(f"/proc/{container_pid}").is_dir():
            return runtime

        _logger.info(
            "%s console proxy dead or missing for lab=%s node=%s (old_pid=%s); respawning",
            mode,
            lab_id,
            node_id,
            proxy_pid,
        )

        if proxy_pid:
            try:
                host_net.console_proxy_stop(int(proxy_pid))
            except Exception:
                pass

        try:
            new_pid = host_net.console_proxy_start(
                node_pid=int(container_pid),
                listen_port=listen_port,
                target_port=self._docker_container_console_port(console_mode, node_extras or {}),
                log_id=host_net.console_proxy_log_id(lab_id, node_id, mode),
            )
        except Exception as exc:
            _logger.warning(
                "%s console proxy respawn failed for lab=%s node=%s: %s",
                mode,
                lab_id,
                node_id,
                exc,
            )
            return runtime

        runtime = dict(runtime)
        runtime[pid_key] = new_pid
        key = self._key(lab_id, node_id)
        with self._lock:
            self._registry[key] = runtime
        self._persist_runtime(runtime)
        _logger.info(
            "%s console proxy respawned for lab=%s node=%s new_pid=%s",
            mode,
            lab_id,
            node_id,
            new_pid,
        )
        return runtime

    def stream_logs(self, lab_id: str, node_id: int, tail: int = 200) -> Iterator[str]:
        if self.remote_placement(lab_id, node_id) is not None:
            # Follow a remote log by polling its tail while it keeps growing.
            previous: list[str] = []
            idle = 0
            while idle < 6:
                current = self.read_logs(lab_id, node_id, tail=tail).splitlines(keepends=True)
                overlap = next(
                    (k for k in range(min(len(previous), len(current)), 0, -1)
                     if previous[-k:] == current[:k]),
                    0,
                )
                if current[overlap:]:
                    idle = 0
                    previous = current
                    yield "".join(current[overlap:])
                else:
                    idle += 1
                time.sleep(1)
            return
        runtime = self._runtime_record(lab_id, node_id, include_stopped=True)
        if not runtime:
            yield ""
            return

        if runtime.get("kind") == "docker":
            yield self._read_docker_logs(runtime, tail=tail)
            return

        log_path = Path(runtime["stdout_log"])
        if not log_path.exists():
            yield ""
            return

        yield self._read_qemu_logs(runtime, tail=tail)
        with log_path.open("r", encoding="utf-8", errors="ignore") as handle:
            handle.seek(0, os.SEEK_END)
            idle_rounds = 0
            while idle_rounds < 30:
                chunk = handle.read()
                if chunk:
                    idle_rounds = 0
                    yield chunk
                else:
                    idle_rounds += 1
                    time.sleep(0.2)

    @classmethod
    def start_heartbeat(cls) -> None:
        """Schedule _heartbeat_loop as a background asyncio task.

        Safe to call from app.startup — creates a task on the running loop.
        """
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        cls._runtime_loop = loop
        loop.create_task(cls._heartbeat_loop())

    @classmethod
    async def _heartbeat_loop(cls) -> None:
        """Periodic reconciliation: polls live runtime state and updates lab.json."""
        while True:
            await asyncio.sleep(_HEARTBEAT_INTERVAL_S)
            try:
                await cls._run_heartbeat_cycle()
            except Exception:
                _logger.exception("heartbeat cycle error")

    @classmethod
    async def _run_heartbeat_cycle(cls) -> None:
        """Single heartbeat cycle: reconcile node.status for all known runtimes."""
        from app.services.lab_service import locked_lab_async  # avoid import cycle at module load
        from app.services.ws_hub import ws_hub

        settings = get_settings()
        labs_dir = settings.LABS_DIR

        # Snapshot registry keys under lock; iterate without holding the lock.
        with cls._lock:
            registry_snapshot = list(cls._registry.items())

        if not registry_snapshot:
            return

        # Build lab_id -> relative filename map by scanning LABS_DIR once per cycle.
        lab_id_to_filename = await runtime_lab_paths(labs_dir)

        for _key, runtime in registry_snapshot:
            lab_id = str(runtime.get("lab_id", "")).strip()
            node_id_raw = runtime.get("node_id")
            if not lab_id or node_id_raw is None:
                continue
            try:
                node_id = int(node_id_raw)
            except (TypeError, ValueError):
                continue

            if runtime.get("lab_cleanup_pending") or cls._is_suppressed(lab_id, node_id):
                continue

            filename = lab_id_to_filename.get(lab_id)
            if not filename:
                continue

            kind = runtime.get("kind", "")
            try:
                is_alive = await asyncio.get_running_loop().run_in_executor(
                    None, cls._check_alive_sync, runtime, kind, settings
                )
            except (TypeError, ValueError, OverflowError):
                _logger.warning(
                    "Ignoring invalid liveness data in runtime file %r", f"{lab_id}-{node_id}.json"
                )
                continue

            # status: 2 = running, 0 = stopped
            expected_status = 2 if is_alive else 0
            reconciled = False

            try:
                # Waits for the lock without blocking the event loop.
                async with locked_lab_async(filename) as lab:
                    if lab_identity(lab.data) != lab_id:
                        continue
                    with cls._lock:
                        if cls._registry.get(_key) is not runtime:
                            continue
                        if is_alive:
                            cls._observed_inactive.discard(_key)
                        else:
                            cls._observed_inactive.add(_key)
                    nodes: dict = lab.data.get("nodes") or {}
                    node = nodes.get(str(node_id))
                    if not isinstance(node, dict):
                        # A node the lab no longer defines has no status to reconcile.
                        current_status = expected_status
                    else:
                        current_status = int(node.get("status", -1))
                        if current_status != expected_status:
                            node["status"] = expected_status
                            # #248: status reconcile is bookkeeping, not an edit —
                            # don't invalidate editors' If-Match tokens.
                            lab.save(bump_revision=False)
                            reconciled = True
            except Exception:
                _logger.exception(
                    "heartbeat: failed to reconcile lab=%s node=%s", lab_id, node_id
                )
                continue

            if reconciled:
                _logger.info(
                    "heartbeat reconciled: lab=%s node=%s status %d -> %d",
                    lab_id, node_id, current_status, expected_status,
                )

            # If the process is dead according to reality, clean up the registry
            # entry — whether or not there was a status to flip (#373). The
            # backend's own start path never writes status=2 to lab.json, so a
            # node started through the API alone gets here with the stored
            # status already 0; skipping the cleanup on that path left a dead
            # record in the registry until something happened to probe that node.
            if is_alive is False:
                await asyncio.to_thread(cls._discard_inactive_runtime, runtime, settings)

            if reconciled:
                try:
                    await publish_runtime_event(
                        ws_hub,
                        labs_dir,
                        lab_id,
                        "node_status_reconciled",
                        {"node_id": node_id, "status": expected_status},
                        path=filename,
                        rev=lab_id,
                    )
                except Exception:
                    _logger.exception(
                        "heartbeat: ws publish failed for lab=%s node=%s", lab_id, node_id
                    )

    # ------------------------------------------------------------------
    # Issue #225 — orphan-process reconciliation
    # ------------------------------------------------------------------
    @classmethod
    def reconcile_orphan_qemu(cls) -> dict[str, int]:
        """Adopt running QEMU processes that the registry does not know about.

        Run once at backend startup. QEMU children survive a backend restart
        when the systemd unit uses ``KillMode=process`` (or when the process
        was simply reparented to PID 1 after a graceful uvicorn exit). On
        the new backend instance the on-disk registry already names them by
        PID; this method is the safety net for the case where the registry
        is empty or stale and a live process is otherwise invisible.

        Identification: every QEMU started by this backend carries
        ``-uuid <lab_id>-<node_id>`` (see :meth:`_build_qemu_base_cmd`).
        We walk ``psutil.process_iter``, match that argv pattern against
        the on-disk lab catalog, and re-register any live PID whose
        ``(lab_id, node_id)`` is not already tracked. Returns a small
        stats dict for logging.
        """
        import logging
        _logger = logging.getLogger("nova-ve")

        settings = get_settings()
        labs_dir = settings.LABS_DIR
        stats = {"adopted": 0, "scanned": 0}
        if not labs_dir.exists():
            return stats

        known: dict[str, dict[int, dict]] = {}
        for lab_file in iter_lab_json_files(labs_dir):
            try:
                raw = json.loads(lab_file.read_text())
            except (OSError, json.JSONDecodeError):
                continue
            lab_id = str(raw.get("id", "")).strip()
            if not lab_id:
                continue
            nodes = raw.get("nodes")
            if not isinstance(nodes, dict):
                continue
            known.setdefault(lab_id, {})
            for nid_str, node in nodes.items():
                if not isinstance(node, dict):
                    continue
                if str(node.get("type", "")) != "qemu":
                    continue
                try:
                    nid = int(nid_str)
                except (TypeError, ValueError):
                    continue
                known[lab_id][nid] = node

        if not any(known.values()):
            return stats

        instance = cls()
        instance._load_registry()
        with cls._lock:
            registered = {key for key in cls._registry.keys()}

        for proc in psutil.process_iter(["pid", "name", "cmdline", "create_time"]):
            stats["scanned"] += 1
            try:
                info = proc.info
                cmdline = info.get("cmdline") or []
                if not cmdline:
                    continue
                # First argv must be qemu-system-* (full path or basename).
                exe_basename = os.path.basename(cmdline[0])
                if not exe_basename.startswith("qemu-system"):
                    continue
                if "-uuid" not in cmdline:
                    continue
                uuid_index = cmdline.index("-uuid")
                if uuid_index + 1 >= len(cmdline):
                    continue
                uuid_value = cmdline[uuid_index + 1]
                if "-" not in uuid_value:
                    continue
                # The uuid we emit is ``<lab_id>-<node_id>``. lab_id may
                # itself contain hyphens, so split from the right.
                candidate_lab, _, candidate_node = uuid_value.rpartition("-")
                try:
                    candidate_node_id = int(candidate_node)
                except ValueError:
                    continue
                node = known.get(candidate_lab, {}).get(candidate_node_id)
                if not node:
                    continue
                key = cls._key(candidate_lab, candidate_node_id)
                if key in registered:
                    continue

                runtime = cls._runtime_from_qemu_cmdline(
                    lab_id=candidate_lab,
                    node_id=candidate_node_id,
                    node=node,
                    cmdline=cmdline,
                    pid=int(info["pid"]),
                    create_time=float(info["create_time"]),
                )

                state_dir = settings.TMP_DIR / "node-runtime"
                try:
                    state_dir.mkdir(parents=True, exist_ok=True)
                    state_path = state_dir / f"{candidate_lab}-{candidate_node_id}.json"
                    tmp_path = state_path.with_suffix(state_path.suffix + ".tmp")
                    tmp_path.write_text(json.dumps(runtime, indent=2))
                    os.replace(tmp_path, state_path)
                except OSError as exc:
                    _logger.warning(
                        "reconcile: failed to persist adopted runtime for %s/%s: %s",
                        candidate_lab, candidate_node_id, exc,
                    )
                    continue

                with cls._lock:
                    cls._registry[key] = runtime
                    cls._observed_inactive.discard(key)
                registered.add(key)

                try:
                    runtime_pids.register(
                        runtime["pid"], "qemu", candidate_lab, candidate_node_id
                    )
                except Exception as exc:  # noqa: BLE001 — registry is best-effort
                    _logger.warning(
                        "reconcile: runtime_pids.register failed for %s/%s pid=%d: %s",
                        candidate_lab, candidate_node_id, runtime["pid"], exc,
                    )

                stats["adopted"] += 1
                _logger.info(
                    "reconcile: adopted orphan QEMU lab=%s node=%s pid=%d",
                    candidate_lab, candidate_node_id, runtime["pid"],
                )
            except (psutil.NoSuchProcess, psutil.AccessDenied, psutil.ZombieProcess):
                continue
            except Exception:  # noqa: BLE001
                _logger.exception("reconcile: unexpected error inspecting pid")
                continue

        return stats

    @staticmethod
    def _runtime_from_qemu_cmdline(
        *,
        lab_id: str,
        node_id: int,
        node: dict[str, Any],
        cmdline: list[str],
        pid: int,
        create_time: float,
    ) -> dict[str, Any]:
        """Best-effort rebuild of a runtime record from a live QEMU's argv.

        Mirrors the shape produced by :meth:`_start_qemu_node`; values that
        cannot be recovered from argv are taken from the node dict or left
        as their safe defaults so subsequent operations (stop/console/qmp)
        can still locate the right resources.
        """
        def _arg_after(flag: str) -> str | None:
            try:
                idx = cmdline.index(flag)
            except ValueError:
                return None
            if idx + 1 >= len(cmdline):
                return None
            return cmdline[idx + 1]

        def _args_after(flag: str) -> list[str]:
            """Every value that follows an occurrence of *flag* (#268 dual-console).

            QEMU maps repeated ``-serial`` flags to serial0, serial1, ... in
            order, and there can be one ``-serial`` plus one ``-vnc`` when the
            node declares both a CLI and a graphical console.
            """
            values: list[str] = []
            for index, token in enumerate(cmdline):
                if token == flag and index + 1 < len(cmdline):
                    values.append(cmdline[index + 1])
            return values

        def _telnet_port(serial_arg: str) -> int:
            # Both bind forms parse: ``telnet::PORT`` and the explicit
            # ``telnet:HOST:PORT`` wildcard bind emitted while external
            # consoles are enabled (#269).
            try:
                tail = serial_arg.split("telnet:", 1)[1]
                return int(tail.rsplit(":", 1)[1].split(",", 1)[0])
            except (IndexError, ValueError):
                return 0

        def _vnc_port(vnc_arg: str) -> int:
            # Display arguments appear as ``:N`` or ``HOST:N`` (wildcard
            # bind while external consoles are enabled, #269).
            try:
                return 5900 + int(vnc_arg.rsplit(":", 1)[1].split(",", 1)[0])
            except (IndexError, ValueError):
                return 0

        console_mode = str(node.get("console", "telnet"))
        second_console_mode = node.get("second_console") or None
        serial_args = _args_after("-serial")
        vnc_args = _args_after("-vnc")

        console_port = 0
        second_console_port: int | None = None

        def _serial_port(serial_arg: str | None) -> int:
            if serial_arg and serial_arg.startswith("telnet:"):
                return _telnet_port(serial_arg)
            return 0

        if len(serial_args) >= 2:
            # Two serial backends: a serial/telnet-family primary plus a
            # telnet secondary (QEMU maps repeated -serial flags to
            # serial0, serial1, ... in order).
            console_port = _serial_port(serial_args[0])
            if second_console_mode == "telnet":
                second_console_port = _serial_port(serial_args[1])
        elif len(vnc_args) >= 2:
            console_port = _vnc_port(vnc_args[0])
            if second_console_mode == "vnc":
                second_console_port = _vnc_port(vnc_args[1])
        elif serial_args and vnc_args:
            # Dual backend (one -serial + one -vnc): the declared primary
            # mode picks its port, the other backend belongs to the
            # secondary console.
            if console_mode == "vnc":
                console_port = _vnc_port(vnc_args[0])
                if second_console_mode == "telnet":
                    second_console_port = _serial_port(serial_args[0])
            else:
                console_port = _serial_port(serial_args[0])
                if second_console_mode == "vnc":
                    second_console_port = _vnc_port(vnc_args[0])
        elif vnc_args:
            # Single backend — adopt it as the primary regardless of the
            # declared mode (historical adoption behavior).
            console_port = _vnc_port(vnc_args[0])
        elif serial_args:
            console_port = _serial_port(serial_args[0])

        qmp_socket = ""
        qmp_arg = _arg_after("-qmp")
        if qmp_arg and qmp_arg.startswith("unix:"):
            qmp_socket = qmp_arg.split("unix:", 1)[1].split(",", 1)[0]

        overlay_path = ""
        for arg in cmdline:
            if arg.startswith("file=") and ".qcow2" in arg:
                overlay_path = arg.split("=", 1)[1].split(",", 1)[0]
                break

        machine_arg = _arg_after("-machine") or ""
        machine = ""
        if machine_arg:
            for token in machine_arg.split(","):
                if token.startswith("type="):
                    machine = token.split("=", 1)[1]
                    break
            else:
                machine = machine_arg.split(",", 1)[0]

        try:
            quota_cpu = _command_quota_cpu(cmdline, node)
        except NodeRuntimeError:
            quota_cpu = None
        try:
            quota_ram = _command_quota_ram(cmdline, node)
        except NodeRuntimeError:
            quota_ram = None

        return {
            "lab_id": lab_id,
            "node_id": node_id,
            "kind": "qemu",
            "name": node.get("name"),
            "quota_cpu": quota_cpu,
            "quota_ram": quota_ram,
            "console": console_mode,
            "console_port": console_port,
            "second_console": second_console_mode,
            "second_console_port": second_console_port,
            "pid": pid,
            "pid_create_time": create_time,
            "overlay_path": overlay_path,
            "qmp_socket": qmp_socket,
            "command": list(cmdline),
            "machine": machine,
            "boot_ethernet": int(node.get("ethernet", 0)),
            "adopted": True,
        }

    # ------------------------------------------------------------------
    # US-402 — Discovery cadence
    # ------------------------------------------------------------------
    @classmethod
    def start_discovery(cls) -> None:
        """Schedule ``_discovery_loop`` as a background asyncio task.

        Mirrors :meth:`start_heartbeat` — safe to call from app startup.
        Sandbox mode (#253): skipped entirely — the loop cross-references
        kernel-side bridge state, which is meaningless (and noisy) in the
        UI sandbox where no host network objects exist.
        """
        if host_net.sandbox_mode():
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        loop.create_task(cls._discovery_loop())

    @classmethod
    async def _discovery_loop(cls) -> None:
        """Periodic discovery: walks kernel-side bridge state and emits
        ``link_divergent`` WS events for declared links whose running node's
        interface is missing from the lab's bridges.

        Cadence is read from ``get_settings().DISCOVERY_CADENCE_SECONDS``
        on every iteration so live config edits land within one cycle
        (operators clear the ``get_settings`` lru_cache via reload).
        """
        while True:
            cadence = max(5, int(get_settings().DISCOVERY_CADENCE_SECONDS))
            await asyncio.sleep(cadence)
            try:
                await cls._run_discovery_cycle()
            except Exception:
                _discovery_logger.exception("discovery cycle error")

    @classmethod
    async def _run_discovery_cycle(cls) -> None:
        """Single discovery cycle: scan every lab.json's network bridges and
        publish ``link_divergent`` / ``link_divergence_cleared`` events for
        declared links whose running node's interface is missing.
        """
        from app.services.ws_hub import ws_hub

        settings = get_settings()
        labs_dir = settings.LABS_DIR.resolve()
        lab_paths = await runtime_lab_paths(labs_dir)
        # Forget divergence state for labs no longer on disk (deleted, or
        # dropped as duplicate/unreadable) so the map cannot grow forever.
        for stale_lab_id in set(cls._divergent_links) - set(lab_paths):
            cls._divergent_links.pop(stale_lab_id, None)
        for lab_id, lab_path in lab_paths.items():
            data = await asyncio.to_thread(read_canonical_lab, labs_dir, labs_dir / lab_path)
            if data is None or lab_identity(data) != lab_id:
                continue
            try:
                await cls._discover_lab(lab_id, data, ws_hub, lab_path)
            except Exception:
                _discovery_logger.exception(
                    "discovery: failed lab=%s", lab_id
                )

    @classmethod
    async def _discover_lab(
        cls, lab_id: str, lab_data: dict[str, Any], ws_hub: Any, lab_path: str
    ) -> None:
        """Scan bridges for one lab and publish ``link_divergent`` WS events
        for ``links[]`` entries whose declared veth/TAP is NOT present on any
        of this lab's bridges (US-404).

        Kernel-side bridge members with no declared link are not reported:
        the old ``discovered_link`` "promote to declared link" suggestion was
        removed, so an interface left on a bridge after its link is deleted
        no longer shows up as a suggested link.

        Lease respect: links currently in a transition lease (in-flight
        hot-plug from US-204b) are NOT flagged.  We import
        ``transition_lease`` lazily so this module remains importable
        before US-204b lands; missing module is treated as "no leases".

        Generation token (US-403 MEDIUM-3): increment the per-lab counter at
        the very start of every call.  Every event emitted within this call
        carries the same ``generation`` value.  The frontend rejects events
        whose ``generation`` is <= the generation recorded in the last
        ``lab_topology`` snapshot — this is the producer-side guarantee that
        stale events from a previous cycle are never silently accepted.
        """
        gen = cls._discovery_generation.get(lab_id, 0) + 1
        cls._discovery_generation[lab_id] = gen

        networks = lab_data.get("networks") or {}
        if not isinstance(networks, dict) or not networks:
            # No bridges to scan; still retire warnings from earlier cycles.
            await cls._publish_divergent_links(
                lab_id=lab_id,
                lab_path=lab_path,
                lab_data=lab_data,
                kernel_members=set(),
                is_leased=None,
                ws_hub=ws_hub,
                generation=gen,
            )
            return

        # Optional lease check (US-204b).  When the module isn't present
        # we degrade to "no leases" rather than failing the cycle.
        try:
            from app.services import transition_lease  # type: ignore
            is_leased = getattr(transition_lease, "is_leased", None)
        except Exception:
            is_leased = None

        # Aggregate kernel-side bridge members across this lab so the
        # divergent-link check (US-404) below can answer "does the kernel
        # have any veth/TAP for this declared link?" without a second
        # bridge-scan pass.
        kernel_members: set[str] = set()

        for network_id_raw, network in networks.items():
            if not isinstance(network, dict):
                continue
            try:
                network_id = int(network_id_raw)
            except (TypeError, ValueError):
                continue

            runtime = network.get("runtime") or {}
            bridge = runtime.get("bridge_name") if isinstance(runtime, dict) else None
            if not bridge:
                # US-401 may not have populated this yet — derive on the fly.
                try:
                    bridge = host_net.bridge_name(*bridge_identity(lab_id, network_id, network))
                except Exception:
                    continue

            try:
                members = await asyncio.get_running_loop().run_in_executor(
                    None, cls._bridge_members_sync, bridge
                )
            except Exception:
                _discovery_logger.exception(
                    "discovery: bridge_link failed bridge=%s", bridge
                )
                continue

            kernel_members.update(members)

        # ------------------------------------------------------------------
        # US-404 — Divergent links (declared in lab.json but kernel says no)
        # ------------------------------------------------------------------
        await cls._publish_divergent_links(
            lab_id=lab_id,
            lab_path=lab_path,
            lab_data=lab_data,
            kernel_members=kernel_members,
            is_leased=is_leased,
            ws_hub=ws_hub,
            generation=gen,
        )

    @classmethod
    async def _publish_divergent_links(
        cls,
        *,
        lab_id: str,
        lab_path: str,
        lab_data: dict[str, Any],
        kernel_members: set[str],
        is_leased: Callable[..., bool] | None,
        ws_hub: Any,
        generation: int = 0,
    ) -> None:
        """For each entry in ``links[]`` whose declared veth/TAP host-side
        name is missing from ``kernel_members``, publish a
        ``link_divergent`` WS event with payload ``{link_id, lab_id, reason,
        last_checked}``.

        Only links whose node is running are checked: a stopped node owns no
        host interfaces. A link the previous cycle reported divergent and
        this one does not gets a ``link_divergence_cleared`` event
        ``{link_id, lab_id, generation}`` so the canvas drops its warning.

        Lease respect: a link currently held by ``transition_lease.is_leased``
        is in the middle of a hot-plug operation and MUST NOT be flagged
        divergent.
        """
        links = lab_data.get("links") or []
        if not isinstance(links, list):
            links = []
        networks = lab_data.get("networks") or {}
        if not isinstance(networks, dict):
            networks = {}

        from datetime import datetime, timezone

        last_checked = datetime.now(timezone.utc).isoformat()
        running: dict[int, bool] = {}
        divergent_now: set[str] = set()

        for link in links:
            if not isinstance(link, dict):
                continue
            link_id = link.get("id")
            if not isinstance(link_id, str) or not link_id:
                continue
            endpoint = _link_node_endpoint(link)
            if endpoint is None:
                continue
            node_id, iface_idx, network_id = endpoint
            # External ``pnet*`` networks have no lab bridge for the scan to
            # find the node's interface on, so they can never match.
            network = networks.get(str(network_id))
            if not isinstance(network, dict) or str(network.get("type", "")).startswith("pnet"):
                continue

            try:
                veth_iface = host_net.veth_host_name(lab_id, node_id, iface_idx)
                tap_iface = host_net.tap_name(lab_id, node_id, iface_idx)
            except Exception:
                continue

            # If either the veth host-end OR the TAP exists on any bridge
            # this lab owns, the kernel state is consistent — not divergent.
            if veth_iface in kernel_members or tap_iface in kernel_members:
                continue

            # A stopped node owns no host interfaces, so its links are
            # expected to be absent from the kernel, not divergent.
            if node_id not in running:
                try:
                    running[node_id] = await asyncio.wait_for(
                        asyncio.to_thread(cls._node_is_running, lab_id, node_id),
                        timeout=_DIVERGENCE_LIVENESS_TIMEOUT_SECONDS,
                    )
                except asyncio.TimeoutError:
                    # A hung Docker daemon must not stall discovery for every
                    # lab; an unanswerable node is not reported either way.
                    running[node_id] = False
            if not running[node_id]:
                continue

            # Lease respect — skip if a hot-plug is currently in flight for
            # this link.  We probe by both the link_id and the iface names
            # so leases registered under either key are honored.
            if is_leased is not None:
                leased = False
                for lease_key in (link_id, veth_iface, tap_iface):
                    try:
                        if is_leased(lab_id=lab_id, link_id=lease_key):
                            leased = True
                            break
                    except Exception:
                        continue
                if leased:
                    # Mid hot-plug: keep the previous verdict, publish nothing.
                    if link_id in cls._divergent_links.get(lab_id, ()):
                        divergent_now.add(link_id)
                    continue

            divergent_now.add(link_id)
            payload = {
                "link_id": link_id,
                "lab_id": lab_id,
                "reason": "declared in lab.json but no matching veth/TAP found in kernel",
                "last_checked": last_checked,
                "generation": generation,
            }
            try:
                await publish_runtime_event(
                    ws_hub, get_settings().LABS_DIR, lab_id, "link_divergent", payload, path=lab_path,
                )
            except Exception:
                _discovery_logger.exception(
                    "discovery: ws publish failed lab=%s link_id=%s",
                    lab_id, link_id,
                )

        previous = cls._divergent_links.get(lab_id, set())
        if divergent_now:
            cls._divergent_links[lab_id] = divergent_now
        else:
            cls._divergent_links.pop(lab_id, None)
        for link_id in sorted(previous - divergent_now):
            try:
                await publish_runtime_event(
                    ws_hub,
                    get_settings().LABS_DIR,
                    lab_id,
                    "link_divergence_cleared",
                    {"link_id": link_id, "lab_id": lab_id, "generation": generation},
                    path=lab_path,
                )
            except Exception:
                _discovery_logger.exception(
                    "discovery: ws publish failed lab=%s link_id=%s",
                    lab_id, link_id,
                )

    @classmethod
    def _node_is_running(cls, lab_id: str, node_id: int) -> bool:
        """True when the node has a live runtime record, i.e. it should own
        host interfaces. Blocking (may ask Docker), so call it off-loop."""
        try:
            return cls()._runtime_record(lab_id, node_id) is not None
        except Exception:
            return False

    @staticmethod
    def _bridge_members_sync(bridge: str) -> list[str]:
        """Run ``bridge link show master <bridge>`` and return member names.

        Returns ``[]`` on any failure so the discovery cycle never blocks.
        Lines look like ``3: nve12abd1i0h@if4: <BROADCAST,...> master noveXn1``.
        """
        bridge_bin = shutil.which("bridge") or "/usr/sbin/bridge"
        try:
            proc = subprocess.run(
                [bridge_bin, "link", "show", "master", bridge],
                capture_output=True,
                text=True,
                timeout=5,
            )
        except (FileNotFoundError, subprocess.SubprocessError):
            return []
        if proc.returncode != 0:
            return []
        names: list[str] = []
        for line in proc.stdout.splitlines():
            parts = line.split(":", 2)
            if len(parts) < 2:
                continue
            raw = parts[1].strip().split("@")[0]
            if raw:
                names.append(raw)
        return names

    @staticmethod
    def _check_alive_sync(
        runtime: dict[str, Any], kind: str, settings: Any, quota_mode: bool = False,
    ) -> bool | None:
        """Quota mode also releases verified stopped Docker; heartbeat retains its None metadata state."""
        if kind == "docker":
            import subprocess as _sp
            import shutil as _sh
            docker_binary = _sh.which("docker")
            if not docker_binary:
                docker_binary = "docker"
            container_id = NodeRuntimeService._saved_docker_id(runtime)
            target = container_id or runtime.get("container_name")
            if not target:
                return None
            try:
                result = _sp.run(
                    [
                        docker_binary,
                        "--host",
                        settings.DOCKER_HOST,
                        "container",
                        "inspect",
                        "-f",
                        "{{.State.Running}}",
                        "--",
                        target,
                    ],
                    capture_output=True,
                    text=True,
                    timeout=5,
                )
            except (OSError, subprocess.TimeoutExpired):
                return None
            if result.returncode:
                reason = result.stderr.lower()
                if container_id and ("no such container" in reason or "no such object" in reason):
                    return False
                return None
            state = result.stdout.strip()
            if state == "true":
                return True
            if state == "false":
                return False if quota_mode else None
            return None

        if kind == "dynamips":
            from app.services.runtime.dynamips import DynamipsLauncher

            return DynamipsLauncher.instance().is_alive(runtime)

        # QEMU / other — use psutil
        pid = runtime.get("pid")
        if not pid:
            return None
        try:
            return NodeRuntimeService._cleanup_process(pid, runtime.get("pid_create_time")) is not None
        except NodeRuntimeError:
            return None

    @staticmethod
    def _stop_runtime_proxies(runtime: dict[str, Any]) -> None:
        seen: set[int] = set()
        pids: list[int] = []
        for raw_pid in (
            runtime.get("second_console_proxy_pid"),
            runtime.get("console_proxy_pid"),
            *(runtime.get("forward_proxy_pids") or []),
        ):
            if raw_pid is None:
                continue
            try:
                pid = int(raw_pid)
            except (TypeError, ValueError):
                continue
            if pid > 0 and pid not in seen:
                seen.add(pid)
                pids.append(pid)
        for entry in runtime.get("port_forwards") or []:
            if not isinstance(entry, dict):
                continue
            raw_pid = entry.get("proxy_pid")
            if raw_pid is None:
                continue
            try:
                pid = int(raw_pid)
            except (TypeError, ValueError):
                continue
            if pid > 0 and pid not in seen:
                seen.add(pid)
                pids.append(pid)
        for pid in pids:
            try:
                host_net.console_proxy_stop(pid)
            except Exception:
                pass

    @classmethod
    def _discard_inactive_runtime(cls, runtime: dict[str, Any], settings: Any) -> None:
        """Discard a liveness snapshot only if it still describes the current runtime."""
        lab_id, node_id = runtime["lab_id"], runtime["node_id"]
        key = cls._key(lab_id, node_id)
        state_path = settings.TMP_DIR / "node-runtime" / f"{lab_id}-{node_id}.json"
        with cls._lock:
            if (
                cls._registry.get(key) is not runtime
                or runtime.get("lab_cleanup_pending")
                or runtime.get("kind") in {"dynamips", "iol"}
            ):
                return
            try:
                state_path.unlink(missing_ok=True)
            except OSError:
                return
            cls._registry.pop(key, None)
            cls._observed_inactive.discard(key)
        cls._stop_runtime_proxies(runtime)
        cls._cleanup_oob_netns_runtime(runtime)
        db_url = str(getattr(settings, "GUACAMOLE_DATABASE_URL", "") or "").strip()
        if db_url:
            svc = cls.__new__(cls)
            svc.settings = settings
            svc._clear_guacamole_connection_passwords(str(lab_id), int(node_id))

    def _read_runtime_record(self, state_path: Path, *, require_valid: bool = False) -> dict[str, Any] | None:
        try:
            runtime = json.loads(state_path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return None
        except (OSError, ValueError, RecursionError):
            runtime = None

        if (
            isinstance(runtime, dict)
            and isinstance(runtime.get("lab_id"), str)
            and runtime["lab_id"].strip()
            and type(runtime.get("node_id")) is int
            and state_path == self._state_path(runtime["lab_id"], runtime["node_id"])
            and type(runtime.get("kind")) in (str, type(None))
            and (runtime.get("pid") is None or type(runtime["pid"]) is int and runtime["pid"] >= 0)
            and (
                runtime.get("pid_create_time") is None
                or type(runtime["pid_create_time"]) in (int, float)
                and -sys.float_info.max <= runtime["pid_create_time"] <= sys.float_info.max
            )
            and type(runtime.get("container_name")) in (str, type(None))
            and "\0" not in (runtime.get("container_name") or "")
        ):
            return runtime

        _logger.warning("Ignoring malformed runtime state file %r", state_path.name)
        if require_valid:
            raise NodeRuntimeError("Repair the malformed runtime state before changing this node.")
        return None

    def _load_registry(self) -> None:
        with self._lock:
            if self._loaded:
                return
            for state_file in self.runtime_dir.glob("*.json"):
                runtime = self._read_runtime_record(state_file)
                if runtime is None:
                    continue
                key = self._key(runtime["lab_id"], runtime["node_id"])
                self._registry[key] = runtime
            self._loaded = True

    def _persist_runtime(self, runtime: dict[str, Any]) -> None:
        # Issue #175 (Q2): atomic write via tmpfile + os.replace so a
        # concurrent reader cannot observe a torn JSON. ``os.replace``
        # is atomic on POSIX (rename(2) within the same filesystem).
        state_path = self._state_path(runtime["lab_id"], runtime["node_id"])
        tmp_path = state_path.with_suffix(state_path.suffix + ".tmp")
        tmp_path.write_text(json.dumps(runtime, indent=2))
        os.replace(tmp_path, state_path)

    def _delete_runtime(self, lab_id: str, node_id: int) -> None:
        key = self._key(lab_id, node_id)
        with self._lock:
            self._state_path(lab_id, node_id).unlink(missing_ok=True)
            self._registry.pop(key, None)
            self._observed_inactive.discard(key)

    def _runtime_record(
        self,
        lab_id: str,
        node_id: int,
        include_stopped: bool = False,
        *,
        require_valid: bool = False,
    ) -> dict[str, Any] | None:
        key = self._key(lab_id, node_id)
        with self._lock:
            runtime = self._registry.get(key)
            if not runtime:
                runtime = self._read_runtime_record(
                    self._state_path(lab_id, node_id), require_valid=require_valid
                )
                if runtime is not None:
                    self._registry[key] = runtime

        if not runtime:
            return None

        if include_stopped:
            return runtime

        if runtime.get("lab_cleanup_pending"):
            return None

        if not self._is_runtime_alive(runtime):
            return None
        return runtime

    def _is_runtime_alive(self, runtime: dict[str, Any]) -> bool:
        if runtime.get("kind") == "docker":
            return self._is_docker_running(runtime)

        if runtime.get("kind") == "dynamips":
            # Dynamips VMs have no per-VM pid — the hypervisor is a
            # shared per-host process that owns many VMs. Ask the
            # launcher to query the hypervisor for this VM's status
            # instead of treating the missing pid as "dead".
            from app.services.runtime.dynamips import DynamipsLauncher
            return DynamipsLauncher.instance().is_alive(runtime)

        pid = runtime.get("pid")
        if not pid:
            return False

        try:
            process = psutil.Process(pid)
        except psutil.Error:
            return False

        expected_create_time = runtime.get("pid_create_time")
        if expected_create_time and abs(process.create_time() - expected_create_time) > 1:
            return False
        return process.is_running() and process.status() != psutil.STATUS_ZOMBIE

    @staticmethod
    def _resolve_effective_port_forwards(node: dict[str, Any]) -> list[dict[str, Any]]:
        """Normalize ``extras.port_forwards`` and synthesize default console forwards."""
        from app.schemas.node import validate_node_extras

        node_type = str(node.get("type") or "").strip().lower()
        extras = _node_extras(node)
        raw_rules = extras.get("port_forwards")
        if raw_rules is not None:
            extras_copy = dict(extras)
            try:
                validate_node_extras(
                    extras_copy,
                    node_type=node_type or "qemu",
                    ethernet=int(node.get("ethernet", 0) or 0),
                    second_console=node.get("second_console"),
                )
            except ValueError as exc:
                raise NodeRuntimeError(str(exc)) from exc
            rules = [dict(r) for r in (extras_copy.get("port_forwards") or [])]
        else:
            rules = []

        primary_mode = str(node.get("console") or ("rdp" if node_type == "docker" else "telnet")).strip().lower()
        second_mode = str(node.get("second_console") or "").strip().lower() or None
        is_platform_desktop = node_type == "docker" and _platform_desktop_kind(node) is not None

        by_role: dict[str, dict[str, Any]] = {}
        for idx, rule in enumerate(rules):
            if not str(rule.get("id") or "").strip():
                role = rule.get("console_role")
                rule["id"] = f"console-{role}" if role else f"rule-{idx}"
            rule["protocol"] = str(rule.get("protocol") or "tcp").strip().lower()
            rule["host_port"] = int(rule.get("host_port") or 0)
            rule["target_port"] = int(rule["target_port"])
            rule["target_ip"] = str(rule.get("target_ip") or "").strip()
            role = rule.get("console_role")
            if role in ("primary", "second"):
                by_role[role] = rule

        for role, mode in (("primary", primary_mode), ("second", second_mode)):
            if not mode or role in by_role:
                continue
            if mode in ("ssh", "http", "https") or (mode == "rdp" and not is_platform_desktop):
                rules.append(
                    {
                        "id": f"console-{role}",
                        "protocol": "tcp",
                        "host_port": 0,
                        "target_port": _DEFAULT_CONSOLE_FORWARD_PORTS[mode],
                        "interface_index": None,
                        "target_ip": "",
                        "console_role": role,
                    }
                )
        return rules

    @staticmethod
    def _console_mode_for_role(node: dict[str, Any], role: str | None) -> str | None:
        if role == "primary":
            node_type = str(node.get("type") or "").strip().lower()
            return str(node.get("console") or ("rdp" if node_type == "docker" else "telnet")).strip().lower()
        if role == "second":
            raw = str(node.get("second_console") or "").strip().lower()
            return raw or None
        return None

    @staticmethod
    def _bridge_ipv4_networks_for_forward(
        bridge_name: str,
        *,
        lab_data: dict[str, Any] | None = None,
        network_id: int | None = None,
    ) -> list[tuple[ipaddress.IPv4Network, ipaddress.IPv4Address | None]]:
        nets: list[tuple[ipaddress.IPv4Network, ipaddress.IPv4Address | None]] = []
        try:
            for iface, cidr in host_net.list_ipv4_addrs():
                if iface != bridge_name:
                    continue
                try:
                    iface_ip = ipaddress.IPv4Interface(cidr)
                except ValueError:
                    continue
                nets.append((iface_ip.network, iface_ip.ip))
        except host_net.HostNetError:
            pass
        if nets:
            return nets
        if lab_data and network_id is not None:
            net_rec = (lab_data.get("networks") or {}).get(str(network_id))
            if isinstance(net_rec, dict):
                cfg = net_rec.get("config") or {}
                if isinstance(cfg, dict) and cfg.get("cidr"):
                    try:
                        net = ipaddress.ip_network(str(cfg["cidr"]), strict=False)
                    except ValueError:
                        net = None
                    if isinstance(net, ipaddress.IPv4Network):
                        gw_str = cfg.get("gateway") or cfg.get("dhcp_server")
                        gw_ip: ipaddress.IPv4Address | None = None
                        if gw_str:
                            try:
                                gw_ip = ipaddress.IPv4Address(str(gw_str))
                            except ValueError:
                                gw_ip = None
                        if net_rec.get("type") == "nat_cloud" or bool(gw_ip):
                            nets.append((net, gw_ip))
        return nets

    @staticmethod
    def _validate_target_ip_in_bridge_subnets(
        target_ip: str,
        subnets: list[tuple[ipaddress.IPv4Network, ipaddress.IPv4Address | None]],
        *,
        bridge_name: str,
    ) -> str:
        try:
            addr = ipaddress.IPv4Address(target_ip.strip())
        except ValueError as exc:
            raise NodeRuntimeError(f"Invalid target_ip {target_ip!r}: {exc}") from exc
        if (
            addr.is_loopback
            or addr.is_link_local
            or addr.is_multicast
            or addr.is_unspecified
            or str(addr) == "255.255.255.255"
        ):
            raise NodeRuntimeError(f"Forbidden port_forwards target_ip: {target_ip}")
        all_bridge_ips = {gw_ip for _net, gw_ip in subnets if gw_ip is not None}
        if addr in all_bridge_ips:
            raise NodeRuntimeError(
                f"port_forwards target_ip {target_ip} cannot be bridge gateway IP {addr}."
            )
        for net, _gw_ip in subnets:
            if addr in net:
                if net.prefixlen < 31 and (addr == net.network_address or addr == net.broadcast_address):
                    raise NodeRuntimeError(
                        f"port_forwards target_ip {target_ip} cannot be network or broadcast address."
                    )
                return addr.compressed
        raise NodeRuntimeError(
            f"port_forwards target_ip {target_ip} is outside bridge {bridge_name} host subnet."
        )

    def _plan_qemu_port_forwards(
        self,
        *,
        lab_id: str,
        node: dict[str, Any],
        attachments: list[dict[str, Any]],
        mgmt_info: dict[str, Any] | None,
        effective_rules: list[dict[str, Any]] | None = None,
        lab_data: dict[str, Any] | None = None,
        allocate_ports: bool = True,
    ) -> list[dict[str, Any]]:
        rules = effective_rules if effective_rules is not None else self._resolve_effective_port_forwards(node)
        if not rules:
            return []
        node_interfaces = node.get("interfaces") or []
        attachment_by_index = {int(a["interface_index"]): a for a in attachments}
        mgmt_enabled, _pos, mgmt_idx = self._resolve_mgmt_nic_config(node)
        default_iface = mgmt_idx if (mgmt_enabled and mgmt_idx is not None) else 0

        planned_entries: list[dict[str, Any]] = []
        for rule in rules:
            proto = str(rule.get("protocol") or "tcp").lower()
            role = rule.get("console_role")
            console_mode = self._console_mode_for_role(node, role)
            raw_idx = rule.get("interface_index")
            idx = int(raw_idx) if raw_idx is not None else int(default_iface)
            is_uplink = self._interface_uplink(node_interfaces, idx)
            is_mgmt = mgmt_enabled and mgmt_idx is not None and idx == mgmt_idx

            if is_uplink and not is_mgmt:
                mode = "slirp"
                bind_bridge = None
                target_ip = str(rule.get("target_ip") or "").strip()
            elif is_mgmt:
                if not mgmt_info:
                    raise NodeRuntimeError(
                        "Port forwarding via out-of-band management requires mgmt runtime metadata."
                    )
                mgmt_mode = str(mgmt_info.get("mode") or "dhcp_client")
                explicit_ip = str(rule.get("target_ip") or "").strip()
                if mgmt_mode == "static":
                    mode = "oob_netns"
                    bind_bridge = None
                    oob_netns = str(mgmt_info.get("netns") or "")
                    if not oob_netns:
                        raise NodeRuntimeError("OOB netns is missing for static management port forwarding.")
                    guest_cidr = str(mgmt_info.get("cidr") or "")
                    host_ip = str(mgmt_info.get("host_cidr") or "").split("/", 1)[0]
                    guest_ip = str(mgmt_info.get("ip") or guest_cidr.split("/", 1)[0])
                    if explicit_ip:
                        if not guest_cidr:
                            raise NodeRuntimeError("Static management CIDR is unavailable for port forwarding.")
                        try:
                            guest_iface = ipaddress.IPv4Interface(guest_cidr)
                        except ValueError as exc:
                            raise NodeRuntimeError(f"Invalid static management CIDR {guest_cidr!r}: {exc}") from exc
                        host_addr = ipaddress.IPv4Address(host_ip) if host_ip else None
                        target_ip = self._validate_target_ip_in_bridge_subnets(
                            explicit_ip,
                            [(guest_iface.network, None)],
                            bridge_name=oob_netns,
                        )
                        if host_addr is not None and ipaddress.IPv4Address(target_ip) == host_addr:
                            raise NodeRuntimeError(
                                f"port_forwards target_ip {target_ip} cannot equal mgmt_host_ip {host_addr}."
                            )
                    else:
                        if not guest_ip:
                            raise NodeRuntimeError("Static management IP is unavailable for port forwarding.")
                        target_ip = guest_ip
                elif mgmt_mode == "dhcp_server":
                    mode = "oob_netns"
                    bind_bridge = None
                    oob_netns = str(mgmt_info.get("netns") or "")
                    if not oob_netns:
                        raise NodeRuntimeError("OOB netns is missing for dhcp_server management port forwarding.")
                    override_ip = explicit_ip or str(mgmt_info.get("target_override") or "").strip()
                    if override_ip:
                        from app.schemas.node import validate_mgmt_dhcp_target

                        try:
                            validated = validate_mgmt_dhcp_target(override_ip)
                        except ValueError as exc:
                            raise NodeRuntimeError(str(exc)) from exc
                        target_ip = "" if validated == "gateway" else validated
                    else:
                        target_ip = ""
                else:
                    mode = "proxy"
                    bind_bridge = str(mgmt_info.get("bridge_name") or "")
                    if not bind_bridge:
                        raise NodeRuntimeError("Management bridge is missing for port forwarding.")
                    raw_gw = str(mgmt_info.get("gateway_cidr") or "")
                    raw_mgmt_ip = str(mgmt_info.get("container_ip_cidr") or mgmt_info.get("ip") or "").split("/", 1)[0]
                    if explicit_ip:
                        subnets: list[tuple[ipaddress.IPv4Network, ipaddress.IPv4Address | None]] = []
                        if raw_gw:
                            try:
                                gw_iface = ipaddress.IPv4Interface(raw_gw)
                                subnets.append((gw_iface.network, gw_iface.ip))
                            except ValueError:
                                pass
                        if not subnets:
                            subnets = self._bridge_ipv4_networks_for_forward(bind_bridge)
                        target_ip = self._validate_target_ip_in_bridge_subnets(
                            explicit_ip, subnets, bridge_name=bind_bridge
                        )
                    else:
                        if not raw_mgmt_ip:
                            raise NodeRuntimeError("Management IP is unavailable for port forwarding.")
                        target_ip = raw_mgmt_ip
            elif idx in attachment_by_index:
                attachment = attachment_by_index[idx]
                bind_bridge = str(attachment.get("bridge_name") or "")
                if not re.fullmatch(r"nove[0-9a-f]{4}n\d+", bind_bridge):
                    raise NodeRuntimeError(
                        f"Port forwarding on interface {idx} requires an isolated/NAT lab bridge with a host IPv4 subnet (got {bind_bridge!r}), OOB management, or explicit uplink."
                    )
                subnets = self._bridge_ipv4_networks_for_forward(
                    bind_bridge, lab_data=lab_data, network_id=attachment.get("network_id")
                )
                if not subnets:
                    raise NodeRuntimeError(
                        f"Interface {idx} bridge {bind_bridge} has no host IPv4 subnet; port forwarding requires OOB management, explicit uplink, or a bridge with a host subnet and explicit target_ip."
                    )
                explicit_ip = str(rule.get("target_ip") or "").strip()
                if not explicit_ip:
                    raise NodeRuntimeError(
                        f"Port forwarding on bridged interface {idx} ({bind_bridge}) requires an explicit target_ip in the bridge subnet."
                    )
                target_ip = self._validate_target_ip_in_bridge_subnets(
                    explicit_ip, subnets, bridge_name=bind_bridge
                )
                mode = "proxy"
            else:
                raise NodeRuntimeError(
                    f"Port forwarding on interface {idx} requires OOB management, explicit uplink=true, or a connected bridge with a host IPv4 subnet and target_ip."
                )

            planned_entry: dict[str, Any] = {
                "id": str(rule.get("id") or ""),
                "protocol": proto,
                "requested_host_port": int(rule.get("host_port") or 0),
                "host_port": 0,
                "target_port": int(rule["target_port"]),
                "interface_index": idx,
                "target_ip": target_ip,
                "bind_bridge": bind_bridge,
                "console_role": role,
                "console_mode": console_mode,
                "proxy_pid": None,
                "mode": mode,
            }
            if mode == "oob_netns" and mgmt_info:
                planned_entry["oob_netns"] = str(mgmt_info.get("netns") or "")
                if mgmt_info.get("mode") == "dhcp_server":
                    planned_entry["oob_dhcp_lease"] = True
            planned_entries.append(planned_entry)
        if allocate_ports:
            for item in planned_entries:
                if item["requested_host_port"] > 0:
                    item["host_port"] = self._allocate_forward_port(
                        item["protocol"],
                        console_mode=item["console_mode"],
                        requested_port=item["requested_host_port"],
                    )
            for item in planned_entries:
                if item["requested_host_port"] <= 0:
                    item["host_port"] = self._allocate_forward_port(
                        item["protocol"],
                        console_mode=item["console_mode"],
                    )
        else:
            for item in planned_entries:
                item["host_port"] = item["requested_host_port"] or int(item["target_port"])

        for item in planned_entries:
            item.pop("requested_host_port", None)
            item.pop("console_mode", None)
        return planned_entries

    def _apply_qemu_vnc_password(
        self,
        *,
        qmp_path: str,
        password: str,
        retries: int = 20,
        delay_s: float = 0.1,
    ) -> None:
        last_exc: Exception | None = None
        for attempt in range(max(1, retries)):
            try:
                response = self._qmp_command(
                    qmp_path,
                    "set_password",
                    {"protocol": "vnc", "password": password},
                )
                if isinstance(response, dict) and "error" in response:
                    raise NodeRuntimeError(f"QMP set_password rejected: {response['error']}")
                return
            except (NodeRuntimeQMPTimeout, OSError, socket.timeout) as exc:
                last_exc = exc
                if attempt + 1 < retries and delay_s > 0:
                    time.sleep(delay_s)
            except NodeRuntimeError:
                raise
        raise NodeRuntimeError(
            f"Failed to apply QEMU VNC password via QMP within retry window: {last_exc}"
        )

    @staticmethod
    def _terminate_qemu_process_on_rollback(process: Any) -> None:
        pid = int(process.pid)
        try:
            os.killpg(pid, signal.SIGTERM)
        except ProcessLookupError:
            return
        except PermissionError:
            try:
                host_net.qemu_process_signal(pid, "term")
            except Exception:
                pass
        try:
            psutil.Process(pid).wait(timeout=3)
            return
        except psutil.NoSuchProcess:
            return
        except (psutil.Error, psutil.TimeoutExpired):
            pass
        try:
            os.killpg(pid, signal.SIGKILL)
        except ProcessLookupError:
            return
        except PermissionError:
            try:
                host_net.qemu_process_signal(pid, "kill")
            except Exception:
                pass
        try:
            psutil.Process(pid).wait(timeout=2)
        except (psutil.Error, psutil.TimeoutExpired):
            pass

    @staticmethod
    def _qemu_host_mtu(nic_model: str, bridge: str | None) -> int | None:
        """#436: MTU to advertise to a guest NIC on a cross-host network.

        Only virtio-net carries it to the guest (``host_mtu``); other NIC
        models keep their default and must be configured inside the guest.
        """
        if not bridge or not str(nic_model).startswith("virtio-net"):
            return None
        return host_net.cluster_guest_mtu(bridge)

    def _build_qemu_base_cmd(
        self,
        *,
        node: dict[str, Any],
        extras: dict[str, Any],
        lab_id: str,
        qemu_binary: str,
        console_port: int,
        overlay_path: str,
        qmp_path: str,
        tap_names: dict[int, str],
        attachment_by_index: dict[int, dict[str, Any]],
        second_console_mode: str | None = None,
        second_console_port: int | None = None,
        port_forwards: list[dict[str, Any]] | None = None,
        vnc_password_enabled: bool = False,
        qemu_version: str = "",
    ) -> list[str]:
        """Assemble the base QEMU argv (before user extra-args merge)."""
        node_id = int(node["id"])
        machine, max_nics, _ = self._resolve_qemu_machine(node)
        accel = _qemu_accel()
        console_mode = node.get("console", "telnet")
        nic_model = _extra_str(extras, "qemu_nic") or "e1000"
        first_mac = node.get("firstmac") or extras.get("firstmac")
        ethernet_count = int(node.get("ethernet", 0))
        node_interfaces = node.get("interfaces") or []
        iso_path = self._resolve_qemu_iso(node)

        disk_bus = (_extra_str(extras, "disk_bus") or "virtio").lower()

        cmd: list[str] = [
            qemu_binary,
            "-display", "none",
            "-machine", f"type={machine},accel={accel}",
            "-smp", str(node.get("cpu", 1)),
            "-m", str(node.get("ram", 1024)),
            "-name", str(node.get("name", f"node-{node_id}")),
            "-uuid", str(node.get("uuid") or extras.get("uuid") or f"{lab_id}-{node_id}"),
        ]
        if disk_bus == "sata":
            cmd += [
                "-device", "ahci,id=ahci0,bus=pci.0,addr=0x10",
                "-drive", f"file={overlay_path},if=none,id=drive-sata-disk0,format=qcow2,cache=writeback",
                "-device", "ide-hd,bus=ahci0.0,drive=drive-sata-disk0,id=drive-sata-disk0,bootindex=1",
            ]
        elif disk_bus == "ide":
            cmd += ["-drive", f"file={overlay_path},if=ide,cache=writeback,format=qcow2"]
        else:
            cmd += ["-drive", f"file={overlay_path},if=virtio,cache=writeback,format=qcow2"]
        if accel == "kvm":
            cpu_model = (
                "host" if _extra_bool(extras, "nested_virt") else "host,vmx=off,svm=off"
            )
            cmd += ["-cpu", cpu_model]
        else:
            cmd += ["-cpu", "max"]

        forward_roles = {
            str(rule.get("console_role"))
            for rule in (port_forwards or [])
            if isinstance(rule, dict) and rule.get("console_role")
        }
        major_ver = _parse_qemu_major_version(qemu_binary, qemu_version=qemu_version)
        vnc_pw_suffix = ""
        if vnc_password_enabled:
            vnc_pw_suffix = ",password" if (major_ver is not None and major_ver < 5) else ",password=on"

        if "primary" not in forward_roles and console_mode in ("telnet", "serial", "vnc"):
            if console_mode == "vnc":
                cmd += ["-vnc", f"0.0.0.0:{console_port - 5900}{vnc_pw_suffix}"]
            else:
                cmd += ["-serial", f"telnet:0.0.0.0:{console_port},server,nowait"]
        if (
            "second" not in forward_roles
            and second_console_mode in ("telnet", "serial", "vnc")
            and second_console_port
        ):
            if second_console_mode == "vnc":
                cmd += ["-vnc", f"0.0.0.0:{second_console_port - 5900}{vnc_pw_suffix}"]
            else:
                cmd += ["-serial", f"telnet:0.0.0.0:{second_console_port},server,nowait"]
        cmd += ["-qmp", f"unix:{qmp_path},server,nowait"]

        mgmt_enabled, mgmt_pos, mgmt_idx = self._resolve_mgmt_nic_config(node)
        mgmt_tap = host_net.mgmt_tap_name(lab_id, node_id) if mgmt_enabled else None

        slirp_hostfwd_by_idx: dict[int, list[str]] = {}
        for rule in port_forwards or []:
            if isinstance(rule, dict) and rule.get("mode") == "slirp":
                idx = int(rule.get("interface_index", 0))
                proto = str(rule.get("protocol") or "tcp").lower()
                host_port = int(rule["host_port"])
                target_port = int(rule["target_port"])
                slirp_hostfwd_by_idx.setdefault(idx, []).append(
                    f"hostfwd={proto}:0.0.0.0:{host_port}-:{target_port}"
                )

        if machine == "q35" and max_nics > 0:
            for i in range(max_nics):
                slot = i + 1
                cmd += ["-device", f"pcie-root-port,id=rp{i},chassis={slot},slot={slot}"]

        for index in range(ethernet_count):
            if mgmt_enabled and mgmt_idx == index:
                mgmt_mac = self._mgmt_mac(lab_id, node_id, first_mac, index)
                device_args = f"{nic_model},netdev=net{index},mac={mgmt_mac}"
                if machine == "q35" and index < max_nics:
                    device_args += f",bus=rp{index}"
                cmd += [
                    "-netdev", f"tap,id=net{index},ifname={mgmt_tap},script=no,downscript=no",
                    "-device", device_args,
                ]
                continue
            device_args = (
                f"{nic_model},netdev=net{index},mac={self._mac_for_index(first_mac, index)}"
            )
            if machine == "q35" and index < max_nics:
                device_args += f",bus=rp{index}"
            mtu = self._qemu_host_mtu(
                nic_model, (attachment_by_index.get(index) or {}).get("bridge_name")
            )
            if mtu is not None:
                device_args += f",host_mtu={mtu}"

            if self._interface_uplink(node_interfaces, index):
                netdev_arg = f"user,id=net{index}"
                hostfwds = slirp_hostfwd_by_idx.get(index)
                if hostfwds:
                    netdev_arg += "," + ",".join(hostfwds)
                cmd += ["-netdev", netdev_arg, "-device", device_args]
            else:
                tap = tap_names.get(index)
                if tap is None:
                    raise NodeRuntimeError(
                        f"QEMU command build: no TAP provisioned for non-uplink "
                        f"iface {index}; uplink classification likely changed "
                        f"between provisioning and command build."
                    )
                cmd += [
                    "-netdev", f"tap,id=net{index},ifname={tap},script=no,downscript=no",
                    "-device", device_args,
                ]

        if mgmt_enabled and mgmt_idx is not None and mgmt_idx >= ethernet_count:
            mgmt_mac = self._mgmt_mac(lab_id, node_id, first_mac, mgmt_idx)
            device_args = f"{nic_model},netdev=net{mgmt_idx},mac={mgmt_mac}"
            if machine == "q35" and ethernet_count < max_nics:
                device_args += f",bus=rp{ethernet_count}"
            cmd += [
                "-netdev", f"tap,id=net{mgmt_idx},ifname={mgmt_tap},script=no,downscript=no",
                "-device", device_args,
            ]

        boot_order = _extra_str(extras, "boot_order")
        if iso_path:
            cmd += ["-cdrom", str(iso_path)]
        if boot_order or iso_path:
            cmd += ["-boot", f"order={boot_order or 'cd'}"]

        return cmd

    def _start_qemu_node(
        self, lab_data: dict[str, Any], node: dict[str, Any]
    ) -> dict[str, Any]:
        lab_id = self._lab_id(lab_data)
        node_id = int(node["id"])
        from app.services.runtime_mutex import runtime_mutex

        with runtime_mutex.acquire_node_sync(lab_id, node_id), self._reserve_console_ports():
            return self._start_qemu_node_locked(lab_data, node, lab_id, node_id)

    def _start_qemu_node_locked(
        self,
        lab_data: dict[str, Any],
        node: dict[str, Any],
        lab_id: str,
        node_id: int,
    ) -> dict[str, Any]:
        """Body of :meth:`_start_qemu_node`. Caller holds the per-(lab, node) mutex."""
        extras = _node_extras(node)
        architecture = _extra_str(extras, "architecture") or "x86_64"
        qemu_version = _extra_str(extras, "qemu_version")
        qemu_binary = self._resolve_qemu_binary(architecture, version=qemu_version)
        if not qemu_binary:
            if qemu_version:
                raise NodeRuntimeError(
                    f"QEMU version {qemu_version} is not installed on this host "
                    f"(no binary at {qemu_versions.version_binary(qemu_version, architecture)}). "
                    f"Install the nova-ve-qemu-{qemu_version} package or clear the "
                    f"node's QEMU version override."
                )
            raise NodeRuntimeError(
                f"QEMU binary not found for arch {architecture}: {self.settings.QEMU_BINARY}"
            )
        machine, max_nics, hotplug_capable = self._resolve_qemu_machine(node)

        attachments = self._qemu_attachments(lab_data, node)
        self._ensure_attachment_bridges(lab_data, attachments)

        work_dir = self._work_dir(lab_id, node_id)
        work_dir.mkdir(parents=True, exist_ok=True)
        overlay_path = self._ensure_qemu_overlay(work_dir, node)
        iso_path = self._resolve_qemu_iso(node)
        stdout_log = work_dir / "stdout.log"
        stderr_log = work_dir / "stderr.log"

        console_mode = node.get("console", "telnet")
        second_console_mode = node.get("second_console") or None
        effective_rules = self._resolve_effective_port_forwards(node)
        forward_roles = {
            str(rule.get("console_role"))
            for rule in effective_rules
            if rule.get("console_role")
        }
        qmp_socket_path = work_dir / "qmp.sock"

        attachment_by_index: dict[int, dict[str, Any]] = {
            int(a["interface_index"]): a for a in attachments
        }
        ethernet_count = int(node.get("ethernet", 0))
        node_interfaces = node.get("interfaces") or []
        mgmt_enabled, mgmt_pos, mgmt_idx = self._resolve_mgmt_nic_config(node)
        first_mac = node.get("firstmac") or extras.get("firstmac")

        mgmt_cfg: dict[str, Any] | None = None
        mgmt_runtime: dict[str, Any] | None = None
        mgmt_tap: str | None = None
        mgmt_mac: str | None = None
        if mgmt_enabled and mgmt_idx is not None:
            mgmt_cfg = self._resolve_mgmt_mode_config(node)
            mgmt_tap = host_net.mgmt_tap_name(lab_id, node_id)
            mgmt_mac = self._mgmt_mac(lab_id, node_id, first_mac, mgmt_idx)
            if mgmt_cfg["mode"] == "dhcp_client":
                mgmt_runtime = {
                    **self._ensure_lab_mgmt_bridge(lab_id, node_id, lab_data),
                    "mode": "dhcp_client",
                }
            elif mgmt_cfg["mode"] == "static":
                mgmt_runtime = {
                    "mode": "static",
                    "bridge_name": host_net.oob_glue_bridge_name(lab_id, node_id),
                    "netns": host_net.oob_netns_name(lab_id, node_id),
                    "host_veth": host_net.oob_veth_host_name(lab_id, node_id),
                    "peer_veth": host_net.oob_veth_peer_name(lab_id, node_id),
                    "host_cidr": mgmt_cfg["host_cidr"],
                    "ip": mgmt_cfg["guest_ip"],
                    "cidr": mgmt_cfg["static_cidr"],
                }
            else:
                target_override = (
                    None if mgmt_cfg["dhcp_target"] == "gateway" else mgmt_cfg["dhcp_target"]
                )
                mgmt_runtime = {
                    "mode": "dhcp_server",
                    "bridge_name": host_net.oob_glue_bridge_name(lab_id, node_id),
                    "netns": host_net.oob_netns_name(lab_id, node_id),
                    "host_veth": host_net.oob_veth_host_name(lab_id, node_id),
                    "peer_veth": host_net.oob_veth_peer_name(lab_id, node_id),
                    "lease_file": str(host_net.oob_lease_path(lab_id, node_id)),
                    "target_override": target_override,
                    "dhcp_target": mgmt_cfg["dhcp_target"],
                }
        planned_forwards = self._plan_qemu_port_forwards(
            lab_id=lab_id,
            node=node,
            attachments=attachments,
            mgmt_info=mgmt_runtime,
            effective_rules=effective_rules,
            lab_data=lab_data,
            allocate_ports=True,
        )
        forward_by_role = {
            str(item["console_role"]): item
            for item in planned_forwards
            if item.get("console_role")
        }
        if "primary" in forward_by_role:
            console_port = int(forward_by_role["primary"]["host_port"])
        else:
            console_port = self._allocate_console_port(console_mode)
        second_console_port: int | None = None
        if second_console_mode:
            if "second" in forward_by_role:
                second_console_port = int(forward_by_role["second"]["host_port"])
            else:
                second_console_port = self._allocate_console_port(second_console_mode)

        native_vnc = (
            (console_mode == "vnc" and "primary" not in forward_roles)
            or (second_console_mode == "vnc" and "second" not in forward_roles)
        )
        vnc_password_raw = extras.get("vnc_password")
        vnc_password = (
            vnc_password_raw
            if isinstance(vnc_password_raw, str) and vnc_password_raw != ""
            else ""
        )
        vnc_password_enabled = bool(native_vnc and vnc_password)

        provisioned_taps: list[str] = []
        provisioned_oob_bridge: str | None = None
        # #438: a TAP found already present survived an earlier run and may
        # still carry the shaping of a link that is gone since.
        reused_taps: set[int] = set()
        try:
            tap_names: dict[int, str] = {}
            if mgmt_enabled and mgmt_tap and mgmt_runtime:
                mgmt_bridge = mgmt_runtime["bridge_name"]
                if mgmt_runtime.get("mode") in {"static", "dhcp_server"}:
                    if not host_net.bridge_exists(mgmt_bridge):
                        host_net.bridge_add(mgmt_bridge)
                        provisioned_oob_bridge = mgmt_bridge
                    host_net.bridge_guard_apply(mgmt_bridge)
                    host_net.link_up(mgmt_bridge)
                if not host_net.tap_exists(mgmt_tap):
                    host_net.tap_add(mgmt_tap)
                    provisioned_taps.append(mgmt_tap)
                host_net.link_master_any(mgmt_tap, mgmt_bridge)
                host_net.link_up(mgmt_tap)

            for index in range(ethernet_count):
                if mgmt_enabled and mgmt_idx == index:
                    continue
                if self._interface_uplink(node_interfaces, index):
                    continue
                tap = host_net.tap_name(lab_id, node_id, index)
                if not host_net.tap_exists(tap):
                    host_net.tap_add(tap)
                    provisioned_taps.append(tap)
                else:
                    reused_taps.add(index)
                tap_names[index] = tap
                if index in attachment_by_index:
                    attachment = attachment_by_index[index]
                    bridge = attachment["bridge_name"]
                    host_net.link_master_any(
                        tap, bridge, driver=attachment.get("driver")
                    )
                    host_net.link_up(tap)
                else:
                    try:
                        host_net.link_set_nomaster(tap)
                    except host_net.HostNetError:
                        _logger.debug(
                            "boot loop: link_set_nomaster(%s) returned non-zero — likely already had no master (idempotent)",
                            tap,
                        )
        except Exception:
            for tap in provisioned_taps:
                host_net.try_link_del(tap)
            if provisioned_oob_bridge:
                self._rollback_oob_glue_bridge(provisioned_oob_bridge)
            raise
        # #438: give every TAP the shaping its link's control record asks for,
        # before the guest can send. Best-effort: a host that cannot shape
        # still starts the node, and the saved settings are retried by the
        # next reconcile pass.
        from app.services import lab_link_runtime

        shaped_taps = lab_link_runtime.converge_at_start(
            lab_data, lab_id, node_id, tap_names, reused_taps
        )

        cmd = self._build_qemu_base_cmd(
            node=node,
            extras=extras,
            lab_id=lab_id,
            qemu_binary=qemu_binary,
            console_port=console_port,
            overlay_path=str(overlay_path),
            qmp_path=str(qmp_socket_path),
            tap_names=tap_names,
            attachment_by_index=attachment_by_index,
            second_console_mode=second_console_mode,
            second_console_port=second_console_port,
            port_forwards=planned_forwards,
            vnc_password_enabled=vnc_password_enabled,
            qemu_version=qemu_version,
        )
        # Compute the NIC indices whose guest carrier starts OFF for the
        # post-spawn QMP set_link calls. Issue #174: every non-uplink iface
        # has a TAP, so distinguish by the attachment map (declared link to a
        # network) — not by tap_names. #438: a connected NIC whose link
        # control holds its carrier down starts off as well.
        held_down = lab_link_runtime.held_down_interfaces(lab_data, node_id)
        unconnected_nic_indices = self._unconnected_boot_nic_indices(
            ethernet_count=ethernet_count,
            node_interfaces=node_interfaces,
            attachment_by_index=attachment_by_index,
            mgmt_nic_index=mgmt_idx if mgmt_enabled else None,
            held_down=held_down,
        )
        # US-301: in-flight slot reservations for hot-plug race-window only
        # (between slot-pick and device_add visibility in query-pci).
        # Boot-time occupancy is detected live via query-pci; pre-seeding
        # this list would mark every slot occupied and block all hot-adds.
        allocated_slots: list[int] = []
        if (
            mgmt_enabled
            and mgmt_idx is not None
            and mgmt_idx >= ethernet_count
            and machine == "q35"
            and ethernet_count < max_nics
        ):
            allocated_slots.append(ethernet_count)
        extra_args = _extra_str(extras, "qemu_options")
        try:
            cmd = _merge_qemu_args(cmd, extra_args)
        except ValueError as exc:
            for tap in provisioned_taps:
                host_net.try_link_del(tap)
            if provisioned_oob_bridge:
                self._rollback_oob_glue_bridge(provisioned_oob_bridge)
            raise NodeRuntimeError(f"Invalid qemu_options: {exc}") from exc

        try:
            with stdout_log.open("ab") as stdout_handle, stderr_log.open("ab") as stderr_handle:
                process = subprocess.Popen(
                    cmd,
                    cwd=work_dir,
                    stdin=subprocess.DEVNULL,
                    stdout=stdout_handle,
                    stderr=stderr_handle,
                    start_new_session=True,
                )
        except Exception:
            for tap in provisioned_taps:
                host_net.try_link_del(tap)
            if provisioned_oob_bridge:
                self._rollback_oob_glue_bridge(provisioned_oob_bridge)
            raise

        time.sleep(0.1)
        if process.poll() is not None:
            error = self._tail_text(stderr_log, 40) or self._tail_text(stdout_log, 40)
            for tap in provisioned_taps:
                host_net.try_link_del(tap)
            if provisioned_oob_bridge:
                self._rollback_oob_glue_bridge(provisioned_oob_bridge)
            raise NodeRuntimeError(error or "QEMU exited immediately after start")
        process_info = psutil.Process(process.pid)

        if unconnected_nic_indices:
            qmp_path = str(qmp_socket_path)
            for unconnected_index in unconnected_nic_indices:
                args = {"name": f"net{unconnected_index}", "up": False}
                for attempt in range(2):
                    try:
                        self._qmp_command(qmp_path, "set_link", args)
                        break
                    except Exception:  # noqa: BLE001 — best-effort
                        if attempt == 0:
                            time.sleep(0.1)

        try:
            runtime_pids.register(process.pid, "qemu", lab_id, node_id)
        except Exception as exc:
            self._terminate_qemu_process_on_rollback(process)
            for tap in provisioned_taps:
                host_net.try_link_del(tap)
            if provisioned_oob_bridge:
                self._rollback_oob_glue_bridge(provisioned_oob_bridge)
            raise NodeRuntimeError(
                f"Failed to register QEMU PID in runtime registry: {exc}"
            ) from exc

        forward_proxy_pids: list[int] = []
        oob_netns_created = False
        dhcp_client_pid: int | None = None
        try:
            if mgmt_enabled and mgmt_runtime and mgmt_runtime.get("mode") in {"static", "dhcp_server"}:
                oob_netns_created = True
                is_dhcp = mgmt_runtime["mode"] == "dhcp_server"
                dhcp_client_pid = host_net.oob_netns_setup(
                    mgmt_runtime["netns"],
                    mgmt_runtime["bridge_name"],
                    mgmt_runtime["host_veth"],
                    mgmt_runtime["peer_veth"],
                    int(process.pid),
                    host_cidr=mgmt_runtime["host_cidr"] if not is_dhcp else None,
                    dhcp_client=is_dhcp,
                    dhcp_target=mgmt_runtime["dhcp_target"] if is_dhcp else None,
                )
            if vnc_password_enabled:
                self._apply_qemu_vnc_password(
                    qmp_path=str(qmp_socket_path),
                    password=vnc_password,
                )
            for idx, entry in enumerate(planned_forwards):
                entry_mode = entry.get("mode")
                if entry_mode == "proxy":
                    proxy_pid = host_net.console_proxy_start(
                        node_pid=0,
                        listen_port=int(entry["host_port"]),
                        target_port=int(entry["target_port"]),
                        log_id=host_net.console_proxy_log_id(
                            lab_id, node_id, f"pf-{entry.get('id') or idx}"
                        ),
                        protocol=str(entry["protocol"]),
                        target_ip=str(entry["target_ip"]),
                        bind_bridge=str(entry["bind_bridge"]),
                        watch_pid=int(process.pid),
                    )
                elif entry_mode == "oob_netns":
                    proxy_pid = host_net.console_proxy_start(
                        node_pid=0,
                        listen_port=int(entry["host_port"]),
                        target_port=int(entry["target_port"]),
                        log_id=host_net.console_proxy_log_id(
                            lab_id, node_id, f"pf-{entry.get('id') or idx}"
                        ),
                        protocol=str(entry["protocol"]),
                        target_ip=str(entry.get("target_ip") or "") or None,
                        bind_bridge=None,
                        watch_pid=int(process.pid),
                        oob_netns=str(entry["oob_netns"]),
                        lease_mode=bool(entry.get("oob_dhcp_lease")),
                    )
                else:
                    continue
                entry["proxy_pid"] = proxy_pid
                if proxy_pid:
                    forward_proxy_pids.append(int(proxy_pid))
        except Exception as exc:
            for proxy_pid in forward_proxy_pids:
                try:
                    host_net.console_proxy_stop(proxy_pid)
                except Exception:
                    pass
            self._terminate_qemu_process_on_rollback(process)
            self._unregister_pid(process.pid)
            oob_cleanup_ok = False
            if oob_netns_created and mgmt_runtime:
                try:
                    host_net.oob_netns_cleanup(
                        mgmt_runtime["netns"],
                        mgmt_runtime["bridge_name"],
                        mgmt_runtime["host_veth"],
                    )
                    oob_cleanup_ok = True
                except Exception:
                    pass
            for tap in provisioned_taps:
                host_net.try_link_del(tap)
            if provisioned_oob_bridge and not oob_cleanup_ok:
                self._rollback_oob_glue_bridge(provisioned_oob_bridge)
            if isinstance(exc, NodeRuntimeError):
                raise
            raise NodeRuntimeError(f"QEMU port forward/VNC setup failed: {exc}") from exc
        forward_by_role = {
            str(item["console_role"]): item
            for item in planned_forwards
            if item.get("console_role")
        }
        console_proxy_pid = (
            forward_by_role["primary"].get("proxy_pid")
            if "primary" in forward_by_role
            else None
        )
        second_console_proxy_pid = (
            forward_by_role["second"].get("proxy_pid")
            if "second" in forward_by_role
            else None
        )

        return {
            "lab_id": lab_id,
            "node_id": node_id,
            "kind": "qemu",
            "name": node.get("name"),
            "console": console_mode,
            "console_port": console_port,
            "console_proxy_pid": console_proxy_pid,
            "second_console": second_console_mode,
            "second_console_port": second_console_port,
            "second_console_proxy_pid": second_console_proxy_pid,
            "port_forwards": planned_forwards,
            "forward_proxy_pids": forward_proxy_pids,
            "pid": process.pid,
            "pid_create_time": process_info.create_time(),
            "overlay_path": str(overlay_path),
            "cdrom_path": str(iso_path) if iso_path else None,
            "work_dir": str(work_dir),
            "stdout_log": str(stdout_log),
            "stderr_log": str(stderr_log),
            "qmp_socket": str(qmp_socket_path),
            "command": cmd,
            "machine": machine,
            "qemu_binary": qemu_binary,
            "qemu_version": qemu_version or qemu_versions.default_version(),
            "max_nics": max_nics,
            "boot_ethernet": ethernet_count,
            "hotplug_capable": hotplug_capable,
            "allocated_slots": allocated_slots,
            "mgmt_nic_index": mgmt_idx if mgmt_enabled else None,
            "mgmt_tap_name": mgmt_tap,
            "mgmt": self._build_qemu_mgmt_record(
                mgmt_idx=mgmt_idx,
                mgmt_runtime=mgmt_runtime,
                mgmt_mac=mgmt_mac,
                mgmt_tap=mgmt_tap,
                dhcp_client_pid=dhcp_client_pid,
            ) if (mgmt_runtime and mgmt_enabled and mgmt_idx is not None) else None,
            # #438: TAPs left with a netem qdisc, so a later attach clears it.
            "shaped_taps": shaped_taps,
            # Issue #174: stop-time sweep needs every boot TAP, even those
            # we did not create this start (e.g. orphans recovered from a
            # prior run). ``tap_names.values()`` contains all of them;
            # ``provisioned_taps`` only newly-created.
            "tap_names": list(tap_names.values()) + ([mgmt_tap] if mgmt_tap else []),
            "interface_attachments": [
                {
                    "interface_index": a["interface_index"],
                    "network_id": a["network_id"],
                    "bridge_name": a["bridge_name"],
                    "tap_name": tap_names.get(int(a["interface_index"])),
                }
                for a in attachments
            ],
            "started_at": time.time(),
        }
    def qemu_command_preview(
        self, lab_data: dict[str, Any], node_id: int
    ) -> dict[str, Any]:
        """Return an annotated token list for the QEMU command of *node_id*.

        Running nodes: tokens come from the recorded command and are all
        marked ``"actual"`` (authoritative from the live process).

        Stopped nodes: performs a dry-run command assembly (no TAPs created,
        placeholder paths for overlay/sockets) and marks each token as
        ``"default"`` or ``"user"`` depending on whether the token's flag was
        supplied in ``extras.qemu_options``.
        """
        entry = self._routed(lab_data, node_id)
        if entry is not None:
            with self._cluster_errors():
                return self._cluster().query("qemu_preview", entry, lab=lab_data)
        node = (lab_data.get("nodes") or {}).get(str(node_id))
        if node is None:
            raise NodeRuntimeError(f"Node {node_id} not found in lab.")
        if node.get("type") not in ("qemu",):
            raise NodeRuntimeError("QEMU command preview is only available for QEMU nodes.")

        lab_id = self._lab_id(lab_data)
        runtime = self._runtime_record(lab_id, node_id, include_stopped=False)

        if runtime and runtime.get("kind") == "qemu":
            actual_cmd: list[str] = runtime.get("command") or []
            return {
                "tokens": [{"token": tok, "source": "actual"} for tok in actual_cmd],
                "running": True,
            }

        # ── Stopped node: dry-run ─────────────────────────────────────────
        extras = _node_extras(node)
        architecture = _extra_str(extras, "architecture") or "x86_64"
        qemu_version = _extra_str(extras, "qemu_version")
        qemu_binary = self._resolve_qemu_binary(architecture, version=qemu_version) or (
            f"qemu-system-{architecture}"
        )

        ethernet_count = int(node.get("ethernet", 0))
        attachments = self._qemu_attachments(lab_data, node)
        attachment_by_index: dict[int, dict[str, Any]] = {
            int(a["interface_index"]): a for a in attachments
        }
        node_interfaces = node.get("interfaces") or []
        mgmt_enabled, _pos, mgmt_idx = self._resolve_mgmt_nic_config(node)
        tap_names = {
            index: host_net.tap_name(lab_id, node_id, index)
            for index in range(ethernet_count)
            if not self._interface_uplink(node_interfaces, index)
            and not (mgmt_enabled and mgmt_idx == index)
        }
        effective_rules = self._resolve_effective_port_forwards(node)
        preview_forwards: list[dict[str, Any]] = []
        for rule in effective_rules:
            raw_idx = rule.get("interface_index")
            eff_idx = (
                int(raw_idx)
                if raw_idx is not None
                else (mgmt_idx if mgmt_enabled and mgmt_idx is not None else 0)
            )
            is_mgmt_iface = mgmt_enabled and mgmt_idx is not None and eff_idx == mgmt_idx
            if self._interface_uplink(node_interfaces, eff_idx) and not is_mgmt_iface:
                mode = "slirp"
            elif is_mgmt_iface and _extra_str(extras, "mgmt_mode", "dhcp_client").lower() in {"static", "dhcp_server"}:
                mode = "oob_netns"
            else:
                mode = "proxy"
            role = rule.get("console_role")
            role_mode = self._console_mode_for_role(node, role)
            requested_host = int(rule.get("host_port") or 0)
            placeholder_host = (
                requested_host
                if requested_host > 0
                else (_console_port_range(role_mode)[0] if role_mode else _port_forward_range()[0])
            )
            preview_forwards.append(
                {
                    **rule,
                    "mode": mode,
                    "host_port": placeholder_host,
                    "interface_index": eff_idx,
                }
            )
        preview_roles = {
            str(r.get("console_role"))
            for r in preview_forwards
            if r.get("console_role")
        }
        preview_console = str(node.get("console") or "telnet")
        preview_second = node.get("second_console") or None
        preview_vnc_pw = bool(
            (
                (preview_console == "vnc" and "primary" not in preview_roles)
                or (preview_second == "vnc" and "second" not in preview_roles)
            )
            and isinstance(extras.get("vnc_password"), str)
            and extras.get("vnc_password") != ""
        )
        cmd = self._build_qemu_base_cmd(
            node=node,
            extras=extras,
            lab_id=lab_id,
            qemu_binary=qemu_binary,
            console_port=5900,
            overlay_path="<work-dir>/overlay.qcow2",
            qmp_path="<work-dir>/qmp.sock",
            tap_names=tap_names,
            attachment_by_index=attachment_by_index,
            second_console_mode=preview_second,
            second_console_port=5901 if preview_second else None,
            port_forwards=preview_forwards,
            vnc_password_enabled=preview_vnc_pw,
            qemu_version=qemu_version,
        )
        extra_args = _extra_str(extras, "qemu_options")
        try:
            merged_cmd = _merge_qemu_args(cmd, extra_args)
        except ValueError as exc:
            raise NodeRuntimeError(f"Invalid qemu_options: {exc}") from exc

        user_flags: set[str] = set()
        if extra_args:
            try:
                for tok in shlex.split(extra_args):
                    if tok.startswith("-"):
                        user_flags.add(tok)
            except ValueError:
                pass

        tokens: list[dict[str, str]] = []
        current_flag: str | None = None
        for tok in merged_cmd:
            if tok.startswith("-"):
                current_flag = tok
            source = "user" if current_flag in user_flags else "default"
            tokens.append({"token": tok, "source": source})

        return {
            "tokens": tokens,
            "running": False,
            # #278: which emulator this node would boot on right now.
            "qemu_binary": qemu_binary,
            "qemu_version": qemu_version or qemu_versions.default_version(),
            "qemu_version_installed": (
                None
                if not qemu_version
                else qemu_versions.resolve_version_binary(qemu_version, architecture)
                is not None
            ),
        }

    @staticmethod
    def _interface_uplink(interfaces: list[Any], interface_index: int) -> bool:
        """Return True iff the interface's ``extras.uplink`` flag is set.

        SLIRP/user-mode networking is opt-in per interface (US-302). When
        the interface entry has no explicit network attachment, we keep
        the legacy ``-netdev user`` only when the operator has marked the
        interface as an uplink — otherwise the NIC is wired into an
        isolated socket netdev to keep the guest from leaking onto the
        host's outbound network.
        """
        for entry in interfaces or []:
            if not isinstance(entry, dict):
                continue
            if int(entry.get("index", -1)) == int(interface_index):
                extras = entry.get("extras") or {}
                if isinstance(extras, dict) and bool(extras.get("uplink")):
                    return True
                return False
        return False

    def attach_tap_interface(
        self,
        lab_id: str,
        node_id: int,
        interface_index: int,
        bridge: str,
        *,
        driver: str | None = None,
    ) -> bool:
        """Plug a running process-runtime node's TAP (IOL, Dynamips) into
        ``bridge`` and bring it up; the inverse of :meth:`detach_tap_interface`.

        Only a TAP created at boot can be plugged: these runtimes cannot add
        a NIC while running. Returns False (and does nothing) when the TAP
        does not exist, so the interface waits for the next start.
        """
        tap = host_net.tap_name(lab_id, int(node_id), int(interface_index))
        exists, master, _admin_up = host_net.link_state(tap)
        if not exists:
            return False
        if master != bridge:
            host_net.link_master_any(tap, bridge, driver=driver)
        host_net.link_up(tap)
        return True

    def detach_tap_interface(
        self, lab_id: str, node_id: int, interface_index: int, bridge: str
    ) -> bool:
        """Unplug a process-runtime node's TAP (IOL, Dynamips) from ``bridge``.

        These runtimes cannot drop a NIC while running: the TAP stays bound
        to the emulator until the node stops. Taking it off the bridge is
        their hot-detach — the interface still exists but no longer reaches
        the network, like a pulled cable. Only a TAP whose master is
        ``bridge`` is touched. Returns True when the TAP was unplugged.
        """
        tap = host_net.tap_name(lab_id, int(node_id), int(interface_index))
        exists, master, _admin_up = host_net.link_state(tap)
        if not exists or master != bridge:
            return False
        try:
            host_net.link_set_nomaster(tap)
        except host_net.HostNetEINVAL:
            return False  # removed or unplugged concurrently
        return True

    def _ensure_attachment_bridges(
        self, lab_data: dict[str, Any], attachments: list[dict[str, Any]]
    ) -> None:
        """Pre-flight every attachment bridge before a node starts.

        A node-to-node link is backed by a hidden implicit network.
        ``create_link`` only creates that network's bridge when one endpoint
        is already running, so a link drawn between two stopped nodes leaves
        no bridge on the host. That network keeps no bridge when a third
        endpoint or a rename promotes it, and a reboot drops every bridge.

        A network whose only host state is the bridge itself is safe to
        rebuild here: the bridge is created, claimed for this lab and brought
        up if it is admin-down. Networks with more state (DHCP, NAT,
        host-owned or cross-lab bridges) are owned by ``create_network`` and
        the lab-open reconciliation, so a missing one raises
        ``NodeRuntimeError`` before anything is spawned.
        """
        lab_id = self._lab_id(lab_data)
        networks = lab_data.get("networks") or {}
        for attachment in attachments:
            bridge = attachment["bridge_name"]
            network_id = int(attachment["network_id"])
            network = networks.get(str(network_id))
            bridge_only = _bridge_only_network(network)
            exists = host_net.bridge_exists(bridge)
            if exists and not bridge_only:
                continue
            if not bridge_only:
                raise NodeRuntimeError(
                    f"Bridge {bridge} for network_id={network_id} is not present "
                    f"on the host; reopen the lab to reconcile its networks "
                    f"before starting the node."
                )
            owner = bridge_identity(lab_id, network_id, network)
            try:
                if exists:
                    # Claim an unowned bridge, as lab-open reconciliation does.
                    if host_net.bridge_fingerprint_check(bridge, *owner) == "absent":
                        try:
                            host_net.bridge_fingerprint_write(bridge, *owner)
                        except (host_net.HostNetError, OSError):
                            pass
                else:
                    try:
                        host_net.bridge_add(bridge)
                        claim = "absent"
                    except host_net.HostNetEEXIST:
                        # Starts in one lab are serialised by the lab lock, so
                        # the bridge appeared from outside this lab: only
                        # adopt it if it is unclaimed or already ours.
                        claim = host_net.bridge_fingerprint_check(bridge, *owner)
                        if claim == "mismatch":
                            raise NodeRuntimeError(
                                f"Bridge {bridge} for network_id={network_id} "
                                f"belongs to another lab; it was not reused."
                            )
                    if claim == "absent":
                        try:
                            host_net.bridge_fingerprint_write(bridge, *owner)
                        except (host_net.HostNetError, OSError):
                            pass
                # A new bridge is admin-down; its ports would not forward.
                _exists, _master, admin_up = host_net.link_state(bridge)
                if not admin_up:
                    host_net.link_up(bridge)
            except host_net.HostNetError as exc:
                raise NodeRuntimeError(
                    f"Could not prepare bridge {bridge} for "
                    f"network_id={network_id}: {exc}"
                ) from exc

    def _qemu_attachments(
        self, lab_data: dict[str, Any], node: dict[str, Any]
    ) -> list[dict[str, Any]]:
        """Resolve per-interface bridge attachments for a QEMU node.

        Mirrors :meth:`_docker_attachments`: returns
        ``{interface_index, network_id, bridge_name}`` records ordered by
        ``interface_index``. Interfaces with no resolvable network (no
        link, ``pnet`` external network, or missing network record) are
        skipped — those NICs fall back to the SLIRP/opt-in uplink path.
        """
        lab_id = self._lab_id(lab_data)
        networks = lab_data.get("networks", {}) or {}

        node_id = int(node.get("id", 0))
        link_map: dict[int, int] = {}
        for link in lab_data.get("links", []) or []:
            endpoints = (link.get("from") or {}, link.get("to") or {})
            node_endpoint = next(
                (
                    endpoint for endpoint in endpoints
                    if isinstance(endpoint, dict)
                    and "node_id" in endpoint
                    and int(endpoint.get("node_id", -1)) == node_id
                ),
                None,
            )
            network_endpoint = next(
                (
                    endpoint for endpoint in endpoints
                    if isinstance(endpoint, dict) and "network_id" in endpoint
                ),
                None,
            )
            if node_endpoint and network_endpoint:
                interface_index = int(node_endpoint.get("interface_index", 0))
                network_id = int(network_endpoint.get("network_id", 0))
                if network_id:
                    link_map[interface_index] = network_id

        mgmt_enabled, _mgmt_pos, mgmt_idx = (
            self._resolve_mgmt_nic_config(node)
            if node.get("type") == "qemu"
            else (False, "last", None)
        )
        attachments: list[dict[str, Any]] = []
        seen_indices: set[int] = set()
        interfaces = node.get("interfaces") or []
        ethernet_count = int(node.get("ethernet", 0))
        for index, interface in enumerate(interfaces):
            if not isinstance(interface, dict):
                continue
            interface_index = int(interface.get("index", index))
            if mgmt_enabled and mgmt_idx is not None and interface_index == mgmt_idx:
                continue
            if interface_index in seen_indices:
                continue
            network_id = int(interface.get("network_id") or 0)
            if not network_id:
                network_id = link_map.get(interface_index, 0)
            if not network_id:
                continue
            network = networks.get(str(network_id))
            if not isinstance(network, dict):
                continue
            network_type = str(network.get("type", "linux_bridge"))
            if network_type.startswith("pnet"):
                continue
            runtime_record = network.get("runtime") or {}
            bridge = runtime_record.get("bridge_name")
            if not bridge:
                bridge = host_net.bridge_name(*bridge_identity(lab_id, network_id, network))
            seen_indices.add(interface_index)
            attachments.append(
                {
                    "interface_index": interface_index,
                    "network_id": network_id,
                    "bridge_name": bridge,
                    "driver": runtime_record.get("driver"),
                }
            )

        # Also pick up interfaces that exist only via a `links[]` entry
        # (no explicit ``interfaces[]`` record) — the QEMU NIC count is
        # driven by ``ethernet`` and these still need a TAP.
        for interface_index, network_id in link_map.items():
            if interface_index in seen_indices:
                continue
            if mgmt_enabled and mgmt_idx is not None and interface_index == mgmt_idx:
                continue
            if interface_index >= ethernet_count:
                continue
            network = networks.get(str(network_id))
            if not isinstance(network, dict):
                continue
            network_type = str(network.get("type", "linux_bridge"))
            if network_type.startswith("pnet"):
                continue
            runtime_record = network.get("runtime") or {}
            bridge = runtime_record.get("bridge_name")
            if not bridge:
                bridge = host_net.bridge_name(*bridge_identity(lab_id, network_id, network))
            seen_indices.add(interface_index)
            attachments.append(
                {
                    "interface_index": interface_index,
                    "network_id": network_id,
                    "bridge_name": bridge,
                    "driver": runtime_record.get("driver"),
                }
            )

        attachments.sort(key=lambda item: item["interface_index"])
        return attachments

    def _resolve_qemu_machine(self, node: dict[str, Any]) -> tuple[str, int, bool]:
        """Resolve machine type, max_nics, and hotplug capability for a QEMU node.

        Resolution chain (US-301):
        1. ``node.machine_override`` (set by US-202b migration on pre-Wave-7 nodes
           or by an operator opt-in flow) — wins unconditionally.
        2. ``template.capabilities.machine`` from the YAML template — new
           templates default to ``q35``; legacy YAMLs default to ``pc`` via
           ``_default_capabilities`` inferred defaults.
        3. Final fallback ``pc`` if no template can be resolved.

        Returns ``(machine, max_nics, hotplug_capable)``. ``max_nics`` is read
        from the same template's ``capabilities.max_nics`` (default 8).
        """
        override = node.get("machine_override")
        capabilities: dict[str, Any] = {}
        try:
            from app.services.template_service import (  # local to avoid cycles
                TemplateError,
                TemplateService,
            )

            template_key = str(node.get("template") or "").strip()
            if template_key:
                try:
                    template = TemplateService().get_template("qemu", template_key)
                    capabilities = dict(template.capabilities or {})
                except TemplateError:
                    capabilities = {}
        except ImportError:
            capabilities = {}

        if isinstance(override, str) and override in ("pc", "q35"):
            machine = override
        else:
            template_machine = capabilities.get("machine")
            if isinstance(template_machine, str) and template_machine in ("pc", "q35"):
                machine = template_machine
            else:
                machine = "pc"

        max_nics_value = capabilities.get("max_nics", 8)
        try:
            max_nics = int(max_nics_value)
        except (TypeError, ValueError):
            max_nics = 8
        if max_nics < 1:
            max_nics = 8

        hotplug_capable = bool(capabilities.get("hotplug", False)) and machine == "q35"
        return machine, max_nics, hotplug_capable

    def _start_docker_node(self, lab_data: dict[str, Any], node: dict[str, Any]) -> dict[str, Any]:
        """US-203: containers always start with ``--network=none``.

        Sequence (rollback-safe):

          1. Pre-flight: confirm every declared network's bridge exists on
             the host, creating a direct link's implicit bridge if needed
             (``_ensure_attachment_bridges``).
          1b. (#287) Opt-in management: when node extras ``mgmt_access`` is
             truthy, ensure the per-lab mgmt bridge (``nove{h}mg``) and
             derive the node's static ``mgmt0`` address BEFORE ``docker
             run`` so a bridge/subnet failure needs no container rollback.
          2. ``docker run --network=none ...`` — no Docker-managed network.
          3. ``docker inspect`` to get the container PID.
          4. Register the PID into ``/var/lib/nova-ve/runtime/pids.json``
             via ``runtime_pids.register`` BEFORE any helper-verb call
             (US-201 sequencing contract).
          5. For each declared interface, attach manually via the privileged
             helper: ``veth_pair_add`` → ``link_master`` (host end ↔ bridge)
             → ``link_up`` (host end) → ``link_netns`` (peer → container)
             → ``link_set_name_in_netns`` (rename peer to ``eth{iface}``)
             → ``addr_up_in_netns`` (bring ``eth{iface}`` up).
          5b. (#287) When management is opted in, attach ``mgmt0`` the same
             way onto the per-lab mgmt bridge and assign its host-computed
             static address — on-link reachability only, no default route.
          6. On any failure mid-sequence: roll back to a clean state
             (``try_link_del`` host-ends, ``docker rm -f`` the container,
             ``runtime_pids.unregister``) and raise ``NodeRuntimeError``.

        Docker plays NO role in networking — no ``docker network create``,
        no ``docker network connect``, no ``--network-alias``.
        """
        with self._reserve_console_ports():
            return self._start_docker_node_reserved(lab_data, node)

    def _plan_docker_port_forwards(
        self, node: dict[str, Any], effective_rules: list[dict[str, Any]]
    ) -> list[dict[str, Any]]:
        planned_forwards: list[dict[str, Any]] = []
        for rule in effective_rules:
            proto = str(rule.get("protocol") or "tcp").lower()
            role = rule.get("console_role")
            role_mode = self._console_mode_for_role(node, role)
            planned_forwards.append(
                {
                    "id": str(rule.get("id") or ""),
                    "protocol": proto,
                    "requested_host_port": int(rule.get("host_port") or 0),
                    "host_port": 0,
                    "target_port": int(rule["target_port"]),
                    "interface_index": rule.get("interface_index"),
                    "target_ip": str(rule.get("target_ip") or "").strip() or "127.0.0.1",
                    "bind_bridge": None,
                    "console_role": role,
                    "console_mode": role_mode,
                    "proxy_pid": None,
                    "mode": "proxy",
                }
            )
        for item in planned_forwards:
            if item["requested_host_port"] > 0:
                item["host_port"] = self._allocate_forward_port(
                    item["protocol"],
                    console_mode=item["console_mode"],
                    requested_port=item["requested_host_port"],
                )
        for item in planned_forwards:
            if item["requested_host_port"] <= 0:
                item["host_port"] = self._allocate_forward_port(
                    item["protocol"],
                    console_mode=item["console_mode"],
                )
        for item in planned_forwards:
            item.pop("requested_host_port", None)
            item.pop("console_mode", None)
        return planned_forwards

    def _start_docker_node_reserved(self, lab_data: dict[str, Any], node: dict[str, Any]) -> dict[str, Any]:
        docker_binary = self._resolve_binary("docker")
        if not docker_binary:
            raise NodeRuntimeError("Docker binary not found")

        lab_id = self._lab_id(lab_data)
        node_id = int(node["id"])
        console_mode = node.get("console", "rdp")
        second_console_mode = node.get("second_console") or None
        container_name = self._container_name(lab_id, node["id"])
        network_specs = self._docker_network_specs(lab_data, node)
        extras = _node_extras(node)
        persist_paths = _docker_persist_paths(extras)

        effective_rules = self._resolve_effective_port_forwards(node)
        planned_forwards = self._plan_docker_port_forwards(node, effective_rules)
        forward_by_role = {
            str(item["console_role"]): item
            for item in planned_forwards
            if item.get("console_role")
        }
        if "primary" in forward_by_role:
            console_port = int(forward_by_role["primary"]["host_port"])
            container_console_port = None
        else:
            console_port = self._allocate_console_port(console_mode)
            container_console_port = self._docker_container_console_port(console_mode, extras)
        second_console_port: int | None = None
        second_container_console_port: int | None = None
        if second_console_mode:
            if "second" in forward_by_role:
                second_console_port = int(forward_by_role["second"]["host_port"])
                second_container_console_port = None
            else:
                second_console_port = self._allocate_console_port(second_console_mode)
                second_container_console_port = self._docker_container_console_port(
                    second_console_mode, extras
                )

        # ----- Step 1: pre-flight bridge presence check ---------------------
        # Every declared network must have its bridge present on the host
        # before we start the container. A direct link's implicit bridge is
        # created here on first start; a missing explicit bridge surfaces a
        # typed error rather than crashing later in the helper-verb sequence.
        attachments: list[dict[str, Any]] = self._docker_attachments(lab_data, node)
        self._ensure_attachment_bridges(lab_data, attachments)

        # ----- Step 1b: per-lab mgmt bridge ensure (#287) ------------------
        mgmt_runtime: dict[str, Any] | None = None
        mgmt_iface_name: str | None = None
        _mgmt_enabled, _mgmt_pos, mgmt_idx = self._resolve_mgmt_nic_config(node)
        if _mgmt_enabled and mgmt_idx is not None:
            mgmt_runtime = self._ensure_lab_mgmt_bridge(lab_id, node_id, lab_data)
            ethernet_count = int(node.get("ethernet", 0) or 0)
            mgmt_iface_name = "mgmt0" if mgmt_idx >= ethernet_count else f"eth{mgmt_idx}"

        cmd = [
            docker_binary,
            "--host",
            self.settings.DOCKER_HOST,
            "run",
            "-d",
            "--name",
            container_name,
            "--cpus",
            str(node.get("cpu", 1)),
            "--memory",
            f"{node.get('ram', 1024)}m",
            "--hostname",
            self._docker_network_alias(node),
            "--network",
            "none",
            "--privileged",
        ]
        if not planned_forwards:
            cmd += ["-p", f"{console_port}:{container_console_port}"]
            if second_console_port and second_container_console_port:
                cmd += ["-p", f"{second_console_port}:{second_container_console_port}"]

        restart_policy = _extra_str(extras, "restart_policy")
        if restart_policy and restart_policy != "no":
            if restart_policy not in _DOCKER_RESTART_POLICIES:
                raise NodeRuntimeError(f"Invalid restart_policy: {restart_policy}")
            cmd += ["--restart", restart_policy]

        console_modes = {console_mode, second_console_mode}
        if _platform_desktop_kind(node) == "browser" and "rdp" in console_modes and "vnc" not in console_modes:
            cmd += ["-e", "NOVA_VE_BROWSER_VNC=0"]

        for entry in extras.get("environment") or []:
            if not isinstance(entry, dict):
                continue
            key = str(entry.get("key", "")).strip()
            if not key:
                continue
            value = str(entry.get("value", ""))
            cmd += ["-e", f"{key}={value}"]

        # A named volume per kept path (#551). Docker fills a new volume from
        # the image's content at that path, and the volume outlives the
        # container that ``stop`` removes.
        for path in persist_paths:
            volume = _docker_volume_name(lab_id, node_id, path)
            cmd += ["--mount", f"type=volume,source={volume},target={path}"]

        extra_args = _extra_str(extras, "extra_args")
        if extra_args:
            try:
                cmd += shlex.split(extra_args)
            except ValueError as exc:
                raise NodeRuntimeError(f"Invalid extra_args: {exc}") from exc

        cmd += [str(node.get("image"))]

        command_override = extras.get("command")
        if isinstance(command_override, str):
            if command_override.strip():
                try:
                    cmd += shlex.split(command_override)
                except ValueError as exc:
                    raise NodeRuntimeError(f"Invalid command: {exc}") from exc
        elif isinstance(command_override, list):
            if not all(isinstance(arg, str) for arg in command_override):
                raise NodeRuntimeError("extras.command list entries must all be strings")
            cmd += list(command_override)
        elif command_override is not None:
            raise NodeRuntimeError("extras.command must be a string or list of strings")

        # ----- Step 2: docker run -d --network=none ------------------------
        self._remove_stale_docker_container_before_start(docker_binary, container_name)
        if persist_paths:
            # The work directory marks the node as holding data, which keeps a
            # clustered node on this host and makes its removal go through a
            # wipe. Create it before the first volume can exist.
            self._work_dir(lab_id, node_id).mkdir(parents=True, exist_ok=True)
            self._create_docker_volumes(docker_binary, lab_id, node_id, persist_paths)
        result = subprocess.run(cmd, capture_output=True, text=True)
        if result.returncode != 0:
            raise NodeRuntimeError(
                result.stderr.strip()
                or result.stdout.strip()
                or "Failed to start Docker container"
            )

        # ----- Step 3: resolve PID via docker inspect ----------------------
        pid = self._docker_container_pid(docker_binary, container_name)
        if not pid:
            self._docker_force_remove(docker_binary, container_name)
            raise NodeRuntimeError(
                "Could not resolve container PID via docker inspect; "
                "cannot proceed with manual veth setup"
            )

        pid_create_time: float | None = None
        try:
            pid_create_time = psutil.Process(pid).create_time()
        except psutil.Error:
            pid_create_time = None

        # ----- Step 4: register PID BEFORE any helper-verb call ------------
        try:
            runtime_pids.register(pid, "docker", lab_id, node_id)
        except Exception as exc:
            self._docker_force_remove(docker_binary, container_name)
            raise NodeRuntimeError(
                f"Failed to register container PID in runtime registry: {exc}"
            ) from exc

        # ----- Step 5: manual veth + nsenter rename per interface ----------
        provisioned_host_ends: list[str] = []
        try:
            for attachment in attachments:
                self._attach_docker_interface_initial(
                    lab_id=lab_id,
                    node_id=node_id,
                    pid=pid,
                    attachment=attachment,
                    provisioned_host_ends=provisioned_host_ends,
                )
            if mgmt_runtime and mgmt_iface_name:
                self._attach_docker_mgmt_initial(
                    lab_id=lab_id,
                    node_id=node_id,
                    pid=pid,
                    bridge_name=mgmt_runtime["bridge_name"],
                    container_ip_cidr=mgmt_runtime["container_ip_cidr"],
                    provisioned_host_ends=provisioned_host_ends,
                    iface_name=mgmt_iface_name,
                )
        except Exception:
            for host_end in provisioned_host_ends:
                host_net.try_link_del(host_end)
            self._docker_force_remove(docker_binary, container_name)
            try:
                runtime_pids.unregister(pid)
            except Exception:
                pass
            raise

        # ----- Step 7: console & port_forwards setns proxies ---------------
        console_proxy_pid: int | None = None
        second_console_proxy_pid: int | None = None
        forward_proxy_pids: list[int] = []
        if planned_forwards:
            try:
                for idx, entry in enumerate(planned_forwards):
                    proxy_pid = host_net.console_proxy_start(
                        node_pid=pid,
                        listen_port=int(entry["host_port"]),
                        target_port=int(entry["target_port"]),
                        log_id=host_net.console_proxy_log_id(
                            lab_id, node_id, f"pf-{entry.get('id') or idx}"
                        ),
                        protocol=str(entry["protocol"]),
                        target_ip=str(entry["target_ip"]),
                    )
                    entry["proxy_pid"] = proxy_pid
                    if proxy_pid:
                        forward_proxy_pids.append(int(proxy_pid))
            except Exception as exc:
                for fp_pid in forward_proxy_pids:
                    try:
                        host_net.console_proxy_stop(fp_pid)
                    except Exception:
                        pass
                for host_end in provisioned_host_ends:
                    host_net.try_link_del(host_end)
                self._docker_force_remove(docker_binary, container_name)
                self._unregister_pid(pid)
                raise NodeRuntimeError(f"Failed to start Docker port_forwards proxy: {exc}") from exc

        if "primary" in forward_by_role:
            console_proxy_pid = forward_by_role["primary"].get("proxy_pid")
        else:
            try:
                console_proxy_pid = host_net.console_proxy_start(
                    node_pid=pid,
                    listen_port=int(console_port),
                    target_port=int(container_console_port),
                    log_id=host_net.console_proxy_log_id(lab_id, node_id),
                )
            except Exception as exc:
                _logger.warning(
                    "console proxy failed to start for lab=%s node=%s: %s",
                    lab_id,
                    node_id,
                    exc,
                )

        if second_console_mode and second_console_port:
            if "second" in forward_by_role:
                second_console_proxy_pid = forward_by_role["second"].get("proxy_pid")
            else:
                try:
                    second_console_proxy_pid = host_net.console_proxy_start(
                        node_pid=pid,
                        listen_port=int(second_console_port),
                        target_port=int(second_container_console_port),
                        log_id=host_net.console_proxy_log_id(lab_id, node_id, "second"),
                    )
                except Exception as exc:
                    _logger.warning(
                        "secondary console proxy failed to start for lab=%s node=%s: %s",
                        lab_id,
                        node_id,
                        exc,
                    )

        work_dir = self._work_dir(lab_id, node_id)
        work_dir.mkdir(parents=True, exist_ok=True)
        return {
            "lab_id": lab_id,
            "node_id": node_id,
            "kind": "docker",
            "name": node.get("name"),
            "console": console_mode,
            "console_port": console_port,
            "second_console": second_console_mode,
            "second_console_port": second_console_port,
            "second_console_proxy_pid": second_console_proxy_pid,
            "port_forwards": planned_forwards,
            "forward_proxy_pids": forward_proxy_pids,
            "container_name": container_name,
            "container_id": result.stdout.strip(),
            "pid": pid,
            "pid_create_time": pid_create_time,
            "console_proxy_pid": console_proxy_pid,
            "work_dir": str(work_dir),
            "stdout_log": str(work_dir / "stdout.log"),
            "stderr_log": str(work_dir / "stderr.log"),
            "command": cmd,
            "network_names": [spec["name"] for spec in network_specs],
            "veth_host_ends": list(provisioned_host_ends),
            "interface_attachments": [
                {
                    "interface_index": a["interface_index"],
                    "network_id": a["network_id"],
                    "bridge_name": a["bridge_name"],
                    "host_end": host_net.veth_host_name(
                        lab_id, node_id, a["interface_index"]
                    ),
                }
                for a in attachments
            ],
            "mgmt_nic_index": mgmt_idx if mgmt_runtime else None,
            "mgmt": (
                {
                    "iface": mgmt_iface_name or "mgmt0",
                    "bridge_name": mgmt_runtime["bridge_name"],
                    "gateway_cidr": mgmt_runtime["gateway_cidr"],
                    "container_ip": mgmt_runtime["container_ip_cidr"],
                    "host_end": host_net.mgmt_veth_host_name(lab_id, node_id),
                }
                if mgmt_runtime
                else None
            ),
            "started_at": time.time(),
        }

    def _attach_docker_interface_initial(
        self,
        *,
        lab_id: str,
        node_id: int,
        pid: int,
        attachment: dict[str, Any],
        provisioned_host_ends: list[str],
    ) -> None:
        """Attach a single interface for a freshly-started container.

        On any failure mid-sequence, raises and the caller rolls back. This
        helper appends the host-end name to ``provisioned_host_ends``
        BEFORE the kernel object is created so the rollback path can sweep
        a partially-created pair (``ip link add`` is the first step that
        leaks state).
        """
        interface_index = attachment["interface_index"]
        bridge = attachment["bridge_name"]
        host_end = host_net.veth_host_name(lab_id, node_id, interface_index)
        peer_end = host_net.veth_peer_name(lab_id, node_id, interface_index)
        netns_iface = f"eth{interface_index}"

        # Track host_end BEFORE creation so rollback sweeps a partial pair.
        provisioned_host_ends.append(host_end)
        host_net.veth_pair_add(host_end, peer_end)
        host_net.link_master_any(host_end, bridge, driver=attachment.get("driver"))
        host_net.link_up(host_end)
        host_net.link_netns(peer_end, pid)
        host_net.link_set_name_in_netns(pid, peer_end, netns_iface)
        # Set before the link comes up: the container's DHCP client starts then.
        try:
            host_net.link_set_mac_in_netns(pid, netns_iface, attachment["mac"])
        except host_net.HostNetError as exc:
            # The interface still works; only its address changes on re-plug.
            _logger.warning(
                "could not set MAC %s on %s of lab=%s node=%s, keeping a random one: %s",
                attachment["mac"],
                netns_iface,
                lab_id,
                node_id,
                exc,
            )
        host_net.addr_up_in_netns(pid, netns_iface)

    # ------------------------------------------------------------------
    # US-287: opt-in per-lab management attachment (mgmt0)
    # ------------------------------------------------------------------

    @staticmethod
    def _resolve_mgmt_nic_config(node: dict[str, Any]) -> tuple[bool, str, int | None]:
        """Resolve ``(enabled, position, target_index)`` for OOB management."""
        if not _mgmt_access_enabled(node):
            return False, "last", None
        extras = _node_extras(node)
        ethernet = int(node.get("ethernet", 0) or 0)
        pos = _extra_str(extras, "mgmt_nic_position", "last").lower() or "last"
        if pos not in ("last", "first", "manual"):
            raise NodeRuntimeError(f"Invalid mgmt_nic_position: {pos}")
        if pos == "last":
            return True, "last", ethernet
        if pos == "first":
            if ethernet == 0:
                raise NodeRuntimeError("mgmt_nic_position='first' cannot be used when ethernet is 0.")
            return True, "first", 0
        raw_idx = extras.get("mgmt_nic_index")
        if raw_idx is None or raw_idx == "" or isinstance(raw_idx, (bool, float)):
            raise NodeRuntimeError("mgmt_nic_index is required when mgmt_nic_position='manual'.")
        try:
            idx = int(str(raw_idx).strip())
        except (TypeError, ValueError) as exc:
            raise NodeRuntimeError("Invalid mgmt_nic_index.") from exc
        if idx < 0 or idx > ethernet:
            raise NodeRuntimeError(f"mgmt_nic_index must be between 0 and {ethernet}.")
        return True, "manual", idx

    @staticmethod
    def _resolve_mgmt_mode_config(node: dict[str, Any]) -> dict[str, Any]:
        """Resolve and validate the node's OOB management mode and parameters."""
        from app.schemas.node import MGMT_MODES, resolve_mgmt_host_cidr, validate_mgmt_dhcp_target

        extras = _node_extras(node)
        node_type = str(node.get("type") or "").strip().lower()
        raw_mode = extras.get("mgmt_mode")
        mode = (str(raw_mode).strip().lower() if raw_mode is not None else "") or "dhcp_client"
        if mode not in MGMT_MODES:
            raise NodeRuntimeError(f"Invalid mgmt_mode: {mode!r}")
        if node_type and node_type != "qemu" and mode != "dhcp_client":
            raise NodeRuntimeError("Only QEMU nodes support mgmt_mode 'dhcp_server' or 'static'.")
        if mode == "static":
            raw_cidr = _extra_str(extras, "mgmt_static_cidr")
            if not raw_cidr:
                raise NodeRuntimeError("mgmt_static_cidr is required when mgmt_mode='static'.")
            raw_host_ip = _extra_str(extras, "mgmt_host_ip")
            try:
                guest_cidr, guest_ip, host_cidr = resolve_mgmt_host_cidr(raw_cidr, raw_host_ip)
            except ValueError as exc:
                raise NodeRuntimeError(str(exc)) from exc
            return {
                "mode": "static",
                "static_cidr": guest_cidr,
                "guest_ip": guest_ip,
                "host_cidr": host_cidr,
                "dhcp_target": None,
            }
        if mode == "dhcp_server":
            try:
                dhcp_target = validate_mgmt_dhcp_target(extras.get("mgmt_dhcp_target"))
            except ValueError as exc:
                raise NodeRuntimeError(str(exc)) from exc
            return {
                "mode": "dhcp_server",
                "static_cidr": None,
                "guest_ip": None,
                "host_cidr": None,
                "dhcp_target": dhcp_target,
            }
        return {
            "mode": "dhcp_client",
            "static_cidr": None,
            "guest_ip": None,
            "host_cidr": None,
            "dhcp_target": None,
        }

    @staticmethod
    def _build_qemu_mgmt_record(
        *,
        mgmt_idx: int,
        mgmt_runtime: dict[str, Any],
        mgmt_mac: str | None,
        mgmt_tap: str | None,
        dhcp_client_pid: int | None,
    ) -> dict[str, Any]:
        mode = str(mgmt_runtime.get("mode") or "dhcp_client")
        if mode == "static":
            return {
                "mode": "static",
                "iface": f"net{mgmt_idx}",
                "bridge_name": mgmt_runtime["bridge_name"],
                "netns": mgmt_runtime["netns"],
                "host_veth": mgmt_runtime["host_veth"],
                "host_cidr": mgmt_runtime["host_cidr"],
                "ip": mgmt_runtime["ip"],
                "cidr": mgmt_runtime["cidr"],
                "mac": mgmt_mac,
                "tap_name": mgmt_tap,
            }
        if mode == "dhcp_server":
            return {
                "mode": "dhcp_server",
                "iface": f"net{mgmt_idx}",
                "bridge_name": mgmt_runtime["bridge_name"],
                "netns": mgmt_runtime["netns"],
                "host_veth": mgmt_runtime["host_veth"],
                "dhcp_client_pid": dhcp_client_pid,
                "lease_file": mgmt_runtime["lease_file"],
                "target_override": mgmt_runtime["target_override"],
                "mac": mgmt_mac,
                "tap_name": mgmt_tap,
            }
        return {
            "mode": "dhcp_client",
            "iface": f"net{mgmt_idx}",
            "bridge": mgmt_runtime["bridge_name"],
            "bridge_name": mgmt_runtime["bridge_name"],
            "gateway_cidr": mgmt_runtime["gateway_cidr"],
            "ip": mgmt_runtime["container_ip_cidr"].split("/", 1)[0],
            "cidr": mgmt_runtime["container_ip_cidr"],
            "mac": mgmt_mac,
            "tap_name": mgmt_tap,
        }

    @staticmethod
    def _rollback_oob_glue_bridge(bridge: str) -> None:
        host_net.try_bridge_del(bridge)
        try:
            host_net.bridge_guard_remove(bridge)
        except host_net.HostNetError:
            pass

    @staticmethod
    def _cleanup_oob_netns_runtime(runtime: dict[str, Any]) -> None:
        mgmt = runtime.get("mgmt")
        if not isinstance(mgmt, dict):
            return
        netns = mgmt.get("netns")
        if not netns and mgmt.get("mode") not in {"static", "dhcp_server"}:
            return
        bridge_name = str(mgmt.get("bridge_name") or "")
        host_veth = str(mgmt.get("host_veth") or "")
        if netns and bridge_name and host_veth:
            try:
                host_net.oob_netns_cleanup(str(netns), bridge_name, host_veth)
            except Exception:
                pass

    @staticmethod
    def _validate_mgmt_start_conflicts(
        lab_data: dict[str, Any], node: dict[str, Any], mgmt_idx: int | None
    ) -> None:
        if mgmt_idx is None:
            return
        ethernet = int(node.get("ethernet", 0) or 0)
        if not (0 <= mgmt_idx < ethernet):
            return
        node_id = int(node.get("id", 0))
        for link in lab_data.get("links", []) or []:
            for ep in (link.get("from"), link.get("to")):
                if not isinstance(ep, dict) or "node_id" not in ep:
                    continue
                try:
                    if int(ep["node_id"]) == node_id and int(ep.get("interface_index", 0)) == mgmt_idx:
                        raise NodeRuntimeError(
                            f"Interface {mgmt_idx} is reserved for out-of-band management (mgmt)"
                        )
                except (TypeError, ValueError):
                    continue
        for iface in node.get("interfaces", []) or []:
            if not isinstance(iface, dict):
                continue
            try:
                if int(iface.get("index", -1)) == mgmt_idx and int(iface.get("network_id") or 0) > 0:
                    raise NodeRuntimeError(
                        f"Interface {mgmt_idx} is reserved for out-of-band management (mgmt)"
                    )
            except (TypeError, ValueError):
                continue

    @classmethod
    def _mgmt_mac(
        cls, lab_id: str, node_id: int, first_mac: str | None, index: int
    ) -> str:
        if first_mac:
            return cls._mac_for_index(first_mac, index)
        digest = hashlib.blake2b(
            f"{lab_id}:{node_id}:{index}".encode("utf-8"), digest_size=3
        ).digest()
        return f"52:54:00:{digest[0]:02x}:{digest[1]:02x}:{digest[2]:02x}"

    @staticmethod
    def _unconnected_boot_nic_indices(
        *,
        ethernet_count: int,
        node_interfaces: list[Any],
        attachment_by_index: dict[int, dict[str, Any]],
        mgmt_nic_index: int | None = None,
        held_down: set[int] | frozenset[int] = (),
    ) -> list[int]:
        return [
            i
            for i in range(ethernet_count)
            if (i not in attachment_by_index or i in held_down)
            and not NodeRuntimeService._interface_uplink(node_interfaces, i)
            and (mgmt_nic_index is None or i != mgmt_nic_index)
        ]

    def _active_mgmt_octets_locked(self, lab_id: str, exclude_node_id: int, subnet: ipaddress.IPv4Network) -> set[int]:
        used: set[int] = set()
        with self._lock:
            records = list(self._registry.values())
        for rec in records:
            if str(rec.get("lab_id") or "") != lab_id:
                continue
            if int(rec.get("node_id", -1)) == int(exclude_node_id):
                continue
            if rec.get("lab_cleanup_pending"):
                continue
            mgmt = rec.get("mgmt")
            if not isinstance(mgmt, dict):
                continue
            if str(mgmt.get("mode") or "dhcp_client") != "dhcp_client":
                continue
            raw_ip = str(mgmt.get("ip") or mgmt.get("container_ip") or "").split("/", 1)[0].strip()
            if not raw_ip:
                continue
            if not self._is_runtime_alive(rec):
                continue
            try:
                addr = ipaddress.IPv4Address(raw_ip)
            except ValueError:
                continue
            if addr in subnet:
                used.add(int(str(addr).rsplit(".", 1)[-1]))
        return used

    def _ensure_lab_mgmt_bridge(
        self, lab_id: str, node_id: int, lab_data: dict[str, Any]
    ) -> dict[str, Any]:
        """Ensure the per-lab ``mgmt`` bridge exists, apply bridge-guard, and pick the node's address."""
        bridge = host_net.mgmt_bridge_name(lab_id)
        owned: dict[str, str] = {}
        for iface, cidr in host_net.list_ipv4_addrs():
            owned.setdefault(iface, cidr)

        if host_net.bridge_exists(bridge):
            host_net.bridge_guard_apply(bridge)
            gateway_cidr = owned.get(bridge)
            if not gateway_cidr:
                gateway_cidr = self._pick_mgmt_gateway_cidr(lab_id, owned, owner=bridge)
                host_net.bridge_addr_add(bridge, gateway_cidr)
        else:
            gateway_cidr = self._pick_mgmt_gateway_cidr(lab_id, owned, owner=bridge)
            host_net.bridge_add(bridge)
            try:
                host_net.bridge_guard_apply(bridge)
                host_net.link_up(bridge)
                host_net.bridge_addr_add(bridge, gateway_cidr)
            except Exception:
                host_net.try_bridge_del(bridge)
                try:
                    host_net.bridge_guard_remove(bridge)
                except host_net.HostNetError:
                    pass
                raise
        subnet = ipaddress.ip_network(gateway_cidr, strict=False)
        used_octets = self._active_mgmt_octets_locked(lab_id, node_id, subnet)
        preferred = _mgmt_host_octet(node_id)
        chosen_octet: int | None = None
        if preferred not in used_octets:
            chosen_octet = preferred
        else:
            for candidate in range(_MGMT_FIRST_OCTET, _MGMT_FIRST_OCTET + _MGMT_OCTET_COUNT):
                if candidate not in used_octets:
                    chosen_octet = candidate
                    break
        if chosen_octet is None:
            raise NodeRuntimeError(f"No free management IP addresses left in {subnet} for lab {lab_id}")
        container_ip = f"{subnet.network_address + chosen_octet}/24"
        return {
            "bridge_name": bridge,
            "gateway_cidr": str(gateway_cidr),
            "container_ip_cidr": container_ip,
        }

    def _sync_mgmt_dnsmasq_locked(
        self, lab_id: str, mgmt_bridge: str, gateway_cidr: str
    ) -> None:
        """Sync static DHCP reservations for all live QEMU OOB nodes in ``lab_id``."""
        with self._lock:
            records = list(self._registry.values())
        dhcp_hosts: list[tuple[str, str]] = []
        resolved_gateway_cidr = gateway_cidr
        for rec in records:
            if str(rec.get("lab_id") or "") != lab_id:
                continue
            if rec.get("kind") != "qemu" or rec.get("lab_cleanup_pending"):
                continue
            mgmt = rec.get("mgmt")
            if not isinstance(mgmt, dict):
                continue
            if str(mgmt.get("mode") or "dhcp_client") != "dhcp_client":
                continue
            mac = str(mgmt.get("mac") or "").strip().lower()
            ip_addr = str(mgmt.get("ip") or "").strip()
            if not mac or not ip_addr:
                continue
            if not self._is_runtime_alive(rec):
                continue
            if not resolved_gateway_cidr:
                resolved_gateway_cidr = str(mgmt.get("gateway_cidr") or "")
            dhcp_hosts.append((mac, ip_addr))

        if not dhcp_hosts:
            host_net.dnsmasq_stop(mgmt_bridge)
            return

        if not resolved_gateway_cidr:
            for iface, cidr in host_net.list_ipv4_addrs():
                if iface == mgmt_bridge:
                    resolved_gateway_cidr = cidr
                    break
        if not resolved_gateway_cidr:
            raise NodeRuntimeError(f"Could not resolve gateway CIDR for mgmt bridge {mgmt_bridge}")
        gw_iface = ipaddress.IPv4Interface(resolved_gateway_cidr)
        net = gw_iface.network
        dhcp_start = str(net.network_address + _MGMT_FIRST_OCTET)
        dhcp_end = str(net.network_address + _MGMT_FIRST_OCTET + _MGMT_OCTET_COUNT - 1)
        host_net.dnsmasq_start_isolated(
            mgmt_bridge,
            str(gw_iface.ip),
            dhcp_start,
            dhcp_end,
            dhcp_hosts=dhcp_hosts,
        )

    def _check_mgmt_address_available(self, lab_id: str, node_id: int) -> None:
        """Fail closed if an untracked orphan Docker container uses the same preferred address."""
        binary = self._resolve_binary("docker")
        if not binary:
            return
        try:
            result = subprocess.run(
                [binary, "--host", self.settings.DOCKER_HOST, "ps", "--format", "{{.Names}}"],
                capture_output=True, text=True,
            )
        except OSError as exc:
            raise NodeRuntimeError("Could not inspect running containers") from exc
        if result.returncode != 0 or not isinstance(result.stdout, str):
            raise NodeRuntimeError("Could not inspect running containers")
        names = set(result.stdout.splitlines())
        preferred_octet = _mgmt_host_octet(node_id)
        with self._lock:
            records = list(self._registry.values())
        tracked_docker_ids = {
            int(rec["node_id"])
            for rec in records
            if str(rec.get("lab_id") or "") == lab_id
            and rec.get("kind") == "docker"
            and not rec.get("lab_cleanup_pending")
            and isinstance(rec.get("mgmt"), dict)
            and self._is_runtime_alive(rec)
        }
        for other_id in range(1, host_net.MAX_NODE_ID + 1):
            if (
                other_id != node_id
                and other_id not in tracked_docker_ids
                and _mgmt_host_octet(other_id) == preferred_octet
                and self._container_name(lab_id, other_id) in names
            ):
                raise NodeRuntimeError("A running node may already use this management address")
    def _pick_mgmt_gateway_cidr(
        self,
        lab_id: str,
        owned: dict[str, str],
        *,
        owner: str,
    ) -> str:
        for x in host_net.mgmt_subnet_candidates(lab_id):
            network = ipaddress.ip_network(f"172.16.{x}.0/24")
            clash = next(
                (
                    iface
                    for iface, cidr in owned.items()
                    if iface != owner
                    and ipaddress.ip_network(cidr, strict=False).overlaps(network)
                ),
                None,
            )
            if clash is None:
                return f"172.16.{x}.1/24"
        raise NodeRuntimeError(
            "No free 172.16.0.0/16 /24 found for the per-lab mgmt bridge "
            f"(lab={lab_id}) after exhausting candidate octets; resolve the "
            "address conflict on the host and retry."
        )

    def _attach_docker_mgmt_initial(
        self,
        *,
        lab_id: str,
        node_id: int,
        pid: int,
        bridge_name: str,
        container_ip_cidr: str,
        provisioned_host_ends: list[str],
        iface_name: str = "mgmt0",
    ) -> None:
        """Attach the opt-in OOB management interface for a freshly-started container."""
        host_end = host_net.mgmt_veth_host_name(lab_id, node_id)
        peer_end = host_net.mgmt_veth_peer_name(lab_id, node_id)

        provisioned_host_ends.append(host_end)
        host_net.veth_pair_add(host_end, peer_end)
        host_net.link_master_any(host_end, bridge_name)
        host_net.link_up(host_end)
        host_net.link_netns(peer_end, pid)
        host_net.link_set_name_in_netns(pid, peer_end, iface_name)
        host_net.addr_add_in_netns(pid, iface_name, container_ip_cidr)
        host_net.addr_up_in_netns(pid, iface_name)
    def attach_docker_interface(
        self,
        lab_id: str,
        node_id: int,
        network_id: int,
        interface_index: int,
        *,
        bridge_name: str | None = None,
        planned_mac: str | None = None,
    ) -> dict[str, Any]:
        """US-204 / US-204b: PUBLIC hot-attach.

        Acquires the per-``(lab_id, node_id, interface_index)`` mutex
        internally and delegates to the private locked helper. Used by
        start-path callers and any other caller that does NOT already
        hold the mutex on entry. ``link_service.create_link`` instead
        acquires the mutex itself and calls
        :meth:`_attach_docker_interface_locked` directly to avoid double-
        acquiring (the deadlock case).

        Returns the attachment record (which includes ``attach_generation``
        per US-204b) describing the newly-created host-side objects.
        """
        from app.services.runtime_mutex import runtime_mutex

        with runtime_mutex.acquire_sync(lab_id, node_id, interface_index):
            return self._attach_docker_interface_locked(
                lab_id,
                node_id,
                network_id,
                interface_index,
                bridge_name=bridge_name,
                planned_mac=planned_mac,
            )

    def _attach_docker_interface_locked(
        self,
        lab_id: str,
        node_id: int,
        network_id: int,
        interface_index: int,
        *,
        bridge_name: str | None = None,
        planned_mac: str | None = None,
    ) -> dict[str, Any]:
        """US-204 / US-204b: PRIVATE hot-attach. Mutex MUST be held.

        Symmetric with the initial-attach path used by ``_start_docker_node``
        (US-203): both invoke the same 6-step ``_attach_docker_interface_initial``
        helper so host-side iface naming (``nve…d…i…h``) is identical between
        first-NIC and Nth-NIC attachments — there is no special-case for the
        first NIC.

        Sequence:

          1. Defensive contract: assert the per-``(lab, node, iface)`` mutex
             is held (US-204b — Codex v5 finding #1). Catches start-path-
             bypass bugs at the layer that has the most context.
          2. Pre-flight: confirm the runtime record exists, the container is
             alive, and the kind is ``docker`` (rejects QEMU / stopped nodes
             with ``NodeRuntimeError``).
          3. Resolve / verify the target bridge name. Surface a typed
             ``NodeRuntimeError`` when the bridge is not present on the host
             (US-202 must have created it).
          4. Drive the same per-iface attach sequence as initial attach via
             ``_attach_docker_interface_initial``: ``veth_pair_add`` →
             ``link_master`` → ``link_up`` → ``link_netns`` →
             ``link_set_name_in_netns`` → ``link_set_mac_in_netns`` →
             ``addr_up_in_netns``.
          5. On any failure mid-sequence, sweep the partial host-end veth
             (``host_net.try_link_del``) and re-raise.
          6. On success, bump ``current_attach_generation`` on the runtime
             record's interface entry, append the new attachment + host-end
             to the runtime, and persist.

        Returns the attachment record (``attach_generation`` included) for
        the link router / link_service to stamp on ``Link.runtime``.
        """
        from app.services.runtime_mutex import runtime_mutex

        # Defensive contract: catches accidental bypass of the public API.
        assert runtime_mutex.is_held(lab_id, node_id, interface_index), (
            f"_attach_docker_interface_locked called without the per-"
            f"(lab, node, iface) mutex held for "
            f"({lab_id!r}, {node_id}, {interface_index}); use the public "
            f"attach_docker_interface(...) entrypoint or acquire "
            f"runtime_mutex.acquire(...) yourself."
        )

        with runtime_mutex.acquire_node_sync(lab_id, node_id, timeout=0):
            return self._attach_docker_interface_inner(
                lab_id, node_id, network_id, interface_index,
                bridge_name=bridge_name, planned_mac=planned_mac,
            )

    def _attach_docker_interface_inner(
        self, lab_id: str, node_id: int, network_id: int, interface_index: int,
        *, bridge_name: str | None, planned_mac: str | None,
    ) -> dict[str, Any]:
        runtime = self._runtime_record(lab_id, node_id)
        if runtime is None:
            raise NodeRuntimeError(
                f"Cannot hot-attach interface: node {node_id} in lab {lab_id} is "
                "not running (no runtime record)."
            )
        if runtime.get("kind") != "docker":
            raise NodeRuntimeError(
                f"Cannot hot-attach docker interface: node {node_id} runtime kind is "
                f"{runtime.get('kind')!r}, expected 'docker'."
            )

        pid = runtime.get("pid")
        if not pid:
            raise NodeRuntimeError(
                f"Cannot hot-attach interface: node {node_id} has no resolved "
                "container PID."
            )

        mgmt_nic_idx = runtime.get("mgmt_nic_index")
        if mgmt_nic_idx is not None and int(interface_index) == int(mgmt_nic_idx):
            raise NodeRuntimeError(
                f"Interface {interface_index} is reserved for out-of-band management (mgmt)"
            )
        # Reject duplicate interface indices on the same node — the host_end
        # name only encodes (lab, node, iface), so re-attaching the same iface
        # would collide on ``ip link add``.
        # Same-network re-attach is idempotent; different-network names blocker.
        existing_attachments = runtime.get("interface_attachments") or []
        for existing in existing_attachments:
            if int(existing.get("interface_index", -1)) == int(interface_index):
                if int(existing.get("network_id", -1)) == int(network_id):
                    return existing
                raise NodeRuntimeError(
                    f"interface_index={interface_index} already attached to "
                    f"network {existing.get('network_id')} on node {node_id}; "
                    "detach that link before re-attaching."
                )

        bridge = bridge_name or host_net.bridge_name(lab_id, int(network_id))
        if not host_net.bridge_exists(bridge):
            raise NodeRuntimeError(
                f"Bridge {bridge} for network_id={network_id} is not present on "
                "the host; provision it via create_network (US-202) before "
                "hot-attaching interfaces."
            )

        attachment = {
            "interface_index": int(interface_index),
            "network_id": int(network_id),
            "bridge_name": bridge,
            "driver": self._resolve_runtime_driver(lab_id, int(network_id)),
            "mac": self.docker_interface_mac(
                lab_id, int(node_id), int(interface_index), planned_mac
            ),
        }

        provisioned_host_ends: list[str] = []
        try:
            self._attach_docker_interface_initial(
                lab_id=lab_id,
                node_id=int(node_id),
                pid=int(pid),
                attachment=attachment,
                provisioned_host_ends=provisioned_host_ends,
            )
        except Exception:
            for host_end in provisioned_host_ends:
                host_net.try_link_del(host_end)
            raise

        host_end = host_net.veth_host_name(lab_id, int(node_id), int(interface_index))

        # US-204b: bump the per-interface ``current_attach_generation``
        # atomically with the runtime-record write so the new generation is
        # never visible without the matching attachment present.
        new_generation = self._bump_interface_attach_generation(
            runtime, int(interface_index)
        )

        new_attachment = {
            "interface_index": int(interface_index),
            "network_id": int(network_id),
            "bridge_name": bridge,
            "host_end": host_end,
            "attach_generation": new_generation,
        }

        # Persist the new attachment onto the runtime record so stop-time
        # cleanup sweeps the host-end veth (matches initial-attach contract
        # at ``_stop_docker_runtime``).
        with self._lock:
            attachments_list = list(runtime.get("interface_attachments") or [])
            attachments_list.append(new_attachment)
            runtime["interface_attachments"] = attachments_list
            host_ends = list(runtime.get("veth_host_ends") or [])
            if host_end not in host_ends:
                host_ends.append(host_end)
            runtime["veth_host_ends"] = host_ends
        self._persist_runtime(runtime)

        return new_attachment

    def detach_docker_interface(
        self,
        lab_id: str,
        node_id: int,
        interface_index: int,
        *,
        expected_generation: int | None = None,
    ) -> dict[str, Any]:
        """US-204b PUBLIC hot-detach. Acquires the mutex; delegates to
        :meth:`_detach_docker_interface_locked`. Mirrors the public/private
        split of attach (full detach IPAM-release semantics arrive in
        US-205; US-204b ships the gen-token freshness check + the kernel-
        side veth removal).
        """
        from app.services.runtime_mutex import runtime_mutex

        with runtime_mutex.acquire_sync(lab_id, node_id, interface_index):
            return self._detach_docker_interface_locked(
                lab_id,
                node_id,
                interface_index,
                expected_generation=expected_generation,
            )

    def _detach_docker_interface_locked(
        self,
        lab_id: str,
        node_id: int,
        interface_index: int,
        *,
        expected_generation: int | None = None,
    ) -> dict[str, Any]:
        """US-204b PRIVATE hot-detach. Mutex MUST be held.

        Generation-token semantics (US-204b — Codex v5 finding #2): if
        ``expected_generation`` is supplied and does NOT equal the
        runtime's ``current_attach_generation`` for this interface, the
        detach is logged + no-ops. The matching link's
        ``Link.runtime.attach_generation`` was stamped under ``lab_lock``
        at attach time, so a "newer attach already happened" reading is
        unambiguous.

        Returns a dict with at least ``state`` ∈
        ``{"detached", "stale_noop", "absent"}``.
        """
        from app.services.runtime_mutex import runtime_mutex

        assert runtime_mutex.is_held(lab_id, node_id, interface_index), (
            f"_detach_docker_interface_locked called without the per-"
            f"(lab, node, iface) mutex held for "
            f"({lab_id!r}, {node_id}, {interface_index})."
        )

        with runtime_mutex.acquire_node_sync(lab_id, node_id, timeout=0):
            return self._detach_docker_interface_inner(
                lab_id, node_id, interface_index, expected_generation=expected_generation,
            )

    def _detach_docker_interface_inner(
        self, lab_id: str, node_id: int, interface_index: int,
        *, expected_generation: int | None,
    ) -> dict[str, Any]:
        runtime = self._runtime_record(lab_id, node_id, include_stopped=True)
        if runtime is None:
            return {"state": "absent", "reason": "no runtime record"}
        if runtime.get("lab_cleanup_pending"):
            raise NodeRuntimeError("Retry the pending lab deletion to finish node cleanup.")

        # Locate the matching attachment record. Missing means the iface is
        # already detached — idempotent no-op.
        attachments = runtime.get("interface_attachments") or []
        target = None
        target_index = None
        for index, entry in enumerate(attachments):
            if int(entry.get("interface_index", -1)) == int(interface_index):
                target = entry
                target_index = index
                break
        if target is None:
            return {"state": "absent", "reason": "no attachment record"}

        # US-204b generation-token check. Use the interface's
        # ``current_attach_generation`` (the freshness oracle) — NOT the
        # attachment's own ``attach_generation`` — so a fresh re-attach
        # (which bumped ``current_attach_generation`` past the caller's
        # ``expected_generation``) correctly invalidates a stale rollback.
        current_gen = self._interface_attach_generation(runtime, int(interface_index))
        if expected_generation is not None and int(expected_generation) != int(current_gen):
            _logger.info(
                "stale detach for gen %s (current %s), ignoring "
                "(lab=%s node=%s iface=%s)",
                expected_generation,
                current_gen,
                lab_id,
                node_id,
                interface_index,
            )
            return {
                "state": "stale_noop",
                "expected_generation": int(expected_generation),
                "current_attach_generation": int(current_gen),
            }

        host_end = target.get("host_end") or host_net.veth_host_name(
            lab_id, int(node_id), int(interface_index)
        )
        # US-205 Codex critic v2: hot-detach must surface real kernel-side
        # failures so the caller (link_service.delete_link) can leave
        # lab.json + IPAM + runtime_attachments intact on error. We use
        # ``link_del`` (raises) instead of ``try_link_del`` (swallows
        # everything) but preserve idempotency by treating
        # :class:`host_net.HostNetEINVAL` ("no such link") as success —
        # someone (e.g. an orphan sweep) already removed the host-end.
        # Any other :class:`host_net.HostNetError` propagates: the
        # attachment row + host-end remain on the runtime record so the
        # caller can roll back lab.json / IPAM consistently.
        try:
            host_net.link_del(host_end)
        except host_net.HostNetEINVAL:
            # Host-end already gone; fall through to runtime-record cleanup.
            pass

        # Drop the attachment + host-end from the runtime record so
        # stop-time cleanup does not double-sweep.
        with self._lock:
            attachments_list = list(runtime.get("interface_attachments") or [])
            if target_index is not None and target_index < len(attachments_list):
                attachments_list.pop(target_index)
            runtime["interface_attachments"] = attachments_list
            host_ends = [
                h for h in (runtime.get("veth_host_ends") or [])
                if h != host_end
            ]
            runtime["veth_host_ends"] = host_ends
        self._persist_runtime(runtime)

        return {
            "state": "detached",
            "host_end": host_end,
            "current_attach_generation": int(current_gen),
        }

    @staticmethod
    def _bump_interface_attach_generation(
        runtime: dict[str, Any], interface_index: int
    ) -> int:
        """US-204b: increment ``current_attach_generation`` for the named
        interface on the runtime record. Returns the new generation value.

        The runtime record carries an ``interface_runtime`` map keyed by
        stringified interface_index — we do not mutate ``node.interfaces``
        here because that is part of the lab.json schema persisted by
        ``LabService.write_lab_json_static`` under ``lab_lock``;
        ``link_service.create_link`` is responsible for the lab.json side
        of the bump. Here we only track the in-memory / runtime-state
        copy used by the gen-check during detach.
        """
        iface_runtime = runtime.setdefault("interface_runtime", {})
        key = str(int(interface_index))
        record = iface_runtime.setdefault(key, {"current_attach_generation": 0})
        new_gen = int(record.get("current_attach_generation", 0)) + 1
        record["current_attach_generation"] = new_gen
        return new_gen

    @staticmethod
    def _interface_attach_generation(
        runtime: dict[str, Any], interface_index: int
    ) -> int:
        iface_runtime = runtime.get("interface_runtime") or {}
        record = iface_runtime.get(str(int(interface_index))) or {}
        return int(record.get("current_attach_generation", 0))

    # ------------------------------------------------------------------
    # US-303 — QMP-driven hot-add NIC for running QEMU nodes
    # ------------------------------------------------------------------

    def attach_qemu_interface(
        self,
        lab_id: str,
        node_id: int,
        network_id: int,
        interface_index: int,
        *,
        bridge_name: str | None = None,
        nic_model: str | None = None,
        planned_mac: str | None = None,
    ) -> dict[str, Any]:
        """US-303 PUBLIC hot-add NIC for a running QEMU node.

        Acquires the per-``(lab_id, node_id, interface_index)`` mutex
        internally (mirrors :meth:`attach_docker_interface`) and delegates
        to :meth:`_attach_qemu_interface_locked`. Used by callers that do
        NOT already hold the mutex on entry (e.g. start-path callers,
        direct API entry points). ``link_service.create_link`` instead
        acquires the mutex itself and calls the locked helper directly to
        avoid double-acquisition.

        Returns the attachment record (which includes ``attach_generation``
        per US-204b) describing the newly-created TAP + QMP-side objects.
        """
        from app.services.runtime_mutex import runtime_mutex

        with runtime_mutex.acquire_sync(lab_id, node_id, interface_index):
            return self._attach_qemu_interface_locked(
                lab_id,
                node_id,
                network_id,
                interface_index,
                bridge_name=bridge_name,
                nic_model=nic_model,
                planned_mac=planned_mac,
            )

    def _attach_qemu_interface_locked(
        self,
        lab_id: str,
        node_id: int,
        network_id: int,
        interface_index: int,
        *,
        bridge_name: str | None = None,
        nic_model: str | None = None,
        planned_mac: str | None = None,
        _lab_lock_held: bool = False,
    ) -> dict[str, Any]:
        """US-303 PRIVATE hot-add NIC. Mutex MUST be held.

        ``_lab_lock_held`` (#331): set when the caller holds the lab's file
        lock. The planned MAC is then not written to lab.json here, because
        the lock is not reentrant and waiting for it would stall the caller.
        Sequence (rollback per the plan §US-303):

          1. Acquire lock — done by caller; assert mutex is held here.
          2. ``query-pci`` → find the highest free ``pcie-root-port`` slot
             (descending scan per US-301 policy: hot-add never collides
             with the boot-time positional layout).
          3. ``host_net.tap_add(tap_name)``.
          4. ``host_net.link_master_any(tap_name, bridge_name, driver=...)``.
          5. QMP ``netdev_add type=tap id=net{interface_index}
             ifname={tap_name} script=no downscript=no``.
          6. QMP ``device_add driver={qemu_nic_model} id=dev{interface_index}
             netdev=net{interface_index} bus=rp{slot} mac={planned_mac}``.

        Rollback (Codex critic enumerated, no hand-waving):

          * Step 2 (query-pci) fails → release lock, raise NodeRuntimeError.
          * Step 3 (``host_net.tap_add``) fails → raise NodeRuntimeError.
          * Step 4 (``host_net.link_master_any``) fails → ``host_net.tap_del``.
          * Step 5 (QMP ``netdev_add``) fails → ``host_net.link_set_nomaster``,
            ``host_net.tap_del``.
          * Step 6 (QMP ``device_add``) fails → QMP ``netdev_del``,
            ``host_net.link_set_nomaster``, ``host_net.tap_del``.

        All rollback steps are wrapped in ``try/except`` so a rollback
        failure logs but does NOT mask the original error.

        QMP ``id=`` MUST use ``interface_index``, NOT slot number — this
        preserves the ``_read_qemu_live_mac`` invariant (see line ~367
        of this module: ``query-rx-filter`` lookups use
        ``f"net{interface_index}"``). Slot is just topology placement.

        ``nic_model`` MUST come from the same ``extras.qemu_nic`` /
        ``node.template.qemu_nic`` used at boot — Codex critic finding #4.
        Hardcoding ``virtio-net-pci`` would mix boot/hotplug device types
        in the same VM.

        Returns the attachment record (with ``attach_generation``) for the
        link router / link_service to stamp on ``Link.runtime``.
        """
        # Lock ordering invariant (issue #175): when both per-iface mutex
        # and node-mutex are needed, per-iface is acquired FIRST by the
        # external caller, then node-mutex is acquired here. Any new code
        # path acquiring node-mutex BEFORE per-iface would deadlock —
        # never do that.
        from app.services.runtime_mutex import runtime_mutex

        # Defensive contract: catches accidental bypass of the public API.
        assert runtime_mutex.is_held(lab_id, node_id, interface_index), (
            f"_attach_qemu_interface_locked called without the per-"
            f"(lab, node, iface) mutex held for "
            f"({lab_id!r}, {node_id}, {interface_index}); use the public "
            f"attach_qemu_interface(...) entrypoint or acquire "
            f"runtime_mutex.acquire(...) yourself."
        )

        # Issue #175 (C1): acquire node mutex AFTER per-iface mutex (lock
        # ordering invariant above) to prevent interleaved persist writes.
        with runtime_mutex.acquire_node_sync(lab_id, node_id):
            return self._attach_qemu_interface_inner(
                lab_id,
                node_id,
                network_id,
                interface_index,
                bridge_name=bridge_name,
                nic_model=nic_model,
                planned_mac=planned_mac,
                _lab_lock_held=_lab_lock_held,
            )

    def _attach_qemu_interface_inner(
        self,
        lab_id: str,
        node_id: int,
        network_id: int,
        interface_index: int,
        *,
        bridge_name: str | None = None,
        nic_model: str | None = None,
        planned_mac: str | None = None,
        _lab_lock_held: bool = False,
    ) -> dict[str, Any]:
        """Body of :meth:`_attach_qemu_interface_locked`. Caller holds
        BOTH the per-iface mutex (from the outer public entrypoint) and
        the per-(lab, node) node-scoped mutex (issue #175 C1).
        """
        runtime = self._runtime_record(lab_id, node_id)
        if runtime is None:
            raise NodeRuntimeError(
                f"Cannot hot-attach interface: node {node_id} in lab {lab_id} "
                "is not running (no runtime record)."
            )
        if runtime.get("kind") != "qemu":
            raise NodeRuntimeError(
                f"Cannot hot-attach qemu interface: node {node_id} runtime kind "
                f"is {runtime.get('kind')!r}, expected 'qemu'."
            )

        mgmt_nic_idx = runtime.get("mgmt_nic_index")
        if mgmt_nic_idx is not None and int(interface_index) == int(mgmt_nic_idx):
            raise NodeRuntimeError(
                f"Interface {interface_index} is reserved for out-of-band management (mgmt)"
            )
        socket_path = runtime.get("qmp_socket") or ""
        if not socket_path:
            work_dir = runtime.get("work_dir")
            socket_path = str(Path(work_dir) / "qmp.sock") if work_dir else ""
        if not socket_path:
            raise NodeRuntimeError(
                f"Cannot hot-attach interface on node {node_id}: QMP socket "
                "path is not set on the runtime record."
            )

        # Reject duplicate interface indices on the same node — the QMP
        # ``id=net{interface_index}`` would collide with an existing one.
        # Same-network re-attach is idempotent (stale runtime record after a
        # failed hot-detach); different-network conflict names the blocker.
        existing_attachments = runtime.get("interface_attachments") or []
        for existing in existing_attachments:
            if int(existing.get("interface_index", -1)) == int(interface_index):
                if int(existing.get("network_id", -1)) == int(network_id):
                    return existing
                raise NodeRuntimeError(
                    f"interface_index={interface_index} already attached to "
                    f"network {existing.get('network_id')} on node {node_id}; "
                    "detach that link before re-attaching."
                )

        bridge = bridge_name or host_net.bridge_name(lab_id, int(network_id))
        if not host_net.bridge_exists(bridge):
            raise NodeRuntimeError(
                f"Bridge {bridge} for network_id={network_id} is not present on "
                "the host; provision it via create_network (US-202) before "
                "hot-attaching interfaces."
            )

        # Resolve the trusted driver discriminator once.  Used by both
        # the boot-NIC host-only attach path and the hot-add attach path
        # below to route ``br-eth*`` to the host helper only when the
        # network's persisted ``runtime.driver == "bridge_cloud"``.
        runtime_driver = self._resolve_runtime_driver(lab_id, int(network_id))

        # Resolve the NIC model from the same source the boot path uses
        # (Codex critic finding #4). Caller may override (link_service can
        # plumb extras through), otherwise read from the runtime record's
        # cached extras snapshot or default to ``e1000`` (matches boot
        # default at ``_start_qemu_node`` line ~954).
        if not nic_model:
            nic_model = self._resolve_qemu_nic_model(lab_id, node_id, runtime)

        # Resolve the planned MAC the same way the boot path does:
        # ``firstmac`` + ``interface_index`` offset.
        if not planned_mac:
            planned_mac = self._resolve_qemu_planned_mac(
                lab_id, node_id, runtime, int(interface_index)
            )

        netdev_id = f"net{int(interface_index)}"
        device_id = f"dev{int(interface_index)}"
        tap = host_net.tap_name(lab_id, int(node_id), int(interface_index))

        # Boot-time NICs (indices 0..boot_ethernet-1) are bound to a
        # permanent host TAP at start (issue #174). Attach is a host-only op:
        # link_master + link_up on the existing TAP, plus QMP set_link to
        # bring the guest carrier UP. No netdev_del/add; no device_add.
        boot_ethernet = int(runtime.get("boot_ethernet") or 0)
        is_boot_nic = int(interface_index) < boot_ethernet

        if not is_boot_nic and not runtime.get("hotplug_capable", False):
            # Hot-ADD requires q35 pcie slots; boot-NIC attaches are
            # host-only (issue #174) and work on any machine type — gate
            # only interfaces beyond the boot-time set here.
            raise NodeRuntimeError(
                f"Cannot hot-attach interface on node {node_id}: interface "
                f"index {interface_index} is beyond the boot-time interface "
                f"set (boot_ethernet={boot_ethernet}) and template "
                "capabilities.hotplug is false or machine is not q35. "
                "Restart the node with the new interface count or use a "
                "hot-plug-capable template."
            )

        if is_boot_nic:
            # ----- Boot-time NIC: host-only attach ----------------------
            tap_provisioned = False
            bridge_attached = False
            try:
                if not host_net.tap_exists(tap):
                    # Defensive: a boot TAP might be missing if a pre-#174
                    # process is running, or if the host swept it. Recreate.
                    host_net.tap_add(tap)
                    tap_provisioned = True

                host_net.link_master_any(tap, bridge, driver=runtime_driver)
                bridge_attached = True
                host_net.link_up(tap)
                if not tap_provisioned:
                    # #438: a boot TAP outlives its links. One this backend
                    # shaped for a link that is gone since is cleaned here.
                    from app.services import lab_link_runtime

                    lab_link_runtime.clear_stale_shaping(
                        self, runtime, lab_id, int(node_id), int(interface_index)
                    )

                # Drive guest-visible carrier UP. Best-effort — errors
                # surface via the reconciler instead of the attach call.
                try:
                    self._qmp_command(
                        socket_path,
                        "set_link",
                        {"name": netdev_id, "up": True},
                    )
                except Exception:  # noqa: BLE001
                    _logger.exception(
                        "boot-nic attach: set_link(%s, up=True) failed",
                        netdev_id,
                    )
            except Exception:
                if bridge_attached:
                    try:
                        host_net.link_set_nomaster(tap)
                    except Exception:  # noqa: BLE001
                        _logger.exception(
                            "rollback: link_set_nomaster(%s) failed", tap
                        )
                if tap_provisioned:
                    try:
                        host_net.tap_del(tap)
                    except Exception:  # noqa: BLE001
                        _logger.exception("rollback: tap_del(%s) failed", tap)
                raise

            slot = None

        else:
            # ----- True hot-plug: find free PCIe slot + device_add -------
            max_nics = int(runtime.get("max_nics", 8) or 8)

            # US-303 codex iter1 HIGH-2: PCIe slots are NODE-wide, not
            # iface-local. Two concurrent attaches to different ifaces on the
            # same VM can both call query-pci, both see the same free rpN,
            # and both attempt device_add → race. Wrap the slot-pick →
            # device_add window in a per-(lab, node) "node-scoped" lock so
            # only one attach picks a slot at a time. The per-(lab, node,
            # iface) mutex (US-204b contract) is still held by the caller
            # for delete-vs-attach serialization on the same iface.
            from app.services.runtime_mutex import runtime_mutex as _mutex

            with _mutex.acquire_node_sync(lab_id, int(node_id)):
                try:
                    slot = self._find_free_pcie_slot(
                        socket_path,
                        max_nics,
                        reserved_slots=runtime.get("allocated_slots") or [],
                    )
                except NodeRuntimeError:
                    raise
                except Exception as exc:  # noqa: BLE001 — typed below
                    raise NodeRuntimeError(
                        f"QMP query-pci failed during hot-add: {exc}"
                    ) from exc

                if slot is None:
                    raise NodeRuntimeError(
                        f"All {max_nics} hot-plug slots in use on this VM. To grow the "
                        "pool, edit the template's `capabilities.max_nics` in "
                        "backend/templates/qemu/{type}/{template}.yml and restart "
                        "this node."
                    )

                # Reserve the slot in-runtime BEFORE issuing device_add so a
                # concurrent attach that grabs the node-lock immediately
                # after we release it sees the slot as taken even though
                # query-pci has not yet observed it. We move pending →
                # final on success or strip on rollback.
                with self._lock:
                    allocated_slots = list(runtime.get("allocated_slots") or [])
                    if int(slot) not in allocated_slots:
                        allocated_slots.append(int(slot))
                    runtime["allocated_slots"] = allocated_slots

                tap_provisioned = False
                bridge_attached = False
                netdev_added = False
                device_added = False
                slot_reserved_in_runtime = True
                timeout_seen = False
                try:
                    # ----- Step 3: tap_add --------------------------------
                    host_net.tap_add(tap)
                    tap_provisioned = True

                    # ----- Step 4: link_master_any (TAP -> bridge) ------
                    # Driver-aware dispatcher routes ``br-eth*`` to the
                    # host helper iff runtime.driver=='bridge_cloud'.
                    host_net.link_master_any(tap, bridge, driver=runtime_driver)
                    bridge_attached = True
                    # Bring the host side of the TAP up so traffic can flow.
                    host_net.link_up(tap)

                    # ----- Step 5: QMP netdev_add -------------------------
                    try:
                        netdev_response = self._qmp_command(
                            socket_path,
                            "netdev_add",
                            {
                                "type": "tap",
                                "id": netdev_id,
                                "ifname": tap,
                                "script": "no",
                                "downscript": "no",
                            },
                        )
                    except NodeRuntimeQMPTimeout:
                        # Transport timeout: QEMU may already have created
                        # the netdev — assume YES so rollback issues
                        # netdev_del idempotently.
                        netdev_added = True
                        timeout_seen = True
                        raise
                    if isinstance(netdev_response, dict) and "error" in netdev_response:
                        raise NodeRuntimeError(
                            f"QMP netdev_add failed: {netdev_response['error']}"
                        )
                    netdev_added = True

                    # ----- Step 6: QMP device_add -------------------------
                    device_args: dict[str, Any] = {
                        "driver": nic_model,
                        "id": device_id,
                        "netdev": netdev_id,
                        "bus": f"rp{slot}",
                    }
                    if planned_mac:
                        device_args["mac"] = planned_mac
                    mtu = self._qemu_host_mtu(nic_model, bridge)
                    if mtu is not None:
                        device_args["host_mtu"] = mtu
                    try:
                        device_response = self._qmp_command(
                            socket_path, "device_add", device_args
                        )
                    except NodeRuntimeQMPTimeout:
                        # Transport timeout: QEMU may already have created
                        # the device — assume YES so rollback issues
                        # device_del idempotently.
                        device_added = True
                        timeout_seen = True
                        raise
                    if isinstance(device_response, dict) and "error" in device_response:
                        raise NodeRuntimeError(
                            f"QMP device_add failed: {device_response['error']}"
                        )
                    device_added = True
                except Exception:
                    # 6-step rollback per plan §US-303. Each cleanup is wrapped
                    # in try/except so a rollback failure logs but does not mask
                    # the original error.
                    #
                    # US-303 codex iter1 HIGH-1: on a transport-level
                    # timeout, we cannot tell whether QEMU applied the
                    # command. We must run BOTH device_del and netdev_del
                    # idempotently — if QEMU never applied the command, the
                    # *_del will return "no such device" / "no such netdev"
                    # and we swallow it (the inner try/except).
                    if device_added:
                        try:
                            self._qmp_command(
                                socket_path, "device_del", {"id": device_id}
                            )
                        except Exception:  # noqa: BLE001
                            _logger.exception(
                                "rollback: QMP device_del(%s) failed", device_id
                            )
                    if netdev_added:
                        try:
                            self._qmp_command(
                                socket_path, "netdev_del", {"id": netdev_id}
                            )
                        except Exception:  # noqa: BLE001
                            _logger.exception(
                                "rollback: QMP netdev_del(%s) failed", netdev_id
                            )
                    if bridge_attached:
                        try:
                            host_net.link_set_nomaster(tap)
                        except Exception:  # noqa: BLE001
                            _logger.exception(
                                "rollback: link_set_nomaster(%s) failed", tap
                            )
                    if tap_provisioned:
                        try:
                            host_net.tap_del(tap)
                        except Exception:  # noqa: BLE001
                            try:
                                host_net.try_link_del(tap)
                            except Exception:  # noqa: BLE001
                                _logger.exception(
                                    "rollback: tap_del(%s) failed", tap
                                )
                    # Release the pending slot reservation so a retry can
                    # pick it up.
                    if slot_reserved_in_runtime:
                        with self._lock:
                            allocated = list(runtime.get("allocated_slots") or [])
                            runtime["allocated_slots"] = [
                                s for s in allocated if int(s) != int(slot)
                            ]
                    # Suppress the unused-flag lint warning while keeping
                    # the timeout context for future debugging.
                    _ = timeout_seen
                    raise

        # ----- US-204b: bump current_attach_generation ----------------
        new_generation = self._bump_interface_attach_generation(
            runtime, int(interface_index)
        )

        new_attachment = {
            "interface_index": int(interface_index),
            "network_id": int(network_id),
            "bridge_name": bridge,
            "tap_name": tap,
            "slot": None if is_boot_nic else int(slot),
            "boot_nic": is_boot_nic,
            "nic_model": nic_model,
            "attach_generation": new_generation,
            "planned_mac": planned_mac or "",
        }

        # Persist the new attachment + tap onto the runtime record so
        # stop-time cleanup sweeps the TAP (matches initial-attach
        # contract at ``_stop_qemu_runtime``). The slot was already
        # reserved during the slot-pick window above; we just add the
        # attachment record + TAP name here.
        with self._lock:
            attachments_list = list(runtime.get("interface_attachments") or [])
            attachments_list.append(new_attachment)
            runtime["interface_attachments"] = attachments_list
            tap_names = list(runtime.get("tap_names") or [])
            if tap not in tap_names:
                tap_names.append(tap)
            runtime["tap_names"] = tap_names
        self._persist_runtime(runtime)

        # US-303 codex iter1: persist the computed planned_mac onto
        # ``interface.planned_mac`` in lab.json so the live-MAC mismatch
        # detection path (``_read_qemu_live_mac``) can compare against
        # the value we actually passed to device_add. Without this, the
        # ``firstmac`` default case would leave ``interface.planned_mac``
        # empty and the mismatch detector would have nothing to compare
        # against.
        # The caller that holds the lab lock records the MAC in its own copy
        # of the lab: taking the same, non-reentrant lock here would wait out
        # the whole timeout on the event loop (#331).
        if planned_mac and not _lab_lock_held:
            try:
                self._persist_planned_mac_to_lab_json(
                    lab_id, int(node_id), int(interface_index), planned_mac
                )
            except Exception:  # noqa: BLE001 — best-effort, observability only
                _logger.exception(
                    "failed to persist planned_mac=%s for "
                    "lab=%s node=%s iface=%s",
                    planned_mac,
                    lab_id,
                    node_id,
                    interface_index,
                )

        return new_attachment

    # ------------------------------------------------------------------
    # US-304 — QMP-driven hot-remove NIC for running QEMU nodes
    # ------------------------------------------------------------------

    def detach_qemu_interface(
        self,
        lab_id: str,
        node_id: int,
        interface_index: int,
        *,
        lab_path: str | None = None,
        expected_generation: int | None = None,
    ) -> dict[str, Any]:
        """US-304 PUBLIC hot-remove NIC for a running QEMU node.

        Acquires the per-``(lab_id, node_id, interface_index)`` mutex
        internally (mirrors :meth:`attach_qemu_interface`) and delegates
        to :meth:`_detach_qemu_interface_locked`. Used by callers that do
        NOT already hold the mutex on entry (e.g. direct API entrypoints).
        ``link_service.delete_link`` instead acquires the mutex itself
        and calls the locked helper directly to avoid double-acquisition.

        ``lab_path`` is accepted as a forward-compat hook for log
        contextualisation; the detach itself is fully driven by the
        in-process runtime registry (no lab.json read required).

        ``expected_generation`` mirrors the US-204b freshness contract on
        the docker detach path: when supplied, it is compared against the
        runtime's per-interface ``current_attach_generation`` before any
        QMP traffic. A stale rollback (older generation than the live
        attachment) returns ``state='stale_noop'`` without issuing
        ``device_del`` — preventing a stale delete/rollback from tearing
        down a NEWER QEMU NIC that reuses the same ``dev{iface}`` /
        ``net{iface}`` QMP IDs.

        Returns a result dict whose ``state`` field is one of:
          * ``"detached"`` — device gone from QMP within the bounded
            poll window; ``netdev_del`` + ``tap_del`` were issued.
          * ``"forced"`` — guest never ejected the device; the TAP was
            detached from the bridge (kernel-side stop) but ``netdev_del``
            and ``tap_del`` were intentionally skipped because the QMP
            side still holds the device.
          * ``"absent"`` — no runtime record / no matching attachment
            (idempotent double-delete).
          * ``"stale_noop"`` — ``expected_generation`` did not match the
            current runtime generation; nothing was changed.
        """
        from app.services.runtime_mutex import runtime_mutex

        with runtime_mutex.acquire_sync(lab_id, node_id, interface_index):
            return self._detach_qemu_interface_locked(
                lab_id,
                node_id,
                interface_index,
                lab_path=lab_path,
                expected_generation=expected_generation,
            )

    def _detach_qemu_interface_locked(
        self,
        lab_id: str,
        node_id: int,
        interface_index: int,
        *,
        lab_path: str | None = None,
        expected_generation: int | None = None,
    ) -> dict[str, Any]:
        """US-304 PRIVATE hot-remove NIC. Mutex MUST be held.

        Sequence (per plan §US-304 acceptance criteria):

          1. QMP ``device_del id=dev{interface_index}``. If QEMU returns
             ``DeviceNotFound`` (race A — delete arrived before add
             completed), sleep 0.5s and retry once; if still
             ``DeviceNotFound``, treat as already-detached success
             (idempotent double-delete).
          2. Bounded poll: ``query-pci`` every 500ms for up to 8s
             (16 iterations). Device is "gone" when no
             ``qdev_id == f"dev{interface_index}"`` appears anywhere in
             the bus->devices arrays.
          3a. Happy path (gone within timeout): QMP ``netdev_del`` ->
              ``host_net.tap_del(tap_name)``.
          3b. Forced fallback (still present at 8s):
              ``host_net.link_set_nomaster(tap_name)`` so packets stop
              flowing kernel-side; do NOT call ``tap_del`` or
              ``netdev_del`` because the QEMU side still references the
              device until guest reboot. Publish a ``node_warning`` WS
              event so the UI can surface "restart node to fully clean".

        Transport-level errors (``NodeRuntimeQMPTimeout``) on
        ``device_del``, ``netdev_del``, or ``query-pci`` propagate — they
        are NOT swallowed as forced-fallback (transport timeout != guest
        didn't eject).

        Generation tokens: bump ``current_attach_generation`` for this
        interface AFTER the kernel objects are removed (happy path) so a
        stale concurrent attach doesn't race a freshly torn-down NIC.
        Forced fallback also bumps the generation because lab.json's
        ``links[]`` will be the source of truth and the kernel-side
        object is no longer reachable.
        """
        # Lock ordering invariant (issue #175): per-iface mutex acquired
        # FIRST by external caller; node-mutex acquired here SECOND. Same
        # contract as :meth:`_attach_qemu_interface_locked`.
        from app.services.runtime_mutex import runtime_mutex

        # Defensive contract: catches accidental bypass of the public API.
        assert runtime_mutex.is_held(lab_id, node_id, interface_index), (
            f"_detach_qemu_interface_locked called without the per-"
            f"(lab, node, iface) mutex held for "
            f"({lab_id!r}, {node_id}, {interface_index}); use the public "
            f"detach_qemu_interface(...) entrypoint or acquire "
            f"runtime_mutex.acquire(...) yourself."
        )

        # Issue #175 (C1): acquire node-scoped mutex AFTER per-iface
        # mutex. Wraps the entire host-side + runtime mutation body.
        with runtime_mutex.acquire_node_sync(lab_id, node_id):
            return self._detach_qemu_interface_inner(
                lab_id,
                node_id,
                interface_index,
                lab_path=lab_path,
                expected_generation=expected_generation,
            )

    def _detach_qemu_interface_inner(
        self,
        lab_id: str,
        node_id: int,
        interface_index: int,
        *,
        lab_path: str | None = None,
        expected_generation: int | None = None,
    ) -> dict[str, Any]:
        """Body of :meth:`_detach_qemu_interface_locked`. Caller holds
        BOTH the per-iface mutex and the per-(lab, node) node-scoped
        mutex (issue #175 C1).
        """
        runtime = self._runtime_record(lab_id, node_id, include_stopped=True)
        if runtime is None:
            # No runtime record means the node already stopped or never
            # started — nothing to detach. Treat as idempotent absent.
            return {"state": "absent", "reason": "no runtime record"}
        if runtime.get("kind") != "qemu":
            # Wrong runtime kind — caller (link_service) routes by kind so
            # this should never happen, but keep it defensive.
            return {
                "state": "absent",
                "reason": f"runtime kind={runtime.get('kind')!r}, expected 'qemu'",
            }

        # Locate the matching attachment record. Missing means the iface
        # is already detached — idempotent no-op.
        attachments = runtime.get("interface_attachments") or []
        target = None
        target_index = None
        for index, entry in enumerate(attachments):
            if int(entry.get("interface_index", -1)) == int(interface_index):
                target = entry
                target_index = index
                break
        if target is None:
            return {"state": "absent", "reason": "no attachment record"}

        # US-204b generation-token check (mirrors
        # :meth:`_detach_docker_interface_locked`). Use the interface's
        # ``current_attach_generation`` (the freshness oracle) — NOT the
        # attachment's own ``attach_generation`` — so a fresh re-attach
        # (which bumped ``current_attach_generation`` past the caller's
        # ``expected_generation``) correctly invalidates a stale rollback.
        # Without this guard, a stale delete/rollback could tear down a
        # NEWER QEMU NIC because QMP IDs reuse ``dev{iface}`` /
        # ``net{iface}`` deterministically.
        current_gen = self._interface_attach_generation(
            runtime, int(interface_index)
        )
        if expected_generation is not None and int(expected_generation) != int(current_gen):
            _logger.info(
                "stale qemu detach for gen %s (current %s), ignoring "
                "(lab=%s node=%s iface=%s)",
                expected_generation,
                current_gen,
                lab_id,
                node_id,
                interface_index,
            )
            return {
                "state": "stale_noop",
                "expected_generation": int(expected_generation),
                "current_attach_generation": int(current_gen),
            }

        socket_path = runtime.get("qmp_socket") or ""
        if not socket_path:
            work_dir = runtime.get("work_dir")
            socket_path = str(Path(work_dir) / "qmp.sock") if work_dir else ""
        if not socket_path:
            raise NodeRuntimeError(
                f"Cannot hot-detach interface on node {node_id}: QMP socket "
                "path is not set on the runtime record."
            )

        device_id = f"dev{int(interface_index)}"
        netdev_id = f"net{int(interface_index)}"
        tap = target.get("tap_name") or host_net.tap_name(
            lab_id, int(node_id), int(interface_index)
        )
        slot = target.get("slot")
        is_boot_nic = bool(target.get("boot_nic", False))

        device_already_gone = False
        forced_fallback = False

        if is_boot_nic:
            # Issue #174: Boot-time NIC is permanently bound to a TAP at
            # start. Detach is a host-only op: drop guest carrier via QMP,
            # detach the TAP from the bridge. Do NOT delete the TAP — it
            # stays alive for the QEMU lifetime so the e1000 ↔ TAP peer
            # remains valid for any future re-attach.
            try:
                self._qmp_command(
                    socket_path,
                    "set_link",
                    {"name": netdev_id, "up": False},
                )
            except Exception:  # noqa: BLE001
                _logger.exception(
                    "detach boot-nic: set_link(%s, up=False) failed (best-effort)",
                    netdev_id,
                )
            # Issue #175 (M3): link_set_nomaster failure is a HARD detach
            # failure. If we swallow it, the TAP stays on the bridge, packets
            # still flow, and the system thinks the detach succeeded (the
            # attachment record below would get dropped + generation bumped
            # + lab.json link removed → no way to retry). Match the prior
            # 'Codex hotfix HIGH-2' contract for hot-plug detach: raise so
            # link_service.delete_link surfaces the failure to the caller and
            # leaves interface_attachments / current_attach_generation /
            # lab.json UNCHANGED for retry.
            host_net.link_set_nomaster(tap)
            device_gone = True
        else:
            # ----- Step 1: device_del with race-A retry ------------------
            device_del_response = self._qmp_command(
                socket_path, "device_del", {"id": device_id}
            )
            if (
                isinstance(device_del_response, dict)
                and isinstance(device_del_response.get("error"), dict)
            ):
                err = device_del_response["error"]
                err_class = str(err.get("class", "")) if isinstance(err, dict) else ""
                if err_class == "DeviceNotFound":
                    # Race A: ``device_del`` arrived before the create-side
                    # flushed ``device_add`` to ``query-pci`` visibility.
                    # Plan §US-304 acceptance criteria: "wait up to 2s for
                    # the create-side lock to finish, then retry once."
                    #
                    # Codex hotfix MEDIUM-1: the previous implementation was
                    # a fixed ``sleep(0.5)`` + one retry. If ``device_add``
                    # visibility lagged past 500ms, that classified the NIC
                    # as "already gone" and tore down ``netdev`` / TAP while
                    # the device was about to appear.
                    #
                    # Real bounded wait: poll ``query-pci`` every 100ms for
                    # the device to APPEAR, up to 2.0s total. As soon as it
                    # is visible (or the budget expires), retry ``device_del``
                    # exactly once. Treat second-call ``DeviceNotFound`` as
                    # idempotent success (the device was never created).
                    _RACE_A_BUDGET_S = 2.0
                    _RACE_A_CADENCE_S = 0.1
                    _race_a_iters = max(1, int(_RACE_A_BUDGET_S / _RACE_A_CADENCE_S))
                    for _race_a_i in range(_race_a_iters):
                        if not self._qemu_device_gone(socket_path, device_id):
                            # Device became visible — break and retry.
                            break
                        time.sleep(_RACE_A_CADENCE_S)
                    retry_response = self._qmp_command(
                        socket_path, "device_del", {"id": device_id}
                    )
                    if (
                        isinstance(retry_response, dict)
                        and isinstance(retry_response.get("error"), dict)
                        and str(retry_response["error"].get("class", ""))
                        == "DeviceNotFound"
                    ):
                        device_already_gone = True
                    elif (
                        isinstance(retry_response, dict)
                        and isinstance(retry_response.get("error"), dict)
                    ):
                        raise NodeRuntimeError(
                            f"QMP device_del retry failed: {retry_response['error']}"
                        )
                    # else: retry succeeded — fall through to bounded poll.
                else:
                    raise NodeRuntimeError(
                        f"QMP device_del failed: {err}"
                    )

            # ----- Step 2: bounded poll for device removal ---------------
            # 16 iterations * 500ms = 8s ceiling per plan §US-304.
            device_gone = device_already_gone
            if not device_gone:
                for _iteration in range(16):
                    if self._qemu_device_gone(socket_path, device_id):
                        device_gone = True
                        break
                    time.sleep(0.5)

            if device_gone:
                # ----- Step 3a: happy path — netdev_del + tap_del -------
                # Order: issue netdev_del first; on transport timeout we
                # STILL run tap_del so the kernel TAP doesn't leak (the
                # host-side cleanup is not impacted by a QMP transport
                # blip). The exception is re-raised AFTER the host-side
                # cleanup. In-band ``netdev_del`` errors that look like
                # "no such netdev" are absorbed (the netdev was already
                # removed); other in-band errors are deferred until after
                # tap_del runs so the host-side still gets cleaned up.
                netdev_del_error: dict[str, Any] | None = None
                netdev_transport_error: NodeRuntimeQMPTimeout | None = None
                try:
                    netdev_del_response = self._qmp_command(
                        socket_path, "netdev_del", {"id": netdev_id}
                    )
                except NodeRuntimeQMPTimeout as exc:
                    # Transport timeout: cleanup host side first, raise after.
                    netdev_transport_error = exc
                    netdev_del_response = None
                if isinstance(netdev_del_response, dict) and isinstance(
                    netdev_del_response.get("error"), dict
                ):
                    err = netdev_del_response["error"]
                    err_class = str(err.get("class", ""))
                    err_desc = str(err.get("desc", "")).lower()
                    # An idempotent "no such netdev" reply is fine — netdev
                    # was already removed by an earlier rollback. Match by
                    # err_class plus a description heuristic (QEMU's reply
                    # is a GenericError with "not found" in the desc).
                    idempotent = (
                        err_class == "DeviceNotFound"
                        or "no" in err_desc
                        or "not found" in err_desc
                    )
                    if not idempotent:
                        netdev_del_error = err

                # tap_del is best-effort with a typed propagation: if the
                # TAP is already gone (HostNetEINVAL), swallow it; any
                # other helper error propagates so the caller can roll back.
                try:
                    host_net.tap_del(tap)
                except host_net.HostNetEINVAL:
                    pass

                if netdev_transport_error is not None:
                    raise netdev_transport_error
                if netdev_del_error is not None:
                    raise NodeRuntimeError(
                        f"QMP netdev_del failed: {netdev_del_error}"
                    )
            else:
                # ----- Step 3b: forced fallback --------------------------
                # Codex hotfix HIGH-2: ``link_set_nomaster`` failure is a
                # HARD detach failure. Previously we swallowed it, then
                # still tore down runtime state, released the slot, bumped
                # the generation, and let ``link_service.delete_link``
                # remove the link from ``lab.json`` — leaving live bridge
                # connectivity behind while reporting success and making
                # retry impossible because the attachment row was gone.
                #
                # Re-raise as ``host_net.HostNetError`` so ``delete_link``
                # surfaces the failure to the caller, leaves
                # ``interface_attachments`` / ``allocated_slots`` /
                # ``current_attach_generation`` UNCHANGED, and keeps
                # ``lab.json`` + IPAM intact for retry.
                forced_fallback = True
                host_net.link_set_nomaster(tap)
                # Publish a ws_hub warning so the UI can surface that the
                # guest did not eject the NIC.
                try:
                    self._publish_node_warning(
                        lab_id=lab_id,
                        node_id=int(node_id),
                        interface_index=int(interface_index),
                        message="guest did not eject NIC; restart node to fully clean",
                    )
                except Exception:  # noqa: BLE001
                    _logger.exception(
                        "us-304 forced-fallback: ws warning publish failed "
                        "(lab=%s node=%s iface=%s)",
                        lab_id,
                        node_id,
                        interface_index,
                    )

        # ----- Drop attachment + slot reservation from runtime ---------
        with self._lock:
            attachments_list = list(runtime.get("interface_attachments") or [])
            if target_index is not None and target_index < len(attachments_list):
                # Re-locate by interface_index to be robust against any
                # concurrent mutation between probe and now.
                for idx, entry in enumerate(attachments_list):
                    if int(entry.get("interface_index", -1)) == int(interface_index):
                        attachments_list.pop(idx)
                        break
            runtime["interface_attachments"] = attachments_list

            # Happy path: drop the TAP from the runtime's tap_names so
            # stop-time sweep doesn't double-process. Forced fallback:
            # leave the TAP entry in place so stop-time cleanup still
            # removes the kernel object on node restart.
            #
            # Issue #174: boot-NIC TAPs are permanent for the QEMU lifetime
            # (the e1000 peer is bound to it). Keep them in tap_names so
            # stop-time sweep removes them on node stop.
            if not forced_fallback and not is_boot_nic:
                tap_names = [
                    t for t in (runtime.get("tap_names") or []) if t != tap
                ]
                runtime["tap_names"] = tap_names

            # Release the slot reservation so a future hot-add can pick
            # it up. Forced fallback also releases — the QEMU side still
            # holds the device, but our in-process tracking should
            # reflect "intent to remove" so a re-attach with a different
            # iface_index can use the slot pool. The QEMU device_add
            # would still collide with the stale guest device but that
            # is exactly the "restart node" message we surfaced.
            if slot is not None:
                allocated = list(runtime.get("allocated_slots") or [])
                runtime["allocated_slots"] = [
                    s for s in allocated if int(s) != int(slot)
                ]

        # Bump the generation so concurrent / future attach operations
        # observe a fresh ``current_attach_generation`` and a stale
        # rollback re-attach is invalidated.
        new_generation = self._bump_interface_attach_generation(
            runtime, int(interface_index)
        )
        self._persist_runtime(runtime)

        result: dict[str, Any] = {
            "state": "forced" if forced_fallback else "detached",
            "interface_index": int(interface_index),
            "tap_name": tap,
            "current_attach_generation": int(new_generation),
        }
        if device_already_gone:
            result["device_already_gone"] = True
        return result

    def _qemu_device_gone(self, socket_path: str, device_id: str) -> bool:
        """Return True iff ``query-pci`` shows no device with
        ``qdev_id == device_id`` anywhere in the bus->devices arrays.

        Used by US-304 hot-remove to bound-poll guest ejection.

        Codex hotfix MEDIUM-2: walks the FULL nested ``pci_bridge``
        subtree exhaustively. The previous implementation only walked
        the top-level ``bus.devices`` array and ONE ``pci_bridge.devices``
        level — for deeper PCIe topologies (bridge under bridge under
        bridge), it returned ``True`` (gone) too early, causing the
        detach path to run ``netdev_del`` / ``tap_del`` while the device
        was still present in QEMU. We now recurse into every nested
        ``pci_bridge.devices`` subtree until exhaustion.
        """
        response = self._qmp_command(socket_path, "query-pci")
        if not isinstance(response, dict):
            raise NodeRuntimeError(
                "QMP query-pci returned non-dict response during detach poll"
            )
        if "error" in response:
            raise NodeRuntimeError(
                f"QMP query-pci returned error during detach poll: "
                f"{response['error']}"
            )
        buses = response.get("return")
        if not isinstance(buses, list):
            return True  # malformed but device certainly not present

        def _device_present_in_subtree(devices: Any) -> bool:
            """Recurse through ``devices`` and any nested
            ``pci_bridge.devices`` subtrees until exhaustion.
            """
            if not isinstance(devices, list):
                return False
            for device in devices:
                if not isinstance(device, dict):
                    continue
                if str(device.get("qdev_id") or "") == device_id:
                    return True
                bridge = device.get("pci_bridge")
                if isinstance(bridge, dict):
                    if _device_present_in_subtree(bridge.get("devices")):
                        return True
            return False

        for bus in buses:
            if not isinstance(bus, dict):
                continue
            if _device_present_in_subtree(bus.get("devices")):
                return False
        return True

    def _publish_node_warning(
        self,
        *,
        lab_id: str,
        node_id: int,
        interface_index: int,
        message: str,
    ) -> None:
        """Send a forced-detach warning on the backend's WebSocket loop."""
        from app.services.ws_hub import ws_hub  # local import — cycle-free

        payload = {
            "node_id": int(node_id),
            "interface_index": int(interface_index),
            "message": message,
        }
        async def publish() -> None:
            try:
                await publish_runtime_event(
                    ws_hub, self.settings.LABS_DIR, lab_id, "node_warning", payload,
                )
            except Exception:
                _logger.exception("Could not publish the node runtime warning")

        self._schedule_runtime_task(publish)

    def _qmp_command(
        self, socket_path: str, command: str, arguments: dict[str, Any] | None = None
    ) -> dict[str, Any]:
        """Send a QMP command with optional arguments and return the parsed
        response dict. Wraps :func:`_default_qmp_client` so tests can
        monkey-patch the underlying transport via ``self._qmp_client``.

        US-303 codex iter1 HIGH-1: socket-level errors / timeouts
        (``OSError``, :class:`socket.timeout`) are wrapped in
        :class:`NodeRuntimeQMPTimeout` so the hot-add rollback dispatcher
        can recognise the ambiguous "may have applied in QEMU" case and
        run the FULL idempotent rollback chain. In-band command errors
        (``response["error"]``) are still returned verbatim — they are
        unambiguous failures.
        """
        # The default_qmp_client signature ``(socket_path, command)`` does
        # not accept arguments; for commands needing arguments we go
        # through a lightweight inline path (``netdev_add``, ``device_add``,
        # ``netdev_del``, ``device_del``). Tests can monkey-patch
        # ``self._qmp_client`` to a callable accepting
        # ``(socket_path, command, arguments)`` to capture both pieces.
        client = self._qmp_client
        try:
            try:
                # Test-injected client may accept a 3rd positional arg.
                return client(socket_path, command, arguments) if arguments else client(socket_path, command)  # type: ignore[call-arg]
            except TypeError:
                # Fall back to default 2-arg signature: encode arguments inline
                # via the bare socket protocol.
                return _qmp_send_with_args(socket_path, command, arguments)
        except (OSError, socket.timeout) as exc:
            # Transport-level failure: socket closed mid-flight, host
            # network blip, command exceeded ``sock.settimeout``. We do
            # NOT know whether QEMU applied the command, so the caller
            # MUST run the full rollback chain.
            raise NodeRuntimeQMPTimeout(
                f"QMP {command} transport error on {socket_path}: {exc}"
            ) from exc

    def set_qemu_nic_link(
        self, lab_id: str, node_id: int, interface_index: int, *, up: bool
    ) -> tuple[bool, str | None]:
        """Best-effort QMP ``set_link`` for ``net{interface_index}``.

        Returns ``(ok, reason)``. ``ok`` is True only when QEMU returned a
        successful (non-error) response. The QMP ``name`` is the **netdev
        id** (``net{index}``) which exists on both boot-time and hot-added
        NICs, so this works for hubport-backed and tap-backed NICs alike.

        The runtime mutex is intentionally NOT acquired — set_link is
        idempotent and a missed flip during a concurrent attach will be
        corrected by the caller's own attach/detach path or the next
        reconcile pass.
        """
        runtime = self._runtime_record(lab_id, node_id)
        if runtime is None:
            return False, "no runtime record"
        if str(runtime.get("kind") or "") != "qemu":
            return False, f"runtime kind={runtime.get('kind')!r}"
        socket_path = runtime.get("qmp_socket") or ""
        if not socket_path:
            work_dir = runtime.get("work_dir")
            socket_path = str(Path(work_dir) / "qmp.sock") if work_dir else ""
        if not socket_path:
            return False, "no qmp socket"
        try:
            response = self._qmp_command(
                socket_path,
                "set_link",
                {"name": f"net{int(interface_index)}", "up": bool(up)},
            )
        except NodeRuntimeQMPTimeout as exc:
            return False, f"qmp transport: {exc}"
        if isinstance(response, dict) and isinstance(response.get("error"), dict):
            return False, f"qmp error: {response['error']}"
        return True, None

    def reconcile_qemu_node_links(
        self, lab_id: str, lab_data: dict, node: dict, *, batch_host: bool = False,
    ) -> dict:
        """Issue #174: converge runtime + kernel state for a running QEMU
        node to match ``lab_data["links"]`` for every BOOT-time interface
        (idx < ``boot_ethernet``).

        For each declared link to (node, idx):
          * Ensure host TAP exists, master == expected bridge, UP.
          * QMP ``set_link netN up=true``.
          * Add a matching ``interface_attachments`` entry if missing.

        For each unconnected boot iface with no attachment record:
          * link_set_nomaster + QMP ``set_link netN up=false``. TAP stays.
          * Do not add an ``interface_attachments`` record.

        For each ``interface_attachments`` entry on a boot iface NOT in the
        declared links:
          * link_set_nomaster + QMP ``set_link netN up=false``. TAP stays.
          * Drop the attachment record.

        Hot-plug ifaces (idx >= ``boot_ethernet``) are NOT touched here —
        they have their own US-303/US-304 paths. Drift on those is logged
        as a warning so the operator can investigate.

        Returns a summary dict for observability:
            {"node_id", "applied": [...], "pinned_down": [...], "removed": [...],
             "warnings": [...], "skipped_hotplug": [...]}.
        """
        try:
            node_id = int(node.get("id"))
        except (TypeError, ValueError):
            return {"node_id": None, "applied": [], "pinned_down": [], "removed": [], "warnings": [], "skipped_hotplug": []}

        # Issue #175 (C1): serialize the entire reconcile pass against
        # concurrent attach/detach/start/stop to prevent interleaved persist writes.
        from app.services.runtime_mutex import runtime_mutex

        with runtime_mutex.acquire_node_sync(lab_id, node_id):
            return self._reconcile_qemu_node_links_locked(
                lab_id, lab_data, node, node_id, batch_host=batch_host,
            )

    @staticmethod
    def _reconcile_boot_taps(
        lab_id: str,
        node_id: int,
        boot_ethernet: int,
        expected: dict[int, dict],
        attachments: list[dict],
        *,
        mgmt_nic_index: int | None = None,
    ) -> dict[int, str]:
        """Apply planned host changes before setting a node's guest carrier."""
        changes: dict[str, host_net.TapChange] = {}
        indices: dict[str, list[int]] = {}
        failures: dict[int, str] = {}
        connected_taps = {want["tap_name"] for want in expected.values()}
        recorded_taps = {}
        for entry in attachments:
            try:
                index = int(entry.get("interface_index", -1))
            except (TypeError, ValueError):
                continue
            if (
                0 <= index < boot_ethernet
                and index not in expected
                and entry.get("boot_nic")
                and (mgmt_nic_index is None or index != mgmt_nic_index)
            ):
                tap = entry.get("tap_name") or host_net.tap_name(lab_id, node_id, index)
                if recorded_taps.setdefault(index, tap) != tap:
                    failures[index] = "Conflicting stale TAP records for this interface."

        for index in range(boot_ethernet):
            if mgmt_nic_index is not None and index == mgmt_nic_index:
                continue
            if index in failures:
                continue
            want = expected.get(index)
            tap = (
                want["tap_name"] if want else
                recorded_taps.get(index) or host_net.tap_name(lab_id, node_id, index)
            )
            try:
                if want:
                    change = host_net.tap_attachment_change(tap, want["bridge_name"], want.get("driver"))
                else:
                    if tap in connected_taps:
                        failures[index] = "Stale TAP record conflicts with a connected interface."
                        continue
                    exists, master, _up = host_net.link_state(tap)
                    change = {"detach": True} if exists and master is not None else {}
            except host_net.HostNetError as exc:
                failures[index] = str(exc)
                continue
            if change:
                changes[tap] = change
                indices.setdefault(tap, []).append(index)

        try:
            errors = host_net.reconcile_taps(changes)
        except host_net.HostNetError as exc:
            errors = dict.fromkeys(changes, str(exc))
        for tap, error in errors.items():
            failures.update(dict.fromkeys(indices[tap], error))
        return failures
    def _reconcile_qemu_node_links_locked(
        self,
        lab_id: str,
        lab_data: dict,
        node: dict,
        node_id: int,
        *,
        batch_host: bool = False,
    ) -> dict:
        """Body of :meth:`reconcile_qemu_node_links`. Caller holds the
        per-(lab, node) node-scoped mutex (issue #175 C1).
        """
        # #438: the links' control records shape each TAP and may hold a
        # carrier down; the reconciler converges to them like to the links.
        from app.services import lab_link_runtime

        runtime = self._runtime_record(lab_id, node_id)
        if runtime is None or runtime.get("kind") != "qemu":
            return {"node_id": node_id, "applied": [], "pinned_down": [], "removed": [], "warnings": [], "skipped_hotplug": []}

        boot_ethernet = int(runtime.get("boot_ethernet") or 0)
        raw_mgmt_idx = runtime.get("mgmt_nic_index")
        mgmt_nic_index = int(raw_mgmt_idx) if raw_mgmt_idx is not None else None

        # Build expected boot-iface attachments from the lab's links[].
        expected: dict[int, dict] = {}
        for link in lab_data.get("links", []) or []:
            attach_gen = (link.get("runtime") or {}).get("attach_generation")
            for endpoint, peer in (
                (link.get("from"), link.get("to")),
                (link.get("to"), link.get("from")),
            ):
                if not isinstance(endpoint, dict) or not isinstance(peer, dict):
                    continue
                try:
                    if int(endpoint.get("node_id", -1)) != node_id:
                        continue
                except (TypeError, ValueError):
                    continue
                if "interface_index" not in endpoint:
                    continue
                try:
                    idx = int(endpoint["interface_index"])
                except (TypeError, ValueError):
                    continue
                if idx >= boot_ethernet or (mgmt_nic_index is not None and idx == mgmt_nic_index):
                    continue
                # The peer must point at a network for this to be a TAP-on-bridge link.
                if "network_id" not in peer:
                    continue
                try:
                    network_id = int(peer["network_id"])
                except (TypeError, ValueError):
                    continue
                networks = lab_data.get("networks") or {}
                net = networks.get(str(network_id)) or {}
                bridge = host_net.bridge_name(*bridge_identity(lab_id, network_id, net))
                # Allow per-network override.
                rt = net.get("runtime") or {}
                if isinstance(rt.get("bridge_name"), str) and rt["bridge_name"]:
                    bridge = rt["bridge_name"]
                # #438: a link's control record may hold this carrier down.
                control = lab_link_runtime.saved_control(link)
                expected[idx] = {
                    "interface_index": idx,
                    "network_id": network_id,
                    "bridge_name": bridge,
                    "driver": rt.get("driver"),
                    "tap_name": host_net.tap_name(lab_id, node_id, idx),
                    "attach_generation": int(attach_gen) if attach_gen else 1,
                    "up": True if control is None else control.up,
                    "control": control,
                }

        applied: list[dict] = []
        pinned_down: list[dict] = []
        removed: list[dict] = []
        warnings: list[dict] = []
        skipped_hotplug: list[dict] = []

        socket_path = runtime.get("qmp_socket") or ""
        if not socket_path:
            work_dir = runtime.get("work_dir")
            socket_path = str(Path(work_dir) / "qmp.sock") if work_dir else ""

        # ---- Phase 1: ensure expected attachments are present ----------
        with self._lock:
            attachments = list(runtime.get("interface_attachments") or [])

        host_failures = (
            self._reconcile_boot_taps(
                lab_id,
                node_id,
                boot_ethernet,
                expected,
                attachments,
                mgmt_nic_index=mgmt_nic_index,
            )
            if batch_host else {}
        )
        warnings.extend(
            {"interface_index": idx, "reason": reason} for idx, reason in host_failures.items()
        )

        for idx, want in expected.items():
            if idx in host_failures:
                continue
            tap = want["tap_name"]
            bridge = want["bridge_name"]
            try:
                # #277: consult sysfs link state first and only issue the
                # privileged helper spawns the kernel state doesn't already
                # satisfy — unconditional re-application cost ~150ms per op
                # (200+ spawns, ~30s frozen event loop on node-dense labs).
                if not batch_host:
                    exists, master, admin_up = host_net.link_state(tap)
                    if not exists:
                        host_net.tap_add(tap)
                        master, admin_up = None, False
                    if master != bridge:
                        host_net.link_master_any(tap, bridge, driver=want.get("driver"))
                    if not admin_up:
                        host_net.link_up(tap)
                # #438: converge the link's saved shaping onto the TAP. One
                # that was just attached again may carry the shaping of a
                # link deleted while the node kept running.
                lab_link_runtime.shape_tap(
                    self, runtime, lab_id, node_id, idx, want.get("control"),
                    force=not batch_host and exists and master != bridge,
                )
                if socket_path:
                    try:
                        self._qmp_command(
                            socket_path, "set_link", {"name": f"net{idx}", "up": want["up"]}
                        )
                    except Exception:  # noqa: BLE001 — best-effort
                        _logger.debug(
                            "reconciler: set_link(net%d, up=%s) failed for node=%s (best-effort)",
                            idx, want["up"], node_id,
                        )
                        warnings.append({
                            "interface_index": idx,
                            "reason": f"set_link up={want['up']} failed (best-effort)",
                        })
            except host_net.HostNetError as exc:
                warnings.append({"interface_index": idx, "reason": str(exc)})
                continue

            # Add or refresh the runtime attachment record.
            new_record = {
                "interface_index": idx,
                "network_id": int(want["network_id"]),
                "bridge_name": bridge,
                "tap_name": tap,
                "slot": None,
                "boot_nic": True,
                "nic_model": self._resolve_qemu_nic_model(lab_id, node_id, runtime),
                "attach_generation": int(want["attach_generation"]),
                "planned_mac": self._resolve_qemu_planned_mac(
                    lab_id, node_id, runtime, idx
                ),
            }
            with self._lock:
                attachments_now = list(runtime.get("interface_attachments") or [])
                replaced = False
                for i, entry in enumerate(attachments_now):
                    if int(entry.get("interface_index", -1)) == idx:
                        attachments_now[i] = new_record
                        replaced = True
                        break
                if not replaced:
                    attachments_now.append(new_record)
                runtime["interface_attachments"] = attachments_now
                # Issue #175 (M1): force-sync runtime's current_attach_generation to
                # the link's attach_generation from lab.json. NOT a bump — bumping
                # in Phase 1 can produce runtime_gen > lab.json_gen, causing the
                # next user-driven delete_link to silently no-op via the stale-gen
                # guard (link's expected_generation < runtime's current). Force-sync
                # means: after reconcile, runtime gen == lab.json gen, so a future
                # delete_link's expected check matches exactly.
                iface_runtime = runtime.setdefault("interface_runtime", {})
                key = str(int(idx))
                record = iface_runtime.setdefault(key, {})
                record["current_attach_generation"] = int(want["attach_generation"])
                tap_names = list(runtime.get("tap_names") or [])
                if tap not in tap_names:
                    tap_names.append(tap)
                    runtime["tap_names"] = tap_names
            applied.append({"interface_index": idx, "bridge": bridge, "tap": tap})

        # ---- Phase 2: pin unattached + unconnected boot NICs down -----
        # Issue #226: a boot NIC can exist in QEMU without any matching
        # interface_attachments record when it was never linked in lab.json.
        # If the post-spawn set_link races QMP startup, that NIC sits outside
        # the old Phase 1/2 coverage forever. Walk all boot NIC indices and
        # explicitly drive the unlinked, unrecorded ones carrier-down.
        with self._lock:
            recorded_boot_indices: set[int] = set()
            for entry in runtime.get("interface_attachments") or []:
                try:
                    idx = int(entry.get("interface_index", -1))
                except (TypeError, ValueError):
                    continue
                if bool(entry.get("boot_nic", False)) and idx < boot_ethernet:
                    recorded_boot_indices.add(idx)

        for idx in range(boot_ethernet):
            if idx in expected or idx in recorded_boot_indices or idx in host_failures:
                continue
            if mgmt_nic_index is not None and idx == mgmt_nic_index:
                continue
            tap = host_net.tap_name(lab_id, node_id, idx)
            if socket_path:
                try:
                    self._qmp_command(
                        socket_path, "set_link", {"name": f"net{idx}", "up": False}
                    )
                except Exception:  # noqa: BLE001
                    warnings.append({
                        "interface_index": idx,
                        "reason": "set_link up=False failed (best-effort)",
                    })
            try:
                # #277: nomaster only when a master is actually set — a
                # never-created or already-detached TAP needs no
                # privileged spawn.
                if not batch_host:
                    exists, master, _up = host_net.link_state(tap)
                    if exists and master is not None:
                        host_net.link_set_nomaster(tap)
            except host_net.HostNetError as exc:
                warnings.append({"interface_index": idx, "reason": f"nomaster: {exc}"})

            pinned_down.append({"interface_index": idx, "tap": tap})

        # ---- Phase 3: tear down attachments not in lab.json ------------
        # Issue #175 (M1): this phase does NOT bump generation for removed
        # entries. The next user-driven create_link will bump both lab.json
        # and runtime sides naturally when the link is re-established.
        for entry in attachments:
            try:
                idx = int(entry.get("interface_index", -1))
            except (TypeError, ValueError):
                continue
            if idx in expected or idx in host_failures:
                continue
            if mgmt_nic_index is not None and idx == mgmt_nic_index:
                continue
            if not bool(entry.get("boot_nic", False)) or idx >= boot_ethernet:
                # Hot-add ifaces have their own US-304 path. We don't drive
                # device_del from here. Just observe drift. (We already
                # `continue`d above when idx is in expected, so this entry
                # is by definition not in expected.)
                skipped_hotplug.append({"interface_index": idx})
                continue

            tap = entry.get("tap_name") or host_net.tap_name(lab_id, node_id, idx)
            if socket_path:
                try:
                    self._qmp_command(
                        socket_path, "set_link", {"name": f"net{idx}", "up": False}
                    )
                except Exception:  # noqa: BLE001
                    pass
            try:
                # #277: same state guard as Phase 2 — skip the privileged
                # spawn when the TAP is absent or already detached.
                if not batch_host:
                    exists, master, _up = host_net.link_state(tap)
                    if exists and master is not None:
                        host_net.link_set_nomaster(tap)
            except host_net.HostNetError as exc:
                warnings.append({"interface_index": idx, "reason": f"nomaster: {exc}"})

            with self._lock:
                attachments_now = [
                    a for a in (runtime.get("interface_attachments") or [])
                    if int(a.get("interface_index", -1)) != idx
                ]
                runtime["interface_attachments"] = attachments_now
            removed.append({"interface_index": idx, "tap": tap})

        if applied or removed:
            self._persist_runtime(runtime)

        return {
            "node_id": node_id,
            "applied": applied,
            "pinned_down": pinned_down,
            "removed": removed,
            "warnings": warnings,
            "skipped_hotplug": skipped_hotplug,
            "host_failures": host_failures,
        }

    def _find_free_pcie_slot(
        self,
        socket_path: str,
        max_nics: int,
        *,
        reserved_slots: list[int] | None = None,
    ) -> int | None:
        """Scan ``query-pci`` for the highest free pcie-root-port (US-301
        policy: hot-add scans descending so additions never collide with
        the boot-time positional layout ``rp0..rp{N-1}``).

        Returns the slot index (0-based, matching ``rp{i}`` ids) or
        ``None`` if every pre-allocated slot is occupied.

        ``reserved_slots`` (US-303 codex iter1 HIGH-2) lists slots
        already reserved in-runtime by an earlier (still-pending) hot-add
        on this same VM. We treat them as occupied even if ``query-pci``
        has not yet observed the device — covers the window between
        slot-pick and ``device_add`` where two concurrent attaches on
        the same VM (different ifaces) would otherwise pick the same
        slot.

        QMP ``query-pci`` returns a list of bus dicts; each bus has
        ``devices`` with the actual NIC devices, plus ``pci_bridge`` for
        root ports. We walk the tree looking for ``rp{i}`` ids whose
        ``pci_bridge.devices`` is empty.
        """
        response = self._qmp_client(socket_path, "query-pci")
        if not isinstance(response, dict):
            raise NodeRuntimeError("QMP query-pci returned non-dict response")
        if "error" in response:
            raise NodeRuntimeError(
                f"QMP query-pci returned error: {response['error']}"
            )
        buses = response.get("return")
        if not isinstance(buses, list):
            raise NodeRuntimeError(
                "QMP query-pci returned no bus data (return field missing)"
            )

        occupied: set[int] = set()
        for bus in buses:
            if not isinstance(bus, dict):
                continue
            for device in bus.get("devices") or []:
                if not isinstance(device, dict):
                    continue
                qdev_id = device.get("qdev_id")
                if isinstance(qdev_id, str) and qdev_id.startswith("rp"):
                    bridge = device.get("pci_bridge")
                    if isinstance(bridge, dict):
                        children = bridge.get("devices") or []
                        if children:
                            try:
                                occupied.add(int(qdev_id[2:]))
                            except ValueError:
                                continue

        # Treat in-runtime reservations as occupied so a concurrent
        # attach that has already picked a slot but not yet flushed
        # device_add to QEMU does not collide.
        for reserved in reserved_slots or []:
            try:
                occupied.add(int(reserved))
            except (TypeError, ValueError):
                continue

        # Descending scan: pick the highest free slot.
        for slot_index in range(int(max_nics) - 1, -1, -1):
            if slot_index not in occupied:
                return slot_index
        return None

    def _resolve_runtime_driver(self, lab_id: str, network_id: int) -> str | None:
        """Resolve the per-network ``runtime.driver`` for the dispatcher.

        Returns the trusted driver discriminator (``"bridge_cloud"``,
        ``"nat_cloud"``, ``"linux_bridge"``, ...) recorded at
        ``create_network`` time.  This value — NOT the bridge-name shape —
        is the input :func:`host_net.link_master_any` uses to route
        ``br-eth*`` to the host helper.

        Walks ``LABS_DIR`` looking for the lab.json whose ``id`` matches
        ``lab_id``.  Returns ``None`` if the lookup fails — callers in the
        attach path treat that as "non-bridge_cloud" and let the
        dispatcher refuse any ``br-eth*`` attempt at the lowest layer.
        """
        try:
            from app.services.lab_service import LabService  # noqa: WPS433
        except ImportError:
            return None
        try:
            settings = get_settings()
        except Exception:  # noqa: BLE001
            return None
        labs_dir = Path(settings.LABS_DIR)
        if not labs_dir.exists():
            return None
        # ``rglob`` (not ``glob``) so nested lab folders are discoverable —
        # consistent with the discovery scan at
        # :meth:`NodeRuntimeService.reconcile_qemu_node_links`.
        for path in iter_lab_json_files(labs_dir):
            try:
                rel = path.relative_to(labs_dir).as_posix()
                data = LabService.read_lab_json_static(rel)
            except Exception:  # noqa: BLE001
                continue
            if str(data.get("id") or "") != lab_id:
                continue
            networks = data.get("networks") or {}
            record = networks.get(str(int(network_id)))
            if not isinstance(record, dict):
                return None
            runtime_record = record.get("runtime") or {}
            driver = runtime_record.get("driver")
            return str(driver) if isinstance(driver, str) and driver else None
        return None

    def _resolve_qemu_nic_model(
        self, lab_id: str, node_id: int, runtime: dict[str, Any]
    ) -> str:
        """Resolve the QEMU NIC model from the lab.json node extras.

        Mirrors the boot-path resolution at ``_start_qemu_node`` line ~954:
        ``_extra_str(extras, "qemu_nic") or "e1000"``. Boot and hot-add
        MUST use the same model — Codex critic finding #4 (mixing types
        confuses guest interface ordering).

        Reads lab.json on demand via :class:`LabService` to avoid stamping
        the model into the runtime record at start-time (which would
        require a migration for already-running VMs).
        """
        try:
            from app.services.lab_service import LabService  # noqa: WPS433
        except ImportError:
            return "e1000"

        # Locate the lab.json by lab_id. Walk LABS_DIR for a matching id.
        try:
            settings = get_settings()
        except Exception:  # noqa: BLE001
            return "e1000"

        labs_dir = Path(settings.LABS_DIR)
        if not labs_dir.exists():
            return "e1000"

        for path in labs_dir.glob("*.json"):
            try:
                data = LabService.read_lab_json_static(path.name)
            except Exception:  # noqa: BLE001
                continue
            if str(data.get("id") or "") != lab_id:
                continue
            node = data.get("nodes", {}).get(str(node_id))
            if not isinstance(node, dict):
                return "e1000"
            extras = _node_extras(node)
            return _extra_str(extras, "qemu_nic") or "e1000"
        return "e1000"

    def _resolve_qemu_planned_mac(
        self,
        lab_id: str,
        node_id: int,
        runtime: dict[str, Any],
        interface_index: int,
    ) -> str:
        """Resolve the planned MAC for a QEMU interface.

        Resolution chain (mirrors the boot path):
          1. ``node.interfaces[i].planned_mac`` if explicitly set.
          2. ``_mac_for_index(node.firstmac, interface_index)``.
        Returns "" if neither source is available — caller may pass an
        empty string to QMP, in which case QEMU assigns a random MAC
        (acceptable for tests; real callers should always have firstmac).
        """
        try:
            from app.services.lab_service import LabService  # noqa: WPS433
        except ImportError:
            return ""

        try:
            settings = get_settings()
        except Exception:  # noqa: BLE001
            return ""

        labs_dir = Path(settings.LABS_DIR)
        if not labs_dir.exists():
            return ""

        for path in labs_dir.glob("*.json"):
            try:
                data = LabService.read_lab_json_static(path.name)
            except Exception:  # noqa: BLE001
                continue
            if str(data.get("id") or "") != lab_id:
                continue
            node = data.get("nodes", {}).get(str(node_id))
            if not isinstance(node, dict):
                return ""
            iface = self._lookup_interface(node, interface_index)
            if iface and iface.get("planned_mac"):
                return str(iface["planned_mac"])
            extras = _node_extras(node)
            first_mac = node.get("firstmac") or extras.get("firstmac")
            return self._mac_for_index(first_mac, interface_index)
        return ""

    def _persist_planned_mac_to_lab_json(
        self,
        lab_id: str,
        node_id: int,
        interface_index: int,
        planned_mac: str,
    ) -> None:
        """US-303 codex iter1: persist the computed ``planned_mac`` onto
        ``node.interfaces[i].planned_mac`` in lab.json so live-MAC
        mismatch detection (``_read_qemu_live_mac``) can compare against
        the value we actually passed to ``device_add``.

        Without this, the ``firstmac`` default case leaves
        ``interface.planned_mac = None`` and the mismatch detector
        returns ``state="confirmed"`` against an empty string regardless
        of what the guest reports.

        Idempotent: a non-empty existing value is left untouched (the
        operator may have set an explicit MAC; we never overwrite it).
        """
        from app.services.lab_service import LabService, _lab_file_path, locked_lab

        try:
            settings = get_settings()
        except Exception:  # noqa: BLE001
            return
        labs_dir = Path(settings.LABS_DIR).resolve()
        if not labs_dir.exists():
            return

        for path in iter_lab_json_files(labs_dir):
            relative = path.relative_to(labs_dir).as_posix()
            try:
                if _lab_file_path(relative) != path:
                    continue
                data = LabService.read_lab_json_static(relative)
            except Exception:  # noqa: BLE001
                continue
            if str(data.get("id") or "") != lab_id:
                continue

            try:
                with locked_lab(relative) as lab:
                    if _lab_file_path(relative) != path or str(lab.data.get("id") or "") != lab_id:
                        continue
                    node = lab.data.get("nodes", {}).get(str(int(node_id)))
                    if not isinstance(node, dict):
                        return
                    iface = self._lookup_interface(node, int(interface_index))
                    if not isinstance(iface, dict) or iface.get("planned_mac"):
                        return
                    iface["planned_mac"] = str(planned_mac)
                    lab.data.pop("topology", None)
                    # #248: save runtime bookkeeping without an editor revision.
                    lab.save(bump_revision=False)
                    return
            except FileNotFoundError:
                continue

    def _create_docker_volumes(
        self, docker_binary: str, lab_id: str, node_id: int, paths: list[str],
    ) -> None:
        """Create the node's volumes with the labels that removal looks for."""
        for path in paths:
            try:
                result = subprocess.run(
                    [
                        docker_binary, "--host", self.settings.DOCKER_HOST, "volume", "create",
                        "--label", f"{_DOCKER_VOLUME_LAB_LABEL}={lab_id}",
                        "--label", f"{_DOCKER_VOLUME_NODE_LABEL}={node_id}",
                        "--label", f"{_DOCKER_VOLUME_PATH_LABEL}={path}",
                        _docker_volume_name(lab_id, node_id, path),
                    ],
                    capture_output=True, text=True, timeout=30,
                )
            except (OSError, subprocess.TimeoutExpired) as exc:
                raise NodeRuntimeError(f"Could not create the Docker volume for {path}.") from exc
            if result.returncode != 0:
                detail = (result.stderr or result.stdout or "").strip()
                raise NodeRuntimeError(f"Could not create the Docker volume for {path}: {detail}")

    def remove_docker_volumes(
        self, lab_id: str, node_id: int | None = None, *, required: bool,
    ) -> None:
        """Remove the volumes of one node, or of the whole lab (#551).

        Volumes are found by label, so paths that were later taken out of
        ``persist_paths`` go too. With ``required`` a failed listing is an
        error; without it the caller does not know that a docker node ever
        ran here, and a failed listing is ignored. A host without the docker
        CLI has no volumes.
        """
        if host_net.sandbox_mode():
            return
        docker_binary = self._resolve_binary("docker")
        if not docker_binary:
            return
        docker = [docker_binary, "--host", self.settings.DOCKER_HOST, "volume"]
        filters = ["--filter", f"label={_DOCKER_VOLUME_LAB_LABEL}={lab_id}"]
        if node_id is not None:
            filters += ["--filter", f"label={_DOCKER_VOLUME_NODE_LABEL}={node_id}"]
        try:
            listed = subprocess.run(
                [*docker, "ls", "-q", *filters], capture_output=True, text=True, timeout=15,
            )
            names = listed.stdout.split() if listed.returncode == 0 else None
        except (OSError, subprocess.TimeoutExpired):
            names = None
        if names is None:
            if required:
                raise NodeRuntimeError("Could not list the Docker volumes to remove.")
            return
        if not names:
            return
        try:
            removed = subprocess.run(
                [*docker, "rm", *names], capture_output=True, text=True, timeout=60,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise NodeRuntimeError("Could not remove the node's Docker volumes.") from exc
        if removed.returncode != 0:
            detail = (removed.stderr or removed.stdout or "").strip()
            raise NodeRuntimeError(f"Could not remove the node's Docker volumes: {detail}")

    def _docker_force_remove(self, docker_binary: str, container_name: str) -> None:
        """Force-remove a container, swallowing any error (best-effort cleanup)."""
        subprocess.run(
            [
                docker_binary,
                "--host",
                self.settings.DOCKER_HOST,
                "rm",
                "-f",
                container_name,
            ],
            capture_output=True,
            text=True,
        )

    def _reconcile_docker_node_runtime(
        self,
        lab_data: dict[str, Any],
        node: dict[str, Any],
    ) -> dict[str, Any] | None:
        """Reconcile Docker host state for a deterministic nova-ve container.

        The app registry can be missing after a backend restart/deploy while
        Docker still has the container. Running containers are adopted back
        into nova-ve runtime state; stopped containers are stale and removed so
        a subsequent start can reuse the deterministic name.
        """
        with self._reserve_console_ports():
            return self._reconcile_docker_node_runtime_reserved(lab_data, node)

    def _reconcile_docker_node_runtime_reserved(
        self,
        lab_data: dict[str, Any],
        node: dict[str, Any],
    ) -> dict[str, Any] | None:
        docker_binary = self._resolve_binary("docker")
        if not docker_binary:
            return None

        lab_id = self._lab_id(lab_data)
        node_id = int(node["id"])
        container_name = self._container_name(lab_id, node_id)
        running = self._docker_container_running_by_name(docker_binary, container_name)
        if running is None:
            return None
        if not running:
            self._remove_stale_docker_container_before_start(docker_binary, container_name)
            host_net.sweep_node_host_ifaces(lab_id, node_id)
            return None

        state = self.docker_network_state(lab_id, node_id)
        if state is None:
            raise NodeRuntimeError("Could not verify Docker networking; retry before starting this node.")
        if state["network_mode"] != "none":
            raise NodeRuntimeError(self.legacy_docker_message(node, state))

        console_mode = node.get("console", "rdp")
        second_console_mode = node.get("second_console") or None
        extras = _node_extras(node)
        effective_rules = self._resolve_effective_port_forwards(node)
        planned_forwards = self._plan_docker_port_forwards(node, effective_rules)
        forward_by_role = {
            str(item["console_role"]): item
            for item in planned_forwards
            if item.get("console_role")
        }
        console_port = (
            int(forward_by_role["primary"]["host_port"])
            if "primary" in forward_by_role
            else self._allocate_console_port(console_mode)
        )
        second_console_port = (
            int(forward_by_role["second"]["host_port"])
            if second_console_mode and "second" in forward_by_role
            else (self._allocate_console_port(second_console_mode) if second_console_mode else None)
        )

        pid = state["pid"]

        try:
            runtime_pids.register(pid, "docker", lab_id, node_id)
        except Exception as exc:
            raise NodeRuntimeError(
                f"Failed to register reconciled container PID in runtime registry: {exc}"
            ) from exc

        pid_create_time: float | None = None
        try:
            pid_create_time = psutil.Process(pid).create_time()
        except psutil.Error:
            pid_create_time = None

        console_proxy_pid: int | None = None
        second_console_proxy_pid: int | None = None
        forward_proxy_pids: list[int] = []
        for idx, entry in enumerate(planned_forwards):
            try:
                fp_pid = host_net.console_proxy_start(
                    node_pid=pid,
                    listen_port=int(entry["host_port"]),
                    target_port=int(entry["target_port"]),
                    log_id=host_net.console_proxy_log_id(
                        lab_id, node_id, f"pf-{entry.get('id') or idx}"
                    ),
                    protocol=str(entry["protocol"]),
                    target_ip=str(entry["target_ip"]),
                )
                entry["proxy_pid"] = fp_pid
                if fp_pid:
                    forward_proxy_pids.append(int(fp_pid))
            except Exception as exc:
                _logger.warning(
                    "port forward proxy failed to start while reconciling lab=%s node=%s: %s",
                    lab_id,
                    node_id,
                    exc,
                )

        if "primary" in forward_by_role:
            console_proxy_pid = forward_by_role["primary"].get("proxy_pid")
        else:
            try:
                console_proxy_pid = host_net.console_proxy_start(
                    node_pid=pid,
                    listen_port=int(console_port),
                    target_port=self._docker_container_console_port(console_mode, extras),
                    log_id=host_net.console_proxy_log_id(lab_id, node_id),
                )
            except Exception as exc:
                _logger.warning(
                    "console proxy failed to start while reconciling lab=%s node=%s: %s",
                    lab_id,
                    node_id,
                    exc,
                )

        if second_console_port is not None:
            if "second" in forward_by_role:
                second_console_proxy_pid = forward_by_role["second"].get("proxy_pid")
            else:
                try:
                    second_console_proxy_pid = host_net.console_proxy_start(
                        node_pid=pid,
                        listen_port=int(second_console_port),
                        target_port=int(
                            self._docker_container_console_port(second_console_mode, extras)
                        ),
                        log_id=host_net.console_proxy_log_id(lab_id, node_id, "second"),
                    )
                except Exception as exc:
                    _logger.warning(
                        "secondary console proxy failed to start while reconciling "
                        "lab=%s node=%s: %s",
                        lab_id,
                        node_id,
                        exc,
                    )

        try:
            attachments = self._docker_attachments(lab_data, node)
            network_specs = self._docker_network_specs(lab_data, node)
            work_dir = self._work_dir(lab_id, node_id)
            work_dir.mkdir(parents=True, exist_ok=True)
            quota_cpu, quota_ram = self._docker_state_quota_resources(state, node)
            mgmt_enabled, _mgmt_pos, mgmt_idx = self._resolve_mgmt_nic_config(node)
            veth_host_ends = [
                host_net.veth_host_name(lab_id, node_id, a["interface_index"])
                for a in attachments
            ]
            mgmt_block = None
            if mgmt_enabled and mgmt_idx is not None:
                mgmt_host_end = host_net.mgmt_veth_host_name(lab_id, node_id)
                if mgmt_host_end not in veth_host_ends:
                    veth_host_ends.append(mgmt_host_end)
                ethernet_count = int(node.get("ethernet", 0) or 0)
                mgmt_iface_name = "mgmt0" if mgmt_idx >= ethernet_count else f"eth{mgmt_idx}"
                mgmt_bridge = host_net.mgmt_bridge_name(lab_id)
                gateway_cidr = ""
                container_ip = ""
                try:
                    for iface, cidr in host_net.list_ipv4_addrs():
                        if iface == mgmt_bridge:
                            gateway_cidr = cidr
                            break
                except host_net.HostNetError:
                    gateway_cidr = ""
                if gateway_cidr:
                    try:
                        subnet = ipaddress.ip_network(gateway_cidr, strict=False)
                        container_ip = f"{subnet.network_address + _mgmt_host_octet(node_id)}/24"
                    except ValueError:
                        container_ip = ""
                mgmt_block = {
                    "iface": mgmt_iface_name,
                    "bridge_name": mgmt_bridge,
                    "gateway_cidr": gateway_cidr,
                    "container_ip": container_ip,
                    "host_end": mgmt_host_end,
                }
            container_id = self._docker_container_id(docker_binary, container_name) or container_name
        except Exception:
            self._stop_runtime_proxies(
                {
                    "console_proxy_pid": console_proxy_pid,
                    "second_console_proxy_pid": second_console_proxy_pid,
                    "forward_proxy_pids": forward_proxy_pids,
                }
            )
            raise
        runtime = {
            "lab_id": lab_id,
            "node_id": node_id,
            "kind": "docker",
            "name": node.get("name"),
            "quota_cpu": quota_cpu,
            "quota_ram": quota_ram,
            "console": console_mode,
            "console_port": console_port,
            "second_console": second_console_mode,
            "second_console_port": second_console_port,
            "second_console_proxy_pid": second_console_proxy_pid,
            "port_forwards": planned_forwards,
            "forward_proxy_pids": forward_proxy_pids,
            "container_name": container_name,
            "container_id": container_id,
            "pid": pid,
            "pid_create_time": pid_create_time,
            "console_proxy_pid": console_proxy_pid,
            "work_dir": str(work_dir),
            "stdout_log": str(work_dir / "stdout.log"),
            "stderr_log": str(work_dir / "stderr.log"),
            "command": [],
            "network_names": [spec["name"] for spec in network_specs],
            "veth_host_ends": veth_host_ends,
            "interface_attachments": [
                {
                    "interface_index": a["interface_index"],
                    "network_id": a["network_id"],
                    "bridge_name": a["bridge_name"],
                    "host_end": host_net.veth_host_name(
                        lab_id, node_id, a["interface_index"]
                    ),
                }
                for a in attachments
            ],
            "mgmt_nic_index": mgmt_idx if mgmt_enabled else None,
            "mgmt": mgmt_block,
            "reconciled_from_host": True,
            "started_at": time.time(),
        }
        with self._lock:
            key = self._key(lab_id, node_id)
            self._registry[key] = runtime
            self._observed_inactive.discard(key)
        self._persist_runtime(runtime)
        return runtime

    def _remove_stale_docker_container_before_start(
        self,
        docker_binary: str,
        container_name: str,
    ) -> None:
        """Remove an exited same-name container before a fresh docker start.

        nova-ve container names are deterministic by lab/node. If the backend
        runtime registry is lost during deploy/restart but Docker still has an
        exited container with that name, a fresh ``docker run --name`` fails
        with a duplicate-name conflict. Removing only non-running containers
        restores the invariant without deleting active work.
        """
        running = self._docker_container_running_by_name(docker_binary, container_name)
        if running is None:
            return

        if running:
            raise NodeRuntimeError(
                f"Docker container {container_name} already exists and is running, "
                "but nova-ve has no runtime record for this node. Stop or remove "
                "that container before starting the node."
            )

        remove = subprocess.run(
            [
                docker_binary,
                "--host",
                self.settings.DOCKER_HOST,
                "rm",
                "-f",
                container_name,
            ],
            capture_output=True,
            text=True,
        )
        if remove.returncode != 0:
            raise NodeRuntimeError(
                remove.stderr.strip()
                or remove.stdout.strip()
                or f"Failed to remove stale Docker container {container_name}"
            )

    def docker_network_state(
        self, lab_id: str, node_id: int, container_name: str | None = None,
    ) -> dict[str, Any] | None:
        """Inspect a running same-name candidate without adopting or changing it.

        The historical naming scheme truncates lab IDs and carries no ownership
        label, so a name match alone does not establish ownership.
        """
        name = container_name or self._container_name(lab_id, node_id)
        docker = self._resolve_binary("docker")
        if not docker:
            raise NodeRuntimeError("Could not inspect Docker networking; Docker is unavailable.")
        try:
            result = subprocess.run(
                [docker, "--host", self.settings.DOCKER_HOST, "inspect", "-f", "{{json .}}", name],
                capture_output=True, text=True, timeout=5,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise NodeRuntimeError("Could not inspect Docker networking; retry before linking.") from exc
        if result.returncode != 0:
            if "no such object" in result.stderr.lower() or "no such container" in result.stderr.lower():
                return None
            raise NodeRuntimeError("Could not inspect Docker networking; retry before linking.")
        try:
            info = json.loads(result.stdout)
            if not info["State"]["Running"]:
                return None
            mode = info["HostConfig"]["NetworkMode"]
            pid = info["State"]["Pid"]
            if not isinstance(mode, str) or not mode or not isinstance(pid, int) or pid <= 0:
                raise ValueError("missing network mode or container PID")
            host_config = info["HostConfig"]
            return {
                "container_name": name,
                "network_mode": mode,
                "pid": pid,
                "memory_bytes": host_config.get("Memory"),
                "nano_cpus": host_config.get("NanoCpus"),
            }
        except (KeyError, TypeError, ValueError) as exc:
            raise NodeRuntimeError("Could not inspect Docker networking; retry before linking.") from exc

    @staticmethod
    def legacy_docker_message(node: dict[str, Any], state: dict[str, str]) -> str:
        return (
            f"A running Docker container named {state['container_name']} matches node "
            f"{node.get('name') or node.get('id')} and uses legacy networking. "
            "Verify its ownership, stop and remove it in Docker, then start the node again."
        )

    def legacy_docker_nodes(self, lab_data: dict[str, Any]) -> dict[str, list[dict[str, Any]]]:
        """Report same-name legacy candidates, including inspection failures."""
        lab_id = self._lab_id(lab_data)
        found: list[dict[str, Any]] = []
        unavailable: list[dict[str, Any]] = []
        for key, node in (lab_data.get("nodes") or {}).items():
            if not isinstance(node, dict) or node.get("type") != "docker":
                continue
            try:
                node_id = int(key)
            except (TypeError, ValueError):
                continue
            item = {"node_id": node_id, "name": str(node.get("name") or node_id)}
            try:
                state = self.docker_network_state(lab_id, node_id)
            except NodeRuntimeError:
                unavailable.append(item)
                continue
            if state and state["network_mode"] != "none":
                found.append({**item, "container_name": state["container_name"], "network_mode": state["network_mode"], "ownership": "unverified"})
        return {"legacy_nodes": found, "legacy_inspection_unavailable": unavailable}

    def _docker_container_running_by_name(
        self,
        docker_binary: str,
        container_name: str,
    ) -> bool | None:
        result = subprocess.run(
            [
                docker_binary,
                "--host",
                self.settings.DOCKER_HOST,
                "inspect",
                "-f",
                "{{.State.Running}}",
                container_name,
            ],
            capture_output=True,
            text=True,
        )
        if result.returncode != 0:
            return None
        return result.stdout.strip() == "true"

    def _docker_attachments(
        self, lab_data: dict[str, Any], node: dict[str, Any]
    ) -> list[dict[str, Any]]:
        """Resolve per-interface attachment records for a docker node.

        Each record is ``{interface_index, network_id, bridge_name}`` and
        the list is ordered by ``interface_index`` ascending — the same
        order used to drive the manual veth setup so ``eth0`` is always
        the first interface declared on the node.

        Skips interfaces with no resolvable network (no link, ``pnet``
        external network, or missing network record) — the container will
        simply have fewer interfaces than declared.
        """
        lab_id = self._lab_id(lab_data)
        networks = lab_data.get("networks", {}) or {}

        node_id = int(node.get("id", 0))
        link_map: dict[int, int] = {}
        for link in lab_data.get("links", []) or []:
            endpoints = (link.get("from") or {}, link.get("to") or {})
            node_endpoint = next(
                (
                    endpoint for endpoint in endpoints
                    if isinstance(endpoint, dict)
                    and "node_id" in endpoint
                    and int(endpoint.get("node_id", -1)) == node_id
                ),
                None,
            )
            network_endpoint = next(
                (
                    endpoint for endpoint in endpoints
                    if isinstance(endpoint, dict) and "network_id" in endpoint
                ),
                None,
            )
            if node_endpoint and network_endpoint:
                interface_index = int(node_endpoint.get("interface_index", 0))
                network_id = int(network_endpoint.get("network_id", 0))
                if network_id:
                    link_map[interface_index] = network_id

        mgmt_enabled, _mgmt_pos, mgmt_idx = self._resolve_mgmt_nic_config(node)
        attachments: list[dict[str, Any]] = []
        seen_indices: set[int] = set()
        for index, interface in enumerate(node.get("interfaces", []) or []):
            if not isinstance(interface, dict):
                continue
            interface_index = int(interface.get("index", index))
            if mgmt_enabled and mgmt_idx is not None and interface_index == mgmt_idx:
                continue
            if interface_index in seen_indices:
                continue
            network_id = int(interface.get("network_id") or 0)
            if not network_id:
                network_id = link_map.get(interface_index, 0)
            if not network_id:
                continue
            network = networks.get(str(network_id))
            if not isinstance(network, dict):
                continue
            network_type = str(network.get("type", "linux_bridge"))
            if network_type.startswith("pnet"):
                continue
            runtime_record = network.get("runtime") or {}
            bridge = runtime_record.get("bridge_name")
            if not bridge:
                # Pre-Wave-6 lab.json — derive the canonical name on the fly.
                bridge = host_net.bridge_name(*bridge_identity(lab_id, network_id, network))
            seen_indices.add(interface_index)
            attachments.append(
                {
                    "interface_index": interface_index,
                    "network_id": network_id,
                    "bridge_name": bridge,
                    "driver": runtime_record.get("driver"),
                    "mac": self.docker_interface_mac(
                        lab_id, node_id, interface_index, interface.get("planned_mac")
                    ),
                }
            )
        attachments.sort(key=lambda item: item["interface_index"])
        return attachments

    @staticmethod
    def _cleanup_process(pid: int, expected_create_time: float | None = None) -> psutil.Process | None:
        if type(pid) is not int or pid <= 0:
            raise NodeRuntimeError("Invalid node process identity during cleanup.")
        if expected_create_time is not None and (
            type(expected_create_time) not in (int, float) or not 0 < expected_create_time <= sys.float_info.max
        ):
            raise NodeRuntimeError("Invalid node process start time during cleanup.")
        try:
            process = psutil.Process(pid)
            if expected_create_time is not None and process.create_time() != expected_create_time:
                return None
            if process.status() == psutil.STATUS_ZOMBIE:
                return None
            return process
        except psutil.NoSuchProcess:
            return None
        except psutil.Error as exc:
            raise NodeRuntimeError("Could not verify the node process during cleanup.") from exc

    def _confirm_process_exit(self, pid: int, expected_create_time: float | None = None) -> None:
        process = self._cleanup_process(pid, expected_create_time)
        if process is None:
            return
        try:
            process.wait(timeout=5)
        except psutil.NoSuchProcess:
            return
        except psutil.Error as exc:
            raise NodeRuntimeError("Could not confirm that the node process stopped.") from exc

    def _stop_qemu_runtime(self, runtime: dict[str, Any], *, confirm_stopped: bool = False) -> None:
        self._stop_runtime_proxies(runtime)
        pid = runtime.get("pid")
        if not pid:
            if confirm_stopped:
                raise NodeRuntimeError("QEMU runtime has no process identity to verify.")
            self._cleanup_oob_netns_runtime(runtime)
            self._sweep_qemu_taps(runtime)
            return
        if confirm_stopped:
            expected = runtime.get("pid_create_time")
            if self._cleanup_process(pid, expected) is None:
                self._cleanup_oob_netns_runtime(runtime)
                self._sweep_qemu_taps(runtime)
                return
            if expected is None:
                raise NodeRuntimeError("QEMU runtime has no recorded process start time.")
        try:
            os.killpg(pid, signal.SIGTERM)
        except ProcessLookupError:
            if confirm_stopped:
                self._confirm_process_exit(pid, expected)
            self._cleanup_oob_netns_runtime(runtime)
            self._sweep_qemu_taps(runtime)
            self._unregister_pid(pid)
            return
        except PermissionError:
            host_net.qemu_process_signal(pid, "term")

        try:
            psutil.Process(pid).wait(timeout=5)
        except psutil.NoSuchProcess:
            pass
        except (psutil.Error, psutil.TimeoutExpired):
            if not confirm_stopped or self._cleanup_process(pid, expected) is not None:
                try:
                    os.killpg(pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                except PermissionError:
                    host_net.qemu_process_signal(pid, "kill")

        if confirm_stopped:
            self._confirm_process_exit(int(pid), runtime.get("pid_create_time"))

        self._cleanup_oob_netns_runtime(runtime)
        self._sweep_qemu_taps(runtime)
        self._unregister_pid(pid)

        lab_id = runtime.get("lab_id", "")
        node_id = runtime.get("node_id")
        if lab_id and node_id is not None:
            host_net.sweep_node_host_ifaces(lab_id, int(node_id))
    @staticmethod
    def _sweep_qemu_taps(runtime: dict[str, Any]) -> None:
        for tap in runtime.get("tap_names", []) or []:
            host_net.try_link_del(tap)

    @staticmethod
    def _unregister_pid(pid: int | None) -> None:
        if not pid:
            return
        try:
            runtime_pids.unregister(int(pid))
        except Exception:  # noqa: BLE001 — best-effort cleanup
            pass

    def _docker_container_absent(self, docker: str, name: str) -> bool:
        try:
            result = subprocess.run(
                [docker, "--host", self.settings.DOCKER_HOST, "container", "inspect", "--", name],
                capture_output=True, text=True, timeout=5,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise NodeRuntimeError("Could not verify Docker container absence.") from exc
        if not result.returncode:
            return False
        reason = result.stderr.lower()
        if "no such container" in reason or "no such object" in reason:
            return True
        raise NodeRuntimeError("Could not verify Docker container absence.")

    @staticmethod
    def _saved_docker_id(runtime: dict[str, Any]) -> str | None:
        container_id = runtime.get("container_id")
        if isinstance(container_id, str) and re.fullmatch("[0-9a-f]{64}", container_id):
            return container_id
        return None

    def _stop_docker_runtime(self, runtime: dict[str, Any], *, confirm_stopped: bool = False) -> None:
        self._stop_runtime_proxies(runtime)
        docker_binary = self._resolve_binary("docker")
        if not docker_binary:
            if confirm_stopped:
                raise NodeRuntimeError("Docker is unavailable for lab cleanup.")
            return

        container_name = runtime.get("container_name")
        if not container_name:
            if confirm_stopped:
                raise NodeRuntimeError("Docker runtime has no container identity to verify.")
            return
        command_options = {"timeout": 15} if confirm_stopped else {}
        target = container_name
        if confirm_stopped:
            container_id = self._saved_docker_id(runtime)
            if container_id is None:
                if self._docker_container_absent(docker_binary, container_name):
                    return
                raise NodeRuntimeError("Docker runtime has no verified container ID for cleanup.")
            target = container_id

        try:
            subprocess.run(
                [docker_binary, "--host", self.settings.DOCKER_HOST, "stop", "-t", "5", target],
                capture_output=True,
                text=True,
                **command_options,
            )
            removed = subprocess.run(
                [docker_binary, "--host", self.settings.DOCKER_HOST, "rm", "-f", target],
                capture_output=True,
                text=True,
                **command_options,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            if not confirm_stopped:
                raise
            raise NodeRuntimeError("Could not remove the Docker container during lab cleanup.") from exc
        if confirm_stopped:
            reason = removed.stderr.lower()
            if removed.returncode and "no such container" not in reason and "no such object" not in reason:
                raise NodeRuntimeError("Could not remove the Docker container during lab cleanup.")

        # US-203: sweep veth host-ends owned by this container. The peer end
        # was renamed into the container netns and is destroyed when the
        # container exits, but the host end persists until we remove it.
        for host_end in runtime.get("veth_host_ends", []) or []:
            host_net.try_link_del(host_end)

        # US-201/US-203: unregister the PID from the runtime registry. Done
        # synchronously here (not deferred to the heartbeat) so a recycled
        # PID cannot reuse this entry's authorization.
        self._unregister_pid(runtime.get("pid"))

        # US-206: sweep any remaining veth host-ends for this node not already
        # caught by the explicit ``veth_host_ends`` loop above (e.g. interfaces
        # created by hot-attach after start-time).  Best-effort.
        lab_id = runtime.get("lab_id", "")
        node_id = runtime.get("node_id")
        if lab_id and node_id is not None:
            host_net.sweep_node_host_ifaces(lab_id, int(node_id))

        # US-203: no Docker network record exists for nova-ve labs any
        # more. ``network_names`` is retained on the runtime record only
        # for backwards-compatibility with live-MAC reads — we do NOT
        # prune any docker network here.

    # ------------------------------------------------------------------
    # IOL / IOU (process-runtime, uBridge-driven)
    # ------------------------------------------------------------------

    def _reconcile_iol_runtime_source(self, work_dir: Path, runtime: dict[str, Any]):
        from app.services.runtime.iol import IolError, IolLauncher

        try:
            source, _ = IolLauncher.publish_runtime_source(work_dir, runtime)
            return source
        except IolError as exc:
            raise NodeRuntimeError(str(exc)) from exc

    def _ensure_iol_durable_source_stopped(self, work_dir: Path) -> None:
        from app.services.runtime.iol import IolError, IolLauncher

        try:
            source = IolLauncher.read_source(work_dir)
            IolLauncher.source_directory(work_dir, source)
        except IolError as exc:
            raise NodeRuntimeError(str(exc)) from exc
        self._ensure_iol_capture_stopped(source.pid, source.pid_create_time)

    def _rollback_iol_start(self, record: Any) -> bool:
        runtime = record.as_runtime()
        try:
            self._stop_iol_runtime(
                runtime, confirm_stopped=True, persist_identity=False
            )
        except NodeRuntimeError:
            _logger.warning(
                "iol.start.rollback process still live lab=%s node=%s",
                runtime.get("lab_id"), runtime.get("node_id"),
            )
            return False
        return True

    def _track_failed_iol_start(self, runtime: dict[str, Any]) -> None:
        runtime["iol_start_incomplete"] = True
        try:
            self._persist_runtime(runtime)
        except OSError as exc:
            _logger.warning("could not persist failed IOL start identity: %s", exc)
        with self._lock:
            self._registry[self._key(runtime["lab_id"], runtime["node_id"])] = runtime

    def _restore_iol_runtime(
        self, lab_id: str, node_id: int, previous: dict[str, Any] | None, *, persisted: bool
    ) -> None:
        if persisted:
            if previous is None:
                self._state_path(lab_id, node_id).unlink(missing_ok=True)
            else:
                self._persist_runtime(previous)
        key = self._key(lab_id, node_id)
        with self._lock:
            if previous is None:
                self._registry.pop(key, None)
            else:
                self._registry[key] = previous

    def _cleanup_superseded_iol_work(
        self, work_dir: Path, previous: Any, record: Any
    ) -> None:
        from app.services.runtime.iol import IolError, IolLauncher

        if previous is None:
            return
        try:
            self._ensure_iol_capture_stopped(previous.pid, previous.pid_create_time)
            IolLauncher.source_directory(work_dir, previous)
        except (NodeRuntimeError, IolError) as exc:
            _logger.warning("retaining live or invalid prior IOL source: %s", exc)
            return
        IolLauncher.cleanup_superseded_work(work_dir, previous, record.work_dir)

    def _start_iol_node(
        self, lab_data: dict[str, Any], node: dict[str, Any]
    ) -> tuple[dict[str, Any], Any]:
        from app.services.runtime.iol import IolError, IolLauncher, IolStartError

        lab_id = self._lab_id(lab_data)
        node_id = int(node["id"])
        work_dir = self._work_dir(lab_id, node_id)
        attachments = self._qemu_attachments(lab_data, node)

        provisioned_taps: list[str] = []

        def _tap_factory(
            interface_index: int,
            bridge_name: str,
            driver: str | None = None,
        ) -> str:
            tap = host_net.tap_name(lab_id, node_id, interface_index)
            if not host_net.tap_exists(tap):
                host_net.tap_add(tap)
                provisioned_taps.append(tap)
            host_net.link_master_any(tap, bridge_name, driver=driver)
            host_net.link_up(tap)
            return tap

        console_port = self._allocate_console_port("telnet")
        active_ids = self._active_iol_application_ids()
        try:
            record = IolLauncher.start_node(
                lab_id=lab_id,
                node_id=node_id,
                node=node,
                images_root=self.settings.IMAGES_DIR / "iol",
                work_dir=work_dir,
                console_port=console_port,
                attachments=attachments,
                tap_factory=_tap_factory,
                active_application_ids=active_ids,
                prepare_attachments=lambda: self._ensure_attachment_bridges(lab_data, attachments),
            )
        except IolStartError as exc:
            for tap in provisioned_taps:
                host_net.try_link_del(tap)
            if self._rollback_iol_start(exc.record):
                IolLauncher.discard_owned_work(exc.record)
            else:
                self._track_failed_iol_start(exc.record.as_runtime())
            raise NodeRuntimeError(str(exc)) from exc
        except IolError as exc:
            for tap in provisioned_taps:
                host_net.try_link_del(tap)
            raise NodeRuntimeError(str(exc)) from exc
        except Exception:
            for tap in provisioned_taps:
                host_net.try_link_del(tap)
            raise

        runtime = record.as_runtime()
        try:
            runtime_pids.register(int(runtime["pid"]), "iol", lab_id, node_id)
        except Exception as exc:
            if not self._rollback_iol_start(record):
                self._track_failed_iol_start(runtime)
            else:
                IolLauncher.discard_owned_work(record)
            raise NodeRuntimeError(
                f"Failed to register IOL PID in runtime registry: {exc}"
            ) from exc
        return runtime, record

    def _active_iol_application_ids(self) -> set[int]:
        ids: set[int] = set()
        for runtime in list(self._registry.values()):
            if runtime.get("kind") != "iol":
                continue
            try:
                if self._is_runtime_alive(runtime):
                    ids.add(int(runtime.get("application_id", 0)))
            except Exception:
                continue
        return ids

    def _stop_iol_runtime(
        self,
        runtime: dict[str, Any],
        *,
        confirm_stopped: bool = False,
        persist_identity: bool = True,
    ) -> None:
        from app.services.runtime.iol import IolLauncher

        processes = []
        stop_record = runtime
        if confirm_stopped:
            if not runtime.get("pid") and not runtime.get("ubridge_pid"):
                raise NodeRuntimeError("IOL runtime has no process identity to verify.")
            stop_record = runtime.copy()
            for pid_key, time_key in (
                ("pid", "pid_create_time"),
                ("console_helper_pid", "console_helper_create_time"),
                ("ubridge_pid", "ubridge_create_time"),
            ):
                if not runtime.get(pid_key):
                    continue
                pid = runtime[pid_key]
                expected = runtime.get(time_key)
                process = self._cleanup_process(pid, expected)
                if process is None:
                    stop_record[pid_key] = None
                    continue
                if expected is None:
                    if not IolLauncher.owns_live_process(pid):
                        raise NodeRuntimeError("Could not verify the IOL or uBridge process identity.")
                    expected = process.create_time()
                    with self._lock:
                        runtime[time_key] = expected
                        if persist_identity:
                            self._persist_runtime(runtime)
                processes.append((pid, expected))

        try:
            IolLauncher.stop_runtime(stop_record)
        except Exception as exc:  # noqa: BLE001 — best-effort cleanup
            if confirm_stopped:
                raise NodeRuntimeError("Could not stop the IOL or uBridge process.") from exc
            _logger.warning(
                "iol.stop.failed",
                extra={
                    "lab_id": runtime.get("lab_id"),
                    "node_id": runtime.get("node_id"),
                    "pid": runtime.get("pid"),
                    "error": str(exc),
                },
            )
        for pid, expected in processes:
            self._confirm_process_exit(pid, expected)
        for tap in runtime.get("tap_names", []) or []:
            host_net.try_link_del(tap)
        self._unregister_pid(runtime.get("pid"))
        lab_id = runtime.get("lab_id", "")
        node_id = runtime.get("node_id")
        if lab_id and node_id is not None:
            host_net.sweep_node_host_ifaces(lab_id, int(node_id))

    # ------------------------------------------------------------------
    # Dynamips (process-runtime, hypervisor-driven)
    # ------------------------------------------------------------------

    def _start_dynamips_node(
        self, lab_data: dict[str, Any], node: dict[str, Any]
    ) -> dict[str, Any]:
        from app.services.runtime.dynamips import DynamipsError, DynamipsLauncher

        lab_id = self._lab_id(lab_data)
        node_id = int(node["id"])

        # Reuse the qemu attachment resolver: shape is identical
        # ({interface_index, network_id, bridge_name}) and a single
        # source of truth keeps the link service's invariants intact.
        attachments = self._qemu_attachments(lab_data, node)
        self._ensure_attachment_bridges(lab_data, attachments)

        template = self._dynamips_template_for_node(node)

        provisioned_taps: list[str] = []
        # Driver-by-interface lookup for the closure below — keyed off the
        # interface_index in each attachment record (populated by
        # ``_qemu_attachments`` which we reuse for dynamips).
        driver_by_iface: dict[int, str | None] = {
            int(a["interface_index"]): a.get("driver") for a in attachments
        }

        def _tap_factory(interface_index: int, bridge_name: str) -> str:
            tap = host_net.tap_name(lab_id, node_id, interface_index)
            if not host_net.tap_exists(tap):
                host_net.tap_add(tap)
                provisioned_taps.append(tap)
            host_net.link_master_any(
                tap, bridge_name, driver=driver_by_iface.get(int(interface_index))
            )
            host_net.link_up(tap)
            return tap

        console_port = self._allocate_console_port("telnet")

        try:
            launcher_record = DynamipsLauncher.instance().start_node(
                lab_id=lab_id,
                node_id=node_id,
                template=template,
                node=node,
                attachments=attachments,
                console_port=console_port,
                tap_factory=_tap_factory,
            )
        except DynamipsError as exc:
            # Sweep TAPs we just created so a retry can re-provision them.
            for tap in provisioned_taps:
                host_net.try_link_del(tap)
            raise NodeRuntimeError(str(exc)) from exc

        # Dynamips' ``vm set_con_tcp_port`` binds the console on
        # ``127.0.0.1`` only — there's no listen-addr knob in 0.2.x.
        # Guacd runs inside a compose container and reaches the host via
        # ``host.docker.internal`` (the Docker bridge IP), which CANNOT
        # hit a loopback-only socket. Mirror the docker-node pattern:
        # spawn the console-proxy in no-setns mode (pid=0) so it
        # republishes the dynamips internal port on ``0.0.0.0:<console_port>``.
        try:
            hypervisor_pid = launcher_record.get("hypervisor_pid")
            console_proxy_pid = host_net.console_proxy_start(
                node_pid=0,
                listen_port=console_port,
                target_port=int(launcher_record["console_internal_port"]),
                log_id=host_net.console_proxy_log_id(lab_id, node_id),
                watch_pid=int(hypervisor_pid) if hypervisor_pid is not None else None,
            )
        except Exception:
            # If the proxy fails to start, tear the VM back down so the
            # operator gets a "start failed" instead of a half-running
            # node with an unreachable console.
            try:
                DynamipsLauncher.instance().stop_node(launcher_record)
            except Exception:  # noqa: BLE001
                pass
            for tap in provisioned_taps:
                host_net.try_link_del(tap)
            raise

        runtime = {
            "kind": "dynamips",
            "lab_id": lab_id,
            "node_id": node_id,
            "started_at": time.time(),
            "console_port": console_port,
            "console_internal_port": int(launcher_record["console_internal_port"]),
            "console_proxy_pid": console_proxy_pid,
            "console_mode": "telnet",
            "tap_names": launcher_record.get("tap_names", []),
            "vm_name": launcher_record["vm_name"],
            "vm_id": launcher_record["vm_id"],
            "platform": launcher_record["platform"],
            "hypervisor_port": launcher_record["hypervisor_port"],
            "hypervisor_pid": launcher_record.get("hypervisor_pid"),
            "work_dir": launcher_record["work_dir"],
            "image": launcher_record["image"],
            "idle_pc": launcher_record["idle_pc"],
        }
        return runtime

    def _stop_dynamips_runtime(self, runtime: dict[str, Any], *, confirm_stopped: bool = False) -> None:
        from app.services.runtime.dynamips import DynamipsError, DynamipsLauncher

        proxy_pid = runtime.get("console_proxy_pid")
        if proxy_pid:
            try:
                host_net.console_proxy_stop(int(proxy_pid))
            except Exception as exc:  # noqa: BLE001
                _logger.warning(
                    "dynamips.console_proxy.stop.failed",
                    extra={
                        "lab_id": runtime.get("lab_id"),
                        "node_id": runtime.get("node_id"),
                        "proxy_pid": proxy_pid,
                        "error": str(exc),
                    },
                )

        try:
            launcher = DynamipsLauncher.instance()
            if confirm_stopped:
                launcher.stop_node(runtime, confirm_stopped=True)
            else:
                launcher.stop_node(runtime)
        except DynamipsError as exc:
            if confirm_stopped:
                raise NodeRuntimeError(str(exc)) from exc
            _logger.warning(
                "dynamips.stop.failed",
                extra={
                    "lab_id": runtime.get("lab_id"),
                    "node_id": runtime.get("node_id"),
                    "vm_name": runtime.get("vm_name"),
                    "error": str(exc),
                },
            )

        for tap in runtime.get("tap_names", []) or []:
            host_net.try_link_del(tap)

    def _dynamips_template_for_node(self, node: dict[str, Any]) -> dict[str, Any]:
        template = dict(self._resolve_template_for_node(node))
        extras = _node_extras(node)
        slot_keys = tuple(f"slot{i}" for i in range(7))
        for key in (
            "platform", "image", "ram", "idlepc", "idle_pc", "npe", "nvram", "midplane", "disk0",
            *slot_keys,
        ):
            value = extras.get(key)
            if value or (key in slot_keys and key in extras):
                template[key] = value
        if node.get("image"):
            template["image"] = node["image"]
        return template

    def _resolve_template_for_node(self, node: dict[str, Any]) -> dict[str, Any]:
        """Return the template payload (as_response) for a node.

        Raises :class:`NodeRuntimeError` if the template is missing — a
        Dynamips node cannot boot without a template (it supplies the
        platform, image, and idle-PC defaults).
        """
        from app.services.template_service import TemplateError, TemplateService

        template_type = str(node.get("type") or "")
        template_key = str(node.get("template") or "")
        if not template_type or not template_key:
            raise NodeRuntimeError("node has no template — required for dynamips")
        try:
            template = TemplateService().get_template(template_type, template_key)
        except TemplateError as exc:
            raise NodeRuntimeError(str(exc)) from exc
        return template.as_response()

    def _ensure_qemu_overlay(self, work_dir: Path, node: dict[str, Any]) -> Path:
        overlay_path = work_dir / "virtioa.qcow2"
        if overlay_path.exists():
            return overlay_path

        base_image = self._resolve_qemu_image(node)
        qemu_img_binary = self._resolve_binary(self.settings.QEMU_IMG_BINARY)

        if base_image:
            if qemu_img_binary:
                result = subprocess.run(
                    [
                        qemu_img_binary,
                        "create",
                        "-f",
                        "qcow2",
                        "-b",
                        str(base_image),
                        "-F",
                        "qcow2",
                        str(overlay_path),
                    ],
                    capture_output=True,
                    text=True,
                )
                if result.returncode != 0:
                    raise NodeRuntimeError(result.stderr.strip() or "Failed to create QCOW2 overlay")
            else:
                shutil.copy2(base_image, overlay_path)
            return overlay_path

        if self._resolve_qemu_iso(node):
            if not qemu_img_binary:
                raise NodeRuntimeError(
                    f"qemu-img binary required to create blank install disk: {self.settings.QEMU_IMG_BINARY}"
                )
            result = subprocess.run(
                [qemu_img_binary, "create", "-f", "qcow2", str(overlay_path), "10G"],
                capture_output=True,
                text=True,
            )
            if result.returncode != 0:
                raise NodeRuntimeError(result.stderr.strip() or "Failed to create blank QCOW2 install disk")
            return overlay_path

        raise NodeRuntimeError(f"QEMU base image not found for node image: {node.get('image')}")

    def _resolve_qemu_image(self, node: dict[str, Any]) -> Path | None:
        return _resolve_qemu_media(self.settings.IMAGES_DIR, str(node.get("image", "")).strip())

    def _resolve_qemu_iso(self, node: dict[str, Any]) -> Path | None:
        return _resolve_qemu_media(self.settings.IMAGES_DIR, str(node.get("image", "")).strip(), iso=True)

    def _docker_container_disk_bytes(self, container_name: str) -> int:
        """Writable-layer disk usage (``SizeRw``) in bytes for a Docker container (#521)."""
        docker_binary = self._resolve_binary("docker")
        if not docker_binary or not container_name:
            return 0
        try:
            result = subprocess.run(
                [
                    docker_binary,
                    "--host",
                    self.settings.DOCKER_HOST,
                    "inspect",
                    "--size",
                    "--format",
                    "{{.SizeRw}}",
                    container_name,
                ],
                capture_output=True,
                text=True,
                timeout=5,
            )
        except (OSError, subprocess.SubprocessError):
            return 0
        if result.returncode != 0:
            return 0
        raw = result.stdout.strip()
        try:
            value = int(raw)
        except ValueError:
            return 0
        return max(0, value)

    def _sample_process_metrics(
        self,
        pid: int,
        *,
        include_children: bool,
        live_pids: set[int],
    ) -> tuple[int, int]:
        """Sample CPU% and RSS for *pid* (and recursive children for Docker)."""
        try:
            root = _METRICS_PROCESSES.get(pid)
            if root is None:
                root = psutil.Process(pid)
                root.cpu_percent(interval=None)  # baseline, no delta yet
                _METRICS_PROCESSES[pid] = root
                cpu_total = 0.0
            else:
                cpu_total = float(root.cpu_percent(interval=None))
            ram_total = int(root.memory_info().rss)
            live_pids.add(pid)
        except psutil.Error:
            # Node exited mid-cycle or the pid was recycled: drop the
            # baseline so a successor pid starts fresh next cycle.
            _METRICS_PROCESSES.pop(pid, None)
            return 0, 0

        if include_children:
            try:
                children = root.children(recursive=True)
            except (psutil.Error, AttributeError):
                children = []
            for child in children:
                child_pid = getattr(child, "pid", None)
                if not child_pid or child_pid == pid:
                    continue
                try:
                    tracked = _METRICS_PROCESSES.get(child_pid)
                    if tracked is None:
                        tracked = psutil.Process(child_pid)
                        tracked.cpu_percent(interval=None)
                        _METRICS_PROCESSES[child_pid] = tracked
                    else:
                        cpu_total += float(tracked.cpu_percent(interval=None))
                    ram_total += int(tracked.memory_info().rss)
                    live_pids.add(child_pid)
                except psutil.Error:
                    _METRICS_PROCESSES.pop(child_pid, None)

        return int(cpu_total), ram_total

    def poll_node_metrics_once(self, disk_max_age_s: float = 60.0) -> int:
        """Sample cpu/ram/disk for every live runtime record (#468, #477, #521).

        Runs inside the background poller's ``asyncio.to_thread`` call —
        never on the event loop. ``cpu_percent`` diffs against the previous
        call on the *same* ``Process`` object, so per-pid instances persist
        in ``_METRICS_PROCESSES``; the first cycle for a (re)started node
        only baselines, and real numbers appear from the next cycle on.

        Disk is resampled only when the last scan is older than
        ``disk_max_age_s`` (the walks are filesystem work and stay on the
        slower #477 cadence); between scans the previous total carries
        forward. Usage is the whole node footprint in **allocated bytes**:
        the work directory (overlay disks, QEMU/IOL logs, IOL snapshots),
        Dynamips VM files, Docker container writable layer, the lab's
        recording sidecar for this node, and the node's snippet runs.
        Returns the number of running nodes sampled.
        """
        sampled_keys: set[tuple[str, int]] = set()
        live_pids: set[int] = set()
        now = time.time()
        lab_files: dict[str, Path] | None = None

        for runtime in list(self._registry.values()):
            lab_id = runtime.get("lab_id")
            try:
                node_id = int(runtime.get("node_id"))  # type: ignore[arg-type]
            except (TypeError, ValueError):
                continue
            try:
                live = self._runtime_record(lab_id, node_id)
            except (TypeError, ValueError, OverflowError):
                continue
            if not live:
                continue

            cache_key = (str(lab_id), node_id)
            previous = _METRICS_CACHE.get(cache_key)
            disk_stale = not previous or (now - previous.get("polled_disk_at", 0)) >= disk_max_age_s
            sample: dict[str, Any] = {
                "cpu_usage": 0,
                "ram_usage": 0,
                "disk_usage": 0,
                "docker_disk_bytes": 0,
                "polled_at": now,
                "polled_disk_at": 0,
            }
            if not disk_stale and previous is not None:
                # Between disk scans the last total stands.
                sample["disk_usage"] = previous.get("disk_usage", 0)
                sample["docker_disk_bytes"] = previous.get("docker_disk_bytes", 0)
                sample["polled_disk_at"] = previous.get("polled_disk_at", now)
            pid = live.get("pid")
            if pid:
                cpu_usage, ram_usage = self._sample_process_metrics(
                    int(pid),
                    include_children=(live.get("kind") == "docker"),
                    live_pids=live_pids,
                )
                sample["cpu_usage"] = cpu_usage
                sample["ram_usage"] = ram_usage

            if disk_stale:
                if lab_files is None:
                    lab_files = self._lab_files_by_id()
                docker_bytes = (
                    self._docker_container_disk_bytes(str(live.get("container_name") or ""))
                    if live.get("kind") == "docker"
                    else 0
                )
                sample["docker_disk_bytes"] = docker_bytes
                sample["disk_usage"] = (
                    self._node_storage_bytes(str(lab_id), node_id, lab_files) + docker_bytes
                )
                sample["polled_disk_at"] = now

            sampled_keys.add(cache_key)
            _METRICS_CACHE[cache_key] = sample

        # Prune samples and process baselines for runtimes that stopped or
        # restarted; a restarted node's new pid re-baselines cleanly.
        for key in list(_METRICS_CACHE.keys()):
            if key not in sampled_keys:
                _METRICS_CACHE.pop(key, None)
        for pid in list(_METRICS_PROCESSES.keys()):
            if pid not in live_pids:
                _METRICS_PROCESSES.pop(pid, None)

        return len(sampled_keys)

    def docker_disk_bytes_by_lab(self, lab_id: str) -> int:
        """Sum writable-layer bytes for running Docker nodes in *lab_id* (#521)."""
        if not lab_id:
            return 0
        now = time.time()
        total = 0
        with self._lock:
            records = [
                record
                for key, record in self._registry.items()
                if record.get("lab_id") == lab_id
                and record.get("kind") == "docker"
                and key not in self._observed_inactive
                and not record.get("lab_cleanup_pending")
            ]
        for record in records:
            try:
                node_id = int(record.get("node_id"))  # type: ignore[arg-type]
            except (TypeError, ValueError):
                continue
            cached = _METRICS_CACHE.get((lab_id, node_id))
            if cached and (now - cached.get("polled_at", 0)) <= _METRICS_CACHE_TTL_S:
                total += int(cached.get("docker_disk_bytes", 0) or 0)
            else:
                container_name = str(record.get("container_name") or "")
                if container_name:
                    total += self._docker_container_disk_bytes(container_name)
        return total

    def remote_disk_bytes_by_lab(self, lab_id: str) -> int:
        """Sum reported disk usage for active remote cluster nodes in *lab_id* (#521)."""
        if not lab_id:
            return 0
        cluster = self._cluster()
        if not cluster:
            return 0
        total = 0
        for entry in cluster.remote_active():
            if entry.get("state") == "reserved" or entry.get("lab_id") != lab_id:
                continue
            metrics = entry.get("metrics") or {}
            total += int(metrics.get("disk_usage", 0) or 0)
        return total

    def resources_by_lab(self) -> dict[str, dict[str, int]]:
        """Sum last-polled cpu/ram/disk per lab over its running nodes (#477, #521).

        Straight from the metrics cache (plus remote cluster active entries) —
        the labs folder listing calls this instead of touching the filesystem
        or psutil.
        """
        totals: dict[str, dict[str, int]] = {}
        for (lab_id, _node_id), sample in _METRICS_CACHE.items():
            bucket = totals.setdefault(lab_id, {"cpu_usage": 0, "ram_usage": 0, "disk_usage": 0})
            bucket["cpu_usage"] += int(sample.get("cpu_usage", 0) or 0)
            bucket["ram_usage"] += int(sample.get("ram_usage", 0) or 0)
            bucket["disk_usage"] += int(sample.get("disk_usage", 0) or 0)
        cluster = self._cluster()
        for entry in cluster.remote_active() if cluster else []:
            if entry.get("state") == "reserved":
                continue
            lab_id = entry.get("lab_id")
            if not lab_id:
                continue
            metrics = entry.get("metrics") or {}
            bucket = totals.setdefault(str(lab_id), {"cpu_usage": 0, "ram_usage": 0, "disk_usage": 0})
            bucket["cpu_usage"] += int(metrics.get("cpu_usage", 0) or 0)
            bucket["ram_usage"] += int(metrics.get("ram_usage", 0) or 0)
            bucket["disk_usage"] += int(metrics.get("disk_usage", 0) or 0)
        return totals

    def _lab_files_by_id(self) -> dict[str, Path]:
        """Map lab id → lab file across the labs tree (for #477 disk scans).

        Only the poller's worker thread calls this, on the slow disk
        cadence — the same read-every-lab-json pattern as the startup
        sweeps. Unreadable files are skipped; duplicate ids keep first hit.
        """
        labs_dir = self.settings.LABS_DIR
        found: dict[str, Path] = {}
        if not labs_dir.exists():
            return found
        for path in labs_dir.rglob("*.json"):
            if path.name.endswith(".v1.bak.json"):
                continue
            relative = path.relative_to(labs_dir)
            if any(part in {RECORDINGS_FOLDER, FOLDER_DELETIONS} for part in relative.parts[:-1]):
                continue
            try:
                data = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            lab_id = str(data.get("id", "")).strip() if isinstance(data, dict) else ""
            if lab_id and lab_id not in found:
                found[lab_id] = path
        return found

    def _node_storage_bytes(
        self,
        lab_id: str,
        node_id: int,
        lab_files: dict[str, Path] | None = None,
        *,
        runtime: dict[str, Any] | None = None,
    ) -> int:
        """Whole-node on-disk footprint in allocated bytes (#477, #521).

        Covers the node work directory (QEMU overlays/logs, IOL NVRAM/snapshots),
        Dynamips VM artifacts, optional Docker container writable layer (when
        *runtime* is supplied), recordings, and snippet runs.
        """
        from app.services.runtime.dynamips import DynamipsLauncher

        total = _dir_tree_bytes(self._work_dir(lab_id, node_id))
        total += DynamipsLauncher.node_storage_bytes(lab_id, node_id)
        if runtime is not None and runtime.get("kind") == "docker":
            container_name = str(runtime.get("container_name") or "")
            if container_name:
                total += self._docker_container_disk_bytes(container_name)
        lab_file = lab_files.get(lab_id) if lab_files else None
        if lab_file is None:
            return total
        # Lazy imports: the recording modules sit above this service in the
        # layering and pull it in themselves.
        from app.services.console_recording import lab_recordings_dir
        from app.services.console_snippets import read_run_record, run_directories, runs_root

        try:
            recordings_dir = lab_recordings_dir(lab_file, lab_id)
        except ValueError:
            return total
        total += _dir_tree_bytes(recordings_dir / str(node_id))
        try:
            for run_dir in run_directories(runs_root(lab_file, lab_id)):
                record = read_run_record(run_dir)
                if record and record.get("node_id") == node_id:
                    total += _dir_tree_bytes(run_dir)
        except (OSError, ValueError):
            pass
        return total

    def _runtime_metrics(self, runtime: dict[str, Any]) -> dict[str, Any]:
        # #468: serve the background poller's last sample. Request-time
        # sampling was a fresh-Process cpu_percent every call — always the
        # meaningless first-call 0.0 — and put /proc reads on the API hot
        # path. Without a fresh cached sample, fall back to a live
        # point-in-time read (rss/disk; cpu stays 0 until the poller's
        # next cycle). Disk is the whole-node footprint in allocated bytes (#477, #521).
        try:
            lab_id = str(runtime.get("lab_id") or "")
            node_id = int(runtime.get("node_id"))  # type: ignore[arg-type]
            cache_key: tuple[str, int] | None = (lab_id, node_id)
        except (TypeError, ValueError):
            lab_id = str(runtime.get("lab_id") or "")
            node_id = 0
            cache_key = None
        if cache_key is not None:
            cached = _METRICS_CACHE.get(cache_key)
            if cached and (time.time() - cached.get("polled_at", 0)) <= _METRICS_CACHE_TTL_S:
                return {
                    "cpu_usage": cached.get("cpu_usage", 0),
                    "ram_usage": cached.get("ram_usage", 0),
                    "disk_usage": cached.get("disk_usage", 0),
                }

        if cache_key is not None and lab_id:
            # Skip subprocess docker inspect on the synchronous API fallback path;
            # the background poller populates Docker writable-layer bytes.
            disk_usage = self._node_storage_bytes(lab_id, node_id)
        else:
            try:
                work_dir = Path(runtime["work_dir"])
            except (KeyError, TypeError, ValueError):
                work_dir = self._work_dir(lab_id, node_id)
            disk_usage = _dir_tree_bytes(work_dir)

        metrics: dict[str, Any] = {
            "cpu_usage": 0,
            "ram_usage": 0,
            "disk_usage": disk_usage,
        }

        pid = runtime.get("pid")
        if not pid:
            return metrics

        try:
            process = psutil.Process(pid)
            ram_total = int(process.memory_info().rss)
            if runtime.get("kind") == "docker":
                try:
                    for child in process.children(recursive=True):
                        try:
                            ram_total += int(child.memory_info().rss)
                        except psutil.Error:
                            continue
                except (psutil.Error, AttributeError):
                    pass
            metrics["ram_usage"] = ram_total
        except psutil.Error:
            return metrics
        return metrics

    def _read_qemu_logs(self, runtime: dict[str, Any], tail: int) -> str:
        stdout_text = self._tail_text(Path(runtime["stdout_log"]), tail)
        stderr_text = self._tail_text(Path(runtime["stderr_log"]), tail)
        combined = []
        if stdout_text:
            combined.append(stdout_text)
        if stderr_text:
            combined.append(stderr_text)
        return "\n".join(combined)

    def _read_docker_logs(self, runtime: dict[str, Any], tail: int) -> str:
        docker_binary = self._resolve_binary("docker")
        if not docker_binary or not runtime.get("container_name"):
            return ""

        result = subprocess.run(
            [
                docker_binary,
                "--host",
                self.settings.DOCKER_HOST,
                "logs",
                "--tail",
                str(tail),
                runtime["container_name"],
            ],
            capture_output=True,
            text=True,
        )
        return (result.stdout + result.stderr).strip()

    def _is_docker_running(self, runtime: dict[str, Any]) -> bool:
        docker_binary = self._resolve_binary("docker")
        if not docker_binary or not runtime.get("container_name"):
            return False

        result = subprocess.run(
            [
                docker_binary,
                "--host",
                self.settings.DOCKER_HOST,
                "inspect",
                "-f",
                "{{.State.Running}}",
                runtime["container_name"],
            ],
            capture_output=True,
            text=True,
        )
        return result.returncode == 0 and result.stdout.strip() == "true"

    def _docker_container_pid(self, docker_binary: str, container_name: str) -> int | None:
        result = subprocess.run(
            [
                docker_binary,
                "--host",
                self.settings.DOCKER_HOST,
                "inspect",
                "-f",
                "{{.State.Pid}}",
                container_name,
            ],
            capture_output=True,
            text=True,
        )
        if result.returncode != 0:
            return None

        try:
            pid = int(result.stdout.strip())
        except ValueError:
            return None
        return pid or None

    def _docker_container_id(self, docker_binary: str, container_name: str) -> str | None:
        result = subprocess.run(
            [
                docker_binary,
                "--host",
                self.settings.DOCKER_HOST,
                "inspect",
                "-f",
                "{{.Id}}",
                container_name,
            ],
            capture_output=True,
            text=True,
        )
        if result.returncode != 0:
            return None
        return result.stdout.strip() or None

    def _console_url(self, runtime: dict[str, Any] | None) -> str:
        if not runtime:
            return "/html5/#/client/unknowntoken"

        connection = base64.b64encode(
            f"{runtime['lab_id']}:{runtime['node_id']}:{runtime.get('console_port', 0)}".encode()
        ).decode()
        token = hashlib.sha256(
            f"{runtime['lab_id']}:{runtime['node_id']}:{runtime.get('started_at', 0)}".encode()
        ).hexdigest().upper()
        return f"/html5/#/client/{connection}?token={token}"

    def _claimed_protocol_ports_locked(self) -> set[tuple[str, int]]:
        claimed: set[tuple[str, int]] = set(self._reserved_console_ports)
        for key, runtime in self._registry.items():
            if key in self._observed_inactive:
                continue
            for port in (runtime.get("console_port"), runtime.get("second_console_port")):
                if type(port) is int and port > 0:
                    claimed.add(("tcp", port))
            for entry in runtime.get("port_forwards") or []:
                if not isinstance(entry, dict):
                    continue
                port = entry.get("host_port")
                proto = str(entry.get("protocol") or "tcp").strip().lower()
                if type(port) is int and port > 0:
                    claimed.add((proto, port))
        return claimed

    def _allocate_forward_port(
        self,
        protocol: str = "tcp",
        *,
        console_mode: str | None = None,
        requested_port: int | None = None,
    ) -> int:
        proto = str(protocol or "tcp").strip().lower()
        if proto not in ("tcp", "udp"):
            raise NodeRuntimeError(f"Unsupported port forward protocol: {protocol!r}")
        scope = getattr(self._console_port_scope, "ports", None)
        if requested_port is not None and requested_port > 0:
            port = int(requested_port)
            if not 1024 <= port <= 65535:
                raise NodeRuntimeError(
                    f"port_forwards host_port must be between 1024 and 65535 (got {port})."
                )
            with self._lock:
                claimed = self._claimed_protocol_ports_locked()
                if (proto, port) in claimed or not self._port_available_proto(port, protocol=proto, host="0.0.0.0"):
                    raise NodeRuntimeError(
                        f"Requested {proto.upper()} host_port {port} is already in use."
                    )
                if scope is not None:
                    self._reserved_console_ports.add((proto, port))
                    scope.add((proto, port))
                return port

        lo, hi = _console_port_range(console_mode) if console_mode else _port_forward_range()
        with self._lock:
            claimed = self._claimed_protocol_ports_locked()
            for port in range(lo, hi + 1):
                if (proto, port) in claimed or not self._port_available_proto(port, protocol=proto, host="0.0.0.0"):
                    continue
                if scope is not None:
                    self._reserved_console_ports.add((proto, port))
                    scope.add((proto, port))
                return port
        label = f"{console_mode} console" if console_mode else f"{proto.upper()} forward"
        raise NodeRuntimeError(f"No {label} ports available in {lo}-{hi}.")

    def _allocate_console_port(self, console_mode: str) -> int:
        """First free public console port from the mode's fixed range (#276)."""
        return self._allocate_forward_port("tcp", console_mode=console_mode)

    def _port_available_proto(self, port: int, *, protocol: str = "tcp", host: str = "0.0.0.0") -> bool:
        try:
            return self._port_available(port, protocol=protocol, host=host)
        except TypeError:
            return self._port_available(port, host)

    @staticmethod
    def _port_available(
        port: int,
        bind_host: str = "0.0.0.0",
        *,
        protocol: str = "tcp",
        host: str | None = None,
    ) -> bool:
        target_host = host if host is not None else bind_host
        sock_type = socket.SOCK_DGRAM if str(protocol).lower() == "udp" else socket.SOCK_STREAM
        with socket.socket(socket.AF_INET, sock_type) as sock:
            if sock_type == socket.SOCK_STREAM:
                sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            try:
                sock.bind((target_host, port))
            except OSError:
                return False
        return True
    @staticmethod
    def _resolve_binary(binary: str) -> str | None:
        if Path(binary).exists():
            return binary
        return shutil.which(binary)

    def _resolve_qemu_binary(self, arch: str, version: str = "") -> str | None:
        """Resolve the QEMU binary for ``arch``, honouring a version override.

        ``version`` (from ``extras.qemu_version``) selects a side-by-side
        build from the #278 registry (``/opt/nova-ve/qemu/<version>/``).
        Empty/unknown-fallback behaviour: when the version is requested but
        not installed we return ``None`` so the caller raises the typed
        install-hint error; otherwise the distro QEMU (``QEMU_BINARY``)
        applies exactly as before.
        """
        if version:
            registry_binary = qemu_versions.resolve_version_binary(version, arch)
            if registry_binary is not None:
                return str(registry_binary)
            # Requested version missing from the registry — fall through to
            # None only when the distro fallback is intentionally suppressed
            # by the caller's contract: here we return None so the boot path
            # can produce the precise "version not installed" error instead
            # of silently booting on the wrong emulator generation.
            return None
        configured = self.settings.QEMU_BINARY
        if not arch or arch == "x86_64":
            return self._resolve_binary(configured)
        candidate = f"qemu-system-{arch}"
        return self._resolve_binary(candidate) or self._resolve_binary(configured)

    @staticmethod
    def _container_console_port(console_mode: str) -> int:
        if console_mode == "rdp":
            return 3389
        if console_mode == "vnc":
            return 5900
        return 23

    @staticmethod
    def _docker_container_console_port(console_mode: str, extras: dict[str, Any]) -> int:
        if console_mode == "vnc":
            return _extra_int(extras, "vnc_port", 5900, min_value=1, max_value=65535)
        return NodeRuntimeService._container_console_port(console_mode)

    @staticmethod
    def _container_name(lab_id: str, node_id: int) -> str:
        safe_lab_id = lab_id.replace("-", "")[:12]
        return f"nova-ve-{safe_lab_id}-{node_id}"

    def _docker_network_specs(self, lab_data: dict[str, Any], node: dict[str, Any]) -> list[dict[str, Any]]:
        lab_id = self._lab_id(lab_data)
        networks = lab_data.get("networks", {})
        seen: set[int] = set()
        specs: list[dict[str, Any]] = []

        node_id = int(node.get("id", 0))
        link_map: dict[int, int] = {}
        for link in lab_data.get("links", []) or []:
            endpoints = (link.get("from") or {}, link.get("to") or {})
            node_endpoint = next(
                (
                    endpoint for endpoint in endpoints
                    if isinstance(endpoint, dict)
                    and "node_id" in endpoint
                    and int(endpoint.get("node_id", -1)) == node_id
                ),
                None,
            )
            network_endpoint = next(
                (
                    endpoint for endpoint in endpoints
                    if isinstance(endpoint, dict) and "network_id" in endpoint
                ),
                None,
            )
            if node_endpoint and network_endpoint:
                interface_index = int(node_endpoint.get("interface_index", 0))
                network_id = int(network_endpoint.get("network_id", 0))
                if network_id:
                    link_map[interface_index] = network_id

        for index, interface in enumerate(node.get("interfaces", [])):
            interface_index = int(interface.get("index", index)) if isinstance(interface, dict) else index
            network_id = int(interface.get("network_id") or 0) if isinstance(interface, dict) else 0
            if not network_id:
                network_id = link_map.get(interface_index, 0)
            if not network_id or network_id in seen:
                continue

            network = networks.get(str(network_id))
            if not network:
                continue

            network_type = str(network.get("type", "linux_bridge"))
            if network_type.startswith("pnet"):
                continue

            seen.add(network_id)
            specs.append(
                {
                    "id": network_id,
                    "name": self._docker_network_name(lab_id, network_id),
                    "internal": network_type.startswith("internal") or network_type.startswith("private"),
                }
            )

        return specs

    @staticmethod
    def _docker_network_name(lab_id: str, network_id: int) -> str:
        safe_lab_id = "".join(character for character in lab_id.lower() if character.isalnum())[:12]
        return f"nova-ve-{safe_lab_id}-net{network_id}"

    @staticmethod
    def _docker_network_alias(node: dict[str, Any]) -> str:
        name = str(node.get("name") or f"node-{node.get('id', 'x')}")
        cleaned = "".join(character.lower() if character.isalnum() else "-" for character in name)
        alias = "-".join(filter(None, cleaned.split("-")))
        return alias or f"node-{node.get('id', 'x')}"

    @staticmethod
    def docker_interface_mac(
        lab_id: str, node_id: int, interface_index: int, planned_mac: Any = None
    ) -> str:
        """MAC of a container's ``eth{index}``, the same on every start and re-plug.

        A unicast ``planned_mac`` wins. Otherwise the address is locally
        administered and derived from the lab, node and interface, so a DHCP
        server recognises the node after a restart.
        """
        planned = str(planned_mac or "").strip().lower()
        if is_unicast_mac(planned):
            return planned
        identity = json.dumps([str(lab_id), int(node_id), int(interface_index)])
        digest = hashlib.blake2b(identity.encode("utf-8"), digest_size=5).digest()
        return ":".join(["02", *(f"{byte:02x}" for byte in digest)])

    @staticmethod
    def _mac_for_index(first_mac: str | None, index: int) -> str:
        if not first_mac:
            return f"52:54:00:00:{index // 256:02x}:{index % 256:02x}"

        parts = [int(part, 16) for part in first_mac.split(":")]
        value = int("".join(f"{part:02x}" for part in parts), 16) + index
        mac_hex = f"{value:012x}"
        return ":".join(mac_hex[i:i + 2] for i in range(0, 12, 2))

    def _node_data(self, lab_data: dict[str, Any], node_id: int) -> dict[str, Any]:
        node = lab_data.get("nodes", {}).get(str(node_id))
        if not node:
            raise NodeRuntimeError(f"Node does not exist: {node_id}")
        return node

    @staticmethod
    def _lab_id(lab_data: dict[str, Any]) -> str:
        lab_id = str(lab_data.get("id", "")).strip()
        if not lab_id:
            raise NodeRuntimeError("Lab is missing an id")
        return lab_id

    @staticmethod
    def _key(lab_id: str, node_id: int) -> str:
        return f"{lab_id}:{node_id}"

    def _work_dir(self, lab_id: str, node_id: int) -> Path:
        return self.settings.TMP_DIR / lab_id / str(node_id)

    def _state_path(self, lab_id: str, node_id: int) -> Path:
        return self.runtime_dir / f"{lab_id}-{node_id}.json"

    def _overlay_path(self, lab_id: str, node_id: int) -> Path:
        return self._work_dir(lab_id, node_id) / "virtioa.qcow2"

    @staticmethod
    def _tail_text(path: Path, tail: int) -> str:
        if not path.exists():
            return ""
        lines = path.read_text(encoding="utf-8", errors="ignore").splitlines()
        return "\n".join(lines[-tail:])
