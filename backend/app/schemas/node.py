import ipaddress
import re
from typing import Annotated, Any, Dict, Optional, Literal, List
from uuid import UUID

from pydantic import AfterValidator, BaseModel, BeforeValidator, Field, field_validator, model_validator

from app.schemas.port import PortPosition


ConsoleMode = Literal["telnet", "vnc", "rdp", "ssh", "http", "https"]
PrimaryConsoleMode = Literal["telnet", "vnc", "rdp", "ssh", "http", "https", "serial"]

# A blank scheme means no scheme: the template's naming applies.
InterfaceNamingScheme = Annotated[
    Optional[str], BeforeValidator(lambda value: (value.strip() or None) if isinstance(value, str) else value)
]


RDP_SECURITY_MODES = frozenset({"any", "nla", "nla-ext", "tls", "rdp"})


def _normalize_rdp_options(extras: Dict[str, Any]) -> Dict[str, Any]:
    """Check the RDP options in node extras and spell them the way guacd does."""
    security = extras.get("rdp_security")
    if security is not None:
        mode = security.strip().lower() if isinstance(security, str) else ""
        if mode not in RDP_SECURITY_MODES:
            raise ValueError(f"extras.rdp_security must be one of: {', '.join(sorted(RDP_SECURITY_MODES))}.")
        extras["rdp_security"] = mode
    ignore_cert = extras.get("rdp_ignore_cert")
    if ignore_cert is not None:
        if isinstance(ignore_cert, bool):
            ignore_cert = "true" if ignore_cert else "false"
        choice = ignore_cert.strip().lower() if isinstance(ignore_cert, str) else ""
        if choice not in {"true", "false"}:
            raise ValueError("extras.rdp_ignore_cert must be a boolean or 'true'/'false'.")
        extras["rdp_ignore_cert"] = choice
    return extras


def _refuse_console_passwords(extras: Dict[str, Any]) -> Dict[str, Any]:
    """A node receives its uuid when it is created, so its console passwords are saved by a later edit."""
    if CONSOLE_PASSWORD_KEYS & extras.keys():
        raise ValueError("Console passwords are saved by editing the node once it exists.")
    return extras


# Console passwords travel in node extras for one request: the vault holds
# the values and the lab file only the ``has_*`` flags.
CONSOLE_PASSWORDS = ("vnc_password", "rdp_password")
CONSOLE_PASSWORD_KEYS = frozenset(
    name for password in CONSOLE_PASSWORDS for name in (password, f"clear_{password}", f"has_{password}")
)

# An RDP console reads ``rdp_security`` and ``rdp_ignore_cert`` from node extras.
ConsoleExtras = Annotated[Dict[str, Any], AfterValidator(_normalize_rdp_options)]
CreateExtras = Annotated[
    Dict[str, Any], AfterValidator(_refuse_console_passwords), AfterValidator(_normalize_rdp_options)
]

# A QEMU or Docker node opts into a management NIC with ``mgmt_access``. Its
# position comes from ``mgmt_nic_position`` and, for ``manual``, from
# ``mgmt_nic_index``. QEMU nodes choose the wiring with ``mgmt_mode``: the
# per-lab management bridge with a DHCP reservation (``dhcp_client``) or a
# static address, or an isolated segment on which the node serves DHCP.
MGMT_NIC_POSITIONS = frozenset({"last", "first", "manual"})
MGMT_MODES = frozenset({"dhcp_client", "dhcp_server", "static"})
_MGMT_ACCESS_TRUTHY = {"1", "true", "yes", "on"}


def is_mgmt_access_enabled(extras: Dict[str, Any]) -> bool:
    """Whether node extras opt the node into a management NIC."""
    value = extras.get("mgmt_access")
    return value is not None and str(value).strip().lower() in _MGMT_ACCESS_TRUTHY


def _parse_non_negative_int(raw: Any, field_name: str) -> int:
    if isinstance(raw, bool) or not isinstance(raw, (int, str)):
        raise ValueError(f"{field_name} must be a non-negative integer.")
    text = str(raw).strip()
    if not text.isascii() or not text.isdigit():
        raise ValueError(f"{field_name} must be a non-negative integer.")
    return int(text)


def _is_oob_unicast_ipv4(address: ipaddress.IPv4Address) -> bool:
    return not (
        address.is_loopback
        or address.is_link_local
        or address.is_multicast
        or address.is_unspecified
        or address.is_reserved
        or (int(address) >> 24) == 0
        or int(address) == 0xFFFFFFFF
    )


def _validate_oob_unicast_ipv4(value: Any, *, field_name: str) -> ipaddress.IPv4Address:
    """Return ``value`` as a routable IPv4 address; refuse every special-purpose range."""
    if not isinstance(value, str):
        raise ValueError(f"{field_name} must be an IPv4 address string.")
    try:
        address = ipaddress.IPv4Address(value.strip())
    except ValueError as exc:
        raise ValueError(f"{field_name} must be a valid IPv4 address: {exc}") from exc
    if not _is_oob_unicast_ipv4(address):
        raise ValueError(f"{field_name} cannot be loopback, link-local, multicast, unspecified, reserved, or broadcast.")
    return address


def resolve_mgmt_host_cidr(static_cidr: str, explicit_host_ip: str = "") -> tuple[str, str, str]:
    """Split a static management address into ``(device CIDR, device IP, host-side CIDR)``.

    The host side of the isolated segment takes ``explicit_host_ip``, or the
    first usable address of the subnet that differs from the device's.
    """
    if not isinstance(static_cidr, str) or "/" not in static_cidr.strip():
        raise ValueError("extras.mgmt_static_cidr must be an IPv4 CIDR address.")
    try:
        device = ipaddress.IPv4Interface(static_cidr.strip())
    except ValueError as exc:
        raise ValueError(f"extras.mgmt_static_cidr must be a valid IPv4 CIDR: {exc}") from exc
    network = device.network
    if not 1 <= network.prefixlen <= 30:
        raise ValueError("extras.mgmt_static_cidr prefix length must be between /1 and /30.")
    _validate_oob_unicast_ipv4(device.ip.compressed, field_name="extras.mgmt_static_cidr")
    if device.ip in (network.network_address, network.broadcast_address):
        raise ValueError("extras.mgmt_static_cidr cannot be the subnet network or broadcast address.")
    device_cidr = f"{device.ip.compressed}/{network.prefixlen}"

    if explicit_host_ip:
        host = _validate_oob_unicast_ipv4(explicit_host_ip, field_name="extras.mgmt_host_ip")
        if host not in network:
            raise ValueError(f"extras.mgmt_host_ip {host.compressed} must be inside subnet {network}.")
        if host in (network.network_address, network.broadcast_address):
            raise ValueError("extras.mgmt_host_ip cannot be the subnet network or broadcast address.")
        if host == device.ip:
            raise ValueError("extras.mgmt_host_ip cannot equal the device address in extras.mgmt_static_cidr.")
        return device_cidr, device.ip.compressed, f"{host.compressed}/{network.prefixlen}"

    candidate = int(network.network_address) + 1
    last_usable = int(network.broadcast_address) - 1
    while candidate <= last_usable:
        first_octet = candidate >> 24
        if first_octet == 0:
            candidate = 1 << 24
            continue
        if first_octet == 127:
            candidate = 128 << 24
            continue
        if candidate >> 16 == 0xA9FE:
            candidate = 0xA9FF0000
            continue
        if first_octet >= 224:
            break
        address = ipaddress.IPv4Address(candidate)
        if address != device.ip and _is_oob_unicast_ipv4(address):
            return device_cidr, device.ip.compressed, f"{address.compressed}/{network.prefixlen}"
        candidate += 1
    raise ValueError(f"No host-side address available in {network}.")


def validate_mgmt_dhcp_target(value: Any) -> str:
    """Return the management target a node running a DHCP server hands out: ``gateway`` or an IPv4 address."""
    if value is None:
        return "gateway"
    if not isinstance(value, str):
        raise ValueError("extras.mgmt_dhcp_target must be 'gateway' or an IPv4 address string.")
    if not value.strip() or value.strip().lower() == "gateway":
        return "gateway"
    return _validate_oob_unicast_ipv4(value, field_name="extras.mgmt_dhcp_target").compressed


def validate_mgmt_options(
    extras: Dict[str, Any], *, node_type: Optional[str], ethernet: Optional[int]
) -> None:
    """Check the management NIC options in node extras and spell them the way the runtime reads them.

    ``ethernet`` is unknown when a request leaves the interface count to the
    template; the runtime then checks the index bound when the node starts.
    """
    position = extras.get("mgmt_nic_position")
    if position is not None:
        position = position.strip().lower() if isinstance(position, str) else ""
        if position not in MGMT_NIC_POSITIONS:
            raise ValueError(f"extras.mgmt_nic_position must be one of: {', '.join(sorted(MGMT_NIC_POSITIONS))}.")
        if position != "last" and node_type is not None and node_type != "qemu":
            raise ValueError("Only QEMU nodes support mgmt_nic_position 'first' or 'manual'.")
        if position == "first" and is_mgmt_access_enabled(extras) and ethernet == 0:
            raise ValueError("extras.mgmt_nic_position 'first' cannot be used when ethernet is 0.")
        if position == "manual" and extras.get("mgmt_nic_index") in (None, ""):
            raise ValueError("extras.mgmt_nic_index is required when extras.mgmt_nic_position is 'manual'.")
        extras["mgmt_nic_position"] = position
    if extras.get("mgmt_nic_index") not in (None, ""):
        index = _parse_non_negative_int(extras["mgmt_nic_index"], "extras.mgmt_nic_index")
        if ethernet is not None and index > ethernet:
            raise ValueError(f"extras.mgmt_nic_index must be between 0 and {ethernet}.")
        extras["mgmt_nic_index"] = index

    mode = extras.get("mgmt_mode")
    if mode is None:
        mode = "dhcp_client"
    else:
        mode = mode.strip().lower() if isinstance(mode, str) else ""
        if mode not in MGMT_MODES:
            raise ValueError(f"extras.mgmt_mode must be one of: {', '.join(sorted(MGMT_MODES))}.")
        if node_type is not None and node_type != "qemu" and mode != "dhcp_client":
            raise ValueError("Only QEMU nodes support mgmt_mode 'dhcp_server' or 'static'.")
        extras["mgmt_mode"] = mode
    if not is_mgmt_access_enabled(extras):
        return

    if mode == "static":
        static_cidr = extras.get("mgmt_static_cidr")
        if not isinstance(static_cidr, str) or not static_cidr.strip():
            raise ValueError("extras.mgmt_static_cidr is required when mgmt_mode is 'static'.")
        host_ip = extras.get("mgmt_host_ip")
        if host_ip is not None and not isinstance(host_ip, str):
            raise ValueError("extras.mgmt_host_ip must be an IPv4 address string.")
        device_cidr, _device_ip, _host_cidr = resolve_mgmt_host_cidr(static_cidr, host_ip.strip() if host_ip else "")
        extras["mgmt_static_cidr"] = device_cidr
        if host_ip is not None and host_ip.strip():
            extras["mgmt_host_ip"] = ipaddress.IPv4Address(host_ip.strip()).compressed
    elif mode == "dhcp_server" and extras.get("mgmt_dhcp_target") is not None:
        extras["mgmt_dhcp_target"] = validate_mgmt_dhcp_target(extras["mgmt_dhcp_target"])


MAX_PORT_FORWARDS_PER_NODE = 32

# -- node disk layout (#701) ------------------------------------------------
#
# A QEMU node whose ``extras.disks`` is present manages its disks by identity:
# every disk is an object with a stable id, and the slot/bus/boot assignment is
# data instead of being derived from overlay file names. A node without the key
# is "legacy" and keeps the file-name-derived behavior unchanged.

#: Canonical QEMU disk buses, spelled the way ``QemuDiskSpec`` names them.
QEMU_DISK_BUSES: frozenset[str] = frozenset(
    {"virtio", "sata", "hd", "scsi", "lsi", "megasas", "virtide"}
)
#: Disk slots are letter indexes (0 = ``a`` … 25 = ``z``).
MAX_DISK_SLOT = 25
#: A disk id: ``uuid4().hex``.
DISK_ID_RE = re.compile(r"^[0-9a-f]{32}$")
#: A presentation (link) name. It must look exactly like a legacy disk file
#: name, so it can never collide with the ``<disk-id>.qcow2`` files and the
#: runtime's ``_QEMU_DISK_PATTERN`` keeps matching it.
QEMU_DISK_NAME_RE = re.compile(
    r"^(lsi|hd|virtide|virtio|scsi|sata|megasas)[a-z]\.qcow2$", re.IGNORECASE
)
#: The managed layout's pinned data-model version.
DISKS_LAYOUT_VERSION = 1


def _disk_backing(value: Any) -> Optional[str]:
    """A backing file as the layout stores it: an images-root-relative path, or blank (``None``)."""
    if value is None:
        return None
    if not isinstance(value, str) or not value.strip():
        raise ValueError("disks backing must be null or a non-empty images-root-relative path.")
    backing = value.strip()
    if backing.startswith("/") or "\\" in backing:
        raise ValueError(f"disks backing {backing!r} must be a relative path under the images root.")
    segments = backing.split("/")
    if any(segment in ("", ".", "..") for segment in segments):
        raise ValueError(f"disks backing {backing!r} must not contain empty, '.' or '..' segments.")
    return "/".join(segments)


def _disk_size_mib(value: Any) -> Optional[int]:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError("disks size_mib must be a positive integer or null.")
    if value <= 0:
        raise ValueError("disks size_mib must be a positive integer.")
    return value


def _validate_disk_entry(
    entry: Any, *, index: int, attached: bool
) -> Dict[str, Any]:
    """Validate and normalize one ``attached``/``detached`` disk entry."""
    where = f"disks {'attached' if attached else 'detached'}[{index}]"
    if not isinstance(entry, dict):
        raise ValueError(f"{where} must be an object.")
    allowed = {"id", "backing", "size_mib"} | ({"bus", "slot", "boot", "name"} if attached else set())
    unknown = set(entry) - allowed
    if unknown:
        raise ValueError(f"{where} has unknown field(s): {', '.join(sorted(unknown))}.")

    disk_id = entry.get("id")
    if not isinstance(disk_id, str) or not DISK_ID_RE.fullmatch(disk_id):
        raise ValueError(f"{where} id must be a 32-character lowercase hex string (uuid4().hex).")

    normalized: Dict[str, Any] = {"id": disk_id}
    if attached:
        bus = entry.get("bus")
        if not isinstance(bus, str) or bus not in QEMU_DISK_BUSES:
            raise ValueError(
                f"{where} bus must be one of: {', '.join(sorted(QEMU_DISK_BUSES))}."
            )
        slot = entry.get("slot")
        if isinstance(slot, bool) or not isinstance(slot, int) or not 0 <= slot <= MAX_DISK_SLOT:
            raise ValueError(f"{where} slot must be an integer between 0 and {MAX_DISK_SLOT}.")
        boot = entry.get("boot")
        if not isinstance(boot, bool):
            raise ValueError(f"{where} boot must be a boolean.")
        name = entry.get("name")
        if name is not None:
            if not isinstance(name, str) or not QEMU_DISK_NAME_RE.fullmatch(name):
                raise ValueError(
                    f"{where} name must be a disk file name like 'virtioa.qcow2' (bus + slot letter)."
                )
            name = name.lower()
        normalized.update(bus=bus, slot=slot, boot=boot)
        if name is not None:
            normalized["name"] = name
    normalized["backing"] = _disk_backing(entry.get("backing"))
    size_mib = _disk_size_mib(entry.get("size_mib"))
    if size_mib is not None:
        normalized["size_mib"] = size_mib
    return normalized


def validate_disks(payload: Any) -> Dict[str, Any]:
    """Validate and normalize the value of ``extras.disks`` (#701).

    Returns the canonical layout — ``version``/``mode``/``attached``/``detached``
    with normalized entries — or raises ``ValueError`` describing the first
    problem. Slot-limit rules (IDE has four slots, controller pools per machine
    type) stay with the start-path pre-flight; this layer checks only the
    data model: version, mode and the single/multi boundary, unique bus/slot
    and ids, one boot disk exactly when a disk is attached, safe backing
    paths, and presentation names that can never collide with disk-id files.
    """
    if not isinstance(payload, dict):
        raise ValueError("extras.disks must be an object.")
    unknown = set(payload) - {"version", "mode", "attached", "detached"}
    if unknown:
        raise ValueError(f"extras.disks has unknown field(s): {', '.join(sorted(unknown))}.")

    version = payload.get("version")
    if isinstance(version, bool) or version != DISKS_LAYOUT_VERSION:
        raise ValueError(f"extras.disks version must be {DISKS_LAYOUT_VERSION}.")

    mode = payload.get("mode")
    if not isinstance(mode, str) or mode not in ("single", "multi"):
        raise ValueError("extras.disks mode must be 'single' or 'multi'.")

    for key in ("attached", "detached"):
        if key in payload and not isinstance(payload[key], list):
            raise ValueError(f"extras.disks {key} must be a list.")

    attached_raw = payload.get("attached") or []
    detached_raw = payload.get("detached") or []
    attached = [_validate_disk_entry(entry, index=i, attached=True) for i, entry in enumerate(attached_raw)]
    detached = [_validate_disk_entry(entry, index=i, attached=False) for i, entry in enumerate(detached_raw)]

    if mode == "single" and len(attached) not in (0, 1):
        raise ValueError("extras.disks mode 'single' takes at most one attached disk.")
    if mode == "multi" and len(attached) < 2:
        raise ValueError("extras.disks mode 'multi' takes at least two attached disks.")

    slots: set[tuple[str, int]] = set()
    names: set[str] = set()
    for entry in attached:
        slot = (entry["bus"], entry["slot"])
        if slot in slots:
            raise ValueError(
                f"extras.disks attached declares slot {entry['bus']}{chr(ord('a') + entry['slot'])} twice."
            )
        slots.add(slot)
        name = entry.get("name")
        if name is not None:
            if name in names:
                raise ValueError(f"extras.disks attached declares the file name {name!r} twice.")
            names.add(name)

    ids = [entry["id"] for entry in attached] + [entry["id"] for entry in detached]
    if len(ids) != len(set(ids)):
        raise ValueError("extras.disks disk ids must be unique across attached and detached.")

    boots = [entry for entry in attached if entry["boot"]]
    if attached and len(boots) != 1:
        raise ValueError("extras.disks attached must flag exactly one boot disk when it is not empty.")

    return {"version": DISKS_LAYOUT_VERSION, "mode": mode, "attached": attached, "detached": detached}


def _validate_disks_extras(extras: Dict[str, Any], *, node_type: Optional[str]) -> None:
    """Normalize ``extras.disks`` in place; absent or ``None`` means a legacy node."""
    if "disks" not in extras or extras.get("disks") is None:
        return
    if node_type is not None and node_type != "qemu":
        raise ValueError("Only qemu nodes take extras.disks.")
    extras["disks"] = validate_disks(extras["disks"])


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
        if not 1 <= self.target_port <= 65535:
            raise ValueError(f"port_forwards target_port must be between 1 and 65535 (got {self.target_port}).")
        if self.host_port != 0 and not 1024 <= self.host_port <= 65535:
            raise ValueError(f"port_forwards host_port must be 0 or between 1024 and 65535 (got {self.host_port}).")
        if self.interface_index is not None and self.interface_index < 0:
            raise ValueError("port_forwards interface_index must be a non-negative integer.")
        if self.target_ip:
            try:
                address = ipaddress.ip_address(self.target_ip.strip())
            except ValueError as exc:
                raise ValueError(f"port_forwards target_ip must be a valid IPv4 address: {exc}") from exc
            if address.version != 4:
                raise ValueError("port_forwards target_ip must be an IPv4 address.")
            self.target_ip = address.compressed
        return self


def validate_port_forwards(extras: Dict[str, Any], *, node_type: Optional[str], second_console: Any = ...) -> None:
    """Check the port forward rules in node extras and spell them the way the runtime reads them.

    ``second_console`` is unknown (``...``) when a request leaves it to what
    the node ends up with; a rule bound to the second console is then
    checked when the node starts.
    """
    raw_rules = extras.get("port_forwards")
    if raw_rules is None:
        return
    if not isinstance(raw_rules, list):
        raise ValueError("extras.port_forwards must be a list.")
    if raw_rules and node_type is not None and node_type not in ("qemu", "docker"):
        raise ValueError("Only qemu and docker nodes take port forwards.")
    if len(raw_rules) > MAX_PORT_FORWARDS_PER_NODE:
        raise ValueError(f"extras.port_forwards supports at most {MAX_PORT_FORWARDS_PER_NODE} rules per node.")
    seen_roles: set[str] = set()
    seen_host_ports: set[tuple[str, int]] = set()
    normalized_rules: list[dict[str, Any]] = []
    for entry in raw_rules:
        rule = PortForwardRule.model_validate(entry)
        if rule.console_role is not None:
            if (
                rule.console_role == "second"
                and second_console is not ...
                and not str(second_console or "").strip()
            ):
                raise ValueError("Port forward rule with console_role='second' requires a configured second_console.")
            if rule.console_role in seen_roles:
                raise ValueError(f"Duplicate port_forwards console_role: {rule.console_role!r}.")
            seen_roles.add(rule.console_role)
        if rule.host_port > 0:
            binding = (rule.protocol, rule.host_port)
            if binding in seen_host_ports:
                raise ValueError(f"Duplicate port_forwards host binding: {rule.protocol}/{rule.host_port}.")
            seen_host_ports.add(binding)
        if rule.target_ip and node_type is not None and node_type != "docker":
            if ipaddress.ip_address(rule.target_ip).is_loopback:
                raise ValueError(
                    "port_forwards target_ip cannot be a loopback address (127.0.0.0/8) for non-Docker nodes."
                )
        normalized_rules.append(rule.model_dump())
    extras["port_forwards"] = normalized_rules


def validate_node_extras(
    extras: Optional[Dict[str, Any]],
    *,
    node_type: Optional[str],
    ethernet: Optional[int] = None,
    second_console: Any = ...,
) -> None:
    if not extras:
        return
    validate_mgmt_options(extras, node_type=node_type, ethernet=ethernet)
    validate_port_forwards(extras, node_type=node_type, second_console=second_console)
    _validate_disks_extras(extras, node_type=node_type)


SUPPORTED_CONSOLE_MODES_BY_TYPE: dict[str, set[str]] = {
    "qemu": {"telnet", "vnc", "ssh", "http", "https"},
    "docker": {"telnet", "vnc", "rdp", "ssh", "http", "https"},
    "iol": {"telnet"},
    "dynamips": {"telnet"},
}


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
    extras: CreateExtras = Field(default_factory=dict)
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
    extras: CreateExtras = Field(default_factory=dict)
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
        validate_node_extras(
            self.extras,
            node_type=self.type,
            ethernet=self.ethernet if "ethernet" in self.model_fields_set else None,
            second_console=self.second_console,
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
    extras: CreateExtras = Field(default_factory=dict)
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
    extras: CreateExtras = Field(default_factory=dict)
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
        validate_node_extras(
            self.extras,
            node_type=self.type,
            ethernet=self.ethernet if "ethernet" in self.model_fields_set else None,
            second_console=self.second_console,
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
    extras: Optional[ConsoleExtras] = None
    placement_host_id: Optional[str] = Field(default=None, max_length=36)
    interface_naming_scheme: InterfaceNamingScheme = None

    @model_validator(mode='after')
    def _check_extras(self):
        validate_node_extras(
            self.extras,
            node_type=None,
            ethernet=self.ethernet,
            second_console=self.second_console if "second_console" in self.model_fields_set else ...,
        )
        return self
