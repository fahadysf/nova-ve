# Copyright (c) 2026 Fahad Yousuf <fahadysf@gmail.com>
# SPDX-License-Identifier: Apache-2.0
"""Tests for ``deploy/scripts/prepare-vyos-image.py`` (#570).

Pure helpers are unit tested.  The end-to-end tests build a real GPT/MBR disk
with an ext4 root holding the VyOS interface naming state, then run the script
as a subprocess.  They need qemu-img, sfdisk, mkfs.ext4 and debugfs, which are
absent on macOS dev machines; CI installs them and
``test_ci_has_image_tools`` fails if they are missing there.
"""

from __future__ import annotations

import hashlib
import importlib.util
import json
import os
import pathlib
import shlex
import shutil
import subprocess
import sys
import tempfile

import pytest


REPO_ROOT = pathlib.Path(__file__).resolve().parents[2]
SCRIPT = REPO_ROOT / "deploy" / "scripts" / "prepare-vyos-image.py"


def _load_module():
    spec = importlib.util.spec_from_file_location("prepare_vyos_image", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module  # dataclasses resolve annotations via sys.modules
    spec.loader.exec_module(module)  # type: ignore[union-attr]
    return module


pvi = _load_module()

TOOL_NAMES = ("qemu-img", "sfdisk", "mkfs.ext4", "debugfs", "e2fsck")
MISSING_TOOLS = [name for name in TOOL_NAMES if not pvi.find_tool(name)]
needs_tools = pytest.mark.skipif(
    bool(MISSING_TOOLS), reason=f"missing disk tools: {', '.join(MISSING_TOOLS)}"
)


def test_ci_has_image_tools():
    if os.environ.get("CI"):
        assert not MISSING_TOOLS, f"CI must provide {MISSING_TOOLS} so the VyOS image tests run"


# ---------------------------------------------------------------------------
# Pure helpers
# ---------------------------------------------------------------------------


def test_parse_sfdisk_json_gpt():
    text = json.dumps(
        {
            "partitiontable": {
                "label": "gpt",
                "sectorsize": 512,
                "partitions": [
                    {"node": "d1", "start": 2048, "size": 4096, "type": "21686148-6449-6E6F-744E-656564454649"},
                    {"node": "d2", "start": 6144, "size": 16384, "type": "0FC63DAF-8483-4772-8E79-3D69D8477DE4"},
                ],
            }
        }
    )
    assert pvi.parse_sfdisk_json(text) == [(2048 * 512, 4096 * 512), (6144 * 512, 16384 * 512)]


def test_parse_sfdisk_json_mbr_skips_extended_and_defaults_sector_size():
    text = json.dumps(
        {
            "partitiontable": {
                "label": "dos",
                "partitions": [
                    {"node": "d1", "start": 2048, "size": 1000, "type": "83"},
                    {"node": "d2", "start": 4096, "size": 9000, "type": "5"},
                    {"node": "d5", "start": 4100, "size": 500, "type": "83"},
                ],
            }
        }
    )
    assert pvi.parse_sfdisk_json(text) == [(2048 * 512, 1000 * 512), (4100 * 512, 500 * 512)]


def test_parse_sfdisk_json_uses_reported_sector_size():
    text = json.dumps(
        {"partitiontable": {"label": "gpt", "sectorsize": 4096, "partitions": [{"start": 256, "size": 8, "type": "x"}]}}
    )
    assert pvi.parse_sfdisk_json(text) == [(256 * 4096, 8 * 4096)]


def test_parse_sfdisk_json_without_partitions():
    assert pvi.parse_sfdisk_json("{}") == []


def test_parse_ls_p_handles_spaces_and_skips_dots():
    text = (
        "/2/40755/0/0/./1024/\n"
        "/2/40755/0/0/../1024/\n"
        "/11/40700/0/0/lost+found/12288/\n"
        "/12/100644/1000/1001/my file name/42/\n"
        "debugfs noise that is not an entry\n"
    )
    entries = pvi.parse_ls_p(text)
    assert [e.name for e in entries] == ["lost+found", "my file name"]
    assert entries[0].is_dir and not entries[1].is_dir
    assert (entries[1].inode, entries[1].mode, entries[1].uid, entries[1].gid) == (12, 0o100644, 1000, 1001)


def test_parse_ls_p_empty():
    assert pvi.parse_ls_p("") == []


def test_parse_stat():
    text = (
        "Inode: 13   Type: regular    Mode:  0640   Flags: 0x80000\n"
        "Generation: 0    Version: 0x00000000:00000000\n"
        "User:  1000   Group:   996   Project:     0   Size: 1234\n"
    )
    assert pvi.parse_stat(text) == pvi.FileMeta(perm=0o640, uid=1000, gid=996)


def test_parse_stat_rejects_garbage():
    with pytest.raises(pvi.PrepareError):
        pvi.parse_stat("nothing useful here")


def test_strip_hw_ids_keeps_other_bytes_exactly():
    data = (
        b"interfaces {\n"
        b"    ethernet eth0 {\n"
        b"        address dhcp\n"
        b"        hw-id 52:54:00:12:34:56\n"
        b"        description \"hw-id inside text stays\"\r\n"
        b"\thw-id aa:bb:cc:dd:ee:ff  \r\n"
        b"    }\n"
        b"}\n"
        b"no trailing newline hw-id x"
    )
    cleaned, removed = pvi.strip_hw_ids(data)
    assert removed == ["hw-id 52:54:00:12:34:56", "hw-id aa:bb:cc:dd:ee:ff"]
    assert cleaned == (
        b"interfaces {\n"
        b"    ethernet eth0 {\n"
        b"        address dhcp\n"
        b"        description \"hw-id inside text stays\"\r\n"
        b"    }\n"
        b"}\n"
        b"no trailing newline hw-id x"
    )


def test_strip_hw_ids_noop():
    data = b"system {\n    host-name vyos\n}\n"
    assert pvi.strip_hw_ids(data) == (data, [])


def test_debugfs_quote():
    assert pvi.debugfs_quote("/a/b") == '"/a/b"'
    assert pvi.debugfs_quote('we"ird name') == '"we""ird name"'
    with pytest.raises(pvi.PrepareError):
        pvi.debugfs_quote("bad\nname")


def test_build_debugfs_commands():
    both = pvi.ConfigDirInfo(
        "/boot/v1/rw/opt/vyatta/etc/config",
        mapping=b"{}",
        config_new=b"x",
        hw_id_lines=["hw-id a"],
        meta=pvi.FileMeta(perm=0o640, uid=0, gid=104),
    )
    mapping_only = pvi.ConfigDirInfo("/config dir", mapping=b"{}")
    commands = pvi.build_debugfs_commands([(both, "/tmp/with space/cfg"), (mapping_only, None)])
    assert commands == [
        'cd "/boot/v1/rw/opt/vyatta/etc/config"',
        'rm "interface-mapping.json"',
        'rm "config.boot"',
        'write "/tmp/with space/cfg" "config.boot"',
        'sif "config.boot" uid 0',
        'sif "config.boot" gid 104',
        'sif "config.boot" mode 0100640',
        'cd "/config dir"',
        'rm "interface-mapping.json"',
    ]


def test_build_debugfs_commands_needs_replacement_file():
    info = pvi.ConfigDirInfo("/c", config_new=b"x", meta=pvi.FileMeta(0o644, 0, 0))
    with pytest.raises(pvi.PrepareError):
        pvi.build_debugfs_commands([(info, None)])


def test_fs_needs_recovery():
    clean = "Filesystem features:      has_journal ext_attr resize_inode dir_index filetype extent\nJournal features: (none)\n"
    dirty = clean.replace("filetype", "filetype needs_recovery")
    assert not pvi.fs_needs_recovery(clean)
    assert pvi.fs_needs_recovery(dirty)
    assert not pvi.fs_needs_recovery("Journal features: needs_recovery\n")
    assert not pvi.fs_needs_recovery("")


def test_validate_image_info():
    pvi.validate_image_info({"format": "qcow2"})
    with pytest.raises(pvi.PrepareError, match="not a qcow2"):
        pvi.validate_image_info({"format": "raw"})
    with pytest.raises(pvi.PrepareError, match="backing file"):
        pvi.validate_image_info({"format": "qcow2", "backing-filename": "base.qcow2"})
    with pytest.raises(pvi.PrepareError, match="data file"):
        pvi.validate_image_info({"format": "qcow2", "format-specific": {"type": "qcow2", "data": {"data-file": "x.raw"}}})


def test_scratch_candidates(tmp_path):
    grand = tmp_path / "images"
    parent = grand / "qemu"
    parent.mkdir(parents=True)
    tmpdir = str(tmp_path / "tmp")
    assert pvi.scratch_candidates(str(parent), tmpdir) == [str(grand), tmpdir]
    # Not owned by us: keep the large scratch file out of it.
    assert pvi.scratch_candidates(str(parent), tmpdir, euid=os.geteuid() + 1) == [tmpdir]
    # debugfs cannot name a device whose path contains "?".
    odd = tmp_path / "what?" / "qemu"
    odd.mkdir(parents=True)
    assert pvi.scratch_candidates(str(odd), tmpdir) == [tmpdir]
    assert pvi.scratch_candidates(str(odd), str(tmp_path / "t?")) == []


def test_plan_privileges(tmp_path, monkeypatch):
    parent = tmp_path / "qemu"
    parent.mkdir()
    st = parent.stat()
    parent.chmod(0o755)
    monkeypatch.setattr(pvi.os, "geteuid", lambda: 1000)
    assert pvi.plan_privileges(str(parent)) is None  # only root drops
    monkeypatch.setattr(pvi.os, "geteuid", lambda: 0)
    expected = None if st.st_uid == 0 else (st.st_uid, st.st_gid)
    assert pvi.plan_privileges(str(parent)) == expected
    parent.chmod(0o775)
    with pytest.raises(pvi.PrepareError, match="writable"):
        pvi.plan_privileges(str(parent))
    parent.chmod(0o757)
    with pytest.raises(pvi.PrepareError, match="writable"):
        pvi.plan_privileges(str(parent))
    with pytest.raises(pvi.PrepareError, match="not a directory"):
        pvi.plan_privileges(__file__)
    with pytest.raises(pvi.PrepareError, match="cannot stat"):
        pvi.plan_privileges(str(tmp_path / "missing"))


def test_resolve_source_needs_exactly_one_qcow2(tmp_path):
    (tmp_path / "a.qcow2").write_bytes(b"x")
    assert pvi.resolve_source(str(tmp_path)).endswith("a.qcow2")
    (tmp_path / "b.qcow2").write_bytes(b"x")
    with pytest.raises(pvi.PrepareError, match="exactly one"):
        pvi.resolve_source(str(tmp_path))
    with pytest.raises(pvi.PrepareError, match="not found"):
        pvi.resolve_source(str(tmp_path / "nope"))


# ---------------------------------------------------------------------------
# End to end
# ---------------------------------------------------------------------------

VERSION = "2026.01.01-0001-rolling"
CONFIG_DIR = f"boot/{VERSION}/rw/opt/vyatta/etc/config"
MAPPING = (
    '{"hardware": {"eth0": "52:54:00:12:34:56"}, '
    '"interfaces": {"eth0": "ID_NET_NAME_SLOT=ens3"}, "version": 1}\n'
)
CONFIG_BOOT = (
    "interfaces {\n"
    "    ethernet eth0 {\n"
    "        address dhcp\n"
    "        hw-id 52:54:00:12:34:56\n"
    "    }\n"
    "    ethernet eth1 {\n"
    "        hw-id 52:54:00:aa:bb:cc\n"
    "        description lan\n"
    "    }\n"
    "}\n"
    "system {\n"
    "    host-name vyos\n"
    "}\n"
)
CLEAN_CONFIG_BOOT = (
    "interfaces {\n"
    "    ethernet eth0 {\n"
    "        address dhcp\n"
    "    }\n"
    "    ethernet eth1 {\n"
    "        description lan\n"
    "    }\n"
    "}\n"
    "system {\n"
    "    host-name vyos\n"
    "}\n"
)

SECTOR = 512
DUMMY_START, DUMMY_SECTORS = 2048, 2048
FS_START, FS_SECTORS = 4096, 16384
DISK_BYTES = (FS_START + FS_SECTORS + 2048) * SECTOR


def _sh(cmd, **kwargs):
    return subprocess.run(cmd, check=True, capture_output=True, **kwargs)


def _sha256(path: pathlib.Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _make_disk(
    tmp: pathlib.Path, *, label: str, populate, needs_recovery: bool = False
) -> pathlib.Path:
    """Build ``<tmp>/disk.qcow2``.

    ``gpt`` / ``dos``: dummy partition 1, ext4 partition 2.  ``bare``: the
    filesystem is the whole disk, with no partition table.
    """
    root = tmp / "rootfs"
    root.mkdir()
    populate(root)
    fs_img = tmp / "fs.img"
    _sh([pvi.find_tool("mkfs.ext4"), "-F", "-q", "-d", str(root), str(fs_img), f"{FS_SECTORS * SECTOR // 1024}k"])
    if needs_recovery:
        _sh([pvi.find_tool("debugfs"), "-w", "-R", "feature needs_recovery", str(fs_img)])

    qcow = tmp / "disk.qcow2"
    if label == "bare":
        _sh([pvi.find_tool("qemu-img"), "convert", "-f", "raw", "-O", "qcow2", str(fs_img), str(qcow)])
    else:
        raw = tmp / "disk.raw"
        with open(raw, "wb") as handle:
            handle.truncate(DISK_BYTES)
        if label == "gpt":
            script = (
                "label: gpt\n"
                f"start={DUMMY_START}, size={DUMMY_SECTORS}, type=21686148-6449-6E6F-744E-656564454649\n"
                f"start={FS_START}, size={FS_SECTORS}, type=0FC63DAF-8483-4772-8E79-3D69D8477DE4\n"
            )
        else:
            script = (
                "label: dos\n"
                f"start={DUMMY_START}, size={DUMMY_SECTORS}, type=7\n"
                f"start={FS_START}, size={FS_SECTORS}, type=83\n"
            )
        _sh([pvi.find_tool("sfdisk"), str(raw)], input=script.encode())
        with open(raw, "r+b") as disk, open(fs_img, "rb") as fs:
            disk.seek(FS_START * SECTOR)
            shutil.copyfileobj(fs, disk)
        _sh([pvi.find_tool("qemu-img"), "convert", "-f", "raw", "-O", "qcow2", str(raw), str(qcow)])
        raw.unlink()
    fs_img.unlink()
    shutil.rmtree(root)
    return qcow


def _populate_vyos(root: pathlib.Path) -> None:
    config_dir = root / CONFIG_DIR
    config_dir.mkdir(parents=True)
    (config_dir / "interface-mapping.json").write_text(MAPPING)
    config = config_dir / "config.boot"
    config.write_text(CONFIG_BOOT)
    config.chmod(0o640)
    (config_dir / "config.boot.preinit").write_text("# preinit\n")
    (root / "boot" / "grub").mkdir()
    (root / "boot" / "grub" / "grub.cfg").write_text("# grub\n")


def _populate_other(root: pathlib.Path) -> None:
    (root / "etc").mkdir()
    (root / "etc" / "hostname").write_text("not-vyos\n")


def _debugfs(raw: pathlib.Path, command: str, offset: int = FS_START * SECTOR) -> str:
    target = f"{raw}?offset={offset}"
    proc = subprocess.run(
        [pvi.find_tool("debugfs"), "-R", command, target], capture_output=True, check=True
    )
    return proc.stdout.decode()


def _to_raw(qcow: pathlib.Path, raw: pathlib.Path) -> pathlib.Path:
    _sh([pvi.find_tool("qemu-img"), "convert", "-f", "qcow2", "-O", "raw", str(qcow), str(raw)])
    return raw


def _run_script(*args, env=None) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, str(SCRIPT), *map(str, args)], capture_output=True, text=True, env=env
    )


def _owner_arg() -> str:
    return f"{os.getuid()}:{os.getgid()}"


@needs_tools
@pytest.mark.parametrize("label", ["gpt", "dos"])
def test_e2e_cleans_copy_and_leaves_source_untouched(tmp_path, label):
    qcow = _make_disk(tmp_path, label=label, populate=_populate_vyos)
    image_dir = tmp_path / "images" / "vyos-src"
    image_dir.mkdir(parents=True)
    source = image_dir / "virtioa.qcow2"
    shutil.move(qcow, source)
    before = _sha256(source)
    config_path = f"/{CONFIG_DIR}/config.boot"
    # Compare against what mkfs produced for the same file, read before cleaning.
    before_raw = _to_raw(source, tmp_path / "before.raw")
    stat_before = _debugfs(before_raw, f"stat {config_path}")
    before_raw.unlink()

    dest = tmp_path / "images" / "vyos-clean"
    proc = _run_script(image_dir, dest, "--owner", _owner_arg())
    assert proc.returncode == 0, proc.stderr + proc.stdout
    assert "interface-mapping.json" in proc.stdout
    assert "existing nodes keep their own interface names" in proc.stdout

    assert _sha256(source) == before
    assert sorted(p.name for p in dest.iterdir()) == ["virtioa.qcow2"]
    assert sorted(p.name for p in dest.parent.iterdir()) == ["vyos-clean", "vyos-src"]
    assert (dest.stat().st_mode & 0o777) == 0o755
    assert ((dest / "virtioa.qcow2").stat().st_mode & 0o777) == 0o644

    out_raw = _to_raw(dest / "virtioa.qcow2", tmp_path / "out.raw")
    listing = _debugfs(out_raw, f"ls -p /{CONFIG_DIR}")
    assert "interface-mapping.json" not in listing
    assert "config.boot" in listing
    assert _debugfs(out_raw, f"cat {config_path}") == CLEAN_CONFIG_BOOT
    assert "hw-id" not in _debugfs(out_raw, f"cat {config_path}")
    stat_after = _debugfs(out_raw, f"stat {config_path}")
    meta_before, meta_after = pvi.parse_stat(stat_before), pvi.parse_stat(stat_after)
    assert meta_after == meta_before
    assert meta_after.perm == 0o640
    assert "Type: regular" in stat_after
    assert _debugfs(out_raw, "cat /boot/grub/grub.cfg") == "# grub\n"


@needs_tools
def test_e2e_already_clean_image_is_copied(tmp_path):
    def populate(root):
        config_dir = root / CONFIG_DIR
        config_dir.mkdir(parents=True)
        (config_dir / "config.boot").write_text(CLEAN_CONFIG_BOOT)

    source = _make_disk(tmp_path, label="gpt", populate=populate)
    dest = tmp_path / "out" / "vyos-clean"
    dest.parent.mkdir()
    proc = _run_script(source, dest, "--owner", _owner_arg())
    assert proc.returncode == 0, proc.stderr
    assert "already clean" in proc.stdout
    assert (dest / "disk.qcow2").is_file()


@needs_tools
def test_e2e_refuses_existing_destination(tmp_path):
    source = _make_disk(tmp_path, label="gpt", populate=_populate_vyos)
    dest = tmp_path / "taken"
    dest.mkdir()
    proc = _run_script(source, dest, "--owner", _owner_arg())
    assert proc.returncode != 0
    assert "already exists" in proc.stderr
    assert list(dest.iterdir()) == []


@needs_tools
def test_e2e_dry_run_creates_nothing(tmp_path):
    source = _make_disk(tmp_path, label="gpt", populate=_populate_vyos)
    out = tmp_path / "out"
    out.mkdir()
    dest = out / "vyos-clean"
    proc = _run_script(source, dest, "--dry-run")
    assert proc.returncode == 0, proc.stderr
    assert "would remove interface-mapping.json" in proc.stdout
    assert "hw-id 52:54:00:12:34:56" in proc.stdout
    assert "ID_NET_NAME_SLOT=ens3" in proc.stdout
    assert list(out.iterdir()) == []


@needs_tools
def test_e2e_no_vyos_config_fails_and_creates_nothing(tmp_path):
    source = _make_disk(tmp_path, label="gpt", populate=_populate_other)
    out = tmp_path / "out"
    out.mkdir()
    proc = _run_script(source, out / "vyos-clean", "--owner", _owner_arg())
    assert proc.returncode != 0
    assert "no VyOS configuration found" in proc.stderr
    assert list(out.iterdir()) == []


def test_check_tools_names_missing_package(monkeypatch):
    monkeypatch.setattr(pvi, "find_tool", lambda name: None)
    with pytest.raises(pvi.PrepareError) as excinfo:
        pvi.check_tools()
    message = str(excinfo.value)
    assert "qemu-utils" in message and "fdisk" in message and "e2fsprogs" in message


# ---------------------------------------------------------------------------
# End to end: layouts, safety checks, privileges
# ---------------------------------------------------------------------------


def _wrap_tools(tmp: pathlib.Path, bodies: dict[str, str]) -> dict:
    """Env whose PATH starts with shell wrappers; ``@REAL@`` is the real tool."""
    bindir = tmp / "wrap-bin"
    bindir.mkdir(exist_ok=True)
    bindir.chmod(0o755)
    for name, body in bodies.items():
        wrapper = bindir / name
        wrapper.write_text("#!/bin/sh\n" + body.replace("@REAL@", shlex.quote(pvi.find_tool(name))) + "\n")
        wrapper.chmod(0o755)
    return {**os.environ, "PATH": f"{bindir}{os.pathsep}{os.environ['PATH']}"}


def _assert_cleaned(out_qcow: pathlib.Path, tmp: pathlib.Path, config_dir: str, offset: int = FS_START * SECTOR):
    out_raw = _to_raw(out_qcow, tmp / "check.raw")
    listing = _debugfs(out_raw, f"ls -p {config_dir}", offset)
    assert "interface-mapping.json" not in listing
    assert _debugfs(out_raw, f"cat {config_dir}/config.boot", offset) == CLEAN_CONFIG_BOOT
    out_raw.unlink()


def _leftovers(path: pathlib.Path) -> list[str]:
    return sorted(p.name for p in path.iterdir())


@needs_tools
def test_e2e_hw_id_only_image(tmp_path):
    def populate(root):
        config_dir = root / CONFIG_DIR
        config_dir.mkdir(parents=True)
        (config_dir / "config.boot").write_text(CONFIG_BOOT)

    source = _make_disk(tmp_path, label="gpt", populate=populate)
    out = tmp_path / "out"
    out.mkdir()
    proc = _run_script(source, out / "vyos-clean", "--owner", _owner_arg())
    assert proc.returncode == 0, proc.stderr
    assert "interface-mapping.json" not in proc.stdout
    assert "2 hw-id line(s)" in proc.stdout
    _assert_cleaned(out / "vyos-clean" / "disk.qcow2", tmp_path, f"/{CONFIG_DIR}")


@needs_tools
def test_e2e_flat_config_layout(tmp_path):
    def populate(root):
        (root / "config").mkdir()
        (root / "config" / "interface-mapping.json").write_text(MAPPING)
        (root / "config" / "config.boot").write_text(CONFIG_BOOT)

    source = _make_disk(tmp_path, label="gpt", populate=populate)
    out = tmp_path / "out"
    out.mkdir()
    proc = _run_script(source, out / "vyos-clean", "--owner", _owner_arg())
    assert proc.returncode == 0, proc.stderr
    _assert_cleaned(out / "vyos-clean" / "disk.qcow2", tmp_path, "/config")


@needs_tools
def test_e2e_bare_disk_without_partition_table(tmp_path):
    source = _make_disk(tmp_path, label="bare", populate=_populate_vyos)
    out = tmp_path / "out"
    out.mkdir()
    proc = _run_script(source, out / "vyos-clean", "--owner", _owner_arg())
    assert proc.returncode == 0, proc.stderr
    assert "byte offset 0" in proc.stdout
    _assert_cleaned(out / "vyos-clean" / "disk.qcow2", tmp_path, f"/{CONFIG_DIR}", offset=0)


@needs_tools
@pytest.mark.parametrize("dirname", ["sp ace", "qu\"ote's", "qu?stion"])
def test_e2e_unusual_parent_paths(tmp_path, dirname):
    source = _make_disk(tmp_path, label="gpt", populate=_populate_vyos)
    qemu = tmp_path / dirname / "images" / "qemu"
    qemu.mkdir(parents=True)
    proc = _run_script(source, qemu / "vyos-clean", "--owner", _owner_arg())
    assert proc.returncode == 0, proc.stderr
    assert _leftovers(qemu) == ["vyos-clean"]
    assert _leftovers(qemu.parent) == ["qemu"]  # scratch removed from the images directory
    _assert_cleaned(qemu / "vyos-clean" / "disk.qcow2", tmp_path, f"/{CONFIG_DIR}")


@needs_tools
def test_e2e_scratch_lives_outside_the_image_directory(tmp_path):
    source = _make_disk(tmp_path, label="gpt", populate=_populate_vyos)
    qemu = tmp_path / "images" / "qemu"
    qemu.mkdir(parents=True)
    record = tmp_path / "record"
    env = _wrap_tools(tmp_path, {"qemu-img": f'echo "$*" >> {shlex.quote(str(record))}\nexec @REAL@ "$@"'})
    proc = _run_script(source, qemu / "vyos-clean", "--owner", _owner_arg(), env=env)
    assert proc.returncode == 0, proc.stderr
    lines = record.read_text().splitlines()
    assert any(f"{tmp_path / 'images' / '.prepare-vyos-'}" in line for line in lines)
    assert not any(str(qemu / ".prepare-vyos-") in line for line in lines)


@needs_tools
def test_e2e_backing_file_and_non_qcow2_sources_are_refused(tmp_path):
    qemu_img = pvi.find_tool("qemu-img")
    base = tmp_path / "base.qcow2"
    _sh([qemu_img, "create", "-q", "-f", "qcow2", str(base), "1M"])
    overlay = tmp_path / "overlay.qcow2"
    _sh([qemu_img, "create", "-q", "-f", "qcow2", "-b", str(base), "-F", "qcow2", str(overlay)])
    not_qcow = tmp_path / "plain.qcow2"
    not_qcow.write_bytes(b"\0" * 4096)
    out = tmp_path / "out"
    out.mkdir()
    proc = _run_script(overlay, out / "vyos-clean", "--owner", _owner_arg())
    assert proc.returncode != 0
    assert "backing file" in proc.stderr
    proc = _run_script(not_qcow, out / "vyos-clean", "--owner", _owner_arg())
    assert proc.returncode != 0
    assert _leftovers(out) == []


_DROP_WRITES = (
    'if [ "$1" = "-w" ] && [ "$2" = "-f" ]; then grep -v "^write " "$3" > "$3.new"; mv "$3.new" "$3"; fi\n'
    'exec @REAL@ "$@"'
)
_NOOP_WRITES = 'if [ "$1" = "-w" ] && [ "$2" = "-f" ]; then exit 0; fi\nexec @REAL@ "$@"'


@needs_tools
@pytest.mark.parametrize(
    "tool, body, message",
    [
        ("debugfs", _DROP_WRITES, "missing after the rewrite"),
        ("debugfs", _NOOP_WRITES, "still present"),
        ("e2fsck", 'if [ "$1" = "-fn" ]; then echo broken; exit 4; fi\nexec @REAL@ "$@"', "e2fsck reports problems"),
    ],
)
def test_e2e_failed_verification_creates_nothing(tmp_path, tool, body, message):
    source = _make_disk(tmp_path, label="gpt", populate=_populate_vyos)
    out = tmp_path / "out"
    out.mkdir()
    env = _wrap_tools(tmp_path, {tool: body})
    proc = _run_script(source, out / "vyos-clean", "--owner", _owner_arg(), env=env)
    assert proc.returncode != 0
    assert "verification failed" in proc.stderr and message in proc.stderr
    assert _leftovers(out) == []
    assert not [n for n in _leftovers(tmp_path) if n.startswith(".prepare-vyos-")]


@needs_tools
def test_e2e_journal_recovery_runs_on_the_copy_only(tmp_path):
    source = _make_disk(tmp_path, label="gpt", populate=_populate_vyos, needs_recovery=True)
    before = _sha256(source)
    source_raw = _to_raw(source, tmp_path / "source.raw")
    assert pvi.fs_needs_recovery(_debugfs(source_raw, "stats"))
    source_raw.unlink()
    out = tmp_path / "out"
    out.mkdir()
    proc = _run_script(source, out / "vyos-clean", "--owner", _owner_arg())
    assert proc.returncode == 0, proc.stderr + proc.stdout
    assert "needs journal recovery" in proc.stdout
    assert _sha256(source) == before
    out_raw = _to_raw(out / "vyos-clean" / "disk.qcow2", tmp_path / "out.raw")
    assert not pvi.fs_needs_recovery(_debugfs(out_raw, "stats"))
    assert _debugfs(out_raw, f"cat /{CONFIG_DIR}/config.boot") == CLEAN_CONFIG_BOOT


@needs_tools
def test_e2e_unrecoverable_journal_is_refused(tmp_path):
    source = _make_disk(tmp_path, label="gpt", populate=_populate_vyos, needs_recovery=True)
    out = tmp_path / "out"
    out.mkdir()
    env = _wrap_tools(tmp_path, {"e2fsck": 'if [ "$2" = "-fy" ] || [ "$1" = "-fy" ]; then exit 0; fi\nexec @REAL@ "$@"'})
    proc = _run_script(source, out / "vyos-clean", "--owner", _owner_arg(), env=env)
    assert proc.returncode != 0
    assert "still needs journal recovery" in proc.stderr
    assert _leftovers(out) == []


@needs_tools
def test_e2e_privileges(tmp_path):
    """Root drops to the owner of DEST's parent; non-root refuses an --owner it cannot apply."""
    if os.geteuid() != 0:
        source = _make_disk(tmp_path, label="gpt", populate=_populate_vyos)
        out = tmp_path / "out"
        out.mkdir()
        proc = _run_script(source, out / "vyos-clean", "--owner", f"{os.getuid() + 1}:{os.getgid()}")
        assert proc.returncode != 0
        assert "needs root" in proc.stderr
        assert _leftovers(out) == []
        return

    uid = 12345
    base = pathlib.Path(tempfile.mkdtemp(prefix="pvi-root-"))
    try:
        base.chmod(0o755)
        build = base / "build"
        build.mkdir()
        qcow = _make_disk(build, label="gpt", populate=_populate_vyos)
        src_dir = base / "src"
        src_dir.mkdir()
        src_dir.chmod(0o755)
        source = src_dir / "hda.qcow2"
        shutil.move(qcow, source)
        source.chmod(0o644)

        images = base / "images"
        qemu = images / "qemu"
        qemu.mkdir(parents=True)
        for directory in (images, qemu):
            os.chown(directory, uid, uid)
            directory.chmod(0o755)
        record = base / "record"
        record.write_text("")
        record.chmod(0o666)
        prologue = f'echo "$(id -u) $0 $*" >> {shlex.quote(str(record))}\nexec @REAL@ "$@"'
        env = _wrap_tools(base, {name: prologue for name in ("qemu-img", "sfdisk", "debugfs", "e2fsck")})

        dest = qemu / "vyos-clean"
        proc = _run_script(src_dir, dest, env=env)
        assert proc.returncode == 0, proc.stderr + proc.stdout
        for path in (dest, dest / "hda.qcow2"):
            st = path.stat()
            assert (st.st_uid, st.st_gid) == (uid, uid), path
        calls = [line.split(" ", 1) for line in record.read_text().splitlines()]
        assert calls and {uid_text for uid_text, _ in calls} == {str(uid)}
        assert any(str(images / ".prepare-vyos-") in rest for _, rest in calls)
        _assert_cleaned(dest / "hda.qcow2", base, f"/{CONFIG_DIR}")

        # An --owner that would need root once privileges are dropped is refused.
        proc = _run_script(src_dir, qemu / "other", "--owner", "0:0", env=env)
        assert proc.returncode != 0 and "would need root" in proc.stderr
        assert not (qemu / "other").exists()

        # A parent the image owner shares with others is not trusted.
        qemu.chmod(0o775)
        proc = _run_script(src_dir, qemu / "other", env=env)
        assert proc.returncode != 0 and "writable" in proc.stderr
        assert not (qemu / "other").exists()
        qemu.chmod(0o755)

        # A root-owned parent keeps root and honours --owner.
        rootdir = base / "rootimages"
        rootdir.mkdir()
        rootdir.chmod(0o755)
        proc = _run_script(src_dir, rootdir / "vyos-clean", "--owner", f"{uid}:{uid}")
        assert proc.returncode == 0, proc.stderr
        assert (rootdir / "vyos-clean").stat().st_uid == uid
        assert (rootdir / "vyos-clean" / "hda.qcow2").stat().st_uid == uid
    finally:
        shutil.rmtree(base, ignore_errors=True)


@needs_tools
def test_e2e_sigterm_cleans_up_what_it_created(tmp_path):
    import signal
    import time

    source = _make_disk(tmp_path, label="gpt", populate=_populate_vyos)
    images = tmp_path / "images"
    qemu = images / "qemu"
    qemu.mkdir(parents=True)
    started = tmp_path / "started"
    env = _wrap_tools(tmp_path, {"sfdisk": f"touch {shlex.quote(str(started))}\nexec sleep 60"})
    proc = subprocess.Popen(
        [sys.executable, str(SCRIPT), str(source), str(qemu / "vyos-clean"), "--owner", _owner_arg()],
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    try:
        deadline = time.time() + 30
        while not started.exists() and time.time() < deadline:
            time.sleep(0.05)
        assert started.exists()
        assert (qemu / "vyos-clean").is_dir()  # claimed up front
        proc.send_signal(signal.SIGTERM)
        assert proc.wait(timeout=30) == 128 + signal.SIGTERM
    finally:
        proc.kill()
        proc.communicate()
    assert _leftovers(qemu) == []
    assert _leftovers(images) == ["qemu"]
