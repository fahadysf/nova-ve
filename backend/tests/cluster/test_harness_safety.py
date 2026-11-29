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
