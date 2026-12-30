"""Revision-bound atomic edits to a lab that already exists (#438).

One request carries a bounded batch of authored changes. :func:`validate_edit`
drafts the batch against a single snapshot of the lab and writes nothing.
:func:`apply_edit` takes the lab's membership lock, answers a stored receipt or
re-applies the very same checks to the file as it is under the lock, and saves
the whole batch, with its receipt, in one write: the lab moves forward by
exactly one revision or not at all.

Nothing here changes the host. Nodes the batch adds are saved stopped and a
bridge appears when a node on it next starts, so no runtime reconciliation is
attempted or reported. A change that would need the host right away, such as a
new link on a running node or removing anything a host still holds, is refused
before anything is saved.

Supported: renaming a node or a non-implicit network, changing the settings
of existing nodes (the rules of ``PUT /nodes/{id}``, see
:mod:`app.services.node_settings`), moving existing nodes and
networks, the canvas viewport, default link style and existing link appearance,
template nodes, plain ``linux_bridge`` networks, links between new (batch alias) and existing (id)
node ports and networks, plain-text canvas notes
(:mod:`app.services.lab_annotations`), and the removals
:mod:`app.services.lab_edit_removals` can make with the file alone. Lab
metadata, managed or shared networks and anything that needs teardown stay
with the granular routes.
"""

import asyncio
import copy
import hashlib
import json
import logging
from contextlib import asynccontextmanager
from dataclasses import dataclass
from functools import partial
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, FiniteFloat, model_validator

from app.schemas.link import LinkStyleOverride
from app.schemas.node import ConsoleMode, PrimaryConsoleMode
from app.services.async_utils import wait_for_mutation
from app.services.lab_annotations import EditAnnotations, edit_annotations
from app.services.lab_build_nodes import BuildInterface, BuildNodeSpec, Name, build_nodes
from app.services.cluster.protocol import ClusterError
from app.services.cluster.registry import cluster_registry
from app.services.cluster.service import cluster_service
from app.services.lab_build_wiring import BuildLink, BuildNetwork, build_wiring
from app.services.lab_edit_removals import EditError, EditRemovals, collect_implicit, remove
from app.services.lab_service import (
    LEGACY_SCHEMA_ERROR,
    LabIdExhaustedError,
    LabService,
    _validate_lab_membership_path,
    lab_membership_lock,
)
from app.services.link_service import _recompute_mac_registry
from app.services.network_service import _network_name_in_use
from app.services.node_launch_options import QemuLaunchChanges, check_qemu_launch_overrides, visible_launch_options
from app.services.node_settings import NodeSettingsRefusal, check_node_icon, check_node_settings, planned_mac_collision
from app.services.template_service import TemplateError, TemplateService

logger = logging.getLogger(__name__)

#: One operation per removal, rename, move, canvas setting, link appearance, note change or added definition.
MAX_OPERATIONS = 200
#: Keyed edits a lab remembers, so the reply to one of them can be replayed.
RECEIPT_LIMIT = 16
#: Machine-owned, like ``revision`` and the ``last_*_id`` marks beside it.
RECEIPTS_FIELD = "edit_receipts"


class _Authored(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)


def _given(model: BaseModel, fields: tuple[str, ...]) -> dict:
    """The fields a request set, refusing a field it set to ``null``.

    Only what was given is applied; omitting a field leaves the stored value.
    """
    given = model.model_fields_set & set(fields)
    if not given:
        raise ValueError(f"give at least one of {', '.join(fields)}")
    values = {field: getattr(model, field) for field in fields if field in given}
    if None in values.values():
        raise ValueError(f"{', '.join(fields)} cannot be null; omit the ones to leave unchanged")
    return values


class EditPosition(_Authored):
    """Where an existing node or network sits on the canvas."""

    id: int = Field(ge=1)
    left: int | None = None
    top: int | None = None

    @model_validator(mode="after")
    def moves(self):
        _given(self, ("left", "top"))
        return self


class EditViewport(_Authored):
    x: FiniteFloat | None = None
    y: FiniteFloat | None = None
    zoom: FiniteFloat | None = Field(default=None, ge=0.1, le=2)

    @model_validator(mode="after")
    def sets(self):
        _given(self, ("x", "y", "zoom"))
        return self


class EditDefaults(_Authored):
    link_style: Literal["orthogonal", "bezier", "straight"]


class EditLayout(_Authored):
    """The fields ``PUT /layout`` owns and nothing else."""

    nodes: list[EditPosition] = Field(default_factory=list)
    networks: list[EditPosition] = Field(default_factory=list)
    viewport: EditViewport | None = None
    defaults: EditDefaults | None = None


LinkAppearanceField = Literal["style_override", "label", "color"]


class EditLinkAppearance(_Authored):
    """Appearance fields of one existing link; omitted fields stay as they are."""

    link_id: str = Field(min_length=1)
    style_override: LinkStyleOverride = None
    label: str | None = None
    color: str | None = None

    @model_validator(mode="after")
    def changes(self):
        if not self.model_fields_set - {"link_id"}:
            raise ValueError("give at least one of style_override, label, color")
        return self


class EditRename(_Authored):
    """A new display name for one existing node or network."""

    node_id: int | None = Field(default=None, ge=1)
    network_id: int | None = Field(default=None, ge=1)
    name: Name

    @model_validator(mode="after")
    def one_target(self):
        if (self.node_id is None) == (self.network_id is None):
            raise ValueError("give exactly one of node_id or network_id")
        return self


#: The node fields a ``settings`` entry may set; ``name`` stays in ``rename``.
SETTING_FIELDS = ("image", "cpu", "ram", "ethernet", "console", "second_console", "icon", "delay")
#: Stopped-only fields a running node is still given; they take effect on its next start.
RESTART_FIELDS = ("cpu", "ram", "delay")


class EditInterface(BuildInterface):
    """The planned MAC address and port anchor of one existing interface. ``null`` clears either."""

    @model_validator(mode="after")
    def changes(self):
        if not self.model_fields_set & {"planned_mac", "port_position"}:
            raise ValueError("give planned_mac or port_position")
        return self


class EditNodeSettings(_Authored):
    """New launch settings for one existing node, with the bounds of a new node.

    Omitting a field leaves it as it is. ``second_console: null`` clears the
    secondary console. Individual launch options accept ``null`` to restore
    their template defaults.
    """

    node_id: int = Field(ge=1)
    image: str | None = Field(default=None, min_length=1, max_length=255)
    cpu: int | None = Field(default=None, ge=1)
    ram: int | None = Field(default=None, ge=1)
    ethernet: int | None = Field(default=None, ge=0, le=256)
    console: PrimaryConsoleMode | None = None
    second_console: ConsoleMode | None = None
    icon: str | None = Field(default=None, max_length=255, pattern=r"^[^/\\\x00]*$")
    delay: int | None = Field(default=None, ge=0)
    launch_options: QemuLaunchChanges | None = None
    interfaces: list[EditInterface] = Field(default_factory=list, max_length=256)

    @model_validator(mode="after")
    def changes(self):
        given = self.model_fields_set & {*SETTING_FIELDS, "launch_options"}
        nulls = sorted(field for field in given if getattr(self, field) is None and field != "second_console")
        if nulls:
            raise ValueError(f"{', '.join(nulls)} cannot be null; omit the ones to leave unchanged")
        if not given and not self.interfaces:
            raise ValueError("give at least one setting or interface change")
        return self


class EditNetworkConfig(_Authored):
    """A plain bridge takes an informational CIDR here and nothing else."""

    cidr: str | None = Field(default=None, max_length=64)


class EditNetwork(BuildNetwork):
    """A plain L2 bridge added to an existing lab.

    Managed services (DHCP, NAT), bridge clouds and joining another network
    stay with ``POST /networks``, which owns their address and host checks.
    """

    type: Literal["linux_bridge"] = "linux_bridge"
    shared: Literal[False] = False
    config: EditNetworkConfig | None = None


class EditAdditions(_Authored):
    """What the batch adds. Each definition carries a reference local to the batch."""

    nodes: list[BuildNodeSpec] = Field(default_factory=list)
    networks: list[EditNetwork] = Field(default_factory=list)
    links: list[BuildLink] = Field(default_factory=list)


class LabEditBatch(_Authored):
    """One batch of changes to a lab, drafted against ``expected_revision``."""

    expected_revision: int = Field(ge=0)
    expected_lab_id: str | None = Field(default=None, min_length=1, max_length=255)
    remove: EditRemovals = Field(default_factory=EditRemovals)
    rename: list[EditRename] = Field(default_factory=list)
    settings: list[EditNodeSettings] = Field(default_factory=list)
    layout: EditLayout | None = None
    add: EditAdditions = Field(default_factory=EditAdditions)
    annotations: EditAnnotations = Field(default_factory=EditAnnotations)

    def _operation_count(self) -> int:
        layout = self.layout or EditLayout()
        return (
            self.remove.count() + len(self.rename)
            + len(self.settings) + sum(len(entry.interfaces) for entry in self.settings)
            + len(self.add.nodes) + len(self.add.networks) + len(self.add.links)
            + len(layout.nodes) + len(layout.networks) + self.annotations.count()
            + (layout.viewport is not None) + (layout.defaults is not None)
        )

    @model_validator(mode="after")
    def bounded(self):
        operations = self._operation_count()
        if not operations:
            raise ValueError("The batch contains no changes.")
        if operations > MAX_OPERATIONS:
            raise ValueError(f"An edit batch accepts up to {MAX_OPERATIONS} operations; this one has {operations}.")
        if self.remove.count() and self.expected_lab_id is None:
            raise ValueError("A batch that removes anything must give expected_lab_id.")
        if (self.annotations.update or self.annotations.remove) and self.expected_lab_id is None:
            raise ValueError("A batch that changes or removes a note must give expected_lab_id.")
        return self


class CanvasEditBatch(LabEditBatch):
    """The HTTP editor's batch also supports existing link appearance."""

    link_appearance: list[EditLinkAppearance] = Field(default_factory=list)

    def _operation_count(self) -> int:
        return super()._operation_count() + len(self.link_appearance)

    @model_validator(mode="after")
    def guards_link_appearance(self):
        if self.link_appearance and self.expected_lab_id is None:
            raise ValueError("A batch that changes link appearance must give expected_lab_id.")
        return self


@dataclass(frozen=True)
class EditOutcome:
    """What a validate or an apply found: the result, and for apply the lab's display name."""

    result: dict
    replayed: bool
    lab_name: str | None = None


def request_digest(batch: LabEditBatch) -> str:
    """A digest of exactly what was requested: an omitted field differs from a default."""
    encoded = json.dumps(
        batch.model_dump(by_alias=True, exclude_unset=True),
        sort_keys=True, separators=(",", ":"), allow_nan=False,
    )
    return hashlib.sha256(encoded.encode()).hexdigest()


def read_lab(filename: str) -> dict:
    """One consistent snapshot of the lab, with the lab routers' own refusals."""
    try:
        return LabService.read_lab_json_static(filename)
    except (FileNotFoundError, NotADirectoryError, IsADirectoryError) as exc:
        raise EditError(404, "lab_not_found", "Lab does not exist (60038).") from exc
    except ValueError as exc:
        if str(exc).startswith(LEGACY_SCHEMA_ERROR):
            raise EditError(422, "unsupported_schema", LEGACY_SCHEMA_ERROR, lab_path=filename) from exc
        raise EditError(422, "unreadable_lab", "The lab file could not be read.") from exc
    except (KeyError, TypeError, AttributeError) as exc:
        raise EditError(422, "unreadable_lab", "The lab file could not be read.") from exc


def _check_identity(batch: LabEditBatch, live: dict) -> None:
    if batch.expected_lab_id is not None and batch.expected_lab_id != str(live.get("id") or ""):
        raise EditError(409, "lab_identity_changed", "A different lab now occupies this path.")


def check_precondition(batch: LabEditBatch, live: dict, if_match: str | None = None) -> None:
    """``PUT /layout``'s contract: refuse a stale revision and name the current one.

    ``if_match`` is the request's ``If-Match`` value; absent means no second
    precondition. A replay is answered before this runs, so a retry of a batch
    that already landed gets its first answer instead of a stale revision.
    """
    from app.routers import labs

    _check_identity(batch, live)
    current = labs._lab_revision(live)
    if current != batch.expected_revision or (if_match is not None and if_match != str(current)):
        raise EditError(
            412, "stale_revision", "Lab changed elsewhere; reload and re-apply (stale revision).",
            revision=current,
        )


def _existing(candidate: dict, kind: str, target: int) -> dict:
    """The record of a node or network the lab already had, or why there is none."""
    record = candidate[f"{kind}s"].get(str(target))
    if not isinstance(record, dict):
        raise ValueError(f"the lab has no {kind} {target}")
    return record


def _rename(batch: LabEditBatch, candidate: dict) -> list[dict]:
    changes = []
    seen = set()
    for index, spec in enumerate(batch.rename):
        kind, target = ("node", spec.node_id) if spec.node_id is not None else ("network", spec.network_id)
        try:
            if (kind, target) in seen:
                raise ValueError(f"{kind} {target} is renamed twice")
            seen.add((kind, target))
            record = _existing(candidate, kind, target)
            if kind == "network":
                if record.get("implicit") is True:
                    raise ValueError("an implicit network cannot be renamed")
                if _network_name_in_use(candidate["networks"], spec.name, exclude_id=target):
                    raise ValueError(f"a network named {spec.name!r} already exists in this lab")
        except ValueError as exc:
            raise EditError(422, "invalid_edit", f"rename[{index}]: {exc}") from exc
        if record.get("name") != spec.name:
            changes.append({"kind": kind, "id": target, "from": record.get("name"), "to": spec.name})
            record["name"] = spec.name
    return changes


def _layout(batch: LabEditBatch, candidate: dict) -> tuple[dict, dict]:
    """Move existing objects and merge the canvas settings. Reports what really changed."""
    moved, canvas = {"nodes": [], "networks": []}, {}
    layout = batch.layout
    if layout is None:
        return moved, canvas
    for kind, entries in (("nodes", layout.nodes), ("networks", layout.networks)):
        seen = set()
        for index, entry in enumerate(entries):
            try:
                if entry.id in seen:
                    raise ValueError(f"{kind[:-1]} {entry.id} is moved twice")
                seen.add(entry.id)
                record = _existing(candidate, kind[:-1], entry.id)
            except ValueError as exc:
                raise EditError(422, "invalid_edit", f"layout.{kind}[{index}]: {exc}") from exc
            updates = entry.model_dump(exclude_unset=True, exclude={"id"})
            if any(record.get(field) != value for field, value in updates.items()):
                moved[kind].append(entry.id)
            record.update(updates)
    if layout.viewport is not None:
        viewport = {**(candidate.get("viewport") or {}), **layout.viewport.model_dump(exclude_unset=True)}
        if viewport != candidate.get("viewport"):
            canvas["viewport"] = viewport
        candidate["viewport"] = viewport
        # As in a build: a saved viewport is one the author chose, not one to fit.
        _meta(candidate)["viewport_authored"] = True
    if layout.defaults is not None:
        defaults = {**(candidate.get("defaults") or {}), **layout.defaults.model_dump()}
        if defaults != candidate.get("defaults"):
            canvas["defaults"] = defaults
        candidate["defaults"] = defaults
    return moved, canvas


def _link_appearance(specs: list[EditLinkAppearance], candidate: dict) -> list[dict]:
    """Change existing link records in place, preserving their wiring and runtime fields."""
    links = candidate.get("links") or []
    changes, seen = [], set()
    for index, spec in enumerate(specs):
        path = f"link_appearance[{index}]"
        if spec.link_id in seen:
            raise EditError(422, "invalid_edit", f"{path}: link {spec.link_id!r} is changed twice", path=path)
        seen.add(spec.link_id)
        matches = [
            link for link in links
            if isinstance(link, dict) and "id" in link and str(link["id"]) == spec.link_id
        ]
        if len(matches) != 1:
            message = (f"link id {spec.link_id!r} is not unique in this lab" if matches
                       else f"the lab has no link {spec.link_id!r}")
            raise EditError(422, "invalid_edit", f"{path}: {message}", path=path)
        link = matches[0]
        for field, value in spec.model_dump(exclude_unset=True, exclude={"link_id"}).items():
            before = link.get(field)
            link[field] = value
            if before != value:
                changes.append({"link_id": spec.link_id, "field": field, "before": before, "after": value})
    return changes


def _refuse_live_links(batch: LabEditBatch, candidate: dict, link_refs: dict, live: dict) -> None:
    """A new link on a running node would need a hot attach, which one atomic write cannot do.

    Nodes the batch adds are stopped by construction; an existing node is asked
    through the lab routers' own check, against the snapshot as it was.
    """
    from app.routers import labs

    authored = {
        link_id: index for index, spec in enumerate(batch.add.links) for link_id in link_refs[spec.ref]
    }
    for link in candidate["links"]:
        index = authored.get(str(link["id"]))
        if index is None:
            continue
        for endpoint in (link["from"], link["to"]):
            if "node_id" not in endpoint:
                continue
            node_id = int(endpoint["node_id"])
            if not labs._node_is_running(live, node_id):
                continue
            node = (live.get("nodes") or {}).get(str(node_id)) or {}
            raise EditError(
                409, "node_running",
                f"add.links[{index}]: node {node.get('name', node_id)!r} ({node_id}) is running. "
                f"Stop it before connecting interface {endpoint['interface_index']}.",
                path=f"add.links[{index}]", node_id=node_id,
            )


def _check_new_macs(candidate: dict, new_links: set[str], authored: dict[str, int]) -> None:
    """:func:`validate_build_macs` for the links this batch adds.

    Explicit planned MACs must stay unique per network. Only a link the batch
    adds can be at fault: a duplicate already in the lab is not this edit's
    to report, and must not stop an unrelated change.
    """
    links = candidate["links"]
    touched = {
        endpoint["network_id"]
        for link in links if str(link["id"]) in new_links
        for endpoint in (link["from"], link["to"]) if "network_id" in endpoint
    }
    used: dict[tuple[int, str], tuple[str, str, str]] = {}
    for link in links:
        node_end, network_end = link["from"], link["to"]
        if "node_id" in network_end:
            node_end, network_end = network_end, node_end
        if "node_id" not in node_end or network_end.get("network_id") not in touched:
            continue
        interfaces = ((candidate["nodes"].get(str(node_end["node_id"])) or {}).get("interfaces") or [])
        if not 0 <= node_end["interface_index"] < len(interfaces):
            continue
        mac = interfaces[node_end["interface_index"]].get("planned_mac")
        if not mac:
            continue
        link_id = str(link["id"])
        name = f"node {node_end['node_id']} interface {node_end['interface_index']}"
        key = (network_end["network_id"], str(mac).lower())
        if key not in used:
            used[key] = (name, link_id, str(mac))
        elif link_id in new_links or used[key][1] in new_links:
            other = used[key]
            at_fault = link_id if link_id in new_links else other[1]
            raise EditError(
                422, "invalid_edit",
                f"add.links[{authored[at_fault]}]: {name} and {other[0]} share MAC {other[2]} "
                f"on network {key[0]}",
            )


def _linked_interfaces(candidate: dict, node_id: int) -> list[int]:
    """Indexes of the node's interfaces that a link still ends on."""
    linked = set()
    for link in candidate["links"]:
        if not isinstance(link, dict):
            continue
        for side in ("from", "to"):
            end = link.get(side)
            if isinstance(end, dict) and end.get("node_id") == node_id and type(end.get("interface_index")) is int:
                linked.add(end["interface_index"])
    return sorted(linked)


def _over_quota(path: str, node_id: int, node: dict, limits: tuple[int, int]) -> EditError | None:
    """The refusal for a node asking for more cpu or ram than its lab owner's per-node limit."""
    for field, limit, unit in (("cpu", limits[0], ""), ("ram", limits[1], " MB")):
        value = node.get(field)
        if limit >= 0 and isinstance(value, int) and value > limit:
            return EditError(
                409, "quota_exceeded",
                f"{path}.{field}: {value}{unit} is above the lab owner's limit of {limit}{unit} per node.",
                path=f"{path}.{field}", node_id=node_id,
            )
    return None


def _launch_option_settings(spec: EditNodeSettings, node: dict, path: str) -> tuple[dict, list[dict]]:
    """Merge typed launch options and report only the credential-visible values."""
    if spec.launch_options is None:
        return {}, []
    previous = visible_launch_options(node)
    if previous is None:
        raise EditError(
            422, "invalid_edit", f"{path}.launch_options: supported only for QEMU nodes.",
            path=f"{path}.launch_options", node_id=spec.node_id,
        )
    requested = spec.launch_options.model_dump(exclude_unset=True)
    existing = node.get("extras")
    merged = dict(existing) if isinstance(existing, dict) else {}
    defaults = {}
    if any(value is None for value in requested.values()):
        try:
            default_extras = TemplateService().template_extras("qemu", node.get("template", ""))
            defaults = visible_launch_options({"type": "qemu", "extras": default_extras}) or {}
        except TemplateError:
            # A lab with a removed template still allows removal of stored overrides.
            pass
    changed_options = {}
    for key, requested_value in requested.items():
        value = defaults.get(key) if requested_value is None else requested_value
        if value is None:
            if key not in merged:
                continue
            del merged[key]
        else:
            if value == previous.get(key):
                continue
            merged[key] = value
        changed_options[key] = value
    if not changed_options:
        return merged, []
    try:
        check_qemu_launch_overrides(merged, changed_options)
    except ValueError as exc:
        raise EditError(
            409, "launch_option_conflict", str(exc), path=f"{path}.launch_options", node_id=spec.node_id,
        ) from None
    return merged, [
        {
            "node_id": spec.node_id, "node": node.get("name", spec.node_id),
            "field": f"launch_options.{key}", "before": previous.get(key), "after": value,
        }
        for key, value in changed_options.items()
    ]


def _settings(batch: LabEditBatch, candidate: dict, live: dict, *, filename: str, limits,
              has_link_appearance: bool) -> dict:
    """Change the settings of existing nodes by the rules of ``PUT /nodes/{id}``.

    Reports only what really changed. A running node takes ``RESTART_FIELDS``
    for its next start; any other launch setting needs it stopped.
    """
    from app.routers import labs

    report = {"changed": [], "interfaces_changed": [], "restart_required": []}
    unchanged: list[bool] = []
    seen = set()
    claimed: dict[tuple[int, str], tuple[int, int]] = {}
    for index, spec in enumerate(batch.settings):
        path = f"settings[{index}]"
        try:
            if spec.node_id in seen:
                raise ValueError(f"node {spec.node_id} is changed twice")
            seen.add(spec.node_id)
            node = _existing(candidate, "node", spec.node_id)
        except ValueError as exc:
            raise EditError(422, "invalid_edit", f"{path}: {exc}", path=path, node_id=spec.node_id) from exc
        name = node.get("name", spec.node_id)
        # A value equal to the stored one is no change: it is neither checked nor reported (an echoed icon
        # must not refuse the rest). An entry left with nothing to change is refused below.
        payload = {
            field: getattr(spec, field) for field in SETTING_FIELDS
            if field in spec.model_fields_set and getattr(spec, field) != node.get(field)
        }
        extras, launch_changes = _launch_option_settings(spec, node, path)
        if launch_changes:
            payload["extras"] = extras
        running = bool(payload) and labs._node_is_running(live, spec.node_id)
        try:
            check_node_settings(node, payload, node_running=running, restart_fields=RESTART_FIELDS)
            if "icon" in payload:
                check_node_icon(payload["icon"])
        except NodeSettingsRefusal as exc:
            if exc.reason == "node_running":
                fields = ["launch_options" if field == "extras" else field for field in exc.fields]
                where = f"{path}.{fields[0]}" if len(fields) == 1 else path
                raise EditError(
                    409, "node_running", f"Stop {name} before changing {', '.join(fields)}.",
                    path=where, node_id=spec.node_id,
                ) from exc
            raise EditError(422, "invalid_edit", f"{path}: {exc}", path=path, node_id=spec.node_id) from exc
        if "ethernet" in payload and payload["ethernet"] != node.get("ethernet"):
            if node.get("type") == "dynamips":
                raise EditError(
                    422, "invalid_edit",
                    f"{path}.ethernet: a Dynamips node's ports follow its slot layout; they cannot be set here.",
                    path=f"{path}.ethernet", node_id=spec.node_id,
                )
            linked = _linked_interfaces(candidate, spec.node_id)
            if linked and payload["ethernet"] <= linked[-1]:
                top = linked[-1]
                interfaces = node.get("interfaces") or []
                label = interfaces[top].get("name") if top < len(interfaces) and isinstance(interfaces[top], dict) else None
                raise EditError(
                    409, "interface_linked",
                    f"{path}.ethernet: interface {top}{f' ({label})' if label else ''} of {name} is connected; "
                    f"disconnect it, or keep at least {top + 1} interfaces.",
                    path=f"{path}.ethernet", node_id=spec.node_id, interface_index=top,
                )
        if limits is not None:
            wanted = {
                field: payload[field] for field in ("cpu", "ram")
                if field in payload and payload[field] != node.get(field)
            }
            refusal = _over_quota(path, spec.node_id, wanted, limits)
            if refusal is not None:
                raise refusal
        deferred = []
        reported = len(report["changed"]) + len(report["interfaces_changed"])
        if launch_changes:
            node["extras"] = payload.pop("extras")
            report["changed"].extend(launch_changes)
        for field, value in payload.items():
            before = node.get(field)
            if before == value:
                continue
            node[field] = value
            report["changed"].append({
                "node_id": spec.node_id, "node": name, "field": field, "before": before, "after": value,
            })
            if running and field in RESTART_FIELDS:
                deferred.append(field)
        if "ethernet" in payload and any(change["field"] == "ethernet" and change["node_id"] == spec.node_id
                                          for change in report["changed"]):
            node["interfaces"] = labs._resize_node_interfaces(node)
        if deferred:
            report["restart_required"].append({"node_id": spec.node_id, "node": name, "fields": deferred})
        _interfaces(spec, node, path, name, candidate, filename, claimed, report)
        unchanged.append(len(report["changed"]) + len(report["interfaces_changed"]) == reported)
    others = (
        batch.remove.count() + len(batch.rename) + len(batch.add.nodes) + len(batch.add.networks)
        + len(batch.add.links) + batch.annotations.count() + (batch.layout is not None) + has_link_appearance
    )
    if batch.settings and all(unchanged) and not others:
        # Every value given equals the stored one and nothing else is asked: refused, so no write is
        # reported that changed nothing. Echoed values beside a real change are simply ignored.
        raise EditError(
            422, "invalid_edit", "settings: nothing to change; every value given is already the stored one.",
            path="settings",
        )
    return report


def _interfaces(spec: EditNodeSettings, node: dict, path: str, name: str, candidate: dict, filename: str,
                claimed: dict, report: dict) -> None:
    """Planned MACs and port anchors, with the checks of ``PATCH .../interfaces/{index}``."""
    from app.routers import labs

    seen = set()
    for position, entry in enumerate(spec.interfaces):
        where = f"{path}.interfaces[{position}]"
        interfaces = node.get("interfaces") or []
        if entry.index in seen:
            raise EditError(422, "invalid_edit", f"{where}.index: interface {entry.index} is changed twice",
                            path=where, node_id=spec.node_id)
        seen.add(entry.index)
        if entry.index >= len(interfaces) or not isinstance(interfaces[entry.index], dict):
            raise EditError(422, "invalid_edit", f"{where}.index: {name} has no interface {entry.index}",
                            path=where, node_id=spec.node_id)
        interface = interfaces[entry.index]
        for field in ("planned_mac", "port_position"):
            if field not in entry.model_fields_set:
                continue
            value = getattr(entry, field)
            if field == "port_position" and value is not None:
                value = value.model_dump()
            if interface.get(field) == value:
                continue
            if field == "planned_mac" and value:
                network_id = labs._interface_network_id(candidate, spec.node_id, entry.index)
                suggested = planned_mac_collision(filename, spec.node_id, entry.index, network_id, value)
                twin = claimed.get((network_id, value)) if network_id else None
                if suggested is not None or (twin is not None and twin != (spec.node_id, entry.index)):
                    raise EditError(
                        409, "mac_collision",
                        f"{where}.planned_mac: {value} is already planned on network {network_id}.",
                        path=f"{where}.planned_mac", node_id=spec.node_id, suggested_mac=suggested,
                    )
                claimed[(network_id, value)] = (spec.node_id, entry.index)
            before = interface.get(field)
            if before == value:
                continue
            interface[field] = value
            report["interfaces_changed"].append({
                "node_id": spec.node_id, "node": name, "index": entry.index,
                "field": field, "before": before, "after": value,
            })


def _check_added_quota(batch: LabEditBatch, candidate: dict, node_refs: dict, limits: tuple[int, int]) -> None:
    """The per-node limit of the lab owner holds for the nodes a batch adds, too."""
    for index, spec in enumerate(batch.add.nodes):
        for ref, node_id in node_refs.items():
            if ref == spec.ref or ref.startswith(f"{spec.ref}."):
                refusal = _over_quota(f"add.nodes[{index}]", node_id, candidate["nodes"][str(node_id)], limits)
                if refusal is not None:
                    raise refusal


def _resources(nodes) -> dict:
    return {
        "cpu": sum(int(node.get("cpu") or 0) for node in nodes),
        "ram_mb": sum(int(node.get("ram") or 0) for node in nodes),
    }


def _indexed(message: str) -> str:
    """The #439 builders name a definition by its list; in a batch those lists live under ``add``."""
    for kind in ("nodes", "networks", "links"):
        if message.startswith(f"{kind}["):
            return f"add.{message}"
    return message


def draft(
    batch: LabEditBatch, live: dict, *, user, filename: str, limits: tuple[int, int] | None = None,
) -> tuple[dict, dict]:
    """Apply ``batch`` to a copy of ``live`` with the canonical builders and validate all of it.

    Nothing is written and ``live`` is left as it was. Any refusal raises
    before a candidate is returned, so a caller only ever saves a whole batch.
    ``limits`` is the lab owner's ``(cpu, ram)`` per-node limit, ``-1`` unlimited.
    """
    from app.routers import labs

    candidate = copy.deepcopy(live)
    candidate.pop("topology", None)
    _meta(candidate)
    appearance_specs = batch.link_appearance if isinstance(batch, CanvasEditBatch) else []
    # First, so the rest of the batch can reuse a freed port or name.
    removed = remove(batch.remove, candidate, live)
    renames = _rename(batch, candidate)
    node_settings = _settings(
        batch, candidate, live, filename=filename, limits=limits, has_link_appearance=bool(appearance_specs),
    )
    moved, canvas = _layout(batch, candidate)
    appearance = _link_appearance(appearance_specs, candidate)
    annotations = edit_annotations(batch.annotations, candidate)
    try:
        node_refs = build_nodes(candidate, batch.add.nodes)
        network_refs, link_refs = build_wiring(
            candidate, batch.add.networks, batch.add.links, node_refs,
            allow_unshared_clouds=getattr(user, "role", "admin") == "admin",
            can_open=partial(labs._can_open_lab, user), mac_check=None,
        )
    except LabIdExhaustedError as exc:
        raise EditError(409, "ids_exhausted", exc.message) from exc
    except ValueError as exc:
        raise EditError(422, "invalid_edit", _indexed(str(exc))) from exc
    except (KeyError, IndexError, TypeError, AttributeError) as exc:
        # The builders index the lab's own records; a malformed one must not
        # surface as a server error or, worse, as a candidate to save.
        logger.exception("lab edit %s: the lab's records could not be read", filename)
        raise EditError(422, "unreadable_lab", "The lab file has records that cannot be edited.") from exc
    if limits is not None:
        _check_added_quota(batch, candidate, node_refs, limits)
    _refuse_live_links(batch, candidate, link_refs, live)
    authored = {
        link_id: index for index, spec in enumerate(batch.add.links) for link_id in link_refs[spec.ref]
    }
    _check_new_macs(candidate, set(authored), authored)
    collect_implicit(candidate, live, removed)
    new_nodes = [candidate["nodes"][str(node_id)] for node_id in node_refs.values()]
    result = {
        "lab": {"id": str(live.get("id") or ""), "path": "/" + filename, "filename": filename},
        "base_revision": batch.expected_revision,
        "refs": {"nodes": dict(node_refs), "networks": dict(network_refs), "links": link_refs},
        "diff": {
            "added": {
                "nodes": sorted(node_refs.values()),
                "networks": list(network_refs.values()),
                "links": [link_id for ids in link_refs.values() for link_id in ids],
            },
            "removed": removed,
            "renamed": renames,
            "moved": moved,
            "viewport": canvas.get("viewport"),
            "defaults": canvas.get("defaults"),
            "annotations": annotations,
            **node_settings,
        },
        "resources": _resources(new_nodes),
        "lab_resources": _resources(candidate["nodes"].values()),
        "provisioning": "deferred",
    }
    if appearance_specs:
        result["diff"]["link_appearance"] = appearance
    return candidate, result


def _meta(lab: dict) -> dict:
    meta = lab.get("meta")
    if not isinstance(meta, dict):
        meta = lab["meta"] = {}
    return meta


def _receipts(lab: dict) -> dict:
    stored = _meta(lab).get(RECEIPTS_FIELD)
    return stored if isinstance(stored, dict) else {}


def _remember(candidate: dict, key_hash: str, *, owner: str, lab: str, digest: str, result: dict) -> None:
    """File the receipt of the edit about to be written, keeping the newest receipts.

    The receipt travels in the same write as the edit: a reply that was lost
    can be replayed after a restart, and a lab that was never written has no
    receipt to replay.
    """
    receipts = dict(_receipts(candidate))
    receipts.pop(key_hash, None)
    receipts[key_hash] = {
        "owner": owner, "lab": lab, "digest": digest, "revision": result["revision"], "result": result,
    }
    for stale in list(receipts)[:max(len(receipts) - RECEIPT_LIMIT, 0)]:
        del receipts[stale]
    _meta(candidate)[RECEIPTS_FIELD] = receipts


def _replay(receipt, live: dict, *, owner: str, digest: str) -> EditOutcome:
    """The first answer of a lost reply, only when it is certainly this request's own."""
    from app.routers import labs

    result = receipt.get("result") if isinstance(receipt, dict) else None
    revision = receipt.get("revision") if isinstance(receipt, dict) else None
    if not (
        isinstance(result, dict) and type(revision) is int
        and receipt.get("owner") == owner and receipt.get("digest") == digest
        and receipt.get("lab") == str(live.get("id") or "")
        and labs._lab_revision(live) >= revision
    ):
        raise EditError(
            409, "idempotency_conflict",
            "The idempotency key conflicts with an earlier edit of this lab. "
            "Resend the original batch with it, or use a new key.",
        )
    meta = live.get("meta")
    return EditOutcome(
        {**result, "revision": revision}, True,
        meta.get("name") if isinstance(meta, dict) else None,
    )


def _commit(filename: str, candidate: dict, result: dict) -> None:
    """The single write of an edit. ``_replace_json`` swaps the file in one step."""
    candidate.pop("topology", None)
    try:
        revision = LabService.write_lab_json_static(filename, candidate)
    except (OSError, TypeError, ValueError) as exc:
        logger.exception("lab edit %s: the commit failed; the lab file is unchanged", filename)
        raise EditError(503, "commit_failed", "The lab could not be saved. Nothing was changed; retry.") from exc
    if revision != result["revision"]:
        # Cannot happen while the precondition holds; never report what did not land.
        logger.error("lab edit %s: wrote revision %r, expected %r", filename, revision, result["revision"])
        result["revision"] = revision
    _recompute_mac_registry(filename, candidate)


def _require_cluster_state(batch: LabEditBatch) -> None:
    """A removal needs to know which host holds a node; an unloaded cluster cannot say."""
    if batch.remove.count() and not cluster_registry.loaded:
        raise EditError(
            503, "host_unknown_state",
            "Cluster state is not loaded, so it is unknown what a host still holds. Nothing was changed.",
        )


@asynccontextmanager
async def _hold_removed_nodes(batch: LabEditBatch):
    """Keep starts away from the nodes a batch removes or unplugs, as node delete does.

    Taken before the lab lock, the order a start takes the two in.
    """
    node_ids = batch.remove.node_ids()
    if not node_ids:
        yield
        return
    try:
        async with cluster_service.exclusive(batch.expected_lab_id, node_ids):
            yield
    except ClusterError as exc:
        raise EditError(exc.status, exc.reason, exc.message) from exc


async def validate_edit(
    filename: str, batch: LabEditBatch, *, user, if_match: str | None = None,
    limits: tuple[int, int] | None = None,
) -> EditOutcome:
    """Draft the batch against one snapshot and report it. Writes nothing."""
    _validate_lab_membership_path(filename)
    live = await asyncio.to_thread(read_lab, filename)
    check_precondition(batch, live, if_match)
    _require_cluster_state(batch)
    _, result = await asyncio.to_thread(draft, batch, live, user=user, filename=filename, limits=limits)
    meta = live.get("meta")
    return EditOutcome(result, False, meta.get("name") if isinstance(meta, dict) else None)


async def apply_edit(
    filename: str, batch: LabEditBatch, *, user, idempotency_key: str | None = None,
    if_match: str | None = None, limits: tuple[int, int] | None = None,
) -> tuple[EditOutcome, bool]:
    """Save the batch as one revision, or answer an earlier save of it.

    Everything happens under the lab's membership lock against the file as it
    is there: the batch is re-applied to fresh data, never a planned copy
    saved, because bookkeeping writes do not move the revision. Returns the
    outcome and whether the caller went away while it was being saved. The
    audit row and the event are the caller's, once, unless ``replayed``.
    """
    digest = request_digest(batch)
    key_hash = hashlib.sha256(idempotency_key.encode()).hexdigest() if idempotency_key else None
    owner = user.username

    async def store() -> EditOutcome:
        async with _hold_removed_nodes(batch), lab_membership_lock(filename):
            live = await asyncio.to_thread(read_lab, filename)
            _check_identity(batch, live)
            if key_hash:
                receipt = _receipts(live).get(key_hash)
                if receipt is not None:
                    return _replay(receipt, live, owner=owner, digest=digest)
            check_precondition(batch, live, if_match)
            _require_cluster_state(batch)
            candidate, result = await asyncio.to_thread(
                draft, batch, live, user=user, filename=filename, limits=limits,
            )
            # The precondition held, so this is the revision the write will land.
            result["revision"] = batch.expected_revision + 1
            if key_hash:
                _remember(
                    candidate, key_hash, owner=owner, lab=str(live.get("id") or ""), digest=digest, result=result,
                )
            await asyncio.to_thread(_commit, filename, candidate, result)
        meta = live.get("meta")
        return EditOutcome(result, False, meta.get("name") if isinstance(meta, dict) else None)

    outcome, cancelled = await wait_for_mutation(asyncio.create_task(store()))
    return outcome, cancelled
