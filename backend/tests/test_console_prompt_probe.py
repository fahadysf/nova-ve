# Copyright (c) 2026 Fahad Yousuf <fahadysf@gmail.com>
# SPDX-License-Identifier: Apache-2.0

"""Prompt probes on the real relay with simulated IOS and VyOS consoles."""

import asyncio
from dataclasses import replace

import pytest

from app.services import console_profiles
from app.services import lab_console_commands as lcc
from app.services import snippet_definitions as sd
from app.services.console_recording import ConsoleUnavailable
from app.services.ws_hub import ws_hub
from tests.console_fakes import FakeIol, FakeVyos
from tests.test_console_snippets import LAB_ID, NODE_ID, until
from tests.test_lab_console_commands import ADMIN, EVENT_KEY, OTHER, lease_events
from tests.test_lab_console_commands import cmd_env, make_env  # noqa: F401


@pytest.mark.parametrize(("line", "other"), [
    ("R1>", "new-r2.example>"),
    ("R1#", "R2#"),
    ("R1(config-if)#", "R2(config-if)#"),
    ("vyos@vyos:~$ ", "vyos@branch-2:~$ "),
    ("admin@vmx>", "admin@vmx2>"),
    ("RP/0/RP0/CPU0:xr1#", "RP/0/RP0/CPU0:xr2#"),
    ("RP/0/RP0/CPU0:xr1(config)#", "RP/0/RP0/CPU0:xr2(config)#"),
    ("admin@PA-VM>", "admin@PA-VM2>"),
    ("admin@PA-VM(active)> ", "admin@PA-VM2(active)> "),
    ("A:admin@node# ", "A:admin@new-node# "),
    ("[root@host ~]# ", "[root@host-2 ~]# "),
    ("group:short%", "group:new-host%"),
    ("group:operator@short (system)%", "group:operator@new-host (system)%"),
    ("lab-host (system)%", "new-host (system)%"),
])
def test_regexes_match_the_observation_and_only_suggested_generalizes(line, other):
    exact, suggested, reason = lcc.derive_prompt_patterns(line)
    assert reason is None
    exact = sd._compile_pattern(exact, "prompt")
    suggested = sd._compile_pattern(suggested, "prompt")
    assert sd._matches_line(exact, line) and sd._matches_line(suggested, line)
    assert sd._matches_line(suggested, other) and not sd._matches_line(exact, other)
    assert not sd._matches_line(suggested, line + " show version")


@pytest.mark.parametrize("line", ["my-token=[redacted]", "[redacted private key]", console_profiles.WITHHELD_LINE])
def test_derivation_withholds_patterns_for_redacted_lines(line):
    assert lcc.derive_prompt_patterns(line) == (None, None, "redacted")


def test_derivation_rejects_patterns_beyond_the_engine_limit():
    assert lcc.derive_prompt_patterns("!" * sd.PATTERN_MAX + "host#") == (None, None, "pattern_invalid")


async def probe(env, user=ADMIN):
    return await env.service.probe_prompt(
        user=user, lab_file=env.lab_file, lab_id=LAB_ID, node_id=NODE_ID, lab_data=env.lab_data, audit=env.audit,
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("shared", [True, False])
async def test_probe_stops_at_two_idle_redraws_and_releases(make_env, shared):
    fake = FakeIol(setup=False, mode="privileged") if shared else PromptReplies(
        "Press RETURN to get started!", "Router#", "Router#",
    )
    env = await make_env(fake, template="iol" if shared else "unknown")
    session = None
    if shared:
        session, viewer = await env.browser()
        await viewer.type("\r")
        await viewer.wait_for("Router#")
    received = len(fake.received)
    head = ws_hub.head_seq(EVENT_KEY)

    result = await probe(env)

    via, profile = ("shared", "ios") if shared else ("headless", None)
    assert (result["via"], result["presses"], result["profile"]) == (via, 2, profile)
    assert result["observed_line"] == result["lines"][-1] == "Router#"
    assert result["suggested"] == r"^[\w.-]+\#\s*$"
    assert fake.received[received:] == ["\r", "\r"]
    assert env.reports == [("console.prompt_probe", {
        "node_id": NODE_ID, "via": via, "presses": 2, "outcome": "success", "profile": profile,
    })]
    assert await until(lambda: [event["active"] for event in lease_events(head)] == [True, False])
    assert all("lease_id" not in event for event in lease_events(head))
    assert not env.service.busy(ADMIN.username) and not env.runner._runs
    if shared:
        assert not session.console_busy and session._output_tap is None
    else:
        assert not env.recorder._sessions and not env.automation.active_count()


@pytest.mark.asyncio
async def test_probe_keeps_the_vyos_prompt_space_and_removes_escapes(make_env):
    fake = FakeVyos(banner=True, host="vyos", escapes=True)
    fake.mode = "op"
    env = await make_env(fake, template="vyos", node_type="qemu")

    result = await probe(env)

    assert result["observed_line"] == "vyos@vyos:~$ "
    assert result["presses"] == 2 and fake.received == ["\r", "\r"]
    assert sd._matches_line(sd._compile_pattern(result["suggested"], "prompt"), "vyos@vyos:~$ ")


class PromptReplies(FakeIol):
    """Send an initial line and a different scripted response to each Enter."""

    def __init__(self, initial, *replies):
        super().__init__(setup=False, mode="privileged")
        self.initial = initial
        self.replies = iter(replies)

    async def on_connect(self, send):
        if self.initial:
            await send(self.initial)

    async def answer(self, line, send):
        assert line == ""
        await send(next(self.replies))


@pytest.mark.asyncio
async def test_probe_stops_at_three_unrepeated_redraws(make_env):
    fake = PromptReplies("R0#", "R1#", "R2#", "R3#")
    env = await make_env(fake)
    result = await probe(env)
    assert result["presses"] == 3 and fake.received == ["\r"] * 3
    assert result["reason"] == "no_repeated_prompt"
    assert result["observed_line"] is result["exact"] is result["suggested"] is None


@pytest.mark.asyncio
async def test_probe_stops_when_enter_echoes_a_newline_without_a_redraw(make_env, monkeypatch):
    monkeypatch.setattr(lcc, "PROBE_REPLY_TIMEOUT", 0.2)
    fake = PromptReplies("R1#", "")
    env = await make_env(fake)
    result = await probe(env)
    assert result["presses"] == 1 and fake.received == ["\r"]
    assert result["reason"] == "no_repeated_prompt" and result["observed_line"] is None


ASYNC_LOG = "*Dec  3 10:00:00.001: %LINK-3-UPDOWN"


@pytest.mark.asyncio
@pytest.mark.parametrize("shared", [True, False])
@pytest.mark.parametrize(("screen", "pending"), [
    ("", "unfinished-command"), ("\r\n", "unfinished-command"), (f"\r\n{ASYNC_LOG}\r\n", "unfinished-command"),
    ("Router#clear ip bgp *", "clear ip bgp *"), (f"\r\n{ASYNC_LOG}\r\nRouter#clear ip bgp *", "clear ip bgp *"),
    ("Router#show output #", "show output #"), (f"Router#show output #\r\n{ASYNC_LOG}\r\n", "show output #"),
])
async def test_probe_does_not_submit_input_left_by_an_earlier_viewer(make_env, shared, screen, pending):
    fake = PromptReplies(screen)
    fake.typed = pending
    env = await make_env(fake, template="unknown")
    if shared:
        session, viewer = await env.browser()
        if screen:
            await viewer.wait_for(screen)
        assert session.console_input_position is None

    with pytest.raises(lcc.ConsoleCommandError) as refused:
        await probe(env)

    assert refused.value.reason == "console_not_idle"
    assert "visible idle prompt" in refused.value.message and "with the console open" in refused.value.message
    assert fake.received == fake.submitted == [] and fake.typed == pending
    assert env.reports[0][1]["presses"] == 0
    if shared:
        assert not session.console_busy
    else:
        assert not env.recorder._sessions


@pytest.mark.asyncio
@pytest.mark.parametrize("line", [
    "FGVM01 # ", "[admin@MikroTik] > ", "localhost:~# ", "admin@PA-VM(active)> ",
    "RP/0/RP0/CPU0:xr1(config)#", "lab-host (system)%", "R1#",
])
async def test_shared_probe_accepts_idle_prompt_redrawn_after_browser_input(make_env, line):
    fake = PromptReplies(line, line, line, line)
    env = await make_env(fake, template="unknown")
    session, viewer = await env.browser()
    await viewer.wait_for(line)
    await viewer.type("\r")
    assert await until(lambda: session.console_tail.endswith(f"\r\n{line}"))
    assert session.console_input_position is not None

    result = await probe(env)

    assert result["observed_line"] == line and result["presses"] == 2
    assert fake.received == ["\r"] * 3


@pytest.mark.asyncio
@pytest.mark.parametrize("line", ["control prompt%", "config context]"])
async def test_probe_refuses_typed_text_after_profile_prompt_or_mode(make_env, monkeypatch, line):
    profiles = dict(console_profiles.load_profiles())
    profiles["ios"] = replace(profiles["ios"], prompt=r"^control prompt%$", modes={"config": r"^config context\]$"})
    monkeypatch.setattr(console_profiles, "load_profiles", lambda: profiles)
    fake = PromptReplies(line + "pending #")
    env = await make_env(fake)

    with pytest.raises(lcc.ConsoleCommandError, match="visible idle prompt") as refused:
        await probe(env)

    assert refused.value.reason == "console_not_idle" and fake.received == []


@pytest.mark.asyncio
@pytest.mark.parametrize("line", [
    "Reload? [CONFIRM] ", "Continue yes/no", "Reboot? (Y/N)", "Reboot y/n", "\x1b[7m--More--\x1b[0m",
    "Host LOGIN: ", "Username:", "PASSWORD: ", "Enter passphrase for key: ", "Proceed?  ", "Answer [default]: ",
    "Proceed [?] ", "Press SPACE for more ", "Reload [confirm]\r\n*Dec  3 10:00:00.001: %LINK-3-UPDOWN\r\n",
    "Discard uncommitted changes? [yes,no] (yes) ", "---(more 45%)---", "(y or n)",
    "Enter enable secret: ", "Enter PEM pass phrase:",
])
async def test_probe_refuses_actionable_current_lines_without_sending(make_env, monkeypatch, line):
    # Even an unprofiled node needs every profile's pager rule, including its required space.
    ios = replace(console_profiles.load_profiles()["ios"], pager=r"^Press space for more $")
    monkeypatch.setattr(console_profiles, "load_profiles", lambda: {"ios": ios})
    fake = PromptReplies(line)
    env = await make_env(fake, template="unknown")
    session, viewer = await env.browser()
    await viewer.wait_for(line)

    with pytest.raises(lcc.ConsoleCommandError) as refused:
        await probe(env)

    assert refused.value.reason == "unsafe_line"
    assert not fake.received and not session.console_busy
    assert env.reports[0][1]["presses"] == 0 and env.reports[0][1]["outcome"] == "unsafe_line"


@pytest.mark.asyncio
async def test_probe_stops_if_a_press_drew_a_question_even_with_later_output(make_env):
    fake = PromptReplies("R1#", "Proceed? [confirm]\r\nAn asynchronous message\r\n")
    env = await make_env(fake)

    with pytest.raises(lcc.ConsoleCommandError) as refused:
        await probe(env)

    assert refused.value.reason == "unsafe_line" and fake.received == ["\r"]
    assert env.reports[0][1]["presses"] == 1
    assert not env.recorder._sessions and not env.automation.active_count()


@pytest.mark.asyncio
@pytest.mark.parametrize("shared", [True, False])
@pytest.mark.parametrize("line", ["Router#pending", f"Router#pending #\r\n{ASYNC_LOG}\r\n"])
async def test_probe_stops_if_a_press_drew_a_non_idle_line(make_env, shared, line):
    fake = PromptReplies("Router#", line)
    env = await make_env(fake)
    if shared:
        session, viewer = await env.browser()
        await viewer.wait_for(fake.initial)

    with pytest.raises(lcc.ConsoleCommandError) as refused:
        await probe(env)

    assert refused.value.reason == "console_not_idle" and fake.received == ["\r"]
    assert env.reports[0][1]["presses"] == 1
    if shared:
        assert not session.console_busy
    else:
        assert not env.recorder._sessions


@pytest.mark.asyncio
@pytest.mark.parametrize("echoed", [True, False])
async def test_probe_does_not_submit_pending_or_partially_echoed_input(make_env, echoed):
    mode = "privileged" if echoed else "enable_password"
    fake = PromptReplies("R1#" if echoed else "Password:")
    fake.mode = mode
    env = await make_env(fake)
    session, viewer = await env.browser()
    await viewer.wait_for(fake.initial)
    await viewer.type("sh")
    if echoed:
        await viewer.wait_for("R1#sh")
        assert not session.console_input_pending
    else:
        assert await until(lambda: session.console_input_pending)

    with pytest.raises(lcc.ConsoleCommandError) as refused:
        await probe(env)

    assert refused.value.reason == "user_typing"
    assert fake.received == ["s", "h"] and not session.console_busy


@pytest.mark.asyncio
async def test_probe_refuses_another_viewer_a_lease_or_pending_attach(make_env):
    fake = PromptReplies("R1#")
    env = await make_env(fake)
    session, viewer = await env.browser()
    await viewer.wait_for(fake.initial)
    owner = object()
    assert session.acquire_console(owner)
    for user in (OTHER, ADMIN):
        with pytest.raises(lcc.ConsoleCommandError) as refused:
            await probe(env, user)
        assert refused.value.reason == "console_in_use"
    session.release_console(owner)
    env.automation._pending[("127.0.0.1", fake.port)] = OTHER.username
    with pytest.raises(lcc.ConsoleCommandError) as refused:
        await probe(env)
    assert refused.value.reason == "console_in_use" and not fake.received


@pytest.mark.asyncio
async def test_probe_does_not_take_a_stale_browser_relay(make_env):
    fake = PromptReplies("R1#")
    env = await make_env(fake)
    session, viewer = await env.browser()
    await viewer.wait_for(fake.initial)
    session.target_port = 1
    with pytest.raises(lcc.ConsoleCommandError) as refused:
        await probe(env)
    assert refused.value.reason == "console_unavailable" and not fake.received


@pytest.mark.asyncio
@pytest.mark.parametrize("shared", [True, False])
async def test_a_probe_holds_the_user_slot_drops_keys_and_releases_on_cancel(make_env, shared):
    fake = PromptReplies("Router#", "")
    env = await make_env(fake)
    session = None
    if shared:
        session, viewer = await env.browser()
    head = ws_hub.head_seq(EVENT_KEY)
    task = asyncio.create_task(probe(env))
    try:
        assert await until(lambda: fake.received == ["\r"])
        with pytest.raises(lcc.ConsoleCommandError) as refused:
            await probe(env)
        assert refused.value.reason == "run_in_progress"
        if shared:
            await viewer.type("show version\r")
            await asyncio.sleep(0.05)
    finally:
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    assert not env.service.busy(ADMIN.username)
    assert fake.received == ["\r"]
    assert await until(lambda: [event["active"] for event in lease_events(head)] == [True, False])
    assert env.reports[-1][1]["outcome"] == "cancelled"
    if shared:
        assert not session.console_busy and session._output_tap is None
    else:
        assert not env.automation.active_count() and not env.recorder._sessions


@pytest.mark.asyncio
async def test_probe_releases_shared_console_on_write_error(make_env, monkeypatch):
    fake = PromptReplies("R1#")
    env = await make_env(fake)
    session, viewer = await env.browser()
    await viewer.wait_for(fake.initial)

    async def disconnected(*args, **kwargs):
        raise ConsoleUnavailable("gone")

    monkeypatch.setattr(session, "send_console", disconnected)
    with pytest.raises(lcc.ConsoleCommandError) as refused:
        await probe(env)
    assert refused.value.reason == "console_disconnected"
    assert not env.service.busy(ADMIN.username) and not session.console_busy and session._output_tap is None


@pytest.mark.asyncio
@pytest.mark.parametrize("template", ["iol", "unknown"])
async def test_probe_redacts_the_tail_and_withholds_patterns_for_a_redacted_prompt(make_env, template):
    fake = PromptReplies("enable secret 9 device-secret\r\nR1#", "API_TOKEN=prompt-secret#", "API_TOKEN=prompt-secret#")
    env = await make_env(fake, template=template)

    result = await probe(env)

    assert result["reason"] == "redacted" and result["presses"] == 2
    assert result["exact"] is result["suggested"] is None
    assert result["observed_line"] == "API_TOKEN=[redacted]"
    assert "enable secret [redacted]" in result["lines"]
    assert "device-secret" not in str(result) and "prompt-secret" not in str(result)
