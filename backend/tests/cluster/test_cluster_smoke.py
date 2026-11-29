"""Live three-host underlay qualification (#436). Skipped unless opted in."""

import itertools
import os

import pytest

from . import harness

pytestmark = pytest.mark.skipif(
    os.environ.get("NOVA_VE_CLUSTER_SMOKE") != "1",
    reason="live cluster checks require NOVA_VE_CLUSTER_SMOKE=1",
)


@pytest.fixture(scope="module")
def runner():
    path = os.environ.get("NOVA_VE_CLUSTER_INVENTORY")
    if not path:
        pytest.fail("set NOVA_VE_CLUSTER_INVENTORY to an inventory file")
    return harness.Runner(harness.load_inventory(path))


@pytest.fixture(scope="module")
def facts(runner):
    return {h.id: harness.collect_facts(runner, h) for h in runner.inventory.hosts}


@pytest.fixture(scope="module")
def segments(runner):
    if os.environ.get("NOVA_VE_CLUSTER_MUTATE") != runner.inventory.run_id:
        pytest.skip("dataplane checks require NOVA_VE_CLUSTER_MUTATE=<run_id>")
    harness.setup(runner)
    try:
        yield runner.inventory
    finally:
        harness.cleanup(runner)


def _pairs(runner):
    return itertools.permutations(runner.inventory.hosts, 2)


@pytest.mark.parametrize("host_id", harness.HOST_IDS)
def test_host_meets_requirements(runner, facts, host_id):
    host = runner.inventory.host(host_id)
    problems = harness.host_problems(
        facts[host_id], host, runner.inventory.min_free_disk_kib
    )
    assert problems == []


def test_hosts_have_distinct_machine_ids(facts):
    ids = [f.get("machine_id") for f in facts.values()]
    assert all(ids) and len(set(ids)) == len(ids), "regenerate cloned machine IDs"


def test_host_clocks_agree(runner):
    # Sequential sampling adds SSH latency, so each host is compared with the
    # controller's clock window around its own sample.
    import time

    for host in runner.inventory.hosts:
        before = time.time()
        remote = int(runner.run(host, ["date", "+%s"]).stdout)
        after = time.time()
        skew = harness.MAX_CLOCK_SKEW_SECONDS
        assert before - skew <= remote <= after + skew, f"host {host.id} clock skew"


def test_underlay_mtu_is_bidirectional(runner):
    mtu = runner.inventory.underlay_mtu
    failed = [
        f"{src.id}->{dst.id}"
        for src, dst in _pairs(runner)
        if not harness.ping(runner, src, dst.underlay_ip, l3_size=mtu)
    ]
    assert failed == [], f"unfragmented {mtu}-byte packets fail"


@pytest.mark.parametrize("segment", harness.SEGMENTS)
@pytest.mark.parametrize("tagged", [False, True], ids=["untagged", "vlan100"])
def test_segment_forwards_at_its_mtu(runner, segments, segment, tagged):
    prefix = harness.TAGGED_PREFIX if tagged else harness.UNTAGGED_PREFIX
    mtu = segments.tagged_mtu if tagged else segments.vxlan_mtu
    for src, dst in _pairs(runner):
        assert harness.ping(
            runner,
            src,
            f"{prefix}{dst.index}",
            l3_size=mtu,
            namespace=segments.namespace(segment),
        ), f"{src.id}->{dst.id}"


def test_oversize_guest_packet_is_rejected(runner, segments):
    assert not harness.ping(
        runner,
        runner.inventory.host("b"),
        f"{harness.UNTAGGED_PREFIX}3",
        l3_size=segments.vxlan_mtu + 1,
        namespace=segments.namespace(1),
    )


def test_segments_with_overlapping_addresses_are_isolated(runner, segments):
    source = runner.inventory.host("b")
    target = harness.SECOND_SEGMENT_ONLY
    # Positive control first: the address answers on its own segment.
    assert harness.ping(runner, source, target, namespace=segments.namespace(2))
    assert not harness.ping(runner, source, target, namespace=segments.namespace(1))
