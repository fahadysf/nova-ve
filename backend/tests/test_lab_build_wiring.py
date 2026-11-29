"""Wiring invariants specific to a complete design being staged in memory."""

import pytest
from pydantic import ValidationError

from app.services import host_net, network_service
from app.services.lab_build_wiring import BuildLink, BuildNetwork, build_wiring
from app.services.lab_service import _empty_lab_json


def test_authored_point_to_point_maps_anchors_to_concrete_legs(monkeypatch):
    monkeypatch.setattr(host_net, "_invoke_helper", lambda *args: pytest.fail(str(args)))
    data = _empty_lab_json("demo", {})
    data["nodes"] = {
        "1": {"name": "one", "interfaces": [{}]}, "2": {"name": "two", "interfaces": [{}]},
    }
    positions = {
        k: {"mode": "manual", "position": {"side": side, "offset": 0.25}}
        for k, side in (("from", "right"), ("to", "left"))
    }
    spec = BuildLink.model_validate({
        "ref": "edge", "from": {"node": "a", "interface_index": 0},
        "to": {"node": "b", "interface_index": 0}, "style_override": "bezier",
        "label": "named", "width": "3", "color": "blue",
        "endpoint_positions": positions, "metrics": {"delay_ms": 25},
    })
    network_refs, link_refs = build_wiring(data, [], [spec], {"a": 1, "b": 2})
    assert network_refs == {}
    bridge, = data["networks"].values()
    assert bridge["implicit"] and not bridge["visibility"]
    assert link_refs["edge"] == [leg["id"] for leg in data["links"]]
    for side, leg in zip(("from", "to"), data["links"], strict=True):
        assert leg["endpoint_positions"] == {"from": positions[side]}
        assert leg["metrics"]["delay_ms"] == 25
        assert (leg["label"], leg["width"], leg["color"], leg["style_override"]) == (
            "named", "3", "blue", "bezier",
        )


def test_overlapping_dhcp_bridges_within_one_unpublished_lab(monkeypatch):
    data = _empty_lab_json("demo", {})
    monkeypatch.setattr(host_net, "get_instance_id", lambda: "test")
    monkeypatch.setattr(network_service, "_check_bridge_dhcp_overlaps", lambda *a, **k: None)
    specs = [
        BuildNetwork(ref=name, name=name, config={"cidr": "10.81.0.0/24", "dhcp": True})
        for name in ("one", "two")
    ]
    with pytest.raises(ValueError, match=r"networks\[1\].*overlaps"):
        build_wiring(data, specs, [], {})


def test_build_network_membership_checks_and_owned_runtime_fields(monkeypatch):
    data = _empty_lab_json("demo", {})
    monkeypatch.setattr(network_service, "find_nat_cloud_owner", lambda _: None)
    with pytest.raises(ValidationError):
        BuildNetwork(ref="lan", name="net", runtime={"bridge_name": "arbitrary"})
    with pytest.raises(ValidationError):
        BuildNetwork(ref="lan", name="net", config={"unknown_setting": True})
    network = BuildNetwork(
        ref="uplink", name="uplink", type="nat_cloud", config={"shared_cloud_id": "private"},
    )
    with pytest.raises(ValueError, match=r"networks\[0\].*shared owner"):
        build_wiring(data, [network], [], {})
