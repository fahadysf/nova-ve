"""Scoped MCP operations for nova-ve's authored labs (#438)."""

import asyncio
import hashlib
import hmac
import json
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Literal
from urllib.parse import quote, unquote

import httpx
import psutil
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from app.config import get_settings
from app.request_context import client_ip
from app.routers import labs
from app.routers.lab_build import LabBuild
from app.routers.lab_link_runtime import LinkRuntimeRequest
from app.services.lab_edits import LabEditBatch
from app.services.lab_paths import iter_lab_json_files, read_canonical_lab
from app.services.lab_service import _labs_dir, _normalize_relative_lab_path
from app.services.node_runtime_service import NodeRuntimeService
from app.services.ws_hub import ws_hub


class ToolError(ValueError):
    def __init__(self, code: int, message: str, details=None, revision=None, outcome=None):
        super().__init__(message)
        self.code = code
        self.details = details
        self.revision = revision
        self.outcome = outcome


class Args(BaseModel):
    model_config = ConfigDict(extra="forbid")


class Page(Args):
    offset: int = Field(0, ge=0)
    limit: int = Field(30, ge=1, le=100)


class LabTarget(Args):
    lab: str = Field(min_length=1, max_length=255)


class LabView(Page, LabTarget):
    detail: Literal["summary", "full"] = "summary"


class LabEvents(LabTarget):
    since: int = Field(0, ge=0)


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


class Layout(LabTarget):
    expected_revision: int = Field(ge=0)
    nodes: list[Position] = Field(default_factory=list, max_length=200)
    networks: list[Position] = Field(default_factory=list, max_length=200)


class MoveLab(LabTarget):
    target_folder: str = Field(min_length=1, max_length=255)


class LabInstructions(LabTarget):
    description: str | None = Field(default=None, max_length=2000)
    body: str | None = Field(default=None, max_length=10000)


class AddNode(LabTarget):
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


class Connect(LabTarget):
    from_: WireNode = Field(alias="from")
    to: WireNode | WireNetwork
    idempotency_key: str = Field(min_length=1, max_length=128, pattern=r"^[!-~]+$")


class Rename(LabTarget):
    node_id: int = Field(ge=1)
    name: str = Field(min_length=1, max_length=255)


class NodeTarget(LabTarget):
    node_id: int = Field(ge=1)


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


class NodeLogs(NodeTarget):
    lines: int = Field(80, ge=1, le=200)


class ConsoleRunTarget(LabTarget):
    run_id: str = Field(min_length=1, max_length=128, pattern=r"^[A-Za-z0-9_-]+$")


class ConsoleCapture(ConsoleRunTarget):
    capture: str = Field(min_length=1, max_length=128, pattern=r"^[A-Za-z0-9][A-Za-z0-9_.-]*$")


class Lifecycle(LabTarget):
    node_ids: list[int] | None = Field(None, min_length=1, max_length=200)
    timeout: int = Field(0, ge=0, le=90)


class LinkTarget(LabTarget):
    link_id: str = Field(min_length=1, max_length=128, pattern=r"^[A-Za-z0-9_-]+$")


class LinkControl(LinkTarget):
    settings: LinkRuntimeRequest


class WipeDraft(LabTarget):
    node_ids: list[int] = Field(min_length=1, max_length=200)


class WipeTarget(LabTarget):
    approval_id: str = Field(min_length=20, max_length=80, pattern=r"^[A-Za-z0-9_-]+$")


class WaitNode(NodeTarget):
    state: Literal["running", "stopped"]
    timeout_seconds: int = Field(15, ge=1, le=60)


def _filename(principal, target: str) -> str:
    try:
        canonical = _normalize_relative_lab_path(
            labs._scoped_lab_path(principal.user, target, treat_as_absolute=True)
        )
    except (PermissionError, ValueError):
        raise ToolError(403, "Lab access denied.") from None
    if not principal.permits_lab(canonical):
        raise ToolError(403, "Lab access denied.")
    return canonical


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


async def _list_labs(request, principal, credential, args):
    def entries():
        if principal.lab_prefix and principal.lab_prefix.endswith(".json"):
            name = _filename(principal, principal.lab_prefix)
            try:
                data = _snapshot(name)
            except ToolError as exc:
                if exc.code == 404:
                    return []
                raise
            return [{"path": "/" + name, "name": (data.get("meta") or {}).get("name", name)}]
        root = _labs_dir()
        home = labs._user_root(principal.user)
        folders = (home, "Shared") if home else ("",)
        result = {}
        for folder in folders:
            scan = root / folder
            if scan.resolve() != scan:
                continue
            for entry in iter_lab_json_files(scan):
                if entry.is_symlink() or not entry.is_file() or entry.name.endswith(".v1.bak.json"):
                    continue
                try:
                    name = _filename(principal, entry.relative_to(root).as_posix())
                except ToolError:
                    continue
                result[name] = {"path": "/" + name, "name": entry.stem}
        return [result[name] for name in sorted(result)]

    items, next_offset = _page(await asyncio.to_thread(entries), args.offset, args.limit)
    return {"labs": items, "next_offset": next_offset}


async def _lab(request, principal, credential, args):
    filename = _filename(principal, args.lab)
    data = await asyncio.to_thread(_snapshot, filename)
    enriched = await asyncio.to_thread(NodeRuntimeService().enrich_nodes, data)
    fields = "id name type template status runtime_state"
    if args.detail == "full":
        fields += " image cpu ram ethernet left top"
    nodes = [_subset(node, fields) for node in enriched.values()]
    network_fields = "id name type implicit"
    link_fields = "id from to"
    if args.detail == "full":
        network_fields += " left top"
        link_fields += " label style_override metrics"
    networks = [_subset(network, network_fields) for network in data["networks"].values()]
    links = [_subset(link, link_fields) for link in data["links"]]
    nodes, next_nodes = _page(nodes, args.offset, args.limit)
    networks, next_networks = _page(networks, args.offset, args.limit)
    links, next_links = _page(links, args.offset, args.limit)
    return {
        "lab": filename, "lab_id": data.get("id"), "revision": (data.get("meta") or {}).get("revision", 0),
        "nodes": nodes, "networks": networks, "links": links,
        "next_offset": next((n for n in (next_nodes, next_networks, next_links) if n is not None), None),
    }


async def _catalog(request, principal, credential, args):
    snapshot, pending = await labs.node_catalog_service.get_with_pending(labs._node_catalog_cache_key())
    entries = [
        {
            **_subset(t, "key type name"),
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


async def _rest(request, credential, method, path, *, body=None, headers=None, params=None):
    transport = httpx.ASGITransport(
        app=request.app, raise_app_exceptions=False, client=(client_ip() or "127.0.0.1", 0),
    )
    extra = {"Authorization": f"Bearer {credential}", **(headers or {})}
    async with httpx.AsyncClient(transport=transport, base_url="http://nova-ve.internal") as client:
        response = await client.request(method, path, json=body, headers=extra, params=params)
    try:
        payload = response.json()
    except ValueError:
        raise ToolError(response.status_code, "The nova-ve operation failed.") from None
    code = max(response.status_code, payload.get("code", response.status_code))
    if code >= 400:
        detail = payload.get("detail")
        message = payload.get("message")
        if isinstance(detail, dict):
            message = detail.get("message", message)
        if isinstance(detail, list):
            detail = [_subset(item, "loc msg type") for item in detail if isinstance(item, dict)]
        else:
            detail = None
        data = payload.get("data")
        outcome = data if isinstance(data, dict) and "results" in data and "operation" in data else None
        raise ToolError(
            code, message or "The nova-ve operation failed.", detail,
            revision=payload.get("revision"), outcome=outcome,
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


async def _layout(request, principal, credential, args):
    lab = quote(_filename(principal, args.lab))
    payload = await _rest(
        request, credential, "PUT", f"/api/labs/{lab}/layout",
        body=args.model_dump(include={"nodes", "networks"}),
        headers={"If-Match": str(args.expected_revision)},
    )
    return _subset(payload, "revision message")


async def _move_lab(request, principal, credential, args):
    lab = quote(_filename(principal, args.lab))
    result = await _rest(
        request, credential, "POST", f"/api/labs/_/{lab}/move", body={"target_folder": args.target_folder},
    )
    return result["data"]


async def _instructions(request, principal, credential, args):
    lab = quote(_filename(principal, args.lab))
    body = args.model_dump(include={"description", "body"}, exclude_none=True)
    if not body:
        raise ToolError(422, "Provide a description or lab instructions to update.")
    result = await _rest(request, credential, "PUT", f"/api/labs/{lab}/meta", body=body)
    return _subset(result, "revision message")


async def _add_node(request, principal, credential, args):
    lab = quote(_filename(principal, args.lab))
    result = await _rest(
        request, credential, "POST", f"/api/labs/{lab}/nodes/from-template",
        body=args.model_dump(exclude={"lab"}),
    )
    node = result.get("data")
    safe_node = _subset(node, "id name type template image left top") if isinstance(node, dict) else {}
    return {**_subset(result, "revision message"), "node": safe_node}


async def _connect(request, principal, credential, args):
    lab = quote(_filename(principal, args.lab))
    result = await _rest(
        request, credential, "POST", f"/api/labs/{lab}/links",
        body=args.model_dump(by_alias=True, include={"from_", "to"}),
        headers={"Idempotency-Key": args.idempotency_key},
    )
    return {**_subset(result, "revision replayed message"),
            "link": _subset(result.get("link", {}), "id from to")}


async def _rename(request, principal, credential, args):
    lab = quote(_filename(principal, args.lab))
    result = await _rest(
        request, credential, "PUT", f"/api/labs/{lab}/nodes/{args.node_id}", body={"name": args.name}
    )
    return _subset(result, "revision message")


async def _interfaces(request, principal, credential, args):
    lab = quote(_filename(principal, args.lab))
    result = await _rest(request, credential, "GET", f"/api/labs/{lab}/nodes/{args.node_id}/interfaces/v2")
    data = result["data"]
    if isinstance(data, list):
        data = [_subset(interface, "index id name network_id port_position planned_mac") for interface in data]
    return {"interfaces": data}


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


async def _node_logs(request, principal, credential, args):
    lab = quote(_filename(principal, args.lab))
    result = await _rest(
        request, credential, "GET", f"/api/labs/{lab}/nodes/{args.node_id}/logs",
        params={"tail": args.lines, "follow": "false"},
    )
    raw = result["data"]["logs"].encode()
    return {"logs": raw[-32768:].decode(errors="replace"), "truncated": len(raw) > 32768}


async def _console_run(request, principal, credential, args):
    lab = quote(_filename(principal, args.lab))
    result = await _rest(request, credential, "GET", f"/api/labs/{lab}/snippets/runs/{args.run_id}")
    return result["data"]


async def _cancel_console_run(request, principal, credential, args):
    lab = quote(_filename(principal, args.lab))
    result = await _rest(request, credential, "POST", f"/api/labs/{lab}/snippets/runs/{args.run_id}/cancel")
    return result["data"]


async def _console_capture(request, principal, credential, args):
    lab = quote(_filename(principal, args.lab))
    result = await _rest(
        request, credential, "GET",
        f"/api/labs/{lab}/snippets/runs/{args.run_id}/files/{quote(args.capture, safe='')}/content",
    )
    resource = "/".join((quote(args.lab, safe=""), args.run_id, quote(args.capture, safe="")))
    return {**_subset(result["data"], "name text truncated"), "uri": "nova-ve://console/" + resource}


async def _events(request, principal, credential, args):
    lab = _filename(principal, args.lab)
    data = await asyncio.to_thread(_snapshot, lab)
    events, gap = ws_hub.replay_since(lab, args.since, identity=data.get("id"))
    return {"events": [{"seq": e.seq, "type": e.type} for e in events],
            "head": ws_hub.head_seq(lab), "snapshot_required": gap}


async def _lifecycle(request, principal, credential, args, operation):
    lab = quote(_filename(principal, args.lab))
    result = await _rest(
        request, credential, "POST", f"/api/labs/{lab}/nodes/{operation}",
        body=args.model_dump(include={"node_ids"}, exclude_none=True),
        params={"timeout": args.timeout},
    )
    return result["data"]


async def _start(request, principal, credential, args):
    return await _lifecycle(request, principal, credential, args, "start")


async def _stop(request, principal, credential, args):
    return await _lifecycle(request, principal, credential, args, "stop")


async def _disconnect_link(request, principal, credential, args):
    lab = quote(_filename(principal, args.lab))
    result = await _rest(request, credential, "DELETE", f"/api/labs/{lab}/links/{args.link_id}")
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
        body={"node_ids": args.node_ids},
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


@dataclass(frozen=True)
class Tool:
    description: str
    scope: str
    input: type[BaseModel]
    run: Callable
    readonly: bool = True
    idempotent: bool = True
    destructive: bool = False


TOOLS = {
    "whoami": Tool("Show the token's current identity, grants and account quotas.", "labs:read", Args, _identity),
    "host_capacity": Tool("Read the controller's CPU and memory capacity.", "admin", Args, _capacity),
    "list_labs": Tool("List labs visible to this token.", "labs:read", Page, _list_labs),
    "get_lab": Tool("Read a topology summary and observed node status.", "labs:read", LabView, _lab),
    "list_templates": Tool("List template/image combinations for authoring.", "labs:read", Catalog, _catalog),
    "get_node_interfaces": Tool("Read interface indexes and names for one node.", "labs:read", NodeTarget, _interfaces),
    "get_headless_console": Tool("List approved template console operations and local eligibility.", "console:config", NodeTarget, _headless_capabilities),
    "export_running_config": Tool("Export running configuration using the packaged read-only snippet.", "console:config", HeadlessExport, _export_running_config, idempotent=False),
    "run_readonly_snippet": Tool("Run a supported, read-only template snippet.", "console:config", HeadlessRun, _run_readonly_snippet, idempotent=False),
    "request_console_config": Tool("Request signed-in review of a versioned configuration snippet.", "console:config", HeadlessSnippet, _request_console_config, False, False),
    "get_console_approval": Tool("Read the state of a configuration approval.", "console:config", ConsoleApprovalTarget, _get_console_approval),
    "apply_console_config": Tool("Apply the exact approved node and snippet parameters.", "console:config", ConsoleWrite, _apply_console_config, False, destructive=True),
    "get_node_logs": Tool("Read bounded runtime log output for one node.", "console:config", NodeLogs, _node_logs),
    "get_console_run": Tool("Read the status, outcomes and capture names of an authorized snippet run.", "console:config", ConsoleRunTarget, _console_run),
    "cancel_console_run": Tool("Cancel a running console snippet and read its recorded state.", "console:config", ConsoleRunTarget, _cancel_console_run, False),
    "read_console_capture": Tool("Read a previously published console snippet capture.", "console:config", ConsoleCapture, _console_capture),
    "get_lab_events": Tool("Read event cursors for an explicitly selected lab.", "labs:read", LabEvents, _events),
    "validate_lab_build": Tool("Validate a complete new-lab design without saving.", "labs:write", ValidateBuild, _build),
    "build_lab": Tool("Save a reviewed new-lab design with its nodes stopped.", "labs:write", ApplyBuild, _build, False),
    "validate_lab_edit": Tool("Preview a batch against the lab's current identity and revision.", "labs:write", ReviewEdit, _edit),
    "apply_lab_edit": Tool("Apply one validated topology edit batch at its reviewed revision.", "labs:write", ApplyEdit, _edit, False, destructive=True),
    "set_lab_layout": Tool("Save node and network positions at an expected revision.", "labs:write", Layout, _layout, False, destructive=True),
    "move_lab": Tool("Move an authorized lab to another visible folder.", "labs:write", MoveLab, _move_lab, False, False, True),
    "set_lab_instructions": Tool("Update a lab's description or exercise instructions.", "labs:write", LabInstructions, _instructions, False),
    "add_node": Tool("Place one template node in an existing lab.", "labs:write", AddNode, _add_node, False, False),
    "disconnect": Tool("Disconnect a link in the selected lab.", "labs:write", LinkTarget, _disconnect_link, False, destructive=True),
    "connect": Tool("Connect one interface to another interface or an existing network.", "labs:write", Connect, _connect, False),
    "rename_node": Tool("Change one node's display name.", "labs:write", Rename, _rename, False, destructive=True),
    "start_nodes": Tool("Start selected nodes, or all nodes in the named lab.", "nodes:run", Lifecycle, _start, False),
    "stop_nodes": Tool("Stop selected nodes, or all nodes in the named lab.", "nodes:run", Lifecycle, _stop, False, destructive=True),
    "get_link_runtime": Tool("Read the link's supported controls, saved intent and observed settings.", "labs:read", LinkTarget, _read_link_runtime),
    "set_link_runtime": Tool("Preflight or apply carrier and impairment at an expected revision.", "nodes:run", LinkControl, _set_link_runtime, False, destructive=True),
    "request_node_wipe": Tool("Request a human review of an exact set of nodes before wiping them.", "nodes:run", WipeDraft, _request_wipe, False, False),
    "get_wipe_approval": Tool("Read the status or result of a wipe approval.", "nodes:run", WipeTarget, _check_wipe),
    "wipe_nodes": Tool("Apply a wipe approved by the signed-in account.", "nodes:run", WipeTarget, _apply_wipe, False, destructive=True),
    "wait_for_node": Tool("Wait for an observed running or stopped state.", "nodes:run", WaitNode, _wait),
}


def list_tools(principal):
    return [{
        "name": name, "description": tool.description, "inputSchema": tool.input.model_json_schema(),
        "outputSchema": {"type": "object", "required": ["data"], "properties": {"data": {"type": "object"}}},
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
    except (TypeError, ValueError):
        error = {"code": 422, "message": "Arguments or results contain unsupported JSON values."}
    return {"isError": True, "content": [{"type": "text", "text": json.dumps(error, separators=(",", ":"))}]}


def list_resources(principal):
    if "labs:read" not in principal.scopes:
        return []
    resources = [{"uri": "nova-ve://catalog/templates", "name": "Template catalog", "mimeType": "application/json"}]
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
    if "labs:read" not in principal.scopes:
        raise ToolError(403, "Resource unavailable to this credential.")
    if uri == "nova-ve://catalog/templates":
        data = await _catalog(request, principal, raw_token, Catalog())
    elif uri == "nova-ve://host/capacity" and "admin" in principal.scopes:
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


def get_prompt(principal, name, args):
    if not any(prompt["name"] == name for prompt in list_prompts(principal)):
        raise ToolError(404, "Prompt not available.")
    argument, description = PROMPTS[name]
    value = args.get(argument)
    if not isinstance(value, str) or not 0 < len(value) <= 2000:
        raise ToolError(422, f"Provide a non-empty {argument} argument.")
    if argument == "lab":
        value = _filename(principal, value)
    return {"description": description, "messages": [
        {"role": "user", "content": {"type": "text", "text": description + "\n\n" + value}}
    ]}
