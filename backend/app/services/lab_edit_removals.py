"""Removals in an existing-lab edit batch (#438).

An edit batch is one write of the lab file and does nothing on the host, so it
may remove only what leaves nothing behind: a link whose nodes are stopped, a
node that has no disks, runtime record or placement, and a plain bridge network
the host holds no bridge for. Everything else is refused with the reason, and
stays with the granular routes that own the teardown.

Nothing is cascaded. Every link that goes is listed by id *and* endpoints, and
every node or network by id *and* name, so a batch can only remove what its
author reviewed. The one derived removal is a node-to-node link's hidden bridge
once both of its links are listed, and it is reported with the rest.

The checks that read runtime state are only meaningful while the lab's
membership lock is held: local starts hold it while they launch, and cluster
starts hold it while they reserve.
"""

import os

from pydantic import BaseModel, ConfigDict, Field, model_validator

from app.services import host_net
from app.services.lab_service import (
    _high_water_mark,
    _max_int_key,
    _max_link_number,
    _set_high_water,
)
from app.services.link_utils import _endpoint_key, _link_pair_key
from app.services.network_service import LINUX_BRIDGE_TYPE, managed_kind
from app.services.shared_network_service import is_member, members_of


class EditError(Exception):
    """A refusal with a stable reason. Raising it means nothing was written."""

    def __init__(self, status: int, reason: str, message: str, **extra) -> None:
        super().__init__(message)
        self.status = status
        self.reason = reason
        self.message = message
        self.extra = extra


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class RemovalEndpoint(_Strict):
    """One end of a link as the lab stores it: a node port or a network."""

    node_id: int | None = Field(default=None, ge=1)
    interface_index: int | None = Field(default=None, ge=0)
    network_id: int | None = Field(default=None, ge=1)

    @model_validator(mode="after")
    def one_target(self):
        if (self.node_id is None) == (self.network_id is None):
            raise ValueError("give exactly one of node_id or network_id")
        if (self.node_id is None) != (self.interface_index is None):
            raise ValueError("a node endpoint takes node_id and interface_index; a network takes neither index")
        return self

    def canonical(self) -> dict:
        return self.model_dump(exclude_none=True)


class RemoveLink(_Strict):
    link_id: str = Field(min_length=1, max_length=64)
    from_: RemovalEndpoint = Field(alias="from")
    to: RemovalEndpoint


class RemoveNode(_Strict):
    node_id: int = Field(ge=1)
    name: str = Field(max_length=255)


class RemoveNetwork(_Strict):
    network_id: int = Field(ge=1)
    name: str = Field(max_length=255)


class EditRemovals(_Strict):
    """What the batch removes, each entry naming what its author saw."""

    links: list[RemoveLink] = Field(default_factory=list)
    nodes: list[RemoveNode] = Field(default_factory=list)
    networks: list[RemoveNetwork] = Field(default_factory=list)

    def count(self) -> int:
        return len(self.links) + len(self.nodes) + len(self.networks)

    def node_ids(self) -> set[int]:
        """Every node the batch removes or unplugs."""
        ends = (end for link in self.links for end in (link.from_, link.to))
        return {node.node_id for node in self.nodes} | {end.node_id for end in ends if end.node_id is not None}


def _refuse(status: int, reason: str, path: str, message: str, **extra) -> EditError:
    return EditError(status, reason, f"{path}: {message}", path=path, **extra)


def _invalid(path: str, message: str) -> EditError:
    return _refuse(422, "invalid_edit", path, message)


def _unreadable() -> EditError:
    return EditError(422, "unreadable_lab", "The lab file has records that cannot be edited.")


def _canonical(endpoint) -> dict:
    """A stored endpoint in the one form requests and reports use."""
    try:
        key = _endpoint_key(endpoint)
    except (KeyError, TypeError, ValueError) as exc:
        raise _unreadable() from exc
    if key[0] == "network":
        return {"network_id": key[1]}
    return {"node_id": key[1], "interface_index": key[2]}


def _links_on(candidate: dict, kind: str, target: int) -> list[str]:
    """Ids of the links that still have an end on node or network ``target``."""
    found = []
    for link in candidate["links"]:
        if not isinstance(link, dict):
            raise _unreadable()
        if any(_canonical(link.get(side)).get(f"{kind}_id") == target for side in ("from", "to")):
            found.append(str(link.get("id")))
    return found


def _check_idle(live: dict, node_id: int, path: str) -> None:
    """Refuse a node the host runs, is starting, or still holds a runtime record for."""
    from app.routers import labs
    from app.services.cluster.service import cluster_service
    from app.services.node_runtime_service import NodeRuntimeError, NodeRuntimeService

    lab_id = str(live.get("id") or "").strip()
    name = ((live.get("nodes") or {}).get(str(node_id)) or {}).get("name", node_id)
    if cluster_service.is_starting(lab_id, node_id):
        raise _refuse(
            409, "operation_pending", path, f"node {name!r} ({node_id}) is starting. Retry when it finishes.",
            node_id=node_id,
        )
    if labs._node_is_running(live, node_id):
        raise _refuse(
            409, "node_running", path, f"node {name!r} ({node_id}) is running. Stop it first.", node_id=node_id,
        )
    try:
        record = NodeRuntimeService()._runtime_record(lab_id, node_id, include_stopped=True, require_valid=True)
    except NodeRuntimeError as exc:
        raise _refuse(409, "node_has_runtime_data", path, str(exc), node_id=node_id) from exc
    if record is not None:
        raise _refuse(
            409, "node_has_runtime_data", path,
            f"the host still holds a runtime record for node {name!r} ({node_id}). "
            "Stop it, or use the granular delete route.",
            node_id=node_id,
        )


def _check_never_materialised(live: dict, node_id: int, record: dict, path: str) -> None:
    """A node may go with the file write only when no host keeps anything of it."""
    from app.services.cluster.registry import cluster_registry
    from app.services.node_runtime_service import NodeRuntimeService

    _check_idle(live, node_id, path)
    lab_id = str(live.get("id") or "").strip()
    if (
        record.get("assigned_host_id")
        or cluster_registry.get(lab_id, node_id) is not None
        or os.path.lexists(NodeRuntimeService()._work_dir(lab_id, node_id))
    ):
        raise _refuse(
            409, "node_has_runtime_data", path,
            f"node {record.get('name', node_id)!r} ({node_id}) has disks or a host placement. "
            "Wipe or delete it with the granular node routes, which remove them.",
            node_id=node_id,
        )


def _check_no_host_network(live: dict, network_id: int, record: dict, path: str) -> None:
    """A network may go with the file write only when it is plain and on no host."""
    from app.services.cluster.registry import cluster_registry

    lab_id = str(live.get("id") or "").strip()
    config = record.get("config")
    if (
        str(record.get("type") or "") != LINUX_BRIDGE_TYPE
        or not isinstance(config, (dict, type(None)))
        or managed_kind(record) is not None
    ):
        raise _refuse(
            409, "removal_unsupported", path,
            f"network {network_id} is not a plain bridge; remove it with the granular network route.",
        )
    if record.get("shared") or is_member(record) or members_of(f"{lab_id}:{network_id}"):
        raise _refuse(
            409, "removal_unsupported", path,
            f"network {network_id} is shared between labs; remove it with the granular network route.",
        )
    runtime = record.get("runtime")
    recorded = runtime.get("bridge_name") if isinstance(runtime, dict) else None
    bridges = {host_net.bridge_name(lab_id, network_id), *([recorded] if isinstance(recorded, str) else [])}
    if cluster_registry.enabled or any(
        host_net.cluster_claim(bridge) is not None or host_net.bridge_exists(bridge) for bridge in bridges
    ):
        raise _refuse(
            409, "network_in_use_on_host", path,
            f"network {network_id} has, or on a cluster may have, a bridge on a host. "
            "Remove its links, then use the granular network route, which tears the bridge down.",
        )


def _keep_ids_retired(candidate: dict) -> None:
    """Record the ids in use before any is freed, so none is handed out again (#332)."""
    for field, current in (
        ("last_node_id", _max_int_key(candidate["nodes"])),
        ("last_network_id", _max_int_key(candidate["networks"])),
        ("last_link_id", _max_link_number(candidate)),
    ):
        if current > _high_water_mark(candidate, field):
            _set_high_water(candidate, field, current)


def _release_address(candidate: dict, link: dict, ends: list[dict], path: str) -> None:
    """Free the address a removed link holds, in this same write."""
    runtime = link.get("runtime")
    address = runtime.get("ip") if isinstance(runtime, dict) else None
    if not address:
        return
    for end in ends:
        network = candidate["networks"].get(str(end.get("network_id")))
        if not isinstance(network, dict):
            continue
        if is_member(network):
            raise _refuse(
                409, "removal_unsupported", path,
                "the link holds an address leased from another lab; use the granular link route.",
            )
        leases = network.get("runtime")
        used = leases.get("used_ips") if isinstance(leases, dict) else None
        if isinstance(used, list) and address in used:
            used.remove(address)


def _remove_links(removals: EditRemovals, candidate: dict, live: dict) -> list[dict]:
    removed, seen = [], set()
    for index, spec in enumerate(removals.links):
        path = f"remove.links[{index}]"
        if spec.link_id in seen:
            raise _invalid(path, f"link {spec.link_id!r} is removed twice")
        seen.add(spec.link_id)
        matches = [
            link for link in candidate["links"]
            if isinstance(link, dict) and str(link.get("id")) == spec.link_id
        ]
        if len(matches) != 1:
            raise _invalid(
                path,
                f"the lab has no link {spec.link_id!r}" if not matches
                else f"link id {spec.link_id!r} is not unique in this lab",
            )
        link = matches[0]
        ends = [_canonical(link.get("from")), _canonical(link.get("to"))]
        if _link_pair_key(spec.from_.canonical(), spec.to.canonical()) != _link_pair_key(*ends):
            raise _refuse(
                409, "identity_mismatch", path,
                f"link {spec.link_id!r} does not join the endpoints given; reload the lab and review it again.",
            )
        node_ids = [end["node_id"] for end in ends if "node_id" in end]
        if not node_ids:
            raise _refuse(
                409, "removal_unsupported", path,
                "a link between two networks is patched on the host; use the granular link route.",
            )
        for node_id in node_ids:
            _check_idle(live, node_id, path)
        _release_address(candidate, link, ends, path)
        candidate["links"].remove(link)
        removed.append({"id": spec.link_id, "from": ends[0], "to": ends[1]})
    return removed


def _named(candidate: dict, kind: str, target: int, name: str, path: str, seen: set) -> dict:
    """The record of node or network ``target``, only if it is still the one named."""
    if target in seen:
        raise _invalid(path, f"{kind} {target} is removed twice")
    seen.add(target)
    record = candidate[f"{kind}s"].get(str(target))
    if not isinstance(record, dict):
        raise _invalid(path, f"the lab has no {kind} {target}")
    if kind == "network" and record.get("implicit") is True:
        raise _invalid(path, "an implicit network goes with its links; list those under remove.links")
    if record.get("name") != name:
        raise _refuse(
            409, "identity_mismatch", path,
            f"{kind} {target} is not named {name!r}; reload the lab and review it again.",
        )
    return record


def _refuse_attached(candidate: dict, kind: str, target: int, path: str) -> None:
    attached = _links_on(candidate, kind, target)
    if attached:
        listed = ", ".join(attached[:8]) + (", …" if len(attached) > 8 else "")
        raise _invalid(path, f"{kind} {target} still has links ({listed}); list each under remove.links")


def remove(removals: EditRemovals, candidate: dict, live: dict) -> dict:
    """Take the listed objects out of ``candidate``. Runs before the batch adds anything.

    ``live`` is the lab as read, for the runtime checks. Returns the report that
    :func:`collect_implicit` completes.
    """
    removed = {"nodes": [], "networks": [], "links": []}
    if not removals.count():
        return removed
    if not isinstance(candidate.get("links"), list) or not all(
        isinstance(candidate.get(section), dict) for section in ("nodes", "networks")
    ):
        raise _unreadable()
    _keep_ids_retired(candidate)
    removed["links"] = _remove_links(removals, candidate, live)
    seen: set[int] = set()
    for index, spec in enumerate(removals.nodes):
        path = f"remove.nodes[{index}]"
        record = _named(candidate, "node", spec.node_id, spec.name, path, seen)
        _check_never_materialised(live, spec.node_id, record, path)
        _refuse_attached(candidate, "node", spec.node_id, path)
        del candidate["nodes"][str(spec.node_id)]
        removed["nodes"].append({"id": spec.node_id, "name": spec.name})
    seen = set()
    for index, spec in enumerate(removals.networks):
        path = f"remove.networks[{index}]"
        record = _named(candidate, "network", spec.network_id, spec.name, path, seen)
        _refuse_attached(candidate, "network", spec.network_id, path)
        _check_no_host_network(live, spec.network_id, record, path)
        del candidate["networks"][str(spec.network_id)]
        removed["networks"].append({"id": spec.network_id, "name": spec.name, "implicit": False})
    return removed


def collect_implicit(candidate: dict, live: dict, removed: dict) -> None:
    """Retire the hidden bridges the removed links leave empty. Runs after the additions.

    A hidden bridge may keep two or more links. One left with a single link is
    refused rather than cascaded: the author has to list that link too.
    """
    for index, link in enumerate(removed["links"]):
        for end in (link["from"], link["to"]):
            network_id = end.get("network_id")
            record = candidate["networks"].get(str(network_id))
            if not isinstance(record, dict) or record.get("implicit") is not True:
                continue
            path = f"remove.links[{index}]"
            attached = _links_on(candidate, "network", network_id)
            if len(attached) == 1:
                raise _invalid(
                    path,
                    f"this leaves {attached[0]} alone on the hidden bridge of a node-to-node link; "
                    "list it under remove.links too",
                )
            if not attached:
                _check_no_host_network(live, network_id, record, path)
                del candidate["networks"][str(network_id)]
                removed["networks"].append(
                    {"id": network_id, "name": str(record.get("name") or ""), "implicit": True}
                )
