# Copyright (c) 2026 Fahad Yousuf <fahadysf@gmail.com>
# SPDX-License-Identifier: Apache-2.0
"""Agent-side cross-host network lifecycle (#436).

``host_net`` calls run the real privileged helper against an in-memory kernel,
so the argument contract between the two is part of every test.
"""

from __future__ import annotations

import contextlib
import io
import subprocess
from dataclasses import replace
from types import SimpleNamespace

import pytest

import app.services.cluster_network as cn
from app.services import host_net, network_service
from tests import overlay_fake_kernel
from tests.test_nova_ve_net_helper import helper  # noqa: F401  (fixture)

BRIDGE = "noveabcdn1"
DEVICE = "novx100001"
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
        "vni": 100001, "mtu": 1446, "revision": 1, "hosts": HOSTS,
        "service": service, "service_host_id": "a" if service else None,
    }
    values.update(overrides)
    return cn.NetworkIntent(**values)


def nat(**runtime):
    return cn.ManagedService("nat_cloud", NAT_CONFIG, runtime)


def dhcp(**runtime):
    return cn.ManagedService("isolated_dhcp", DHCP_CONFIG, runtime)


@pytest.fixture
def host(helper, monkeypatch, tmp_path):  # noqa: F811
    """One compute host: real ``host_net`` and helper, fake kernel."""
    kernel = overlay_fake_kernel.install(helper, monkeypatch, tmp_path)
    kernel.verbs = []
    monkeypatch.setenv("NOVA_VE_BRIDGE_FINGERPRINT_ROOT", str(tmp_path / "fingerprints"))
    monkeypatch.setenv("NOVA_VE_OVERLAY_STATE_DIR", str(helper.OVERLAY_STATE_DIR))
    monkeypatch.delenv("NOVA_VE_SANDBOX_MODE", raising=False)

    def run(argv, *, input_text=None):
        argv = list(argv)
        if argv[1:2] != ["-n"]:
            return kernel.run(argv)
        kernel.verbs.append(tuple(argv[3:]))
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = helper.main(argv[3:])
        return subprocess.CompletedProcess(argv, code, out.getvalue(), err.getvalue())

    monkeypatch.setattr(host_net, "_run", run)
    monkeypatch.setattr(host_net, "_ip_bin", lambda: "ip")
    monkeypatch.setattr(
        host_net, "is_overlay_bridge",
        lambda name: str(kernel.links.get(name, {}).get("ifalias", "")).startswith("nova-ve-"),
    )
    monkeypatch.setattr(host_net, "host_iface_exists", lambda name: name in kernel.links)
    monkeypatch.setattr(host_net, "underlay_probe", lambda local, peer, mtu, iface: "ok")
    monkeypatch.setattr(host_net, "vxlan_probe", lambda *args: True)
    kernel.received.update({"192.0.2.1": 3, "192.0.2.2": 3, "192.0.2.3": 3})
    monkeypatch.setattr(
        "app.services.network_info_service.dhcp_server_pid",
        lambda bridge: 4321 if bridge in kernel.servers else None,
    )
    monkeypatch.setattr(
        "app.services.network_info_service.dhcp_server_layout", lambda bridge: "current"
    )
    return kernel


def called(host, *verbs):
    return [call for call in host.verbs if call[0] in verbs]


STARTERS = ("bridge-addr-add", "nat-apply", "forward-apply", "dnsmasq-start", "ipv4-forward-enable")


def test_service_owner_with_zero_guests_runs_dhcp_and_nat(host):
    assert cn.participating_host_ids(["c", "b", "b"], "a") == ("a", "b", "c")

    result = cn.reconcile_network(intent(nat(), operation_id="op-1"), "a")

    assert result["ready"], result
    assert result["service"]["state"] == "healthy"
    assert result["service"]["runtime"]["dhcp_pid"] == 4321
    assert result["service"]["runtime"]["advertised_mtu"] == 1446
    assert (result["revision"], result["operation_id"]) == (1, "op-1")
    order = [call[0] for call in host.verbs]
    assert order.index("overlay-fence") < order.index("overlay-ensure") < order.index("dnsmasq-start")
    assert all(call[-2:] == ("--revision", "1") for call in called(host, *STARTERS[:4]))
    assert host.addresses[BRIDGE] == ["10.99.0.1/24"]
    assert host_net.bridge_fingerprint_check(BRIDGE, "lab-a", 1) == "match"


def test_healthy_service_is_not_restarted_until_drift(host):
    first = cn.reconcile_network(intent(nat()), "a")
    applied = nat(**first["service"]["runtime"])
    host.verbs.clear()

    assert cn.reconcile_network(intent(applied), "a")["ready"]
    assert not called(host, *STARTERS, "dnsmasq-stop")

    del host.chains[("ip", "nova_ve", f"nvc_{BRIDGE}")]  # drift
    observed = cn.observe_network(intent(applied), "a")
    assert observed["service"]["state"] == "degraded"
    assert "masquerade" in observed["service"]["issues"][0]
    assert cn.reconcile_network(intent(applied), "a")["ready"]
    assert called(host, "nat-apply")


@pytest.mark.parametrize("service", [nat(), dhcp()], ids=["nat", "dhcp"])
def test_reboot_restores_the_owner_from_the_same_revision(host, service):
    first = cn.reconcile_network(intent(service), "a")
    saved = replace(service, runtime=first["service"]["runtime"])
    # Reboot: the kernel and processes are gone, the fence record is not.
    host.delete_link(DEVICE)
    host.delete_link(BRIDGE)
    host.chains.clear()
    host.servers.clear()
    assert host_net.cluster_claim(BRIDGE)["revision"] == 1

    assert cn.reconcile_network(intent(saved), "a")["ready"]
    assert BRIDGE in host.servers


def test_underlay_fault_restores_local_services_and_reports_it(host):
    host.links["eth0"]["flags"] = []

    result = cn.reconcile_network(intent(nat()), "a")

    assert result["overlay"]["fault"] == "underlay" and not result["ready"]
    assert result["service"]["state"] == "healthy", result
    assert BRIDGE in host.servers and DEVICE not in host.links


@pytest.mark.parametrize("service", [nat(), dhcp()], ids=["nat", "dhcp"])
def test_other_hosts_only_attach_layer_two(host, service):
    host.addresses["eth0"] = ["192.0.2.2/24"]

    result = cn.reconcile_network(intent(service), "b")

    assert result["ready"], result
    assert result["service"] == {"role": "remote", "state": "remote", "issues": [], "runtime": {}}
    assert not called(host, *STARTERS)
    ensure = called(host, "overlay-ensure")[0]
    assert ensure[ensure.index("--service") + 1] == "none"


def test_previously_standalone_non_owner_is_cleaned_and_rogue_state_is_detected(host):
    host.addresses["eth0"] = ["192.0.2.2/24"]
    host.add_bridge(BRIDGE, flags=["UP"])
    host_net.bridge_fingerprint_write(BRIDGE, "lab-a", 1)
    network_service.NetworkService()._ensure_nat_cloud_runtime(
        {"config": dict(NAT_CONFIG)}, BRIDGE
    )
    assert BRIDGE in host.servers

    result = cn.reconcile_network(intent(nat()), "b")

    assert result["service"]["state"] == "remote", result
    assert not host.servers and host.addresses[BRIDGE] == []

    host.servers.add(BRIDGE)
    host.addresses[BRIDGE] = ["10.99.0.1/24"]
    observed = cn.observe_network(intent(nat()), "b")
    assert observed["service"]["state"] == "degraded" and not observed["ready"]
    assert len(observed["service"]["issues"]) == 2


@pytest.mark.parametrize(
    ("kind", "config"), [("nat_cloud", NAT_CONFIG), ("isolated_dhcp", DHCP_CONFIG)]
)
def test_dhcp_toggle_off_and_on(host, kind, config):
    first = cn.reconcile_network(intent(cn.ManagedService(kind, config)), "a")

    off = cn.ManagedService(kind, {**config, "dhcp": False}, first["service"]["runtime"])
    result = cn.reconcile_network(intent(off, revision=2), "a")

    assert not host.servers
    assert result["service"]["runtime"]["dhcp"] is False
    if kind == "nat_cloud":
        assert result["service"]["state"] == "healthy", result  # NAT stays for static guests
        assert host.addresses[BRIDGE] == ["10.99.0.1/24"]
    else:
        assert result["service"]["state"] == "disabled", result
        assert host.addresses[BRIDGE] == []
        host.servers.add(BRIDGE)
        assert cn.observe_network(intent(off, revision=2), "a")["service"]["state"] == "degraded"
        host.servers.clear()

    on = cn.ManagedService(kind, config, result["service"]["runtime"])
    assert cn.reconcile_network(intent(on, revision=3), "a")["ready"]
    assert BRIDGE in host.servers


def test_isolated_dhcp_has_no_router_and_restarts_for_a_new_mtu(host):
    first = cn.reconcile_network(intent(dhcp()), "a")
    assert first["service"]["state"] == "healthy", first
    assert "--no-router" in called(host, "dnsmasq-start")[0]
    assert not called(host, "nat-apply", "forward-apply", "ipv4-forward-enable")

    applied = dhcp(**first["service"]["runtime"])
    host.verbs.clear()
    cn.reconcile_network(intent(applied), "a")
    assert not called(host, "dnsmasq-start", "dnsmasq-stop")

    result = cn.reconcile_network(intent(applied, mtu=1400, revision=2), "a")
    assert called(host, "dnsmasq-start") and result["service"]["state"] == "healthy", result


@pytest.mark.parametrize("release", [False, True])
def test_delayed_reconcile_cannot_undo_a_removal(host, release):
    cn.reconcile_network(intent(nat()), "a")
    assert cn.remove_network(intent(nat(), revision=2), "a", release=release)["removed"]
    host.mutations.clear()

    for stale in (intent(nat()), intent(nat(), revision=2)):
        with pytest.raises(cn.ClusterNetworkError) as refused:
            cn.reconcile_network(stale, "a")
        assert refused.value.reason == "stale_revision"
    assert not host.mutations and not host.servers and BRIDGE not in host.links
    assert (host_net.cluster_claim(BRIDGE) is None) is release


def test_older_membership_cannot_re_add_a_departed_host(host):
    cn.reconcile_network(intent(), "a")
    cn.reconcile_network(intent(hosts=HOSTS[:2], revision=2), "a")

    with pytest.raises(cn.ClusterNetworkError) as refused:
        cn.reconcile_network(intent(), "a")

    assert refused.value.reason == "stale_revision"
    assert host.flood(DEVICE) == ["192.0.2.2"]
    assert "revision 1" in str(cn.observe_network(intent(), "a")["overlay"]["issues"])


def test_non_participant_removal_fences_standalone_paths(host):
    host.add_bridge(BRIDGE)
    host_net.bridge_fingerprint_write(BRIDGE, "lab-a", 1)
    elsewhere = intent(nat(), hosts=HOSTS[1:], service_host_id="b")

    assert cn.remove_network(elsewhere, "a")["removed"]

    with pytest.raises(host_net.HostNetClusterManaged):
        host_net.dnsmasq_start(BRIDGE, "10.99.0.1", "10.99.0.100", "10.99.0.200")
    assert not host.servers


def test_service_failure_degrades_service_but_keeps_forwarding(host):
    host.fail_on = "masquerade"

    result = cn.reconcile_network(intent(nat()), "a")

    assert not result["ready"]
    assert result["overlay"]["state"] == "ready"
    assert result["service"]["state"] == "degraded"
    assert DEVICE in host.links and host.guard(BRIDGE)

    # Teardown after a partial apply leaves nothing behind.
    host.fail_on = None
    assert cn.remove_network(intent(nat(), revision=2), "a")["bridge_removed"]
    assert not host.servers


def test_missing_uplink_is_reported_and_preflight_checks_subnet(host):
    bad = cn.ManagedService("nat_cloud", {**NAT_CONFIG, "egress_interface": "eth7"})
    with pytest.raises(cn.ClusterNetworkError) as missing:
        cn.preflight_service(intent(bad), "a")
    assert missing.value.reason == "uplink_unavailable"
    degraded = cn.reconcile_network(intent(bad), "a")
    assert degraded["service"]["state"] == "degraded"
    assert not any("saddr" in rule for rule in host.guard(BRIDGE, "fwd"))

    host.addresses["eth0"].append("10.99.0.7/16")
    with pytest.raises(cn.ClusterNetworkError) as overlap:
        cn.preflight_service(intent(nat()), "a")
    assert overlap.value.reason == "subnet_overlap"


@pytest.mark.parametrize("probe_state", ["mtu_failure", "unreachable"])
def test_failed_peer_probe_blocks_ready_and_names_the_host(host, monkeypatch, probe_state):
    monkeypatch.setattr(
        host_net, "underlay_probe",
        lambda local, peer, mtu, iface: probe_state if peer == "192.0.2.3" else "ok",
    )

    result = cn.reconcile_network(intent(), "a")

    assert not result["ready"]
    assert {p["host_id"]: p["state"] for p in result["peers"]} == {"b": "ok", "c": probe_state}
    assert not cn.observe_network(intent(), "a", probe=False)["ready"]


def test_ping_alone_does_not_make_a_link_ready(host):
    host.received.pop("192.0.2.3")

    result = cn.reconcile_network(intent(), "a")

    assert not result["ready"]
    assert {p["host_id"]: p["udp"] for p in result["peers"]} == {"b": "ok", "c": "unproven"}
    host.received["192.0.2.3"] = 1
    assert cn.observe_network(intent(), "a")["ready"]


@pytest.mark.parametrize("fingerprint", [None, ("other-lab", 1)])
def test_foreign_bridge_is_never_touched(host, fingerprint):
    host.add_bridge(BRIDGE)
    if fingerprint:
        host_net.bridge_fingerprint_write(BRIDGE, *fingerprint)

    for operation in (cn.reconcile_network, cn.remove_network):
        with pytest.raises(cn.ClusterNetworkError) as refused:
            operation(intent(nat()), "a")
        assert refused.value.reason == "ownership_conflict"
    assert not host.verbs


def test_failed_cleanup_does_not_confirm_removal(host):
    cn.reconcile_network(intent(nat()), "a")
    host.fail_on = "dnsmasq-stop"

    with pytest.raises(cn.ClusterNetworkError) as failed:
        cn.remove_network(intent(nat(), revision=2), "a")

    assert failed.value.reason == "service_cleanup_failed"
    assert DEVICE not in host.links and host.guard(BRIDGE)


def test_standalone_paths_leave_a_cross_host_bridge_alone(host, monkeypatch, tmp_path):
    host.addresses["eth0"] = ["192.0.2.2/24"]
    cn.reconcile_network(intent(nat()), "b")
    network = {
        "id": 1, "name": "wan", "type": "nat_cloud", "config": dict(NAT_CONFIG),
        "runtime": {"bridge_name": BRIDGE},
    }
    data = {"id": "lab-a", "networks": {"1": network}}
    monkeypatch.setattr(
        network_service, "get_settings", lambda: SimpleNamespace(LABS_DIR=tmp_path)
    )
    monkeypatch.setattr(network_service, "lab_lock", lambda *a, **k: contextlib.nullcontext())
    monkeypatch.setattr(
        network_service.LabService, "read_lab_json_static", staticmethod(lambda path: data)
    )
    monkeypatch.setattr(
        network_service.LabService, "write_lab_json_static", staticmethod(lambda *a, **k: None)
    )
    monkeypatch.setattr(
        network_service, "_reconcile_qemu_nic_link_state", lambda lab_id, data: []
    )
    host.verbs.clear()
    host.mutations.clear()

    summary = network_service.NetworkService().ensure_lab_bridges("a.json")

    assert summary["cluster_managed"] == [BRIDGE]
    assert not summary["skipped"] and not host.verbs and not host.mutations

    network_service._ensure_shared_bridge(
        SimpleNamespace(lab_id="lab-a", network_id=1), BRIDGE
    )
    for operation in (
        lambda: host_net.bridge_del(BRIDGE),
        lambda: host_net.nat_apply(BRIDGE, "10.99.0.0/24", "eth0"),
        lambda: host_net.dnsmasq_stop(BRIDGE),
        lambda: host_net.bridge_guard_remove(BRIDGE),
    ):
        with pytest.raises(host_net.HostNetClusterManaged):
            operation()
    assert not host.mutations

    cn.remove_network(intent(nat(), revision=2), "b", release=True)
    assert host_net.cluster_claim(BRIDGE) is None


def test_container_interface_gets_the_guest_mtu(host, monkeypatch):
    cn.reconcile_network(intent(), "a")
    calls = []
    monkeypatch.setattr(host_net, "_invoke_helper", lambda verb, *args: calls.append((verb, *args)))
    monkeypatch.setattr(host_net, "link_state", lambda name: (True, BRIDGE, True))

    host_net.link_set_name_in_netns(42, "nveabcdd1i0p", "eth0")

    assert calls[-1] == ("link-mtu-in-netns", "42", "eth0", "1446")
    calls.clear()
    monkeypatch.setattr(host_net, "link_state", lambda name: (True, "novebeefn2", True))
    host_net.link_set_name_in_netns(42, "nveabcdd1i1p", "eth1")
    assert [call[0] for call in calls] == ["link-set-name-in-netns"]


@pytest.mark.parametrize(
    ("kind", "reason"),
    [("conflict", "ownership_conflict"), ("mtu", "mtu_too_large"),
     ("underlay", "underlay_invalid"), ("stale", "stale_revision"),
     ("service", "service_cleanup_failed"), ("untrusted", "underlay_untrusted"),
     ("failed", "host_network_failed")],
)
def test_helper_diagnostics_become_structured_reasons(monkeypatch, host, kind, reason):
    error = host_net._classify_helper_error(f"overlay {kind}: detail\n", 1)

    def refuse(*args, **kwargs):
        raise error

    monkeypatch.setattr(host_net, "overlay_ensure", refuse)
    with pytest.raises(cn.ClusterNetworkError) as raised:
        cn.reconcile_network(intent(), "a")
    assert raised.value.reason == reason


def test_intent_round_trips_and_rejects_unsafe_input():
    original = intent(nat(), operation_id="op-9")
    assert cn.NetworkIntent.from_dict(original.to_dict()) == original
    same = intent(nat(dhcp_pid=1), hosts=HOSTS[::-1], operation_id="retry")
    assert same.digest() == original.digest()
    assert intent(nat(), mtu=1400).digest() != original.digest()

    missing = original.to_dict()
    del missing["revision"]
    for bad in ({**original.to_dict(), "command": "x"}, missing):
        with pytest.raises(cn.ClusterNetworkError):
            cn.NetworkIntent.from_dict(bad)
    for overrides in (
        {"bridge": "br-eth0"}, {"vni": 0}, {"network_uid": "a b"}, {"hosts": ()},
        {"revision": 0}, {"revision": "2"},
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
    assert cn.effective_mtu([1500, 9000]) == 1446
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

    assert host_net.underlay_probe("192.0.2.1", "192.0.2.2", 1446, "eth0") == expected
    assert calls[0][calls[0].index("-s") + 1] == "1472"
    assert calls[0][calls[0].index("-M") + 1] == "do"
    assert calls[0][calls[0].index("-I") + 1] == "eth0"
    assert "sudo" not in " ".join(calls[0])


def test_vxlan_probe_sends_a_full_size_frame_of_the_segment(monkeypatch):
    monkeypatch.delenv("NOVA_VE_SANDBOX_MODE", raising=False)
    sent = []

    class Socket:
        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def setsockopt(self, *args):
            pass

        def bind(self, address):
            assert address == ("192.0.2.1", 0)

        def sendto(self, payload, address):
            sent.append((payload, address))

    monkeypatch.setattr(host_net.socket, "socket", lambda *args: Socket())

    assert host_net.vxlan_probe("192.0.2.1", "192.0.2.2", 100001, 1446, "eth0")

    payload, address = sent[0]
    assert address == ("192.0.2.2", 4789)
    assert payload[4:7] == (100001).to_bytes(3, "big")
    assert payload[8:14] == bytes.fromhex("0180c2000001")
    assert len(payload) + 20 + 8 == 1500  # outer IPv4 and UDP included


def test_orphan_sweep_keeps_overlay_bridges(monkeypatch, tmp_path):
    instance = tmp_path / "instance_id"
    instance.write_text("host-b")
    monkeypatch.setenv("NOVA_VE_INSTANCE_ID_FILE", str(instance))
    monkeypatch.setenv("NOVA_VE_OVERLAY_STATE_DIR", str(tmp_path))
    monkeypatch.delenv("NOVA_VE_SANDBOX_MODE", raising=False)
    (tmp_path / "novebeefn3.json").write_text('{"state": "left"}')
    monkeypatch.setattr(host_net, "_SYSFS_NET", tmp_path / "net")
    (tmp_path / "net" / BRIDGE).mkdir(parents=True)
    (tmp_path / "net" / BRIDGE / "ifalias").write_text("nova-ve-overlay:lab-a.1\n")
    monkeypatch.setattr(
        host_net, "_list_host_ifaces_prefixed",
        lambda prefix: [BRIDGE, "novedeadn2", "novebeefn3"],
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
    assert cn.remove_network(intent(nat(), revision=2), "a")["removed"]
    assert not host_net.overlay_supported()
