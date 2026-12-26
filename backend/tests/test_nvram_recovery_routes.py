# Copyright (c) 2026 Fahad Yousuf <fahadysf@gmail.com>
# SPDX-License-Identifier: Apache-2.0

"""HTTP routes for NVRAM recovery points (#796, task 10).

Hermetic: the lab file and the IOL native NVRAM state live under ``tmp_path``
and the routes run through the real labs access layer with its user
dependency overridden — no appliance, hypervisor or host tool is required.
"""

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace

import pytest
from anyio import Event
from fastapi import FastAPI
from fastapi.testclient import TestClient
from httpx import ASGITransport, AsyncClient

from app.routers import lab_nvram_recovery, labs
from app.services.node_runtime_service import NodeRuntimeService
from app.services.runtime.iol import IolLauncher


@pytest.fixture
def nvram_runtime(monkeypatch, tmp_path):
    labs_dir = tmp_path / "labs"
    images_dir = tmp_path / "images"
    runtime_dir = tmp_path / "runtime"
    for directory in (labs_dir, images_dir, runtime_dir):
        directory.mkdir()
    settings = SimpleNamespace(
        LABS_DIR=labs_dir,
        IMAGES_DIR=images_dir,
        TMP_DIR=runtime_dir,
        DOCKER_HOST="unix:///unused",
    )
    monkeypatch.setattr("app.services.node_runtime_service.get_settings", lambda: settings)
    monkeypatch.setattr("app.services.lab_service.get_settings", lambda: settings)
    monkeypatch.setattr("app.services.html5_service.get_settings", lambda: settings)

    lab_data = {
        "schema": 2,
        "id": "lab-nvram-routes",
        "meta": {"name": "nvram-routes", "revision": 3},
        "nodes": {
            "7": {
                "id": 7,
                "name": "iol-7",
                "type": "iol",
                "image": "i86bi-linux-l3",
                "console": "telnet",
                "ram": 1024,
                "ethernet": 4,
                "interfaces": [],
                "extras": {"nvram": 1024},
            }
        },
        "networks": {},
        "links": [],
    }
    work_dir = runtime_dir / lab_data["id"] / "7"
    work_dir.mkdir(parents=True)
    application_id = IolLauncher.application_id(lab_data["id"], 7, set())
    native_path = work_dir / f"nvram_{application_id:05d}"
    native_path.write_bytes(b"initial-config")

    NodeRuntimeService.reset_registry()
    service = NodeRuntimeService()
    yield SimpleNamespace(
        application_id=application_id,
        lab_data=lab_data,
        native_path=native_path,
        service=service,
        settings=settings,
        work_dir=work_dir,
    )
    NodeRuntimeService.reset_registry()


@pytest.fixture
def client(nvram_runtime, monkeypatch):
    lab_path = nvram_runtime.settings.LABS_DIR / "trainee" / "nested" / "sample.json"
    lab_path.parent.mkdir(parents=True)
    lab_path.write_text(json.dumps(nvram_runtime.lab_data))
    app = FastAPI()
    # The recovery router must precede the labs catch-all, as in main.py.
    app.include_router(lab_nvram_recovery.router)
    app.include_router(labs.router)
    app.add_exception_handler(labs.LabAccessDenied, labs.lab_access_denied_handler)
    app.dependency_overrides[labs.get_current_user] = lambda: SimpleNamespace(
        username="trainee", role="user", folder="/trainee"
    )

    async def registered_lab(_service, path):
        if path in ("trainee/nested/sample.json", "trainee/nested/absent.json"):
            return SimpleNamespace(owner="trainee", id=nvram_runtime.lab_data["id"])
        return None

    monkeypatch.setattr(labs.LabService, "get_lab_by_filename", registered_lab)
    app.dependency_overrides[labs.get_db] = lambda: None
    with TestClient(app) as test_client:
        yield test_client, lab_path


BASE = "/api/labs/trainee/nested/sample.json/nodes/7/nvram-recovery-points"


def _capture_second_point(client_and_lab, nvram_runtime, label="second"):
    """A second capture of changed native state, returning the point name."""
    test_client, lab_path = client_and_lab
    nvram_runtime.native_path.write_bytes(b"changed-config")
    assert test_client.post(BASE, json={"label": label}).status_code == 200
    points = test_client.get(BASE).json()["data"]["points"]
    return [point["name"] for point in points if point.get("label") == label][0]


# ---------------------------------------------------------------------------
# Happy path: capture, list, compare, review, restore, download, delete
# ---------------------------------------------------------------------------


def test_capture_list_compare_review_restore_download_delete_happy_path(
    client, nvram_runtime, audit_events
):
    test_client, _ = client

    captured = test_client.post(BASE, json={"label": "base"})
    assert captured.status_code == 200
    capture_body = captured.json()
    assert capture_body["code"] == 200
    assert capture_body["status"] == "success"
    point_a = capture_body["data"]["name"]

    point_b = _capture_second_point(client, nvram_runtime)

    listed = test_client.get(BASE)
    assert listed.status_code == 200
    points = listed.json()["data"]["points"]
    # The store lists newest first; the newest capture is active.
    assert {point["name"] for point in points} == {point_a, point_b}
    active = [point["name"] for point in points if point["active"]]
    assert active == [point_b]

    compared = test_client.post(f"{BASE}/compare", json={"left": point_a, "right": point_b})
    assert compared.status_code == 200
    compare_data = compared.json()["data"]
    assert compare_data["left"]["name"] == point_a
    assert compare_data["right"]["name"] == point_b
    assert {component["status"] for component in compare_data["components"]} == {"changed"}

    reviewed = test_client.post(f"{BASE}/{point_a}/restore-review", json={})
    assert reviewed.status_code == 200
    review = reviewed.json()["data"]
    assert review["acknowledge_required"] is False
    assert len(review["review_digest"]) == 64
    # The projection is deterministic: an identical review digests identically.
    again = test_client.post(f"{BASE}/{point_a}/restore-review", json={}).json()["data"]
    assert again["review_digest"] == review["review_digest"]

    restored = test_client.post(
        f"{BASE}/{point_a}/restore", json={"review_digest": review["review_digest"]}
    )
    assert restored.status_code == 200
    restore_data = restored.json()["data"]
    assert restore_data["outcome"] == "selected"
    assert restore_data["active"]["name"] == point_a
    assert restore_data["active"]["active"] is True
    relisted = test_client.get(BASE).json()["data"]["points"]
    assert [point["name"] for point in relisted if point["active"]] == [point_a]

    downloaded = test_client.get(f"{BASE}/{point_b}")
    assert downloaded.status_code == 200
    assert downloaded.headers["content-type"] == "application/x-tar"
    assert downloaded.headers["content-disposition"] == (
        f'attachment; filename="node-7-nvram-recovery-{point_b}"'
    )
    assert downloaded.headers["cache-control"] == "private, no-store"

    deleted = test_client.delete(f"{BASE}/{point_b}")
    assert deleted.status_code == 200
    remaining = test_client.get(BASE).json()["data"]["points"]
    assert [point["name"] for point in remaining] == [point_a]
    events = [event.event for event in audit_events]
    assert events.count("node.nvram_recovery_capture") == 2
    assert events.count("node.nvram_recovery_restore") == 1
    assert events.count("node.nvram_recovery_delete") == 1
    # Read-only routes never emit mutation audit events.
    assert "node.nvram_recovery_compare" not in events
    assert "node.nvram_recovery_review" not in events


# ---------------------------------------------------------------------------
# Audit metadata: identity plus name/digest/counts only, never payload
# ---------------------------------------------------------------------------


def test_capture_audit_carries_metadata_only(client, nvram_runtime, audit_events):
    test_client, _ = client
    assert test_client.post(BASE, json={"label": "secret-free"}).status_code == 200

    event = audit_events[-1]
    assert event.event == "node.nvram_recovery_capture"
    assert event.target_type == "node"
    assert event.target_id == 7
    assert event.target_name == "iol-7"
    detail = event.detail
    assert detail["point"].endswith(".tar")
    assert len(detail["digest"]) == 64
    assert detail["bytes"] > 0
    assert detail["components"] >= 1
    # No label payload, no NVRAM bytes, no component data.
    assert "label" not in detail
    assert "contents" not in detail
    assert "files" not in detail
    assert "config" not in json.dumps(detail)


def test_restore_audit_carries_review_binding_and_outcome_only(
    client, nvram_runtime, audit_events
):
    test_client, _ = client
    point = test_client.post(BASE, json={"label": "audited"}).json()["data"]["name"]
    # A newer capture takes the active selection; restoring the older point
    # is then a real selection, not the already-selected no-op.
    _capture_second_point(client, nvram_runtime, label="newer")
    review = test_client.post(f"{BASE}/{point}/restore-review", json={}).json()["data"]
    assert test_client.post(
        f"{BASE}/{point}/restore", json={"review_digest": review["review_digest"]}
    ).status_code == 200

    event = audit_events[-1]
    assert event.event == "node.nvram_recovery_restore"
    detail = event.detail
    assert detail["point"] == point
    assert detail["review_digest"] == review["review_digest"]
    assert detail["outcome"] == "selected"
    assert "label" not in detail
    assert "contents" not in detail


def test_delete_audit_names_the_point_only(client, nvram_runtime, audit_events):
    test_client, _ = client
    point_a = test_client.post(BASE, json={"label": "keep"}).json()["data"]["name"]
    point_b = _capture_second_point(client, nvram_runtime, label="drop")
    # The newest capture is active; the older point is the deletable one.
    assert test_client.delete(f"{BASE}/{point_a}").status_code == 200

    event = audit_events[-1]
    assert event.event == "node.nvram_recovery_delete"
    assert event.detail["point"] == point_a
    assert point_a != point_b


# ---------------------------------------------------------------------------
# Strict request schemas
# ---------------------------------------------------------------------------


def test_capture_rejects_unknown_body_keys(client, nvram_runtime):
    test_client, _ = client
    response = test_client.post(BASE, json={"label": "ok", "surprise": 1})
    assert response.status_code == 422
    # An empty body is the no-label capture.
    assert test_client.post(BASE, json={}).status_code == 200
    assert test_client.get(BASE).json()["data"]["points"][0]["label"] is None


def test_capture_label_reaches_the_service(client, nvram_runtime):
    test_client, _ = client
    response = test_client.post(BASE, json={"label": "base"})
    assert response.status_code == 200
    assert response.json()["data"]["label"] == "base"


def test_capture_label_longer_than_64_chars_is_rejected(client):
    test_client, _ = client
    assert test_client.post(BASE, json={"label": "x" * 64}).status_code == 200
    assert test_client.post(BASE, json={"label": "x" * 65}).status_code == 422


def test_compare_rejects_unknown_keys_and_blank_names(client, nvram_runtime):
    test_client, _ = client
    point = test_client.post(BASE, json={"label": "cmp"}).json()["data"]["name"]
    assert test_client.post(
        f"{BASE}/compare", json={"left": point, "right": point, "extra": True}
    ).status_code == 422
    assert test_client.post(f"{BASE}/compare", json={"left": "", "right": point}).status_code == 422
    assert test_client.post(f"{BASE}/compare", json={"left": point}).status_code == 422


def test_restore_review_rejects_unknown_keys(client, nvram_runtime):
    test_client, _ = client
    point = test_client.post(BASE, json={"label": "rev"}).json()["data"]["name"]
    response = test_client.post(
        f"{BASE}/{point}/restore-review", json={"acknowledge_mismatch": True, "why": "no"}
    )
    assert response.status_code == 422


def test_restore_digest_must_be_64_lowercase_hex(client, nvram_runtime):
    test_client, _ = client
    point = test_client.post(BASE, json={"label": "digest"}).json()["data"]["name"]
    for bad in ("abc", "F" * 64, "g" * 64, None):
        body = {} if bad is None else {"review_digest": bad}
        response = test_client.post(f"{BASE}/{point}/restore", json=body)
        assert response.status_code == 422, bad


def test_session_restore_without_digest_is_rejected(client, nvram_runtime):
    test_client, _ = client
    point = test_client.post(BASE, json={"label": "nodigest"}).json()["data"]["name"]
    response = test_client.post(f"{BASE}/{point}/restore", json={})
    assert response.status_code == 422


# ---------------------------------------------------------------------------
# Error mapping: typed errors, runtime errors, lab 404, permission 403
# ---------------------------------------------------------------------------


def test_capture_maps_typed_errors_to_their_status(client, nvram_runtime):
    test_client, _ = client
    nvram_runtime.native_path.unlink()
    response = test_client.post(BASE, json={"label": "missing"})
    assert response.status_code == 400
    body = response.json()
    assert body["status"] == "fail"
    assert body["reason"] == "nvram_missing"


def test_restore_maps_stale_review_to_409(client, nvram_runtime):
    test_client, _ = client
    point = test_client.post(BASE, json={"label": "stale"}).json()["data"]["name"]
    response = test_client.post(f"{BASE}/{point}/restore", json={"review_digest": "a" * 64})
    assert response.status_code == 409
    assert response.json()["reason"] == "stale_review"


def test_unknown_point_names_are_refused(client, nvram_runtime):
    test_client, _ = client
    # Unknown but well-formed names: 404 where the point is resolved, 400
    # where the strict archive reader answers first — never a leak.
    for response in (
        test_client.get(f"{BASE}/20260101T000000Z.tar"),
        test_client.delete(f"{BASE}/20260101T000000Z.tar"),
        test_client.post(f"{BASE}/20260101T000000Z.tar/restore-review", json={}),
    ):
        assert response.status_code in (400, 404)
        assert response.json()["status"] == "fail"
    # Traversal and malformed names never reach a file handle. (Clients
    # normalize or decode ``..`` before routing, so these may be refused by
    # the access layer or the archive-name validator — any refusal is fine.)
    for traversal in ("..%2Fiol-snapshot.tar", "a/b"):
        response = test_client.get(f"{BASE}/{traversal}")
        assert response.status_code in (400, 403, 404), traversal


def test_download_allows_the_active_point_but_delete_refuses_it(
    client, nvram_runtime
):
    test_client, _ = client
    point = test_client.post(BASE, json={"label": "active"}).json()["data"]["name"]
    # The active point is still a readable archive; only deletion moves
    # through selection of another point first.
    downloaded = test_client.get(f"{BASE}/{point}")
    assert downloaded.status_code == 200
    assert downloaded.headers["content-type"] == "application/x-tar"

    refused = test_client.delete(f"{BASE}/{point}")
    assert refused.status_code == 409
    assert refused.json()["reason"] == "active_point"


def test_missing_lab_is_404(client):
    test_client, _ = client
    response = test_client.post(
        "/api/labs/trainee/nested/absent.json/nodes/7/nvram-recovery-points", json={}
    )
    assert response.status_code == 404
    assert response.json()["code"] == 404


def test_foreign_lab_is_403_before_any_lookup(client, monkeypatch):
    test_client, _ = client

    def fail_if_read(_path):
        pytest.fail("denied request attempted to read a lab")

    monkeypatch.setattr(lab_nvram_recovery, "_read_lab_data", fail_if_read)
    monkeypatch.setattr(labs, "_read_lab_data", fail_if_read)
    response = test_client.get("/api/labs/other/nested/sample.json/nodes/7/nvram-recovery-points")

    assert response.status_code == 403
    assert response.json()["code"] == 403


@pytest.mark.parametrize(
    "method, path, body",
    [
        ("GET", BASE, None),
        ("POST", BASE, {"label": "legacy"}),
        (
            "POST",
            f"{BASE}/compare",
            {"left": "20260101T000000Z-a.tar", "right": "20260101T000000Z-b.tar"},
        ),
        ("GET", f"{BASE}/20260101T000000Z.tar", None),
        ("DELETE", f"{BASE}/20260101T000000Z.tar", None),
        ("POST", f"{BASE}/20260101T000000Z.tar/restore-review", {}),
        ("POST", f"{BASE}/20260101T000000Z.tar/restore", {"review_digest": "a" * 64}),
    ],
)
def test_legacy_schema_lab_is_422_on_every_verb(client, nvram_runtime, method, path, body):
    test_client, lab_path = client
    legacy = dict(nvram_runtime.lab_data)
    legacy["schema"] = 1
    lab_path.write_text(json.dumps(legacy))

    response = test_client.request(method, path, json=body)

    assert response.status_code == 422
    assert response.json()["status"] == "fail"
    assert "legacy" in response.json()["message"].lower()


def test_qemu_node_is_422_unsupported(client, nvram_runtime):
    test_client, lab_path = client
    nvram_runtime.lab_data["nodes"]["7"]["type"] = "qemu"
    lab_path.write_text(json.dumps(nvram_runtime.lab_data))
    response = test_client.post(BASE, json={"label": "qemu"})
    assert response.status_code == 422
    assert response.json()["reason"] == "unsupported"


def test_a_running_node_refuses_capture_with_the_typed_node_running_reason(
    client, nvram_runtime, monkeypatch
):
    """A live console pid in the runtime record is a typed node_running
    conflict — its real status and code are preserved, not flattened."""
    test_client, lab_path = client
    state_path = Path(nvram_runtime.service._state_path(nvram_runtime.lab_data["id"], 7))
    state_path.parent.mkdir(parents=True, exist_ok=True)
    state_path.write_text(
        json.dumps(
            {
                "lab_id": nvram_runtime.lab_data["id"],
                "node_id": 7,
                "pid": 424242,
                "pid_create_time": 1.0,
            }
        )
    )
    monkeypatch.setattr(
        NodeRuntimeService, "_iol_pid_running", lambda self, pid, create_time=None: True
    )
    lab_path.write_text(json.dumps(nvram_runtime.lab_data))

    response = test_client.post(BASE, json={"label": "running"})

    assert response.status_code == 409
    body = response.json()
    assert body["reason"] == "node_running"
    assert body["status"] == "fail"


def test_apply_restore_placeholder_does_not_mutate(client, nvram_runtime):
    """Task 12 owns token approvals; the placeholder refuses without touching
    the store."""
    test_client, _ = client
    point = test_client.post(BASE, json={"label": "apply"}).json()["data"]["name"]
    response = test_client.post(f"{BASE}/{point}/apply-restore", json={})
    assert response.status_code == 403
    assert response.json()["reason"] == "approval_required"
    listed = test_client.get(BASE).json()["data"]["points"]
    assert [item["name"] for item in listed] == [point]


# ---------------------------------------------------------------------------
# Download response: opens in the ASGI lifetime, streams, closes
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_download_opens_inside_asgi_lifetime_and_closes(nvram_runtime, monkeypatch):
    nvram_runtime.service.capture_nvram_recovery_point(nvram_runtime.lab_data, 7, label="dl")
    points = nvram_runtime.service.list_nvram_recovery_points(nvram_runtime.lab_data, 7)
    point = points[0]["name"]
    with NodeRuntimeService.open_nvram_recovery_point(
        nvram_runtime.service, nvram_runtime.lab_data, 7, point
    )[0] as raw:
        expected = raw.read()
    opened = []
    real_open = NodeRuntimeService.open_nvram_recovery_point

    def track_open(service, lab_data, node_id, name):
        handle, filename = real_open(service, lab_data, node_id, name)
        opened.append(handle)
        return handle, filename

    monkeypatch.setattr(NodeRuntimeService, "open_nvram_recovery_point", track_open)
    headers_sent = Event()
    received = bytearray()

    async def receive():
        await Event().wait()

    async def send(message):
        if message["type"] == "http.response.start":
            assert not opened[0].closed
            headers_sent.set()
        else:
            received.extend(message["body"])

    response = lab_nvram_recovery._NvramRecoveryDownload(
        nvram_runtime.lab_data, 7, point
    )
    await response({"type": "http"}, receive, send)

    assert bytes(received) == expected
    assert len(opened) == 1
    assert opened[0].closed


@pytest.mark.asyncio
async def test_download_cancellation_before_headers_raises_and_closes(
    nvram_runtime, monkeypatch
):
    nvram_runtime.service.capture_nvram_recovery_point(nvram_runtime.lab_data, 7, label="cancel")
    point = nvram_runtime.service.list_nvram_recovery_points(nvram_runtime.lab_data, 7)[0]["name"]
    opened = []
    real_open = NodeRuntimeService.open_nvram_recovery_point

    def track_open(service, lab_data, node_id, name):
        handle, filename = real_open(service, lab_data, node_id, name)
        opened.append(handle)
        return handle, filename

    monkeypatch.setattr(NodeRuntimeService, "open_nvram_recovery_point", track_open)

    async def cancel_after_open(function, *args, **kwargs):
        return function(), True

    monkeypatch.setattr(lab_nvram_recovery, "run_mutation", cancel_after_open)
    headers_sent = Event()

    async def receive():
        await Event().wait()

    async def send(message):
        if message["type"] == "http.response.start":
            headers_sent.set()

    response = lab_nvram_recovery._NvramRecoveryDownload(
        nvram_runtime.lab_data, 7, point
    )
    with pytest.raises(asyncio.CancelledError):
        await response({"type": "http"}, receive, send)

    assert not headers_sent.is_set()
    assert len(opened) == 1
    assert opened[0].closed


@pytest.mark.asyncio
async def test_download_permission_error_is_a_403_json_response(nvram_runtime, monkeypatch):
    """A PermissionError from the service open is answered as a 403 JSON
    envelope — never a bare 500 after response start."""

    def deny_open(service, lab_data, node_id, name):
        raise PermissionError("Access denied.")

    monkeypatch.setattr(
        NodeRuntimeService, "open_nvram_recovery_point", deny_open
    )
    messages = []

    async def receive():
        await Event().wait()

    async def send(message):
        messages.append(message)

    response = lab_nvram_recovery._NvramRecoveryDownload(
        nvram_runtime.lab_data, 7, "20260101T000000Z.tar"
    )
    await response({"type": "http"}, receive, send)

    start = messages[0]
    assert start["type"] == "http.response.start"
    assert start["status"] == 403
    headers = dict(start["headers"])
    assert headers[b"content-type"].startswith(b"application/json")
    payload = json.loads(b"".join(message["body"] for message in messages[1:]))
    assert payload == {"code": 403, "status": "fail", "message": "Access denied."}


# ---------------------------------------------------------------------------
# Legacy snapshot routes keep their shape, with conditional summary data
# ---------------------------------------------------------------------------


def test_legacy_iol_snapshot_route_keeps_shape_and_adds_summary_only_when_returned(
    nvram_runtime, monkeypatch
):
    lab_path = nvram_runtime.settings.LABS_DIR / "sample.json"
    lab_path.write_text(json.dumps(nvram_runtime.lab_data))
    calls = []

    class FakeRuntime:
        def __init__(self):
            self.summary = None

        def capture_iol_snapshot(self, lab_data, node_id):
            calls.append((lab_data["id"], node_id))
            return self.summary

    fake = FakeRuntime()
    monkeypatch.setattr("app.routers.labs.NodeRuntimeService", lambda: fake)

    async def find_lab(_service, path):
        return SimpleNamespace(owner="owner", id=nvram_runtime.lab_data["id"]) if path == "sample.json" else None

    monkeypatch.setattr(labs.LabService, "get_lab_by_filename", find_lab)
    app = FastAPI()
    app.include_router(labs.router)
    app.add_exception_handler(labs.LabAccessDenied, labs.lab_access_denied_handler)
    app.dependency_overrides[labs.get_db] = lambda: None
    account = SimpleNamespace(username="admin", role="admin", folder="")
    app.dependency_overrides[labs.get_current_user] = lambda: account
    endpoint = "/api/labs/sample.json/nodes/7/iol-snapshot"
    transport = ASGITransport(app=app)
    with TestClient(app) as test_client:
        plain = test_client.post(endpoint).json()
        assert plain == {"code": 200, "status": "success", "message": "IOL snapshot captured."}

        fake.summary = {"name": "20260101T000000Z-base.tar", "sha256": "a" * 64}
        enriched = test_client.post(endpoint).json()
        assert enriched == {
            "code": 200,
            "status": "success",
            "message": "IOL snapshot captured.",
            "data": {"name": "20260101T000000Z-base.tar", "sha256": "a" * 64},
        }
    assert calls == [("lab-nvram-routes", 7), ("lab-nvram-routes", 7)]


# ---------------------------------------------------------------------------
# Personal access tokens: restore never executes before task 12
# ---------------------------------------------------------------------------


async def _pat_restore_request(nvram_runtime, monkeypatch, body):
    """Drive the restore route with a token principal, real service, no DB."""
    from fastapi import Request

    lab_path = nvram_runtime.settings.LABS_DIR / "sample.json"
    lab_path.write_text(json.dumps(nvram_runtime.lab_data))
    point = nvram_runtime.service.capture_nvram_recovery_point(
        nvram_runtime.lab_data, 7, label="pat"
    )["name"]

    app = FastAPI()
    app.include_router(lab_nvram_recovery.router)
    app.include_router(labs.router)
    app.add_exception_handler(labs.LabAccessDenied, labs.lab_access_denied_handler)
    app.dependency_overrides[labs.get_db] = lambda: None

    account = SimpleNamespace(username="admin", role="admin", folder="")
    principal = SimpleNamespace(scopes=frozenset({"console:config"}))

    async def principal_dependency(request: Request):
        # The route reads the principal off request.state, the same place the
        # token auth middleware leaves it (#767).
        request.state.api_token = principal
        return account

    app.dependency_overrides[labs.get_current_user] = principal_dependency

    async def find_lab(_service, path):
        return SimpleNamespace(owner="owner", id=nvram_runtime.lab_data["id"]) if path == "sample.json" else None

    monkeypatch.setattr(labs.LabService, "get_lab_by_filename", find_lab)
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://test"
    ) as async_client:
        response = await async_client.post(
            f"/api/labs/sample.json/nodes/7/nvram-recovery-points/{point}/restore",
            json=body,
        )
    return response, point


@pytest.mark.asyncio
async def test_token_restore_returns_approval_required_without_executing(
    nvram_runtime, monkeypatch
):
    reached = []
    real_restore = NodeRuntimeService.restore_nvram_recovery_point

    def track_restore(service, lab_data, node_id, name, review_digest, acknowledge_mismatch=False):
        reached.append((node_id, name, review_digest))
        return real_restore(service, lab_data, node_id, name, review_digest, acknowledge_mismatch)

    monkeypatch.setattr(
        NodeRuntimeService, "restore_nvram_recovery_point", track_restore
    )
    response, _ = await _pat_restore_request(nvram_runtime, monkeypatch, {})

    assert response.status_code == 403
    body = response.json()
    assert body["status"] == "fail"
    assert body["reason"] == "approval_required"
    assert reached == []


@pytest.mark.asyncio
async def test_token_restore_with_digest_is_still_refused_without_executing(
    nvram_runtime, monkeypatch
):
    """The placeholder is non-success for tokens even with a digest; execution
    itself was asserted not to run by the token test above."""
    response, point = await _pat_restore_request(
        nvram_runtime, monkeypatch, {"review_digest": "a" * 64}
    )
    assert response.status_code == 403
    assert response.json()["reason"] == "approval_required"
    listed = nvram_runtime.service.list_nvram_recovery_points(nvram_runtime.lab_data, 7)
    assert listed[0]["name"] == point
