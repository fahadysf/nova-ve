# Copyright (c) 2026 Fahad Yousuf <fahadysf@gmail.com>
# SPDX-License-Identifier: Apache-2.0
"""Fake ``tcpdump``/``ip`` executables for the capture tests (#436)."""

from __future__ import annotations

import json
import struct
import sys
from pathlib import Path

HELPER_PATH = Path(__file__).resolve().parents[2] / "deploy" / "nova-ve-capture.py"


def pcap(*payloads: bytes) -> bytes:
    data = struct.pack("<IHHiIII", 0xA1B2C3D4, 2, 4, 0, 0, 65535, 1)
    for payload in payloads:
        data += struct.pack("<IIII", 1, 0, len(payload), len(payload)) + payload
    return data


def script(path: Path, body: str) -> Path:
    path.write_text(f"#!{sys.executable}\n{body}", encoding="utf-8")
    path.chmod(0o755)
    return path


# Behaviour is read from ``tcpdump.json`` next to the script.
_TCPDUMP = r"""
import json, os, signal, sys, time
from pathlib import Path
here = Path(__file__).parent
config = json.loads((here / "tcpdump.json").read_text())
(here / "tcpdump.argv").write_text(json.dumps(sys.argv[1:]))
def finish(*_):
    sys.stderr.write("2 packets dropped by kernel\n")
    (here / "tcpdump.stopped").write_text("interrupted")
    os._exit(0)
signal.signal(signal.SIGINT, finish)
(here / "tcpdump.pid").write_text(str(os.getpid()))
if config.get("fail"):
    sys.exit("tcpdump: " + config["fail"])
sys.stderr.write("tcpdump: listening on fake, link-type EN10MB\n")
sys.stderr.flush()
if config.get("replace_interface"):
    time.sleep(0.2)
    (here / "ip.json").write_text(json.dumps(config["replace_interface"]))
sys.stdout.buffer.write(bytes.fromhex(config["stdout"]))
sys.stdout.buffer.flush()
if config.get("hang"):
    time.sleep(60)
"""

_IP = r"""
import sys
from pathlib import Path
state = Path(__file__).parent / "ip.json"
if not state.exists():
    sys.exit("Device does not exist.")
print(state.read_text())
"""

def link(name: str, ifindex: int, kind: str = "tun", data: str | None = "tap") -> list[dict]:
    info: dict = {"info_kind": kind}
    if data:
        info["info_data"] = {"type": data}
    return [{"ifname": name, "ifindex": ifindex, "link_type": "ether", "linkinfo": info}]


def install_tools(root: Path, iface: str, ifindex: int, **behaviour) -> dict[str, str]:
    behaviour.setdefault("stdout", pcap(b"a" * 60, b"b" * 60).hex())
    (root / "tcpdump.json").write_text(json.dumps(behaviour))
    (root / "ip.json").write_text(json.dumps(link(iface, ifindex)))
    return {
        "TCPDUMP_BIN": str(script(root / "tcpdump", _TCPDUMP)),
        "ip": str(script(root / "ip", _IP)),
    }


def install_sudo(root: Path, tools: dict[str, str]) -> Path:
    """A ``sudo`` stand-in running the real helper against the fake tools."""
    return script(
        root / "sudo",
        f"""
import importlib.util, sys
spec = importlib.util.spec_from_file_location("capture_helper", {str(HELPER_PATH)!r})
helper = importlib.util.module_from_spec(spec)
spec.loader.exec_module(helper)
helper.TCPDUMP_BIN = {tools["TCPDUMP_BIN"]!r}
helper.IP_BINS = ({tools["ip"]!r},)
sys.exit(helper.main(sys.argv[3:]))
""",
    )
