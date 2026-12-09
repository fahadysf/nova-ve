"""#438: auto-layout preview and plain-text canvas notes through the real application."""

import copy
import json
from types import SimpleNamespace

import pytest

from app.services.api_tokens import REST_PAT_ROUTES, SCOPE_LABS_READ
from app.services.lab_annotations import MAX_ANNOTATIONS, MAX_TEXT_CHARS, read_annotations
from app.services.lab_auto_layout import MAX_LAYOUT_OBJECTS, LayoutOptions, positions
from app.services.lab_edits import RECEIPTS_FIELD, LabEditBatch, request_digest
from app.services.lab_service import LabService
from tests.test_lab_edits_api import (  # noqa: F401 - fixtures are used by name
    EDIT,
    LAB,
    LAB_ID,
    _document,
    _link,
    _network,
    _node,
    alice,
    batch,
    client,
    lab_root,
    saved,
    signed_in,
    trail,
    write_lab,
)

pytestmark = pytest.mark.asyncio

AUTO = f"/api/labs/{LAB}/auto-layout"
NOTES = f"/api/labs/{LAB}/annotations"
IMPORTED = {"id": "7", "name": "txt 7", "type": "text", "data": "PGRpdj5Db3JlPC9kaXY+"}
LEGACY = {"id": 2, "left": 80, "body": "Hello"}


def note(note_id=8, text="Core site", left=40, top=60):
    return {"id": note_id, "type": "plain_text", "text": text, "left": left, "top": top}


def pinned(**sections):
    return batch(expected_lab_id=LAB_ID, **sections)


async def apply(client, body, **kwargs):
    return await client.post(EDIT, params={"mode": "apply"}, json=body, **kwargs)


# --- notes ----------------------------------------------------------------------------


async def test_notes_are_added_in_the_edit_diff_beside_preserved_records(client, lab_root, trail, monkeypatch):
    write_lab(lab_root, textobjects=[IMPORTED, LEGACY])
    body = batch(annotations={"add": [{"ref": "site", "text": "Core site\nVLAN 10 -> 20, a < b", "left": 40, "top": -8}]})
    before = (lab_root / LAB).read_bytes()

    reviewed = await client.post(EDIT, json=body)
    assert reviewed.status_code == 200, reviewed.text
    assert (lab_root / LAB).read_bytes() == before and trail.audit == []

    response = await apply(client, body)
    assert response.status_code == 201, response.text
    data = response.json()["data"]
    added = {"ref": "site", "id": 8, "text": "Core site\nVLAN 10 -> 20, a < b", "left": 40, "top": -8}
    assert data["diff"]["annotations"] == {"added": [added], "updated": [], "removed": []}
    assert reviewed.json()["data"]["diff"]["annotations"] == data["diff"]["annotations"]
    doc = saved(lab_root)
    assert doc["textobjects"][:2] == [IMPORTED, LEGACY]
    assert doc["textobjects"][2] == note(8, added["text"], 40, -8)
    assert (doc["meta"]["revision"], doc["meta"]["last_annotation_id"]) == (8, 8)
    # The trail names the note, never its text.
    assert trail.audit[0].detail["annotations"] == {"added": [8], "updated": [], "removed": []}
    assert "Core site" not in json.dumps(trail.audit[0].detail)
    assert trail.published == [(LAB, "topology_updated", {"revision": 8})]

    listed = (await client.get(NOTES)).json()["data"]
    assert listed == {
        "lab": {"id": LAB_ID, "path": "/" + LAB, "filename": LAB}, "revision": 8,
        "annotations": [{key: added[key] for key in ("id", "text", "left", "top")}],
        "unsupported": 2, "editable": True,
    }
    async def unregistered(*_args):
        return None

    monkeypatch.setattr(LabService, "get_lab_by_filename", unregistered)
    meta = (await client.get(f"/api/labs/{LAB}")).json()["data"]
    assert meta["annotations"] == listed["annotations"] and "last_annotation_id" not in meta


async def test_notes_are_updated_and_removed_and_ids_stay_retired(client, lab_root):
    write_lab(lab_root, textobjects=[note(1, "one"), IMPORTED, note(9, "nine")])
    response = await apply(client, pinned(annotations={
        "update": [{"id": 1, "left": 500}], "remove": [{"id": 9, "text": "nine"}],
        "add": [{"ref": "new", "text": "ten", "left": 0, "top": 0}],
    }))
    assert response.status_code == 201, response.text
    diff = response.json()["data"]["diff"]["annotations"]
    assert diff["updated"] == [{
        "id": 1, "from": {"text": "one", "left": 40, "top": 60}, "to": {"text": "one", "left": 500, "top": 60},
    }]
    assert diff["removed"] == [{"id": 9, "text": "nine", "left": 40, "top": 60}]
    assert diff["added"][0]["id"] == 10
    assert saved(lab_root)["textobjects"] == [note(1, "one", 500), IMPORTED, note(10, "ten", 0, 0)]


async def test_a_keyed_note_edit_replays_and_an_unchanged_update_is_not_reported(client, lab_root):
    write_lab(lab_root, textobjects=[note()])
    body = pinned(annotations={"update": [{"id": 8, "text": "Core site"}]})
    first = await apply(client, body, headers={"Idempotency-Key": "note-1"})
    again = await apply(client, body, headers={"Idempotency-Key": "note-1"})
    assert (first.status_code, again.status_code) == (201, 200)
    assert first.json()["data"]["diff"]["annotations"] == {"added": [], "updated": [], "removed": []}
    assert again.json()["data"]["diff"] == first.json()["data"]["diff"]

    doc = saved(lab_root)
    for receipt in doc["meta"][RECEIPTS_FIELD].values():
        del receipt["result"]["diff"]["annotations"]
    (lab_root / LAB).write_text(json.dumps(doc))
    older = await apply(client, body, headers={"Idempotency-Key": "note-1"})
    assert older.json()["data"]["diff"]["annotations"] == {"added": [], "updated": [], "removed": []}


@pytest.mark.parametrize("text", [
    "<script>alert(1)</script>", "<img src=x onerror=alert(1)>", "</div>", "<!-- x -->", "<?xml?>",
    "bell\x07", "carriage\r\n", "flip‮eno", "split line", "   ", "x" * (MAX_TEXT_CHARS + 1),
    "\n".join("x" * 41),
])
async def test_markup_and_control_characters_are_refused(client, lab_root, trail, text):
    write_lab(lab_root)
    before = (lab_root / LAB).read_bytes()
    for annotations in (
        {"add": [{"ref": "a", "text": text, "left": 0, "top": 0}]}, {"update": [{"id": 1, "text": text}]},
    ):
        response = await apply(client, pinned(annotations=annotations))
        assert response.status_code == 422 and response.json()["reason"] == "invalid_batch", response.text
    assert (lab_root / LAB).read_bytes() == before and trail.audit == []


@pytest.mark.parametrize("annotations", [
    {"add": [{"ref": "a", "text": "x", "left": 100_001, "top": 0}]},
    {"add": [{"ref": "a", "text": "x", "left": 0, "top": 0, "href": "file:///etc/passwd"}]},
    {"add": [{"ref": "a", "text": "x", "left": 0, "top": 0, "type": "html"}]},
    {"add": [{"ref": f"a{i}", "text": "x", "left": 0, "top": 0} for i in range(51)]},
    {"update": [{"id": 8}]},
    {"update": [{"id": 8, "text": None}]},
])
async def test_out_of_contract_note_requests_are_refused(client, lab_root, annotations):
    write_lab(lab_root, textobjects=[note()])
    response = await apply(client, pinned(annotations=annotations))
    assert response.status_code == 422 and response.json()["reason"] == "invalid_batch", response.text


@pytest.mark.parametrize("annotations", [{"update": [{"id": 8, "left": 1}]}, {"remove": [{"id": 8, "text": "Core site"}]}])
async def test_changing_a_note_needs_the_lab_identity(client, lab_root, annotations):
    write_lab(lab_root, textobjects=[note()])
    response = await apply(client, batch(annotations=annotations))
    assert response.status_code == 422 and response.json()["reason"] == "invalid_batch"


@pytest.mark.parametrize("annotations,status,reason", [
    ({"update": [{"id": 2, "left": 1}]}, 422, "invalid_edit"),  # a record we do not manage
    ({"remove": [{"id": 7, "text": "x"}]}, 422, "invalid_edit"),  # imported
    ({"remove": [{"id": 8, "text": "stale"}]}, 409, "identity_mismatch"),
    ({"remove": [{"id": 8, "text": "Core site"}] * 2}, 422, "invalid_edit"),
    ({"remove": [{"id": 8, "text": "Core site"}], "update": [{"id": 8, "left": 1}]}, 422, "invalid_edit"),
    ({"add": [{"ref": "a", "text": "x", "left": 0, "top": 0}] * 2}, 422, "invalid_edit"),
])
async def test_a_refused_note_change_saves_nothing_else_either(client, lab_root, annotations, status, reason):
    write_lab(lab_root, textobjects=[IMPORTED, LEGACY, note()])
    before = (lab_root / LAB).read_bytes()
    response = await apply(client, pinned(annotations=annotations, rename=[{"node_id": 1, "name": "Changed"}]))
    assert (response.status_code, response.json()["reason"]) == (status, reason), response.text
    assert (lab_root / LAB).read_bytes() == before


async def test_a_non_list_collection_is_preserved_and_not_editable(client, lab_root):
    imported = {"1": {"id": "1", "type": "text", "data": "PGI+eDwvYj4="}}
    write_lab(lab_root, textobjects=imported)
    response = await apply(client, batch(annotations={"add": [{"ref": "a", "text": "x", "left": 0, "top": 0}]}))
    assert (response.status_code, response.json()["reason"]) == (409, "annotations_unsupported")
    listed = (await client.get(NOTES)).json()["data"]
    assert (listed["annotations"], listed["unsupported"], listed["editable"]) == ([], 1, False)
    # Other edits leave it exactly as it was.
    assert (await apply(client, batch(rename=[{"node_id": 1, "name": "New"}]))).status_code == 201
    assert saved(lab_root)["textobjects"] == imported


async def test_invalid_stored_notes_are_never_served():
    records = [
        note(1, "<script>x</script>"), {**note(2), "html": "<b>"}, {**note(3), "left": "4"},
        {**note(4), "id": True}, note(5), note(5, "twin"), note(6), "free text", None,
    ]
    original = copy.deepcopy(records)
    view = read_annotations({"textobjects": records})
    assert [item["id"] for item in view["annotations"]] == [6]
    assert view["unsupported"] == len(records) - 1 and records == original


async def test_a_lab_holds_a_bounded_number_of_notes(client, lab_root):
    write_lab(lab_root, textobjects=[note(i) for i in range(1, MAX_ANNOTATIONS + 1)])
    response = await apply(client, batch(annotations={"add": [{"ref": "a", "text": "x", "left": 0, "top": 0}]}))
    assert response.status_code == 422 and "at most" in response.json()["message"]


async def test_batches_without_notes_keep_their_digest():
    body = batch(rename=[{"node_id": 1, "name": "x"}])
    assert "annotations" not in LabEditBatch.model_validate(body).model_dump(exclude_unset=True)
    assert request_digest(LabEditBatch.model_validate(body)) != request_digest(
        LabEditBatch.model_validate({**body, "annotations": {}}))


# --- auto-layout ----------------------------------------------------------------------


def _topology():
    """R1 - LAN - R2, R2 = R3 through a hidden bridge, R4 alone."""
    return _document(
        nodes={str(i): _node(i, f"R{i}", ethernet=4) for i in (1, 2, 3, 4)},
        networks={"1": _network(1, "LAN"), "2": _network(2, "", implicit=True, left=5, top=5)},
        links=[_link("lnk_001", 1, 0, 1), _link("lnk_002", 2, 0, 1),
               _link("lnk_003", 2, 1, 2), _link("lnk_004", 3, 0, 2)],
    )


async def test_preview_writes_nothing_and_is_applied_through_the_edit_route(client, lab_root, trail):
    doc = _topology()
    write_lab(lab_root, nodes=doc["nodes"], networks=doc["networks"], links=doc["links"], textobjects=[note()])
    before = (lab_root / LAB).read_bytes()

    response = await client.get(AUTO)
    assert response.status_code == 200, response.text
    data = response.json()["data"]
    assert (data["revision"], data["changed"], data["objects"], data["moved"]) == (7, True, 5, 5)
    proposal = data["batch"]
    assert set(proposal) == {"expected_revision", "expected_lab_id", "layout"}
    assert (proposal["expected_revision"], proposal["expected_lab_id"]) == (7, LAB_ID)
    assert (await client.get(AUTO)).json()["data"] == data
    assert (lab_root / LAB).read_bytes() == before and trail.audit == [] and trail.published == []

    assert (await client.post(EDIT, json=proposal)).status_code == 200
    assert (await apply(client, proposal)).status_code == 201
    after = saved(lab_root)
    assert after["networks"]["2"] == doc["networks"]["2"]
    assert after["links"] == doc["links"] and after["viewport"] == doc["viewport"]
    assert after["textobjects"] == [note()]
    spots = [(item["left"], item["top"]) for item in (*after["nodes"].values(), after["networks"]["1"])]
    assert len(set(spots)) == 5

    settled = (await client.get(AUTO)).json()["data"]
    assert (settled["changed"], settled["moved"], settled["batch"], settled["revision"]) == (False, 0, None, 8)
    stale = await apply(client, proposal)
    assert (stale.status_code, stale.json()["reason"]) == (412, "stale_revision")


async def test_layout_ignores_current_positions_and_record_order():
    doc = _topology()
    shuffled = copy.deepcopy(doc)
    shuffled["nodes"] = {key: {**value, "left": 999, "top": -3} for key, value in reversed(doc["nodes"].items())}
    shuffled["links"] = [
        {**link, "from": link["to"], "to": link["from"]} for link in reversed(doc["links"])
    ]
    assert positions(doc, LayoutOptions()) == positions(shuffled, LayoutOptions())


async def test_layout_layers_follow_links_in_both_directions():
    # (0, id) is a network, (1, id) a node.
    down = positions(_topology(), LayoutOptions())
    # LAN, then R1 and R2, then R3 behind R2's hidden bridge, then unlinked R4.
    assert down[(0, 1)][1] < down[(1, 1)][1] == down[(1, 2)][1] < down[(1, 3)][1] < down[(1, 4)][1]
    across = positions(_topology(), LayoutOptions(direction="left_right"))
    assert across[(0, 1)][0] < across[(1, 1)][0] == across[(1, 2)][0] < across[(1, 3)][0] < across[(1, 4)][0]
    assert (0, 2) not in down


async def test_a_wide_layer_wraps_and_objects_never_overlap():
    doc = _document(
        nodes={str(i): _node(i, f"R{i}", ethernet=1) for i in range(1, 31)},
        networks={"1": _network(1, "LAN")},
        links=[_link(f"lnk_{i:03d}", i, 0, 1) for i in range(1, 21)],
    )
    options = LayoutOptions(max_per_layer=6, column_spacing=192, row_spacing=120)
    spots = list(positions(doc, options).values())
    assert len(spots) == len(set(spots)) == 31
    assert max(sum(top == row for _, top in spots) for _, row in spots) <= 6
    assert min(left for left, _ in spots) >= 96
    for index, (left, top) in enumerate(spots):
        assert all(abs(left - x) >= 192 or abs(top - y) >= 120 for x, y in spots[index + 1:])


async def test_an_empty_lab_proposes_nothing(client, lab_root):
    write_lab(lab_root, nodes={}, networks={}, links=[])
    data = (await client.get(AUTO)).json()["data"]
    assert (data["objects"], data["changed"], data["batch"]) == (0, False, None)


@pytest.mark.parametrize("query", [
    {"direction": "sideways"}, {"column_spacing": 10}, {"row_spacing": 10_000}, {"max_per_layer": 0},
    {"command": "id"},
])
async def test_layout_options_are_bounded(client, lab_root, query):
    write_lab(lab_root)
    response = await client.get(AUTO, params=query)
    assert (response.status_code, response.json()["reason"]) == (422, "invalid_request"), response.text


async def test_layout_refuses_oversized_unidentified_and_malformed_labs(client, lab_root, monkeypatch):
    admin = alice()
    admin.role = "admin"
    signed_in(monkeypatch, admin)
    many = {str(i): _node(i, f"R{i}", ethernet=0) for i in range(1, MAX_LAYOUT_OBJECTS + 2)}
    for options, reason in (
        ({"nodes": many, "networks": {}, "links": []}, "layout_too_large"),
        ({"lab_id": ""}, "lab_unidentified"),
        ({"nodes": {"1": "broken"}, "networks": {}, "links": []}, "unreadable_lab"),
    ):
        write_lab(lab_root, **options)
        response = await client.get(AUTO)
        assert response.status_code == 422 and response.json()["reason"] == reason, response.text


@pytest.mark.parametrize("url", [AUTO, NOTES])
async def test_reads_are_scoped_to_the_account_and_need_only_the_read_scope(client, lab_root, monkeypatch, url):
    write_lab(lab_root)
    assert (await client.get(url.replace("team/exercise", "team/missing"))).status_code == 404
    outsider = alice()
    outsider.username = "bob"
    outsider.folder = "/"
    signed_in(monkeypatch, outsider)
    assert (await client.get(url)).status_code == 200

    private_lab = LAB.removeprefix("Shared/")
    private_path = lab_root / private_lab
    private_path.parent.mkdir()
    private_path.write_bytes((lab_root / LAB).read_bytes())

    async def registration(_service, filename):
        return SimpleNamespace(owner="alice", id=LAB_ID) if filename == private_lab else None

    monkeypatch.setattr(LabService, "get_lab_by_filename", registration)
    assert (await client.get(url.replace(LAB, private_lab))).status_code == 403
    suffix = url.rsplit("/", 1)[1]
    assert REST_PAT_ROUTES[("GET", f"/api/labs/{{lab_path:path}}/{suffix}")] == SCOPE_LABS_READ
