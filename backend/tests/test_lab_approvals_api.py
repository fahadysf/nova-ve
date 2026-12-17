"""#438: human-approved node wipe for token clients.

A token requests a draft bound to itself, the account's signed-in session
approves or denies it after reading the exact effects, and the token applies
it once by its opaque id. Everything that can go wrong around that binding is
refused before anything is destroyed.
"""

import asyncio
import functools
import json
import time
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.routing import APIRoute
from httpx import ASGITransport, AsyncClient

from app.database import get_db
from app.dependencies import get_current_user
from app.main import app as main_app
from app.routers import lab_approvals, lab_operations, labs
from app.services.lab_lock import LabLockTimeout, lab_lock, lab_lock_async
from tests.conftest import _unregistered_lab_db
from tests.test_lab_operations_api import _Registry, _admin, _member, _node, _write_lab

pytestmark = pytest.mark.asyncio

LAB = "team/exercise.json"
BASE = f"/api/labs/{LAB}"
DRAFT = f"{BASE}/nodes/wipe/approvals"
APPLY = f"{BASE}/nodes/wipe"
MINE = "/api/labs/_/wipe-approvals"
CI, LAPTOP = "nova_ci9f3a", "nova_laptop7b21"
PRINCIPALS = {
    CI: SimpleNamespace(user=_admin(), credential_id=CI, name="CI", scopes=frozenset({"nodes:run"}), lab_prefix=None),
    LAPTOP: SimpleNamespace(user=_admin(), credential_id=LAPTOP, name="Laptop", scopes=frozenset({"nodes:run"}), lab_prefix=None),
}


class _TokenHeader:
    """Test stand-in for the auth dependency's ``request.state.api_token``."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] == "http":
            prefix = dict(scope.get("headers") or {}).get(b"x-test-credential")
            principal = PRINCIPALS.get(prefix.decode()) if prefix else None
            if principal is not None:
                scope.setdefault("state", {})["api_token"] = principal
        await self.app(scope, receive, send)


@pytest.fixture
def env(tmp_path, monkeypatch):
    labs_dir = tmp_path / "labs"
    for directory in (labs_dir, tmp_path / "images", tmp_path / "tmp", tmp_path / "templates"):
        directory.mkdir()
    settings = SimpleNamespace(
        LABS_DIR=labs_dir, IMAGES_DIR=tmp_path / "images", TMP_DIR=tmp_path / "tmp",
        TEMPLATES_DIR=tmp_path / "templates", USER_TEMPLATES_DIR=None,
    )
    for target in ("app.services.lab_service.get_settings", "app.services.node_runtime_service.get_settings",
                   "app.services.template_service.get_settings", "app.routers.labs.get_settings"):
        monkeypatch.setattr(target, lambda: settings)
    _write_lab(labs_dir, LAB, "ops-lab", {1: _node(1), 2: _node(2), 3: _node(3)})
    _write_lab(labs_dir, "noid.json", "", {1: _node(1)})

    registry = _Registry()
    monkeypatch.setattr(lab_operations, "NodeRuntimeService", lambda: registry)
    sandbox = SimpleNamespace(labs_dir=labs_dir, registry=registry, wipes=[], failures={}, outcomes={}, hooks=[])

    async def wipe_node(lab_path, node_id, *, current_user, db):
        sandbox.wipes.append((lab_path, node_id, current_user.username))
        for hook in sandbox.hooks:
            hook()
        if node_id in sandbox.outcomes:
            raise sandbox.outcomes[node_id]
        if node_id in sandbox.failures:
            return {"code": 400, "status": "fail", "message": sandbox.failures[node_id]}
        sandbox.registry.running.discard(("ops-lab", node_id))
        return {"code": 200, "status": "success", "message": "Node cleared (80053)."}

    monkeypatch.setattr(labs, "wipe_node", wipe_node)
    lab_approvals.store.clear()
    yield sandbox
    lab_approvals.store.clear()


@pytest.fixture
def app(env, monkeypatch):
    """A private app over the real labs router, with token principals from a header."""
    test_app = FastAPI()
    test_app.add_middleware(_TokenHeader)
    test_app.include_router(labs.router)
    for key, handler in main_app.exception_handlers.items():
        test_app.add_exception_handler(key, handler)
    test_app.dependency_overrides[get_db] = lambda: _unregistered_lab_db()
    test_app.dependency_overrides[get_current_user] = _admin
    return test_app


def _client(app, credential: str | None = None, as_user=None) -> AsyncClient:
    app.dependency_overrides[get_current_user] = as_user or _admin
    headers = {"X-Test-Credential": credential} if credential else {}
    return AsyncClient(transport=ASGITransport(app=app), base_url="http://t", headers=headers)


async def _draft(client, node_ids=(1, 2), lab: str = LAB) -> dict:
    response = await client.post(f"/api/labs/{lab}/nodes/wipe/approvals", json={"node_ids": list(node_ids)})
    assert response.status_code == 201, response.text
    return response.json()["data"]


async def _decide(app, approval: dict, approve: bool = True) -> None:
    async with _client(app) as session:
        response = await session.post(f"{MINE}/{approval['id']}/decision", json={"approve": approve})
    assert response.status_code == 200, response.text


async def _approve(app, approval: dict) -> None:
    await _decide(app, approval, True)


def _lab_file(env) -> str:
    return str(env.labs_dir / LAB)


# -- registration --------------------------------------------------------------


def test_approval_routes_sit_ahead_of_the_labs_catch_all():
    routes = [route for route in labs.router.routes if isinstance(route, APIRoute)]
    paths = [route.path for route in routes]
    catch_all = paths.index("/api/labs/{lab_path:path}")
    draft = "/api/labs/{lab_path:path}/nodes/wipe/approvals"
    apply = "/api/labs/{lab_path:path}/nodes/wipe"
    for path in (draft, f"{draft}/{{approval_id}}", apply, MINE, f"{MINE}/{{approval_id}}/decision"):
        assert paths.index(path) < catch_all
    gets = [route.path for route in routes if "GET" in route.methods]
    assert gets[-1] == "/api/labs/{lab_path:path}"


# -- the token asks ------------------------------------------------------------


async def test_token_requests_a_draft_bound_to_itself_and_the_lab(app, env, audit_events):
    async with _client(app, CI) as token:
        approval = await _draft(token, (3, 1))

    assert approval["state"] == "pending"
    assert (approval["actor"], approval["credential_id"], approval["credential_name"]) == ("alice", CI, "CI")
    assert (approval["lab"], approval["lab_id"], approval["lab_name"], approval["revision"]) == (
        f"/{LAB}", "ops-lab", "Exercise", 7,
    )
    assert [(node["node_id"], node["name"], node["type"], node["observed"]) for node in approval["nodes"]] == [
        (1, "R1", "qemu", "stopped"), (3, "R3", "qemu", "stopped"),
    ]
    assert approval["effects"] == lab_approvals.WIPE_EFFECTS and len(approval["effects"]) >= 3
    assert len(approval["id"]) >= 24 and approval["decision"] is None and approval["outcome"] is None
    assert approval["expires_at"] > approval["created_at"]
    assert env.wipes == []  # asking is not wiping
    (event,) = audit_events
    assert (event.event, event.actor, event.target_id) == ("approval.requested", "alice", f"/{LAB}")
    assert event.detail["credential_id"] == CI and event.detail["approval_id"] == approval["id"]
    assert event.detail["nodes"] == [{"id": 1, "name": "R1"}, {"id": 3, "name": "R3"}]


async def test_only_a_token_can_request_a_draft(app, env, audit_events):
    async with _client(app) as session:
        response = await session.post(DRAFT, json={"node_ids": [1]})

    assert response.status_code == 403
    assert response.json()["reason"] == "credential_required"
    assert audit_events == []


@pytest.mark.parametrize(("body", "reason"), [
    ({"node_ids": [9]}, "unknown_nodes"), ({"node_ids": []}, None), ({"node_ids": [1, 1]}, None),
    ({"node_ids": [1], "all": True}, None),
])
async def test_a_draft_for_nodes_not_in_the_lab_is_refused(app, env, body, reason):
    async with _client(app, CI) as token:
        response = await token.post(DRAFT, json=body)

    assert response.status_code == 422
    assert (response.json().get("reason")) == reason
    assert lab_approvals.store.for_actor("alice") == []


async def test_a_lab_without_an_id_cannot_be_bound(app, env):
    async with _client(app, CI) as token:
        response = await token.post("/api/labs/noid.json/nodes/wipe/approvals", json={"node_ids": [1]})

    assert response.status_code == 422
    assert response.json()["reason"] == "lab_unidentified"


async def test_a_scoped_user_cannot_request_a_wipe_in_a_foreign_lab(app, env):
    PRINCIPALS[CI] = SimpleNamespace(user=_member("/team"), credential_id=CI, name="CI")
    try:
        async with _client(app, CI) as token:
            response = await token.post("/api/labs/other/lab.json/nodes/wipe/approvals", json={"node_ids": [1]})
    finally:
        PRINCIPALS[CI] = SimpleNamespace(user=_admin(), credential_id=CI, name="CI")

    assert response.status_code == 403
    assert response.json() == {"code": 403, "status": "fail", "message": "Access denied."}


# -- the person decides --------------------------------------------------------


async def test_only_a_signed_in_session_can_list_or_decide(app, env):
    async with _client(app, CI) as token:
        approval = await _draft(token)
        listed = await token.get(MINE)
        decided = await token.post(f"{MINE}/{approval['id']}/decision", json={"approve": True})

    assert (listed.status_code, listed.json()["reason"]) == (403, "session_required")
    assert (decided.status_code, decided.json()["reason"]) == (403, "session_required")
    assert lab_approvals.store.get(approval["id"]).approval.state == "pending"


async def test_the_list_shows_only_the_signed_in_accounts_approvals(app, env):
    async with _client(app, CI) as token:
        mine = await _draft(token)
    other_admin = _admin()
    other_admin.username = "bob"
    other = SimpleNamespace(user=other_admin, credential_id="nova_b", name="B", scopes=frozenset())
    PRINCIPALS["nova_b"] = other
    try:
        async with _client(app, "nova_b") as token:
            theirs = await _draft(token)
        async with _client(app) as session:
            listed = await session.get(MINE)
    finally:
        del PRINCIPALS["nova_b"]

    ids = [approval["id"] for approval in listed.json()["data"]["approvals"]]
    assert ids == [mine["id"]]
    assert theirs["id"] not in ids


async def test_approve_and_deny_are_recorded_once(app, env, audit_events):
    async with _client(app, CI) as token:
        first, second = await _draft(token, (1,)), await _draft(token, (2,))
    async with _client(app) as session:
        approved = await session.post(f"{MINE}/{first['id']}/decision", json={"approve": True})
        denied = await session.post(f"{MINE}/{second['id']}/decision", json={"approve": False, "note": "wrong node"})
        again = await session.post(f"{MINE}/{first['id']}/decision", json={"approve": False})

    assert approved.json()["data"]["state"] == "approved"
    decision = approved.json()["data"]["decision"]
    assert (decision["approve"], decision["by"], decision["note"]) == (True, "alice", "")
    assert denied.json()["data"]["state"] == "denied"
    assert denied.json()["data"]["decision"]["note"] == "wrong node"
    assert (again.status_code, again.json()["reason"]) == (409, "approval_not_pending")
    assert [(event.event, event.actor) for event in audit_events[2:]] == [
        ("approval.approved", "alice"), ("approval.denied", "alice"),
    ]
    assert audit_events[2].detail["approval_id"] == first["id"]
    assert env.wipes == []


async def test_another_account_cannot_decide_someone_elses_request(app, env):
    async with _client(app, CI) as token:
        approval = await _draft(token)
    async with _client(app, as_user=lambda: _member("/team")) as bob:
        response = await bob.post(f"{MINE}/{approval['id']}/decision", json={"approve": True})

    assert (response.status_code, response.json()["reason"]) == (404, "approval_unknown")
    assert lab_approvals.store.get(approval["id"]).approval.state == "pending"


async def test_approving_a_request_the_lab_has_moved_past_mark_it_stale(app, env):
    async with _client(app, CI) as token:
        approval = await _draft(token)
    saved = json.loads(open(_lab_file(env)).read())
    saved["meta"]["revision"] = 8
    open(_lab_file(env), "w").write(json.dumps(saved))

    async with _client(app) as session:
        response = await session.post(f"{MINE}/{approval['id']}/decision", json={"approve": True})

    assert response.status_code == 409
    body = response.json()
    assert (body["reason"], body["data"]) == ("approval_stale", {"reason": "revision", "current_revision": 8})
    assert lab_approvals.store.get(approval["id"]).approval.state == "stale"
    assert env.wipes == []


# -- the token applies ---------------------------------------------------------


@pytest.mark.parametrize("body", [None, {}, {"node_ids": [1, 2]}, {"approval_id": 5}, {"approval_id": "x", "node_ids": [1]}])
async def test_apply_without_exactly_an_approval_id_is_refused(app, env, body):
    async with _client(app, CI) as token:
        response = await token.post(APPLY, json=body)

    assert response.status_code == 403
    assert response.json()["reason"] == "approval_required"
    assert env.wipes == []


async def test_a_session_cannot_apply_an_approval(app, env):
    async with _client(app, CI) as token:
        approval = await _draft(token)
    await _approve(app, approval)
    async with _client(app) as session:
        response = await session.post(APPLY, json={"approval_id": approval["id"]})

    assert (response.status_code, response.json()["reason"]) == (403, "credential_required")
    assert env.wipes == []


async def test_apply_is_refused_while_pending_or_denied(app, env):
    async with _client(app, CI) as token:
        pending = await _draft(token, (1,))
        denied = await _draft(token, (2,))
    await _decide(app, denied, approve=False)
    async with _client(app, CI) as token:
        first = await token.post(APPLY, json={"approval_id": pending["id"]})
        second = await token.post(APPLY, json={"approval_id": denied["id"]})

    assert (first.status_code, first.json()["reason"]) == (409, "approval_pending")
    assert (second.status_code, second.json()["reason"]) == (409, "approval_denied")
    assert env.wipes == []


async def test_the_approval_belongs_to_one_credential_and_one_lab(app, env):
    async with _client(app, CI) as token:
        approval = await _draft(token)
    await _approve(app, approval)
    async with _client(app, LAPTOP) as other_token:
        stolen = await other_token.post(APPLY, json={"approval_id": approval["id"]})
        listed = await other_token.get(f"{DRAFT}/{approval['id']}")
    async with _client(app, CI) as token:
        elsewhere = await token.post("/api/labs/noid.json/nodes/wipe", json={"approval_id": approval["id"]})

    assert (stolen.status_code, stolen.json()["reason"]) == (404, "approval_unknown")
    assert (listed.status_code, listed.json()["reason"]) == (404, "approval_unknown")
    assert (elsewhere.status_code, elsewhere.json()["reason"]) == (409, "approval_lab_mismatch")
    assert lab_approvals.store.get(approval["id"]).approval.state == "approved"
    assert env.wipes == []


async def test_purge_approval_uses_purge_effects_and_passes_purge_flag(app, env, monkeypatch):
    from app.routers.lab_approvals import PURGE_EFFECTS, WIPE_EFFECTS

    seen: list[bool] = []

    async def recording_wipe(lab_path, node_id, *, current_user, db, purge=False):
        seen.append(purge)
        return {
            "code": 200,
            "status": "success",
            "message": "Node cleared (80053).",
            "data": {
                "retained": [],
                "purged": [{"kind": "iol-snapshot", "name": "iol-snapshot.tar", "bytes": 12}],
            },
        }

    monkeypatch.setattr(labs, "wipe_node", recording_wipe)
    async with _client(app, CI) as token:
        normal = await _draft(token, (1,))
        drafted = await token.post(DRAFT, json={"node_ids": [1], "purge": True})
        assert drafted.status_code == 201, drafted.text
        approval = drafted.json()["data"]

    assert normal["purge"] is False
    assert "Keeps platform-held configuration backups (IOL snapshots and disk configuration archives)." in normal["effects"]
    assert approval["purge"] is True
    assert approval["effects"] == PURGE_EFFECTS
    assert approval["effects"] != WIPE_EFFECTS

    await _approve(app, approval)
    async with _client(app, CI) as token:
        applied = await token.post(APPLY, json={"approval_id": approval["id"]})

    assert applied.status_code == 200, applied.text
    assert seen == [True]
    result = applied.json()["data"]["results"][0]
    assert result["purged_configs"] == [{"kind": "iol-snapshot", "name": "iol-snapshot.tar", "bytes": 12}]


async def test_an_approved_wipe_runs_once_for_exactly_its_nodes(app, env, audit_events):
    env.registry.running.add(("ops-lab", 2))
    async with _client(app, CI) as token:
        approval = await _draft(token, (3, 1, 2))
    await _approve(app, approval)
    audit_events.clear()

    async with _client(app, CI) as token:
        applied = await token.post(APPLY, json={"approval_id": approval["id"]})
        replayed = await token.post(APPLY, json={"approval_id": approval["id"]})
        fetched = await token.get(f"{DRAFT}/{approval['id']}")

    assert applied.status_code == 200, applied.text
    body = applied.json()
    assert (body["status"], body["approval_id"], body["replayed"]) == ("success", approval["id"], False)
    assert body["message"] == "3 nodes wiped."
    data = body["data"]
    assert (data["operation"], data["scope"], data["outcome"], data["lab"], data["revision"]) == (
        "wipe", "selected", "success", f"/{LAB}", 7,
    )
    assert [(item["node_id"], item["outcome"], item["before"], item["state"]) for item in data["results"]] == [
        (1, "applied", "stopped", "stopped"), (2, "applied", "running", "stopped"), (3, "applied", "stopped", "stopped"),
    ]
    assert env.wipes == [(LAB, 1, "alice"), (LAB, 2, "alice"), (LAB, 3, "alice")]
    # A repeated apply replays the recorded outcome; nothing runs a second time.
    assert replayed.status_code == 200
    assert {**replayed.json(), "replayed": False} == body
    assert fetched.json()["data"]["state"] == "applied"
    assert fetched.json()["data"]["outcome"] == data
    assert env.wipes.__len__() == 3
    (event,) = audit_events
    assert (event.event, event.actor) == ("approval.applied", "alice")
    assert event.detail["credential_id"] == CI and event.detail["approved_by"] == "alice"
    assert event.detail["nodes"] == [
        {"id": node_id, "outcome": "applied", "code": None} for node_id in (1, 2, 3)
    ]
    assert event.detail["summary"] == {"targets": 3, "applied": 3, "unchanged": 0, "failed": 0}


async def test_partial_failure_is_reported_and_replayed(app, env, audit_events):
    env.failures[2] = "Host rack-b is unreachable; the node's state is unknown."
    async with _client(app, CI) as token:
        approval = await _draft(token)
    await _approve(app, approval)
    audit_events.clear()
    async with _client(app, CI) as token:
        applied = await token.post(APPLY, json={"approval_id": approval["id"]})
        replayed = await token.post(APPLY, json={"approval_id": approval["id"]})

    assert (applied.status_code, applied.json()["status"]) == (200, "partial")
    assert applied.json()["message"] == "1 of 2 nodes wiped; 1 failed."
    results = {item["node_id"]: item for item in applied.json()["data"]["results"]}
    assert (results[1]["outcome"], results[2]["outcome"], results[2]["code"]) == ("applied", "failed", "runtime_error")
    assert {**replayed.json(), "replayed": False} == applied.json()
    (event,) = audit_events
    assert event.detail["summary"]["failed"] == 1 and event.detail["nodes"][1]["outcome"] == "failed"


async def test_a_wipe_every_node_refuses_is_consumed_and_replayed_with_its_status(app, env):
    env.failures.update({1: "bridge missing", 2: "bridge missing"})
    async with _client(app, CI) as token:
        approval = await _draft(token)
    await _approve(app, approval)
    async with _client(app, CI) as token:
        applied = await token.post(APPLY, json={"approval_id": approval["id"]})
        replayed = await token.post(APPLY, json={"approval_id": approval["id"]})

    assert (applied.status_code, applied.json()["status"], applied.json()["reason"]) == (400, "fail", "runtime_error")
    assert applied.json()["approval_id"] == approval["id"]
    assert (replayed.status_code, replayed.json()["replayed"]) == (400, True)
    assert lab_approvals.store.get(approval["id"]).approval.state == "applied"


async def test_an_edit_after_approval_makes_the_wipe_stale_before_anything_runs(app, env, audit_events):
    async with _client(app, CI) as token:
        approval = await _draft(token)
    await _approve(app, approval)
    saved = json.loads(open(_lab_file(env)).read())
    saved["meta"]["revision"] = 9
    open(_lab_file(env), "w").write(json.dumps(saved))
    audit_events.clear()

    async with _client(app, CI) as token:
        applied = await token.post(APPLY, json={"approval_id": approval["id"]})
        again = await token.post(APPLY, json={"approval_id": approval["id"]})

    assert applied.status_code == 409
    assert (applied.json()["reason"], applied.json()["data"]) == ("approval_stale", {"reason": "revision", "current_revision": 9})
    assert (again.status_code, again.json()["reason"]) == (409, "approval_stale")
    assert lab_approvals.store.get(approval["id"]).approval.stale_reason == "revision"
    assert env.wipes == []
    (event,) = audit_events
    assert event.event == "approval.stale" and event.detail["reason"] == "revision"


@pytest.mark.parametrize(("mutate", "reason"), [
    (lambda saved: saved["nodes"].pop("2"), "node_missing"),
    (lambda saved: saved["nodes"]["2"].update(name="R2 renamed"), "node_changed"),
    (lambda saved: saved["nodes"]["2"].update(uuid="11111111-1111-1111-1111-111111111111"), "node_changed"),
    (lambda saved: saved.update(id="another-lab"), "lab_identity"),
])
async def test_a_replaced_or_missing_node_is_not_wiped_even_without_a_revision_bump(app, env, mutate, reason):
    async with _client(app, CI) as token:
        approval = await _draft(token)
    await _approve(app, approval)
    saved = json.loads(open(_lab_file(env)).read())
    mutate(saved)
    open(_lab_file(env), "w").write(json.dumps(saved))

    async with _client(app, CI) as token:
        response = await token.post(APPLY, json={"approval_id": approval["id"]})

    assert (response.status_code, response.json()["reason"]) == (409, "approval_stale")
    assert response.json()["data"]["reason"] == reason
    assert env.wipes == []


async def test_an_expired_approval_cannot_be_applied_or_decided(app, env):
    async with _client(app, CI) as token:
        approval = await _draft(token)
    lab_approvals.store.get(approval["id"]).expires_at = time.time() - 1

    async with _client(app, CI) as token:
        applied = await token.post(APPLY, json={"approval_id": approval["id"]})
    async with _client(app) as session:
        decision = await session.post(f"{MINE}/{approval['id']}/decision", json={"approve": True})

    assert (applied.status_code, applied.json()["reason"]) == (409, "approval_expired")
    assert (decision.status_code, decision.json()["reason"]) == (409, "approval_not_pending")


async def test_a_concurrent_apply_is_told_the_wipe_is_in_progress(app, env, monkeypatch):
    async with _client(app, CI) as token:
        approval = await _draft(token)
    await _approve(app, approval)
    started, release = asyncio.Event(), asyncio.Event()

    async def slow_wipe(lab_path, node_id, *, current_user, db):
        env.wipes.append((lab_path, node_id, current_user.username))
        if len(env.wipes) == 1:
            started.set()
            await release.wait()
        return {"code": 200, "status": "success", "message": "Node cleared (80053)."}
    monkeypatch.setattr(labs, "wipe_node", slow_wipe)
    async with _client(app, CI) as token:
        first = asyncio.create_task(token.post(APPLY, json={"approval_id": approval["id"]}))
        await asyncio.wait_for(started.wait(), 2)
        second = await token.post(APPLY, json={"approval_id": approval["id"]})
        release.set()
        applied = await asyncio.wait_for(first, 5)

    assert (second.status_code, second.json()["reason"], second.headers["retry-after"]) == (409, "approval_busy", "2")
    assert (applied.status_code, applied.json()["replayed"]) == (200, False)
    assert len(env.wipes) == 2


async def test_the_lab_cannot_be_edited_while_the_approved_wipe_runs(app, env):
    async with _client(app, CI) as token:
        approval = await _draft(token)
    await _approve(app, approval)
    seen = {}

    def probe():
        try:
            with lab_lock(LAB, env.labs_dir, timeout_s=0.2, namespace=False):
                seen["locked"] = False
        except LabLockTimeout:
            seen["locked"] = True
    env.hooks.append(probe)

    async with _client(app, CI) as token:
        response = await token.post(APPLY, json={"approval_id": approval["id"]})

    assert response.status_code == 200, response.text
    assert seen == {"locked": True}


async def test_a_busy_lab_keeps_the_approval_valid_for_a_retry(app, env, monkeypatch):
    async with _client(app, CI) as token:
        approval = await _draft(token)
    await _approve(app, approval)
    monkeypatch.setattr("app.services.lab_service.lab_lock_async", functools.partial(lab_lock_async, timeout_s=0.2))

    async with lab_lock_async(LAB, env.labs_dir):
        async with _client(app, CI) as token:
            busy = await token.post(APPLY, json={"approval_id": approval["id"]})
    assert (busy.status_code, busy.json()["reason"], busy.headers["retry-after"]) == (503, "lab_busy", "2")
    assert lab_approvals.store.get(approval["id"]).approval.state == "approved"
    assert env.wipes == []
    async with _client(app, CI) as token:
        applied = await token.post(APPLY, json={"approval_id": approval["id"]})

    assert (applied.status_code, applied.json()["replayed"]) == (200, False)
    assert env.wipes == [(LAB, 1, "alice"), (LAB, 2, "alice")]


async def test_a_client_that_loses_the_apply_can_read_the_outcome(app, env, monkeypatch):
    async with _client(app, CI) as token:
        approval = await _draft(token)
    await _approve(app, approval)
    started, release = asyncio.Event(), asyncio.Event()

    async def slow_wipe(lab_path, node_id, *, current_user, db):
        env.wipes.append((lab_path, node_id, current_user.username))
        if node_id == 1:
            started.set()
            await release.wait()
        return {"code": 200, "status": "success", "message": "Node cleared (80053)."}
    monkeypatch.setattr(labs, "wipe_node", slow_wipe)
    async with _client(app, CI) as token:
        lost = asyncio.create_task(token.post(APPLY, json={"approval_id": approval["id"]}))
        await asyncio.wait_for(started.wait(), 2)
        lost.cancel()
        # The request is gone, but the approved wipe it started runs to completion.
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(lost, 5)
        replayed = await token.post(APPLY, json={"approval_id": approval["id"]})

    assert lab_approvals.store.get(approval["id"]).approval.state == "applied"
    # The approved wipe finished without its client and was not repeated.
    assert env.wipes == [(LAB, 1, "alice"), (LAB, 2, "alice")]
    assert (replayed.status_code, replayed.json()["replayed"]) == (200, True)
    assert replayed.json()["data"]["outcome"] == "success"


async def test_an_unexpected_error_during_apply_is_recorded_not_lost(app, env, monkeypatch):
    async with _client(app, CI) as token:
        approval = await _draft(token)
    await _approve(app, approval)
    record = lab_approvals.store.get(approval["id"])

    async def explode(*args, **kwargs):
        raise RuntimeError("boom")
    monkeypatch.setattr(lab_approvals, "_wipe_under_lock", explode)
    async with _client(app, CI) as token:
        applied = await token.post(APPLY, json={"approval_id": approval["id"]})
        replayed = await token.post(APPLY, json={"approval_id": approval["id"]})

    assert (applied.status_code, applied.json()["reason"]) == (500, "internal_error")
    assert "boom" not in applied.text
    assert record.approval.state == "applied"
    assert (replayed.status_code, replayed.json()["replayed"]) == (500, True)


async def test_an_approved_wipe_expires_before_apply(app, env):
    async with _client(app, CI) as token:
        approval = await _draft(token)
    await _approve(app, approval)
    lab_approvals.store.get(approval["id"]).expires_at = time.time() - 1

    async with _client(app, CI) as token:
        applied = await token.post(APPLY, json={"approval_id": approval["id"]})
    assert (applied.status_code, applied.json()["reason"]) == (409, "approval_expired")
    assert env.wipes == []


async def test_an_applied_wipe_clears_a_recorded_disk_layout(app, env, audit_events):
    """#701: a wiped node re-derives its disks from its image; the layout the
    approval flow itself holds the lab lock, so it clears the key there — the
    node route it delegates to cannot take that lock again."""
    lab_file = env.labs_dir / LAB
    document = json.loads(lab_file.read_text())
    document["nodes"]["1"]["extras"] = {"disks": {
        "version": 1, "mode": "single",
        "attached": [{"id": "a" * 32, "bus": "virtio", "slot": 0, "boot": True}],
    }}
    lab_file.write_text(json.dumps(document))

    async with _client(app, CI) as token:
        approval = await _draft(token, (1, 2))
    await _approve(app, approval)

    async with _client(app, CI) as token:
        applied = await token.post(APPLY, json={"approval_id": approval["id"]})

    assert applied.status_code == 200, applied.text
    wiped = json.loads(lab_file.read_text())
    assert "disks" not in wiped["nodes"]["1"]["extras"]
    # The revision bumped: the layout clear is one lab-file write.
    assert wiped["meta"]["revision"] == 8
