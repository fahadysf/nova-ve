"""#438: POST node lifecycle routes.

Single-node POST aliases and scoped bulk start/stop that hand every target to
the existing handlers, per-target results with a bounded observation of the
runtime state, and wipe refused until an approval can be bound to it.
"""

import asyncio
import json
import time
from pathlib import Path
from types import SimpleNamespace

import pytest
import pytest_asyncio
from fastapi.routing import APIRoute
from httpx import ASGITransport, AsyncClient

from app.database import get_db
from app.dependencies import get_current_user
from app.main import app
from app.routers import lab_operations, labs
from app.routers.labs import LegacyLabSchemaError
from app.schemas.lab_operations import MAX_SELECTED_NODES, MAX_WAIT_SECONDS
from app.services.lab_lock import LabLockTimeout
from tests.conftest import _unregistered_lab_db
from tests.test_resource_quota import _Db, _user as _quota_user, quota_env  # noqa: F401 - fixture

pytestmark = pytest.mark.asyncio

LAB = "team/exercise.json"
LAB_UUID = "71b9d980-dbe3-428d-8216-e7dc7c61b266"
BASE = f"/api/labs/{LAB}"
STARTED = {"code": 200, "status": "success", "message": "Node started (80049)."}
STOPPED = {"code": 200, "status": "success", "message": "Node stopped (80050)."}


def _node(node_id: int, name: str | None = None) -> dict:
    return {
        "id": node_id, "name": name or f"R{node_id}", "type": "qemu", "template": "router",
        "image": "router-1.0", "console": "telnet", "cpu": 1, "ram": 256, "ethernet": 2,
        "status": 0, "left": 96 * node_id, "top": 96, "interfaces": [],
    }


def _write_lab(labs_dir: Path, rel_path: str, lab_id: str, nodes: dict[int, dict]) -> None:
    path = labs_dir / rel_path
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({
        "schema": 2, "id": lab_id, "meta": {"name": "Exercise", "revision": 7},
        "viewport": {"x": 0, "y": 0, "zoom": 1.0},
        "nodes": {str(node_id): node for node_id, node in nodes.items()},
        "networks": {}, "links": [], "defaults": {"link_style": "orthogonal"},
    }))


def _admin() -> SimpleNamespace:
    return SimpleNamespace(username="alice", role="admin", html5=True, folder="/", cpu=-1, ram=-1)


def _member(folder: str) -> SimpleNamespace:
    return SimpleNamespace(username="bob", role="user", html5=True, folder=folder, cpu=-1, ram=-1)


class _Registry:
    """Runtime stand-in: which nodes are observed running, and when they become so."""

    def __init__(self) -> None:
        self.running: set[tuple[str, int]] = set()
        self.running_at: dict[int, float] = {}
        self.probes: list[int] = []

    def is_node_running(self, lab_id: str, node_id: int) -> bool:
        self.probes.append(node_id)
        due = self.running_at.get(node_id)
        if due is not None and time.monotonic() >= due:
            del self.running_at[node_id]
            self.running.add((lab_id, node_id))
        return (lab_id, node_id) in self.running


@pytest.fixture
def env(tmp_path, monkeypatch):
    labs_dir = tmp_path / "labs"
    for directory in (labs_dir, tmp_path / "images", tmp_path / "tmp", tmp_path / "templates"):
        directory.mkdir()
    settings = SimpleNamespace(
        LABS_DIR=labs_dir, IMAGES_DIR=tmp_path / "images", TMP_DIR=tmp_path / "tmp",
        TEMPLATES_DIR=tmp_path / "templates", USER_TEMPLATES_DIR=None,
        QEMU_BINARY="qemu-system-x86_64", QEMU_IMG_BINARY="qemu-img",
        DOCKER_HOST="unix:///mock-docker.sock",
    )
    for target in (
        "app.services.lab_service.get_settings", "app.services.node_runtime_service.get_settings",
        "app.services.template_service.get_settings", "app.routers.labs.get_settings",
    ):
        monkeypatch.setattr(target, lambda: settings)
    _write_lab(labs_dir, LAB, LAB_UUID, {1: _node(1), 2: _node(2), 3: _node(3)})
    _write_lab(labs_dir, "empty.json", "empty-lab", {})

    registry = _Registry()
    monkeypatch.setattr(lab_operations, "NodeRuntimeService", lambda: registry)
    sandbox = SimpleNamespace(
        settings=settings, registry=registry, calls=[], failures={}, outcomes={},
    )

    async def start_node(lab_path, node_id, *, current_user, db):
        sandbox.calls.append(("start", lab_path, node_id, current_user.username))
        if node_id in sandbox.outcomes:
            raise sandbox.outcomes[node_id]
        if node_id in sandbox.failures:
            return {"code": 400, "status": "fail", "message": sandbox.failures[node_id]}
        registry.running_at.setdefault(node_id, 0)
        return STARTED

    async def stop_node(lab_path, node_id, *, current_user, db):
        sandbox.calls.append(("stop", lab_path, node_id, current_user.username))
        if node_id in sandbox.outcomes:
            raise sandbox.outcomes[node_id]
        if node_id in sandbox.failures:
            return {"code": 400, "status": "fail", "message": sandbox.failures[node_id]}
        registry.running.discard((LAB_UUID, node_id))
        return STOPPED

    monkeypatch.setattr(labs, "start_node", start_node)
    monkeypatch.setattr(labs, "stop_node", stop_node)
    return sandbox


@pytest_asyncio.fixture
async def client(env, monkeypatch):
    user = _admin()
    app.dependency_overrides[get_current_user] = lambda: user
    app.dependency_overrides[get_db] = lambda: _unregistered_lab_db()
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as api:
        yield api
    app.dependency_overrides.pop(get_current_user, None)
    app.dependency_overrides.pop(get_db, None)


def _results(response) -> dict[int, dict]:
    return {item["node_id"]: item for item in response.json()["data"]["results"]}


# -- registration --------------------------------------------------------------


def test_post_routes_sit_beside_the_legacy_get_routes():
    methods = {}
    for route in labs.router.routes:
        if isinstance(route, APIRoute):
            methods.setdefault(route.path, set()).update(route.methods)
    for action in ("start", "stop", "wipe"):
        assert methods[f"/api/labs/{{lab_path:path}}/nodes/{{node_id}}/{action}"] == {"GET", "POST"}
        assert methods[f"/api/labs/{{lab_path:path}}/nodes/{action}"] == {"POST"}
    # The bulk start path is not swallowed by the per-node route or the catch-all.
    assert all("api/labs/api/labs" not in path for path in methods)


@pytest.mark.parametrize("first", ["app.routers.labs", "app.routers.lab_operations"])
def test_either_module_can_be_imported_first(first):
    import os
    import subprocess
    import sys

    code = (
        "import importlib, sys; importlib.import_module(sys.argv[1]);"
        "from app.routers import labs; import app.routers.lab_operations as ops;"
        "print(sum(r.endpoint is ops.start_node for r in labs.router.routes))"
    )
    environment = {**os.environ, "PYTHONDONTWRITEBYTECODE": "1"}
    out = subprocess.run([sys.executable, "-c", code, first], capture_output=True, text=True, env=environment)
    assert out.returncode == 0, out.stderr
    assert out.stdout.strip() == "1"


# -- single node ---------------------------------------------------------------


@pytest.mark.parametrize("action", ["start", "stop"])
async def test_single_node_alias_calls_the_existing_handler(client, env, action):
    if action == "stop":  # stopping a stopped node is a no-op; give it something to stop
        env.registry.running.add((LAB_UUID, 2))

    response = await client.post(f"{BASE}/nodes/2/{action}")

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["code"] == 200 and body["status"] == "success"
    assert body["message"] == ("1 node started." if action == "start" else "1 node stopped.")
    data = body["data"]
    assert (data["lab"], data["revision"], data["operation"], data["scope"]) == (
        f"/{LAB}", 7, action, "node",
    )
    assert data["summary"] == {"targets": 1, "applied": 1, "unchanged": 0, "failed": 0}
    (result,) = data["results"]
    assert result["node_id"] == 2 and result["name"] == "R2" and result["type"] == "qemu"
    assert result["outcome"] == "applied"
    assert result["before"] == ("stopped" if action == "start" else "running")
    assert result["state"] == ("running" if action == "start" else "stopped")
    assert result["code"] is None and result["message"] is None and result["timed_out"] is False
    assert env.calls == [(action, LAB, 2, "alice")]


async def test_starting_a_running_node_reports_unchanged(client, env):
    env.registry.running.add((LAB_UUID, 1))

    response = await client.post(f"{BASE}/nodes/1/start")

    result = _results(response)[1]
    assert response.json()["status"] == "success"
    assert (result["outcome"], result["before"], result["state"]) == ("unchanged", "running", "running")
    assert result["message"] == "Node was already running."


async def test_stopping_a_stopped_node_reports_unchanged(client, env):
    result = _results(await client.post(f"{BASE}/nodes/1/stop"))[1]

    assert (result["outcome"], result["before"], result["state"]) == ("unchanged", "stopped", "stopped")
    assert result["message"] == "Node was already stopped."


async def test_single_node_route_refuses_a_selection_in_the_body(client, env):
    response = await client.post(f"{BASE}/nodes/1/start", json={"node_ids": [2]})

    assert response.status_code == 422
    assert response.json()["reason"] == "node_ids_not_allowed"
    assert env.calls == []


async def test_single_node_route_answers_404_for_an_unknown_node(client, env):
    response = await client.post(f"{BASE}/nodes/99/start")

    assert response.status_code == 404
    assert response.json() == {"code": 404, "status": "fail", "message": "Node does not exist."}
    assert env.calls == []


# -- scoped bulk ---------------------------------------------------------------


async def test_selected_nodes_run_in_id_order_through_the_same_handler(client, env):
    response = await client.post(f"{BASE}/nodes/start", json={"node_ids": [3, 1]})

    assert response.status_code == 200, response.text
    data = response.json()["data"]
    assert (data["scope"], data["outcome"]) == ("selected", "success")
    assert [call[2] for call in env.calls] == [1, 3]
    assert [item["node_id"] for item in data["results"]] == [1, 3]
    assert {item["state"] for item in data["results"]} == {"running"}
    assert env.calls[0] == ("start", LAB, 1, "alice")


async def test_omitted_selection_covers_every_node(client, env):
    for body in (None, {}, {"node_ids": None}):
        env.calls.clear()
        response = await client.post(f"{BASE}/nodes/stop", json=body)

        data = response.json()["data"]
        assert (data["scope"], data["summary"]["targets"]) == ("all", 3)
        assert [call[2] for call in env.calls] == [1, 2, 3]


async def test_empty_lab_has_nothing_to_do(client, env):
    response = await client.post("/api/labs/empty.json/nodes/start")

    assert response.status_code == 200
    body = response.json()
    assert (body["status"], body["message"]) == ("success", "No nodes to start.")
    assert body["data"]["summary"] == {"targets": 0, "applied": 0, "unchanged": 0, "failed": 0}


@pytest.mark.parametrize("body", [{"node_ids": [9]}, {"node_ids": [1, 9, 10]}])
async def test_unknown_selection_is_refused_before_anything_runs(client, env, body):
    response = await client.post(f"{BASE}/nodes/start", json=body)

    assert response.status_code == 422, response.text
    failure = response.json()
    assert failure["status"] == "fail" and failure["reason"] == "unknown_nodes"
    assert failure["data"]["node_ids"] == [node_id for node_id in body["node_ids"] if node_id > 3]
    assert env.calls == []


@pytest.mark.parametrize("body", [
    {"node_ids": []}, {"node_ids": [1, 1]}, {"node_ids": [0]}, {"node_ids": [-1]}, {"node_ids": ["1"]},
    {"node_ids": [True]}, {"nodes": [1]}, {"node_ids": [1], "all": True},
    {"node_ids": list(range(1, MAX_SELECTED_NODES + 2))},
])
async def test_invalid_selection_is_a_validation_error(client, env, body):
    response = await client.post(f"{BASE}/nodes/stop", json=body)

    assert response.status_code == 422
    assert isinstance(response.json()["detail"], list)
    assert env.calls == []


@pytest.mark.parametrize("timeout", [-1, MAX_WAIT_SECONDS + 1, "soon"])
async def test_wait_is_bounded(client, env, timeout):
    response = await client.post(f"{BASE}/nodes/1/stop", params={"timeout": timeout})

    assert response.status_code == 422
    assert env.calls == []


# -- per-target results --------------------------------------------------------


async def test_one_failure_is_a_partial_result(client, env):
    env.failures[2] = "CPU quota exceeded for the lab owner: 1 in use plus 1 requested exceeds the 1 vCPU limit."

    response = await client.post(f"{BASE}/nodes/start", json={"node_ids": [1, 2, 3]})

    assert response.status_code == 200, response.text
    body = response.json()
    assert (body["code"], body["status"]) == (200, "partial")
    assert body["message"] == "2 of 3 nodes started; 1 failed."
    assert body["data"]["summary"] == {"targets": 3, "applied": 2, "unchanged": 0, "failed": 1}
    failed = _results(response)[2]
    assert (failed["outcome"], failed["code"]) == ("failed", "quota_exceeded")
    assert failed["message"] == env.failures[2]
    assert failed["state"] == "stopped"
    # The refusal of one node does not hold up the others.
    assert [call[2] for call in env.calls] == [1, 2, 3]


async def test_when_every_target_fails_the_status_is_the_refusal(client, env):
    env.failures.update({1: "bridge missing", 2: "CPU quota exceeded for the lab owner."})

    response = await client.post(f"{BASE}/nodes/start", json={"node_ids": [1, 2]})

    assert response.status_code == 400
    failure = response.json()
    assert (failure["code"], failure["status"], failure["reason"]) == (400, "fail", "runtime_error")
    assert failure["message"] == "0 of 2 nodes started: bridge missing"
    assert failure["data"]["outcome"] == "fail"
    assert [item["code"] for item in failure["data"]["results"]] == ["runtime_error", "quota_exceeded"]


async def test_cluster_refusals_keep_their_reason_and_status(client, env, monkeypatch):
    async def refused(lab_path, node_id, *, current_user, db):
        return {"code": 503, "status": "fail", "reason": "host_unreachable",
                "message": "Host rack-b is unreachable; the node's state is unknown."}

    monkeypatch.setattr(labs, "stop_node", refused)

    response = await client.post(f"{BASE}/nodes/1/stop")

    assert response.status_code == 503
    failure = response.json()
    assert (failure["code"], failure["status"], failure["reason"]) == (503, "fail", "host_unreachable")
    assert _results(response)[1]["code"] == "host_unreachable"


async def test_lab_lock_timeout_is_reported_as_busy_with_retry_after(client, env):
    env.outcomes[1] = LabLockTimeout("Could not acquire lock on lab x within 5.0s")

    response = await client.post(f"{BASE}/nodes/1/start")

    assert response.status_code == 503
    assert response.headers["Retry-After"] == "2"
    failure = response.json()
    assert failure["reason"] == "busy"
    assert failure["message"] == "0 of 1 node started: Could not acquire lock on lab x within 5.0s"


@pytest.mark.parametrize(("error", "code"), [
    (LegacyLabSchemaError(LAB), "legacy_schema"), (FileNotFoundError("exercise.json"), "lab_missing"),
])
async def test_a_lab_that_changes_under_a_bulk_request_is_reported_per_target(client, env, error, code):
    env.outcomes[2] = error

    response = await client.post(f"{BASE}/nodes/start")

    assert response.status_code == 200
    assert response.json()["status"] == "partial"
    assert _results(response)[2]["code"] == code
    assert [call[2] for call in env.calls] == [1, 2, 3]


async def test_an_unexpected_error_is_not_leaked_and_does_not_hide_other_results(client, env):
    env.outcomes[2] = RuntimeError("secret host detail")

    response = await client.post(f"{BASE}/nodes/start")

    assert response.status_code == 200
    failed = _results(response)[2]
    assert (failed["outcome"], failed["code"]) == ("failed", "internal_error")
    assert failed["message"] == "Unexpected error; see the server log."
    assert "secret" not in response.text
    assert response.json()["data"]["summary"]["applied"] == 2


async def test_long_refusals_and_large_labs_are_bounded(client, env, tmp_path):
    _write_lab(tmp_path / "labs", "big.json", "big-lab", {node_id: _node(node_id) for node_id in range(1, 502)})
    env.failures[1] = "x" * 1000

    response = await client.post("/api/labs/big.json/nodes/start")

    data = response.json()["data"]
    assert data["summary"]["targets"] == 501 and data["results_truncated"] is True
    assert len(data["results"]) == 500
    message = _results(response)[1]["message"]
    assert len(message) == 300 and message.endswith("…")


async def test_a_cancelled_request_stops_before_the_next_node(client, env, monkeypatch):
    async def cancelled(lab_path, node_id, *, current_user, db):
        env.calls.append(("start", lab_path, node_id, current_user.username))
        raise asyncio.CancelledError()

    monkeypatch.setattr(labs, "start_node", cancelled)
    request = asyncio.create_task(client.post(f"{BASE}/nodes/start"))

    with pytest.raises(asyncio.CancelledError):
        await request
    assert [call[2] for call in env.calls] == [1]


# -- bounded observation -------------------------------------------------------


@pytest.mark.parametrize(("delay", "timeout", "expected_state", "timed_out"), [
    (0.2, 3, "running", False), (None, 0.6, "stopped", True),
])
async def test_wait_observes_the_requested_state_under_one_deadline(client, env, monkeypatch, delay, timeout,
                                                                     expected_state, timed_out):
    monkeypatch.setattr(lab_operations, "POLL_INTERVAL_SECONDS", 0.05)
    async def start_node(lab_path, node_id, *, current_user, db):
        env.calls.append(("start", lab_path, node_id, current_user.username))
        if delay is not None:
            env.registry.running_at[node_id] = time.monotonic() + delay * node_id
        return STARTED
    monkeypatch.setattr(labs, "start_node", start_node)

    began = time.monotonic()
    response = await client.post(f"{BASE}/nodes/start", json={"node_ids": [1, 2]}, params={"timeout": timeout})
    elapsed = time.monotonic() - began

    assert response.status_code == 200, response.text
    results = _results(response)
    assert {results[node_id]["state"] for node_id in (1, 2)} == {expected_state}
    assert {results[node_id]["timed_out"] for node_id in (1, 2)} == {timed_out}
    # One deadline for the selection: the wait ends when the state is reached or the timeout passes.
    assert elapsed < timeout + 1.5


async def test_failed_targets_are_not_waited_for(client, env, monkeypatch):
    monkeypatch.setattr(lab_operations, "POLL_INTERVAL_SECONDS", 0.05)
    env.failures[1] = "bridge missing"

    response = await client.post(f"{BASE}/nodes/start", json={"node_ids": [1]}, params={"timeout": 0.4})

    result = _results(response)[1]
    assert (result["outcome"], result["state"], result["timed_out"]) == ("failed", "stopped", False)
    assert env.registry.probes.count(1) == 2  # before and right after the refusal


# -- wipe is declined ----------------------------------------------------------


@pytest.mark.parametrize("path,body", [
    ("/nodes/1/wipe", None), ("/nodes/1/wipe", {"node_ids": [1]}),
    ("/nodes/wipe", None), ("/nodes/wipe", {"node_ids": [1, 2]}),
])
async def test_wipe_is_refused_until_approval_exists(client, env, monkeypatch, path, body):
    def wipe(*args, **kwargs):
        pytest.fail("The POST surface must not reach the wipe handler")

    monkeypatch.setattr(labs, "wipe_node", wipe)
    response = await client.post(f"{BASE}{path}", json=body)

    assert response.status_code == 403
    failure = response.json()
    assert (failure["code"], failure["status"], failure["reason"]) == (403, "fail", "approval_required")
    assert "Wipe deletes the node's disks" in failure["message"]
    assert env.calls == [] and env.registry.probes == []


# -- access and the unchanged legacy routes ------------------------------------


async def test_a_scoped_user_cannot_operate_a_foreign_lab(client, env):
    app.dependency_overrides[get_current_user] = lambda: _member("/team")

    response = await client.post("/api/labs/other/lab.json/nodes/1/stop")

    assert response.status_code == 403
    assert response.json() == {"code": 403, "status": "fail", "message": "Access denied."}
    assert env.calls == [] and env.registry.probes == []


async def test_unauthenticated_calls_change_nothing(client, env):
    app.dependency_overrides.pop(get_current_user)

    for path in ("/nodes/1/start", "/nodes/stop", "/nodes/wipe"):
        response = await client.post(f"{BASE}{path}")
        assert response.status_code == 401, path
    assert env.calls == []


async def test_missing_lab_is_404(client, env):
    response = await client.post("/api/labs/ghost.json/nodes/start")

    assert response.status_code == 404
    assert response.json()["message"] == "Lab does not exist (60038)."


def test_openapi_publishes_the_typed_result():
    spec = app.openapi()
    operation = spec["paths"]["/api/labs/{lab_path}/nodes/{node_id}/start"]["post"]
    assert operation["responses"]["200"]["content"]["application/json"]["schema"] == {
        "$ref": "#/components/schemas/LifecycleResponse",
    }
    assert "422" in operation["responses"] and "503" in operation["responses"]


# -- the real handlers: quota and audit are the existing ones -------------------


async def test_bulk_start_keeps_the_owner_quota_and_audit_of_the_legacy_route(
    quota_env, audit_events, monkeypatch,
):
    env = quota_env
    env.users["owner"] = _quota_user("owner", cpu=1, ram=512)
    nodes = {1: dict(_node(1, "R1"), ram=512), 2: dict(_node(2, "R2"), ram=512)}
    _write_lab(env.settings.LABS_DIR, "Shared/quota.json", "quota-lab", nodes)
    env.lab_rows.append(SimpleNamespace(id="quota-lab", filename="Shared/quota.json", owner="owner"))
    app.dependency_overrides[get_current_user] = lambda: _quota_user("starter")
    app.dependency_overrides[get_db] = lambda: _Db(env.lab_rows, list(env.users.values()))
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as api:
            response = await api.post("/api/labs/Shared/quota.json/nodes/start", json={"node_ids": [1, 2]})
    finally:
        app.dependency_overrides.pop(get_current_user, None)
        app.dependency_overrides.pop(get_db, None)

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["status"] == "partial"
    results = {item["node_id"]: item for item in body["data"]["results"]}
    assert (results[1]["outcome"], results[1]["state"], results[1]["host_id"]) == ("applied", "running", None)
    assert (results[2]["outcome"], results[2]["code"], results[2]["state"]) == ("failed", "quota_exceeded", "stopped")
    assert "CPU quota exceeded" in results[2]["message"]
    assert env.attempts == [("quota-lab", 1)]
    # Only the node that started is audited, exactly as the browser's route records it.
    assert [(event.event, event.target_id, event.actor) for event in audit_events] == [("node.start", 1, "starter")]


async def test_legacy_get_routes_and_post_aliases_reach_the_same_handlers(quota_env, audit_events):
    env = quota_env
    env.users["owner"] = _quota_user("owner")
    _write_lab(env.settings.LABS_DIR, "Shared/parity.json", "parity-lab", {1: dict(_node(1), ram=512)})
    env.lab_rows.append(SimpleNamespace(id="parity-lab", filename="Shared/parity.json", owner="owner"))
    app.dependency_overrides[get_current_user] = lambda: _quota_user("owner")
    app.dependency_overrides[get_db] = lambda: _Db(env.lab_rows, list(env.users.values()))
    base = "/api/labs/Shared/parity.json"
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as api:
            get_start = await api.get(f"{base}/nodes/1/start")
            post_stop = await api.post(f"{base}/nodes/1/stop")
            post_start = await api.post(f"{base}/nodes/1/start")
            get_stop = await api.get(f"{base}/nodes/1/stop")
    finally:
        app.dependency_overrides.pop(get_current_user, None)
        app.dependency_overrides.pop(get_db, None)

    # The browser's routes answer with their unchanged envelope and status.
    assert get_start.json() == {"code": 200, "status": "success", "message": "Node started (80049)."}
    assert get_stop.json() == {"code": 200, "status": "success", "message": "Node stopped (80050)."}
    # The POST aliases drive the same handlers and report the registry state.
    assert (post_stop.status_code, _results(post_stop)[1]["state"]) == (200, "stopped")
    assert (post_start.status_code, _results(post_start)[1]["state"]) == (200, "running")
    assert env.attempts == [("parity-lab", 1), ("parity-lab", 1)]
    assert [event.event for event in audit_events] == ["node.start", "node.stop", "node.start", "node.stop"]
