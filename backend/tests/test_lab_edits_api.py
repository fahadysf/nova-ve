"""#438: the existing-lab editor through the real application.

One bounded batch is drafted against a single snapshot, then saved under the
lab's membership lock as exactly one revision with one audit row and one
event — or nothing at all is written. Exercises the HTTP route, the revision
and identity preconditions, the stable refusals, the replay of a lost reply,
and the rollback cases.
"""

import asyncio
import hashlib
import json
from types import SimpleNamespace

import pytest
import pytest_asyncio
from fastapi import Request
from httpx import ASGITransport, AsyncClient

from app.config import get_settings
from app.dependencies import get_current_user
from app.main import app
from app.routers import labs
from app.services import audit_service, lab_edits
from app.services.host_net import HostNetInstanceIdMissing
from app.services.lab_edits import RECEIPT_LIMIT, LabEditBatch, request_digest
from app.services.lab_service import LabService
from app.services.ws_hub import ws_hub

pytestmark = pytest.mark.asyncio

LAB = "team/exercise.json"
EDIT = f"/api/labs/{LAB}/edits"
LAB_ID = "edit-lab-1"
NODE = {
    "ref": "r3", "type": "qemu", "template": "router", "image": "router-1.0", "name": "R3",
    "ethernet": 2, "cpu": 2, "ram": 256, "left": 480, "top": 120,
}
NETWORK = {"ref": "lan", "name": "Backbone", "left": 300, "top": 240}


def _interfaces(count):
    return [{"index": index, "name": f"eth{index}", "planned_mac": None, "port_position": None} for index in range(count)]


def _node(node_id, name, *, ethernet=2):
    return {
        "id": node_id, "name": name, "type": "qemu", "template": "router", "image": "router-1.0",
        "console": "telnet", "second_console": None, "status": 0, "delay": 0, "cpu": 1, "ram": 256,
        "ethernet": ethernet, "left": 96 * node_id, "top": 96, "icon": "Router.png", "width": "0",
        "config": False, "config_list": [], "sat": 0, "computed_sat": 0,
        "interfaces": _interfaces(ethernet), "extras": {"uuid": f"uuid-{node_id}", "firstmac": f"50:00:00:00:00:0{node_id}"},
    }


def _network(network_id, name, *, left=0, top=0, **extra):
    return {
        "id": network_id, "name": name, "type": "linux_bridge", "left": left, "top": top,
        "icon": "01-Cloud-Default.svg", "width": 0, "style": "Solid", "linkstyle": "Straight", "color": "",
        "label": "", "visibility": True, "implicit": False, "smart": -1, "config": {},
        "runtime": {"bridge_name": f"nove0001n{network_id}", "driver": "linux_bridge", "used_ips": [], "first_offset": 2},
        **extra,
    }


def _link(link_id, node_id, index, network_id, **extra):
    return {
        "id": link_id, "from": {"node_id": node_id, "interface_index": index}, "to": {"network_id": network_id},
        "style_override": None, "endpoint_positions": {}, "label": "", "color": "", "width": "1",
        "metrics": {"delay_ms": 0, "loss_pct": 0, "bandwidth_kbps": 0, "jitter_ms": 0}, **extra,
    }


def _document(*, lab_id=LAB_ID, revision=7, meta=None, **sections):
    doc = {
        "schema": 2, "id": lab_id, "meta": {"name": "Exercise", "author": "Instructor", "revision": revision, **(meta or {})},
        "viewport": {"x": 0.0, "y": 0.0, "zoom": 1.0},
        "nodes": {"1": _node(1, "R1"), "2": _node(2, "R2")},
        "networks": {"1": _network(1, "LAN", left=180, top=220)},
        "links": [
            _link("lnk_001", 1, 0, 1, runtime={"attach_generation": 3}),
            _link("lnk_002", 2, 0, 1, label="uplink"),
        ],
        "defaults": {"link_style": "orthogonal"},
        "textobjects": [{"id": 1, "left": 80, "body": "Hello"}], "lineobjects": [], "pictures": [],
        "tasks": [{"text": "Read the wiring"}], "configsets": {"starter": {"r1": {"config": "hostname R1\n"}}},
    }
    doc.update(sections)
    return doc


def write_lab(lab_root, **options):
    return write_raw(lab_root, json.dumps(_document(**options), indent=2))


def write_raw(lab_root, content):
    """Put a lab file on disk as given, bypassing every writer."""
    path = lab_root / LAB
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content)
    return path


def saved(lab_root):
    return json.loads((lab_root / LAB).read_text())


def batch(**sections):
    return {"expected_revision": 7, **sections}


@pytest.fixture
def lab_root(tmp_path, monkeypatch):
    instance_id = tmp_path / "instance_id"
    instance_id.write_text("test-lab-edits")
    monkeypatch.setenv("NOVA_VE_INSTANCE_ID_FILE", str(instance_id))
    settings = get_settings()
    for field in ["LABS_DIR", "IMAGES_DIR", "TEMPLATES_DIR", "USER_TEMPLATES_DIR", "TMP_DIR"]:
        path = tmp_path / field.lower()
        path.mkdir()
        monkeypatch.setattr(settings, field, path)
    (settings.LABS_DIR / "team").mkdir()
    template_dir = settings.TEMPLATES_DIR / "qemu"
    template_dir.mkdir()
    (template_dir / "router.yml").write_text(
        "type: qemu\nname: Router\ncpu: 1\nram: 128\nethernet: 2\nconsole_type: telnet\nicon_type: router\n"
    )
    image_dir = settings.IMAGES_DIR / "qemu" / "router-1.0"
    image_dir.mkdir(parents=True)
    (image_dir / "hda.qcow2").write_bytes(b"test-image")

    def unexpected_host_mutation(verb, *_args, **_kwargs):
        pytest.fail(f"the lab editor called the privileged host helper: {verb}")

    monkeypatch.setattr("app.services.host_net._invoke_helper", unexpected_host_mutation)
    return settings.LABS_DIR


@pytest.fixture(autouse=True)
def trail(monkeypatch):
    """Every audit row and event the editor emits; none reaches a database or a socket.

    Autouse in this module: a test that forgets to ask for the trail must not
    reach for a real database through the audit writer.
    """
    audit, published = [], []

    async def capture(entries):
        audit.extend(entries)

    async def publish(lab_id, event_type, payload, *args, **kwargs):
        published.append((lab_id, event_type, payload))

    monkeypatch.setattr(audit_service, "record_batch", capture)
    monkeypatch.setattr(ws_hub, "publish", publish)
    return SimpleNamespace(audit=audit, published=published)


def alice():
    return SimpleNamespace(username="alice", role="user", folder="/team", html5=True, cpu=-1, ram=-1)


@pytest_asyncio.fixture
async def client(lab_root, monkeypatch):
    monkeypatch.setitem(app.dependency_overrides, get_current_user, lambda: alice())
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://testserver") as api:
        yield api


def signed_in(monkeypatch, user):
    monkeypatch.setitem(app.dependency_overrides, get_current_user, lambda: user)


# --- one revision, one row, one event -------------------------------------------------


async def test_apply_commits_renames_layout_and_additions_as_one_revision(client, lab_root, trail):
    write_lab(lab_root)
    response = await client.post(EDIT, params={"mode": "apply"}, json=batch(
        rename=[{"node_id": 1, "name": "R1-core"}, {"network_id": 1, "name": "Campus"}],
        layout={
            "nodes": [{"id": 1, "left": 10, "top": 20}], "networks": [{"id": 1, "top": 200}],
            "viewport": {"zoom": 1.5}, "defaults": {"link_style": "bezier"},
        },
        add={
            "nodes": [NODE],
            "networks": [NETWORK],
            "links": [
                {"ref": "new_to_new", "from": {"node": "r3", "interface_index": 0}, "to": {"network": "lan"}},
                {"ref": "old_to_new", "from": {"node_id": 2, "interface_index": 1}, "to": {"network": "lan"}},
                {"ref": "new_to_old", "from": {"node": "r3", "interface_index": 1}, "to": {"network_id": 1}},
            ],
        },
    ))
    assert response.status_code == 201, response.text
    data = response.json()["data"]
    assert response.json()["code"] == 201
    assert (data["mode"], data["revision"], data["base_revision"], data["replayed"]) == ("apply", 8, 7, False)
    assert data["lab"] == {"id": LAB_ID, "path": "/" + LAB, "filename": LAB}
    assert data["refs"] == {
        "nodes": {"r3": 3}, "networks": {"lan": 2},
        "links": {"new_to_new": ["lnk_003"], "old_to_new": ["lnk_004"], "new_to_old": ["lnk_005"]},
    }
    assert data["diff"] == {
        "added": {"nodes": [3], "networks": [2], "links": ["lnk_003", "lnk_004", "lnk_005"]},
        "renamed": [{"kind": "node", "id": 1, "from": "R1", "to": "R1-core"},
                    {"kind": "network", "id": 1, "from": "LAN", "to": "Campus"}],
        "moved": {"nodes": [1], "networks": [1]},
        "viewport": {"x": 0.0, "y": 0.0, "zoom": 1.5}, "defaults": {"link_style": "bezier"},
    }
    assert data["resources"] == {"cpu": 2, "ram_mb": 256}
    assert data["lab_resources"] == {"cpu": 4, "ram_mb": 768}
    assert data["provisioning"] == "deferred"

    doc = saved(lab_root)
    assert doc["meta"]["revision"] == 8
    assert (doc["nodes"]["1"]["name"], doc["nodes"]["1"]["left"], doc["nodes"]["1"]["top"]) == ("R1-core", 10, 20)
    assert (doc["nodes"]["3"]["name"], doc["nodes"]["3"]["status"], doc["nodes"]["3"]["cpu"]) == ("R3", 0, 2)
    assert doc["networks"]["1"]["name"] == "Campus" and doc["networks"]["1"]["top"] == 200
    assert doc["networks"]["2"]["name"] == "Backbone"
    assert [link["id"] for link in doc["links"]] == ["lnk_001", "lnk_002", "lnk_003", "lnk_004", "lnk_005"]
    assert doc["links"][3]["from"] == {"node_id": 2, "interface_index": 1}
    assert doc["links"][3]["to"] == {"network_id": 2}
    # Untouched authored state and older runtime bookkeeping ride along unchanged.
    assert doc["links"][0]["runtime"] == {"attach_generation": 3} and doc["links"][1]["label"] == "uplink"
    assert doc["tasks"] == [{"text": "Read the wiring"}] and doc["configsets"]
    assert doc["meta"]["viewport_authored"] is True and doc["meta"]["author"] == "Instructor"

    assert [event.event for event in trail.audit] == ["lab.edit"]
    row = trail.audit[0]
    assert (row.actor, row.target_id, row.lab_path, row.lab_name) == ("alice", "/" + LAB, "/" + LAB, "Exercise")
    assert row.detail["revision"] == 8 and row.detail["revision_before"] == 7
    assert row.detail["added"]["nodes"] == [3] and row.detail["canvas"] == ["viewport", "defaults"]
    assert trail.published == [(LAB, "topology_updated", {"revision": 8})]

    # What other clients read is the committed topology, through the existing routes.
    nodes = (await client.get(f"/api/labs/{LAB}/nodes")).json()["data"]
    assert nodes["1"]["name"] == "R1-core" and nodes["3"]["name"] == "R3"
    links = (await client.get(f"/api/labs/{LAB}/links")).json()["data"]
    assert len(links) == 5


async def test_validate_drafts_against_one_snapshot_and_writes_nothing(client, lab_root, trail, monkeypatch):
    write_lab(lab_root)
    path = lab_root / LAB
    before = path.read_bytes()

    recomputed = []
    monkeypatch.setattr(lab_edits, "_recompute_mac_registry", lambda *args: recomputed.append(args))
    body = batch(add={"nodes": [NODE], "links": [
        {"ref": "access", "from": {"node": "r3", "interface_index": 0}, "to": {"network_id": 1}},
    ]})
    response = await client.post(EDIT, json=body)
    assert response.status_code == 200, response.text
    data = response.json()["data"]
    assert data["mode"] == "validate" and data["revision"] is None
    assert (data["base_revision"], data["replayed"], data["provisioning"]) == (7, False, "deferred")
    assert data["refs"] == {"nodes": {"r3": 3}, "networks": {}, "links": {"access": ["lnk_003"]}}
    assert data["diff"]["added"] == {"nodes": [3], "networks": [], "links": ["lnk_003"]}
    assert data["diff"]["renamed"] == [] and data["diff"]["viewport"] is None
    assert path.read_bytes() == before and trail.audit == [] and trail.published == []
    assert recomputed == [] and not list((lab_root / "team").glob("*.tmp"))

    # Apply then lands exactly what validate reported.
    applied = await client.post(EDIT, params={"mode": "apply"}, json=body)
    assert applied.status_code == 201, applied.text
    assert applied.json()["data"]["refs"] == data["refs"]
    assert applied.json()["data"]["revision"] == 8
    assert len(recomputed) == 1, "a commit refreshes the planned-MAC registry once"


async def test_apply_replays_the_batch_onto_the_file_under_the_lock_not_the_validated_plan(client, lab_root):
    write_lab(lab_root)
    validated = await client.post(EDIT, json=batch(add={"nodes": [NODE]}))
    assert validated.status_code == 200, validated.text
    # Runtime bookkeeping lands without moving the revision (#248), here after the review.
    doc = saved(lab_root)
    doc["nodes"]["1"]["status"] = 2
    doc["links"][0]["runtime"]["attach_generation"] = 4
    LabService.write_lab_json_static(LAB, doc, bump_revision=False)
    assert saved(lab_root)["meta"]["revision"] == 7

    applied = await client.post(EDIT, params={"mode": "apply"}, json=batch(add={"nodes": [NODE]}))
    assert applied.status_code == 201, applied.text
    doc = saved(lab_root)
    assert doc["nodes"]["1"]["status"] == 2, "the later bookkeeping must survive the edit"
    assert doc["links"][0]["runtime"] == {"attach_generation": 4}
    assert "3" in doc["nodes"] and doc["meta"]["revision"] == 8


async def test_a_node_to_node_link_between_existing_nodes_adds_its_bridge(client, lab_root):
    write_lab(lab_root)
    response = await client.post(EDIT, params={"mode": "apply"}, json=batch(add={"links": [{
        "ref": "p2p", "from": {"node_id": 1, "interface_index": 1}, "to": {"node_id": 2, "interface_index": 1},
        "label": "direct",
    }]}))
    assert response.status_code == 201, response.text
    data = response.json()["data"]
    assert data["refs"] == {"nodes": {}, "networks": {}, "links": {"p2p": ["lnk_003", "lnk_004"]}}
    assert data["diff"]["added"] == {"nodes": [], "networks": [], "links": ["lnk_003", "lnk_004"]}
    assert data["resources"] == {"cpu": 0, "ram_mb": 0}
    doc = saved(lab_root)
    bridge = doc["networks"]["2"]
    assert bridge["implicit"] is True and bridge["visibility"] is False
    assert [(link["from"]["node_id"], link["to"]["network_id"]) for link in doc["links"][2:]] == [(1, 2), (2, 2)]


async def test_layout_and_rename_follow_the_layout_route_semantics(client, lab_root):
    write_lab(lab_root)
    response = await client.post(EDIT, params={"mode": "apply"}, json=batch(
        rename=[{"node_id": 2, "name": "R2"}],  # the same name is not a change
        layout={"viewport": {"y": 40.5}, "defaults": {"link_style": "straight"}, "nodes": [{"id": 2, "left": 192}]},
    ))
    assert response.status_code == 201, response.text
    diff = response.json()["data"]["diff"]
    assert diff["renamed"] == [] and diff["moved"] == {"nodes": [], "networks": []}
    assert diff["viewport"] == {"x": 0.0, "y": 40.5, "zoom": 1.0}, "an omitted viewport field is kept"
    assert diff["defaults"] == {"link_style": "straight"}
    doc = saved(lab_root)
    assert doc["viewport"] == {"x": 0.0, "y": 40.5, "zoom": 1.0} and doc["nodes"]["2"]["name"] == "R2"
    assert doc["meta"]["revision"] == 8, "an applied batch is one revision even where nothing moved"


async def test_paired_appliance_is_added_with_its_internal_wiring(client, lab_root):
    (get_settings().USER_TEMPLATES_DIR / "appliance.json").write_text(json.dumps({
        "name": "Appliance", "kind": "paired",
        "nodes": [{"id": key, "image": "router-1.0", "ethernet": 2} for key in ("a", "b")],
        "links": [{"from_node": "a", "from_iface": "eth0", "to_node": "b", "to_iface": "eth1"}],
    }))
    write_lab(lab_root)
    response = await client.post(EDIT, params={"mode": "apply"}, json=batch(
        add={"nodes": [{"ref": "pair", "type": "paired", "template": "appliance", "name_overrides": {"a": "Control"}}]},
    ))
    assert response.status_code == 201, response.text
    refs = response.json()["data"]["refs"]
    assert sorted(refs["nodes"]) == ["pair.a", "pair.b"] and refs["nodes"]["pair.a"] == 3
    doc = saved(lab_root)
    assert doc["nodes"]["3"]["name"] == "Control" and doc["nodes"]["4"]["status"] == 0
    assert [link["id"] for link in doc["links"][2:]] == ["lnk_003", "lnk_004"]


# --- preconditions --------------------------------------------------------------------


async def test_stale_revision_is_refused_with_the_layout_contract(client, lab_root, trail):
    write_lab(lab_root)
    before = (lab_root / LAB).read_bytes()
    response = await client.post(EDIT, params={"mode": "apply"}, json={"expected_revision": 6, "add": {"nodes": [NODE]}})
    assert response.status_code == 412, response.text
    assert response.json() == {
        "code": 412, "status": "fail", "reason": "stale_revision", "revision": 7,
        "message": "Lab changed elsewhere; reload and re-apply (stale revision).",
    }
    assert (await client.post(EDIT, json={"expected_revision": 6, "rename": [{"node_id": 1, "name": "X"}]})).status_code == 412
    assert (lab_root / LAB).read_bytes() == before and trail.audit == [] and trail.published == []


@pytest.mark.parametrize("token,status", [('"7"', 201), ("7", 201), ("6", 412), ('"8"', 412), ("*", 412)])
async def test_if_match_is_a_second_precondition_that_must_agree(client, lab_root, token, status):
    write_lab(lab_root)
    response = await client.post(EDIT, params={"mode": "apply"}, headers={"If-Match": token}, json=batch(
        rename=[{"node_id": 1, "name": "R1-new"}],
    ))
    assert response.status_code == status, response.text
    assert (saved(lab_root)["meta"]["revision"] == 8) is (status == 201)


@pytest.mark.parametrize("mode", ["validate", "apply"])
async def test_a_replaced_lab_is_refused_by_identity(client, lab_root, trail, mode):
    write_lab(lab_root)
    before = (lab_root / LAB).read_bytes()
    body = batch(expected_lab_id="an-earlier-lab-at-this-path", rename=[{"node_id": 1, "name": "X"}])
    response = await client.post(EDIT, params={"mode": mode}, json=body)
    assert response.status_code == 409, response.text
    assert response.json()["reason"] == "lab_identity_changed"
    assert (lab_root / LAB).read_bytes() == before and trail.audit == []
    matching = await client.post(EDIT, params={"mode": mode}, json=batch(
        expected_lab_id=LAB_ID, rename=[{"node_id": 1, "name": "X"}],
    ))
    assert matching.status_code == (200 if mode == "validate" else 201), matching.text


async def test_missing_legacy_and_unreadable_labs(client, lab_root, trail):
    body = batch(rename=[{"node_id": 1, "name": "X"}])
    response = await client.post(EDIT, params={"mode": "apply"}, json=body)
    assert response.status_code == 404 and response.json()["reason"] == "lab_not_found"
    write_raw(lab_root, json.dumps({"schema": 1, "name": "legacy"}))
    response = await client.post(EDIT, params={"mode": "apply"}, json=body)
    assert response.status_code == 422, response.text
    assert (response.json()["reason"], response.json()["lab_path"]) == ("unsupported_schema", LAB)
    write_raw(lab_root, '{"schema": 2, "id": "x", "meta": {')
    response = await client.post(EDIT, params={"mode": "apply"}, json=body)
    assert response.status_code == 422 and response.json()["reason"] == "unreadable_lab"
    assert trail.audit == [] and trail.published == []


async def test_malformed_records_are_refused_not_saved(client, lab_root, monkeypatch):
    write_lab(lab_root)
    before = (lab_root / LAB).read_bytes()

    def broken(*_args, **_kwargs):
        raise KeyError("id")

    monkeypatch.setattr(lab_edits, "build_nodes", broken)
    response = await client.post(EDIT, params={"mode": "apply"}, json=batch(add={"nodes": [NODE]}))
    assert response.status_code == 422 and response.json()["reason"] == "unreadable_lab", response.text
    assert (lab_root / LAB).read_bytes() == before


# --- scope of the editor --------------------------------------------------------------


async def test_link_to_a_running_node_is_refused_before_anything_is_saved(client, lab_root, trail, monkeypatch):
    write_lab(lab_root)
    before = (lab_root / LAB).read_bytes()
    monkeypatch.setattr(labs, "_node_is_running", lambda data, node_id: node_id == 1)
    body = batch(add={"links": [{"ref": "live", "from": {"node_id": 1, "interface_index": 1}, "to": {"network_id": 1}}]})
    for mode in ("validate", "apply"):
        response = await client.post(EDIT, params={"mode": mode}, json=body)
        assert response.status_code == 409, response.text
        assert response.json() == {
            "code": 409, "status": "fail", "reason": "node_running", "path": "add.links[0]", "node_id": 1,
            "message": "add.links[0]: node 'R1' (1) is running. Stop it before connecting interface 1.",
        }
    assert (lab_root / LAB).read_bytes() == before and trail.audit == [] and trail.published == []
    # What needs no host work is fine on a running node, and so is a link to a stopped one.
    response = await client.post(EDIT, params={"mode": "apply"}, json=batch(
        rename=[{"node_id": 1, "name": "R1-new"}], layout={"nodes": [{"id": 1, "left": 11}]},
        add={"links": [{"ref": "ok", "from": {"node_id": 2, "interface_index": 1}, "to": {"network_id": 1}}]},
    ))
    assert response.status_code == 201, response.text


@pytest.mark.parametrize("section,forged", [
    ("add", {"nodes": [NODE | {"status": 2}]}),
    ("add", {"nodes": [NODE | {"config": {"run": "rm -rf /"}}]}),
    ("add", {"links": [{"ref": "l", "from": {"node": "r3", "interface_index": 0}, "to": {"network_id": 1},
                        "runtime": {"attach_generation": 9}}]}),
    ("add", {"commands": ["reboot"]}),
    ("remove", {"nodes": [1]}),
    ("update", {"nodes": [{"id": 1, "cpu": 64}]}),
    ("lab", {"name": "Renamed"}),
    ("layout", {"nodes": [{"id": 1, "cpu": 64}]}),
    ("layout", {"nodes": [{"id": 1, "name": "R1b"}]}),
    ("layout", {"links": [{"id": "lnk_001", "label": "x"}]}),
])
async def test_unsupported_edits_and_server_owned_fields_are_rejected(client, lab_root, trail, section, forged):
    write_lab(lab_root)
    before = (lab_root / LAB).read_bytes()
    response = await client.post(EDIT, params={"mode": "apply"}, json=batch(**{section: forged}))
    assert response.status_code == 422, response.text
    assert section in response.text
    assert (lab_root / LAB).read_bytes() == before and trail.audit == [] and trail.published == []


@pytest.mark.parametrize("network", [
    {"ref": "n", "name": "N", "type": "nat_cloud"},
    {"ref": "n", "name": "N", "type": "nat"},
    {"ref": "n", "name": "N", "type": "bridge_cloud", "config": {"host_bridge": "br-eth0"}},
    {"ref": "n", "name": "N", "shared": True},
    {"ref": "n", "name": "N", "config": {"dhcp": True, "cidr": "10.9.0.0/24"}},
    {"ref": "n", "name": "N", "config": {"shared_network_id": "net-1"}},
    {"ref": "n", "name": "N", "config": {"shared_cloud_id": "cloud-1"}},
    {"ref": "n", "name": "N", "config": {"service_host_id": "host-2"}},
    {"ref": "n", "name": "N", "config": {"host_bridge": "br-eth0"}},
    {"ref": "n", "name": "N", "runtime": {"bridge_name": "forged"}},
])
async def test_only_plain_l2_bridges_can_be_added(client, lab_root, network):
    write_lab(lab_root)
    before = (lab_root / LAB).read_bytes()
    response = await client.post(EDIT, params={"mode": "apply"}, json=batch(add={"networks": [network]}))
    assert response.status_code == 422, response.text
    assert (lab_root / LAB).read_bytes() == before


async def test_an_informational_cidr_is_accepted_and_a_bad_one_is_not(client, lab_root):
    write_lab(lab_root)
    good = await client.post(EDIT, params={"mode": "apply"}, json=batch(
        add={"networks": [{"ref": "n", "name": "N", "config": {"cidr": "10.81.4.0/24"}}]},
    ))
    assert good.status_code == 201, good.text
    # The canonical bridge normaliser keeps default scope fields beside the CIDR; DHCP stays off.
    config = saved(lab_root)["networks"]["2"]["config"]
    assert (config["cidr"], config["dhcp"]) == ("10.81.4.0/24", False)
    before = (lab_root / LAB).read_bytes()
    bad = await client.post(EDIT, json={"expected_revision": 8, "add": {"networks": [
        {"ref": "n", "name": "M", "config": {"cidr": "10.81.4.0/33"}},
    ]}})
    assert bad.status_code == 422 and bad.json()["message"].startswith("add.networks[0]"), bad.text
    assert (lab_root / LAB).read_bytes() == before


@pytest.mark.parametrize("change,problem", [
    ({"add": {"nodes": [dict(NODE, image="missing-image")]}}, "add.nodes[0] (r3): Image missing-image is not available"),
    ({"add": {"links": [{"ref": "l", "from": {"node": "absent", "interface_index": 0}, "to": {"network_id": 1}}]}},
     "add.links[0]: from: unknown node reference 'absent'"),
    ({"add": {"links": [{"ref": "l", "from": {"node_id": 1, "interface_index": 0}, "to": {"network_id": 1}}]}},
     "add.links[0]: from.interface_index: interface 0 is already connected"),
    ({"add": {"links": [{"ref": "l", "from": {"node_id": 99, "interface_index": 0}, "to": {"network_id": 1}}]}},
     "add.links[0]: from: unknown node id 99"),
    ({"add": {"links": [{"ref": "l", "from": {"node_id": 1, "interface_index": 1}, "to": {"network_id": 99}}]}},
     "add.links[0]: to: unknown network id 99"),
    ({"add": {"links": [{"ref": "l", "from": {"node_id": 1, "interface_index": 5}, "to": {"network_id": 1}}]}},
     "add.links[0]: from.interface_index: node has no interface 5"),
    ({"add": {"links": [
        {"ref": "l", "from": {"node_id": 1, "interface_index": 1}, "to": {"network_id": 1}},
        {"ref": "m", "from": {"node_id": 1, "interface_index": 1}, "to": {"network_id": 1}},
    ]}}, "add.links[1]"),
    ({"add": {"networks": [{"ref": "n", "name": "LAN"}]}}, "add.networks[0]: A network named 'LAN' already exists"),
    ({"add": {"networks": [NETWORK, {"ref": "n", "name": "  Backbone "}]}}, "add.networks[1]"),
    ({"add": {"nodes": [NODE, dict(NODE, ref="r3", name="Other")]}}, "add.nodes[1] (r3): duplicate node ref 'r3'"),
    ({"layout": {"nodes": [{"id": 99, "left": 5}]}}, "layout.nodes[0]: the lab has no node 99"),
    ({"layout": {"networks": [{"id": 99, "top": 5}]}}, "layout.networks[0]: the lab has no network 99"),
    ({"layout": {"nodes": [{"id": 1, "left": 5}, {"id": 1, "top": 5}]}}, "layout.nodes[1]: node 1 is moved twice"),
    ({"rename": [{"node_id": 99, "name": "X"}]}, "rename[0]: the lab has no node 99"),
    ({"rename": [{"network_id": 1, "name": "WAN"}]}, "rename[0]: a network named 'WAN' already exists"),
    ({"rename": [{"network_id": 2, "name": "X"}]}, "rename[0]: an implicit network cannot be renamed"),
    ({"rename": [{"node_id": 1, "name": "A"}, {"node_id": 1, "name": "B"}]}, "rename[1]: node 1 is renamed twice"),
])
async def test_invalid_changes_name_their_place_and_leave_the_lab_untouched(client, lab_root, trail, change, problem):
    doc = _document()
    doc["networks"]["2"] = _network(2, "", implicit=True, visibility=False)
    doc["networks"]["3"] = _network(3, "WAN")
    path = write_raw(lab_root, json.dumps(doc))
    before = path.read_bytes()
    response = await client.post(EDIT, params={"mode": "apply"}, json=batch(**change))
    assert response.status_code == 422, response.text
    assert response.json()["reason"] == "invalid_edit" and problem in response.json()["message"]
    assert path.read_bytes() == before and trail.audit == [] and trail.published == []


async def test_a_new_planned_mac_must_be_free_on_the_network_it_joins(client, lab_root):
    doc = _document()
    doc["nodes"]["1"]["interfaces"][0]["planned_mac"] = "02:00:00:00:11:22"
    write_raw(lab_root, json.dumps(doc))
    link = {"ref": "l", "from": {"node": "r3", "interface_index": 0}, "to": {"network_id": 1}}
    clash = await client.post(EDIT, json=batch(add={
        "nodes": [NODE | {"interfaces": [{"index": 0, "planned_mac": "02:00:00:00:11:22"}]}], "links": [link],
    }))
    assert clash.status_code == 422, clash.text
    assert clash.json()["message"] == (
        "add.links[0]: node 3 interface 0 and node 1 interface 0 share MAC 02:00:00:00:11:22 on network 1"
    )
    # The same interface on a network of its own is fine...
    apart = await client.post(EDIT, params={"mode": "apply"}, json=batch(add={
        "nodes": [NODE | {"interfaces": [{"index": 0, "planned_mac": "02:00:00:00:11:22"}]}],
        "networks": [NETWORK],
        "links": [{"ref": "l", "from": {"node": "r3", "interface_index": 0}, "to": {"network": "lan"}}],
    }))
    assert apart.status_code == 201, apart.text


async def test_an_older_duplicate_mac_elsewhere_does_not_block_the_batch(client, lab_root):
    doc = _document()
    # Two stored links already share a planned MAC on network 1 — not this batch's doing.
    doc["nodes"]["1"]["interfaces"][0]["planned_mac"] = "02:00:00:00:aa:01"
    doc["nodes"]["2"]["interfaces"][0]["planned_mac"] = "02:00:00:00:AA:01"
    write_raw(lab_root, json.dumps(doc))
    response = await client.post(EDIT, params={"mode": "apply"}, json=batch(
        add={"nodes": [NODE], "networks": [NETWORK],
             "links": [{"ref": "l", "from": {"node": "r3", "interface_index": 0}, "to": {"network": "lan"}}]},
    ))
    assert response.status_code == 201, response.text


@pytest.mark.parametrize("body,problem", [
    ({"expected_revision": 7}, None),
    ({"expected_revision": -1, "rename": [{"node_id": 1, "name": "X"}]}, None),
    ({"rename": [{"node_id": 1, "name": "X"}]}, None),
    ({"expected_revision": 7, "rename": [{"node_id": 1, "network_id": 1, "name": "X"}]}, "exactly one of node_id or network_id"),
    ({"expected_revision": 7, "rename": [{"name": "X"}]}, "exactly one of node_id or network_id"),
    ({"expected_revision": 7, "layout": {"nodes": [{"id": 1, "left": None, "top": 5}]}}, "cannot be null"),
    ({"expected_revision": 7, "layout": {"nodes": [{"id": 1}]}}, "give at least one of left, top"),
    ({"expected_revision": 7, "layout": {"viewport": {}}}, "give at least one of x, y, zoom"),
    ({"expected_revision": 7, "layout": {"viewport": {"x": 2, "zoom": 3}}}, "zoom"),
    ({"expected_revision": 7, "add": {"links": [
        {"ref": "l", "from": {"node": "r3", "node_id": 1, "interface_index": 0}, "to": {"network_id": 1}},
    ]}}, "exactly one of node"),
    ({"expected_revision": 7, "add": {"links": [
        {"ref": "l", "from": {"interface_index": 0}, "to": {"network_id": 1}},
    ]}}, "exactly one of node"),
    ({"expected_revision": 7, "add": {"links": [
        {"ref": "l", "from": {"node_id": 1, "interface_index": 0}, "to": {"network_id": 0}},
    ]}}, "network_id"),
    ({"expected_revision": 7, "add": {"links": [
        {"ref": "l", "from": {"node_id": 1, "interface_index": 0}, "to": {"network": "lan", "network_id": 1}},
    ]}}, "exactly one of network"),
    ({"expected_revision": 7, "add": {"nodes": [dict(NODE, ethernet=257)]}}, "ethernet"),
])
async def test_malformed_batches_are_rejected_without_echoing_the_input(client, lab_root, body, problem):
    write_lab(lab_root)
    before = (lab_root / LAB).read_bytes()
    response = await client.post(EDIT, params={"mode": "apply"}, json=body)
    assert response.status_code == 422, response.text
    payload = response.json()
    assert payload["reason"] == "invalid_batch", payload
    assert [set(error) for error in payload["detail"]] == [{"loc", "msg", "type"}] * len(payload["detail"])
    if problem:
        assert problem in response.text
    assert (lab_root / LAB).read_bytes() == before


@pytest.mark.parametrize("mode", ["validate", "apply"])
async def test_more_than_200_operations_is_not_a_batch(client, lab_root, mode):
    write_lab(lab_root)
    before = (lab_root / LAB).read_bytes()
    body = batch(
        layout={"nodes": [{"id": 1, "left": index} for index in range(200)]}, rename=[{"node_id": 1, "name": "X"}],
    )
    response = await client.post(EDIT, params={"mode": mode}, json=body)
    assert response.status_code == 422 and "up to 200 operations; this one has 201" in response.text
    assert (lab_root / LAB).read_bytes() == before


@pytest.mark.parametrize("mode", ["validate", "apply"])
async def test_nonfinite_values_are_refused_without_writes(client, lab_root, mode):
    write_lab(lab_root)
    before = (lab_root / LAB).read_bytes()
    response = await client.post(
        EDIT, params={"mode": mode}, headers={"Content-Type": "application/json"},
        content='{"expected_revision":7,"layout":{"viewport":{"x":1e999}}}',
    )
    assert response.status_code == 422 and (lab_root / LAB).read_bytes() == before


@pytest.mark.parametrize("chunked", [False, True], ids=["content-length", "chunked"])
async def test_oversized_batch_is_refused_before_it_is_parsed(client, lab_root, trail, chunked):
    write_lab(lab_root)
    before = (lab_root / LAB).read_bytes()
    body = json.dumps({"expected_revision": 7, "rename": [{"node_id": 1, "name": "x" * (1024 * 1024)}]}).encode()

    async def chunks():
        for start in range(0, len(body), 32768):
            yield body[start:start + 32768]

    response = await client.post(
        EDIT, params={"mode": "apply"}, content=chunks() if chunked else body,
        headers={"Content-Type": "application/json"},
    )
    assert response.status_code == 413, response.text[:300]
    assert response.json()["reason"] == "too_large"
    assert (lab_root / LAB).read_bytes() == before and trail.audit == []


async def test_an_unknown_mode_is_a_validation_error(client, lab_root):
    write_lab(lab_root)
    response = await client.post(EDIT, params={"mode": "preview"}, json=batch(rename=[{"node_id": 1, "name": "X"}]))
    assert response.status_code == 422 and response.json()["reason"] == "invalid_batch"


async def test_host_networking_that_cannot_be_verified_is_reported_not_saved(client, lab_root, trail, monkeypatch):
    write_lab(lab_root)
    before = (lab_root / LAB).read_bytes()

    def missing():
        raise HostNetInstanceIdMissing("no instance id")

    monkeypatch.setattr("app.services.host_net.get_instance_id", missing)
    response = await client.post(EDIT, params={"mode": "apply"}, json=batch(add={"networks": [NETWORK]}))
    assert response.status_code == 503 and response.json()["reason"] == "host_net_unavailable", response.text
    assert (lab_root / LAB).read_bytes() == before and trail.audit == []


# --- lost replies ----------------------------------------------------------------------


async def test_a_lost_reply_is_replayed_once_and_never_applied_twice(client, lab_root, trail):
    write_lab(lab_root)
    headers = {"Idempotency-Key": "rename-once"}
    body = batch(add={"nodes": [NODE]})
    first = await client.post(EDIT, params={"mode": "apply"}, headers=headers, json=body)
    assert first.status_code == 201, first.text
    committed = (lab_root / LAB).read_bytes()
    assert len(trail.audit) == 1 and len(trail.published) == 1

    again = await client.post(EDIT, params={"mode": "apply"}, headers=headers, json=body)
    assert again.status_code == 200, again.text
    assert again.json()["data"] == {**first.json()["data"], "replayed": True}
    assert (lab_root / LAB).read_bytes() == committed
    assert len(trail.audit) == 1 and len(trail.published) == 1, "a replay writes, audits and publishes nothing"

    # Without the key the same retry is stale, never a second apply.
    stale = await client.post(EDIT, params={"mode": "apply"}, json=body)
    assert stale.status_code == 412 and stale.json()["revision"] == 8
    assert (lab_root / LAB).read_bytes() == committed and len(trail.audit) == 1


async def test_a_key_is_scoped_to_its_batch_account_and_lab(client, lab_root, monkeypatch):
    write_lab(lab_root)
    headers = {"Idempotency-Key": "shared-key"}
    body = batch(rename=[{"node_id": 1, "name": "First"}])
    assert (await client.post(EDIT, params={"mode": "apply"}, headers=headers, json=body)).status_code == 201
    committed = (lab_root / LAB).read_bytes()
    for changed in (batch(rename=[{"node_id": 1, "name": "Different"}]), batch(
        rename=[{"node_id": 1, "name": "First"}], add={"nodes": [NODE]},
    )):
        conflict = await client.post(EDIT, params={"mode": "apply"}, headers=headers, json=changed)
        assert conflict.status_code == 409 and conflict.json()["reason"] == "idempotency_conflict", conflict.text
    bob = SimpleNamespace(username="bob", role="user", folder="/team", html5=True, cpu=-1, ram=-1)
    signed_in(monkeypatch, bob)
    other = await client.post(EDIT, params={"mode": "apply"}, headers=headers, json=body)
    assert other.status_code == 409 and other.json()["reason"] == "idempotency_conflict", other.text
    # ... and on a lab the first batch did not land in, even with the same revision.
    doc = _document(lab_id="edit-lab-2", revision=7)
    doc["meta"]["edit_receipts"] = json.loads(committed)["meta"]["edit_receipts"]
    (lab_root / "team" / "copy.json").write_text(json.dumps(doc))
    copied = await client.post("/api/labs/team/copy.json/edits", params={"mode": "apply"}, headers=headers, json=body)
    assert copied.status_code == 409 and copied.json()["reason"] == "idempotency_conflict", copied.text
    assert (lab_root / LAB).read_bytes() == committed


async def test_same_key_applied_concurrently_lands_once(client, lab_root, trail):
    write_lab(lab_root)
    headers = {"Idempotency-Key": "concurrent"}

    async def apply():
        return await client.post(EDIT, params={"mode": "apply"}, headers=headers, json=batch(add={"nodes": [NODE]}))

    responses = await asyncio.gather(apply(), apply())
    assert sorted(response.status_code for response in responses) == [200, 201], [r.text for r in responses]
    first, second = (response.json()["data"] for response in responses)
    assert first["refs"] == second["refs"] and first["revision"] == second["revision"] == 8
    assert len(saved(lab_root)["nodes"]) == 3 and len(trail.audit) == 1 and len(trail.published) == 1


async def test_a_lab_remembers_a_bounded_number_of_receipts(client, lab_root):
    write_lab(lab_root)
    keys = [f"rename-{index}" for index in range(RECEIPT_LIMIT + 1)]
    for index, key in enumerate(keys):
        revision = 7 + index
        response = await client.post(EDIT, params={"mode": "apply"}, headers={"Idempotency-Key": key}, json={
            "expected_revision": revision, "rename": [{"node_id": 1, "name": f"R1-{index}"}],
        })
        assert response.status_code == 201, response.text
    receipts = saved(lab_root)["meta"]["edit_receipts"]
    assert len(receipts) == RECEIPT_LIMIT
    assert list(receipts) == [hashlib.sha256(key.encode()).hexdigest() for key in keys[1:]]
    newest = await client.post(EDIT, params={"mode": "apply"}, headers={"Idempotency-Key": keys[-1]}, json={
        "expected_revision": 7 + RECEIPT_LIMIT, "rename": [{"node_id": 1, "name": f"R1-{RECEIPT_LIMIT}"}],
    })
    assert newest.status_code == 200 and newest.json()["data"]["replayed"] is True
    evicted = await client.post(EDIT, params={"mode": "apply"}, headers={"Idempotency-Key": keys[0]}, json={
        "expected_revision": 7, "rename": [{"node_id": 1, "name": "R1-0"}],
    })
    assert evicted.status_code == 412, "an evicted receipt is simply unknown: the revision precondition answers"
    assert saved(lab_root)["meta"]["revision"] == 7 + RECEIPT_LIMIT + 1, "seventeen edits, seventeen revisions"
    assert saved(lab_root)["nodes"]["1"]["name"] == f"R1-{RECEIPT_LIMIT}", "the evicted key did not rename again"


def test_request_digest_binds_exactly_what_was_asked():
    def digest(body: dict) -> str:
        return request_digest(LabEditBatch.model_validate(body))

    explicit = batch(add={"nodes": [dict(NODE, left=0)]})
    omitted = batch(add={"nodes": [dict(NODE)]})
    assert digest(explicit) != digest(omitted), "an omitted field differs from its default"
    reordered = {"add": {"nodes": [dict(NODE, left=0)]}, "expected_revision": 7}
    assert digest(explicit) == digest(reordered), "the order of JSON keys is not part of the request"
    assert digest(explicit) == digest(json.loads(json.dumps(explicit))), "a resend digests the same"
    forwards = batch(rename=[{"node_id": 1, "name": "A"}, {"node_id": 2, "name": "B"}])
    backwards = batch(rename=list(reversed(forwards["rename"])))
    assert digest(forwards) != digest(backwards), "the order of operations is part of the request"
    assert digest(batch(rename=[{"node_id": 1, "name": "A"}])) != digest(
        batch(expected_lab_id=LAB_ID, rename=[{"node_id": 1, "name": "A"}])
    )


# --- who may edit ----------------------------------------------------------------------


async def test_unauthenticated_apply_writes_nothing(client, lab_root, monkeypatch):
    write_lab(lab_root)
    before = (lab_root / LAB).read_bytes()
    monkeypatch.delitem(app.dependency_overrides, get_current_user)
    response = await client.post(EDIT, params={"mode": "apply"}, json=batch(rename=[{"node_id": 1, "name": "X"}]))
    assert response.status_code == 401 and (lab_root / LAB).read_bytes() == before


@pytest.mark.parametrize("target", ["team/exercise.json", "team/%2E%2E/other/exercise.json", "exercise.json"])
async def test_a_lab_outside_the_folder_is_denied(client, lab_root, trail, monkeypatch, target):
    # The dots are percent-encoded so the client does not normalise them away:
    # the server itself refuses a traversal segment.
    write_lab(lab_root)
    before = (lab_root / LAB).read_bytes()
    outsider = SimpleNamespace(username="carol", role="user", folder="/other", html5=True, cpu=-1, ram=-1)
    signed_in(monkeypatch, outsider)
    response = await client.post(f"/api/labs/{target}/edits", params={"mode": "apply"}, json=batch(
        rename=[{"node_id": 1, "name": "X"}],
    ))
    assert response.status_code == 403, response.text
    assert (lab_root / LAB).read_bytes() == before and trail.audit == []


@pytest.mark.parametrize("mode", ["validate", "apply"])
async def test_a_noncanonical_path_is_denied_before_the_lab_is_read(client, lab_root, trail, mode):
    write_lab(lab_root)
    before = (lab_root / LAB).read_bytes()
    (lab_root / "team" / "alias").symlink_to(lab_root / "team", target_is_directory=True)
    response = await client.post("/api/labs/team/alias/exercise.json/edits", params={"mode": mode}, json=batch(
        rename=[{"node_id": 1, "name": "X"}],
    ))
    assert response.status_code == 403, response.text
    assert (lab_root / LAB).read_bytes() == before and trail.audit == []


@pytest.mark.parametrize("permitted,status", [(False, 403), (True, 201)])
async def test_a_restricted_token_cannot_edit_outside_its_grant(client, lab_root, trail, monkeypatch, permitted, status):
    write_lab(lab_root)
    before = (lab_root / LAB).read_bytes()
    principal = SimpleNamespace(permits_lab=lambda filename: permitted)

    async def bearer(request: Request):
        # What the auth dependency does for a token: the principal rides on the request.
        request.state.api_token = principal
        return alice()

    monkeypatch.setitem(app.dependency_overrides, get_current_user, bearer)
    response = await client.post(EDIT, params={"mode": "apply"}, json=batch(rename=[{"node_id": 1, "name": "X"}]))
    assert response.status_code == status, response.text
    if not permitted:
        assert response.json() == {"code": 403, "status": "fail", "reason": "access_denied", "message": "Access denied."}
        assert (lab_root / LAB).read_bytes() == before and trail.audit == []


# --- rollback cases ----------------------------------------------------------------------


async def test_a_failed_commit_leaves_the_previous_topology_intact(client, lab_root, trail, monkeypatch):
    write_lab(lab_root)
    path = lab_root / LAB
    before = path.read_bytes()
    body = batch(rename=[{"node_id": 1, "name": "X"}])

    def disk_full(*_args, **_kwargs):
        raise OSError("disk full")

    with monkeypatch.context() as failed_disk:
        failed_disk.setattr(LabService, "write_lab_json_static", disk_full)
        response = await client.post(EDIT, params={"mode": "apply"}, json=body)
    assert response.status_code == 503, response.text
    assert response.json() == {
        "code": 503, "status": "fail", "reason": "commit_failed",
        "message": "The lab could not be saved. Nothing was changed; retry.",
    }
    assert path.read_bytes() == before and trail.audit == [] and trail.published == []
    # The same batch goes through once the disk recovers: nothing was half-applied or consumed.
    retried = await client.post(EDIT, params={"mode": "apply"}, json=body)
    assert retried.status_code == 201 and saved(lab_root)["nodes"]["1"]["name"] == "X"


async def test_a_write_torn_midway_leaves_no_partial_file(client, lab_root, trail, monkeypatch):
    write_lab(lab_root)
    path = lab_root / LAB
    before = path.read_bytes()

    def torn(data, file, **_kwargs):
        file.write("{")
        raise OSError("disk full")

    monkeypatch.setattr("app.services.lab_service.json.dump", torn)
    response = await client.post(EDIT, params={"mode": "apply"}, json=batch(add={"nodes": [NODE]}))
    assert response.status_code == 503 and response.json()["reason"] == "commit_failed"
    assert path.read_bytes() == before
    assert sorted(entry.name for entry in path.parent.iterdir()) == ["exercise.json", "exercise.json.lock"]
    assert trail.audit == [] and trail.published == []


async def test_a_refusal_after_a_success_does_not_undo_it(client, lab_root, trail):
    write_lab(lab_root)
    ok = await client.post(EDIT, params={"mode": "apply"}, json=batch(add={"nodes": [NODE]}))
    assert ok.status_code == 201, ok.text
    committed = (lab_root / LAB).read_bytes()
    refused = await client.post(EDIT, params={"mode": "apply"}, json={"expected_revision": 8, "add": {
        "nodes": [dict(NODE, ref="r4")], "links": [{"ref": "l", "from": {"node": "absent", "interface_index": 0},
                                                     "to": {"network_id": 1}}],
    }})
    assert refused.status_code == 422
    assert (lab_root / LAB).read_bytes() == committed, "nothing of the refused batch lands"
    assert len(trail.audit) == 1 and len(trail.published) == 1
