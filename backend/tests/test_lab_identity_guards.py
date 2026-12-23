# Copyright (c) 2026 Fahad Yousuf <fahadysf@gmail.com>
# SPDX-License-Identifier: Apache-2.0

"""#438: a write or lifecycle call may name the lab it means.

``X-Nova-Lab-ID`` (``expected_lab_id`` on a durable operation) is checked on
the lab read under the lock that covers the change, so a lab that takes over
the path while a request waits is not changed or operated. A token's authority
is re-read before each target of a synchronous POST start or stop. The real
handlers, locks and services run; only the node runtime and databases are faked.
"""

import asyncio
import hashlib
import json
import time
from contextlib import asynccontextmanager
from types import SimpleNamespace

import pytest
import pytest_asyncio
from httpx import ASGITransport, AsyncClient
from sqlalchemy import update

from app.config import get_settings
from app.database import get_db
from app.dependencies import get_current_user
from app.main import app
from app.models.api_token import ApiToken
from app.models.lab import LabMeta
from app.models.user import User
from app.routers import labs, links
from app.schemas.lab import LabMetaUpdate, LabMoveRequest
from app.schemas.lab_operations import LAB_ID_HEADER, lab_identity_matches
from app.services import link_service as link_module
from app.services.lab_service import LabService, lab_membership_lock
from app.services.link_service import LabIdentityChanged, LinkService
from app.services.runtime_mutex import runtime_mutex
from tests.cluster_fakes import LAB_ID, cluster_env, join, node, write_lab  # noqa: F401 - fixture
from tests.test_lab_operations_api import BASE, LAB, LAB_UUID, STARTED, env  # noqa: F401 - fixture
from tests.test_lifecycle_operations import (  # noqa: F401 - fixtures
    _cookies,
    _token,
    database,
    service,
)
from tests.test_lifecycle_target_race import _lab_lock_held, runtime_calls  # noqa: F401 - fixture

pytestmark = pytest.mark.asyncio

OTHER = "another-lab"
ADMIN = SimpleNamespace(username="admin", role="admin", folder="/", html5=True, cpu=-1, ram=-1)


@pytest.fixture(autouse=True)
def _quiet(monkeypatch):
    runtime_mutex.reset()

    async def nothing(*_args, **_kwargs):
        return None

    monkeypatch.setattr("app.services.audit_service.record", nothing)
    monkeypatch.setattr("app.services.ws_hub.ws_hub.publish", nothing)
    yield
    runtime_mutex.reset()


def _refused(response, status: int = 412, reason: str = "lab_identity_changed") -> None:
    assert response.status_code == status, response.body
    assert json.loads(response.body)["reason"] == reason


# -- the comparison ------------------------------------------------------------


@pytest.mark.parametrize("data, expected, matches", [
    ({"id": "a"}, None, True),
    (None, None, True),
    ({"id": "a"}, "a", True),
    ({"id": " a "}, "a", True),
    ({"id": "a"}, "b", False),
    ({"id": ""}, " ", False),
    ({}, "a", False),
    (None, "a", False),
    (["a"], "a", False),
])
async def test_identity_comparison(data, expected, matches):
    assert lab_identity_matches(data, expected) is matches


# -- links ---------------------------------------------------------------------


@pytest.fixture
def link_lab(tmp_path, monkeypatch):
    labs_dir = tmp_path / "labs"
    labs_dir.mkdir()
    settings = SimpleNamespace(
        LABS_DIR=labs_dir, IMAGES_DIR=tmp_path / "images", TMP_DIR=tmp_path / "tmp",
        TEMPLATES_DIR=tmp_path / "templates", USER_TEMPLATES_DIR=None,
        QEMU_BINARY="qemu-system-x86_64", QEMU_IMG_BINARY="qemu-img",
        DOCKER_HOST="unix:///mock-docker.sock",
    )
    for target in (
        "app.services.lab_service.get_settings", "app.services.link_service.get_settings",
        "app.services.network_service.get_settings", "app.services.node_runtime_service.get_settings",
        "app.routers.labs.get_settings",
    ):
        monkeypatch.setattr(target, lambda: settings)
    monkeypatch.setattr(get_settings(), "LABS_DIR", labs_dir)
    # Every node is stopped: wiring changes need no host work.
    monkeypatch.setattr(
        "app.services.node_runtime_service.NodeRuntimeService._runtime_record",
        lambda *_args, **_kwargs: None,
    )
    sandbox = SimpleNamespace(path=labs_dir / "lab.json", name="lab.json")
    sandbox.write = lambda lab_id="lab-a", links=(), networks=None: sandbox.path.write_text(json.dumps({
        "schema": 2, "id": lab_id, "meta": {"name": "lab", "revision": 3},
        "viewport": {"x": 0, "y": 0, "zoom": 1.0},
        "nodes": {str(i): {"id": i, "name": f"n{i}", "type": "qemu", "template": "t", "image": "i",
                           "ethernet": 2, "interfaces": []} for i in (1, 2)},
        "networks": networks or {"5": {"id": 5, "name": "lan", "type": "linux_bridge", "implicit": False,
                                       "visibility": True, "config": {}, "runtime": {}}},
        "links": list(links), "defaults": {"link_style": "orthogonal"},
    }))
    sandbox.read = lambda: json.loads(sandbox.path.read_text())
    sandbox.write()
    return sandbox


def _wired(ip: str | None = None) -> dict:
    link = {"id": "lnk_001", "from": {"node_id": 1, "interface_index": 0}, "to": {"network_id": 5}}
    if ip:
        link["runtime"] = {"ip": ip}
    return link


async def _create(lab_id, key=None):
    return await links.create_link(
        "lab.json", {"from": {"node_id": 1, "interface_index": 0}, "to": {"network_id": 5}},
        idempotency_key=key, current_user=ADMIN, expected_lab_id=lab_id,
    )


async def test_create_link_for_the_expected_lab_and_its_replay(link_lab):
    created = await _create("lab-a", key="k1")
    replayed = await _create("lab-a", key="k1")

    assert (created.status_code, replayed.status_code) == (201, 200)
    assert len(link_lab.read()["links"]) == 1
    # A lab that took over the path gets neither the replay nor a new link.
    link_lab.write(OTHER)
    before = link_lab.path.read_bytes()
    _refused(await _create("lab-a", key="k1"))
    _refused(await _create("lab-a"))
    assert link_lab.path.read_bytes() == before


async def test_create_link_rechecks_under_the_lab_lock(link_lab, monkeypatch):
    waiting = asyncio.Event()
    locked = link_module.lab_lock_async

    def observed(*args, **kwargs):
        waiting.set()
        return locked(*args, **kwargs)

    async with _held(link_lab.name):
        monkeypatch.setattr(link_module, "lab_lock_async", observed)
        creating = asyncio.create_task(_create("lab-a"))
        await asyncio.wait_for(waiting.wait(), 5)
        assert not creating.done()
        link_lab.write(OTHER)
        before = link_lab.path.read_bytes()

    _refused(await asyncio.wait_for(creating, 10))
    assert link_lab.path.read_bytes() == before


@asynccontextmanager
async def _held(filename: str):
    """Hold the real lab lock from another task, as a concurrent writer would."""
    held, release = asyncio.Event(), asyncio.Event()

    async def writer():
        async with lab_membership_lock(filename):
            held.set()
            await release.wait()

    task = asyncio.create_task(writer())
    await held.wait()
    try:
        yield
    finally:
        release.set()
        await task


async def _disconnect(lab_id, link_id="lnk_001"):
    return await links.delete_link("lab.json", link_id, current_user=ADMIN, expected_lab_id=lab_id)


@pytest.mark.parametrize("link_id", ["lnk_001", "lnk_404"], ids=["present", "missing"])
async def test_disconnect_refuses_another_lab_even_for_a_missing_link(link_lab, link_id):
    link_lab.write(OTHER, links=[_wired()])
    before = link_lab.path.read_bytes()

    _refused(await _disconnect("lab-a", link_id))

    assert link_lab.path.read_bytes() == before


@pytest.mark.parametrize("ip", [None, "10.0.0.9"], ids=["plain", "with_ip"])
async def test_disconnect_the_expected_lab(link_lab, ip):
    network = {"id": 5, "name": "lan", "type": "linux_bridge", "implicit": False, "visibility": True,
               "config": {}, "runtime": {"used_ips": ["10.0.0.9"]}}
    link_lab.write(links=[_wired(ip)], networks={"5": network})

    response = await asyncio.wait_for(_disconnect("lab-a"), 10)

    assert response["code"] == 200 and "already_deleted" not in response
    saved = link_lab.read()
    assert saved["links"] == []
    assert saved["networks"]["5"]["runtime"]["used_ips"] == ([] if ip else ["10.0.0.9"])


async def test_disconnect_rechecks_after_waiting_for_the_interface(link_lab, monkeypatch):
    link_lab.write(links=[_wired()])
    detaching = []
    monkeypatch.setattr(
        "app.services.node_runtime_service.NodeRuntimeService._runtime_record",
        lambda *a, **k: detaching.append(a) or None,
    )
    async with runtime_mutex.acquire("lab-a", 1, 0):
        deleting = asyncio.create_task(_disconnect("lab-a"))
        await asyncio.sleep(0.1)
        assert not deleting.done()
        link_lab.write(OTHER, links=[_wired()])
        before = link_lab.path.read_bytes()

    _refused(await asyncio.wait_for(deleting, 10))
    assert detaching == [] and link_lab.path.read_bytes() == before


@pytest.mark.parametrize("ip", [None, "10.0.0.9"], ids=["plain", "with_ip"])
async def test_disconnect_does_not_write_a_lab_that_arrived_before_the_write(link_lab, monkeypatch, ip):
    network = {"id": 5, "name": "lan", "type": "linux_bridge", "implicit": False, "visibility": True,
               "config": {}, "runtime": {"used_ips": ["10.0.0.9"]}}
    link_lab.write(links=[_wired(ip)], networks={"5": network})
    run = link_module.run_mutation
    written = []

    async def replaced_first(operation, *args):
        link_lab.write(OTHER, links=[_wired(ip)], networks={"5": network})
        written.append(link_lab.path.read_bytes())
        return await run(operation, *args)

    monkeypatch.setattr(link_module, "run_mutation", replaced_first)

    _refused(await asyncio.wait_for(_disconnect("lab-a"), 10))

    assert link_lab.path.read_bytes() == written[0]


async def test_link_calls_without_an_expected_id_are_unchanged(link_lab):
    created = await _create(None)
    assert created.status_code == 201
    deleted = await links.delete_link("lab.json", "lnk_001", current_user=ADMIN)
    assert deleted["code"] == 200 and link_lab.read()["links"] == []
    with pytest.raises(LabIdentityChanged):
        await LinkService().delete_link("lab.json", "lnk_001", expected_lab_id=OTHER)


# -- move and instructions -----------------------------------------------------


class _Db:
    def __init__(self):
        self.commits = 0

    async def commit(self):
        self.commits += 1

    async def refresh(self, _row):
        pass


def _row():
    return SimpleNamespace(
        id="lab-a", filename="lab.json", path="/lab.json", name="lab", owner="admin", author="",
        description="old", body="", version="0", scripttimeout=300, countdown=0, linkwidth="1",
        grid=True, lock=False,
    )


@pytest.fixture
def lab_row(link_lab, monkeypatch):
    row = _row()

    async def get_lab(_service, filename):
        return row if filename == row.filename else None

    monkeypatch.setattr(LabService, "get_lab_by_filename", get_lab)
    return row


async def _update(db, lab_id):
    return await labs.update_lab(
        "lab.json", LabMetaUpdate(description="new"), current_user=ADMIN, db=db, expected_lab_id=lab_id,
    )


async def _move(db, lab_id):
    return await labs.move_lab(
        "lab.json", LabMoveRequest(target_folder="/archive"), current_user=ADMIN, db=db,
        expected_lab_id=lab_id,
    )


@pytest.mark.parametrize("call", [_update, _move], ids=["instructions", "move"])
@pytest.mark.parametrize("when", ["before", "while_waiting"])
async def test_instructions_and_move_refuse_a_replaced_lab(link_lab, lab_row, call, when):
    db = _Db()
    if when == "before":
        link_lab.write(OTHER)
        before = link_lab.path.read_bytes()
        response = await call(db, "lab-a")
    else:
        async with _held("lab.json"):
            pending = asyncio.create_task(call(db, "lab-a"))
            await asyncio.sleep(0.1)
            assert not pending.done()
            link_lab.write(OTHER)
            before = link_lab.path.read_bytes()
        response = await asyncio.wait_for(pending, 10)

    _refused(response)
    assert db.commits == 0
    assert (lab_row.description, lab_row.filename) == ("old", "lab.json")
    assert link_lab.path.read_bytes() == before
    assert not (link_lab.path.parent / "archive" / "lab.json").exists()


@pytest.mark.parametrize("lab_id", ["lab-a", None], ids=["expected", "unguarded"])
async def test_instructions_for_the_expected_lab(link_lab, lab_row, lab_id):
    response = await _update(_Db(), lab_id)

    assert response["code"] == 200, response
    assert link_lab.read()["meta"]["description"] == "new"


@pytest.mark.parametrize("lab_id", ["lab-a", None], ids=["expected", "unguarded"])
async def test_move_the_expected_lab(link_lab, lab_row, lab_id):
    response = await _move(_Db(), lab_id)

    assert response["code"] == 200, response
    assert lab_row.filename == "archive/lab.json" and not link_lab.path.exists()


@pytest.mark.parametrize("content", [None, "not json"], ids=["missing", "unreadable"])
async def test_guarded_instructions_need_a_readable_lab(link_lab, lab_row, content):
    link_lab.path.unlink() if content is None else link_lab.path.write_text(content)
    db = _Db()

    _refused(await _update(db, "lab-a"))

    assert db.commits == 0 and lab_row.description == "old"


# -- start and stop handlers ---------------------------------------------------


@pytest.mark.parametrize("placed", [False, True], ids=["local", "cluster"])
@pytest.mark.parametrize("replaced", [False, True], ids=["same", "replaced"])
async def test_guarded_start_rechecks_under_the_admission_lock(
    cluster_env, runtime_calls, monkeypatch, placed, replaced,  # noqa: F811
):
    async with cluster_env.sessions() as db:
        extra = {"placement_host_id": await join(cluster_env, db)} if placed else {}
    write_lab(cluster_env, [node(1, **extra)])
    path = cluster_env.settings.LABS_DIR / "demo.json"
    waiting = asyncio.Event()
    locked = labs._locked_lab

    def observed(filename):
        waiting.set()
        return locked(filename)

    monkeypatch.setattr(labs, "_locked_lab", observed)
    async with cluster_env.sessions() as db:
        async with _lab_lock_held():
            starting = asyncio.create_task(labs.start_node(
                "demo.json", 1, current_user=ADMIN, db=db, expected_lab_id=LAB_ID,
            ))
            await asyncio.wait_for(waiting.wait(), 5)
            assert not starting.done()
            if replaced:
                data = json.loads(path.read_text())
                data["id"] = OTHER
                path.write_text(json.dumps(data))
            before = path.read_bytes()
        response = await asyncio.wait_for(starting, 10)

    started = sum(host.starts for host in cluster_env.hosts.values()) + len(runtime_calls)
    if replaced:
        assert (response["code"], response["reason"]) == (412, "lab_identity_changed"), response
        assert started == 0 and path.read_bytes() == before
    else:
        assert response["code"] == 200, response
        assert started == 1


@pytest.mark.parametrize("operation", ["start", "stop"])
async def test_guarded_handler_never_dispatches_another_lab(
    cluster_env, runtime_calls, operation,  # noqa: F811
):
    write_lab(cluster_env, [node(1)])
    handler = getattr(labs, f"{operation}_node")
    async with cluster_env.sessions() as db:
        refused = await handler("demo.json", 1, current_user=ADMIN, db=db, expected_lab_id=OTHER)
        assert (refused["code"], refused["reason"]) == (412, "lab_identity_changed")
        assert runtime_calls == []
        accepted = await handler("demo.json", 1, current_user=ADMIN, db=db, expected_lab_id=LAB_ID)
    assert accepted["code"] == 200, accepted
    assert [call[:2] for call in runtime_calls] == [(operation, 1)]


# -- the HTTP surface ----------------------------------------------------------


@pytest_asyncio.fixture
async def session_client(env, database, service):  # noqa: F811
    """The whole application, authenticating real cookies and tokens."""
    app.dependency_overrides[get_db] = database.dependency
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t",
                           headers=_cookies("alice")) as api:
        yield api
    app.dependency_overrides.pop(get_db, None)
    for live in list(service._live.values()):
        if live.task is not None:
            live.task.cancel()
            await asyncio.gather(live.task, return_exceptions=True)


@pytest_asyncio.fixture
async def user_client(env, service):  # noqa: F811
    app.dependency_overrides[get_current_user] = lambda: SimpleNamespace(
        username="alice", role="admin", html5=True, folder="/", cpu=-1, ram=-1)
    app.dependency_overrides[get_db] = lambda: _Db()
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as api:
        yield api
    app.dependency_overrides.pop(get_current_user, None)
    app.dependency_overrides.pop(get_db, None)


@pytest.mark.parametrize("method, suffix, body", [
    ("POST", "/nodes/start", None),
    ("POST", "/nodes/stop", None),
    ("POST", "/nodes/1/start", None),
    ("POST", "/nodes/1/stop", None),
    ("POST", "/links", {"from": {"node_id": 1, "interface_index": 0}, "to": {"node_id": 2, "interface_index": 0}}),
    ("DELETE", "/links/lnk_001", None),
])
async def test_the_header_reaches_each_route(user_client, env, method, suffix, body):  # noqa: F811
    path = env.settings.LABS_DIR / LAB
    before = path.read_bytes()

    response = await user_client.request(method, f"{BASE}{suffix}", json=body, headers={LAB_ID_HEADER: OTHER})
    empty = await user_client.request(method, f"{BASE}{suffix}", json=body, headers={LAB_ID_HEADER: ""})

    assert (response.status_code, response.json()["reason"]) == (412, "lab_identity_changed"), response.text
    assert empty.status_code == 422, empty.text
    assert env.calls == [] and path.read_bytes() == before


@pytest.mark.parametrize("method, path", [
    ("PUT", "/api/labs/{lab_path}/meta"),
    ("POST", "/api/labs/_/{lab_path}/move"),
    ("POST", "/api/labs/_/{lab_path}/rename"),
    ("PUT", "/api/labs/_/{lab_path}/owner"),
    ("POST", "/api/labs/{lab_path}/links"),
    ("DELETE", "/api/labs/{lab_path}/links/{link_id}"),
    ("GET", "/api/labs/{lab_path}/nodes/{node_id}/start"),
    ("GET", "/api/labs/{lab_path}/nodes/{node_id}/stop"),
    ("POST", "/api/labs/{lab_path}/nodes/{node_id}/start"),
    ("POST", "/api/labs/{lab_path}/nodes/{node_id}/stop"),
    ("POST", "/api/labs/{lab_path}/nodes/start"),
    ("POST", "/api/labs/{lab_path}/nodes/stop"),
    ("POST", "/api/labs/{lab_path}/operations"),
])
async def test_openapi_lists_the_optional_header(method, path):
    operation = app.openapi()["paths"][path][method.lower()]
    (header,) = [item for item in operation["parameters"] if item["name"] == LAB_ID_HEADER]
    assert header["in"] == "header" and header["required"] is False


async def test_bulk_start_with_the_expected_id_runs_every_target(user_client, env):  # noqa: F811
    response = await user_client.post(f"{BASE}/nodes/start", headers={LAB_ID_HEADER: LAB_UUID})

    assert response.status_code == 200, response.text
    assert [call[2] for call in env.calls] == [1, 2, 3]


# -- durable operations --------------------------------------------------------


OPERATIONS = f"{BASE}/operations"


async def _submit(client, key="key-1", headers=None, **body):
    return await client.post(OPERATIONS, json={"operation": "start", **body},
                             headers={"Idempotency-Key": key, **(headers or {})})


@pytest.mark.parametrize("how", ["body", "header"])
async def test_operation_for_another_lab_is_not_recorded(session_client, env, database, how):  # noqa: F811
    if how == "body":
        response = await _submit(session_client, expected_lab_id=OTHER)
    else:
        response = await _submit(session_client, headers={LAB_ID_HEADER: OTHER})

    assert (response.status_code, response.json()["reason"]) == (409, "lab_identity_changed"), response.text
    assert database.rows() == [] and env.calls == []


async def test_operation_digest_binds_the_expected_id(session_client, env, database):  # noqa: F811
    accepted = await _submit(session_client, expected_lab_id=LAB_UUID)
    by_header = await _submit(session_client, headers={LAB_ID_HEADER: LAB_UUID})
    other = await _submit(session_client, expected_lab_id=OTHER)
    dropped = await _submit(session_client)
    disagreeing = await _submit(
        session_client, key="key-2", expected_lab_id=LAB_UUID, headers={LAB_ID_HEADER: OTHER},
    )

    assert accepted.status_code == 202, accepted.text
    assert (by_header.status_code, by_header.json()["replayed"]) == (200, True)
    for response in (other, dropped):
        assert (response.status_code, response.json()["reason"]) == (409, "idempotency_conflict")
    assert (disagreeing.status_code, disagreeing.json()["reason"]) == (422, "lab_id_conflict")
    assert len(database.rows()) == 1


async def test_operation_without_an_expected_id_keeps_its_digest(session_client, database):  # noqa: F811
    response = await _submit(session_client)

    assert response.status_code == 202, response.text
    former = json.dumps([LAB, "start", None, None], separators=(",", ":"))
    assert database.rows()[0].request_digest == hashlib.sha256(former.encode()).hexdigest()


# -- token authority per target ------------------------------------------------


def _during_first_target(env, monkeypatch, action):  # noqa: F811
    """Run ``action`` once, while node 1 is being started."""
    start = labs.start_node

    async def start_node(lab_path, node_id, *, current_user, db):
        response = await start(lab_path, node_id, current_user=current_user, db=db)
        if node_id == 1:
            action()
        return response

    monkeypatch.setattr(labs, "start_node", start_node)


def _outage(database):  # noqa: F811
    @asynccontextmanager
    async def unavailable():
        raise ConnectionError("database unavailable")
        yield

    return unavailable


@pytest.mark.parametrize("change, code, status", [
    ("revoked", "credential_revoked", 403),
    ("expired", "credential_revoked", 403),
    ("account_expired", "credential_revoked", 403),
    ("scope_removed", "authorization_lost", 403),
    ("prefix_narrowed", "authorization_lost", 403),
    ("owner_changed", "authorization_lost", 403),
    ("database_down", "authorization_unavailable", 503),
])
async def test_token_authority_is_reread_before_each_target(
    session_client, env, database, service, monkeypatch, change, code, status,  # noqa: F811
):
    token = _token(database, owner="bob")

    def change_it():
        if change == "database_down":
            service.session_factory = _outage(database)
            return
        if change == "account_expired":
            database.write(update(User).where(User.username == "bob").values(expiration=1))
            return
        if change == "owner_changed":
            database.write(update(LabMeta).where(LabMeta.filename == LAB).values(owner="eve"))
            return
        values = {
            "revoked": {"revoked_at": int(time.time())},
            "expired": {"expires_at": int(time.time()) - 1},
            "scope_removed": {"scopes": ["labs:read"]},
            "prefix_narrowed": {"lab_prefix": "team/other.json"},
        }[change]
        database.write(update(ApiToken).where(ApiToken.id == token.id).values(**values))

    _during_first_target(env, monkeypatch, change_it)

    response = await session_client.post(f"{BASE}/nodes/start", headers=token.headers)

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["status"] == "partial"
    results = {item["node_id"]: item for item in body["data"]["results"]}
    assert results[1]["outcome"] == "applied"
    assert [(results[i]["outcome"], results[i]["code"]) for i in (2, 3)] == [("failed", code)] * 2
    assert [call[2] for call in env.calls] == [1]


@pytest.mark.parametrize("route", ["/nodes/start", "/nodes/2/start"])
async def test_token_revoked_after_authentication_starts_nothing(
    session_client, env, database, monkeypatch, route,  # noqa: F811
):
    token = _token(database, owner="bob")
    from app.routers import lab_operations

    snapshot = lab_operations._snapshot

    async def revoke_after_authentication(*args):
        database.write(update(ApiToken).where(ApiToken.id == token.id).values(revoked_at=int(time.time())))
        return await snapshot(*args)

    monkeypatch.setattr(lab_operations, "_snapshot", revoke_after_authentication)

    response = await session_client.post(f"{BASE}{route}", headers=token.headers)

    assert (response.status_code, response.json()["reason"]) == (403, "credential_revoked"), response.text
    assert env.calls == []


async def test_a_valid_token_runs_every_target(session_client, env, database):  # noqa: F811
    token = _token(database, owner="bob")

    response = await session_client.post(
        f"{BASE}/nodes/start", headers={**token.headers, LAB_ID_HEADER: LAB_UUID},
    )

    assert response.status_code == 200, response.text
    assert response.json()["status"] == "success"
    assert [(call[2], call[3]) for call in env.calls] == [(1, "bob"), (2, "bob"), (3, "bob")]


async def test_a_browser_session_is_not_rechecked(session_client, env, service, monkeypatch):  # noqa: F811
    async def never(*_args):
        raise AssertionError("a session request has no per-target token check")

    monkeypatch.setattr(service, "authority", never)

    response = await session_client.post(f"{BASE}/nodes/start")

    assert response.status_code == 200, response.text
    assert [call[2] for call in env.calls] == [1, 2, 3]
