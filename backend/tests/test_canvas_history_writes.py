# Copyright (c) 2026 Fahad Yousuf <fahadysf@gmail.com>
# SPDX-License-Identifier: Apache-2.0

import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from httpx import ASGITransport, AsyncClient

from app.database import get_db
from app.dependencies import get_current_user
from app.main import app
from app.routers import labs
from app.services.lab_service import locked_lab
from tests.conftest import _unregistered_lab_db


LAB_PATH = "canvas.json"
LAB_ID = "aaaaaaaa-aaaa-4aaa-aaaa-aaaaaaaaaaaa"
NODE_ID = "bbbbbbbb-bbbb-4bbb-bbbb-bbbbbbbbbbbb"
NODE_URL = f"/api/labs/{LAB_PATH}/nodes/1"
LAYOUT_URL = f"/api/labs/{LAB_PATH}/layout"


@pytest.fixture
def lab_file(monkeypatch, tmp_path):
    labs_dir = tmp_path / "labs"
    labs_dir.mkdir()
    settings = SimpleNamespace(LABS_DIR=labs_dir, TMP_DIR=tmp_path)
    for module in ("lab_service", "node_runtime_service"):
        monkeypatch.setattr(f"app.services.{module}.get_settings", lambda: settings)

    async def database():
        yield _unregistered_lab_db()

    monkeypatch.setitem(app.dependency_overrides, get_db, database)
    monkeypatch.setitem(
        app.dependency_overrides,
        get_current_user,
        lambda: SimpleNamespace(username="admin", role="admin", html5=True, folder="/"),
    )
    monkeypatch.setattr(labs.ws_hub, "publish", AsyncMock())
    monkeypatch.setattr(labs.audit_service, "record", AsyncMock())

    path = labs_dir / LAB_PATH
    path.write_text(json.dumps({
        "schema": 2,
        "id": LAB_ID,
        "meta": {"name": "Canvas", "revision": 7},
        "nodes": {"1": {
            "id": 1, "uuid": NODE_ID, "type": "qemu", "name": "Stored name",
            "ram": 512, "ethernet": 0, "interfaces": [],
        }},
        "networks": {},
        "links": [],
    }))
    return path


@pytest.mark.asyncio
@pytest.mark.parametrize(("headers", "reason"), [
    ({"If-Match": "6", "X-Nova-Lab-Id": LAB_ID}, "stale_revision"),
    ({"If-Match": "7", "X-Nova-Lab-Id": "cccccccc-cccc-4ccc-cccc-cccccccccccc"}, "lab_identity_changed"),
])
async def test_node_update_precondition_has_no_side_effects(lab_file, monkeypatch, headers, reason):
    original = lab_file.read_bytes()
    set_passwords = Mock()
    monkeypatch.setattr(labs.console_logins, "set_console_passwords", set_passwords)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://testserver") as client:
        response = await client.put(NODE_URL, headers=headers, json={
            "name": "Refused name", "ram": 1024, "extras": {"vnc_password": "test-value"},
        })

    assert response.status_code == 412, response.text
    assert response.json()["reason"] == reason
    if reason == "stale_revision":
        assert response.json()["revision"] == 7
    assert lab_file.read_bytes() == original
    set_passwords.assert_not_called()
    labs.audit_service.record.assert_not_awaited()
    labs.ws_hub.publish.assert_not_awaited()


@pytest.mark.asyncio
async def test_node_update_reports_its_committed_rename_and_revision(lab_file, monkeypatch):
    # The node route already accepts names beyond the batch-name schema.
    name = "router-" + "x" * 256

    async def publish(path, event, payload):
        assert (event, payload) == ("node_updated", {"node_id": 1, "revision": 8})
        with locked_lab(path) as lab:
            lab.data["nodes"]["1"]["name"] = "Later edit"
            lab.save()

    monkeypatch.setattr(labs.ws_hub, "publish", publish)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://testserver") as client:
        response = await client.put(
            NODE_URL, headers={"If-Match": '"7"', "X-Nova-Lab-Id": LAB_ID},
            json={"name": name, "ram": 1024},
        )

    assert response.status_code == 200, response.text
    result = response.json()
    assert result["rename"] == {"before": "Stored name", "after": name}
    assert result["revision"] == 8
    assert (result["data"]["name"], result["data"]["ram"]) == (name, 1024)
    saved = json.loads(lab_file.read_text())
    assert saved["meta"]["revision"] == 9
    assert (saved["nodes"]["1"]["name"], saved["nodes"]["1"]["ram"]) == ("Later edit", 1024)


@pytest.mark.asyncio
async def test_node_update_without_guards_omits_rename_for_an_unchanged_name(lab_file):
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://testserver") as client:
        response = await client.put(NODE_URL, json={"name": "Stored name", "ram": 1024})

    assert response.status_code == 200, response.text
    result = response.json()
    assert result["revision"] == 8
    assert result["data"]["ram"] == 1024
    assert "rename" not in result


@pytest.mark.asyncio
async def test_layout_strict_replay_refuses_all_writes_when_a_target_is_missing(lab_file):
    original = lab_file.read_bytes()
    update = {"nodes": [{"id": 1, "left": 50}], "networks": [{"id": 9, "top": 5}]}
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://testserver") as client:
        refused = await client.put(
            LAYOUT_URL, params={"strict_positions": "true"}, json=update,
            headers={"If-Match": "7", "X-Nova-Lab-Id": LAB_ID},
        )
        assert refused.status_code == 409, refused.text
        assert refused.json()["reason"] == "layout_target_missing"
        assert lab_file.read_bytes() == original
        labs.ws_hub.publish.assert_not_awaited()

        ordinary = await client.put(LAYOUT_URL, json=update)

    assert ordinary.status_code == 200, ordinary.text
    assert ordinary.json()["data"] == {"node_ids": [1], "network_ids": []}
    assert json.loads(lab_file.read_text())["nodes"]["1"]["left"] == 50


@pytest.mark.asyncio
async def test_layout_receipts_use_stored_positions_and_final_coordinates(lab_file, monkeypatch):
    with locked_lab(LAB_PATH) as lab:
        lab.data["nodes"]["1"]["left"] = -23
        lab.data["networks"]["1"] = {"id": 1, "left": 10, "top": 11}
        lab.data["networks"]["2"] = {"id": 2, "left": 4, "top": 5}
        lab.data["networks"]["3"] = {"id": 3, "left": "bad coordinate", "top": 6}
        assert lab.save() == 8

    async def publish(path, event, payload):
        with locked_lab(path) as lab:
            lab.data["nodes"]["1"]["left"] = 100
            assert lab.save() == 10

    monkeypatch.setattr(labs.ws_hub, "publish", publish)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://testserver") as client:
        response = await client.put(
            LAYOUT_URL, params={"strict_positions": "true"},
            headers={"If-Match": "8", "X-Nova-Lab-Id": LAB_ID},
            json={
                "nodes": [{"id": 1, "left": 25}, {"id": 1, "left": 32, "top": 33}],
                "networks": [
                    {"id": 1, "top": 71},
                    {"id": 2, "top": 6}, {"id": 2, "top": 5},
                    {"id": 3, "left": 3},
                ],
            },
        )

    assert response.status_code == 200, response.text
    result = response.json()
    assert result["revision"] == 9
    assert result["data"] == {
        "node_ids": [1, 1],
        "network_ids": [1, 2, 2, 3],
        "positions": [
            {"kind": "node", "id": 1, "before": {"left": -23, "top": 0}, "after": {"left": 32, "top": 33}},
            {"kind": "network", "id": 1, "before": {"left": 10, "top": 11}, "after": {"left": 10, "top": 71}},
        ],
    }
    saved = json.loads(lab_file.read_text())
    assert saved["meta"]["revision"] == 10
    assert saved["nodes"]["1"]["left"] == 100
    assert saved["networks"]["3"]["left"] == 3
