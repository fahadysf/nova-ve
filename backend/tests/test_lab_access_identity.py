# SPDX-License-Identifier: Apache-2.0

import asyncio
import json
from types import SimpleNamespace

import pytest
from httpx import ASGITransport, AsyncClient

from app.database import get_db
from app.dependencies import get_current_user
from app.main import app
from app.routers.labs import _existing_lab_path
from app.services import lab_service


@pytest.fixture()
def lab_root(tmp_path, monkeypatch):
    monkeypatch.setattr(lab_service, "get_settings", lambda: SimpleNamespace(LABS_DIR=tmp_path))
    return tmp_path


@pytest.mark.asyncio
@pytest.mark.parametrize("filename", ["private/demo.json", "Shared/demo.json"])
async def test_lab_snapshot_requires_the_authorized_identity(lab_root, filename):
    file = lab_root / filename
    file.parent.mkdir()
    file.write_text(json.dumps({"schema": 2, "id": "current-lab"}))

    with lab_service.bind_authorized_lab(filename, "current-lab"):
        data = await asyncio.to_thread(lab_service.LabService.read_lab_json_static, filename)
        assert data["id"] == "current-lab"

    with lab_service.bind_authorized_lab(filename, "former-lab"):
        with pytest.raises(lab_service.LabAccessDenied):
            await asyncio.to_thread(lab_service.LabService.read_lab_json_static, filename)
        with pytest.raises(lab_service.LabAccessDenied):
            lab_service.LabService.write_lab_json_static(filename, {"schema": 2, "id": "former-lab"})

    assert lab_service.LabService.read_lab_json_static(filename)["id"] == "current-lab"


def test_lab_access_refuses_paths_that_normalize_differently_on_a_second_pass(lab_root):
    with pytest.raises(PermissionError):
        _existing_lab_path("/ Shared/demo.json")


@pytest.mark.asyncio
async def test_private_topology_requires_the_registered_lab_identity(lab_root, monkeypatch):
    (lab_root / "demo.json").write_text(json.dumps({"schema": 2, "id": "current-lab"}))
    row = SimpleNamespace(owner="alice", id="formerly-registered-lab")

    async def registration(_self, _filename):
        return row

    monkeypatch.setattr(lab_service.LabService, "get_lab_by_filename", registration)
    monkeypatch.setitem(app.dependency_overrides, get_current_user, lambda: SimpleNamespace(
        username="alice", role="user", folder="/",
    ))
    monkeypatch.setitem(app.dependency_overrides, get_db, lambda: None)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as client:
        refused = await client.get("/api/labs/demo.json/topology")
        assert refused.status_code == 403
        row.id = "current-lab"
        allowed = await client.get("/api/labs/demo.json/topology")
        assert allowed.json()["code"] == 200
