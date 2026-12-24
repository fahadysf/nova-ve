# Copyright (c) 2026 Fahad Yousuf <fahadysf@gmail.com>
# SPDX-License-Identifier: Apache-2.0

"""Telnet console stand-ins for an IOL router and a VyOS router (#561).

Both echo each typed character like a serial console (nothing while a
password is typed), answer a line on Enter, and record what reached them:
``received`` every character, ``submitted`` every completed line outside a
password prompt and ``secrets`` the lines typed at one. Nothing here reaches
a host or a device.
"""

from __future__ import annotations

import asyncio
import re

import telnetlib3

IOL_SETUP = (
    "\r\n\r\n         --- System Configuration Dialog ---\r\n\r\n"
    "Would you like to enter the initial configuration dialog? [yes/no]: "
)
IOL_BANNER = "\r\n\r\nPress RETURN to get started!\r\n\r\n\r\n"
IOL_VRRP = [
    "Ethernet0/0 - Group 1",
    "  State is Master",
    "  Virtual IP address is 10.0.0.254",
    "  Virtual MAC address is 0000.5e00.0101",
    "  Advertisement interval is 1.000 sec",
    "  Preemption enabled",
    "  Priority is 110",
    "  Master Router is 10.0.0.1 (local), priority is 110",
    "  Master Advertisement interval is 1.000 sec",
    "  Master Down interval is 3.570 sec",
]
IOS_INVALID = "                  ^\r\n% Invalid input detected at '^' marker.\r\n\r\n"
IOS_CONFIG_LOG = "\r\n*Dec  2 10:00:00.000: %SYS-5-CONFIG_I: Configured from console by console\r\n"
IOL_RUNNING = [
    "Building configuration...",
    "",
    "Current configuration : 1043 bytes",
    "!",
    "hostname Router",
    "!",
    "enable secret 9 $9$abcdefghijklmn$opqrstuvwxyz0123456789ABCDEFGH",
    "!",
    "username admin privilege 15 secret 9 $9$ZYXWVUTSRQPONM$lkjihgfedcba9876543210zyxwvu",
    "!",
] + [f"interface Ethernet0/{index}\r\n no ip address\r\n shutdown\r\n!" for index in range(8)] + ["end"]

VYOS_VRRP = [
    "Name    Interface      VRID  State      Priority  Last Transition",
    "------  -----------  ------  -------  ----------  -----------------",
    "LAN     eth1              1  MASTER          200  1h2m3s",
]
VYOS_PING = [
    "PING 10.0.0.2 (10.0.0.2) 56(84) bytes of data.",
    "64 bytes from 10.0.0.2: icmp_seq=1 ttl=64 time=0.512 ms",
    "64 bytes from 10.0.0.2: icmp_seq=2 ttl=64 time=0.498 ms",
    "64 bytes from 10.0.0.2: icmp_seq=3 ttl=64 time=0.503 ms",
    "",
    "--- 10.0.0.2 ping statistics ---",
    "3 packets transmitted, 3 received, 0% packet loss, time 2003ms",
    "rtt min/avg/max/mdev = 0.498/0.504/0.512/0.006 ms",
]


class _Console:
    """A serial console behind a telnet server: per-character echo, line answers."""

    #: Modes in which typed characters are not echoed (password prompts).
    SILENT_MODES: frozenset[str] = frozenset()
    #: The keystroke that stops a running command (a traceroute).
    ABORT_KEY = "\x03"

    def __init__(self) -> None:
        self.server = None
        self.mode = ""
        self.typed = ""
        self.received: list[str] = []
        self.submitted: list[str] = []
        self.secrets: list[str] = []
        self.terminal_length: int | None = None
        self.pause: dict[str, float] = {}       # command -> seconds before it answers (abortable)
        self.release = asyncio.Event()          # lets a test end a paused answer early
        self.running: asyncio.Task | None = None  # a command that runs until aborted
        self.empty = {"show ip bgp summary"}      # commands that print nothing at all
        self.extra: dict[str, list[str]] = {}    # command -> the lines it prints
        self.aborts = 0
        self.bytewise = False                   # one byte per write, as a real serial console sends (#610)
        self._send = None                       # send unprompted output to the connected client
        self._writer = None

    @property
    def port(self) -> int:
        return self.server.sockets[0].getsockname()[1]

    async def start(self) -> int:
        self.server = await telnetlib3.create_server(host="127.0.0.1", port=0, shell=self.shell, term="xterm")
        return self.port

    async def close(self) -> None:
        self.release.set()
        if self.running is not None:
            self.running.cancel()
        self.server.close()

    async def shell(self, reader, writer) -> None:
        async def send(text: str) -> None:
            for chunk in (text if self.bytewise else [text]):
                writer.write(chunk)
                await writer.drain()

        self._send = send
        self._writer = writer
        try:
            await self.on_connect(send)
            while True:
                data = await reader.read(256)
                if not data:
                    return
                for char in data:
                    self.received.append(char)
                    if self.ignoring():
                        continue
                    if self.running is not None and not self.running.done():
                        # A running command reads nothing but its abort key.
                        if char == self.ABORT_KEY:
                            self.running.cancel()
                            self.aborts += 1
                            await send("\r\n" + self.prompt())
                        continue
                    if char in "\r\n":
                        if char == "\n" and not self.typed and self.received[-2:-1] == ["\r"]:
                            continue  # the LF of a CRLF
                        line, self.typed = self.typed, ""
                        silent = self.mode in self.SILENT_MODES
                        (self.secrets if silent else self.submitted).append(line)
                        await send(self.newline())
                        if not silent and line in self.pause:
                            # A slow command runs on its own, so its abort key is read meanwhile.
                            self.running = asyncio.create_task(self.answer(line, send))
                            continue
                        await self.answer(line, send)
                    elif char == "\x03":
                        self.typed = ""
                        await self.interrupt(send)
                    elif char == self.ABORT_KEY:
                        await self.abort(send)
                    elif char == "\x12":
                        await self.redisplay(send)
                    elif char >= " " and await self.key(char, send):
                        continue
                    elif char >= " ":
                        if self.mode not in self.SILENT_MODES:
                            await self.echo(char, send)
                        self.typed += char
        except (ConnectionError, BrokenPipeError):
            pass
        finally:
            writer.close()

    def disconnect(self) -> None:
        """Close the device side of its current console connection."""
        self._writer.close()

    async def log(self, text: str) -> None:
        """Print an asynchronous line (a syslog message) as the device would."""
        await self._send("\r\n" + text + "\r\n")

    async def emit(self, send, lines: list[str]) -> bool:
        """Print ``lines``, paging at the terminal length; ``False`` when it stopped at --More--."""
        length = self.terminal_length
        for index, line in enumerate(lines):
            if length and index >= length:
                await send(" --More-- ")
                return False
            await send(line + "\r\n")
        return True

    def trace(self, send) -> None:
        """Start a traceroute that prints a hop every 0.1 s until aborted."""

        async def hops() -> None:
            await send("Tracing the route to 10.9.9.9\r\n\r\n  1 10.0.0.1 1 msec 1 msec 1 msec\r\n")
            hop = 2
            while True:
                await asyncio.sleep(0.1)
                await send(f" {hop:2d}  *  *  *\r\n")
                hop += 1

        self.running = asyncio.create_task(hops())

    async def paused(self, command: str) -> None:
        seconds = self.pause.get(command)
        if seconds:
            try:
                await asyncio.wait_for(self.release.wait(), seconds)
            except TimeoutError:
                pass

    async def on_connect(self, send) -> None:  # pragma: no cover - overridden
        raise NotImplementedError

    def ignoring(self) -> bool:
        """Whether nothing reads the console's input right now (it is dropped)."""
        return False

    def newline(self) -> str:
        """What the console prints when Enter submits a line."""
        return "\r\n"

    async def key(self, char, send) -> bool:
        """A key a single-key question takes on its own; ``True`` when used."""
        return False

    async def echo(self, char, send) -> None:
        """Echo one typed character (``typed`` holds the line before it)."""
        await send(char)

    async def abort(self, send) -> None:
        """The abort key with no command running: nothing happens."""

    async def redisplay(self, send) -> None:
        """Ctrl-R: redraw the current line, as IOS does (nothing else changes)."""
        await send("\r\n" + self.prompt() + self.typed)

    async def interrupt(self, send) -> None:  # pragma: no cover - overridden
        raise NotImplementedError

    async def answer(self, line: str, send) -> None:  # pragma: no cover - overridden
        raise NotImplementedError


class FakeIol(_Console):
    """An IOL router that has just booted with no startup configuration.

    It shows the setup dialog on attach (``setup``), then the post-boot banner,
    user EXEC (``Router>``), ``enable`` (with an enable-secret prompt when
    ``enable_secret`` is set) and privileged EXEC (``Router#``). ``show vrrp``
    and ``show running-config`` answer; output pages at the terminal length
    (24 by default) until ``terminal length 0``. ``configure terminal`` enters
    configuration mode (``Router(config)#``) until ``end``; ``telnet <host>``
    opens a session to another device that asks for a password (or, with
    ``remote_login``, a user name first). The password ``r2`` signs in there
    (``R2>``), where ``enable`` asks for a password that is never right.

    Configuration mode (#562): ``interface <x>`` enters ``Router(config-if)#``,
    ``exit`` leaves a sub-mode (and configuration mode from the top), ``end``
    returns to ``Router#``; a line starting with ``bad`` is invalid input and
    every other line is accepted into ``config_lines``. ``ip dhcp pool <x>``
    enters ``Router(dhcp-config)#``, ``odd-mode`` a sub-mode whose prompt
    ``Router(odd/mode)#`` no profile pattern knows. ``no username <x>`` asks
    ``[confirm]``: RETURN or ``y`` applies it, ``n`` or the abort key cancels
    it. ``crypto key generate rsa modulus <n>`` prints ``% Generating``
    information; once keys exist (``rsa_keys``) it asks ``[yes/no]`` first.
    ``config_log`` prints
    the ``%SYS-5-CONFIG_I`` message after the prompt on ``end``, without
    reprinting the prompt, as IOS without ``logging synchronous`` does.
    ``write memory`` saves ``config_lines`` into ``saved``.

    ``console_login`` (#610) is the user name and password of a console line
    with ``login local``: the console waits at ``Username:`` printed before the
    attachment, ^C and Ctrl-R draw nothing there, RETURN asks again, and the
    password signs in to ``Router#``. ``password_delay`` is how long AAA takes
    to ask for a password (the sign-in's or ``enable``'s), ``reject_delay`` how
    long it waits before ``% Login invalid``.
    """

    SILENT_MODES = frozenset({"enable_password", "remote_password", "remote_enable", "console_password"})
    ABORT_KEY = "\x1e"  # Ctrl-Shift-6

    def __init__(self, *, setup: bool = True, enable_secret: str | None = None, mode: str = "exec",
                 remote_login: bool = False, silent_interrupt: bool = False, config_log: bool = False,
                 console_login: tuple[str, str] | None = None, password_delay: float = 0.0,
                 reject_delay: float = 0.0, enable_reprompt: bool = False) -> None:
        super().__init__()
        # A wrong enable secret asks again (``Password:``), as IOS does up to three times.
        self.enable_reprompt = enable_reprompt
        self.console_login = console_login
        self.login_name = ""
        self.password_delay = password_delay
        self.reject_delay = reject_delay
        self.config_log = config_log
        self.config_lines: list[str] = []
        self.confirming = ""
        self.hostname = "Router"
        self.rsa_keys = 0
        self.users_rows = 1  # vty sessions `show users` lists besides the current one
        self.users_line = "con"  # `show users`: the current session's line (`vty` inside a nested session)
        self.saved: list[str] | None = None
        # A real IOL prints nothing for ^C at an idle prompt.
        self.silent_interrupt = silent_interrupt
        self.setup = setup
        self.enable_secret = enable_secret
        self.mode = "setup" if setup else ("console_user" if console_login else mode)
        self.remote_login = remote_login
        self.terminal_length = 24

    def prompt(self) -> str:
        return {
            "exec": "Router>", "privileged": "Router#", "enable_password": "Password: ", "config": "Router(config)#",
            "config-if": "Router(config-if)#", "dhcp-config": "Router(dhcp-config)#",
            "odd": "Router(odd/mode)#", "tcl": "Router(tcl)#", "confirm": "This removes all username related configuration. [confirm]",
            "yesno": "% Do you really want to replace them? [yes/no]: ",
            "remote_user": "Username: ", "remote_password": "Password: ", "remote_exec": "R2>",
            "remote_enable": "Password: ", "console_user": "Username: ", "console_password": "Password: ",
        }.get(self.mode, "").replace("Router", self.hostname)

    async def on_connect(self, send) -> None:
        if self.mode == "setup":
            await send(IOL_SETUP)

    async def interrupt(self, send) -> None:
        if self.mode == "setup":
            await send("\r\n" + IOL_SETUP.lstrip("\r\n"))
        elif self.mode in ("banner", "console_user", "console_password"):
            return
        elif self.mode == "enable_password":
            self.mode = "exec"
            await send("\r\n" + self.prompt())
        elif self.silent_interrupt and self.mode in ("exec", "privileged"):
            return
        else:
            await send("^C\r\n" + self.prompt())

    async def _leave_pager(self, send) -> None:
        """Any key at ``--More--`` ends the listing at the privileged prompt."""
        self.mode = "privileged"
        await send("\r\n" + self.prompt())

    async def key(self, char, send) -> bool:
        if self.mode == "pager":
            await self._leave_pager(send)
            return True
        if self.mode != "confirm":
            return False
        self.mode = "config"
        if char in "yY":
            self.config_lines.append(self.confirming)
        await send(char + "\r\n" + self.prompt())
        return True

    async def abort(self, send) -> None:
        if self.mode == "pager":
            await self._leave_pager(send)
            return
        if self.mode == "confirm":
            self.mode = "config"
            await send("\r\n" + self.prompt())

    async def redisplay(self, send) -> None:
        # An ended session (the banner state) has no line to redraw: IOS stays silent.
        if self.mode in ("banner", "console_user", "console_password"):
            return
        if self.mode == "pager":
            await self._leave_pager(send)
            return
        await super().redisplay(send)

    async def answer(self, line: str, send) -> None:
        mode = self.mode
        if mode == "setup":
            if line == "no":
                self.mode = "banner"
                await send(IOL_BANNER)
            else:
                await send("% Please answer 'yes' or 'no'.\r\n" + IOL_SETUP.lstrip("\r\n"))
            return
        if mode == "banner":
            self.mode = "exec"
            await send(self.prompt())
            return
        if mode == "console_user":
            if line:
                self.login_name = line
                await asyncio.sleep(self.password_delay)
                self.mode = "console_password"
            await send(self.prompt())
            return
        if mode == "console_password":
            if (self.login_name, line) == self.console_login:
                self.mode = "privileged"
            else:
                await asyncio.sleep(self.reject_delay)
                self.mode = "console_user"
                await send("% Login invalid\r\n\r\n")
            await send(self.prompt())
            return
        if mode == "enable_password":
            if line != self.enable_secret and self.enable_reprompt:
                await send(self.prompt())
                return
            self.mode = "privileged" if line == self.enable_secret else "exec"
            if self.mode == "exec":
                await send("% Access denied\r\n\r\n")
            await send(self.prompt())
            return
        if mode in ("remote_user", "remote_password"):
            self.mode = "remote_exec" if mode == "remote_password" and line == "r2" else "remote_password"
            if mode == "remote_password" and self.mode != "remote_exec":
                await send("% Login invalid\r\n\r\n")
            await send(self.prompt())
            return
        if mode in ("remote_exec", "remote_enable"):
            if mode == "remote_exec" and line == "enable":
                self.mode = "remote_enable"
            elif mode == "remote_enable":
                self.mode = "remote_exec"
                await send("% Access denied\r\n\r\n")
            await send(self.prompt())
            return
        if mode in ("confirm", "yesno"):
            self.mode = "config"
            if line in ("", "y", "yes"):
                self.config_lines.append(self.confirming)
                if mode == "yesno":
                    self.rsa_keys += 1
            await send(self.prompt())
            return
        if mode in ("config", "config-if", "dhcp-config", "odd", "tcl"):
            await self.paused(line)
            if line == "end":
                self.mode = "privileged"
            elif line == "exit":
                self.mode = "privileged" if mode == "config" else "config"
            elif line.startswith("bad"):
                await send(IOS_INVALID)
            elif line.startswith("no username "):
                self.confirming = line
                self.mode = "confirm"
            elif line:
                self.config_lines.append(line)
                if re.fullmatch(r"ho[a-z]* \S+", line):
                    self.hostname = line.split()[1]
                if line.startswith("interface "):
                    self.mode = "config-if"
                elif line.startswith("ip dhcp pool "):
                    self.mode = "dhcp-config"
                elif line == "odd-mode":
                    self.mode = "odd"
                elif line == "tcl-mode":
                    self.mode = "tcl"
                elif line.startswith("crypto key generate rsa"):
                    if self.rsa_keys:
                        self.config_lines.pop()
                        self.confirming = line
                        self.mode = "yesno"
                        await send("% You already have RSA keys defined named Router.lab.\r\n")
                    else:
                        self.rsa_keys += 1
                        await send("% Generating 2048 bit RSA keys, keys will be non-exportable...\r\n"
                                   "[OK] (elapsed time was 1 seconds)\r\n")
            await send(self.prompt())
            if self.mode == "privileged" and self.config_log:
                await asyncio.sleep(0.05)
                await send(IOS_CONFIG_LOG)
            return
        await self.paused(line)
        if line == "" or line in self.empty:
            pass
        elif line == "enable":
            if self.enable_secret:
                await asyncio.sleep(self.password_delay)
                self.mode = "enable_password"
            else:
                self.mode = "privileged"
        elif line.startswith("terminal length "):
            self.terminal_length = int(line.rsplit(" ", 1)[1])
        elif line in self.extra:
            await self.emit(send, self.extra[line])
        elif line == "configure terminal" and mode == "privileged":
            self.mode = "config"
            await send("Enter configuration commands, one per line.  End with CNTL/Z.\r\n")
        elif line in ("show users", "show users | include ^\\*") and mode == "privileged":
            current = "*  0 con 0" if self.users_line == "con" else "*  2 vty 0     admin"
            rows = [
                "    Line       User       Host(s)              Idle       Location",
                f"{current:<25}  idle                 00:00:00",
                *(f"  {3 + n:>2} vty {1 + n:<3}  ops        idle                 00:01:00 10.0.0.9"
                  for n in range(self.users_rows)),
                "",
                "  Interface    User               Mode         Idle     Peer Address",
            ]
            if line != "show users":
                rows = [row for row in rows if row.startswith("*")]  # `| include ^\*`
            if not await self.emit(send, rows):
                self.mode = "pager"
                return
        elif line == "write memory" and mode == "privileged":
            self.saved = list(self.config_lines)
            await send("Building configuration...\r\n[OK]\r\n")
        elif line.startswith("telnet "):
            await send(f"Trying {line.split()[1]} ... Open\r\n\r\nUser Access Verification\r\n\r\n")
            self.mode = "remote_user" if self.remote_login else "remote_password"
        elif line == "show vrrp":
            await self.emit(send, IOL_VRRP)
        elif line == "show running-config" and mode == "privileged":
            await self.emit(send, "\r\n".join(IOL_RUNNING).split("\r\n"))
        elif line == "show tech-support":
            await self.emit(send, ["------------------ show version ------------------", "Cisco IOS Software"])
        elif line.startswith("traceroute "):
            self.trace(send)
            return
        else:
            await send("                  ^\r\n% Invalid input detected at '^' marker.\r\n\r\n")
        await send(self.prompt())


class FakeVyos(_Console):
    """A VyOS router's serial console.

    ``<host> login:`` (printed on attach when ``banner``; otherwise RETURN or
    ``^C`` brings it up), ``Password:`` without echo, then the operational
    prompt ``vyos@R1:~$``. ``set terminal length``, ``show vrrp`` and
    ``ping <host> count <n>`` answer.

    ``agetty`` (#610) is the live VyOS serial console: a sign-in prompt
    printed before the attachment shows nothing, ^C draws nothing, RETURN on
    an empty user name redraws ``\\r\\r\\n<host> login: ``, and every byte goes
    out on its own. ``logout_screen`` prints what the console showed after
    the last sign-out on attach. ``password_delay`` is how long ``login``
    takes to ask for the password and ``reject_delay`` how long PAM waits
    before ``Login incorrect``.

    After a rejected password the sign-in prompt is login(1)'s, not agetty's
    (#618); ``after_failure`` starts there, showing nothing on attach. ^C at
    login(1)'s prompt is echoed as ``^C`` at once and ends ``login``; agetty
    redraws its banner and ``<host> login:`` ``redraw_delay`` seconds later
    (``None``: never). Until then nothing reads the console, and agetty
    flushes the input when it starts, so keys typed meanwhile are lost.

    Configuration mode (#562): ``configure`` shows ``[edit]`` and
    ``vyos@R1#``. ``set``/``delete``/``comment`` lines collect in ``pending``
    (a ``set bad…`` or ``delete bad…`` line fails as VyOS reports it);
    ``commit`` moves them to ``committed`` (or fails with ``commit_fails``);
    ``exit discard`` drops them; ``exit`` refuses while changes are pending;
    ``save`` copies ``committed`` to ``saved`` (or fails with ``save_fails``).
    """

    SILENT_MODES = frozenset({"password"})

    def __init__(self, *, banner: bool = True, username: str = "vyos", password: str = "vyos",
                 host: str = "R1", escapes: bool = False, agetty: bool = False, logout_screen: bool = False,
                 password_delay: float = 0.0, reject_delay: float = 0.0, after_failure: bool = False,
                 redraw_delay: float | None = 0.7) -> None:
        super().__init__()
        self.agetty = agetty
        self.login1 = agetty and after_failure  # the sign-in prompt is login(1)'s, not agetty's
        self.redraw_delay = redraw_delay
        self.restarting = False  # login(1) ended and agetty has not started yet
        self._redraw: asyncio.TimerHandle | None = None
        self._redraw_task: asyncio.Task | None = None
        self.bytewise = agetty
        self.logout_screen = logout_screen
        self.password_delay = password_delay
        self.reject_delay = reject_delay
        self.host = host
        # As a real VyOS 2026.11 console: bracketed-paste switches around each
        # prompt (ESC[?2004h, ESC[?2004l on Enter) and ESC[m / ESC[K in output.
        self.escapes = escapes
        self.banner = banner
        self.username = username
        self.password = password
        self.mode = "login"
        self.login_name = ""
        self.terminal_length = 24
        self.pending: list[str] = []
        self.committed: list[str] = []
        self.saved: list[str] | None = None
        self.commit_fails = False
        self.save_fails = False
        self.tty = "/dev/ttyS0"  # `tty`: a pseudo-terminal inside an SSH session

    def prompt(self) -> str:
        text = {
            # agetty's sign-in prompt names the host, as on a real VyOS.
            "login": f"{self.host} login: ", "password": "Password: ", "op": f"vyos@{self.host}:~$ ",
            "config": f"vyos@{self.host}# ",
        }[self.mode]
        return "\x1b[?2004h" + text if self.escapes and self.mode in ("op", "config") else text

    def newline(self) -> str:
        if self.agetty and self.mode == "login" and not self.login1:
            return "\r\r\n"  # agetty's new line, with the terminal's CR before its LF
        return "\x1b[?2004l\r\n" if self.escapes and self.mode in ("op", "config") else "\r\n"

    def _end(self) -> str:
        """The end of an output line: erase-to-end and attribute reset on a real console."""
        return "\x1b[K\x1b[m\r\n" if self.escapes else "\r\n"

    async def on_connect(self, send) -> None:
        if self.logout_screen:
            await send(f"\rlogout\r\n\r\r\nWelcome to VyOS - {self.host} ttyS0\r\n\r\n" + self.prompt())
        elif self.banner:
            await send(f"\r\nWelcome to VyOS - {self.host} ttyS0\r\n\r\n" + self.prompt())

    def ignoring(self) -> bool:
        return self.restarting

    async def interrupt(self, send) -> None:
        if self.agetty and self.mode == "login" and self.login1:
            self.login1, self.restarting = False, True
            await send("^C")
            if self.redraw_delay is not None:
                self._redraw = asyncio.get_running_loop().call_later(self.redraw_delay, self._restart, send)
            return
        if self.agetty and self.mode == "login":
            return
        if self.mode == "password":
            self.mode = "login"
        await send("\r\n" + self.prompt())

    def _restart(self, send) -> None:
        self._redraw_task = asyncio.ensure_future(self._agetty(send))

    async def close(self) -> None:
        for pending in (self._redraw, self._redraw_task):
            if pending is not None:
                pending.cancel()
        await super().close()

    async def _agetty(self, send) -> None:
        """agetty starts again after login(1) ended: banner and sign-in prompt."""
        self.restarting = False
        await send(f"\r\r\nWelcome to VyOS - {self.host} ttyS0\r\n\r\n" + self.prompt())

    async def answer(self, line: str, send) -> None:
        if self.mode == "login":
            if line:
                self.login_name = line
                await asyncio.sleep(self.password_delay)
                self.mode = "password"
            await send(self.prompt())
            return
        if self.mode == "password":
            if (self.login_name, line) == (self.username, self.password):
                self.mode = "op"
                await send("Welcome to VyOS!\r\n\r\n" + self.prompt())
            else:
                await asyncio.sleep(self.reject_delay)
                self.mode = "login"
                self.login1 = self.agetty
                await send("\r\nLogin incorrect\r\n" + self.prompt())
            return
        await self.paused(line)
        if self.mode == "config":
            await self.configure(line, send)
            return
        if line == "" or line in self.empty:
            pass
        elif line == "configure":
            self.mode = "config"
            await send("[edit]" + self._end())
        elif line == "tty":
            await send(self.tty + self._end())
        elif line.startswith("set terminal length "):
            self.terminal_length = int(line.rsplit(" ", 1)[1])
        elif line == "show vrrp":
            await self.emit(send, VYOS_VRRP)
        elif line.startswith("ping ") and " count " in line:
            await self.emit(send, VYOS_PING)
        elif line.startswith("traceroute "):
            self.trace(send)
            return
        else:
            await send(f"\r\n  Invalid command: [{line.split(' ', 1)[0]}]\r\n\r\n")
        await send(self.prompt())

    async def configure(self, line: str, send) -> None:
        """One line typed in configuration mode."""
        word = line.split(" ", 1)[0]
        if line == "":
            pass
        elif word in ("set", "delete", "comment") and line.split(" ")[1:2] == ["bad"]:
            if word == "delete":
                await send("\r\n  Nothing to delete (the specified node does not exist)\r\n  Delete failed\r\n\r\n")
            else:
                await send(f"\r\n  Configuration path: [{line.split(' ', 1)[1]}] is not valid\r\n"
                           f"  {word.capitalize()} failed\r\n\r\n")
        elif word in ("set", "delete", "comment"):
            self.pending.append(line)
        elif line == "commit":
            if self.commit_fails:
                await send("\r\n[ interfaces ethernet eth1 ]\r\nVyOS had an issue completing a command.\r\n\r\n"
                           "[[interfaces ethernet eth1]] failed\r\nCommit failed\r\n")
            elif not self.pending:
                await send("No configuration changes to commit\r\n")
            else:
                self.committed += self.pending
                self.pending = []
        elif line == "save":
            if self.save_fails:
                await send("Cannot open /config/config.boot\r\nSave failed\r\n")
            else:
                self.saved = list(self.committed)
                await send("Saving configuration to '/config/config.boot'...\r\nDone\r\n")
        elif line == "exit discard":
            self.pending = []
            self.mode = "op"
            await send("exit\r\n" + self.prompt())
            return
        elif line == "exit":
            if self.pending:
                await send("Cannot exit: configuration modified.\r\nUse 'exit discard' to discard the changes and exit.\r\n")
            else:
                self.mode = "op"
                await send("exit\r\n" + self.prompt())
                return
        else:
            await send(f"\r\n  Invalid command: [{word}]\r\n\r\n")
        await send("[edit]" + self._end() + self.prompt())


IOS_COPIED = "1011 bytes copied in 0.004 secs (252750 bytes/sec)\r\n"
IOS_REPLACED = "Total number of passes: 1\r\nRollback Done\r\n\r\n"
#: What a live IOL 15.7 printed after ``configure replace … force`` (#601): asynchronous lines that reached the
#: console only during the next export, after its ``end`` line and the prompt.
IOS_REPLACE_LOGS = (
    "*Dec  3 04:04:43.049: Rollback:Acquired Configuration lock.",
    "*Dec  3 04:04:43.346: %OSPF-5-ADJCHG: Process 1, Nbr 10.0.12.2 on Ethernet0/0 from FULL to DOWN, "
    "Neighbor Down: Interface down or detached",
)


PANOS_COLUMNS = 80
PANOS_INFO = ["hostname: r1", "ip-address: 192.0.2.10", "model: PA-VM", "sw-version: 11.2.5"]
PANOS_PING = ["1 packets transmitted, 1 received, 0% packet loss, time 0ms"]


class FakePanos(_Console):
    """A PAN-OS VM's serial console (#790).

    ``<host> login:``, ``Password:`` without echo, ``Last login: ...`` and the
    operational prompt ``admin@<host>>``. Until ``set cli scripting-mode on`` it
    is in its default mode: a typed line wraps at the screen edge (space, CR,
    inside a word too) and output is framed by the pager's sequences. ``^C`` at
    an idle prompt draws nothing. ``configure`` enters ``admin@<host>#`` until
    ``exit``.
    """

    SILENT_MODES = frozenset({"password"})

    def __init__(self, *, username: str = "admin", password: str = "Pw-1", host: str = "r1") -> None:
        super().__init__()
        self.username = username
        self.password = password
        self.host = host
        self.mode = "login"
        self.login_name = ""
        self.scripting = False

    def prompt(self) -> str:
        return {
            "login": f"{self.host} login: ", "password": "Password: ",
            "op": f"admin@{self.host}> ", "config": f"admin@{self.host}# ",
        }[self.mode]

    async def on_connect(self, send) -> None:
        await send("\r\n\r\n" + self.prompt())

    async def interrupt(self, send) -> None:
        pass

    async def echo(self, char, send) -> None:
        await send(char)
        if not self.scripting and (len(self.prompt()) + len(self.typed) + 1) % PANOS_COLUMNS == 0:
            await send(" \r")

    async def output(self, send, lines: list[str]) -> None:
        text = "".join(line + "\r\n" for line in lines)
        if self.scripting:
            await send(text + "\r\n")
        else:
            await send("\x1b[?1h\x1b=\r\r\n" + text + "\r\x1b[K\x1b[?1l\x1b>\r\n")

    async def answer(self, line: str, send) -> None:
        if self.mode == "login":
            if line:
                self.login_name, self.mode = line, "password"
            await send(self.prompt())
            return
        if self.mode == "password":
            if (self.login_name, line) == (self.username, self.password):
                self.mode = "op"
                await send("Last login: Thu Jan  1 00:00:00 on ttyS0\r\n\r\n\r\n" + self.prompt())
            else:
                self.mode = "login"
                await send("\r\nLogin incorrect\r\n" + self.prompt())
            return
        if line in ("set cli scripting-mode on", "set cli scripting-mode off"):
            self.scripting = line.endswith(" on")
        elif line == "configure" and self.mode == "op":
            self.mode = "config"
            await send("Entering configuration mode\r\n[edit]                    \r\n")
        elif line == "exit" and self.mode == "config":
            self.mode = "op"
            await send("Exiting configuration mode\r\n")
        elif line == "show system info":
            await self.output(send, PANOS_INFO)
        elif line.startswith("ping count "):
            await self.output(send, PANOS_PING)
        elif line:
            await send("\r\n\r\nInvalid syntax.\r\n")
        await send(self.prompt())


class CheckpointIol(FakeIol):
    """An IOL router whose ``unix:`` file system holds configuration checkpoints (#563).

    ``show running-config`` prints the host name and ``config_lines`` (with
    the header lines IOS adds and an ``enable secret``). ``copy
    running-config unix:<f>`` asks ``Destination filename [<f>]?``. As on a
    live IOL 15.7: Enter writes ``<f>``, and any text typed there becomes the
    file name instead (``n`` writes a file named ``n``); ``^C`` and the abort
    key are ignored. ``copy_fails`` answers ``%Error opening``. A file that
    exists asks ``Do you want to over write? [confirm]``: ``n`` declines
    (``%Error: copy aborted``), Enter or ``y`` overwrites (counted in
    ``overwrites``), ``^C`` and the abort key are ignored.
    ``configure replace unix:<f> force`` puts the file's host name and lines
    back and prints ``Rollback Done``; a missing file prints ``Error: Could
    not open file unix:<f> for reading``; ``replace_aborts`` prints
    ``Rollback aborted after 5 passes``. Files stay, as on a real device.
    As on the live device (#601), the next ``show running-config`` after a
    replace ends with a blank line and the prompt, then
    :data:`IOS_REPLACE_LOGS` (``replace_logs``) and no new prompt until the
    redisplay key.
    """

    def __init__(self, **kwargs) -> None:
        kwargs.setdefault("setup", False)
        kwargs.setdefault("mode", "privileged")
        super().__init__(**kwargs)
        self.files: dict[str, tuple[str, list[str]]] = {}
        self.target = ""
        self.copy_fails = False
        self.replace_aborts = False
        self.replace_waits_for_redraw = False
        self.overwrites = 0
        self.replace_logs: tuple[str, ...] = IOS_REPLACE_LOGS
        self._pending_logs: tuple[str, ...] = ()
        self.secret_line = "enable secret 9 $9$abcdefghijklmn$opqrstuvwxyz0123456789ABCDEFGH"

    def running_config(self) -> list[str]:
        return [
            "Building configuration...", "", f"Current configuration : {100 + 10 * len(self.config_lines)} bytes", "!",
            "! Last configuration change at 10:00:00 UTC Wed Dec 2 2026", "!", f"hostname {self.hostname}", "!",
            self.secret_line, "!", *self.config_lines, "!", "end",
        ]

    def prompt(self) -> str:
        if self.mode == "copy_dest":
            return f"Destination filename [{self.target}]? "
        if self.mode == "overwrite":
            return "Do you want to over write? [confirm]"
        return super().prompt()

    async def key(self, char, send) -> bool:
        if self.mode != "overwrite":
            return await super().key(char, send)
        self.mode = "privileged"
        if char in "yY":
            self.overwrites += 1
            self.files[self.target] = (self.hostname, list(self.config_lines))
            await send(char + "\r\n" + IOS_COPIED + self.prompt())
        else:
            await send(char + "\r\n%Error: copy aborted\r\n" + self.prompt())
        return True

    async def abort(self, send) -> None:
        if self.mode in ("copy_dest", "overwrite"):
            return  # ignored at both questions
        await super().abort(send)

    async def interrupt(self, send) -> None:
        if self.mode in ("copy_dest", "overwrite"):
            return  # ^C is ignored at both questions
        await super().interrupt(send)

    async def answer(self, line: str, send) -> None:
        if self.mode == "copy_dest":
            # Text typed at the question is the file name.
            self.target = line or self.target
            if self.copy_fails:
                self.mode = "privileged"
                await send(f"%Error opening unix:{self.target} (Permission denied)\r\n" + self.prompt())
            elif self.target in self.files:
                self.mode = "overwrite"
                await send("%Warning:There is a file already existing with this name\r\n" + self.prompt())
            else:
                self.mode = "privileged"
                self.files[self.target] = (self.hostname, list(self.config_lines))
                await send(IOS_COPIED + self.prompt())
            return
        if self.mode == "overwrite":
            # Enter confirms the overwrite.
            self.mode = "privileged"
            self.overwrites += 1
            self.files[self.target] = (self.hostname, list(self.config_lines))
            await send(IOS_COPIED + self.prompt())
            return
        if self.mode == "privileged":
            copy = re.fullmatch(r"copy running-config unix:(\S+)", line)
            replace = re.fullmatch(r"configure replace unix:(\S+) force", line)
            if line == "show running-config":
                await self.paused(line)
                await self.emit(send, self.running_config())
                logs, self._pending_logs = self._pending_logs, ()
                if logs:
                    # IOS without `logging synchronous`: the blank line and prompt, each log line on a line of
                    # its own, and no prompt after them.
                    await send("\r\n" + self.prompt() + "".join(f"\r\n{log}" for log in logs) + "\r\n")
                    return
                await send(self.prompt())
                return
            if copy:
                self.target, self.mode = copy.group(1), "copy_dest"
                await send(self.prompt())
                return
            if replace:
                await self.paused(line)
                name = replace.group(1)
                if name not in self.files:
                    await send(f"Error: Could not open file unix:{name} for reading\r\n" + self.prompt())
                    return
                if self.replace_aborts:
                    await send("Rollback aborted after 5 passes\r\n" + self.prompt())
                    return
                self.hostname, lines = self.files[name]
                self.config_lines = list(lines)
                self._pending_logs = self.replace_logs
                prompt = "" if self.replace_waits_for_redraw else self.prompt()
                await send(IOS_REPLACED + prompt)
                return
        await super().answer(line, send)


class CheckpointVyos(FakeVyos):
    """A VyOS router that saves configuration checkpoints under ``/config`` (#563).

    ``save /config/<f>`` (configuration mode) writes the committed lines,
    readable by root only (``0600``); ``sudo -n chmod 0640 /config/<f>``
    makes it readable (``sudo_fails``: sudo asks for a password).
    ``load /config/<f>`` fails with a PermissionError while the file is
    ``0600`` and prints ``No such file /config/<f>`` when it is missing (as
    on a live VyOS); otherwise
    the loaded lines wait for ``commit`` (``No configuration changes to
    commit`` when they equal the committed ones). ``show configuration
    commands`` prints the host name, the committed lines and an encrypted
    password; a committed ``set system host-name X`` renames the host.
    """

    def __init__(self, **kwargs) -> None:
        kwargs.setdefault("banner", False)
        super().__init__(**kwargs)
        self.mode = "op"
        self.files: dict[str, dict] = {}
        self.loaded: list[str] | None = None
        self.sudo_fails = False
        self.secret_line = "set system login user vyos authentication encrypted-password '$6$rounds=656000$abcdefgh'"

    def commands(self) -> list[str]:
        return [f"set system host-name '{self.host}'", *self.committed, self.secret_line]

    def _rename(self) -> None:
        """A committed host-name line renames the host (and is shown as the host name from then on)."""
        for line in list(self.committed):
            match = re.fullmatch(r"set system host-name '?([^' ]+)'?", line)
            if match:
                self.host = match.group(1)
                self.committed.remove(line)

    async def answer(self, line: str, send) -> None:
        if self.mode == "op":
            chmod = re.fullmatch(r"sudo -n chmod 0640 /config/(\S+)", line)
            if line == "show configuration commands":
                await self.paused(line)
                await self.emit(send, self.commands())
                await send(self.prompt())
                return
            if chmod:
                if self.sudo_fails:
                    await send("sudo: a password is required\r\n")
                elif chmod.group(1) not in self.files:
                    await send(f"chmod: cannot access '/config/{chmod.group(1)}': No such file or directory\r\n")
                else:
                    self.files[chmod.group(1)]["mode"] = 0o640
                await send(self.prompt())
                return
        await super().answer(line, send)

    async def configure(self, line: str, send) -> None:
        save = re.fullmatch(r"save /config/(\S+)", line)
        load = re.fullmatch(r"load /config/(\S+)", line)
        if save:
            self.files[save.group(1)] = {"lines": list(self.committed), "host": self.host, "mode": 0o600}
            await send(f"Saving configuration to '/config/{save.group(1)}'...\r\nDone\r\n[edit]\r\n" + self.prompt())
            return
        if load:
            await self.paused(line)
            entry = self.files.get(load.group(1))
            if entry is None:
                await send(f"No such file /config/{load.group(1)}\r\n")
            elif entry["mode"] == 0o600:
                await send(f"PermissionError: [Errno 13] Permission denied: '/config/{load.group(1)}'\r\n")
            else:
                restored = [f"set system host-name '{entry['host']}'", *entry["lines"]]
                self.loaded = restored
                if restored[1:] != self.committed or entry["host"] != self.host:
                    self.pending = ["<loaded>"]
                await send("Load complete. Use 'commit' to make changes effective.\r\n")
            await send("[edit]\r\n" + self.prompt())
            return
        if line == "commit" and self.loaded is not None:
            if not self.pending:
                await send("No configuration changes to commit\r\n")
            else:
                self.host = self.loaded[0].split("'")[1]
                self.committed = self.loaded[1:]
                self.pending = []
            self.loaded = None
            await send("[edit]\r\n" + self.prompt())
            return
        if line == "commit" and self.pending and not self.commit_fails:
            await super().configure(line, send)
            self._rename()
            return
        if line == "exit discard":
            self.loaded = None
        await super().configure(line, send)
