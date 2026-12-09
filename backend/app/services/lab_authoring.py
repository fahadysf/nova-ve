"""Deterministic whole-lab cloning and the facts a lab deletion is approved on (#438).

**Cloning** copies only what an author wrote. Every record is rebuilt from an
allow-list, so runtime state, replay receipts, the revision, id marks and
anything this module does not know about stay behind. The copy gets a new lab
id, node identities and MAC addresses derived from it, and keeps the node,
network and link ids, so the same source always produces the same design.
Networks are re-created through the canonical network validator, which means a
design that could not be created next to its source (an owned DHCP or NAT
subnet, for example) is refused instead of silently changed.

The source is read once, under its file lock, and published with the same
durable intent that backs ``POST /api/labs/build``, so a retry with the same
idempotency key answers with the first result.

**Deletion** itself stays in the labs router. :func:`deletion_facts` states what
a person is asked to approve, including a fingerprint of the authored design
that is compared again under the lock that deletes the lab.
"""

from __future__ import annotations

import asyncio
import copy
import hashlib
import json
import os
import re
import uuid
from collections.abc import Awaitable, Callable
from functools import partial
from typing import Any

from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy.ext.asyncio import AsyncSession

from app.schemas.lab import LabMetaUpdate
from app.services.host_net import HostNetError
from app.services.lab_build_store import persist_lab_build
from app.services.lab_paths import iter_lab_json_files, lab_identity, read_canonical_lab
from app.services.lab_service import (
    LEGACY_SCHEMA_ERROR,
    LabIdExhaustedError,
    LabService,
    _empty_lab_json,
    _labs_dir,
    _lab_file_path,
    _validate_lab_membership_path,
)
from app.services.link_service import _build_implicit_network
from app.services.network_service import NetworkServiceError, prepare_network_record
from app.services.shared_network_service import is_member

_META_FIELDS = (*LabMetaUpdate.model_fields, "sat", "viewport_authored")
_COLLECTIONS = ("textobjects", "lineobjects", "pictures", "tasks", "configsets")
_NODE_FIELDS = (
    "id", "name", "type", "template", "image", "console", "second_console", "delay", "cpu", "ram",
    "ethernet", "cpulimit", "left", "top", "icon", "width", "config", "config_list", "sat",
    "computed_sat", "interface_naming_scheme", "machine_override", "placement_host_id",
)
_INTERFACE_FIELDS = ("index", "name", "port_position")
_NETWORK_VISUALS = (
    "icon", "width", "style", "linkstyle", "color", "label", "visibility", "smart",
)
_LINK_FIELDS = ("id", "style_override", "endpoint_positions", "label", "color", "width", "metrics")
# Names under ``extras`` (including docker environment variables) whose values
# are secrets or session material. A copy never carries them.
_SECRET_NAME = re.compile(
    r"passw|passphrase|(?:^|[_-])(?:pass|pwd|auth|key)(?:$|[_-])|secret|token|credential|"
    r"api[_-]?key|private[_-]?key|cookie|session",
    re.IGNORECASE,
)


class AuthoringError(Exception):
    """A refusal with a stable reason. Raising it means nothing was written."""

    def __init__(self, status: int, reason: str, message: str, **data: Any) -> None:
        super().__init__(message)
        self.status = status
        self.reason = reason
        self.message = message
        self.data = data


class CloneRequest(BaseModel):
    """Both paths are explicit, canonical, LABS_DIR-relative lab files."""

    model_config = ConfigDict(extra="forbid")

    source: str = Field(min_length=1, max_length=255)
    destination: str = Field(min_length=1, max_length=255)
    name: str | None = Field(default=None, min_length=1, max_length=255, pattern=r"^[^\x00-\x1f\x7f]+$")
    expected_revision: int | None = Field(default=None, ge=0)
    expected_lab_id: str | None = Field(default=None, min_length=1, max_length=255)


def canonical_lab_file(path: str) -> str:
    """``path`` as a canonical lab filename with no leading slash, or a refusal.

    A single leading slash is accepted because lab responses report paths that
    way. Anything that would need normalising (``..``, ``.``, doubled or back
    slashes, a symlink) is refused rather than rewritten.
    """
    candidate = path[1:] if path.startswith("/") else path
    parts = candidate.split("/")
    try:
        if (
            not candidate.endswith(".json") or "\\" in candidate
            or any(part in ("", ".", "..") or part != part.strip() for part in parts)
            or any(ord(char) < 32 or ord(char) == 127 for char in candidate)
        ):
            raise ValueError
        # labs.filename is VARCHAR(255); the adjacent lock adds five bytes
        # to the last filesystem component.
        if len(candidate) > 255 or any(len(os.fsencode(part)) > 255 for part in (candidate + ".lock").split("/")):
            raise ValueError
        _validate_lab_membership_path(candidate)
        if _lab_file_path(candidate) != _labs_dir() / candidate:
            raise ValueError
    except (ValueError, PermissionError, OSError, RuntimeError) as exc:
        raise AuthoringError(
            422, "invalid_path", f"Give a canonical lab file path ending in .json: {path[:255]!r} is not one.",
        ) from exc
    return candidate


def read_source(filename: str) -> dict:
    """The lab at ``filename`` with the lab routers' own schema refusals."""
    try:
        return LabService.read_lab_json_static(filename)
    except (FileNotFoundError, NotADirectoryError, IsADirectoryError) as exc:
        raise AuthoringError(404, "lab_not_found", "Lab does not exist (60038).") from exc
    except ValueError as exc:
        if str(exc).startswith(LEGACY_SCHEMA_ERROR):
            raise AuthoringError(422, "unsupported_schema", LEGACY_SCHEMA_ERROR) from exc
        raise AuthoringError(422, "unreadable_lab", "The lab file could not be read.") from exc
    except (KeyError, TypeError, AttributeError) as exc:
        raise AuthoringError(422, "unreadable_lab", "The lab file could not be read.") from exc


def lab_revision(data: dict) -> int:
    try:
        return int((data.get("meta") or {}).get("revision") or 0)
    except (TypeError, ValueError, AttributeError):
        return 0


def _pick(record: dict, fields: tuple[str, ...]) -> dict:
    return {field: copy.deepcopy(record[field]) for field in fields if field in record}


def _scrub(value: Any, where: str, stripped: list[str]) -> Any:
    """``value`` without any entry whose name says it holds a secret."""
    if isinstance(value, dict):
        # Docker environment entries name their variable in a field.
        result = {}
        for key, item in value.items():
            if _SECRET_NAME.search(str(key)):
                stripped.append(f"{where}.{key}")
                continue
            result[key] = _scrub(item, f"{where}.{key}", stripped)
        return result
    if isinstance(value, list):
        result = []
        for index, item in enumerate(value):
            name = None
            if isinstance(item, dict):
                name = item.get("key", item.get("name"))
            elif isinstance(item, str) and "=" in item:
                name = item.partition("=")[0]
            if isinstance(name, str) and _SECRET_NAME.search(name):
                stripped.append(f"{where}.{name}")
                continue
            if isinstance(item, dict) and "key" in item:
                # The variable's own ``key`` field is its name, not a secret.
                result.append({"key": item["key"], **_scrub(
                    {k: v for k, v in item.items() if k != "key"}, f"{where}[{index}]", stripped)})
                continue
            result.append(_scrub(item, f"{where}[{index}]", stripped))
        return result
    return copy.deepcopy(value)


def _clone_node(node: dict, node_id: int, lab_id: str, stripped: list[str]) -> dict:
    from app.routers import labs

    result = _pick(node, _NODE_FIELDS)
    result["id"] = node_id
    result["status"] = 0
    extras = node.get("extras")
    result["extras"] = _scrub(extras if isinstance(extras, dict) else {}, f"nodes.{node_id}.extras", stripped)

    identity = str(uuid.uuid5(uuid.UUID(lab_id), f"node:{node_id}"))
    mac = labs._first_mac_for_node(lab_id, node_id)
    for field, fresh in (("uuid", identity), ("firstmac", mac)):
        if node.get(field) or node.get("type") == "qemu":
            result[field] = fresh
        elif field in node:
            result[field] = None
        if result["extras"].get(field):
            result["extras"][field] = fresh
        elif node.get("type") == "qemu":
            result["extras"][field] = fresh
    # Siblings that must share a host keep sharing one, in a group of their own.
    if node.get("placement_group"):
        result["placement_group"] = str(uuid.uuid5(uuid.UUID(lab_id), f"group:{node['placement_group']}"))

    interfaces = []
    for index, interface in enumerate(node.get("interfaces") or []):
        copied = _pick(interface, _INTERFACE_FIELDS)
        copied.setdefault("index", index)
        if interface.get("planned_mac"):
            stripped.append(f"nodes.{node_id}.interfaces.{index}.planned_mac")
        copied["planned_mac"] = None
        interfaces.append(copied)
    result["interfaces"] = interfaces
    return result


def _clone_network(
    network: dict, network_id: int, data: dict, *, user: Any, allow_external: bool, stripped: list[str],
) -> dict:
    from app.routers import labs

    if network.get("implicit") is True:
        record = _build_implicit_network(network_id)
        record.update(_pick(network, (*_NETWORK_VISUALS, "name", "left", "top")))
        return record
    kind = str(network.get("type") or "linux_bridge")
    if not allow_external and (kind == "bridge_cloud" or kind.startswith("pnet") or is_member(network)):
        raise AuthoringError(
            403, "external_network_denied",
            f"This credential cannot attach external networks (network {network_id}).", network_id=network_id,
        )
    config = network.get("config")
    request = {
        "name": str(network.get("name") or "").strip() or f"Network {network_id}",
        "type": kind,
        "left": network.get("left") or 0,
        "top": network.get("top") or 0,
        "config": copy.deepcopy(config) if isinstance(config, dict) else {},
    }
    # Allocation takes the id after the mark, so the copy keeps the source's.
    data["meta"]["last_network_id"] = network_id - 1
    try:
        record, _ = prepare_network_record(
            data["id"], data, request,
            allow_unshared_clouds=getattr(user, "role", "admin") == "admin",
            can_open=partial(labs._can_open_lab, user),
        )
    except NetworkServiceError as exc:
        if exc.code >= 500:
            raise HostNetError("Network inventory unavailable during cloning") from exc
        raise AuthoringError(
            409, "network_conflict",
            f"Network {network_id} ({request['name']!r}) cannot exist beside its source: {exc.message}",
            network_id=network_id,
        ) from exc
    except LabIdExhaustedError as exc:
        raise AuthoringError(409, "ids_exhausted", exc.message) from exc
    except ValueError as exc:
        raise AuthoringError(422, "unreadable_lab", f"Network {network_id} is not valid: {exc}") from exc
    record.update(_pick(network, _NETWORK_VISUALS))
    if network.get("shared") is True:
        # Offering a network to other labs is a decision about this lab, not its design.
        stripped.append(f"networks.{network_id}.shared")
    return record


def _records(source: dict, kind: str) -> list[tuple[int, dict]]:
    records = source.get(kind) or {}
    if not isinstance(records, dict):
        raise AuthoringError(422, "unreadable_lab", f"The lab's {kind} could not be read.")
    result = []
    for key, record in records.items():
        if not isinstance(record, dict) or not str(key).isdecimal() or int(key) < 1:
            raise AuthoringError(422, "unreadable_lab", f"The lab has an invalid entry under {kind}.")
        result.append((int(key), record))
    return sorted(result, key=lambda item: item[0])


def build_clone(
    source: dict, *, lab_id: str, name: str, user: Any, allow_external: bool,
) -> tuple[dict, list[str]]:
    """A new, stopped lab document with ``source``'s authored design.

    Returns the document and the dotted names of what was deliberately left out.
    Nothing is written.
    """
    stripped: list[str] = []
    source_meta = source.get("meta") if isinstance(source.get("meta"), dict) else {}
    meta = _pick(source_meta, _META_FIELDS)
    meta["name"] = name
    data = _empty_lab_json(lab_id, meta)
    for field in ("viewport", "defaults", *_COLLECTIONS):
        if field in source:
            data[field] = copy.deepcopy(source[field])

    for node_id, node in _records(source, "nodes"):
        if any(not isinstance(item, dict) for item in node.get("interfaces") or []):
            raise AuthoringError(422, "unreadable_lab", f"Node {node_id} has an invalid interface.")
        data["nodes"][str(node_id)] = _clone_node(node, node_id, lab_id, stripped)

    for network_id, network in _records(source, "networks"):
        data["networks"][str(network_id)] = _clone_network(
            network, network_id, data, user=user, allow_external=allow_external, stripped=stripped,
        )
    # The marks only served allocation above; the copy has no id history.
    data["meta"].pop("last_network_id", None)

    for index, link in enumerate(source.get("links") or []):
        if not isinstance(link, dict):
            raise AuthoringError(422, "unreadable_lab", f"Link {index} could not be read.")
        copied = _pick(link, _LINK_FIELDS)
        for side in ("from", "to"):
            endpoint = link.get(side)
            if isinstance(endpoint, dict) and str(endpoint.get("node_id")) in data["nodes"]:
                copied[side] = _pick(endpoint, ("node_id", "interface_index"))
            elif isinstance(endpoint, dict) and str(endpoint.get("network_id")) in data["networks"]:
                copied[side] = _pick(endpoint, ("network_id",))
            else:
                raise AuthoringError(
                    422, "unreadable_lab", f"Link {link.get('id', index)} points at something the lab lacks.",
                )
        if link.get("control"):
            stripped.append(f"links.{link.get('id', index)}.control")
        data["links"].append(copied)
    return data, stripped


def _assemble(
    request: CloneRequest, source_path: str, user: Any, allow_external: bool,
    authorized_lab_id: str | None,
) -> tuple[dict, dict]:
    """Build a copy while the caller holds the source and destination locks."""
    source = read_source(source_path)

    source_id = str(source.get("id") or "").strip()
    if authorized_lab_id is not None and source_id != authorized_lab_id:
        raise AuthoringError(403, "access_denied", "Access denied.")
    revision = lab_revision(source)
    if request.expected_lab_id is not None and request.expected_lab_id != source_id:
        raise AuthoringError(409, "lab_identity_changed", "A different lab now occupies the source path.")
    if request.expected_revision is not None and request.expected_revision != revision:
        raise AuthoringError(
            412, "stale_revision", "The source lab changed; read it again (stale revision).", revision=revision,
        )
    source_meta = source.get("meta") if isinstance(source.get("meta"), dict) else {}
    name = request.name or f"{str(source_meta.get('name') or 'Lab')[:248]} (copy)"
    data, stripped = build_clone(
        source, lab_id=str(uuid.uuid4()), name=name, user=user, allow_external=allow_external,
    )
    try:
        resources = {
            "cpu": sum(int(node.get("cpu") or 0) for node in data["nodes"].values()),
            "ram_mb": sum(int(node.get("ram") or 0) for node in data["nodes"].values()),
        }
    except (TypeError, ValueError) as exc:
        raise AuthoringError(422, "unreadable_lab", "A node's cpu or ram is not a number.") from exc
    return data, {
        "name": name,
        "source": {"path": "/" + source_path, "lab_id": source_id, "revision": revision},
        "summary": {kind: len(data[kind]) for kind in ("nodes", "networks", "links")},
        "resources": resources,
        "stripped": stripped,
    }


async def clone_lab(
    db: AsyncSession, request: CloneRequest, *, user: Any, source_path: str, destination_path: str,
    allow_external: bool, idempotency_key: str | None,
    preflight: Callable[[dict], Awaitable[None]] | None = None,
) -> tuple[dict, bool]:
    """Publish a copy of ``source_path`` at ``destination_path``; ``(result, replayed)``.

    The caller has authorized the destination and any credential's path grant.
    The source's owner is checked before reading it. A bound replay returns
    the saved response without reading the source again.
    """
    if source_path == destination_path:
        raise AuthoringError(422, "invalid_path", "The destination must differ from the source.")
    path = _lab_file_path(destination_path)
    if path.is_dir() or any(parent.exists() and not parent.is_dir()
                            for parent in path.parents if parent.is_relative_to(_labs_dir())):
        raise AuthoringError(409, "destination_conflict", "The destination is not a usable lab file path.")
    digest = hashlib.sha256(json.dumps({
        "operation": "clone", "source": source_path, "destination": destination_path,
        "name": request.name, "expected_revision": request.expected_revision,
        "expected_lab_id": request.expected_lab_id,
    }, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
    authorized_lab_id: str | None = None

    async def authorize_source() -> None:
        from app.routers import labs

        nonlocal authorized_lab_id
        try:
            _, authorized_lab_id = await labs._authorize_lab(user, source_path, db)
        except labs.LabAccessDenied as exc:
            raise AuthoringError(403, "access_denied", "Access denied.") from exc
        if not authorized_lab_id and not labs.can_access_lab(user, source_path, None):
            raise AuthoringError(403, "access_denied", "Access denied.")

    def assemble() -> tuple[dict, dict]:
        return _assemble(request, source_path, user, allow_external, authorized_lab_id)

    try:
        return await persist_lab_build(
            db, owner=user.username, filename=destination_path, request_digest=digest,
            idempotency_key=idempotency_key,
            assemble=assemble, preflight=preflight,
            authorize_source=authorize_source, source_filename=source_path,
        )
    except (FileExistsError, NotADirectoryError, IsADirectoryError) as exc:
        raise AuthoringError(
            409, "destination_conflict",
            "A lab already exists at the destination, or the idempotency key was used for a different request.",
        ) from exc


# ---- deletion -----------------------------------------------------------------


def design_fingerprint(data: dict) -> str:
    """A digest of the authored design. Runtime bookkeeping does not change it."""

    def authored(record: Any) -> Any:
        if not isinstance(record, dict):
            return record
        result = {
            k: v for k, v in record.items() if k not in ("runtime", "status", "count", "assigned_host_id")
        }
        if isinstance(result.get("interfaces"), list):
            result["interfaces"] = [
                {k: v for k, v in item.items() if k not in ("runtime", "network_id", "planned_mac")}
                if isinstance(item, dict) else item for item in result["interfaces"]
            ]
        return result

    design: dict[str, Any] = {"id": data.get("id")}
    for kind in ("nodes", "networks"):
        records = data.get(kind)
        design[kind] = {str(k): authored(v) for k, v in records.items()} if isinstance(records, dict) else records
    links = data.get("links")
    design["links"] = [authored(link) for link in links] if isinstance(links, list) else links
    for field in _COLLECTIONS:
        design[field] = data.get(field)
    encoded = json.dumps(design, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(encoded.encode()).hexdigest()


def _paths_with_identity(lab_id: str) -> list[str]:
    root = _labs_dir()
    return sorted(
        path.relative_to(root).as_posix() for path in iter_lab_json_files(root)
        if lab_identity(read_canonical_lab(root, path)) == lab_id
    )


async def require_unique_identity(path: str, lab_id: str) -> None:
    """Deletion removes runtime and disks by lab id, so the id must name one file."""
    others = [item for item in await asyncio.to_thread(_paths_with_identity, lab_id) if item != path]
    if others:
        raise AuthoringError(
            409, "lab_identity_ambiguous",
            "Another lab file has the same lab id, so deleting this one could destroy its runtime and disks.",
        )


def deletion_effects(path: str, *, nodes: int, networks: int, links: int, registered: bool) -> list[str]:
    """What the person reads before deciding. Keep it exact."""
    effects = [
        f"Permanently deletes the lab file /{path} and its design: {nodes} node(s), "
        f"{networks} network(s) and {links} link(s).",
        "Stops every running node of this lab and deletes every node work directory, "
        "including disk overlays and saved runtime state.",
        "Removes the host networking this lab owns (bridges, DHCP and NAT state). Host-owned "
        "Bridge-Clouds and networks joined from other labs are left in place.",
    ]
    if registered:
        effects.append("Removes the lab's registration, including its owner and stored creation receipts.")
    effects += [
        "Keeps installed images, templates and saved console recordings.",
        "Cannot be undone. A failure partway through can leave nodes stopped while the lab remains.",
    ]
    return effects
