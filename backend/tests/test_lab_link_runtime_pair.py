"""#473: paired link runtime control — ``POST /api/labs/{lab}/link-runtime``.

One request checks, saves and enforces the settings of one or two link
endpoints, typically both ends of a point-to-point link: one lab revision
for all of them, or nothing. A failure part-way puts the lab file back and
gives every endpoint already changed on the host its previous settings
again; when that cannot be done the request says which endpoints may not
match their saved settings. The host, the runtime registry and QMP are the
fakes of ``test_lab_link_runtime_api``.
"""

from __future__ import annotations

import contextlib
from types import SimpleNamespace

import pytest
import pytest_asyncio
from fastapi import FastAPI
from fastapi.routing import APIRoute
from httpx import ASGITransport, AsyncClient

from app.dependencies import get_current_user
from app.routers import lab_link_runtime, labs, links
from app.services import host_net, lab_link_runtime as service_module, runtime_mutex
from app.services.lab_link_runtime import EndpointChange
from app.services.lab_lock import LabLockTimeout
from tests.test_lab_link_runtime_api import (  # noqa: F401 - env is a fixture
    ACKNOWLEDGED,
    CLEAN,
    LAB,
    LAB_ID,
    SHAPED,
    SHAPED_QUANTITY,
    ZERO,
    _admin,
    _control,
    _lab,
    _running,
    _save_control,
    _tap,
    _write_lab,
    env,
)

pytestmark = pytest.mark.asyncio

PAIR_URL = f"/api/labs/{LAB}/link-runtime"
SINGLE_URL = f"/api/labs/{LAB}/links/lnk_1/runtime"


@pytest_asyncio.fixture
async def client(env):
    app = FastAPI()
    app.include_router(lab_link_runtime.router)
    app.include_router(lab_link_runtime.paired_router)
    app.include_router(links.router)
    app.add_exception_handler(labs.LabAccessDenied, labs.lab_access_denied_handler)
    app.dependency_overrides[get_current_user] = _admin
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as api:
        yield SimpleNamespace(http=api, app=app)
    app.dependency_overrides.clear()


def _target(link_id: str, node_id: int, interface_index: int = 0, **settings) -> dict:
    return {"link_id": link_id, "interface": {"node_id": node_id, "interface_index": interface_index}, **settings}


def _pair(*targets: dict, expected_revision: int = 7, **extra) -> dict:
    return {"expected_revision": expected_revision, "targets": list(targets), **extra}


def _post(client, body: dict):
    return client.http.post(PAIR_URL, json=body)


def _both(**settings) -> tuple[dict, dict]:
    """Both ends of one link between node 1 and node 2."""
    return _target("lnk_1", 1, **settings), _target("lnk_2", 2, **settings)


def _both_running(env) -> tuple[dict, dict]:
    return _running(env, 1), _running(env, 2)


def _refuse_shaping(env, monkeypatch, refuse) -> list[tuple]:
    """Let ``refuse(tap, attempt)`` decide which shaping commands the host refuses."""
    keep = env.host.tap_shape_set
    attempts: list[tuple] = []

    def shaping(tap, **values):
        attempts.append((tap, values))
        if refuse(tap, sum(1 for name, _ in attempts if name == tap)):
            env.host.calls.append(("set", tap, *values.values()))
            raise host_net.HostNetError(f"RTNETLINK answers: refused on {tap}")
        return keep(tap, **values)

    monkeypatch.setattr(host_net, "tap_shape_set", shaping)
    return attempts


# -- registration --------------------------------------------------------------


def test_the_paired_route_is_one_post_on_the_lab():
    routes = [route for route in lab_link_runtime.paired_router.routes if isinstance(route, APIRoute)]
    assert [(route.path, sorted(route.methods)) for route in routes] == [
        ("/api/labs/{lab_path:path}/link-runtime", ["POST"]),
    ]
    [route] = routes
    assert any(getattr(dep.dependency, "__name__", "") == "require_lab_access" for dep in route.dependencies)
    assert route.response_model is lab_link_runtime.LinkRuntimePairResponse
    assert lab_link_runtime.paired_router.tags == ["links"]


def test_the_app_serves_the_paired_route_before_the_labs_catch_all():
    from app.main import app

    paths = [(route.path, sorted(route.methods)) for route in app.routes if isinstance(route, APIRoute)]
    paired = paths.index(("/api/labs/{lab_path:path}/link-runtime", ["POST"]))
    assert paired < paths.index(("/api/labs/{lab_path:path}", ["GET"]))


def test_openapi_publishes_the_paired_request_report_and_refusals():
    app = FastAPI()
    app.include_router(lab_link_runtime.paired_router)
    spec = app.openapi()
    operation = spec["paths"]["/api/labs/{lab_path}/link-runtime"]["post"]
    assert operation["summary"]
    assert operation["responses"]["200"]["content"]["application/json"]["schema"] == {
        "$ref": "#/components/schemas/LinkRuntimePairResponse",
    }
    assert {"200", "401", "403", "404", "409", "422", "500", "503"} <= set(operation["responses"])
    for code in ("409", "422", "500"):
        assert operation["responses"][code]["content"]["application/json"]["schema"] == {
            "$ref": "#/components/schemas/LinkRuntimePairErrorResponse",
        }
    assert "reconciliation_required" in operation["responses"]["500"]["description"]
    assert "duplicate_target" in operation["responses"]["422"]["description"]
    schemas = spec["components"]["schemas"]
    request = schemas["LinkRuntimePairRequest"]
    assert request["additionalProperties"] is False
    assert set(request["required"]) == {"expected_revision", "targets"}
    targets = request["properties"]["targets"]
    assert (targets["minItems"], targets["maxItems"]) == (1, 2)
    assert targets["items"] == {"$ref": "#/components/schemas/LinkRuntimeTarget"}
    target = schemas["LinkRuntimeTarget"]
    assert target["additionalProperties"] is False and set(target["required"]) == {"link_id", "interface"}
    for field, bound in (("delay_ms", 10000), ("jitter_ms", 1000), ("loss_pct", 100), ("bandwidth_kbps", 10000000)):
        number = target["properties"][field]["anyOf"][0]
        assert (number["type"], number["minimum"], number["maximum"]) == ("integer", 0, bound)
    result = schemas["LinkRuntimePairResult"]["properties"]
    # FastAPI names the report -Input/-Output, as it does for the single-link route.
    assert result["results"]["items"]["$ref"].startswith("#/components/schemas/LinkRuntimeResult")
    assert "failed_targets" in schemas["LinkRuntimePairFailure"]["properties"]
    assert not [name for name in schemas if name.startswith("_")]


# -- request validation --------------------------------------------------------


@pytest.mark.parametrize("body", [
    {"expected_revision": 7},                                                         # no targets
    {"expected_revision": 7, "targets": []},
    {"expected_revision": 7, "targets": [_target("lnk_1", 1), _target("lnk_2", 2), _target("lnk_4", 1, 1)]},
    {"targets": [_target("lnk_1", 1)]},                                               # no revision
    {"expected_revision": 7, "targets": [{"interface": {"node_id": 1, "interface_index": 0}}]},
    {"expected_revision": 7, "targets": [{"link_id": "", "interface": {"node_id": 1, "interface_index": 0}}]},
    {"expected_revision": 7, "targets": [_target("lnk_1", 1, delay_ms="5")]},
    {"expected_revision": 7, "targets": [_target("lnk_1", 1, loss_pct=101)]},
    {"expected_revision": 7, "targets": [_target("lnk_1", 1, tap="eth0")]},
    {"expected_revision": 7, "targets": [_target("lnk_1", 1)], "mode": "force"},
    {"expected_revision": 7, "targets": [_target("lnk_1", 1)], "host": "rack-b"},
])
async def test_an_invalid_paired_request_is_refused_before_anything_runs(client, env, body):
    before = env.file.read_bytes()

    response = await _post(client, body)

    assert response.status_code == 422, response.text
    assert isinstance(response.json()["detail"], list)
    assert env.file.read_bytes() == before and env.host.calls == []


@pytest.mark.parametrize("second", [_target("lnk_1", 1, delay_ms=9), _target("lnk_2", 1)])
async def test_the_same_interface_twice_is_a_duplicate_target(client, env, second):
    before = env.file.read_bytes()

    response = await _post(client, _pair(_target("lnk_1", 1, delay_ms=5), second))

    assert response.status_code == 422, response.text
    failure = response.json()
    assert (failure["status"], failure["reason"]) == ("fail", "duplicate_target")
    assert failure["data"] == {"interface": {"node_id": 1, "interface_index": 0}}
    assert env.file.read_bytes() == before and env.host.calls == []


async def test_the_service_refuses_more_than_two_endpoints(env):
    requests = [EndpointChange("lnk_1", (1, 0), {}), EndpointChange("lnk_2", (2, 0), {}),
                EndpointChange("lnk_4", (1, 1), {})]

    with pytest.raises(ValueError):
        await service_module.lab_link_runtime.apply_pair(LAB, requests, expected_revision=7)
    with pytest.raises(ValueError):
        await service_module.lab_link_runtime.apply_pair(LAB, [], expected_revision=7)
    with pytest.raises(ValueError):
        await service_module.lab_link_runtime.apply_pair(LAB, requests[:1], expected_revision=7, mode="force")


@pytest.mark.parametrize("mode", ["preflight", "apply"])
async def test_a_stale_revision_is_refused_and_nothing_changes(client, env, mode):
    before = env.file.read_bytes()

    response = await _post(client, _pair(*_both(delay_ms=5), expected_revision=6, mode=mode))

    assert response.status_code == 409, response.text
    failure = response.json()
    assert (failure["code"], failure["reason"]) == (409, "revision_mismatch")
    assert failure["data"] == {"current_revision": 7, "expected_revision": 6}
    assert env.file.read_bytes() == before and env.host.calls == [] and env.events == []


async def test_an_interface_that_is_not_the_link_s_endpoint_is_refused(client, env):
    response = await _post(client, _pair(_target("lnk_1", 1), _target("lnk_2", 1, 1)))

    assert response.status_code == 422, response.text
    assert response.json()["reason"] == "interface_mismatch"
    assert response.json()["data"] == {"interface": {"node_id": 2, "interface_index": 0}}


async def test_invalid_settings_name_the_link_and_nothing_is_saved(client, env):
    _save_control(env, "lnk_2", delay_ms=50, jitter_ms=5)
    before = env.file.read_bytes()

    response = await _post(client, _pair(_target("lnk_1", 1, delay_ms=10), _target("lnk_2", 2, delay_ms=2)))

    assert response.status_code == 422, response.text
    failure = response.json()
    assert (failure["reason"], failure["data"]) == ("invalid_settings", {"link_id": "lnk_2"})
    assert "jitter_ms (5) must not exceed delay_ms (2)" in failure["message"]
    assert env.file.read_bytes() == before


async def test_a_missing_link_or_node_is_not_found(client, env):
    response = await _post(client, _pair(_target("lnk_1", 1), _target("lnk_none", 2)))
    assert response.status_code == 404 and response.json()["reason"] == "link_missing"

    document = _lab(env)
    document["nodes"].pop("2")
    _write_lab(env, document)
    response = await _post(client, _pair(*_both()))
    assert response.status_code == 404 and response.json()["reason"] == "node_missing"


# -- preflight -----------------------------------------------------------------


async def test_preflight_reports_each_endpoint_and_changes_nothing(client, env, audit_events):
    _running(env, 1)
    env.host.shape(_tap(1, 0), delay_ms=30)
    before = env.file.read_bytes()

    response = await _post(client, _pair(*_both(delay_ms=50), mode="preflight"))

    assert response.status_code == 200, response.text
    body = response.json()
    data = body["data"]
    assert (data["lab"], data["mode"], data["revision"], data["changed"]) == (f"/{LAB}", "preflight", 7, True)
    first, second = data["results"]
    assert (first["link_id"], second["link_id"]) == ("lnk_1", "lnk_2")
    assert all(result["mode"] == "preflight" and result["outcome"] == "supported" for result in data["results"])
    assert first["observed"]["impairment"] == {"qdisc": "netem", **ZERO, "delay_ms": 30}
    assert (first["verification"], second["verification"]) == ("mismatch", "pending")
    assert body["status"] == "partial"  # the running endpoint does not hold the request yet
    assert env.file.read_bytes() == before
    assert env.host.sets == [] and env.registry.carrier_flips() == []
    assert env.events == [] and audit_events == []


async def test_preflight_reports_an_unsupported_endpoint_without_refusing(client, env):
    response = await _post(client, _pair(_target("lnk_1", 1, delay_ms=5), _target("lnk_3", 3, delay_ms=5),
                                         mode="preflight"))

    assert response.status_code == 200, response.text
    first, second = response.json()["data"]["results"]
    assert (first["outcome"], second["outcome"]) == ("supported", "unsupported")
    assert [reason["code"] for reason in second["reasons"]] == ["unsupported_runtime"]


# -- applying ------------------------------------------------------------------


async def test_both_stopped_endpoints_are_saved_under_one_revision(client, env, audit_events):
    # Request order is report order, whatever the interface order.
    response = await _post(client, _pair(_target("lnk_2", 2, delay_ms=20), _target("lnk_1", 1, up=False)))

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["status"] == "success"
    data = body["data"]
    assert (data["mode"], data["revision"], data["changed"]) == ("apply", 8, True)
    assert [result["link_id"] for result in data["results"]] == ["lnk_2", "lnk_1"]
    for result in data["results"]:
        assert (result["outcome"], result["verification"], result["revision"]) == ("pending", "pending", 8)
    assert data["results"][0]["desired"] == {"up": True, **ZERO, "delay_ms": 20}
    assert data["results"][1]["desired"] == {"up": False, **ZERO}
    assert "lnk_2" in body["message"] and "lnk_1" in body["message"]

    document = _lab(env)
    assert document["meta"]["revision"] == 8  # one write for both
    assert _control(document, "lnk_2")["delay_ms"] == 20 and _control(document, "lnk_1")["up"] is False
    assert env.host.calls == [] and env.registry.qmp == []
    assert [(event.event, event.target_id) for event in audit_events] == [
        ("link.control", "lnk_2"), ("link.control", "lnk_1"),
    ]
    assert [(event_type, payload["link"]["id"], payload["revision"]) for _, event_type, payload in env.events] == [
        ("link_updated", "lnk_2", 8), ("link_updated", "lnk_1", 8),
    ]


async def test_both_running_endpoints_are_enforced_and_reported(client, env, audit_events):
    first_record, second_record = _both_running(env)

    response = await _post(client, _pair(_target("lnk_1", 1, **SHAPED_QUANTITY), _target("lnk_2", 2, up=False)))

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["status"] == "success"
    first, second = body["data"]["results"]
    assert (first["outcome"], first["verification"], first["revision"]) == ("completed", "acknowledged", 8)
    assert first["observed"]["impairment"] == SHAPED
    assert (second["outcome"], second["verification"]) == ("completed", "acknowledged")
    assert second["observed"]["impairment"] == CLEAN
    assert any(note.startswith(ACKNOWLEDGED) for note in first["notes"])
    # Each endpoint, in request order, gets its own derived TAP and carrier.
    assert env.host.sets == [("set", _tap(1, 0), 50, 5, 1, 10000), ("set", _tap(2, 0), 0, 0, 0, 0)]
    assert env.registry.carrier_flips() == [("set_link", 1, 0, True), ("set_link", 2, 0, False)]
    assert first_record["shaped_taps"] == [_tap(1, 0)] and second_record["shaped_taps"] == []
    assert _lab(env)["meta"]["revision"] == 8
    assert [(e.target_id, e.detail["outcome"]) for e in audit_events] == [
        ("lnk_1", "completed"), ("lnk_2", "completed"),
    ]


async def test_one_unchanged_endpoint_shares_the_one_new_revision(client, env, audit_events):
    _save_control(env, "lnk_1", delay_ms=50)

    response = await _post(client, _pair(_target("lnk_1", 1, delay_ms=50), _target("lnk_2", 2, delay_ms=10)))

    data = response.json()["data"]
    first, second = data["results"]
    assert (data["revision"], data["changed"]) == (8, True)
    assert (first["changed"], first["outcome"], first["revision"]) == (False, "unchanged", 8)
    assert (second["changed"], second["outcome"]) == (True, "pending")
    assert [event.target_id for event in audit_events] == ["lnk_2"]
    assert [payload["link"]["id"] for _, _, payload in env.events] == ["lnk_2"]


async def test_nothing_new_writes_nothing(client, env, audit_events):
    _save_control(env, "lnk_1", delay_ms=50)
    before = env.file.read_bytes()

    response = await _post(client, _pair(_target("lnk_1", 1, delay_ms=50), _target("lnk_2", 2)))

    data = response.json()["data"]
    assert (data["revision"], data["changed"]) == (7, False)
    assert [result["outcome"] for result in data["results"]] == ["unchanged", "unchanged"]
    assert env.file.read_bytes() == before and audit_events == [] and env.events == []


async def test_a_single_endpoint_is_a_valid_paired_request(client, env):
    response = await _post(client, _pair(_target("lnk_1", 1, delay_ms=5)))

    assert response.status_code == 200, response.text
    data = response.json()["data"]
    assert (data["revision"], [r["link_id"] for r in data["results"]]) == (8, ["lnk_1"])


async def test_one_unsupported_endpoint_refuses_the_pair_and_saves_nothing(client, env, audit_events):
    _running(env, 1)
    before = env.file.read_bytes()

    response = await _post(client, _pair(_target("lnk_1", 1, delay_ms=5), _target("lnk_3", 3, delay_ms=5)))

    assert response.status_code == 422, response.text
    failure = response.json()
    assert (failure["code"], failure["status"], failure["reason"]) == (422, "fail", "unsupported")
    assert "lnk_3" in failure["message"]
    first, second = failure["data"]["results"]
    assert (first["link_id"], first["supported"], first["outcome"]) == ("lnk_1", True, "supported")
    assert any("another endpoint of the request cannot be controlled" in note for note in first["notes"])
    assert (second["link_id"], second["supported"], second["outcome"]) == ("lnk_3", False, "unsupported")
    assert [reason["code"] for reason in second["reasons"]] == ["unsupported_runtime"]
    assert env.file.read_bytes() == before
    assert env.host.sets == [] and env.registry.carrier_flips() == []
    assert audit_events == [] and env.events == []


async def test_a_start_in_flight_on_either_endpoint_is_busy(client, env):
    env.registry.starting.add((LAB_ID, 2))
    before = env.file.read_bytes()

    response = await _post(client, _pair(*_both(delay_ms=5)))

    assert response.status_code == 409 and response.json()["reason"] == "busy"
    assert env.file.read_bytes() == before


async def test_the_interface_mutexes_are_taken_in_one_order(client, env, monkeypatch):
    taken: list[tuple] = []
    acquire = runtime_mutex.runtime_mutex.acquire

    def recording(lab_id, node_id, interface_index, **kwargs):
        taken.append((lab_id, node_id, interface_index))
        return acquire(lab_id, node_id, interface_index, **kwargs)

    monkeypatch.setattr(runtime_mutex.runtime_mutex, "acquire", recording)

    response = await _post(client, _pair(_target("lnk_2", 2, delay_ms=5), _target("lnk_1", 1, delay_ms=5)))

    assert response.status_code == 200, response.text
    assert taken == [(LAB_ID, 1, 0), (LAB_ID, 2, 0)]


@pytest.mark.parametrize("held", [(1, 0), (2, 0)])
async def test_a_change_in_flight_on_either_interface_makes_the_pair_busy(client, env, monkeypatch, held):
    monkeypatch.setattr(runtime_mutex, "DEFAULT_ACQUIRE_TIMEOUT_S", 0.2)
    before = env.file.read_bytes()
    with runtime_mutex.runtime_mutex.acquire_sync(LAB_ID, *held):
        response = await _post(client, _pair(*_both(delay_ms=5)))

    assert response.status_code == 409 and response.json()["reason"] == "busy"
    assert env.file.read_bytes() == before and env.host.calls == []


async def test_a_locked_lab_is_busy_with_retry_after(client, env, monkeypatch):
    @contextlib.asynccontextmanager
    async def locked(*_args, **_kwargs):
        raise LabLockTimeout("Could not acquire lock on lab x within 5.0s")
        yield  # pragma: no cover

    monkeypatch.setattr(service_module, "locked_lab_async", locked)
    response = await _post(client, _pair(*_both(delay_ms=5)))

    assert response.status_code == 503 and response.headers["Retry-After"] == "2"
    assert response.json()["reason"] == "busy"


# -- failure and compensation --------------------------------------------------


async def test_a_failure_on_the_second_endpoint_restores_the_lab_and_the_first(
    client, env, monkeypatch, audit_events,
):
    _save_control(env, "lnk_1", delay_ms=20)
    _both_running(env)
    env.host.shape(_tap(1, 0), delay_ms=20)
    before = _lab(env)
    _refuse_shaping(env, monkeypatch, lambda tap, attempt: tap == _tap(2, 0))

    response = await _post(client, _pair(*_both(delay_ms=50)))

    assert response.status_code == 500, response.text
    failure = response.json()
    assert (failure["code"], failure["status"], failure["reason"]) == (500, "fail", "failed")
    assert "lnk_2" in failure["message"] and "given its previous settings again" in failure["message"]
    # The lab file is as it was, revision and saved record included.
    assert _lab(env) == before and _lab(env)["meta"]["revision"] == 7
    # The first endpoint was shaped, then given its previous control again.
    assert env.host.sets == [
        ("set", _tap(1, 0), 50, 0, 0, 0), ("set", _tap(2, 0), 50, 0, 0, 0), ("set", _tap(1, 0), 20, 0, 0, 0),
    ]
    assert env.host.taps[_tap(1, 0)]["delay_ms"] == 20
    first, second = failure["data"]["results"]
    assert (first["outcome"], first["revision"], first["changed"]) == ("failed", 7, False)
    assert first["desired"] == first["previous"] == {"up": True, **ZERO, "delay_ms": 20}
    assert first["observed"]["impairment"] == {"qdisc": "netem", **ZERO, "delay_ms": 20}
    assert first["verification"] == "acknowledged"
    assert any("taken back" in note for note in first["notes"])
    assert second["outcome"] == "failed" and second["desired"] == {"up": True, **ZERO}
    assert any("refused on" in note and "was put back" in note for note in second["notes"])
    assert audit_events == [] and env.events == []


async def test_a_failed_paired_reset_restores_the_previous_advanced_profile(client, env, monkeypatch):
    profile = {"version": 1, "duplicate_pct": 1.25, "queue_limit_packets": 1234}
    _save_control(env, "lnk_1", delay_ms=20, advanced=profile)
    _both_running(env)
    assert service_module.converge_at_start(_lab(env), LAB_ID, 1, {0: _tap(1, 0)}) == [_tap(1, 0)]
    tap = _tap(1, 0)
    previous = env.host.taps[tap]["advanced"]
    before = _lab(env)
    _refuse_shaping(env, monkeypatch, lambda name, attempt: name == _tap(2, 0))

    response = await _post(client, _pair(
        _target("lnk_1", 1, reset_impairment=True),
        _target("lnk_2", 2, advanced={"version": 1, "duplicate_pct": 3}),
    ))
    assert response.status_code == 500, response.text
    assert response.json()["reason"] == "failed"
    first, second = response.json()["data"]["results"]
    assert first["verification"] == "acknowledged"
    assert second["outcome"] == "failed"
    assert _lab(env) == before
    assert env.host.advanced_sets == [(tap, previous), (tap, None), (tap, previous)]
    assert env.host.taps[tap]["advanced"] == previous


async def test_paired_rollback_restores_carrier_without_replacing_the_jitter_queue(client, env, monkeypatch):
    profile = {"version": 1, "jitter_distribution": "normal"}
    _save_control(env, "lnk_1", delay_ms=20, jitter_ms=5, advanced=profile)
    _both_running(env)
    tap = _tap(1, 0)
    assert service_module.converge_at_start(_lab(env), LAB_ID, 1, {0: tap}) == [tap]
    original = env.host.taps[tap]["advanced"]
    before = _lab(env)
    attempts = _refuse_shaping(env, monkeypatch, lambda name, attempt: name == _tap(2, 0))

    response = await _post(client, _pair(_target("lnk_1", 1, up=False), _target("lnk_2", 2, delay_ms=10)))

    assert response.status_code == 500, response.text
    assert response.json()["reason"] == "failed"
    assert _lab(env) == before
    assert [name for name, _ in attempts] == [_tap(2, 0)]
    assert env.host.taps[tap]["advanced"] is original
    assert env.registry.carrier_flips() == [("set_link", 1, 0, False), ("set_link", 1, 0, True)]


async def test_a_node_held_by_another_operation_makes_the_pair_busy_and_puts_the_first_back(
    client, env, monkeypatch,
):
    _both_running(env)
    before = _lab(env)
    acquire_node = runtime_mutex.runtime_mutex.acquire_node_sync

    def contended(lab_id, node_id, **kwargs):
        if int(node_id) == 2:
            raise runtime_mutex.RuntimeMutexContention(lab_id, node_id, -1, 2.0)
        return acquire_node(lab_id, node_id, **kwargs)

    monkeypatch.setattr(runtime_mutex.runtime_mutex, "acquire_node_sync", contended)

    response = await _post(client, _pair(*_both(delay_ms=50)))

    # A start, stop or reconcile holding the node is a retry, not a host refusal.
    assert response.status_code == 409, response.text
    assert response.json()["reason"] == "busy"
    assert _lab(env) == before
    assert env.host.sets == [("set", _tap(1, 0), 50, 0, 0, 0), ("set", _tap(1, 0), 0, 0, 0, 0)]


async def test_a_failure_on_the_first_endpoint_leaves_the_second_untouched(client, env, monkeypatch):
    _both_running(env)
    before = _lab(env)
    _refuse_shaping(env, monkeypatch, lambda tap, attempt: tap == _tap(1, 0))

    response = await _post(client, _pair(*_both(delay_ms=50)))

    assert response.status_code == 500 and response.json()["reason"] == "failed"
    assert _lab(env) == before
    assert env.host.sets == [("set", _tap(1, 0), 50, 0, 0, 0)]  # the second endpoint was never attempted
    first, second = response.json()["data"]["results"]
    assert any("Not attempted" in note for note in second["notes"])


async def test_a_failed_compensation_requires_reconciliation(client, env, monkeypatch, audit_events):
    _both_running(env)
    before = _lab(env)
    # The second endpoint fails, and so does putting the first one back.
    _refuse_shaping(env, monkeypatch, lambda tap, attempt: tap == _tap(2, 0) or attempt > 1)

    response = await _post(client, _pair(*_both(delay_ms=50)))

    assert response.status_code == 500, response.text
    failure = response.json()
    assert (failure["status"], failure["reason"]) == ("fail", "reconciliation_required")
    assert failure["data"]["failed_targets"] == ["lnk_1"]
    assert "lnk_1" in failure["message"] and "apply the settings again or reset them" in failure["message"]
    assert _lab(env) == before
    first, second = failure["data"]["results"]
    # Read back after the attempt: the first endpoint still holds the new shaping.
    assert first["outcome"] == "failed" and first["verification"] == "mismatch"
    assert first["observed"]["impairment"] == {"qdisc": "netem", **ZERO, "delay_ms": 50}
    assert any("may still hold the new ones" in note for note in first["notes"])
    assert second["outcome"] == "failed"
    assert audit_events == [] and env.events == []


async def test_an_endpoint_that_cannot_undo_its_own_change_requires_reconciliation(client, env, monkeypatch):
    """Up: the shaping goes first. When QEMU then refuses the carrier, the
    shaping is put back; when that fails too, the endpoint is named."""
    _both_running(env)
    env.registry.refuse_set_link = True
    _refuse_shaping(env, monkeypatch, lambda tap, attempt: attempt > 1)

    response = await _post(client, _pair(_target("lnk_1", 1, delay_ms=50)))

    assert response.status_code == 500, response.text
    assert response.json()["reason"] == "reconciliation_required"
    assert response.json()["data"]["failed_targets"] == ["lnk_1"]
    assert _control(_lab(env), "lnk_1") is None


async def test_a_node_that_stopped_needs_no_compensation(client, env, monkeypatch):
    _both_running(env)
    keep = env.host.tap_shape_set

    def shaping(tap, **values):
        if tap == _tap(2, 0):
            # Node 1 stops while the second endpoint is being shaped.
            env.registry.records.pop((LAB_ID, 1))
            raise host_net.HostNetError("refused")
        return keep(tap, **values)

    monkeypatch.setattr(host_net, "tap_shape_set", shaping)

    response = await _post(client, _pair(*_both(delay_ms=50)))

    assert response.status_code == 500 and response.json()["reason"] == "failed"
    first, _ = response.json()["data"]["results"]
    assert any("node stopped" in note for note in first["notes"])
    assert first["observed"]["node_state"] == "stopped"


# -- the single-endpoint route shares the core ---------------------------------


async def test_a_carrier_refused_after_shaping_puts_the_shaping_back(client, env):
    _running(env, 1)
    env.registry.refuse_set_link = True

    response = await client.http.post(SINGLE_URL, json={
        "interface": {"node_id": 1, "interface_index": 0}, "expected_revision": 7, "delay_ms": 50,
    })

    assert response.status_code == 500, response.text
    assert response.json()["reason"] == "failed" and "data" not in response.json()
    assert env.host.sets == [("set", _tap(1, 0), 50, 0, 0, 0), ("set", _tap(1, 0), 0, 0, 0, 0)]
    assert env.host.taps[_tap(1, 0)]["qdisc"] == CLEAN["qdisc"]
    assert _control(_lab(env), "lnk_1") is None


async def test_the_single_route_reports_reconciliation_when_nothing_can_be_put_back(client, env, monkeypatch):
    _running(env, 1)
    env.registry.refuse_set_link = True
    _refuse_shaping(env, monkeypatch, lambda tap, attempt: attempt > 1)

    response = await client.http.post(SINGLE_URL, json={
        "interface": {"node_id": 1, "interface_index": 0}, "expected_revision": 7, "delay_ms": 50,
    })

    assert response.status_code == 500, response.text
    failure = response.json()
    assert failure["reason"] == "reconciliation_required"
    assert failure["data"]["failed_targets"] == ["lnk_1"]
    [report] = failure["data"]["results"]
    assert report["observed"]["impairment"]["delay_ms"] == 50 and report["verification"] == "mismatch"
    assert _lab(env)["meta"]["revision"] == 7


# -- the link payload carries its control --------------------------------------


async def test_the_links_listing_carries_the_saved_control_after_an_apply(client, env):
    response = await _post(client, _pair(_target("lnk_1", 1, up=False, delay_ms=20, jitter_ms=5)))
    assert response.status_code == 200, response.text
    document = _lab(env)
    document["links"][1]["control"] = {"up": "yes"}  # lnk_2: not a record this service wrote
    _write_lab(env, document)

    listing = await client.http.get(f"/api/labs/{LAB}/links")

    assert listing.status_code == 200, listing.text
    by_id = {link["id"]: link for link in listing.json()["data"]}
    control = by_id["lnk_1"]["control"]
    assert {key: control[key] for key in ("up", *ZERO)} == {"up": False, **ZERO, "delay_ms": 20, "jitter_ms": 5}
    assert set(control) == {"up", *ZERO, "updated_at"}
    assert control["updated_at"] == _control(_lab(env), "lnk_1")["updated_at"]
    # No record, or one that is unusable: the key is left out.
    assert "control" not in by_id["lnk_2"] and "control" not in by_id["lnk_4"]
    # The canvases learned the same record over the WebSocket.
    [(_, event_type, payload)] = env.events
    assert (event_type, payload["link"]["control"]) == ("link_updated", control)


def test_a_serialized_link_omits_a_control_without_a_timestamp_string():
    from app.services.link_service import _serialize_link

    link = {"id": "a", "control": {"up": True, **ZERO, "updated_at": 5}}

    assert _serialize_link(link)["control"] == {"up": True, **ZERO, "updated_at": None}
    assert "control" not in _serialize_link({"id": "b"})
    assert "control" not in _serialize_link({"id": "c", "control": {"up": True, **ZERO, "delay_ms": -1}})
    # The stored record is not handed out by reference.
    assert _serialize_link(link)["control"] is not link["control"]


def test_reading_an_unusable_record_for_the_payload_logs_nothing(caplog):
    from app.services.link_service import _serialize_link

    with caplog.at_level("WARNING"):
        _serialize_link({"id": "c", "control": "broken"})

    assert caplog.records == []

