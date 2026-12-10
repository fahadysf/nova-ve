import json
import errno
import stat
import os
import selectors
import runpy
import socket
import struct
import subprocess
from pathlib import Path

import pytest

DHCP_MOD_PATH = Path(__file__).resolve().parents[2] / "deploy" / "nova-ve-oob-dhcp.py"
PROVISION_PATH = Path(__file__).resolve().parents[2] / "deploy" / "scripts" / "provision-ubuntu-2604.sh"
INSTALL_AGENT_PATH = Path(__file__).resolve().parents[2] / "deploy" / "scripts" / "install-agent.sh"


@pytest.fixture
def dhcp_mod():
    return runpy.run_path(str(DHCP_MOD_PATH))


def _build_dhcp_reply(
    *,
    msg_type: int,
    xid: int,
    chaddr: bytes,
    yiaddr: str = "192.168.1.100",
    siaddr: str = "0.0.0.0",
    subnet_mask: str | None = "255.255.255.0",
    router: str | None = "192.168.1.1",
    server_id: str | None = "192.168.1.1",
    lease_time: int | None = 3600,
) -> bytes:
    pkt = bytearray(236)
    pkt[0] = 2
    pkt[1] = 1
    pkt[2] = 6
    struct.pack_into("!I", pkt, 4, xid)
    pkt[16:20] = socket.inet_aton(yiaddr)
    pkt[20:24] = socket.inet_aton(siaddr)
    pkt[28:34] = chaddr
    opts = bytearray(b"\x63\x82\x53\x63")
    opts += bytes([53, 1, msg_type])
    if subnet_mask is not None:
        opts += bytes([1, 4]) + socket.inet_aton(subnet_mask)
    if router is not None:
        opts += bytes([3, 4]) + socket.inet_aton(router)
    if server_id is not None:
        opts += bytes([54, 4]) + socket.inet_aton(server_id)
    if lease_time is not None:
        opts += bytes([51, 4]) + struct.pack("!I", lease_time)
    opts.append(255)
    return bytes(pkt + opts)


class _FakeRawSock:
    """In-memory raw frame socketpair-backed harness compatible with selectors."""

    def __init__(self, handler, *, send_errors: list[OSError] | None = None) -> None:
        self._client, self._server = socket.socketpair(socket.AF_UNIX, socket.SOCK_DGRAM)
        self._client.setblocking(False)
        self._server.setblocking(False)
        self._handler = handler
        self._send_errors = list(send_errors or [])
        self.sent_frames: list[bytes] = []

    def fileno(self) -> int:
        return self._client.fileno()

    def setblocking(self, flag: bool) -> None:
        self._client.setblocking(flag)

    def send(self, frame: bytes) -> int:
        if self._send_errors:
            raise self._send_errors.pop(0)
        self.sent_frames.append(frame)
        replies = self._handler(frame)
        for reply in replies or []:
            self._server.send(reply)
        return len(frame)

    def recv(self, bufsize: int) -> bytes:
        return self._client.recv(bufsize)

    def close(self) -> None:
        self._client.close()
        self._server.close()


def test_dhcp_packet_encode_and_parse_round_trip(dhcp_mod):
    mac = b"\x02\x11\x22\x33\x44\x55"
    discover = dhcp_mod["build_dhcp_packet"](
        msg_type=dhcp_mod["DHCPDISCOVER"],
        xid=0x12345678,
        mac=mac,
    )
    parsed_disc = dhcp_mod["parse_dhcp_packet"](discover)
    assert parsed_disc is not None
    assert parsed_disc["op"] == 1
    assert parsed_disc["xid"] == 0x12345678
    assert parsed_disc["chaddr"][:6] == mac
    assert parsed_disc["msg_type"] == dhcp_mod["DHCPDISCOVER"]
    assert list(parsed_disc["options"][55]) == list(dhcp_mod["DEFAULT_PRL"])

    reply_raw = _build_dhcp_reply(
        msg_type=dhcp_mod["DHCPACK"],
        xid=0x12345678,
        chaddr=mac,
        yiaddr="10.20.30.50",
        siaddr="10.20.30.1",
        subnet_mask="255.255.255.0",
        router="10.20.30.1",
        server_id="10.20.30.2",
        lease_time=7200,
    )
    parsed_ack = dhcp_mod["parse_dhcp_packet"](reply_raw)
    assert parsed_ack is not None
    assert parsed_ack["op"] == 2
    assert parsed_ack["yiaddr"] == "10.20.30.50"
    assert parsed_ack["siaddr"] == "10.20.30.1"
    assert parsed_ack["subnet_mask"] == "255.255.255.0"
    assert parsed_ack["router_ip"] == "10.20.30.1"
    assert parsed_ack["server_id"] == "10.20.30.2"
    assert parsed_ack["lease_time"] == 7200

    assert dhcp_mod["parse_dhcp_packet"](b"short") is None
    bad_cookie = bytearray(reply_raw)
    bad_cookie[236:240] = b"\x00\x00\x00\x00"
    assert dhcp_mod["parse_dhcp_packet"](bytes(bad_cookie)) is None


def test_udp_ipv4_eth_frame_checksum_and_corruption_rejection(dhcp_mod):
    src_mac = b"\x02\xaa\xbb\xcc\xdd\xee"
    dst_mac = b"\xff\xff\xff\xff\xff\xff"
    payload = b"dhcp-payload-bytes"
    frame = dhcp_mod["build_udp_ipv4_eth_frame"](
        src_mac=src_mac,
        dst_mac=dst_mac,
        src_ip="192.168.1.1",
        dst_ip="192.168.1.100",
        src_port=67,
        dst_port=68,
        payload=payload,
        ip_id=42,
    )
    parsed = dhcp_mod["parse_udp_ipv4_eth_frame"](frame)
    assert parsed == (src_mac, dst_mac, "192.168.1.1", "192.168.1.100", 67, 68, payload)

    zero_udp = bytearray(frame)
    struct.pack_into("!H", zero_udp, 14 + 20 + 6, 0)
    parsed_zero = dhcp_mod["parse_udp_ipv4_eth_frame"](bytes(zero_udp))
    assert parsed_zero is not None and parsed_zero[6] == payload

    bad_ip = bytearray(frame)
    bad_ip[14 + 10] ^= 0xFF
    assert dhcp_mod["parse_udp_ipv4_eth_frame"](bytes(bad_ip)) is None

    bad_udp = bytearray(frame)
    bad_udp[14 + 20 + 6] ^= 0xFF
    assert dhcp_mod["parse_udp_ipv4_eth_frame"](bytes(bad_udp)) is None
    parsed_offload = dhcp_mod["parse_udp_ipv4_eth_frame"](
        bytes(bad_udp),
        verify_udp_checksum=False,
    )
    assert parsed_offload == (src_mac, dst_mac, "192.168.1.1", "192.168.1.100", 67, 68, payload)

    class _AuxSock:
        def recvmsg(self, bufsize, ancbufsize):
            aux = struct.pack("=IIIIHH4s", dhcp_mod["TP_STATUS_CSUMNOTREADY"], 0, 0, 0, 0, 0, b"\x00" * 4)
            return bytes(bad_udp), [(dhcp_mod["SOL_PACKET"], dhcp_mod["PACKET_AUXDATA"], aux)], 0, ()

    raw_frame, skip_csum = dhcp_mod["_recv_raw_frame"](_AuxSock())
    assert raw_frame == bytes(bad_udp)
    assert skip_csum is True
    assert dhcp_mod["parse_udp_ipv4_eth_frame"](raw_frame, verify_udp_checksum=not skip_csum) is not None

    class _CsumValidSock:
        def recvmsg(self, bufsize, ancbufsize):
            aux = struct.pack("=IIIIHH4s", dhcp_mod["TP_STATUS_CSUM_VALID"], 0, 0, 0, 0, 0, b"\x00" * 4)
            return bytes(bad_udp), [(dhcp_mod["SOL_PACKET"], dhcp_mod["PACKET_AUXDATA"], aux)], 0, ()

    assert dhcp_mod["_recv_raw_frame"](_CsumValidSock())[1] is True

    class _ZeroStatusSock:
        def recvmsg(self, bufsize, ancbufsize):
            aux = struct.pack("=IIIIHH4s", 0, 0, 0, 0, 0, 0, b"\x00" * 4)
            return bytes(bad_udp), [(dhcp_mod["SOL_PACKET"], dhcp_mod["PACKET_AUXDATA"], aux)], 0, ()

    assert dhcp_mod["_recv_raw_frame"](_ZeroStatusSock())[1] is False

    class _FallbackSock:
        def recvmsg(self, bufsize, ancbufsize):
            raise OSError(errno.EOPNOTSUPP, "unsupported")

        def recv(self, bufsize):
            return bytes(frame)

    assert dhcp_mod["_recv_raw_frame"](_FallbackSock()) == (bytes(frame), False)

def test_resolve_dhcp_target_prefers_router_and_never_uses_yiaddr(dhcp_mod):
    resolve = dhcp_mod["resolve_dhcp_target"]
    target, src, err = resolve(
        client_ip="192.168.1.100",
        prefixlen=24,
        router_ip="192.168.1.1",
        server_id="192.168.1.2",
        siaddr="0.0.0.0",
        target_override="gateway",
    )
    assert (target, src, err) == ("192.168.1.1", "router", "")

    target, src, err = resolve(
        client_ip="192.168.1.100",
        prefixlen=24,
        router_ip=None,
        server_id="192.168.1.100",
        siaddr="0.0.0.0",
        target_override="gateway",
    )
    assert target is None
    assert src == "none"
    assert "target" in err.lower()


def test_resolve_dhcp_target_fallbacks_and_override_validation(dhcp_mod):
    resolve = dhcp_mod["resolve_dhcp_target"]

    assert resolve(
        client_ip="192.168.1.100",
        prefixlen=24,
        router_ip=None,
        server_id="192.168.1.254",
        siaddr="192.168.1.2",
        target_override="gateway",
    ) == ("192.168.1.254", "server_id", "")

    assert resolve(
        client_ip="192.168.1.100",
        prefixlen=24,
        router_ip="127.0.0.1",
        server_id="192.168.1.0",
        siaddr="192.168.1.2",
        target_override="gateway",
    ) == ("192.168.1.2", "siaddr", "")

    assert resolve(
        client_ip="192.168.1.100",
        prefixlen=24,
        router_ip="192.168.1.1",
        server_id="192.168.1.1",
        siaddr="0.0.0.0",
        target_override="192.168.1.50",
    ) == ("192.168.1.50", "override", "")

    for bad_override in (
        "192.168.1.100",
        "127.0.0.1",
        "169.254.1.1",
        "224.0.0.1",
        "0.0.0.0",
        "0.1.2.3",
        "255.255.255.255",
        "192.168.1.0",
        "192.168.1.255",
    ):
        target, src, err = resolve(
            client_ip="192.168.1.100",
            prefixlen=24,
            router_ip="192.168.1.1",
            server_id="192.168.1.1",
            siaddr="0.0.0.0",
            target_override=bad_override,
        )
        assert target is None, bad_override
        assert src == "none"
        assert err


def test_write_lease_file_atomic_mode_0644_and_symlink_and_writable_dir_refusal(
    dhcp_mod, tmp_path
):
    write_lease = dhcp_mod["write_lease_file"]
    lease_root = tmp_path / "run" / "oob-leases"
    lease_path = lease_root / "nve-abcd-d1-oob.json"
    write_lease(lease_path, {"status": "discovering", "target_ip": None}, lease_root=lease_root)
    assert (lease_path.stat().st_mode & 0o777) == 0o644
    assert (lease_root.stat().st_mode & 0o022) == 0
    assert json.loads(lease_path.read_text())["status"] == "discovering"
    assert not any(p.name.endswith(".tmp") for p in lease_path.parent.iterdir())

    real_dir = tmp_path / "real"
    real_dir.mkdir(mode=0o755)
    sym_dir = tmp_path / "sym"
    sym_dir.symlink_to(real_dir)
    with pytest.raises(OSError):
        write_lease(sym_dir / "lease.json", {"status": "bound"})

    nested_under_sym = sym_dir / "nested"
    real_nested = real_dir / "nested"
    real_nested.mkdir(mode=0o755)
    with pytest.raises(OSError):
        write_lease(nested_under_sym / "lease.json", {"status": "bound"})

    writable_dir = tmp_path / "writable"
    writable_dir.mkdir(mode=0o777)
    writable_dir.chmod(0o777)
    with pytest.raises(OSError, match="writable"):
        write_lease(writable_dir / "lease.json", {"status": "bound"})
    rel_dir = Path(os.path.relpath(nested_under_sym, os.getcwd()))
    with pytest.raises(OSError):
        write_lease(rel_dir / "lease.json", {"status": "bound"})

    raced_root = tmp_path / "raced" / "oob-leases"
    orig_mkdir = dhcp_mod["os"].mkdir
    mkdir_calls = {"count": 0}

    def racing_mkdir(path, mode=0o777, *, dir_fd=None):
        mkdir_calls["count"] += 1
        orig_mkdir(path, mode, dir_fd=dir_fd)
        if mkdir_calls["count"] == 1:
            raise FileExistsError(17, "File exists", path)

    dhcp_mod["os"].mkdir = racing_mkdir
    try:
        raced_lease = raced_root / "nve-beef-d9-oob.json"
        write_lease(raced_lease, {"status": "bound"}, lease_root=raced_root)
    finally:
        dhcp_mod["os"].mkdir = orig_mkdir
    assert json.loads(raced_lease.read_text())["status"] == "bound"

    sticky_parent = tmp_path / "sticky_tmp"
    sticky_parent.mkdir(mode=0o755)
    sticky_leaf = sticky_parent / "leases"
    sticky_leaf.mkdir(mode=0o755)

    orig_fstat = dhcp_mod["os"].fstat
    sticky_parent_ino = sticky_parent.stat().st_ino
    sticky_leaf_ino = sticky_leaf.stat().st_ino
    override_modes: dict[int, tuple[int, int]] = {}

    def fake_fstat(fd):
        real = orig_fstat(fd)
        if real.st_ino in override_modes:
            uid, mode = override_modes[real.st_ino]
            vals = list(real)
            vals[stat.ST_MODE] = stat.S_IFDIR | mode
            vals[stat.ST_UID] = uid
            return os.stat_result(vals)
        return real

    dhcp_mod["os"].fstat = fake_fstat
    try:
        override_modes[sticky_parent_ino] = (0, 0o1777)
        sticky_ok = sticky_leaf / "ok.json"
        write_lease(sticky_ok, {"status": "bound"})
        assert json.loads(sticky_ok.read_text())["status"] == "bound"

        override_modes[sticky_parent_ino] = (0, 0o0777)
        with pytest.raises(OSError, match="writable"):
            write_lease(sticky_leaf / "bad_parent.json", {"status": "bound"})

        override_modes.clear()
        override_modes[sticky_leaf_ino] = (0, 0o1777)
        with pytest.raises(OSError, match="writable"):
            write_lease(sticky_leaf / "bad_leaf.json", {"status": "bound"})
    finally:
        dhcp_mod["os"].fstat = orig_fstat


def test_run_dhcp_loop_binds_with_option1_fallback_and_missing_target(dhcp_mod, tmp_path):
    client_mac = b"\x02\x00\x00\x00\x00\x11"
    server_mac = b"\x02\x00\x00\x00\x00\x99"
    lease_path = tmp_path / "nve-1234-d1-oob.json"
    applied_configs: list[tuple[str, str, int, str | None, str | None]] = []

    def handler(raw_frame: bytes) -> list[bytes]:
        parsed = dhcp_mod["parse_udp_ipv4_eth_frame"](raw_frame)
        assert parsed is not None
        req = dhcp_mod["parse_dhcp_packet"](parsed[6])
        assert req is not None
        if req["msg_type"] == dhcp_mod["DHCPDISCOVER"]:
            pkt = _build_dhcp_reply(
                msg_type=dhcp_mod["DHCPOFFER"],
                xid=req["xid"],
                chaddr=client_mac,
                yiaddr="10.10.0.20",
                subnet_mask=None,
                router=None,
                server_id=None,
                lease_time=120,
            )
        else:
            pkt = _build_dhcp_reply(
                msg_type=dhcp_mod["DHCPACK"],
                xid=req["xid"],
                chaddr=client_mac,
                yiaddr="10.10.0.20",
                subnet_mask=None,
                router=None,
                server_id=None,
                lease_time=120,
            )
        return [
            dhcp_mod["build_udp_ipv4_eth_frame"](
                src_mac=server_mac,
                dst_mac=client_mac,
                src_ip="10.10.0.1",
                dst_ip="10.10.0.20",
                src_port=67,
                dst_port=68,
                payload=pkt,
            )
        ]

    sock = _FakeRawSock(handler)
    try:
        rc = dhcp_mod["run_dhcp_loop"](
            netns="nve-1234-d1-oob",
            iface="nve1234d1mp",
            lease_file=lease_path,
            watch_pid=None,
            mac=client_mac,
            run_once=True,
            sock=sock,
            now_fn=lambda: 100.0,
            wall_fn=lambda: 1700000000.0,
            apply_config_fn=lambda iface, ip, prefix, router, previous_cidr=None: applied_configs.append(
                (iface, ip, prefix, router, previous_cidr)
            ),
        )
    finally:
        sock.close()

    assert rc == 0
    assert applied_configs == [("nve1234d1mp", "10.10.0.20", 24, None, None)]
    data = json.loads(lease_path.read_text())
    assert data["status"] == "missing_target"
    assert data["client_ip"] == "10.10.0.20"
    assert data["prefixlen"] == 24
    assert data["subnet_mask"] == "255.255.255.0"
    assert data["target_ip"] is None
    assert data["target_source"] == "none"
    assert data["server_ip"] is None
    assert "option 1" in data["error"].lower()


def test_run_dhcp_loop_recovers_from_transient_send_oserror(dhcp_mod, tmp_path):
    client_mac = b"\x02\x00\x00\x00\x00\x44"
    server_mac = b"\x02\x00\x00\x00\x00\x99"
    lease_path = tmp_path / "transient-send.json"
    clock = {"mono": 0.0, "wall": 500.0}
    applied: list[tuple[str, str, int, str | None, str | None]] = []

    def handler(raw_frame: bytes) -> list[bytes]:
        parsed = dhcp_mod["parse_udp_ipv4_eth_frame"](raw_frame)
        assert parsed is not None
        req = dhcp_mod["parse_dhcp_packet"](parsed[6])
        assert req is not None
        if req["msg_type"] == dhcp_mod["DHCPDISCOVER"]:
            pkt = _build_dhcp_reply(
                msg_type=dhcp_mod["DHCPOFFER"],
                xid=req["xid"],
                chaddr=client_mac,
                yiaddr="192.168.20.40",
                router="192.168.20.1",
                server_id="192.168.20.1",
                lease_time=120,
            )
        else:
            pkt = _build_dhcp_reply(
                msg_type=dhcp_mod["DHCPACK"],
                xid=req["xid"],
                chaddr=client_mac,
                yiaddr="192.168.20.40",
                router="192.168.20.1",
                server_id="192.168.20.1",
                lease_time=120,
            )
        return [
            dhcp_mod["build_udp_ipv4_eth_frame"](
                src_mac=server_mac,
                dst_mac=client_mac,
                src_ip="192.168.20.1",
                dst_ip="192.168.20.40",
                src_port=67,
                dst_port=68,
                payload=pkt,
            )
        ]

    class _ClockAdvancingWaitSock(_FakeRawSock):
        def send(self, frame: bytes) -> int:
            try:
                return super().send(frame)
            except OSError:
                clock["mono"] += 2.0
                raise

    orig_select = dhcp_mod["selectors"].DefaultSelector.select

    def fake_select(self, timeout=None):
        if timeout is not None and timeout > 0 and clock["mono"] == 2.0 and not sock.sent_frames:
            clock["mono"] += float(timeout)
            return []
        return orig_select(self, timeout=timeout)

    sock = _ClockAdvancingWaitSock(
        handler,
        send_errors=[OSError(100, "ENETDOWN")],
    )
    dhcp_mod["selectors"].DefaultSelector.select = fake_select
    try:
        rc = dhcp_mod["run_dhcp_loop"](
            netns="nve-cafe-d4-oob",
            iface="nvecafed4mp",
            lease_file=lease_path,
            watch_pid=None,
            mac=client_mac,
            run_once=True,
            sock=sock,
            now_fn=lambda: clock["mono"],
            wall_fn=lambda: clock["wall"],
            apply_config_fn=lambda iface, ip, prefix, router, previous_cidr=None: applied.append(
                (iface, ip, prefix, router, previous_cidr)
            ),
        )
    finally:
        dhcp_mod["selectors"].DefaultSelector.select = orig_select
        sock.close()

    assert rc == 0
    assert applied == [("nvecafed4mp", "192.168.20.40", 24, "192.168.20.1", None)]
    lease = json.loads(lease_path.read_text())
    assert lease["status"] == "bound"
    assert lease["target_ip"] == "192.168.20.1"
    # Second DISCOVER carries secs >= 2 after recovering from the initial ENETDOWN send failure.
    first_sent_dhcp = dhcp_mod["parse_dhcp_packet"](
        dhcp_mod["parse_udp_ipv4_eth_frame"](sock.sent_frames[0])[6]
    )
    assert first_sent_dhcp is not None and first_sent_dhcp["secs"] >= 2
def test_wait_backoff_or_stop_drains_readable_socket_without_spinning(dhcp_mod):
    client_sock, peer_sock = socket.socketpair(socket.AF_UNIX, socket.SOCK_DGRAM)
    client_sock.setblocking(False)
    peer_sock.setblocking(False)
    sel = selectors.DefaultSelector()
    sel.register(client_sock, selectors.EVENT_READ, data="sock")
    peer_sock.send(b"stale-frame-1")
    peer_sock.send(b"stale-frame-2")

    orig_select = sel.select
    select_calls = {"count": 0}
    now_val = {"t": 0.0}

    def counting_select(timeout=None):
        select_calls["count"] += 1
        if select_calls["count"] > 1:
            now_val["t"] = 2.0
        return orig_select(timeout=0 if select_calls["count"] == 1 else 0)

    sel.select = counting_select
    try:
        stopped = dhcp_mod["_wait_backoff_or_stop"](
            sock=client_sock,
            sel=sel,
            deadline_mono=1.0,
            watch_pid=None,
            watch_pidfd=None,
            watch_start=None,
            watch_dead=False,
            stop_requested=lambda: False,
            now_fn=lambda: now_val["t"],
        )
    finally:
        sel.close()
        client_sock.close()
        peer_sock.close()

    assert stopped is False
    assert select_calls["count"] == 2




def test_run_dhcp_loop_invalid_server_id_uses_broadcast_renew_and_clears_server_ip(dhcp_mod, tmp_path):
    client_mac = b"\x02\x00\x00\x00\x00\x55"
    server_mac = b"\x02\x00\x00\x00\x00\x99"
    lease_path = tmp_path / "invalid-server-id.json"
    clock = {"mono": 0.0, "wall": 2000.0}
    renew_dsts: list[tuple[bytes, str]] = []
    stop_flag = {"stop": False}
    phase = {"bound_count": 0}

    def handler(raw_frame: bytes) -> list[bytes]:
        parsed = dhcp_mod["parse_udp_ipv4_eth_frame"](raw_frame)
        assert parsed is not None
        _src_mac, dst_mac, _src_ip, dst_ip, _sp, _dp, udp_payload = parsed
        req = dhcp_mod["parse_dhcp_packet"](udp_payload)
        assert req is not None
        if req["msg_type"] == dhcp_mod["DHCPDISCOVER"]:
            pkt = _build_dhcp_reply(
                msg_type=dhcp_mod["DHCPOFFER"],
                xid=req["xid"],
                chaddr=client_mac,
                yiaddr="192.168.30.50",
                router="192.168.30.1",
                server_id="127.0.0.1",
                lease_time=60,
            )
            reply_dst = "192.168.30.50"
        else:
            if phase["bound_count"] >= 1:
                renew_dsts.append((dst_mac, dst_ip))
                stop_flag["stop"] = True
            pkt = _build_dhcp_reply(
                msg_type=dhcp_mod["DHCPACK"],
                xid=req["xid"],
                chaddr=client_mac,
                yiaddr="192.168.30.50",
                router="192.168.30.1",
                server_id="0.0.0.0",
                lease_time=60,
            )
            reply_dst = "192.168.30.50"
        return [
            dhcp_mod["build_udp_ipv4_eth_frame"](
                src_mac=server_mac,
                dst_mac=client_mac,
                src_ip="192.168.30.1",
                dst_ip=reply_dst,
                src_port=67,
                dst_port=68,
                payload=pkt,
            )
        ]

    def apply_fn(_iface, _ip, _prefix, _router, previous_cidr=None):
        phase["bound_count"] += 1
        if phase["bound_count"] == 1:
            clock["mono"] = 35.0
            clock["wall"] = 2035.0

    orig_select = dhcp_mod["selectors"].DefaultSelector.select

    def fake_select(self, timeout=None):
        ready = orig_select(self, timeout=0)
        if not ready and timeout is not None and timeout > 0 and phase["bound_count"] >= 1:
            clock["mono"] += float(timeout)
            clock["wall"] += float(timeout)
        return ready

    sock = _FakeRawSock(handler)
    dhcp_mod["selectors"].DefaultSelector.select = fake_select
    try:
        rc = dhcp_mod["run_dhcp_loop"](
            netns="nve-dead-d5-oob",
            iface="nvedead5mp",
            lease_file=lease_path,
            watch_pid=None,
            mac=client_mac,
            sock=sock,
            now_fn=lambda: clock["mono"],
            wall_fn=lambda: clock["wall"],
            apply_config_fn=apply_fn,
            stop_requested=lambda: stop_flag["stop"],
        )
    finally:
        dhcp_mod["selectors"].DefaultSelector.select = orig_select
        sock.close()

    assert rc == 0
    assert renew_dsts == [(dhcp_mod["BROADCAST_MAC"], dhcp_mod["BROADCAST_IP"])]
    lease = json.loads(lease_path.read_text())
    assert lease["server_ip"] is None
    assert lease["target_ip"] == "192.168.30.1"


def test_run_dhcp_loop_t1_renew_updates_target_and_expiry_flushes(dhcp_mod, tmp_path):
    client_mac = b"\x02\x00\x00\x00\x00\x22"
    server_mac = b"\x02\x00\x00\x00\x00\x88"
    lease_path = tmp_path / "nve-abcd-d2-oob.json"

    clock = {"mono": 0.0, "wall": 1000.0}
    seen_targets_after_renew: list[str | None] = []
    flushed: list[str] = []
    applied: list[tuple[str, str, int, str | None, str | None]] = []
    phase = {"ack_count": 0, "drop_renew": False}
    stop_flag = {"stop": False}

    def handler(raw_frame: bytes) -> list[bytes]:
        parsed = dhcp_mod["parse_udp_ipv4_eth_frame"](raw_frame)
        assert parsed is not None
        req = dhcp_mod["parse_dhcp_packet"](parsed[6])
        assert req is not None
        if req["msg_type"] == dhcp_mod["DHCPDISCOVER"]:
            pkt = _build_dhcp_reply(
                msg_type=dhcp_mod["DHCPOFFER"],
                xid=req["xid"],
                chaddr=client_mac,
                yiaddr="192.168.10.50",
                router="192.168.10.1",
                server_id="192.168.10.1",
                lease_time=60,
            )
            dst_ip = "192.168.10.50"
        elif req["msg_type"] == dhcp_mod["DHCPREQUEST"]:
            if phase["drop_renew"]:
                clock["mono"] += 20.0
                clock["wall"] += 20.0
                return []
            phase["ack_count"] += 1
            if phase["ack_count"] == 1:
                router = "192.168.10.1"
                yiaddr = "192.168.10.50"
            else:
                router = "192.168.10.254"
                yiaddr = "192.168.10.51"
            pkt = _build_dhcp_reply(
                msg_type=dhcp_mod["DHCPACK"],
                xid=req["xid"],
                chaddr=client_mac,
                yiaddr=yiaddr,
                router=router,
                server_id="192.168.10.1",
                lease_time=60,
            )
            dst_ip = yiaddr
        else:
            return []
        return [
            dhcp_mod["build_udp_ipv4_eth_frame"](
                src_mac=server_mac,
                dst_mac=client_mac,
                src_ip="192.168.10.1",
                dst_ip=dst_ip,
                src_port=67,
                dst_port=68,
                payload=pkt,
            )
        ]

    def apply_fn(iface, client_ip, prefixlen, router_ip, previous_cidr=None):
        applied.append((iface, client_ip, prefixlen, router_ip, previous_cidr))
        if len(applied) == 1:
            clock["mono"] = 35.0
            clock["wall"] = 1035.0
        elif len(applied) == 2:
            phase["drop_renew"] = True
            clock["mono"] = 70.0
            clock["wall"] = 1070.0

    class _HookedSock(_FakeRawSock):
        def send(self, frame: bytes) -> int:
            if phase["drop_renew"] and not seen_targets_after_renew:
                seen_targets_after_renew.append(
                    json.loads(lease_path.read_text()).get("target_ip")
                )
            return super().send(frame)

    def flush_fn(iface):
        flushed.append(iface)
        stop_flag["stop"] = True

    orig_select = dhcp_mod["selectors"].DefaultSelector.select

    def fake_select(self, timeout=None):
        ready = orig_select(self, timeout=0)
        if not ready and timeout is not None and timeout > 0 and applied:
            clock["mono"] += float(timeout)
            clock["wall"] += float(timeout)
        return ready

    sock = _HookedSock(handler)
    dhcp_mod["selectors"].DefaultSelector.select = fake_select
    try:
        rc = dhcp_mod["run_dhcp_loop"](
            netns="nve-abcd-d2-oob",
            iface="nveabcdd2mp",
            lease_file=lease_path,
            watch_pid=None,
            mac=client_mac,
            sock=sock,
            now_fn=lambda: clock["mono"],
            wall_fn=lambda: clock["wall"],
            apply_config_fn=apply_fn,
            flush_config_fn=flush_fn,
            stop_requested=lambda: stop_flag["stop"],
        )
    finally:
        dhcp_mod["selectors"].DefaultSelector.select = orig_select
        sock.close()

    assert rc == 0
    assert applied[0] == ("nveabcdd2mp", "192.168.10.50", 24, "192.168.10.1", None)
    assert applied[1] == ("nveabcdd2mp", "192.168.10.51", 24, "192.168.10.254", "192.168.10.50/24")
    assert seen_targets_after_renew == ["192.168.10.254"]
    assert flushed == ["nveabcdd2mp"]
    expired_payload = json.loads(lease_path.read_text())
    assert expired_payload["status"] == "expired"
    assert expired_payload["target_ip"] is None
    assert expired_payload["client_ip"] is None


def test_run_dhcp_loop_exits_when_watch_pid_dies(dhcp_mod, tmp_path):
    dead_proc = subprocess.Popen(["sleep", "30"])
    dead_proc.terminate()
    dead_proc.wait(timeout=5)

    sock = _FakeRawSock(lambda _frame: [])
    dead_lease_path = tmp_path / "dead-watch.json"
    try:
        rc = dhcp_mod["run_dhcp_loop"](
            netns="nve-beef-d3-oob",
            iface="nvebeefd3mp",
            lease_file=dead_lease_path,
            watch_pid=dead_proc.pid,
            mac=b"\x02\x00\x00\x00\x00\x33",
            sock=sock,
        )
    finally:
        sock.close()

    assert rc == 0
    assert not dead_lease_path.exists()

    live_proc = subprocess.Popen(["sleep", "30"])
    mid_lease_path = tmp_path / "mid-watch.json"

    class _KillWatchOnFirstSend(_FakeRawSock):
        def send(self, frame: bytes) -> int:
            live_proc.terminate()
            live_proc.wait(timeout=5)
            return super().send(frame)

    mid_sock = _KillWatchOnFirstSend(lambda _frame: [])
    try:
        rc_mid = dhcp_mod["run_dhcp_loop"](
            netns="nve-beef-d3-oob",
            iface="nvebeefd3mp",
            lease_file=mid_lease_path,
            watch_pid=live_proc.pid,
            mac=b"\x02\x00\x00\x00\x00\x33",
            sock=mid_sock,
        )
    finally:
        mid_sock.close()
        if live_proc.poll() is None:
            live_proc.terminate()
            live_proc.wait(timeout=5)

    assert rc_mid == 0
    assert json.loads(mid_lease_path.read_text())["status"] == "discovering"


def test_installers_deploy_nova_ve_oob_dhcp(tmp_path):
    assert DHCP_MOD_PATH.stat().st_mode & 0o111 == 0o111

    repo_root = DHCP_MOD_PATH.parents[1]
    provision_proc = subprocess.run(
        [
            "bash",
            "-c",
            (
                f'DRY_RUN=1 REPO_ROOT="{repo_root}" APP_OWNER="nova-ve"; '
                f'eval "$(sed -n \'/^install_nova_ve_net_helper()/,/^}}/p\' "{PROVISION_PATH}")"; '
                "install_nova_ve_net_helper"
            ),
        ],
        capture_output=True,
        text=True,
        check=True,
    )
    assert (
        f"+ install -m 0755 -o root -g root {DHCP_MOD_PATH} /opt/nova-ve/bin/nova-ve-oob-dhcp.py"
        in provision_proc.stdout
    )

    # Exercise the install-agent.sh helper install loop against a stubbed install binary.
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    installed_bin = tmp_path / "opt" / "nova-ve" / "bin"
    installed_bin.mkdir(parents=True)
    install_stub = bin_dir / "install"
    install_stub.write_text(
        "#!/usr/bin/env bash\n"
        "paths=()\n"
        "while [[ $# -gt 0 ]]; do\n"
        "  case \"$1\" in -d) ;; -m|-o|-g) shift ;; *) paths+=(\"$1\") ;; esac\n"
        "  shift\n"
        "done\n"
        "cp \"${paths[0]}\" \"${paths[1]}\"\n"
        "chmod 0755 \"${paths[1]}\"\n"
    )
    install_stub.chmod(0o755)

    help_proc = subprocess.run(
        ["bash", str(INSTALL_AGENT_PATH), "--help"],
        capture_output=True,
        text=True,
    )
    assert help_proc.returncode == 2

    loop_proc = subprocess.run(
        [
            "bash",
            "-c",
            (
                f'PATH="{bin_dir}:$PATH" AGENT_ROOT="{repo_root}" BIN_DIR="{installed_bin}"; '
                f'eval "$(sed -n \'/^for helper in/,/^done$/p\' "{INSTALL_AGENT_PATH}")"'
            ),
        ],
        capture_output=True,
        text=True,
        check=True,
    )
    assert loop_proc.returncode == 0
    installed_dhcp = installed_bin / "nova-ve-oob-dhcp.py"
    assert installed_dhcp.exists()
    assert installed_dhcp.stat().st_mode & 0o111 == 0o111
