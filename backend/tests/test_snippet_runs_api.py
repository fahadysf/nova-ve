# Copyright (c) 2026 Fahad Yousuf <fahadysf@gmail.com>
# SPDX-License-Identifier: Apache-2.0

"""Console snippets API (#429): routes, authorization, retention and wiring.

The console behind the relay is the same IOS-XE stand-in the engine tests
use (``tests/test_console_snippets.py``); these tests sit the HTTP layer on
top of it.
"""

import asyncio
import json
import os
from types import SimpleNamespace

import pytest
import pytest_asyncio
from httpx import ASGITransport, AsyncClient

from app.config import Settings, get_settings
from app.database import get_db
from app.dependencies import get_current_user
from app.main import app
from app.routers import labs, snippets as snippets_router
from app.services import console_snippets as cs
from app.services.console_recording import ConsoleRecordingService
from app.services.node_runtime_service import NodeRuntimeService
from app.services.recording_retention import expire_recordings
from tests.test_console_snippets import (
    EXPECTED_CONFIG,
    LAB_ID,
    NODE_ID,
    NONCE,
    RUNNING,
    FakeIos,
    FakeLibrary,
    clock,
    definition,
    make_harness,
    teardown,
    until,
)

BASE = "/api/labs/test-lab.json"
NODE = f"{BASE}/nodes/{NODE_ID}/snippets"
RUNS = f"{BASE}/snippets/runs"


def override_user(monkeypatch, username="admin", role="admin", folder="/", html5=True):
    monkeypatch.setitem(
        app.dependency_overrides, get_current_user,
        lambda: SimpleNamespace(username=username, role=role, folder=folder, html5=html5),
    )


def install(monkeypatch, harness, *, owner="owner"):
    monkeypatch.setattr(snippets_router, "get_snippet_runner", lambda: harness.service)
    monkeypatch.setattr(snippets_router, "get_console_recorder", lambda: harness.recorder)
    monkeypatch.setitem(app.dependency_overrides, get_db, lambda: None)

    lab_path = harness.lab_file.relative_to(get_settings().LABS_DIR).as_posix()

    async def get_lab(self, filename):
        assert filename == lab_path
        return SimpleNamespace(owner=owner, id=LAB_ID)

    monkeypatch.setattr("app.routers.snippets.LabService.get_lab_by_filename", get_lab)


def client():
    return AsyncClient(transport=ASGITransport(app=app), base_url="http://testserver")


def start_body(harness, **overrides):
    return {
        "revision": harness.service.definitions().find("ios-running-config").definition.revision,
        "variables": {},
        "console": "primary",
        "console_session": harness.session.session_id,
        "runtime_generation": NodeRuntimeService().runtime_generation(LAB_ID, NODE_ID),
        **overrides,
    }


@pytest_asyncio.fixture()
async def harness(tmp_path, monkeypatch, request):
    lab_dir = tmp_path / "labs"
    lab_file = lab_dir / getattr(request, "param", "test-lab.json")
    lab_file.parent.mkdir(parents=True)
    lab_file.write_text(json.dumps({
        "schema": 2, "id": LAB_ID, "meta": {"name": "Test Lab"},
        "nodes": {str(NODE_ID): {
            "id": NODE_ID, "name": "r1", "type": "qemu", "template": "csr",
            "image": "csr1000v-universalk9.16.09.01", "console": "telnet",
        }},
    }))
    monkeypatch.setenv("LABS_DIR", str(lab_dir))
    monkeypatch.setenv("RECORDINGS_ENABLED", "true")
    monkeypatch.setenv("CONSOLE_SNIPPETS_ENABLED", "true")
    get_settings.cache_clear()
    harness = await make_harness(
        lab_file, monkeypatch, FakeLibrary(definition(RUNNING)), FakeIos(),
    )
    await harness.press_return()
    yield harness
    await teardown(harness)
    get_settings.cache_clear()


async def finished_run(harness):
    """A succeeded run with its capture on disk, console back at rest."""
    record = await harness.run()
    assert record["status"] == "succeeded", record
    await settle(harness)
    return record


async def settle(harness):
    """Let the last prompt sit for longer than the settle window."""
    await asyncio.sleep(0.16)


# ---------------------------------------------------------------------------
# Eligibility, preview, start
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_eligible_reports_the_relay_bound_to_the_attachment_nonce(harness, monkeypatch):
    install(monkeypatch, harness)
    async with client() as http:
        unauthenticated = await http.get(f"{NODE}?console=primary")
    override_user(monkeypatch)
    async with client() as http:
        mine = await http.get(f"{NODE}?console=primary&attachment={NONCE}")
        unknown = await http.get(f"{NODE}?console=primary&attachment={'a' * 32}")
        legacy = await http.get(f"{NODE}?console=primary")
        malformed = await http.get(f"{NODE}?console=primary&attachment=xyz")
        second = await http.get(f"{NODE}?console=second")
        missing_node = await http.get(f"{BASE}/nodes/99/snippets")
        missing_lab = await http.get("/api/labs/nowhere.json/nodes/3/snippets")

    assert mine.status_code == 200
    data = mine.json()["data"]
    assert data["console_session"] == harness.session.session_id and data["console_attached"] is True
    assert [item["id"] for item in data["snippets"]] == ["ios-running-config"]
    assert data["snippets"][0]["revision"] and data["snippets"][0]["limits"]["settle_seconds"] == 0.1
    # Another nonce belongs to another window: no relay is reported, so a run
    # can never start against this window's console from there.
    assert unknown.json()["data"]["console_session"] is None
    assert unknown.json()["data"]["console_attached"] is False
    assert unknown.json()["data"]["snippets"] == data["snippets"]
    # Older clients without a nonce still get the latest relay for the node.
    assert legacy.json()["data"]["console_session"] == harness.session.session_id
    assert malformed.json() == {
        "code": 400, "status": "fail",
        "message": "The attachment parameter must be 32 lower-case hexadecimal characters.", "data": None,
    }
    assert second.json()["data"]["reason"] == "console_unavailable"
    assert missing_node.json()["code"] == 404 and missing_lab.json()["code"] == 404
    assert unauthenticated.status_code == 401


@pytest.mark.asyncio
async def test_lab_access_scope_applies_to_every_snippet_route(harness, monkeypatch):
    override_user(monkeypatch, username="outsider", role="user", folder="/users/outsider")
    install(monkeypatch, harness)
    body = start_body(harness)
    async with client() as http:
        responses = [
            await http.get(f"{NODE}?console=primary"),
            await http.get(f"{BASE}/snippet-catalog"),
            await http.post(f"{NODE}/ios-running-config/preview", json=body),
            await http.post(f"{NODE}/ios-running-config/runs", json=body),
            await http.get(RUNS),
            await http.get(f"{RUNS}/{'0' * 32}"),
            await http.post(f"{RUNS}/{'0' * 32}/cancel"),
            await http.get(f"{RUNS}/{'0' * 32}/files/running-config"),
            await http.get(f"{RUNS}/{'0' * 32}/files/running-config/content"),
            await http.delete(f"{RUNS}/{'0' * 32}"),
        ]
    assert [response.status_code for response in responses] == [403] * 10
    assert harness.node.commands == [""]


@pytest.mark.asyncio
async def test_preview_resolves_variables_without_touching_the_console(harness, monkeypatch):
    override_user(monkeypatch)
    install(monkeypatch, harness)
    revision = harness.service.definitions().find("ios-running-config").definition.revision
    async with client() as http:
        preview = await http.post(f"{NODE}/ios-running-config/preview", json={"revision": revision})
        stale = await http.post(f"{NODE}/ios-running-config/preview", json={"revision": "0" * 16})
        unknown_snippet = await http.post(f"{NODE}/nope/preview", json={"revision": revision})
        bad_variables = await http.post(f"{NODE}/ios-running-config/preview", json={"revision": revision, "variables": {"nope": 1}})
        not_an_object = await http.post(f"{NODE}/ios-running-config/preview", json={"revision": revision, "variables": 5})
    assert preview.json()["data"] == {
        "id": "ios-running-config", "revision": revision, "out_of_scope": [],
        "steps": [
            {"index": 0, "kind": "command", "command": "end", "seconds": None, "capture": None, "when_mode": "config"},
            {"index": 1, "kind": "command", "command": "terminal length 0", "seconds": None, "capture": None, "when_mode": None},
            {"index": 2, "kind": "command", "command": "show running-config", "seconds": None,
             "capture": "running-config", "when_mode": None},
        ],
        "restore": ["terminal length 24"],
    }
    assert stale.json()["code"] == 409 and stale.json()["data"] == {"reason": "stale_revision"}
    assert unknown_snippet.json()["code"] == 404
    assert unknown_snippet.json()["data"] == {"reason": "snippet_ineligible"}
    assert bad_variables.json()["code"] == 400
    assert bad_variables.json()["data"] == {
        "reason": "invalid_variables", "field": "nope", "fields": {"nope": "This variable is not declared by the snippet."},
    }
    # The structured field is top-level too: the console runner compares it
    # with its form fields by bare variable name.
    assert bad_variables.json()["field"] == "nope" and bad_variables.json()["fields"] == {"nope": "This variable is not declared by the snippet."}
    assert not_an_object.status_code == 422  # a non-object is rejected by the request schema
    assert harness.node.commands == [""]


@pytest.mark.asyncio
async def test_start_returns_the_run_and_the_outcome_is_readable(harness, monkeypatch, audit_events):
    override_user(monkeypatch)
    install(monkeypatch, harness)
    async with client() as http:
        started = await http.post(f"{NODE}/ios-running-config/runs", json=start_body(harness))
        assert started.json()["code"] == 200, started.text
        run = started.json()["data"]
        assert run["status"] == "running" and run["current_step"] == 1 and run["step_count"] == 3
        assert run["actor"] == "admin" and run["node_name"] == "r1" and run["lab_id"] == LAB_ID
        assert run["snippet_id"] == "ios-running-config" and run["artifacts"] == []
        assert "schema" not in run and "attachment" not in json.dumps(run)
        assert await until(lambda: not harness.service.is_active(run["id"]))
        final = (await http.get(f"{RUNS}/{run['id']}")).json()["data"]
    assert final["status"] == "succeeded" and final["current_step"] is None and final["finished_at"]
    assert final["artifacts"][0]["name"] == "running-config"
    started_event = next(event for event in audit_events if event.event == "snippet.run")
    assert started_event.actor == "admin" and started_event.detail["run_id"] == run["id"]
    assert started_event.detail["console_mode"] == "primary" and started_event.detail["step_count"] == 3
    assert started_event.target_name == "r1" and started_event.lab_name == "Test Lab"
    assert run["out_of_scope"] == [] and "out_of_scope" not in started_event.detail
    assert "show running-config" not in json.dumps(vars(started_event), default=str)


@pytest.mark.asyncio
async def test_node_discovery_preview_and_run_include_image_mismatches(harness, monkeypatch, audit_events):
    override_user(monkeypatch)
    install(monkeypatch, harness)
    lab = json.loads(harness.lab_file.read_text())
    lab["nodes"][str(NODE_ID)]["image"] = "i86bi_linux-l3"
    harness.lab_file.write_text(json.dumps(lab))
    body = start_body(harness)
    preview_url, runs_url = f"{NODE}/ios-running-config/preview", f"{NODE}/ios-running-config/runs"
    async with client() as http:
        listed = (await http.get(f"{NODE}?console=primary&attachment={NONCE}")).json()["data"]
        preview = await http.post(preview_url, json=body)
        started = await http.post(runs_url, json=body)
        assert started.json()["code"] == 200, started.text
        run_id = started.json()["data"]["id"]
        assert await until(lambda: not harness.service.is_active(run_id))
        final = (await http.get(f"{RUNS}/{run_id}")).json()["data"]

    assert listed["reason"] is None and listed["console_session"] == harness.session.session_id
    assert [(item["id"], item["out_of_scope"]) for item in listed["snippets"]] == [("ios-running-config", ["image"])]
    assert preview.json()["data"]["out_of_scope"] == ["image"]
    assert final["status"] == "succeeded" and final["out_of_scope"] == ["image"]
    assert harness.node.commands.count("show running-config") == 1
    started_events = [event for event in audit_events if event.event == "snippet.run"]
    assert [event.detail["out_of_scope"] for event in started_events] == [["image"]]


@pytest.mark.asyncio
async def test_lab_snippet_catalog_groups_by_any_node_image_and_honors_access(harness, monkeypatch):
    install(monkeypatch, harness)
    lab = json.loads(harness.lab_file.read_text())
    lab["nodes"].update({
        "4": {"id": 4, "image": "veos-4"},
        "5": {"id": 5, "image": "VEOS-4"},
    })
    nested = harness.lab_file.parent / "Shared" / "nodes" / "mixed.json"
    nested.parent.mkdir(parents=True)
    nested.write_text(json.dumps(lab))
    url = "/api/labs/Shared/nodes/mixed.json/snippet-catalog"
    harness.service._library = FakeLibrary(
        clock("nonmatching", extra="images: ['iosv*']"),
        definition(RUNNING),
        clock("eos", console="second", extra="images: ['regex:/veos-[0-9]+/']"),
        clock("all-images"),
    )
    async with client() as http:
        assert (await http.get(url)).status_code == 401
        override_user(monkeypatch, username="editor", role="editor", html5=False)
        assert (await http.get(url)).json()["code"] == 403

        override_user(monkeypatch, username="editor", role="editor", folder="/users/editor")
        listed = (await http.get(url)).json()["data"]
        assert listed["reason"] is None
        assert [
            (entry["id"], entry["matching_node_ids"], entry["out_of_scope"])
            for entry in listed["snippets"]
        ] == [
            ("ios-running-config", [NODE_ID], []),
            ("eos", [4, 5], []),
            ("all-images", [NODE_ID, 4, 5], []),
            ("nonmatching", [], ["image"]),
        ]

        # A definition edit and the next discovery use the new matching rules.
        harness.service._library.items["nonmatching"] = clock("nonmatching", extra="images: ['veos*']")
        refreshed = (await http.get(url)).json()["data"]["snippets"]
        assert refreshed[0]["id"] == "nonmatching"
        assert refreshed[0]["matching_node_ids"] == [4, 5]

        monkeypatch.setenv("CONSOLE_SNIPPETS_ENABLED", "false")
        get_settings.cache_clear()
        disabled = (await http.get(url)).json()["data"]
        assert disabled == {"snippets": [], "reason": "feature_disabled"}


@pytest.mark.asyncio
async def test_start_refusals_carry_a_reason_and_send_nothing(harness, monkeypatch):
    override_user(monkeypatch)
    install(monkeypatch, harness)
    cases = [
        (dict(revision="0" * 16), 409, "stale_revision"),
        (dict(console_session="0" * 8), 409, "console_replaced"),
        (dict(runtime_generation="f" * 16), 409, "runtime_changed"),
        (dict(variables={"nope": 1}), 400, "invalid_variables"),
    ]
    async with client() as http:
        for overrides, code, reason in cases:
            response = await http.post(f"{NODE}/ios-running-config/runs", json=start_body(harness, **overrides))
            assert response.json()["code"] == code, response.text
            assert response.json()["data"]["reason"] == reason
        # A half-typed command line: the run must not submit it.
        await harness.browser.type("reload")
        await asyncio.sleep(0.2)
        idle = await http.post(f"{NODE}/ios-running-config/runs", json=start_body(harness))
        # A second window's relay id is never substituted.
        replaced = await http.post(f"{NODE}/ios-running-config/runs", json=start_body(harness, console_session="ffffffff"))
    assert idle.json()["code"] == 409 and idle.json()["data"] == {"reason": "console_not_idle"}
    assert "Press Enter" in idle.json()["message"]
    assert replaced.json()["data"] == {"reason": "console_replaced"}
    assert harness.node.commands == [""] and "reload" in "".join(harness.node.received)
    assert harness.service.list_runs(lab_file=harness.lab_file, lab_id=LAB_ID) == []


@pytest.mark.asyncio
async def test_busy_console_is_reported_while_a_run_is_active(harness, monkeypatch):
    override_user(monkeypatch)
    install(monkeypatch, harness)
    node = harness.node
    answer = node.answer

    async def hanging(line, send):
        if line == "show running-config":
            await node.release.wait()
            return
        await answer(line, send)

    node.answer = hanging
    async with client() as http:
        started = await http.post(f"{NODE}/ios-running-config/runs", json=start_body(harness))
        run_id = started.json()["data"]["id"]
        assert await until(lambda: "show running-config\r" in "".join(node.received))
        busy = await http.post(f"{NODE}/ios-running-config/runs", json=start_body(harness))
        eligible = (await http.get(f"{NODE}?console=primary&attachment={NONCE}")).json()["data"]
        cancel = await http.post(f"{RUNS}/{run_id}/cancel")
        again = await http.post(f"{RUNS}/{run_id}/cancel")
    assert busy.json()["code"] == 409 and busy.json()["data"] == {"reason": "console_busy"}
    assert eligible["console_busy"] is True
    assert cancel.json()["data"]["status"] == "running"  # cancellation is asynchronous
    assert await until(lambda: not harness.service.is_active(run_id))
    assert again.json()["data"]["status"] == "cancelled"


# ---------------------------------------------------------------------------
# History: visibility, downloads, deletion
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("harness", ["Shared/test-lab.json"], indirect=True, ids=["shared"])
async def test_history_visibility_follows_the_recordings_policy(harness, monkeypatch, audit_events):
    record = await finished_run(harness)
    install(monkeypatch, harness)
    runs = "/api/labs/Shared/test-lab.json/snippets/runs"
    async with client() as http:
        # The actor sees their own run.
        override_user(monkeypatch, username="admin", role="user", folder="/")
        mine = (await http.get(runs)).json()["data"]
        assert [run["id"] for run in mine] == [record["id"]]
        # Another non-owner sees nothing of it — not even that it exists.
        override_user(monkeypatch, username="bob", role="user", folder="/")
        assert (await http.get(runs)).json()["data"] == []
        assert (await http.get(f"{runs}/{record['id']}")).json()["code"] == 404
        assert (await http.get(f"{runs}/{record['id']}/files/running-config")).json()["code"] == 404
        assert (await http.post(f"{runs}/{record['id']}/cancel")).json()["code"] == 404
        assert (await http.delete(f"{runs}/{record['id']}")).json()["code"] == 404
        # The lab owner and administrators see every run.
        override_user(monkeypatch, username="owner", role="user", folder="/")
        assert [run["id"] for run in (await http.get(runs)).json()["data"]] == [record["id"]]
        override_user(monkeypatch, username="root", role="admin", folder="/")
        assert [run["id"] for run in (await http.get(runs)).json()["data"]] == [record["id"]]
        assert (await http.get(f"{runs}/{record['id']}")).json()["data"]["id"] == record["id"]
    assert harness.service.artifact_path(lab_file=harness.lab_file, lab_id=LAB_ID, run_id=record["id"], name="running-config").is_file()


@pytest.mark.asyncio
async def test_history_filters_and_invalid_ids(harness, monkeypatch):
    first = await finished_run(harness)
    second = await finished_run(harness)
    install(monkeypatch, harness)
    override_user(monkeypatch)
    async with client() as http:
        everything = (await http.get(RUNS)).json()["data"]
        by_node = (await http.get(f"{RUNS}?node_id={NODE_ID}")).json()["data"]
        other_node = (await http.get(f"{RUNS}?node_id=7")).json()["data"]
        by_snippet = (await http.get(f"{RUNS}?snippet_id=ios-running-config")).json()["data"]
        other_snippet = (await http.get(f"{RUNS}?snippet_id=other")).json()["data"]
        succeeded = (await http.get(f"{RUNS}?status=succeeded")).json()["data"]
        failed = (await http.get(f"{RUNS}?status=failed")).json()["data"]
        bad_status = await http.get(f"{RUNS}?status=whatever")
        # (".." in a URL is normalized by the client; the service tests cover it.)
        for bad in ("not-an-id", "0" * 32):
            assert (await http.get(f"{RUNS}/{bad}")).json()["code"] == 404
        content = await http.get(f"{RUNS}/{first['id']}/files/running-config/content")
        download = await http.get(f"{RUNS}/{first['id']}/files/running-config")
        missing = await http.get(f"{RUNS}/{first['id']}/files/running-config.txt")
    # (".." and "%2F" in a URL are normalized by the client before they reach
    # the server; the service-level tests cover capture names that escape.)
    assert [run["id"] for run in everything] == [second["id"], first["id"]]
    assert by_node == everything and other_node == []
    assert by_snippet == everything and other_snippet == []
    assert succeeded == everything and failed == []
    assert bad_status.status_code == 422
    assert content.json()["data"] == {"name": "running-config", "text": EXPECTED_CONFIG, "truncated": False}
    assert download.status_code == 200 and download.text == EXPECTED_CONFIG
    assert "attachment" in download.headers["content-disposition"]
    assert "running-config.txt" in download.headers["content-disposition"]
    assert download.headers["cache-control"] == "private, no-store"
    assert download.headers["x-content-type-options"] == "nosniff"
    assert download.headers["content-type"].startswith("text/plain")
    assert missing.json()["code"] == 404
    assert "enable secret" not in json.dumps(everything)  # output is never inlined into the listing


@pytest.mark.asyncio
async def test_content_view_is_head_capped(harness, monkeypatch):
    record = await finished_run(harness)
    install(monkeypatch, harness)
    override_user(monkeypatch)
    path = harness.service.artifact_path(lab_file=harness.lab_file, lab_id=LAB_ID, run_id=record["id"], name="running-config")
    path.write_text("x" * (cs.CONTENT_HEAD_BYTES + 10))
    async with client() as http:
        content = (await http.get(f"{RUNS}/{record['id']}/files/running-config/content")).json()["data"]
    assert content["truncated"] is True and len(content["text"]) == cs.CONTENT_HEAD_BYTES


@pytest.mark.asyncio
async def test_delete_requires_a_finished_run_and_is_audited(harness, monkeypatch, audit_events):
    record = await finished_run(harness)
    install(monkeypatch, harness)
    override_user(monkeypatch, username="root", role="admin", folder="/")
    run_dir = cs.runs_root(harness.lab_file, LAB_ID) / record["id"]
    async with client() as http:
        # A running run is refused with a reason the UI can act on.
        node = harness.node
        answer = node.answer

        async def hanging(line, send):
            if line == "show running-config":
                await node.release.wait()
                return
            await answer(line, send)

        node.answer = hanging
        override_user(monkeypatch)  # the console belongs to admin; only admin may start on it
        started = (await http.post(f"{NODE}/ios-running-config/runs", json=start_body(harness))).json()["data"]
        assert await until(lambda: "show running-config\r" in "".join(node.received))
        # An administrator may delete history, but never a run that is still going.
        override_user(monkeypatch, username="root", role="admin", folder="/")
        refused = await http.delete(f"{RUNS}/{started['id']}")
        cancel = await http.post(f"{RUNS}/{started['id']}/cancel")
        assert await until(lambda: not harness.service.is_active(started["id"]))
        deleted = await http.delete(f"{RUNS}/{record['id']}")
        gone = await http.delete(f"{RUNS}/{record['id']}")
    assert refused.json()["code"] == 409 and refused.json()["data"] == {"reason": "run_active"}
    assert cancel.json()["message"] == "Cancellation requested."
    assert deleted.json() == {"code": 200, "status": "success", "message": "Snippet run deleted.", "data": {"id": record["id"]}}
    assert gone.json()["code"] == 404
    assert not run_dir.exists()
    cancelled = harness.service.get_run(lab_file=harness.lab_file, lab_id=LAB_ID, run_id=started["id"])
    assert cancelled["status"] == "cancelled"
    events = [event for event in audit_events if event.event in ("snippet.cancel", "snippet.run_delete")]
    assert [(event.event, event.detail["run_id"]) for event in events] == [
        ("snippet.cancel", started["id"]), ("snippet.run_delete", record["id"]),
    ]
    removed = events[1]
    assert removed.detail["run_actor"] == "admin" and removed.detail["snippet_id"] == "ios-running-config"
    assert removed.detail["captures"] == 1 and "plan" not in removed.detail
    assert "enable secret" not in json.dumps(vars(removed), default=str)


@pytest.mark.asyncio
async def test_an_active_run_is_reachable_only_through_its_own_lab(harness, monkeypatch, audit_events):
    """Regression: a run id names a run in one lab. Authorization on a lab the
    caller owns must never carry over to a live run of another lab."""
    node = harness.node
    answer = node.answer

    async def hanging(line, send):
        if line == "show running-config":
            await node.release.wait()
        return await answer(line, send)

    node.answer = hanging
    live = harness.start()  # this run belongs to test-lab.json ("lab B")
    assert await until(lambda: "show running-config\r" in "".join(node.received))
    assert harness.service.is_active(live["id"]) is True

    # "lab A": another lab in the same folder that the caller owns.
    (get_settings().LABS_DIR / "lab-a.json").write_text(json.dumps({"schema": 2, "id": "lab-a", "nodes": {}}))
    monkeypatch.setattr(snippets_router, "get_snippet_runner", lambda: harness.service)
    monkeypatch.setattr(snippets_router, "get_console_recorder", lambda: harness.recorder)
    monkeypatch.setitem(app.dependency_overrides, get_db, lambda: None)

    async def get_lab(self, filename):
        if filename == "lab-a.json":
            return SimpleNamespace(owner="caller", id="lab-a")
        return SimpleNamespace(owner="someone-else", id=LAB_ID)

    monkeypatch.setattr("app.routers.snippets.LabService.get_lab_by_filename", get_lab)
    wrong_lab = "/api/labs/lab-a.json/snippets/runs"
    own_lab = f"{RUNS}/{live['id']}"
    override_user(monkeypatch, username="caller", role="user", folder="/")
    async with client() as http:
        asked = {
            "get": await http.get(f"{wrong_lab}/{live['id']}"),
            "content": await http.get(f"{wrong_lab}/{live['id']}/files/running-config/content"),
            "download": await http.get(f"{wrong_lab}/{live['id']}/files/running-config"),
            "cancel": await http.post(f"{wrong_lab}/{live['id']}/cancel"),
            "delete": await http.delete(f"{wrong_lab}/{live['id']}"),
        }
        # Lab B is private and belongs to another account.
        assert (await http.get(own_lab)).status_code == 403
        assert (await http.post(f"{own_lab}/cancel")).status_code == 403
        # Lab A simply has no runs; the live run of lab B is not among them.
        assert (await http.get(wrong_lab)).json()["data"] == []
    for name, response in asked.items():
        assert response.json()["code"] == 404, (name, response.text)
    # An administrator may read every lab, but the id still names a run of
    # lab B only — in lab A there is nothing with that id, nothing to cancel.
    override_user(monkeypatch, username="root", role="admin", folder="/")
    async with client() as http:
        admin_get = await http.get(f"{wrong_lab}/{live['id']}")
        admin_cancel = await http.post(f"{wrong_lab}/{live['id']}/cancel")
        admin_own = await http.get(own_lab)
    assert admin_get.json()["code"] == 404 and admin_cancel.json()["code"] == 404
    assert admin_own.json()["data"]["id"] == live["id"] and admin_own.json()["data"]["status"] == "running"

    run = harness.service._runs[live["id"]]
    assert run.cancel_requested is False and harness.service.is_active(live["id"]) is True
    assert not [event for event in audit_events if event.event == "snippet.cancel"]
    # The run finishes on its own terms once the device answers.
    node.release.set()
    await asyncio.wait_for(asyncio.shield(run.task), timeout=10)
    final = harness.service.get_run(lab_file=harness.lab_file, lab_id=LAB_ID, run_id=live["id"])
    assert final["status"] == "succeeded" and final["artifacts"]
    monkeypatch.setattr(harness, "stop", lambda: asyncio.sleep(0))
    harness.node.answer = answer


@pytest.mark.asyncio
async def test_html5_entitlement_gates_discovery_preview_and_start(harness, monkeypatch):
    """Snippets drive the built-in console, so they need HTML5 console access."""
    install(monkeypatch, harness, owner="nohtml")
    override_user(monkeypatch, username="nohtml", role="user", html5=False)
    before = len(harness.node.received)
    async with client() as http:
        denied = await http.get(f"{NODE}?console=primary&attachment={NONCE}")
        preview = await http.post(f"{NODE}/ios-running-config/preview", json={"revision": "0" * 16})
        started = await http.post(f"{NODE}/ios-running-config/runs", json=start_body(harness))
        # Reading history needs lab access only; it never touches a console.
        history = await http.get(RUNS)
    for response in (denied, preview, started):
        # Refusals use the API's envelope: the status code rides in `code`.
        assert response.json() == {
            "code": 403, "status": "fail", "message": "HTML5 console access is disabled for this user.", "data": None,
        }, response.text
    assert history.status_code == 200 and history.json()["data"] == []
    assert len(harness.node.received) == before and harness.service._runs == {}
    # With the entitlement restored the same caller gets the usual answers.
    override_user(monkeypatch, username="nohtml", role="user")
    async with client() as http:
        allowed = await http.get(f"{NODE}?console=primary&attachment={NONCE}")
    assert allowed.json()["code"] == 200 and [item["id"] for item in allowed.json()["data"]["snippets"]]


@pytest.mark.asyncio
async def test_downloads_serve_only_manifest_entries(harness, monkeypatch):
    record = await finished_run(harness)
    install(monkeypatch, harness)
    override_user(monkeypatch)
    run_dir = cs.runs_root(harness.lab_file, LAB_ID) / record["id"]
    (run_dir / "uncommitted.txt").write_text("never committed")
    async with client() as http:
        stray = await http.get(f"{RUNS}/{record['id']}/files/uncommitted")
        stray_content = await http.get(f"{RUNS}/{record['id']}/files/uncommitted/content")
        published = await http.get(f"{RUNS}/{record['id']}/files/running-config")
    assert stray.json()["code"] == 404 and stray_content.json()["code"] == 404
    assert published.status_code == 200 and published.text == EXPECTED_CONFIG


@pytest.mark.asyncio
async def test_an_interrupted_run_reports_its_unconfirmed_dispatches_as_unknown(harness, monkeypatch):
    record = await finished_run(harness)
    install(monkeypatch, harness)
    override_user(monkeypatch)
    meta = cs.runs_root(harness.lab_file, LAB_ID) / record["id"] / "run.meta"
    meta.write_text(json.dumps({
        **json.loads(meta.read_text()), "status": "running", "reason": None, "finished_at": None, "current_step": 3,
        "sent": [{"index": 1, "status": "done"}, {"index": 2, "status": "pending"}],
        "restore": [{"index": 0, "command": "terminal length 24", "label": "terminal length", "status": "pending"}],
    }))
    async with client() as http:
        after_restart = (await http.get(f"{RUNS}/{record['id']}")).json()["data"]
    assert after_restart["status"] == "interrupted" and after_restart["reason"] == "backend_restarted"
    assert [entry["status"] for entry in after_restart["sent"]] == ["done", "unknown"]
    assert [entry["status"] for entry in after_restart["restore"]] == ["unknown"]


# ---------------------------------------------------------------------------
# Wiring: HTML5 launch nonce, console relay, retention, shutdown
# ---------------------------------------------------------------------------


@pytest.fixture()
def html5_lab(tmp_path, monkeypatch):
    settings = SimpleNamespace(
        LABS_DIR=tmp_path / "labs", IMAGES_DIR=tmp_path / "images", TMP_DIR=tmp_path / "tmp",
        TEMPLATES_DIR=tmp_path / "templates",
        RECORDINGS_ENABLED=True, CONSOLE_SNIPPETS_ENABLED=True,
        GUACAMOLE_DATABASE_URL="", GUACAMOLE_DATA_SOURCE="postgresql",
        GUACAMOLE_INTERNAL_URL="http://127.0.0.1:8081/html5/",
        GUACAMOLE_JSON_SECRET_KEY="4c0b569e4c96df157eee1b65dd0e4d41",
        GUACAMOLE_PUBLIC_PATH="/html5/", GUACAMOLE_TARGET_HOST="host.docker.internal",
        GUACAMOLE_JSON_EXPIRE_SECONDS=300, GUACAMOLE_TERMINAL_FONT_NAME="Roboto Mono",
        GUACAMOLE_TERMINAL_FONT_SIZE=10,
    )
    for path in (settings.LABS_DIR, settings.IMAGES_DIR, settings.TMP_DIR, settings.TEMPLATES_DIR):
        path.mkdir(parents=True, exist_ok=True)
    for module in ("app.services.lab_service", "app.services.node_runtime_service", "app.services.html5_service",
                   "app.routers.labs"):
        monkeypatch.setattr(f"{module}.get_settings", lambda: settings)
    lab_data = {"schema": 2, "id": "lab-429", "nodes": {
        "1": {"id": 1, "name": "router-1", "type": "qemu", "template": "csr", "console": "telnet"},
    }}
    (settings.LABS_DIR / "sample.json").write_text(json.dumps(lab_data))
    monkeypatch.setattr(labs, "NodeRuntimeService", lambda: SimpleNamespace(
        console_info=lambda data, node_id, host="127.0.0.1", mode="primary": {
            "name": "router-1", "console": "telnet", "host": "127.0.0.1", "port": 23000, "mode": mode,
        },
        console_login=lambda *_args: ({}, {}),
    ))

    async def console_url(*_args, **_kwargs):
        return "/html5/#/client/test-client?token=test-token"

    monkeypatch.setattr("app.services.html5_service.Html5SessionService.create_console_url", console_url)
    launched = []
    fake_recorder = SimpleNamespace(start_session=FakeAsync(launched))
    monkeypatch.setattr(labs, "get_console_recorder", lambda: fake_recorder)
    return settings, launched


class FakeAsync:
    def __init__(self, calls):
        self.calls = calls

    async def __call__(self, **kwargs):
        self.calls.append(kwargs)
        return None


@pytest.mark.asyncio
async def test_html5_launch_passes_the_attachment_nonce_to_the_relay(html5_lab, audit_events):
    settings, launched = html5_lab
    response = await labs.node_html5(
        "sample.json", 1, attachment=NONCE, current_user=SimpleNamespace(username="admin", html5=True, pod=0),
    )
    assert response.status_code == 307
    assert launched == [{
        "lab_id": "lab-429", "lab_file": settings.LABS_DIR / "sample.json", "lab_name": "sample.json",
        "node_id": 1, "node_name": "router-1", "target_host": "127.0.0.1", "target_port": 23000,
        "username": "admin", "mode": "primary", "attachment": NONCE,
    }]
    launched.clear()
    # Older clients omit the nonce and keep working.
    response = await labs.node_html5("sample.json", 1, current_user=SimpleNamespace(username="admin", html5=True, pod=0))
    assert response.status_code == 307 and launched[0]["attachment"] is None
    launched.clear()
    # A malformed nonce is refused before any relay exists.
    response = await labs.node_html5(
        "sample.json", 1, attachment="NOT-A-NONCE", current_user=SimpleNamespace(username="admin", html5=True, pod=0),
    )
    assert response["code"] == 400 and "32 lower-case hexadecimal" in response["message"]
    response = await labs.node_html5(
        "sample.json", 1, attachment="A" * 32, current_user=SimpleNamespace(username="admin", html5=True, pod=0),
    )
    assert response["code"] == 400
    assert launched == []


@pytest.mark.asyncio
async def test_with_recording_off_every_telnet_console_is_still_relayed_for_snippets(html5_lab):
    settings, launched = html5_lab
    settings.RECORDINGS_ENABLED = False  # recording off, snippets on
    # Snippets can be used on any supported text console.
    response = await labs.node_html5("sample.json", 1, current_user=SimpleNamespace(username="admin", html5=True, pod=0))
    assert response.status_code == 307 and len(launched) == 1

    launched.clear()
    settings.CONSOLE_SNIPPETS_ENABLED = False  # both features off
    response = await labs.node_html5("sample.json", 1, current_user=SimpleNamespace(username="admin", html5=True, pod=0))
    assert response.status_code == 307 and launched == []


@pytest.mark.asyncio
async def test_retention_expires_old_finished_runs_like_recordings(harness, monkeypatch):
    old = await finished_run(harness)
    recent = await finished_run(harness)
    node = harness.node
    answer = node.answer

    async def hanging(line, send):
        if line == "show running-config":
            await node.release.wait()
            return
        await answer(line, send)

    node.answer = hanging
    await settle(harness)
    live = harness.start()
    assert await until(lambda: "show running-config\r" in "".join(node.received))
    install(monkeypatch, harness)
    root = cs.runs_root(harness.lab_file, LAB_ID)
    old_meta = root / old["id"] / "run.meta"
    old_mode = old_meta.stat().st_mode
    os.utime(old_meta, (1, 1))
    os.utime(root / old["id"] / "running-config.txt", (1, 1))
    os.utime(root / live["id"] / "run.meta", (1, 1))
    settings = Settings(RECORDINGS_RETENTION_DAYS=1)
    recorder = ConsoleRecordingService()

    assert await expire_recordings(settings, recorder, harness.service) == 1
    assert not (root / old["id"]).exists()
    assert (root / recent["id"]).exists() and (root / live["id"]).exists()
    # Nothing else to expire; the active run is never touched.
    assert await expire_recordings(settings, recorder, harness.service) == 0
    assert (root / live["id"]).exists()
    harness.service.cancel(lab_file=harness.lab_file, lab_id=LAB_ID, run_id=live["id"])
    assert await until(lambda: not harness.service.is_active(live["id"]))
    os.utime(root / live["id"] / "run.meta")
    assert await expire_recordings(settings, recorder, harness.service) == 0
    os.utime(root / live["id"] / "run.meta", (1, 1))
    assert await expire_recordings(settings, recorder, harness.service) == 1
    # Retention off (the default) keeps everything.
    assert await expire_recordings(Settings(), recorder, harness.service) == 0
    assert (root / recent["id"]).exists()
    assert old_mode & 0o777 == 0o600


@pytest.mark.asyncio
async def test_a_stale_running_record_is_not_expired_before_it_is_reconciled(harness):
    record = await finished_run(harness)
    root = cs.runs_root(harness.lab_file, LAB_ID)
    meta = root / record["id"] / "run.meta"
    stored = json.loads(meta.read_text())
    meta.write_text(json.dumps({**stored, "status": "running"}))
    os.utime(meta, (1, 1))
    # The live service still holds no active run, so a sweep first reconciles
    # the orphan (on listing) and only then could expire it.
    assert await expire_recordings(Settings(RECORDINGS_RETENTION_DAYS=1), ConsoleRecordingService(), harness.service) == 0
    assert (root / record["id"]).exists()
    assert harness.service.list_runs(lab_file=harness.lab_file, lab_id=LAB_ID)[0]["status"] == "interrupted"
    assert await expire_recordings(Settings(RECORDINGS_RETENTION_DAYS=1), ConsoleRecordingService(), harness.service) == 0
    os.utime(meta, (1, 1))  # reconciled records are new; only their age expires them later
    assert await expire_recordings(Settings(RECORDINGS_RETENTION_DAYS=1), ConsoleRecordingService(), harness.service) == 1
    assert not (root / record["id"]).exists()


@pytest.mark.asyncio
async def test_shutdown_and_startup_sweep(harness, monkeypatch):
    from app import main
    from app.services import console_snippets

    node = harness.node
    answer = node.answer

    async def hanging(line, send):
        if line == "show running-config":
            await node.release.wait()
            return
        await answer(line, send)

    node.answer = hanging
    await settle(harness)
    live = harness.start()
    assert await until(lambda: "show running-config\r" in "".join(node.received))
    # Shutdown asks every running snippet to stop. The process-wide node
    # catalog service is stubbed so closing it here cannot affect later tests.
    monkeypatch.setattr(labs, "node_catalog_service", SimpleNamespace(close=FakeAsync([])))
    monkeypatch.setattr(main, "engine", SimpleNamespace(dispose=FakeAsync([])))
    monkeypatch.setattr("app.services.console_snippets.get_snippet_runner", lambda: harness.service)
    monkeypatch.setattr("app.services.console_recording.get_console_recorder", lambda: harness.recorder)
    await main.shutdown()
    assert await until(lambda: not harness.service.is_active(live["id"]))
    final = harness.service.get_run(lab_file=harness.lab_file, lab_id=LAB_ID, run_id=live["id"])
    assert final["status"] == "cancelled"
    assert harness.session._closed
    monkeypatch.setattr(harness, "stop", lambda: asyncio.sleep(0))
    assert console_snippets.get_snippet_runner() is not None  # the singleton accessor exists
    # The next backend start finds nothing left running.
    stale = cs.runs_root(harness.lab_file, LAB_ID) / live["id"] / "run.meta"
    stale.write_text(json.dumps({**json.loads(stale.read_text()), "status": "running"}))
    monkeypatch.setattr(main, "settings", SimpleNamespace(LABS_DIR=get_settings().LABS_DIR))
    swept = cs.SnippetRunService(harness.service.definitions())
    monkeypatch.setattr(console_snippets, "get_snippet_runner", lambda: swept)
    assert swept.reconcile_interrupted(get_settings().LABS_DIR) == 1
