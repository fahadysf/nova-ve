"""#438: durable, reconnectable and cancellable start/stop operations."""

import asyncio
import json
import time
import uuid
from contextlib import asynccontextmanager
from types import SimpleNamespace

import pytest
import pytest_asyncio
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from sqlalchemy import create_engine, select, update
from sqlalchemy.orm import Session

from app.core.security import create_access_token
from app.database import get_db
from app.models.api_token import ApiToken
from app.models.lab import LabMeta
from app.models.lifecycle_operation import LifecycleOperationRecord as Record
from app.models.user import User
from app.routers import lab_operations, labs
from app.schemas.lab_operations import OperationRequest
from app.services import api_tokens, lifecycle_operations
from tests.test_lab_operations_api import BASE, LAB, LAB_UUID, STARTED, _node, _write_lab, env  # noqa: F401 - fixture

pytestmark = pytest.mark.asyncio

OPERATIONS = f"{BASE}/operations"
SESSION = "session-token-value"


class _AsyncSession:
    """The ORM calls the service makes, over a synchronous SQLite session."""

    def __init__(self, session: Session, database) -> None:
        self._session = session
        self._database = database
        self.add = session.add

    async def execute(self, statement):
        return self._session.execute(statement)

    async def commit(self):
        if self._database.fail_commits:
            self._session.rollback()
            raise ConnectionError("database unavailable")
        self._session.commit()

    async def rollback(self):
        self._session.rollback()

    async def refresh(self, row):
        self._session.refresh(row)


class _Database:
    def __init__(self, path) -> None:
        self.engine = create_engine(f"sqlite:///{path}")
        self.fail_commits = False
        for model in (User, ApiToken, LabMeta, Record):
            model.__table__.create(self.engine)

    @asynccontextmanager
    async def session(self):
        with Session(self.engine, expire_on_commit=False, autoflush=False) as session:
            yield _AsyncSession(session, self)

    async def dependency(self):
        async with self.session() as session:
            yield session

    def write(self, statement):
        with Session(self.engine) as session:
            session.execute(statement)
            session.commit()

    def rows(self) -> list[Record]:
        with Session(self.engine, expire_on_commit=False) as session:
            return list(session.scalars(select(Record)))


@pytest.fixture
def database(tmp_path):
    database = _Database(tmp_path / "operations.db")
    with Session(database.engine) as seed:
        for name, role, folder in (("alice", "admin", "/"), ("bob", "user", "/team"), ("eve", "user", "/other")):
            seed.add(User(
                username=name, email=f"{name}@example.test", name=name, role=role, folder=folder,
                session_token=f"{SESSION}-{name}", session_expires=int(time.time()) + 3600,
            ))
        seed.add(LabMeta(id=uuid.UUID(LAB_UUID), owner="bob", filename=LAB, path=f"/{LAB}", name="Exercise"))
        seed.commit()
    yield database
    database.engine.dispose()


@pytest.fixture
def service(database, monkeypatch):
    service = lifecycle_operations.LifecycleOperationService(database.session)
    monkeypatch.setattr(lifecycle_operations, "service", service)
    monkeypatch.setattr(lifecycle_operations, "_FINAL_WRITE_RETRY_SECONDS", 0)
    monkeypatch.setattr("app.services.lab_service.get_settings", labs.get_settings)
    return service


@pytest.fixture
def gate(env, monkeypatch):  # noqa: F811
    """Hold a node's start handler open until the test releases it."""
    control = SimpleNamespace(held=set(), entered={}, release={})
    original = labs.start_node

    def hold(node_id: int):
        control.held.add(node_id)
        control.entered[node_id] = asyncio.Event()
        control.release[node_id] = asyncio.Event()

    async def start_node(lab_path, node_id, *, current_user, db):
        if node_id in control.held:
            control.entered[node_id].set()
            await control.release[node_id].wait()
        return await original(lab_path, node_id, current_user=current_user, db=db)

    control.hold = hold
    monkeypatch.setattr(labs, "start_node", start_node)
    return control


def _cookies(name: str) -> dict:
    return {"Cookie": f"nova_session={SESSION}-{name}; nova_user={name}"}


@pytest_asyncio.fixture
async def client(env, database, service, monkeypatch):  # noqa: F811
    async def no_audit_database(*_args, **_kwargs):
        return None

    monkeypatch.setattr(api_tokens, "_record_failure", no_audit_database)
    application = FastAPI()
    application.include_router(lab_operations.history_router)
    application.add_exception_handler(labs.LabAccessDenied, labs.lab_access_denied_handler)
    application.dependency_overrides[get_db] = database.dependency
    async with AsyncClient(transport=ASGITransport(app=application), base_url="http://t",
                           headers=_cookies("alice")) as api:
        yield api
    for live in list(service._live.values()):
        if live.task is not None:
            live.task.cancel()
            await asyncio.gather(live.task, return_exceptions=True)


def _token(database, owner="bob", scopes=("nodes:run",), lab_prefix=None):
    raw, prefix, digest = api_tokens.generate_token()
    token_id = uuid.uuid4()
    with Session(database.engine) as session:
        session.add(ApiToken(
            id=token_id, user_username=owner, name="ci", prefix=prefix, token_digest=digest,
            scopes=list(scopes), lab_prefix=lab_prefix, created_at=int(time.time()),
            expires_at=int(time.time()) + 3600,
        ))
        session.commit()
    return SimpleNamespace(id=token_id, prefix=prefix, raw=raw,
                           headers={"Authorization": f"Bearer {raw}", "Cookie": ""})


async def _submit(client, key="key-1", operation="start", headers=None, path=OPERATIONS, **body):
    return await client.post(path, json={"operation": operation, **body},
                             headers={"Idempotency-Key": key, **(headers or {})})


async def _finished(client, operation_id, headers=None):
    response = await client.get(f"{OPERATIONS}/{operation_id}", params={"wait": 5}, headers=headers)
    assert response.status_code == 200, response.text
    assert response.json()["data"]["done"], response.text
    return response.json()["data"]


def _statuses(operation) -> list[str]:
    return [target["status"] for target in operation["targets"]]


# -- submission, history and reconnection ---------------------------------------


async def test_operation_runs_in_background_and_is_read_back(client, env, database, audit_events):
    env.registry.running.add((LAB_UUID, 1))
    env.failures[3] = "CPU quota exceeded for the lab owner."

    response = await _submit(client)

    assert response.status_code == 202, response.text
    accepted = response.json()
    assert accepted["replayed"] is False and accepted["data"]["state"] == "pending"
    done = await _finished(client, accepted["data"]["id"])
    assert done["state"] == "partial"
    assert (done["lab"], done["lab_id"], done["revision"], done["scope"], done["actor"]) == (
        f"/{LAB}", LAB_UUID, 7, "all", "alice")
    assert _statuses(done) == ["unchanged", "applied", "failed"]
    assert done["targets"][2]["code"] == "quota_exceeded"
    assert done["targets"][1]["state"] == "running"
    assert done["summary"] == {"targets": 3, "pending": 0, "running": 0, "applied": 1, "unchanged": 1,
                               "failed": 1, "cancelled": 0, "interrupted": 0}
    assert "identity" not in done["targets"][0]
    assert [call[:3] for call in env.calls] == [("start", LAB, node) for node in (1, 2, 3)]
    (row,) = database.rows()
    assert row.credential_kind == "session" and row.credential_proof is None
    assert SESSION not in json.dumps(row.targets) + str(row.__dict__)
    assert [event.event for event in audit_events] == ["operation.submitted", "operation.finished"]

    listed = (await client.get(OPERATIONS)).json()["data"]
    assert [item["id"] for item in listed["operations"]] == [row.id]
    assert "targets" not in listed["operations"][0] and listed["next_offset"] is None


async def test_lost_response_retry_replays_and_never_runs_twice(client, env, gate):
    gate.hold(1)
    first = (await _submit(client, node_ids=[2, 1])).json()["data"]

    while_running = await _submit(client, node_ids=[1, 2])
    assert while_running.status_code == 200 and while_running.json()["replayed"] is True
    assert while_running.json()["data"]["id"] == first["id"]

    gate.release[1].set()
    await _finished(client, first["id"])
    (env.settings.LABS_DIR / LAB).unlink()  # a retry replays even once the lab is gone
    afterwards = await _submit(client, node_ids=[1, 2])
    assert afterwards.json()["data"]["state"] == "succeeded"
    assert [call[2] for call in env.calls] == [1, 2]

    conflict = await _submit(client, operation="stop", node_ids=[1, 2])
    assert conflict.status_code == 409 and conflict.json()["reason"] == "idempotency_conflict"
    assert conflict.json()["data"] == {"operation_id": first["id"]}


async def test_concurrent_retries_create_one_operation(client, env, database):
    responses = await asyncio.gather(*(_submit(client, node_ids=[1]) for _ in range(5)))

    assert sorted(response.status_code for response in responses) == [200, 200, 200, 200, 202]
    assert len(database.rows()) == 1
    await _finished(client, responses[0].json()["data"]["id"])
    assert len(env.calls) == 1


@pytest.mark.parametrize("body, status, reason", [
    ({"node_ids": [9]}, 422, "unknown_nodes"),
    ({"expected_revision": 6}, 409, "revision_conflict"),
    ({"operation": "wipe"}, 422, None),
    ({"node_ids": []}, 422, None),
])
async def test_refused_submissions_record_and_run_nothing(client, env, database, body, status, reason):
    response = await _submit(client, **body)

    assert response.status_code == status, response.text
    assert response.json().get("reason") == reason
    assert database.rows() == [] and env.calls == []


async def test_idempotency_key_is_required(client, database):
    response = await client.post(OPERATIONS, json={"operation": "start"})

    assert response.status_code == 422 and database.rows() == []


async def test_empty_lab_succeeds_immediately(client):
    response = await _submit(client, path="/api/labs/empty.json/operations")

    assert response.json()["data"]["state"] == "succeeded" and response.json()["data"]["targets"] == []


async def test_history_is_private_to_the_account(client, database):
    mine = (await _submit(client, headers=_cookies("bob"), node_ids=[1])).json()["data"]
    await _finished(client, mine["id"], _cookies("bob"))
    theirs = (await _submit(client, node_ids=[2])).json()["data"]
    await _finished(client, theirs["id"])

    bob = (await client.get(OPERATIONS, headers=_cookies("bob"))).json()["data"]["operations"]
    admin = (await client.get(OPERATIONS)).json()["data"]["operations"]

    assert [item["id"] for item in bob] == [mine["id"]]
    assert {item["id"] for item in admin} == {mine["id"], theirs["id"]}
    hidden = await client.get(f"{OPERATIONS}/{theirs['id']}", headers=_cookies("bob"))
    assert hidden.status_code == 404
    refused = await client.post(f"{OPERATIONS}/{theirs['id']}/cancel", headers=_cookies("bob"))
    assert refused.status_code == 404
    outside = await client.get(OPERATIONS, headers=_cookies("eve"))
    assert outside.status_code == 403
    other_lab = await client.get(f"/api/labs/empty.json/operations/{theirs['id']}")
    assert other_lab.status_code == 404


async def test_token_reads_only_its_own_operations_and_stores_no_secret(client, database):
    first, second = _token(database), _token(database)
    made = (await _submit(client, headers=first.headers, node_ids=[1])).json()["data"]
    done = await _finished(client, made["id"], first.headers)

    assert done["credential_kind"] == "token" and done["credential_id"] == first.prefix
    assert first.raw not in str(database.rows()[0].__dict__)
    other = await client.get(f"{OPERATIONS}/{made['id']}", headers=second.headers)
    assert other.status_code == 404
    # The same key under another credential is that credential's own request.
    assert (await _submit(client, headers=second.headers, node_ids=[2])).status_code == 202
    account = await client.get(f"{OPERATIONS}/{made['id']}", headers=_cookies("bob"))
    assert account.status_code == 200


async def test_read_only_token_cannot_submit(client, database, env):
    reader = _token(database, scopes=("labs:read",))

    response = await _submit(client, headers=reader.headers)

    assert response.status_code == 403 and env.calls == []


async def test_direct_submission_rejects_lab_replaced_during_admission(
    service, database, env, monkeypatch,
):
    real_authorize = lifecycle_operations.authorize_target
    authorized = asyncio.Event()

    async def observe_authorization(*args):
        target = await real_authorize(*args)
        authorized.set()
        return target

    monkeypatch.setattr(lifecycle_operations, "authorize_target", observe_authorization)
    user = SimpleNamespace(username="bob", role="user")
    credential = lifecycle_operations.RunnerCredential("login", expires_at=int(time.time()) + 3600)
    async with database.session() as db:
        async with service._admission:
            submission = asyncio.create_task(service.submit(
                db, user, credential, LAB, OperationRequest(operation="start", node_ids=[1]), "replaced",
            ))
            await asyncio.wait_for(authorized.wait(), timeout=2)
            _write_lab(env.settings.LABS_DIR, LAB, str(uuid.uuid4()), {1: _node(1)})
        with pytest.raises(lifecycle_operations.OperationError) as refused:
            await submission

    assert refused.value.code == 403 and refused.value.reason == "access_denied"
    assert database.rows() == [] and env.calls == []


async def test_account_can_start_owned_lab_outside_its_configured_folder(client, database):
    database.write(update(User).where(User.username == "bob").values(folder="/elsewhere"))

    response = await _submit(client, headers=_cookies("bob"), node_ids=[1])

    assert response.status_code == 202, response.text
    done = await _finished(client, response.json()["data"]["id"], _cookies("bob"))
    assert done["state"] == "succeeded"


async def test_login_bearer_runs_under_the_account(client):
    bearer = {"Authorization": f"Bearer {create_access_token({'sub': 'bob'})}", "Cookie": ""}

    made = (await _submit(client, headers=bearer, node_ids=[1])).json()["data"]

    done = await _finished(client, made["id"], bearer)
    assert done["credential_kind"] == "login" and done["state"] == "succeeded"


# -- cancellation, revocation and stale targets ---------------------------------


async def test_cancel_finishes_the_node_in_flight_and_skips_the_rest(client, env, gate, audit_events):
    gate.hold(1)
    made = (await _submit(client)).json()["data"]
    await gate.entered[1].wait()

    cancelling = (await client.post(f"{OPERATIONS}/{made['id']}/cancel")).json()["data"]
    again = (await client.post(f"{OPERATIONS}/{made['id']}/cancel")).json()["data"]

    assert cancelling["state"] == again["state"] == "cancelling"
    assert _statuses(cancelling) == ["running", "cancelled", "cancelled"]
    gate.release[1].set()
    done = await _finished(client, made["id"])
    assert (done["state"], done["cancel_reason"]) == ("cancelled", "user_requested")
    assert _statuses(done) == ["applied", "cancelled", "cancelled"]
    assert [call[:3] for call in env.calls] == [("start", LAB, 1)]  # nothing was stopped on our behalf
    assert [e.event for e in audit_events].count("operation.cancel_requested") == 1


async def test_cancel_during_the_last_node_reports_what_happened(client, gate):
    gate.hold(1)
    made = (await _submit(client, node_ids=[1])).json()["data"]
    await gate.entered[1].wait()
    await client.post(f"{OPERATIONS}/{made['id']}/cancel")
    gate.release[1].set()

    done = await _finished(client, made["id"])

    assert done["state"] == "succeeded" and done["cancel_requested"] is True
    after = await client.post(f"{OPERATIONS}/{made['id']}/cancel")
    assert after.status_code == 200 and after.json()["data"]["state"] == "succeeded"


@pytest.mark.parametrize("change, reason", [
    (lambda token: update(ApiToken).where(ApiToken.id == token.id).values(revoked_at=1), "credential_revoked"),
    (lambda token: update(ApiToken).where(ApiToken.id == token.id).values(expires_at=1), "credential_revoked"),
    (lambda token: update(ApiToken).where(ApiToken.id == token.id).values(scopes=["labs:read"]),
     "authorization_lost"),
    (lambda token: update(ApiToken).where(ApiToken.id == token.id).values(lab_prefix="team/other.json"),
     "authorization_lost"),
    (lambda token: update(LabMeta).where(LabMeta.filename == LAB).values(owner="eve"),
     "authorization_lost"),
    (lambda token: update(User).where(User.username == "bob").values(expiration=1), "credential_revoked"),
])
async def test_token_authority_is_rechecked_before_each_node(client, env, database, gate, change, reason):
    token = _token(database)
    gate.hold(1)
    made = (await _submit(client, headers=token.headers)).json()["data"]
    await gate.entered[1].wait()
    database.write(change(token))
    gate.release[1].set()

    done = await _finished(client, made["id"], _cookies("alice"))

    assert (done["state"], done["cancel_reason"]) == ("cancelled", reason)
    assert _statuses(done) == ["applied", "cancelled", "cancelled"]
    assert len(env.calls) == 1


async def test_signing_out_stops_the_remaining_nodes(client, env, database, gate):
    gate.hold(1)
    made = (await _submit(client, headers=_cookies("bob"))).json()["data"]
    await gate.entered[1].wait()
    database.write(update(User).where(User.username == "bob").values(session_token=None))
    gate.release[1].set()

    done = await _finished(client, made["id"])

    assert done["cancel_reason"] == "credential_revoked" and len(env.calls) == 1


async def test_replaced_lab_stops_the_operation(client, env, gate):
    gate.hold(1)
    made = (await _submit(client)).json()["data"]
    await gate.entered[1].wait()
    _write_lab(env.settings.LABS_DIR, LAB, "another-lab", {1: _node(1), 2: _node(2), 3: _node(3)})
    gate.release[1].set()

    done = await _finished(client, made["id"])

    assert (done["state"], done["cancel_reason"]) == ("cancelled", "lab_changed")
    assert len(env.calls) == 1


async def test_changed_and_removed_nodes_are_not_started(client, env, gate):
    gate.hold(1)
    made = (await _submit(client)).json()["data"]
    await gate.entered[1].wait()
    _write_lab(env.settings.LABS_DIR, LAB, LAB_UUID, {1: _node(1), 3: _node(3, "Replacement")})
    gate.release[1].set()

    done = await _finished(client, made["id"])

    assert done["state"] == "partial"
    assert [target["code"] for target in done["targets"]] == [None, "node_missing", "node_changed"]
    assert len(env.calls) == 1


# -- bounds, failure and restart ------------------------------------------------


async def test_active_operations_are_bounded(client, gate, monkeypatch):
    monkeypatch.setattr(lifecycle_operations, "MAX_ACTIVE_PER_OWNER", 1)
    gate.hold(1)
    assert (await _submit(client, node_ids=[1])).status_code == 202

    refused = await _submit(client, key="key-2", node_ids=[2])

    assert refused.status_code == 429 and refused.json()["reason"] == "too_many_operations"
    assert refused.headers["Retry-After"] == "10"
    gate.release[1].set()


async def test_history_is_pruned_but_recent_keys_are_kept(client, database, monkeypatch):
    monkeypatch.setattr(lifecycle_operations, "MAX_RETAINED_PER_OWNER", 1)
    first = (await _submit(client, node_ids=[1])).json()["data"]
    await _finished(client, first["id"])

    refused = await _submit(client, key="key-2", node_ids=[2])
    assert refused.status_code == 429 and refused.json()["reason"] == "history_full"

    day_old = int(time.time()) - lifecycle_operations.MIN_KEY_LIFETIME_SECONDS - 5
    database.write(update(Record).values(finished_at=day_old))
    second = await _submit(client, key="key-2", node_ids=[2])
    assert second.status_code == 202
    assert [row.id for row in database.rows()] == [second.json()["data"]["id"]]


async def test_restart_marks_unfinished_work_interrupted_and_resumes_nothing(
        client, env, database, gate, monkeypatch):
    gate.hold(1)
    made = (await _submit(client)).json()["data"]
    await gate.entered[1].wait()
    restarted = lifecycle_operations.LifecycleOperationService(database.session)
    previous = lifecycle_operations.service

    assert await restarted.recover() == 1
    monkeypatch.setattr(lifecycle_operations, "service", restarted)
    done = await _finished(client, made["id"])

    assert (done["state"], done["cancel_reason"]) == ("interrupted", "restart")
    assert _statuses(done) == ["interrupted", "cancelled", "cancelled"]
    assert database.rows()[0].credential_proof is None
    assert (await _submit(client)).json()["replayed"] is True
    assert env.calls == []
    for live in list(previous._live.values()):
        live.task.cancel()
        await asyncio.gather(live.task, return_exceptions=True)


async def test_read_reconciles_an_orphan_without_the_startup_hook(client, database, gate, monkeypatch):
    gate.hold(1)
    made = (await _submit(client)).json()["data"]
    await gate.entered[1].wait()
    previous = lifecycle_operations.service
    monkeypatch.setattr(lifecycle_operations, "service",
                        lifecycle_operations.LifecycleOperationService(database.session))

    assert (await _finished(client, made["id"]))["state"] == "interrupted"
    for live in list(previous._live.values()):
        live.task.cancel()
        await asyncio.gather(live.task, return_exceptions=True)


async def test_shutdown_skips_pending_waits_for_in_flight_and_refuses_new_work(client, env, service, gate):
    gate.hold(1)
    made = (await _submit(client)).json()["data"]
    await gate.entered[1].wait()

    stopping = asyncio.create_task(service.shutdown(timeout=5))
    await asyncio.sleep(0.05)
    assert not stopping.done()
    refused = await _submit(client, key="key-2")
    assert refused.status_code == 503 and refused.json()["reason"] == "shutting_down"
    assert (await _submit(client)).json()["replayed"] is True
    gate.release[1].set()
    await stopping

    done = await _finished(client, made["id"])
    assert (done["state"], done["cancel_reason"]) == ("interrupted", "shutdown")
    assert _statuses(done) == ["applied", "cancelled", "cancelled"]


async def test_shutdown_deadline_records_the_node_in_flight_as_interrupted(client, service, database, gate):
    gate.hold(1)
    await _submit(client)
    await gate.entered[1].wait()

    await service.shutdown(timeout=0.01)

    (row,) = database.rows()
    assert row.state == "interrupted"
    assert [target["status"] for target in row.targets] == ["interrupted", "cancelled", "cancelled"]


async def test_nothing_runs_when_progress_cannot_be_recorded(client, env, database, service, monkeypatch):
    authority = service._authority

    async def database_goes_away(live):
        result = await authority(live)
        database.fail_commits = True
        return result

    monkeypatch.setattr(service, "_authority", database_goes_away)
    made = (await _submit(client)).json()["data"]
    while service._live:
        await asyncio.sleep(0.01)

    assert env.calls == []
    database.fail_commits = False
    done = await _finished(client, made["id"])
    assert done["state"] == "interrupted" and "running" not in _statuses(done)


async def test_unexpected_handler_error_does_not_hide_other_nodes(client, env):
    env.outcomes[1] = RuntimeError("secret internal detail")
    env.failures[2] = "x" * 2000

    done = await _finished(client, (await _submit(client)).json()["data"]["id"])

    assert done["state"] == "partial" and _statuses(done) == ["failed", "failed", "applied"]
    assert "secret" not in json.dumps(done)
    assert len(done["targets"][1]["message"]) == lab_operations.MAX_MESSAGE_CHARS


def test_migration_matches_the_model():
    from alembic.migration import MigrationContext
    from alembic.operations import Operations
    from importlib.util import module_from_spec, spec_from_file_location
    from pathlib import Path
    from sqlalchemy import inspect

    path = Path(__file__).resolve().parents[1] / "alembic/versions/c438f09e7a21_lifecycle_operations.py"
    spec = spec_from_file_location("lifecycle_migration", path)
    migration = module_from_spec(spec)
    spec.loader.exec_module(migration)
    engine = create_engine("sqlite://")
    with engine.begin() as connection:
        User.__table__.create(connection)
        with Operations.context(MigrationContext.configure(connection)):
            migration.upgrade()
            columns = {c["name"]: c["nullable"] for c in inspect(connection).get_columns(Record.__tablename__)}
            assert columns == {c.name: c.nullable for c in Record.__table__.columns}
            migration.downgrade()
        assert Record.__tablename__ not in inspect(connection).get_table_names()
