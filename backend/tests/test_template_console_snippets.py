# Copyright (c) 2026 Fahad Yousuf <fahadysf@gmail.com>
# SPDX-License-Identifier: Apache-2.0
"""Legacy template allowlists have no effect on templates or nodes (#638)."""

from types import SimpleNamespace

import pytest
import pytest_asyncio
import yaml
from httpx import ASGITransport, AsyncClient

from app.dependencies import get_current_user
from app.main import app
from app.routers import labs, listing
from app.schemas.node import NodeCreate
from app.services.template_service import TemplateService

BASE_TEMPLATE = "type: qemu\nname: vEOS\nram: 1024\nethernet: 4\nconsole_type: telnet\n"
ADMIN = SimpleNamespace(username="admin", role="admin", html5=True, folder="/")


@pytest.fixture()
def settings(tmp_path, monkeypatch):
    config = SimpleNamespace(
        LABS_DIR=tmp_path / "labs",
        IMAGES_DIR=tmp_path / "images",
        TMP_DIR=tmp_path / "tmp",
        TEMPLATES_DIR=tmp_path / "templates",
        USER_TEMPLATES_DIR=tmp_path / "user-templates",
    )
    for path in (config.LABS_DIR, config.IMAGES_DIR, config.TMP_DIR, config.TEMPLATES_DIR, config.USER_TEMPLATES_DIR):
        path.mkdir(parents=True, exist_ok=True)
    for module in (
        "app.services.template_service.get_settings",
        "app.services.image_library_service.get_settings",
        "app.services.icon_library_service.get_settings",
    ):
        monkeypatch.setattr(module, lambda: config)
    return config


def _seed(settings, extra=""):
    path = settings.TEMPLATES_DIR / "qemu" / "veos.yml"
    path.parent.mkdir(exist_ok=True)
    path.write_text(BASE_TEMPLATE + extra)
    return path


async def _client(user) -> AsyncClient:
    app.dependency_overrides[get_current_user] = lambda: user
    return AsyncClient(transport=ASGITransport(app=app), base_url="http://testserver")


def test_legacy_allowlist_is_ignored_by_loader_catalog_and_node_creation(settings):
    _seed(settings, "console_snippets: [ios-running-config]\n")
    service = TemplateService()
    template = service.get_template("qemu", "veos")
    assert "console_snippets" not in template.as_response()

    (entry,) = [item for item in service.build_node_catalog()["templates"] if item["key"] == "veos"]
    assert "console_snippets" not in entry
    assert "console_snippets" not in entry["defaults"]

    request = NodeCreate(name="edge", type="qemu", template="veos", image="vEOS")
    payload = labs._build_node_payload(node_id=1, request=request, template=template, name="edge", left=0, top=0)
    assert "console_snippets" not in payload
    assert "console_snippets" not in payload["extras"]


def test_legacy_malformed_allowlist_does_not_invalidate_paired_child(settings):
    (settings.USER_TEMPLATES_DIR / "pair.yml").write_text(
        "kind: paired\nname: Pair\nnodes:\n"
        "  - id: vcp\n    kind: qemu\n    name: VCP\n    image: vmx-vcp\n"
        "    console_snippets: malformed\n"
        "  - id: vfp\n    kind: qemu\n    name: VFP\n    image: vmx-vfp\n"
        "links: []\n"
    )
    service = TemplateService()
    assert "console_snippets" not in service.get_template("qemu", "pair__vcp").as_response()
    (paired,) = service.build_node_catalog()["paired_templates"]
    assert paired["valid"] is True


@pytest_asyncio.fixture()
async def client(settings):
    async with await _client(ADMIN) as c:
        yield c
    app.dependency_overrides.clear()


@pytest.mark.asyncio
async def test_legacy_template_allowlist_is_not_exposed_and_is_dropped_when_editing(client, settings):
    path = _seed(settings, "console_snippets: malformed\n")
    listed = await listing.list_templates("qemu", current_user=ADMIN)
    assert "console_snippets" not in listed["data"]["veos"]
    response = await client.get("/api/library/templates")
    (veos,) = [item for item in response.json()["data"]["templates"] if item["key"] == "veos"]
    assert "console_snippets" not in veos

    response = await client.patch("/api/library/templates/qemu/veos", json={
        "name": "Custom vEOS", "console_snippets": ["old-snippet"],
    })
    saved = response.json()
    assert saved["code"] == 200 and saved["data"]["name"] == "Custom vEOS"
    assert "console_snippets" not in saved["data"]
    shadow = settings.USER_TEMPLATES_DIR / "veos.yml"
    assert "console_snippets" not in yaml.safe_load(shadow.read_text())
    assert "console_snippets" in yaml.safe_load(path.read_text())


@pytest.mark.asyncio
async def test_creating_and_uploading_templates_drops_legacy_fields(client, settings):
    form = {"type": "qemu", "key": "custom", "name": "Custom", "console_snippets": ["show-clock"]}
    response = await client.post("/api/library/templates", json=form)
    assert response.json()["code"] == 200
    assert "console_snippets" not in response.json()["data"]

    response = await client.post(
        "/api/library/templates/upload",
        files={"file": ("imported.yml", BASE_TEMPLATE + "console_snippets: malformed\n")},
    )
    assert response.json()["code"] == 200
    assert "console_snippets" not in response.json()["data"]
    paths = sorted(settings.USER_TEMPLATES_DIR.rglob("*.yml"))
    assert [path.name for path in paths] == ["custom.yml", "imported.yml"]
    assert all("console_snippets" not in yaml.safe_load(path.read_text()) for path in paths)
