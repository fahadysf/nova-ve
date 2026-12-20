"""#563 part 2: configuration snapshots, checkpoints and restores on node consoles.

The profile section is checked against the shipped ``ios`` and ``vyos``
profiles. Snapshot, export and restore runs drive the IOL and VyOS console
stand-ins (``tests/console_fakes.py``) through the real relay, headless
attachment and configuration engine, with the shipped profiles' snapshot
steps (as verified on live devices) and short time limits; what reached the
device is asserted on what the fake received.
"""

import asyncio
import json
import re
from pathlib import Path

import pytest

from app.services import console_profiles
from app.services import lab_console_commands as lcc
from app.services.console_profiles import ConsoleProfileError, load_profile_text, load_profiles
from tests.console_fakes import CheckpointIol, CheckpointVyos
from tests.test_console_config import SHIPPED, config_env, shipped_profiles  # noqa: F401 - fixtures
from tests.test_console_snippets import LAB_ID, NODE_ID, until
from tests.test_lab_console_commands import ADMIN, EVENT_KEY, cmd_env, lease_events, make_env  # noqa: F401
from app.services.ws_hub import ws_hub

NAME = "nova-0123456789ab.cfg"
NAME_RE = re.compile(r"nova-[0-9a-f]{12}\.cfg")


@pytest.fixture(scope="module")
def ios():
    return load_profiles(SHIPPED)["ios"]


@pytest.fixture(scope="module")
def vyos():
    return load_profiles(SHIPPED)["vyos"]


@pytest.fixture()
def quick_nudge(monkeypatch):
    """As live (#601), a restored IOS device prints log lines after its next export's prompt and no prompt after
    them: the redisplay key that brings it back comes within the test profiles' 2 second step timeout."""
    monkeypatch.setattr(lcc, "NUDGE_QUIET", 0.25)


# ---------------------------------------------------------------------------
# The profile section
# ---------------------------------------------------------------------------


def test_the_shipped_profiles_carry_the_live_verified_steps(ios, vyos):
    assert ios.snapshot.export == "show running-config"
    assert [(step.send, step.expect) for step in ios.snapshot.checkpoint] == [
        ("copy running-config unix:{{snapshot}}", r"^Destination filename \[[^]]*\]\?[ \t]*$"), ("", "ready"),
    ]
    assert [(step.send, step.expect) for step in ios.snapshot.restore] == [
        ("configure replace unix:{{snapshot}} force", "ready"),
    ]
    assert re.fullmatch(ios.snapshot.restore_success, "Rollback Done")
    for line in ("Rollback aborted after 5 passes", "Could not open file unix:x", "% Invalid input detected at '^'",
                 "The commands failed to apply"):
        assert any(re.fullmatch(pattern, line) for pattern in ios.snapshot.restore_errors), line
    assert vyos.snapshot.export == "show configuration commands"
    assert [step.send for step in vyos.snapshot.checkpoint] == [
        "configure", "save /config/{{snapshot}}", "exit", "sudo -n chmod 0640 /config/{{snapshot}}",
    ]
    assert [step.expect for step in vyos.snapshot.checkpoint] == ["config", "config", "ready", "ready"]
    assert [step.send for step in vyos.snapshot.restore] == ["configure", "load /config/{{snapshot}}", "commit", "exit"]
    # "No configuration changes to commit" is a success: no error pattern matches it.
    patterns = vyos.snapshot.restore_errors + vyos.config.errors
    assert not any(re.fullmatch(pattern, "No configuration changes to commit") for pattern in patterns)
    assert not any(re.fullmatch(pattern, "Warning: configuration changes have not been saved.") for pattern in patterns)


def test_the_overwrite_question_is_a_question_never_an_answer(ios):
    # Classified as a question (the run fails there), never as the step's expected answer.
    assert re.fullmatch(ios.modes["confirm"], "Do you want to over write? [confirm]")
    assert not re.fullmatch(ios.snapshot.checkpoint[0].expect, "Do you want to over write? [confirm]")
    assert re.fullmatch(ios.snapshot.checkpoint[0].expect, f"Destination filename [{NAME}]? ")


def test_build_snapshot_definition(ios, vyos):
    definition, layout = console_profiles.build_snapshot_definition(ios, definition_id="d", checkpoint_name=NAME)
    assert [step.command for step in definition.steps] == [
        "show users | include ^\\*", "terminal length 0", "show running-config", f"copy running-config unix:{NAME}",
        console_profiles.ENTER_ONLY,
    ]
    assert [item.phase for item in layout] == ["session_check", "paging_off", "export", "checkpoint", "checkpoint"]
    assert layout[-1].enter and not layout[-2].enter
    assert definition.modes[layout[3].expect] == ios.snapshot.checkpoint[0].expect
    assert [command.command for command in definition.restore] == ["terminal length 24"]
    export_only, layout = console_profiles.build_snapshot_definition(vyos, definition_id="d", checkpoint_name=None)
    assert [step.command for step in export_only.steps] == ["tty", "set terminal length 0", "show configuration commands"]
    restore, layout = console_profiles.build_restore_definition(vyos, definition_id="d", checkpoint_name=NAME)
    assert [step.command for step in restore.steps] == [
        "tty", "set terminal length 0", "configure", f"load /config/{NAME}", "commit", "exit",
        "show configuration commands",
    ]
    assert [item.phase for item in layout][-5:] == ["restore", "restore", "restore", "restore", "export"]


@pytest.mark.parametrize("name", ["x.cfg", "nova-0123.cfg", "nova-0123456789AB.cfg", "../nova-0123456789ab.cfg",
                                  "nova-0123456789ab.cfg; reload", None])
def test_only_a_server_generated_name_is_ever_rendered(ios, name):
    with pytest.raises(ConsoleProfileError):
        console_profiles.build_snapshot_definition(ios, definition_id="d", checkpoint_name=name or "")
    assert NAME_RE.fullmatch(console_profiles.new_snapshot_name())
    assert console_profiles.new_snapshot_name() != console_profiles.new_snapshot_name()


def test_a_profile_without_a_snapshot_or_a_restore_cannot_build_one(tmp_path):
    text = (SHIPPED / "ios.yml").read_text()
    bare = load_profile_text(re.sub(r"(?ms)^snapshot:.*?(?=^limits:|^# A ping)", "", text), source="ios.yml")
    assert bare.snapshot is None
    with pytest.raises(ConsoleProfileError):
        console_profiles.build_snapshot_definition(bare, definition_id="d", checkpoint_name=None)
    no_restore = load_profile_text(re.sub(r"(?ms)^  restore:\n.*?(?=^  restore_errors:)", "", text), source="ios.yml")
    assert no_restore.snapshot.checkpoint and not no_restore.snapshot.restore
    with pytest.raises(ConsoleProfileError):
        console_profiles.build_restore_definition(no_restore, definition_id="d", checkpoint_name=NAME)


def _with_snapshot(section: str) -> str:
    text = (SHIPPED / "vyos.yml").read_text()
    return re.sub(r"(?ms)^snapshot:.*?(?=^limits:)", section, text)


@pytest.mark.parametrize("section,problem", [
    ("snapshot:\n  export: [configure]\n", "read-only"),
    ("snapshot:\n  export: [show version, show interfaces]\n", "between 1 and 1"),
    ("snapshot:\n  export: [show version]\n  max_chars: 999999999\n", "max_chars"),
    ("snapshot:\n  export: [show version]\n  restore: [{send: 'load {{snapshot}}', expect: ready}]\n", "needs"),
    ("snapshot:\n  export: [show version]\n  checkpoint: [{send: 'save {{file}}', expect: ready}]\n", "placeholder"),
    ("snapshot:\n  export: [show version]\n  checkpoint: [{send: 'save x', expect: ready}]\n", "{{snapshot}}"),
    ("snapshot:\n  export: [show version]\n  checkpoint: [{send: 'save {{snapshot}}', expect: config}]\n",
     "end with a step that expects ready"),
    ("snapshot:\n  export: [show version]\n  checkpoint: [{send: 'save {{snapshot}}', expect: '(a+)+'}]\n", "nest"),
    ("snapshot:\n  export: [show version]\n  bogus: 1\n", "unknown key"),
    ("snapshot:\n  export: [show version]\n  checkpoint: [{send: 'save {{snapshot}}'}]\n", "expect"),
])
def test_the_loader_refuses_bad_snapshot_sections(section, problem):
    with pytest.raises(ConsoleProfileError) as raised:
        load_profile_text(_with_snapshot(section), source="vyos.yml")
    assert problem in str(raised.value)


def test_a_snapshot_needs_the_config_section():
    text = (SHIPPED / "vyos.yml").read_text()
    without_config = re.sub(r"(?ms)^config:.*?(?=^# Snapshots)", "", text)
    with pytest.raises(ConsoleProfileError, match="snapshot needs a config section"):
        load_profile_text(without_config, source="vyos.yml")


def test_checkpoint_names_are_masked_in_every_redacted_read():
    assert console_profiles.redact_generic(f"copy running-config unix:{NAME}") == \
        "copy running-config unix:nova-[redacted]"
    assert NAME not in console_profiles.redact_generic(f"%Error opening unix:{NAME} (Permission denied)")


# ---------------------------------------------------------------------------
# Runs on the console stand-ins
# ---------------------------------------------------------------------------


async def snapshot(env, name=NAME, *, expected_host=None, on_started=None):
    return await env.service.snapshot(
        user=ADMIN, lab_file=env.lab_file, lab_id=LAB_ID, lab_data=env.lab_data, node_id=NODE_ID,
        checkpoint_name=name, audit=env.audit, expected_host=expected_host, on_started=on_started,
    )


async def restore(env, name=NAME, *, expected_host=None, snapshot_host=None):
    return await env.service.restore_snapshot(
        user=ADMIN, lab_file=env.lab_file, lab_id=LAB_ID, lab_data=env.lab_data, node_id=NODE_ID,
        checkpoint_name=name, expected_host=expected_host, snapshot_host=snapshot_host, audit=env.audit,
    )


async def configure(env, lines, *, expected_host=None):
    return await env.service.apply_config(
        user=ADMIN, credential_id=None, lab_file=env.lab_file, lab_id=LAB_ID, lab_data=env.lab_data,
        node_id=NODE_ID, lines=lines, save=False, audit=env.audit, expected_host=expected_host,
    )


def record_of(env, run_id):
    return env.runner.get_run(lab_file=env.lab_file, lab_id=LAB_ID, run_id=run_id)


@pytest.mark.asyncio
async def test_ios_snapshot_exports_redacted_then_copies_to_a_checkpoint_file(config_env):
    device = CheckpointIol()
    device.config_lines = ["interface Loopback1", " ip address 10.9.9.9 255.255.255.255"]
    env = await config_env(device)
    head = ws_hub.head_seq(EVENT_KEY)

    result = await snapshot(env)

    assert (result.status, result.reason, result.checkpoint_ok, result.truncated) == ("taken", None, True, False), result
    assert device.submitted == [
        "show users | include ^\\*", "terminal length 0", "show running-config", f"copy running-config unix:{NAME}", "",
        "terminal length 24",
    ]
    assert device.files[NAME] == ("Router", device.config_lines) and device.overwrites == 0
    assert "hostname Router" in result.export_text and "interface Loopback1" in result.export_text
    assert "$9$" not in result.export_text and "enable secret [redacted]" in result.export_text
    assert result.prompt == "Router#"
    # Kept for the caller only: nothing of the export, and not the file name, is written with the run.
    record = record_of(env, result.run_id)
    assert record["status"] == "succeeded" and record["artifacts"] == []
    assert NAME not in json.dumps(record) and "nova-[redacted]" in json.dumps(record)
    (event, detail), = env.reports
    assert event == "console.snapshot" and detail["checkpoint"] is True and detail["chars"] == len(result.export_text)
    assert NAME not in json.dumps(detail) and "Loopback1" not in json.dumps(detail)
    assert await until(lambda: len(lease_events(head)) == 2)
    await env.settled()


@pytest.mark.asyncio
async def test_ios_snapshot_without_a_name_only_exports(config_env):
    device = CheckpointIol()
    env = await config_env(device)

    result = await env.service.export_config(
        user=ADMIN, lab_file=env.lab_file, lab_id=LAB_ID, lab_data=env.lab_data, node_id=NODE_ID,
    )

    assert (result.status, result.checkpoint_ok) == ("taken", None)
    assert not any(line.startswith("copy") for line in device.submitted) and device.files == {}
    await env.settled()


@pytest.mark.asyncio
async def test_stop_during_checkpoint_cleanup_prevents_the_next_configuration_run(config_env):
    device = CheckpointIol()
    device.pause["terminal length 24"] = 0.5
    env = await config_env(device)
    pending = asyncio.create_task(snapshot(env))
    assert await until(lambda: "terminal length 24" in device.submitted, timeout=10)
    context, stopped = env.service.stop_run(
        user=ADMIN, lab_file=env.lab_file, lab_id=LAB_ID, node_id=NODE_ID, console="primary",
        lease_id=env.service._live[ADMIN.username].lease.id,
    )
    assert stopped
    result = await pending

    assert (result.status, result.reason, result.checkpoint_ok) == ("failed", "cancelled", False)
    record = record_of(env, result.run_id)
    assert record["status"] == "succeeded" and record["unresolved_settings"] == []
    assert not context.lease.active and device.terminal_length == 24
    await env.settled()


@pytest.mark.asyncio
async def test_an_existing_file_fails_the_checkpoint_and_is_never_overwritten(config_env):
    device = CheckpointIol()
    device.files[NAME] = ("Old", ["old line"])
    env = await config_env(device)

    result = await snapshot(env)

    assert (result.status, result.reason, result.checkpoint_ok) == ("failed", "needs_confirmation", False)
    assert device.overwrites == 0 and device.files[NAME] == ("Old", ["old line"])
    # Backing out declined the question with `n` and restored paging; nothing else was typed.
    assert device.received.count("n") >= 1 and device.mode == "privileged" and device.terminal_length == 24
    await env.settled()


@pytest.mark.asyncio
async def test_a_copy_error_fails_the_checkpoint(config_env):
    device = CheckpointIol()
    device.copy_fails = True
    env = await config_env(device)

    result = await snapshot(env)

    assert (result.status, result.reason) == ("failed", "checkpoint_failed")
    assert NAME not in (result.message or "")
    await env.settled()


@pytest.mark.asyncio
async def test_an_export_error_fails_the_snapshot_before_any_checkpoint(config_env):
    device = CheckpointIol()

    async def invalid(line, send, original=device.answer):
        if line == "show running-config":
            await send("% Invalid input detected at '^' marker.\r\n" + device.prompt())
            return
        await original(line, send)

    device.answer = invalid
    env = await config_env(device)

    result = await snapshot(env)

    assert (result.status, result.reason, result.export_text) == ("failed", "export_failed", None)
    assert not any(line.startswith("copy") for line in device.submitted) and device.files == {}
    await env.settled()


@pytest.mark.asyncio
async def test_an_export_longer_than_max_chars_is_truncated_and_fails(config_env, cmd_env):
    text = (cmd_env / "profiles" / "ios.yml").read_text().replace("max_chars: 60000", "max_chars: 1024")
    (cmd_env / "profiles" / "ios.yml").write_text(text)
    device = CheckpointIol()
    device.config_lines = [f"interface Loopback{index}" for index in range(200)]
    env = await config_env(device)

    result = await snapshot(env)

    assert (result.status, result.reason, result.truncated) == ("failed", "export_truncated", True)
    assert len(result.export_text) == 1024
    # Nothing runs after an export the snapshot cannot hold: no checkpoint file is written.
    assert not any(line.startswith("copy") for line in device.submitted) and device.files == {}
    await env.settled()


@pytest.mark.usefixtures("quick_nudge")
@pytest.mark.asyncio
async def test_ios_restore_replaces_the_configuration_across_a_host_name_change(config_env):
    device = CheckpointIol()
    device.config_lines = ["interface Loopback1"]
    env = await config_env(device)
    taken = await snapshot(env)
    assert taken.status == "taken"
    changed = await configure(env, ["hostname R9", "interface Loopback77"], expected_host="Router")
    assert changed.status == "applied" and device.hostname == "R9"

    result = await restore(env, expected_host="R9", snapshot_host="Router")

    assert (result.status, result.reason, result.changes_sent) == ("restored", None, True), result
    assert device.hostname == "Router" and device.config_lines == ["interface Loopback1"]
    assert device.submitted[-3:] == [f"configure replace unix:{NAME} force", "show running-config", "terminal length 24"]
    assert "write memory" not in device.submitted  # nothing is saved on restore
    assert result.export_text is not None and "Loopback77" not in result.export_text
    assert "hostname Router" in result.export_text and "$9$" not in result.export_text
    (event, detail) = env.reports[-1]
    assert event == "console.config" and detail["operation"] == "restore" and detail["status"] == "restored"
    assert NAME not in json.dumps(detail)
    await env.settled()


@pytest.mark.usefixtures("quick_nudge")
@pytest.mark.parametrize("disconnect", ["viewer", "viewer_reset", "device"])
@pytest.mark.asyncio
async def test_ios_restore_waiting_for_redraw_distinguishes_viewer_and_device_loss(config_env, disconnect, monkeypatch):
    device = CheckpointIol()
    device.files[NAME] = ("Router", ["interface Loopback1"])
    device.config_lines = ["interface Loopback10"]
    device.replace_waits_for_redraw = True
    env = await config_env(device)
    session, viewer = await env.browser()
    await viewer.type("\r")
    await viewer.wait_for("Router#")
    session.start_recording()

    task = asyncio.create_task(restore(env, expected_host="Router", snapshot_host="Router"))
    await viewer.wait_for("Rollback Done")
    assert not task.done() and device.config_lines == ["interface Loopback1"]
    if disconnect == "viewer":
        lookup = (env.lab_file, LAB_ID, NODE_ID, "primary", "admin")
        assert session.attachment is not None
        assert env.recorder.find_attached(*lookup, attachment=session.attachment) is session

        # Release wakes the relay to close it. Probe the detached session in
        # the same event-loop turn, while the device connection is still ready.
        release = session.release_console
        restore_owner = session._input_owner
        reacquire_attempts = []

        def release_and_try_reacquiring(owner):
            was_owned = session.console_busy and owner is restore_owner
            release(owner)
            if was_owned:
                ready_and_released = session.ready and not session.console_busy
                next_owner = object()
                acquired = session.acquire_console(next_owner)
                reacquire_attempts.append((ready_and_released, acquired))
                if acquired:
                    release(next_owner)

        monkeypatch.setattr(session, "release_console", release_and_try_reacquiring)
        viewer.close()
        assert await until(lambda: env.recorder.find_attached(*lookup) is None)
        assert session.console_busy and not session.status()["recording"]
        assert env.recorder.endpoint_attached(session.target_host, session.target_port) is session
        assert env.recorder.find_attached(*lookup, attachment=session.attachment) is None
    elif disconnect == "viewer_reset":
        reset_seen = asyncio.Event()

        async def reset_on_drain():
            reset_seen.set()
            raise ConnectionResetError("viewer reset during console output")

        # Keep the input side open so the output pump sees the reset first.
        assert session.console_busy
        monkeypatch.setattr(session._client_writer, "drain", reset_on_drain)
        await device.log("Console message after rollback")
        await asyncio.wait_for(reset_seen.wait(), timeout=2)
    else:
        device.disconnect()

    result = await task

    assert result.via == "shared" and result.changes_sent
    if disconnect == "viewer":
        assert reacquire_attempts == [(True, False)]
    if disconnect != "device":
        assert (result.status, result.reason) == ("restored", None), result
        assert "\x12" in device.received
        assert result.export_text is not None and "interface Loopback1\n" in result.export_text
        assert device.submitted[-1] == "terminal length 24"
    else:
        assert (result.status, result.reason) == ("failed", "console_disconnected"), result
        assert result.export_text is None and "show running-config" not in device.submitted
    assert await until(lambda: env.recorder.session_by_id(session.session_id) is None)
    await env.settled()


@pytest.mark.asyncio
async def test_a_restore_to_another_host_name_than_the_snapshots_stops(config_env):
    device = CheckpointIol()
    env = await config_env(device)
    assert (await snapshot(env)).status == "taken"
    assert (await configure(env, ["hostname R9"], expected_host="Router")).status == "applied"

    # Without the snapshot's host the prompt that comes back is another device's.
    result = await restore(env, expected_host="R9", snapshot_host=None)

    assert (result.status, result.reason) == ("failed", "prompt_changed")
    await env.settled()


@pytest.mark.asyncio
async def test_a_restore_is_refused_on_another_device_before_anything_is_typed(config_env):
    device = CheckpointIol()
    env = await config_env(device)

    with pytest.raises(lcc.ConsoleCommandError) as refused:
        await restore(env, expected_host="R7", snapshot_host="Router")

    assert refused.value.reason == "wrong_device"
    assert not any(line.startswith("configure") for line in device.submitted)
    await env.settled()


@pytest.mark.parametrize("flag,reason", [("missing", "restore_failed"), ("replace_aborts", "restore_failed"),
                                         ("quiet", "restore_unconfirmed")])
@pytest.mark.asyncio
async def test_a_failed_ios_restore_is_reported_failed(config_env, flag, reason):
    device = CheckpointIol()
    env = await config_env(device)
    if flag != "missing":
        device.files[NAME] = ("Router", ["interface Loopback1"])
    if flag == "replace_aborts":
        device.replace_aborts = True
    if flag == "quiet":
        original = device.answer

        async def quiet(line, send):
            if line.startswith("configure replace"):
                await send("Total number of passes: 1\r\n" + device.prompt())
                return
            await original(line, send)

        device.answer = quiet

    result = await restore(env, expected_host="Router", snapshot_host="Router")

    assert (result.status, result.reason, result.changes_sent) == ("failed", reason, True), result
    assert result.export_text is None
    assert NAME not in (result.message or "")
    await env.settled()


@pytest.mark.asyncio
async def test_vyos_snapshot_saves_then_makes_the_file_readable(config_env):
    device = CheckpointVyos()
    device.committed = ["set interfaces dummy dum1 address '10.1.1.1/32'"]
    env = await config_env(device, template="vyos", node_type="qemu")

    result = await snapshot(env)

    assert (result.status, result.checkpoint_ok) == ("taken", True), result
    assert device.submitted == [
        "tty", "set terminal length 0", "show configuration commands", "configure", f"save /config/{NAME}", "exit",
        f"sudo -n chmod 0640 /config/{NAME}", "set terminal length 24",
    ]
    assert device.files[NAME]["mode"] == 0o640 and device.mode == "op"
    assert "dum1" in result.export_text and "$6$" not in result.export_text
    assert "encrypted-password [redacted]" in result.export_text
    await env.settled()


@pytest.mark.asyncio
async def test_a_vyos_checkpoint_that_cannot_be_made_readable_fails(config_env):
    device = CheckpointVyos()
    device.sudo_fails = True
    env = await config_env(device, template="vyos", node_type="qemu")

    result = await snapshot(env)

    assert (result.status, result.reason, result.checkpoint_ok) == ("failed", "checkpoint_failed", False)
    await env.settled()


@pytest.mark.asyncio
async def test_vyos_restore_loads_and_commits_the_checkpoint(config_env):
    device = CheckpointVyos()
    device.committed = ["set interfaces dummy dum1"]
    env = await config_env(device, template="vyos", node_type="qemu")
    assert (await snapshot(env)).status == "taken"
    changed = await configure(env, ["set interfaces dummy dum77", "set system host-name R9"], expected_host="R1")
    assert changed.status == "applied" and device.host == "R9" and "set interfaces dummy dum77" in device.committed

    result = await restore(env, expected_host="R9", snapshot_host="R1")

    assert (result.status, result.reason) == ("restored", None), result
    assert device.host == "R1" and device.committed == ["set interfaces dummy dum1"] and device.mode == "op"
    assert device.submitted[-8:] == [
        "tty", "set terminal length 0", "configure", f"load /config/{NAME}", "commit", "exit",
        "show configuration commands", "set terminal length 24",
    ]  # nothing is saved on restore
    assert "dum77" not in result.export_text
    await env.settled()


@pytest.mark.asyncio
async def test_a_vyos_restore_with_nothing_to_change_is_a_success(config_env):
    device = CheckpointVyos()
    device.committed = ["set interfaces dummy dum1"]
    env = await config_env(device, template="vyos", node_type="qemu")
    assert (await snapshot(env)).status == "taken"

    result = await restore(env, expected_host="R1", snapshot_host="R1")

    assert (result.status, result.reason) == ("restored", None)
    assert device.committed == ["set interfaces dummy dum1"]
    await env.settled()


@pytest.mark.asyncio
async def test_a_vyos_load_refused_by_permissions_fails_and_discards(config_env):
    device = CheckpointVyos()
    device.files[NAME] = {"lines": ["set interfaces dummy dum1"], "host": "R1", "mode": 0o600}
    env = await config_env(device, template="vyos", node_type="qemu")

    result = await restore(env, expected_host="R1", snapshot_host="R1")

    assert (result.status, result.reason) == ("failed", "restore_failed")
    assert "commit" not in device.submitted and device.mode == "op"
    assert device.submitted[-2:] == ["exit discard", "set terminal length 24"]
    await env.settled()


@pytest.mark.asyncio
async def test_on_started_names_the_run_and_cancel_run_stops_it(config_env):
    device = CheckpointVyos()
    device.pause[f"save /config/{NAME}"] = 30
    env = await config_env(device, template="vyos", node_type="qemu")
    started = []

    task = asyncio.create_task(snapshot(env, on_started=started.append))
    assert await until(lambda: f"save /config/{NAME}" in device.submitted, timeout=10)
    assert len(started) == 1 and env.service.busy(ADMIN.username)
    assert env.service.cancel_run(lab_file=env.lab_file, lab_id=LAB_ID, run_id=started[0]) is True
    result = await task

    assert (result.status, result.reason) == ("failed", "cancelled")
    assert record_of(env, started[0])["status"] == "cancelled"
    await env.settled()
    assert not env.service.busy(ADMIN.username)
    assert env.service.cancel_run(lab_file=env.lab_file, lab_id=LAB_ID, run_id=started[0]) is False


@pytest.mark.asyncio
async def test_apply_config_calls_on_started_and_a_cancel_discards(config_env):
    device = CheckpointVyos()
    device.pause["set interfaces dummy dum2"] = 30
    env = await config_env(device, template="vyos", node_type="qemu")
    started = []

    task = asyncio.create_task(env.service.apply_config(
        user=ADMIN, credential_id=None, lab_file=env.lab_file, lab_id=LAB_ID, lab_data=env.lab_data, node_id=NODE_ID,
        lines=["set interfaces dummy dum1", "set interfaces dummy dum2"], save=False, on_started=started.append,
    ))
    assert await until(lambda: "set interfaces dummy dum2" in device.submitted, timeout=10)
    env.service.cancel_run(lab_file=env.lab_file, lab_id=LAB_ID, run_id=started[0])
    result = await task

    assert result.status == "failed" and result.reason == "cancelled" and result.rolled_back is True
    assert device.committed == [] and device.pending == [] and "exit discard" in device.submitted
    await env.settled()


@pytest.mark.asyncio
async def test_a_profile_without_a_snapshot_section_is_refused_untouched(config_env, cmd_env):
    path = cmd_env / "profiles" / "vyos.yml"
    path.write_text(re.sub(r"(?ms)^snapshot:.*?(?=^limits:)", "", path.read_text()))
    device = CheckpointVyos()
    env = await config_env(device, template="vyos", node_type="qemu")

    with pytest.raises(lcc.ConsoleCommandError) as refused:
        await snapshot(env)

    assert refused.value.reason == "snapshot_unsupported" and device.submitted == []
    await env.settled()


# ---------------------------------------------------------------------------
# Autonomous mode: console changes after a snapshot, diffs and restores
# ---------------------------------------------------------------------------

from app.config import get_settings  # noqa: E402
from app.routers import lab_operations  # noqa: E402
from app.services import lab_assistant as service_module  # noqa: E402
from app.services import lab_assistant_agent as agent  # noqa: E402
from app.services import lab_assistant_autonomy as autonomy  # noqa: E402
from tests.test_lab_assistant import BASE, event  # noqa: E402
from tests.test_lab_assistant_agent import (  # noqa: E402,F401 - fixtures
    ALICE,
    call,
    client,
    engine,
    make_service,
    payload,
    say,
    tool_messages,
    use,
    who,
)
from tests.test_lab_assistant_autonomy import (  # noqa: E402,F401 - fixtures
    auto_turn,
    autonomous_on,
    data_of,
    events_named,
    grant_on,
    results,
)
from tests.test_lab_assistant_console_config import FakeEngine, console, profiles  # noqa: E402,F401
from tests.test_lab_assistant_review import rewrite  # noqa: E402
from tests.test_lab_build_api import labs  # noqa: E402,F401 - fixture

MARK = "SNAPSHOT-ONLY-7f3c"
BEFORE = f"hostname R1\n!\ndescription {MARK}\n!\ninterface Loopback1\n!\nend\n"
LINES = ["interface Loopback9", "ip address 10.9.9.9 255.255.255.255"]


class SnapEngine(FakeEngine):
    """The recording console engine of the review tests, with snapshots, exports and restores (#563).

    ``config`` is what the device would export now: applied lines are added to
    it and a restore puts the snapshot's text back. ``order`` records every
    call in sequence.
    """

    def __init__(self):
        super().__init__()
        self.config = BEFORE
        self.order: list[str] = []
        self.snapshots: list[dict] = []
        self.exports: list[dict] = []
        self.restores: list[dict] = []
        self.cancelled: list[str] = []
        self.snapshot_status, self.snapshot_reason, self.checkpoint_ok = "taken", None, True
        self.snapshot_refusal = None
        self.snapshot_gate: asyncio.Event | None = None
        self.export_reason = None
        self.restore_status = "restored"
        self.busy_users: set[str] = set()
        self.saved_text: dict[str, str] = {}

    async def apply_config(self, *, on_started=None, **kwargs):
        self.order.append("apply")
        if on_started is not None:
            on_started(f"run-{len(self.calls) + 1}")
        result = await super().apply_config(**kwargs)
        if result.status == "applied":
            self.config = self.config.replace("end\n", "".join(f"{line}\n" for line in kwargs["lines"]) + "end\n")
        return result

    async def snapshot(self, *, user, lab_file, lab_id, lab_data, node_id, checkpoint_name, audit=None,
                       on_started=None, expected_host=None):
        self.order.append("snapshot")
        self.snapshots.append({"user": user.username, "node_id": node_id, "checkpoint": checkpoint_name,
                               "expected_host": expected_host})
        if on_started is not None:
            on_started(f"snap-{len(self.snapshots)}")
        if self.snapshot_gate is not None:
            await self.snapshot_gate.wait()
        if self.snapshot_refusal is not None:
            raise lcc.ConsoleCommandError(self.snapshot_refusal)
        taken = self.snapshot_status == "taken" and checkpoint_name not in self.cancelled
        if taken and checkpoint_name:
            self.saved_text[checkpoint_name] = self.config
        return lcc.SnapshotResult(
            node_id=node_id, status="taken" if taken else "failed",
            reason=None if taken else (self.snapshot_reason or "cancelled"), message=None,
            export_text=self.config if taken else None, truncated=self.snapshot_reason == "export_truncated",
            checkpoint_ok=(self.checkpoint_ok if taken else False) if checkpoint_name else None,
            run_id=f"snap-{len(self.snapshots)}", via="headless", prompt="R1#",
        )

    async def export_config(self, *, user, lab_file, lab_id, lab_data, node_id, audit=None, on_started=None,
                            expected_host=None):
        self.order.append("export")
        self.exports.append({"user": user.username, "node_id": node_id})
        if self.export_reason is not None:
            return lcc.SnapshotResult(node_id=node_id, status="failed", reason=self.export_reason, message=None,
                                      export_text=None, truncated=False, checkpoint_ok=None, run_id="export",
                                      via="headless", prompt="R1#")
        return lcc.SnapshotResult(node_id=node_id, status="taken", reason=None, message=None, export_text=self.config,
                                  truncated=False, checkpoint_ok=None, run_id="export", via="headless", prompt="R1#")

    async def restore_snapshot(self, *, user, lab_file, lab_id, lab_data, node_id, checkpoint_name, expected_host,
                               snapshot_host, audit=None, on_started=None):
        self.order.append("restore")
        self.restores.append({"user": user.username, "node_id": node_id, "checkpoint": checkpoint_name,
                              "expected_host": expected_host, "snapshot_host": snapshot_host})
        done = self.restore_status == "restored"
        if done:
            self.config = self.saved_text.get(checkpoint_name, self.config)
        return lcc.RestoreResult(
            node_id=node_id, status=self.restore_status, reason=None if done else "restore_failed",
            message=None if done else "The restore reported an error.", export_text=self.config if done else None,
            truncated=False, run_id="restore-1", via="headless", prompt="R1#", changes_sent=True,
        )

    def cancel_run(self, *, lab_file, lab_id, run_id):
        self.cancelled.append(run_id)
        if self.gate is not None:
            self.gate.set()
        if self.snapshot_gate is not None:
            self.snapshot_gate.set()
        return True

    def busy(self, username):
        return username in self.busy_users


@pytest.fixture
def auto_console(console, autonomous_on, monkeypatch):
    """Autonomous mode with console access on, R1 and R2 running IOS consoles, and the snapshot-aware engine."""
    engine_ = SnapEngine()
    monkeypatch.setattr(lcc, "get_console_command_service", lambda: engine_)
    console.engine = engine_
    return console


def cfg(node_id=1, lines=None, **extra):
    return call("apply_console_config", node_id=node_id, lines=list(lines or LINES), **extra)


def configure_call(node_id=1, lines=None, **extra):
    return use(cfg(node_id, lines, **extra))


async def console_turn(client, service, conversation_id, *calls, reply="Done."):
    return await auto_turn(client, service, conversation_id, *calls, say(reply))


@pytest.mark.asyncio
async def test_a_console_change_is_applied_after_the_nodes_snapshot(client, auto_console, audit_events):
    service, engine_ = auto_console, auto_console.engine
    grant, conversation_id = await grant_on(client)
    assert grant["console_config"] is True

    _turn, events = await console_turn(client, service, conversation_id, configure_call())

    result = data_of(results(service)[0])
    assert (result["status"], result["snapshot"]) == ("applied", "taken"), result
    assert engine_.order[:2] == ["snapshot", "apply"]
    (taken,) = engine_.snapshots
    assert NAME_RE.fullmatch(taken["checkpoint"]) and taken["user"] == "alice"
    assert engine_.calls[0]["lines"] == LINES
    record = service._grants[grant["id"]]
    assert (record.plans_applied, record.lines_used) == (1, len(LINES))
    snapshot_ = record.snapshots[1]
    assert snapshot_.status == "taken" and snapshot_.checkpoint == taken["checkpoint"] and MARK in snapshot_.export_text
    assert [entry["status"] for entry in result["result"]["lines"]] == ["ok", "ok"]
    assert [entry["line"] for entry in result["result"]["lines"]] == ["interface [redacted]", "ip [redacted]"]
    await service.settle()
    (audit,) = events_named(audit_events, "assistant.snapshot")
    assert set(audit.detail) == {"grant_id", "node_id", "outcome", "reason", "chars", "checkpoint", "run_id"}
    assert audit.detail["outcome"] == "taken" and audit.detail["checkpoint"] is True
    assert audit.detail["chars"] == len(BEFORE)
    applied = [entry for entry in events_named(audit_events, "assistant.apply") if entry.detail["kind"] == "console_config"]
    assert applied[0].detail["approval"] == "autonomy_grant" and applied[0].detail["grant_id"] == grant["id"]
    assert MARK not in json.dumps([entry.detail for entry in audit_events])
    assert taken["checkpoint"] not in json.dumps([entry.detail for entry in audit_events])


@pytest.mark.asyncio
async def test_the_model_and_the_events_never_carry_snapshot_text_or_names(client, auto_console):
    service, engine_ = auto_console, auto_console.engine
    grant, conversation_id = await grant_on(client)

    turn_, events = await console_turn(client, service, conversation_id, configure_call())

    checkpoint = engine_.snapshots[0]["checkpoint"]
    seen = json.dumps(service.script.calls)
    assert MARK not in seen
    assert not NAME_RE.search(seen)
    everything = json.dumps(events) + json.dumps(turn_)
    assert MARK not in everything and checkpoint not in everything
    conversation = (await client.get(f"{BASE}/conversations/{conversation_id}")).json()["data"]
    assert MARK not in json.dumps(conversation) and checkpoint not in json.dumps(conversation)
    # The wrap-up announces what is ready, never the diff.
    (summary_event,) = event(events, "autonomy_summary")
    assert summary_event["data"] == {
        "grant_id": grant["id"], "counts": {"plans_applied": 1, "lines_used": 2, "fallbacks": 0},
        "nodes": [{"node_id": 1, "diff_available": True}],
    }
    assert engine_.order == ["snapshot", "apply", "export"]


@pytest.mark.asyncio
async def test_one_snapshot_per_node_per_grant(client, auto_console):
    service, engine_ = auto_console, auto_console.engine
    grant, conversation_id = await grant_on(client)

    await console_turn(client, service, conversation_id, configure_call(lines=["interface Loopback9"]),
                       configure_call(lines=["interface Loopback10"]))
    await console_turn(client, service, conversation_id, configure_call(lines=["interface Loopback11"]),
                       configure_call(node_id=2, lines=["interface Loopback12"]))

    assert [entry["node_id"] for entry in engine_.snapshots] == [1, 2]
    assert len(engine_.calls) == 4
    assert service._grants[grant["id"]].lines_used == 4


@pytest.mark.asyncio
async def test_a_node_replaced_under_its_id_gets_a_new_snapshot(client, auto_console, labs):
    service, engine_ = auto_console, auto_console.engine
    _grant, conversation_id = await grant_on(client)
    await console_turn(client, service, conversation_id, configure_call())

    def replace(document):
        document["nodes"]["1"]["extras"]["uuid"] = "u-new"

    rewrite(labs, replace)
    await console_turn(client, service, conversation_id, configure_call(lines=["interface Loopback20"]))

    assert [entry["node_id"] for entry in engine_.snapshots] == [1, 1]


@pytest.mark.asyncio
async def test_a_profile_without_a_snapshot_lets_the_change_go_ahead_with_none(client, auto_console, monkeypatch):
    service, engine_ = auto_console, auto_console.engine
    text = (SHIPPED / "ios.yml").read_text()
    bare = load_profile_text(re.sub(r"(?ms)^snapshot:.*?(?=^# A ping)", "", text), source="ios.yml")
    monkeypatch.setattr(console_profiles, "profile_for_node", lambda node: bare)
    grant, conversation_id = await grant_on(client)

    await console_turn(client, service, conversation_id, configure_call())

    result = data_of(results(service)[0])
    assert (result["status"], result["snapshot"]) == ("applied", "none")
    assert engine_.snapshots == [] and len(engine_.calls) == 1
    summary = (await client.get(f"{BASE}/autonomy/{grant['id']}/summary")).json()["data"]
    (node,) = summary["nodes"]
    assert node["snapshot"] == "none" and node["diff"]["status"] == "unavailable"
    assert node["diff"]["reason"] == "no_snapshot" and node["restore"] == {"available": False, "reason": "no_snapshot"}


@pytest.mark.parametrize("failure", ["export_failed", "export_truncated", "checkpoint_failed", "refused"])
@pytest.mark.asyncio
async def test_a_failed_snapshot_refuses_the_change_and_types_nothing(client, auto_console, audit_events, failure):
    service, engine_ = auto_console, auto_console.engine
    if failure == "refused":
        engine_.snapshot_refusal = "console_in_use"
    elif failure == "checkpoint_failed":
        engine_.checkpoint_ok = False
    else:
        engine_.snapshot_status, engine_.snapshot_reason = "failed", failure
    grant, conversation_id = await grant_on(client)

    _turn, events = await console_turn(client, service, conversation_id, use(cfg(), cfg(node_id=2)))

    first = data_of(results(service)[0])
    assert (first["status"], first["autonomy"]["reason"]) == ("awaiting_approval", "snapshot_failed")
    assert first["snapshot"] == "failed"
    assert engine_.calls == []  # nothing typed, on either node
    record = service._grants[grant["id"]]
    assert record.live and (record.plans_applied, record.lines_used) == (0, 0)
    # The turn stops applying: the second request stays a card without a snapshot attempt.
    assert data_of(results(service)[1])["autonomy"]["reason"] == "halted"
    assert [entry["node_id"] for entry in engine_.snapshots] == [1]
    assert any(entry["data"]["reason"] == "snapshot_failed" for entry in event(events, "notice"))
    plan = service._plans[first["plan_id"]]
    assert plan.status == "proposed" and plan.autonomy_reason == "snapshot_failed"
    await service.settle()
    (audit,) = events_named(audit_events, "assistant.snapshot")
    assert audit.detail["outcome"] == "failed" and audit.outcome == "failed"
    expected = {"refused": "console_in_use", "checkpoint_failed": "checkpoint_failed"}.get(failure, failure)
    assert record.snapshots[1].reason == expected


@pytest.mark.asyncio
async def test_a_failed_snapshot_is_tried_again_on_the_next_change(client, auto_console):
    service, engine_ = auto_console, auto_console.engine
    engine_.snapshot_status, engine_.snapshot_reason = "failed", "export_failed"
    grant, conversation_id = await grant_on(client)
    await console_turn(client, service, conversation_id, configure_call())
    engine_.snapshot_status, engine_.snapshot_reason = "taken", None

    await console_turn(client, service, conversation_id, configure_call())

    assert len(engine_.snapshots) == 2 and len(engine_.calls) == 1
    assert service._grants[grant["id"]].snapshots[1].status == "taken"


@pytest.mark.asyncio
async def test_the_line_budget_is_counted_before_anything_is_typed(client, auto_console):
    service, engine_ = auto_console, auto_console.engine
    grant, conversation_id = await grant_on(client, max_config_lines=3)

    await console_turn(client, service, conversation_id, use(cfg(lines=["interface Loopback9", "shutdown"]),
                                                             cfg(lines=["interface Loopback10", "shutdown"])))

    first, second = (data_of(result) for result in results(service))
    assert first["status"] == "applied" and first["autonomy"]["budget"]["lines_left"] == 1
    assert (second["status"], second["autonomy"]["reason"]) == ("awaiting_approval", "budget_exhausted")
    assert len(engine_.calls) == 1 and len(engine_.snapshots) == 1
    record = service._grants[grant["id"]]
    assert record.state == "exhausted" and record.lines_used == 2


@pytest.mark.asyncio
async def test_lines_are_given_back_when_nothing_was_typed(client, auto_console):
    service, engine_ = auto_console, auto_console.engine
    engine_.refusal = "console_in_use"
    grant, conversation_id = await grant_on(client, max_config_lines=5)

    await console_turn(client, service, conversation_id, configure_call())

    result = data_of(results(service)[0])
    assert (result["status"], result["autonomy"]["reason"]) == ("awaiting_approval", "console_in_use")
    record = service._grants[grant["id"]]
    assert (record.plans_applied, record.lines_used) == (0, 0)
    assert service._plans[result["plan_id"]].status == "proposed"


@pytest.mark.asyncio
async def test_console_access_turned_off_after_the_request_keeps_a_card(client, auto_console, monkeypatch):
    service, engine_ = auto_console, auto_console.engine
    original = engine_.read_console

    def switch_off(**kwargs):
        # The request reads the device's console once: the switch goes off right after.
        monkeypatch.setattr(get_settings(), "LAB_ASSISTANT_CONSOLE_ENABLED", False)
        return original(**kwargs)

    engine_.read_console = switch_off
    _grant, conversation_id = await grant_on(client)

    await console_turn(client, service, conversation_id, configure_call())

    result = data_of(results(service)[0])
    assert (result["status"], result["autonomy"]["reason"]) == ("awaiting_approval", "console_disabled")
    assert engine_.snapshots == [] and engine_.calls == []


@pytest.mark.asyncio
async def test_stop_right_before_the_console_write_types_nothing(client, auto_console, monkeypatch):
    service, engine_ = auto_console, auto_console.engine
    grant, conversation_id = await grant_on(client)
    record = service._grants[grant["id"]]
    original = service_module._binding_problem

    def stop_inside_the_apply(plan, data):
        # The apply's own binding check runs after the snapshot and every gate check: Stop lands here.
        if plan.kind == "console_config":
            service._end_grant(record, "stopped", "stopped")
        return original(plan, data)

    monkeypatch.setattr(service_module, "_binding_problem", stop_inside_the_apply)

    await console_turn(client, service, conversation_id, configure_call())

    result = data_of(results(service)[0])
    assert (result["status"], result["autonomy"]["reason"]) == ("awaiting_approval", "autonomy_stopped")
    assert engine_.order == ["snapshot"] and engine_.calls == []
    assert (record.plans_applied, record.lines_used) == (0, 0)


@pytest.mark.asyncio
async def test_stop_during_the_snapshot_cancels_it_and_types_nothing(client, auto_console):
    service, engine_ = auto_console, auto_console.engine
    engine_.snapshot_gate = asyncio.Event()
    grant, conversation_id = await grant_on(client)
    service.script.steps[:] = [configure_call(), say("x")]
    response = await client.post(f"{BASE}/turns", json={
        "message": "go", "lab": "team/existing.json", "mode": "autonomous", "conversation_id": conversation_id,
    })
    turn_ = service._turns[response.json()["data"]["id"]]
    await until(lambda: engine_.snapshots)
    assert service._grants[grant["id"]].active_run[2] == "snap-1"

    stopped = await client.post(f"{BASE}/autonomy/{grant['id']}/stop")

    assert stopped.status_code == 200 and engine_.cancelled == ["snap-1"]
    await asyncio.wait({turn_.task}, timeout=5)
    await service.settle()
    assert engine_.calls == [] and turn_.status == "cancelled"
    assert service._grants[grant["id"]].active_run is None


@pytest.mark.asyncio
async def test_stop_during_a_console_run_cancels_it_by_its_id(client, auto_console):
    service, engine_ = auto_console, auto_console.engine
    engine_.gate = asyncio.Event()
    engine_.status = "failed"  # the engine discards and reports the cancelled run as failed
    grant, conversation_id = await grant_on(client)
    service.script.steps[:] = [configure_call(), say("x")]
    response = await client.post(f"{BASE}/turns", json={
        "message": "go", "lab": "team/existing.json", "mode": "autonomous", "conversation_id": conversation_id,
    })
    turn_ = service._turns[response.json()["data"]["id"]]
    await until(lambda: engine_.calls)
    record = service._grants[grant["id"]]
    assert record.active_run[2] == "run-1"

    await client.post(f"{BASE}/autonomy/{grant['id']}/stop")

    assert engine_.cancelled == ["run-1"]
    await asyncio.wait({turn_.task}, timeout=5)
    await service.settle()
    assert record.active_run is None and record.state == "stopped"
    # No wrap-up export after Stop.
    assert "export" not in engine_.order


@pytest.mark.asyncio
async def test_switching_autonomous_mode_off_cancels_the_running_console_run(client, auto_console, monkeypatch):
    service, engine_ = auto_console, auto_console.engine
    engine_.gate = asyncio.Event()
    engine_.status = "failed"
    grant, conversation_id = await grant_on(client)
    service.script.steps[:] = [configure_call(), say("x")]
    response = await client.post(f"{BASE}/turns", json={
        "message": "go", "lab": "team/existing.json", "mode": "autonomous", "conversation_id": conversation_id,
    })
    turn_ = service._turns[response.json()["data"]["id"]]
    await until(lambda: engine_.calls)

    monkeypatch.setattr(get_settings(), "LAB_ASSISTANT_AUTONOMOUS_ENABLED", False)
    assert service.end_disabled_grants() == 1

    assert engine_.cancelled == ["run-1"]
    await asyncio.wait({turn_.task}, timeout=5)
    await service.settle()
    assert service._grants[grant["id"]].end_reason == "autonomy_disabled"


@pytest.mark.asyncio
async def test_the_users_own_approval_of_a_card_is_not_held_by_stop(client, auto_console):
    service, engine_ = auto_console, auto_console.engine
    engine_.snapshot_status, engine_.snapshot_reason = "failed", "export_failed"
    grant, conversation_id = await grant_on(client)
    await console_turn(client, service, conversation_id, configure_call())
    card = data_of(results(service)[0])
    assert card["autonomy"]["reason"] == "snapshot_failed"
    await client.post(f"{BASE}/autonomy/{grant['id']}/stop")

    applied = await client.post(f"{BASE}/plans/{card['plan_id']}/apply")

    assert applied.status_code == 200, applied.text
    assert len(engine_.calls) == 1 and engine_.calls[0]["lines"] == LINES
    plan = service._plans[card["plan_id"]]
    assert (plan.applied_by, plan.actor) == ("user", "user")
    # A user's approval never counts against the session's budget.
    assert service._grants[grant["id"]].lines_used == 0


@pytest.mark.asyncio
async def test_the_summary_lists_each_node_with_its_diff_and_restore(client, auto_console):
    service, engine_ = auto_console, auto_console.engine
    grant, conversation_id = await grant_on(client)
    await console_turn(client, service, conversation_id, configure_call(save=True))

    summary = (await client.get(f"{BASE}/autonomy/{grant['id']}/summary")).json()["data"]

    (node,) = summary["nodes"]
    assert set(node) == {"node_id", "name", "profile_id", "snapshot", "reason", "taken_at", "checkpoint",
                         "checkpoint_file", "saved_during_run", "diff", "restore"}
    assert (node["node_id"], node["name"], node["profile_id"], node["snapshot"]) == (1, "R1", "ios", "taken")
    assert node["checkpoint"] is True and NAME_RE.fullmatch(node["checkpoint_file"])
    assert node["saved_during_run"] is True
    assert node["diff"]["status"] == "ok" and (node["diff"]["added"], node["diff"]["removed"]) == (2, 0)
    assert "+interface Loopback9" in node["diff"]["unified"] and node["diff"]["truncated"] is False
    assert node["restore"] == {"available": True, "reason": None}
    # Two lines and the save, which counts as one more.
    assert summary["counts"]["lines_used"] == 3


@pytest.mark.asyncio
async def test_refresh_exports_again_and_reports_each_nodes_problem(client, auto_console, monkeypatch):
    service, engine_ = auto_console, auto_console.engine
    grant, conversation_id = await grant_on(client)
    await console_turn(client, service, conversation_id, configure_call())
    engine_.config = engine_.config.replace("end\n", "interface Loopback99\nend\n")

    refreshed = await client.post(f"{BASE}/autonomy/{grant['id']}/summary/refresh")

    assert refreshed.status_code == 200
    (node,) = refreshed.json()["data"]["nodes"]
    assert "+interface Loopback99" in node["diff"]["unified"] and node["diff"]["added"] == 3
    engine_.export_reason = "console_in_use"
    (node,) = (await client.post(f"{BASE}/autonomy/{grant['id']}/summary/refresh")).json()["data"]["nodes"]
    assert (node["diff"]["status"], node["diff"]["reason"]) == ("unavailable", "console_in_use")

    async def stopped(runtime, lab_id, node_ids):
        return {node_id: {"state": "stopped"} for node_id in node_ids}

    monkeypatch.setattr(lab_operations, "_snapshot", stopped)
    (node,) = (await client.post(f"{BASE}/autonomy/{grant['id']}/summary/refresh")).json()["data"]["nodes"]
    assert (node["diff"]["status"], node["diff"]["reason"]) == ("unavailable", "node_not_running")
    engine_.busy_users.add("alice")
    busy = await client.post(f"{BASE}/autonomy/{grant['id']}/summary/refresh")
    assert (busy.status_code, busy.json()["reason"]) == (409, "run_in_progress")


@pytest.mark.asyncio
async def test_a_diff_of_a_long_change_is_truncated():
    before = "\n".join(f"line {index}" for index in range(10)) + "\n"
    after = before + "\n".join(f"added {index} " + "x" * 40 for index in range(900)) + "\n"
    diff = autonomy.config_diff(before, after)
    assert diff["truncated"] is True and diff["added"] == 900 and diff["removed"] == 0
    assert len(diff["unified"].split("\n")) <= autonomy.DIFF_MAX_LINES
    assert len(diff["unified"]) <= autonomy.DIFF_MAX_CHARS
    ignored = autonomy.config_diff("! Last configuration change at 1\nx\n", "! Last configuration change at 2\nx\n",
                                   ("^! Last configuration change.*$",))
    assert ignored == {"unified": "", "added": 0, "removed": 0, "truncated": False}


# -- restore ------------------------------------------------------------------------------------------


async def taken_grant(client, service):
    grant, conversation_id = await grant_on(client)
    await console_turn(client, service, conversation_id, configure_call())
    return grant, conversation_id


async def ask_restore(client, grant_id, node_id=1):
    return await client.post(f"{BASE}/autonomy/{grant_id}/nodes/{node_id}/restore")


@pytest.mark.asyncio
async def test_a_restore_is_a_plan_that_needs_a_second_confirmation(client, auto_console, audit_events):
    service, engine_ = auto_console, auto_console.engine
    grant, _conversation_id = await taken_grant(client, service)
    checkpoint = engine_.snapshots[0]["checkpoint"]

    created = await ask_restore(client, grant["id"])

    assert created.status_code == 201, created.text
    plan = created.json()["data"]["plan"]
    assert (plan["kind"], plan["status"], plan["confirm_required"], plan["review"]) == (
        "console_restore", "proposed", True, True)
    assert plan["applied_by"] is None and plan["id"] not in service._grants[grant["id"]].plan_ids
    assert plan["design"] == {"node_id": 1} and checkpoint in plan["preview"]["text"]
    refused = await client.post(f"{BASE}/plans/{plan['id']}/apply")
    assert (refused.status_code, refused.json()["reason"]) == (409, "confirm_required")
    assert engine_.restores == []

    applied = await client.post(f"{BASE}/plans/{plan['id']}/apply", json={
        "confirm": True, "revision": plan["lab"]["revision"], "binding_version": plan["binding_version"],
    })

    assert applied.status_code == 200, applied.text
    result = applied.json()["data"]["console_restore"]
    assert result["status"] == "restored" and result["saved"] is False
    assert result["remaining_diff"] == {"unified": "", "added": 0, "removed": 0, "truncated": False}
    (restored,) = engine_.restores
    assert restored["checkpoint"] == checkpoint and restored["user"] == "alice"
    assert restored["snapshot_host"] == "R1"
    view = (await client.get(f"{BASE}/plans/{plan['id']}")).json()["data"]
    assert view["status"] == "applied" and view["applied_by"] == "user"
    replay = await client.post(f"{BASE}/plans/{plan['id']}/apply", json={"confirm": True})
    assert replay.json()["data"]["replayed"] is True and len(engine_.restores) == 1
    await service.settle()
    (audit,) = [entry for entry in events_named(audit_events, "assistant.apply")
                if entry.detail["kind"] == "console_restore"]
    assert audit.detail["approval"] == "plan_confirmed" and checkpoint not in json.dumps(audit.detail)


@pytest.mark.asyncio
async def test_a_restore_left_with_differences_reports_them(client, auto_console):
    service, engine_ = auto_console, auto_console.engine
    grant, _conversation_id = await taken_grant(client, service)
    engine_.saved_text.clear()  # the device no longer has what was saved: the restore leaves the lines
    plan = (await ask_restore(client, grant["id"])).json()["data"]["plan"]

    applied = await client.post(f"{BASE}/plans/{plan['id']}/apply", json={"confirm": True})

    remaining = applied.json()["data"]["console_restore"]["remaining_diff"]
    assert remaining["added"] == 2 and "+interface Loopback9" in remaining["unified"]


@pytest.mark.asyncio
async def test_a_failed_restore_is_stored_failed(client, auto_console):
    service, engine_ = auto_console, auto_console.engine
    grant, _conversation_id = await taken_grant(client, service)
    engine_.restore_status = "failed"
    plan = (await ask_restore(client, grant["id"])).json()["data"]["plan"]

    applied = await client.post(f"{BASE}/plans/{plan['id']}/apply", json={"confirm": True})

    assert (applied.status_code, applied.json()["reason"]) == (409, "restore_failed")
    assert service._plans[plan["id"]].status == "failed"


@pytest.mark.asyncio
async def test_restore_refusals(client, auto_console, monkeypatch, who):
    service, engine_ = auto_console, auto_console.engine
    grant, conversation_id = await taken_grant(client, service)

    missing = await ask_restore(client, grant["id"], node_id=2)
    assert (missing.status_code, missing.json()["reason"]) == (404, "no_snapshot")
    assert (await ask_restore(client, "f" * 32)).status_code == 404

    record = service._grants[grant["id"]]
    checkpoint, record.snapshots[1].checkpoint = record.snapshots[1].checkpoint, None
    unrestorable = await ask_restore(client, grant["id"])
    assert (unrestorable.status_code, unrestorable.json()["reason"]) == (409, "snapshot_unrestorable")
    record.snapshots[1].checkpoint = checkpoint

    monkeypatch.setattr(get_settings(), "LAB_ASSISTANT_CONSOLE_ENABLED", False)
    disabled = await ask_restore(client, grant["id"])
    assert (disabled.status_code, disabled.json()["reason"]) == (403, "console_disabled")
    monkeypatch.setattr(get_settings(), "LAB_ASSISTANT_CONSOLE_ENABLED", True)

    monkeypatch.setattr(get_settings(), "LAB_ASSISTANT_REVIEW_ROLES", ["admin"])
    not_allowed = await ask_restore(client, grant["id"])
    assert (not_allowed.status_code, not_allowed.json()["reason"]) == (403, "mode_not_allowed")
    monkeypatch.setattr(get_settings(), "LAB_ASSISTANT_REVIEW_ROLES", ["admin", "user"])
    # The Autonomous setting is not needed to restore: only the Review role.
    monkeypatch.setattr(get_settings(), "LAB_ASSISTANT_AUTONOMOUS_ENABLED", False)

    async def stopped(runtime, lab_id, node_ids):
        return {node_id: {"state": "stopped"} for node_id in node_ids}

    with monkeypatch.context() as patch:
        patch.setattr(lab_operations, "_snapshot", stopped)
        not_running = await ask_restore(client, grant["id"])
        assert (not_running.status_code, not_running.json()["reason"]) == (409, "node_not_running")

    created = [await ask_restore(client, grant["id"]) for _ in range(service_module.MAX_OPEN_PLANS + 1)]
    assert [response.status_code for response in created].count(201) == service_module.MAX_OPEN_PLANS
    assert (created[-1].status_code, created[-1].json()["reason"]) == (409, "too_many_plans")

    who["user"] = ALICE.model_copy(update={"username": "bob"})
    assert (await ask_restore(client, grant["id"])).status_code == 404


@pytest.mark.asyncio
async def test_a_restore_goes_stale_when_its_binding_changes(client, auto_console, labs):
    service, engine_ = auto_console, auto_console.engine
    grant, conversation_id = await taken_grant(client, service)
    renamed = (await ask_restore(client, grant["id"])).json()["data"]["plan"]
    replaced = (await ask_restore(client, grant["id"])).json()["data"]["plan"]

    def rename(document):
        document["nodes"]["1"]["name"] = "R1-new"

    rewrite(labs, rename)
    stale = await client.post(f"{BASE}/plans/{renamed['id']}/apply", json={"confirm": True})
    assert (stale.status_code, stale.json()["reason"]) == (409, "plan_stale")
    rewrite(labs, lambda document: document["nodes"]["1"].update(name="R1"))
    # A new snapshot of the node (another time, another file) is another snapshot.
    service._grants[grant["id"]].snapshots[1].taken_at += 1
    stale = await client.post(f"{BASE}/plans/{replaced['id']}/apply", json={"confirm": True})
    assert (stale.status_code, stale.json()["reason"]) == (409, "plan_stale")
    assert engine_.restores == []


@pytest.mark.asyncio
async def test_a_restore_after_the_session_ended_still_works_and_a_restart_forgets_it(
    client, auto_console, make_service,
):
    service = auto_console
    grant, _conversation_id = await taken_grant(client, service)
    await client.post(f"{BASE}/autonomy/{grant['id']}/stop")

    assert (await ask_restore(client, grant["id"])).status_code == 201

    # A restart: a new service instance serves the routes, with no grant and no snapshot.
    fresh = make_service()
    gone = await ask_restore(client, grant["id"])
    assert (gone.status_code, gone.json()["reason"]) == (404, "not_found")
    assert fresh._grants == {}


@pytest.mark.asyncio
async def test_an_ended_grant_audits_how_many_nodes_it_snapshotted(client, auto_console, audit_events):
    service = auto_console
    grant, _conversation_id = await taken_grant(client, service)

    await client.post(f"{BASE}/autonomy/{grant['id']}/stop")

    await service.settle()
    (end,) = events_named(audit_events, "assistant.autonomy.end")
    assert end.detail["nodes_snapshotted"] == 1 and end.detail["lines_used"] == 2


@pytest.mark.asyncio
async def test_status_and_prompt_say_console_changes_apply_after_a_snapshot(client, auto_console):
    service = auto_console
    tools = (await client.get(f"{BASE}/status")).json()["data"]["tools"]
    assert tools["autonomy"]["console_config"] is True
    _grant, conversation_id = await grant_on(client)
    await console_turn(client, service, conversation_id)
    system = service.script.calls[-1]["messages"][0]["content"]
    assert "Console configuration (autonomous mode)" in system
    assert "first saved the node's configuration" in system
    assert "only if the user approves" not in system
    assert "Console configuration requests are applied too" in system
    review = agent._system_prompt(True, agent.MODE_REVIEW, True)
    assert "Console configuration (review mode)" in review and "only if the user approves" in review


# -- through the real engine ------------------------------------------------------------------------------


@pytest.fixture
def real_auto(config_env, monkeypatch):
    """The assistant service over the real console engine and a console stand-in, with an Autonomous grant for
    the stand-in's lab (the account check reads no database here: it answers with the administrator)."""
    from app.services.lab_assistant import Conversation, LabAssistantService, Turn

    settings = get_settings()
    for name, value in (
        ("LAB_ASSISTANT_ENABLED", True), ("LAB_ASSISTANT_BASE_URL", "http://model.test/v1"),
        ("LAB_ASSISTANT_MODEL", "m"), ("LAB_ASSISTANT_CONSOLE_ENABLED", True), ("LAB_ASSISTANT_TOOLS_ENABLED", True),
        ("LAB_ASSISTANT_AUTONOMOUS_ENABLED", True), ("LAB_ASSISTANT_AUTONOMOUS_ROLES", ["admin"]),
        ("LAB_ASSISTANT_REVIEW_ROLES", ["admin"]),
    ):
        monkeypatch.setattr(settings, name, value)

    async def make(fake, **kwargs):
        import time

        env = await config_env(fake, **kwargs)
        monkeypatch.setattr(lcc, "get_console_command_service", lambda: env.service)
        data = json.loads(Path(env.lab_file).read_text())
        data.update(networks={}, links=[], schema_version=2)
        Path(env.lab_file).write_text(json.dumps(data))

        async def no_db():
            yield None

        service = LabAssistantService(open_db=no_db)

        async def fresh(username):
            return ADMIN

        service._fresh_user = fresh
        now = time.time()
        lab = Path(env.lab_file).name
        conversation = Conversation(id="c" * 32, user=ADMIN.username, lab=lab, created_at=now, updated_at=now)
        service._conversations[conversation.id] = conversation
        grant = autonomy.AutonomyGrant(
            id="g" * 32, user=ADMIN.username, conversation_id=conversation.id, lab_path=lab, lab_id=LAB_ID,
            created_at=now, expires_at=now + 600, duration_s=600, max_plans=10, max_config_lines=50,
            console_config=True,
        )
        service._grants[grant.id] = grant
        turn_ = Turn(id="t" * 32, principal=ADMIN, conversation_id=conversation.id, lab=lab, credential=None,
                     created_at=now, mode=agent.MODE_AUTONOMOUS, grant_id=grant.id)
        service._turns[turn_.id] = turn_
        grant.turn_id = turn_.id
        return env, service, conversation, turn_, grant

    return make


async def auto_plan(service, conversation, turn_, lines):
    plan = await service._create_review_plan(turn_, conversation, "apply_console_config",
                                             {"node_id": NODE_ID, "lines": lines})
    turn_.plan_ids.append(plan.id)
    return plan


@pytest.mark.usefixtures("quick_nudge")
@pytest.mark.asyncio
async def test_real_engine_snapshot_then_change_then_diff_then_restore_on_ios(real_auto):
    device = CheckpointIol()
    device.config_lines = ["interface Loopback1"]
    env, service, conversation, turn_, grant = await real_auto(device)
    plan = await auto_plan(service, conversation, turn_, ["hostname R9", "interface Loopback77"])

    outcome = await service._autonomy_apply(turn_, plan)

    assert (outcome["status"], outcome["snapshot"]) == ("applied", "taken"), outcome
    snapshot_ = grant.snapshots[NODE_ID]
    assert NAME_RE.fullmatch(snapshot_.checkpoint) and device.files[snapshot_.checkpoint] == ("Router", ["interface Loopback1"])
    assert snapshot_.host == "Router" and "$9$" not in snapshot_.export_text
    copy = device.submitted.index(f"copy running-config unix:{snapshot_.checkpoint}")
    assert copy < device.submitted.index("hostname R9")  # the snapshot came first
    assert device.hostname == "R9" and "interface Loopback77" in device.config_lines

    await service.autonomy_wrap_up(turn_)

    (node,) = autonomy.summary(grant, service._plans, 0)["nodes"]
    assert node["diff"]["status"] == "ok" and "+interface Loopback77" in node["diff"]["unified"]
    assert "-hostname Router" in node["diff"]["unified"] and "+hostname R9" in node["diff"]["unified"]
    assert "$9$" not in node["diff"]["unified"] and "Current configuration" not in node["diff"]["unified"]

    created = await service.create_restore_plan(ADMIN, grant.id, NODE_ID)
    restore_plan = service._plans[created["plan"]["id"]]
    with pytest.raises(service_module.AssistantRefusal) as refused:
        await service.apply_plan(ADMIN, restore_plan.id, request=None, db=None)
    assert (refused.value.status, refused.value.reason) == (409, "confirm_required")
    assert not any(line.startswith("configure replace") for line in device.submitted)
    status, body = await service.apply_plan(ADMIN, restore_plan.id, request=None, db=None, confirm=True)

    assert status == 200, body
    result = body["console_restore"]
    assert result["status"] == "restored" and result["remaining_diff"]["added"] == 0
    assert result["remaining_diff"]["removed"] == 0
    assert device.hostname == "Router" and device.config_lines == ["interface Loopback1"]
    assert "write memory" not in device.submitted
    await env.settled()


@pytest.mark.asyncio
async def test_real_engine_vyos_snapshot_change_and_restore(real_auto):
    device = CheckpointVyos()
    device.committed = ["set interfaces dummy dum1"]
    env, service, conversation, turn_, grant = await real_auto(device, template="vyos", node_type="qemu")
    plan = await auto_plan(service, conversation, turn_, ["set interfaces dummy dum77"])

    outcome = await service._autonomy_apply(turn_, plan)

    assert outcome["status"] == "applied", outcome
    checkpoint = grant.snapshots[NODE_ID].checkpoint
    assert device.files[checkpoint]["mode"] == 0o640 and "set interfaces dummy dum77" in device.committed
    created = await service.create_restore_plan(ADMIN, grant.id, NODE_ID)
    status, body = await service.apply_plan(ADMIN, created["plan"]["id"], request=None, db=None, confirm=True)
    assert status == 200 and body["console_restore"]["status"] == "restored", body
    assert device.committed == ["set interfaces dummy dum1"]
    await env.settled()


@pytest.mark.usefixtures("quick_nudge")
@pytest.mark.asyncio
@pytest.mark.parametrize("platform", ["ios", "vyos"])
async def test_real_engine_the_restore_plan_says_what_happens_to_the_startup_configuration(real_auto, platform):
    """#602: on IOS and VyOS the plan's ``startup_note`` explains the effect on startup configuration and says
    when the session saved the node."""
    if platform == "ios":
        device = CheckpointIol()
        env, service, conversation, turn_, grant = await real_auto(device)
        line = "interface Loopback77"
    else:
        device = CheckpointVyos()
        env, service, conversation, turn_, grant = await real_auto(device, template="vyos", node_type="qemu")
        line = "set interfaces dummy dum77"
    plan = await auto_plan(service, conversation, turn_, [line])
    assert (await service._autonomy_apply(turn_, plan))["status"] == "applied"

    # Not saved by the session: the general note, which covers a save the plan cannot see.
    plan_view = (await service.create_restore_plan(ADMIN, grant.id, NODE_ID))["plan"]
    general = plan_view["preview"]["diff"]["startup_note"]
    assert general.startswith("A restore does not touch the startup configuration. If this session saved r1, ")
    assert "a reload brings back the last saved configuration" in general
    assert "A save after the restore saves the restored running configuration" in general
    assert "may differ from the original startup configuration" in general
    assert "snapshot covers only the running configuration" in general
    assert general not in plan_view["preview"]["text"]
    assert "nothing is saved to the startup configuration" in plan_view["preview"]["text"]
    assert plan_view["preview"]["diff"]["save"] is False

    # Saved by the session: the note says so, and the restore still saves nothing.
    saved = await service._create_review_plan(turn_, conversation, "save_node_config", {"node_id": NODE_ID})
    turn_.plan_ids.append(saved.id)
    assert (await service._autonomy_apply(turn_, saved))["status"] == "applied"
    assert saved.result["saved"] is True
    plan_view = (await service.create_restore_plan(ADMIN, grant.id, NODE_ID))["plan"]
    note = plan_view["preview"]["diff"]["startup_note"]
    assert note.startswith("A restore does not touch the startup configuration. This session saved r1. "
                           "A reload brings back the last saved configuration, which may be the result of an "
                           "earlier restore.")
    assert "may differ from the original startup configuration" in note
    assert note not in plan_view["preview"]["text"]
    assert plan_view["preview"]["diff"]["save"] is False
    await env.settled()


@pytest.mark.usefixtures("quick_nudge")
@pytest.mark.asyncio
async def test_real_engine_second_restore_keeps_the_configuration_saved_after_the_first_restore(real_auto):
    device = CheckpointIol()
    original = ["interface Loopback1"]
    device.config_lines = list(original)
    env, service, conversation, turn_, grant = await real_auto(device)
    changed = await auto_plan(service, conversation, turn_, ["interface Loopback77"])
    assert (await service._autonomy_apply(turn_, changed))["status"] == "applied"

    first_save = await service._create_review_plan(turn_, conversation, "save_node_config", {"node_id": NODE_ID})
    turn_.plan_ids.append(first_save.id)
    assert (await service._autonomy_apply(turn_, first_save))["status"] == "applied"
    assert device.saved == [*original, "interface Loopback77"]

    first_restore = (await service.create_restore_plan(ADMIN, grant.id, NODE_ID))["plan"]
    status, body = await service.apply_plan(ADMIN, first_restore["id"], request=None, db=None, confirm=True)
    assert status == 200 and body["console_restore"]["status"] == "restored", body
    assert device.config_lines == original
    assert device.saved == [*original, "interface Loopback77"]

    second_save = await service._create_review_plan(turn_, conversation, "save_node_config", {"node_id": NODE_ID})
    turn_.plan_ids.append(second_save.id)
    assert (await service._autonomy_apply(turn_, second_save))["status"] == "applied"
    assert device.saved == original

    second_restore = (await service.create_restore_plan(ADMIN, grant.id, NODE_ID))["plan"]
    note = second_restore["preview"]["diff"]["startup_note"]
    assert "A reload brings back the last saved configuration, which may be the result of an earlier restore." in note
    status, body = await service.apply_plan(ADMIN, second_restore["id"], request=None, db=None, confirm=True)
    assert status == 200 and body["console_restore"]["status"] == "restored", body
    assert device.config_lines == device.saved == original
    assert device.submitted.count("write memory") == 2
    await env.settled()


@pytest.mark.asyncio
async def test_real_engine_a_failed_checkpoint_types_no_configuration_line(real_auto):
    device = CheckpointIol()
    device.copy_fails = True
    env, service, conversation, turn_, grant = await real_auto(device)
    plan = await auto_plan(service, conversation, turn_, ["interface Loopback77"])

    outcome = await service._autonomy_apply(turn_, plan)

    assert (outcome["status"], outcome["reason"], outcome["snapshot"]) == ("awaiting_approval", "snapshot_failed",
                                                                          "failed")
    assert "configure terminal" not in device.submitted and device.config_lines == []
    assert grant.snapshots[NODE_ID].reason == "checkpoint_failed" and grant.lines_used == 0
    await env.settled()


@pytest.mark.asyncio
async def test_real_engine_stop_during_a_console_run_discards_and_releases_the_console(real_auto):
    device = CheckpointVyos()
    device.pause["set interfaces dummy dum2"] = 30
    env, service, conversation, turn_, grant = await real_auto(device, template="vyos", node_type="qemu")
    head = ws_hub.head_seq(EVENT_KEY)
    plan = await auto_plan(service, conversation, turn_, ["set interfaces dummy dum1", "set interfaces dummy dum2"])

    task = asyncio.create_task(service._autonomy_apply(turn_, plan))
    assert await until(lambda: "set interfaces dummy dum2" in device.submitted, timeout=10)
    assert grant.active_run is not None

    await service.stop_grant(ADMIN, grant.id)
    outcome = await asyncio.wait_for(task, 20)

    assert outcome["status"] == "failed" and plan.result["reason"] == "cancelled"
    assert plan.result["rolled_back"] is True and plan.result["discarded"] is True
    assert device.pending == [] and device.committed == [] and "exit discard" in device.submitted
    assert grant.active_run is None and not env.service.busy(ADMIN.username)
    await env.settled()
    events = lease_events(head)
    assert [entry["active"] for entry in events][-2:] == [True, False]
    # Stop ended the grant: nothing more is applied, and no wrap-up runs.
    await service.autonomy_wrap_up(turn_)
    assert not [seq for seq, name, _data in turn_.journal if name == "autonomy_summary"]


# -- critic round 1 (#563 part 2) ------------------------------------------------------------------------


class _Probe:
    """Runs a callback once, after the n-th prepare phase of the console engine (the console is signed in and at its
    prompt, and the engine has not started the run yet)."""

    def __init__(self, monkeypatch, nth, action):
        original = lcc._Prepare.run
        self.calls = 0

        async def run(prepare, session, owner, *, shared):
            self.calls += 1
            await original(prepare, session, owner, shared=shared)
            if self.calls == nth:
                result = action()
                if asyncio.iscoroutine(result):
                    await result

        monkeypatch.setattr(lcc._Prepare, "run", run)


@pytest.mark.parametrize("how", ["stop", "switch_off"])
@pytest.mark.asyncio
async def test_real_engine_stop_after_sign_in_before_the_first_line_types_nothing(real_auto, monkeypatch, how):
    device = CheckpointIol()
    device.config_lines = ["interface Loopback1"]
    env, service, conversation, turn_, grant = await real_auto(device)
    plan = await auto_plan(service, conversation, turn_, ["interface Loopback77"])

    def land():
        if how == "stop":
            return service.stop_grant(ADMIN, grant.id)
        monkeypatch.setattr(get_settings(), "LAB_ASSISTANT_AUTONOMOUS_ENABLED", False)
        assert service.end_disabled_grants() == 1

    # The first prepare phase is the snapshot's; the second is the configuration run's.
    _Probe(monkeypatch, 2, land)

    outcome = await service._autonomy_apply(turn_, plan)

    reason = "autonomy_stopped" if how == "stop" else "autonomy_disabled"
    assert (outcome["status"], outcome["reason"]) == ("awaiting_approval", reason), outcome
    assert "interface Loopback77" not in device.submitted and "configure terminal" not in device.submitted
    assert plan.status == "proposed" and plan.autonomy_reason == reason
    assert (grant.plans_applied, grant.lines_used) == (0, 0) and grant.active_run is None
    await env.settled()
    assert not env.service.busy(ADMIN.username)


@pytest.mark.asyncio
async def test_real_engine_stop_while_the_turn_task_waits_on_the_prepare(real_auto, monkeypatch):
    from app.services.lab_assistant import TURN_RUNNING

    device = CheckpointIol()
    env, service, conversation, turn_, grant = await real_auto(device)
    plan = await auto_plan(service, conversation, turn_, ["interface Loopback77"])
    prepared = asyncio.Event()

    async def wait():
        prepared.set()
        await asyncio.sleep(0.3)  # the Stop request is served meanwhile

    _Probe(monkeypatch, 2, wait)
    turn_.status = TURN_RUNNING
    turn_.task = asyncio.create_task(service._autonomy_apply(turn_, plan))
    await prepared.wait()

    await service.stop_grant(ADMIN, grant.id)

    await until(lambda: plan.status not in ("applying",) and not plan.lock.locked(), timeout=20)
    await env.settled()
    assert "interface Loopback77" not in device.submitted
    assert plan.status == "proposed" and plan.autonomy_reason == "autonomy_stopped"


@pytest.mark.parametrize("where", ["export", "destination", "overwrite"])
@pytest.mark.asyncio
async def test_real_engine_stop_during_the_snapshot_backs_out_cleanly(real_auto, where):
    device = CheckpointIol()
    device.config_lines = ["interface Loopback1"]
    if where == "export":
        device.pause["show running-config"] = 1.5
    env, service, conversation, turn_, grant = await real_auto(device)
    plan = await auto_plan(service, conversation, turn_, ["interface Loopback77"])
    if where == "overwrite":
        # Hold the question open: the generated name exists already (names are never reused; a stale file here).
        original = console_profiles.new_snapshot_name
        taken = original()
        device.files[taken] = ("Old", ["old line"])
        import unittest.mock as mock
        patcher = mock.patch.object(console_profiles, "new_snapshot_name", lambda: taken)
        patcher.start()
    task = asyncio.create_task(service._autonomy_apply(turn_, plan))
    try:
        if where == "export":
            await until(lambda: "show running-config" in device.submitted, timeout=10)
            await service.stop_grant(ADMIN, grant.id)
        elif where == "destination":
            await until(lambda: device.mode == "copy_dest", timeout=10)
            await service.stop_grant(ADMIN, grant.id)
        outcome = await asyncio.wait_for(task, 30)
    finally:
        if where == "overwrite":
            patcher.stop()
    await env.settled()

    assert "interface Loopback77" not in device.submitted
    assert device.mode == "privileged" and device.terminal_length == 24 and not env.service.busy(ADMIN.username)
    assert set(device.files) <= {name for name in device.files if NAME_RE.fullmatch(name)}  # no file named "n"
    assert device.overwrites == 0
    if where == "overwrite":
        assert device.files[taken] == ("Old", ["old line"]) and outcome["reason"] == "snapshot_failed"
    else:
        assert outcome["reason"] == "grant_stopped"
    if where == "destination":
        # Backing out answered the question with Enter: our own file was finished, nothing else.
        received = "".join(device.received)
        assert len(device.files) == 1 and "\x03" not in received[received.index("copy running-config"):]


@pytest.mark.asyncio
async def test_a_refused_export_never_clears_the_handle_of_the_running_change(real_auto, monkeypatch):
    device = CheckpointIol()
    device.config_lines = ["interface Loopback1"]
    device.pause["interface Loopback77"] = 1.5
    env, service, conversation, turn_, grant = await real_auto(device)
    plan = await auto_plan(service, conversation, turn_, ["interface Loopback77", "interface Loopback78"])
    original = lab_operations._snapshot

    async def runtime_read_while_the_change_starts(runtime, lab_id, node_ids):
        # The refresh passed its run_in_progress check; the configuration run starts meanwhile.
        await until(lambda: grant.active_run is not None and "interface Loopback77" in device.submitted, timeout=10)
        return await original(runtime, lab_id, node_ids)

    apply_task = asyncio.create_task(service._autonomy_apply(turn_, plan))
    await until(lambda: NODE_ID in grant.snapshots and grant.snapshots[NODE_ID].status == "taken", timeout=10)
    monkeypatch.setattr(lab_operations, "_snapshot", runtime_read_while_the_change_starts)

    await service._export_nodes(grant, ADMIN, [NODE_ID], 10)  # the body of POST .../summary/refresh

    handle = grant.active_run
    assert handle is not None and grant.snapshots[NODE_ID].after_reason == "run_in_progress"
    await service.stop_grant(ADMIN, grant.id)
    await asyncio.wait_for(apply_task, 30)
    await env.settled()
    assert "interface Loopback78" not in device.submitted


@pytest.mark.asyncio
async def test_release_clears_only_its_own_run_handle(real_auto):
    env, service, _conversation, _turn, grant = await real_auto(CheckpointIol())
    first_started, first_release = service._grant_run(grant, "lab.json", LAB_ID, lambda: False)
    second_started, second_release = service._grant_run(grant, "lab.json", LAB_ID, lambda: False)
    first_started("run-a")
    second_started("run-b")
    first_release()
    assert grant.active_run == ("lab.json", LAB_ID, "run-b")
    second_release()
    assert grant.active_run is None
    await env.settled()


@pytest.mark.asyncio
async def test_a_session_opted_into_without_console_access_never_types_configuration(client, auto_console, monkeypatch):
    service, engine_ = auto_console, auto_console.engine
    monkeypatch.setattr(get_settings(), "LAB_ASSISTANT_CONSOLE_ENABLED", False)
    grant, conversation_id = await grant_on(client)
    assert grant["console_config"] is False
    monkeypatch.setattr(get_settings(), "LAB_ASSISTANT_CONSOLE_ENABLED", True)

    await console_turn(client, service, conversation_id, configure_call())

    # The session never offers console configuration, and its rules say it needs Review mode.
    offered = set(service.script.calls[0]["tools"])
    assert not offered & set(agent.CONSOLE_CONFIG_TOOLS)
    system = service.script.calls[0]["messages"][0]["content"]
    assert "console configuration needs Review mode" in system
    assert "Console configuration requests are applied too" not in system
    result = payload(tool_messages(service.script.calls[-1])[0])
    assert result["error"]["reason"] == "not_in_mode"
    assert engine_.snapshots == [] and engine_.calls == []
    view = (await client.get(f"{BASE}/autonomy/{grant['id']}")).json()["data"]
    assert view["console_config"] is False


@pytest.mark.asyncio
async def test_a_session_with_console_access_offers_console_configuration(client, auto_console):
    service = auto_console
    _grant, conversation_id = await grant_on(client)
    await console_turn(client, service, conversation_id)
    assert set(agent.CONSOLE_CONFIG_TOOLS) <= set(service.script.calls[0]["tools"])
    assert "Console configuration requests are applied too" in service.script.calls[0]["messages"][0]["content"]


@pytest.mark.asyncio
async def test_real_engine_the_gate_keeps_console_configuration_a_card_without_the_opt_in(real_auto):
    device = CheckpointIol()
    env, service, conversation, turn_, grant = await real_auto(device)
    grant.console_config = False
    plan = await auto_plan(service, conversation, turn_, ["interface Loopback77"])

    outcome = await service._autonomy_apply(turn_, plan)

    assert (outcome["status"], outcome["reason"]) == ("awaiting_approval", "console_disabled")
    assert device.submitted == [] and grant.snapshots == {}
    await env.settled()


@pytest.mark.usefixtures("quick_nudge")
@pytest.mark.asyncio
async def test_real_engine_restore_after_a_failed_change_that_set_a_host_name(real_auto):
    device = CheckpointIol()
    device.config_lines = ["interface Loopback1"]
    env, service, conversation, turn_, grant = await real_auto(device)
    plan = await auto_plan(service, conversation, turn_, ["hostname R9", "bad command here"])
    outcome = await service._autonomy_apply(turn_, plan)
    assert outcome["status"] == "failed" and device.hostname == "R9"
    assert plan.binding["final_host"] == "R9"

    created = await service.create_restore_plan(ADMIN, grant.id, NODE_ID)
    status, body = await service.apply_plan(ADMIN, created["plan"]["id"], request=None, db=None, confirm=True)

    assert status == 200 and body["console_restore"]["status"] == "restored", body
    assert device.hostname == "Router" and device.config_lines == ["interface Loopback1"]
    await env.settled()


@pytest.mark.asyncio
async def test_a_failed_restore_tells_the_model_no_file_name(real_auto):
    device = CheckpointIol()
    env, service, conversation, turn_, grant = await real_auto(device)
    plan = await auto_plan(service, conversation, turn_, ["interface Loopback77"])
    assert (await service._autonomy_apply(turn_, plan))["status"] == "applied"
    device.files.clear()  # for example, the node was wiped
    created = await service.create_restore_plan(ADMIN, grant.id, NODE_ID)

    status, body = await service.apply_plan(ADMIN, created["plan"]["id"], request=None, db=None, confirm=True)

    assert (status, body["reason"]) == (409, "restore_failed")
    assert not NAME_RE.search(json.dumps(conversation.pending_outcomes) + json.dumps(body))
    assert "Could not open file" in body["message"]
    await env.settled()


@pytest.mark.asyncio
async def test_real_engine_a_vyos_restore_of_a_missing_file_fails(config_env):
    device = CheckpointVyos()
    env = await config_env(device, template="vyos", node_type="qemu")

    result = await restore(env, expected_host="R1", snapshot_host="R1")

    assert (result.status, result.reason) == ("failed", "restore_failed")
    assert "commit" not in device.submitted and device.mode == "op"
    await env.settled()


@pytest.mark.asyncio
async def test_real_engine_the_snapshot_writes_its_console_audit_event(real_auto, audit_events):
    device = CheckpointIol()
    env, service, conversation, turn_, grant = await real_auto(device)
    plan = await auto_plan(service, conversation, turn_, ["interface Loopback77"])

    assert (await service._autonomy_apply(turn_, plan))["status"] == "applied"
    await service.settle()

    snapshots = events_named(audit_events, "console.snapshot")
    assert snapshots and snapshots[0].detail["checkpoint"] is True and snapshots[0].detail["status"] == "taken"
    everything = json.dumps([entry.detail for entry in audit_events])
    assert not NAME_RE.search(everything) and "$9$" not in everything
    await env.settled()


@pytest.mark.parametrize("save,lines,budget,expected", [
    (True, [], 0, "budget_exhausted"),           # a save alone needs a line of budget
    (False, ["interface Loopback9"], 0, "budget_exhausted"),
    (True, [], 1, None),
    (True, ["interface Loopback9"], 1, "budget_exhausted"),  # one line and the save are two
])
@pytest.mark.asyncio
async def test_a_save_counts_as_a_line_and_a_budget_of_zero_types_nothing(client, auto_console, save, lines, budget,
                                                                         expected):
    service, engine_ = auto_console, auto_console.engine
    grant, conversation_id = await grant_on(client, max_config_lines=budget)
    tool = call("save_node_config", node_id=1) if not lines else cfg(lines=lines, save=save)

    await console_turn(client, service, conversation_id, use(tool))

    result = data_of(results(service)[0])
    record = service._grants[grant["id"]]
    if expected is None:
        assert result["status"] == "applied" and record.lines_used == 1 and len(engine_.calls) == 1
    else:
        assert (result["status"], result["autonomy"]["reason"]) == ("awaiting_approval", expected)
        assert engine_.calls == [] and engine_.snapshots == [] and record.lines_used == 0


@pytest.mark.asyncio
async def test_a_node_renamed_since_the_snapshot_cannot_be_restored(client, auto_console, labs):
    service = auto_console
    grant, _conversation_id = await taken_grant(client, service)
    rewrite(labs, lambda document: document["nodes"]["1"].update(name="R1-new"))

    refused = await ask_restore(client, grant["id"])

    assert (refused.status_code, refused.json()["reason"]) == (409, "node_changed")


# -- critic round 2 (#563 part 2) ------------------------------------------------------------------------


@pytest.mark.parametrize("failure", ["line_error", "commit_failed"])
@pytest.mark.asyncio
async def test_real_engine_a_failed_vyos_change_records_no_host_name_it_never_took(real_auto, failure):
    device = CheckpointVyos()
    device.committed = ["set interfaces dummy dum1"]
    env, service, conversation, turn_, grant = await real_auto(device, template="vyos", node_type="qemu")
    if failure == "commit_failed":
        device.commit_fails = True
        lines = ["set system host-name R9", "set interfaces dummy dum6"]
    else:
        lines = ["set system host-name R9", "set bad thing"]
    plan = await auto_plan(service, conversation, turn_, lines)

    outcome = await service._autonomy_apply(turn_, plan)

    device.commit_fails = False
    assert outcome["status"] == "failed" and plan.result["reason"] == failure
    assert device.host == "R1" and device.pending == []
    assert plan.binding["final_host"] == "R1"
    # The next change on the node goes to the same device.
    following = await auto_plan(service, conversation, turn_, ["set interfaces dummy dum77"])
    assert (await service._autonomy_apply(turn_, following))["status"] == "applied"
    assert "set interfaces dummy dum77" in device.committed
    # And the restore puts the snapshot back.
    created = await service.create_restore_plan(ADMIN, grant.id, NODE_ID)
    status, body = await service.apply_plan(ADMIN, created["plan"]["id"], request=None, db=None, confirm=True)
    assert status == 200 and body["console_restore"]["status"] == "restored", body
    assert device.committed == ["set interfaces dummy dum1"] and device.host == "R1"
    await env.settled()


@pytest.mark.asyncio
async def test_real_engine_the_users_next_approval_after_a_failed_vyos_host_name_change(real_auto):
    from app.services.lab_assistant import TURN_SUCCEEDED

    device = CheckpointVyos()
    env, service, conversation, turn_, _grant = await real_auto(device, template="vyos", node_type="qemu")
    turn_.mode = agent.MODE_REVIEW
    plan = await auto_plan(service, conversation, turn_, ["set system host-name R9", "set bad thing"])
    turn_.status = TURN_SUCCEEDED
    status, _body = await service.apply_plan(ADMIN, plan.id, request=None, db=None)
    assert status == 409 and plan.binding["final_host"] == "R1"
    following = await auto_plan(service, conversation, turn_, ["set interfaces dummy dum77"])

    status, body = await service.apply_plan(ADMIN, following.id, request=None, db=None)

    assert status == 200, body
    await env.settled()


@pytest.mark.parametrize("reason", ["account_changed", "autonomy_disabled", "role_not_allowed"])
@pytest.mark.asyncio
async def test_real_engine_no_wrap_up_export_after_the_grant_was_revoked(real_auto, reason):
    device = CheckpointIol()
    env, service, conversation, turn_, grant = await real_auto(device)
    plan = await auto_plan(service, conversation, turn_, ["interface Loopback77"])
    assert (await service._autonomy_apply(turn_, plan))["status"] == "applied"
    await env.settled()
    exports = device.submitted.count("show running-config")
    service._end_grant(grant, "revoked", reason)

    await service.autonomy_wrap_up(turn_)

    await env.settled()
    assert device.submitted.count("show running-config") == exports
    assert not [name for _seq, name, _data in turn_.journal if name == "autonomy_summary"]


async def _hold_the_apply_read(service, grant, monkeypatch, *, change=None):
    """Make the apply body's own lab read (after the snapshot, before the console write) wait for a go."""
    import threading

    original = service._read_lab
    reached, go = threading.Event(), threading.Event()

    def read_lab(scoped):
        if NODE_ID in grant.snapshots and grant.snapshots[NODE_ID].status == "taken" and not reached.is_set():
            reached.set()
            go.wait(10)
            if change is not None:
                change()
        return original(scoped)

    monkeypatch.setattr(service, "_read_lab", read_lab)
    return reached, go


@pytest.mark.asyncio
async def test_real_engine_a_cancelled_turn_gives_the_budget_back_when_nothing_was_typed(real_auto, monkeypatch):
    device = CheckpointIol()
    env, service, conversation, turn_, grant = await real_auto(device)
    plan = await auto_plan(service, conversation, turn_, ["interface Loopback77"])

    def rename():
        data = json.loads(Path(env.lab_file).read_text())
        data["nodes"][str(NODE_ID)]["name"] = "renamed"
        Path(env.lab_file).write_text(json.dumps(data))

    reached, go = await _hold_the_apply_read(service, grant, monkeypatch, change=rename)
    task = asyncio.create_task(service._autonomy_apply(turn_, plan))
    assert await until(reached.is_set, timeout=15)
    assert (grant.plans_applied, grant.lines_used) == (1, 1)

    task.cancel()  # the chat's cancel, not Stop: the apply goes on shielded, then finds the binding stale
    go.set()
    with pytest.raises(asyncio.CancelledError):
        await task
    await until(lambda: plan.status != "applying", timeout=10)

    assert plan.status == "proposed" and plan.stale and not plan.budget_reserved
    assert (grant.plans_applied, grant.lines_used) == (0, 0)
    assert "interface Loopback77" not in device.submitted
    await env.settled()


@pytest.mark.parametrize("how", ["stop", "console_off"])
@pytest.mark.asyncio
async def test_real_engine_stop_or_console_off_during_the_apply_read_types_nothing(real_auto, monkeypatch, how):
    device = CheckpointIol()
    env, service, conversation, turn_, grant = await real_auto(device)
    plan = await auto_plan(service, conversation, turn_, ["interface Loopback77"])
    reached, go = await _hold_the_apply_read(service, grant, monkeypatch)
    task = asyncio.create_task(service._autonomy_apply(turn_, plan))
    assert await until(reached.is_set, timeout=15)

    if how == "stop":
        await service.stop_grant(ADMIN, grant.id)
    else:
        monkeypatch.setattr(get_settings(), "LAB_ASSISTANT_CONSOLE_ENABLED", False)
    go.set()
    outcome = await asyncio.wait_for(task, 30)

    reason = "autonomy_stopped" if how == "stop" else "console_disabled"
    assert (outcome["status"], outcome["reason"]) == ("awaiting_approval", reason), outcome
    assert "interface Loopback77" not in device.submitted and "configure terminal" not in device.submitted
    assert (grant.plans_applied, grant.lines_used) == (0, 0)
    await env.settled()


@pytest.mark.parametrize("switch", ["LAB_ASSISTANT_CONSOLE_ENABLED", "LAB_ASSISTANT_TOOLS_ENABLED"])
@pytest.mark.parametrize("run", [1, 2])  # the snapshot's prepare phase, then the configuration run's
@pytest.mark.asyncio
async def test_real_engine_a_switch_turned_off_while_a_run_prepares_types_nothing(real_auto, monkeypatch, switch, run):
    device = CheckpointIol()
    env, service, conversation, turn_, grant = await real_auto(device)
    plan = await auto_plan(service, conversation, turn_, ["interface Loopback77"])
    # No end_disabled_grants here: the switch is read where the run starts.
    _Probe(monkeypatch, run, lambda: monkeypatch.setattr(get_settings(), switch, False))

    outcome = await service._autonomy_apply(turn_, plan)

    reason = "console_disabled" if switch == "LAB_ASSISTANT_CONSOLE_ENABLED" else "autonomy_disabled"
    assert (outcome["status"], outcome["reason"]) == ("awaiting_approval", reason), outcome
    assert "interface Loopback77" not in device.submitted
    if run == 1:
        assert not any(line.startswith("copy running-config") for line in device.submitted)
    assert (grant.plans_applied, grant.lines_used) == (0, 0)
    await env.settled()
    assert not env.service.busy(ADMIN.username)


@pytest.mark.asyncio
async def test_real_engine_stop_during_the_vyos_checkpoint_save_backs_out(real_auto, monkeypatch):
    device = CheckpointVyos()
    device.committed = ["set interfaces dummy dum1"]
    name = "nova-00000000abcd.cfg"
    monkeypatch.setattr(console_profiles, "new_snapshot_name", lambda: name)
    device.pause[f"save /config/{name}"] = 5
    env, service, conversation, turn_, grant = await real_auto(device, template="vyos", node_type="qemu")
    plan = await auto_plan(service, conversation, turn_, ["set interfaces dummy dum77"])
    task = asyncio.create_task(service._autonomy_apply(turn_, plan))
    assert await until(lambda: f"save /config/{name}" in device.submitted, timeout=10)

    await service.stop_grant(ADMIN, grant.id)
    outcome = await asyncio.wait_for(task, 30)

    await env.settled()
    assert outcome["reason"] == "grant_stopped"
    assert "set interfaces dummy dum77" not in device.submitted
    assert device.mode == "op" and device.terminal_length == 24 and not env.service.busy(ADMIN.username)


# -- critic round 3 (#563 part 2) ------------------------------------------------------------------------


@pytest.mark.usefixtures("quick_nudge")
@pytest.mark.asyncio
async def test_real_engine_after_a_restore_that_sets_the_host_name_back_the_node_takes_changes_again(real_auto):
    from app.services.lab_assistant import TURN_SUCCEEDED

    device = CheckpointIol()
    device.config_lines = ["interface Loopback1"]
    env, service, conversation, turn_, grant = await real_auto(device)
    changed = await auto_plan(service, conversation, turn_, ["hostname R9"])
    assert (await service._autonomy_apply(turn_, changed))["status"] == "applied" and device.hostname == "R9"
    created = await service.create_restore_plan(ADMIN, grant.id, NODE_ID)
    status, _body = await service.apply_plan(ADMIN, created["plan"]["id"], request=None, db=None, confirm=True)
    assert status == 200 and device.hostname == "Router"
    assert service._plans[created["plan"]["id"]].binding["final_host"] == "Router"

    # An automatic change goes to the restored device.
    following = await auto_plan(service, conversation, turn_, ["interface Loopback78"])
    assert following.binding["expected_host"] == "Router"
    assert (await service._autonomy_apply(turn_, following))["status"] == "applied"
    # So does the user's own approval of a Review request.
    turn_.mode, turn_.status = agent.MODE_REVIEW, TURN_SUCCEEDED
    approved = await auto_plan(service, conversation, turn_, ["interface Loopback79"])
    status, body = await service.apply_plan(ADMIN, approved.id, request=None, db=None)
    assert status == 200, body
    assert {"interface Loopback78", "interface Loopback79"} <= set(device.config_lines)
    # And a second restore.
    again = await service.create_restore_plan(ADMIN, grant.id, NODE_ID)
    status, body = await service.apply_plan(ADMIN, again["plan"]["id"], request=None, db=None, confirm=True)
    assert status == 200 and body["console_restore"]["status"] == "restored", body
    assert device.config_lines == ["interface Loopback1"]
    await env.settled()


@pytest.mark.asyncio
async def test_real_engine_after_a_vyos_restore_that_sets_the_host_name_back(real_auto):
    from app.services.lab_assistant import TURN_SUCCEEDED

    device = CheckpointVyos()
    device.committed = ["set interfaces dummy dum1"]
    env, service, conversation, turn_, grant = await real_auto(device, template="vyos", node_type="qemu")
    changed = await auto_plan(service, conversation, turn_, ["set system host-name R9"])
    assert (await service._autonomy_apply(turn_, changed))["status"] == "applied" and device.host == "R9"
    created = await service.create_restore_plan(ADMIN, grant.id, NODE_ID)
    status, _body = await service.apply_plan(ADMIN, created["plan"]["id"], request=None, db=None, confirm=True)
    assert status == 200 and device.host == "R1"

    following = await auto_plan(service, conversation, turn_, ["set interfaces dummy dum78"])
    assert (await service._autonomy_apply(turn_, following))["status"] == "applied"
    turn_.mode, turn_.status = agent.MODE_REVIEW, TURN_SUCCEEDED
    approved = await auto_plan(service, conversation, turn_, ["set interfaces dummy dum79"])
    status, body = await service.apply_plan(ADMIN, approved.id, request=None, db=None)
    assert status == 200, body
    again = await service.create_restore_plan(ADMIN, grant.id, NODE_ID)
    status, body = await service.apply_plan(ADMIN, again["plan"]["id"], request=None, db=None, confirm=True)
    assert status == 200 and device.committed == ["set interfaces dummy dum1"], body
    await env.settled()


@pytest.mark.usefixtures("quick_nudge")
@pytest.mark.asyncio
async def test_real_engine_the_device_host_is_the_one_of_the_run_that_ended_last(real_auto):
    """A restore asked for before a later change, but applied after it, tells the host: by applied time."""
    from app.services.lab_assistant import TURN_SUCCEEDED

    device = CheckpointIol()
    env, service, conversation, turn_, grant = await real_auto(device)
    first = await auto_plan(service, conversation, turn_, ["hostname R9"])
    assert (await service._autonomy_apply(turn_, first))["status"] == "applied"
    restore_plan = (await service.create_restore_plan(ADMIN, grant.id, NODE_ID))["plan"]
    turn_.mode, turn_.status = agent.MODE_REVIEW, TURN_SUCCEEDED
    later = await auto_plan(service, conversation, turn_, ["hostname R7"])  # made after the restore request
    assert (await service.apply_plan(ADMIN, later.id, request=None, db=None))[0] == 200 and device.hostname == "R7"
    # The restore applies last: the device is Router again, though the R7 plan was made later.
    status, body = await service.apply_plan(ADMIN, restore_plan["id"], request=None, db=None, confirm=True)
    assert status == 200 and device.hostname == "Router", body

    following = await auto_plan(service, conversation, turn_, ["interface Loopback80"])

    assert following.binding["expected_host"] == "Router"
    assert (await service.apply_plan(ADMIN, following.id, request=None, db=None))[0] == 200
    await env.settled()


@pytest.mark.asyncio
async def test_real_engine_console_access_turned_off_while_a_change_runs_cancels_it(real_auto, monkeypatch):
    device = CheckpointIol()
    device.pause["configure terminal"] = 1.0
    env, service, conversation, turn_, grant = await real_auto(device)
    plan = await auto_plan(service, conversation, turn_, ["interface Loopback77", "interface Loopback78"])

    async def switch_off():
        await until(lambda: "configure terminal" in device.submitted, timeout=15)
        monkeypatch.setattr(get_settings(), "LAB_ASSISTANT_CONSOLE_ENABLED", False)
        # The settings route's hook, as an administrator's save calls it.
        assert service.end_disabled_grants() == 0

    switching = asyncio.create_task(switch_off())
    outcome = await service._autonomy_apply(turn_, plan)
    await switching

    assert "interface Loopback77" not in device.submitted and "interface Loopback78" not in device.submitted
    assert (outcome["status"], outcome["reason"]) == ("awaiting_approval", "console_disabled"), outcome
    assert grant.live and (grant.plans_applied, grant.lines_used) == (0, 0)
    await env.settled()
    assert device.mode == "privileged" and device.terminal_length == 24


@pytest.mark.parametrize("cancel_turn", [False, True])
@pytest.mark.asyncio
async def test_real_engine_stop_after_expiry_while_the_change_prepares_types_nothing(real_auto, monkeypatch,
                                                                                     cancel_turn):
    import time

    from app.services.lab_assistant import TURN_RUNNING

    device = CheckpointIol()
    env, service, conversation, turn_, grant = await real_auto(device)
    plan = await auto_plan(service, conversation, turn_, ["interface Loopback77"])

    async def expire_then_stop():
        # The session runs out while the configuration run signs in, and the user presses Stop.
        grant.expires_at = time.time() - 1
        view = await service.stop_grant(ADMIN, grant.id)
        assert view["state"] == "expired"

    _Probe(monkeypatch, 2, expire_then_stop)
    if cancel_turn:
        turn_.status = TURN_RUNNING
        turn_.task = asyncio.create_task(service._autonomy_apply(turn_, plan))
        with pytest.raises(asyncio.CancelledError):
            await turn_.task
        await until(lambda: plan.status != "applying" and not plan.lock.locked(), timeout=20)
    else:
        outcome = await service._autonomy_apply(turn_, plan)
        assert (outcome["status"], outcome["reason"]) == ("awaiting_approval", "autonomy_stopped")

    assert "interface Loopback77" not in device.submitted and grant.stop_requested
    assert plan.status == "proposed" and plan.autonomy_reason == "autonomy_stopped"
    assert (grant.plans_applied, grant.lines_used) == (0, 0)
    await env.settled()


@pytest.mark.asyncio
async def test_real_engine_a_banner_line_starting_with_percent_does_not_fail_the_snapshot(real_auto):
    device = CheckpointIol()
    # Even a banner line that reads like a rejection: only the first lines of the answer can be one.
    device.config_lines = ["banner motd ^C", "% Authorized access only %", "% Invalid input is logged %", "^C"]
    env, service, conversation, turn_, grant = await real_auto(device)
    plan = await auto_plan(service, conversation, turn_, ["interface Loopback77"])

    outcome = await service._autonomy_apply(turn_, plan)

    assert (outcome["status"], outcome["snapshot"]) == ("applied", "taken"), outcome
    assert "% Authorized access only %" in grant.snapshots[NODE_ID].export_text
    await env.settled()


def test_export_errors_are_a_snapshot_key_of_their_own(ios, vyos):
    assert any(re.fullmatch(pattern, "% Invalid input detected at '^' marker.") for pattern in ios.snapshot.export_errors)
    assert not any(re.fullmatch(pattern, "% Authorized access only %") for pattern in ios.snapshot.export_errors)
    assert any(re.fullmatch(pattern, "  Invalid command: [show]") for pattern in vyos.snapshot.export_errors)
    bare = load_profile_text(_with_snapshot("snapshot:\n  export: [show version]\n"), source="vyos.yml")
    # Not declared: the profile's own errors apply, in the same window.
    assert bare.snapshot.export_errors is None and bare.snapshot.export_end is None
    assert ios.snapshot.export_end == "^end$" and vyos.snapshot.export_end is None



# -- critic round 4 (#563 part 2) ------------------------------------------------------------------------


def _later(monkeypatch, seconds):
    import time as clock

    real = clock.time
    monkeypatch.setattr(service_module, "_now", lambda: real() + seconds)


@pytest.mark.usefixtures("quick_nudge")
@pytest.mark.parametrize("platform", ["ios", "vyos"])
@pytest.mark.asyncio
async def test_real_engine_the_node_host_outlives_the_plans_that_set_it(real_auto, monkeypatch, platform):
    import time as clock

    from app.services.lab_assistant import TURN_SUCCEEDED

    if platform == "ios":
        device = CheckpointIol()
        env, service, conversation, turn_, grant = await real_auto(device)
        rename, line, host = ["hostname R9"], ["interface Loopback5"], lambda: device.hostname
    else:
        device = CheckpointVyos()
        env, service, conversation, turn_, grant = await real_auto(device, template="vyos", node_type="qemu")
        rename, line, host = ["set system host-name R9"], ["set interfaces dummy dum5"], lambda: device.host
    grant.expires_at = clock.time() + 3600
    first = await auto_plan(service, conversation, turn_, rename)
    assert (await service._autonomy_apply(turn_, first))["status"] == "applied"
    created = await service.create_restore_plan(ADMIN, grant.id, NODE_ID)
    status, _body = await service.apply_plan(ADMIN, created["plan"]["id"], request=None, db=None, confirm=True)
    assert status == 200
    restored = host()

    # 21 minutes on: the restore plan is gone, the session's own (older) plan is kept.
    _later(monkeypatch, 1300)
    service._purge()
    assert created["plan"]["id"] not in service._plans and first.id in service._plans

    following = await auto_plan(service, conversation, turn_, line)
    assert following.binding["expected_host"] == restored
    assert (await service._autonomy_apply(turn_, following))["status"] == "applied"
    turn_.mode, turn_.status = agent.MODE_REVIEW, TURN_SUCCEEDED
    approved = await auto_plan(service, conversation, turn_, line)
    status, body = await service.apply_plan(ADMIN, approved.id, request=None, db=None)
    assert status == 200, body
    await env.settled()


@pytest.mark.asyncio
async def test_real_engine_a_review_rename_elsewhere_is_the_host_after_its_plan_is_gone(real_auto, monkeypatch):
    import time as clock

    from app.services.lab_assistant import TURN_SUCCEEDED, Conversation, Turn

    device = CheckpointIol()
    env, service, conversation, turn_, grant = await real_auto(device)
    grant.expires_at = clock.time() + 3600
    first = await auto_plan(service, conversation, turn_, ["hostname R9"])
    assert (await service._autonomy_apply(turn_, first))["status"] == "applied"
    # The user renames the device again in a Review conversation of their own.
    now = clock.time()
    other = Conversation(id="d" * 32, user=ADMIN.username, lab=conversation.lab, created_at=now, updated_at=now)
    service._conversations[other.id] = other
    review = Turn(id="r" * 32, principal=ADMIN, conversation_id=other.id, lab=conversation.lab, credential=None,
                  created_at=now, mode=agent.MODE_REVIEW)
    review.status = TURN_SUCCEEDED
    service._turns[review.id] = review
    renamed = await service._create_review_plan(review, other, "apply_console_config",
                                                {"node_id": NODE_ID, "lines": ["hostname R10"]})
    assert (await service.apply_plan(ADMIN, renamed.id, request=None, db=None))[0] == 200 and device.hostname == "R10"

    _later(monkeypatch, 1300)
    service._purge()
    assert renamed.id not in service._plans and first.id in service._plans

    following = await service._create_review_plan(review, other, "apply_console_config",
                                                  {"node_id": NODE_ID, "lines": ["interface Loopback5"]})
    assert following.binding["expected_host"] == "R10"
    assert (await service.apply_plan(ADMIN, following.id, request=None, db=None))[0] == 200
    await env.settled()


@pytest.mark.asyncio
async def test_a_node_host_is_forgotten_after_the_conversation_ttl_unless_a_session_holds_its_snapshot(real_auto,
                                                                                                    monkeypatch):
    device = CheckpointIol()
    env, service, conversation, turn_, grant = await real_auto(device)
    plan = await auto_plan(service, conversation, turn_, ["hostname R9"])
    assert (await service._autonomy_apply(turn_, plan))["status"] == "applied"
    key = service._host_key(ADMIN.username, LAB_ID, NODE_ID, plan.nodes[0]["identity"])
    assert service._node_hosts[key]["host"] == "R9"

    _later(monkeypatch, service_module.CONVERSATION_TTL_SECONDS + 60)
    service._purge_node_hosts(service_module._now())
    assert key in service._node_hosts  # the session holds a snapshot of the node
    grant.snapshots.clear()
    service._purge_node_hosts(service_module._now())
    assert key not in service._node_hosts
    await env.settled()


@pytest.mark.usefixtures("quick_nudge")
@pytest.mark.asyncio
async def test_real_engine_the_card_shows_the_host_the_node_shows_now(real_auto):
    device = CheckpointIol()
    env, service, conversation, turn_, grant = await real_auto(device)
    first = await auto_plan(service, conversation, turn_, ["hostname R9"])
    assert (await service._autonomy_apply(turn_, first))["status"] == "applied"

    after_rename = (await auto_plan(service, conversation, turn_, ["interface Loopback5"])).preview

    assert (after_rename["diff"]["prompt"], after_rename["diff"]["host"]) == (None, "R9")
    assert "device: R9 (the last configuration run)" in after_rename["text"]
    assert "Router#" not in after_rename["text"]
    created = await service.create_restore_plan(ADMIN, grant.id, NODE_ID)
    await service.apply_plan(ADMIN, created["plan"]["id"], request=None, db=None, confirm=True)
    after_restore = (await auto_plan(service, conversation, turn_, ["interface Loopback6"])).preview
    assert (after_restore["diff"]["prompt"], after_restore["diff"]["host"]) == (None, "Router")
    await env.settled()


@pytest.mark.parametrize("switch", ["LAB_ASSISTANT_CONSOLE_ENABLED", "LAB_ASSISTANT_AUTONOMOUS_ENABLED"])
@pytest.mark.asyncio
async def test_real_engine_a_switch_off_cancels_the_run_of_a_session_that_expired_while_it_typed(real_auto,
                                                                                               monkeypatch, switch):
    import time as clock

    device = CheckpointIol()
    device.pause["interface Loopback78"] = 1.5
    env, service, conversation, turn_, grant = await real_auto(device)
    plan = await auto_plan(service, conversation, turn_, ["interface Loopback77", "interface Loopback78",
                                                          "interface Loopback79"])

    async def expire_then_switch_off():
        await until(lambda: "interface Loopback78" in device.submitted, timeout=15)
        grant.expires_at = clock.time() - 1
        service.grant(ADMIN, grant.id)  # the banner's poll marks it expired
        assert grant.state == "expired" and grant.active_run is not None
        monkeypatch.setattr(get_settings(), switch, False)
        service.end_disabled_grants()

    switching = asyncio.create_task(expire_then_switch_off())
    await service._autonomy_apply(turn_, plan)
    await switching

    assert "interface Loopback79" not in device.submitted
    assert plan.status == "failed" and plan.result["reason"] == "cancelled"
    await env.settled()
    assert device.mode == "privileged" and device.terminal_length == 24


@pytest.mark.parametrize("logs", [0, 1, 3])
@pytest.mark.asyncio
async def test_a_rejected_export_is_caught_after_log_messages(config_env, logs):
    device = CheckpointIol()
    original = device.answer

    async def rejecting(line, send):
        if line == "show running-config":
            for index in range(logs):
                await send(f"*Dec  3 10:00:00.00{index}: %LINK-3-UPDOWN: Interface Ethernet0/{index}, changed state "
                           "to up\r\n")
            await send("                    ^\r\n% Invalid input detected at '^' marker.\r\n\r\n" + device.prompt())
            return
        await original(line, send)

    device.answer = rejecting
    env = await config_env(device)

    result = await snapshot(env)

    assert (result.status, result.reason) == ("failed", "export_failed")
    assert not any(line.startswith("copy") for line in device.submitted) and device.files == {}
    await env.settled()


@pytest.mark.asyncio
async def test_an_ios_export_without_its_end_line_is_incomplete(config_env):
    device = CheckpointIol()
    original = device.answer

    async def cut_short(line, send):
        if line == "show running-config":
            await device.emit(send, device.running_config()[:-1])  # no `end`
            await send(device.prompt())
            return
        await original(line, send)

    device.answer = cut_short
    env = await config_env(device)

    result = await snapshot(env)

    assert (result.status, result.reason) == ("failed", "export_incomplete")
    assert device.files == {}
    await env.settled()


@pytest.mark.asyncio
async def test_without_export_errors_the_profiles_errors_apply_at_the_start(config_env, cmd_env):
    path = cmd_env / "profiles" / "ios.yml"
    text = re.sub(r"(?m)^  export_errors:\n    - .*\n", "", path.read_text())
    assert "export_errors" not in text
    path.write_text(text)
    device = CheckpointIol()
    original = device.answer

    async def rejecting(line, send):
        if line == "show running-config":
            await send("% Invalid input detected at '^' marker.\r\n" + device.prompt())
            return
        await original(line, send)

    device.answer = rejecting
    env = await config_env(device)
    assert (await snapshot(env)).reason == "export_failed"
    device.answer = original
    device.config_lines = ["banner motd ^C", "% Authorized access only %", "^C"]  # past the window: kept
    assert (await snapshot(env, name="nova-0123456789cd.cfg")).status == "taken"
    await env.settled()



# -- critic round 5 (#563 part 2) ------------------------------------------------------------------------


async def add_second_node(env, *, second, node_id=2, name="r2", uuid=None):
    """A second node of the same template on its own console stand-in; both nodes get ``uuid`` (IOL nodes carry
    none, so their identity is the same and only their node ids tell them apart)."""
    from app.services.node_runtime_service import NodeRuntimeService

    port = await second.start()
    runtime = NodeRuntimeService()
    with runtime._lock:
        first = runtime._registry[runtime._key(LAB_ID, NODE_ID)]
        runtime._registry[runtime._key(LAB_ID, node_id)] = {**first, "node_id": node_id, "console_port": port,
                                                             "pid": first.get("pid", 4321) + 1}
    data = json.loads(Path(env.lab_file).read_text())
    data["nodes"][str(NODE_ID)]["uuid"] = uuid
    data["nodes"][str(node_id)] = {**data["nodes"][str(NODE_ID)], "id": node_id, "name": name, "uuid": uuid}
    Path(env.lab_file).write_text(json.dumps(data))
    env.lab_data = data


async def node_plan(service, conversation, turn_, node_id, lines):
    plan = await service._create_review_plan(turn_, conversation, "apply_console_config",
                                             {"node_id": node_id, "lines": lines})
    turn_.plan_ids.append(plan.id)
    return plan


@pytest.mark.usefixtures("quick_nudge")
@pytest.mark.asyncio
async def test_real_engine_two_iol_nodes_without_a_uuid_keep_their_own_hosts(real_auto):
    from app.services.lab_assistant import TURN_SUCCEEDED

    first = CheckpointIol()
    second = CheckpointIol()
    second.hostname = "R2"
    env, service, conversation, turn_, grant = await real_auto(first)
    await add_second_node(env, second=second)
    try:
        # Node 2 first: its host must never land on node 1.
        on_second = await node_plan(service, conversation, turn_, 2, ["hostname R22", "interface Loopback2"])
        assert (await service._autonomy_apply(turn_, on_second))["status"] == "applied"
        assert second.hostname == "R22"
        on_first = await node_plan(service, conversation, turn_, NODE_ID, ["interface Loopback1"])
        assert on_first.preview["diff"]["host"] is None  # node 1 never ran: not confirmed, not node 2's host
        assert (await service._autonomy_apply(turn_, on_first))["status"] == "applied"
        assert grant.snapshots[NODE_ID].status == "taken" and grant.snapshots[2].status == "taken"
        assert "interface Loopback1" in first.config_lines and "interface Loopback1" not in second.config_lines

        # Each card shows its own node's host.
        card_first = await node_plan(service, conversation, turn_, NODE_ID, ["interface Loopback11"])
        card_second = await node_plan(service, conversation, turn_, 2, ["interface Loopback21"])
        assert (card_first.preview["diff"]["host"], card_second.preview["diff"]["host"]) == ("Router", "R22")
        assert card_first.binding["expected_host"] == "Router" and card_second.binding["expected_host"] == "R22"

        # Each node restores to its own snapshot.
        for node_id, device, host in ((2, second, "R2"), (NODE_ID, first, "Router")):
            created = await service.create_restore_plan(ADMIN, grant.id, node_id)
            status, body = await service.apply_plan(ADMIN, created["plan"]["id"], request=None, db=None,
                                                    confirm=True)
            assert status == 200 and body["console_restore"]["status"] == "restored", (node_id, body)
            assert device.hostname == host and device.config_lines == []

        # And both take changes again, automatically and by the user's approval.
        again = await node_plan(service, conversation, turn_, 2, ["interface Loopback23"])
        assert again.binding["expected_host"] == "R2"
        assert (await service._autonomy_apply(turn_, again))["status"] == "applied"
        turn_.mode, turn_.status = agent.MODE_REVIEW, TURN_SUCCEEDED
        approved = await node_plan(service, conversation, turn_, NODE_ID, ["interface Loopback13"])
        assert (await service.apply_plan(ADMIN, approved.id, request=None, db=None))[0] == 200
        await env.settled()
    finally:
        await second.close()


@pytest.mark.asyncio
async def test_real_engine_a_restore_whose_export_is_cut_short_keeps_no_text(real_auto):
    device = CheckpointIol()
    env, service, conversation, turn_, grant = await real_auto(device)
    plan = await auto_plan(service, conversation, turn_, ["interface Loopback77"])
    assert (await service._autonomy_apply(turn_, plan))["status"] == "applied"
    await service.autonomy_wrap_up(turn_)
    after_before = grant.snapshots[NODE_ID].after_text
    original = device.answer

    async def cut_short(line, send):
        if line == "show running-config":
            await device.emit(send, device.running_config()[:-1])  # no `end`: the export is incomplete
            await send(device.prompt())
            return
        await original(line, send)

    device.answer = cut_short
    created = await service.create_restore_plan(ADMIN, grant.id, NODE_ID)

    status, body = await service.apply_plan(ADMIN, created["plan"]["id"], request=None, db=None, confirm=True)

    result = body["console_restore"]
    assert status == 200 and result["status"] == "restored" and result["reason"] == "export_incomplete"
    assert result["remaining_diff"] is None  # never compared with an export that was cut short
    assert grant.snapshots[NODE_ID].after_text == after_before
    await env.settled()


@pytest.mark.asyncio
async def test_the_snapshot_cap_holds_for_a_retried_node(client, auto_console, monkeypatch):
    service, engine_ = auto_console, auto_console.engine
    monkeypatch.setattr(autonomy, "MAX_SNAPSHOT_NODES", 1)
    grant, conversation_id = await grant_on(client)
    record = service._grants[grant["id"]]
    # Node 2 failed once (it has an entry); node 1 holds the session's one snapshot since.
    engine_.snapshot_status, engine_.snapshot_reason = "failed", "export_failed"
    await console_turn(client, service, conversation_id, configure_call(node_id=2))
    engine_.snapshot_status, engine_.snapshot_reason = "taken", None
    await console_turn(client, service, conversation_id, configure_call(node_id=1))
    assert record.snapshots[1].status == "taken" and record.snapshots[2].status == "failed"
    calls = len(engine_.snapshots)

    await console_turn(client, service, conversation_id, configure_call(node_id=2))

    result = data_of(results(service)[0])
    assert (result["status"], result["autonomy"]["reason"]) == ("awaiting_approval", "snapshot_failed")
    assert record.snapshots[2].reason == "snapshot_limit" and len(engine_.snapshots) == calls
    assert [call["node_id"] for call in engine_.calls] == [1]


# -- critic round 6 (#563 part 2) ------------------------------------------------------------------------

from tests.test_lab_assistant_review import lifecycle, lifecycle_response  # noqa: E402,F401


@pytest.mark.asyncio
async def test_a_wipe_through_the_assistant_drops_the_nodes_snapshot(client, auto_console):
    service, engine_ = auto_console, auto_console.engine
    grant, conversation_id = await grant_on(client)
    await console_turn(client, service, conversation_id, configure_call())
    first = engine_.snapshots[0]["checkpoint"]
    # The wipe waits for the user; their approval runs it (here: its outcome, as the wipe operation reports it).
    await console_turn(client, service, conversation_id, use(call("wipe_nodes", node_ids=[1])))
    wipe = service._plans[data_of(results(service)[0])["plan_id"]]
    wipe.status = "applying"

    await service._lifecycle_outcome(ALICE, wipe, lifecycle_response("wipe", [1]))

    assert wipe.status == "applied" and 1 not in service._grants[grant["id"]].snapshots
    summary = (await client.get(f"{BASE}/autonomy/{grant['id']}/summary")).json()["data"]
    assert summary["nodes"] == []  # no restore of the checkpoint file the wipe deleted
    gone = await client.post(f"{BASE}/autonomy/{grant['id']}/nodes/1/restore")
    assert (gone.status_code, gone.json()["reason"]) == (404, "no_snapshot")
    # The next change takes a fresh snapshot, with a new checkpoint file.
    await console_turn(client, service, conversation_id, configure_call(lines=["interface Loopback30"]))
    assert len(engine_.snapshots) == 2 and engine_.snapshots[1]["checkpoint"] != first
    (node,) = (await client.get(f"{BASE}/autonomy/{grant['id']}/summary")).json()["data"]["nodes"]
    assert node["checkpoint_file"] == engine_.snapshots[1]["checkpoint"] and node["restore"]["available"] is True


@pytest.mark.asyncio
async def test_a_node_removed_through_the_assistant_loses_its_snapshot_and_host(client, auto_console, lifecycle):
    service = auto_console
    grant, conversation_id = await grant_on(client)
    await console_turn(client, service, conversation_id, configure_call(node_id=2))
    record = service._grants[grant["id"]]
    assert 2 in record.snapshots and any(key[2] == 2 for key in service._node_hosts)
    await console_turn(client, service, conversation_id, use(call("remove_node", node_id=2)))
    card = data_of(results(service)[0])

    applied = await client.post(f"{BASE}/plans/{card['plan_id']}/apply", json={"confirm": True})

    assert applied.status_code == 200, applied.text
    assert 2 not in record.snapshots and not any(key[2] == 2 for key in service._node_hosts)


@pytest.mark.asyncio
async def test_diffs_are_worked_out_off_the_event_loop(client, auto_console, monkeypatch):
    import threading

    service, engine_ = auto_console, auto_console.engine
    threads = []
    original = autonomy.config_diff

    def recording(*args, **kwargs):
        threads.append(threading.current_thread() is threading.main_thread())
        return original(*args, **kwargs)

    monkeypatch.setattr(autonomy, "config_diff", recording)
    grant, conversation_id = await grant_on(client)
    await console_turn(client, service, conversation_id, configure_call())  # the wrap-up export diffs once
    for _ in range(3):
        summary = (await client.get(f"{BASE}/autonomy/{grant['id']}/summary")).json()["data"]
    assert "+interface Loopback9" in summary["nodes"][0]["diff"]["unified"]
    await client.post(f"{BASE}/autonomy/{grant['id']}/summary/refresh")
    plan = (await client.post(f"{BASE}/autonomy/{grant['id']}/nodes/1/restore")).json()["data"]["plan"]
    await client.post(f"{BASE}/plans/{plan['id']}/apply", json={"confirm": True})
    await client.get(f"{BASE}/autonomy/{grant['id']}/summary")

    # One diff per export (wrap-up, refresh, restore), each in a worker thread; reading the summary diffs nothing.
    assert threads == [False, False, False]


@pytest.mark.parametrize("hook", [False, True])
@pytest.mark.asyncio
async def test_real_engine_console_access_turned_off_cancels_an_export(real_auto, monkeypatch, hook):
    device = CheckpointIol()
    env, service, conversation, turn_, grant = await real_auto(device)
    plan = await auto_plan(service, conversation, turn_, ["interface Loopback77"])
    assert (await service._autonomy_apply(turn_, plan))["status"] == "applied"
    exports = device.submitted.count("show running-config")

    def switch_off():
        monkeypatch.setattr(get_settings(), "LAB_ASSISTANT_CONSOLE_ENABLED", False)
        if hook:
            service.end_disabled_grants()

    # The next prepare phase is the export's: the switch goes off as its console is signed in, before it starts.
    _Probe(monkeypatch, 1, switch_off)

    await service._export_nodes(grant, ADMIN, [NODE_ID], 30)

    snapshot_ = grant.snapshots[NODE_ID]
    assert (snapshot_.after_status, snapshot_.after_reason) == ("unavailable", "cancelled")
    assert device.submitted.count("show running-config") == exports
    await env.settled()
    assert not env.service.busy(ADMIN.username)


# ---------------------------------------------------------------------------
# #601: what the console prints after the export's last line, and log messages inside it
# ---------------------------------------------------------------------------

ROLLBACK_LOCK = "*Dec  3 04:04:43.049: Rollback:Acquired Configuration lock."
OSPF_DOWN = ("*Dec  3 04:04:43.346: %OSPF-5-ADJCHG: Process 1, Nbr 10.0.12.2 on Ethernet0/0 from FULL to DOWN, "
             "Neighbor Down: Interface down or detached")
IOS_END = re.compile(r"^end$")


def ios_prompt(line):
    return re.fullmatch(r"[A-Za-z0-9_.-]+#[ \t]*", line) is not None


@pytest.mark.parametrize("line, is_log", [
    (ROLLBACK_LOCK, True),
    (OSPF_DOWN, True),
    ("*Dec  2 10:00:00.000: %SYS-5-CONFIG_I: Configured from console by console", True),
    ("000123: Dec  3 04:04:43 UTC: %LINK-3-UPDOWN: Interface Ethernet0/0, changed state to down", True),
    (".Dec 13 2026 04:04:43.049: Rollback:Released Configuration lock.", True),
    ("end", False),
    ("Router#", False),
    (" description Dec  3 04:04:43.049: %not a log", False),
    ("banner motd ^CDec  3 04:04:43.049: hello^C", False),
    ("Dec  3 the meeting: room 4", False),
    ("Day 2 08:00:00: start of class", False),  # a banner body line: no month name starts it
    ("*Day 2 08:00:00: start of class", False),
    ("*Dec  3 04:04:43.049:", False),  # nothing after the time stamp
])
def test_async_log_lines_are_told_from_configuration_lines(line, is_log):
    assert bool(console_profiles.ASYNC_LOG_RE.match(line)) is is_log


@pytest.mark.parametrize("text, expected, complete", [
    # As captured live on IOL 15.7 after `configure replace`: blank line, prompt, two log lines after `end`.
    (f"hostname Router\n!\nend\n\nRouter#\n{ROLLBACK_LOCK}\n{OSPF_DOWN}\n", "hostname Router\n!\nend\n", True),
    # Log lines inside the configuration go wherever they are.
    (f"hostname Router\n{OSPF_DOWN}\n!\n{ROLLBACK_LOCK}\nend\n", "hostname Router\n!\nend\n", True),
    # A banner line `end` is not the last line: the export is cut after the last one.
    ("banner motd ^C\nend\n^C\nhostname R\nend\n\nRouter#\n", "banner motd ^C\nend\n^C\nhostname R\nend\n", True),
    # Cut short: log lines and a prompt after it never make it complete.
    (f"hostname Router\n!\n\nRouter#\n{ROLLBACK_LOCK}\n", "hostname Router\n!\n", False),
    # A log line glued to the `end` line is not that line.
    (f"hostname Router\n!\nend{ROLLBACK_LOCK}\n", f"hostname Router\n!\nend{ROLLBACK_LOCK}\n", False),
    (f"{ROLLBACK_LOCK}\n", "", False),
])
def test_an_ios_export_is_cut_after_end_without_log_lines(text, expected, complete):
    assert lcc._clean_export(text, IOS_END, ios_prompt) == (expected, complete)


def test_a_log_line_can_never_be_the_end_line():
    # Even a profile whose end pattern a log line would match: log lines are dropped before it is looked for.
    loose = re.compile(r"^.*lock\.$")
    assert lcc._clean_export(f"hostname R\n{ROLLBACK_LOCK}\n", loose, ios_prompt) == ("hostname R\n", False)


def test_an_export_without_an_end_line_loses_only_its_trailing_prompt_and_log_lines():
    def vyos_prompt(line):
        return re.fullmatch(r"[A-Za-z0-9._-]+@[A-Za-z0-9._-]+:[^\n$#]*\$[ \t]*", line) is not None

    text = "set system host-name 'R1'\nset interfaces dummy dum1\n\nvyos@R1:~$ \r\nvyos@R1:~$ \n"
    assert lcc._clean_export(text, None, vyos_prompt) == (
        "set system host-name 'R1'\nset interfaces dummy dum1\n", True,
    )
    # A prompt-like line inside the export stays: only the trailing ones go.
    assert lcc._clean_export("a\nvyos@R1:~$ \nb\n", None, vyos_prompt) == ("a\nvyos@R1:~$ \nb\n", True)


@pytest.mark.usefixtures("quick_nudge")
@pytest.mark.asyncio
async def test_ios_restore_export_drops_the_prompt_and_log_lines_after_end(config_env):
    device = CheckpointIol()
    device.config_lines = ["interface Loopback1"]
    env = await config_env(device)
    taken = await snapshot(env)
    assert taken.status == "taken"
    assert (await configure(env, ["interface Loopback77"], expected_host="Router")).status == "applied"

    result = await restore(env, expected_host="Router", snapshot_host="Router")

    assert (result.status, result.reason) == ("restored", None), result
    # The device printed the prompt and both log lines after `end`; the read
    # sees the prompt through the log lines (#616), so no redisplay key.
    assert "\x12" not in "".join(device.received)
    assert result.export_text.endswith("!\nend\n")
    assert "Rollback" not in result.export_text and "%OSPF" not in result.export_text
    assert "Router#" not in result.export_text
    assert "$9$" not in result.export_text and "enable secret [redacted]" in result.export_text
    assert result.export_text == taken.export_text
    await env.settled()


@pytest.mark.asyncio
async def test_log_lines_in_the_middle_of_an_ios_export_are_dropped(config_env):
    device = CheckpointIol()
    device.config_lines = ["interface Loopback1", " ip address 10.9.9.9 255.255.255.255"]
    original = device.answer

    async def chatty(line, send):
        if line == "show running-config":
            rows = device.running_config()
            await device.emit(send, rows[:8] + [OSPF_DOWN] + rows[8:-1] + [ROLLBACK_LOCK] + rows[-1:])
            await send(device.prompt())
            return
        await original(line, send)

    device.answer = chatty
    env = await config_env(device)

    result = await snapshot(env)

    assert (result.status, result.reason) == ("taken", None), result
    assert "Rollback" not in result.export_text and "%OSPF" not in result.export_text
    assert "interface Loopback1\n ip address 10.9.9.9 255.255.255.255\n!\nend\n" in result.export_text
    assert result.export_text.endswith("end\n") and "enable secret [redacted]" in result.export_text
    await env.settled()


@pytest.mark.usefixtures("quick_nudge")
@pytest.mark.asyncio
async def test_log_lines_and_a_prompt_after_a_cut_short_ios_export_keep_it_incomplete(config_env):
    device = CheckpointIol()
    original = device.answer

    async def cut_short(line, send):
        if line == "show running-config":
            await device.emit(send, device.running_config()[:-1])  # no `end`
            await send("\r\n" + device.prompt() + f"\r\n{ROLLBACK_LOCK}\r\n")
            return
        await original(line, send)

    device.answer = cut_short
    env = await config_env(device)

    result = await snapshot(env)

    assert (result.status, result.reason) == ("failed", "export_incomplete")
    assert device.files == {}
    await env.settled()


@pytest.mark.asyncio
async def test_a_vyos_export_ending_with_the_prompt_is_clean(config_env):
    device = CheckpointVyos()
    device.committed = ["set interfaces dummy dum1"]
    original = device.answer

    async def prompt_twice(line, send):
        if device.mode == "op" and line == "show configuration commands":
            await device.emit(send, device.commands())
            await send(device.prompt() + "\r\n" + device.prompt())
            return
        await original(line, send)

    device.answer = prompt_twice
    env = await config_env(device, template="vyos", node_type="qemu")

    result = await env.service.export_config(
        user=ADMIN, lab_file=env.lab_file, lab_id=LAB_ID, lab_data=env.lab_data, node_id=NODE_ID,
    )

    assert (result.status, result.reason) == ("taken", None), result
    assert result.export_text == (
        "set system host-name 'R1'\nset interfaces dummy dum1\n"
        "set system login user vyos authentication encrypted-password [redacted]\n"
    ), result.export_text
    await env.settled()


@pytest.mark.usefixtures("quick_nudge")
@pytest.mark.asyncio
async def test_real_engine_an_ios_restore_with_log_lines_after_end_leaves_no_difference(real_auto):
    """The live #563 check on IOL 15.7: after `configure replace … force` the re-export ends with a blank line,
    `Router#`, `Rollback:Acquired Configuration lock.` and an OSPF adjacency change; the restore matched."""
    device = CheckpointIol()
    device.config_lines = ["interface Loopback1"]
    env, service, conversation, turn_, grant = await real_auto(device)
    plan = await auto_plan(service, conversation, turn_, ["interface Loopback77"])
    assert (await service._autonomy_apply(turn_, plan))["status"] == "applied"
    created = await service.create_restore_plan(ADMIN, grant.id, NODE_ID)

    status, body = await service.apply_plan(ADMIN, created["plan"]["id"], request=None, db=None, confirm=True)

    assert status == 200, body
    result = body["console_restore"]
    assert (result["status"], result["reason"]) == ("restored", None), result
    assert result["remaining_diff"] == {"unified": "", "added": 0, "removed": 0, "truncated": False}
    # The log lines did reach the console after the export, and the read saw
    # the prompt through them (#616): no redisplay key.
    assert "\x12" not in "".join(device.received)
    (node,) = autonomy.summary(grant, service._plans, 0)["nodes"]
    assert (node["diff"]["status"], node["diff"]["added"], node["diff"]["removed"]) == ("ok", 0, 0), node["diff"]
    assert node["diff"]["unified"] == ""
    await env.settled()


@pytest.mark.asyncio
async def test_a_multi_line_banner_with_time_stamped_lines_is_kept_and_its_change_diffed(config_env, ios):
    """A banner body line that looks like a log line but for its first word stays configuration (#601)."""
    banner = ["banner motd ^C", "Day 2 08:00:00: start of class", "Day 2 12:30:00: lunch", "^C"]
    device = CheckpointIol()
    device.config_lines = [*banner, "interface Loopback1"]
    env = await config_env(device)
    before = await env.service.export_config(
        user=ADMIN, lab_file=env.lab_file, lab_id=LAB_ID, lab_data=env.lab_data, node_id=NODE_ID,
    )
    assert before.status == "taken", before
    assert "\n".join(banner) + "\ninterface Loopback1\n" in before.export_text
    device.config_lines[1] = "Day 2 09:00:00: start of class"

    after = await env.service.export_config(
        user=ADMIN, lab_file=env.lab_file, lab_id=LAB_ID, lab_data=env.lab_data, node_id=NODE_ID,
    )

    assert after.status == "taken" and "Day 2 09:00:00: start of class" in after.export_text, after
    diff = autonomy.config_diff(before.export_text, after.export_text, ios.snapshot.ignore)
    assert (diff["added"], diff["removed"]) == (1, 1), diff
    assert "-Day 2 08:00:00: start of class" in diff["unified"]
    assert "+Day 2 09:00:00: start of class" in diff["unified"]
    await env.settled()


@pytest.mark.asyncio
async def test_the_export_is_redacted_and_cleaned_off_the_event_loop(config_env, monkeypatch):
    import threading

    threads = []
    original = lcc._clean_export

    def recording(*args, **kwargs):
        threads.append(threading.current_thread())
        return original(*args, **kwargs)

    monkeypatch.setattr(lcc, "_clean_export", recording)
    device = CheckpointIol()
    env = await config_env(device)

    result = await env.service.export_config(
        user=ADMIN, lab_file=env.lab_file, lab_id=LAB_ID, lab_data=env.lab_data, node_id=NODE_ID,
    )

    assert result.status == "taken" and "enable secret [redacted]" in result.export_text, result
    assert threads and threading.main_thread() not in threads
    await env.settled()
