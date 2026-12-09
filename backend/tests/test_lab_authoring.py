"""#438: whole-lab clone, and approval-gated whole-lab deletion.

Runs the real routes over the real ORM (sqlite) and real lab files. Only the
host teardown of a deletion and the audit sink are replaced.
"""

import asyncio
import functools
import json
import time
import uuid
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
import pytest_asyncio
from fastapi import FastAPI
from fastapi.routing import APIRoute
from httpx import ASGITransport, AsyncClient
from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session

from app.config import get_settings
from app.database import get_db
from app.dependencies import get_current_user
from app.main import app as main_app
from app.models.api_token import ApiToken
from app.models.lab import LabBuildReceipt, LabMeta
from app.models.user import User
from app.routers import lab_authoring, labs
from app.services import audit_service, lab_build_store, lab_service, network_service
from app.services import lab_authoring as authoring
from app.services.lab_lock import folder_namespace_lock_async, lab_lock_async
from app.services.node_runtime_service import NodeRuntimeError

pytestmark = pytest.mark.asyncio

SOURCE = "team/source.json"
COPY = "team/copy.json"
CLONE = "/api/labs/clone"
BASE = f"/api/labs/{SOURCE}"
DRAFT = f"{BASE}/delete-approvals"
APPLY = f"{BASE}/delete"
MINE = "/api/labs/_/delete-approvals"
SOURCE_ID = "abcdef11-1111-4111-8111-1111111111ab"


def _user(name="alice", role="user", folder="/team"):
    return SimpleNamespace(username=name, role=role, folder=folder, html5=True, cpu=-1, ram=-1)


ALICE = _user()
BOB = _user("bob")
ADMIN = _user("root", "admin", "/")


def _token_id(number):
    return uuid.UUID(int=number)


def _principal(credential="nova_ci", user=ALICE, scopes=("labs:read", "labs:write"), prefix=None,
               token_id=_token_id(1)):
    def permits(path):
        return prefix is None or path == prefix or path.startswith(prefix + "/")

    return SimpleNamespace(
        user=user, credential_id=credential, name="CI", scopes=frozenset(scopes), lab_prefix=prefix,
        permits_lab=permits, id=token_id,
    )


class _TokenHeader:
    """Test stand-in for the auth dependency's ``request.state.api_token``."""

    def __init__(self, app, principals):
        self.app = app
        self.principals = principals

    async def __call__(self, scope, receive, send):
        if scope["type"] == "http":
            key = dict(scope.get("headers") or {}).get(b"x-test-credential")
            principal = self.principals.get(key.decode()) if key else None
            if principal is not None:
                scope.setdefault("state", {})["api_token"] = principal
        await self.app(scope, receive, send)


def _node(node_id, **extra):
    node = {
        "id": node_id, "name": f"R{node_id}", "type": "qemu", "template": "router", "image": "router-1.0",
        "console": "telnet", "cpu": 2, "ram": 256, "ethernet": 1, "status": 2, "left": 10, "top": 20,
        "uuid": "22222222-2222-4222-8222-22222222222%d" % node_id, "firstmac": "50:00:00:01:00:00",
        "runtime": {"pid": 4242}, "assigned_host_id": "host-9", "url": "telnet://secret",
        "interfaces": [{"index": 0, "name": "e0", "planned_mac": "50:00:00:aa:bb:00",
                        "runtime": {"current_attach_generation": 3}}],
        "extras": {
            "uuid": "22222222-2222-4222-8222-22222222222%d" % node_id, "qemu_options": "-nographic",
            "console_password": "hunter2",
            "environment": [{"key": "TZ", "value": "UTC"}, {"key": "API_TOKEN", "value": "s3cret"}],
        },
    }
    node.update(extra)
    return node


def _source_lab(lab_id=SOURCE_ID):
    return {
        "schema": 2, "id": lab_id,
        "meta": {"name": "Routing", "description": "Practice", "revision": 7, "last_node_id": 9,
                 "edit_receipts": [{"key": "replay-me"}], "mystery_session": "abc"},
        "viewport": {"x": 1, "y": 2, "zoom": 1.5}, "defaults": {"link_style": "bezier"},
        "nodes": {"1": _node(1), "3": _node(3)},
        "networks": {
            "2": {"id": 2, "name": "LAN", "type": "linux_bridge", "left": 5, "top": 6, "config": {},
                  "icon": "custom.svg", "visibility": True, "shared": True,
                  "runtime": {"bridge_name": "nvoldbridge", "used_ips": ["10.0.0.9"]}},
            "4": {"id": 4, "name": "", "type": "linux_bridge", "implicit": True, "visibility": False,
                  "config": {}, "runtime": {"bridge_name": "nvimplicit"}},
        },
        "links": [
            {"id": "lnk_001", "from": {"node_id": 1, "interface_index": 0}, "to": {"network_id": 2},
             "label": "up", "runtime": {"attach_generation": 4}, "control": {"up": False}},
            {"id": "lnk_002", "from": {"node_id": 3, "interface_index": 0}, "to": {"network_id": 4}},
        ],
        "textobjects": [{"text": "hello"}], "tasks": [], "session": {"cookie": "x"},
    }


def _write(env, path=SOURCE, data=None):
    target = env.labs / path
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(json.dumps(data or _source_lab()))
    return target


def _register(env, path=SOURCE, owner="alice", lab_id=SOURCE_ID):
    with Session(env.engine) as db:
        db.add(LabMeta(id=uuid.UUID(lab_id), owner=owner, filename=path, path="/" + path, name="Routing"))
        db.commit()


def _store_credentials(env):
    """The account and token rows behind the principals, as the delete re-reads them."""
    with Session(env.engine) as db:
        for user in (ALICE, BOB, ADMIN):
            db.add(User(username=user.username, email=f"{user.username}@example.test", name=user.username,
                        role=user.role, folder=user.folder))
        for principal in env.principals.values():
            db.add(ApiToken(
                id=principal.id, user_username=principal.user.username, name=principal.name,
                prefix=principal.credential_id, token_digest=principal.id.hex, scopes=sorted(principal.scopes),
                lab_prefix=principal.lab_prefix, created_at=int(time.time()),
                expires_at=int(time.time()) + 3600,
            ))
        db.commit()


def _change(env, model, key, **values):
    with Session(env.engine) as db:
        row = db.get(model, key)
        if values:
            for name, value in values.items():
                setattr(row, name, value)
        else:
            db.delete(row)
        db.commit()


def _rows(env):
    with Session(env.engine) as db:
        return {row.filename: row.owner for row in db.scalars(select(LabMeta))}


def _receipts(env):
    with Session(env.engine) as db:
        return list(db.scalars(select(LabBuildReceipt.filename)))


@pytest.fixture
def env(tmp_path, monkeypatch):
    instance_id = tmp_path / "instance_id"
    instance_id.write_text("test-lab-authoring")
    monkeypatch.setenv("NOVA_VE_INSTANCE_ID_FILE", str(instance_id))
    settings = get_settings()
    for field in ["LABS_DIR", "IMAGES_DIR", "TEMPLATES_DIR", "USER_TEMPLATES_DIR", "TMP_DIR"]:
        path = tmp_path / field.lower()
        path.mkdir()
        monkeypatch.setattr(settings, field, path)
    monkeypatch.setattr(
        "app.services.host_net._invoke_helper",
        lambda verb, *_a, **_k: pytest.fail(f"unexpected privileged host helper: {verb}"),
    )
    monkeypatch.setattr(network_service, "_host_ipv4_networks", lambda **_: [])

    engine = create_engine(f"sqlite:///{tmp_path / 'metadata.db'}")
    for model in (User, ApiToken, LabMeta, LabBuildReceipt):
        model.__table__.create(engine)
    sandbox = SimpleNamespace(
        labs=settings.LABS_DIR.resolve(), engine=engine, events=[], teardown=[], node_failure=None,
        commit_failure=False,
    )

    async def open_db():
        with Session(engine, expire_on_commit=False, autoflush=False) as session:
            # The auth dependency shares the request's session: hold the rows it
            # would have loaded, so a re-read must not answer from that cache.
            session.info["authenticated"] = [*session.scalars(select(User)), *session.scalars(select(ApiToken))]

            async def commit():
                if sandbox.commit_failure:
                    raise RuntimeError("database went away")
                session.commit()

            yield SimpleNamespace(
                get=AsyncMock(wraps=session.get), add=session.add, execute=AsyncMock(wraps=session.execute),
                flush=AsyncMock(wraps=session.flush), commit=commit,
                rollback=AsyncMock(wraps=session.rollback), refresh=AsyncMock(wraps=session.refresh),
                scalar=AsyncMock(wraps=session.scalar), delete=AsyncMock(wraps=session.delete),
                identity_map=session.identity_map, expire=session.expire,
            )

    async def record(event, **fields):
        sandbox.events.append((event, fields))

    def stop_nodes(data, filename):
        sandbox.teardown.append(filename)
        if sandbox.node_failure:
            raise sandbox.node_failure
        return settings.TMP_DIR / str(data["id"])

    monkeypatch.setattr(audit_service, "record", record)
    monkeypatch.setattr(lab_service, "_cleanup_lab_node_runtime", stop_nodes)
    monkeypatch.setattr(lab_service, "_cleanup_lab_network_runtime", lambda *_: None)

    sandbox.principals = {
        "ci": _principal(),
        "other": _principal("nova_other", token_id=_token_id(2)),
        "reissued": _principal(token_id=_token_id(9)),
        "readonly": _principal("nova_ro", scopes=("labs:read",), token_id=_token_id(3)),
        "narrow": _principal("nova_narrow", prefix="team/area", token_id=_token_id(4)),
        "admin": _principal("nova_admin", user=ADMIN, scopes=("labs:write", "admin"), token_id=_token_id(5)),
    }
    _store_credentials(sandbox)
    app = FastAPI()
    app.add_middleware(_TokenHeader, principals=sandbox.principals)
    app.include_router(labs.router)
    for key, handler in main_app.exception_handlers.items():
        app.add_exception_handler(key, handler)
    app.dependency_overrides[get_db] = open_db
    sandbox.app = app
    _write(sandbox)
    lab_authoring.approvals().clear()
    yield sandbox
    lab_authoring.approvals().clear()
    engine.dispose()


def _client(env, credential=None, user=None):
    principal = env.principals.get(credential)
    current = user or (principal.user if principal else ALICE)
    env.app.dependency_overrides[get_current_user] = lambda: current
    headers = {"X-Test-Credential": credential} if credential else {}
    return AsyncClient(transport=ASGITransport(app=env.app), base_url="http://t", headers=headers)


async def _clone(env, credential=None, user=None, key=None, **body):
    body = {"source": SOURCE, "destination": COPY, **body}
    async with _client(env, credential, user) as client:
        return await client.post(CLONE, json=body, headers={"Idempotency-Key": key} if key else {})


async def _draft(env, credential="ci", url=DRAFT, body=None):
    async with _client(env, credential) as client:
        return await client.post(url, json=body or {})


async def _decide(env, approval_id, approve=True, user=ALICE):
    async with _client(env, user=user) as client:
        return await client.post(f"{MINE}/{approval_id}/decision", json={"approve": approve})


async def _apply(env, approval_id, credential="ci", url=APPLY):
    async with _client(env, credential) as client:
        return await client.post(url, json={"approval_id": approval_id})


async def _approved(env, **kwargs):
    response = await _draft(env, **kwargs)
    assert response.status_code == 201, response.text
    approval = response.json()["data"]
    assert (await _decide(env, approval["id"])).status_code == 200
    return approval


# -- registration --------------------------------------------------------------


async def test_routes_are_mounted_once_ahead_of_the_catch_all():
    routes = [(route.path, method) for route in main_app.routes if isinstance(route, APIRoute)
              for method in route.methods]
    catch_all = routes.index(("/api/labs/{lab_path:path}", "GET"))
    for route in (
        ("/api/labs/clone", "POST"),
        ("/api/labs/{lab_path:path}/delete-approvals", "POST"),
        ("/api/labs/{lab_path:path}/delete-approvals/{approval_id}", "GET"),
        ("/api/labs/{lab_path:path}/delete", "POST"),
        ("/api/labs/_/delete-approvals", "GET"),
        ("/api/labs/_/delete-approvals/{approval_id}/decision", "POST"),
    ):
        assert routes.count(route) == 1, route
        assert routes.index(route) < catch_all, route


# -- clone ---------------------------------------------------------------------


@pytest.fixture
def clone_env(env):
    _register(env)
    return env

async def test_clone_copies_the_design_with_fresh_identity_and_no_runtime_state(clone_env):
    before = (clone_env.labs / SOURCE).read_bytes()
    response = await _clone(clone_env, name="Routing two")
    assert response.status_code == 201, response.text
    result = response.json()["data"]
    assert (clone_env.labs / SOURCE).read_bytes() == before
    assert _rows(clone_env) == {SOURCE: "alice", COPY: "alice"}
    raw = (clone_env.labs / COPY).read_text()
    for leaked in ("hunter2", "s3cret", "replay-me", "mystery_session", "cookie", "4242", "host-9",
                   "nvoldbridge", "nvimplicit", "10.0.0.9", "telnet://secret", "attach_generation",
                   "50:00:00:aa:bb:00", SOURCE_ID, "22222222-2222"):
        assert leaked not in raw, leaked
    data = json.loads(raw)
    assert data["id"] == result["lab"]["id"] != SOURCE_ID
    assert data["meta"]["name"] == "Routing two" and data["meta"]["description"] == "Practice"
    assert data["meta"]["revision"] == result["revision"] == 1
    assert data["meta"]["last_node_id"] == 3 and "session" not in data  # #599: backfilled from the highest node
    assert sorted(data["nodes"]) == ["1", "3"] and sorted(data["networks"]) == ["2", "4"]
    node = data["nodes"]["1"]
    assert node["status"] == 0 and node["cpu"] == 2
    assert node["uuid"] == node["extras"]["uuid"] != data["nodes"]["3"]["uuid"]
    assert node["firstmac"] == node["extras"]["firstmac"] == labs._first_mac_for_node(data["id"], 1)
    assert node["interfaces"] == [{"index": 0, "name": "e0", "planned_mac": None}]
    assert node["extras"]["environment"] == [{"key": "TZ", "value": "UTC"}]
    assert node["extras"]["qemu_options"] == "-nographic"
    lan = data["networks"]["2"]
    assert lan["icon"] == "custom.svg" and "shared" not in lan
    assert lan["runtime"]["bridge_name"] != "nvoldbridge" and lan["runtime"]["used_ips"] == []
    assert data["networks"]["4"]["implicit"] is True and "runtime" not in data["networks"]["4"]
    assert [link["id"] for link in data["links"]] == ["lnk_001", "lnk_002"]
    assert set(data["links"][0]) == {"id", "from", "to", "label"}
    assert data["textobjects"] == [{"text": "hello"}] and data["viewport"]["zoom"] == 1.5
    assert result["source"] == {"path": "/" + SOURCE, "lab_id": SOURCE_ID, "revision": 7}
    assert result["summary"] == {"nodes": 2, "networks": 2, "links": 2}
    assert result["resources"] == {"cpu": 4, "ram_mb": 512}
    assert {"nodes.1.extras.console_password", "nodes.1.extras.environment.API_TOKEN",
            "networks.2.shared", "links.lnk_001.control"} <= set(result["stripped"])
    assert [event for event, _ in clone_env.events] == ["lab.create"]


async def test_clone_is_deterministic_apart_from_the_new_identity(clone_env):
    source = authoring.read_source(SOURCE)
    lab_id = str(uuid.uuid4())
    first, second = (
        authoring.build_clone(source, lab_id=lab_id, name="x", user=ALICE, allow_external=True)[0]
        for _ in range(2)
    )
    for data in (first, second):
        data["networks"]["2"]["runtime"].pop("created_at")
    assert first == second


async def test_replay_answers_with_the_first_clone_even_after_the_source_is_gone(clone_env):
    first = await _clone(clone_env, key="k1")
    (clone_env.labs / SOURCE).unlink()
    again = await _clone(clone_env, key="k1")
    assert (first.status_code, again.status_code) == (201, 200)
    assert again.json()["data"] == {**first.json()["data"], "replayed": True}
    assert _receipts(clone_env) == [COPY]
    assert len(clone_env.events) == 1


async def test_reused_key_or_occupied_destination_is_a_conflict(clone_env):
    assert (await _clone(clone_env, key="k1")).status_code == 201
    original = (clone_env.labs / COPY).read_bytes()
    for kwargs in ({"key": "k1", "name": "different"}, {"key": "k2"}, {}):
        response = await _clone(clone_env, **kwargs)
        assert (response.status_code, response.json()["reason"]) == (409, "destination_conflict")
    assert (clone_env.labs / COPY).read_bytes() == original and _receipts(clone_env) == [COPY]


async def test_concurrent_duplicates_create_one_lab(clone_env):
    async with _client(clone_env) as client:
        responses = await asyncio.gather(*(
            client.post(CLONE, json={"source": SOURCE, "destination": COPY}, headers={"Idempotency-Key": "k"})
            for _ in range(3)
        ))
    assert sorted(response.status_code for response in responses) == [200, 200, 201]
    assert len({response.json()["data"]["lab"]["id"] for response in responses}) == 1


@pytest.mark.parametrize("body", [
    {"source": "other/source.json"},
    {"destination": "other/copy.json"},
])
async def test_account_must_reach_both_paths(clone_env, body):
    _write(clone_env, "other/source.json")
    _register(clone_env, "other/source.json", owner="bob", lab_id=str(uuid.uuid4()))
    response = await _clone(clone_env, **body)
    assert (response.status_code, response.json()["reason"]) == (403, "access_denied")
    assert not (clone_env.labs / COPY).exists() and not (clone_env.labs / "other/copy.json").exists()


async def test_token_restrictions_apply_to_both_paths_and_to_replays(clone_env):
    lab_id = str(uuid.uuid4())
    _write(clone_env, "team/area/source.json", data=_source_lab(lab_id))
    _register(clone_env, "team/area/source.json", lab_id=lab_id)
    for body in ({"destination": "team/area/copy.json"}, {"source": "team/area/source.json"}):
        assert (await _clone(clone_env, "narrow", **body)).status_code == 403
    assert (await _clone(clone_env, "readonly")).json()["reason"] == "insufficient_scope"
    inside = {"source": "team/area/source.json", "destination": "team/area/copy.json"}
    assert (await _clone(clone_env, "narrow", key="k", **inside)).status_code == 201
    clone_env.principals["narrow"] = _principal("nova_narrow", prefix="team/elsewhere")
    assert (await _clone(clone_env, "narrow", key="k", **inside)).status_code == 403


@pytest.mark.parametrize("field", ["source", "destination"])
@pytest.mark.parametrize("path", [
    "team/../other/x.json", "team//x.json", "team/./x.json", "team\\x.json", "team/x", "//team/x.json",
    ".folder-deletions/x.json",
])
async def test_noncanonical_paths_are_refused(clone_env, field, path):
    response = await _clone(clone_env, **{field: path})
    assert (response.status_code, response.json()["reason"]) == (422, "invalid_path")


async def test_symlinks_and_self_clone_are_refused(clone_env):
    (clone_env.labs / "team/alias.json").symlink_to(clone_env.labs / SOURCE)
    assert (await _clone(clone_env, source="team/alias.json")).json()["reason"] == "invalid_path"
    assert (await _clone(clone_env, destination=SOURCE)).json()["reason"] == "invalid_path"
    assert (await _clone(clone_env, source="team/missing.json")).status_code == 403
    assert _receipts(clone_env) == []


@pytest.mark.parametrize("body, status, reason", [
    ({"expected_revision": 6}, 412, "stale_revision"),
    ({"expected_lab_id": "someone-else"}, 409, "lab_identity_changed"),
])
async def test_clone_preconditions(clone_env, body, status, reason):
    response = await _clone(clone_env, **body)
    assert (response.status_code, response.json()["reason"]) == (status, reason)
    assert not (clone_env.labs / COPY).exists() and _receipts(clone_env) == []


async def test_source_is_read_under_its_lock(clone_env, monkeypatch):
    monkeypatch.setattr(lab_service, "lab_lock_async", functools.partial(lab_lock_async, timeout_s=0.1))
    async with lab_lock_async(SOURCE, clone_env.labs):
        response = await _clone(clone_env)
    assert (response.status_code, response.json()["reason"]) == (503, "lab_busy")
    assert not (clone_env.labs / COPY).exists() and _receipts(clone_env) == []


async def test_clone_checks_source_ownership_after_waiting_for_its_lock(clone_env, monkeypatch):
    real_lock = lab_build_store.lab_membership_lock
    waiting = asyncio.Event()

    def announce(*args, **kwargs):
        waiting.set()
        return real_lock(*args, **kwargs)

    monkeypatch.setattr(lab_build_store, "lab_membership_lock", announce)
    async with lab_lock_async(SOURCE, clone_env.labs):
        task = asyncio.create_task(_clone(clone_env))
        await waiting.wait()
        _change(clone_env, LabMeta, uuid.UUID(SOURCE_ID), owner="bob")
    response = await task

    assert (response.status_code, response.json()["reason"]) == (403, "access_denied")
    assert not (clone_env.labs / COPY).exists() and _receipts(clone_env) == []


async def test_clone_into_a_folder_that_does_not_exist_yet(clone_env):
    response = await _clone(clone_env, destination="team/new/deep/copy.json")
    assert response.status_code == 201, response.text


async def test_external_networks_need_a_session_or_an_unrestricted_admin_token(clone_env, monkeypatch):
    monkeypatch.setattr("app.services.host_net.bridge_exists", lambda _: True)
    data = _source_lab()
    data["networks"]["2"].update(type="bridge_cloud", config={"host_bridge": "br-eth1"})
    _write(clone_env, data=data)
    refused = await _clone(clone_env, "ci")
    assert (refused.status_code, refused.json()["reason"]) == (403, "external_network_denied")
    assert not (clone_env.labs / COPY).exists()
    assert (await _clone(clone_env, "admin")).status_code == 201


async def test_a_managed_subnet_that_would_collide_is_refused_whole(clone_env):
    data = _source_lab()
    data["networks"]["2"]["config"] = {
        "cidr": "10.77.0.0/24", "dhcp": True, "dhcp_server": "10.77.0.1",
        "dhcp_start": "10.77.0.10", "dhcp_end": "10.77.0.99",
    }
    _write(clone_env, data=data)
    response = await _clone(clone_env)
    assert response.status_code == 409, response.text
    assert response.json()["reason"] == "network_conflict"
    assert not (clone_env.labs / COPY).exists() and _rows(clone_env) == {SOURCE: "alice"} and _receipts(clone_env) == []


async def test_dangling_links_are_not_copied_silently(clone_env):
    data = _source_lab()
    data["links"][0]["to"] = {"network_id": 99}
    _write(clone_env, data=data)
    assert (await _clone(clone_env)).json()["reason"] == "unreadable_lab"
    assert not (clone_env.labs / COPY).exists()


# -- delete: the whole approval flow ----------------------------------------------


async def test_approved_delete_removes_the_lab_once_and_replays(env):
    _register(env)
    draft = await _draft(env, body={"expected_revision": 7, "expected_lab_id": SOURCE_ID})
    approval = draft.json()["data"]
    assert draft.status_code == 201
    assert (approval["state"], approval["lab"], approval["lab_id"], approval["revision"], approval["owner"]) == (
        "pending", "/" + SOURCE, SOURCE_ID, 7, "alice")
    assert [node["node_id"] for node in approval["nodes"]] == [1, 3]
    assert (approval["network_count"], approval["link_count"]) == (2, 2)
    assert any("/" + SOURCE in effect and "2 node(s)" in effect for effect in approval["effects"])
    assert (await _apply(env, approval["id"])).json()["reason"] == "approval_pending"
    async with _client(env) as session:
        listed = (await session.get(MINE)).json()["data"]["approvals"]
    assert [item["id"] for item in listed] == [approval["id"]]
    assert (await _decide(env, approval["id"])).status_code == 200
    assert env.teardown == [] and (env.labs / SOURCE).exists()

    applied = await _apply(env, approval["id"])
    assert applied.status_code == 200, applied.text
    assert applied.json()["data"]["result"] == "deleted" and applied.json()["replayed"] is False
    assert not (env.labs / SOURCE).exists() and _rows(env) == {}
    again = await _apply(env, approval["id"])
    assert again.json() == {**applied.json(), "replayed": True}
    assert env.teardown == [SOURCE]
    async with _client(env, "ci") as token:
        read = await token.get(f"{DRAFT}/{approval['id']}")
    assert read.json()["data"]["state"] == "applied"
    assert [event for event, _ in env.events] == [
        "approval.requested", "approval.approved", "lab.delete", "approval.applied"]


async def test_only_a_token_requests_and_only_a_session_decides(env):
    _register(env)
    assert (await _draft(env, None)).json()["reason"] == "credential_required"
    assert (await _draft(env, "readonly")).json()["reason"] == "insufficient_scope"
    approval = (await _draft(env)).json()["data"]
    async with _client(env, "ci") as token:
        listed = await token.get(MINE)
        decided = await token.post(f"{MINE}/{approval['id']}/decision", json={"approve": True})
    assert listed.json()["reason"] == decided.json()["reason"] == "session_required"
    assert (await _decide(env, approval["id"], user=BOB)).status_code == 404
    assert (await _apply(env, approval["id"], None)).json()["reason"] == "credential_required"
    assert (env.labs / SOURCE).exists()


async def test_approval_is_bound_to_its_token_and_lab(env):
    _register(env)
    _write(env, "team/second.json", _source_lab(str(uuid.uuid4())))
    approval = await _approved(env)
    for credential in ("other", "reissued"):
        assert (await _apply(env, approval["id"], credential)).status_code == 404
        async with _client(env, credential) as token:
            assert (await token.get(f"{DRAFT}/{approval['id']}")).status_code == 404
    wrong = await _apply(env, approval["id"], url="/api/labs/team/second.json/delete")
    assert wrong.json()["reason"] == "approval_lab_mismatch"
    assert (env.labs / "team/second.json").exists() and (env.labs / SOURCE).exists()


async def test_denied_and_expired_approvals_cannot_delete(env):
    _register(env)
    denied = (await _draft(env)).json()["data"]
    await _decide(env, denied["id"], False)
    assert (await _apply(env, denied["id"])).json()["reason"] == "approval_denied"
    assert (await _decide(env, denied["id"], True)).json()["reason"] == "approval_not_pending"
    expired = await _approved(env)
    lab_authoring.approvals().get(expired["id"]).expires_at = time.time() - 1
    assert (await _apply(env, expired["id"])).json()["reason"] == "approval_expired"
    assert env.teardown == [] and (env.labs / SOURCE).exists()


def _bump(data):
    data["meta"]["revision"] = 8


def _same_revision_edit(data):
    data["nodes"]["1"]["image"] = "something-else"


def _new_identity(data):
    data["id"] = str(uuid.uuid4())


def _runtime_only(data):
    data["nodes"]["1"].update(status=0, assigned_host_id=None)
    data["networks"]["4"]["runtime"] = {"bridge_name": "later"}


def _edit(env, change):
    data = json.loads((env.labs / SOURCE).read_text())
    change(data)
    _write(env, data=data)


@pytest.mark.parametrize("when", ["decision", "apply"])
@pytest.mark.parametrize("change, reason", [
    (_bump, "revision"), (_same_revision_edit, "design_changed"), (_new_identity, "lab_identity"),
])
async def test_changed_or_replaced_lab_makes_the_approval_stale(env, when, change, reason):
    _register(env)
    approval = (await _draft(env)).json()["data"]
    if when == "apply":
        await _decide(env, approval["id"])
    _edit(env, change)
    response = await (_decide(env, approval["id"]) if when == "decision" else _apply(env, approval["id"]))
    assert (response.status_code, response.json()["reason"]) == (409, "approval_stale")
    assert response.json()["data"]["reason"] == reason
    if reason == "lab_identity":
        assert "current_revision" not in response.json()["data"]
    assert (await _apply(env, approval["id"])).json()["reason"] == "approval_stale"
    assert env.teardown == [] and (env.labs / SOURCE).exists() and _rows(env) == {SOURCE: "alice"}


async def test_runtime_bookkeeping_does_not_stale_an_approval(env):
    _register(env)
    approval = await _approved(env)
    _edit(env, _runtime_only)
    assert (await _apply(env, approval["id"])).status_code == 200


async def test_registration_change_revokes_the_delete_access(env):
    _register(env)
    approval = await _approved(env)
    with Session(env.engine) as db:
        db.scalars(select(LabMeta)).one().owner = "bob"
        db.commit()
    response = await _apply(env, approval["id"])
    assert (response.status_code, response.json()["reason"]) == (403, "access_denied")
    assert (env.labs / SOURCE).exists()


async def test_replacement_between_the_request_and_the_deletion_lock_is_caught(env, monkeypatch):
    _register(env)
    approval = await _approved(env)
    real = labs.lab_membership_lock
    replacement = _source_lab(str(uuid.uuid4()))

    def swap_then_lock(*args, **kwargs):
        _write(env, data=replacement)
        return real(*args, **kwargs)

    monkeypatch.setattr(labs, "lab_membership_lock", swap_then_lock)
    response = await _apply(env, approval["id"])
    assert response.json()["reason"] == "approval_stale", response.text
    assert env.teardown == []
    assert json.loads((env.labs / SOURCE).read_text())["id"] == replacement["id"]


async def test_symlink_replacement_is_not_followed(env):
    _register(env)
    approval = await _approved(env)
    victim = _write(env, "team/victim.json")
    (env.labs / SOURCE).unlink()
    (env.labs / SOURCE).symlink_to(victim)
    response = await _apply(env, approval["id"])
    assert response.status_code in (403, 409, 422), response.text
    assert victim.exists() and env.teardown == []


async def test_delete_follows_the_account_rules_at_request_and_apply(env):
    _register(env, owner="bob")
    assert (await _draft(env)).status_code == 403
    admin = await _draft(env, "admin")
    assert admin.status_code == 201


async def test_a_role_lost_after_approval_blocks_the_delete(env):
    approval_response = await _draft(env, "admin")
    approval = approval_response.json()["data"]
    assert approval["owner"] is None
    await _decide(env, approval["id"], user=ADMIN)
    env.principals["admin"].user = _user("root", "user", "/team")
    response = await _apply(env, approval["id"], "admin")
    assert response.status_code == 403, response.text
    assert env.teardown == [] and (env.labs / SOURCE).exists()


async def test_unregistered_lab_needs_an_admin(env):
    assert (await _draft(env)).status_code == 403
    approval = (await _draft(env, "admin")).json()["data"]
    await _decide(env, approval["id"], user=ADMIN)
    assert (await _apply(env, approval["id"], "admin")).status_code == 200
    assert not (env.labs / SOURCE).exists()


async def test_duplicate_lab_identity_is_refused_at_request_and_apply(env):
    _register(env)
    approval = await _approved(env)
    _write(env, "team/handmade-copy.json")
    assert (await _draft(env)).json()["reason"] == "lab_identity_ambiguous"
    response = await _apply(env, approval["id"])
    assert response.json()["data"]["reason"] == "lab_identity_ambiguous"
    assert env.teardown == [] and (env.labs / SOURCE).exists()


async def test_shared_network_in_use_keeps_the_approval_and_hides_other_paths(env):
    _register(env)
    approval = await _approved(env)
    member = _source_lab(str(uuid.uuid4()))
    member["networks"] = {"1": {"id": 1, "name": "joined", "type": "linux_bridge",
                                "config": {"shared_network_id": f"shared-net:{SOURCE_ID}:2"}}}
    member["links"] = []
    other = _write(env, "hidden/member.json", member)
    for response in (await _apply(env, approval["id"]), await _draft(env)):
        assert (response.status_code, response.json()["reason"]) == (409, "shared_network_in_use")
        assert "hidden" not in response.text
    assert env.teardown == [] and (env.labs / SOURCE).exists()
    other.unlink()
    assert (await _apply(env, approval["id"])).status_code == 200


async def test_busy_lab_keeps_the_approval(env, monkeypatch):
    _register(env)
    approval = await _approved(env)
    env.node_failure = lab_service.LabLockTimeout("A lab node is busy.")
    busy = await _apply(env, approval["id"])
    assert (busy.status_code, busy.json()["reason"]) == (503, "lab_busy")
    env.node_failure = None
    assert (await _apply(env, approval["id"])).status_code == 200


async def test_partial_node_cleanup_consumes_the_approval_and_reports_what_is_left(env):
    _register(env)
    approval = await _approved(env)
    env.node_failure = NodeRuntimeError("Node 3 did not stop.")
    first = await _apply(env, approval["id"])
    assert (first.status_code, first.json()["reason"]) == (409, "delete_incomplete")
    assert first.json()["data"]["lab_file_present"] is True
    assert first.json()["data"]["registration_present"] is True
    env.node_failure = None
    again = await _apply(env, approval["id"])
    assert again.json() == {**first.json(), "replayed": True}
    assert env.teardown == [SOURCE] and (env.labs / SOURCE).exists()


async def test_failure_after_the_file_is_gone_is_reported_as_incomplete(env):
    _register(env)
    approval = await _approved(env)
    env.commit_failure = True
    response = await _apply(env, approval["id"])
    assert (response.status_code, response.json()["reason"]) == (409, "delete_incomplete"), response.text
    assert response.json()["data"]["lab_file_present"] is False
    assert response.json()["data"]["registration_present"] is True
    assert (await _apply(env, approval["id"])).json()["replayed"] is True


async def test_concurrent_apply_runs_the_delete_once(env, monkeypatch):
    _register(env)
    approval = await _approved(env)
    real = labs.delete_lab_guarded
    entered, release = asyncio.Event(), asyncio.Event()

    async def slow(*args, **kwargs):
        entered.set()
        await release.wait()
        return await real(*args, **kwargs)

    monkeypatch.setattr(labs, "delete_lab_guarded", slow)
    async with _client(env, "ci") as client:
        first = asyncio.ensure_future(client.post(APPLY, json={"approval_id": approval["id"]}))
        await entered.wait()
        second = await client.post(APPLY, json={"approval_id": approval["id"]})
        release.set()
        assert (await first).status_code == 200
    assert second.json()["reason"] == "approval_busy"
    assert env.teardown == [SOURCE]


# -- delete: authority is read again under the deletion locks ----------------------

NOW = int(time.time())

# (credential row change, expected status, expected reason). No values: delete the row.
LOST_AUTHORITY = {
    "token_revoked": ((ApiToken, _token_id(1), {"revoked_at": NOW}), 403, "credential_revoked"),
    "token_expired": ((ApiToken, _token_id(1), {"expires_at": NOW - 1}), 403, "credential_revoked"),
    "token_deleted": ((ApiToken, _token_id(1), {}), 403, "credential_revoked"),
    "account_expired": ((User, "alice", {"expiration": NOW - 1}), 403, "credential_revoked"),
    "account_deleted": ((User, "alice", {}), 403, "credential_revoked"),
    "write_scope_removed": ((ApiToken, _token_id(1), {"scopes": ["labs:read"]}), 403, "insufficient_scope"),
    "token_narrowed": ((ApiToken, _token_id(1), {"lab_prefix": "team/area"}), 403, "access_denied"),
}


async def _apply_during_lock_wait(env, monkeypatch, approval_id, change, *, lock="lab", credential="ci"):
    """Hold a deletion lock, run ``change`` once the apply is waiting on it, then let it go."""
    real = labs.lab_membership_lock
    waiting, held, release = asyncio.Event(), asyncio.Event(), asyncio.Event()

    def announce(*args, **kwargs):
        waiting.set()
        return real(*args, **kwargs)

    async def hold():
        guard = (lab_lock_async(SOURCE, env.labs) if lock == "lab" else folder_namespace_lock_async(env.labs))
        async with guard:
            held.set()
            await release.wait()

    monkeypatch.setattr(labs, "lab_membership_lock", announce)
    holder = asyncio.create_task(hold())
    await held.wait()
    request = asyncio.create_task(_apply(env, approval_id, credential))
    try:
        await asyncio.wait_for(waiting.wait(), 2)
        await asyncio.sleep(0.1)
        assert not request.done() and env.teardown == []
        change()
    finally:
        release.set()
        await holder
    response = await request
    monkeypatch.setattr(labs, "lab_membership_lock", real)
    return response


def _assert_nothing_deleted(env, approval_id):
    assert env.teardown == [] and (env.labs / SOURCE).exists()
    assert lab_authoring.approvals().get(approval_id).approval.state == "approved"
    assert "approval.applied" not in [event for event, _ in env.events]


@pytest.mark.parametrize("case", LOST_AUTHORITY)
async def test_authority_lost_after_approval_blocks_the_delete(env, case):
    _register(env)
    approval = await _approved(env)
    (model, key, values), status, reason = LOST_AUTHORITY[case]
    _change(env, model, key, **values)
    # The request's own principal still carries the old authority.
    response = await _apply(env, approval["id"])
    assert (response.status_code, response.json()["reason"]) == (status, reason), response.text
    _assert_nothing_deleted(env, approval["id"])
    assert _rows(env) == {SOURCE: "alice"}


@pytest.mark.parametrize("lock", ["lab", "namespace"])
@pytest.mark.parametrize("case", LOST_AUTHORITY)
async def test_authority_lost_while_waiting_for_a_lock_blocks_the_delete(env, monkeypatch, case, lock):
    _register(env)
    approval = await _approved(env)
    (model, key, values), status, reason = LOST_AUTHORITY[case]
    response = await _apply_during_lock_wait(
        env, monkeypatch, approval["id"], lambda: _change(env, model, key, **values), lock=lock,
    )
    assert (response.status_code, response.json()["reason"]) == (status, reason), response.text
    _assert_nothing_deleted(env, approval["id"])
    assert _rows(env) == {SOURCE: "alice"}


async def test_admin_role_lost_while_waiting_for_a_lock_blocks_the_delete(env, monkeypatch):
    approval = (await _draft(env, "admin")).json()["data"]
    await _decide(env, approval["id"], user=ADMIN)
    response = await _apply_during_lock_wait(
        env, monkeypatch, approval["id"], lambda: _change(env, User, "root", role="user"), credential="admin",
    )
    # The admin keeps the token and its write scope, but no longer the delete right.
    assert (response.status_code, response.json()["reason"]) == (403, "access_denied"), response.text
    _assert_nothing_deleted(env, approval["id"])


async def test_unchanged_authority_still_deletes_after_a_lock_wait(env, monkeypatch):
    _register(env)
    approval = await _approved(env)
    response = await _apply_during_lock_wait(env, monkeypatch, approval["id"], lambda: None)
    assert response.status_code == 200, response.text
    assert not (env.labs / SOURCE).exists() and _rows(env) == {}


async def test_approval_expiring_while_waiting_for_a_lock_blocks_the_delete(env, monkeypatch):
    _register(env)
    approval = await _approved(env)
    record = lab_authoring.approvals().get(approval["id"])
    response = await _apply_during_lock_wait(
        env, monkeypatch, approval["id"], lambda: setattr(record, "expires_at", time.time() - 1),
    )
    assert (response.status_code, response.json()["reason"]) == (409, "approval_expired")
    assert env.teardown == [] and (env.labs / SOURCE).exists()


async def test_approval_expiring_during_the_authority_read_blocks_the_delete(env, monkeypatch):
    _register(env)
    approval = await _approved(env)
    record = lab_authoring.approvals().get(approval["id"])
    real = lab_authoring.lookup_pat

    async def slow(*args):
        record.expires_at = time.time() - 1
        return await real(*args)

    monkeypatch.setattr(lab_authoring, "lookup_pat", slow)
    response = await _apply(env, approval["id"])
    assert (response.status_code, response.json()["reason"]) == (409, "approval_expired")
    assert env.teardown == [] and (env.labs / SOURCE).exists()


async def test_unverifiable_authority_deletes_nothing_and_releases_the_transaction(env, monkeypatch):
    _register(env)
    approval = await _approved(env)
    real = lab_authoring.lookup_pat
    sessions = []

    async def unavailable(db, token_id):
        sessions.append(db)
        raise TimeoutError("database did not answer")

    monkeypatch.setattr(lab_authoring, "lookup_pat", unavailable)
    response = await _apply(env, approval["id"])
    assert (response.status_code, response.json()["reason"]) == (503, "authorization_unavailable"), response.text
    sessions[0].rollback.assert_awaited_once()
    _assert_nothing_deleted(env, approval["id"])
    # The locks were released and the approval is still good.
    monkeypatch.setattr(lab_authoring, "lookup_pat", real)
    assert (await _apply(env, approval["id"])).status_code == 200
