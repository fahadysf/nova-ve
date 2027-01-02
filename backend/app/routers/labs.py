# Copyright (c) 2026 Fahad Yousuf <fahadysf@gmail.com>
# SPDX-License-Identifier: Apache-2.0

import asyncio
import copy
import hashlib
import ipaddress
import json
import logging
import os
import re
import shutil
import subprocess
import tempfile
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable, Iterable
from contextlib import AsyncExitStack, asynccontextmanager, contextmanager
from contextvars import ContextVar
from functools import partial
from pathlib import Path
from typing import Annotated, Any
from urllib.parse import quote

from fastapi import APIRouter, Body, Depends, File, Form, Header, Query, Request, UploadFile
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, JSONResponse, PlainTextResponse, RedirectResponse, Response, StreamingResponse
from pydantic import BaseModel, ConfigDict, Field, field_validator
from starlette.background import BackgroundTask
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.concurrency import run_in_threadpool

from app.database import get_db
from app.models.lab import LabMeta
from app.config import get_settings
from app.dependencies import get_current_user, may_act_as_admin, require_permitted_destination
from app.routers.folders import _find_account, _scoped_folder_path
from app.schemas.lab import LabMetaCreate, LabMetaUpdate, LabMoveRequest, LabRenameRequest, OwnerTransferRequest
from app.schemas.lab_operations import (
    LAB_IDENTITY_MESSAGE,
    LAB_IDENTITY_REASON,
    ExpectedLabId,
    lab_identity_matches,
)
from app.schemas.network import NetworkCreate, NetworkUpdate
from app.schemas.node import (
    NodeBatchCreate,
    NodeCreate,
    NodeFromPairedTemplate,
    NodeFromTemplate,
    NodeUpdate,
    validate_console_mode_for_type,
    validate_second_console_mode_for_type,
)
from app.schemas.user import UserRead
from app.services.async_utils import notify_after_mutation, run_mutation, wait_for_mutation
from app.services.guacamole_db_service import (
    GuacamoleDatabaseError,
    GuacamoleDatabaseService,
    forget_passwords_later,
)
from app.services.console_recording import (
    ASSISTANT_FOLDER,
    lab_recordings_sidecar,
    attachment_problem,
    get_console_recorder,
    lab_recordings_dir,
    recording_lab_id,
)
from app.services.docker_image_service import DockerImageError
from app.services import audit_service, console_logins
from app.services.html5_service import Html5SessionError, Html5SessionService, terminal_color_scheme
from app.services.folder_service import account_folder
from app.services.lab_annotations import read_annotations
from app.services.lab_authoring import AuthoringError, canonical_lab_file
from app.services.lab_lock import LabLockTimeout, lab_lock_async
from app.services.lab_paths import find_runtime_lab_path, lab_identity, publish_runtime_event, read_canonical_lab
from app.services.lab_relocation import follow_moved_labs, relocation_lab_id, require_labs_stopped
from app.services.mac_address import is_unicast_mac
from app.services.node_settings import (
    NODE_FIELDS_EDITABLE_WHILE_RUNNING,
    NODE_FIELDS_EDITABLE_WHILE_STOPPED,
    NodeSettingsRefusal,
    check_node_settings,
    planned_mac_collision,
)
from app.services.lab_service import (
    keep_ids_retired,
    HIGH_WATER_FIELDS,
    LEGACY_SCHEMA_ERROR,
    LabAccessDenied,
    LabIdExhaustedError,
    LabMembershipPathError,
    LabService,
    _lab_file_path,
    _labs_dir,
    _normalize_relative_lab_path,
    _safe_lab_filename,
    allocate_network_id,
    allocate_node_id,
    bind_authorized_lab,
    build_relative_lab_path,
    check_authorized_lab_identity,
    lab_membership_lock,
    locked_lab_async,
)
from app.services.link_service import (
    _recompute_mac_registry,
    collect_implicit_orphans,
    remove_implicit_bridges,
)
from app.services.network_service import NetworkServiceError, network_service
from app.services.node_catalog_service import NodeCatalogService
from app.services.cloud_inventory_service import SharedCloudReferenceError
from app.services.shared_network_service import (
    assert_no_external_members_for_scope,
    patch_violation,
)
from app.services.node_runtime_service import NodeRuntimeError, NodeRuntimeService, resolve_template_disk_bus
from app.services.node_config_backup import ConfigBackupError, _ARCHIVE_NAME_RE
from app.services.cluster.protocol import ACTIVE_STATES, ClusterError
from app.services.cluster.registry import cluster_registry
from app.services.cluster.service import StartView, cluster_service
from app.services.resource_quota import ResourceQuotaError, resource_quota_service
from app.services.template_service import (
    DEFAULT_PORTS_PER_BAY,
    DYNAMIPS_ETHERNET_ONLY,
    TemplateError,
    TemplateService,
    _custom_icon_filename,
    _icon_filename_for,
    _validate_interface_naming,
    dynamips_nvram_size,
    dynamips_port_layout,
    normalize_paired_child_kind,
    paired_child_iface_index,
    paired_dynamips_config,
    render_interface_name,
)
from app.services.ws_hub import ws_hub

from app.openapi import COMMON_RESPONSES

_logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/labs", tags=["labs"], responses=COMMON_RESPONSES)


class LegacyLabSchemaError(ValueError):
    """Raised when a v1 lab.json is read; converted to HTTP 422."""

    def __init__(self, lab_path: str):
        super().__init__(f"{LEGACY_SCHEMA_ERROR} (lab_path={lab_path})")
        self.lab_path = lab_path


def _legacy_schema_response(error: LegacyLabSchemaError) -> dict:
    return {
        "code": 422,
        "status": "fail",
        "message": LEGACY_SCHEMA_ERROR,
        "lab_path": error.lab_path,
    }


def _json_error(status_code: int, content: dict) -> JSONResponse:
    return JSONResponse(status_code=status_code, content=content)


def _id_exhausted_response(exc: LabIdExhaustedError) -> JSONResponse:
    """The lab has used every id of a kind the host layer can name (#332)."""
    return _json_error(exc.code, {"code": exc.code, "status": "fail", "message": exc.message})


NODE_CREATE_FIELDS = [
    "template",
    "image",
    "name_prefix",
    "count",
    "icon",
    "cpu",
    "ram",
    "ethernet",
    "console",
    "delay",
    "extras",
]
NODE_EDIT_FIELDS = [
    "name",
    "icon",
    "image",
    "cpu",
    "ram",
    "ethernet",
    "console",
    "delay",
    "extras",
]


def _console_password_changes(extras: dict | None) -> dict[str, Any]:
    """The password changes a node edit asks for; an absent or empty key leaves a password as it is."""
    extras = extras or {}
    changes = {}
    for key in console_logins.CONSOLE_PASSWORDS:
        if extras.get(f"clear_{key}"):
            changes[key] = ""
        elif extras.get(key):
            changes[key] = extras[key]
    return changes


def _sync_console_password_flags(extras: dict, saved: dict[str, str]) -> None:
    """Drop the write-only password keys and let the ``has_*`` flags equal the vault."""
    for key in console_logins.CONSOLE_PASSWORDS:
        extras.pop(key, None)
        extras.pop(f"clear_{key}", None)
        if saved.get(key):
            extras[f"has_{key}"] = True
        else:
            extras.pop(f"has_{key}", None)


def _forget_console_credentials(lab_id: str, nodes: Iterable[dict]) -> None:
    """Forget the console credentials saved for these nodes, as the nodes themselves go away."""
    for node in nodes:
        if (uuid := _node_identity(node)[2]):
            console_logins.forget_node(lab_id, str(uuid))


def _build_node_catalog(*, discover_docker_images: bool = True) -> dict:
    catalog = TemplateService().build_node_catalog(
        strict_docker=True, discover_docker_images=discover_docker_images,
    )
    catalog["create_fields"] = NODE_CREATE_FIELDS
    catalog["edit_fields"] = NODE_EDIT_FIELDS
    catalog["runtime_editability"] = {
        "always": sorted(NODE_FIELDS_EDITABLE_WHILE_RUNNING),
        "stopped_only": sorted(NODE_FIELDS_EDITABLE_WHILE_STOPPED),
        "immutable": ["type", "template", "uuid"],
    }
    return catalog


def _build_partial_node_catalog(error: Exception) -> dict | None:
    if isinstance(error, (DockerImageError, subprocess.TimeoutExpired)):
        return _build_node_catalog(discover_docker_images=False)
    return None


async def _publish_node_catalog_updated(generation: int) -> None:
    await ws_hub.notify_catalog_updated(generation)


node_catalog_service = NodeCatalogService(
    _build_node_catalog,
    build_degraded=_build_partial_node_catalog,
    on_updated=_publish_node_catalog_updated,
)


def _node_catalog_cache_key() -> tuple[str, str, str]:
    service = TemplateService()
    return (
        str(service.templates_dir),
        str(service.user_templates_dir or ""),
        str(service.images_dir),
    )


def _read_lab_data(lab_path: str) -> dict:
    try:
        return LabService.read_lab_json_static(lab_path)
    except ValueError as exc:
        message = str(exc)
        if message.startswith(LEGACY_SCHEMA_ERROR):
            raise LegacyLabSchemaError(lab_path) from exc
        raise


@asynccontextmanager
async def _locked_lab(lab_path: str):
    """Hold the lab's ``lab_lock`` and yield ``(lab, None)``, read inside it (#328).

    Yields ``(None, response)`` when the lab cannot be read. Every route that
    changes a lab file writes through this, so the change is applied to the
    file as it is now and no other writer lands between the read and the
    write. Keep awaits that need the lab's lock out of the body.
    """
    async with AsyncExitStack() as stack:
        lab = error = None
        try:
            lab = await stack.enter_async_context(
                locked_lab_async(lab_path, reader=_read_lab_data)
            )
        except LegacyLabSchemaError as exc:
            error = _legacy_schema_response(exc)
        except FileNotFoundError:
            error = {"code": 404, "status": "fail", "message": "Lab does not exist (60038)."}
        yield lab, error


def _lab_revision(data: dict) -> int:
    """Machine-owned optimistic-concurrency revision (#245)."""
    meta = data.get("meta")
    if not isinstance(meta, dict):
        return 0
    try:
        return int(meta.get("revision") or 0)
    except (TypeError, ValueError):
        return 0


def _if_match_mismatch(request: Request, data: dict) -> int | None:
    """Server revision when an If-Match precondition fails, else None.

    An absent header means no precondition — backward compatible with
    older clients. Direct unit-test callers may pass a stub request with
    an empty headers mapping.
    """
    expected = request.headers.get("if-match")
    if expected is None:
        return None
    expected = expected.strip().strip('"')
    current = _lab_revision(data)
    if expected != str(current):
        return current
    return None


def _user_root(current_user: UserRead) -> str:
    if getattr(current_user, "role", "admin") == "admin":
        return ""
    return getattr(current_user, "folder", "/").strip().replace("\\", "/").strip("/")


def _scoped_lab_path(current_user: UserRead, raw_path: str, treat_as_absolute: bool) -> str:
    normalized = raw_path.strip().replace("\\", "/").strip("/")
    # #327: the prefix checks below compare strings, so a ``..`` segment
    # could pass them and only fail later at the file layer. Refuse it here.
    if ".." in normalized.split("/"):
        raise PermissionError("Access denied.")
    # #285: /Shared is a real read-write space for every authenticated user,
    # resolved at the labs root — never prefixed into a scoped user's root.
    if normalized == "Shared" or normalized.startswith("Shared/"):
        return normalized
    root = _user_root(current_user)
    if not root:
        return normalized

    if not normalized:
        return root

    if normalized == root or normalized.startswith(f"{root}/"):
        return normalized

    if treat_as_absolute or raw_path.strip().startswith("/"):
        raise PermissionError("Access denied.")

    return f"{root}/{normalized}"


def lab_access_denied_handler(_request: Request, _exc: LabAccessDenied) -> JSONResponse:
    return JSONResponse(
        status_code=403,
        content={"code": 403, "status": "fail", "message": "Access denied."},
    )


def _existing_lab_path(raw_path: str) -> str:
    """Return the canonical path used for both access and lab storage."""
    try:
        normalized = _normalize_relative_lab_path(raw_path)
        if normalized != _normalize_relative_lab_path(normalized):
            raise PermissionError("Access denied.")
        root = _labs_dir()
        candidate = root / normalized
        resolved = candidate.resolve()
    except (ValueError, OSError, RuntimeError) as exc:
        raise PermissionError("Access denied.") from exc
    if resolved != candidate:
        raise PermissionError("Access denied.")
    return normalized


def can_access_lab(user: UserRead, path: str, owner: str | None) -> bool:
    """Decide access to a canonical lab path using its registered owner."""
    return (
        getattr(user, "role", None) == "admin"
        or path.startswith("Shared/")
        or (owner is not None and owner == user.username)
    )


async def _authorize_lab(user: UserRead, raw_path: str, db: AsyncSession) -> tuple[str, str | None]:
    try:
        path = await asyncio.to_thread(_existing_lab_path, raw_path)
    except PermissionError as exc:
        raise LabAccessDenied(str(exc)) from exc
    if not can_access_lab(user, path, None):
        lab = await LabService(db).get_lab_by_filename(path)
        if lab is None or not can_access_lab(user, path, lab.owner):
            raise LabAccessDenied("Access denied.")
        return path, str(getattr(lab, "id", None) or "") or None
    return path, None


async def authorize_lab_access(user: UserRead, raw_path: str, db: AsyncSession) -> str:
    """Authorize against the registered owner or the top-level Shared folder."""
    path, _ = await _authorize_lab(user, raw_path, db)
    return path


def _shared_lab_identity(path: str) -> str | None:
    root = _labs_dir()
    return lab_identity(read_canonical_lab(root, root / path))


async def require_lab_access(
    lab_path: str,
    current_user: UserRead = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> AsyncIterator[str]:
    """Refuse lab access before a route can read its contents or touch the host."""
    path, lab_id = await _authorize_lab(current_user, lab_path, db)
    if current_user.role == "admin":
        yield path
        return
    if path.startswith("Shared/"):
        lab_id = await asyncio.to_thread(_shared_lab_identity, path)
    elif not lab_id:
        raise LabAccessDenied("Access denied.")
    with bind_authorized_lab(path, lab_id):
        yield path


LAB_ACCESS = Depends(require_lab_access)


def _can_open_lab(current_user: UserRead, lab_path: str) -> bool:
    """Permit conflict details only when access can be verified without the DB."""
    try:
        path = _existing_lab_path(lab_path)
    except PermissionError:
        return False
    return can_access_lab(current_user, path, None)


def _console_relay_needed() -> bool:
    """Whether an HTML5 telnet launch goes through the recording relay.

    The relay carries recordings and console snippets. Snippets can run on
    any supported telnet console. A console takes the direct path when both
    features are disabled.
    """
    settings = get_settings()
    return bool(
        getattr(settings, "RECORDINGS_ENABLED", True) or getattr(settings, "CONSOLE_SNIPPETS_ENABLED", True)
    )


def _recording_lab_file(scoped_path: str) -> Path:
    lab_file = _lab_file_path(scoped_path)
    expected = get_settings().LABS_DIR.resolve() / _normalize_relative_lab_path(scoped_path)
    if lab_file != expected:
        raise PermissionError("Access denied.")
    return lab_file


def _default_interfaces(
    node_type: str,
    ethernet_count: int,
    interface_naming_scheme: str | None = None,
    template_interface_naming: dict | None = None,
) -> list[dict]:
    """Generate default interface list for a node.

    Priority (highest first):
    1. ``interface_naming_scheme`` — node-level override (US-105)
    2. Template-level format string or explicit names
    3. Neutral ``eth{n}`` fallback
    """
    interfaces = []
    template_naming = template_interface_naming or {}
    explicit_names = template_naming.get("explicit")
    for index in range(ethernet_count):
        if interface_naming_scheme and interface_naming_scheme.strip():
            name = render_interface_name(interface_naming_scheme, index)
        elif "format" in template_naming:
            name = render_interface_name(
                template_naming["format"], index, template_naming.get("ports_per_bay", DEFAULT_PORTS_PER_BAY)
            )
        elif (
            isinstance(explicit_names, list)
            and index < len(explicit_names)
            and isinstance(explicit_names[index], str)
        ):
            name = explicit_names[index]
        else:
            name = f"eth{index}"
        interfaces.append({
            "index": index,
            "name": name,
            "planned_mac": None,
            "port_position": None,
            "network_id": 0,
        })
    return interfaces


def _resize_interfaces(
    existing: list[dict],
    node_type: str,
    ethernet_count: int,
    interface_naming_scheme: str | None = None,
    template_interface_naming: dict | None = None,
    *,
    rename_existing: bool = False,
) -> list[dict]:
    """Resize a node's interface list, keeping the stored names and links.

    Added interfaces are named like new ones (node scheme, then template
    naming). A node whose kept interfaces are all the neutral ``eth{n}`` names,
    while its naming would name them differently, predates that naming; its
    added interfaces stay ``eth{n}``, so the node keeps one scheme.

    When ``rename_existing`` is true (because the user explicitly changed or
    cleared ``interface_naming_scheme``), every interface gets its newly
    rendered name while preserving links, planned MACs, and port positions.
    """
    kept = existing[:ethernet_count]
    resized = _default_interfaces(
        node_type, ethernet_count, interface_naming_scheme, template_interface_naming
    )
    if not rename_existing:
        neutral = [f"eth{index}" for index in range(len(kept))]
        if (
            kept
            and [interface.get("name") for interface in kept] == neutral
            and [interface["name"] for interface in resized[: len(kept)]] != neutral
        ):
            resized = _default_interfaces(node_type, ethernet_count)
    for index, interface in enumerate(kept):
        if not rename_existing:
            resized[index]["name"] = interface.get("name", resized[index]["name"])
        resized[index]["network_id"] = interface.get("network_id", 0)
        if "planned_mac" in interface:
            resized[index]["planned_mac"] = interface.get("planned_mac")
        if "port_position" in interface:
            resized[index]["port_position"] = interface.get("port_position")
    return resized


def _resize_node_interfaces(node: dict, *, rename_existing: bool = False) -> list[dict]:
    """:func:`_resize_interfaces` for a stored node, named by its own template."""
    existing = node.get("interfaces") or []
    count = int(node.get("ethernet", 0))
    template_naming: dict = {}
    if count > len(existing) or rename_existing:
        try:
            template_naming = TemplateService().interface_naming(node.get("type", "qemu"), node.get("template"))
        except TemplateError:
            pass  # the template was deleted; fall back to eth{n}
    return _resize_interfaces(
        existing,
        node.get("type", "qemu"),
        count,
        node.get("interface_naming_scheme"),
        template_naming,
        rename_existing=rename_existing,
    )


def _first_mac_for_node(lab_id: str, node_id: int) -> str:
    """Default first MAC, distinct per (lab, node).

    #319: the lab hash keeps same-numbered nodes of different labs apart when
    they meet on a shared network. The last octet is left for the NIC index.
    """
    digest = hashlib.blake2b(str(lab_id).encode("utf-8"), digest_size=2).digest()
    return (
        f"50:{digest[0]:02x}:{digest[1]:02x}:"
        f"{node_id & 0xFF:02x}:{(node_id >> 8) & 0xFF:02x}:00"
    )


_MAC_RE = re.compile(r"[0-9A-Fa-f]{2}(:[0-9A-Fa-f]{2}){5}")


def _apply_first_mac_edit(before: dict, node: dict) -> None:
    """Make an edited first MAC take effect (#319).

    Boot reads the top-level ``firstmac`` stamped at creation; the dialog edits
    ``extras.firstmac``. Addresses nova-ve derived from the old value are
    cleared so they are derived again.
    """
    if node.get("type") != "qemu":
        return
    old_extras = before.get("extras") if isinstance(before.get("extras"), dict) else {}
    new_extras = node.get("extras") if isinstance(node.get("extras"), dict) else {}
    new_mac = new_extras.get("firstmac")
    if not new_mac or new_mac == old_extras.get("firstmac"):
        return
    old_mac = before.get("firstmac") or old_extras.get("firstmac")
    node["firstmac"] = str(new_mac).lower()
    for index, interface in enumerate(node.get("interfaces") or []):
        planned = interface.get("planned_mac") if isinstance(interface, dict) else None
        if not planned or not _MAC_RE.fullmatch(str(old_mac or "")):
            continue
        if str(planned).lower() == NodeRuntimeService._mac_for_index(str(old_mac), index).lower():
            interface["planned_mac"] = None


def _html5_launcher_url(lab_path: str, node_id: int) -> str:
    quoted_path = quote(lab_path.strip("/"), safe="/")
    return f"/api/labs/{quoted_path}/nodes/{node_id}/html5"


def _node_identity(node: dict) -> tuple:
    """Fields that tell a node from a later one that reused its id.

    Edits do not change them; ``uuid`` is random per QEMU node.
    """
    extras = node.get("extras") if isinstance(node.get("extras"), dict) else {}
    return (node.get("type"), node.get("template"), node.get("uuid") or extras.get("uuid"))


def _node_is_running(lab_data: dict, node_id: int) -> bool:
    lab_id = str(lab_data.get("id", "")).strip()
    if not lab_id:
        return False
    node = lab_data.get("nodes", {}).get(str(node_id))
    if not node:
        return False
    # A node being started, or possibly running somewhere, is not editable.
    entry = cluster_registry.get(lab_id, node_id)
    if entry and entry["state"] in ACTIVE_STATES and (
        entry["state"] != "running" or cluster_registry.target(entry) != cluster_registry.local_id
    ):
        return True
    enriched = NodeRuntimeService().enrich_node(lab_id, node_id, node)
    return int(enriched.get("status", 0)) == 2


def _validate_node_update_request(node: dict, request: NodeUpdate, node_running: bool) -> str | None:
    # The rules live in ``node_settings`` so an authored edit batch applies the same ones.
    try:
        check_node_settings(node, request.model_dump(exclude_unset=True), node_running=node_running)
    except NodeSettingsRefusal as exc:
        return str(exc)
    return None


def _node_position(index: int, left: int, top: int, placement: str) -> tuple[int, int]:
    if placement == "row":
        return left + (index * 180), top

    columns = 4
    return left + ((index % columns) * 180), top + ((index // columns) * 140)


def _node_create_config(
    request: NodeCreate | NodeBatchCreate, template, *, template_extras: dict | None = None,
) -> tuple[int, dict]:
    ethernet = request.ethernet if "ethernet" in request.model_fields_set else template.ethernet
    if template_extras is None:
        template_extras = TemplateService().template_extras(request.type, request.template)
    extras = {**template_extras, **request.extras}
    if request.type == "qemu" and "disk_bus" not in (request.extras or {}):
        # A bus the template itself declares is only a fallback (#741): an image
        # whose boot-disk file name carries a canonical bus prefix wins, while
        # the schema-default VirtIO (not declared by the template) is untouched.
        pinned_bus = (getattr(template, "raw", None) or {}).get("disk_bus")
        if pinned_bus is None:
            pinned_bus = (getattr(template, "extras", None) or {}).get("disk_bus")
        if pinned_bus is not None:
            image_name = str(request.image or (getattr(template, "raw", None) or {}).get("image") or "")
            extras["disk_bus"] = resolve_template_disk_bus(
                TemplateService().images_dir, image_name, pinned_bus
            )
    if request.type == "dynamips":
        platform = str(template_extras.get("platform") or "c7200").lower()
        if str(extras.get("platform") or platform).lower() != platform:
            raise TemplateError("Choose a template and image for the desired Dynamips platform.")
        extras["platform"] = platform
        extras[DYNAMIPS_ETHERNET_ONLY] = True
        dynamips_nvram_size(extras)
        ethernet = len(dynamips_port_layout(extras))
    return ethernet, extras


def _validate_dynamips_edit(data: dict, node: dict, extras: dict) -> int | None:
    existing = node.get("extras") or {}
    if str(extras.get("platform") or "c7200").lower() != str(existing.get("platform") or "c7200").lower():
        raise TemplateError("Choose a new template and image to change the Dynamips platform.")
    if extras.get("nvram") != existing.get("nvram"):
        dynamips_nvram_size(extras)
    layout_fields = {key for key in existing.keys() | extras.keys() if re.fullmatch(r"slot[0-9]+", key)}
    extras.pop(DYNAMIPS_ETHERNET_ONLY, None)
    if existing.get(DYNAMIPS_ETHERNET_ONLY) is True:
        extras[DYNAMIPS_ETHERNET_ONLY] = True
    if all(existing.get(key) == extras.get(key) for key in layout_fields):
        return None

    extras[DYNAMIPS_ETHERNET_ONLY] = True
    new_ports = dynamips_port_layout(extras)
    connected = {
        int(end.get("interface_index", 0))
        for link in data.get("links") or []
        for end in (link.get("from") or {}, link.get("to") or {})
        if end.get("node_id") is not None and int(end["node_id"]) == int(node["id"])
    }
    if connected:
        old_ports = dynamips_port_layout(existing, validate_slots=False)
        for index in sorted(connected):
            if index < 0 or index >= min(len(old_ports), len(new_ports)) or old_ports[index] != new_ports[index]:
                raise TemplateError(f"Disconnect interface {index} before changing its Dynamips slot binding.")
    return len(new_ports)


def _build_node_payload(
    *,
    lab_id: str = "",
    node_id: int,
    request: NodeCreate | NodeBatchCreate,
    template,
    name: str,
    left: int,
    top: int,
    config: tuple[int, dict] | None = None,
) -> dict:
    provided_fields = request.model_fields_set
    ethernet, extras = config if config is not None else _node_create_config(request, template)
    merged_extras = dict(extras)
    icon = request.icon
    if icon is None:
        # An empty override follows the template's current custom artwork.
        icon = "" if getattr(template, "custom_icon", None) else _icon_filename_for(template.icon_type)

    if request.type == "qemu":
        if not merged_extras.get("uuid"):
            merged_extras["uuid"] = str(uuid.uuid4())
        if not merged_extras.get("firstmac"):
            merged_extras["firstmac"] = _first_mac_for_node(lab_id, node_id)

    payload = {
        "id": node_id,
        "name": name,
        "type": request.type,
        "template": request.template,
        "image": request.image,
        "console": request.console if "console" in provided_fields else template.console_type,
        "second_console": _second_console_mode_from_create_request(request, template),
        "status": 0,
        "delay": request.delay if "delay" in provided_fields else 0,
        "cpu": request.cpu if "cpu" in provided_fields else template.cpu,
        "ram": request.ram if "ram" in provided_fields else template.ram,
        "ethernet": ethernet,
        "cpulimit": template.cpulimit,
        "uuid": merged_extras.get("uuid") if request.type == "qemu" else None,
        "firstmac": merged_extras.get("firstmac") if request.type == "qemu" else None,
        "left": left,
        "top": top,
        "icon": icon,
        "width": "0",
        "config": False,
        "config_list": [],
        "sat": 0,
        "computed_sat": 0,
        "interfaces": _default_interfaces(
            request.type,
            ethernet,
            interface_naming_scheme=getattr(request, "interface_naming_scheme", None),
            template_interface_naming=dict(template.interface_naming or {}),
        ),
        "extras": merged_extras,
    }
    if "placement_host_id" in provided_fields:
        payload["placement_host_id"] = request.placement_host_id
    return payload


def _placement_refusal(request, node: dict | None = None, lab_id: str = "") -> dict | None:
    """Why a requested placement cannot be saved, as an error envelope."""
    if "placement_host_id" not in request.model_fields_set:
        return None
    wanted = request.placement_host_id
    if wanted is None:
        return None
    if cluster_registry.loaded and wanted not in cluster_registry.hosts:
        return ClusterError("pinned_host_unavailable", "That compute host is not enrolled.", status=400).envelope()
    if node is not None and wanted != node.get("placement_host_id"):
        entry = cluster_registry.get(lab_id, int(node.get("id", 0)))
        holder = cluster_registry.target(entry) if entry else None
        if holder and holder != wanted:
            return ClusterError(
                "data_pinned",
                f"This node's disk or runtime is on {cluster_registry.host_name(holder)}. "
                "Wipe the node before placing it elsewhere.",
            ).envelope()
    return None


def _console_mode_from_create_request(request: NodeCreate | NodeBatchCreate, template) -> str:
    if "console" in request.model_fields_set:
        return str(request.console)
    return str(template.console_type or "telnet")


def _second_console_mode_from_create_request(request: NodeCreate | NodeBatchCreate, template) -> str | None:
    if "second_console" in request.model_fields_set:
        return request.second_console
    return getattr(template, "second_console", None) or None


def _validate_create_console_request(request: NodeCreate | NodeBatchCreate, template) -> str | None:
    try:
        validate_console_mode_for_type(
            str(request.type),
            _console_mode_from_create_request(request, template),
        )
        validate_second_console_mode_for_type(
            str(request.type),
            _console_mode_from_create_request(request, template),
            _second_console_mode_from_create_request(request, template),
        )
    except ValueError as exc:
        return str(exc)
    return None


def _synthetic_paired_child_create_error(template) -> dict | None:
    if template.paired_parent is None:
        return None
    return {
        "code": 400,
        "status": "fail",
        "message": (
            f"Template {template.key!r} is a synthetic per-child entry "
            f"of paired template {template.paired_parent!r}; "
            "use POST /api/labs/{lab_path}/nodes/from-paired-template with "
            f"template_key={template.paired_parent!r} instead (see #206)."
        ),
    }


def _new_lab_filename(current_user: UserRead, request: LabMetaCreate) -> str:
    requested_path = request.path or ""
    scoped = _scoped_lab_path(current_user, requested_path, treat_as_absolute=False)
    filename = build_relative_lab_path(
        request.name, path=scoped, filename=request.filename,
        path_is_folder=not requested_path.strip().strip("/\\"),
    )
    parent = filename.rpartition("/")[0]
    if _scoped_folder_path(current_user, parent, treat_as_absolute=True) != parent:
        raise PermissionError("Access denied.")
    return filename


@router.post("/")
async def create_lab(
    request: LabMetaCreate,
    current_user: UserRead = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
    http_request: Request = None,
):
    lab_service = LabService(db)
    try:
        filename = _new_lab_filename(current_user, request)
        if http_request is not None:
            require_permitted_destination(http_request, filename)
        async with lab_membership_lock(filename):
            lab, cancelled = await wait_for_mutation(asyncio.create_task(lab_service.create_lab(
                owner=current_user.username,
                name=request.name,
                filename=filename,
                locked=True,
                author=request.author,
                description=request.description,
                body=request.body,
                version=request.version,
                scripttimeout=request.scripttimeout,
                countdown=request.countdown,
                linkwidth=request.linkwidth,
                grid=request.grid,
                lock=request.lock,
                sat=request.sat,
            )))
    except ValueError:
        return _json_error(400, {"code": 400, "status": "fail", "message": "Invalid or absent lab path."})
    except FileExistsError as e:
        return {
            "code": 400,
            "status": "fail",
            "message": str(e),
        }
    except PermissionError as e:
        return {
            "code": 403,
            "status": "fail",
            "message": str(e),
        }

    await notify_after_mutation(
        audit_service.record(
            "lab.create",
            actor=current_user.username,
            target_type="lab",
            target_id=lab.path,
            target_name=lab.name,
            lab_path=lab.path,
            lab_name=lab.name,
        ),
        cancelled,
    )
    return {
        "code": 200,
        "status": "success",
        "message": "Lab has been created (60021).",
        "data": {
            "id": str(lab.id),
            "filename": lab.filename,
            "name": lab.name,
            "path": lab.path,
            "owner": lab.owner,
            "author": lab.author,
            "description": lab.description,
            "body": lab.body,
            "version": lab.version,
            "scripttimeout": lab.scripttimeout,
            "countdown": lab.countdown,
            "linkwidth": lab.linkwidth,
            "grid": lab.grid,
            "lock": lab.lock,
            "sat": request.sat,
        },
    }


@router.get(
    "/{lab_path:path}/bundle",
    dependencies=[LAB_ACCESS],
    summary="Export a lab bundle with its platform-held configuration artifacts",
)
async def export_lab_bundle_route(
    lab_path: str,
    current_user: UserRead = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Download the lab JSON plus NVRAM snapshots, config backups and #438 records (#696)."""
    from app.services.lab_bundle import LabBundleError, export_lab_bundle

    try:
        scoped_path = _existing_lab_path(lab_path)
        data = await run_in_threadpool(_read_lab_data, scoped_path)
        await cluster_service.require_state(db)
        bundle_path, manifest = await run_in_threadpool(
            export_lab_bundle,
            scoped_path,
            data,
            service=NodeRuntimeService(),
            lab_file=_lab_file_path(scoped_path),
        )
    except LegacyLabSchemaError as exc:
        return _legacy_schema_response(exc)
    except (FileNotFoundError, NotADirectoryError, IsADirectoryError):
        return _json_error(404, {"code": 404, "status": "fail", "message": "Lab does not exist (60038)."})
    except PermissionError:
        return _json_error(403, {"code": 403, "status": "fail", "message": "Access denied."})
    except LabBundleError as exc:
        return _json_error(exc.status, {"code": exc.status, "status": "fail", "message": str(exc)})
    except ClusterError as exc:
        return exc.envelope()

    try:
        await audit_service.record(
            "lab.bundle_export",
            actor=current_user.username,
            target_type="lab",
            target_id=data.get("id"),
            target_name=(data.get("meta") or {}).get("name"),
            lab_path="/" + scoped_path,
            lab_name=(data.get("meta") or {}).get("name"),
            detail={
                "lab_id": data.get("id"),
                "artifact_count": len(manifest["artifacts"]),
                "nodes": manifest["lab"]["nodes"],
                "lab_sha256": manifest["lab"]["sha256"],
            },
        )
    except Exception:
        bundle_path.unlink(missing_ok=True)
        raise
    slug = re.sub(r"[^A-Za-z0-9._-]+", "-", Path(scoped_path).stem).strip("-") or "lab"
    return FileResponse(
        bundle_path,
        media_type="application/gzip",
        filename=f"{slug}-bundle.tar.gz",
        background=BackgroundTask(bundle_path.unlink, missing_ok=True),
    )


@router.post(
    "/import-bundle",
    summary="Import a lab bundle with its platform-held configuration artifacts",
)
async def import_lab_bundle_route(
    http_request: Request,
    file: UploadFile = File(...),
    path: str = Form(""),
    name: str = Form(""),
    current_user: UserRead = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Validate and import a ``.tar.gz`` lab bundle as a fresh lab (#696)."""
    from app.services.lab_bundle import LabBundleError, import_lab_bundle

    base_name = (name or Path(file.filename or "imported.json").stem.replace("-bundle", "")).strip() or "Imported lab"
    try:
        filename = _new_lab_filename(current_user, LabMetaCreate(name=base_name, path=path))
        require_permitted_destination(http_request, filename)
    except ValueError:
        return _json_error(400, {"code": 400, "status": "fail", "message": "Invalid destination lab path."})
    except PermissionError as exc:
        return _json_error(403, {"code": 403, "status": "fail", "message": str(exc)})

    upload_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(prefix=".bundle-upload-", suffix=".tar.gz", delete=False) as tmp:
            upload_path = Path(tmp.name)
            total = 0
            while chunk := await file.read(1024 * 1024):
                total += len(chunk)
                if total > 512 * 1024 * 1024:
                    return _json_error(413, {"code": 413, "status": "fail", "message": "The bundle exceeds the maximum upload size."})
                tmp.write(chunk)
        from app.routers import lab_build

        principal = getattr(http_request.state, "api_token", None)
        allow_external = principal is None or ("admin" in principal.scopes and principal.lab_prefix is None)
        result = await import_lab_bundle(
            upload_path,
            db=db,
            user=current_user,
            destination_path=filename,
            name=base_name,
            allow_external=allow_external,
            preflight=lab_build._preflight_service_hosts,
        )
    except LabBundleError as exc:
        return _json_error(exc.status, {"code": exc.status, "status": "fail", "message": str(exc)})
    except (HostNetError, HostNetInstanceIdMissing):
        return _json_error(503, {"code": 503, "status": "fail", "message": "Unable to verify host networking. Retry when the network service is available."})
    except ClusterError as exc:
        return exc.envelope()
    finally:
        if upload_path is not None:
            upload_path.unlink(missing_ok=True)

    lab = result["lab"]
    await audit_service.record(
        "lab.bundle_import",
        actor=current_user.username,
        target_type="lab",
        target_id=lab["id"],
        target_name=lab["name"],
        lab_path=lab["path"],
        lab_name=lab["name"],
        detail={
            "lab_id": lab["id"],
            "artifact_count": result["artifact_count"],
            "nodes": len(result["node_mapping"]),
            "warnings": sum(len(n["warnings"]) for n in result["node_mapping"]),
        },
    )
    return {
        "code": 201,
        "status": "success",
        "message": "Lab bundle imported.",
        "data": result,
    }


def _lab_identity_refusal(data: Any, expected_lab_id: str | None) -> JSONResponse | None:
    """``412`` when the lab read under the caller's lock is not the expected one."""
    if lab_identity_matches(data, expected_lab_id):
        return None
    return _json_error(412, {
        "code": 412, "status": "fail", "reason": LAB_IDENTITY_REASON, "message": LAB_IDENTITY_MESSAGE,
    })


@router.put("/{lab_path:path}/meta", dependencies=[LAB_ACCESS], summary="Update lab metadata")
async def update_lab(
    lab_path: str,
    request: LabMetaUpdate,
    current_user: UserRead = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
    expected_lab_id: ExpectedLabId = None,
):
    lab_service = LabService(db)
    try:
        scoped_path = _existing_lab_path(lab_path)
    except PermissionError as e:
        return {
            "code": 403,
            "status": "fail",
            "message": str(e),
        }
    if request.name is not None:
        await cluster_service.require_state(db)
    async with lab_membership_lock(scoped_path):
        lab = await lab_service.get_lab_by_filename(scoped_path)
        if not lab:
            return {"code": 404, "status": "fail", "message": "Lab does not exist (60038)."}
        if lab.owner != current_user.username and current_user.role != "admin":
            return {"code": 403, "status": "fail", "message": "Access denied."}
        if expected_lab_id is not None:
            try:
                current = _read_lab_data(lab.filename)
            except LegacyLabSchemaError as exc:
                return _legacy_schema_response(exc)
            except (OSError, ValueError):
                current = None
            if (refusal := _lab_identity_refusal(current, expected_lab_id)) is not None:
                return refusal
        # #782: the name is what consoles and recordings show for running nodes.
        if request.name is not None and request.name != lab.name:
            try:
                data = json.loads(_lab_file_path(lab.filename).read_text(encoding="utf-8"))
            except (OSError, ValueError):
                data = None
            await require_labs_stopped(
                [(lab.filename, data if isinstance(data, dict) else None, getattr(lab, "id", None))]
            )

        update_fields = request.model_dump(exclude_unset=True)
        # #300: snapshot the fields about to change for the audit trail.
        before = {field: getattr(lab, field) for field in update_fields if hasattr(lab, field)}
        lab, cancelled = await wait_for_mutation(
            asyncio.create_task(lab_service.update_lab(lab, locked=True, **update_fields))
        )
    # A save that changed nothing is not an event worth a row. Description
    # and body are reported by length — that they changed is the fact.
    changes = audit_service.field_changes(
        before, {field: getattr(lab, field) for field in before}
    )
    if changes:
        await notify_after_mutation(
            audit_service.record(
                "lab.update",
                actor=current_user.username,
                target_type="lab",
                target_id=lab.path,
                target_name=lab.name,
                lab_path=lab.path,
                lab_name=lab.name,
                detail={"changes": audit_service.text_lengths(changes, ("description", "body"))},
            ),
            cancelled,
        )
    elif cancelled:
        raise asyncio.CancelledError
    return {
        "code": 200,
        "status": "success",
        "message": "Lab has been saved (60022).",
        "data": {
            "id": str(lab.id),
            "filename": lab.filename,
            "name": lab.name,
            "path": lab.path,
            "owner": lab.owner,
            "author": lab.author,
            "description": lab.description,
            "body": lab.body,
            "version": lab.version,
            "scripttimeout": lab.scripttimeout,
            "countdown": lab.countdown,
            "linkwidth": lab.linkwidth,
            "grid": lab.grid,
            "lock": lab.lock,
        },
    }


@router.get("/{lab_path:path}/topology", dependencies=[LAB_ACCESS], summary="Get the lab topology")
async def get_topology(
    lab_path: str,
    current_user: UserRead = Depends(get_current_user),
):
    try:
        data = _read_lab_data(_existing_lab_path(lab_path))
    except LegacyLabSchemaError as exc:
        return _legacy_schema_response(exc)
    except FileNotFoundError:
        return {
            "code": 404,
            "status": "fail",
            "message": "Lab does not exist (60038).",
        }
    except PermissionError as e:
        return {
            "code": 403,
            "status": "fail",
            "message": str(e),
        }

    return {
        "code": 200,
        "status": "success",
        "message": "Topology loaded",
        "data": data.get("topology", []),
    }


@router.put(
    "/{lab_path:path}/topology",
    dependencies=[LAB_ACCESS],
    summary="Update the lab topology",
    description=(
        "Accepts an `If-Match` header carrying the last seen `revision`; answers "
        "`412` when the lab changed in the meantime."
    ),
)
async def update_topology(
    lab_path: str,
    request: Request,
    payload: dict | list = Body(...),
    current_user: UserRead = Depends(get_current_user),
):
    try:
        scoped_path = _existing_lab_path(lab_path)
    except PermissionError as e:
        return {
            "code": 403,
            "status": "fail",
            "message": str(e),
        }

    # #297: before-values of the node/network fields this payload patches.
    # The canvas saves link styling through this endpoint on every edit, so
    # only a payload that really patches a field earns an audit entry.
    patched_nodes: dict[str, dict] = {}
    patched_networks: dict[str, dict] = {}

    # Issue #174 follow-up: serialize topology writes against link_service /
    # network_service via lab_lock. Without this, two concurrent writers can
    # interleave and lose mutations. Plus, the post-write reconcile below has
    # to see the same JSON state we just wrote — read inside the lock.
    async with _locked_lab(scoped_path) as (lab, error):
        if error is not None:
            return error
        data = lab.data

        # #245: same optimistic-concurrency guard as PUT /layout.
        mismatch = _if_match_mismatch(request, data)
        if mismatch is not None:
            return JSONResponse(
                status_code=412,
                content={
                    "code": 412,
                    "status": "fail",
                    "message": "Lab changed elsewhere; reload and re-apply (stale revision).",
                    "revision": mismatch,
                },
            )

        if isinstance(payload, list):
            data["topology"] = payload
        else:
            data["topology"] = payload.get("topology", data.get("topology", []))
            # Positions are owned exclusively by PUT /layout. Accepting
            # left/top here lets a stale full-node echo (a client PUTting
            # its whole localNodes after a racing reload) revert positions
            # the layout endpoint already persisted — the "canvas resets to
            # previous state" bug. Skip them for both nodes and networks.
            _POSITION_FIELDS = frozenset({"left", "top"})
            for node_id, node_patch in payload.get("nodes", {}).items():
                node = data.get("nodes", {}).get(str(node_id))
                if node and isinstance(node_patch, dict):
                    for field, value in node_patch.items():
                        if field in _POSITION_FIELDS:
                            continue
                        if value is not None:
                            patched_nodes.setdefault(str(node_id), {})[field] = node.get(field)
                            node[field] = value
            # Bridge-Cloud security boundary: PUT /topology accepts only
            # layout/display fields for network patches.  Semantic fields
            # (``type``, ``runtime``, ``config``, ``id``, ``implicit``)
            # MUST go through ``NetworkService`` so the validated
            # create/update path stays the only writer of ownership
            # metadata.  Without this, an authenticated lab editor could
            # forge ``runtime.driver=bridge_cloud`` +
            # ``runtime.bridge_name=br-eth0`` and trick ``link_master_any``
            # into routing a TAP onto the physical host bridge.
            _NETWORK_TOPOLOGY_FIELDS = frozenset({
                "name", "icon", "width",
                "style", "linkstyle", "color", "label",
                "visibility", "smart",
            })
            for network_id, network_patch in payload.get("networks", {}).items():
                network = data.get("networks", {}).get(str(network_id))
                if network and isinstance(network_patch, dict):
                    for field, value in network_patch.items():
                        if field not in _NETWORK_TOPOLOGY_FIELDS:
                            continue
                        if value is not None:
                            patched_networks.setdefault(str(network_id), {})[field] = network.get(field)
                            network[field] = value

        lab.save()

        # Issue #174 follow-up: bridge the legacy PUT /topology bypass that
        # previously skipped runtime reconciliation. The UI deletes a link by
        # PUT /topology with the shorter array (NOT DELETE /links/{id}), and
        # write_lab_json_static regenerates links[] from topology[] — so links
        # disappear from lab.json without link_service.delete_link ever
        # firing. Result: kernel TAPs stayed on the bridge and QMP set_link
        # stayed UP, leaving guest carrier up forever even though the link
        # was "deleted" in lab.json. Mirror the reconcile-after-write block
        # from link_service.create_link / delete_link so any path that
        # mutates lab.json drives runtime + kernel state to match.
        try:
            data_after = LabService.read_lab_json_static(scoped_path)
            lab_id_after = str(data_after.get("id") or scoped_path)
            rt_svc = NodeRuntimeService()
            for raw_id, node_after in (data_after.get("nodes") or {}).items():
                if not isinstance(node_after, dict):
                    continue
                if str(node_after.get("type") or "").lower() != "qemu":
                    continue
                rt_svc.reconcile_qemu_node_links(
                    lab_id_after, data_after, node_after
                )
        except Exception:  # noqa: BLE001 — best-effort, observability only
            _logger.exception(
                "PUT /topology: post-write reconcile failed (lab=%s)",
                scoped_path,
            )

    await ws_hub.publish(lab.path, "topology_updated", {"revision": lab.revision})

    # #297: report the field patches the payload applied (see patched_nodes).
    nodes_after = data.get("nodes", {})
    networks_after = data.get("networks", {})
    topology_events: list[audit_service.AuditEvent] = []
    for node_id, before in patched_nodes.items():
        changes = audit_service.field_changes(before, nodes_after.get(node_id) or {})
        if changes:
            topology_events.append(
                audit_service.AuditEvent(
                    "node.update",
                    actor=current_user.username,
                    **audit_service.node_context(
                        data, node_id, scoped_path, detail={"changes": changes, "via": "topology"}
                    ),
                )
            )
    for network_id, before in patched_networks.items():
        changes = audit_service.field_changes(before, networks_after.get(network_id) or {})
        if changes:
            topology_events.append(
                audit_service.AuditEvent(
                    "network.update",
                    actor=current_user.username,
                    **audit_service.network_context(
                        data,
                        network_id,
                        scoped_path,
                        detail={"changes": changes, "via": "topology"},
                    ),
                )
            )
    await audit_service.record_batch(topology_events)
    return {
        "code": 200,
        "status": "success",
        "message": "Topology saved successfully.",
        # #245: post-write revision so the client can update its cached
        # token without a re-GET.
        "revision": lab.revision,
        "data": data.get("topology", []),
    }


_TOKEN_NODE_FIELDS = frozenset({
    "id", "name", "type", "template", "image", "status", "runtime_state", "cpu", "ram",
    "ethernet", "left", "top", "icon", "console", "second_console", "config_capabilities",
})


def _visible_node(node: dict) -> dict:
    # Console scope authorizes the supported config operations. Launcher
    # environment, arbitrary extras and host endpoints are session data.
    from app.request_context import current_credential

    from app.services.node_launch_options import visible_launch_options

    result = dict(node) if not current_credential() else {
        key: value for key, value in node.items() if key in _TOKEN_NODE_FIELDS
    }
    launch_options = visible_launch_options(node)
    if launch_options is not None:
        result["launch_options"] = launch_options
    return result


@router.get("/{lab_path:path}/nodes", dependencies=[LAB_ACCESS])
async def list_nodes(
    lab_path: str,
    current_user: UserRead = Depends(get_current_user),
):
    try:
        scoped_path = _existing_lab_path(lab_path)
        data = _read_lab_data(scoped_path)
    except LegacyLabSchemaError as exc:
        return _legacy_schema_response(exc)
    except FileNotFoundError:
        return {
            "code": 404,
            "status": "fail",
            "message": "Lab does not exist (60038).",
        }
    except PermissionError as e:
        return {
            "code": 403,
            "status": "fail",
            "message": str(e),
        }

    nodes = NodeRuntimeService().enrich_nodes(data)
    for key, node in nodes.items():
        if str(node.get("console", "")).strip().lower() in {"http", "https"}:
            node["url"] = ""
        else:
            node["url"] = _html5_launcher_url(scoped_path, int(key))
    return {
        "code": 200,
        "status": "success",
        "message": "Successfully listed nodes (60026).",
        "data": {key: _visible_node(node) for key, node in nodes.items()},
    }


@router.get("/{lab_path:path}/node-catalog", dependencies=[LAB_ACCESS], summary="Node catalog for the add-node dialog")
async def node_catalog(
    lab_path: str,
    current_user: UserRead = Depends(get_current_user),
):
    try:
        _read_lab_data(_existing_lab_path(lab_path))
    except LegacyLabSchemaError as exc:
        return _legacy_schema_response(exc)
    except FileNotFoundError:
        return {
            "code": 404,
            "status": "fail",
            "message": "Lab does not exist (60038).",
        }
    except PermissionError as e:
        return {
            "code": 403,
            "status": "fail",
            "message": str(e),
        }

    try:
        snapshot, pending = await node_catalog_service.get_with_pending(
            _node_catalog_cache_key()
        )
    except Exception:
        return {
            "code": 503,
            "status": "fail",
            "message": "Node catalog is temporarily unavailable; retry shortly.",
        }
    catalog = {**snapshot, "pending": pending}
    return {
        "code": 200,
        "status": "success",
        "message": "Node catalog loaded successfully.",
        "data": catalog,
    }


@router.post("/{lab_path:path}/nodes", dependencies=[LAB_ACCESS])
async def create_node(
    lab_path: str,
    request: NodeCreate,
    current_user: UserRead = Depends(get_current_user),
):
    try:
        scoped_path = _existing_lab_path(lab_path)
        data = _read_lab_data(scoped_path)
    except LegacyLabSchemaError as exc:
        return _legacy_schema_response(exc)
    except FileNotFoundError:
        return {
            "code": 404,
            "status": "fail",
            "message": "Lab does not exist (60038).",
        }
    except PermissionError as e:
        return {
            "code": 403,
            "status": "fail",
            "message": str(e),
        }

    try:
        template = TemplateService().validate_node_request(
            request.type,
            request.template,
            request.image,
        )
    except TemplateError as exc:
        return {
            "code": 400,
            "status": "fail",
            "message": str(exc),
        }
    paired_child_error = _synthetic_paired_child_create_error(template)
    if paired_child_error is not None:
        return paired_child_error
    console_error = _validate_create_console_request(request, template)
    if console_error:
        return {
            "code": 400,
            "status": "fail",
            "message": console_error,
        }
    refusal = _placement_refusal(request)
    if refusal:
        return refusal

    # #328: the id and the write come from the file as it is under the lock.
    try:
        config = _node_create_config(request, template)
    except TemplateError as exc:
        return {"code": 400, "status": "fail", "message": str(exc)}

    async with _locked_lab(scoped_path) as (lab, error):
        if error is not None:
            return error
        data = lab.data
        nodes = data.setdefault("nodes", {})
        try:
            next_id = allocate_node_id(data)
        except LabIdExhaustedError as exc:
            # Unsaved, so the lab file is exactly as it was.
            return _id_exhausted_response(exc)
        node = _build_node_payload(
            lab_id=str(data.get("id") or scoped_path),
            node_id=next_id,
            request=request,
            template=template,
            config=config,
            name=request.name,
            left=request.left,
            top=request.top,
        )
        nodes[str(next_id)] = node
        lab.save()

    await ws_hub.publish(lab.path, "node_created", {"node_id": next_id, "revision": lab.revision})

    # #297: covers from-template creation too — that handler delegates here.
    await audit_service.record(
        "node.create",
        actor=current_user.username,
        **audit_service.node_context(
            data, next_id, scoped_path, detail={"image": node.get("image")}
        ),
    )
    return {
        "code": 200,
        "status": "success",
        "message": "Node created successfully.",
        "data": _visible_node(node),
        # #248: post-write revision for the editor's next If-Match write.
        "revision": lab.revision,
    }


@router.post("/{lab_path:path}/nodes/from-template", dependencies=[LAB_ACCESS])
async def create_node_from_template(
    lab_path: str,
    request: NodeFromTemplate,
    current_user: UserRead = Depends(get_current_user),
):
    """Instantiate a node from a template (#185).

    Looks up ``(template_type, template_key)`` in :class:`TemplateService` and
    creates a node with the template's defaults pre-filled, allowing the
    caller to override ``name`` / ``image`` / ``cpu`` / ``ram`` / ``ethernet``
    / ``console`` / ``left`` / ``top`` / ``extras``.

    Paired-node templates (``kind == "paired"``) are refused here with
    ``code: 400``; instantiate them with
    ``POST /api/labs/{lab_path}/nodes/from-paired-template`` instead.
    """
    template_service = TemplateService()

    if template_service.is_paired_user_template(request.template_key):
        return {
            "code": 400,
            "status": "fail",
            "message": (
                f"Template {request.template_key!r} is a paired-node template; "
                "use POST /api/labs/{lab_path}/nodes/from-paired-template instead "
                "(see #202)."
            ),
        }

    try:
        template_def = template_service.get_template(request.template_type, request.template_key)
    except TemplateError as exc:
        return {
            "code": 404,
            "status": "fail",
            "message": str(exc),
        }

    paired_child_error = _synthetic_paired_child_create_error(template_def)
    if paired_child_error is not None:
        return paired_child_error

    # Build a NodeCreate from the template defaults, allowing per-request overrides.
    console_mode = request.console or template_def.console_type or "telnet"
    second_console_mode = (
        request.second_console
        if "second_console" in request.model_fields_set
        else (template_def.second_console or None)
    )
    try:
        validate_console_mode_for_type(request.template_type, console_mode)
        validate_second_console_mode_for_type(request.template_type, console_mode, second_console_mode)
    except ValueError as exc:
        return {
            "code": 400,
            "status": "fail",
            "message": str(exc),
        }

    placement_fields = (
        {"placement_host_id": request.placement_host_id}
        if "placement_host_id" in request.model_fields_set else {}
    )
    node_create = NodeCreate(
        **placement_fields,
        name=request.name,
        type=request.template_type,
        template=request.template_key,
        image=request.image,
        console=console_mode,
        second_console=second_console_mode,
        cpu=request.cpu if request.cpu is not None else template_def.cpu,
        ram=request.ram if request.ram is not None else template_def.ram,
        ethernet=request.ethernet if request.ethernet is not None else template_def.ethernet,
        left=request.left,
        top=request.top,
        extras=dict(request.extras),
    )
    return await create_node(lab_path, node_create, current_user=current_user)


class _PairedIfaceLookupError(ValueError):
    """Raised when a paired-link interface name doesn't match any child interface.

    Caught by ``create_nodes_from_paired_template`` to trigger lab.json rollback;
    paired templates are required to declare ``interface_naming.explicit`` per
    child so vendor-specific link references (Junos ``fxp0``/``em0``, ...) resolve
    exactly. The error message names the missing iface so the operator can fix
    the template definition.
    """


def _resolve_iface_index(node: dict, child: dict, iface_name: str) -> int:
    """Find the interface index by name on a paired-template child node (#202).

    Strict: raises :class:`_PairedIfaceLookupError` when no interface matches.
    """
    interfaces = node.get("interfaces") or []
    names = [str(iface.get("name") or "") if isinstance(iface, dict) else "" for iface in interfaces]
    index = paired_child_iface_index(child, iface_name, names)
    if index is not None:
        return index
    available = ", ".join(name for name in names if name)
    raise _PairedIfaceLookupError(
        f"Paired-link references unknown interface {iface_name!r} on node "
        f"{node.get('name')!r} (available: {available or '<none>'}). "
        "Add interface_naming.explicit:[...] to the paired-template child so "
        "link references resolve exactly."
    )


def _build_paired_child_payload(
    *,
    lab_id: str = "",
    node_id: int,
    template_key: str,
    child: dict,
    child_id: str,
    name: str,
    left: int,
    top: int,
) -> dict:
    """Compose a lab-node payload from a paired-template child entry.

    Paired children are self-describing — image / cpu / ram / ethernet / console /
    extras come from the template JSON, not from a :class:`TemplateDefinition`
    lookup, so we build the payload directly instead of routing through
    :func:`_build_node_payload`. The child's ``interface_naming`` (if present)
    is honored so links that reference vendor-specific names (e.g. ``fxp0``)
    resolve cleanly via :func:`_resolve_iface_index`.

    #206: ``template`` is the synthetic per-child key
    ``<paired_key>__<child_id>`` so node.template lookups by edit-mode (image
    validation, capability gates, frontend modal resolution) succeed.
    """
    child_type = normalize_paired_child_kind(child.get("kind"))
    if child_type == "dynamips":
        ethernet, extras = paired_dynamips_config(child)
    else:
        ethernet = int(child.get("ethernet", 1))
        extras = dict(child.get("extras") or {})
    if child_type == "qemu" and "disk_bus" in extras:
        # The paired definition's bus is the template's pin, so it carries the
        # same fallback semantics as a standalone template (#741).
        extras["disk_bus"] = resolve_template_disk_bus(
            TemplateService().images_dir, str(child.get("image") or ""), extras["disk_bus"]
        )
    icon_type = str(child.get("icon_type") or "router")
    icon = "" if _custom_icon_filename(child.get("icon")) else _icon_filename_for(icon_type)

    if child_type == "qemu":
        if not extras.get("uuid"):
            extras["uuid"] = str(uuid.uuid4())
        if not extras.get("firstmac"):
            extras["firstmac"] = _first_mac_for_node(lab_id, node_id)

    template_iface_naming = child.get("interface_naming")
    if template_iface_naming is not None:
        template_iface_naming = _validate_interface_naming(
            template_iface_naming, source=f"paired child {child_id!r}"
        )

    interfaces = _default_interfaces(
        child_type,
        ethernet,
        interface_naming_scheme=None,
        template_interface_naming=template_iface_naming,
    )

    from app.services.template_service import synthetic_paired_child_key

    return {
        "id": node_id,
        "name": name,
        "type": child_type,
        "template": synthetic_paired_child_key(template_key, child_id),
        "image": str(child.get("image") or ""),
        "console": str(child.get("console") or "telnet"),
        "second_console": child.get("second_console") or None,
        "status": 0,
        "delay": 0,
        "cpu": int(child.get("cpu", 1)),
        "ram": int(child.get("ram", 1024)),
        "ethernet": ethernet,
        "cpulimit": int(child.get("cpulimit", 1)),
        "uuid": extras.get("uuid") if child_type == "qemu" else None,
        "firstmac": extras.get("firstmac") if child_type == "qemu" else None,
        "left": left,
        "top": top,
        "icon": icon,
        "width": "0",
        "config": False,
        "config_list": [],
        "sat": 0,
        "computed_sat": 0,
        "interfaces": interfaces,
        "extras": extras,
    }


@router.post("/{lab_path:path}/nodes/from-paired-template", dependencies=[LAB_ACCESS])
async def create_nodes_from_paired_template(
    lab_path: str,
    request: NodeFromPairedTemplate,
    current_user: UserRead = Depends(get_current_user),
):
    """Instantiate a paired-node template (#202): all children + auto-links, atomic.

    Paired templates (``kind="paired"``) declare two-or-more child nodes plus the
    intra-template links that connect them — vMX (VCP+VFP fxp0↔em0), vQFX
    (RE+PFE em1↔em1), and other multi-VM appliances. This endpoint creates ALL
    children and ALL auto-links in a single transaction; on partial failure
    lab.json is rolled back from a snapshot taken before the first mutation.
    """
    refusal = _placement_refusal(request)
    if refusal:
        return _json_error(refusal["code"], refusal)

    template_service = TemplateService()
    paired = await asyncio.to_thread(
        template_service.get_paired_user_template, request.template_key
    )
    if paired is None:
        return _json_error(
            404,
            {
                "code": 404,
                "status": "fail",
                "message": (
                    f"Paired template {request.template_key!r} not found in "
                    "USER_TEMPLATES_DIR or is not a valid paired-node template."
                ),
            },
        )

    # #207 — pre-flight before any mutation. Catches old (#202-pre) imports
    # whose link refs reference interfaces no child will expose (e.g. paired
    # JSONs without ``interface_naming.explicit``). Surface as 422 so the UI
    # can render a fix-the-template message instead of a generic 500.
    pre_flight_reason = await asyncio.to_thread(
        template_service.paired_template_invalid_reason,
        request.template_key,
        paired,
    )
    if pre_flight_reason is not None:
        return _json_error(
            422,
            {
                "code": 422,
                "status": "fail",
                "message": (
                    f"Paired template {request.template_key!r} cannot be instantiated: "
                    f"{pre_flight_reason}"
                ),
            },
        )

    try:
        scoped_path = _existing_lab_path(lab_path)
    except PermissionError as e:
        return _json_error(
            403,
            {
                "code": 403,
                "status": "fail",
                "message": str(e),
            },
        )

    from app.services.link_service import LinkService

    link_service = LinkService()
    created_nodes: list[dict] = []
    created_links: list[dict] = []

    # #208a — hold lab_lock across snapshot+phase1+phase2+restore so a
    # concurrent writer cannot slip in between snapshot and restore (which
    # would silently clobber their work). LinkService.create_link normally
    # acquires its own lab_lock; we pass _lab_lock_held=True so the inner
    # call uses a nullcontext (fcntl flock is not reentrant on Linux).
    async with _locked_lab(scoped_path) as (lab, error):
        if error is not None:
            return _json_error(error["code"], error)
        data = lab.data

        snapshot = copy.deepcopy(data)
        nodes_map = data.setdefault("nodes", {})

        created_by_child: dict[str, tuple[int, dict]] = {}

        # A template with ``same_host`` keeps its children on one compute host.
        placement: dict = (
            {"placement_host_id": request.placement_host_id}
            if "placement_host_id" in request.model_fields_set else {}
        )
        if paired.get("same_host") is True:
            placement["placement_group"] = str(uuid.uuid4())

        try:
            for index, child in enumerate(paired["nodes"]):
                if not isinstance(child, dict):
                    raise ValueError(
                        f"Paired template {request.template_key!r} has malformed "
                        f"child entry at index {index}."
                    )
                child_id = str(child.get("id") or f"child-{index}")
                override_name = request.name_overrides.get(child_id)
                child_name = override_name or str(
                    child.get("name") or f"{request.template_key}-{child_id}"
                )
                left, top = _node_position(
                    index, request.base_left, request.base_top, "row"
                )
                next_id = allocate_node_id(data)
                payload = _build_paired_child_payload(
                    lab_id=str(data.get("id") or scoped_path),
                    node_id=next_id,
                    template_key=request.template_key,
                    child=child,
                    child_id=child_id,
                    name=child_name,
                    left=left,
                    top=top,
                )
                payload.update(placement)
                nodes_map[str(next_id)] = payload
                created_by_child[child_id] = (next_id, child)
                created_nodes.append(payload)

            lab.save()
        except LabIdExhaustedError as exc:
            # Nothing was saved, so there is nothing to roll back.
            return _id_exhausted_response(exc)
        except (ValueError, TemplateError) as exc:
            # #208-MEDIUM — bad child scalars (e.g. ``ethernet: "not-an-int"``)
            # and malformed-child entries are template defects, not server
            # bugs. Surface as 422 so the operator sees a fix-the-template
            # message instead of a generic 500. Pre-flight already catches
            # link/iface defects; this catches the scalar shape that pre-flight
            # doesn't (and shouldn't, to keep validator scope tight).
            lab.restore(snapshot)
            _logger.exception(
                "from-paired-template: node-creation phase failed for %s "
                "(template defect); rolled back",
                request.template_key,
            )
            return _json_error(
                422,
                {
                    "code": 422,
                    "status": "fail",
                    "message": (
                        f"Paired template {request.template_key!r} has malformed "
                        f"child data: {exc}"
                    ),
                },
            )
        except Exception as exc:  # noqa: BLE001 — broad catch is the rollback contract
            lab.restore(snapshot)
            _logger.exception(
                "from-paired-template: node-creation phase failed for %s; rolled back",
                request.template_key,
            )
            return _json_error(
                500,
                {
                    "code": 500,
                    "status": "fail",
                    "message": f"Failed to create paired nodes: {exc}",
                },
            )

        try:
            for link in paired["links"]:
                if not isinstance(link, dict):
                    continue
                from_child = str(link.get("from_node") or "")
                to_child = str(link.get("to_node") or "")
                from_iface_name = str(link.get("from_iface") or "")
                to_iface_name = str(link.get("to_iface") or "")

                from_created = created_by_child.get(from_child)
                to_created = created_by_child.get(to_child)
                if from_created is None or to_created is None:
                    raise ValueError(
                        f"Paired link references unknown child id "
                        f"({from_child!r}↔{to_child!r}) in template {request.template_key!r}."
                    )

                from_node_id, from_spec = from_created
                to_node_id, to_spec = to_created
                from_iface_idx = _resolve_iface_index(
                    nodes_map[str(from_node_id)], from_spec, from_iface_name
                )
                to_iface_idx = _resolve_iface_index(
                    nodes_map[str(to_node_id)], to_spec, to_iface_name
                )

                link_payload, _network_payload, _replayed = await link_service.create_link(
                    lab_path,
                    {"node_id": from_node_id, "interface_index": from_iface_idx},
                    {"node_id": to_node_id, "interface_index": to_iface_idx},
                    _lab_lock_held=True,
                )
                created_links.append(link_payload)
        except Exception as exc:  # noqa: BLE001 — broad catch is the rollback contract
            # #208b — compensate already-created links before snapshot restore
            # so host-side attach work, implicit bridges, and runtime stamps
            # are torn down (snapshot restore only reverts lab.json content;
            # kernel state survives without delete_link). Order: reverse of
            # creation. Errors during compensation are logged but do not
            # prevent snapshot restore — we want to leave the lab in the
            # cleanest state we can.
            for done in reversed(created_links):
                try:
                    await link_service.delete_link(
                        lab_path, str(done.get("id", "")), _lab_lock_held=True
                    )
                except Exception as comp_exc:  # noqa: BLE001 — best-effort cleanup
                    _logger.warning(
                        "from-paired-template: compensation delete_link(%s) "
                        "failed during rollback: %s",
                        done.get("id"),
                        comp_exc,
                    )
            lab.restore(snapshot)
            _logger.exception(
                "from-paired-template: link-creation phase failed for %s; rolled back",
                request.template_key,
            )
            # #208e — map exception classes to operator-meaningful HTTP codes.
            # _PairedIfaceLookupError = template defect → 422 (operator can
            # fix the template); LinkService DuplicateLinkError/LinkContention
            # = retryable / racy → 409; NodeRuntimeError / host_net.HostNetError
            # = hot-attach / kernel-side failure → 422 (mirrors the /links route
            # at routers/links.py:146,198,236, added in #208 codex-iter3 to
            # close the drift Codex flagged); everything else stays 500.
            from app.services import host_net
            from app.services.link_service import (
                DuplicateLinkError,
                InterfaceAlreadyAttachedError,
                LinkContentionError,
            )
            from app.services.node_runtime_service import NodeRuntimeError

            if isinstance(exc, _PairedIfaceLookupError):
                return _json_error(
                    422,
                    {
                        "code": 422,
                        "status": "fail",
                        "message": f"Paired link interface lookup failed: {exc}",
                    },
                )
            if isinstance(exc, DuplicateLinkError):
                return _json_error(
                    409,
                    {
                        "code": 409,
                        "status": "fail",
                        "message": f"Paired link conflicts with an existing link: {exc}",
                    },
                )
            if isinstance(exc, InterfaceAlreadyAttachedError):
                return _json_error(
                    409,
                    {
                        "code": 409,
                        "status": "fail",
                        "message": f"Paired link iface already wired: {exc}",
                    },
                )
            if isinstance(exc, LinkContentionError):
                return _json_error(
                    409,
                    {
                        "code": 409,
                        "status": "fail",
                        "message": f"Paired link blocked by concurrent attach/detach: {exc}",
                    },
                )
            # A paired link between two new nodes needs an implicit network.
            if isinstance(exc, LabIdExhaustedError):
                return _id_exhausted_response(exc)
            if isinstance(exc, (NodeRuntimeError, host_net.HostNetError)):
                return _json_error(
                    422,
                    {
                        "code": 422,
                        "status": "fail",
                        "message": f"Paired link hot-attach/host-net failure: {exc}",
                    },
                )
            return _json_error(
                500,
                {
                    "code": 500,
                    "status": "fail",
                    "message": f"Failed to create paired links: {exc}",
                },
            )
        # The links wrote the file after lab.save(); read what landed last.
        revision = LabService.read_meta_revision_static(lab.path)

    await ws_hub.publish(lab.path, "nodes_created", {"revision": revision})

    # #297: one entry per object the template brought into existence.
    await audit_service.record_batch(
        [
            audit_service.AuditEvent(
                "node.create",
                actor=current_user.username,
                **audit_service.node_context(
                    data,
                    payload.get("id"),
                    scoped_path,
                    detail={
                        "image": payload.get("image"),
                        "paired_template": request.template_key,
                    },
                ),
            )
            for payload in created_nodes
        ]
        + [
            audit_service.AuditEvent(
                "link.create",
                actor=current_user.username,
                **audit_service.link_context(
                    data,
                    payload,
                    scoped_path,
                    detail={"paired_template": request.template_key},
                ),
            )
            for payload in created_links
        ]
    )
    return {
        "code": 200,
        "status": "success",
        "message": (
            f"Paired template {request.template_key!r} instantiated: "
            f"{len(created_nodes)} node(s), {len(created_links)} link(s)."
        ),
        "data": {
            "nodes": created_nodes,
            "links": created_links,
        },
        # #248: post-write revision for the editor's next If-Match write.
        "revision": revision,
    }


@router.post("/{lab_path:path}/nodes/batch", dependencies=[LAB_ACCESS], summary="Create nodes in batch")
async def create_nodes_batch(
    lab_path: str,
    request: NodeBatchCreate,
    current_user: UserRead = Depends(get_current_user),
):
    try:
        scoped_path = _existing_lab_path(lab_path)
        data = _read_lab_data(scoped_path)
    except LegacyLabSchemaError as exc:
        return _legacy_schema_response(exc)
    except FileNotFoundError:
        return {
            "code": 404,
            "status": "fail",
            "message": "Lab does not exist (60038).",
        }
    except PermissionError as e:
        return {
            "code": 403,
            "status": "fail",
            "message": str(e),
        }

    try:
        template = TemplateService().validate_node_request(
            request.type,
            request.template,
            request.image,
        )
    except TemplateError as exc:
        return {
            "code": 400,
            "status": "fail",
            "message": str(exc),
        }
    paired_child_error = _synthetic_paired_child_create_error(template)
    if paired_child_error is not None:
        return paired_child_error
    console_error = _validate_create_console_request(request, template)
    if console_error:
        return {
            "code": 400,
            "status": "fail",
            "message": console_error,
        }
    refusal = _placement_refusal(request)
    if refusal:
        return refusal

    # #328: ids and the write come from the file as it is under the lock.
    try:
        config = _node_create_config(request, template)
    except TemplateError as exc:
        return {"code": 400, "status": "fail", "message": str(exc)}

    async with _locked_lab(scoped_path) as (lab, error):
        if error is not None:
            return error
        data = lab.data
        nodes = data.setdefault("nodes", {})
        created_nodes = []
        for index in range(request.count):
            try:
                node_id = allocate_node_id(data)
            except LabIdExhaustedError as exc:
                # No partial batch: nothing is saved until every id is taken.
                return _id_exhausted_response(exc)
            left, top = _node_position(index, request.left, request.top, request.placement)
            node = _build_node_payload(
                lab_id=str(data.get("id") or scoped_path),
                node_id=node_id,
                request=request,
                template=template,
                config=config,
                name=f"{request.name_prefix}-{index + 1}",
                left=left,
                top=top,
            )
            nodes[str(node_id)] = node
            created_nodes.append(node)
        lab.save()

    await ws_hub.publish(lab.path, "nodes_created", {"revision": lab.revision})

    # #297: one entry per node — each is an object that now exists.
    await audit_service.record_batch(
        [
            audit_service.AuditEvent(
                "node.create",
                actor=current_user.username,
                **audit_service.node_context(
                    data,
                    node["id"],
                    scoped_path,
                    detail={"image": node.get("image"), "batch_size": request.count},
                ),
            )
            for node in created_nodes
        ]
    )
    return {
        "code": 200,
        "status": "success",
        "message": "Nodes created successfully.",
        "data": {
            "nodes": created_nodes,
        },
        # #248: post-write revision for the editor's next If-Match write.
        "revision": lab.revision,
    }


@router.get("/{lab_path:path}/nodes/{node_id}/interfaces", dependencies=[LAB_ACCESS])
async def list_interfaces(
    lab_path: str,
    node_id: int,
    current_user: UserRead = Depends(get_current_user),
):
    try:
        data = _read_lab_data(_existing_lab_path(lab_path))
    except LegacyLabSchemaError as exc:
        return _legacy_schema_response(exc)
    except FileNotFoundError:
        return {
            "code": 404,
            "status": "fail",
            "message": "Lab does not exist (60038).",
        }
    except PermissionError as e:
        return {
            "code": 403,
            "status": "fail",
            "message": str(e),
        }

    node = data.get("nodes", {}).get(str(node_id), {})
    return {
        "code": 200,
        "status": "success",
        "message": "Successfully listed node interfaces (60030).",
        "data": {
            "id": node_id,
            "sort": node.get("type", "qemu"),
            "ethernet": [
                {
                    "name": iface.get("name", f"eth{index}"),
                    "network_id": iface.get("network_id", 0),
                }
                for index, iface in enumerate(node.get("interfaces", []))
            ],
            "serial": [],
        },
    }


@router.get("/{lab_path:path}/nodes/{node_id}", dependencies=[LAB_ACCESS])
async def get_node(
    lab_path: str,
    node_id: int,
    current_user: UserRead = Depends(get_current_user),
):
    # Without this route, FastAPI falls back to the catch-all
    # ``GET /{lab_path:path}`` and tries to read
    # ``/var/lib/nova-ve/labs/<file>.json/nodes/<id>`` as a lab JSON,
    # which raises NotADirectoryError → 500. See issue #216.
    try:
        scoped_path = _existing_lab_path(lab_path)
        data = _read_lab_data(scoped_path)
    except LegacyLabSchemaError as exc:
        return _legacy_schema_response(exc)
    except FileNotFoundError:
        return {
            "code": 404,
            "status": "fail",
            "message": "Lab does not exist (60038).",
        }
    except PermissionError as e:
        return {
            "code": 403,
            "status": "fail",
            "message": str(e),
        }

    node = data.get("nodes", {}).get(str(node_id))
    if not node:
        return {
            "code": 404,
            "status": "fail",
            "message": "Node does not exist.",
        }

    lab_id = str(data.get("id", "")).strip()
    enriched = node
    if lab_id:
        runtime = NodeRuntimeService()

        def extended_node_info() -> dict:
            result = runtime.enrich_node(lab_id, node_id, node)
            result["qemu_guest_agent_running"] = runtime.qemu_guest_agent_status_for_node(
                data, node_id
            )
            return result

        enriched = await run_in_threadpool(extended_node_info)
    return {
        "code": 200,
        "status": "success",
        "message": "Node fetched successfully.",
        "data": _visible_node(enriched),
    }


def _same_disk_layout(submitted: Any, stored: Any) -> bool:
    """Whether two ``extras.disks`` values mean the same layout (#701)."""
    if submitted == stored:
        return True
    try:
        from app.schemas.node import validate_disks

        return validate_disks(submitted) == validate_disks(stored)
    except (TypeError, ValueError):
        return False


def _guard_disks_extras(node: dict, request_extras: dict) -> dict | None:
    """#701: ``extras.disks`` is owned by the node disks API, never a node edit.

    A submit that carries the stored layout unchanged (an edit modal echoing
    every field) is accepted by keeping the stored value; one that omits the
    key keeps it too, since extras replace wholesale. Anything else — adding,
    changing, or crafting a layout here — is refused: the route is
    ``POST /api/labs/{lab}/nodes/{id}/disks/migrate`` and the operations
    beside it. Returns the refusal envelope, or ``None`` after normalizing.
    """
    stored_extras = node.get("extras") if isinstance(node.get("extras"), dict) else {}
    stored = stored_extras.get("disks")
    if "disks" not in request_extras:
        if stored is not None:
            request_extras["disks"] = stored
        return None
    if _same_disk_layout(request_extras["disks"], stored):
        request_extras["disks"] = stored
        return None
    return {
        "code": 422,
        "status": "fail",
        "reason": "use_disks_api",
        "message": (
            "extras.disks is managed by the node disks API (migrate and the disk operations "
            "under /nodes/{id}/disks); it cannot be set through a node update."
        ),
    }


@router.put("/{lab_path:path}/nodes/{node_id}", dependencies=[LAB_ACCESS])
async def update_node(
    lab_path: str,
    node_id: int,
    request: NodeUpdate,
    current_user: UserRead = Depends(get_current_user),
    if_match: Annotated[str | None, Header()] = None,
    expected_lab_id: ExpectedLabId = None,
):
    try:
        scoped_path = _existing_lab_path(lab_path)
    except PermissionError as e:
        return {
            "code": 403,
            "status": "fail",
            "message": str(e),
        }

    # #328: validate and apply the edit against the file as it is under the lock.
    async with _locked_lab(scoped_path) as (lab, error):
        if error is not None:
            return error
        data = lab.data
        if (identity_refusal := _lab_identity_refusal(data, expected_lab_id)) is not None:
            return identity_refusal
        if (stale := _stale_if_match(if_match, data)) is not None:
            return stale
        node = data.get("nodes", {}).get(str(node_id))
        if not node:
            return {
                "code": 404,
                "status": "fail",
                "message": "Node does not exist.",
            }

        validation_error = _validate_node_update_request(
            node,
            request,
            _node_is_running(data, node_id),
        )
        if validation_error:
            return {
                "code": 400,
                "status": "fail",
                "message": validation_error,
            }

        refusal = _placement_refusal(request, node, str(data.get("id", "")))
        if refusal:
            return refusal

        new_mac = (request.extras or {}).get("firstmac")
        old_extras = node.get("extras") if isinstance(node.get("extras"), dict) else {}
        if (
            new_mac
            and new_mac != old_extras.get("firstmac")
            and not _MAC_RE.fullmatch(str(new_mac))
        ):
            return {
                "code": 400,
                "status": "fail",
                "message": "First MAC address must look like 50:00:00:01:00:00.",
            }

        lab_id = str(data.get("id", "")).strip()
        node_uuid = str(_node_identity(node)[2] or "")
        password_changes = _console_password_changes(request.extras)
        if password_changes:
            from app.request_context import current_credential

            if current_credential():
                return {
                    "code": 403,
                    "status": "fail",
                    "reason": "session_required",
                    "message": "Console passwords are managed by a signed-in user; a personal access token cannot change them.",
                }
            if not node_uuid:
                return {
                    "code": 422,
                    "status": "fail",
                    "reason": "node_unidentified",
                    "message": "This node has no uuid, so no console password can be saved for it.",
                }
            try:
                await asyncio.to_thread(console_logins.set_console_passwords, lab_id, node_uuid, **password_changes)
            except ValueError as exc:
                return {"code": 422, "status": "fail", "message": str(exc)}

        # #297: shallow snapshot — the trail reports only what actually changed.
        before = dict(node)
        updates = request.model_dump(exclude_unset=True)
        if updates.get("extras") is not None:
            # #701: the disk layout is owned by the node disks API; a generic
            # node update may never add, change or drop it.
            refusal = _guard_disks_extras(node, updates["extras"])
            if refusal:
                return refusal
            if node.get("type") == "qemu" and "disk_bus" in old_extras:
                updates["extras"].setdefault("disk_bus", old_extras["disk_bus"])
        if node.get("type") == "dynamips":
            updates.pop("ethernet", None)
            if updates.get("extras") is not None:
                updates["extras"] = {**old_extras, **updates["extras"]}
            try:
                updated_count = (
                    _validate_dynamips_edit(data, node, updates["extras"])
                    if updates.get("extras") is not None else None
                )
            except TemplateError as exc:
                return {"code": 400, "status": "fail", "message": str(exc)}
            if updated_count is not None:
                updates["ethernet"] = updated_count

        for field, value in updates.items():
            # ``second_console: null`` clears the secondary console (#268),
            # ``placement_host_id: null`` sets Automatic placement (#436), and
            # ``interface_naming_scheme: null`` reverts to template default (#639).
            if value is not None or field in ("second_console", "placement_host_id", "interface_naming_scheme"):
                node[field] = value
        if updates.get("extras") is not None:
            saved = await asyncio.to_thread(console_logins.saved_fields, lab_id, node_uuid)
            _sync_console_password_flags(node["extras"], saved)

        naming_changed = (
            "interface_naming_scheme" in updates
            and node.get("interface_naming_scheme") != before.get("interface_naming_scheme")
        )
        if node.get("type") != "dynamips" or "ethernet" in updates or naming_changed:
            node["interfaces"] = _resize_node_interfaces(node, rename_existing=naming_changed)
        _apply_first_mac_edit(before, node)
        committed_revision = lab.save()
        previous_name, committed_name = before.get("name"), node.get("name")

    await ws_hub.publish(lab.path, "node_updated", {"node_id": node_id, "revision": committed_revision})

    # A save that changed nothing (the edit dialog re-submits every field)
    # is not an event worth a row.
    changes = audit_service.field_changes(before, node, skip=("interfaces",))
    if changes:
        await audit_service.record(
            "node.update",
            actor=current_user.username,
            **audit_service.node_context(data, node_id, scoped_path, detail={"changes": changes}),
        )

    enriched = NodeRuntimeService().enrich_node(lab_id, node_id, node) if lab_id else node

    response = {
        "code": 200,
        "status": "success",
        "message": "Node updated successfully.",
        "data": _visible_node(enriched),
        # #248: post-write revision for the editor's next If-Match write.
        "revision": committed_revision,
    }
    if isinstance(previous_name, str) and isinstance(committed_name, str) and previous_name != committed_name:
        response["rename"] = {"before": previous_name, "after": committed_name}
    return response


async def _remove_runtime(data: dict, node_id: int, db: AsyncSession) -> dict | None:
    """Wipe a node that is about to be deleted; the refusal when unconfirmed."""
    lab_id = str(data.get("id", ""))
    node = (data.get("nodes") or {}).get(str(node_id)) or {}
    managed = bool(node.get("assigned_host_id")) or cluster_registry.get(lab_id, node_id) is not None
    try:
        # Deleting a node destroys everything on it, including retained backups (#694).
        await _lifecycle(
            lambda lab_data, nid: NodeRuntimeService().wipe_node(lab_data, nid, purge=True),
            data,
            node_id,
            db,
        )
    except NodeRuntimeError as exc:
        # Deleting a node that a host may still run would orphan it. A purely
        # local QEMU must remain in the lab when stop identity cannot be proved.
        if managed or node.get("type") == "qemu":
            reason = "host_unreachable" if managed else "runtime_cleanup_failed"
            return {"code": 409, "status": "fail", "reason": reason, "message": str(exc)}
    if cluster_registry.remote(lab_id, node_id) is not None:
        return {
            "code": 409, "status": "fail", "reason": "host_unknown_state",
            "message": "The node's host did not confirm that it removed the node.",
        }
    return None


def _stale_revision_response(current: int) -> JSONResponse:
    return JSONResponse(
        status_code=412,
        content={
            "code": 412,
            "status": "fail",
            "reason": "stale_revision",
            "message": "Lab changed elsewhere; reload and re-apply (stale revision).",
            "revision": current,
        },
    )


def _stale_if_match(if_match: str | None, data: dict) -> JSONResponse | None:
    """The 412 for an ``If-Match`` that is not the lab's revision; absent means no precondition."""
    if if_match is None:
        return None
    current = _lab_revision(data)
    return _stale_revision_response(current) if if_match.strip().strip('"') != str(current) else None


@router.delete(
    "/{lab_path:path}/nodes/{node_id}", dependencies=[LAB_ACCESS],
    description=(
        "Remove a node and its links. An optional `If-Match` header carrying the lab's revision is "
        "checked before anything is torn down and again under the lab lock; a different revision "
        "answers `412` with reason `stale_revision` and the current revision, removing nothing."
    ),
)
async def delete_node(
    lab_path: str,
    node_id: int,
    current_user: UserRead = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
    if_match: Annotated[str | None, Header()] = None,
):
    try:
        scoped_path = _existing_lab_path(lab_path)
        data = _read_lab_data(scoped_path)
    except LegacyLabSchemaError as exc:
        return _legacy_schema_response(exc)
    except FileNotFoundError:
        return {
            "code": 404,
            "status": "fail",
            "message": "Lab does not exist (60038).",
        }
    except PermissionError as e:
        return {
            "code": 403,
            "status": "fail",
            "message": str(e),
        }

    node_key = str(node_id)
    nodes = data.get("nodes", {})
    if node_key not in nodes:
        return {
            "code": 404,
            "status": "fail",
            "message": "Node does not exist.",
        }

    # Before the host is touched: a stale caller must not cost a running node its disks.
    if (stale := _stale_if_match(if_match, data)) is not None:
        return stale

    # #297: describe the node before it leaves the lab.
    audit_context = audit_service.node_context(data, node_id, scoped_path)

    lab_id = str(data.get("id", ""))
    cancelled = False
    try:
        await cluster_service.require_state(db)
        # No start may reserve this node between its cleanup and its removal:
        # a queued start must find the node already gone from the lab file.
        async with cluster_service.exclusive(lab_id, [node_id]):
            # Host teardown runs before the lock: it can take a while and does
            # not write the lab file.
            refusal = await _remove_runtime(data, node_id, db)
            if refusal:
                return refusal

            # #328: remove the node from the file as it is under the lock, so edits
            # made while the node was torn down are kept.
            async with _locked_lab(scoped_path) as (lab, error):
                if error is not None:
                    return error
                data = lab.data
                # The host teardown above ran outside the lock, so an edit may have landed since the first check.
                if (stale := _stale_if_match(if_match, data)) is not None:
                    return stale
                # Deleted meanwhile, or the id now belongs to a node created since.
                current = data.get("nodes", {}).get(node_key)
                if not isinstance(current, dict) or _node_identity(current) != _node_identity(nodes[node_key]):
                    return {
                        "code": 404,
                        "status": "fail",
                        "message": "Node does not exist.",
                    }
                # #599: record the ids in use, the deleted one included, before it is freed.
                keep_ids_retired(data)
                data["nodes"].pop(node_key)
                removed_links, kept_links = [], []
                for link in data.get("links") or []:
                    if any(str((link.get(end) or {}).get("node_id")) == node_key for end in ("from", "to")):
                        removed_links.append(link)
                    else:
                        kept_links.append(link)
                data["links"] = kept_links
                removed_networks, _ = collect_implicit_orphans(data, removed_links)
                data.pop("topology", None)
                lab.save()
                _recompute_mac_registry(lab.path, data)
                if removed_networks:
                    _, cancelled = await run_mutation(
                        remove_implicit_bridges, str(data.get("id") or lab.path), removed_networks
                    )
    except ClusterError as exc:
        return exc.envelope()

    await asyncio.to_thread(_forget_console_credentials, lab_id, [nodes[node_key]])
    await notify_after_mutation(
        ws_hub.publish(lab.path, "node_deleted", {"node_id": node_id, "revision": lab.revision}),
        cancelled,
    )
    await audit_service.record("node.delete", actor=current_user.username, **audit_context)
    return {
        "code": 200,
        "status": "success",
        "message": "Node deleted successfully.",
        # #248: post-write revision for the editor's next If-Match write.
        "revision": lab.revision,
    }


def _node_fingerprint(node: dict) -> list:
    """What must still hold for a node id to name the node that was selected."""
    values = [*_node_identity(node), node.get("name"), node.get("image")]
    return json.loads(json.dumps(values, default=str))


# The (lab id, node fingerprint) a queued start or stop was selected as. A
# context variable keeps the route signatures unchanged; plain route calls
# select by path and node id and have none.
_selection: ContextVar[tuple[str, list] | None] = ContextVar("node_selection", default=None)


@contextmanager
def selected_node(lab_id: str, fingerprint: list):
    """Bind the start or stop handler called inside to one selected node."""
    token = _selection.set((lab_id, fingerprint))
    try:
        yield
    finally:
        _selection.reset(token)


def _require_lab_id(data: dict, expected_lab_id: str | None) -> None:
    """The start and stop form of the lab identity precondition."""
    if not lab_identity_matches(data, expected_lab_id):
        raise ClusterError(LAB_IDENTITY_REASON, LAB_IDENTITY_MESSAGE, status=412)


def _require_selection(data: dict, node_id: int, selection: tuple[str, list] | None) -> None:
    """Refuse a lab snapshot in which the path and node id name something else."""
    if selection is None:
        return
    lab_id, fingerprint = selection
    if str(data.get("id") or "").strip() != lab_id:
        raise ClusterError("lab_changed", "The lab was replaced after the node was selected.")
    node = (data.get("nodes") or {}).get(str(node_id))
    if not isinstance(node, dict):
        raise ClusterError("node_missing", "Node does not exist.", status=404)
    if _node_fingerprint(node) != fingerprint:
        raise ClusterError("node_changed", "The node changed after it was selected.")


@router.get("/{lab_path:path}/nodes/{node_id}/start", dependencies=[LAB_ACCESS],
          summary="Start a node", description="State-changing GET, kept for API compatibility.")
async def start_node(
    lab_path: str,
    node_id: int,
    current_user: UserRead = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
    expected_lab_id: ExpectedLabId = None,
):
    try:
        scoped_path = _existing_lab_path(lab_path)
        await cluster_service.require_state(db)
        try:
            data = _read_lab_data(scoped_path)
        except FileNotFoundError:
            return {"code": 404, "status": "fail", "message": "Lab does not exist (60038)."}
        # Checked on this read, which keys the cluster placement, and again on
        # the read made under the admission locks.
        selection = _selection.get()
        _require_lab_id(data, expected_lab_id)
        _require_selection(data, node_id, selection)
        target = (data.get("nodes") or {}).get(str(node_id))
        if isinstance(target, dict) and cluster_service.should_handle(target):
            # Cluster starts lock the lab and quota only while they reserve;
            # image transfer and launch happen without them.
            placed = await cluster_service.start_node(
                db, data, node_id, lab_path=scoped_path, quota=None,
                admission=partial(
                    _start_admission, db, scoped_path, node_id, selection, expected_lab_id,
                    current_user=current_user,
                ),
            )
            cancelled = False
        else:
            async with _locked_lab(scoped_path) as (lab, error):
                if error is not None:
                    return error
                data = lab.data
                _require_lab_id(data, expected_lab_id)
                _require_selection(data, node_id, selection)
                await _require_start_access(db, current_user, scoped_path)
                # Hold both locks through runtime publication, even if the caller
                # disconnects during launch. Different owners can start in parallel.
                async with resource_quota_service.admission(
                    db, scoped_path, str(data.get("id", "")).strip(),
                ) as quota:
                    placed = None
                    _, cancelled = await run_mutation(
                        lambda: NodeRuntimeService().start_node(data, node_id, quota=quota)
                    )
    except ClusterError as exc:
        return exc.envelope()
    except LegacyLabSchemaError as exc:
        return _legacy_schema_response(exc)
    except FileNotFoundError as e:
        return {
            "code": 400,
            "status": "fail",
            "message": f"Runtime dependency or executable not found: {e}",
        }
    except (NodeRuntimeError, ResourceQuotaError) as e:
        return {
            "code": 400,
            "status": "fail",
            "message": str(e),
        }
    except PermissionError as e:
        return {
            "code": 403,
            "status": "fail",
            "message": str(e),
        }

    await notify_after_mutation(
        audit_service.record(
            "node.start",
            actor=current_user.username,
            **audit_service.node_context(
                data, node_id, scoped_path,
                detail={"host_id": placed["host_id"], "operation_id": placed["operation_id"]}
                if placed else None,
            ),
        ),
        cancelled,
    )
    response = {
        "code": 200,
        "status": "success",
        "message": "Node started (80049).",
    }
    if placed:
        response["data"] = {
            "host_id": placed["host_id"],
            "host_name": cluster_registry.host_name(placed["host_id"]),
            "operation_id": placed["operation_id"],
            "state": placed["state"],
        }
    return response


async def _on_owner(lab_id: str, node_id: int, call):
    """Run a node query; one answered by another host is awaited off the loop."""
    if cluster_registry.remote(lab_id, node_id) is None:
        return call()
    return await asyncio.to_thread(call)


async def _require_start_access(db: AsyncSession, current_user: UserRead, path: str) -> None:
    """#782: ``LAB_ACCESS`` ran before the lab lock; the lab may have changed hands since.

    Call under the lab lock, which an owner change also holds.
    """
    if can_access_lab(current_user, path, None):
        return
    # ``populate_existing``: never an owner this session read before the lock.
    result = await db.execute(
        select(LabMeta).where(LabMeta.filename == path).execution_options(populate_existing=True)
    )
    lab = result.scalar_one_or_none()
    # A file with no registration has no owner to have changed.
    if lab is not None and not can_access_lab(current_user, path, lab.owner):
        raise ClusterError("access_denied", "Access denied.", status=403)


@asynccontextmanager
async def _start_admission(
    db: AsyncSession, scoped_path: str, node_id: int, selection: tuple[str, list] | None = None,
    expected_lab_id: str | None = None, *, current_user: UserRead,
):
    """The lab file and owner quota locks, for one placement reservation."""
    async with _locked_lab(scoped_path) as (lab, error):
        if error is not None:
            raise ClusterError("node_missing", error["message"], status=error["code"])
        # Before the quota, the reservation and the host assignment.
        _require_lab_id(lab.data, expected_lab_id)
        _require_selection(lab.data, node_id, selection)
        await _require_start_access(db, current_user, scoped_path)
        async with resource_quota_service.admission(
            db, scoped_path, str(lab.data.get("id", "")).strip(),
        ) as quota:
            def assign(host_id: str) -> None:
                node = lab.data["nodes"][str(node_id)]
                if node.get("assigned_host_id") != host_id:
                    node["assigned_host_id"] = host_id
                    # #248: placement bookkeeping is not an editor change.
                    lab.save(bump_revision=False)

            yield StartView(copy.deepcopy(lab.data), lab.path, quota, assign)


async def _forget_disk_layout_after_wipe(scoped_path: str, node_id: int) -> None:
    """#701: drop a wiped QEMU node's recorded disk layout, under the lab lock.

    Wipe is a factory reset: with the work directory gone, the node must
    re-derive its disks from its image on the next start, so ``extras.disks``
    leaves with the files. The lock is taken without waiting: the
    wipe-approval flow already holds it while it drives this route (and
    clears the layout itself), and a concurrent editor is left alone — the
    layout, if it stays, re-derives the files either way.
    """
    try:
        async with lab_lock_async(scoped_path, get_settings().LABS_DIR, 0.1, create_parent=False):
            data = _read_lab_data(scoped_path)
            node = (data.get("nodes") or {}).get(str(node_id))
            if not isinstance(node, dict) or str(node.get("type") or "") != "qemu":
                return
            extras = node.get("extras")
            if not isinstance(extras, dict) or extras.get("disks") is None:
                return
            del extras["disks"]
            LabService.write_lab_json_static(scoped_path, data)
    except LabLockTimeout:
        pass
    except (FileNotFoundError, NotADirectoryError):
        return
    except LegacyLabSchemaError:
        return


async def _lifecycle(operation, data: dict, node_id: int, db: AsyncSession):
    """Run a stop or wipe without blocking the event loop on runtime I/O."""
    await cluster_service.require_state(db)
    lab_id = str(data.get("id", ""))
    try:
        if cluster_registry.remote(lab_id, node_id) is None:
            if cluster_service.is_starting(lab_id, node_id):
                # A local launch cannot be fenced; wait for it to finish.
                raise ClusterError(
                    "operation_pending", "The node is still starting. Retry when it finishes."
                )
            result, _cancelled = await run_mutation(operation, data, node_id)
        else:
            try:
                result, _cancelled = await run_mutation(operation, data, node_id)
            finally:
                await cluster_service.announce(lab_id, node_id)
    finally:
        # Revisions and observed states survive even a refused operation.
        if cluster_registry.dirty:
            await cluster_service.flush(db)

    forget_passwords_later(lab_id, [node_id])
    return result


@router.get("/{lab_path:path}/nodes/{node_id}/stop", dependencies=[LAB_ACCESS],
          summary="Stop a node", description="State-changing GET, kept for API compatibility.")
async def stop_node(
    lab_path: str,
    node_id: int,
    current_user: UserRead = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
    expected_lab_id: ExpectedLabId = None,
):
    try:
        scoped_path = _existing_lab_path(lab_path)
        data = _read_lab_data(scoped_path)
        # The snapshot verified here is the one dispatched to the runtime, which
        # addresses nodes by that snapshot's lab id.
        _require_lab_id(data, expected_lab_id)
        _require_selection(data, node_id, _selection.get())
        await _lifecycle(NodeRuntimeService().stop_node, data, node_id, db)
    except ClusterError as exc:
        return exc.envelope()
    except LegacyLabSchemaError as exc:
        return _legacy_schema_response(exc)
    except FileNotFoundError:
        return {
            "code": 404,
            "status": "fail",
            "message": "Lab does not exist (60038).",
        }
    except NodeRuntimeError as e:
        return {
            "code": 400,
            "status": "fail",
            "message": str(e),
        }
    except PermissionError as e:
        return {
            "code": 403,
            "status": "fail",
            "message": str(e),
        }

    await audit_service.record(
        "node.stop",
        actor=current_user.username,
        **audit_service.node_context(data, node_id, scoped_path),
    )
    return {
        "code": 200,
        "status": "success",
        "message": "Node stopped (80050).",
    }


@router.post("/{lab_path:path}/nodes/{node_id}/iol-snapshot", dependencies=[LAB_ACCESS], summary="Capture an IOL snapshot")
async def capture_iol_snapshot(
    lab_path: str,
    node_id: int,
    current_user: UserRead = Depends(get_current_user),
):
    try:
        scoped_path = _existing_lab_path(lab_path)
        data = _read_lab_data(scoped_path)
        summary, cancelled = await run_mutation(
            lambda: NodeRuntimeService().capture_iol_snapshot(data, node_id)
        )
    except LegacyLabSchemaError as exc:
        return _legacy_schema_response(exc)
    except FileNotFoundError:
        return {
            "code": 404,
            "status": "fail",
            "message": "Lab does not exist (60038).",
        }
    except NodeRuntimeError as e:
        return {
            "code": 400,
            "status": "fail",
            "message": str(e),
        }
    except PermissionError as e:
        return {
            "code": 403,
            "status": "fail",
            "message": str(e),
        }

    await notify_after_mutation(
        audit_service.record(
            "node.iol_snapshot",
            actor=current_user.username,
            **audit_service.node_context(data, node_id, scoped_path),
        ),
        cancelled,
    )
    response = {
        "code": 200,
        "status": "success",
        "message": "IOL snapshot captured.",
    }
    # #796: the NVRAM recovery capture underneath may report the published
    # point; when it does, the response carries the summary next to the
    # legacy shape. Nothing is added when the runtime reports nothing.
    if isinstance(summary, dict):
        response["data"] = summary
    return response


class _IolSnapshotDownload(Response):
    media_type = "application/x-tar"

    def __init__(self, lab_data: dict, node_id: int, *, generic: bool = False):
        super().__init__()
        self.lab_data = lab_data
        self.node_id = node_id
        self.generic = generic

    async def __call__(self, scope, receive, send):
        # Acquire the descriptor inside the ASGI response lifetime, so cancellation
        # between the route returning and the response starting cannot leak it.
        try:
            if self.generic:
                (archive, filename), cancelled = await run_mutation(
                    lambda: NodeRuntimeService().open_config_snapshot(self.lab_data, self.node_id)
                )
            else:
                archive, cancelled = await run_mutation(
                    lambda: NodeRuntimeService().open_iol_snapshot(self.lab_data, self.node_id)
                )
                filename = f"node-{self.node_id}-iol-snapshot.tar"
        except NodeRuntimeError as exc:
            error = _json_error(400, {"code": 400, "status": "fail", "message": str(exc)})
            await error(scope, receive, send)
            return
        with archive:
            if cancelled:
                raise asyncio.CancelledError
            response = StreamingResponse(
                iter(partial(archive.read, 64 * 1024), b""),
                media_type=self.media_type,
                headers={
                    "Content-Disposition": f'attachment; filename="{filename}"',
                    "Cache-Control": "private, no-store",
                },
            )
            await response(scope, receive, send)


@router.get(
    "/{lab_path:path}/nodes/{node_id}/iol-snapshot",
    dependencies=[LAB_ACCESS],
    summary="Download an IOL snapshot",
    response_class=_IolSnapshotDownload,
    status_code=200,
    responses={200: {"content": {"application/x-tar": {"schema": {"type": "string", "format": "binary"}}}}},
)
async def download_iol_snapshot(
    lab_path: str,
    node_id: int,
    current_user: UserRead = Depends(get_current_user),
):
    try:
        scoped_path = _existing_lab_path(lab_path)
        data = await run_in_threadpool(_read_lab_data, scoped_path)
    except LegacyLabSchemaError as exc:
        return _json_error(422, _legacy_schema_response(exc))
    except (FileNotFoundError, NotADirectoryError, IsADirectoryError):
        return _json_error(404, {"code": 404, "status": "fail", "message": "Lab does not exist (60038)."})
    except PermissionError:
        return _json_error(403, {"code": 403, "status": "fail", "message": "Access denied."})
    return _IolSnapshotDownload(data, node_id)


@router.post(
    "/{lab_path:path}/nodes/{node_id}/config-snapshot",
    dependencies=[LAB_ACCESS],
    summary="Capture a node NVRAM snapshot",
)
async def capture_config_snapshot(
    lab_path: str,
    node_id: int,
    current_user: UserRead = Depends(get_current_user),
):
    """Capture an explicitly saved NVRAM snapshot for IOL/IOU or Dynamips (#695)."""
    try:
        scoped_path = _existing_lab_path(lab_path)
        data = _read_lab_data(scoped_path)
        summary, cancelled = await run_mutation(
            lambda: NodeRuntimeService().capture_config_snapshot(data, node_id)
        )
    except LegacyLabSchemaError as exc:
        return _legacy_schema_response(exc)
    except FileNotFoundError:
        return {
            "code": 404,
            "status": "fail",
            "message": "Lab does not exist (60038).",
        }
    except NodeRuntimeError as e:
        return {
            "code": 400,
            "status": "fail",
            "message": str(e),
        }
    except PermissionError as e:
        return {
            "code": 403,
            "status": "fail",
            "message": str(e),
        }

    node = (data.get("nodes") or {}).get(str(node_id)) or {}
    is_dynamips = node.get("type") == "dynamips"
    await notify_after_mutation(
        audit_service.record(
            "node.dynamips_snapshot" if is_dynamips else "node.iol_snapshot",
            actor=current_user.username,
            **audit_service.node_context(data, node_id, scoped_path),
        ),
        cancelled,
    )
    response = {
        "code": 200,
        "status": "success",
        "message": "Dynamips snapshot captured." if is_dynamips else "IOL snapshot captured.",
    }
    # #796: as for the IOL route, a runtime-reported recovery point summary is
    # appended to the legacy shape only when one is returned.
    if isinstance(summary, dict):
        response["data"] = summary
    return response


@router.get(
    "/{lab_path:path}/nodes/{node_id}/config-snapshot",
    dependencies=[LAB_ACCESS],
    summary="Download a node NVRAM snapshot",
    response_class=_IolSnapshotDownload,
    status_code=200,
    responses={200: {"content": {"application/x-tar": {"schema": {"type": "string", "format": "binary"}}}}},
)
async def download_config_snapshot(
    lab_path: str,
    node_id: int,
    current_user: UserRead = Depends(get_current_user),
):
    try:
        scoped_path = _existing_lab_path(lab_path)
        data = await run_in_threadpool(_read_lab_data, scoped_path)
    except LegacyLabSchemaError as exc:
        return _json_error(422, _legacy_schema_response(exc))
    except (FileNotFoundError, NotADirectoryError, IsADirectoryError):
        return _json_error(404, {"code": 404, "status": "fail", "message": "Lab does not exist (60038)."})
    except PermissionError:
        return _json_error(403, {"code": 403, "status": "fail", "message": "Access denied."})
    return _IolSnapshotDownload(data, node_id, generic=True)


@router.post(
    "/{lab_path:path}/nodes/{node_id}/config-backup",
    dependencies=[LAB_ACCESS],
    summary="Capture a node configuration backup",
)
async def capture_config_backup(
    lab_path: str,
    node_id: int,
    current_user: UserRead = Depends(get_current_user),
):
    """Back up the node's persisted configuration files (#428).

    Reads the declared recipe's files from the node's disk: read-only
    extraction while stopped, a point-in-time QMP copy while running. The
    guest is never written to and no guest command is issued.
    """
    try:
        scoped_path = _existing_lab_path(lab_path)
        data = _read_lab_data(scoped_path)
        manifest, cancelled = await run_mutation(
            lambda: NodeRuntimeService().capture_config_backup(data, node_id)
        )
    except LegacyLabSchemaError as exc:
        return _legacy_schema_response(exc)
    except FileNotFoundError:
        return {
            "code": 404,
            "status": "fail",
            "message": "Lab does not exist (60038).",
        }
    except ConfigBackupError as e:
        return {
            "code": e.status,
            "status": "fail",
            "message": e.message,
        }
    except NodeRuntimeError as e:
        return {
            "code": 400,
            "status": "fail",
            "message": str(e),
        }
    except PermissionError as e:
        return {
            "code": 403,
            "status": "fail",
            "message": str(e),
        }

    manifest = manifest if isinstance(manifest, dict) else {}
    captured = [
        entry for entry in manifest.get("files") or [] if isinstance(entry, dict)
    ]
    summary = {
        "name": manifest.get("name"),
        "method": manifest.get("method"),
        "consistency": manifest.get("consistency"),
        "captured_at": manifest.get("captured_at"),
        "template": manifest.get("template"),
        "image": manifest.get("image"),
        "files": len(captured),
        "bytes": sum(int(entry.get("bytes") or 0) for entry in captured),
        "digest": manifest.get("digest"),
    }
    await notify_after_mutation(
        audit_service.record(
            "node.config_backup",
            actor=current_user.username,
            **audit_service.node_context(
                data,
                node_id,
                scoped_path,
                detail={
                    "backup": summary["name"],
                    "method": summary["method"],
                    "consistency": summary["consistency"],
                    "files": summary["files"],
                    "bytes": summary["bytes"],
                    "digest": summary["digest"],
                },
            ),
        ),
        cancelled,
    )
    return {
        "code": 200,
        "status": "success",
        "message": "Node configuration backup captured.",
        "data": summary,
    }


@router.get(
    "/{lab_path:path}/nodes/{node_id}/config-backups",
    dependencies=[LAB_ACCESS],
    summary="List a node's configuration backups",
)
async def list_config_backups(
    lab_path: str,
    node_id: int,
    current_user: UserRead = Depends(get_current_user),
):
    try:
        scoped_path = _existing_lab_path(lab_path)
        data = await run_in_threadpool(_read_lab_data, scoped_path)
    except LegacyLabSchemaError as exc:
        return _json_error(422, _legacy_schema_response(exc))
    except (FileNotFoundError, NotADirectoryError, IsADirectoryError):
        return _json_error(404, {"code": 404, "status": "fail", "message": "Lab does not exist (60038)."})
    except PermissionError:
        return _json_error(403, {"code": 403, "status": "fail", "message": "Access denied."})
    try:
        backups, cancelled = await run_mutation(
            lambda: NodeRuntimeService().list_config_backups(data, node_id)
        )
    except ConfigBackupError as e:
        return _json_error(e.status, {"code": e.status, "status": "fail", "message": e.message})
    except NodeRuntimeError as e:
        return _json_error(400, {"code": 400, "status": "fail", "message": str(e)})
    if cancelled:
        raise asyncio.CancelledError
    return {
        "code": 200,
        "status": "success",
        "message": "Node configuration backups.",
        "data": {"backups": list(backups or [])},
    }


class _ConfigBackupDownload(Response):
    media_type = "application/x-tar"

    def __init__(self, lab_data: dict, node_id: int, backup_name: str):
        super().__init__()
        self.lab_data = lab_data
        self.node_id = node_id
        self.backup_name = backup_name

    async def __call__(self, scope, receive, send):
        # Acquire the descriptor inside the ASGI response lifetime, so cancellation
        # between the route returning and the response starting cannot leak it.
        try:
            archive, cancelled = await run_mutation(
                lambda: NodeRuntimeService().open_config_backup(
                    self.lab_data, self.node_id, self.backup_name
                )
            )
        except ConfigBackupError as exc:
            error = _json_error(
                exc.status, {"code": exc.status, "status": "fail", "message": exc.message}
            )
            await error(scope, receive, send)
            return
        except NodeRuntimeError as exc:
            error = _json_error(400, {"code": 400, "status": "fail", "message": str(exc)})
            await error(scope, receive, send)
            return
        with archive:
            if cancelled:
                raise asyncio.CancelledError
            response = StreamingResponse(
                iter(partial(archive.read, 64 * 1024), b""),
                media_type=self.media_type,
                headers={
                    "Content-Disposition": f'attachment; filename="node-{self.node_id}-config-backup-{self.backup_name}"',
                    "Cache-Control": "private, no-store",
                },
            )
            await response(scope, receive, send)


@router.get(
    "/{lab_path:path}/nodes/{node_id}/config-backups/{backup_name}",
    dependencies=[LAB_ACCESS],
    summary="Download a node configuration backup",
    response_class=_ConfigBackupDownload,
    status_code=200,
    responses={200: {"content": {"application/x-tar": {"schema": {"type": "string", "format": "binary"}}}}},
)
async def download_config_backup(
    lab_path: str,
    node_id: int,
    backup_name: str,
    current_user: UserRead = Depends(get_current_user),
):
    try:
        scoped_path = _existing_lab_path(lab_path)
        data = await run_in_threadpool(_read_lab_data, scoped_path)
    except LegacyLabSchemaError as exc:
        return _json_error(422, _legacy_schema_response(exc))
    except (FileNotFoundError, NotADirectoryError, IsADirectoryError):
        return _json_error(404, {"code": 404, "status": "fail", "message": "Lab does not exist (60038)."})
    except PermissionError:
        return _json_error(403, {"code": 403, "status": "fail", "message": "Access denied."})
    return _ConfigBackupDownload(data, node_id, backup_name)


class ConfigBackupDiffRequest(BaseModel):
    """Body of the config-backup diff route (#767): strict, no extra fields.

    Both names must be published backup archive names — the same pattern the
    readers enforce — so a body can never name a path outside the published
    set, let alone traverse to one.
    """

    model_config = ConfigDict(extra="forbid")

    left_archive: str = Field(min_length=1, description="Published backup archive, the baseline.")
    right_archive: str | None = Field(
        default=None,
        description="Published archive to compare against; omitted or null reads the stopped disk.",
    )

    @field_validator("left_archive", "right_archive")
    @classmethod
    def _published_archive_name(cls, value: str | None) -> str | None:
        if value is not None and not _ARCHIVE_NAME_RE.fullmatch(value):
            raise ValueError("archive names must be published backup archive names")
        return value


@router.post(
    "/{lab_path:path}/nodes/{node_id}/config-backups/diff",
    dependencies=[LAB_ACCESS],
    summary="Compare a configuration backup against another source",
)
async def diff_config_backups(
    lab_path: str,
    node_id: int,
    body: ConfigBackupDiffRequest,
    current_user: UserRead = Depends(get_current_user),
):
    """Review what changed between a verified backup and a second source (#767).

    With ``right_archive`` both sides are published archives; without it the
    right side is the node's own stopped disk. The result carries provenance
    and bounded text diffs; configuration payload bytes never reach logs or
    the audit trail.
    """
    try:
        scoped_path = _existing_lab_path(lab_path)
        data = await run_in_threadpool(_read_lab_data, scoped_path)
        result, cancelled = await run_mutation(
            lambda: NodeRuntimeService().diff_config_backups(
                data, node_id, body.left_archive, body.right_archive
            )
        )
    except LegacyLabSchemaError as exc:
        return _legacy_schema_response(exc)
    except (FileNotFoundError, NotADirectoryError, IsADirectoryError):
        return _json_error(404, {"code": 404, "status": "fail", "message": "Lab does not exist (60038)."})
    except ConfigBackupError as e:
        return _json_error(e.status, {"code": e.status, "status": "fail", "message": e.message})
    except NodeRuntimeError as e:
        return _json_error(400, {"code": 400, "status": "fail", "message": str(e)})
    except PermissionError as e:
        return _json_error(403, {"code": 403, "status": "fail", "message": str(e)})
    if cancelled:
        raise asyncio.CancelledError
    return {
        "code": 200,
        "status": "success",
        "message": "Node configuration diff.",
        "data": result,
    }


class ConfigBackupRestoreReviewRequest(BaseModel):
    """Body of the restore-review route (#767): strict, no extra fields.

    The archive name travels in the path and is validated by the strict
    archive loader itself, so the body carries nothing but the mismatch
    acknowledgement flag.
    """

    model_config = ConfigDict(extra="forbid")

    acknowledge_mismatch: bool = Field(
        default=False,
        description="Acknowledge a template/image mismatch between the archive and the node.",
    )


_RESTORE_DIGEST_RE = re.compile(r"[0-9a-fA-F]{64}")


class ConfigBackupRestoreRequest(BaseModel):
    """Body of the restore route (#767, task 10; branched for tokens in task 12).

    A signed-in session must name ``review_digest``: the digest a restore
    review returned; it must be 64 hexadecimal characters (either case,
    normalized lower) so the body can only name a review, never smuggle
    content. A personal access token leaves it out — its POST asks for a
    pending approval instead of executing (``lab_config_restore_approvals``),
    and the approval binds the review the server computed. The archive name
    travels in the path and is validated by the strict archive loader itself.
    """

    model_config = ConfigDict(extra="forbid")

    review_digest: str | None = Field(
        default=None,
        description="Digest of a current restore review (signed-in sessions only).",
    )
    acknowledge_mismatch: bool = Field(
        default=False,
        description="Acknowledge a template/image mismatch between the archive and the node.",
    )

    @field_validator("review_digest")
    @classmethod
    def _hex_review_digest(cls, value: str | None) -> str | None:
        if value is None:
            return None
        if not _RESTORE_DIGEST_RE.fullmatch(value):
            raise ValueError("review_digest must be 64 hexadecimal characters")
        return value.lower()


@router.post(
    "/{lab_path:path}/nodes/{node_id}/config-backups/{backup_name}/restore-review",
    dependencies=[LAB_ACCESS],
    summary="Review what restoring a configuration backup would change",
)
async def review_config_backup_restore(
    lab_path: str,
    node_id: int,
    backup_name: str,
    body: ConfigBackupRestoreReviewRequest,
    current_user: UserRead = Depends(get_current_user),
):
    """Preview exactly what restoring a verified backup would change (#767).

    The current disk is the baseline and the archive the candidate; the
    result lists every declared recipe path as a create/replace/unchanged/
    disk-only action with per-side provenance and digests, and a
    ``review_digest`` binding the whole review once every mismatch is
    acknowledged. A preview only: nothing is written to the guest, no
    archive is published and nothing is restored. Configuration payload
    bytes never reach logs or the audit trail.
    """
    try:
        scoped_path = _existing_lab_path(lab_path)
        data = await run_in_threadpool(_read_lab_data, scoped_path)
        result, cancelled = await run_mutation(
            lambda: NodeRuntimeService().review_config_backup_restore(
                data, node_id, backup_name, body.acknowledge_mismatch
            )
        )
    except LegacyLabSchemaError as exc:
        return _legacy_schema_response(exc)
    except (FileNotFoundError, NotADirectoryError, IsADirectoryError):
        return _json_error(404, {"code": 404, "status": "fail", "message": "Lab does not exist (60038)."})
    except ConfigBackupError as e:
        return _json_error(e.status, {"code": e.status, "status": "fail", "message": e.message, "reason": e.reason})
    except NodeRuntimeError as e:
        return _json_error(400, {"code": 400, "status": "fail", "message": str(e)})
    except PermissionError as e:
        return _json_error(403, {"code": 403, "status": "fail", "message": str(e)})
    if cancelled:
        raise asyncio.CancelledError
    return {
        "code": 200,
        "status": "success",
        "message": "Node configuration restore review.",
        "data": result,
    }


@router.post(
    "/{lab_path:path}/nodes/{node_id}/config-backups/{backup_name}/restore",
    dependencies=[LAB_ACCESS],
    summary="Restore a reviewed configuration backup into a stopped node",
)
async def restore_config_backup(
    lab_path: str,
    node_id: int,
    backup_name: str,
    body: ConfigBackupRestoreRequest,
    request: Request,
    current_user: UserRead = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Restore a verified backup archive into the node's stopped disk (#767).

    A personal access token does not execute the restore: it asks for a
    pending approval bound to the computed review, which the account's
    signed-in user decides (``lab_config_restore_approvals``, #767 task 12).
    A signed-in session executes directly: the body's ``review_digest`` must
    match a review recomputed against the node's current disk under the node
    lifecycle lock — a changed disk, recipe, archive or unacknowledged
    identity mismatch refuses with the typed reason before anything is
    written. The restore writes only through a staged disk published
    crash-safely over the node's effective disk; a review with nothing to
    write answers ``unchanged`` without touching the disk. The audit trail
    records only archive name/digest, review digest, counts and the outcome —
    never configuration payload or diff text.
    """
    from app.routers import lab_config_restore_approvals

    principal = getattr(request.state, "api_token", None)
    if principal is not None:
        return await lab_config_restore_approvals.request_restore_approval(
            lab_path, node_id, backup_name, body.acknowledge_mismatch, principal, db,
        )
    if body.review_digest is None:
        raise RequestValidationError([{
            "type": "missing", "loc": ("body", "review_digest"),
            "msg": "Field required", "input": body.model_dump(),
        }])

    from app.services.node_disk_ops import DiskOpError

    error: dict[str, Any] | None = None
    data: dict[str, Any] | None = None
    scoped_path = None
    cancelled = False
    try:
        scoped_path = _existing_lab_path(lab_path)
        data = await run_in_threadpool(_read_lab_data, scoped_path)
        result, cancelled = await run_mutation(
            lambda: NodeRuntimeService().restore_config_backup(
                data, node_id, backup_name, body.review_digest, body.acknowledge_mismatch
            )
        )
    except ConfigBackupError as e:
        error = {"code": e.status, "status": "fail", "message": e.message, "reason": e.reason}
    except DiskOpError as e:
        error = {"code": e.code, "status": "fail", "message": str(e), "reason": e.reason}
    except NodeRuntimeError as e:
        error = {"code": 400, "status": "fail", "message": str(e)}
    except PermissionError as e:
        error = {"code": 403, "status": "fail", "message": str(e)}
    except LegacyLabSchemaError as exc:
        return _legacy_schema_response(exc)
    except (FileNotFoundError, NotADirectoryError, IsADirectoryError):
        return _json_error(404, {"code": 404, "status": "fail", "message": "Lab does not exist (60038)."})

    if error is not None:
        if data is not None:
            # The failure is audited with IDs, digests and the typed reason
            # only, then the original error is answered unchanged.
            await audit_service.record(
                "node.config_backup_restore",
                actor=current_user.username,
                **audit_service.node_context(
                    data,
                    node_id,
                    scoped_path,
                    detail={
                        "backup": backup_name,
                        "review_digest": body.review_digest,
                        "acknowledged_mismatch": body.acknowledge_mismatch,
                        "outcome": "failed",
                        "reason": error.get("reason") or "error",
                    },
                ),
            )
        return _json_error(error["code"], error)
    if cancelled:
        raise asyncio.CancelledError
    detail = {
        "backup": result["archive"]["name"],
        "backup_digest": result["archive"]["manifest_sha256"],
        "review_digest": result["review_digest"],
        "counts": result["counts"],
        "restore_outcome": result["outcome"],
    }
    await notify_after_mutation(
        audit_service.record(
            "node.config_backup_restore",
            actor=current_user.username,
            **audit_service.node_context(data, node_id, scoped_path, detail=detail),
        ),
        cancelled,
    )
    return {
        "code": 200,
        "status": "success",
        "message": "Node configuration backup restored.",
        "data": result,
    }


@router.get("/{lab_path:path}/nodes/{node_id}/wipe", dependencies=[LAB_ACCESS],
          summary="Wipe a node",
          description="State-changing GET, kept for API compatibility. Stops the node and deletes its runtime files.",
          )
async def wipe_node(
    lab_path: str,
    node_id: int,
    current_user: UserRead = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
    *,
    purge: bool = False,
):
    try:
        scoped_path = _existing_lab_path(lab_path)
        data = _read_lab_data(scoped_path)
        await cluster_service.require_state(db)
        async with cluster_service.exclusive(str(data.get("id", "")), [node_id]):
            wipe_summary = await _lifecycle(
                lambda lab_data, nid: NodeRuntimeService().wipe_node(lab_data, nid, purge=purge),
                data,
                node_id,
                db,
            )
    except ClusterError as exc:
        return exc.envelope()
    except LegacyLabSchemaError as exc:
        return _legacy_schema_response(exc)
    except FileNotFoundError:
        return {
            "code": 404,
            "status": "fail",
            "message": "Lab does not exist (60038).",
        }
    except NodeRuntimeError as e:
        return {
            "code": 400,
            "status": "fail",
            "message": str(e),
        }
    except PermissionError as e:
        return {
            "code": 403,
            "status": "fail",
            "message": str(e),
        }

    # #701: wipe is a factory reset — a wiped node re-derives its disks from
    # its image on the next start, so a recorded layout leaves with the files.
    await _forget_disk_layout_after_wipe(scoped_path, node_id)

    wipe_summary = wipe_summary or {"retained": [], "purged": []}
    wipe_context = audit_service.node_context(data, node_id, scoped_path)
    wipe_detail = dict(wipe_context.get("detail") or {})
    if purge or wipe_summary["retained"] or wipe_summary["purged"]:
        wipe_detail.update({
            "purge": purge,
            "purged_count": len(wipe_summary["purged"]),
            "retained_count": len(wipe_summary["retained"]),
            "retained_bytes": sum(item.get("bytes") or 0 for item in wipe_summary["retained"]),
        })
    wipe_context["detail"] = wipe_detail
    await audit_service.record("node.wipe", actor=current_user.username, **wipe_context)
    return {
        "code": 200,
        "status": "success",
        "message": (
            "Node cleared (80053). Platform-held configuration backups were kept."
            if wipe_summary["retained"]
            else "Node cleared (80053)."
        ),
        "data": wipe_summary,
    }


@router.post("/{lab_path:path}/nodes/{node_id}/config-backups/purge", dependencies=[LAB_ACCESS],
          summary="Purge a node's platform-held configuration backups",
          description="Permanently deletes the node's retained IOL snapshot and disk configuration "
                      "backups without touching its guest disks. Interactive sessions only.")
async def purge_node_config_backups(
    lab_path: str,
    node_id: int,
    current_user: UserRead = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    try:
        scoped_path = _existing_lab_path(lab_path)
        data = _read_lab_data(scoped_path)
        await cluster_service.require_state(db)
        async with cluster_service.exclusive(str(data.get("id", "")), [node_id]):
            summary = await _lifecycle(NodeRuntimeService().purge_config_backups, data, node_id, db)
    except ClusterError as exc:
        return exc.envelope()
    except LegacyLabSchemaError as exc:
        return _legacy_schema_response(exc)
    except FileNotFoundError:
        return {"code": 404, "status": "fail", "message": "Lab does not exist (60038)."}
    except NodeRuntimeError as e:
        return {"code": 400, "status": "fail", "message": str(e)}
    except PermissionError as e:
        return {"code": 403, "status": "fail", "message": str(e)}

    purged = (summary or {}).get("purged", [])
    purge_context = audit_service.node_context(data, node_id, scoped_path)
    purge_context["detail"] = {
        **(purge_context.get("detail") or {}),
        "purged_count": len(purged),
        "purged_bytes": sum(item.get("bytes") or 0 for item in purged),
    }
    await audit_service.record("node.config_backups_purge", actor=current_user.username, **purge_context)
    return {
        "code": 200,
        "status": "success",
        "message": (
            f"Purged {len(purged)} configuration backup{'s' if len(purged) != 1 else ''}."
            if purged
            else "No platform-held configuration backups to purge."
        ),
        "data": summary or {"retained": [], "purged": []},
    }


@router.get("/{lab_path:path}/nodes/{node_id}/logs", dependencies=[LAB_ACCESS], summary="Node runtime log")
async def node_logs(
    lab_path: str,
    node_id: int,
    tail: int = 200,
    follow: bool = False,
    current_user: UserRead = Depends(get_current_user),
):
    try:
        data = _read_lab_data(_existing_lab_path(lab_path))
    except LegacyLabSchemaError as exc:
        return _legacy_schema_response(exc)
    except FileNotFoundError:
        return {
            "code": 404,
            "status": "fail",
            "message": "Lab does not exist (60038).",
        }
    except PermissionError as e:
        return {
            "code": 403,
            "status": "fail",
            "message": str(e),
        }

    runtime_service = NodeRuntimeService()
    lab_id = str(data.get("id"))
    if follow:
        return StreamingResponse(
            runtime_service.stream_logs(lab_id, node_id, tail=tail),
            media_type="text/plain",
        )

    return {
        "code": 200,
        "status": "success",
        "message": "Node logs fetched.",
        "data": {"logs": await _on_owner(
            lab_id, node_id, lambda: runtime_service.read_logs(lab_id, node_id, tail=tail)
        )},
    }


@router.get("/{lab_path:path}/nodes/{node_id}/console", dependencies=[LAB_ACCESS], summary="Console connection details")
async def node_console(
    lab_path: str,
    node_id: int,
    mode: str = "primary",
    current_user: UserRead = Depends(get_current_user),
):
    # ``mode="second"`` resolves the secondary console session (#268), the
    # same selection the external-console endpoint makes (#269).
    mode = mode.strip().lower()
    if mode not in ("primary", "second"):
        return {"code": 422, "status": "fail", "message": "mode must be 'primary' or 'second'."}
    try:
        scoped_path = _existing_lab_path(lab_path)
        data = _read_lab_data(scoped_path)
        console = await _on_owner(
            str(data.get("id")), node_id,
            lambda: NodeRuntimeService().console_info(data, node_id, mode=mode),
        )
    except LegacyLabSchemaError as exc:
        return _legacy_schema_response(exc)
    except FileNotFoundError:
        return {
            "code": 404,
            "status": "fail",
            "message": "Lab does not exist (60038).",
        }
    except NodeRuntimeError as exc:
        return {
            "code": 400,
            "status": "fail",
            "message": str(exc),
        }
    except PermissionError as e:
        return {
            "code": 403,
            "status": "fail",
            "message": str(e),
        }
    if mode == "second" or str(console.get("console", "")).strip().lower() in {"http", "https"}:
        # The HTML5 launcher applies to the primary console only.
        console["url"] = ""
    else:
        console["url"] = _html5_launcher_url(scoped_path, node_id)
    return {
        "code": 200,
        "status": "success",
        "message": "Node console fetched.",
        "data": console,
    }


@router.get("/{lab_path:path}/nodes/{node_id}/qemu-preview", dependencies=[LAB_ACCESS], summary="Computed QEMU command line")
async def node_qemu_preview(
    lab_path: str,
    node_id: int,
    current_user: UserRead = Depends(get_current_user),
):
    try:
        scoped_path = _existing_lab_path(lab_path)
        data = _read_lab_data(scoped_path)
        preview = await _on_owner(
            str(data.get("id")), node_id,
            lambda: NodeRuntimeService().qemu_command_preview(data, node_id),
        )
    except LegacyLabSchemaError as exc:
        return _legacy_schema_response(exc)
    except FileNotFoundError:
        return {"code": 404, "status": "fail", "message": "Lab does not exist."}
    except NodeRuntimeError as exc:
        return {"code": 400, "status": "fail", "message": str(exc)}

    return {"code": 200, "status": "success", "message": "QEMU command preview.", "data": preview}


@router.get("/{lab_path:path}/nodes/{node_id}/telnet", dependencies=[LAB_ACCESS], summary="Download a telnet:// launcher")
async def node_telnet(
    lab_path: str,
    node_id: int,
    current_user: UserRead = Depends(get_current_user),
):
    try:
        scoped_path = _existing_lab_path(lab_path)
        data = _read_lab_data(scoped_path)
        console = await _on_owner(
            str(data.get("id")), node_id,
            lambda: NodeRuntimeService().console_info(data, node_id),
        )
    except LegacyLabSchemaError as exc:
        return _legacy_schema_response(exc)
    except FileNotFoundError:
        return {
            "code": 404,
            "status": "fail",
            "message": "Lab does not exist (60038).",
        }
    except NodeRuntimeError as exc:
        return {
            "code": 400,
            "status": "fail",
            "message": str(exc),
        }
    except PermissionError as e:
        return {
            "code": 403,
            "status": "fail",
            "message": str(e),
        }

    if console["console"] != "telnet":
        return {
            "code": 400,
            "status": "fail",
            "message": "Node console is not telnet.",
        }

    await audit_service.record_console_open(
        actor=current_user.username,
        lab_data=data,
        node_id=node_id,
        lab_path=scoped_path,
        via="native",
        protocol="telnet",
    )
    body = f"telnet://{console['host']}:{console['port']}\n"
    response = PlainTextResponse(body, media_type="application/x-telnet")
    response.headers["Content-Disposition"] = f'attachment; filename="node-{node_id}.telnet"'
    return response


@router.get("/{lab_path:path}/nodes/{node_id}/rdp", dependencies=[LAB_ACCESS], summary="Download an .rdp launcher")
async def node_rdp(
    lab_path: str,
    node_id: int,
    current_user: UserRead = Depends(get_current_user),
):
    try:
        scoped_path = _existing_lab_path(lab_path)
        data = _read_lab_data(scoped_path)
        console = await _on_owner(
            str(data.get("id")), node_id,
            lambda: NodeRuntimeService().console_info(data, node_id),
        )
    except LegacyLabSchemaError as exc:
        return _legacy_schema_response(exc)
    except FileNotFoundError:
        return {
            "code": 404,
            "status": "fail",
            "message": "Lab does not exist (60038).",
        }
    except NodeRuntimeError as exc:
        return {
            "code": 400,
            "status": "fail",
            "message": str(exc),
        }
    except PermissionError as e:
        return {
            "code": 403,
            "status": "fail",
            "message": str(e),
        }

    if console["console"] != "rdp":
        return {
            "code": 400,
            "status": "fail",
            "message": "Node console is not RDP.",
        }

    await audit_service.record_console_open(
        actor=current_user.username,
        lab_data=data,
        node_id=node_id,
        lab_path=scoped_path,
        via="native",
        protocol="rdp",
    )
    body = "\n".join(
        [
            f"full address:s:{console['host']}:{console['port']}",
            "prompt for credentials:i:1",
            "administrative session:i:0",
        ]
    )
    response = PlainTextResponse(body, media_type="application/x-rdp")
    response.headers["Content-Disposition"] = f'attachment; filename="node-{node_id}.rdp"'
    return response


# External console launch (#269): the OS protocol handlers behind
# telnet://, vnc://, rdp://, ssh://, http:// and https:// URLs. The endpoint
# advertises the externally reachable host plus the node's console port so the
# client can dial the console directly: EXTERNAL_CONSOLE_HOST, or the browsing
# address for a web console on this host. Credentials are never embedded —
# the URL surface is host:port only, and access is guarded exactly like the
# sibling console routes.
_EXTERNAL_CONSOLE_SCHEMES = {
    "telnet": "telnet",
    "vnc": "vnc",
    "rdp": "rdp",
    "ssh": "ssh",
    "http": "http",
    "https": "https",
}

# Consoles a browser opens by address instead of an OS scheme handler.
_WEB_CONSOLE_MODES = {"http", "https"}

_HOSTNAME_LABEL_RE = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?$")
_FORBIDDEN_HOST_CHARS_RE = re.compile(r"[\x00-\x1f\x7f/\\@\s%]")


def _is_valid_port_text(port_text: str) -> bool:
    return bool(port_text) and port_text.isascii() and port_text.isdigit() and (1 <= int(port_text) <= 65535)


def _normalize_external_host_candidate(raw: str | None) -> str:
    """An IPv4 address or hostname, optionally with a port; anything else is ``""``."""
    if raw is None:
        return ""
    raw_text = str(raw)
    if _FORBIDDEN_HOST_CHARS_RE.search(raw_text):
        return ""
    candidate = raw_text.strip()
    if not candidate:
        return ""
    host_only = candidate
    if candidate.count(":") == 1:
        host_part, port_part = candidate.rsplit(":", 1)
        if not _is_valid_port_text(port_part):
            return ""
        host_only = host_part
    elif ":" in candidate:
        # IPv6 literals, bracketed or not: console listeners bind IPv4 only.
        return ""
    try:
        ip = ipaddress.ip_address(host_only)
    except ValueError:
        ip = None
    if ip is not None:
        return ip.compressed if ip.version == 4 else ""
    if not host_only or len(host_only) > 253 or host_only.endswith("."):
        return ""
    if all(_HOSTNAME_LABEL_RE.fullmatch(label) for label in host_only.split(".")):
        return host_only
    return ""


def _request_host(request: Request | None) -> str:
    """The validated raw ``Host`` header."""
    if request is None:
        return ""
    headers = getattr(request, "headers", None) or {}
    # Only inspect raw Host header; never trust X-Forwarded-Host or proxy-rewritten request.url.hostname.
    raw_host = headers.get("host") or headers.get("Host")
    return _normalize_external_host_candidate(raw_host)


def _external_console_disabled() -> dict[str, Any]:
    return {
        "code": 400,
        "status": "fail",
        "message": (
            "External console launching is disabled: no externally reachable "
            "console host is configured."
        ),
    }


@router.get("/{lab_path:path}/nodes/{node_id}/external-console", dependencies=[LAB_ACCESS])
async def node_external_console(
    lab_path: str,
    node_id: int,
    mode: str = "primary",
    request: Request = None,
    current_user: UserRead = Depends(get_current_user),
):
    """Advertise an externally reachable console endpoint for a running node.

    Returns ``{mode, scheme, host, port, console}`` where ``scheme`` is one of
    ``telnet|vnc|rdp|ssh|http|https`` and ``host`` is ``EXTERNAL_CONSOLE_HOST``,
    or the browsing address for an http/https console on this host.
    """
    mode_normalized = (mode or "primary").strip().lower()
    if mode_normalized not in {"primary", "second"}:
        return {"code": 422, "status": "fail", "message": "mode must be 'primary' or 'second'."}

    external_host = str(getattr(get_settings(), "EXTERNAL_CONSOLE_HOST", "") or "").strip()
    try:
        scoped_path = _existing_lab_path(lab_path)
        data = _read_lab_data(scoped_path)
        runtime_service = NodeRuntimeService()
        lab_id = str(data.get("id", "")).strip()
        node = data.get("nodes", {}).get(str(node_id), {})
        requested_mode = node.get("second_console") if mode_normalized == "second" else node.get("console", "telnet")
        if not external_host and str(requested_mode).strip().lower() not in _WEB_CONSOLE_MODES:
            return _external_console_disabled()

        # Registry-authoritative liveness (#262): a persisted status=2 on a
        # stopped node must not yield a dialable-looking endpoint.
        if not runtime_service.is_node_running(lab_id, node_id):
            return {
                "code": 400,
                "status": "fail",
                "message": f"Node is not running: {node_id}.",
            }

        if mode_normalized == "second" and not node.get("second_console"):
            return {
                "code": 400,
                "status": "fail",
                "message": f"Node has no secondary console: {node_id}.",
            }

        # console_info re-spawns a dead docker console proxy before reporting
        # the port, so the advertised host:port actually accepts connections.
        # mode="second" (#268) resolves the secondary console session — its
        # port is wildcard-bound too while external consoles are enabled.
        console = await _on_owner(
            lab_id, node_id,
            lambda: runtime_service.console_info(data, node_id, mode=mode_normalized),
        )
    except LegacyLabSchemaError as exc:
        return _legacy_schema_response(exc)
    except FileNotFoundError:
        return {
            "code": 404,
            "status": "fail",
            "message": "Lab does not exist (60038).",
        }
    except NodeRuntimeError as exc:
        return {
            "code": 400,
            "status": "fail",
            "message": str(exc),
        }
    except PermissionError as e:
        return {
            "code": 403,
            "status": "fail",
            "message": str(e),
        }

    console_mode = str(console.get("console", "telnet"))
    scheme = _EXTERNAL_CONSOLE_SCHEMES.get(console_mode)
    if scheme is None:
        return {
            "code": 400,
            "status": "fail",
            "message": f"Console mode '{console_mode}' has no native client launch support.",
        }

    port = int(console.get("port", 0))
    if port <= 0:
        return {
            "code": 400,
            "status": "fail",
            "message": "Node console port is not available.",
        }
    if not external_host:
        # Another host's port is a relay on the controller loopback unless a
        # host is configured, so only a web console on this host can fall back.
        if console_mode in _WEB_CONSOLE_MODES and cluster_registry.remote(lab_id, node_id) is None:
            external_host = _request_host(request)
        if not external_host:
            return _external_console_disabled()

    # #300: the console is being handed to a client that dials the node
    # directly — this hand-off is the only moment the server sees it.
    await audit_service.record_console_open(
        actor=current_user.username,
        lab_data=data,
        node_id=node_id,
        lab_path=scoped_path,
        console=mode_normalized,
        via="external",
        protocol=console_mode,
    )
    return {
        "code": 200,
        "status": "success",
        "message": "External console endpoint fetched.",
        "data": {
            "mode": mode_normalized,
            "scheme": scheme,
            "host": external_host,
            "port": port,
            "console": console_mode,
        },
    }


@router.get(
    "/{lab_path:path}/nodes/{node_id}/html5",
    dependencies=[LAB_ACCESS],
    summary="Open the HTML5 console",
    description=(
        "Redirects (`307`) to the in-browser console URL. Optional `foreground` and "
        "`background` query parameters (`#RRGGBB`) override the terminal colors of the "
        "active appearance theme for this session."
    ),
)
async def node_html5(
    lab_path: str,
    node_id: int,
    console: str = "primary",
    attachment: str | None = None,
    current_user: UserRead = Depends(get_current_user),
    request: Request = None,
    *,
    foreground: Annotated[str | None, Query(pattern=r"^#[0-9a-fA-F]{6}$")] = None,
    background: Annotated[str | None, Query(pattern=r"^#[0-9a-fA-F]{6}$")] = None,
    font_name: Annotated[
        str | None,
        Query(min_length=1, max_length=64, pattern=r"^[^\x00-\x1f\x7f]*\S[^\x00-\x1f\x7f]*$"),
    ] = None,
    font_size: Annotated[int | None, Query(ge=6, le=72)] = None,
):
    # #268 — ``console`` selects which declared console session to open:
    # ``primary`` (default) or ``second`` when the node exposes one.
    if console not in ("primary", "second"):
        return {
            "code": 400,
            "status": "fail",
            "message": f"Unknown console mode {console!r}; expected 'primary' or 'second'.",
        }
    # #429 — ``attachment`` is the nonce the canvas generated for this one
    # launch, so a snippet run can later resolve exactly this relay among the
    # account's windows. Older clients omit it.
    if (problem := attachment_problem(attachment)) is not None:
        return {"code": 400, "status": "fail", "message": problem}

    if not getattr(current_user, "html5", True):
        return {
            "code": 403,
            "status": "fail",
            "message": "HTML5 console access is disabled for this user.",
        }

    try:
        scoped_path = _existing_lab_path(lab_path)
        data = _read_lab_data(scoped_path)
        runtime_service = NodeRuntimeService()
        console_info = await _on_owner(
            str(data.get("id")), node_id,
            lambda: runtime_service.console_info(data, node_id, mode=console),
        )
    except LegacyLabSchemaError as exc:
        return _legacy_schema_response(exc)
    except FileNotFoundError:
        return {
            "code": 404,
            "status": "fail",
            "message": "Lab does not exist (60038).",
        }
    except NodeRuntimeError as exc:
        return {
            "code": 400,
            "status": "fail",
            "message": str(exc),
        }
    except PermissionError as e:
        return {
            "code": 403,
            "status": "fail",
            "message": str(e),
        }

    try:
        settings = get_settings()
        console_host = console_info["host"]
        console_port = int(console_info["port"])
        recording = None
        if console_info["console"] == "telnet" and _console_relay_needed():
            try:
                lab_file = _recording_lab_file(scoped_path)
            except (PermissionError, ValueError):
                recording = None
            else:
                recording = await get_console_recorder().start_session(
                    lab_id=recording_lab_id(lab_file, data),
                    lab_file=lab_file,
                    lab_name=str((data.get("meta") or {}).get("name") or lab_path),
                    node_id=node_id,
                    node_name=(data.get("nodes", {}).get(str(node_id)) or {}).get("name") or console_info["name"],
                    target_host=console_host,
                    target_port=console_port,
                    username=current_user.username,
                    mode=console,
                    attachment=attachment or None,
                )
            if recording is not None:
                console_port = recording.listen_port
        credentials, rdp_options = await asyncio.to_thread(
            runtime_service.console_login, data, node_id, console_info["console"]
        )
        color_scheme = terminal_color_scheme(foreground, background)
        resolved_font_name = font_name.strip() if font_name else None
        if settings.GUACAMOLE_DATABASE_URL.strip():
            # The secondary session gets its own stable connection key so the
            # two consoles of one node never share a Guacamole connection.
            connection_key = f"{data.get('id', lab_path)}:{node_id}:{console_info['console']}"
            if console == "second":
                connection_key = f"{data.get('id', lab_path)}:{node_id}:second:{console_info['console']}"
            html5_url = await GuacamoleDatabaseService().create_console_url(
                current_user,
                host=console_host,
                port=console_port,
                protocol=console_info["console"],
                connection_name=console_info["name"],
                connection_key=connection_key,
                credentials=credentials,
                rdp_options=rdp_options,
                color_scheme=color_scheme,
                font_name=resolved_font_name,
                font_size=font_size,
            )
        else:
            html5_url = await Html5SessionService().create_console_url(
                current_user,
                host=console_host,
                port=console_port,
                protocol=console_info["console"],
                connection_name=console_info["name"],
                credentials=credentials,
                rdp_options=rdp_options,
                color_scheme=color_scheme,
                font_name=resolved_font_name,
                font_size=font_size,
            )
    except (Html5SessionError, GuacamoleDatabaseError, NodeRuntimeError) as exc:
        return {
            "code": 500,
            "status": "fail",
            "message": str(exc),
        }

    # #300: one request here is one console genuinely opened — the page
    # never restores tabs on load, and re-opening an open console only
    # focuses it.
    await audit_service.record_console_open(
        actor=current_user.username,
        lab_data=data,
        node_id=node_id,
        lab_path=scoped_path,
        console=console,
        via="html5",
        protocol=console_info["console"],
    )
    if request is not None:
        launch_target = request.url.path
        if request.url.query:
            launch_target = f"{launch_target}?{request.url.query}"
        separator = "&" if "?" in html5_url else "?"
        html5_url = f"{html5_url}{separator}novaVeLaunch={quote(launch_target, safe='')}"
    return RedirectResponse(url=html5_url, status_code=307)


@router.post("/{lab_path:path}/nodes/{node_id}/console/close", dependencies=[LAB_ACCESS])
async def node_console_close(
    lab_path: str,
    node_id: int,
    console: str = "primary",
    current_user: UserRead = Depends(get_current_user),
):
    """The lab page reports that an in-browser console was closed (#300).

    Closing a tab only unloads an iframe, so nothing else tells the server
    a console session ended. The report is sent with ``keepalive`` and can
    arrive while the page is being torn down, so it stays cheap: the scope
    check is enforced, and the lab is read only to name the node — a lab
    deleted while its console was open still gets its close recorded.
    """
    if console not in ("primary", "second"):
        return {
            "code": 400,
            "status": "fail",
            "message": f"Unknown console mode {console!r}; expected 'primary' or 'second'.",
        }
    try:
        scoped_path = _existing_lab_path(lab_path)
    except PermissionError as e:
        return {
            "code": 403,
            "status": "fail",
            "message": str(e),
        }
    try:
        data = _read_lab_data(scoped_path)
    except Exception:  # noqa: BLE001 — naming the node is best-effort
        data = None

    duration = await audit_service.record_console_close(
        actor=current_user.username,
        lab_data=data,
        node_id=node_id,
        lab_path=scoped_path,
        console=console,
    )
    return {
        "code": 200,
        "status": "success",
        "message": "Console close recorded.",
        "data": {"duration": duration},
    }


# Superseded by networks.py, which main.py mounts before this router and
# therefore serves these three routes. Kept for include-order safety, but
# left out of the schema so the spec documents the handler that runs.
@router.get("/{lab_path:path}/networks", dependencies=[LAB_ACCESS], include_in_schema=False)
async def list_networks(
    lab_path: str,
    current_user: UserRead = Depends(get_current_user),
):
    try:
        data = _read_lab_data(_existing_lab_path(lab_path))
    except LegacyLabSchemaError as exc:
        return _legacy_schema_response(exc)
    except FileNotFoundError:
        return {
            "code": 404,
            "status": "fail",
            "message": "Lab does not exist (60038).",
        }
    except PermissionError as e:
        return {
            "code": 403,
            "status": "fail",
            "message": str(e),
        }

    return {
        "code": 200,
        "status": "success",
        "message": "Successfully listed networks (60004).",
        "data": data.get("networks", {}),
    }


@router.post("/{lab_path:path}/networks", dependencies=[LAB_ACCESS], include_in_schema=False)
async def create_network(
    lab_path: str,
    request: NetworkCreate,
    current_user: UserRead = Depends(get_current_user),
):
    try:
        scoped_path = _existing_lab_path(lab_path)
    except PermissionError as e:
        return {
            "code": 403,
            "status": "fail",
            "message": str(e),
        }

    # #328: the id and the write come from the file as it is under the lock.
    async with _locked_lab(scoped_path) as (lab, error):
        if error is not None:
            return error
        data = lab.data
        networks = data.setdefault("networks", {})
        try:
            next_id = allocate_network_id(data)
        except LabIdExhaustedError as exc:
            # Unsaved, so the lab file is exactly as it was.
            return _id_exhausted_response(exc)
        network = {
            "id": next_id,
            "name": request.name,
            "type": request.type,
            "left": request.left,
            "top": request.top,
            "icon": "01-Cloud-Default.svg",
            "width": 0,
            "style": "Solid",
            "linkstyle": "Straight",
            "color": "",
            "label": "",
            "visibility": True,
            "implicit": False,
            "smart": -1,
            "config": {},
        }
        networks[str(next_id)] = network
        lab.save()
    network["count"] = 0

    return {
        "code": 200,
        "status": "success",
        "message": "Network created successfully.",
        "data": network,
        # #248: post-write revision for the editor's next If-Match write.
        "revision": lab.revision,
    }


@router.put("/{lab_path:path}/networks/{network_id}", dependencies=[LAB_ACCESS])
async def update_network(
    lab_path: str,
    network_id: int,
    request: NetworkUpdate,
    current_user: UserRead = Depends(get_current_user),
):
    try:
        scoped_path = _existing_lab_path(lab_path)
    except PermissionError as e:
        return {
            "code": 403,
            "status": "fail",
            "message": str(e),
        }

    # #328: validate and apply against the file as it is under the lock. A
    # NAT-Cloud edit is handed to the network service after the lock is
    # released; it takes the lock itself and validates again.
    async with _locked_lab(scoped_path) as (lab, error):
        if error is not None:
            return error
        data = lab.data
        network = data.get("networks", {}).get(str(network_id))
        if not network:
            return {
                "code": 404,
                "status": "fail",
                "message": "Network does not exist.",
            }

        # Bridge-Cloud security: same rule as ``NetworkService.patch_network``
        # — refuse type↔bridge_cloud transitions and refuse setting
        # ``config.host_bridge`` on a non-bridge_cloud record.  See plan
        # §6.2 T2 + .omc/plans/bridge-cloud-feature.md.
        patch = request.model_dump(exclude_unset=True)
        current_type = str(network.get("type", "linux_bridge") or "linux_bridge")
        new_type = patch.get("type")
        if new_type is not None and new_type != current_type:
            if new_type == "bridge_cloud" or current_type == "bridge_cloud":
                return {
                    "code": 422,
                    "status": "fail",
                    "message": (
                        "Cannot mutate network type to/from 'bridge_cloud' via "
                        "update; delete and recreate the network instead."
                    ),
                }
        new_config = patch.get("config")
        if isinstance(new_config, dict) and "host_bridge" in new_config:
            if current_type != "bridge_cloud":
                return {
                    "code": 422,
                    "status": "fail",
                    "message": (
                        "config.host_bridge is only valid on bridge_cloud "
                        "networks; cannot set it on a non-bridge_cloud record."
                    ),
                }
        # #668: same narrow allowlist as NetworkService.patch_network —
        # rename/placement fields only (an identical ``type`` echo is a
        # no-op); any ``config`` (even empty) stays refused so
        # ``host_bridge`` cannot be re-targeted after create.
        if current_type == "bridge_cloud":
            allowed = {"name", "left", "top", "icon", "visibility"}
            keys = set(patch)
            if new_type is not None and new_type == current_type:
                keys.discard("type")
            if "config" in patch or not keys <= allowed:
                return {
                    "code": 422,
                    "status": "fail",
                    "message": (
                        "Cannot mutate config on a bridge_cloud network; "
                        "delete and recreate to retarget the host bridge."
                    ),
                }

        violation = patch_violation(network, patch)
        if violation:
            return {"code": 422, "status": "fail", "message": violation}

        before = dict(network)
        retype = new_type is not None and new_type != current_type
        # Settings and type changes take the validated path: NAT-Cloud (#320)
        # and bridge DHCP (#325) also change host state.
        validated_edit = isinstance(new_config, dict) or retype
        if not validated_edit:
            for field, value in patch.items():
                if value is not None:
                    network[field] = value
            lab.save()

    if validated_edit:
        try:
            updated, _event_type = await network_service.patch_network(
                scoped_path,
                network_id,
                patch,
                can_open=lambda other: _can_open_lab(current_user, other),
            )
        except NetworkServiceError as exc:
            body = {
                "code": exc.code,
                "status": "fail",
                "message": exc.message,
                **exc.extra,
            }
            return JSONResponse(status_code=exc.code, content=body)
        changes = audit_service.field_changes(before, updated)
        if changes:
            await audit_service.record(
                "network.update",
                actor=current_user.username,
                **audit_service.network_context(
                    data, updated, scoped_path, detail={"changes": changes}
                ),
            )
        return {
            "code": 200,
            "status": "success",
            "message": "Network updated successfully.",
            "data": updated,
            "revision": LabService.read_meta_revision_static(scoped_path),
        }

    changes = audit_service.field_changes(before, network)
    if changes:
        await audit_service.record(
            "network.update",
            actor=current_user.username,
            **audit_service.network_context(
                data, network_id, scoped_path, detail={"changes": changes}
            ),
        )
    return {
        "code": 200,
        "status": "success",
        "message": "Network updated successfully.",
        "data": network,
        # #248: post-write revision for the editor's next If-Match write.
        "revision": lab.revision,
    }


@router.delete("/{lab_path:path}/networks/{network_id}", dependencies=[LAB_ACCESS], include_in_schema=False)
async def delete_network(
    lab_path: str,
    network_id: int,
    current_user: UserRead = Depends(get_current_user),
):
    try:
        scoped_path = _existing_lab_path(lab_path)
    except PermissionError as e:
        return {
            "code": 403,
            "status": "fail",
            "message": str(e),
        }

    # #328: remove the network from the file as it is under the lock.
    async with _locked_lab(scoped_path) as (lab, error):
        if error is not None:
            return error
        data = lab.data
        networks = data.get("networks", {})
        if str(network_id) not in networks:
            return {
                "code": 404,
                "status": "fail",
                "message": "Network does not exist.",
            }

        # #603: record the ids in use, the deleted ones included, before they are freed.
        keep_ids_retired(data)
        networks.pop(str(network_id))
        for node in data.get("nodes", {}).values():
            for interface in node.get("interfaces", []):
                if interface.get("network_id") == network_id:
                    interface["network_id"] = 0

        data["topology"] = [
            link
            for link in data.get("topology", [])
            if link.get("network_id") != network_id
            and link.get("source") != f"network{network_id}"
            and link.get("destination") != f"network{network_id}"
        ]
        # Issue #174 follow-up: also drop v2 links[] entries referencing the
        # deleted network — write_lab_json_static no longer regenerates
        # links[] from topology[] for v2 labs.
        data["links"] = [
            link
            for link in data.get("links", []) or []
            if not (
                isinstance(link, dict)
                and (
                    (isinstance(link.get("from"), dict) and link["from"].get("network_id") == network_id)
                    or (isinstance(link.get("to"), dict) and link["to"].get("network_id") == network_id)
                )
            )
        ]
        lab.save()

    return {
        "code": 200,
        "status": "success",
        "message": "Network deleted successfully.",
        # #248: post-write revision for the editor's next If-Match write.
        "revision": lab.revision,
    }


# ---------------------------------------------------------------------------
# US-063 / US-064: per-resource node-interface PATCH/GET + bulk-PUT layout
# ---------------------------------------------------------------------------

_LAYOUT_NODE_ALLOWED = {"id", "left", "top"}
_LAYOUT_NETWORK_ALLOWED = {"id", "left", "top"}
_LAYOUT_TOP_ALLOWED = {"nodes", "networks", "viewport", "defaults"}
_LAYOUT_DEFAULTS_ALLOWED = {"link_style"}
_LAYOUT_VIEWPORT_ALLOWED = {"x", "y", "zoom"}


def _interface_network_id(lab_data: dict, node_id: int, interface_index: int) -> int:
    node = (lab_data.get("nodes") or {}).get(str(node_id)) or {}
    interfaces = node.get("interfaces") or []
    if 0 <= interface_index < len(interfaces):
        iface = interfaces[interface_index]
        if isinstance(iface, dict):
            value = iface.get("network_id", 0)
            try:
                return int(value or 0)
            except (TypeError, ValueError):
                return 0
    return 0


@router.patch("/{lab_path:path}/nodes/{node_id}/interfaces/{interface_index}", dependencies=[LAB_ACCESS])
async def patch_node_interface(
    lab_path: str,
    node_id: int,
    interface_index: int,
    body: dict = Body(...),
    current_user: UserRead = Depends(get_current_user),
):
    try:
        scoped_path = _existing_lab_path(lab_path)
    except PermissionError as e:
        return {"code": 403, "status": "fail", "message": str(e)}

    normalized = _normalize_relative_lab_path(scoped_path)

    async with _locked_lab(normalized) as (lab, error):
        if error is not None:
            return error
        data = lab.data

        node = (data.get("nodes") or {}).get(str(node_id))
        if not isinstance(node, dict):
            return {"code": 404, "status": "fail", "message": "Node does not exist."}
        interfaces = node.get("interfaces") or []
        if not (0 <= interface_index < len(interfaces)):
            return {"code": 404, "status": "fail", "message": "Interface does not exist."}
        iface = interfaces[interface_index]
        if not isinstance(iface, dict):
            return {"code": 404, "status": "fail", "message": "Interface does not exist."}
        before_mac = iface.get("planned_mac")

        new_mac = body.get("planned_mac")
        # null clears the address; anything else has to be one a NIC can use.
        if new_mac is not None and not is_unicast_mac(str(new_mac).strip().lower()):
            return _json_error(422, {
                "code": 422,
                "status": "fail",
                "message": "planned_mac must be a nonzero unicast address such as 02:00:00:00:00:01.",
            })
        if "planned_mac" in body and new_mac:
            mac_lower = str(new_mac).strip().lower()
            network_id = _interface_network_id(data, node_id, interface_index) or 0
            suggested = planned_mac_collision(normalized, node_id, interface_index, network_id, mac_lower)
            if suggested is not None:
                return {
                    "code": 409,
                    "status": "fail",
                    "message": "mac collision",
                    "suggested_mac": suggested,
                }
            iface["planned_mac"] = mac_lower
        elif "planned_mac" in body and new_mac is None:
            iface["planned_mac"] = None

        if "port_position" in body:
            iface["port_position"] = body["port_position"]

        data.pop("topology", None)
        lab.save()

        _recompute_mac_registry(normalized, data)

        derived_network_id = _interface_network_id(data, node_id, interface_index)
        response_iface = {
            "index": iface.get("index", interface_index),
            "name": iface.get("name", ""),
            "planned_mac": iface.get("planned_mac"),
            "port_position": iface.get("port_position"),
            "network_id": derived_network_id,
            "live_mac": None,
        }

    # #300: a changed MAC address is a node configuration change. A moved
    # port is layout, like a moved node, and is not an event.
    if iface.get("planned_mac") != before_mac:
        await audit_service.record(
            "node.update",
            actor=current_user.username,
            **audit_service.node_context(
                data,
                node_id,
                scoped_path,
                detail={
                    "changes": {
                        f"{iface.get('name') or f'eth{interface_index}'}.planned_mac": {
                            "from": before_mac,
                            "to": iface.get("planned_mac"),
                        }
                    }
                },
            ),
        )

    await ws_hub.publish(
        normalized,
        "interface_updated",
        {
            "node_id": int(node_id),
            "interface_index": int(interface_index),
            "interface": response_iface,
        },
    )

    return {
        "code": 200,
        "status": "success",
        "message": "Interface updated successfully.",
        "interface": response_iface,
        # #248: post-write revision for the editor's next If-Match write.
        "revision": lab.revision,
    }


@router.get("/{lab_path:path}/nodes/{node_id}/interfaces/v2", dependencies=[LAB_ACCESS], summary="List node interfaces (v2)")
async def list_node_interfaces_v2(
    lab_path: str,
    node_id: int,
    current_user: UserRead = Depends(get_current_user),
):
    try:
        data = _read_lab_data(_existing_lab_path(lab_path))
    except LegacyLabSchemaError as exc:
        return _legacy_schema_response(exc)
    except FileNotFoundError:
        return {"code": 404, "status": "fail", "message": "Lab does not exist (60038)."}
    except PermissionError as e:
        return {"code": 403, "status": "fail", "message": str(e)}

    node = (data.get("nodes") or {}).get(str(node_id))
    if not isinstance(node, dict):
        return {"code": 404, "status": "fail", "message": "Node does not exist."}

    interfaces = []
    for index, iface in enumerate(node.get("interfaces", []) or []):
        if not isinstance(iface, dict):
            continue
        interfaces.append({
            "index": iface.get("index", index),
            "name": iface.get("name", ""),
            "planned_mac": iface.get("planned_mac"),
            "port_position": iface.get("port_position"),
            "network_id": _interface_network_id(data, node_id, index),
            "live_mac": None,
        })

    return {
        "code": 200,
        "status": "success",
        "message": "Successfully listed interfaces.",
        "data": interfaces,
    }


@router.get("/{lab_path:path}/nodes/{node_id}/interfaces/{idx}/live_mac", dependencies=[LAB_ACCESS],
          summary="Live MAC addresses learned on an interface")
async def get_interface_live_mac(
    lab_path: str,
    node_id: int,
    idx: int,
    current_user: UserRead = Depends(get_current_user),
):
    try:
        scoped_path = _existing_lab_path(lab_path)
        data = _read_lab_data(scoped_path)
    except LegacyLabSchemaError as exc:
        return _legacy_schema_response(exc)
    except FileNotFoundError:
        return {"code": 404, "status": "fail", "message": "Lab does not exist (60038)."}
    except PermissionError as e:
        return {"code": 403, "status": "fail", "message": str(e)}

    node = (data.get("nodes") or {}).get(str(node_id))
    if not isinstance(node, dict):
        return {"code": 404, "status": "fail", "message": "Node does not exist."}

    interfaces = node.get("interfaces") or []
    if not (0 <= idx < len(interfaces)):
        return {"code": 404, "status": "fail", "message": "Interface does not exist."}

    lab_id = str(data.get("id", "")).strip()
    runtime_service = NodeRuntimeService()
    result = await _on_owner(
        lab_id, node_id,
        lambda: runtime_service.read_live_mac(lab_id, node_id, idx, lab_data=data),
    )

    path = _normalize_relative_lab_path(scoped_path)
    labs_dir = _labs_dir()
    if await find_runtime_lab_path(labs_dir, lab_id) != path:
        return result
    await publish_runtime_event(
        ws_hub,
        labs_dir,
        lab_id,
        "interface_live_mac",
        {
            "node_id": int(node_id),
            "interface_index": int(idx),
            "state": result.get("state"),
            "planned_mac": result.get("planned_mac"),
            "live_mac": result.get("live_mac"),
            "reason": result.get("reason"),
        },
        path=path,
        rev=lab_id,
    )

    return result


def _layout_validate_and_collect_forbidden(body: dict) -> list[str]:
    forbidden: list[str] = []
    if not isinstance(body, dict):
        return ["<body>"]
    for key in body.keys():
        if key not in _LAYOUT_TOP_ALLOWED:
            forbidden.append(key)

    nodes = body.get("nodes")
    if isinstance(nodes, list):
        for entry in nodes:
            if not isinstance(entry, dict):
                forbidden.append("nodes[*]")
                continue
            for k in entry.keys():
                if k not in _LAYOUT_NODE_ALLOWED:
                    forbidden.append(f"nodes[*].{k}")
    elif nodes is not None:
        forbidden.append("nodes")

    networks = body.get("networks")
    if isinstance(networks, list):
        for entry in networks:
            if not isinstance(entry, dict):
                forbidden.append("networks[*]")
                continue
            for k in entry.keys():
                if k not in _LAYOUT_NETWORK_ALLOWED:
                    forbidden.append(f"networks[*].{k}")
    elif networks is not None:
        forbidden.append("networks")

    viewport = body.get("viewport")
    if isinstance(viewport, dict):
        for k in viewport.keys():
            if k not in _LAYOUT_VIEWPORT_ALLOWED:
                forbidden.append(f"viewport.{k}")
    elif viewport is not None:
        forbidden.append("viewport")

    defaults = body.get("defaults")
    if isinstance(defaults, dict):
        for k in defaults.keys():
            if k not in _LAYOUT_DEFAULTS_ALLOWED:
                forbidden.append(f"defaults.{k}")
    elif defaults is not None:
        forbidden.append("defaults")

    # Deduplicate while preserving order.
    seen: set[str] = set()
    unique: list[str] = []
    for item in forbidden:
        if item not in seen:
            seen.add(item)
            unique.append(item)
    return unique


def _layout_position(record: dict) -> dict[str, int] | None:
    """Read a position the integer-only layout writer can restore exactly."""
    left, top = record.get("left", 0), record.get("top", 0)
    if type(left) is int and type(top) is int:
        return {"left": left, "top": top}
    return None


@router.put(
    "/{lab_path:path}/layout",
    dependencies=[LAB_ACCESS],
    summary="Save the canvas layout",
    description=(
        "Node and network positions only: a payload that changes the structure "
        "is refused with `409`. Accepts an `If-Match` header carrying the last "
        "seen `revision`; answers `412` when the lab changed in the meantime."
    ),
)
async def put_layout(
    lab_path: str,
    request: Request,
    body: dict = Body(...),
    current_user: UserRead = Depends(get_current_user),
    strict_positions: Annotated[bool, Query(description="Refuse the layout if a position target is missing.")] = False,
):
    try:
        scoped_path = _existing_lab_path(lab_path)
    except PermissionError as e:
        return {"code": 403, "status": "fail", "message": str(e)}

    forbidden = _layout_validate_and_collect_forbidden(body)
    if forbidden:
        return JSONResponse(
            status_code=409,
            content={
                "code": 409,
                "status": "fail",
                "message": "structural mutation forbidden",
                "forbidden_fields": forbidden,
            },
        )

    normalized = _normalize_relative_lab_path(scoped_path)

    affected_nodes: list[int] = []
    affected_networks: list[int] = []
    expected_lab_id = request.headers.get("x-nova-lab-id")
    positions = []

    async with _locked_lab(normalized) as (lab, error):
        if error is not None:
            return error
        data = lab.data
        if expected_lab_id is not None and expected_lab_id != str(data.get("id") or ""):
            return JSONResponse(status_code=412, content={
                "code": 412, "status": "fail", "reason": "lab_identity_changed",
                "message": "A different lab now occupies this path.",
            })

        # #245: optimistic concurrency — a stale client (racing reload or a
        # second tab) must get 412 instead of silently reverting newer state.
        mismatch = _if_match_mismatch(request, data)
        if mismatch is not None:
            return JSONResponse(
                status_code=412,
                content={
                    "code": 412,
                    "status": "fail",
                    "message": "Lab changed elsewhere; reload and re-apply (stale revision).",
                    "revision": mismatch,
                },
            )

        position_groups = (
            ("node", body.get("nodes") or [], data.get("nodes") or {}, affected_nodes),
            ("network", body.get("networks") or [], data.get("networks") or {}, affected_networks),
        )
        if strict_positions and any(
            entry.get("id") is None or not isinstance(records.get(str(entry["id"])), dict)
            for _, entries, records, _ in position_groups
            for entry in entries
        ):
            return _json_error(409, {
                "code": 409, "status": "fail", "reason": "layout_target_missing",
                "message": "A node or network in this layout no longer exists.",
            })

        originals = {}
        for kind, entries, records, affected in position_groups:
            for entry in entries:
                entry_id = entry.get("id")
                if entry_id is None:
                    continue
                record = records.get(str(entry_id))
                if not isinstance(record, dict):
                    continue
                target_id = int(entry_id)
                if expected_lab_id is not None and (kind, target_id) not in originals:
                    originals[kind, target_id] = (record, _layout_position(record))
                if "left" in entry:
                    record["left"] = int(entry["left"])
                if "top" in entry:
                    record["top"] = int(entry["top"])
                affected.append(target_id)

        for (kind, target_id), (record, before) in originals.items():
            after = _layout_position(record)
            if before is not None and after is not None and before != after:
                positions.append({"kind": kind, "id": target_id, "before": before, "after": after})

        if isinstance(body.get("viewport"), dict):
            data["viewport"] = {**(data.get("viewport") or {}), **body["viewport"]}

        if isinstance(body.get("defaults"), dict):
            data["defaults"] = {**(data.get("defaults") or {}), **body["defaults"]}

        data.pop("topology", None)
        committed_revision = lab.save()

    await ws_hub.publish(
        normalized,
        "layout_updated",
        {
            "node_ids": affected_nodes,
            "network_ids": affected_networks,
        },
    )

    result = {"node_ids": affected_nodes, "network_ids": affected_networks}
    if expected_lab_id is not None:
        result["positions"] = positions
    return {
        "code": 200,
        "status": "success",
        "message": "Layout updated successfully.",
        # #245: post-write revision so the client can update its cached
        # token without a re-GET.
        "revision": committed_revision,
        "data": result,
    }


def _canvas_notes(data: dict) -> dict:
    """``{"annotations": [...]}`` for the canvas, or nothing for a lab without notes."""
    notes = read_annotations(data)["annotations"]
    return {"annotations": notes} if notes else {}


@router.get("/{lab_path:path}", dependencies=[LAB_ACCESS])
async def get_lab(
    lab_path: str,
    current_user: UserRead = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    try:
        scoped_path = _existing_lab_path(lab_path)
    except PermissionError as e:
        return {
            "code": 403,
            "status": "fail",
            "message": str(e),
        }
    lab_service = LabService(db)
    try:
        lab = await lab_service.get_lab_by_filename(scoped_path)
    except ValueError:
        return _json_error(
            400,
            {"code": 400, "status": "fail", "message": "Invalid or absent lab path."},
        )

    if not can_access_lab(current_user, scoped_path, lab.owner if lab is not None else None):
        raise LabAccessDenied("Access denied.")

    if lab:
        data = {
            "id": str(lab.id),
            "filename": lab.filename,
            "name": lab.name,
            "path": lab.path,
            "owner": lab.owner,
            "author": lab.author,
            "description": lab.description,
            "body": lab.body,
            "version": lab.version,
            "scripttimeout": lab.scripttimeout,
            "countdown": lab.countdown,
            "linkwidth": lab.linkwidth,
            "grid": lab.grid,
            "lock": lab.lock,
            "sat": "-1",
            "shared": [],
        }
        # #245: DB rows don't track the machine-owned concurrency revision —
        # read it from the lab file so DB-registered labs get If-Match
        # protection too. Files are the write-side choke point
        # (write_lab_json_static bumps meta.revision on every write).
        try:
            file_data = _read_lab_data(scoped_path)
            file_meta = file_data.get("meta") or {}
            data["sat"] = file_meta.get("sat", "-1")
            data["viewport"] = file_data.get("viewport")
            data["viewport_authored"] = file_meta.get("viewport_authored") is True
            file_revision = file_meta.get("revision")
            if isinstance(file_revision, int):
                data["revision"] = file_revision
            data["defaults"] = file_data.get("defaults") or {}
            data.update(_canvas_notes(file_data))
        except (FileNotFoundError, NotADirectoryError, IsADirectoryError, LegacyLabSchemaError, ValueError):
            pass
        return {
            "code": 200,
            "status": "success",
            "message": "Lab has been loaded (60020).",
            "data": data,
        }

    try:
        data = _read_lab_data(scoped_path)
    except LegacyLabSchemaError as exc:
        return _legacy_schema_response(exc)
    except (FileNotFoundError, NotADirectoryError, IsADirectoryError):
        # NotADirectoryError fires when a stray request like
        # ``/labs/foo.json/nodes/8`` falls through to this catch-all
        # because no matching sub-route exists — the lab file is a
        # FILE, so the OS rejects the nested open. Treat as 404.
        # IsADirectoryError covers the symmetric case of pointing at
        # a directory that has no lab JSON of its own.
        return {
            "code": 404,
            "status": "fail",
            "message": "Lab does not exist (60038).",
        }

    from app.services.lab_edits import RECEIPTS_FIELD

    relative_path = lab_path.strip("/").replace("\\", "/")
    internal_fields = {*HIGH_WATER_FIELDS, RECEIPTS_FIELD}
    meta = {k: v for k, v in data.get("meta", {}).items() if k not in internal_fields}
    meta["id"] = data.get("id")
    meta["filename"] = relative_path
    meta["path"] = f"/{relative_path}"
    # An unregistered file has no owner; naming the caller read as one (#782).
    meta["owner"] = ""
    meta["defaults"] = data.get("defaults") or {}
    meta["viewport"] = data.get("viewport")
    meta["viewport_authored"] = meta.get("viewport_authored") is True
    meta.setdefault("shared", [])
    meta.pop("annotations", None)
    meta.update(_canvas_notes(data))

    return {
        "code": 200,
        "status": "success",
        "message": "Lab has been loaded (60020).",
        "data": meta,
    }


@router.delete(
    "/_/{lab_path:path}",
    dependencies=[LAB_ACCESS],
    summary="Delete a lab",
    description="The `/_/` prefix keeps a lab literally named `_` from shadowing the route.",
)
async def delete_lab(
    lab_path: str,
    current_user: UserRead = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    return await delete_lab_guarded(lab_path, current_user, db)


async def delete_lab_guarded(
    lab_path: str,
    current_user: UserRead,
    db: AsyncSession,
    precondition: Callable[[str, str, Any], Awaitable[dict | None]] | None = None,
):
    """The lab delete, with an optional last check (#438).

    ``precondition(scoped_path, lab_id, lab_row)`` runs under the same locks
    that cover the deletion, so what it verified is what gets deleted.
    ``lab_id`` is the identity whose nodes the delete reserved. Returning a
    response refuses the delete and nothing is changed.
    """
    lab_service = LabService(db)
    try:
        scoped_path = _existing_lab_path(lab_path)
    except PermissionError as e:
        return {"code": 403, "status": "fail", "message": str(e)}

    # Read before the file goes: cleanup needs to know which nodes and networks
    # it covers, and network removal needs positive proof of deletion.
    try:
        existing = json.loads(_lab_file_path(scoped_path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        existing = {}
    if not isinstance(existing, dict) or not isinstance(existing.get("nodes") or {}, dict):
        existing = {}
    check_authorized_lab_identity(scoped_path, lab_identity(existing))
    deleted_id = str(existing.get("id") or "")

    try:
        await cluster_service.require_state(db)
        if not deleted_id and cluster_registry.holds_lab_path(scoped_path):
            raise ClusterError(
                "host_unknown_state",
                "The lab file cannot be read, and compute hosts still hold its nodes. Repair "
                "the file before deleting the lab.",
            )
        node_ids = {int(i) for i in existing.get("nodes") or {} if str(i).isdecimal()}
        node_ids |= cluster_registry.remote_node_ids(deleted_id)
        if deleted_id:
            node_ids |= NodeRuntimeService().lab_runtime_node_ids(deleted_id)
        async with cluster_service.exclusive(deleted_id, node_ids):
            try:
                # QEMU's 300-second graceful stop must not hold the host-wide IPAM
                # lock. Reserve these node ids, stop their runtimes first, then
                # re-read membership under the normal delete locks before cleanup.
                nodes_before_stop = existing.get("nodes") or {}
                qemu_nodes = {
                    node_id
                    for node_id in node_ids
                    if (
                        isinstance(nodes_before_stop.get(str(node_id)), dict)
                        and nodes_before_stop[str(node_id)].get("type") == "qemu"
                    )
                    or (
                        (record := NodeRuntimeService()._runtime_record(
                            deleted_id, node_id, include_stopped=True
                        )) is not None
                        and record.get("kind") == "qemu"
                    )
                }
                # Authorization and known shared-network refusals must precede
                # runtime effects. This preflight lock is short; the graceful
                # QEMU wait happens only after it has released the host IPAM lock.
                async with lab_membership_lock(scoped_path, ipam=True):
                    preflight_lab = await lab_service.get_lab_by_filename(scoped_path)
                    preflight_file = _lab_file_path(scoped_path)
                    if preflight_lab is not None:
                        if (
                            preflight_lab.owner != current_user.username
                            and current_user.role != "admin"
                        ):
                            return {
                                "code": 403,
                                "status": "fail",
                                "message": "Access denied.",
                            }
                    elif not preflight_file.is_file():
                        return {
                            "code": 404,
                            "status": "fail",
                            "message": "Lab does not exist (60038).",
                        }
                    elif current_user.role != "admin":
                        return {
                            "code": 403,
                            "status": "fail",
                            "message": "Access denied.",
                        }
                    try:
                        current_before_stop = json.loads(preflight_file.read_text(encoding="utf-8"))
                    except (OSError, ValueError):
                        current_before_stop = {}
                    if not isinstance(current_before_stop, dict):
                        current_before_stop = {}
                    current_node_ids = {
                        int(value) for value in (current_before_stop.get("nodes") or {})
                        if str(value).isdecimal()
                    }
                    original_node_ids = {
                        int(value) for value in nodes_before_stop
                        if str(value).isdecimal()
                    }
                    if (
                        (deleted_id and lab_identity(current_before_stop) != deleted_id)
                        or current_node_ids != original_node_ids
                    ):
                        return {
                            "code": 409,
                            "status": "fail",
                            "reason": "lab_changed",
                            "message": "The lab changed while deletion was being prepared; retry the delete.",
                        }
                    await asyncio.to_thread(
                        assert_no_external_members_for_scope, scoped_path
                    )
                    if precondition is not None and qemu_nodes:
                        refusal = await precondition(scoped_path, deleted_id, preflight_lab)
                        if refusal is not None:
                            return refusal
                for node_id in sorted(qemu_nodes):
                    runtime = NodeRuntimeService()
                    await run_mutation(runtime.prestop_node, existing, node_id)

                async with lab_membership_lock(scoped_path, ipam=True):
                    try:
                        current_data = json.loads(
                            _lab_file_path(scoped_path).read_text(encoding="utf-8")
                        )
                    except (OSError, ValueError):
                        current_data = {}
                    if not isinstance(current_data, dict):
                        current_data = {}
                    if deleted_id and lab_identity(current_data) != deleted_id:
                        return {
                            "code": 409,
                            "status": "fail",
                            "reason": "lab_identity_changed",
                            "message": "The lab changed while its nodes were stopping; retry the delete.",
                        }
                    current_nodes = current_data.get("nodes") or {}
                    current_ids = {int(i) for i in current_nodes if str(i).isdecimal()}
                    if not current_ids.issubset(node_ids):
                        return {
                            "code": 409,
                            "status": "fail",
                            "reason": "lab_membership_changed",
                            "message": "The lab's node membership changed while nodes were stopping; retry the delete.",
                        }
                    if any(
                        str(node_id) in nodes_before_stop
                        and _node_identity(nodes_before_stop[str(node_id)] or {})
                        != _node_identity(current_nodes.get(str(node_id)) or {})
                        for node_id in current_ids
                    ):
                        return {
                            "code": 409,
                            "status": "fail",
                            "reason": "node_identity_changed",
                            "message": "A node changed while the lab was stopping; retry the delete.",
                        }
                    lab = await lab_service.get_lab_by_filename(scoped_path)
                    if precondition is not None:
                        refusal = await precondition(scoped_path, deleted_id, lab)
                        if refusal is not None:
                            return refusal
                    if lab is not None:
                        if lab.owner != current_user.username and current_user.role != "admin":
                            return {"code": 403, "status": "fail", "message": "Access denied."}
                        path, name, audit_details = lab.path, lab.name, {}
                        cancelled = await lab_service.delete_lab(lab, locked=True)
                    else:
                        # An admin may remove a file imported outside the DB-backed API.
                        filepath = _lab_file_path(scoped_path)
                        if not filepath.is_file():
                            return {"code": 404, "status": "fail", "message": "Lab does not exist (60038)."}
                        if current_user.role != "admin":
                            return {"code": 403, "status": "fail", "message": "Access denied."}
                        cancelled = await lab_service.delete_lab_file(scoped_path)
                        path, name = f"/{scoped_path}", Path(scoped_path).stem
                        audit_details = {"detail": {"orphan": True}}
            finally:
                if cluster_registry.dirty:
                    await cluster_service.flush(db)
    except ClusterError as exc:
        return exc.envelope()
    except SharedCloudReferenceError as e:
        if current_user.role != "admin":
            return {
                "code": 409,
                "status": "fail",
                "message": "Cannot delete: a shared network is used by another lab.",
                "reason": "shared_network_in_use",
                "data": {"reference_count": len(e.references)},
            }
        return {
            "code": 409,
            "status": "fail",
            "message": e.message,
            "reason": "shared_network_in_use",
            "data": {"references": e.references},
        }
    except NodeRuntimeError as e:
        return {"code": 409, "status": "fail", "message": str(e)}

    if deleted_id:
        await asyncio.to_thread(_forget_console_credentials, deleted_id, (existing.get("nodes") or {}).values())
        forget_passwords_later(deleted_id, node_ids)

    if deleted_id and cluster_registry.enabled:
        await cluster_service.tombstone_lab(db, deleted_id)

    await notify_after_mutation(
        audit_service.record(
            "lab.delete",
            actor=current_user.username,
            target_type="lab",
            target_id=path,
            target_name=name,
            lab_path=path,
            lab_name=name,
            **audit_details,
        ),
        cancelled,
    )
    return {"code": 200, "status": "success", "message": "Lab has been deleted (60023)."}


async def _relocate_lab_locked(
    db: AsyncSession,
    lab: Any,
    data: Any,
    scoped_path: str,
    new_relative: str,
    *,
    name: str | None = None,
    owner: str | None = None,
) -> tuple[dict | None, bool]:
    """Move a lab file, what travels with it and its row; the caller holds both locks.

    ``name`` and ``owner`` land with the row's new path. Returns
    ``(refusal, cancelled)``; after a refusal everything is where it was.
    """
    source = _lab_file_path(scoped_path)
    target = _lab_file_path(new_relative)
    data = data if isinstance(data, dict) else {}
    cancelled = False
    try:
        source_recordings = lab_recordings_dir(source, recording_lab_id(source, data))
        # A file without an id is known by its name, which a rename changes.
        target_recordings = lab_recordings_dir(target, recording_lab_id(target, data))
        # The assistant's per-lab stores (#564: practice faults and task progress) move with the lab.
        source_assistant = lab_recordings_sidecar(source) / ASSISTANT_FOLDER
        target_assistant = lab_recordings_sidecar(target) / ASSISTANT_FOLDER
    except ValueError as e:
        return {"code": 400, "status": "fail", "message": str(e)}, cancelled
    if target.exists() or target_recordings.exists() or (source_assistant.exists() and target_assistant.exists()):
        return {
            "code": 409,
            "status": "fail",
            "message": "A lab or recordings folder already exists at the destination (60039).",
        }, cancelled
    lab_moved = relays_relocated = assistant_moved = False
    spare = None
    recorder = get_console_recorder()
    try:
        # Lazy-create the target folder, including Shared on first use.
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.move(str(source), str(target))
        lab_moved = True
        if name is not None and name != (data.get("meta") or {}).get("name"):
            # A second link to the original: putting it back needs no disk space.
            link = target.with_name(f".{uuid.uuid4().hex}.tmp")
            try:
                os.link(target, link)
            except OSError:
                # protected_hardlinks refuses a file we neither own nor can write.
                try:
                    shutil.copy2(target, link)
                except OSError:
                    link.unlink(missing_ok=True)
                    raise
            spare = link
            renamed = LabService.read_lab_json_static(new_relative)
            renamed.setdefault("meta", {})["name"] = name
            LabService.write_lab_json_static(new_relative, renamed)
        if source_recordings.exists():
            target_recordings.parent.mkdir(parents=True, exist_ok=True)
            source_recordings.rename(target_recordings)
        if source_assistant.exists():
            target_assistant.parent.mkdir(parents=True, exist_ok=True)
            source_assistant.rename(target_assistant)
            assistant_moved = True
        recorder.relocate_lab(source, target)
        relays_relocated = True
        if lab is not None:
            lab.filename = new_relative
            lab.path = f"/{new_relative}"
            if name is not None:
                lab.name = name
            if owner is not None:
                lab.owner = owner
            _, cancelled = await wait_for_mutation(asyncio.create_task(db.commit()))
    except (Exception, asyncio.CancelledError) as exc:
        # A previously idle console can start a recording while the DB
        # commits. Move any directory it created back with the lab.
        if lab_moved and target_recordings.exists():
            source_recordings.parent.mkdir(parents=True, exist_ok=True)
            target_recordings.rename(source_recordings)
        if assistant_moved and target_assistant.exists() and not source_assistant.exists():
            source_assistant.parent.mkdir(parents=True, exist_ok=True)
            target_assistant.rename(source_assistant)
        if spare is not None:
            # In one step: other labs read this file without its lock (#319).
            try:
                os.replace(spare, target)
                # Replacing a file with a link to itself leaves both names.
                spare.unlink(missing_ok=True)
            except OSError:
                _logger.exception("could not restore %s; its original is at %s", target, spare)
        if lab_moved:
            shutil.move(str(target), str(source))
        if relays_relocated:
            recorder.relocate_lab(target, source)
        if isinstance(exc, asyncio.CancelledError):
            raise
        if owner is not None and isinstance(exc, IntegrityError):
            return {
                "code": 409,
                "status": "fail",
                "message": "The new owner's account is gone. Nothing was changed.",
            }, cancelled
        _logger.exception("could not move %s to %s", source, target)
        return {
            "code": 500,
            "status": "fail",
            "message": "Lab move failed (60039).",
        }, cancelled
    if spare is not None:
        spare.unlink(missing_ok=True)
    return None, cancelled


@router.post(
    "/_/{lab_path:path}/move",
    dependencies=[LAB_ACCESS],
    summary="Move a lab to another folder",
    description="The `/_/` prefix keeps a lab literally named `_` from shadowing the route.",
)
async def move_lab(
    lab_path: str,
    request: LabMoveRequest,
    current_user: UserRead = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
    http_request: Request = None,
    expected_lab_id: ExpectedLabId = None,
):
    lab_service = LabService(db)
    try:
        scoped_path = _existing_lab_path(lab_path)
        scoped_target = _scoped_folder_path(current_user, request.target_folder, treat_as_absolute=True)
    except PermissionError as e:
        return {
            "code": 403,
            "status": "fail",
            "message": str(e),
        }

    try:
        source = _lab_file_path(scoped_path)
        new_relative = "/".join(part for part in [scoped_target, Path(scoped_path).name] if part)
        if http_request is not None:
            require_permitted_destination(http_request, new_relative)
        target = _lab_file_path(new_relative)
    except ValueError as e:
        return {
            "code": 400,
            "status": "fail",
            "message": str(e),
        }

    if not source.is_file():
        return {
            "code": 404,
            "status": "fail",
            "message": "Lab does not exist (60038).",
        }
    if target.exists():
        return {
            "code": 409,
            "status": "fail",
            "message": f"Lab already exists at target: /{new_relative} (60039).",
        }

    # Preserve deliberate creation of a missing directory, but do not
    # recreate a destination ancestor that moved while this request waited.
    target_ancestor = next(directory for directory in target.parents if directory.is_dir())
    try:
        original_directory = target_ancestor.stat()
    except (FileNotFoundError, NotADirectoryError):
        return {"code": 409, "status": "fail", "message": "The destination folder changed (60039)."}

    await cluster_service.require_state(db)

    # Re-resolve both paths under their membership locks after any folder move.
    cancelled = False
    async with lab_membership_lock(scoped_path, new_relative):
        source = _lab_file_path(scoped_path)
        target = _lab_file_path(new_relative)
        lab = await lab_service.get_lab_by_filename(scoped_path)
        if not source.is_file():
            return {"code": 404, "status": "fail", "message": "Lab does not exist (60038)."}
        owner = lab.owner if lab is not None else None
        if not can_access_lab(current_user, scoped_path, owner) or not can_access_lab(current_user, new_relative, owner):
            return {"code": 403, "status": "fail", "message": "Access denied."}
        try:
            same_directory = os.path.samestat(original_directory, target_ancestor.stat())
        except (FileNotFoundError, NotADirectoryError):
            same_directory = False
        if not same_directory:
            return {"code": 409, "status": "fail", "message": "The destination folder changed (60039)."}
        try:
            with source.open(encoding="utf-8") as lab_json:
                data = json.load(lab_json)
        except (OSError, ValueError):
            data = None
        check_authorized_lab_identity(scoped_path, lab_identity(data) if isinstance(data, dict) else None)
        if (refusal := _lab_identity_refusal(data, expected_lab_id)) is not None:
            return refusal
        row_id = getattr(lab, "id", None)
        lab_data = data if isinstance(data, dict) else None
        await require_labs_stopped([(scoped_path, lab_data, row_id)])
        # Copied now: a failed placement flush expires the row.
        lab_name = getattr(lab, "name", None)
        refusal, cancelled = await _relocate_lab_locked(db, lab, data, scoped_path, new_relative)
        if refusal is not None:
            return refusal
        if moved_id := relocation_lab_id(lab_data, row_id):
            _, cancelled_in_follow = await wait_for_mutation(
                asyncio.create_task(follow_moved_labs(db, [(moved_id, scoped_path, new_relative)]))
            )
            cancelled = cancelled or cancelled_in_follow

    await notify_after_mutation(
        audit_service.record(
            "lab.move",
            actor=current_user.username,
            target_type="lab",
            target_id=f"/{new_relative}",
            # The lab row's name, falling back to the file stem for imports.
            target_name=lab_name or source.stem,
            lab_path=f"/{new_relative}",
            detail={"from": f"/{scoped_path}", "to": f"/{new_relative}"},
        ),
        cancelled,
    )
    return {
        "code": 200,
        "status": "success",
        "message": "Lab has been moved (60039).",
        "data": {"path": f"/{new_relative}"},
    }


@router.post(
    "/_/{lab_path:path}/rename",
    dependencies=[LAB_ACCESS],
    summary="Rename a lab",
    description="Changes the lab's name and its file name in the same folder. Every node must be stopped.",
)
async def rename_lab(
    lab_path: str,
    request: LabRenameRequest,
    http_request: Request,
    current_user: UserRead = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
    expected_lab_id: ExpectedLabId = None,
):
    filename = request.filename if request.filename is not None else _safe_lab_filename(request.name)
    if not filename.endswith(".json"):
        filename += ".json"
    # ``?``, ``#`` and ``%`` break clients that put the path in a URL as it is,
    # and a bare ``.json`` or a backup name is hidden from folder listings.
    if (
        any(char in filename for char in "/\\?#%")
        or Path(filename).suffix != ".json"
        or filename.endswith(".v1.bak.json")
    ):
        return {"code": 400, "status": "fail", "message": f"{filename} cannot be used as a lab file name."}
    try:
        scoped_path = _existing_lab_path(lab_path)
    except PermissionError as e:
        return {"code": 403, "status": "fail", "message": str(e)}
    try:
        new_relative = canonical_lab_file((Path(scoped_path).parent / filename).as_posix())
    except AuthoringError as e:
        return {"code": e.status, "status": "fail", "message": e.message}
    require_permitted_destination(http_request, new_relative)

    await cluster_service.require_state(db)
    lab_service = LabService(db)
    cancelled = False
    async with lab_membership_lock(scoped_path, new_relative):
        lab = await lab_service.get_lab_by_filename(scoped_path)
        if lab is None:
            return {"code": 404, "status": "fail", "message": "Lab does not exist (60038)."}
        if lab.owner != current_user.username and current_user.role != "admin":
            return {"code": 403, "status": "fail", "message": "Access denied."}
        if not _lab_file_path(scoped_path).is_file():
            return {"code": 404, "status": "fail", "message": "Lab does not exist (60038)."}
        # Read before anything moves: the new name is written into the file.
        try:
            data = LabService.read_lab_json_static(scoped_path)
        except (OSError, ValueError, KeyError, TypeError, AttributeError):
            data = None
        check_authorized_lab_identity(scoped_path, lab_identity(data) if data is not None else None)
        if (refusal := _lab_identity_refusal(data, expected_lab_id)) is not None:
            return refusal
        if data is None or not isinstance(data.get("meta", {}), dict):
            return {"code": 422, "status": "fail", "message": "The lab file could not be read."}
        row_id = getattr(lab, "id", None)
        await require_labs_stopped([(scoped_path, data, row_id)])
        # Copied now: a failed placement flush expires the row.
        name_from = lab.name
        changed = (
            new_relative != scoped_path
            or request.name != name_from
            or request.name != data.get("meta", {}).get("name")
        )
        if new_relative != scoped_path:
            if await lab_service.get_lab_by_filename(new_relative) is not None:
                return {"code": 409, "status": "fail", "message": f"Lab already exists at /{new_relative}."}
            refusal, cancelled = await _relocate_lab_locked(
                db, lab, data, scoped_path, new_relative, name=request.name,
            )
            if refusal is not None:
                return refusal
            if moved_id := relocation_lab_id(data, row_id):
                _, cancelled_in_follow = await wait_for_mutation(
                    asyncio.create_task(follow_moved_labs(db, [(moved_id, scoped_path, new_relative)]))
                )
                cancelled = cancelled or cancelled_in_follow
        elif changed:
            _, cancelled = await wait_for_mutation(
                asyncio.create_task(lab_service.update_lab(lab, locked=True, name=request.name))
            )

    if changed:
        await notify_after_mutation(
            audit_service.record(
                "lab.rename",
                actor=current_user.username,
                target_type="lab",
                target_id=f"/{new_relative}",
                target_name=request.name,
                lab_path=f"/{new_relative}",
                lab_name=request.name,
                detail={
                    "from": f"/{scoped_path}", "to": f"/{new_relative}",
                    "name_from": name_from, "name_to": request.name,
                },
            ),
            cancelled,
        )
    return {
        "code": 200,
        "status": "success",
        "message": "Lab has been renamed.",
        "data": {"path": f"/{new_relative}", "name": request.name},
    }


def _handed_over_path(path: str, owner: str, configured: str) -> str:
    """Where a lab goes when ``owner`` receives it; Shared labs stay put."""
    if path.startswith("Shared/"):
        return path
    home = account_folder(owner, configured)
    return path if path.startswith(f"{home}/") else canonical_lab_file(f"{home}/{Path(path).name}")


@router.put(
    "/_/{lab_path:path}/owner",
    dependencies=[LAB_ACCESS],
    summary="Transfer a lab to another user",
    description="The lab moves into the new owner's folder, except under Shared/. Every node must be stopped.",
)
async def transfer_lab_owner(
    lab_path: str,
    request: OwnerTransferRequest,
    http_request: Request,
    current_user: UserRead = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
    expected_lab_id: ExpectedLabId = None,
):
    try:
        scoped_path = _existing_lab_path(lab_path)
    except PermissionError as e:
        return {"code": 403, "status": "fail", "message": str(e)}
    is_admin = may_act_as_admin(http_request, current_user)

    def denial(lab: Any) -> dict | None:
        if lab is None:
            return {"code": 404, "status": "fail", "message": "Lab does not exist (60038)."}
        if is_admin:
            return None
        if lab.owner != current_user.username:
            message = "Transferring another user's lab needs an admin account and, for a token, the admin scope."
        elif scoped_path.startswith("Shared/"):
            # The path stays, so the sender could still start a lab charged to the new owner.
            message = "An admin must transfer a lab under Shared/."
        else:
            return None
        return {"code": 403, "status": "fail", "message": message}

    await cluster_service.require_state(db)
    lab_service = LabService(db)
    lab = await lab_service.get_lab_by_filename(scoped_path)
    if (refusal := denial(lab)) is not None:
        return refusal
    account = await _find_account(db, request.owner)
    if account is None:
        return {"code": 404, "status": "fail", "message": "User not found."}
    owner, configured = account
    try:
        new_relative = _handed_over_path(scoped_path, owner, configured)
    except (ValueError, AuthoringError) as e:
        if lab.owner != owner:
            return {"code": 409, "status": "fail", "message": f"{owner}'s folder cannot take this lab: {e}"}
        new_relative = scoped_path

    cancelled = False
    async with lab_membership_lock(scoped_path, new_relative):
        lab = await lab_service.get_lab_by_filename(scoped_path)
        if lab is not None:
            # The row read above is cached in the session.
            await db.refresh(lab)
        if (refusal := denial(lab)) is not None:
            return refusal
        source = _lab_file_path(scoped_path)
        try:
            with source.open(encoding="utf-8") as lab_json:
                data = json.load(lab_json)
        except (OSError, ValueError):
            data = None
        data = data if isinstance(data, dict) else None
        check_authorized_lab_identity(scoped_path, lab_identity(data) if data is not None else None)
        if (refusal := _lab_identity_refusal(data, expected_lab_id)) is not None:
            return refusal
        # Copied now: a failed placement flush expires the row.
        previous, lab_name, row_id = lab.owner, lab.name, getattr(lab, "id", None)
        if previous == owner:
            return {
                "code": 200,
                "status": "success",
                "message": "Lab owner unchanged.",
                "data": {"path": f"/{scoped_path}", "owner": owner, "previous_owner": previous},
            }
        if not source.is_file():
            return {"code": 404, "status": "fail", "message": "Lab does not exist (60038)."}
        await require_labs_stopped([(scoped_path, data, row_id)])
        if new_relative == scoped_path:
            lab.owner = owner
            try:
                _, cancelled = await wait_for_mutation(asyncio.create_task(db.commit()))
            except IntegrityError:
                return {
                    "code": 409,
                    "status": "fail",
                    "message": "The new owner's account is gone. Nothing was changed.",
                }
        else:
            if await lab_service.get_lab_by_filename(new_relative) is not None:
                # The path would tell a user another account's folder.
                message = (
                    f"Lab already exists at /{new_relative}." if is_admin
                    else "The new owner's folder already has a lab with this file name."
                )
                return {"code": 409, "status": "fail", "message": message}
            refusal, cancelled = await _relocate_lab_locked(
                db, lab, data, scoped_path, new_relative, owner=owner,
            )
            if refusal is not None:
                return refusal
            if moved_id := relocation_lab_id(data, row_id):
                _, cancelled_in_follow = await wait_for_mutation(
                    asyncio.create_task(follow_moved_labs(db, [(moved_id, scoped_path, new_relative)]))
                )
                cancelled = cancelled or cancelled_in_follow

    await notify_after_mutation(
        audit_service.record(
            "lab.owner",
            actor=current_user.username,
            target_type="lab",
            target_id=f"/{new_relative}",
            target_name=lab_name,
            lab_path=f"/{new_relative}",
            lab_name=lab_name,
            detail={
                "from": previous, "to": owner,
                "path_from": f"/{scoped_path}", "path_to": f"/{new_relative}",
            },
        ),
        cancelled,
    )
    return {
        "code": 200,
        "status": "success",
        "message": "Lab owner changed.",
        "data": {"path": f"/{new_relative}", "owner": owner, "previous_owner": previous},
    }


# #438: the POST lifecycle routes (single-node aliases and scoped bulk
# start/stop) live in lab_operations and reuse the handlers and helpers
# above. Keep this import last in the module: that module mounts its router
# here and reads names defined above while it is being imported.
import app.routers.lab_operations  # noqa: E402,F401
# #438: whole-lab clone and approved delete mount themselves the same way.
import app.routers.lab_authoring  # noqa: E402,F401
