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
import struct
import sys
import stat
import subprocess
import sys
import threading
import time
import weakref
from contextlib import contextmanager, nullcontext
from dataclasses import asdict, dataclass, replace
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
from app.services import console_logins, host_net, qemu_versions, runtime_pids
from app.services.node_config_backup import (
    ConfigBackupEngine,
    ConfigBackupError,
    list_config_backup_archives,
    open_config_backup_archive,
    read_config_backup_archive,
    resolve_single_effective_disk,
)
from app.services.node_config_diff import (
    ConfigDiffEngine,
    build_restore_review,
    diff_sources,
    verified_backup_source,
)
from app.services.console_recording import RECORDINGS_FOLDER
from app.services.runtime.nvram_recovery import NvramRecoveryError, NvramRecoveryStore
from app.services.runtime_mutex import RuntimeMutexContention, runtime_mutex
from app.services.mac_address import is_unicast_mac
from app.services.cloud_inventory_service import bridge_dhcp_enabled
from app.services.shared_network_service import bridge_identity, is_member
from app.schemas.node import (
    MGMT_MODES,
    is_mgmt_access_enabled,
    resolve_mgmt_host_cidr,
    validate_disks,
    validate_mgmt_dhcp_target,
    validate_port_forwards,
)


_DOCKER_RESTART_POLICIES = {"no", "on-failure", "unless-stopped", "always"}

# ``mgmt0`` host octets handed to nodes start at 2 (``.1`` is the gateway).
_MGMT_FIRST_OCTET = 2
_MGMT_OCTET_COUNT = 250

QEMU_GRACEFUL_SHUTDOWN_TIMEOUT_SECONDS = 300
QEMU_GUEST_AGENT_TIMEOUT_SECONDS = 0.5
_QGA_LOCKS: weakref.WeakValueDictionary[str, threading.Lock] = weakref.WeakValueDictionary()
_QGA_LOCKS_GUARD = threading.Lock()


def _qga_command_lock(socket_path: str) -> threading.Lock:
    with _QGA_LOCKS_GUARD:
        return _QGA_LOCKS.setdefault(socket_path, threading.Lock())


def _verify_unix_process_peer(
    client: socket.socket,
    expected_pid: int | None,
    expected_create_time: float | None,
    endpoint: str,
    socket_path: str,
) -> None:
    if expected_pid is None or expected_create_time is None:
        return
    if not hasattr(socket, "SO_PEERCRED") and sys.platform == "darwin":
        try:
            credentials = client.getsockopt(0, 2, struct.calcsize("i"))  # SOL_LOCAL / LOCAL_PEERPID
            peer_pid = struct.unpack("i", credentials)[0]
            if peer_pid != expected_pid:
                raise OSError(f"{endpoint} belongs to another process")
            if psutil.Process(peer_pid).create_time() != expected_create_time:
                raise OSError(f"{endpoint} process identity changed")
            return
        except psutil.Error as exc:
            raise OSError(f"Could not verify {endpoint} peer") from exc
    if not hasattr(socket, "SO_PEERCRED"):
        raise OSError(f"Could not verify {endpoint} peer credentials")
    try:
        credentials = client.getsockopt(
            socket.SOL_SOCKET, socket.SO_PEERCRED, struct.calcsize("3i")
        )
        peer_pid, _peer_uid, _peer_gid = struct.unpack("3i", credentials)
        if peer_pid != expected_pid:
            raise OSError(f"{endpoint} belongs to another process")
        if psutil.Process(peer_pid).create_time() != expected_create_time:
            raise OSError(f"{endpoint} process identity changed")
    except psutil.Error as exc:
        raise OSError(f"Could not verify {endpoint} peer") from exc

# Serialises every change of a lab's management-bridge DHCP server, and names
# the QEMU nodes whose management NIC is wired but not yet in the registry:
# a stop of another node must not undo what such a start just configured.
_mgmt_sync_lock = threading.Lock()
_mgmt_starting: set[tuple[str, int]] = set()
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


_QEMU_DISK_PATTERN = re.compile(
    r"^(lsi|hd|virtide|virtio|scsi|sata|megasas)([a-z])\.qcow2$",
    re.IGNORECASE,
)
_QEMU_BUS_ORDER: tuple[str, ...] = (
    "hd",
    "virtide",
    "virtio",
    "sata",
    "scsi",
    "lsi",
    "megasas",
)
_QEMU_BUS_RANK = {bus: idx for idx, bus in enumerate(_QEMU_BUS_ORDER)}
_QEMU_DISK_BUS_TO_SPEC = {("ide" if bus == "hd" else bus): bus for bus in _QEMU_BUS_ORDER}
# Issue #700: buses whose single-disk storage attaches through an explicit controller
# ``-device`` rather than a ``-drive if=`` option. That storage follows the NICs, like
# multi-disk storage, so the NICs keep the PCI addresses QEMU auto-places for them.
_QEMU_CONTROLLER_DISK_BUSES: frozenset[str] = frozenset({"sata", "scsi", "lsi", "virtide", "megasas"})
# Issue #700: on ``pc`` the NIC devices auto-place from PCI slot 0x03 upward, so the fixed
# 0x10 address of the first AHCI controller stays free while the command emits at most
# 13 NIC devices; from the 14th on, a NIC holds the slot and the controller auto-places
# after the NICs instead of refusing to start.
_QEMU_PC_FIRST_NIC_SLOT = 0x03
_QEMU_PC_AHCI0_SLOT = 0x10


@dataclass(frozen=True)
class QemuDiskSpec:
    bus: str
    slot_letter: str
    slot_index: int
    base_path: Path
    filename: str


# The overlay of a node with one disk.
_QEMU_SINGLE_OVERLAY_NAME = "virtioa.qcow2"


def _qemu_media_files(directory: Path, suffix: str, *, first: str | None = None) -> list[Path]:
    """Regular ``*<suffix>`` files directly under ``directory``, symlinked ones included.

    ``first`` is the file that leads the list when present.
    """
    if not directory.is_dir():
        return []
    return sorted(
        (child for child in directory.iterdir() if child.suffix.lower() == suffix and child.is_file()),
        key=lambda path: (path.name != first, path.name),
    )


def discover_qemu_media(images_dir: Path, image_name: str) -> tuple[list[QemuDiskSpec], list[Path]]:
    """Disks and ISOs under ``images_dir/qemu/<image_name>``.

    A disk named ``<bus><slot>.qcow2`` takes its bus and slot from its file name. An image
    without such a name has one disk, the first ``*.qcow2``, whose bus ``plan_qemu_disks``
    takes from the node. ``cdrom.iso`` leads the ISOs.
    """
    if not image_name:
        return [], []
    directory = images_dir / "qemu" / image_name
    qcow2_files = _qemu_media_files(directory, ".qcow2")
    disks: list[QemuDiskSpec] = []
    claimed: dict[tuple[str, int], str] = {}
    for path in qcow2_files:
        match = _QEMU_DISK_PATTERN.match(path.name)
        if match is None:
            continue
        bus = match.group(1).lower()
        slot_letter = match.group(2).lower()
        slot = (bus, ord(slot_letter) - ord("a"))
        if slot in claimed:
            raise NodeRuntimeError(
                f"Two disks claim slot {bus}{slot_letter} in {directory}: "
                f"{claimed[slot]!r} and {path.name!r}"
            )
        claimed[slot] = path.name
        disks.append(
            QemuDiskSpec(bus=bus, slot_letter=slot_letter, slot_index=slot[1], base_path=path, filename=path.name)
        )
    if not disks and qcow2_files:
        disks.append(
            QemuDiskSpec(bus="virtio", slot_letter="a", slot_index=0, base_path=qcow2_files[0], filename=qcow2_files[0].name)
        )
    disks.sort(key=lambda spec: (_QEMU_BUS_RANK[spec.bus], spec.slot_index, spec.filename))
    isos = _qemu_media_files(directory, ".iso", first="cdrom.iso")
    if len(disks) > 1:
        # Older imports link ``cdrom.iso`` to a disk; that disk is attached as a disk already.
        disk_targets = {spec.base_path.resolve() for spec in disks}
        isos = [iso for iso in isos if iso.resolve() not in disk_targets]
    return disks, isos


def has_valid_qemu_media(directory: Path) -> bool:
    """Whether ``directory`` holds a ``.qcow2`` disk or an ``.iso`` file."""
    return bool(_qemu_media_files(directory, ".qcow2") or _qemu_media_files(directory, ".iso"))


def plan_qemu_disks(node: dict[str, Any], disks: list[QemuDiskSpec]) -> list[tuple[QemuDiskSpec, str]]:
    """``(spec, overlay file name)`` for each disk of a node.

    Auto keeps the discovered buses. A concrete bus overrides only the boot disk.
    A single disk or a blank install disk always uses the ``virtioa.qcow2`` overlay.
    A disk never silently changes bus: when another disk already holds the ``disk_bus`` slot
    the boot disk would move to, the plan refuses (#700), before any overlay is touched.
    """
    bus = _qemu_disk_bus_setting(node)
    if len(disks) < 2:
        image_bus = disks[0].bus if disks else "virtio"
        return [
            (
                QemuDiskSpec(
                    bus=image_bus if bus == "auto" else _QEMU_DISK_BUS_TO_SPEC[bus],
                    slot_letter="a",
                    slot_index=0,
                    base_path=disks[0].base_path if disks else Path(_QEMU_SINGLE_OVERLAY_NAME),
                    filename=_QEMU_SINGLE_OVERLAY_NAME,
                ),
                _QEMU_SINGLE_OVERLAY_NAME,
            )
        ]
    if bus == "auto":
        return [(spec, spec.filename) for spec in disks]

    boot = _qemu_boot_disk(disks)
    spec_bus = _QEMU_DISK_BUS_TO_SPEC[bus]
    clash = next(
        (d for d in disks if d != boot and (d.bus, d.slot_index) == (spec_bus, boot.slot_index)),
        None,
    )
    if clash is not None:
        raise NodeRuntimeError(
            f"QEMU image disk {clash.filename} holds the slot {clash.slot_letter} of the {bus} bus "
            f"the boot disk {boot.filename} would take. Change Disk bus or remove/rename one of "
            f"the image files."
        )
    return [(replace(spec, bus=spec_bus) if spec == boot else spec, spec.filename) for spec in disks]


def _qemu_disk_bus_setting(node: dict[str, Any]) -> str:
    bus = _extra_str(_node_extras(node), "disk_bus").lower()
    return bus if bus == "auto" or bus in _QEMU_DISK_BUS_TO_SPEC else "virtio"


def _qemu_boot_disk(disks: list[QemuDiskSpec]) -> QemuDiskSpec:
    """``hda.qcow2``, else the first slot-``a`` disk by file name, else the first disk by file name."""
    return min(disks, key=lambda spec: (spec.filename != "hda.qcow2", spec.slot_index != 0, spec.filename))


def resolve_template_disk_bus(images_dir: Path, image_name: str, template_bus: Any) -> str:
    """Effective ``disk_bus`` for a node created from a template that pins one (#741).

    EVE-NG imports name disks after their bus, so the actual image outranks the
    template pin: when the boot disk's file name carries a canonical bus prefix
    that disagrees with the pin, the node gets ``auto`` and the planner keeps the
    discovered buses. A boot disk without a canonical prefix (or no media yet)
    keeps the pin as the fallback. Callers apply this only to the template's own
    declared bus, never to an explicit per-node choice or the schema default.
    """
    bus = str(template_bus or "").strip().lower()
    if bus == "auto" or bus not in _QEMU_DISK_BUS_TO_SPEC or not image_name:
        return bus
    try:
        disks, _ = discover_qemu_media(images_dir, image_name)
    except NodeRuntimeError:
        return bus
    if not disks:
        return bus
    boot = _qemu_boot_disk(disks)
    if _QEMU_DISK_PATTERN.match(boot.filename) is None:
        return bus
    return bus if boot.bus == _QEMU_DISK_BUS_TO_SPEC[bus] else "auto"


# -- managed disk layout (#701) --------------------------------------------
#
# A node with ``extras.disks`` (validated by ``app.schemas.node.validate_disks``)
# manages its disks by identity: every disk is an object with a stable id and a
# slot/bus/boot assignment taken from that data, never from file names. A node
# without the key is legacy and keeps today's behavior bit-for-bit.

#: A managed disk's data file: ``<disk-id>.qcow2``. The pattern never matches a
#: presentation name (``virtioa.qcow2`` & co.), so the two can never clash.
_QEMU_DISK_ID_FILE_RE = re.compile(r"^[0-9a-f]{32}\.qcow2$")


def disk_slot_letter(slot: int) -> str:
    """The slot letter of a validated slot index (0 = ``a`` … 25 = ``z``)."""
    return chr(ord("a") + int(slot))


def disk_link_name(bus: str, slot: int) -> str:
    """The canonical presentation name of a disk: ``<bus><slot-letter>.qcow2``."""
    return f"{bus}{disk_slot_letter(slot)}.qcow2"


def disk_layout_from_extras(node: dict[str, Any]) -> dict[str, Any] | None:
    """The validated managed disk layout of *node*, or ``None`` for a legacy node.

    A malformed ``extras.disks`` raises :class:`NodeRuntimeError`: the runtime
    never falls back to file-name derivation for a node that declared a layout.
    """
    extras = _node_extras(node)
    raw = extras.get("disks")
    if raw is None:
        return None
    try:
        return validate_disks(raw)
    except ValueError as exc:
        node_name = node.get("name") or node.get("id") or "node"
        raise NodeRuntimeError(f"Invalid extras.disks on node {node_name}: {exc}") from exc


@dataclass(frozen=True)
class ManagedDisk:
    """One attached disk of a managed layout, resolved onto a work directory.

    The disk's data lives in ``file_path`` (``<work_dir>/<disk-id>.qcow2``);
    ``link_path`` is its presentation name, the exact path QEMU's argv uses so
    a migrated node keeps the command line it has today.
    """

    disk_id: str
    spec: QemuDiskSpec
    file_path: Path
    link_path: Path
    boot: bool
    backing: str | None
    size_mib: int | None


def _qemu_disk_name_sort_key(spec: QemuDiskSpec) -> tuple[int, int, str]:
    """The emission-order key of a planned disk: bus and slot parsed from its name.

    Mirrors :func:`discover_qemu_media`'s sort over the presentation names, so a
    managed layout built from a legacy plan emits its drives in the same order
    the node's command line has today even when a boot disk's effective bus
    differs from the bus in its name.
    """
    match = _QEMU_DISK_PATTERN.match(spec.filename)
    bus = match.group(1).lower() if match else spec.bus
    slot = (ord(match.group(2).lower()) - ord("a")) if match else spec.slot_index
    return (_QEMU_BUS_RANK[bus], slot, spec.filename)


def plan_disks_from_layout(
    layout: dict[str, Any], work_dir: Path, images_dir: Path
) -> list[ManagedDisk]:
    """The planned attached disks of a validated managed layout on *work_dir*.

    ``QemuDiskSpec.bus``/``slot_index`` come from the layout data (never from
    the file name), ``filename`` is the presentation (link) name the argv uses,
    and ``base_path`` the resolved backing file, or the disk's own file for a
    blank disk. The single ``boot: true`` disk is the bootindex holder; the
    entries are sorted the way :func:`discover_qemu_media` orders image disks.
    """
    try:
        normalized = validate_disks(layout)
    except ValueError as exc:
        raise NodeRuntimeError(f"Invalid disk layout: {exc}") from exc
    planned: list[ManagedDisk] = []
    for entry in normalized["attached"]:
        disk_id = entry["id"]
        name = entry.get("name") or disk_link_name(entry["bus"], entry["slot"])
        backing = entry.get("backing")
        file_path = work_dir / f"{disk_id}.qcow2"
        spec = QemuDiskSpec(
            bus=entry["bus"],
            slot_letter=disk_slot_letter(entry["slot"]),
            slot_index=entry["slot"],
            base_path=(images_dir / backing) if backing is not None else file_path,
            filename=name,
        )
        planned.append(
            ManagedDisk(
                disk_id=disk_id,
                spec=spec,
                file_path=file_path,
                link_path=work_dir / name,
                boot=bool(entry["boot"]),
                backing=backing,
                size_mib=entry.get("size_mib"),
            )
        )
    planned.sort(key=lambda disk: _qemu_disk_name_sort_key(disk.spec))
    return planned


def _qemu_first_disk(plan: list[tuple[QemuDiskSpec, Any]]) -> QemuDiskSpec | None:
    """The disk ``_build_qemu_storage_args`` gives the bootindex to today."""
    return (
        min(
            (spec for spec, _ in plan),
            key=lambda spec: (spec.slot_index, _QEMU_BUS_RANK[spec.bus], spec.filename),
        )
        if plan
        else None
    )


def qemu_boot_disk_overlay(
    node: dict[str, Any], work_dir: Path, images_dir: Path
) -> Path | None:
    """The disk a node boots from, as its QEMU argv names it (#701).

    A managed node yields the ``boot: true`` disk's presentation path; a legacy
    node the disk today's argv builder gives the bootindex to (``virtioa.qcow2``
    for a single-disk node). ``None`` when a managed layout has no attached disk.
    """
    layout = disk_layout_from_extras(node)
    if layout is not None:
        planned = plan_disks_from_layout(layout, work_dir, images_dir)
        boot = next((disk for disk in planned if disk.boot), None)
        return boot.link_path if boot is not None else None
    image_name = str(node.get("image", "")).strip()
    disks, _ = discover_qemu_media(images_dir, image_name)
    plan = plan_qemu_disks(node, disks)
    first = _qemu_first_disk(plan)
    if first is None:
        return None
    overlay_name = next(name for spec, name in plan if spec == first)
    return work_dir / overlay_name


def _disk_backing_relative(spec: QemuDiskSpec, images_dir: Path) -> str | None:
    """A spec's base file as an images-root-relative path, when it is under the root."""
    try:
        return str(spec.base_path.resolve().relative_to(images_dir.resolve()))
    except (OSError, ValueError):
        return None


def _qcow2_virtual_size_mib(path: Path) -> int | None:
    """The virtual size of the qcow2 at *path* in MiB, or ``None`` when unreadable (#827).

    ``qemu-img info -U`` shares the lock, so this also reads an overlay a
    running node holds — the inventory stays a read-only probe either way.
    """
    if not path.is_file():
        return None
    binary = get_settings().QEMU_IMG_BINARY
    qemu_img = binary if Path(binary).exists() else shutil.which(binary)
    if qemu_img is None:
        return None
    try:
        result = subprocess.run(
            [qemu_img, "info", "-U", "--output=json", str(path)],
            capture_output=True,
            text=True,
            timeout=10,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if result.returncode != 0:
        return None
    try:
        info = json.loads(result.stdout)
    except ValueError:
        return None
    if not isinstance(info, dict):
        return None
    size = info.get("virtual-size")
    if type(size) is not int or size <= 0:
        return None
    return (size // (1024 * 1024)) or None


def _inventory_size_mib(
    recorded: int | None, *candidates: Path, cache: dict[str, int | None] | None = None
) -> int | None:
    """The size an inventory row reports: the recorded one, else the first file that probes.

    Duplicate candidates (a blank disk's file and base path are the same file)
    probe once, and *cache* shares one probe per path across an inventory.
    """
    if recorded is not None:
        return recorded
    for candidate in dict.fromkeys(candidates):
        key = str(candidate)
        if cache is not None and key in cache:
            probed = cache[key]
        else:
            probed = _qcow2_virtual_size_mib(candidate)
            if cache is not None:
                cache[key] = probed
        if probed is not None:
            return probed
    return None


def _managed_disk_view(
    disk: ManagedDisk, *, report_exists: bool, cache: dict[str, int | None] | None = None
) -> dict[str, Any]:
    view: dict[str, Any] = {
        "id": disk.disk_id,
        "bus": disk.spec.bus,
        "slot": disk.spec.slot_index,
        "slot_name": f"{disk.spec.bus}{disk.spec.slot_letter}",
        "boot": disk.boot,
        "backing": disk.backing,
        "size_mib": _inventory_size_mib(
            disk.size_mib, disk.file_path, disk.spec.base_path, cache=cache
        ),
    }
    if report_exists:
        view["exists"] = disk.file_path.is_file()
    return view


def node_disk_inventory(
    node: dict[str, Any], work_dir: Path, images_dir: Path
) -> dict[str, Any]:
    """The local read-only disk inventory of a node (#701).

    A managed node lists its layout — attached disks with existence, detached
    disks, and the work directory's unreferenced disk files as orphans. A
    legacy node derives its view from the image media and today's planner,
    without creating anything. Never writes.
    """
    probed_sizes: dict[str, int | None] = {}
    layout = disk_layout_from_extras(node)
    if layout is not None:
        planned = plan_disks_from_layout(layout, work_dir, images_dir)
        referenced = {disk.link_path.name for disk in planned}
        referenced.update(f"{disk.disk_id}.qcow2" for disk in planned)
        referenced.update(f"{entry['id']}.qcow2" for entry in layout["detached"])
        orphans = _work_dir_disk_orphans(work_dir, referenced)
        return {
            "layout": "managed",
            "mode": layout["mode"],
            "attached": [_managed_disk_view(disk, report_exists=True, cache=probed_sizes) for disk in planned],
            "detached": [
                {
                    "id": entry["id"],
                    "backing": entry.get("backing"),
                    "size_mib": _inventory_size_mib(
                        entry.get("size_mib"),
                        work_dir / f"{entry['id']}.qcow2",
                        *([images_dir / entry["backing"]] if entry.get("backing") else []),
                        cache=probed_sizes,
                    ),
                    "exists": (work_dir / f"{entry['id']}.qcow2").is_file(),
                }
                for entry in layout["detached"]
            ],
            "orphans": orphans,
        }

    image_name = str(node.get("image", "")).strip()
    disks, _ = discover_qemu_media(images_dir, image_name)
    plan = plan_qemu_disks(node, disks)
    first = _qemu_first_disk(plan)
    attached = [
        {
            "id": None,
            "bus": spec.bus,
            "slot": spec.slot_index,
            "slot_name": f"{spec.bus}{spec.slot_letter}",
            "boot": spec == first,
            "backing": _disk_backing_relative(spec, images_dir),
            # #827: legacy disks carry no recorded size, so probe the overlay
            # (readable under a running node via -U), else the backing image.
            "size_mib": _inventory_size_mib(None, work_dir / overlay_name, spec.base_path, cache=probed_sizes),
            "exists": (work_dir / overlay_name).is_file(),
        }
        for spec, overlay_name in plan
    ]
    return {
        "layout": "legacy",
        "mode": "single" if len(plan) < 2 else "multi",
        "attached": attached,
        "detached": [],
        "orphans": _work_dir_disk_orphans(work_dir, {name for _, name in plan}),
    }


def _work_dir_disk_orphans(work_dir: Path, referenced: set[str]) -> list[str]:
    """Work-directory disk files (or links) no plan references, sorted by name."""
    if not work_dir.is_dir():
        return []
    orphans: list[str] = []
    try:
        entries = list(work_dir.iterdir())
    except OSError:
        return []
    for entry in entries:
        if entry.name in referenced:
            continue
        if _QEMU_DISK_PATTERN.fullmatch(entry.name) or _QEMU_DISK_ID_FILE_RE.fullmatch(entry.name):
            orphans.append(entry.name)
    return sorted(orphans)


def remote_disk_inventory(node: dict[str, Any]) -> dict[str, Any]:
    """The layout-only disk inventory of a node placed on another compute host.

    The controller cannot see that host's work directory, so nothing local is
    probed: no file existence, no orphans — only the recorded layout data. A
    legacy remote node has no recorded layout, so its view is empty with a note.
    """
    layout = disk_layout_from_extras(node)
    if layout is None:
        return {
            "layout": "legacy",
            "mode": None,
            "attached": [],
            "detached": [],
            "orphans": [],
            "note": (
                "This node runs on another compute host and keeps legacy "
                "file-named disks there; its disk layout is not recorded."
            ),
        }
    return {
        "layout": "managed",
        "mode": layout["mode"],
        "attached": [
            {
                "id": entry["id"],
                "bus": entry["bus"],
                "slot": entry["slot"],
                "slot_name": f"{entry['bus']}{disk_slot_letter(entry['slot'])}",
                "boot": entry["boot"],
                "backing": entry.get("backing"),
                "size_mib": entry.get("size_mib"),
            }
            for entry in layout["attached"]
        ],
        "detached": [
            {
                "id": entry["id"],
                "backing": entry.get("backing"),
                "size_mib": entry.get("size_mib"),
            }
            for entry in layout["detached"]
        ],
        "orphans": [],
    }


def _qemu_drive_path(path: Path) -> str:
    """A file path inside a ``-drive file=`` option, where QEMU reads a comma as an option separator."""
    return str(path).replace(",", ",,")

def iter_qemu_media_candidates(
    images_dir: Path, image_name: str, *, iso: bool = False,
) -> Iterator[Path]:
    """Every ``*.qcow2`` disk, or ``*.iso`` file, under ``images_dir/qemu/<image_name>``.

    An existing overlay can be backed by a file that ``discover_qemu_media`` no longer picks,
    so listing and reference tracking cover all of them.
    """
    if not image_name:
        return
    directory = images_dir / "qemu" / image_name
    yield from _qemu_media_files(directory, ".iso" if iso else ".qcow2", first="cdrom.iso" if iso else "hda.qcow2")


def _resolve_qemu_media(images_dir: Path, image_name: str, *, iso: bool = False) -> Path | None:
    return next(iter_qemu_media_candidates(images_dir, image_name, iso=iso), None)


def _extract_boot_order_from_qemu_options(qemu_options: str) -> str:
    if not qemu_options:
        return ""
    try:
        tokens = shlex.split(qemu_options)
    except ValueError:
        return ""
    last_order = ""
    for index, token in enumerate(tokens):
        if token == "-boot" and index + 1 < len(tokens):
            arg = tokens[index + 1]
        elif token.startswith("-boot="):
            arg = token.split("=", 1)[1]
        else:
            continue
        extracted = ""
        for part in arg.split(","):
            if part.startswith("order="):
                extracted = part.split("=", 1)[1].strip()
                break
        else:
            if "=" not in arg:
                extracted = arg.strip()
        if extracted:
            last_order = extracted
    return last_order


def _boot_argument_without_order(boot_argument: str) -> str | None:
    """A ``-boot`` argument without its boot-order keys; ``None`` when nothing remains.

    QEMU reads ``order=`` and ``once=`` parts, and a part without ``=`` (the legacy
    ``-boot dc`` spelling), as the boot order. The other parts — ``menu=``, ``splash=``,
    ``splash-time=``, ``reboot-timeout=``, ``strict=`` — are independent keys that stay.
    """
    kept = [
        part
        for part in boot_argument.split(",")
        if part and "=" in part and not part.startswith(("order=", "once="))
    ]
    return ",".join(kept) if kept else None


def _without_boot_option(qemu_options: str) -> str:
    """``qemu_options`` without the boot-order keys of ``-boot``, for a command that orders boot with bootindex.

    Only the order leaves, so the other ``-boot`` keys survive — a ``-boot order=dc,menu=on``
    becomes ``-boot menu=on`` — and a ``-boot`` that held nothing but an order is dropped,
    in both the ``-boot order=dc`` and ``-boot=order=dc`` spellings.
    """
    try:
        tokens = shlex.split(qemu_options)
    except ValueError:
        return qemu_options
    kept: list[str] = []
    index = 0
    while index < len(tokens):
        token = tokens[index]
        if token == "-boot":
            if index + 1 < len(tokens) and not tokens[index + 1].startswith("-"):
                value = _boot_argument_without_order(tokens[index + 1])
                if value is not None:
                    kept += ["-boot", value]
                index += 2
            else:
                # A -boot without a value is malformed; drop it instead of eating the next flag.
                index += 1
        elif token.startswith("-boot="):
            value = _boot_argument_without_order(token.split("=", 1)[1])
            if value is not None:
                kept.append(f"-boot={value}")
            index += 1
        else:
            kept.append(token)
            index += 1
    return " ".join(shlex.quote(token) for token in kept)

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
    """Whether a node opted into the per-lab management attachment (#287)."""
    return is_mgmt_access_enabled(_node_extras(node))


def _mgmt_host_octet(node_id: int) -> int:
    """A node's preferred ``mgmt0`` host octet: its number, folded into the range.

    The bridge gateway keeps ``.1``, and ``.0`` and ``.255`` are the network
    and broadcast addresses, so 250 octets are left.
    """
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
    "ssh": 22,
    "http": 80,
    "https": 443,
}


def _range_from_setting(key: str, default_lo: int, default_hi: int) -> tuple[int, int]:
    """Read ``key`` as a ``lo-hi`` range.

    Read defensively off the settings object (tests stub it with
    SimpleNamespace namespaces that may omit the range keys) and fall back
    to the defaults documented in config.py.
    """
    raw = str(getattr(get_settings(), key, "") or "").strip()
    try:
        lo_text, hi_text = raw.split("-", 1)
        return int(lo_text), int(hi_text)
    except ValueError:
        return default_lo, default_hi


def _console_port_range(console_mode: str) -> tuple[int, int]:
    """Public host-port range for a console mode (#276), as (lo, hi)."""
    key, default_lo, default_hi = _CONSOLE_PORT_RANGE_SETTINGS.get(
        console_mode, _CONSOLE_PORT_RANGE_SETTINGS["telnet"]
    )
    return _range_from_setting(key, default_lo, default_hi)


def _port_forward_range() -> tuple[int, int]:
    """Public host-port range of port forwards without a console role."""
    return _range_from_setting("PORT_FORWARD_RANGE", 40001, 45000)


def _parse_qemu_major_version(qemu_binary: str, qemu_version: str = "") -> int | None:
    version_text = str(qemu_version or "").strip()
    if not version_text:
        version_text = qemu_versions._cached_binary_version(qemu_binary)
    if not version_text or version_text == "unknown":
        return None
    head = version_text.split(".", 1)[0]
    return int(head) if head.isascii() and head.isdigit() else None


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
    # #698 — refuse spellings QEMU itself rejects (``-accel=kvm``) here, where
    # the caller can name the node's template, instead of letting QEMU fail
    # the launch with a bare "invalid option". Existing nodes keep the
    # qemu_options copied at creation, so this also diagnoses them after the
    # originating template is fixed. Local import: template_service imports
    # this module lazily too.
    from app.services.template_service import qemu_options_problem

    problem = qemu_options_problem(extra_str)
    if problem is not None:
        raise ValueError(problem)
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


def _default_qmp_client(
    socket_path: str,
    command: str,
    *,
    timeout: float = 2.0,
    expected_pid: int | None = None,
    expected_create_time: float | None = None,
) -> dict:
    """Connect to a QEMU QMP socket, send `command`, and return the parsed response.

    Performs a minimal QMP handshake (read greeting, send qmp_capabilities, send command).
    Raises FileNotFoundError or OSError when the socket is missing/unreachable.
    """
    return _qmp_send_with_args(
        socket_path,
        command,
        None,
        timeout=timeout,
        expected_pid=expected_pid,
        expected_create_time=expected_create_time,
    )


def _qmp_send_with_args(
    socket_path: str,
    command: str,
    arguments: dict[str, Any] | None,
    *,
    timeout: float = 2.0,
    expected_pid: int | None = None,
    expected_create_time: float | None = None,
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
    deadline = time.monotonic() + max(0.001, timeout)

    def _set_timeout() -> None:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise socket.timeout("QMP response timed out")
        sock.settimeout(remaining)

    try:
        _set_timeout()
        sock.connect(socket_path)
        _verify_unix_process_peer(
            sock, expected_pid, expected_create_time, "QMP socket", socket_path
        )
        buffer = b""

        def _read_line() -> dict:
            nonlocal buffer
            while b"\n" not in buffer:
                _set_timeout()
                chunk = sock.recv(4096)
                if not chunk:
                    raise OSError("qmp socket closed during read")
                buffer += chunk
            line, _, buffer = buffer.partition(b"\n")
            return json.loads(line.decode("utf-8"))

        # Greeting (QMP banner)
        _read_line()
        _set_timeout()
        sock.sendall(json.dumps({"execute": "qmp_capabilities"}).encode("utf-8") + b"\n")
        _read_line()
        payload: dict[str, Any] = {"execute": command}
        if arguments:
            payload["arguments"] = arguments
        _set_timeout()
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
        if node.get("type") == "qemu":
            runtime = self._start_qemu_node(lab_data, node)
        elif node.get("type") == "docker":
            if _mgmt_access_enabled(node):
                with self._mgmt_address_lock(lab_id, node_id):
                    runtime = self._start_docker_node(lab_data, node)
            else:
                runtime = self._start_docker_node(lab_data, node)
        elif node.get("type") in ("iol", "iou"):
            runtime, iol_record = self._start_iol_node(lab_data, node)
        elif node.get("type") == "dynamips":
            runtime = self._start_dynamips_node(lab_data, node)
        else:
            raise NodeRuntimeError(f"Unsupported node type: {node.get('type')}")

        runtime["quota_cpu"] = quota_cpu
        runtime["quota_ram"] = quota_ram
        self._record_transition(lab_id, node_id)
        with self._lock:
            self._registry[key] = runtime
            self._observed_inactive.discard(key)
        with _mgmt_sync_lock:
            _mgmt_starting.discard((lab_id, node_id))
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
                    # Lab deletion removes the node's disks and retained backups with it (#694).
                    cluster.run_operation("wipe", lab_data, entry, purge=True)
                else:
                    cluster.run_operation("stop", lab_data, entry)
            return
        with self._node_lifecycle_lock(lab_id, node_id):
            self._stop_node(lab_data, lab_id, node_id, confirm_stopped=confirm_stopped)
        self._note_local_change(lab_id, node_id, wiped=False)

    def prestop_node(self, lab_data: dict[str, Any], node_id: int) -> None:
        """Stop a node for a delete preflight while preserving all node data."""
        lab_id = self._lab_id(lab_data)
        entry = self._routed(lab_data, node_id)
        if entry is not None:
            self._cluster().run_operation("prestop", lab_data, entry)
            return
        with self._node_lifecycle_lock(lab_id, node_id):
            self._stop_node(lab_data, lab_id, node_id, confirm_stopped=False, allow_cleanup_pending=True)
        self._note_local_change(lab_id, node_id, wiped=False)

    def _stop_node(
        self, lab_data: dict[str, Any], lab_id: str, node_id: int, *, confirm_stopped: bool,
        allow_cleanup_pending: bool = False,
    ) -> None:
        runtime = self._runtime_record(lab_id, node_id, include_stopped=True, require_valid=True)
        if runtime and not confirm_stopped and runtime.get("lab_cleanup_pending") and not allow_cleanup_pending:
            raise NodeRuntimeError("Retry the pending lab deletion to finish node cleanup.")
        if (confirm_stopped or allow_cleanup_pending) and runtime and runtime.get("kind") == "qemu":
            nodes = lab_data.get("nodes") if isinstance(lab_data.get("nodes"), dict) else {}
            node = nodes.get(str(node_id)) if isinstance(nodes.get(str(node_id)), dict) else {}
            observed = self._find_orphan_qemu_runtime(
                lab_id, node_id, node, recorded_runtime=runtime
            )
            if observed and (
                observed.get("pid") != runtime.get("pid")
                or observed.get("pid_create_time") != runtime.get("pid_create_time")
            ):
                # The registry record describes an earlier process generation.
                # Stop the live owner before any destructive cleanup can touch disks.
                runtime = {**runtime, **observed}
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
        if runtime and not confirm_stopped and not allow_cleanup_pending:
            runtime = self._runtime_record(lab_id, node_id, require_valid=True)
        if not runtime:
            if confirm_stopped and str(node_id) not in (lab_data.get("nodes") or {}):
                if (self._work_dir(lab_id, node_id) / "dynamips.json").exists():
                    raise NodeRuntimeError("The Dynamips node has no verified runtime record. Resolve its hypervisor state before retrying.")
                return
            node = self._node_data(lab_data, node_id)
            if node.get("type") == "qemu":
                # Startup reconciliation depends on the lab catalog and persisting
                # an adopted record. Destructive cleanup needs a direct, scoped
                # process observation because the catalog may already be staged.
                runtime = self._find_orphan_qemu_runtime(lab_id, node_id, node)
            if runtime:
                pass
            else:
                if confirm_stopped:
                    if (self._work_dir(lab_id, node_id) / "dynamips.json").exists():
                        raise NodeRuntimeError("The Dynamips node has no verified runtime record. Resolve its hypervisor state before retrying.")
                    if str(node_id) not in (lab_data.get("nodes") or {}):
                        return
                if confirm_stopped and node.get("type") == "dynamips":
                    self._delete_dynamips_vm_artifacts(lab_id, node_id, self._dynamips_cleanup_anchor(lab_id, node_id))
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
        if kind == "qemu":
            self._stop_qemu_runtime(runtime, **stop_options)
        elif kind == "docker":
            self._stop_docker_runtime(runtime, **stop_options)
        elif kind == "iol":
            self._stop_iol_runtime(runtime, **stop_options)
        elif kind == "dynamips":
            self._stop_dynamips_runtime(runtime, **stop_options)
            if confirm_stopped:
                self._delete_dynamips_vm_artifacts(lab_id, node_id, runtime)
        elif confirm_stopped:
            raise NodeRuntimeError("The node runtime cannot be identified for cleanup.")

        if (confirm_stopped or allow_cleanup_pending) and kind == "qemu":
            nodes = lab_data.get("nodes") if isinstance(lab_data.get("nodes"), dict) else {}
            node = nodes.get(str(node_id)) if isinstance(nodes.get(str(node_id)), dict) else {}
            if self._find_orphan_qemu_runtime(
                lab_id, node_id, node, recorded_runtime=runtime
            ) is not None:
                raise NodeRuntimeError(
                    "A QEMU process still matches this node after shutdown; node data was preserved."
                )

        if kind == "iol" and runtime.get("work_dir") is not None:
            self._reconcile_iol_runtime_source(self._work_dir(lab_id, node_id), runtime)
        self._delete_runtime(lab_id, node_id)

    def capture_iol_snapshot(self, lab_data: dict[str, Any], node_id: int) -> None:
        lab_id = self._lab_id(lab_data)
        entry = self._routed(lab_data, node_id)
        if entry is not None:
            with self._node_lifecycle_lock(lab_id, node_id), self._cluster_errors():
                self._cluster().run_operation("iol_snapshot", lab_data, entry)
            return
        node = self._node_data(lab_data, node_id)
        if node.get("type") not in ("iol", "iou"):
            raise NodeRuntimeError("IOL snapshots are available only for IOL/IOU nodes.")
        try:
            self.capture_nvram_recovery_point(lab_data, node_id)
        except NvramRecoveryError as exc:
            raise NodeRuntimeError(str(exc)) from exc

    def open_iol_snapshot(self, lab_data: dict[str, Any], node_id: int) -> BinaryIO:
        lab_id = self._lab_id(lab_data)
        entry = self._routed(lab_data, node_id)
        if entry is not None:
            with self._cluster_errors():
                return self._cluster().open_iol_snapshot(lab_data, entry)
        node = self._node_data(lab_data, node_id)
        if node.get("type") not in ("iol", "iou"):
            raise NodeRuntimeError("IOL snapshots are available only for IOL/IOU nodes.")
        try:
            with self._node_lifecycle_lock(lab_id, node_id):
                return self._local_nvram_engine(lab_data, node_id).open_legacy_active()
        except NvramRecoveryError as exc:
            raise NodeRuntimeError(
                "No valid IOL snapshot is available. Capture a snapshot while the node is stopped."
            ) from exc

    # -- node configuration snapshots (#695) ----------------------------

    def capture_config_snapshot(self, lab_data: dict[str, Any], node_id: int) -> None:
        """Capture a stopped node's NVRAM snapshot (IOL/IOU or Dynamips)."""
        node = self._node_data(lab_data, node_id)
        node_type = node.get("type")
        if node_type in ("iol", "iou"):
            self.capture_iol_snapshot(lab_data, node_id)
            return
        if node_type != "dynamips":
            raise NodeRuntimeError("Configuration snapshots are available only for IOL/IOU or Dynamips nodes.")

        lab_id = self._lab_id(lab_data)
        entry = self._routed(lab_data, node_id)
        if entry is not None:
            with self._node_lifecycle_lock(lab_id, node_id), self._cluster_errors():
                self._cluster().run_operation("nvram_snapshot", lab_data, entry)
            return
        try:
            self.capture_nvram_recovery_point(lab_data, node_id)
        except NvramRecoveryError as exc:
            raise NodeRuntimeError(str(exc)) from exc

    def open_config_snapshot(self, lab_data: dict[str, Any], node_id: int) -> tuple[BinaryIO, str]:
        """Open a node's NVRAM snapshot for streaming; returns (handle, filename)."""
        node = self._node_data(lab_data, node_id)
        node_type = node.get("type")
        if node_type in ("iol", "iou"):
            return self.open_iol_snapshot(lab_data, node_id), f"node-{node_id}-iol-snapshot.tar"
        if node_type != "dynamips":
            raise NodeRuntimeError("Configuration snapshots are available only for IOL/IOU or Dynamips nodes.")
        lab_id = self._lab_id(lab_data)
        entry = self._routed(lab_data, node_id)
        if entry is not None:
            with self._cluster_errors():
                handle = self._cluster().open_config_snapshot(lab_data, entry)
            return handle, f"node-{node_id}-dynamips-snapshot.tar"
        try:
            with self._node_lifecycle_lock(lab_id, node_id):
                handle = self._local_nvram_engine(lab_data, node_id).open_legacy_active()
        except NvramRecoveryError as exc:
            if exc.code in ("point_not_found", "invalid_archive"):
                raise NodeRuntimeError(
                    "No valid Dynamips snapshot is available. Capture a snapshot while the node is stopped."
                ) from exc
            raise NodeRuntimeError(str(exc)) from exc
        return handle, f"node-{node_id}-dynamips-snapshot.tar"

    # -- NVRAM recovery point history (#796) ----------------------------

    @staticmethod
    def _lab_revision(lab_data: dict[str, Any]) -> int:
        """Machine-owned optimistic-concurrency revision (``meta.revision``, #245)."""
        meta = lab_data.get("meta")
        if not isinstance(meta, dict):
            return 0
        try:
            return int(meta.get("revision") or 0)
        except (TypeError, ValueError):
            return 0

    def capture_nvram_recovery_point(
        self, lab_data: dict[str, Any], node_id: int, label: str | None = None
    ) -> dict[str, Any]:
        lab_id = self._lab_id(lab_data)
        entry = self._routed(lab_data, node_id)
        if entry is not None:
            with self._node_lifecycle_lock(lab_id, node_id), self._cluster_errors():
                return self._cluster().nvram_recovery_operation(
                    lab_data, entry, "capture", label=label
                )
        with self._node_lifecycle_lock(lab_id, node_id):
            engine = self._local_nvram_engine(
                lab_data, node_id, require_stopped=True, write_source=True
            )
            return engine.capture(label)

    def list_nvram_recovery_points(self, lab_data: dict[str, Any], node_id: int) -> list[dict[str, Any]]:
        lab_id = self._lab_id(lab_data)
        entry = self._routed(lab_data, node_id)
        if entry is not None:
            with self._node_lifecycle_lock(lab_id, node_id), self._cluster_errors():
                result = self._cluster().nvram_recovery_operation(lab_data, entry, "list")
            return result["points"]
        with self._node_lifecycle_lock(lab_id, node_id):
            return self._local_nvram_engine(lab_data, node_id).list()

    def open_nvram_recovery_point(
        self, lab_data: dict[str, Any], node_id: int, name: str
    ) -> tuple[BinaryIO, str]:
        lab_id = self._lab_id(lab_data)
        entry = self._routed(lab_data, node_id)
        if entry is not None:
            # The agent spools the bounded stream before answering, so the
            # lock is released before the caller reads a single byte.
            with self._node_lifecycle_lock(lab_id, node_id), self._cluster_errors():
                return self._cluster().open_nvram_recovery_point(lab_data, entry, name)
        with self._node_lifecycle_lock(lab_id, node_id):
            opened = self._local_nvram_engine(lab_data, node_id).open(name)
        # Engine opens return the verified point wrapper; hand the caller the
        # raw archive stream they own and close.
        return getattr(opened, "handle", opened), f"node-{node_id}-nvram-recovery-{name}"

    def delete_nvram_recovery_point(self, lab_data: dict[str, Any], node_id: int, name: str) -> None:
        lab_id = self._lab_id(lab_data)
        entry = self._routed(lab_data, node_id)
        if entry is not None:
            with self._node_lifecycle_lock(lab_id, node_id), self._cluster_errors():
                self._cluster().nvram_recovery_operation(lab_data, entry, "delete", name=name)
            return
        with self._node_lifecycle_lock(lab_id, node_id):
            self._local_nvram_engine(lab_data, node_id).delete(name)

    def compare_nvram_recovery_points(
        self, lab_data: dict[str, Any], node_id: int, left: str, right: str
    ) -> dict[str, Any]:
        lab_id = self._lab_id(lab_data)
        entry = self._routed(lab_data, node_id)
        if entry is not None:
            with self._node_lifecycle_lock(lab_id, node_id), self._cluster_errors():
                return self._cluster().nvram_recovery_operation(
                    lab_data, entry, "compare", left=left, right=right
                )
        with self._node_lifecycle_lock(lab_id, node_id):
            return self._local_nvram_engine(lab_data, node_id).compare(left, right)

    def review_nvram_recovery_restore(
        self, lab_data: dict[str, Any], node_id: int, name: str, acknowledge_mismatch: bool = False
    ) -> dict[str, Any]:
        lab_id = self._lab_id(lab_data)
        entry = self._routed(lab_data, node_id)
        if entry is not None:
            with self._node_lifecycle_lock(lab_id, node_id), self._cluster_errors():
                return self._cluster().nvram_recovery_operation(
                    lab_data, entry, "review", name=name,
                    acknowledge_mismatch=acknowledge_mismatch,
                )
        with self._node_lifecycle_lock(lab_id, node_id):
            engine = self._local_nvram_engine(lab_data, node_id, require_stopped=True)
            return engine.review(name, acknowledge_mismatch=acknowledge_mismatch)

    def restore_nvram_recovery_point(
        self,
        lab_data: dict[str, Any],
        node_id: int,
        name: str,
        review_digest: str,
        acknowledge_mismatch: bool = False,
    ) -> dict[str, Any]:
        lab_id = self._lab_id(lab_data)
        entry = self._routed(lab_data, node_id)
        if entry is not None:
            with self._node_lifecycle_lock(lab_id, node_id), self._cluster_errors():
                return self._cluster().nvram_recovery_operation(
                    lab_data, entry, "restore", name=name, review_digest=review_digest,
                    acknowledge_mismatch=acknowledge_mismatch,
                )
        with self._node_lifecycle_lock(lab_id, node_id):
            engine = self._local_nvram_engine(lab_data, node_id, require_stopped=True)
            return engine.restore(
                name, review_digest, acknowledge_mismatch=acknowledge_mismatch
            )

    def _local_nvram_engine(
        self,
        lab_data: dict[str, Any],
        node_id: int,
        require_stopped: bool = False,
        write_source: bool = False,
    ) -> "NvramRecoveryEngine":
        """Build the local NVRAM recovery engine for one node.

        Resolves the runtime record and reconciles the launch source,
        refusing running/incomplete state before any mutation when
        ``require_stopped``. ``write_source`` publishes the reconciled
        source marker (capture only); every other operation reconciles
        read-only.
        """
        from app.services.node_nvram_recovery import NvramRecoveryEngine

        lab_id = self._lab_id(lab_data)
        node = {**self._node_data(lab_data, node_id), "id": node_id}
        # Raw nodes may predate templates; the node type is the stable fallback identity.
        if not str(node.get("template") or "").strip():
            node["template"] = str(node.get("type") or "").strip() or "default"
        work_dir = self._work_dir(lab_id, node_id)
        runtime = self._runtime_record(
            lab_id, node_id, include_stopped=True, require_valid=True
        )
        node_type = node.get("type")
        if node_type in ("iol", "iou"):
            adapter = self._iol_nvram_adapter(work_dir, runtime, require_stopped, write_source)
        elif node_type == "dynamips":
            adapter = self._dynamips_nvram_adapter(
                lab_id, node_id, work_dir, node, runtime, require_stopped, write_source
            )
        else:
            raise NvramRecoveryError(
                "unsupported",
                "NVRAM recovery points are available only for IOL/IOU or Dynamips nodes.",
                status=422,
            )
        return NvramRecoveryEngine(
            work_dir,
            lab_id,
            node,
            adapter,
            lab_revision=self._lab_revision(lab_data),
        )

    def _iol_nvram_adapter(
        self,
        work_dir: Path,
        runtime: dict[str, Any] | None,
        require_stopped: bool,
        write_source: bool,
    ) -> "IolNvramAdapter":
        from app.services.runtime.iol import IolError, IolLauncher
        from app.services.runtime.iol_nvram_adapter import IolNvramAdapter

        if require_stopped and runtime and runtime.get("lab_cleanup_pending"):
            raise NvramRecoveryError(
                "lab_cleanup_pending",
                "Retry the pending lab deletion before capturing this node.",
                status=409,
            )
        if require_stopped and runtime and runtime.get("iol_start_incomplete"):
            raise NvramRecoveryError(
                "iol_start_incomplete",
                "A previous IOL launch did not complete. Stop the node to confirm "
                "cleanup before capturing a snapshot.",
                status=409,
            )
        if require_stopped and runtime and self._iol_pid_running(
            runtime.get("pid"), runtime.get("pid_create_time")
        ):
            raise NvramRecoveryError(
                "node_running",
                "The IOL node must be stopped before capturing a snapshot.",
                status=409,
            )
        try:
            if (
                runtime
                and runtime.get("kind") == "iol"
                and runtime.get("work_dir") is not None
            ):
                if write_source:
                    source, _ = IolLauncher.publish_runtime_source(work_dir, runtime)
                else:
                    source = IolLauncher.runtime_source(work_dir, runtime)
            else:
                source = IolLauncher.read_source(work_dir)
        except IolError as exc:
            raise NvramRecoveryError("source_unavailable", str(exc)) from exc
        if require_stopped and self._iol_pid_running(source.pid, source.pid_create_time):
            raise NvramRecoveryError(
                "node_running",
                "The IOL node must be stopped before capturing a snapshot.",
                status=409,
            )
        return IolNvramAdapter(work_dir, source)

    def _iol_pid_running(self, pid: int | None, pid_create_time: float | None) -> bool:
        if not pid:
            return False
        # Verification failures (NodeRuntimeError/psutil.Error) propagate
        # unchanged; only a confirmed live process means "running".
        return self._cleanup_process(pid, pid_create_time) is not None

    def _dynamips_nvram_adapter(
        self,
        lab_id: str,
        node_id: int,
        work_dir: Path,
        node: dict[str, Any],
        runtime: dict[str, Any] | None,
        require_stopped: bool,
        write_source: bool,
    ) -> "DynamipsNvramAdapter":
        """Resolve (and optionally publish) the Dynamips launch source."""
        from app.services.runtime import dynamips as dynamips_mod
        from app.services.runtime.dynamips import DynamipsError, DynamipsLauncher
        from app.services.runtime.dynamips_snapshot import (
            DynamipsSnapshotError,
            DynamipsSnapshotStore,
            DynamipsSource,
        )
        from app.services.runtime.dynamips_nvram_adapter import DynamipsNvramAdapter

        launcher = DynamipsLauncher.instance()
        try:
            source = DynamipsSnapshotStore.read_source(work_dir)
            if runtime and runtime.get("vm_name"):
                anchor = runtime
            else:
                anchor = self._dynamips_sidecar(
                    lab_id, node_id, source.vm_name if source else None
                )
            if anchor and anchor.get("vm_name"):
                platform = str(anchor["platform"])
                vm_name = str(anchor["vm_name"])
                vm_id = int(anchor["vm_id"]) if anchor.get("vm_id") is not None else None
                workspace = str(anchor.get("workspace") or (source.workspace if source else "."))
                port = anchor.get("hypervisor_port")
                pid = anchor.get("hypervisor_pid")
                if (
                    require_stopped
                    and port is not None
                    and launcher.vm_running_state(vm_name, port, pid) is not False
                ):
                    raise NvramRecoveryError(
                        "node_running",
                        "The Dynamips node must be stopped before capturing a snapshot.",
                        status=409,
                    )
            elif source is not None:
                platform, vm_name, vm_id = source.platform, source.vm_name, source.vm_id
                workspace = source.workspace
                if (
                    require_stopped
                    and source.hypervisor_port is not None
                    and launcher.vm_running_state(
                        vm_name, source.hypervisor_port, source.hypervisor_pid
                    )
                    is not False
                ):
                    raise NvramRecoveryError(
                        "node_running",
                        "The Dynamips node must be stopped before capturing a snapshot.",
                        status=409,
                    )
            else:
                if (
                    require_stopped
                    and runtime
                    and launcher.quota_liveness(runtime) is not False
                ):
                    raise NvramRecoveryError(
                        "node_running",
                        "The Dynamips node must be stopped before capturing a snapshot.",
                        status=409,
                    )
                platform = DynamipsLauncher._resolve_platform(
                    self._dynamips_template_for_node(node)
                )
                vm_name = DynamipsLauncher._vm_name(lab_id, node_id)
                vm_id = None
                workspace = "."
            reconciled = DynamipsSource(
                workspace=workspace,
                platform=platform,
                vm_name=vm_name,
                vm_id=vm_id,
                hypervisor_port=int(anchor.get("hypervisor_port")) if anchor and anchor.get("hypervisor_port") else source.hypervisor_port if source else None,
                hypervisor_pid=int(anchor.get("hypervisor_pid")) if anchor and anchor.get("hypervisor_pid") else source.hypervisor_pid if source else None,
            )
            if write_source and source != reconciled:
                DynamipsSnapshotStore.publish_source(work_dir, reconciled)
        except (DynamipsError, DynamipsSnapshotError) as exc:
            raise NvramRecoveryError("source_unavailable", str(exc)) from exc
        return DynamipsNvramAdapter(
            work_dir, dynamips_mod._DYNAMIPS_VM_ROOT, reconciled
        )

    # -- node configuration backups (#428) ------------------------------

    @staticmethod
    def _config_capabilities(node: dict[str, Any]) -> dict[str, str]:
        """The node's declared startup-config axes (#693), or all ``none``."""
        from app.services.template_service import ConfigCapabilities, TemplateService

        capabilities_map = TemplateService().config_capabilities_map()
        template_key = str(node.get("template") or "").strip()
        template_type = str(node.get("type") or "").strip().lower()
        if template_type == "iou":
            template_type = "iol"
        caps = capabilities_map.get((template_type, template_key), ConfigCapabilities())
        return caps.as_dict()

    def _config_backup_node(self, lab_data: dict[str, Any], node_id: int) -> dict[str, Any]:
        """The node for a config-backup operation, refusing unsupported types."""
        node = self._node_data(lab_data, node_id)
        if str(node.get("type") or "") != "qemu":
            raise ConfigBackupError(
                "config_backup_unsupported",
                "Configuration backups are not supported for this node type: "
                "its configuration does not live on a disk the platform can read.",
                status=422,
            )
        return node

    def _config_backup_recipe(self, node: dict[str, Any]) -> "ConfigBackupRecipe | None":
        """The recipe the node's CURRENT template declares, or ``None``.

        Resolved server-side at capture time; never snapshotted into the
        node's own data, so a recipe fix applies to the next backup.
        """
        from app.services.template_service import TemplateError, TemplateService

        template_key = str(node.get("template") or "").strip()
        if not template_key:
            return None
        try:
            return TemplateService().config_backup_recipe("qemu", template_key)
        except TemplateError as exc:
            raise NodeRuntimeError(str(exc)) from exc

    def capture_config_backup(self, lab_data: dict[str, Any], node_id: int) -> dict[str, Any]:
        """Back up the node's declared persisted configuration (#428).

        Running nodes are captured through a QMP point-in-time copy
        (crash-consistent); stopped nodes are read with a read-only guestfish
        session on their effective disk. Returns the archive's manifest.
        """
        lab_id = self._lab_id(lab_data)
        entry = self._routed(lab_data, node_id)
        if entry is not None:
            with self._node_lifecycle_lock(lab_id, node_id), self._cluster_errors():
                result = self._cluster().run_operation("config_backup", lab_data, entry)
            keys = (
                "version", "lab", "node_id", "node_name", "template", "image", "method",
                "consistency", "source_disk", "captured_at", "recipe", "files", "notes",
                "name", "digest",
            )
            return {
                key: result[key] for key in keys if isinstance(result, dict) and key in result
            }
        with self._node_lifecycle_lock(lab_id, node_id):
            node = self._config_backup_node(lab_data, node_id)
            recipe = self._config_backup_recipe(node)
            if recipe is None:
                raise ConfigBackupError(
                    "config_backup_unsupported",
                    f"Template {node.get('template') or '<none>'} declares no "
                    "config_backup recipe, so the node's persisted configuration "
                    "cannot be backed up.",
                    status=422,
                )
            runtime = self._runtime_record(
                lab_id, node_id, include_stopped=True, require_valid=True
            )
            if runtime and runtime.get("lab_cleanup_pending"):
                raise NodeRuntimeError("Retry the pending lab deletion before capturing this node.")
            running = self._runtime_record(lab_id, node_id) is not None
            work_dir = self._work_dir(lab_id, node_id)
            return ConfigBackupEngine().capture(
                self.settings.TMP_DIR / lab_id, work_dir, node, recipe, running
            )

    def list_config_backups(
        self, lab_data: dict[str, Any], node_id: int
    ) -> list[dict[str, Any]]:
        """The node's published configuration backups, newest first."""
        lab_id = self._lab_id(lab_data)
        entry = self._routed(lab_data, node_id)
        if entry is not None:
            with self._cluster_errors():
                return self._cluster().query("config_backups", entry, lab=lab_data)
        node = self._config_backup_node(lab_data, node_id)
        return list_config_backup_archives(self._work_dir(lab_id, node_id))

    def open_config_backup(self, lab_data: dict[str, Any], node_id: int, name: str) -> BinaryIO:
        """Open one published backup for streaming; the caller owns the handle."""
        lab_id = self._lab_id(lab_data)
        entry = self._routed(lab_data, node_id)
        if entry is not None:
            with self._cluster_errors():
                return self._cluster().open_config_backup(lab_data, entry, name)
        with self._node_lifecycle_lock(lab_id, node_id):
            self._config_backup_node(lab_data, node_id)
            return open_config_backup_archive(self._work_dir(lab_id, node_id), name)

    def diff_config_backups(
        self,
        lab_data: dict[str, Any],
        node_id: int,
        left_archive: str,
        right_archive: str | None = None,
    ) -> dict[str, Any]:
        """Compare a verified backup archive against a second source (#767).

        With ``right_archive``, both sides are published archives — each is
        read with the strict verified loader and compared as-is. Without it,
        the right side is the node's own disk, read with a read-only
        guestfish session on its stopped effective disk; no archive is
        written. A running node is refused before anything touches its disk.

        A node owned by another compute host routes the whole comparison to
        that host — both archive/archive and archive/disk — before anything
        local is read (#767, task 5).
        """
        lab_id = self._lab_id(lab_data)
        entry = self._routed(lab_data, node_id)
        if entry is not None:
            with self._cluster_errors():
                return self._cluster().query(
                    "config_backup_diff", entry,
                    left_archive=left_archive, right_archive=right_archive,
                )
        node = self._config_backup_node(lab_data, node_id)
        work_dir = self._work_dir(lab_id, node_id)
        left = verified_backup_source(read_config_backup_archive(work_dir, left_archive))
        if right_archive is not None:
            right = verified_backup_source(
                read_config_backup_archive(work_dir, right_archive)
            )
            return diff_sources(left, right)
        with self._node_lifecycle_lock(lab_id, node_id):
            if self.is_node_running(lab_id, node_id):
                raise ConfigBackupError(
                    "node_running",
                    "Stop the node before comparing its disk against a backup.",
                    status=409,
                )
            recipe = self._config_backup_recipe(node)
            if recipe is None:
                raise ConfigBackupError(
                    "config_backup_unsupported",
                    f"Template {node.get('template') or '<none>'} declares no "
                    "config_backup recipe, so the node's persisted configuration "
                    "cannot be compared.",
                    status=422,
                )
            right = ConfigDiffEngine().disk_source(node, work_dir, recipe)
            return diff_sources(left, right)

    def _locked_restore_review(
        self,
        lab_id: str,
        node_id: int,
        node: dict[str, Any],
        work_dir: Path,
        archive_name: str,
        acknowledge_mismatch: bool,
    ) -> tuple[Any, dict[str, Any]]:
        """Recompute the current restore review for ``archive_name``.

        The caller must hold the node's lifecycle lock: a running node is
        refused before anything touches its disk, QEMU-type and recipe
        resolution mirror capture, and the node must resolve to exactly one
        attached effective disk (``multi_disk_unsupported`` otherwise). The
        archive is read with the strict verified loader and the stopped disk
        with a read-only guestfish session. Returns ``(archive, review)``.
        """
        if self.is_node_running(lab_id, node_id):
            raise ConfigBackupError(
                "node_running",
                "Stop the node before reviewing or restoring a configuration backup.",
                status=409,
            )
        recipe = self._config_backup_recipe(node)
        if recipe is None:
            raise ConfigBackupError(
                "config_backup_unsupported",
                f"Template {node.get('template') or '<none>'} declares no "
                "config_backup recipe, so the node's persisted configuration "
                "cannot be restored.",
                status=422,
            )
        archive = read_config_backup_archive(work_dir, archive_name)
        resolve_single_effective_disk(node, work_dir)
        current = ConfigDiffEngine().disk_source(node, work_dir, recipe)
        return archive, build_restore_review(
            current, archive, node, recipe, lab_id, acknowledge_mismatch
        )

    def review_config_backup_restore(
        self,
        lab_data: dict[str, Any],
        node_id: int,
        archive_name: str,
        acknowledge_mismatch: bool = False,
    ) -> dict[str, Any]:
        """Preview exactly what restoring ``archive_name`` would change (#767).

        The result is a preview: nothing is written to the guest, no archive
        is published and nothing is restored. A node owned by another compute
        host routes the whole preview there, before any local archive or disk
        is read, and the agent's typed refusal keeps its reason and status
        (#767, task 11).
        """
        lab_id = self._lab_id(lab_data)
        entry = self._routed(lab_data, node_id)
        if entry is not None:
            from app.services.cluster.protocol import ClusterError

            try:
                return self._cluster().query(
                    "config_backup_restore_review", entry,
                    archive_name=archive_name, acknowledge_mismatch=acknowledge_mismatch,
                )
            except ClusterError as exc:
                # The agent's typed refusal answers like a local one.
                raise ConfigBackupError(exc.reason, exc.message, status=exc.status) from exc
        node = self._config_backup_node(lab_data, node_id)
        work_dir = self._work_dir(lab_id, node_id)
        with self._node_lifecycle_lock(lab_id, node_id):
            _, review = self._locked_restore_review(
                lab_id, node_id, node, work_dir, archive_name, acknowledge_mismatch
            )
        return review

    # -- configuration restore execution (#767, task 10) -------------------

    _REVIEW_DIGEST_RE = re.compile(r"[0-9a-fA-F]{64}")

    @classmethod
    def _require_review_digest(cls, review_digest: Any) -> str:
        """A restore must name one executable review digest (422 otherwise)."""
        if not isinstance(review_digest, str) or not cls._REVIEW_DIGEST_RE.fullmatch(
            review_digest
        ):
            raise ConfigBackupError(
                "review_required",
                "Restoring needs a valid review_digest from a current restore "
                "review; request the review first.",
                status=422,
            )
        return review_digest.lower()

    def restore_config_backup(
        self,
        lab_data: dict[str, Any],
        node_id: int,
        archive_name: str,
        review_digest: str,
        acknowledge_mismatch: bool = False,
        engine: Any = None,
        publisher: Any = None,
    ) -> dict[str, Any]:
        """Restore a reviewed configuration archive into the stopped node (#767).

        A node owned by another compute host routes the whole restore to that
        host as a ``config_restore`` operation, before anything local is read;
        only the metadata/digest/count/outcome fields of the result come back
        and a refusal keeps its typed reason and HTTP status (#767, task 11).
        Locally, the supplied ``review_digest`` is checked
        against a review recomputed under the node's lifecycle lock: a missing or
        invalid digest is ``review_required`` (422), a digest that no longer
        matches is ``stale_review`` (409), and an unacknowledged identity
        mismatch stays ``mismatch_ack_required`` (409); running, recipe,
        type and disk refusals mirror the preview. A review with nothing to
        write is an idempotent ``unchanged`` outcome: no stage, no publish.

        Otherwise the archive is staged through :class:`ConfigRestoreEngine`
        for the node's actual #701 target — a managed layout's ``<disk-id>.qcow2``
        data file, else the overlay path the node would start with; the base
        image is only ever the creation backing of a not-yet-existing
        overlay, never the target. Publication goes through the Task 7
        publisher, whose confirmation callback recomputes the review digest
        and the resolved target under the same publication lock after
        journal convergence, so no start or disk mutation can change the
        reviewed disk between the final check and the rename. The stage is
        cleaned up on every pre-publication failure and on a failed
        publication; ``restored_cleanup_pending`` is an explicit successful
        published outcome. The result carries archive name and manifest
        digest, review digest, action counts and per-file provenance
        metadata only — never payload or diff text.
        """
        from app.services.node_config_restore import ConfigRestoreEngine
        from app.services.node_disk_ops import DiskOpError, NodeDiskOperations
        from app.services.node_config_backup import _resolve_node_image

        lab_id = self._lab_id(lab_data)
        entry = self._routed(lab_data, node_id)
        if entry is not None:
            from app.services.cluster.protocol import ClusterError

            try:
                with self._node_lifecycle_lock(lab_id, node_id):
                    result = self._cluster().run_operation(
                        "config_restore", lab_data, entry,
                        archive_name=archive_name, review_digest=review_digest,
                        acknowledge_mismatch=acknowledge_mismatch,
                    )
            except ClusterError as exc:
                # The operation record carried the agent's typed refusal
                # (#767): answer exactly like a local restore would.
                raise ConfigBackupError(exc.reason, exc.message, status=exc.status) from exc
            keys = ("archive", "review_digest", "counts", "files", "target", "outcome")
            return {
                key: result[key] for key in keys if isinstance(result, dict) and key in result
            }
        node = self._config_backup_node(lab_data, node_id)
        work_dir = self._work_dir(lab_id, node_id)
        digest = self._require_review_digest(review_digest)
        engine = engine or ConfigRestoreEngine()
        publisher = publisher or NodeDiskOperations(self)
        with self._node_lifecycle_lock(lab_id, node_id):
            archive, review = self._locked_restore_review(
                lab_id, node_id, node, work_dir, archive_name, acknowledge_mismatch
            )
            if not review["executable"]:
                raise ConfigBackupError(
                    "mismatch_ack_required",
                    "The archive and the node no longer match; acknowledge the "
                    "mismatch in a fresh review before restoring.",
                    status=409,
                )
            if review["review_digest"] != digest:
                raise ConfigBackupError(
                    "stale_review",
                    "The node's configuration changed since the review; request "
                    "a fresh restore review and retry with its digest.",
                    status=409,
                )
            actions = [
                entry
                for entry in review["files"]
                if entry["action"] in ("create", "replace")
            ]
            identity = {
                "archive": {
                    "name": archive.name,
                    "manifest_sha256": archive.manifest_sha256,
                },
                "review_digest": review["review_digest"],
                "counts": review["counts"],
            }
            if not actions:
                # Nothing to write: no clone, no publish, idempotent.
                return {**identity, "files": [], "outcome": "unchanged"}
            # The stage is built for the #701 publication target — the data
            # file a managed layout's link points at, or the overlay path a
            # legacy node would start with — never the Task 6 effective
            # base image and never a presentation symlink.
            target = publisher._resolve_restore_target(node, work_dir)
            base_image = _resolve_node_image(node)
            staged = engine.stage(work_dir, target, base_image, archive, review)

        def confirm(resolved_target: Path) -> None:
            # Runs under the publisher's lifecycle lock, after its journal
            # convergence, running check and target resolution, before any
            # rename: the same review must still digest identically against
            # the same target, so nothing reviewed can have moved.
            if Path(resolved_target) != Path(staged.target):
                raise DiskOpError(
                    409,
                    "The node's disk changed since the restore was reviewed; "
                    "request a fresh restore review.",
                    reason="stale_review",
                )
            _, current_review = self._locked_restore_review(
                lab_id, node_id, node, work_dir, archive_name, acknowledge_mismatch
            )
            if (
                not current_review["executable"]
                or current_review["review_digest"] != digest
            ):
                raise DiskOpError(
                    409,
                    "The node's configuration changed since the restore was "
                    "reviewed; request a fresh restore review.",
                    reason="stale_review",
                )

        try:
            publication = publisher.publish_config_restore(
                lab_data, node_id, staged.stage, confirm=confirm
            )
        except BaseException:
            staged.cleanup()
            raise
        files = [
            {
                "path": entry.path,
                "action": next(
                    item["action"]
                    for item in actions
                    if item["path"] == entry.path
                ),
                "fs": entry.fs,
                "disk_path": entry.disk_path,
                "sha256": archive.files[entry.path].sha256,
                "bytes": archive.files[entry.path].size,
            }
            for entry in staged.files
        ]
        return {
            **identity,
            "files": files,
            "target": publication.get("target"),
            "outcome": publication["outcome"],
        }

    def _ensure_iol_capture_stopped(
        self, pid: int | None, expected_create_time: float | None
    ) -> None:
        if pid and self._cleanup_process(pid, expected_create_time) is not None:
            raise NodeRuntimeError("The IOL node must be stopped before capturing a snapshot.")

    # -- wipe retention & explicit config-backup purge (#694) -----------

    @staticmethod
    def _local_config_artifacts(work_dir: Path) -> list[dict[str, Any]]:
        """Platform-held config artifacts in ``work_dir`` (names/sizes only)."""
        if work_dir.is_symlink():
            return []
        artifacts: list[dict[str, Any]] = []
        for kind, filename in (("iol-snapshot", "iol-snapshot.tar"), ("dynamips-snapshot", "dynamips-snapshot.tar")):
            snapshot = work_dir / filename
            try:
                if snapshot.is_file() and not snapshot.is_symlink():
                    artifacts.append({
                        "kind": kind,
                        "name": snapshot.name,
                        "bytes": snapshot.stat().st_size,
                    })
            except OSError:
                pass
        # One payload-free entry per versioned recovery point; enumeration
        # never consults the active pointer, so corrupt pointers cannot hide
        # history from wipe/purge accounting (#796, task 13).
        artifacts.extend(NvramRecoveryStore(work_dir).artifact_summaries())
        for summary in list_config_backup_archives(work_dir):
            artifacts.append({"kind": "config-backup", **summary})
        return artifacts

    @staticmethod
    def _remove_work_path(path: Path) -> None:
        if path.is_symlink() or not path.is_dir():
            path.unlink(missing_ok=True)
        else:
            shutil.rmtree(path)

    @classmethod
    def _purge_local_config_artifacts(cls, work_dir: Path) -> list[dict[str, Any]]:
        """Delete only platform-held config backups, leaving guest disks alone."""
        purged = cls._local_config_artifacts(work_dir)
        cls._remove_work_path(work_dir / "iol-snapshot.tar")
        cls._remove_work_path(work_dir / "dynamips-snapshot.tar")
        cls._remove_work_path(work_dir / "nvram-recovery")
        cls._remove_work_path(work_dir / "config-backups")
        try:
            work_dir.rmdir()
        except OSError:
            pass
        return purged

    @classmethod
    def _wipe_local_work_dir(cls, work_dir: Path, *, purge: bool) -> dict[str, Any]:
        """Reset guest runtime state, keeping platform config backups unless ``purge``."""
        if work_dir.is_symlink():
            # Never traverse a symlinked work directory (#694).
            cls._remove_work_path(work_dir)
            return {"retained": [], "purged": []}
        if not work_dir.exists():
            return {"retained": [], "purged": []}
        if purge:
            purged = cls._local_config_artifacts(work_dir)
            cls._remove_work_path(work_dir)
            return {"retained": [], "purged": purged}
        retained = cls._local_config_artifacts(work_dir)
        keep_snapshots = {
            name
            for name in ("iol-snapshot.tar", "dynamips-snapshot.tar")
            if (work_dir / name).is_file() and not (work_dir / name).is_symlink()
        }
        keep_recovery = (work_dir / "nvram-recovery").is_dir() and not (work_dir / "nvram-recovery").is_symlink()
        if keep_recovery:
            # The whole store root survives the wipe (every archive, the
            # exact active pointer, and unknown files); only recognized
            # private temporary files are swept (#796, task 13).
            NvramRecoveryStore(work_dir).remove_temporary_files()
        if not retained and not keep_recovery:
            cls._remove_work_path(work_dir)
            return {"retained": [], "purged": []}
        keep_backups = {item["name"] for item in retained if item["kind"] == "config-backup"}
        for entry in work_dir.iterdir():
            if entry.name in keep_snapshots:
                continue
            if keep_recovery and entry.name == "nvram-recovery":
                continue
            if entry.name == "config-backups" and entry.is_dir() and not entry.is_symlink():
                for child in entry.iterdir():
                    if child.name not in keep_backups or child.is_symlink() or not child.is_file():
                        cls._remove_work_path(child)
                try:
                    entry.rmdir()
                except OSError:
                    pass
                continue
            cls._remove_work_path(entry)
        try:
            work_dir.rmdir()
        except OSError:
            pass
        return {"retained": retained, "purged": []}

    def wipe_node(self, lab_data: dict[str, Any], node_id: int, *, purge: bool = False) -> dict[str, Any]:
        """Reset a node's guest state (#694).

        Platform-held config backups (the IOL snapshot and #428 archives)
        survive by default; ``purge=True`` (node deletion or an explicit
        purge) removes them too. Returns ``{"retained": [...], "purged": [...]}``.
        """
        lab_id = self._lab_id(lab_data)
        entry = self._routed(lab_data, node_id)
        if entry is not None:
            with self._node_lifecycle_lock(lab_id, node_id), self._cluster_errors():
                result = self._cluster().run_operation("wipe", lab_data, entry, purge=purge)
            return {
                "retained": list(result.get("retained_configs") or []),
                "purged": list(result.get("purged_configs") or []),
            }
        with self._node_lifecycle_lock(lab_id, node_id):
            node = (lab_data.get("nodes") or {}).get(str(node_id))
            is_dynamips = isinstance(node, dict) and node.get("type") == "dynamips"
            is_qemu = isinstance(node, dict) and node.get("type") == "qemu"
            anchor = self._dynamips_cleanup_anchor(lab_id, node_id) if is_dynamips else {}
            self.stop_node(lab_data, node_id, confirm_stopped=is_qemu)
            if is_dynamips:
                self._delete_dynamips_vm_artifacts(lab_id, node_id, anchor)

            # Volumes go before the work directory: if they cannot be removed
            # the node must still count as holding data.
            is_docker = isinstance(node, dict) and node.get("type") == "docker"
            if is_docker or not isinstance(node, dict):
                self.remove_docker_volumes(lab_id, node_id, required=is_docker)

            summary = self._wipe_local_work_dir(self._work_dir(lab_id, node_id), purge=purge)
        self._note_local_change(lab_id, node_id, wiped=True)
        return summary

    def purge_config_backups(self, lab_data: dict[str, Any], node_id: int) -> dict[str, Any]:
        """Explicitly destroy a stopped node's platform-held config backups (#694)."""
        lab_id = self._lab_id(lab_data)
        entry = self._routed(lab_data, node_id)
        if entry is not None:
            with self._node_lifecycle_lock(lab_id, node_id), self._cluster_errors():
                result = self._cluster().run_operation("config_purge", lab_data, entry)
            return {"retained": [], "purged": list(result.get("purged_configs") or [])}
        with self._node_lifecycle_lock(lab_id, node_id):
            if self._runtime_record(lab_id, node_id) is not None:
                raise NodeRuntimeError("Stop the node before purging its configuration backups.")
            self._node_data(lab_data, node_id)
            purged = self._purge_local_config_artifacts(self._work_dir(lab_id, node_id))
        return {"retained": [], "purged": purged}

    def enrich_nodes(self, lab_data: dict[str, Any]) -> dict[str, Any]:
        lab_id = self._lab_id(lab_data)
        enriched: dict[str, Any] = {}
        for key, node in lab_data.get("nodes", {}).items():
            node_id = int(key)
            enriched[key] = self.enrich_node(lab_id, node_id, node)
        return enriched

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
                    "config_capabilities": self._config_capabilities(node),
                    # While unknown or reserved this is the last known intent;
                    # clients read ``runtime_state`` for the truth.
                    "status": 2 if running else 0,
                    "url": "",
                    "cpu_usage": metrics.get("cpu_usage", 0),
                    "ram_usage": metrics.get("ram_usage", 0),
                    "disk_usage": metrics.get("disk_usage"),
                }
        runtime = self._runtime_record(lab_id, node_id)
        enriched = {
            **node,
            **placement,
            "config_capabilities": self._config_capabilities(node),
        }
        if placement:
            enriched["runtime_state"] = "running" if runtime else (
                "stopped" if entry["state"] == "running" else entry["state"]
            )
        enriched["status"] = 2 if runtime else 0
        enriched["url"] = self._console_url(runtime)
        if runtime:
            metrics = self._runtime_metrics(runtime)
            enriched.update(metrics)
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

    def node_may_be_running(self, lab_id: str, node_id: int) -> bool:
        """Whether this host's runtime record cannot prove the node stopped (#782).

        Unlike ``is_node_running``, anything that cannot be verified counts as running.
        """
        try:
            runtime = self._runtime_record(lab_id, node_id, include_stopped=True, require_valid=True)
        except NodeRuntimeError:
            return True
        if not runtime:
            return False
        if runtime.get("kind") == "dynamips":
            from app.services.runtime.dynamips import DynamipsLauncher

            return DynamipsLauncher.instance().vm_running_state(
                str(runtime.get("vm_name") or ""),
                runtime.get("hypervisor_port"),
                runtime.get("hypervisor_pid"),
            ) is not False
        if runtime.get("kind") != "docker":
            return self._is_runtime_alive(runtime)
        # ``_is_docker_running`` reads every failed inspect as stopped.
        docker = self._resolve_binary("docker")
        name = runtime.get("container_name")
        if not docker or not name:
            return True
        try:
            result = subprocess.run(
                [docker, "--host", self.settings.DOCKER_HOST, "inspect", "-f", "{{.State.Running}}", name],
                capture_output=True, text=True, timeout=5,
            )
        except (OSError, subprocess.TimeoutExpired):
            return True
        if not result.returncode:
            return result.stdout.strip() != "false"
        reason = result.stderr.lower()
        return "no such object" not in reason and "no such container" not in reason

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

    @staticmethod
    def _public_port_forwards(runtime: dict[str, Any]) -> list[dict[str, Any]]:
        """A node's running forwards as clients see them, without process ids."""
        keys = ("id", "protocol", "host_port", "target_port", "target_ip", "interface_index", "console_role", "mode")
        return [{key: entry.get(key) for key in keys} for entry in runtime.get("port_forwards") or []]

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
        if runtime.get("port_forwards"):
            runtime = self._ensure_port_forward_proxies(lab_id, node_id, runtime)
        if runtime.get("kind") == "docker":
            with self._node_lifecycle_lock(lab_id, node_id):
                runtime = self._runtime_record(lab_id, node_id)
                if not runtime or runtime.get("kind") != "docker":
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
            "port_forwards": self._public_port_forwards(runtime),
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

    def console_login(
        self, lab_data: dict[str, Any], node_id: int, console_mode: str
    ) -> tuple[dict[str, str], dict[str, str]]:
        """The sign-in Guacamole uses on the node's console: ``(credentials, rdp_options)``.

        A telnet or ssh console is signed in with the saved console sign-in and a VNC
        console with its saved password. An RDP console uses its saved password
        with ``extras.rdp_username``; without a saved password, a Nova VE desktop
        image signs in with its per-container login.
        """
        node = self._node_data(lab_data, node_id)
        extras = _node_extras(node)
        saved = console_logins.saved_fields(
            self._lab_id(lab_data), str(node.get("uuid") or extras.get("uuid") or "")
        )
        credentials: dict[str, str] = {}
        options: dict[str, str] = {}
        if console_mode in ("telnet", "ssh"):
            credentials = {field: saved[field] for field in ("username", "password") if saved.get(field)}
        elif console_mode == "vnc":
            if saved.get("vnc_password"):
                credentials["password"] = saved["vnc_password"]
        elif console_mode == "rdp":
            if saved.get("rdp_password"):
                credentials["password"] = saved["rdp_password"]
            else:
                desktop_password = self.platform_rdp_password(lab_data, node_id)
                if desktop_password is not None:
                    credentials = {"username": "lab", "password": desktop_password}
            for parameter, key in (("username", "rdp_username"), ("domain", "rdp_domain")):
                value = _extra_str(extras, key)
                if value:
                    credentials[parameter] = value
            options = {
                "security": extras.get("rdp_security") or "any",
                "ignore-cert": extras.get("rdp_ignore_cert") or "true",
            }
        return credentials, options

    def _ensure_console_proxy(
        self,
        lab_id: str,
        node_id: int,
        runtime: dict[str, Any],
        mode: str = "primary",
        *,
        node_extras: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Re-spawn a dead console proxy for a running Docker node.

        Checks liveness via /proc. If the container is still up but the proxy
        died, stops the stale entry, re-spawns, and persists the new PID.
        ``mode="second"`` targets the secondary console proxy (#268) instead
        of the primary one. Returns the (possibly updated) runtime dict.
        A console served by a port forward has no proxy of its own.
        """
        pid_key = "second_console_proxy_pid" if mode == "second" else "console_proxy_pid"
        if any(entry.get("console_role") == mode for entry in runtime.get("port_forwards") or []):
            return runtime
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

        # Verify the container is still alive. Check /proc/{pid} (the directory
        # itself is always world-accessible); /proc/{pid}/ns/net requires root.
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
                cls._discard_inactive_runtime(runtime, settings)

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
    def _find_orphan_qemu_runtime(
        self, lab_id: str, node_id: int, node: dict[str, Any],
        recorded_runtime: dict[str, Any] | None = None,
    ) -> dict[str, Any] | None:
        """Find this node's live QEMU directly, without relying on adoption.

        The catalog may be in a folder-delete staging directory and runtime
        persistence may fail. Match the launch UUID and canonical managed QMP
        socket so cleanup can either stop the exact process or fail closed.
        """
        work_dir = self._work_dir(lab_id, node_id)
        qmp_paths = {str(work_dir / "qmp.sock"), str(work_dir / "qmp-control.sock")}
        extras = node.get("extras") if isinstance(node.get("extras"), dict) else {}
        # Only the generated lab/node UUID is unique enough to identify a
        # process by itself. Custom UUIDs can be copied between nodes.
        expected_uuid = node.get("uuid") or extras.get("uuid") or f"{lab_id}-{node_id}"
        if recorded_runtime and recorded_runtime.get("command"):
            command = recorded_runtime["command"]
            for index, arg in enumerate(command[:-1]):
                if arg in ("-uuid", "--uuid"):
                    expected_uuid = command[index + 1]
                    break
        expected_uuids = {str(expected_uuid)}
        qemu_names = {Path(self.settings.QEMU_BINARY).name}
        if recorded_runtime and (recorded_runtime.get("command") or []):
            qemu_names.add(Path(recorded_runtime["command"][0]).name)
        matches: list[dict[str, Any]] = []
        try:
            processes = psutil.process_iter(["pid", "name", "cmdline", "create_time", "status"])
            for proc in processes:
                try:
                    info = proc.info
                    if info.get("status") == psutil.STATUS_ZOMBIE:
                        continue
                    cmdline = info.get("cmdline") or []
                    process_name = os.path.basename(cmdline[0]) if cmdline else str(info.get("name") or "")
                    is_qemu = process_name.startswith("qemu-system") or process_name in qemu_names
                    if not is_qemu:
                        continue
                    if not cmdline:
                        raise NodeRuntimeError("A QEMU process could not be inspected; node cleanup is blocked.")
                    qmp_match = False
                    for index, arg in enumerate(cmdline[:-1]):
                        if arg in ("-qmp", "--qmp"):
                            endpoint = cmdline[index + 1]
                            qmp_match = any(endpoint.startswith(f"unix:{path},") or endpoint == f"unix:{path}" for path in qmp_paths)
                            if qmp_match:
                                break
                    uuid_match = False
                    for index, arg in enumerate(cmdline[:-1]):
                        if arg in ("-uuid", "--uuid") and cmdline[index + 1] in expected_uuids:
                            uuid_match = True
                            break
                    if not (qmp_match or uuid_match):
                        continue
                    recorded_identity = bool(
                        recorded_runtime
                        and int(info.get("pid", -1)) == int(recorded_runtime.get("pid", -2))
                        and float(info.get("create_time", -1))
                        == float(recorded_runtime.get("pid_create_time", -2))
                    )
                    try:
                        cwd_match = Path(proc.cwd()).resolve() == work_dir.resolve()
                    except (psutil.NoSuchProcess, psutil.ZombieProcess):
                        continue
                    except (psutil.Error, OSError) as exc:
                        if recorded_identity:
                            cwd_match = True
                        else:
                            raise NodeRuntimeError(
                                "A candidate QEMU process could not be verified; node cleanup is blocked."
                            ) from exc
                    if recorded_identity:
                        cwd_match = True
                    if not cwd_match:
                        continue
                    matches.append(self._runtime_from_qemu_cmdline(
                        lab_id=lab_id, node_id=node_id, node=node, cmdline=cmdline,
                        pid=int(info["pid"]), create_time=float(info["create_time"]),
                        work_dir=work_dir,
                    ))
                except (psutil.NoSuchProcess, psutil.ZombieProcess):
                    continue
                except psutil.AccessDenied as exc:
                    raise NodeRuntimeError("A QEMU process could not be inspected; node cleanup is blocked.") from exc
        except NodeRuntimeError:
            raise
        except (psutil.Error, OSError) as exc:
            raise NodeRuntimeError("QEMU process state could not be verified; node cleanup is blocked.") from exc
        if len(matches) > 1:
            raise NodeRuntimeError("Multiple QEMU processes match this node; resolve its hypervisor state before cleanup.")
        return matches[0] if matches else None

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
                    if str(info.get("name") or "").startswith("qemu-system"):
                        stats["unverifiable"] = stats.get("unverifiable", 0) + 1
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
                    work_dir=instance._work_dir(candidate_lab, candidate_node_id),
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
            except psutil.AccessDenied:
                try:
                    if proc.name().startswith("qemu-system"):
                        stats["unverifiable"] = stats.get("unverifiable", 0) + 1
                except psutil.Error:
                    pass
                continue
            except (psutil.NoSuchProcess, psutil.ZombieProcess):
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
        work_dir: Path | None = None,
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

        qmp_socket = NodeRuntimeService._qmp_socket_from_command(
            list(cmdline), work_dir or Path.cwd()
        ) or ""

        overlay_paths: list[str] = []
        cdrom_path: str | None = None
        for index, arg in enumerate(cmdline):
            if arg == "-cdrom" and index + 1 < len(cmdline):
                if cdrom_path is None:
                    cdrom_path = cmdline[index + 1]
                continue
            if index > 0 and cmdline[index - 1] == "-drive":
                drive_spec = arg
            elif arg.startswith("-drive="):
                drive_spec = arg[len("-drive="):]
            else:
                continue
            parts = drive_spec.split(",")
            file_val = next((p.split("=", 1)[1] for p in parts if p.startswith("file=")), None)
            if file_val is None:
                continue
            if "media=cdrom" in parts:
                if cdrom_path is None:
                    cdrom_path = file_val
            elif file_val.lower().endswith(".qcow2") or ".qcow2" in file_val:
                overlay_paths.append(file_val)
        overlay_path = overlay_paths[0] if overlay_paths else ""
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
            "overlay_paths": overlay_paths,
            "cdrom_path": cdrom_path,
            "qmp_socket": qmp_socket,
            "qga_socket": NodeRuntimeService._qga_socket_from_command(
                list(cmdline), work_dir or (Path(qmp_socket).parent if qmp_socket else None)
            ),
            "command": list(cmdline),
            "work_dir": str(work_dir) if work_dir is not None else None,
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
    def _effective_boot_order(extras: dict[str, Any], has_iso: bool) -> str:
        user_order = _extract_boot_order_from_qemu_options(_extra_str(extras, "qemu_options"))
        if user_order:
            return user_order
        extras_order = _extra_str(extras, "boot_order")
        if extras_order:
            return extras_order
        return "cd" if has_iso else "c"

    @staticmethod
    def _bootindex_targets(effective_boot_order: str, has_disk: bool, has_iso: bool) -> tuple[int | None, int | None]:
        """Return ``(first_disk_bootindex, first_iso_bootindex)``."""
        if not has_disk and not has_iso:
            return None, None
        if not has_iso:
            return 1, None
        if not has_disk:
            return None, 1
        order = effective_boot_order.lower()
        c_pos = order.find("c")
        d_pos = order.find("d")
        if d_pos != -1 and (c_pos == -1 or d_pos < c_pos):
            return 2, 1
        return 1, 2

    def _virtide_scsi_off(self, qemu_binary: str, qemu_version: str) -> str:
        resolved_binary = qemu_binary or (
            self.settings.QEMU_BINARY if hasattr(self, "settings") else "qemu-system-x86_64"
        )
        parsed_major = _parse_qemu_major_version(resolved_binary, qemu_version=qemu_version)
        return ",scsi=off" if (parsed_major is not None and parsed_major < 5) else ""

    @staticmethod
    def _qemu_nic_device_count(node: dict[str, Any], mgmt_index: int | None) -> int:
        """How many NIC ``-device`` arguments the QEMU command emits.

        Each declared ethernet emits exactly one — a management NIC inside the range
        replaces the regular device at its index — and a management NIC declared beyond
        the ethernets adds one more.
        """
        ethernet_count = int(node.get("ethernet", 0) or 0)
        return ethernet_count + (1 if mgmt_index is not None and mgmt_index >= ethernet_count else 0)

    @staticmethod
    def _qemu_ahci0_device(machine: str, nic_count: int) -> str:
        """The ``-device`` argument of the first AHCI controller (#700).

        On ``pc`` the controller is pinned to ``pci.0`` slot 0x10 — the address a guest was
        installed with — while the command's NIC devices, auto-placed from slot 0x03 upward,
        leave it free. From the 14th NIC device on a NIC holds the slot, so the controller
        auto-places after the NICs instead of refusing to start. ``q35`` has no ``pci.0``
        bus and never pins.
        """
        if machine != "pc":
            return "ahci,id=ahci0"
        pinned = nic_count <= _QEMU_PC_AHCI0_SLOT - _QEMU_PC_FIRST_NIC_SLOT
        return f"ahci,id=ahci0,bus=pci.0{',addr=0x10' if pinned else ''}"

    def _single_disk_storage_args(
        self,
        spec: QemuDiskSpec,
        overlay_path: Path,
        virtide_scsi_off: str,
        *,
        machine: str,
        nic_count: int,
    ) -> list[str]:
        """Storage argv of a node with one disk.

        VirtIO and IDE disks use ``-drive if=``, SATA an AHCI controller that keeps its
        fixed ``pc`` PCI address while the NICs leave it free (#700), and the other buses
        their own controller — which leaves a guest its disks at the PCI addresses it was
        installed with.
        """
        overlay = str(overlay_path)
        if spec.bus == "sata":
            return [
                "-device", self._qemu_ahci0_device(machine, nic_count),
                "-drive", f"file={overlay},if=none,id=drive-sata-disk0,format=qcow2,cache=writeback",
                "-device", "ide-hd,bus=ahci0.0,drive=drive-sata-disk0,id=drive-sata-disk0,bootindex=1",
            ]
        if spec.bus == "hd":
            return ["-drive", f"file={overlay},if=ide,cache=writeback,format=qcow2"]
        if spec.bus == "virtio":
            return ["-drive", f"file={overlay},if=virtio,cache=writeback,format=qcow2"]
        return self._build_non_ide_sata_disk_args(
            spec, overlay_path, bootindex=None, virtide_scsi_off=virtide_scsi_off, emitted_controllers=set()
        )

    def _build_qemu_storage_args(
        self,
        *,
        machine: str,
        qemu_version: str,
        disk_overlays: list[tuple[QemuDiskSpec, Path]],
        isos: list[Path],
        effective_boot_order: str,
        qemu_binary: str = "",
        nic_count: int = 0,
        boot_spec: QemuDiskSpec | None = None,
    ) -> list[str]:
        args: list[str] = []
        first_disk_bi, first_iso_bi = self._bootindex_targets(
            effective_boot_order, bool(disk_overlays), bool(isos)
        )
        virtide_scsi_off = self._virtide_scsi_off(qemu_binary, qemu_version)
        # #701: a managed layout names its bootindex holder explicitly (its
        # ``boot: true`` disk); without one, today's ordering rule decides.
        first_disk = boot_spec if boot_spec is not None else (
            min(
                (spec for spec, _ in disk_overlays),
                key=lambda spec: (spec.slot_index, _QEMU_BUS_RANK[spec.bus], spec.filename),
            )
            if disk_overlays
            else None
        )
        emitted_controllers: set[str] = set()

        if machine == "q35":
            ich9_free: list[int] = list(range(6))
            hd_specs = [(spec, path) for spec, path in disk_overlays if spec.bus == "hd"]
            sata_specs = [(spec, path) for spec, path in disk_overlays if spec.bus == "sata"]
            extra_ahci_next: dict[int, int] = {}

            def _alloc_extra_ahci() -> str:
                ctrl = 0
                while extra_ahci_next.get(ctrl, 0) >= 6:
                    ctrl += 1
                port = extra_ahci_next.get(ctrl, 0)
                extra_ahci_next[ctrl] = port + 1
                ctrl_id = f"ahci{ctrl}"
                if ctrl_id not in emitted_controllers:
                    emitted_controllers.add(ctrl_id)
                    args.extend(["-device", f"ahci,id={ctrl_id}"])
                return f"{ctrl_id}.{port}"

            for spec, path in hd_specs:
                if spec.slot_index >= 4:
                    raise NodeRuntimeError(
                        f"QEMU IDE disk {spec.filename} slot {spec.slot_index} exceeds 4-slot limit (0..3)."
                    )
                if spec.slot_index not in ich9_free:
                    raise NodeRuntimeError(
                        f"QEMU q35 IDE slot {spec.slot_index} for {spec.filename} is already occupied."
                    )
                ich9_free.remove(spec.slot_index)
                drive_id = f"drive-hd-{spec.slot_index}"
                dev_args = f"ide-hd,bus=ide.{spec.slot_index},unit=0,drive={drive_id},id=hd-{spec.slot_index}"
                if spec == first_disk and first_disk_bi is not None:
                    dev_args += f",bootindex={first_disk_bi}"
                args += [
                    "-drive", f"file={path},if=none,id={drive_id},format=qcow2,cache=writeback",
                    "-device", dev_args,
                ]

            for spec, path in sata_specs:
                drive_id = f"drive-sata-{spec.slot_index}"
                if ich9_free:
                    port = ich9_free.pop(0)
                    bus_ref = f"ide.{port}"
                else:
                    bus_ref = _alloc_extra_ahci()
                dev_args = f"ide-hd,bus={bus_ref},unit=0,drive={drive_id},id=sata-{spec.slot_index}"
                if spec == first_disk and first_disk_bi is not None:
                    dev_args += f",bootindex={first_disk_bi}"
                args += [
                    "-drive", f"file={path},if=none,id={drive_id},format=qcow2,cache=writeback",
                    "-device", dev_args,
                ]

            for spec, path in disk_overlays:
                if spec.bus in ("hd", "sata"):
                    continue
                bi = first_disk_bi if spec == first_disk else None
                args += self._build_non_ide_sata_disk_args(
                    spec, path, bootindex=bi, virtide_scsi_off=virtide_scsi_off, emitted_controllers=emitted_controllers
                )

            iso_priority = [2, 3, 4, 5, 1, 0]
            for iso_idx, iso_path in enumerate(isos):
                drive_id = f"drive-cd-{iso_idx}"
                chosen_port = next((p for p in iso_priority if p in ich9_free), None)
                if chosen_port is not None:
                    ich9_free.remove(chosen_port)
                    bus_ref = f"ide.{chosen_port}"
                else:
                    bus_ref = _alloc_extra_ahci()
                dev_args = f"ide-cd,bus={bus_ref},unit=0,drive={drive_id},id=cd-{iso_idx}"
                if iso_idx == 0 and first_iso_bi is not None:
                    dev_args += f",bootindex={first_iso_bi}"
                args += [
                    "-drive", f"file={_qemu_drive_path(iso_path)},if=none,id={drive_id},media=cdrom,readonly=on",
                    "-device", dev_args,
                ]
        else:
            piix3_free: set[int] = {0, 1, 2, 3}
            piix3_disk_files: dict[int, str] = {}
            for spec, path in disk_overlays:
                bi = first_disk_bi if spec == first_disk else None
                if spec.bus == "hd":
                    if spec.slot_index >= 4:
                        raise NodeRuntimeError(
                            f"QEMU IDE disk {spec.filename} slot {spec.slot_index} exceeds 4-slot limit (0..3)."
                        )
                    if spec.slot_index not in piix3_free:
                        raise NodeRuntimeError(
                            f"QEMU pc IDE slot {spec.slot_index} for {spec.filename} is already occupied."
                        )
                    piix3_free.remove(spec.slot_index)
                    piix3_disk_files[spec.slot_index] = spec.filename
                    if bi is not None:
                        drive_id = f"drive-hd-{spec.slot_index}"
                        args += [
                            "-drive", f"file={path},if=none,id={drive_id},format=qcow2,cache=writeback",
                            "-device",
                            f"ide-hd,bus=ide.{spec.slot_index // 2},unit={spec.slot_index % 2},"
                            f"drive={drive_id},id=hd-{spec.slot_index},bootindex={bi}",
                        ]
                    else:
                        args += [
                            "-drive",
                            f"file={path},if=ide,index={spec.slot_index},media=disk,format=qcow2,cache=writeback",
                        ]
                elif spec.bus == "sata":
                    ctrl = spec.slot_index // 6
                    port = spec.slot_index % 6
                    ctrl_id = f"ahci{ctrl}"
                    if ctrl_id not in emitted_controllers:
                        emitted_controllers.add(ctrl_id)
                        if ctrl == 0:
                            # #700: pinned at 0x10 only while no NIC device holds it; see
                            # _qemu_ahci0_device.
                            args += ["-device", self._qemu_ahci0_device(machine, nic_count)]
                        else:
                            args += ["-device", f"ahci,id={ctrl_id}"]
                    drive_id = f"drive-sata-{spec.slot_index}"
                    dev_args = f"ide-hd,bus={ctrl_id}.{port},drive={drive_id},id=sata-{spec.slot_index}"
                    if bi is not None:
                        dev_args += f",bootindex={bi}"
                    args += [
                        "-drive", f"file={path},if=none,id={drive_id},format=qcow2,cache=writeback",
                        "-device", dev_args,
                    ]
                else:
                    args += self._build_non_ide_sata_disk_args(
                        spec, path, bootindex=bi, virtide_scsi_off=virtide_scsi_off, emitted_controllers=emitted_controllers
                    )

            iso_priority = [2, 3, 1, 0]
            for iso_idx, iso_path in enumerate(isos):
                chosen_slot = next((s for s in iso_priority if s in piix3_free), None)
                if chosen_slot is None:
                    # #700: name the files to remove instead of just the count.
                    occupied = ", ".join(piix3_disk_files[slot] for slot in sorted(piix3_disk_files))
                    raise NodeRuntimeError(
                        f"QEMU pc IDE bus has no free slot for ISO {iso_path.name} (4 IDE slots "
                        f"occupied by {occupied}); remove one of these files or change Disk bus."
                    )
                piix3_free.remove(chosen_slot)
                drive_id = f"drive-cd-{iso_idx}"
                dev_args = (
                    f"ide-cd,bus=ide.{chosen_slot // 2},unit={chosen_slot % 2},"
                    f"drive={drive_id},id=cd-{iso_idx}"
                )
                if iso_idx == 0 and first_iso_bi is not None:
                    dev_args += f",bootindex={first_iso_bi}"
                args += [
                    "-drive", f"file={_qemu_drive_path(iso_path)},if=none,id={drive_id},media=cdrom,readonly=on",
                    "-device", dev_args,
                ]

        return args

    @staticmethod
    def _build_non_ide_sata_disk_args(
        spec: QemuDiskSpec,
        path: Path,
        *,
        bootindex: int | None,
        virtide_scsi_off: str,
        emitted_controllers: set[str],
    ) -> list[str]:
        args: list[str] = []
        bi_suffix = f",bootindex={bootindex}" if bootindex is not None else ""
        if spec.bus == "virtide":
            drive_id = f"drive-virtide-{spec.slot_index}"
            args += [
                "-drive", f"file={path},if=none,id={drive_id},format=qcow2,cache=writeback",
                "-device",
                f"virtio-blk-pci{virtide_scsi_off},drive={drive_id},id=virtide{spec.slot_letter}{bi_suffix}",
            ]
        elif spec.bus == "virtio":
            if bootindex is not None:
                drive_id = f"drive-virtio-{spec.slot_index}"
                args += [
                    "-drive", f"file={path},if=none,id={drive_id},format=qcow2,cache=writeback",
                    "-device", f"virtio-blk-pci,drive={drive_id},id=virtio{spec.slot_letter}{bi_suffix}",
                ]
            else:
                args += [
                    "-drive",
                    f"file={path},if=virtio,index={spec.slot_index},format=qcow2,cache=writeback",
                ]
        elif spec.bus == "scsi":
            if "vscsi0" not in emitted_controllers:
                emitted_controllers.add("vscsi0")
                args += ["-device", "virtio-scsi-pci,id=vscsi0"]
            drive_id = f"drive-scsi-{spec.slot_index}"
            args += [
                "-drive", f"file={path},if=none,id={drive_id},format=qcow2,cache=writeback",
                "-device", f"scsi-hd,bus=vscsi0.0,scsi-id={spec.slot_index},drive={drive_id},id=scsi-{spec.slot_index}{bi_suffix}",
            ]
        elif spec.bus == "lsi":
            ctrl = spec.slot_index // 7
            scsi_id = spec.slot_index % 7
            ctrl_id = f"lsi{ctrl}"
            if ctrl_id not in emitted_controllers:
                emitted_controllers.add(ctrl_id)
                args += ["-device", f"lsi,id={ctrl_id}"]
            drive_id = f"drive-lsi-{spec.slot_index}"
            args += [
                "-drive", f"file={path},if=none,id={drive_id},format=qcow2,cache=writeback",
                "-device", f"scsi-hd,bus={ctrl_id}.0,scsi-id={scsi_id},drive={drive_id},id=lsi-{spec.slot_index}{bi_suffix}",
            ]
        elif spec.bus == "megasas":
            if "megasas0" not in emitted_controllers:
                emitted_controllers.add("megasas0")
                args += ["-device", "megasas,id=megasas0"]
            drive_id = f"drive-megasas-{spec.slot_index}"
            args += [
                "-drive", f"file={path},if=none,id={drive_id},format=qcow2,cache=writeback",
                "-device", f"scsi-hd,bus=megasas0.0,scsi-id={spec.slot_index},drive={drive_id},id=megasas-{spec.slot_index}{bi_suffix}",
            ]
        return args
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
        mgmt: dict[str, Any] | None = None,
        second_console_mode: str | None = None,
        second_console_port: int | None = None,
        port_forwards: list[dict[str, Any]] | None = None,
        qemu_version: str = "",
        disk_overlays: list[tuple[QemuDiskSpec, Path]] | None = None,
        isos: list[Path] | None = None,
        boot_spec: QemuDiskSpec | None = None,
        disks_from_layout: bool = False,
    ) -> list[str]:
        """Assemble the base QEMU argv (before user extra-args merge).

        Variable parts (binary, paths, ports, tap mapping) are supplied by
        the caller; everything derivable from the node dict is computed here.
        The caller must apply _merge_qemu_args on the returned list.

        #701: ``disks_from_layout`` marks ``disk_overlays`` as resolved from a
        managed ``extras.disks`` layout — then an empty disk set is the
        layout's decision (no fallback drive), and ``boot_spec`` is the
        layout's bootindex holder. Legacy callers pass neither.
        """
        node_id = int(node["id"])
        machine, max_nics, _ = self._resolve_qemu_machine(node)
        accel = _qemu_accel()
        console_mode = node.get("console", "telnet")
        nic_model = _extra_str(extras, "qemu_nic") or "e1000"
        first_mac = node.get("firstmac") or extras.get("firstmac")
        ethernet_count = int(node.get("ethernet", 0))
        node_interfaces = node.get("interfaces") or []
        if isos is None:
            iso_path = self._resolve_qemu_iso(node)
            resolved_isos = [iso_path] if iso_path else []
        else:
            resolved_isos = list(isos)

        if not disk_overlays and not disks_from_layout:
            ((fallback_spec, _),) = plan_qemu_disks(node, [])
            resolved_disks = [(fallback_spec, Path(overlay_path))]
        else:
            resolved_disks = list(disk_overlays or [])

        single_disk = len(resolved_disks) < 2
        effective_boot_order = "" if single_disk else self._effective_boot_order(extras, bool(resolved_isos))
        nic_count = self._qemu_nic_device_count(
            node, int(mgmt["index"]) if mgmt is not None else None
        )
        virtide_scsi_off = self._virtide_scsi_off(qemu_binary, qemu_version)
        # Issue #700: single-disk storage that QEMU places through an explicit controller
        # ``-device`` (SATA, SCSI, LSI, virtide, MegaRAID) follows the NICs, like multi-disk
        # storage — emitted ahead of the NIC loop it would take the PCI slots the NICs
        # auto-place into on ``pc`` and renumber a stopped node's interfaces when its Disk
        # bus changes. VirtIO and IDE are ``-drive if=`` options, whose devices QEMU itself
        # creates after every ``-device``, so they stay ahead of the NICs.
        single_disk_storage_follows_nics = (
            single_disk
            and bool(resolved_disks)
            and resolved_disks[0][0].bus in _QEMU_CONTROLLER_DISK_BUSES
        )

        cmd: list[str] = [
            qemu_binary,
            "-display", "none",
            "-machine", f"type={machine},accel={accel}",
            "-smp", str(node.get("cpu", 1)),
            "-m", str(node.get("ram", 1024)),
            "-name", str(node.get("name", f"node-{node_id}")),
            "-uuid", str(node.get("uuid") or extras.get("uuid") or f"{lab_id}-{node_id}"),
        ]
        if single_disk and resolved_disks and not single_disk_storage_follows_nics:
            cmd += self._single_disk_storage_args(
                resolved_disks[0][0], resolved_disks[0][1], virtide_scsi_off,
                machine=machine, nic_count=nic_count,
            )
        if accel == "kvm":
            cpu_model = (
                "host" if _extra_bool(extras, "nested_virt") else "host,vmx=off,svm=off"
            )
            cmd += ["-cpu", cpu_model]
        else:
            cmd += ["-cpu", "max"]
        # Primary console backend (#268): a vnc primary binds the QEMU VNC
        # display, everything else (telnet and the paired-template serial)
        # exposes a telnet server on the serial line. Console listeners
        # always bind the wildcard explicitly on the node's fixed-range
        # public port (#276) — the HTML5 path (guacd via
        # host.docker.internal) and native clients (telnet://, vnc://,
        # #269) share the same surface, so there is no loopback mode to
        # switch between anymore. VNC lands on the allocated port through
        # display arithmetic: display = port - 5900, so the TCP listener
        # sits exactly on console_port (any port >= 5900 works).
        forwarded_roles = {entry.get("console_role") for entry in port_forwards or [] if entry.get("console_role")}
        if "primary" not in forwarded_roles:
            if console_mode == "vnc":
                cmd += ["-vnc", f"0.0.0.0:{console_port - 5900}"]
            else:
                cmd += ["-serial", f"telnet:0.0.0.0:{console_port},server,nowait"]
        # Secondary console backend: QEMU keeps the primary backend and adds
        # a second one — the VNC display coexists with the serial server, and
        # a telnet secondary becomes serial1 (second ``-serial`` argument).
        # The same #276 wildcard-on-range-port rule applies to the second
        # listener. A console served by a port forward gets no listener.
        if "second" not in forwarded_roles:
            if second_console_mode == "vnc" and second_console_port:
                cmd += ["-vnc", f"0.0.0.0:{second_console_port - 5900}"]
            elif second_console_mode == "telnet" and second_console_port:
                cmd += ["-serial", f"telnet:0.0.0.0:{second_console_port},server,nowait"]
        cmd += ["-qmp", f"unix:{qmp_path},server,nowait"]

        if machine == "q35" and max_nics > 0:
            for i in range(max_nics):
                slot = i + 1
                cmd += ["-device", f"pcie-root-port,id=rp{i},chassis={slot},slot={slot}"]

        for index in range(ethernet_count):
            if mgmt is not None and index == mgmt["index"]:
                cmd += self._qemu_mgmt_nic_args(mgmt, nic_model, machine, max_nics)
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
                netdev = f"user,id=net{index}"
                hostfwds = [
                    f"hostfwd={entry['protocol']}:0.0.0.0:{entry['host_port']}-:{entry['target_port']}"
                    for entry in port_forwards or []
                    if entry["mode"] == "slirp" and entry["interface_index"] == index
                ]
                if hostfwds:
                    netdev += "," + ",".join(hostfwds)
                cmd += ["-netdev", netdev, "-device", device_args]
            else:
                # Issue #174: every boot ethernet binds to a real TAP at start.
                # Connected ifaces have the TAP on the target bridge; unconnected
                # ifaces have the TAP without any master so the e1000 ↔ TAP peer
                # is permanent and "connect" becomes a host-only op (link_master
                # + link_up + QMP set_link up=true). Hubport placeholders
                # orphaned the e1000 peer on netdev_del + netdev_add (see #174).
                # Issue #175 (M4): defensive lookup. _interface_uplink should
                # return identical results between the provisioning loop and
                # here, but a stale node mutation between calls would cause
                # KeyError mid-spawn — surface it as a typed runtime error.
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

        if mgmt is not None and mgmt["index"] >= ethernet_count:
            cmd += self._qemu_mgmt_nic_args(mgmt, nic_model, machine, max_nics)

        if single_disk_storage_follows_nics:
            # Issue #700: controller-bus single-disk storage, same placement rule as the
            # multi-disk path below.
            cmd += self._single_disk_storage_args(
                resolved_disks[0][0], resolved_disks[0][1], virtide_scsi_off,
                machine=machine, nic_count=nic_count,
            )

        if single_disk:
            if resolved_isos:
                cmd += ["-cdrom", str(resolved_isos[0])]
            boot_order_extra = _extra_str(extras, "boot_order")
            if boot_order_extra or resolved_isos:
                cmd += ["-boot", f"order={boot_order_extra or 'cd'}"]
        else:
            # Emitted after the NICs, as QEMU itself creates a ``-drive if=`` device after the
            # ``-device`` arguments, so disks added to an image leave the NICs' PCI addresses unchanged.
            cmd += self._build_qemu_storage_args(
                machine=machine,
                qemu_version=qemu_version,
                disk_overlays=resolved_disks,
                isos=resolved_isos,
                effective_boot_order=effective_boot_order,
                qemu_binary=qemu_binary,
                nic_count=nic_count,
                boot_spec=boot_spec,
            )

        return cmd

    @staticmethod
    def _qemu_machine_from_command(command: list[str], fallback: str) -> str:
        machine = fallback
        index = 0
        while index < len(command):
            token = command[index]
            value = None
            if token in ("-machine", "--machine", "-M", "--M") and index + 1 < len(command):
                value = command[index + 1]
                index += 1
            elif token.startswith(("--machine=", "-machine=", "-M=", "--M=")):
                value = token.split("=", 1)[1]
            elif token.startswith("-M") and len(token) > 2:
                value = token[2:]
            if value is not None:
                parts = value.split(",")
                explicit_type = next(
                    (part.split("=", 1)[1] for part in parts if part.startswith("type=")),
                    None,
                )
                if explicit_type:
                    machine = explicit_type
                elif "=" not in parts[0]:
                    machine = parts[0]
            index += 1
        return machine

    @staticmethod
    def _keyval_options(value: str) -> tuple[str, dict[str, str]]:
        parts = value.split(",")
        options: dict[str, str] = {}
        for part in parts[1:]:
            if "=" in part:
                key, option = part.split("=", 1)
                options[key] = option
            else:
                options[part] = "on"
        driver = parts[0]
        if driver.startswith("driver="):
            driver = driver.split("=", 1)[1]
        return driver, options

    @staticmethod
    def _drive_options(value: str) -> dict[str, str]:
        options: dict[str, str] = {}
        for part in value.split(","):
            if "=" in part:
                key, option = part.split("=", 1)
                options[key] = option
        return options

    @classmethod
    def _qga_guest_port(cls, command: list[str]) -> tuple[bool, str | None]:
        chardev_id: str | None = None
        for index, token in enumerate(command[:-1]):
            if token not in ("-device", "--device"):
                continue
            driver, options = cls._keyval_options(command[index + 1])
            if driver != "virtserialport" or options.get("name") != "org.qemu.guest_agent.0":
                continue
            chardev_id = options.get("chardev")
            break
        if chardev_id is None:
            return False, None
        for index, token in enumerate(command[:-1]):
            if token not in ("-chardev", "--chardev"):
                continue
            driver, options = cls._keyval_options(command[index + 1])
            if driver != "socket" or options.get("server", "off").lower() not in ("on", "yes", "1", "true"):
                continue
            if options.get("id") == chardev_id:
                return True, options.get("path")
        return True, None

    @classmethod
    def _qga_socket_from_command(
        cls, command: list[str], work_dir: Path | None = None
    ) -> str | None:
        _configured, path = cls._qga_guest_port(command)
        if path and not Path(path).is_absolute() and work_dir is not None:
            path = str(work_dir / path)
        return path

    @staticmethod
    def _qemu_machine_bus(machine: str) -> tuple[str, int] | None:
        if machine == "pc" or (
            machine.startswith("pc-") and not machine.startswith("pc-q35-")
        ):
            return "pci.0", 31
        if machine == "q35" or machine.startswith("pc-q35-"):
            return "pcie.0", 30
        if machine == "virt" or machine.startswith("virt-"):
            return "pcie.0", 30
        return None

    @classmethod
    def _qemu_guest_agent_args(cls, qga_path: str, machine: str, base_cmd: list[str]) -> list[str]:
        """Append a managed QGA channel only when its PCI slot is provably free."""
        configured, _path = cls._qga_guest_port(base_cmd)
        if configured:
            return []
        if any(flag in base_cmd for flag in (
            "-readconfig", "--readconfig", "-net", "--net", "-audio", "--audio",
            "-soundhw", "--soundhw", "-usb", "--usb",
        )):
            return []
        explicit_nic = False
        for index, token in enumerate(base_cmd[:-1]):
            if token in ("-nic", "--nic"):
                if base_cmd[index + 1] != "none":
                    return []
                explicit_nic = True
        machine = cls._qemu_machine_from_command(base_cmd, machine)
        topology = cls._qemu_machine_bus(machine)
        if topology is None:
            # Keep operator-selected machines without a known PCI topology bootable.
            return []
        bus, top_slot = topology
        machine_values: list[str] = []
        for index, token in enumerate(base_cmd):
            if token in ("-machine", "--machine", "-M", "--M") and index + 1 < len(base_cmd):
                machine_values.append(base_cmd[index + 1])
            elif token.startswith(("--machine=", "-machine=", "-M=", "--M=")):
                machine_values.append(token.split("=", 1)[1])
            elif token.startswith("-M") and len(token) > 2:
                machine_values.append(token[2:])
        if bus == "pcie.0" and (
            "-usbdevice" in base_cmd
            or "--usbdevice" in base_cmd
            or any(
                part.lower() in ("usb=on", "usb=1", "usb=yes", "usb=true")
                for value in machine_values for part in value.split(",")
            )
        ):
            # Q35's implicit ICH9 USB controller layout varies with machine
            # properties; do not guess root-port occupancy.
            return []
        first_auto_slot = 3 if bus == "pci.0" else 1
        used_slots: set[int] = set()
        chardev_ids: set[str] = set()
        chardev_paths: set[str] = set()
        auto_count = 0
        implicit_virtio_drives = 0
        for index, token in enumerate(base_cmd[:-1]):
            if token in ("-device", "--device"):
                if base_cmd[index + 1].lstrip().startswith(("{", "json:")):
                    return []
                driver, options = cls._keyval_options(base_cmd[index + 1])
                device_bus = options.get("bus")
                if device_bus is not None and device_bus != bus:
                    continue
                address = options.get("addr")
                if address:
                    slot = address.split(".", 1)[0].removeprefix("0x")
                    try:
                        used_slots.add(int(slot, 16))
                    except ValueError:
                        return []
                elif driver != "virtserialport":
                    auto_count += 1
            elif token in ("-chardev", "--chardev"):
                driver, options = cls._keyval_options(base_cmd[index + 1])
                if options.get("id"):
                    chardev_ids.add(options["id"])
                if driver == "socket" and options.get("path"):
                    path = Path(options["path"])
                    if not path.is_absolute():
                        path = Path(qga_path).parent / path
                    chardev_paths.add(os.path.normpath(str(path)))
            elif token in ("-drive", "--drive"):
                options = cls._drive_options(base_cmd[index + 1])
                if options.get("if") == "virtio":
                    implicit_virtio_drives += 1
            elif token in ("-vga", "--vga"):
                if base_cmd[index + 1].lower() != "none":
                    auto_count += 1
            elif token in ("-usbdevice", "--usbdevice"):
                if base_cmd[index + 1].lower() != "tablet":
                    return []
                # Legacy USB input creates an implicit USB controller on PC.
                auto_count += 1
            elif token in ("-virtfs", "--virtfs"):
                # QEMU creates an implicit virtio-9p-pci device for each share.
                auto_count += 1

        if (
            not any(flag in base_cmd for flag in ("-netdev", "--netdev"))
            and not explicit_nic
            and not any(flag in base_cmd for flag in ("-nodefaults", "--nodefaults"))
        ):
            # QEMU creates a default NIC when no network options were supplied.
            auto_count += 1

        occupied = set(used_slots)
        if bus == "pcie.0":
            occupied.update((1, 31))  # Q35 VGA and ICH9-LPC reserve root slots.
        for _ in range(auto_count + implicit_virtio_drives):
            slot = next(
                (
                    candidate
                    for candidate in range(first_auto_slot, top_slot + 1)
                    if candidate not in occupied
                ),
                None,
            )
            if slot is None:
                return []
            occupied.add(slot)
        qga_slot = next(
            (slot for slot in range(top_slot, first_auto_slot - 1, -1) if slot not in occupied),
            None,
        )
        if qga_slot is None:
            # QGA is optional; preserve a valid existing topology and use ACPI on stop.
            return []
        chardev_id = "nova_ve_qga"
        suffix = 0
        while chardev_id in chardev_ids:
            suffix += 1
            chardev_id = f"nova_ve_qga_{suffix}"
        managed_qga_path = Path(qga_path)
        base_qga_name = managed_qga_path.name
        qga_path_candidate = os.path.normpath(str(managed_qga_path))
        suffix = 0
        while qga_path_candidate in chardev_paths:
            suffix += 1
            qga_path_candidate = os.path.normpath(
                str(managed_qga_path.with_name(f"{Path(base_qga_name).stem}-{suffix}.sock"))
            )
        return [
            "-chardev", f"socket,id={chardev_id},path={qga_path_candidate},server=on,wait=off",
            "-device", f"virtio-serial-pci,bus={bus},addr=0x{qga_slot:x}",
            "-device", f"virtserialport,chardev={chardev_id},name=org.qemu.guest_agent.0",
        ]

    @staticmethod
    def _qmp_socket_from_command(command: list[str], work_dir: Path) -> str | None:
        qmp_args: list[str] = []
        for index, token in enumerate(command):
            if token in ("-qmp", "--qmp") and index + 1 < len(command):
                qmp_args.append(command[index + 1])
            elif token.startswith(("-qmp=", "--qmp=")):
                qmp_args.append(token.split("=", 1)[1])
        listeners = []
        for qmp_arg in qmp_args:
            if not qmp_arg.startswith("unix:"):
                continue
            address, *options = qmp_arg.split(",")
            flags = set(options)
            if not ({"server", "server=on", "server=yes", "server=1", "server=true"} & {flag.lower() for flag in flags}):
                continue
            path = Path(address.split("unix:", 1)[1])
            listeners.append(str(path if path.is_absolute() else work_dir / path))
        for preferred in (work_dir / "qmp.sock", work_dir / "qmp-control.sock"):
            if str(preferred) in listeners:
                return str(preferred)
        return listeners[-1] if listeners else None

    @staticmethod
    def _managed_qmp_args(command: list[str], work_dir: Path) -> list[str]:
        default_path = work_dir / "qmp.sock"
        control_path = work_dir / "qmp-control.sock"
        default_client_mode = False
        control_server = False
        for index, token in enumerate(command):
            if token in ("-qmp", "--qmp") and index + 1 < len(command):
                value = command[index + 1]
            elif token.startswith(("-qmp=", "--qmp=")):
                value = token.split("=", 1)[1]
            else:
                continue
            if not value.startswith("unix:"):
                continue
            address, *options = value.split(",")
            path = Path(address.split("unix:", 1)[1])
            path = path if path.is_absolute() else work_dir / path
            server = bool(
                {"server", "server=on", "server=yes", "server=1", "server=true"}
                & {option.lower() for option in options}
            )
            if path == default_path and server:
                return []
            if path == default_path and not server:
                default_client_mode = True
            if path == control_path and server:
                control_server = True
        if control_server:
            return []
        managed_path = control_path if default_client_mode else default_path
        return ["-qmp", f"unix:{managed_path},server,nowait"]

    @staticmethod
    def _qemu_mgmt_nic_args(
        mgmt: dict[str, Any], nic_model: str, machine: str, max_nics: int
    ) -> list[str]:
        """Return the ``-netdev``/``-device`` pair that connects a node's management NIC to its TAP."""
        index = mgmt["index"]
        device_args = f"{nic_model},netdev=net{index},mac={mgmt['mac']}"
        if machine == "q35" and index < max_nics:
            device_args += f",bus=rp{index}"
        return [
            "-netdev", f"tap,id=net{index},ifname={mgmt['tap']},script=no,downscript=no",
            "-device", device_args,
        ]

    def _start_qemu_node(
        self, lab_data: dict[str, Any], node: dict[str, Any]
    ) -> dict[str, Any]:
        # Issue #175 (C1): hold node mutex for the entire boot path so
        # a concurrent reconcile/attach/detach cannot race the runtime write.
        lab_id = self._lab_id(lab_data)
        node_id = int(node["id"])
        from app.services.runtime_mutex import runtime_mutex

        on_lab_bridge = _mgmt_access_enabled(node) and (
            _extra_str(_node_extras(node), "mgmt_mode").strip().lower() or "dhcp_client"
        ) == "dhcp_client"
        mgmt_lock = self._mgmt_address_lock(lab_id, node_id) if on_lab_bridge else nullcontext()
        with mgmt_lock, runtime_mutex.acquire_node_sync(lab_id, node_id):
            return self._start_qemu_node_locked(lab_data, node, lab_id, node_id)

    def _start_qemu_node_locked(
        self,
        lab_data: dict[str, Any],
        node: dict[str, Any],
        lab_id: str,
        node_id: int,
    ) -> dict[str, Any]:
        """Body of :meth:`_start_qemu_node`. Caller holds the per-(lab,
        node) node-scoped mutex (issue #175 C1).
        """
        extras = _node_extras(node)
        architecture = _extra_str(extras, "architecture") or "x86_64"
        qemu_version = _extra_str(extras, "qemu_version")
        qemu_binary = self._resolve_qemu_binary(architecture, version=qemu_version)
        if not qemu_binary:
            if qemu_version:
                # #278: the node pins a side-by-side QEMU version that is not
                # installed on this host — a typed, actionable error instead
                # of a raw file-not-found or a silent wrong-generation boot.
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

        # US-302: per-NIC TAP attachments. Pre-flight every declared
        # interface's bridge BEFORE we spawn QEMU so a missing bridge
        # surfaces a typed NodeRuntimeError instead of leaking a half-
        # started VM. SLIRP is opt-in via per-interface ``extras.uplink``.
        attachments = self._qemu_attachments(lab_data, node)
        self._ensure_attachment_bridges(lab_data, attachments)

        work_dir = self._work_dir(lab_id, node_id)
        work_dir.mkdir(parents=True, exist_ok=True)
        image_name = str(node.get("image", "")).strip()
        disks, isos = discover_qemu_media(self.settings.IMAGES_DIR, image_name)
        # #701: validate a managed layout before anything is touched; its plan
        # supplies the disks (image media only the ISOs) and the bootindex
        # holder. A malformed layout is a typed error, never a name fallback.
        managed_layout = disk_layout_from_extras(node)
        managed_boot_spec: QemuDiskSpec | None = None
        if managed_layout is not None:
            managed_plan = plan_disks_from_layout(managed_layout, work_dir, self.settings.IMAGES_DIR)
            managed_boot_spec = next((disk.spec for disk in managed_plan if disk.boot), None)
            if len(managed_plan) > 1:
                # Raises on an impossible slot layout while the node's disks are still untouched.
                self._build_qemu_storage_args(
                    machine=self._resolve_qemu_machine(node)[0],
                    qemu_version=qemu_version,
                    disk_overlays=[(disk.spec, disk.link_path) for disk in managed_plan],
                    isos=isos,
                    effective_boot_order=self._effective_boot_order(extras, bool(isos)),
                    qemu_binary=qemu_binary,
                    nic_count=self._qemu_nic_device_count(node, self._mgmt_nic_index(node)),
                    boot_spec=managed_boot_spec,
                )
        elif len(disks) > 1:
            # Raises on an impossible slot layout while the node's overlays are still untouched.
            self._build_qemu_storage_args(
                machine=self._resolve_qemu_machine(node)[0],
                qemu_version=qemu_version,
                disk_overlays=[(spec, work_dir / name) for spec, name in plan_qemu_disks(node, disks)],
                isos=isos,
                effective_boot_order=self._effective_boot_order(extras, bool(isos)),
                qemu_binary=qemu_binary,
                nic_count=self._qemu_nic_device_count(node, self._mgmt_nic_index(node)),
            )
        disk_overlays = self._ensure_qemu_overlays(work_dir, node, disks, isos)
        overlay_path = disk_overlays[0][1] if disk_overlays else None
        iso_path = isos[0] if isos else None
        stdout_log = work_dir / "stdout.log"
        stderr_log = work_dir / "stderr.log"
        console_mode = node.get("console", "telnet")
        if console_mode == "rdp":
            raise NodeRuntimeError(
                "QEMU RDP consoles are not supported. Use VNC or telnet for QEMU nodes; "
                "RDP is only supported for Docker nodes that publish an RDP service."
            )
        console_port = self._allocate_console_port(console_mode)
        # #268 — optional second console. When the node declares one, QEMU
        # exposes BOTH backends, so a second port is allocated with the same
        # helper keyed on the secondary mode.
        second_console_mode = node.get("second_console") or None
        second_console_port: int | None = None
        if second_console_mode:
            if second_console_mode == "rdp":
                raise NodeRuntimeError(
                    "QEMU RDP consoles are not supported. Use VNC or telnet for QEMU nodes; "
                    "RDP is only supported for Docker nodes that publish an RDP service."
                )
            second_console_port = self._allocate_console_port(second_console_mode)
        accel = _qemu_accel()

        qmp_socket_path = work_dir / "qmp.sock"

        attachment_by_index: dict[int, dict[str, Any]] = {
            int(a["interface_index"]): a for a in attachments
        }
        mgmt = self._qemu_mgmt_plan(lab_id, node)
        if mgmt is not None:
            self._refuse_links_on_mgmt_nic(lab_data, node, mgmt["index"])
            if mgmt["mode"] == "dhcp_client":
                lab_bridge = self._ensure_docker_mgmt_bridge(lab_id, node_id, lab_data)
                mgmt["bridge"] = lab_bridge["bridge_name"]
                mgmt["gateway_cidr"] = lab_bridge["gateway_cidr"]
                mgmt["ip"] = lab_bridge["container_ip_cidr"].split("/", 1)[0]
        planned_forwards = self._plan_qemu_port_forwards(
            node=node, attachments=attachments, mgmt=mgmt, lab_data=lab_data
        )
        forward_by_role = {entry["console_role"]: entry for entry in planned_forwards if entry["console_role"]}
        if "primary" in forward_by_role:
            console_port = forward_by_role["primary"]["host_port"]
        if "second" in forward_by_role:
            second_console_port = forward_by_role["second"]["host_port"]
        ethernet_count = int(node.get("ethernet", 0))
        node_interfaces = node.get("interfaces") or []

        # Issue #174: provision a TAP for EVERY non-uplink boot ethernet
        # before spawning QEMU. Connected ifaces also get attached to their
        # bridge and brought UP. Unconnected ifaces are left with no master
        # — the QEMU `set_link up=False` post-spawn keeps the guest carrier
        # down. This makes the e1000 ↔ TAP peer permanent so "connect" is a
        # host-only op (no QMP netdev swap needed).
        provisioned_taps: list[str] = []
        # #438: a TAP found already present survived an earlier run and may
        # still carry the shaping of a link that is gone since.
        reused_taps: set[int] = set()
        try:
            tap_names: dict[int, str] = {}
            for index in range(ethernet_count):
                if mgmt is not None and index == mgmt["index"]:
                    continue
                if self._interface_uplink(node_interfaces, index):
                    continue  # SLIRP user netdev, no TAP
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
                    # Issue #174: ensure unconnected boot TAPs do not
                    # inherit a stale bridge membership from a previous
                    # run (e.g. links were deleted while the node was
                    # stopped, or pre-#174 detach left orphans). Idempotent.
                    try:
                        host_net.link_set_nomaster(tap)
                    except host_net.HostNetError:
                        _logger.debug(
                            "boot loop: link_set_nomaster(%s) returned non-zero — likely already had no master (idempotent)",
                            tap,
                        )
            if mgmt is not None:
                if not host_net.tap_exists(mgmt["tap"]):
                    host_net.tap_add(mgmt["tap"])
                    provisioned_taps.append(mgmt["tap"])
                if mgmt["mode"] == "dhcp_client":
                    host_net.link_master_any(mgmt["tap"], mgmt["bridge"])
                    host_net.link_up(mgmt["tap"])
        except Exception:
            for tap in provisioned_taps:
                host_net.try_link_del(tap)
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
            overlay_path=str(overlay_path) if overlay_path else "",
            qmp_path=str(qmp_socket_path),
            tap_names=tap_names,
            attachment_by_index=attachment_by_index,
            mgmt=mgmt,
            second_console_mode=second_console_mode,
            second_console_port=second_console_port,
            port_forwards=planned_forwards,
            qemu_version=qemu_version,
            disk_overlays=disk_overlays,
            isos=isos,
            boot_spec=managed_boot_spec,
            disks_from_layout=managed_layout is not None,
        )
        # Compute the NIC indices whose guest carrier starts OFF for the
        # post-spawn QMP set_link calls. Issue #174: every non-uplink iface
        # has a TAP, so distinguish by the attachment map (declared link to a
        # network) — not by tap_names. #438: a connected NIC whose link
        # control holds its carrier down starts off as well.
        held_down = lab_link_runtime.held_down_interfaces(lab_data, node_id)
        unconnected_nic_indices = [
            i for i in range(ethernet_count)
            if not self._interface_uplink(node_interfaces, i)
            and (i not in attachment_by_index or i in held_down)
            and i != (mgmt["index"] if mgmt is not None else None)
        ]
        # US-301: in-flight slot reservations for hot-plug race-window only
        # (between slot-pick and device_add visibility in query-pci).
        # Boot-time occupancy is detected live via query-pci; pre-seeding
        # this list would mark every slot occupied and block all hot-adds.
        allocated_slots: list[int] = []

        extra_args = _extra_str(extras, "qemu_options")
        if len(disk_overlays) >= 2:
            extra_args = _without_boot_option(extra_args)
        try:
            cmd = _merge_qemu_args(cmd, extra_args)
            cmd.extend(self._managed_qmp_args(cmd, work_dir))
            cmd.extend(
                self._qemu_guest_agent_args(str(work_dir / "qga.sock"), machine, cmd)
            )
            qmp_socket_path = self._qmp_socket_from_command(cmd, work_dir)
        except NodeRuntimeError:
            for tap in provisioned_taps:
                host_net.try_link_del(tap)
            raise
        except ValueError as exc:
            # Sweep TAPs we already created so the lab does not leak
            # kernel objects when arg parsing rejects the launch.
            for tap in provisioned_taps:
                host_net.try_link_del(tap)
            raise NodeRuntimeError(
                f"Invalid qemu_options (template {node.get('template') or 'unknown'}): {exc}"
            ) from exc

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
            raise

        time.sleep(0.1)
        if process.poll() is not None:
            error = self._tail_text(stderr_log, 40) or self._tail_text(stdout_log, 40)
            for tap in provisioned_taps:
                host_net.try_link_del(tap)
            raise NodeRuntimeError(error or "QEMU exited immediately after start")

        process_info = psutil.Process(process.pid)

        # Pin the carrier OFF on every unconnected NIC index. QMP may
        # not be bound the very first ms after spawn, so we retry each
        # call once on transport failure. Best-effort: if QMP still
        # rejects, the next ``ensure_lab_bridges`` reconcile catches it.
        if unconnected_nic_indices and qmp_socket_path:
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
                        # else: give up, reconcile will retry.

        # US-201/US-203: register the PID into the runtime registry. On
        # registry failure we kill the QEMU process and sweep the TAPs to
        # keep the rollback symmetric with the docker start path
        # (``_start_docker_node`` step 4).
        try:
            runtime_pids.register(process.pid, "qemu", lab_id, node_id)
        except Exception as exc:
            try:
                os.killpg(process.pid, signal.SIGTERM)
            except ProcessLookupError:
                pass
            for tap in provisioned_taps:
                host_net.try_link_del(tap)
            raise NodeRuntimeError(
                f"Failed to register QEMU PID in runtime registry: {exc}"
            ) from exc
        if mgmt is not None:
            try:
                self._wire_qemu_mgmt(lab_id, node_id, mgmt, process.pid)
            except Exception:
                self._undo_qemu_start(process, lab_id, node_id)
                raise
        try:
            self._start_forward_proxies(lab_id, node_id, "qemu", process.pid, planned_forwards)
        except Exception:
            self._undo_qemu_start(process, lab_id, node_id)
            raise

        return {
            "lab_id": lab_id,
            "node_id": node_id,
            "kind": "qemu",
            "name": node.get("name"),
            "console": console_mode,
            "console_port": console_port,
            "second_console": second_console_mode,
            "second_console_port": second_console_port,
            "pid": process.pid,
            "pid_create_time": process_info.create_time(),
            "overlay_path": str(overlay_path) if overlay_path else None,
            "overlay_paths": [str(path) for _, path in disk_overlays],
            "cdrom_path": str(iso_path) if iso_path else None,
            "work_dir": str(work_dir),
            "stdout_log": str(stdout_log),
            "stderr_log": str(stderr_log),
            "qmp_socket": qmp_socket_path,
            "qga_socket": self._qga_socket_from_command(cmd, work_dir),
            "command": cmd,
            "machine": machine,
            # #278: what actually launched, for introspection/debugging.
            "qemu_binary": qemu_binary,
            "qemu_version": qemu_version or qemu_versions.default_version(),
            "max_nics": max_nics,
            "boot_ethernet": ethernet_count,
            "hotplug_capable": hotplug_capable,
            "allocated_slots": allocated_slots,
            # #438: TAPs left with a netem qdisc, so a later attach clears it.
            "shaped_taps": shaped_taps,
            # Issue #174: stop-time sweep needs every boot TAP, even those
            # we did not create this start (e.g. orphans recovered from a
            # prior run). ``tap_names.values()`` contains all of them;
            # ``provisioned_taps`` only newly-created.
            "tap_names": list(tap_names.values()) + ([mgmt["tap"]] if mgmt is not None else []),
            "mgmt_nic_index": mgmt["index"] if mgmt is not None else None,
            "mgmt": mgmt,
            "port_forwards": planned_forwards,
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
        # Issue #174: every non-uplink boot iface uses a TAP (connected or not).
        mgmt = self._qemu_mgmt_plan(lab_id, node)
        tap_names = {
            index: host_net.tap_name(lab_id, node_id, index)
            for index in range(ethernet_count)
            if not self._interface_uplink(node_interfaces, index)
            and not (mgmt is not None and index == mgmt["index"])
        }

        try:
            preview_forwards = self._plan_qemu_port_forwards(
                node=node, attachments=attachments, mgmt=mgmt, lab_data=lab_data, allocate_ports=False
            )
        except NodeRuntimeError:
            # A management address is only known once the node starts.
            preview_forwards = []

        image_name = str(node.get("image", "")).strip()
        disks, preview_isos = discover_qemu_media(self.settings.IMAGES_DIR, image_name)
        preview_boot_spec: QemuDiskSpec | None = None
        disks_from_layout = False
        preview_disk_overlays: list[tuple[QemuDiskSpec, Path]]
        # #701: a managed layout plans its disks from the data — placeholder
        # paths in the same ``<work-dir>/<name>`` shape, so the preview equals
        # the argv the node would start with.
        managed_layout = disk_layout_from_extras(node)
        if managed_layout is not None:
            managed_preview = plan_disks_from_layout(managed_layout, Path("<work-dir>"), self.settings.IMAGES_DIR)
            preview_disk_overlays = [(disk.spec, disk.link_path) for disk in managed_preview]
            preview_boot_spec = next((disk.spec for disk in managed_preview if disk.boot), None)
            disks_from_layout = True
        else:
            preview_disk_overlays = (
                [
                    (spec, Path(f"<work-dir>/{overlay_name}"))
                    for spec, overlay_name in plan_qemu_disks(node, disks)
                ]
                if disks or preview_isos
                else []
            )
        cmd = self._build_qemu_base_cmd(
            node=node,
            extras=extras,
            lab_id=lab_id,
            qemu_binary=qemu_binary,
            console_port=5900,           # placeholder: VNC display :0, serial ::5900
            overlay_path="<work-dir>/overlay.qcow2",
            qmp_path="<work-dir>/qmp.sock",
            tap_names=tap_names,
            attachment_by_index=attachment_by_index,
            mgmt=mgmt,
            second_console_mode=node.get("second_console") or None,
            second_console_port=5901 if node.get("second_console") else None,
            port_forwards=preview_forwards,
            qemu_version=qemu_version,
            disk_overlays=preview_disk_overlays,
            isos=preview_isos,
            boot_spec=preview_boot_spec,
            disks_from_layout=disks_from_layout,
        )

        extra_args = _extra_str(extras, "qemu_options")
        if len(preview_disk_overlays) >= 2:
            extra_args = _without_boot_option(extra_args)
        try:
            merged_cmd = _merge_qemu_args(cmd, extra_args)
            merged_cmd.extend(self._managed_qmp_args(merged_cmd, Path("<work-dir>")))
            machine = self._resolve_qemu_machine(node)[0]
            merged_cmd.extend(
                self._qemu_guest_agent_args("<work-dir>/qga.sock", machine, merged_cmd)
            )
        except ValueError as exc:
            raise NodeRuntimeError(
                f"Invalid qemu_options (template {node.get('template') or 'unknown'}): {exc}"
            ) from exc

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

    def node_disks(self, lab_data: dict[str, Any], node_id: int) -> dict[str, Any]:
        """The read-only disk inventory of one node (#701).

        A node placed on another compute host answers from its recorded layout
        only (``host: "remote"``): the controller never probes that host's
        work directory from here. Locally, a managed node lists its layout plus
        file existence and orphans, a legacy node today's derived plan — and
        nothing is ever created.
        """
        lab_id = self._lab_id(lab_data)
        entry = self._routed(lab_data, node_id)
        node = self._node_data(lab_data, node_id)
        if str(node.get("type") or "") != "qemu":
            raise NodeRuntimeError("Disks are managed for QEMU nodes only.")
        if entry is not None:
            return {**remote_disk_inventory(node), "host": "remote"}
        inventory = node_disk_inventory(node, self._work_dir(lab_id, node_id), self.settings.IMAGES_DIR)
        return {**inventory, "host": "local"}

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

    @staticmethod
    def _console_mode_for_role(node: dict[str, Any], role: str | None) -> str | None:
        if role == "primary":
            node_type = str(node.get("type") or "").strip().lower()
            return str(node.get("console") or ("rdp" if node_type == "docker" else "telnet")).strip().lower()
        if role == "second":
            return str(node.get("second_console") or "").strip().lower() or None
        return None

    def _resolve_effective_port_forwards(self, node: dict[str, Any]) -> list[dict[str, Any]]:
        """Return a node's port forward rules plus a forward for each console that has no rule.

        An ssh, http or https console is a port forward to the guest.
        """
        node_type = str(node.get("type") or "").strip().lower()
        extras = _node_extras(node)
        rules: list[dict[str, Any]] = []
        if extras.get("port_forwards") is not None:
            checked = dict(extras)
            try:
                validate_port_forwards(checked, node_type=node_type or None, second_console=node.get("second_console"))
            except ValueError as exc:
                raise NodeRuntimeError(str(exc)) from exc
            rules = [dict(rule) for rule in checked["port_forwards"]]
        for index, rule in enumerate(rules):
            if not rule["id"]:
                role = rule["console_role"]
                rule["id"] = f"console-{role}" if role else f"rule-{index}"

        bound_roles = {rule["console_role"] for rule in rules}
        for role in ("primary", "second"):
            mode = self._console_mode_for_role(node, role)
            if mode not in ("ssh", "http", "https") or role in bound_roles:
                continue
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
    def _bridge_ipv4_networks_for_forward(
        bridge_name: str,
        *,
        lab_data: dict[str, Any] | None = None,
        network_id: int | None = None,
    ) -> list[tuple[ipaddress.IPv4Network, ipaddress.IPv4Address | None]]:
        """IPv4 subnets the host holds on ``bridge_name``, each with the host's address.

        A bridge that is not up yet falls back to the subnet recorded on its network.
        """
        networks: list[tuple[ipaddress.IPv4Network, ipaddress.IPv4Address | None]] = []
        for iface, cidr in host_net.list_ipv4_addrs():
            if iface == bridge_name:
                interface = ipaddress.IPv4Interface(cidr)
                networks.append((interface.network, interface.ip))
        if networks:
            return networks
        network = ((lab_data or {}).get("networks") or {}).get(str(network_id))
        config = network.get("config") if isinstance(network, dict) else None
        if not isinstance(config, dict) or not config.get("cidr"):
            return []
        subnet = ipaddress.ip_network(str(config["cidr"]), strict=False)
        if not isinstance(subnet, ipaddress.IPv4Network):
            return []
        gateway = config.get("gateway") or config.get("dhcp_server")
        host_ip = ipaddress.IPv4Address(str(gateway)) if gateway else None
        if network.get("type") == "nat_cloud" or host_ip is not None:
            return [(subnet, host_ip)]
        return []

    @staticmethod
    def _validate_target_ip_in_bridge_subnets(
        target_ip: str,
        subnets: list[tuple[ipaddress.IPv4Network, ipaddress.IPv4Address | None]],
        *,
        bridge_name: str,
    ) -> str:
        """Return ``target_ip`` spelled canonically once it is a usable host address behind ``bridge_name``."""
        try:
            address = ipaddress.IPv4Address(target_ip.strip())
        except ValueError as exc:
            raise NodeRuntimeError(f"Invalid port_forwards target_ip {target_ip!r}: {exc}") from exc
        if (
            address.is_loopback
            or address.is_link_local
            or address.is_multicast
            or address.is_unspecified
            or address == ipaddress.IPv4Address("255.255.255.255")
        ):
            raise NodeRuntimeError(f"Forbidden port_forwards target_ip: {target_ip}")
        host_addresses = {host_ip for _subnet, host_ip in subnets if host_ip is not None}
        if address in host_addresses:
            raise NodeRuntimeError(f"port_forwards target_ip {target_ip} cannot be bridge gateway IP {address}.")
        for subnet, _host_ip in subnets:
            if address in subnet:
                if subnet.prefixlen < 31 and address in (subnet.network_address, subnet.broadcast_address):
                    raise NodeRuntimeError(
                        f"port_forwards target_ip {target_ip} cannot be network or broadcast address."
                    )
                return address.compressed
        raise NodeRuntimeError(f"port_forwards target_ip {target_ip} is outside bridge {bridge_name} host subnet.")

    def _allocate_forward_ports(self, planned: list[dict[str, Any]]) -> None:
        """Give every planned forward a host port; requested ports are served before automatic ones."""
        for entry in sorted(planned, key=lambda item: item["requested_host_port"] <= 0):
            entry["host_port"] = self._allocate_forward_port(
                entry["protocol"],
                console_mode=entry["console_mode"],
                requested_port=entry["requested_host_port"],
            )

    def _plan_qemu_port_forwards(
        self,
        *,
        node: dict[str, Any],
        attachments: list[dict[str, Any]],
        mgmt: dict[str, Any] | None,
        effective_rules: list[dict[str, Any]] | None = None,
        lab_data: dict[str, Any] | None = None,
        allocate_ports: bool = True,
    ) -> list[dict[str, Any]]:
        """Describe how each rule of a QEMU node reaches the host.

        ``mode`` is ``slirp`` on an uplink NIC, ``proxy`` towards an address
        behind a host bridge, or ``oob_netns`` from the host end of the
        node's own management segment. Rules without an interface default
        to the management NIC, or to the first interface without one.
        Without port allocation a forward keeps its requested host port, or
        its target port as a placeholder.
        """
        rules = effective_rules if effective_rules is not None else self._resolve_effective_port_forwards(node)
        attachment_by_index = {int(attachment["interface_index"]): attachment for attachment in attachments}
        mgmt_index = self._mgmt_nic_index(node)
        node_interfaces = node.get("interfaces") or []

        planned: list[dict[str, Any]] = []
        for rule in rules:
            raw_index = rule.get("interface_index")
            index = int(raw_index) if raw_index is not None else (mgmt_index if mgmt_index is not None else 0)
            explicit_ip = rule["target_ip"]
            bind_bridge: str | None = None
            netns = ""
            lease_target = False
            if mgmt_index is not None and index == mgmt_index:
                if not mgmt:
                    raise NodeRuntimeError("Port forwarding via the management NIC requires the management runtime state.")
                mgmt_mode = str(mgmt.get("mode") or "dhcp_client")
                if mgmt_mode in ("static", "dhcp_server"):
                    mode = "oob_netns"
                    netns = str(mgmt.get("netns") or "")
                    if not netns:
                        raise NodeRuntimeError("The management namespace is missing; the management segment was not set up.")
                    if mgmt_mode == "static":
                        segment = ipaddress.IPv4Interface(_extra_str(_node_extras(node), "mgmt_static_cidr"))
                        if explicit_ip:
                            target_ip = self._validate_target_ip_in_bridge_subnets(
                                explicit_ip, [(segment.network, None)], bridge_name=netns
                            )
                        else:
                            target_ip = segment.ip.compressed
                        host_ip = str(mgmt.get("host_ip") or "")
                        if host_ip and target_ip == host_ip:
                            raise NodeRuntimeError(
                                f"port_forwards target_ip {target_ip} cannot equal the host address {host_ip} "
                                "of the management segment."
                            )
                    else:
                        if explicit_ip:
                            raise NodeRuntimeError(
                                "Port forwarding through a dhcp_server management NIC takes its target from "
                                "extras.mgmt_dhcp_target."
                            )
                        target_ip = ""
                        lease_target = True
                else:
                    mode = "proxy"
                    bind_bridge = str(mgmt.get("bridge") or "")
                    if not bind_bridge:
                        raise NodeRuntimeError("The management bridge is missing; the management attachment was not set up.")
                    gateway_cidr = str(mgmt.get("gateway_cidr") or "")
                    if gateway_cidr:
                        gateway = ipaddress.IPv4Interface(gateway_cidr)
                        subnets = [(gateway.network, gateway.ip)]
                    else:
                        subnets = self._bridge_ipv4_networks_for_forward(bind_bridge)
                    if explicit_ip:
                        target_ip = self._validate_target_ip_in_bridge_subnets(explicit_ip, subnets, bridge_name=bind_bridge)
                    else:
                        target_ip = str(mgmt.get("ip") or "")
                        if not target_ip:
                            raise NodeRuntimeError("The node's management address is unavailable for port forwarding.")
            elif self._interface_uplink(node_interfaces, index):
                if explicit_ip:
                    raise NodeRuntimeError(
                        f"An uplink forward on interface {index} reaches the node itself; "
                        "leave its target address empty."
                    )
                mode = "slirp"
                target_ip = ""
            elif index in attachment_by_index:
                attachment = attachment_by_index[index]
                bind_bridge = str(attachment.get("bridge_name") or "")
                if not re.fullmatch(r"nove[0-9a-f]{4}n\d+", bind_bridge):
                    raise NodeRuntimeError(
                        f"Port forwarding on interface {index} requires a lab bridge with a host IPv4 subnet "
                        f"(got {bind_bridge!r})."
                    )
                subnets = self._bridge_ipv4_networks_for_forward(
                    bind_bridge, lab_data=lab_data, network_id=attachment.get("network_id")
                )
                if not subnets:
                    raise NodeRuntimeError(
                        f"Interface {index} bridge {bind_bridge} has no host IPv4 subnet; port forwarding needs one."
                    )
                if not explicit_ip:
                    raise NodeRuntimeError(
                        f"Port forwarding on bridged interface {index} ({bind_bridge}) requires an explicit target_ip "
                        "in the bridge subnet."
                    )
                target_ip = self._validate_target_ip_in_bridge_subnets(explicit_ip, subnets, bridge_name=bind_bridge)
                mode = "proxy"
            else:
                raise NodeRuntimeError(
                    f"Port forwarding on interface {index} requires a management NIC, an uplink interface, "
                    "or a connected lab bridge with a target_ip in its subnet."
                )

            entry: dict[str, Any] = {
                "id": rule["id"],
                "protocol": rule["protocol"],
                "requested_host_port": rule["host_port"],
                "host_port": 0,
                "target_port": rule["target_port"],
                "interface_index": index,
                "target_ip": target_ip,
                "bind_bridge": bind_bridge,
                "console_role": rule["console_role"],
                "console_mode": self._console_mode_for_role(node, rule["console_role"]),
                "proxy_pid": None,
                "mode": mode,
            }
            if mode == "oob_netns":
                entry["oob_netns"] = netns
                entry["oob_dhcp_lease"] = lease_target
            planned.append(entry)
        if allocate_ports:
            self._allocate_forward_ports(planned)
        else:
            for entry in planned:
                entry["host_port"] = entry["requested_host_port"] or entry["target_port"]
        for entry in planned:
            del entry["requested_host_port"]
            del entry["console_mode"]
        return planned

    def _plan_docker_port_forwards(
        self, node: dict[str, Any], effective_rules: list[dict[str, Any]]
    ) -> list[dict[str, Any]]:
        """Describe each rule of a Docker node as a forward to the container's own network namespace."""
        planned: list[dict[str, Any]] = []
        for rule in effective_rules:
            role = rule["console_role"]
            planned.append(
                {
                    "id": rule["id"],
                    "protocol": rule["protocol"],
                    "requested_host_port": rule["host_port"],
                    "host_port": 0,
                    "target_port": rule["target_port"],
                    "interface_index": rule["interface_index"],
                    "target_ip": rule["target_ip"] or "127.0.0.1",
                    "bind_bridge": None,
                    "console_role": role,
                    "console_mode": self._console_mode_for_role(node, role),
                    "proxy_pid": None,
                    "mode": "proxy",
                }
            )
        self._allocate_forward_ports(planned)
        for entry in planned:
            del entry["requested_host_port"]
            del entry["console_mode"]
        return planned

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

        attachments: list[dict[str, Any]] = []
        seen_indices: set[int] = set()
        interfaces = node.get("interfaces") or []
        ethernet_count = int(node.get("ethernet", 0))
        mgmt_index = self._mgmt_nic_index(node)
        for index, interface in enumerate(interfaces):
            if not isinstance(interface, dict):
                continue
            interface_index = int(interface.get("index", index))
            if interface_index in seen_indices or interface_index == mgmt_index:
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
            if interface_index in seen_indices or interface_index == mgmt_index:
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

    def _start_forward_proxies(
        self, lab_id: str, node_id: int, kind: str, owner_pid: int, planned: list[dict[str, Any]]
    ) -> None:
        """Start the proxy of every planned forward.

        An uplink forward (mode ``slirp``) is served by QEMU's user-mode
        networking and needs none.

        A proxy that fails to start stops the ones already up; the error propagates.
        """
        try:
            for entry in planned:
                if entry["mode"] == "slirp":
                    continue
                entry["proxy_pid"] = self._start_forward_proxy(lab_id, node_id, kind, owner_pid, entry)
        except Exception:
            for entry in planned:
                if entry.get("proxy_pid"):
                    host_net.console_proxy_stop(int(entry["proxy_pid"]))
            raise

    def _stop_port_forward_proxies(self, runtime: dict[str, Any], *, console_pids: set[Any]) -> None:
        """Stop the proxies of a node's port forwards; those in ``console_pids`` are stopped by the caller."""
        for entry in runtime.get("port_forwards") or []:
            proxy_pid = entry.get("proxy_pid") if isinstance(entry, dict) else None
            if proxy_pid and proxy_pid not in console_pids:
                try:
                    host_net.console_proxy_stop(int(proxy_pid))
                except Exception:
                    pass

    def _start_forward_proxy(
        self, lab_id: str, node_id: int, kind: str, owner_pid: int, entry: dict[str, Any]
    ) -> int:
        """Start the proxy of one planned forward.

        ``owner_pid`` is the process the proxy dials for: the container, or
        the QEMU process the helper ties a bridge or namespace target to.
        """
        shape: dict[str, Any] = (
            {"target_ip": entry["target_ip"]}
            if kind == "docker"
            else {
                "watch_pid": owner_pid,
                "target_ip": entry["target_ip"] or None,
                "bind_bridge": entry["bind_bridge"],
                "netns": entry.get("oob_netns"),
                "lease_mode": bool(entry.get("oob_dhcp_lease")),
            }
        )
        return host_net.console_proxy_start(
            node_pid=owner_pid if kind == "docker" else 0,
            listen_port=int(entry["host_port"]),
            target_port=int(entry["target_port"]),
            proto=entry["protocol"],
            log_id=host_net.console_proxy_log_id(lab_id, node_id, f"pf-{entry['id']}"),
            **shape,
        )

    def _ensure_port_forward_proxies(self, lab_id: str, node_id: int, runtime: dict[str, Any]) -> dict[str, Any]:
        """Re-spawn the proxy of a running node's port forwards that are down.

        A console served by a forward keeps its proxy pid fields equal to
        the forward's.
        """
        if not runtime.get("port_forwards"):
            return runtime
        with self._node_lifecycle_lock(lab_id, node_id):
            runtime = self._runtime_record(lab_id, node_id) or runtime
            kind = str(runtime.get("kind"))
            owner_pid = int(runtime.get("pid") or 0)
            changed = False
            for entry in runtime.get("port_forwards") or []:
                if entry["mode"] == "slirp":
                    continue
                proxy_pid = entry.get("proxy_pid")
                if proxy_pid and host_net.console_proxy_alive(int(proxy_pid)):
                    continue
                if proxy_pid:
                    host_net.console_proxy_stop(int(proxy_pid))
                try:
                    entry["proxy_pid"] = self._start_forward_proxy(lab_id, node_id, kind, owner_pid, entry)
                except Exception as exc:
                    _logger.warning(
                        "port forward proxy respawn failed for lab=%s node=%s forward=%s: %s",
                        lab_id,
                        node_id,
                        entry.get("id"),
                        exc,
                    )
                    continue
                changed = True
            if not changed:
                return runtime
            runtime = dict(runtime)
            by_role = {entry["console_role"]: entry for entry in runtime["port_forwards"] if entry["console_role"]}
            if "primary" in by_role:
                runtime["console_proxy_pid"] = by_role["primary"]["proxy_pid"]
            if "second" in by_role:
                runtime["second_console_proxy_pid"] = by_role["second"]["proxy_pid"]
            with self._lock:
                self._registry[self._key(lab_id, node_id)] = runtime
            self._persist_runtime(runtime)
            return runtime

    def _discard_docker_container(
        self, docker_binary: str, container_name: str, pid: int, host_ends: list[str]
    ) -> None:
        """Remove a container whose start failed after ``docker run``.

        Its host veth ends, the container and its pid registration all go.
        """
        for host_end in host_ends:
            host_net.try_link_del(host_end)
        self._docker_force_remove(docker_binary, container_name)
        self._unregister_pid(pid)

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
        docker_binary = self._resolve_binary("docker")
        if not docker_binary:
            raise NodeRuntimeError("Docker binary not found")

        lab_id = self._lab_id(lab_data)
        console_mode = node.get("console", "rdp")
        planned_forwards = self._plan_docker_port_forwards(node, self._resolve_effective_port_forwards(node))
        forward_by_role = {entry["console_role"]: entry for entry in planned_forwards if entry["console_role"]}
        console_port = (
            forward_by_role["primary"]["host_port"]
            if "primary" in forward_by_role
            else self._allocate_console_port(console_mode)
        )
        container_name = self._container_name(lab_id, node["id"])
        network_specs = self._docker_network_specs(lab_data, node)
        extras = _node_extras(node)
        persist_paths = _docker_persist_paths(extras)
        mgmt_enabled = _mgmt_access_enabled(node)
        container_console_port = (
            forward_by_role["primary"]["target_port"]
            if "primary" in forward_by_role
            else self._docker_container_console_port(console_mode, extras)
        )
        # Optional second console (#268): publish and proxy a second host port
        # into the container's secondary console service, mirroring the
        # primary mapping.
        second_console_mode = node.get("second_console") or None
        second_console_port: int | None = None
        second_container_console_port: int | None = None
        if second_console_mode:
            second_console_port = (
                forward_by_role["second"]["host_port"]
                if "second" in forward_by_role
                else self._allocate_console_port(second_console_mode)
            )
            second_container_console_port = self._docker_container_console_port(
                second_console_mode, extras
            )
        node_id = int(node["id"])

        # ----- Step 1: pre-flight bridge presence check ---------------------
        # Every declared network must have its bridge present on the host
        # before we start the container. A direct link's implicit bridge is
        # created here on first start; a missing explicit bridge surfaces a
        # typed error rather than crashing later in the helper-verb sequence.
        attachments: list[dict[str, Any]] = self._docker_attachments(lab_data, node)
        self._ensure_attachment_bridges(lab_data, attachments)

        # ----- Step 1b: per-lab mgmt bridge ensure (#287) ------------------
        # Opt-in via node extras ``mgmt_access``.  Runs before ``docker run``
        # so a bridge/subnet failure surfaces while there is no container to
        # roll back.  Yields the node's static mgmt0 address.
        mgmt_runtime: dict[str, Any] | None = None
        if mgmt_enabled:
            mgmt_runtime = self._ensure_docker_mgmt_bridge(lab_id, node_id, lab_data)

        # ----- Build the docker run command (no networking flags) ----------
        # No ``--rm``: it conflicts with ``--restart`` (docker rejects with
        # "conflicting options: cannot specify both --restart and --rm"),
        # and stop_node already runs ``docker rm -f`` so the auto-delete
        # behavior was redundant anyway.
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
            "-p",
            f"{console_port}:{container_console_port}",
        ]
        if second_console_port and second_container_console_port:
            cmd += ["-p", f"{second_console_port}:{second_container_console_port}"]

        restart_policy = _extra_str(extras, "restart_policy")
        if restart_policy and restart_policy != "no":
            if restart_policy not in _DOCKER_RESTART_POLICIES:
                raise NodeRuntimeError(f"Invalid restart_policy: {restart_policy}")
            cmd += ["--restart", restart_policy]

        console_modes = {console_mode, second_console_mode}
        if _platform_desktop_kind(node) == "browser" and "rdp" in console_modes and "vnc" not in console_modes:
            # An unexposed VNC display would start a second Firefox and can
            # crowd out the RDP session at the template's 1 GiB memory limit.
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
            # Container started but we cannot find its PID — bail and clean.
            self._docker_force_remove(docker_binary, container_name)
            raise NodeRuntimeError(
                "Could not resolve container PID via docker inspect; "
                "cannot proceed with manual veth setup"
            )

        pid_create_time: float | None = None
        try:
            pid_create_time = psutil.Process(pid).create_time()
        except psutil.Error:
            # PID resolved but psutil cannot see it (privilege boundary in
            # rootless docker). The helper still authorizes via the registry,
            # so we keep the pid but skip the create_time fingerprint.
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
            # ----- Step 5b: opt-in mgmt0 attach (#287) ---------------------
            # Same helper-verb sequence as lab interfaces, onto the per-lab
            # mgmt bridge with a host-assigned static address.  The mgmt
            # host end joins ``provisioned_host_ends`` so the rollback sweep
            # and the stop-path ``veth_host_ends`` loop cover it unchanged.
            if mgmt_runtime:
                self._attach_docker_mgmt_initial(
                    lab_id=lab_id,
                    node_id=node_id,
                    pid=pid,
                    bridge_name=mgmt_runtime["bridge_name"],
                    container_ip_cidr=mgmt_runtime["container_ip_cidr"],
                    provisioned_host_ends=provisioned_host_ends,
                )
        except Exception:
            # ----- Step 6: rollback on partial veth setup -----------------
            self._discard_docker_container(docker_binary, container_name, pid, provisioned_host_ends)
            raise

        # ----- Step 7: console and port forward proxies --------------------
        # docker run --network=none never spawns docker-proxy, so the
        # advertised host port for the console (-p HOST:CONTAINER above) is
        # unreachable.  Splice the host port into the container's netns via
        # the privileged helper.  A console whose rule is a port forward is
        # served by that forward's proxy.
        try:
            self._start_forward_proxies(lab_id, node_id, "docker", pid, planned_forwards)
        except Exception as exc:
            self._discard_docker_container(docker_binary, container_name, pid, provisioned_host_ends)
            raise NodeRuntimeError(f"Failed to start a port forward proxy: {exc}") from exc

        console_proxy_pid: int | None = forward_by_role["primary"]["proxy_pid"] if "primary" in forward_by_role else None
        if "primary" not in forward_by_role:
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

        second_console_proxy_pid: int | None = forward_by_role["second"]["proxy_pid"] if "second" in forward_by_role else None
        if second_console_mode and "second" not in forward_by_role:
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
            "container_name": container_name,
            "container_id": result.stdout.strip(),
            "pid": pid,
            "pid_create_time": pid_create_time,
            "console_proxy_pid": console_proxy_pid,
            "port_forwards": planned_forwards,
            "work_dir": str(work_dir),
            "stdout_log": str(work_dir / "stdout.log"),
            "stderr_log": str(work_dir / "stderr.log"),
            "command": cmd,
            # network_names retained for backwards compatibility with
            # existing readers (live-MAC, log readers); no Docker network
            # actually exists post-US-203.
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
            # US-287: opt-in management attachment (None when not opted in).
            "mgmt": (
                {
                    "iface": "mgmt0",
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

    def _ensure_docker_mgmt_bridge(
        self, lab_id: str, node_id: int, lab_data: dict[str, Any]
    ) -> dict[str, Any]:
        """Ensure the per-lab ``mgmt`` bridge exists and pick the node's address.

        Subnet choice is deterministic per (instance, lab) with collision
        avoidance: candidate third octets come from
        ``host_net.mgmt_subnet_candidates`` and the first /24 of
        172.16.0.0/16 not owned by another host interface wins.  An
        existing mgmt bridge is reused as-is — its already-assigned
        gateway keeps the lab's mgmt subnet stable across restarts; a
        bridge without an address gets one added.

        Returns ``{bridge_name, gateway_cidr, container_ip_cidr}`` where
        ``container_ip_cidr`` is the static address handed to the node's
        ``mgmt0``: ``172.16.X.<host octet>/24``, the node's deterministic octet. The bridge
        gateway ``.1`` is never handed to a node.

        Raises ``NodeRuntimeError`` when no candidate subnet is free, or when
        another running container may hold the node's address.
        """
        bridge = host_net.mgmt_bridge_name(lab_id)
        owned: dict[str, str] = {}
        for iface, cidr in host_net.list_ipv4_addrs():
            owned.setdefault(iface, cidr)

        if host_net.bridge_exists(bridge):
            gateway_cidr = owned.get(bridge)
            if not gateway_cidr:
                gateway_cidr = self._pick_mgmt_gateway_cidr(lab_id, owned, owner=bridge)
                host_net.bridge_addr_add(bridge, gateway_cidr)
        else:
            gateway_cidr = self._pick_mgmt_gateway_cidr(lab_id, owned, owner=bridge)
            host_net.bridge_add(bridge)
            host_net.link_up(bridge)
            host_net.bridge_addr_add(bridge, gateway_cidr)

        subnet = ipaddress.ip_network(gateway_cidr, strict=False)
        host_octet = _mgmt_host_octet(node_id)
        container_ip = f"{subnet.network_address + host_octet}/24"
        return {
            "bridge_name": bridge,
            "gateway_cidr": str(gateway_cidr),
            "container_ip_cidr": container_ip,
        }

    def _check_mgmt_address_available(self, lab_id: str, node_id: int) -> None:
        """Fail closed if a running node of the lab could use the same management address."""
        with self._lock:
            records = list(self._registry.values())
        for record in records:
            other_id = int(record.get("node_id") or 0)
            if (
                record.get("lab_id") == lab_id
                and other_id != node_id
                and isinstance(record.get("mgmt"), dict)
                and _mgmt_host_octet(other_id) == _mgmt_host_octet(node_id)
                and self._is_runtime_alive(record)
            ):
                raise NodeRuntimeError("A running node may already use this management address")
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
        for other_id in range(1, host_net.MAX_NODE_ID + 1):
            if other_id != node_id and _mgmt_host_octet(other_id) == _mgmt_host_octet(node_id):
                if self._container_name(lab_id, other_id) in names:
                    raise NodeRuntimeError("A running node may already use this management address")

    def _pick_mgmt_gateway_cidr(
        self,
        lab_id: str,
        owned: dict[str, str],
        *,
        owner: str,
    ) -> str:
        """Return ``172.16.X.1/24`` for the first candidate /24 with no clash.

        Candidates come from ``host_net.mgmt_subnet_candidates``; a /24 is
        rejected when a host interface other than ``owner`` already holds an
        address overlapping it (partial ranges included).
        """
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
    ) -> None:
        """Attach the opt-in ``mgmt0`` interface for a freshly-started container.

        Same sequence shape as :meth:`_attach_docker_interface_initial` but
        with a host-assigned static address and **no default route** —
        ``mgmt0`` is on-link only (host + mgmt peers in the same lab), so a
        lab node cannot silently reach the internet or other labs through
        the management plane.  The host end is appended to
        ``provisioned_host_ends`` BEFORE the kernel object is created so
        the caller's rollback path sweeps a partially-created pair.
        """
        host_end = host_net.mgmt_veth_host_name(lab_id, node_id)
        peer_end = host_net.mgmt_veth_peer_name(lab_id, node_id)

        provisioned_host_ends.append(host_end)
        host_net.veth_pair_add(host_end, peer_end)
        host_net.link_master_any(host_end, bridge_name)
        host_net.link_up(host_end)
        host_net.link_netns(peer_end, pid)
        host_net.link_set_name_in_netns(pid, peer_end, "mgmt0")
        host_net.addr_add_in_netns(pid, "mgmt0", container_ip_cidr)
        host_net.addr_up_in_netns(pid, "mgmt0")

    @contextmanager
    def _mgmt_address_lock(self, lab_id: str, node_id: int) -> Iterator[None]:
        """Let one node at a time take an address on a lab's management bridge.

        A node whose deterministic address may belong to a running node that
        this backend does not track is refused.
        """
        from app.services.lab_lock import lab_lock, LabLockTimeout

        lock_name = "mgmt-" + hashlib.sha256(lab_id.encode()).hexdigest()
        try:
            with lab_lock(lock_name, self.runtime_dir, timeout_s=60, namespace=False):
                self._check_mgmt_address_available(lab_id, node_id)
                yield
        except LabLockTimeout as exc:
            raise NodeRuntimeError("Timed out waiting for management address allocation") from exc

    @staticmethod
    def _mgmt_nic_index(node: dict[str, Any]) -> int | None:
        """Return the guest NIC index a QEMU node's management NIC occupies; ``None`` without one."""
        if not _mgmt_access_enabled(node):
            return None
        extras = _node_extras(node)
        ethernet = int(node.get("ethernet", 0) or 0)
        position = (_extra_str(extras, "mgmt_nic_position") or "last").strip().lower()
        index: int | None = None
        if position == "last":
            index = ethernet
        elif position == "first" and ethernet > 0:
            index = 0
        elif position == "manual" and str(extras.get("mgmt_nic_index", "")).strip().isdecimal():
            index = int(str(extras["mgmt_nic_index"]).strip())
        if index is None or not 0 <= index <= ethernet:
            raise NodeRuntimeError(
                "A management NIC needs extras.mgmt_nic_position 'last', 'first' on a node with "
                "interfaces, or 'manual' with a mgmt_nic_index from 0 to the interface count."
            )
        return index

    def _qemu_mgmt_plan(self, lab_id: str, node: dict[str, Any]) -> dict[str, Any] | None:
        """Describe a QEMU node's management NIC; ``None`` when the node has none.

        ``index`` is the guest NIC the node sees and ``tap`` its host end.
        ``dhcp_client`` puts the NIC on the lab's management bridge ``bridge``
        with a reservation for ``mac``. ``static`` and ``dhcp_server`` give the
        node a segment of its own (``bridge``, ``netns``, ``host_veth``,
        ``peer_veth``) whose host end the helper configures.
        """
        index = self._mgmt_nic_index(node)
        if index is None:
            return None
        extras = _node_extras(node)
        node_id = int(node["id"])
        mode = (_extra_str(extras, "mgmt_mode") or "dhcp_client").strip().lower()
        if mode not in MGMT_MODES:
            raise NodeRuntimeError(f"Invalid extras.mgmt_mode: {mode!r}")
        plan: dict[str, Any] = {
            "index": index,
            "mode": mode,
            "tap": host_net.mgmt_tap_name(lab_id, node_id),
            "mac": self._mac_for_index(node.get("firstmac") or extras.get("firstmac"), index),
        }
        if mode == "dhcp_client":
            return plan
        plan.update(
            bridge=host_net.oob_bridge_name(lab_id, node_id),
            netns=host_net.oob_netns_name(lab_id, node_id),
            host_veth=host_net.oob_veth_host_name(lab_id, node_id),
            peer_veth=host_net.oob_veth_peer_name(lab_id, node_id),
        )
        try:
            if mode == "static":
                if not _extra_str(extras, "mgmt_static_cidr"):
                    raise ValueError("extras.mgmt_static_cidr is required when extras.mgmt_mode is 'static'.")
                plan["host_cidr"] = resolve_mgmt_host_cidr(
                    _extra_str(extras, "mgmt_static_cidr"), _extra_str(extras, "mgmt_host_ip")
                )[2]
            else:
                plan["dhcp_target"] = validate_mgmt_dhcp_target(extras.get("mgmt_dhcp_target"))
        except ValueError as exc:
            raise NodeRuntimeError(str(exc)) from exc
        return plan

    @staticmethod
    def _refuse_links_on_mgmt_nic(lab_data: dict[str, Any], node: dict[str, Any], index: int) -> None:
        """Refuse to start a node whose management NIC sits on an interface a link or network uses."""
        if index >= int(node.get("ethernet", 0) or 0):
            return
        node_id = str(node.get("id", 0))
        linked = any(
            isinstance(endpoint, dict)
            and str(endpoint.get("node_id")) == node_id
            and int(endpoint.get("interface_index", 0) or 0) == index
            for link in lab_data.get("links") or []
            for endpoint in (link.get("from"), link.get("to"))
        )
        attached = any(
            isinstance(interface, dict)
            and int(interface.get("index", -1)) == index
            and int(interface.get("network_id") or 0) > 0
            for interface in node.get("interfaces") or []
        )
        if linked or attached:
            raise NodeRuntimeError(
                f"Interface {index} of node {node_id} is reserved for the management NIC; move the link off it."
            )

    def _sync_mgmt_dnsmasq(
        self, lab_id: str, bridge: str, gateway_cidr: str, starting: dict[str, Any] | None = None
    ) -> None:
        """Bring the DHCP server on a lab's management bridge in line with the QEMU nodes that use it.

        Every running QEMU node whose management NIC takes its address on
        ``bridge`` gets a reservation for its MAC. The server stops once the
        last of them is gone. ``starting`` is a node being started, which the
        registry does not list yet; without it the server is left alone while
        a node of the lab is being started, because that start sets it.
        """
        with _mgmt_sync_lock:
            if starting is None and any(pending_lab == lab_id for pending_lab, _node in _mgmt_starting):
                return
            reservations: list[tuple[str, str]] = []
            if starting is not None:
                reservations.append((starting["mac"], starting["ip"]))
            with self._lock:
                records = list(self._registry.values())
            for record in records:
                mgmt = record.get("mgmt")
                if (
                    record.get("lab_id") == lab_id
                    and record.get("kind") == "qemu"
                    and isinstance(mgmt, dict)
                    and mgmt.get("mode") == "dhcp_client"
                    and mgmt.get("bridge") == bridge
                    and self._is_runtime_alive(record)
                ):
                    reservations.append((mgmt["mac"], mgmt["ip"]))
            if not reservations:
                host_net.dnsmasq_stop(bridge)
                return
            gateway = ipaddress.IPv4Interface(gateway_cidr)
            network = int(gateway.network.network_address)
            host_net.dnsmasq_start_isolated(
                bridge,
                gateway.ip.compressed,
                str(ipaddress.IPv4Address(network + _MGMT_FIRST_OCTET)),
                str(ipaddress.IPv4Address(network + _MGMT_FIRST_OCTET + _MGMT_OCTET_COUNT - 1)),
                dhcp_hosts=reservations,
            )

    def _wire_qemu_mgmt(self, lab_id: str, node_id: int, mgmt: dict[str, Any], pid: int) -> None:
        """Connect the management NIC of a QEMU node that has just started."""
        if mgmt["mode"] == "dhcp_client":
            with _mgmt_sync_lock:
                _mgmt_starting.add((lab_id, node_id))
            try:
                self._sync_mgmt_dnsmasq(lab_id, mgmt["bridge"], mgmt["gateway_cidr"], starting=mgmt)
            except BaseException:
                with _mgmt_sync_lock:
                    _mgmt_starting.discard((lab_id, node_id))
                raise
            return
        try:
            host_net.oob_netns_setup(
                mgmt["netns"], mgmt["bridge"], mgmt["host_veth"], mgmt["peer_veth"], pid,
                host_cidr=mgmt.get("host_cidr"),
                dhcp_client=mgmt["mode"] == "dhcp_server",
                dhcp_target=mgmt.get("dhcp_target"),
            )
            host_net.link_master_any(mgmt["tap"], mgmt["bridge"])
            host_net.link_up(mgmt["tap"])
        except host_net.HostNetError as exc:
            raise NodeRuntimeError(f"Management NIC setup failed: {exc}") from exc

    def _undo_qemu_start(self, process: subprocess.Popen[bytes], lab_id: str, node_id: int) -> None:
        """Terminate a QEMU process whose node cannot be wired, and sweep what its start created."""
        try:
            os.killpg(process.pid, signal.SIGTERM)
        except ProcessLookupError:
            pass
        self._unregister_pid(process.pid)
        host_net.sweep_node_host_ifaces(lab_id, node_id)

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
        if runtime.get("mgmt_nic_index") == int(interface_index):
            raise NodeRuntimeError(
                f"Interface {interface_index} on node {node_id} is reserved for the management NIC."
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

    @staticmethod
    def _qga_read_response(
        client: socket.socket,
        deadline: float,
        *,
        expected_id: int | None = None,
        strict: bool = False,
    ) -> dict[str, Any]:
        """Read a response, discarding stale data until the sync token matches."""
        response = bytearray()
        in_frame = expected_id is None
        while True:
            if expected_id is not None:
                while (sentinel := response.find(b"\xff")) >= 0:
                    del response[:sentinel + 1]
                    in_frame = True
                if not in_frame:
                    response.clear()
            newline = response.find(b"\n")
            if newline >= 0 and in_frame:
                line = bytes(response[:newline]).strip()
                del response[:newline + 1]
                if not line:
                    continue
                try:
                    parsed = json.loads(line)
                except (UnicodeDecodeError, json.JSONDecodeError, RecursionError):
                    if strict:
                        raise ValueError("QEMU guest-agent returned malformed JSON")
                    continue
                if not isinstance(parsed, dict):
                    if strict:
                        raise ValueError("QEMU guest-agent returned a non-object response")
                    continue
                if expected_id is None or parsed.get("return") == expected_id:
                    return parsed
                in_frame = False
                continue
            if len(response) > 65536:
                raise OSError("QEMU guest-agent response is too large")
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                if strict and response:
                    raise ValueError("QEMU guest-agent returned a truncated response")
                raise socket.timeout("QEMU guest-agent response timed out")
            client.settimeout(remaining)
            try:
                chunk = client.recv(4096)
            except socket.timeout as exc:
                if strict and response:
                    raise ValueError("QEMU guest-agent returned a truncated response") from exc
                raise
            if not chunk:
                raise EOFError("QEMU guest-agent closed before replying")
            response.extend(chunk)

    @staticmethod
    def _verify_qga_peer(
        client: socket.socket,
        expected_pid: int | None,
        expected_create_time: float | None,
        socket_path: str = "",
    ) -> None:
        _verify_unix_process_peer(
            client, expected_pid, expected_create_time, "QEMU guest-agent socket", socket_path
        )

    def _qga_command(
        self,
        socket_path: str,
        command: str,
        arguments: dict[str, Any] | None = None,
        *,
        expect_reply: bool = True,
        no_reply_is_success: bool = False,
        expected_pid: int | None = None,
        expected_create_time: float | None = None,
    ) -> dict[str, Any] | None:
        """Synchronize a QGA stream, then send one guest-agent command."""
        if not socket_path:
            raise OSError("QEMU guest-agent socket is unavailable")
        deadline = time.monotonic() + QEMU_GUEST_AGENT_TIMEOUT_SECONDS
        sync_id = int.from_bytes(os.urandom(8), "big") & ((1 << 63) - 1)
        command_lock = _qga_command_lock(socket_path)
        remaining = deadline - time.monotonic()
        if remaining <= 0 or not command_lock.acquire(timeout=remaining):
            raise socket.timeout("QEMU guest-agent command lock timed out")
        try:
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
                client.settimeout(max(0.001, deadline - time.monotonic()))
                client.connect(socket_path)
                self._verify_qga_peer(
                    client, expected_pid, expected_create_time, socket_path
                )
                sync = {
                    "execute": "guest-sync-delimited",
                    "arguments": {"id": sync_id},
                }
                client.sendall(b"\xff" + json.dumps(sync).encode("utf-8") + b"\r\n")
                self._qga_read_response(client, deadline, expected_id=sync_id)
                request: dict[str, Any] = {"execute": command}
                if arguments is not None:
                    request["arguments"] = arguments
                client.sendall(json.dumps(request).encode("utf-8") + b"\r\n")
                if not expect_reply:
                    return None
                reply_deadline = (
                    time.monotonic() + QEMU_GUEST_AGENT_TIMEOUT_SECONDS
                    if no_reply_is_success
                    else deadline
                )
                try:
                    return self._qga_read_response(client, reply_deadline, strict=True)
                except socket.timeout:
                    if no_reply_is_success:
                        return None
                    raise
        finally:
            command_lock.release()

    def _qga_socket_path(self, runtime: dict[str, Any]) -> str:
        path = runtime.get("qga_socket")
        command = runtime.get("command") or []
        configured, command_path = self._qga_guest_port(command) if command else (False, None)
        work_dir = runtime.get("work_dir")
        if not work_dir and runtime.get("qmp_socket"):
            work_dir = str(Path(runtime["qmp_socket"]).parent)
        if not path:
            path = command_path
        if path and not Path(path).is_absolute() and work_dir:
            path = str(Path(work_dir) / path)
        if not path and command:
            return ""
        if not path and work_dir:
            path = str(Path(work_dir) / "qga.sock")
        if not path and runtime.get("lab_id") and runtime.get("node_id") is not None:
            path = str(self._work_dir(runtime["lab_id"], int(runtime["node_id"])) / "qga.sock")
        return str(path or "")

    def _qga_agent_responding(self, runtime: dict[str, Any]) -> bool:
        if runtime.get("pid") is None or runtime.get("pid_create_time") is None:
            return False
        try:
            response = self._qga_command(
                self._qga_socket_path(runtime),
                "guest-ping",
                expected_pid=int(runtime["pid"]),
                expected_create_time=float(runtime["pid_create_time"]),
            )
        except (OSError, EOFError, ValueError, json.JSONDecodeError):
            return False
        return bool(response and "return" in response and "error" not in response)

    def qemu_guest_agent_running(self, lab_id: str, node_id: int) -> bool:
        """Probe the guest agent for a node owned by this compute host."""
        runtime = self._runtime_record(lab_id, node_id)
        return bool(runtime and runtime.get("kind") == "qemu" and self._qga_agent_responding(runtime))

    def qemu_guest_agent_status_for_node(
        self, lab_data: dict[str, Any], node_id: int
    ) -> bool:
        """Probe a local or remotely placed QEMU node for extended node info."""
        lab_id = self._lab_id(lab_data)
        node = (lab_data.get("nodes") or {}).get(str(node_id))
        if not lab_id or not isinstance(node, dict) or node.get("type") != "qemu":
            return False
        cluster = self._cluster()
        entry = cluster.get(lab_id, node_id) if cluster else None
        if entry is not None and cluster.target(entry) not in (None, cluster.local_id):
            if entry["state"] != "running":
                return False
            try:
                status = cluster.query("qemu_guest_agent_status", entry)
            except Exception:  # noqa: BLE001 — an unavailable host means unavailable status
                _logger.debug("Could not read remote QEMU guest-agent status", exc_info=True)
                return False
            return isinstance(status, dict) and status.get("running") is True
        return self.qemu_guest_agent_running(lab_id, node_id)

    @classmethod
    def _effective_qmp_socket(cls, runtime: dict[str, Any]) -> str:
        command = runtime.get("command") or []
        work_dir_value = runtime.get("work_dir")
        if command and work_dir_value:
            effective = cls._qmp_socket_from_command(command, Path(work_dir_value))
            if effective:
                return effective
        return str(runtime.get("qmp_socket") or "")

    def _request_qemu_graceful_shutdown(
        self, runtime: dict[str, Any], *, deadline: float | None = None
    ) -> bool:
        """Request guest-agent shutdown when healthy, otherwise ACPI powerdown."""
        qga_path = self._qga_socket_path(runtime)
        try:
            if self._qga_agent_responding(runtime):
                response = self._qga_command(
                    qga_path,
                    "guest-shutdown",
                    no_reply_is_success=True,
                    expected_pid=int(runtime["pid"]) if runtime.get("pid") is not None else None,
                    expected_create_time=(
                        float(runtime["pid_create_time"])
                        if runtime.get("pid_create_time") is not None
                        else None
                    ),
                )
                if response is None or ("return" in response and "error" not in response):
                    return True
        except (OSError, EOFError, ValueError, json.JSONDecodeError):
            pass
        qmp_path = self._effective_qmp_socket(runtime)
        if qmp_path:
            try:
                timeout = None if deadline is None else deadline - time.monotonic()
                if timeout is None or timeout > 0:
                    if timeout is None:
                        self._qmp_command(
                            qmp_path,
                            "system_powerdown",
                            expected_pid=runtime.get("pid"),
                            expected_create_time=runtime.get("pid_create_time"),
                        )
                    else:
                        self._qmp_command(
                            qmp_path,
                            "system_powerdown",
                            timeout=timeout,
                            expected_pid=runtime.get("pid"),
                            expected_create_time=runtime.get("pid_create_time"),
                        )
            except Exception:  # noqa: BLE001 — forced shutdown remains the fallback
                _logger.debug("QMP ACPI shutdown request failed", exc_info=True)
        return False

    def _qmp_command(
        self,
        socket_path: str,
        command: str,
        arguments: dict[str, Any] | None = None,
        *,
        timeout: float | None = None,
        expected_pid: int | None = None,
        expected_create_time: float | None = None,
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
            if client is _default_qmp_client and (
                timeout is not None or expected_pid is not None
            ):
                return _qmp_send_with_args(
                    socket_path,
                    command,
                    arguments,
                    timeout=2.0 if timeout is None else timeout,
                    expected_pid=expected_pid,
                    expected_create_time=expected_create_time,
                )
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
            if 0 <= index < boot_ethernet and index not in expected and entry.get("boot_nic"):
                tap = entry.get("tap_name") or host_net.tap_name(lab_id, node_id, index)
                if recorded_taps.setdefault(index, tap) != tap:
                    failures[index] = "Conflicting stale TAP records for this interface."

        for index in range(boot_ethernet):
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
        mgmt_index = runtime.get("mgmt_nic_index")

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
                # Issue #175 (C2): lab.json may carry node_id as str (manual
                # edit / migration / 3rd-party tooling). A bare `!=` against
                # an int silently skips the endpoint and Phase 2 then tears
                # down ALL boot-NIC attachments. Match the int(...) pattern
                # used by every other link-parsing loop in this file.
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
                # We only reconcile boot ifaces here, and never the one the
                # management NIC occupies.
                if idx >= boot_ethernet or idx == mgmt_index:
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
            self._reconcile_boot_taps(lab_id, node_id, boot_ethernet, expected, attachments)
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
            if idx in expected or idx in recorded_boot_indices or idx in host_failures or idx == mgmt_index:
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
        planned_forwards = self._plan_docker_port_forwards(node, self._resolve_effective_port_forwards(node))
        forward_by_role = {entry["console_role"]: entry for entry in planned_forwards if entry["console_role"]}
        console_port = (
            forward_by_role["primary"]["host_port"]
            if "primary" in forward_by_role
            else self._allocate_console_port(console_mode)
        )
        second_console_mode = node.get("second_console") or None
        second_console_port = (
            forward_by_role["second"]["host_port"]
            if "second" in forward_by_role
            else self._allocate_console_port(second_console_mode) if second_console_mode else None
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

        try:
            self._start_forward_proxies(lab_id, node_id, "docker", pid, planned_forwards)
        except Exception as exc:
            _logger.warning(
                "port forward proxies failed to start while reconciling lab=%s node=%s: %s",
                lab_id,
                node_id,
                exc,
            )

        console_proxy_pid: int | None = forward_by_role["primary"]["proxy_pid"] if "primary" in forward_by_role else None
        if "primary" not in forward_by_role:
            try:
                console_proxy_pid = host_net.console_proxy_start(
                    node_pid=pid,
                    listen_port=int(console_port),
                    target_port=self._docker_container_console_port(console_mode, _node_extras(node)),
                    log_id=host_net.console_proxy_log_id(lab_id, node_id),
                )
            except Exception as exc:
                _logger.warning(
                    "console proxy failed to start while reconciling lab=%s node=%s: %s",
                    lab_id,
                    node_id,
                    exc,
                )

        # Secondary console proxy (#268): re-spawned on adoption since the
        # netns-spliced forwarder from the original start is gone after a
        # backend restart.
        second_console_proxy_pid: int | None = forward_by_role["second"]["proxy_pid"] if "second" in forward_by_role else None
        if second_console_port is not None and "second" not in forward_by_role:
            try:
                second_console_proxy_pid = host_net.console_proxy_start(
                    node_pid=pid,
                    listen_port=int(second_console_port),
                    target_port=int(
                        self._docker_container_console_port(
                            second_console_mode, _node_extras(node)
                        )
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

        attachments = self._docker_attachments(lab_data, node)
        network_specs = self._docker_network_specs(lab_data, node)
        work_dir = self._work_dir(lab_id, node_id)
        work_dir.mkdir(parents=True, exist_ok=True)
        quota_cpu, quota_ram = self._docker_state_quota_resources(state, node)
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
            "container_name": container_name,
            "container_id": self._docker_container_id(docker_binary, container_name)
            or container_name,
            "pid": pid,
            "pid_create_time": pid_create_time,
            "console_proxy_pid": console_proxy_pid,
            "port_forwards": planned_forwards,
            "work_dir": str(work_dir),
            "stdout_log": str(work_dir / "stdout.log"),
            "stderr_log": str(work_dir / "stderr.log"),
            "command": [],
            "network_names": [spec["name"] for spec in network_specs],
            "veth_host_ends": [
                host_net.veth_host_name(lab_id, node_id, a["interface_index"])
                for a in attachments
            ],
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

        attachments: list[dict[str, Any]] = []
        seen_indices: set[int] = set()
        for index, interface in enumerate(node.get("interfaces", []) or []):
            if not isinstance(interface, dict):
                continue
            interface_index = int(interface.get("index", index))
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
        if self._cleanup_process(pid, expected_create_time) is not None:
            raise NodeRuntimeError("The node process is still running after termination.")

    def _stop_qemu_runtime(self, runtime: dict[str, Any], *, confirm_stopped: bool = False) -> None:
        self._terminate_qemu_runtime(runtime, confirm_stopped=confirm_stopped)
        mgmt = runtime.get("mgmt")
        if isinstance(mgmt, dict) and runtime.get("lab_id") and runtime.get("node_id") is not None:
            lab_id, node_id = runtime["lab_id"], int(runtime["node_id"])
            if mgmt.get("mode") == "dhcp_client":
                self._sync_mgmt_dnsmasq(lab_id, mgmt["bridge"], mgmt["gateway_cidr"])

    def _terminate_qemu_runtime(self, runtime: dict[str, Any], *, confirm_stopped: bool = False) -> None:
        pid = runtime.get("pid")
        if not pid:
            if confirm_stopped:
                raise NodeRuntimeError("QEMU runtime has no process identity to verify.")
            self._cleanup_qemu_resources(runtime)
            return
        expected = runtime.get("pid_create_time")
        if expected is None:
            raise NodeRuntimeError("QEMU runtime has no recorded process start time.")
        process = self._cleanup_process(pid, expected)
        if process is None:
            self._cleanup_qemu_resources(runtime)
            return

        deadline = time.monotonic() + QEMU_GRACEFUL_SHUTDOWN_TIMEOUT_SECONDS
        self._request_qemu_graceful_shutdown(runtime, deadline=deadline)
        self._wait_for_qemu_shutdown(runtime, pid, expected, deadline)

        self._cleanup_qemu_resources(runtime)

    def _cleanup_qemu_resources(self, runtime: dict[str, Any]) -> None:
        lab_id = runtime.get("lab_id")
        node_id = runtime.get("node_id")
        if not lab_id or node_id is None:
            raise NodeRuntimeError("QEMU runtime has no lab/node ownership for cleanup.")
        self._stop_port_forward_proxies(runtime, console_pids=set())
        self._sweep_qemu_taps(runtime)
        host_net.sweep_node_host_ifaces(lab_id, int(node_id))
        self._unregister_pid(runtime.get("pid"), lab_id, node_id)

    def _wait_for_qemu_shutdown(
        self,
        runtime: dict[str, Any],
        pid: int,
        expected_create_time: float,
        deadline: float,
    ) -> None:
        qmp_path = self._effective_qmp_socket(runtime)
        command = runtime.get("command") or []
        no_shutdown = "-no-shutdown" in command or "--no-shutdown" in command
        for index, token in enumerate(command):
            if token in ("-action", "--action") and index + 1 < len(command):
                action = command[index + 1]
            elif token.startswith(("-action=", "--action=")):
                action = token.split("=", 1)[1]
            else:
                continue
            if "shutdown=pause" in action.split(","):
                no_shutdown = True
        next_qmp_check = 0.0

        while True:
            process = self._cleanup_process(pid, expected_create_time)
            if process is None:
                return
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            try:
                process.wait(timeout=min(1.0, remaining))
                return
            except psutil.NoSuchProcess:
                return
            except psutil.TimeoutExpired:
                pass
            except psutil.Error as exc:
                raise NodeRuntimeError("Could not wait for the QEMU process to stop.") from exc

            now = time.monotonic()
            if now >= deadline:
                break
            if no_shutdown and qmp_path and now >= next_qmp_check:
                try:
                    qmp_timeout = min(0.5, max(0.001, deadline - now))
                    status = self._qmp_command(
                        qmp_path,
                        "query-status",
                        timeout=qmp_timeout,
                        expected_pid=pid,
                        expected_create_time=expected_create_time,
                    ).get("return", {}).get("status")
                    if status == "shutdown":
                        # QEMU launched with -no-shutdown stays alive after the guest halts.
                        remaining = deadline - time.monotonic()
                        if remaining > 0:
                            self._qmp_command(
                                qmp_path,
                                "quit",
                                timeout=min(0.5, remaining),
                                expected_pid=pid,
                                expected_create_time=expected_create_time,
                            )
                except Exception:  # noqa: BLE001 — continue waiting, then verify before forcing
                    _logger.debug("QMP shutdown status check failed", exc_info=True)
                next_qmp_check = now + 1

        _logger.warning(
            "QEMU process %s did not stop after %s seconds; forcing it off",
            pid,
            QEMU_GRACEFUL_SHUTDOWN_TIMEOUT_SECONDS,
        )
        self._force_qemu_process(pid, expected_create_time, runtime)

    def _force_qemu_process(
        self, pid: int, expected_create_time: float, runtime: dict[str, Any]
    ) -> None:
        # Never signal a recycled PID; retain the runtime record if identity cannot be proven.
        process = self._cleanup_process(pid, expected_create_time)
        if process is None:
            return
        try:
            process.kill()
        except psutil.NoSuchProcess:
            pass
        except psutil.AccessDenied:
            host_net.qemu_process_signal(
                pid,
                "kill",
                lab_id=str(runtime.get("lab_id") or ""),
                node_id=int(runtime["node_id"]) if runtime.get("node_id") is not None else None,
            )
        self._confirm_process_exit(pid, expected_create_time)

    @staticmethod
    def _sweep_qemu_taps(runtime: dict[str, Any]) -> None:
        for tap in runtime.get("tap_names", []) or []:
            host_net.try_link_del(tap)

    @staticmethod
    def _unregister_pid(
        pid: int | None, lab_id: str | None = None, node_id: int | None = None
    ) -> None:
        if not pid:
            return
        try:
            if lab_id is not None and node_id is not None:
                runtime_pids.unregister(int(pid), lab_id=lab_id, node_id=node_id)
            else:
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

        # Stop the console TCP forwarder before tearing down the container so
        # in-flight client connections see a clean refused-after-stop instead
        # of hanging until the proxy notices the netns is gone. The secondary
        # console forwarder (#268), when present, goes first.
        second_proxy_pid = runtime.get("second_console_proxy_pid")
        if second_proxy_pid:
            try:
                host_net.console_proxy_stop(int(second_proxy_pid))
            except Exception:
                pass

        proxy_pid = runtime.get("console_proxy_pid")
        if proxy_pid:
            try:
                host_net.console_proxy_stop(int(proxy_pid))
            except Exception:
                pass

        self._stop_port_forward_proxies(runtime, console_pids={second_proxy_pid, proxy_pid})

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
        work_dir = self._work_dir(lab_id, node_id)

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
                node_work_dir=work_dir,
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
            console_proxy_pid = host_net.console_proxy_start(
                node_pid=0,
                listen_port=console_port,
                target_port=int(launcher_record["console_internal_port"]),
                log_id=host_net.console_proxy_log_id(lab_id, node_id),
                watch_pid=int(launcher_record["hypervisor_pid"]),
            )
        except Exception:
            # If the proxy fails to start, tear the VM back down so the
            # operator gets a "start failed" instead of a half-running
            # node with an unreachable console.
            try:
                DynamipsLauncher.instance().stop_node(launcher_record)
            except Exception:  # noqa: BLE001
                pass
            workspace = str(launcher_record.get("workspace") or ".")
            if workspace != ".":
                from app.services.runtime.dynamips_snapshot import DynamipsSnapshotStore

                DynamipsSnapshotStore.discard_work(work_dir, workspace)
            for tap in provisioned_taps:
                host_net.try_link_del(tap)
            raise

        from app.services.runtime.dynamips_snapshot import (
            DynamipsSnapshotError,
            DynamipsSnapshotStore,
            DynamipsSource,
        )

        current_source = DynamipsSource(
            workspace=str(launcher_record.get("workspace") or "."),
            platform=str(launcher_record["platform"]),
            vm_name=str(launcher_record["vm_name"]),
            vm_id=int(launcher_record["vm_id"]),
            hypervisor_port=int(launcher_record["hypervisor_port"]),
            hypervisor_pid=int(launcher_record["hypervisor_pid"]),
        )
        try:
            previous_source = DynamipsSnapshotStore.publish_source(work_dir, current_source)
        except DynamipsSnapshotError as exc:
            try:
                host_net.console_proxy_stop(console_proxy_pid)
            except Exception:  # noqa: BLE001
                pass
            try:
                DynamipsLauncher.instance().stop_node(launcher_record)
            except Exception:  # noqa: BLE001
                pass
            if current_source.workspace != ".":
                DynamipsSnapshotStore.discard_work(work_dir, current_source.workspace)
            for tap in provisioned_taps:
                host_net.try_link_del(tap)
            raise NodeRuntimeError("Failed to record the Dynamips launch source.") from exc
        DynamipsSnapshotStore.cleanup_superseded_work(work_dir, previous_source, current_source.workspace)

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
            "workspace": current_source.workspace,
            "hypervisor_port": launcher_record["hypervisor_port"],
            "hypervisor_pid": launcher_record["hypervisor_pid"],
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

    def _dynamips_cleanup_anchor(self, lab_id: str, node_id: int) -> dict[str, Any]:
        """Best available identity record for wipe/delete, including stopped nodes."""
        from app.services.runtime.dynamips_snapshot import (
            DynamipsSnapshotError,
            DynamipsSnapshotStore,
        )

        runtime = self._runtime_record(lab_id, node_id, include_stopped=True, require_valid=True)
        if runtime:
            return runtime
        sidecar = self._dynamips_sidecar(lab_id, node_id)
        if sidecar:
            return sidecar
        try:
            source = DynamipsSnapshotStore.read_source(self._work_dir(lab_id, node_id))
        except DynamipsSnapshotError:
            return {}
        return asdict(source) if source is not None else {}

    def _delete_dynamips_vm_artifacts(self, lab_id: str, node_id: int, runtime: dict[str, Any]) -> None:
        from app.services.runtime.dynamips import DynamipsError, DynamipsLauncher

        try:
            DynamipsLauncher.instance().delete_vm_artifacts(
                runtime,
                lab_id=lab_id,
                node_id=node_id,
                node_work_dir=self._work_dir(lab_id, node_id),
            )
        except (DynamipsError, OSError) as exc:
            raise NodeRuntimeError(str(exc)) from exc

    @staticmethod
    def _dynamips_sidecar(lab_id: str, node_id: int, vm_name: str | None = None) -> dict[str, Any] | None:
        """The launcher's own runtime record, when a launch outlived its controller record.

        ``DynamipsLauncher`` persists ``dynamips.json`` under
        ``_DYNAMIPS_VM_ROOT/<vm_name>/`` before the controller records the
        launch, so a crash in that window is reconciled from here.
        """
        from app.services.runtime import dynamips as dynamips_mod
        from app.services.runtime.dynamips import DynamipsLauncher

        expected = vm_name or DynamipsLauncher._vm_name(lab_id, node_id)
        if not expected or expected in {".", ".."} or any(c in expected for c in "/\\\0"):
            return None
        vm_dir = dynamips_mod._DYNAMIPS_VM_ROOT / expected
        path = vm_dir / "dynamips.json"
        try:
            if vm_dir.is_symlink() or not path.is_file() or path.is_symlink():
                return None
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        if not isinstance(data, dict) or data.get("vm_name") != expected:
            return None
        return data

    def _dynamips_template_for_node(self, node: dict[str, Any]) -> dict[str, Any]:
        template = dict(self._resolve_template_for_node(node))
        extras = _node_extras(node)
        slot_keys = tuple(f"slot{i}" for i in range(7))
        for key in (
            "platform", "image", "ram", "idlepc", "idle_pc", "npe", "nvram", "midplane", "disk0", "config",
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

    def _qcow2_backing_file(self, qcow2_path: Path) -> str | None:
        qemu_img_binary = self._resolve_binary(self.settings.QEMU_IMG_BINARY)
        if not qemu_img_binary:
            return None
        try:
            result = subprocess.run(
                # -U reads an overlay that a running node holds locked.
                [qemu_img_binary, "info", "-U", "--output=json", str(qcow2_path)],
                capture_output=True,
                text=True,
                timeout=10,
            )
        except (OSError, subprocess.SubprocessError):
            return None
        if result.returncode != 0:
            return None
        try:
            info = json.loads(result.stdout)
        except json.JSONDecodeError:
            return None
        backing = info.get("backing-filename")
        return str(backing) if isinstance(backing, str) and backing else None

    def _ensure_qemu_overlays(
        self,
        work_dir: Path,
        node: dict[str, Any],
        disks: list[QemuDiskSpec],
        isos: list[Path],
    ) -> list[tuple[QemuDiskSpec, Path]]:
        # #701 Lane 2 / #767: a mutating operation — disk layout or config
        # restore — that crashed may have left a journal; converge it (files-
        # only — the runtime never writes lab.json) before either legacy or
        # managed disks are materialized.
        from app.services.node_disk_ops import recover_disks_journal

        recover_disks_journal(work_dir)
        # #701: a managed layout is authoritative; image media only supplies the ISOs.
        layout = disk_layout_from_extras(node)
        if layout is not None:
            return self._ensure_managed_disk_files(work_dir, node, layout)
        if not disks and not isos:
            raise NodeRuntimeError(f"QEMU base image not found for node image: {node.get('image')}")
        plan = plan_qemu_disks(node, disks)
        if len(plan) == 1:
            spec, overlay_name = plan[0]
            overlay_path = work_dir / overlay_name
            if not overlay_path.exists():
                self._create_qemu_overlay(overlay_path, spec.base_path if disks else None)
            return [(spec, overlay_path)]

        self._adopt_single_disk_overlay(work_dir, node, plan)
        overlays: list[tuple[QemuDiskSpec, Path]] = []
        for spec, overlay_name in plan:
            overlay_path = work_dir / overlay_name
            if not overlay_path.exists():
                self._create_qemu_overlay(overlay_path, spec.base_path)
            overlays.append((spec, overlay_path))
        return overlays

    def _ensure_managed_disk_files(
        self, work_dir: Path, node: dict[str, Any], layout: dict[str, Any]
    ) -> list[tuple[QemuDiskSpec, Path]]:
        """Materialize a managed layout's disks; ``[(spec, argv path)]`` for the command build.

        Each attached disk's data lives at ``<disk-id>.qcow2`` — created from its
        resolved backing file, or blank when it has none — with a presentation
        symlink at the name its slot's argv has always used. An ISO-only managed
        node gets no implicit blank disk (called-out difference from legacy).
        Nothing is touched before the whole layout validated. The work-dir
        journal is already converged by the common ``_ensure_qemu_overlays``
        entry, before any disk is materialized.
        """
        plan = plan_disks_from_layout(layout, work_dir, self.settings.IMAGES_DIR)
        for disk in plan:
            if disk.file_path.is_symlink() or (disk.file_path.exists() and not disk.file_path.is_file()):
                raise NodeRuntimeError(
                    f"Refusing to start node {node.get('name') or node.get('id')}: its disk file "
                    f"{disk.file_path.name} exists but is not a regular file."
                )
            if not disk.file_path.exists():
                if disk.link_path.exists() and not disk.link_path.is_symlink():
                    # The presentation name is still a plain file — an overlay that was
                    # never moved to its disk-id name. Replacing it with a link would
                    # discard the node's data, so refuse and leave everything as it is.
                    raise NodeRuntimeError(
                        f"Refusing to start node {node.get('name') or node.get('id')}: "
                        f"{disk.link_path.name} is a plain file but the layout keeps the disk "
                        f"at {disk.file_path.name}. Complete the disk migration or wipe the node."
                    )
                backing = (self.settings.IMAGES_DIR / disk.backing) if disk.backing else None
                self._create_qemu_overlay(disk.file_path, backing)
            self._ensure_disk_presentation_link(disk.link_path, disk.file_path)
        return [(disk.spec, disk.link_path) for disk in plan]

    @staticmethod
    def _ensure_disk_presentation_link(link_path: Path, file_path: Path) -> None:
        """Point ``link_path`` at ``file_path``'s name, atomically, whatever it is now.

        The link target is relative (a sibling file), and the swap goes through a
        temporary link plus :func:`os.replace`, so a crash leaves either the old
        name or the new link, never a half-written one. A stale link, a wrong
        target or a leftover plain file at the name (with the disk's data safe at
        its id-named file) is replaced; a directory is refused.
        """
        target = file_path.name
        if (
            link_path.is_symlink()
            and os.readlink(link_path) == target
            and link_path.resolve() == file_path.resolve()
        ):
            return
        temporary = link_path.with_name(f".{link_path.name}.link-tmp")
        try:
            temporary.unlink(missing_ok=True)
            os.symlink(target, temporary)
            os.replace(temporary, link_path)
        except OSError as exc:
            temporary.unlink(missing_ok=True)
            raise NodeRuntimeError(
                f"Could not present the node's disk {link_path.name} as {target}: {exc}"
            ) from exc

    def _create_qemu_overlay(self, overlay_path: Path, backing: Path | None) -> None:
        """Create ``overlay_path``: a copy-on-write overlay of ``backing``, or a blank 10G disk."""
        qemu_img_binary = self._resolve_binary(self.settings.QEMU_IMG_BINARY)
        if backing is not None and not qemu_img_binary:
            shutil.copy2(backing, overlay_path)
            return
        if not qemu_img_binary:
            raise NodeRuntimeError(
                f"qemu-img binary required to create blank install disk: {self.settings.QEMU_IMG_BINARY}"
            )
        command = [qemu_img_binary, "create", "-f", "qcow2"]
        if backing is None:
            command += [str(overlay_path), "10G"]
            failure = "Failed to create blank QCOW2 install disk"
        else:
            command += ["-b", str(backing), "-F", "qcow2", str(overlay_path)]
            failure = "Failed to create QCOW2 overlay"
        result = subprocess.run(command, capture_output=True, text=True)
        if result.returncode != 0:
            raise NodeRuntimeError(result.stderr.strip() or failure)

    def _adopt_single_disk_overlay(
        self, work_dir: Path, node: dict[str, Any], plan: list[tuple[QemuDiskSpec, str]]
    ) -> None:
        """Hand the overlay of a node that had one disk to the disk it was created from.

        The image gained disks since the node last started. The overlay carries its disk as
        the backing file, so it moves to that disk's file name. A node whose overlay matches
        no disk refuses to start instead of booting from a blank disk.
        """
        legacy = work_dir / _QEMU_SINGLE_OVERLAY_NAME
        if not legacy.exists() or legacy.is_symlink():
            return
        if any(
            (work_dir / overlay_name).exists()
            for _, overlay_name in plan
            if overlay_name != _QEMU_SINGLE_OVERLAY_NAME
        ):
            return

        backing = self._qcow2_backing_file(legacy)
        target = None
        if backing:
            backing_path = Path(backing)
            if not backing_path.is_absolute():
                backing_path = legacy.parent / backing_path
            try:
                resolved_backing = backing_path.resolve()
                target = next(
                    (
                        overlay_name
                        for spec, overlay_name in plan
                        if spec.base_path.resolve() == resolved_backing
                    ),
                    None,
                )
            except (OSError, RuntimeError):
                target = None
        if target is None:
            reason = (
                "has a backing file qemu-img could not read"
                if not backing
                else f"is backed by {backing}, which is not a disk of the image"
            )
            raise NodeRuntimeError(
                f"Refusing to start the node on image {node.get('image')}: its existing disk "
                f"overlay {legacy.name} {reason}. Wipe the node or move the overlay away first."
            )
        bus = _qemu_disk_bus_setting(node)
        planned = next(spec for spec, overlay_name in plan if overlay_name == target)
        if bus != "auto" and planned.bus != _QEMU_DISK_BUS_TO_SPEC[bus]:
            raise NodeRuntimeError(
                f"Refusing to start the node on image {node.get('image')}: another disk of the image "
                f"holds the slot its boot disk needs on the {bus} bus. Change Disk bus or wipe the node."
            )
        if target != legacy.name:
            os.replace(legacy, work_dir / target)

    def _ensure_qemu_overlay(self, work_dir: Path, node: dict[str, Any]) -> Path:
        image_name = str(node.get("image", "")).strip()
        disks, isos = discover_qemu_media(self.settings.IMAGES_DIR, image_name)
        return self._ensure_qemu_overlays(work_dir, node, disks, isos)[0][1]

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
        """``(protocol, port)`` pairs held by running nodes and by launches in progress; the caller holds ``self._lock``.

        A launch keeps its choices reserved until its listeners are open,
        which can be after the runtime record is published.
        """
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
        """First free public host port of a console mode, or of a port forward.

        Console listeners are wildcard-bound in every mode — the HTML5 path
        (guacd via host.docker.internal) and native clients share the same
        public surface — so the probe checks the wildcard address too. The
        chosen port is persisted on the runtime record by the caller and
        freed when the node stops.
        """
        proto = str(protocol or "tcp").strip().lower()
        if proto not in ("tcp", "udp"):
            raise NodeRuntimeError(f"Unsupported port forward protocol: {protocol!r}")
        scope = getattr(self._console_port_scope, "ports", None)
        with self._lock:
            claimed = self._claimed_protocol_ports_locked()
            if requested_port is not None and requested_port > 0:
                chosen = int(requested_port)
                if not 1024 <= chosen <= 65535:
                    raise NodeRuntimeError(
                        f"port_forwards host_port must be between 1024 and 65535 (got {chosen})."
                    )
                if (proto, chosen) in claimed or not self._port_available(chosen, "0.0.0.0", proto):
                    raise NodeRuntimeError(f"Requested {proto.upper()} host_port {chosen} is already in use.")
            else:
                lo, hi = _console_port_range(console_mode) if console_mode else _port_forward_range()
                chosen = next(
                    (
                        port
                        for port in range(lo, hi + 1)
                        if (proto, port) not in claimed and self._port_available(port, "0.0.0.0", proto)
                    ),
                    None,
                )
                if chosen is None:
                    label = f"{console_mode} console" if console_mode else f"{proto.upper()} forward"
                    raise NodeRuntimeError(f"No {label} ports available in {lo}-{hi}.")
            if scope is not None:
                self._reserved_console_ports.add((proto, chosen))
                scope.add((proto, chosen))
            return chosen

    def _allocate_console_port(self, console_mode: str) -> int:
        return self._allocate_forward_port("tcp", console_mode=console_mode)

    @staticmethod
    def _port_available(port: int, bind_host: str = "127.0.0.1", protocol: str = "tcp") -> bool:
        sock_type = socket.SOCK_DGRAM if protocol == "udp" else socket.SOCK_STREAM
        with socket.socket(socket.AF_INET, sock_type) as sock:
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            try:
                sock.bind((bind_host, port))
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
