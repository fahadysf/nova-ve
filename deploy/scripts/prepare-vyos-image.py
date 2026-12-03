#!/usr/bin/env python3
# Copyright (c) 2026 Fahad Yousuf <fahadysf@gmail.com>
# SPDX-License-Identifier: Apache-2.0
"""Prepare a pre-installed VyOS qcow2 image so its first NIC is ``eth0``.

A VyOS disk that was installed on another machine carries that machine's
interface naming state inside the root filesystem:

* ``/boot/<version>/rw/opt/vyatta/etc/config/interface-mapping.json`` reserves
  ``eth0`` for the MAC address of the NIC the installer ran with, so every node
  booted from the image names its first NIC ``eth1``.
* Older releases also persist ``hw-id <mac>`` lines (typically inside
  ``interfaces { ethernet ethX { ... } }``) in ``config.boot``, which pin names
  the same way.  Every ``hw-id`` line in the file is removed, and each removal
  is printed.

This tool copies SOURCE to a NEW image directory with both removed.  It never
modifies SOURCE: nova-ve node disks are qcow2 overlays backed by the base image
by path, so editing a base image in place would corrupt every node built from it.

Run it as the owner of the image directory (for example
``sudo -u nova-ve python3 -I deploy/scripts/prepare-vyos-image.py SOURCE DEST_DIR``);
root is refused, because a script that reads and writes user-controlled paths
as root can be steered elsewhere.  DEST_DIR's parent must be owned by the user
running the tool and must not be group- or world-writable.  SOURCE must be
owned by root or by that user and not be group- or world-writable, so nobody
else can rewrite it (for example to add a backing file) while it is read.
Linux only: SOURCE is opened once and ``qemu-img`` reads that open file through
``/proc/self/fd``; its info is re-checked after the copy.

The image's filesystem must have been shut down cleanly: a journal that needs
recovery is refused rather than replayed (replaying means running e2fsck over
data the image controls).  Every tool runs with a time limit and limits on its
memory and on the size of the files it may write.

Python 3 standard library only; needs ``qemu-img`` (qemu-utils), ``sfdisk``
(fdisk; util-linux on older releases), and ``debugfs`` and ``e2fsck``
(e2fsprogs).
"""

from __future__ import annotations

import argparse
import contextlib
import glob
import json
import os
import re
import resource
import selectors
import shutil
import signal
import stat
import struct
import subprocess
import sys
import tempfile
import time
from dataclasses import dataclass, field

REQUIRED_TOOLS = {
    "qemu-img": "qemu-utils",
    "sfdisk": "fdisk",
    "debugfs": "e2fsprogs",
    "e2fsck": "e2fsprogs",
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
STAT_SIZE_RE = re.compile(r"User:.*?Size:\s+(\d+)")
STAT_LINKS_RE = re.compile(r"Links:\s+(\d+)")
STAT_FLAGS_RE = re.compile(r"Flags:\s+0x([0-9a-fA-F]+)")
FS_BLOCK_COUNT_RE = re.compile(r"^Block count:\s*(\d+)", re.MULTILINE)
FS_BLOCK_SIZE_RE = re.compile(r"^Block size:\s*(\d+)", re.MULTILINE)
EXT2_IMMUTABLE_FL = 0x10
EXT2_APPEND_FL = 0x20
MAX_OUTPUT = 16 << 20  # bytes of stdout or stderr kept from any one tool
MAX_FILE_BYTES = 1 << 20  # config.boot and the mapping file are small
MAX_BOOT_ENTRIES = 256
MAX_CONFIG_DIRS = 16
MAX_PARTITIONS = 16
DEFAULT_MAX_VIRTUAL_SIZE = 64 << 30
NOT_CLEAN_MESSAGE = (
    "The image's filesystem was not shut down cleanly (its journal needs recovery). "
    "Boot the image once and shut it down cleanly, then run this again."
)
DEFAULT_TIMEOUT = 120  # seconds for debugfs, e2fsck, sfdisk and qemu-img info
MEMORY_LIMIT = 1 << 30  # address space for sfdisk, debugfs and e2fsck
QEMU_MEMORY_LIMIT = 4 << 30  # address space for qemu-img
CONVERT_MIN_TIMEOUT = 600  # seconds for a qemu-img convert; longer images get 1 s per 64 MiB
FS_FEATURES_RE = re.compile(r"^Filesystem features:\s*(.*)$", re.MULTILINE)
EXTERNAL_JOURNAL_RE = re.compile(r"^Journal (?:UUID|device):", re.MULTILINE)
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


def parse_ls_p(text: str, keep_dots: bool = False) -> list[DirEntry]:
    """Parse ``debugfs ls -p`` output (``/inode/mode/uid/gid/name/size/``)."""
    entries: list[DirEntry] = []
    for line in text.splitlines():
        match = LS_P_RE.match(line)
        if not match:
            continue
        inode, mode, uid, gid, name, _size = match.groups()
        if name in (".", "..") and not keep_dots:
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


def parse_stat_size(text: str) -> int | None:
    match = STAT_SIZE_RE.search(text)
    return int(match.group(1)) if match else None


def parse_stat_links(text: str) -> int | None:
    match = STAT_LINKS_RE.search(text)
    return int(match.group(1)) if match else None


def journal_is_empty(logdump_text: str) -> bool:
    """True when ``debugfs logdump`` shows a journal with no transactions in it."""
    lines = [line for line in logdump_text.splitlines() if line.strip()]
    return (
        bool(lines)
        and re.match(r"Journal starts at block 0\b", lines[0]) is not None
        and "Found expected sequence" not in logdump_text
    )


def fs_has_journal(stats_text: str) -> bool:
    match = FS_FEATURES_RE.search(stats_text)
    return bool(match) and "has_journal" in match.group(1).split()


def check_rewritable(stat_text: str, path: str) -> None:
    """Refuse to rewrite a file whose xattrs or immutable/append flags the rewrite would lose or hit."""
    flags = STAT_FLAGS_RE.search(stat_text)
    if flags and int(flags.group(1), 16) & (EXT2_IMMUTABLE_FL | EXT2_APPEND_FL):
        raise PrepareError(f"{printable(path)} is immutable or append-only; refusing to rewrite it")
    if "Extended attributes:" in stat_text:
        raise PrepareError(f"{printable(path)} has extended attributes that a rewrite would drop; refusing")


def parse_fs_bytes(stats_text: str) -> int | None:
    """Size of the filesystem (block count times block size) from ``debugfs stats``."""
    count = FS_BLOCK_COUNT_RE.search(stats_text)
    size = FS_BLOCK_SIZE_RE.search(stats_text)
    if not count or not size:
        return None
    return int(count.group(1)) * int(size.group(1))


def parse_size(text: str) -> int:
    """Parse ``123``, ``64G``, ``512M`` ... into bytes (binary multiples)."""
    match = re.fullmatch(r"(\d+)([KMGT]?)", text.strip().upper())
    if not match:
        raise argparse.ArgumentTypeError(f"not a size: {text!r} (examples: 512M, 64G, 2T)")
    return int(match.group(1)) << {"": 0, "K": 10, "M": 20, "G": 30, "T": 40}[match.group(2)]


def check_partitions(parts: list[tuple[int, int]]) -> list[tuple[int, int]]:
    """Refuse an image whose table lists too many, duplicate or overlapping partitions."""
    if len(parts) > MAX_PARTITIONS:
        raise PrepareError(f"the partition table lists {len(parts)} partitions; at most {MAX_PARTITIONS} are accepted")
    ordered = sorted(parts)
    for (start, size), (next_start, _next_size) in zip(ordered, ordered[1:]):
        if next_start < start + size:
            raise PrepareError("the partition table has overlapping or duplicate partitions")
    return ordered


def scaled_timeout(nbytes: int, minimum: int) -> int:
    """Seconds allowed for a tool working through ``nbytes``: ``minimum``, or 1 s per 64 MiB if more."""
    return max(minimum, nbytes // (64 << 20))


def check_qcow2_header(data: bytes) -> None:
    """Refuse a qcow2 whose own header points at other files, before qemu-img is asked about it."""
    if len(data) < 72 or data[:4] != b"QFI\xfb":
        raise PrepareError("source is not a qcow2 image")
    version = struct.unpack(">I", data[4:8])[0]
    if version not in (2, 3):
        raise PrepareError(f"unsupported qcow2 version {version}")
    if struct.unpack(">Q", data[8:16])[0] != 0:
        raise PrepareError("source has a backing file; flatten it first (qemu-img convert -O qcow2)")
    if version == 3:
        if len(data) < 80:
            raise PrepareError("truncated qcow2 header")
        if struct.unpack(">Q", data[72:80])[0] & (1 << 2):
            raise PrepareError("source uses an external data file, which is not supported")


def check_space(
    *,
    scratch_free: int,
    dest_free: int,
    fs_total: int,
    same_fs: bool,
    virtual: int,
    source_bytes: int,
) -> None:
    """Refuse when the scratch copy or the output would not fit with margin.

    The raw copy is sparse, but a crafted image can fill it, so the whole
    virtual size (plus 10%) must be free.  On the same filesystem the images
    must also keep a reserve of the smaller of 5% and 5 GiB.
    """
    need_scratch = virtual + virtual // 10
    need_dest = source_bytes + source_bytes // 10 + (16 << 20)
    if same_fs:
        left = scratch_free - need_scratch - need_dest
        reserve = min(fs_total // 20, 5 << 30)
        if left < reserve:
            raise PrepareError(
                "not enough free space: the scratch copy and the output need "
                f"{(need_scratch + need_dest) >> 20} MiB and would leave less than {reserve >> 20} MiB free"
            )
        return
    if scratch_free < need_scratch:
        raise PrepareError(
            f"not enough free space for the scratch copy: need {need_scratch >> 20} MiB, have {scratch_free >> 20} MiB"
        )
    if dest_free < need_dest:
        raise PrepareError(
            f"not enough free space for the output: need {need_dest >> 20} MiB, have {dest_free >> 20} MiB"
        )


def strip_hw_ids(data: bytes) -> tuple[bytes, list[str]]:
    """Drop every ``hw-id <mac>`` line, wherever it is; every other byte is kept as is."""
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


def printable(data: bytes | str, limit: int = 500) -> str:
    """Quote text from an untrusted image so it cannot inject terminal escapes."""
    text = data.decode("utf-8", "replace") if isinstance(data, bytes) else data
    text = text.strip()
    return ascii(text[:limit]) + ("..." if len(text) > limit else "")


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
                raise PrepareError(f"missing replacement config.boot for {printable(info.path)}")
            name = debugfs_quote(CONFIG_NAME)
            commands.append(f"rm {name}")
            commands.append(f"write {debugfs_quote(local_config)} {name}")
            commands.append(f"sif {name} uid {info.meta.uid}")
            commands.append(f"sif {name} gid {info.meta.gid}")
            commands.append(f"sif {name} mode 0{S_IFREG | info.meta.perm:o}")
    return commands


def fs_needs_recovery(stats_text: str) -> bool:
    """True when ``debugfs stats`` lists ``needs_recovery`` among the features."""
    match = FS_FEATURES_RE.search(stats_text)
    return bool(match) and "needs_recovery" in match.group(1).split()


def fs_has_external_journal(stats_text: str) -> bool:
    """True when ``debugfs stats`` names a journal UUID or device (an external journal)."""
    return bool(EXTERNAL_JOURNAL_RE.search(stats_text))


def validate_image_info(info: dict) -> None:
    """Refuse qcow2 images that read data from files other than themselves."""
    if info.get("format") != "qcow2":
        raise PrepareError(f"source is not a qcow2 image (format: {printable(str(info.get('format')))})")
    specific = (info.get("format-specific") or {}).get("data") or {}
    if info.get("backing-filename") or info.get("full-backing-filename"):
        raise PrepareError("source has a backing file; flatten it first (qemu-img convert -O qcow2)")
    if specific.get("data-file"):
        raise PrepareError("source uses an external data file, which is not supported")


def _shared_tmp_is_safe(path: str) -> bool:
    """A directory others can write to is only safe for scratch files if its sticky bit is set."""
    try:
        st = os.stat(path)
    except OSError:
        return False
    if not stat.S_ISDIR(st.st_mode):
        return False
    return not st.st_mode & (stat.S_IWGRP | stat.S_IWOTH) or bool(st.st_mode & stat.S_ISVTX)


def scratch_candidates(dest_parent: str, tmpdir: str, euid: int | None = None) -> list[str]:
    """Where to put the large raw copy, best first.

    Prefer ``<DEST parent's parent>`` (same filesystem as the images) when we own
    it, can write there and nobody else can, else the system temp dir, which
    must be private or have its sticky bit set.
    """
    euid = os.geteuid() if euid is None else euid
    candidates: list[str] = []
    grand = os.path.dirname(dest_parent)
    if grand and grand != dest_parent:
        try:
            st = os.stat(grand)
            private = st.st_uid == euid and not st.st_mode & (stat.S_IWGRP | stat.S_IWOTH)
        except OSError:
            private = False
        if private and os.access(grand, os.W_OK | os.X_OK):
            candidates.append(grand)
    if _shared_tmp_is_safe(tmpdir):
        candidates.append(tmpdir)
    return candidates


# ---------------------------------------------------------------------------
# Subprocess + debugfs access
# ---------------------------------------------------------------------------


def find_tool(name: str) -> str | None:
    path = os.pathsep.join([os.environ.get("PATH", os.defpath), *EXTRA_PATH])
    return shutil.which(name, path=path)


def _tool(name: str) -> str:
    return find_tool(name) or name


INHERITED_FDS: set[int] = set()  # descriptors every tool run inherits (the scratch directory)


def run(
    cmd: list[str],
    *,
    check: bool = True,
    pass_fds: tuple[int, ...] = (),
    max_output: int | None = None,
    timeout: float | None = None,
    file_limit: int | None = 0,
) -> subprocess.CompletedProcess:
    """Run a tool, keeping at most ``max_output`` bytes of each of stdout and stderr.

    The tools read untrusted images, so a crafted one must not be able to make
    them print without limit or run forever: past the output cap or the time
    limit the child is killed and the run fails.  They also run with an address
    space limit and a limit on the size of any file they write: ``file_limit`` is
    that size in bytes (0: they write no files; None: unlimited).  A tool stopped
    by a limit exits non-zero or dies on a signal, and the run fails.
    """
    limit = MAX_OUTPUT if max_output is None else max_output
    seconds = DEFAULT_TIMEOUT if timeout is None else timeout
    deadline = time.monotonic() + seconds
    timed_out = f"{os.path.basename(cmd[0])} did not finish within {int(seconds)} s; refusing to continue"
    memory = QEMU_MEMORY_LIMIT if os.path.basename(cmd[0]) == "qemu-img" else MEMORY_LIMIT
    size = resource.RLIM_INFINITY if file_limit is None else file_limit

    def apply_limits() -> None:
        for which, value in ((resource.RLIMIT_AS, memory), (resource.RLIMIT_FSIZE, size)):
            try:
                resource.setrlimit(which, (value, value))
            except (ValueError, OSError):  # not supported here; the tools are Linux-only anyway
                pass

    proc = subprocess.Popen(
        cmd,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        pass_fds=tuple(set(pass_fds) | INHERITED_FDS),
        preexec_fn=apply_limits,
    )
    out_fd, err_fd = proc.stdout.fileno(), proc.stderr.fileno()
    chunks: dict[int, list[bytes]] = {out_fd: [], err_fd: []}
    sizes = {out_fd: 0, err_fd: 0}
    selector = selectors.DefaultSelector()
    try:
        for stream in (proc.stdout, proc.stderr):
            selector.register(stream, selectors.EVENT_READ)
        while selector.get_map():
            events = selector.select(timeout=max(0.0, deadline - time.monotonic()))
            if not events and time.monotonic() >= deadline:
                raise PrepareError(timed_out)
            for key, _events in events:
                data = os.read(key.fd, 65536)
                if not data:
                    selector.unregister(key.fileobj)
                    continue
                sizes[key.fd] += len(data)
                if sizes[key.fd] > limit:
                    raise PrepareError(
                        f"{os.path.basename(cmd[0])} printed more than {limit >> 10} KiB; refusing to continue"
                    )
                chunks[key.fd].append(data)
        try:
            returncode = proc.wait(timeout=max(0.0, deadline - time.monotonic()))
        except subprocess.TimeoutExpired:
            raise PrepareError(timed_out) from None
    except BaseException:
        proc.kill()
        proc.wait()
        raise
    finally:
        selector.close()
        proc.stdout.close()
        proc.stderr.close()
    stdout, stderr = b"".join(chunks[out_fd]), b"".join(chunks[err_fd])
    if returncode < 0:
        raise PrepareError(
            f"{os.path.basename(cmd[0])} was stopped by signal {-returncode} (a resource limit?): {printable(stderr)}"
        )
    if check and returncode != 0:
        raise PrepareError(f"{os.path.basename(cmd[0])} failed (exit {returncode}): {printable(stderr)}")
    return subprocess.CompletedProcess(cmd, returncode, stdout, stderr)


def check_tools() -> None:
    missing = {name: pkg for name, pkg in REQUIRED_TOOLS.items() if not find_tool(name)}
    if missing:
        listing = ", ".join(f"{name} (package {pkg})" for name, pkg in missing.items())
        raise PrepareError(f"missing required tool(s): {listing}")


def _debugfs(raw: str, offset: int, command: str, *, write: bool = False) -> bytes:
    flags = ["-w"] if write else []
    cmd = [_tool("debugfs"), *flags, "-R", command, f"{raw}?offset={offset}"]
    return run(cmd, check=False).stdout


def list_dir(raw: str, offset: int, path: str, keep_dots: bool = False) -> list[DirEntry]:
    out = _debugfs(raw, offset, f"ls -p {debugfs_quote(path)}")
    return parse_ls_p(out.decode("utf-8", "replace"), keep_dots)


def stat_file(raw: str, offset: int, path: str) -> str:
    return _debugfs(raw, offset, f"stat {debugfs_quote(path)}").decode("utf-8", "replace")


def read_file(raw: str, offset: int, path: str) -> bytes:
    """``debugfs cat`` of a small file; its size and link count are checked first because the image sets them."""
    text = stat_file(raw, offset, path)
    size = parse_stat_size(text)
    if size is None:
        raise PrepareError(f"cannot read {printable(path)} in the image")
    if size > MAX_FILE_BYTES:
        raise PrepareError(f"{printable(path)} is {size} bytes; refusing files over {MAX_FILE_BYTES >> 20} MiB")
    links = parse_stat_links(text)
    if links is None or links > 1:
        raise PrepareError(
            f"{printable(path)} has other hard links (Links: {links}); refusing, a cleaned copy would split them"
        )
    return _debugfs(raw, offset, f"cat {debugfs_quote(path)}")


def check_free(target, need: int, what: str) -> None:
    """Refuse unless ``need`` bytes (plus margin and reserve) are free now on ``target``'s filesystem."""
    fs = os.statvfs(target)
    free = fs.f_bavail * fs.f_frsize
    reserve = min(fs.f_blocks * fs.f_frsize // 20, 5 << 30)
    margin = need // 10 + (16 << 20)
    if free < need + margin + reserve:
        raise PrepareError(
            f"not enough free space to {what}: need about {(need + margin + reserve) >> 20} MiB, "
            f"{free >> 20} MiB free"
        )


def check_fs_fits(raw: str, offset: int, size: int) -> None:
    """debugfs writes without a length limit, so the filesystem must fit inside its partition."""
    fs_bytes = parse_fs_bytes(_debugfs(raw, offset, "stats").decode("utf-8", "replace"))
    if fs_bytes is None:
        raise PrepareError(f"cannot read the size of the filesystem at byte offset {offset}")
    if fs_bytes > size:
        raise PrepareError(
            f"the filesystem at byte offset {offset} is {fs_bytes} bytes but its partition holds only {size}; "
            "editing it could write into the next partition"
        )


def inspect_partition(raw: str, offset: int) -> list[ConfigDirInfo]:
    """Find VyOS config dirs in the filesystem at ``offset`` and note what to change."""
    boot = list_dir(raw, offset, "/boot")
    if len(boot) > MAX_BOOT_ENTRIES:
        raise PrepareError(f"/boot lists {len(boot)} entries; at most {MAX_BOOT_ENTRIES} are accepted")
    candidates = [f"/boot/{entry.name}/{CONFIG_SUBPATH}" for entry in boot if entry.is_dir]
    candidates.extend(FLAT_CONFIG_DIRS)
    found: list[ConfigDirInfo] = []
    seen_dirs: set[int] = set()
    for path in candidates:
        entries = list_dir(raw, offset, path, keep_dots=True)
        files = {entry.name: entry for entry in entries if not entry.is_dir}
        if MAPPING_NAME not in files and CONFIG_NAME not in files:
            continue
        dot = next((entry.inode for entry in entries if entry.name == "."), None)
        if dot is None:
            continue  # not readable as a directory
        if dot in seen_dirs:
            continue  # the same directory reached through another path
        seen_dirs.add(dot)
        for name in (MAPPING_NAME, CONFIG_NAME):
            entry = files.get(name)
            if entry is not None and entry.mode & S_IFMT != S_IFREG:
                raise PrepareError(f"{printable(path)}/{name} is not a regular file; refusing")
        info = ConfigDirInfo(path)
        if MAPPING_NAME in files:
            info.mapping = read_file(raw, offset, f"{path}/{MAPPING_NAME}")
        if CONFIG_NAME in files:
            config = f"{path}/{CONFIG_NAME}"
            data = read_file(raw, offset, config)
            cleaned, removed = strip_hw_ids(data)
            if removed:
                stat_out = stat_file(raw, offset, config)
                check_rewritable(stat_out, config)
                info.meta = parse_stat(stat_out)
                info.config_new = cleaned
                info.hw_id_lines = removed
        found.append(info)
        if len(found) > MAX_CONFIG_DIRS:
            raise PrepareError(f"more than {MAX_CONFIG_DIRS} VyOS config directories in one filesystem")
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
    # debugfs -w may write only inside the raw copy: its file size limit is the copy's own size.
    run(
        [_tool("debugfs"), "-w", "-f", cmdfile, f"{raw}?offset={offset}"],
        check=False,
        file_limit=os.path.getsize(raw),
    )


def _e2fsck_text(proc: subprocess.CompletedProcess) -> str:
    return (proc.stdout + proc.stderr).decode("utf-8", "replace")


def check_fs_state(raw: str, offset: int) -> None:
    """Refuse a filesystem that is not cleanly shut down or keeps its journal elsewhere.

    Replaying a journal means running e2fsck over data the image controls, which can write
    far outside the filesystem, so the image must be shut down cleanly instead.
    """
    stats = _debugfs(raw, offset, "stats").decode("utf-8", "replace")
    if fs_has_external_journal(stats):
        raise PrepareError(
            f"the filesystem at byte offset {offset} uses an external journal, which is not supported"
        )
    if fs_needs_recovery(stats):
        raise PrepareError(NOT_CLEAN_MESSAGE)
    if fs_has_journal(stats):
        # The flag can be cleared while transactions are still in the journal.
        logdump = _debugfs(raw, offset, "logdump").decode("utf-8", "replace")
        if not journal_is_empty(logdump):
            raise PrepareError(NOT_CLEAN_MESSAGE)


def verify_partition(raw: str, offset: int, infos: list[ConfigDirInfo]) -> None:
    """Re-read what debugfs wrote; debugfs -f does not report per-command failures."""
    for info in infos:
        entries = list_dir(raw, offset, info.path, keep_dots=True)
        if not any(entry.name == "." for entry in entries):  # an emptied directory still lists "."
            raise PrepareError(f"verification failed: {printable(info.path)} is unreadable")
        names = {entry.name for entry in entries if not entry.is_dir}
        if MAPPING_NAME in names:
            raise PrepareError(f"verification failed: {printable(info.path)}/{MAPPING_NAME} is still present")
        config = f"{info.path}/{CONFIG_NAME}"
        if info.config_new is not None:
            if CONFIG_NAME not in names:
                raise PrepareError(f"verification failed: {printable(config)} is missing after the rewrite")
            if read_file(raw, offset, config) != info.config_new:
                raise PrepareError(f"verification failed: {printable(config)} does not hold the cleaned content")
            if parse_stat(stat_file(raw, offset, config)) != info.meta:
                raise PrepareError(f"verification failed: mode or owner of {printable(config)} changed")
        elif CONFIG_NAME in names and strip_hw_ids(read_file(raw, offset, config))[1]:
            raise PrepareError(f"verification failed: hw-id lines remain in {printable(config)}")
    check = run(
        [_tool("e2fsck"), "-fn", f"{raw}?offset={offset}"],
        check=False,
        timeout=scaled_timeout(os.path.getsize(raw), DEFAULT_TIMEOUT),
    )
    text = _e2fsck_text(check).lower()
    if check.returncode == 0 and ("journal has data" in text or "skipping journal recovery" in text):
        raise PrepareError("verification failed: e2fsck reports that the journal still holds data")
    if check.returncode != 0:
        tail = " | ".join(_e2fsck_text(check).strip().splitlines()[-5:])
        raise PrepareError(
            f"verification failed: e2fsck reports problems at byte offset {offset} "
            f"(exit {check.returncode}): {printable(tail)}"
        )


# ---------------------------------------------------------------------------
# Safety checks and source handling
# ---------------------------------------------------------------------------


def check_not_root() -> None:
    if os.geteuid() == 0:
        raise PrepareError(
            "root is refused. Run this as the owner of the image directory, e.g. "
            "`sudo -u nova-ve python3 -I deploy/scripts/prepare-vyos-image.py SOURCE DEST_DIR`"
        )


def check_parent(parent: str, st: os.stat_result | None = None) -> None:
    """DEST's parent must be a directory we own that nobody else can write to."""
    if st is None:
        try:
            st = os.stat(parent)
        except OSError as exc:
            raise PrepareError(f"cannot stat {printable(parent)}: {exc.strerror}") from None
    if not stat.S_ISDIR(st.st_mode):
        raise PrepareError(f"destination parent is not a directory: {printable(parent)}")
    if st.st_uid != os.geteuid():
        raise PrepareError(f"{printable(parent)} is not owned by the user running this tool (uid {os.geteuid()})")
    if st.st_mode & (stat.S_IWGRP | stat.S_IWOTH):
        raise PrepareError(f"{printable(parent)} is group- or world-writable; run chmod go-w on it first")


def open_parent(parent: str) -> int:
    """Open DEST's parent once; the checks and every later create/rename use this descriptor."""
    try:
        fd = os.open(parent, os.O_RDONLY | os.O_DIRECTORY)
    except NotADirectoryError:
        raise PrepareError(f"destination parent is not a directory: {printable(parent)}") from None
    except OSError as exc:
        raise PrepareError(f"cannot open {printable(parent)}: {exc.strerror}") from None
    try:
        check_parent(parent, os.fstat(fd))
    except BaseException:
        os.close(fd)
        raise
    return fd


def output_gid(name: str, dir_fd: int) -> int:
    """Group of the file we created: a setgid parent may give it a group other than ours."""
    return os.stat(name, dir_fd=dir_fd, follow_symlinks=False).st_gid


def remove_scratch(scratch: str, scratch_fd: int | None) -> None:
    """Delete the scratch directory through its descriptor; say so if something is left behind."""
    opened = False
    if scratch_fd is None:
        try:
            scratch_fd = os.open(scratch, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
            opened = True
        except OSError:
            pass
    try:
        for _attempt in range(2):
            if scratch_fd is not None:
                with contextlib.suppress(OSError):
                    names = os.listdir(scratch_fd)
                    # the big raw copy first, so a failure below leaves little behind
                    for name in sorted(names, key=lambda n: n != "disk.raw"):
                        with contextlib.suppress(OSError):
                            os.unlink(name, dir_fd=scratch_fd)
            try:
                os.rmdir(scratch)
                return
            except FileNotFoundError:
                return
            except OSError:
                continue
    finally:
        if opened:
            os.close(scratch_fd)
    if os.path.lexists(scratch):
        print(
            f"[prepare-vyos] warning: could not remove the scratch directory {printable(scratch)}; delete it by hand",
            file=sys.stderr,
        )


def resolve_source(source: str) -> str:
    if os.path.isdir(source):
        matches = sorted(glob.glob(os.path.join(source, "*.qcow2")))
        if len(matches) != 1:
            raise PrepareError(f"{printable(source)} must contain exactly one *.qcow2 (found {len(matches)})")
        return matches[0]
    if os.path.isfile(source):
        return source
    raise PrepareError(f"source not found: {printable(source)}")


def qemu_info(path: str, fmt: str, fds: tuple[int, ...] = ()) -> dict:
    proc = run([_tool("qemu-img"), "info", "-f", fmt, "--output=json", path], pass_fds=fds)
    try:
        info = json.loads(proc.stdout.decode("utf-8", "replace"))
        info["virtual-size"] = int(info["virtual-size"])
    except (ValueError, KeyError, TypeError):
        raise PrepareError("could not read the image info") from None
    return info


def check_source_image(path: str, fds: tuple[int, ...]) -> dict:
    check_qcow2_header(os.pread(fds[0], 80, 0))  # before qemu-img is asked anything about it
    info = qemu_info(path, "qcow2", fds)
    validate_image_info(info)
    return info


def source_problem(st) -> str | None:
    """Why a source file cannot be trusted to stay unchanged while it is read, if so."""
    if not stat.S_ISREG(st.st_mode):
        return "is not a regular file"
    if st.st_uid not in (0, os.geteuid()):
        return "must be owned by root or the user running this tool"
    if st.st_mode & (stat.S_IWGRP | stat.S_IWOTH):
        return "is group- or world-writable, so it could change while it is read"
    return None


# ---------------------------------------------------------------------------
# Main flow
# ---------------------------------------------------------------------------


def _partitions(raw: str) -> list[tuple[int, int]]:
    """Partitions as (offset, size), clamped to the disk: the table comes from the image."""
    disk = os.path.getsize(raw)
    proc = run([_tool("sfdisk"), "-J", raw], check=False)
    usable: list[tuple[int, int]] = []
    if proc.returncode == 0:
        for start, size in parse_sfdisk_json(proc.stdout.decode("utf-8", "replace")):
            if start >= disk:
                print(f"[prepare-vyos] ignoring a partition that starts at byte {start}, beyond the {disk}-byte disk")
            elif start + size > disk:
                print(
                    f"[prepare-vyos] partition at byte offset {start} claims {size} bytes but only "
                    f"{disk - start} remain on the disk; clamping it"
                )
                usable.append((start, disk - start))
            else:
                usable.append((start, size))
    return check_partitions(usable) or [(0, disk)]  # no usable table: filesystem on the bare disk


def _report(plans: list[tuple[int, list[ConfigDirInfo]]], dry_run: bool) -> bool:
    verb = "would remove" if dry_run else "removing"
    any_change = False
    for offset, infos in plans:
        for info in infos:
            print(f"[prepare-vyos] partition at byte offset {offset}: {printable(info.path)}")
            if info.mapping is not None:
                any_change = True
                print(f"[prepare-vyos]   {verb} {MAPPING_NAME}: {printable(info.mapping)}")
            if info.hw_id_lines:
                any_change = True
                print(f"[prepare-vyos]   {verb} {len(info.hw_id_lines)} hw-id line(s) from {CONFIG_NAME}:")
                for line in info.hw_id_lines:
                    print(f"[prepare-vyos]     {printable(line)}")
            if not info.changed:
                print("[prepare-vyos]   nothing to change")
    return any_change


def make_scratch(dest_parent: str) -> str:
    for candidate in scratch_candidates(dest_parent, tempfile.gettempdir()):
        try:
            return tempfile.mkdtemp(prefix=".prepare-vyos-", dir=candidate)
        except OSError:
            continue
    raise PrepareError("no usable scratch directory (the images directory's parent and the system temp dir are both unsuitable)")


def open_source(source: str) -> tuple[str, int]:
    """Open SOURCE once; return its path and a read-only fd for ``/proc/self/fd``."""
    if not os.path.isdir("/proc/self/fd"):
        raise PrepareError("this tool needs Linux (/proc/self/fd)")
    src = resolve_source(source)
    try:
        fd = os.open(src, os.O_RDONLY)
    except OSError as exc:
        raise PrepareError(f"cannot read {printable(src)}: {exc.strerror}") from None
    problem = source_problem(os.fstat(fd))
    if problem:
        os.close(fd)
        raise PrepareError(f"source {printable(src)} {problem}")
    return src, fd


def prepare(source: str, dest: str, *, dry_run: bool, max_virtual: int = DEFAULT_MAX_VIRTUAL_SIZE) -> int:
    check_not_root()
    dest = os.path.abspath(dest)
    parent = os.path.realpath(os.path.dirname(dest))
    name = os.path.basename(dest)
    if not name:
        raise PrepareError(f"invalid destination: {printable(dest)}")
    dest = os.path.join(parent, name)
    check_tools()
    parent_fd = open_parent(parent)
    previous_umask = os.umask(0o077)  # nothing we create is readable by others until it is final
    try:
        return _prepare(source, dest, parent, parent_fd, name, dry_run, max_virtual)
    finally:
        os.umask(previous_umask)
        os.close(parent_fd)


def _prepare(source, dest, parent, parent_fd, name, dry_run, max_virtual) -> int:
    try:
        os.stat(name, dir_fd=parent_fd, follow_symlinks=False)
    except FileNotFoundError:
        pass
    else:
        raise PrepareError(f"destination already exists: {printable(dest)}")

    src, fd = open_source(source)
    src_path = f"/proc/self/fd/{fd}"
    final_name = os.path.basename(src)
    partial_name = f".{final_name}.partial"
    created = False
    dest_fd = None
    scratch = None
    scratch_fd = None
    raw = None
    done = False
    try:
        source_info = check_source_image(src_path, (fd,))
        if source_info["virtual-size"] > max_virtual:
            raise PrepareError(
                f"the image declares a virtual size of {source_info['virtual-size'] >> 30} GiB, above the "
                f"{max_virtual >> 30} GiB limit; raise it with --max-virtual-size if it is genuine"
            )
        if not dry_run:
            with _signals_blocked():  # a signal must not land between mkdir and the flag
                try:
                    os.mkdir(name, 0o700, dir_fd=parent_fd)
                except FileExistsError:
                    raise PrepareError(f"destination already exists: {printable(dest)}") from None
                created = True
            dest_fd = os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent_fd)
        with _signals_blocked():
            scratch = make_scratch(parent)
            scratch_fd = os.open(scratch, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        INHERITED_FDS.add(scratch_fd)  # every tool reaches the scratch files through this descriptor
        scratch_dir = f"/proc/self/fd/{scratch_fd}"
        before = os.fstat(fd)
        scratch_fs = os.statvfs(scratch_fd)
        dest_fs = os.statvfs(parent_fd)
        check_space(
            scratch_free=scratch_fs.f_bavail * scratch_fs.f_frsize,
            dest_free=dest_fs.f_bavail * dest_fs.f_frsize,
            fs_total=scratch_fs.f_blocks * scratch_fs.f_frsize,
            same_fs=os.fstat(scratch_fd).st_dev == os.fstat(parent_fd).st_dev,
            virtual=source_info["virtual-size"],
            source_bytes=before.st_size,
        )
        raw = f"{scratch_dir}/disk.raw"
        print(f"[prepare-vyos] reading {printable(src)}")
        run(
            [_tool("qemu-img"), "convert", "-f", "qcow2", "-O", "raw", src_path, raw],
            pass_fds=(fd,),
            timeout=scaled_timeout(source_info["virtual-size"], CONVERT_MIN_TIMEOUT),
            file_limit=None,  # bounded by the virtual-size cap and the free-space checks
        )
        check_source_image(src_path, (fd,))  # a backing file must not have appeared meanwhile
        after = os.fstat(fd)
        if (after.st_size, after.st_mtime_ns) != (before.st_size, before.st_mtime_ns):
            raise PrepareError(f"source {printable(src)} changed while it was being copied")
        raw_size = os.path.getsize(raw)
        if raw_size != source_info["virtual-size"]:
            raise PrepareError("the raw copy does not match the source's virtual size")

        plans = []
        for offset, size in _partitions(raw):
            check_fs_state(raw, offset)
            infos = inspect_partition(raw, offset)
            if infos:
                check_fs_fits(raw, offset, size)  # before anything is edited
                plans.append((offset, infos))
        if not plans:
            raise PrepareError(f"no VyOS configuration found in {printable(src)}")

        any_change = _report(plans, dry_run)
        if dry_run:
            print("[prepare-vyos] dry run: nothing written")
            done = True
            return 0

        for offset, infos in plans:
            changed = [info for info in infos if info.changed]
            if changed:
                apply_partition(raw, offset, changed, scratch_dir, str(offset))
                verify_partition(raw, offset, changed)

        if os.path.getsize(raw) != raw_size:
            raise PrepareError("the disk image changed size while it was being edited")
        check_free(dest_fd, os.stat(raw).st_blocks * 512, "write the output")  # real size, not the declared one
        print("[prepare-vyos] writing qcow2")
        partial_path = f"/proc/self/fd/{dest_fd}/{partial_name}"
        run(
            [_tool("qemu-img"), "convert", "-f", "raw", "-O", "qcow2", raw, partial_path],
            pass_fds=(dest_fd,),
            timeout=scaled_timeout(raw_size, CONVERT_MIN_TIMEOUT),
            file_limit=None,
        )
        if qemu_info(partial_path, "qcow2", (dest_fd,))["virtual-size"] != source_info["virtual-size"]:
            raise PrepareError("the output's virtual size differs from the source's")
        # A private source stays private; a source in another group does not leak to our group.
        file_mode = before.st_mode & (0o644 if output_gid(partial_name, dest_fd) == before.st_gid else 0o604)
        os.chmod(partial_name, file_mode, dir_fd=dest_fd)
        os.rename(partial_name, final_name, src_dir_fd=dest_fd, dst_dir_fd=dest_fd)
        os.fchmod(dest_fd, 0o755)  # only now may others look in
        done = True
    finally:
        _ignore_signals()  # cleanup must not be interrupted
        os.close(fd)
        if scratch_fd is not None:
            INHERITED_FDS.discard(scratch_fd)
        if scratch:
            remove_scratch(scratch, scratch_fd)
        if scratch_fd is not None:
            os.close(scratch_fd)
        if created and not done:
            if dest_fd is not None:
                with contextlib.suppress(OSError):
                    os.unlink(partial_name, dir_fd=dest_fd)
            with contextlib.suppress(OSError):
                os.rmdir(name, dir_fd=parent_fd)
        if dest_fd is not None:
            os.close(dest_fd)

    print(f"[prepare-vyos] {'cleaned' if any_change else 'image was already clean; copied unchanged'}: {printable(dest)}")
    print(f"[prepare-vyos] source left untouched: {printable(src)}")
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
            "Run as the owner of DEST_DIR's parent directory, e.g. "
            "'sudo -u nova-ve python3 -I deploy/scripts/prepare-vyos-image.py SOURCE DEST_DIR'; "
            "root is refused. The parent must not be group- or world-writable. "
            "The basename of DEST_DIR becomes the image name; start it with 'vyos-' "
            "(for example vyos-2026.01.01-clean) so the built-in VyOS template matches it. "
            "The new files belong to the user running the tool."
        ),
    )
    parser.add_argument("source", metavar="SOURCE", help="a qcow2 file, or an image directory holding exactly one *.qcow2")
    parser.add_argument("dest_dir", metavar="DEST_DIR", help="new image directory; must not exist")
    parser.add_argument("--dry-run", action="store_true", help="report what would change; create nothing")
    parser.add_argument(
        "--max-virtual-size",
        metavar="SIZE",
        type=parse_size,
        default=DEFAULT_MAX_VIRTUAL_SIZE,
        help="refuse images declaring a larger virtual disk, e.g. 128G (default: 64G); "
        "the scratch copy needs that much free space",
    )
    return parser


HANDLED_SIGNALS = (signal.SIGTERM, signal.SIGINT, signal.SIGHUP)


def _ignore_signals() -> None:
    for signum in HANDLED_SIGNALS:
        signal.signal(signum, signal.SIG_IGN)


@contextlib.contextmanager
def _signals_blocked():
    """Hold SIGTERM/SIGINT/SIGHUP until the block ends, then deliver them."""
    previous = signal.pthread_sigmask(signal.SIG_BLOCK, HANDLED_SIGNALS)
    try:
        yield
    finally:
        signal.pthread_sigmask(signal.SIG_SETMASK, previous)


def _terminate(signum, _frame) -> None:
    _ignore_signals()  # a second signal must not interrupt the cleanup
    raise SystemExit(128 + signum)  # unwinds through prepare()'s cleanup


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    previous = {signum: signal.getsignal(signum) for signum in HANDLED_SIGNALS}
    for signum in HANDLED_SIGNALS:
        signal.signal(signum, _terminate)
    try:
        return prepare(args.source, args.dest_dir, dry_run=args.dry_run, max_virtual=args.max_virtual_size)
    except PrepareError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    except OSError as exc:
        print(f"error: {printable(str(exc))}", file=sys.stderr)
        return 1
    finally:
        for signum, handler in previous.items():
            signal.signal(signum, handler)


if __name__ == "__main__":
    sys.exit(main())
