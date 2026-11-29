# Copyright (c) 2026 Fahad Yousuf <fahadysf@gmail.com>
# SPDX-License-Identifier: Apache-2.0
"""Overlay verbs of the privileged helper (#436), against an in-memory kernel."""

from __future__ import annotations

import json
import subprocess

import pytest

from tests.test_nova_ve_net_helper import helper  # noqa: F401  (fixture)

BRIDGE = "noveabcdn1"
DEVICE = "novx100001"
OWNER = "lab-a.1"
TAG = f"nova-ve-overlay:{OWNER}"


class FakeKernel:
    """Just enough of ``ip``/``bridge`` to observe what the helper converges to."""

    def __init__(self):
        self.links = {"eth0": {"ifname": "eth0", "mtu": 1500, "flags": ["UP"]}}
        self.addresses = {"eth0": ["192.0.2.1"]}
        self.fdb: dict[str, list[tuple[str, str]]] = {}
        self.mutations: list[list[str]] = []
        self.fail_on: str | None = None

    def add_vxlan(self, name, vni, *, alias=None, local="192.0.2.1", master=None):
        self.links[name] = {
            "ifname": name, "mtu": 1450, "flags": [],
            "linkinfo": {
                "info_kind": "vxlan",
                "info_data": {"id": vni, "local": local, "link": "eth0", "port": 4789},
            },
        }
        if alias:
            self.links[name]["ifalias"] = alias
        if master:
            self.links[name]["master"] = master

    def add_bridge(self, name, *, alias=None):
        self.links[name] = {
            "ifname": name, "mtu": 1500, "flags": [], "linkinfo": {"info_kind": "bridge"},
        }
        if alias:
            self.links[name]["ifalias"] = alias

    def __call__(self, argv):
        tool, args = argv[0], list(argv[1:])
        done = lambda out="", rc=0, err="": subprocess.CompletedProcess(argv, rc, out, err)  # noqa: E731
        if args[:1] == ["-j"]:
            args = [a for a in args[1:] if a != "-d"]
            if tool == "bridge":
                entries = [{"mac": m, "dst": d} for m, d in self.fdb.get(args[-1], [])]
                return done(json.dumps(entries))
            if args[0] == "-4":
                name = args[-1]
                info = [{"local": a} for a in self.addresses.get(name, [])]
                return done(json.dumps([{"addr_info": info}]))
            if args[2] == "dev":
                name = args[3]
                if name not in self.links:
                    return done(rc=1, err=f'Device "{name}" does not exist.')
                return done(json.dumps([self.links[name]]))
            if args[2] == "type":
                return done(json.dumps([
                    link for link in self.links.values()
                    if link.get("linkinfo", {}).get("info_kind") == args[3]
                ]))
            return done(json.dumps([
                link for link in self.links.values() if link.get("master") == args[3]
            ]))
        command = " ".join([tool, *args])
        self.mutations.append([tool, *args])
        if self.fail_on and self.fail_on in command:
            return done(rc=1, err="fixture failure")
        if tool == "bridge":
            _, action, mac, _, device, _, dst = args[:7]
            entries = self.fdb.setdefault(device, [])
            if action == "append":
                entries.append((mac, dst))
            else:
                entries.remove((mac, dst))
            return done()
        if args[:2] == ["link", "add"]:
            if args[4] == "bridge":
                self.add_bridge(args[2])
            else:
                self.add_vxlan(args[2], int(args[6]), local=args[8])
                self.links[args[2]]["mtu"] = 1450
        elif args[:2] == ["link", "del"]:
            name = args[2]
            del self.links[name]
            self.fdb.pop(name, None)
        else:
            rest = [a for a in args[2:] if a != "dev"]
            name, key = rest[0], rest[1]
            if key == "up":
                self.links[name]["flags"] = ["UP"]
            elif key == "alias":
                self.links[name]["ifalias"] = rest[2]
            elif key == "mtu":
                self.links[name]["mtu"] = int(rest[2])
            elif key == "master":
                self.links[name]["master"] = rest[2]
        return done()


@pytest.fixture
def kernel(helper, monkeypatch):  # noqa: F811
    fake = FakeKernel()
    monkeypatch.setattr(helper, "_run_capture", fake)
    monkeypatch.setattr(helper, "IP_BIN", "ip")
    monkeypatch.setattr(helper, "BRIDGE_BIN", "bridge")
    return fake


def _args(verb, *peers, bridge=BRIDGE, vni="100001", owner=OWNER, mtu="1450",
          underlay="eth0", local="192.0.2.1"):
    argv = [verb, bridge, vni, owner, mtu, underlay, local]
    for peer in peers:
        argv += ["--peer", peer]
    return argv


def _flood(kernel):
    return sorted(dst for mac, dst in kernel.fdb.get(DEVICE, []) if mac == "00:00:00:00:00:00")


def test_ensure_creates_owned_overlay_and_is_idempotent(helper, kernel, capsys):  # noqa: F811
    assert helper.main(_args("overlay-ensure", "192.0.2.2", "192.0.2.3")) == 0
    status = json.loads(capsys.readouterr().out)

    assert status["state"] == "ready", status
    assert kernel.links[BRIDGE]["ifalias"] == kernel.links[DEVICE]["ifalias"] == TAG
    assert kernel.links[BRIDGE]["mtu"] == kernel.links[DEVICE]["mtu"] == 1450
    assert kernel.links[DEVICE]["master"] == BRIDGE
    assert _flood(kernel) == ["192.0.2.2", "192.0.2.3"]

    kernel.mutations.clear()
    assert helper.main(_args("overlay-ensure", "192.0.2.2", "192.0.2.3")) == 0
    assert not [m for m in kernel.mutations if m[2] in {"add", "del", "append"}]


def test_ensure_reconciles_membership_and_stale_learned_entries(helper, kernel):  # noqa: F811
    assert helper.main(_args("overlay-ensure", "192.0.2.2", "192.0.2.3")) == 0
    kernel.fdb[DEVICE] += [("02:00:00:00:00:02", "192.0.2.2"), ("02:00:00:00:00:03", "192.0.2.3")]

    assert helper.main(_args("overlay-ensure", "192.0.2.2", "192.0.2.4")) == 0

    assert _flood(kernel) == ["192.0.2.2", "192.0.2.4"]
    assert ("02:00:00:00:00:02", "192.0.2.2") in kernel.fdb[DEVICE]
    assert ("02:00:00:00:00:03", "192.0.2.3") not in kernel.fdb[DEVICE]
    assert not [m for m in kernel.mutations if m[1:3] == ["link", "del"]]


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

    assert helper.main(_args("overlay-ensure", "192.0.2.2")) == 1

    assert "overlay conflict:" in capsys.readouterr().err
    assert not kernel.mutations


def test_ensure_adopts_interrupted_create_and_replaces_stale_underlay(helper, kernel):  # noqa: F811
    kernel.add_vxlan(DEVICE, 100001)  # created, never tagged
    assert helper.main(_args("overlay-ensure")) == 0
    assert kernel.links[DEVICE]["ifalias"] == TAG

    kernel.addresses["eth0"] = ["192.0.2.9"]
    assert helper.main(_args("overlay-ensure", local="192.0.2.9")) == 0
    assert kernel.links[DEVICE]["linkinfo"]["info_data"]["local"] == "192.0.2.9"


def test_ensure_rolls_back_only_what_it_created(helper, kernel, capsys):  # noqa: F811
    kernel.add_bridge(BRIDGE)
    kernel.fail_on = "fdb append"

    assert helper.main(_args("overlay-ensure", "192.0.2.2")) == 1

    assert "overlay failed: fixture failure" in capsys.readouterr().err
    assert BRIDGE in kernel.links and DEVICE not in kernel.links


@pytest.mark.parametrize(
    ("prepare", "overrides", "kind"),
    [
        (lambda k: None, {"mtu": "1451"}, "mtu"),
        (lambda k: None, {"local": "192.0.2.50"}, "underlay"),
        (lambda k: None, {"underlay": "eth9"}, "underlay"),
        (lambda k: k.links["eth0"].update(flags=[]), {}, "underlay"),
    ],
)
def test_ensure_validates_underlay_before_mutating(helper, kernel, prepare, overrides, kind, capsys):  # noqa: F811
    prepare(kernel)

    assert helper.main(_args("overlay-ensure", **overrides)) == 1

    assert f"overlay {kind}:" in capsys.readouterr().err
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
        ["overlay-remove", "br-eth0", "100001", OWNER],
    ],
)
def test_overlay_arguments_are_validated_before_any_command(helper, kernel, argv):  # noqa: F811
    assert helper.main(argv) == 2
    assert not kernel.mutations


def test_status_reports_drift_without_mutating(helper, kernel, capsys):  # noqa: F811
    assert helper.main(_args("overlay-status", "192.0.2.2")) == 0
    assert json.loads(capsys.readouterr().out)["state"] == "absent"
    assert not kernel.mutations

    helper.main(_args("overlay-ensure", "192.0.2.2"))
    capsys.readouterr()
    kernel.fdb[DEVICE].clear()
    kernel.links["eth0"]["mtu"] = 1400
    kernel.mutations.clear()

    assert helper.main(_args("overlay-status", "192.0.2.2")) == 0
    status = json.loads(capsys.readouterr().out)
    assert status["state"] == "degraded"
    assert any("underlay MTU 1400" in issue for issue in status["issues"])
    assert any("peer forwarding" in issue for issue in status["issues"])
    assert not kernel.mutations


def test_remove_is_idempotent_and_keeps_a_bridge_with_ports(helper, kernel, capsys):  # noqa: F811
    helper.main(_args("overlay-ensure"))
    kernel.links["nveabcdd1i0"] = {"ifname": "nveabcdd1i0", "master": BRIDGE}
    remove = ["overlay-remove", BRIDGE, "100001", OWNER, "--delete-bridge"]
    capsys.readouterr()

    assert helper.main(remove) == 0
    assert json.loads(capsys.readouterr().out) == {
        "vxlan_removed": True, "bridge_removed": False, "bridge_retained_reason": "ports_attached",
    }

    del kernel.links["nveabcdd1i0"]
    assert helper.main(remove) == 0
    assert json.loads(capsys.readouterr().out)["bridge_removed"] is True
    assert helper.main(remove) == 0
    assert BRIDGE not in kernel.links and DEVICE not in kernel.links


def test_remove_refuses_foreign_device_and_keeps_unowned_bridge(helper, kernel, capsys):  # noqa: F811
    kernel.add_vxlan(DEVICE, 100001, alias="nova-ve-overlay:other.1")
    remove = ["overlay-remove", BRIDGE, "100001", OWNER, "--delete-bridge"]
    assert helper.main(remove) == 1
    assert not kernel.mutations

    del kernel.links[DEVICE]
    kernel.add_bridge(BRIDGE)
    capsys.readouterr()
    assert helper.main(remove) == 0
    assert json.loads(capsys.readouterr().out)["bridge_retained_reason"] == "not_owned"
    assert not kernel.mutations


@pytest.mark.parametrize(
    ("alias", "mtu", "expected"),
    [(TAG, "1450", True), (TAG, "1500", False), ("", "1450", False), (None, None, False)],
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
    assert capsys.readouterr().out == "vxlan-v1\n"
    assert not kernel.mutations


def test_query_tolerates_ubuntu_fan_map_text_in_vxlan_json(helper, monkeypatch):  # noqa: F811
    raw = '[{"ifname":"novx5","linkinfo":{"info_data":{"id":5fan-map ,"port":4789}}}]'
    monkeypatch.setattr(
        helper, "_run_capture", lambda argv: subprocess.CompletedProcess(argv, 0, raw, "")
    )

    assert helper._link_show("novx5")["linkinfo"]["info_data"] == {"id": 5, "port": 4789}
