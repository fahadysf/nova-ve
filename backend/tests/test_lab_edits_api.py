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
from app.routers import lab_edits as lab_edits_router, labs
from app.services import audit_service, lab_edits
from app.services.cluster.protocol import ClusterError
from app.services.cluster.registry import cluster_registry
from app.services.cluster.service import cluster_service
from app.services.host_net import HostNetInstanceIdMissing
from app.services.lab_edits import RECEIPT_LIMIT, LabEditBatch, request_digest
from app.services.lab_service import LabService, allocate_node_id
from app.services.node_runtime_service import NodeRuntimeService
from app.services.shared_network_service import SHARED_NETWORK_PREFIX
from app.services.ws_hub import ws_hub

pytestmark = pytest.mark.asyncio

LAB = "Shared/team/exercise.json"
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


async def test_file_only_lab_metadata_excludes_saved_edit_receipts(client, lab_root, monkeypatch):
    async def unregistered(*args):
        return None

    monkeypatch.setattr(LabService, "get_lab_by_filename", unregistered)
    write_lab(lab_root, meta={lab_edits.RECEIPTS_FIELD: {"old": {"text": "removed private note"}}})
    response = await client.get(f"/api/labs/{LAB}")
    assert response.json()["data"]["revision"] == 7
    assert lab_edits.RECEIPTS_FIELD not in response.json()["data"]
    assert "removed private note" not in response.text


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
    (settings.LABS_DIR / "Shared/team").mkdir(parents=True)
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
        "removed": {"nodes": [], "networks": [], "links": []},
        "renamed": [{"kind": "node", "id": 1, "from": "R1", "to": "R1-core"},
                    {"kind": "network", "id": 1, "from": "LAN", "to": "Campus"}],
        "moved": {"nodes": [1], "networks": [1]},
        "viewport": {"x": 0.0, "y": 0.0, "zoom": 1.5}, "defaults": {"link_style": "bezier"},
        "annotations": {"added": [], "updated": [], "removed": []},
        "changed": [], "interfaces_changed": [], "restart_required": [],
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
    assert recomputed == [] and not list((lab_root / "Shared/team").glob("*.tmp"))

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
    (lab_root / "Shared/team" / "copy.json").write_text(json.dumps(doc))
    copied = await client.post("/api/labs/Shared/team/copy.json/edits", params={"mode": "apply"}, headers=headers, json=body)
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
async def test_private_and_invalid_lab_paths_are_denied(client, lab_root, trail, monkeypatch, target):
    # The dots are percent-encoded so the client does not normalise them away:
    # the server itself refuses a traversal segment.
    write_lab(lab_root)
    before = (lab_root / LAB).read_bytes()
    outsider = SimpleNamespace(username="carol", role="user", folder="/other", html5=True, cpu=-1, ram=-1)
    signed_in(monkeypatch, outsider)

    async def registration(_service, path):
        return SimpleNamespace(owner="alice") if path == "team/exercise.json" else None

    monkeypatch.setattr(LabService, "get_lab_by_filename", registration)
    response = await client.post(f"/api/labs/{target}/edits", params={"mode": "apply"}, json=batch(
        rename=[{"node_id": 1, "name": "X"}],
    ))
    assert response.status_code == 403, response.text
    assert (lab_root / LAB).read_bytes() == before and trail.audit == []


@pytest.mark.parametrize("mode", ["validate", "apply"])
async def test_a_noncanonical_path_is_denied_before_the_lab_is_read(client, lab_root, trail, mode):
    write_lab(lab_root)
    before = (lab_root / LAB).read_bytes()
    (lab_root / "Shared/team" / "alias").symlink_to(lab_root / "Shared/team", target_is_directory=True)
    response = await client.post("/api/labs/Shared/team/alias/exercise.json/edits", params={"mode": mode}, json=batch(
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


# --- removals ----------------------------------------------------------------------------

PORT_1 = {"node_id": 1, "interface_index": 0}
PORT_2 = {"node_id": 2, "interface_index": 0}
LINK_1 = {"link_id": "lnk_001", "from": PORT_1, "to": {"network_id": 1}}
LINK_2 = {"link_id": "lnk_002", "from": PORT_2, "to": {"network_id": 1}}


def removal(**sections):
    extra = {key: sections.pop(key) for key in ("add", "rename", "layout") if key in sections}
    return batch(expected_lab_id=LAB_ID, remove=sections, **extra)


def write_peer_lab(lab_root, **options):
    """R1 and R2 joined node to node (two links over a hidden bridge), plus the plain LAN on spare ports."""
    return write_lab(
        lab_root,
        networks={"1": _network(1, "LAN"), "2": _network(2, "", implicit=True, visibility=False)},
        links=[_link("lnk_001", 1, 0, 2), _link("lnk_002", 2, 0, 2)],
        **options,
    )


@pytest.fixture
def bridges(monkeypatch):
    """The bridges this host holds, by name; none unless a test adds one."""
    present = set()
    monkeypatch.setattr("app.services.host_net.bridge_exists", lambda name: name in present)
    monkeypatch.setattr("app.services.host_net.cluster_claim", lambda name: None)
    return present


async def refused(client, lab_root, trail, body, status, reason, text=""):
    """Both modes refuse alike, and nothing is written, audited or published."""
    before = (lab_root / LAB).read_bytes()
    for mode in ("validate", "apply"):
        response = await client.post(EDIT, params={"mode": mode}, json=body)
        assert response.status_code == status, response.text
        assert response.json()["reason"] == reason, response.text
        assert text in response.text, response.text
    assert (lab_root / LAB).read_bytes() == before and trail.audit == [] and trail.published == []
    return response.json()


async def test_peer_link_appearance_is_atomic_and_reports_each_changed_field(client, lab_root, trail):
    path = write_peer_lab(lab_root)
    doc = saved(lab_root)
    first, second = doc["links"]
    first["runtime"] = {"attach_generation": 4}
    second.update(style_override="orthogonal", color="#abc", width="3")
    write_raw(lab_root, json.dumps(doc))
    before = path.read_bytes()
    body = batch(expected_lab_id=LAB_ID, link_appearance=[
        {"link_id": "lnk_001", "style_override": "bezier", "label": "Peer", "color": ""},
        {"link_id": "lnk_002", "style_override": None, "color": None},
    ])
    changes = [
        {"link_id": "lnk_001", "field": "style_override", "before": None, "after": "bezier"},
        {"link_id": "lnk_001", "field": "label", "before": "", "after": "Peer"},
        {"link_id": "lnk_002", "field": "style_override", "before": "orthogonal", "after": None},
        {"link_id": "lnk_002", "field": "color", "before": "#abc", "after": None},
    ]
    validated = await client.post(EDIT, json=body)
    assert validated.status_code == 200, validated.text
    assert validated.json()["data"]["diff"]["link_appearance"] == changes
    assert path.read_bytes() == before and trail.audit == [] and trail.published == []

    headers = {"Idempotency-Key": "peer-appearance"}
    applied = await client.post(EDIT, params={"mode": "apply"}, json=body, headers=headers)
    assert applied.status_code == 201, applied.text
    data = applied.json()["data"]
    assert data["revision"] == 8 and data["diff"]["link_appearance"] == changes
    assert saved(lab_root)["links"] == [
        first | {"style_override": "bezier", "label": "Peer"},
        second | {"style_override": None, "color": None},
    ]
    assert saved(lab_root)["networks"]["2"]["implicit"] is True
    assert trail.published == [(LAB, "topology_updated", {"revision": 8})]
    assert len(trail.audit) == 1
    assert trail.audit[0].detail["link_appearance"] == {"links": 2, "fields": 4}
    assert "Peer" not in json.dumps(trail.audit[0].detail)

    replayed = await client.post(EDIT, params={"mode": "apply"}, json=body, headers=headers)
    assert replayed.status_code == 200, replayed.text
    assert replayed.json()["data"] == data | {"replayed": True}
    assert len(trail.audit) == len(trail.published) == 1

    reverted = await client.post(EDIT, params={"mode": "apply"}, json=batch(
        expected_revision=8, expected_lab_id=LAB_ID, link_appearance=[
            {"link_id": "lnk_001", "style_override": None},
            {"link_id": "lnk_002", "style_override": "orthogonal"},
        ],
    ))
    assert reverted.status_code == 201, reverted.text
    assert reverted.json()["data"]["revision"] == 9
    assert saved(lab_root)["links"] == [first | {"label": "Peer"}, second | {"color": None}]


@pytest.mark.parametrize("revision,identity,second,status,reason", [
    (7, LAB_ID, "missing", 422, "invalid_edit"),
    (7, LAB_ID, "lnk_001", 422, "invalid_edit"),
    (6, LAB_ID, "lnk_002", 412, "stale_revision"),
    (7, "replaced-lab", "lnk_002", 409, "lab_identity_changed"),
])
async def test_peer_link_appearance_refusal_preserves_both_halves(
    client, lab_root, trail, revision, identity, second, status, reason,
):
    write_peer_lab(lab_root)
    failure = await refused(client, lab_root, trail, batch(
        expected_revision=revision, expected_lab_id=identity, link_appearance=[
            {"link_id": "lnk_001", "style_override": "bezier"},
            {"link_id": second, "style_override": "straight"},
        ],
    ), status, reason)
    if reason == "invalid_edit":
        assert failure["path"] == "link_appearance[1]"
    if reason == "stale_revision":
        assert failure["revision"] == 7


async def test_link_appearance_accepts_long_imported_link_ids(client, lab_root):
    link_id = "imported-link-" + "long-identifier-" * 6
    link = _link(link_id, 1, 0, 1)
    write_lab(lab_root, links=[link])
    response = await client.post(EDIT, params={"mode": "apply"}, json=batch(
        expected_lab_id=LAB_ID, link_appearance=[{"link_id": link_id, "style_override": "straight"}],
    ))
    assert response.status_code == 201, response.text
    assert response.json()["data"]["diff"]["link_appearance"] == [
        {"link_id": link_id, "field": "style_override", "before": None, "after": "straight"},
    ]
    assert saved(lab_root)["links"] == [link | {"style_override": "straight"}]


async def test_link_appearance_reports_an_empty_diff_when_no_value_changes(client, lab_root):
    write_peer_lab(lab_root)
    response = await client.post(EDIT, json=batch(
        expected_lab_id=LAB_ID, link_appearance=[{"link_id": "lnk_001", "style_override": None}],
    ))
    assert response.status_code == 200, response.text
    assert response.json()["data"]["diff"]["link_appearance"] == []


async def test_automation_edit_output_schema_keeps_its_existing_diff():
    schema = lab_edits_router.EditResult.model_json_schema()
    assert "link_appearance" not in schema["$defs"]["EditDiff"]["properties"]


@pytest.mark.parametrize("duplicate", [False, True])
async def test_link_appearance_requires_an_unambiguous_stored_link(client, lab_root, trail, duplicate):
    doc = _document()
    if duplicate:
        doc["links"][1]["id"] = "lnk_001"
    else:
        del doc["links"]
    write_raw(lab_root, json.dumps(doc))
    await refused(client, lab_root, trail, batch(expected_lab_id=LAB_ID, link_appearance=[
        {"link_id": "lnk_001", "style_override": "bezier"},
    ]), 422, "invalid_edit", "is not unique" if duplicate else "has no link")


@pytest.mark.parametrize("identity,appearance", [
    (None, [{"link_id": "lnk_001", "style_override": None}]),
    (LAB_ID, [{"link_id": "lnk_001"}]),
    (LAB_ID, [{"link_id": "lnk_001", "style_override": "default"}]),
    (LAB_ID, [{"link_id": "lnk_001", "style_override": "bezier"}] * 201),
])
async def test_link_appearance_rejects_invalid_batches(client, lab_root, trail, identity, appearance):
    write_peer_lab(lab_root)
    await refused(client, lab_root, trail, batch(expected_lab_id=identity, link_appearance=appearance),
                  422, "invalid_batch")


async def test_removals_are_reviewed_then_saved_as_one_revision(client, lab_root, trail, bridges, monkeypatch):
    write_lab(lab_root)
    before = (lab_root / LAB).read_bytes()
    body = removal(links=[LINK_1, LINK_2], nodes=[{"node_id": 2, "name": "R2"}], networks=[{"network_id": 1, "name": "LAN"}])
    reviewed = await client.post(EDIT, json=body)
    assert reviewed.status_code == 200, reviewed.text
    assert (lab_root / LAB).read_bytes() == before and trail.audit == []

    writes = []
    write = LabService.write_lab_json_static
    monkeypatch.setattr(
        LabService, "write_lab_json_static",
        staticmethod(lambda *args, **kwargs: writes.append(args[0]) or write(*args, **kwargs)),
    )
    response = await client.post(EDIT, params={"mode": "apply"}, json=body)
    assert response.status_code == 201, response.text
    data = response.json()["data"]
    assert data["diff"]["removed"] == reviewed.json()["data"]["diff"]["removed"] == {
        "nodes": [{"id": 2, "name": "R2"}],
        "networks": [{"id": 1, "name": "LAN", "implicit": False}],
        "links": [
            {"id": "lnk_001", "from": PORT_1, "to": {"network_id": 1}},
            {"id": "lnk_002", "from": PORT_2, "to": {"network_id": 1}},
        ],
    }
    assert data["revision"] == 8 and data["lab_resources"] == {"cpu": 1, "ram_mb": 256}
    doc = saved(lab_root)
    assert writes == [LAB] and doc["meta"]["revision"] == 8
    assert list(doc["nodes"]) == ["1"] and doc["networks"] == {} and doc["links"] == []
    # What the batch did not name is as it was.
    assert doc["nodes"]["1"] == json.loads(before)["nodes"]["1"]
    assert doc["tasks"] == [{"text": "Read the wiring"}]
    assert [event.event for event in trail.audit] == ["lab.edit"]
    assert trail.audit[0].detail["removed"]["nodes"] == [{"id": 2, "name": "R2"}]
    assert trail.published == [(LAB, "topology_updated", {"revision": 8})]


async def test_removed_ids_are_never_handed_out_again(client, lab_root, bridges):
    # A lab written before the high-water marks existed has only its objects to go by.
    write_lab(lab_root)
    body = removal(
        links=[LINK_2], nodes=[{"node_id": 2, "name": "R2"}],
        add={
            "nodes": [NODE | {"name": "R2"}], "networks": [NETWORK],
            "links": [{"ref": "again", "from": {"node": "r3", "interface_index": 0}, "to": {"network_id": 1}}],
        },
    )
    response = await client.post(EDIT, params={"mode": "apply"}, json=body)
    assert response.status_code == 201, response.text
    assert response.json()["data"]["refs"] == {"nodes": {"r3": 3}, "networks": {"lan": 2}, "links": {"again": ["lnk_003"]}}


async def test_a_port_can_be_rewired_in_one_batch(client, lab_root, bridges):
    write_lab(lab_root)
    response = await client.post(EDIT, params={"mode": "apply"}, json=removal(
        links=[{"link_id": "lnk_001", "from": {"network_id": 1}, "to": PORT_1}],
        add={"networks": [NETWORK], "links": [{"ref": "moved", "from": {"node_id": 1, "interface_index": 0}, "to": {"network": "lan"}}]},
    ))
    assert response.status_code == 201, response.text
    assert [(link["id"], link["to"]) for link in saved(lab_root)["links"]] == [
        ("lnk_002", {"network_id": 1}), ("lnk_003", {"network_id": 2}),
    ]


async def test_both_halves_of_a_node_to_node_link_retire_its_hidden_bridge(client, lab_root, bridges):
    write_peer_lab(lab_root)
    legs = [
        {"link_id": "lnk_001", "from": PORT_1, "to": {"network_id": 2}},
        {"link_id": "lnk_002", "from": PORT_2, "to": {"network_id": 2}},
    ]
    response = await client.post(EDIT, params={"mode": "apply"}, json=removal(links=legs))
    assert response.status_code == 201, response.text
    assert response.json()["data"]["diff"]["removed"]["networks"] == [{"id": 2, "name": "", "implicit": True}]
    doc = saved(lab_root)
    assert list(doc["networks"]) == ["1"] and doc["links"] == []


async def test_one_half_of_a_node_to_node_link_is_not_cascaded(client, lab_root, trail, bridges):
    write_peer_lab(lab_root)
    leg = {"link_id": "lnk_001", "from": PORT_1, "to": {"network_id": 2}}
    body = await refused(client, lab_root, trail, removal(links=[leg]), 422, "invalid_edit", "lnk_002")
    assert body["path"] == "remove.links[0]"


async def test_a_hidden_bridge_present_on_the_host_keeps_its_links(client, lab_root, trail, bridges):
    write_peer_lab(lab_root)
    bridges.add("nove0001n2")
    legs = [
        {"link_id": "lnk_001", "from": PORT_1, "to": {"network_id": 2}},
        {"link_id": "lnk_002", "from": PORT_2, "to": {"network_id": 2}},
    ]
    await refused(client, lab_root, trail, removal(links=legs), 409, "network_in_use_on_host")


@pytest.mark.parametrize("sections,status,reason,text", [
    ({"links": [LINK_1 | {"from": {"node_id": 1, "interface_index": 1}}]}, 409, "identity_mismatch", "remove.links[0]"),
    ({"links": [LINK_1 | {"to": {"network_id": 2}}]}, 409, "identity_mismatch", "lnk_001"),
    ({"links": [LINK_1 | {"link_id": "lnk_009"}]}, 422, "invalid_edit", "no link"),
    ({"links": [LINK_1, LINK_1]}, 422, "invalid_edit", "remove.links[1]"),
    ({"nodes": [{"node_id": 2, "name": "R1"}]}, 409, "identity_mismatch", "remove.nodes[0]"),
    ({"nodes": [{"node_id": 9, "name": "R9"}]}, 422, "invalid_edit", "no node 9"),
    ({"nodes": [{"node_id": 2, "name": "R2"}]}, 422, "invalid_edit", "lnk_002"),
    ({"networks": [{"network_id": 1, "name": "LAN"}]}, 422, "invalid_edit", "lnk_001, lnk_002"),
    ({"networks": [{"network_id": 1, "name": "WAN"}]}, 409, "identity_mismatch", "remove.networks[0]"),
    ({"links": [LINK_1], "rename": [{"node_id": 9, "name": "X"}]}, 422, "invalid_edit", "rename[0]"),
])
async def test_a_removal_must_name_exactly_what_is_there(client, lab_root, trail, bridges, sections, status, reason, text):
    write_lab(lab_root)
    await refused(client, lab_root, trail, removal(**sections), status, reason, text)


@pytest.mark.parametrize("body", [
    batch(remove={"links": [LINK_1]}),  # no expected_lab_id
    removal(),
    removal(links=[{"link_id": "lnk_001"}]),
    removal(links=[LINK_1 | {"from": {"node_id": 1}}]),
    removal(links=[LINK_1 | {"to": {"network_id": 1, "interface_index": 0}}]),
    removal(links=[LINK_1 | {"from": {"node_id": 1, "interface_index": 0, "network_id": 1}}]),
    removal(links=[LINK_1 | {"force": True}]),
    removal(nodes=[{"node_id": 2}]),
    removal(nodes=[{"node_id": 2, "name": "R2", "wipe": True}]),
    removal(links=[LINK_1] * 101, nodes=[{"node_id": 2, "name": "R2"}] * 100),
])
async def test_a_malformed_removal_is_not_a_batch(client, lab_root, trail, bridges, body):
    write_lab(lab_root)
    await refused(client, lab_root, trail, body, 422, "invalid_batch")


@pytest.mark.parametrize("sections", [
    {"links": [LINK_2]},
    {"links": [LINK_2], "nodes": [{"node_id": 2, "name": "R2"}]},
])
async def test_nothing_of_a_running_node_is_removed(client, lab_root, trail, bridges, monkeypatch, sections):
    write_lab(lab_root)
    monkeypatch.setattr(labs, "_node_is_running", lambda data, node_id: node_id == 2)
    body = await refused(client, lab_root, trail, removal(**sections), 409, "node_running")
    assert (body["path"], body["node_id"]) == ("remove.links[0]", 2)


async def test_a_leftover_runtime_record_blocks_unplugging(client, lab_root, trail, bridges, monkeypatch):
    write_lab(lab_root)
    monkeypatch.setattr(
        NodeRuntimeService, "_runtime_record",
        lambda self, lab_id, node_id, include_stopped=False, **_: {"kind": "iol"} if include_stopped else None,
    )
    await refused(client, lab_root, trail, removal(links=[LINK_1]), 409, "node_has_runtime_data")


@pytest.mark.parametrize("held", ["disks", "assigned", "placement"])
async def test_a_node_a_host_holds_anything_of_is_not_removed(client, lab_root, trail, bridges, held):
    path = write_lab(lab_root, links=[])
    if held == "disks":
        (get_settings().TMP_DIR / LAB_ID / "2").mkdir(parents=True)
    elif held == "assigned":
        doc = json.loads(path.read_text())
        doc["nodes"]["2"]["assigned_host_id"] = "host-b"
        path.write_text(json.dumps(doc))
    else:
        cluster_registry.put({"lab_id": LAB_ID, "node_id": 2, "state": "stopped", "host_id": "host-b"}, dirty=False)
    await refused(client, lab_root, trail, removal(nodes=[{"node_id": 2, "name": "R2"}]), 409, "node_has_runtime_data")
    if held == "disks":
        assert (get_settings().TMP_DIR / LAB_ID / "2").is_dir()


async def test_a_starting_node_is_left_alone(client, lab_root, trail, bridges, monkeypatch):
    write_lab(lab_root, links=[])
    monkeypatch.setattr(cluster_service, "_starting", {(LAB_ID, 2)})
    body = removal(nodes=[{"node_id": 2, "name": "R2"}])
    await refused(client, lab_root, trail, body, 409, "operation_pending")


async def test_unknown_cluster_state_removes_nothing(client, lab_root, trail, bridges, monkeypatch):
    write_lab(lab_root)

    async def unavailable(db):
        raise ClusterError("host_unknown_state", "Cluster state cannot be loaded.", status=503)

    monkeypatch.setattr(cluster_service, "require_state", unavailable)
    await refused(client, lab_root, trail, removal(links=[LINK_1]), 503, "host_unknown_state")
    # The service refuses by itself too, for a caller that skips the route.
    monkeypatch.setattr(cluster_registry, "loaded", False)
    with pytest.raises(lab_edits.EditError) as caught:
        await lab_edits.apply_edit(LAB, LabEditBatch.model_validate(removal(links=[LINK_1])), user=alice())
    assert caught.value.reason == "host_unknown_state"


@pytest.mark.parametrize("extra,reason", [
    ({"type": "nat_cloud"}, "removal_unsupported"),
    ({"type": "bridge_cloud"}, "removal_unsupported"),
    ({"type": "pnet0"}, "removal_unsupported"),
    ({"config": {"dhcp": True}}, "removal_unsupported"),
    ({"shared": True}, "removal_unsupported"),
    ({"config": {"shared_network_id": "other:1"}}, "removal_unsupported"),
])
async def test_only_a_plain_unshared_bridge_is_removed(client, lab_root, trail, bridges, extra, reason):
    write_lab(lab_root, links=[], networks={"1": _network(1, "LAN") | extra})
    await refused(client, lab_root, trail, removal(networks=[{"network_id": 1, "name": "LAN"}]), 409, reason)


@pytest.mark.parametrize("where", ["bridge", "claim", "cluster"])
async def test_a_network_a_host_may_hold_is_not_removed(client, lab_root, trail, bridges, monkeypatch, where):
    write_lab(lab_root, links=[])
    if where == "bridge":
        bridges.add("nove0001n1")
    elif where == "claim":
        monkeypatch.setattr("app.services.host_net.cluster_claim", lambda name: {"state": "active"})
    else:
        monkeypatch.setitem(cluster_registry.hosts, "host-b", {"id": "host-b", "is_local": False, "name": "b"})
    await refused(
        client, lab_root, trail, removal(networks=[{"network_id": 1, "name": "LAN"}]), 409, "network_in_use_on_host",
    )


async def test_a_network_another_lab_joins_is_not_removed(client, lab_root, trail, bridges):
    write_lab(lab_root, links=[])
    member = _document(lab_id="other-lab", nodes={}, links=[])
    member["networks"]["1"]["config"] = {"shared_network_id": f"{SHARED_NETWORK_PREFIX}{LAB_ID}:1"}
    (lab_root / "Shared/team" / "member.json").write_text(json.dumps(member))
    await refused(client, lab_root, trail, removal(networks=[{"network_id": 1, "name": "LAN"}]), 409, "removal_unsupported")


async def test_a_removed_link_frees_its_address(client, lab_root, bridges):
    network = _network(1, "LAN")
    network["runtime"]["used_ips"] = ["10.0.0.2", "10.0.0.3"]
    write_lab(lab_root, networks={"1": network}, links=[_link("lnk_001", 1, 0, 1, runtime={"ip": "10.0.0.2"})])
    response = await client.post(EDIT, params={"mode": "apply"}, json=removal(links=[LINK_1]))
    assert response.status_code == 201, response.text
    assert saved(lab_root)["networks"]["1"]["runtime"]["used_ips"] == ["10.0.0.3"]


async def test_a_lost_removal_reply_is_replayed_and_a_stale_plan_is_refused(client, lab_root, trail, bridges, monkeypatch):
    write_lab(lab_root)
    body = removal(links=[LINK_2], nodes=[{"node_id": 2, "name": "R2"}])
    headers = {"Idempotency-Key": "remove-r2"}
    first = await client.post(EDIT, params={"mode": "apply"}, json=body, headers=headers)
    assert first.status_code == 201, first.text
    after = (lab_root / LAB).read_bytes()
    # The replay answers from the receipt, whatever the lab's nodes do since.
    monkeypatch.setattr(labs, "_node_is_running", lambda data, node_id: True)
    again = await client.post(EDIT, params={"mode": "apply"}, json=body, headers=headers)
    assert again.status_code == 200 and again.json()["data"]["replayed"] is True, again.text
    assert again.json()["data"]["diff"] == first.json()["data"]["diff"]
    for mode in ("validate", "apply"):
        stale = await client.post(EDIT, params={"mode": mode}, json=body)
        assert stale.status_code == 412 and stale.json()["revision"] == 8, stale.text
    assert (lab_root / LAB).read_bytes() == after and len(trail.audit) == 1 and len(trail.published) == 1


async def test_a_receipt_saved_before_removals_existed_still_replays(client, lab_root):
    write_lab(lab_root)
    body = batch(rename=[{"node_id": 1, "name": "X"}])
    headers = {"Idempotency-Key": "old"}
    assert (await client.post(EDIT, params={"mode": "apply"}, json=body, headers=headers)).status_code == 201
    doc = saved(lab_root)
    for receipt in doc["meta"]["edit_receipts"].values():
        del receipt["result"]["diff"]["removed"]
    write_raw(lab_root, json.dumps(doc))
    again = await client.post(EDIT, params={"mode": "apply"}, json=body, headers=headers)
    assert again.status_code == 200, again.text
    assert again.json()["data"]["diff"]["removed"] == {"nodes": [], "networks": [], "links": []}
    assert "link_appearance" not in again.json()["data"]["diff"]


async def test_a_replaced_lab_loses_nothing(client, lab_root, trail, bridges):
    write_lab(lab_root, lab_id="replacement")
    await refused(client, lab_root, trail, removal(links=[LINK_1]), 409, "lab_identity_changed")


async def test_a_failed_commit_of_a_removal_changes_nothing(client, lab_root, trail, bridges, monkeypatch):
    write_lab(lab_root)
    before = (lab_root / LAB).read_bytes()

    def fail(*args, **kwargs):
        raise OSError("disk full")

    monkeypatch.setattr(LabService, "write_lab_json_static", staticmethod(fail))
    response = await client.post(EDIT, params={"mode": "apply"}, json=removal(links=[LINK_1]))
    assert response.status_code == 503 and response.json()["reason"] == "commit_failed", response.text
    assert (lab_root / LAB).read_bytes() == before and trail.audit == [] and trail.published == []


@pytest.mark.parametrize("sections,status", [
    ({"links": [LINK_1]}, 201),
    ({"links": [LINK_2], "nodes": [{"node_id": 2, "name": "R2"}]}, 403),
    ({"links": [LINK_1, LINK_2], "networks": [{"network_id": 1, "name": "LAN"}]}, 403),
])
async def test_a_token_removes_links_but_not_nodes_or_networks(client, lab_root, trail, bridges, monkeypatch, sections, status):
    write_lab(lab_root)
    before = (lab_root / LAB).read_bytes()
    principal = SimpleNamespace(permits_lab=lambda filename: True)

    async def bearer(request: Request):
        request.state.api_token = principal
        return alice()

    monkeypatch.setitem(app.dependency_overrides, get_current_user, bearer)
    if status == 403:
        await refused(client, lab_root, trail, removal(**sections), 403, "session_required")
        assert (lab_root / LAB).read_bytes() == before
    else:
        response = await client.post(EDIT, params={"mode": "apply"}, json=removal(**sections))
        assert response.status_code == 201, response.text


async def test_edit_batch_removal_of_a_node_records_the_high_water_mark_599(client, lab_root, trail, bridges):
    write_lab(lab_root)  # nodes 1 and 2, no meta.last_node_id (legacy)
    assert "last_node_id" not in saved(lab_root)["meta"]
    body = removal(links=[LINK_2], nodes=[{"node_id": 2, "name": "R2"}])
    response = await client.post(EDIT, params={"mode": "apply"}, json=body)
    assert response.status_code == 201, response.text
    document = saved(lab_root)
    assert "2" not in document["nodes"]
    assert document["meta"]["last_node_id"] == 2
    assert allocate_node_id(document) == 3
