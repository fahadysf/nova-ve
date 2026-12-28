# Copyright (c) 2026 Fahad Yousuf <fahadysf@gmail.com>
# SPDX-License-Identifier: Apache-2.0

"""HTTP routes for NVRAM recovery points (#796, task 10).

Hermetic: the lab file and the IOL native NVRAM state live under ``tmp_path``
and the routes run through the real labs access layer with its user
dependency overridden — no appliance, hypervisor or host tool is required.
"""

import asyncio
import hashlib
import io
import json
import shutil
import tarfile
from pathlib import Path
from types import SimpleNamespace

import pytest
from anyio import Event
from fastapi import FastAPI
from fastapi.testclient import TestClient
from httpx import ASGITransport, AsyncClient

from app.routers import lab_config_restore_approvals as restore_approvals
from app.routers import lab_nvram_recovery, labs
from app.services.lab_bundle import LabBundleError, export_lab_bundle
from app.services.node_nvram_recovery import NvramRecoveryEngine
from app.services.node_runtime_service import NodeRuntimeError, NodeRuntimeService
from app.services.runtime.iol import IolLauncher
from app.services.runtime.nvram_recovery import (
    NativeCapture,
    NativeComponent,
    NvramRecoveryStore,
)
from tests.test_dynamips_saved_snapshot import saved_dyn_runtime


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
    # Unknown but well-formed names answer 404 point_not_found everywhere the
    # point is resolved — open, delete and review share the store's behavior;
    # malformed names and corrupt archives keep their own codes.
    for response in (
        test_client.get(f"{BASE}/20260101T000000Z.tar"),
        test_client.delete(f"{BASE}/20260101T000000Z.tar"),
        test_client.post(f"{BASE}/20260101T000000Z.tar/restore-review", json={}),
    ):
        assert response.status_code == 404, response.text
        assert response.json()["status"] == "fail"
        assert response.json()["reason"] == "point_not_found"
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


def test_apply_restore_without_an_approval_executes_nothing(approval_client, nvram_runtime):
    """Applying names an approval; an unknown id answers 404 before any read
    of the store or the node's state."""
    point = _capture_point(approval_client, nvram_runtime, "apply")
    response = _token_apply(approval_client, point, "nope")
    assert response.status_code == 404
    assert response.json()["reason"] == "approval_unknown"
    listed = approval_client.get(BASE).json()["data"]["points"]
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
# Personal access tokens: a restore requests an approval, it never executes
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
    principal = SimpleNamespace(
        user=account,
        id="nvrambot-id",
        credential_id="nova_nvrambot",
        name="nvrambot",
        scopes=frozenset({"console:config"}),
        lab_prefix=None,
    )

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
async def test_token_restore_requests_a_pending_approval_without_executing(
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

    assert response.status_code == 202
    body = response.json()
    assert body["code"] == 202
    approval = body["data"]
    assert approval["state"] == "pending"
    assert approval["operation"] == "nvram_restore"
    assert approval["actor"] == "admin"
    assert approval["credential_id"] == "nova_nvrambot"
    # The review ran, the selection never did.
    assert len(approval["review_digest"]) == 64
    assert reached == []


@pytest.mark.asyncio
async def test_token_restore_with_a_digest_still_requests_an_approval(
    nvram_runtime, monkeypatch
):
    """A gratuitous digest is ignored, never executed against: the approval
    binds the review the server computed."""
    response, point = await _pat_restore_request(
        nvram_runtime, monkeypatch, {"review_digest": "a" * 64}
    )
    assert response.status_code == 202
    approval = response.json()["data"]
    assert approval["operation"] == "nvram_restore"
    assert approval["review_digest"] != "a" * 64
    assert approval["archive"]["name"] == point
    listed = nvram_runtime.service.list_nvram_recovery_points(nvram_runtime.lab_data, 7)
    assert listed[0]["name"] == point


# ---------------------------------------------------------------------------
# Cluster execution: recovery history runs on the placed compute host (#796,
# task 11). The remote host is a real AgentCore over its own data tree behind
# the service's cluster hooks — hermetic, no HTTP.
# ---------------------------------------------------------------------------


@pytest.fixture
def remote_nvram_host(nvram_runtime, tmp_path, monkeypatch):
    """The node's placed compute host, plus the recorded controller-side calls."""
    from contextlib import contextmanager

    from app.services.cluster.agent_core import AgentCore

    agent_settings = SimpleNamespace(
        LABS_DIR=tmp_path / "agent-labs",
        IMAGES_DIR=tmp_path / "agent-images",
        TMP_DIR=tmp_path / "agent-runtime",
        DOCKER_HOST="unix:///unused",
    )
    for directory in (agent_settings.LABS_DIR, agent_settings.IMAGES_DIR, agent_settings.TMP_DIR):
        directory.mkdir()
    lab_id = nvram_runtime.lab_data["id"]
    (agent_settings.LABS_DIR / f"{lab_id}.json").write_text(
        json.dumps(nvram_runtime.lab_data), encoding="utf-8"
    )
    agent_work = agent_settings.TMP_DIR / lab_id / "7"
    agent_work.mkdir(parents=True)
    agent_native = agent_work / nvram_runtime.native_path.name
    agent_native.write_bytes(b"initial-config")

    core = AgentCore(mirror_labs=True)
    entry = {
        "lab_id": lab_id, "node_id": 7, "state": "stopped",
        "host_id": "host-b", "data_host_id": "host-b", "revision": 0,
    }
    calls = []
    # The node lock is a re-entrant RLock, so observe the controller service's
    # own lifecycle-lock entries instead of probing the lock.
    lock_depth = {"value": 0}
    real_lifecycle_lock = NodeRuntimeService._node_lifecycle_lock

    @contextmanager
    def tracked_lifecycle_lock(lab, node):
        with real_lifecycle_lock(lab, node):
            lock_depth["value"] += 1
            try:
                yield
            finally:
                lock_depth["value"] -= 1

    monkeypatch.setattr(
        nvram_runtime.service, "_node_lifecycle_lock", tracked_lifecycle_lock
    )

    def lock_held():
        return lock_depth["value"] > 0

    def swap(settings):
        monkeypatch.setattr("app.services.node_runtime_service.get_settings", lambda: settings)
        monkeypatch.setattr("app.services.cluster.agent_core.get_settings", lambda: settings)

    class FakeCluster:
        """The registry boundary: what the service expects cluster_registry to be."""

        def nvram_recovery_operation(self, lab_data, entry, action, **kwargs):
            calls.append({"action": action, "kwargs": dict(kwargs), "lock_held": lock_held()})
            swap(agent_settings)
            try:
                body = {"action": action}
                body.update({k: v for k, v in kwargs.items() if v is not None and v is not False})
                return core.nvram_recovery_operation(lab_id, 7, body)
            finally:
                swap(nvram_runtime.settings)

        def open_nvram_recovery_point(self, lab_data, entry, name):
            calls.append({"action": "open", "kwargs": {"name": name}, "lock_held": lock_held()})
            swap(agent_settings)
            try:
                return core.open_nvram_recovery_point(lab_id, 7, name)
            finally:
                swap(nvram_runtime.settings)

        def remote(self, lab_id_arg, node_id_arg):
            return None

    fake_cluster = FakeCluster()
    monkeypatch.setattr(nvram_runtime.service, "_routed", lambda lab_data, node_id: dict(entry))
    monkeypatch.setattr(nvram_runtime.service, "_cluster", lambda: fake_cluster)
    yield SimpleNamespace(
        agent_labs=agent_settings.LABS_DIR,
        agent_native=agent_native,
        agent_work=agent_work,
        calls=calls,
        cluster=fake_cluster,
        entry=entry,
        lab_data=nvram_runtime.lab_data,
        lock_held=lock_held,
        service=nvram_runtime.service,
        settings=nvram_runtime.settings,
        work_dir=nvram_runtime.work_dir,
    )


def _tar_payload(handle) -> bytes:
    with tarfile.open(fileobj=handle, mode="r:") as archive:
        member = next(m for m in archive.getmembers() if m.name != "manifest.json")
        return archive.extractfile(member).read()


def test_remote_capture_list_compare_review_restore_open_delete_round_trip(remote_nvram_host):
    fx = remote_nvram_host
    service, lab_data = fx.service, fx.lab_data

    captured = service.capture_nvram_recovery_point(lab_data, 7, "remote")
    points = service.list_nvram_recovery_points(lab_data, 7)
    assert points[0]["name"] == captured["name"]

    review = service.review_nvram_recovery_restore(lab_data, 7, captured["name"])
    result = service.restore_nvram_recovery_point(
        lab_data, 7, captured["name"], review["review_digest"]
    )
    assert result["outcome"] == "already_selected"

    fx.agent_native.write_bytes(b"other-config")
    other = service.capture_nvram_recovery_point(lab_data, 7, "other")
    comparison = service.compare_nvram_recovery_points(
        lab_data, 7, captured["name"], other["name"]
    )
    assert any(item["status"] == "changed" for item in comparison["components"])

    handle, filename = service.open_nvram_recovery_point(lab_data, 7, captured["name"])
    assert filename == f"node-7-nvram-recovery-{captured['name']}"
    assert not handle.closed
    with handle:
        assert _tar_payload(handle) == b"initial-config"
    assert handle.closed

    service.delete_nvram_recovery_point(lab_data, 7, captured["name"])
    assert [point["name"] for point in service.list_nvram_recovery_points(lab_data, 7)] == [
        other["name"]
    ]

    assert [(call["action"], call["lock_held"]) for call in fx.calls] == [
        ("capture", True), ("list", True), ("review", True), ("restore", True),
        ("capture", True), ("compare", True), ("open", True), ("delete", True), ("list", True),
    ]
    assert [call["kwargs"].get("label") for call in fx.calls if call["action"] == "capture"] == [
        "remote", "other"
    ]
    restore = next(call for call in fx.calls if call["action"] == "restore")
    assert restore["kwargs"] == {
        "name": captured["name"], "review_digest": review["review_digest"],
        "acknowledge_mismatch": False,
    }
    review_call = next(call for call in fx.calls if call["action"] == "review")
    assert review_call["kwargs"] == {
        "name": captured["name"], "acknowledge_mismatch": False,
    }
    compare = next(call for call in fx.calls if call["action"] == "compare")
    assert compare["kwargs"] == {"left": captured["name"], "right": other["name"]}

    # The controller's own work dir was never touched: everything ran on the
    # placed host, which published versioned points (no legacy tar).
    assert not (fx.work_dir / "nvram-recovery").exists()
    assert not (fx.agent_work / "iol-snapshot.tar").exists()
    assert (fx.agent_work / "nvram-recovery").is_dir()


def test_remote_open_releases_the_controller_lock_before_reading(remote_nvram_host):
    fx = remote_nvram_host
    captured = fx.service.capture_nvram_recovery_point(fx.lab_data, 7, "remote")

    handle, _ = fx.service.open_nvram_recovery_point(fx.lab_data, 7, captured["name"])
    assert not fx.lock_held(), "the controller lifecycle lock is held while the caller streams"
    with handle:
        assert _tar_payload(handle) == b"initial-config"


def test_remote_refusals_keep_the_original_cluster_error_as_cause(
    remote_nvram_host, monkeypatch
):
    from app.services.cluster.protocol import ClusterError

    fx = remote_nvram_host
    stale = ClusterError(
        "stale_review", "The reviewed state is stale; run the review again.", status=409
    )

    class RefusingCluster:
        def nvram_recovery_operation(self, lab_data, entry, action, **kwargs):
            raise stale

        def open_nvram_recovery_point(self, lab_data, entry, name):
            raise stale

    monkeypatch.setattr(fx.service, "_cluster", lambda: RefusingCluster())

    with pytest.raises(NodeRuntimeError) as caught:
        fx.service.restore_nvram_recovery_point(fx.lab_data, 7, "a" * 20, "ab" * 32)
    assert caught.value.__cause__ is stale
    assert caught.value.__cause__.reason == "stale_review"
    assert caught.value.__cause__.status == 409

    with pytest.raises(NodeRuntimeError) as caught:
        fx.service.open_nvram_recovery_point(fx.lab_data, 7, "20260101T000000Z.tar")
    assert caught.value.__cause__ is stale


# ---------------------------------------------------------------------------
# Remote refusals keep the agent's typed status and reason at the HTTP layer
# (#796, task 11): a NodeRuntimeError caused by the host's ClusterError is
# answered with that refusal, not a flattened 400.
# ---------------------------------------------------------------------------


@pytest.fixture
def remote_refusing_cluster(monkeypatch):
    """The node is placed on another host whose agent refuses every call."""
    from app.services.cluster.protocol import ClusterError

    class RefusingCluster:
        def __init__(self):
            self.refusal = ClusterError(
                "stale_review", "The reviewed state is stale; run the review again.", status=409
            )

        def nvram_recovery_operation(self, lab_data, entry, action, **kwargs):
            raise self.refusal

        def open_nvram_recovery_point(self, lab_data, entry, name):
            raise self.refusal

    cluster = RefusingCluster()
    monkeypatch.setattr(
        NodeRuntimeService,
        "_routed",
        lambda self, lab_data, node_id: {
            "lab_id": lab_data["id"], "node_id": node_id, "state": "stopped",
            "host_id": "host-b", "data_host_id": "host-b", "revision": 0,
        },
    )
    monkeypatch.setattr(NodeRuntimeService, "_cluster", lambda self: cluster)
    return cluster


def test_remote_stale_review_maps_to_409_with_reason(
    client, nvram_runtime, remote_refusing_cluster
):
    test_client, _ = client
    expected = {
        "code": 409,
        "status": "fail",
        "message": "The reviewed state is stale; run the review again.",
        "reason": "stale_review",
    }

    capture = test_client.post(BASE, json={"label": "remote"})
    assert capture.status_code == 409
    assert capture.json() == expected

    review = test_client.post(f"{BASE}/20260101T000000Z-a.tar/restore-review", json={})
    assert review.status_code == 409
    assert review.json() == expected

    restore = test_client.post(
        f"{BASE}/20260101T000000Z-a.tar/restore", json={"review_digest": "a" * 64}
    )
    assert restore.status_code == 409
    assert restore.json() == expected


def test_remote_point_not_found_maps_to_404_with_reason(
    client, nvram_runtime, remote_refusing_cluster
):
    from app.services.cluster.protocol import ClusterError

    test_client, _ = client
    remote_refusing_cluster.refusal = ClusterError(
        "point_not_found", "The NVRAM recovery point is unknown.", status=404
    )

    responses = [
        test_client.get(BASE),
        test_client.post(
            f"{BASE}/compare", json={"left": "a.tar", "right": "b.tar"}
        ),
        test_client.delete(f"{BASE}/a.tar"),
    ]
    for response in responses:
        assert response.status_code == 404
        assert response.json() == {
            "code": 404,
            "status": "fail",
            "message": "The NVRAM recovery point is unknown.",
            "reason": "point_not_found",
        }


def test_remote_download_preserves_the_typed_status_and_reason(
    client, nvram_runtime, remote_refusing_cluster
):
    from app.services.cluster.protocol import ClusterError

    test_client, _ = client

    remote_refusing_cluster.refusal = ClusterError(
        "point_not_found", "The NVRAM recovery point is unknown.", status=404
    )
    missing = test_client.get(f"{BASE}/20260101T000000Z-missing.tar")
    assert missing.status_code == 404
    assert missing.json() == {
        "code": 404,
        "status": "fail",
        "message": "The NVRAM recovery point is unknown.",
        "reason": "point_not_found",
    }

    remote_refusing_cluster.refusal = ClusterError(
        "node_running", "Stop the node before downloading.", status=409
    )
    running = test_client.get(f"{BASE}/20260101T000000Z-a.tar")
    assert running.status_code == 409
    assert running.json() == {
        "code": 409,
        "status": "fail",
        "message": "Stop the node before downloading.",
        "reason": "node_running",
    }


def test_runtime_error_without_cluster_cause_stays_a_flat_400(
    client, nvram_runtime, monkeypatch
):
    """Local runtime failures keep the historical 400 with no reason code."""
    test_client, _ = client

    def not_loaded(self, lab_data, node_id):
        raise NodeRuntimeError("Cluster state is not loaded yet. Retry the request.")

    monkeypatch.setattr(NodeRuntimeService, "_routed", not_loaded)

    response = test_client.post(BASE, json={"label": "local"})
    assert response.status_code == 400
    assert response.json() == {
        "code": 400,
        "status": "fail",
        "message": "Cluster state is not loaded yet. Retry the request.",
    }


# ---------------------------------------------------------------------------
# Task 12: the token's restore is a pending approval the account's signed-in
# user decides; only the requesting token applies it, once, replayably.
# ---------------------------------------------------------------------------

_TOKEN_PRINCIPALS: dict = {}
CI_TOKEN, LAPTOP_TOKEN = "nova_ci9f3a", "nova_laptop7b21"


class _NvramTokenHeader:
    """Test stand-in for the auth layer's ``request.state.api_token``."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] == "http":
            prefix = dict(scope.get("headers") or {}).get(b"x-test-credential")
            principal = _TOKEN_PRINCIPALS.get(prefix.decode()) if prefix else None
            if principal is not None:
                scope.setdefault("state", {})["api_token"] = principal
        await self.app(scope, receive, send)


def _nvram_principal(credential: str, username: str = "trainee") -> SimpleNamespace:
    return SimpleNamespace(
        user=SimpleNamespace(username=username, role="user", folder="/trainee"),
        id=f"{credential}-id",
        credential_id=credential,
        name=credential,
        scopes=frozenset({"console:config"}),
        lab_prefix=None,
    )


@pytest.fixture
def approval_client(nvram_runtime, monkeypatch):
    """The real NVRAM routes and labs router with two token principals."""
    lab_path = nvram_runtime.settings.LABS_DIR / "trainee" / "nested" / "sample.json"
    lab_path.parent.mkdir(parents=True, exist_ok=True)
    lab_path.write_text(json.dumps(nvram_runtime.lab_data))
    other = nvram_runtime.settings.LABS_DIR / "trainee" / "nested" / "other.json"
    other.write_text(json.dumps({**nvram_runtime.lab_data, "id": "lab-other"}))

    _TOKEN_PRINCIPALS.clear()
    _TOKEN_PRINCIPALS[CI_TOKEN] = _nvram_principal(CI_TOKEN)
    _TOKEN_PRINCIPALS[LAPTOP_TOKEN] = _nvram_principal(LAPTOP_TOKEN)
    restore_approvals.store.clear()

    app = FastAPI()
    app.add_middleware(_NvramTokenHeader)
    app.include_router(lab_nvram_recovery.router)
    app.include_router(labs.router)
    app.add_exception_handler(labs.LabAccessDenied, labs.lab_access_denied_handler)
    app.dependency_overrides[labs.get_db] = lambda: None

    async def registered_lab(_service, path):
        if path in ("trainee/nested/sample.json", "trainee/nested/other.json"):
            return SimpleNamespace(owner="trainee", id=nvram_runtime.lab_data["id"])
        return None

    monkeypatch.setattr(labs.LabService, "get_lab_by_filename", registered_lab)
    app.dependency_overrides[labs.get_current_user] = lambda: SimpleNamespace(
        username="trainee", role="user", folder="/trainee"
    )
    with TestClient(app) as test_client:
        yield test_client
    _TOKEN_PRINCIPALS.clear()
    restore_approvals.store.clear()


def _capture_point(client, nvram_runtime, label):
    """Capture the (rewritten) native state under ``label``; return the name."""
    nvram_runtime.native_path.write_bytes(f"{label}-config".encode())
    assert client.post(BASE, json={"label": label}).status_code == 200
    points = client.get(BASE).json()["data"]["points"]
    return [point["name"] for point in points if point.get("label") == label][0]


def _token_request(client, point, body=None, credential=CI_TOKEN):
    return client.post(
        f"{BASE}/{point}/restore",
        json=body if body is not None else {},
        headers={"X-Test-Credential": credential},
    )


def _token_apply(client, point, approval_id, credential=CI_TOKEN):
    return client.post(
        f"{BASE}/{point}/apply-restore",
        json={"approval_id": approval_id},
        headers={"X-Test-Credential": credential} if credential else {},
    )


def _approve(client, approval_id, note="recover it"):
    return client.post(
        f"/api/labs/_/config-restore-approvals/{approval_id}/decision",
        json={"approve": True, "note": note},
    )


def _request_and_approve(client, nvram_runtime, point):
    approval = _token_request(client, point).json()["data"]
    assert _approve(client, approval["id"]).status_code == 200
    return approval


def _active_points(client):
    return [p["name"] for p in client.get(BASE).json()["data"]["points"] if p["active"]]


@pytest.fixture
def dyn_approval_client(saved_dyn_runtime, monkeypatch):
    """The real NVRAM routes and labs router for the Dynamips lab, with tokens."""
    fx = saved_dyn_runtime
    lab_path = fx.settings.LABS_DIR / "trainee" / "nested" / "dyn.json"
    lab_path.parent.mkdir(parents=True, exist_ok=True)
    lab_path.write_text(json.dumps(fx.lab_data))

    _TOKEN_PRINCIPALS.clear()
    _TOKEN_PRINCIPALS[CI_TOKEN] = _nvram_principal(CI_TOKEN)
    restore_approvals.store.clear()

    app = FastAPI()
    app.add_middleware(_NvramTokenHeader)
    app.include_router(lab_nvram_recovery.router)
    app.include_router(labs.router)
    app.add_exception_handler(labs.LabAccessDenied, labs.lab_access_denied_handler)
    app.dependency_overrides[labs.get_db] = lambda: None

    async def registered_lab(_service, path):
        if path == "trainee/nested/dyn.json":
            return SimpleNamespace(owner="trainee", id=fx.lab_data["id"])
        return None

    monkeypatch.setattr(labs.LabService, "get_lab_by_filename", registered_lab)
    app.dependency_overrides[labs.get_current_user] = lambda: SimpleNamespace(
        username="trainee", role="user", folder="/trainee"
    )
    with TestClient(app) as test_client:
        yield test_client, fx
    _TOKEN_PRINCIPALS.clear()
    restore_approvals.store.clear()


# -- request --------------------------------------------------------------------


def test_token_restore_returns_202_pending_approval_with_review_metadata(
    approval_client, nvram_runtime
):
    point_a = _capture_point(approval_client, nvram_runtime, "first")
    point_b = _capture_point(approval_client, nvram_runtime, "second")

    response = _token_request(approval_client, point_a)

    assert response.status_code == 202
    body = response.json()
    assert body["code"] == 202
    approval = body["data"]
    assert approval["operation"] == "nvram_restore"
    assert approval["state"] == "pending"
    assert approval["actor"] == "trainee"
    assert (approval["credential_id"], approval["credential_name"]) == (CI_TOKEN, CI_TOKEN)
    assert approval["lab"] == "/trainee/nested/sample.json"
    assert approval["lab_id"] == nvram_runtime.lab_data["id"]
    assert approval["revision"] == 3
    assert (approval["node_id"], approval["node_name"]) == (7, "iol-7")
    assert (approval["node_type"], approval["node_template"], approval["node_image"]) == (
        "iol", "", "i86bi-linux-l3")
    assert approval["stopped"] is True
    assert approval["archive"]["name"] == point_a
    assert len(approval["archive"]["manifest_sha256"]) == 64
    assert approval["review_digest"] and len(approval["review_digest"]) == 64
    assert approval["acknowledged"] is False
    assert approval["effects"]["requires_stopped"] is True
    assert "next Saved boot" in approval["effects"]["downtime"]
    assert approval["decision"] is None and approval["stale_reason"] is None
    # Component effects: metadata only, never payload.
    assert approval["counts"]["replace"] >= 1
    (file,) = [f for f in approval["files"] if f["action"] == "replace"]
    assert file["path"] and file["deletes"] is False
    assert file["archive"]["sha256"] and file["archive"]["bytes"] > 0
    assert "data" not in file["archive"] and "data" not in (file["current"] or {})
    assert approval["expires_at"] > approval["created_at"]
    # The store binds the review's projection beyond the response.
    record = restore_approvals.store.get(approval["id"])
    assert record is not None
    assert record.operation == "nvram_restore"
    assert record.archive_digest and record.active_digest
    assert record.active_digest != record.archive_digest
    assert record.current_hashes and all(len(v) == 64 for v in record.current_hashes.values())
    # Nothing was selected: the newest capture stays active.
    assert _active_points(approval_client) == [point_b]


def test_approval_projection_counts_an_omitted_component_as_delete_only(
    dyn_approval_client,
):
    """One replaced and one omitted component: the omitted one exists only on
    the node and is deleted by the selection, so it must increment ``delete``
    alone — never its engine action too (#796 final review). The QEMU
    config-backup projection and its disk_only axis are untouched."""
    client, fx = dyn_approval_client
    base = "/api/labs/trainee/nested/dyn.json/nodes/7/nvram-recovery-points"
    fx.service.start_node(fx.lab_data, 7)
    fx.service.stop_node(fx.lab_data, 7)
    # The base point holds the rom component only.
    captured = fx.service.capture_nvram_recovery_point(fx.lab_data, 7, "base")
    assert [item["component"] for item in captured["files"]] == ["rom"]
    # Drift the node's native state: the rom content changes (a replace) and
    # a nvram component appears that the point has no counterpart for (an
    # omitted component the selection deletes).
    nvram_path = fx.vm_root / "c3725_nv_lab-saved-dyn_n7_nvram"
    nvram_path.write_bytes(b"nvram-a")
    fx.rom_path.write_bytes(b"rom-b")
    point = captured["name"]
    review = fx.service.review_nvram_recovery_restore(fx.lab_data, 7, point)
    effects = {item["component"]: item for item in review["components"]}
    assert effects["rom"]["action"] == "replace" and effects["rom"]["omitted"] is False
    assert effects["nvram"]["omitted"] is True

    response = client.post(
        f"{base}/{point}/restore", json={}, headers={"X-Test-Credential": CI_TOKEN}
    )

    assert response.status_code == 202, response.text
    approval = response.json()["data"]
    assert approval["counts"] == {"create": 0, "replace": 1, "unchanged": 0, "delete": 1}
    (replaced_file,) = [f for f in approval["files"] if f["path"] == "rom"]
    assert replaced_file["action"] == "replace" and replaced_file["deletes"] is False
    assert replaced_file["archive"] is not None
    (omitted_file,) = [f for f in approval["files"] if f["path"] == "nvram"]
    assert omitted_file["deletes"] is True and omitted_file["archive"] is None
    assert "1 NVRAM component(s) would change" in approval["effects"]["summary"]
    assert "1 current component(s) have no counterpart" in approval["effects"]["summary"]


def test_the_token_request_binds_the_engines_exact_review_digest(
    approval_client, nvram_runtime
):
    point = _capture_point(approval_client, nvram_runtime, "exact")
    review = approval_client.post(f"{BASE}/{point}/restore-review", json={}).json()["data"]

    approval = _token_request(approval_client, point, {"review_digest": "c" * 64}).json()["data"]

    assert approval["review_digest"] == review["review_digest"]


def test_a_mismatched_point_requires_acknowledgement_at_request(approval_client, nvram_runtime):
    point = _capture_point(approval_client, nvram_runtime, "moved")
    lab_path = nvram_runtime.settings.LABS_DIR / "trainee" / "nested" / "sample.json"
    moved = json.loads(lab_path.read_text())
    moved["nodes"]["7"]["image"] = "i86bi-linux-l2"
    lab_path.write_text(json.dumps(moved))

    refused = _token_request(approval_client, point)
    assert (refused.status_code, refused.json()["reason"]) == (409, "mismatch_ack_required")
    assert restore_approvals.store.for_actor("trainee") == []

    approval = _token_request(approval_client, point, {"acknowledge_mismatch": True}).json()["data"]
    assert approval["acknowledged"] is True
    assert approval["state"] == "pending"


def test_a_refused_review_creates_no_approval(approval_client, nvram_runtime):
    missing = _token_request(approval_client, "20260101T000000Z-nope.tar")
    assert (missing.status_code, missing.json()["reason"]) == (404, "point_not_found")
    unknown_node = approval_client.post(
        f"{BASE.replace('/nodes/7/', '/nodes/99/')}/20260101T000000Z-nope.tar/restore",
        json={}, headers={"X-Test-Credential": CI_TOKEN},
    )
    assert (unknown_node.status_code, unknown_node.json()["reason"]) == (422, "unknown_node")
    malformed = _token_request(approval_client, "x", {"acknowledge_mismatch": "maybe"})
    assert malformed.status_code == 422
    assert restore_approvals.store.for_actor("trainee") == []


# -- the signed-in user's side ----------------------------------------------------


def test_the_signed_in_user_lists_and_decides_and_a_pat_cannot(approval_client, nvram_runtime):
    point = _capture_point(approval_client, nvram_runtime, "listed")
    approval = _token_request(approval_client, point).json()["data"]

    listed = approval_client.get("/api/labs/_/config-restore-approvals")
    assert listed.status_code == 200
    operations = [item["operation"] for item in listed.json()["data"]["approvals"]]
    assert operations == ["nvram_restore"]

    denied_list = approval_client.get(
        "/api/labs/_/config-restore-approvals",
        headers={"X-Test-Credential": CI_TOKEN},
    )
    assert (denied_list.status_code, denied_list.json()["reason"]) == (403, "session_required")
    denied_decide = approval_client.post(
        f"/api/labs/_/config-restore-approvals/{approval['id']}/decision",
        json={"approve": True},
        headers={"X-Test-Credential": CI_TOKEN},
    )
    assert (denied_decide.status_code, denied_decide.json()["reason"]) == (403, "session_required")

    decided = _approve(approval_client, approval["id"], note="recover it")
    assert decided.status_code == 200
    decided_approval = decided.json()["data"]
    assert decided_approval["state"] == "approved"
    assert decided_approval["decision"]["approve"] is True
    assert decided_approval["decision"]["note"] == "recover it"
    assert decided_approval["decision"]["by"] == "trainee"

    again = _approve(approval_client, approval["id"])
    assert (again.status_code, again.json()["reason"]) == (409, "approval_not_pending")


def test_a_denied_approval_cannot_be_applied_and_preserves_the_decision(
    approval_client, nvram_runtime
):
    point = _capture_point(approval_client, nvram_runtime, "denied")
    approval = _token_request(approval_client, point).json()["data"]
    denied = approval_client.post(
        f"/api/labs/_/config-restore-approvals/{approval['id']}/decision",
        json={"approve": False, "note": "not now"},
    )
    assert denied.status_code == 200

    applied = _token_apply(approval_client, point, approval["id"])

    assert (applied.status_code, applied.json()["reason"]) == (409, "approval_denied")
    record = restore_approvals.store.get(approval["id"])
    assert record.approval.state == "denied"
    assert record.approval.decision.note == "not now"


# -- apply ------------------------------------------------------------------------


def test_only_the_requesting_pat_applies_once_and_replays(approval_client, nvram_runtime, monkeypatch):
    point_a = _capture_point(approval_client, nvram_runtime, "apply-a")
    point_b = _capture_point(approval_client, nvram_runtime, "apply-b")
    approval = _request_and_approve(approval_client, nvram_runtime, point_a)
    reached = []
    real_restore = NodeRuntimeService.restore_nvram_recovery_point

    def track_restore(service, lab_data, node_id, name, review_digest, acknowledge_mismatch=False):
        reached.append((node_id, name, review_digest, acknowledge_mismatch))
        return real_restore(service, lab_data, node_id, name, review_digest, acknowledge_mismatch)

    monkeypatch.setattr(NodeRuntimeService, "restore_nvram_recovery_point", track_restore)

    applied = _token_apply(approval_client, point_a, approval["id"])
    assert applied.status_code == 200
    body = applied.json()
    assert body["replayed"] is False
    assert body["approval_id"] == approval["id"]
    assert body["data"]["outcome"] == "selected"
    assert body["data"]["active"]["name"] == point_a
    assert body["data"]["next_boot"] == "Saved"
    assert _active_points(approval_client) == [point_a]
    assert len(reached) == 1
    assert reached[0][:3] == (7, point_a, approval["review_digest"])

    replayed = _token_apply(approval_client, point_a, approval["id"])
    assert (replayed.status_code, replayed.json()["replayed"]) == (200, True)
    assert replayed.json()["data"] == body["data"]
    assert len(reached) == 1

    wrong_pat = _token_apply(approval_client, point_a, approval["id"], credential=LAPTOP_TOKEN)
    assert (wrong_pat.status_code, wrong_pat.json()["reason"]) == (404, "approval_unknown")
    session = _token_apply(approval_client, point_a, approval["id"], credential=None)
    assert (session.status_code, session.json()["reason"]) == (403, "credential_required")
    assert _active_points(approval_client) == [point_a]

    listed = approval_client.get("/api/labs/_/config-restore-approvals").json()["data"]
    (entry,) = listed["approvals"]
    assert entry["state"] == "applied"
    assert entry["apply"]["outcome"] == "selected"


def test_apply_of_the_already_active_point_records_and_replays(
    approval_client, nvram_runtime, monkeypatch
):
    point = _capture_point(approval_client, nvram_runtime, "current")
    approval = _request_and_approve(approval_client, nvram_runtime, point)
    reached = []
    real_restore = NodeRuntimeService.restore_nvram_recovery_point

    def track_restore(service, lab_data, node_id, name, review_digest, acknowledge_mismatch=False):
        reached.append(name)
        return real_restore(service, lab_data, node_id, name, review_digest, acknowledge_mismatch)

    monkeypatch.setattr(NodeRuntimeService, "restore_nvram_recovery_point", track_restore)

    applied = _token_apply(approval_client, point, approval["id"])
    assert applied.status_code == 200
    assert applied.json()["data"]["outcome"] == "already_selected"
    replayed = _token_apply(approval_client, point, approval["id"])
    assert (replayed.status_code, replayed.json()["replayed"]) == (200, True)
    assert replayed.json()["data"]["outcome"] == "already_selected"
    assert reached == [point]


def test_an_apply_still_pending_cannot_run(approval_client, nvram_runtime):
    point = _capture_point(approval_client, nvram_runtime, "waiting")
    approval = _token_request(approval_client, point).json()["data"]

    applied = _token_apply(approval_client, point, approval["id"])

    assert (applied.status_code, applied.json()["reason"]) == (409, "approval_pending")
    assert _active_points(approval_client) == [point]


def test_the_apply_url_must_match_the_approved_binding(approval_client, nvram_runtime):
    point_a = _capture_point(approval_client, nvram_runtime, "url-a")
    point_b = _capture_point(approval_client, nvram_runtime, "url-b")
    approval = _request_and_approve(approval_client, nvram_runtime, point_a)

    other_point = _token_apply(approval_client, point_b, approval["id"])
    assert (other_point.status_code, other_point.json()["reason"]) == (
        409, "approval_target_mismatch")
    other_lab = approval_client.post(
        f"/api/labs/trainee/nested/other.json/nodes/7/nvram-recovery-points/"
        f"{point_a}/apply-restore",
        json={"approval_id": approval["id"]},
        headers={"X-Test-Credential": CI_TOKEN},
    )
    assert (other_lab.status_code, other_lab.json()["reason"]) == (409, "approval_lab_mismatch")
    assert restore_approvals.store.get(approval["id"]).approval.state == "approved"


# -- stale guards: a changed lab or node consumes the approval before mutation ----


def test_a_changed_lab_revision_consumes_the_approval_stale(approval_client, nvram_runtime):
    point = _capture_point(approval_client, nvram_runtime, "rev")
    approval = _request_and_approve(approval_client, nvram_runtime, point)
    lab_path = nvram_runtime.settings.LABS_DIR / "trainee" / "nested" / "sample.json"
    bumped = json.loads(lab_path.read_text())
    bumped["meta"]["revision"] = 4
    lab_path.write_text(json.dumps(bumped))

    applied = _token_apply(approval_client, point, approval["id"])

    assert applied.status_code == 409
    assert applied.json()["reason"] == "approval_stale"
    assert applied.json()["data"]["reason"] == "revision"
    record = restore_approvals.store.get(approval["id"])
    assert record.approval.state == "stale"
    assert record.approval.stale_reason == "revision"
    assert _active_points(approval_client) == [point]


def test_changed_native_state_consumes_the_approval_stale(approval_client, nvram_runtime):
    point = _capture_point(approval_client, nvram_runtime, "native")
    approval = _request_and_approve(approval_client, nvram_runtime, point)
    nvram_runtime.native_path.write_bytes(b"drifted-outside-the-review")

    applied = _token_apply(approval_client, point, approval["id"])

    assert (applied.status_code, applied.json()["reason"]) == (409, "approval_stale")
    assert applied.json()["data"]["reason"] == "stale_review"
    assert restore_approvals.store.get(approval["id"]).approval.state == "stale"


def test_a_changed_active_selection_consumes_the_approval_stale(
    approval_client, nvram_runtime
):
    point_a = _capture_point(approval_client, nvram_runtime, "sel-a")
    _capture_point(approval_client, nvram_runtime, "sel-b")
    approval = _request_and_approve(approval_client, nvram_runtime, point_a)
    point_c = _capture_point(approval_client, nvram_runtime, "sel-c")

    applied = _token_apply(approval_client, point_a, approval["id"])

    assert (applied.status_code, applied.json()["reason"]) == (409, "approval_stale")
    assert applied.json()["data"]["reason"] == "stale_review"
    assert _active_points(approval_client) == [point_c]


def test_a_deleted_selected_point_consumes_the_approval_stale(approval_client, nvram_runtime):
    point_a = _capture_point(approval_client, nvram_runtime, "del-a")
    point_b = _capture_point(approval_client, nvram_runtime, "del-b")
    approval = _request_and_approve(approval_client, nvram_runtime, point_a)
    assert approval_client.delete(f"{BASE}/{point_a}").status_code == 200

    applied = _token_apply(approval_client, point_a, approval["id"])

    assert (applied.status_code, applied.json()["reason"]) == (409, "approval_stale")
    assert applied.json()["data"]["reason"] == "point_not_found"
    assert _active_points(approval_client) == [point_b]


def test_a_started_node_consumes_the_approval_stale(approval_client, nvram_runtime, monkeypatch):
    point = _capture_point(approval_client, nvram_runtime, "boot")
    approval = _request_and_approve(approval_client, nvram_runtime, point)
    state_path = Path(nvram_runtime.service._state_path(nvram_runtime.lab_data["id"], 7))
    state_path.parent.mkdir(parents=True, exist_ok=True)
    state_path.write_text(json.dumps({
        "lab_id": nvram_runtime.lab_data["id"], "node_id": 7,
        "pid": 424242, "pid_create_time": 1.0,
    }))
    monkeypatch.setattr(
        NodeRuntimeService, "_iol_pid_running", lambda self, pid, create_time=None: True
    )

    applied = _token_apply(approval_client, point, approval["id"])

    assert (applied.status_code, applied.json()["reason"]) == (409, "approval_stale")
    assert applied.json()["data"]["reason"] == "node_running"
    assert _active_points(approval_client) == [point]


def test_an_expired_approval_cannot_be_applied(approval_client, nvram_runtime):
    point = _capture_point(approval_client, nvram_runtime, "expired")
    approval = _token_request(approval_client, point).json()["data"]
    record = restore_approvals.store.get(approval["id"])
    record.expires_at = record.expires_at - 1200

    applied = _token_apply(approval_client, point, approval["id"])

    assert (applied.status_code, applied.json()["reason"]) == (409, "approval_expired")
    assert record.approval.state == "expired"


# -- the session's direct lane and the audit trail --------------------------------


def test_session_restore_with_the_exact_digest_executes_without_an_approval(
    approval_client, nvram_runtime, audit_events
):
    point_a = _capture_point(approval_client, nvram_runtime, "dir-a")
    _capture_point(approval_client, nvram_runtime, "dir-b")
    review = approval_client.post(f"{BASE}/{point_a}/restore-review", json={}).json()["data"]

    restored = approval_client.post(
        f"{BASE}/{point_a}/restore", json={"review_digest": review["review_digest"]}
    )

    assert restored.status_code == 200
    assert restored.json()["data"]["outcome"] == "selected"
    assert _active_points(approval_client) == [point_a]
    assert restore_approvals.store.for_actor("trainee") == []
    events = [event.event for event in audit_events]
    assert events.count("node.nvram_recovery_restore") == 1
    assert not any(event.startswith("approval.") for event in events)


def test_approval_audit_carries_ids_digests_and_counts_only(
    approval_client, nvram_runtime, audit_events
):
    _capture_point(approval_client, nvram_runtime, "secret-free-a")
    # A newer capture takes the active selection, so restoring the older
    # point really changes a component and the counts are meaningful.
    point = _capture_point(approval_client, nvram_runtime, "secret-free-b")
    _capture_point(approval_client, nvram_runtime, "secret-free-c")
    approval = _request_and_approve(approval_client, nvram_runtime, point)

    assert _token_apply(approval_client, point, approval["id"]).status_code == 200

    events = {event.event: event for event in audit_events}
    requested = events["approval.requested"]
    assert requested.actor == "trainee"
    assert requested.detail["approval_id"] == approval["id"]
    assert requested.detail["credential_id"] == CI_TOKEN
    assert requested.detail["review_digest"] == approval["review_digest"]
    assert requested.detail["counts"]["replace"] >= 1
    approved = events["approval.approved"]
    assert approved.detail["note"] == "recover it"
    applied = events["approval.applied"]
    assert applied.detail["review_digest"] == approval["review_digest"]
    restore_event = events["node.nvram_recovery_restore"]
    assert restore_event.event == "node.nvram_recovery_restore"
    assert restore_event.target_id == 7 and restore_event.target_name == "iol-7"
    assert restore_event.detail["point"] == point
    assert restore_event.detail["review_digest"] == approval["review_digest"]
    assert restore_event.detail["outcome"] == "selected"
    # No NVRAM payload, component data or label text in the approval trail.
    trail = json.dumps([event.detail for event in audit_events
                        if event.event.startswith(("approval.", "node.nvram_recovery_restore"))])
    assert "secret-free-config" not in trail
    assert "files" not in trail and "components" not in trail


# ---------------------------------------------------------------------------
# Cluster-routed approvals and binding enforcement (#796, task 12 fixes)
# ---------------------------------------------------------------------------


def test_a_remote_refusal_at_request_creates_no_approval(
    approval_client, nvram_runtime, remote_refusing_cluster
):
    """The compute host's typed refusal answers exactly like a local one —
    409 with the reason — and stores nothing."""
    response = _token_request(approval_client, "20260101T000000Z-a.tar")

    assert response.status_code == 409
    body = response.json()
    assert body["status"] == "fail"
    assert body["reason"] == "stale_review"
    assert restore_approvals.store.for_actor("trainee") == []


def _route_everything_to(fx, monkeypatch):
    """Class-level routing so fresh controller-side service instances reach
    the remote host; the agent's own instances (running under the swapped
    settings inside the core) keep executing locally."""
    import app.services.node_runtime_service as runtime_service

    controller_tmp = fx.service.settings.TMP_DIR

    def routed(self, lab_data, node_id):
        if runtime_service.get_settings().TMP_DIR != controller_tmp:
            return None
        return dict(fx.entry)

    def cluster(self):
        if runtime_service.get_settings().TMP_DIR != controller_tmp:
            return None
        return fx.cluster

    monkeypatch.setattr(NodeRuntimeService, "_routed", routed)
    monkeypatch.setattr(NodeRuntimeService, "_cluster", cluster)


def _remote_capture(client, fx, label):
    """Capture on the placed host by rewriting its native state first."""
    fx.agent_native.write_bytes(f"{label}-config".encode())
    assert client.post(BASE, json={"label": label}).status_code == 200
    points = client.get(BASE).json()["data"]["points"]
    return [point["name"] for point in points if point.get("label") == label][0]


def test_an_approved_remote_restore_is_consumed_stale_by_cluster_drift(
    approval_client, nvram_runtime, remote_nvram_host, monkeypatch
):
    """The host's lab copy moves on after approval: the apply-time engine
    recompute refuses ``stale_review`` over the cluster, the approval is
    consumed without touching the active pointer, and a replay answers the
    recorded outcome without another execution."""
    fx = remote_nvram_host
    _route_everything_to(fx, monkeypatch)
    point_a = _remote_capture(approval_client, fx, "remote-a")
    point_b = _remote_capture(approval_client, fx, "remote-b")
    approval = _request_and_approve(approval_client, nvram_runtime, point_a)

    agent_lab = fx.agent_labs / f"{nvram_runtime.lab_data['id']}.json"
    moved = json.loads(agent_lab.read_text())
    moved["meta"]["revision"] = 99
    agent_lab.write_text(json.dumps(moved))

    applied = _token_apply(approval_client, point_a, approval["id"])

    assert applied.status_code == 409
    assert applied.json()["reason"] == "approval_stale"
    assert applied.json()["data"]["reason"] == "stale_review"
    record = restore_approvals.store.get(approval["id"])
    assert record.approval.state == "stale"
    assert record.approval.stale_reason == "stale_review"
    assert _active_points(approval_client) == [point_b]
    actions = [call["action"] for call in fx.calls]
    assert actions.count("restore") == 1

    replayed = _token_apply(approval_client, point_a, approval["id"])
    assert (replayed.status_code, replayed.json()["reason"]) == (409, "approval_stale")
    assert replayed.json()["data"]["reason"] == "stale_review"
    assert [call["action"] for call in fx.calls].count("restore") == 1


def _tamper_current_hashes(review):
    (item,) = review["current_files"]
    review["current_files"] = [{**item, "sha256": "f" * 64}]


def _tamper_active_digest(review):
    review["active"] = {**review["active"], "sha256": "e" * 64}


@pytest.mark.parametrize("tamper", [_tamper_current_hashes, _tamper_active_digest],
                          ids=["current_hashes", "active_digest"])
def test_apply_consumes_the_approval_stale_when_the_recomputed_bindings_drift(
    approval_client, nvram_runtime, monkeypatch, tamper
):
    """The stored active/current bindings are enforced, not just recorded: a
    recomputed review that drifted consumes the approval before the engine's
    restore ever runs."""
    point_a = _capture_point(approval_client, nvram_runtime, "bind-a")
    point_b = _capture_point(approval_client, nvram_runtime, "bind-b")
    approval = _request_and_approve(approval_client, nvram_runtime, point_a)

    real_review = NodeRuntimeService.review_nvram_recovery_restore
    real_restore = NodeRuntimeService.restore_nvram_recovery_point
    reached = {"review": 0, "restore": 0}

    def tampered_review(service, lab_data, node_id, name, acknowledge_mismatch=False):
        reached["review"] += 1
        review = real_review(service, lab_data, node_id, name, acknowledge_mismatch)
        review = json.loads(json.dumps(review))
        tamper(review)
        return review

    def track_restore(service, lab_data, node_id, name, review_digest, acknowledge_mismatch=False):
        reached["restore"] += 1
        return real_restore(service, lab_data, node_id, name, review_digest, acknowledge_mismatch)

    monkeypatch.setattr(NodeRuntimeService, "review_nvram_recovery_restore", tampered_review)
    monkeypatch.setattr(NodeRuntimeService, "restore_nvram_recovery_point", track_restore)

    applied = _token_apply(approval_client, point_a, approval["id"])

    assert applied.status_code == 409
    assert applied.json()["reason"] == "approval_stale"
    assert applied.json()["data"]["reason"] == "stale_review"
    assert reached["review"] == 1
    assert reached["restore"] == 0
    record = restore_approvals.store.get(approval["id"])
    assert record.approval.state == "stale"
    assert _active_points(approval_client) == [point_b]

    replayed = _token_apply(approval_client, point_a, approval["id"])
    assert (replayed.status_code, replayed.json()["reason"]) == (409, "approval_stale")
    assert reached["restore"] == 0


# ---------------------------------------------------------------------------
# Wipe retention, explicit purge, and temporary-file cleanup (#796, task 13).
# ---------------------------------------------------------------------------

IOL_WIPE_NODE = {
    "id": 7,
    "name": "iol-7",
    "type": "iol",
    "template": "iol",
    "image": "i86bi-linux-l3",
}


class _StubIolAdapter:
    """Capture-only adapter: no legacy archive, fixed application id."""

    legacy_name = "iol-snapshot.tar"
    platform = None

    def __init__(self, payload: bytes = b"native-config") -> None:
        self.payload = payload

    def capture(self) -> NativeCapture:
        return NativeCapture(
            runtime={"platform": None, "application_id": 42, "vm_name": None, "vm_id": None},
            components=(NativeComponent("nvram_00042", "nvram", self.payload),),
            captured_at="2026-12-26T00:00:00Z",
        )

    def current(self) -> NativeCapture | None:
        return self.capture()

    def legacy(self) -> NativeCapture | None:
        return None

    @staticmethod
    def native_archive(capture: NativeCapture) -> io.BytesIO:
        return io.BytesIO()


def populated_iol_engine(work_dir: Path) -> NvramRecoveryEngine:
    """Two captured IOL points under ``work_dir``; the newest is active."""
    engine = NvramRecoveryEngine(work_dir, "lab-wipe", IOL_WIPE_NODE, _StubIolAdapter())
    engine.capture("one")
    engine.adapter.payload = b"second-config"
    engine.capture("two")
    return engine


def _publish_dynamips_point(store: NvramRecoveryStore, name: str) -> None:
    rom = b"rom-bytes"
    manifest = {
        "version": 1,
        "kind": "nvram-recovery-point",
        "name": name,
        "label": "dyn",
        "captured_at": "2026-12-25T12:00:00Z",
        "legacy_source": False,
        "lab_id": "lab-wipe",
        "node": {
            "id": 7, "name": "dyn-7", "type": "dynamips",
            "template": "c3725", "image": "c3725.image",
        },
        "runtime": {
            "platform": "c3725", "application_id": None,
            "vm_name": "nv_lab-wipe_n7", "vm_id": 7,
        },
        "files": [{
            "name": "c3725_nv_lab-wipe_n7_rom",
            "member": "files/c3725_nv_lab-wipe_n7_rom",
            "component": "rom",
            "bytes": len(rom),
            "sha256": hashlib.sha256(rom).hexdigest(),
        }],
    }
    store.publish(name, manifest, (NativeComponent("c3725_nv_lab-wipe_n7_rom", "rom", rom),))


def _point_names(work_dir: Path) -> set[str]:
    return {
        path.name
        for path in (work_dir / "nvram-recovery" / "points").iterdir()
        if not path.name.startswith(".")
    }


def test_wipe_retains_complete_history_and_pointer(tmp_path):
    work_dir = tmp_path / "1"
    engine = populated_iol_engine(work_dir)
    active = engine.list()[0]
    (work_dir / ".saved-stale").mkdir()
    result = NodeRuntimeService._wipe_local_work_dir(work_dir, purge=False)
    assert {item["kind"] for item in result["retained"]} == {"nvram-recovery-point"}
    assert {item["name"] for item in result["retained"]} == _point_names(work_dir)
    assert len(result["retained"]) == 2
    assert all(item["valid"] for item in result["retained"])
    assert NvramRecoveryStore(work_dir).selection()["name"] == active["name"]
    assert NvramRecoveryStore(work_dir).selection()["sha256"] == active["sha256"]
    assert not (work_dir / ".saved-stale").exists()


def test_wipe_retains_mixed_iol_and_dynamips_history_and_legacy_files(tmp_path):
    work_dir = tmp_path / "1"
    engine = populated_iol_engine(work_dir)
    _publish_dynamips_point(engine.store, "20261225T120000Z-dyn.tar")
    active = engine.store.selection()
    iol_legacy = work_dir / "iol-snapshot.tar"
    iol_legacy.write_bytes(b"legacy-iol")
    dyn_legacy = work_dir / "dynamips-snapshot.tar"
    dyn_legacy.write_bytes(b"legacy-dyn")

    result = NodeRuntimeService._wipe_local_work_dir(work_dir, purge=False)

    kinds = {item["kind"] for item in result["retained"]}
    assert kinds == {"nvram-recovery-point", "iol-snapshot", "dynamips-snapshot"}
    points = [item for item in result["retained"] if item["kind"] == "nvram-recovery-point"]
    assert {item["name"] for item in points} == _point_names(work_dir)
    assert len(points) == 3
    assert NvramRecoveryStore(work_dir).selection()["sha256"] == active["sha256"]
    assert iol_legacy.read_bytes() == b"legacy-iol"
    assert dyn_legacy.read_bytes() == b"legacy-dyn"


def test_wipe_removes_stale_workspaces_markers_and_temporary_files(tmp_path):
    work_dir = tmp_path / "1"
    engine = populated_iol_engine(work_dir)
    active = engine.list()[0]
    (work_dir / ".saved-stale").mkdir()
    (work_dir / ".saved-stale" / "nvram_00042").write_bytes(b"stale")
    (work_dir / ".dynamips-saved-stale").mkdir()
    (work_dir / ".iol-source.json").write_bytes(b"{}")
    (work_dir / ".dynamips-source.json").write_bytes(b"{}")
    (work_dir / "nvram_00042").write_bytes(b"native")
    (work_dir / "qmp.sock").touch()
    store_root = work_dir / "nvram-recovery"
    capture_tmp = store_root / "points" / ".20261226T000000Z-stale.tar.tmp"
    capture_tmp.write_bytes(b"partial-capture")
    pointer_tmp = store_root / ".active.json.tmp"
    pointer_tmp.write_bytes(b"{}")

    result = NodeRuntimeService._wipe_local_work_dir(work_dir, purge=False)

    assert result["retained"]
    assert not (work_dir / ".saved-stale").exists()
    assert not (work_dir / ".dynamips-saved-stale").exists()
    assert not (work_dir / ".iol-source.json").exists()
    assert not (work_dir / ".dynamips-source.json").exists()
    assert not (work_dir / "nvram_00042").exists()
    assert not (work_dir / "qmp.sock").exists()
    assert not capture_tmp.exists()
    assert not pointer_tmp.exists()
    # Every valid point and the exact active pointer survive cleanup.
    assert {item["name"] for item in result["retained"]} == _point_names(work_dir)
    assert NvramRecoveryStore(work_dir).selection()["name"] == active["name"]


def test_wipe_retained_summaries_survive_corrupt_pointer(tmp_path):
    work_dir = tmp_path / "1"
    engine = populated_iol_engine(work_dir)
    pointer = work_dir / "nvram-recovery" / "active.json"
    pointer.write_bytes(b"garbage")

    result = NodeRuntimeService._wipe_local_work_dir(work_dir, purge=False)

    assert {item["name"] for item in result["retained"]} == _point_names(work_dir)
    assert all(item["valid"] for item in result["retained"])
    # The corrupt pointer is preserved for the operator, not silently deleted.
    assert pointer.read_bytes() == b"garbage"
    assert (work_dir / "nvram-recovery").is_dir()


def test_wipe_retains_invalid_point_with_valid_false(tmp_path):
    work_dir = tmp_path / "1"
    engine = populated_iol_engine(work_dir)
    corrupt_name = "20261225T000000Z-corrupt.tar"
    _publish_dynamips_point(engine.store, corrupt_name)
    (engine.store.points / corrupt_name).write_bytes(b"garbage")

    result = NodeRuntimeService._wipe_local_work_dir(work_dir, purge=False)

    by_name = {item["name"]: item for item in result["retained"]}
    assert set(by_name) == _point_names(work_dir)
    assert by_name[corrupt_name]["kind"] == "nvram-recovery-point"
    assert by_name[corrupt_name]["valid"] is False
    assert all(by_name[name]["valid"] for name in by_name if name != corrupt_name)
    # The invalid archive is retained for explicit deletion, not hidden.
    assert (engine.store.points / corrupt_name).read_bytes() == b"garbage"


def test_wipe_leaves_unknown_store_files_and_dirs_alone(tmp_path):
    work_dir = tmp_path / "1"
    engine = populated_iol_engine(work_dir)
    store_root = work_dir / "nvram-recovery"
    unknown = store_root / "mystery.bin"
    unknown.write_bytes(b"keep-me")
    nested_tmp_dir = store_root / "scratch"
    nested_tmp_dir.mkdir()
    nested_tmp = nested_tmp_dir / ".20261226T000000Z-x.tar.tmp"
    nested_tmp.write_bytes(b"keep-me")
    not_exact = store_root / "points" / ".20261226T000000Z-x.tar.tmpx"
    not_exact.write_bytes(b"keep-me")

    result = NodeRuntimeService._wipe_local_work_dir(work_dir, purge=False)

    assert unknown.read_bytes() == b"keep-me"
    assert nested_tmp.read_bytes() == b"keep-me"
    assert not_exact.read_bytes() == b"keep-me"
    assert {item["name"] for item in result["retained"]} == _point_names(work_dir)
    assert NvramRecoveryStore(work_dir).selection() is not None


def test_wipe_unlinks_symlinked_store_root_without_traversing(tmp_path):
    work_dir = tmp_path / "1"
    populated_iol_engine(work_dir)
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / ".active.json.tmp").write_bytes(b"keep-me")
    (outside / "keep.txt").write_bytes(b"keep-me")
    shutil.rmtree(work_dir / "nvram-recovery")
    (work_dir / "nvram-recovery").symlink_to(outside, target_is_directory=True)
    (work_dir / "nvram_00042").write_bytes(b"native")

    result = NodeRuntimeService._wipe_local_work_dir(work_dir, purge=False)

    assert result == {"retained": [], "purged": []}
    assert not (work_dir / "nvram-recovery").exists()
    assert (outside / ".active.json.tmp").read_bytes() == b"keep-me"
    assert (outside / "keep.txt").read_bytes() == b"keep-me"
    assert not (work_dir / "nvram_00042").exists()


def test_purge_returns_complete_history_and_removes_store_and_temps(tmp_path):
    work_dir = tmp_path / "1"
    engine = populated_iol_engine(work_dir)
    _publish_dynamips_point(engine.store, "20261225T120000Z-dyn.tar")
    iol_legacy = work_dir / "iol-snapshot.tar"
    iol_legacy.write_bytes(b"legacy-iol")
    capture_tmp = engine.store.points / ".20261226T000000Z-stale.tar.tmp"
    capture_tmp.write_bytes(b"partial-capture")
    expected = NodeRuntimeService._local_config_artifacts(work_dir)
    expected_names = _point_names(work_dir) | {iol_legacy.name}

    purged = NodeRuntimeService._purge_local_config_artifacts(work_dir)

    assert purged == expected
    assert {item["name"] for item in purged} == expected_names
    assert {item["kind"] for item in purged} == {"nvram-recovery-point", "iol-snapshot"}
    assert not (work_dir / "nvram-recovery").exists()
    assert not iol_legacy.exists()
    assert not work_dir.exists()


def test_wipe_and_purge_summaries_carry_no_native_payload(tmp_path):
    work_dir = tmp_path / "1"
    populated_iol_engine(work_dir)
    secret = b"second-config"
    assert any(secret in path.read_bytes() for path in (work_dir / "nvram-recovery" / "points").iterdir())

    wiped = NodeRuntimeService._wipe_local_work_dir(work_dir, purge=False)
    assert secret not in json.dumps(wiped).encode()
    purged = NodeRuntimeService._wipe_local_work_dir(work_dir, purge=True)
    assert secret not in json.dumps(purged).encode()
    assert {item["kind"] for item in purged["purged"]} == {"nvram-recovery-point"}
    assert not (work_dir / "nvram-recovery").exists()


def test_wipe_with_purge_reports_point_history_for_node_delete(nvram_runtime):
    fx = nvram_runtime
    fx.service.capture_nvram_recovery_point(fx.lab_data, 7, "first")
    fx.service.capture_nvram_recovery_point(fx.lab_data, 7, "second")

    summary = fx.service.wipe_node(fx.lab_data, 7, purge=True)

    assert summary["retained"] == []
    assert {item["kind"] for item in summary["purged"]} == {"nvram-recovery-point"}
    assert len(summary["purged"]) == 2
    assert not fx.work_dir.exists()


def test_service_purge_removes_recovery_store_and_reports_points(nvram_runtime):
    fx = nvram_runtime
    fx.service.capture_nvram_recovery_point(fx.lab_data, 7, "first")

    summary = fx.service.purge_config_backups(fx.lab_data, 7)

    assert {item["kind"] for item in summary["purged"]} == {"nvram-recovery-point"}
    assert not (fx.work_dir / "nvram-recovery").exists()


# ---------------------------------------------------------------------------
# Bundle export: versioned history as additive artifacts (#796, task 14)
# ---------------------------------------------------------------------------


def _export_sample_bundle(service, lab_data, labs_dir):
    lab_file = labs_dir / "sample.json"
    return export_lab_bundle("sample.json", lab_data, service=service, lab_file=lab_file)


def _bundle_member_bytes(archive_path: Path, member: str) -> bytes:
    with tarfile.open(archive_path, "r:gz") as bundle:
        return bundle.extractfile(member).read()


def _write_legacy_iol_snapshot(fx):
    IolLauncher.capture_snapshot(fx.work_dir, IolLauncher._validated_source({
        "workspace": ".", "application_id": fx.application_id, "pid": 4321,
        "pid_create_time": None,
    }))


def _assert_history_artifacts_match_store(archive_path, manifest, store_dir, expected):
    entries = [item for item in manifest["artifacts"] if item["kind"] == "nvram-recovery-point"]
    assert sorted(item["name"] for item in entries) == sorted(expected)
    for item in entries:
        assert item["member"] == f"artifacts/7/nvram-recovery/points/{item['name']}"
        data = _bundle_member_bytes(archive_path, item["member"])
        on_disk = (store_dir / "nvram-recovery" / "points" / item["name"]).read_bytes()
        assert data == on_disk
        assert item["sha256"] == hashlib.sha256(data).hexdigest()


def test_bundle_export_iol_history_includes_every_point_with_one_active_marker(nvram_runtime):
    fx = nvram_runtime
    fx.service.capture_nvram_recovery_point(fx.lab_data, 7, "first")
    fx.native_path.write_bytes(b"changed-config")
    second = fx.service.capture_nvram_recovery_point(fx.lab_data, 7, "second")
    summaries = {
        item["name"]: item
        for item in NvramRecoveryStore(fx.work_dir).list()
    }
    assert len(summaries) == 2

    archive_path, manifest = _export_sample_bundle(fx.service, fx.lab_data, fx.settings.LABS_DIR)
    try:
        _assert_history_artifacts_match_store(archive_path, manifest, fx.work_dir, summaries)
        entries = [
            item for item in manifest["artifacts"]
            if item["kind"] == "nvram-recovery-point"
        ]
        assert [item["name"] for item in entries if item.get("active") is True] == [second["name"]]
        assert all(
            "active" not in item
            for item in entries
            if item["name"] != second["name"]
        )
        assert not any(item["kind"] == "iol-snapshot" for item in manifest["artifacts"])
    finally:
        archive_path.unlink(missing_ok=True)


def test_bundle_export_dynamips_history_includes_every_point_with_one_active_marker(saved_dyn_runtime):
    fx = saved_dyn_runtime
    fx.service.start_node(fx.lab_data, 7)
    fx.service.stop_node(fx.lab_data, 7)
    fx.service.capture_config_snapshot(fx.lab_data, 7)
    fx.rom_path.write_bytes(b"changed-nvram")
    fx.service.capture_config_snapshot(fx.lab_data, 7)
    summaries = {
        item["name"]: item
        for item in NvramRecoveryStore(fx.work_dir).list()
    }
    assert len(summaries) == 2
    active_name = next(name for name, item in summaries.items() if item["active"])

    archive_path, manifest = _export_sample_bundle(fx.service, fx.lab_data, fx.settings.LABS_DIR)
    try:
        entries = [
            item for item in manifest["artifacts"]
            if item["kind"] == "nvram-recovery-point"
        ]
        assert sorted(item["name"] for item in entries) == sorted(summaries)
        for item in entries:
            assert item["member"] == f"artifacts/7/nvram-recovery/points/{item['name']}"
            assert item.get("platform") == "c3725"
            data = _bundle_member_bytes(archive_path, item["member"])
            on_disk = (fx.work_dir / "nvram-recovery" / "points" / item["name"]).read_bytes()
            assert data == on_disk
            assert item["sha256"] == hashlib.sha256(data).hexdigest()
        assert [item["name"] for item in entries if item.get("active") is True] == [active_name]
        assert not any(item["kind"] == "dynamips-snapshot" for item in manifest["artifacts"])
    finally:
        archive_path.unlink(missing_ok=True)


def test_bundle_export_without_pointer_keeps_inactive_history_and_legacy_fallback(nvram_runtime):
    fx = nvram_runtime
    fx.service.capture_nvram_recovery_point(fx.lab_data, 7, "one")
    _write_legacy_iol_snapshot(fx)
    (fx.work_dir / "nvram-recovery" / "active.json").unlink()
    summaries = {
        item["name"]: item
        for item in NvramRecoveryStore(fx.work_dir).list()
    }
    assert summaries and not any(item["active"] for item in summaries.values())

    archive_path, manifest = _export_sample_bundle(fx.service, fx.lab_data, fx.settings.LABS_DIR)
    try:
        _assert_history_artifacts_match_store(archive_path, manifest, fx.work_dir, summaries)
        points = [
            item for item in manifest["artifacts"]
            if item["kind"] == "nvram-recovery-point"
        ]
        assert all("active" not in item for item in points)
        legacy = next(item for item in manifest["artifacts"] if item["kind"] == "iol-snapshot")
        assert legacy["member"] == "artifacts/7/iol-snapshot.tar"
        legacy_bytes = _bundle_member_bytes(archive_path, legacy["member"])
        with tarfile.open(fileobj=io.BytesIO(legacy_bytes), mode="r:") as inner:
            member = inner.extractfile(f"nvram_{fx.application_id:05d}")
            assert member.read() == b"initial-config"
    finally:
        archive_path.unlink(missing_ok=True)


def test_bundle_export_with_active_pointer_omits_ignored_legacy_duplicate(nvram_runtime):
    fx = nvram_runtime
    _write_legacy_iol_snapshot(fx)
    fx.service.capture_nvram_recovery_point(fx.lab_data, 7, "one")
    fx.native_path.write_bytes(b"changed-config")
    second = fx.service.capture_nvram_recovery_point(fx.lab_data, 7, "two")
    summaries = {
        item["name"]: item
        for item in NvramRecoveryStore(fx.work_dir).list()
    }
    assert len(summaries) == 3  # lazy legacy import + two native captures

    archive_path, manifest = _export_sample_bundle(fx.service, fx.lab_data, fx.settings.LABS_DIR)
    try:
        _assert_history_artifacts_match_store(archive_path, manifest, fx.work_dir, summaries)
        entries = [
            item for item in manifest["artifacts"]
            if item["kind"] == "nvram-recovery-point"
        ]
        assert [item["name"] for item in entries if item.get("active") is True] == [second["name"]]
        assert not any(item["kind"] == "iol-snapshot" for item in manifest["artifacts"])
    finally:
        archive_path.unlink(missing_ok=True)


def test_bundle_export_remote_node_streams_full_history_through_agent(remote_nvram_host):
    fx = remote_nvram_host
    fx.service.capture_nvram_recovery_point(fx.lab_data, 7, "one")
    fx.agent_native.write_bytes(b"agent-changed")
    second = fx.service.capture_nvram_recovery_point(fx.lab_data, 7, "two")
    agent_summaries = {
        item["name"]: item
        for item in NvramRecoveryStore(fx.agent_work).list()
    }
    assert len(agent_summaries) == 2
    assert not (fx.work_dir / "nvram-recovery").exists()

    archive_path, manifest = _export_sample_bundle(fx.service, fx.lab_data, fx.settings.LABS_DIR)
    try:
        entries = [
            item for item in manifest["artifacts"]
            if item["kind"] == "nvram-recovery-point"
        ]
        assert sorted(item["name"] for item in entries) == sorted(agent_summaries)
        for item in entries:
            data = _bundle_member_bytes(archive_path, item["member"])
            on_disk = (fx.agent_work / "nvram-recovery" / "points" / item["name"]).read_bytes()
            assert data == on_disk
            assert item["sha256"] == hashlib.sha256(data).hexdigest()
        assert [item["name"] for item in entries if item.get("active") is True] == [second["name"]]
        assert not any(item["kind"] == "iol-snapshot" for item in manifest["artifacts"])
        actions = [call["action"] for call in fx.calls]
        assert actions.count("list") >= 1
        assert actions.count("open") == 2
    finally:
        archive_path.unlink(missing_ok=True)


# ---------------------------------------------------------------------------
# Export refuses to drop history: invalid points and unreadable stores (#796)
# ---------------------------------------------------------------------------


def test_bundle_export_fails_when_a_listed_point_is_invalid(nvram_runtime):
    fx = nvram_runtime
    fx.service.capture_nvram_recovery_point(fx.lab_data, 7, "one")
    fx.native_path.write_bytes(b"changed-config")
    fx.service.capture_nvram_recovery_point(fx.lab_data, 7, "two")
    store = NvramRecoveryStore(fx.work_dir)
    summaries = store.list()
    corrupt = next(item["name"] for item in summaries if not item["active"])
    (store.points / corrupt).write_bytes(b"garbage")

    with pytest.raises(LabBundleError) as excinfo:
        _export_sample_bundle(fx.service, fx.lab_data, fx.settings.LABS_DIR)
    assert corrupt in str(excinfo.value)
    assert "not exportable" in str(excinfo.value)


def test_bundle_export_fails_on_corrupt_active_pointer(nvram_runtime):
    fx = nvram_runtime
    fx.service.capture_nvram_recovery_point(fx.lab_data, 7, "one")
    (fx.work_dir / "nvram-recovery" / "active.json").write_bytes(b"{broken")

    with pytest.raises(LabBundleError, match="Could not read node 7's NVRAM recovery history"):
        _export_sample_bundle(fx.service, fx.lab_data, fx.settings.LABS_DIR)


def test_bundle_export_healthy_no_store_keeps_legacy_only_shape(nvram_runtime):
    fx = nvram_runtime
    assert not (fx.work_dir / "nvram-recovery").exists()
    _write_legacy_iol_snapshot(fx)

    archive_path, manifest = _export_sample_bundle(fx.service, fx.lab_data, fx.settings.LABS_DIR)
    try:
        kinds = sorted(item["kind"] for item in manifest["artifacts"])
        assert kinds == ["iol-snapshot"]
        entry = manifest["artifacts"][0]
        assert entry["member"] == "artifacts/7/iol-snapshot.tar"
    finally:
        archive_path.unlink(missing_ok=True)


def test_bundle_export_remote_history_failure_propagates(remote_nvram_host, monkeypatch):
    from app.services.cluster.protocol import ClusterError

    fx = remote_nvram_host

    def refusing_list(lab_data, entry, action, **kwargs):
        raise ClusterError(
            "invalid_selection", "The active NVRAM recovery selection is invalid.", status=400
        )

    monkeypatch.setattr(fx.cluster, "nvram_recovery_operation", refusing_list)
    with pytest.raises(ClusterError, match="invalid"):
        _export_sample_bundle(fx.service, fx.lab_data, fx.settings.LABS_DIR)


def test_bundle_export_remote_invalid_point_summary_fails(remote_nvram_host, monkeypatch):
    fx = remote_nvram_host

    def invalid_list(lab_data, entry, action, **kwargs):
        return {"points": [{
            "name": "20260101T000000Z-broken.tar",
            "valid": False,
            "active": False,
            "error": "unreadable archive",
        }]}

    monkeypatch.setattr(fx.cluster, "nvram_recovery_operation", invalid_list)
    with pytest.raises(LabBundleError) as excinfo:
        _export_sample_bundle(fx.service, fx.lab_data, fx.settings.LABS_DIR)
    assert "20260101T000000Z-broken.tar" in str(excinfo.value)


def test_bundle_export_fails_on_regular_file_store_root(nvram_runtime):
    fx = nvram_runtime
    (fx.work_dir / "nvram-recovery").write_bytes(b"junk-not-a-store")

    with pytest.raises(LabBundleError, match="recovery store is unreadable"):
        _export_sample_bundle(fx.service, fx.lab_data, fx.settings.LABS_DIR)


def test_bundle_export_fails_on_regular_file_points_dir(nvram_runtime):
    fx = nvram_runtime
    points = fx.work_dir / "nvram-recovery" / "points"
    points.parent.mkdir(mode=0o700)
    points.write_bytes(b"junk-not-a-directory")

    with pytest.raises(LabBundleError, match="Could not read node 7"):
        _export_sample_bundle(fx.service, fx.lab_data, fx.settings.LABS_DIR)

