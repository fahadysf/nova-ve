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
import re
import resource
import shlex
import struct
import shutil
import signal
import subprocess
import sys
import threading
import time
import types
import zlib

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
# The tool refuses root, so tests that run it for real skip as root, except the
# one that checks the refusal itself (needs_disk_tools).
needs_disk_tools = pytest.mark.skipif(
    bool(MISSING_TOOLS), reason=f"missing disk tools: {', '.join(MISSING_TOOLS)}"
)
needs_tools = pytest.mark.skipif(
    bool(MISSING_TOOLS) or os.geteuid() == 0,
    reason=f"missing disk tools ({', '.join(MISSING_TOOLS)}) or running as root",
)


def test_ci_has_image_tools():
    if os.environ.get("CI"):
        assert not MISSING_TOOLS, f"CI must provide {MISSING_TOOLS} so the VyOS image tests run"
        assert os.geteuid() != 0, "CI must run the VyOS image tests as a non-root user"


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


def test_parse_ls_p_keep_dots():
    text = "/2/40755/0/0/./1024/\n/2/40755/0/0/../1024/\n"
    assert parse_names(text, keep_dots=True) == [".", ".."]
    assert parse_names(text) == []


def parse_names(text, keep_dots=False):
    return [e.name for e in pvi.parse_ls_p(text, keep_dots)]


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


def test_resolve_source_needs_exactly_one_qcow2(tmp_path):
    (tmp_path / "a.qcow2").write_bytes(b"x")
    assert pvi.resolve_source(str(tmp_path)).endswith("a.qcow2")
    (tmp_path / "b.qcow2").write_bytes(b"x")
    with pytest.raises(pvi.PrepareError, match="exactly one"):
        pvi.resolve_source(str(tmp_path))
    with pytest.raises(pvi.PrepareError, match="not found"):
        pvi.resolve_source(str(tmp_path / "nope"))


def test_check_parent(tmp_path, monkeypatch):
    parent = tmp_path / "qemu"
    parent.mkdir()
    parent.chmod(0o755)
    pvi.check_parent(str(parent))
    parent.chmod(0o775)
    with pytest.raises(pvi.PrepareError, match="group- or world-writable"):
        pvi.check_parent(str(parent))
    parent.chmod(0o757)
    with pytest.raises(pvi.PrepareError, match="group- or world-writable"):
        pvi.check_parent(str(parent))
    parent.chmod(0o755)
    monkeypatch.setattr(pvi.os, "geteuid", lambda: os.stat(parent).st_uid + 1)
    with pytest.raises(pvi.PrepareError, match="not owned"):
        pvi.check_parent(str(parent))
    with pytest.raises(pvi.PrepareError, match="not a directory"):
        pvi.check_parent(__file__)
    with pytest.raises(pvi.PrepareError, match="cannot stat"):
        pvi.check_parent(str(tmp_path / "missing"))


def test_root_is_refused_before_anything_is_touched(tmp_path, monkeypatch, capsys):
    source = tmp_path / "src.qcow2"
    source.write_bytes(b"x")
    parent = tmp_path / "images"
    _mkdir(parent)
    monkeypatch.setattr(pvi.os, "geteuid", lambda: 0)
    handlers = {s_: signal.getsignal(s_) for s_ in pvi.HANDLED_SIGNALS}
    assert pvi.main([str(source), str(parent / "vyos-clean")]) == 1
    assert {s_: signal.getsignal(s_) for s_ in pvi.HANDLED_SIGNALS} == handlers  # main restores them
    err = capsys.readouterr().err
    assert "root is refused" in err and "sudo -u nova-ve python3 -I" in err
    assert _leftovers(parent) == []
    assert _leftovers(tmp_path) == ["images", "src.qcow2"]


def test_printable_neutralises_terminal_escapes():
    nasty = b'{"a": "\x1b[2J\x07 \xe2\x80\xae"}\n'
    shown = pvi.printable(nasty)
    assert "\x1b" not in shown and "\x07" not in shown and "\u202e" not in shown
    assert shown.startswith("'") and "\\x1b" in shown
    assert pvi.printable("x" * 600).endswith("'...")


def test_no_owner_option():
    with pytest.raises(SystemExit):
        pvi.main(["a", "b", "--owner", "x"])


def test_source_problem():
    me = os.geteuid()
    regular = stat_mode = 0o100644
    fake = lambda mode, uid: types.SimpleNamespace(st_mode=mode, st_uid=uid)  # noqa: E731
    assert pvi.source_problem(fake(regular, me)) is None
    assert pvi.source_problem(fake(regular, 0)) is None  # root-owned is trusted
    assert "owned by root or the user" in pvi.source_problem(fake(regular, me + 1000))
    assert "group- or world-writable" in pvi.source_problem(fake(0o100664, me))
    assert "group- or world-writable" in pvi.source_problem(fake(0o100646, me))
    assert "not a regular file" in pvi.source_problem(fake(0o040755, me))  # directory
    assert "not a regular file" in pvi.source_problem(fake(0o010644, me))  # fifo
    del stat_mode


def test_fs_has_external_journal():
    internal = "Journal features:         (none)\nJournal inode:            8\nJournal backup:           inode blocks\n"
    assert not pvi.fs_has_external_journal(internal)
    assert pvi.fs_has_external_journal(internal + "Journal device:           0x0801\n")
    assert pvi.fs_has_external_journal("Journal UUID:             6cb4a7a4-aaaa-bbbb-cccc-0123456789ab\n")


def test_signals_are_held_inside_the_blocked_section():
    seen = []
    previous = signal.signal(signal.SIGHUP, lambda signum, frame: seen.append(signum))
    try:
        with pvi._signals_blocked():
            # The mask is per thread: aim at this thread, as other tests in the
            # suite can leave threads running that would accept a process signal.
            signal.pthread_kill(threading.get_ident(), signal.SIGHUP)
            time.sleep(0.05)
            assert seen == []
        assert seen == [signal.SIGHUP]
    finally:
        signal.signal(signal.SIGHUP, previous)


def test_parse_stat_size_takes_the_inode_size_not_the_fragment_size():
    text = (
        "Inode: 13   Type: regular    Mode:  0644   Flags: 0x80000\n"
        "User:     0   Group:     0   Project:     0   Size: 17179869184\n"
        "Fragment:  Address: 0    Number: 0    Size: 0\n"
    )
    assert pvi.parse_stat_size(text) == 17179869184
    assert pvi.parse_stat_size("nothing") is None


def test_check_rewritable():
    plain = "Inode: 13   Type: regular    Mode:  0644   Flags: 0x80000\nUser: 0 Group: 0 Project: 0 Size: 5\n"
    pvi.check_rewritable(plain, "/c")
    with pytest.raises(pvi.PrepareError, match="immutable"):
        pvi.check_rewritable(plain.replace("0x80000", "0x80010"), "/c")
    with pytest.raises(pvi.PrepareError, match="append-only"):
        pvi.check_rewritable(plain.replace("0x80000", "0x80020"), "/c")
    with pytest.raises(pvi.PrepareError, match="extended attributes"):
        pvi.check_rewritable(plain + 'Extended attributes:\n  user.test (5) = "value"\n', "/c")


def test_parse_fs_bytes():
    assert pvi.parse_fs_bytes("Block count:              2048\nBlock size:               4096\n") == 2048 * 4096
    assert pvi.parse_fs_bytes("Block size: 1024\n") is None


def test_parse_size():
    assert pvi.parse_size("123") == 123
    assert pvi.parse_size("512m") == 512 << 20
    assert pvi.parse_size("64G") == 64 << 30
    assert pvi.parse_size("2T") == 2 << 40
    with pytest.raises(Exception, match="not a size"):
        pvi.parse_size("lots")


def test_check_partitions():
    assert pvi.check_partitions([(4096, 100), (0, 4096)]) == [(0, 4096), (4096, 100)]
    with pytest.raises(pvi.PrepareError, match="overlapping"):
        pvi.check_partitions([(0, 5000), (4096, 100)])
    with pytest.raises(pvi.PrepareError, match="overlapping"):
        pvi.check_partitions([(512, 100), (512, 100)])
    with pytest.raises(pvi.PrepareError, match="at most 16"):
        pvi.check_partitions([(i * 10, 10) for i in range(17)])
    assert len(pvi.check_partitions([(i * 10, 10) for i in range(16)])) == 16


GIB = 1 << 30


@pytest.mark.parametrize(
    "kwargs, message",
    [
        (dict(scratch_free=10 * GIB, dest_free=100 * GIB, same_fs=False, virtual=10 * GIB), "scratch copy"),
        (dict(scratch_free=100 * GIB, dest_free=1 << 20, same_fs=False, virtual=GIB), "for the output"),
        (dict(scratch_free=100 * GIB, dest_free=100 * GIB, same_fs=True, virtual=96 * GIB), "less than"),
    ],
)
def test_check_space_refuses(kwargs, message):
    with pytest.raises(pvi.PrepareError, match=message):
        pvi.check_space(fs_total=100 * GIB, source_bytes=100 << 20, **kwargs)


def test_check_space_accepts_with_margin():
    pvi.check_space(
        scratch_free=100 * GIB, dest_free=100 * GIB, fs_total=100 * GIB, same_fs=False, virtual=GIB, source_bytes=1 << 20
    )
    pvi.check_space(
        scratch_free=100 * GIB, dest_free=100 * GIB, fs_total=100 * GIB, same_fs=True, virtual=GIB, source_bytes=1 << 20
    )


def test_run_caps_captured_output_and_kills_the_child():
    code = "import sys; sys.stdout.write('x' * 100000); sys.stdout.flush()"
    with pytest.raises(pvi.PrepareError, match="printed more than"):
        pvi.run([sys.executable, "-c", code], max_output=1000)
    code = "import sys; sys.stderr.write('x' * 100000); sys.stderr.flush()"
    with pytest.raises(pvi.PrepareError, match="printed more than"):
        pvi.run([sys.executable, "-c", code], max_output=1000)
    proc = pvi.run([sys.executable, "-c", "print('ok')"], max_output=1000)
    assert proc.stdout == b"ok\n" and proc.returncode == 0


def test_run_raises_on_failure_when_checking_and_quotes_stderr():
    code = "import sys; sys.stderr.write('bad \\x1b[31m'); sys.exit(3)"
    with pytest.raises(pvi.PrepareError) as excinfo:
        pvi.run([sys.executable, "-c", code])
    message = str(excinfo.value)
    assert "exit 3" in message and "\\x1b[31m" in message and "\x1b" not in message
    assert pvi.run([sys.executable, "-c", code], check=False).returncode == 3


def test_scaled_timeout():
    assert pvi.scaled_timeout(1 << 20, 600) == 600
    assert pvi.scaled_timeout(64 << 30, 600) == 1024
    assert pvi.scaled_timeout(1 << 40, 120) == 16384


def test_run_kills_a_tool_that_overruns_its_time_limit():
    started = time.time()
    with pytest.raises(pvi.PrepareError, match="did not finish within"):
        pvi.run([sys.executable, "-c", "import time; time.sleep(30)"], timeout=0.5)
    assert time.time() - started < 10


def test_run_kills_a_tool_that_closes_its_pipes_and_keeps_running():
    code = "import os, time; os.close(1); os.close(2); time.sleep(30)"
    started = time.time()
    with pytest.raises(pvi.PrepareError, match="did not finish within"):
        pvi.run([sys.executable, "-c", code], timeout=0.5)
    assert time.time() - started < 10


def _qcow2_header(version=3, backing=0, incompatible=0):
    header = b"QFI\xfb" + struct.pack(">IQI", version, backing, 0)
    header = header.ljust(72, b"\0")
    return header + struct.pack(">Q", incompatible) if version == 3 else header


def test_check_qcow2_header():
    pvi.check_qcow2_header(_qcow2_header(2))
    pvi.check_qcow2_header(_qcow2_header(3))
    pvi.check_qcow2_header(_qcow2_header(3, incompatible=1 << 4))  # other feature bits are qemu-img's to judge
    with pytest.raises(pvi.PrepareError, match="not a qcow2"):
        pvi.check_qcow2_header(b"\0" * 100)
    with pytest.raises(pvi.PrepareError, match="not a qcow2"):
        pvi.check_qcow2_header(b"QFI")
    for version in (1, 4):
        with pytest.raises(pvi.PrepareError, match="version"):
            pvi.check_qcow2_header(_qcow2_header(version))
    with pytest.raises(pvi.PrepareError, match="backing file"):
        pvi.check_qcow2_header(_qcow2_header(3, backing=512))
    with pytest.raises(pvi.PrepareError, match="backing file"):
        pvi.check_qcow2_header(_qcow2_header(2, backing=512))
    with pytest.raises(pvi.PrepareError, match="external data file"):
        pvi.check_qcow2_header(_qcow2_header(3, incompatible=1 << 2))
    with pytest.raises(pvi.PrepareError, match="truncated"):
        pvi.check_qcow2_header(_qcow2_header(3)[:76])


def test_check_free(monkeypatch):
    def fs(free_mib, total_mib):
        return types.SimpleNamespace(f_bavail=free_mib * 256, f_frsize=4096, f_blocks=total_mib * 256)

    def free_on(free_mib, total_mib):
        monkeypatch.setattr(pvi.os, "statvfs", lambda target: fs(free_mib, total_mib))

    # Writing 100 MiB needs 10 MiB + 16 MiB margin on top, and a reserve of min(5%, 5 GiB).
    free_on(6000, 100_000)  # 126 MiB + 5000 MiB reserve
    pvi.check_free("x", 100 << 20, "do it")
    free_on(5100, 100_000)  # the data and margin fit, the reserve does not
    with pytest.raises(pvi.PrepareError, match="not enough free space to do it"):
        pvi.check_free("x", 100 << 20, "do it")
    free_on(100, 100_000)
    with pytest.raises(pvi.PrepareError, match="not enough free space"):
        pvi.check_free("x", 100 << 20, "do it")
    free_on(300, 1000)  # 126 MiB + 50 MiB reserve
    pvi.check_free("x", 100 << 20, "do it")
    free_on(150, 1000)
    with pytest.raises(pvi.PrepareError, match="not enough free space"):
        pvi.check_free("x", 100 << 20, "do it")


def test_scratch_candidates(tmp_path):
    grand = tmp_path / "images"
    parent = grand / "qemu"
    parent.mkdir(parents=True)
    grand.chmod(0o755)
    shared = tmp_path / "shared-tmp"
    shared.mkdir()
    shared.chmod(0o1777)
    assert pvi.scratch_candidates(str(parent), str(shared)) == [str(grand), str(shared)]
    # Writable by others: not a place for a scratch copy.
    for mode in (0o775, 0o757):
        grand.chmod(mode)
        assert pvi.scratch_candidates(str(parent), str(shared)) == [str(shared)]
    grand.chmod(0o755)
    # Not owned by us: keep the large scratch file out of it.
    assert pvi.scratch_candidates(str(parent), str(shared), euid=os.geteuid() + 1) == [str(shared)]
    # A shared temp dir without its sticky bit lets others swap what we create in it.
    shared.chmod(0o777)
    assert pvi.scratch_candidates(str(parent), str(shared)) == [str(grand)]
    shared.chmod(0o700)  # private, so safe without the sticky bit
    assert pvi.scratch_candidates(str(parent), str(shared)) == [str(grand), str(shared)]
    assert pvi.scratch_candidates(str(parent), str(tmp_path / "missing")) == [str(grand)]
    # A "?" in the path is fine: the tools reach the scratch files through /proc/self/fd.
    odd = tmp_path / "what?" / "qemu"
    odd.mkdir(parents=True)
    odd.parent.chmod(0o755)
    assert pvi.scratch_candidates(str(odd), str(shared)) == [str(odd.parent), str(shared)]


def test_remove_scratch_deletes_the_big_file_first_and_warns_on_leftovers(tmp_path, monkeypatch, capsys):
    scratch = tmp_path / ".prepare-vyos-x"
    scratch.mkdir()
    (scratch / "disk.raw").write_bytes(b"x")
    (scratch / "other").write_bytes(b"y")
    fd = os.open(scratch, os.O_RDONLY | os.O_DIRECTORY)
    order = []
    real_unlink = os.unlink

    def recording_unlink(name, *args, **kwargs):
        order.append(name)
        return real_unlink(name, *args, **kwargs)

    def failing_rmdir(path, *args, **kwargs):
        raise OSError("busy")

    try:
        monkeypatch.setattr(pvi.os, "unlink", recording_unlink)
        monkeypatch.setattr(pvi.os, "rmdir", failing_rmdir)
        pvi.remove_scratch(str(scratch), fd)
        assert order[0] == "disk.raw" and sorted(order[:2]) == ["disk.raw", "other"]
        assert os.listdir(scratch) == []  # the files went through the descriptor even though rmdir failed
        err = capsys.readouterr().err
        assert "warning" in err and ".prepare-vyos-x" in err
        monkeypatch.undo()
        pvi.remove_scratch(str(scratch), fd)
        assert not scratch.exists()
    finally:
        os.close(fd)


def test_remove_scratch_without_a_descriptor_opens_one(tmp_path):
    scratch = tmp_path / ".prepare-vyos-y"
    scratch.mkdir()
    (scratch / "disk.raw").write_bytes(b"x")
    pvi.remove_scratch(str(scratch), None)
    assert not scratch.exists()


def test_output_gid_reads_the_partial_files_own_group(tmp_path):
    (tmp_path / "f").write_bytes(b"x")
    fd = os.open(tmp_path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        assert pvi.output_gid("f", fd) == (tmp_path / "f").stat().st_gid
    finally:
        os.close(fd)


def test_parse_stat_links():
    assert pvi.parse_stat_links("File ACL: 0\nLinks: 2   Blockcount: 2\n") == 2
    assert pvi.parse_stat_links("nothing") is None


def test_journal_is_empty():
    assert pvi.journal_is_empty("Journal starts at block 0, transaction 1\n")
    assert not pvi.journal_is_empty("Journal starts at block 1, transaction 1\nFound expected sequence 1, type 1 (descriptor block) at block 1\n")
    assert not pvi.journal_is_empty("Journal starts at block 0, transaction 1\nFound expected sequence 1, type 2 (commit block) at block 3\n")
    assert not pvi.journal_is_empty("Journal superblock magic number invalid!\n")  # unreadable is not empty
    assert not pvi.journal_is_empty("")


def test_fs_has_journal():
    assert pvi.fs_has_journal("Filesystem features:      has_journal ext_attr extent\n")
    assert not pvi.fs_has_journal("Filesystem features:      ext_attr extent\n")
    assert not pvi.fs_has_journal("Journal features: has_journal\n")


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
    tmp: pathlib.Path,
    *,
    label: str,
    populate,
    mkfs_args=(),
    fs_hook=None,
    table_hook=None,
    fs_sectors: int = FS_SECTORS,
    part_sectors: int | None = None,
) -> pathlib.Path:
    """Build ``<tmp>/disk.qcow2``.

    ``gpt`` / ``dos``: dummy partition 1, ext4 partition 2.  ``bare``: the
    filesystem is the whole disk, with no partition table.
    """
    root = tmp / "rootfs"
    root.mkdir()
    populate(root)
    fs_img = tmp / "fs.img"
    _sh(
        [pvi.find_tool("mkfs.ext4"), "-F", "-q", *mkfs_args, "-d", str(root), str(fs_img)]
        + [f"{fs_sectors * SECTOR // 1024}k"]
    )
    if fs_hook:
        fs_hook(fs_img)

    qcow = tmp / "disk.qcow2"
    if label == "bare":
        _sh([pvi.find_tool("qemu-img"), "convert", "-f", "raw", "-O", "qcow2", str(fs_img), str(qcow)])
    else:
        raw = tmp / "disk.raw"
        with open(raw, "wb") as handle:
            handle.truncate((FS_START + fs_sectors + 2048) * SECTOR)
        own = part_sectors or fs_sectors  # the partition may be smaller than the filesystem put in it
        tail_gpt = tail_dos = ""
        if part_sectors:
            tail_gpt = f"start={FS_START + own}, size={fs_sectors - own}, type=0FC63DAF-8483-4772-8E79-3D69D8477DE4\n"
            tail_dos = f"start={FS_START + own}, size={fs_sectors - own}, type=83\n"
        if label == "gpt":
            script = (
                "label: gpt\n"
                f"start={DUMMY_START}, size={DUMMY_SECTORS}, type=21686148-6449-6E6F-744E-656564454649\n"
                f"start={FS_START}, size={own}, type=0FC63DAF-8483-4772-8E79-3D69D8477DE4\n" + tail_gpt
            )
        else:
            script = (
                "label: dos\n"
                f"start={DUMMY_START}, size={DUMMY_SECTORS}, type=7\n"
                f"start={FS_START}, size={own}, type=83\n" + tail_dos
            )
        _sh([pvi.find_tool("sfdisk"), str(raw)], input=script.encode())
        with open(raw, "r+b") as disk, open(fs_img, "rb") as fs:
            disk.seek(FS_START * SECTOR)
            shutil.copyfileobj(fs, disk)
        if table_hook:
            table_hook(raw)
        _sh([pvi.find_tool("qemu-img"), "convert", "-f", "raw", "-O", "qcow2", str(raw), str(qcow)])
        raw.unlink()
    fs_img.unlink()
    shutil.rmtree(root)
    qcow.chmod(0o644)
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


def _run_script(*args, env=None, umask=None) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, str(SCRIPT), *map(str, args)],
        capture_output=True,
        text=True,
        env=env,
        preexec_fn=(lambda: os.umask(umask)) if umask is not None else None,
    )


@needs_tools
@pytest.mark.parametrize("label", ["gpt", "dos"])
def test_e2e_cleans_copy_and_leaves_source_untouched(tmp_path, label):
    qcow = _make_disk(tmp_path, label=label, populate=_populate_vyos)
    image_dir = tmp_path / "images" / "vyos-src"
    image_dir.mkdir(parents=True)
    _mkdir(image_dir.parent)
    source = image_dir / "virtioa.qcow2"
    shutil.move(qcow, source)
    before = _sha256(source)
    config_path = f"/{CONFIG_DIR}/config.boot"
    # Compare against what mkfs produced for the same file, read before cleaning.
    before_raw = _to_raw(source, tmp_path / "before.raw")
    stat_before = _debugfs(before_raw, f"stat {config_path}")
    before_raw.unlink()

    dest = tmp_path / "images" / "vyos-clean"
    proc = _run_script(image_dir, dest)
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
    _mkdir(dest.parent)
    proc = _run_script(source, dest)
    assert proc.returncode == 0, proc.stderr
    assert "already clean" in proc.stdout
    assert (dest / "disk.qcow2").is_file()


@needs_tools
def test_e2e_refuses_existing_destination(tmp_path):
    source = _make_disk(tmp_path, label="gpt", populate=_populate_vyos)
    dest = tmp_path / "taken"
    dest.mkdir()
    proc = _run_script(source, dest)
    assert proc.returncode != 0
    assert "already exists" in proc.stderr
    assert list(dest.iterdir()) == []


@needs_tools
def test_e2e_dry_run_creates_nothing(tmp_path):
    source = _make_disk(tmp_path, label="gpt", populate=_populate_vyos)
    out = tmp_path / "out"
    _mkdir(out)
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
    _mkdir(out)
    proc = _run_script(source, out / "vyos-clean")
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


def _mkdir(path: pathlib.Path) -> None:
    """Create a destination parent the tool will accept whatever the umask is."""
    path.mkdir(parents=True, exist_ok=True)
    path.chmod(0o755)
    path.parent.chmod(0o755)  # the scratch directory goes here, and must not look shared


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
    _mkdir(out)
    proc = _run_script(source, out / "vyos-clean")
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
    _mkdir(out)
    proc = _run_script(source, out / "vyos-clean")
    assert proc.returncode == 0, proc.stderr
    _assert_cleaned(out / "vyos-clean" / "disk.qcow2", tmp_path, "/config")


@needs_tools
def test_e2e_bare_disk_without_partition_table(tmp_path):
    source = _make_disk(tmp_path, label="bare", populate=_populate_vyos)
    out = tmp_path / "out"
    _mkdir(out)
    proc = _run_script(source, out / "vyos-clean")
    assert proc.returncode == 0, proc.stderr
    assert "byte offset 0" in proc.stdout
    _assert_cleaned(out / "vyos-clean" / "disk.qcow2", tmp_path, f"/{CONFIG_DIR}", offset=0)


@needs_tools
@pytest.mark.parametrize("dirname", ["sp ace", "qu\"ote's", "qu?stion"])
def test_e2e_unusual_parent_paths(tmp_path, dirname):
    source = _make_disk(tmp_path, label="gpt", populate=_populate_vyos)
    qemu = tmp_path / dirname / "images" / "qemu"
    _mkdir(qemu)
    proc = _run_script(source, qemu / "vyos-clean")
    assert proc.returncode == 0, proc.stderr
    assert _leftovers(qemu) == ["vyos-clean"]
    assert _leftovers(qemu.parent) == ["qemu"]  # scratch removed from the images directory
    _assert_cleaned(qemu / "vyos-clean" / "disk.qcow2", tmp_path, f"/{CONFIG_DIR}")


@needs_tools
def test_e2e_backing_file_and_non_qcow2_sources_are_refused(tmp_path):
    qemu_img = pvi.find_tool("qemu-img")
    base = tmp_path / "base.qcow2"
    _sh([qemu_img, "create", "-q", "-f", "qcow2", str(base), "1M"])
    overlay = tmp_path / "overlay.qcow2"
    _sh([qemu_img, "create", "-q", "-f", "qcow2", "-b", str(base), "-F", "qcow2", str(overlay)])
    not_qcow = tmp_path / "plain.qcow2"
    not_qcow.write_bytes(b"\0" * 4096)
    for path in (base, overlay, not_qcow):
        path.chmod(0o644)
    out = tmp_path / "out"
    _mkdir(out)
    proc = _run_script(overlay, out / "vyos-clean")
    assert proc.returncode != 0
    assert "backing file" in proc.stderr
    proc = _run_script(not_qcow, out / "vyos-clean")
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
    _mkdir(out)
    env = _wrap_tools(tmp_path, {tool: body})
    proc = _run_script(source, out / "vyos-clean", env=env)
    assert proc.returncode != 0
    assert "verification failed" in proc.stderr and message in proc.stderr
    assert _leftovers(out) == []
    assert not [n for n in _leftovers(tmp_path) if n.startswith(".prepare-vyos-")]


@needs_tools
@pytest.mark.parametrize("signum", [signal.SIGTERM, signal.SIGINT, signal.SIGHUP])
def test_e2e_signal_cleans_up_what_it_created(tmp_path, signum):
    source = _make_disk(tmp_path, label="gpt", populate=_populate_vyos)
    images = tmp_path / "images"
    qemu = images / "qemu"
    _mkdir(qemu)
    started = tmp_path / "started"
    env = _wrap_tools(tmp_path, {"sfdisk": f"touch {shlex.quote(str(started))}\nexec sleep 60"})
    proc = subprocess.Popen(
        [sys.executable, str(SCRIPT), str(source), str(qemu / "vyos-clean")],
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
        proc.send_signal(signum)
        assert proc.wait(timeout=30) == 128 + signum
    finally:
        proc.kill()
        proc.communicate()
    assert _leftovers(qemu) == []
    assert _leftovers(images) == ["qemu"]


# ---------------------------------------------------------------------------
# End to end: journal recovery and root
# ---------------------------------------------------------------------------

BLOCK = 4096
JOURNAL_MKFS = ("-b", str(BLOCK))


def _mark_free_block_used(fs_img: pathlib.Path) -> None:
    """Damage the filesystem directly (no journal): a free block is marked used in the bitmap."""
    debugfs = pvi.find_tool("debugfs")
    stats = _sh([debugfs, "-R", "stats", str(fs_img)]).stdout.decode()
    bitmap_block = int(re.search(r"block bitmap at (\d+)", stats).group(1))
    free = int(re.search(r"\d+", _sh([debugfs, "-R", "ffb 1 1500", str(fs_img)]).stdout.decode().split(":")[-1]).group())
    bitmap = bytearray(_fs_block(fs_img, bitmap_block))
    bitmap[free // 8] |= 1 << (free % 8)
    with open(fs_img, "r+b") as handle:
        handle.seek(bitmap_block * BLOCK)
        handle.write(bytes(bitmap))


def _set_needs_recovery(fs_img: pathlib.Path) -> None:
    _sh([pvi.find_tool("debugfs"), "-w", "-R", "feature needs_recovery", str(fs_img)])


def _fs_block(fs_img: pathlib.Path, block: int) -> bytes:
    with open(fs_img, "rb") as handle:
        handle.seek(block * BLOCK)
        return handle.read(BLOCK)


def _journal_write(fs_img: pathlib.Path, block: int, data: bytes) -> None:
    """Commit one transaction rewriting ``block``; it stays unreplayed in the journal."""
    assert len(data) == BLOCK
    payload = fs_img.with_suffix(".blk")
    payload.write_bytes(data)
    commands = fs_img.with_suffix(".cmd")
    commands.write_text(f"jo\njw -b {block} {payload}\njc\n")
    _sh([pvi.find_tool("debugfs"), "-w", "-f", str(commands), str(fs_img)])
    payload.unlink()
    commands.unlink()


def _journal_rewrites_config(fs_img: pathlib.Path) -> None:
    out = _sh([pvi.find_tool("debugfs"), "-R", f"bmap /{CONFIG_DIR}/config.boot 0", str(fs_img)]).stdout
    block = int(out.decode().split()[-1])
    old = _fs_block(fs_img, block)
    new = old.replace(b"host-name vyos", b"host-name vyoz")
    assert new != old
    _journal_write(fs_img, block, new)


@needs_disk_tools
def test_e2e_root_is_refused_and_others_are_not(tmp_path):
    source = _make_disk(tmp_path, label="gpt", populate=_populate_vyos)
    out = tmp_path / "out"
    _mkdir(out)
    proc = _run_script(source, out / "vyos-clean")
    if os.geteuid() == 0:
        assert proc.returncode != 0
        assert "root is refused" in proc.stderr
        assert _leftovers(out) == []
        assert not [n for n in _leftovers(tmp_path) if n.startswith(".prepare-vyos-")]
    else:
        assert proc.returncode == 0, proc.stderr
        assert _leftovers(out) == ["vyos-clean"]


# ---------------------------------------------------------------------------
# End to end: source and parent trust, journal health
# ---------------------------------------------------------------------------


@needs_tools
@pytest.mark.parametrize("mode", [0o664, 0o646])
def test_e2e_writable_source_is_refused(tmp_path, mode):
    source = _make_disk(tmp_path, label="gpt", populate=_populate_vyos)
    source.chmod(mode)
    out = tmp_path / "out"
    _mkdir(out)
    proc = _run_script(source, out / "vyos-clean")
    assert proc.returncode != 0
    assert "group- or world-writable" in proc.stderr
    assert _leftovers(out) == []


@needs_tools
@pytest.mark.parametrize("mode", [0o775, 0o757])
def test_e2e_writable_parent_is_refused(tmp_path, mode):
    source = _make_disk(tmp_path, label="gpt", populate=_populate_vyos)
    out = tmp_path / "out"
    _mkdir(out)
    out.chmod(mode)
    proc = _run_script(source, out / "vyos-clean")
    assert proc.returncode != 0
    assert "group- or world-writable" in proc.stderr
    assert _leftovers(out) == []
    assert not [n for n in _leftovers(tmp_path) if n.startswith(".prepare-vyos-")]


@needs_tools
def test_e2e_source_that_changes_during_the_copy_is_refused(tmp_path):
    source = _make_disk(tmp_path, label="gpt", populate=_populate_vyos)
    out = tmp_path / "out"
    _mkdir(out)
    body = (
        '@REAL@ "$@"\nrc=$?\n'
        f'case "$*" in *"-O raw"*) touch -d 2001-01-01 {shlex.quote(str(source))};; esac\nexit $rc'
    )
    proc = _run_script(source, out / "vyos-clean", env=_wrap_tools(tmp_path, {"qemu-img": body}))
    assert proc.returncode != 0
    assert "changed while it was being copied" in proc.stderr
    assert _leftovers(out) == []


@needs_tools
def test_e2e_backing_file_that_appears_during_the_copy_is_refused(tmp_path):
    source = _make_disk(tmp_path, label="gpt", populate=_populate_vyos)
    out = tmp_path / "out"
    _mkdir(out)
    counter = tmp_path / "info-calls"  # one symlink per call: the limits forbid a tool writing a file
    counter.mkdir()
    body = (
        'case "$1" in info)\n'
        f'  ln -s x {shlex.quote(str(counter))}/$$\n'
        f'  if [ "$(ls {shlex.quote(str(counter))} | wc -l)" -ge 2 ]; then\n'
        '    echo \'{"format": "qcow2", "virtual-size": 1, "backing-filename": "/etc/secret"}\'; exit 0\n'
        '  fi;;\nesac\nexec @REAL@ "$@"'
    )
    proc = _run_script(source, out / "vyos-clean", env=_wrap_tools(tmp_path, {"qemu-img": body}))
    assert proc.returncode != 0
    assert "backing file" in proc.stderr
    assert _leftovers(out) == []


# ---------------------------------------------------------------------------
# End to end: untrusted partition tables, terminal escapes, mutation guards
# ---------------------------------------------------------------------------

OVERSIZE_SECTORS = 600_000  # about 293 MiB claimed on a disk of about 12 MiB


def _oversize_mbr_entry(raw: pathlib.Path) -> None:
    with open(raw, "r+b") as handle:
        handle.seek(446 + 16 * 1 + 12)  # second entry: sector count
        handle.write(struct.pack("<I", OVERSIZE_SECTORS))


def _oversize_gpt_entry(raw: pathlib.Path) -> None:
    with open(raw, "r+b") as handle:
        handle.seek(SECTOR)
        header = bytearray(handle.read(92))
        entries_lba, count, entry_size = struct.unpack_from("<QII", header, 72)
        handle.seek(entries_lba * SECTOR)
        entries = bytearray(handle.read(count * entry_size))
        first_lba = struct.unpack_from("<Q", entries, entry_size + 32)[0]
        struct.pack_into("<Q", entries, entry_size + 40, first_lba + OVERSIZE_SECTORS - 1)
        struct.pack_into("<I", header, 88, zlib.crc32(bytes(entries)))
        struct.pack_into("<I", header, 16, 0)
        struct.pack_into("<I", header, 16, zlib.crc32(bytes(header)))
        handle.seek(entries_lba * SECTOR)
        handle.write(entries)
        handle.seek(SECTOR)
        handle.write(header)


def _virtual_size(path: pathlib.Path) -> int:
    out = _sh([pvi.find_tool("qemu-img"), "info", "-f", "qcow2", "--output=json", str(path)]).stdout
    return json.loads(out)["virtual-size"]


@needs_tools
@pytest.mark.parametrize("label, patch", [("dos", _oversize_mbr_entry), ("gpt", _oversize_gpt_entry)])
def test_e2e_oversized_partition_is_clamped_and_the_disk_never_grows(tmp_path, label, patch):
    source = _make_disk(
        tmp_path, label=label, populate=_populate_vyos, table_hook=patch
    )
    out = tmp_path / "out"
    _mkdir(out)
    proc = _run_script(source, out / "vyos-clean")
    assert proc.returncode == 0, proc.stderr + proc.stdout
    assert "clamping it" in proc.stdout
    result = out / "vyos-clean" / "disk.qcow2"
    assert _virtual_size(result) == _virtual_size(source) == DISK_BYTES
    assert result.stat().st_size < 8 * 1024 * 1024
    _assert_cleaned(result, tmp_path, f"/{CONFIG_DIR}")


@needs_tools
@pytest.mark.parametrize(
    "tool, body, message",
    [
        (
            "qemu-img",
            'case "$*" in *"-O raw"*) @REAL@ "$@"; rc=$?; for a; do last=$a; done; truncate -s +1M "$last"; exit $rc;; esac\n'
            'exec @REAL@ "$@"',
            "does not match the source's virtual size",
        ),
        (
            "qemu-img",
            'case "$*" in *"-f raw -O qcow2"*) @REAL@ "$@"; rc=$?; for a; do last=$a; done; '
            '@REAL@ resize "$last" +1M; exit $rc;; esac\nexec @REAL@ "$@"',
            "output's virtual size differs",
        ),
    ],
)
def test_e2e_size_changes_are_refused(tmp_path, tool, body, message):
    source = _make_disk(tmp_path, label="gpt", populate=_populate_vyos)
    out = tmp_path / "out"
    _mkdir(out)
    proc = _run_script(source, out / "vyos-clean", env=_wrap_tools(tmp_path, {tool: body}))
    assert proc.returncode != 0
    assert message in proc.stderr, proc.stderr
    assert _leftovers(out) == []


def _evil_feature_qcow2(path: pathlib.Path) -> None:
    """A qcow2 whose unknown incompatible feature is named with terminal escapes."""
    _sh([pvi.find_tool("qemu-img"), "create", "-q", "-f", "qcow2", str(path), "1M"])
    data = bytearray(path.read_bytes()[:65536])
    offset = struct.unpack(">I", data[100:104])[0]
    while True:
        ext_type, length = struct.unpack(">II", data[offset : offset + 8])
        if ext_type == 0:
            raise AssertionError("no feature name table")
        if ext_type == 0x6803F857:
            break
        offset += 8 + (length + 7) // 8 * 8
    for entry in range(length // 48):
        start = offset + 8 + entry * 48
        if data[start] == 0 and data[start + 1] == 4:  # incompatible bit 4 becomes bit 5
            data[start + 1] = 5
            data[start + 2 : start + 48] = b"\x1b[31mEVIL\x1b[0m".ljust(46, b"\0")
    incompatible = struct.unpack(">Q", data[72:80])[0]
    data[72:80] = struct.pack(">Q", incompatible | (1 << 5))
    path.write_bytes(bytes(data))
    path.chmod(0o644)


@needs_tools
def test_e2e_tool_output_with_escape_sequences_is_neutralised(tmp_path):
    evil = tmp_path / "evil.qcow2"
    _evil_feature_qcow2(evil)
    out = tmp_path / "out"
    _mkdir(out)
    proc = _run_script(evil, out / "vyos-clean")
    assert proc.returncode != 0
    assert "\x1b" not in proc.stderr + proc.stdout
    assert "Unsupported qcow2 feature" in proc.stderr and "EVIL" in proc.stderr
    assert _leftovers(out) == []


@needs_tools
def test_e2e_volume_label_with_escape_sequences_is_neutralised(tmp_path):
    source = _make_disk(
        tmp_path,
        label="gpt",
        populate=_populate_vyos,
        mkfs_args=(*JOURNAL_MKFS, "-O", "^metadata_csum", "-L", "\x1b[31mRED\x1b[0m"),
        fs_hook=_mark_free_block_used,
    )
    out = tmp_path / "out"
    _mkdir(out)
    proc = _run_script(source, out / "vyos-clean")
    assert proc.returncode != 0
    assert "e2fsck reports problems" in proc.stderr
    assert "\x1b" not in proc.stderr + proc.stdout
    assert "\\x1b[31mRED" in proc.stderr  # the label reached the message, quoted
    assert _leftovers(out) == []


@needs_tools
def test_e2e_external_journal_is_refused(tmp_path):
    def external(fs_img):
        _sh([pvi.find_tool("debugfs"), "-w", "-R", "ssv journal_dev 0x801", str(fs_img)])

    source = _make_disk(tmp_path, label="gpt", populate=_populate_vyos, fs_hook=external)
    out = tmp_path / "out"
    _mkdir(out)
    proc = _run_script(source, out / "vyos-clean")
    assert proc.returncode != 0
    assert "external journal" in proc.stderr
    assert _leftovers(out) == []


@needs_tools
def test_e2e_config_dir_emptied_by_the_cleanup_still_verifies(tmp_path):
    def populate(root):
        config_dir = root / CONFIG_DIR
        config_dir.mkdir(parents=True)
        (config_dir / "interface-mapping.json").write_text(MAPPING)

    source = _make_disk(tmp_path, label="gpt", populate=populate)
    out = tmp_path / "out"
    _mkdir(out)
    proc = _run_script(source, out / "vyos-clean")
    assert proc.returncode == 0, proc.stderr
    out_raw = _to_raw(out / "vyos-clean" / "disk.qcow2", tmp_path / "out.raw")
    listing = _debugfs(out_raw, f"ls -p /{CONFIG_DIR}")
    assert "interface-mapping.json" not in listing and "/./" in listing


@needs_tools
@pytest.mark.parametrize(
    "body, message",
    [
        (  # the replacement file reaches the filesystem with other content
            'if [ "$1" = "-w" ] && [ "$2" = "-f" ]; then '
            'p=$(sed -n \'s/^write "\\([^"]*\\)".*/\\1/p\' "$3"); [ -n "$p" ] && echo garbage >> "$p"; fi\n'
            'exec @REAL@ "$@"',
            "does not hold the cleaned content",
        ),
        (  # the mode/uid/gid restore is lost
            'if [ "$1" = "-w" ] && [ "$2" = "-f" ]; then grep -v "^sif " "$3" > "$3.new"; mv "$3.new" "$3"; fi\n'
            'exec @REAL@ "$@"',
            "mode or owner of",
        ),
    ],
)
def test_e2e_config_rewrite_is_verified_byte_for_byte_and_by_metadata(tmp_path, body, message):
    source = _make_disk(tmp_path, label="gpt", populate=_populate_vyos)
    out = tmp_path / "out"
    _mkdir(out)
    proc = _run_script(source, out / "vyos-clean", env=_wrap_tools(tmp_path, {"debugfs": body}))
    assert proc.returncode != 0
    assert message in proc.stderr, proc.stderr
    assert _leftovers(out) == []


@needs_tools
def test_e2e_output_modes_do_not_depend_on_the_umask(tmp_path):
    source = _make_disk(tmp_path, label="gpt", populate=_populate_vyos)
    out = tmp_path / "out"
    _mkdir(out)
    proc = _run_script(source, out / "vyos-clean", umask=0o077)
    assert proc.returncode == 0, proc.stderr
    assert (out / "vyos-clean").stat().st_mode & 0o777 == 0o755
    assert (out / "vyos-clean" / "disk.qcow2").stat().st_mode & 0o777 == 0o644


@needs_tools
def test_signal_during_cleanup_is_ignored(tmp_path, monkeypatch, capsys):
    source = _make_disk(tmp_path, label="gpt", populate=_populate_other)
    out = tmp_path / "out"
    _mkdir(out)
    real_rmtree = shutil.rmtree

    def rmtree_with_signal(path, *args, **kwargs):
        os.kill(os.getpid(), signal.SIGTERM)
        real_rmtree(path, *args, **kwargs)

    monkeypatch.setattr(pvi.shutil, "rmtree", rmtree_with_signal)
    assert pvi.main([str(source), str(out / "vyos-clean")]) == 1
    assert "no VyOS configuration found" in capsys.readouterr().err
    assert _leftovers(out) == []
    assert not [n for n in _leftovers(tmp_path) if n.startswith(".prepare-vyos-")]


# ---------------------------------------------------------------------------
# End to end: resource limits, rewrite safety, descriptor-relative output
# ---------------------------------------------------------------------------


def _debugfs_w(fs_img: pathlib.Path, *commands: str) -> None:
    for command in commands:
        _sh([pvi.find_tool("debugfs"), "-w", "-R", command, str(fs_img)])


CONFIG_PATH = f"/{CONFIG_DIR}/config.boot"


@needs_tools
def test_e2e_declared_virtual_size_above_the_cap_is_refused_before_any_copy(tmp_path):
    big = tmp_path / "big.qcow2"
    _sh([pvi.find_tool("qemu-img"), "create", "-q", "-f", "qcow2", str(big), "1T"])
    big.chmod(0o644)
    out = tmp_path / "out"
    _mkdir(out)
    started = time.time()
    proc = _run_script(big, out / "vyos-clean")
    assert time.time() - started < 30
    assert proc.returncode != 0
    assert "virtual size" in proc.stderr and "--max-virtual-size" in proc.stderr
    assert _leftovers(out) == []
    assert not [n for n in _leftovers(tmp_path) if n.startswith(".prepare-vyos-")]


@needs_tools
def test_e2e_max_virtual_size_flag(tmp_path):
    source = _make_disk(tmp_path, label="gpt", populate=_populate_vyos)
    out = tmp_path / "out"
    _mkdir(out)
    proc = _run_script(source, out / "vyos-clean", "--max-virtual-size", "1M")
    assert proc.returncode != 0 and "virtual size" in proc.stderr
    assert _leftovers(out) == []
    proc = _run_script(source, out / "vyos-clean", "--max-virtual-size", "1G")
    assert proc.returncode == 0, proc.stderr


@needs_tools
def test_e2e_insufficient_free_space_is_refused(tmp_path, monkeypatch, capsys):
    source = _make_disk(tmp_path, label="gpt", populate=_populate_vyos)
    out = tmp_path / "out"
    _mkdir(out)
    tiny = types.SimpleNamespace(f_bavail=10, f_frsize=4096, f_blocks=1_000_000)
    monkeypatch.setattr(pvi.os, "statvfs", lambda path: tiny)
    assert pvi.main([str(source), str(out / "vyos-clean")]) == 1
    assert "not enough free space" in capsys.readouterr().err
    assert _leftovers(out) == []
    assert not [n for n in _leftovers(tmp_path) if n.startswith(".prepare-vyos-")]


@needs_tools
def test_e2e_huge_config_boot_is_refused_without_reading_it(tmp_path):
    source = _make_disk(
        tmp_path,
        label="gpt",
        populate=_populate_vyos,
        fs_hook=lambda fs_img: _debugfs_w(fs_img, f"sif {CONFIG_PATH} size 17179869184"),
    )
    out = tmp_path / "out"
    _mkdir(out)
    started = time.time()
    proc = _run_script(source, out / "vyos-clean")
    assert time.time() - started < 30
    assert proc.returncode != 0
    assert "refusing files over 1 MiB" in proc.stderr
    assert _leftovers(out) == []
    assert not [n for n in _leftovers(tmp_path) if n.startswith(".prepare-vyos-")]


@needs_tools
def test_e2e_runaway_tool_output_is_cut_off_and_nothing_is_left(tmp_path):
    source = _make_disk(tmp_path, label="gpt", populate=_populate_vyos)
    out = tmp_path / "out"
    _mkdir(out)
    body = "head -c 20000000 /dev/zero | tr '\\0' x"
    proc = _run_script(source, out / "vyos-clean", env=_wrap_tools(tmp_path, {"debugfs": body}))
    assert proc.returncode != 0
    assert "printed more than" in proc.stderr
    assert _leftovers(out) == []
    assert not [n for n in _leftovers(tmp_path) if n.startswith(".prepare-vyos-")]


def _populate_many_boot_entries(root: pathlib.Path) -> None:
    _populate_vyos(root)
    for index in range(300):
        (root / "boot" / f"d{index}").mkdir()


def _populate_many_config_dirs(root: pathlib.Path) -> None:
    for index in range(20):
        config_dir = root / "boot" / f"v{index}" / "rw/opt/vyatta/etc/config"
        config_dir.mkdir(parents=True)
        (config_dir / "config.boot").write_text(CLEAN_CONFIG_BOOT)


@needs_tools
@pytest.mark.parametrize(
    "populate, message",
    [(_populate_many_boot_entries, "/boot lists"), (_populate_many_config_dirs, "more than 16 VyOS config")],
)
def test_e2e_listing_caps(tmp_path, populate, message):
    source = _make_disk(tmp_path, label="gpt", populate=populate)
    out = tmp_path / "out"
    _mkdir(out)
    proc = _run_script(source, out / "vyos-clean")
    assert proc.returncode != 0
    assert message in proc.stderr
    assert _leftovers(out) == []


def _overlap_mbr_entries(raw: pathlib.Path) -> None:
    with open(raw, "r+b") as handle:
        handle.seek(446 + 16 * 1 + 8)  # second entry starts inside the first
        handle.write(struct.pack("<I", DUMMY_START + 10))


@needs_tools
def test_e2e_overlapping_partitions_are_refused(tmp_path):
    source = _make_disk(tmp_path, label="dos", populate=_populate_vyos, table_hook=_overlap_mbr_entries)
    out = tmp_path / "out"
    _mkdir(out)
    proc = _run_script(source, out / "vyos-clean")
    assert proc.returncode != 0
    assert "overlapping" in proc.stderr
    assert _leftovers(out) == []


@needs_tools
@pytest.mark.parametrize(
    "hook, message",
    [
        (lambda fs_img: _debugfs_w(fs_img, f"ea_set {CONFIG_PATH} user.test value"), "extended attributes"),
        (lambda fs_img: _debugfs_w(fs_img, f"sif {CONFIG_PATH} flags 0x80010"), "immutable"),
        (lambda fs_img: _debugfs_w(fs_img, f"sif {CONFIG_PATH} flags 0x80020"), "append-only"),
    ],
)
def test_e2e_config_boot_with_xattrs_or_flags_is_not_rewritten(tmp_path, hook, message):
    source = _make_disk(tmp_path, label="gpt", populate=_populate_vyos, fs_hook=hook)
    out = tmp_path / "out"
    _mkdir(out)
    proc = _run_script(source, out / "vyos-clean")
    assert proc.returncode != 0
    assert message in proc.stderr
    assert _leftovers(out) == []


@needs_tools
@pytest.mark.parametrize("mode", [0o600, 0o640, 0o644])
def test_e2e_output_is_no_more_readable_than_the_source(tmp_path, mode):
    source = _make_disk(tmp_path, label="gpt", populate=_populate_vyos)
    source.chmod(mode)
    out = tmp_path / "out"
    _mkdir(out)
    proc = _run_script(source, out / "vyos-clean")
    assert proc.returncode == 0, proc.stderr
    assert (out / "vyos-clean" / "disk.qcow2").stat().st_mode & 0o777 == mode


@needs_tools
def test_e2e_swapping_the_destination_parent_mid_run_does_not_redirect_output(tmp_path):
    source = _make_disk(tmp_path, label="gpt", populate=_populate_vyos)
    images = tmp_path / "images"
    qemu = images / "qemu"
    _mkdir(qemu)
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    moved = images / "qemu.moved"
    body = (  # swap the directory at the very first qemu-img call, before anything is created
        f'if [ ! -e {shlex.quote(str(moved))} ]; then mv {shlex.quote(str(qemu))} {shlex.quote(str(moved))} '
        f'&& ln -s {shlex.quote(str(elsewhere))} {shlex.quote(str(qemu))}; fi\n'
        'exec @REAL@ "$@"'
    )
    proc = _run_script(source, qemu / "vyos-clean", env=_wrap_tools(tmp_path, {"qemu-img": body}))
    assert proc.returncode == 0, proc.stderr
    assert (moved / "vyos-clean" / "disk.qcow2").is_file()
    assert _leftovers(elsewhere) == []


@needs_tools
def test_e2e_paths_in_messages_cannot_carry_escape_sequences(tmp_path):
    source = _make_disk(tmp_path, label="gpt", populate=_populate_vyos)
    out = tmp_path / "out"
    _mkdir(out)
    taken = out / "taken\x1b[31m"
    taken.mkdir()
    proc = _run_script(source, taken)
    assert proc.returncode != 0
    assert "already exists" in proc.stderr
    assert "\x1b" not in proc.stderr + proc.stdout
    proc = _run_script(source, out / "vyos\x1b[31m-clean", "--dry-run")
    assert proc.returncode == 0, proc.stderr
    assert "\x1b" not in proc.stderr + proc.stdout


# ---------------------------------------------------------------------------
# End to end: privacy while writing, late space checks, partition fit, config file kinds
# ---------------------------------------------------------------------------


def _statvfs_big_then_tiny(monkeypatch, big_calls: int):
    big = types.SimpleNamespace(f_bavail=10**9, f_frsize=4096, f_blocks=10**9)
    tiny = types.SimpleNamespace(f_bavail=10, f_frsize=4096, f_blocks=10**9)
    calls = []

    def fake(target):
        calls.append(target)
        return big if len(calls) <= big_calls else tiny

    monkeypatch.setattr(pvi.os, "statvfs", fake)
    return calls


@needs_tools
def test_e2e_partial_output_and_destination_are_private_while_written(tmp_path):
    source = _make_disk(tmp_path, label="gpt", populate=_populate_vyos)
    out = tmp_path / "out"
    _mkdir(out)
    record = tmp_path / "modes"
    body = (
        'case "$*" in *"-f raw -O qcow2"*) @REAL@ "$@"; rc=$?; for a; do last=$a; done; '
        f'stat -L -c %a "${{last%/*}}" "$last" >> {shlex.quote(str(record))}; exit $rc;; esac\n'
        'exec @REAL@ "$@"'
    )
    proc = _run_script(source, out / "vyos-clean", env=_wrap_tools(tmp_path, {"qemu-img": body}))
    assert proc.returncode == 0, proc.stderr
    assert record.read_text().split() == ["700", "600"]  # directory, then the partial file, mid-run
    assert (out / "vyos-clean").stat().st_mode & 0o777 == 0o755  # opened up only at the end


@needs_tools
def test_e2e_space_is_checked_again_before_the_output_is_written(tmp_path, monkeypatch, capsys):
    source = _make_disk(tmp_path, label="gpt", populate=_populate_vyos)
    out = tmp_path / "out"
    _mkdir(out)
    _statvfs_big_then_tiny(monkeypatch, big_calls=2)
    assert pvi.main([str(source), str(out / "vyos-clean")]) == 1
    assert "not enough free space to write the output" in capsys.readouterr().err
    assert _leftovers(out) == []
    assert not [n for n in _leftovers(tmp_path) if n.startswith(".prepare-vyos-")]


@needs_tools
@pytest.mark.parametrize("label", ["gpt", "dos"])
def test_e2e_filesystem_larger_than_its_partition_is_refused(tmp_path, label):
    source = _make_disk(
        tmp_path,
        label=label,
        populate=_populate_vyos,
        fs_sectors=2 * FS_SECTORS,
        part_sectors=FS_SECTORS,
    )
    out = tmp_path / "out"
    _mkdir(out)
    proc = _run_script(source, out / "vyos-clean")
    assert proc.returncode != 0
    assert "could write into the next partition" in proc.stderr
    assert _leftovers(out) == []


@needs_tools
def test_e2e_tool_that_overruns_its_time_limit_is_killed(tmp_path, monkeypatch, capsys):
    source = _make_disk(tmp_path, label="gpt", populate=_populate_vyos)
    out = tmp_path / "out"
    _mkdir(out)
    env = _wrap_tools(tmp_path, {"debugfs": "exec sleep 30"})
    monkeypatch.setenv("PATH", env["PATH"])
    monkeypatch.setattr(pvi, "DEFAULT_TIMEOUT", 1)
    started = time.time()
    assert pvi.main([str(source), str(out / "vyos-clean")]) == 1
    assert time.time() - started < 20
    assert "did not finish within 1 s" in capsys.readouterr().err
    assert _leftovers(out) == []
    assert not [n for n in _leftovers(tmp_path) if n.startswith(".prepare-vyos-")]


@needs_tools
def test_e2e_header_is_checked_before_qemu_img_is_asked(tmp_path):
    qemu_img = pvi.find_tool("qemu-img")
    base = tmp_path / "base.qcow2"
    _sh([qemu_img, "create", "-q", "-f", "qcow2", str(base), "1M"])
    overlay = tmp_path / "overlay.qcow2"
    _sh([qemu_img, "create", "-q", "-f", "qcow2", "-b", str(base), "-F", "qcow2", str(overlay)])
    data_file = tmp_path / "datafile.qcow2"
    data = bytearray(base.read_bytes())
    data[72:80] = struct.pack(">Q", struct.unpack(">Q", data[72:80])[0] | (1 << 2))
    data_file.write_bytes(bytes(data))
    out = tmp_path / "out"
    _mkdir(out)
    for image, message in ((overlay, "backing file"), (data_file, "external data file")):
        image.chmod(0o644)
        record = tmp_path / f"record-{image.name}"
        env = _wrap_tools(tmp_path, {"qemu-img": f'echo "$*" >> {shlex.quote(str(record))}\nexec @REAL@ "$@"'})
        proc = _run_script(image, out / "vyos-clean", env=env)
        assert proc.returncode != 0
        assert message in proc.stderr
        assert not record.exists(), "qemu-img must not be run on a header that already fails"
        assert _leftovers(out) == []


def _populate_symlinked_config(root: pathlib.Path) -> None:
    config_dir = root / CONFIG_DIR
    config_dir.mkdir(parents=True)
    (config_dir / "real.boot").write_text(CONFIG_BOOT)
    os.symlink("real.boot", config_dir / "config.boot")


def _populate_symlinked_mapping(root: pathlib.Path) -> None:
    _populate_vyos(root)
    config_dir = root / CONFIG_DIR
    (config_dir / "interface-mapping.json").unlink()
    (config_dir / "real.json").write_text(MAPPING)
    os.symlink("real.json", config_dir / "interface-mapping.json")


@needs_tools
@pytest.mark.parametrize("populate", [_populate_symlinked_config, _populate_symlinked_mapping])
def test_e2e_symlinked_config_files_are_refused(tmp_path, populate):
    source = _make_disk(tmp_path, label="gpt", populate=populate)
    out = tmp_path / "out"
    _mkdir(out)
    proc = _run_script(source, out / "vyos-clean")
    assert proc.returncode != 0
    assert "is not a regular file" in proc.stderr
    assert _leftovers(out) == []


def _populate_hard_linked_config(root: pathlib.Path) -> None:
    _populate_vyos(root)
    (root / "config").mkdir()
    os.link(root / CONFIG_DIR / "config.boot", root / "config" / "config.boot")


def _populate_same_directory_twice(root: pathlib.Path) -> None:
    config_dir = root / "boot" / "v1" / "rw" / "opt" / "vyatta" / "etc" / "config"
    config_dir.mkdir(parents=True)
    (config_dir / "config.boot").write_text(CONFIG_BOOT)
    os.symlink("boot/v1/rw/opt", root / "opt")  # /opt/vyatta/etc/config is the same directory


@needs_tools
def test_e2e_hard_linked_config_boot_is_refused(tmp_path):
    source = _make_disk(tmp_path, label="gpt", populate=_populate_hard_linked_config)
    out = tmp_path / "out"
    _mkdir(out)
    proc = _run_script(source, out / "vyos-clean")
    assert proc.returncode != 0
    assert "hard link" in proc.stderr
    assert _leftovers(out) == []


@needs_tools
def test_e2e_a_directory_reached_by_two_paths_is_handled_once(tmp_path):
    source = _make_disk(tmp_path, label="gpt", populate=_populate_same_directory_twice)
    out = tmp_path / "out"
    _mkdir(out)
    proc = _run_script(source, out / "vyos-clean")
    assert proc.returncode == 0, proc.stderr
    assert proc.stdout.count("partition at byte offset") == 1
    _assert_cleaned(out / "vyos-clean" / "disk.qcow2", tmp_path, "/boot/v1/rw/opt/vyatta/etc/config")


# ---------------------------------------------------------------------------
# End to end: no journal replay, resource limits on tools, directory identity
# ---------------------------------------------------------------------------

NOT_CLEAN = "was not shut down cleanly (its journal needs recovery)"


@needs_tools
@pytest.mark.parametrize(
    "hook, mkfs_args",
    [
        (_set_needs_recovery, ()),
        (_journal_rewrites_config, JOURNAL_MKFS),  # a real, committed but unreplayed transaction
    ],
)
def test_e2e_filesystem_that_needs_recovery_is_refused_and_nothing_is_touched(tmp_path, hook, mkfs_args):
    source = _make_disk(tmp_path, label="gpt", populate=_populate_vyos, mkfs_args=mkfs_args, fs_hook=hook)
    before = _sha256(source)
    out = tmp_path / "out"
    _mkdir(out)
    record = tmp_path / "e2fsck-calls"
    env = _wrap_tools(tmp_path, {"e2fsck": f'echo "$*" >> {shlex.quote(str(record))}\nexec @REAL@ "$@"'})
    proc = _run_script(source, out / "vyos-clean", env=env)
    assert proc.returncode != 0
    assert (
        "The image's filesystem " + NOT_CLEAN + ". Boot the image once and shut it down cleanly, then run this again."
        in proc.stderr
    )
    assert _sha256(source) == before
    assert _leftovers(out) == []
    assert not [n for n in _leftovers(tmp_path) if n.startswith(".prepare-vyos-")]
    assert not record.exists(), "e2fsck must not be run on an image that needs recovery"


@needs_tools
def test_e2e_recovery_is_refused_even_on_a_partition_without_a_config(tmp_path):
    # needs_recovery on the only ext4 partition of a disk that holds no VyOS config either
    source = _make_disk(tmp_path, label="gpt", populate=_populate_other, fs_hook=_set_needs_recovery)
    out = tmp_path / "out"
    _mkdir(out)
    proc = _run_script(source, out / "vyos-clean")
    assert proc.returncode != 0 and NOT_CLEAN in proc.stderr
    assert _leftovers(out) == []


def _record_limits_body(record_dir: pathlib.Path) -> str:
    """A wrapper that notes the limits it runs under; a symlink per call, since tools may not write files."""
    probe = (
        "import resource; "
        "print(resource.getrlimit(resource.RLIMIT_AS)[0], resource.getrlimit(resource.RLIMIT_FSIZE)[0])"
    )
    return (
        f'ln -s "$(basename "$0") $* | $({shlex.quote(sys.executable)} -c {shlex.quote(probe)})" '
        f'{shlex.quote(str(record_dir))}/$(date +%s%N).$$\n'
        'exec @REAL@ "$@"'
    )


@needs_tools
def test_e2e_every_tool_runs_with_memory_and_file_size_limits(tmp_path):
    source = _make_disk(tmp_path, label="gpt", populate=_populate_vyos)
    out = tmp_path / "out"
    _mkdir(out)
    record = tmp_path / "limits"
    record.mkdir()
    tools = ("qemu-img", "sfdisk", "debugfs", "e2fsck")
    env = _wrap_tools(tmp_path, {name: _record_limits_body(record) for name in tools})
    proc = _run_script(source, out / "vyos-clean", env=env)
    assert proc.returncode == 0, proc.stderr
    unlimited = str(resource.RLIM_INFINITY)
    seen = set()
    for name in sorted(os.listdir(record)):
        line = os.readlink(record / name)
        command, limits = line.split(" | ")
        memory, fsize = limits.split()
        tool = command.split()[0]
        assert memory == str(4 << 30 if tool == "qemu-img" else 1 << 30), line
        if tool == "qemu-img" and " convert " in f" {command} ":
            assert fsize == unlimited, line  # a convert may write the whole image
        elif tool == "debugfs" and command.split()[1] == "-w":
            assert fsize == str(DISK_BYTES), line  # may write only inside the raw copy
        else:
            assert fsize == "0", line  # reads only
        seen.add(tool)
    assert seen == set(tools)


@needs_tools
def test_e2e_a_tool_stopped_by_a_file_size_limit_is_refused(tmp_path):
    source = _make_disk(tmp_path, label="gpt", populate=_populate_vyos)
    out = tmp_path / "out"
    _mkdir(out)
    big = tmp_path / "big"
    # debugfs -w may write DISK_BYTES at most; this one tries to write twice that and dies on SIGXFSZ.
    body = (
        'if [ "$1" = "-w" ]; then\n'
        f'  exec head -c {2 * DISK_BYTES} /dev/zero > {shlex.quote(str(big))}\n'
        "fi\n"
        'exec @REAL@ "$@"'
    )
    proc = _run_script(source, out / "vyos-clean", env=_wrap_tools(tmp_path, {"debugfs": body}))
    assert proc.returncode != 0
    assert "stopped by signal" in proc.stderr
    assert big.stat().st_size <= DISK_BYTES
    assert _leftovers(out) == []


@needs_tools
def test_e2e_a_tool_stopped_by_the_memory_limit_is_refused(tmp_path):
    source = _make_disk(tmp_path, label="gpt", populate=_populate_vyos)
    out = tmp_path / "out"
    _mkdir(out)
    allocate = "x = bytearray(5 << 30)"
    body = f'case "$1" in info) exec {shlex.quote(sys.executable)} -c {shlex.quote(allocate)};; esac\nexec @REAL@ "$@"'
    proc = _run_script(source, out / "vyos-clean", env=_wrap_tools(tmp_path, {"qemu-img": body}))
    assert proc.returncode != 0
    assert "qemu-img failed" in proc.stderr
    assert _leftovers(out) == []


def _populate_hard_linked_versions(root: pathlib.Path) -> None:
    _populate_vyos(root)
    other = root / "boot" / "2026.02.02-0002-rolling" / "rw/opt/vyatta/etc/config"
    other.mkdir(parents=True)
    for name in ("config.boot", "interface-mapping.json"):
        os.link(root / CONFIG_DIR / name, other / name)


@needs_tools
def test_e2e_hard_linked_files_in_a_different_directory_are_refused(tmp_path):
    source = _make_disk(tmp_path, label="gpt", populate=_populate_hard_linked_versions)
    out = tmp_path / "out"
    _mkdir(out)
    proc = _run_script(source, out / "vyos-clean")
    assert proc.returncode != 0
    assert "hard link" in proc.stderr
    assert _leftovers(out) == []


@needs_tools
def test_e2e_scratch_is_reached_through_a_descriptor_outside_the_image_directory(tmp_path):
    source = _make_disk(tmp_path, label="gpt", populate=_populate_vyos)
    qemu = tmp_path / "images" / "qemu"
    _mkdir(qemu)
    record = tmp_path / "record"
    body = (
        'case "$*" in *"-O raw"*) for a; do last=$a; done; '
        f'echo "$last" >> {shlex.quote(str(record))}; readlink -f "$last" >> {shlex.quote(str(record))};; esac\n'
        'exec @REAL@ "$@"'
    )
    proc = _run_script(source, qemu / "vyos-clean", env=_wrap_tools(tmp_path, {"qemu-img": body}))
    assert proc.returncode == 0, proc.stderr
    given, resolved = record.read_text().splitlines()
    assert given.startswith("/proc/self/fd/") and given.endswith("/disk.raw")  # not a path another user can swap
    assert resolved.startswith(str(tmp_path / "images" / ".prepare-vyos-"))  # outside images/qemu
    assert not resolved.startswith(str(qemu))


@needs_tools
def test_e2e_output_hides_a_private_source_from_a_group_the_output_did_not_get(tmp_path, monkeypatch):
    source = _make_disk(tmp_path, label="gpt", populate=_populate_vyos)
    source.chmod(0o640)
    out = tmp_path / "out"
    _mkdir(out)
    assert pvi.main([str(source), str(out / "same-group")]) == 0
    assert (out / "same-group" / "disk.qcow2").stat().st_mode & 0o777 == 0o640
    # A setgid parent would give the output another group than the source's: simulate that.
    monkeypatch.setattr(pvi, "output_gid", lambda name, dir_fd: source.stat().st_gid + 1)
    assert pvi.main([str(source), str(out / "other-group")]) == 0
    assert (out / "other-group" / "disk.qcow2").stat().st_mode & 0o777 == 0o600


# ---------------------------------------------------------------------------
# End to end: links anywhere, journal data without the flag
# ---------------------------------------------------------------------------


def _populate_config_linked_elsewhere(root: pathlib.Path) -> None:
    _populate_vyos(root)
    (root / "home").mkdir()
    os.link(root / CONFIG_DIR / "config.boot", root / "home" / "config.boot.keep")


def _populate_mapping_linked_elsewhere(root: pathlib.Path) -> None:
    _populate_vyos(root)
    (root / "home").mkdir()
    os.link(root / CONFIG_DIR / "interface-mapping.json", root / "home" / "mapping.keep")


@needs_tools
@pytest.mark.parametrize("populate", [_populate_config_linked_elsewhere, _populate_mapping_linked_elsewhere])
def test_e2e_a_file_hard_linked_anywhere_is_refused(tmp_path, populate):
    source = _make_disk(tmp_path, label="gpt", populate=populate)
    out = tmp_path / "out"
    _mkdir(out)
    proc = _run_script(source, out / "vyos-clean")
    assert proc.returncode != 0
    assert "other hard links" in proc.stderr
    assert _leftovers(out) == []


def _journal_data_with_the_flag_cleared(fs_img: pathlib.Path) -> None:
    _journal_rewrites_config(fs_img)  # a committed transaction, not replayed
    _debugfs_w(fs_img, "feature -needs_recovery")


@needs_tools
def test_e2e_journal_holding_data_is_refused_even_without_the_needs_recovery_flag(tmp_path):
    source = _make_disk(
        tmp_path,
        label="gpt",
        populate=_populate_vyos,
        mkfs_args=JOURNAL_MKFS,
        fs_hook=_journal_data_with_the_flag_cleared,
    )
    before = _sha256(source)
    source_raw = _to_raw(source, tmp_path / "source.raw")
    assert not pvi.fs_needs_recovery(_debugfs(source_raw, "stats"))  # the flag really is clear
    assert not pvi.journal_is_empty(_debugfs(source_raw, "logdump"))
    source_raw.unlink()
    out = tmp_path / "out"
    _mkdir(out)
    proc = _run_script(source, out / "vyos-clean")
    assert proc.returncode != 0
    assert NOT_CLEAN in proc.stderr
    assert _sha256(source) == before
    assert _leftovers(out) == []


@needs_tools
def test_e2e_verification_refuses_when_e2fsck_reports_journal_data(tmp_path):
    source = _make_disk(
        tmp_path,
        label="gpt",
        populate=_populate_vyos,
        mkfs_args=JOURNAL_MKFS,
        fs_hook=_journal_data_with_the_flag_cleared,
    )
    out = tmp_path / "out"
    _mkdir(out)
    # Make the earlier logdump check pass so the e2fsck output is what is under test.
    body = 'case "$2" in logdump) echo "Journal starts at block 0, transaction 1"; exit 0;; esac\nexec @REAL@ "$@"'
    proc = _run_script(source, out / "vyos-clean", env=_wrap_tools(tmp_path, {"debugfs": body}))
    assert proc.returncode != 0
    assert "journal still holds data" in proc.stderr
    assert _leftovers(out) == []
