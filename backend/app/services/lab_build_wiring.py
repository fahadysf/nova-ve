"""Assemble authored network and link records in a new lab's working copy."""

import ipaddress
from collections.abc import Callable
from typing import Annotated

from pydantic import BaseModel, ConfigDict, Field, model_validator

from app.schemas.link import LinkEndpointPosition, LinkEndpointPositions, LinkMetrics, LinkStyleOverride
from app.schemas.network import NetworkConfig, NetworkCreate
from app.services.host_net import HostNetError
from app.services.lab_build_nodes import BuildPortPosition, Name, Ref, validate_build_macs
from app.services.lab_service import LabIdExhaustedError, allocate_link_id, allocate_network_id
from app.services.link_service import _build_implicit_network, _build_link
from app.services.link_utils import _endpoint_key, _link_pair_key
from app.services.network_service import NetworkServiceError, prepare_network_record
from app.services.shared_network_service import unshareable_reason

Reference = Annotated[str, Field(min_length=1, max_length=128, pattern=r"^\S+$")]


class BuildNetworkConfig(NetworkConfig):
    model_config = ConfigDict(extra="forbid")


class BuildNetwork(NetworkCreate):
    model_config = ConfigDict(extra="forbid")

    ref: Ref
    name: Name
    config: BuildNetworkConfig | None = None
    icon: str = Field(default="01-Cloud-Default.svg", max_length=255, pattern=r"^[^/\\\x00]*$")
    width: int = Field(default=0, ge=0)
    style: str = "Solid"
    linkstyle: str = "Straight"
    color: str = ""
    label: str = ""
    visibility: bool = True
    smart: int = -1
    shared: bool = False


class BuildNodeEndpoint(BaseModel):
    """A node port: ``node`` names a node added in the same batch, ``node_id`` one the lab already has."""

    model_config = ConfigDict(extra="forbid")

    node: Reference | None = None
    node_id: int | None = Field(default=None, ge=1)
    interface_index: int = Field(ge=0)

    @model_validator(mode="after")
    def one_target(self):
        if (self.node is None) == (self.node_id is None):
            raise ValueError("give exactly one of node (a reference in this batch) or node_id (an existing node)")
        return self


class BuildNetworkEndpoint(BaseModel):
    """A network by batch reference (``network``) or by the id of an existing one (``network_id``)."""

    model_config = ConfigDict(extra="forbid")

    network: Ref | None = None
    network_id: int | None = Field(default=None, ge=1)

    @model_validator(mode="after")
    def one_target(self):
        if (self.network is None) == (self.network_id is None):
            raise ValueError("give exactly one of network (a reference in this batch) or network_id (an existing network)")
        return self


class BuildEndpointPosition(LinkEndpointPosition):
    model_config = ConfigDict(extra="forbid")
    position: BuildPortPosition | None = None


class BuildEndpointPositions(LinkEndpointPositions):
    model_config = ConfigDict(extra="forbid")
    from_: BuildEndpointPosition | None = Field(default=None, alias="from")
    to: BuildEndpointPosition | None = None


class BuildLinkMetrics(LinkMetrics):
    model_config = ConfigDict(extra="forbid")
    delay_ms: int = Field(default=0, ge=0)
    loss_pct: int = Field(default=0, ge=0, le=100)
    bandwidth_kbps: int = Field(default=0, ge=0)
    jitter_ms: int = Field(default=0, ge=0)


class BuildLink(BaseModel):
    model_config = ConfigDict(extra="forbid")
    ref: Ref
    from_: BuildNodeEndpoint | BuildNetworkEndpoint = Field(alias="from")
    to: BuildNodeEndpoint | BuildNetworkEndpoint
    style_override: LinkStyleOverride = None
    endpoint_positions: BuildEndpointPositions = Field(default_factory=BuildEndpointPositions)
    label: str = ""
    color: str = ""
    width: str = "1"
    metrics: BuildLinkMetrics = Field(default_factory=BuildLinkMetrics)


def _same_endpoint(a: dict, b) -> bool:
    """Compare by endpoint identity, so a stored link written without ``interface_index`` counts."""
    try:
        return _endpoint_key(a) == _endpoint_key(b)
    except (KeyError, TypeError, ValueError):
        return False


def _ends(link) -> tuple:
    """The two endpoints of a stored link. A malformed record has none and occupies nothing."""
    return (link.get("from"), link.get("to")) if isinstance(link, dict) else (None, None)


def _same_pair(a: dict, b: dict, link) -> bool:
    """Whether ``link`` joins the same two endpoints as ``a`` and ``b``, in either order."""
    try:
        return _link_pair_key(a, b) == _link_pair_key(*_ends(link))
    except (KeyError, TypeError, ValueError):
        return False


def _resolve_endpoint(
    endpoint, nodes: dict[str, int], networks: dict[str, int], data: dict | None = None,
) -> dict:
    """Resolve a batch reference or an existing id to the stored endpoint shape."""
    if isinstance(endpoint, BuildNodeEndpoint):
        node_id = endpoint.node_id if endpoint.node_id is not None else nodes.get(endpoint.node)
        if node_id is None:
            raise ValueError(f"unknown node reference {endpoint.node!r}")
        if data is not None and str(node_id) not in data["nodes"]:
            raise ValueError(f"unknown node id {node_id}")
        return {"node_id": node_id, "interface_index": endpoint.interface_index}
    network_id = endpoint.network_id if endpoint.network_id is not None else networks.get(endpoint.network)
    if network_id is None:
        raise ValueError(f"unknown network reference {endpoint.network!r}")
    if data is not None and str(network_id) not in data["networks"]:
        raise ValueError(f"unknown network id {network_id}")
    return {"network_id": network_id}


def append_build_link(
    data: dict, endpoint_a: dict, endpoint_b: dict, spec: BuildLink | None = None,
) -> list[str]:
    """Add one logical connection, expanding node-to-node links to a hidden bridge."""
    if endpoint_a == endpoint_b:
        raise ValueError("a link must have two distinct endpoints")
    links = data.setdefault("links", [])
    networks = data.setdefault("networks", {})
    for position, endpoint in (("from", endpoint_a), ("to", endpoint_b)):
        if "node_id" in endpoint:
            node = data["nodes"].get(str(endpoint["node_id"]))
            index = endpoint["interface_index"]
            if not node or not 0 <= index < len(node.get("interfaces") or []):
                raise ValueError(f"{position}.interface_index: node has no interface {index}")
            if any(_same_endpoint(endpoint, end) for link in links for end in _ends(link)):
                raise ValueError(f"{position}.interface_index: interface {index} is already connected")
        elif str(endpoint["network_id"]) not in networks:
            raise ValueError(f"{position}.network: unknown network")
    if any(_same_pair(endpoint_a, endpoint_b, link) for link in links):
        raise ValueError("endpoints are already connected")

    attributes = {}
    positions = {}
    if spec is not None:
        attributes = spec.model_dump(include={"style_override", "label", "color", "width", "metrics"})
        positions = spec.endpoint_positions.model_dump(by_alias=True, exclude_none=True)
    if "node_id" in endpoint_a and "node_id" in endpoint_b:
        bridge_id = allocate_network_id(data)
        networks[str(bridge_id)] = _build_implicit_network(bridge_id)
        concrete = [
            (endpoint, {"network_id": bridge_id}, {"from": positions[side]} if side in positions else {})
            for endpoint, side in ((endpoint_a, "from"), (endpoint_b, "to"))
        ]
    else:
        concrete = [(endpoint_a, endpoint_b, positions)]

    result = []
    for source, target, anchors in concrete:
        link_id = allocate_link_id(data)
        link = _build_link(link_id=link_id, endpoint_a=source, endpoint_b=target, **attributes)
        link["endpoint_positions"] = anchors
        links.append(link)
        result.append(link_id)
    return result


def _check_pending_subnets(network: dict, existing: dict) -> None:
    """Disk inventory checks cannot see other DHCP bridges in this uncommitted lab."""
    config = network["config"]
    if network["type"] != "linux_bridge" or not config.get("dhcp") or config.get("shared_network_id"):
        return
    subnet = ipaddress.ip_network(config["cidr"])
    for other in existing.values():
        cfg = other.get("config", {})
        if (other["type"] == "nat_cloud" or cfg.get("dhcp")) and cfg.get("cidr"):
            if subnet.overlaps(ipaddress.ip_network(cfg["cidr"])):
                raise ValueError(f"config.cidr: {subnet} overlaps network {other['name']!r}")


def build_wiring(
    data: dict, networks: list[BuildNetwork], links: list[BuildLink], node_refs: dict[str, int],
    *, allow_unshared_clouds: bool = False, can_open: Callable[[str], bool] = lambda _: False,
    mac_check: Callable[[dict], None] | None = validate_build_macs,
) -> tuple[dict[str, int], dict[str, list[str]]]:
    """Resolve references, validate inventory/ports, and assemble the stopped lab.

    ``mac_check`` validates planned MACs on ``data`` once everything is wired.
    An editor of an existing lab passes its own check so only the links it adds
    can be found at fault; ``None`` skips the check.
    """
    network_refs = {}
    for i, spec in enumerate(networks):
        try:
            if spec.ref in network_refs:
                raise ValueError(f"duplicate network reference {spec.ref!r}")
            network, _ = prepare_network_record(
                data["id"], data, spec.model_dump(exclude_unset=True),
                allow_unshared_clouds=allow_unshared_clouds, can_open=can_open,
            )
            _check_pending_subnets(network, data["networks"])
            if spec.shared:
                reason = unshareable_reason(network)
                if reason:
                    raise ValueError(f"shared: {reason}")
                network["shared"] = True
            network.update(spec.model_dump(include={
                "icon", "width", "style", "linkstyle", "color", "label", "visibility", "smart",
            }))
            network_refs[spec.ref] = network["id"]
            data["networks"][str(network["id"])] = network
        except NetworkServiceError as exc:
            if exc.code >= 500:
                raise HostNetError("Network inventory unavailable during validation") from exc
            raise ValueError(f"networks[{i}]: {exc}") from exc
        except (ValueError, LabIdExhaustedError) as exc:
            raise ValueError(f"networks[{i}]: {exc}") from exc

    link_refs = {}
    for i, spec in enumerate(links):
        try:
            if spec.ref in link_refs:
                raise ValueError(f"duplicate link reference {spec.ref!r}")
            endpoints = []
            for side, endpoint in (("from", spec.from_), ("to", spec.to)):
                try:
                    endpoints.append(_resolve_endpoint(endpoint, node_refs, network_refs, data))
                except ValueError as exc:
                    raise ValueError(f"{side}: {exc}") from exc
            link_refs[spec.ref] = append_build_link(data, *endpoints, spec=spec)
        except (ValueError, LabIdExhaustedError) as exc:
            raise ValueError(f"links[{i}]: {exc}") from exc
    if mac_check is not None:
        mac_check(data)
    return network_refs, link_refs
