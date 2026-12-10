# Copyright (c) 2026 Fahad Yousuf <fahadysf@gmail.com>
# SPDX-License-Identifier: Apache-2.0

"""Assistant grants: in-memory credentials the lab assistant acts with (#560).

A grant is presented like a personal access token, so these tests drive the
application's own routes with it: every token check — scope, folder
restriction, account lifecycle and role — must hold for a grant unchanged,
while the account's own token list, limits and revocation never see it.
"""

import json
import logging
import re
import time
import uuid
from types import SimpleNamespace

import pytest
import pytest_asyncio
from httpx import ASGITransport, AsyncClient

from app.config import get_settings
from app.database import get_db
from app.main import app
from app.models.api_token import ApiToken
from app.models.lab import LabMeta
from app.models.user import User
from app.services import api_tokens
from app.services.lifecycle_operations import LifecycleOperationService, RunnerCredential
from app.services.node_runtime_service import NodeRuntimeService
from tests.api_token_fakes import (
    BASE_TIME,
    AsyncFacade,
    account,
    bearer,
    lab_document,
    rows,
    seed,
    session_cookies,
    token_engine,
    touch,
    user_row,
    with_session,
)

ALPHA = "/api/labs/lanes/alpha/lab.json"
BETA = "/api/labs/lanes/beta/lab.json"
SHARED = "/api/labs/Shared/public.json"
TOKENS = "/api/account/api-tokens"


def grant(username="alice", role="user", *, scopes=("labs:read",), lab_prefix=None, ttl_seconds=300, **kw):
    return api_tokens.issue_assistant_grant(
        account(username, role), scopes=scopes, lab_prefix=lab_prefix, ttl_seconds=ttl_seconds, **kw
    )


def seed_lab_account(engine, alice):
    seed(engine, alice, user_row("bob"))
    seed(engine, *(
        LabMeta(
            id=uuid.uuid5(uuid.NAMESPACE_URL, route), filename=route.removeprefix("/api/labs/"),
            path=route.removeprefix("/api/labs"), name=name, owner=owner,
        )
        for route, name, owner in ((ALPHA, "Alpha", "alice"), (BETA, "Beta", "bob"), (SHARED, "Public", "bob"))
    ))


def reason(response) -> str | None:
    detail = response.json().get("detail")
    return detail.get("reason") if isinstance(detail, dict) else None


@pytest.fixture(autouse=True)
def clock(monkeypatch):
    clock = SimpleNamespace(now=BASE_TIME)
    monkeypatch.setattr(time, "time", lambda: clock.now)
    return clock


@pytest.fixture(autouse=True)
def _isolated_registries():
    def clear():
        api_tokens._issuance_window.reset()
        api_tokens._grants.clear()
        api_tokens._grant_ids_by_digest.clear()

    clear()
    yield
    clear()


@pytest.fixture
def engine(tmp_path):
    engine = token_engine(tmp_path / "grants.db")
    yield engine
    engine.dispose()


@pytest.fixture
def db(engine):
    return lambda: AsyncFacade(engine)


@pytest.fixture
def labs(tmp_path, monkeypatch):
    settings = get_settings()
    for field, folder in (
        ("LABS_DIR", "labs"),
        ("IMAGES_DIR", "images"),
        ("TMP_DIR", "tmp"),
        ("TEMPLATES_DIR", "templates"),
        ("USER_TEMPLATES_DIR", "user-templates"),
        ("BASE_DATA_DIR", "data"),
    ):
        path = tmp_path / folder
        path.mkdir(exist_ok=True)
        monkeypatch.setattr(settings, field, path)
    for route, name in ((ALPHA, "Alpha"), (BETA, "Beta"), (SHARED, "Public")):
        path = settings.LABS_DIR / route.removeprefix("/api/labs/")
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({**lab_document(name), "id": str(uuid.uuid5(uuid.NAMESPACE_URL, route))}))
    monkeypatch.setattr(NodeRuntimeService, "enrich_node", lambda self, lab_id, node_id, node: dict(node))
    return settings.LABS_DIR


@pytest_asyncio.fixture
async def http(engine, labs, monkeypatch):
    monkeypatch.setitem(app.dependency_overrides, get_db, lambda: AsyncFacade(engine))
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as client:
        yield client


# ---------------------------------------------------------------------------
# Issuance
# ---------------------------------------------------------------------------


class TestIssuance:
    def test_a_grant_is_token_shaped_and_named_by_an_assistant_prefix(self):
        issued = grant(scopes=["console:config"], label="Turn 7")

        assert api_tokens.is_pat(issued.raw)
        assert re.fullmatch(r"assistant-[0-9a-f]{16}", issued.principal.prefix)
        assert issued.principal.credential_id == issued.principal.prefix
        assert issued.principal.name == "Turn 7"
        assert issued.principal.scopes == {"console:config", "labs:read"}
        assert issued.principal.expires_at == BASE_TIME + 300
        assert issued.raw not in repr(issued)

    def test_admin_is_dropped_unless_the_account_is_an_administrator(self):
        assert grant(role="user", scopes=["labs:read", "admin"]).principal.granted_scopes == {"labs:read"}
        assert "admin" in grant("root", "admin", scopes=["labs:read", "admin"]).principal.scopes
        with pytest.raises(api_tokens.ApiTokenError) as refused:
            grant(role="user", scopes=["admin"])
        assert refused.value.reason == "no_scope"

    @pytest.mark.parametrize(
        ("overrides", "why"),
        [
            ({"scopes": ["labs:everything"]}, "unknown_scope"),
            ({"scopes": []}, "unknown_scope"),
            ({"ttl_seconds": 9}, "invalid_ttl"),
            ({"ttl_seconds": 1801}, "invalid_ttl"),
            ({"ttl_seconds": 30.0}, "invalid_ttl"),
            ({"label": ""}, "invalid_name"),
            ({"label": "x" * 65}, "invalid_name"),
            ({"lab_prefix": "../escape"}, "invalid_lab_prefix"),
        ],
    )
    def test_an_invalid_request_is_refused(self, labs, overrides, why):
        with pytest.raises(api_tokens.ApiTokenError) as refused:
            grant(**overrides)
        assert refused.value.reason == why
        assert api_tokens._grants == {}

    def test_the_lab_prefix_is_normalized_like_a_token_restriction(self, labs):
        assert grant(lab_prefix="/lanes/alpha/").principal.lab_prefix == "lanes/alpha"

    def test_the_registry_is_bounded_and_ended_grants_make_room(self, monkeypatch):
        monkeypatch.setattr(api_tokens, "MAX_ASSISTANT_GRANTS", 3)
        issued = [grant() for _ in range(3)]

        with pytest.raises(api_tokens.ApiTokenError) as refused:
            grant()
        assert (refused.value.code, refused.value.reason) == (503, "assistant_grants_exhausted")

        api_tokens.revoke_assistant_grant(issued[0].principal.id)
        assert grant().principal.prefix not in {g.principal.prefix for g in issued}
        assert len(api_tokens._grants) == 3

    def test_an_ended_grant_is_forgotten_after_the_retention_window(self, clock):
        issued = grant(ttl_seconds=10)
        clock.now += 10 + api_tokens._ENDED_GRANT_RETENTION
        grant()

        assert issued.principal.id not in api_tokens._grants
        assert issued.principal.id not in api_tokens._grant_ids_by_digest.values()


# ---------------------------------------------------------------------------
# Authentication through the real routes
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
class TestAuthentication:
    async def test_a_grant_reads_a_lab_through_the_real_route_and_writes_no_row(self, http, engine):
        seed_lab_account(engine, user_row("alice"))
        issued = grant()

        response = await http.get(ALPHA, headers=bearer(issued.raw))

        assert response.status_code == 200, response.text
        assert response.json()["data"]["owner"] == "alice"
        assert rows(engine, ApiToken) == []

    async def test_an_unrestricted_grant_still_enforces_current_lab_ownership(self, http, engine):
        seed_lab_account(engine, user_row("alice", folder="/elsewhere"))
        headers = bearer(grant().raw)

        assert (await http.get(ALPHA, headers=headers)).status_code == 200
        assert (await http.get(BETA, headers=headers)).status_code == 403
        assert (await http.get(SHARED, headers=headers)).status_code == 200

    async def test_the_connection_check_names_the_grant_by_its_prefix(self, http, engine):
        seed_lab_account(engine, user_row("alice"))
        issued = grant()

        response = await http.get(f"{TOKENS}/connection", headers=bearer(issued.raw))

        assert response.status_code == 200, response.text
        token = response.json()["data"]["token"]
        assert (token["id"], token["prefix"]) == (str(issued.principal.id), issued.principal.prefix)

    async def test_a_read_grant_cannot_operate_nodes(self, http, engine):
        seed_lab_account(engine, user_row("alice"))
        issued = grant()

        response = await http.get(f"{ALPHA}/nodes/1/start", headers=bearer(issued.raw))

        assert (response.status_code, reason(response)) == (403, "insufficient_scope")

    async def test_a_restricted_grant_stays_inside_its_folder(self, http, engine):
        seed_lab_account(engine, user_row("alice"))
        issued = grant(lab_prefix="lanes/alpha")

        inside = await http.get(ALPHA, headers=bearer(issued.raw))
        outside = await http.get(BETA, headers=bearer(issued.raw))
        collection = await http.get("/api/folders/", headers=bearer(issued.raw))

        assert inside.status_code == 200, inside.text
        assert (outside.status_code, reason(outside)) == (403, "lab_prefix_restricted")
        assert (collection.status_code, reason(collection)) == (403, "lab_prefix_restricted")

    async def test_a_revoked_grant_is_refused_and_revocation_is_idempotent(self, http, engine):
        seed_lab_account(engine, user_row("alice"))
        issued = grant()
        assert (await http.get(ALPHA, headers=bearer(issued.raw))).status_code == 200

        api_tokens.revoke_assistant_grant(issued.principal.id)
        api_tokens.revoke_assistant_grant(issued.principal.id)
        api_tokens.revoke_assistant_grant(uuid.uuid4())

        response = await http.get(ALPHA, headers=bearer(issued.raw))
        assert response.status_code == 401
        assert response.headers["www-authenticate"] == 'Bearer error="invalid_token"'

    async def test_an_expired_grant_is_refused(self, http, engine, clock):
        seed_lab_account(engine, user_row("alice"))
        issued = grant(ttl_seconds=60)
        clock.now += 59
        assert (await http.get(ALPHA, headers=bearer(issued.raw))).status_code == 200

        clock.now += 1
        assert (await http.get(ALPHA, headers=bearer(issued.raw))).status_code == 401

    async def test_an_account_outside_its_lifecycle_has_no_usable_grant(self, http, engine):
        seed_lab_account(engine, user_row("alice"))
        issued = grant()
        touch(engine, User, "alice", expiration=BASE_TIME)

        assert (await http.get(ALPHA, headers=bearer(issued.raw))).status_code == 401

    async def test_a_role_downgrade_drops_admin_at_once(self, http, engine, db):
        seed(engine, user_row("root", "admin"))
        issued = grant("root", "admin", scopes=["labs:read", "admin"])
        before = await api_tokens.lookup_pat(db(), issued.principal.id)
        assert before.scopes == {"labs:read", "admin"}
        assert api_tokens.rest_access_denial(before, "GET", "/api/cluster/status") is None

        touch(engine, User, "root", role="user")

        refused = await http.get("/api/cluster/status", headers=bearer(issued.raw))
        assert (refused.status_code, reason(refused)) == (403, "insufficient_scope")
        current = await api_tokens.lookup_pat(db(), issued.principal.id)
        assert current.scopes == {"labs:read"}
        assert current.granted_scopes == {"labs:read", "admin"}

    async def test_lookup_by_id_follows_the_grant_like_a_token(self, engine, db):
        seed_lab_account(engine, user_row("alice"))
        issued = grant(lab_prefix=None)

        current = await api_tokens.lookup_pat(db(), issued.principal.id)
        assert (current.id, current.prefix, current.user.username) == (
            issued.principal.id, issued.principal.prefix, "alice",
        )

        api_tokens.revoke_assistant_grant(issued.principal.id)
        assert await api_tokens.lookup_pat(db(), issued.principal.id) is None

    async def test_a_background_operation_rechecks_a_grant_like_a_token(self, engine, db, labs):
        """Lifecycle operations keep only the credential's id and re-read it
        before each target; a grant must answer that re-read, then stop it."""
        seed_lab_account(engine, user_row("alice"))
        issued = grant(scopes=["nodes:run"])
        service = LifecycleOperationService(session_factory=db)
        credential = RunnerCredential("token", token_id=issued.principal.id, label=issued.principal.prefix)

        user, refusal = await service.authority(credential, "alice", "start", "lanes/alpha/lab.json")
        assert (user.username, refusal) == ("alice", None)

        api_tokens.revoke_assistant_grant(issued.principal.id)
        assert await service.authority(credential, "alice", "start", "lanes/alpha/lab.json") == (
            None, "credential_revoked",
        )


# ---------------------------------------------------------------------------
# Invisible to the account's token management
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
class TestAccountTokens:
    async def test_grants_are_not_listed_counted_or_revocable_from_the_account(self, http, engine, db):
        seed_lab_account(engine, with_session("alice", "user"))
        issued = [grant() for _ in range(api_tokens.MAX_ACTIVE_TOKENS_PER_USER + 1)]

        listed = await http.get(TOKENS, cookies=session_cookies("alice"))
        assert listed.status_code == 200, listed.text
        assert listed.json()["data"]["tokens"] == []
        assert await api_tokens.active_token_count(db(), "alice") == 0

        revoke = await http.delete(f"{TOKENS}/{issued[0].principal.id}", cookies=session_cookies("alice"))
        assert revoke.status_code == 404
        assert (await http.get(ALPHA, headers=bearer(issued[0].raw))).status_code == 200

        # Neither the active-token cap nor the creation rate limit moved.
        for _ in range(api_tokens.MAX_ISSUES_PER_WINDOW):
            await api_tokens.issue_token(
                db(), account("alice"), name="t", scopes=["labs:read"], expires_in_days=30
            )
        assert len(rows(engine, ApiToken)) == api_tokens.MAX_ISSUES_PER_WINDOW

    async def test_a_grant_cannot_reach_token_management(self, http, engine):
        seed_lab_account(engine, user_row("alice"))
        issued = grant(scopes=["labs:read", "labs:write", "nodes:run", "console:config"])

        response = await http.get(TOKENS, headers=bearer(issued.raw))

        assert (response.status_code, reason(response)) == (403, "session_required")


# ---------------------------------------------------------------------------
# The secret never leaks
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_the_secret_reaches_neither_logs_nor_the_audit_trail(http, engine, caplog, audit_events):
    seed_lab_account(engine, user_row("alice"))
    issued = grant()
    caplog.set_level(logging.DEBUG)

    assert (await http.get(ALPHA, headers=bearer(issued.raw))).status_code == 200
    api_tokens.revoke_assistant_grant(issued.principal.id)
    assert (await http.get(ALPHA, headers=bearer(issued.raw))).status_code == 401

    failures = [event for event in audit_events if event.event == "auth.token_failed"]
    assert [(e.target_id, e.detail["reason"], e.detail["owner"]) for e in failures] == [
        (issued.principal.prefix, "revoked", "alice"),
    ]
    trail = repr([event.__dict__ for event in audit_events])
    digest = api_tokens.digest_token(issued.raw)
    secret_part = issued.raw.removeprefix(api_tokens.PAT_PREFIX)
    for text in (caplog.text, trail):
        assert issued.raw not in text
        assert digest not in text
        assert secret_part[:12] not in text
