# Copyright (c) 2026 Fahad Yousuf <fahadysf@gmail.com>
# SPDX-License-Identifier: Apache-2.0
"""Overlay verbs of the privileged helper (#436), against an in-memory kernel."""

from __future__ import annotations

import json
import subprocess

import pytest

from tests import overlay_fake_kernel
from tests.test_nova_ve_net_helper import helper  # noqa: F401  (fixture)

BRIDGE = "noveabcdn1"
DEVICE = "novx100001"
VNI = "100001"
OWNER = "lab-a.1"
TAG = f"nova-ve-overlay:{OWNER}"
GUARD = "nova_ve_overlay_guard"


@pytest.fixture
def kernel(helper, monkeypatch, tmp_path):  # noqa: F811
    return overlay_fake_kernel.install(helper, monkeypatch, tmp_path)


def _args(verb, *peers, bridge=BRIDGE, vni=VNI, owner=OWNER, mtu="1446",
          underlay="eth0", local="192.0.2.1", revision=1, service="none", extra=()):
    argv = [verb, bridge, vni, owner, mtu, underlay, local]
    for peer in peers:
        argv += ["--peer", peer]
    return argv + ["--revision", str(revision), "--service", service, *extra]


def _fence(revision=1, state="active", service="none", *, owner=OWNER, vni=VNI,
           bridge=BRIDGE, digest=""):
    return [
        "overlay-fence", bridge, vni, owner, "--revision", str(revision), "--state", state,
        "--service", service, "--mtu", "1446", "--digest", digest,
    ]


def _remove(revision, *, delete=True, owner=OWNER):
    return ["overlay-remove", BRIDGE, VNI, owner, "--revision", str(revision),
            *(["--delete-bridge"] if delete else [])]


def _ensure(helper, *peers, revision=1, service="none", **kwargs):  # noqa: F811
    assert helper.main(_fence(revision, service=service)) == 0
    return helper.main(_args("overlay-ensure", *peers, revision=revision, service=service, **kwargs))


def _status(capsys):
    return json.loads(capsys.readouterr().out.strip().splitlines()[-1])


def _dnsmasq(revision=None, *, router=False):
    argv = ["dnsmasq-start", BRIDGE, "10.0.0.1", "10.0.0.10", "10.0.0.20"]
    if not router:
        argv.append("--no-router")
    return argv + (["--revision", str(revision)] if revision else [])


# -- convergence ---------------------------------------------------------------


def test_ensure_creates_isolated_owned_overlay_and_is_idempotent(helper, kernel, capsys):  # noqa: F811
    assert _ensure(helper, "192.0.2.2", "192.0.2.3") == 0
    status = _status(capsys)

    assert status["state"] == "ready", status
    assert kernel.links[BRIDGE]["ifalias"] == kernel.links[DEVICE]["ifalias"] == TAG
    assert kernel.links[BRIDGE]["mtu"] == kernel.links[DEVICE]["mtu"] == 1446
    assert kernel.links[DEVICE]["master"] == BRIDGE
    assert kernel.flood(DEVICE) == ["192.0.2.2", "192.0.2.3"]
    # Nothing from guests reaches the host: IPv4, IPv6, ARP or routed.
    assert kernel.guard(BRIDGE) == [f'iifname "{BRIDGE}" drop']
    assert f'iifname "{BRIDGE}" drop' in kernel.guard(BRIDGE, "fwd")
    assert f'oifname "{BRIDGE}" drop' in kernel.guard(BRIDGE, "fwd")
    assert kernel.sysctl(BRIDGE) == ("8", "1")
    assert kernel.sysctl(DEVICE)[1] == "1"

    kernel.mutations.clear()
    assert helper.main(_args("overlay-ensure", "192.0.2.2", "192.0.2.3")) == 0
    assert not [m for m in kernel.mutations if m[2:3] in (["add"], ["del"], ["append"])]


def test_guard_is_in_place_before_the_tunnel_comes_up(helper, kernel):  # noqa: F811
    assert _ensure(helper, "192.0.2.2") == 0

    steps = [" ".join(m) for m in kernel.mutations]
    assert steps.index("nft -f -") < steps.index(f"ip link set {DEVICE} up")


@pytest.mark.parametrize("service", ["dhcp", "nat"])
def test_service_owner_guard_opens_only_what_the_service_needs(helper, kernel, service):  # noqa: F811
    extra = ["--address", "10.0.0.1/24"]
    if service == "nat":
        extra += ["--gateway", "10.0.0.1", "--cidr", "10.0.0.0/24", "--egress", "eth0"]

    assert _ensure(helper, "192.0.2.2", service=service, extra=extra) == 0

    inbound, forward = kernel.guard(BRIDGE), kernel.guard(BRIDGE, "fwd")
    assert any("udp dport 67 accept" in rule for rule in inbound)
    assert inbound[-1] == f'iifname "{BRIDGE}" drop'
    assert any("echo-request" in rule for rule in inbound) is (service == "nat")
    assert any('oifname "eth0" ip saddr 10.0.0.0/24 accept' in r for r in forward) is (
        service == "nat"
    )
    assert kernel.sysctl(BRIDGE) == ("1", "1")


def test_source_filter_accepts_only_current_peers_and_keeps_counters(helper, kernel, capsys):  # noqa: F811
    chain = ("inet", GUARD, "vx100001")
    assert _ensure(helper, "192.0.2.2", "192.0.2.3") == 0
    rules = kernel.chains[chain]

    assert [r for r in rules if "accept" in r] == [
        f'iifname "eth0" ip saddr {peer} ip daddr 192.0.2.1 udp dport 4789 @th,96,24 100001 '
        f'counter accept comment "nova-ve peer {peer}"'
        for peer in ("192.0.2.2", "192.0.2.3")
    ]
    assert rules[-1].startswith("udp dport 4789 @th,96,24 100001 drop")

    kernel.received["192.0.2.2"] = 7
    kernel.chains[chain].append("marker")
    assert _ensure(helper, "192.0.2.2", "192.0.2.3") == 0
    assert "marker" in kernel.chains[chain]  # unchanged membership: not rewritten
    capsys.readouterr()
    assert helper.main(_args("overlay-status", "192.0.2.2", "192.0.2.3")) == 0
    assert _status(capsys)["received"] == {"192.0.2.2": 7, "192.0.2.3": 0}

    assert _ensure(helper, "192.0.2.3", revision=2) == 0
    assert not any("192.0.2.2" in rule for rule in kernel.chains[chain])


def test_ensure_reconciles_membership_and_stale_learned_entries(helper, kernel):  # noqa: F811
    assert _ensure(helper, "192.0.2.2", "192.0.2.3") == 0
    kernel.fdb[DEVICE] += [("02:00:00:00:00:02", "192.0.2.2"), ("02:00:00:00:00:03", "192.0.2.3")]
    kernel.mutations.clear()

    assert _ensure(helper, "192.0.2.2", "192.0.2.4", revision=2) == 0

    assert kernel.flood(DEVICE) == ["192.0.2.2", "192.0.2.4"]
    assert ("02:00:00:00:00:02", "192.0.2.2") in kernel.fdb[DEVICE]
    assert ("02:00:00:00:00:03", "192.0.2.3") not in kernel.fdb[DEVICE]
    assert not [m for m in kernel.mutations if m[1:3] == ["link", "del"]]


# -- revisions, tombstones and service gates -----------------------------------


def test_older_and_reused_revisions_are_refused_without_changes(helper, kernel, capsys):  # noqa: F811
    assert helper.main(_fence(5, digest="aa")) == 0
    assert helper.main(_args("overlay-ensure", "192.0.2.2", revision=5)) == 0
    assert helper.main(_fence(5, digest="aa")) == 0  # a retry
    kernel.mutations.clear()

    for refused in (
        _fence(4), _fence(4, "left"), _fence(5, digest="bb"),
        _args("overlay-ensure", "192.0.2.9", revision=4), _remove(4),
        _remove(5),  # the fence still says active
    ):
        assert helper.main(refused) == 1, refused
        assert "overlay stale:" in capsys.readouterr().err
    assert not kernel.mutations
    assert kernel.flood(DEVICE) == ["192.0.2.2"]


@pytest.mark.parametrize("state", ["left", "released"])
def test_tombstone_survives_removal_and_beats_delayed_reconcile(helper, kernel, state):  # noqa: F811
    assert _ensure(helper, "192.0.2.2", revision=3) == 0
    assert helper.main(_fence(4, state)) == 0
    assert helper.main(_remove(4)) == 0
    assert BRIDGE not in kernel.links and DEVICE not in kernel.links
    kernel.mutations.clear()

    for delayed in (
        _fence(3), _fence(4), _args("overlay-ensure", "192.0.2.2", revision=3),
    ):
        assert helper.main(delayed) == 1, delayed
    assert not kernel.mutations

    assert _ensure(helper, "192.0.2.2", revision=5) == 0


def test_fence_refuses_another_owner_and_a_claimed_vni(helper, kernel, capsys):  # noqa: F811
    assert helper.main(_fence()) == 0

    assert helper.main(_fence(9, owner="other.1")) == 1
    assert helper.main(_fence(1, bridge="noveabcdn2", owner="lab-a.2")) == 1
    assert "overlay conflict" in capsys.readouterr().err
    assert helper.main(_fence(2, "released")) == 0
    assert helper.main(_fence(1, owner="other.1")) == 0


def test_malformed_fence_record_fails_closed(helper, kernel):  # noqa: F811
    kernel.add_bridge(BRIDGE)
    assert helper.main(_fence(service="dhcp")) == 0
    (helper.OVERLAY_STATE_DIR / f"{BRIDGE}.json").write_text("{")

    assert helper.main(_dnsmasq(1)) == 1
    assert helper.main(["bridge-del", BRIDGE]) == 1
    assert not kernel.mutations


@pytest.mark.parametrize(
    ("state", "service", "revision"),
    [
        ("active", "none", 7),     # a non-owner, even with the current revision
        ("active", "dhcp", None),  # standalone caller on the service host
        ("active", "dhcp", 6),     # stale retry
        ("left", "none", 7),
        ("released", "none", 7),   # delayed call after release
    ],
)
def test_service_verbs_cannot_start_stale_or_foreign_services(
    helper, kernel, state, service, revision  # noqa: F811
):
    kernel.add_bridge(BRIDGE)
    assert helper.main(_fence(7, state, service)) == 0
    suffix = ["--revision", str(revision)] if revision else []

    for argv in (
        _dnsmasq(revision), _dnsmasq(revision, router=True),
        ["bridge-addr-add", BRIDGE, "10.0.0.1/24", *suffix],
        ["nat-apply", BRIDGE, "10.0.0.0/24", "eth0", *suffix],
        ["forward-apply", BRIDGE, "10.0.0.0/24", "eth0", *suffix],
    ):
        assert helper.main(argv) == 1, argv
    assert not kernel.mutations and not kernel.servers


def test_service_verbs_run_for_the_current_owner_and_standalone_bridges(helper, kernel):  # noqa: F811
    kernel.add_bridge(BRIDGE)
    assert helper.main(_dnsmasq()) == 0  # never fenced: unchanged behaviour

    assert helper.main(_fence(2, service="dhcp")) == 0
    assert helper.main(_dnsmasq(2)) == 0
    assert helper.main(_dnsmasq(2, router=True)) == 1  # isolated never offers a router
    assert helper.main(["bridge-del", BRIDGE]) == 1

    assert helper.main(_fence(3, "released")) == 0
    assert helper.main(_dnsmasq()) == 0
    assert helper.main(["bridge-del", BRIDGE]) == 0


def test_standalone_guard_removal_keeps_arp_closed_on_a_claimed_bridge(helper, kernel):  # noqa: F811
    assert _ensure(helper) == 0

    assert helper.main(["bridge-guard-remove", BRIDGE]) == 0

    assert kernel.sysctl(BRIDGE)[0] == "8"
    assert kernel.guard(BRIDGE)


# -- stale services ------------------------------------------------------------


def _standalone_nat(helper, kernel):  # noqa: F811
    kernel.add_bridge(BRIDGE, flags=["UP"])
    for argv in (
        ["bridge-addr-add", BRIDGE, "10.0.0.1/24"],
        ["bridge-addr-add", BRIDGE, "10.0.0.2/24"],
        ["nat-apply", BRIDGE, "10.0.0.0/24", "eth0"],
        ["forward-apply", BRIDGE, "10.0.0.0/24", "eth0"],
        _dnsmasq(router=True),
        ["bridge-guard-apply", BRIDGE],
    ):
        assert helper.main(argv) == 0, argv
    kernel.mutations.clear()


def test_non_owner_removes_every_stale_service_before_joining(helper, kernel, capsys):  # noqa: F811
    _standalone_nat(helper, kernel)
    capsys.readouterr()

    assert _ensure(helper, "192.0.2.2") == 0
    status = _status(capsys)

    assert status["host"] == {
        "addresses": [], "group_fwd_mask": 0xFFF8, "dhcp": False, "dhcp_mtu": None,
        "nat": None, "forward": [], "ip_forward": False,
    }
    assert ("inet", "nova_ve_bridge_guard", f"in_{BRIDGE}") not in kernel.chains
    joined = kernel.mutations.index(["ip", "link", "set", DEVICE, "up"])
    cleared = [i for i, m in enumerate(kernel.mutations) if m[1:3] == ["addr", "del"]]
    assert cleared and max(cleared) < joined


@pytest.mark.parametrize("failure", ["dnsmasq-stop", "addr del"])
def test_failed_cleanup_never_leaves_the_host_on_the_segment(helper, kernel, failure, capsys):  # noqa: F811
    assert _ensure(helper, "192.0.2.2") == 0
    kernel.addresses[BRIDGE] = ["10.0.0.1/24"]
    kernel.servers.add(BRIDGE)
    kernel.fail_on = failure

    assert _ensure(helper, "192.0.2.2", revision=2) == 1

    assert "overlay service:" in capsys.readouterr().err
    assert DEVICE not in kernel.links
    assert kernel.guard(BRIDGE) == [f'iifname "{BRIDGE}" drop']


def test_owner_keeps_only_the_desired_address(helper, kernel):  # noqa: F811
    kernel.add_bridge(BRIDGE, alias=TAG)
    kernel.addresses[BRIDGE] = ["10.0.0.9/24", "10.0.1.1/24"]

    assert _ensure(helper, service="dhcp", extra=["--address", "10.0.1.1/24"]) == 0

    assert kernel.addresses[BRIDGE] == ["10.0.1.1/24"]


# -- removal -------------------------------------------------------------------


def test_remove_clears_addresses_unknown_to_the_caller_before_unguarding(helper, kernel, capsys):  # noqa: F811
    assert _ensure(helper, service="dhcp", extra=["--address", "10.0.0.1/24"]) == 0
    # An applied address the saved settings no longer name.
    kernel.addresses[BRIDGE] = ["10.7.0.7/24"]
    kernel.servers.add(BRIDGE)
    kernel.add_link("nveabcdd1i0", master=BRIDGE)
    assert helper.main(_fence(2, "left")) == 0
    capsys.readouterr()

    assert helper.main(_remove(2)) == 0

    assert _status(capsys) == {
        "vxlan_removed": True, "bridge_removed": False, "bridge_restored": False,
        "bridge_retained_reason": "ports_attached",
    }
    assert kernel.addresses[BRIDGE] == [] and not kernel.servers
    # Still a cross-host leftover: stays isolated and tagged.
    assert kernel.guard(BRIDGE) == [f'iifname "{BRIDGE}" drop']
    assert kernel.links[BRIDGE]["ifalias"] == TAG

    del kernel.links["nveabcdd1i0"]["master"]
    assert helper.main(_remove(2)) == 0
    assert helper.main(_remove(2)) == 0
    assert BRIDGE not in kernel.links and kernel.guard(BRIDGE) is None


def test_failed_remove_leaves_the_segment_but_keeps_the_guard(helper, kernel):  # noqa: F811
    assert _ensure(helper, service="dhcp", extra=["--address", "10.0.0.1/24"]) == 0
    kernel.addresses[BRIDGE] = ["10.0.0.1/24"]
    kernel.fail_on = "addr del"
    assert helper.main(_fence(2, "left")) == 0

    assert helper.main(_remove(2)) == 1

    assert DEVICE not in kernel.links and BRIDGE in kernel.links
    assert kernel.guard(BRIDGE)


@pytest.mark.parametrize("delete", [True, False])
def test_release_restores_a_retained_bridge_for_standalone_use(helper, kernel, delete, capsys):  # noqa: F811
    assert _ensure(helper, "192.0.2.2") == 0
    kernel.add_link("nveabcdd1i0", master=BRIDGE)
    assert helper.main(_fence(2, "released")) == 0
    capsys.readouterr()

    assert helper.main(_remove(2, delete=delete)) == 0

    assert _status(capsys)["bridge_restored"] is True
    assert "ifalias" not in kernel.links[BRIDGE]
    assert kernel.links[BRIDGE]["mtu"] == 1500
    assert kernel.sysctl(BRIDGE) == ("0", "0")
    assert not [key for key in kernel.chains if key[1] == GUARD]
    assert helper._overlay_mtu_option(BRIDGE) == []
    assert helper.main(["bridge-del", BRIDGE]) == 0


def test_remove_refuses_foreign_devices_and_keeps_an_unowned_bridge(helper, kernel, capsys):  # noqa: F811
    kernel.add_vxlan(DEVICE, 100001, alias="nova-ve-overlay:other.1")
    assert helper.main(_fence(1, "left")) == 0
    assert helper.main(_remove(1)) == 1
    assert not kernel.mutations

    kernel.delete_link(DEVICE)
    kernel.add_bridge(BRIDGE)
    capsys.readouterr()
    assert helper.main(_remove(1)) == 0
    assert _status(capsys)["bridge_retained_reason"] == "not_owned"
    assert BRIDGE in kernel.links


# -- failures and standalone safety --------------------------------------------


@pytest.mark.parametrize(
    "setup",
    [
        lambda k: k.add_bridge(BRIDGE, alias="nova-ve-overlay:other.1"),
        lambda k: k.add_vxlan(DEVICE, 100001, alias="nova-ve-overlay:other.1"),
        lambda k: k.add_vxlan(DEVICE, 100002, alias=TAG),
        lambda k: k.add_vxlan("vxlan-foreign", 100001),
        lambda k: k.add_vxlan(DEVICE, 100001, alias=TAG, master="noveabcdn2"),
        lambda k: (k.add_bridge(BRIDGE), k.add_vxlan("novx100009", 100009, master=BRIDGE)),
        lambda k: k.add_vxlan(DEVICE, 100001, local="192.0.2.99"),
    ],
    ids=["bridge-owner", "device-owner", "device-vni", "vni-in-use", "other-bridge",
         "second-vni", "unowned-different-device"],
)
def test_ensure_refuses_collisions_without_changing_anything(helper, kernel, setup, capsys):  # noqa: F811
    setup(kernel)

    assert _ensure(helper, "192.0.2.2") == 1

    assert "overlay conflict:" in capsys.readouterr().err
    assert not kernel.mutations


def test_ensure_adopts_interrupted_create_and_replaces_stale_underlay(helper, kernel):  # noqa: F811
    kernel.add_vxlan(DEVICE, 100001)  # created, never tagged
    assert _ensure(helper) == 0
    assert kernel.links[DEVICE]["ifalias"] == TAG

    kernel.addresses["eth0"] = ["192.0.2.9/24"]
    assert _ensure(helper, revision=2, local="192.0.2.9") == 0
    assert kernel.links[DEVICE]["linkinfo"]["info_data"]["local"] == "192.0.2.9"


def test_failed_tunnel_replacement_restores_the_working_one(helper, kernel):  # noqa: F811
    assert _ensure(helper, "192.0.2.2") == 0
    kernel.addresses["eth0"] = ["192.0.2.1/24", "192.0.2.9/24"]
    kernel.fail_on = "local 192.0.2.9"

    assert _ensure(helper, "192.0.2.2", revision=2, local="192.0.2.9") == 1

    device = kernel.links[DEVICE]
    assert device["linkinfo"]["info_data"]["local"] == "192.0.2.1"
    assert device["master"] == BRIDGE and "UP" in device["flags"]


@pytest.mark.parametrize("failure", ["fdb append", "type vxlan", f"set {DEVICE} up"])
def test_failed_conversion_leaves_the_standalone_bridge_as_found(helper, kernel, failure, capsys):  # noqa: F811
    kernel.add_bridge(BRIDGE, mtu=1500)
    kernel.fail_on = failure

    assert _ensure(helper, "192.0.2.2") == 1

    assert "overlay failed:" in capsys.readouterr().err
    assert DEVICE not in kernel.links
    assert "ifalias" not in kernel.links[BRIDGE] and kernel.links[BRIDGE]["mtu"] == 1500
    assert kernel.sysctl(BRIDGE) == ("0", "0")
    assert kernel.guard(BRIDGE) is None


@pytest.mark.parametrize(
    ("break_underlay", "fault"),
    [
        (lambda k: k.links["eth0"].update(mtu=1400), "mtu"),
        (lambda k: k.links["eth0"].update(flags=[]), "underlay"),
        (lambda k: k.addresses.update(eth0=[]), "underlay"),
        (lambda k: k.links.pop("eth0"), "underlay"),
    ],
    ids=["mtu", "down", "address", "missing"],
)
def test_underlay_fault_still_recovers_local_state(helper, kernel, break_underlay, fault, capsys):  # noqa: F811
    # After a reboot: nothing exists, the underlay is faulty.
    break_underlay(kernel)
    assert _ensure(helper, "192.0.2.2", service="dhcp",
                   extra=["--address", "10.0.0.1/24"]) == 0
    status = _status(capsys)
    assert status["fault"] == fault and status["state"] != "ready"
    assert "UP" in kernel.links[BRIDGE]["flags"] and kernel.guard(BRIDGE)
    assert DEVICE not in kernel.links
    assert helper.main(["bridge-addr-add", BRIDGE, "10.0.0.1/24", "--revision", "1"]) == 0


def test_underlay_fault_downs_the_tunnel_and_still_removes_departed_peers(helper, kernel):  # noqa: F811
    assert _ensure(helper, "192.0.2.2", "192.0.2.3") == 0
    kernel.links["eth0"]["mtu"] = 1400

    assert _ensure(helper, "192.0.2.2", revision=2) == 0

    assert kernel.flood(DEVICE) == ["192.0.2.2"]
    assert "UP" not in kernel.links[DEVICE]["flags"]
    assert not any("192.0.2.3" in r for r in kernel.chains[("inet", GUARD, "vx100001")])


def test_underlay_must_leave_room_for_a_guest_vlan_tag(helper, kernel, capsys):  # noqa: F811
    argv = _fence()
    argv[argv.index("--mtu") + 1] = "1450"
    assert helper.main(argv) == 0
    capsys.readouterr()

    assert helper.main(_args("overlay-ensure", mtu="1450")) == 0

    assert _status(capsys)["fault"] == "mtu"


@pytest.mark.parametrize(
    ("policy", "allowed"),
    [
        ({"underlays": ["eth0"], "peers": ["192.0.2.0/24"]}, True),
        ({"underlays": ["eth1"], "peers": ["192.0.2.0/24"]}, False),
        ({"underlays": ["eth0"], "peers": ["192.0.2.1/32"]}, False),
        ({"underlays": ["eth0"]}, False),
    ],
)
def test_root_trust_policy_limits_underlay_and_peers(helper, kernel, policy, allowed, capsys):  # noqa: F811
    helper.OVERLAY_TRUST_PATH.write_text(json.dumps(policy))
    helper.OVERLAY_TRUST_PATH.chmod(0o644)

    assert _ensure(helper, "192.0.2.2") == (0 if allowed else 1)

    if not allowed:
        assert "overlay untrusted:" in capsys.readouterr().err
        assert not kernel.mutations


def test_status_reports_drift_without_mutating(helper, kernel, capsys):  # noqa: F811
    assert helper.main(_args("overlay-status", "192.0.2.2")) == 0
    assert _status(capsys)["state"] == "absent"
    assert not kernel.mutations

    _ensure(helper, "192.0.2.2")
    capsys.readouterr()
    kernel.fdb[DEVICE].clear()
    kernel.links["eth0"]["mtu"] = 1400
    kernel.chains.clear()
    (helper.IPV6_CONF_ROOT / BRIDGE / "disable_ipv6").write_text("0\n")
    kernel.mutations.clear()

    assert helper.main(_args("overlay-status", "192.0.2.2")) == 0
    status = _status(capsys)
    assert status["state"] == "degraded"
    for expected in ("underlay MTU 1400", "peer forwarding", "isolation rules", "IPv6",
                     "source filter"):
        assert any(expected in issue for issue in status["issues"]), expected
    assert not kernel.mutations


@pytest.mark.parametrize(
    "argv",
    [
        _args("overlay-ensure", bridge="br-eth0"),
        _args("overlay-ensure", bridge="noveabcdmg"),
        _args("overlay-ensure", vni="0"),
        _args("overlay-ensure", vni="16777216"),
        _args("overlay-ensure", owner="a;reboot"),
        _args("overlay-ensure", owner="x" * 65),
        _args("overlay-ensure", mtu="9001"),
        _args("overlay-ensure", underlay="lo"),
        _args("overlay-ensure", underlay="novx5"),
        _args("overlay-ensure", underlay="noveabcdn1"),
        _args("overlay-ensure", local="127.0.0.1"),
        _args("overlay-ensure", "224.0.0.1"),
        _args("overlay-ensure", "255.255.255.255"),
        _args("overlay-ensure", "192.0.2.1"),
        _args("overlay-ensure", "peer.example"),
        _args("overlay-ensure", *[f"198.51.100.{n}" for n in range(1, 66)]),
        _args("overlay-ensure", revision=0),
        _args("overlay-ensure", extra=["--egress", 'x";drop']),
        _args("overlay-ensure", extra=["--gateway", "10.0.0.1;"]),
        _fence(digest="not-hex"),
        _fence(bridge="br-eth0"),
        ["overlay-remove", "br-eth0", VNI, OWNER, "--revision", "1"],
    ],
)
def test_overlay_arguments_are_validated_before_any_command(helper, kernel, argv):  # noqa: F811
    assert helper.main(argv) == 2
    assert not kernel.mutations


def test_alias_is_cleared_through_sysfs(helper, monkeypatch, tmp_path):  # noqa: F811
    monkeypatch.setattr(helper, "SYSFS_NET_ROOT", tmp_path)
    (tmp_path / BRIDGE).mkdir()

    helper._clear_alias(BRIDGE)

    assert (tmp_path / BRIDGE / "ifalias").read_text() == "\n"


def test_dnsmasq_start_and_stop_take_turns(helper):  # noqa: F811
    helper.DNSMASQ_ROOT.mkdir(parents=True)
    with helper._dnsmasq_turn():
        probe = helper.os.open(helper.DNSMASQ_ROOT / ".lock", helper.os.O_RDWR)
        try:
            with pytest.raises(BlockingIOError):
                helper.fcntl.flock(probe, helper.fcntl.LOCK_EX | helper.fcntl.LOCK_NB)
        finally:
            helper.os.close(probe)


@pytest.mark.parametrize(
    ("alias", "mtu", "expected"),
    [(TAG, "1446", True), (TAG, "1500", False), ("", "1446", False), (None, None, False)],
)
def test_dhcp_advertises_mtu_only_on_reduced_overlay_bridges(
    helper, monkeypatch, tmp_path, alias, mtu, expected  # noqa: F811
):
    monkeypatch.setattr(helper, "SYSFS_NET_ROOT", tmp_path / "net")
    if alias is not None:
        entry = tmp_path / "net" / BRIDGE
        entry.mkdir(parents=True)
        (entry / "ifalias").write_text(f"{alias}\n")
        (entry / "mtu").write_text(f"{mtu}\n")

    assert helper._overlay_mtu_option(BRIDGE) == ([f"dhcp-option=26,{mtu}"] if expected else [])


def test_overlay_version_is_read_only(helper, kernel, capsys):  # noqa: F811
    assert helper.main(["overlay-version"]) == 0
    assert capsys.readouterr().out == "vxlan-v2\n"
    assert not kernel.mutations


def test_query_tolerates_ubuntu_fan_map_text_in_vxlan_json(helper, monkeypatch):  # noqa: F811
    raw = '[{"ifname":"novx5","linkinfo":{"info_data":{"id":5fan-map ,"port":4789}}}]'
    monkeypatch.setattr(
        helper, "_run_capture", lambda argv: subprocess.CompletedProcess(argv, 0, raw, "")
    )

    assert helper._link_show("novx5")["linkinfo"]["info_data"] == {"id": 5, "port": 4789}


# -- group_fwd_mask (#444) ----------------------------------------------------


def test_ensure_sets_group_fwd_mask_on_create_and_status_reports_it(helper, kernel, capsys):  # noqa: F811
    assert _ensure(helper, "192.0.2.2") == 0
    status = _status(capsys)

    assert kernel.group_fwd_mask(BRIDGE) == 0xFFF8
    assert status["group_fwd_mask"] == 0xFFF8
    assert status["host"]["group_fwd_mask"] == 0xFFF8
    assert status["state"] == "ready"


def test_ensure_adopts_existing_bridge_and_reconciles_its_mask(helper, kernel, capsys):  # noqa: F811
    kernel.add_bridge(BRIDGE)  # pre-existing standalone bridge, kernel-default mask
    assert kernel.group_fwd_mask(BRIDGE) == 0

    assert _ensure(helper, "192.0.2.2") == 0

    assert kernel.group_fwd_mask(BRIDGE) == 0xFFF8
    assert _status(capsys)["state"] == "ready"


def test_status_reports_group_fwd_mask_drift_without_mutating(helper, kernel, capsys):  # noqa: F811
    assert _ensure(helper, "192.0.2.2") == 0
    capsys.readouterr()
    kernel.set_group_fwd_mask(BRIDGE, 0)
    kernel.mutations.clear()

    assert helper.main(_args("overlay-status", "192.0.2.2")) == 0
    status = _status(capsys)

    assert status["state"] == "degraded"
    assert status["group_fwd_mask"] == 0
    assert any("group_fwd_mask is 0" in issue for issue in status["issues"])
    assert not kernel.mutations
    assert kernel.group_fwd_mask(BRIDGE) == 0  # status changed nothing

    # A re-ensure reconciles the mask back.
    assert _ensure(helper, "192.0.2.2") == 0
    assert kernel.group_fwd_mask(BRIDGE) == 0xFFF8
    assert _status(capsys)["state"] == "ready"


def test_underlay_fault_path_still_sets_group_fwd_mask(helper, kernel, capsys):  # noqa: F811
    kernel.links["eth0"]["mtu"] = 1400  # underlay cannot carry the tunnel

    assert _ensure(helper, "192.0.2.2") == 0

    assert kernel.group_fwd_mask(BRIDGE) == 0xFFF8
    assert _status(capsys)["fault"] == "mtu"


def test_release_restores_group_fwd_mask_for_standalone_use(helper, kernel, capsys):  # noqa: F811
    assert _ensure(helper, "192.0.2.2") == 0
    kernel.set_group_fwd_mask(BRIDGE, 0)
    assert helper.main(_fence(2, "released")) == 0
    capsys.readouterr()

    assert helper.main(_remove(2, delete=False)) == 0

    assert _status(capsys)["bridge_restored"] is True
    assert kernel.group_fwd_mask(BRIDGE) == 0xFFF8
