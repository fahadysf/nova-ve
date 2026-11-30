# Copyright (c) 2026 Fahad Yousuf <fahadysf@gmail.com>
# SPDX-License-Identifier: Apache-2.0

"""Per-resource link service for v2 lab.json mutations.

Implements US-063 (per-resource link CRUD with idempotent POST + bulk-PUT
layout) and US-064 (implicit-bridge state machine). All mutations acquire the
per-lab flock, persist via :class:`LabService`, recompute the MAC registry,
and publish WebSocket events.
"""

from __future__ import annotations

import copy
import logging
from collections import OrderedDict
from dataclasses import dataclass
from typing import Any, Dict, List, Optional, Tuple

from contextlib import AsyncExitStack, nullcontext

from app.config import get_settings
from app.schemas.lab_operations import LAB_IDENTITY_MESSAGE, lab_identity_matches
from app.services import host_net
from app.services.async_utils import notify_after_mutation, run_mutation
from app.services.cloud_inventory_service import nat_cloud_ipam_lock
from app.services.lab_lock import lab_lock, lab_lock_async
from app.services.lab_service import (
    LabService,
    _normalize_relative_lab_path,
    allocate_link_id,
    allocate_network_id,
    keep_high_water_marks,
    keep_written_revision,
)
from app.services.link_utils import _endpoint_key, _link_pair_key  # noqa: F401 — re-exported
from app.services.runtime_mutex import RuntimeMutexContention, runtime_mutex
from app.services.shared_network_service import bridge_identity, find_owner, is_member, member_key
from app.services.ws_hub import ws_hub


_logger = logging.getLogger("nova-ve.link_service")


_IDEMPOTENCY_CACHE_MAX = 1024


class DuplicateLinkError(Exception):
    """Raised when a link with the same canonical port pair already exists."""

    def __init__(self, existing_link: dict) -> None:
        super().__init__("link already exists")
        self.existing_link = existing_link


class LinkRetryConflict(Exception):
    """A used retry key cannot be applied to another link operation."""


class LabIdentityChanged(Exception):
    """The lab at the path is not the one the caller expects."""

    def __init__(self) -> None:
        super().__init__(LAB_IDENTITY_MESSAGE)


def _require_lab_id(data: Optional[dict], expected_lab_id: Optional[str]) -> None:
    if not lab_identity_matches(data, expected_lab_id):
        raise LabIdentityChanged


@dataclass(frozen=True)
class _LinkReceipt:
    lab_id: str
    design: tuple
    link_ids: frozenset[str]
    link: dict
    network: dict | None


class InterfaceAlreadyAttachedError(Exception):
    """Raised when a node interface is already wired by another link.

    A single ``(node_id, interface_index)`` may participate in at most one
    link, because the kernel can only attach one TAP/veth to one bridge at a
    time. Allowing two declared links from the same iface produced the
    orphan-implicit-bridge corruption observed in alpine-docker-demo
    (lnk_009 vs lnk_012). Callers should delete the existing link first if
    the intent is to redirect the iface to a different peer.
    """

    def __init__(self, existing_link: dict, node_id: int, interface_index: int) -> None:
        super().__init__(
            f"node {node_id} interface {interface_index} is already attached "
            f"by link {existing_link.get('id')!r}"
        )
        self.existing_link = existing_link
        self.node_id = node_id
        self.interface_index = interface_index


class LinkContentionError(Exception):
    """US-303 codex iter1 MEDIUM: raised when the per-(lab, node, iface)
    runtime mutex cannot be acquired within the bounded contention
    window (default 2.0s). The router translates this to HTTP 409.
    """

    def __init__(self, contention: RuntimeMutexContention) -> None:
        self.contention = contention
        super().__init__(str(contention))



class ManagementInterfaceReservedError(Exception):
    """Raised when a link targets an interface index reserved for OOB mgmt."""

    def __init__(self, node_id: int, interface_index: int) -> None:
        super().__init__(
            f"Interface {interface_index} is reserved for out-of-band management (mgmt)"
        )
        self.node_id = node_id
        self.interface_index = interface_index

def _refcount(lab_data: dict, network_id: int) -> int:
    """Count link endpoints referencing ``network_id``."""
    return sum(
        1
        for link in lab_data.get("links", []) or []
        for ep in (link.get("from"), link.get("to"))
        if isinstance(ep, dict) and int(ep.get("network_id", 0) or 0) == int(network_id)
    )


def _link_references_endpoint(
    lab_data: dict, node_id: int, interface_index: int, network_id: int
) -> bool:
    """True iff some link in lab.json wires ``(node_id, iface)`` to ``network_id``.

    Used to distinguish a genuine in-use conflict from an orphaned
    ``runtime.interface_attachments`` entry: if the runtime claims iface N
    is attached to network M but no link in lab.json references that
    pairing, the runtime is stale and can be auto-healed.
    """
    target_node = int(node_id)
    target_iface = int(interface_index)
    target_net = int(network_id)
    for link in lab_data.get("links", []) or []:
        if not isinstance(link, dict):
            continue
        has_node_match = False
        has_network_match = False
        for endpoint in (link.get("from"), link.get("to")):
            if not isinstance(endpoint, dict):
                continue
            try:
                if "node_id" in endpoint:
                    if (
                        int(endpoint["node_id"]) == target_node
                        and int(endpoint.get("interface_index", 0)) == target_iface
                    ):
                        has_node_match = True
                elif "network_id" in endpoint:
                    if int(endpoint["network_id"]) == target_net:
                        has_network_match = True
            except (TypeError, ValueError):
                continue
        if has_node_match and has_network_match:
            return True
    return False


def _next_link_id(lab_data: dict) -> str:
    # #332: allocation records a high-water mark so ids are never reused.
    return allocate_link_id(lab_data)


def _next_network_id(lab_data: dict) -> int:
    # #332: allocation records a high-water mark so ids are never reused.
    return allocate_network_id(lab_data)


def _normalize_endpoint(raw: Any) -> dict:
    if not isinstance(raw, dict):
        raise ValueError("Endpoint must be an object with node_id or network_id")
    if "network_id" in raw:
        return {"network_id": int(raw["network_id"])}
    if "node_id" in raw:
        return {
            "node_id": int(raw["node_id"]),
            "interface_index": int(raw.get("interface_index", 0)),
        }
    raise ValueError("Endpoint must contain either node_id or network_id")


def _build_link(
    *,
    link_id: str,
    endpoint_a: dict,
    endpoint_b: dict,
    style_override: Optional[str] = None,
    label: str = "",
    color: str = "",
    width: str = "1",
    metrics: Optional[dict] = None,
) -> dict:
    return {
        "id": link_id,
        "from": endpoint_a,
        "to": endpoint_b,
        "style_override": style_override,
        "endpoint_positions": {},
        "label": label,
        "color": color,
        "width": width,
        "metrics": metrics or {
            "delay_ms": 0,
            "loss_pct": 0,
            "bandwidth_kbps": 0,
            "jitter_ms": 0,
        },
    }


def _build_implicit_network(network_id: int) -> dict:
    return {
        "id": network_id,
        "name": "",
        "type": "linux_bridge",
        "left": 0,
        "top": 0,
        "icon": "01-Cloud-Default.svg",
        "width": 0,
        "style": "Solid",
        "linkstyle": "Straight",
        "color": "",
        "label": "",
        "visibility": False,
        "implicit": True,
        "smart": -1,
        "config": {},
    }


def _serialize_link(link: dict) -> dict:
    out = {
        "id": link.get("id"),
        "from": link.get("from"),
        "to": link.get("to"),
        "style_override": link.get("style_override"),
        "endpoint_positions": link.get("endpoint_positions", {}),
        "label": link.get("label", ""),
        "color": link.get("color", ""),
        "width": link.get("width", "1"),
        "metrics": link.get("metrics", {}),
        # US-204b: generation token stamped at hot-attach time.
        "runtime": link.get("runtime", {"attach_generation": 0}),
    }
    control = _control_record(link)
    if control is not None:
        out["control"] = control
    return out


def _control_record(link: dict) -> dict | None:
    """The link's runtime control record (#473), when it is one the link
    runtime service wrote; ``None`` when there is none or it is unusable."""
    # Imported here: the link runtime module imports this one.
    from app.services.lab_link_runtime import CONTROL_KEY, ControlRecordError, read_control

    try:
        control = read_control(link)
    except ControlRecordError:
        return None
    if control is None:
        return None
    updated_at = link[CONTROL_KEY].get("updated_at")
    return {**control.as_dict(), "updated_at": updated_at if isinstance(updated_at, str) else None}


def _link_with_state(link: dict) -> dict:
    out = _serialize_link(link)
    out["state"] = "configured"
    return out


def _recompute_mac_registry(lab_id: str, lab_data: dict) -> None:
    try:
        from app.services.mac_registry import mac_registry  # noqa: WPS433

        mac_registry.recompute_for_lab(lab_id, lab_data)
    except ImportError:
        # MacRegistry not yet shipped — soft fail per cross-agent contract.
        return


def _runtime_mutex_lab_id(lab_data: Optional[dict], normalized: str) -> str:
    """Return the canonical mutex key for ``(lab, node, iface)`` ordering.

    Codex critic v2 HIGH #1: ``create_link`` and ``delete_link`` MUST agree on
    the same mutex key for any given lab — otherwise concurrent attach +
    detach on the same interface would acquire DIFFERENT mutex instances and
    race. We resolve to ``str(lab_data["id"] or normalized)`` to mirror the
    runtime service's own keying (``NodeRuntimeService._runtime_record`` keys
    by ``lab_id`` which is the JSON ``id`` field — see
    ``_attach_docker_interface_locked``'s
    ``runtime_mutex.is_held(lab_id, ...)`` defensive assert). When ``lab_data``
    is None (e.g. before the lab.json has been read) we fall back to the
    path-derived ``normalized`` key — concurrent callers in this process all
    see the same path so the mutex still serializes correctly.
    """
    if isinstance(lab_data, dict):
        lab_id = lab_data.get("id")
        if lab_id is not None and lab_id != "":
            return str(lab_id)
    return str(normalized)



def _remove_implicit_bridge(lab_id: str, network: dict) -> None:
    """Best-effort removal of a garbage-collected implicit network's bridge.

    Runs after the JSON write, so a failure only leaves an empty bridge for
    a network that no longer exists (network ids are never reused, #332).
    Removing it also unplugs any IOL/Dynamips TAP still enslaved to it,
    since those runtimes have no hot-detach path. A bridge fingerprinted
    by another lab is never touched.
    """
    try:
        network_id = int(network.get("id"))
        runtime = network.get("runtime") or {}
        bridge = runtime.get("bridge_name") if isinstance(runtime, dict) else None
        if not bridge:
            bridge = host_net.bridge_name(*bridge_identity(lab_id, network_id, network))
        if not host_net.bridge_exists(bridge):
            return
        if host_net.bridge_fingerprint_check(bridge, lab_id, network_id) == "mismatch":
            return
        host_net.bridge_del(bridge)
    except host_net.HostNetEINVAL:
        pass  # already gone
    except Exception as exc:  # noqa: BLE001 — best-effort; the delete already committed
        _logger.warning(
            "delete_link: could not remove implicit bridge for network %s (%s)",
            network.get("id"),
            exc,
        )

class LinkService:
    """Stateful service handling links + implicit-bridge state machine."""

    def __init__(self) -> None:
        self._idempotency: OrderedDict[tuple[str, str, str], _LinkReceipt] = OrderedDict()

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    def list_links(self, lab_path: str) -> List[dict]:
        normalized = _normalize_relative_lab_path(lab_path)
        data = LabService.read_lab_json_static(normalized)
        return [_link_with_state(link) for link in data.get("links", []) or []]

    def refcount_for(self, lab_path: str, network_id: int) -> int:
        normalized = _normalize_relative_lab_path(lab_path)
        data = LabService.read_lab_json_static(normalized)
        return _refcount(data, int(network_id))


    @staticmethod
    def _assert_not_mgmt_interface(node: dict, interface_index: int) -> None:
        from app.services.node_runtime_service import NodeRuntimeService

        enabled, _pos, mgmt_idx = NodeRuntimeService._resolve_mgmt_nic_config(node)
        ethernet = int(node.get("ethernet", 0) or 0)
        if (
            enabled
            and mgmt_idx is not None
            and 0 <= mgmt_idx < ethernet
            and int(interface_index) == mgmt_idx
        ):
            raise ManagementInterfaceReservedError(int(node.get("id", 0)), int(interface_index))
    async def create_link(
        self,
        lab_path: str,
        from_endpoint: Any,
        to_endpoint: Any,
        *,
        style_override: Optional[str] = None,
        idempotency_key: Optional[str] = None,
        actor: str = "",
        expected_lab_id: Optional[str] = None,
        _lab_lock_held: bool = False,
    ) -> Tuple[dict, Optional[dict], bool]:
        """Create a link, applying the implicit-bridge state machine.

        Returns ``(link_payload, network_payload_or_none, replayed)``. When
        ``replayed`` is True the caller should respond 200 (not 201) and skip
        WebSocket publishing.

        ``_lab_lock_held`` (#208a): set True when the caller already holds
        ``lab_lock(normalized, labs_dir)`` so the inner ``_create_link_locked``
        skips its own re-acquisition (fcntl.flock would deadlock). This is
        used by paired-create which holds one outer lab_lock spanning
        snapshot + node-creation + multi-link creation + (rollback or
        success). Default False keeps the historical contract intact.

        ``expected_lab_id`` raises :class:`LabIdentityChanged`; it is checked
        again on the read made under the lab lock, before any replay or change.
        """
        normalized = _normalize_relative_lab_path(lab_path)

        endpoint_a = _normalize_endpoint(from_endpoint)
        endpoint_b = _normalize_endpoint(to_endpoint)

        labs_dir = get_settings().LABS_DIR
        ws_events: List[Tuple[str, dict]] = []

        # US-204b: acquire the per-(lab, node, iface) runtime mutex BEFORE
        # entering lab_lock so the hot-attach kernel sequence is serialized
        # against any concurrent create_link / delete_link on the same
        # interface. Unrelated (node, iface) pairs acquire distinct mutexes
        # and never block each other. We acquire one mutex per node-side
        # endpoint (network endpoints don't have a per-iface mutex) and
        # rely on a deterministic order to avoid deadlocks when both
        # endpoints are nodes.
        node_keys: List[Tuple[int, int]] = []
        for endpoint in (endpoint_a, endpoint_b):
            if "node_id" in endpoint:
                node_keys.append(
                    (int(endpoint["node_id"]), int(endpoint.get("interface_index", 0)))
                )
        # Sort so concurrent calls always acquire the locks in the same
        # global order (deadlock prevention).
        node_keys.sort()

        # Codex critic v2 HIGH #1: resolve the runtime mutex key the SAME
        # way ``delete_link`` does so concurrent attach + detach on the same
        # ``(node, iface)`` always serialize on the same mutex instance.
        # Reading lab.json outside lab_lock is safe because the mutex key
        # is process-local (``RuntimeMutexRegistry``) and the JSON ``id``
        # field is immutable for the lifetime of a lab. ``probe`` is None
        # when the lab does not yet exist on disk; the helper falls back to
        # ``normalized``.
        try:
            probe = LabService.read_lab_json_static(normalized)
        except Exception:  # pragma: no cover — lab.json may not exist yet
            probe = None
        _require_lab_id(probe, expected_lab_id)
        mutex_lab_id = _runtime_mutex_lab_id(probe, normalized)

        try:
            async with AsyncExitStack() as stack:
                for node_id, interface_index in node_keys:
                    await stack.enter_async_context(
                        runtime_mutex.acquire(mutex_lab_id, node_id, interface_index)
                    )
                return await self._create_link_locked(
                    normalized=normalized,
                    labs_dir=labs_dir,
                    endpoint_a=endpoint_a,
                    endpoint_b=endpoint_b,
                    style_override=style_override,
                    cache_key=(normalized, actor, idempotency_key) if idempotency_key else None,
                    ws_events=ws_events,
                    mutex_lab_id=mutex_lab_id,
                    expected_lab_id=expected_lab_id,
                    _lab_lock_held=_lab_lock_held,
                )
        except RuntimeMutexContention as exc:
            # US-303 codex iter1 MEDIUM: bounded-wait timeout → 409.
            raise LinkContentionError(exc) from exc

    async def _create_link_locked(
        self,
        *,
        normalized: str,
        labs_dir,
        endpoint_a: dict,
        endpoint_b: dict,
        style_override: Optional[str],
        cache_key: tuple[str, str, str] | None,
        ws_events: List[Tuple[str, dict]],
        mutex_lab_id: str,
        expected_lab_id: Optional[str] = None,
        _lab_lock_held: bool = False,
    ) -> Tuple[dict, Optional[dict], bool]:
        """Per-iface mutex(es) ARE held by the caller (US-204b). This
        helper does the lab_lock-bounded mutation + hot-attach work.

        ``_lab_lock_held`` (#208a): when True the caller already holds
        ``lab_lock(normalized, labs_dir)``; we skip re-acquisition (fcntl
        flock is not reentrant on Linux even within the same process).

        #331: the lock is awaited, not polled on the event loop, because a
        worker thread (a network patch, the lab-open reconcile) can hold it
        for seconds. Nothing between acquiring it and releasing it awaits.
        """
        link_payload: dict
        network_payload: Optional[dict] = None

        lab_lock_cm = (
            nullcontext() if _lab_lock_held else lab_lock_async(normalized, labs_dir, create_parent=False)
        )

        async with lab_lock_cm:
            data = LabService.read_lab_json_static(normalized)
            _require_lab_id(data, expected_lab_id)
            networks = data.setdefault("networks", {})
            links = data.setdefault("links", [])

            nodes = data.get("nodes", {}) or {}
            for ep in (endpoint_a, endpoint_b):
                if "node_id" in ep:
                    node_id = int(ep["node_id"])
                    iface_idx = int(ep.get("interface_index", 0))
                    node_obj = nodes.get(str(node_id))
                    if isinstance(node_obj, dict):
                        self._assert_not_mgmt_interface(node_obj, iface_idx)
            # Duplicate detection (US-102): treat {a,b} and {b,a} as equivalent.
            target_key = _link_pair_key(endpoint_a, endpoint_b)
            design = (target_key, style_override)
            if cache_key is not None:
                receipt = self._idempotency.get(cache_key)
                if receipt is not None:
                    if receipt.design != design:
                        raise LinkRetryConflict("The idempotency key was already used for different wiring.")
                    if receipt.lab_id != str(data.get("id")) or not receipt.link_ids.issubset(
                        str(link.get("id")) for link in links
                    ):
                        raise LinkRetryConflict("The link from the previous request no longer exists.")
                    self._idempotency.move_to_end(cache_key)
                    return receipt.link, receipt.network, True
            # Set of (node_id, iface) pairs we are about to wire. The kernel
            # only supports one bridge attachment per iface, so a second
            # declared link from the same iface produces orphan-bridge
            # corruption — see ``InterfaceAlreadyAttachedError``.
            new_iface_keys = {
                (int(ep["node_id"]), int(ep.get("interface_index", 0)))
                for ep in (endpoint_a, endpoint_b)
                if "node_id" in ep
            }
            for existing in links:
                ex_from = existing.get("from")
                ex_to = existing.get("to")
                if isinstance(ex_from, dict) and isinstance(ex_to, dict):
                    try:
                        ex_key = _link_pair_key(
                            _normalize_endpoint(ex_from),
                            _normalize_endpoint(ex_to),
                        )
                    except (ValueError, TypeError):
                        continue
                    if ex_key == target_key:
                        raise DuplicateLinkError(_link_with_state(existing))
                    for endpoint in (ex_from, ex_to):
                        if not isinstance(endpoint, dict) or "node_id" not in endpoint:
                            continue
                        try:
                            ex_iface_key = (
                                int(endpoint["node_id"]),
                                int(endpoint.get("interface_index", 0)),
                            )
                        except (TypeError, ValueError):
                            continue
                        if ex_iface_key in new_iface_keys:
                            raise InterfaceAlreadyAttachedError(
                                _link_with_state(existing),
                                ex_iface_key[0],
                                ex_iface_key[1],
                            )

            # Snapshot pre-write state so we can roll back lab.json if
            # post-write hot-attach (US-204) fails. ``read_lab_json_static``
            # synthesises ``topology`` from links[]; we strip that derived
            # field before deep-copying so the rollback write does not
            # regenerate links[] from a stale shim.
            original_snapshot = copy.deepcopy(data)
            original_snapshot.pop("topology", None)
            # ``implicit_bridge_to_provision`` is the (network_id, bridge_name|None)
            # for an implicit network synthesised by this call. ``bridge_name``
            # is None at this stage; the helper resolves it lazily so labs
            # without a per-host instance_id (typical for unit tests that
            # never start a node) do not pre-emptively blow up here.
            implicit_bridge_to_provision: Optional[Tuple[int, Optional[str]]] = None
            concrete_links_to_attach: List[dict] = []
            created_revision: Optional[int] = None

            link_payload: dict
            network_payload: Optional[dict] = None
            promoted_network: Optional[dict] = None

            both_nodes = "node_id" in endpoint_a and "node_id" in endpoint_b

            if both_nodes:
                # Implicit-bridge create branch.
                net_id = _next_network_id(data)
                implicit_net = _build_implicit_network(net_id)
                networks[str(net_id)] = implicit_net

                first_id = _next_link_id(data)
                first_link = _build_link(
                    link_id=first_id,
                    endpoint_a=dict(endpoint_a),
                    endpoint_b={"network_id": net_id},
                    style_override=style_override,
                )
                links.append(first_link)

                second_id = _next_link_id(data)
                second_link = _build_link(
                    link_id=second_id,
                    endpoint_a=dict(endpoint_b),
                    endpoint_b={"network_id": net_id},
                    style_override=style_override,
                )
                links.append(second_link)

                # Strip transient legacy fields before persisting so that
                # write_lab_json_static does not regenerate links[] from the
                # synthesized topology[] shim added by read_lab_json_static.
                data.pop("topology", None)
                created_revision = LabService.write_lab_json_static(normalized, data)
                _recompute_mac_registry(normalized, data)

                link_payload = _link_with_state(first_link)
                network_payload = dict(implicit_net)
                ws_events.append(("network_created", {"network": dict(implicit_net)}))
                ws_events.append(("link_created", {"link": _link_with_state(first_link)}))
                ws_events.append(("link_created", {"link": _link_with_state(second_link)}))

                # US-204: each concrete node↔network link is processed
                # independently for hot-attach. The implicit network's
                # bridge must be provisioned exactly once before either
                # attach call (Codex critic v4 new defect #3). The bridge
                # name is resolved lazily in ``_hot_attach_running_endpoints``
                # so labs without a per-host ``instance_id`` (e.g. unit
                # tests that never start a node) do not blow up on the
                # ``host_net.bridge_name`` call.
                implicit_bridge_to_provision = (int(net_id), None)
                concrete_links_to_attach.append(first_link)
                concrete_links_to_attach.append(second_link)

            else:
                # Mixed node/network or network/network attach.
                target_network_id: Optional[int] = None
                for endpoint in (endpoint_a, endpoint_b):
                    if "network_id" in endpoint:
                        target_network_id = int(endpoint["network_id"])
                        break

                if target_network_id is not None and str(target_network_id) not in networks:
                    raise KeyError(f"network {target_network_id} does not exist")

                new_id = _next_link_id(data)
                new_link = _build_link(
                    link_id=new_id,
                    endpoint_a=dict(endpoint_a),
                    endpoint_b=dict(endpoint_b),
                    style_override=style_override,
                )
                links.append(new_link)

                # Promotion check: implicit network now at refcount==3.
                if target_network_id is not None:
                    network_record = networks.get(str(target_network_id))
                    if (
                        isinstance(network_record, dict)
                        and network_record.get("implicit") is True
                        and _refcount(data, target_network_id) == 3
                    ):
                        network_record["implicit"] = False
                        network_record["visibility"] = True
                        if not network_record.get("name"):
                            network_record["name"] = f"bridge-{target_network_id}"
                        promoted_network = dict(network_record)

                # Strip the synthesized legacy topology shim so the writer
                # does not regenerate links[] from it.
                data.pop("topology", None)
                created_revision = LabService.write_lab_json_static(normalized, data)
                _recompute_mac_registry(normalized, data)

                link_payload = _link_with_state(new_link)
                if promoted_network is not None:
                    network_payload = promoted_network
                    ws_events.append(("network_promoted", {"network": promoted_network}))
                ws_events.append(("link_created", {"link": _link_with_state(new_link)}))

                # US-204: hot-attach single concrete link (only when the
                # node-ish endpoint is running). bridge_name resolution
                # uses the existing network's runtime.bridge_name when
                # present (US-202 / US-202b), falling back to the canonical
                # derived name.
                concrete_links_to_attach.append(new_link)

            # ----------------------------------------------------------
            # US-204 hot-attach pass — runs INSIDE the lab_lock so we can
            # roll back lab.json atomically on host-side failure.
            # ----------------------------------------------------------
            try:
                stamped = self._hot_attach_running_endpoints(
                    lab_path=normalized,
                    lab_data=data,
                    implicit_bridge=implicit_bridge_to_provision,
                    concrete_links=concrete_links_to_attach,
                )
            except Exception as exc:
                # Roll back lab.json — JSON file leads kernel state contract.
                # #248: restore the pre-operation snapshot (revision included)
                # — no phantom bump on a failed create.
                # #332: the ids allocated above stay allocated.
                keep_high_water_marks(original_snapshot, data)
                LabService.write_lab_json_static(normalized, original_snapshot, bump_revision=False)
                _recompute_mac_registry(normalized, original_snapshot)
                _logger.error(
                    "create_link: hot-attach failed (%s); rolled back lab.json",
                    exc,
                )
                raise

            # US-204b: persist the generation stamps written into ``data``
            # by the hot-attach pass. We re-write lab.json inside the same
            # lab_lock so the link's ``runtime.attach_generation`` and the
            # node interface's ``runtime.current_attach_generation`` land
            # atomically with the rest of this create_link mutation.
            if stamped:
                data.pop("topology", None)
                # #248: runtime-stamp refresh after the create's real write —
                # bookkeeping, don't bump again, nor undo the create's bump.
                keep_written_revision(data, created_revision)
                LabService.write_lab_json_static(normalized, data, bump_revision=False)
                # ``link_payload`` was built before the generation was
                # known; refresh it from the now-stamped link record so
                # the API response carries the canonical value.
                link_id = str(link_payload.get("id", "") or "")
                for link in data.get("links", []) or []:
                    if str(link.get("id", "")) == link_id:
                        link_payload = _link_with_state(link)
                        break

            # Issue #174 / #175 (M2): bulletproof reconcile after create.
            # The targeted attach in `_hot_attach_running_endpoints` is
            # generation-gated and can no-op silently on stale state;
            # converge runtime + kernel for every running QEMU node
            # against the JSON we just wrote. MUST run INSIDE lab_lock
            # so the post-write re-read sees the same JSON state that
            # was written under the lock and another writer cannot slip
            # a divergent state in between. The reconciler exception is
            # swallowed so a reconcile failure cannot corrupt the
            # otherwise-successful create_link op.
            try:
                from app.services.node_runtime_service import (  # noqa: WPS433
                    NodeRuntimeService,
                )

                rt_svc = NodeRuntimeService()
                data_after = LabService.read_lab_json_static(normalized)
                lab_id_after = str(data_after.get("id") or normalized)
                for raw_id, node_after in (data_after.get("nodes") or {}).items():
                    if not isinstance(node_after, dict):
                        continue
                    if str(node_after.get("type") or "").lower() != "qemu":
                        continue
                    rt_svc.reconcile_qemu_node_links(lab_id_after, data_after, node_after)
            except Exception:  # noqa: BLE001 — best-effort safety net
                _logger.exception(
                    "create_link: post-create reconcile failed (lab=%s)", normalized
                )

            if cache_key is not None:
                self._idempotency[cache_key] = _LinkReceipt(
                    str(data.get("id")), design,
                    frozenset(str(link["id"]) for link in concrete_links_to_attach),
                    link_payload, network_payload,
                )
                while len(self._idempotency) > _IDEMPOTENCY_CACHE_MAX:
                    self._idempotency.popitem(last=False)

        for event_type, payload in ws_events:
            await ws_hub.publish(normalized, event_type, payload)
        return link_payload, network_payload, False

    def _hot_attach_running_endpoints(
        self,
        *,
        lab_path: str,
        lab_data: dict,
        implicit_bridge: Optional[Tuple[int, Optional[str]]],
        concrete_links: List[dict],
    ) -> bool:
        """US-204: hot-attach Docker for every concrete node↔network link
        whose node endpoint is currently running.

        Symmetric with US-203's initial-attach path: both invoke the same
        per-iface attach helper (``_attach_docker_interface_initial``) so
        host-side iface naming is identical between first-NIC and Nth-NIC
        attachments — no special-case for the first NIC.

        ``implicit_bridge`` is set when ``create_link`` synthesises an
        implicit network from a node↔node request. The bridge for that
        network is provisioned exactly once before any hot-attach call (the
        plan's "implicit network's bridge is created via ``host_net.bridge_add``
        exactly once, before either attach call" requirement).

        Returns ``True`` if at least one link was hot-attached + stamped
        with a generation token, ``False`` otherwise (no running endpoints
        to mutate). The caller uses this to decide whether to re-persist
        lab.json with the generation stamps.

        On any failure, raises and the caller rolls back lab.json.
        """
        # Local import to avoid a module-load cycle (node_runtime_service →
        # link_service is fine, but link_service → node_runtime_service at
        # import time would create one if node_runtime_service ever imports
        # link_service back).
        from app.services.node_runtime_service import (  # noqa: WPS433 — local import
            NodeRuntimeError,
            NodeRuntimeQMPTimeout,
            NodeRuntimeService,
        )

        # Filter to links that need a hot-attach: node↔network endpoint pairs
        # where the node is currently running on this host. Network↔network
        # links and stopped nodes are no-ops at the runtime layer.
        runtime_service = NodeRuntimeService()
        lab_id = str(lab_data.get("id") or lab_path)
        nodes = lab_data.get("nodes") or {}

        # Pre-pass: identify candidate (node_id, interface_index, network_id, kind)
        # tuples whose node is currently running. We defer bridge_name
        # resolution (which requires a per-host instance_id) until we know
        # there is at least one candidate — labs that never start nodes
        # never trigger the instance_id read.
        pending: List[Tuple[int, int, int, str]] = []
        for link in concrete_links:
            node_endpoint = None
            network_endpoint = None
            for endpoint in (link.get("from"), link.get("to")):
                if not isinstance(endpoint, dict):
                    continue
                if "network_id" in endpoint:
                    network_endpoint = endpoint
                elif "node_id" in endpoint:
                    node_endpoint = endpoint
            if node_endpoint is None or network_endpoint is None:
                continue

            try:
                node_id = int(node_endpoint["node_id"])
                interface_index = int(node_endpoint.get("interface_index", 0))
                network_id = int(network_endpoint["network_id"])
            except (TypeError, ValueError):
                continue

            # Hot-attach is opt-in by liveness: skip nodes that are not
            # running (their initial attach will run when the user starts
            # the node). The runtime registry is the single source of truth.
            runtime = runtime_service._runtime_record(lab_id, node_id)
            node = nodes.get(str(node_id)) or nodes.get(node_id) or {}
            if node.get("type") == "docker" or (runtime and runtime.get("kind") == "docker"):
                state = runtime_service.docker_network_state(
                    lab_id, node_id, runtime.get("container_name") if runtime else None,
                )
                if state and state["network_mode"] != "none":
                    raise NodeRuntimeError(runtime_service.legacy_docker_message(node, state))
                if state and runtime is None:
                    raise NodeRuntimeError(
                        f"A running Docker container matches node {node.get('name') or node_id} "
                        "but has no runtime record. Verify its ownership and restart the node before linking."
                    )
                if runtime and state is None:
                    raise NodeRuntimeError(
                        "Could not verify Docker networking; retry before linking."
                    )
                if runtime and runtime.get("pid") and state and runtime["pid"] != state["pid"]:
                    raise NodeRuntimeError(
                        f"Docker node {node.get('name') or node_id} changed process; stop and restart it before linking."
                    )
            if runtime is None:
                continue
            kind = str(runtime.get("kind") or "")
            if kind in ("iol", "dynamips"):
                # Process runtimes cannot add a NIC while running, but an
                # interface wired at boot keeps its TAP after its link is
                # deleted (it is only unplugged), so it can be re-plugged.
                # An interface with no TAP waits for the next start.
                tap_present, _master, _up = host_net.link_state(
                    host_net.tap_name(lab_id, node_id, interface_index)
                )
                if not tap_present:
                    continue
            elif kind not in ("docker", "qemu"):
                # Other runtime kinds (vpcs) have no hot-add path yet —
                # initial-attach at start time covers them.
                continue

            pending.append((node_id, interface_index, network_id, kind))

        if not pending:
            return False

        # Resolve the implicit network's bridge name lazily — only now do we
        # know there is at least one running endpoint that needs the kernel
        # object.
        resolved_implicit_bridge: Optional[Tuple[int, str]] = None
        if implicit_bridge is not None:
            implicit_net_id, implicit_name = implicit_bridge
            if implicit_name is None:
                implicit_name = host_net.bridge_name(lab_id, int(implicit_net_id))
            resolved_implicit_bridge = (int(implicit_net_id), implicit_name)

        # Now resolve a bridge name for every pending target.
        attach_targets: List[Tuple[int, int, int, str, str]] = []
        for node_id, interface_index, network_id, kind in pending:
            bridge = self._resolve_bridge_name(
                lab_id=lab_id,
                network_id=network_id,
                networks=lab_data.get("networks") or {},
                implicit_bridge=resolved_implicit_bridge,
            )
            attach_targets.append(
                (node_id, interface_index, network_id, bridge, kind)
            )

        # Provision missing host bridges before any attach call.
        # 1. Implicit network's bridge (Codex critic v4 new defect #3) — created
        #    exactly once per ``create_link`` call.
        # 2. Self-heal for explicit networks: labs loaded from static JSON or
        #    labs whose bridges were lost (host reboot, manual cleanup) never
        #    went through ``create_network`` so their bridges are absent. Mirror
        #    the implicit-bridge auto-provision so a link create succeeds
        #    end-to-end. The lab-open ``ensure_lab_bridges`` reconciliation is
        #    the primary path; this is the belt-and-suspenders for any lab
        #    where reconciliation hasn't run yet (e.g. direct API call).
        # Idempotent: pre-existing bridges are no-ops. We track every bridge
        # *we* provisioned so a downstream attach failure rolls them back.
        provisioned_bridges: List[str] = []
        implicit_net_id_value: Optional[int] = None
        if resolved_implicit_bridge is not None:
            implicit_net_id_value, bridge_name = resolved_implicit_bridge
            if any(target[2] == implicit_net_id_value for target in attach_targets):
                if not host_net.bridge_exists(bridge_name):
                    host_net.bridge_add(bridge_name)
                    provisioned_bridges.append(bridge_name)
                    # Claim it so delete_link's cleanup can tell it apart
                    # from another lab's bridge with a colliding name.
                    try:
                        host_net.bridge_fingerprint_write(
                            bridge_name, str(lab_id), int(implicit_net_id_value)
                        )
                    except (host_net.HostNetError, OSError):
                        pass
        seen_explicit_bridges: set = set()
        for _node_id, _iface, network_id, bridge, _kind in attach_targets:
            if network_id == implicit_net_id_value:
                continue  # already handled above
            if bridge in seen_explicit_bridges:
                continue
            seen_explicit_bridges.add(bridge)
            # Bridge-Cloud: host-owned bridge.  NEVER auto-provision.  If
            # missing here, provisioning hasn't run on the host yet —
            # surface a typed error so the operator runs the install
            # script instead of nova-ve silently calling bridge_add and
            # being refused by the helper's regex.
            net_record = (lab_data.get("networks") or {}).get(str(network_id)) or {}
            net_runtime = net_record.get("runtime") or {}
            if net_runtime.get("driver") == "bridge_cloud":
                if not host_net.bridge_exists(bridge):
                    raise host_net.HostNetError(
                        f"host bridge {bridge!r} missing — run "
                        "deploy/scripts/provision-ubuntu-2604.sh before "
                        "attaching nodes to this network."
                    )
                continue
            if not host_net.bridge_exists(bridge):
                # #319: never rebuild a joined bridge whose owner is gone, and
                # never roll back a bridge another lab may already be using.
                joined = is_member(net_record)
                if joined and find_owner(member_key(net_record)) is None:
                    raise host_net.HostNetError(
                        f"bridge {bridge!r} is missing and the lab that shares it no longer exists."
                    )
                try:
                    host_net.bridge_add(bridge)
                    created = True
                except host_net.HostNetEEXIST:
                    created = False  # a concurrent reconcile got there first
                if created and not (
                    joined
                    or net_record.get("shared") is True
                    or net_record.get("type") == "nat_cloud"
                ):
                    provisioned_bridges.append(bridge)
                # Stamp ownership so future reconciliations recognise it. A
                # joined network (#319) recreates the bridge on behalf of the
                # lab that owns it.
                try:
                    host_net.bridge_fingerprint_write(
                        bridge, *bridge_identity(lab_id, network_id, net_record)
                    )
                except host_net.HostNetError:
                    pass

        # Auto-heal orphaned ``runtime.interface_attachments`` entries that
        # would otherwise block the attach with "interface_index=N already
        # attached to network M". An entry is orphaned when no link in
        # lab.json wires (node, iface, M) — a crash, partial rollback, or
        # out-of-band lab.json edit can leave runtime state ahead of the
        # JSON. The per-(lab, node, iface) mutex held by ``create_link``
        # also satisfies the precondition of ``_detach_*_interface_locked``.
        for node_id, interface_index, network_id, _bridge, kind in attach_targets:
            if kind not in ("docker", "qemu"):
                continue  # TAP-only runtimes keep no interface_attachments
            runtime_record = runtime_service._runtime_record(
                lab_id, node_id, include_stopped=True
            )
            if runtime_record is None:
                continue
            orphan_nets: List[int] = []
            for entry in runtime_record.get("interface_attachments") or []:
                try:
                    if int(entry.get("interface_index", -1)) != int(interface_index):
                        continue
                    existing_net = int(entry.get("network_id", -1))
                except (TypeError, ValueError):
                    continue
                if existing_net == int(network_id):
                    continue  # same-network re-attach: helper is idempotent
                if _link_references_endpoint(
                    lab_data, node_id, interface_index, existing_net
                ):
                    continue  # genuine in-use conflict; let the helper raise
                orphan_nets.append(existing_net)
            for orphan_net in orphan_nets:
                _logger.warning(
                    "create_link: auto-healing orphaned runtime attachment "
                    "lab=%s node=%s iface=%s stale_network=%s (no matching link in lab.json)",
                    lab_id, node_id, interface_index, orphan_net,
                )
                try:
                    if kind == "docker":
                        runtime_service._detach_docker_interface_locked(
                            lab_id, node_id, interface_index
                        )
                    else:
                        runtime_service._detach_qemu_interface_locked(
                            lab_id, node_id, interface_index
                        )
                except (NodeRuntimeError, host_net.HostNetError) as heal_exc:
                    # Best-effort: log and let the attach surface its own
                    # error if the detach didn't clear the stale state.
                    _logger.warning(
                        "create_link: orphan auto-heal detach failed "
                        "lab=%s node=%s iface=%s: %s",
                        lab_id, node_id, interface_index, heal_exc,
                    )

        # Attach each target. On the FIRST failure, sweep the bridges + every
        # already-attached interface so we leave no host-side leftover.
        # ``attached`` carries the kind so rollback can pick the matching
        # cleanup path (veth host-end for docker, TAP for qemu).
        attached: List[Tuple[int, int, str]] = []
        # Re-plugged IOL/Dynamips TAPs. They carry no attach generation, so
        # they are tracked apart from ``attached`` (which drives stamping).
        plugged_taps: List[str] = []
        bridges_to_raise: List[str] = []
        networks = lab_data.get("networks") or {}
        try:
            for node_id, interface_index, network_id, bridge, kind in attach_targets:
                if kind in ("iol", "dynamips"):
                    net_runtime = (networks.get(str(network_id)) or {}).get("runtime") or {}
                    tap = host_net.tap_name(lab_id, node_id, interface_index)
                    _present, previous_master, _up = host_net.link_state(tap)
                    if runtime_service.attach_tap_interface(
                        lab_id,
                        node_id,
                        interface_index,
                        bridge,
                        driver=net_runtime.get("driver"),
                    ):
                        # Roll back only what this call changed.
                        if previous_master != bridge:
                            plugged_taps.append(tap)
                        if bridge not in bridges_to_raise:
                            bridges_to_raise.append(bridge)
                    continue
                # US-204b: the per-(lab, node, iface) mutex is held by the
                # caller (``create_link``). Call the PRIVATE locked helper
                # directly to avoid double-acquiring the same mutex.
                if kind == "docker":
                    interface = NodeRuntimeService._lookup_interface(
                        nodes.get(str(node_id)) or {}, interface_index
                    )
                    attachment = runtime_service._attach_docker_interface_locked(
                        lab_id,
                        node_id,
                        network_id,
                        interface_index,
                        bridge_name=bridge,
                        planned_mac=(interface or {}).get("planned_mac"),
                    )
                else:
                    # US-303: QEMU hot-add via QMP. #331: the lab lock is held
                    # here, so the helper must not take it again to record the
                    # planned MAC (it is not reentrant); the caller does that.
                    attachment = runtime_service._attach_qemu_interface_locked(
                        lab_id,
                        node_id,
                        network_id,
                        interface_index,
                        bridge_name=bridge,
                        _lab_lock_held=True,
                    )
                attached.append((node_id, interface_index, kind))
                if bridge not in bridges_to_raise:
                    bridges_to_raise.append(bridge)

                # US-204b: stamp the link's ``runtime.attach_generation``
                # under lab_lock — atomic with the lab.json write so the
                # link record's generation is never out of sync with the
                # node interface's ``current_attach_generation`` written
                # by the runtime service.
                attach_generation = int(attachment.get("attach_generation", 0))
                self._stamp_link_attach_generation(
                    lab_data=lab_data,
                    node_id=node_id,
                    interface_index=interface_index,
                    network_id=network_id,
                    attach_generation=attach_generation,
                    planned_mac=attachment.get("planned_mac") if kind == "qemu" else None,
                )

                if kind == "qemu":
                    # Best-effort: a hot-added QEMU NIC starts at link=on
                    # by default, but if the boot-time NIC at this index
                    # was created with ``link=off`` (the unconnected
                    # branch in the boot path), set_link forces the
                    # guest-visible carrier to match the lab JSON. QMP
                    # errors here are non-fatal — the attach itself
                    # already succeeded and the next reconcile will
                    # correct any drift.
                    runtime_service.set_qemu_nic_link(
                        lab_id, node_id, interface_index, up=True
                    )
        except (NodeRuntimeError, NodeRuntimeQMPTimeout, host_net.HostNetError):
            # US-303 codex iter1 HIGH-1: NodeRuntimeQMPTimeout is a
            # subclass of NodeRuntimeError so the listing is technically
            # redundant, but we list it explicitly so multi-endpoint
            # rollback intent is grep-able. A raw transport timeout on
            # endpoint B MUST roll back endpoint A's successful attach.
            for tap in plugged_taps:
                try:
                    host_net.link_set_nomaster(tap)
                except host_net.HostNetError:
                    pass
            for node_id, interface_index, kind in attached:
                if kind == "docker":
                    host_end = host_net.veth_host_name(lab_id, node_id, interface_index)
                    host_net.try_link_del(host_end)
                    # Best-effort: drop the rolled-back attachment from the
                    # runtime record so subsequent reads stay consistent.
                    runtime = runtime_service._runtime_record(lab_id, node_id)
                    if runtime is not None:
                        attachments = [
                            a for a in (runtime.get("interface_attachments") or [])
                            if int(a.get("interface_index", -1)) != interface_index
                        ]
                        runtime["interface_attachments"] = attachments
                        host_ends = [
                            h for h in (runtime.get("veth_host_ends") or [])
                            if h != host_end
                        ]
                        runtime["veth_host_ends"] = host_ends
                        runtime_service._persist_runtime(runtime)
                elif kind == "qemu":
                    # US-303 inverse: attach_qemu_interface ran the full
                    # 6-step rollback for the FAILING target itself; for
                    # earlier successful targets we tear down the QMP
                    # device + netdev + TAP here. Best-effort throughout.
                    runtime = runtime_service._runtime_record(lab_id, node_id)
                    if runtime is None:
                        continue
                    socket_path = runtime.get("qmp_socket") or ""
                    netdev_id = f"net{interface_index}"
                    device_id = f"dev{interface_index}"
                    tap = host_net.tap_name(lab_id, node_id, interface_index)
                    if socket_path:
                        try:
                            runtime_service._qmp_command(
                                socket_path, "device_del", {"id": device_id}
                            )
                        except Exception:  # noqa: BLE001
                            pass
                        try:
                            runtime_service._qmp_command(
                                socket_path, "netdev_del", {"id": netdev_id}
                            )
                        except Exception:  # noqa: BLE001
                            pass
                    try:
                        host_net.link_set_nomaster(tap)
                    except Exception:  # noqa: BLE001
                        pass
                    host_net.try_link_del(tap)
                    attachments = [
                        a for a in (runtime.get("interface_attachments") or [])
                        if int(a.get("interface_index", -1)) != interface_index
                    ]
                    runtime["interface_attachments"] = attachments
                    tap_names = [
                        t for t in (runtime.get("tap_names") or []) if t != tap
                    ]
                    runtime["tap_names"] = tap_names
                    runtime_service._persist_runtime(runtime)
            for bridge_name in provisioned_bridges:
                try:
                    host_net.bridge_del(bridge_name)
                except host_net.HostNetError:
                    pass
            raise

        # Force every bridge that just had a port attached to UP. Linux
        # bridges with admin-down state hold their slave ports in
        # ``state disabled`` so packets do not forward — even though the
        # slaves themselves are up. Best-effort: failures here only mean
        # we will try again on the next link create or reconcile pass.
        for bridge_name in bridges_to_raise:
            try:
                host_net.link_up(bridge_name)
            except host_net.HostNetError as exc:
                _logger.warning(
                    "create_link: link_up(%s) failed (%s); will retry "
                    "on next attach or reconcile",
                    bridge_name,
                    exc,
                )

        return bool(attached)

    @staticmethod
    def _stamp_link_attach_generation(
        *,
        lab_data: dict,
        node_id: int,
        interface_index: int,
        network_id: int,
        attach_generation: int,
        planned_mac: Optional[str] = None,
    ) -> None:
        """US-204b: stamp ``Link.runtime.attach_generation`` on the link
        whose endpoints match ``(node_id, interface_index, network_id)``
        and bump
        ``node.interfaces[interface_index].runtime.current_attach_generation``
        on the matching node. Both writes happen under ``lab_lock`` and
        the lab.json is re-persisted by the caller.

        ``planned_mac`` (#331) is recorded on that interface when it has no
        MAC of its own. The caller holds the lab lock, so the attach helper
        cannot write it to lab.json itself.
        """
        for link in lab_data.get("links", []) or []:
            endpoints = (link.get("from"), link.get("to"))
            node_match = False
            network_match = False
            for endpoint in endpoints:
                if not isinstance(endpoint, dict):
                    continue
                if (
                    "node_id" in endpoint
                    and int(endpoint.get("node_id", -1)) == int(node_id)
                    and int(endpoint.get("interface_index", -1)) == int(interface_index)
                ):
                    node_match = True
                if (
                    "network_id" in endpoint
                    and int(endpoint.get("network_id", -1)) == int(network_id)
                ):
                    network_match = True
            if node_match and network_match:
                runtime_record = link.setdefault("runtime", {})
                runtime_record["attach_generation"] = int(attach_generation)
                break

        nodes = lab_data.get("nodes") or {}
        node_record = nodes.get(str(node_id))
        if isinstance(node_record, dict):
            interfaces = node_record.get("interfaces") or []
            for iface in interfaces:
                if not isinstance(iface, dict):
                    continue
                if int(iface.get("index", -1)) == int(interface_index):
                    iface_runtime = iface.setdefault("runtime", {})
                    iface_runtime["current_attach_generation"] = int(attach_generation)
                    if planned_mac and not iface.get("planned_mac"):
                        # Never replace a MAC the operator set.
                        iface["planned_mac"] = str(planned_mac)
                    break

    @staticmethod
    def _resolve_bridge_name(
        *,
        lab_id: str,
        network_id: int,
        networks: dict,
        implicit_bridge: Optional[Tuple[int, str]],
    ) -> str:
        """Return the host bridge name for a network referenced by a link.

        Resolution order:
          1. Implicit bridge tuple if it matches this network_id (newly
             synthesised network from a node↔node create_link call).
          2. ``networks[str(network_id)].runtime.bridge_name`` if present
             (US-202 / US-202b populated this on create / migrate).
          3. Canonical derived name via ``host_net.bridge_name``.
        """
        if implicit_bridge is not None and implicit_bridge[0] == network_id:
            return implicit_bridge[1]
        record = networks.get(str(network_id))
        if isinstance(record, dict):
            runtime_record = record.get("runtime") or {}
            bridge = runtime_record.get("bridge_name")
            if isinstance(bridge, str) and bridge:
                return bridge
        return host_net.bridge_name(*bridge_identity(lab_id, network_id, record))

    async def delete_link(
        self,
        lab_path: str,
        link_id: str,
        *,
        expected_lab_id: Optional[str] = None,
        _lab_lock_held: bool = False,
    ) -> Tuple[bool, Optional[dict]]:
        """Delete a link. Idempotent: missing link returns ``(True, None)``.

        ``_lab_lock_held`` (#208a/b): set True when the caller already holds
        ``lab_lock(normalized, labs_dir)`` so the inner lab_lock acquisition
        is skipped (fcntl flock is not reentrant on Linux). Used by
        paired-create's link-rollback compensation to undo previously-attached
        links inside the outer lab_lock window.

        Returns ``(already_deleted_or_succeeded, deleted_implicit_network)``.
        ``deleted_implicit_network`` is None unless an implicit network's
        refcount dropped to 0 and it was GC'd in the same step.

        US-205 / US-204b: mirror of ``create_link`` for hot-detach. We
        acquire the per-``(lab, node, iface)`` runtime mutex BEFORE entering
        ``lab_lock`` for every node-side endpoint of the link being deleted,
        then call :meth:`NodeRuntimeService._detach_docker_interface_locked`
        with the link's ``runtime.attach_generation`` as
        ``expected_generation`` so a stale rollback never tears down a fresh
        re-attach. The kernel-side veth removal runs OUTSIDE the lab_lock.

        ``expected_lab_id`` raises :class:`LabIdentityChanged` before the
        missing-link answer and before any detach, and is checked again under
        the lab lock that then covers both the IP release and the removal.
        """
        normalized = _normalize_relative_lab_path(lab_path)
        labs_dir = get_settings().LABS_DIR

        # US-205 / US-204b: probe for the link's node-side endpoints before
        # we take any lock so we know which mutex keys to acquire.  Reading
        # outside lab_lock is safe — the actual mutation happens under
        # lab_lock below.  Worst case: we acquire one extra mutex if the
        # link disappears between probe and lock.
        probe = LabService.read_lab_json_static(normalized)
        _require_lab_id(probe, expected_lab_id)
        target_link_probe: Optional[dict] = None
        for lnk in (probe.get("links", []) or []):
            if str(lnk.get("id")) == str(link_id):
                target_link_probe = lnk
                break
        if target_link_probe is None:
            return True, None

        node_keys: List[Tuple[int, int]] = []
        for ep in (target_link_probe.get("from"), target_link_probe.get("to")):
            if isinstance(ep, dict) and "node_id" in ep:
                try:
                    node_keys.append(
                        (int(ep["node_id"]), int(ep.get("interface_index", 0)))
                    )
                except (TypeError, ValueError):
                    continue
        # Deterministic acquisition order prevents deadlocks (symmetric
        # with create_link).
        node_keys.sort()

        # Codex critic v2 HIGH #1: unified mutex key — must match the helper
        # used by ``create_link`` so concurrent attach + detach on the same
        # ``(node, iface)`` always observe the same mutex instance.
        mutex_lab_id = _runtime_mutex_lab_id(probe, normalized)

        try:
            async with AsyncExitStack() as stack:
                for node_id, interface_index in node_keys:
                    await stack.enter_async_context(
                        runtime_mutex.acquire(mutex_lab_id, node_id, interface_index)
                    )
                return await self._delete_link_locked(
                    normalized=normalized,
                    labs_dir=labs_dir,
                    link_id=link_id,
                    mutex_lab_id=mutex_lab_id,
                    expected_lab_id=expected_lab_id,
                    _lab_lock_held=_lab_lock_held,
                )
        except RuntimeMutexContention as exc:
            # US-303 codex iter1 MEDIUM: bounded-wait timeout → 409.
            raise LinkContentionError(exc) from exc

    async def _delete_link_locked(
        self,
        *,
        normalized: str,
        labs_dir,
        link_id: str,
        mutex_lab_id: str,
        expected_lab_id: Optional[str] = None,
        _lab_lock_held: bool = False,
    ) -> Tuple[bool, Optional[dict]]:
        """Per-iface mutex(es) ARE held by the caller (US-205 / US-204b).

        Codex critic v2 HIGH #2 ordering: kernel-side detach runs FIRST
        (outside ``lab_lock``, inside the per-iface mutex). Only on
        successful detach do we (a) release the IP via
        ``network_service._release_ip``, (b) remove the link from
        ``lab.json``, (c) clear the runtime attachment record (the latter
        is performed inside ``_detach_docker_interface_locked`` itself on
        success). On detach failure we re-raise: lab.json + IPAM
        free-list + runtime attachments all stay intact so a retry is
        meaningful.

        Idempotency:
          * Missing link in lab.json -> ``(True, None)`` (no-op).
          * ``HostNetEINVAL`` from the helper is treated as success inside
            ``_detach_docker_interface_locked`` (host-end already gone,
            cleanup still proceeds).
          * Stopped node (no runtime record) -> skip detach, proceed with
            JSON cleanup.
        """
        ws_events: List[Tuple[str, dict]] = []
        deleted_implicit: Optional[dict] = None

        # ------------------------------------------------------------------
        # Phase 1 — probe lab.json (no mutation) to learn what to detach.
        # ------------------------------------------------------------------
        probe = LabService.read_lab_json_static(normalized)
        # No await separates this read from the detach calls below.
        _require_lab_id(probe, expected_lab_id)
        probe_links = probe.get("links", []) or []
        target_link: Optional[dict] = None
        for link in probe_links:
            if str(link.get("id")) == str(link_id):
                target_link = link
                break
        if target_link is None:
            # Idempotent: link already removed (or never existed).
            return True, None

        removed_runtime = target_link.get("runtime") or {}
        attach_generation = int(removed_runtime.get("attach_generation", 0))
        removed_ip: Optional[str] = removed_runtime.get("ip")  # type: ignore[assignment]

        node_eps: List[Tuple[int, int]] = []
        network_ep_ids: List[int] = []
        for ep in (target_link.get("from"), target_link.get("to")):
            if not isinstance(ep, dict):
                continue
            if "node_id" in ep:
                try:
                    node_eps.append(
                        (int(ep["node_id"]), int(ep.get("interface_index", 0)))
                    )
                except (TypeError, ValueError):
                    continue
            elif "network_id" in ep:
                try:
                    network_ep_ids.append(int(ep["network_id"]))
                except (TypeError, ValueError):
                    continue

        paired_net_id: Optional[int] = (
            network_ep_ids[0] if (node_eps and network_ep_ids) else None
        )

        # ------------------------------------------------------------------
        # Phase 2 — kernel-side hot-detach FIRST (Codex critic v2 HIGH #2).
        # If this raises, lab.json + IPAM + runtime attachments stay intact.
        # ``_detach_docker_interface_locked`` itself absorbs ``HostNetEINVAL``
        # (host-end already gone) and on success removes the attachment row.
        # ------------------------------------------------------------------
        if node_eps:
            from app.services.node_runtime_service import (  # noqa: WPS433
                NodeRuntimeError,
                NodeRuntimeQMPTimeout,
                NodeRuntimeService,
            )

            runtime_service = NodeRuntimeService()
            # US-304: collect (node_id, iface_idx, kind) so we can
            # tear down qemu + docker endpoints on the same link in
            # the right order. For multi-endpoint mixed-kind links,
            # surface the FIRST error and best-effort log the
            # secondary cleanup attempt — partial-failure detach is
            # better than no detach.
            primary_error: Exception | None = None
            for node_id, iface_idx in node_eps:
                runtime = runtime_service._runtime_record(
                    mutex_lab_id, node_id, include_stopped=True
                )
                if runtime is None:
                    # Stopped node — no kernel-side work; proceed to JSON
                    # cleanup so the link record disappears.
                    continue
                kind = str(runtime.get("kind") or "")
                if kind == "docker":
                    try:
                        runtime_service._detach_docker_interface_locked(
                            mutex_lab_id,
                            int(node_id),
                            int(iface_idx),
                            expected_generation=(
                                int(attach_generation) if attach_generation else None
                            ),
                        )
                    except RuntimeMutexContention as exc:
                        # Surface as 409 to the router (mirrors create_link).
                        raise LinkContentionError(exc) from exc
                    except (
                        NodeRuntimeError,
                        NodeRuntimeQMPTimeout,
                        host_net.HostNetError,
                    ) as exc:
                        if primary_error is None:
                            primary_error = exc
                        else:
                            _logger.exception(
                                "delete_link: secondary docker detach failed "
                                "(lab=%s node=%s iface=%s) — primary error already "
                                "raised: %s",
                                mutex_lab_id,
                                node_id,
                                iface_idx,
                                primary_error,
                            )
                elif kind == "qemu":
                    # Pin guest-visible carrier OFF before tearing the
                    # device down. The hot-detach path will remove the
                    # device entirely on the happy path, so this is
                    # mostly belt-and-suspenders for the forced-fallback
                    # branch (where ``netdev_del`` is skipped and the
                    # device lingers until guest reboot). Best-effort.
                    runtime_service.set_qemu_nic_link(
                        mutex_lab_id, int(node_id), int(iface_idx), up=False
                    )

                    # US-304: hot-detach via QMP. Mutex is held by the
                    # caller (delete_link) so we use the PRIVATE locked
                    # helper directly to avoid re-acquiring on the same
                    # thread.
                    #
                    # US-204b freshness contract (codex hotfix HIGH-1):
                    # pass ``expected_generation`` so a stale rollback
                    # cannot tear down a NEWER QEMU NIC on the same iface
                    # — QMP IDs reuse ``dev{iface}`` / ``net{iface}`` and
                    # without the gen check the docker-path safety net
                    # was silently bypassed on the qemu side.
                    try:
                        runtime_service._detach_qemu_interface_locked(
                            mutex_lab_id,
                            int(node_id),
                            int(iface_idx),
                            lab_path=normalized,
                            expected_generation=(
                                int(attach_generation) if attach_generation else None
                            ),
                        )
                    except RuntimeMutexContention as exc:
                        raise LinkContentionError(exc) from exc
                    except (
                        NodeRuntimeError,
                        NodeRuntimeQMPTimeout,
                        host_net.HostNetError,
                    ) as exc:
                        if primary_error is None:
                            primary_error = exc
                        else:
                            _logger.exception(
                                "delete_link: secondary qemu detach failed "
                                "(lab=%s node=%s iface=%s) — primary error already "
                                "raised: %s",
                                mutex_lab_id,
                                node_id,
                                iface_idx,
                                primary_error,
                            )
                elif kind in ("iol", "dynamips") and paired_net_id is not None:
                    # Process runtimes cannot drop a NIC while running; unplug
                    # the TAP from this link's bridge so the deleted link
                    # stops forwarding (the interface is left unconnected).
                    try:
                        bridge = self._resolve_bridge_name(
                            lab_id=mutex_lab_id,
                            network_id=int(paired_net_id),
                            networks=probe.get("networks") or {},
                            implicit_bridge=None,
                        )
                        runtime_service.detach_tap_interface(
                            mutex_lab_id, int(node_id), int(iface_idx), bridge
                        )
                    except (host_net.HostNetError, host_net.HostNetInstanceIdMissing, OSError) as exc:
                        if primary_error is None:
                            primary_error = exc
                        else:
                            _logger.exception(
                                "delete_link: secondary %s detach failed "
                                "(lab=%s node=%s iface=%s) — primary error already "
                                "raised: %s",
                                kind,
                                mutex_lab_id,
                                node_id,
                                iface_idx,
                                primary_error,
                            )
                # Any other runtime kind (vpcs) — no hot-detach path yet;
                # fall through to JSON cleanup.
            if primary_error is not None:
                raise primary_error

        def finish_delete():
            if expected_lab_id is None or _lab_lock_held:
                return release_and_remove(_lab_lock_held)
            releases_ip = paired_net_id is not None and isinstance(removed_ip, str) and bool(removed_ip)
            # One lock window, in IPAM-then-lab order, so another lab cannot
            # arrive at this path between the check, the release and the write.
            with nat_cloud_ipam_lock() if releases_ip else nullcontext():
                with lab_lock(normalized, labs_dir, create_parent=False):
                    _require_lab_id(LabService.read_lab_json_static(normalized), expected_lab_id)
                    return release_and_remove(True)

        def release_and_remove(lock_held: bool):
            nonlocal deleted_implicit
            # ------------------------------------------------------------------
            # Phase 3 — release the IP via ``network_service._release_ip`` (its
            # own ``lab_lock``). Codex critic v2 MEDIUM: the canonical helper
            # owns the sort + ipv4 validation; the inlined ``used.remove`` it
            # used to bypass is gone.
            # ------------------------------------------------------------------
            if (
                paired_net_id is not None
                and isinstance(removed_ip, str)
                and removed_ip
            ):
                from app.services.network_service import NetworkService  # noqa: WPS433

                # #208a/b architect-iter1: thread _lab_lock_held so paired-create
                # compensation (which holds the outer lab_lock) does not deadlock
                # on the inner per-lab fcntl flock when releasing IPAM-bearing
                # links. Default-path delete_link callers pass False here.
                # #331: the helper polls the subnet lock and the lab lock, so it
                # runs in a worker thread. Phase 4 takes the lab lock afterwards.
                NetworkService()._release_ip(
                    normalized,
                    int(paired_net_id),
                    removed_ip,
                    _lab_lock_held=lock_held,
                )

            # ------------------------------------------------------------------
            # Phase 4 — under ``lab_lock``: remove the link from lab.json + GC
            # implicit networks at refcount 0. We re-read the JSON inside the
            # lock because Phase 3 mutated it; the link record itself was not
            # changed by ``_release_ip`` so the original ``target_link`` is
            # still findable by id. Both phases run in one worker so
            # cancellation cannot leave an IP release without link cleanup.
            # ------------------------------------------------------------------
            delete_lab_lock_cm = (
                nullcontext() if lock_held else lab_lock(normalized, labs_dir, create_parent=False)
            )
            with delete_lab_lock_cm:
                data = LabService.read_lab_json_static(normalized)
                links = data.get("links", []) or []
                networks = data.get("networks", {}) or {}

                target_index = None
                for index, link in enumerate(links):
                    if str(link.get("id")) == str(link_id):
                        target_index = index
                        break
                if target_index is None:
                    # Another caller deleted the link between Phase 1 and now.
                    # Treat as idempotent success — kernel + IPAM cleanup
                    # already ran for our copy of the link record.
                    return True, None

                removed_link = links.pop(target_index)
                data["links"] = links

                referenced_network_ids: List[int] = []
                for endpoint in (removed_link.get("from"), removed_link.get("to")):
                    if isinstance(endpoint, dict) and "network_id" in endpoint:
                        referenced_network_ids.append(int(endpoint["network_id"]))

                # Cascade-delete orphaned implicit-bridge halves. An implicit
                # bridge is paired (refcount==2) by construction; promotion only
                # happens at refcount==3 (see ``_create_link_locked``). If
                # removing this link drops an implicit network's refcount to 1,
                # the surviving link is an orphan pointing at a now-dangling
                # bridge — drop it too and let the network GC below remove the
                # bridge in the same write. Kernel-side cleanup for the orphan
                # half lands via the post-delete reconcile pass (QEMU) or the
                # discovery loop (Docker).
                for net_id in list(referenced_network_ids):
                    network_record = networks.get(str(net_id))
                    if not isinstance(network_record, dict):
                        continue
                    if network_record.get("implicit") is not True:
                        continue
                    if _refcount(data, net_id) != 1:
                        continue
                    orphan_index: Optional[int] = None
                    orphan_link: Optional[dict] = None
                    for index, candidate in enumerate(data["links"]):
                        if not isinstance(candidate, dict):
                            continue
                        for ep in (candidate.get("from"), candidate.get("to")):
                            if (
                                isinstance(ep, dict)
                                and "network_id" in ep
                                and int(ep["network_id"]) == int(net_id)
                            ):
                                orphan_index = index
                                orphan_link = candidate
                                break
                        if orphan_link is not None:
                            break
                    if orphan_link is not None and orphan_index is not None:
                        data["links"].pop(orphan_index)
                        ws_events.append(
                            ("link_deleted", {"link_id": str(orphan_link.get("id"))})
                        )
                        _logger.info(
                            "delete_link: cascade-removed orphan implicit-bridge half "
                            "link=%s net=%s (primary=%s lab=%s)",
                            orphan_link.get("id"),
                            net_id,
                            link_id,
                            normalized,
                        )

                for net_id in referenced_network_ids:
                    network_record = networks.get(str(net_id))
                    if not isinstance(network_record, dict):
                        continue
                    if network_record.get("implicit") is True and _refcount(data, net_id) == 0:
                        networks.pop(str(net_id), None)
                        deleted_implicit = dict(network_record)
                        ws_events.append(("network_deleted", {"network": dict(network_record)}))

                data["networks"] = networks
                data.pop("topology", None)
                LabService.write_lab_json_static(normalized, data)
                _recompute_mac_registry(normalized, data)

                if deleted_implicit is not None:
                    _remove_implicit_bridge(
                        str(data.get("id") or normalized), deleted_implicit
                    )

                ws_events.append(("link_deleted", {"link_id": str(link_id)}))

                # Issue #174 / #175 (M2): bulletproof reconcile after delete.
                # The targeted detach in Phase 2 might have stale-gen no-op'd
                # or failed silently mid-flight; walk every running QEMU node
                # in the lab and converge runtime + kernel to the JSON we
                # just wrote. MUST run INSIDE lab_lock so the post-write
                # re-read sees the same JSON state that was written under
                # the lock and another writer cannot slip a divergent state
                # in between. The reconciler exception is swallowed so a
                # reconcile failure cannot corrupt the otherwise-successful
                # delete_link op.
                try:
                    from app.services.node_runtime_service import (  # noqa: WPS433
                        NodeRuntimeService,
                    )

                    rt_svc = NodeRuntimeService()
                    data_after = LabService.read_lab_json_static(normalized)
                    lab_id_after = str(data_after.get("id") or normalized)
                    for raw_id, node_after in (data_after.get("nodes") or {}).items():
                        if not isinstance(node_after, dict):
                            continue
                        if str(node_after.get("type") or "").lower() != "qemu":
                            continue
                        rt_svc.reconcile_qemu_node_links(lab_id_after, data_after, node_after)
                except Exception:  # noqa: BLE001 — best-effort safety net
                    _logger.exception(
                        "delete_link: post-delete reconcile failed (lab=%s link=%s)",
                        normalized,
                        link_id,
                    )
            return False, deleted_implicit

        result, cancelled = await run_mutation(finish_delete)

        async def publish_events():
            for event_type, payload in ws_events:
                await ws_hub.publish(normalized, event_type, payload)

        await notify_after_mutation(publish_events(), cancelled)
        return result

    async def patch_link(self, lab_path: str, link_id: str, patch: Dict[str, Any]) -> Optional[dict]:
        normalized = _normalize_relative_lab_path(lab_path)
        labs_dir = get_settings().LABS_DIR

        async with lab_lock_async(normalized, labs_dir, create_parent=False):
            data = LabService.read_lab_json_static(normalized)
            links = data.get("links", []) or []

            target = None
            for link in links:
                if str(link.get("id")) == str(link_id):
                    target = link
                    break
            if target is None:
                return None

            allowed = {"style_override", "endpoint_positions", "label", "color", "width", "metrics"}
            for field, value in patch.items():
                if field not in allowed:
                    continue
                target[field] = value

            data["links"] = links
            data.pop("topology", None)
            LabService.write_lab_json_static(normalized, data)
            _recompute_mac_registry(normalized, data)
            updated_payload = _link_with_state(target)

        await ws_hub.publish(normalized, "link_updated", {"link": updated_payload})
        return updated_payload


# Module-level singleton for routers and tests to share idempotency state.
link_service = LinkService()
