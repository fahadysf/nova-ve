# Copyright (c) 2026 Fahad Yousuf <fahadysf@gmail.com>
# SPDX-License-Identifier: Apache-2.0

"""The shared throttle for refused bearer credentials (#438): the service,
and its REST and event-WebSocket doors."""

import asyncio
from types import SimpleNamespace

import pytest
from fastapi import Depends, FastAPI
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from app import dependencies
from app.database import get_db
from app.request_context import RequestContextMiddleware
from app.routers import ws as ws_router
from app.services import auth_throttle as module
from app.services.auth_throttle import (
    FAILURE_LIMIT,
    WINDOW_SECONDS,
    AuthFailureThrottle,
    AuthThrottled,
    auth_throttle,
)

PEER = "203.0.113.9"
BAD = "nova_pat_" + "b" * 43
GOOD = "nova_pat_" + "g" * 43


@pytest.fixture
def clock():
    return SimpleNamespace(now=1000.0)


@pytest.fixture
def throttle(clock):
    return AuthFailureThrottle(clock=lambda: clock.now)


class Lookup:
    """Stands in for the database check and counts how often it is reached."""

    def __init__(self, result=None):
        self.result = result
        self.calls = 0

    async def __call__(self):
        self.calls += 1
        return self.result


async def fail(throttle, count, peer=PEER):
    lookup = Lookup()
    for index in range(count):
        assert await throttle.guard(f"{BAD}{index}", lookup, peer=peer) is None
    return lookup


@pytest.mark.asyncio
class TestThrottle:
    async def test_a_blocked_address_is_refused_before_the_credential_is_checked(self, throttle):
        await fail(throttle, FAILURE_LIMIT)
        lookup = Lookup("principal")

        with pytest.raises(AuthThrottled) as refused:
            await throttle.guard(GOOD, lookup, peer=PEER)

        assert lookup.calls == 0
        assert refused.value.retry_after == WINDOW_SECONDS + 1
        assert await throttle.guard(GOOD, lookup, peer="203.0.113.10") == "principal"

    async def test_successful_checks_are_never_counted(self, throttle):
        lookup = Lookup("principal")
        for index in range(FAILURE_LIMIT * 3):
            assert await throttle.guard(f"{GOOD}{index}", lookup, peer=PEER) == "principal"
        assert throttle._failures == {} and throttle._pending == {}

    async def test_a_working_client_is_not_shut_out_by_its_neighbours_bad_tokens(self, throttle):
        working = Lookup("principal")
        await throttle.guard(GOOD, working, peer=PEER)
        await fail(throttle, FAILURE_LIMIT)

        assert await throttle.guard(GOOD, working, peer=PEER) == "principal"
        # Standing belongs to that address, and ends with the first refusal.
        await fail(throttle, FAILURE_LIMIT, peer="198.51.100.4")
        with pytest.raises(AuthThrottled):
            await throttle.guard(GOOD, working, peer="198.51.100.4")
        revoked = Lookup(None)
        assert await throttle.guard(GOOD, revoked, peer=PEER) is None
        with pytest.raises(AuthThrottled):
            await throttle.guard(GOOD, revoked, peer=PEER)
        assert revoked.calls == 1

    async def test_the_door_reopens_on_schedule_however_often_it_is_tried(self, throttle, clock):
        await fail(throttle, FAILURE_LIMIT)
        for _ in range(WINDOW_SECONDS - 1):
            clock.now += 1
            with pytest.raises(AuthThrottled) as refused:
                await throttle.guard(BAD, Lookup(), peer=PEER)
        assert refused.value.retry_after == 2
        clock.now += 1

        assert await throttle.guard(GOOD, Lookup("principal"), peer=PEER) == "principal"
        assert PEER not in throttle._failures

    async def test_a_simultaneous_burst_cannot_outrun_the_limit(self, throttle):
        release = asyncio.Event()
        reached = 0

        async def slow():
            nonlocal reached
            reached += 1
            await release.wait()

        tasks = [asyncio.create_task(throttle.guard(f"{BAD}{i}", slow, peer=PEER))
                 for i in range(FAILURE_LIMIT * 2)]
        await asyncio.sleep(0)
        release.set()
        results = await asyncio.gather(*tasks, return_exceptions=True)

        assert reached == FAILURE_LIMIT
        refused = [item for item in results if isinstance(item, AuthThrottled)]
        assert len(refused) == FAILURE_LIMIT and {item.retry_after for item in refused} == {1}
        assert throttle._pending == {}

    async def test_a_check_that_does_not_complete_counts_for_nothing(self, throttle):
        async def broken():
            raise RuntimeError("database unavailable")

        for _ in range(FAILURE_LIMIT * 2):
            with pytest.raises(RuntimeError):
                await throttle.guard(BAD, broken, peer=PEER)

        started = asyncio.Event()

        async def hung():
            started.set()
            await asyncio.Event().wait()

        task = asyncio.create_task(throttle.guard(BAD, hung, peer=PEER))
        await started.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert throttle._failures == {} and throttle._pending == {}

    async def test_memory_is_bounded_and_holds_no_credential(self, throttle, monkeypatch):
        monkeypatch.setattr(module, "MAX_PEERS", 3)
        monkeypatch.setattr(module, "MAX_FAMILIAR", 3)
        for index in range(10):
            await fail(throttle, 1, peer=f"peer-{index}")
            await throttle.guard(f"{GOOD}{index}", Lookup("principal"), peer=PEER)
        await fail(throttle, FAILURE_LIMIT - 1, peer="peer-9")

        assert list(throttle._failures) == ["peer-7", "peer-8", "peer-9"]
        assert max(len(times) for times in throttle._failures.values()) == FAILURE_LIMIT
        assert len(throttle._familiar) == 3
        assert "nova_pat_" not in repr(vars(throttle))

    async def test_an_address_still_knocking_is_the_last_one_forgotten(self, throttle, monkeypatch):
        monkeypatch.setattr(module, "MAX_PEERS", 2)
        await fail(throttle, FAILURE_LIMIT, peer="noisy")
        await fail(throttle, 1, peer="other")
        with pytest.raises(AuthThrottled):
            await throttle.guard(BAD, Lookup(), peer="noisy")
        await fail(throttle, 1, peer="newcomer")

        assert list(throttle._failures) == ["noisy", "newcomer"]


# --- the REST door --------------------------------------------------------------


def rest_app(monkeypatch):
    calls = []

    async def authenticate(_db, raw):
        calls.append(raw)
        return None

    async def no_db():
        yield None

    monkeypatch.setattr(dependencies, "authenticate_pat", authenticate)
    app = FastAPI()
    app.add_middleware(RequestContextMiddleware)
    app.dependency_overrides[get_db] = no_db

    @app.get("/who")
    async def who(user=Depends(dependencies.get_current_user)):
        return {}

    @app.get("/maybe")
    async def maybe(user=Depends(dependencies.get_optional_user)):
        return {}

    return app, calls


def from_address(app, host):
    async def asgi(scope, receive, send):
        await app({**scope, "client": (host, 50000)}, receive, send)

    return TestClient(asgi)


def bearer(token):
    return {"Authorization": f"Bearer {token}"}


@pytest.mark.parametrize("path", ["/who", "/maybe"])
def test_rest_stops_checking_refused_tokens_per_client_address(monkeypatch, path):
    app, calls = rest_app(monkeypatch)
    proxied = from_address(app, "127.0.0.1")
    first = {**bearer(BAD), "X-Forwarded-For": PEER}
    for _ in range(FAILURE_LIMIT):
        assert proxied.get("/who", headers=first).status_code == 401

    blocked = proxied.get(path, headers=first)

    assert blocked.status_code == 429
    assert blocked.json()["detail"] == {
        "code": 429, "status": "fail",
        "message": module.THROTTLED_MESSAGE, "reason": "authentication_throttled",
    }
    assert int(blocked.headers["retry-after"]) >= 1
    assert BAD not in blocked.text and len(calls) == FAILURE_LIMIT
    # Behind the same proxy, another client is still answered on its merits.
    other = {**bearer(BAD), "X-Forwarded-For": "203.0.113.10"}
    assert proxied.get("/who", headers=other).status_code == 401


def test_rest_leaves_other_credentials_unthrottled(monkeypatch):
    app, calls = rest_app(monkeypatch)
    client = from_address(app, PEER)
    for _ in range(FAILURE_LIMIT):
        client.get("/who", headers=bearer(BAD))

    assert client.get("/who").status_code == 401
    assert len(calls) == FAILURE_LIMIT


# --- the event WebSocket door ---------------------------------------------------


def test_the_event_socket_shares_the_rest_budget_and_skips_the_lookup(monkeypatch):
    app, calls = rest_app(monkeypatch)
    app.include_router(ws_router.router)

    async def socket_authenticate(_db, raw):
        calls.append(raw)
        return None

    async def fake_db():
        yield None

    monkeypatch.setattr("app.services.api_tokens.authenticate_pat", socket_authenticate)
    monkeypatch.setattr(ws_router, "get_db", fake_db)
    client = from_address(app, PEER)

    def close_code():
        with pytest.raises(WebSocketDisconnect) as closed:
            with client.websocket_connect("/ws/labs/alpha.json", headers=bearer(BAD)):
                pass
        return closed.value.code

    for _ in range(FAILURE_LIMIT - 1):
        assert close_code() == 1008
    assert client.get("/who", headers=bearer(BAD)).status_code == 401
    assert close_code() == 1013
    assert client.get("/who", headers=bearer(BAD)).status_code == 429
    assert len(calls) == FAILURE_LIMIT


def test_the_socket_counts_its_own_refusals(monkeypatch):
    app, _ = rest_app(monkeypatch)
    app.include_router(ws_router.router)

    async def refused(_db, raw):
        return None

    async def fake_db():
        yield None

    monkeypatch.setattr("app.services.api_tokens.authenticate_pat", refused)
    monkeypatch.setattr(ws_router, "get_db", fake_db)
    client = from_address(app, PEER)
    for _ in range(FAILURE_LIMIT):
        with pytest.raises(WebSocketDisconnect):
            with client.websocket_connect("/ws/labs/alpha.json", headers=bearer(BAD)):
                pass

    assert len(auth_throttle._failures[PEER]) == FAILURE_LIMIT
