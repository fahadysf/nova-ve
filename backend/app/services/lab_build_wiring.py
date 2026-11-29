"""Assemble authored network and link records in a new lab's working copy."""

import ipaddress
from collections.abc import Callable
from typing import Annotated

from pydantic import BaseModel, ConfigDict, Field

from app.schemas.link import LinkEndpointPosition, LinkEndpointPositions, LinkMetrics, LinkStyleOverride
from app.schemas.network import NetworkConfig, NetworkCreate
from app.services.host_net import HostNetError
from app.services.lab_build_nodes import BuildPortPosition, Name, Ref, validate_build_macs
from app.services.lab_service import LabIdExhaustedError, allocate_link_id, allocate_network_id
from app.services.link_service import _build_implicit_network, _build_link
from app.services.link_utils import _link_pair_key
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
    model_config = ConfigDict(extra="forbid")

    node: Reference
    interface_index: int = Field(ge=0)


class BuildNetworkEndpoint(BaseModel):
    model_config = ConfigDict(extra="forbid")

    network: Ref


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


def _resolve_endpoint(endpoint, nodes: dict[str, int], networks: dict[str, int]) -> dict:
    if isinstance(endpoint, BuildNodeEndpoint):
        if endpoint.node not in nodes:
            raise ValueError(f"unknown node reference {endpoint.node!r}")
        return {"node_id": nodes[endpoint.node], "interface_index": endpoint.interface_index}
    if endpoint.network not in networks:
        raise ValueError(f"unknown network reference {endpoint.network!r}")
    return {"network_id": networks[endpoint.network]}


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
            if any(endpoint == link[side] for link in links for side in ("from", "to")):
                raise ValueError(f"{position}.interface_index: interface {index} is already connected")
        elif str(endpoint["network_id"]) not in networks:
            raise ValueError(f"{position}.network: unknown network")
    pair = _link_pair_key(endpoint_a, endpoint_b)
    if any(_link_pair_key(link["from"], link["to"]) == pair for link in links):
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
) -> tuple[dict[str, int], dict[str, list[str]]]:
    """Resolve references, validate inventory/ports, and assemble the stopped lab."""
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
                    endpoints.append(_resolve_endpoint(endpoint, node_refs, network_refs))
                except ValueError as exc:
                    raise ValueError(f"{side}: {exc}") from exc
            link_refs[spec.ref] = append_build_link(data, *endpoints, spec=spec)
        except (ValueError, LabIdExhaustedError) as exc:
            raise ValueError(f"links[{i}]: {exc}") from exc
    validate_build_macs(data)
    return network_refs, link_refs
