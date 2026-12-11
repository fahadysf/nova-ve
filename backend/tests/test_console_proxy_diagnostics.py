import json
import os
import runpy
import socket
import subprocess
import sys
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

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
sys.argv = [script, '0', listen, target, '--log-id', log_id]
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
def test_recovery_uses_configured_vnc_port_and_preserves_log_identity(monkeypatch, mode):
    from app.services import host_net
    from app.services.node_runtime_service import NodeRuntimeService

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


def _wait_for_record(path: Path, expected: str) -> None:
    deadline = time.monotonic() + 3
    while time.monotonic() < deadline:
        if path.exists() and expected in path.read_text():
            return
        time.sleep(0.02)
    pytest.fail(f"Proxy did not record {expected}.")


@pytest.mark.parametrize(
    "argv",
    [
        ["proxy", "1", "25000", "80"],
        ["proxy", "0", "1023", "80"],
        ["proxy", "0", "25000", "0"],
        ["proxy", "0", "25000", "80", "--target-ip", "10.0.0.256"],
        ["proxy", "0", "25000", "80", "--watch-pid", "1"],
        ["proxy", "0", "25000", "80", "--log-id", "not-a-log-id"],
        ["proxy", "0", "25000", "80", "--proto", "sctp"],
    ],
)
def test_console_proxy_rejects_out_of_range_or_malformed_arguments(proxy, monkeypatch, argv):
    served = []
    monkeypatch.setattr(sys, "argv", argv)
    monkeypatch.setitem(proxy, "_serve_tcp", lambda *args: served.append(args))
    monkeypatch.setitem(proxy, "_serve_udp", proxy["_serve_tcp"])

    assert proxy["main"]() == 2
    assert served == []


def test_console_proxy_hands_the_target_shape_to_the_tcp_server(proxy, monkeypatch):
    served = []
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "proxy", "0", "25000", "80", "--target-ip", "10.40.1.15",
            "--bind-bridge", "novec0den2", "--watch-pid", "4242", "--log-id", "f" * 32,
        ],
    )
    monkeypatch.setitem(proxy, "_serve_tcp", lambda *args: served.append(args) or 0)

    assert proxy["main"]() == 0
    assert served == [(0, 25000, "10.40.1.15", 80, "novec0den2", 4242, "f" * 32, None, None)]


def test_console_proxy_selects_the_udp_server_by_protocol(proxy, monkeypatch):
    served = []
    monkeypatch.setattr(sys, "argv", ["proxy", "4242", "25000", "80", "--proto", "udp"])
    monkeypatch.setitem(proxy, "_serve_udp", lambda *args: served.append(args) or 0)

    assert proxy["main"]() == 0
    assert served == [(4242, 25000, "127.0.0.1", 80, None, None, None)]


def test_console_proxy_watch_handle_marks_a_vanished_process_as_dead(proxy, monkeypatch):
    monkeypatch.setattr(
        proxy["os"], "pidfd_open", lambda pid: (_ for _ in ()).throw(ProcessLookupError(pid)), raising=False
    )
    pidfd, start_time, already_dead = proxy["_open_watch_handle"](4242)
    assert (pidfd, start_time, already_dead) == (None, None, True)
    assert proxy["_watch_pid_exited"](4242, pidfd, start_time, already_dead) is True


def test_console_proxy_exits_when_the_watched_process_exits(tmp_path):
    wrapper = """
import runpy
import socket
import sys
from pathlib import Path

class LoopbackSocket(socket.socket):
    def bind(self, address):
        return super().bind(('127.0.0.1', address[1]))

script, log_root, listen, watch_pid, log_id = sys.argv[1:]
run = runpy.run_path(script)['main']
run.__globals__['_LOG_DIR'] = Path(log_root)
socket.socket = LoopbackSocket
sys.argv = [script, '0', listen, '9', '--watch-pid', watch_pid, '--log-id', log_id]
raise SystemExit(run())
"""
    log_id = "9" * 32
    root = tmp_path / "diagnostics"
    log = root / f"{log_id}.log"
    watched = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
    with socket.socket() as reserve:
        reserve.bind(("127.0.0.1", 0))
        listen_port = reserve.getsockname()[1]
    proxy = subprocess.Popen(
        [sys.executable, "-c", wrapper, str(PROXY), str(root), str(listen_port), str(watched.pid), log_id]
    )
    try:
        _wait_for_record(log, "listening")
        watched.kill()

        assert proxy.wait(timeout=5) == 0
        assert "target-namespace-missing" in log.read_text()
    finally:
        for proc in (proxy, watched):
            if proc.poll() is None:
                proc.kill()
            proc.wait()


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
    log = tmp_path / "diagnostics" / f"{log_id}.log"

    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as upstream:
        upstream.bind(("127.0.0.1", 0))
        upstream.settimeout(2)
        target_port = upstream.getsockname()[1]

        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as reserve:
            reserve.bind(("127.0.0.1", 0))
            listen_port = reserve.getsockname()[1]

        proc = subprocess.Popen(
            [
                sys.executable,
                "-c",
                wrapper,
                str(PROXY),
                str(log.parent),
                str(listen_port),
                str(target_port),
                log_id,
            ]
        )
        try:
            _wait_for_record(log, "listening")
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


def test_console_proxy_udp_keeps_at_most_one_session_per_client_up_to_the_cap(proxy):
    sessions = proxy["OrderedDict"]()
    closed = []

    class SessionSocket:
        def __init__(self, index):
            self.index = index

        def close(self):
            closed.append(self.index)

    for index in range(260):
        proxy["_udp_touch_or_evict"](
            sessions, ("10.0.0.1", 10000 + index), SessionSocket(index), now=float(index)
        )

    assert len(sessions) == 256
    assert closed == [0, 1, 2, 3]
    assert ("10.0.0.1", 10000) not in sessions
    assert ("10.0.0.1", 10259) in sessions


def test_console_proxy_udp_session_dies_after_sixty_idle_seconds(proxy):
    sessions = proxy["OrderedDict"]()
    closed = []

    class SessionSocket:
        def __init__(self, name):
            self.name = name

        def close(self):
            closed.append(self.name)

    sessions[("10.0.0.1", 1)] = (SessionSocket("idle"), 0.0)
    sessions[("10.0.0.1", 2)] = (SessionSocket("recent"), 71.0)

    proxy["_udp_evict_idle"](sessions, now=130.0)

    assert closed == ["idle"]
    assert list(sessions) == [("10.0.0.1", 2)]


def test_console_proxy_udp_upstream_socket_is_closed_when_binding_the_bridge_fails(proxy, monkeypatch):
    closed = []

    class FakeSocket:
        def setblocking(self, flag):
            pass

        def setsockopt(self, *args):
            raise OSError("bind device failed")

        def close(self):
            closed.append(True)

    monkeypatch.setitem(proxy["socket"].__dict__, "socket", lambda *args, **kwargs: FakeSocket())
    with pytest.raises(OSError, match="bind device failed"):
        proxy["_open_udp_upstream"](None, None, 0, "10.40.1.15", 80, "novec0den2")
    assert closed == [True]


def test_console_proxy_udp_aborts_when_the_host_namespace_cannot_be_restored(proxy, monkeypatch):
    closed_sockets = []
    closed_fds = []

    class FakeUpstream:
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

        def recvfrom(self, size):
            return b"fixture", ("10.0.0.2", 5000)

        def close(self):
            closed_sockets.append("listener")

    fake_sockets = iter([FakeListener(), FakeUpstream()])
    monkeypatch.setattr(proxy["socket"], "socket", lambda *args, **kwargs: next(fake_sockets))
    monkeypatch.setattr(proxy["os"], "open", lambda path, flags: 101 if "self" in path else 102)
    monkeypatch.setattr(proxy["os"], "close", lambda fd: closed_fds.append(fd))
    monkeypatch.setattr(proxy["os"].path, "exists", lambda path: True)

    def fail_host_restore(fd, *, label):
        if fd == 101:
            raise OSError(1, "cannot restore host netns")

    monkeypatch.setitem(proxy, "_setns_fd", fail_host_restore)
    monkeypatch.setitem(proxy, "_watch_pid_exited", lambda *args, **kwargs: False)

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
    assert closed_sockets == ["upstream", "selector", "listener"]
    assert sorted(closed_fds) == [101, 102]


def _write_lease(path: Path, payload: dict) -> Path:
    path.write_text(json.dumps(payload))
    return path


def test_console_proxy_reads_the_management_target_of_a_bound_lease(proxy, tmp_path):
    lease = _write_lease(tmp_path / "nve-0000-d1-oob.json", {"status": "bound", "client_ip": "10.20.30.18", "target_ip": "10.20.30.1"})

    assert proxy["_lease_target"](str(lease)) == "10.20.30.1"


@pytest.mark.parametrize(
    "payload",
    [
        {"status": "discovering", "target_ip": None},
        {"status": "bound", "target_ip": None},
        {"status": "bound", "client_ip": "10.0.0.5", "target_ip": "10.0.0.5"},
        {"status": "bound", "target_ip": "127.0.0.1"},
    ],
)
def test_console_proxy_refuses_a_lease_without_a_routable_peer(proxy, tmp_path, payload):
    lease = _write_lease(tmp_path / "lease.json", payload)

    with pytest.raises(ValueError):
        proxy["_lease_target"](str(lease))


def test_console_proxy_hands_the_named_namespace_and_its_lease_to_the_tcp_server(proxy, monkeypatch):
    served = []
    lease = "/run/nova-ve/oob-leases/nve-0000-d1-oob.json"
    monkeypatch.setattr(
        sys, "argv", ["proxy", "0", "21000", "22", "--netns", "nve-0000-d1-oob", "--lease-file", lease]
    )
    monkeypatch.setitem(proxy, "_serve_tcp", lambda *args: served.append(args) or 0)

    assert proxy["main"]() == 0
    assert served == [(0, 21000, "127.0.0.1", 22, None, None, None, "nve-0000-d1-oob", lease)]


@pytest.mark.parametrize(
    "argv",
    [
        ["4242", "21000", "22", "--netns", "nve-0000-d1-oob"],
        ["0", "21000", "22", "--proto", "udp", "--netns", "nve-0000-d1-oob"],
        ["0", "21000", "22", "--netns", "../../etc"],
        ["0", "21000", "22", "--lease-file", "/run/nova-ve/oob-leases/x.json"],
    ],
)
def test_console_proxy_refuses_a_namespace_or_lease_it_cannot_enter(proxy, monkeypatch, argv):
    served = []
    monkeypatch.setattr(sys, "argv", ["proxy", *argv])
    monkeypatch.setitem(proxy, "_serve_tcp", lambda *args: served.append(args) or 0)

    assert proxy["main"]() == 2
    assert served == []


def test_console_proxy_worker_enters_the_named_namespace_and_dials_the_lease_target(proxy, tmp_path, monkeypatch):
    lease = _write_lease(tmp_path / "nve-0000-d1-oob.json", {"status": "bound", "target_ip": "10.20.30.1"})
    events = []

    def record_open(path, *flags):
        events.append(("open", str(path)))
        return os.open(path, *flags) if str(path) == str(lease) else 99

    fake_os = SimpleNamespace(
        **{name: getattr(os, name) for name in ("O_RDONLY", "O_NOFOLLOW", "O_CLOEXEC", "fstat", "fdopen")},
        open=record_open,
        close=lambda fd: None,
        _exit=lambda code: events.append(("exit", code)),
    )
    upstream = Mock()
    upstream.connect.side_effect = lambda address: events.append(("connect", address))
    monkeypatch.setitem(proxy, "os", fake_os)
    monkeypatch.setitem(proxy, "socket", SimpleNamespace(AF_INET=socket.AF_INET, SOCK_STREAM=socket.SOCK_STREAM, socket=lambda *_args: upstream))
    monkeypatch.setitem(proxy, "_setns_fd", lambda fd, *, label: events.append(("setns", label)))
    monkeypatch.setitem(proxy, "_bind_to_device", lambda sock, bridge: None)
    monkeypatch.setitem(proxy, "_splice", lambda first, second: None)

    proxy["_serve_one"](Mock(), 0, "127.0.0.1", 22, None, None, "nve-0000-d1-oob", str(lease))

    assert events == [
        ("open", str(lease)),
        ("open", "/run/netns/nve-0000-d1-oob"),
        ("setns", "/run/netns/nve-0000-d1-oob"),
        ("connect", ("10.20.30.1", 22)),
        ("exit", 0),
    ]
