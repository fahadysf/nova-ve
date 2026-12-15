# Copyright (c) 2026 Fahad Yousuf
# SPDX-License-Identifier: Apache-2.0
"""In-memory ``ip``/``bridge``/``nft`` for the cross-host network tests (#436).

It models what the helper relies on, including the failures a permissive stub
would hide: a VXLAN MTU above what its underlay carries, a duplicate VNI,
removal of an absent address or FDB entry, and a primary address taking its
secondaries with it. Unknown commands fail the test.
"""

from __future__ import annotations

import json
import re
import shutil
import subprocess

ZERO_MAC = "00:00:00:00:00:00"


class FakeKernel:
    def __init__(self, helper):
        self.helper = helper
        self.links: dict[str, dict] = {}
        self.addresses: dict[str, list[str]] = {}
        self.fdb: dict[str, list[tuple[str, str]]] = {}
        self.chains: dict[tuple[str, str, str], list[str]] = {}
        self.received: dict[str, int] = {}
        self.servers: set[str] = set()
        self.mutations: list[list[str]] = []
        self.fail_on: str | None = None
        self.default_egress = "eth0"
        self.add_link("eth0", flags=["UP"], mtu=1500)
        self.addresses["eth0"] = ["192.0.2.1/24"]

    # -- state -------------------------------------------------------------

    def add_link(self, name, *, kind=None, mtu=1500, flags=(), alias=None, master=None, data=None):
        link = {"ifname": name, "mtu": mtu, "flags": list(flags)}
        if kind:
            link["linkinfo"] = {"info_kind": kind, "info_data": data or {}}
        if alias:
            link["ifalias"] = alias
        if master:
            link["master"] = master
        self.links[name] = link
        for root in (self.helper.IPV4_CONF_ROOT, self.helper.IPV6_CONF_ROOT):
            (root / name).mkdir(parents=True, exist_ok=True)
        (self.helper.IPV4_CONF_ROOT / name / "arp_ignore").write_text("0\n")
        (self.helper.IPV6_CONF_ROOT / name / "disable_ipv6").write_text("0\n")
        if kind == "bridge":
            # A real bridge appears in sysfs with the kernel default mask (#444).
            bridge_dir = self.helper.SYSFS_NET_ROOT / name / "bridge"
            bridge_dir.mkdir(parents=True, exist_ok=True)
            (bridge_dir / "group_fwd_mask").write_text("0\n")

    def add_bridge(self, name, **values):
        self.add_link(name, kind="bridge", **values)

    def add_vxlan(self, name, vni, *, local="192.0.2.1", underlay="eth0", **values):
        values.setdefault("mtu", 1446)
        data = {"id": vni, "local": local, "link": underlay, "port": 4789}
        self.add_link(name, kind="vxlan", data=data, **values)

    def delete_link(self, name):
        del self.links[name]
        self.addresses.pop(name, None)
        self.fdb.pop(name, None)
        for root in (self.helper.IPV4_CONF_ROOT, self.helper.IPV6_CONF_ROOT):
            for entry in (root / name).iterdir():
                entry.unlink()
            (root / name).rmdir()
        net_dir = self.helper.SYSFS_NET_ROOT / name
        if net_dir.is_dir():
            shutil.rmtree(net_dir)

    def sysctl(self, name):
        arp = (self.helper.IPV4_CONF_ROOT / name / "arp_ignore").read_text().strip()
        ipv6 = (self.helper.IPV6_CONF_ROOT / name / "disable_ipv6").read_text().strip()
        return arp, ipv6

    def group_fwd_mask(self, name):
        path = self.helper.SYSFS_NET_ROOT / name / "bridge" / "group_fwd_mask"
        return int(path.read_text().strip(), 0)

    def set_group_fwd_mask(self, name, value):
        path = self.helper.SYSFS_NET_ROOT / name / "bridge" / "group_fwd_mask"
        path.write_text(f"{value}\n")

    def guard(self, bridge, chain="in"):
        return self.chains.get(("inet", "nova_ve_overlay_guard", f"{chain}_{bridge}"))

    def flood(self, device):
        return sorted(dst for mac, dst in self.fdb.get(device, []) if mac == ZERO_MAC)

    # -- processes -----------------------------------------------------------

    def run(self, argv, input_text=None):
        argv = [str(item) for item in argv]
        tool = argv[0].rsplit("/", 1)[-1]
        args = argv[1:]
        query = "-j" in args or "list" in args or "show" in args
        if not query:
            self.mutations.append([tool, *args])
        command = " ".join([tool, *args, input_text or ""])
        if self.fail_on and self.fail_on in command and not query:
            return self._done(argv, rc=1, err="fixture failure")
        if tool == "ip":
            return self._ip(argv, args)
        if tool == "bridge":
            return self._bridge(argv, args)
        if tool == "nft":
            return self._nft(argv, args, input_text)
        raise AssertionError(f"unexpected command {argv}")

    @staticmethod
    def _done(argv, out="", rc=0, err=""):
        return subprocess.CompletedProcess(argv, rc, out, err)

    def _addr_json(self, name):
        info = []
        for cidr in self.addresses.get(name, []):
            local, _, prefix = cidr.partition("/")
            info.append({"local": local, "prefixlen": int(prefix)})
        return [{"ifname": name, "addr_info": info}]

    def _ip(self, argv, args):
        done = lambda *a, **k: self._done(argv, *a, **k)  # noqa: E731
        missing = lambda name: done(rc=1, err=f'Device "{name}" does not exist.')  # noqa: E731
        if args[:1] == ["-j"]:
            rest = [a for a in args[1:] if a != "-d"]
            if rest[:3] == ["-4", "addr", "show"]:
                name = rest[-1]
                return done(json.dumps(self._addr_json(name))) if name in self.links else missing(name)
            if rest[2] == "dev":
                name = rest[3]
                return done(json.dumps([self.links[name]])) if name in self.links else missing(name)
            if rest[2] == "type":
                found = [
                    link for link in self.links.values()
                    if link.get("linkinfo", {}).get("info_kind") == rest[3]
                ]
            else:
                found = [link for link in self.links.values() if link.get("master") == rest[3]]
            return done(json.dumps(found))
        if args[:3] == ["-o", "-4", "addr"]:
            names = [args[-1]] if "dev" in args else list(self.addresses)
            return done("".join(
                f"1: {name}    inet {cidr} scope global {name}\n"
                for name in names for cidr in self.addresses.get(name, [])
            ))
        if args[:3] == ["route", "show", "default"]:
            return done(f"default via 192.0.2.254 dev {self.default_egress}\n")
        if args[:2] == ["link", "show"]:
            return done() if args[-1] in self.links else missing(args[-1])
        if args[0] == "addr":
            action, cidr, name = args[1], args[2], args[4]
            if name not in self.links:
                return missing(name)
            held = self.addresses.setdefault(name, [])
            if action == "replace":
                if cidr not in held:
                    held.append(cidr)
            elif cidr not in held:
                return done(rc=2, err="RTNETLINK answers: Cannot assign requested address")
            else:
                # Deleting a primary takes the secondaries of its subnet.
                prefix = cidr.rsplit(".", 1)[0]
                primary = next(a for a in held if a.startswith(prefix + "."))
                if primary == cidr:
                    held[:] = [a for a in held if not a.startswith(prefix + ".")]
                else:
                    held.remove(cidr)
            return done()
        if args[:2] == ["link", "add"]:
            name, kind = args[2], args[4]
            if name in self.links:
                return done(rc=2, err="RTNETLINK answers: File exists")
            if kind == "bridge":
                self.add_bridge(name)
            else:
                vni, local, underlay = int(args[6]), args[8], args[10]
                if underlay not in self.links or any(
                    link.get("linkinfo", {}).get("info_data", {}).get("id") == vni
                    for link in self.links.values()
                ):
                    return done(rc=2, err="RTNETLINK answers: File exists")
                self.add_vxlan(
                    name, vni, local=local, underlay=underlay,
                    mtu=self.links[underlay]["mtu"] - 50,
                )
            return done()
        if args[:2] == ["link", "del"]:
            if args[2] not in self.links:
                return missing(args[2])
            self.delete_link(args[2])
            return done()
        if args[:2] == ["link", "set"]:
            rest = [a for a in args[2:] if a != "dev"]
            name, key = rest[0], rest[1]
            if name not in self.links:
                return missing(name)
            link = self.links[name]
            if key == "up":
                link["flags"] = ["UP"]
            elif key == "down":
                link["flags"] = []
            elif key == "alias":
                if not rest[2]:  # the kernel rejects an empty netlink alias
                    return done(rc=2, err="RTNETLINK answers: Numerical result out of range")
                link["ifalias"] = rest[2]
            elif key == "mtu":
                data = link.get("linkinfo", {}).get("info_data", {})
                lower = self.links.get(data.get("link"))
                if lower and int(rest[2]) > lower["mtu"] - 50:
                    return done(rc=2, err="Error: mtu greater than device maximum.")
                link["mtu"] = int(rest[2])
            elif key == "master":
                link["master"] = rest[2]
            else:
                raise AssertionError(f"unexpected link setting {argv}")
            return done()
        raise AssertionError(f"unexpected ip command {argv}")

    def _bridge(self, argv, args):
        if args[:1] == ["-j"]:
            entries = [{"mac": m, "dst": d} for m, d in self.fdb.get(args[-1], [])]
            return self._done(argv, json.dumps(entries))
        _, action, mac, _, device, _, dst = args[:7]
        entries = self.fdb.setdefault(device, [])
        if action == "append":
            entries.append((mac, dst))
        elif (mac, dst) in entries:
            entries.remove((mac, dst))
        else:
            return self._done(argv, rc=2, err="RTNETLINK answers: No such file or directory")
        return self._done(argv)

    def _nft(self, argv, args, script):
        if args == ["-f", "-"]:
            staged = {key: list(value) for key, value in self.chains.items()}
            for line in script.splitlines():
                if line and not self._nft_line(staged, line.split()):
                    return self._done(argv, rc=1, err=f"nft error: {line}")
            self.chains = staged
            return self._done(argv)
        words = [a for a in args if a != "-a"]
        if words[:2] == ["list", "chain"]:
            key = tuple(words[2:5])
            if key not in self.chains:
                return self._done(argv, rc=1, err="No such file or directory")
            lines = []
            for rule in self.chains[key]:
                peer = re.search(r'comment "nova-ve peer ([0-9.]+)"', rule)
                if peer:
                    count = self.received.get(peer.group(1), 0)
                    rule = rule.replace(" counter ", f" counter packets {count} bytes 0 ")
                lines.append(f"    {rule} # handle {len(lines) + 1}")
            return self._done(argv, "\n".join(lines))
        if words[:2] == ["list", "table"]:
            found = [k[2] for k in self.chains if k[:2] == (words[2], words[3])]
            return self._done(argv, "".join(f"  chain {name} {{\n" for name in found))
        if words[:2] == ["delete", "table"]:
            return self._done(argv)
        if self._nft_line(self.chains, words):
            return self._done(argv)
        return self._done(argv, rc=1, err="nft error")

    @staticmethod
    def _nft_line(chains, words):
        verb, what = words[0], words[1]
        if what == "table":
            return verb in {"add", "delete"}
        key = tuple(words[2:5])
        if what == "chain" and verb == "add":
            chains.setdefault(key, [])
        elif key not in chains:
            return False
        elif what == "chain" and verb == "flush":
            chains[key] = []
        elif what == "chain" and verb == "delete":
            del chains[key]
        elif what == "rule" and verb == "add":
            chains[key].append(" ".join(words[5:]))
        else:
            return False
        return True


def install(helper, monkeypatch, tmp_path):
    """Point a loaded helper module at a fresh fake kernel."""
    for name, path in (
        ("OVERLAY_STATE_DIR", tmp_path / "fence" / "overlay"),
        ("IPV4_CONF_ROOT", tmp_path / "ipv4-conf"),
        ("IPV6_CONF_ROOT", tmp_path / "ipv6-conf"),
        ("SYSFS_NET_ROOT", tmp_path / "sysfs-net"),
        ("OVERLAY_TRUST_PATH", tmp_path / "overlay-trust.json"),
    ):
        monkeypatch.setattr(helper, name, path)
    (tmp_path / "fence").mkdir(exist_ok=True)
    kernel = FakeKernel(helper)
    monkeypatch.setattr(helper, "IP_BIN", "ip")
    monkeypatch.setattr(helper, "BRIDGE_BIN", "bridge")
    monkeypatch.setattr(helper, "NFT_BIN", "nft")
    monkeypatch.setattr(
        helper, "_clear_alias", lambda name: kernel.links[name].pop("ifalias", None)
    )
    monkeypatch.setattr(helper, "_run_capture", kernel.run)
    monkeypatch.setattr(helper, "_run", lambda argv: kernel.run(argv).returncode)
    monkeypatch.setattr(
        helper, "_run_input", lambda argv, text: kernel.run(argv, text).returncode
    )

    # Process handling of dnsmasq has its own tests; here a server is a name.
    def stop(bridge):
        if kernel.fail_on == "dnsmasq-stop":
            return False
        kernel.servers.discard(bridge)
        return True

    def replace(bridge, gateway, start, end, no_router, executable, uids, *, dhcp_hosts=()):
        kernel.mutations.append(["dnsmasq", bridge])
        conf = helper._dnsmasq_paths(bridge)[0]
        conf.parent.mkdir(parents=True, exist_ok=True)
        link = kernel.links.get(bridge, {})
        advertised = (
            f"dhcp-option=26,{link['mtu']}\n"
            if link.get("ifalias") and link.get("mtu", 1500) < 1500 else ""
        )
        conf.write_text(f"interface={bridge}\n{advertised}")
        kernel.servers.add(bridge)
        print(4321)
        return 0

    monkeypatch.setattr(helper, "_dnsmasq_stop_bridge", stop)
    monkeypatch.setattr(helper, "_dnsmasq_replace", replace)
    monkeypatch.setattr(helper, "_remove_pidfiles", lambda bridge: True)
    monkeypatch.setattr(helper, "_ensure_dnsmasq_root", lambda: None)
    monkeypatch.setattr(helper, "_check_dnsmasq_root", lambda bridge=None: None)
    monkeypatch.setattr(helper, "_require_dnsmasq_pidfds", lambda: None)
    monkeypatch.setattr(helper, "_dnsmasq_executable", lambda: tmp_path / "dnsmasq")
    monkeypatch.setattr(helper, "_dnsmasq_uids", lambda: set())
    monkeypatch.setattr(
        helper, "_dnsmasq_config_arguments", lambda bridge, **_: {bridge.encode()}
    )
    monkeypatch.setattr(
        helper, "_dnsmasq_candidates",
        lambda wanted: [4321] if {s.encode() for s in kernel.servers} & wanted else [],
    )
    return kernel
