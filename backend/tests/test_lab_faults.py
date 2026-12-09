# Copyright (c) 2026 Fahad Yousuf <fahadysf@gmail.com>
# SPDX-License-Identifier: Apache-2.0

"""#564 part 5c: practice faults.

A scripted model asks for ``inject_fault`` through the real application; the
node's console profile is the shipped ``ios`` one and the console engine is
the snapshot-aware recording stand-in of the #563 tests, so every checkpoint,
configuration run and restore is asserted on what it received. Task checks
answer from a fake console whose "device output" each test chooses. The fault
store is the real one, on disk.
"""
import asyncio
import dataclasses
import json
import os
import re
import stat
from contextlib import AsyncExitStack, asynccontextmanager
from contextvars import ContextVar
from inspect import signature
from types import SimpleNamespace

import pytest

from app.config import get_settings
from app.services import console_profiles, lab_faults, lab_tasks
from app.services import lab_assistant_agent as agent
from app.services import lab_console_commands as lcc
from app.services.lab_service import LabService
from tests.api_token_fakes import account
from tests.test_console_snapshot import SnapEngine
from tests.test_lab_assistant import (
    BASE, EXISTING_FILE, EXISTING_ID, OTHER_ID, layout_lab, replace_assistant_lab_registration, transfer_assistant_lab, write_lab,
)
from tests.test_lab_assistant_agent import (  # noqa: F401 - fixtures
    ALICE,
    ROOT,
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
from tests.test_lab_assistant_autonomy import (  # noqa: F401 - fixtures
    auto_turn,
    autonomous_on,
    data_of,
    events_named,
    grant_on,
    results,
)
from tests.test_lab_assistant_console_config import apply, console, plan_of, profiles, request, turn  # noqa: F401
from tests.test_lab_build_api import labs  # noqa: F401 - fixture
from tests.test_console_snippets import until
from tests.test_lab_tasks import FakeConsole

pytestmark = pytest.mark.asyncio

LAB = EXISTING_FILE
FAULTS = f"/api/labs/{LAB}/faults"
TASKS = f"/api/labs/{LAB}/tasks"
BOB = account("bob", "user", "/team")
NAME_RE = re.compile(r"nova-[0-9a-f]{12}\.cfg")
FAULT_LINES = ["interface Ethernet0/1", "ip ospf cost 777", "shutdown"]
TITLE = "OSPF neighbor R1-R2 is down"
CHECKS = [{"node_id": 1, "command": "show ip ospf neighbor", "expect": [{"pattern": "FULL"}]}]


class FaultEngine(SnapEngine):
    """The snapshot-aware engine; ``fail_snapshot`` names the snapshot calls (1-based) whose checkpoint fails."""

    def __init__(self):
        super().__init__()
        self.fail_snapshot: set[int] = set()
        self.gates: dict[int, asyncio.Event] = {}
        # A failed run's per-line outcome, when a test sets it: ``ok``, ``error``, ``unknown`` or ``not_sent``.
        self.line_statuses: list[str] | None = None
        self.run_status = "failed"
        self.committed = None

    async def apply_config(self, **kwargs):
        if self.line_statuses is None:
            return await super().apply_config(**kwargs)
        self.order.append("apply")
        self.calls.append({"user": kwargs["user"].username, "node_id": kwargs["node_id"], "lines": list(kwargs["lines"]),
                           "save": kwargs["save"], "expected_host": kwargs.get("expected_host")})
        return lcc.ConfigRunResult(
            node_id=kwargs["node_id"], status=self.run_status, reason="line_failed",
            lines=tuple(lcc.ConfigLine(index=index, line=line, status=status, output="")
                        for index, (line, status) in enumerate(zip(kwargs["lines"], self.line_statuses))),
            committed=self.committed, saved=None, run_id="run-partial", via="headless", rolled_back=False,
            message="Line 2 reported an error.", prompt="R1#", changes_sent=any(
                status != "not_sent" for status in self.line_statuses),
        )

    async def snapshot(self, **kwargs):
        # A gate for the n-th snapshot only (1-based): the run waits there until the test opens it.
        self.snapshot_gate = self.gates.get(len(self.snapshots) + 1)
        result = await super().snapshot(**kwargs)
        if f"snap-{len(self.snapshots)}" in self.cancelled:
            # Cancelled while it ran (Stop): the engine backs out, and the checkpoint is not taken.
            return dataclasses.replace(result, status="failed", reason="cancelled", checkpoint_ok=False)
        if len(self.snapshots) in self.fail_snapshot:
            return dataclasses.replace(result, status="failed", reason="checkpoint_failed", checkpoint_ok=False)
        return result


@pytest.fixture
def faults(console, monkeypatch):
    """Review mode with console access, R1 and R2 running IOS consoles, the snapshot-aware engine, and a fake
    console for task checks."""
    engine_ = FaultEngine()
    monkeypatch.setattr(lcc, "get_console_command_service", lambda: engine_)
    console.engine = engine_
    checker = FakeConsole()
    monkeypatch.setattr(lab_tasks, "_checker", lab_tasks.TaskChecker(console=checker))
    console.checker = checker
    return console


def fault_args(**over):
    return {"node_id": 1, "lines": list(FAULT_LINES), "title": TITLE, "checks": json.loads(json.dumps(CHECKS)), **over}


async def fault_plan(client, service, **over):
    plan, _snapshot = await plan_of(client, service, "inject_fault", **fault_args(**over))
    return plan


async def injected(client, service, **over):
    """A fault requested in Review mode and approved: ``(plan, its record)``."""
    plan = await fault_plan(client, service, **over)
    response = await apply(client, plan["id"])
    assert response.status_code == 200, response.text
    (record,) = lab_faults._load(lab_faults.faults_path(lab_file()))
    return plan, record


def lab_file():
    return get_settings().LABS_DIR.resolve() / LAB


def stored_records():
    return lab_faults._load(lab_faults.faults_path(lab_file()))


async def listed(client, *, route=FAULTS):
    response = await client.get(route)
    assert response.status_code == 200, response.text
    return response.json()["data"]["faults"]


async def reveal(client, fault_id, body=None, *, route=FAULTS):
    return await client.post(f"{route}/{fault_id}/reveal", json={"confirm": True} if body is None else body)


async def restore(client, fault_id, *, route=FAULTS):
    return await client.post(f"{route}/{fault_id}/restore")


def owned_by(monkeypatch, owner):
    async def registered(self, filename):
        return SimpleNamespace(owner=owner)

    monkeypatch.setattr(LabService, "get_lab_by_filename", registered)


# -- the request -----------------------------------------------------------------------------------------------------


async def test_inject_fault_is_a_console_config_plan_whose_card_names_the_exercise(client, faults):
    service = faults
    snapshot, _events, result = await request(client, service, "inject_fault", **fault_args())
    plan_id = result["untrusted_data"]["plan_id"]
    plan = (await client.get(f"{BASE}/plans/{plan_id}")).json()["data"]

    assert plan["kind"] == "console_config" and plan["valid"] and not plan["confirm_required"]
    assert plan["preview"]["summary"] == f"Inject a practice fault on R1: {TITLE}"
    assert plan["preview"]["fault"] is True
    assert plan["preview"]["diff"]["fault"] == {"title": TITLE, "checks": 1, "check_list": [{
        "node_id": 1, "node": "R1", "command": "show ip ospf neighbor", "match": "all",
        "expect": [{"pattern": "FULL", "present": True}],
    }]}
    assert plan["design"]["fault"]["title"] == TITLE and plan["design"]["save"] is False
    # The binding covers the exact lines: the card can show them (behind its toggle) as they will be typed.
    assert [entry["line"] for entry in plan["preview"]["diff"]["lines"]] == FAULT_LINES
    # The model is given the summary only, and the timeline step neither the lines nor the checks.
    assert result["untrusted_data"]["preview"] == plan["preview"]["summary"]
    (step,) = snapshot["steps"]
    assert step["label"] == "Inject a practice fault on R1: awaiting approval"
    shown = json.dumps(step)
    assert "ip ospf cost 777" not in shown and "FULL" not in shown and "show ip ospf neighbor" not in shown
    assert step["detail"]["args"]["lines"] == "3 lines" and step["detail"]["args"]["checks"] == "1 checks"
    # Nothing is typed by the request.
    assert service.engine.calls == [] and service.engine.snapshots == []


async def test_inject_fault_is_offered_only_where_console_configuration_is(client, faults, monkeypatch):
    service = faults
    for mode, offered in (("observe", False), ("review", True)):
        service.script.steps[:] = [say("ok")]
        await turn(client, service, mode=mode)
        assert ("inject_fault" in service.script.calls[-1]["tools"]) is offered, mode
    monkeypatch.setattr(get_settings(), "LAB_ASSISTANT_CONSOLE_ENABLED", False)
    service.script.steps[:] = [say("ok")]
    await turn(client, service, mode="review")
    assert "inject_fault" not in service.script.calls[-1]["tools"]
    assert "inject_fault" in agent.CONSOLE_CONFIG_TOOLS and "inject_fault" in agent.allowed_tools("autonomous", True, True)


# -- the checkpoint before the write ---------------------------------------------------------------------------------


async def test_an_approved_fault_is_typed_only_after_a_checkpoint(client, faults, audit_events):
    service = faults
    plan, record = await injected(client, service)

    engine_ = service.engine
    assert engine_.order == ["snapshot", "apply"]
    (taken,) = engine_.snapshots
    assert NAME_RE.fullmatch(taken["checkpoint"]) and taken["user"] == "alice"
    assert engine_.calls[0]["lines"] == FAULT_LINES and engine_.calls[0]["save"] is False
    assert record["checkpoint"] == taken["checkpoint"]
    applied = (await client.get(f"{BASE}/plans/{plan['id']}")).json()["data"]
    assert applied["status"] == "applied"
    assert applied["result"]["fault"] == {"fault_id": record["fault_id"], "recorded": True, "partial": False}
    # The checkpoint's name never leaves the record and the restore card.
    assert taken["checkpoint"] not in json.dumps(applied)
    await service.settle()
    (inject,) = events_named(audit_events, "assistant.fault_inject")
    assert inject.detail == {
        "fault_id": record["fault_id"], "lab_id": EXISTING_ID, "node_id": 1, "lines": 3, "plan_id": plan["id"],
        "partial": False,
    }
    everything = json.dumps([entry.detail for entry in audit_events])
    assert "ip ospf cost 777" not in everything and taken["checkpoint"] not in everything


async def test_a_failed_checkpoint_refuses_the_fault_with_snapshot_required(client, faults):
    service = faults
    plan = await fault_plan(client, service)
    service.engine.fail_snapshot = {1}

    response = await apply(client, plan["id"])

    assert response.status_code == 409 and response.json()["reason"] == "snapshot_required", response.text
    assert service.engine.calls == [] and stored_records() == []
    again = (await client.get(f"{BASE}/plans/{plan['id']}")).json()["data"]
    assert again["status"] == "proposed" and again["valid"]
    # Once the checkpoint works, the same plan is typed.
    service.engine.fail_snapshot = set()
    assert (await apply(client, plan["id"])).status_code == 200
    assert len(stored_records()) == 1


async def test_a_console_refusal_of_the_checkpoint_is_snapshot_required_too(client, faults):
    service = faults
    plan = await fault_plan(client, service)
    service.engine.snapshot_refusal = "console_in_use"

    response = await apply(client, plan["id"])

    assert response.status_code == 409 and response.json()["reason"] == "snapshot_required"
    assert "console in use" in response.json()["message"]
    assert service.engine.calls == [] and stored_records() == []


async def test_a_profile_without_a_checkpoint_never_gets_a_fault(client, faults, monkeypatch):
    service = faults
    bare = dataclasses.replace(profiles()["ios"], snapshot=None)
    monkeypatch.setattr(console_profiles, "profile_for_node", lambda node: bare)
    _snapshot, _events, result = await request(client, service, "inject_fault", **fault_args())
    assert result["error"]["reason"] == "snapshot_required" and not service._plans

    # A profile that lost its checkpoint after the request: refused at the write, nothing typed.
    monkeypatch.setattr(console_profiles, "profile_for_node", lambda node: profiles()["ios"])
    plan = await fault_plan(client, service)
    monkeypatch.setattr(console_profiles, "profile_for_node", lambda node: bare)
    response = await apply(client, plan["id"])
    assert response.status_code == 409 and response.json()["reason"] == "snapshot_required"
    assert service.engine.calls == [] and service.engine.snapshots == []


# -- what a fault may contain ----------------------------------------------------------------------------------------


IOS_LINES = [
    ("snmp-server comm X RO", True), ("neighbor 10.0.0.2 pass X", True), ("ip ospf authentication-k X", True),
    ("ip ospf message-d 1 md5 X", True), ("pass X", True), ("username u secret X", True),
    ("snmp-server user u g v3 auth sha X priv aes 128 Y", True),
    ("standby 1 a X", True), ("standby 1 a text X", True), ("tacacs-server k X", True), ("radius-server k X", True),
    ("ppp chap p X", True), ("vrrp 1 a X", True), ("snmp-server h 10.0.0.9 X", True), ("snmp-s ho 10.0.0.9 X", True),
    ("crypto ipsec spi 256 esp sha1 X", True), ("set-key X", True), ("no password", True),
    # Critic round 4: PINs, and SNMP lines abbreviated to three letters.
    ("user-pin X", True), ("user-p X", True), ("admin-pin X", True), ("so-pin X", True), ("so-pi X", True),
    ("snm h 10.0.0.9 X", True), ("snm user u g v3", True), ("snm comm X", True),
    ("snmp-server enable traps", False), ("ip ospf hello-interval 5", False),
    # Critic round 3: every word counts, the first after the verbs too.
    ("crypto ikev2 keyring KR", False), ("peer R2", False), ("p X", True), ("area-passw X", True), ("domain-p X", True),
    ("ar X", True), ("dom X", True), ("no p X", True), ("no no p X", True),
    ("crypto isakmp client configuration group G", False), ("k X", True),
    # Harmless lines refused all the same (documented).
    ("set community 65000:100", True), ("match community 10", True), ("key chain K1", True),
    ("ip ospf authentication null", True), ("ip ospf authentication message-digest", True),
    # Allowed in their safe context (coordinator decision): an area id after `area`, `domain name|lookup|list`, `to`.
    ("ntp server 10.0.0.9", True), ("route-map RM permit 10", False),
    ("network 10.0.0.0 0.0.0.255 area 0", False), ("network 10.0.12.0 0.0.0.255 area 1", False),
    ("ip ospf 1 area 0.0.0.1", False), ("ip domain name lab.test", False), ("ip domain lookup", False),
    ("ip domain list lab.test", False), ("description uplink to R2", False),
    # ... and refused outside it, or abbreviated.
    ("area Zq9xPW", True), ("area", True), ("ar 1", True), ("are 1", True), ("dom name x", True),
    ("domain-p X", True), ("ip domain X", True), ("tok X", True),
    ("ip ospf network point-to-point", False),
    # Harmless lines that stay allowed.
    ("interface Ethernet0/1", False), ("shutdown", False), ("ip ospf cost 777", False),
    ("ip address 10.0.0.1 255.255.255.0", False), ("router ospf 1", False), ("passive-interface Ethernet0/1", False),
    ("ip ospf priority 0", False), ("snmp-server location lab", False), ("ip ospf hello-interval 5", False),
    ("standby 1 ip 10.0.0.254", False), ("vrrp 1 priority 120", False),
]
VYOS_LINES = [
    ("set system login user u authentication plaintext-password X", True),
    ("set system login user u authentication encrypted-password X", True),
    ("set vpn ipsec authentication psk P secret X", True),
    ("set vpn ipsec site-to-site peer P authentication pre-shared-secret X", True),
    ("set service snmp community X authorization ro", True),
    ("set interfaces wireguard wg0 private X", True), ("set interfaces wireguard wg0 private-ke X", True),
    ("set interfaces wireless wlan0 security wpa passphr X", True), ("set interfaces ethernet eth0 mka ca X", True),
    ("set interfaces ethernet eth0 mka ckn X", True), ("set service https api keys id x key X", True),
    ("set protocols bgp neighbor 10.0.0.2 password X", True), ("set system login user u authentication otp key X", True),
    # Critic round 3.
    ("set vpn ipsec site-to-site peer R2 pres X", True), ("set vpn ipsec site-to-site peer R2 presh X", True),
    ("set vpn ipsec site-to-site peer R2 preshared-k X", True),
    ("set protocols ospf area 0 network 10.0.0.0/24", False), ("set protocols ospf area 1 network 10.0.12.0/24", False),
    ("set protocols isis area-passw X", True), ("set protocols ospf ar 1 network 10.0.12.0/24", True),
    # Refused all the same (documented): an inner `set` reads as an abbreviation of set-key.
    ("set policy route-map RM rule 10 set metric 50", True),
    # Allowed.
    ("set interfaces ethernet eth1 disable", False), ("set interfaces ethernet eth1 address 10.0.0.1/24", False),
    ("set protocols ospf interface eth1 cost 50", False), ("delete interfaces ethernet eth1 disable", False),
    # Verbs are stripped however often they repeat (`set` alone would read as an abbreviation of set-key).
    ("set set interfaces ethernet eth1 disable", False),
]


@pytest.mark.parametrize("profile,line,secret", [("ios", *case) for case in IOS_LINES]
                         + [("vyos", *case) for case in VYOS_LINES])
async def test_credential_words_and_their_abbreviations(profile, line, secret):
    from app.services.lab_assistant import _carries_secret

    assert _carries_secret(profiles()[profile], line) is secret, line


@pytest.mark.parametrize("over,reason", [
    # A line the console would redact is a credential: a fault never carries one (its record is revealed later).
    ({"lines": ["interface Ethernet0/1", "tacacs-server key S3cr3t-Pa55"]}, "lines_refused"),
    ({"lines": ["snmp-server community S3cr3t-Pa55 RO"]}, "lines_refused"),
    # Abbreviated keywords are credentials too: a console expands them.
    ({"lines": ["snmp-server comm S3cr3t-Pa55 RO"]}, "lines_refused"),
    ({"lines": ["router bgp 65000", "neighbor 10.0.0.2 pass S3cr3t-Pa55"]}, "lines_refused"),
    ({"lines": ["interface Ethernet0/1", "ip ospf authentication-k S3cr3t-Pa55"]}, "lines_refused"),
    ({"lines": ["interface Ethernet0/1", "ip ospf message-d 1 md5 S3cr3t-Pa55"]}, "lines_refused"),
    ({"lines": ["line vty 0 4", "pass S3cr3t-Pa55"]}, "lines_refused"),
    ({"lines": ["key chain K1", "key 1", "key-string S3cr3t-Pa55"]}, "lines_refused"),
    # Critic round 3: credential lines inside a block.
    ({"lines": ["crypto ikev2 keyring KR", "peer R2", "p S3cr3t-Pa55"]}, "lines_refused"),
    ({"lines": ["crypto isakmp client configuration group G", "k S3cr3t-Pa55"]}, "lines_refused"),
    ({"lines": ["router isis", "area-passw S3cr3t-Pa55"]}, "lines_refused"),
    ({"lines": ["router isis", "domain-p S3cr3t-Pa55"]}, "lines_refused"),
    ({"lines": ["interface Ethernet0/1", "no no p S3cr3t-Pa55"]}, "lines_refused"),
    ({"lines": ["username admin privilege 15 secret 0 hunter22"]}, "lines_refused"),
    ({"lines": ["do reload"]}, "lines_refused"),
    ({"lines": ["x"] * 21}, "invalid_request"),
    ({"title": "x" * 121}, "invalid_request"),
    ({"title": "line one\nline two"}, "invalid_request"),
    ({"checks": []}, "invalid_request"),
    ({"checks": CHECKS * 5}, "invalid_request"),
    ({"checks": [{**CHECKS[0], "command": "configure terminal"}]}, "command_not_read_only"),
    ({"checks": [{**CHECKS[0], "node_id": 9}]}, "unknown_node"),
    ({"checks": [{**CHECKS[0], "expect": [{"pattern": "(a+)+$"}]}]}, "bad_pattern"),
    ({"checks": [{**CHECKS[0], "status": "done"}]}, "invalid_tasks"),
    ({"save": True}, "invalid_request"),
])
async def test_fault_lines_and_checks_pass_the_same_rules(client, faults, over, reason):
    service = faults
    _snapshot, _events, result = await request(client, service, "inject_fault", **fault_args(**over))
    assert result["error"]["reason"] == reason, result
    assert not service._plans and service.engine.calls == []
    # A refused credential line never comes back in the refusal.
    assert "S3cr3t-Pa55" not in json.dumps(result) and "hunter22" not in json.dumps(result)
    if any("S3cr3t-Pa55" in line for line in over.get("lines") or []):
        # Refused for the credential, wherever the line sits in the block.
        index = next(i for i, line in enumerate(over["lines"]) if "S3cr3t-Pa55" in line)
        refused = {tuple(field["loc"]): field["message"] for field in result["untrusted_details"]["fields"]}
        assert refused.get(("lines", index)) == "a practice fault cannot carry a secret", result


# -- the record ------------------------------------------------------------------------------------------------------


async def test_the_record_is_private_and_complete(client, faults):
    service = faults
    plan, record = await injected(client, service)

    path = lab_faults.faults_path(lab_file())
    assert stat.S_IMODE(os.stat(path).st_mode) == 0o600
    assert not [name for name in os.listdir(path.parent) if name.endswith(".tmp")]
    assert re.fullmatch(r"[0-9a-f]{32}", record["fault_id"])
    assert {key: record[key] for key in ("lab_id", "node_id", "node_name", "title", "lines", "created_by", "plan_id",
                                         "state", "revealed_at", "restored_at")} == {
        "lab_id": EXISTING_ID, "node_id": 1, "node_name": "R1", "title": TITLE, "lines": FAULT_LINES,
        "created_by": "alice", "plan_id": plan["id"], "state": "active", "revealed_at": None, "restored_at": None,
    }
    assert record["checks"] == [{**CHECKS[0], "expect": [{"pattern": "FULL", "present": True}], "match": "all"}]
    assert NAME_RE.fullmatch(record["checkpoint"])
    assert record["snapshot_taken_at"] <= record["created_at"] and record["profile_id"] == "ios"


async def test_a_fault_run_that_typed_nothing_writes_no_record(client, faults):
    service = faults
    plan = await fault_plan(client, service)
    service.engine.line_statuses = ["not_sent"] * 3
    response = await apply(client, plan["id"])
    # Nothing reached the device: the plan can be approved again, and there is no fault to record.
    assert response.status_code == 409 and stored_records() == []
    assert (await client.get(f"{BASE}/plans/{plan['id']}")).json()["data"]["status"] == "proposed"


async def test_a_fault_run_still_ending_with_nothing_sent_writes_no_record(client, faults):
    service = faults
    plan = await fault_plan(client, service)
    service.engine.line_statuses, service.engine.run_status = ["not_sent"] * 3, "pending"
    response = await apply(client, plan["id"])
    assert response.status_code == 409 and stored_records() == []


async def test_a_fault_run_that_failed_after_typing_is_recorded_partial(client, faults, audit_events, make_service):
    service = faults
    plan = await fault_plan(client, service)
    service.engine.line_statuses = ["ok", "error", "not_sent"]

    response = await apply(client, plan["id"])

    assert response.status_code == 409, response.text
    (record,) = stored_records()
    assert (record["state"], record["partial"], record["sent_lines"]) == ("active", True, [0, 1])
    assert record["checkpoint"] == service.engine.snapshots[0]["checkpoint"] and record["lines"] == FAULT_LINES
    failed = (await client.get(f"{BASE}/plans/{plan['id']}")).json()["data"]
    assert failed["status"] == "failed"
    assert failed["result"]["fault"] == {"fault_id": record["fault_id"], "recorded": True, "partial": True}
    (shown,) = await listed(client)
    assert shown["partial"] is True and shown["state"] == "active"
    await service.settle()
    (inject,) = events_named(audit_events, "assistant.fault_inject")
    assert inject.detail["partial"] is True and inject.detail["lines"] == 3

    revealed = (await reveal(client, record["fault_id"])).json()["data"]
    assert revealed["lines"] == FAULT_LINES and revealed["sent_lines"] == [0, 1]

    # Restore works from the checkpoint, after a restart too.
    make_service()
    restore_plan = (await restore(client, record["fault_id"])).json()["data"]["plan"]
    assert (await apply(client, restore_plan["id"], {"confirm": True})).status_code == 200
    assert service.engine.restores[0]["checkpoint"] == record["checkpoint"]
    assert stored_records()[0]["state"] == "restored"


async def test_a_whole_fault_reveals_no_sent_lines(client, faults):
    service = faults
    _plan, record = await injected(client, service)
    assert record["partial"] is False and record["sent_lines"] is None
    assert (await reveal(client, record["fault_id"])).json()["data"]["sent_lines"] is None


async def test_the_record_outlives_the_service_and_restores_from_its_checkpoint(client, faults, make_service,
                                                                                 audit_events):
    service = faults
    _plan, record = await injected(client, service)
    checkpoint = record["checkpoint"]

    # A restart: a new service with no conversations, plans or grants.
    fresh = make_service()
    assert not fresh._plans and not fresh._conversations
    (shown,) = await listed(client)
    assert shown["fault_id"] == record["fault_id"] and shown["state"] == "active" and shown["lines"] == 3
    assert "ip ospf cost 777" not in json.dumps(shown) and checkpoint not in json.dumps(shown)

    response = await restore(client, record["fault_id"])
    assert response.status_code == 201, response.text
    plan = response.json()["data"]["plan"]
    assert plan["kind"] == "console_restore" and plan["confirm_required"]
    assert plan["preview"]["diff"]["checkpoint_file"] == checkpoint
    assert plan["preview"]["diff"]["fault"] == {"fault_id": record["fault_id"], "title": TITLE}
    note = plan["preview"]["diff"]["startup_note"]
    assert note.startswith("A restore does not touch the startup configuration. If ")
    assert "a reload brings them back" in note and "may differ from the original startup configuration" in note
    assert note not in plan["preview"]["text"]
    assert "nothing is saved to the startup configuration" in plan["preview"]["text"]
    # Asked again, the same plan waits.
    assert (await restore(client, record["fault_id"])).json()["data"]["plan"]["id"] == plan["id"]
    assert (await apply(client, plan["id"])).json()["reason"] == "confirm_required"

    response = await apply(client, plan["id"], {"confirm": True})

    assert response.status_code == 200, response.text
    (restored,) = fresh_engine_restores(faults)
    assert restored["checkpoint"] == checkpoint and restored["user"] == "alice"
    assert restored["snapshot_host"] == record["snapshot_host"]
    (after,) = stored_records()
    assert after["state"] == "restored" and after["restored_at"] is not None
    assert (await listed(client))[0]["state"] == "restored"
    assert (await restore(client, record["fault_id"])).json()["reason"] == "fault_restored"
    await fresh.settle()
    (audit,) = events_named(audit_events, "assistant.fault_restore")
    assert audit.detail == {"fault_id": record["fault_id"], "lab_id": EXISTING_ID, "node_id": 1, "plan_id": plan["id"]}
    assert audit.outcome == "success"


def fresh_engine_restores(service):
    return service.engine.restores


async def test_a_failed_restore_keeps_the_fault_open(client, faults):
    service = faults
    _plan, record = await injected(client, service)
    plan = (await restore(client, record["fault_id"])).json()["data"]["plan"]
    service.engine.restore_status = "failed"
    response = await apply(client, plan["id"], {"confirm": True})
    assert response.status_code == 409
    assert stored_records()[0]["state"] == "active"


@pytest.mark.parametrize("change", ["node_removed", "node_replaced", "lab_replaced"])
async def test_a_fault_whose_node_or_lab_changed_is_gone(client, faults, labs, change, audit_events, engine):
    service = faults
    _plan, record = await injected(client, service)
    lab = json.loads((labs / LAB).read_text())
    if change == "node_removed":
        del lab["nodes"]["1"]
    elif change == "node_replaced":
        lab["nodes"]["1"]["extras"]["uuid"] = "u-new"
    else:
        lab["id"] = OTHER_ID
        replace_assistant_lab_registration(engine)
    write_lab(labs, LAB, lab)

    response = await restore(client, record["fault_id"])

    assert response.status_code == 409 and response.json()["reason"] == "fault_gone", response.text
    # A replaced lab gets nothing written for it (its record stays as it was); it reads as gone all the same.
    assert stored_records()[0]["state"] == ("active" if change == "lab_replaced" else "gone")
    assert service.engine.restores == []
    assert (await listed(client))[0]["state"] == "gone"
    tasks = (await client.get(TASKS)).json()["data"]["tasks"]
    assert not [task for task in tasks if str(task["id"]).startswith("fault:")]
    await service.settle()
    (audit,) = events_named(audit_events, "assistant.fault_restore")
    assert audit.outcome == "failed" and audit.detail["reason"] == "fault_gone"


async def test_the_owner_of_a_new_lab_at_the_path_never_sees_the_old_labs_faults(client, faults, labs, who, engine):
    service = faults
    _plan, record = await injected(client, service)
    transfer_assistant_lab(engine)
    who["user"] = BOB
    # bob owns the lab: he sees and may reveal its fault.
    assert [fault["fault_id"] for fault in await listed(client)] == [record["fault_id"]]

    # The lab at this path is replaced by another one (still owned by bob).
    lab = json.loads((labs / LAB).read_text())
    lab["id"] = OTHER_ID
    write_lab(labs, LAB, lab)
    replace_assistant_lab_registration(engine)

    assert await listed(client) == []
    assert (await reveal(client, record["fault_id"])).status_code == 404
    assert (await restore(client, record["fault_id"])).status_code == 404
    assert stored_records()[0]["revealed_at"] is None
    # The old fault's creator cannot open the replacement private lab. Administrators still see it as gone.
    who["user"] = ALICE
    assert (await client.get(FAULTS)).status_code == 403
    who["user"] = ROOT
    assert [(fault["fault_id"], fault["state"]) for fault in await listed(client)] == [(record["fault_id"], "gone")]


async def test_a_restore_plan_goes_stale_once_the_fault_is_restored_elsewhere(client, faults):
    service = faults
    _plan, record = await injected(client, service)
    plan = (await restore(client, record["fault_id"])).json()["data"]["plan"]
    await lab_faults.update_record(lab_file(), record["fault_id"], lambda stored: stored.update(state="restored"))
    response = await apply(client, plan["id"], {"confirm": True})
    assert response.status_code == 409 and response.json()["reason"] == "plan_stale"
    assert service.engine.restores == []


# -- reveal and who may see a fault ----------------------------------------------------------------------------------


async def test_reveal_needs_confirmation_and_returns_the_lines(client, faults, audit_events):
    service = faults
    _plan, record = await injected(client, service)
    fault_id = record["fault_id"]

    assert (await reveal(client, fault_id, {"confirm": False})).json()["reason"] == "confirm_required"
    assert (await reveal(client, fault_id, {"confirm": "true"})).status_code == 422
    assert (await reveal(client, fault_id, {})).status_code == 422
    assert stored_records()[0]["revealed_at"] is None

    response = await reveal(client, fault_id)

    assert response.status_code == 200, response.text
    data = response.json()["data"]
    assert data["lines"] == FAULT_LINES and data["title"] == TITLE and data["node"] == {"node_id": 1, "name": "R1"}
    assert data["state"] == "revealed" and data["revealed_at"]
    assert stored_records()[0]["state"] == "revealed"
    # A revealed fault is still on the device: its task stays, and it can still be restored.
    tasks = (await client.get(TASKS)).json()["data"]["tasks"]
    assert [task["id"] for task in tasks] == [f"fault:{fault_id}"]
    assert (await restore(client, fault_id)).status_code == 201
    await service.settle()
    (audit,) = events_named(audit_events, "assistant.fault_reveal")
    assert audit.detail == {"fault_id": fault_id, "lab_id": EXISTING_ID, "node_id": 1, "lines": 3}


async def test_another_user_cannot_see_reveal_restore_or_check_a_fault(client, faults, who, labs, monkeypatch):
    service = faults
    _plan, record = await injected(client, service)
    fault_id = record["fault_id"]

    who["user"] = BOB
    assert (await client.get(FAULTS)).status_code == 403

    # Publishing the lab lets Bob see its tasks, but practice faults retain their own visibility rules.
    source = labs / LAB
    shared = labs / "Shared" / source.name
    shared.parent.mkdir()
    source.rename(shared)
    sidecar = source.parent / ".recordings" / source.name
    shared_sidecar = shared.parent / ".recordings" / source.name
    shared_sidecar.parent.mkdir()
    sidecar.rename(shared_sidecar)
    shared_faults = f"/api/labs/Shared/{shared.name}/faults"
    shared_tasks = f"/api/labs/Shared/{shared.name}/tasks"

    assert await listed(client, route=shared_faults) == []
    assert (await reveal(client, fault_id, route=shared_faults)).status_code == 404
    response = await restore(client, fault_id, route=shared_faults)
    assert response.status_code == 404 and response.json()["reason"] == "not_found"
    assert (await client.get(shared_tasks)).json()["data"]["tasks"] == []
    check = await client.post(f"{shared_tasks}/fault:{fault_id}/steps/1/check")
    assert check.status_code == 404 and check.json()["reason"] == "no_such_step"
    assert service.checker.calls == []
    assert lab_faults._load(lab_faults.faults_path(shared))[0]["revealed_at"] is None

    # The lab's owner (from the database) may.
    owned_by(monkeypatch, "bob")
    assert [fault["fault_id"] for fault in await listed(client, route=shared_faults)] == [fault_id]
    assert (await reveal(client, fault_id, route=shared_faults)).status_code == 200

    # So may an administrator, of a lab they do not own.
    owned_by(monkeypatch, "carol")
    who["user"] = ROOT
    assert [fault["fault_id"] for fault in await listed(client, route=shared_faults)] == [fault_id]
    assert (await restore(client, fault_id, route=shared_faults)).status_code == 201


async def test_fault_routes_are_for_a_signed_in_person_only():
    from app.services import api_tokens

    lab = "/api/labs/{lab_path:path}"
    for key in (("GET", f"{lab}/faults"), ("POST", f"{lab}/faults/{{fault_id}}/reveal"),
                ("POST", f"{lab}/faults/{{fault_id}}/restore")):
        assert api_tokens.is_session_only(*key) and key not in api_tokens.REST_PAT_ROUTES


async def test_an_unknown_or_malformed_fault_id_is_not_found(client, faults):
    assert (await reveal(client, "0" * 32)).status_code == 404
    assert (await reveal(client, "not-an-id")).status_code == 422
    assert (await restore(client, "f" * 32)).status_code == 404


# -- the synthetic task ----------------------------------------------------------------------------------------------


async def test_the_fault_is_a_task_checked_from_device_output(client, faults):
    service = faults
    _plan, record = await injected(client, service)
    task_id = f"fault:{record['fault_id']}"

    data = (await client.get(TASKS)).json()["data"]
    (task,) = data["tasks"]
    assert task["id"] == task_id and task["title"] == f"Practice fault: {TITLE}"
    assert task["fault"]["node_name"] == "R1"
    (step,) = task["steps"]
    # Like any student's view: the command, never the patterns; no hints.
    assert step["id"] == 1 and step["checks"] == [{"node_id": 1, "command": "show ip ospf neighbor", "match": "all"}]
    assert step["hints_available"] == {"nudge": False, "command": False, "solution": False}
    assert "ip ospf cost 777" not in json.dumps(data)
    # The editor's list (which a save writes back) never holds it.
    who_root = (await client.get(f"{TASKS}?include_hints=1"))
    assert who_root.status_code == 403 or all(
        not str(item["id"]).startswith("fault:") for item in who_root.json()["data"]["tasks"]
    )

    service.checker.outputs[(1, "show ip ospf neighbor")] = "10.0.0.2  1  INIT/DROTHER"
    first = await client.post(f"{TASKS}/{task_id}/steps/1/check")
    assert first.status_code == 200, first.text
    assert first.json()["data"]["status"] == "not_done"
    service.checker.outputs[(1, "show ip ospf neighbor")] = "10.0.0.2  1  FULL/DR"
    second = (await client.post(f"{TASKS}/{task_id}/steps/1/check")).json()["data"]
    assert second["status"] == "done" and second["evidence"][0]["matched"] == [True]
    assert [call_["commands"] for call_ in service.checker.calls] == [["show ip ospf neighbor"]] * 2

    progress = (await client.get(f"{TASKS}/progress")).json()["data"]
    assert progress["tasks"][task_id]["1"]["status"] == "done"
    assert (await client.post(f"{TASKS}/{task_id}/steps/2/check")).json()["reason"] == "no_such_step"
    assert (await client.post(f"{TASKS}/{task_id}/steps/1/hint", json={"level": "nudge"})).status_code == 422
    assert (await client.post(f"{TASKS}/fault:xyz/steps/1/check")).status_code == 422


async def test_an_editor_never_gets_the_fault_in_the_list_they_save(client, faults, who):
    service = faults
    who["user"] = ROOT
    _plan, _record = await injected(client, service)
    editor = (await client.get(f"{TASKS}?include_hints=1")).json()["data"]["tasks"]
    student = (await client.get(TASKS)).json()["data"]["tasks"]
    assert editor == [] and len(student) == 1


async def test_a_restored_fault_leaves_the_tasks(client, faults):
    service = faults
    _plan, record = await injected(client, service)
    plan = (await restore(client, record["fault_id"])).json()["data"]["plan"]
    assert (await apply(client, plan["id"], {"confirm": True})).status_code == 200
    assert (await client.get(TASKS)).json()["data"]["tasks"] == []
    check = await client.post(f"{TASKS}/fault:{record['fault_id']}/steps/1/check")
    assert check.json()["reason"] == "no_such_step"


async def test_the_model_checks_a_fault_task_and_reads_only_its_title(client, faults, make_service):
    service = faults
    _plan, record = await injected(client, service)
    task_id = f"fault:{record['fault_id']}"
    service.checker.outputs[(1, "show ip ospf neighbor")] = "FULL"

    service.script.steps[:] = [use(call("get_tasks")), use(call("check_my_work", task_id=task_id, step_id=1)),
                               say("Checked.")]
    snapshot, _events = await turn(client, service, "How am I doing?", mode="observe")

    calls = service.script.calls
    listing = payload(tool_messages(calls[-2])[-1])["untrusted_data"]
    assert listing["tasks"] == [{
        "id": task_id, "title": f"Practice fault: {TITLE}", "practice_fault": True,
        "steps": [{"id": 1, "text": "Find and fix the practice fault.", "checks": 1, "status": "not_checked"}],
    }]
    checked = payload(tool_messages(calls[-1])[-1])["untrusted_data"]
    assert checked["status"] == "done"
    assert [step["label"] for step in snapshot["steps"]] == ["Read the lab's tasks", "Check: done"]


# -- Autonomous mode -------------------------------------------------------------------------------------------------


async def test_autonomous_mode_applies_a_fault_under_the_grant_after_its_checkpoint(client, faults, autonomous_on):
    service = faults
    grant, conversation_id = await grant_on(client)

    await auto_turn(client, service, conversation_id, use(call("inject_fault", **fault_args())), say("Done."))

    result = data_of(results(service)[0])
    assert result["status"] == "applied", result
    # The grant's snapshot of the node (#563), then the fault's own checkpoint, then the fault.
    assert service.engine.order[:3] == ["snapshot", "snapshot", "apply"]
    first, second = service.engine.snapshots[:2]
    (record,) = stored_records()
    assert record["checkpoint"] == second["checkpoint"] != first["checkpoint"]
    held = service._grants[grant["id"]]
    assert (held.plans_applied, held.lines_used) == (1, 3)
    # The model learns it was typed and recorded, never the lines, the device's answers or the checkpoint.
    assert result["result"] == {"status": "applied", "reason": None, "committed": None, "rolled_back": None,
                                "lines": 3, "lines_ok": 3, "recorded": True}
    assert "preview" not in result and "ip ospf cost 777" not in json.dumps(result)
    assert record["checkpoint"] not in json.dumps(service.script.calls)


async def test_autonomous_mode_keeps_a_fault_a_card_when_its_checkpoint_fails(client, faults, autonomous_on):
    service = faults
    grant, conversation_id = await grant_on(client)
    service.engine.fail_snapshot = {2}

    await auto_turn(client, service, conversation_id, use(call("inject_fault", **fault_args())), say("Done."))

    result = data_of(results(service)[0])
    assert result["status"] == "awaiting_approval" and result["autonomy"]["reason"] == "snapshot_required", result
    assert service.engine.calls == [] and stored_records() == []
    assert service._grants[grant["id"]].plans_applied == 0


# -- the model never reaches a fault's content -----------------------------------------------------------------------


async def test_the_model_has_no_way_to_list_or_reveal_faults(client, faults):
    service = faults
    names = {spec.name for mode in agent.MODES for spec in agent.tool_specs(mode, True, True)}
    assert {name for name in names if "fault" in name} == {"inject_fault"}
    _plan, record = await injected(client, service)

    # api_get reaches only routes a token may read: the faults are not one of them.
    service.script.steps[:] = [use(call("api_get", path=f"/api/labs/{LAB}/faults")), say("I cannot.")]
    await turn(client, service, "Show the faults", mode="review")
    result = payload(tool_messages(service.script.calls[-1])[-1])
    assert "error" in result and "ip ospf cost 777" not in json.dumps(result)
    system = service.script.calls[-1]["messages"][0]["content"]
    assert "Never reveal or hint at what a fault changed" in system

    # Later turns of the conversation carry the outcome without the fault's lines.
    service.script.steps[:] = [say("ok")]
    await turn(client, service, "What happened?", mode="review")
    later = json.dumps(service.script.calls[-1]["messages"])
    assert "ip ospf cost 777" not in later


# -- the Autonomous summary keeps an active fault's change hidden ----------------------------------------------------


async def summary_node(client, grant_id, refresh=False):
    if refresh:
        response = await client.post(f"{BASE}/autonomy/{grant_id}/summary/refresh")
    else:
        response = await client.get(f"{BASE}/autonomy/{grant_id}/summary")
    assert response.status_code == 200, response.text
    (node,) = response.json()["data"]["nodes"]
    return node


HIDDEN = {"status": "hidden", "reason": "practice_fault", "as_of": None, "unified": "", "added": 0, "removed": 0,
          "truncated": False}


@pytest.mark.parametrize("ending", ["revealed", "restored"])
async def test_the_summary_hides_a_nodes_diff_while_its_fault_is_active(client, faults, autonomous_on, ending):
    service = faults
    grant, conversation_id = await grant_on(client)
    await auto_turn(client, service, conversation_id, use(call("inject_fault", **fault_args())), say("Done."))
    (record,) = stored_records()

    node = await summary_node(client, grant["id"])
    assert node["node_id"] == 1 and node["diff"] == HIDDEN
    assert "ip ospf cost 777" not in json.dumps(node)
    assert (await summary_node(client, grant["id"], refresh=True))["diff"] == HIDDEN
    # The grant's restore is still offered.
    assert node["restore"]["available"] is True

    if ending == "revealed":
        assert (await reveal(client, record["fault_id"])).status_code == 200
    else:
        await lab_faults.update_record(lab_file(), record["fault_id"], lambda stored: stored.update(state="restored"))

    shown = (await summary_node(client, grant["id"], refresh=True))["diff"]
    assert shown["status"] == "ok" and "ip ospf cost 777" in shown["unified"]


async def test_the_summary_hides_nothing_without_a_fault_on_the_node(client, faults, autonomous_on):
    service = faults
    grant, conversation_id = await grant_on(client)
    await auto_turn(client, service, conversation_id,
                    use(call("apply_console_config", node_id=1, lines=["interface Loopback9"])), say("Done."))
    # A fault on another node, or another lab's record on this node, hides nothing here.
    seed_records({**lab_faults.new_record(
        lab_id=OTHER_ID, node_id=1, node_name="R1", node_identity=[], title="t", lines=["x"], checks=[],
        checkpoint="nova-0123456789ab.cfg", snapshot_taken_at=0, snapshot_host=None, profile_id="ios", created_by="alice",
        plan_id="p"), "node_id": 1})
    await lab_faults.add_record(lab_file(), lab_faults.new_record(
        lab_id=EXISTING_ID, node_id=2, node_name="R2", node_identity=[], title="t", lines=["x"], checks=[],
        checkpoint="nova-0123456789ab.cfg", snapshot_taken_at=0, snapshot_host=None, profile_id="ios", created_by="alice",
        plan_id="p"))
    assert (await summary_node(client, grant["id"], refresh=True))["diff"]["status"] == "ok"


# -- nodes that share an identity (IOL: no uuid) ---------------------------------------------------------------------


async def test_faults_key_by_node_id_when_nodes_share_an_identity(client, faults, labs, autonomous_on):
    service = faults
    lab = json.loads((labs / LAB).read_text())
    for node in lab["nodes"].values():
        node["extras"].pop("uuid", None)
    write_lab(labs, LAB, lab)
    grant, conversation_id = await grant_on(client)
    # A console change on R1, then a fault on R2: both nodes have the same identity (type, template, no uuid).
    await auto_turn(client, service, conversation_id,
                    use(call("apply_console_config", node_id=1, lines=["interface Loopback9"])),
                    use(call("inject_fault", **fault_args(node_id=2, checks=[{**CHECKS[0], "node_id": 2}]))),
                    say("Done."))
    (record,) = stored_records()
    assert (record["node_id"], record["node_name"]) == (2, "R2")

    nodes = {node["node_id"]: node for node in (await client.get(f"{BASE}/autonomy/{grant['id']}/summary"))
             .json()["data"]["nodes"]}
    assert nodes[2]["diff"]["status"] == "hidden" and nodes[1]["diff"]["status"] != "hidden"
    tasks = (await client.get(TASKS)).json()["data"]["tasks"]
    assert [task["fault"]["node_id"] for task in tasks] == [2]

    plan = (await restore(client, record["fault_id"])).json()["data"]["plan"]
    assert plan["preview"]["diff"]["node"] == {"node_id": 2, "name": "R2"}
    assert (await apply(client, plan["id"], {"confirm": True})).status_code == 200
    (restored,) = service.engine.restores
    assert restored["node_id"] == 2 and restored["checkpoint"] == record["checkpoint"]
    # The host the restore left is remembered for R2 alone.
    keys = [key for key in service._node_hosts if key[0] == "alice"]
    assert {key[2] for key in keys} == {1, 2}


# -- how many faults a lab keeps --------------------------------------------------------------------------------------


def seed_records(*records):
    """Write records straight into the lab's store (as an earlier lab at this path left them)."""
    path = lab_faults.faults_path(lab_file())
    path.parent.mkdir(parents=True, exist_ok=True)
    existing = json.loads(path.read_text())["faults"] if path.exists() else []
    path.write_text(json.dumps({"faults": existing + list(records)}))


def a_record(lab_id=EXISTING_ID, state="active", created_at=1.0):
    record = lab_faults.new_record(
        lab_id=lab_id, node_id=1, node_name="R1", node_identity=["qemu", "router", "u-1"], title="t", lines=["shutdown"],
        checks=[], checkpoint="nova-0123456789ab.cfg", snapshot_taken_at=0, snapshot_host=None, profile_id="ios",
        created_by="alice", plan_id="p")
    return {**record, "state": state, "created_at": created_at}


async def test_a_lab_with_the_most_open_faults_refuses_another(client, faults):
    service = faults
    plan = await fault_plan(client, service)
    for index in range(lab_faults.MAX_FAULTS):
        await lab_faults.add_record(lab_file(), a_record(created_at=float(index)))

    # A plan made before the lab filled up is refused at the write, before its checkpoint.
    response = await apply(client, plan["id"])
    assert response.status_code == 409 and response.json()["reason"] == "too_many_faults", response.text
    assert service.engine.snapshots == [] and service.engine.calls == []
    # And a new request is refused at once.
    _snapshot, _events, result = await request(client, service, "inject_fault", **fault_args())
    assert result["error"]["reason"] == "too_many_faults"

    # Once one is restored there is room again.
    first = stored_records()[0]["fault_id"]
    await lab_faults.update_record(lab_file(), first, lambda stored: stored.update(state="restored"))
    assert (await apply(client, plan["id"])).status_code == 200


async def test_only_ended_records_are_dropped(client, faults):
    path = lab_file()
    for index in range(5):
        await lab_faults.add_record(path, a_record(state="restored", created_at=float(index)))
    seed_records(a_record(lab_id=OTHER_ID, created_at=0.5))
    for index in range(lab_faults.MAX_FAULTS - 6):
        await lab_faults.add_record(path, a_record(created_at=100.0 + index))
    assert len(stored_records()) == lab_faults.MAX_FAULTS
    await lab_faults.add_record(path, a_record(created_at=500.0))
    await lab_faults.add_record(path, a_record(created_at=501.0))
    records = stored_records()
    # The two oldest ended records went: the other lab's (0.5) and the oldest restored (0.0).
    assert len(records) == lab_faults.MAX_FAULTS
    assert sorted(record["created_at"] for record in records if record["state"] == "restored") == [1.0, 2.0, 3.0, 4.0]
    assert not [record for record in records if record["lab_id"] == OTHER_ID]

    # With nothing ended left to drop, an open fault is still recorded: it is already on its device.
    for index in range(4):
        await lab_faults.add_record(path, a_record(created_at=600.0 + index))
    await lab_faults.add_record(path, a_record(created_at=700.0))
    records = stored_records()
    assert len(records) == lab_faults.MAX_FAULTS + 1 and all(record["state"] == "active" for record in records)


@pytest.mark.parametrize("committed,recorded", [(False, False), (None, False), (True, True)])
async def test_a_failed_run_on_a_committing_console_is_recorded_only_when_committed(client, faults, monkeypatch,
                                                                                   committed, recorded):
    service = faults
    vyos = profiles()["vyos"]
    monkeypatch.setattr(console_profiles, "profile_for_node", lambda node: vyos)
    plan = await fault_plan(client, service, lines=["set interfaces ethernet eth1 disable"])
    service.engine.line_statuses, service.engine.committed = ["ok"], committed

    response = await apply(client, plan["id"])

    # VyOS discards a failed run's lines unless they were committed: then there is no fault on the device.
    assert response.status_code == 409
    assert (len(stored_records()) == 1) is recorded
    if recorded:
        assert stored_records()[0]["partial"] is True


async def test_the_fault_is_typed_only_on_the_device_its_checkpoint_saw(client, faults):
    service = faults
    # No open console and no earlier run: the request could not confirm the device.
    plan = await fault_plan(client, service)
    assert plan["preview"]["diff"]["host"] is None
    assert (await apply(client, plan["id"])).status_code == 200
    # The checkpoint ran at "R1#": the configuration run is pinned to that host.
    assert service.engine.snapshots[0]["expected_host"] is None
    assert service.engine.calls[0]["expected_host"] == "R1"


async def test_the_summary_keeps_a_fault_hidden_after_the_lab_moves(client, faults, autonomous_on, labs):
    service = faults
    grant, conversation_id = await grant_on(client)
    await auto_turn(client, service, conversation_id, use(call("inject_fault", **fault_args())), say("Done."))
    # The lab file and its sidecar move together, as a rename does.
    old, new = labs / LAB, labs / "team" / "renamed.json"
    old.rename(new)
    (labs / "team" / ".recordings" / "existing.json").rename(labs / "team" / ".recordings" / "renamed.json")

    assert (await summary_node(client, grant["id"]))["diff"] == HIDDEN


@pytest.mark.parametrize("damage", ["garbage", "bad_node_id", "no_node_id"])
async def test_the_summary_hides_every_diff_when_the_fault_store_is_unreadable(client, faults, autonomous_on, damage):
    service = faults
    grant, conversation_id = await grant_on(client)
    await auto_turn(client, service, conversation_id,
                    use(call("apply_console_config", node_id=1, lines=["interface Loopback9"])), say("Done."))
    path = lab_faults.faults_path(lab_file())
    path.parent.mkdir(parents=True, exist_ok=True)
    if damage == "garbage":
        path.write_text("{not json")
    elif damage == "bad_node_id":
        path.write_text(json.dumps({"faults": [{**a_record(), "node_id": "x"}]}))
    else:
        path.write_text(json.dumps({"faults": [{key: value for key, value in a_record().items() if key != "node_id"}]}))

    response = await client.get(f"{BASE}/autonomy/{grant['id']}/summary")

    assert response.status_code == 200, response.text
    (node,) = response.json()["data"]["nodes"]
    # Whether the node has a fault cannot be told: its diff is hidden rather than shown.
    assert node["diff"] == HIDDEN


@pytest.mark.parametrize("field,value", [
    ("snapshot_taken_at", "x"), ("node_id", "1"), ("node_id", True), ("lines", "shutdown"), ("lines", [1]),
    ("checkpoint", "../etc/passwd"), ("state", "broken"), ("created_at", None), ("sent_lines", ["0"]),
    ("checks", ["show"]), ("fault_id", "A" * 32),
])
async def test_a_malformed_record_is_set_aside_and_never_crashes_a_route(client, faults, field, value, caplog):
    service = faults
    _plan, good = await injected(client, service)
    bad = {**a_record(), field: value}
    path = lab_faults.faults_path(lab_file())
    stored = json.loads(path.read_text())
    stored["faults"].append(bad)
    path.write_text(json.dumps(stored))

    faults_listed = await listed(client)
    assert [fault["fault_id"] for fault in faults_listed] == [good["fault_id"]]
    assert "set aside" in caplog.text
    assert (await client.get(TASKS)).status_code == 200
    assert (await client.get(f"{TASKS}/progress")).status_code == 200
    if isinstance(bad.get("fault_id"), str) and re.fullmatch(r"[0-9a-f]{32}", bad["fault_id"]):
        assert (await reveal(client, bad["fault_id"])).status_code == 404
        assert (await restore(client, bad["fault_id"])).status_code == 404
    # A write keeps the bad entry (set aside), and the good record still works.
    assert (await reveal(client, good["fault_id"])).status_code == 200
    kept = json.loads(path.read_text())
    assert kept["quarantined"] == [bad] and [record["fault_id"] for record in kept["faults"]] == [good["fault_id"]]


# -- Stop and switch-offs during the fault's own checkpoint ----------------------------------------------------------


async def start_fault_turn(client, service, conversation_id):
    service.script.steps[:] = [use(call("inject_fault", **fault_args())), say("Done.")]
    response = await client.post(f"{BASE}/turns", json={
        "message": "Break R1", "lab": LAB, "mode": "autonomous", "conversation_id": conversation_id,
    })
    assert response.status_code == 202, response.text
    return service._turns[response.json()["data"]["id"]]


async def test_stop_during_the_faults_checkpoint_types_nothing(client, faults, autonomous_on):
    service = faults
    gate = service.engine.gates[2] = asyncio.Event()
    grant, conversation_id = await grant_on(client)
    turn_ = await start_fault_turn(client, service, conversation_id)
    # The grant's snapshot (1) is done; the fault's checkpoint (2) is running.
    await until(lambda: len(service.engine.snapshots) == 2)
    assert service._grants[grant["id"]].active_run[2] == "snap-2"

    stopped = await client.post(f"{BASE}/autonomy/{grant['id']}/stop")

    assert stopped.status_code == 200 and service.engine.cancelled == ["snap-2"]
    gate.set()
    await asyncio.wait({turn_.task}, timeout=5)
    await service.settle()
    assert service.engine.calls == [] and stored_records() == []
    assert service._grants[grant["id"]].active_run is None
    # The apply runs on after its turn was cancelled: the cancelled checkpoint was held as Stop, not retried.
    await until(lambda: all(plan.status == "proposed" and not plan.lock.locked() for plan in service._plans.values()))
    (plan,) = service._plans.values()
    assert plan.autonomy_reason == "autonomy_stopped" and plan.budget_reserved is False
    assert service._grants[grant["id"]].plans_applied == 0


async def test_console_access_turned_off_during_the_faults_checkpoint_types_nothing(client, faults, autonomous_on,
                                                                                    monkeypatch):
    service = faults
    gate = service.engine.gates[2] = asyncio.Event()
    grant, conversation_id = await grant_on(client)
    turn_ = await start_fault_turn(client, service, conversation_id)
    await until(lambda: len(service.engine.snapshots) == 2)

    monkeypatch.setattr(get_settings(), "LAB_ASSISTANT_CONSOLE_ENABLED", False)
    gate.set()
    await asyncio.wait({turn_.task}, timeout=5)
    await service.settle()

    # The checkpoint finished, but the write is held: nothing typed, nothing recorded, the budget given back.
    assert service.engine.calls == [] and stored_records() == []
    result = data_of(results(service)[0])
    assert result["status"] == "awaiting_approval" and result["autonomy"]["reason"] == "console_disabled", result
    assert service._grants[grant["id"]].plans_applied == 0


async def test_a_fault_whose_record_cannot_be_written_says_so(client, faults, monkeypatch):
    service = faults

    async def broken(lab_file, record):
        raise OSError("disk full")

    monkeypatch.setattr(lab_faults, "add_record", broken)
    plan = await fault_plan(client, service)
    response = await apply(client, plan["id"])

    # The fault was typed: the plan says applied, and that there is no record of it.
    assert response.status_code == 200, response.text
    applied = (await client.get(f"{BASE}/plans/{plan['id']}")).json()["data"]
    assert applied["status"] == "applied" and applied["result"]["fault"] == {
        "fault_id": None, "recorded": False, "reason": "record_write_failed",
    }
    assert stored_records() == []


# -- a wipe or removal through the assistant -------------------------------------------------------------------------


async def test_a_wipe_through_the_assistant_makes_its_nodes_faults_gone(client, faults, audit_events):
    from tests.test_lab_assistant_review import lifecycle_response

    service = faults
    _plan, record = await injected(client, service)
    _other_plan, other = await injected_on_r2(client, service)
    snapshot, _events, result = await request(client, service, "wipe_nodes", node_ids=[1])
    wipe = service._plans[result["untrusted_data"]["plan_id"]]
    wipe.status = "applying"

    # The wipe's outcome, as the wipe operation reports it.
    await service._lifecycle_outcome(ALICE, wipe, lifecycle_response("wipe", [1]))

    assert wipe.status == "applied"
    states = {stored["fault_id"]: stored for stored in stored_records()}
    # The wipe reset R1's configuration, fault included, and deleted its checkpoint file.
    assert (states[record["fault_id"]]["state"], states[record["fault_id"]]["gone_reason"]) == ("gone", "node_wiped")
    assert states[other["fault_id"]]["state"] == "active"
    shown = {fault["fault_id"]: fault for fault in await listed(client)}
    assert shown[record["fault_id"]]["gone_reason"] == "node_wiped" and shown[other["fault_id"]]["gone_reason"] is None
    restored = await restore(client, record["fault_id"])
    assert (restored.status_code, restored.json()["reason"]) == (409, "fault_gone") and service.engine.restores == []
    # Its task is gone; R2's stays.
    tasks = (await client.get(TASKS)).json()["data"]["tasks"]
    assert [task["fault"]["node_id"] for task in tasks] == [2]
    # Reveal still tells what it was.
    assert (await reveal(client, record["fault_id"])).json()["data"]["lines"] == FAULT_LINES


async def injected_on_r2(client, service):
    plan = await fault_plan(client, service, node_id=2, checks=[{**CHECKS[0], "node_id": 2}])
    assert (await apply(client, plan["id"])).status_code == 200
    (record,) = [stored for stored in stored_records() if stored["node_id"] == 2]
    return plan, record


# -- a lab move takes the assistant's stores with it -------------------------------------------------------------------


MOVED = "team/moved/existing.json"


async def move_lab(client, folder="team/moved"):
    response = await client.post(f"/api/labs/_/{LAB}/move", json={"target_folder": folder})
    assert response.status_code == 200 and response.json()["status"] == "success", response.text


async def test_faults_follow_their_lab_when_it_moves(client, faults, autonomous_on, labs):
    service = faults
    grant, conversation_id = await grant_on(client)
    await auto_turn(client, service, conversation_id, use(call("inject_fault", **fault_args())), say("Done."))
    (record,) = stored_records()
    task_id = f"fault:{record['fault_id']}"
    service.checker.outputs[(1, "show ip ospf neighbor")] = "FULL"
    assert (await client.post(f"{TASKS}/{task_id}/steps/1/check")).json()["data"]["status"] == "done"

    await move_lab(client)

    moved_file = get_settings().LABS_DIR.resolve() / MOVED
    assert not lab_faults.faults_path(lab_file()).exists() and lab_faults.faults_path(moved_file).exists()
    faults_url, tasks_url = f"/api/labs/{MOVED}/faults", f"/api/labs/{MOVED}/tasks"
    (shown,) = (await client.get(faults_url)).json()["data"]["faults"]
    assert shown["fault_id"] == record["fault_id"] and shown["state"] == "active"
    assert [task["id"] for task in (await client.get(tasks_url)).json()["data"]["tasks"]] == [task_id]
    progress = (await client.get(f"{tasks_url}/progress")).json()["data"]
    assert progress["tasks"][task_id]["1"]["status"] == "done"
    # The session still names the old path: its summary finds the lab by its id and keeps the diff hidden.
    assert (await summary_node(client, grant["id"]))["diff"] == HIDDEN

    revealed = await client.post(f"{faults_url}/{record['fault_id']}/reveal", json={"confirm": True})
    assert revealed.status_code == 200 and revealed.json()["data"]["lines"] == FAULT_LINES
    plan = (await client.post(f"{faults_url}/{record['fault_id']}/restore")).json()["data"]["plan"]
    assert (await apply(client, plan["id"], {"confirm": True})).status_code == 200
    assert service.engine.restores[-1]["checkpoint"] == record["checkpoint"]
    assert lab_faults._load(lab_faults.faults_path(moved_file))[0]["state"] == "restored"


async def test_task_progress_follows_its_lab_when_it_moves(client, faults, labs):
    service = faults
    lab = json.loads((labs / LAB).read_text())
    lab["tasks"] = [{"id": 1, "title": "OSPF", "steps": [{"id": 1, "text": "Neighbors", "checks": CHECKS}]}]
    write_lab(labs, LAB, lab)
    service.checker.outputs[(1, "show ip ospf neighbor")] = "FULL"
    assert (await client.post(f"{TASKS}/1/steps/1/check")).json()["data"]["status"] == "done"

    await move_lab(client)

    progress = (await client.get(f"/api/labs/{MOVED}/tasks/progress")).json()["data"]
    assert progress["tasks"]["1"]["1"]["status"] == "done"


async def test_a_move_onto_a_leftover_assistant_folder_is_refused(client, faults, labs):
    service = faults
    await injected(client, service)
    leftover = lab_faults.faults_path(get_settings().LABS_DIR.resolve() / MOVED)
    leftover.parent.mkdir(parents=True)
    leftover.write_text(json.dumps({"faults": []}))
    response = await client.post(f"/api/labs/_/{LAB}/move", json={"target_folder": "team/moved"})
    assert response.json()["code"] == 409
    # Nothing moved: the lab and its faults stay where they were.
    assert (labs / LAB).exists() and len(stored_records()) == 1


# -- a restore undoes the faults put on after its checkpoint ----------------------------------------------------------


async def two_faults_on_r1(client, service):
    first = await fault_plan(client, service, title="First")
    assert (await apply(client, first["id"])).status_code == 200
    second = await fault_plan(client, service, title="Second", lines=["interface Ethernet0/2", "shutdown"])
    assert (await apply(client, second["id"])).status_code == 200
    a, b = sorted(stored_records(), key=lambda record: record["snapshot_taken_at"])
    assert (a["title"], b["title"]) == ("First", "Second") and a["snapshot_taken_at"] < b["snapshot_taken_at"]
    return a, b


async def restore_fault(client, fault_id):
    plan = (await restore(client, fault_id)).json()["data"]["plan"]
    response = await apply(client, plan["id"], {"confirm": True})
    assert response.status_code == 200, response.text


async def test_restoring_an_earlier_fault_also_restores_a_later_one_on_the_node(client, faults, audit_events):
    service = faults
    a, b = await two_faults_on_r1(client, service)

    await restore_fault(client, a["fault_id"])

    states = {record["fault_id"]: record for record in stored_records()}
    assert states[a["fault_id"]]["state"] == "restored" and states[a["fault_id"]].get("restored_reason") is None
    assert (states[b["fault_id"]]["state"], states[b["fault_id"]]["restored_reason"]) == ("restored", "superseded_by_restore")
    shown = {fault["fault_id"]: fault for fault in await listed(client)}
    assert shown[b["fault_id"]]["restored_reason"] == "superseded_by_restore"
    # B's own restore is no longer offered: the device is already back before it.
    assert (await restore(client, b["fault_id"])).json()["reason"] == "fault_restored"
    assert len(service.engine.restores) == 1
    await service.settle()
    reasons = [event.detail.get("reason") for event in events_named(audit_events, "assistant.fault_restore")]
    assert sorted(reasons, key=str) == sorted([None, "superseded_by_restore"], key=str)


async def test_restoring_a_later_fault_leaves_an_earlier_one_open(client, faults):
    service = faults
    a, b = await two_faults_on_r1(client, service)

    await restore_fault(client, b["fault_id"])

    states = {record["fault_id"]: record["state"] for record in stored_records()}
    assert states == {a["fault_id"]: "active", b["fault_id"]: "restored"}
    # A is still on the device (its checkpoint is earlier): it can be restored next.
    await restore_fault(client, a["fault_id"])
    assert {record["state"] for record in stored_records()} == {"restored"}


async def test_a_session_restore_undoes_the_faults_put_on_after_its_snapshot(client, faults, autonomous_on):
    service = faults
    grant, conversation_id = await grant_on(client)
    await auto_turn(client, service, conversation_id, use(call("inject_fault", **fault_args())), say("Done."))
    (record,) = stored_records()

    response = await client.post(f"{BASE}/autonomy/{grant['id']}/nodes/1/restore")
    assert response.status_code == 201, response.text
    plan = response.json()["data"]["plan"]
    assert (await apply(client, plan["id"], {"confirm": True})).status_code == 200

    (after,) = stored_records()
    assert (after["state"], after["restored_reason"]) == ("restored", "superseded_by_restore")
    assert service.engine.restores[0]["checkpoint"] != record["checkpoint"]



async def test_a_partly_failed_wipe_makes_gone_only_the_faults_of_nodes_it_wiped(client, faults):
    from app.schemas.lab_operations import LifecycleResponse, LifecycleResult, OutcomeSummary, TargetResult

    service = faults
    _plan, first = await injected(client, service)
    _other, second = await injected_on_r2(client, service)
    _snapshot, _events, result = await request(client, service, "wipe_nodes", node_ids=[1, 2])
    wipe = service._plans[result["untrusted_data"]["plan_id"]]
    wipe.status = "applying"

    def target(node_id, outcome):
        return TargetResult(node_id=node_id, name=f"R{node_id}", type="qemu", outcome=outcome, before="running",
                            state="stopped" if outcome == "applied" else "running")

    partial = LifecycleResponse(status="partial", message="1 of 2 nodes wiped.", data=LifecycleResult(
        lab="/" + LAB, revision=4, operation="wipe", scope="selected", outcome="partial",
        summary=OutcomeSummary(targets=2, applied=1, unchanged=0, failed=1),
        results=[target(1, "failed"), target(2, "applied")],
    ))
    await service._lifecycle_outcome(ALICE, wipe, partial)

    states = {record["fault_id"]: record["state"] for record in stored_records()}
    assert states == {first["fault_id"]: "active", second["fault_id"]: "gone"}


async def test_a_wipe_without_per_node_results_marks_nothing_unless_it_succeeded_whole():
    from app.services.lab_assistant import _wiped_nodes

    whole = {"status": "success", "data": {"outcome": "success", "results": []}}
    assert _wiped_nodes([1, 2], whole) == [1, 2]
    partial = {"status": "partial", "data": {"outcome": "partial", "results": []}}
    assert _wiped_nodes([1, 2], partial) == []
    cut = {"status": "partial", "data": {"outcome": "partial", "results_truncated": True,
                                         "results": [{"node_id": 1, "outcome": "applied"}]}}
    assert _wiped_nodes([1, 2], cut) == []



@pytest.mark.parametrize("node_id", [2, "2"])
async def test_a_set_aside_record_hides_only_the_node_it_names(client, faults, autonomous_on, node_id):
    service = faults
    grant, conversation_id = await grant_on(client)
    await auto_turn(client, service, conversation_id,
                    use(call("apply_console_config", node_id=1, lines=["interface Loopback9"])),
                    use(call("apply_console_config", node_id=2, lines=["interface Loopback9"])), say("Done."))
    path = lab_faults.faults_path(lab_file())
    path.parent.mkdir(parents=True, exist_ok=True)
    # Malformed (a bad timestamp), but it names node 2; another lab's malformed record hides nothing here.
    path.write_text(json.dumps({"faults": [{**a_record(), "node_id": node_id, "snapshot_taken_at": "x"},
                                           {**a_record(lab_id=OTHER_ID), "node_id": "zz", "created_at": "x"}]}))

    response = await client.get(f"{BASE}/autonomy/{grant['id']}/summary")

    nodes = {node["node_id"]: node["diff"]["status"] for node in response.json()["data"]["nodes"]}
    assert nodes == {1: "ok", 2: "hidden"}


# -- a deleted lab takes its assistant stores with it ----------------------------------------------------------------


async def test_a_deleted_labs_assistant_stores_go_and_never_block_a_move(client, faults, labs, who, monkeypatch):
    from app.services import lab_service

    service = faults
    # No host runtime in these tests: the delete's node and network cleanup has nothing to do.
    monkeypatch.setattr(lab_service, "_cleanup_lab_node_runtime", lambda data, filename: None)
    monkeypatch.setattr(lab_service, "_cleanup_lab_network_runtime", lambda data, filename: None)
    _plan, record = await injected(client, service)
    service.checker.outputs[(1, "show ip ospf neighbor")] = "FULL"
    assert (await client.post(f"{TASKS}/fault:{record['fault_id']}/steps/1/check")).status_code == 200
    stores = lab_faults.faults_path(lab_file()).parent
    assert (stores / "faults.json").exists() and (stores / "progress").is_dir()

    who["user"] = ROOT  # the lab is not registered: only an administrator deletes it
    deleted = await client.delete(f"/api/labs/_/{LAB}")

    assert deleted.status_code == 200 and deleted.json()["status"] == "success", deleted.text
    assert not (labs / LAB).exists() and not stores.exists()
    # Another lab of the same file name, with assistant data of its own, moves into the folder.
    other = labs / "team" / "elsewhere" / "existing.json"
    write_lab(labs, "team/elsewhere/existing.json", layout_lab(lab_id=OTHER_ID))
    theirs = lab_faults.faults_path(other)
    theirs.parent.mkdir(parents=True)
    theirs.write_text(json.dumps({"faults": [a_record(lab_id=OTHER_ID)]}))

    moved = await client.post("/api/labs/_/team/elsewhere/existing.json/move", json={"target_folder": "team"})

    assert moved.status_code == 200 and moved.json()["status"] == "success", moved.text
    assert [entry["lab_id"] for entry in stored_records()] == [OTHER_ID]


# -- late writes follow the lab; unreadable stores are kept aside ---------------------------------------------------


def moved_file():
    return get_settings().LABS_DIR.resolve() / MOVED


async def test_a_fault_write_after_a_move_follows_the_lab(client, faults):
    service = faults
    _plan, record = await injected(client, service)
    old = lab_file()
    await move_lab(client)

    await lab_faults.add_record(old, a_record(created_at=9.0))
    changed = await lab_faults.update_record(old, record["fault_id"], lambda stored: stored.update(state="revealed"),
                                             lab_id=EXISTING_ID)

    assert changed is not None and changed["state"] == "revealed"
    assert not lab_faults.faults_path(old).parent.exists()
    moved = lab_faults._load(lab_faults.faults_path(moved_file()))
    assert len(moved) == 2 and {entry["state"] for entry in moved} == {"active", "revealed"}


async def test_a_progress_write_after_a_move_follows_the_lab(client, faults):
    service = faults
    old = lab_file()
    await move_lab(client)

    await lab_tasks.record_hint(old, EXISTING_ID, "alice", 1, 1, "nudge")

    assert not lab_tasks.progress_path(old, "alice").parent.exists()
    stored = json.loads(lab_tasks.progress_path(moved_file(), "alice").read_text())
    assert stored["tasks"]["1"]["1"]["hints"] == ["nudge"]


async def test_a_write_waiting_on_a_move_lands_where_the_lab_went(client, faults, labs):
    from app.services.lab_service import lab_membership_lock

    old, new = lab_file(), moved_file()
    async with lab_membership_lock(LAB):
        fault_write = asyncio.create_task(lab_faults.add_record(old, a_record()))
        progress_write = asyncio.create_task(lab_tasks.record_hint(old, EXISTING_ID, "alice", 1, 1, "nudge"))
        await asyncio.sleep(0.1)
        # Both wait for the lock the move holds.
        assert not fault_write.done() and not progress_write.done()
        new.parent.mkdir(parents=True)
        old.rename(new)
    await asyncio.wait_for(asyncio.gather(fault_write, progress_write), 5)

    assert not (labs / "team" / ".recordings" / "existing.json" / ".assistant").exists()
    assert len(lab_faults._load(lab_faults.faults_path(new))) == 1
    assert lab_tasks.progress_path(new, "alice").exists()


async def test_nothing_is_written_for_a_lab_that_is_gone(client, faults, labs):
    old = lab_file()
    old.unlink()

    with pytest.raises(lab_faults.LabGone):
        await lab_faults.add_record(old, a_record())
    await lab_tasks.record_hint(old, EXISTING_ID, "alice", 1, 1, "nudge")
    assert await lab_faults.update_record(old, "a" * 32, lambda stored: None, lab_id=EXISTING_ID) is None

    assert not (labs / "team" / ".recordings").exists()


async def test_an_unreadable_fault_store_is_set_aside_not_overwritten(client, faults, caplog):
    path = lab_faults.faults_path(lab_file())
    path.parent.mkdir(parents=True)
    path.write_text("{damaged")

    await lab_faults.add_record(lab_file(), a_record())

    (aside,) = list(path.parent.glob("faults.json.unreadable-*"))
    assert aside.read_text() == "{damaged" and len(stored_records()) == 1
    assert "could not be read" in caplog.text


async def test_an_unreadable_progress_file_is_set_aside_not_overwritten(client, faults, caplog):
    path = lab_tasks.progress_path(lab_file(), "alice")
    path.parent.mkdir(parents=True)
    path.write_text("[not a record")

    await lab_tasks.record_hint(lab_file(), EXISTING_ID, "alice", 1, 1, "nudge")

    (aside,) = [entry for entry in path.parent.iterdir() if ".unreadable-" in entry.name]
    assert aside.read_text() == "[not a record"
    assert json.loads(path.read_text())["tasks"]["1"]["1"]["hints"] == ["nudge"]
    assert "could not be read" in caplog.text


async def test_a_failed_move_puts_the_assistant_stores_back(client, faults, labs, monkeypatch):
    from app.routers import labs as labs_routes

    service = faults
    _plan, record = await injected(client, service)
    await lab_tasks.record_hint(lab_file(), EXISTING_ID, "alice", 1, 1, "nudge")
    stores = lab_faults.faults_path(lab_file()).parent

    class Recorder:
        def relocate_lab(self, source, target):
            # Fails after the lab file and its stores were moved: the move must undo both.
            raise OSError("relay relocation failed")

    monkeypatch.setattr(labs_routes, "get_console_recorder", lambda: Recorder())
    response = await client.post(f"/api/labs/_/{LAB}/move", json={"target_folder": "team/moved"})

    assert response.json()["code"] == 500, response.text
    assert (labs / LAB).exists() and not moved_file().exists()
    assert (stores / "faults.json").exists() and lab_tasks.progress_path(lab_file(), "alice").exists()
    assert not lab_faults.faults_path(moved_file()).parent.exists()
    assert [entry["fault_id"] for entry in stored_records()] == [record["fault_id"]]
    assert [fault["fault_id"] for fault in await listed(client)] == [record["fault_id"]]


async def test_a_wrong_ospf_area_fault_can_be_requested(client, faults):
    service = faults
    plan = await fault_plan(client, service, title="R1 has no OSPF neighbor",
                            lines=["router ospf 1", "network 10.0.12.0 0.0.0.255 area 1"])
    assert plan["kind"] == "console_config" and plan["valid"]
    assert [entry["line"] for entry in plan["preview"]["diff"]["lines"]] == [
        "router ospf 1", "network 10.0.12.0 0.0.0.255 area 1",
    ]


# -- a busy lab's lock delays a store write, it never drops it --------------------------------------------------------


@asynccontextmanager
async def busy_lab_lock(monkeypatch, *, release_after=0):
    from app.services import lab_service
    from app.services.lab_lock import LabLockTimeout

    # Use a real held file lock and keep each writer's elapsed time separate.
    original_lock = lab_service.lab_lock_async
    lock_timeout = signature(original_lock).parameters["timeout_s"].default
    elapsed = ContextVar("lab_lock_elapsed", default=0.0)
    clock = SimpleNamespace(**vars(lab_faults.time))
    clock.monotonic = elapsed.get
    blocked = []
    released = asyncio.Event()

    async with AsyncExitStack() as holder:
        await holder.enter_async_context(lab_service.locked_lab_async(LAB))

        @asynccontextmanager
        async def try_lock(lab_id, labs_dir, timeout_s=lock_timeout, **kwargs):
            async with AsyncExitStack() as attempt:
                try:
                    wait = timeout_s if released.is_set() else 0
                    await attempt.enter_async_context(original_lock(lab_id, labs_dir, timeout_s=wait, **kwargs))
                except LabLockTimeout:
                    blocked.append(lab_id)
                    elapsed.set(elapsed.get() + timeout_s)
                    if release_after:
                        if len(blocked) == release_after:
                            await holder.aclose()
                            released.set()
                        await asyncio.wait_for(released.wait(), 5)
                    raise
                yield

        with monkeypatch.context() as patch:
            patch.setattr(lab_service, "lab_lock_async", try_lock)
            patch.setattr(lab_faults, "time", clock)
            if not release_after:
                patch.setattr(lab_faults, "LOCK_DEADLINE_SECONDS", 0.1)
            yield blocked


async def test_a_fault_record_waits_out_a_busy_lab_lock(client, faults, monkeypatch):
    service = faults
    plan = await fault_plan(client, service)
    async with busy_lab_lock(monkeypatch, release_after=1) as blocked:
        response = await apply(client, plan["id"])

    assert blocked == [LAB]
    assert response.status_code == 200, response.text
    (record,) = stored_records()
    applied = (await client.get(f"{BASE}/plans/{plan['id']}")).json()["data"]
    assert applied["result"]["fault"] == {"fault_id": record["fault_id"], "recorded": True, "partial": False}


async def test_a_fault_record_given_up_on_a_lock_says_why(client, faults, monkeypatch, caplog):
    service = faults
    plan = await fault_plan(client, service)
    async with busy_lab_lock(monkeypatch) as blocked:
        response = await apply(client, plan["id"])

    assert blocked == [LAB]
    assert response.status_code == 200 and stored_records() == []
    applied = (await client.get(f"{BASE}/plans/{plan['id']}")).json()["data"]
    assert applied["result"]["fault"] == {"fault_id": None, "recorded": False, "reason": "lab_lock_timeout"}
    assert any(entry.levelname == "ERROR" and "lock" in entry.getMessage() for entry in caplog.records)


async def test_check_and_reveal_wait_out_a_busy_lab_lock(client, faults, monkeypatch):
    service = faults
    _plan, record = await injected(client, service)
    service.checker.outputs[(1, "show ip ospf neighbor")] = "FULL"
    async with busy_lab_lock(monkeypatch, release_after=2) as blocked:
        checked, revealed = await asyncio.gather(
            client.post(f"{TASKS}/fault:{record['fault_id']}/steps/1/check"), reveal(client, record["fault_id"]),
        )

    assert blocked == [LAB, LAB]
    assert checked.status_code == 200 and checked.json()["data"]["status"] == "done", checked.text
    assert revealed.status_code == 200 and stored_records()[0]["state"] == "revealed"


async def test_check_and_reveal_answer_503_when_the_lock_stays_busy(client, faults, monkeypatch):
    service = faults
    _plan, record = await injected(client, service)
    async with busy_lab_lock(monkeypatch) as blocked:
        checked, revealed = await asyncio.gather(
            client.post(f"{TASKS}/fault:{record['fault_id']}/steps/1/check"), reveal(client, record["fault_id"]),
        )

    assert blocked == [LAB, LAB]
    # The global lock handler's answer, not a 500.
    for response in (checked, revealed):
        assert response.status_code == 503 and response.headers.get("retry-after") == "2", response.text
    message = revealed.json()["message"]
    assert "stayed busy for 5s" in message and "within" not in message, message



async def test_a_store_that_cannot_be_opened_is_neither_set_aside_nor_written(client, faults, monkeypatch):
    import errno
    from pathlib import Path as RealPath

    service = faults
    _plan, record = await injected(client, service)
    path = lab_faults.faults_path(lab_file())
    good = path.read_text()
    original = RealPath.open

    def no_handles(self, *args, **kwargs):
        if self == path:
            raise OSError(errno.EMFILE, "Too many open files")
        return original(self, *args, **kwargs)

    monkeypatch.setattr(RealPath, "open", no_handles)
    with pytest.raises(OSError):
        await lab_faults.add_record(lab_file(), a_record())
    with pytest.raises(OSError):
        await lab_faults.update_record(lab_file(), record["fault_id"], lambda stored: stored.update(state="gone"),
                                       lab_id=EXISTING_ID)
    monkeypatch.setattr(RealPath, "open", original)

    assert path.read_text() == good and not list(path.parent.glob("faults.json.unreadable-*"))



async def test_the_summary_hides_every_diff_while_a_set_aside_store_lies_beside_it(client, faults, autonomous_on):
    service = faults
    grant, conversation_id = await grant_on(client)
    await auto_turn(client, service, conversation_id,
                    use(call("apply_console_config", node_id=1, lines=["interface Loopback9"])), say("Done."))
    path = lab_faults.faults_path(lab_file())
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("{damaged")
    # The next write sets the damaged store aside and starts a new, readable one.
    await lab_faults.add_record(lab_file(), a_record(state="restored"))
    (aside,) = list(path.parent.glob("faults.json.unreadable-*"))

    assert (await summary_node(client, grant["id"]))["diff"] == HIDDEN

    # An administrator removed (or merged) the set-aside file: the diff shows again.
    aside.unlink()
    assert (await summary_node(client, grant["id"]))["diff"]["status"] == "ok"



async def test_a_write_racing_a_new_lab_at_the_old_path_follows_its_own_lab(client, faults, labs):
    from app.services.lab_service import lab_membership_lock

    old, new = lab_file(), moved_file()
    async with lab_membership_lock(LAB):
        fault_write = asyncio.create_task(lab_faults.add_record(old, a_record()))
        progress_write = asyncio.create_task(lab_tasks.record_hint(old, EXISTING_ID, "alice", 1, 1, "nudge"))
        await asyncio.sleep(0.1)
        new.parent.mkdir(parents=True)
        old.rename(new)
        # Another lab is created at the old path before the writes get the lock.
        write_lab(labs, LAB, layout_lab(lab_id=OTHER_ID))
    await asyncio.wait_for(asyncio.gather(fault_write, progress_write), 10)

    assert not lab_faults.faults_path(old).exists() and not lab_tasks.progress_path(old, "alice").exists()
    assert len(lab_faults._load(lab_faults.faults_path(new))) == 1 and lab_tasks.progress_path(new, "alice").exists()


async def test_a_write_for_a_lab_replaced_at_its_path_writes_nothing(client, faults, labs):
    old = lab_file()
    write_lab(labs, LAB, layout_lab(lab_id=OTHER_ID))
    with pytest.raises(lab_faults.LabGone):
        await lab_faults.add_record(old, a_record())
    assert not lab_faults.faults_path(old).exists()


@pytest.mark.parametrize("body", [{"something": 1}, {"faults": {"a": 1}}, {"faults": [], "quarantined": "x"}, []])
async def test_a_fault_store_of_the_wrong_shape_is_set_aside(client, faults, body):
    path = lab_faults.faults_path(lab_file())
    path.parent.mkdir(parents=True)
    path.write_text(json.dumps(body))

    await lab_faults.add_record(lab_file(), a_record())

    (aside,) = list(path.parent.glob("faults.json.unreadable-*"))
    assert json.loads(aside.read_text()) == body and len(stored_records()) == 1


@pytest.mark.parametrize("body,aside", [
    ({"something": 1}, True), ({"lab_id": 7, "tasks": {}}, True), ({"lab_id": EXISTING_ID, "tasks": []}, True),
    # Another lab's progress has the shape: it is started again, not set aside.
    ({"lab_id": OTHER_ID, "tasks": {"1": {"1": {"status": "done", "hints": []}}}}, False),
])
async def test_a_progress_file_of_the_wrong_shape_is_set_aside(client, faults, body, aside):
    path = lab_tasks.progress_path(lab_file(), "alice")
    path.parent.mkdir(parents=True)
    path.write_text(json.dumps(body))

    await lab_tasks.record_hint(lab_file(), EXISTING_ID, "alice", 1, 1, "nudge")

    kept = [entry for entry in path.parent.iterdir() if ".unreadable-" in entry.name]
    assert bool(kept) is aside
    stored = json.loads(path.read_text())
    assert stored["lab_id"] == EXISTING_ID and stored["tasks"] == {"1": {"1": {"hints": ["nudge"]}}}
