# Copyright (c) 2026 Fahad Yousuf <fahadysf@gmail.com>
# SPDX-License-Identifier: Apache-2.0
"""
host_net — Linux bridge / TAP name helpers, instance-ID provisioning, and
thin Python wrappers around the privileged ``nova-ve-net.py`` helper.

Bridge name format : nove{lab_hash:04x}n{network_id}   (≤14 chars, network_id ≤ 99999)
TAP name format    : nve{lab_hash:04x}d{node_id}i{iface}  (≤14 chars, node_id ≤ 999, iface ≤ 99)

lab_hash is a 16-bit value derived from blake2b(instance_id + ":" + lab_id).
Using blake2b (not Python's built-in hash()) because hash() is salted per-process since Python 3.3.

Instance ID is read from:
  $NOVA_VE_INSTANCE_ID_FILE
  $NOVA_VE_INSTANCE_DIR/instance_id  (default dir: /etc/nova-ve)

Precedence rules:
  1. If NOVA_VE_INSTANCE_ID_FILE is set → use that file path.
  2. Else if NOVA_VE_INSTANCE_DIR is set → use $DIR/instance_id.
  3. Else → use /etc/nova-ve/instance_id.
  4. Missing or empty file → raise HostNetInstanceIdMissing.

Privileged helper (US-201) is invoked via:
  sudo $NOVA_VE_HELPER_BIN <verb> [args...]
where NOVA_VE_HELPER_BIN defaults to /opt/nova-ve/bin/nova-ve-net.py.
"""

import hashlib
import ipaddress
import json
import logging
import os
import re
import socket
import stat
import subprocess
import sys
import uuid
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator, Literal, Mapping, Sequence, TypedDict

from app.schemas.link_impairment import AdvancedImpairment, ObservedAdvancedImpairment

logger = logging.getLogger("nova-ve")

# ---------------------------------------------------------------------------
# Sandbox mode (#253)
# ---------------------------------------------------------------------------

_TRUE_VALUES = frozenset({"1", "true", "yes", "on"})


def sandbox_mode() -> bool:
    """Return True when backend sandbox mode (``NOVA_VE_SANDBOX_MODE``) is on.

    In sandbox mode every host-level network operation becomes a logged
    no-op and queries report "absent", so the UI sandbox (#252) can create
    networks / nodes / links purely as persisted data. Read from the
    environment on every call (like the other host_net knobs) so a live
    toggle lands without process restarts.
    """
    return os.environ.get("NOVA_VE_SANDBOX_MODE", "").strip().lower() in _TRUE_VALUES


# ---------------------------------------------------------------------------
# Typed exceptions
# ---------------------------------------------------------------------------


class HostNetInstanceIdMissing(RuntimeError):
    """Raised when the instance ID cannot be resolved.

    This means deploy/scripts/provision-ubuntu-2604.sh did not run (or the
    instance_id file was removed).  The backend MUST NOT start without a
    valid instance ID — bridge name collisions across hosts would result.
    """


class HostNetError(RuntimeError):
    """Base class for nova-ve-net helper invocation failures."""

    def __init__(self, message: str, *, returncode: int = 0, stderr: str = ""):
        super().__init__(message)
        self.returncode = returncode
        self.stderr = stderr


class HostNetValidationError(HostNetError):
    """Helper rejected an argument (regex / ownership) → exit code 2."""


class HostNetEEXIST(HostNetError):
    """The kernel object already exists (e.g. duplicate bridge name)."""


class HostNetEINVAL(HostNetError):
    """The helper's underlying ``ip`` invocation rejected the request."""


class HostNetUnknown(HostNetError):
    """Unknown verb or unparseable failure."""


class HostNetClusterManaged(HostNetError):
    """A standalone operation on a bridge that a cross-host network manages (#436)."""


class HostNetBridgeOwnershipError(HostNetError):
    """A bridge name collision failed ownership verification."""


class HostNetOverlayError(HostNetError):
    """An overlay verb refused or failed.

    ``kind`` is ``conflict``, ``stale``, ``service``, ``untrusted``,
    ``underlay``, ``mtu`` or ``failed``.
    """

    def __init__(self, message: str, *, kind: str, returncode: int = 1, stderr: str = ""):
        super().__init__(message, returncode=returncode, stderr=stderr)
        self.kind = kind


# ---------------------------------------------------------------------------
# Instance-ID resolution
# ---------------------------------------------------------------------------

_INSTANCE_DIR_DEFAULT = "/etc/nova-ve"
_INSTANCE_FILE_NAME = "instance_id"
_INSTANCE_ID_FILE_ENV = "NOVA_VE_INSTANCE_ID_FILE"
_INSTANCE_ID_DIR_ENV = "NOVA_VE_INSTANCE_DIR"


def _instance_id_file() -> Path:
    """Return the instance_id path using file override, dir override, then default."""
    instance_file = os.environ.get(_INSTANCE_ID_FILE_ENV, "").strip()
    if instance_file:
        return Path(instance_file)

    instance_dir = os.environ.get(_INSTANCE_ID_DIR_ENV, _INSTANCE_DIR_DEFAULT)
    return Path(instance_dir) / _INSTANCE_FILE_NAME


def get_instance_id() -> str:
    """Return the instance ID string from the resolved instance-id file.

    Raises HostNetInstanceIdMissing if the ID cannot be resolved.
    """
    id_file = _instance_id_file()
    try:
        value = id_file.read_text(encoding="ascii").strip()
    except FileNotFoundError as exc:
        raise HostNetInstanceIdMissing(
            f"Instance ID file '{id_file}' is missing. Set {_INSTANCE_ID_FILE_ENV} to a "
            f"readable file, set {_INSTANCE_ID_DIR_ENV} to a directory containing "
            f"'{_INSTANCE_FILE_NAME}', or provision '{_INSTANCE_DIR_DEFAULT}/{_INSTANCE_FILE_NAME}'."
        ) from exc
    except OSError as exc:
        raise HostNetInstanceIdMissing(
            f"Instance ID file '{id_file}' could not be read: {exc}"
        ) from exc

    if value:
        return value

    raise HostNetInstanceIdMissing(
        f"Instance ID file '{id_file}' is empty. Populate it with a non-empty host ID "
        f"or point {_INSTANCE_ID_FILE_ENV} at a valid override file."
    )


# ---------------------------------------------------------------------------
# Bridge / TAP name derivation
# ---------------------------------------------------------------------------


# Highest ids the names below still fit: the longest of them is 14
# characters (IFNAMSIZ minus one) and RE_BRIDGE_NAME and the sweeper's
# interface pattern cap the digits. A lab must never be handed more (#332).
MAX_NETWORK_ID = 99999
MAX_NODE_ID = 999


def _lab_hash(lab_id: str, instance_id: str) -> int:
    """Return a deterministic 16-bit hash of (instance_id, lab_id).

    blake2b with digest_size=2 → 2 bytes → 0x0000..0xFFFF.
    """
    raw = hashlib.blake2b(
        f"{instance_id}:{lab_id}".encode("utf-8"), digest_size=2
    ).hexdigest()
    return int(raw, 16)


def bridge_name(lab_id: str, network_id: int) -> str:
    """Return the Linux bridge name for a network.

    Format: nove{lab_hash:04x}n{network_id}
    Max length: 4 + 4 + 1 + 5 = 14 chars  (network_id ≤ 99999)
    IFNAMSIZ limit: 15 usable chars.
    """
    instance_id = get_instance_id()
    h = _lab_hash(lab_id, instance_id)
    name = f"nove{h:04x}n{network_id}"
    assert len(name) <= 14, f"bridge_name overflow: {name!r} ({len(name)} chars)"
    return name


def tap_name(lab_id: str, node_id: int, iface: int) -> str:
    """Return the TAP interface name for a node NIC.

    Format: nve{lab_hash:04x}d{node_id}i{iface}
    Max length: 3 + 4 + 1 + 3 + 1 + 2 = 14 chars  (node_id ≤ 999, iface ≤ 99)
    """
    instance_id = get_instance_id()
    h = _lab_hash(lab_id, instance_id)
    name = f"nve{h:04x}d{node_id}i{iface}"
    assert len(name) <= 14, f"tap_name overflow: {name!r} ({len(name)} chars)"
    return name


def veth_host_name(lab_id: str, node_id: int, iface: int) -> str:
    """Return the host-side veth name for a docker container NIC.

    Format: nve{lab_hash:04x}d{node_id}i{iface}h
    Max length: 14 chars (TAP base + 'h' suffix).
    """
    instance_id = get_instance_id()
    h = _lab_hash(lab_id, instance_id)
    name = f"nve{h:04x}d{node_id}i{iface}h"
    assert len(name) <= 14, f"veth_host_name overflow: {name!r} ({len(name)} chars)"
    return name


def veth_peer_name(lab_id: str, node_id: int, iface: int) -> str:
    """Return the container-peer veth name (pre-rename).

    Format: nve{lab_hash:04x}d{node_id}i{iface}p
    The peer is renamed to ``eth{iface}`` after being moved into the netns.
    """
    instance_id = get_instance_id()
    h = _lab_hash(lab_id, instance_id)
    name = f"nve{h:04x}d{node_id}i{iface}p"
    assert len(name) <= 14, f"veth_peer_name overflow: {name!r} ({len(name)} chars)"
    return name


def mgmt_bridge_name(lab_id: str) -> str:
    """Return the per-lab management bridge name (#287).

    Format: ``nove{lab_hash:04x}mg`` — the ``mg`` suffix separates it from
    network bridges (``nove{h}n{id}``) while still matching the lab-hash
    orphan-bridge sweep.  Max length: 4 + 4 + 2 = 10 chars (IFNAMSIZ: 15).
    """
    instance_id = get_instance_id()
    h = _lab_hash(lab_id, instance_id)
    name = f"nove{h:04x}mg"
    assert len(name) <= 14, f"mgmt_bridge_name overflow: {name!r} ({len(name)} chars)"
    return name


def mgmt_veth_host_name(lab_id: str, node_id: int) -> str:
    """Return the host-side veth name for a container's ``mgmt0`` NIC (#287).

    Format: ``nve{lab_hash:04x}d{node_id}mth`` — the ``mt`` marker keeps it
    out of the lab-interface namespace (``i<iface>``) while still matching
    the node orphan sweep.  Valid for node_id ≤ 999 (IFNAMSIZ guard below).
    """
    instance_id = get_instance_id()
    h = _lab_hash(lab_id, instance_id)
    name = f"nve{h:04x}d{node_id}mth"
    assert len(name) <= 14, f"mgmt_veth_host_name overflow: {name!r} ({len(name)} chars)"
    return name


def mgmt_veth_peer_name(lab_id: str, node_id: int) -> str:
    """Return the container-peer veth name (pre-rename) for ``mgmt0`` (#287).

    Format: ``nve{lab_hash:04x}d{node_id}mtp``.  Renamed to ``mgmt0`` inside
    the container netns after ``link_netns``.
    """
    instance_id = get_instance_id()
    h = _lab_hash(lab_id, instance_id)
    name = f"nve{h:04x}d{node_id}mtp"
    assert len(name) <= 14, f"mgmt_veth_peer_name overflow: {name!r} ({len(name)} chars)"
    return name


def mgmt_tap_name(lab_id: str, node_id: int) -> str:
    """Return the host TAP name for a QEMU node's management NIC."""
    instance_id = get_instance_id()
    h = _lab_hash(lab_id, instance_id)
    name = f"nve{h:04x}d{node_id}mt"
    assert len(name) <= 14, f"mgmt_tap_name overflow: {name!r} ({len(name)} chars)"
    return name


def oob_bridge_name(lab_id: str, node_id: int) -> str:
    """Return the bridge of the isolated management segment of one QEMU node."""
    instance_id = get_instance_id()
    h = _lab_hash(lab_id, instance_id)
    name = f"nove{h:04x}m{node_id}"
    assert len(name) <= 14, f"oob_bridge_name overflow: {name!r} ({len(name)} chars)"
    return name


def oob_veth_host_name(lab_id: str, node_id: int) -> str:
    """Return the host-side veth name of the isolated management segment of one QEMU node."""
    instance_id = get_instance_id()
    h = _lab_hash(lab_id, instance_id)
    name = f"nve{h:04x}d{node_id}mh"
    assert len(name) <= 14, f"oob_veth_host_name overflow: {name!r} ({len(name)} chars)"
    return name


def oob_veth_peer_name(lab_id: str, node_id: int) -> str:
    """Return the netns-side veth name of the isolated management segment of one QEMU node."""
    instance_id = get_instance_id()
    h = _lab_hash(lab_id, instance_id)
    name = f"nve{h:04x}d{node_id}mp"
    assert len(name) <= 14, f"oob_veth_peer_name overflow: {name!r} ({len(name)} chars)"
    return name


def oob_netns_name(lab_id: str, node_id: int) -> str:
    """Return the name of the namespace that holds the host end of a node's isolated management segment."""
    instance_id = get_instance_id()
    h = _lab_hash(lab_id, instance_id)
    return f"nve-{h:04x}-d{node_id}-oob"


def _oob_lease_root() -> Path:
    override = os.environ.get("NOVA_VE_OOB_LEASE_ROOT", "").strip()
    return Path(override) if override else Path("/run/nova-ve/oob-leases")


def oob_lease_path(lab_id: str, node_id: int) -> Path:
    """Return the lease file of ``(lab_id, node_id)``."""
    return _oob_lease_root() / f"{oob_netns_name(lab_id, node_id)}.json"


def read_oob_lease(lab_id: str, node_id: int) -> dict[str, Any] | None:
    """Return the management lease of ``(lab_id, node_id)``, or ``None`` without a readable one.

    The file is root's and the backend is not: it is opened without
    following links and read with a size limit.
    """
    try:
        fd = os.open(oob_lease_path(lab_id, node_id), os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC)
    except OSError:
        return None
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            return None
        with os.fdopen(fd, "r", encoding="utf-8") as handle:
            raw = handle.read(16385)
    except OSError:
        return None
    if len(raw) > 16384:
        return None
    try:
        lease = json.loads(raw)
    except ValueError:
        return None
    return lease if isinstance(lease, dict) else None


def mgmt_subnet_candidates(lab_id: str, count: int = 8) -> list[int]:
    """Deterministic, collision-ordered mgmt /24 third octets for a lab (#287).

    Seeds from ``blake2b("{instance_id}:{lab_id}:mgmt")`` and returns
    ``count`` candidates advancing by one octet so the caller can skip /24s
    already owned by other host interfaces.
    """
    instance_id = get_instance_id()
    raw = hashlib.blake2b(
        f"{instance_id}:{lab_id}:mgmt".encode("utf-8"), digest_size=1
    ).hexdigest()
    x0 = int(raw, 16)
    return [(x0 + k) % 256 for k in range(count)]


# ---------------------------------------------------------------------------
# Privileged helper invocation (US-201 wrapper)
# ---------------------------------------------------------------------------

_HELPER_BIN_DEFAULT = "/opt/nova-ve/bin/nova-ve-net.py"
_SUDO_BIN_DEFAULT = "/usr/bin/sudo"
_IP_BIN_DEFAULT = "/sbin/ip"
_RUNTIME_ROOT_DEFAULT = Path("/var/lib/nova-ve")
_BRIDGE_FINGERPRINT_DIRNAME = "bridges"


def _helper_bin() -> str:
    return os.environ.get("NOVA_VE_HELPER_BIN", _HELPER_BIN_DEFAULT)


def _sudo_bin() -> str:
    return os.environ.get("NOVA_VE_SUDO_BIN", _SUDO_BIN_DEFAULT)


def _ip_bin() -> str:
    return os.environ.get("NOVA_VE_IP_BIN", _IP_BIN_DEFAULT)


def _runtime_root() -> Path:
    override = os.environ.get("NOVA_VE_RUNTIME_ROOT")
    if override:
        return Path(override)
    return _RUNTIME_ROOT_DEFAULT


def _bridge_fingerprint_root() -> Path:
    override = os.environ.get("NOVA_VE_BRIDGE_FINGERPRINT_ROOT")
    if override:
        return Path(override)
    return _runtime_root() / _BRIDGE_FINGERPRINT_DIRNAME


def _run(argv: Sequence[str], *, input_text: str | None = None) -> "subprocess.CompletedProcess[str]":
    """Spawn ``argv`` (shell=False) and return the completed process.

    Captures stdout+stderr as text. Tests monkey-patch this function.
    """
    return subprocess.run(
        list(argv),
        shell=False,
        check=False,
        capture_output=True,
        text=True,
        **({"input": input_text} if input_text is not None else {}),
    )


def _classify_helper_error(
    stderr: str, returncode: int
) -> HostNetError:
    """Map helper exit code + stderr to a typed exception."""
    msg = stderr.strip() or f"nova-ve-net.py exited with {returncode}"
    if returncode == 2:
        return HostNetValidationError(msg, returncode=returncode, stderr=stderr)
    if returncode == 3:
        return HostNetUnknown(msg, returncode=returncode, stderr=stderr)
    # exit 1 — underlying ``ip`` invocation failed.
    overlay = re.match(
        r"overlay (conflict|stale|service|untrusted|underlay|mtu|failed): ", msg
    )
    if overlay:
        return HostNetOverlayError(msg, kind=overlay.group(1), returncode=returncode, stderr=stderr)
    lower = stderr.lower()
    if "file exists" in lower:
        return HostNetEEXIST(msg, returncode=returncode, stderr=stderr)
    if (
        "invalid argument" in lower
        or "does not exist" in lower
        or "no such" in lower
    ):
        return HostNetEINVAL(msg, returncode=returncode, stderr=stderr)
    return HostNetUnknown(msg, returncode=returncode, stderr=stderr)


_classify_helper_failure = _classify_helper_error


def _invoke_helper(verb: str, *args: str, input_text: str | None = None) -> "subprocess.CompletedProcess[str]":
    """Run ``sudo <helper> <verb> [args...]`` and raise typed errors on failure.

    In sandbox mode (#253) the helper is never invoked — every verb is a
    logged no-op returning synthetic success. Callers that parse stdout
    (pids, egress iface, MACs) have their own sandbox branches below.
    """
    if verb in _BRIDGE_SERVICE_VERBS and args:
        args = _cluster_checked_args(verb, args)
    argv = [_sudo_bin(), "-n", _helper_bin(), verb, *args]
    if sandbox_mode():
        logger.info(
            "sandbox: skip host op '%s %s' (no-op)", verb, " ".join(args)
        )
        return subprocess.CompletedProcess(argv, returncode=0, stdout="", stderr="")
    proc = _run(argv) if input_text is None else _run(argv, input_text=input_text)
    if proc.returncode != 0:
        raise _classify_helper_error(proc.stderr or "", proc.returncode)
    return proc


# ---------------------------------------------------------------------------
# Cross-host fence (#436)
# ---------------------------------------------------------------------------

_CLUSTER_STATE_DIR_DEFAULT = "/var/lib/nova-ve-net/overlay"
# Verbs that change a bridge's services; the bridge is their first argument.
_REVISIONED_VERBS = frozenset({"bridge-addr-add", "nat-apply", "forward-apply", "dnsmasq-start"})
_BRIDGE_SERVICE_VERBS = _REVISIONED_VERBS | {
    "bridge-addr-del", "bridge-guard-apply", "bridge-guard-remove", "bridge-del",
    "nat-remove", "forward-remove", "dnsmasq-stop",
}
_CLUSTER_SCOPE: "ContextVar[tuple[str, int] | None]" = ContextVar(
    "nova_ve_cluster_scope", default=None
)


def cluster_claim(bridge: str) -> dict[str, Any] | None:
    """The helper's record for a bridge a cross-host network manages, else ``None``.

    The record is root-owned and durable: it holds after an agent restart or a
    reboot, until the controller releases the network back to standalone use.
    A record that cannot be read counts as managed.
    """
    if sandbox_mode() or not RE_BRIDGE_NAME.match(bridge or ""):
        return None
    root = Path(os.environ.get("NOVA_VE_OVERLAY_STATE_DIR") or _CLUSTER_STATE_DIR_DEFAULT)
    try:
        record = json.loads((root / f"{bridge}.json").read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None
    except (OSError, ValueError):
        return {"state": "unreadable"}
    if not isinstance(record, dict):
        return {"state": "unreadable"}
    return None if record.get("state") == "released" else record


@contextmanager
def cluster_scope(bridge: str, revision: int) -> Iterator[None]:
    """Run service operations on ``bridge`` as its cross-host lifecycle."""
    token = _CLUSTER_SCOPE.set((bridge, int(revision)))
    try:
        yield
    finally:
        _CLUSTER_SCOPE.reset(token)


def _cluster_checked_args(verb: str, args: tuple[str, ...]) -> tuple[str, ...]:
    """Refuse standalone callers on a managed bridge; add the caller's revision."""
    scope = _CLUSTER_SCOPE.get()
    if scope is not None and scope[0] == args[0]:
        return (*args, "--revision", str(scope[1])) if verb in _REVISIONED_VERBS else args
    if cluster_claim(args[0]) is not None:
        raise HostNetClusterManaged(
            f"bridge {args[0]} is managed by a cross-host network; '{verb}' was not run"
        )
    return args


def bridge_exists(name: str) -> bool:
    """Return True if a Linux interface with ``name`` is currently present.

    Used for idempotency in ``create_network``: we re-use a pre-existing
    bridge with the right name rather than failing on EEXIST. The query
    runs without sudo (``ip link show`` is unprivileged read access).

    Sandbox mode (#253): the kernel never holds sandbox objects, so the
    answer is always False (create then no-ops through _invoke_helper).
    """
    if sandbox_mode():
        return False
    try:
        proc = _run([_ip_bin(), "link", "show", name])
    except FileNotFoundError:
        # ``ip`` missing entirely — treat as "no" so callers see a real
        # bridge_add error if they go on to provision.
        return False
    return proc.returncode == 0


def bridge_fingerprint_path(name: str) -> Path:
    """Return the ownership fingerprint path for ``name``."""
    return _bridge_fingerprint_root() / f"{name}.json"


def bridge_fingerprint_read(name: str) -> dict[str, Any] | None:
    """Return the decoded ownership fingerprint or ``None`` if absent.

    Malformed or unreadable files are surfaced as synthetic dict payloads so
    callers can fail closed and include the on-disk state in diagnostics.
    """
    path = bridge_fingerprint_path(name)
    try:
        raw = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return None
    except OSError as exc:
        return {"_error": f"could not read fingerprint: {exc}"}

    try:
        payload = json.loads(raw)
    except json.JSONDecodeError as exc:
        return {"_error": f"invalid JSON: {exc}", "_raw": raw}

    if not isinstance(payload, dict):
        return {
            "_error": f"expected JSON object, found {type(payload).__name__}",
            "_raw": payload,
        }
    return payload


def bridge_fingerprint_write(name: str, lab_id: str, network_id: int) -> None:
    """Atomically persist bridge ownership metadata for ``name``."""
    path = bridge_fingerprint_path(name)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = path.with_name(f"{path.name}.tmp.{uuid.uuid4().hex}")
    payload = {
        "lab_id": str(lab_id),
        "network_id": int(network_id),
        "created_at": datetime.now(tz=timezone.utc).isoformat(),
    }
    try:
        with open(tmp_path, "w", encoding="utf-8") as fd:
            fd.write(json.dumps(payload, indent=2, sort_keys=True))
            fd.flush()
            os.fsync(fd.fileno())
        os.replace(tmp_path, path)
    except Exception:
        tmp_path.unlink(missing_ok=True)
        raise


def bridge_fingerprint_check(
    name: str, lab_id: str, network_id: int
) -> Literal["match", "mismatch", "absent"]:
    """Compare the stored ownership fingerprint for ``name`` with expectations."""
    payload = bridge_fingerprint_read(name)
    if payload is None:
        return "absent"
    if payload.get("lab_id") == str(lab_id) and payload.get("network_id") == int(
        network_id
    ):
        return "match"
    return "mismatch"


def bridge_fingerprint_remove(name: str) -> None:
    """Remove the ownership fingerprint for ``name`` if present."""
    bridge_fingerprint_path(name).unlink(missing_ok=True)


# Lab-owned bridges follow ``nove<lab_hash:04x>n<network_id>``.  Used
# by :func:`link_master_any` to route to the lab-side privileged verb.
# ``\A``/``\Z`` (not ``^``/``$``) so a trailing newline cannot sneak past.
RE_BRIDGE_NAME = re.compile(r"\Anove[a-f0-9]{4}n[0-9]{1,5}\Z")

# Host-owned bridges created by the provision script for Bridge-Cloud
# networks.  Destructive and lab-side helpers MUST refuse to operate on
# these names; only ``link_master_host`` / ``link-master-host``,
# ``reconcile-taps`` (with ``host_bridge=True``), and ``link_up`` /
# ``link-up`` may target them.
_RE_HOST_IFACE = re.compile(r"[A-Za-z0-9_.-]{1,15}")
RE_HOST_BRIDGE_NAME = re.compile(r"\Abr-eth[0-9]+\Z")


def bridge_add(name: str) -> None:
    """Create a Linux bridge with ``name`` via the privileged helper.

    Raises :class:`HostNetEEXIST` if the bridge already exists, or other
    :class:`HostNetError` subclasses on validation / kernel failures.
    Idempotency is the *caller's* responsibility — call
    :func:`bridge_exists` first if no-op-on-exists semantics are desired.
    """
    _invoke_helper("bridge-add", name)


def bridge_del(name: str) -> None:
    """Delete the Linux bridge ``name`` via the privileged helper.

    Raises :class:`HostNetEINVAL` if the bridge does not exist.

    Defense-in-depth: refuses any name matching ``^br-eth[0-9]+$`` because
    those are host-owned Bridge-Cloud bridges (owned by
    ``provision-ubuntu-2604.sh``, never by nova-ve).  One assertion at the
    lowest layer covers ALL call sites — lab cleanup, network rollback,
    orphan sweep, etc.
    """
    if RE_HOST_BRIDGE_NAME.match(name or ""):
        raise HostNetError(
            f"refusing bridge_del on host-owned bridge {name!r}; "
            "host bridges are owned by provision-ubuntu-2604.sh only"
        )
    _invoke_helper("bridge-del", name)
    bridge_fingerprint_remove(name)


def tap_add(name: str) -> None:
    """Create a TAP interface via the privileged helper."""
    _invoke_helper("tap-add", name)


def tap_del(name: str) -> None:
    """Delete a TAP interface via the privileged helper."""
    _invoke_helper("tap-del", name)


# ---------------------------------------------------------------------------
# Veth / link helpers (US-203 / US-204 — manual veth + nsenter rename)
# ---------------------------------------------------------------------------


def veth_pair_add(host_end: str, peer_end: str) -> None:
    """Create a veth pair via the privileged helper.

    ``host_end`` and ``peer_end`` must match ``RE_VETH_NAME`` in the helper
    (``nve<hash>d<node>i<iface>[hp]``). Raises :class:`HostNetEEXIST` if a
    link with either name already exists.
    """
    _invoke_helper("veth-pair-add", host_end, peer_end)


def link_master(iface: str, bridge: str) -> None:
    """Attach ``iface`` to ``bridge`` (``ip link set <iface> master <bridge>``)."""
    _invoke_helper("link-master", iface, bridge)


def link_master_host(iface: str, bridge: str) -> None:
    """Attach ``iface`` to a host-owned Bridge-Cloud bridge (``br-eth*``).

    Calls the privileged helper's ``link-master-host`` verb, which uses its
    own ``RE_HOST_BRIDGE_NAME`` regex.  Lab-side ``link_master`` continues
    to reject ``br-eth*`` via the lab-bridge regex.
    """
    _invoke_helper("link-master-host", iface, bridge)


def link_master_any(iface: str, bridge: str, *, driver: str | None = None) -> None:
    """Driver-aware attach dispatch — the only entry point upper layers
    should call when attaching a TAP/veth to a bridge.

    Routing matrix::

        bridge ~= ^br-eth[0-9]+$ AND driver == 'bridge_cloud' → link_master_host
        bridge ~= ^br-eth[0-9]+$ AND driver != 'bridge_cloud' → HostNetError
        anything else                                          → link_master

    The single explicit rule is the Bridge-Cloud cross-domain attach
    refusal.  Everything else falls through to ``link_master`` (the
    lab-side helper); the privileged helper there validates the name
    against the lab regex.  Three independent layers refuse the
    cross-domain attach: this dispatcher, the privileged helper's
    per-verb ``RE_HOST_BRIDGE_NAME`` regex, and the lab-side
    ``link_master`` regex (which rejects ``br-eth*``).
    """
    bridge_value = bridge or ""
    if _is_host_bridge_target(bridge_value, driver):
        link_master_host(iface, bridge_value)
    else:
        link_master(iface, bridge_value)


def _is_host_bridge_target(bridge: str, driver: str | None) -> bool:
    is_host = bool(RE_HOST_BRIDGE_NAME.match(bridge))
    if is_host and driver != "bridge_cloud":
        raise HostNetError(
            f"refusing to attach to host bridge {bridge!r} "
            f"without driver=bridge_cloud (got driver={driver!r})"
        )
    return is_host


class TapChange(TypedDict, total=False):
    create: bool
    master: str
    host_bridge: bool
    up: bool
    detach: bool


def tap_attachment_change(
    tap: str, bridge: str, driver: str | None,
) -> TapChange:
    exists, master, up = link_state(tap)
    change: TapChange = {}
    if not exists:
        change["create"] = True
    if not exists or master != bridge:
        change["master"] = bridge
        if _is_host_bridge_target(bridge, driver):
            change["host_bridge"] = True
    if not exists or not up:
        change["up"] = True
    return change


def reconcile_taps(changes: dict[str, TapChange]) -> dict[str, str]:
    """Return failures by TAP after one privileged invocation."""
    if not changes or sandbox_mode():
        return {}
    result = _invoke_helper("reconcile-taps", input_text=json.dumps(changes, separators=(",", ":")))
    try:
        failures = json.loads(result.stdout)
    except (TypeError, ValueError) as exc:
        raise HostNetError("Invalid TAP reconcile reply.") from exc
    if not isinstance(failures, dict) or any(
        tap not in changes or not isinstance(error, str) or not error
        for tap, error in failures.items()
    ):
        raise HostNetError("Invalid TAP reconcile failure report.")
    return failures


# ---------------------------------------------------------------------------
# Link shaping (#438): one netem root qdisc on a node TAP
# ---------------------------------------------------------------------------

# Keep in step with nova-ve-net.py, which re-validates every bound.
LINK_SHAPE_LAYOUT = "netem-v2"
_BASIC_LINK_SHAPE_LAYOUT = "netem-v1"
LINK_SHAPE_LIMITS = {
    "delay_ms": 10_000,
    "jitter_ms": 1_000,
    "loss_pct": 100,
    "bandwidth_kbps": 10_000_000,
}
_SHAPE_FIELDS = ("delay_ms", "jitter_ms", "loss_pct", "bandwidth_kbps")


def _link_shape_layout() -> str | None:
    if sandbox_mode():
        return None
    try:
        proc = _invoke_helper("link-shape-version")
    except (OSError, HostNetError):
        return None
    return (proc.stdout or "").strip()


def link_shaping_supported() -> bool:
    """Whether the installed helper supports the four basic shaping options."""
    return _link_shape_layout() in (_BASIC_LINK_SHAPE_LAYOUT, LINK_SHAPE_LAYOUT)


def link_advanced_shaping_supported() -> bool:
    """Whether the installed helper accepts versioned advanced options."""
    return _link_shape_layout() == LINK_SHAPE_LAYOUT


def _shape_readback(proc: "subprocess.CompletedProcess[str]") -> dict[str, Any]:
    """Validate a shaping readback: whole units, or ``None`` where unknown."""
    try:
        observed = json.loads(proc.stdout or "")
    except (TypeError, ValueError) as exc:
        raise HostNetError("Invalid link shaping reply.") from exc
    if (
        not isinstance(observed, dict)
        or "qdisc" not in observed
        or not isinstance(observed["qdisc"], (str, type(None)))
    ):
        raise HostNetError("Invalid link shaping reply.")
    for field in _SHAPE_FIELDS:
        value = observed.get(field)
        if value is not None and (type(value) is not int or value < 0):
            raise HostNetError("Invalid link shaping reply.")
    if "owned" in observed and type(observed["owned"]) is not bool:
        observed.pop("owned")
    if observed.get("advanced") is not None:
        try:
            ObservedAdvancedImpairment.model_validate(observed["advanced"])
        except ValueError:
            # An unreadable extension must not turn a successful host write
            # into an apparent failure before the runtime can reconcile it.
            observed.pop("advanced")
    return observed


def tap_shape_show(name: str) -> dict[str, Any]:
    """Effective shaping of a node TAP as ``delay_ms``, ``jitter_ms``,
    ``loss_pct`` and ``bandwidth_kbps`` (whole units, ``None`` where unknown)
    under ``qdisc`` (the root qdisc kind)."""
    return _shape_readback(_invoke_helper("tap-shape-show", name))


def tap_shape_set(
    name: str,
    *,
    delay_ms: int,
    jitter_ms: int,
    loss_pct: int,
    bandwidth_kbps: int,
    advanced: AdvancedImpairment | Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Install netem shaping on a node TAP, or remove an inactive profile.

    The basic options work with a v1 helper. The advanced JSON argument is
    sent only for an active advanced profile.
    """
    values = {
        "delay_ms": delay_ms, "jitter_ms": jitter_ms,
        "loss_pct": loss_pct, "bandwidth_kbps": bandwidth_kbps,
    }
    for field, value in values.items():
        if type(value) is not int or not 0 <= value <= LINK_SHAPE_LIMITS[field]:
            raise HostNetValidationError(f"{field} is outside the link shaping range")
    if values["jitter_ms"] > values["delay_ms"]:
        raise HostNetValidationError("jitter_ms exceeds delay_ms")
    args: list[str] = [name]
    for field in _SHAPE_FIELDS:
        args.extend([f"--{field.replace('_', '-')}", str(values[field])])
    if advanced is not None:
        try:
            options = AdvancedImpairment.model_validate(advanced)
            options.validate_dependencies(delay_ms=delay_ms, jitter_ms=jitter_ms, loss_pct=loss_pct)
        except ValueError as exc:
            raise HostNetValidationError(str(exc)) from exc
        if options.active:
            args.extend(["--advanced-json", options.model_dump_json()])
    return _shape_readback(_invoke_helper("tap-shape-set", *args))


def link_set_nomaster(iface: str) -> None:
    """Detach ``iface`` from its current master."""
    _invoke_helper("link-set-nomaster", iface)


def link_netns(iface: str, pid: int) -> None:
    """Move ``iface`` into the netns of ``pid`` (``ip link set ... netns <pid>``).

    The pid MUST be present in the runtime registry (``runtime_pids.register``)
    before this call — the helper rejects unregistered pids with exit 2.
    """
    _invoke_helper("link-netns", iface, str(int(pid)))


def console_proxy_log_id(lab_id: str, node_id: int, mode: str = "primary") -> str:
    identity = json.dumps([str(lab_id), int(node_id), mode], separators=(",", ":"))
    return hashlib.blake2s(identity.encode("utf-8"), digest_size=16).hexdigest()


def console_proxy_start(
    node_pid: int,
    listen_port: int,
    target_port: int,
    *,
    log_id: str | None = None,
    watch_pid: int | None = None,
    target_ip: str | None = None,
    proto: str = "tcp",
    bind_bridge: str | None = None,
    netns: str | None = None,
    lease_mode: bool = False,
) -> int:
    """Spawn the console forwarder for a manual-veth Docker container, a dynamips loopback-only console,
    a QEMU node reached through its lab bridge, or the host end of a node's management segment.

    Returns the daemonized proxy pid so the caller can persist it on the
    runtime record and tear it down later via :func:`console_proxy_stop`.
    Required because ``docker run --network=none -p`` does not bring up the
    Docker userland proxy — there's no container IP to forward to — so the
    advertised host port is unreachable until we splice in via setns.

    ``watch_pid`` is the process that owns the target when ``node_pid`` is 0.
    The helper ties it to the target shape: the registered dynamips
    hypervisor for a loopback console, the registered QEMU process for a
    bridge or namespace target. The proxy exits with it.

    ``netns`` names the management namespace the proxy dials from;
    ``lease_mode`` takes the target from that namespace's lease instead of
    ``target_ip``.

    Sandbox mode (#253): unreachable in practice (nodes never start), but
    guarded anyway so a stray call gets a benign pid instead of an error.
    """
    if sandbox_mode():
        return 0
    args = [str(int(node_pid)), str(int(listen_port)), str(int(target_port))]
    if proto != "tcp":
        args.extend(["--proto", proto])
    if target_ip is not None:
        args.extend(["--target-ip", target_ip])
    if bind_bridge is not None:
        args.extend(["--bind-bridge", bind_bridge])
    if netns is not None:
        args.extend(["--netns", netns])
    if lease_mode:
        args.append("--lease-mode")
    if log_id is not None:
        args.extend(["--log-id", log_id])
    if watch_pid is not None:
        args.extend(["--watch-pid", str(int(watch_pid))])
    proc = _invoke_helper("console-proxy-start", *args)
    text = (proc.stdout or "").strip()
    if not text.isdigit():
        raise HostNetError(
            f"console-proxy-start did not return a pid: stdout={text!r} "
            f"stderr={(proc.stderr or '').strip()!r}",
            returncode=proc.returncode,
            stderr=proc.stderr or "",
        )
    return int(text)


def console_proxy_stop(proxy_pid: int) -> None:
    """Terminate a previously-spawned console proxy. Idempotent."""
    _invoke_helper("console-proxy-stop", str(int(proxy_pid)))


def qemu_process_signal(
    pid: int,
    signal_name: str,
    *,
    lab_id: str | None = None,
    node_id: int | None = None,
) -> None:
    """Signal a registry-authorized QEMU process group via the privileged helper."""
    if signal_name not in {"term", "kill"}:
        raise ValueError(f"invalid qemu signal: {signal_name!r}")
    args = [str(int(pid)), signal_name]
    if lab_id is not None or node_id is not None:
        if not lab_id or node_id is None:
            raise ValueError("lab_id and node_id must be provided together")
        args.extend((lab_id, str(int(node_id))))
    _invoke_helper("qemu-process-signal", *args)


def console_proxy_alive(proxy_pid: int) -> bool:
    """Return True if ``proxy_pid`` still refers to a running console proxy."""
    try:
        cmdline = (Path("/proc") / str(int(proxy_pid)) / "cmdline").read_bytes().split(b"\x00")
        return any(b"nova-ve-console-proxy" in arg for arg in cmdline)
    except OSError:
        return False


def link_up(iface: str) -> None:
    """Bring ``iface`` up on the host (``ip link set <iface> up``)."""
    _invoke_helper("link-up", iface)


def bridge_addr_add(name: str, cidr: str) -> None:
    """Idempotently assign ``cidr`` to host bridge ``name``."""
    _invoke_helper("bridge-addr-add", name, cidr)


def bridge_addr_del(name: str, cidr: str) -> None:
    """Remove ``cidr`` from lab bridge ``name``; succeeds when it is absent."""
    _invoke_helper("bridge-addr-del", name, cidr)


def bridge_guard_apply(bridge: str) -> None:
    """Limit host input from ``bridge`` to DHCP and drop routed traffic (#325)."""
    _invoke_helper("bridge-guard-apply", bridge)


def bridge_guard_remove(bridge: str) -> None:
    """Remove ``bridge``'s guard rules; succeeds when they are absent."""
    _invoke_helper("bridge-guard-remove", bridge)


def host_iface_exists(name: str) -> bool:
    """True if the host has an interface with this name (unprivileged read).

    Sandbox mode (#253): always True, the value is stored as data only.
    """
    if sandbox_mode():
        return True
    if not _RE_HOST_IFACE.fullmatch(name) or name in {".", ".."}:
        return False
    return (_SYSFS_NET / name).exists()


def default_egress_iface() -> str:
    """Return the interface used by the host's current default route.

    Sandbox mode (#253): synthetic ``eth0`` — the value is persisted as
    ``runtime.egress_interface`` data only; nothing consumes it kernel-side.
    """
    if sandbox_mode():
        return "eth0"
    proc = _invoke_helper("default-egress")
    return (proc.stdout or "").strip()


def ipv4_forward_enable() -> None:
    """Enable host IPv4 forwarding via the privileged helper."""
    _invoke_helper("ipv4-forward-enable")


def nat_apply(bridge: str, cidr: str, egress_iface: str) -> None:
    """Apply nova-ve-owned nftables masquerade for a NAT-Cloud network."""
    _invoke_helper("nat-apply", bridge, cidr, egress_iface)


def nat_remove(bridge: str) -> None:
    """Remove nova-ve-owned nftables NAT state for ``bridge``."""
    _invoke_helper("nat-remove", bridge)


def forward_apply(bridge: str, cidr: str, egress_iface: str) -> None:
    """Apply nova-ve-owned forwarding allow rules for a NAT-Cloud network."""
    _invoke_helper("forward-apply", bridge, cidr, egress_iface)


def forward_remove(
    bridge: str,
    cidr: str | None = None,
    egress_iface: str | None = None,
) -> None:
    """Remove nova-ve-owned forwarding allow rules for ``bridge``."""
    args = ["forward-remove", bridge]
    if cidr and egress_iface:
        args.extend([cidr, egress_iface])
    _invoke_helper(*args)


def dnsmasq_start(bridge: str, gateway: str, dhcp_start: str, dhcp_end: str) -> int:
    """Start the per-NAT-Cloud dnsmasq instance and return its pid if known."""
    proc = _invoke_helper("dnsmasq-start", bridge, gateway, dhcp_start, dhcp_end)
    text = (proc.stdout or "").strip()
    return int(text) if text.isdigit() else 0


def dnsmasq_start_isolated(
    bridge: str,
    server: str,
    dhcp_start: str,
    dhcp_end: str,
    dhcp_hosts: Sequence[tuple[str, str]] = (),
) -> int:
    """Start DHCP for an isolated bridge: no router and no DNS option (#325).

    ``dhcp_hosts`` are ``(mac, ip)`` reservations handed out before the dynamic range.
    """
    hosts: list[str] = []
    for mac, ip in dhcp_hosts:
        hosts.extend(["--dhcp-host", f"{mac},{ip}"])
    proc = _invoke_helper("dnsmasq-start", bridge, server, dhcp_start, dhcp_end, "--no-router", *hosts)
    text = (proc.stdout or "").strip()
    return int(text) if text.isdigit() else 0


def dnsmasq_stop(bridge: str) -> None:
    """Stop the per-NAT-Cloud dnsmasq instance for ``bridge``."""
    _invoke_helper("dnsmasq-stop", bridge)


# ---------------------------------------------------------------------------
# Cross-host overlay (#436)
# ---------------------------------------------------------------------------

VXLAN_OVERHEAD = 50
# Room for one guest 802.1Q tag, which the guest MTU does not include.
VLAN_HEADROOM = 4
OVERLAY_OVERHEAD = VXLAN_OVERHEAD + VLAN_HEADROOM
OVERLAY_ALIAS_PREFIX = "nova-ve-overlay:"


def _overlay_json(proc: "subprocess.CompletedProcess[str]") -> dict[str, Any]:
    try:
        result = json.loads(proc.stdout)
    except (TypeError, ValueError) as exc:
        raise HostNetError("Invalid overlay helper reply.") from exc
    if not isinstance(result, dict):
        raise HostNetError("Invalid overlay helper reply.")
    return result


def overlay_fence(
    bridge: str, vni: int, owner: str, *, revision: int, state: str,
    service: str = "none", mtu: int | None = None, digest: str = "",
) -> None:
    """Durably record the newest desired state; an older revision is refused."""
    args = [bridge, str(int(vni)), owner, "--revision", str(int(revision)),
            "--state", state, "--service", service, "--digest", digest]
    if mtu is not None:
        args.extend(["--mtu", str(int(mtu))])
    _invoke_helper("overlay-fence", *args)


def _overlay_desired(
    verb: str, bridge: str, vni: int, owner: str, mtu: int,
    underlay_iface: str, local_ip: str, peers: Sequence[str], *,
    revision: int, service: str = "none", address: str | None = None,
    gateway: str | None = None, cidr: str | None = None, egress: str | None = None,
) -> dict[str, Any]:
    if sandbox_mode():
        logger.info("sandbox: skip host op '%s %s' (no-op)", verb, bridge)
        return {"state": "sandbox", "issues": [], "peers": [], "mtu": None, "underlay_mtu": None}
    args = [bridge, str(int(vni)), owner, str(int(mtu)), underlay_iface, local_ip]
    for peer in peers:
        args.extend(["--peer", peer])
    args.extend(["--revision", str(int(revision)), "--service", service])
    for flag, value in (
        ("--address", address), ("--gateway", gateway), ("--cidr", cidr), ("--egress", egress),
    ):
        if value:
            args.extend([flag, value])
    return _overlay_json(_invoke_helper(verb, *args))


def overlay_ensure(
    bridge: str, vni: int, owner: str, mtu: int,
    underlay_iface: str, local_ip: str, peers: Sequence[str], **desired: Any,
) -> dict[str, Any]:
    """Converge isolation, bridge, VXLAN device and peers; return the observed status."""
    return _overlay_desired(
        "overlay-ensure", bridge, vni, owner, mtu, underlay_iface, local_ip, peers, **desired
    )


def overlay_status(
    bridge: str, vni: int, owner: str, mtu: int,
    underlay_iface: str, local_ip: str, peers: Sequence[str], **desired: Any,
) -> dict[str, Any]:
    """Read-only comparison of the host with the desired overlay."""
    return _overlay_desired(
        "overlay-status", bridge, vni, owner, mtu, underlay_iface, local_ip, peers, **desired
    )


def overlay_remove(
    bridge: str, vni: int, owner: str, *, revision: int, delete_bridge: bool,
) -> dict[str, Any]:
    """Detach from the network: tunnel, services and, optionally, the port-less bridge."""
    if sandbox_mode():
        logger.info("sandbox: skip host op 'overlay-remove %s' (no-op)", bridge)
        return {
            "vxlan_removed": False, "bridge_removed": False,
            "bridge_restored": False, "bridge_retained_reason": None,
        }
    args = [bridge, str(int(vni)), owner, "--revision", str(int(revision))]
    if delete_bridge:
        args.append("--delete-bridge")
    result = _overlay_json(_invoke_helper("overlay-remove", *args))
    if result.get("bridge_removed"):
        bridge_fingerprint_remove(bridge)
    return result


def overlay_supported() -> bool:
    """True when the installed helper offers the overlay verbs."""
    if sandbox_mode():
        return False
    try:
        proc = _invoke_helper("overlay-version")
    except (OSError, HostNetError):
        return False
    return (proc.stdout or "").strip() == "vxlan-v2"


def link_mtu(name: str) -> int | None:
    """MTU of a host interface from sysfs, or ``None`` when it is unreadable."""
    if not _RE_HOST_IFACE.fullmatch(name) or name in {".", ".."}:
        return None
    try:
        return int((_SYSFS_NET / name / "mtu").read_text().strip())
    except (OSError, ValueError):
        return None


def is_overlay_bridge(name: str) -> bool:
    """True when the kernel alias marks ``name`` as part of a cross-host network."""
    try:
        return (_SYSFS_NET / name / "ifalias").read_text().startswith(OVERLAY_ALIAS_PREFIX)
    except OSError:
        return False


def underlay_probe(
    local_ip: str, peer_ip: str, mtu: int, interface: str | None = None,
) -> Literal["ok", "mtu_failure", "unreachable"]:
    """Unprivileged don't-fragment ping carrying a full-size encapsulated frame.

    It checks the IPv4 path and its MTU toward one peer (the reply is the same
    size) out of ``interface``; :func:`vxlan_probe` covers UDP port 4789.
    """
    if sandbox_mode():
        return "ok"
    local = str(ipaddress.IPv4Address(local_ip))
    peer = str(ipaddress.IPv4Address(peer_ip))

    def ping(payload: int) -> bool:
        argv = [
            os.environ.get("NOVA_VE_PING_BIN", "ping"), "-4", "-n", "-q",
            "-c", "3", "-i", "0.2", "-W", "1", "-M", "do", "-s", str(payload),
            *(("-I", interface) if interface else ()), "-I", local, peer,
        ]
        try:
            return _run(argv).returncode == 0
        except OSError as exc:
            raise HostNetError(f"could not run ping: {exc}") from exc

    # IPv4 + ICMP headers take 28 bytes of the outer packet.
    if ping(int(mtu) + OVERLAY_OVERHEAD - 28):
        return "ok"
    return "mtu_failure" if ping(56) else "unreachable"


def vxlan_probe(local_ip: str, peer_ip: str, vni: int, mtu: int, interface: str) -> bool:
    """Send full-size VXLAN datagrams of this segment to one peer; True once sent.

    The inner frame is addressed to a reserved MAC no bridge forwards, so it
    never reaches a guest. Arrival is proven by the *peer*: its source filter
    counts accepted packets per sender. Unprivileged.
    """
    if sandbox_mode():
        return True
    header = b"\x08\x00\x00\x00" + int(vni).to_bytes(3, "big") + b"\x00"
    # Pause-frame address, locally administered source, experimental ethertype.
    frame = bytes.fromhex("0180c2000001" "020000000436" "88b5")
    payload = header + frame + bytes(int(mtu) + VLAN_HEADROOM)
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as probe:
            if sys.platform == "linux":
                probe.setsockopt(socket.IPPROTO_IP, 10, 2)  # IP_MTU_DISCOVER: never fragment
                try:
                    probe.setsockopt(socket.SOL_SOCKET, 25, interface.encode())  # SO_BINDTODEVICE
                except PermissionError:
                    pass  # older kernels need privilege; routing then picks the device
            probe.bind((str(ipaddress.IPv4Address(local_ip)), 0))
            for _ in range(3):
                probe.sendto(payload, (str(ipaddress.IPv4Address(peer_ip)), 4789))
    except OSError:
        return False
    return True


def cluster_guest_mtu(bridge: str) -> int | None:
    """MTU guests on a managed bridge must use, or ``None`` for standalone bridges."""
    mtu = (cluster_claim(bridge) or {}).get("mtu")
    return mtu if type(mtu) is int else None


def link_set_mtu_in_netns(pid: int, iface: str, mtu: int) -> None:
    """Set a container interface's MTU inside ``pid``'s network namespace."""
    _invoke_helper("link-mtu-in-netns", str(int(pid)), iface, str(int(mtu)))


def link_set_mac_in_netns(pid: int, iface: str, mac: str) -> None:
    """Set a container interface's MAC address inside ``pid``'s network namespace."""
    _invoke_helper("link-mac-in-netns", str(int(pid)), iface, mac)


def link_set_name_in_netns(pid: int, oldname: str, newname: str) -> None:
    """Rename ``oldname`` to ``newname`` inside ``pid``'s netns.

    Used to rename the veth peer (``...p``) to ``eth{iface}`` after it has
    been moved into the container's netns. On a cross-host network the
    renamed interface also gets the network's guest MTU, taken from the bridge
    its host end is attached to.
    """
    _invoke_helper("link-set-name-in-netns", str(int(pid)), oldname, newname)
    if oldname.endswith("p"):
        _exists, master, _up = link_state(f"{oldname[:-1]}h")
        mtu = cluster_guest_mtu(master) if master else None
        if mtu is not None:
            link_set_mtu_in_netns(pid, newname, mtu)


def addr_up_in_netns(pid: int, iface: str) -> None:
    """Bring ``iface`` up inside ``pid``'s netns."""
    _invoke_helper("addr-up-in-netns", str(int(pid)), iface)


def addr_add_in_netns(pid: int, iface: str, cidr: str) -> None:
    """Assign ``cidr`` to ``iface`` inside ``pid``'s netns (#287).

    Wraps the helper's ``addr-add-in-netns`` verb (``nsenter -t <pid> -n
    ip addr add <cidr> dev <iface>``) — used for the host-assigned static
    address on a container's ``mgmt0`` interface.  The verb and its CIDR
    validation already existed for NAT-Cloud config paths.
    """
    _invoke_helper("addr-add-in-netns", str(int(pid)), iface, cidr)


def read_iface_mac(pid: int, iface: str) -> str:
    """Return the MAC of ``iface`` inside ``pid``'s netns (US-205b).

    Wraps the helper's ``read-iface-mac`` verb, which asks ``ip`` inside the
    namespace.  Used by ``_read_docker_live_mac`` because US-207 made
    ``--network=none`` containers leave Docker's
    ``.NetworkSettings.Networks`` empty.
    """
    proc = _invoke_helper("read-iface-mac", str(int(pid)), iface)
    return (proc.stdout or "").strip()


def list_ipv4_addrs() -> list[tuple[str, str]]:
    """Return ``(iface, cidr)`` for every IPv4 address on the host (#287).

    Wraps the helper's ``list-ipv4-addrs`` verb.  Used by the docker mgmt
    attachment to avoid handing two labs the same /24 and to reuse an
    existing mgmt bridge's already-assigned gateway.
    """
    proc = _invoke_helper("list-ipv4-addrs")
    pairs: list[tuple[str, str]] = []
    for line in (proc.stdout or "").splitlines():
        fields = line.split()
        if len(fields) == 2:
            pairs.append((fields[0], fields[1]))
    return pairs


def tap_exists(name: str) -> bool:
    """Return True if a Linux interface named ``name`` currently exists.

    Uses the same unprivileged ``ip link show`` check as ``bridge_exists``.
    Sandbox mode (#253): always False (see bridge_exists).
    """
    if sandbox_mode():
        return False
    try:
        proc = _run([_ip_bin(), "link", "show", name])
    except FileNotFoundError:
        return False
    return proc.returncode == 0


# Read anchor for :func:`link_state` (module-level so tests can point it
# at a synthetic sysfs tree).
_SYSFS_NET = Path("/sys/class/net")


def link_state(name: str) -> tuple[bool, str | None, bool]:
    """``(exists, master, admin_up)`` for a host link, read from sysfs.

    Zero-subprocess companion to the privileged write verbs (#277): the
    reconcile paths consult this before ``link_master_any`` / ``link_up`` /
    ``link_set_nomaster`` and skip writes the kernel state already
    satisfies — each skipped write saves a ~150ms sudo+helper spawn, which
    is what made lab-open reconciles take ~30s on node-dense labs.
    ``master`` is ``None`` when the link has no master (or doesn't exist).
    Admin-up is the IFF_UP flag (``/sys/class/net/<name>/flags``), not
    operstate — a masterless down TAP reports ``(True, None, False)``.

    Sandbox mode (#253): the kernel holds nothing — ``(False, None, False)``,
    mirroring :func:`tap_exists` / :func:`bridge_exists`.
    """
    if sandbox_mode():
        return False, None, False
    base = _SYSFS_NET / name
    if not base.is_dir():
        return False, None, False
    master: str | None = None
    try:
        master = os.readlink(base / "master").rstrip("/").rsplit("/", 1)[-1]
    except OSError:
        master = None
    admin_up = False
    try:
        flags = int((base / "flags").read_text().strip(), 16)
        admin_up = bool(flags & 0x1)  # IFF_UP
    except (OSError, ValueError):
        admin_up = False
    return True, master, admin_up


# #444: the mask the privileged helper applies to lab network bridges
# (deploy/nova-ve-net.py GROUP_FWD_MASK). Mirrored here so the lab-open
# reconcile can tell a pre-#444 bridge (kernel default 0) from one already
# carrying it, without spawning the helper.
GROUP_FWD_MASK = 0xFFF8


def bridge_group_fwd_mask(name: str) -> int | None:
    """``group_fwd_mask`` of a host bridge, read unprivileged from sysfs.

    ``None`` when unreadable — missing link, no such file, garbage content,
    or sandbox mode (the kernel holds nothing there, mirroring
    :func:`link_state`). A caller that knows the bridge exists treats
    ``None`` as "mask not known to be correct".
    """
    if sandbox_mode() or "/" in name:
        return None
    try:
        text = (_SYSFS_NET / name / "bridge" / "group_fwd_mask").read_text().strip()
        return int(text, 0)
    except (OSError, ValueError):
        return None


def tap_add(name: str) -> None:
    """Create a Linux TAP device with ``name`` via the privileged helper.

    Used by the QEMU start path (US-302): one TAP per NIC, attached to the
    network's bridge before QEMU launches with ``-netdev tap,ifname=...``.
    Raises :class:`HostNetUnknown` if the kernel rejects the creation.
    """
    _invoke_helper("tap-add", name)


def tap_del(name: str) -> None:
    """Delete a Linux TAP device via the privileged helper.

    The helper's ``tap-del`` verb is ``ip link del <name>``; it also works
    for veth host-ends. Raises :class:`HostNetEINVAL` if the link is gone.
    """
    _invoke_helper("tap-del", name)


def link_del(name: str) -> None:
    """Delete a host-side link (TAP or veth host-end) via the helper.

    Uses the helper's ``link-del`` verb whose validator accepts both TAP
    and veth host-end names. Deleting the host end of a veth pair
    auto-removes the peer.
    """
    _invoke_helper("link-del", name)


def try_link_del(name: str) -> None:
    """Best-effort link deletion — swallows :class:`HostNetEINVAL` (already gone).

    Used in rollback / cleanup paths where the kernel object may already
    have been removed by an earlier step or an external sweeper.
    """
    try:
        link_del(name)
    except HostNetEINVAL:
        return
    except HostNetValidationError:
        # Validation failures should not be silenced — propagate so the
        # caller sees the bug.
        raise
    except HostNetError:
        # Any other helper failure is still best-effort: log and continue.
        logger.warning("try_link_del(%s): non-fatal cleanup failure", name)


def try_bridge_del(name: str) -> None:
    """Best-effort bridge deletion — swallows :class:`HostNetEINVAL` (already gone).

    Used in orphan-sweep paths.
    """
    try:
        bridge_del(name)
    except HostNetEINVAL:
        return
    except HostNetError:
        logger.warning("try_bridge_del(%s): non-fatal cleanup failure", name)


# ---------------------------------------------------------------------------
# Orphan sweep (US-206)
# ---------------------------------------------------------------------------

import re as _re

# Patterns that match nova-ve-owned kernel objects.
# Bridges: nove<4-hex>n<network_id>, nove<4-hex>mg, nove<4-hex>m<node_id>
# TAPs / veth host-ends: nve<4-hex>d<node_id>(i<iface>|mt|m)[h|p]?
_RE_BRIDGE = _re.compile(r"^nove([0-9a-f]{4})(n\d{1,5}|mg|m(\d{1,3}))$")
_RE_NVE_IFACE = _re.compile(r"^nve([0-9a-f]{4})d(\d{1,3})(i\d{1,2}[hp]?|mt[hp]?|m[hp])$")
_RE_OOB_NETNS = _re.compile(r"nve-([0-9a-f]{4})-d(\d{1,3})-oob")


def oob_netns_setup(
    ns: str,
    bridge: str,
    host_veth: str,
    peer_veth: str,
    watch_pid: int,
    *,
    host_cidr: str | None = None,
    dhcp_client: bool = False,
    dhcp_target: str | None = None,
) -> int:
    """Create the isolated management segment of one node.

    ``host_cidr`` gives the host end a static address. ``dhcp_client`` starts
    the DHCP client daemon instead and returns its pid.
    """
    if sandbox_mode():
        return 0
    args = [ns, bridge, host_veth, peer_veth, str(int(watch_pid))]
    if host_cidr is not None:
        args.extend(["--host-cidr", str(host_cidr)])
    if dhcp_client:
        args.append("--dhcp-client")
    if dhcp_target is not None:
        args.extend(["--dhcp-target", str(dhcp_target)])
    proc = _invoke_helper("oob-netns-setup", *args)
    text = (proc.stdout or "").strip()
    if dhcp_client and not text.isdigit():
        raise HostNetError(
            f"oob-netns-setup did not return a dhcp pid: stdout={text!r} stderr={(proc.stderr or '').strip()!r}",
            returncode=proc.returncode,
            stderr=proc.stderr or "",
        )
    return int(text) if text.isdigit() else 0


def oob_netns_cleanup(ns: str, bridge: str, host_veth: str) -> None:
    """Stop the node's DHCP client and remove its namespace, veth, bridge and lease file."""
    if sandbox_mode():
        return
    _invoke_helper("oob-netns-cleanup", ns, bridge, host_veth)


def _oob_segment(lab_hash: str, node_id: int) -> tuple[str, str, str]:
    """Return ``(namespace, bridge, host veth)`` of the isolated management segment of one node."""
    return (f"nve-{lab_hash}-d{node_id}-oob", f"nove{lab_hash}m{node_id}", f"nve{lab_hash}d{node_id}mh")


def _sweep_oob_segment(lab_hash: str, node_id: int) -> list[str]:
    """Remove the isolated management segment of one node; return the names of what was removed."""
    try:
        segment = _oob_segment(lab_hash, node_id)
        oob_netns_cleanup(*segment)
    except Exception:  # noqa: BLE001
        logger.warning("orphan-sweep: failed oob cleanup (lab hash=%s node=%s)", lab_hash, node_id, exc_info=True)
        return []
    return list(segment)


def _list_oob_netns() -> list[str]:
    try:
        proc = _run([_ip_bin(), "netns", "list"])
    except FileNotFoundError:
        return []
    if proc.returncode != 0:
        return []
    names: list[str] = []
    for line in proc.stdout.splitlines():
        first = line.strip().split(None, 1)
        if first and _RE_OOB_NETNS.fullmatch(first[0]):
            names.append(first[0])
    return names


def _oob_segment_exists(lab_hash: str, node_id: int) -> bool:
    """Whether the namespace or the bridge of one node's isolated management segment is still present."""
    ns, bridge, _host_veth = _oob_segment(lab_hash, node_id)
    return ns in _list_oob_netns() or bridge in _list_host_ifaces_prefixed(bridge)


def _lab_oob_node_ids(lab_hash: str, candidates: Sequence[str]) -> set[int]:
    """Node ids of one lab whose isolated management segment still has a veth, namespace or bridge."""
    node_ids = {
        int(m.group(2)) for name in candidates if (m := _RE_NVE_IFACE.match(name)) and name.endswith(("mh", "mp"))
    }
    node_ids.update(
        int(m.group(2)) for ns in _list_oob_netns() if (m := _RE_OOB_NETNS.fullmatch(ns)) and m.group(1) == lab_hash
    )
    node_ids.update(
        int(m.group(3))
        for bridge in _list_host_ifaces_prefixed(f"nove{lab_hash}m")
        if (m := _RE_BRIDGE.fullmatch(bridge)) and m.group(3)
    )
    return node_ids


def _list_host_ifaces_prefixed(prefix: str) -> list[str]:
    """Return names of host interfaces whose name starts with ``prefix``.

    Uses ``ip -o link show`` (unprivileged read) and parses the output.
    Returns an empty list on any failure so callers degrade gracefully.
    """
    try:
        proc = _run([_ip_bin(), "-o", "link", "show"])
    except FileNotFoundError:
        return []
    if proc.returncode != 0:
        return []
    names: list[str] = []
    for line in proc.stdout.splitlines():
        # Format: "<index>: <name>[@<peer>]: <flags> ..."
        parts = line.split(":", 2)
        if len(parts) < 2:
            continue
        raw_name = parts[1].strip().split("@")[0]
        if raw_name.startswith(prefix):
            names.append(raw_name)
    return names


def sweep_node_host_ifaces(lab_id: str, node_id: int) -> list[str]:
    """Remove all host-side veth/TAP interfaces and the isolated management segment of ``(lab_id, node_id)``.

    Best-effort: failures on individual objects are logged and skipped so a
    single stuck object does not block the rest.

    Returns the list of names that were successfully deleted.
    """
    try:
        instance_id = get_instance_id()
    except HostNetInstanceIdMissing:
        return []

    lab_hash = f"{_lab_hash(lab_id, instance_id):04x}"
    candidates = [
        name
        for name in _list_host_ifaces_prefixed(f"nve{lab_hash}d{node_id}")
        if (match := _RE_NVE_IFACE.match(name)) and match.group(2) == str(node_id)
    ]
    removed: list[str] = []
    if any(name.endswith(("mh", "mp")) for name in candidates) or _oob_segment_exists(lab_hash, node_id):
        removed.extend(_sweep_oob_segment(lab_hash, node_id))
    for name in candidates:
        if name.endswith(("mh", "mp")):
            continue
        try:
            try_link_del(name)
            removed.append(name)
            logger.info("orphan-sweep: removed iface %s (lab=%s node=%s)", name, lab_id, node_id)
        except Exception:  # noqa: BLE001
            logger.warning(
                "orphan-sweep: failed to remove iface %s (lab=%s node=%s)",
                name, lab_id, node_id, exc_info=True,
            )
    return removed


def sweep_lab_host_ifaces(lab_id: str) -> list[str]:
    """Remove all host-side veth/TAP interfaces and isolated management segments of ``lab_id``.

    Called on lab stop.  Best-effort: individual failures are logged and skipped.

    Returns the list of names that were successfully deleted.
    """
    try:
        instance_id = get_instance_id()
    except HostNetInstanceIdMissing:
        return []

    lab_hash = f"{_lab_hash(lab_id, instance_id):04x}"
    candidates = _list_host_ifaces_prefixed(f"nve{lab_hash}")
    removed: list[str] = []
    for node_id in sorted(_lab_oob_node_ids(lab_hash, candidates)):
        removed.extend(_sweep_oob_segment(lab_hash, node_id))
    for name in candidates:
        if not _RE_NVE_IFACE.match(name) or name.endswith(("mh", "mp")):
            continue
        try:
            try_link_del(name)
            removed.append(name)
            logger.info("orphan-sweep: removed lab iface %s (lab=%s)", name, lab_id)
        except Exception:  # noqa: BLE001
            logger.warning(
                "orphan-sweep: failed to remove lab iface %s (lab=%s)",
                name, lab_id, exc_info=True,
            )
    return removed


def sweep_orphan_bridges(known_lab_ids: "set[str]") -> list[str]:
    """Scan host bridges and delete any ``nove*`` bridge not owned by a known lab.

    ``known_lab_ids`` is the set of lab IDs currently on disk.  Any ``nove*``
    bridge whose hash prefix does not match any of those labs is an orphan
    (left behind by a crashed backend or a deleted lab) and is removed.

    Best-effort: individual failures are logged and skipped.

    Returns the list of bridge names that were successfully deleted.
    """
    try:
        instance_id = get_instance_id()
    except HostNetInstanceIdMissing:
        return []

    # Build a set of known 4-hex hash prefixes from known labs.
    known_hashes: set[str] = set()
    for lab_id in known_lab_ids:
        h = _lab_hash(lab_id, instance_id)
        known_hashes.add(f"{h:04x}")

    candidates = _list_host_ifaces_prefixed("nove")
    removed: list[str] = []
    for name in candidates:
        m = _RE_BRIDGE.match(name)
        if not m:
            continue
        bridge_hash = m.group(1)
        if bridge_hash in known_hashes:
            continue
        if is_overlay_bridge(name) or cluster_claim(name) is not None:
            # Named by the controller, so this host's lab hashes say nothing
            # about it; only an explicit overlay removal deletes it (#436).
            continue
        # Orphan — no live lab owns this bridge.
        logger.warning("orphan-sweep: found orphan bridge %s (no matching lab)", name)
        try:
            if m.group(3):
                removed.extend(_sweep_oob_segment(bridge_hash, int(m.group(3))))
            else:
                if m.group(2) == "mg":
                    try:
                        dnsmasq_stop(name)
                    except HostNetError as exc:
                        logger.warning("orphan-sweep: dnsmasq_stop(%s) failed (%s)", name, exc)
                try_bridge_del(name)
                removed.append(name)
            logger.info("orphan-sweep: deleted orphan bridge %s", name)
        except Exception:  # noqa: BLE001
            logger.warning(
                "orphan-sweep: failed to delete orphan bridge %s", name, exc_info=True,
            )
    return removed


def sweep_orphan_ifaces(known_lab_ids: "set[str]") -> list[str]:
    """Scan host interfaces and delete any ``nve*`` iface not owned by a known lab.

    Mirrors :func:`sweep_orphan_bridges` for TAP/veth host-ends.
    Best-effort: individual failures are logged and skipped.

    Returns the list of interface names that were successfully deleted.
    """
    try:
        instance_id = get_instance_id()
    except HostNetInstanceIdMissing:
        return []

    known_hashes: set[str] = set()
    for lab_id in known_lab_ids:
        h = _lab_hash(lab_id, instance_id)
        known_hashes.add(f"{h:04x}")

    candidates = _list_host_ifaces_prefixed("nve")
    removed: list[str] = []
    cleaned: set[tuple[str, int]] = set()
    for name in candidates:
        m = _RE_NVE_IFACE.match(name)
        if not m:
            continue
        iface_hash, node_id = m.group(1), int(m.group(2))
        if iface_hash in known_hashes:
            continue
        logger.warning("orphan-sweep: found orphan iface %s (no matching lab)", name)
        try:
            if name.endswith(("mh", "mp")):
                if (iface_hash, node_id) not in cleaned:
                    removed.extend(_sweep_oob_segment(iface_hash, node_id))
                    cleaned.add((iface_hash, node_id))
            else:
                try_link_del(name)
                removed.append(name)
                logger.info("orphan-sweep: deleted orphan iface %s", name)
        except Exception:  # noqa: BLE001
            logger.warning(
                "orphan-sweep: failed to delete orphan iface %s", name, exc_info=True,
            )
    return removed


def sweep_orphan_oob_netns(known_lab_ids: "set[str]") -> list[str]:
    """Delete every isolated management namespace whose lab is not in ``known_lab_ids``.

    Covers namespaces left without a veth or bridge, which the interface and
    bridge sweeps cannot see.  Best-effort: failures are logged and skipped.

    Returns the list of names that were successfully deleted.
    """
    try:
        instance_id = get_instance_id()
    except HostNetInstanceIdMissing:
        return []

    known_hashes = {f"{_lab_hash(lab_id, instance_id):04x}" for lab_id in known_lab_ids}
    removed: list[str] = []
    for ns in _list_oob_netns():
        m = _RE_OOB_NETNS.fullmatch(ns)
        if not m or m.group(1) in known_hashes:
            continue
        logger.warning("orphan-sweep: found orphan oob netns %s (no matching lab)", ns)
        removed.extend(_sweep_oob_segment(m.group(1), int(m.group(2))))
    return removed
