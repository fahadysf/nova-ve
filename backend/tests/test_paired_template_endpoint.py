"""Tests for ``POST /api/labs/{lab_path:path}/nodes/from-paired-template`` (#202).

Paired-node templates instantiate two-or-more child nodes plus the auto-link
between them in a single atomic call. The endpoint:

- 200 + ``{nodes:[...], links:[...]}`` on success
- 404 when the template_key isn't a paired template in USER_TEMPLATES_DIR
- 500 + lab.json rolled back when any phase fails (no orphan nodes)
- single-node ``/nodes/from-template`` keeps rejecting paired with 400 + new pointer

Tests build a synthetic vMX-shaped paired template directly under
``USER_TEMPLATES_DIR`` (no real Juniper images needed) and exercise the endpoint
against an empty lab.
"""

from __future__ import annotations

import copy
import json
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.dependencies import get_current_user
from app.routers import labs, listing
from app.schemas.node import NodeBatchCreate, NodeCreate, NodeFromPairedTemplate, NodeFromTemplate
from app.services import host_net
from app.services.link_service import LinkService
from app.services.template_service import TemplateService
from scripts.import_eveng.adapters import JuniperVQFXAdapter


def _admin():
    return SimpleNamespace(username="admin", role="admin", html5=True)


VMX_PAIRED_TEMPLATE = {
    "schema": 1,
    "id": "juniper-vmx",
    "name": "Juniper vMX",
    "vendor": "juniper",
    "kind": "paired",
    "nodes": [
        {
            "id": "vcp",
            "name": "vMX VCP",
            "kind": "qemu",
            "image": "vmx-vcp-22.4.qcow2",
            "cpu": 1,
            "ram": 2048,
            "ethernet": 1,
            "console": "serial",
            "interface_naming": {"explicit": ["fxp0"]},
            "extras": {"qemu_nic": "virtio-net-pci"},
        },
        {
            "id": "vfp",
            "name": "vMX VFP",
            "kind": "qemu",
            "image": "vmx-vfp-22.4.qcow2",
            "cpu": 3,
            "ram": 4096,
            "ethernet": 4,
            "console": "serial",
            "interface_naming": {"explicit": ["em0", "em1", "em2", "em3"]},
            "extras": {"qemu_nic": "virtio-net-pci"},
        },
    ],
    "links": [
        {"from_node": "vcp", "from_iface": "fxp0", "to_node": "vfp", "to_iface": "em0"},
    ],
}


@pytest.fixture()
def split_template_dirs(tmp_path):
    builtin = tmp_path / "builtin_templates"
    user = tmp_path / "user_templates"
    builtin.mkdir()
    user.mkdir()
    labs_dir = tmp_path / "labs"
    images_dir = tmp_path / "images"
    tmp_dir = tmp_path / "tmp"
    for d in (labs_dir, images_dir, tmp_dir):
        d.mkdir()
    return SimpleNamespace(
        BASE_DATA_DIR=tmp_path,
        LABS_DIR=labs_dir,
        IMAGES_DIR=images_dir,
        TMP_DIR=tmp_dir,
        TEMPLATES_DIR=builtin,
        USER_TEMPLATES_DIR=user,
        QEMU_BINARY="qemu-system-x86_64",
        QEMU_IMG_BINARY="qemu-img",
        DOCKER_HOST="unix:///var/run/docker.sock",
        SESSION_MAX_AGE=14400,
    )


@pytest.fixture()
def patched_split(monkeypatch, split_template_dirs):
    monkeypatch.setattr("app.services.template_service.get_settings", lambda: split_template_dirs)
    monkeypatch.setattr("app.services.lab_service.get_settings", lambda: split_template_dirs)
    monkeypatch.setattr("app.services.node_runtime_service.get_settings", lambda: split_template_dirs)
    monkeypatch.setattr("app.services.link_service.get_settings", lambda: split_template_dirs)
    monkeypatch.setattr("app.routers.labs.get_settings", lambda: split_template_dirs)
    return split_template_dirs


def _seed_empty_lab(settings, lab_id: str = "lab-paired") -> Path:
    lab_path = settings.LABS_DIR / "demo.json"
    lab_path.write_text(
        json.dumps(
            {
                "schema": 2,
                "id": lab_id,
                "meta": {"name": "demo"},
                "viewport": {"x": 0, "y": 0, "zoom": 1.0},
                "nodes": {},
                "networks": {},
                "links": [],
                "defaults": {"link_style": "orthogonal"},
            }
        )
    )
    return lab_path


def _seed_paired_template(settings, template: dict, key: str = "juniper-vmx") -> None:
    (settings.USER_TEMPLATES_DIR / f"{key}.json").write_text(json.dumps(template))


def _response_json(response) -> dict:
    if isinstance(response, dict):
        return response
    return json.loads(response.body)


def _response_status(response) -> int:
    if isinstance(response, dict):
        return int(response.get("code", 200))
    return int(response.status_code)


@pytest.fixture()
def paired_route_client(patched_split):
    test_app = FastAPI()
    test_app.include_router(labs.router)
    test_app.dependency_overrides[get_current_user] = _admin
    with TestClient(test_app) as client:
        yield client
    test_app.dependency_overrides.clear()


@pytest.fixture()
def template_listing_route_client(patched_split):
    test_app = FastAPI()
    test_app.include_router(listing.router)
    test_app.dependency_overrides[get_current_user] = _admin
    with TestClient(test_app) as client:
        yield client
    test_app.dependency_overrides.clear()


# ---- get_paired_user_template -------------------------------------------


def test_get_paired_user_template_returns_full_dict(patched_split):
    _seed_paired_template(patched_split, VMX_PAIRED_TEMPLATE)
    paired = TemplateService().get_paired_user_template("juniper-vmx")
    assert paired is not None
    assert paired["kind"] == "paired"
    assert len(paired["nodes"]) == 2
    assert len(paired["links"]) == 1


def test_get_paired_user_template_returns_none_for_non_paired(patched_split):
    (patched_split.USER_TEMPLATES_DIR / "csr.json").write_text(
        json.dumps({"schema": 1, "id": "csr", "kind": "qemu", "image": "csr1000v.qcow2"})
    )
    assert TemplateService().get_paired_user_template("csr") is None


def test_get_paired_user_template_rejects_empty_nodes_list(patched_split):
    _seed_paired_template(
        patched_split,
        {"schema": 1, "id": "broken", "kind": "paired", "nodes": [], "links": []},
        key="broken",
    )
    assert TemplateService().get_paired_user_template("broken") is None


# ---- catalog response ---------------------------------------------------


def test_catalog_includes_paired_templates_block(patched_split):
    _seed_paired_template(patched_split, VMX_PAIRED_TEMPLATE)
    catalog = TemplateService().build_node_catalog()
    assert "paired_templates" in catalog
    paired_entries = catalog["paired_templates"]
    assert len(paired_entries) == 1
    entry = paired_entries[0]
    assert entry["key"] == "juniper-vmx"
    assert entry["child_count"] == 2
    assert entry["link_count"] == 1
    assert entry["vendor"] == "juniper"
    assert {c["id"] for c in entry["children"]} == {"vcp", "vfp"}


def test_catalog_paired_templates_empty_when_none_exist(patched_split):
    catalog = TemplateService().build_node_catalog()
    assert catalog["paired_templates"] == []


def test_catalog_paired_setup_notes_reach_entry_children_and_synthetic_templates(patched_split):
    template = {
        **VMX_PAIRED_TEMPLATE,
        "setup_notes": "Connect VCP em1 to VFP em1.\nConfigure on the VCP.",
    }
    _seed_paired_template(patched_split, template)

    catalog = TemplateService().build_node_catalog()

    (entry,) = catalog["paired_templates"]
    assert entry["setup_notes"] == "Connect VCP em1 to VFP em1.\nConfigure on the VCP."
    assert {child["id"]: child["setup_notes"] for child in entry["children"]} == {
        "vcp": entry["setup_notes"],
        "vfp": entry["setup_notes"],
    }
    synthetic = {
        item["key"]: item
        for item in catalog["templates"]
        if item.get("paired_parent") == "juniper-vmx"
    }
    assert set(synthetic) == {"juniper-vmx__vcp", "juniper-vmx__vfp"}
    assert synthetic["juniper-vmx__vcp"]["setup_notes"] == entry["setup_notes"]


def test_catalog_paired_child_setup_notes_win_over_the_parents(patched_split):
    template = {
        **VMX_PAIRED_TEMPLATE,
        "setup_notes": "Parent guidance.",
        "nodes": [
            VMX_PAIRED_TEMPLATE["nodes"][0],
            {**VMX_PAIRED_TEMPLATE["nodes"][1], "setup_notes": "VFP-specific guidance."},
        ],
    }
    _seed_paired_template(patched_split, template)

    catalog = TemplateService().build_node_catalog()

    (entry,) = catalog["paired_templates"]
    assert {child["id"]: child["setup_notes"] for child in entry["children"]} == {
        "vcp": "Parent guidance.",
        "vfp": "VFP-specific guidance.",
    }
    synthetic = {
        item["key"]: item
        for item in catalog["templates"]
        if item.get("paired_parent") == "juniper-vmx"
    }
    assert synthetic["juniper-vmx__vfp"]["setup_notes"] == "VFP-specific guidance."
    assert synthetic["juniper-vmx__vcp"]["setup_notes"] == "Parent guidance."


# ---- POST /nodes/from-paired-template -----------------------------------


@pytest.mark.asyncio
async def test_creates_two_nodes_and_one_link(patched_split):
    settings = patched_split  # noqa: F841 — used inside the lab.json read below
    _seed_paired_template(settings, VMX_PAIRED_TEMPLATE)
    _seed_empty_lab(settings)

    response = await labs.create_nodes_from_paired_template(
        "demo.json",
        NodeFromPairedTemplate(
            template_key="juniper-vmx",
            base_left=100,
            base_top=200,
        ),
        current_user=_admin(),
    )

    assert response["code"] == 200, response
    nodes = response["data"]["nodes"]
    links = response["data"]["links"]
    assert len(nodes) == 2
    assert len(links) == 1

    # Default child name comes from the template's per-child `name` field.
    node_by_name = {n["name"]: n for n in nodes}
    assert "vMX VCP" in node_by_name
    assert "vMX VFP" in node_by_name
    vcp = node_by_name["vMX VCP"]
    assert vcp["cpu"] == 1
    assert vcp["ram"] == 2048
    assert vcp["ethernet"] == 1
    # interface_naming.explicit honored
    assert vcp["interfaces"][0]["name"] == "fxp0"
    vfp = node_by_name["vMX VFP"]
    assert vfp["interfaces"][0]["name"] == "em0"
    assert vfp["interfaces"][3]["name"] == "em3"

    # LinkService synthesizes an implicit bridge for node↔node links and returns
    # the first node↔bridge half. Confirm the returned link points to VCP's
    # fxp0 (interface_index 0) and the bridge is the other endpoint.
    link = links[0]
    assert link["from"]["node_id"] == vcp["id"]
    assert link["from"]["interface_index"] == 0
    assert "network_id" in link["to"]

    # The full lab.json must contain BOTH halves of the paired link plus an
    # implicit bridge — paired creation is atomic across all link halves.
    lab_data = json.loads((settings.LABS_DIR / "demo.json").read_text())
    assert len(lab_data["links"]) == 2
    assert len(lab_data["networks"]) == 1
    bridge_id = next(iter(lab_data["networks"].keys()))
    node_iface_pairs = set()
    for raw_link in lab_data["links"]:
        from_ep = raw_link["from"]
        to_ep = raw_link["to"]
        # One endpoint must be the implicit bridge.
        if "network_id" in from_ep:
            assert str(from_ep["network_id"]) == bridge_id
            node_iface_pairs.add((to_ep["node_id"], to_ep["interface_index"]))
        else:
            assert str(to_ep["network_id"]) == bridge_id
            node_iface_pairs.add((from_ep["node_id"], from_ep["interface_index"]))
    # Both child nodes connect to the bridge on interface index 0
    # (VCP fxp0 / VFP em0 — the fxp0↔em0 link from the paired template).
    assert node_iface_pairs == {(vcp["id"], 0), (vfp["id"], 0)}


@pytest.mark.asyncio
async def test_returns_404_for_unknown_template(patched_split):
    _seed_empty_lab(patched_split)
    response = await labs.create_nodes_from_paired_template(
        "demo.json",
        NodeFromPairedTemplate(template_key="nonexistent"),
        current_user=_admin(),
    )
    body = _response_json(response)
    assert _response_status(response) == 404
    assert body["code"] == 404
    assert "paired template" in body["message"].lower()


@pytest.mark.asyncio
async def test_returns_404_for_singleton_template(patched_split):
    """A single-node template (kind="qemu") must NOT match the paired endpoint."""
    settings = patched_split
    (settings.USER_TEMPLATES_DIR / "csr.json").write_text(
        json.dumps({"schema": 1, "id": "csr", "kind": "qemu", "image": "csr.qcow2"})
    )
    _seed_empty_lab(settings)

    response = await labs.create_nodes_from_paired_template(
        "demo.json",
        NodeFromPairedTemplate(template_key="csr"),
        current_user=_admin(),
    )
    body = _response_json(response)
    assert _response_status(response) == 404
    assert body["code"] == 404


@pytest.mark.asyncio
async def test_rolls_back_when_link_creation_fails(patched_split, monkeypatch):
    """Partial-failure rollback: link-phase fails → lab.json restored, no orphans."""
    settings = patched_split
    _seed_paired_template(settings, VMX_PAIRED_TEMPLATE)
    lab_file = _seed_empty_lab(settings)

    # Force LinkService.create_link to blow up.
    from app.services import link_service

    async def _explode(*args, **kwargs):
        raise RuntimeError("simulated link creation failure")

    monkeypatch.setattr(link_service.LinkService, "create_link", _explode)

    response = await labs.create_nodes_from_paired_template(
        "demo.json",
        NodeFromPairedTemplate(template_key="juniper-vmx"),
        current_user=_admin(),
    )
    body = _response_json(response)
    assert _response_status(response) == 500
    assert body["code"] == 500
    assert "simulated link creation failure" in body["message"]

    # Lab file must be back to the pre-call state — no orphan nodes left behind.
    on_disk = json.loads(lab_file.read_text())
    assert on_disk["nodes"] == {}
    assert on_disk["links"] == []


# ---- #332: a paired creation needs two node ids and one network id ----

_ONE_NODE_ID_LEFT = (
    "This lab has used all 999 node ids. Ids are never reused, "
    "so start a new lab to add more nodes."
)


def _set_marks(lab_file: Path, **marks) -> None:
    data = json.loads(lab_file.read_text())
    data["meta"].update(marks)
    lab_file.write_text(json.dumps(data))


def _two_link_paired_template() -> dict:
    """The vMX pair with a second interface on the control node, so that a
    second link between the two is legal."""
    template = copy.deepcopy(VMX_PAIRED_TEMPLATE)
    control = template["nodes"][0]
    control["ethernet"] = 2
    control["interface_naming"] = {"explicit": ["fxp0", "fxp1"]}
    template["links"].append(
        {"from_node": "vcp", "from_iface": "fxp1", "to_node": "vfp", "to_iface": "em1"}
    )
    return template


@pytest.mark.asyncio
async def test_paired_create_is_refused_whole_when_both_nodes_do_not_fit(patched_split):
    """With one node id left the pair is refused before anything is written:
    no lone node, and no id burned."""
    _seed_paired_template(patched_split, VMX_PAIRED_TEMPLATE)
    lab_file = _seed_empty_lab(patched_split)
    _set_marks(lab_file, last_node_id=998)
    before = lab_file.read_bytes()

    response = await labs.create_nodes_from_paired_template(
        "demo.json", NodeFromPairedTemplate(template_key="juniper-vmx"), current_user=_admin()
    )

    assert (_response_status(response), _response_json(response)["message"]) == (409, _ONE_NODE_ID_LEFT)
    assert lab_file.read_bytes() == before


@pytest.mark.asyncio
async def test_paired_create_takes_its_nodes_back_when_no_network_id_is_left(patched_split):
    """The pair's link brings an implicit network into being. With every
    network id used the nodes are removed again, and their ids stay used."""
    _seed_paired_template(patched_split, VMX_PAIRED_TEMPLATE)
    lab_file = _seed_empty_lab(patched_split)
    _set_marks(lab_file, last_network_id=host_net.MAX_NETWORK_ID)

    response = await labs.create_nodes_from_paired_template(
        "demo.json", NodeFromPairedTemplate(template_key="juniper-vmx"), current_user=_admin()
    )

    body = _response_json(response)
    assert (_response_status(response), body["status"]) == (409, "fail")
    assert "network ids" in body["message"]
    on_disk = json.loads(lab_file.read_text())
    assert (on_disk["nodes"], on_disk["links"], on_disk["networks"]) == ({}, [], {})
    assert on_disk["meta"]["last_node_id"] == 2


@pytest.mark.asyncio
async def test_paired_rollback_keeps_the_ids_its_links_used(patched_split, monkeypatch):
    """The links are made through the link service, which re-reads the lab and
    allocates in a copy of its own. Rolling the lab back must not free those
    ids: the route's own copy of the lab never saw them."""
    _seed_paired_template(patched_split, _two_link_paired_template())
    lab_file = _seed_empty_lab(patched_split)
    real_create_link = LinkService.create_link
    made: list[int] = []

    async def refuse_second_link(self, *args, **kwargs):
        if made:
            raise RuntimeError("second link refused")
        made.append(1)
        return await real_create_link(self, *args, **kwargs)

    monkeypatch.setattr(LinkService, "create_link", refuse_second_link)

    response = await labs.create_nodes_from_paired_template(
        "demo.json", NodeFromPairedTemplate(template_key="juniper-vmx"), current_user=_admin()
    )

    assert _response_status(response) == 500
    on_disk = json.loads(lab_file.read_text())
    assert (on_disk["nodes"], on_disk["links"], on_disk["networks"]) == ({}, [], {})
    marks = on_disk["meta"]
    assert (marks["last_node_id"], marks["last_network_id"], marks["last_link_id"]) == (2, 1, 2)


def test_create_standalone_vqfx_re_uses_ide(paired_route_client, patched_split):
    patched_split.TEMPLATES_DIR = Path(__file__).resolve().parents[1] / "templates"
    lab_file = _seed_empty_lab(patched_split)
    image = "vqfxre-10K-F-20.3R1.8"
    image_dir = patched_split.IMAGES_DIR / "qemu" / image
    image_dir.mkdir(parents=True)
    (image_dir / "hda.qcow2").touch()

    response = paired_route_client.post(
        "/api/labs/demo.json/nodes",
        json={"name": "vQFX RE", "type": "qemu", "template": "vqfxre", "image": image},
    )

    assert response.json()["code"] == 200, response.text
    node = json.loads(lab_file.read_text())["nodes"]["1"]
    assert node["extras"].get("disk_bus") == "ide"


def test_create_imported_vqfx_pair_uses_ide_only_for_re(paired_route_client, patched_split):
    lab_file = _seed_empty_lab(patched_split)
    re_image = "vqfxre-10K-F-20.3R1.8"
    pfe_image = "vqfxpfe-10K-F-20.3R1.8"
    paired = JuniperVQFXAdapter().convert(
        {
            "image_re": re_image,
            "image_pfe": pfe_image,
            "ram_re": 3072,
            "ram_pfe": 2048,
        },
        patched_split.IMAGES_DIR,
    )
    _seed_paired_template(patched_split, paired, key="juniper-vqfx")

    response = paired_route_client.post(
        "/api/labs/demo.json/nodes/from-paired-template",
        json={"template_key": "juniper-vqfx"},
    )

    assert response.json()["code"] == 200, response.text
    nodes = json.loads(lab_file.read_text())["nodes"]
    bus_by_image = {node["image"]: node["extras"].get("disk_bus") for node in nodes.values()}
    assert bus_by_image == {re_image: "ide", pfe_image: None}


def test_create_standalone_vqfx_re_with_virtio_image_uses_auto(paired_route_client, patched_split):
    patched_split.TEMPLATES_DIR = Path(__file__).resolve().parents[1] / "templates"
    lab_file = _seed_empty_lab(patched_split)
    image = "vqfxre-10K-F-20.3R1.8"
    image_dir = patched_split.IMAGES_DIR / "qemu" / image
    image_dir.mkdir(parents=True)
    (image_dir / "virtioa.qcow2").touch()

    response = paired_route_client.post(
        "/api/labs/demo.json/nodes",
        json={"name": "vQFX RE", "type": "qemu", "template": "vqfxre", "image": image},
    )

    assert response.json()["code"] == 200, response.text
    node = json.loads(lab_file.read_text())["nodes"]["1"]
    assert node["extras"].get("disk_bus") == "auto"


def test_create_standalone_vqfx_re_with_unrecognized_image_keeps_ide(paired_route_client, patched_split):
    patched_split.TEMPLATES_DIR = Path(__file__).resolve().parents[1] / "templates"
    lab_file = _seed_empty_lab(patched_split)
    image = "vqfxre-10K-F-20.3R1.8"
    image_dir = patched_split.IMAGES_DIR / "qemu" / image
    image_dir.mkdir(parents=True)
    (image_dir / "disk.qcow2").touch()

    response = paired_route_client.post(
        "/api/labs/demo.json/nodes",
        json={"name": "vQFX RE", "type": "qemu", "template": "vqfxre", "image": image},
    )

    assert response.json()["code"] == 200, response.text
    node = json.loads(lab_file.read_text())["nodes"]["1"]
    assert node["extras"].get("disk_bus") == "ide"


def test_create_imported_vqfx_pair_with_virtio_re_image_uses_auto_only_for_re(
    paired_route_client, patched_split
):
    lab_file = _seed_empty_lab(patched_split)
    re_image = "vqfxre-10K-F-20.3R1.8"
    pfe_image = "vqfxpfe-10K-F-20.3R1.8"
    re_dir = patched_split.IMAGES_DIR / "qemu" / re_image
    re_dir.mkdir(parents=True)
    (re_dir / "virtioa.qcow2").touch()
    paired = JuniperVQFXAdapter().convert(
        {
            "image_re": re_image,
            "image_pfe": pfe_image,
            "ram_re": 3072,
            "ram_pfe": 2048,
        },
        patched_split.IMAGES_DIR,
    )
    _seed_paired_template(patched_split, paired, key="juniper-vqfx")

    response = paired_route_client.post(
        "/api/labs/demo.json/nodes/from-paired-template",
        json={"template_key": "juniper-vqfx"},
    )

    assert response.json()["code"] == 200, response.text
    nodes = json.loads(lab_file.read_text())["nodes"]
    bus_by_image = {node["image"]: node["extras"].get("disk_bus") for node in nodes.values()}
    assert bus_by_image == {re_image: "auto", pfe_image: None}


def test_http_transport_returns_422_for_bad_scalar_preflight(
    paired_route_client, patched_split
):
    settings = patched_split
    bad = json.loads(json.dumps(VMX_PAIRED_TEMPLATE))
    bad["nodes"][0]["cpu"] = "not-an-int"
    _seed_paired_template(settings, bad)
    _seed_empty_lab(settings)

    response = paired_route_client.post(
        "/api/labs/demo.json/nodes/from-paired-template",
        json={"template_key": "juniper-vmx"},
    )

    assert response.status_code == 422, response.text
    body = response.json()
    assert body["code"] == 422
    assert "cpu" in body["message"]


def test_http_transport_returns_422_for_node_runtime_error(
    paired_route_client, patched_split, monkeypatch
):
    settings = patched_split
    _seed_paired_template(settings, VMX_PAIRED_TEMPLATE)
    _seed_empty_lab(settings)

    from app.services.link_service import LinkService
    from app.services.node_runtime_service import NodeRuntimeError

    async def attach_refused(
        self,
        lab_path,
        from_endpoint,
        to_endpoint,
        *,
        style_override=None,
        idempotency_key=None,
        _lab_lock_held=False,
    ):
        raise NodeRuntimeError("hot-attach refused: node not running")

    monkeypatch.setattr(LinkService, "create_link", attach_refused)

    response = paired_route_client.post(
        "/api/labs/demo.json/nodes/from-paired-template",
        json={"template_key": "juniper-vmx"},
    )

    assert response.status_code == 422, response.text
    body = response.json()
    assert body["code"] == 422
    assert "hot-attach" in body["message"]


def test_http_transport_returns_409_for_duplicate_link(
    paired_route_client, patched_split, monkeypatch
):
    settings = patched_split
    _seed_paired_template(settings, VMX_PAIRED_TEMPLATE)
    _seed_empty_lab(settings)

    from app.services.link_service import DuplicateLinkError, LinkService

    async def dupe_create_link(
        self,
        lab_path,
        from_endpoint,
        to_endpoint,
        *,
        style_override=None,
        idempotency_key=None,
        _lab_lock_held=False,
    ):
        raise DuplicateLinkError({"id": "existing-link-id"})

    monkeypatch.setattr(LinkService, "create_link", dupe_create_link)

    response = paired_route_client.post(
        "/api/labs/demo.json/nodes/from-paired-template",
        json={"template_key": "juniper-vmx"},
    )

    assert response.status_code == 409, response.text
    body = response.json()
    assert body["code"] == 409
    assert "existing" in body["message"].lower() or "conflict" in body["message"].lower()


def test_http_transport_returns_200_on_success(paired_route_client, patched_split):
    settings = patched_split
    _seed_paired_template(settings, VMX_PAIRED_TEMPLATE)
    _seed_empty_lab(settings)

    response = paired_route_client.post(
        "/api/labs/demo.json/nodes/from-paired-template",
        json={"template_key": "juniper-vmx"},
    )

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["code"] == 200
    assert len(body["data"]["nodes"]) == 2
    assert len(body["data"]["links"]) == 1


@pytest.mark.asyncio
async def test_name_overrides_apply_per_child(patched_split):
    settings = patched_split
    _seed_paired_template(settings, VMX_PAIRED_TEMPLATE)
    _seed_empty_lab(settings)

    response = await labs.create_nodes_from_paired_template(
        "demo.json",
        NodeFromPairedTemplate(
            template_key="juniper-vmx",
            name_overrides={"vcp": "edge-router-cp", "vfp": "edge-router-fp"},
        ),
        current_user=_admin(),
    )
    assert response["code"] == 200
    names = {n["name"] for n in response["data"]["nodes"]}
    assert names == {"edge-router-cp", "edge-router-fp"}


@pytest.mark.asyncio
async def test_children_laid_out_in_row_relative_to_base(patched_split):
    settings = patched_split
    _seed_paired_template(settings, VMX_PAIRED_TEMPLATE)
    _seed_empty_lab(settings)

    response = await labs.create_nodes_from_paired_template(
        "demo.json",
        NodeFromPairedTemplate(template_key="juniper-vmx", base_left=500, base_top=300),
        current_user=_admin(),
    )
    nodes = response["data"]["nodes"]
    assert nodes[0]["left"] == 500
    assert nodes[0]["top"] == 300
    assert nodes[1]["left"] == 500 + 180
    assert nodes[1]["top"] == 300


# ---- regression: single-node /from-template still works -----------------


@pytest.mark.asyncio
async def test_single_template_endpoint_redirects_paired_to_new_endpoint(patched_split):
    """Existing /nodes/from-template must still 400 paired keys, with the new pointer."""
    settings = patched_split
    _seed_paired_template(settings, VMX_PAIRED_TEMPLATE)
    _seed_empty_lab(settings)

    response = await labs.create_node_from_template(
        "demo.json",
        NodeFromTemplate(
            template_type="qemu",
            template_key="juniper-vmx",
            name="x",
            image="y",
        ),
        current_user=_admin(),
    )
    assert response["code"] == 400
    assert "from-paired-template" in response["message"]
    assert "#202" in response["message"]


# ---- #206 synthetic per-child template identity -------------------------


def test_206_synthetic_paired_child_templates_appear_in_listing(patched_split):
    """Each child of a paired template surfaces as a real entry in
    list_templates(<child_kind>) keyed ``<paired_key>__<child_id>`` with
    ``paired_parent`` set to the originating paired template key."""
    settings = patched_split
    _seed_paired_template(settings, VMX_PAIRED_TEMPLATE)

    listed = TemplateService().list_templates("qemu")
    assert "juniper-vmx__vcp" in listed
    assert "juniper-vmx__vfp" in listed
    vcp_entry = listed["juniper-vmx__vcp"]
    assert vcp_entry["name"] == "vMX VCP"
    assert vcp_entry["cpu"] == 1
    assert vcp_entry["ram"] == 2048
    assert vcp_entry["ethernet"] == 1


def test_206_synthetic_entries_carry_paired_parent_in_catalog(patched_split):
    """Catalog ``templates: [...]`` carries paired_parent on synthetic entries
    so the frontend can hide them from the standalone create-flow type tabs."""
    settings = patched_split
    _seed_paired_template(settings, VMX_PAIRED_TEMPLATE)

    catalog = TemplateService().build_node_catalog()
    by_key = {t["key"]: t for t in catalog["templates"]}
    assert by_key["juniper-vmx__vcp"]["paired_parent"] == "juniper-vmx"
    assert by_key["juniper-vmx__vfp"]["paired_parent"] == "juniper-vmx"


def test_206_real_templates_have_paired_parent_none(patched_split):
    """Non-synthetic (regular) catalog entries surface paired_parent: None."""
    settings = patched_split
    (settings.TEMPLATES_DIR / "qemu").mkdir()
    (settings.TEMPLATES_DIR / "qemu" / "csr.yml").write_text(
        "type: qemu\nname: CSR1000v\ncpu: 2\nram: 4096\nethernet: 2\nconsole_type: telnet\nicon_type: router\ncpulimit: 1\n"
    )
    catalog = TemplateService().build_node_catalog()
    by_key = {t["key"]: t for t in catalog["templates"]}
    assert by_key["csr"]["paired_parent"] is None


def test_206_get_template_resolves_synthetic_paired_child(patched_split):
    """get_template lookup must succeed for the synthetic key — required by
    edit-mode image validation in update_node."""
    settings = patched_split
    _seed_paired_template(settings, VMX_PAIRED_TEMPLATE)

    svc = TemplateService()
    vcp = svc.get_template("qemu", "juniper-vmx__vcp")
    assert vcp.key == "juniper-vmx__vcp"
    assert vcp.paired_parent == "juniper-vmx"
    # The synthetic template surfaces the child's declared image (single-entry).
    images = svc.list_images("qemu", "juniper-vmx__vcp")
    assert "vmx-vcp-22.4.qcow2" in images


def test_206_validate_node_request_passes_for_synthetic_child(patched_split):
    """validate_node_request — used by node creation/edit flows for image
    validation against node.template — must accept the synthetic key + the
    child's declared image. This is the path that broke pre-#206 when child
    nodes carried the paired template key as ``template`` and image
    validation 400'd because the paired template wasn't in the catalog."""
    settings = patched_split
    _seed_paired_template(settings, VMX_PAIRED_TEMPLATE)

    svc = TemplateService()
    template = svc.validate_node_request("qemu", "juniper-vmx__vcp", "vmx-vcp-22.4.qcow2")
    assert template.paired_parent == "juniper-vmx"


@pytest.mark.asyncio
async def test_206_paired_create_writes_synthetic_template_key_on_children(patched_split):
    """End-to-end: paired-create on the endpoint must store the synthetic
    per-child template key on every child node, not the paired template key."""
    settings = patched_split
    _seed_paired_template(settings, VMX_PAIRED_TEMPLATE)
    _seed_empty_lab(settings)

    response = await labs.create_nodes_from_paired_template(
        "demo.json",
        NodeFromPairedTemplate(template_key="juniper-vmx"),
        current_user=_admin(),
    )
    assert response["code"] == 200
    nodes = response["data"]["nodes"]
    by_name = {n["name"]: n for n in nodes}
    assert by_name["vMX VCP"]["template"] == "juniper-vmx__vcp"
    assert by_name["vMX VFP"]["template"] == "juniper-vmx__vfp"


@pytest.mark.asyncio
async def test_paired_child_creation_inherits_custom_icon(patched_split):
    vcp = {**VMX_PAIRED_TEMPLATE["nodes"][0], "icon": "Router.png"}
    vfp = VMX_PAIRED_TEMPLATE["nodes"][1]
    _seed_paired_template(patched_split, {**VMX_PAIRED_TEMPLATE, "nodes": [vcp, vfp]})
    lab_path = _seed_empty_lab(patched_split)

    response = await labs.create_nodes_from_paired_template(
        "demo.json",
        NodeFromPairedTemplate(template_key="juniper-vmx"),
        current_user=_admin(),
    )
    assert response["code"] == 200
    nodes = json.loads(lab_path.read_text())["nodes"].values()
    assert {node["name"]: node["icon"] for node in nodes} == {
        "vMX VCP": "",
        "vMX VFP": "Router.png",
    }
    assert TemplateService().get_template("qemu", "juniper-vmx__vcp").icon == "Router.png"


def test_206_synthetic_key_helper_is_stable(patched_split):
    """synthetic_paired_child_key must produce the documented format and be
    importable from app.services.template_service so callers (including
    routers/labs.py and tests) can construct keys consistently."""
    from app.services.template_service import synthetic_paired_child_key

    assert synthetic_paired_child_key("juniper-vmx", "vcp") == "juniper-vmx__vcp"
    assert synthetic_paired_child_key("paired-with-dashes", "child-x") == "paired-with-dashes__child-x"


@pytest.mark.asyncio
async def test_206_synthetic_child_key_rejected_by_single_node_endpoint(patched_split):
    """Codex-iter2 fix: POST /nodes/from-template must reject synthetic
    per-child keys (paired_parent set) with 400 + a pointer to the paired
    endpoint. Pre-fix the route fell through to NodeCreate construction and
    raised an uncaught Pydantic ValidationError when the child's console_type
    (e.g. ``serial`` for Juniper) violated NodeCreate.console's Literal.
    """
    settings = patched_split
    _seed_paired_template(settings, VMX_PAIRED_TEMPLATE)
    _seed_empty_lab(settings)

    response = await labs.create_node_from_template(
        "demo.json",
        NodeFromTemplate(
            template_type="qemu",
            template_key="juniper-vmx__vcp",  # synthetic child key
            name="x",
            image="vmx-vcp-22.4.qcow2",
        ),
        current_user=_admin(),
    )
    assert response["code"] == 400, response
    assert "synthetic" in response["message"].lower()
    assert "juniper-vmx" in response["message"]
    assert "from-paired-template" in response["message"]


@pytest.mark.asyncio
async def test_209_raw_create_rejects_synthetic_child_before_mutation(patched_split):
    _seed_paired_template(patched_split, VMX_PAIRED_TEMPLATE)
    lab_path = _seed_empty_lab(patched_split)
    before = lab_path.read_bytes()

    response = await labs.create_node(
        "demo.json",
        NodeCreate(
            name="standalone-vcp",
            type="qemu",
            template="juniper-vmx__vcp",
            image="vmx-vcp-22.4.qcow2",
            console="telnet",
        ),
        current_user=_admin(),
    )

    assert response["code"] == 400, response
    assert "synthetic" in response["message"].lower()
    assert "juniper-vmx" in response["message"]
    assert "from-paired-template" in response["message"]
    assert lab_path.read_bytes() == before


@pytest.mark.asyncio
async def test_209_batch_create_rejects_synthetic_child_before_mutation(patched_split):
    _seed_paired_template(patched_split, VMX_PAIRED_TEMPLATE)
    lab_path = _seed_empty_lab(patched_split)
    before = lab_path.read_bytes()

    response = await labs.create_nodes_batch(
        "demo.json",
        NodeBatchCreate(
            name_prefix="standalone-vcp",
            count=2,
            type="qemu",
            template="juniper-vmx__vcp",
            image="vmx-vcp-22.4.qcow2",
            console="telnet",
        ),
        current_user=_admin(),
    )

    assert response["code"] == 400, response
    assert "synthetic" in response["message"].lower()
    assert "juniper-vmx" in response["message"]
    assert "from-paired-template" in response["message"]
    assert lab_path.read_bytes() == before


@pytest.mark.asyncio
async def test_209_raw_create_allows_standalone_key_with_double_underscore(patched_split):
    _seed_generated_key_collision(patched_split)
    _seed_empty_lab(patched_split)
    image_dir = patched_split.IMAGES_DIR / "qemu" / "Standalone definition"
    image_dir.mkdir(parents=True)
    (image_dir / "hda.qcow2").write_text("fixture")

    response = await labs.create_node(
        "demo.json",
        NodeCreate(
            name="standalone",
            type="qemu",
            template="pair__child",
            image="Standalone definition",
        ),
        current_user=_admin(),
    )

    assert response["code"] == 200, response
    assert response["data"]["template"] == "pair__child"


def test_206_paired_catalog_children_carry_synthetic_template_key(patched_split):
    """The catalog's paired_templates[].children entries carry the synthetic
    template_key so the frontend's paired-template "Will create" panel can
    cross-reference the matching catalog entry for capabilities/extras
    schema."""
    settings = patched_split
    _seed_paired_template(settings, VMX_PAIRED_TEMPLATE)

    catalog = TemplateService().build_node_catalog()
    assert len(catalog["paired_templates"]) == 1
    paired = catalog["paired_templates"][0]
    assert paired["key"] == "juniper-vmx"
    by_id = {c["id"]: c for c in paired["children"]}
    assert by_id["vcp"]["template_key"] == "juniper-vmx__vcp"
    assert by_id["vfp"]["template_key"] == "juniper-vmx__vfp"


# ---- #207 paired-template pre-flight validation -------------------------


# Pre-#202-shape vMX paired template: no interface_naming.explicit per child,
# vQFX-style ethernet=1 on the RE so em1 link target is out of range. This is
# what the original importer (before commit 6acd72c) produced. Should fail
# pre-flight under #207 and surface valid:false in the catalog.
LEGACY_PRE_202_VMX_TEMPLATE = {
    "schema": 1,
    "id": "juniper-vmx",
    "name": "Juniper vMX (legacy import)",
    "vendor": "juniper",
    "kind": "paired",
    "nodes": [
        {
            "id": "vcp",
            "name": "vMX VCP (legacy)",
            "kind": "qemu",
            "image": "vmx-vcp-22.4.qcow2",
            "cpu": 1,
            "ram": 2048,
            "ethernet": 1,
            "console": "serial",
            # No interface_naming.explicit — this is the bug pre-#202 importer
            # had. Generic Gi1 naming will be used at creation; fxp0/em0 link
            # refs won't resolve.
        },
        {
            "id": "vfp",
            "name": "vMX VFP (legacy)",
            "kind": "qemu",
            "image": "vmx-vfp-22.4.qcow2",
            "cpu": 3,
            "ram": 4096,
            "ethernet": 4,
            "console": "serial",
        },
    ],
    "links": [
        {"from_node": "vcp", "from_iface": "fxp0", "to_node": "vfp", "to_iface": "em0"},
    ],
}


def test_207_legacy_paired_template_flagged_invalid_in_catalog(patched_split, caplog):
    """A pre-#202-shape paired template (no interface_naming.explicit on the
    children) appears in the catalog but with valid:false + a clear
    invalid_reason naming the missing interface."""
    import logging

    settings = patched_split
    _seed_paired_template(settings, LEGACY_PRE_202_VMX_TEMPLATE)

    with caplog.at_level(logging.WARNING, logger="nova-ve.template_service"):
        catalog = TemplateService().build_node_catalog()

    assert len(catalog["paired_templates"]) == 1
    entry = catalog["paired_templates"][0]
    assert entry["valid"] is False
    assert entry["invalid_reason"] is not None
    # The reason should name the unresolvable interface
    assert "fxp0" in entry["invalid_reason"]
    # And the WARNING log fired exactly once for this template
    pre_flight_warnings = [
        r for r in caplog.records if "pre-flight failed" in r.message
    ]
    assert len(pre_flight_warnings) == 1


def test_207_valid_paired_template_marked_valid_in_catalog(patched_split):
    """The properly-shaped vMX template (with interface_naming.explicit) gets
    valid:true and invalid_reason:None."""
    settings = patched_split
    _seed_paired_template(settings, VMX_PAIRED_TEMPLATE)

    catalog = TemplateService().build_node_catalog()
    entry = catalog["paired_templates"][0]
    assert entry["valid"] is True
    assert entry["invalid_reason"] is None


@pytest.mark.asyncio
async def test_207_endpoint_returns_422_for_invalid_template(patched_split):
    """POST /nodes/from-paired-template against an invalid (legacy-import-shape)
    template returns 422 (operator-correctable) with the invalid_reason in
    the message — not 500 (server error)."""
    settings = patched_split
    _seed_paired_template(settings, LEGACY_PRE_202_VMX_TEMPLATE)
    _seed_empty_lab(settings)

    response = await labs.create_nodes_from_paired_template(
        "demo.json",
        NodeFromPairedTemplate(template_key="juniper-vmx"),
        current_user=_admin(),
    )
    body = _response_json(response)
    assert _response_status(response) == 422, response
    assert body["code"] == 422
    assert "fxp0" in body["message"]
    assert "interface_naming.explicit" in body["message"]


@pytest.mark.asyncio
async def test_207_endpoint_still_works_for_valid_template(patched_split):
    """Sanity: a valid paired template still creates 2 nodes + 1 link end-to-end."""
    settings = patched_split
    _seed_paired_template(settings, VMX_PAIRED_TEMPLATE)
    _seed_empty_lab(settings)

    response = await labs.create_nodes_from_paired_template(
        "demo.json",
        NodeFromPairedTemplate(template_key="juniper-vmx"),
        current_user=_admin(),
    )
    assert response["code"] == 200, response
    assert len(response["data"]["nodes"]) == 2
    assert len(response["data"]["links"]) == 1


def test_207_validate_helper_returns_none_on_valid(patched_split):
    """The validate_paired_template helper is importable and returns None
    when the template is fully resolvable."""
    from app.services.template_service import validate_paired_template

    assert validate_paired_template(VMX_PAIRED_TEMPLATE) is None


def test_207_validate_helper_returns_reason_on_invalid(patched_split):
    """The validate_paired_template helper returns a clear reason string
    when a link references an unresolvable interface."""
    from app.services.template_service import validate_paired_template

    reason = validate_paired_template(LEGACY_PRE_202_VMX_TEMPLATE)
    assert reason is not None
    assert "fxp0" in reason
    assert "interface_naming.explicit" in reason


def test_207_validate_helper_returns_reason_for_unknown_child(patched_split):
    """Pre-flight catches link refs to non-existent child ids, not just
    interface names."""
    from app.services.template_service import validate_paired_template

    bad = {
        "kind": "paired",
        "nodes": [
            {"id": "vcp", "kind": "qemu", "ethernet": 1,
             "interface_naming": {"explicit": ["fxp0"]}},
        ],
        "links": [
            {"from_node": "vcp", "from_iface": "fxp0",
             "to_node": "ghost", "to_iface": "em0"},
        ],
    }
    reason = validate_paired_template(bad)
    assert reason is not None
    assert "ghost" in reason


def test_207_predictor_handles_interface_naming_format_string(patched_split):
    """Architect review fix: the predictor must mirror runtime
    _default_interfaces, which honors interface_naming.format (string
    shape) — NOT just .explicit. Otherwise a paired template using format
    gets mis-classified as invalid even though it instantiates correctly."""
    from app.services.template_service import validate_paired_template

    template = {
        "kind": "paired",
        "nodes": [
            {"id": "a", "kind": "qemu", "ethernet": 2,
             "interface_naming": {"format": "eth{n}"}},
            {"id": "b", "kind": "qemu", "ethernet": 2,
             "interface_naming": {"format": "eth{n}"}},
        ],
        "links": [
            {"from_node": "a", "from_iface": "eth0",
             "to_node": "b", "to_iface": "eth1"},
        ],
    }
    # Pre-#207-fix this returned an "interface 'eth0' not in [Gi1, Gi2]" reason
    # because the predictor only honored .explicit and fell back to Gi{n+1}.
    assert validate_paired_template(template) is None


def test_207_predictor_handles_interface_naming_format_list(patched_split):
    """Preflight and creation use the same labels for a saved format list."""
    from app.services.template_service import validate_paired_template

    template = {
        "kind": "paired",
        "nodes": [
            {"id": "a", "kind": "qemu", "ethernet": 3,
             "interface_naming": {"format": ["fxp0", "ge-0/0/{n}"]}},
            {"id": "b", "kind": "qemu", "ethernet": 1,
             "interface_naming": {"explicit": ["em0"]}},
        ],
        "links": [
            # Link references the FIRST trailing-format port: index 1 → ge-0/0/0
            {"from_node": "a", "from_iface": "ge-0/0/0",
             "to_node": "b", "to_iface": "em0"},
        ],
    }
    assert validate_paired_template(template) is None
    child = template["nodes"][0]
    payload = labs._build_paired_child_payload(
        node_id=7, template_key="list-format", child=child,
        child_id="a", name="A", left=0, top=0,
    )
    assert [iface["name"] for iface in payload["interfaces"]] == ["fxp0", "ge-0/0/0", "ge-0/0/1"]
    assert labs._resolve_iface_index(payload, child, "ge-0/0/0") == 1


def test_paired_dynamips_validates_hardware_and_uses_same_layout_at_creation():
    from app.services.template_service import DYNAMIPS_ETHERNET_ONLY, validate_paired_template

    child = {"id": "a", "kind": "dynamips", "extras": {"platform": "c3725", "slot1": "NM-4T", "slot2": "NM-1FE-TX"}}
    template = {
        "kind": "paired", "nodes": [child, {"id": "b", "kind": "qemu", "ethernet": 1}],
        "links": [{"from_node": "a", "from_iface": "eth2", "to_node": "b", "to_iface": "eth0"}],
    }
    assert validate_paired_template(template) is None
    payload = labs._build_paired_child_payload(
        node_id=7, template_key="dynamips-paired", child=child,
        child_id="a", name="A", left=0, top=0,
    )
    assert payload["extras"][DYNAMIPS_ETHERNET_ONLY] is True
    assert [iface["name"] for iface in payload["interfaces"]] == ["eth0", "eth1", "eth2"]

    child["extras"]["slot1"] = "PA-GE"
    assert "PA-GE" in validate_paired_template(template)


def test_207_predictor_overlays_explicit_onto_kind_default_base(patched_split):
    """Codex-iter2 fix: when interface_naming.explicit is shorter than
    ethernet count, the remaining ports use neutral defaults and old links
    can still use the former QEMU labels for those ports.
    """
    from app.services.template_service import validate_paired_template

    # qemu child: ethernet=2, explicit=["mgmt0"] → ["mgmt0", "eth1"]
    template = {
        "kind": "paired",
        "nodes": [
            {"id": "a", "kind": "qemu", "ethernet": 2,
             "interface_naming": {"explicit": ["mgmt0"]}},
            {"id": "b", "kind": "qemu", "ethernet": 1,
             "interface_naming": {"explicit": ["mgmt0"]}},
        ],
        "links": [
            # Link uses the old label for the automatically named second port.
            {"from_node": "a", "from_iface": "Gi2",
             "to_node": "b", "to_iface": "mgmt0"},
        ],
    }
    assert validate_paired_template(template) is None


def test_207_predictor_overlay_matches_runtime_for_docker_kind(patched_split):
    """Same overlay semantics for non-qemu kinds (eth{n} base)."""
    from app.services.template_service import validate_paired_template

    template = {
        "kind": "paired",
        "nodes": [
            {"id": "a", "kind": "docker", "ethernet": 3,
             "interface_naming": {"explicit": ["mgmt0", "data0"]}},
            {"id": "b", "kind": "docker", "ethernet": 1,
             "interface_naming": {"explicit": ["mgmt0"]}},
        ],
        "links": [
            # Links target overlaid name (mgmt0), explicit-name (data0),
            # and the un-overlaid base (eth2).
            {"from_node": "a", "from_iface": "data0", "to_node": "b", "to_iface": "mgmt0"},
        ],
    }
    assert validate_paired_template(template) is None
    # And eth2 (the un-overlaid trailing index) should also resolve:
    template2 = dict(template)
    template2["links"] = [
        {"from_node": "a", "from_iface": "eth2", "to_node": "b", "to_iface": "mgmt0"},
    ]
    assert validate_paired_template(template2) is None


def test_207_predictor_format_string_still_catches_unresolvable(patched_split):
    """A format-shape template that references an interface name OUTSIDE the
    rendered set must still be flagged invalid (not silently passed)."""
    from app.services.template_service import validate_paired_template

    template = {
        "kind": "paired",
        "nodes": [
            {"id": "a", "kind": "qemu", "ethernet": 2,
             "interface_naming": {"format": "eth{n}"}},
            {"id": "b", "kind": "qemu", "ethernet": 1,
             "interface_naming": {"format": "eth{n}"}},
        ],
        "links": [
            # eth5 doesn't exist — only eth0/eth1 are rendered.
            {"from_node": "a", "from_iface": "eth5",
             "to_node": "b", "to_iface": "eth0"},
        ],
    }
    reason = validate_paired_template(template)
    assert reason is not None
    assert "eth5" in reason


# ---- #208a paired-create holds lab_lock end-to-end ----------------------


@pytest.mark.asyncio
async def test_208a_paired_create_acquires_lab_lock_around_phases(patched_split, monkeypatch):
    """The paired-create endpoint must acquire ``lab_lock`` exactly once around
    the snapshot+node-creation+link-creation+restore window. We instrument the
    lab_lock context manager and assert: (a) the outer paired-create lock was
    acquired exactly once, (b) the inner LinkService.create_link did NOT
    re-acquire it (would deadlock on Linux fcntl flock).
    """
    settings = patched_split
    _seed_paired_template(settings, VMX_PAIRED_TEMPLATE)
    _seed_empty_lab(settings)

    acquire_count = {"n": 0}

    from app.services import lab_lock as lab_lock_module
    real_lab_lock = lab_lock_module.lab_lock
    real_lab_lock_async = lab_lock_module.lab_lock_async

    from contextlib import asynccontextmanager, contextmanager

    @contextmanager
    def counting_lab_lock(lab_id, labs_dir, timeout_s=5.0, **options):
        acquire_count["n"] += 1
        with real_lab_lock(lab_id, labs_dir, timeout_s=timeout_s, **options):
            yield

    @asynccontextmanager
    async def counting_lab_lock_async(lab_id, labs_dir, timeout_s=5.0, **options):
        acquire_count["n"] += 1
        async with real_lab_lock_async(lab_id, labs_dir, timeout_s=timeout_s, **options):
            yield

    # Patch the symbol everywhere the routers and services import it from.
    # The route takes the lock through lab_service.locked_lab_async (#328).
    monkeypatch.setattr("app.services.lab_service.lab_lock_async", counting_lab_lock_async)
    monkeypatch.setattr("app.services.lab_service.lab_lock", counting_lab_lock)
    monkeypatch.setattr("app.services.link_service.lab_lock_async", counting_lab_lock_async)

    response = await labs.create_nodes_from_paired_template(
        "demo.json",
        NodeFromPairedTemplate(template_key="juniper-vmx"),
        current_user=_admin(),
    )
    assert response["code"] == 200, response
    # Exactly one lab_lock acquisition for the entire paired-create flow.
    # (Inner LinkService.create_link receives _lab_lock_held=True and skips its
    # own lab_lock context.)
    assert acquire_count["n"] == 1


@pytest.mark.asyncio
async def test_208a_no_deadlock_when_link_service_called_with_lab_lock_held(patched_split):
    """Smoke: invoking link_service.create_link with _lab_lock_held=True from
    inside an outer lab_lock must not block. Without the kwarg this would
    block on the inner fcntl flock acquisition (LabLockTimeout after 5s)."""
    import json
    from app.services.lab_lock import lab_lock
    from app.services.link_service import LinkService

    settings = patched_split
    # Seed a 2-node lab so the link has real endpoints to attach to.
    lab_path = settings.LABS_DIR / "demo.json"
    lab_path.write_text(json.dumps({
        "schema": 2,
        "id": "lab-208a",
        "meta": {"name": "demo"},
        "viewport": {"x": 0, "y": 0, "zoom": 1.0},
        "nodes": {
            "1": {"id": 1, "name": "n1", "type": "qemu", "template": "csr",
                  "image": "csr", "ethernet": 1, "console": "telnet",
                  "interfaces": [{"index": 0, "name": "Gi1", "network_id": 0}]},
            "2": {"id": 2, "name": "n2", "type": "qemu", "template": "csr",
                  "image": "csr", "ethernet": 1, "console": "telnet",
                  "interfaces": [{"index": 0, "name": "Gi1", "network_id": 0}]},
        },
        "networks": {},
        "links": [],
        "defaults": {"link_style": "orthogonal"},
    }))

    link_service = LinkService()
    # Hold outer lab_lock and call create_link with _lab_lock_held=True.
    with lab_lock("demo.json", settings.LABS_DIR, timeout_s=2.0):
        link_payload, network_payload, replayed = await link_service.create_link(
            "demo.json",
            {"node_id": 1, "interface_index": 0},
            {"node_id": 2, "interface_index": 0},
            _lab_lock_held=True,
        )
    # If the lab_lock had not been short-circuited the call would have raised
    # LabLockTimeout before completing, so reaching this point IS the test.
    assert link_payload is not None
    assert replayed is False


# ---- #208b multi-link partial-failure compensation ----------------------


# Three-node paired template with TWO auto-links: a→b and a→c. When the
# second link's creation fails, the first must be torn down before snapshot
# restore so host-side attach work + implicit bridge are released.
THREE_NODE_TWO_LINK_TEMPLATE = {
    "schema": 1,
    "id": "three-node-two-link",
    "name": "Three-Node Test (2 links)",
    "vendor": "synthetic",
    "kind": "paired",
    "nodes": [
        {"id": "a", "name": "Node A", "kind": "qemu", "image": "img.qcow2",
         "cpu": 1, "ram": 512, "ethernet": 2,
         "interface_naming": {"explicit": ["eth0", "eth1"]}},
        {"id": "b", "name": "Node B", "kind": "qemu", "image": "img.qcow2",
         "cpu": 1, "ram": 512, "ethernet": 1,
         "interface_naming": {"explicit": ["eth0"]}},
        {"id": "c", "name": "Node C", "kind": "qemu", "image": "img.qcow2",
         "cpu": 1, "ram": 512, "ethernet": 1,
         "interface_naming": {"explicit": ["eth0"]}},
    ],
    "links": [
        {"from_node": "a", "from_iface": "eth0", "to_node": "b", "to_iface": "eth0"},
        {"from_node": "a", "from_iface": "eth1", "to_node": "c", "to_iface": "eth0"},
    ],
}


@pytest.mark.asyncio
async def test_208b_compensates_first_link_when_second_fails(patched_split, monkeypatch):
    """Multi-link paired-create: if link 2 fails, link 1's delete_link must
    be called (with _lab_lock_held=True) before snapshot restore so the
    implicit bridge + host-side attach work get torn down. Without
    compensation, lab.json would revert but kernel state would persist."""
    settings = patched_split
    _seed_paired_template(settings, THREE_NODE_TWO_LINK_TEMPLATE, key="three-node-two-link")
    _seed_empty_lab(settings)

    from app.services.link_service import LinkService

    real_create = LinkService.create_link
    real_delete = LinkService.delete_link

    create_calls = {"n": 0}
    delete_args: list[tuple] = []
    fake_first_link_id = "fake-first-link-id"

    async def flaky_create_link(self, lab_path, from_endpoint, to_endpoint,
                                 *, style_override=None, idempotency_key=None,
                                 _lab_lock_held=False):
        create_calls["n"] += 1
        if create_calls["n"] == 1:
            # Simulate a successful link creation; return a payload but DON'T
            # actually mutate lab.json (that's not what this test is about).
            return ({"id": fake_first_link_id, "from": from_endpoint,
                     "to": {"network_id": 999}}, None, False)
        # Second call fails — should trigger compensation of the first.
        raise RuntimeError("simulated link 2 failure")

    async def spy_delete_link(self, lab_path, link_id, *, _lab_lock_held=False):
        delete_args.append((lab_path, link_id, _lab_lock_held))
        # No-op success — the compensation contract is "best effort".
        return (True, None)

    monkeypatch.setattr(LinkService, "create_link", flaky_create_link)
    monkeypatch.setattr(LinkService, "delete_link", spy_delete_link)

    response = await labs.create_nodes_from_paired_template(
        "demo.json",
        NodeFromPairedTemplate(template_key="three-node-two-link"),
        current_user=_admin(),
    )

    body = _response_json(response)
    assert _response_status(response) == 500, response
    assert body["code"] == 500
    assert "simulated link 2 failure" in body["message"]
    # Compensation: delete_link called once for the first (successful) link,
    # with _lab_lock_held=True (we're inside the outer lab_lock).
    assert len(delete_args) == 1, delete_args
    _, comp_link_id, comp_held = delete_args[0]
    assert comp_link_id == fake_first_link_id
    assert comp_held is True

    # Snapshot restore: lab.json has zero nodes, networks, links.
    import json
    lab_data = json.loads((settings.LABS_DIR / "demo.json").read_text())
    assert lab_data["nodes"] == {}
    assert lab_data["networks"] == {}
    assert lab_data["links"] == []

    # Restore real methods (paranoia for downstream tests, monkeypatch will
    # do this automatically but be explicit).
    monkeypatch.setattr(LinkService, "create_link", real_create)
    monkeypatch.setattr(LinkService, "delete_link", real_delete)


@pytest.mark.asyncio
async def test_208b_compensation_failure_logged_but_does_not_block_restore(
    patched_split, monkeypatch, caplog
):
    """If delete_link itself raises during compensation, the failure is
    logged and snapshot restore still proceeds — leaving the lab in the
    cleanest possible state (lab.json reverted, kernel state may need
    manual cleanup but that's surfaced in logs)."""
    import logging

    settings = patched_split
    _seed_paired_template(settings, THREE_NODE_TWO_LINK_TEMPLATE, key="three-node-two-link")
    _seed_empty_lab(settings)

    from app.services.link_service import LinkService

    create_calls = {"n": 0}

    async def flaky_create_link(self, lab_path, from_endpoint, to_endpoint,
                                 *, style_override=None, idempotency_key=None,
                                 _lab_lock_held=False):
        create_calls["n"] += 1
        if create_calls["n"] == 1:
            return ({"id": "lid1", "from": from_endpoint, "to": {"network_id": 1}}, None, False)
        raise RuntimeError("link 2 failed")

    async def angry_delete_link(self, lab_path, link_id, *, _lab_lock_held=False):
        raise RuntimeError("delete_link blew up")

    monkeypatch.setattr(LinkService, "create_link", flaky_create_link)
    monkeypatch.setattr(LinkService, "delete_link", angry_delete_link)

    with caplog.at_level(logging.WARNING):
        response = await labs.create_nodes_from_paired_template(
            "demo.json",
            NodeFromPairedTemplate(template_key="three-node-two-link"),
            current_user=_admin(),
        )

    # Endpoint still returns 500 with the original error (not the compensation error).
    body = _response_json(response)
    assert _response_status(response) == 500
    assert body["code"] == 500
    assert "link 2 failed" in body["message"]
    # Compensation failure was logged but did NOT prevent snapshot restore.
    comp_warnings = [r for r in caplog.records if "compensation delete_link" in r.message]
    assert len(comp_warnings) == 1
    # Snapshot restore still happened.
    import json
    lab_data = json.loads((settings.LABS_DIR / "demo.json").read_text())
    assert lab_data["nodes"] == {}


# ---- #208e error code mapping ------------------------------------------


@pytest.mark.asyncio
async def test_208e_paired_iface_lookup_error_returns_422(patched_split, monkeypatch):
    """When _PairedIfaceLookupError raises during the link-creation phase
    (downstream of pre-flight, e.g. template was edited concurrently), the
    endpoint returns 422 (template defect, operator can fix) — not 500."""
    settings = patched_split
    _seed_paired_template(settings, VMX_PAIRED_TEMPLATE)
    _seed_empty_lab(settings)

    from app.routers import labs as labs_module

    real_resolve = labs_module._resolve_iface_index

    def angry_resolve(node, _child, iface_name):
        raise labs_module._PairedIfaceLookupError(
            f"Simulated post-pre-flight defect: interface {iface_name!r} on "
            f"node {node.get('name')!r} disappeared."
        )

    monkeypatch.setattr(labs_module, "_resolve_iface_index", angry_resolve)

    response = await labs.create_nodes_from_paired_template(
        "demo.json",
        NodeFromPairedTemplate(template_key="juniper-vmx"),
        current_user=_admin(),
    )
    body = _response_json(response)
    assert _response_status(response) == 422, response
    assert body["code"] == 422
    assert "interface lookup" in body["message"].lower()
    monkeypatch.setattr(labs_module, "_resolve_iface_index", real_resolve)


@pytest.mark.asyncio
async def test_208e_link_contention_returns_409(patched_split, monkeypatch):
    """Bounded-wait contention timeout (LinkContentionError) → 409, signaling
    the operator can retry."""
    settings = patched_split
    _seed_paired_template(settings, VMX_PAIRED_TEMPLATE)
    _seed_empty_lab(settings)

    from app.services.link_service import LinkService, LinkContentionError

    async def contended_create_link(self, lab_path, from_endpoint, to_endpoint,
                                     *, style_override=None, idempotency_key=None,
                                     _lab_lock_held=False):
        raise LinkContentionError("simulated mutex contention")

    monkeypatch.setattr(LinkService, "create_link", contended_create_link)

    response = await labs.create_nodes_from_paired_template(
        "demo.json",
        NodeFromPairedTemplate(template_key="juniper-vmx"),
        current_user=_admin(),
    )
    body = _response_json(response)
    assert _response_status(response) == 409, response
    assert body["code"] == 409
    assert "concurrent" in body["message"].lower() or "blocked" in body["message"].lower()


@pytest.mark.asyncio
async def test_208a_release_ip_does_not_deadlock_when_lab_lock_held(patched_split):
    """Architect review fix: NetworkService._release_ip used to acquire
    lab_lock unconditionally — that's a latent deadlock when called from
    inside paired-create's outer lab_lock (during compensation of an
    IPAM-bearing link). With the architect-iter1 fix, _release_ip now
    accepts _lab_lock_held=True and skips the inner acquisition.

    This test directly exercises the deadlock-prone path: hold the outer
    lab_lock, seed a network with a used IP, call _release_ip with
    _lab_lock_held=True, assert it returns within the lab_lock timeout
    (~5s) instead of timing out."""
    import json
    from app.services.lab_lock import lab_lock
    from app.services.network_service import NetworkService

    settings = patched_split
    # Seed a network with an IPv4 ``runtime.used_ips`` so _release_ip's
    # mutation path (the one that acquires lab_lock) is actually entered.
    lab_path = settings.LABS_DIR / "demo.json"
    lab_path.write_text(json.dumps({
        "schema": 2,
        "id": "lab-208a-ipam",
        "meta": {"name": "demo"},
        "viewport": {"x": 0, "y": 0, "zoom": 1.0},
        "nodes": {},
        "networks": {
            "1": {
                "id": 1,
                "name": "n1",
                "type": "linux_bridge",
                "left": 0, "top": 0, "icon": "Bridge.png",
                "width": 0, "style": "", "linkstyle": "", "color": "",
                "label": "", "visibility": True, "implicit": False,
                "smart": 0, "config": {"cidr": "10.0.0.0/24"},
                "runtime": {"used_ips": ["10.0.0.5", "10.0.0.6"]},
            },
        },
        "links": [],
        "defaults": {"link_style": "orthogonal"},
    }))

    # Hold outer lab_lock and call _release_ip with _lab_lock_held=True.
    # If the kwarg isn't honored the call would block on inner fcntl flock
    # and hit LabLockTimeout (default 5s) raising LabLockTimeout.
    with lab_lock("demo.json", settings.LABS_DIR, timeout_s=2.0):
        removed = NetworkService()._release_ip(
            "demo.json", 1, "10.0.0.5", _lab_lock_held=True
        )
    assert removed is True
    # The IP was actually removed.
    after = json.loads(lab_path.read_text())
    assert after["networks"]["1"]["runtime"]["used_ips"] == ["10.0.0.6"]


@pytest.mark.asyncio
async def test_208iter3_node_runtime_error_returns_422(patched_split, monkeypatch):
    """``LinkService.create_link`` re-raises ``NodeRuntimeError`` from
    ``_hot_attach_running_endpoints`` when the runtime refuses a hot-attach.
    The single-node /links route maps that to 422; this test enforces that
    the paired route does the same so the two routes don't drift (Codex
    re-review finding)."""
    settings = patched_split
    _seed_paired_template(settings, VMX_PAIRED_TEMPLATE)
    _seed_empty_lab(settings)

    from app.services.link_service import LinkService
    from app.services.node_runtime_service import NodeRuntimeError

    async def attach_refused(self, lab_path, from_endpoint, to_endpoint,
                              *, style_override=None, idempotency_key=None,
                              _lab_lock_held=False):
        raise NodeRuntimeError("hot-attach refused: node not running")

    monkeypatch.setattr(LinkService, "create_link", attach_refused)

    response = await labs.create_nodes_from_paired_template(
        "demo.json",
        NodeFromPairedTemplate(template_key="juniper-vmx"),
        current_user=_admin(),
    )
    body = _response_json(response)
    assert _response_status(response) == 422, response
    assert body["code"] == 422
    assert "hot-attach" in body["message"]


@pytest.mark.asyncio
async def test_208iter3_host_net_error_returns_422(patched_split, monkeypatch):
    """Same path for ``host_net.HostNetError`` (kernel-side bridge/veth/TAP
    failure during hot-attach)."""
    settings = patched_split
    _seed_paired_template(settings, VMX_PAIRED_TEMPLATE)
    _seed_empty_lab(settings)

    from app.services import host_net
    from app.services.link_service import LinkService

    async def host_net_failed(self, lab_path, from_endpoint, to_endpoint,
                               *, style_override=None, idempotency_key=None,
                               _lab_lock_held=False):
        raise host_net.HostNetError("bridge_add: permission denied")

    monkeypatch.setattr(LinkService, "create_link", host_net_failed)

    response = await labs.create_nodes_from_paired_template(
        "demo.json",
        NodeFromPairedTemplate(template_key="juniper-vmx"),
        current_user=_admin(),
    )
    body = _response_json(response)
    assert _response_status(response) == 422, response
    assert body["code"] == 422
    assert "host-net" in body["message"]


@pytest.mark.asyncio
async def test_208e_unexpected_exception_still_returns_500(patched_split, monkeypatch):
    """Exception classes outside the documented mapping (operator-meaningful
    error subset) keep returning 500 so they show up in error monitoring as
    actual server errors needing investigation."""
    settings = patched_split
    _seed_paired_template(settings, VMX_PAIRED_TEMPLATE)
    _seed_empty_lab(settings)

    from app.services.link_service import LinkService

    async def angry_create_link(self, lab_path, from_endpoint, to_endpoint,
                                 *, style_override=None, idempotency_key=None,
                                 _lab_lock_held=False):
        raise RuntimeError("filesystem went on holiday")

    monkeypatch.setattr(LinkService, "create_link", angry_create_link)

    response = await labs.create_nodes_from_paired_template(
        "demo.json",
        NodeFromPairedTemplate(template_key="juniper-vmx"),
        current_user=_admin(),
    )
    body = _response_json(response)
    assert _response_status(response) == 500, response
    assert body["code"] == 500
    assert "filesystem" in body["message"]


# ---- #208-MEDIUM: bad child scalars surface as 422 (template defect) ----


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("child", "field", "value"),
    [(1, "ethernet", "not-an-int"), (0, "cpu", "not-an-int"), (0, "ram", "huge")],
    ids=["ethernet", "cpu", "ram"],
)
async def test_208medium_bad_scalar_returns_422_via_preflight(patched_split, child, field, value):
    """A non-integer ``ethernet``, ``cpu`` or ``ram`` is a template defect,
    not a server bug. The pre-flight scalar check (#208 codex-iter3) returns
    a reason string so the endpoint returns 422 with a fix-the-template
    message before the node phase runs."""
    settings = patched_split
    bad = json.loads(json.dumps(VMX_PAIRED_TEMPLATE))
    bad["nodes"][child][field] = value
    _seed_paired_template(settings, bad)
    _seed_empty_lab(settings)

    response = await labs.create_nodes_from_paired_template(
        "demo.json",
        NodeFromPairedTemplate(template_key="juniper-vmx"),
        current_user=_admin(),
    )
    body = _response_json(response)
    assert _response_status(response) == 422, response
    assert body["code"] == 422
    assert field in body["message"]
    assert "integer" in body["message"]


# ---- #208 codex-iter3: catalog-build paths fault-tolerate bad scalars --


def test_208iter3_node_catalog_survives_bad_paired_child_scalar(patched_split):
    """A paired template with ``cpu: "not-an-int"`` on one child must not
    crash ``build_node_catalog()`` — Codex re-review showed the int casts in
    ``_build_paired_catalog`` and ``_load_synthetic_paired_child_templates``
    propagated ValueError out of the catalog endpoint, taking the modal down
    before the new ``valid:false`` banner ever rendered."""
    settings = patched_split
    bad = json.loads(json.dumps(VMX_PAIRED_TEMPLATE))
    bad["nodes"][0]["cpu"] = "not-an-int"
    _seed_paired_template(settings, bad)

    service = TemplateService()
    catalog = service.build_node_catalog()
    paired_entries = catalog["paired_templates"]
    assert len(paired_entries) == 1
    entry = paired_entries[0]
    assert entry["valid"] is False
    assert entry["invalid_reason"] is not None
    assert "cpu" in entry["invalid_reason"]


def test_208iter3_synthetic_child_load_skips_broken_child(patched_split, caplog):
    """A child with a busted ``interface_naming`` block (raises TemplateError
    via ``_validate_interface_naming``) must not crash the catalog load. The
    other children still appear; only the broken child is skipped with a
    warning log."""
    settings = patched_split
    bad = json.loads(json.dumps(VMX_PAIRED_TEMPLATE))
    # ``interface_naming`` must be an object — handing it a list trips
    # _validate_interface_naming → TemplateError, which the new try/except
    # catches and converts into skip-but-log.
    bad["nodes"][0]["interface_naming"] = ["this", "shape", "is", "wrong"]
    _seed_paired_template(settings, bad)

    service = TemplateService()
    with caplog.at_level("WARNING"):
        templates = service._load_synthetic_paired_child_templates()

    keys = {t.key for t in templates}
    assert "juniper-vmx__vfp" in keys
    assert "juniper-vmx__vcp" not in keys
    assert any(
        "Synthetic paired-child template skipped" in rec.message for rec in caplog.records
    )


def test_208iter3_invalid_child_marks_parent_invalid_and_skips_synthetic(
    patched_split, caplog
):
    """Synthetic-child rejection and parent ``valid:false`` must stay aligned."""
    settings = patched_split
    bad = json.loads(json.dumps(VMX_PAIRED_TEMPLATE))
    bad["nodes"][0]["interface_naming"] = ["wrong", "shape"]
    _seed_paired_template(settings, bad)

    service = TemplateService()
    with caplog.at_level("WARNING"):
        catalog = service._build_paired_catalog()
        templates = service._load_synthetic_paired_child_templates()

    entry = catalog[0]
    assert entry["valid"] is False
    assert entry["invalid_reason"] is not None
    assert "interface_naming" in entry["invalid_reason"]

    keys = {t.key for t in templates}
    assert "juniper-vmx__vfp" in keys
    assert "juniper-vmx__vcp" not in keys
    assert any(
        "Synthetic paired-child template skipped" in rec.message for rec in caplog.records
    )


def test_208iter3_synthetic_child_load_uses_safe_default_for_bad_scalar(patched_split):
    """Bad scalars on a synthetic child don't take the catalog down — the
    template's parent paired entry already gets ``valid:false`` (via
    ``validate_paired_template``), and the synthetic child loads with a
    safe default. Together they keep the catalog endpoint serving while
    surfacing the real defect to the operator."""
    settings = patched_split
    bad = json.loads(json.dumps(VMX_PAIRED_TEMPLATE))
    bad["nodes"][0]["cpu"] = "not-an-int"
    _seed_paired_template(settings, bad)

    service = TemplateService()
    templates = service._load_synthetic_paired_child_templates()
    by_key = {t.key: t for t in templates}
    # Both children still load — the bad scalar defaults to 1, but the
    # operator-facing signal is the parent paired entry's valid:false.
    assert "juniper-vmx__vcp" in by_key
    assert by_key["juniper-vmx__vcp"].cpu == 1


def test_207iter3_predictor_normalizes_unsupported_kind_to_qemu(patched_split):
    """Older paired recipes can use the former QEMU fallback as an alias."""
    from app.services.template_service import validate_paired_template

    weird_template = {
        "schema": 1,
        "id": "weird-paired",
        "name": "Weird paired",
        "vendor": "test",
        "kind": "paired",
        "nodes": [
            {"id": "a", "name": "A", "kind": "weirdkind", "image": "x.qcow2",
             "ethernet": 2, "console": "telnet"},
            {"id": "b", "name": "B", "kind": "qemu", "image": "y.qcow2",
             "ethernet": 1, "console": "telnet"},
        ],
        "links": [
            # This recipe predates the neutral QEMU interface names.
            {"from_node": "a", "from_iface": "Gi1", "to_node": "b", "to_iface": "Gi1"},
        ],
    }

    reason = validate_paired_template(weird_template)
    assert reason is None, f"Predictor drifted from runtime — got reason: {reason}"
    child = weird_template["nodes"][0]
    payload = labs._build_paired_child_payload(
        node_id=7, template_key="weird-paired", child=child,
        child_id="a", name="A", left=0, top=0,
    )
    assert [iface["name"] for iface in payload["interfaces"]] == ["eth0", "eth1"]
    assert labs._resolve_iface_index(payload, child, "Gi1") == 0


@pytest.mark.parametrize("naming", [{"format": "eth{n}"}, {"explicit": ["eth0"]}])
def test_legacy_qemu_fallback_alias_does_not_override_template_names(naming):
    from app.services.template_service import _paired_child_iface_names, paired_child_iface_index

    child = {"kind": "qemu", "ethernet": 1, "interface_naming": naming}
    available = _paired_child_iface_names(child)
    assert paired_child_iface_index(child, "eth0", available) == 0
    assert paired_child_iface_index(child, "Gi1", available) is None


def test_207iter3_predictor_and_runtime_share_kind_normalization():
    """Whitespace-padded supported kinds must yield identical iface names."""
    from app.services.template_service import (
        _paired_child_iface_names,
        normalize_paired_child_kind,
    )

    child = {
        "id": "docker-child",
        "name": "Docker Child",
        "kind": " docker ",
        "image": "alpine:latest",
        "ethernet": 2,
        "console": "telnet",
    }

    predictor_names = _paired_child_iface_names(child)
    payload = labs._build_paired_child_payload(
        node_id=7,
        template_key="paired-docker",
        child=child,
        child_id="docker-child",
        name="Docker Child",
        left=0,
        top=0,
    )
    runtime_names = [iface["name"] for iface in payload["interfaces"]]

    assert normalize_paired_child_kind(child["kind"]) == "docker"
    assert predictor_names == ["eth0", "eth1"]
    assert runtime_names == predictor_names


def test_207iter3_predictor_blank_kind_falls_back_to_qemu():
    """Empty/None kind also normalizes to qemu (→ Gi*), same as runtime."""
    from app.services.template_service import _paired_child_iface_names

    blank = {"ethernet": 2, "kind": ""}
    assert _paired_child_iface_names(blank) == ["eth0", "eth1"]

    missing = {"ethernet": 1}
    assert _paired_child_iface_names(missing) == ["eth0"]


def test_208iter3_validate_paired_template_flags_bad_cpu(patched_split):
    """``validate_paired_template`` returns a reason for any non-int scalar
    field on any child — covers cpu/ram/ethernet/cpulimit, not just the
    ethernet that was already covered via the predictor crash path."""
    from app.services.template_service import validate_paired_template

    bad_cpu = json.loads(json.dumps(VMX_PAIRED_TEMPLATE))
    bad_cpu["nodes"][1]["cpu"] = "huge"
    reason_cpu = validate_paired_template(bad_cpu)
    assert reason_cpu is not None
    assert "cpu" in reason_cpu
    assert "integer" in reason_cpu

    bad_ram = json.loads(json.dumps(VMX_PAIRED_TEMPLATE))
    bad_ram["nodes"][0]["ram"] = "lots"
    reason_ram = validate_paired_template(bad_ram)
    assert reason_ram is not None
    assert "ram" in reason_ram

    bad_cpulimit = json.loads(json.dumps(VMX_PAIRED_TEMPLATE))
    bad_cpulimit["nodes"][0]["cpulimit"] = "max"
    reason_cpulimit = validate_paired_template(bad_cpulimit)
    assert reason_cpulimit is not None
    assert "cpulimit" in reason_cpulimit


# ---- #206 codex-iter3: NodeUpdate.console accepts "serial" -------------


def test_206iter3_node_update_accepts_serial_console():
    """Paired-template Juniper children persist ``console: "serial"``. The
    edit modal always re-submits ``console`` along with the rest of the form,
    so before this fix saving an unchanged paired child would 422 on
    ``NodeUpdate.console`` Literal validation. Verify ``serial`` round-trips
    cleanly through the schema now."""
    from app.schemas.node import NodeUpdate

    update = NodeUpdate(console="serial")
    assert update.console == "serial"

    # Other valid values still accepted.
    for v in ("telnet", "vnc", "rdp"):
        assert NodeUpdate(console=v).console == v


def test_206iter3_node_update_rejects_unknown_console():
    """Widening NodeUpdate.console to allow ``serial`` must NOT open the
    door to arbitrary console types — anything outside the four-value enum
    still 422s."""
    import pydantic

    from app.schemas.node import NodeUpdate

    with pytest.raises(pydantic.ValidationError):
        NodeUpdate(console="spice")

@pytest.mark.asyncio
async def test_208medium_node_phase_422_path_rolls_back_lab(patched_split):
    """Bad-scalar 422 must still trigger snapshot restore — partial node
    payloads written before the failing child must not survive in lab.json."""
    settings = patched_split
    bad = json.loads(json.dumps(VMX_PAIRED_TEMPLATE))
    # Make the SECOND child fail so the first has already been written into
    # the in-memory ``nodes_map`` before the ValueError fires.
    bad["nodes"][1]["cpu"] = "not-an-int"
    _seed_paired_template(settings, bad)
    lab_path = _seed_empty_lab(settings)

    response = await labs.create_nodes_from_paired_template(
        "demo.json",
        NodeFromPairedTemplate(template_key="juniper-vmx"),
        current_user=_admin(),
    )
    body = _response_json(response)
    assert _response_status(response) == 422, response
    assert body["code"] == 422

    # Snapshot restore: lab.json must be back to empty nodes/links.
    restored = json.loads(lab_path.read_text())
    assert restored.get("nodes") == {}, restored
    assert restored.get("links") == [], restored


# ---- generated-key collisions with standalone templates -----------------


def _seed_generated_key_collision(settings) -> None:
    paired = {
        "kind": "paired",
        "name": "Paired fixture",
        "nodes": [
            {
                "id": "child",
                "name": "Generated child",
                "kind": " QEMU ",
                "image": "generated.qcow2",
                "ethernet": 1,
            },
            {
                "id": "other",
                "name": "Unrelated generated child",
                "kind": "qemu",
                "image": "other.qcow2",
                "ethernet": 1,
            },
        ],
        "links": [],
    }
    _seed_paired_template(settings, paired, key="pair")
    (settings.USER_TEMPLATES_DIR / "pair__child.yml").write_text(
        "type: ' QEMU '\n"
        "name: Standalone definition\n"
        "description: private-standalone-detail\n"
        "cpu: 7\n"
        "ram: 4096\n"
        "ethernet: 2\n"
    )


def test_real_template_wins_generated_key_collision(patched_split):
    _seed_generated_key_collision(patched_split)
    service = TemplateService()

    listed = service.list_templates("qemu")
    assert listed["pair__child"]["name"] == "Standalone definition"
    assert listed["pair__child"]["paired_parent"] is None
    assert listed["pair__other"]["paired_parent"] == "pair"

    direct = service.get_template("qemu", "pair__child")
    assert direct.name == "Standalone definition"
    assert direct.paired_parent is None

    catalog = service.build_node_catalog()
    matching = [
        entry
        for entry in catalog["templates"]
        if entry["key"] == "pair__child" and entry["type"] == "qemu"
    ]
    assert len(matching) == 1
    assert matching[0]["name"] == "Standalone definition"
    assert matching[0]["paired_parent"] is None
    assert any(entry["key"] == "pair__other" for entry in catalog["templates"])


def test_public_listing_hides_generated_children_but_keeps_real_double_underscore(
    patched_split,
    template_listing_route_client,
):
    _seed_generated_key_collision(patched_split)
    internal = TemplateService().list_templates("qemu")
    assert internal["pair__other"]["paired_parent"] == "pair"
    assert internal["pair__child"]["paired_parent"] is None

    response = template_listing_route_client.get("/api/list/templates/qemu")

    assert response.status_code == 200
    payload = response.json()
    assert payload["code"] == 200
    assert payload["status"] == "success"
    assert payload["message"] == "Templates listed successfully."
    assert set(payload["data"]) == {"pair__child"}
    assert payload["data"]["pair__child"] == internal["pair__child"]


def test_only_colliding_generated_child_is_skipped(patched_split, caplog):
    import logging

    _seed_generated_key_collision(patched_split)
    service = TemplateService()
    with caplog.at_level(logging.WARNING, logger="nova-ve.template_service"):
        generated = service._load_synthetic_paired_child_templates()

    by_key = {template.key: template for template in generated}
    assert set(by_key) == {"pair__other"}
    assert by_key["pair__other"].paired_parent == "pair"
    warnings = [
        record.getMessage()
        for record in caplog.records
        if "standalone" in record.getMessage().lower()
    ]
    assert len(warnings) == 1
    assert "pair__child" in warnings[0]
    assert str(patched_split.USER_TEMPLATES_DIR) not in warnings[0]
    assert "private-standalone-detail" not in warnings[0]


def test_generated_key_collision_is_scoped_to_runtime_kind(patched_split):
    paired = {
        "kind": "paired",
        "nodes": [
            {"id": "child", "kind": " QEMU ", "ethernet": 1},
            {"id": "other", "kind": "qemu", "ethernet": 1},
        ],
        "links": [],
    }
    _seed_paired_template(patched_split, paired, key="pair")
    (patched_split.USER_TEMPLATES_DIR / "pair__child.yml").write_text(
        "type: docker\nname: Standalone container\nimage: fixture:latest\n"
    )
    service = TemplateService()

    generated = service._load_synthetic_paired_child_templates()
    assert {template.key for template in generated} == {"pair__child", "pair__other"}
    assert service.get_template("docker", "pair__child").paired_parent is None
    assert service.get_template("qemu", "pair__child").paired_parent == "pair"


def test_collision_marks_pair_invalid_with_actionable_reason(patched_split):
    _seed_generated_key_collision(patched_split)

    entry = TemplateService().build_node_catalog()["paired_templates"][0]
    assert entry["valid"] is False
    assert "pair__child" in entry["invalid_reason"]
    assert "qemu" in entry["invalid_reason"]
    assert "rename" in entry["invalid_reason"].lower()
    assert str(patched_split.USER_TEMPLATES_DIR) not in entry["invalid_reason"]
    assert "private-standalone-detail" not in entry["invalid_reason"]


@pytest.mark.asyncio
async def test_collision_preflight_rejects_before_lab_access_or_id_allocation(
    patched_split, monkeypatch
):
    _seed_generated_key_collision(patched_split)
    invalid_reason = TemplateService()._build_paired_catalog()[0]["invalid_reason"]

    def unexpected_access(*args, **kwargs):
        raise AssertionError(
            "collision preflight must finish before lab access or ID allocation"
        )

    monkeypatch.setattr(labs, "_locked_lab", unexpected_access)
    monkeypatch.setattr(labs, "allocate_node_id", unexpected_access)
    monkeypatch.setattr(labs, "allocate_network_id", unexpected_access)

    response = await labs.create_nodes_from_paired_template(
        "missing.json",
        NodeFromPairedTemplate(template_key="pair"),
        current_user=_admin(),
    )
    body = _response_json(response)
    assert _response_status(response) == 422
    assert body["code"] == 422
    assert invalid_reason in body["message"]
    assert "rename" in body["message"].lower()


@pytest.mark.asyncio
async def test_unrelated_malformed_standalone_does_not_block_paired_creation(
    patched_split,
):
    _seed_paired_template(patched_split, VMX_PAIRED_TEMPLATE)
    (patched_split.USER_TEMPLATES_DIR / "unrelated.yml").write_text(
        "type: qemu\nname: [unterminated\n"
    )
    _seed_empty_lab(patched_split)

    response = await labs.create_nodes_from_paired_template(
        "demo.json",
        NodeFromPairedTemplate(template_key="juniper-vmx"),
        current_user=_admin(),
    )
    assert response["code"] == 200, response


@pytest.mark.asyncio
@pytest.mark.parametrize("content", [b"type: [unterminated\n", b"\xff"])
async def test_matching_malformed_standalone_returns_safe_preflight_error(
    patched_split, content,
):
    _seed_generated_key_collision(patched_split)
    (patched_split.USER_TEMPLATES_DIR / "pair__child.yml").write_bytes(content)

    response = await labs.create_nodes_from_paired_template(
        "missing.json",
        NodeFromPairedTemplate(template_key="pair"),
        current_user=_admin(),
    )
    body = _response_json(response)
    assert _response_status(response) == 422
    assert "pair__child" in body["message"]
    assert "change the paired child id" in body["message"].lower()
    assert "rename the standalone template file" in body["message"].lower()
    assert str(patched_split.USER_TEMPLATES_DIR) not in body["message"]
    assert "unterminated" not in body["message"]


@pytest.mark.asyncio
async def test_non_mapping_candidate_fails_catalog_and_rejects_post_safely(
    patched_split,
):
    from app.services.template_service import TemplateError

    _seed_generated_key_collision(patched_split)
    candidate = patched_split.USER_TEMPLATES_DIR / "pair__child.yml"
    candidate.write_text("- invalid\n")

    with pytest.raises(TemplateError) as caught:
        TemplateService().build_node_catalog()
    catalog_error = str(caught.value)
    assert "pair__child" in catalog_error
    assert "mapping" in catalog_error
    assert str(candidate) not in catalog_error
    assert "invalid" not in catalog_error

    response = await labs.create_nodes_from_paired_template(
        "missing.json",
        NodeFromPairedTemplate(template_key="pair"),
        current_user=_admin(),
    )
    body = _response_json(response)
    assert _response_status(response) == 422
    assert "change the paired child id" in body["message"].lower()
    assert "rename the standalone template file" in body["message"].lower()
    assert str(candidate) not in body["message"]
    assert "invalid" not in body["message"]


def test_paired_semantic_error_precedes_collision(patched_split):
    _seed_generated_key_collision(patched_split)
    paired = TemplateService().get_paired_user_template("pair")
    paired["nodes"][0]["cpu"] = "not-an-int"

    reason = TemplateService().paired_template_invalid_reason("pair", paired)
    assert "cpu" in reason
    assert "integer" in reason
    assert "collides" not in reason


def test_paired_document_in_runtime_folder_does_not_collide(patched_split):
    _seed_generated_key_collision(patched_split)
    (patched_split.USER_TEMPLATES_DIR / "pair__child.yml").unlink()
    runtime_dir = patched_split.USER_TEMPLATES_DIR / "qemu"
    runtime_dir.mkdir()
    (runtime_dir / "pair__child.yml").write_text(
        json.dumps(
            {
                "kind": "paired",
                "nodes": [{"id": "nested", "kind": "qemu"}],
                "links": [],
            }
        )
    )
    service = TemplateService()
    paired = service.get_paired_user_template("pair")

    assert service.paired_template_invalid_reason("pair", paired) is None
    assert service.get_template("qemu", "pair__child").paired_parent == "pair"


@pytest.mark.asyncio
async def test_paired_lookup_and_preflight_use_to_thread(patched_split, monkeypatch):
    import asyncio

    _seed_generated_key_collision(patched_split)
    calls = []
    real_to_thread = asyncio.to_thread

    async def tracked_to_thread(func, /, *args, **kwargs):
        calls.append(func.__name__)
        return await real_to_thread(func, *args, **kwargs)

    monkeypatch.setattr(labs.asyncio, "to_thread", tracked_to_thread)
    response = await labs.create_nodes_from_paired_template(
        "missing.json",
        NodeFromPairedTemplate(template_key="pair"),
        current_user=_admin(),
    )

    assert _response_status(response) == 422
    assert calls == ["get_paired_user_template", "paired_template_invalid_reason"]


def test_node_catalog_does_not_reread_template_files(patched_split, monkeypatch):
    _seed_generated_key_collision(patched_split)
    template_paths = {
        patched_split.USER_TEMPLATES_DIR / "pair.json",
        patched_split.USER_TEMPLATES_DIR / "pair__child.yml",
    }
    reads = []
    real_read_text = Path.read_text

    def counted_read_text(path, *args, **kwargs):
        if path in template_paths:
            reads.append(path)
        return real_read_text(path, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", counted_read_text)
    TemplateService().build_node_catalog()

    assert {path: reads.count(path) for path in template_paths} == {
        path: 1 for path in template_paths
    }
