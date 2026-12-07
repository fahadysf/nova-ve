"""#562: the ``settings`` section of a lab edit batch.

Node settings change in the same single write as the rest of a batch, by the
rules ``PUT /nodes/{id}`` applies: the two share one validation function. This
module covers each field, the refusals only an authored edit adds (a connected
interface, the owner's per-node limit, a running node), the diff, the audit row
and the ``If-Match`` precondition of the node delete route.
"""

import json
from types import SimpleNamespace

import pytest
from fastapi import HTTPException, Request

from app.dependencies import _PAT_NODE_FIELDS, _require_safe_node_fields, get_current_user
from app.main import app
from app.routers import labs
from app.routers.labs import _validate_node_update_request
from app.schemas.node import NodeUpdate
from app.services.mac_registry import mac_registry
from app.services.node_settings import NodeSettingsRefusal, check_node_settings
from app.services.resource_quota import ResourceQuotaError, ResourceQuotaService
from tests.test_lab_edits_api import (  # noqa: F401  (fixtures)
    EDIT,
    LAB,
    LAB_ID,
    NODE,
    _link,
    _node,
    alice,
    batch,
    bridges,
    client,
    lab_root,
    saved,
    trail,
    write_lab,
)

pytestmark = pytest.mark.asyncio


def settings(*entries, **sections):
    return batch(settings=list(entries), **sections)


async def apply(client, body, **kwargs):
    return await client.post(EDIT, params={"mode": "apply"}, json=body, **kwargs)


async def refusal(client, lab_root, trail, body, status, reason):
    """Both modes refuse alike; nothing is written, audited or published."""
    before = (lab_root / LAB).read_bytes()
    reports = []
    for mode in ("validate", "apply"):
        response = await client.post(EDIT, params={"mode": mode}, json=body)
        assert response.status_code == status, response.text
        assert response.json()["reason"] == reason, response.text
        reports.append(response.json())
    assert (lab_root / LAB).read_bytes() == before and trail.audit == [] and trail.published == []
    return reports[0]


def install_image(lab_root, name="router-2.0"):
    from app.config import get_settings

    path = get_settings().IMAGES_DIR / "qemu" / name
    path.mkdir(parents=True)
    (path / "hda.qcow2").write_bytes(b"test-image")


def running(monkeypatch, *node_ids):
    monkeypatch.setattr(labs, "_node_is_running", lambda data, node_id: node_id in node_ids)


def limits(monkeypatch, value):
    calls = []

    async def owner_limits(self, db, filename):
        calls.append(filename)
        if isinstance(value, Exception):
            raise value
        return value

    monkeypatch.setattr(ResourceQuotaService, "owner_limits", owner_limits)
    return calls


# --- each field -----------------------------------------------------------------------------


@pytest.mark.parametrize("field,value,before", [
    ("cpu", 4, 1), ("ram", 2048, 256), ("delay", 30, 0), ("icon", "Server.png", "Router.png"),
    ("console", "vnc", "telnet"), ("second_console", "vnc", None), ("image", "router-2.0", "router-1.0"),
])
async def test_each_setting_is_saved_and_reported(client, lab_root, trail, field, value, before):
    install_image(lab_root)
    write_lab(lab_root)
    response = await apply(client, settings({"node_id": 1, field: value}))
    assert response.status_code == 201, response.text
    data = response.json()["data"]
    assert data["revision"] == 8
    assert data["diff"]["changed"] == [
        {"node_id": 1, "node": "R1", "field": field, "before": before, "after": value},
    ]
    assert data["diff"]["interfaces_changed"] == [] and data["diff"]["restart_required"] == []
    doc = saved(lab_root)
    assert doc["nodes"]["1"][field] == value and doc["meta"]["revision"] == 8
    assert doc["nodes"]["2"] == _node(2, "R2"), "other nodes are untouched"
    assert [event.event for event in trail.audit] == ["lab.edit"]
    assert trail.published == [(LAB, "topology_updated", {"revision": 8})]


async def test_ethernet_resizes_the_interfaces_in_the_same_write(client, lab_root):
    write_lab(lab_root)
    grown = await apply(client, settings({"node_id": 1, "ethernet": 4}))
    assert grown.status_code == 201, grown.text
    node = saved(lab_root)["nodes"]["1"]
    assert node["ethernet"] == 4 and [i["index"] for i in node["interfaces"]] == [0, 1, 2, 3]
    assert [i["name"] for i in node["interfaces"]] == ["eth0", "eth1", "eth2", "eth3"]
    shrunk = await client.post(EDIT, params={"mode": "apply"}, json={
        "expected_revision": 8, "settings": [{"node_id": 1, "ethernet": 1}],
    })
    # Interface 0 is wired, 1..3 are free: the node keeps what is connected.
    assert shrunk.status_code == 201, shrunk.text
    assert [i["index"] for i in saved(lab_root)["nodes"]["1"]["interfaces"]] == [0]


async def test_ethernet_growth_names_added_interfaces_with_the_template_naming(client, lab_root):
    """#580: a node on a bay/unit template continues its names; a legacy eth node keeps eth."""
    template = labs.get_settings().TEMPLATES_DIR / "qemu" / "router.yml"
    template.write_text(template.read_text() + 'interface_naming:\n  format: "e{bay}/{unit}"\n  ports_per_bay: 2\n')
    named = [
        {"index": 0, "name": "e0/0", "planned_mac": None, "port_position": None},
        {"index": 1, "name": "e0/1", "planned_mac": None, "port_position": None},
    ]
    write_lab(lab_root, nodes={"1": {**_node(1, "R1"), "interfaces": named}, "2": _node(2, "R2")})
    grown = await apply(client, settings({"node_id": 1, "ethernet": 5}, {"node_id": 2, "ethernet": 3}))
    assert grown.status_code == 201, grown.text
    nodes = saved(lab_root)["nodes"]
    assert [i["name"] for i in nodes["1"]["interfaces"]] == ["e0/0", "e0/1", "e1/0", "e1/1", "e2/0"]
    assert [i["name"] for i in nodes["2"]["interfaces"]] == ["eth0", "eth1", "eth2"]


async def test_second_console_null_clears_it_and_an_entry_equal_to_the_stored_values_is_refused(client, lab_root):
    write_lab(lab_root, nodes={"1": {**_node(1, "R1"), "second_console": "vnc"}, "2": _node(2, "R2")})
    before = (lab_root / LAB).read_bytes()
    same = await apply(client, settings({"node_id": 1, "second_console": "vnc", "cpu": 1}))
    assert same.status_code == 422, same.text
    assert same.json()["reason"] == "invalid_edit" and "nothing to change" in same.json()["message"]
    assert (lab_root / LAB).read_bytes() == before
    # An entry with one real change among echoed values is fine; only the real change is reported.
    partly = await apply(client, settings({"node_id": 1, "second_console": "vnc", "cpu": 2}))
    assert partly.status_code == 201, partly.text
    assert [change["field"] for change in partly.json()["data"]["diff"]["changed"]] == ["cpu"]
    cleared = await client.post(EDIT, params={"mode": "apply"}, json={
        "expected_revision": 8, "settings": [{"node_id": 1, "second_console": None}],
    })
    assert cleared.status_code == 201, cleared.text
    assert cleared.json()["data"]["diff"]["changed"][0]["after"] is None
    assert saved(lab_root)["nodes"]["1"]["second_console"] is None


async def test_echoed_values_are_ignored_beside_a_real_change_and_never_checked(client, lab_root):
    """A caller (often a model) repeats stored values, an icon included: they are no change and not validated."""
    write_lab(lab_root, nodes={"1": {**_node(1, "R1"), "icon": "Retired.png"}, "2": _node(2, "R2")})
    renamed = await apply(client, settings(
        {"node_id": 1, "icon": "Retired.png", "cpu": 1}, rename=[{"node_id": 1, "name": "Edge"}],
    ))
    assert renamed.status_code == 201, renamed.text
    diff = renamed.json()["data"]["diff"]
    assert diff["changed"] == [] and diff["renamed"][0]["to"] == "Edge"
    assert saved(lab_root)["nodes"]["1"]["icon"] == "Retired.png"


async def test_settings_and_a_rename_land_in_one_revision(client, lab_root, trail):
    write_lab(lab_root)
    response = await apply(client, settings(
        {"node_id": 1, "cpu": 2}, {"node_id": 2, "ram": 512}, rename=[{"node_id": 1, "name": "Core"}],
    ))
    assert response.status_code == 201, response.text
    diff = response.json()["data"]["diff"]
    assert [(c["node"], c["field"]) for c in diff["changed"]] == [("Core", "cpu"), ("R2", "ram")]
    assert diff["renamed"] == [{"kind": "node", "id": 1, "from": "R1", "to": "Core"}]
    assert saved(lab_root)["meta"]["revision"] == 8 and len(trail.audit) == 1


async def test_validate_reports_the_diff_and_writes_nothing(client, lab_root, trail):
    write_lab(lab_root)
    before = (lab_root / LAB).read_bytes()
    response = await client.post(EDIT, json=settings({"node_id": 1, "cpu": 3}))
    assert response.status_code == 200, response.text
    assert response.json()["data"]["diff"]["changed"][0]["after"] == 3
    assert (lab_root / LAB).read_bytes() == before and trail.audit == [] and trail.published == []


async def test_the_audit_row_counts_settings_and_never_carries_values(client, lab_root, trail, monkeypatch):
    install_image(lab_root)
    running(monkeypatch, 2)
    write_lab(lab_root)
    response = await apply(client, settings(
        {"node_id": 1, "icon": "Server.png", "image": "router-2.0", "interfaces": [
            {"index": 1, "planned_mac": "02:00:00:00:00:11"},
        ]},
        {"node_id": 2, "ram": 1024},
    ))
    assert response.status_code == 201, response.text
    detail = trail.audit[0].detail
    assert detail["settings"] == {"nodes": 2, "fields": 3, "interfaces": 1, "restart_required": 1}
    rendered = json.dumps(detail)
    assert "Server.png" not in rendered and "router-2.0" not in rendered and "02:00:00:00:00:11" not in rendered


# --- schema and shape ----------------------------------------------------------------------


@pytest.mark.parametrize("entry", [
    {"node_id": 1, "cpu": 2, "extras": {"arch": "x86_64"}},
    {"node_id": 1, "cpu": 2, "placement_host_id": "host-1"},
    {"node_id": 1, "cpu": 2, "name": "Renamed"},
    {"node_id": 1, "cpu": 2, "interfaces": [{"index": 0, "planned_mac": "02:00:00:00:00:01", "extra": 1}]},
    {"node_id": 1},
    {"node_id": 1, "interfaces": []},
    {"node_id": 1, "cpu": None},
    {"node_id": 1, "console": None},
    {"node_id": 1, "cpu": 0},
    {"node_id": 1, "ram": -1},
    {"node_id": 1, "ethernet": 257},
    {"node_id": 1, "delay": -1},
    {"node_id": 1, "console": "spice"},
    {"node_id": 1, "icon": "../etc/passwd"},
    {"node_id": 0, "cpu": 2},
    {"node_id": 1, "interfaces": [{"index": 0}]},
    {"node_id": 1, "interfaces": [{"index": 0, "planned_mac": "01:00:5e:00:00:01"}]},
    {"node_id": 1, "interfaces": [{"index": 0, "planned_mac": "not-a-mac"}]},
    {"node_id": 1, "interfaces": [{"index": 0, "port_position": {"side": "up", "offset": 0.5}}]},
    {"node_id": 1, "interfaces": [{"index": 0, "port_position": {"side": "top", "offset": 1.5}}]},
])
async def test_a_malformed_entry_is_refused_before_the_lab_is_read(client, lab_root, trail, entry):
    write_lab(lab_root)
    report = await refusal(client, lab_root, trail, settings(entry), 422, "invalid_batch")
    assert all("input" not in error for error in report["detail"])


async def test_a_batch_counts_each_entry_and_each_interface_entry(client, lab_root, trail):
    write_lab(lab_root)
    # 100 entries with one interface entry each is 200 operations; one more is too many.
    entry = {"node_id": 1, "interfaces": [{"index": 0, "port_position": None}]}
    report = await refusal(client, lab_root, trail, settings(*[entry] * 101), 422, "invalid_batch")
    assert "201" in json.dumps(report["detail"]) or "up to 200" in json.dumps(report["detail"])


async def test_a_node_listed_twice_a_missing_node_and_a_renamed_away_node(client, lab_root, trail):
    write_lab(lab_root)
    twice = await refusal(
        client, lab_root, trail, settings({"node_id": 1, "cpu": 2}, {"node_id": 1, "ram": 512}), 422, "invalid_edit",
    )
    assert twice["message"] == "settings[1]: node 1 is changed twice" and twice["path"] == "settings[1]"
    missing = await refusal(client, lab_root, trail, settings({"node_id": 9, "cpu": 2}), 422, "invalid_edit")
    assert missing["message"] == "settings[0]: the lab has no node 9" and missing["node_id"] == 9


# --- the rules shared with PUT /nodes/{id} ---------------------------------------------------


async def test_an_image_that_is_not_installed_is_refused_with_the_node_routes_message(client, lab_root, trail):
    write_lab(lab_root)
    report = await refusal(client, lab_root, trail, settings({"node_id": 1, "image": "ghost-9"}), 422, "invalid_edit")
    expected = "Image ghost-9 is not available for template router (qemu)."
    assert report["message"] == f"settings[0]: {expected}"
    put = await client.put(f"/api/labs/{LAB}/nodes/1", json={"image": "ghost-9"})
    assert put.json() == {"code": 400, "status": "fail", "message": expected}


async def test_an_unknown_icon_is_refused_and_a_catalog_icon_accepted(client, lab_root, trail):
    write_lab(lab_root)
    report = await refusal(client, lab_root, trail, settings({"node_id": 1, "icon": "Nothing.png"}), 422, "invalid_edit")
    assert report["message"].startswith("settings[0]: Icon 'Nothing.png' is not in the icon catalog. Valid icons include: ")
    ok = await apply(client, settings({"node_id": 1, "icon": ""}))
    assert ok.status_code == 201 and saved(lab_root)["nodes"]["1"]["icon"] == ""


async def test_a_console_the_node_type_lacks_is_refused_with_the_node_routes_message(client, lab_root, trail):
    write_lab(lab_root, nodes={"1": {**_node(1, "R1"), "type": "iol"}, "2": _node(2, "R2")})
    report = await refusal(client, lab_root, trail, settings({"node_id": 1, "console": "rdp"}), 422, "invalid_edit")
    message = "Console mode 'rdp' is not supported for iol nodes; supported modes: telnet."
    assert report["message"] == f"settings[0]: {message}"
    put = await client.put(f"/api/labs/{LAB}/nodes/1", json={"console": "rdp"})
    assert put.json()["message"] == message
    write_lab(lab_root)
    both = await refusal(
        client, lab_root, trail, settings({"node_id": 1, "console": "vnc", "second_console": "vnc"}), 422, "invalid_edit",
    )
    assert "must differ" in both["message"]

async def test_a_dynamips_node_ports_follow_its_slots(client, lab_root, trail):
    write_lab(lab_root, nodes={"1": {**_node(1, "R1"), "type": "dynamips"}, "2": _node(2, "R2")})
    report = await refusal(client, lab_root, trail, settings({"node_id": 1, "ethernet": 4}), 422, "invalid_edit")
    assert report["path"] == "settings[0].ethernet" and "slot layout" in report["message"]


async def test_the_node_route_and_an_edit_call_one_validation_function():
    node = {"name": "R1", "type": "qemu", "template": "router", "image": "router-1.0", "console": "telnet", "cpu": 1}
    # The node route returns exactly the shared function's text.
    request = NodeUpdate(cpu=4, image="router-1.0")
    with pytest.raises(NodeSettingsRefusal) as running_refusal:
        check_node_settings(node, request.model_dump(exclude_unset=True), node_running=True)
    assert _validate_node_update_request(node, request, True) == str(running_refusal.value)
    assert running_refusal.value.reason == "node_running" and running_refusal.value.fields == ("cpu",)
    # An edit lets a running node take what applies at its next start; the route does not.
    check_node_settings(node, {"cpu": 4}, node_running=True, restart_fields=("cpu", "ram", "delay"))
    assert _validate_node_update_request(node, NodeUpdate(cpu=4), False) is None
    assert _validate_node_update_request(node, NodeUpdate(cpu=4), True) == "Stop the node before changing: cpu."
    with pytest.raises(NodeSettingsRefusal, match="Unsupported node field update: bogus."):
        check_node_settings(node, {"bogus": 1}, node_running=False)


async def test_put_node_behaves_as_before(client, lab_root, trail, monkeypatch):
    write_lab(lab_root)
    ok = await client.put(f"/api/labs/{LAB}/nodes/1", json={"cpu": 3, "name": "R1b"})
    assert ok.status_code == 200 and ok.json()["code"] == 200 and ok.json()["data"]["cpu"] == 3
    running(monkeypatch, 1)
    blocked = await client.put(f"/api/labs/{LAB}/nodes/1", json={"ram": 512})
    assert blocked.json() == {"code": 400, "status": "fail", "message": "Stop the node before changing: ram."}
    echoed = await client.put(f"/api/labs/{LAB}/nodes/1", json={"name": "R1c", "ram": 256})
    assert echoed.json()["code"] == 200, "an unchanged field does not block a running node"


# --- connected interfaces ---------------------------------------------------------------------


def wired_node_one(lab_root):
    links = [_link("lnk_001", 1, 0, 1), _link("lnk_002", 2, 0, 1), _link("lnk_003", 1, 2, 1)]
    return write_lab(lab_root, nodes={"1": _node(1, "R1", ethernet=4), "2": _node(2, "R2")}, links=links)


async def test_ethernet_below_a_connected_interface_is_refused_naming_it(client, lab_root, trail):
    wired_node_one(lab_root)
    report = await refusal(client, lab_root, trail, settings({"node_id": 1, "ethernet": 2}), 409, "interface_linked")
    assert report["path"] == "settings[0].ethernet" and report["node_id"] == 1 and report["interface_index"] == 2
    assert "interface 2 (eth2) of R1 is connected" in report["message"]
    ok = await apply(client, settings({"node_id": 1, "ethernet": 3}))
    assert ok.status_code == 201, ok.text
    assert len(saved(lab_root)["nodes"]["1"]["interfaces"]) == 3


async def test_a_batch_can_remove_the_link_and_then_shrink_the_node(client, lab_root, trail, bridges):
    wired_node_one(lab_root)
    body = settings(
        {"node_id": 1, "ethernet": 2},
        expected_lab_id=LAB_ID,
        remove={"links": [{"link_id": "lnk_003", "from": {"node_id": 1, "interface_index": 2}, "to": {"network_id": 1}}]},
    )
    response = await apply(client, body)
    assert response.status_code == 201, response.text
    assert len(saved(lab_root)["nodes"]["1"]["interfaces"]) == 2


async def test_a_new_link_can_use_an_interface_the_same_batch_adds(client, lab_root):
    write_lab(lab_root)
    response = await apply(client, settings(
        {"node_id": 1, "ethernet": 4},
        add={"links": [{"ref": "extra", "from": {"node_id": 1, "interface_index": 3}, "to": {"network_id": 1}}]},
    ))
    assert response.status_code == 201, response.text
    assert saved(lab_root)["links"][-1]["from"] == {"node_id": 1, "interface_index": 3}


# --- the lab owner's per-node limit -------------------------------------------------------------


@pytest.mark.parametrize("entry,path", [
    ({"node_id": 1, "cpu": 3}, "settings[0].cpu"), ({"node_id": 1, "ram": 600}, "settings[0].ram"),
])
async def test_a_setting_above_the_owners_limit_is_refused(client, lab_root, trail, monkeypatch, entry, path):
    limits(monkeypatch, (2, 512))
    write_lab(lab_root)
    report = await refusal(client, lab_root, trail, settings(entry), 409, "quota_exceeded")
    assert report["path"] == path and report["node_id"] == 1


async def test_a_setting_at_the_limit_unchanged_values_and_unlimited_owners_pass(client, lab_root, monkeypatch):
    calls = limits(monkeypatch, (2, 512))
    write_lab(lab_root, nodes={"1": {**_node(1, "R1"), "cpu": 8}, "2": _node(2, "R2")})
    at_limit = await apply(client, settings({"node_id": 1, "cpu": 8, "ram": 512}, {"node_id": 2, "cpu": 2}))
    assert at_limit.status_code == 201, at_limit.text
    assert calls == [LAB], "the owner is read once per request"
    limits(monkeypatch, (-1, -1))
    unlimited = await client.post(EDIT, params={"mode": "apply"}, json={
        "expected_revision": 8, "settings": [{"node_id": 1, "cpu": 64, "ram": 1_000_000}],
    })
    assert unlimited.status_code == 201, unlimited.text


async def test_nodes_a_batch_adds_are_held_to_the_limit_too(client, lab_root, trail, monkeypatch):
    limits(monkeypatch, (2, 512))
    write_lab(lab_root)
    big = dict(NODE, cpu=4)
    report = await refusal(client, lab_root, trail, batch(add={"nodes": [big]}), 409, "quota_exceeded")
    assert report["path"] == "add.nodes[0].cpu" and report["node_id"] == 3
    fits = await apply(client, batch(add={"nodes": [NODE]}))
    assert fits.status_code == 201, fits.text


async def test_the_owner_is_read_only_when_a_batch_can_change_cpu_or_ram(client, lab_root, monkeypatch):
    calls = limits(monkeypatch, (1, 1))
    write_lab(lab_root)
    assert (await apply(client, settings({"node_id": 1, "delay": 5}, rename=[{"node_id": 2, "name": "B"}]))).status_code == 201
    assert calls == []


async def test_an_owner_that_cannot_be_resolved_stops_the_batch(client, lab_root, trail, monkeypatch):
    limits(monkeypatch, ResourceQuotaError("The registered lab owner could not be resolved."))
    write_lab(lab_root)
    report = await refusal(client, lab_root, trail, settings({"node_id": 1, "cpu": 2}), 409, "quota_unresolved")
    assert "Nothing was changed" in report["message"]


# --- running nodes -------------------------------------------------------------------------------


async def test_a_running_node_takes_cpu_ram_and_delay_for_its_next_start(client, lab_root, trail, monkeypatch):
    running(monkeypatch, 1)
    write_lab(lab_root)
    response = await apply(client, settings({"node_id": 1, "cpu": 2, "ram": 512, "delay": 4, "icon": "Server.png"}))
    assert response.status_code == 201, response.text
    diff = response.json()["data"]["diff"]
    assert diff["restart_required"] == [{"node_id": 1, "node": "R1", "fields": ["cpu", "ram", "delay"]}]
    assert [change["field"] for change in diff["changed"]] == ["cpu", "ram", "icon", "delay"]
    node = saved(lab_root)["nodes"]["1"]
    assert (node["cpu"], node["ram"], node["delay"], node["icon"]) == (2, 512, 4, "Server.png")


@pytest.mark.parametrize("entry,fields,path", [
    ({"image": "router-2.0"}, "image", "settings[0].image"),
    ({"ethernet": 3}, "ethernet", "settings[0].ethernet"),
    ({"console": "vnc"}, "console", "settings[0].console"),
    ({"second_console": "vnc"}, "second_console", "settings[0].second_console"),
    ({"image": "router-2.0", "ethernet": 3, "cpu": 2}, "ethernet, image", "settings[0]"),
])
async def test_a_running_node_must_be_stopped_for_the_rest(client, lab_root, trail, monkeypatch, entry, fields, path):
    install_image(lab_root)
    running(monkeypatch, 1)
    write_lab(lab_root)
    report = await refusal(client, lab_root, trail, settings({"node_id": 1, **entry}), 409, "node_running")
    assert report["message"] == f"Stop R1 before changing {fields}."
    assert report["path"] == path and report["node_id"] == 1


async def test_a_running_node_keeps_its_name_and_icon_editable(client, lab_root, monkeypatch):
    running(monkeypatch, 1)
    write_lab(lab_root)
    response = await apply(client, settings({"node_id": 1, "icon": "Server.png"}, rename=[{"node_id": 1, "name": "Edge"}]))
    assert response.status_code == 201, response.text
    assert response.json()["data"]["diff"]["restart_required"] == []


# --- interface entries -----------------------------------------------------------------------------


async def test_interface_entries_set_and_clear_a_mac_and_a_port_anchor(client, lab_root, trail):
    write_lab(lab_root)
    anchor = {"side": "left", "offset": 0.25}
    response = await apply(client, settings({"node_id": 1, "interfaces": [
        {"index": 1, "planned_mac": "02:AA:00:00:00:01", "port_position": anchor},
    ]}))
    assert response.status_code == 201, response.text
    assert response.json()["data"]["diff"]["interfaces_changed"] == [
        {"node_id": 1, "node": "R1", "index": 1, "field": "planned_mac", "before": None, "after": "02:aa:00:00:00:01"},
        {"node_id": 1, "node": "R1", "index": 1, "field": "port_position", "before": None, "after": anchor},
    ]
    interface = saved(lab_root)["nodes"]["1"]["interfaces"][1]
    assert interface["planned_mac"] == "02:aa:00:00:00:01" and interface["port_position"] == anchor
    cleared = await client.post(EDIT, params={"mode": "apply"}, json={
        "expected_revision": 8,
        "settings": [{"node_id": 1, "interfaces": [{"index": 1, "planned_mac": None, "port_position": None}]}],
    })
    assert cleared.status_code == 201, cleared.text
    assert saved(lab_root)["nodes"]["1"]["interfaces"][1]["planned_mac"] is None
    assert [change["after"] for change in cleared.json()["data"]["diff"]["interfaces_changed"]] == [None, None]


async def test_an_interface_index_must_exist_after_the_ethernet_change_of_its_entry(client, lab_root, trail):
    write_lab(lab_root)
    missing = await refusal(
        client, lab_root, trail,
        settings({"node_id": 1, "interfaces": [{"index": 3, "planned_mac": "02:00:00:00:00:03"}]}), 422, "invalid_edit",
    )
    assert missing["message"] == "settings[0].interfaces[0].index: R1 has no interface 3"
    grown = await apply(client, settings({"node_id": 1, "ethernet": 4, "interfaces": [
        {"index": 3, "planned_mac": "02:00:00:00:00:03"},
    ]}))
    assert grown.status_code == 201, grown.text
    assert saved(lab_root)["nodes"]["1"]["interfaces"][3]["planned_mac"] == "02:00:00:00:00:03"
    shrunk = await refusal_after(client, lab_root, trail, {"node_id": 1, "ethernet": 1, "interfaces": [
        {"index": 1, "port_position": None},
    ]})
    assert shrunk["path"] == "settings[0].interfaces[0]"


async def refusal_after(client, lab_root, trail, entry):
    response = await client.post(EDIT, params={"mode": "validate"}, json={"expected_revision": 8, "settings": [entry]})
    assert response.status_code == 422, response.text
    return response.json()


async def test_the_same_interface_twice_in_an_entry_is_refused(client, lab_root, trail):
    write_lab(lab_root)
    report = await refusal(client, lab_root, trail, settings({"node_id": 1, "interfaces": [
        {"index": 1, "port_position": None}, {"index": 1, "planned_mac": None},
    ]}), 422, "invalid_edit")
    assert "interface 1 is changed twice" in report["message"]


@pytest.fixture
def planned_macs():
    yield
    mac_registry.recompute_for_lab(LAB, {})


async def test_a_mac_planned_elsewhere_on_the_network_is_refused_with_a_free_suggestion(
    client, lab_root, trail, planned_macs,
):
    taken = "02:00:00:00:00:aa"
    nodes = {
        "1": {**_node(1, "R1"), "interfaces": [
            {"index": 0, "name": "eth0", "planned_mac": None, "port_position": None, "network_id": 1},
            {"index": 1, "name": "eth1", "planned_mac": None, "port_position": None},
        ]},
        "2": {**_node(2, "R2"), "interfaces": [
            {"index": 0, "name": "eth0", "planned_mac": taken, "port_position": None, "network_id": 1},
            {"index": 1, "name": "eth1", "planned_mac": None, "port_position": None},
        ]},
    }
    document = write_lab(lab_root, nodes=nodes)
    mac_registry.recompute_for_lab(LAB, json.loads(document.read_text()))
    report = await refusal(client, lab_root, trail, settings({"node_id": 1, "interfaces": [
        {"index": 0, "planned_mac": taken.upper()},
    ]}), 409, "mac_collision")
    assert report["path"] == "settings[0].interfaces[0].planned_mac" and report["node_id"] == 1
    assert report["suggested_mac"].startswith("50:00:00:") and report["suggested_mac"] != taken
    # The node's own address is not a clash with itself (it is only "nothing to change"); a free one is saved.
    own = await apply(client, settings({"node_id": 2, "interfaces": [{"index": 0, "planned_mac": taken}]}))
    assert own.status_code == 422 and own.json()["reason"] == "invalid_edit", own.text
    assert "nothing to change" in own.json()["message"]
    free = await client.post(EDIT, params={"mode": "apply"}, json={
        "expected_revision": 7, "settings": [{"node_id": 1, "interfaces": [{"index": 0, "planned_mac": "02:00:00:00:00:bb"}]}],
    })
    assert free.status_code == 201, free.text


async def test_two_interfaces_of_one_batch_cannot_claim_one_mac_on_a_network(client, lab_root, trail, planned_macs):
    interfaces = [
        {"index": 0, "name": "eth0", "planned_mac": None, "port_position": None, "network_id": 1},
        {"index": 1, "name": "eth1", "planned_mac": None, "port_position": None},
    ]
    write_lab(lab_root, nodes={
        "1": {**_node(1, "R1"), "interfaces": interfaces}, "2": {**_node(2, "R2"), "interfaces": interfaces},
    })
    mac = "02:00:00:00:00:cc"
    report = await refusal(client, lab_root, trail, settings(
        {"node_id": 1, "interfaces": [{"index": 0, "planned_mac": mac}]},
        {"node_id": 2, "interfaces": [{"index": 0, "planned_mac": mac}]},
    ), 409, "mac_collision")
    assert report["path"] == "settings[1].interfaces[0].planned_mac"


# --- preconditions and tokens ----------------------------------------------------------------------


async def test_a_stale_revision_is_refused_with_the_current_one(client, lab_root, trail):
    write_lab(lab_root)
    before = (lab_root / LAB).read_bytes()
    for mode in ("validate", "apply"):
        response = await client.post(EDIT, params={"mode": mode}, json={
            "expected_revision": 6, "settings": [{"node_id": 1, "cpu": 2}],
        })
        assert response.status_code == 412 and response.json()["revision"] == 7, response.text
    assert (lab_root / LAB).read_bytes() == before and trail.audit == []


async def test_a_restricted_token_may_change_settings_through_edits_but_not_extras(client, lab_root, monkeypatch):
    write_lab(lab_root)

    async def bearer(request: Request):
        request.state.api_token = SimpleNamespace(permits_lab=lambda filename: True)
        return alice()

    monkeypatch.setitem(app.dependency_overrides, get_current_user, bearer)
    allowed = await apply(client, settings({"node_id": 1, "cpu": 2, "ram": 512, "ethernet": 3, "image": "router-1.0"}))
    assert allowed.status_code == 201, allowed.text
    assert saved(lab_root)["nodes"]["1"]["cpu"] == 2
    for entry in ({"node_id": 1, "extras": {"arch": "x86_64"}}, {"node_id": 1, "placement_host_id": "host-1"}):
        refused = await client.post(EDIT, params={"mode": "apply"}, json={"expected_revision": 8, "settings": [entry]})
        assert refused.status_code == 422 and refused.json()["reason"] == "invalid_batch"


async def test_the_node_route_keeps_its_token_rule():
    assert _PAT_NODE_FIELDS[("PUT", "/api/labs/{lab_path:path}/nodes/{node_id}")] == frozenset({"name"})

    def put(body):
        async def read():
            return body

        return SimpleNamespace(method="PUT", json=read)

    route = "/api/labs/{lab_path:path}/nodes/{node_id}"
    await _require_safe_node_fields(put({"name": "R1"}), route)
    for body in ({"cpu": 2}, {"name": "R1", "ram": 1}, {"console": "vnc"}):
        with pytest.raises(HTTPException) as denied:
            await _require_safe_node_fields(put(body), route)
        assert denied.value.status_code == 403


# --- If-Match on DELETE /nodes/{id} -----------------------------------------------------------------


async def test_deleting_a_node_with_the_current_revision_removes_it(client, lab_root, trail):
    write_lab(lab_root)
    response = await client.delete(f"/api/labs/{LAB}/nodes/2", headers={"If-Match": '"7"'})
    assert response.status_code == 200 and response.json()["code"] == 200, response.text
    doc = saved(lab_root)
    assert "2" not in doc["nodes"] and doc["meta"]["revision"] == 8 and response.json()["revision"] == 8


async def test_deleting_a_node_with_a_stale_revision_removes_nothing(client, lab_root, trail, monkeypatch):
    write_lab(lab_root)
    before = (lab_root / LAB).read_bytes()

    async def no_teardown(*args, **kwargs):
        raise AssertionError("a stale delete must not touch the host")

    monkeypatch.setattr(labs, "_remove_runtime", no_teardown)
    response = await client.delete(f"/api/labs/{LAB}/nodes/2", headers={"If-Match": "6"})
    assert response.status_code == 412, response.text
    assert response.json() == {
        "code": 412, "status": "fail", "reason": "stale_revision",
        "message": "Lab changed elsewhere; reload and re-apply (stale revision).", "revision": 7,
    }
    assert (lab_root / LAB).read_bytes() == before and trail.published == []


async def test_a_revision_that_moves_during_the_teardown_is_caught_under_the_lock(client, lab_root, trail, monkeypatch):
    write_lab(lab_root)

    async def edit_lands(data, node_id, db):
        doc = saved(lab_root)
        doc["nodes"]["1"]["name"] = "Edited meanwhile"
        from app.services.lab_service import LabService

        LabService.write_lab_json_static(LAB, doc)
        return None

    monkeypatch.setattr(labs, "_remove_runtime", edit_lands)
    response = await client.delete(f"/api/labs/{LAB}/nodes/2", headers={"If-Match": "7"})
    assert response.status_code == 412 and response.json()["revision"] == 8, response.text
    assert "2" in saved(lab_root)["nodes"] and trail.published == []


async def test_deleting_a_node_without_the_header_is_unchanged(client, lab_root, trail):
    write_lab(lab_root)
    response = await client.delete(f"/api/labs/{LAB}/nodes/2")
    assert response.status_code == 200 and response.json()["message"] == "Node deleted successfully."
    assert "2" not in saved(lab_root)["nodes"]
