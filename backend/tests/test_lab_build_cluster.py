# SPDX-License-Identifier: Apache-2.0
"""#436: full-lab creation follows the cluster rules of node and network creation."""
import asyncio
import json
import time
from unittest.mock import AsyncMock

import pytest
from sqlalchemy.orm import Session

from app.models.lab import LabBuildReceipt

from app.services.cluster.protocol import ClusterError
from app.services.cluster.registry import cluster_registry
from app.services.lab_build_nodes import BuildNode, BuildPairedNode, build_nodes
from app.services.lab_service import _empty_lab_json
from tests.test_lab_build_api import BUILD, LAB, client, db_engine, design, labs, registered_labs  # noqa: F401
from tests.test_lab_build_nodes import catalog, node  # noqa: F401

pytestmark = pytest.mark.asyncio

DHCP = {"dhcp": True, "cidr": "10.90.0.0/24"}


def host(host_id, *, local=False, **extra):
    return {"id": host_id, "name": host_id, "is_local": local, "drained": False, "report": {}, **extra}


@pytest.fixture
def cluster():
    """A controller plus one enrolled compute host."""
    cluster_registry.reset()
    cluster_registry.loaded = True
    cluster_registry.local_id = "local"
    cluster_registry.hosts = {
        "local": host("local", local=True), "peer": host("peer"),
        "busy": host("busy", drained=True),
    }
    yield cluster_registry
    cluster_registry.reset()


@pytest.fixture(autouse=True)
def no_host_inventory(monkeypatch):
    """The controller's own address inventory needs the privileged helper."""
    monkeypatch.setattr("app.services.network_service._host_ipv4_networks", lambda **_: [])


@pytest.fixture
def preflight(monkeypatch):
    check = AsyncMock()
    monkeypatch.setattr("app.routers.lab_build.cluster_networks.preflight_service_host", check)
    return check


async def build(client, design, mode="apply"):
    return await client.post(BUILD, params={"mode": mode}, json=design)


def stored(labs):
    return json.loads((labs / "team" / "exercise.json").read_text())


async def test_single_host_build_assigns_no_placement_or_service_host(client, design, labs, preflight):
    design["networks"][0]["config"] = DHCP
    response = await build(client, design)
    assert response.status_code == 201, response.text
    data = stored(labs)
    assert all("placement_host_id" not in n for n in data["nodes"].values())
    assert all("service_host_id" not in n["config"] for n in data["networks"].values())
    preflight.assert_not_awaited()


async def test_cluster_defaults_match_the_per_object_endpoints(client, design, labs, cluster, preflight):
    design["networks"][0]["config"] = DHCP
    response = await build(client, design)
    assert response.status_code == 201, response.text
    data = stored(labs)
    # Nodes stay on the controller's host; a managed network is served by it.
    assert all("placement_host_id" not in n for n in data["nodes"].values())
    lan = next(n for n in data["networks"].values() if n["name"] == "Student LAN")
    assert lan["config"]["service_host_id"] == "local"
    preflight.assert_not_awaited()


async def test_nodes_accept_a_pin_and_automatic_placement(client, design, labs, cluster, preflight):
    design["nodes"][0]["placement_host_id"] = "peer"
    design["nodes"][1]["placement_host_id"] = None
    response = await build(client, design)
    assert response.status_code == 201, response.text
    first, second = (stored(labs)["nodes"][str(i)] for i in response.json()["data"]["refs"]["nodes"].values())
    assert first["placement_host_id"] == "peer"
    assert "placement_host_id" in second and second["placement_host_id"] is None


async def test_unenrolled_pin_is_refused_without_creating_the_lab(client, design, labs, db_engine, cluster):
    design["nodes"][1]["placement_host_id"] = "nope"
    for mode in ("validate", "apply"):
        response = await build(client, design, mode)
        assert response.status_code == 422, response.text
        assert "nodes[1]" in response.json()["message"] and "not enrolled" in response.json()["message"]
    assert not list(labs.rglob("*.json"))


async def test_remote_service_host_is_stored_and_preflighted(client, design, labs, cluster, preflight):
    design["networks"][0]["config"] = {**DHCP, "service_host_id": "peer"}
    response = await build(client, design)
    assert response.status_code == 201, response.text
    lan = next(n for n in stored(labs)["networks"].values() if n["name"] == "Student LAN")
    assert lan["config"]["service_host_id"] == "peer"
    preflight.assert_awaited_once()
    [lab_id, network_id, config, kind, _stored] = preflight.await_args.args
    assert (config["service_host_id"], kind) == ("peer", "linux_bridge")
    assert network_id == lan["id"]


async def test_preflight_refusal_creates_nothing(client, design, labs, db_engine, cluster, preflight):
    preflight.side_effect = ClusterError("service_host_unreachable", "peer: uplink missing", status=409)
    design["networks"][0]["config"] = {**DHCP, "service_host_id": "peer"}
    for mode in ("validate", "apply"):
        response = await build(client, design, mode)
        assert response.status_code == 409 and "uplink missing" in response.json()["message"]
    assert not list(labs.rglob("*.json"))


@pytest.mark.parametrize("config,message", [
    ({**DHCP, "service_host_id": "nope"}, "not an enrolled compute host"),
    ({**DHCP, "service_host_id": "busy"}, "draining"),
    ({"service_host_id": "peer"}, "applies only to NAT-Cloud networks and bridges with DHCP"),
])
async def test_invalid_service_host_is_refused(client, design, labs, cluster, preflight, config, message):
    design["networks"][0]["config"] = config
    response = await build(client, design)
    assert response.status_code == 422, response.text
    assert "networks[0]" in response.json()["message"] and message in response.json()["message"]
    assert not list(labs.rglob("*.json"))
    preflight.assert_not_awaited()


def paired_template(catalog, **extra):  # noqa: F811
    (catalog / "appliance.json").write_text(json.dumps({
        "name": "Appliance", "kind": "paired", **extra,
        "nodes": [{"id": key, "image": "test.img", "ethernet": 2} for key in ("a", "b")],
        "links": [],
    }))


async def test_paired_children_follow_placement_and_same_host_rules(catalog, cluster):  # noqa: F811
    paired_template(catalog, same_host=True)
    data = _empty_lab_json("lab", {})
    refs = build_nodes(data, [BuildPairedNode(ref="p", type="paired", template="appliance",
                                              placement_host_id="peer")])
    a, b = (data["nodes"][str(refs[key])] for key in ("p.a", "p.b"))
    assert a["placement_host_id"] == b["placement_host_id"] == "peer"
    assert a["placement_group"] and a["placement_group"] == b["placement_group"]


async def test_paired_without_same_host_or_pin_adds_no_placement(catalog, cluster):  # noqa: F811
    paired_template(catalog)
    data = _empty_lab_json("lab", {})
    build_nodes(data, [BuildPairedNode(ref="p", type="paired", template="appliance")])
    assert all("placement_host_id" not in n and "placement_group" not in n
               for n in data["nodes"].values())


async def test_paired_pin_must_be_enrolled(catalog, cluster):  # noqa: F811
    paired_template(catalog)
    spec = BuildPairedNode(ref="p", type="paired", template="appliance", placement_host_id="nope")
    with pytest.raises(ValueError, match=r"nodes\[0\] \(p\).*not enrolled"):
        build_nodes(_empty_lab_json("lab", {}), [spec])


async def test_single_node_pin_must_be_enrolled(catalog, cluster):  # noqa: F811
    with pytest.raises(ValueError, match=r"nodes\[0\] \(r1\).*placement_host_id.*not enrolled"):
        build_nodes(_empty_lab_json("lab", {}), [node(placement_host_id="nope")])


async def apply(client, design, key="retry-1"):
    return await client.post(BUILD, params={"mode": "apply"}, json=design, headers={"Idempotency-Key": key})


async def test_retry_with_a_remote_service_host_replays_without_probing(
    client, design, labs, cluster, preflight,
):
    design["networks"][0]["config"] = {**DHCP, "service_host_id": "peer"}
    first = await apply(client, design)
    assert first.status_code == 201, first.text
    second = await apply(client, design)
    assert second.status_code == 200, second.text
    assert second.json()["data"]["replayed"] is True
    assert second.json()["data"]["refs"] == first.json()["data"]["refs"]
    preflight.assert_awaited_once()


async def test_replay_survives_the_service_host_draining_or_vanishing(
    client, design, labs, cluster, preflight,
):
    design["networks"][0]["config"] = {**DHCP, "service_host_id": "peer"}
    first = await apply(client, design)
    assert first.status_code == 201, first.text
    cluster.hosts["peer"]["drained"] = True
    preflight.side_effect = ClusterError("service_host_unreachable", "peer: gone", status=503)
    second = await apply(client, design)
    assert second.status_code == 200, second.text
    assert second.json()["data"]["replayed"] is True
    assert second.json()["data"]["lab"]["id"] == first.json()["data"]["lab"]["id"]
    preflight.assert_awaited_once()


async def test_existing_destination_conflicts_before_any_host_is_asked(
    client, design, labs, cluster, preflight,
):
    design["networks"][0]["config"] = {**DHCP, "service_host_id": "peer"}
    assert (await build(client, design)).status_code == 201
    for mode in ("validate", "apply"):
        again = await build(client, design, mode)
        assert again.status_code == 409, again.text
    preflight.assert_awaited_once()


async def test_unresponsive_service_host_times_out_and_releases_the_locks(
    client, design, labs, db_engine, cluster, preflight, monkeypatch,
):
    monkeypatch.setattr("app.routers.lab_build.SERVICE_HOST_PREFLIGHT_SECONDS", 0.2)
    cancelled = []

    async def never_answers(*_args):
        try:
            await asyncio.sleep(30)
        except asyncio.CancelledError:
            cancelled.append(True)
            raise

    preflight.side_effect = never_answers
    design["networks"][0]["config"] = {**DHCP, "service_host_id": "peer"}
    design["networks"].append({"ref": "wan", "name": "WAN", "type": "linux_bridge",
                               "config": {"dhcp": True, "cidr": "10.91.0.0/24", "service_host_id": "peer"}})
    begun = time.monotonic()
    response = await apply(client, design)
    assert time.monotonic() - begun < 5
    assert response.status_code == 503, response.text
    assert "peer" in response.json()["message"] and "no answer" in response.json()["message"]
    # Probed together, and neither left running.
    assert preflight.await_count == 2 and len(cancelled) == 2
    assert not list(labs.rglob("*.json"))
    assert registered_labs(db_engine) == []
    with Session(db_engine) as db:
        assert db.query(LabBuildReceipt).count() == 0

    # The locks are free: another lab can be created straight away.
    preflight.side_effect = None
    other = {**design, "lab": {**design["lab"], "filename": "team/other.json"},
             "networks": [], "links": [design["links"][0]]}
    created = await apply(client, other, key="other")
    assert created.status_code == 201, created.text
