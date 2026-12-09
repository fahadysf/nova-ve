# Copyright (c) 2026 Fahad Yousuf
# SPDX-License-Identifier: Apache-2.0

"""Startup configuration (#438): reads, reviewed saves and their routes.

The console behind the real relay and snippet engine is the headless tests'
IOS-XE stand-in, extended with a saved startup configuration. Nothing here
reaches a host, a device or a database.
"""

import asyncio
import json
import time
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
import pytest_asyncio
from fastapi import FastAPI, HTTPException
from httpx import ASGITransport, AsyncClient

from app.database import get_db
from app.dependencies import get_current_user
from app.routers import labs
from app.routers import lab_startup_config as routes
from app.services import audit_service
from app.services import lab_console_automation as lca
from app.services import lab_startup_config as startup
from app.services.api_tokens import SCOPE_CONSOLE_CONFIG
from app.services.node_runtime_service import NodeRuntimeService
from app.services.snippet_library import SnippetLibraryService
from tests.test_console_snippets import CONFIG, LAB_ID, NODE_ID, seed_runtime, until
from tests.test_lab_console_automation import (  # noqa: F401 — ``console_env`` is a fixture
    HeadlessIos,
    attach_browser,
    console_env,
    lab_document,
    make_service,
    settled,
    write_lab,
)

BODY = CONFIG[5:]  # from ``version 16.9`` on: what both configurations share
STARTUP_HEADER = [
    "Using 3000 out of 33554432 bytes",
    "!",
    "! Last configuration change at 08:00:00 UTC Sun Nov 29 2026",
    "! NVRAM config last updated at 08:00:05 UTC Sun Nov 29 2026",
    "!",
]
OLD_BODY = [line.replace("hostname r1", "hostname old-name") for line in BODY]
GUARD_COMMANDS = [
    "terminal length 0", "show running-config", "show startup-config", "terminal length 24",
]
SAVE_COMMANDS = [
    "terminal length 0", "write memory", "show running-config", "show startup-config", "terminal length 24",
]
AUDIT = {"lab_path": "/test-lab.json", "lab_name": "Test Lab", "target_type": "node", "target_id": NODE_ID,
         "target_name": "r1", "detail": {}}


class StartupIos(HeadlessIos):
    """The stand-in with NVRAM: ``show startup-config`` and ``write memory``."""

    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        self.startup: list[str] | None = [*STARTUP_HEADER, *OLD_BODY]
        self.save = "ok"  # "ok", "ignored" (claims success), "error"
        self.writes = 0

    async def _answer(self, line, send):
        if line not in ("show startup-config", "write memory"):
            await super()._answer(line, send)
            return
        self.submitted.append(line)
        if line == "show startup-config":
            if self.startup is None:
                await send("startup-config is not present\r\n")
            else:
                for text in self.startup:
                    await send(text + "\r\n")
        elif self.save == "error":
            await send("% Configuration could not be written\r\n")
        else:
            self.writes += 1
            if self.save == "ok":
                body = self.lines[self.lines.index("version 16.9"):]
                self.startup = [*STARTUP_HEADER, *body]
            await send("Building configuration...\r\n[OK]\r\n")
        await self.prompt(send)


async def allowed() -> None:
    return None


class Env:
    def __init__(self, lab_file, node, recorder, runner, base, service, events):
        self.lab_file = lab_file
        self.lab_data = lab_document()
        self.node = node
        self.recorder = recorder
        self.runner = runner
        self.base = base
        self.service = service
        self.events = events

    def sent(self):
        """Every command line the device received, without wake RETURNs."""
        return [line for line in self.node.submitted if line]

    def target(self, **changes):
        return {"lab_file": self.lab_file, "lab_id": LAB_ID, "lab_data": self.lab_data, "node_id": NODE_ID,
                "username": "admin", **changes}

    def read_lab(self):
        return json.loads(self.lab_file.read_text())

    def change_lab(self, **changes):
        self.lab_file.write_text(json.dumps({**lab_document(), **changes}))

    async def read(self, **changes):
        return await self.service.read(**self.target(**changes), wait_seconds=30, audit=dict(AUDIT))

    def request(self, run_id, **changes):
        return self.service.request_save(
            **{"lab_path": "/test-lab.json", "read_run_id": run_id, "credential_id": "nova_test1",
               "credential_name": "ci", **self.target(), **changes}
        )

    async def approved(self):
        approval = self.request((await self.read())["run_id"])
        self.service.decide(approval["id"], username="admin", approve=True, note="", read_lab=self.read_lab)
        self.node.submitted.clear()
        return approval["id"]

    async def apply(self, approval_id, **changes):
        return await self.service.apply(
            **{"approval_id": approval_id, "lab_path": "/test-lab.json", "lab_file": self.lab_file,
               "username": "admin", "credential_id": "nova_test1", "wait_seconds": 60, "audit": dict(AUDIT),
               "read_lab": self.read_lab, "authorize": allowed, **changes}
        )

    def state(self, approval_id):
        return self.service.get_approval(approval_id, username="admin")["state"]

    async def refused(self, awaitable):
        with pytest.raises(lca.HeadlessRefusal) as caught:
            await awaitable
        return caught.value


@pytest_asyncio.fixture()
async def env(console_env, monkeypatch):  # noqa: F811
    # The fixture's loopback console answers without hardware latency. Keep
    # the real startup recipes and prompt checks with shorter quiet windows.
    monkeypatch.setattr(lca, "MIN_SETTLE", 0.1)
    monkeypatch.setattr(startup, "DEFINITIONS", {
        snippet_id: replace(snippet, limits=replace(snippet.limits, settle_seconds=0.1))
        for snippet_id, snippet in startup.DEFINITIONS.items()
    })
    lab_file = write_lab()
    NodeRuntimeService.reset_registry()
    events = []

    async def record(event, **fields):
        events.append((event, fields))

    monkeypatch.setattr(audit_service, "record", record)
    node = StartupIos()
    seed_runtime(monkeypatch, await node.start())
    recorder, runner, base = make_service()
    service = startup.StartupConfigService(automation=base)
    yield Env(lab_file, node, recorder, runner, base, service, events)
    base.cancel_all()
    await service.drain()
    await recorder.close_all()
    await node.close()
    NodeRuntimeService.reset_registry()


# ---------------------------------------------------------------------------
# Declarations and comparison
# ---------------------------------------------------------------------------


def commands(snippet_id):
    definition = startup.DEFINITIONS[snippet_id]
    return [step.command for step in definition.steps] + [step.command for step in definition.restore]


def test_the_command_vocabulary_is_fixed_and_private():
    assert commands(startup.READ_SNIPPET_ID) == ["end", *GUARD_COMMANDS]
    assert commands(startup.SAVE_SNIPPET_ID) == ["end", *SAVE_COMMANDS]
    assert not any(definition.variables for definition in startup.DEFINITIONS.values())
    library = SnippetLibraryService().load()
    assert all(library.find(snippet_id) is None for snippet_id in startup.DEFINITIONS)
    # The general headless grammar still refuses the write.
    assert lca.classify_definition(startup.DEFINITIONS[startup.SAVE_SNIPPET_ID]) is None


@pytest.mark.parametrize("changes, expected", [
    ({}, True),
    ({"template": "csr1000v"}, True),
    ({"template": "csr1000vng", "image": "csr1000vng-universalk9.16.09"}, True),
    ({"template": "vios", "image": "vios-adventerprisek9"}, False),
    ({"template": "c8000v"}, False),
    ({"type": "iol"}, False),
    ({"image": "vios-adventerprisek9"}, False),
])
def test_only_declared_templates_and_images_are_supported(changes, expected):
    node = {**lab_document()["nodes"][str(NODE_ID)], **changes}
    assert startup.supports(node) is expected


def test_comparison_ignores_the_preamble_only():
    running = "\n".join(CONFIG) + "\n"
    saved = "\n".join([*STARTUP_HEADER, *BODY]) + "\n"
    assert startup.config_digest(running) == startup.config_digest(saved)
    assert startup.config_digest(running) != startup.config_digest(saved.replace("   with   ", " with "))
    # Inside the configuration, blank lines and comment-like lines count.
    banner = saved.replace("line con 0", "banner motd ^C\n\n! Last configuration change\n^C\nline con 0")
    assert startup.config_digest(banner) != startup.config_digest(banner.replace("^C\n\n!", "^C\n!"))
    assert "Last configuration change" in startup.normalize_config(banner)
    assert startup.config_digest("hostname a\nntp clock-period 17\nend") == startup.config_digest("hostname a\nend")


def test_the_reviewed_changes_are_bounded_and_say_when_cut_off():
    old = "\n".join(f"line {index}" for index in range(5))
    small = startup.config_diff(old, old.replace("line 2", "line two"))
    assert (small["added"], small["removed"], small["truncated"]) == (1, 1, False)
    assert "-line 2" in small["lines"] and "+line two" in small["lines"]
    large = startup.config_diff("hostname a", "\n".join(f"entry {index}" for index in range(5000)))
    assert large["truncated"] and large["added"] == 5000
    assert len(large["lines"]) <= startup.DIFF_MAX_LINES
    assert sum(len(line.encode()) + 1 for line in large["lines"]) <= startup.DIFF_MAX_BYTES
    long = startup.config_diff("a", "b" * 5000)
    assert long["truncated"] and max(map(len, long["lines"])) <= startup.DIFF_LINE_MAX + 1
    effects = startup._effects(large, "sha256:x", "f" * 32)
    assert "cut off" in effects[-1] and "f" * 32 in effects[-1]


def test_read_content_is_bounded_but_digested_whole():
    text = "x" * (startup.CONTENT_LIMIT + 10)
    source = startup._source(text)
    assert source["truncated"] and len(source["content"]) == startup.CONTENT_LIMIT
    assert source["digest"] == startup.config_digest(text) and source["bytes"] == len(text)


# ---------------------------------------------------------------------------
# Reading
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_read_reports_running_and_startup_separately(env):
    result = await env.read()
    assert result["outcome"] == "success", result
    assert result["in_sync"] is False
    assert "hostname r1" in result["running"]["content"]
    assert "hostname old-name" in result["startup"]["content"]
    assert result["running"]["digest"] != result["startup"]["digest"]
    assert env.sent() == GUARD_COMMANDS and env.node.writes == 0
    await settled(env.base, env.recorder)
    # The run is an ordinary durable run of the lab.
    assert [run["status"] for run in env.runner.list_runs(lab_file=env.lab_file, lab_id=LAB_ID)] == ["succeeded"]
    assert env.service.capability(**env.target())["ready"] is True


@pytest.mark.asyncio
async def test_a_read_still_running_is_fetched_by_its_run_id(env):
    first = await env.service.read(**env.target(), wait_seconds=0, audit=dict(AUDIT))
    assert first["outcome"] == "pending" and first["in_sync"] is None
    with pytest.raises(lca.HeadlessRefusal) as caught:
        env.request(first["run_id"])
    assert caught.value.reason == "read_not_successful"
    await settled(env.base, env.recorder)
    final = env.service.report(
        lab_file=env.lab_file, lab_id=LAB_ID, node_id=NODE_ID, username="admin", run_id=first["run_id"]
    )
    assert final["outcome"] == "success" and final["in_sync"] is False


@pytest.mark.asyncio
async def test_a_missing_startup_configuration_is_not_guessed(env):
    env.node.startup = None
    result = await env.read()
    assert result["outcome"] == "fail" and result["reason"] == "incomplete_capture"
    assert result["running"] is not None and result["startup"] is None and result["in_sync"] is None
    with pytest.raises(lca.HeadlessRefusal) as caught:
        env.request(result["run_id"])
    assert caught.value.reason == "read_not_successful"
    await settled(env.base, env.recorder)


@pytest.mark.asyncio
async def test_shutdown_grace_does_not_cancel_a_pending_save():
    service = startup.StartupConfigService()
    finished = asyncio.Event()
    save = asyncio.create_task(finished.wait())
    service._tasks.add(save)
    try:
        await service.wait_for_saves(timeout=0)
        assert not save.done()
    finally:
        finished.set()
        await save


@pytest.mark.asyncio
async def test_unsupported_and_stopped_nodes_never_reach_the_console(env, monkeypatch):
    document = lab_document()
    document["nodes"][str(NODE_ID)]["template"] = "vios"
    refusal = await env.refused(env.read(lab_data=document))
    assert (refusal.reason, refusal.code) == ("startup_config_unsupported", 422)
    answer = env.service.capability(**env.target(lab_data=document))
    assert answer["supported"] is False and answer["operations"] == []
    NodeRuntimeService.reset_registry()
    assert (await env.refused(env.read())).reason == "node_stopped"
    assert env.node.received == [] and not env.recorder._sessions


@pytest.mark.asyncio
async def test_an_open_browser_console_blocks_a_read(env):
    port = env.node.server.sockets[0].getsockname()[1]
    _session, writer = await attach_browser(env.recorder, env.lab_file, port)
    try:
        assert (await env.refused(env.read())).reason == "console_busy"
        assert env.sent() == []
    finally:
        writer.close()


# ---------------------------------------------------------------------------
# Approvals
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_an_approval_shows_the_changes_and_binds_the_reader(env):
    read = await env.read()
    approval = env.request(read["run_id"])
    assert approval["state"] == "pending" and approval["operation"] == "startup_config_save"
    assert approval["running_digest"] == read["running"]["digest"]
    assert "-hostname old-name" in approval["effects"] and "+hostname r1" in approval["effects"]
    for changes in ({"username": "someone-else"}, {"read_run_id": "0" * 32}):
        with pytest.raises(lca.HeadlessRefusal) as caught:
            env.request(read["run_id"], **changes)
        assert caught.value.reason == "read_unknown"
    assert (await env.refused(env.apply(approval["id"]))).reason == "approval_pending"
    for lookup in ({"username": "someone-else"}, {"credential_id": "nova_other"}):
        with pytest.raises(lca.HeadlessRefusal) as caught:
            env.service.get_approval(approval["id"], **lookup)
        assert caught.value.reason == "approval_unknown"
    env.service.decide(approval["id"], username="admin", approve=False, note="no", read_lab=env.read_lab)
    assert (await env.refused(env.apply(approval["id"]))).reason == "approval_denied"
    assert env.node.writes == 0


@pytest.mark.asyncio
async def test_old_and_in_sync_reads_cannot_be_approved(env, monkeypatch):
    run_id = (await env.read())["run_id"]
    monkeypatch.setattr(startup, "READ_FRESH_SECONDS", -1)
    with pytest.raises(lca.HeadlessRefusal) as caught:
        env.request(run_id)
    assert caught.value.reason == "read_expired"
    monkeypatch.undo()
    seed_runtime(monkeypatch, env.node.server.sockets[0].getsockname()[1])
    env.node.startup = [*STARTUP_HEADER, *BODY]
    await settled(env.base, env.recorder)
    again = await env.read()
    assert again["in_sync"] is True
    with pytest.raises(lca.HeadlessRefusal) as caught:
        env.request(again["run_id"])
    assert caught.value.reason == "already_in_sync"


@pytest.mark.asyncio
async def test_an_approved_save_writes_once_verifies_and_replays(env):
    approval_id = await env.approved()
    result = await env.apply(approval_id)
    assert (result["outcome"], result["startup_state"], result["replayed"]) == ("success", "saved", False), result
    assert result["in_sync"] is True and env.node.writes == 1
    assert env.sent() == [*GUARD_COMMANDS, *SAVE_COMMANDS]
    again = await env.apply(approval_id)
    assert again["replayed"] is True and again["run_id"] == result["run_id"]
    assert env.node.writes == 1 and env.sent() == [*GUARD_COMMANDS, *SAVE_COMMANDS]
    assert env.state(approval_id) == "applied"
    await settled(env.base, env.recorder)
    assert not env.service.automation().held
    runs = env.runner.list_runs(lab_file=env.lab_file, lab_id=LAB_ID)
    assert {run["status"] for run in runs} == {"succeeded"} and len(runs) == 3
    assert "startup_config_approval.applied" in [event for event, _ in env.events]
    trail = json.dumps(env.events, default=str)
    assert "hostname" not in trail and "enable secret" not in trail


@pytest.mark.asyncio
async def test_a_changed_running_configuration_is_stale_and_unwritten(env):
    approval_id = await env.approved()
    env.node.lines = [line.replace("hostname r1", "hostname changed") for line in CONFIG]
    refusal = await env.refused(env.apply(approval_id))
    assert refusal.reason == "approval_stale" and refusal.data["reason"] == "running_config_changed"
    assert env.node.writes == 0 and "write memory" not in env.sent()
    assert env.state(approval_id) == "stale"
    await settled(env.base, env.recorder)


@pytest.mark.parametrize("change, reason", [
    ({"meta": {"name": "Test Lab", "revision": 4}}, "revision"),
    ({"id": "another-lab"}, "lab_identity"),
    ({"nodes": {}}, "node_missing"),
])
@pytest.mark.asyncio
async def test_a_changed_lab_is_stale_before_the_console(env, change, reason):
    approval_id = await env.approved()
    env.change_lab(**change)
    refusal = await env.refused(env.apply(approval_id))
    assert refusal.reason == "approval_stale" and refusal.data["reason"] == reason
    assert env.sent() == [] and env.state(approval_id) == "stale"


@pytest.mark.asyncio
async def test_deciding_a_changed_lab_marks_it_stale(env):
    approval = env.request((await env.read())["run_id"])
    env.change_lab(meta={"name": "Test Lab", "revision": 4})
    answer, stale = env.service.decide(
        approval["id"], username="admin", approve=True, note="", read_lab=env.read_lab
    )
    assert stale == "revision" and answer["state"] == "stale"


@pytest.mark.parametrize("refuse_on, sent", [(1, []), (2, GUARD_COMMANDS)])
@pytest.mark.asyncio
async def test_a_credential_revoked_before_the_write_writes_nothing(env, refuse_on, sent):
    approval_id = await env.approved()
    calls = []

    async def authorize():
        calls.append(1)
        return "revoked" if len(calls) >= refuse_on else None

    refusal = await env.refused(env.apply(approval_id, authorize=authorize))
    assert refusal.reason == "credential_revoked"
    assert env.node.writes == 0 and env.sent() == sent
    assert env.state(approval_id) == "approved"
    await settled(env.base, env.recorder)
    assert not env.service.automation().held


@pytest.mark.asyncio
async def test_a_failed_guard_read_leaves_the_approval_usable(env):
    approval_id = await env.approved()
    saved, env.node.startup = env.node.startup, None
    refusal = await env.refused(env.apply(approval_id))
    assert refusal.reason == "guard_failed" and env.node.writes == 0
    assert env.state(approval_id) == "approved"
    await settled(env.base, env.recorder)
    env.node.startup = saved
    assert (await env.apply(approval_id))["startup_state"] == "saved"


@pytest.mark.asyncio
async def test_a_busy_console_leaves_the_approval_usable(env):
    approval_id = await env.approved()
    port = env.node.server.sockets[0].getsockname()[1]
    await settled(env.base, env.recorder)
    _session, writer = await attach_browser(env.recorder, env.lab_file, port)
    try:
        assert (await env.refused(env.apply(approval_id))).reason == "console_busy"
        assert env.node.writes == 0 and env.state(approval_id) == "approved"
    finally:
        writer.close()


@pytest.mark.parametrize("mode, state", [("ignored", "differs"), ("error", "unconfirmed")])
@pytest.mark.asyncio
async def test_an_unverified_write_is_reported_and_spends_the_approval(env, mode, state):
    approval_id = await env.approved()
    env.node.save = mode
    result = await env.apply(approval_id)
    assert (result["outcome"], result["startup_state"]) == ("fail", state), result
    assert env.state(approval_id) == "applied"
    assert (await env.apply(approval_id))["replayed"] is True
    assert env.sent().count("write memory") == 1
    await settled(env.base, env.recorder)


@pytest.mark.asyncio
async def test_a_caller_that_stops_waiting_reads_the_result_later(env):
    approval_id = await env.approved()
    first = await env.apply(approval_id, wait_seconds=0)
    assert first["outcome"] == "pending"
    assert (await env.refused(env.apply(approval_id))).reason == "approval_busy"
    # Listing history through the shared runner leaves a live startup run alone.
    assert await until(lambda: env.runner._runs)
    listed = env.runner.list_runs(lab_file=env.lab_file, lab_id=LAB_ID)
    assert [run["status"] for run in listed].count("running") == 1
    assert "interrupted" not in {run["status"] for run in listed}
    await asyncio.wait_for(env.service.drain(), 30)
    approval = env.service.get_approval(approval_id, credential_id="nova_test1")
    assert approval["state"] == "applied" and approval["result"]["startup_state"] == "saved"
    assert env.node.writes == 1
    await settled(env.base, env.recorder)


@pytest.mark.asyncio
async def test_an_expired_approval_cannot_be_applied(env):
    approval_id = await env.approved()
    env.service._approvals[approval_id].expires_at = time.time() - 1
    assert (await env.refused(env.apply(approval_id))).reason == "approval_expired"
    assert env.sent() == []


@pytest.mark.asyncio
async def test_another_lab_or_account_cannot_apply(env):
    approval_id = await env.approved()
    assert (await env.refused(env.apply(approval_id, lab_path="/other.json"))).reason == "approval_lab_mismatch"
    assert (await env.refused(env.apply(approval_id, username="other"))).reason == "approval_forbidden"
    assert (await env.refused(env.apply(approval_id, credential_id="nova_other"))).reason == "approval_unknown"
    assert env.sent() == []


# ---------------------------------------------------------------------------
# Routes
# ---------------------------------------------------------------------------

NODE = f"/api/labs/test-lab.json/nodes/{NODE_ID}/startup-config"
DECISIONS = "/api/labs/_/startup-config-approvals"
TOKEN = SimpleNamespace(credential_id="nova_test1", name="ci", id="token-uuid")
EVERY_ROUTE = [
    ("GET", NODE, None),
    ("POST", f"{NODE}/read", {}),
    ("GET", f"{NODE}/reads/{'0' * 32}", None),
    ("POST", f"{NODE}/approvals", {"read_run_id": "0" * 32}),
    ("GET", f"{NODE}/approvals/{'a' * 24}", None),
    ("POST", f"{NODE}/apply", {"approval_id": "a" * 24}),
    ("GET", DECISIONS, None),
    ("POST", f"{DECISIONS}/{'a' * 24}/decision", {"approve": True}),
]


def client(monkeypatch, service, *, token=None, authenticated=True, html5=True, folder="/", role="admin"):
    application = FastAPI()
    application.include_router(routes.router)
    application.add_exception_handler(labs.LabAccessDenied, labs.lab_access_denied_handler)

    @application.api_route("/api/labs/{lab_path:path}", methods=["GET", "POST"])
    async def catch_all(lab_path: str):
        return {"catch_all": lab_path}

    if token is not None:
        @application.middleware("http")
        async def stamp(request, call_next):
            request.state.api_token = token
            return await call_next(request)

    user = SimpleNamespace(username="admin", role=role, folder=folder, html5=html5)

    def current_user():
        if not authenticated:
            raise HTTPException(status_code=401, detail={"code": 401})
        return user

    application.dependency_overrides[get_current_user] = current_user
    application.dependency_overrides[get_db] = lambda: SimpleNamespace(
        execute=AsyncMock(return_value=SimpleNamespace(scalar_one_or_none=lambda: None)),
    )
    monkeypatch.setattr(routes, "get_startup_config", lambda: service)
    monkeypatch.setattr(routes, "_authorizer", lambda principal, scoped: allowed)
    return AsyncClient(transport=ASGITransport(app=application), base_url="http://testserver")


@pytest.mark.asyncio
async def test_every_route_precedes_the_catch_all_and_needs_authentication(env, monkeypatch):
    async with client(monkeypatch, env.service, authenticated=False) as http:
        responses = [await http.request(method, path, json=body) for method, path, body in EVERY_ROUTE]
    assert [response.status_code for response in responses] == [401] * len(EVERY_ROUTE), [r.text for r in responses]


@pytest.mark.asyncio
async def test_the_token_requests_and_applies_and_the_session_decides(env, monkeypatch):
    async with client(monkeypatch, env.service, token=TOKEN) as token:
        capability = (await token.get(NODE)).json()["data"]
        assert capability["supported"] and capability["profile"] == "cisco-iosxe-csr"
        assert "127.0.0.1" not in json.dumps(capability)
        read = (await token.post(f"{NODE}/read", json={})).json()["data"]
        assert read["outcome"] == "success", read
        fetched = await token.get(f"{NODE}/reads/{read['run_id']}")
        assert fetched.json()["data"]["running"] == read["running"]
        created = await token.post(f"{NODE}/approvals", json={"read_run_id": read["run_id"]})
        assert created.status_code == 201, created.text
        approval_id = created.json()["data"]["id"]
        # A token never attests to its own approval.
        assert (await token.get(DECISIONS)).json()["reason"] == "session_required"
        own = await token.post(f"{DECISIONS}/{approval_id}/decision", json={"approve": True})
        assert own.status_code == 403 and env.state(approval_id) == "pending"
        early = await token.post(f"{NODE}/apply", json={"approval_id": approval_id})
        assert (early.status_code, early.json()["reason"]) == (409, "approval_pending")
    async with client(monkeypatch, env.service) as session:
        listed = (await session.get(DECISIONS)).json()["data"]["approvals"]
        assert [item["id"] for item in listed] == [approval_id]
        for path, body in ((f"{NODE}/approvals", {"read_run_id": read["run_id"]}),
                           (f"{NODE}/apply", {"approval_id": approval_id})):
            refused = await session.post(path, json=body)
            assert (refused.status_code, refused.json()["reason"]) == (403, "credential_required")
        decided = await session.post(f"{DECISIONS}/{approval_id}/decision", json={"approve": True})
        assert decided.status_code == 200 and decided.json()["data"]["state"] == "approved", decided.text
    await settled(env.base, env.recorder)
    async with client(monkeypatch, env.service, token=TOKEN) as token:
        other = await token.post("/api/labs/test-lab.json/nodes/99/startup-config/apply",
                                 json={"approval_id": approval_id})
        assert other.status_code == 404 and env.node.writes == 0
        applied = await token.post(f"{NODE}/apply", json={"approval_id": approval_id})
        assert applied.status_code == 200, applied.text
        assert applied.json()["data"]["startup_state"] == "saved" and applied.json()["replayed"] is False
        replay = await token.post(f"{NODE}/apply", json={"approval_id": approval_id})
        assert replay.json()["replayed"] is True and env.node.writes == 1
        final = (await token.get(f"{NODE}/approvals/{approval_id}")).json()["data"]
        assert final["state"] == "applied" and final["result"]["outcome"] == "success"
    await settled(env.base, env.recorder)


@pytest.mark.asyncio
async def test_requests_cannot_carry_commands_and_access_rules_apply(env, monkeypatch):
    async with client(monkeypatch, env.service, token=TOKEN) as http:
        for path, body in (
            (f"{NODE}/read", {"command": "reload"}),
            (f"{NODE}/approvals", {"read_run_id": "0" * 32, "config": "hostname x"}),
            (f"{NODE}/apply", {"approval_id": "a" * 24, "command": "reload"}),
        ):
            assert (await http.post(path, json=body)).status_code == 422
    async with client(monkeypatch, env.service, html5=False) as http:
        assert (await http.post(f"{NODE}/read", json={})).json()["reason"] == "html5_disabled"
    async with client(monkeypatch, env.service, folder="/elsewhere", role="user") as http:
        assert (await http.post(f"{NODE}/read", json={})).status_code == 403
    assert env.node.received == []


@pytest.mark.parametrize("changes, expected", [
    ({}, None),
    ({"gone": True}, "revoked"),
    ({"scopes": frozenset()}, "scope"),
    ({"permits": False}, "lab_access"),
    ({"html5": False}, "lab_access"),
    ({"folder": "/", "role": "user", "owner": "bob"}, "lab_access"),
    ({"folder": "/elsewhere", "role": "user", "owner": "admin"}, None),
    ({"folder": "/elsewhere", "role": "user", "path": "Shared/test-lab.json"}, None),
])
@pytest.mark.asyncio
async def test_the_credential_is_read_again_before_a_write(monkeypatch, changes, expected):
    current = None if changes.get("gone") else SimpleNamespace(
        scopes=changes.get("scopes", frozenset({SCOPE_CONSOLE_CONFIG})),
        permits_lab=lambda path: changes.get("permits", True),
        user=SimpleNamespace(
            username="admin", html5=changes.get("html5", True), folder=changes.get("folder", "/"),
            role=changes.get("role", "admin"),
        ),
    )

    async def lookup(_db, token_id):
        assert token_id == TOKEN.id
        return current

    class Session:
        async def execute(self, _statement):
            owner = changes.get("owner")
            row = None if owner is None else SimpleNamespace(id="test-lab-id", owner=owner)
            return SimpleNamespace(scalar_one_or_none=lambda: row)

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_exc):
            return False

    monkeypatch.setattr(routes, "lookup_pat", lookup)
    monkeypatch.setattr(routes, "async_session_maker", Session)
    assert await routes._authorizer(TOKEN, changes.get("path", "test-lab.json"))() == expected
