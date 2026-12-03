"""Autonomous mode of the lab assistant (#563): the per-conversation grant and the auto-apply rules.

The user opts in for one conversation and the lab open in it, for a limited
time and number of changes. While the grant is active, the plans the
assistant's review tools store are applied by the server, as the signed-in
user, through the same apply path an approval takes. Nothing else changes:
the tools, the token scopes and the checks of every apply stay those of
Review mode.

This module holds what has no state of its own: the grant record, its view,
which plans may be applied without the user (:func:`eligibility`), what counts
as an external network, the per-node configuration snapshots and their diffs,
and the change summary. The registry of grants and the checks that need the
database and the lab live in
:class:`app.services.lab_assistant.LabAssistantService`.

Grants and snapshots live in process memory only. A restart loses every
grant, which fails closed: an autonomous turn then needs a new opt-in. A
snapshot keeps only the redacted export; the full configuration stays on the
device, in the checkpoint file the snapshot names.
"""

from __future__ import annotations

import difflib
import re
from dataclasses import dataclass, field
from typing import Any

from app.services.shared_network_service import is_member
from app.services.snippet_definitions import MAX_LINE_FOR_PATTERN

GRANT_ACTIVE = "active"
GRANT_STOPPED = "stopped"
GRANT_EXPIRED = "expired"
GRANT_EXHAUSTED = "exhausted"
GRANT_REVOKED = "revoked"

#: How long an ended grant (and the plans it lists) stays readable for its summary.
SNAPSHOT_RETENTION_SECONDS = 3600.0
#: No grant lasts longer than this, whatever the settings say.
HARD_MAX_MINUTES = 60
MAX_PLANS_LIMIT = 50
MAX_CONFIG_LINES_LIMIT = 1000
#: Ended grants each user keeps for their summaries; older ones are dropped first.
MAX_ENDED_GRANTS_PER_USER = 5
#: Nodes one grant takes snapshots of; a console change to one more stays a card.
MAX_SNAPSHOT_NODES = 20
#: A diff is cut at this many lines or characters (``truncated``).
DIFF_MAX_LINES = 400
DIFF_MAX_CHARS = 40_000
#: Exports at the end of an autonomous answer: at most this many nodes, within this many seconds in all.
WRAP_UP_MAX_NODES = 8
WRAP_UP_SECONDS = 120.0

SNAPSHOT_TAKEN = "taken"
SNAPSHOT_NONE = "none"
SNAPSHOT_FAILED = "failed"

#: Networks a node may join without the user: plain bridges on the host that lead nowhere else.
INTERNAL_NETWORK_TYPES = frozenset({"linux_bridge", "ovs_bridge"})

# Why a plan stayed an approval card, or why auto-applying stopped. The text is shown to the model and the user.
REASONS = {
    "node_removal": "Removing a node deletes its disks: it waits for the user's confirmation.",
    "wipe": "Wiping nodes erases their disks: it waits for the user's confirmation.",
    "external_attach": "This connects the lab to a network outside it: it waits for the user's confirmation.",
    "other_lab": "A new lab is never created automatically: it waits for the user's confirmation.",
    "tasks_need_review": "A new task list is never applied automatically: it replaces what students work from, "
                         "so it waits for the user's approval.",
    "not_eligible": "This kind of change is not applied automatically: it waits for the user's approval.",
    "grant_missing": "Autonomous mode is not on for this conversation.",
    "grant_stopped": "The user stopped Autonomous mode.",
    "grant_ended": "Autonomous mode has ended for this conversation.",
    "grant_expired": "Autonomous mode expired.",
    "autonomy_disabled": "An administrator turned Autonomous mode off.",
    "account_changed": "The account changed, so Autonomous mode ended.",
    "role_not_allowed": "This account's role may no longer use Autonomous mode.",
    "lab_changed": "The lab is no longer the one Autonomous mode was turned on for.",
    "console_disabled": "Console access for the assistant is off, or this account may not use the built-in consoles.",
    "budget_exhausted": "The change budget of this Autonomous session is used up.",
    "snapshot_failed": "The configuration snapshot of the node could not be taken, so nothing was typed: the "
                       "change waits for the user's approval.",
    "snapshot_required": "A practice fault is typed only after the node's configuration was saved to a checkpoint "
                         "file it can be restored from, and that failed: nothing was typed, and the fault waits for "
                         "the user's approval.",
    "halted": "Automatic changes stopped earlier in this answer.",
    "apply_uncertain": "The change ended without an answer: it may or may not have been made. Check the lab; "
                       "applying the same plan again returns its result.",
}

# Reasons that only concern the plan's kind: the plan stays a card and the turn goes on applying others.
CARD_REASONS = frozenset({
    "node_removal", "wipe", "external_attach", "other_lab", "not_eligible", "tasks_need_review",
})

# The grant state a failed check leaves behind (the others leave the grant as it is).
TERMINAL_STATES = {
    "grant_expired": GRANT_EXPIRED,
    "autonomy_disabled": GRANT_REVOKED,
    "account_changed": GRANT_REVOKED,
    "role_not_allowed": GRANT_REVOKED,
    "lab_changed": GRANT_REVOKED,
    "budget_exhausted": GRANT_EXHAUSTED,
}


@dataclass
class NodeSnapshot:
    """What a grant kept of one node before its first console change (#563).

    ``status`` is ``taken`` (``export_text`` holds the redacted export and,
    where the profile has one, ``checkpoint`` the device file), ``none`` (the
    node's console profile declares no snapshot: the change went ahead) or
    ``failed`` (``reason``; the change was refused). ``after_*`` is the latest
    export since (``after_status`` ``ok``, or ``unavailable`` with
    ``after_reason``; ``None`` until one was tried).
    """

    node_id: int
    identity: list
    name: str
    profile_id: str
    status: str
    reason: str | None
    taken_at: float
    export_text: str | None = None
    checkpoint: str | None = None
    # The host the console showed when it was taken: a restore may set the host name back to it.
    host: str | None = None
    # The profile's ``ignore`` patterns and whether it can restore, as they were when it was taken.
    ignore: tuple[str, ...] = ()
    restorable: bool = False
    run_id: str | None = None
    after_text: str | None = None
    after_at: float | None = None
    after_status: str | None = None
    after_reason: str | None = None
    # The diff of ``export_text`` to ``after_text``, worked out off the event loop when ``after_text`` was set
    # (:func:`config_diff`); the summary only reads it.
    after_diff: dict | None = None


@dataclass
class AutonomyGrant:
    """One opt-in: a user, a conversation and the lab open in it, until ``expires_at``."""

    id: str
    user: str
    conversation_id: str
    lab_path: str
    lab_id: str
    created_at: float
    expires_at: float
    duration_s: int
    max_plans: int
    max_config_lines: int
    plans_applied: int = 0
    # Console configuration lines typed under the grant (counted from #563 part 2; never used before).
    lines_used: int = 0
    state: str = GRANT_ACTIVE
    end_reason: str | None = None
    ended_at: float | None = None
    # Every plan the autonomous turns of this grant stored, applied or left as a card.
    plan_ids: list[str] = field(default_factory=list)
    # Plans that stayed cards: ``{plan_id, kind, reason}``.
    fallbacks: list[dict] = field(default_factory=list)
    # The autonomous turn that runs, or ran last, under the grant: Stop cancels it.
    turn_id: str | None = None
    # Whether console configuration was available to the user when they opted in (the apply checks it again).
    console_config: bool = False
    # Configuration snapshots by node id (#563), taken before the first console change to each node.
    snapshots: dict[int, NodeSnapshot] = field(default_factory=dict)
    # The console run working for the grant right now, ``(lab_file, lab_id, run_id)``: Stop cancels it.
    active_run: tuple[str, str, str] | None = None
    # The user pressed Stop, whatever state the grant was in then (an expired grant included): every automatic
    # write still in flight under it is held.
    stop_requested: bool = False

    @property
    def live(self) -> bool:
        return self.state == GRANT_ACTIVE


def grant_view(grant: AutonomyGrant, now: float) -> dict:
    """The grant as the panel shows it. Times are epoch seconds."""
    return {
        "id": grant.id,
        "conversation_id": grant.conversation_id,
        "lab": {"path": "/" + grant.lab_path, "lab_id": grant.lab_id},
        "state": grant.state,
        "end_reason": grant.end_reason,
        "created_at": int(grant.created_at),
        "expires_at": int(grant.expires_at),
        "expires_in": max(0, int(grant.expires_at - now)) if grant.live else 0,
        "budgets": {
            "max_plans": grant.max_plans, "plans_applied": grant.plans_applied,
            "max_config_lines": grant.max_config_lines, "lines_used": grant.lines_used,
        },
        "console_config": grant.console_config,
    }


def budget_left(grant: AutonomyGrant, now: float) -> dict:
    return {
        "plans_left": max(0, grant.max_plans - grant.plans_applied),
        "lines_left": max(0, grant.max_config_lines - grant.lines_used),
        "seconds_left": max(0, int(grant.expires_at - now)) if grant.live else 0,
    }


def budget_problem(grant: AutonomyGrant, lines: int) -> bool:
    """Whether one more plan with ``lines`` console lines would exceed the grant's budgets."""
    return grant.plans_applied + 1 > grant.max_plans or grant.lines_used + lines > grant.max_config_lines


# -- external networks -----------------------------------------------------------------


def is_internal_network(network: Any) -> bool:
    """A network that keeps the lab to itself: a plain bridge (or a hidden node-to-node bridge), not joined from
    or offered to another lab. Anything else, and anything unknown, is external."""
    if not isinstance(network, dict) or is_member(network) or network.get("shared") is True:
        return False
    config = network.get("config") if isinstance(network.get("config"), dict) else {}
    if config.get("shared_network_id") or config.get("shared_cloud_id"):
        return False
    if network.get("implicit") is True:
        return True
    return network.get("type") in INTERNAL_NETWORK_TYPES


def external_networks(data: dict, network_ids: list[Any]) -> list[dict]:
    """``[{network_id, name, type}]`` for each external network among ``network_ids``, in order, once each."""
    networks = data.get("networks") if isinstance(data.get("networks"), dict) else {}
    found: list[dict] = []
    seen: set[str] = set()
    for value in network_ids:
        if value is UNREADABLE:
            if "unreadable" not in seen:
                seen.add("unreadable")
                found.append({"network_id": None, "name": "a link whose node id cannot be read", "type": None})
            continue
        key = str(value)
        if key in seen:
            continue
        seen.add(key)
        network = networks.get(key)
        if is_internal_network(network):
            continue
        record = network if isinstance(network, dict) else {}
        found.append({
            "network_id": int(value) if key.isdigit() else value,
            "name": str(record.get("name") or f"network {key}"),
            "type": record.get("type"),
        })
    return found


#: Stands for a link whose node id cannot be read: it may be any node's, so it counts as external.
UNREADABLE = object()


def _node_key(value: Any) -> int | None:
    """A node id as the runtime reads it (``int()``: ``2``, ``"2"``, ``" 02"``, ``"+2"``, ``2.0``), or ``None``."""
    if isinstance(value, bool):
        return None
    if isinstance(value, float):
        return int(value) if value.is_integer() else None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _node_networks(data: dict, node_ids: set[int]) -> list[Any]:
    """The networks ``node_ids`` reach: through their links (with node ids read as the runtime reads them) and
    through the ``network_id`` each interface record carries. A link whose node id cannot be read adds
    :data:`UNREADABLE`."""
    found: list[Any] = []
    for link in data.get("links") or []:
        if not isinstance(link, dict):
            continue
        sides = [link.get("from"), link.get("to")]
        sides = [side for side in sides if isinstance(side, dict)]
        named = [side["node_id"] for side in sides if side.get("node_id") is not None]
        keys = [_node_key(value) for value in named]
        if any(key is None for key in keys):
            found.append(UNREADABLE)
            continue
        if not any(key in node_ids for key in keys):
            continue
        found += [side["network_id"] for side in sides if side.get("network_id") is not None]
    nodes = data.get("nodes") if isinstance(data.get("nodes"), dict) else {}
    for key, node in nodes.items():
        if _node_key(key) not in node_ids or not isinstance(node, dict):
            continue
        for interface in node.get("interfaces") or []:
            if isinstance(interface, dict) and interface.get("network_id") not in (None, 0, "", "0"):
                found.append(interface["network_id"])
    return found


def _edit_networks(design: dict) -> list[Any]:
    """Existing networks the links an edit adds join (a network the batch adds is a plain bridge)."""
    found: list[Any] = []
    for link in ((design.get("add") or {}).get("links") or []):
        if not isinstance(link, dict):
            continue
        for side in ("from", "to"):
            end = link.get(side)
            if isinstance(end, dict) and end.get("network_id") is not None:
                found.append(end["network_id"])
    return found


def _link_network_ids(data: dict, link_id: Any) -> list[Any] | None:
    link = next(
        (entry for entry in data.get("links") or [] if isinstance(entry, dict) and str(entry.get("id")) == str(link_id)),
        None,
    )
    if link is None:
        return None
    return [side["network_id"] for side in (link.get("from"), link.get("to"))
            if isinstance(side, dict) and side.get("network_id") is not None]


def _carrier_may_come_up(preview: dict) -> bool:
    """A link change that may bring carrier up: ``up`` is not set false and differs from before."""
    diff = preview.get("diff") if isinstance(preview.get("diff"), dict) else {}
    before = diff.get("before") if isinstance(diff.get("before"), dict) else {}
    after = diff.get("after") if isinstance(diff.get("after"), dict) else {}
    return after.get("up") is not False and after.get("up") != before.get("up")


def attaches_external(plan: Any, data: dict | None) -> list[dict]:
    """External networks applying ``plan`` would connect the lab to (edits, link carrier, node starts)."""
    if data is None:
        return []
    design = plan.design if isinstance(plan.design, dict) else {}
    if plan.kind == "edit":
        return external_networks(data, _edit_networks(design))
    if plan.kind == "lifecycle" and design.get("operation") == "start":
        node_ids = {key for key in (_node_key(value) for value in design.get("node_ids") or []) if key is not None}
        return external_networks(data, _node_networks(data, node_ids))
    if plan.kind == "link":
        networks = _link_network_ids(data, plan.link_id)
        if networks is None:
            return []
        if not _carrier_may_come_up(plan.preview or {}):
            return []
        return external_networks(data, networks)
    return []


def eligibility(plan: Any, data: dict | None) -> tuple[str | None, list[dict]]:
    """``(reason the plan stays a card or None, external networks it attaches)``.

    Decided from the plan's kind and the lab document ``data`` as it is now.
    Unknown kinds stay cards. Without the lab a plan that needs it cannot be
    checked: ``lab_changed``.
    """
    kind = plan.kind
    design = plan.design if isinstance(plan.design, dict) else {}
    if kind == "build":
        return "other_lab", []
    if kind == "node_remove":
        return "node_removal", []
    if kind == "console_restore":
        # Created only by the user's restore request, and applied only with their confirmation.
        return "not_eligible", []
    if kind == "console_config":
        return None, []
    if kind == "tasks":
        # Task lists are authored teaching material: Autonomous mode only ever proposes them.
        return "tasks_need_review", []
    if kind == "layout":
        return None, []
    if kind == "lifecycle" and design.get("operation") == "wipe":
        return "wipe", []
    if kind not in ("edit", "lifecycle", "link"):
        return "not_eligible", []
    if kind == "lifecycle" and design.get("operation") not in ("start", "stop"):
        return "not_eligible", []
    if data is None:
        return "lab_changed", []
    if kind == "edit" and ((design.get("remove") or {}).get("nodes")):
        return "node_removal", attaches_external(plan, data)
    if kind == "link" and _link_network_ids(data, plan.link_id) is None:
        return "lab_changed", []
    attached = attaches_external(plan, data)
    if attached:
        return "external_attach", attached
    return None, []


# -- snapshots and diffs -----------------------------------------------------------------------


def _config_lines(text: str, ignore: tuple[str, ...]) -> list[str]:
    """The export's lines as compared: line ends and trailing blanks dropped, and every ``ignore`` line."""
    patterns = [re.compile(pattern) for pattern in ignore]
    lines = [line.rstrip() for line in text.replace("\r", "").split("\n")]
    while lines and not lines[-1]:
        lines.pop()
    return [
        line for line in lines
        if not any(len(line) <= MAX_LINE_FOR_PATTERN and pattern.fullmatch(line) for pattern in patterns)
    ]


def config_diff(before: str, after: str, ignore: tuple[str, ...] = ()) -> dict:
    """``{unified, added, removed, truncated}``: a unified diff of two redacted exports, cut at
    :data:`DIFF_MAX_LINES` lines or :data:`DIFF_MAX_CHARS` characters. A change to a redacted value alone does
    not show."""
    lines = list(difflib.unified_diff(
        _config_lines(before, ignore), _config_lines(after, ignore), "snapshot", "now", lineterm="", n=2,
    ))
    body = lines[2:]
    added = sum(1 for line in body if line.startswith("+"))
    removed = sum(1 for line in body if line.startswith("-"))
    kept: list[str] = []
    size = 0
    truncated = False
    for line in lines:
        if len(kept) >= DIFF_MAX_LINES or size + len(line) + 1 > DIFF_MAX_CHARS:
            truncated = True
            break
        kept.append(line)
        size += len(line) + 1
    return {"unified": "\n".join(kept), "added": added, "removed": removed, "truncated": truncated}


def saved_nodes(grant: AutonomyGrant, plans: dict) -> set[int]:
    """Nodes whose startup configuration a console plan saved at any point during the grant."""
    saved: set[int] = set()
    for plan_id in grant.plan_ids:
        plan = plans.get(plan_id)
        if plan is None or plan.kind != "console_config" or plan.status not in ("applied", "failed"):
            continue
        if (plan.result or {}).get("saved") is True:
            saved.add(int(plan.design.get("node_id")))
    return saved


def node_view(snapshot: NodeSnapshot, saved: bool) -> dict:
    """One node of the summary: its snapshot, the diff to its latest export, and whether it can be restored."""
    diff: dict[str, Any] = {
        "status": "unavailable", "reason": None, "as_of": None, "unified": "", "added": 0, "removed": 0,
        "truncated": False,
    }
    if snapshot.status != SNAPSHOT_TAKEN or snapshot.export_text is None:
        diff["reason"] = "no_snapshot"
    elif snapshot.after_status == "ok" and snapshot.after_text is not None:
        worked_out = snapshot.after_diff
        if worked_out is None:
            worked_out = config_diff(snapshot.export_text, snapshot.after_text, snapshot.ignore)
        diff.update(worked_out, status="ok", as_of=int(snapshot.after_at or 0))
    elif snapshot.after_status is None:
        diff["status"] = "not_refreshed"
    else:
        diff["reason"] = snapshot.after_reason
    if snapshot.status != SNAPSHOT_TAKEN:
        restore = {"available": False, "reason": "no_snapshot"}
    elif not snapshot.checkpoint or not snapshot.restorable:
        restore = {"available": False, "reason": "no_checkpoint"}
    else:
        restore = {"available": True, "reason": None}
    return {
        "node_id": snapshot.node_id, "name": snapshot.name, "profile_id": snapshot.profile_id,
        "snapshot": snapshot.status, "reason": snapshot.reason, "taken_at": int(snapshot.taken_at),
        "checkpoint": bool(snapshot.checkpoint), "checkpoint_file": snapshot.checkpoint,
        "saved_during_run": saved, "diff": diff, "restore": restore,
    }


# -- change summary ----------------------------------------------------------------------------


def _outcome(plan: Any) -> str:
    status = plan.status
    if status == "proposed" and getattr(plan, "recovery", False):
        # An apply ended without an answer: it may or may not have been saved.
        return "unknown"
    if status == "proposed":
        return "stale" if plan.stale else "awaiting_approval"
    if status == "superseded":
        return "discarded"
    return status  # applied, applying, failed, discarded, expired


def _topology(plan: Any) -> list[dict]:
    """What an applied plan changed, from its reviewed preview, with a hint for undoing it."""
    preview = plan.preview if isinstance(plan.preview, dict) else {}
    diff = preview.get("diff")
    entries: list[dict] = []

    def add(change: str, subject: str, before: Any, after: Any, hint: str) -> None:
        entries.append({
            "change": change, "subject": subject, "before": before, "after": after, "plan_id": plan.id,
            "revert_hint": hint,
        })

    if plan.kind == "edit" and isinstance(diff, dict):
        added = diff.get("added") or {}
        removed = diff.get("removed") or {}
        for node in added.get("nodes") or []:
            add("node_added", node.get("name"), None, {"template": node.get("template"), "image": node.get("image")},
                f"Remove {node.get('name')} on the canvas or ask in Review mode")
        for network in added.get("networks") or []:
            add("network_added", network.get("name"), None, {"type": network.get("type")},
                f"Remove network {network.get('name')} on the canvas")
        for link in added.get("links") or []:
            add("link_added", link.get("label"), None, None, f"Remove the link {link.get('label')} on the canvas")
        for node in removed.get("nodes") or []:
            add("node_removed", node.get("name"), {"template": node.get("template"), "image": node.get("image")}, None,
                f"Add {node.get('name')} again; its disks are gone")
        for network in removed.get("networks") or []:
            add("network_removed", network.get("name"), {"type": network.get("type")}, None,
                f"Add network {network.get('name')} again")
        for link in removed.get("links") or []:
            add("link_removed", link.get("label"), None, None, f"Connect {link.get('label')} again")
        for change in diff.get("renamed") or []:
            add("node_renamed" if change.get("kind") == "node" else "network_renamed", change.get("to"),
                change.get("from"), change.get("to"), f"Rename {change.get('to')} back to {change.get('from')}")
        for change in diff.get("changed") or []:
            add("node_setting", f"{change.get('node')} {change.get('field')}", change.get("before"), change.get("after"),
                f"Set {change.get('field')} of {change.get('node')} back to {change.get('before')}")
        for change in diff.get("interfaces_changed") or []:
            add("interface_setting", f"{change.get('node')} interface {change.get('index')} {change.get('field')}",
                change.get("before"), change.get("after"),
                f"Set {change.get('field')} of {change.get('node')} interface {change.get('index')} back to "
                f"{change.get('before')}")
    elif plan.kind == "layout":
        moves = preview.get("moves") or {}
        for kind in ("nodes", "networks"):
            for entry in moves.get(kind) or []:
                add("layout", entry.get("name"), entry.get("from"), entry.get("to"),
                    f"Move {entry.get('name')} back on the canvas")
    elif plan.kind == "lifecycle" and isinstance(diff, list):
        for entry in diff:
            back = "Stop" if entry.get("to_state") == "running" else "Start"
            add("lifecycle", entry.get("node"), entry.get("from_state"), entry.get("to_state"),
                f"{back} {entry.get('node')}")
    elif plan.kind == "link" and isinstance(diff, dict):
        label = (diff.get("interface") or {}).get("label") or diff.get("link_id")
        add("link_state", f"link {diff.get('link_id')} at {label}", diff.get("before"), diff.get("after"),
            "Set the link back to its earlier settings")
    return entries


def summary(grant: AutonomyGrant, plans: dict, now: float) -> dict:
    """The change summary of ``grant``, built from its records and the stored plans, never from model text.

    ``nodes`` lists each node a console change was attempted on: its
    snapshot, the diff to its latest export, and whether it can be restored.
    """
    listed = []
    topology: list[dict] = []
    saved = saved_nodes(grant, plans)
    for plan_id in grant.plan_ids:
        plan = plans.get(plan_id)
        if plan is None:
            continue
        reason = plan.autonomy_reason
        if plan.status == "failed":
            reason = (plan.result or {}).get("reason") or reason
        listed.append({
            "plan_id": plan.id,
            "kind": plan.kind,
            "summary": str((plan.preview or {}).get("summary") or f"{plan.kind} plan"),
            "applied_by": plan.applied_by if plan.status != "proposed" or getattr(plan, "recovery", False) else None,
            "outcome": _outcome(plan),
            "reason": reason,
            "at": int(plan.created_at),
        })
        if plan.status == "applied":
            topology += _topology(plan)
    return {
        "grant": grant_view(grant, now),
        "generated_at": int(now),
        "counts": {
            "plans_applied": grant.plans_applied, "lines_used": grant.lines_used, "fallbacks": len(grant.fallbacks),
        },
        "plans": listed,
        "topology": topology,
        "nodes": [
            node_view(snapshot, snapshot.node_id in saved)
            for snapshot in sorted(grant.snapshots.values(), key=lambda entry: entry.taken_at)
        ],
    }
