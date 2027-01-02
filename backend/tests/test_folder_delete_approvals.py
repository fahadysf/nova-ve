# Copyright (c) 2026 Fahad Yousuf <fahadysf@gmail.com>
# SPDX-License-Identifier: Apache-2.0

"""#782: a token deletes a folder only on an approval the account's user gave.

The real application, routes, locks, ownership rows, tokens and sessions run
over SQLite; only the host teardown of a deletion and the audit trail are
replaced.
"""

import json
import os
import shutil
import uuid
from types import SimpleNamespace

import psutil
import pytest
import pytest_asyncio
from httpx import ASGITransport, AsyncClient

from app.config import get_settings
from app.database import get_db
from app.main import app
from app.models.lab import LabMeta
from app.models.user import User
from app.routers import folder_approvals, folders
from app.services import api_tokens, lab_service
from app.services.cluster.protocol import ClusterError
from app.services.lab_lock import LabLockTimeout
from app.services.node_runtime_service import NodeRuntimeError, NodeRuntimeService
from tests.api_token_fakes import (
    BASE_TIME,
    AsyncFacade,
    account,
    bearer,
    rows,
    seed,
    session_cookies,
    token_engine,
    touch,
    with_session,
    write_lab,
)

PROJ = "alice/proj"
FIRST = f"{PROJ}/first.json"
SECOND = f"{PROJ}/sub/second.json"
QUEUE = "/api/folders/_/delete-approvals"


@pytest.fixture
def clock(monkeypatch):
    now = SimpleNamespace(value=BASE_TIME)
    monkeypatch.setattr("time.time", lambda: now.value)
    return now


@pytest.fixture
def engine(tmp_path, clock):
    engine = token_engine(tmp_path / "folders.db")
    seed(engine, with_session("root", "admin"), with_session("alice", "user"), with_session("bob", "user"))
    api_tokens._issuance_window.reset()
    folder_approvals.approvals().clear()
    yield engine
    folder_approvals.approvals().clear()
    engine.dispose()


@pytest.fixture
def labs_dir(tmp_path, monkeypatch):
    settings = get_settings()
    for field, folder in (
        ("LABS_DIR", "labs"), ("IMAGES_DIR", "images"), ("TMP_DIR", "tmp"),
        ("TEMPLATES_DIR", "templates"), ("USER_TEMPLATES_DIR", "user-templates"), ("BASE_DATA_DIR", "data"),
    ):
        path = tmp_path / folder
        path.mkdir(exist_ok=True)
        monkeypatch.setattr(settings, field, path)
    NodeRuntimeService.reset_registry()
    yield settings.LABS_DIR
    NodeRuntimeService.reset_registry()


@pytest.fixture
def host(monkeypatch):
    """The host teardown: what it was asked for, and a failure to raise."""
    state = SimpleNamespace(torn_down=[], pre_stopped=[], failure=None)

    def stop_nodes(_data, filename):
        state.torn_down.append(filename)
        if state.failure:
            raise state.failure

    monkeypatch.setattr(lab_service, "_cleanup_lab_node_runtime", stop_nodes)
    monkeypatch.setattr(lab_service, "_cleanup_lab_network_runtime", lambda *_: None)
    monkeypatch.setattr(
        NodeRuntimeService,
        "prestop_node",
        lambda _self, data, node_id: state.pre_stopped.append(
            (str(data.get("id") or ""), node_id)
        ),
    )
    return state


@pytest.fixture
def audit(monkeypatch):
    events = []

    async def record(action, **fields):
        events.append(SimpleNamespace(action=action, **fields))

    monkeypatch.setattr("app.services.audit_service.record", record)
    return events


@pytest_asyncio.fixture
async def http(engine, labs_dir, host, audit, monkeypatch):
    class Db(AsyncFacade):
        identity_map = property(lambda self: self._session.identity_map)

        def expire(self, row):
            self._session.expire(row)

    monkeypatch.setitem(app.dependency_overrides, get_db, lambda: Db(engine))
    async with AsyncClient(transport=ASGITransport(app=app, raise_app_exceptions=False), base_url="http://t") as client:
        yield client


@pytest.fixture
def lab(engine, labs_dir):
    def make(relative, owner="alice", *, lab_id=None, registered=True):
        path = write_lab(labs_dir, relative, "Lab")
        document = json.loads(path.read_text())
        ident = lab_id or uuid.uuid5(uuid.NAMESPACE_URL, relative)
        document["id"] = str(ident)
        path.write_text(json.dumps(document))
        if registered:
            seed(engine, LabMeta(id=ident, owner=owner, filename=relative, path=f"/{relative}", name="Lab"))
        return str(ident)

    return make


@pytest.fixture
def project(lab, labs_dir):
    """alice's folder: two labs, one of them in a subfolder, and a recording."""
    first, second = lab(FIRST), lab(SECOND)
    cast = labs_dir / PROJ / ".recordings/first.json" / first
    cast.mkdir(parents=True)
    (cast / "one.cast").write_text("cast")
    return SimpleNamespace(first=first, second=second)


async def mint(engine, username="alice", role="user", scopes=("labs:write",), lab_prefix=None):
    _, raw = await api_tokens.issue_token(
        AsyncFacade(engine), account(username, role), name=f"t-{uuid.uuid4().hex[:8]}",
        scopes=list(scopes), expires_in_days=30, lab_prefix=lab_prefix,
    )
    return raw


async def as_user(http, user, method, url, **kwargs):
    http.cookies.clear()
    for name, value in session_cookies(user).items():
        http.cookies.set(name, value)
    response = await http.request(method, url, **kwargs)
    http.cookies.clear()
    return response


async def ask(http, raw, folder=PROJ):
    return await http.post(f"/api/folders/_/{folder}/delete-approvals", headers=bearer(raw))


async def decide(http, approval_id, user="alice", approve=True):
    return await as_user(http, user, "POST", f"{QUEUE}/{approval_id}/decision", json={"approve": approve})


async def apply(http, raw, approval_id, folder=PROJ):
    return await http.post(
        f"/api/folders/_/{folder}/delete", json={"approval_id": approval_id}, headers=bearer(raw)
    )


async def approved(http, raw, folder=PROJ, user="alice") -> str:
    requested = await ask(http, raw, folder)
    assert requested.status_code == 201, requested.text
    approval_id = requested.json()["data"]["id"]
    decided = await decide(http, approval_id, user)
    assert decided.status_code == 200, decided.text
    return approval_id


def live(lab_id):
    NodeRuntimeService()._persist_runtime({
        "lab_id": lab_id, "node_id": 1, "kind": "qemu",
        "pid": os.getpid(), "pid_create_time": psutil.Process().create_time(),
    })


def registry(engine) -> dict[str, str]:
    return {row.filename: row.owner for row in rows(engine, LabMeta)}


def approval_state(approval_id) -> str:
    return folder_approvals.approvals().get(approval_id).approval.state


# -- the whole flow ------------------------------------------------------------


@pytest.mark.asyncio
async def test_an_approved_delete_removes_the_folder_once_and_replays(http, engine, labs_dir, project, host, audit):
    raw = await mint(engine)

    requested = await ask(http, raw)

    assert requested.status_code == 201, requested.text
    approval = requested.json()["data"]
    assert (approval["operation"], approval["state"], approval["folder"], approval["actor"]) == (
        "folder_delete", "pending", f"/{PROJ}", "alice",
    )
    assert [(item["path"], item["lab_id"], item["owner"], item["revision"]) for item in approval["labs"]] == [
        (f"/{FIRST}", project.first, "alice", 0), (f"/{SECOND}", project.second, "alice", 0),
    ]
    assert [(node["node_id"], node["name"], node["observed"]) for node in approval["labs"][0]["nodes"]] == [
        (1, "n1", "stopped"),
    ]
    effects = " ".join(approval["effects"])
    for phrase in (
        f"the folder /{PROJ}", "1 subfolder(s)", "2 lab(s)", "disk overlays", "host networking",
        "2 lab registration(s)", "recordings and every other file", "Cannot be undone",
    ):
        assert phrase in effects
    assert "cannot be read" not in effects

    url = f"/api/folders/_/{PROJ}/delete-approvals/{approval['id']}"
    assert (await http.get(url, headers=bearer(raw))).json()["data"]["state"] == "pending"
    assert (await as_user(http, "alice", "GET", url)).json()["data"]["id"] == approval["id"]
    assert [item["id"] for item in (await as_user(http, "alice", "GET", QUEUE)).json()["data"]["approvals"]] == [
        approval["id"],
    ]

    early = await apply(http, raw, approval["id"])
    assert (early.status_code, early.json()["reason"]) == (409, "approval_pending")
    decided = await decide(http, approval["id"])
    assert decided.json()["data"]["decision"]["by"] == "alice"

    done = await apply(http, raw, approval["id"])

    assert done.status_code == 200, done.text
    assert done.json()["data"] == {
        "result": "deleted", "folder_present": False, "message": "Folder deleted successfully.", "warnings": [],
    }
    assert done.json()["replayed"] is False
    assert not (labs_dir / PROJ).exists()
    assert registry(engine) == {}
    assert sorted(host.torn_down) == [FIRST, SECOND]

    again = await apply(http, raw, approval["id"])

    assert (again.status_code, again.json()["replayed"], again.json()["data"]) == (200, True, done.json()["data"])
    assert len(host.torn_down) == 2
    assert (await http.get(url, headers=bearer(raw))).json()["data"]["outcome"]["result"] == "deleted"
    events = [event.action for event in audit if not event.action.startswith("auth.")]
    assert events == ["approval.requested", "approval.approved", "folder.delete", "approval.applied"]
    assert audit[-1].detail["operation"] == "folder_delete"
    assert (audit[-1].target_type, audit[-1].target_id) == ("folder", f"/{PROJ}")


@pytest.mark.asyncio
async def test_a_running_lab_is_shown_as_running_and_torn_down(http, engine, labs_dir, project, host):
    live(project.first)
    raw = await mint(engine)

    approval = (await ask(http, raw)).json()["data"]
    assert [[node["observed"] for node in item["nodes"]] for item in approval["labs"]] == [
        ["running"], ["stopped"],
    ]
    assert (await decide(http, approval["id"])).status_code == 200
    done = await apply(http, raw, approval["id"])

    assert done.status_code == 200, done.text
    assert done.json()["data"]["result"] == "deleted"
    assert FIRST in host.torn_down and not (labs_dir / PROJ).exists()


@pytest.mark.asyncio
async def test_a_signed_in_user_deletes_a_folder_with_a_running_lab(http, engine, labs_dir, project, host):
    live(project.first)

    response = await as_user(http, "alice", "DELETE", f"/api/folders/{PROJ}")

    assert response.json()["code"] == 200, response.text
    assert FIRST in host.torn_down and not (labs_dir / PROJ).exists()


@pytest.mark.asyncio
async def test_an_approval_is_bound_to_its_token_and_folder(http, engine, labs_dir, project):
    raw, other = await mint(engine), await mint(engine)
    approval_id = await approved(http, raw)
    (labs_dir / "alice/elsewhere").mkdir()
    url = f"/api/folders/_/{PROJ}/delete-approvals/{approval_id}"

    foreign_apply = await apply(http, other, approval_id)
    foreign_read = await http.get(url, headers=bearer(other))
    wrong_read = await http.get(f"/api/folders/_/alice/delete-approvals/{approval_id}", headers=bearer(raw))
    stranger = await as_user(http, "bob", "GET", url)
    wrong_folder = await apply(http, raw, approval_id, "alice/elsewhere")

    assert [r.status_code for r in (foreign_apply, foreign_read, wrong_read, stranger)] == [404] * 4
    assert (wrong_folder.status_code, wrong_folder.json()["reason"]) == (409, "approval_folder_mismatch")
    assert wrong_folder.json()["data"] == {"folder": f"/{PROJ}"}
    assert (labs_dir / FIRST).is_file()


@pytest.mark.asyncio
async def test_only_the_accounts_session_decides(http, engine, labs_dir, project):
    raw = await mint(engine)
    approval_id = (await ask(http, raw)).json()["data"]["id"]

    by_token = await http.post(f"{QUEUE}/{approval_id}/decision", json={"approve": True}, headers=bearer(raw))
    queue_by_token = await http.get(QUEUE, headers=bearer(raw))
    by_stranger = await decide(http, approval_id, "bob")
    by_admin = await decide(http, approval_id, "root")
    without_token = await as_user(http, "alice", "POST", f"/api/folders/_/{PROJ}/delete-approvals")

    for response in (by_token, queue_by_token):
        assert (response.status_code, response.json()["detail"]["reason"]) == (403, "session_required")
    assert (by_stranger.status_code, by_admin.status_code) == (404, 404)
    assert (without_token.status_code, without_token.json()["reason"]) == (403, "credential_required")
    assert approval_state(approval_id) == "pending"
    assert (await as_user(http, "bob", "GET", QUEUE)).json()["data"]["approvals"] == []

    denied = await decide(http, approval_id, approve=False)
    assert denied.json()["data"]["state"] == "denied"
    assert (await decide(http, approval_id)).json()["reason"] == "approval_not_pending"
    refused = await apply(http, raw, approval_id)
    assert (refused.status_code, refused.json()["reason"]) == (409, "approval_denied")
    assert (labs_dir / FIRST).is_file()


@pytest.mark.asyncio
async def test_a_token_needs_labs_write_and_no_folder_restriction(http, engine, project):
    reader = await mint(engine, scopes=["labs:read"])
    restricted = await mint(engine, lab_prefix=PROJ)

    refusals = [await ask(http, raw) for raw in (reader, restricted)]

    assert [(r.status_code, r.json()["detail"]["reason"]) for r in refusals] == [
        (403, "insufficient_scope"), (403, "lab_prefix_restricted"),
    ]


# -- what cannot be requested --------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("folder, code, reason", [
    ("/", 400, "invalid_path"),
    ("alice/absent", 404, "folder_not_found"),
    (FIRST, 404, "folder_not_found"),
    ("Shared", 403, "access_denied"),
    ("bob", 403, "access_denied"),
    ("alice/linked", 422, "invalid_path"),
])
async def test_a_folder_that_cannot_be_requested(http, engine, labs_dir, project, lab, folder, code, reason):
    lab("bob/lab.json", "bob")
    (labs_dir / "Shared").mkdir()
    (labs_dir / "alice/linked").symlink_to(labs_dir / PROJ)
    raw = await mint(engine)

    response = await ask(http, raw, folder)

    assert (response.status_code, response.json()["reason"]) == (code, reason), response.text


@pytest.mark.asyncio
@pytest.mark.parametrize("owner, registered", [("bob", True), ("alice", False)])
async def test_a_folder_holding_a_lab_that_is_not_the_callers_cannot_be_requested(
    http, engine, project, lab, owner, registered
):
    lab(f"{PROJ}/extra.json", owner, registered=registered)
    raw = await mint(engine)

    response = await ask(http, raw)

    assert (response.status_code, response.json()["reason"]) == (403, "access_denied")


@pytest.mark.asyncio
async def test_two_labs_with_one_id_cannot_be_requested(http, engine, project, lab):
    lab(f"{PROJ}/copy.json", lab_id=uuid.UUID(project.first), registered=False)
    raw = await mint(engine, "root", "admin")

    response = await ask(http, raw)

    assert (response.status_code, response.json()["reason"]) == (409, "lab_identity_ambiguous")


def shared_network_member(labs_dir, project) -> None:
    """A lab outside the folder that joins a network owned inside it."""
    source = labs_dir / FIRST
    document = json.loads(source.read_text())
    document["networks"] = {"2": {"id": 2, "name": "LAN", "type": "linux_bridge", "config": {}, "shared": True}}
    source.write_text(json.dumps(document))
    member = write_lab(labs_dir, "hidden/member.json", "Member")
    document = json.loads(member.read_text())
    document["networks"] = {"1": {
        "id": 1, "name": "joined", "type": "linux_bridge",
        "config": {"shared_network_id": f"shared-net:{project.first}:2"},
    }}
    member.write_text(json.dumps(document))


@pytest.mark.asyncio
async def test_a_shared_network_refusal_counts_and_does_not_name_the_other_labs(
    http, engine, labs_dir, project, host
):
    raw = await mint(engine)
    # The network is part of the design the person approves; the member joins later.
    source = labs_dir / FIRST
    document = json.loads(source.read_text())
    document["networks"] = {"2": {"id": 2, "name": "LAN", "type": "linux_bridge", "config": {}, "shared": True}}
    source.write_text(json.dumps(document))
    approval_id = await approved(http, raw)
    shared_network_member(labs_dir, project)

    applied = await apply(http, raw, approval_id)
    requested = await ask(http, raw)

    for response in (applied, requested):
        assert (response.status_code, response.json()["reason"]) == (409, "shared_network_in_use")
        assert response.json()["data"] == {"references": 1}
        assert "hidden" not in response.text
    assert host.torn_down == [] and source.is_file()
    assert approval_state(approval_id) == "approved"
    (labs_dir / "hidden/member.json").unlink()
    assert (await apply(http, raw, approval_id)).status_code == 200


@pytest.mark.asyncio
async def test_an_approval_too_large_for_a_tool_result_is_not_stored(http, engine, project, monkeypatch):
    assert folder_approvals.MAX_APPROVAL_BYTES == 200 * 1024
    monkeypatch.setattr(folder_approvals, "MAX_APPROVAL_BYTES", 500)
    raw = await mint(engine)

    response = await ask(http, raw)

    assert (response.status_code, response.json()["reason"]) == (413, "folder_too_large")
    assert "web UI" in response.json()["message"]
    assert (await as_user(http, "alice", "GET", QUEUE)).json()["data"]["approvals"] == []


@pytest.mark.asyncio
async def test_an_unreadable_file_is_listed_and_said_to_leave_its_runtime(
    http, engine, labs_dir, project, host
):
    (labs_dir / PROJ / "broken.json").write_text("{")
    raw = await mint(engine, "root", "admin")

    approval = (await ask(http, raw)).json()["data"]

    (broken,) = [item for item in approval["labs"] if item["path"] == f"/{PROJ}/broken.json"]
    assert (broken["name"], broken["lab_id"], broken["revision"], broken["nodes"]) == ("broken", None, None, [])
    assert any("1 lab file(s) cannot be read" in effect for effect in approval["effects"])
    await decide(http, approval["id"], "root")
    assert (await apply(http, raw, approval["id"])).status_code == 200
    assert not (labs_dir / PROJ).exists()


@pytest.mark.asyncio
async def test_an_admin_can_delete_shared_without_waiting_on_its_own_lock(http, engine, labs_dir, lab):
    lab("Shared/team/lab.json", "bob")
    raw = await mint(engine, "root", "admin")

    approval_id = await approved(http, raw, "Shared", "root")
    response = await apply(http, raw, approval_id, "Shared")

    assert response.status_code == 200, response.text
    assert not (labs_dir / "Shared").exists()


# -- an approval that no longer matches ----------------------------------------


def edit_lab(labs_dir, engine, lab, project):
    path = labs_dir / FIRST
    document = json.loads(path.read_text())
    document["nodes"]["1"]["name"] = "renamed"
    path.write_text(json.dumps(document))


def add_lab(labs_dir, engine, lab, project):
    lab(f"{PROJ}/new.json")


def add_subfolder(labs_dir, engine, lab, project):
    (labs_dir / PROJ / "later").mkdir()


def change_owner(labs_dir, engine, lab, project):
    touch(engine, LabMeta, uuid.UUID(project.first), owner="bob")


def remove_folder(labs_dir, engine, lab, project):
    shutil.rmtree(labs_dir / PROJ)


@pytest.mark.asyncio
@pytest.mark.parametrize("change, reason", [
    (edit_lab, "folder_changed"),
    (add_lab, "folder_changed"),
    (add_subfolder, "folder_changed"),
    (change_owner, "folder_changed"),
    (remove_folder, "folder_missing"),
])
@pytest.mark.parametrize("when", ["decision", "apply"])
async def test_a_changed_folder_makes_the_approval_stale(
    http, engine, labs_dir, project, lab, host, change, reason, when
):
    # An admin, so that a change of owner is not already refused by ownership.
    raw = await mint(engine, "root", "admin")
    approval_id = (await ask(http, raw)).json()["data"]["id"]
    if when == "apply":
        assert (await decide(http, approval_id, "root")).status_code == 200
    change(labs_dir, engine, lab, project)

    response = await (decide(http, approval_id, "root") if when == "decision" else apply(http, raw, approval_id))

    assert (response.status_code, response.json()["reason"]) == (409, "approval_stale"), response.text
    assert response.json()["data"] == {"reason": reason}
    assert host.torn_down == []
    assert approval_state(approval_id) == "stale"
    repeated = await apply(http, raw, approval_id)
    assert (repeated.status_code, repeated.json()["reason"]) == (409, "approval_stale")


@pytest.mark.asyncio
async def test_a_removed_empty_folder_is_stale_and_not_reported_deleted(http, engine, labs_dir):
    (labs_dir / "alice/empty").mkdir(parents=True)
    raw = await mint(engine)
    approval_id = await approved(http, raw, "alice/empty")
    (labs_dir / "alice/empty").rmdir()

    response = await apply(http, raw, approval_id, "alice/empty")

    assert (response.status_code, response.json()["data"]) == (409, {"reason": "folder_missing"})


@pytest.mark.asyncio
async def test_recordings_and_runtime_bookkeeping_do_not_stale_an_approval(http, engine, labs_dir, project):
    raw = await mint(engine)
    approval_id = await approved(http, raw)
    (labs_dir / PROJ / ".recordings/first.json" / project.first / "two.cast").write_text("more")
    (labs_dir / PROJ / "sub/.recordings").mkdir()
    path = labs_dir / FIRST
    document = json.loads(path.read_text())
    document["nodes"]["1"]["status"] = 2
    path.write_text(json.dumps(document))

    response = await apply(http, raw, approval_id)

    assert response.status_code == 200, response.text


# -- authority -----------------------------------------------------------------


@pytest.mark.asyncio
async def test_ownership_lost_blocks_the_decision_and_the_delete(http, engine, project, host):
    raw = await mint(engine)
    pending = (await ask(http, raw)).json()["data"]["id"]
    ready = await approved(http, raw)
    touch(engine, LabMeta, uuid.UUID(project.first), owner="bob")

    decided = await decide(http, pending)
    applied = await apply(http, raw, ready)
    read = await http.get(f"/api/folders/_/{PROJ}/delete-approvals/{ready}", headers=bearer(raw))

    assert [r.status_code for r in (decided, read)] == [403, 403]
    assert applied.json()["code"] == 403
    assert (approval_state(pending), approval_state(ready)) == ("pending", "approved")
    assert host.torn_down == []


def during_the_delete(monkeypatch, change):
    """Run ``change`` after the delete's first checks, before its precondition."""
    check = folders.assert_no_external_members_for_scope

    def changed(scope):
        change()
        check(scope)

    monkeypatch.setattr(folders, "assert_no_external_members_for_scope", changed)


@pytest.mark.asyncio
@pytest.mark.parametrize("when", ["before", "during"])
async def test_an_account_folder_changed_before_apply_refuses(
    http, engine, labs_dir, project, host, monkeypatch, when
):
    raw = await mint(engine)
    approval_id = await approved(http, raw)

    def move_account():
        touch(engine, User, "alice", folder="/teams/alice")

    if when == "before":
        move_account()
    else:
        during_the_delete(monkeypatch, move_account)

    response = await apply(http, raw, approval_id)

    assert response.json()["code"] == 403, response.text
    assert host.torn_down == [] and (labs_dir / FIRST).is_file()
    assert approval_state(approval_id) == "approved"


@pytest.mark.asyncio
@pytest.mark.parametrize("change, reason", [
    ({"role": "user"}, "access_denied"),
    ({"username": None}, "credential_revoked"),
])
async def test_authority_lost_during_the_delete_refuses(
    http, engine, labs_dir, project, host, monkeypatch, change, reason
):
    # root's approval over alice's folder: only the admin role allows it.
    raw = await mint(engine, "root", "admin")
    approval_id = await approved(http, raw, user="root")

    def lose():
        if "role" in change:
            touch(engine, User, "root", role="user")
        else:
            for row in rows(engine, api_tokens.ApiToken):
                touch(engine, api_tokens.ApiToken, row.id, revoked_at=BASE_TIME)

    during_the_delete(monkeypatch, lose)

    response = await apply(http, raw, approval_id)

    assert (response.status_code, response.json()["reason"]) == (403, reason), response.text
    assert host.torn_down == [] and (labs_dir / FIRST).is_file()
    assert approval_state(approval_id) == "approved"


@pytest.mark.asyncio
@pytest.mark.parametrize("when", ["before", "during"])
async def test_an_expired_approval_deletes_nothing(
    http, engine, labs_dir, project, host, clock, monkeypatch, when
):
    raw = await mint(engine)
    approval_id = await approved(http, raw)

    def expire():
        clock.value = BASE_TIME + 601

    if when == "before":
        expire()
    else:
        during_the_delete(monkeypatch, expire)

    response = await apply(http, raw, approval_id)

    assert (response.status_code, response.json()["reason"]) == (409, "approval_expired"), response.text
    assert host.torn_down == [] and (labs_dir / FIRST).is_file()


# -- what a failed delete leaves behind ----------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("failure, status, reason", [
    (LabLockTimeout("busy"), 503, "lab_busy"),
    (ClusterError("operation_pending", "A node operation is still in progress."), 409, "operation_pending"),
])
async def test_a_refusal_before_the_delete_starts_keeps_the_approval(
    http, engine, labs_dir, project, host, monkeypatch, failure, status, reason
):
    raw = await mint(engine)
    approval_id = await approved(http, raw)

    class Refusing:
        async def __aenter__(self):
            raise failure

        async def __aexit__(self, *_exc):
            return False

    with monkeypatch.context() as patched:
        patched.setattr(folders, "folder_mutation_lock", Refusing)
        response = await apply(http, raw, approval_id)

    assert (response.status_code, response.json()["reason"]) == (status, reason), response.text
    assert approval_state(approval_id) == "approved"
    assert host.torn_down == []
    assert (await apply(http, raw, approval_id)).status_code == 200


@pytest.mark.asyncio
async def test_a_delete_that_fails_partway_reports_the_folder_still_there(
    http, engine, labs_dir, project, host
):
    raw = await mint(engine)
    approval_id = await approved(http, raw)
    host.failure = NodeRuntimeError("Node 1 could not be stopped.")

    response = await apply(http, raw, approval_id)

    assert (response.status_code, response.json()["reason"]) == (409, "delete_incomplete"), response.text
    data = response.json()["data"]
    assert (data["result"], data["folder_present"]) == ("incomplete", True)
    assert "Node 1 could not be stopped." in data["message"]
    assert (labs_dir / FIRST).is_file() and registry(engine) == {FIRST: "alice", SECOND: "alice"}

    host.failure = None
    again = await apply(http, raw, approval_id)

    assert (again.status_code, again.json()["replayed"]) == (409, True)
    assert len(host.torn_down) == 1


@pytest.mark.asyncio
async def test_a_failed_follow_up_reports_the_folder_deleted(http, engine, labs_dir, project, monkeypatch):
    raw = await mint(engine)
    approval_id = await approved(http, raw)

    def broken(*_):
        raise RuntimeError("follow-up failed")

    monkeypatch.setattr(folders, "forget_passwords_later", broken)

    response = await apply(http, raw, approval_id)

    assert response.status_code == 200, response.text
    data = response.json()["data"]
    assert (data["result"], data["folder_present"], data["warnings"]) == (
        "deleted", False, ["post_delete_cleanup_incomplete"],
    )
    assert not (labs_dir / PROJ).exists() and registry(engine) == {}


@pytest.mark.asyncio
async def test_the_session_delete_route_is_unchanged(http, engine, labs_dir, project, host, audit):
    response = await as_user(http, "alice", "DELETE", f"/api/folders/{PROJ}")

    assert response.json() == {"code": 200, "status": "success", "message": "Folder deleted successfully."}
    assert not (labs_dir / PROJ).exists() and registry(engine) == {}
    assert [event.action for event in audit] == ["folder.delete"]
