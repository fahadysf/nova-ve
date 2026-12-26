# Copyright (c) 2026 Fahad Yousuf <fahadysf@gmail.com>
# SPDX-License-Identifier: Apache-2.0

"""What a personal access token may do on the REST API (#438).

Two mechanisms share the work, and both are exercised here against the
application's own routes rather than stand-ins.

* **Authority.** A bearer credential that claims to be a token decides the
  request on its own: a browser session riding along can neither widen it
  nor rescue an invalid one. Sessions and login JWTs keep behaving as
  before.
* **Default deny.** A token reaches only the routes listed for its scope —
  an exact ``(method, route template)`` lookup — and a restricted token
  only labs inside its restriction. Some effects are a person's alone
  however scoped the token is: deleting, wiping (outside the approval
  flow), sharing, and every administrative write. The sweep at the end
  keeps all of that honest: every authenticated route is either classified
  or deliberately session-only, so a new route is denied to tokens until
  someone decides otherwise.
"""

import json
import time
import uuid
from types import SimpleNamespace

import pytest
import pytest_asyncio
from fastapi import Depends, FastAPI, Request
from fastapi.responses import JSONResponse
from fastapi.routing import APIRoute
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select
from sqlalchemy.orm import Session
from starlette.requests import Request as StarletteRequest

from app.config import get_settings
from app.core.security import create_access_token
from app.database import get_db
from app.dependencies import (
    get_current_admin,
    get_current_user,
    get_optional_user,
    matched_route_path,
    require_permitted_destination,
)
from app.main import app
from app.models.api_token import ApiToken
from app.models.lab import LabMeta
from app.models.user import User
from app.schemas.user import UserRead
from app.services import api_tokens
from app.services.auth_service import AuthService
from app.services.lab_service import LabService
from app.services.node_runtime_service import NodeRuntimeService
from tests.api_token_fakes import (
    BASE_TIME,
    AsyncFacade,
    account,
    bearer,
    seed,
    session_cookies,
    token_engine,
    touch,
    user_row,
    with_session,
    write_lab,
)

WRITE_METHODS = {"POST", "PUT", "PATCH", "DELETE"}
ALPHA = "/api/labs/lanes/alpha/lab.json"
AUTH_REASONS = {"insufficient_scope", "session_required", "route_not_permitted", "lab_prefix_restricted", "lab_access_denied"}


def token_id(engine, raw: str) -> uuid.UUID:
    with Session(engine) as session:
        row = session.scalars(select(ApiToken).where(ApiToken.token_digest == api_tokens.digest_token(raw))).one()
        return row.id


def restrict(engine, raw: str, lab_prefix) -> None:
    """Hand an issued token a restriction, as if it had been created with one."""
    touch(engine, ApiToken, token_id(engine, raw), lab_prefix=lab_prefix)


def auth_reason(response) -> str | None:
    """The policy's reason when the auth layer refused, else ``None``."""
    detail = response.json().get("detail") if response.headers.get("content-type", "").startswith("application/json") else None
    if isinstance(detail, dict) and detail.get("reason") in AUTH_REASONS:
        return detail["reason"]
    return None


async def mint(engine, username="alice", role="user", **overrides) -> str:
    """Issue a token directly; the account must already exist."""
    fields = {"name": "t", "scopes": ["labs:read"], "expires_in_days": 30}
    fields.update(overrides)
    _, raw = await api_tokens.issue_token(AsyncFacade(engine), account(username, role), **fields)
    return raw


@pytest.fixture(autouse=True)
def clock(monkeypatch):
    clock = SimpleNamespace(now=BASE_TIME)
    monkeypatch.setattr(time, "time", lambda: clock.now)
    return clock


@pytest.fixture(autouse=True)
def _isolated_issue_window():
    api_tokens._issuance_window.reset()
    yield
    api_tokens._issuance_window.reset()


@pytest.fixture
def engine(tmp_path):
    engine = token_engine(tmp_path / "auth.db")
    yield engine
    engine.dispose()


@pytest.fixture
def labs(tmp_path, monkeypatch):
    """A labs tree the application's own lab routes can read."""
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
    def id_for_path(filename):
        return uuid.uuid5(uuid.NAMESPACE_URL, filename)

    for relative, name in (
        ("top.json", "Top"),
        ("lanes/alpha/lab.json", "Alpha"),
        ("lanes/alpha/deep/lab.json", "Deep"),
        ("lanes/beta/lab.json", "Beta"),
        ("Shared/lab.json", "Shared"),
    ):
        path = write_lab(settings.LABS_DIR, relative, name)
        document = json.loads(path.read_text())
        document["id"] = str(id_for_path(relative))
        path.write_text(json.dumps(document))
    # A link inside one folder that leads to another folder's lab.
    (settings.LABS_DIR / "lanes/alpha/alias.json").symlink_to(settings.LABS_DIR / "lanes/beta/lab.json")

    owners = {
        "top.json": ("Top", "alice"),
        "lanes/alpha/lab.json": ("Alpha", "alice"),
        "lanes/alpha/deep/lab.json": ("Deep", "alice"),
        "lanes/beta/lab.json": ("Beta", "bob"),
        "lanes/alpha/routers.json": ("Routers", "alice"),
    }

    async def registered(self, filename):
        if filename in owners:
            name, owner = owners[filename]
            lab_id = uuid.UUID("33333333-3333-3333-3333-333333333333") if filename.endswith("/routers.json") else id_for_path(filename)
            return LabMeta(id=lab_id, filename=filename,
                           path="/" + filename, name=name, owner=owner)
        return None

    monkeypatch.setattr(LabService, "get_lab_by_filename", registered)
    monkeypatch.setattr(NodeRuntimeService, "enrich_node", lambda self, lab_id, node_id, node: dict(node))
    return settings.LABS_DIR


@pytest_asyncio.fixture
async def http(engine, labs, monkeypatch):
    """The real application, its database replaced and its user dependency
    left exactly as production runs it."""
    monkeypatch.setitem(app.dependency_overrides, get_db, lambda: AsyncFacade(engine))
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as client:
        yield client


# ---------------------------------------------------------------------------
# Which credential decides
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
class TestAuthority:
    async def test_an_anonymous_request_is_401(self, http):
        response = await http.get(ALPHA)

        assert response.status_code == 401
        assert response.json()["detail"]["message"].endswith("(90001).")

    async def test_a_read_token_reads_a_lab_through_the_real_route(self, http, engine):
        seed(engine, user_row("alice"))
        raw = await mint(engine)

        response = await http.get(ALPHA, headers=bearer(raw))

        assert response.status_code == 200, response.text
        assert response.json()["data"]["name"] == "Alpha"
        assert response.json()["data"]["owner"] == "alice"
        with Session(engine) as session:
            assert session.scalars(select(ApiToken)).one().last_used_at == BASE_TIME

    async def test_a_token_decides_even_beside_a_valid_administrator_session(self, http, engine):
        """The session is an administrator's; the token is a plain read
        token. The request is the token's: it reads as the token's account,
        and the start the session could have asked for is refused."""
        seed(engine, with_session("root", "admin"))
        seed(engine, user_row("alice"))
        raw = await mint(engine)
        cookies = session_cookies("root")

        read = await http.get(ALPHA, headers=bearer(raw), cookies=cookies)
        refused = await http.get(f"{ALPHA}/nodes/1/start", headers=bearer(raw), cookies=cookies)

        assert read.status_code == 200 and read.json()["data"]["owner"] == "alice"
        assert (refused.status_code, auth_reason(refused)) == (403, "insufficient_scope")

    @pytest.mark.parametrize("kind", ["malformed", "unknown", "expired", "revoked"])
    async def test_an_unusable_token_is_not_rescued_by_a_valid_session(self, http, engine, kind):
        seed(engine, with_session("root", "admin"))
        seed(engine, user_row("alice"))
        raw = await mint(engine)
        presented = raw
        if kind == "malformed":
            presented = raw[:-1]
        elif kind == "unknown":
            presented = api_tokens.generate_token()[0]
        elif kind == "expired":
            touch(engine, ApiToken, token_id(engine, raw), expires_at=BASE_TIME)
        else:
            await api_tokens.revoke_token(AsyncFacade(engine), "alice", token_id(engine, raw))

        response = await http.get(ALPHA, headers=bearer(presented), cookies=session_cookies("root"))

        assert response.status_code == 401, response.text
        assert response.headers["www-authenticate"] == 'Bearer error="invalid_token"'
        assert presented not in response.text

    async def test_the_session_is_never_consulted_once_a_token_is_claimed(self, http, engine, monkeypatch):
        seed(engine, with_session("root", "admin"))
        seed(engine, user_row("alice"))
        raw = await mint(engine)

        async def unexpected(self, token, username):
            raise AssertionError("a token claim must not fall back to the session")

        monkeypatch.setattr(AuthService, "validate_session", unexpected)

        accepted = await http.get(ALPHA, headers=bearer(raw), cookies=session_cookies("root"))
        refused = await http.get(ALPHA, headers=bearer("nova_pat_" + "z" * 43), cookies=session_cookies("root"))

        assert accepted.status_code == 200
        assert refused.status_code == 401

    async def test_a_browser_session_still_works_on_its_own(self, http, engine):
        seed(engine, with_session("root", "admin"))

        response = await http.get(ALPHA, cookies=session_cookies("root"))

        assert response.status_code == 200, response.text
        assert response.json()["data"]["owner"] == "alice"

    async def test_the_login_jwt_still_works_on_its_own(self, http, engine):
        seed(engine, user_row("alice"))

        response = await http.get("/api/auth/me", headers=bearer(create_access_token({"sub": "alice"})))

        assert response.status_code == 200, response.text
        assert response.json()["data"]["username"] == "alice"

    async def test_the_session_still_outranks_the_login_jwt(self, http, engine):
        """Unchanged from before tokens existed: cookie first, then JWT."""
        seed(engine, with_session("root", "admin"))
        seed(engine, user_row("alice"))

        response = await http.get(
            "/api/auth/me", cookies=session_cookies("root"), headers=bearer(create_access_token({"sub": "alice"}))
        )

        assert response.json()["data"]["username"] == "root"

    async def test_an_unusable_login_jwt_is_still_rescued_by_the_session(self, http, engine):
        seed(engine, with_session("root", "admin"))

        response = await http.get("/api/auth/me", cookies=session_cookies("root"), headers=bearer("not.a.jwt"))

        assert response.status_code == 200

    async def test_a_login_jwt_is_not_a_token_claim(self, http, engine):
        """The token rules — scopes, route list — govern tokens only."""
        seed(engine, user_row("alice"))
        jwt = bearer(create_access_token({"sub": "alice"}))

        assert (await http.get("/api/auth/me", headers=jwt)).status_code == 200
        assert (await http.get("/api/system/settings", headers=jwt)).status_code == 200


# ---------------------------------------------------------------------------
# What a handler can see
# ---------------------------------------------------------------------------


def probe_app() -> FastAPI:
    """A route that reports what the dependency left for its handler."""
    from app.request_context import RequestContextMiddleware

    probe = FastAPI()
    probe.add_middleware(RequestContextMiddleware)

    @probe.api_route("/api/probe", methods=["GET", "HEAD"], include_in_schema=False)
    async def handler(request: Request, user: UserRead = Depends(get_current_user)):
        principal = getattr(request.state, "api_token", None)
        return {
            "user": user.username,
            "token": None
            if principal is None
            else {
                "name": principal.name,
                "prefix": principal.prefix,
                "scopes": sorted(principal.scopes),
                "lab_prefix": principal.lab_prefix,
            },
            "credential": api_tokens.current_credential(),
        }

    return probe


@pytest.mark.asyncio
class TestHandlerView:
    async def test_the_handler_sees_the_principal_on_the_request_state(self, engine, monkeypatch):
        seed(engine, with_session("root", "admin"))
        seed(engine, user_row("alice"))
        raw = await mint(engine, scopes=["labs:write"], name="ci")
        scope = probe_app()
        monkeypatch.setitem(scope.dependency_overrides, get_db, lambda: AsyncFacade(engine))
        monkeypatch.setitem(api_tokens.REST_PAT_ROUTES, ("GET", "/api/probe"), None)

        async with AsyncClient(transport=ASGITransport(app=scope), base_url="http://t") as http:
            with_token = (await http.get("/api/probe", headers=bearer(raw))).json()
            with_session_cookies = (await http.get("/api/probe", cookies=session_cookies("root"))).json()

        assert with_token == {
            "user": "alice",
            "token": {
                "name": "ci",
                "prefix": raw[:21],
                "scopes": ["labs:read", "labs:write"],
                "lab_prefix": None,
            },
            # What the audit writer reads to name the credential.
            "credential": raw[:21],
        }
        assert with_session_cookies == {"user": "root", "token": None, "credential": None}

    async def test_an_unlisted_probe_route_refuses_every_token(self, engine, monkeypatch):
        seed(engine, user_row("root", "admin"))
        raw = await mint(engine, "root", "admin", scopes=list(api_tokens.SCOPES))
        scope = probe_app()
        monkeypatch.setitem(scope.dependency_overrides, get_db, lambda: AsyncFacade(engine))

        async with AsyncClient(transport=ASGITransport(app=scope), base_url="http://t") as http:
            response = await http.get("/api/probe", headers=bearer(raw))

        assert response.status_code == 403
        assert response.json()["detail"] == {
            "code": 403,
            "status": "forbidden",
            "message": "Personal access tokens cannot call this endpoint.",
            "reason": "route_not_permitted",
        }


    async def test_the_allowlist_is_exact_about_the_method(self, engine, monkeypatch):
        """The same route is open to a token's GET and closed to its HEAD:
        listing a method says nothing about the others."""
        seed(engine, user_row("alice"))
        raw = await mint(engine)
        scope = probe_app()
        monkeypatch.setitem(scope.dependency_overrides, get_db, lambda: AsyncFacade(engine))
        monkeypatch.setitem(api_tokens.REST_PAT_ROUTES, ("GET", "/api/probe"), None)

        async with AsyncClient(transport=ASGITransport(app=scope), base_url="http://t") as http:
            get = await http.get("/api/probe", headers=bearer(raw))
            head = await http.head("/api/probe", headers=bearer(raw))

        assert (get.status_code, head.status_code) == (200, 403)
        assert api_tokens.rest_access_denial(
            api_tokens.PatPrincipal(user=None, id=None, scopes=frozenset(api_tokens.SCOPES)),
            "HEAD",
            "/api/probe",
        ) == {
            "code": 403,
            "status": "forbidden",
            "message": "Personal access tokens cannot call this endpoint.",
            "reason": "route_not_permitted",
        }


class TestHandlerHelpers:
    def test_off_request_there_is_no_credential(self):
        assert api_tokens.current_credential() is None

    def test_matched_route_path_prefers_the_router_and_otherwise_reproduces_it(self):
        nodes = next(route for route in app.routes if getattr(route, "path", "") == "/api/labs/{lab_path:path}/nodes")
        scope = {"type": "http", "method": "GET", "path": "/api/labs/x/nodes", "headers": [], "query_string": b"", "app": app}

        assert matched_route_path(StarletteRequest(dict(scope, route=nodes))) == "/api/labs/{lab_path:path}/nodes"
        assert matched_route_path(StarletteRequest(scope)) == "/api/labs/{lab_path:path}/nodes"
        assert matched_route_path(StarletteRequest({"type": "http", "method": "GET", "path": "/nope", "headers": []})) is None

    def test_the_route_template_is_never_the_concrete_url(self):
        scope = {"type": "http", "method": "GET", "path": ALPHA + "/nodes", "headers": [], "query_string": b"", "app": app}

        assert matched_route_path(StarletteRequest(scope)) == "/api/labs/{lab_path:path}/nodes"

    def test_require_permitted_destination_binds_only_a_restricted_token(self):
        def request(principal):
            http_request = StarletteRequest({"type": "http", "method": "POST", "path": "/api/labs/build", "headers": [], "query_string": b""})
            if principal is not None:
                http_request.state.api_token = principal
            return http_request

        restricted = api_tokens.PatPrincipal(user=None, id=None, scopes=frozenset({"labs:write"}), lab_prefix="lanes/alpha")
        unrestricted = api_tokens.PatPrincipal(user=None, id=None, scopes=frozenset({"labs:write"}))

        require_permitted_destination(request(None), "anywhere/lab.json")
        require_permitted_destination(request(unrestricted), "anywhere/lab.json")
        require_permitted_destination(request(restricted), "lanes/alpha/new.json")
        with pytest.raises(Exception) as caught:
            require_permitted_destination(request(restricted), "lanes/beta/new.json")

        assert getattr(caught.value, "status_code", None) == 403
        assert caught.value.detail["reason"] == "lab_prefix_restricted"


# ---------------------------------------------------------------------------
# Default deny, by scope
# ---------------------------------------------------------------------------


@pytest.fixture
def no_handler(monkeypatch):
    """Fail the test if a refused request reaches the lab layer."""

    async def unexpected(*args, **kwargs):
        raise AssertionError("a refused request must not reach the handler")

    monkeypatch.setattr("app.routers.labs.cluster_service.require_state", unexpected)
    monkeypatch.setattr("app.routers.labs._read_lab_data", unexpected)
    return unexpected


@pytest.mark.asyncio
class TestRestAllowlist:
    async def test_a_read_token_is_refused_a_write_before_the_handler_runs(self, http, engine, no_handler):
        seed(engine, user_row("alice"))
        raw = await mint(engine)

        response = await http.get(f"{ALPHA}/nodes/1/start", headers=bearer(raw))

        assert response.status_code == 403
        assert response.json()["detail"] == {
            "code": 403,
            "status": "forbidden",
            "message": "Token lacks the required scope: nodes:run.",
            "reason": "insufficient_scope",
            "required_scope": "nodes:run",
        }

    async def test_an_acting_scope_carries_the_read_scope(self, http, engine):
        seed(engine, user_row("alice"))

        for scope in ("labs:write", "nodes:run", "console:config"):
            raw = await mint(engine, scopes=[scope], name=scope)
            assert (await http.get(ALPHA, headers=bearer(raw))).status_code == 200, scope

    async def test_the_admin_scope_reaches_admin_reads_only_while_the_account_is_an_administrator(self, http, engine):
        seed(engine, user_row("root", "admin"))
        admin = await mint(engine, "root", "admin", scopes=["admin"], name="admin")
        reader = await mint(engine, "root", "admin", name="reader")

        assert (await http.get("/api/manage/nodes", headers=bearer(admin))).status_code == 200
        assert auth_reason(await http.get("/api/manage/nodes", headers=bearer(reader))) == "insufficient_scope"

        touch(engine, User, "root", role="user")
        assert auth_reason(await http.get("/api/manage/nodes", headers=bearer(admin))) == "insufficient_scope"

    @pytest.mark.parametrize(
        "method, path, body",
        [
            ("PUT", "/api/system/settings", {"DISCOVERY_CADENCE_SECONDS": 30}),
            ("POST", "/api/users/", {"username": "x", "password": "long-enough", "email": "x@example.test", "name": "X"}),
            ("DELETE", "/api/users/someone", None),
            ("POST", "/api/cluster/enrollment", {"name": "h"}),
            ("POST", "/api/docker/images/pull", {"image": "nova-ve-lab/x:latest"}),
        ],
    )
    async def test_an_admin_token_is_read_only(self, http, engine, method, path, body):
        """Every administrative write is a person's, however the token is scoped."""
        seed(engine, user_row("root", "admin"))
        raw = await mint(engine, "root", "admin", scopes=list(api_tokens.SCOPES), name="everything")

        response = await http.request(method, path, json=body, headers=bearer(raw))

        assert (response.status_code, auth_reason(response)) == (403, "session_required"), response.text
        assert response.json()["detail"]["message"] == "This operation needs a signed-in session."

    @pytest.mark.parametrize(
        "method, path",
        [
            ("GET", "/api/auth/me"),
            ("GET", "/api/auth"),
            ("GET", "/api/system/settings"),
            ("GET", "/api/system/iourc"),
            ("POST", "/api/system/iourc"),
            ("POST", "/api/auth/register"),
            # The approval screen: a credential never decides its own wipe.
            ("GET", "/api/labs/_/wipe-approvals"),
            ("POST", "/api/labs/_/wipe-approvals/some-id/decision"),
            # #782: nor its own folder deletion.
            ("GET", "/api/folders/_/delete-approvals"),
            ("POST", "/api/folders/_/delete-approvals/some-id/decision"),
            # The config-restore approval screen is a person's too (#767).
            ("GET", "/api/labs/_/config-restore-approvals"),
            ("POST", "/api/labs/_/config-restore-approvals/some-id/decision"),
            # The lab assistant sends lab text to a model endpoint.
            ("GET", "/api/lab-assistant/status"),
            ("POST", "/api/lab-assistant/turns"),
            ("DELETE", "/api/lab-assistant/plans/some-id"),
            # #563: an Autonomous grant is the signed-in user's own opt-in; no token creates, reads or stops one.
            ("POST", "/api/lab-assistant/autonomy"),
            ("GET", "/api/lab-assistant/autonomy/abc123"),
            ("POST", "/api/lab-assistant/autonomy/abc123/stop"),
            ("GET", "/api/lab-assistant/autonomy/abc123/summary"),
        ],
    )
    async def test_session_only_routes_refuse_even_a_full_administrator_token(self, http, engine, method, path):
        seed(engine, user_row("root", "admin"))
        raw = await mint(engine, "root", "admin", scopes=list(api_tokens.SCOPES), name="everything")

        response = await http.request(method, path, headers=bearer(raw))

        assert (response.status_code, auth_reason(response)) == (403, "session_required"), response.text
        assert "signed-in session" in response.json()["detail"]["message"]

    @pytest.mark.parametrize(
        "method, path",
        sorted(
            (method, path.replace("{lab_path:path}", "top.json").replace("{folder_path:path}", "lanes").replace("{node_id}", "1").replace("{network_id}", "1").replace("{backup_name}", "20260101T000000Z-stopped.tar"))
            for method, path in api_tokens._INTERACTIVE_PAT_ROUTES
        ),
    )
    async def test_destructive_effects_are_a_persons_however_the_token_is_scoped(self, http, engine, labs, method, path):
        seed(engine, user_row("root", "admin"))
        raw = await mint(engine, "root", "admin", scopes=list(api_tokens.SCOPES), name="everything")
        before = sorted(str(file) for file in labs.rglob("*.json"))

        response = await http.request(method, path, json={}, headers=bearer(raw))

        assert (response.status_code, auth_reason(response)) == (403, "session_required"), f"{method} {path}: {response.text}"
        assert sorted(str(file) for file in labs.rglob("*.json")) == before

    async def test_start_and_stop_are_the_tokens_to_run(self, http, engine, monkeypatch):
        """The POST lifecycle routes are listed for ``nodes:run`` and are not
        among the effects reserved for a person. The runtime itself is not
        under test: the operation the handlers delegate to answers."""
        from app.routers import lab_operations

        reached = []

        async def single(operation, lab_path, node_id, body, timeout, user, db, **_guards):
            reached.append((operation, lab_path, user.username))
            return JSONResponse({"code": 200, "status": "success", "message": "reached"})

        async def bulk(operation, lab_path, node_ids, scope, user, db, timeout, **_guards):
            reached.append((operation, lab_path, user.username))
            return JSONResponse({"code": 200, "status": "success", "message": "reached"})

        monkeypatch.setattr(lab_operations, "_single", single)
        monkeypatch.setattr(lab_operations, "run_lifecycle", bulk)
        seed(engine, user_row("alice"))
        raw = await mint(engine, scopes=["nodes:run"], name="runner")

        for suffix in ("/nodes/1/stop", "/nodes/stop", "/nodes/1/start", "/nodes/start"):
            response = await http.post(f"/api/labs/top.json{suffix}", headers=bearer(raw))

            assert (response.status_code, response.json()["message"]) == (200, "reached"), (suffix, response.text)
        assert [(operation, lab, who) for operation, lab, who in reached] == [
            ("stop", "top.json", "alice"),
            ("stop", "top.json", "alice"),
            ("start", "top.json", "alice"),
            ("start", "top.json", "alice"),
        ]

        reached.clear()
        reader = await mint(engine, name="reader")
        assert auth_reason(await http.post("/api/labs/top.json/nodes/1/stop", headers=bearer(reader))) == "insufficient_scope"
        assert reached == []

    async def test_a_token_may_request_a_wipe_but_only_a_session_decides_it(self, http, engine, monkeypatch):
        """The approval flow in one breath: the token asks, a person decides.
        A session cookie on the same request would not change either answer."""
        from app.routers import lab_operations

        async def observed(runtime, lab_id, node_ids):
            return {node_id: {"state": "stopped"} for node_id in node_ids}

        monkeypatch.setattr(lab_operations, "_snapshot", observed)
        seed(engine, user_row("alice"))
        runner = await mint(engine, scopes=["nodes:run"], name="runner")

        requested = await http.post("/api/labs/top.json/nodes/wipe/approvals", json={"node_ids": [1]}, headers=bearer(runner))
        decided = await http.post("/api/labs/_/wipe-approvals/some-id/decision", json={"approve": True}, headers=bearer(runner))

        assert requested.status_code == 201, requested.text
        approval = requested.json()["data"]
        assert (approval["state"], approval["credential_name"], approval["actor"]) == ("pending", "runner", "alice")
        assert auth_reason(decided) == "session_required"

    async def test_a_token_requests_a_restore_but_only_a_session_decides_it(self, http, engine, monkeypatch):
        """#767 task 12a: the token's POST restore stores a pending approval —
        nothing is restored — and the queue and decision refuse the token."""
        from app.routers import lab_operations

        async def observed(runtime, lab_id, node_ids):
            return {node_id: {"state": "stopped"} for node_id in node_ids}

        def fake_review(self, lab_data, node_id, archive_name, acknowledge_mismatch=False):
            return {
                "current": {"kind": "disk", "identity": "virtioa.qcow2"},
                "archive": {
                    "name": archive_name, "manifest_sha256": "b" * 64,
                    "template": "docker", "image": None, "method": "stopped-clean",
                    "consistency": "stopped-clean", "captured_at": "2026-01-01T00:00:00Z",
                },
                "mismatches": [], "warnings": [],
                "effects": {"requires_stopped": True, "downtime": "d", "summary": "s"},
                "counts": {"create": 0, "replace": 0, "unchanged": 0, "disk_only": 0},
                "files": [],
                "acknowledgement_required": False, "acknowledged": False,
                "executable": True, "review_digest": "c" * 64,
            }

        reached = []

        def fake_restore(self, lab_data, node_id, archive_name, review_digest,
                         acknowledge_mismatch=False, **kwargs):
            reached.append((node_id, archive_name, review_digest))
            return {"outcome": "restored"}

        monkeypatch.setattr(lab_operations, "_snapshot", observed)
        monkeypatch.setattr(
            "app.services.node_runtime_service.NodeRuntimeService.review_config_backup_restore", fake_review)
        monkeypatch.setattr(
            "app.services.node_runtime_service.NodeRuntimeService.restore_config_backup", fake_restore)
        monkeypatch.setattr(
            "app.routers.lab_config_restore_approvals._recipe_canonical",
            lambda node: {"notes": "recipe", "files": [{"path": "/config/config.boot", "optional": False}]})
        seed(engine, user_row("alice"))
        token = await mint(engine, scopes=["console:config"], name="cfgbot")
        url = "/api/labs/top.json/nodes/1/config-backups/20260101T000000Z-stopped.tar"

        requested = await http.post(f"{url}/restore", json={}, headers=bearer(token))
        listed = await http.get("/api/labs/_/config-restore-approvals", headers=bearer(token))
        decided = await http.post(
            "/api/labs/_/config-restore-approvals/some-id/decision",
            json={"approve": True}, headers=bearer(token))

        assert requested.status_code == 201, requested.text
        approval = requested.json()["data"]
        assert (approval["state"], approval["operation"], approval["actor"]) == ("pending", "config_restore", "alice")
        assert approval["review_digest"] == "c" * 64
        assert reached == []
        assert (listed.status_code, auth_reason(listed)) == (403, "session_required")
        assert (decided.status_code, auth_reason(decided)) == (403, "session_required")

    async def test_a_tokens_nvram_restore_is_decided_by_the_account_and_applied_once(
        self, http, engine, labs, monkeypatch
    ):
        """#796 task 12: the token's POST restore computes the review and stores
        a pending approval; the account's session decides; only the requesting
        token applies it, once, and a repeat call replays the outcome."""
        from app.config import get_settings
        from app.services.runtime.iol import IolLauncher

        settings = get_settings()
        lab_file = settings.LABS_DIR / "top.json"
        document = json.loads(lab_file.read_text())
        lab_id = document["id"]
        document["nodes"]["1"] = {
            "id": 1, "name": "iol-1", "type": "iol", "template": "iol",
            "image": "i86bi-linux-l3", "console": "telnet", "ram": 1024,
            "ethernet": 4, "interfaces": [], "extras": {"nvram": 1024},
        }
        lab_file.write_text(json.dumps(document))
        work_dir = settings.TMP_DIR / lab_id / "1"
        work_dir.mkdir(parents=True, exist_ok=True)
        application_id = IolLauncher.application_id(lab_id, 1, set())
        (work_dir / f"nvram_{application_id:05d}").write_bytes(b"initial-config")

        async def observed(runtime, lab_id_arg, node_ids):
            return {node_id: {"state": "stopped"} for node_id in node_ids}

        reached = []

        def fake_restore(
            self, lab_data, node_id, name, review_digest, acknowledge_mismatch=False
        ):
            reached.append((node_id, name, review_digest, acknowledge_mismatch))
            return {
                "outcome": "selected",
                "active": {"name": name, "sha256": "d" * 64, "active": True},
                "next_boot": "Saved",
            }

        monkeypatch.setattr("app.routers.lab_operations._snapshot", observed)
        monkeypatch.setattr(
            NodeRuntimeService, "restore_nvram_recovery_point", fake_restore
        )
        point = NodeRuntimeService().capture_nvram_recovery_point(document, 1, "base")["name"]
        review = NodeRuntimeService().review_nvram_recovery_restore(document, 1, point)
        seed(engine, with_session("alice", "user"))
        token = await mint(engine, scopes=["console:config"], name="nvrambot")
        url = f"/api/labs/top.json/nodes/1/nvram-recovery-points/{point}"

        requested = await http.post(f"{url}/restore", json={}, headers=bearer(token))
        with_digest = await http.post(
            f"{url}/restore", json={"review_digest": "c" * 64}, headers=bearer(token)
        )

        for response in (requested, with_digest):
            assert response.status_code == 202, response.text
            approval = response.json()["data"]
            assert (approval["state"], approval["operation"]) == ("pending", "nvram_restore")
            assert approval["review_digest"] == review["review_digest"]
        assert reached == []
        listed = await http.get("/api/labs/_/config-restore-approvals", headers=bearer(token))
        assert (listed.status_code, auth_reason(listed)) == (403, "session_required")

        approval = requested.json()["data"]
        decided = await http.post(
            f"/api/labs/_/config-restore-approvals/{approval['id']}/decision",
            json={"approve": True}, cookies=session_cookies("alice"))
        applied = await http.post(
            f"{url}/apply-restore", json={"approval_id": approval["id"]}, headers=bearer(token))
        replayed = await http.post(
            f"{url}/apply-restore", json={"approval_id": approval["id"]}, headers=bearer(token))
        by_session = await http.post(
            f"{url}/apply-restore", json={"approval_id": approval["id"]},
            cookies=session_cookies("alice"))

        assert (decided.status_code, decided.json()["data"]["state"]) == (200, "approved")
        assert (applied.status_code, applied.json()["replayed"]) == (200, False)
        assert applied.json()["data"]["outcome"] == "selected"
        assert (replayed.status_code, replayed.json()["replayed"]) == (200, True)
        assert reached == [(1, point, review["review_digest"], False)]
        assert (by_session.status_code, by_session.json()["reason"]) == (403, "credential_required")

    async def test_a_token_applies_its_approved_restore_end_to_end(self, http, engine, monkeypatch):
        """#767 task 12b: request → approve (the account's session) → apply
        (the requesting token) runs exactly once and replays; a session cannot
        apply, and a token without ``console:config`` is refused at the door."""
        from app.routers import lab_operations

        async def observed(runtime, lab_id, node_ids):
            return {node_id: {"state": "stopped"} for node_id in node_ids}

        def fake_review(self, lab_data, node_id, archive_name, acknowledge_mismatch=False):
            return {
                "current": {"kind": "disk", "identity": "virtioa.qcow2"},
                "archive": {
                    "name": archive_name, "manifest_sha256": "b" * 64,
                    "template": "docker", "image": None, "method": "stopped-clean",
                    "consistency": "stopped-clean", "captured_at": "2026-01-01T00:00:00Z",
                },
                "mismatches": [], "warnings": [],
                "effects": {"requires_stopped": True, "downtime": "d", "summary": "s"},
                "counts": {"create": 0, "replace": 0, "unchanged": 0, "disk_only": 0},
                "files": [],
                "acknowledgement_required": False, "acknowledged": False,
                "executable": True, "review_digest": "c" * 64,
            }

        reached = []

        def fake_restore(self, lab_data, node_id, archive_name, review_digest,
                         acknowledge_mismatch=False, **kwargs):
            reached.append((node_id, archive_name, review_digest, acknowledge_mismatch))
            return {"archive": {"name": archive_name, "manifest_sha256": "b" * 64},
                    "review_digest": review_digest, "counts": {}, "outcome": "restored"}

        monkeypatch.setattr(lab_operations, "_snapshot", observed)
        monkeypatch.setattr(
            "app.services.node_runtime_service.NodeRuntimeService.review_config_backup_restore", fake_review)
        monkeypatch.setattr(
            "app.services.node_runtime_service.NodeRuntimeService.restore_config_backup", fake_restore)
        monkeypatch.setattr(
            "app.routers.lab_config_restore_approvals._recipe_canonical",
            lambda node: {"notes": "recipe", "files": [{"path": "/config/config.boot", "optional": False}]})
        seed(engine, with_session("alice", "user"))
        token = await mint(engine, scopes=["console:config"], name="cfgbot")
        reader = await mint(engine, scopes=["labs:read"], name="reader")
        url = "/api/labs/top.json/nodes/1/config-backups/20260101T000000Z-stopped.tar"
        apply_url = f"{url}/apply-restore"

        requested = await http.post(f"{url}/restore", json={}, headers=bearer(token))
        approval = requested.json()["data"]
        decided = await http.post(
            f"/api/labs/_/config-restore-approvals/{approval['id']}/decision",
            json={"approve": True}, cookies=session_cookies("alice"))
        applied = await http.post(apply_url, json={"approval_id": approval["id"]}, headers=bearer(token))
        replayed = await http.post(apply_url, json={"approval_id": approval["id"]}, headers=bearer(token))
        by_session = await http.post(
            apply_url, json={"approval_id": approval["id"]}, cookies=session_cookies("alice"))
        by_reader = await http.post(apply_url, json={"approval_id": approval["id"]}, headers=bearer(reader))

        assert requested.status_code == 201, requested.text
        assert (decided.status_code, decided.json()["data"]["state"]) == (200, "approved")
        assert (applied.status_code, applied.json()["replayed"]) == (200, False)
        assert applied.json()["approval_id"] == approval["id"]
        assert applied.json()["data"]["outcome"] == "restored"
        assert (replayed.status_code, replayed.json()["replayed"]) == (200, True)
        assert reached == [(1, "20260101T000000Z-stopped.tar", "c" * 64, False)]
        assert (by_session.status_code, by_session.json()["reason"]) == (403, "credential_required")
        assert (by_reader.status_code, auth_reason(by_reader)) == (403, "insufficient_scope")

    async def test_an_unknown_route_is_a_plain_404_not_a_token_error(self, http, engine):
        seed(engine, user_row("alice"))
        raw = await mint(engine)

        response = await http.get("/api/does-not-exist", headers=bearer(raw))

        assert response.status_code == 404
        assert "detail" not in response.json() or "reason" not in response.json()["detail"]


# ---------------------------------------------------------------------------
# Default deny, by folder or lab restriction
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
class TestLabPrefix:
    @pytest.mark.parametrize(
        "lab, status",
        [
            ("lanes/alpha/lab.json", 200),
            ("lanes/alpha/deep/lab.json", 200),
            # Not canonical, but unambiguous and inside.
            ("%2Flanes%2Falpha%2F%2Flab.json", 200),
            ("%5Clanes%5Calpha%5Clab.json", 200),
            ("lanes/alpha/%2E/lab.json", 200),
            # Outside, or naming nothing comparable.
            ("lanes/beta/lab.json", 403),
            ("lanes/alpha2/lab.json", 403),
            ("lanes/alpha/%2E%2E/beta/lab.json", 403),
            ("top.json", 403),
            ("Shared/lab.json", 403),
        ],
    )
    async def test_a_folder_restriction_covers_exactly_its_subtree(self, http, engine, lab, status):
        seed(engine, user_row("alice"))
        raw = await mint(engine, name="lanes")
        restrict(engine, raw, "lanes/alpha")

        response = await http.get(f"/api/labs/{lab}", headers=bearer(raw))

        assert response.status_code == status, response.text
        if status == 403:
            assert auth_reason(response) == "lab_prefix_restricted"
            # The refusal does not echo what the token is restricted to.
            assert "lanes/alpha" not in response.text

    async def test_a_single_lab_restriction_names_one_lab(self, http, engine):
        seed(engine, user_row("alice"))
        raw = await mint(engine, name="one")
        restrict(engine, raw, "lanes/alpha/lab.json")

        inside = await http.get(ALPHA, headers=bearer(raw))
        outside = await http.get("/api/labs/lanes/alpha/deep/lab.json", headers=bearer(raw))

        assert inside.status_code == 200
        assert auth_reason(outside) == "lab_prefix_restricted"

    @pytest.mark.parametrize(
        "method, suffix, body, scope",
        [
            ("GET", "/nodes/1/start", None, "nodes:run"),
            ("PUT", "/layout", {"nodes": {}, "networks": {}}, "labs:write"),
            ("GET", "/nodes/1/logs", None, "console:config"),
        ],
    )
    async def test_the_restriction_covers_every_lab_route_including_writes(
        self, http, engine, no_handler, method, suffix, body, scope
    ):
        seed(engine, user_row("alice"))
        raw = await mint(engine, scopes=[scope], name="scoped")
        restrict(engine, raw, "lanes/alpha")

        response = await http.request(method, f"/api/labs/lanes/beta/lab.json{suffix}", json=body, headers=bearer(raw))

        assert auth_reason(response) == "lab_prefix_restricted"

    async def test_the_restriction_can_name_the_shared_space(self, http, engine):
        seed(engine, user_row("alice"))
        raw = await mint(engine, name="shared")
        restrict(engine, raw, "Shared")

        inside = await http.get("/api/labs/Shared/lab.json", headers=bearer(raw))
        outside = await http.get(ALPHA, headers=bearer(raw))

        assert inside.status_code == 200
        assert auth_reason(outside) == "lab_prefix_restricted"

    async def test_the_restriction_and_lab_ownership_both_apply(self, http, engine):
        """Token prefix and ownership are independently required."""
        seed(engine, with_session("alice", "user", folder="lanes/beta"))
        unrestricted = await mint(engine, name="unrestricted")
        _, restricted = await api_tokens.issue_token(
            AsyncFacade(engine), account("alice", folder="lanes/beta"), name="restricted",
            scopes=["labs:read"], expires_in_days=30, lab_prefix="lanes/alpha/deep",
        )

        own = await http.get(ALPHA, headers=bearer(unrestricted))
        foreign = await http.get("/api/labs/lanes/beta/lab.json", headers=bearer(unrestricted))
        deep = await http.get("/api/labs/lanes/alpha/deep/lab.json", headers=bearer(restricted))
        shallow = await http.get(ALPHA, headers=bearer(restricted))

        assert own.status_code == 200
        assert foreign.status_code == 403
        assert deep.status_code == 200
        assert auth_reason(shallow) == "lab_prefix_restricted"

    async def test_the_ownership_policy_keeps_its_response_shape_for_sessions(self, http, engine):
        """Tokens are refused by the auth layer; the session path through the
        lab routes' own guard is exactly what it was."""
        seed(engine, with_session("scoped", "user", folder="lanes/alpha"))

        response = await http.get("/api/labs/lanes/beta/lab.json", cookies=session_cookies("scoped"))

        assert (response.status_code, response.json()) == (403, {"code": 403, "status": "fail", "message": "Access denied."})

    @pytest.mark.parametrize("restricted", [False, True])
    async def test_a_symlinked_lab_is_not_reachable(self, http, engine, labs, restricted):
        """Token and session routes both refuse noncanonical lab files."""
        seed(engine, with_session("root", "admin"))
        seed(engine, user_row("alice"))
        raw = await mint(engine, name="link")
        if restricted:
            restrict(engine, raw, "lanes/alpha")
        assert (labs / "lanes/alpha/alias.json").is_symlink()

        with_token = await http.get("/api/labs/lanes/alpha/alias.json", headers=bearer(raw))
        with_session_cookies = await http.get("/api/labs/lanes/alpha/alias.json", cookies=session_cookies("root"))

        assert auth_reason(with_token) == ("lab_prefix_restricted" if restricted else "lab_access_denied")
        assert with_session_cookies.status_code == 403

    @pytest.mark.parametrize(
        "method, template",
        [
            ("GET", "/api/folders/"),
            ("GET", "/api/folders/{folder_path:path}"),
            ("GET", "/api/manage/labs"),
            ("POST", "/api/folders/"),
            ("DELETE", "/api/folders/{folder_path:path}"),
            ("PUT", "/api/folders/{folder_path:path}"),
            ("PUT", "/api/folders/_/{folder_path:path}/owner"),
            ("PUT", "/api/labs/_/{lab_path:path}/owner"),
            ("POST", "/api/folders/_/{folder_path:path}/delete-approvals"),
            ("GET", "/api/folders/_/{folder_path:path}/delete-approvals/{approval_id}"),
            ("POST", "/api/folders/_/{folder_path:path}/delete"),
        ],
    )
    async def test_a_restricted_token_cannot_list_or_change_collections(self, http, engine, method, template):
        seed(engine, user_row("alice"))
        raw = await mint(engine, scopes=["labs:read", "labs:write"], name="collections")
        restrict(engine, raw, "lanes/alpha")

        url = template.replace("{folder_path:path}", "lanes/alpha/deep").replace("{lab_path:path}", "lanes/alpha/lab.json")
        url = url.replace("{approval_id}", "some-id")
        response = await http.request(method, url, json={"path": "lanes/alpha", "owner": "alice"}, headers=bearer(raw))

        # Whole-folder operations that are a person's say so; the rest are
        # refused because a restriction cannot narrow a collection.
        expected = "session_required" if (method, template) in api_tokens._INTERACTIVE_PAT_ROUTES else "lab_prefix_restricted"
        assert (response.status_code, auth_reason(response)) == (403, expected), response.text

    @pytest.mark.parametrize("path", ["/api/folders/", "/api/folders/lanes", "/api/manage/labs"])
    async def test_an_unrestricted_token_still_lists_what_its_account_can_open(self, http, engine, path):
        seed(engine, user_row("alice"))
        raw = await mint(engine, name="collections")

        response = await http.get(path, headers=bearer(raw))

        assert response.status_code == 200, response.text

    async def test_a_restricted_token_has_no_administrative_reach(self, http, engine):
        seed(engine, user_row("root", "admin"))
        raw = await mint(engine, "root", "admin", scopes=["admin", "labs:read"], name="narrow-admin")
        restrict(engine, raw, "lanes/alpha")

        inside = await http.get(ALPHA, headers=bearer(raw))
        admin = await http.get("/api/manage/nodes", headers=bearer(raw))

        assert inside.status_code == 200
        assert auth_reason(admin) == "lab_prefix_restricted"

    async def test_moving_a_lab_out_of_the_restriction_is_refused_at_the_source(self, http, engine, labs):
        seed(engine, user_row("alice"))
        raw = await mint(engine, scopes=["labs:write"], name="mover")
        restrict(engine, raw, "lanes/alpha")

        response = await http.post("/api/labs/_/lanes/beta/lab.json/move", json={"target_folder": "lanes/alpha"}, headers=bearer(raw))

        assert auth_reason(response) == "lab_prefix_restricted"
        assert (labs / "lanes/beta/lab.json").exists()


# ---------------------------------------------------------------------------
# The route list stays honest
# ---------------------------------------------------------------------------


def _guarded(dependant, target) -> bool:
    """Whether resolving ``dependant`` resolves ``target``."""
    if any(dependency.call is target for dependency in dependant.dependencies):
        return True
    return any(_guarded(dependency, target) for dependency in dependant.dependencies)


def _authenticated(dependant) -> bool:
    # ``get_optional_user`` calls ``get_current_user`` in its own body rather
    # than through Depends, so it is named here too.
    return any(_guarded(dependant, target) for target in (get_current_user, get_optional_user))


def _keys(predicate) -> set[tuple[str, str]]:
    return {
        (method, route.path)
        for route in app.routes
        if isinstance(route, APIRoute) and predicate(route.dependant)
        for method in route.methods - {"HEAD"}
    }


class TestRouteList:
    def test_every_authenticated_route_is_classified(self):
        """A route behind the auth dependency that is in neither list would
        be refused to every token by default — safe, but it must be a
        decision, not an oversight."""
        authenticated = _keys(_authenticated)
        persons_only = {key for key in authenticated if api_tokens.is_session_only(*key)}

        assert len(authenticated) > 100
        assert authenticated == set(api_tokens.REST_PAT_ROUTES) | persons_only
        # Every explicitly listed session-only route really is authenticated.
        assert set(api_tokens.REST_SESSION_ONLY_ROUTES) <= authenticated

    def test_no_token_reachable_route_is_also_session_only(self):
        assert not set(api_tokens.REST_PAT_ROUTES) & set(api_tokens.REST_SESSION_ONLY_ROUTES)
        assert not any(api_tokens.is_session_only(*key) for key in api_tokens.REST_PAT_ROUTES)

    def test_every_listed_route_exists_exactly_as_written(self):
        """The lookup is an exact string match, so a typo is a silent
        refusal: nothing may be listed that the application does not serve."""
        served = {(method, route.path) for route in app.routes if isinstance(route, APIRoute) for method in route.methods - {"HEAD"}}

        assert set(api_tokens.REST_PAT_ROUTES) <= served
        assert set(api_tokens.REST_SESSION_ONLY_ROUTES) <= served
        assert set(api_tokens.REST_PREFIX_BLOCKED_ROUTES) <= served
        assert set(api_tokens._INTERACTIVE_PAT_ROUTES) <= served
        assert set(api_tokens._INTERACTIVE_PAT_ROUTES) <= set(api_tokens.REST_PAT_ROUTES)

    def test_the_connection_check_is_the_only_route_any_token_may_call(self):
        unscoped = {key for key, scope in api_tokens.REST_PAT_ROUTES.items() if scope is None}

        assert unscoped == {("GET", "/api/account/api-tokens/connection")}

    def test_every_admin_guarded_route_needs_the_admin_scope(self):
        admin_guarded = _keys(lambda dependant: _guarded(dependant, get_current_admin))

        assert len(admin_guarded) > 20
        assert {api_tokens.REST_PAT_ROUTES.get(key) for key in admin_guarded} == {api_tokens.SCOPE_ADMIN}

    def test_a_write_method_never_needs_only_the_read_scope(self):
        writers = {key for key in api_tokens.REST_PAT_ROUTES if key[0] in WRITE_METHODS}

        assert len(writers) > 40
        assert all(api_tokens.REST_PAT_ROUTES[key] not in (None, api_tokens.SCOPE_LABS_READ) for key in writers)

    def test_reads_are_never_grouped_with_a_write_scope(self):
        reads = {key for key in api_tokens.REST_PAT_ROUTES if key[0] == "GET"}
        write_reviews = {key for key in reads if api_tokens.REST_PAT_ROUTES[key] == api_tokens.SCOPE_LABS_WRITE}

        assert write_reviews == {
            ("GET", "/api/labs/{lab_path:path}/delete-approvals/{approval_id}"),
            ("GET", "/api/folders/_/{folder_path:path}/delete-approvals/{approval_id}"),
        }

    def test_token_management_is_session_only_including_for_administrators(self):
        management = {key for key in api_tokens.REST_SESSION_ONLY_ROUTES if key[1].startswith("/api/account/api-tokens")}

        assert management == {
            ("GET", "/api/account/api-tokens"),
            ("POST", "/api/account/api-tokens"),
            ("DELETE", "/api/account/api-tokens/{token_id}"),
        }

    def test_every_form_of_wipe_is_a_persons(self):
        """The legacy GET, its POST alias, the bulk form and the lab-wide one."""
        wipes = {key for key in api_tokens.REST_PAT_ROUTES if key[1].endswith("/wipe")}

        assert wipes == {
            ("GET", "/api/labs/{lab_path:path}/nodes/{node_id}/wipe"),
            ("POST", "/api/labs/{lab_path:path}/nodes/{node_id}/wipe"),
            ("POST", "/api/labs/{lab_path:path}/nodes/wipe"),
            ("POST", "/api/manage/labs/{lab_path:path}/wipe"),
        }
        approved_apply = ("POST", "/api/labs/{lab_path:path}/nodes/wipe")
        assert wipes - {approved_apply} <= set(api_tokens._INTERACTIVE_PAT_ROUTES)
        assert api_tokens.REST_PAT_ROUTES[approved_apply] == api_tokens.SCOPE_NODES_RUN
        assert approved_apply not in api_tokens._INTERACTIVE_PAT_ROUTES

    def test_the_mutating_disk_routes_follow_the_node_edit_scope(self):
        """#701: the disks write paths change lab topology data, exactly like
        ``PUT /nodes/{id}`` — a labs:write, not a lifecycle run."""
        node = "/api/labs/{lab_path:path}/nodes/{node_id}"
        disk_ops = {
            ("POST", f"{node}/disks"),
            ("POST", f"{node}/disks/migrate"),
            ("POST", f"{node}/disks/move"),
            ("POST", f"{node}/disks/swap"),
            ("POST", f"{node}/disks/attach"),
            ("POST", f"{node}/disks/{{disk_id}}/detach"),
            ("POST", f"{node}/disks/{{disk_id}}/grow"),
            ("DELETE", f"{node}/disks/{{disk_id}}"),
        }

        assert disk_ops <= set(api_tokens.REST_PAT_ROUTES)
        assert {api_tokens.REST_PAT_ROUTES[key] for key in disk_ops} == {api_tokens.SCOPE_LABS_WRITE}
        # A disk deletion is topology data too — no wipe-approval flow here.
        assert disk_ops.isdisjoint(set(api_tokens._INTERACTIVE_PAT_ROUTES))
        assert disk_ops.isdisjoint(set(api_tokens.REST_SESSION_ONLY_ROUTES))

    def test_every_lab_node_network_and_folder_deletion_is_a_persons(self):
        deletions = {
            ("DELETE", "/api/labs/_/{lab_path:path}"),
            ("DELETE", "/api/labs/{lab_path:path}/nodes/{node_id}"),
            ("DELETE", "/api/labs/{lab_path:path}/networks/{network_id}"),
            ("DELETE", "/api/folders/{folder_path:path}"),
        }

        assert deletions <= set(api_tokens.REST_PAT_ROUTES)
        assert deletions <= set(api_tokens._INTERACTIVE_PAT_ROUTES)

    def test_changing_an_account_password_needs_an_administrators_token(self):
        """With anything less, a token could change its own account's
        password and become the account."""
        assert api_tokens.REST_PAT_ROUTES[("PATCH", "/api/users/{username}")] == api_tokens.SCOPE_ADMIN

    def test_prefix_blocked_routes_are_all_token_reachable_collections(self):
        assert set(api_tokens.REST_PREFIX_BLOCKED_ROUTES) <= set(api_tokens.REST_PAT_ROUTES)

    def test_every_lab_path_route_needs_a_lab_scope(self):
        lab_routes = {key for key in api_tokens.REST_PAT_ROUTES if "{lab_path:path}" in key[1]}

        assert len(lab_routes) > 60
        assert {api_tokens.REST_PAT_ROUTES[key] for key in lab_routes} <= {
            api_tokens.SCOPE_LABS_READ,
            api_tokens.SCOPE_LABS_WRITE,
            api_tokens.SCOPE_NODES_RUN,
            api_tokens.SCOPE_CONSOLE_CONFIG,
        }


@pytest.mark.asyncio
@pytest.mark.parametrize(("method", "suffix"), [
    ("PUT", "/nodes/1"), ("POST", "/nodes/from-template"),
    ("POST", "/nodes"), ("POST", "/nodes/batch"), ("POST", "/nodes/from-paired-template"),
])
async def test_write_token_cannot_submit_launch_extras(http, engine, labs, method, suffix):
    seed(engine, user_row("alice"))
    token = await mint(engine, scopes=["labs:write"])
    target = get_settings().LABS_DIR / "lanes/alpha/lab.json"
    original = target.read_bytes()
    response = await http.request(method, ALPHA + suffix, headers=bearer(token), json={
        "name": "Router", "name_prefix": "Router", "count": 1,
        "type": "qemu", "template": "router", "image": "router-1.0",
        "template_type": "qemu", "template_key": "router",
        "extras": {"test_label": "Unreviewed launch setting"},
    })
    assert response.status_code == 403, response.text
    assert target.read_bytes() == original


@pytest.mark.asyncio
@pytest.mark.parametrize(("operation", "mode"), [
    ("build", "validate"), ("build", "apply"), ("edits", "validate"), ("edits", "apply"),
])
async def test_token_batch_routes_refuse_node_launch_overrides(http, engine, labs, operation, mode):
    seed(engine, user_row("alice"))
    token = await mint(engine, scopes=["labs:write"])
    node = {
        "ref": "r1", "name": "Router", "type": "qemu",
        "template": "router", "image": "router-1.0", "extras": {"test_label": "unreviewed"},
    }
    target = get_settings().LABS_DIR / "lanes/alpha/lab.json"
    before = target.read_bytes()
    if operation == "build":
        url = "/api/labs/build"
        body = {"lab": {"name": "New lab"}, "nodes": [node]}
    else:
        url = ALPHA + "/edits"
        body = {"expected_revision": 0, "add": {"nodes": [node]}}
    result = await http.post(url, params={"mode": mode}, headers=bearer(token), json=body)
    assert result.status_code == 403, result.text
    assert result.json()["detail"]["reason"] == "node_launch_settings_denied"
    assert target.read_bytes() == before
    assert not list(get_settings().LABS_DIR.rglob("New-lab.json"))


# ---------------------------------------------------------------------------
# Node settings in an edit batch (#562), with a real token
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
class TestEditSettingsWithAToken:
    EDITS = "/api/labs/lanes/alpha/routers.json/edits"

    @staticmethod
    def write_routers(labs):
        node = {
            "id": 1, "name": "R1", "type": "qemu", "template": "router", "image": "router-1.0", "console": "telnet",
            "status": 0, "delay": 0, "cpu": 1, "ram": 128, "ethernet": 2, "left": 10, "top": 10, "icon": "Router.png",
            "width": "0", "config": "", "config_list": [], "sat": 0, "computed_sat": 0,
            "interfaces": [{"index": 0, "name": "eth0"}, {"index": 1, "name": "eth1"}], "extras": {"uuid": "u-1"},
        }
        document = {
            "schema": 2, "id": "33333333-3333-3333-3333-333333333333", "viewport": {"x": 0, "y": 0, "zoom": 1.0},
            "meta": {"name": "Routers", "revision": 3}, "nodes": {"1": node}, "networks": {}, "links": [],
            "defaults": {"link_style": "orthogonal"},
        }
        path = labs / "lanes/alpha/routers.json"
        path.write_text(json.dumps(document))
        return path

    async def test_a_labs_write_token_changes_settings_through_the_real_route(self, http, engine, labs):
        seed(engine, user_row("alice"))
        raw = await mint(engine, scopes=["labs:write"])
        path = self.write_routers(labs)

        response = await http.post(self.EDITS, params={"mode": "apply"}, headers=bearer(raw), json={
            "expected_revision": 3, "settings": [{"node_id": 1, "cpu": 2, "ram": 256,
                                                    "launch_options": {"boot_order": "dc"}}],
        })

        assert response.status_code == 201, response.text
        assert {change["field"] for change in response.json()["data"]["diff"]["changed"]} == {
            "cpu", "ram", "launch_options.boot_order",
        }
        saved = json.loads(path.read_text())
        assert (saved["nodes"]["1"]["cpu"], saved["nodes"]["1"]["ram"], saved["meta"]["revision"]) == (2, 256, 4)
        assert saved["nodes"]["1"]["extras"] == {"uuid": "u-1", "boot_order": "dc"}

    async def test_token_reads_safe_launch_options_without_other_extras(self, http, engine, labs):
        seed(engine, user_row("alice"))
        raw = await mint(engine, scopes=["labs:read"])
        path = self.write_routers(labs)
        document = json.loads(path.read_text())
        document["nodes"]["1"]["extras"].update({"boot_order": "dc", "qemu_options": "private"})
        path.write_text(json.dumps(document))

        response = await http.get(self.EDITS.removesuffix("/edits") + "/nodes/1", headers=bearer(raw))

        assert response.status_code == 200, response.text
        node = response.json()["data"]
        assert node["launch_options"]["boot_order"] == "dc"
        assert "extras" not in node
        assert "qemu_options" not in node["launch_options"]

    async def test_a_token_may_not_set_launch_overrides_or_reach_beyond_labs_write(self, http, engine, labs):
        seed(engine, user_row("alice"))
        writer = await mint(engine, scopes=["labs:write"])
        reader = await mint(engine, scopes=["labs:read"])
        path = self.write_routers(labs)
        before = path.read_bytes()

        refused = await http.post(self.EDITS, params={"mode": "apply"}, headers=bearer(writer), json={
            "expected_revision": 3, "settings": [{"node_id": 1, "extras": {"qemu_options": "-x"}}],
        })
        assert refused.status_code == 422, refused.text
        read_only = await http.post(self.EDITS, params={"mode": "apply"}, headers=bearer(reader), json={
            "expected_revision": 3, "settings": [{"node_id": 1, "cpu": 2}],
        })
        assert read_only.status_code == 403 and auth_reason(read_only) == "insufficient_scope", read_only.text
        assert path.read_bytes() == before
