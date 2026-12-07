import ipaddress
from typing import Annotated, Any, Dict, List, Literal, Optional
from uuid import UUID

from pydantic import BaseModel, BeforeValidator, Field, field_validator, model_validator

from app.schemas.port import PortPosition


ConsoleMode = Literal["telnet", "vnc", "rdp", "ssh", "http", "https"]
PrimaryConsoleMode = Literal["telnet", "vnc", "rdp", "ssh", "http", "https", "serial"]

# A blank scheme means no scheme: the template's naming applies.
InterfaceNamingScheme = Annotated[
    Optional[str], BeforeValidator(lambda value: (value.strip() or None) if isinstance(value, str) else value)
]

SUPPORTED_CONSOLE_MODES_BY_TYPE: dict[str, set[str]] = {
    "qemu": {"telnet", "vnc", "rdp", "ssh", "http", "https"},
    "docker": {"telnet", "vnc", "rdp", "ssh", "http", "https"},
    "iol": {"telnet"},
    "dynamips": {"telnet"},
}

RDP_SECURITY_MODES = frozenset({"any", "nla", "nla-ext", "tls", "rdp"})
MGMT_NIC_POSITIONS = frozenset({"last", "first", "manual"})
MGMT_MODES = frozenset({"dhcp_client", "dhcp_server", "static"})
MAX_PORT_FORWARDS_PER_NODE = 32


class PortForwardRule(BaseModel):
    id: str = ""
    protocol: Literal["tcp", "udp"] = "tcp"
    host_port: int = 0
    target_port: int
    interface_index: Optional[int] = None
    target_ip: str = ""
    console_role: Optional[Literal["primary", "second"]] = None

    @field_validator("host_port", "target_port", "interface_index", mode="before")
    @classmethod
    def _reject_bool_and_float_ints(cls, value: Any) -> Any:
        if value is None:
            return None
        if isinstance(value, (bool, float)):
            raise ValueError("Port and interface_index values must be integers, not bool or float.")
        return value

    @model_validator(mode="after")
    def _validate_rule(self) -> "PortForwardRule":
        if self.console_role in ("primary", "second") and self.protocol != "tcp":
            raise ValueError("port_forwards rules bound to console_role must use protocol 'tcp'.")
        if not 1 <= int(self.target_port) <= 65535:
            raise ValueError(f"port_forwards target_port must be between 1 and 65535 (got {self.target_port}).")
        if self.host_port != 0 and not 1024 <= int(self.host_port) <= 65535:
            raise ValueError(f"port_forwards host_port must be 0 or between 1024 and 65535 (got {self.host_port}).")
        if self.interface_index is not None and self.interface_index < 0:
            raise ValueError("port_forwards interface_index must be a non-negative integer.")
        if self.target_ip:
            try:
                ip_obj = ipaddress.ip_address(self.target_ip.strip())
            except ValueError as exc:
                raise ValueError(f"port_forwards target_ip must be a valid IPv4 address: {exc}") from exc
            if ip_obj.version != 4:
                raise ValueError("port_forwards target_ip must be an IPv4 address.")
            self.target_ip = ip_obj.compressed
        return self

def _parse_rdp_ignore_cert(value: Any) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, str):
        lowered = value.strip().lower()
        if lowered in {"true", "false"}:
            return lowered
    raise ValueError("extras.rdp_ignore_cert must be a boolean or 'true'/'false'.")


def _is_truthy_mgmt(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        return value.strip().lower() in {"1", "true", "yes", "on"}
    return False


def _parse_strict_non_neg_int(raw_idx: Any, field_name: str) -> int:
    if isinstance(raw_idx, (bool, float)):
        raise ValueError(f"{field_name} must be a non-negative integer.")
    if isinstance(raw_idx, str):
        stripped = raw_idx.strip()
        if not stripped or not stripped.isascii() or not stripped.isdigit():
            raise ValueError(f"{field_name} must be a non-negative integer.")
        return int(stripped)
    if isinstance(raw_idx, int):
        if raw_idx < 0:
            raise ValueError(f"{field_name} must be a non-negative integer.")
        return raw_idx
    raise ValueError(f"{field_name} must be a non-negative integer.")



def _is_valid_oob_unicast_ipv4(addr: ipaddress.IPv4Address) -> bool:
    return not (
        addr.is_loopback
        or addr.is_link_local
        or addr.is_multicast
        or addr.is_unspecified
        or addr.is_reserved
        or (int(addr) >> 24) == 0
        or int(addr) == 0xFFFFFFFF
    )


def _validate_oob_unicast_ipv4(value: Any, *, field_name: str) -> ipaddress.IPv4Address:
    if not isinstance(value, str):
        raise ValueError(f"{field_name} must be a valid IPv4 address string.")
    raw = value.strip()
    try:
        addr = ipaddress.IPv4Address(raw)
    except ValueError as exc:
        raise ValueError(f"{field_name} must be a valid IPv4 address: {exc}") from exc
    if not _is_valid_oob_unicast_ipv4(addr):
        raise ValueError(f"{field_name} cannot be loopback, link-local, multicast, unspecified, reserved, or broadcast.")
    return addr

def resolve_mgmt_host_cidr(static_cidr: str, explicit_host_ip: str = "") -> tuple[str, str, str]:
    if not isinstance(static_cidr, str) or "/" not in static_cidr.strip():
        raise ValueError("extras.mgmt_static_cidr must be an IPv4 CIDR address (e.g. 192.168.1.99/24).")
    raw_cidr = static_cidr.strip()
    try:
        iface = ipaddress.IPv4Interface(raw_cidr)
    except ValueError as exc:
        raise ValueError(f"extras.mgmt_static_cidr must be a valid IPv4 CIDR: {exc}") from exc
    net = iface.network
    if not (1 <= net.prefixlen <= 30):
        raise ValueError("extras.mgmt_static_cidr prefix length must be between /1 and /30.")
    _validate_oob_unicast_ipv4(iface.ip.compressed, field_name="extras.mgmt_static_cidr")
    if iface.ip == net.network_address or iface.ip == net.broadcast_address:
        raise ValueError("extras.mgmt_static_cidr cannot be the subnet network or broadcast address.")
    guest_ip = iface.ip.compressed
    guest_cidr = f"{guest_ip}/{net.prefixlen}"

    host_raw = explicit_host_ip.strip() if isinstance(explicit_host_ip, str) else ""
    if explicit_host_ip is not None and not isinstance(explicit_host_ip, str):
        raise ValueError("extras.mgmt_host_ip must be a valid IPv4 address string.")
    if host_raw:
        host_addr = _validate_oob_unicast_ipv4(host_raw, field_name="extras.mgmt_host_ip")
        if host_addr not in net:
            raise ValueError(f"extras.mgmt_host_ip {host_addr.compressed} must be inside subnet {net}.")
        if host_addr == net.network_address or host_addr == net.broadcast_address:
            raise ValueError("extras.mgmt_host_ip cannot be the subnet network or broadcast address.")
        if host_addr == iface.ip:
            raise ValueError("extras.mgmt_host_ip cannot equal the device address in extras.mgmt_static_cidr.")
        return guest_cidr, guest_ip, f"{host_addr.compressed}/{net.prefixlen}"

    first_usable = net.network_address + 1
    last_usable = net.broadcast_address - 1
    for candidate in (first_usable, last_usable):
        if candidate != iface.ip and _is_valid_oob_unicast_ipv4(candidate):
            return guest_cidr, guest_ip, f"{candidate.compressed}/{net.prefixlen}"
    cur = int(first_usable) + 1
    end = int(last_usable) - 1
    while cur <= end:
        if (cur >> 24) == 0:
            cur = 0x01000000
            continue
        if (cur >> 24) == 127:
            cur = 0x80000000
            continue
        if (cur >> 16) == 0xA9FE:
            cur = 0xA9FF0000
            continue
        if (cur >> 28) >= 0xE:
            break
        candidate = ipaddress.IPv4Address(cur)
        if candidate != iface.ip and _is_valid_oob_unicast_ipv4(candidate):
            return guest_cidr, guest_ip, f"{candidate.compressed}/{net.prefixlen}"
        cur += 1
    raise ValueError(f"No host peer IP available in {net}.")


def validate_mgmt_dhcp_target(value: Any) -> str:
    if value is None:
        return "gateway"
    if not isinstance(value, str):
        raise ValueError("extras.mgmt_dhcp_target must be 'gateway' or an IPv4 address string.")
    raw = value.strip()
    if not raw or raw.lower() == "gateway":
        return "gateway"
    return _validate_oob_unicast_ipv4(raw, field_name="extras.mgmt_dhcp_target").compressed

def validate_node_extras(
    extras: Dict[str, Any] | None,
    *,
    node_type: str | None,
    ethernet: int | None = None,
    second_console: Any = ...,
) -> None:
    if not extras:
        return
    if "rdp_security" in extras and extras["rdp_security"] is not None:
        if not isinstance(extras["rdp_security"], str):
            allowed = ", ".join(sorted(RDP_SECURITY_MODES))
            raise ValueError(f"extras.rdp_security must be one of: {allowed}.")
        sec = extras["rdp_security"].strip()
        if sec not in RDP_SECURITY_MODES:
            allowed = ", ".join(sorted(RDP_SECURITY_MODES))
            raise ValueError(f"extras.rdp_security must be one of: {allowed}.")
        extras["rdp_security"] = sec
    if "rdp_ignore_cert" in extras and extras["rdp_ignore_cert"] is not None:
        extras["rdp_ignore_cert"] = _parse_rdp_ignore_cert(extras["rdp_ignore_cert"])
    if "mgmt_nic_position" in extras and extras["mgmt_nic_position"] is not None:
        pos = str(extras["mgmt_nic_position"]).strip()
        if pos not in MGMT_NIC_POSITIONS:
            allowed = ", ".join(sorted(MGMT_NIC_POSITIONS))
            raise ValueError(f"extras.mgmt_nic_position must be one of: {allowed}.")
        if pos == "first" and _is_truthy_mgmt(extras.get("mgmt_access")) and ethernet == 0:
            raise ValueError("extras.mgmt_nic_position='first' cannot be used when ethernet is 0.")
        if pos == "manual":
            raw_idx = extras.get("mgmt_nic_index")
            if raw_idx is None or raw_idx == "":
                raise ValueError("extras.mgmt_nic_index is required when mgmt_nic_position='manual'.")
            idx = _parse_strict_non_neg_int(raw_idx, "extras.mgmt_nic_index")
            if ethernet is not None and idx > ethernet:
                raise ValueError(f"extras.mgmt_nic_index must be between 0 and {ethernet}.")
    elif "mgmt_nic_index" in extras and extras["mgmt_nic_index"] is not None and extras["mgmt_nic_index"] != "":
        idx = _parse_strict_non_neg_int(extras["mgmt_nic_index"], "extras.mgmt_nic_index")
        if ethernet is not None and idx > ethernet:
            raise ValueError(f"extras.mgmt_nic_index must be between 0 and {ethernet}.")

    mgmt_enabled = _is_truthy_mgmt(extras.get("mgmt_access"))
    raw_mode = extras.get("mgmt_mode")
    if raw_mode is not None:
        if not isinstance(raw_mode, str):
            allowed = ", ".join(sorted(MGMT_MODES))
            raise ValueError(f"extras.mgmt_mode must be one of: {allowed}.")
        mode = raw_mode.strip().lower() or "dhcp_client"
        if mode not in MGMT_MODES:
            allowed = ", ".join(sorted(MGMT_MODES))
            raise ValueError(f"extras.mgmt_mode must be one of: {allowed}.")
        if node_type is not None and node_type != "qemu" and mode != "dhcp_client":
            raise ValueError("Only QEMU nodes support mgmt_mode 'dhcp_server' or 'static'.")
        extras["mgmt_mode"] = mode
    else:
        mode = "dhcp_client"

    if mgmt_enabled:
        if mode == "static":
            raw_static_cidr = extras.get("mgmt_static_cidr")
            if not isinstance(raw_static_cidr, str) or not raw_static_cidr.strip():
                raise ValueError("extras.mgmt_static_cidr is required when mgmt_mode='static'.")
            raw_host_ip = extras.get("mgmt_host_ip")
            guest_cidr, _guest_ip, _host_cidr = resolve_mgmt_host_cidr(
                raw_static_cidr,
                "" if raw_host_ip is None else raw_host_ip,
            )
            extras["mgmt_static_cidr"] = guest_cidr
            if isinstance(raw_host_ip, str):
                stripped_host_ip = raw_host_ip.strip()
                extras["mgmt_host_ip"] = (
                    ipaddress.IPv4Address(stripped_host_ip).compressed if stripped_host_ip else ""
                )
        elif mode == "dhcp_server" and "mgmt_dhcp_target" in extras and extras["mgmt_dhcp_target"] is not None:
            extras["mgmt_dhcp_target"] = validate_mgmt_dhcp_target(extras["mgmt_dhcp_target"])
    if "port_forwards" in extras and extras["port_forwards"] is not None:
        raw_rules = extras["port_forwards"]
        if not isinstance(raw_rules, list):
            raise ValueError("extras.port_forwards must be a list.")
        if len(raw_rules) > MAX_PORT_FORWARDS_PER_NODE:
            raise ValueError(f"extras.port_forwards supports at most {MAX_PORT_FORWARDS_PER_NODE} rules per node.")
        seen_roles: set[str] = set()
        seen_host_ports: set[tuple[str, int]] = set()
        normalized_rules: list[dict[str, Any]] = []
        for entry in raw_rules:
            rule = entry if isinstance(entry, PortForwardRule) else PortForwardRule.model_validate(entry)
            if rule.console_role is not None:
                if rule.console_role == "second" and second_console is not ... and not str(second_console or "").strip():
                    raise ValueError("Port forward rule with console_role='second' requires a configured second_console.")
                if rule.console_role in seen_roles:
                    raise ValueError(f"Duplicate port_forwards console_role: {rule.console_role!r}.")
                seen_roles.add(rule.console_role)
            if rule.host_port > 0:
                key = (rule.protocol, int(rule.host_port))
                if key in seen_host_ports:
                    raise ValueError(f"Duplicate port_forwards host binding: {rule.protocol}/{rule.host_port}.")
                seen_host_ports.add(key)
            if rule.target_ip and node_type is not None and node_type != "docker":
                ip_obj = ipaddress.ip_address(rule.target_ip)
                if ip_obj.is_loopback:
                    raise ValueError("port_forwards target_ip cannot be a loopback address (127.0.0.0/8) for non-Docker nodes.")
            normalized_rules.append(rule.model_dump())
        extras["port_forwards"] = normalized_rules
def validate_console_mode_for_type(node_type: str, console: str) -> None:
    allowed = SUPPORTED_CONSOLE_MODES_BY_TYPE.get(node_type, {"telnet"})
    if console not in allowed:
        allowed_list = ", ".join(sorted(allowed))
        raise ValueError(
            f"Console mode {console!r} is not supported for {node_type} nodes; "
            f"supported modes: {allowed_list}."
        )


def validate_second_console_mode_for_type(
    node_type: str, console: str, second_console: Optional[str]
) -> None:
    """Secondary console validation (#268).

    ``None`` clears the secondary console and always passes. The secondary
    mode must differ from the primary and must be one the node type
    supports — which automatically rules out a secondary on types that only
    allow telnet. A node whose primary is ``serial`` (paired-template
    children) may declare any standard mode as its secondary: the serial
    link is not one of the supported modes, and the child exposes its real
    CLI/display alongside it.
    """
    if second_console is None:
        return
    if second_console == console:
        raise ValueError(
            "Secondary console mode must differ from the primary console mode."
        )
    if console == "serial":
        return
    allowed = SUPPORTED_CONSOLE_MODES_BY_TYPE.get(node_type, {"telnet"})
    if second_console not in allowed:
        allowed_list = ", ".join(sorted(allowed))
        raise ValueError(
            f"Secondary console mode {second_console!r} is not supported for {node_type} nodes; "
            f"supported modes: {allowed_list}."
        )


class NodeInterfaceRuntime(BaseModel):
    """US-204b: per-interface runtime state used as the freshness oracle
    for stale-rollback detection.

    ``current_attach_generation`` is bumped on every successful attach to
    this interface. ``link_service.delete_link`` compares the link's
    captured ``attach_generation`` with the node interface's
    ``current_attach_generation``; if equal the link's attach is still
    authoritative and detach proceeds, if different a newer attach has
    happened and the detach is logged + no-ops.
    """

    current_attach_generation: int = 0


class NodeInterface(BaseModel):
    """v2 node interface entry.

    The ``network_id`` from v1 is gone — that relationship now lives in the
    top-level ``links[]`` array. ``planned_mac`` is populated by the MAC
    registry (Wave 1 work); for now it can be ``None``.
    """

    index: int = Field(ge=0)
    name: str
    planned_mac: Optional[str] = None
    port_position: Optional[PortPosition] = None
    runtime: NodeInterfaceRuntime = Field(default_factory=NodeInterfaceRuntime)


class NodeBase(BaseModel):
    id: int
    name: str = Field(default="Node")
    type: Literal["qemu", "docker", "iol", "dynamips"] = "qemu"
    template: str = Field(default="")
    image: str = Field(default="")
    # ``serial`` is a paired-template-only console type (Juniper VCP/VFP).
    # Single-node create flows still default to ``telnet``; the value only
    # appears on lab.json entries that came from /from-paired-template.
    console: PrimaryConsoleMode = "telnet"
    # Optional second way in (#268) — e.g. a graphical display alongside the
    # serial/telnet CLI. ``None`` keeps the single-console behavior; old
    # lab.json files load unchanged.
    second_console: Optional[ConsoleMode] = None
    status: Literal[0, 2] = 0
    delay: int = 0
    cpu: int = 1
    ram: int = 1024
    ethernet: int = 1
    cpulimit: int = 1
    uuid: Optional[UUID] = None
    firstmac: Optional[str] = None
    left: int = 0
    top: int = 0
    icon: str = Field(default="Router.png")
    width: str = Field(default="0")
    config: bool = False
    config_list: List[str] = Field(default_factory=list)
    sat: int = 0
    computed_sat: int = 0
    interfaces: List[NodeInterface] = Field(default_factory=list)
    extras: Dict[str, Any] = Field(default_factory=dict)
    interface_naming_scheme: InterfaceNamingScheme = None
    # US-301: pinned QEMU machine type. ``None`` means "inherit from
    # ``template.capabilities.machine``"; pre-Wave-7 nodes are stamped
    # with ``'pc'`` by ``scripts/migrate_runtime_network.py`` so the q35
    # default never silently changes their PCI topology.
    machine_override: Optional[Literal["pc", "q35"]] = None

    @model_validator(mode='after')
    def _check_iface_naming_scheme(self):
        if self.type == 'docker' and self.interface_naming_scheme not in (None, 'eth{n}'):
            raise ValueError("Docker nodes use eth{n} naming; field is system-fixed")
        return self


class NodeRead(NodeBase):
    url: Optional[str] = Field(default="")
    cpu_usage: Optional[int] = None
    ram_usage: Optional[int] = None
    # #477: whole-node footprint (work dir + recordings + snippet runs)
    # in bytes, served from the background poller's last disk scan.
    disk_usage: Optional[int] = None
    runtime: Optional[Dict[str, Any]] = None

    class Config:
        from_attributes = True

class NodeCreate(BaseModel):
    name: str
    type: Literal["qemu", "docker", "iol", "dynamips"] = "qemu"
    template: str
    image: str
    console: ConsoleMode = "telnet"
    second_console: Optional[ConsoleMode] = None
    cpu: int = 1
    ram: int = 1024
    ethernet: int = 1
    delay: int = 0
    left: int = 0
    top: int = 0
    icon: Optional[str] = None
    extras: Dict[str, Any] = Field(default_factory=dict)
    # #436: omitted keeps the node on the controller's host, explicit null
    # places it automatically, a host id pins it.
    placement_host_id: Optional[str] = Field(default=None, max_length=36)
    interface_naming_scheme: InterfaceNamingScheme = None

    @model_validator(mode='after')
    def _check_iface_naming_scheme(self):
        if self.type == 'docker' and self.interface_naming_scheme not in (None, 'eth{n}'):
            raise ValueError("Docker nodes use eth{n} naming; field is system-fixed")
        validate_console_mode_for_type(self.type, self.console)
        validate_second_console_mode_for_type(self.type, self.console, self.second_console)
        effective_ethernet = self.ethernet if "ethernet" in self.model_fields_set else None
        validate_node_extras(
            self.extras,
            node_type=self.type,
            ethernet=effective_ethernet,
            second_console=self.second_console if "second_console" in self.model_fields_set else ...,
        )
        return self

class NodeFromTemplate(BaseModel):
    """Request body for ``POST /api/labs/{lab_path:path}/nodes/from-template`` (#185).

    Operator selects a template from the existing
    ``GET /api/list/templates/{template_type}`` listing and asks the server to
    instantiate a node with the template's defaults pre-applied. The server
    rejects paired-node templates (kind="paired") with HTTP 400 until the
    multi-node picker UI follow-up lands (#185 + #188 + R-OOB-3).
    """

    template_type: Literal["qemu", "docker", "iol", "dynamips"]
    template_key: str
    name: str
    image: str
    console: Optional[ConsoleMode] = None
    second_console: Optional[ConsoleMode] = None
    cpu: Optional[int] = None
    ram: Optional[int] = None
    ethernet: Optional[int] = None
    left: int = 0
    top: int = 0
    extras: Dict[str, Any] = Field(default_factory=dict)
    placement_host_id: Optional[str] = Field(default=None, max_length=36)

    @model_validator(mode='after')
    def _check_console_mode(self):
        if self.console is not None:
            validate_console_mode_for_type(self.template_type, self.console)
        # When the request does not pin the primary, the template's
        # console_type acts as it; the router re-checks the resolved pair
        # against the template definition after the lookup.
        primary = self.console or "telnet"
        validate_second_console_mode_for_type(self.template_type, primary, self.second_console)
        validate_node_extras(
            self.extras,
            node_type=self.template_type,
            ethernet=self.ethernet,
            second_console=self.second_console if "second_console" in self.model_fields_set else ...,
        )
        return self

class NodeFromPairedTemplate(BaseModel):
    """Request body for ``POST /api/labs/{lab_path:path}/nodes/from-paired-template`` (#202).

    Operator selects a paired-node template (``kind="paired"``) from the catalog
    (which exposes ``paired_templates:[...]`` alongside the regular templates list)
    and asks the server to instantiate ALL child nodes plus the auto-links between
    them in a single atomic call. On partial failure the server rolls back lab.json
    so no orphan nodes are left behind.

    The base position is the drop-point on the canvas; child nodes are laid out in
    a row with a 180-px horizontal offset relative to that anchor. ``name_overrides``
    maps the paired template's child id (e.g. ``"vcp"``, ``"vfp"``) to a user-chosen
    node name; missing entries use ``f"{template_key}-{child_id}"``.
    """

    template_key: str
    base_left: int = 0
    base_top: int = 0
    name_overrides: Dict[str, str] = Field(default_factory=dict)
    # #436: applies to every child, as for single-node creation.
    placement_host_id: Optional[str] = Field(default=None, max_length=36)


class NodeBatchCreate(BaseModel):
    name_prefix: str = Field(default="Node")
    count: int = Field(default=1, ge=1, le=24)
    placement: Literal["grid", "row"] = "grid"
    type: Literal["qemu", "docker", "iol", "dynamips"] = "qemu"
    template: str
    image: str
    console: ConsoleMode = "telnet"
    second_console: Optional[ConsoleMode] = None
    cpu: int = 1
    ram: int = 1024
    ethernet: int = 1
    delay: int = 0
    left: int = 0
    top: int = 0
    icon: Optional[str] = None
    extras: Dict[str, Any] = Field(default_factory=dict)
    # #436: omitted keeps the node on the controller's host, explicit null
    # places it automatically, a host id pins it.
    placement_host_id: Optional[str] = Field(default=None, max_length=36)
    interface_naming_scheme: InterfaceNamingScheme = None

    @model_validator(mode='after')
    def _check_iface_naming_scheme(self):
        if self.type == 'docker' and self.interface_naming_scheme not in (None, 'eth{n}'):
            raise ValueError("Docker nodes use eth{n} naming; field is system-fixed")
        validate_console_mode_for_type(self.type, self.console)
        validate_second_console_mode_for_type(self.type, self.console, self.second_console)
        effective_ethernet = self.ethernet if "ethernet" in self.model_fields_set else None
        validate_node_extras(
            self.extras,
            node_type=self.type,
            ethernet=effective_ethernet,
            second_console=self.second_console if "second_console" in self.model_fields_set else ...,
        )
        return self

class NodeUpdate(BaseModel):
    name: Optional[str] = None
    cpu: Optional[int] = None
    ram: Optional[int] = None
    ethernet: Optional[int] = None
    image: Optional[str] = None
    # ``serial`` accepted so paired-template children (Juniper VCP/VFP) can
    # round-trip through the edit modal — the modal always re-submits
    # ``console`` and the existing value is whatever the paired template
    # declared. Without ``serial`` here, saving an unchanged paired child
    # would 422 on schema validation (#206 codex-iter3).
    console: Optional[PrimaryConsoleMode] = None
    # ``None`` is meaningful here — it clears the secondary console. The
    # update route writes explicit Nones for this field only.
    second_console: Optional[ConsoleMode] = None
    delay: Optional[int] = None
    left: Optional[int] = None
    top: Optional[int] = None
    icon: Optional[str] = None
    config: Optional[str] = None
    extras: Optional[Dict[str, Any]] = None
    placement_host_id: Optional[str] = Field(default=None, max_length=36)
    interface_naming_scheme: InterfaceNamingScheme = None

    @model_validator(mode="after")
    def _check_extras(self):
        if self.extras is not None:
            validate_node_extras(
                self.extras,
                node_type=None,
                ethernet=self.ethernet,
                second_console=self.second_console if "second_console" in self.model_fields_set else ...,
            )
        return self
