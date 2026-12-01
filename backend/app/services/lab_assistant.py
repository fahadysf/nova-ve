"""Lab assistant (#438): reviewed lab proposals from an optional model endpoint.

The assistant never changes a lab by itself. One *turn* asks the configured
model (once, or repeatedly while it reads through tools) and stores what it
proposed as a short-lived *plan*, after the server checked it:

* a ``build`` plan carries a complete design for a **new** lab that the #439
  build operation accepted (the same code ``POST /api/labs/build`` runs);
* a ``layout`` plan carries typed positions for nodes and networks of the
  **open** lab, checked against that lab's identity and revision as they were
  when the model saw them;
* an ``edit`` plan carries one typed batch of additions, renames and removals
  for the **open** lab, bound to that identity and revision and drafted by the shared
  edit operation without writing.

Only :meth:`LabAssistantService.apply_plan` writes, and only the stored plan:
a build is replayed through the build operation with a key derived from the
plan, a layout is sent once through the canonical layout operation
(``PUT /api/labs/{lab}/layout``) with the pinned revision as ``If-Match``, and
an edit replays the stored batch through the edit operation
(``POST /api/labs/{lab}/edits?mode=apply``) under a key derived from the plan.
A concurrent edit therefore makes the write fail instead of landing on a lab
the user never saw. There is no second model call and no client-supplied
content at that point.

Boundaries the service keeps:

* In observe mode the model may call read-only tools and proposal tools (see
  :mod:`app.services.lab_assistant_agent`); without them (tools turned off or
  not supported by the endpoint) its only output is one JSON object. Either
  way a design, a set of moves or a batch of edits becomes a plan only after
  the server accepted it.
* The user confirms a plan by id. A plan is bound to its author and target,
  expires, and is consumed by its first successful apply; later calls return
  the stored outcome.
* Turns are bounded in count, context, output, time and parallelism. Usage is
  reserved before each model call and settled to the provider's numbers on
  completion or to an estimate on cancellation.
* Lab text that reaches the model is untrusted data, capped on every axis
  (see :mod:`app.services.lab_assistant_model`).

Plans, conversations, turns and the usage ledger live in process memory, like
``ws_hub`` and the snippet runner: a restart drops them, and an apply that
cannot find its plan refuses without writing anything.
"""

from __future__ import annotations

import asyncio
import json
import logging
import secrets
import time
from collections import deque
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from types import SimpleNamespace
from typing import Any

from fastapi import HTTPException, Response
from fastapi.responses import JSONResponse
from pydantic import ValidationError

from app.config import get_settings
from app.schemas.user import UserRead
from app.services import audit_service
from app.services import lab_assistant_agent as agent
from app.services import lab_assistant_model as model
from app.services import lab_assistant_providers as providers
from app.services import lab_edits
from app.services import secret_vault
from app.services.cluster.protocol import ClusterError
from app.services.cluster.service import cluster_service
from app.services.host_net import HostNetError, HostNetInstanceIdMissing
from app.services.lab_service import LabService, _normalize_relative_lab_path

logger = logging.getLogger(__name__)

PLAN_TTL_SECONDS = 600.0
CONVERSATION_TTL_SECONDS = 1800.0
FINISHED_TURN_RETENTION_SECONDS = 600.0
MAX_TURNS_PER_CONVERSATION = 20
MAX_ACTIVE_RUNS = 4
MAX_ACTIVE_PER_USER = 1
MAX_CONVERSATIONS = 200
MAX_JOURNAL_EVENTS = 256
MAX_PROGRESS_EVENTS = 60
# How long an endpoint that refused tool definitions goes straight to the single-shot path.
TOOLS_UNSUPPORTED_TTL_SECONDS = 3600.0
PROGRESS_INTERVAL_SECONDS = 0.5
HEARTBEAT_SECONDS = 15.0
# The smallest prompt plus the output cap; a user with less headroom is refused
# before a turn starts rather than after the model was called.
MIN_RESERVATION_TOKENS = 500
IDEMPOTENCY_PREFIX = "assistant-plan-"

# What a plan applies. ``build`` creates a new lab (#439); ``layout`` moves
# existing nodes and networks of the open lab through the canonical layout
# operation; ``edit`` adds, renames or removes in the open lab through the
# shared edit batch.
KIND_BUILD = "build"
KIND_LAYOUT = "layout"
KIND_EDIT = "edit"
# Node fields a model may not choose, in a new lab or an existing one: they
# change how or where a node is launched and the review does not show them.
_LAUNCH_FIELDS = ("extras", "placement_host_id")
# Edit refusals about the state of the lab or its host: nothing was saved, and
# the same changes can be checked again once the state allows them.
_RECHECKABLE_REASONS = (
    "stale_revision", "lab_identity_changed", "identity_mismatch", "node_running", "node_has_runtime_data",
    "network_in_use_on_host", "operation_pending",
)

TURN_RUNNING = "running"
TURN_SUCCEEDED = "succeeded"
TURN_FAILED = "failed"
TURN_CANCELLED = "cancelled"

PLAN_PROPOSED = "proposed"
PLAN_APPLYING = "applying"
PLAN_APPLIED = "applied"
PLAN_FAILED = "failed"
PLAN_DISCARDED = "discarded"
PLAN_SUPERSEDED = "superseded"
PLAN_EXPIRED = "expired"

ROLE_USER = "user"
ROLE_ASSISTANT = "assistant"

_FAILURE_REASONS = {403: "access_denied", 409: "destination_conflict", 422: "design_invalid", 503: "host_unavailable"}


class AssistantRefusal(Exception):
    """A request the assistant refuses before doing any work."""

    def __init__(self, status: int, reason: str, message: str) -> None:
        super().__init__(message)
        self.status = status
        self.reason = reason
        self.message = message


class DesignRejected(Exception):
    """The model's proposal (a design, moves or edits) is not applicable."""

    def __init__(self, message: str, errors: list[dict] | None = None) -> None:
        super().__init__(message)
        self.message = message
        self.errors = errors or [{"message": message}]


class CredentialView:
    """The slice of a request the build operation reads: ``request.state.api_token``.

    A turn validates its design after the request that started it has ended, so
    a token restriction (if any) is carried into that background check.
    """

    def __init__(self, credential: Any) -> None:
        self.state = SimpleNamespace(api_token=credential)


class PinnedRequest:
    """The apply request with the plan's pinned revision as ``If-Match``.

    The canonical layout and edit operations take the precondition from
    ``request.headers``; everything else is delegated to the caller's request,
    so a later check there still sees the real credential and client.
    """

    def __init__(self, request: Any, revision: int, lab_id: str | None = None) -> None:
        headers = dict(request.headers) if request is not None and hasattr(request, "headers") else {}
        headers["if-match"] = str(revision)
        if lab_id is not None:
            headers["x-nova-lab-id"] = lab_id
        self.headers = headers
        self._request = request

    def __getattr__(self, name: str) -> Any:
        if name.startswith("_") or self._request is None:
            raise AttributeError(name)
        return getattr(self._request, name)


def _credential_of(request: Any) -> Any:
    return getattr(getattr(request, "state", None), "api_token", None)


# ---------------------------------------------------------------------------
# State
# ---------------------------------------------------------------------------


class UsageLedger:
    """Reserved-then-settled token accounting per user and UTC day."""

    def __init__(self) -> None:
        self._used: dict[str, int] = {}
        self._reserved: dict[str, int] = {}

    @staticmethod
    def _day() -> str:
        return time.strftime("%Y-%m-%d", time.gmtime())

    def used(self, user: str) -> int:
        return self._used.get(f"{user}\x00{self._day()}", 0)

    def reserved(self, user: str) -> int:
        return self._reserved.get(user, 0)

    def reserve(self, user: str, tokens: int) -> None:
        self._reserved[user] = self.reserved(user) + tokens

    def settle(self, user: str, reserved: int, actual: int) -> None:
        self._reserved[user] = max(0, self.reserved(user) - reserved)
        key = f"{user}\x00{self._day()}"
        self._used[key] = self._used.get(key, 0) + max(0, actual)
        for stale in [entry for entry in self._used if not entry.endswith(self._day())]:
            del self._used[stale]


@dataclass
class Message:
    id: str
    role: str
    text: str
    at: float
    design_error: list[dict] | None = None
    # Tool-using turns: the steps behind this answer (shown again when the
    # conversation is reloaded) and a one-line note per step for later turns.
    steps: list[dict] | None = None
    step_notes: list[str] | None = None


@dataclass
class Conversation:
    id: str
    user: str
    lab: str | None
    created_at: float
    updated_at: float
    messages: list[Message] = field(default_factory=list)
    plan_id: str | None = None
    rejected: dict | None = None
    turns: int = 0
    active_turn_id: str | None = None
    mode: str = agent.MODE_OBSERVE
    # The console-output disclosure notice was shown (#561): once per conversation.
    console_disclosed: bool = False


@dataclass
class Plan:
    id: str
    user: str
    conversation_id: str
    design: dict
    target: str
    preview: dict
    created_at: float
    expires_at: float
    kind: str = KIND_BUILD
    status: str = PLAN_PROPOSED
    stale: bool = False
    errors: list[dict] = field(default_factory=list)
    # Layout and edit plans: the lab identity and revision they were reviewed
    # against. A layout plan keeps the exact body the layout operation will
    # receive in ``positions``; an edit plan keeps its batch in ``design``.
    lab_id: str | None = None
    revision: int | None = None
    positions: dict | None = None
    # A build or edit apply ended without an answer. Only sending the same
    # request with the same key again can tell what happened, so a plan in
    # recovery is never checked again or pinned to a newer revision.
    recovery: bool = False
    result: dict | None = None
    result_status: int | None = None
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)


@dataclass
class Turn:
    id: str
    principal: UserRead
    conversation_id: str
    lab: str | None
    credential: Any
    created_at: float
    status: str = TURN_RUNNING
    reason: str | None = None
    message: str | None = None
    reply: str | None = None
    plan_id: str | None = None
    design_error: list[dict] | None = None
    usage: dict | None = None
    journal: deque = field(default_factory=lambda: deque(maxlen=MAX_JOURNAL_EVENTS))
    seq: int = 0
    updated: asyncio.Event = field(default_factory=asyncio.Event)
    task: asyncio.Task | None = None
    finished_at: float | None = None
    request_chars: int = 0
    received_chars: int = 0
    progress_events: int = 0
    last_progress_at: float = 0.0
    # Tool-using turns: the application the in-process tool calls run against,
    # and the steps taken so far (bounded).
    app: Any = None
    steps: list = field(default_factory=list)

    @property
    def user(self) -> str:
        return self.principal.username


async def _session() -> Any:
    from app.database import async_session_maker

    async with async_session_maker() as session:
        yield session


async def _placeable_catalog() -> dict:
    from app.routers import labs

    snapshot, _pending = await labs.node_catalog_service.get_with_pending(labs._node_catalog_cache_key())
    return snapshot


def _now() -> float:
    return time.time()


def _iso(stamp: float | None) -> str | None:
    if stamp is None:
        return None
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(stamp))


def _validation_errors(exc: ValidationError, prefix: str = "") -> list[dict]:
    return [
        {"loc": ([prefix] if prefix else []) + [str(item) for item in error.get("loc", ())], "message": str(error["msg"])}
        for error in exc.errors()[:12]
    ]


def _validation_message(exc: ValidationError, subject: str = "design", prefix: str = "") -> str:
    errors = exc.errors()
    parts = []
    for error in errors[:4]:
        location = ".".join(str(item) for item in ([prefix] if prefix else []) + list(error.get("loc", ())))
        parts.append(f"{location}: {error['msg']}" if location else str(error["msg"]))
    more = len(errors) - 4
    return f"The proposed {subject} {'is' if subject == 'design' else 'are'} not valid — " + "; ".join(parts) + (
        f" (+{more} more)" if more > 0 else ""
    )


def _revision(data: dict) -> int:
    """The lab's machine-owned revision, read exactly as the layout operation does."""
    from app.routers.labs import _lab_revision

    return int(_lab_revision(data))


def _coordinate(value: Any) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return 0


def _count(amount: int, noun: str) -> str:
    return f"{amount} {noun}{'' if amount == 1 else 's'}"


def _diff_text(lines: list[str]) -> str:
    """One review entry per line: a stored name cannot start a line of its own."""
    return "\n".join(" ".join(line.splitlines()) for line in lines)


def _layout_preview(moves: model.Moves, data: dict, scoped: str) -> tuple[str, int, dict, dict]:
    """Check ``moves`` against the lab document ``data`` and build the review.

    Returns ``(lab identity, revision, positions body, preview)``. Raises
    ``DesignRejected`` for an id that does not exist in the lab, a repeated id,
    a hidden bridge, or a proposal in which nothing would move. Entries that
    already sit where they are named are left out of the body and listed as
    ``unchanged``, so the preview is exactly what an apply would write.
    """
    nodes = data.get("nodes") if isinstance(data.get("nodes"), dict) else {}
    networks = data.get("networks") if isinstance(data.get("networks"), dict) else {}
    errors: list[dict] = []
    moved: dict[str, list[dict]] = {"nodes": [], "networks": []}
    unchanged: list[dict] = []

    def collect(kind: str, entries: list[model.MovePosition]) -> None:
        table = nodes if kind == "nodes" else networks
        noun = kind[:-1]
        seen: set[int] = set()
        for index, entry in enumerate(entries):
            record = table.get(str(entry.id))
            location = ["moves", kind, str(index), "id"]
            if not isinstance(record, dict):
                errors.append({"loc": location, "message": f"{noun} {entry.id} does not exist in this lab"})
                continue
            if entry.id in seen:
                errors.append({"loc": location, "message": f"{noun} {entry.id} is listed twice"})
                continue
            seen.add(entry.id)
            if kind == "networks" and record.get("implicit"):
                errors.append({"loc": location, "message": f"network {entry.id} is a hidden bridge the canvas does not show"})
                continue
            name = str(record.get("name") or f"{noun} {entry.id}")
            origin = {"left": _coordinate(record.get("left")), "top": _coordinate(record.get("top"))}
            destination = {"left": entry.left, "top": entry.top}
            if origin == destination:
                unchanged.append({"kind": noun, "id": entry.id, "name": name})
            else:
                moved[kind].append({"id": entry.id, "name": name, "from": origin, "to": destination})

    collect("nodes", moves.nodes)
    collect("networks", moves.networks)
    if errors:
        messages = [str(error["message"]) for error in errors]
        raise DesignRejected(
            "The proposed moves are not valid — " + "; ".join(messages[:4]) + (f" (+{len(messages) - 4} more)" if len(messages) > 4 else ""),
            errors,
        )
    if not moved["nodes"] and not moved["networks"]:
        raise DesignRejected("Every position in the proposal matches the current layout, so nothing would move.")

    meta = data.get("meta") if isinstance(data.get("meta"), dict) else {}
    lab_id = str(data.get("id") or "")
    revision = _revision(data)
    lab_name = str(meta.get("name") or scoped)
    lines = [f'  lab "{lab_name}" ({scoped}) at revision {revision} — positions only']
    for node in moved["nodes"]:
        lines.append(f'- node {node["name"]} (id {node["id"]}) at {node["from"]["left"]},{node["from"]["top"]}')
        lines.append(f'+ node {node["name"]} (id {node["id"]}) at {node["to"]["left"]},{node["to"]["top"]}')
    for network in moved["networks"]:
        lines.append(f'- network "{network["name"]}" (id {network["id"]}) at {network["from"]["left"]},{network["from"]["top"]}')
        lines.append(f'+ network "{network["name"]}" (id {network["id"]}) at {network["to"]["left"]},{network["to"]["top"]}')
    if unchanged:
        lines.append("  already in place: " + ", ".join(str(entry["name"]) for entry in unchanged))
    lines.append(
        f"  {_count(len(moved['nodes']), 'node')} and {_count(len(moved['networks']), 'network')} moved"
        " · nothing added, removed, renamed or connected"
    )
    positions = {
        kind: [{"id": entry["id"], **entry["to"]} for entry in moved[kind]] for kind in ("nodes", "networks")
    }
    preview = {
        "kind": KIND_LAYOUT,
        "target": {
            "kind": "lab", "path": "/" + scoped, "name": lab_name, "lab_id": lab_id, "revision": revision,
        },
        "moves": moved,
        "unchanged": unchanged,
        "text": _diff_text(lines),
    }
    return lab_id, revision, positions, preview


def _proposal_errors(message: str) -> list[dict]:
    """An indexed refusal of the edit operation, such as ``add.links[0]: …``."""
    return [{"loc": ["edits"], "message": message}]


def _pin_removals(changes: dict, data: dict) -> dict:
    """Give each proposed link removal the endpoints the reviewed lab has.

    The shared operation refuses a removal whose identity differs from the lab,
    so a stored plan can only ever remove the connection that was reviewed.
    """
    links = (changes.get("remove") or {}).get("links")
    if not links:
        return changes
    stored = {str(link.get("id")): link for link in data.get("links") or [] if isinstance(link, dict)}
    pinned = []
    for index, entry in enumerate(links):
        link = stored.get(entry["link_id"])
        if link is None:
            raise DesignRejected(
                f"The proposed edits are not valid — remove.links[{index}]: the lab has no link {entry['link_id']}",
                _proposal_errors(f"remove.links[{index}]: the lab has no link {entry['link_id']}"),
            )
        pinned.append({
            "link_id": entry["link_id"],
            **{
                side: {
                    key: value for key, value in (link.get(side) or {}).items()
                    if key in ("node_id", "interface_index", "network_id")
                }
                for side in ("from", "to")
            },
        })
    return {**changes, "remove": {**changes["remove"], "links": pinned}}


def _unpinned(batch: dict) -> dict:
    """A stored batch as the changes it was drafted from: without the server's lab binding."""
    return {key: value for key, value in batch.items() if not key.startswith("expected_")}


def _edit_batch(changes: dict, lab_id: str, revision: int) -> lab_edits.LabEditBatch:
    """The typed batch for ``changes``, bound by the server to one lab and revision."""
    pinned = {**changes, "expected_revision": revision}
    if lab_id:
        pinned["expected_lab_id"] = lab_id
    return lab_edits.LabEditBatch.model_validate(pinned)


def _stored_batch(batch: lab_edits.LabEditBatch) -> dict:
    """Exactly the fields that were set, so a replay has the same request digest."""
    return json.loads(json.dumps(batch.model_dump(by_alias=True, exclude_unset=True), allow_nan=False))


def _node_card(node: dict) -> dict:
    interfaces = node.get("interfaces") or []
    return {
        "id": int(node["id"]), "name": str(node.get("name") or ""), "type": node.get("type"),
        "template": node.get("template"), "image": node.get("image"),
        "cpu": node.get("cpu"), "ram": node.get("ram"),
        "left": _coordinate(node.get("left")), "top": _coordinate(node.get("top")),
        "interface_count": len(interfaces),
    }


def _network_card(network: dict) -> dict:
    return {
        "id": int(network["id"]), "name": str(network.get("name") or ""), "type": network.get("type"),
        "left": _coordinate(network.get("left")), "top": _coordinate(network.get("top")),
    }


def _link_end(data: dict, endpoint: dict, added: dict[str, set[int]]) -> dict:
    """One side of a connection as the review and the canvas overlay show it."""
    kind = "node" if endpoint.get("node_id") is not None else "network"
    target = int(endpoint[f"{kind}_id"])
    record = (data.get(f"{kind}s") or {}).get(str(target)) or {}
    implicit = kind == "network" and bool(record.get("implicit"))
    name = str(record.get("name") or (f"hidden bridge {target}" if implicit else f"{kind} {target}"))
    view = {
        "kind": kind, "id": target, "name": name, "new": target in added[kind],
        "left": _coordinate(record.get("left")), "top": _coordinate(record.get("top")),
        "interface_index": None, "label": f'"{name}"', "implicit": implicit,
    }
    if kind == "node":
        index = endpoint.get("interface_index")
        interface = next(
            (item.get("name") for item in record.get("interfaces") or []
             if isinstance(item, dict) and item.get("index") == index),
            None,
        )
        view["interface_index"] = index
        view["label"] = f"{name} {interface or f'interface {index}'}"
    return view


def _removed_review(removed: dict, live: dict) -> dict:
    """What the batch takes away, described from the lab as it is now."""
    nothing: dict[str, set[int]] = {"node": set(), "network": set()}
    nodes = [_node_card(live["nodes"][str(entry["id"])]) for entry in removed.get("nodes") or []]
    networks = []
    for entry in removed.get("networks") or []:
        card = _network_card(live["networks"][str(entry["id"])])
        card["implicit"] = bool(entry.get("implicit"))
        networks.append(card)
    links = []
    for entry in removed.get("links") or []:
        ends = [_link_end(live, entry[side], nothing) for side in ("from", "to")]
        links.append({
            "id": str(entry["id"]), "from": ends[0], "to": ends[1],
            "label": f"{ends[0]['label']} ↔ {ends[1]['label']}",
        })
    return {"nodes": nodes, "networks": networks, "links": links}


def _edit_preview(
    batch: lab_edits.LabEditBatch, candidate: dict, result: dict, live: dict, scoped: str,
) -> dict:
    """The structured and text review of a drafted batch: exactly what apply saves.

    Raises ``DesignRejected`` for a batch that would change nothing.
    """
    diff, refs = result["diff"], result["refs"]
    node_ids = [int(value) for value in diff["added"]["nodes"]]
    network_ids = [int(value) for value in diff["added"]["networks"]]
    added = {"node": set(node_ids), "network": set(network_ids)}
    nodes = [_node_card(candidate["nodes"][str(node_id)]) for node_id in node_ids]
    networks = [_network_card(candidate["networks"][str(network_id)]) for network_id in network_ids]
    node_ref = {node_id: ref for ref, node_id in refs["nodes"].items()}
    network_ref = {network_id: ref for ref, network_id in refs["networks"].items()}
    for card in nodes:
        card["ref"] = node_ref.get(card["id"])
    for card in networks:
        card["ref"] = network_ref.get(card["id"])

    links = []
    for spec in batch.add.links:
        ends = []
        for side in (spec.from_, spec.to):
            data = side.model_dump(exclude_none=True)
            if "node" in data:
                data["node_id"] = refs["nodes"][data.pop("node")]
            if "network" in data:
                data["network_id"] = refs["networks"][data.pop("network")]
            ends.append(_link_end(candidate, data, added))
        ids = [str(value) for value in refs["links"][spec.ref]]
        links.append({
            "id": ids[0], "ids": ids, "ref": spec.ref, "from": ends[0], "to": ends[1],
            "label": f"{ends[0]['label']} ↔ {ends[1]['label']}",
        })

    renamed = []
    for change in diff["renamed"]:
        record = candidate[f"{change['kind']}s"][str(change["id"])]
        renamed.append({
            "kind": change["kind"], "id": change["id"], "from": change["from"], "to": change["to"],
            "left": _coordinate(record.get("left")), "top": _coordinate(record.get("top")),
        })
    removed = _removed_review(diff.get("removed") or {}, live)
    removals = sum(len(entries) for entries in removed.values())
    if not (nodes or networks or links or renamed or removals):
        raise DesignRejected("The proposal matches the lab as it is, so nothing would change.")

    meta = live.get("meta") if isinstance(live.get("meta"), dict) else {}
    lab_name = str(meta.get("name") or scoped)
    revision = batch.expected_revision
    resources, totals = result["resources"], result["lab_resources"]
    lines = [f'  lab "{lab_name}" ({scoped}) at revision {revision}']
    for link in removed["links"]:
        lines.append(f"- link {link['label']} (id {link['id']})")
    for node in removed["nodes"]:
        lines.append(f"- node {node['name']} (id {node['id']}, {node['type']} {node['template']} / {node['image']})")
    for network in removed["networks"]:
        hidden = ", hidden bridge of a node-to-node connection" if network["implicit"] else ""
        lines.append(f"- network \"{network['name']}\" (id {network['id']}{hidden})")
    for node in nodes:
        lines.append(
            f"+ node {node['name']} ({node['type']} {node['template']} / {node['image']}, "
            f"{node['cpu']} vCPU, {node['ram']} MB, {node['interface_count']} interfaces) at {node['left']},{node['top']}"
        )
    for network in networks:
        lines.append(f"+ network \"{network['name']}\" ({network['type']}) at {network['left']},{network['top']}")
    for link in links:
        lines.append(f"+ link {link['label']}")
    for change in renamed:
        lines.append(f"- {change['kind']} \"{change['from']}\" (id {change['id']})")
        lines.append(f"+ {change['kind']} \"{change['to']}\" (id {change['id']})")
    lines.append(
        f"  adds {_count(len(nodes), 'node')}, {_count(len(networks), 'network')} and {_count(len(links), 'link')}"
        f" · renames {len(renamed)}"
    )
    lines.append(
        f"  removes {_count(len(removed['nodes']), 'node')}, {_count(len(removed['networks']), 'network')}"
        f" and {_count(len(removed['links']), 'link record')}"
        if removals else "  removes nothing"
    )
    lines.append(
        f"  resources added: {resources['cpu']} vCPU, {resources['ram_mb']} MB"
        f" · lab total: {totals['cpu']} vCPU, {totals['ram_mb']} MB"
    )
    if nodes or links:
        lines.append("  new nodes are saved stopped; host networking is set up when an affected node next starts")
    return {
        "kind": KIND_EDIT,
        "target": {
            "kind": "lab", "path": "/" + scoped, "name": lab_name,
            "lab_id": str(live.get("id") or ""), "revision": revision,
        },
        "diff": {
            "added": {"nodes": nodes, "networks": networks, "links": links},
            "removed": removed,
            "renamed": renamed,
        },
        "destructive": bool(removals),
        "resources": resources,
        "lab_resources": totals,
        "text": _diff_text(lines),
    }


def _stored_positions(plan: Plan) -> model.Moves:
    """The plan's stored positions as the typed proposal they came from."""
    positions = plan.positions or {}
    return model.Moves(
        nodes=[model.MovePosition(**entry) for entry in positions.get("nodes") or []],
        networks=[model.MovePosition(**entry) for entry in positions.get("networks") or []],
    )


# ---------------------------------------------------------------------------
# Service
# ---------------------------------------------------------------------------


class LabAssistantService:
    def __init__(
        self,
        *,
        complete=model.stream_completion,
        complete_tools=model.complete_with_tools,
        probe_tools=model.probe_tool_support,
        catalog=_placeable_catalog,
        open_db=_session,
        settings=get_settings,
    ) -> None:
        self._complete = complete
        self._complete_tools = complete_tools
        self._probe_tools = probe_tools
        self._catalog = catalog
        self._open_db = open_db
        self._settings = settings
        self._conversations: dict[str, Conversation] = {}
        self._plans: dict[str, Plan] = {}
        self._turns: dict[str, Turn] = {}
        self._usage = UsageLedger()
        self._audit_tasks: set[asyncio.Task] = set()
        # (endpoint, model) pairs known to refuse tool definitions, and until when (monotonic).
        self._tools_unsupported: dict[tuple[str, str], float] = {}

    # -- settings ----------------------------------------------------------

    def _require_enabled(self) -> Any:
        settings = self._settings()
        if not getattr(settings, "LAB_ASSISTANT_ENABLED", False):
            raise AssistantRefusal(404, "assistant_disabled", "The lab assistant is turned off on this instance.")
        return settings

    @staticmethod
    def _resolve_api_key(settings: Any) -> str:
        base_dir = getattr(settings, "BASE_DATA_DIR", None)
        if base_dir is not None:
            vault_key = secret_vault.get_secret("lab_assistant_api_key", base_dir)
            if vault_key:
                return vault_key
        return str(getattr(settings, "LAB_ASSISTANT_API_KEY", "") or "").strip()

    def _provider(self, settings: Any) -> model.ProviderSettings | None:
        preset = providers.get_preset(getattr(settings, "LAB_ASSISTANT_PROVIDER", ""))
        protocol = getattr(settings, "LAB_ASSISTANT_PROTOCOL", "") or (preset.protocol if preset else "openai_compat")
        temperature = getattr(settings, "LAB_ASSISTANT_TEMPERATURE", 0.2)
        max_tokens = getattr(settings, "LAB_ASSISTANT_MAX_TOKENS", model.MAX_OUTPUT_TOKENS)
        extra_headers = preset.extra_headers if preset else ()
        api_key = self._resolve_api_key(settings)
        try:
            return model.configured_provider(
                settings.LAB_ASSISTANT_BASE_URL,
                settings.LAB_ASSISTANT_MODEL,
                api_key,
                protocol=protocol,
                temperature=temperature,
                max_tokens=max_tokens,
                extra_headers=extra_headers,
            )
        except ValueError:
            return None

    def _require_configured(self) -> model.ProviderSettings:
        provider = self._provider(self._require_enabled())
        if provider is None:
            raise AssistantRefusal(
                503, "assistant_unconfigured",
                "The lab assistant has no usable model endpoint configured (LAB_ASSISTANT_BASE_URL and LAB_ASSISTANT_MODEL).",
            )
        return provider

    def _usage_view(self, user: str) -> dict:
        limit = int(self._settings().LAB_ASSISTANT_DAILY_LIMIT)
        used, reserved = self._usage.used(user), self._usage.reserved(user)
        unlimited = limit < 0
        return {
            "limit": limit,
            "used": used,
            "reserved": reserved,
            "remaining": None if unlimited else max(0, limit - used - reserved),
            "unlimited": unlimited,
        }

    @staticmethod
    def _tools_view(settings: Any) -> dict:
        return {
            "enabled": bool(getattr(settings, "LAB_ASSISTANT_TOOLS_ENABLED", True)),
            "modes": list(agent.MODE_TOOLS),
            "max_tool_calls": agent.clamp_max_tool_calls(getattr(settings, "LAB_ASSISTANT_MAX_TOOL_CALLS", 24)),
            "console": bool(getattr(settings, "LAB_ASSISTANT_CONSOLE_ENABLED", False)),
        }

    @staticmethod
    def _limits_view() -> dict:
        return {
            "max_request_chars": model.MAX_REQUEST_CHARS,
            "max_turns_per_conversation": MAX_TURNS_PER_CONVERSATION,
            "max_active_per_user": MAX_ACTIVE_PER_USER,
        }

    def _active_runs(self, user: str | None = None) -> int:
        return sum(
            1 for turn in self._turns.values()
            if turn.status == TURN_RUNNING and (user is None or turn.user == user)
        )

    # -- access to labs ------------------------------------------------------

    def _scoped_target(self, user: UserRead, lab: str | None, credential: Any) -> str | None:
        """Canonical path of the lab the user selected, or None for no lab."""
        from app.routers.labs import _scoped_lab_path

        if lab is None or not str(lab).strip():
            return None
        try:
            scoped = _normalize_relative_lab_path(_scoped_lab_path(user, lab, treat_as_absolute=True))
        except PermissionError:
            raise AssistantRefusal(403, "access_denied", "Access denied.") from None
        except ValueError:
            raise AssistantRefusal(422, "invalid_request", "Invalid lab path.") from None
        if credential is not None and not credential.permits_lab(scoped):
            raise AssistantRefusal(403, "access_denied", "Access denied.")
        if not LabService.file_exists(scoped):
            raise AssistantRefusal(404, "lab_not_found", "Lab does not exist.")
        return scoped

    @staticmethod
    def _read_lab(scoped: str) -> dict:
        try:
            return LabService.read_lab_json_static(scoped)
        except FileNotFoundError:
            raise AssistantRefusal(404, "lab_not_found", "Lab does not exist.") from None
        except (OSError, ValueError):
            raise AssistantRefusal(422, "lab_unreadable", "The lab could not be read.") from None

    @staticmethod
    def _target_view(scoped: str | None, data: dict | None = None) -> dict:
        if scoped is None:
            return {"kind": "none"}
        view: dict[str, Any] = {"kind": "lab", "path": "/" + scoped}
        if data is not None:
            meta = data.get("meta") or {}
            view["name"] = meta.get("name") or scoped
            view["revision"] = meta.get("revision")
        return view

    # -- retention -----------------------------------------------------------

    def _purge(self) -> None:
        now = _now()
        for turn_id, turn in list(self._turns.items()):
            if turn.status != TURN_RUNNING and turn.finished_at is not None and now - turn.finished_at > FINISHED_TURN_RETENTION_SECONDS:
                del self._turns[turn_id]
        for plan_id, plan in list(self._plans.items()):
            if plan.status == PLAN_PROPOSED and now > plan.expires_at:
                plan.status = PLAN_EXPIRED
                self._detach_plan(plan)
            # An expired plan stays reachable for a while so a late apply gets
            # a precise ``plan_expired`` instead of a bare ``not_found``.
            # Recovery extends ``expires_at``; a running apply is never dropped.
            retain_until = max(plan.created_at + PLAN_TTL_SECONDS, plan.expires_at) + FINISHED_TURN_RETENTION_SECONDS
            if plan.status not in (PLAN_PROPOSED, PLAN_APPLYING) and now > retain_until:
                self._detach_plan(plan)
                del self._plans[plan_id]
        for conversation_id, conversation in list(self._conversations.items()):
            plan = self._plans.get(conversation.plan_id) if conversation.plan_id else None
            keep = conversation.active_turn_id in self._turns or plan is not None
            if not keep and now - conversation.updated_at > CONVERSATION_TTL_SECONDS:
                del self._conversations[conversation_id]
        while len(self._conversations) > MAX_CONVERSATIONS:
            oldest = min(self._conversations.values(), key=lambda entry: entry.updated_at)
            if oldest.active_turn_id in self._turns:
                break
            for plan_id, plan in list(self._plans.items()):
                if plan.conversation_id == oldest.id:
                    del self._plans[plan_id]
            del self._conversations[oldest.id]

    def _detach_plan(self, plan: Plan) -> None:
        """The plan's conversation no longer offers it."""
        conversation = self._conversations.get(plan.conversation_id)
        if conversation is not None:
            if conversation.plan_id == plan.id:
                conversation.plan_id = None
            conversation.updated_at = _now()

    # -- conversations -------------------------------------------------------

    def _conversation(self, conversation_id: str, user: str, lab: str | None) -> Conversation:
        conversation = self._conversations.get(conversation_id)
        if conversation is None or conversation.user != user:
            raise AssistantRefusal(404, "not_found", "That conversation is no longer available.")
        if lab is not None and conversation.lab != lab:
            raise AssistantRefusal(422, "invalid_request", "That conversation belongs to another lab.")
        conversation.updated_at = _now()
        return conversation

    def conversation(self, user: UserRead, conversation_id: str) -> dict:
        self._require_enabled()
        self._purge()
        conversation = self._conversation(conversation_id, user.username, None)
        data = None
        if conversation.lab is not None:
            try:
                data = self._read_lab(conversation.lab)
            except AssistantRefusal:
                data = None
        plan = self._plans.get(conversation.plan_id) if conversation.plan_id else None
        return {
            "id": conversation.id,
            "target": self._target_view(conversation.lab, data),
            "messages": [self._message_view(message) for message in conversation.messages],
            "plan": self._plan_view(plan) if plan is not None else None,
            "mode": conversation.mode,
            "active_turn_id": conversation.active_turn_id if conversation.active_turn_id in self._turns else None,
            "turns_used": conversation.turns,
            "max_turns": MAX_TURNS_PER_CONVERSATION,
            "usage": self._usage_view(user.username),
            "limits": self._limits_view(),
        }

    @staticmethod
    def _message_view(message: Message) -> dict:
        view: dict[str, Any] = {"id": message.id, "role": message.role, "text": message.text, "at": _iso(message.at)}
        if message.design_error is not None:
            view["design_error"] = message.design_error
        if message.steps:
            view["steps"] = message.steps
        return view

    # -- status --------------------------------------------------------------

    async def status(self, user: UserRead, lab: str | None, credential: Any = None) -> dict:
        """What the user needs to know before sending anything."""
        settings = self._settings()
        if not getattr(settings, "LAB_ASSISTANT_ENABLED", False):
            return {"enabled": False, "configured": False, "provider": None, "usage": None, "active_requests": 0,
                    "limits": self._limits_view(), "can_send": False, "blocked_reason": "assistant_disabled",
                    "target": None, "tools": self._tools_view(settings)}
        provider = self._provider(settings)
        usage = self._usage_view(user.username)
        blocked = None
        if provider is None:
            blocked = "assistant_unconfigured"
        elif not usage["unlimited"] and (usage["remaining"] or 0) < MIN_RESERVATION_TOKENS:
            blocked = "usage_limit"
        elif self._active_runs(user.username) >= MAX_ACTIVE_PER_USER:
            blocked = "busy"
        target = None
        if lab is not None and str(lab).strip():
            scoped = self._scoped_target(user, lab, credential)
            target = self._target_view(scoped, await asyncio.to_thread(self._read_lab, scoped))
        return {
            "enabled": True,
            "configured": provider is not None,
            # Where the request will go, shown before anything is sent.
            "provider": {"url": model.provider_display_url(settings.LAB_ASSISTANT_BASE_URL), "model": provider.model}
            if provider is not None else None,
            "usage": usage,
            "active_requests": self._active_runs(),
            "limits": self._limits_view(),
            "can_send": blocked is None,
            "blocked_reason": blocked,
            "target": target,
            "tools": self._tools_view(settings),
        }

    # -- turns ---------------------------------------------------------------

    async def start_turn(
        self,
        user: UserRead,
        message: str,
        *,
        conversation_id: str | None = None,
        lab: str | None = None,
        credential: Any = None,
        mode: str = agent.MODE_OBSERVE,
        app: Any = None,
    ) -> dict:
        self._require_configured()
        if mode not in agent.MODE_TOOLS:
            raise AssistantRefusal(422, "invalid_request", "That assistant mode does not exist.")
        text = (message or "").strip()
        if not text:
            raise AssistantRefusal(422, "invalid_request", "Type a request first.")
        if len(text) > model.MAX_REQUEST_CHARS:
            raise AssistantRefusal(422, "invalid_request", f"Keep the request under {model.MAX_REQUEST_CHARS} characters.")
        target = self._scoped_target(user, lab, credential)
        self._purge()
        existing = self._conversations.get(conversation_id) if conversation_id else None
        # A conversation stays about the lab it started with.
        if existing is not None and existing.user == user.username and target is None:
            target = existing.lab
        conversation = (
            self._conversation(conversation_id, user.username, target) if conversation_id
            else self._new_conversation(user.username, target, mode)
        )
        if conversation.active_turn_id in self._turns:
            raise AssistantRefusal(429, "busy", "Wait for the current answer to finish.")
        if conversation.turns >= MAX_TURNS_PER_CONVERSATION:
            raise AssistantRefusal(409, "turn_limit", "This conversation reached its turn limit. Start a new one.")
        if self._active_runs(user.username) >= MAX_ACTIVE_PER_USER:
            raise AssistantRefusal(429, "busy", "You already have a request in progress.")
        if self._active_runs() >= MAX_ACTIVE_RUNS:
            raise AssistantRefusal(429, "busy", "The assistant is busy. Try again shortly.")
        usage = self._usage_view(user.username)
        if not usage["unlimited"] and (usage["remaining"] or 0) < MIN_RESERVATION_TOKENS:
            raise AssistantRefusal(429, "usage_limit", "You reached today's assistant usage limit.")

        now = _now()
        conversation.messages.append(Message(id=secrets.token_hex(8), role=ROLE_USER, text=text, at=now))
        conversation.updated_at = now
        conversation.turns += 1
        turn = Turn(
            id=secrets.token_hex(16), principal=user, conversation_id=conversation.id, lab=conversation.lab,
            credential=credential, created_at=now, request_chars=len(text), last_progress_at=now, app=app,
        )
        self._turns[turn.id] = turn
        conversation.active_turn_id = turn.id
        self._emit(turn, "accepted", {"turn_id": turn.id, "conversation_id": conversation.id})
        turn.task = asyncio.create_task(self._run_turn(turn, conversation, text), name=f"lab-assistant-{turn.id}")
        return self._turn_view(turn)

    def _new_conversation(self, user: str, lab: str | None, mode: str = agent.MODE_OBSERVE) -> Conversation:
        now = _now()
        conversation = Conversation(
            id=secrets.token_hex(16), user=user, lab=lab, created_at=now, updated_at=now, mode=mode,
        )
        self._conversations[conversation.id] = conversation
        return conversation

    def _get_turn(self, user: UserRead, turn_id: str) -> Turn:
        turn = self._turns.get(turn_id)
        if turn is None or turn.user != user.username:
            raise AssistantRefusal(404, "not_found", "That request is no longer available.")
        return turn

    async def cancel_turn(self, user: UserRead, turn_id: str) -> dict:
        self._require_enabled()
        turn = self._get_turn(user, turn_id)
        if turn.status == TURN_RUNNING and turn.task is not None and not turn.task.done():
            turn.task.cancel()
            # Let the cancellation settle so the reply already reports it.
            await asyncio.wait({turn.task}, timeout=2.0)
        return self._turn_view(turn)

    def turn(self, user: UserRead, turn_id: str) -> dict:
        self._require_enabled()
        return self._turn_view(self._get_turn(user, turn_id))

    def _turn_view(self, turn: Turn) -> dict:
        return {
            "id": turn.id,
            "conversation_id": turn.conversation_id,
            "status": turn.status,
            "reason": turn.reason,
            "message": turn.message,
            "reply": turn.reply,
            "plan_id": turn.plan_id,
            "design_error": turn.design_error,
            "usage": turn.usage,
            "steps": [dict(step) for step in turn.steps],
            "created_at": _iso(turn.created_at),
            "finished_at": _iso(turn.finished_at),
        }

    def _emit(self, turn: Turn, event: str, data: Any) -> None:
        turn.seq += 1
        turn.journal.append((turn.seq, event, json.dumps(data, ensure_ascii=False)))
        turn.updated.set()

    async def events(self, user: UserRead, turn_id: str, last_event_id: int | None = None):
        """Server-sent events of one turn, replaying from ``last_event_id``."""
        self._require_enabled()
        turn = self._get_turn(user, turn_id)
        cursor = int(last_event_id or 0)
        oldest = turn.journal[0][0] if turn.journal else turn.seq + 1
        if cursor and (cursor < oldest - 1 or cursor > turn.seq):
            # The client missed more than the journal retains: start over from
            # a snapshot, then send everything still retained.
            cursor = max(0, oldest - 1)
            yield self._sse(cursor, "reset", self._turn_view(turn))
        while True:
            turn.updated.clear()
            pending = [entry for entry in turn.journal if entry[0] > cursor]
            if pending:
                for seq, event, data in pending:
                    cursor = seq
                    yield self._sse(seq, event, data)
                continue
            # Return only once everything up to the current sequence was sent.
            if turn.status != TURN_RUNNING:
                return
            try:
                await asyncio.wait_for(turn.updated.wait(), HEARTBEAT_SECONDS)
            except (asyncio.TimeoutError, TimeoutError):
                yield ": keep-alive\n\n"

    @staticmethod
    def _sse(seq: int, event: str, data: Any) -> str:
        payload = data if isinstance(data, str) else json.dumps(data, ensure_ascii=False)
        return f"id: {seq}\nevent: {event}\ndata: {payload}\n\n"

    # -- one turn ------------------------------------------------------------

    async def _run_turn(self, turn: Turn, conversation: Conversation, text: str) -> None:
        try:
            await self._execute_turn(turn, conversation, text)
        except asyncio.CancelledError:
            self._fail(turn, "cancelled", "The request was cancelled.")
            raise
        except AssistantRefusal as exc:
            self._fail(turn, exc.reason, exc.message)
        except model.ProviderError as exc:
            self._fail(turn, exc.reason, exc.message)
        except Exception:
            logger.exception("lab assistant turn %s failed unexpectedly", turn.id)
            self._fail(turn, "internal_error", "The request ended because of an unexpected server error.")
        finally:
            self._finish_turn(turn, conversation)

    def _finish_turn(self, turn: Turn, conversation: Conversation) -> None:
        self._fail(turn, "internal_error", "The request ended without a result.")
        turn.finished_at = turn.finished_at or _now()
        if conversation.active_turn_id == turn.id:
            conversation.active_turn_id = None
        conversation.updated_at = _now()
        self._schedule_audit(turn, conversation)

    def _succeed(self, turn: Turn) -> None:
        """Close a turn as succeeded: the ``done`` event precedes the status."""
        if turn.status != TURN_RUNNING:
            return
        self._emit(turn, "done", {"status": TURN_SUCCEEDED})
        turn.status = TURN_SUCCEEDED

    def _fail(self, turn: Turn, reason: str, message: str) -> None:
        if turn.status != TURN_RUNNING:
            return
        status = TURN_CANCELLED if reason == "cancelled" else TURN_FAILED
        self._emit(turn, "done", {"status": status, "reason": reason, "message": message})
        turn.status, turn.reason, turn.message = status, reason, message

    def _schedule_audit(self, turn: Turn, conversation: Conversation) -> None:
        task = asyncio.create_task(self._audit_turn(turn, conversation))
        self._audit_tasks.add(task)
        task.add_done_callback(self._audit_tasks.discard)

    async def _audit_turn(self, turn: Turn, conversation: Conversation) -> None:
        # Metadata only: never the request text, the reply or lab contents.
        usage = turn.usage or {}
        try:
            await audit_service.record(
                "assistant.request",
                actor=turn.user,
                target_type="lab",
                target_id="/" + turn.lab if turn.lab else None,
                lab_path="/" + turn.lab if turn.lab else None,
                detail={
                    "turn_id": turn.id,
                    "conversation_id": conversation.id,
                    "outcome": turn.status,
                    "reason": turn.reason,
                    "plan_id": turn.plan_id,
                    "model": (self._settings().LAB_ASSISTANT_MODEL or "").strip(),
                    "prompt_tokens": usage.get("prompt_tokens"),
                    "completion_tokens": usage.get("completion_tokens"),
                    "usage_estimated": usage.get("estimated"),
                    "request_chars": turn.request_chars,
                    "duration": round((turn.finished_at or _now()) - turn.created_at, 1),
                },
            )
        except Exception:  # noqa: BLE001 — the audit writer must never fail a turn
            logger.exception("lab assistant turn %s: audit write failed", turn.id)

    async def _execute_turn(self, turn: Turn, conversation: Conversation, text: str) -> None:
        provider = self._require_configured()
        lab_context = None
        lab_data: dict = {}
        if conversation.lab is not None:
            lab_data = await asyncio.to_thread(self._read_lab, conversation.lab)
            lab_context = model.bounded_lab_context(lab_data)
        try:
            snapshot = await self._catalog()
        except Exception:
            logger.exception("lab assistant turn %s: node catalog unavailable", turn.id)
            raise AssistantRefusal(503, "catalog_unavailable", "The node catalog is unavailable. Try again shortly.") from None
        plan = self._plans.get(conversation.plan_id) if conversation.plan_id else None
        proposal = None
        if plan is not None:
            # The pending proposal, so a follow-up can revise it.
            if plan.kind == KIND_LAYOUT:
                proposal = {"moves": plan.positions}
            elif plan.kind == KIND_EDIT:
                proposal = {"edits": model.bounded_proposal(_unpinned(plan.design))}
            else:
                proposal = model.bounded_proposal(plan.design)
        if self._tools_active():
            if self._tools_known_unsupported(provider):
                self._emit(turn, "notice", self._TOOLS_UNSUPPORTED_NOTICE)
            else:
                node_names = {
                    int(key): str(node.get("name") or "")
                    for key, node in (lab_data.get("nodes") or {}).items()
                    if isinstance(node, dict) and str(key).isdigit()
                }
                history = [
                    {"role": message.role, "content": message.text, "notes": message.step_notes}
                    for message in conversation.messages[:-1]
                ]
                loop = agent.AgentLoop(
                    self, turn, conversation, provider,
                    agent.build_agent_messages(
                        lab=lab_context,
                        open_lab_path="/" + conversation.lab if conversation.lab else None,
                        catalog=model.bounded_catalog_context(snapshot),
                        proposal=proposal,
                        rejected=conversation.rejected,
                        history=history,
                        request=text,
                        console=agent.console_available(self._settings(), conversation.lab, turn.principal),
                    ),
                    node_names=node_names,
                )
                try:
                    await loop.run()
                    return
                except agent.ToolsUnsupported as unsupported:
                    # The endpoint cannot take tools and nothing ran: answer as a single-shot request. Remember only
                    # when a minimal tool request was refused too; an unanswered probe falls back for this turn alone.
                    if unsupported.confirmed:
                        self._tools_unsupported[(provider.url, provider.model)] = (
                            time.monotonic() + TOOLS_UNSUPPORTED_TTL_SECONDS
                        )
                    self._emit(turn, "notice", self._TOOLS_UNSUPPORTED_NOTICE)
        messages = model.build_messages(
            lab=lab_context,
            catalog=model.bounded_catalog_context(snapshot),
            proposal=proposal,
            rejected=conversation.rejected,
            history=[{"role": message.role, "content": message.text} for message in conversation.messages[:-1]],
            request=text,
        )

        prompt_estimate = model.estimate_tokens(json.dumps(messages, ensure_ascii=False))
        max_output = provider.max_tokens
        reserved = prompt_estimate + max_output
        usage = self._usage_view(turn.user)
        if not usage["unlimited"] and (usage["remaining"] or 0) < reserved:
            self._fail(turn, "usage_limit", "This request needs more tokens than remain of today's assistant usage.")
            return
        self._usage.reserve(turn.user, reserved)
        completion = None
        received_before = turn.received_chars
        complete_kwargs: dict[str, Any] = {
            "base_url": provider.url,
            "model": provider.model,
            "api_key": provider.api_key,
            "messages": messages,
            "max_tokens": max_output,
            "on_text": lambda delta: self._received(turn, len(delta)),
        }
        if self._complete is model.stream_completion:
            complete_kwargs["protocol"] = provider.protocol
            complete_kwargs["temperature"] = provider.temperature
            complete_kwargs["extra_headers"] = provider.extra_headers
        try:
            completion = await asyncio.wait_for(
                self._complete(**complete_kwargs),
                model.TURN_TIMEOUT_SECONDS,
            )
        except model.ProviderError as exc:
            completion = exc.completion
            raise
        except (asyncio.TimeoutError, TimeoutError):
            raise model.ProviderError("timeout", "The model did not answer in time.") from None
        finally:
            # Settle on completion, failure and cancellation alike.
            used = self._settled_usage(completion, prompt_estimate, turn.received_chars - received_before, max_output)
            self._add_usage(turn, used)
            self._usage.settle(turn.user, reserved, used["total"])
        self._emit(turn, "usage", {"turn": turn.usage, "today": self._usage_view(turn.user)})

        reply, design, moves, edits = model.parse_reply(completion.text)
        entry = Message(id=secrets.token_hex(8), role=ROLE_ASSISTANT, text=reply, at=_now())
        conversation.messages.append(entry)
        turn.reply = reply
        proposed = next(
            ((subject, value, create) for subject, value, create in (
                ("design", design, self._create_plan),
                ("moves", moves, self._create_layout_plan),
                ("edits", edits, self._create_edit_plan),
            ) if value is not None),
            None,
        )
        if proposed is not None:
            # One thing at a time: a new lab, positions, or changes in the open lab.
            subject, value, create = proposed
            try:
                plan = await create(turn, conversation, value)
            except DesignRejected as exc:
                conversation.rejected = {subject: value, "errors": exc.errors}
                entry.text = reply or exc.message
                entry.design_error = turn.design_error = exc.errors
                self._emit(turn, "message", {"message": self._message_view(entry)})
                self._emit(turn, "design_error", {"errors": exc.errors, "message": exc.message})
                self._succeed(turn)
                return
            conversation.rejected = None
            conversation.plan_id = plan.id
            turn.plan_id = plan.id
        self._emit(turn, "message", {"message": self._message_view(entry)})
        if turn.plan_id and turn.plan_id in self._plans:
            self._emit(turn, "plan", {"plan": self._plan_view(self._plans[turn.plan_id])})
        self._succeed(turn)

    _TOOLS_UNSUPPORTED_NOTICE = {
        "reason": "tools_unsupported",
        "message": "The model endpoint does not accept tool calls, so this answer is not based on reading the lab with tools.",
    }

    def _tools_known_unsupported(self, provider: model.ProviderSettings) -> bool:
        key = (provider.url, provider.model)
        until = self._tools_unsupported.get(key)
        if until is None:
            return False
        if time.monotonic() >= until:
            del self._tools_unsupported[key]
            return False
        return True

    def forget_tools_unsupported(self) -> None:
        """Try tools again on the next turn (the endpoint or model settings may have changed)."""
        self._tools_unsupported.clear()

    def _add_usage(self, turn: Turn, used: dict) -> None:
        """Add one model call's usage to the turn's total."""
        previous = turn.usage or {"prompt_tokens": 0, "completion_tokens": 0, "total": 0, "estimated": False}
        turn.usage = {
            "prompt_tokens": previous["prompt_tokens"] + used["prompt_tokens"],
            "completion_tokens": previous["completion_tokens"] + used["completion_tokens"],
            "total": previous["total"] + used["total"],
            "estimated": bool(previous["estimated"] or used["estimated"]),
        }

    def _tools_active(self) -> bool:
        """Whether this turn runs the tool loop: enabled in settings, and a completer that can take tools."""
        if not getattr(self._settings(), "LAB_ASSISTANT_TOOLS_ENABLED", True):
            return False
        return self._complete is model.stream_completion or self._complete_tools is not model.complete_with_tools

    @staticmethod
    def _settled_usage(
        completion: model.Completion | None, prompt_estimate: int, received_chars: int, max_output: int,
    ) -> dict:
        """Actual tokens when the provider reported them, otherwise estimates."""
        prompt = completion.prompt_tokens if completion is not None else None
        output = completion.completion_tokens if completion is not None else None
        if prompt is None:
            prompt = prompt_estimate
        if output is None and completion is not None and completion.finish_reason == "length":
            output = max_output
        if output is None:
            output = model.estimate_tokens(completion.text if completion is not None else "x" * received_chars)
        return {
            "prompt_tokens": prompt,
            "completion_tokens": output,
            "total": prompt + output,
            "estimated": completion is None
            or completion.prompt_tokens is None
            or completion.completion_tokens is None,
        }

    def _received(self, turn: Turn, length: int) -> None:
        turn.received_chars += length
        now = _now()
        if turn.progress_events < MAX_PROGRESS_EVENTS and now - turn.last_progress_at >= PROGRESS_INTERVAL_SECONDS:
            turn.progress_events += 1
            turn.last_progress_at = now
            self._emit(
                turn, "progress",
                {"received_chars": turn.received_chars, "elapsed_ms": int((now - turn.created_at) * 1000)},
            )

    # -- plans ---------------------------------------------------------------

    def _supersede(self, conversation: Conversation) -> None:
        """The conversation's pending plan gives way to the one being created."""
        previous = self._plans.get(conversation.plan_id) if conversation.plan_id else None
        if previous is not None and previous.status == PLAN_PROPOSED:
            previous.status = PLAN_SUPERSEDED

    async def _create_plan(self, turn: Turn, conversation: Conversation, design: dict) -> Plan:
        canonical = self._canonical_design(design)
        if any(field in node for node in canonical.get("nodes") or [] for field in _LAUNCH_FIELDS):
            raise DesignRejected("The assistant cannot set launcher overrides (extras) or host placement.")
        filename, validated, topology = await self._validate_design(turn.principal, canonical, turn.credential)
        self._supersede(conversation)
        now = _now()
        plan = Plan(
            id=secrets.token_hex(16),
            user=turn.user,
            conversation_id=conversation.id,
            design=canonical,
            target=filename,
            preview=self._preview(canonical, validated, topology),
            created_at=now,
            expires_at=now + PLAN_TTL_SECONDS,
        )
        self._plans[plan.id] = plan
        return plan

    async def _create_layout_plan(self, turn: Turn, conversation: Conversation, moves: dict) -> Plan:
        """Check proposed positions against the open lab and pin them to what was seen."""
        if conversation.lab is None:
            raise DesignRejected("Positions can only be proposed for the lab the assistant is open in.")
        try:
            parsed = model.Moves.model_validate(moves)
        except ValidationError as exc:
            raise DesignRejected(_validation_message(exc, "moves", "moves"), _validation_errors(exc, "moves")) from None
        # Access is rechecked here, with the principal and credential of the turn.
        scoped = self._scoped_target(turn.principal, conversation.lab, turn.credential)
        data = await asyncio.to_thread(self._read_lab, scoped)
        lab_id, revision, positions, preview = _layout_preview(parsed, data, scoped)
        self._supersede(conversation)
        now = _now()
        plan = Plan(
            id=secrets.token_hex(16),
            user=turn.user,
            conversation_id=conversation.id,
            design={},
            target=scoped,
            preview=preview,
            created_at=now,
            expires_at=now + PLAN_TTL_SECONDS,
            kind=KIND_LAYOUT,
            lab_id=lab_id,
            revision=revision,
            positions=positions,
        )
        self._plans[plan.id] = plan
        return plan

    async def _create_edit_plan(self, turn: Turn, conversation: Conversation, edits: dict) -> Plan:
        """Draft proposed changes against the open lab, writing nothing, and pin them."""
        if conversation.lab is None:
            raise DesignRejected("Changes can only be proposed for the lab the assistant is open in.")
        try:
            parsed = model.ProposedEdits.model_validate(edits)
        except ValidationError as exc:
            raise DesignRejected(_validation_message(exc, "edits", "edits"), _validation_errors(exc, "edits")) from None
        changes = parsed.model_dump(by_alias=True, exclude_unset=True)
        # Access is rechecked here, with the principal and credential of the turn.
        scoped = self._scoped_target(turn.principal, conversation.lab, turn.credential)
        data = await asyncio.to_thread(self._read_lab, scoped)
        stored, preview = await self._draft_edit(turn.principal, scoped, changes, data)
        self._supersede(conversation)
        now = _now()
        plan = Plan(
            id=secrets.token_hex(16),
            user=turn.user,
            conversation_id=conversation.id,
            design=stored,
            target=scoped,
            preview=preview,
            created_at=now,
            expires_at=now + PLAN_TTL_SECONDS,
            kind=KIND_EDIT,
            lab_id=preview["target"]["lab_id"],
            revision=preview["target"]["revision"],
        )
        self._plans[plan.id] = plan
        return plan

    async def _draft_edit(self, user: UserRead, scoped: str, changes: dict, data: dict) -> tuple[dict, dict]:
        """Validate ``changes`` against the snapshot ``data`` with the shared edit
        operation's own checks. Returns the batch to store and its review.
        """
        try:
            batch = _edit_batch(_pin_removals(changes, data), str(data.get("id") or ""), _revision(data))
        except ValidationError as exc:
            raise DesignRejected(_validation_message(exc, "edits", "edits"), _validation_errors(exc, "edits")) from None

        def review(result: dict) -> dict:
            # The same draft again, for the records the review names.
            candidate, _ = lab_edits.draft(batch, data, user=user, filename=scoped)
            return _edit_preview(batch, candidate, result, data, scoped)

        try:
            if batch.remove.count():
                # A removal is checked against where each node lives, as the route does.
                async with self._db() as db:
                    await cluster_service.require_state(db)
            # The shared operation's validate mode: every check apply runs, no write.
            outcome = await lab_edits.validate_edit(scoped, batch, user=user)
            preview = await asyncio.to_thread(review, outcome.result)
        except lab_edits.EditError as exc:
            raise DesignRejected(
                f"The proposed edits are not valid — {exc.message}", _proposal_errors(exc.message)
            ) from None
        except ClusterError as exc:
            raise AssistantRefusal(exc.status, exc.reason, exc.message) from None
        except (HostNetError, HostNetInstanceIdMissing):
            logger.exception("lab assistant: host networking unavailable while drafting edits")
            raise AssistantRefusal(
                503, "host_unavailable", "Host networking could not be verified. Try again shortly."
            ) from None
        return _stored_batch(batch), preview

    @staticmethod
    def _canonical_design(design: dict) -> dict:
        """The design as the build operation will see it: validated, aliases, only set fields."""
        from app.routers import lab_build

        try:
            parsed = lab_build.LabBuild.model_validate(design)
        except ValidationError as exc:
            raise DesignRejected(_validation_message(exc), _validation_errors(exc)) from None
        return json.loads(json.dumps(parsed.model_dump(by_alias=True, exclude_unset=True), allow_nan=False))

    async def _validate_design(self, user: UserRead, design: dict, credential: Any) -> tuple[str, dict, dict]:
        """Run the #439 validate operation on ``design``; return (filename, result, topology)."""
        from app.routers import lab_build

        parsed = lab_build.LabBuild.model_validate(design)
        response = Response()
        async with self._db() as db:
            result = await lab_build.build_lab(
                design=parsed,
                response=response,
                request=CredentialView(credential),
                mode="validate",
                idempotency_key=None,
                current_user=user,
                db=db,
            )
        if isinstance(result, JSONResponse):
            body = json.loads(bytes(result.body))
            raise DesignRejected(str(body.get("message") or "The design was refused."))
        data, _fields = await asyncio.to_thread(lab_build._assemble, parsed, user)
        validated = result.data.model_dump(mode="json")
        return str(validated["lab"]["filename"]), validated, self._topology(data, validated["refs"])

    def _preview(self, design: dict, validated: dict, topology: dict) -> dict:
        """The normalized diff of a new lab: everything in it is an addition."""
        lab = design.get("lab") or {}
        nodes, networks, links = topology["nodes"], topology["networks"], topology["links"]
        visible = [network for network in networks if not network["implicit"]]
        filename = validated["lab"]["filename"]
        lines = [f"+ lab \"{lab.get('name', '')}\" → /{filename}"]
        # Continuation lines of free text stay indented, so none reads as a change.
        for key, label in (("description", "description"), ("body", "instructions")):
            if lab.get(key):
                lines.append(f"    {label}: " + "\n      ".join(str(lab[key]).splitlines()))
        for node in nodes:
            lines.append(
                f"+ node {node['name']} ({node['type']} {node['template']} / {node['image']}, "
                f"{node['cpu']} vCPU, {node['ram']} MB, {node['interface_count']} interfaces) at {node['left']},{node['top']}"
            )
        for network in visible:
            lines.append(f"+ network \"{network['name']}\" ({network['type']}) at {network['left']},{network['top']}")
        for link in links:
            lines.append(f"+ link {link['label']}")
        resources = validated.get("resources") or {}
        lines.append(
            f"  total: {len(nodes)} nodes, {len(visible)} networks, {len(links)} links — "
            f"{resources.get('cpu', 0)} vCPU, {resources.get('ram_mb', 0)} MB"
        )
        return {
            "kind": "build",
            "target": {"kind": "new_lab", "path": "/" + filename, "filename": filename, "name": lab.get("name", "")},
            "lab": {"name": lab.get("name", ""), "description": lab.get("description") or "", "body": lab.get("body") or ""},
            "topology": topology,
            "diff": {
                "adds": {
                    "nodes": [{key: node[key] for key in ("id", "ref", "name", "type", "template", "image")} for node in nodes],
                    "networks": [{key: network[key] for key in ("id", "ref", "name", "type")} for network in visible],
                    "links": [
                        {"id": link["id"], "ids": link["ids"], "ref": link["ref"], "label": link["label"]} for link in links
                    ],
                },
                "removes": {"nodes": [], "networks": [], "links": []},
                "changes": [],
            },
            "resources": resources,
            "text": "\n".join(lines),
        }

    @staticmethod
    def _topology(data: dict, refs: dict) -> dict:
        """What apply will create, in canvas coordinates, with reference names."""
        node_ref = {node_id: ref for ref, node_id in refs["nodes"].items()}
        network_ref = {network_id: ref for ref, network_id in refs["networks"].items()}
        link_ref = {link_id: ref for ref, ids in refs["links"].items() for link_id in ids}

        def endpoint(side: dict) -> str:
            if "network_id" in side:
                network = data["networks"].get(str(side["network_id"])) or {}
                return f"\"{network['name']}\"" if network.get("name") else "implicit bridge"
            node = data["nodes"].get(str(side.get("node_id"))) or {}
            interfaces = node.get("interfaces") or []
            index = side.get("interface_index")
            name = interfaces[index]["name"] if isinstance(index, int) and 0 <= index < len(interfaces) else f"interface {index}"
            return f"{node.get('name', 'node')} {name}"

        nodes = [
            {
                "id": node["id"], "ref": node_ref.get(node["id"]), "name": node["name"], "type": node["type"],
                "template": node["template"], "image": node["image"], "cpu": node["cpu"], "ram": node["ram"],
                "left": node["left"], "top": node["top"], "interface_count": len(node.get("interfaces") or []),
                "interfaces": [{"index": item["index"], "name": item["name"]} for item in node.get("interfaces") or []][:32],
            }
            for node in data["nodes"].values()
        ]
        networks = [
            {
                "id": network["id"], "ref": network_ref.get(network["id"]), "name": network.get("name") or "",
                "type": network["type"], "left": network.get("left", 0), "top": network.get("top", 0),
                "implicit": bool(network.get("implicit")),
            }
            for network in data["networks"].values()
        ]
        # A node-to-node link is stored as two halves through a hidden bridge;
        # the review shows it as the one connection the user asked for.
        implicit = {str(network["id"]) for network in data["networks"].values() if network.get("implicit")}
        halves: dict[str, list[dict]] = {}
        for link in data["links"]:
            target = link["to"]
            if "network_id" in target and str(target["network_id"]) in implicit:
                halves.setdefault(str(target["network_id"]), []).append(link)
        links, shown = [], set()
        for link in data["links"]:
            bridge = str(link["to"]["network_id"]) if "network_id" in link["to"] else None
            paired = halves.get(bridge, []) if bridge is not None else []
            if len(paired) == 2:
                if bridge in shown:
                    continue
                shown.add(bridge)
                first, second = paired
                links.append({
                    "id": first["id"], "ids": [first["id"], second["id"]], "ref": link_ref.get(first["id"]),
                    "from": first["from"], "to": second["from"], "via": int(bridge),
                    "label": f"{endpoint(first['from'])} ↔ {endpoint(second['from'])}",
                })
            else:
                links.append({
                    "id": link["id"], "ids": [link["id"]], "ref": link_ref.get(link["id"]),
                    "from": link["from"], "to": link["to"], "label": f"{endpoint(link['from'])} ↔ {endpoint(link['to'])}",
                })
        return {"nodes": nodes, "networks": networks, "links": links}

    # -- plan access ---------------------------------------------------------

    def _get_plan(self, user: UserRead, plan_id: str) -> Plan:
        self._purge()
        plan = self._plans.get(plan_id)
        if plan is None or plan.user != user.username:
            raise AssistantRefusal(404, "not_found", "That plan is no longer available.")
        if plan.status == PLAN_EXPIRED:
            raise AssistantRefusal(410, "plan_expired", "This plan expired. Ask again to review a fresh one.")
        return plan

    def _plan_view(self, plan: Plan) -> dict:
        layout = plan.kind == KIND_LAYOUT
        existing = plan.kind in (KIND_LAYOUT, KIND_EDIT)
        return {
            "id": plan.id,
            "kind": plan.kind,
            "conversation_id": plan.conversation_id,
            "status": plan.status,
            "stale": plan.stale,
            "errors": plan.errors,
            "valid": plan.status == PLAN_PROPOSED and not plan.stale,
            "recovery": plan.recovery and plan.status == PLAN_PROPOSED,
            "created_at": _iso(plan.created_at),
            "expires_at": _iso(plan.expires_at),
            "expires_in": max(0, int(plan.expires_at - _now())),
            "design": plan.design if not layout else None,
            "positions": plan.positions if layout else None,
            "lab": {
                "path": "/" + plan.target,
                "name": (plan.preview.get("target") or {}).get("name"),
                "lab_id": plan.lab_id,
                "revision": plan.revision,
            } if existing else None,
            "preview": plan.preview,
        }

    async def plan(self, user: UserRead, plan_id: str, credential: Any = None) -> dict:
        """The stored plan. A plan for the open lab is compared with the lab as it is now."""
        self._require_enabled()
        plan = self._get_plan(user, plan_id)
        if plan.status == PLAN_PROPOSED:
            if plan.kind == KIND_LAYOUT:
                await self._refresh_layout(user, plan, credential, repin=False)
            elif plan.kind == KIND_EDIT:
                await self._refresh_edit(user, plan, credential, repin=False)
        return self._plan_view(plan)

    async def refresh_plan(self, user: UserRead, plan_id: str, credential: Any = None) -> dict:
        """Check the stored plan against the server as it is now.

        A build plan is validated again. A layout or edit plan is reviewed again
        at the lab's current revision when the stored changes still apply, so
        the user sees the exact effect before confirming once more. A plan
        awaiting recovery is left as reviewed.
        """
        self._require_enabled()
        plan = self._get_plan(user, plan_id)
        if plan.status == PLAN_PROPOSED:
            async with plan.lock:
                if plan.recovery:
                    return self._plan_view(plan)
                if plan.kind == KIND_LAYOUT:
                    await self._refresh_layout(user, plan, credential, repin=True)
                    return self._plan_view(plan)
                if plan.kind == KIND_EDIT:
                    await self._refresh_edit(user, plan, credential, repin=True)
                    return self._plan_view(plan)
                try:
                    filename, validated, topology = await self._validate_design(user, plan.design, credential)
                except DesignRejected as exc:
                    plan.stale, plan.errors = True, exc.errors
                else:
                    plan.stale = filename != plan.target
                    plan.errors = [{"message": "The design would now be saved at a different path."}] if plan.stale else []
                    if not plan.stale:
                        plan.preview = self._preview(plan.design, validated, topology)
        return self._plan_view(plan)

    async def _refresh_layout(self, user: UserRead, plan: Plan, credential: Any, *, repin: bool) -> None:
        """Compare a layout plan with the lab as it is now.

        Without ``repin`` the plan is only marked stale when the lab's revision
        moved on. With ``repin`` the moves are reviewed again against the
        current document: if every moved object still exists the plan is pinned
        to the current revision and shows the new before/after; otherwise it is
        stale with the reason.
        """
        try:
            scoped = self._scoped_target(user, plan.target, credential)
            data = await asyncio.to_thread(self._read_lab, scoped)
        except AssistantRefusal as exc:
            plan.stale, plan.errors = True, [{"message": f"{exc.message} Ask again for a fresh plan."}]
            return
        if str(data.get("id") or "") != plan.lab_id:
            plan.stale, plan.errors = True, [{
                "message": "The lab at this path was replaced since this plan was reviewed. Ask again for a fresh plan."
            }]
            return
        revision = _revision(data)
        if not repin:
            if revision != plan.revision:
                plan.stale, plan.errors = True, [{
                    "message": f"The lab changed since this plan was reviewed (revision {plan.revision} → {revision})."
                               " Check it again before applying."
                }]
            return
        try:
            lab_id, revision, positions, preview = _layout_preview(_stored_positions(plan), data, scoped)
        except DesignRejected as exc:
            plan.stale, plan.errors = True, exc.errors
            return
        plan.lab_id, plan.revision, plan.positions, plan.preview = lab_id, revision, positions, preview
        plan.stale, plan.errors = False, []

    async def _refresh_edit(self, user: UserRead, plan: Plan, credential: Any, *, repin: bool) -> None:
        """Compare an edit plan with the lab as it is now; writes nothing.

        Without ``repin`` a moved revision only marks the plan stale. With it
        the stored changes are drafted again against the current document and,
        if they still apply, the plan is bound to that revision with a new
        review. A plan awaiting recovery is left as reviewed: only sending the
        same batch again can tell whether it was saved.
        """
        if plan.recovery:
            return
        refusal = data = scoped = None
        try:
            scoped = self._scoped_target(user, plan.target, credential)
            data = await asyncio.to_thread(self._read_lab, scoped)
        except AssistantRefusal as exc:
            refusal = exc
        # An apply may have run during the read; what it left is not overwritten.
        if plan.status != PLAN_PROPOSED or plan.recovery:
            return
        if refusal is not None:
            plan.stale, plan.errors = True, [{"message": f"{refusal.message} Ask again for a fresh plan."}]
            return
        if str(data.get("id") or "") != plan.lab_id:
            plan.stale, plan.errors = True, [{
                "message": "The lab at this path was replaced since this plan was reviewed. Ask again for a fresh plan."
            }]
            return
        revision = _revision(data)
        if not repin:
            if revision != plan.revision:
                plan.stale, plan.errors = True, [{
                    "message": f"The lab changed since this plan was reviewed (revision {plan.revision} → {revision})."
                               " Check it again before applying."
                }]
            return
        try:
            stored, preview = await self._draft_edit(user, scoped, _unpinned(plan.design), data)
        except DesignRejected as exc:
            plan.stale, plan.errors = True, exc.errors
            return
        except AssistantRefusal as exc:
            plan.stale, plan.errors = True, [{"message": exc.message}]
            return
        plan.design, plan.preview = stored, preview
        plan.revision = preview["target"]["revision"]
        plan.stale, plan.errors = False, []

    async def discard_plan(self, user: UserRead, plan_id: str) -> dict:
        self._require_enabled()
        plan = self._get_plan(user, plan_id)
        async with plan.lock:
            if plan.status == PLAN_PROPOSED:
                plan.status = PLAN_DISCARDED
                conversation = self._conversations.get(plan.conversation_id)
                if conversation is not None and conversation.plan_id == plan_id:
                    conversation.plan_id = None
        return {"id": plan.id, "status": plan.status, "discarded": plan.status == PLAN_DISCARDED}

    async def apply_plan(self, user: UserRead, plan_id: str, *, request: Any, db: Any) -> tuple[int, dict]:
        """Apply the stored plan exactly once; later calls return the stored outcome."""
        self._require_enabled()
        plan = self._get_plan(user, plan_id)
        async with plan.lock:
            if plan.status == PLAN_APPLIED:
                return self._success(plan, replayed=True)
            if plan.status == PLAN_FAILED:
                return int(plan.result_status or 503), {
                    **(plan.result or {}), "plan_id": plan.id, "kind": plan.kind, "replayed": True,
                }
            if plan.status == PLAN_EXPIRED or _now() > plan.expires_at:
                raise AssistantRefusal(410, "plan_expired", "This plan expired. Ask again to review a fresh one.")
            if plan.status != PLAN_PROPOSED:
                raise AssistantRefusal(409, "plan_unavailable", "This plan was already discarded or replaced.")
            if plan.stale:
                raise AssistantRefusal(409, "plan_stale", "The server changed since this plan was reviewed. Refresh it first.")
            if plan.kind == KIND_LAYOUT:
                return await self._apply_layout(user, plan, request)
            if plan.kind == KIND_EDIT:
                return await self._apply_edit(user, plan, request, db)
            return await self._apply_build(user, plan, request, db)

    async def _apply_build(self, user: UserRead, plan: Plan, request: Any, db: Any) -> tuple[int, dict]:
        """Create the reviewed lab through the #439 build operation, once.

        An attempt that ends without an answer leaves the plan confirmable: the
        same design under the plan's key then returns the lab already created,
        or creates it if it never was.
        """
        from app.routers import lab_build

        recovering = plan.recovery
        if self._resolve_target(user, plan.design) != plan.target:
            if recovering:
                raise AssistantRefusal(
                    409, "apply_uncertain",
                    "The destination of this plan changed, so its result cannot be requested now."
                    " Check whether the lab exists.",
                )
            plan.stale = True
            raise AssistantRefusal(409, "plan_stale", "The destination of this plan changed. Ask again for a fresh plan.")
        plan.status = PLAN_APPLYING
        interrupted = (
            "The lab creation ended without an answer. Apply the same plan again to get its result;"
            " if the lab it created is still there, that lab is returned instead of a second one."
        )
        try:
            response = Response()
            result = await lab_build.build_lab(
                design=lab_build.LabBuild.model_validate(plan.design),
                response=response,
                request=request,
                mode="apply",
                idempotency_key=IDEMPOTENCY_PREFIX + plan.id,
                current_user=user,
                db=db,
            )
        except asyncio.CancelledError:
            self._await_recovery(plan, interrupted)
            await self._audit_apply(user, plan, "failed", 503, False)
            raise
        except HTTPException as exc:
            # A request guard refused this attempt before anything was saved.
            return await self._guard_refusal(user, plan, exc, recovering=recovering)
        except Exception:
            logger.exception("lab assistant plan %s: apply raised", plan.id)
            self._await_recovery(plan, interrupted)
            return await self._retryable_failure(user, plan, 503, "apply_uncertain", interrupted)
        if isinstance(result, JSONResponse):
            status = int(result.status_code)
            message = str(json.loads(bytes(result.body)).get("message") or "The plan was refused.")
            reason = _FAILURE_REASONS.get(status, "apply_failed")
            # Access can return, and a service can recover: ask again later.
            if status == 503 or (recovering and status == 403):
                if recovering:
                    self._await_recovery(plan, f"{message} {interrupted}")
                else:
                    plan.status = PLAN_PROPOSED
                return await self._retryable_failure(user, plan, status, reason, message)
            if recovering:
                return await self._unknown_outcome(user, plan, message)
            await self._store_failure(user, plan, status, message)
            return self._stored(plan, status, replayed=False)
        plan.status, plan.recovery, plan.errors = PLAN_APPLIED, False, []
        plan.result_status = int(response.status_code or 201)
        plan.result = result.data.model_dump(mode="json")
        replayed = bool(plan.result.get("replayed"))
        self._detach_plan(plan)
        await self._audit_apply(user, plan, "success", plan.result_status, replayed)
        return self._success(plan, replayed=replayed)

    async def _apply_layout(self, user: UserRead, plan: Plan, request: Any) -> tuple[int, dict]:
        """Move the reviewed objects through the canonical layout operation, once.

        The plan's pinned revision rides as ``If-Match``: under the lab's file
        lock the layout operation refuses (412) whatever changed since the
        review. The lab's identity and revision are checked right before, so
        the usual refusal is this method's and carries the reason.
        """
        from app.routers import labs

        try:
            scoped = self._scoped_target(user, plan.target, _credential_of(request))
            data = await asyncio.to_thread(self._read_lab, scoped)
        except AssistantRefusal as exc:
            await self._store_failure(user, plan, exc.status, f"{exc.message} The plan was not applied.", reason=exc.reason)
            return self._stored(plan, exc.status, replayed=False)
        if str(data.get("id") or "") != plan.lab_id:
            return await self._stale_failure(
                user, plan, "The lab at this path was replaced since this plan was reviewed. Ask again for a fresh plan."
            )
        current = _revision(data)
        if current != plan.revision:
            return await self._stale_failure(
                user, plan,
                f"The lab changed since this plan was reviewed (revision {plan.revision} → {current})."
                " Check it again before applying.",
            )
        plan.status = PLAN_APPLYING
        try:
            result = await labs.put_layout(
                lab_path=scoped,
                request=PinnedRequest(request, plan.revision, plan.lab_id),
                body=plan.positions,
                current_user=user,
            )
        except asyncio.CancelledError:
            await self._store_failure(user, plan, 503, "The request was interrupted. Check the lab layout before retrying.")
            raise
        except Exception:
            logger.exception("lab assistant plan %s: layout apply raised", plan.id)
            await self._store_failure(user, plan, 503, "The plan could not be applied. Ask again for a fresh plan.")
            return self._stored(plan, 503, replayed=False)
        if isinstance(result, JSONResponse):
            status = int(result.status_code)
            body = json.loads(bytes(result.body))
            message = str(body.get("message") or "The plan was refused.")
            if status == 412:
                # Something changed between the check above and the lab lock.
                plan.status = PLAN_PROPOSED
                return await self._stale_failure(user, plan, f"{message} Check it again before applying.")
            await self._store_failure(user, plan, status, message, reason=_FAILURE_REASONS.get(status, "apply_failed"))
            return self._stored(plan, status, replayed=False)
        code = int(result.get("code") or 0) if isinstance(result, dict) else 0
        if not isinstance(result, dict) or code != 200 or "revision" not in result:
            failure = code if code >= 400 else 503
            await self._store_failure(
                user, plan, failure, str((result or {}).get("message") or "The plan was refused."),
                reason=_FAILURE_REASONS.get(failure, "apply_failed"),
            )
            return self._stored(plan, failure, replayed=False)
        payload = result.get("data") or {}
        plan.status = PLAN_APPLIED
        plan.result_status = 200
        plan.result = {
            "revision": result["revision"],
            "node_ids": [int(value) for value in payload.get("node_ids") or []],
            "network_ids": [int(value) for value in payload.get("network_ids") or []],
        }
        self._detach_plan(plan)
        await self._audit_apply(user, plan, "success", 200, False)
        return self._success(plan, replayed=False)

    async def _apply_edit(self, user: UserRead, plan: Plan, request: Any, db: Any) -> tuple[int, dict]:
        """Replay the reviewed batch through the canonical edit operation.

        The operation binds it to the reviewed lab identity and revision under
        the lab lock, saves it as one revision with a receipt under the plan's
        key, and audits and publishes it. An attempt that ends without an
        answer leaves the plan confirmable: the same batch and key then return
        the saved result instead of saving twice. A lab keeps only its newest
        receipts, so when none answers and the lab has moved on, the outcome is
        unknown and the plan ends without being pinned again.
        """
        from app.routers import lab_edits as edit_router

        recovering = plan.recovery
        try:
            scoped = self._scoped_target(user, plan.target, _credential_of(request))
            data = await asyncio.to_thread(self._read_lab, scoped)
        except AssistantRefusal as exc:
            if recovering:
                raise
            await self._store_failure(user, plan, exc.status, f"{exc.message} The plan was not applied.", reason=exc.reason)
            return self._stored(plan, exc.status, replayed=False)
        if str(data.get("id") or "") != plan.lab_id:
            if recovering:
                return await self._unknown_outcome(user, plan, "The lab at this path was replaced.")
            return await self._stale_failure(
                user, plan, "The lab at this path was replaced since this plan was reviewed. Ask again for a fresh plan."
            )
        current = _revision(data)
        if current != plan.revision and not recovering:
            return await self._stale_failure(
                user, plan,
                f"The lab changed since this plan was reviewed (revision {plan.revision} → {current})."
                " Check it again before applying.",
            )
        plan.status = PLAN_APPLYING
        interrupted = (
            "The save ended without an answer. Apply the same plan again to get its result; it cannot be saved twice."
        )
        try:
            result = await edit_router.edit_lab(
                lab_path=scoped,
                batch=lab_edits.LabEditBatch.model_validate(plan.design),
                request=PinnedRequest(request, plan.revision),
                response=Response(),
                mode="apply",
                idempotency_key=IDEMPOTENCY_PREFIX + plan.id,
                current_user=user,
                db=db,
            )
        except asyncio.CancelledError:
            self._await_recovery(plan, interrupted)
            await self._audit_apply(user, plan, "failed", 503, False)
            raise
        except HTTPException as exc:
            # A request guard refused this attempt before anything was saved.
            return await self._guard_refusal(user, plan, exc, recovering=recovering)
        except Exception:
            logger.exception("lab assistant plan %s: edit apply raised", plan.id)
            self._await_recovery(plan, interrupted)
            return await self._retryable_failure(user, plan, 503, "apply_uncertain", interrupted)
        if isinstance(result, JSONResponse):
            status = int(result.status_code)
            body = json.loads(bytes(result.body))
            message = str(body.get("message") or "The plan was refused.")
            reason = str(body.get("reason") or _FAILURE_REASONS.get(status, "apply_failed"))
            # A busy node and lost access are refused before the receipt is read.
            if status == 503 or (recovering and (status == 403 or reason == "operation_pending")):
                # Nothing was saved this time; the reviewed batch can be sent again.
                if recovering:
                    self._await_recovery(plan, f"{message} {interrupted}")
                else:
                    plan.status = PLAN_PROPOSED
                return await self._retryable_failure(user, plan, status, reason, message)
            # The other rechecks run only while the lab is still at the reviewed
            # revision, so they prove nothing was saved. A moved revision or a
            # new identity does not: the receipt may have been dropped.
            if recovering and (
                status == 412 or reason not in _RECHECKABLE_REASONS or reason == "lab_identity_changed"
            ):
                return await self._unknown_outcome(user, plan, message)
            if status == 412 or reason in _RECHECKABLE_REASONS:
                plan.status, plan.recovery, plan.errors = PLAN_PROPOSED, False, []
                return await self._stale_failure(
                    user, plan, f"{message} Check it again before applying.",
                    reason="plan_stale" if reason in ("stale_revision", "lab_identity_changed") else reason,
                )
            await self._store_failure(user, plan, status, message, reason=reason)
            return self._stored(plan, status, replayed=False)
        saved = result.data.model_dump(mode="json", by_alias=True)
        plan.status, plan.recovery, plan.errors = PLAN_APPLIED, False, []
        plan.result_status = int(result.code)
        plan.result = saved
        self._detach_plan(plan)
        await self._audit_apply(user, plan, "success", plan.result_status, bool(saved.get("replayed")))
        return self._success(plan, replayed=bool(saved.get("replayed")))

    @staticmethod
    def _await_recovery(plan: Plan, message: str) -> None:
        """Keep a plan whose save may or may not have landed confirmable."""
        plan.status, plan.recovery, plan.stale = PLAN_PROPOSED, True, False
        plan.errors = [{"message": message}]
        plan.expires_at = max(plan.expires_at, _now() + PLAN_TTL_SECONDS)

    async def _guard_refusal(
        self, user: UserRead, plan: Plan, exc: HTTPException, *, recovering: bool
    ) -> tuple[int, dict]:
        """A request guard refused the attempt; during recovery that settles nothing."""
        detail = exc.detail if isinstance(exc.detail, dict) else {"message": str(exc.detail)}
        message = str(detail.get("message") or "The plan was refused.")
        reason = detail.get("reason") or _FAILURE_REASONS.get(exc.status_code, "apply_failed")
        if recovering:
            self._await_recovery(plan, f"{message} The earlier attempt's result is still unknown.")
            return await self._retryable_failure(user, plan, exc.status_code, reason, message)
        await self._store_failure(user, plan, exc.status_code, message, reason=reason)
        return self._stored(plan, exc.status_code, replayed=False)

    async def _unknown_outcome(self, user: UserRead, plan: Plan, message: str) -> tuple[int, dict]:
        """End a recovery that cannot learn what happened, so nothing is sent twice."""
        message = (
            f"{message} The earlier attempt may or may not have been saved."
            " Check the lab before asking for a new plan."
        )
        plan.recovery, plan.stale, plan.errors = False, False, [{"message": message}]
        await self._store_failure(user, plan, 409, message, reason="outcome_unknown")
        return self._stored(plan, 409, replayed=False)

    async def _retryable_failure(
        self, user: UserRead, plan: Plan, status: int, reason: str, message: str
    ) -> tuple[int, dict]:
        """Report a failed attempt without consuming the plan."""
        await self._audit_apply(user, plan, "failed", status, False)
        return status, {
            "code": status, "status": "fail", "message": message, "reason": reason,
            "plan_id": plan.id, "kind": plan.kind, "replayed": False,
        }

    async def _stale_failure(
        self, user: UserRead, plan: Plan, message: str, *, status: int = 409, reason: str = "plan_stale"
    ) -> tuple[int, dict]:
        """Refuse an apply that no longer matches the server, without consuming the plan.

        Nothing was written, so the user may check the plan again (a plan for the
        open lab is reviewed again at the current revision) and confirm once
        more.
        """
        plan.stale = True
        plan.errors = [{"message": message}]
        await self._audit_apply(user, plan, "failed", status, False)
        return status, {
            "code": status, "status": "fail", "message": message, "reason": reason,
            "plan_id": plan.id, "kind": plan.kind, "replayed": False,
        }

    def _success(self, plan: Plan, *, replayed: bool) -> tuple[int, dict]:
        # The first apply answers with the operation's own status; a replay is 200.
        status = 200 if replayed else int(plan.result_status or 200)
        # The result sits under the plan's kind: ``build``, ``layout`` or ``edit``.
        return status, {"plan_id": plan.id, "kind": plan.kind, "replayed": replayed, plan.kind: plan.result}

    @staticmethod
    def _resolve_target(user: UserRead, design: dict) -> str | None:
        """The destination the stored design resolves to for ``user`` right now."""
        from app.routers import lab_build, labs

        try:
            return labs._new_lab_filename(user, lab_build.LabDestination.model_validate(design.get("lab") or {}))
        except (PermissionError, ValueError):
            return None

    async def _store_failure(
        self, user: UserRead, plan: Plan, status: int, message: str, *, reason: str | None = None
    ) -> None:
        """Remember why apply failed so a retry answers the same, without running again."""
        plan.status = PLAN_FAILED
        plan.result_status = status
        plan.result = {
            "code": status, "status": "fail", "message": message,
            "reason": reason or _FAILURE_REASONS.get(status, "apply_failed"),
        }
        self._detach_plan(plan)
        await self._audit_apply(user, plan, "failed", status, False)

    def _stored(self, plan: Plan, status: int, *, replayed: bool) -> tuple[int, dict]:
        return status, {**(plan.result or {}), "plan_id": plan.id, "kind": plan.kind, "replayed": replayed}

    async def _audit_apply(self, user: UserRead | None, plan: Plan, outcome: str, status: int, replayed: bool) -> None:
        target = (plan.preview or {}).get("target") or {}
        if plan.kind == KIND_LAYOUT:
            moves = (plan.preview or {}).get("moves") or {}
            counts = {
                "nodes": len(moves.get("nodes") or []),
                "networks": len(moves.get("networks") or []),
                "links": 0,
                "lab_id": plan.lab_id,
                "revision": plan.revision,
                "revision_after": (plan.result or {}).get("revision") if plan.result else None,
            }
        elif plan.kind == KIND_EDIT:
            diff = (plan.preview or {}).get("diff") or {}
            added = diff.get("added") or {}
            removed = diff.get("removed") or {}
            counts = {
                "nodes": len(added.get("nodes") or []),
                "networks": len(added.get("networks") or []),
                "links": sum(len(link["ids"]) for link in added.get("links") or []),
                "removed_nodes": len(removed.get("nodes") or []),
                "removed_networks": len(removed.get("networks") or []),
                "removed_links": len(removed.get("links") or []),
                "renamed": len(diff.get("renamed") or []),
                "lab_id": plan.lab_id,
                "revision": plan.revision,
                "revision_after": (plan.result or {}).get("revision") if plan.result else None,
            }
        else:
            adds = ((plan.preview or {}).get("diff") or {}).get("adds") or {}
            counts = {
                "nodes": len(adds.get("nodes") or []),
                "networks": len(adds.get("networks") or []),
                "links": sum(len(link.get("ids") or [link["id"]]) for link in adds.get("links") or []),
            }
        name = target.get("name")
        try:
            await audit_service.record(
                "assistant.apply",
                actor=user.username if user is not None else plan.user,
                outcome=outcome,
                target_type="lab",
                target_id="/" + plan.target,
                target_name=name,
                lab_path="/" + plan.target,
                lab_name=name,
                detail={
                    "plan_id": plan.id,
                    "kind": plan.kind,
                    "approval": "plan_confirmed",
                    "status": status,
                    "replayed": replayed,
                    **counts,
                },
            )
        except Exception:  # noqa: BLE001
            logger.exception("lab assistant plan %s: audit write failed", plan.id)

    # -- helpers -------------------------------------------------------------

    @asynccontextmanager
    async def _db(self):
        generator = self._open_db()
        try:
            session = await anext(generator)
            yield session
        finally:
            await generator.aclose()

    async def settle(self) -> None:
        """Wait for the audit writes of finished turns and plans (used by tests and shutdown)."""
        tasks = list(self._audit_tasks)
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)

    async def shutdown(self) -> None:
        """Cancel running turns (application shutdown)."""
        tasks = [turn.task for turn in self._turns.values() if turn.task is not None and not turn.task.done()]
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        await self.settle()


lab_assistant = LabAssistantService()
