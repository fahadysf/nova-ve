# Copyright (c) 2026 Fahad Yousuf <fahadysf@gmail.com>
# SPDX-License-Identifier: Apache-2.0

"""Personal access tokens (#438): the service, the management routes and
the migration.

Three properties get most of the attention. The secret exists only in the
creation response — the database, the listings and the audit trail carry
a digest and a public prefix and nothing else. A token never exceeds its
account or its grant. And issuance is bounded: per-account cap, rate and
expiry range, all refused before a secret is generated.
"""

import hashlib
import importlib.util
import json
import time
import uuid
from pathlib import Path
from types import SimpleNamespace

import pytest
import pytest_asyncio
from alembic.autogenerate import compare_metadata
from alembic.config import Config
from alembic.migration import MigrationContext
from alembic.operations import Operations
from alembic.script import ScriptDirectory
from httpx import ASGITransport, AsyncClient
from sqlalchemy import create_engine, inspect
from sqlalchemy.exc import OperationalError

from app.database import Base, get_db
from app.dependencies import get_current_user
from app.models.api_token import ApiToken
from app.models.user import User
from app.schemas.api_token import canonical_scopes, utc_iso
from app.services import api_tokens
from tests.api_token_fakes import (
    BASE_TIME,
    AsyncFacade,
    account,
    bearer,
    delete_account,
    rows,
    seed,
    token_app,
    token_engine,
    touch,
    user_row,
)

BACKEND = Path(__file__).resolve().parents[1]
MIGRATION = BACKEND / "alembic" / "versions" / "b7c41e9a438d_api_tokens.py"
TOKENS = "/api/account/api-tokens"
DAY = 86400
ENTRY_KEYS = {"id", "name", "prefix", "scopes", "expires_at", "last_used_at", "lab_prefix", "revoked_at"}
NEW_TOKEN = {"name": "ci", "scopes": ["labs:read"], "expires_in_days": 7}


def detail(response) -> dict:
    return response.json()["detail"]


async def issue(db, user=None, **overrides):
    fields = {"name": "editor", "scopes": ["labs:write"], "expires_in_days": 30}
    fields.update(overrides)
    return await api_tokens.issue_token(db, user or account("alice"), **fields)


@pytest.fixture(autouse=True)
def _isolated_issue_window():
    api_tokens._issuance_window.reset()
    yield
    api_tokens._issuance_window.reset()


@pytest.fixture(autouse=True)
def _deployment(monkeypatch):
    """This deployment: both lab-automation switches defined and off, so no
    test depends on the machine's own configuration."""
    monkeypatch.setattr(
        "app.routers.api_tokens.get_settings",
        lambda: SimpleNamespace(MCP_ENABLED=False, LAB_ASSISTANT_ENABLED=False),
    )


@pytest.fixture(autouse=True)
def clock(monkeypatch):
    """Every test runs at a fixed, hand-moved ``now``.

    Expiry, retention, the issue window and account lifecycle are all read
    through ``time.time``, so a test that reasons about any of them must not
    see the wall clock — hence autouse rather than opt-in.
    """
    clock = SimpleNamespace(now=BASE_TIME)
    monkeypatch.setattr(time, "time", lambda: clock.now)
    return clock


@pytest.fixture
def engine(tmp_path):
    engine = token_engine(tmp_path / "tokens.db")
    yield engine
    engine.dispose()


@pytest.fixture
def db(engine):
    """A fresh session per call, exactly as each request gets one."""
    return lambda: AsyncFacade(engine)


@pytest.fixture
def alice(engine):
    seed(engine, user_row("alice"))
    return account("alice")


# ---------------------------------------------------------------------------
# Token format
# ---------------------------------------------------------------------------


class TestTokenFormat:
    def test_the_secret_carries_the_prefix_and_its_full_entropy(self):
        raw, prefix, digest = api_tokens.generate_token()

        assert raw.startswith(api_tokens.PAT_PREFIX)
        # 32 bytes as url-safe base64: 43 characters.
        assert len(raw) == len(api_tokens.PAT_PREFIX) + 43
        assert api_tokens.is_pat(raw)
        # The public part is short, and the digest is not the secret.
        assert prefix == raw[: len(api_tokens.PAT_PREFIX) + 12]
        assert len(raw) - len(prefix) == 31
        assert digest == hashlib.sha256(raw.encode()).hexdigest()
        assert raw not in digest and digest not in raw

    def test_secrets_never_repeat(self):
        issued = {api_tokens.generate_token()[0] for _ in range(200)}

        assert len(issued) == 200

    @pytest.mark.parametrize(
        "value",
        [
            "",
            "nova_pat_",
            "nova_pat_short",
            "nova_pat_" + "a" * 42,
            "nova_pat_" + "a" * 44,
            "nova_pat_" + "a" * 42 + "!",
            " nova_pat_" + "a" * 43,
            "nova_pat_" + "a" * 43 + "\n",
            "NOVA_PAT_" + "a" * 43,
            None,
            42,
        ],
    )
    def test_only_the_exact_issued_shape_is_a_token(self, value):
        assert not api_tokens.is_pat(value)

    def test_any_prefix_claim_is_an_attempt_even_when_malformed(self):
        """A malformed claim must be refused *as a token*, never quietly
        handed to the session that happens to sit in the cookies."""
        assert api_tokens.is_pat_attempt("nova_pat_")
        assert api_tokens.is_pat_attempt("nova_pat_not-a-real-token")
        assert not api_tokens.is_pat_attempt("eyJhbGciOiJIUzI1NiJ9.payload.sig")
        assert not api_tokens.is_pat_attempt(None)

    @pytest.mark.parametrize(
        "header, expected",
        [
            ("Bearer nova_pat_" + "a" * 43, "nova_pat_" + "a" * 43),
            ("bearer nova_pat_" + "a" * 43, "nova_pat_" + "a" * 43),
            ("Bearer   nova_pat_truncated ", "nova_pat_truncated"),
            ("Bearer eyJhbGciOiJIUzI1NiJ9.payload.sig", None),
            ("Basic bm92YV9wYXRf" + "a" * 43, None),
            ("Bearer", None),
            ("", None),
            (None, None),
        ],
    )
    def test_the_authorization_header_yields_only_a_token_claim(self, header, expected):
        assert api_tokens.pat_from_authorization(header) == expected

    def test_timestamps_travel_as_utc_iso_with_a_z_suffix(self):
        assert utc_iso(BASE_TIME) == "2027-01-15T08:00:00Z"
        assert utc_iso(BASE_TIME + 30 * DAY) == "2027-02-14T08:00:00Z"
        assert utc_iso(0) == "1970-01-01T00:00:00Z"
        assert utc_iso(None) is None


# ---------------------------------------------------------------------------
# Scopes
# ---------------------------------------------------------------------------


class TestScopes:
    def test_the_five_canonical_scopes(self):
        assert api_tokens.SCOPES == ("labs:read", "labs:write", "nodes:run", "console:config", "admin")
        assert set(api_tokens.SCOPES) == set(api_tokens.SCOPE_DESCRIPTIONS) == set(api_tokens.IMPLIED_SCOPES)

    def test_canonical_scopes_dedupe_and_keep_the_canonical_order(self):
        assert canonical_scopes(["admin", "labs:read", "labs:read", " labs:write "], api_tokens.SCOPES) == [
            "labs:read",
            "labs:write",
            "admin",
        ]

    @pytest.mark.parametrize("requested", [["root"], ["labs:read", "*"], [], ["  "], ["LABS:READ"]])
    def test_unknown_or_empty_grants_are_refused(self, requested):
        with pytest.raises(ValueError):
            canonical_scopes(requested, api_tokens.SCOPES)

    def test_acting_scopes_imply_reading_the_lab_they_act_on(self):
        assert api_tokens.effective_scopes(["labs:write"], "user") == {"labs:write", "labs:read"}
        assert api_tokens.effective_scopes(["nodes:run"], "user") == {"nodes:run", "labs:read"}
        assert api_tokens.effective_scopes(["console:config"], "user") == {"console:config", "labs:read"}
        assert api_tokens.effective_scopes(["labs:read"], "user") == {"labs:read"}

    def test_admin_implies_nothing_and_counts_only_for_administrators(self):
        assert api_tokens.effective_scopes(["admin"], "admin") == {"admin"}
        assert api_tokens.effective_scopes(["admin"], "user") == frozenset()
        assert api_tokens.effective_scopes(["admin", "labs:read"], "user") == {"labs:read"}

    def test_scopes_the_server_no_longer_knows_are_dropped(self):
        assert api_tokens.effective_scopes(["labs:read", "labs:teleport"], "admin") == {"labs:read"}

    def test_the_catalog_offers_admin_only_to_administrators(self):
        catalog = api_tokens.scope_catalog("user")

        assert [scope["name"] for scope in catalog] == list(api_tokens.SCOPES)
        assert [scope["available"] for scope in catalog] == [True, True, True, True, False]
        assert all(scope["description"] for scope in catalog)
        assert api_tokens.scope_catalog("admin")[-1]["available"] is True

    def test_the_policy_states_the_bounds_the_form_needs(self):
        policy = api_tokens.token_policy()

        assert policy["max_expiry_days"] == 365 and policy["min_expiry_days"] == 1
        assert policy["max_active_tokens"] == api_tokens.MAX_ACTIVE_TOKENS_PER_USER
        assert policy["window_seconds"] == api_tokens.ISSUE_WINDOW_SECONDS


# ---------------------------------------------------------------------------
# Lab restriction
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "prefix, filename, expected",
    [
        (None, "anything/lab.json", True),
        (None, "", True),
        ("lanes/alpha", "lanes/alpha/lab.json", True),
        ("lanes/alpha", "lanes/alpha", True),
        ("lanes/alpha", "lanes/alpha/deep/lab.json", True),
        ("lanes/alpha", "lanes/alpha2/lab.json", False),
        ("lanes/alpha", "lanes/beta/lab.json", False),
        ("lanes/alpha", "lanes/alpha.json", False),
        ("lanes/alpha/lab.json", "lanes/alpha/lab.json", True),
        ("lanes/alpha/lab.json", "lanes/alpha/lab.json.bak", False),
        ("lanes/alpha/lab.json", "lanes/alpha/other.json", False),
        ("lanes/alpha/lab.json", "lanes/alpha", False),
        # Not canonical: tolerated when unambiguous, refused on traversal.
        ("lanes/alpha", "/lanes/alpha//lab.json", True),
        ("lanes/alpha", "\\lanes\\alpha\\lab.json", True),
        ("lanes/alpha", "lanes/alpha/./lab.json", True),
        ("lanes/alpha", "lanes/alpha/../beta/lab.json", False),
        ("lanes/alpha", "", False),
        ("lanes/alpha", None, False),
    ],
)
def test_permits_lab_matches_a_folder_or_a_single_lab(prefix, filename, expected):
    principal = api_tokens.PatPrincipal(user=None, id=None, scopes=frozenset(), lab_prefix=prefix)

    assert principal.permits_lab(filename) is expected


def test_the_config_backup_diff_route_needs_the_console_config_scope():
    """#767 task 5: reviewed diffs are a console:config read like capture and download."""
    key = ("POST", "/api/labs/{lab_path:path}/nodes/{node_id}/config-backups/diff")

    assert api_tokens.required_scope(*key) == (True, api_tokens.SCOPE_CONSOLE_CONFIG)
    assert key not in api_tokens._INTERACTIVE_PAT_ROUTES
    assert api_tokens.is_session_only(*key) is False


def test_the_config_backup_restore_review_route_needs_the_console_config_scope():
    """#767 task 6: restore previews are console:config reads like capture and diff."""
    key = (
        "POST",
        "/api/labs/{lab_path:path}/nodes/{node_id}/config-backups/{backup_name}/restore-review",
    )

    assert api_tokens.required_scope(*key) == (True, api_tokens.SCOPE_CONSOLE_CONFIG)
    assert key not in api_tokens._INTERACTIVE_PAT_ROUTES
    assert api_tokens.is_session_only(*key) is False


def test_the_config_backup_restore_route_is_a_token_approval_request_now():
    """#767 task 12a: a token's POST restore no longer executes — it creates a
    pending approval the account's signed-in user must decide."""
    key = (
        "POST",
        "/api/labs/{lab_path:path}/nodes/{node_id}/config-backups/{backup_name}/restore",
    )

    assert api_tokens.required_scope(*key) == (True, api_tokens.SCOPE_CONSOLE_CONFIG)
    assert key not in api_tokens._INTERACTIVE_PAT_ROUTES
    assert api_tokens.is_session_only(*key) is False
    principal = api_tokens.PatPrincipal(user=None, id=None, scopes=frozenset(api_tokens.SCOPES))
    denial = api_tokens.rest_access_denial(principal, *key)
    assert denial is None


def test_the_config_restore_approval_read_needs_the_console_config_scope():
    """#767 task 12a: the token follows its approval like the wipe one."""
    key = (
        "GET",
        "/api/labs/{lab_path:path}/nodes/{node_id}/config-backups/"
        "{backup_name}/restore/approvals/{approval_id}",
    )

    assert api_tokens.required_scope(*key) == (True, api_tokens.SCOPE_CONSOLE_CONFIG)
    assert key not in api_tokens._INTERACTIVE_PAT_ROUTES
    assert api_tokens.is_session_only(*key) is False


def test_the_config_restore_queue_and_decision_are_session_only():
    """#767 task 12a: a credential never lists the queue it could be decided from."""
    list_key = ("GET", "/api/labs/_/config-restore-approvals")
    decision_key = ("POST", "/api/labs/_/config-restore-approvals/{approval_id}/decision")

    for key in (list_key, decision_key):
        assert api_tokens.is_session_only(*key) is True
        assert api_tokens.required_scope(*key) == (False, None)
        principal = api_tokens.PatPrincipal(user=None, id=None, scopes=frozenset(api_tokens.SCOPES))
        denial = api_tokens.rest_access_denial(principal, *key)
        assert denial is not None and denial["reason"] == "session_required"


def test_the_config_restore_apply_route_is_the_requesting_tokens():
    """#767 task 12b: applying an approved restore is the token's own write —
    a token with the scope may call it, and it is neither session-only nor
    one of a person's interactive routes."""
    key = (
        "POST",
        "/api/labs/{lab_path:path}/nodes/{node_id}/config-backups/{backup_name}/apply-restore",
    )

    assert api_tokens.required_scope(*key) == (True, api_tokens.SCOPE_CONSOLE_CONFIG)
    assert key not in api_tokens._INTERACTIVE_PAT_ROUTES
    assert api_tokens.is_session_only(*key) is False
    principal = api_tokens.PatPrincipal(user=None, id=None, scopes=frozenset(api_tokens.SCOPES))
    assert api_tokens.rest_access_denial(principal, *key) is None


# ---------------------------------------------------------------------------
# NVRAM recovery points (#796, task 10)
# ---------------------------------------------------------------------------

_NVRAM = "/api/labs/{lab_path:path}/nodes/{node_id}/nvram-recovery-points"


@pytest.mark.parametrize(
    "method, path",
    [
        ("GET", _NVRAM),
        ("POST", _NVRAM),
        ("POST", f"{_NVRAM}/compare"),
        ("GET", f"{_NVRAM}/{{point_name}}"),
        ("DELETE", f"{_NVRAM}/{{point_name}}"),
        ("POST", f"{_NVRAM}/{{point_name}}/restore-review"),
        ("POST", f"{_NVRAM}/{{point_name}}/restore"),
        ("POST", f"{_NVRAM}/{{point_name}}/apply-restore"),
    ],
)
def test_nvram_recovery_routes_need_the_console_config_scope(method, path):
    """#796 task 10: history reads and selection changes are console:config,
    the same lane as the legacy snapshot routes and config-backup restores."""
    key = (method, path)

    assert api_tokens.required_scope(*key) == (True, api_tokens.SCOPE_CONSOLE_CONFIG)
    assert key not in api_tokens._INTERACTIVE_PAT_ROUTES
    assert api_tokens.is_session_only(*key) is False


def test_the_nvram_recovery_apply_restore_is_registered_for_task_12():
    """Task 12 binds the requesting token's approval to the apply route, as
    for config-backup restores; a scoped token may call it today."""
    key = ("POST", f"{_NVRAM}/{{point_name}}/apply-restore")

    principal = api_tokens.PatPrincipal(user=None, id=None, scopes=frozenset(api_tokens.SCOPES))
    assert api_tokens.rest_access_denial(principal, *key) is None


# ---------------------------------------------------------------------------
# Issuance
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
class TestIssue:
    async def test_the_row_keeps_a_digest_and_a_public_prefix_never_the_secret(self, db, alice, engine):
        row, raw = await issue(db(), alice)

        assert row.token_digest == hashlib.sha256(raw.encode()).hexdigest()
        assert raw not in row.token_digest
        assert row.prefix == raw[:21] and raw.startswith(row.prefix)
        assert row.user_username == "alice"
        stored = {column.name: getattr(rows(engine, ApiToken)[0], column.name) for column in ApiToken.__table__.columns}
        assert raw not in json.dumps(stored, default=str)

    async def test_scopes_are_stored_in_canonical_order_with_their_expiry(self, db, alice, clock):
        row, _ = await issue(db(), alice, scopes=["labs:write", "labs:read", "labs:write"])

        assert row.scopes == ["labs:read", "labs:write"]
        assert row.created_at == BASE_TIME
        assert row.expires_at == BASE_TIME + 30 * DAY
        assert row.revoked_at is None and row.last_used_at is None

    @pytest.mark.parametrize("days", [0, -1, 366, 3650, "soon", None])
    async def test_expiry_outside_one_day_to_one_year_is_refused(self, db, alice, engine, days):
        with pytest.raises(api_tokens.ApiTokenError) as caught:
            await issue(db(), alice, expires_in_days=days)

        assert (caught.value.code, caught.value.reason) == (422, "invalid_expiry")
        assert rows(engine, ApiToken) == []

    async def test_the_boundary_expiries_are_accepted(self, db, alice, clock):
        for days in (1, 365):
            row, _ = await issue(db(), alice, expires_in_days=days, name=f"{days}d")
            assert row.expires_at == BASE_TIME + days * DAY

    async def test_an_admin_scope_needs_an_administrator(self, db, engine):
        seed(engine, user_row("root", "admin"))

        with pytest.raises(api_tokens.ApiTokenError) as caught:
            await issue(db(), account("mallory"), scopes=["labs:read", "admin"])

        assert (caught.value.code, caught.value.reason) == (403, "admin_scope_requires_admin_role")
        assert rows(engine, ApiToken) == []

        row, _ = await issue(db(), account("root", "admin"), scopes=["admin"])

        assert row.scopes == ["admin"]

    @pytest.mark.parametrize("name", ["", "   ", "bad\x00name", "line\nbreak", "x" * 65, None])
    async def test_a_name_must_be_short_visible_text(self, db, alice, name):
        with pytest.raises(api_tokens.ApiTokenError) as caught:
            await issue(db(), alice, name=name)

        assert (caught.value.code, caught.value.reason) == (422, "invalid_name")

    async def test_unknown_scopes_are_refused_by_the_service_too(self, db, alice):
        with pytest.raises(api_tokens.ApiTokenError) as caught:
            await issue(db(), alice, scopes=["labs:read", "root"])

        assert (caught.value.code, caught.value.reason) == (422, "unknown_scope")

    @pytest.mark.parametrize("blank", [None, "", "   ", "/", "\\"])
    async def test_a_blank_restriction_is_unrestricted(self, db, alice, blank):
        row, _ = await issue(db(), alice, lab_prefix=blank)

        assert row.lab_prefix is None

    @pytest.mark.parametrize(
        "raw, expected",
        [
            ("lanes/alpha", "lanes/alpha"),
            ("/lanes/alpha/", "lanes/alpha"),
            ("lanes\\alpha", "lanes/alpha"),
            ("lanes/alpha/lab.json", "lanes/alpha/lab.json"),
            ("Shared", "Shared"),
        ],
    )
    async def test_the_restriction_is_stored_canonically(self, db, alice, raw, expected):
        row, _ = await issue(db(), alice, lab_prefix=raw)

        assert row.lab_prefix == expected

    @pytest.mark.parametrize(
        "raw",
        ["..", "lanes/../beta", ".folder-deletions/x", ".recordings/lab.json", "./..", "lanes/alpha/.."],
    )
    async def test_a_restriction_cannot_name_traversal_or_a_reserved_directory(self, db, alice, raw):
        with pytest.raises(api_tokens.ApiTokenError) as caught:
            await issue(db(), alice, lab_prefix=raw)

        assert (caught.value.code, caught.value.reason) == (422, "invalid_lab_prefix")

    async def test_restriction_is_independent_of_the_accounts_default_folder(self, db, engine):
        seed(engine, user_row("scoped", folder="lanes/alpha"))
        scoped = account("scoped", folder="lanes/alpha")

        row, _ = await issue(db(), scoped, lab_prefix="lanes/beta")

        assert row.lab_prefix == "lanes/beta"

    async def test_an_unrestricted_administrator_may_restrict_anywhere(self, db, engine):
        seed(engine, user_row("root", "admin"))

        row, _ = await issue(db(), account("root", "admin"), lab_prefix="users/bob")

        assert row.lab_prefix == "users/bob"

    async def test_the_active_token_cap_counts_only_live_tokens(self, db, alice, engine, monkeypatch):
        monkeypatch.setattr(api_tokens, "MAX_ACTIVE_TOKENS_PER_USER", 2)
        first, _ = await issue(db(), alice, name="first")
        second, _ = await issue(db(), alice, name="second")

        with pytest.raises(api_tokens.ApiTokenError) as caught:
            await issue(db(), alice, name="third")

        assert (caught.value.code, caught.value.reason) == (409, "active_token_limit")
        assert "2 active tokens" in caught.value.message

        # Revoking one frees an allowance...
        assert (await api_tokens.revoke_token(db(), "alice", first.id))[1] is True
        third, _ = await issue(db(), alice, name="third")
        # ...and so does letting one expire.
        touch(engine, ApiToken, second.id, expires_at=BASE_TIME - 1)
        fourth, _ = await issue(db(), alice, name="fourth")
        with pytest.raises(api_tokens.ApiTokenError):
            await issue(db(), alice, name="fifth")

        assert [row.name for row in rows(engine, ApiToken)] == ["first", "second", "third", "fourth"]
        assert len({first.id, second.id, third.id, fourth.id}) == 4

    async def test_the_active_cap_is_per_account(self, db, alice, engine, monkeypatch):
        monkeypatch.setattr(api_tokens, "MAX_ACTIVE_TOKENS_PER_USER", 1)
        await issue(db(), alice)

        seed(engine, user_row("bob"))
        row, _ = await issue(db(), account("bob"))

        assert row.user_username == "bob"

    async def test_creation_is_rate_limited_per_account(self, db, alice, engine, monkeypatch, clock):
        monkeypatch.setattr(api_tokens, "MAX_ISSUES_PER_WINDOW", 2)
        await issue(db(), alice, name="one")
        await issue(db(), alice, name="two")

        with pytest.raises(api_tokens.ApiTokenError) as caught:
            await issue(db(), alice, name="three")

        assert (caught.value.code, caught.value.reason) == (429, "issue_rate_limit")
        assert caught.value.headers == {"Retry-After": "3600"}

        # A refused creation leaves nothing behind; another account is
        # unaffected; the allowance returns with the window.
        assert len(rows(engine, ApiToken)) == 2
        seed(engine, user_row("bob"))
        bobs, _ = await issue(db(), account("bob"))
        assert bobs.user_username == "bob"
        clock.now += api_tokens.ISSUE_WINDOW_SECONDS
        third, _ = await issue(db(), alice, name="three")
        assert third.user_username == "alice"

    async def test_a_failed_write_is_reported_and_rolls_back(self, db, alice, monkeypatch):
        session = db()

        def broken_commit():
            raise OperationalError("commit", None, Exception("db down"))

        monkeypatch.setattr(session._session, "commit", broken_commit)
        rolled_back = []
        monkeypatch.setattr(session._session, "rollback", lambda: rolled_back.append(True))

        with pytest.raises(api_tokens.ApiTokenError) as caught:
            await issue(session, alice)

        assert (caught.value.code, caught.value.reason) == (409, "issue_failed")
        assert rolled_back == [True]

    async def test_creation_is_audited_by_public_prefix_with_never_the_secret(self, db, alice, audit_events):
        row, raw = await issue(db(), alice, scopes=["labs:read", "nodes:run"], lab_prefix="lanes/alpha")

        assert len(audit_events) == 1
        event = audit_events[0]
        assert event.event == "auth.token_create"
        assert event.actor == "alice"
        assert (event.target_type, event.target_id, event.target_name) == ("api_token", str(row.id), "editor")
        assert event.detail == {
            "scopes": ["labs:read", "nodes:run"],
            "lab_prefix": "lanes/alpha",
            "token_prefix": row.prefix,
            "expires_in_days": 30,
        }
        trail = json.dumps(event.__dict__, default=str)
        assert raw not in trail and row.token_digest not in trail and row.prefix in trail

    async def test_the_entry_shape_is_the_documented_one(self, db, alice, clock):
        row, _ = await issue(db(), alice, lab_prefix="lanes/alpha")

        assert api_tokens.entry(row) == {
            "id": str(row.id),
            "name": "editor",
            "prefix": row.prefix,
            "scopes": ["labs:write"],
            "expires_at": "2027-02-14T08:00:00Z",
            "last_used_at": None,
            "lab_prefix": "lanes/alpha",
            "revoked_at": None,
        }


class TestSlidingWindow:
    def test_it_admits_up_to_the_limit_then_reports_the_wait(self):
        window = api_tokens._SlidingWindow()

        assert window.try_add("u", limit=2, window=60, now=100) is None
        assert window.try_add("u", limit=2, window=60, now=110) is None
        assert window.try_add("u", limit=2, window=60, now=120) == 40
        # A refused event does not extend the wait.
        assert window.try_add("u", limit=2, window=60, now=130) == 30
        assert window.try_add("u", limit=2, window=60, now=159) == 1
        assert window.try_add("u", limit=2, window=60, now=160) is None

    def test_keys_are_independent_and_a_full_table_is_swept(self):
        window = api_tokens._SlidingWindow()

        assert window.try_add("a", limit=1, window=60, now=100) is None
        assert window.try_add("b", limit=1, window=60, now=100) is None
        assert window.try_add("a", limit=1, window=60, now=101) == 59
        assert window.try_add("b", limit=1, window=60, now=101) == 59

        for index in range(window._MAX_KEYS):
            window.try_add(f"k{index}", limit=1, window=60, now=200)
        assert len(window._events) <= window._MAX_KEYS
        assert "a" not in window._events and "b" not in window._events
        assert window.try_add("b", limit=1, window=60, now=201) is None


# ---------------------------------------------------------------------------
# Authentication
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
class TestAuthenticate:
    async def test_a_valid_token_authenticates_its_account_with_its_grant(self, db, alice):
        row, raw = await issue(db(), alice, scopes=["labs:write"], lab_prefix="lanes/alpha")

        principal = await api_tokens.authenticate_pat(db(), raw)

        assert principal is not None
        assert principal.user.username == "alice"
        assert principal.user.role == "user"
        assert principal.id == row.id
        assert principal.scopes == {"labs:write", "labs:read"}
        assert principal.granted_scopes == {"labs:write"}
        assert principal.lab_prefix == "lanes/alpha"
        assert (principal.name, principal.prefix, principal.expires_at) == ("editor", row.prefix, row.expires_at)
        assert principal.credential_id == row.prefix
        assert principal.permits_lab("lanes/alpha/lab.json")

    async def test_use_is_stamped_once_then_throttled(self, db, alice, engine, clock):
        _, raw = await issue(db(), alice)

        await api_tokens.authenticate_pat(db(), raw)
        clock.now += 30
        await api_tokens.authenticate_pat(db(), raw)
        assert rows(engine, ApiToken)[0].last_used_at == BASE_TIME

        clock.now += api_tokens.LAST_USED_WRITE_INTERVAL
        await api_tokens.authenticate_pat(db(), raw)
        assert rows(engine, ApiToken)[0].last_used_at == BASE_TIME + 30 + api_tokens.LAST_USED_WRITE_INTERVAL

    async def test_a_failing_last_use_write_never_refuses_a_valid_token(self, db, alice, monkeypatch):
        row, raw = await issue(db(), alice)
        session = db()

        def broken_commit():
            raise OperationalError("commit", None, Exception("db down"))

        monkeypatch.setattr(session._session, "commit", broken_commit)
        rolled_back = []
        monkeypatch.setattr(session._session, "rollback", lambda: rolled_back.append(True))

        principal = await api_tokens.authenticate_pat(session, raw)

        assert principal is not None and principal.id == row.id
        assert rolled_back == [True]

    @pytest.mark.parametrize("value", ["nova_pat_", "nova_pat_" + "z" * 42, "nova_pat_" + "z" * 44, None, 7])
    async def test_a_malformed_token_is_refused_without_touching_the_database(self, db, monkeypatch, value):
        async def unexpected(statement):
            raise AssertionError("a malformed token must not reach the database")

        monkeypatch.setattr(AsyncFacade, "execute", unexpected)

        assert await api_tokens.authenticate_pat(db(), value) is None

    async def test_an_unknown_token_is_refused(self, db, alice):
        await issue(db(), alice)
        unknown = api_tokens.generate_token()[0]

        assert await api_tokens.authenticate_pat(db(), unknown) is None

    async def test_a_revoked_token_is_refused(self, db, alice):
        row, raw = await issue(db(), alice)

        assert await api_tokens.authenticate_pat(db(), raw) is not None
        await api_tokens.revoke_token(db(), "alice", row.id)
        assert await api_tokens.authenticate_pat(db(), raw) is None

    async def test_an_expired_token_is_refused_at_the_boundary(self, db, alice, clock):
        row, raw = await issue(db(), alice, expires_in_days=1)

        clock.now = row.expires_at - 1
        assert await api_tokens.authenticate_pat(db(), raw) is not None
        clock.now = row.expires_at
        assert await api_tokens.authenticate_pat(db(), raw) is None

    @pytest.mark.parametrize(
        "lifecycle",
        [{"expiration": BASE_TIME - 1}, {"expiration": BASE_TIME}, {"datestart": BASE_TIME + 1}],
    )
    async def test_an_account_outside_its_lifecycle_has_no_tokens(self, db, engine, lifecycle):
        seed(engine, user_row("old", **lifecycle))
        _, raw = await issue(db(), account("old"))

        assert await api_tokens.authenticate_pat(db(), raw) is None

    @pytest.mark.parametrize("lifecycle", [{"expiration": -1}, {"expiration": 0}, {"datestart": BASE_TIME}])
    async def test_the_default_lifecycle_bounds_do_not_apply(self, db, engine, lifecycle):
        seed(engine, user_row("alice", **lifecycle))
        _, raw = await issue(db(), account("alice"))

        assert await api_tokens.authenticate_pat(db(), raw) is not None

    async def test_deleting_the_account_deletes_its_tokens_at_the_database(self, db, alice, engine):
        _, raw = await issue(db(), alice)

        delete_account(engine, "alice")

        assert rows(engine, ApiToken) == []
        assert await api_tokens.authenticate_pat(db(), raw) is None

    async def test_a_downgraded_administrator_loses_the_admin_scope_but_keeps_the_rest(self, db, engine):
        seed(engine, user_row("root", "admin"))
        _, raw = await issue(db(), account("root", "admin"), scopes=["admin", "labs:read"])

        strong = await api_tokens.authenticate_pat(db(), raw)
        assert strong.scopes == {"admin", "labs:read"}

        touch(engine, User, "root", role="user")

        weak = await api_tokens.authenticate_pat(db(), raw)
        assert weak is not None
        assert weak.scopes == {"labs:read"}
        assert weak.granted_scopes == {"admin", "labs:read"}
        assert weak.user.role == "user"

    async def test_lookup_rechecks_a_principal_for_a_long_lived_connection(self, db, alice, engine, clock):
        row, raw = await issue(db(), alice)
        principal = await api_tokens.authenticate_pat(db(), raw)

        assert (await api_tokens.lookup_pat(db(), principal.id)).scopes == {"labs:write", "labs:read"}
        # A re-check is not a use: nothing is written.
        clock.now += 3600
        assert (await api_tokens.lookup_pat(db(), principal.id)).id == row.id
        assert rows(engine, ApiToken)[0].last_used_at == BASE_TIME

        await api_tokens.revoke_token(db(), "alice", row.id)
        assert await api_tokens.lookup_pat(db(), principal.id) is None

    async def test_failures_are_audited_by_reason_without_the_secret(self, db, alice, engine, audit_events):
        row, raw = await issue(db(), alice)
        unknown = api_tokens.generate_token()[0]
        malformed = "nova_pat_" + "z" * 42

        assert await api_tokens.authenticate_pat(db(), malformed) is None
        assert await api_tokens.authenticate_pat(db(), unknown) is None
        touch(engine, ApiToken, row.id, expires_at=BASE_TIME)
        assert await api_tokens.authenticate_pat(db(), raw) is None
        # The token's own state is checked first; give it back its life so
        # the account's lifecycle is what refuses it.
        touch(engine, ApiToken, row.id, expires_at=BASE_TIME + DAY)
        touch(engine, User, "alice", expiration=BASE_TIME)
        assert await api_tokens.authenticate_pat(db(), raw) is None
        touch(engine, User, "alice", expiration=-1)
        await api_tokens.revoke_token(db(), "alice", row.id)
        assert await api_tokens.authenticate_pat(db(), raw) is None

        trail = json.dumps([event.__dict__ for event in audit_events], default=str)
        assert audit_events[0].event == "auth.token_create"
        assert [
            (e.event, e.outcome, e.target_type, e.detail["reason"], e.detail["owner"])
            for e in audit_events[1:]
        ] == [
            ("auth.token_failed", "failure", "api_token", "malformed", None),
            ("auth.token_failed", "failure", "api_token", "unknown", None),
            ("auth.token_failed", "failure", "api_token", "expired", "alice"),
            ("auth.token_failed", "failure", "api_token", "account", "alice"),
            ("auth.token_failed", "failure", "api_token", "revoked", "alice"),
        ]
        # A known token is named by the prefix it was issued with; an
        # unknown one by the leading characters it presented.
        assert [e.target_id for e in audit_events[1:]] == ["nova_pat_" + "z" * 12, unknown[:21], row.prefix, row.prefix, row.prefix]
        assert all(e.actor is None for e in audit_events[1:])
        for secret in (raw, unknown, malformed, row.token_digest):
            assert secret not in trail

    async def test_a_credential_that_is_not_a_token_claim_leaves_no_token_audit(self, db, audit_events):
        assert await api_tokens.authenticate_pat(db(), "eyJhbGciOiJIUzI1NiJ9.payload.sig") is None

        assert audit_events == []


# ---------------------------------------------------------------------------
# Listing and revocation
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
class TestLifecycle:
    async def test_the_list_is_newest_first_and_shows_what_ended_recently(self, db, alice, engine, clock):
        first, _ = await issue(db(), alice, name="first")
        clock.now += 1
        second, _ = await issue(db(), alice, name="second")
        clock.now += 1
        await issue(db(), alice, name="third")
        clock.now += 1
        assert (await api_tokens.revoke_token(db(), "alice", second.id))[1] is True
        long_past = BASE_TIME - api_tokens.ENDED_TOKEN_RETENTION_SECONDS - 10
        # Expired long ago and never revoked: it ended then, and is gone.
        touch(engine, ApiToken, first.id, created_at=long_past, expires_at=long_past + 1)

        listed = await api_tokens.list_tokens(db(), "alice")

        assert [row.name for row in listed] == ["third", "second"]
        assert listed[1].revoked_at == BASE_TIME + 3

    async def test_a_token_revoked_long_ago_is_not_listed_even_if_never_expired(self, db, alice, engine):
        row, _ = await issue(db(), alice)
        long_past = BASE_TIME - api_tokens.ENDED_TOKEN_RETENTION_SECONDS - 10
        touch(engine, ApiToken, row.id, revoked_at=long_past)

        assert await api_tokens.list_tokens(db(), "alice") == []

    async def test_the_list_is_scoped_to_the_account(self, db, alice, engine):
        await issue(db(), alice)
        seed(engine, user_row("bob"))
        await issue(db(), account("bob"), name="bobs")

        assert [row.user_username for row in await api_tokens.list_tokens(db(), "alice")] == ["alice"]
        assert [row.name for row in await api_tokens.list_tokens(db(), "bob")] == ["bobs"]

    async def test_revocation_is_idempotent(self, db, alice):
        row, _ = await issue(db(), alice)

        revoked, changed = await api_tokens.revoke_token(db(), "alice", row.id)
        assert (revoked.id, changed) == (row.id, True)
        again, changed_again = await api_tokens.revoke_token(db(), "alice", row.id)
        assert (again.id, changed_again, again.revoked_at) == (row.id, False, revoked.revoked_at)

    async def test_another_accounts_token_might_as_well_not_exist(self, db, alice, engine):
        row, _ = await issue(db(), alice)

        assert await api_tokens.revoke_token(db(), "bob", row.id) == (None, False)
        assert await api_tokens.revoke_token(db(), "alice", uuid.uuid4()) == (None, False)
        assert rows(engine, ApiToken)[0].revoked_at is None


# ---------------------------------------------------------------------------
# Management routes — a signed-in session only
# ---------------------------------------------------------------------------


@pytest.fixture
def api(engine, monkeypatch):
    app = token_app()
    monkeypatch.setitem(app.dependency_overrides, get_db, lambda: AsyncFacade(engine))
    return app


@pytest_asyncio.fixture
async def client(api):
    async with AsyncClient(transport=ASGITransport(app=api), base_url="http://t") as http:
        yield http


def signed_in(app, monkeypatch, user):
    monkeypatch.setitem(app.dependency_overrides, get_current_user, lambda: user)


def test_the_router_shape_is_the_documented_one():
    """Four routes, no more: list, create, the connection check, revoke."""
    from app.routers import api_tokens as router_module

    shape = {(method, route.path) for route in router_module.router.routes for method in route.methods}

    assert shape == {
        ("GET", TOKENS),
        ("POST", TOKENS),
        ("GET", f"{TOKENS}/connection"),
        ("DELETE", f"{TOKENS}/{{token_id}}"),
    }


@pytest.mark.asyncio
class TestTokenRoutes:
    @pytest.mark.parametrize(
        "call",
        [
            lambda c: c.get(TOKENS),
            lambda c: c.post(TOKENS, json=NEW_TOKEN),
            lambda c: c.get(f"{TOKENS}/connection"),
            lambda c: c.delete(f"{TOKENS}/{uuid.uuid4()}"),
        ],
    )
    async def test_anonymous_calls_are_401(self, client, call):
        response = await call(client)

        assert response.status_code == 401, response.text
        assert detail(response)["status"] == "unauthorized"

    async def test_the_list_pairs_the_entries_with_the_settings_the_page_needs(
        self, api, monkeypatch, client, alice, engine, clock
    ):
        """The page reads its scope catalog and expiry policy off this
        response, so it renders what the server accepts rather than a copy
        of the scope names."""
        signed_in(api, monkeypatch, alice)
        monkeypatch.setattr("app.routers.api_tokens.get_settings", lambda: SimpleNamespace(MCP_ENABLED=False))
        row, raw = await issue(AsyncFacade(engine), alice, name="one")
        response = await client.get(TOKENS)

        assert response.status_code == 200
        body = response.json()
        assert (body["code"], body["status"]) == (200, "success")
        assert set(body["data"]) == {"tokens", "settings"}
        assert body["data"]["tokens"] == [
            {
                "id": str(row.id),
                "name": "one",
                "prefix": row.prefix,
                "scopes": ["labs:write"],
                "expires_at": "2027-02-14T08:00:00Z",
                "last_used_at": None,
                "lab_prefix": None,
                "revoked_at": None,
            }
        ]
        assert raw not in response.text and row.token_digest not in response.text

    async def test_the_published_settings_carry_the_canonical_scope_names(self, api, monkeypatch, client, alice):
        signed_in(api, monkeypatch, alice)
        monkeypatch.setattr(
            "app.routers.api_tokens.get_settings",
            lambda: SimpleNamespace(MCP_ENABLED=True, LAB_ASSISTANT_ENABLED=False),
        )

        settings = (await client.get(TOKENS)).json()["data"]["settings"]

        assert settings["enabled"] is True
        assert settings["assistant_enabled"] is False
        assert settings["endpoint"] == "/mcp"
        assert settings["allowed_roles"] == ["admin", "editor", "user"]
        assert settings["max_expires_in_days"] == 365 and settings["min_expiry_days"] == 1
        assert settings["max_active_tokens"] == api_tokens.MAX_ACTIVE_TOKENS_PER_USER
        assert settings["default_scopes"] == ["labs:read"]
        # The names the API accepts, with the labels the page shows.
        assert [(scope["name"], scope["label"]) for scope in settings["scopes"]] == [
            ("labs:read", "Read labs"),
            ("labs:write", "Edit topology"),
            ("nodes:run", "Operate nodes"),
            ("console:config", "Console and config"),
            ("admin", "Administer"),
        ]
        assert [scope["available"] for scope in settings["scopes"]] == [True, True, True, True, False]

    async def test_an_account_without_tokens_still_gets_the_settings(self, api, monkeypatch, client, alice):
        signed_in(api, monkeypatch, alice)

        data = (await client.get(TOKENS)).json()["data"]

        assert data["tokens"] == []
        assert [scope["name"] for scope in data["settings"]["scopes"]] == list(api_tokens.SCOPES)

    async def test_creation_shows_the_secret_once(self, api, monkeypatch, client, alice, audit_events):
        signed_in(api, monkeypatch, alice)
        payload = {**NEW_TOKEN, "lab_prefix": "lanes/alpha"}

        created = await client.post(TOKENS, json=payload)
        listed = await client.get(TOKENS)

        assert created.status_code == 200, created.text
        data = created.json()["data"]
        assert set(data) == ENTRY_KEYS | {"token"}
        secret = data["token"]
        assert api_tokens.is_pat(secret) and data["prefix"] == secret[:21]
        assert data["lab_prefix"] == "lanes/alpha"
        assert "will not be shown again" in created.json()["message"]
        assert listed.json()["data"]["tokens"] == [{key: value for key, value in data.items() if key != "token"}]
        assert secret not in listed.text
        assert secret not in json.dumps([event.__dict__ for event in audit_events], default=str)

    async def test_a_created_token_is_immediately_usable_for_the_connection_check(self, api, monkeypatch, client, alice):
        signed_in(api, monkeypatch, alice)
        secret = (await client.post(TOKENS, json=NEW_TOKEN)).json()["data"]["token"]

        response = await client.get(f"{TOKENS}/connection", headers=bearer(secret))

        assert response.status_code == 200, response.text
        assert response.json()["data"]["identity"] == {"username": "alice", "role": "user"}

    @pytest.mark.parametrize(
        "payload, field",
        [
            ({"name": "x", "scopes": ["root"], "expires_in_days": 7}, "scopes"),
            ({"name": "x", "scopes": [], "expires_in_days": 7}, "scopes"),
            ({"name": "x", "scopes": ["labs:read"], "expires_in_days": 0}, "expires_in_days"),
            ({"name": "x", "scopes": ["labs:read"], "expires_in_days": 366}, "expires_in_days"),
            ({"name": "x", "scopes": ["labs:read"], "expires_in_days": 7.5}, "expires_in_days"),
            ({"name": "", "scopes": ["labs:read"], "expires_in_days": 7}, "name"),
            ({"name": "x", "scopes": ["labs:read"]}, "expires_in_days"),
            ({"name": "x", "expires_in_days": 7}, "scopes"),
            ({"name": "x", "scopes": ["labs:read"], "expires_in_days": 7, "owner": "root"}, "owner"),
        ],
    )
    async def test_payloads_the_server_refuses_to_guess_about(self, api, monkeypatch, client, alice, engine, payload, field):
        signed_in(api, monkeypatch, alice)
        response = await client.post(TOKENS, json=payload)

        assert response.status_code == 422, response.text
        assert any(item["loc"][-1] == field for item in response.json()["detail"])
        assert rows(engine, ApiToken) == []

    async def test_an_admin_scope_for_a_non_administrator_is_a_403_with_a_reason(self, api, monkeypatch, client, alice):
        signed_in(api, monkeypatch, alice)
        response = await client.post(TOKENS, json={"name": "x", "scopes": ["admin"], "expires_in_days": 7})

        assert response.status_code == 403
        assert detail(response)["reason"] == "admin_scope_requires_admin_role"

    async def test_the_rate_limit_is_a_429_with_retry_after(self, api, monkeypatch, client, alice):
        signed_in(api, monkeypatch, alice)
        monkeypatch.setattr(api_tokens, "MAX_ISSUES_PER_WINDOW", 1)
        assert (await client.post(TOKENS, json=NEW_TOKEN)).status_code == 200

        response = await client.post(TOKENS, json=NEW_TOKEN)

        assert response.status_code == 429
        assert response.headers["retry-after"] == "3600"
        assert detail(response)["reason"] == "issue_rate_limit"

    async def test_the_active_cap_is_a_409(self, api, monkeypatch, client, alice):
        signed_in(api, monkeypatch, alice)
        monkeypatch.setattr(api_tokens, "MAX_ACTIVE_TOKENS_PER_USER", 1)
        assert (await client.post(TOKENS, json=NEW_TOKEN)).status_code == 200

        response = await client.post(TOKENS, json=NEW_TOKEN)

        assert response.status_code == 409
        assert detail(response)["reason"] == "active_token_limit"

    @pytest.mark.parametrize(
        "call",
        [
            lambda c, h: c.get(TOKENS, headers=h),
            lambda c, h: c.post(TOKENS, json=NEW_TOKEN, headers=h),
            lambda c, h: c.delete(f"{TOKENS}/00000000-0000-0000-0000-000000000000", headers=h),
        ],
    )
    async def test_no_token_can_manage_tokens_however_scoped(self, client, engine, call):
        """A leaked secret must not be able to grow a stronger sibling, see
        its account's other tokens, or erase them."""
        seed(engine, user_row("root", "admin"))
        row, raw = await issue(AsyncFacade(engine), account("root", "admin"), scopes=list(api_tokens.SCOPES))

        response = await call(client, bearer(raw))

        assert response.status_code == 403, response.text
        assert detail(response)["reason"] == "session_required"
        assert [token.id for token in rows(engine, ApiToken)] == [row.id]

    async def test_revoking_is_audited_once_and_leaves_no_secret(
        self, api, monkeypatch, client, alice, audit_events, clock
    ):
        signed_in(api, monkeypatch, alice)
        created = (await client.post(TOKENS, json=NEW_TOKEN)).json()["data"]
        clock.now += 5

        revoked = await client.delete(f"{TOKENS}/{created['id']}")
        again = await client.delete(f"{TOKENS}/{created['id']}")

        expected = {key: value for key, value in created.items() if key != "token"}
        assert revoked.status_code == 200, revoked.text
        assert revoked.json()["data"] == {**expected, "revoked_at": "2027-01-15T08:00:05Z"}
        assert again.status_code == 200 and again.json()["data"] == revoked.json()["data"]
        assert [event.event for event in audit_events] == ["auth.token_create", "auth.token_revoke"]
        revoke = audit_events[1]
        assert revoke.actor == "alice" and revoke.target_id == created["id"]
        assert revoke.detail == {
            "scopes": ["labs:read"],
            "lab_prefix": None,
            "token_prefix": created["prefix"],
            "expired": False,
        }
        assert created["token"] not in json.dumps([event.__dict__ for event in audit_events], default=str)

    async def test_revoking_an_already_expired_token_says_so_in_the_audit(
        self, api, monkeypatch, client, alice, clock, audit_events
    ):
        signed_in(api, monkeypatch, alice)
        created = (await client.post(TOKENS, json={**NEW_TOKEN, "expires_in_days": 1})).json()["data"]
        clock.now += DAY

        assert (await client.delete(f"{TOKENS}/{created['id']}")).status_code == 200
        assert audit_events[-1].detail["expired"] is True

    async def test_another_accounts_token_is_not_found(self, api, monkeypatch, client, engine, alice):
        seed(engine, user_row("bob"))
        row, _ = await issue(AsyncFacade(engine), account("bob"))
        signed_in(api, monkeypatch, alice)

        response = await client.delete(f"{TOKENS}/{row.id}")

        assert response.status_code == 404
        assert rows(engine, ApiToken)[0].revoked_at is None

    async def test_an_unknown_id_is_not_a_token_and_a_malformed_one_is_not_an_id(self, api, monkeypatch, client, alice):
        signed_in(api, monkeypatch, alice)

        assert (await client.delete(f"{TOKENS}/{uuid.uuid4()}")).status_code == 404
        assert (await client.delete(f"{TOKENS}/not-a-uuid")).status_code == 422


# ---------------------------------------------------------------------------
# The connection check
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
class TestConnection:
    async def test_a_token_learns_its_identity_grant_and_the_endpoint_state(self, client, engine, monkeypatch):
        seed(engine, user_row("alice"))
        row, raw = await issue(AsyncFacade(engine), account("alice"), scopes=["labs:write"], lab_prefix="lanes/alpha")
        monkeypatch.setattr(
            "app.routers.api_tokens.get_settings",
            lambda: SimpleNamespace(MCP_ENABLED=True, LAB_ASSISTANT_ENABLED=False),
        )

        response = await client.get(f"{TOKENS}/connection", headers=bearer(raw))

        assert response.status_code == 200, response.text
        assert response.json()["data"] == {
            "enabled": True,
            "assistant_enabled": False,
            "endpoint": "/mcp",
            "allowed_roles": ["admin", "editor", "user"],
            "auth": "token",
            "identity": {"username": "alice", "role": "user"},
            "scopes": ["labs:read", "labs:write"],
            "token": {
                "id": str(row.id),
                "name": "editor",
                "prefix": row.prefix,
                "scopes": ["labs:read", "labs:write"],
                "granted_scopes": ["labs:write"],
                "lab_prefix": "lanes/alpha",
                "expires_at": "2027-02-14T08:00:00Z",
            },
        }
        # Minimal identity: nothing about the account beyond username and role.
        assert "email" not in response.text and "@example" not in response.text
        assert raw not in response.text and row.token_digest not in response.text

    async def test_a_session_answers_for_the_session(self, api, monkeypatch, client, alice):
        signed_in(api, monkeypatch, alice)
        monkeypatch.setattr(
            "app.routers.api_tokens.get_settings",
            lambda: SimpleNamespace(MCP_ENABLED=True, LAB_ASSISTANT_ENABLED=True),
        )

        data = (await client.get(f"{TOKENS}/connection")).json()["data"]

        assert data == {
            "enabled": True,
            "assistant_enabled": True,
            "endpoint": "/mcp",
            "allowed_roles": ["admin", "editor", "user"],
            "auth": "session",
            "identity": {"username": "alice", "role": "user"},
            "scopes": [],
            "token": None,
        }

    async def test_a_disabled_endpoint_is_a_successful_answer_that_says_so(self, api, monkeypatch, client, alice):
        """How the page tells "disabled" from "connected": not an error, a
        200 whose ``enabled`` is false — an unusable credential is the 401."""
        signed_in(api, monkeypatch, alice)

        response = await client.get(f"{TOKENS}/connection")

        assert response.status_code == 200
        assert response.json()["data"]["enabled"] is False
        assert response.json()["data"]["assistant_enabled"] is False

    async def test_an_undefined_deployment_switch_is_unknown_not_off(self, api, monkeypatch, client, alice):
        signed_in(api, monkeypatch, alice)
        monkeypatch.setattr("app.routers.api_tokens.get_settings", lambda: SimpleNamespace())

        data = (await client.get(f"{TOKENS}/connection")).json()["data"]

        assert (data["enabled"], data["assistant_enabled"], data["endpoint"]) == (None, None, "/mcp")

    async def test_an_invalid_or_expired_credential_is_a_401(self, client, engine, clock):
        seed(engine, user_row("alice"))
        _, raw = await issue(AsyncFacade(engine), account("alice"), expires_in_days=1)
        malformed = "nova_pat_" + "z" * 43

        invalid = await client.get(f"{TOKENS}/connection", headers=bearer(malformed))
        clock.now += 2 * DAY
        expired = await client.get(f"{TOKENS}/connection", headers=bearer(raw))

        for response in (invalid, expired):
            assert response.status_code == 401, response.text
            assert detail(response)["code"] == 401
            assert set(response.json()) == {"detail"}
            assert 'error="invalid_token"' in response.headers["www-authenticate"]
        assert raw not in expired.text and malformed not in invalid.text

    @pytest.mark.parametrize("configured", [["admin"], []])
    async def test_the_configured_roles_are_published_and_enforced_for_tokens(
        self, api, client, engine, monkeypatch, configured
    ):
        seed(engine, user_row("alice"))
        _, raw = await issue(AsyncFacade(engine), account("alice"))
        monkeypatch.setattr(
            "app.routers.api_tokens.get_settings",
            lambda: SimpleNamespace(MCP_ENABLED=True, MCP_ALLOWED_ROLES=configured),
        )

        refused = await client.get(f"{TOKENS}/connection", headers=bearer(raw))

        assert refused.status_code == 403
        assert detail(refused)["reason"] == "role_not_allowed"
        assert raw not in refused.text
        # The page learns the real list, and a session is answered, not refused.
        signed_in(api, monkeypatch, account("alice"))
        session = (await client.get(f"{TOKENS}/connection")).json()["data"]
        assert session["allowed_roles"] == configured
        assert (await client.get(TOKENS)).json()["data"]["settings"]["allowed_roles"] == configured

    async def test_an_admitted_role_verifies_and_a_disabled_endpoint_outranks_the_role(
        self, client, engine, monkeypatch
    ):
        seed(engine, user_row("alice"))
        _, raw = await issue(AsyncFacade(engine), account("alice"))
        settings = SimpleNamespace(MCP_ENABLED=True, MCP_ALLOWED_ROLES=["user"])
        monkeypatch.setattr("app.routers.api_tokens.get_settings", lambda: settings)

        assert (await client.get(f"{TOKENS}/connection", headers=bearer(raw))).status_code == 200
        settings.MCP_ENABLED, settings.MCP_ALLOWED_ROLES = False, ["admin"]
        off = await client.get(f"{TOKENS}/connection", headers=bearer(raw))

        assert off.status_code == 200 and off.json()["data"]["enabled"] is False

    async def test_a_valid_token_whose_scopes_no_longer_count_still_verifies(self, client, engine):
        seed(engine, user_row("root", "admin"))
        _, raw = await issue(AsyncFacade(engine), account("root", "admin"), scopes=["admin"])
        touch(engine, User, "root", role="user")

        data = (await client.get(f"{TOKENS}/connection", headers=bearer(raw))).json()["data"]

        assert data["scopes"] == [] and data["token"]["granted_scopes"] == ["admin"]
        assert data["identity"] == {"username": "root", "role": "user"}


# ---------------------------------------------------------------------------
# The migration
# ---------------------------------------------------------------------------


def _migration():
    spec = importlib.util.spec_from_file_location("api_tokens_migration", MIGRATION)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class TestMigration:
    def test_the_upgrade_builds_exactly_what_the_model_declares(self):
        migration = _migration()
        engine = create_engine("sqlite://")
        with engine.begin() as connection:
            User.__table__.create(connection)
            with Operations.context(MigrationContext.configure(connection)):
                migration.upgrade()
            inspector = inspect(connection)
            table = ApiToken.__table__

            assert inspector.get_pk_constraint("api_tokens") == {"constrained_columns": ["id"], "name": None}
            columns = inspector.get_columns("api_tokens")
            assert [column["name"] for column in columns] == [column.name for column in table.columns]
            assert [column["nullable"] for column in columns] == [column.nullable for column in table.columns]
            assert inspector.get_foreign_keys("api_tokens") == [
                {
                    "name": None,
                    "constrained_columns": ["user_username"],
                    "referred_schema": None,
                    "referred_table": "users",
                    "referred_columns": ["username"],
                    "options": {"ondelete": "CASCADE"},
                }
            ]
            assert sorted((index["name"], bool(index["unique"])) for index in inspector.get_indexes("api_tokens")) == [
                ("ix_api_tokens_token_digest", True),
                ("ix_api_tokens_user_username", False),
            ]
            # No drift in either direction, by Alembic's own comparison.
            diffs = compare_metadata(
                MigrationContext.configure(connection, opts={"compare_type": True}), Base.metadata
            )
            assert [diff for diff in diffs if getattr(diff[1], "name", None) == "api_tokens"] == []

            with Operations.context(MigrationContext.configure(connection)):
                migration.downgrade()

            assert "api_tokens" not in inspect(connection).get_table_names()
            assert "users" in inspect(connection).get_table_names()
        engine.dispose()

    def test_the_revision_chains_from_the_lab_build_merge(self):
        config = Config(str(BACKEND / "alembic.ini"))
        config.set_main_option("script_location", str(BACKEND / "alembic"))
        script = ScriptDirectory.from_config(config).get_revision("b7c41e9a438d")

        assert script.down_revision == "a436e4f1b7c2"
        assert script.doc.startswith("Personal access tokens")
        assert script.path == str(MIGRATION)
