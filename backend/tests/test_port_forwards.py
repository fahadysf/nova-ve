"""Port forward rules in node extras."""

from __future__ import annotations

import pytest

from app.schemas.node import NodeCreate, NodeUpdate


def _create(**fields):
    return NodeCreate(**{"name": "edge", "type": "qemu", "template": "linux", "image": "linux.qcow2", **fields})


def _rule(**fields):
    return {"protocol": "tcp", "host_port": 0, "target_port": 22, **fields}


def test_create_normalizes_rules_and_spells_the_target_address_compressed():
    request = _create(
        extras={
            "port_forwards": [
                _rule(target_port=443, target_ip=" 192.168.1.5 "),
                _rule(protocol="udp", host_port=5353, target_port=53),
            ]
        },
    )

    assert request.extras["port_forwards"] == [
        {
            "id": "", "protocol": "tcp", "host_port": 0, "target_port": 443,
            "interface_index": None, "target_ip": "192.168.1.5", "console_role": None,
        },
        {
            "id": "", "protocol": "udp", "host_port": 5353, "target_port": 53,
            "interface_index": None, "target_ip": "", "console_role": None,
        },
    ]


@pytest.mark.parametrize(
    ("rule", "message"),
    [
        (_rule(target_port=0), "target_port must be between 1 and 65535"),
        (_rule(target_port=70000), "target_port must be between 1 and 65535"),
        (_rule(host_port=80), "host_port must be 0 or between 1024 and 65535"),
        (_rule(host_port=65536), "host_port must be 0 or between 1024 and 65535"),
        (_rule(interface_index=-1), "interface_index must be a non-negative integer"),
        (_rule(target_ip="2001:db8::1"), "target_ip must be an IPv4 address"),
        (_rule(target_ip="999.1.1.1"), "target_ip must be a valid IPv4 address"),
        (_rule(console_role="second", protocol="udp"), "console_role must use protocol 'tcp'"),
        (_rule(target_port=22.5), "must be integers"),
        (_rule(target_port=True), "must be integers"),
    ],
)
def test_create_rejects_a_malformed_rule(rule, message):
    with pytest.raises(ValueError, match=message):
        _create(extras={"port_forwards": [rule]})


def test_create_rejects_two_rules_bound_to_the_same_console():
    rules = [_rule(console_role="primary"), _rule(console_role="primary", target_port=443)]

    with pytest.raises(ValueError, match="Duplicate port_forwards console_role: 'primary'"):
        _create(extras={"port_forwards": rules})


def test_create_rejects_two_rules_on_the_same_host_port_and_protocol():
    rules = [_rule(host_port=22000), _rule(host_port=22000, target_port=443)]

    with pytest.raises(ValueError, match="Duplicate port_forwards host binding: tcp/22000"):
        _create(extras={"port_forwards": rules})


def test_a_rule_bound_to_the_second_console_needs_one():
    rule = _rule(console_role="second", target_port=443)

    with pytest.raises(ValueError, match="requires a configured second_console"):
        _create(extras={"port_forwards": [rule]})
    request = _create(second_console="vnc", extras={"port_forwards": [rule]})
    assert request.extras["port_forwards"][0]["console_role"] == "second"


def test_a_loopback_target_is_refused_outside_docker():
    rule = _rule(target_ip="127.0.0.1")

    with pytest.raises(ValueError, match="cannot be a loopback address"):
        _create(extras={"port_forwards": [rule]})
    request = _create(type="docker", template="alpine", image="nova-ve/alpine-telnet:latest", extras={"port_forwards": [rule]})
    assert request.extras["port_forwards"][0]["target_ip"] == "127.0.0.1"


def test_create_refuses_more_than_32_rules():
    rules = [_rule(target_port=1000 + index) for index in range(33)]

    with pytest.raises(ValueError, match="at most 32 rules per node"):
        _create(extras={"port_forwards": rules})


def test_port_forwards_must_be_a_list():
    with pytest.raises(ValueError, match="extras.port_forwards must be a list."):
        _create(extras={"port_forwards": {"target_port": 22}})


def test_update_checks_the_rules_of_the_new_extras():
    with pytest.raises(ValueError, match="target_port must be between 1 and 65535"):
        NodeUpdate(extras={"port_forwards": [_rule(target_port=0)]})
