# Copyright (c) 2026 Fahad Yousuf <fahadysf@gmail.com>
# SPDX-License-Identifier: Apache-2.0

"""A deterministic auto-layout preview for a lab's canvas (#438).

:func:`preview_layout` reads one lab snapshot and proposes new positions for its
nodes and visible networks as an ordinary :class:`~app.services.lab_edits.LabEditBatch`
pinned to that lab id and revision. It writes nothing: the batch is saved only
through the normal validate and apply, which refuse it if the lab has moved on.

The layout is layered. Each connected group is drawn breadth-first from its
best-connected object, a layer wider than ``max_per_layer`` wraps, groups are
stacked largest first, and unconnected objects fill a final grid. The result
depends only on which objects exist and how they are linked, never on where
they sit now, so applying it and asking again proposes no change.

Notes, the viewport and the hidden bridges of node-to-node links are not moved.
"""

from collections import deque
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from app.services.lab_edit_removals import EditError
from app.services.lab_edits import MAX_OPERATIONS, LabEditBatch

#: A whole-lab layout has to fit in one batch.
MAX_LAYOUT_OBJECTS = MAX_OPERATIONS
MAX_LAYOUT_LINKS = 5000
ORIGIN = 96
#: A node card is about 168 px wide, so neighbours never overlap at the minimum.
MIN_COLUMN_SPACING = 192
MIN_ROW_SPACING = 120
MAX_SPACING = 800


class LayoutOptions(BaseModel):
    model_config = ConfigDict(extra="forbid")

    direction: Literal["top_down", "left_right"] = "top_down"
    #: Horizontal and vertical distance between neighbouring objects, in canvas pixels.
    column_spacing: int = Field(default=240, ge=MIN_COLUMN_SPACING, le=MAX_SPACING)
    row_spacing: int = Field(default=160, ge=MIN_ROW_SPACING, le=MAX_SPACING)
    max_per_layer: int = Field(default=8, ge=1, le=20)


# A vertex is ``(rank, id)``: networks (0) sort before nodes (1) on a tie.
_NETWORK, _NODE = 0, 1


def _unreadable() -> EditError:
    return EditError(422, "unreadable_lab", "The lab file has records that cannot be laid out.")


def _graph(live: dict) -> tuple[dict, dict]:
    """The objects to place, and who is linked to whom."""
    nodes, networks, links = live.get("nodes"), live.get("networks"), live.get("links")
    if not isinstance(nodes, dict) or not isinstance(networks, dict) or not isinstance(links, list):
        raise _unreadable()
    if len(links) > MAX_LAYOUT_LINKS:
        raise EditError(422, "layout_too_large", f"Auto-layout handles up to {MAX_LAYOUT_LINKS} links.")
    records, hidden = {}, set()
    for rank, section in ((_NODE, nodes), (_NETWORK, networks)):
        for key, record in section.items():
            canonical = key.isascii() and key.isdigit() and key == str(int(key)) != "0"
            if not isinstance(record, dict) or not canonical:
                raise _unreadable()
            if rank == _NETWORK and record.get("implicit") is True:
                hidden.add((rank, int(key)))
            else:
                records[(rank, int(key))] = record
    if len(records) > MAX_LAYOUT_OBJECTS:
        raise EditError(
            422, "layout_too_large",
            f"Auto-layout handles up to {MAX_LAYOUT_OBJECTS} objects; this lab has {len(records)}.",
        )
    adjacent = {vertex: set() for vertex in records}
    behind: dict[tuple, set] = {}

    def join(left, right):
        if left != right:
            adjacent[left].add(right)
            adjacent[right].add(left)

    for link in links:
        ends = []
        for side in ("from", "to"):
            end = link.get(side) if isinstance(link, dict) else None
            if not isinstance(end, dict):
                continue
            for rank, field in ((_NODE, "node_id"), (_NETWORK, "network_id")):
                if type(end.get(field)) is int:
                    ends.append((rank, end[field]))
                    break
        if len(ends) != 2:
            continue
        # A dangling end links nothing; it is not this preview's to report.
        for end, other in (ends, ends[::-1]):
            if end in hidden and other in records:
                behind.setdefault(end, set()).add(other)
        if ends[0] in records and ends[1] in records:
            join(*ends)
    # Objects sharing a hidden bridge are drawn as directly linked.
    for members in behind.values():
        first, *rest = sorted(members)
        for other in rest:
            join(first, other)
    return records, adjacent


def _layers(group: list, adjacent: dict) -> list[list]:
    """Breadth-first layers, each ordered by where its neighbours sit in the layer above."""
    root = min(group, key=lambda vertex: (-len(adjacent[vertex]), vertex))
    depth = {root: 0}
    queue = deque([root])
    while queue:
        vertex = queue.popleft()
        for other in sorted(adjacent[vertex]):
            if other not in depth:
                depth[other] = depth[vertex] + 1
                queue.append(other)
    layers = [[] for _ in range(max(depth.values()) + 1)]
    for vertex, level in depth.items():
        layers[level].append(vertex)
    for level in range(1, len(layers)):
        above = {vertex: index for index, vertex in enumerate(layers[level - 1])}

        def barycentre(vertex):
            parents = [above[other] for other in adjacent[vertex] if other in above]
            return (sum(parents) / len(parents), vertex)

        layers[level].sort(key=barycentre)
    return layers


def _rows(adjacent: dict, width: int) -> list[list]:
    """Every object arranged into rows along the layer axis."""
    seen, groups = set(), []
    for start in sorted(adjacent):
        if start in seen or not adjacent[start]:
            continue
        group, queue = [], deque([start])
        seen.add(start)
        while queue:
            vertex = queue.popleft()
            group.append(vertex)
            for other in adjacent[vertex] - seen:
                seen.add(other)
                queue.append(other)
        groups.append(group)
    groups.sort(key=lambda group: (-len(group), min(group)))
    layers = [layer for group in groups for layer in _layers(group, adjacent)]
    alone = sorted(vertex for vertex, others in adjacent.items() if not others)
    if alone:
        layers.append(alone)
    return [layer[index:index + width] for layer in layers for index in range(0, len(layer), width)]


def positions(live: dict, options: LayoutOptions) -> dict:
    """``(rank, id) -> (left, top)`` for every object the layout places."""
    _, adjacent = _graph(live)
    rows = _rows(adjacent, options.max_per_layer)
    widest = max((len(row) for row in rows), default=0)
    across_down = options.direction == "top_down"
    along = options.column_spacing if across_down else options.row_spacing
    step = options.row_spacing if across_down else options.column_spacing
    placed = {}
    for level, row in enumerate(rows):
        # Centre each row on the widest one; whole pixels only.
        offset = (widest - len(row)) * along // 2
        for index, vertex in enumerate(row):
            cross, main = ORIGIN + offset + index * along, ORIGIN + level * step
            placed[vertex] = (cross, main) if across_down else (main, cross)
    return placed


def preview_layout(live: dict, options: LayoutOptions, *, filename: str) -> dict:
    """The proposed batch for one snapshot of the lab. Pure: ``live`` is not changed."""
    from app.routers import labs

    lab_id = str(live.get("id") or "")
    if not lab_id or len(lab_id) > 255:
        raise EditError(422, "lab_unidentified", "The lab has no usable id, so a change cannot be pinned to it.")
    placed = positions(live, options)
    moves = {"nodes": [], "networks": []}
    for (rank, object_id), (left, top) in sorted(placed.items()):
        kind = "nodes" if rank == _NODE else "networks"
        record = live[kind][str(object_id)]
        if (record.get("left"), record.get("top")) != (left, top):
            moves[kind].append({"id": object_id, "left": left, "top": top})
    moved = len(moves["nodes"]) + len(moves["networks"])
    revision = labs._lab_revision(live)
    batch = None
    if moved:
        batch = LabEditBatch.model_validate({
            "expected_revision": revision, "expected_lab_id": lab_id,
            "layout": {kind: entries for kind, entries in moves.items() if entries},
        }).model_dump(exclude_unset=True)
    return {
        "lab": {"id": lab_id, "path": "/" + filename, "filename": filename},
        "revision": revision, "changed": bool(moved), "objects": len(placed), "moved": moved, "batch": batch,
    }
