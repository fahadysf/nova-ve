"""Assemble stopped nodes and paired appliances in a new, unpublished lab."""
import uuid
from functools import cache
from pathlib import Path
from subprocess import TimeoutExpired
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

from app.schemas.node import ConsoleMode, NodeCreate
from app.schemas.port import PortPosition
from app.services.docker_image_service import DockerImageError, DockerImageService
from app.services.host_net import sandbox_mode
from app.services.lab_service import LabIdExhaustedError, allocate_node_id
from app.services.template_service import TemplateDefinition, TemplateError, TemplateService, _extras_schema_for

Ref = Annotated[str, Field(min_length=1, max_length=100, pattern=r"^[A-Za-z0-9_-]+$")]
Name = Annotated[str, Field(min_length=1, max_length=255, pattern=r"^[^\x00-\x1f\x7f]+$")]


class BuildPortPosition(PortPosition):
    model_config = ConfigDict(extra="forbid")


class BuildInterface(BaseModel):
    model_config = ConfigDict(extra="forbid")

    index: int = Field(ge=0)
    planned_mac: str | None = Field(default=None, pattern=r"^(?:[0-9A-Fa-f]{2}:){5}[0-9A-Fa-f]{2}$")
    port_position: BuildPortPosition | None = None

    @field_validator("planned_mac")
    @classmethod
    def validate_mac(cls, value: str | None) -> str | None:
        if value is None:
            return None
        if int(value[:2], 16) & 1 or value == "00:00:00:00:00:00":
            raise ValueError("planned_mac must be a nonzero unicast address")
        return value.lower()


class BuildNode(BaseModel):
    model_config = ConfigDict(extra="forbid")

    ref: Ref
    name: Name
    type: Literal["qemu", "docker", "iol", "dynamips"]
    template: Name
    image: Name
    left: int = 0
    top: int = 0
    cpu: int | None = Field(default=None, ge=1)
    ram: int | None = Field(default=None, ge=1)
    ethernet: int | None = Field(default=None, ge=0, le=256)
    delay: int = Field(default=0, ge=0)
    icon: str | None = Field(default=None, max_length=255, pattern=r"^[^/\\\x00]*$")
    console: ConsoleMode | None = None
    second_console: ConsoleMode | None = None
    interface_naming_scheme: str | None = Field(default=None, min_length=1, max_length=1024)
    interfaces: list[BuildInterface] = Field(default_factory=list, max_length=256)
    extras: dict[str, str | int] = Field(default_factory=dict, max_length=64)
    # #436: omitted keeps the node on the controller's host, null places it
    # automatically, a host id pins it. Same meaning as node creation.
    placement_host_id: str | None = Field(default=None, max_length=36)


class BuildPairedNode(BaseModel):
    model_config = ConfigDict(extra="forbid")

    ref: Ref
    type: Literal["paired"]
    template: Name
    left: int = 0
    top: int = 0
    name_overrides: dict[str, Name] = Field(default_factory=dict)
    # #436: applies to every child, as for single-node creation.
    placement_host_id: str | None = Field(default=None, max_length=36)


BuildNodeSpec = Annotated[BuildNode | BuildPairedNode, Field(discriminator="type")]


def _validate_media(images_dir: Path, kind: str, image: str) -> None:
    # Template/image selection checks declared compatibility. Some catalogs
    # list declared images even if the corresponding media has been removed.
    if not image:
        raise ValueError("image must be supplied")
    if kind == "docker":
        service = DockerImageService()
        try:
            if sandbox_mode():
                if image not in service.list_marked_image_names():
                    raise ValueError(f"image {image!r} is absent from the sandbox catalog")
            else:
                service.console_hints(image, strict=True)
        except (DockerImageError, OSError, TimeoutExpired) as exc:
            raise ValueError(f"image {image!r}: cannot verify it is installed locally") from exc
        return

    if Path(image).name != image or image in {".", ".."}:
        raise ValueError("image must be a catalog image name")
    if kind == "qemu":
        from app.services.node_runtime_service import iter_qemu_media_candidates

        if any(p.is_file() for iso in (False, True)
               for p in iter_qemu_media_candidates(images_dir, image, iso=iso)):
            return
    elif kind == "iol":
        from app.services.runtime.iol import IolError, IolLauncher

        try:
            root = images_dir / kind
            candidate = IolLauncher.resolve_image({"image": image}, root)
            if candidate.absolute().is_relative_to(root.absolute()):
                return
        except IolError:
            pass
    elif kind == "dynamips":
        from app.services.runtime.dynamips import DynamipsError, DynamipsLauncher

        try:
            DynamipsLauncher._resolve_image_path({"image": image}, images_dir / kind)
            return
        except DynamipsError:
            pass
    raise ValueError(f"image {image!r} is not available locally for {kind}")


def _validate_extras(spec: BuildNode, template) -> None:
    if not spec.extras:
        return
    fields = {f["key"]: f for f in _extras_schema_for(spec.type, template.extras)}
    for key, value in spec.extras.items():
        field = fields.get(key, {})
        if field.get("type") == "select":
            if value not in {option["value"] for option in field["options"]}:
                raise ValueError(f"extras.{key}: choose a value in the template catalog")
        elif field.get("type") == "number":
            if type(value) is not int or value < 0 or value > 2**31 - 1:
                raise ValueError(f"extras.{key}: expected a nonnegative integer")
            if key == "vnc_port" and not 1 <= value <= 65535:
                raise ValueError("extras.vnc_port: port must be between 1 and 65535")
        else:
            raise ValueError(f"extras.{key}: unsupported build option")


def _single_node(data: dict, spec: BuildNode, template: TemplateDefinition, extras: dict) -> int:
    from app.routers import labs

    error = labs._synthetic_paired_child_create_error(template)
    if error:
        raise ValueError(error["message"])
    _validate_extras(spec, template)
    options = spec.model_dump(exclude={"ref", "interfaces"}, exclude_unset=True, exclude_none=True)
    # Resolve the effective primary before checking an explicit secondary.
    options["console"] = spec.console or template.console_type or "telnet"
    if "second_console" in spec.model_fields_set:
        options["second_console"] = spec.second_console
    if "placement_host_id" in spec.model_fields_set:
        options["placement_host_id"] = spec.placement_host_id  # null is automatic placement
    request = NodeCreate(**options)
    error = labs._validate_create_console_request(request, template)
    if error:
        raise ValueError(error)
    refusal = labs._placement_refusal(request)
    if refusal:
        raise ValueError(f"placement_host_id: {refusal['message']}")
    node_id = allocate_node_id(data)
    config = labs._node_create_config(request, template, template_extras=extras)
    node = labs._build_node_payload(
        lab_id=data["id"], node_id=node_id, request=request, template=template,
        name=spec.name, left=spec.left, top=spec.top, config=config,
    )
    if spec.interface_naming_scheme:
        node["interface_naming_scheme"] = spec.interface_naming_scheme
    modified = set()
    for index, iface in enumerate(spec.interfaces):
        if iface.index >= len(node["interfaces"]):
            raise ValueError(f"interfaces[{index}].index: interface {iface.index} does not exist")
        if iface.index in modified:
            raise ValueError(f"interfaces[{index}].index: repeated interface {iface.index}")
        modified.add(iface.index)
        node["interfaces"][iface.index].update(iface.model_dump(exclude={"index"}, exclude_none=True))
    data["nodes"][str(node_id)] = node
    return node_id


def _paired_nodes(data: dict, spec: BuildPairedNode, catalog: TemplateService, validate_media) -> dict[str, int]:
    from app.routers import labs
    from app.services.lab_build_wiring import append_build_link

    paired = catalog.get_paired_user_template(spec.template)
    if paired is None:
        raise ValueError(f"paired template {spec.template!r} was not found")
    reason = catalog.paired_template_invalid_reason(spec.template, paired)
    if reason:
        raise ValueError(reason)
    refusal = labs._placement_refusal(spec)
    if refusal:
        raise ValueError(f"placement_host_id: {refusal['message']}")
    # Same rules as node creation: an explicit host or automatic placement, and
    # a ``same_host`` template keeps its children together.
    placement = {"placement_host_id": spec.placement_host_id} if "placement_host_id" in spec.model_fields_set else {}
    if paired.get("same_host") is True:
        placement["placement_group"] = str(uuid.uuid4())
    children = {}
    for index, child in enumerate(paired["nodes"]):
        if not isinstance(child, dict):
            raise ValueError(f"template child {index} is malformed")
        child_id = str(child.get("id") or f"child-{index}")
        if child_id in children:
            raise ValueError(f"template repeats child identifier {child_id!r}")
        node_id = allocate_node_id(data)
        left, top = labs._node_position(index, spec.left, spec.top, "row")
        name = spec.name_overrides.get(child_id) or child.get("name") or f"{spec.template}-{child_id}"
        node = labs._build_paired_child_payload(
            lab_id=data["id"], node_id=node_id, template_key=spec.template,
            child=child, child_id=child_id, name=name, left=left, top=top,
        )
        validate_media(catalog.images_dir, node["type"], node["image"])
        node.update(placement)
        data["nodes"][str(node_id)] = node
        children[child_id] = (node, child)
    unknown = spec.name_overrides.keys() - children.keys()
    if unknown:
        raise ValueError(f"name_overrides: unknown child {min(unknown)!r}")
    for link in paired["links"]:
        if not isinstance(link, dict):
            raise ValueError("paired template contains a malformed internal link")
        endpoints = []
        for side in ("from", "to"):
            node, child = children[str(link[f"{side}_node"])]
            iface = labs._resolve_iface_index(node, child, link[f"{side}_iface"])
            endpoints.append({"node_id": node["id"], "interface_index": iface})
        append_build_link(data, *endpoints)
    return {f"{spec.ref}.{child_id}": node["id"] for child_id, (node, _) in children.items()}


def build_nodes(data: dict, specs: list[BuildNodeSpec]) -> dict[str, int]:
    """Only mutates the caller's candidate document. Discard it on validation failure."""
    catalog = TemplateService()
    # Catalog validation can scan every installed template and image. Resolve
    # each distinct selection once within this build.
    validate_template = cache(catalog.validate_node_request)
    validate_media = cache(_validate_media)
    template_extras = cache(catalog.template_extras)
    refs = {}
    seen = set()
    for index, spec in enumerate(specs):
        try:
            if spec.ref in seen:
                raise ValueError(f"duplicate node ref {spec.ref!r}")
            seen.add(spec.ref)
            if isinstance(spec, BuildPairedNode):
                refs.update(_paired_nodes(data, spec, catalog, validate_media))
            else:
                template = validate_template(spec.type, spec.template, spec.image)
                validate_media(catalog.images_dir, spec.type, spec.image)
                extras = template_extras(spec.type, spec.template)
                refs[spec.ref] = _single_node(data, spec, template, extras)
        except (ValueError, TemplateError, LabIdExhaustedError) as exc:
            raise ValueError(f"nodes[{index}] ({spec.ref}): {exc}") from exc
    return refs


def validate_build_macs(data: dict) -> None:
    """Validate explicit MACs on each authored network, including implicit bridges."""
    used = {}
    for link in data["links"]:
        a, b = link["from"], link["to"]
        if "node_id" in b:
            a, b = b, a
        if "node_id" not in a or "network_id" not in b:
            continue
        node = data["nodes"][str(a["node_id"])]
        interface = node["interfaces"][a["interface_index"]]
        mac = interface.get("planned_mac")
        if mac:
            key = b["network_id"], mac.lower()
            name = f"{node['name']} interface {a['interface_index']}"
            if key in used:
                raise ValueError(f"link {link['id']}: {name} and {used[key]} share MAC {mac} on network {key[0]}")
            used[key] = name
