"""#562 part 2: console configuration as a Review-mode request.

Two layers. The agent tests run a scripted model through the real application
(``test_lab_assistant_agent``); the node's console profile is the shipped
``ios`` one and the console engine is a recording stand-in. The engine tests
drive the IOL console stand-in (``tests/console_fakes.py``) through the real
relay, headless attachment and configuration engine, so what reaches the
device is asserted on what the fake received.
"""
import asyncio
import dataclasses
import json
import time
from pathlib import Path

import pytest

from app.config import get_settings
from app.routers import lab_operations
from app.services import console_profiles, host_net
from app.services import lab_assistant as service_module
from app.services import lab_assistant_agent as agent
from app.services import lab_console_commands as lcc
from app.services.lab_assistant import Conversation, LabAssistantService, Turn
from tests.api_token_fakes import account
from tests.console_fakes import FakeIol
from tests.test_lab_assistant import BASE, EXISTING_FILE, event, layout_lab, parse_sse, transfer_assistant_lab
from tests.test_lab_assistant_agent import (  # noqa: F401 - fixtures
    ALICE,
    call,
    client,
    engine,
    issued,
    make_service,
    payload,
    say,
    tool_messages,
    use,
    who,
)
from tests.test_lab_assistant_review import plan_updates, rewrite, said, saved
from tests.test_lab_build_api import labs  # noqa: F401 - fixture
from tests.test_console_config import config_env, shipped_profiles  # noqa: F401 - fixtures
from tests.test_lab_console_commands import ADMIN, cmd_env, make_env  # noqa: F401 - fixtures
from tests.test_console_snippets import NODE_ID, until

pytestmark = pytest.mark.asyncio

LAB = EXISTING_FILE
SHIPPED = Path(console_profiles.__file__).resolve().parents[2] / "console_profiles"
SECRET = "S3cr3t-Pa55"
LINES = ["interface Ethernet0/1", "description uplink to R2", f"tacacs-server key {SECRET}"]


def profiles():
    return console_profiles.load_profiles(SHIPPED)


def running(*_args):
    async def snapshot(runtime, lab_id, node_ids):
        return {node_id: {"state": "running", "runtime_state": None, "host_id": None, "host_name": None, "error": None}
                for node_id in node_ids}
    return snapshot


class FakeEngine:
    """Stands in for ``ConsoleCommandService.apply_config``: records each call, answers as the engine does."""

    def __init__(self):
        self.calls = []
        self.gate = None
        self.refusal = None
        self.status = "applied"
        # What the user's own open console shows (``None``: no console open).
        self.screen = None
        self.reads = 0
        # A failed run that stopped before any line, commit or save (the engine's reason).
        self.untouched = None

    def read_console(self, *, user, lab_file, lab_id, node_id, lab_data=None):
        self.reads += 1
        if self.screen is None:
            return {"open": False, "text": "", "output_age_s": None, "input_pending": False, "leased": False}
        return {"open": True, "text": self.screen, "output_age_s": 1.0, "input_pending": False, "leased": False}

    async def apply_config(self, *, user, credential_id, lab_file, lab_id, lab_data, node_id, lines, save, audit=None,
                           expected_host=None):
        self.calls.append({
            "user": user.username, "node_id": node_id, "lines": list(lines), "save": save,
            "expected_host": expected_host, "lab_file": str(lab_file),
        })
        if self.gate is not None:
            await self.gate.wait()
        if self.refusal is not None:
            raise lcc.ConsoleCommandError(self.refusal)
        if self.untouched is not None:
            return lcc.ConfigRunResult(
                node_id=node_id, status="failed", reason=self.untouched,
                lines=tuple(lcc.ConfigLine(index=index, line=line, status="not_sent", output="")
                            for index, line in enumerate(lines)),
                committed=None, saved=False if save else None, run_id=f"run-{len(self.calls)}", via="headless",
                message=lcc._MESSAGES.get(self.untouched, "Nothing was configured."), prompt="R1#",
                changes_sent=False,
            )
        ok = self.status == "applied"
        result = lcc.ConfigRunResult(
            node_id=node_id, status=self.status, reason=None if ok else "line_failed",
            lines=tuple(
                lcc.ConfigLine(index=index, line=line, status="ok" if ok or index == 0 else "error",
                               output="" if ok else f"% Invalid input near {line}")
                for index, line in enumerate(lines)
            ),
            committed=None, saved=True if save and ok else None, run_id="run-1", via="headless",
            rolled_back=None if ok else False, message=None if ok else "Line 2 reported an error.", prompt="R1#",
            changes_sent=True,
        )
        if audit is not None:
            await audit("console.config", {"node_id": node_id, "lines": len(lines), "status": result.status})
        return result


@pytest.fixture
def console(make_service, client, monkeypatch):
    """Review mode with console access on, R1 and R2 running IOS consoles, and a recording console engine."""
    settings = get_settings()
    monkeypatch.setattr(settings, "LAB_ASSISTANT_CONSOLE_ENABLED", True)
    ios = profiles()["ios"]
    monkeypatch.setattr(console_profiles, "profile_for_node", lambda node: ios)
    monkeypatch.setattr(lab_operations, "_snapshot", running())
    engine_ = FakeEngine()
    monkeypatch.setattr(lcc, "get_console_command_service", lambda: engine_)
    service = make_service()
    service.engine = engine_
    return service


async def turn(client, service, message="Configure R1", *, mode="review", conversation_id=None):
    body = {"message": message, "lab": LAB, "mode": mode}
    if conversation_id:
        body["conversation_id"] = conversation_id
    response = await client.post(f"{BASE}/turns", json=body)
    assert response.status_code == 202, response.text
    turn_id = response.json()["data"]["id"]
    await service._turns[turn_id].task
    await service.settle()
    snapshot = (await client.get(f"{BASE}/turns/{turn_id}")).json()["data"]
    events = parse_sse((await client.get(f"{BASE}/turns/{turn_id}/events")).text)
    return snapshot, events


async def request(client, service, name, conversation_id=None, **args):
    service.script.steps[:0] = [use(call(name, **args)), say("Waiting for your approval.")]
    snapshot, events = await turn(client, service, conversation_id=conversation_id)
    return snapshot, events, payload(tool_messages(service.script.calls[-1])[-1])


async def plan_of(client, service, name="apply_console_config", conversation_id=None, **args):
    if name == "apply_console_config" and not args:
        args = {"node_id": 1, "lines": LINES}
    snapshot, _events, result = await request(client, service, name, conversation_id, **args)
    assert "untrusted_data" in result, result
    plan_id = result["untrusted_data"]["plan_id"]
    return (await client.get(f"{BASE}/plans/{plan_id}")).json()["data"], snapshot


async def apply(client, plan_id, body=None):
    if body is None:
        return await client.post(f"{BASE}/plans/{plan_id}/apply")
    return await client.post(f"{BASE}/plans/{plan_id}/apply", json=body)


# -- offered only where it can work ---------------------------------------------------------


async def test_the_tools_exist_only_in_review_with_console_access_and_a_config_profile(client, console, monkeypatch):
    service = console
    service.script.steps[:] = [say("ok")]
    await turn(client, service, mode="review")
    assert agent.CONSOLE_CONFIG_TOOLS <= set(service.script.calls[-1]["tools"])
    system = service.script.calls[-1]["messages"][0]["content"]
    assert "apply_console_config" in system and "Do not include the commands that enter or leave" in system

    service.script.steps[:] = [use(call("apply_console_config", node_id=1, lines=["hostname R9"])), say("I cannot.")]
    observed, _ = await turn(client, service, mode="observe")
    assert not agent.CONSOLE_CONFIG_TOOLS & set(service.script.calls[-2]["tools"])
    assert observed["steps"][0]["status"] == "refused" and observed["steps"][0]["label"].endswith(": refused")
    assert not service.engine.calls and not service._plans

    monkeypatch.setattr(get_settings(), "LAB_ASSISTANT_CONSOLE_ENABLED", False)
    service.script.steps[:] = [say("ok")]
    await turn(client, service, mode="review")
    assert not agent.CONSOLE_CONFIG_TOOLS & set(service.script.calls[-1]["tools"])

    monkeypatch.setattr(get_settings(), "LAB_ASSISTANT_CONSOLE_ENABLED", True)
    bare = dataclasses.replace(profiles()["ios"], config=None)
    monkeypatch.setattr(console_profiles, "profile_for_node", lambda node: bare)
    service.script.steps[:] = [say("ok")]
    await turn(client, service, mode="review")
    assert not agent.CONSOLE_CONFIG_TOOLS & set(service.script.calls[-1]["tools"])


# -- the request -----------------------------------------------------------------------------


async def test_the_plan_previews_the_exact_lines_awaiting_approval(client, console, audit_events):
    plan, snapshot = await plan_of(client, console)
    assert plan["kind"] == "console_config" and plan["review"] is True and plan["valid"] is True
    assert plan["destructive"] is False and plan["confirm_required"] is False
    diff = plan["preview"]["diff"]
    assert diff["node"] == {"node_id": 1, "name": "R1"}
    assert diff["profile"]["id"] == "ios" and diff["save"] is False and diff["apply_mode"] == "line_by_line"
    assert [entry["line"] for entry in diff["lines"]] == LINES and [e["index"] for e in diff["lines"]] == [0, 1, 2]
    assert "no rollback" in diff["note"] and diff["prompt"] is None
    assert plan["preview"]["changes_device"] is True
    text = plan["preview"]["text"]
    assert all(line in text for line in LINES) and "this changes the device's configuration" in text
    assert plan["design"] == {"node_id": 1, "lines": LINES, "save": False}
    assert snapshot["steps"][0]["label"] == "Type 3 configuration lines on R1: awaiting approval"
    assert not console.engine.calls
    created = next(entry for entry in audit_events if entry.event == "assistant.plan")
    assert created.detail["kind"] == "console_config" and SECRET not in json.dumps(created.detail)


async def test_refused_lines_come_back_with_their_indexes(client, console):
    _s, _e, result = await request(client, console, "apply_console_config", node_id=1,
                                   lines=["interface Ethernet0/1", "end", "do show run", "description ok"])
    assert result["error"]["reason"] == "lines_refused"
    fields = result["untrusted_details"]["fields"]
    assert [field["index"] for field in fields] == [1, 2]
    # Lines count from 1 in what the model reads, as on the card and in the docs.
    assert "line 2:" in result["untrusted_message"] and "line 3:" in result["untrusted_message"]
    assert "line 1:" not in result["untrusted_message"]
    assert not console._plans


@pytest.mark.parametrize("args,reason", [
    ({"node_id": 1, "lines": []}, "invalid_request"),
    ({"node_id": 1, "lines": ["x"] * 51}, "invalid_request"),
    ({"node_id": 1, "lines": "hostname R9"}, "invalid_request"),
    ({"node_id": 1, "lines": ["hostname R9"], "save": "yes"}, "invalid_request"),
    ({"node_id": 1, "lines": ["hostname R9"], "lab": "/x.json"}, "invalid_request"),
    ({"node_id": 9, "lines": ["hostname R9"]}, "node_missing"),
])
async def test_odd_arguments_are_refused_cleanly(client, console, args, reason):
    _s, _e, result = await request(client, console, "apply_console_config", **args)
    assert result["error"]["reason"] == reason and result["error"]["code"] < 500


async def test_a_stopped_node_and_sandbox_mode_are_refused(client, console, monkeypatch):
    async def stopped(runtime, lab_id, node_ids):
        return {node_id: {"state": "stopped", "runtime_state": None, "host_id": None, "host_name": None, "error": None}
                for node_id in node_ids}

    monkeypatch.setattr(lab_operations, "_snapshot", stopped)
    _s, _e, result = await request(client, console, "apply_console_config", node_id=1, lines=["hostname R9"])
    assert result["error"]["reason"] == "node_not_running"
    monkeypatch.setattr(host_net, "sandbox_mode", lambda: True)
    _s, _e, result = await request(client, console, "save_node_config", node_id=1)
    assert result["error"]["reason"] == "unavailable_in_sandbox"
    assert not console._plans


async def test_save_node_config_is_a_plan_with_no_lines_that_saves(client, console):
    plan, snapshot = await plan_of(client, console, "save_node_config", node_id=1)
    assert plan["design"] == {"node_id": 1, "lines": [], "save": True}
    assert plan["preview"]["diff"]["lines"] == [] and plan["preview"]["summary"] == "save R1's configuration"
    assert snapshot["steps"][0]["label"] == "Save R1's configuration: awaiting approval"
    response = await apply(client, plan["id"])
    assert response.status_code == 200, response.text
    assert console.engine.calls[0]["lines"] == [] and console.engine.calls[0]["save"] is True


# -- binding -----------------------------------------------------------------------------------


async def test_a_recreated_node_tampered_lines_or_another_profile_stale_the_plan(client, console, labs, monkeypatch):
    service = console
    recreated, _ = await plan_of(client, service)
    tampered, _ = await plan_of(client, service)
    renamed_elsewhere, _ = await plan_of(client, service)

    def recreate(document):
        document["nodes"]["1"]["extras"]["uuid"] = "u-new"
        document["meta"]["revision"] += 1

    rewrite(labs, recreate)
    response = await apply(client, recreated["id"])
    assert response.status_code == 409 and response.json()["reason"] == "plan_stale"
    assert "replaced" in response.json()["message"]

    rewrite(labs, lambda document: document["nodes"]["1"]["extras"].update(uuid="u-1"))
    service._plans[tampered["id"]].design["lines"][2] = "username admin privilege 15 secret 0 other"
    response = await apply(client, tampered["id"])
    assert response.status_code == 409 and "differ from the ones reviewed" in response.json()["message"]

    vyos = profiles()["vyos"]
    monkeypatch.setattr(console_profiles, "profile_for_node", lambda node: vyos)
    response = await apply(client, renamed_elsewhere["id"])
    assert response.status_code == 409 and "console profile changed" in response.json()["message"]
    assert not service.engine.calls


async def test_a_new_revision_alone_does_not_stale_it_but_a_rename_of_the_node_does(client, console, labs):
    plan, _ = await plan_of(client, console)
    rewrite(labs, lambda document: document["meta"].update(revision=document["meta"]["revision"] + 3))
    assert (await client.get(f"{BASE}/plans/{plan['id']}")).json()["data"]["valid"] is True
    rewrite(labs, lambda document: document["nodes"]["1"].update(name="Edge"))
    response = await apply(client, plan["id"])
    assert response.status_code == 409 and "renamed" in response.json()["message"]
    assert not console.engine.calls


# -- apply ---------------------------------------------------------------------------------------


async def test_apply_types_the_approved_lines_once_and_keeps_only_redacted_lines(
    client, console, audit_events,
):
    service = console
    plan, snapshot = await plan_of(client, service)
    assert SECRET in json.dumps(plan)  # the card shows exactly what will be typed
    response = await apply(client, plan["id"])
    assert response.status_code == 200, response.text
    assert service.engine.calls == [{
        "user": "alice", "node_id": 1, "lines": LINES, "save": False, "expected_host": None,
        "lab_file": str(Path(get_settings().LABS_DIR).resolve() / LAB),
    }]
    stored = response.json()["data"]["console_config"]
    assert stored["status"] == "applied" and stored["counts"] == {"lines": 3, "ok": 3, "error": 0, "unknown": 0,
                                                                   "not_sent": 0}
    assert [line["line"] for line in stored["lines"]] == ["interface [redacted]", "description [redacted]",
                                                          "tacacs-server [redacted]"]
    again = await apply(client, plan["id"])
    assert again.status_code == 200 and again.json()["data"]["replayed"] is True
    assert len(service.engine.calls) == 1

    view = (await client.get(f"{BASE}/plans/{plan['id']}")).json()["data"]
    conversation = (await client.get(f"{BASE}/conversations/{snapshot['conversation_id']}")).json()["data"]
    for shown in (view, conversation, service._plans[plan["id"]].args, service._plans[plan["id"]].design):
        assert SECRET not in json.dumps(shown)
    notes = service._conversations[snapshot["conversation_id"]].pending_outcomes
    assert SECRET not in json.dumps(notes)
    trail = [entry for entry in audit_events if entry.event.startswith(("assistant.", "console."))]
    assert {"assistant.plan", "assistant.apply", "console.config"} <= {entry.event for entry in trail}
    assert SECRET not in json.dumps([entry.detail for entry in trail]) and "description" not in json.dumps(
        [entry.detail for entry in trail if entry.event.startswith("assistant.")])
    applied = next(entry for entry in trail if entry.event == "assistant.apply")
    assert applied.detail["kind"] == "console_config" and applied.detail["lines"] == 3 and applied.detail["ok"] == 3


async def test_a_concurrent_apply_is_busy(client, console):
    plan, _ = await plan_of(client, console)
    console.engine.gate = asyncio.Event()
    first = asyncio.create_task(apply(client, plan["id"]))
    assert await until(lambda: console.engine.calls), "the first apply never reached the engine within 5 s"
    busy = await apply(client, plan["id"])
    assert busy.status_code == 409 and busy.json()["reason"] == "busy"
    console.engine.gate.set()
    assert (await first).status_code == 200 and len(console.engine.calls) == 1


async def test_an_engine_refusal_types_nothing_and_keeps_the_plan(client, console):
    plan, _ = await plan_of(client, console)
    console.engine.refusal = "console_in_use"
    response = await apply(client, plan["id"])
    assert response.status_code == 409 and response.json()["reason"] == "console_in_use"
    assert console._plans[plan["id"]].status == "proposed"
    console.engine.refusal = None
    assert (await apply(client, plan["id"])).status_code == 200


@pytest.mark.parametrize("reason", ["nested_session", "config_enter_failed", "console_disconnected", "cancelled"])
async def test_a_run_that_configured_nothing_keeps_the_plan_approvable(client, console, reason):
    plan, _ = await plan_of(client, console)
    console.engine.untouched = reason

    response = await apply(client, plan["id"])

    assert response.status_code == 409 and response.json()["reason"] == reason
    assert response.json()["replayed"] is False
    assert console._plans[plan["id"]].status == "proposed"
    console.engine.untouched = None
    again = await apply(client, plan["id"])
    assert again.status_code == 200 and len(console.engine.calls) == 2  # the engine ran again


async def test_lost_lab_access_is_refused_before_anything_is_typed(client, console, engine):
    plan, _ = await plan_of(client, console)
    transfer_assistant_lab(engine)
    response = await apply(client, plan["id"])
    assert response.status_code == 403 and response.json()["reason"] == "access_denied"
    assert not console.engine.calls


async def test_a_failed_run_is_stored_and_the_outcome_note_is_fenced_with_each_lines_status(client, console):
    service = console
    plan, snapshot = await plan_of(client, service)
    service.engine.status = "failed"
    response = await apply(client, plan["id"])
    assert response.status_code == 409 and response.json()["reason"] == "line_failed"
    assert (await apply(client, plan["id"])).json()["replayed"] is True and len(service.engine.calls) == 1

    service.script.steps[:] = [say("Line 2 failed.")]
    await turn(client, service, "What happened?", conversation_id=snapshot["conversation_id"])
    request_text = service.script.calls[-1]["messages"][-1]["content"]
    (note,) = plan_updates(request_text)
    assert note["plan"] == plan["id"] and note["outcome"] == "failed" and note["rolled_back"] is False
    assert [(line["line"], line["status"]) for line in note["lines"]] == [
        ("interface [redacted]", "ok"), ("description [redacted]", "error"), ("tacacs-server [redacted]", "error"),
    ]
    assert SECRET not in request_text
    assert request_text.endswith(said("What happened?"))


async def test_checking_again_rebinds_and_an_old_approval_is_refused(client, console, labs):
    plan, _ = await plan_of(client, console)
    rewrite(labs, lambda document: document["meta"].update(revision=document["meta"]["revision"] + 1))
    checked = (await client.post(f"{BASE}/plans/{plan['id']}/refresh")).json()["data"]
    assert checked["valid"] is True and checked["lab"]["revision"] == plan["lab"]["revision"] + 1
    response = await apply(client, plan["id"], {"revision": plan["lab"]["revision"]})
    assert response.status_code == 409 and response.json()["reason"] == "plan_changed" and not console.engine.calls


# -- through the real engine ------------------------------------------------------------------------


def typed_in_configuration(submitted):
    """What reached the device between entering and leaving configuration mode (checks around it may vary)."""
    start = submitted.index("configure terminal") + 1
    return submitted[start:submitted.index("end", start)]



@pytest.fixture
def real_engine(config_env, monkeypatch):
    settings = get_settings()
    for name, value in (
        ("LAB_ASSISTANT_ENABLED", True), ("LAB_ASSISTANT_BASE_URL", "http://model.test/v1"),
        ("LAB_ASSISTANT_MODEL", "m"), ("LAB_ASSISTANT_CONSOLE_ENABLED", True), ("LAB_ASSISTANT_TOOLS_ENABLED", True),
    ):
        monkeypatch.setattr(settings, name, value)

    async def make(fake):
        env = await config_env(fake)
        monkeypatch.setattr(lcc, "get_console_command_service", lambda: env.service)
        data = json.loads(Path(env.lab_file).read_text())
        data.update(networks={}, links=[], schema_version=2)
        Path(env.lab_file).write_text(json.dumps(data))
        service = LabAssistantService()
        now = time.time()
        conversation = Conversation(id="c" * 32, user=ADMIN.username, lab=Path(env.lab_file).name, created_at=now,
                                    updated_at=now)
        service._conversations[conversation.id] = conversation
        turn_ = Turn(id="t" * 32, principal=ADMIN, conversation_id=conversation.id, lab=conversation.lab,
                     credential=None, created_at=now, mode=agent.MODE_REVIEW)
        return env, service, conversation, turn_

    return make


async def test_the_real_engine_types_exactly_the_approved_lines_and_nothing_secret_is_kept(real_engine, audit_events):
    env, service, conversation, turn_ = await real_engine(FakeIol(setup=False, mode="privileged"))
    lines = ["interface Ethernet0/1", "description to R2", f"tacacs-server key {SECRET}"]
    plan = await service._create_review_plan(turn_, conversation, "apply_console_config",
                                             {"node_id": NODE_ID, "lines": lines, "save": True})
    assert [entry["line"] for entry in plan.preview["diff"]["lines"]] == lines

    status, body = await service.apply_plan(ADMIN, plan.id, request=None, db=None)

    assert status == 200, body
    assert typed_in_configuration(env.fake.submitted) == lines
    assert env.fake.submitted.count("write memory") == 1 and env.fake.saved == env.fake.config_lines
    result = body["console_config"]
    assert result["status"] == "applied" and result["saved"] is True and result["prompt"]
    assert SECRET not in json.dumps(body) and SECRET not in json.dumps(service._plan_view(plan))
    assert SECRET not in json.dumps(conversation.pending_outcomes)
    await service.settle()
    assert SECRET not in json.dumps([entry.detail for entry in audit_events])
    await env.settled()


async def test_the_real_engine_saves_only_for_save_node_config(real_engine):
    env, service, conversation, turn_ = await real_engine(FakeIol(setup=False, mode="privileged"))
    plan = await service._create_review_plan(turn_, conversation, "save_node_config", {"node_id": NODE_ID})

    status, body = await service.apply_plan(ADMIN, plan.id, request=None, db=None)

    assert status == 200, body
    assert "configure terminal" not in env.fake.submitted and env.fake.submitted.count("write memory") == 1
    assert body["console_config"]["saved"] is True and body["console_config"]["lines"] == []
    await env.settled()


async def test_a_discarded_or_expired_plan_keeps_no_full_line(client, console):
    service = console
    discarded, _ = await plan_of(client, service)
    await client.delete(f"{BASE}/plans/{discarded['id']}")
    expired, _ = await plan_of(client, service)
    service._plans[expired["id"]].expires_at = 0
    service._purge()
    for plan_id in (discarded["id"], expired["id"]):
        plan = service._plans[plan_id]
        assert SECRET not in json.dumps([plan.design, plan.args, plan.preview])
        assert plan.design["lines"][2] == "tacacs-server [redacted]"
    assert not service.engine.calls


# -- security review fixes -------------------------------------------------------------------------


def _views(client):
    async def collect(turn_ids, plan_id, conversation_id, service):
        shown = []
        for turn_id in turn_ids:
            shown.append((await client.get(f"{BASE}/turns/{turn_id}")).text)
            shown.append((await client.get(f"{BASE}/turns/{turn_id}/events")).text)
        shown.append((await client.get(f"{BASE}/conversations/{conversation_id}")).text)
        shown.append(json.dumps(service._plan_view(service._plans[plan_id])))
        shown.append(json.dumps(service._conversations[conversation_id].pending_outcomes))
        return "\n".join(shown)
    return collect


@pytest.mark.parametrize("ending", ["apply", "discard", "expire"])
async def test_no_copy_of_a_secret_line_survives_the_end_of_the_plan(client, console, audit_events, ending):
    service = console
    service.script.steps[:] = [
        use(call("apply_console_config", node_id=1, lines=LINES)),
        say(f"I will type `{LINES[2]}` once you approve."),
    ]
    response = await client.post(f"{BASE}/turns", json={
        "message": f"Set the TACACS key to {SECRET}", "lab": LAB, "mode": "review",
    })
    turn_id = response.json()["data"]["id"]
    await service._turns[turn_id].task
    await service.settle()
    snapshot = (await client.get(f"{BASE}/turns/{turn_id}")).json()["data"]
    plan_id = snapshot["plan_ids"][0]
    # The step never showed the lines, even while the plan waited.
    assert SECRET not in json.dumps(snapshot["steps"])
    assert snapshot["steps"][0]["detail"]["args"] == {"node_id": "1", "lines": "3 lines", "save": "false"}
    assert json.loads(snapshot["steps"][0]["detail"]["result_preview"]) == {
        "plan_id": plan_id, "kind": "console_config", "status": "awaiting_approval",
        "summary": "3 configuration lines on R1",
    }
    # The approval card does show them, until the plan ends.
    assert SECRET in (await client.get(f"{BASE}/plans/{plan_id}")).text

    if ending == "apply":
        assert (await apply(client, plan_id)).status_code == 200
    elif ending == "discard":
        assert (await client.delete(f"{BASE}/plans/{plan_id}")).status_code == 200
    else:
        service._plans[plan_id].expires_at = 0
        service._purge()
    await service.settle()

    shown = await _views(client)([turn_id], plan_id, snapshot["conversation_id"], service)
    assert SECRET not in shown and "tacacs-server key S3" not in shown
    assert "tacacs-server [redacted]" in shown
    assert SECRET not in json.dumps([entry.detail for entry in audit_events])
    # Later turns read the scrubbed history only.
    service.script.steps[:] = [say("ok")]
    await turn(client, service, "Thanks", conversation_id=snapshot["conversation_id"])
    assert SECRET not in json.dumps(service.script.calls[-1]["messages"])


async def test_a_console_showing_a_session_to_another_device_is_refused_when_asked(client, console):
    console.engine.screen = "Router#\nRouter#telnet 10.0.0.2\nTrying 10.0.0.2 ... Open\n\nR2#"
    _s, _e, result = await request(client, console, "apply_console_config", node_id=1, lines=["hostname R9"])
    assert result["error"]["reason"] == "nested_session" and not console._plans


async def test_the_device_shown_on_the_open_console_is_pinned_at_apply(client, console):
    console.engine.screen = "Router#telnet 10.0.0.2\nR2#exit\n\n[Connection to 10.0.0.2 closed by foreign host]\nRouter#"
    plan, _ = await plan_of(client, console)
    diff = plan["preview"]["diff"]
    assert (diff["prompt"], diff["host"], diff["device_confirmed"], diff["device_source"]) == (
        "Router#", "Router", True, "your open console",
    )
    assert "device: Router# (your open console)" in plan["preview"]["text"]
    assert (await apply(client, plan["id"])).status_code == 200
    assert console.engine.calls[0]["expected_host"] == "Router"


async def test_an_unconfirmed_device_is_marked_and_a_session_opened_since_refuses_the_apply(client, console):
    plan, _ = await plan_of(client, console)
    diff = plan["preview"]["diff"]
    assert diff["device_confirmed"] is False and diff["host"] is None
    assert "device not confirmed" in plan["preview"]["text"]
    console.engine.screen = "Router#ssh -l admin 10.0.0.2\nPassword: "
    response = await apply(client, plan["id"])
    assert response.status_code == 409 and response.json()["reason"] == "nested_session"
    assert not console.engine.calls and console._plans[plan["id"]].status == "proposed"
    console.engine.screen = None
    assert (await apply(client, plan["id"])).status_code == 200
    assert console.engine.calls[0]["expected_host"] is None


async def test_the_last_run_tells_the_device_and_the_host_name_its_lines_set(client, console):
    console.engine.screen = "Router#"
    first, snapshot = await plan_of(client, console, node_id=1, lines=["hostname Core", "interface Ethernet0/1"])
    assert (await apply(client, first["id"])).status_code == 200
    console.engine.screen = None
    second, _ = await plan_of(client, console, conversation_id=snapshot["conversation_id"])
    diff = second["preview"]["diff"]
    assert (diff["host"], diff["device_source"]) == ("Core", "the last configuration run")
    assert (await apply(client, second["id"])).status_code == 200
    assert console.engine.calls[-1]["expected_host"] == "Core"


async def test_a_failed_run_keeps_its_status_and_its_counts_reach_the_audit(client, console, audit_events):
    plan, _ = await plan_of(client, console)
    console.engine.status = "failed"
    assert (await apply(client, plan["id"])).status_code == 409
    result = (await client.get(f"{BASE}/plans/{plan['id']}")).json()["data"]["result"]
    assert result["status"] == "failed" and result["reason"] == "line_failed" and result["code"] == 409
    assert result["counts"] == {"lines": 3, "ok": 1, "error": 2, "unknown": 0, "not_sent": 0}
    failed = next(entry for entry in audit_events if entry.event == "assistant.apply")
    assert failed.outcome == "failed" and (failed.detail["ok"], failed.detail["error"]) == (1, 2)


async def test_outcome_notes_are_bounded_and_never_crowd_out_the_users_words(client, console):
    message = service_module.Message(id="m", role="user", text="Please continue with the next step", at=0.0,
                                     outcomes=[{"plan": f"p{index}", "lines": "x" * 1400} for index in range(40)])
    told = service_module._told(message)
    assert told.endswith(said("Please continue with the next step"))
    block = json.loads(told.split("\n", 2)[1])["untrusted_data"]["plan_updates"]
    assert len(told) < service_module.PLAN_UPDATES_MAX_CHARS + 200
    assert block[0].endswith("earlier plan update(s) left out") and block[-1]["plan"] == "p39"
    history = service_module._told(message, 2000)
    assert len(history) <= 2000 and history.endswith("Please continue with the next step")
    note = service_module._console_note(service_module.Plan(
        id="p", user="u", conversation_id="c", design={}, target="t", preview={}, created_at=0, expires_at=0,
        kind="console_config", result={"lines": [{"index": i, "line": "x [redacted]", "status": "ok",
                                                  "output": "y" * 400} for i in range(50)]},
    ), "applied")
    assert len(json.dumps(note)) <= service_module.CONSOLE_NOTE_CHARS


async def test_console_rules_send_configuration_through_the_request_tool_only(client, console):
    console.script.steps[:] = [say("ok")]
    await turn(client, console, mode="review")
    system = console.script.calls[-1]["messages"][0]["content"]
    assert "Change configuration only with apply_console_config" in system
    assert "Never try to change configuration through the console" not in system
    console.script.steps[:] = [say("ok")]
    await turn(client, console, mode="observe")
    assert "Never try to change configuration through the console" in console.script.calls[-1]["messages"][0]["content"]


async def test_an_approval_of_an_earlier_binding_is_refused_even_at_the_same_revision(client, console):
    plan, _ = await plan_of(client, console)
    assert plan["binding_version"] == 1
    checked = (await client.post(f"{BASE}/plans/{plan['id']}/refresh")).json()["data"]
    assert checked["binding_version"] == 2 and checked["lab"]["revision"] == plan["lab"]["revision"]
    response = await apply(client, plan["id"], {"revision": plan["lab"]["revision"], "binding_version": 1})
    assert response.status_code == 409 and response.json()["reason"] == "plan_changed" and not console.engine.calls
    assert (await apply(client, plan["id"], {"binding_version": 0})).status_code == 422
    response = await apply(client, plan["id"], {"revision": plan["lab"]["revision"], "binding_version": 2})
    assert response.status_code == 200


# -- the device, through the real engine --------------------------------------------------------------


async def _open_console(env):
    session, viewer = await env.browser("admin")
    await viewer.type("\r")
    await viewer.wait_for("Router#")
    return session, viewer


async def test_real_engine_refuses_a_console_inside_a_session_to_another_device(real_engine):
    env, service, conversation, turn_ = await real_engine(FakeIol(setup=False, mode="privileged"))
    _session, viewer = await _open_console(env)
    await viewer.type("telnet 10.0.0.2\r")
    await viewer.wait_for("Password:")
    await viewer.type("r2\r")
    await viewer.wait_for("R2>")
    await asyncio.sleep(0.3)
    with pytest.raises(service_module.AssistantRefusal) as refused:
        await service._create_review_plan(turn_, conversation, "apply_console_config",
                                          {"node_id": NODE_ID, "lines": ["interface Ethernet0/1"]})
    assert refused.value.reason == "nested_session"
    assert env.fake.config_lines == []


async def test_real_engine_refuses_another_device_than_the_one_reviewed(real_engine):
    env, service, conversation, turn_ = await real_engine(FakeIol(setup=False, mode="privileged"))
    _session, viewer = await _open_console(env)
    await asyncio.sleep(0.3)
    plan = await service._create_review_plan(turn_, conversation, "apply_console_config",
                                             {"node_id": NODE_ID, "lines": ["interface Ethernet0/1"]})
    assert plan.preview["diff"]["host"] == "Router"
    env.fake.hostname = "Other"
    await viewer.type("\r")
    await viewer.wait_for("Other#")
    await asyncio.sleep(0.3)

    status, body = await service.apply_plan(ADMIN, plan.id, request=None, db=None)

    assert status == 409 and body["reason"] == "wrong_device", body
    assert env.fake.config_lines == [] and plan.status == "proposed"
    await env.settled()


async def test_real_engine_applies_on_the_reviewed_device(real_engine):
    env, service, conversation, turn_ = await real_engine(FakeIol(setup=False, mode="privileged"))
    _session, _viewer = await _open_console(env)
    await asyncio.sleep(0.3)
    plan = await service._create_review_plan(turn_, conversation, "apply_console_config",
                                             {"node_id": NODE_ID, "lines": ["interface Ethernet0/1", "no shutdown"]})
    assert plan.preview["diff"]["device_confirmed"] is True

    status, body = await service.apply_plan(ADMIN, plan.id, request=None, db=None)

    assert status == 200, body
    assert body["console_config"]["via"] == "shared" and body["console_config"]["prompt"] == "Router#"
    assert env.fake.config_lines == ["interface Ethernet0/1", "no shutdown"]
    await env.settled()


# -- re-review fixes --------------------------------------------------------------------------------


async def _turn_paused_after(client, service, *, first_call, reply, message="Configure R1"):
    """Start a review turn whose model asks for ``first_call``, then waits at its next call until released."""
    gate = asyncio.Event()

    async def wait_then_answer(_info):
        await gate.wait()
        return say(reply)

    service.script.steps[:] = [use(first_call), wait_then_answer]
    response = await client.post(f"{BASE}/turns", json={"message": message, "lab": LAB, "mode": "review"})
    turn_id = response.json()["data"]["id"]
    assert await until(lambda: service._turns[turn_id].plan_ids), "the turn never stored its plan within 5 s"
    return turn_id, gate


async def test_a_plan_cannot_be_applied_while_its_own_turn_is_still_running(client, console):
    service = console
    turn_id, gate = await _turn_paused_after(
        client, service, first_call=call("apply_console_config", node_id=1, lines=LINES), reply="Waiting.",
    )
    plan_id = service._turns[turn_id].plan_ids[0]
    response = await apply(client, plan_id)
    assert response.status_code == 409 and response.json()["reason"] == "turn_running"
    assert "Wait for the answer to finish" in response.json()["message"]
    assert service._plans[plan_id].status == "proposed" and not service.engine.calls
    gate.set()
    await service._turns[turn_id].task
    assert (await apply(client, plan_id)).status_code == 200


async def test_a_plan_that_ends_while_its_turn_runs_leaves_no_secret_in_what_the_turn_writes_after(client, console):
    service = console
    turn_id, gate = await _turn_paused_after(
        client, service, first_call=call("apply_console_config", node_id=1, lines=LINES),
        reply=f"Discarded the request to type {LINES[2]} (secret {SECRET}).",
    )
    plan_id = service._turns[turn_id].plan_ids[0]
    assert (await client.delete(f"{BASE}/plans/{plan_id}")).status_code == 200
    gate.set()
    await service._turns[turn_id].task
    await service.settle()
    conversation_id = service._turns[turn_id].conversation_id
    shown = await _views(client)([turn_id], plan_id, conversation_id, service)
    assert SECRET not in shown and "Discarded the request to type tacacs-server [redacted]" in shown
    service.script.steps[:] = [say("ok")]
    await turn(client, service, "Next", conversation_id=conversation_id)
    assert SECRET not in json.dumps(service.script.calls[-1]["messages"])


PARAPHRASED = [
    "snmp-server community s3cretcomm RO",
    "crypto isakmp key K3yValue99 address 10.0.0.2",
    "password cisco",
]


async def test_secret_values_are_removed_even_where_a_reply_paraphrases_them(client, console):
    service = console
    service.script.steps[:] = [
        use(call("apply_console_config", node_id=1, lines=PARAPHRASED)),
        say("I set the read-only community to s3cretcomm, the isakmp key to K3yValue99 for peer 10.0.0.2, "
            "and the line password to cisco."),
    ]
    response = await client.post(f"{BASE}/turns", json={
        "message": "Set community s3cretcomm, isakmp key K3yValue99 for 10.0.0.2 and password cisco. "
                   "Then check that 10.0.0.2 answers ping.",
        "lab": LAB, "mode": "review",
    })
    turn_id = response.json()["data"]["id"]
    await service._turns[turn_id].task
    await service.settle()
    plan_id = service._turns[turn_id].plan_ids[0]
    assert (await apply(client, plan_id)).status_code == 200
    conversation_id = service._turns[turn_id].conversation_id
    shown = await _views(client)([turn_id], plan_id, conversation_id, service)
    for secret in ("s3cretcomm", "K3yValue99", "cisco"):
        assert secret not in shown, secret
    # An address is not a secret: it stays, here and in an unrelated sentence.
    assert "for peer 10.0.0.2" in shown and "check that 10.0.0.2 answers ping" in shown
    service.script.steps[:] = [say("ok")]
    await turn(client, service, "Next", conversation_id=conversation_id)
    sent = json.dumps(service.script.calls[-1]["messages"])
    assert not any(secret in sent for secret in ("s3cretcomm", "K3yValue99", "cisco"))
    assert "10.0.0.2 answers ping" in sent


async def test_scrub_targets_skip_addresses_numbers_and_keywords():
    ios = profiles()["ios"]
    targets = service_module._scrub_targets(ios, ["ip address 10.0.0.2 255.255.255.0", "description uplink to R2"])
    assert not any(target in ("10.0.0.2", "255.255.255.0", "10.0.0.2 255.255.255.0", "address 10.0.0.2 255.255.255.0")
                   for target in targets)
    assert "uplink to R2" in targets
    assert {"s3cretcomm", "K3yValue99", "cisco"} <= set(service_module._scrub_targets(ios, PARAPHRASED))
    assert "S3cr3t-Pa55" in service_module._scrub_targets(ios, [f"tacacs-server key {SECRET}"])


async def test_the_last_run_as_a_device_source_is_only_the_users_own(client, console, who, engine):
    console.engine.screen = "Router#"
    first, _ = await plan_of(client, console, node_id=1, lines=["hostname Core"])
    assert (await apply(client, first["id"])).status_code == 200
    console.engine.screen = None
    transfer_assistant_lab(engine)
    who["user"] = account("bob", "user", "/team")
    other, _ = await plan_of(client, console)
    assert other["preview"]["diff"]["device_confirmed"] is False and other["preview"]["diff"]["host"] is None
