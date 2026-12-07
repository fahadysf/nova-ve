import json
import os
import runpy
import socket
import subprocess
import sys
import time
from pathlib import Path

import pytest


PROXY = Path(__file__).resolve().parents[2] / "deploy" / "nova-ve-console-proxy.py"


@pytest.fixture
def proxy(tmp_path):
    module = runpy.run_path(str(PROXY))
    module["main"].__globals__["_LOG_DIR"] = tmp_path / "diagnostics"
    return module["main"].__globals__


def test_console_proxy_diagnostics_append_for_the_same_node(proxy, tmp_path):
    log_id = "a" * 32
    proxy["_log_event"](log_id, "listening")
    proxy["_log_event"](log_id, "upstream-connect-failed", OSError(111, "fixture"))
    proxy["_log_event"]("b" * 32, "listening")

    related = tmp_path / "diagnostics" / f"{log_id}.log"
    text = related.read_text()
    assert "listening" in text
    assert "upstream-connect-failed errno=111" in text
    assert "fixture" not in text
    assert related.stat().st_mode & 0o777 == 0o600
    assert "upstream-connect-failed" not in (related.parent / ("b" * 32 + ".log")).read_text()


def test_console_proxy_diagnostics_refuse_nonfiles_and_bound_size(proxy, tmp_path):
    proxy["_MAX_LOG_BYTES"] = 256
    log_id = "c" * 32
    root = tmp_path / "diagnostics"
    root.mkdir(mode=0o700)
    other = tmp_path / "other"
    other.write_text("keep")
    blocked = root / ("d" * 32 + ".log")
    blocked.symlink_to(other)

    proxy["_log_event"]("d" * 32, "listening")
    assert other.read_text() == "keep"
    for _ in range(30):
        proxy["_log_event"](log_id, "upstream-connect-failed", OSError(111, "fixture"))

    log = root / f"{log_id}.log"
    assert log.stat().st_size <= 256
    assert "upstream-connect-failed errno=111" in log.read_text()


def test_console_proxy_diagnostics_key_is_stable_and_console_specific():
    from app.services.host_net import console_proxy_log_id

    key = console_proxy_log_id("test-lab", 1)
    assert len(key) == 32
    assert int(key, 16) > 0
    assert key == console_proxy_log_id("test-lab", 1, "primary")
    assert key != console_proxy_log_id("test-lab", 1, "second")
    assert key != console_proxy_log_id("other-test-lab", 1)
    assert key != console_proxy_log_id("test-lab", 2)


def test_console_proxy_diagnostics_bound_the_number_of_logs(proxy, tmp_path):
    proxy["_MAX_LOG_FILES"] = 2
    root = tmp_path / "diagnostics"
    proxy["_log_event"]("a" * 32, "listening")
    proxy["_log_event"]("b" * 32, "listening")
    sentinel = root / "operator-note"
    sentinel.write_text("keep")
    oldest = root / ("a" * 32 + ".log")
    os.utime(oldest, (1, 1))
    proxy["_log_event"]("c" * 32, "listening")
    assert {path.stem for path in root.glob("*.log")} == {"b" * 32, "c" * 32}
    assert sentinel.read_text() == "keep"


def test_console_proxy_forwards_after_restart_and_keeps_diagnostics(tmp_path):
    wrapper = """
import runpy
import socket
import sys
from pathlib import Path

class LoopbackSocket(socket.socket):
    def bind(self, address):
        return super().bind(('127.0.0.1', address[1]))

script, log_root, listen, target, log_id = sys.argv[1:]
run = runpy.run_path(script)['main']
run.__globals__['_LOG_DIR'] = Path(log_root)
socket.socket = LoopbackSocket
sys.argv = [script, '0', listen, target, log_id]
raise SystemExit(run())
"""
    log_id = "e" * 32
    root = tmp_path / "diagnostics"
    log = root / f"{log_id}.log"
    wire_bytes = b"console-fixture-only"

    def wait_for_record(expected, count=1):
        deadline = time.monotonic() + 3
        while time.monotonic() < deadline:
            if log.exists() and log.read_text().count(expected) >= count:
                return
            time.sleep(0.02)
        pytest.fail(f"Proxy did not record {expected}.")

    with socket.socket() as target_reservation:
        target_reservation.bind(("127.0.0.1", 0))
        target_port = target_reservation.getsockname()[1]
    with socket.socket() as upstream, socket.socket() as reserve:
        upstream.settimeout(2)
        reserve.bind(("127.0.0.1", 0))
        listen_port = reserve.getsockname()[1]
        reserve.close()
        args = [sys.executable, "-c", wrapper, str(PROXY), str(root), str(listen_port), str(target_port), log_id]

        for generation in range(1, 3):
            proc = subprocess.Popen(args)
            try:
                wait_for_record("listening", generation)
                if generation == 1:
                    with socket.create_connection(("127.0.0.1", listen_port), timeout=2) as client:
                        assert client.recv(1) == b""
                    wait_for_record("upstream-connect-failed")
                    upstream.bind(("127.0.0.1", target_port))
                    upstream.listen(1)
                else:
                    with socket.create_connection(("127.0.0.1", listen_port), timeout=2) as client:
                        connection, _ = upstream.accept()
                        with connection:
                            connection.settimeout(2)
                            client.sendall(wire_bytes)
                            assert connection.recv(4096) == wire_bytes
                            connection.sendall(wire_bytes)
                            assert client.recv(4096) == wire_bytes
            finally:
                proc.terminate()
                proc.wait(timeout=3)
    assert wire_bytes not in log.read_bytes()


@pytest.mark.parametrize("mode", ["primary", "second"])
def test_recovery_uses_configured_vnc_port_and_preserves_log_identity(monkeypatch, tmp_path, mode):
    from types import SimpleNamespace
    from app.services import host_net
    from app.services.node_runtime_service import NodeRuntimeService

    monkeypatch.setattr(
        "app.services.node_runtime_service.get_settings",
        lambda: SimpleNamespace(TMP_DIR=tmp_path / "tmp", LABS_DIR=tmp_path / "labs", IMAGES_DIR=tmp_path / "images"),
    )
    service = NodeRuntimeService()
    monkeypatch.setattr(service, "_registry", {})
    monkeypatch.setattr(service, "_persist_runtime", lambda _: None)
    path_is_dir = Path.is_dir
    monkeypatch.setattr(Path, "is_dir", lambda path: str(path) == "/proc/58221" or path_is_dir(path))
    monkeypatch.setattr(host_net, "console_proxy_alive", lambda _: False)
    stopped = []
    monkeypatch.setattr(host_net, "console_proxy_stop", stopped.append)
    launched = []

    def spawn(**kwargs):
        launched.append(kwargs)
        return 58223

    monkeypatch.setattr(host_net, "console_proxy_start", spawn)
    runtime = {"pid": 58221, "console_port": 25001, "second_console_port": 25002}
    port_key = "console" if mode == "primary" else "second_console"
    pid_key = f"{port_key}_proxy_pid"
    runtime.update({port_key: "vnc", pid_key: 58222})

    updated = service._ensure_console_proxy("test-lab", 12, runtime, mode=mode, node_extras={"vnc_port": 5901})

    assert stopped == [58222]
    assert launched == [{
        "node_pid": 58221, "listen_port": runtime[f"{port_key}_port"], "target_port": 5901,
        "log_id": host_net.console_proxy_log_id("test-lab", 12, mode),
    }]
    assert updated[pid_key] == 58223


def test_console_proxy_udp_loopback_forwarding(tmp_path):
    wrapper = """
import runpy
import socket
import sys
from pathlib import Path

script, log_root, listen, target, log_id = sys.argv[1:]
run = runpy.run_path(script)['main']
run.__globals__['_LOG_DIR'] = Path(log_root)
sys.argv = [script, '0', listen, target, '--proto', 'udp', '--target-ip', '127.0.0.1', '--log-id', log_id]
raise SystemExit(run())
"""
    log_id = "f" * 32
    root = tmp_path / "diagnostics"
    log = root / f"{log_id}.log"

    def wait_for_record(expected):
        deadline = time.monotonic() + 3
        while time.monotonic() < deadline:
            if log.exists() and expected in log.read_text():
                return
            time.sleep(0.02)
        pytest.fail(f"Proxy did not record {expected}.")

    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as upstream, socket.socket(
        socket.AF_INET, socket.SOCK_DGRAM
    ) as reserve:
        upstream.bind(("127.0.0.1", 0))
        upstream.settimeout(2)
        target_port = upstream.getsockname()[1]

        reserve.bind(("127.0.0.1", 0))
        listen_port = reserve.getsockname()[1]
        reserve.close()

        proc = subprocess.Popen(
            [sys.executable, "-c", wrapper, str(PROXY), str(root), str(listen_port), str(target_port), log_id]
        )
        try:
            wait_for_record("listening")
            with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as client:
                client.settimeout(2)
                client.sendto(b"ping-udp", ("127.0.0.1", listen_port))
                data, addr = upstream.recvfrom(4096)
                assert data == b"ping-udp"
                upstream.sendto(b"pong-udp", addr)
                reply, _ = client.recvfrom(4096)
                assert reply == b"pong-udp"
        finally:
            proc.terminate()
            proc.wait(timeout=3)


def test_console_proxy_udp_nat_table_lru_evicts_at_256_entries(proxy):
    assert proxy["_MAX_UDP_SESSIONS"] == 256
    assert proxy["_UDP_IDLE_TIMEOUT"] == 60.0
    sessions = proxy["OrderedDict"]()
    closed = []

    class FakeSock:
        def __init__(self, idx):
            self.idx = idx

        def close(self):
            closed.append(self.idx)

    for i in range(260):
        proxy["_udp_touch_or_evict"](sessions, ("10.0.0.1", 10000 + i), FakeSock(i), now=float(i))

    assert len(sessions) == 256
    assert closed == [0, 1, 2, 3]
    assert ("10.0.0.1", 10000) not in sessions
    assert ("10.0.0.1", 10259) in sessions


def test_console_proxy_udp_upstream_closes_socket_on_connect_or_bind_error(proxy, monkeypatch):
    closed = []

    class FakeSocket:
        def setblocking(self, flag):
            pass

        def setsockopt(self, *args):
            raise OSError("bind device failed")

        def connect(self, addr):
            pass

        def close(self):
            closed.append(True)

    monkeypatch.setitem(proxy["socket"].__dict__, "socket", lambda *a, **kw: FakeSocket())
    with pytest.raises(OSError, match="bind device failed"):
        proxy["_open_udp_upstream"](0, None, None, "172.16.42.15", 80, "noveabcdmg")
    assert closed == [True]


def test_console_proxy_udp_aborts_when_host_ns_restore_fails(proxy, monkeypatch):
    closed_sockets = []
    closed_fds = []

    class FakeUpstream:
        def fileno(self):
            return 99

        def setblocking(self, flag):
            pass

        def connect(self, addr):
            pass

        def close(self):
            closed_sockets.append("upstream")

    class FakeListener:
        def setsockopt(self, *args):
            pass

        def bind(self, addr):
            pass

        def setblocking(self, flag):
            pass

        def recvfrom(self, n):
            return b"hi", ("10.0.0.2", 5000)

        def close(self):
            closed_sockets.append("listener")

    fake_socks = iter([FakeListener(), FakeUpstream()])
    monkeypatch.setattr(proxy["socket"], "socket", lambda *a, **kw: next(fake_socks))
    monkeypatch.setattr(proxy["os"], "open", lambda path, flags: 101 if "self" in path else 102)
    monkeypatch.setattr(proxy["os"], "close", lambda fd: closed_fds.append(fd))
    monkeypatch.setattr(proxy["os"].path, "exists", lambda p: True)

    def fake_setns(fd, *, label):
        if fd == 101:
            raise OSError(1, "cannot restore host netns")

    monkeypatch.setitem(proxy, "_setns_fd", fake_setns)
    monkeypatch.setitem(proxy, "_open_watch_handle", lambda pid: (None, None, False))
    monkeypatch.setitem(proxy, "_watch_pid_exited", lambda *a, **kw: False)

    class FakeSelector:
        def register(self, fileobj, events, data=None):
            self.listener_key = type("Key", (), {"data": data})()

        def select(self, timeout=None):
            return [(self.listener_key, 1)]

        def close(self):
            closed_sockets.append("selector")

    monkeypatch.setattr(proxy["selectors"], "DefaultSelector", FakeSelector)

    with pytest.raises(proxy["NetnsRestoreError"]):
        proxy["_serve_udp"](4242, 40001, "127.0.0.1", 5353, None, None, None)
    assert "upstream" in closed_sockets
    assert "listener" in closed_sockets
    assert "selector" in closed_sockets
    assert sorted(closed_fds) == [101, 102]


def test_console_proxy_open_watch_handle_marks_dead_on_process_lookup_error(proxy, monkeypatch):
    monkeypatch.setattr(proxy["os"], "pidfd_open", lambda pid: (_ for _ in ()).throw(ProcessLookupError(pid)), raising=False)
    pidfd, start_time, already_dead = proxy["_open_watch_handle"](4242)
    assert pidfd is None
    assert start_time is None
    assert already_dead is True
    assert proxy["_watch_pid_exited"](4242, pidfd, start_time, already_dead) is True


@pytest.mark.parametrize(
    "argv",
    [
        ["proxy", "1234", "25000", "80", "--netns", "nve-abcd-d1-oob"],
        [
            "proxy",
            "0",
            "25000",
            "80",
            "--netns",
            "nve-abcd-d1-oob",
            "--bind-bridge",
            "noveabcdmg",
            "--target-ip",
            "192.168.1.99",
        ],
        ["proxy", "0", "25000", "80", "--lease-file", "/tmp/lease.json"],
        ["proxy", "0", "25000", "80", "--netns", "../bad", "--target-ip", "192.168.1.99"],
        ["proxy", "0", "25000", "80", "--netns", "nve-abcd-d1-oob/extra", "--target-ip", "192.168.1.99"],
        ["proxy", "0", "25000", "80", "--netns", "nve-abcd-d1-oob"],
        ["proxy", "0", "25000", "80", "--netns", "nve-abcd-d1-oob", "--target-ip", "127.0.0.1"],
    ],
)
def test_console_proxy_cli_rejects_invalid_netns_and_lease_combinations(proxy, monkeypatch, argv):
    monkeypatch.setattr(sys, "argv", argv)
    assert proxy["main"]() == 2


def test_console_proxy_netns_and_lease_security_validation(proxy, tmp_path):
    netns_dir = tmp_path / "netns"
    netns_dir.mkdir()
    real_ns = tmp_path / "real_ns"
    real_ns.write_text("")
    (netns_dir / "nve-abcd-d1-oob").symlink_to(real_ns)
    proxy["_NETNS_RUN_DIR"] = netns_dir

    with pytest.raises(ValueError):
        proxy["_setns_to_netns"]("../evil")
    with pytest.raises(OSError):
        proxy["_setns_to_netns"]("nve-abcd-d1-oob")

    real_lease = tmp_path / "real-lease.json"
    real_lease.write_text(json.dumps({"status": "bound", "target_ip": "192.168.1.1"}))
    symlink_lease = tmp_path / "sym-lease.json"
    symlink_lease.symlink_to(real_lease)
    assert proxy["_resolve_dynamic_target"](symlink_lease, None, "127.0.0.1")[0] is None

    big_lease = tmp_path / "big-lease.json"
    big_lease.write_text(json.dumps({"status": "bound", "target_ip": "192.168.1.1", "pad": "x" * 20000}))
    assert proxy["_resolve_dynamic_target"](big_lease, None, "127.0.0.1")[0] is None

    for bad_payload in [
        {"status": "discovering", "target_ip": None},
        {"status": "missing_target", "target_ip": None},
        {"status": "expired", "target_ip": "192.168.1.1"},
        {"status": "bound", "target_ip": "127.0.0.1"},
        {"status": "bound", "target_ip": "169.254.1.1"},
        {"status": "bound", "target_ip": "224.0.0.1"},
        {"status": "bound", "target_ip": "0.0.0.0"},
        {"status": "bound", "target_ip": "0.1.2.3"},
        {"status": "bound", "target_ip": "255.255.255.255"},
        {"status": "bound", "client_ip": "192.168.1.100", "target_ip": "192.168.1.100"},
        {"status": "bound", "client_ip": "192.168.1.100", "prefixlen": 24, "target_ip": "192.168.1.0"},
        {"status": "bound", "client_ip": "192.168.1.100", "prefixlen": 24, "target_ip": "192.168.1.255"},
    ]:
        bad_file = tmp_path / "bad-lease.json"
        bad_file.write_text(json.dumps(bad_payload))
        assert proxy["_resolve_dynamic_target"](bad_file, None, "127.0.0.1")[0] is None


def _atomic_write_json(path: Path, payload: dict) -> None:
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(payload))
    os.replace(tmp, path)


def test_console_proxy_tcp_netns_lease_pending_bound_and_renew_swap(tmp_path):
    wrapper = """
import runpy
import socket
import sys
from pathlib import Path

script, log_root, netns_root, dials_file, listen, target, log_id, lease_file, netns = sys.argv[1:]
dials_path = Path(dials_file)

class RedirectSocket(socket.socket):
    def bind(self, address):
        return super().bind(('127.0.0.1', address[1]))

    def connect(self, address):
        with dials_path.open('a') as f:
            f.write(f"{address[0]}\\n")
        return super().connect(('127.0.0.1', address[1]))

run = runpy.run_path(script)['main']
run.__globals__['_LOG_DIR'] = Path(log_root)
run.__globals__['_NETNS_RUN_DIR'] = Path(netns_root)
run.__globals__['_setns_fd'] = lambda fd, *, label: None
socket.socket = RedirectSocket
sys.argv = [
    script, '0', listen, target,
    '--netns', netns,
    '--lease-file', lease_file,
    '--log-id', log_id,
]
raise SystemExit(run())
"""
    log_id = "1" * 32
    root = tmp_path / "diagnostics"
    log = root / f"{log_id}.log"
    netns_dir = tmp_path / "netns"
    netns_dir.mkdir()
    netns_name = "nve-abcd-d1-oob"
    (netns_dir / netns_name).write_text("")
    lease_file = tmp_path / f"{netns_name}.json"
    dials_file = tmp_path / "dials.txt"

    def wait_for_record(expected, count=1):
        deadline = time.monotonic() + 3
        while time.monotonic() < deadline:
            if log.exists() and log.read_text().count(expected) >= count:
                return
            time.sleep(0.02)
        pytest.fail(f"Proxy did not record {expected}.")

    with socket.socket() as upstream, socket.socket() as reserve:
        upstream.bind(("127.0.0.1", 0))
        upstream.listen(4)
        upstream.settimeout(2)
        target_port = upstream.getsockname()[1]

        reserve.bind(("127.0.0.1", 0))
        listen_port = reserve.getsockname()[1]
        reserve.close()

        proc = subprocess.Popen(
            [
                sys.executable,
                "-c",
                wrapper,
                str(PROXY),
                str(root),
                str(netns_dir),
                str(dials_file),
                str(listen_port),
                str(target_port),
                log_id,
                str(lease_file),
                netns_name,
            ]
        )
        try:
            wait_for_record("listening")
            with socket.create_connection(("127.0.0.1", listen_port), timeout=2) as client:
                assert client.recv(1) == b""
            wait_for_record("upstream-lease-pending", 1)

            _atomic_write_json(lease_file, {"status": "discovering", "target_ip": None})
            for _ in range(4):
                with socket.create_connection(("127.0.0.1", listen_port), timeout=2) as client:
                    assert client.recv(1) == b""
            assert log.read_text().count("upstream-lease-pending") == 1
            assert not dials_file.exists()

            _atomic_write_json(
                lease_file,
                {"status": "bound", "client_ip": "192.168.1.100", "target_ip": "192.168.1.10"},
            )
            with socket.create_connection(("127.0.0.1", listen_port), timeout=2) as client:
                conn, _ = upstream.accept()
                with conn:
                    conn.settimeout(2)
                    client.sendall(b"first-target")
                    assert conn.recv(4096) == b"first-target"
                    conn.sendall(b"reply-1")
                    assert client.recv(4096) == b"reply-1"

            _atomic_write_json(
                lease_file,
                {"status": "bound", "client_ip": "192.168.2.100", "target_ip": "192.168.2.20"},
            )
            with socket.create_connection(("127.0.0.1", listen_port), timeout=2) as client:
                conn, _ = upstream.accept()
                with conn:
                    conn.settimeout(2)
                    client.sendall(b"second-target")
                    assert conn.recv(4096) == b"second-target"
                    conn.sendall(b"reply-2")
                    assert client.recv(4096) == b"reply-2"

            assert dials_file.read_text().splitlines() == ["192.168.1.10", "192.168.2.20"]
        finally:
            proc.terminate()
            proc.wait(timeout=3)


def test_console_proxy_tcp_explicit_target_ip_waits_for_bound_lease(tmp_path):
    wrapper = """
import runpy
import socket
import sys
from pathlib import Path

script, log_root, netns_root, dials_file, listen, target, log_id, lease_file, netns, explicit_ip = sys.argv[1:]
dials_path = Path(dials_file)

class RedirectSocket(socket.socket):
    def bind(self, address):
        return super().bind(('127.0.0.1', address[1]))

    def connect(self, address):
        with dials_path.open('a') as f:
            f.write(f"{address[0]}\\n")
        return super().connect(('127.0.0.1', address[1]))

run = runpy.run_path(script)['main']
run.__globals__['_LOG_DIR'] = Path(log_root)
run.__globals__['_NETNS_RUN_DIR'] = Path(netns_root)
run.__globals__['_setns_fd'] = lambda fd, *, label: None
socket.socket = RedirectSocket
sys.argv = [
    script, '0', listen, target,
    '--netns', netns,
    '--lease-file', lease_file,
    '--target-ip', explicit_ip,
    '--log-id', log_id,
]
raise SystemExit(run())
"""
    log_id = "2" * 32
    root = tmp_path / "diagnostics"
    log = root / f"{log_id}.log"
    netns_dir = tmp_path / "netns"
    netns_dir.mkdir()
    netns_name = "nve-abcd-d1-oob"
    (netns_dir / netns_name).write_text("")
    lease_file = tmp_path / f"{netns_name}.json"
    _atomic_write_json(lease_file, {"status": "discovering", "target_ip": None})
    dials_file = tmp_path / "dials.txt"

    def wait_for_record(expected, count=1):
        deadline = time.monotonic() + 3
        while time.monotonic() < deadline:
            if log.exists() and log.read_text().count(expected) >= count:
                return
            time.sleep(0.02)
        pytest.fail(f"Proxy did not record {expected}.")

    with socket.socket() as upstream, socket.socket() as reserve:
        upstream.bind(("127.0.0.1", 0))
        upstream.listen(2)
        upstream.settimeout(2)
        target_port = upstream.getsockname()[1]

        reserve.bind(("127.0.0.1", 0))
        listen_port = reserve.getsockname()[1]
        reserve.close()

        proc = subprocess.Popen(
            [
                sys.executable,
                "-c",
                wrapper,
                str(PROXY),
                str(root),
                str(netns_dir),
                str(dials_file),
                str(listen_port),
                str(target_port),
                log_id,
                str(lease_file),
                netns_name,
                "192.168.1.50",
            ]
        )
        try:
            wait_for_record("listening")
            with socket.create_connection(("127.0.0.1", listen_port), timeout=2) as client:
                assert client.recv(1) == b""
            wait_for_record("upstream-lease-pending", 1)
            assert not dials_file.exists()

            _atomic_write_json(
                lease_file,
                {"status": "bound", "client_ip": "192.168.1.100", "target_ip": "192.168.1.1"},
            )
            with socket.create_connection(("127.0.0.1", listen_port), timeout=2) as client:
                conn, _ = upstream.accept()
                with conn:
                    conn.settimeout(2)
                    client.sendall(b"override-ok")
                    assert conn.recv(4096) == b"override-ok"
            assert dials_file.read_text().splitlines() == ["192.168.1.50"]
        finally:
            proc.terminate()
            proc.wait(timeout=3)


def test_console_proxy_udp_netns_lease_pending_bound_and_target_swap(tmp_path):
    wrapper = """
import os
import runpy
import socket
import sys
from pathlib import Path

script, log_root, netns_root, dials_file, listen, target, log_id, lease_file, netns = sys.argv[1:]
dials_path = Path(dials_file)
orig_open = os.open

def fake_open(path, flags, *args, **kwargs):
    if str(path) == "/proc/self/ns/net":
        return orig_open(os.devnull, os.O_RDONLY)
    return orig_open(path, flags, *args, **kwargs)

class RedirectSocket(socket.socket):
    def bind(self, address):
        return super().bind(('127.0.0.1', address[1]))

    def connect(self, address):
        with dials_path.open('a') as f:
            f.write(f"{address[0]}\\n")
        return super().connect(('127.0.0.1', address[1]))

os.open = fake_open
run = runpy.run_path(script)['main']
run.__globals__['_LOG_DIR'] = Path(log_root)
run.__globals__['_NETNS_RUN_DIR'] = Path(netns_root)
run.__globals__['_setns_fd'] = lambda fd, *, label: None
socket.socket = RedirectSocket
sys.argv = [
    script, '0', listen, target,
    '--proto', 'udp',
    '--netns', netns,
    '--lease-file', lease_file,
    '--log-id', log_id,
]
raise SystemExit(run())
"""
    log_id = "3" * 32
    root = tmp_path / "diagnostics"
    log = root / f"{log_id}.log"
    netns_dir = tmp_path / "netns"
    netns_dir.mkdir()
    netns_name = "nve-abcd-d1-oob"
    (netns_dir / netns_name).write_text("")
    lease_file = tmp_path / f"{netns_name}.json"
    _atomic_write_json(lease_file, {"status": "discovering", "target_ip": None})
    dials_file = tmp_path / "dials.txt"

    def wait_for_record(expected, count=1):
        deadline = time.monotonic() + 3
        while time.monotonic() < deadline:
            if log.exists() and log.read_text().count(expected) >= count:
                return
            time.sleep(0.02)
        pytest.fail(f"Proxy did not record {expected}.")

    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as upstream, socket.socket(
        socket.AF_INET, socket.SOCK_DGRAM
    ) as reserve:
        upstream.bind(("127.0.0.1", 0))
        upstream.settimeout(0.3)
        target_port = upstream.getsockname()[1]

        reserve.bind(("127.0.0.1", 0))
        listen_port = reserve.getsockname()[1]
        reserve.close()

        proc = subprocess.Popen(
            [
                sys.executable,
                "-c",
                wrapper,
                str(PROXY),
                str(root),
                str(netns_dir),
                str(dials_file),
                str(listen_port),
                str(target_port),
                log_id,
                str(lease_file),
                netns_name,
            ]
        )
        try:
            wait_for_record("listening")
            with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as client:
                client.settimeout(2)
                client.sendto(b"drop-me", ("127.0.0.1", listen_port))
                wait_for_record("upstream-lease-pending", 1)
                with pytest.raises(socket.timeout):
                    upstream.recvfrom(4096)
                assert not dials_file.exists()

                _atomic_write_json(
                    lease_file,
                    {"status": "bound", "client_ip": "192.168.1.100", "target_ip": "192.168.1.10"},
                )
                client.sendto(b"ping-1", ("127.0.0.1", listen_port))
                data1, addr1 = upstream.recvfrom(4096)
                assert data1 == b"ping-1"
                upstream.sendto(b"pong-1", addr1)
                reply1, _ = client.recvfrom(4096)
                assert reply1 == b"pong-1"

                _atomic_write_json(
                    lease_file,
                    {"status": "bound", "client_ip": "192.168.2.100", "target_ip": "192.168.2.20"},
                )
                client.sendto(b"ping-2", ("127.0.0.1", listen_port))
                data2, addr2 = upstream.recvfrom(4096)
                assert data2 == b"ping-2"
                assert addr2 != addr1
                upstream.sendto(b"pong-2", addr2)
                reply2, _ = client.recvfrom(4096)
                assert reply2 == b"pong-2"

                _atomic_write_json(lease_file, {"status": "expired", "target_ip": None})
                client.sendto(b"drop-after-expire", ("127.0.0.1", listen_port))
                with pytest.raises(socket.timeout):
                    upstream.recvfrom(4096)
                assert log.read_text().count("upstream-lease-pending") == 1
            assert dials_file.read_text().splitlines() == ["192.168.1.10", "192.168.2.20"]
        finally:
            proc.terminate()
            proc.wait(timeout=3)


def test_console_proxy_udp_explicit_target_resets_session_on_client_ip_change(tmp_path):
    wrapper = """
import os
import runpy
import socket
import sys
from pathlib import Path

script, log_root, netns_root, dials_file, listen, target, log_id, lease_file, netns, explicit_ip = sys.argv[1:]
dials_path = Path(dials_file)
orig_open = os.open

def fake_open(path, flags, *args, **kwargs):
    if str(path) == "/proc/self/ns/net":
        return orig_open(os.devnull, os.O_RDONLY)
    return orig_open(path, flags, *args, **kwargs)

class RedirectSocket(socket.socket):
    def bind(self, address):
        return super().bind(('127.0.0.1', address[1]))

    def connect(self, address):
        with dials_path.open('a') as f:
            f.write(f"{address[0]}\\n")
        return super().connect(('127.0.0.1', address[1]))

os.open = fake_open
run = runpy.run_path(script)['main']
run.__globals__['_LOG_DIR'] = Path(log_root)
run.__globals__['_NETNS_RUN_DIR'] = Path(netns_root)
run.__globals__['_setns_fd'] = lambda fd, *, label: None
socket.socket = RedirectSocket
sys.argv = [
    script, '0', listen, target,
    '--proto', 'udp',
    '--netns', netns,
    '--lease-file', lease_file,
    '--target-ip', explicit_ip,
    '--log-id', log_id,
]
raise SystemExit(run())
"""
    log_id = "4" * 32
    root = tmp_path / "diagnostics"
    log = root / f"{log_id}.log"
    netns_dir = tmp_path / "netns"
    netns_dir.mkdir()
    netns_name = "nve-abcd-d1-oob"
    (netns_dir / netns_name).write_text("")
    lease_file = tmp_path / f"{netns_name}.json"
    _atomic_write_json(
        lease_file,
        {"status": "bound", "client_ip": "192.168.1.100", "prefixlen": 24, "target_ip": "192.168.1.1"},
    )
    dials_file = tmp_path / "dials.txt"

    def wait_for_record(expected, count=1):
        deadline = time.monotonic() + 3
        while time.monotonic() < deadline:
            if log.exists() and log.read_text().count(expected) >= count:
                return
            time.sleep(0.02)
        pytest.fail(f"Proxy did not record {expected}.")

    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as upstream, socket.socket(
        socket.AF_INET, socket.SOCK_DGRAM
    ) as reserve:
        upstream.bind(("127.0.0.1", 0))
        upstream.settimeout(0.5)
        target_port = upstream.getsockname()[1]

        reserve.bind(("127.0.0.1", 0))
        listen_port = reserve.getsockname()[1]
        reserve.close()

        proc = subprocess.Popen(
            [
                sys.executable,
                "-c",
                wrapper,
                str(PROXY),
                str(root),
                str(netns_dir),
                str(dials_file),
                str(listen_port),
                str(target_port),
                log_id,
                str(lease_file),
                netns_name,
                "192.168.1.50",
            ]
        )
        try:
            wait_for_record("listening")
            with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as client:
                client.settimeout(2)
                client.sendto(b"ping-1", ("127.0.0.1", listen_port))
                data1, addr1 = upstream.recvfrom(4096)
                assert data1 == b"ping-1"
                upstream.sendto(b"pong-1", addr1)
                assert client.recvfrom(4096)[0] == b"pong-1"

                _atomic_write_json(
                    lease_file,
                    {"status": "bound", "client_ip": "192.168.1.101", "prefixlen": 24, "target_ip": "192.168.1.1"},
                )
                client.sendto(b"ping-2", ("127.0.0.1", listen_port))
                data2, addr2 = upstream.recvfrom(4096)
                assert data2 == b"ping-2"
                assert addr2 != addr1
                upstream.sendto(b"pong-2", addr2)
                assert client.recvfrom(4096)[0] == b"pong-2"

            assert dials_file.read_text().splitlines() == ["192.168.1.50", "192.168.1.50"]
        finally:
            proc.terminate()
            proc.wait(timeout=3)
