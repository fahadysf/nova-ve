#!/usr/bin/env python3
# Copyright (c) 2026 Fahad Yousuf <fahadysf@gmail.com>
# SPDX-License-Identifier: Apache-2.0
"""Generate the Bridge-Cloud netplan YAML for a list of physical
interfaces.

Usage::

    nova-ve-netplan-gen.py eth0 [eth1 ...] [options]

Without ``--migrate-from`` the bridge defaults to ``dhcp4: true`` /
``dhcp6: false`` — the original behaviour for fresh hosts where the
parent NIC was DHCP.

With ``--migrate-from <dir>`` + one ``--iface-mac eth0:<MAC>`` per arg,
the generator inspects the source netplan(s) under ``<dir>``, finds the
ethernet stanza whose ``match.macaddress`` matches each MAC, and copies
the L3 fields (``addresses``, ``routes``, ``nameservers``, ``gateway4``,
``gateway6``, ``mtu``, ``dhcp4``, ``dhcp6``) onto the corresponding
``br-ethN`` bridge stanza.  The parent ``ethernets.ethN`` stanza always
stays ``dhcp4: false`` / ``dhcp6: false`` so the link role is just to
slave into the bridge.

Round-trips through ``yaml.safe_load`` / ``yaml.safe_dump``
byte-identical when ``--migrate-from`` is not used (per AC3-ci in
.omc/plans/bridge-cloud-feature.md §3).
"""

from __future__ import annotations

import argparse
import pathlib
import re
import sys
from typing import Any, Dict, Iterable, List, Optional


_IFACE_RE = re.compile(r"\Aeth[0-9]+\Z")
_MAC_RE = re.compile(r"\A[0-9a-fA-F]{2}(:[0-9a-fA-F]{2}){5}\Z")

# Fields to copy from the source ethernet stanza onto the bridge stanza
# when ``--migrate-from`` is used.  Listed fields are netplan v2's
# canonical names for L3 / link properties.
_L3_FIELDS = (
    "dhcp4",
    "dhcp6",
    "addresses",
    "routes",
    "routing-policy",
    "nameservers",
    "gateway4",
    "gateway6",
    "mtu",
    "accept-ra",
    "dhcp4-overrides",
    "dhcp6-overrides",
)


def _load_yaml(path: pathlib.Path) -> Optional[Dict[str, Any]]:
    try:
        import yaml
    except ImportError as exc:  # pragma: no cover
        raise SystemExit("PyYAML missing — install python3-yaml") from exc
    try:
        with path.open() as fh:
            data = yaml.safe_load(fh)
    except (OSError, yaml.YAMLError):
        return None
    return data if isinstance(data, dict) else None


def _normalise_mac(value: Optional[str]) -> str:
    if not isinstance(value, str):
        return ""
    return value.strip().lower()


def _find_source_ethernet_by_mac(
    source_files: Iterable[pathlib.Path],
    mac: str,
    orig_name: Optional[str] = None,
) -> Optional[Dict[str, Any]]:
    """Search the source netplan files for an ethernet whose
    ``match.macaddress`` matches ``mac``, falling back to matching the
    original interface name (stanza key or ``set-name``) when
    ``match.macaddress`` is absent (e.g. Ubuntu Server subiquity static
    netplans).  Returns the stanza dict or None.
    """
    mac_norm = _normalise_mac(mac)
    orig_norm = orig_name.strip() if isinstance(orig_name, str) else ""
    fallback_stanza: Optional[Dict[str, Any]] = None
    for path in source_files:
        data = _load_yaml(path)
        if not data:
            continue
        ethernets = (data.get("network") or {}).get("ethernets") or {}
        if not isinstance(ethernets, dict):
            continue
        for name, stanza in ethernets.items():
            if not isinstance(stanza, dict):
                continue
            match_block = stanza.get("match")
            stanza_mac = (
                _normalise_mac(match_block.get("macaddress"))
                if isinstance(match_block, dict)
                else ""
            )
            if mac_norm and stanza_mac == mac_norm:
                return stanza
            if orig_norm and not stanza_mac and fallback_stanza is None:
                set_name = stanza.get("set-name")
                if name == orig_norm or (isinstance(set_name, str) and set_name.strip() == orig_norm):
                    fallback_stanza = stanza
    return fallback_stanza


def prune_selected_ethernets(
    netplan_dir: pathlib.Path,
    *,
    macs: Iterable[str],
    orig_names: Iterable[str],
) -> List[pathlib.Path]:
    """Remove only the selected ethernet stanzas from existing netplan YAML
    files in ``netplan_dir`` (used by subset Bridge-Cloud selection so
    unselected/management interfaces keep their existing netplan untouched).

    Returns the list of modified or removed file paths.
    """
    mac_set = {_normalise_mac(m) for m in macs if _normalise_mac(m)}
    orig_set = {o.strip() for o in orig_names if isinstance(o, str) and o.strip()}
    touched: List[pathlib.Path] = []
    if not netplan_dir.is_dir() or (not mac_set and not orig_set):
        return touched

    for path in sorted(netplan_dir.glob("*.yaml")):
        if path.name in ("50-nova-ve-transitional.yaml", "60-nova-ve-bridge-cloud.yaml"):
            continue
        if path.is_symlink():
            continue
        data = _load_yaml(path)
        if not data:
            continue
        network = data.get("network")
        if not isinstance(network, dict):
            continue
        ethernets = network.get("ethernets")
        if not isinstance(ethernets, dict):
            continue

        to_remove: List[str] = []
        for name, stanza in ethernets.items():
            if not isinstance(stanza, dict):
                continue
            match_block = stanza.get("match")
            stanza_mac = (
                _normalise_mac(match_block.get("macaddress"))
                if isinstance(match_block, dict)
                else ""
            )
            set_name = stanza.get("set-name")
            set_name_norm = set_name.strip() if isinstance(set_name, str) else ""
            if stanza_mac and stanza_mac in mac_set:
                to_remove.append(name)
            elif not stanza_mac and (name in orig_set or (set_name_norm and set_name_norm in orig_set)):
                to_remove.append(name)

        if not to_remove:
            continue

        for name in to_remove:
            ethernets.pop(name, None)

        other_sections = [
            k for k, v in network.items()
            if k not in ("version", "renderer", "ethernets") and v
        ]
        if not ethernets and not other_sections:
            path.unlink()
        else:
            if not ethernets:
                network.pop("ethernets", None)
            path.write_text(render_yaml(data))
            try:
                path.chmod(0o600)
            except OSError:
                pass
        touched.append(path)
    return touched


def build_transitional_config(
    ifaces: List[str],
    *,
    mac_map: Dict[str, str],
    orig_map: Optional[Dict[str, str]] = None,
    migrate_from: Optional[pathlib.Path] = None,
) -> Dict[str, Any]:
    """Phase B transitional netplan: NO bridges yet.

    Each ``ethN`` gets the L3 config from the MAC- or name-matched source
    ethernet (so static IPs survive the rename), with a ``match`` block
    pinning by MAC.  Used between Phase B reboot and Phase C apply.
    """
    source_files: List[pathlib.Path] = []
    if migrate_from is not None and migrate_from.exists():
        if migrate_from.is_dir():
            source_files = sorted(migrate_from.glob("*.yaml"))
        elif migrate_from.is_file():
            source_files = [migrate_from]

    ethernets: Dict[str, Dict[str, Any]] = {}
    for iface in ifaces:
        mac = mac_map.get(iface, "")
        orig = (orig_map or {}).get(iface)
        stanza: Dict[str, Any] = {"match": {"macaddress": mac}} if mac else {}
        copied_from_source = False
        if source_files and (mac or orig):
            src = _find_source_ethernet_by_mac(source_files, mac, orig_name=orig)
            if src:
                for field in _L3_FIELDS:
                    if field in src:
                        stanza[field] = src[field]
                copied_from_source = True
        if not copied_from_source:
            stanza.setdefault("dhcp4", True)
            stanza.setdefault("dhcp6", False)
        has_addr = (
            stanza.get("dhcp4")
            or stanza.get("dhcp6")
            or stanza.get("addresses")
        )
        if not has_addr:
            stanza["dhcp4"] = True
            stanza["dhcp6"] = False
        ethernets[iface] = stanza

    return {
        "network": {
            "version": 2,
            "renderer": "networkd",
            "ethernets": ethernets,
        }
    }


def build_config(
    ifaces: List[str],
    *,
    mac_map: Optional[Dict[str, str]] = None,
    orig_map: Optional[Dict[str, str]] = None,
    migrate_from: Optional[pathlib.Path] = None,
) -> Dict[str, Any]:
    """Build the netplan v2 structure for ``ifaces``.

    When ``mac_map`` (or ``orig_map``) and ``migrate_from`` are provided,
    each bridge stanza inherits L3 fields from the source ethernet stanza
    identified by MAC or original interface name.  When source data is
    missing or doesn't match, the bridge falls back to ``dhcp4: true``.
    """
    source_files: List[pathlib.Path] = []
    if migrate_from is not None and migrate_from.exists():
        if migrate_from.is_dir():
            source_files = sorted(migrate_from.glob("*.yaml"))
        elif migrate_from.is_file():
            source_files = [migrate_from]

    bridges: Dict[str, Dict[str, Any]] = {}
    for iface in ifaces:
        bridge_name = f"br-{iface}"
        bridge_cfg: Dict[str, Any] = {
            "interfaces": [iface],
            "parameters": {"stp": False, "forward-delay": 0},
        }
        # Pin the bridge MAC to the parent NIC's MAC.  Without this Linux
        # generates a random locally-administered MAC for the bridge, which
        # (a) varies as veth slaves are added/removed and (b) breaks
        # VMware VDS MAC-Learning + upstream firewall IP-MAC bindings that
        # were established against the vNIC's burnt-in MAC.  See
        # .omc/plans/bridge-cloud-feature.md "VDS MAC pinning".
        if mac_map and iface in mac_map:
            bridge_cfg["macaddress"] = mac_map[iface]
        applied_from_source = False
        mac = (mac_map or {}).get(iface, "")
        orig = (orig_map or {}).get(iface)
        if source_files and (mac or orig):
            stanza = _find_source_ethernet_by_mac(source_files, mac, orig_name=orig)
            if stanza:
                for field in _L3_FIELDS:
                    if field in stanza:
                        bridge_cfg[field] = stanza[field]
                applied_from_source = True
        if not applied_from_source:
            bridge_cfg.setdefault("dhcp4", True)
            bridge_cfg.setdefault("dhcp6", False)
        else:
            # Make sure the bridge has at least one address source.  If
            # the source stanza had neither dhcp nor addresses, fall
            # back to dhcp4 so the host isn't left orphaned.
            has_addr = (
                bridge_cfg.get("dhcp4")
                or bridge_cfg.get("dhcp6")
                or bridge_cfg.get("addresses")
            )
            if not has_addr:
                bridge_cfg["dhcp4"] = True
                bridge_cfg["dhcp6"] = False
        bridges[bridge_name] = bridge_cfg

    return {
        "network": {
            "version": 2,
            "renderer": "networkd",
            "ethernets": {
                iface: {"dhcp4": False, "dhcp6": False} for iface in ifaces
            },
            "bridges": bridges,
        }
    }


def render_yaml(config: Dict[str, Any]) -> str:
    try:
        import yaml
    except ImportError as exc:  # pragma: no cover
        raise SystemExit(
            "PyYAML missing — install python3-yaml before running this script"
        ) from exc
    return yaml.safe_dump(config, sort_keys=False, default_flow_style=False)


def _parse_iface_mac_pairs(values: List[str]) -> Dict[str, str]:
    out: Dict[str, str] = {}
    for raw in values or []:
        if ":" not in raw:
            raise SystemExit(f"--iface-mac expects 'ethN:<MAC>': {raw!r}")
        iface, mac = raw.split(":", 1)
        iface = iface.strip()
        mac = mac.strip()
        if not _IFACE_RE.match(iface):
            raise SystemExit(f"--iface-mac: invalid iface name {iface!r}")
        if not _MAC_RE.match(mac):
            raise SystemExit(f"--iface-mac: invalid MAC {mac!r}")
        out[iface] = mac
    return out


def _parse_iface_orig_pairs(values: List[str]) -> Dict[str, str]:
    out: Dict[str, str] = {}
    for raw in values or []:
        if ":" not in raw:
            raise SystemExit(f"--iface-orig expects 'ethN:<orig_iface>': {raw!r}")
        iface, orig = raw.split(":", 1)
        iface = iface.strip()
        orig = orig.strip()
        if not _IFACE_RE.match(iface):
            raise SystemExit(f"--iface-orig: invalid iface name {iface!r}")
        if not orig or any(ch.isspace() for ch in orig):
            raise SystemExit(f"--iface-orig: invalid original iface name {orig!r}")
        out[iface] = orig
    return out


def main(argv: List[str]) -> int:
    parser = argparse.ArgumentParser(prog="nova-ve-netplan-gen.py")
    parser.add_argument("ifaces", nargs="+", help="physical iface names (eth0, eth1, ...)")
    parser.add_argument(
        "--out",
        default="/etc/netplan/60-nova-ve-bridge-cloud.yaml",
        help="output path (set to '-' to write to stdout)",
    )
    parser.add_argument(
        "--print",
        action="store_true",
        help="print the YAML to stdout in addition to writing",
    )
    parser.add_argument(
        "--migrate-from",
        type=pathlib.Path,
        default=None,
        help="copy L3 config (addresses/routes/nameservers/dhcp4/etc.) "
        "from each MAC- or name-matched ethernet in this netplan dir/file onto "
        "the corresponding br-ethN bridge",
    )
    parser.add_argument(
        "--iface-mac",
        action="append",
        default=[],
        help="ethN:<MAC> pair for --migrate-from lookups (repeatable)",
    )
    parser.add_argument(
        "--iface-orig",
        action="append",
        default=[],
        help="ethN:<orig_iface> pair for name-based --migrate-from fallback (repeatable)",
    )
    parser.add_argument(
        "--transitional",
        action="store_true",
        help="emit ethernet-only netplan (no bridges) — used by Phase B "
        "to keep the host reachable across the rename reboot",
    )
    parser.add_argument(
        "--prune-dir",
        type=pathlib.Path,
        default=None,
        help="remove only the MAC/orig-matched ethernet stanzas from *.yaml "
        "in this directory (used by subset Bridge-Cloud selection)",
    )
    args = parser.parse_args(argv)

    bad = [i for i in args.ifaces if not _IFACE_RE.match(i)]
    if bad:
        sys.stderr.write(f"invalid iface name(s): {bad!r} (expected ^eth[0-9]+$)\n")
        return 2

    mac_map = _parse_iface_mac_pairs(args.iface_mac)
    orig_map = _parse_iface_orig_pairs(args.iface_orig)
    if args.prune_dir is not None:
        prune_selected_ethernets(
            args.prune_dir,
            macs=mac_map.values(),
            orig_names=orig_map.values(),
        )
        return 0
    if args.transitional:
        if not mac_map:
            sys.stderr.write("--transitional requires at least one --iface-mac pair\n")
            return 2
        config = build_transitional_config(
            args.ifaces, mac_map=mac_map, orig_map=orig_map, migrate_from=args.migrate_from
        )
    else:
        config = build_config(
            args.ifaces, mac_map=mac_map, orig_map=orig_map, migrate_from=args.migrate_from
        )
    body = render_yaml(config)

    if args.out == "-":
        sys.stdout.write(body)
        return 0
    out = pathlib.Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(body)
    try:
        out.chmod(0o600)
    except OSError as exc:  # pragma: no cover
        sys.stderr.write(f"chmod 0600 {out} failed: {exc}\n")
        return 1
    if args.print:
        sys.stdout.write(body)
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
