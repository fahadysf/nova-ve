# Copyright (c) 2026 Fahad Yousuf <fahadysf@gmail.com>
# SPDX-License-Identifier: Apache-2.0
"""Agent-side cross-host network lifecycle (#436)."""

from __future__ import annotations

import subprocess

import pytest

import app.services.cluster_network as cn
from app.services import host_net

BRIDGE = "noveabcdn1"
NAT_CONFIG = {
    "cidr": "10.99.0.0/24", "gateway": "10.99.0.1", "dhcp": True,
    "dhcp_start": "10.99.0.100", "dhcp_end": "10.99.0.254", "egress_interface": "eth0",
}
DHCP_CONFIG = {
    "cidr": "10.98.0.0/24", "dhcp": True, "dhcp_server": "10.98.0.254",
    "dhcp_start": "10.98.0.128", "dhcp_end": "10.98.0.253",
}
HOSTS = (
    cn.OverlayHost("a", "192.0.2.1", "eth0"),
    cn.OverlayHost("b", "192.0.2.2", "eth0"),
    cn.OverlayHost("c", "192.0.2.3", "eth0"),
)


def intent(service=None, **overrides):
    values = {
        "network_uid": "lab-a.1", "lab_id": "lab-a", "network_id": 1, "bridge": BRIDGE,
        "vni": 100001, "mtu": 1450, "hosts": HOSTS,
        "service": service, "service_host_id": "a" if service else None,
    }
    values.update(overrides)
    return cn.NetworkIntent(**values)


def nat(**runtime):
    return cn.ManagedService("nat_cloud", NAT_CONFIG, runtime)


@pytest.fixture
def host(monkeypatch, tmp_path):
    """Record host operations instead of performing them."""

    class Host:
        calls: list[tuple] = []
        bridge = False
        overlay_bridge = False
        addresses: list[tuple[str, str]] = []
        dhcp_pid: int | None = None
        failing: str | None = None

        def verbs(self):
            return [call[0] for call in self.calls]

    state = Host()
    state.calls = []
    state.addresses = []
    monkeypatch.setenv("NOVA_VE_BRIDGE_FINGERPRINT_ROOT", str(tmp_path))
    monkeypatch.delenv("NOVA_VE_SANDBOX_MODE", raising=False)

    def invoke(verb, *args, input_text=None):
        state.calls.append((verb, *args))
        if verb == state.failing:
            raise host_net.HostNetUnknown(f"{verb} failed", returncode=1)
        out = ""
        if verb in {"overlay-ensure", "overlay-status"}:
            state.bridge = state.overlay_bridge = True
            out = '{"state": "ready", "issues": [], "peers": []}'
        elif verb == "overlay-remove":
            state.bridge = False
            out = '{"vxlan_removed": true, "bridge_removed": true, "bridge_retained_reason": null}'
        elif verb == "bridge-addr-add":
            state.addresses = [(args[0], args[1])]
        elif verb == "list-ipv4-addrs":
            out = "\n".join(f"{n} {c}" for n, c in state.addresses)
        elif verb == "dnsmasq-start":
            state.dhcp_pid, out = 4321, "4321"
        elif verb == "dnsmasq-stop":
            state.dhcp_pid = None
        return subprocess.CompletedProcess([verb], 0, out, "")

    monkeypatch.setattr(host_net, "_invoke_helper", invoke)
    monkeypatch.setattr(host_net, "bridge_exists", lambda name: state.bridge)
    monkeypatch.setattr(host_net, "is_overlay_bridge", lambda name: state.overlay_bridge)
    monkeypatch.setattr(host_net, "host_iface_exists", lambda name: name == "eth0")
    monkeypatch.setattr(host_net, "underlay_probe", lambda local, peer, mtu: "ok")
    monkeypatch.setattr(cn, "dhcp_server_pid", lambda bridge: state.dhcp_pid)
    monkeypatch.setattr(
        "app.services.network_info_service.dhcp_server_pid", lambda bridge: state.dhcp_pid
    )
    monkeypatch.setattr(
        "app.services.network_info_service.dhcp_server_layout", lambda bridge: "current"
    )
    return state


def test_service_owner_with_zero_guests_runs_dhcp_and_nat(host):
    assert cn.participating_host_ids(["c", "b", "b"], "a") == ("a", "b", "c")

    result = cn.reconcile_network(intent(nat()), "a")

    assert result["ready"], result
    assert result["service"]["state"] == "healthy"
    assert result["service"]["runtime"]["dhcp_pid"] == 4321
    assert result["service"]["runtime"]["advertised_mtu"] == 1450
    assert {"nat-apply", "forward-apply", "dnsmasq-start"} <= set(host.verbs())
    assert host.verbs().index("overlay-ensure") < host.verbs().index("dnsmasq-start")
    assert ("bridge-addr-add", BRIDGE, "10.99.0.1/24") in host.calls
    assert host_net.bridge_fingerprint_check(BRIDGE, "lab-a", 1) == "match"


@pytest.mark.parametrize(
    "service", [nat(), cn.ManagedService("isolated_dhcp", DHCP_CONFIG)], ids=["nat", "dhcp"]
)
def test_other_hosts_only_attach_layer_two(host, service):
    result = cn.reconcile_network(intent(service), "b")

    assert result["ready"]
    assert result["service"] == {"role": "remote", "state": "remote", "issues": [], "runtime": {}}
    assert not {"bridge-addr-add", "nat-apply", "forward-apply", "dnsmasq-start",
                "ipv4-forward-enable"} & set(host.verbs())
    ensure = next(call for call in host.calls if call[0] == "overlay-ensure")
    assert ensure[-4:] == ("--peer", "192.0.2.1", "--peer", "192.0.2.3")


def test_isolated_dhcp_has_no_router_and_restarts_only_for_drift_or_new_mtu(host):
    service = cn.ManagedService("isolated_dhcp", DHCP_CONFIG)
    first = cn.reconcile_network(intent(service), "a")
    assert first["service"]["state"] == "healthy", first
    start = next(call for call in host.calls if call[0] == "dnsmasq-start")
    assert start[-1] == "--no-router"
    assert not {"nat-apply", "forward-apply", "ipv4-forward-enable"} & set(host.verbs())

    applied = cn.ManagedService("isolated_dhcp", DHCP_CONFIG, first["service"]["runtime"])
    host.calls.clear()
    cn.reconcile_network(intent(applied), "a")
    assert "dnsmasq-start" not in host.verbs()

    host.calls.clear()
    cn.reconcile_network(intent(applied, mtu=1400), "a")
    assert "dnsmasq-start" in host.verbs()


def test_service_failure_degrades_service_but_keeps_forwarding(host):
    host.failing = "nat-apply"

    result = cn.reconcile_network(intent(nat()), "a")

    assert not result["ready"]
    assert result["overlay"]["state"] == "ready"
    assert result["service"]["state"] == "degraded"
    assert "nat-apply failed" in result["service"]["issues"][0]
    assert "overlay-remove" not in host.verbs()


def test_missing_uplink_is_reported_and_preflight_checks_subnet(host):
    bad = cn.ManagedService("nat_cloud", {**NAT_CONFIG, "egress_interface": "eth7"})
    with pytest.raises(cn.ClusterNetworkError) as missing:
        cn.preflight_service(intent(bad), "a")
    assert missing.value.reason == "uplink_unavailable"

    host.addresses = [("eth1", "10.99.0.7/16")]
    with pytest.raises(cn.ClusterNetworkError) as overlap:
        cn.preflight_service(intent(nat()), "a")
    assert overlap.value.reason == "subnet_overlap"

    host.addresses = [(BRIDGE, "10.99.0.1/24")]
    cn.preflight_service(intent(nat()), "a")


@pytest.mark.parametrize("probe_state", ["mtu_failure", "unreachable"])
def test_failed_peer_probe_blocks_ready_and_names_the_host(host, monkeypatch, probe_state):
    monkeypatch.setattr(
        host_net, "underlay_probe",
        lambda local, peer, mtu: probe_state if peer == "192.0.2.3" else "ok",
    )

    result = cn.reconcile_network(intent(), "b")

    assert not result["ready"]
    assert {p["host_id"]: p["state"] for p in result["peers"]} == {"a": "ok", "c": probe_state}
    assert not cn.observe_network(intent(), "b", probe=False)["ready"]


@pytest.mark.parametrize(
    ("overlay_bridge", "fingerprint"), [(False, None), (True, ("other-lab", 1))]
)
def test_foreign_bridge_is_never_touched(host, overlay_bridge, fingerprint):
    host.bridge, host.overlay_bridge = True, overlay_bridge
    if fingerprint:
        host_net.bridge_fingerprint_write(BRIDGE, *fingerprint)

    for operation in (cn.reconcile_network, cn.remove_network):
        with pytest.raises(cn.ClusterNetworkError) as refused:
            operation(intent(nat()), "a")
        assert refused.value.reason == "ownership_conflict"
    assert not host.calls


def test_remove_cleans_services_before_devices(host):
    cn.reconcile_network(intent(nat()), "a")
    host.calls.clear()

    result = cn.remove_network(intent(nat(egress_interface="eth0")), "a")

    assert result["removed"] and result["bridge_removed"]
    assert host.verbs() == [
        "dnsmasq-stop", "forward-remove", "nat-remove", "bridge-addr-del", "overlay-remove",
    ]
    assert host_net.bridge_fingerprint_check(BRIDGE, "lab-a", 1) == "absent"


def test_failed_cleanup_does_not_confirm_removal(host):
    cn.reconcile_network(intent(nat()), "a")
    host.failing = "nat-remove"

    with pytest.raises(cn.ClusterNetworkError) as failed:
        cn.remove_network(intent(nat()), "a")

    assert failed.value.reason == "host_network_failed"
    assert "overlay-remove" not in host.verbs()


@pytest.mark.parametrize(
    ("kind", "reason"),
    [("conflict", "ownership_conflict"), ("mtu", "mtu_too_large"),
     ("underlay", "underlay_invalid"), ("failed", "host_network_failed")],
)
def test_helper_diagnostics_become_structured_reasons(monkeypatch, host, kind, reason):
    error = host_net._classify_helper_error(f"overlay {kind}: detail\n", 1)

    def refuse(*args):
        raise error

    monkeypatch.setattr(host_net, "overlay_ensure", refuse)
    with pytest.raises(cn.ClusterNetworkError) as raised:
        cn.reconcile_network(intent(), "a")
    assert raised.value.reason == reason


def test_intent_round_trips_and_rejects_unsafe_input():
    original = intent(nat())
    assert cn.NetworkIntent.from_dict(original.to_dict()) == original

    with pytest.raises(cn.ClusterNetworkError):
        cn.NetworkIntent.from_dict({**original.to_dict(), "command": "x"})
    for overrides in (
        {"bridge": "br-eth0"}, {"vni": 0}, {"network_uid": "a b"}, {"hosts": ()},
        {"hosts": (HOSTS[0], HOSTS[0])},
        {"service": nat(), "service_host_id": "z"},
        {"service": nat(), "service_host_id": None},
    ):
        with pytest.raises(cn.ClusterNetworkError):
            intent(**overrides)
    with pytest.raises(cn.ClusterNetworkError):
        cn.OverlayHost("a", "192.0.2.1", "novx5")
    with pytest.raises(cn.ClusterNetworkError):
        cn.ManagedService("nat_cloud", {"cidr": "10.0.0.0/24"})


def test_mtu_and_vni_helpers():
    assert cn.effective_mtu([1500, 9000]) == 1450
    assert cn.effective_mtu([9000, 9000]) == 1500
    with pytest.raises(cn.ClusterNetworkError):
        cn.effective_mtu([600])
    first = cn.allocate_vni("lab-a.1", [])
    assert first == cn.allocate_vni("lab-a.1", [])
    assert cn.VNI_MIN <= first <= cn.VNI_MAX
    assert cn.allocate_vni("lab-a.1", [first]) != first


@pytest.mark.parametrize(
    ("results", "expected"),
    [([0], "ok"), ([1, 0], "mtu_failure"), ([1, 1], "unreachable")],
)
def test_underlay_probe_uses_full_size_unfragmented_packets(monkeypatch, results, expected):
    monkeypatch.delenv("NOVA_VE_SANDBOX_MODE", raising=False)
    calls = []

    def run(argv):
        calls.append(argv)
        return subprocess.CompletedProcess(argv, results[len(calls) - 1], "", "")

    monkeypatch.setattr(host_net, "_run", run)

    assert host_net.underlay_probe("192.0.2.1", "192.0.2.2", 1450) == expected
    assert calls[0][calls[0].index("-s") + 1] == "1472"
    assert calls[0][calls[0].index("-M") + 1] == "do"
    assert "sudo" not in " ".join(calls[0])


def test_orphan_sweep_keeps_overlay_bridges(monkeypatch, tmp_path):
    instance = tmp_path / "instance_id"
    instance.write_text("host-b")
    monkeypatch.setenv("NOVA_VE_INSTANCE_ID_FILE", str(instance))
    monkeypatch.setattr(host_net, "_SYSFS_NET", tmp_path / "net")
    (tmp_path / "net" / BRIDGE).mkdir(parents=True)
    (tmp_path / "net" / BRIDGE / "ifalias").write_text("nova-ve-overlay:lab-a.1\n")
    monkeypatch.setattr(
        host_net, "_list_host_ifaces_prefixed", lambda prefix: [BRIDGE, "novedeadn2"]
    )
    removed = []
    monkeypatch.setattr(host_net, "try_bridge_del", removed.append)

    assert host_net.sweep_orphan_bridges(set()) == ["novedeadn2"]
    assert removed == ["novedeadn2"]


def test_sandbox_mode_performs_no_host_operation(monkeypatch, tmp_path):
    monkeypatch.setenv("NOVA_VE_SANDBOX_MODE", "1")
    monkeypatch.setenv("NOVA_VE_BRIDGE_FINGERPRINT_ROOT", str(tmp_path))
    monkeypatch.setattr(host_net, "_run", lambda *a, **k: pytest.fail("spawned a process"))

    result = cn.reconcile_network(intent(nat()), "a")

    assert result["overlay"]["state"] == "sandbox"
    assert cn.remove_network(intent(nat()), "a")["removed"]
    assert not host_net.overlay_supported()
