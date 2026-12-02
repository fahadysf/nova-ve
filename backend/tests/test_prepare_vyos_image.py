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
import shutil
import subprocess
import sys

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

TOOL_NAMES = ("qemu-img", "sfdisk", "mkfs.ext4", "debugfs")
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


def _make_disk(tmp: pathlib.Path, *, label: str, populate) -> pathlib.Path:
    """Build ``<tmp>/disk.qcow2``: dummy partition 1, ext4 partition 2."""
    root = tmp / "rootfs"
    root.mkdir()
    populate(root)
    fs_img = tmp / "fs.img"
    _sh([pvi.find_tool("mkfs.ext4"), "-F", "-q", "-d", str(root), str(fs_img), f"{FS_SECTORS * SECTOR // 1024}k"])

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
    qcow = tmp / "disk.qcow2"
    _sh([pvi.find_tool("qemu-img"), "convert", "-O", "qcow2", str(raw), str(qcow)])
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
    (root / "boot" / "grub").mkdir()
    (root / "boot" / "grub" / "grub.cfg").write_text("# grub\n")


def _populate_other(root: pathlib.Path) -> None:
    (root / "etc").mkdir()
    (root / "etc" / "hostname").write_text("not-vyos\n")


def _debugfs(raw: pathlib.Path, command: str) -> str:
    target = f"{raw}?offset={FS_START * SECTOR}"
    proc = subprocess.run(
        [pvi.find_tool("debugfs"), "-R", command, target], capture_output=True, check=True
    )
    return proc.stdout.decode()


def _to_raw(qcow: pathlib.Path, raw: pathlib.Path) -> pathlib.Path:
    _sh([pvi.find_tool("qemu-img"), "convert", "-O", "raw", str(qcow), str(raw)])
    return raw


def _run_script(*args) -> subprocess.CompletedProcess:
    return subprocess.run([sys.executable, str(SCRIPT), *map(str, args)], capture_output=True, text=True)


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


def test_source_directory_needs_exactly_one_qcow2(tmp_path):
    image_dir = tmp_path / "src"
    image_dir.mkdir()
    (image_dir / "a.qcow2").write_bytes(b"x")
    (image_dir / "b.qcow2").write_bytes(b"x")
    proc = _run_script(image_dir, tmp_path / "vyos-clean")
    assert proc.returncode != 0
    assert "exactly one *.qcow2" in proc.stderr
    assert not (tmp_path / "vyos-clean").exists()


def test_check_tools_names_missing_package(monkeypatch):
    monkeypatch.setattr(pvi, "find_tool", lambda name: None)
    with pytest.raises(pvi.PrepareError) as excinfo:
        pvi.check_tools()
    message = str(excinfo.value)
    assert "qemu-utils" in message and "fdisk" in message and "e2fsprogs" in message
