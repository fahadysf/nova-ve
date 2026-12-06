# Copyright (c) 2026 Fahad Yousuf <fahadysf@gmail.com>
# SPDX-License-Identifier: Apache-2.0

"""Console session recording (#291).

In-built (HTML5/Guacamole) telnet console sessions are relayed through a
per-session proxy: a telnet server toward guacd and a telnet client toward
the node's real console port. Recording is ON DEMAND — the proxy relays
without writing anything until the user presses record, and each
start/stop cycle produces one asciinema cast v2 file plus a raw output log
under the lab's adjacent ``.recordings`` directory.

Each recording carries its start and stop timestamps: the cast header
holds ``timestamp`` (start) and ``duration`` (until stop was pressed), and
the raw log gets explicit ``# Recording started/stopped ...`` marker
lines. Cast ``"o"`` events carry the raw terminal byte stream, so any
asciinema player renders exactly what the user saw; ``"i"`` events capture
keystrokes.

Recordings capture everything shown and typed, including echoed passwords;
read access is gated by the lab's scoped permissions (see routers/recordings).

#429 adds two things to the same relay. (1) Console snippet runs take
*exclusive ownership of console input* while they execute: the input pump
drops the browser's keystrokes instead of forwarding or recording them, and
only the owner may write upstream. (2) Each session remembers the attachment
nonce the canvas generated for one console launch, so two windows of the
same account resolve to their own relay and never to each other's. The relay
also exists when recording is disabled but snippets are enabled; in that
case the session refuses to record.

#438 reuses the same relay for *headless* console automation: the service
opens a relay bound to loopback only and attaches to it itself. Such a relay
is marked ``headless`` so a browser client never resolves to it, the
upstream connect is bounded (``UPSTREAM_CONNECT_TIMEOUT``) and
``endpoint_attached`` tells a caller that a browser already sits on a
console.
"""

import asyncio
import hashlib
import json
import logging
import os
import re
import shutil
import stat
import tempfile
import time
import uuid
from collections.abc import Callable, Iterator
from contextlib import contextmanager, suppress
from datetime import UTC, datetime
from pathlib import Path

import telnetlib3

from app.config import get_settings

_logger = logging.getLogger(__name__)

CAST_WIDTH = 120
CAST_HEIGHT = 30
PENDING_ATTACH_TIMEOUT = 120.0
RECORDINGS_FOLDER = ".recordings"
#: The lab assistant's per-lab stores in a lab's sidecar (#564: task progress, practice faults); moves with the lab.
ASSISTANT_FOLDER = ".assistant"
RECORDING_FILENAME_RE = re.compile(r"^[A-Za-z0-9._-]+\.(cast|log)$")
# #429 — per-launch console attachment nonce (canvas-generated, 128-bit).
ATTACHMENT_RE = re.compile(r"^[0-9a-f]{32}$")
ATTACHMENT_PROBLEM = "The attachment parameter must be 32 lower-case hexadecimal characters."
# #429 — how much recent console output the relay remembers so a snippet run
# can tell an idle prompt from a half-typed command line.
CONSOLE_TAIL_CHARS = 4096


def attachment_problem(value: object) -> str | None:
    """Why ``value`` is not a valid attachment nonce, or ``None`` when it is or absent."""
    if value is None or value == "":
        return None
    if not isinstance(value, str) or not ATTACHMENT_RE.fullmatch(value):
        return ATTACHMENT_PROBLEM
    return None


class ConsoleUnavailable(Exception):
    """The console a snippet run owns can no longer be written to."""


class ConsoleStalled(ConsoleUnavailable):
    """A write to the console did not drain in time: the device stopped reading."""


# #429 — upper bound on one console write. A device that stops reading its
# console must not hold a snippet run (and its cancel) hostage.
CONSOLE_SEND_TIMEOUT = 5.0
# #438 — upper bound on the relay's own connect to the node console. A
# console port that never answers (or is already serving another client)
# is reported to the attached client instead of leaving the relay half-open.
UPSTREAM_CONNECT_TIMEOUT = 5.0
RELAY_CLOSE_TIMEOUT = 2.0


def _slug(text: object) -> str:
    return re.sub(r"[^A-Za-z0-9._-]+", "-", str(text)).strip("-") or "lab"


def lab_recordings_sidecar(lab_file: Path) -> Path:
    """Storage that moves with a lab JSON without mixing adjacent labs."""
    sidecar = lab_file.parent / RECORDINGS_FOLDER / lab_file.name
    if sidecar.resolve() != sidecar:
        raise ValueError("Invalid lab recordings directory.")
    return sidecar


def lab_recordings_dir(lab_file: Path, lab_id: str) -> Path:
    # The stable ID prevents a new lab reusing the same filename from
    # inheriting the deleted lab's recording history.
    if re.fullmatch(r"[A-Za-z0-9_-]{1,80}", lab_id):
        identity = lab_id
    else:
        identity = "." + hashlib.sha256(lab_id.encode()).hexdigest()
    directory = lab_recordings_sidecar(lab_file) / identity
    if directory.resolve() != directory:
        raise ValueError("Invalid lab recordings directory.")
    return directory


def recording_lab_id(lab_file: Path, data: dict) -> str:
    return str(data.get("id") or lab_file.name)


def _private_file(path: str, flags: int) -> int:
    return os.open(path, flags, 0o600)


def read_recording_header(path: Path) -> dict:
    try:
        with path.open(encoding="utf-8") as cast:
            header = json.loads(cast.readline(65536))
        return header if isinstance(header, dict) else {}
    except ValueError:
        return {}


def delete_recording_files(cast: Path) -> None:
    log = cast.with_suffix(".log")
    try:
        mode = log.lstat().st_mode
    except FileNotFoundError:
        cast.unlink()
        return
    if not stat.S_ISREG(mode):
        raise ValueError("The recording has an invalid log file.")

    # Keep the log recoverable until the cast is removed. The log can hold
    # the only recorder identity for legacy recordings, so a failed cast
    # removal must leave the original pair readable and retryable.
    staging_dir = Path(tempfile.mkdtemp(prefix=".delete-", dir=cast.parent))
    staged_log = staging_dir / log.name
    try:
        log.rename(staged_log)
        try:
            cast.unlink()
        except OSError:
            staged_log.rename(log)
            raise
        staged_log.unlink()
    finally:
        with suppress(OSError):
            staging_dir.rmdir()


class RecordingSession:
    """One guacd<->node telnet relay with on-demand cast/log recording."""

    def __init__(
        self,
        service: "ConsoleRecordingService",
        *,
        lab_id: str,
        lab_file: Path,
        lab_name: str,
        node_id: int,
        node_name: str,
        target_host: str,
        target_port: int,
        username: str,
        mode: str,
        recording_allowed: bool = True,
        attachment: str | None = None,
        headless: bool = False,
    ) -> None:
        self.service = service
        self.lab_id = lab_id
        self.lab_file = lab_file
        self.lab_name = lab_name
        self.node_id = node_id
        self.node_name = node_name
        self.target_host = target_host
        self.target_port = target_port
        self.username = username
        self.mode = mode
        # #429 — False when the relay exists only for console snippets.
        self.recording_allowed = recording_allowed
        # #429 — nonce of the one console launch this relay serves.
        self.attachment = attachment
        # #438 — a relay that serves a headless console automation instead
        # of a browser. It is never handed to a browser client.
        self.headless = headless
        self.session_id = uuid.uuid4().hex[:8]
        self.listen_port = 0
        self._server: asyncio.AbstractServer | None = None
        self._pending_task: asyncio.Task | None = None
        self._attached = False
        self._up_ready = False
        self._up_writer = None
        self._client_writer = None
        self._relay_task: asyncio.Task | None = None
        self._recording = False
        self._cycle = 0
        self._cast_path: Path | None = None
        self._cast_file = None
        self._log_file = None
        self._t0 = 0.0
        self._cycle_started: datetime | None = None
        self._closed = False
        # #429 — console input arbitration for snippet runs.
        self._input_owner: object | None = None
        self._keep_upstream_until_release: asyncio.Future[None] | None = None
        self._output_tap: Callable[[str], None] | None = None
        self._close_watchers: list[Callable[[], None]] = []
        # #429 — recent console output, whether keystrokes followed it, and
        # when it last changed. A snippet run arms only from a quiet tail that
        # ends in a recognized prompt; it never probes the console with a
        # newline, which could submit a half-typed command.
        self._tail = ""
        self._tail_dirty = False
        self._last_output_at: float | None = None
        # #561 — how much output the console has produced, and how much it
        # had when the browser last sent a keystroke: where in the tail the
        # user last typed, whatever output followed.
        self._output_total = 0
        self._input_at_output: int | None = None

    @property
    def ready(self) -> bool:
        """The attached relay still has a connection to the node console."""
        return not self._closed and self._attached and self._up_ready

    @property
    def console_busy(self) -> bool:
        """A snippet run owns this console's input."""
        return self._input_owner is not None

    @property
    def console_tail(self) -> str:
        """Bounded raw console output since this relay attached (#429)."""
        return self._tail

    @property
    def console_input_pending(self) -> bool:
        """Keystrokes reached the console after its last output (#429).

        Cleared by the next output (the device's echo or reply), which then
        shows in ``console_tail`` — as a prompt line with text after it.
        """
        return self._tail_dirty

    @property
    def console_output_age(self) -> float | None:
        """Seconds since the console last produced output; ``None`` if never."""
        return None if self._last_output_at is None else time.monotonic() - self._last_output_at

    @property
    def console_input_position(self) -> int | None:
        """Where in ``console_tail`` the browser last sent keystrokes (#561).

        Everything from this index on was printed after them; ``0`` when
        they predate the tail, ``None`` when the browser never typed. Unlike
        :attr:`console_input_pending`, later output (an asynchronous log
        line, an echo) does not clear it.
        """
        if self._input_at_output is None:
            return None
        return max(len(self._tail) - (self._output_total - self._input_at_output), 0)

    def _observe_output(self, data: str) -> None:
        self._tail = (self._tail + data)[-CONSOLE_TAIL_CHARS:]
        self._tail_dirty = False
        self._last_output_at = time.monotonic()
        self._output_total += len(data)

    @property
    def endpoint_busy(self) -> bool:
        """The physical console behind this relay is driven by a snippet run.

        One endpoint — the node's console at ``host:port`` — may be reached
        through more than one relay (another user's session, a console that
        was reloaded). A run on any of them leases the endpoint for all.
        """
        return self.console_busy or self.service.endpoint_leased(self)

    def acquire_console(self, owner: object, *, keep_upstream_on_viewer_loss: bool = False) -> bool:
        """Give ``owner`` exclusive console input (#429).

        One owner per endpoint, across every relay that reaches it. From
        here on the input pump drops the browser's keystrokes — they are
        neither forwarded nor recorded, so nothing a user types can land
        inside the macro or replay after it. A restore can keep its node
        connection until release if its viewer disconnects.
        """
        if (self._input_owner is not None or not self.ready or self._client_writer is None
                or self.service.endpoint_leased(self)):
            return False
        self._input_owner = owner
        if keep_upstream_on_viewer_loss:
            self._keep_upstream_until_release = asyncio.get_running_loop().create_future()
        return True

    def release_console(self, owner: object) -> None:
        """Return console input to the browser; idempotent for any owner."""
        if self._input_owner is owner:
            self._input_owner = None
            self._output_tap = None
            if self._keep_upstream_until_release is not None:
                self._keep_upstream_until_release.set_result(None)
                self._keep_upstream_until_release = None

    def set_output_tap(self, owner: object, tap: Callable[[str], None] | None) -> None:
        """Receive every chunk read from the node while ``owner`` holds input."""
        if self._input_owner is not owner:
            raise ConsoleUnavailable("Console input is not owned by this caller.")
        self._output_tap = tap

    def record_input(self, owner: object, text: str) -> None:
        """Record ``text`` as the owner's keystrokes (a cast ``"i"`` event)
        without sending it: the redacted copy of a line sent with
        ``record=False`` (#562)."""
        if self._input_owner is owner:
            self._record("i", text)

    async def send_console(self, owner: object, text: str, *, record: bool = True) -> None:
        """Write ``text`` to the node console on the owner's behalf.

        The keystrokes are recorded like a user's, so a whole-session
        recording keeps matching the output it shows. ``record=False`` is for
        a secret (a console password, #561): it reaches the device and
        nothing else — no cast ``"i"`` event, no log line. The drain is
        bounded: a device that stops reading fails the write instead of
        stalling.
        """
        if self._input_owner is not owner or not self.ready or self._up_writer is None:
            raise ConsoleUnavailable("The console session has ended.")
        if record:
            self._record("i", text)
        try:
            self._up_writer.write(text)
            await asyncio.wait_for(self._up_writer.drain(), CONSOLE_SEND_TIMEOUT)
        except TimeoutError as exc:
            raise ConsoleStalled("The console stopped accepting input.") from exc
        except ConnectionError as exc:
            raise ConsoleUnavailable("The console session has ended.") from exc

    def when_closed(self, callback: Callable[[], None]) -> None:
        """Call ``callback`` once the session ends (immediately when it has)."""
        if self._closed:
            callback()
        else:
            self._close_watchers.append(callback)

    async def start(self, listen_host: str = "0.0.0.0") -> None:
        # #544: without force_binary, Telnetlib3 leaves the encoding at
        # US-ASCII unless the client negotiates BINARY. guacd negotiates no
        # CHARSET/BINARY, so the first non-ASCII byte from the guest (e.g. a
        # UTF-8 MOTD box-drawing line) raised UnicodeEncodeError in the relay
        # and dropped the console. The relay is a byte pipe; force UTF-8.
        self._server = await telnetlib3.create_server(
            host=listen_host,
            port=0,
            shell=self._shell,
            term="xterm",
            force_binary=True,
            encoding_errors="replace",
        )
        self.listen_port = self._server.sockets[0].getsockname()[1]
        self._pending_task = asyncio.create_task(self._expire_if_unattached())

    def status(self) -> dict:
        return {
            "console_active": not self._closed,
            "recording": self._recording,
            # #429 — a relay that exists only for snippets never records.
            "recording_enabled": self.recording_allowed,
            "recording_id": (
                f"{self.node_id}--{self._cast_path.name}" if self._recording and self._cast_path else None
            ),
            "started_at": self._cycle_started.isoformat() if self._recording and self._cycle_started else None,
        }

    def start_recording(self) -> dict:
        """Begin a new recording cycle (one file pair per start/stop)."""
        if self._closed:
            raise ValueError("Console session has ended.")
        if not self.recording_allowed:
            raise ValueError("Console recording is disabled.")
        if self._recording:
            return self.status()
        cycle = self._cycle + 1
        started = datetime.now(UTC)
        t0 = time.monotonic()
        node_slug = _slug(self.node_name).strip(".")[:100] or "node"
        base = f"{node_slug}-{started:%Y%m%dT%H%M%SZ}-{self.session_id}-{cycle}"
        directory = lab_recordings_dir(self.lab_file, self.lab_id) / str(self.node_id)
        if directory.resolve() != directory or not self.lab_file.is_file():
            raise ValueError("The lab recording location is unavailable.")
        directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        cast_path = directory / f"{base}.cast"
        log_path = directory / f"{base}.log"
        cast_file = log_file = None
        try:
            cast_file = open(cast_path, "x", encoding="utf-8", opener=_private_file)
            log_file = open(log_path, "x", encoding="utf-8", opener=_private_file)
            cast_file.write(
                json.dumps(
                    {
                        "version": 2,
                        "width": CAST_WIDTH,
                        "height": CAST_HEIGHT,
                        "timestamp": int(started.timestamp()),
                        "title": f"{self.lab_name} / {self.node_name}",
                        "env": {"TERM": "xterm"},
                        "nova": {
                            "node_name": self.node_name,
                            "username": self.username,
                            "console": self.mode,
                            "started_at": started.isoformat(),
                        },
                    }
                ) + "\n"
            )
            cast_file.flush()
            log_file.write(f"# Recording started {started.isoformat()} by {self.username}\n")
            log_file.flush()
        except OSError:
            for handle, path in ((cast_file, cast_path), (log_file, log_path)):
                if handle is not None:
                    with suppress(OSError):
                        handle.close()
                    with suppress(OSError):
                        path.unlink(missing_ok=True)
            raise
        self._cycle = cycle
        self._cast_path = cast_path
        self._cycle_started = started
        self._t0 = t0
        self._cast_file = cast_file
        self._log_file = log_file
        self._recording = True
        _logger.info("recording %s cycle %d started by %s", self.session_id, self._cycle, self.username)
        return self.status()

    def stop_recording(self) -> dict:
        """Stop the current cycle and stamp stop time into both files."""
        if not self._recording:
            return self.status()
        self._recording = False
        stopped = datetime.now(UTC)
        elapsed = time.monotonic() - self._t0
        log_file, cast_file = self._log_file, self._cast_file
        self._log_file = self._cast_file = None
        try:
            if log_file is not None:
                with log_file:
                    log_file.write(f"# Recording stopped {stopped.isoformat()} (duration {elapsed:.1f}s)\n")
        finally:
            if cast_file is not None:
                cast_file.close()
                self._finalize_cast_header(elapsed, stopped)
        _logger.info("recording %s cycle %d stopped (%.1fs)", self.session_id, self._cycle, elapsed)
        return self.status()

    def _finalize_cast_header(self, elapsed: float, stopped: datetime) -> None:
        """Stamp ``duration`` into the cast header once stop is pressed."""
        if self._cast_path is None:
            return
        tmp_path = None
        try:
            with (
                self._cast_path.open("r", encoding="utf-8") as src,
                tempfile.NamedTemporaryFile(
                    mode="w", encoding="utf-8", dir=self._cast_path.parent, delete=False
                ) as dst,
            ):
                tmp_path = Path(dst.name)
                header = json.loads(src.readline())
                header["duration"] = round(elapsed, 3)
                header["nova"]["stopped_at"] = stopped.isoformat()
                dst.write(json.dumps(header, ensure_ascii=False) + "\n")
                shutil.copyfileobj(src, dst)
            tmp_path.replace(self._cast_path)
        except (OSError, ValueError) as exc:
            _logger.warning("could not finalize cast header %s: %s", self._cast_path, exc)
            if tmp_path is not None:
                with suppress(OSError):
                    tmp_path.unlink(missing_ok=True)

    def _finish_recording(self) -> None:
        if self._recording:
            try:
                self.stop_recording()
            except OSError:
                _logger.exception("Could not stop console recording %s cleanly.", self.session_id)

    async def close(self) -> None:
        """Stop any active cycle and close the relay, listener and files."""
        if self._closed:
            return
        self._finish_recording()
        self._closed = True
        self._up_ready = False
        watchers, self._close_watchers = self._close_watchers, []
        current = asyncio.current_task()
        if self._pending_task is not None and self._pending_task is not current:
            self._pending_task.cancel()
        if self._server is not None:
            self._server.close()
        self.service._forget(self)
        # #429 — a snippet run on this console must notice it has ended.
        for watcher in watchers:
            try:
                watcher()
            except Exception:  # noqa: BLE001 — one watcher must not block the others
                _logger.exception("Console close watcher failed.")
        for writer in (self._client_writer, self._up_writer):
            if writer is not None:
                try:
                    writer.close()
                except (OSError, RuntimeError):
                    pass
        task = self._relay_task
        if task is not None and task is not current and not task.done():
            task.cancel()
            try:
                await asyncio.wait_for(asyncio.gather(task, return_exceptions=True), RELAY_CLOSE_TIMEOUT)
            except TimeoutError:
                _logger.warning("Console relay %s took too long to close", self.session_id)

    async def _expire_if_unattached(self) -> None:
        await asyncio.sleep(PENDING_ATTACH_TIMEOUT)
        if not self._attached:
            _logger.warning("recording proxy %s: no console attached, expiring", self.session_id)
            await self.close()

    async def _shell(self, reader, writer) -> None:
        # One relay per proxy: the node console (QEMU telnet chardev) serves a
        # single client, so a second guacd attachment cannot be multiplexed.
        if self._closed:
            writer.close()
            return
        if self._attached:
            writer.write("\r\nConsole session already attached.\r\n")
            writer.close()
            return
        self._attached = True
        self._client_writer = writer
        self._relay_task = asyncio.current_task()
        if self._pending_task is not None:
            self._pending_task.cancel()

        try:
            up_reader, up_writer = await telnetlib3.open_connection(
                host=self.target_host,
                port=self.target_port,
                term="xterm",
                connect_timeout=UPSTREAM_CONNECT_TIMEOUT,
                # #544: same reason as the server below — a guest (e.g. QEMU
                # serial) that speaks no CHARSET/BINARY would otherwise have
                # its UTF-8 mangled to replacement characters on decode.
                force_binary=True,
            )
        except Exception as exc:
            _logger.warning("proxy %s: upstream connect failed: %s", self.session_id, exc)
            writer.write(f"\r\nConsole is not reachable: {exc}\r\n")
            writer.close()
            await self.close()
            return
        # #429 — the single upstream a snippet run reuses while it owns input.
        self._up_writer = up_writer
        self._up_ready = True

        output = asyncio.create_task(self._pump_output(up_reader))
        viewer_input = asyncio.create_task(self._pump_input(reader, up_writer))
        pumps = (output, viewer_input)
        try:
            await asyncio.wait(pumps, return_when=asyncio.FIRST_COMPLETED)
            release = self._keep_upstream_until_release
            if viewer_input.done() and not output.done() and release is not None:
                # The restore still owns the node connection and needs to read back its result.
                self._detach_viewer()
                await asyncio.wait((output, release), return_when=asyncio.FIRST_COMPLETED)
            for task in pumps:
                if not task.done() or task.cancelled():
                    continue
                exc = task.exception()
                if exc is not None:
                    _logger.warning("relay %s: pump failed", self.session_id, exc_info=exc)
        finally:
            for task in pumps:
                if not task.done():
                    task.cancel()
            await asyncio.gather(*pumps, return_exceptions=True)
            self._up_ready = False
            for w in (up_writer, writer):
                try:
                    w.close()
                except Exception:
                    pass
            await self.close()

    def _detach_viewer(self) -> None:
        writer, self._client_writer = self._client_writer, None
        if writer is not None:
            with suppress(OSError, RuntimeError):
                writer.close()
            self._finish_recording()

    async def _pump_output(self, up_reader) -> None:
        while not self._closed:
            data = await up_reader.read(4096)
            if not data:
                # #544: TelnetReaderUnicode.read() returns "" without EOF when
                # a TCP segment ends on an incomplete multi-byte UTF-8 sequence
                # (the leading byte(s) are buffered in its IncrementalDecoder).
                if up_reader.at_eof():
                    return
                continue
            self._observe_output(data)
            self._record("o", data)
            # #429 — the snippet run owning this console observes the stream
            # here; everything the browser sees, it sees too.
            if self._output_tap is not None:
                self._output_tap(data)
            if (down_writer := self._client_writer) is not None:
                try:
                    down_writer.write(data)
                    await down_writer.drain()
                except OSError:
                    if self._keep_upstream_until_release is None:
                        raise
                    self._detach_viewer()

    async def _pump_input(self, down_reader, up_writer) -> None:
        while not self._closed:
            data = await down_reader.read(1024)
            if not data:
                # #544: same split-UTF-8 guard for downstream input.
                if down_reader.at_eof():
                    return
                continue
            # #429 — while a snippet run owns this console, keystrokes from the
            # browser are dropped: not forwarded, not buffered, not recorded.
            # The lease is physical: another relay to the same console drops
            # its input too, so nothing can land inside the macro from there.
            if self._input_owner is not None or self.service.endpoint_leased(self):
                continue
            self._tail_dirty = True
            self._input_at_output = self._output_total
            self._record("i", data)
            up_writer.write(data)
            await up_writer.drain()

    def _record(self, kind: str, data: str) -> None:
        if not self._recording or self._cast_file is None:
            return
        dt = round(time.monotonic() - self._t0, 6)
        self._cast_file.write(json.dumps([dt, kind, data], ensure_ascii=False) + "\n")
        self._cast_file.flush()
        if kind == "o" and self._log_file is not None:
            self._log_file.write(data)
            self._log_file.flush()


class ConsoleRecordingService:
    """Registry of active console proxies; recording toggled per session."""

    def __init__(self) -> None:
        self._sessions: dict[str, RecordingSession] = {}
        self._downloads: dict[object, Path] = {}
        self._by_key: dict[tuple[Path, str, int, str, str], RecordingSession] = {}

    @staticmethod
    def _key(session: RecordingSession) -> tuple[Path, str, int, str, str]:
        return (session.lab_file, session.lab_id, session.node_id, session.mode, session.username)

    @staticmethod
    def relay_required(settings) -> bool:
        """Whether HTML5 telnet consoles go through the relay.

        The relay carries recordings, console snippets and lab assistant
        screen access. It can serve the latter two with recording disabled.
        """
        return bool(
            getattr(settings, "RECORDINGS_ENABLED", True)
            or getattr(settings, "CONSOLE_SNIPPETS_ENABLED", True)
            or (getattr(settings, "LAB_ASSISTANT_ENABLED", False)
                and getattr(settings, "LAB_ASSISTANT_CONSOLE_ENABLED", False))
        )

    async def start_session(
        self,
        *,
        lab_id: str,
        lab_file: Path,
        lab_name: str,
        node_id: int,
        node_name: str,
        target_host: str,
        target_port: int,
        username: str,
        mode: str = "primary",
        listen_host: str = "0.0.0.0",
        attachment: str | None = None,
        headless: bool = False,
    ) -> RecordingSession | None:
        """Start the console relay (recording off until explicitly started).

        ``attachment`` is the nonce the canvas generated for this console
        launch (#429); it lets the eligible-snippets lookup resolve exactly
        this relay among a user's windows. ``headless`` marks a relay that
        serves console automation (#438); browsers never resolve to it.
        """
        settings = get_settings()
        if not self.relay_required(settings):
            return None
        session = RecordingSession(
            self,
            lab_id=lab_id,
            lab_file=lab_file,
            lab_name=lab_name,
            node_id=node_id,
            node_name=node_name,
            target_host=target_host,
            target_port=target_port,
            username=username,
            mode=mode,
            recording_allowed=bool(settings.RECORDINGS_ENABLED),
            attachment=attachment,
            headless=headless,
        )
        # Track the relay while the listener binds so a concurrent lab move
        # can update its storage location before it becomes controllable.
        self._sessions[session.session_id] = session
        try:
            await session.start(listen_host=listen_host)
        except asyncio.CancelledError:
            await session.close()
            raise
        except Exception as exc:
            _logger.warning("console recording proxy failed to start, using direct console: %s", exc)
            await session.close()
            return None
        if not headless:
            self._by_key[self._key(session)] = session
        _logger.info(
            "console proxy %s: %s/%s port %d -> %s:%d",
            session.session_id, lab_name, node_name, session.listen_port, target_host, target_port,
        )
        return session

    def find(self, lab_file: Path, lab_id: str, node_id: int, mode: str, username: str) -> RecordingSession | None:
        """Latest open console session for a user/node, if any."""
        session = self._by_key.get((lab_file, lab_id, node_id, mode, username))
        if session is None or session._closed or (session._attached and session._client_writer is None):
            return None
        return session

    def find_attached(
        self,
        lab_file: Path,
        lab_id: str,
        node_id: int,
        mode: str,
        username: str,
        attachment: str | None = None,
    ) -> RecordingSession | None:
        """The user's *ready* console session for a node (#429).

        With ``attachment`` only the relay launched with that nonce is
        returned, so same-account windows never resolve to each other's
        console. Without it (older clients) the latest session for the
        user/node/mode is used, as the recording controls do. A headless
        relay (#438) is never returned: it belongs to the automation that
        opened it, not to a browser.
        """
        key = (lab_file, lab_id, node_id, mode, username)
        if attachment is not None:
            for session in self._sessions.values():
                if (
                    session.attachment == attachment and self._key(session) == key
                    and session.ready and session._client_writer is not None and not session.headless
                ):
                    return session
            return None
        session = self.find(*key)
        return session if session is not None and session.ready and not session.headless else None

    def endpoint_attached(self, host: str, port: int, *, exclude: RecordingSession | None = None) -> RecordingSession | None:
        """The ready relay already attached to the console at ``host:port``.

        A node console serves one client, so while a browser sits on it no
        other attachment can reach it (#438). ``exclude`` leaves one relay
        (the caller's own) out of the answer.
        """
        return next(
            (
                other
                for other in self._sessions.values()
                if other is not exclude and (other.target_host, other.target_port) == (host, port) and other.ready
            ),
            None,
        )

    def session_by_id(self, session_id: str) -> RecordingSession | None:
        """The relay with exactly this id, or ``None`` when it has ended."""
        session = self._sessions.get(session_id)
        return session if session is not None and not session._closed else None

    def endpoint_leased(self, session: RecordingSession) -> bool:
        """Whether a snippet run drives the same physical console through
        another relay (#429). Consoles nobody is running a snippet on keep
        their normal, unleased behavior."""
        endpoint = (session.target_host, session.target_port)
        return any(
            other is not session and other._input_owner is not None
            and (other.target_host, other.target_port) == endpoint
            for other in self._sessions.values()
        )

    def is_active(self, cast_path: Path) -> bool:
        return any(s._recording and s._cast_path == cast_path for s in self._sessions.values())

    @contextmanager
    def downloading(self, cast_path: Path) -> Iterator[None]:
        token = object()
        self._downloads[token] = cast_path
        try:
            yield
        finally:
            del self._downloads[token]

    def is_downloading(self, cast_path: Path) -> bool:
        return cast_path in self._downloads.values()

    def _relocate_downloads(self, source: Path, target: Path) -> None:
        for token, cast_path in self._downloads.items():
            if cast_path.is_relative_to(source):
                self._downloads[token] = target / cast_path.relative_to(source)

    def relocate_lab(self, source: Path, target: Path) -> None:
        """Update open relays after a lab JSON and its sidecar move."""
        source_sidecar = lab_recordings_sidecar(source)
        target_sidecar = lab_recordings_sidecar(target)
        self._relocate_downloads(source_sidecar, target_sidecar)
        for session in self._sessions.values():
            if session.lab_file == source:
                key = self._key(session)
                was_current = self._by_key.get(key) is session
                if was_current:
                    self._by_key.pop(key)
                session.lab_file = target
                if was_current:
                    self._by_key[self._key(session)] = session
                if session._cast_path is not None:
                    session._cast_path = target_sidecar / session._cast_path.relative_to(source_sidecar)

    def relocate_folder(self, source: Path, target: Path) -> None:
        """Update open relays after a containing folder is renamed."""
        labs = {session.lab_file for session in self._sessions.values() if session.lab_file.is_relative_to(source)}
        for lab_file in labs:
            self.relocate_lab(lab_file, target / lab_file.relative_to(source))
        self._relocate_downloads(source, target)

    def _forget(self, session: RecordingSession) -> None:
        self._sessions.pop(session.session_id, None)
        key = self._key(session)
        if self._by_key.get(key) is session:
            self._by_key.pop(key, None)

    async def close_all(self) -> None:
        for session in list(self._sessions.values()):
            await session.close()


_service: ConsoleRecordingService | None = None


def get_console_recorder() -> ConsoleRecordingService:
    global _service
    if _service is None:
        _service = ConsoleRecordingService()
    return _service
