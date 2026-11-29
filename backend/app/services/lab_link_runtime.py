# Copyright (c) 2026 Fahad Yousuf <fahadysf@gmail.com>
# SPDX-License-Identifier: Apache-2.0

"""Link runtime control (#438): the carrier and impairment of one link endpoint.

A link of the v2 schema joins one node interface to one network. Its control
record, ``link["control"]``, states what the node should experience on that
interface: whether the carrier is up, and the delay, jitter, loss and
bandwidth the host adds in front of it. The record is desired state. It is
written only by :class:`LabLinkRuntimeService`, it travels with the lab file,
and the runtime reconciler enforces it whenever the node starts or one of its
interfaces is attached again.

Enforcement exists for QEMU nodes only. Their TAP carries one netem root
qdisc, installed through the privileged helper, and the guest-visible carrier
is set over QMP. The TAP name is always derived here from the lab, the node
and the interface index; no caller supplies a device, a host or command text,
and every number is bounded before it reaches the host.

Desired and observed state are reported apart: what a link should do comes
from its record, and what it does right now is read back from the host (the
kernel's qdisc, the TAP in sysfs). QEMU sets a netdev's carrier over QMP but
has no query for it, so a carrier change is reported as acknowledged rather
than verified; ``verification`` says how far the observation goes.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Mapping

from app.services import audit_service, host_net
from app.services import link_service as _links
from app.services.async_utils import notify_after_mutation, run_mutation
from app.services.cluster.service import cluster_service
from app.services.lab_service import (
    LEGACY_SCHEMA_ERROR,
    LabService,
    _normalize_relative_lab_path,
    locked_lab_async,
)
from app.services.node_runtime_service import NodeRuntimeService
from app.services.runtime_mutex import runtime_mutex
from app.services.shared_network_service import bridge_identity
from app.services.ws_hub import ws_hub

_logger = logging.getLogger("nova-ve.lab_link_runtime")

CONTROL_KEY = "control"
SUPPORTED_NODE_TYPE = "qemu"
IMPAIRMENT_FIELDS = ("delay_ms", "jitter_ms", "loss_pct", "bandwidth_kbps")
# Shared with the helper through host_net; the helper re-validates each one.
LIMITS = host_net.LINK_SHAPE_LIMITS
# Runtime-record list of the node's TAPs this backend gave a netem qdisc.
SHAPED_TAPS_KEY = "shaped_taps"
MAX_MESSAGE_CHARS = 300

_LAB_MISSING = "Lab does not exist (60038)."
_NO_ENDPOINT = (
    "This link does not join a node interface to a network, so there is no interface to control."
)
_REVISION_MESSAGE = (
    "The lab changed since it was read; read it again and retry with its current revision."
)
# Reasons that ask for a retry rather than describe the target.
_BUSY_STATUSES = {"node_busy": 409, "cluster_not_loaded": 503}
# QEMU sets a netdev's link state over QMP but has no query for it: the
# carrier can only be acknowledged by the command that set it.
_ACKNOWLEDGED = (
    "QEMU accepted the carrier change but has no query for link state, "
    "so the guest-visible carrier is not read back."
)
_CARRIER_UNKNOWN = (
    "QEMU has no query for link state, so the guest-visible carrier is not read back."
)


# ---------------------------------------------------------------------------
# The control record
# ---------------------------------------------------------------------------


class ControlRecordError(ValueError):
    """A persisted control record is not one this service wrote."""


class InvalidSettings(ValueError):
    """Settings that are each in range but do not go together."""

    def __init__(self, control: "Control") -> None:
        self.control = control
        super().__init__(
            f"jitter_ms ({control.jitter_ms}) must not exceed delay_ms ({control.delay_ms})"
        )


@dataclass(frozen=True)
class Control:
    """What one link endpoint should do. All-zero impairment shapes nothing."""

    up: bool = True
    delay_ms: int = 0
    jitter_ms: int = 0
    loss_pct: int = 0
    bandwidth_kbps: int = 0

    @property
    def impaired(self) -> bool:
        return any(getattr(self, field) for field in IMPAIRMENT_FIELDS)

    def as_dict(self) -> dict[str, Any]:
        return {"up": self.up, **{field: getattr(self, field) for field in IMPAIRMENT_FIELDS}}


def read_control(link: Any) -> Control | None:
    """The control record of ``link``, or ``None`` when it has none.

    Raises :class:`ControlRecordError` for a record that is malformed or out
    of range: it was not written here and is not enforced.
    """
    record = link.get(CONTROL_KEY) if isinstance(link, dict) else None
    if record is None:
        return None
    if not isinstance(record, dict) or type(record.get("up")) is not bool:
        raise ControlRecordError("control record must be an object with a boolean up")
    values: dict[str, int] = {}
    for field in IMPAIRMENT_FIELDS:
        value = record.get(field)
        if type(value) is not int or not 0 <= value <= LIMITS[field]:
            raise ControlRecordError(f"{field} is out of range")
        values[field] = value
    control = Control(up=record["up"], **values)
    if control.jitter_ms > control.delay_ms:
        raise ControlRecordError("jitter_ms exceeds delay_ms")
    return control


def resolve_settings(previous: Control | None, changes: Mapping[str, Any]) -> Control:
    """The settings that result when the fields present in ``changes``
    replace those of ``previous`` (of the defaults when there is none).

    A field left out keeps its value. ``0`` and ``up: false`` are explicit
    resets and never mean "keep". Every value is checked again here, so an
    in-process caller gets the same refusal as an HTTP one.
    """
    if set(changes) - {"up", *IMPAIRMENT_FIELDS}:
        raise ControlRecordError("unknown link setting")
    merged = (previous or Control()).as_dict()
    for field, value in changes.items():
        if value is not None:
            merged[field] = value
    if type(merged["up"]) is not bool or any(
        type(merged[field]) is not int or not 0 <= merged[field] <= LIMITS[field]
        for field in IMPAIRMENT_FIELDS
    ):
        raise ControlRecordError("a setting is outside its range")
    control = Control(**merged)
    # Jitter varies the delay by plus or minus its value; more would let the
    # kernel see a negative delay.
    if control.jitter_ms > control.delay_ms:
        raise InvalidSettings(control)
    return control


def write_control(link: dict, control: Control) -> None:
    link[CONTROL_KEY] = {
        **control.as_dict(), "updated_at": datetime.now(timezone.utc).isoformat()
    }


# ---------------------------------------------------------------------------
# Lookup helpers shared with the runtime reconciler
# ---------------------------------------------------------------------------


def link_endpoints(link: Any) -> tuple[dict[str, int], int] | None:
    """``(node endpoint, network id)`` when ``link`` joins one node interface
    to one network; ``None`` for every other shape."""
    node_endpoint: dict | None = None
    network_id: int | None = None
    if not isinstance(link, dict):
        return None
    for endpoint in (link.get("from"), link.get("to")):
        if not isinstance(endpoint, dict):
            return None
        if "network_id" in endpoint:
            if network_id is not None:
                return None
            network_id = endpoint["network_id"]
        elif "node_id" in endpoint:
            if node_endpoint is not None:
                return None
            node_endpoint = endpoint
        else:
            return None
    if node_endpoint is None or network_id is None:
        return None
    try:
        return (
            {
                "node_id": int(node_endpoint["node_id"]),
                "interface_index": int(node_endpoint.get("interface_index", 0)),
            },
            int(network_id),
        )
    except (TypeError, ValueError):
        return None


def saved_control(link: Any) -> Control | None:
    """The control record of ``link`` when it is usable, else ``None``.

    An unusable record is logged and treated as absent: the reconciler never
    acts on a record this service did not write.
    """
    try:
        return read_control(link)
    except ControlRecordError as exc:
        _logger.warning(
            "link %s has an unusable control record and is left alone (%s)",
            link.get("id") if isinstance(link, dict) else None, exc,
        )
        return None


def control_for(lab_data: dict, node_id: int, interface_index: int) -> Control | None:
    """The control of the link that wires ``(node, interface)`` to a network.

    At most one such link exists.
    """
    wanted = {"node_id": int(node_id), "interface_index": int(interface_index)}
    for link in lab_data.get("links") or []:
        endpoints = link_endpoints(link)
        if endpoints is None or endpoints[0] != wanted:
            continue
        return saved_control(link)
    return None


def held_down_interfaces(lab_data: dict, node_id: int) -> set[int]:
    """Interface indices of ``node_id`` whose link control keeps the carrier down."""
    held: set[int] = set()
    for link in lab_data.get("links") or []:
        endpoints = link_endpoints(link)
        if endpoints is None or endpoints[0]["node_id"] != int(node_id):
            continue
        control = saved_control(link)
        if control is not None and not control.up:
            held.add(endpoints[0]["interface_index"])
    return held


def interface_tap(lab_id: str, node_id: int, interface_index: int) -> str:
    """The host TAP of one node interface, derived and nothing else."""
    return host_net.tap_name(str(lab_id), int(node_id), int(interface_index))


def expected_bridge(lab_id: str, network_id: int, network: Any) -> str | None:
    """The bridge a link's network resolves to, resolved as :mod:`link_service` does."""
    runtime = network.get("runtime") if isinstance(network, dict) else None
    name = runtime.get("bridge_name") if isinstance(runtime, dict) else None
    if isinstance(name, str) and name:
        return name
    try:
        return host_net.bridge_name(*bridge_identity(lab_id, int(network_id), network or {}))
    except (host_net.HostNetError, host_net.HostNetInstanceIdMissing, ValueError, TypeError):
        return None


def _mark_shaped(runtime_service: Any, runtime: dict, tap: str) -> None:
    with runtime_service._lock:
        shaped = list(runtime.get(SHAPED_TAPS_KEY) or [])
        if tap not in shaped:
            shaped.append(tap)
        runtime[SHAPED_TAPS_KEY] = shaped
    runtime_service._persist_runtime(runtime)


def _unmark_shaped(runtime_service: Any, runtime: dict, tap: str) -> None:
    with runtime_service._lock:
        runtime[SHAPED_TAPS_KEY] = [
            name for name in runtime.get(SHAPED_TAPS_KEY) or [] if name != tap
        ]
    runtime_service._persist_runtime(runtime)


_IDLE = {"changed": False, "observed": None, "error": None}


def shape_tap(
    runtime_service: Any,
    runtime: dict | None,
    lab_id: str,
    node_id: int,
    interface_index: int,
    control: Control | None,
    *,
    force: bool = False,
) -> dict[str, Any]:
    """Give the interface's TAP the shaping of ``control``; ``None`` is none.

    A TAP with no impairment is left alone unless there is reason to think it
    carries stale shaping: ``force`` when it survived from an earlier run or
    was just attached again, or its name in the runtime record's list of TAPs
    this backend shaped. Never raises, so a start or reconcile never fails
    on it; the result says what happened::

        {"changed": bool, "observed": readback or None, "error": str or None}
    """
    try:
        if control is not None and control.impaired:
            target, tap = control, None
        else:
            # Nothing is asked for: act only when stale shaping is plausible.
            if runtime is None and not force:
                return dict(_IDLE)
            tap = interface_tap(lab_id, node_id, interface_index)
            if not force and (runtime is None or tap not in (runtime.get(SHAPED_TAPS_KEY) or [])):
                return dict(_IDLE)
            target = Control()
        tap = tap or interface_tap(lab_id, node_id, interface_index)
        if target.impaired and runtime is not None:
            # Recorded first, so an interrupted call is still cleaned up later.
            _mark_shaped(runtime_service, runtime, tap)
        observed = host_net.tap_shape_set(
            tap,
            delay_ms=target.delay_ms,
            jitter_ms=target.jitter_ms,
            loss_pct=target.loss_pct,
            bandwidth_kbps=target.bandwidth_kbps,
        )
        if not target.impaired and runtime is not None:
            _unmark_shaped(runtime_service, runtime, tap)
    except Exception as exc:  # noqa: BLE001 - best-effort by contract
        _logger.warning(
            "link control: could not shape the host interface of node %s interface %s (%s)",
            node_id, interface_index, exc,
        )
        return {"changed": False, "observed": None, "error": _truncate(exc)}
    return {"changed": True, "observed": observed, "error": None}


def converge_at_start(
    lab_data: dict,
    lab_id: str,
    node_id: int,
    taps: Mapping[int, str],
    reused: Any = (),
) -> list[str]:
    """Shape the TAPs a QEMU node starts with, before the guest can send.

    Each TAP gets the shaping of its link's control record. One found on the
    host from an earlier run (``reused``) is cleared when nothing is asked
    for, since a link deleted since may have left its shaping on it.
    Returns the TAPs left with a netem qdisc, for the runtime record.
    """
    reused = set(reused)
    shaped: list[str] = []
    try:
        for index, tap in taps.items():
            control = control_for(lab_data, int(node_id), int(index))
            result = shape_tap(None, None, lab_id, node_id, index, control, force=index in reused)
            if result["error"] is None and result["changed"] and control is not None and control.impaired:
                shaped.append(tap)
    except Exception:  # noqa: BLE001 - a start never fails on link control
        _logger.exception("link control: could not shape the TAPs of node %s at start", node_id)
        return []
    return shaped


def clear_stale_shaping(
    runtime_service: Any, runtime: dict, lab_id: str, node_id: int, interface_index: int
) -> None:
    """Remove the shaping of a deleted link from a boot TAP that is attached again.

    A boot TAP outlives its links. This backend records every TAP it shapes
    on the node's runtime record, so this costs a host command only when
    there is something to remove. Never raises.
    """
    try:
        tap = interface_tap(lab_id, node_id, interface_index)
    except (host_net.HostNetError, host_net.HostNetInstanceIdMissing):
        return
    if tap not in (runtime.get(SHAPED_TAPS_KEY) or []):
        return
    shape_tap(runtime_service, runtime, lab_id, node_id, interface_index, None, force=True)


# ---------------------------------------------------------------------------
# The application operation
# ---------------------------------------------------------------------------


class LinkRuntimeError(Exception):
    """A refused or failed request.

    ``status`` is the HTTP status, ``reason`` a stable domain code, ``data``
    the report to return when there is one, and ``headers`` extra headers.
    """

    def __init__(
        self,
        status: int,
        reason: str,
        message: str,
        *,
        data: dict | None = None,
        headers: dict[str, str] | None = None,
    ) -> None:
        super().__init__(message)
        self.status = int(status)
        self.reason = reason
        self.message = message
        self.data = data
        self.headers = headers


@dataclass
class Target:
    """One link endpoint, resolved from the lab as it is now."""

    lab_path: str
    lab_id: str
    data: dict
    link: dict
    node: dict | None = None
    node_id: int | None = None
    interface_index: int | None = None
    interface: dict | None = None
    network: dict | None = None
    network_id: int | None = None


def _truncate(text: object) -> str:
    value = " ".join(str(text).split())
    if len(value) > MAX_MESSAGE_CHARS:
        return value[: MAX_MESSAGE_CHARS - 1] + "…"
    return value or "Unknown error"


def _reason(code: str, message: str) -> dict[str, str]:
    return {"code": code, "message": message}


def _revision(data: dict) -> int:
    meta = data.get("meta")
    try:
        return int(meta.get("revision") or 0) if isinstance(meta, dict) else 0
    except (TypeError, ValueError):
        return 0


def _read(lab_path: str) -> dict:
    try:
        return LabService.read_lab_json_static(lab_path)
    except FileNotFoundError as exc:
        raise LinkRuntimeError(404, "lab_missing", _LAB_MISSING) from exc
    except ValueError as exc:
        if str(exc).startswith(LEGACY_SCHEMA_ERROR):
            raise LinkRuntimeError(422, "legacy_schema", LEGACY_SCHEMA_ERROR) from exc
        raise


def _find_link(data: dict, link_id: str) -> dict | None:
    for link in data.get("links") or []:
        if isinstance(link, dict) and str(link.get("id")) == str(link_id):
            return link
    return None


def _interface(node: dict | None, interface_index: int) -> dict | None:
    if not isinstance(node, dict):
        return None
    return NodeRuntimeService._lookup_interface(node, int(interface_index))


def _mismatch(interface: tuple[int, int], endpoint: dict[str, int]) -> LinkRuntimeError:
    return LinkRuntimeError(
        422, "interface_mismatch", "The named interface is not an endpoint of this link.",
        data={"interface": dict(endpoint)},
    )


def _revision_error(current: int, expected: int) -> LinkRuntimeError:
    return LinkRuntimeError(
        409, "revision_mismatch", _REVISION_MESSAGE,
        data={"current_revision": current, "expected_revision": expected},
    )


class _Cancellation:
    """Remembers that the caller went away while a host command ran."""

    cancelled: bool = False


async def _settled(state: _Cancellation, function: Any, *args: Any, **kwargs: Any) -> Any:
    """Run a blocking host read or change in a worker. A cancelled request
    waits for it: it may hold a lock or have changed persistent state."""
    result, cancelled = await run_mutation(function, *args, **kwargs)
    state.cancelled = state.cancelled or cancelled
    return result


def _not_running(state: str) -> dict[str, Any]:
    return {"node_state": state, "carrier": None, "tap": None, "impairment": None}


class LabLinkRuntimeService:
    """The one operation behind ``/links/{id}/runtime``.

    :meth:`inspect` reads a link endpoint without changing anything.
    :meth:`apply` is the same check with a resulting state: in ``preflight``
    mode it only reports; in ``apply`` mode it persists the settings and
    enforces them on a running node. All return the same report.
    """

    def __init__(self, runtime_service: Any | None = None) -> None:
        self._injected = runtime_service

    @property
    def runtime(self) -> Any:
        return self._injected if self._injected is not None else NodeRuntimeService()

    # -- resolution ---------------------------------------------------------

    def _resolve(
        self, lab_path: str, data: dict, link_id: str, interface: tuple[int, int] | None = None
    ) -> Target:
        """Resolve ``link_id``, and the ``interface`` the caller named."""
        link = _find_link(data, link_id)
        if link is None:
            raise LinkRuntimeError(404, "link_missing", "Link does not exist.")
        lab_id = str(data.get("id") or lab_path)
        endpoints = link_endpoints(link)
        if interface is None:
            if endpoints is None:
                return Target(lab_path, lab_id, data, link)
        else:
            if endpoints is None:
                raise LinkRuntimeError(422, "unsupported", _NO_ENDPOINT)
            if endpoints[0] != {"node_id": int(interface[0]), "interface_index": int(interface[1])}:
                raise _mismatch(interface, endpoints[0])
        node_endpoint, network_id = endpoints
        node_id, index = node_endpoint["node_id"], node_endpoint["interface_index"]
        node = (data.get("nodes") or {}).get(str(node_id))
        if not isinstance(node, dict):
            raise LinkRuntimeError(404, "node_missing", f"Node {node_id} does not exist.")
        return Target(
            lab_path, lab_id, data, link,
            node=node, node_id=node_id, interface_index=index,
            interface=_interface(node, index),
            network=(data.get("networks") or {}).get(str(network_id)),
            network_id=network_id,
        )

    def _state(self, target: Target) -> str:
        """``running``, ``stopped``, ``starting`` or ``unknown`` for the node."""
        if target.node_id is None:
            return "stopped"
        runtime = self.runtime
        if runtime.remote_placement(target.lab_id, target.node_id) is not None:
            return "unknown"
        if cluster_service.is_starting(target.lab_id, target.node_id):
            return "starting"
        return (
            "running" if runtime._runtime_record(target.lab_id, target.node_id) is not None
            else "stopped"
        )

    def _reasons(self, target: Target, state: str) -> list[dict[str, str]]:
        """Why this endpoint cannot be controlled here; empty when it can."""
        if target.node_id is None:
            return [_reason("link_shape_unsupported", _NO_ENDPOINT)]
        node = target.node or {}
        runtime = self.runtime
        reasons: list[dict[str, str]] = []
        if host_net.sandbox_mode():
            reasons.append(_reason(
                "sandbox_mode", "The host runs in sandbox mode and enforces no link settings.",
            ))
        kind = str(node.get("type") or "").lower()
        if kind != SUPPORTED_NODE_TYPE:
            reasons.append(_reason(
                "unsupported_runtime",
                f"Link control is implemented for {SUPPORTED_NODE_TYPE.upper()} nodes only; "
                f"a {kind or 'unknown'} node cannot be controlled yet.",
            ))
        remote = runtime.remote_placement(target.lab_id, target.node_id)
        if remote is not None:
            where = ""
            try:
                where = str(runtime._cluster().host_name(remote.get("host_id")) or "")
            except Exception:  # noqa: BLE001 - the name is decoration only
                where = ""
            reasons.append(_reason(
                "remote_placement",
                "This node runs on another compute host"
                + (f" ({where})" if where else "")
                + "; link control is not forwarded to compute hosts yet.",
            ))
        cluster = runtime._cluster()
        if cluster is not None and node.get("assigned_host_id") and not cluster.loaded:
            reasons.append(_reason(
                "cluster_not_loaded", "Cluster state is not loaded yet. Retry the request.",
            ))
        if not isinstance(target.network, dict):
            reasons.append(_reason(
                "network_missing", f"Network {target.network_id} of this link is not in the lab.",
            ))
        elif str(target.network.get("type") or "linux_bridge").startswith("pnet"):
            reasons.append(_reason(
                "network_type_unsupported",
                f"A {target.network.get('type')} network attaches the node differently; "
                "its links cannot be controlled.",
            ))
        try:
            uplink = NodeRuntimeService._interface_uplink(
                node.get("interfaces") or [], target.interface_index
            )
        except (TypeError, ValueError):  # an interface entry that is not a record
            uplink = False
        if uplink:
            reasons.append(_reason(
                "uplink_interface",
                "An interface with user-mode networking (uplink) has no host TAP to control.",
            ))
        if state == "running":
            if self._attachment(target) is None:
                reasons.append(_reason(
                    "interface_not_attached",
                    "The node is running but this interface has no attachment on the host; "
                    "reopen the lab or restart the node to attach it.",
                ))
        else:
            ethernet = node.get("ethernet")
            declared = target.interface is not None or (
                type(ethernet) is int and 0 <= target.interface_index < ethernet
            )
            if not declared:
                reasons.append(_reason(
                    "interface_not_declared",
                    "This interface is not one of the node's. It would only be hot-plugged "
                    "while the node runs, so nothing applies the settings at start.",
                ))
        if state == "starting":
            reasons.append(_reason(
                "node_busy", "A start is in flight for this node; retry when it is running or stopped.",
            ))
        # Asked last: it is the only check that runs a host command.
        if kind == SUPPORTED_NODE_TYPE and remote is None and not host_net.link_shaping_supported():
            reasons.append(_reason(
                "helper_upgrade_required",
                "The installed network helper cannot shape links; upgrade it and try again.",
            ))
        return reasons

    def _attachment(self, target: Target) -> dict | None:
        """The runtime record's attachment for this interface, when it names
        this link's network and the TAP derived for the interface."""
        runtime = self.runtime._runtime_record(target.lab_id, target.node_id)
        if not isinstance(runtime, dict) or runtime.get("kind") != SUPPORTED_NODE_TYPE:
            return None
        try:
            tap = interface_tap(target.lab_id, target.node_id, target.interface_index)
        except (host_net.HostNetError, host_net.HostNetInstanceIdMissing):
            return None
        for entry in runtime.get("interface_attachments") or []:
            if not isinstance(entry, dict):
                continue
            try:
                if int(entry.get("interface_index", -1)) != target.interface_index:
                    continue
                if int(entry.get("network_id", -1)) != target.network_id:
                    continue
            except (TypeError, ValueError):
                continue
            if entry.get("tap_name") in (None, "", tap):
                return entry
        return None

    def _settings(self, previous: Control | None, changes: Mapping[str, Any]) -> Control:
        try:
            return resolve_settings(previous, changes)
        except (InvalidSettings, ControlRecordError) as exc:
            raise LinkRuntimeError(422, "invalid_settings", str(exc)) from exc

    @staticmethod
    def _saved(link: dict) -> tuple[Control | None, str | None]:
        """The persisted control and, when it is unusable, why."""
        try:
            return read_control(link), None
        except ControlRecordError as exc:
            return None, str(exc)

    # -- observation --------------------------------------------------------

    def _observe(
        self, target: Target, state: str, impairment: dict[str, Any] | None = None
    ) -> tuple[dict[str, Any], list[str]]:
        """Read the endpoint as it is now. Nothing here changes anything.

        The shaping comes from the kernel and the TAP from sysfs. QEMU has no
        query for a netdev's link state, so the guest-visible carrier cannot
        be read back; ``carrier`` stays ``None`` and the note says so.
        ``impairment`` is a readback the caller already has from the helper.
        """
        notes: list[str] = []
        observed = _not_running(state)
        if target.node_id is None or state != "running":
            return observed, notes
        runtime = self.runtime._runtime_record(target.lab_id, target.node_id)
        if runtime is None:  # stopped between two reads
            observed["node_state"] = "stopped"
            return observed, notes
        if runtime.get("kind") != SUPPORTED_NODE_TYPE:
            return observed, notes
        try:
            tap = interface_tap(target.lab_id, target.node_id, target.interface_index)
        except (host_net.HostNetError, host_net.HostNetInstanceIdMissing) as exc:
            notes.append(f"The host interface cannot be named on this host: {_truncate(exc)}")
            return observed, notes
        bridge = expected_bridge(target.lab_id, target.network_id, target.network)
        try:
            exists, master, up = host_net.link_state(tap)
            observed["tap"] = {
                "present": bool(exists),
                "attached": bool(exists) and bridge is not None and master == bridge,
                "up": bool(up),
            }
        except host_net.HostNetError as exc:
            notes.append(f"The host interface could not be read: {_truncate(exc)}")
        if observed["tap"] and observed["tap"]["present"]:
            if impairment is not None:
                observed["impairment"] = impairment
            else:
                try:
                    observed["impairment"] = host_net.tap_shape_show(tap)
                except (host_net.HostNetError, OSError, ValueError) as exc:
                    notes.append(f"The effective shaping could not be read: {_truncate(exc)}")
        if self._attachment(target) is None:
            notes.append(
                "The node is running but this interface has no attachment on the host; "
                "reopen the lab or restart the node to attach it."
            )
        return observed, notes

    @staticmethod
    def _verification(desired: Control, observed: dict[str, Any], carrier_acknowledged: bool | None) -> str:
        """How the endpoint compares with ``desired`` after ``observed`` was read.

        ``verified``: every setting was read back and agrees. ``acknowledged``:
        everything readable agrees and QEMU accepted the carrier command, but
        the carrier itself cannot be read. ``mismatch``: something read back
        differs, or the host interface is not attached. ``unverified``:
        nothing differs but something could not be read, or the carrier was
        neither read nor just acknowledged. ``pending``: the node is not
        running, so nothing is in force.
        """
        if observed.get("node_state") != "running":
            return "pending"
        differs = unknown = False
        tap = observed.get("tap")
        if tap is None:
            unknown = True
        elif not (tap["present"] and tap["attached"] and tap["up"]):
            differs = True
        carrier = observed.get("carrier")
        if carrier is None:
            if not carrier_acknowledged:
                unknown = True
        elif carrier != desired.up:
            differs = True
        impairment = observed.get("impairment")
        if not isinstance(impairment, dict) or impairment.get("qdisc") is None:
            unknown = True
        else:
            netem = impairment["qdisc"] == "netem"
            if netem != desired.impaired:
                differs = True
            elif netem:
                for field in IMPAIRMENT_FIELDS:
                    value = impairment.get(field)
                    if value is None:
                        unknown = True
                    elif value != getattr(desired, field):
                        differs = True
        if differs:
            return "mismatch"
        if unknown:
            return "unverified"
        if observed.get("carrier") is None:
            return "acknowledged"
        return "verified"

    def _report(
        self,
        target: Target,
        *,
        mode: str,
        revision: int,
        changed: bool,
        previous: Control | None,
        desired: Control,
        reasons: list[dict[str, str]],
        observed: dict[str, Any] | None = None,
        outcome: str | None = None,
        notes: list[str] | None = None,
        carrier_acknowledged: bool | None = None,
    ) -> dict[str, Any]:
        if observed is None:
            observed, found = self._observe(target, self._state(target))
            notes = [*(notes or []), *found]
        if outcome is None:
            outcome = "supported" if not reasons else "unsupported"
        interface = None
        if target.node_id is not None:
            interface = {
                "node_id": target.node_id,
                "interface_index": target.interface_index,
                "name": str((target.interface or {}).get("name") or ""),
                "node_type": str((target.node or {}).get("type") or ""),
            }
        verification = self._verification(desired, observed, carrier_acknowledged)
        if verification == "acknowledged":
            notes = [*(notes or []), _ACKNOWLEDGED]
        elif observed.get("node_state") == "running" and observed.get("carrier") is None and not any(
            _CARRIER_UNKNOWN in note for note in notes or []
        ):
            notes = [*(notes or []), _CARRIER_UNKNOWN]
        return {
            "lab": "/" + target.lab_path.strip("/"),
            "link_id": str(target.link.get("id")),
            "interface": interface,
            "network_id": target.network_id,
            "mode": mode,
            "revision": int(revision),
            "changed": bool(changed),
            "supported": not reasons,
            "reasons": reasons,
            "previous": previous.as_dict() if previous is not None and mode != "read" else None,
            "desired": desired.as_dict(),
            "outcome": outcome,
            "verification": verification,
            "observed": observed,
            "notes": list(notes or []),
        }

    # -- the operation ------------------------------------------------------

    async def inspect(self, lab_path: str, link_id: str) -> dict[str, Any]:
        """Report a link endpoint as it is: its persisted control, whether
        this host can control it, and what is in force now. Changes nothing."""
        normalized = _normalize_relative_lab_path(lab_path)
        target = self._resolve(normalized, _read(normalized), link_id)
        return await _settled(_Cancellation(), self._inspect, target)

    def _inspect(self, target: Target) -> dict[str, Any]:
        previous, unusable = self._saved(target.link)
        reasons = self._reasons(target, self._state(target))
        notes: list[str] = []
        if unusable:
            reasons.append(_reason("control_record_invalid", "The saved settings of this link are unusable."))
            notes.append(
                f"The saved settings of this link are unusable ({unusable}) and are not enforced; "
                "apply the settings again to replace them."
            )
        return self._report(
            target, mode="read", revision=_revision(target.data), changed=False,
            previous=None, desired=previous or Control(), reasons=reasons,
            outcome="observed" if not reasons else "unsupported", notes=notes,
        )

    async def apply(
        self,
        lab_path: str,
        link_id: str,
        *,
        interface: tuple[int, int],
        expected_revision: int,
        mode: str = "apply",
        actor: str | None = None,
        **changes: Any,
    ) -> dict[str, Any]:
        """Check, and with ``mode="apply"`` also save and enforce, settings.

        ``changes`` holds only the fields being set: ``up``, ``delay_ms``,
        ``jitter_ms``, ``loss_pct`` and ``bandwidth_kbps``.
        """
        if mode not in ("preflight", "apply"):
            raise ValueError(f"Unsupported link runtime mode: {mode}")
        normalized = _normalize_relative_lab_path(lab_path)
        # Read once outside every lock to learn the node endpoint, which keys
        # the per-interface mutex. All of it is resolved again under the lock.
        data = _read(normalized)
        probe = self._resolve(normalized, data, link_id, interface)
        if mode == "preflight":
            return await _settled(
                _Cancellation(), self._preflight, normalized, link_id, interface,
                expected_revision, changes,
            )
        return await self._apply(
            normalized, link_id, interface, expected_revision, actor, changes,
            str(probe.lab_id), probe.node_id, probe.interface_index,
        )

    def _preflight(
        self, lab_path: str, link_id: str, interface: tuple[int, int],
        expected_revision: int, changes: dict[str, Any],
    ) -> dict[str, Any]:
        """Read-only: the checks of an apply, and what is in force now."""
        data = _read(lab_path)
        target = self._resolve(lab_path, data, link_id, interface)
        if _revision(data) != expected_revision:
            raise _revision_error(_revision(data), expected_revision)
        previous, unusable = self._saved(target.link)
        desired = self._settings(previous, changes)
        notes: list[str] = []
        if unusable:
            notes.append(f"The saved settings of this link are unusable ({unusable}); applying replaces them.")
        state = self._state(target)
        reasons = self._reasons(target, state)
        observed, found = self._observe(target, state)
        changed = (previous or Control()) != desired or bool(unusable)
        if changed:
            notes.append("Nothing was changed; send the same request with mode=apply to save and enforce it.")
        return self._report(
            target, mode="preflight", revision=_revision(data), changed=changed, previous=previous,
            desired=desired, reasons=reasons, observed=observed, notes=[*notes, *found],
        )

    async def _apply(
        self, lab_path: str, link_id: str, interface: tuple[int, int], expected_revision: int,
        actor: str | None, changes: dict[str, Any], lab_id: str, node_id: int, index: int,
    ) -> dict[str, Any]:
        cancellation = _Cancellation()
        # Interface mutex first, then the lab lock: the order create_link and
        # delete_link take, so a link change on this interface cannot interleave.
        async with runtime_mutex.acquire(lab_id, node_id, index):
            async with locked_lab_async(lab_path, reader=_read) as locked:
                target = self._resolve(lab_path, locked.data, link_id, interface)
                if _revision(locked.data) != expected_revision:
                    raise _revision_error(_revision(locked.data), expected_revision)
                previous, unusable = self._saved(target.link)
                desired = self._settings(previous, changes)
                state = await _settled(cancellation, self._state, target)
                reasons = await _settled(cancellation, self._reasons, target, state)
                for reason in reasons:
                    if reason["code"] in _BUSY_STATUSES:
                        raise LinkRuntimeError(_BUSY_STATUSES[reason["code"]], "busy", reason["message"])
                notes: list[str] = []
                if unusable:
                    notes.append(
                        f"The saved settings of this link were unusable ({unusable}) and have been replaced."
                    )
                if reasons:
                    raise LinkRuntimeError(
                        422, "unsupported", reasons[0]["message"],
                        data=self._report(
                            target, mode="apply", revision=_revision(locked.data), changed=False,
                            previous=previous, desired=desired, reasons=reasons,
                            outcome="unsupported", notes=notes,
                        ),
                    )
                changed = (previous or Control()) != desired or bool(unusable)
                if changed:
                    write_control(target.link, desired)
                    locked.data.pop("topology", None)
                    locked.save()
                report = await self._converge(
                    locked, target, previous, desired, state, changed, notes, expected_revision, cancellation
                )
        if changed:
            await notify_after_mutation(self._announce(target, report, actor), cancellation.cancelled)
        return report

    async def _converge(
        self, locked: Any, target: Target, previous: Control | None, desired: Control, state: str,
        changed: bool, notes: list[str], expected_revision: int, cancellation: _Cancellation,
    ) -> dict[str, Any]:
        """Make the node agree with the saved settings. The lab lock is held.

        A running node is always told its carrier and shaping again: both
        commands are idempotent, and only their readback shows whether the
        settings were already in force.
        """
        revision = locked.revision if changed else _revision(locked.data)
        common: dict[str, Any] = {
            "mode": "apply", "revision": revision, "changed": changed,
            "previous": previous, "desired": desired, "reasons": [],
        }
        if state != "running":
            # Saved only. The reconciler applies it when the node starts.
            return self._report(
                target, **common, observed=_not_running(state),
                outcome="pending" if changed else "unchanged",
                notes=[*notes, "The node is not running; the settings are saved and "
                       "take effect when the node starts."] if changed else notes,
            )
        try:
            observed, enforced = await _settled(
                cancellation, self._enforce, target, desired, (previous or Control()).up
            )
        except Exception:
            if changed:
                # Neither a changed host nor a changed lab stays behind.
                self._restore(locked, target.link, previous, expected_revision)
            raise
        notes = [*notes, *enforced]
        if observed.get("node_state") != "running":
            # The node stopped under the request; its TAPs went with it, and
            # the saved settings apply at its next start.
            return self._report(
                target, **common, observed=observed, outcome="pending",
                notes=[*notes, "The node stopped while its settings were applied; "
                       "they take effect when it starts."],
                carrier_acknowledged=True,
            )
        return self._report(
            target, **common, observed=observed, outcome="completed" if changed else "unchanged",
            notes=notes, carrier_acknowledged=True,
        )

    @staticmethod
    def _restore(locked: Any, link: dict, previous: Control | None, revision: int) -> None:
        """Put the previous control back under the same lock. Not an edit:
        the revision returns to what it was."""
        try:
            if previous is None:
                link.pop(CONTROL_KEY, None)
            else:
                write_control(link, previous)
            meta = locked.data.setdefault("meta", {})
            meta["revision"] = revision
            locked.data.pop("topology", None)
            locked.save(bump_revision=False)
        except Exception:  # noqa: BLE001 - reported; it must not mask the failure
            _logger.exception("link control: could not restore the settings of link %s", link.get("id"))

    def _enforce(self, target: Target, desired: Control, carrier_before: bool) -> tuple[dict[str, Any], list[str]]:
        """Bring a running node's interface to ``desired``, then read it back.

        Returns the observation and what could not be read. Runs in a worker
        while the caller holds the per-interface mutex. The node mutex is taken
        here, in that order, so a concurrent start, stop or reconcile pass
        cannot interleave with these host commands. Should the shaping fail
        after the carrier was dropped, the carrier is put back as well.
        """
        runtime_service = self.runtime
        lab_id, node_id, index = target.lab_id, target.node_id, target.interface_index
        with runtime_mutex.acquire_node_sync(lab_id, node_id):
            runtime = runtime_service._runtime_record(lab_id, node_id)
            if runtime is None:
                raise LinkRuntimeError(
                    409, "busy", "The node stopped while the request ran; retry when it is running or stopped.",
                )
            if self._attachment(target) is None:
                raise LinkRuntimeError(
                    500, "failed",
                    "The node's attachment for this interface disappeared; reopen the lab or restart the node.",
                )

            def carrier(up: bool) -> None:
                ok, why = runtime_service.set_qemu_nic_link(lab_id, node_id, index, up=up)
                if not ok:
                    raise LinkRuntimeError(
                        500, "failed",
                        f"QEMU did not accept the carrier change for interface {index}: {_truncate(why)}",
                    )

            # Down: drop the carrier before touching the shaping. Up: shape
            # first, so traffic meets its impairment as soon as it flows.
            flipped = False
            try:
                if not desired.up:
                    carrier(False)
                    flipped = True
                shaped = shape_tap(runtime_service, runtime, lab_id, node_id, index, desired, force=True)
                if shaped["error"]:
                    raise LinkRuntimeError(
                        500, "failed",
                        f"The host did not accept the shaping for interface {index}: {shaped['error']}",
                    )
            except Exception:
                if flipped:
                    try:
                        carrier(carrier_before)
                    except Exception:  # noqa: BLE001 - the first failure is the one to report
                        _logger.warning(
                            "link control: could not restore the carrier of node %s interface %s",
                            node_id, index,
                        )
                raise
            if desired.up:
                carrier(True)
            # The helper read the qdisc back after setting it: that is the
            # observation, so the host is not asked once more.
            return self._observe(target, "running", shaped["observed"])

    async def _announce(self, target: Target, report: dict[str, Any], actor: str | None) -> None:
        before = report["previous"] or Control().as_dict()
        await audit_service.record(
            "link.control",
            actor=actor,
            **audit_service.link_context(
                target.data, target.link, "/" + target.lab_path,
                detail={
                    "interface_index": target.interface_index,
                    "node_type": (target.node or {}).get("type"),
                    "changes": audit_service.field_changes(before, report["desired"]),
                    "outcome": report["outcome"],
                    "verification": report["verification"],
                },
            ),
        )
        payload = _links._link_with_state(target.link)
        payload["control"] = dict(target.link.get(CONTROL_KEY) or {})
        await ws_hub.publish(target.lab_path, "link_updated", {"link": payload, "revision": report["revision"]})


lab_link_runtime = LabLinkRuntimeService()


__all__ = [
    "CONTROL_KEY",
    "Control",
    "ControlRecordError",
    "InvalidSettings",
    "LabLinkRuntimeService",
    "LinkRuntimeError",
    "Target",
    "clear_stale_shaping",
    "converge_at_start",
    "control_for",
    "expected_bridge",
    "held_down_interfaces",
    "interface_tap",
    "lab_link_runtime",
    "link_endpoints",
    "read_control",
    "saved_control",
    "shape_tap",
]
