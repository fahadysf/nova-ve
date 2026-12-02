#!/usr/bin/env python3
# Copyright (c) 2026 Fahad Yousuf <fahadysf@gmail.com>
# SPDX-License-Identifier: Apache-2.0
"""Prepare a pre-installed VyOS qcow2 image so its first NIC is ``eth0``.

A VyOS disk that was installed on another machine carries that machine's
interface naming state inside the root filesystem:

* ``/boot/<version>/rw/opt/vyatta/etc/config/interface-mapping.json`` reserves
  ``eth0`` for the MAC address of the NIC the installer ran with, so every node
  booted from the image names its first NIC ``eth1``.
* Older releases also persist ``hw-id <mac>`` lines under
  ``interfaces { ethernet ethX { ... } }`` in ``config.boot``, which pins names
  the same way.

This tool copies SOURCE to a NEW image directory with both removed.  It never
modifies SOURCE: nova-ve node disks are qcow2 overlays backed by the base image
by path, so editing a base image in place would corrupt every node built from it.

Python 3 standard library only; needs ``qemu-img`` (qemu-utils), ``sfdisk``
(fdisk; util-linux on older releases) and ``debugfs`` (e2fsprogs).
"""

from __future__ import annotations

import argparse
import glob
import grp
import json
import os
import pwd
import re
import shutil
import subprocess
import sys
import tempfile
from dataclasses import dataclass, field

REQUIRED_TOOLS = {
    "qemu-img": "qemu-utils",
    "sfdisk": "fdisk",
    "debugfs": "e2fsprogs",
}
EXTRA_PATH = ("/sbin", "/usr/sbin", "/usr/local/sbin")
CONFIG_SUBPATH = "rw/opt/vyatta/etc/config"
FLAT_CONFIG_DIRS = ("/opt/vyatta/etc/config", "/config")
MAPPING_NAME = "interface-mapping.json"
CONFIG_NAME = "config.boot"
HW_ID_RE = re.compile(rb"^[ \t]*hw-id[ \t]+\S+[ \t]*$")
LS_P_RE = re.compile(r"^/(\d+)/(\d+)/(\d+)/(\d+)/(.*)/(\d*)/$")
STAT_MODE_RE = re.compile(r"Mode:\s+([0-7]+)")
STAT_OWNER_RE = re.compile(r"User:\s+(\d+)\s+Group:\s+(\d+)")
EXTENDED_DOS_TYPES = {"5", "f", "85"}
S_IFMT = 0o170000
S_IFDIR = 0o040000
S_IFREG = 0o100000


class PrepareError(Exception):
    """A user-facing failure; main() prints it and exits 1."""


@dataclass(frozen=True)
class DirEntry:
    name: str
    inode: int
    mode: int
    uid: int
    gid: int

    @property
    def is_dir(self) -> bool:
        return (self.mode & S_IFMT) == S_IFDIR


@dataclass(frozen=True)
class FileMeta:
    perm: int
    uid: int
    gid: int


@dataclass
class ConfigDirInfo:
    path: str
    mapping: bytes | None = None
    config_new: bytes | None = None
    hw_id_lines: list[str] = field(default_factory=list)
    meta: FileMeta | None = None

    @property
    def changed(self) -> bool:
        return self.mapping is not None or self.config_new is not None


# ---------------------------------------------------------------------------
# Pure helpers
# ---------------------------------------------------------------------------


def parse_sfdisk_json(text: str) -> list[tuple[int, int]]:
    """Return ``(start_bytes, size_bytes)`` for each usable partition."""
    table = json.loads(text).get("partitiontable") or {}
    sector = int(table.get("sectorsize") or 512)
    is_dos = table.get("label") == "dos"
    parts: list[tuple[int, int]] = []
    for part in table.get("partitions", []):
        ptype = str(part.get("type", "")).lower().removeprefix("0x")
        if is_dos and ptype in EXTENDED_DOS_TYPES:
            continue  # extended container; its logical partitions are listed too
        if part.get("start") is None or part.get("size") is None:
            continue
        parts.append((int(part["start"]) * sector, int(part["size"]) * sector))
    return parts


def parse_ls_p(text: str) -> list[DirEntry]:
    """Parse ``debugfs ls -p`` output (``/inode/mode/uid/gid/name/size/``)."""
    entries: list[DirEntry] = []
    for line in text.splitlines():
        match = LS_P_RE.match(line)
        if not match:
            continue
        inode, mode, uid, gid, name, _size = match.groups()
        if name in (".", ".."):
            continue
        entries.append(DirEntry(name, int(inode), int(mode, 8), int(uid), int(gid)))
    return entries


def parse_stat(text: str) -> FileMeta:
    """Parse permission bits, uid and gid from ``debugfs stat`` output."""
    mode = STAT_MODE_RE.search(text)
    owner = STAT_OWNER_RE.search(text)
    if not mode or not owner:
        raise PrepareError("could not parse debugfs stat output")
    return FileMeta(int(mode.group(1), 8) & 0o7777, int(owner.group(1)), int(owner.group(2)))


def strip_hw_ids(data: bytes) -> tuple[bytes, list[str]]:
    """Drop ``hw-id <mac>`` lines; every other byte is kept as is."""
    kept: list[bytes] = []
    removed: list[str] = []
    for line in data.splitlines(keepends=True):
        if HW_ID_RE.match(line.rstrip(b"\r\n")):
            removed.append(line.decode("utf-8", "replace").strip())
        else:
            kept.append(line)
    return b"".join(kept), removed


def debugfs_quote(arg: str) -> str:
    if "\n" in arg or "\r" in arg:
        raise PrepareError(f"unsupported character in path: {arg!r}")
    return '"' + arg.replace('"', '""') + '"'


def build_debugfs_commands(
    items: list[tuple[ConfigDirInfo, str | None]],
) -> list[str]:
    """Build the ``debugfs -w -f`` script for one partition.

    ``items`` pairs each changed config dir with the host path of its cleaned
    ``config.boot`` (or None when only the mapping file is removed).  Each
    block ``cd``s into the directory first so ``write`` gets a bare file name.
    """
    commands: list[str] = []
    for info, local_config in items:
        commands.append(f"cd {debugfs_quote(info.path)}")
        if info.mapping is not None:
            commands.append(f"rm {debugfs_quote(MAPPING_NAME)}")
        if info.config_new is not None:
            if local_config is None or info.meta is None:
                raise PrepareError(f"missing replacement config.boot for {info.path}")
            name = debugfs_quote(CONFIG_NAME)
            commands.append(f"rm {name}")
            commands.append(f"write {debugfs_quote(local_config)} {name}")
            commands.append(f"sif {name} uid {info.meta.uid}")
            commands.append(f"sif {name} gid {info.meta.gid}")
            commands.append(f"sif {name} mode 0{S_IFREG | info.meta.perm:o}")
    return commands


# ---------------------------------------------------------------------------
# Subprocess + debugfs access
# ---------------------------------------------------------------------------


def find_tool(name: str) -> str | None:
    path = os.pathsep.join([os.environ.get("PATH", os.defpath), *EXTRA_PATH])
    return shutil.which(name, path=path)


def _tool(name: str) -> str:
    return find_tool(name) or name


def run(cmd: list[str], *, check: bool = True) -> subprocess.CompletedProcess:
    proc = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, check=False)
    if check and proc.returncode != 0:
        detail = proc.stderr.decode("utf-8", "replace").strip()
        raise PrepareError(f"{os.path.basename(cmd[0])} failed (exit {proc.returncode}): {detail}")
    return proc


def check_tools() -> None:
    missing = {name: pkg for name, pkg in REQUIRED_TOOLS.items() if not find_tool(name)}
    if missing:
        listing = ", ".join(f"{name} (package {pkg})" for name, pkg in missing.items())
        raise PrepareError(f"missing required tool(s): {listing}")


def _debugfs(raw: str, offset: int, command: str, *, write: bool = False) -> bytes:
    flags = ["-w"] if write else []
    cmd = [_tool("debugfs"), *flags, "-R", command, f"{raw}?offset={offset}"]
    return run(cmd, check=False).stdout


def list_dir(raw: str, offset: int, path: str) -> list[DirEntry]:
    out = _debugfs(raw, offset, f"ls -p {debugfs_quote(path)}")
    return parse_ls_p(out.decode("utf-8", "replace"))


def read_file(raw: str, offset: int, path: str) -> bytes:
    return _debugfs(raw, offset, f"cat {debugfs_quote(path)}")


def inspect_partition(raw: str, offset: int) -> list[ConfigDirInfo]:
    """Find VyOS config dirs in the filesystem at ``offset`` and note what to change."""
    candidates = [
        f"/boot/{entry.name}/{CONFIG_SUBPATH}"
        for entry in list_dir(raw, offset, "/boot")
        if entry.is_dir
    ]
    candidates.extend(FLAT_CONFIG_DIRS)
    found: list[ConfigDirInfo] = []
    for path in candidates:
        names = {entry.name for entry in list_dir(raw, offset, path) if not entry.is_dir}
        if MAPPING_NAME not in names and CONFIG_NAME not in names:
            continue
        info = ConfigDirInfo(path)
        if MAPPING_NAME in names:
            info.mapping = read_file(raw, offset, f"{path}/{MAPPING_NAME}")
        if CONFIG_NAME in names:
            config = f"{path}/{CONFIG_NAME}"
            data = read_file(raw, offset, config)
            cleaned, removed = strip_hw_ids(data)
            if removed:
                stat = _debugfs(raw, offset, f"stat {debugfs_quote(config)}")
                info.meta = parse_stat(stat.decode("utf-8", "replace"))
                info.config_new = cleaned
                info.hw_id_lines = removed
        found.append(info)
    return found


def apply_partition(raw: str, offset: int, infos: list[ConfigDirInfo], workdir: str, tag: str) -> None:
    items: list[tuple[ConfigDirInfo, str | None]] = []
    for index, info in enumerate(i for i in infos if i.changed):
        local = None
        if info.config_new is not None:
            local = os.path.join(workdir, f"config-{tag}-{index}.boot")
            with open(local, "wb") as handle:
                handle.write(info.config_new)
        items.append((info, local))
    cmdfile = os.path.join(workdir, f"debugfs-{tag}.cmd")
    with open(cmdfile, "w", encoding="utf-8") as handle:
        handle.write("\n".join(build_debugfs_commands(items)) + "\n")
    run([_tool("debugfs"), "-w", "-f", cmdfile, f"{raw}?offset={offset}"], check=False)


def verify_partition(raw: str, offset: int, infos: list[ConfigDirInfo]) -> None:
    for info in infos:
        names = {entry.name for entry in list_dir(raw, offset, info.path)}
        if MAPPING_NAME in names:
            raise PrepareError(f"verification failed: {info.path}/{MAPPING_NAME} is still present")
        if CONFIG_NAME in names:
            data = read_file(raw, offset, f"{info.path}/{CONFIG_NAME}")
            if strip_hw_ids(data)[1]:
                raise PrepareError(f"verification failed: hw-id lines remain in {info.path}/{CONFIG_NAME}")
            if not data and info.config_new:
                raise PrepareError(f"verification failed: {info.path}/{CONFIG_NAME} is empty")


# ---------------------------------------------------------------------------
# Source / owner handling
# ---------------------------------------------------------------------------


def resolve_source(source: str) -> str:
    if os.path.isdir(source):
        matches = sorted(glob.glob(os.path.join(source, "*.qcow2")))
        if len(matches) != 1:
            raise PrepareError(f"{source} must contain exactly one *.qcow2 (found {len(matches)})")
        return matches[0]
    if os.path.isfile(source):
        return source
    raise PrepareError(f"source not found: {source}")


def resolve_owner(spec: str | None, source_dir: str) -> tuple[int, int]:
    if spec is None:
        st = os.stat(source_dir)
        return st.st_uid, st.st_gid
    user, _, group = spec.partition(":")
    try:
        if user.isdigit():
            uid = int(user)
            try:
                primary = pwd.getpwuid(uid).pw_gid
            except KeyError:
                primary = uid
        else:
            entry = pwd.getpwnam(user)
            uid, primary = entry.pw_uid, entry.pw_gid
        if not group:
            gid = primary
        elif group.isdigit():
            gid = int(group)
        else:
            gid = grp.getgrnam(group).gr_gid
    except KeyError as exc:
        raise PrepareError(f"unknown user or group in --owner {spec!r}: {exc}") from None
    return uid, gid


def apply_owner(paths: list[str], uid: int, gid: int) -> None:
    if (uid, gid) == (os.getuid(), os.getgid()):
        return
    if os.geteuid() != 0:
        print(f"[prepare-vyos] not root: leaving ownership as is (wanted {uid}:{gid})", file=sys.stderr)
        return
    for path in paths:
        os.chown(path, uid, gid)


# ---------------------------------------------------------------------------
# Main flow
# ---------------------------------------------------------------------------


def _partitions(raw: str) -> list[tuple[int, int]]:
    proc = run([_tool("sfdisk"), "-J", raw], check=False)
    if proc.returncode == 0:
        parts = parse_sfdisk_json(proc.stdout.decode("utf-8", "replace"))
        if parts:
            return parts
    return [(0, os.path.getsize(raw))]  # no partition table: filesystem on the bare disk


def _report(plans: list[tuple[int, list[ConfigDirInfo]]], dry_run: bool) -> bool:
    verb = "would remove" if dry_run else "removing"
    any_change = False
    for offset, infos in plans:
        for info in infos:
            print(f"[prepare-vyos] partition at byte offset {offset}: {info.path}")
            if info.mapping is not None:
                any_change = True
                text = info.mapping.decode("utf-8", "replace").strip()
                print(f"[prepare-vyos]   {verb} {MAPPING_NAME}: {text}")
            if info.hw_id_lines:
                any_change = True
                print(f"[prepare-vyos]   {verb} {len(info.hw_id_lines)} hw-id line(s) from {CONFIG_NAME}:")
                for line in info.hw_id_lines:
                    print(f"[prepare-vyos]     {line}")
            if not info.changed:
                print("[prepare-vyos]   nothing to change")
    return any_change


def prepare(source: str, dest: str, *, dry_run: bool, owner: str | None) -> int:
    src = resolve_source(source)
    dest = os.path.abspath(dest)
    if os.path.lexists(dest):
        raise PrepareError(f"destination already exists: {dest}")
    parent = os.path.dirname(dest)
    if not os.path.isdir(parent):
        raise PrepareError(f"destination parent directory does not exist: {parent}")
    check_tools()
    uid, gid = resolve_owner(owner, os.path.dirname(os.path.abspath(src)))

    workdir = tempfile.mkdtemp(prefix=".prepare-vyos-", dir=parent)
    try:
        raw = os.path.join(workdir, "disk.raw")
        print(f"[prepare-vyos] reading {src}")
        run([_tool("qemu-img"), "convert", "-O", "raw", src, raw])

        plans = []
        for offset, _size in _partitions(raw):
            infos = inspect_partition(raw, offset)
            if infos:
                plans.append((offset, infos))
        if not plans:
            raise PrepareError(f"no VyOS configuration found in {src}")

        any_change = _report(plans, dry_run)
        if dry_run:
            print("[prepare-vyos] dry run: nothing written")
            return 0

        for offset, infos in plans:
            if any(info.changed for info in infos):
                apply_partition(raw, offset, infos, workdir, str(offset))
        for offset, infos in plans:
            verify_partition(raw, offset, infos)

        stage = os.path.join(workdir, "out")
        os.mkdir(stage)
        os.chmod(stage, 0o755)
        out_file = os.path.join(stage, os.path.basename(src))
        print("[prepare-vyos] writing qcow2")
        run([_tool("qemu-img"), "convert", "-O", "qcow2", raw, out_file])
        os.chmod(out_file, 0o644)
        apply_owner([out_file, stage], uid, gid)
        if os.path.lexists(dest):
            raise PrepareError(f"destination appeared meanwhile: {dest}")
        os.rename(stage, dest)
    finally:
        shutil.rmtree(workdir, ignore_errors=True)

    print(f"[prepare-vyos] {'cleaned' if any_change else 'image was already clean; copied unchanged'}: {dest}")
    print(f"[prepare-vyos] source left untouched: {src}")
    print(
        "[prepare-vyos] existing nodes keep their own interface names until wiped; "
        "point new nodes at the new image."
    )
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="prepare-vyos-image.py",
        description=(
            "Copy a pre-installed VyOS qcow2 image to a new image directory with the "
            "stale interface naming state removed, so the first NIC is eth0. SOURCE is "
            "never modified."
        ),
        epilog=(
            "The basename of DEST_DIR becomes the image name; start it with 'vyos-' "
            "(for example vyos-2026.01.01-clean) so the built-in VyOS template matches it."
        ),
    )
    parser.add_argument("source", metavar="SOURCE", help="a qcow2 file, or an image directory holding exactly one *.qcow2")
    parser.add_argument("dest_dir", metavar="DEST_DIR", help="new image directory; must not exist")
    parser.add_argument("--dry-run", action="store_true", help="report what would change; create nothing")
    parser.add_argument(
        "--owner",
        metavar="USER[:GROUP]",
        help="owner of the new directory and file (default: owner of SOURCE's directory)",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        return prepare(args.source, args.dest_dir, dry_run=args.dry_run, owner=args.owner)
    except PrepareError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
