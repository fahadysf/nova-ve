# Copyright (c) 2026 Fahad Yousuf <fahadysf@gmail.com>
# SPDX-License-Identifier: Apache-2.0
"""users.online reconciliation tests (#475).

The badge used to latch at login and only clear on an explicit logout, so
any session that ended by timeout stayed "online" forever. Covers the
sweep's WHERE shape (only online users with gone/expired sessions), the
rowcount handling, the validate_session self-heal, and the poller loop's
sweep-first/failure-tolerant behaviour. Uses fake sessions — no database.
"""

import asyncio
import inspect
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from sqlalchemy.dialects import postgresql

from app.services.auth_service import (
    AuthService,
    reconcile_stale_online_sessions,
)


class _FakeSession:
    """Records the executed statement; scalar hits come from ``row``."""

    def __init__(self, row=None, rowcount=0):
        self.row = row
        self.rowcount = rowcount
        self.statements = []
        self.commit = AsyncMock()
        self.execute = AsyncMock(side_effect=self._execute)

    async def _execute(self, statement, *args, **kwargs):
        self.statements.append(statement)
        if "SELECT" in str(statement):
            row = self.row
            return SimpleNamespace(scalar_one_or_none=lambda: row)
        return SimpleNamespace(rowcount=self.rowcount)

    def last_sql(self):
        return str(
            self.statements[-1].compile(
                dialect=postgresql.dialect(), compile_kwargs={"literal_binds": True}
            )
        )


def _user(**overrides):
    base = {
        "username": "lane-alpha",
        "session_token": "tok",
        "session_expires": int(time.time()) + 600,
        "online": True,
        "last_login": None,
        "ip": None,
    }
    base.update(overrides)
    return SimpleNamespace(**base)


async def test_sweep_targets_only_online_users_with_gone_or_expired_sessions():
    session = _FakeSession(rowcount=2)
    flipped = await reconcile_stale_online_sessions(session)
    assert flipped == 2
    session.commit.assert_awaited_once()
    sql = session.last_sql()
    assert "update users set" in sql.lower()
    # Only rows currently flagged online are eligible.
    assert "online IS true" in sql
    # Eligibility: no token, no expiry, or an expiry in the past.
    assert "session_token IS NULL" in sql
    assert "session_expires IS NULL" in sql
    assert "session_expires <=" in sql


async def test_sweep_reports_zero_when_nothing_matches():
    session = _FakeSession(rowcount=0)
    assert await reconcile_stale_online_sessions(session) == 0
    session.commit.assert_awaited_once()


async def test_sweep_never_reports_negative_rowcount():
    session = _FakeSession(rowcount=-1)
    assert await reconcile_stale_online_sessions(session) == 0


async def test_validate_session_self_heals_stale_offline_flag():
    user = _user(online=False)
    session = _FakeSession(row=user)
    service = AuthService(session)
    assert await service.validate_session("tok", "lane-alpha") is user
    assert user.online is True
    session.commit.assert_awaited_once()


async def test_validate_session_keeps_online_flag_when_already_true():
    user = _user(online=True)
    session = _FakeSession(row=user)
    await AuthService(session).validate_session("tok", "lane-alpha")
    assert user.online is True


async def test_expired_session_validates_to_nothing():
    session = _FakeSession(row=None)
    assert await AuthService(session).validate_session("tok", "lane-alpha") is None


async def test_login_still_marks_user_online():
    user = _user(online=False)
    session = _FakeSession()
    token = await AuthService(session).create_session(user, ip="10.0.0.9")
    assert token
    assert user.online is True
    assert user.last_login == pytest.approx(int(time.time()), abs=5)
    assert user.ip == "10.0.0.9"
    session.commit.assert_awaited_once()


async def test_logout_still_clears_online_flag():
    user = _user()
    session = _FakeSession()
    await AuthService(session).destroy_session(user)
    assert user.online is False
    assert user.session_token is None
    assert user.session_expires is None
    session.commit.assert_awaited_once()


class _FakeSessionMaker:
    def __init__(self, session):
        self.session = session
        self.calls = 0

    def __call__(self):
        self.calls += 1
        return self

    async def __aenter__(self):
        return self.session

    async def __aexit__(self, *exc):
        return False


async def test_poller_sweeps_immediately_then_sleeps(monkeypatch):
    from app.services import session_online_poller

    session = _FakeSession(rowcount=1)
    maker = _FakeSessionMaker(session)
    monkeypatch.setattr("app.database.async_session_maker", maker)
    sleeps = []

    async def fake_sleep(seconds):
        sleeps.append(seconds)
        raise asyncio.CancelledError()

    monkeypatch.setattr(session_online_poller.asyncio, "sleep", fake_sleep)
    settings = SimpleNamespace(SESSION_ONLINE_SWEEP_SECONDS=60.0)
    with pytest.raises(asyncio.CancelledError):
        await session_online_poller.run_session_online_reconcile(settings)
    assert maker.calls == 1
    assert sleeps == [60.0]


async def test_poller_survives_sweep_failures(monkeypatch):
    from app.services import session_online_poller

    maker = _FakeSessionMaker(_FakeSession())
    calls = {"n": 0}

    def failing_maker():
        calls["n"] += 1
        if calls["n"] == 1:
            raise RuntimeError("db down")
        return maker()

    monkeypatch.setattr("app.database.async_session_maker", failing_maker)
    sleeps = []

    async def fake_sleep(seconds):
        sleeps.append(seconds)
        # Let the second cycle run (the first sweep failed), then stop.
        if len(sleeps) >= 2:
            raise asyncio.CancelledError()

    monkeypatch.setattr(session_online_poller.asyncio, "sleep", fake_sleep)
    settings = SimpleNamespace(SESSION_ONLINE_SWEEP_SECONDS=60.0)
    with pytest.raises(asyncio.CancelledError):
        await session_online_poller.run_session_online_reconcile(settings)
    assert calls["n"] == 2


# pytest-asyncio runs in strict mode: mark every coroutine test, and only
# those — the marker on a plain function is itself a warning.
def _mark_coroutine_tests(namespace):
    for name, obj in list(namespace.items()):
        if name.startswith("test_") and inspect.iscoroutinefunction(obj):
            namespace[name] = pytest.mark.asyncio(obj)


_mark_coroutine_tests(globals())
