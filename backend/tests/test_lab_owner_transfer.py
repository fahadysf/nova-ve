# Copyright (c) 2026 Fahad Yousuf <fahadysf@gmail.com>
# SPDX-License-Identifier: Apache-2.0

"""#782: renaming a lab and handing a lab or folder to another account.

The real application, routes, locks, ownership rows, tokens and sessions run
over SQLite; only the audit trail is captured instead of written.
"""

import errno
import json
import os
import uuid
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace

import psutil
import pytest
import pytest_asyncio
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.config import get_settings
from app.database import get_db
from app.main import app
from app.models.lab import LabMeta
from app.models.user import User
from app.routers import folders, labs
from app.schemas.lab_operations import LAB_ID_HEADER
from app.services import api_tokens
from app.services.cluster.protocol import ClusterError
from app.services.cluster.registry import cluster_registry
from app.services.lab_service import LabService
from app.services.folder_service import account_folder
from app.services.node_runtime_service import NodeRuntimeService
from tests.api_token_fakes import (
    AsyncFacade,
    account,
    bearer,
    delete_account,
    rows,
    seed,
    session_cookies,
    token_engine,
    touch,
    with_session,
    write_lab,
)

ADMIN_SCOPES = ["labs:write", "admin"]
ALICE_LAB = "alice/lab.json"


@pytest.fixture
def engine(tmp_path):
    engine = token_engine(tmp_path / "owners.db")
    seed(
        engine,
        with_session("root", "admin"),
        with_session("alice", "user"),
        with_session("bob", "user", folder="/teams/bob"),
        with_session("carol", "user", folder="/Shared"),
    )
    api_tokens._issuance_window.reset()
    yield engine
    engine.dispose()


@pytest.fixture(autouse=True)
def _long_sessions(monkeypatch):
    # ``with_session`` expires at a fixed time in the tests' own era.
    from tests.api_token_fakes import BASE_TIME

    monkeypatch.setattr("time.time", lambda: BASE_TIME)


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
    cluster_registry.local_id = "host-local"
    yield settings.LABS_DIR
    NodeRuntimeService.reset_registry()


@pytest.fixture
def audit(monkeypatch):
    events = []

    async def record(action, **fields):
        events.append(SimpleNamespace(action=action, **fields))

    monkeypatch.setattr("app.services.audit_service.record", record)
    return events


@pytest.fixture
def db_fault():
    """Set ``db_fault.error`` to fail the next commit that changes a lab row."""
    return SimpleNamespace(error=None)


@pytest_asyncio.fixture
async def http(engine, labs_dir, audit, db_fault, monkeypatch):
    class Db(AsyncFacade):
        async def commit(self):
            if db_fault.error and any(isinstance(row, LabMeta) for row in self._session.dirty):
                raise db_fault.error
            await super().commit()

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


async def as_user(http, user, method, url, **kwargs):
    http.cookies.clear()
    for name, value in session_cookies(user).items():
        http.cookies.set(name, value)
    return await http.request(method, url, **kwargs)


async def mint(engine, username, role, scopes, lab_prefix=None):
    _, raw = await api_tokens.issue_token(
        AsyncFacade(engine), account(username, role), name=f"t-{uuid.uuid4().hex[:8]}",
        scopes=scopes, expires_in_days=30, lab_prefix=lab_prefix,
    )
    return raw


async def transfer(http, user, path, owner, **kwargs):
    return await as_user(http, user, "PUT", f"/api/labs/_/{path}/owner", json={"owner": owner}, **kwargs)


async def transfer_folder(http, user, path, owner):
    return await as_user(http, user, "PUT", f"/api/folders/_/{path}/owner", json={"owner": owner})


async def rename(http, user, path, name, filename=None, **kwargs):
    body = {"name": name} if filename is None else {"name": name, "filename": filename}
    return await as_user(http, user, "POST", f"/api/labs/_/{path}/rename", json=body, **kwargs)


def registry(engine) -> dict[str, tuple[str, str]]:
    return {row.filename: (row.owner, row.name) for row in rows(engine, LabMeta)}


def snapshot(labs_dir) -> dict[str, bytes]:
    return {
        path.relative_to(labs_dir).as_posix(): path.read_bytes()
        for path in labs_dir.rglob("*") if path.is_file() and path.suffix != ".lock"
    }


def row_paths(engine) -> dict[str, str]:
    return {row.filename: row.path for row in rows(engine, LabMeta)}


def record_recording(labs_dir, relative, lab_id) -> None:
    path = labs_dir / relative
    directory = path.parent / ".recordings" / path.name / lab_id
    directory.mkdir(parents=True)
    (directory / "one.cast").write_text("cast")


def live(lab_id):
    NodeRuntimeService()._persist_runtime({
        "lab_id": lab_id, "node_id": 1, "kind": "qemu",
        "pid": os.getpid(), "pid_create_time": psutil.Process().create_time(),
    })


def placement(lab_id, path):
    cluster_registry.put({
        "lab_id": lab_id, "node_id": 1, "lab_path": path, "state": "stopped", "host_id": "host-local",
        "data_host_id": "host-remote", "kind": "qemu", "revision": 1,
    }, dirty=False)


@pytest.fixture
def no_flush(monkeypatch):
    """The placement tables are not part of this database."""
    async def flush(_db):
        cluster_registry.dirty.clear()

    monkeypatch.setattr("app.services.lab_relocation.cluster_service.flush", flush)


# -- the account folder ------------------------------------------------------


@pytest.mark.parametrize("username, configured, expected", [
    ("alice", "/", "alice"),
    ("alice", "", "alice"),
    ("bob", "/teams/bob/", "teams/bob"),
    ("Shared", "/teams/s", "teams/s"),
])
def test_account_folder(username, configured, expected):
    assert account_folder(username, configured) == expected


@pytest.mark.parametrize("username, configured", [
    ("alice", "/Shared"), ("alice", "Shared/alice"), ("alice", "Users"), ("alice", "Running"),
    ("alice", "a/../b"), ("Shared", "/"), ("Users", "/"), ("..", "/"), (".hidden", "/"),
    ("a/b", "/"), ("a\\b", "/"), (" alice", "/"), ("a\nb", "/"), ("lab.json", "/"),
])
def test_an_account_without_a_folder_of_its_own(username, configured):
    with pytest.raises(ValueError):
        account_folder(username, configured)


# -- lab transfer ------------------------------------------------------------


@pytest.mark.asyncio
async def test_an_owner_hands_a_lab_over(http, engine, labs_dir, lab, audit, no_flush):
    lab_id = lab(ALICE_LAB)
    record_recording(labs_dir, ALICE_LAB, lab_id)
    placement(lab_id, ALICE_LAB)

    response = await transfer(http, "alice", ALICE_LAB, "bob")

    assert response.json()["data"] == {"path": "/teams/bob/lab.json", "owner": "bob", "previous_owner": "alice"}
    assert registry(engine) == {"teams/bob/lab.json": ("bob", "Lab")}
    assert row_paths(engine) == {"teams/bob/lab.json": "/teams/bob/lab.json"}
    assert not (labs_dir / ALICE_LAB).exists()
    assert (labs_dir / "teams/bob/.recordings/lab.json" / lab_id / "one.cast").is_file()
    assert cluster_registry.get(lab_id, 1)["lab_path"] == "teams/bob/lab.json"
    (event,) = [item for item in audit if item.action == "lab.owner"]
    assert event.detail == {
        "from": "alice", "to": "bob", "path_from": "/alice/lab.json", "path_to": "/teams/bob/lab.json",
    }
    assert (await as_user(http, "alice", "GET", "/api/labs/teams/bob/lab.json")).status_code == 403
    assert (await as_user(http, "bob", "GET", "/api/labs/teams/bob/lab.json")).json()["data"]["owner"] == "bob"


@pytest.mark.asyncio
async def test_a_non_owner_is_refused_before_any_account_is_looked_up(http, engine, lab):
    lab("Shared/lab.json", "bob")

    response = await transfer(http, "alice", "Shared/lab.json", "nobody")

    assert response.json()["code"] == 403
    assert "needs an admin account" in response.json()["message"]
    assert registry(engine) == {"Shared/lab.json": ("bob", "Lab")}


@pytest.mark.asyncio
async def test_only_an_admin_transfers_a_shared_lab_and_it_keeps_its_path(http, engine, labs_dir, lab):
    lab("Shared/lab.json", "alice")

    refused = await transfer(http, "alice", "Shared/lab.json", "bob")

    assert (refused.json()["code"], refused.json()["message"]) == (403, "An admin must transfer a lab under Shared/.")
    assert registry(engine) == {"Shared/lab.json": ("alice", "Lab")}

    # carol's configured folder is unusable, which does not matter under Shared/.
    accepted = await transfer(http, "root", "Shared/lab.json", "carol")

    assert accepted.json()["data"] == {"path": "/Shared/lab.json", "owner": "carol", "previous_owner": "alice"}
    assert registry(engine) == {"Shared/lab.json": ("carol", "Lab")}


@pytest.mark.asyncio
@pytest.mark.parametrize("path", [ALICE_LAB, "Shared/lab.json"])
async def test_an_admin_token_needs_the_admin_scope_and_an_admin_account(http, engine, lab, path):
    lab(path, "alice")
    url = f"/api/labs/_/{path}/owner"
    plain = await mint(engine, "root", "admin", ["labs:write"])
    scoped = await mint(engine, "root", "admin", ADMIN_SCOPES)

    without = await http.put(url, json={"owner": "bob"}, headers=bearer(plain))
    touch(engine, User, "root", role="editor")
    demoted = await http.put(url, json={"owner": "bob"}, headers=bearer(scoped))
    touch(engine, User, "root", role="admin")

    assert without.json()["code"] == 403, without.text
    # A demoted account is refused by the lab's own access check outside Shared/.
    assert (demoted.status_code, demoted.json()["code"]) == (403 if path == ALICE_LAB else 200, 403)
    assert set(registry(engine)) == {path}

    response = await http.put(url, json={"owner": "bob"}, headers=bearer(scoped))

    assert response.json()["code"] == 200, response.text
    assert [owner for owner, _ in registry(engine).values()] == ["bob"]


@pytest.mark.asyncio
async def test_an_admin_token_without_the_admin_scope_cannot_move_its_own_shared_lab(http, engine, lab):
    lab("Shared/lab.json", "root")
    raw = await mint(engine, "root", "admin", ["labs:write"])

    response = await http.put("/api/labs/_/Shared/lab.json/owner", json={"owner": "bob"}, headers=bearer(raw))

    assert (response.json()["code"], response.json()["message"]) == (403, "An admin must transfer a lab under Shared/.")


@pytest.mark.asyncio
async def test_unknown_account_and_unchanged_owner(http, engine, labs_dir, lab, audit):
    lab(ALICE_LAB)
    before = snapshot(labs_dir)

    unknown = await transfer(http, "alice", ALICE_LAB, "nobody")
    same = await transfer(http, "alice", ALICE_LAB, "alice")

    assert (unknown.json()["code"], unknown.json()["message"]) == (404, "User not found.")
    assert same.json()["data"] == {"path": f"/{ALICE_LAB}", "owner": "alice", "previous_owner": "alice"}
    assert snapshot(labs_dir) == before and not [item for item in audit if item.action == "lab.owner"]


@pytest.mark.asyncio
async def test_a_lab_already_in_the_new_owners_folder_stays_there(http, engine, lab):
    lab("teams/bob/deep/lab.json", "alice")

    response = await transfer(http, "alice", "teams/bob/deep/lab.json", "bob")

    assert response.json()["data"]["path"] == "/teams/bob/deep/lab.json"
    assert registry(engine) == {"teams/bob/deep/lab.json": ("bob", "Lab")}


@pytest.mark.asyncio
@pytest.mark.parametrize("taken", ["file", "row", "folder"])
async def test_a_lab_transfer_needs_a_free_and_usable_destination(http, engine, labs_dir, lab, taken):
    lab(ALICE_LAB)
    owner = "bob"
    if taken == "file":
        lab("teams/bob/lab.json", registered=False, lab_id=uuid.uuid4())
    elif taken == "row":
        seed(engine, LabMeta(owner="bob", filename="teams/bob/lab.json", path="/teams/bob/lab.json", name="Ghost"))
    else:
        owner = "carol"
    before, registered = snapshot(labs_dir), registry(engine)

    response = await transfer(http, "alice", ALICE_LAB, owner)

    assert response.json()["code"] == 409, response.text
    if taken != "folder":
        assert "teams" not in response.text
    assert snapshot(labs_dir) == before and registry(engine) == registered


@pytest.mark.asyncio
async def test_a_running_lab_is_neither_transferred_nor_renamed(http, engine, labs_dir, lab):
    live(lab(ALICE_LAB))
    before = snapshot(labs_dir)

    for response in (
        await transfer(http, "alice", ALICE_LAB, "bob"),
        await rename(http, "alice", ALICE_LAB, "Other"),
        await rename(http, "alice", ALICE_LAB, "Core", "lab"),
        await transfer_folder(http, "alice", "alice", "bob"),
    ):
        assert (response.status_code, response.json()["reason"]) == (409, "lab_running"), response.text
        assert "n1" in response.json()["message"]

    assert snapshot(labs_dir) == before and registry(engine) == {ALICE_LAB: ("alice", "Lab")}


@pytest.mark.asyncio
@pytest.mark.parametrize("call", ["owner", "rename", "folder owner"])
async def test_a_lab_running_on_another_host_is_refused(http, engine, labs_dir, lab, call):
    ident = lab(ALICE_LAB)
    cluster_registry.put({
        "lab_id": ident, "node_id": 1, "lab_path": ALICE_LAB, "state": "running",
        "host_id": "host-remote", "kind": "qemu", "revision": 1,
    }, dirty=False)
    before = snapshot(labs_dir)

    if call == "owner":
        response = await transfer(http, "alice", ALICE_LAB, "bob")
    elif call == "rename":
        response = await rename(http, "alice", ALICE_LAB, "Other")
    else:
        response = await transfer_folder(http, "alice", "alice", "bob")

    assert (response.status_code, response.json()["reason"]) == (409, "lab_running"), response.text
    assert snapshot(labs_dir) == before and registry(engine) == {ALICE_LAB: ("alice", "Lab")}


@pytest.mark.asyncio
@pytest.mark.parametrize("call", ["owner", "rename"])
async def test_a_stale_lab_id_changes_nothing(http, engine, labs_dir, lab, call):
    lab(ALICE_LAB)
    before = snapshot(labs_dir)
    headers = {LAB_ID_HEADER: "another-lab"}

    if call == "owner":
        response = await transfer(http, "alice", ALICE_LAB, "bob", headers=headers)
    else:
        response = await rename(http, "alice", ALICE_LAB, "Other", headers=headers)

    assert (response.status_code, response.json()["reason"]) == (412, "lab_identity_changed"), response.text
    assert snapshot(labs_dir) == before and registry(engine) == {ALICE_LAB: ("alice", "Lab")}


@pytest.mark.asyncio
@pytest.mark.parametrize("error, code", [
    (RuntimeError("boom"), 500),
    (IntegrityError("update", None, Exception()), 409),
])
@pytest.mark.parametrize("call", ["owner", "rename"])
async def test_a_failed_commit_restores_files_bytes_and_recordings(
    http, engine, labs_dir, lab, db_fault, audit, call, error, code,
):
    lab_id = lab(ALICE_LAB)
    record_recording(labs_dir, ALICE_LAB, lab_id)
    before = snapshot(labs_dir)
    db_fault.error = error

    if call == "owner":
        response = await transfer(http, "alice", ALICE_LAB, "bob")
    else:
        response = await rename(http, "alice", ALICE_LAB, "Other")
        code = 500  # Only an owner change can lose its account.

    assert response.json()["code"] == code, response.text
    assert snapshot(labs_dir) == before and registry(engine) == {ALICE_LAB: ("alice", "Lab")}
    assert audit == []


@pytest.mark.asyncio
@pytest.mark.parametrize("failing", ["write", "commit"])
async def test_a_rename_on_a_full_disk_leaves_the_lab_where_it_was(
    http, engine, labs_dir, lab, db_fault, monkeypatch, failing,
):
    lab(ALICE_LAB)
    before = snapshot(labs_dir)

    def full(*_args, **_kwargs):
        raise OSError(errno.ENOSPC, "No space left on device")

    # Nothing new can be written from the failure on.
    if failing == "write":
        monkeypatch.setattr(LabService, "write_lab_json_static", full)
        monkeypatch.setattr(Path, "write_bytes", full)
    else:
        db_fault.error = RuntimeError("disk full")
        monkeypatch.setattr(Path, "write_bytes", full)

    response = await rename(http, "alice", ALICE_LAB, "Core")

    assert response.json()["code"] == 500, response.text
    assert snapshot(labs_dir) == before and registry(engine) == {ALICE_LAB: ("alice", "Lab")}


@pytest.mark.asyncio
@pytest.mark.parametrize("commit_fails", [False, True])
async def test_a_rename_works_when_the_lab_file_cannot_be_hard_linked(
    http, engine, labs_dir, lab, db_fault, monkeypatch, commit_fails,
):
    lab(ALICE_LAB)
    before = snapshot(labs_dir)

    def refused(*_args, **_kwargs):
        raise PermissionError(errno.EPERM, "Operation not permitted")

    monkeypatch.setattr(os, "link", refused)
    if commit_fails:
        db_fault.error = RuntimeError("boom")

    response = await rename(http, "alice", ALICE_LAB, "Core")

    assert response.json()["code"] == (500 if commit_fails else 200), response.text
    assert list(labs_dir.rglob("*.tmp")) == []
    if commit_fails:
        assert snapshot(labs_dir) == before and registry(engine) == {ALICE_LAB: ("alice", "Lab")}
    else:
        assert json.loads((labs_dir / "alice/Core.json").read_text())["meta"]["name"] == "Core"
        assert registry(engine) == {"alice/Core.json": ("alice", "Core")}


@pytest.mark.asyncio
async def test_a_lab_moves_back_even_when_its_bytes_cannot_be_restored(
    http, engine, labs_dir, lab, db_fault, monkeypatch,
):
    lab(ALICE_LAB)
    db_fault.error = RuntimeError("boom")
    replace = os.replace
    calls = []

    def replace_once(source, target):
        calls.append(Path(target).name)
        if calls.count("Core.json") > 1:  # the restore, after the rewrite
            raise OSError(errno.EIO, "Input/output error")
        replace(source, target)

    monkeypatch.setattr(os, "replace", replace_once)

    response = await rename(http, "alice", ALICE_LAB, "Core")

    assert response.json()["code"] == 500, response.text
    assert (labs_dir / ALICE_LAB).is_file() and not (labs_dir / "alice/Core.json").exists()
    assert registry(engine) == {ALICE_LAB: ("alice", "Lab")}


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["lab", "shared lab", "folder", "shared folder"])
async def test_an_account_deleted_during_the_transfer_is_a_refusal(
    http, engine, labs_dir, lab, monkeypatch, kind,
):
    path = "Shared/team/lab.json" if kind.startswith("shared") else ALICE_LAB
    lab(path)
    before = snapshot(labs_dir)
    guard = labs.require_labs_stopped

    async def account_goes(stopped):
        await guard(stopped)
        delete_account(engine, "bob")

    monkeypatch.setattr(labs, "require_labs_stopped", account_goes)
    monkeypatch.setattr(folders, "require_labs_stopped", account_goes)

    if kind.endswith("folder"):
        response = await transfer_folder(http, "root", path.rpartition("/")[0], "bob")
    else:
        response = await transfer(http, "root", path, "bob")

    assert response.json()["code"] == 409, response.text
    assert snapshot(labs_dir) == before and registry(engine) == {path: ("alice", "Lab")}


@pytest.mark.asyncio
async def test_the_previous_owner_can_be_deleted_after_a_transfer(http, engine, lab):
    lab(ALICE_LAB)
    assert (await transfer(http, "alice", ALICE_LAB, "bob")).json()["code"] == 200

    response = await as_user(http, "root", "DELETE", "/api/users/alice")

    assert response.json()["code"] == 200, response.text
    with Session(engine) as session:
        assert session.scalar(select(User).where(User.username == "alice")) is None


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["lab", "folder", "ghost folder"])
async def test_only_an_admin_is_told_which_destination_is_taken(http, engine, labs_dir, lab, kind):
    lab("alice/project/secret.json")
    if kind == "lab":
        seed(engine, LabMeta(owner="bob", filename="teams/bob/secret.json", path="/x", name="Ghost"))
    elif kind == "folder":
        (labs_dir / "teams/bob/project").mkdir(parents=True)
    else:
        seed(engine, LabMeta(owner="bob", filename="teams/bob/project/g.json", path="/x", name="Ghost"))

    async def send(user):
        if kind == "lab":
            return await transfer(http, user, "alice/project/secret.json", "bob")
        return await transfer_folder(http, user, "alice/project", "bob")

    owner, admin = await send("alice"), await send("root")

    assert (owner.json()["code"], admin.json()["code"]) == (409, 409), owner.text
    assert owner.json()["message"].startswith("The new owner's folder already has a ")
    assert "teams" not in owner.text and "/teams/bob/" in admin.json()["message"]


# -- a start that waited while the lab changed hands --------------------------


@pytest.fixture
def launches(monkeypatch):
    started = []

    def launch(_self, data, node_id, **_kwargs):
        started.append((data["id"], node_id))

    monkeypatch.setattr(NodeRuntimeService, "start_node", launch)
    return started


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["lab", "folder", "bulk"])
async def test_a_start_that_waited_through_a_transfer_is_refused(
    http, engine, lab, launches, monkeypatch, kind,
):
    # The path stays: the lab already lies in the recipient's folder.
    path = "teams/bob/project/lab.json"
    lab(path)
    real = labs._locked_lab
    handed_over = []

    @asynccontextmanager
    async def hand_over_first(lab_path):
        monkeypatch.setattr(labs, "_locked_lab", real)
        cookies = dict(http.cookies)
        if kind == "folder":
            response = await transfer_folder(http, "alice", "teams/bob/project", "bob")
        else:
            response = await transfer(http, "alice", path, "bob")
        handed_over.append(response.json()["code"])
        http.cookies.clear()
        for name, value in cookies.items():
            http.cookies.set(name, value)
        async with real(lab_path) as pair:
            yield pair

    monkeypatch.setattr(labs, "_locked_lab", hand_over_first)

    if kind == "bulk":
        response = await as_user(http, "alice", "POST", f"/api/labs/{path}/nodes/start")
    else:
        response = await as_user(http, "alice", "GET", f"/api/labs/{path}/nodes/1/start")

    assert handed_over == [200]
    assert "Access denied." in response.text, response.text
    assert launches == [] and registry(engine) == {path: ("bob", "Lab")}


@pytest.mark.asyncio
async def test_a_cluster_reservation_rechecks_who_may_start(engine, lab):
    lab("teams/bob/lab.json", "bob")
    previous = SimpleNamespace(username="alice", role="user", folder="/")

    with pytest.raises(ClusterError) as refused:
        async with labs._start_admission(
            AsyncFacade(engine), "teams/bob/lab.json", 1, current_user=previous,
        ):
            pytest.fail("the previous owner was admitted")

    assert (refused.value.status, str(refused.value)) == (403, "Access denied.")


# -- lab rename --------------------------------------------------------------


@pytest.mark.asyncio
async def test_rename_changes_the_file_and_the_name(http, engine, labs_dir, lab, audit, no_flush):
    lab_id = lab(ALICE_LAB)
    record_recording(labs_dir, ALICE_LAB, lab_id)
    placement(lab_id, ALICE_LAB)

    response = await rename(http, "alice", ALICE_LAB, "Core Network")

    assert response.json()["data"] == {"path": "/alice/Core-Network.json", "name": "Core Network"}
    assert registry(engine) == {"alice/Core-Network.json": ("alice", "Core Network")}
    assert row_paths(engine) == {"alice/Core-Network.json": "/alice/Core-Network.json"}
    assert not (labs_dir / ALICE_LAB).exists()
    assert json.loads((labs_dir / "alice/Core-Network.json").read_text())["meta"]["name"] == "Core Network"
    assert (labs_dir / "alice/.recordings/Core-Network.json" / lab_id / "one.cast").is_file()
    assert cluster_registry.get(lab_id, 1)["lab_path"] == "alice/Core-Network.json"
    (event,) = audit
    assert (event.action, event.detail) == ("lab.rename", {
        "from": "/alice/lab.json", "to": "/alice/Core-Network.json",
        "name_from": "Lab", "name_to": "Core Network",
    })


@pytest.mark.asyncio
async def test_rename_of_the_name_alone_does_not_move(http, engine, labs_dir, lab, audit):
    lab(ALICE_LAB)

    changed = await rename(http, "alice", ALICE_LAB, "Core", "lab")
    again = await rename(http, "alice", ALICE_LAB, "Core", "lab.json")

    assert changed.json()["data"] == again.json()["data"] == {"path": "/alice/lab.json", "name": "Core"}
    assert registry(engine) == {ALICE_LAB: ("alice", "Core")}
    assert json.loads((labs_dir / ALICE_LAB).read_text())["meta"]["name"] == "Core"
    assert [event.action for event in audit] == ["lab.rename"]


@pytest.mark.asyncio
async def test_a_new_file_name_alone_does_not_rewrite_the_file(http, engine, labs_dir, lab):
    lab(ALICE_LAB)
    content = (labs_dir / ALICE_LAB).read_bytes()

    response = await rename(http, "alice", ALICE_LAB, "Lab", "other")

    assert response.json()["data"]["path"] == "/alice/other.json"
    assert (labs_dir / "alice/other.json").read_bytes() == content


@pytest.mark.asyncio
@pytest.mark.parametrize("filename", [
    ".json", "a?.json", "a#.json", "a%.json", "a/b.json", "a\\b.json", "../x.json", "a.v1.bak.json",
    " a.json", "a\nb.json",
])
async def test_rename_refuses_file_names_that_would_break_the_lab(http, engine, labs_dir, lab, filename):
    lab(ALICE_LAB)
    before = snapshot(labs_dir)

    response = await rename(http, "alice", ALICE_LAB, "Core", filename)

    assert response.json()["code"] in (400, 422), response.text
    assert snapshot(labs_dir) == before and registry(engine) == {ALICE_LAB: ("alice", "Lab")}


@pytest.mark.asyncio
@pytest.mark.parametrize("content", ["not json", '{"nodes": {}}', "[]"], ids=["garbage", "legacy", "list"])
async def test_rename_refuses_an_unreadable_file_before_anything_moves(http, engine, labs_dir, lab, content):
    lab(ALICE_LAB)
    (labs_dir / ALICE_LAB).write_text(content)

    response = await rename(http, "root", ALICE_LAB, "Core")

    assert response.json()["code"] == 422, response.text
    assert (labs_dir / ALICE_LAB).read_text() == content
    assert not (labs_dir / "alice/Core.json").exists()


@pytest.mark.asyncio
@pytest.mark.parametrize("taken", ["file", "row"])
async def test_rename_never_takes_over_another_lab(http, engine, labs_dir, lab, taken):
    lab(ALICE_LAB)
    if taken == "file":
        lab("alice/core.json")
    else:
        seed(engine, LabMeta(owner="alice", filename="alice/core.json", path="/alice/core.json", name="Ghost"))
    before, registered = snapshot(labs_dir), registry(engine)

    response = await rename(http, "alice", ALICE_LAB, "core")

    assert response.json()["code"] == 409, response.text
    assert snapshot(labs_dir) == before and registry(engine) == registered


@pytest.mark.asyncio
async def test_rename_is_for_the_owner_or_an_admin(http, engine, lab):
    lab("Shared/lab.json", "alice")

    refused = await rename(http, "bob", "Shared/lab.json", "Core")
    accepted = await rename(http, "root", "Shared/lab.json", "Core")

    assert refused.json()["code"] == 403
    assert accepted.json()["data"]["path"] == "/Shared/Core.json"


@pytest.mark.asyncio
async def test_restricted_tokens_and_rename(http, engine, lab):
    lab(ALICE_LAB)
    single = await mint(engine, "alice", "user", ["labs:write"], lab_prefix=ALICE_LAB)
    folder = await mint(engine, "alice", "user", ["labs:write"], lab_prefix="alice")
    url = f"/api/labs/_/{ALICE_LAB}/rename"

    refused = await http.post(url, json={"name": "core"}, headers=bearer(single))
    accepted = await http.post(url, json={"name": "core"}, headers=bearer(folder))

    assert refused.json()["detail"]["reason"] == "lab_prefix_restricted", refused.text
    assert accepted.json()["data"]["path"] == "/alice/core.json", accepted.text


@pytest.mark.asyncio
async def test_an_unregistered_lab_is_not_renamed(http, engine, labs_dir, lab):
    lab("imports/lab.json", registered=False)
    before = snapshot(labs_dir)

    response = await rename(http, "root", "imports/lab.json", "Core")

    assert response.json()["code"] == 404, response.text
    assert snapshot(labs_dir) == before and registry(engine) == {}


@pytest.mark.asyncio
async def test_an_unregistered_lab_reports_no_owner(http, lab):
    lab("imports/lab.json", registered=False)

    response = await as_user(http, "root", "GET", "/api/labs/imports/lab.json")

    assert response.json()["data"]["owner"] == ""


# -- folder transfer ---------------------------------------------------------


@pytest.mark.asyncio
async def test_an_owner_hands_a_folder_over(http, engine, labs_dir, lab, audit, no_flush):
    first = lab("alice/project/a.json")
    second = lab("alice/project/deep/b.json")
    record_recording(labs_dir, "alice/project/deep/b.json", second)
    placement(first, "alice/project/a.json")

    response = await transfer_folder(http, "alice", "alice/project", "bob")

    assert response.json()["data"] == {
        "old_path": "/alice/project", "new_path": "/teams/bob/project", "owner": "bob", "labs": 2,
    }
    assert registry(engine) == {
        "teams/bob/project/a.json": ("bob", "Lab"), "teams/bob/project/deep/b.json": ("bob", "Lab"),
    }
    assert row_paths(engine) == {
        "teams/bob/project/a.json": "/teams/bob/project/a.json",
        "teams/bob/project/deep/b.json": "/teams/bob/project/deep/b.json",
    }
    assert not (labs_dir / "alice/project").exists()
    assert (labs_dir / "teams/bob/project/deep/.recordings/b.json" / second / "one.cast").is_file()
    assert cluster_registry.get(first, 1)["lab_path"] == "teams/bob/project/a.json"
    (event,) = audit
    assert (event.action, event.detail) == ("folder.owner", {
        "from": ["alice"], "to": "bob", "path_from": "/alice/project",
        "path_to": "/teams/bob/project", "labs": 2,
    })


@pytest.mark.asyncio
@pytest.mark.parametrize("extra", ["foreign", "unregistered", "empty"])
async def test_a_non_admin_transfers_only_a_folder_wholly_their_own(http, engine, labs_dir, lab, extra):
    (labs_dir / "alice/project").mkdir(parents=True)
    if extra == "foreign":
        lab("alice/project/a.json")
        lab("alice/project/b.json", "bob")
    elif extra == "unregistered":
        lab("alice/project/a.json")
        lab("alice/project/b.json", registered=False)
    before, registered = snapshot(labs_dir), registry(engine)

    refused = await transfer_folder(http, "alice", "alice/project", "nobody")

    assert refused.json()["code"] == 403, refused.text
    assert snapshot(labs_dir) == before and registry(engine) == registered

    accepted = await transfer_folder(http, "root", "alice/project", "bob")

    assert accepted.json()["code"] == 200, accepted.text
    assert not (labs_dir / "alice/project").exists() and (labs_dir / "teams/bob/project").is_dir()
    assert all(owner == "bob" for owner, _ in registry(engine).values())
    assert (labs_dir / "teams/bob/project/b.json").exists() == (extra != "empty")


@pytest.mark.asyncio
async def test_a_folder_under_shared_is_an_admins_to_transfer_and_keeps_its_path(http, engine, lab):
    lab("Shared/team/a.json")

    refused = await transfer_folder(http, "alice", "Shared/team", "bob")

    assert (refused.json()["code"], refused.json()["message"]) == (
        403, "An admin must transfer a folder under Shared/.",
    )
    assert registry(engine) == {"Shared/team/a.json": ("alice", "Lab")}

    accepted = await transfer_folder(http, "root", "Shared/team", "bob")

    assert accepted.json()["data"]["new_path"] == "/Shared/team"
    assert registry(engine) == {"Shared/team/a.json": ("bob", "Lab")}


@pytest.mark.asyncio
async def test_a_folder_already_owned_by_the_target_is_left_alone(http, engine, labs_dir, lab, audit):
    lab("alice/project/a.json", "bob")

    response = await transfer_folder(http, "root", "alice/project", "bob")

    assert response.json()["data"] == {
        "old_path": "/alice/project", "new_path": "/alice/project", "owner": "bob", "labs": 1,
    }
    assert (labs_dir / "alice/project/a.json").is_file() and audit == []


@pytest.mark.asyncio
@pytest.mark.parametrize("folder, code", [("Shared", 400), ("%2F", 400), ("alice/missing", 404)])
async def test_the_root_shared_and_missing_folders_are_refused(http, folder, code):
    response = await transfer_folder(http, "root", folder, "bob")

    assert response.json()["code"] == code, response.text


@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["exists", "ghost", "inside", "unusable"])
async def test_a_folder_transfer_needs_a_free_and_usable_destination(http, engine, labs_dir, lab, case):
    folder, owner = "alice/project", "bob"
    if case == "inside":
        folder = "teams"
        lab("teams/a.json")
    else:
        lab("alice/project/a.json")
    if case == "exists":
        (labs_dir / "teams/bob/project").mkdir(parents=True)
    elif case == "ghost":
        seed(engine, LabMeta(owner="bob", filename="teams/bob/project/g.json", path="/x", name="Ghost"))
    elif case == "unusable":
        owner = "carol"
    before, registered = snapshot(labs_dir), registry(engine)

    response = await transfer_folder(http, "root", folder, owner)

    assert response.json()["code"] == 409, response.text
    assert snapshot(labs_dir) == before and registry(engine) == registered


@pytest.mark.asyncio
async def test_a_failed_folder_commit_restores_files_and_recordings(http, engine, labs_dir, lab, db_fault, audit):
    lab_id = lab("alice/project/a.json")
    record_recording(labs_dir, "alice/project/a.json", lab_id)
    before = snapshot(labs_dir)
    db_fault.error = RuntimeError("boom")

    response = await transfer_folder(http, "alice", "alice/project", "bob")

    assert response.status_code == 500
    assert snapshot(labs_dir) == before and audit == []
    assert registry(engine) == {"alice/project/a.json": ("alice", "Lab")}


@pytest.mark.asyncio
async def test_a_folder_named_owner_is_still_listed_and_renamed(http, lab):
    lab("alice/owner/a.json")

    listed = await as_user(http, "root", "GET", "/api/folders/alice/owner")
    renamed = await as_user(http, "root", "PUT", "/api/folders/alice/owner", json={"path": "alice/other"})

    assert [item["path"] for item in listed.json()["data"]["labs"]] == ["/alice/owner/a.json"]
    assert renamed.json()["data"]["new_path"] == "/alice/other", renamed.text


@pytest.mark.asyncio
async def test_folder_tokens(http, engine, lab):
    lab("alice/project/a.json")
    raw = await mint(engine, "alice", "user", ["labs:write"])

    deleted = await http.delete("/api/folders/alice/project", headers=bearer(raw))
    moved = await http.put("/api/folders/_/alice/project/owner", json={"owner": "bob"}, headers=bearer(raw))

    assert deleted.json()["detail"]["reason"] == "session_required"
    assert moved.json()["data"]["new_path"] == "/teams/bob/project", moved.text


@pytest.mark.asyncio
@pytest.mark.parametrize("call", ["folder owner", "folder rename", "lab rename"])
async def test_moving_a_copy_leaves_the_placements_of_the_original(http, engine, lab, no_flush, call):
    ident = lab(ALICE_LAB)
    lab("copies/sub/copy.json", lab_id=ident, registered=False)
    seed(engine, LabMeta(owner="alice", filename="copies/sub/copy.json", path="/x", name="Copy"))
    placement(ident, ALICE_LAB)

    if call == "folder owner":
        response = await transfer_folder(http, "root", "copies", "bob")
    elif call == "folder rename":
        response = await as_user(http, "root", "PUT", "/api/folders/copies", json={"path": "moved"})
    else:
        response = await rename(http, "root", "copies/sub/copy.json", "Other")

    assert response.json()["code"] == 200, response.text
    assert cluster_registry.get(ident, 1)["lab_path"] == ALICE_LAB
