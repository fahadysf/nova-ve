"""The #439 wiring helpers as the existing-lab editor relies on them.

A link endpoint names a batch reference or an existing id, never both; the
MAC check is the caller's to scope; and a stored link that was written
without ``interface_index`` still occupies its port.
"""

import pytest
from pydantic import ValidationError

from app.services import host_net
from app.services.lab_build_wiring import (
    BuildLink,
    BuildNetworkEndpoint,
    BuildNodeEndpoint,
    append_build_link,
    build_wiring,
)
from app.services.lab_service import _empty_lab_json


def no_host_helper(monkeypatch):
    monkeypatch.setattr(host_net, "_invoke_helper", lambda *args: pytest.fail(str(args)))


def test_an_endpoint_names_a_batch_reference_or_an_existing_id():
    port = BuildNodeEndpoint(node="r1", interface_index=0)
    assert (port.node, port.node_id) == ("r1", None)
    existing = BuildNodeEndpoint(node_id=7, interface_index=2)
    assert (existing.node, existing.node_id, existing.interface_index) == (None, 7, 2)
    assert BuildNetworkEndpoint(network="lan").network == "lan"
    assert BuildNetworkEndpoint(network_id=3).network_id == 3


@pytest.mark.parametrize("endpoint", [
    {"node": "r1", "node_id": 7, "interface_index": 0},
    {"interface_index": 0},
    {"node_id": 0, "interface_index": 0},
    {"node_id": -1, "interface_index": 0},
    {"node_id": 7.5, "interface_index": 0},
    {"node": "r1", "interface_index": 0, "network": "lan"},
    {"network": "lan", "network_id": 3},
    {"node_id": 7, "interface_index": -1},
    {"node_id": 7},
])
def test_an_endpoint_names_exactly_one_target(endpoint):
    with pytest.raises(ValidationError):
        BuildLink.model_validate({"ref": "l", "from": endpoint, "to": {"network_id": 1}})


@pytest.mark.parametrize("other", [{"network": "lan", "network_id": 3}, {"node_id": 1, "interface_index": 0, "label": "x"}, {}])
def test_the_far_endpoint_holds_the_same_rule(other):
    with pytest.raises(ValidationError):
        BuildLink.model_validate({"ref": "l", "from": {"node": "r1", "interface_index": 0}, "to": other})


def test_a_link_between_batch_references_is_unchanged(monkeypatch):
    no_host_helper(monkeypatch)
    data = _empty_lab_json("demo", {})
    data["nodes"] = {"1": {"name": "one", "interfaces": [{}]}, "2": {"name": "two", "interfaces": [{}]}}
    spec = BuildLink.model_validate({
        "ref": "edge", "from": {"node": "a", "interface_index": 0}, "to": {"node": "b", "interface_index": 0},
    })
    _, link_refs = build_wiring(data, [], [spec], {"a": 1, "b": 2})
    assert link_refs["edge"] == [leg["id"] for leg in data["links"]]


def test_a_new_lab_build_still_refuses_an_id_nothing_created(monkeypatch):
    no_host_helper(monkeypatch)
    data = _empty_lab_json("demo", {})
    data["nodes"] = {"1": {"name": "one", "interfaces": [{}]}}
    to_missing_node = BuildLink.model_validate({
        "ref": "edge", "from": {"node": "a", "interface_index": 0}, "to": {"node_id": 2, "interface_index": 0},
    })
    with pytest.raises(ValueError, match=r"links\[0\]: to: unknown node id 2"):
        build_wiring(data, [], [to_missing_node], {"a": 1})
    to_missing_network = BuildLink.model_validate({
        "ref": "edge", "from": {"node": "a", "interface_index": 0}, "to": {"network_id": 5},
    })
    with pytest.raises(ValueError, match=r"links\[0\]: to: unknown network id 5"):
        build_wiring(data, [], [to_missing_network], {"a": 1})


def test_an_existing_lab_is_wired_by_canonical_id(monkeypatch):
    monkeypatch.setattr(host_net, "get_instance_id", lambda: "test")
    data = _empty_lab_json("lab", {})
    data["nodes"] = {
        "1": {"name": "R1", "interfaces": [{}, {}]}, "2": {"name": "R2", "interfaces": [{}]},
        "3": {"name": "R3", "interfaces": [{}]},
    }
    data["networks"] = {"5": {"id": 5, "name": "LAN"}}
    specs = [
        BuildLink.model_validate({"ref": "old", "from": {"node_id": 2, "interface_index": 0}, "to": {"network_id": 5}}),
        BuildLink.model_validate({"ref": "peer", "from": {"node_id": 1, "interface_index": 1},
                                  "to": {"node_id": 3, "interface_index": 0}}),
    ]
    network_refs, link_refs = build_wiring(data, [], specs, {}, mac_check=None)
    assert network_refs == {} and link_refs == {"old": ["lnk_001"], "peer": ["lnk_002", "lnk_003"]}
    assert data["links"][0]["from"] == {"node_id": 2, "interface_index": 0}
    assert data["links"][0]["to"] == {"network_id": 5}
    # The node-to-node link gets the next bridge id above the lab's own networks.
    assert data["networks"]["6"]["implicit"] is True
    assert [(leg["from"]["node_id"], leg["to"]["network_id"]) for leg in data["links"][1:]] == [(1, 6), (3, 6)]
    # A reference nothing in the batch created is still refused.
    again = BuildLink.model_validate({"ref": "again", "from": {"node": "x", "interface_index": 0}, "to": {"network_id": 5}})
    with pytest.raises(ValueError, match=r"links\[0\]: from: unknown node reference 'x'"):
        build_wiring(data, [], [again], {})


def _lab_with_a_duplicate_mac():
    """A lab that already holds a planned-MAC duplicate the batch did not cause."""
    data = _empty_lab_json("lab", {})
    data["nodes"] = {
        "1": {"name": "one", "interfaces": [{"planned_mac": "02:00:00:00:00:01"}]},
        "2": {"name": "two", "interfaces": [{"planned_mac": "02:00:00:00:00:01"}]},
    }
    data["networks"] = {"1": {"id": 1}}
    data["links"] = [{"id": "lnk_001", "from": {"node_id": 1, "interface_index": 0}, "to": {"network_id": 1}}]
    return data


def test_the_mac_check_is_the_callers_to_scope():
    # The builders stage into the caller's document even when a later check
    # refuses, so each attempt starts from its own copy.
    spec = BuildLink.model_validate({"ref": "l", "from": {"node_id": 2, "interface_index": 0}, "to": {"network_id": 1}})

    # A build checks the whole lab and reports the duplicate wherever it is.
    with pytest.raises(ValueError, match="share MAC 02:00:00:00:00:01 on network 1"):
        build_wiring(_lab_with_a_duplicate_mac(), [], [spec], {})

    seen = []
    skipped = _lab_with_a_duplicate_mac()
    assert build_wiring(skipped, [], [spec], {}, mac_check=None) == ({}, {"l": ["lnk_002"]})
    scoped = _lab_with_a_duplicate_mac()
    assert build_wiring(scoped, [], [spec], {}, mac_check=seen.append) == ({}, {"l": ["lnk_002"]})
    assert len(seen) == 1 and seen[0] is scoped, "the caller's check sees the wired document once, at the end"
    assert len(scoped["links"]) == 2, "an accepted scope leaves both links in place"


def test_a_stored_link_without_an_interface_index_still_occupies_its_port():
    data = _empty_lab_json("lab", {})
    data["nodes"] = {"1": {"name": "one", "interfaces": [{}, {}]}}
    data["networks"] = {"1": {"id": 1}, "2": {"id": 2}, "3": {"id": 3}}
    # Written before the index was always stored: it means interface 0.
    data["links"] = [{"id": "lnk_001", "from": {"node_id": 1}, "to": {"network_id": 1}}]
    with pytest.raises(ValueError, match="from.interface_index: interface 0 is already connected"):
        append_build_link(data, {"node_id": 1, "interface_index": 0}, {"network_id": 2})
    assert append_build_link(data, {"node_id": 1, "interface_index": 1}, {"network_id": 2}) == ["lnk_002"]
    assert append_build_link(data, {"network_id": 1}, {"network_id": 3}) == ["lnk_003"]
    with pytest.raises(ValueError, match="endpoints are already connected"):
        append_build_link(data, {"network_id": 3}, {"network_id": 1})
    assert len(data["links"]) == 3


def test_a_malformed_stored_link_does_not_break_the_occupancy_check():
    data = _empty_lab_json("lab", {})
    data["nodes"] = {"1": {"name": "one", "interfaces": [{}]}}
    data["networks"] = {"1": {"id": 1}}
    data["links"] = [{"id": "legacy", "from": "node-1", "to": {"network_id": 1}}, {"id": "empty"}]
    assert append_build_link(data, {"node_id": 1, "interface_index": 0}, {"network_id": 1}) == ["lnk_001"]
