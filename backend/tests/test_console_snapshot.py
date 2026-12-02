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
    await env.settled()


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
