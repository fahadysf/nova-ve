"""Offline tests for the cluster harness guards (#436)."""

import copy
import json
import subprocess
from pathlib import Path

import pytest

from . import harness

EXAMPLE = json.loads((Path(__file__).parent / "inventory.example.json").read_text())


def inventory(**changes):
    data = copy.deepcopy(EXAMPLE)
    data.update(changes)
    return harness.parse_inventory(data)


class FakeRunner:
    """Models marker files and the run-owned names present on each host."""

    def __init__(self, marker=None, fail_on=None):
        self.inventory = inventory()
        self.marker = self.inventory.run_id if marker is None else marker
        self.fail_on = fail_on
        self.namespaces = {h.id: {"unrelated"} for h in self.inventory.hosts}
        self.mutations = []

    def run(self, host, argv, *, sudo=False, check=True):
        out = ""
        if argv[0] == "cat":
            out = self.marker + "\n"
        elif argv == ["ip", "netns", "list"]:
            out = "".join(f"{n} (id: 0)\n" for n in self.namespaces[host.id])
        elif argv == ["ip", "-o", "link", "show"]:
            out = "1: lo: <LOOPBACK> mtu 65536\n"
        else:
            assert sudo
            self.mutations.append((host.id, argv))
            if self.fail_on == (host.id, argv[:3]):
                raise harness.HarnessError("injected failure")
            if argv[:3] == ["ip", "netns", "add"]:
                self.namespaces[host.id].add(argv[3])
            if argv[:3] == ["ip", "netns", "delete"]:
                self.namespaces[host.id].remove(argv[3])
        return subprocess.CompletedProcess(argv, 0, out, "")


@pytest.mark.parametrize(
    "changes",
    [
        {"run_id": "x; reboot"},
        {"underlay_mtu": "1500"},
        {"vxlan_port": 0},
        {"hosts": EXAMPLE["hosts"][:2]},
        {"hosts": [{**EXAMPLE["hosts"][0], "ssh": "-oProxyCommand=x"}, *EXAMPLE["hosts"][1:]]},
        {"hosts": [{**EXAMPLE["hosts"][0], "underlay_ip": "192.0.2.12"}, *EXAMPLE["hosts"][1:]]},
    ],
)  # fmt: skip
def test_unsafe_inventory_is_rejected(changes):
    with pytest.raises(harness.HarnessError):
        inventory(**changes)


def test_underlay_mtu_minimum_is_derived_from_the_guest_ipv4_floor():
    assert harness.MIN_UNDERLAY_MTU == (
        harness.MIN_GUEST_IPV4_MTU + harness.VXLAN_IPV4_OVERHEAD + harness.VLAN_TAG_BYTES
    )
    # At the minimum the tagged guest network still carries the full
    # 576-byte IPv4 floor unfragmented.
    smallest = inventory(underlay_mtu=harness.MIN_UNDERLAY_MTU)
    assert smallest.tagged_mtu == harness.MIN_GUEST_IPV4_MTU


@pytest.mark.parametrize(
    "mtu", [harness.MIN_UNDERLAY_MTU - 1, harness.MIN_GUEST_IPV4_MTU]
)
def test_underlay_mtu_below_the_derived_minimum_is_rejected(mtu):
    with pytest.raises(harness.HarnessError, match="underlay_mtu"):
        inventory(underlay_mtu=mtu)


@pytest.mark.parametrize("mtu", [harness.MIN_UNDERLAY_MTU, 900, 1220])
def test_underlay_mtu_from_the_derived_minimum_up_is_accepted(mtu):
    # 900 and an encrypted-underlay 1220 were both refused by the earlier
    # arbitrary 1230 floor, which qualified no tunnel MTU below it.
    assert inventory(underlay_mtu=mtu).underlay_mtu == mtu


def test_free_disk_default_is_derived_from_the_product_admission():
    # 10 GiB is the application's own runtime storage admission (mindisk,
    # reported by /api/system/status and /api/system/poll against the free
    # space they measure); the headroom rounds up the ~13 MiB test-image
    # staging need. The earlier floor was an arbitrary 20 GiB.
    assert harness.APP_MIN_FREE_DISK_KIB == 10 * 1024 * 1024
    assert harness.DEFAULT_MIN_FREE_DISK_KIB == (
        harness.APP_MIN_FREE_DISK_KIB + harness.TEST_IMAGE_HEADROOM_KIB
    )


def test_free_disk_minimum_is_configurable_per_run():
    assert inventory().min_free_disk_kib == harness.DEFAULT_MIN_FREE_DISK_KIB
    assert (
        inventory(min_free_disk_kib=16 * 1024 * 1024).min_free_disk_kib
        == 16 * 1024 * 1024
    )


def test_free_disk_minimum_below_the_product_admission_is_rejected():
    # Lowering the run floor cannot bypass the product's own storage
    # validation: a host the application itself would refuse is never
    # qualified.
    with pytest.raises(harness.HarnessError, match="storage admission"):
        inventory(min_free_disk_kib=harness.APP_MIN_FREE_DISK_KIB - 1)


@pytest.mark.parametrize(
    "value", ["11534336", 20 * 1024**3]
)  # fmt: skip
def test_unsafe_free_disk_minimum_is_rejected(value):
    # A string, or 20 GiB expressed in bytes instead of KiB.
    with pytest.raises(harness.HarnessError, match="min_free_disk_kib"):
        inventory(min_free_disk_kib=value)


def test_host_problems_reports_the_run_minimum_not_a_hardcoded_floor():
    host = inventory().host("a")
    base = (
        "arch=x86_64\nos=ubuntu 26.04\nkvm=1\nnested=Y\nvirt_flags=4\ncpus=4\n"
        f"mem_kib=12200000\naddresses=127.0.0.1 {host.underlay_ip} \n"
    )
    # 15 GiB free: above the derived default, below a tightened 16 GiB run.
    facts = harness.parse_facts(base + f"disk_free_kib={15 * 1024 * 1024}\n")
    assert harness.host_problems(facts, host) == []
    assert harness.host_problems(facts, host, 16 * 1024 * 1024) == [
        "less than 16 GiB free under /var/lib"
    ]
    low = harness.parse_facts(
        base + f"disk_free_kib={harness.DEFAULT_MIN_FREE_DISK_KIB - 1}\n"
    )
    assert harness.host_problems(low, host) == [
        "less than 11 GiB free under /var/lib"
    ]


def test_generated_names_fit_linux_limits_and_depend_on_run_id():
    first, second = inventory(), inventory(run_id="another-run")
    for segment in harness.SEGMENTS:
        assert len(first.vxlan_dev(segment)) <= 15
        assert len(first.vlan_dev(segment)) <= 15
        assert 0 < first.vni(segment) < 2**24
        assert first.namespace(segment) != second.namespace(segment)
    assert first.vni(1) != first.vni(2)


@pytest.mark.parametrize("action", [harness.setup, harness.cleanup])
def test_wrong_marker_prevents_all_changes(action):
    runner = FakeRunner(marker="some-other-run")
    with pytest.raises(harness.HarnessError, match="refusing"):
        action(runner)
    assert runner.mutations == []


def test_existing_names_are_neither_adopted_nor_deleted():
    runner = FakeRunner()
    runner.namespaces["c"].add(runner.inventory.namespace(1))
    with pytest.raises(harness.HarnessError, match="already exist"):
        harness.setup(runner)
    assert runner.mutations == []


def test_partial_setup_is_cleaned_without_touching_other_names():
    probe = inventory()
    runner = FakeRunner(fail_on=("b", ["ip", "link", "add"]))
    with pytest.raises(harness.HarnessError, match="injected"):
        harness.setup(runner)
    assert all(names == {"unrelated"} for names in runner.namespaces.values())
    deleted = {a[3] for _, a in runner.mutations if a[:3] == ["ip", "netns", "delete"]}
    assert deleted <= {probe.namespace(s) for s in harness.SEGMENTS}


def test_cleanup_continues_past_a_failing_host():
    runner = FakeRunner()
    harness.setup(runner)
    runner.fail_on = ("a", ["ip", "netns", "delete"])
    with pytest.raises(harness.HarnessError, match="cleanup incomplete"):
        harness.cleanup(runner)
    assert runner.namespaces["b"] == runner.namespaces["c"] == {"unrelated"}


def test_cleanup_skips_an_unmarked_host_and_cleans_the_others():
    runner = FakeRunner()
    harness.setup(runner)
    original = runner.run

    def run(host, argv, **kwargs):
        if host.id == "a" and argv[0] == "cat":
            return subprocess.CompletedProcess(argv, 1, "", "missing")
        return original(host, argv, **kwargs)

    runner.run = run
    runner.mutations.clear()
    with pytest.raises(harness.HarnessError, match="host a"):
        harness.cleanup(runner)
    assert {host for host, _ in runner.mutations} == {"b", "c"}


def test_missing_facts_never_pass():
    host = inventory().host("a")
    assert len(harness.host_problems({}, host)) >= 8


def test_complete_facts_pass():
    host = inventory().host("a")
    facts = harness.parse_facts(
        "arch=x86_64\nos=ubuntu 26.04\nkvm=1\nnested=Y\nvirt_flags=4\ncpus=4\n"
        f"mem_kib=12200000\ndisk_free_kib=30000000\naddresses=127.0.0.1 {host.underlay_ip} \n"
    )
    assert harness.host_problems(facts, host) == []


def test_transport_failure_is_not_a_negative_ping(monkeypatch):
    monkeypatch.setattr(
        harness.subprocess,
        "run",
        lambda *a, **k: subprocess.CompletedProcess(a, 255, "", "unreachable"),
    )
    inv = inventory()
    with pytest.raises(harness.HarnessError):
        harness.ping(harness.Runner(inv), inv.host("a"), "192.0.2.12")
