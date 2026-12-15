from typing import Annotated, Any, Dict, Optional, Literal, List
from uuid import UUID

from pydantic import AfterValidator, BaseModel, BeforeValidator, Field, model_validator

from app.schemas.port import PortPosition


ConsoleMode = Literal["telnet", "vnc", "rdp"]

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

SUPPORTED_CONSOLE_MODES_BY_TYPE: dict[str, set[str]] = {
    "qemu": {"telnet", "vnc"},
    "docker": {"telnet", "vnc", "rdp"},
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
    console: Literal["telnet", "vnc", "rdp", "serial"] = "telnet"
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
    console: Optional[Literal["telnet", "vnc", "rdp", "serial"]] = None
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
