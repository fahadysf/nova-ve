"""Scoped MCP operations for nova-ve's authored labs (#438)."""

import asyncio
import base64
import hashlib
import hmac
import json
import time
from collections.abc import Callable
from dataclasses import dataclass
from itertools import chain
from typing import Literal, get_args
from urllib.parse import quote, unquote

import httpx
import psutil
from pydantic import BaseModel, ConfigDict, Field, ValidationError, create_model, field_validator, model_validator

from app.config import get_settings
from app.database import async_session_maker
from app.request_context import client_ip
from app.routers import labs
from app.routers.folder_approvals import FolderDeleteApproval, FolderDeleteOutcome
from app.routers.folders import _find_account
from app.routers.lab_authoring import CloneResult, DeleteApproval, DeleteApprovalRequest, DeleteOutcome
from app.routers.lab_build import BuildResult, LabBuild
from app.routers.lab_edits import AutoLayout, EditResult, LabAnnotations
from app.routers.lab_link_runtime import LinkRuntimeRequest
from app.routers.lab_startup_config import (
    StartupApplyBody,
    StartupApproval,
    StartupApprovalBody,
    StartupCapability,
    StartupConfigRead,
    StartupReadBody,
    StartupSaveResult,
)
from app.schemas.lab import LabRenameRequest, OwnerTransferRequest
from app.schemas.lab_operations import LAB_ID_HEADER, OperationDetail, OperationPage, OperationRequest
from app.schemas.network import NetworkType
from app.schemas.node import ConsoleMode, PrimaryConsoleMode
from app.services import console_profiles
from app.services.console_snippets import clean_clipped_text, clean_console_text
from app.services.folder_service import _normalize_folder_path, account_folder
from app.services.lab_auto_layout import LayoutOptions
from app.services.lab_authoring import CloneRequest
from app.services.lab_build_nodes import BuildPortPosition
from app.services.lab_edits import LabEditBatch
from app.services.mac_address import is_unicast_mac
from app.services.lab_paths import iter_lab_json_files, lab_identity, read_canonical_lab
from app.services.lab_service import LabService, _labs_dir
from app.services.mcp_api_get import ApiGet, run_api_get
from app.services.node_launch_options import QemuLaunchChanges, QemuLaunchOptions, visible_launch_options
from app.services.node_runtime_service import NodeRuntimeService
from app.services.ws_hub import ws_hub


# Console commands (#561): how many nodes and commands one call takes.
CONSOLE_MAX_NODES = 8
CONSOLE_MAX_COMMANDS = 10
# Only these classes run through the tools; configuration is never one of them.
CONSOLE_COMMAND_CLASSES = ["read_only", "diagnostic"]


class ToolError(ValueError):
    def __init__(self, code: int, message: str, details=None, revision=None, outcome=None, *,
                 reason=None, retry_after=None):
        super().__init__(message)
        self.code = code
        self.details = details
        self.revision = revision
        self.outcome = outcome
        self.reason = reason
        self.retry_after = retry_after


class Args(BaseModel):
    model_config = ConfigDict(extra="forbid")


class Page(Args):
    offset: int = Field(0, ge=0)
    limit: int = Field(30, ge=1, le=100)


class LabTarget(Args):
    lab: str = Field(min_length=1, max_length=255)


class GuardedLabTarget(LabTarget):
    expected_lab_id: str = Field(min_length=1, max_length=255, pattern=r"^[!-~]+$")

    def identity_header(self) -> dict[str, str]:
        return {LAB_ID_HEADER: self.expected_lab_id}


class LabView(Page, LabTarget):
    detail: Literal["summary", "full"] = "summary"
    fields: set[Literal["nodes", "networks", "links"]] | None = Field(
        default=None, description="Topology collections to include. Omitting this returns all three.",
    )


class LabTopologyResult(BaseModel):
    lab: str
    lab_id: str | None
    revision: int
    owner: str | None = None
    nodes: list[dict] | None = None
    networks: list[dict] | None = None
    links: list[dict] | None = None
    next_offset: int | None


class BuildValidationResult(BuildResult):
    plan_id: str


class EditValidationResult(EditResult):
    plan_id: str


class LabEvents(LabTarget):
    since: int = Field(0, ge=0)


class AutoLayoutRequest(LabTarget, LayoutOptions):
    pass


class AnnotationView(Page, LabTarget):
    pass


class AnnotationPage(LabAnnotations):
    next_offset: int | None


class Catalog(Page):
    type: Literal["qemu", "docker", "iol", "dynamips", "paired"] | None = None


class ValidateBuild(Args):
    design: LabBuild


class ApplyBuild(ValidateBuild):
    plan_id: str = Field(pattern=r"^\d{1,12}\.[a-f0-9]{64}$")
    idempotency_key: str = Field(min_length=1, max_length=128, pattern=r"^[!-~]+$")


class ReviewEdit(LabTarget):
    batch: LabEditBatch


class ApplyEdit(ReviewEdit):
    plan_id: str = Field(pattern=r"^\d{1,12}\.[a-f0-9]{64}$")
    idempotency_key: str = Field(min_length=1, max_length=128, pattern=r"^[!-~]+$")


class Position(Args):
    id: int = Field(ge=1)
    left: int
    top: int


class SingleEdit(LabTarget):
    expected_lab_id: str = Field(min_length=1, max_length=255)
    expected_revision: int = Field(ge=0)
    idempotency_key: str = Field(min_length=1, max_length=128, pattern=r"^[!-~]+$")


class Layout(SingleEdit):
    nodes: list[Position] = Field(default_factory=list, max_length=200)
    networks: list[Position] = Field(default_factory=list, max_length=200)


class MoveLab(GuardedLabTarget):
    target_folder: str = Field(min_length=1, max_length=255)


class CloneLab(CloneRequest):
    idempotency_key: str = Field(min_length=1, max_length=128, pattern=r"^[!-~]+$")


class RequestLabDeletion(LabTarget, DeleteApprovalRequest):
    pass


class LabDeletionTarget(LabTarget):
    approval_id: str = Field(min_length=1, max_length=128, pattern=r"^[A-Za-z0-9_-]+$")


class LabDeletionResult(DeleteOutcome):
    approval_id: str
    replayed: bool


# #782: folders, sharing and ownership.
class ListFolders(Page):
    path: str = Field("", max_length=255, description="Folder from the labs root; empty lists the whole visible tree.")


class CreateFolder(Args):
    path: str = Field("", max_length=255, description="Parent folder; empty is the account's own folder.")
    name: str = Field(min_length=1, max_length=255)


class FolderTarget(Args):
    path: str = Field(min_length=1, max_length=255, description="Folder from the labs root.")


class RenameFolder(FolderTarget):
    new_path: str = Field(min_length=1, max_length=255)


class FolderDeletionTarget(FolderTarget):
    approval_id: str = Field(min_length=1, max_length=128, pattern=r"^[A-Za-z0-9_-]+$")


class FolderDeletionResult(FolderDeleteOutcome):
    approval_id: str
    replayed: bool


class RenameLab(GuardedLabTarget, LabRenameRequest):
    pass


class ShareLab(GuardedLabTarget):
    subfolder: str = Field("", max_length=255, description="Folder inside Shared/.")


class UnshareLab(GuardedLabTarget):
    target_folder: str | None = Field(
        default=None, min_length=1, max_length=255,
        description="Folder from the labs root; left out, the registered owner's folder.",
    )


class TransferLab(GuardedLabTarget, OwnerTransferRequest):
    pass


class TransferFolder(FolderTarget, OwnerTransferRequest):
    pass


class LabInstructions(GuardedLabTarget):
    description: str | None = Field(default=None, max_length=2000)
    body: str | None = Field(default=None, max_length=10000)


class AddNode(SingleEdit):
    name: str = Field(min_length=1, max_length=255)
    template_type: Literal["qemu", "docker", "iol", "dynamips"]
    template_key: str = Field(min_length=1, max_length=255)
    image: str = Field(min_length=1, max_length=255)
    left: int = 0
    top: int = 0


class WireNode(Args):
    node_id: int = Field(ge=1)
    interface_index: int = Field(ge=0)


class WireNetwork(Args):
    network_id: int = Field(ge=1)


class Connect(GuardedLabTarget):
    from_: WireNode = Field(alias="from")
    to: WireNode | WireNetwork
    idempotency_key: str = Field(min_length=1, max_length=128, pattern=r"^[!-~]+$")


class Rename(SingleEdit):
    node_id: int = Field(ge=1)
    name: str = Field(min_length=1, max_length=255)


class RenameNetwork(SingleEdit):
    network_id: int = Field(ge=1)
    name: str = Field(min_length=1, max_length=255)


class NodeChanges(Args):
    """What ``update_node`` changes; give only the fields to change. ``second_console: null`` clears it."""

    name: str | None = Field(default=None, min_length=1, max_length=255, pattern=r"^[^\x00-\x1f\x7f]+$")
    image: str | None = Field(default=None, min_length=1, max_length=255)
    cpu: int | None = Field(default=None, ge=1)
    ram: int | None = Field(default=None, ge=1, description="Megabytes.")
    ethernet: int | None = Field(default=None, ge=0, le=256, description="Number of interfaces.")
    console: PrimaryConsoleMode | None = None
    second_console: ConsoleMode | None = None
    icon: str | None = Field(default=None, max_length=255, pattern=r"^[^/\\\x00]*$")
    delay: int | None = Field(default=None, ge=0)

    @model_validator(mode="after")
    def given(self):
        fields = self.model_fields_set
        nulls = sorted(f for f in fields if getattr(self, f) is None and f != "second_console")
        if nulls:
            raise ValueError(f"{', '.join(nulls)} cannot be null; omit the fields to leave unchanged")
        if not fields:
            raise ValueError("give at least one field to change")
        return self


class McpNodeChanges(NodeChanges):
    launch_options: QemuLaunchChanges | None = None


class InterfaceChanges(Args):
    """What ``update_interface`` changes; ``null`` clears the planned MAC or the port anchor."""

    planned_mac: str | None = Field(default=None, pattern=r"^(?:[0-9A-Fa-f]{2}:){5}[0-9A-Fa-f]{2}$")
    port_position: BuildPortPosition | None = None

    @field_validator("planned_mac")
    @classmethod
    def unicast(cls, value: str | None) -> str | None:
        if value is None:
            return None
        if not is_unicast_mac(value.lower()):
            raise ValueError("planned_mac must be a nonzero unicast address")
        return value.lower()

    @model_validator(mode="after")
    def given(self):
        if not self.model_fields_set:
            raise ValueError("give planned_mac or port_position")
        return self


class GuardedEdit(LabTarget):
    """An edit pinned to what the caller read. Left out, the lab as it is now is used."""

    expected_lab_id: str | None = Field(default=None, min_length=1, max_length=255)
    expected_revision: int | None = Field(default=None, ge=0)
    idempotency_key: str | None = Field(default=None, min_length=1, max_length=128, pattern=r"^[!-~]+$")


class UpdateNode(GuardedEdit):
    node_id: int = Field(ge=1)
    changes: McpNodeChanges


class UpdateInterface(GuardedEdit):
    node_id: int = Field(ge=1)
    interface_index: int = Field(ge=0)
    changes: InterfaceChanges


class RemoveNode(GuardedEdit):
    node_id: int = Field(ge=1)


class NodeTarget(LabTarget):
    node_id: int = Field(ge=1)


class NodePeer(BaseModel):
    node_id: int
    node: str | None
    interface_index: int


class NetworkPeer(BaseModel):
    network_id: int
    network: str | None


class NodeInterfaceDetail(BaseModel):
    index: int
    name: str
    link_id: str | None
    peer: NodePeer | NetworkPeer | None


class NodeDetail(BaseModel):
    id: int
    name: str
    type: str
    template: str | None = None
    image: str | None = None
    cpu: int | None = None
    ram: int | None = None
    ethernet: int | None = None
    console: str | None = None
    second_console: str | None = None
    delay: int | None = None
    icon: str | None = None
    launch_options: QemuLaunchOptions | None = None
    startup_config: bool
    status: int
    runtime_state: str
    interfaces: list[NodeInterfaceDetail]
    resources: dict[str, int | float | None] | None = None


class RunConsoleCommand(NodeTarget):
    command: str = Field(min_length=1, max_length=256, description="One read-only or diagnostic CLI command.")


class RunConsoleCommands(LabTarget):
    node_ids: list[int] = Field(min_length=1, max_length=CONSOLE_MAX_NODES, description="Nodes to run the commands on.")
    commands: list[str] = Field(
        min_length=1, max_length=CONSOLE_MAX_COMMANDS,
        description="Read-only or diagnostic CLI commands, run in order on every node.",
    )

    @field_validator("node_ids")
    @classmethod
    def _distinct_nodes(cls, value: list[int]) -> list[int]:
        if any(node_id < 1 for node_id in value) or len(set(value)) != len(value):
            raise ValueError("node_ids must be distinct node ids")
        return value

    @field_validator("commands")
    @classmethod
    def _plain_commands(cls, value: list[str]) -> list[str]:
        if any(not command.strip() or len(command) > 256 for command in value):
            raise ValueError("each command must be 1 to 256 characters")
        return value


class ListRecordings(Page, LabTarget):
    node_id: int | None = Field(None, ge=1)


class ReadRecording(LabTarget):
    recording_id: str = Field(max_length=255, pattern=r"^[0-9]{1,9}--[A-Za-z0-9._-]+\.(cast|log)$")
    offset: int = Field(0, ge=0)
    limit: int = Field(8000, ge=1, le=20000)


class ListConsoleRuns(Page, LabTarget):
    node_id: int | None = Field(None, ge=1)


class CaptureInterface(NodeTarget):
    interface_index: int = Field(ge=0, le=99)
    duration_s: int = Field(3, ge=1, le=15)
    max_bytes: int = Field(16384, ge=4096, le=65536)
    max_packets: int = Field(128, ge=1, le=1000)
    snaplen: int = Field(128, ge=64, le=1500)


class InterfaceCaptureResult(BaseModel):
    encoding: Literal["base64"]
    media_type: Literal["application/vnd.tcpdump.pcap"]
    pcap: str
    packets: int | None
    stop_reason: str | None


class HeadlessExport(NodeTarget):
    wait_seconds: int = Field(60, ge=0, le=110)


class HeadlessSnippet(NodeTarget):
    snippet_id: str = Field(min_length=1, max_length=128, pattern=r"^[A-Za-z0-9_-]+$")
    revision: str = Field(min_length=1, max_length=128)
    variables: dict[str, str | bool | int] = Field(default_factory=dict, max_length=64)


class HeadlessRun(HeadlessSnippet):
    wait_seconds: int = Field(60, ge=0, le=110)


class ConsoleApprovalTarget(NodeTarget):
    approval_id: str = Field(min_length=16, max_length=128, pattern=r"^[A-Za-z0-9_-]+$")


class ConsoleWrite(ConsoleApprovalTarget):
    wait_seconds: int = Field(60, ge=0, le=110)


class ReadStartup(NodeTarget, StartupReadBody):
    pass


class ReadStartupRun(NodeTarget):
    run_id: str = Field(pattern=r"^[0-9a-f]{32}$")


class RequestStartupSave(NodeTarget, StartupApprovalBody):
    pass


class ApplyStartupSave(NodeTarget, StartupApplyBody):
    pass


class AppliedStartupSave(StartupSaveResult):
    replayed: bool


class NodeLogs(NodeTarget):
    lines: int = Field(80, ge=1, le=200)


class ConsoleRunTarget(LabTarget):
    run_id: str = Field(min_length=1, max_length=128, pattern=r"^[A-Za-z0-9_-]+$")


class ConsoleCapture(ConsoleRunTarget):
    capture: str = Field(min_length=1, max_length=128, pattern=r"^[A-Za-z0-9][A-Za-z0-9_.-]*$")


class Lifecycle(GuardedLabTarget):
    node_ids: list[int] | None = Field(None, min_length=1, max_length=200)
    timeout: int = Field(0, ge=0, le=90)


class SubmitOperation(LabTarget, OperationRequest):
    expected_lab_id: str = Field(min_length=1, max_length=255)
    idempotency_key: str = Field(min_length=1, max_length=128, pattern=r"^[!-~]+$")


class SubmittedOperation(OperationDetail):
    replayed: bool


class ListOperations(LabTarget):
    limit: int = Field(20, ge=1, le=50)
    offset: int = Field(0, ge=0, le=10_000)


class OperationTarget(LabTarget):
    operation_id: str = Field(min_length=1, max_length=64, pattern=r"^[A-Za-z0-9_-]+$")


class ReadOperation(OperationTarget):
    wait: float = Field(0, ge=0, le=60)


class LinkTarget(LabTarget):
    link_id: str = Field(min_length=1, max_length=128, pattern=r"^[A-Za-z0-9_-]+$")


class Disconnect(LinkTarget, GuardedLabTarget):
    pass


class LinkControl(LinkTarget):
    settings: LinkRuntimeRequest


class WipeDraft(LabTarget):
    node_ids: list[int] = Field(min_length=1, max_length=200)
    purge: bool = Field(False, description="Also destroy platform-held configuration backups (IOL snapshots and disk archives).")


class WipeTarget(LabTarget):
    approval_id: str = Field(min_length=20, max_length=80, pattern=r"^[A-Za-z0-9_-]+$")


class WaitNode(NodeTarget):
    state: Literal["running", "stopped"]
    timeout_seconds: int = Field(15, ge=1, le=60)


# #701 Lane 2: the mutating node-disk operations, one model per REST body.
_DISK_ID_FIELD = Field(pattern=r"^[0-9a-f]{32}$")
_DISK_BUS = Literal["virtio", "sata", "hd", "scsi", "lsi", "megasas", "virtide"]
_DISK_SLOT = Field(ge=0, le=25)


class MigrateNodeDisks(NodeTarget):
    force: bool = Field(False, description="Allow switching the pinned single/multi layout.")


class MoveNodeDisk(NodeTarget):
    disk_id: str = _DISK_ID_FIELD
    bus: _DISK_BUS
    slot: int = _DISK_SLOT
    boot: bool | None = Field(None, description="Make this disk the boot disk, or explicitly not.")
    force: bool = False


class SwapNodeDisks(NodeTarget):
    disk_id_a: str = _DISK_ID_FIELD
    disk_id_b: str = _DISK_ID_FIELD
    force: bool = False


class AttachNodeDisk(NodeTarget):
    disk_id: str = _DISK_ID_FIELD
    bus: _DISK_BUS
    slot: int = _DISK_SLOT
    boot: bool | None = None
    force: bool = False


class DetachNodeDisk(NodeTarget):
    disk_id: str = _DISK_ID_FIELD
    force: bool = Field(False, description="Allow switching the pinned single/multi layout.")


class AddNodeDisk(NodeTarget):
    bus: _DISK_BUS
    slot: int = _DISK_SLOT
    size_gib: int | None = Field(None, ge=1, le=4096)
    boot: bool | None = None
    force: bool = False


class GrowNodeDisk(NodeTarget):
    disk_id: str = _DISK_ID_FIELD
    size_gib: int = Field(ge=1, le=4096)


class DeleteNodeDisk(NodeTarget):
    disk_id: str = _DISK_ID_FIELD
    force: bool = Field(False, description="Allow switching the pinned single/multi layout.")


def _filename(principal, target: str) -> str:
    try:
        canonical = labs._existing_lab_path(target)
    except PermissionError:
        raise ToolError(403, "Lab access denied.") from None
    if not principal.permits_lab(canonical):
        raise ToolError(403, "Lab access denied.")
    return canonical


async def _authorized_lab(principal, target: str) -> tuple[str, str | None]:
    """Check account access for tools that read lab files directly."""
    filename = _filename(principal, target)
    try:
        async with async_session_maker() as db:
            return await labs._authorize_lab(principal.user, filename, db)
    except labs.LabAccessDenied:
        raise ToolError(403, "Lab access denied.") from None


async def _authorized_snapshot(principal, target: str) -> tuple[str, dict]:
    filename, expected_id = await _authorized_lab(principal, target)
    data = await asyncio.to_thread(_snapshot, filename)
    if expected_id is not None and lab_identity(data) != expected_id:
        raise ToolError(403, "Lab access denied.")
    return filename, data


def _snapshot(filename: str) -> dict:
    root = _labs_dir()
    data = read_canonical_lab(root, root / filename)
    if data is None:
        raise ToolError(404, "Lab not found.")
    if data.get("schema") != 2 and data.get("schema_version") != 2:
        raise ToolError(422, "Lab uses an unsupported schema.")
    return data


def _subset(record: dict, fields: str) -> dict:
    return {field: record[field] for field in fields.split() if field in record}


def _page(items, offset: int, limit: int):
    return items[offset:offset + limit], offset + limit if offset + limit < len(items) else None


async def _identity(request, principal, credential, args):
    user = principal.user
    return {
        "username": user.username, "role": user.role, "scopes": sorted(principal.scopes),
        "lab_prefix": principal.lab_prefix, "quota": {"cpu": user.cpu, "ram_mb": user.ram},
    }


async def _capacity(request, principal, credential, args):
    if principal.user.role != "admin":
        raise ToolError(403, "Administrator access required.")
    memory = psutil.virtual_memory()
    return {"cpu": psutil.cpu_count(), "ram_mb": memory.total // (1024**2),
            "available_ram_mb": memory.available // (1024**2)}


async def _network_types(request, principal, credential, args):
    return {"network_types": list(get_args(NetworkType))}


async def _registered_owner(filename: str) -> str | None:
    async with async_session_maker() as db:
        lab = await LabService(db).get_lab_by_filename(filename)
    return lab.owner if lab else None


async def _list_labs(request, principal, credential, args):
    prefix = principal.lab_prefix
    if prefix and prefix.endswith(".json"):
        try:
            name, data = await _authorized_snapshot(principal, prefix)
        except ToolError as exc:
            if exc.code not in (403, 404):
                raise
            entries = []
        else:
            entries = [{"path": "/" + name, "name": (data.get("meta") or {}).get("name", name),
                        "owner": await _registered_owner(name)}]
    else:
        async with async_session_maker() as db:
            registrations = {lab.filename: (lab.owner, str(lab.id)) for lab in await LabService(db).list_labs()}
        entries = await asyncio.to_thread(_visible_lab_entries, principal, registrations)
    items, next_offset = _page(entries, args.offset, args.limit)
    return {"labs": items, "next_offset": next_offset}


def _visible_lab_entries(principal, registrations):
    root = _labs_dir()
    if principal.user.role == "admin":
        candidates = iter_lab_json_files(root)
    else:
        owned = (root / name for name, (owner, _) in registrations.items() if owner == principal.user.username)
        candidates = chain(owned, iter_lab_json_files(root / "Shared"))
    entries = {}
    for path in candidates:
        if not path.is_relative_to(root) or path.name.endswith(".v1.bak.json"):
            continue
        try:
            name = _filename(principal, path.relative_to(root).as_posix())
        except ToolError:
            continue
        if not path.is_file():
            continue
        if not labs.can_access_lab(principal.user, name, None):
            owner, expected_id = registrations.get(name, (None, None))
            if not labs.can_access_lab(principal.user, name, owner):
                continue
            if lab_identity(read_canonical_lab(root, path)) != expected_id:
                continue
        entries[name] = {"path": "/" + name, "name": path.stem, "owner": registrations.get(name, (None, None))[0]}
    return [entries[name] for name in sorted(entries)]


async def _lab(request, principal, credential, args):
    filename, data = await _authorized_snapshot(principal, args.lab)
    result = {
        "lab": filename, "lab_id": data.get("id"), "revision": (data.get("meta") or {}).get("revision", 0),
        "owner": await _registered_owner(filename), "next_offset": None,
    }
    collections = (
        ("nodes", data["nodes"].values(), "id name type template status runtime_state", " image cpu ram ethernet left top"),
        ("networks", data["networks"].values(), "id name type implicit", " left top"),
        ("links", data["links"], "id from to", " label style_override metrics"),
    )
    for name, records, summary, extra in collections:
        if args.fields is not None and name not in args.fields:
            continue
        if name == "nodes":
            enriched = await asyncio.to_thread(NodeRuntimeService().enrich_nodes, data)
            records = enriched.values()
        fields = summary + (extra if args.detail == "full" else "")
        items, offset = _page(list(records), args.offset, args.limit)
        result[name] = [_subset(item, fields) for item in items]
        if offset is not None:
            result["next_offset"] = offset
    return result


async def _catalog(request, principal, credential, args):
    snapshot, pending = await labs.node_catalog_service.get_with_pending(labs._node_catalog_cache_key())
    entries = [
        {
            **_subset(t, "key type name"),
            "console_profile": t.get("console_profile"),
            "images": [i["image"] for i in t["images"][:50]],
            "image_count": len(t["images"]),
        }
        for t in snapshot["templates"]
        if t["images"] and not t.get("paired_parent") and args.type in (None, t["type"])
    ]
    if args.type in (None, "paired"):
        entries.extend({**_subset(t, "key name"), "type": "paired"} for t in snapshot["paired_templates"]
                       if t.get("valid"))
    entries, next_offset = _page(entries, args.offset, args.limit)
    return {"templates": entries, "next_offset": next_offset, "pending": pending}


async def _rest(request, credential, method, path, *, body=None, headers=None, params=None, binary_type=None):
    transport = httpx.ASGITransport(
        app=request.app, raise_app_exceptions=False, client=(client_ip() or "127.0.0.1", 0),
    )
    extra = {"Authorization": f"Bearer {credential}", **(headers or {})}
    async with httpx.AsyncClient(transport=transport, base_url="http://nova-ve.internal") as client:
        response = await client.request(method, path, json=body, headers=extra, params=params)
    if binary_type and response.is_success:
        if response.headers.get("Content-Type") != binary_type:
            raise ToolError(502, "The capture response has an unexpected content type.")
        return response
    try:
        payload = response.json()
    except ValueError:
        raise ToolError(response.status_code, "The nova-ve operation failed.") from None
    code = max(response.status_code, payload.get("code", response.status_code))
    if code >= 400:
        detail = payload.get("detail")
        message = payload.get("message")
        reason = payload.get("reason")
        revision = payload.get("revision")
        fields = payload.get("fields")
        if isinstance(detail, dict):
            message = detail.get("message", message)
            reason = detail.get("reason", reason)
            revision = detail.get("revision", revision)
            fields = detail.get("fields", fields)
        elif isinstance(detail, list):
            fields = [_subset(item, "loc msg type") for item in detail if isinstance(item, dict)]
        elif isinstance(detail, str):
            message = message or detail
        data = payload.get("data")
        outcome = None
        if isinstance(data, dict):
            if revision is None and type(data.get("current_revision")) is int:
                revision = data["current_revision"]
            if "results" in data and "operation" in data:
                outcome = data
            elif "result" in data and "lab_file_present" in data:
                outcome = _subset(data, "result lab_file_present registration_present message warnings")
            elif "result" in data and "folder_present" in data:
                outcome = _subset(data, "result folder_present message warnings")
        retry = response.headers.get("Retry-After", "")
        raise ToolError(
            code, message or "The nova-ve operation failed.", fields,
            revision=revision, outcome=outcome, reason=reason,
            retry_after=int(retry) if retry.isascii() and retry.isdecimal() and len(retry) <= 8 else None,
        )
    return payload


def _plan_signature(principal, deadline: int, design: dict, *, purpose: str):
    serialized = json.dumps(
        ["nova-ve mcp plan v1", purpose, str(principal.id), principal.user.role,
         principal.user.folder, principal.lab_prefix, deadline, design],
        sort_keys=True, separators=(",", ":"), allow_nan=False,
    )
    return hmac.new(get_settings().SECRET_KEY.encode(), serialized.encode(), hashlib.sha256).hexdigest()


async def _build(request, principal, credential, args):
    apply = isinstance(args, ApplyBuild)
    design = args.design.model_dump(by_alias=True, exclude_unset=True)
    if apply:
        expires, supplied = args.plan_id.split(".", 1)
        if int(expires) <= time.time() or not hmac.compare_digest(
            _plan_signature(principal, int(expires), design, purpose="build"), supplied,
        ):
            raise ToolError(409, "The build plan expired or changed. Validate the design again.")
    result = await _rest(
        request, credential, "POST", "/api/labs/build", body=design,
        headers={"Idempotency-Key": args.idempotency_key} if apply else None,
        params={"mode": "apply" if apply else "validate"},
    )
    data = result["data"]
    if not apply:
        expires = int(time.time()) + 1800
        data["plan_id"] = f"{expires}.{_plan_signature(principal, expires, design, purpose="build")}"
    return data


async def _edit(request, principal, credential, args):
    if args.batch.expected_lab_id is None:
        raise ToolError(422, "Read the lab and supply its id as expected_lab_id.")
    filename = _filename(principal, args.lab)
    body = args.batch.model_dump(by_alias=True, exclude_unset=True)
    review = {"lab": filename, "batch": body}
    apply = isinstance(args, ApplyEdit)
    if apply:
        expires, supplied = args.plan_id.split(".", 1)
        if int(expires) <= time.time() or not hmac.compare_digest(
            _plan_signature(principal, int(expires), review, purpose="edit"), supplied,
        ):
            raise ToolError(409, "The edit plan expired or changed. Validate the batch again.")
    result = await _rest(
        request, credential, "POST", f"/api/labs/{quote(filename)}/edits", body=body,
        headers={"Idempotency-Key": args.idempotency_key} if apply else None,
        params={"mode": "apply" if apply else "validate"},
    )
    data = result["data"]
    if not apply:
        expires = int(time.time()) + 1800
        data["plan_id"] = f"{expires}.{_plan_signature(principal, expires, review, purpose='edit')}"
    return data


async def _apply_single_edit(request, principal, credential, args, changes, *, snapshot=None):
    filename = _filename(principal, args.lab)
    expected_lab_id, expected_revision = args.expected_lab_id, args.expected_revision
    if expected_lab_id is None or expected_revision is None:
        # Not pinned by the caller: the lab as it is now. The edit still refuses a lab that moved meanwhile.
        if snapshot is None:
            _, snapshot = await _authorized_snapshot(principal, filename)
        current = snapshot
        expected_lab_id = str(current.get("id") or "") if expected_lab_id is None else expected_lab_id
        expected_revision = labs._lab_revision(current) if expected_revision is None else expected_revision
    result = await _rest(
        request, credential, "POST", f"/api/labs/{quote(filename)}/edits",
        body={**changes, "expected_lab_id": expected_lab_id, "expected_revision": expected_revision},
        headers={"Idempotency-Key": args.idempotency_key} if args.idempotency_key else None,
        params={"mode": "apply"},
    )
    return result["data"]


async def _layout(request, principal, credential, args):
    return await _apply_single_edit(request, principal, credential, args, {
        "layout": args.model_dump(include={"nodes", "networks"}),
    })


async def _move_lab(request, principal, credential, args):
    return await _move_lab_to(request, principal, credential, args, args.target_folder)


def _folder_url(path: str) -> str:
    """A folder as URL path segments, which the folder routes read from the labs root.

    Only URL segments are normalized. A path sent in a body goes as given:
    dropping its leading slash would turn a refused one into an accepted one.
    """
    try:
        folder = _normalize_folder_path(path)
    except ValueError as exc:
        raise ToolError(422, str(exc)) from None
    if not folder:
        raise ToolError(422, "Name a folder; the labs root cannot be used here.")
    return quote(folder)


def _listed_labs(labs_listed: list[dict]) -> list[dict]:
    return [_subset(lab, "file path owner nodes_running") for lab in labs_listed]


async def _list_folders(request, principal, credential, args):
    folder = _folder_url(args.path) if args.path else ""
    data = (await _rest(request, credential, "GET", f"/api/folders/{folder}"))["data"]
    folders, more_folders = _page(data["folders"], args.offset, args.limit)
    found, more_labs = _page(data["labs"], args.offset, args.limit)
    return {
        "folders": [_subset(entry, "name path owner") for entry in folders], "labs": _listed_labs(found),
        "next_offset": more_folders or more_labs,
    }


async def _list_shared_labs(request, principal, credential, args):
    data = (await _rest(request, credential, "GET", "/api/folders/"))["data"]
    found, offset = _page([lab for lab in data["labs"] if lab["path"].startswith("/Shared/")], args.offset, args.limit)
    return {"labs": _listed_labs(found), "next_offset": offset}


async def _create_folder(request, principal, credential, args):
    result = await _rest(request, credential, "POST", "/api/folders/", body=args.model_dump())
    return result["data"]


async def _rename_folder(request, principal, credential, args):
    result = await _rest(
        request, credential, "PUT", f"/api/folders/{_folder_url(args.path)}", body={"path": args.new_path},
    )
    return result["data"]


async def _request_folder_deletion(request, principal, credential, args):
    result = await _rest(request, credential, "POST", f"/api/folders/_/{_folder_url(args.path)}/delete-approvals")
    return result["data"]


async def _get_folder_deletion(request, principal, credential, args):
    result = await _rest(
        request, credential, "GET", f"/api/folders/_/{_folder_url(args.path)}/delete-approvals/{args.approval_id}",
    )
    return result["data"]


async def _delete_folder(request, principal, credential, args):
    result = await _rest(request, credential, "POST", f"/api/folders/_/{_folder_url(args.path)}/delete", body={
        "approval_id": args.approval_id,
    })
    return {**result["data"], "approval_id": args.approval_id, "replayed": result.get("replayed", False)}


async def _rename_lab(request, principal, credential, args):
    lab = quote(_filename(principal, args.lab))
    result = await _rest(
        request, credential, "POST", f"/api/labs/_/{lab}/rename",
        body=args.model_dump(include={"name", "filename"}), headers=args.identity_header(),
    )
    return result["data"]


async def _move_lab_to(request, principal, credential, args, target_folder: str):
    lab = quote(_filename(principal, args.lab))
    result = await _rest(
        request, credential, "POST", f"/api/labs/_/{lab}/move", body={"target_folder": target_folder},
        headers=args.identity_header(),
    )
    return result["data"]


async def _share_lab(request, principal, credential, args):
    # Normalizing is safe here: whatever the subfolder holds, the target stays under Shared/.
    try:
        subfolder = _normalize_folder_path(args.subfolder)
    except ValueError as exc:
        raise ToolError(422, str(exc)) from None
    return await _move_lab_to(request, principal, credential, args, f"Shared/{subfolder}".rstrip("/"))


async def _unshare_lab(request, principal, credential, args):
    filename = _filename(principal, args.lab)
    if not filename.startswith("Shared/"):
        raise ToolError(409, "The lab is not under Shared/.")
    target = args.target_folder
    if target is None:
        async with async_session_maker() as db:
            lab = await LabService(db).get_lab_by_filename(filename)
            account = await _find_account(db, lab.owner) if lab else None
        if account is None:
            raise ToolError(422, "The lab has no registered owner. Give target_folder.")
        try:
            target = account_folder(*account)
        except ValueError as exc:
            raise ToolError(409, f"{account[0]} has no folder to move this into: {exc}") from None
    else:
        try:
            normalized = _normalize_folder_path(target)
        except ValueError as exc:
            raise ToolError(422, str(exc)) from None
        if normalized == "Shared" or normalized.startswith("Shared/"):
            raise ToolError(422, "target_folder must be outside Shared/.")
    return await _move_lab_to(request, principal, credential, args, target)


async def _transfer_lab_owner(request, principal, credential, args):
    lab = quote(_filename(principal, args.lab))
    result = await _rest(
        request, credential, "PUT", f"/api/labs/_/{lab}/owner", body={"owner": args.owner},
        headers=args.identity_header(),
    )
    return result["data"]


async def _transfer_folder_owner(request, principal, credential, args):
    result = await _rest(
        request, credential, "PUT", f"/api/folders/_/{_folder_url(args.path)}/owner", body={"owner": args.owner},
    )
    return result["data"]


async def _plan_layout(request, principal, credential, args):
    lab = quote(_filename(principal, args.lab))
    result = await _rest(
        request, credential, "GET", f"/api/labs/{lab}/auto-layout",
        params=args.model_dump(exclude={"lab"}),
    )
    return result["data"]


async def _annotations(request, principal, credential, args):
    lab = quote(_filename(principal, args.lab))
    result = await _rest(request, credential, "GET", f"/api/labs/{lab}/annotations")
    data = result["data"]
    notes, offset = _page(data["annotations"], args.offset, args.limit)
    return {**data, "annotations": notes, "next_offset": offset}


async def _clone_lab(request, principal, credential, args):
    body = args.model_dump(exclude={"idempotency_key"}, exclude_none=True)
    body["source"] = _filename(principal, args.source)
    body["destination"] = _filename(principal, args.destination)
    result = await _rest(
        request, credential, "POST", "/api/labs/clone", body=body,
        headers={"Idempotency-Key": args.idempotency_key},
    )
    return result["data"]


async def _request_lab_deletion(request, principal, credential, args):
    lab = quote(_filename(principal, args.lab))
    result = await _rest(
        request, credential, "POST", f"/api/labs/{lab}/delete-approvals",
        body=args.model_dump(exclude={"lab"}, exclude_none=True),
    )
    return result["data"]


async def _get_lab_deletion(request, principal, credential, args):
    lab = quote(_filename(principal, args.lab))
    result = await _rest(request, credential, "GET", f"/api/labs/{lab}/delete-approvals/{args.approval_id}")
    return result["data"]


async def _delete_lab(request, principal, credential, args):
    lab = quote(_filename(principal, args.lab))
    result = await _rest(request, credential, "POST", f"/api/labs/{lab}/delete", body={
        "approval_id": args.approval_id,
    })
    return {**result["data"], "approval_id": args.approval_id, "replayed": result.get("replayed", False)}


async def _instructions(request, principal, credential, args):
    lab = quote(_filename(principal, args.lab))
    body = args.model_dump(include={"description", "body"}, exclude_none=True)
    if not body:
        raise ToolError(422, "Provide a description or lab instructions to update.")
    result = await _rest(request, credential, "PUT", f"/api/labs/{lab}/meta", body=body,
                         headers=args.identity_header())
    return _subset(result, "revision message")


async def _add_node(request, principal, credential, args):
    node = args.model_dump(include={"name", "image", "left", "top"})
    node.update(ref="node", type=args.template_type, template=args.template_key)
    return await _apply_single_edit(request, principal, credential, args, {"add": {"nodes": [node]}})


async def _connect(request, principal, credential, args):
    lab = quote(_filename(principal, args.lab))
    result = await _rest(
        request, credential, "POST", f"/api/labs/{lab}/links",
        body=args.model_dump(by_alias=True, include={"from_", "to"}),
        headers={**args.identity_header(), "Idempotency-Key": args.idempotency_key},
    )
    return {**_subset(result, "revision replayed message"),
            "link": _subset(result.get("link", {}), "id from to")}


async def _rename(request, principal, credential, args):
    change = args.model_dump(include={"node_id", "network_id", "name"})
    return await _apply_single_edit(request, principal, credential, args, {"rename": [change]})


def node_settings_batch(node: dict | int, changes: NodeChanges) -> dict:
    """The edit-batch sections that apply ``changes`` to one node: ``rename`` and ``settings``.

    ``node`` is the node's record or its id. Given the record (the
    assistant's review plans), fields whose value equals the stored one are
    left out, so the batch can be empty: nothing to change. Given the id
    (``update_node``), the batch is the request as sent.
    """
    node_id = int(node["id"] if isinstance(node, dict) else node)
    given = changes.model_dump(exclude_unset=True)
    if isinstance(node, dict):
        given = {field: value for field, value in given.items() if value != node.get(field)}
    batch = {}
    if "name" in given:
        batch["rename"] = [{"node_id": node_id, "name": given.pop("name")}]
    if given:
        batch["settings"] = [{"node_id": node_id, **given}]
    return batch


def interface_settings_batch(node: dict | int, interface_index: int, changes: InterfaceChanges) -> dict:
    """The ``settings`` section that applies ``changes`` to one interface of a node."""
    node_id = int(node["id"] if isinstance(node, dict) else node)
    given = changes.model_dump(exclude_unset=True)
    if isinstance(node, dict):
        interfaces = node.get("interfaces") or []
        stored = interfaces[interface_index] if 0 <= interface_index < len(interfaces) else None
        if isinstance(stored, dict):
            given = {field: value for field, value in given.items() if value != stored.get(field)}
            if not given:
                return {}
    return {"settings": [{"node_id": node_id, "interfaces": [{"index": interface_index, **given}]}]}


def _wire_end(end) -> dict:
    if not isinstance(end, dict):
        return {}
    if "node_id" in end:
        return {"node_id": end["node_id"], "interface_index": end.get("interface_index")}
    return {"network_id": end.get("network_id")}


def node_removal_batch(lab: dict, node_id: int) -> dict:
    """The ``remove`` section that deletes one node and every link it has, endpoints pinned.

    The hidden bridge of a node-to-node link goes with its links: when removing
    the node leaves a single link alone on one, that link is listed too, as
    the edit requires.
    """
    node = (lab.get("nodes") or {}).get(str(node_id))
    if not isinstance(node, dict):
        raise ToolError(404, "Node not found.")
    links = [link for link in lab.get("links") or [] if isinstance(link, dict)]
    ends = {id(link): (_wire_end(link.get("from")), _wire_end(link.get("to"))) for link in links}
    chosen = [link for link in links if any(end.get("node_id") == node_id for end in ends[id(link)])]
    hidden = {
        end["network_id"] for link in chosen for end in ends[id(link)]
        if "network_id" in end and ((lab.get("networks") or {}).get(str(end["network_id"])) or {}).get("implicit") is True
    }
    for network_id in sorted(hidden):
        attached = [link for link in links if any(end.get("network_id") == network_id for end in ends[id(link)])]
        left = [link for link in attached if link not in chosen]
        if len(left) == 1:
            chosen.append(left[0])
    return {"remove": {
        "nodes": [{"node_id": node_id, "name": str(node.get("name") or "")}],
        "links": [
            {"link_id": str(link.get("id")), "from": ends[id(link)][0], "to": ends[id(link)][1]}
            for link in chosen
        ],
    }}


async def _update_node(request, principal, credential, args):
    # The batch is exactly the request, so a retry under the same idempotency key replays it; the edit
    # operation ignores values equal to the stored ones and refuses a batch that changes nothing.
    return await _apply_single_edit(
        request, principal, credential, args, node_settings_batch(args.node_id, args.changes),
    )


async def _update_interface(request, principal, credential, args):
    return await _apply_single_edit(
        request, principal, credential, args,
        interface_settings_batch(args.node_id, args.interface_index, args.changes),
    )


async def _remove_node(request, principal, credential, args):
    _, snapshot = await _authorized_snapshot(principal, args.lab)
    return await _apply_single_edit(
        request, principal, credential, args, node_removal_batch(snapshot, args.node_id), snapshot=snapshot,
    )


async def _interfaces(request, principal, credential, args):
    lab = quote(_filename(principal, args.lab))
    result = await _rest(request, credential, "GET", f"/api/labs/{lab}/nodes/{args.node_id}/interfaces/v2")
    data = result["data"]
    if isinstance(data, list):
        data = [_subset(interface, "index id name network_id port_position planned_mac") for interface in data]
    return {"interfaces": data}


async def _list_node_disks(request, principal, credential, args):
    # #701: proxies the read-only disks GET, so every rule of the route (lab
    # confinement, remote placement, legacy derivation) holds for the tool too.
    lab = quote(_filename(principal, args.lab))
    result = await _rest(request, credential, "GET", f"/api/labs/{lab}/nodes/{args.node_id}/disks")
    return {"node_id": args.node_id, **result["data"]}


async def _disk_operation(request, principal, credential, args, op, suffix="", body=None, params=None):
    """Proxy one mutating disk operation; the route's rules all hold."""
    lab = quote(_filename(principal, args.lab))
    path = f"/api/labs/{lab}/nodes/{args.node_id}/disks"
    if suffix:
        path += f"/{suffix}"
    result = await _rest(request, credential, "POST", path, body=body, params=params)
    data = {"node_id": args.node_id, **result["data"], "revision": result.get("revision")}
    if result.get("pending_disks_op") is not None:
        data["pending_disks_op"] = result["pending_disks_op"]
    return data


async def _migrate_node_disks(request, principal, credential, args):
    return await _disk_operation(
        request, principal, credential, args, "migrate", suffix="migrate",
        body={"force": args.force},
    )


async def _move_node_disk(request, principal, credential, args):
    return await _disk_operation(
        request, principal, credential, args, "move", suffix="move",
        body=args.model_dump(include={"disk_id", "bus", "slot", "boot", "force"}),
    )


async def _swap_node_disks(request, principal, credential, args):
    return await _disk_operation(
        request, principal, credential, args, "swap", suffix="swap",
        body=args.model_dump(include={"disk_id_a", "disk_id_b", "force"}),
    )


async def _attach_node_disk(request, principal, credential, args):
    return await _disk_operation(
        request, principal, credential, args, "attach", suffix="attach",
        body=args.model_dump(include={"disk_id", "bus", "slot", "boot", "force"}),
    )


async def _detach_node_disk(request, principal, credential, args):
    return await _disk_operation(
        request, principal, credential, args, "detach", suffix=args.disk_id,
        body={"force": args.force},
    )


async def _add_node_disk(request, principal, credential, args):
    return await _disk_operation(
        request, principal, credential, args, "add",
        body=args.model_dump(include={"bus", "slot", "size_gib", "boot", "force"}),
    )


async def _grow_node_disk(request, principal, credential, args):
    return await _disk_operation(
        request, principal, credential, args, "grow", suffix=args.disk_id,
        body={"size_gib": args.size_gib},
    )


async def _delete_node_disk(request, principal, credential, args):
    lab = quote(_filename(principal, args.lab))
    path = f"/api/labs/{lab}/nodes/{args.node_id}/disks/{args.disk_id}"
    params = {"confirm": "true", "force": "true" if args.force else "false"}
    result = await _rest(request, credential, "DELETE", path, params=params)
    data = {"node_id": args.node_id, **result["data"], "revision": result.get("revision")}
    if result.get("pending_disks_op") is not None:
        data["pending_disks_op"] = result["pending_disks_op"]
    return data


def _node_peer(data: dict, link: dict, far: dict) -> dict | None:
    """What the far end of a link is: a node, or a network (an implicit one resolves to its other node)."""
    nodes, networks = data.get("nodes") or {}, data.get("networks") or {}

    def node_end(end):
        if type(end.get("node_id")) is not int or type(end.get("interface_index")) is not int:
            return None
        return {"node_id": end["node_id"], "node": (nodes.get(str(end["node_id"])) or {}).get("name"),
                "interface_index": end["interface_index"]}

    if "network_id" not in far:
        return node_end(far)
    network = networks.get(str(far["network_id"])) or {}
    if network.get("implicit") is True:
        for other in data.get("links") or []:
            ends = [end for end in (other.get("from"), other.get("to")) if isinstance(end, dict)]
            if other is not link and any(end.get("network_id") == far["network_id"] for end in ends):
                peer = next((node_end(end) for end in ends if "node_id" in end), None)
                if peer:
                    return peer
    return {"network_id": far["network_id"], "network": network.get("name") or None}


async def _get_node(request, principal, credential, args):
    filename, data = await _authorized_snapshot(principal, args.lab)
    if str(args.node_id) not in (data.get("nodes") or {}):
        raise ToolError(404, "Node not found.")
    node = (await asyncio.to_thread(NodeRuntimeService().enrich_nodes, data))[str(args.node_id)]
    wired = {}
    for link in data.get("links") or []:
        sides = [link.get("from"), link.get("to")]
        for own, far in (sides, sides[::-1]):
            if isinstance(own, dict) and isinstance(far, dict) and own.get("node_id") == args.node_id \
                    and type(own.get("interface_index")) is int:
                wired[own["interface_index"]] = (link, far)
    interfaces = {}
    for position, interface in enumerate(node.get("interfaces") or []):
        if isinstance(interface, dict):
            interfaces[interface.get("index", position)] = interface.get("name") or ""
    result = {"interfaces": []}
    for index in sorted(interfaces.keys() | wired.keys()):
        link, far = wired.get(index, (None, None))
        result["interfaces"].append({
            "index": index, "name": interfaces.get(index, ""),
            "link_id": link.get("id") if link else None,
            "peer": _node_peer(data, link, far) if link else None,
        })
    result.update(_subset(node, "id name type template image cpu ram ethernet console second_console delay icon status"))
    launch_options = visible_launch_options(node)
    if launch_options is not None:
        result["launch_options"] = launch_options
    result["startup_config"] = bool(node.get("config"))
    result["runtime_state"] = node.get("runtime_state") or ("running" if node.get("status") == 2 else "stopped")
    resources = _subset(node, "cpu_usage ram_usage disk_usage")
    if resources:
        result["resources"] = resources
    return result


async def _list_recordings(request, principal, credential, args):
    lab = quote(_filename(principal, args.lab))
    result = await _rest(
        request, credential, "GET", f"/api/labs/{lab}/recordings",
        params={"node_id": args.node_id} if args.node_id is not None else None,
    )
    items, offset = _page(result["data"], args.offset, args.limit)
    fields = "id node_id node_name console started_at stopped_at duration log_size in_progress"
    return {"recordings": [_subset(item, fields) for item in items], "next_offset": offset}


def _redact_console_text(node: dict | None, text: str, removed: bool = False) -> str:
    """``text`` read from a node's console, redacted before a tool returns it.

    The node's console profile, then the patterns of every shipped profile
    (which also cover a node without a profile). ``removed`` marks a node no
    longer in its lab: its platform is unknown, so every profile's own-platform
    rules apply too. Stored files keep their original text; only what the tools
    return is redacted. Blocking: call it through :func:`_redact_console`.
    """
    profile = console_profiles.profile_for_node(node) if isinstance(node, dict) else None
    try:
        profiles = [profile] if profile is not None else []
        if removed:
            profiles = [
                each for each in console_profiles.load_profiles().values() if each.redact_local or each.keyless_json
            ]
        for each in profiles:
            text = console_profiles.redact_output(each, text)
        return console_profiles.redact_generic(text)
    except console_profiles.ConsoleProfileError:
        raise ToolError(503, "Console text cannot be redacted right now, so it is not returned.") from None


async def _redact_console(principal, filename: str, node_id: object, text: str) -> str:
    """Read the profile only from an authorized snapshot, then redact off-loop."""
    if not text:
        return text
    node, removed = None, False
    if node_id is not None:
        _, data = await _authorized_snapshot(principal, filename)
        node = (data.get("nodes") or {}).get(str(node_id))
        removed = node is None
    return await asyncio.to_thread(_redact_console_text, node, text, removed)


_RUN_FIELDS = "id node_id node_name snippet_id status reason started_at finished_at unresolved_settings headless"


async def _run_view(principal, filename: str, run: dict) -> dict:
    """What the tools show of a run record: no plan, sent commands or
    variables (a snippet variable may hold a secret), and the message
    redacted (a failure message may quote a line of the device's output)."""
    view = {
        **_subset(run, _RUN_FIELDS),
        "captures": [artifact["name"] for artifact in run.get("artifacts") or [] if "name" in artifact],
    }
    if "message" in run:
        message = run["message"]
        view["message"] = (
            await _redact_console(principal, filename, run.get("node_id"), message) if isinstance(message, str) else None
        )
    return view


async def _read_recording(request, principal, credential, args):
    filename = _filename(principal, args.lab)
    lab = quote(filename)
    result = await _rest(
        request, credential, "GET", f"/api/labs/{lab}/recordings/{args.recording_id}/content",
    )
    # The id is "<node id>--<file>": the route above has already validated it.
    node_dir = args.recording_id.partition("--")[0]
    # Only the end of a long log is read: its first line may start inside a
    # keyword that no redaction recognizes, so it is dropped.
    clean = clean_clipped_text if result["data"].get("truncated") else clean_console_text
    text = clean(result["data"]["text"])
    text = await _redact_console(principal, filename, int(node_dir) if node_dir.isdigit() else None, text)
    end = args.offset + args.limit
    return {
        "recording_id": args.recording_id, "text": text[args.offset:end], "offset": args.offset,
        "next_offset": end if end < len(text) else None, "total_chars": len(text),
        "truncated": bool(result["data"].get("truncated")),
    }


async def _list_console_runs(request, principal, credential, args):
    lab = quote(_filename(principal, args.lab))
    result = await _rest(
        request, credential, "GET", f"/api/labs/{lab}/snippets/runs",
        params={"node_id": args.node_id} if args.node_id is not None else None,
    )
    items, offset = _page(result["data"], args.offset, args.limit)
    filename = _filename(principal, args.lab)
    runs = [await _run_view(principal, filename, {key: value for key, value in run.items() if key != "message"}) for run in items]
    return {"runs": runs, "next_offset": offset}


def _console_path(principal, args):
    lab = quote(_filename(principal, args.lab))
    return f"/api/labs/{lab}/nodes/{args.node_id}/console/headless"


async def _headless_capabilities(request, principal, credential, args):
    result = await _rest(request, credential, "GET", _console_path(principal, args))
    return result["data"]


async def _export_running_config(request, principal, credential, args):
    result = await _rest(
        request, credential, "POST", _console_path(principal, args) + "/export",
        body={"wait_seconds": args.wait_seconds},
    )
    return result["data"]


async def _run_readonly_snippet(request, principal, credential, args):
    result = await _rest(
        request, credential, "POST", _console_path(principal, args) + f"/snippets/{args.snippet_id}/runs",
        body=args.model_dump(include={"revision", "variables", "wait_seconds"}),
    )
    return result["data"]


async def _request_console_config(request, principal, credential, args):
    result = await _rest(
        request, credential, "POST", _console_path(principal, args) + "/config/approvals",
        body=args.model_dump(include={"snippet_id", "revision", "variables"}),
    )
    return result["data"]


async def _get_console_approval(request, principal, credential, args):
    result = await _rest(
        request, credential, "GET", _console_path(principal, args) + f"/config/approvals/{args.approval_id}",
    )
    return result["data"]


async def _apply_console_config(request, principal, credential, args):
    result = await _rest(
        request, credential, "POST", _console_path(principal, args) + "/config",
        body=args.model_dump(include={"approval_id", "wait_seconds"}),
    )
    return result["data"]


def _startup_path(principal, args):
    lab = quote(_filename(principal, args.lab))
    return f"/api/labs/{lab}/nodes/{args.node_id}/startup-config"


async def _startup_capabilities(request, principal, credential, args):
    result = await _rest(request, credential, "GET", _startup_path(principal, args))
    return result["data"]


async def _read_startup(request, principal, credential, args):
    result = await _rest(request, credential, "POST", _startup_path(principal, args) + "/read",
                         body={"wait_seconds": args.wait_seconds})
    return result["data"]


async def _read_startup_run(request, principal, credential, args):
    result = await _rest(request, credential, "GET", _startup_path(principal, args) + f"/reads/{args.run_id}")
    return result["data"]


async def _request_startup(request, principal, credential, args):
    result = await _rest(request, credential, "POST", _startup_path(principal, args) + "/approvals",
                         body={"read_run_id": args.read_run_id})
    return result["data"]


async def _get_startup_approval(request, principal, credential, args):
    result = await _rest(request, credential, "GET",
                         _startup_path(principal, args) + f"/approvals/{args.approval_id}")
    return result["data"]


async def _apply_startup(request, principal, credential, args):
    result = await _rest(request, credential, "POST", _startup_path(principal, args) + "/apply",
                         body={"approval_id": args.approval_id, "wait_seconds": args.wait_seconds})
    return {**result["data"], "replayed": result.get("replayed", False)}


async def _node_logs(request, principal, credential, args):
    lab = quote(_filename(principal, args.lab))
    result = await _rest(
        request, credential, "GET", f"/api/labs/{lab}/nodes/{args.node_id}/logs",
        params={"tail": args.lines, "follow": "false"},
    )
    raw = result["data"]["logs"].encode()
    text = raw[-32768:].decode(errors="replace")
    if len(raw) > 32768 and "\n" in text:
        # A cut log can start in the middle of a line, and so of a keyword redaction looks for.
        text = text.split("\n", 1)[1]
    # Runtime logs can carry console output, so they are redacted like it.
    return {"logs": await _redact_console(principal, _filename(principal, args.lab), args.node_id, text),
            "truncated": len(raw) > 32768}


async def _console_run(request, principal, credential, args):
    filename = _filename(principal, args.lab)
    lab = quote(filename)
    result = await _rest(request, credential, "GET", f"/api/labs/{lab}/snippets/runs/{args.run_id}")
    return await _run_view(principal, filename, result["data"])


async def _cancel_console_run(request, principal, credential, args):
    filename = _filename(principal, args.lab)
    result = await _rest(request, credential, "POST", f"/api/labs/{quote(filename)}/snippets/runs/{args.run_id}/cancel")
    return await _run_view(principal, filename, result["data"])


async def _console_capture(request, principal, credential, args):
    filename = _filename(principal, args.lab)
    lab = quote(filename)
    result = await _rest(
        request, credential, "GET",
        f"/api/labs/{lab}/snippets/runs/{args.run_id}/files/{quote(args.capture, safe='')}/content",
    )
    # Any run's capture (a user's running-config export too) is redacted with
    # the profile of the node it was read from.
    run = await _rest(request, credential, "GET", f"/api/labs/{lab}/snippets/runs/{args.run_id}")
    data = _subset(result["data"], "name text truncated")
    if isinstance(data.get("text"), str):
        data["text"] = await _redact_console(principal, filename, run["data"].get("node_id"), data["text"])
    resource = "/".join((quote(args.lab, safe=""), args.run_id, quote(args.capture, safe="")))
    return {**data, "uri": "nova-ve://console/" + resource}


async def _capture_interface(request, principal, credential, args):
    lab = quote(_filename(principal, args.lab))
    media_type = "application/vnd.tcpdump.pcap"
    response = await _rest(
        request, credential, "POST", f"/api/labs/{lab}/nodes/{args.node_id}/interfaces/{args.interface_index}/capture",
        params=args.model_dump(include={"duration_s", "max_bytes", "max_packets", "snaplen"}),
        binary_type=media_type,
    )
    if len(response.content) > args.max_bytes:
        raise ToolError(502, "The capture exceeded its requested byte limit.")
    count = response.headers.get("X-Capture-Packets", "")
    return {
        "encoding": "base64",
        "media_type": media_type,
        "pcap": base64.b64encode(response.content).decode("ascii"),
        "packets": int(count) if count.isascii() and count.isdecimal() and len(count) <= 8 else None,
        "stop_reason": response.headers.get("X-Capture-Stop-Reason"),
    }


async def _events(request, principal, credential, args):
    lab, data = await _authorized_snapshot(principal, args.lab)
    events, gap = ws_hub.replay_since(lab, args.since, identity=data.get("id"), require_identity=True)
    cursors = []
    for event in events:
        cursor = {"seq": event.seq, "type": event.type}
        revision = event.payload.get("revision")
        if type(revision) is int and revision >= 0:
            cursor["revision"] = revision
        cursors.append(cursor)
    return {"events": cursors, "head": ws_hub.head_seq(lab), "snapshot_required": gap}


async def _lifecycle(request, principal, credential, args, operation):
    lab = quote(_filename(principal, args.lab))
    result = await _rest(
        request, credential, "POST", f"/api/labs/{lab}/nodes/{operation}",
        body=args.model_dump(include={"node_ids"}, exclude_none=True),
        params={"timeout": args.timeout},
        headers=args.identity_header(),
    )
    return result["data"]


async def _start(request, principal, credential, args):
    return await _lifecycle(request, principal, credential, args, "start")


async def _stop(request, principal, credential, args):
    return await _lifecycle(request, principal, credential, args, "stop")


async def _submit_operation(request, principal, credential, args):
    lab = quote(_filename(principal, args.lab))
    result = await _rest(
        request, credential, "POST", f"/api/labs/{lab}/operations",
        body=args.model_dump(include={"operation", "node_ids", "expected_revision", "expected_lab_id"}, exclude_none=True),
        headers={"Idempotency-Key": args.idempotency_key},
    )
    return {**result["data"], "replayed": result.get("replayed", False)}


async def _list_operations(request, principal, credential, args):
    lab = quote(_filename(principal, args.lab))
    result = await _rest(
        request, credential, "GET", f"/api/labs/{lab}/operations",
        params={"limit": args.limit, "offset": args.offset},
    )
    return result["data"]


async def _get_operation(request, principal, credential, args):
    lab = quote(_filename(principal, args.lab))
    result = await _rest(
        request, credential, "GET", f"/api/labs/{lab}/operations/{args.operation_id}",
        params={"wait": args.wait},
    )
    return result["data"]


async def _cancel_operation(request, principal, credential, args):
    lab = quote(_filename(principal, args.lab))
    result = await _rest(request, credential, "POST", f"/api/labs/{lab}/operations/{args.operation_id}/cancel")
    return result["data"]


async def _disconnect_link(request, principal, credential, args):
    lab = quote(_filename(principal, args.lab))
    result = await _rest(request, credential, "DELETE", f"/api/labs/{lab}/links/{args.link_id}",
                         headers=args.identity_header())
    return _subset(result, "revision message already_deleted")


async def _read_link_runtime(request, principal, credential, args):
    lab = quote(_filename(principal, args.lab))
    result = await _rest(request, credential, "GET", f"/api/labs/{lab}/links/{args.link_id}/runtime")
    return result["data"]


async def _set_link_runtime(request, principal, credential, args):
    lab = quote(_filename(principal, args.lab))
    result = await _rest(
        request, credential, "POST", f"/api/labs/{lab}/links/{args.link_id}/runtime",
        body=args.settings.model_dump(exclude_unset=True),
    )
    return result["data"]


async def _request_wipe(request, principal, credential, args):
    lab = quote(_filename(principal, args.lab))
    result = await _rest(
        request, credential, "POST", f"/api/labs/{lab}/nodes/wipe/approvals",
        body={"node_ids": args.node_ids, "purge": args.purge},
    )
    return result["data"]


async def _check_wipe(request, principal, credential, args):
    lab = quote(_filename(principal, args.lab))
    result = await _rest(
        request, credential, "GET", f"/api/labs/{lab}/nodes/wipe/approvals/{args.approval_id}",
    )
    return result["data"]


async def _apply_wipe(request, principal, credential, args):
    lab = quote(_filename(principal, args.lab))
    result = await _rest(
        request, credential, "POST", f"/api/labs/{lab}/nodes/wipe",
        body={"approval_id": args.approval_id},
    )
    return {"approval_id": result["approval_id"], "replayed": result["replayed"], **result["data"]}


async def _wait(request, principal, credential, args):
    lab = quote(_filename(principal, args.lab))
    deadline = asyncio.get_running_loop().time() + args.timeout_seconds
    while True:
        data = (await _rest(request, credential, "GET", f"/api/labs/{lab}/nodes/{args.node_id}"))["data"]
        state = data.get("runtime_state") or ("running" if data.get("status") == 2 else "stopped")
        remaining = deadline - asyncio.get_running_loop().time()
        if state == args.state or remaining <= 0:
            return {"node_id": args.node_id, "state": state, "timed_out": state != args.state}
        await asyncio.sleep(min(1, remaining))


def _console_node_path(principal, lab: str, node_id: int) -> str:
    return f"/api/labs/{quote(_filename(principal, lab))}/nodes/{node_id}/console"


async def _run_console_on(request, principal, credential, lab: str, node_id: int, commands: list[str]) -> dict:
    result = await _rest(
        request, credential, "POST", _console_node_path(principal, lab, node_id) + "/commands",
        body={"commands": commands, "allow": CONSOLE_COMMAND_CLASSES},
    )
    return result["data"]


async def _run_console_command(request, principal, credential, args):
    return await _run_console_on(request, principal, credential, args.lab, args.node_id, [args.command])


#: Wall-clock budget for one multi-node console call. The nodes run one after
#: another, so the call stops starting nodes when the budget is spent and
#: reports the rest as not run: what already ran is never lost to a timeout.
CONSOLE_BATCH_BUDGET_SECONDS = 300.0


async def _run_console_commands(request, principal, credential, args):
    # One node after another: the console engine allows one run per account at a time.
    results = []
    deadline = time.monotonic() + CONSOLE_BATCH_BUDGET_SECONDS
    for position, node_id in enumerate(args.node_ids):
        remaining = deadline - time.monotonic()
        if remaining <= 1:
            for skipped in args.node_ids[position:]:
                results.append({"node_id": skipped, "error": {
                    "code": 408, "reason": "time_budget",
                    "message": "Not run: the time for this call was spent on the nodes before it.",
                }})
            break
        try:
            results.append(await asyncio.wait_for(
                _run_console_on(request, principal, credential, args.lab, node_id, args.commands), remaining,
            ))
        except TimeoutError:
            results.append({"node_id": node_id, "error": {
                "code": 408, "reason": "time_budget",
                "message": "Stopped: the time for this call ran out while this node was running.",
            }})
        except ToolError as exc:
            # One node's refusal is that node's result, not the call's.
            error = {"code": exc.code, "message": str(exc)}
            if exc.reason is not None:
                error["reason"] = exc.reason
            results.append({"node_id": node_id, "error": error})
    return {"results": results}


async def _read_console(request, principal, credential, args):
    result = await _rest(request, credential, "GET", _console_node_path(principal, args.lab, args.node_id) + "/screen")
    return {"node_id": args.node_id, **result["data"]}


async def _console_profile(request, principal, credential, args):
    result = await _rest(request, credential, "GET", _console_node_path(principal, args.lab, args.node_id) + "/profile")
    return {"node_id": args.node_id, **result["data"]}


@dataclass(frozen=True)
class Tool:
    description: str
    scope: str
    input: type[BaseModel]
    run: Callable
    readonly: bool = True
    idempotent: bool = True
    destructive: bool = False
    output: type[BaseModel] | None = None


TOOLS = {
    "whoami": Tool("Show the token's current identity, grants and account quotas.", "labs:read", Args, _identity),
    "host_capacity": Tool("Read the controller's CPU and memory capacity.", "admin", Args, _capacity),
    "list_labs": Tool("List labs visible to this token.", "labs:read", Page, _list_labs),
    "get_lab": Tool("Read a topology summary and observed node status.", "labs:read", LabView, _lab,
                    output=LabTopologyResult),
    "plan_auto_layout": Tool("Propose a lab layout as a reviewable batch without saving.", "labs:read",
                             AutoLayoutRequest, _plan_layout, output=AutoLayout),
    "list_lab_annotations": Tool("Read plain-text annotations for the selected lab.", "labs:read",
                                  AnnotationView, _annotations, output=AnnotationPage),
    "list_templates": Tool("List template/image combinations for authoring.", "labs:read", Catalog, _catalog),
    "list_network_types": Tool("List supported topology network type identifiers.", "labs:read", Args, _network_types),
    "get_node": Tool("Read one node's settings, supported QEMU launch options, observed state and interface peers.",
                     "labs:read", NodeTarget, _get_node, output=NodeDetail),
    "get_node_interfaces": Tool("Read interface indexes and names for one node.", "labs:read", NodeTarget, _interfaces),
    "list_node_disks": Tool(
        "Read one node's disks: attached disks with bus, slot and the boot disk, detached disks, "
        "and files the layout no longer references. Read-only; a legacy node shows its derived plan.",
        "labs:read", NodeTarget, _list_node_disks),
    "migrate_node_disks": Tool(
        "Record a legacy node's effective disk plan as its managed layout, renaming overlays to "
        "id-named files behind links of their current names (the QEMU command line does not change). "
        "Idempotent; the node must be stopped.",
        "labs:write", MigrateNodeDisks, _migrate_node_disks, False, True),
    "move_node_disk": Tool(
        "Move one attached disk to another bus and slot on a stopped node. The boot role follows the "
        "disk unless boot is set explicitly.",
        "labs:write", MoveNodeDisk, _move_node_disk, False),
    "swap_node_disks": Tool(
        "Swap the bus and slot of two attached disks on a stopped node; each keeps its boot role.",
        "labs:write", SwapNodeDisks, _swap_node_disks, False),
    "attach_node_disk": Tool(
        "Attach a detached disk to a bus and slot on a stopped node. Attaching a second disk to a "
        "single-disk node needs force.",
        "labs:write", AttachNodeDisk, _attach_node_disk, False),
    "detach_node_disk": Tool(
        "Detach one attached disk on a stopped node; its data file is kept for a later attach.",
        "labs:write", DetachNodeDisk, _detach_node_disk, False, False, True),
    "add_node_disk": Tool(
        "Add a blank disk (10 GiB by default) to a stopped node and attach it. A second disk on a "
        "single-disk node needs force.",
        "labs:write", AddNodeDisk, _add_node_disk, False, False),
    "grow_node_disk": Tool(
        "Grow one disk to an absolute size in GiB on a stopped node. Shrinking is refused.",
        "labs:write", GrowNodeDisk, _grow_node_disk, False),
    "delete_node_disk": Tool(
        "Delete one disk of a stopped node, its presentation link and its data file. Deleting the "
        "boot disk while others stay attached moves the boot role to the next disk.",
        "labs:write", DeleteNodeDisk, _delete_node_disk, False, False, True),
    "api_get": Tool("Read any allowlisted nova-ve GET endpoint as the caller; JSON only, secrets redacted.",
                    "labs:read", ApiGet, run_api_get),
    "get_headless_console": Tool("List approved template console operations and local eligibility.", "console:config", NodeTarget, _headless_capabilities),
    "get_console_profile": Tool(
        "Read which console commands may run on a node (examples of read-only and diagnostic commands) and whether a "
        "console sign-in is saved for it. A node without a profile supports reading its open console only. "
        "Never returns secrets.", "console:config", NodeTarget, _console_profile),
    "run_console_command": Tool(
        "Run one read-only or diagnostic CLI command (for example show or ping) on a running node's console and "
        "return its output. Configuration commands are refused. not_run lists commands that did not run; "
        "unresolved_settings lists console settings the run could not restore.", "console:config", RunConsoleCommand,
        _run_console_command, False, False),
    "run_console_commands": Tool(
        "Run up to 10 read-only or diagnostic CLI commands on each of up to 8 running nodes, one node after another; "
        "each node reports its own output (with not_run and unresolved_settings when a run stopped early) or error.",
        "console:config", RunConsoleCommands, _run_console_commands,
        False, False),
    "read_console": Tool(
        "Read the redacted tail of the user's own open telnet console (the node's first or second one), including "
        "on nodes without a console profile. This never attaches or types. open is false when no console is open. profile is null for read-only console "
        "access with best-effort generic redaction.", "console:config", NodeTarget, _read_console),
    "export_running_config": Tool("Export running configuration using the packaged read-only snippet.", "console:config", HeadlessExport, _export_running_config, idempotent=False),
    "run_readonly_snippet": Tool("Run a supported, read-only snippet matching the node's image.", "console:config", HeadlessRun, _run_readonly_snippet, idempotent=False),
    "request_console_config": Tool("Request signed-in review of a versioned configuration snippet.", "console:config", HeadlessSnippet, _request_console_config, False, False),
    "get_console_approval": Tool("Read the state of a configuration approval.", "console:config", ConsoleApprovalTarget, _get_console_approval),
    "apply_console_config": Tool("Apply the exact approved node and snippet parameters.", "console:config", ConsoleWrite, _apply_console_config, False, destructive=True),
    "get_startup_config_capabilities": Tool("Check whether the node supports startup configuration reads and saves.",
                                           "console:config", NodeTarget, _startup_capabilities,
                                           output=StartupCapability),
    "read_startup_config": Tool("Read and compare the selected guest's running and startup configuration.",
                                "console:config", ReadStartup, _read_startup, idempotent=False,
                                output=StartupConfigRead),
    "get_startup_config_read": Tool("Read the completed output of a started configuration comparison.",
                                    "console:config", ReadStartupRun, _read_startup_run, output=StartupConfigRead),
    "request_startup_config_save": Tool("Request human approval to persist the reviewed running configuration.",
                                       "console:config", RequestStartupSave, _request_startup, False, False,
                                       output=StartupApproval),
    "get_startup_config_approval": Tool("Get the status of the reviewed startup configuration save.",
                                         "console:config", ConsoleApprovalTarget, _get_startup_approval,
                                         output=StartupApproval),
    "save_startup_config": Tool("Persist the exact reviewed configuration after approval and verify the result.",
                                "console:config", ApplyStartupSave, _apply_startup, False, destructive=True,
                                output=AppliedStartupSave),
    "list_recordings": Tool("List a lab's console session recordings, newest first.", "console:config",
                            ListRecordings, _list_recordings),
    "read_recording": Tool("Read a page of a recording's ANSI-stripped text (the most recent 512 KiB of the log).",
                           "console:config", ReadRecording, _read_recording),
    "list_console_runs": Tool("List a lab's console snippet runs, newest first.", "console:config",
                              ListConsoleRuns, _list_console_runs),
    "get_node_logs": Tool("Read bounded runtime log output for one node.", "console:config", NodeLogs, _node_logs),
    "get_console_run": Tool("Read the status, outcomes and capture names of an authorized snippet run.", "console:config", ConsoleRunTarget, _console_run),
    "cancel_console_run": Tool("Cancel a running console snippet and read its recorded state.", "console:config", ConsoleRunTarget, _cancel_console_run, False),
    "read_console_capture": Tool("Read a previously published console snippet capture.", "console:config", ConsoleCapture, _console_capture),
    "capture_interface": Tool("Collect a bounded PCAP on an explicitly selected running lab interface.",
                              "console:config", CaptureInterface, _capture_interface, idempotent=False,
                              output=InterfaceCaptureResult),
    "get_lab_events": Tool("Read event cursors for an explicitly selected lab.", "labs:read", LabEvents, _events),
    "validate_lab_build": Tool("Validate a complete new-lab design without saving.", "labs:write", ValidateBuild,
                               _build, output=BuildValidationResult),
    "build_lab": Tool("Save a reviewed new-lab design with its nodes stopped.", "labs:write", ApplyBuild,
                      _build, False, output=BuildResult),
    "validate_lab_edit": Tool("Preview a batch against the lab's current identity and revision.",
                              "labs:write", ReviewEdit, _edit, output=EditValidationResult),
    "apply_lab_edit": Tool("Apply one validated topology edit batch at its reviewed revision.",
                           "labs:write", ApplyEdit, _edit, False, destructive=True, output=EditResult),
    "set_lab_layout": Tool("Save node and network positions at an expected revision.", "labs:write", Layout,
                           _layout, False, destructive=True, output=EditResult),
    "move_lab": Tool("Move an authorized lab to another visible folder. Every node must be stopped.",
                     "labs:write", MoveLab, _move_lab, False, False, True),
    "clone_lab": Tool("Copy an authorized lab to a new path with stopped nodes.", "labs:write", CloneLab,
                      _clone_lab, False, output=CloneResult),
    "request_lab_deletion": Tool("Ask the signed-in account to review deletion of a whole lab.",
                                 "labs:write", RequestLabDeletion, _request_lab_deletion, False, False,
                                 output=DeleteApproval),
    "get_lab_deletion_approval": Tool("Read the state of a whole-lab deletion approval.",
                                      "labs:write", LabDeletionTarget, _get_lab_deletion, output=DeleteApproval),
    "delete_lab": Tool("Apply an approved whole-lab deletion.", "labs:write", LabDeletionTarget,
                       _delete_lab, False, destructive=True, output=LabDeletionResult),
    "set_lab_instructions": Tool("Update a lab's description or exercise instructions.", "labs:write", LabInstructions, _instructions, False),
    "add_node": Tool("Place one template node in an existing lab.", "labs:write", AddNode, _add_node,
                     False, output=EditResult),
    "disconnect": Tool("Disconnect a link in the selected lab.", "labs:write", Disconnect, _disconnect_link, False, destructive=True),
    "connect": Tool("Connect one interface to another interface or an existing network.", "labs:write", Connect, _connect, False),
    "rename_node": Tool("Change one node's display name.", "labs:write", Rename, _rename,
                        False, destructive=True, output=EditResult),
    "update_node": Tool(
        "Change one node's name or settings (image, cpu, ram in MB, ethernet, console, second_console, icon, delay, "
        "and supported QEMU launch_options) "
        "as one revision. A running node takes cpu, ram and delay for its next start (the result lists them under "
        "restart_required); image, ethernet, console modes and launch_options need the node stopped. "
        "Set an individual launch option to null to restore its template default. Reducing ethernet below a "
        "connected interface is refused. The result's diff lists each change.",
        "labs:write", UpdateNode, _update_node, False, destructive=True, output=EditResult),
    "update_interface": Tool(
        "Set or clear the planned MAC address or the port anchor of one node interface as one revision.",
        "labs:write", UpdateInterface, _update_interface, False, destructive=True, output=EditResult),
    "remove_node": Tool(
        "Delete one stopped node and every link it has as one revision. Needs a signed-in session: a token "
        "receives session_required.",
        "labs:write", RemoveNode, _remove_node, False, False, True, output=EditResult),
    "rename_network": Tool("Change one network's display name.", "labs:write", RenameNetwork, _rename,
                           False, destructive=True, output=EditResult),
    "start_nodes": Tool("Start selected nodes, or all nodes in the named lab.", "nodes:run", Lifecycle, _start, False),
    "stop_nodes": Tool("Stop selected nodes, or all nodes in the named lab.", "nodes:run", Lifecycle, _stop, False, destructive=True),
    "submit_lifecycle_operation": Tool("Queue a durable start or stop with an idempotency key.", "nodes:run",
                                       SubmitOperation, _submit_operation, False, destructive=True,
                                       output=SubmittedOperation),
    "list_lifecycle_operations": Tool("List reconnectable operations for this lab and credential.", "labs:read",
                                      ListOperations, _list_operations, output=OperationPage),
    "get_lifecycle_operation": Tool("Read a recorded operation, including each node's outcome.", "labs:read",
                                    ReadOperation, _get_operation, output=OperationDetail),
    "cancel_lifecycle_operation": Tool("Cancel pending nodes in a recorded start or stop.", "nodes:run",
                                       OperationTarget, _cancel_operation, False, output=OperationDetail),
    "get_link_runtime": Tool("Read the link's supported controls, saved intent and observed settings.", "labs:read", LinkTarget, _read_link_runtime),
    "set_link_runtime": Tool("Preflight or apply carrier and impairment at an expected revision.", "nodes:run", LinkControl, _set_link_runtime, False, destructive=True),
    "request_node_wipe": Tool("Request a human review of an exact set of nodes before wiping them.", "nodes:run", WipeDraft, _request_wipe, False, False),
    "get_wipe_approval": Tool("Read the status or result of a wipe approval.", "nodes:run", WipeTarget, _check_wipe),
    "wipe_nodes": Tool("Apply a wipe approved by the signed-in account.", "nodes:run", WipeTarget, _apply_wipe, False, destructive=True),
    "wait_for_node": Tool("Wait for an observed running or stopped state.", "nodes:run", WaitNode, _wait),
    "list_folders": Tool(
        "List a folder's subfolders and labs with their owners; without path, the whole visible tree. A folder's "
        "owner comes from its top-level name; a registered lab's owner is its registered account.",
        "labs:read", ListFolders, _list_folders),
    "create_folder": Tool(
        "Create a folder. A relative path is inside the account's own folder; an account limited to its folder "
        "is refused a leading-slash path outside it. A path that is Shared or starts with Shared/ always means "
        "the top-level Shared folder, visible to every user.", "labs:write", CreateFolder, _create_folder,
        False, False),
    "rename_folder": Tool(
        "Rename or move a folder with every lab in it; their nodes must be stopped. path is from the labs root. "
        "A relative new_path is inside the account's own folder; an account limited to its folder is refused a "
        "leading-slash path outside it. A new_path under Shared/ always means the top-level Shared folder, where "
        "every user can see and change the labs.", "labs:write", RenameFolder, _rename_folder, False, False, True),
    "request_folder_deletion": Tool(
        "Ask the signed-in account to review deletion of a folder and everything in it.",
        "labs:write", FolderTarget, _request_folder_deletion, False, False, output=FolderDeleteApproval),
    "get_folder_deletion_approval": Tool("Read the state of a folder deletion approval.", "labs:write",
                                         FolderDeletionTarget, _get_folder_deletion, output=FolderDeleteApproval),
    "delete_folder": Tool("Apply an approved folder deletion.", "labs:write", FolderDeletionTarget,
                          _delete_folder, False, destructive=True, output=FolderDeletionResult),
    "rename_lab": Tool(
        "Change a lab's name and file name in the same folder. Every node must be stopped. filename defaults to "
        "one made from the name.", "labs:write", RenameLab, _rename_lab, False, False, True),
    "share_lab": Tool(
        "Move a stopped lab to Shared/, where every user can see and change it. Its registered owner stays.",
        "labs:write", ShareLab, _share_lab, False, False, True),
    "unshare_lab": Tool(
        "Move a stopped lab out of Shared/. target_folder is from the labs root; left out, the lab goes to its "
        "registered owner's folder.", "labs:write", UnshareLab, _unshare_lab, False, False, True),
    "list_shared_labs": Tool("List the labs under Shared/.", "labs:read", Page, _list_shared_labs),
    "transfer_lab_owner": Tool(
        "Give a stopped lab to another account. It moves into that user's folder, except under Shared/. You can "
        "transfer your own labs outside Shared/; another user's lab, or any lab under Shared/, needs an admin "
        "account and, for a token, the admin scope.",
        "labs:write", TransferLab, _transfer_lab_owner, False, False, True),
    "transfer_folder_owner": Tool(
        "Give a folder and its labs to another account; every node must be stopped. It moves into that user's "
        "folder, except under Shared/. path is from the labs root. You can transfer a folder outside Shared/ "
        "whose labs are all yours; any other, including one under Shared/, needs an admin account and, for a "
        "token, the admin scope.", "labs:write", TransferFolder, _transfer_folder_owner, False, False, True),
}

_OUTPUT_SCHEMAS = {
    tool.output: create_model(tool.output.__name__ + "Envelope", data=(tool.output, ...)).model_json_schema()
    for tool in TOOLS.values() if tool.output is not None
}
_GENERIC_OUTPUT = {"type": "object", "required": ["data"], "properties": {"data": {"type": "object"}}}


def list_tools(principal):
    return [{
        "name": name, "description": tool.description, "inputSchema": tool.input.model_json_schema(),
        "outputSchema": _OUTPUT_SCHEMAS.get(tool.output, _GENERIC_OUTPUT),
        "annotations": {"readOnlyHint": tool.readonly, "destructiveHint": tool.destructive,
                        "idempotentHint": tool.idempotent, "openWorldHint": False},
    } for name, tool in TOOLS.items() if tool.scope in principal.scopes]


def _tool_result(data):
    preview = json.dumps(data, separators=(",", ":"), ensure_ascii=False, allow_nan=False)
    if len(preview.encode()) > 256 * 1024:
        raise ToolError(413, "Result is too large. Request a smaller page.")
    return {"structuredContent": {"data": data}, "content": [{"type": "text", "text": preview}]}


async def call_tool(request, principal, raw_token, name, args):
    tool = TOOLS.get(name)
    try:
        if tool is None or tool.scope not in principal.scopes:
            raise ToolError(403, "Tool unavailable to this credential.")
        arguments = tool.input.model_validate(args)
        return _tool_result(await tool.run(request, principal, raw_token, arguments))
    except ValidationError as exc:
        error = {"code": 422, "message": "Invalid tool arguments.",
                 "fields": [_subset(item, "loc msg type") for item in exc.errors()]}
    except ToolError as exc:
        error = {"code": exc.code, "message": str(exc)}
        if exc.details is not None:
            error["fields"] = exc.details
        if exc.revision is not None:
            error["revision"] = exc.revision
        if exc.outcome is not None:
            error["outcome"] = exc.outcome
        if exc.reason is not None:
            error["reason"] = exc.reason
        if exc.retry_after is not None:
            error["retry_after_seconds"] = exc.retry_after
    except (TypeError, ValueError):
        error = {"code": 422, "message": "Arguments or results contain unsupported JSON values."}
    return {"isError": True, "content": [{"type": "text", "text": json.dumps(error, separators=(",", ":"))}]}


def list_resources(principal):
    resources = []
    if "labs:read" in principal.scopes:
        resources.append({"uri": "nova-ve://catalog/templates", "name": "Template catalog", "mimeType": "application/json"})
    if "admin" in principal.scopes and principal.user.role == "admin":
        resources.append({"uri": "nova-ve://host/capacity", "name": "Controller capacity", "mimeType": "application/json"})
    return resources


def list_resource_templates(principal):
    if "labs:read" not in principal.scopes:
        return []
    templates = [{"uriTemplate": "nova-ve://labs/{path}", "name": "Lab topology",
                  "mimeType": "application/json"}]
    if "console:config" in principal.scopes:
        templates.append({
            "uriTemplate": "nova-ve://console/{lab}/{run_id}/{capture}",
            "name": "Console snippet capture",
            "mimeType": "application/json",
        })
    return templates


async def read_resource(request, principal, raw_token, uri):
    capacity = uri == "nova-ve://host/capacity"
    if ("admin" if capacity else "labs:read") not in principal.scopes:
        raise ToolError(403, "Resource unavailable to this credential.")
    if uri == "nova-ve://catalog/templates":
        data = await _catalog(request, principal, raw_token, Catalog())
    elif capacity:
        data = await _capacity(request, principal, raw_token, Args())
    elif uri.startswith("nova-ve://console/") and "console:config" in principal.scopes:
        try:
            lab, run_id, capture = uri.removeprefix("nova-ve://console/").rsplit("/", 2)
            capture_args = ConsoleCapture(lab=unquote(lab), run_id=run_id, capture=unquote(capture))
        except (ValueError, ValidationError):
            raise ToolError(422, "Invalid console capture resource.") from None
        data = await _console_capture(request, principal, raw_token, capture_args)
    elif uri.startswith("nova-ve://labs/"):
        try:
            target = LabView(lab=unquote(uri.removeprefix("nova-ve://labs/")))
        except ValidationError:
            raise ToolError(422, "Invalid lab resource.") from None
        data = await _lab(request, principal, raw_token, target)
    else:
        raise ToolError(404, "Resource not found.")
    return {"contents": [{"uri": uri, "mimeType": "application/json",
                          "text": _tool_result(data)["content"][0]["text"]}]}


PROMPTS = {
    "build_lab": ("goal", "Plan a topology using installed templates. Validate it and ask the user to review before creating it."),
    "troubleshoot_lab": ("lab", "Identify topology or node-state mismatches from this lab's read-only resources."),
    "lab_walkthrough": ("lab", "Summarize this lab's devices, connections, and current state."),
}


def list_prompts(principal):
    return [{
        "name": name, "description": description,
        "arguments": [{"name": argument, "required": True}],
    } for name, (argument, description) in PROMPTS.items()
        if ("labs:write" if name == "build_lab" else "labs:read") in principal.scopes]


async def get_prompt(principal, name, args):
    if not any(prompt["name"] == name for prompt in list_prompts(principal)):
        raise ToolError(404, "Prompt not available.")
    argument, description = PROMPTS[name]
    value = args.get(argument)
    if not isinstance(value, str) or not 0 < len(value) <= 2000:
        raise ToolError(422, f"Provide a non-empty {argument} argument.")
    if argument == "lab":
        value, _ = await _authorized_lab(principal, value)
    return {"description": description, "messages": [
        {"role": "user", "content": {"type": "text", "text": description + "\n\n" + value}}
    ]}
