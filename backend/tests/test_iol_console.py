# SPDX-License-Identifier: Apache-2.0
"""The per-node IOL console process (#465), run for real against a stand-in image."""

import errno
import os
from pathlib import Path
import signal
import socket
import subprocess
import sys
import textwrap
import time

import psutil
import pytest

from app.services.runtime.iol import (
    IolLauncher,
    IolStartError,
    _ConsoleReports,
)
from app.services.runtime.iol_console import (
    _TELNET_DO,
    _TELNET_ECHO,
    _TELNET_IAC,
    _TELNET_SB,
    _TELNET_SE,
    _TELNET_SERVER_NEGOTIATION,
    _TELNET_SUPPRESS_GO_AHEAD,
    _TelnetInputFilter,
)

_BACKEND = Path(__file__).resolve().parents[1]

# Like IOL, the stand-in busy-loops if its terminal goes away.
_IMAGE_BODY = textwrap.dedent(
    """
    import os, sys
    os.write(1, b"fake IOS ready\\r\\nRouter#")
    while True:
        try:
            line = os.read(0, 1024).strip()
        except OSError:
            continue
        if line == b"quit":
            os.write(1, b"bye\\r\\n")
            sys.exit(0)
        if line:
            os.write(1, b"got:" + repr(line).encode() + b"\\r\\n")
    """
)


def test_iol_console_advertises_remote_echo_to_telnet_clients():
    assert _TELNET_SERVER_NEGOTIATION == bytes(
        [
            _TELNET_IAC,
            251,
            _TELNET_ECHO,
            _TELNET_IAC,
            251,
            _TELNET_SUPPRESS_GO_AHEAD,
        ]
    )


def test_iol_telnet_filter_strips_negotiation_and_preserves_input():
    parser = _TelnetInputFilter()

    filtered = parser.feed(
        bytes([_TELNET_IAC, _TELNET_DO, _TELNET_ECHO])
        + b"show"
        + bytes([_TELNET_IAC, _TELNET_DO, _TELNET_SUPPRESS_GO_AHEAD])
        + b" clock\r"
    )

    assert filtered == b"show clock\r"


def test_iol_telnet_filter_handles_split_subnegotiation():
    parser = _TelnetInputFilter()

    assert parser.feed(bytes([_TELNET_IAC, _TELNET_SB, 31, 0, 80])) == b""
    assert parser.feed(bytes([0, 24, _TELNET_IAC, _TELNET_SE]) + b"x") == b"x"


def test_iol_telnet_filter_preserves_escaped_iac_data():
    parser = _TelnetInputFilter()

    assert parser.feed(b"a" + bytes([_TELNET_IAC, _TELNET_IAC]) + b"b") == (
        b"a" + bytes([_TELNET_IAC]) + b"b"
    )


def _script(path: Path, body: str, interpreter: str = sys.executable) -> Path:
    path.write_text(f"#!{interpreter}\n{body}")
    path.chmod(0o755)
    return path


def _exits_at_once(path: Path) -> Path:
    """A stand-in that fails inside the launch grace period."""
    script = _script(path, "echo 'licence check failed'\n", "/bin/sh")
    # macOS holds the first run of a new executable for a security check.
    subprocess.run([str(script)], capture_output=True, check=False)
    return script


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("0.0.0.0", 0))
        return sock.getsockname()[1]


def _gone(pid: int) -> bool:
    try:
        return psutil.Process(pid).status() == psutil.STATUS_ZOMBIE
    except psutil.NoSuchProcess:
        return True


def _wait_until(condition, timeout: float = 10.0) -> None:
    deadline = time.monotonic() + timeout
    while not condition():
        assert time.monotonic() < deadline, "condition not met in time"
        time.sleep(0.02)


def _read_until(client: socket.socket, marker: bytes) -> bytes:
    received = b""
    while marker not in received:
        chunk = client.recv(4096)
        assert chunk, f"console closed before {marker!r}: {received!r}"
        received += chunk
    return received


def _send_line(port: int, line: bytes, expected: bytes) -> None:
    with socket.create_connection(("127.0.0.1", port), timeout=5) as client:
        _read_until(client, _TELNET_SERVER_NEGOTIATION)
        client.sendall(bytes([_TELNET_IAC, _TELNET_DO, _TELNET_ECHO]) + line + b"\r")
        _read_until(client, expected)


def _refused(port: int) -> bool:
    try:
        socket.create_connection(("127.0.0.1", port), timeout=1).close()
    except ConnectionRefusedError:
        return True
    return False


@pytest.fixture
def processes():
    """PIDs to kill if a test leaves them running."""
    pids: list[int] = []
    yield pids
    for pid in pids:
        try:
            os.kill(pid, signal.SIGKILL)
        except ProcessLookupError:
            pass


@pytest.fixture
def console(tmp_path: Path, processes):
    """Launch a console process the way the service does."""
    image = _script(tmp_path / "image.py", _IMAGE_BODY)
    log = tmp_path / "stdout.log"
    started: list[subprocess.Popen] = []

    def launch(command: list[str] | None = None, port: int | None = None):
        port = port or _free_port()
        helper = IolLauncher._spawn_console(
            command or [str(image)],
            work_dir=tmp_path,
            console_port=port,
            log_path=log,
            error_path=tmp_path / "stderr.log",
            env=None,
        )
        started.append(helper)
        processes.append(helper.pid)
        reports = _ConsoleReports(helper.stdout, 10)
        first = reports.next()
        second = None
        if first and "pid" in first:
            processes.append(first["pid"])
            second = reports.next()
        helper.stdout.close()
        return helper, port, first, second

    launch.image = image
    launch.log = log
    yield launch
    for helper in started:
        helper.kill()
        helper.wait()


def test_console_serves_the_image_terminal_and_stops_it_on_sigterm(console):
    helper, port, first, second = console()
    assert second == {"ready": True}

    # The telnet negotiation sent by the client never reaches the image.
    _send_line(port, b"ping", b"got:b'ping'")
    _send_line(port, b"again", b"got:b'again'")
    log = console.log.read_bytes()
    assert b"fake IOS ready" in log and b"got:b'again'" in log

    helper.terminate()

    assert helper.wait(timeout=10) == 0
    _wait_until(lambda: _gone(first["pid"]))
    assert _refused(port)


def test_console_ends_with_its_image(console):
    helper, port, first, _ = console()

    _send_line(port, b"quit", b"bye")

    assert helper.wait(timeout=10) == 0
    assert _gone(first["pid"])
    assert console.log.read_bytes().rstrip().endswith(b"bye")
    assert _refused(port)


def test_console_outlives_the_service_that_launched_it(tmp_path: Path, processes):
    """#465: a backend restart must leave the console and the device alone."""
    image = _script(tmp_path / "image.py", _IMAGE_BODY)
    port = _free_port()
    service = _script(
        tmp_path / "service.py",
        textwrap.dedent(
            f"""
            import sys
            from pathlib import Path
            sys.path.insert(0, {str(_BACKEND)!r})
            from app.services.runtime.iol import IolLauncher, _ConsoleReports

            work = Path({str(tmp_path)!r})
            helper = IolLauncher._spawn_console(
                [{str(image)!r}], work_dir=work, console_port={port},
                log_path=work / "stdout.log", error_path=work / "stderr.log", env=None,
            )
            reports = _ConsoleReports(helper.stdout, 10)
            pid = reports.next()["pid"]
            assert reports.next() == {{"ready": True}}
            print(helper.pid, pid, flush=True)
            """
        ),
    )

    launched = subprocess.run(
        [sys.executable, str(service)], capture_output=True, text=True, timeout=60, check=True
    )
    helper_pid, image_pid = (int(value) for value in launched.stdout.split())
    processes.extend([helper_pid, image_pid])

    _send_line(port, b"still here", b"got:b'still here'")
    running = [psutil.Process(helper_pid), psutil.Process(image_pid)]
    before = [sum(process.cpu_times()[:2]) for process in running]
    time.sleep(1.0)
    used = [sum(process.cpu_times()[:2]) - start for process, start in zip(running, before)]
    assert max(used) < 0.3, f"console processes are busy-looping: {used}"

    os.kill(helper_pid, signal.SIGTERM)
    _wait_until(lambda: _gone(helper_pid) and _gone(image_pid))


def test_console_does_not_spin_when_its_image_closes_the_terminal(console, tmp_path: Path):
    quiet = _script(
        tmp_path / "quiet.py",
        "import os, time\nfor fd in (0, 1, 2):\n    os.close(fd)\ntime.sleep(60)\n",
    )

    helper, _, first, second = console(command=[str(quiet)])
    assert second == {"ready": True}
    running = psutil.Process(helper.pid)
    time.sleep(0.5)  # let the image close its terminal
    before = sum(running.cpu_times()[:2])
    time.sleep(1.0)

    assert sum(running.cpu_times()[:2]) - before < 0.3
    helper.terminate()
    assert helper.wait(timeout=10) == 0
    _wait_until(lambda: _gone(first["pid"]))


def test_console_stops_the_image_if_its_launcher_goes_away(tmp_path: Path):
    image = _script(tmp_path / "abandoned.py", _IMAGE_BODY)
    port = _free_port()
    helper = IolLauncher._spawn_console(
        [str(image)],
        work_dir=tmp_path,
        console_port=port,
        log_path=tmp_path / "stdout.log",
        error_path=tmp_path / "stderr.log",
        env=None,
    )
    helper.stdout.close()  # before the console process has reported anything

    assert helper.wait(timeout=20) == 1
    assert _refused(port)
    _wait_until(
        lambda: not any(
            str(image) in (process.info["cmdline"] or [])
            for process in psutil.process_iter(["cmdline"])
        )
    )


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="parent-death signal is Linux only")
def test_image_never_outlives_a_killed_console(console):
    helper, _, first, _ = console()

    helper.kill()
    helper.wait(timeout=10)

    _wait_until(lambda: _gone(first["pid"]))


def test_console_reports_an_image_that_cannot_execute(console, tmp_path: Path):
    broken = _script(tmp_path / "broken.py", "", interpreter="/nonexistent/loader")

    helper, _, first, _ = console(command=[str(broken)])

    assert first["errno"] == errno.ENOENT
    assert helper.wait(timeout=10) == 1


def test_console_reports_an_image_that_exits_at_once(console, tmp_path: Path):
    short = _exits_at_once(tmp_path / "short.sh")

    helper, _, first, second = console(command=[str(short)])

    assert "pid" in first
    assert second == {"error": "exited"}
    assert helper.wait(timeout=10) == 1
    assert b"licence check failed" in console.log.read_bytes()


def test_console_does_not_start_the_image_when_its_port_is_taken(console, tmp_path: Path):
    marker = tmp_path / "ran"
    image = _script(tmp_path / "marker.py", f"open({str(marker)!r}, 'w').close()\n")
    with socket.socket() as taken:
        taken.bind(("0.0.0.0", 0))
        taken.listen()
        port = taken.getsockname()[1]

        helper, _, first, _ = console(command=[str(image)], port=port)

        assert str(port) in first["error"]
        assert helper.wait(timeout=10) == 1
    assert not marker.exists()


@pytest.fixture
def launcher(tmp_path: Path, monkeypatch, processes):
    """``IolLauncher.start_node`` with real processes and a stand-in uBridge."""
    ubridge = _script(tmp_path / "ubridge.py", "import time\ntime.sleep(60)\n")

    class FakeUbridgeClient:
        def __init__(self, port):
            pass

        def request(self, command):
            return None

        def close(self):
            return None

    monkeypatch.setattr("app.services.runtime.iol._UBRIDGE_BINARY", str(ubridge))
    monkeypatch.setattr("app.services.runtime.iol._UbridgeClient", FakeUbridgeClient)
    monkeypatch.setattr(IolLauncher, "resolve_iourc", staticmethod(lambda image_path: None))
    monkeypatch.setattr(IolLauncher, "_processes", {})
    monkeypatch.setattr(IolLauncher, "_console_parents", {})

    def start(image: Path, port: int):
        return IolLauncher.start_node(
            lab_id="lab-console",
            node_id=1,
            node={"id": 1, "type": "iol", "image": str(image), "ethernet": 4, "ram": 256},
            images_root=tmp_path,
            work_dir=tmp_path / "work",
            console_port=port,
            attachments=[],
            tap_factory=lambda *_: pytest.fail("unexpected TAP setup"),
        )

    yield start
    for pid, process in list(IolLauncher._processes.items()):
        processes.append(pid)


def test_launcher_runs_a_node_behind_a_console_process_and_stops_all_of_it(
    launcher, tmp_path: Path, processes
):
    port = _free_port()
    record = launcher(_script(tmp_path / "image.bin", _IMAGE_BODY), port)
    runtime = record.as_runtime()
    pids = [runtime["pid"], runtime["console_helper_pid"], runtime["ubridge_pid"]]
    processes.extend(pids)

    assert psutil.Process(runtime["pid"]).ppid() == runtime["console_helper_pid"]
    assert runtime["console_helper_create_time"] == (
        psutil.Process(runtime["console_helper_pid"]).create_time()
    )
    assert IolLauncher.owns_live_process(runtime["pid"])
    _send_line(port, b"ping", b"got:b'ping'")

    IolLauncher.stop_runtime(runtime)

    _wait_until(lambda: all(_gone(pid) for pid in pids))
    assert _refused(port)
    _wait_until(lambda: not IolLauncher._processes and not IolLauncher._console_parents)


def test_launcher_forgets_a_console_whose_image_exits_later(
    launcher, tmp_path: Path, processes
):
    port = _free_port()
    record = launcher(_script(tmp_path / "image.bin", _IMAGE_BODY), port)
    processes.extend([record.pid, record.console_helper_pid, record.ubridge_pid])

    _send_line(port, b"quit", b"bye")

    _wait_until(
        lambda: record.console_helper_pid not in IolLauncher._processes
        and not IolLauncher._console_parents
    )
    assert not IolLauncher.owns_live_process(record.pid)
    IolLauncher.stop_runtime(record.as_runtime())


def test_launcher_stops_the_node_when_the_console_never_reports_ready(
    launcher, tmp_path: Path, monkeypatch
):
    answers = iter([_ConsoleReports.next, lambda reports: None])
    monkeypatch.setattr(_ConsoleReports, "next", lambda reports: next(answers)(reports))
    port = _free_port()

    with pytest.raises(IolStartError, match="did not report in time") as failure:
        launcher(_script(tmp_path / "image.bin", _IMAGE_BODY), port)

    record = failure.value.record
    pids = [record.pid, record.console_helper_pid, record.ubridge_pid]
    assert all(pids)
    _wait_until(lambda: all(_gone(pid) for pid in pids))
    assert _refused(port)


@pytest.mark.parametrize(
    ("make_image", "message"),
    [
        (_exits_at_once, "licence check failed"),
        (lambda path: _script(path, "", "/nonexistent/loader"), "32-bit runtime packages"),
    ],
    ids=["exits-at-once", "cannot-execute"],
)
def test_launcher_explains_a_failed_start_and_leaves_nothing_running(
    launcher, tmp_path: Path, make_image, message
):
    port = _free_port()
    image = make_image(tmp_path / "image.bin")

    with pytest.raises(IolStartError, match=message) as failure:
        launcher(image, port)

    record = failure.value.record
    _wait_until(
        lambda: all(
            _gone(pid)
            for pid in (record.pid, record.console_helper_pid, record.ubridge_pid)
            if pid
        )
    )
    assert _refused(port)
    _wait_until(lambda: not IolLauncher._processes and not IolLauncher._console_parents)


def test_stop_leaves_a_process_that_reused_the_console_pid_alone(monkeypatch):
    signalled: list[int] = []
    monkeypatch.setattr(IolLauncher, "_terminate_pid", staticmethod(signalled.append))
    monkeypatch.setattr(IolLauncher, "_create_time", staticmethod(lambda pid: 2000.0))

    IolLauncher.stop_runtime({"console_helper_pid": 4242, "console_helper_create_time": 1000.0})

    assert signalled == []


@pytest.mark.parametrize("owned", [True, False], ids=["owned", "unknown"])
def test_stop_without_a_console_start_time_signals_only_an_owned_process(monkeypatch, owned):
    signalled: list[int] = []
    monkeypatch.setattr(IolLauncher, "_terminate_pid", staticmethod(signalled.append))
    monkeypatch.setattr(IolLauncher, "owns_live_process", classmethod(lambda cls, pid: owned))

    IolLauncher.stop_runtime({"console_helper_pid": 4242})

    assert signalled == ([4242] if owned else [])
