"""Opt-in underlay qualification harness for three-host clusters (#436).

Standard library only. Read-only checks run over SSH. The dataplane checks
create network namespaces with a single VXLAN interface each, and only on
hosts that carry a disposable-host marker naming the current run. Nothing
else on a host is changed, and cleanup removes only names derived from the
run ID.

These checks qualify the hosts and the network between them. They do not
exercise Nova-VE cluster behaviour.
"""

from __future__ import annotations

import hashlib
import ipaddress
import json
import re
import shlex
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path

MARKER_PATH = "/etc/nova-ve-disposable-test"
HOST_IDS = ("a", "b", "c")
SEGMENTS = (1, 2)
VLAN_ID = 100

# --- transport arithmetic ---------------------------------------------------
# The transport under qualification is the one Nova-VE uses between compute
# hosts: VXLAN in IPv4 UDP (default port 4789, the overlay helper's default)
# with static FDB peers, carrying guest Ethernet frames with at most one
# 802.1Q tag per frame. One untagged guest frame costs 20 (outer IPv4) + 8
# (UDP) + 8 (VXLAN) + 14 (inner Ethernet) = 50 bytes on the underlay, 4 more
# with the tag; an ICMP echo carries 20 + 8 bytes of IPv4 and ICMP header.
# Proven compatible: full-MTU guest frames passed untagged and tagged, DF
# set on the outer packets, in both directions over an encrypted IPv4
# underlay without outer fragmentation.
VLAN_TAG_BYTES = 4
VXLAN_IPV4_OVERHEAD = 50
ICMP_IPV4_OVERHEAD = 28
# RFC 791 requires every IPv4 host to accept 576-byte datagrams, so a guest
# network below 576 fragments ordinary traffic; 576 is also the overlay
# helper's guest-MTU floor. The smallest underlay worth qualifying is the
# one that still carries a full tagged 576-byte guest frame.
MIN_GUEST_IPV4_MTU = 576
MIN_UNDERLAY_MTU = MIN_GUEST_IPV4_MTU + VXLAN_IPV4_OVERHEAD + VLAN_TAG_BYTES
MAX_UNDERLAY_MTU = 9216
# Both segments deliberately use the same addresses (benchmarking range).
UNTAGGED_PREFIX = "198.18.0."
TAGGED_PREFIX = "198.19.0."
SECOND_SEGMENT_ONLY = "198.18.0.200"

MIN_CPUS = 4
MIN_MEM_KIB = int(11.2 * 1024 * 1024)
# Free space under /var/lib. The old 20 GiB was an arbitrary constant; the
# default is now derived and the floor configurable per run through the
# inventory's min_free_disk_kib. APP_MIN_FREE_DISK_KIB is the shipped
# application's own runtime storage admission: /api/system/status and
# /api/system/poll report mindisk (10 GiB) next to the free space they
# measure, so a host below it is one the product itself refuses to run
# labs on. A run may tighten or relax its floor, but never below that:
# the harness must not qualify a host the application would reject.
# The headroom rounds up what a qualification stages on top of the
# installed product — the product smoke's docker node image (alpine,
# ~13 MiB) plus writable layers and logs — to a conservative 1 GiB. Runs
# staging licensed multi-GiB vendor images raise their floor instead.
APP_MIN_FREE_DISK_KIB = 10 * 1024 * 1024
TEST_IMAGE_HEADROOM_KIB = 1 * 1024 * 1024
DEFAULT_MIN_FREE_DISK_KIB = APP_MIN_FREE_DISK_KIB + TEST_IMAGE_HEADROOM_KIB
MAX_MIN_FREE_DISK_KIB = 1024**3  # 1 TiB in KiB; catches byte/KiB mix-ups
MAX_CLOCK_SKEW_SECONDS = 5

_RUN_ID = re.compile(r"[a-z0-9][a-z0-9-]{5,31}")
_SSH_TARGET = re.compile(r"(?:[a-z_][a-z0-9_-]*@)?[A-Za-z0-9][A-Za-z0-9._-]*")


class HarnessError(RuntimeError):
    pass


@dataclass(frozen=True)
class Host:
    id: str
    ssh: str
    underlay_ip: str

    @property
    def index(self) -> int:
        return HOST_IDS.index(self.id) + 1


@dataclass(frozen=True)
class Inventory:
    run_id: str
    hosts: tuple[Host, ...]
    underlay_mtu: int
    vxlan_port: int = 4789
    ssh_config: str | None = None
    min_free_disk_kib: int = DEFAULT_MIN_FREE_DISK_KIB

    @property
    def tag(self) -> str:
        return hashlib.sha256(self.run_id.encode()).hexdigest()[:6]

    def vni(self, segment: int) -> int:
        digest = int(hashlib.sha256(self.run_id.encode()).hexdigest()[6:14], 16)
        return 0x800000 + (digest % 0x3FFFFF) * 2 + (segment - 1)

    def namespace(self, segment: int) -> str:
        return f"n436-{self.tag}-{segment}"

    def vxlan_dev(self, segment: int) -> str:
        return f"n4x{self.tag}{segment}"

    def vlan_dev(self, segment: int) -> str:
        return f"n4v{self.tag}{segment}"

    @property
    def vxlan_mtu(self) -> int:
        """Usable untagged guest MTU; segments are built at exactly this."""
        return self.underlay_mtu - VXLAN_IPV4_OVERHEAD

    @property
    def tagged_mtu(self) -> int:
        """Usable tagged guest MTU: four fewer bytes for the 802.1Q tag."""
        return self.vxlan_mtu - VLAN_TAG_BYTES

    def host(self, host_id: str) -> Host:
        return next(h for h in self.hosts if h.id == host_id)


def parse_inventory(data: dict) -> Inventory:
    try:
        run_id = data["run_id"]
        mtu = data["underlay_mtu"]
        port = data.get("vxlan_port", 4789)
        ssh_config = data.get("ssh_config")
        min_free_disk = data.get("min_free_disk_kib", DEFAULT_MIN_FREE_DISK_KIB)
        hosts = tuple(
            Host(h["id"], h["ssh"], str(ipaddress.IPv4Address(h["underlay_ip"])))
            for h in data["hosts"]
        )
    except (KeyError, TypeError, ValueError) as exc:
        raise HarnessError(f"invalid inventory: {exc!r}") from exc

    if not isinstance(run_id, str) or not _RUN_ID.fullmatch(run_id):
        raise HarnessError("run_id must be 6-32 characters of a-z, 0-9 and '-'")
    if sorted(h.id for h in hosts) != list(HOST_IDS):
        raise HarnessError("inventory needs exactly the hosts a, b and c")
    for host in hosts:
        if not isinstance(host.ssh, str) or not _SSH_TARGET.fullmatch(host.ssh):
            raise HarnessError(f"host {host.id}: ssh must be [user@]host or an alias")
    if len({h.ssh for h in hosts}) != 3 or len({h.underlay_ip for h in hosts}) != 3:
        raise HarnessError("ssh targets and underlay addresses must be distinct")
    if type(mtu) is not int or not MIN_UNDERLAY_MTU <= mtu <= MAX_UNDERLAY_MTU:
        raise HarnessError(
            f"underlay_mtu must be an integer from {MIN_UNDERLAY_MTU} to "
            f"{MAX_UNDERLAY_MTU}: the smallest underlay that still carries a "
            f"{MIN_GUEST_IPV4_MTU}-byte guest frame behind VXLAN and VLAN overhead"
        )
    if type(port) is not int or not 1 <= port <= 65535:
        raise HarnessError("vxlan_port must be a UDP port number")
    if ssh_config is not None and not isinstance(ssh_config, str):
        raise HarnessError("ssh_config must be a path")
    if type(min_free_disk) is not int or not (
        APP_MIN_FREE_DISK_KIB <= min_free_disk <= MAX_MIN_FREE_DISK_KIB
    ):
        raise HarnessError(
            f"min_free_disk_kib must be an integer from {APP_MIN_FREE_DISK_KIB} "
            f"to {MAX_MIN_FREE_DISK_KIB} KiB: the product's own runtime "
            f"storage admission is {APP_MIN_FREE_DISK_KIB // 1024**2} GiB "
            "free, so a run may set a different floor but never a lower one"
        )
    return Inventory(
        run_id,
        tuple(sorted(hosts, key=lambda h: h.id)),
        mtu,
        port,
        ssh_config,
        min_free_disk,
    )


def load_inventory(path: str | Path) -> Inventory:
    try:
        data = json.loads(Path(path).read_text())
    except (OSError, ValueError) as exc:
        raise HarnessError(f"cannot read inventory: {exc}") from exc
    return parse_inventory(data)


class Runner:
    def __init__(self, inventory: Inventory):
        self.inventory = inventory

    def run(
        self, host: Host, argv: list[str], *, sudo: bool = False, check: bool = True
    ) -> subprocess.CompletedProcess[str]:
        remote = ["sudo", "-n", *argv] if sudo else argv
        command = [
            "ssh",
            "-o", "BatchMode=yes",
            "-o", "StrictHostKeyChecking=yes",
            "-o", "ConnectTimeout=10",
        ]  # fmt: skip
        if self.inventory.ssh_config:
            command += ["-F", self.inventory.ssh_config]
        command += ["--", host.ssh, shlex.join(remote)]
        result = subprocess.run(command, capture_output=True, text=True, timeout=60)
        # 255 is ssh's own failure; never treat it as a negative probe result.
        if result.returncode == 255 or (check and result.returncode != 0):
            raise HarnessError(
                f"host {host.id}: {shlex.join(argv)} exited {result.returncode}: "
                f"{result.stderr.strip()}"
            )
        return result


# --- read-only checks ------------------------------------------------------

FACTS_SCRIPT = r"""
. /etc/os-release
echo "arch=$(uname -m)"
echo "os=$ID $VERSION_ID"
[ -c /dev/kvm ] && echo kvm=1 || echo kvm=0
echo "nested=$(cat /sys/module/kvm_intel/parameters/nested /sys/module/kvm_amd/parameters/nested 2>/dev/null | head -n1)"
echo "virt_flags=$(grep -cwE 'vmx|svm' /proc/cpuinfo)"
echo "cpus=$(nproc)"
echo "mem_kib=$(awk '/^MemTotal:/{print $2}' /proc/meminfo)"
echo "disk_free_kib=$(df -Pk /var/lib | awk 'NR==2{print $4}')"
echo "machine_id=$(sha256sum /etc/machine-id | cut -c1-16)"
echo "epoch=$(date +%s)"
for tool in ip bridge ping python3; do command -v $tool >/dev/null || echo "missing_$tool=1"; done
echo "addresses=$(ip -4 -o addr show | awk '{print $4}' | cut -d/ -f1 | tr '\n' ' ')"
"""


def parse_facts(output: str) -> dict[str, str]:
    return dict(
        line.split("=", 1) for line in output.splitlines() if "=" in line
    )


def collect_facts(runner: Runner, host: Host) -> dict[str, str]:
    return parse_facts(runner.run(host, ["sh", "-c", FACTS_SCRIPT]).stdout)


def host_problems(
    facts: dict[str, str], host: Host, min_free_disk_kib: int = DEFAULT_MIN_FREE_DISK_KIB
) -> list[str]:
    """Return every unmet requirement. A missing fact counts as unmet."""

    def number(key: str) -> int:
        value = facts.get(key, "")
        return int(value) if value.isdigit() else 0

    problems = []
    if facts.get("arch") != "x86_64":
        problems.append("architecture is not x86_64")
    if facts.get("os") != "ubuntu 26.04":
        problems.append("OS is not Ubuntu 26.04")
    if facts.get("kvm") != "1":
        problems.append("/dev/kvm is missing")
    if facts.get("nested") not in ("Y", "1"):
        problems.append("nested virtualization is not enabled in the KVM module")
    if number("virt_flags") < 1:
        problems.append("CPU virtualization flags are not exposed")
    if number("cpus") < MIN_CPUS:
        problems.append(f"fewer than {MIN_CPUS} CPUs")
    if number("mem_kib") < MIN_MEM_KIB:
        problems.append("less than 12 GiB class memory")
    if number("disk_free_kib") < min_free_disk_kib:
        problems.append(
            f"less than {min_free_disk_kib / 1024**2:g} GiB free under /var/lib"
        )
    problems += [f"{k[8:]} is not installed" for k in facts if k.startswith("missing_")]
    if host.underlay_ip not in facts.get("addresses", "").split():
        problems.append("underlay address is not configured on the host")
    return problems


def ping(
    runner: Runner,
    source: Host,
    target_ip: str,
    *,
    l3_size: int | None = None,
    namespace: str | None = None,
) -> bool:
    """Ping with fragmentation prohibited when ``l3_size`` is given."""
    argv = ["ping", "-n", "-q", "-c", "3", "-i", "0.3", "-W", "2"]
    if l3_size is not None:
        argv += ["-M", "do", "-s", str(l3_size - ICMP_IPV4_OVERHEAD)]
    argv.append(target_ip)
    if namespace:
        argv = ["ip", "netns", "exec", namespace, *argv]
    result = runner.run(source, argv, sudo=bool(namespace), check=False)
    if result.returncode not in (0, 1, 2):
        raise HarnessError(f"host {source.id}: ping could not run: {result.stderr}")
    return result.returncode == 0


# --- dataplane, disposable hosts only --------------------------------------


def assert_host_disposable(runner: Runner, host: Host) -> None:
    result = runner.run(host, ["cat", MARKER_PATH], check=False)
    if result.returncode != 0 or result.stdout.strip() != runner.inventory.run_id:
        raise HarnessError(
            f"host {host.id}: {MARKER_PATH} does not contain this run ID; "
            "refusing to change the host"
        )


def assert_disposable(runner: Runner) -> None:
    for host in runner.inventory.hosts:
        assert_host_disposable(runner, host)


def leftovers(runner: Runner, host: Host) -> list[tuple[str, int]]:
    """Return ("netns"|"link", segment) for every run-owned name on the host."""
    inv = runner.inventory
    namespaces = {
        line.split()[0]
        for line in runner.run(host, ["ip", "netns", "list"]).stdout.splitlines()
        if line.strip()
    }
    links = {
        line.split(":")[1].strip().split("@")[0]
        for line in runner.run(host, ["ip", "-o", "link", "show"]).stdout.splitlines()
    }
    found = [("netns", s) for s in SEGMENTS if inv.namespace(s) in namespaces]
    found += [("link", s) for s in SEGMENTS if inv.vxlan_dev(s) in links]
    return found


def setup_commands(inv: Inventory, host: Host) -> list[list[str]]:
    commands = []
    for segment in SEGMENTS:
        ns, dev, vlan = inv.namespace(segment), inv.vxlan_dev(segment), inv.vlan_dev(segment)
        in_ns = ["ip", "-n", ns]
        commands += [
            ["ip", "netns", "add", ns],
            # "df set" puts DF on the outer packets: a guest frame too large
            # for the underlay is dropped and reported, never fragmented.
            ["ip", "link", "add", dev, "type", "vxlan",
             "id", str(inv.vni(segment)), "local", host.underlay_ip,
             "dstport", str(inv.vxlan_port), "df", "set"],
            ["ip", "link", "set", dev, "netns", ns],
            [*in_ns, "link", "set", dev, "mtu", str(inv.vxlan_mtu), "up"],
            [*in_ns, "addr", "add", f"{UNTAGGED_PREFIX}{host.index}/24", "dev", dev],
            [*in_ns, "link", "add", "link", dev, "name", vlan,
             "type", "vlan", "id", str(VLAN_ID)],
            [*in_ns, "link", "set", vlan, "mtu", str(inv.tagged_mtu), "up"],
            [*in_ns, "addr", "add", f"{TAGGED_PREFIX}{host.index}/24", "dev", vlan],
        ]  # fmt: skip
        commands += [
            ["bridge", "-n", ns, "fdb", "append", "00:00:00:00:00:00",
             "dev", dev, "dst", peer.underlay_ip]
            for peer in inv.hosts
            if peer != host
        ]  # fmt: skip
    if host.id == "c":
        commands.append(
            ["ip", "-n", inv.namespace(2), "addr", "add",
             f"{SECOND_SEGMENT_ONLY}/24", "dev", inv.vxlan_dev(2)]
        )  # fmt: skip
    return commands


def cleanup(runner: Runner) -> None:
    """Remove run-owned resources on every host and verify that they are gone."""
    inv = runner.inventory
    failures = []
    for host in inv.hosts:
        try:
            assert_host_disposable(runner, host)
            for kind, segment in leftovers(runner, host):
                argv = (
                    ["ip", "netns", "delete", inv.namespace(segment)]
                    if kind == "netns"
                    else ["ip", "link", "delete", inv.vxlan_dev(segment)]
                )
                runner.run(host, argv, sudo=True)
            remaining = leftovers(runner, host)
            if remaining:
                failures.append(f"host {host.id}: still present: {remaining}")
        except (HarnessError, subprocess.TimeoutExpired) as exc:
            failures.append(str(exc))
    if failures:
        raise HarnessError("cleanup incomplete: " + "; ".join(failures))


def setup(runner: Runner) -> None:
    """Create both segments. Refuses to adopt or overwrite existing names."""
    assert_disposable(runner)
    for host in runner.inventory.hosts:
        found = leftovers(runner, host)
        if found:
            raise HarnessError(
                f"host {host.id}: run-owned names already exist {found}; "
                "inspect them, then run the cleanup command"
            )
    try:
        for host in runner.inventory.hosts:
            for argv in setup_commands(runner.inventory, host):
                runner.run(host, argv, sudo=True)
    except BaseException:
        cleanup(runner)
        raise


def main(argv: list[str]) -> int:
    if len(argv) != 2 or argv[0] != "cleanup":
        print("usage: python -m cluster.harness cleanup INVENTORY", file=sys.stderr)
        return 2
    try:
        cleanup(Runner(load_inventory(argv[1])))
    except HarnessError as exc:
        print(exc, file=sys.stderr)
        return 1
    print("cleanup verified on all hosts")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
