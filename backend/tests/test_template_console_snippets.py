# Copyright (c) 2026 Fahad Yousuf <fahadysf@gmail.com>
# SPDX-License-Identifier: Apache-2.0
"""Template ``console_snippets`` allowlist (#429).

The allowlist is a template's opt-in to console snippets: validated when the
template loads and when it is saved, exposed with the template, and never
copied onto the nodes created from it.
"""

from pathlib import Path
from types import SimpleNamespace

import pytest
import pytest_asyncio
import yaml
from httpx import ASGITransport, AsyncClient

from app.dependencies import get_current_admin, get_current_user
from app.main import app
from app.routers import labs, listing
from app.schemas.node import NodeCreate
from app.services.snippet_definitions import parse_snippet_definition
from app.services.template_service import (
    MAX_TEMPLATE_SNIPPETS,
    TemplateError,
    TemplateService,
)

REPO_ROOT = Path(__file__).resolve().parents[2]
BASE_TEMPLATE = "type: qemu\nname: vEOS\nram: 1024\nethernet: 4\nconsole_type: telnet\n"
ADMIN = SimpleNamespace(username="admin", role="admin", html5=True, folder="/")
EDITOR = SimpleNamespace(username="editor", role="editor", html5=True, folder="/")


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


# ------------------------------------------------------------------- loading

def test_allowlist_loads_and_is_exposed_with_the_template(settings, monkeypatch):
    _seed(settings, "console_snippets: [ios-running-config, show-clock]\n")
    service = TemplateService()
    template = service.get_template("qemu", "veos")
    assert template.console_snippets == ["ios-running-config", "show-clock"]
    assert template.as_response()["console_snippets"] == ["ios-running-config", "show-clock"]

    catalog = service.build_node_catalog()
    (entry,) = [item for item in catalog["templates"] if item["key"] == "veos"]
    assert entry["console_snippets"] == ["ios-running-config", "show-clock"]
    # Node defaults never carry it: applicability is resolved per request.
    assert "console_snippets" not in entry["defaults"]


@pytest.mark.asyncio
async def test_template_listings_carry_the_allowlist(settings):
    _seed(settings, "console_snippets: [ios-running-config]\n")
    listed = await listing.list_templates("qemu", current_user=ADMIN)
    assert listed["data"]["veos"]["console_snippets"] == ["ios-running-config"]


@pytest.mark.asyncio
async def test_library_templates_carry_the_allowlist(settings):
    _seed(settings, "console_snippets: [ios-running-config]\n")
    async with await _client(ADMIN) as client:
        response = await client.get("/api/library/templates")
    (veos,) = [item for item in response.json()["data"]["templates"] if item["key"] == "veos"]
    assert veos["console_snippets"] == ["ios-running-config"]


@pytest.mark.parametrize("extra", ["", "console_snippets: []\n", "console_snippets:\n", "console_snippets: null\n"])
def test_templates_without_an_allowlist_have_snippets_disabled(settings, extra):
    _seed(settings, extra)
    assert TemplateService().get_template("qemu", "veos").console_snippets == []
    assert TemplateService().get_template("qemu", "veos").as_response()["console_snippets"] == []


@pytest.mark.parametrize(
    ("extra", "problem"),
    [
        ("console_snippets: ios-running-config\n", "must be a list"),
        ("console_snippets: {ios-running-config: true}\n", "must be a list"),
        ("console_snippets: [IOS-Running-Config]\n", "invalid snippet id"),
        ("console_snippets: [export]\n", "reserved"),
        ("console_snippets: ['']\n", "invalid snippet id"),
        ("console_snippets: [7]\n", "invalid snippet id"),
        ("console_snippets: [ios-running-config, ios-running-config]\n", "repeats"),
        (f"console_snippets: [{', '.join(f's{n}' for n in range(MAX_TEMPLATE_SNIPPETS + 1))}]\n", "at most"),
    ],
)
def test_invalid_allowlists_are_rejected_at_load(settings, extra, problem):
    _seed(settings, extra)
    with pytest.raises(TemplateError, match=problem):
        TemplateService().get_template("qemu", "veos")


def test_allowlist_accepts_the_maximum_and_unknown_definitions(settings):
    # A definition that does not exist yet never makes anything eligible, so
    # it is not an error to name it.
    ids = [f"snippet-{number}" for number in range(MAX_TEMPLATE_SNIPPETS)]
    _seed(settings, "console_snippets: [" + ", ".join(ids) + "]\n")
    assert TemplateService().get_template("qemu", "veos").console_snippets == ids


def test_shipped_csr_templates_allow_the_shipped_recipes(settings, monkeypatch):
    shipped = REPO_ROOT / "backend" / "templates"
    builtins = {
        parse_snippet_definition(path.read_text()).id
        for path in sorted((REPO_ROOT / "backend" / "snippets").glob("*.yml"))
    }
    monkeypatch.setattr(
        "app.services.template_service.get_settings",
        lambda: SimpleNamespace(TEMPLATES_DIR=shipped, IMAGES_DIR=REPO_ROOT / "backend" / "no-images"),
    )
    templates = {template.key: template for template in TemplateService()._load_templates()}
    for key in ("csr", "csr1000v", "csr1000vng"):
        assert templates[key].console_snippets == ["ios-running-config", "ios-interface-config"]
    # Nothing else is opted in, and every allowlist entry names a shipped definition.
    for key, template in templates.items():
        if key not in {"csr", "csr1000v", "csr1000vng"}:
            assert template.console_snippets == [], key
        assert set(template.console_snippets) <= builtins, key


# ---------------------------------------------------------------- paired children

def _seed_paired(settings, child_extra):
    (settings.USER_TEMPLATES_DIR / "pair.yml").write_text(
        "kind: paired\nname: Pair\nnodes:\n"
        f"  - id: vcp\n    kind: qemu\n    name: VCP\n    image: vmx-vcp\n{child_extra}"
        "  - id: vfp\n    kind: qemu\n    name: VFP\n    image: vmx-vfp\n"
        "links: []\n"
    )


def test_paired_children_accept_an_allowlist(settings):
    _seed_paired(settings, "    console_snippets: [ios-running-config]\n")
    service = TemplateService()
    assert service.get_template("qemu", "pair__vcp").console_snippets == ["ios-running-config"]
    assert service.get_template("qemu", "pair__vfp").console_snippets == []


def test_invalid_child_allowlist_flags_the_paired_template(settings):
    _seed_paired(settings, "    console_snippets: [Not Valid]\n")
    service = TemplateService()
    assert all(template.key != "pair__vcp" for template in service._load_templates())
    (paired,) = service.build_node_catalog()["paired_templates"]
    assert paired["valid"] is False
    assert "console_snippets" in paired["invalid_reason"]


# --------------------------------------------------------------------- saving

@pytest_asyncio.fixture()
async def client(settings):
    async with await _client(ADMIN) as c:
        yield c
    app.dependency_overrides.clear()


@pytest.mark.asyncio
async def test_patch_sets_and_clears_the_allowlist(client, settings, audit_events):
    path = _seed(settings)
    endpoint = "/api/library/templates/qemu/veos"

    saved = await client.patch(endpoint, json={"console_snippets": ["ios-running-config", "show-clock"]})
    assert saved.json()["code"] == 200
    assert saved.json()["data"]["console_snippets"] == ["ios-running-config", "show-clock"]
    shadow = settings.USER_TEMPLATES_DIR / "veos.yml"
    assert yaml.safe_load(shadow.read_text())["console_snippets"] == ["ios-running-config", "show-clock"]
    assert "console_snippets" not in path.read_text()  # the shipped file is untouched
    assert TemplateService().get_template("qemu", "veos").console_snippets == ["ios-running-config", "show-clock"]
    (event,) = [entry for entry in audit_events if entry.event == "template.update"]
    assert event.detail["changes"]["console_snippets"] == {"from": [], "to": ["ios-running-config", "show-clock"]}

    # The same values again change nothing — and say nothing.
    audit_events.clear()
    assert (await client.patch(endpoint, json={"console_snippets": ["ios-running-config", "show-clock"]})).json()["code"] == 200
    assert [entry for entry in audit_events if entry.event == "template.update"] == []

    cleared = await client.patch(endpoint, json={"console_snippets": []})
    assert cleared.json()["data"]["console_snippets"] == []
    assert "console_snippets" not in yaml.safe_load(shadow.read_text())
    assert TemplateService().get_template("qemu", "veos").console_snippets == []

    await client.patch(endpoint, json={"console_snippets": ["show-clock"]})
    assert (await client.patch(endpoint, json={"console_snippets": None})).json()["data"]["console_snippets"] == []


def _refused(response) -> bool:
    """A native FastAPI 422 (shape) or the envelope's 422 (content)."""
    return response.status_code == 422 or response.json().get("code") == 422


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "value",
    ["ios-running-config", {"id": "ios-running-config"}, ["Bad_ID"], ["export"], ["a", "a"], [1], ["a"] * (MAX_TEMPLATE_SNIPPETS + 1)],
)
async def test_patch_rejects_invalid_allowlists_without_writing(client, settings, audit_events, value):
    _seed(settings, "console_snippets: [ios-running-config]\n")
    response = await client.patch("/api/library/templates/qemu/veos", json={"console_snippets": value})
    assert _refused(response), response.json()
    if "code" in response.json():
        # The list was well typed; the service names the rule that failed.
        assert "console_snippets" in response.json()["message"]
    assert not (settings.USER_TEMPLATES_DIR / "veos.yml").exists()
    assert [entry for entry in audit_events if entry.event == "template.update"] == []


@pytest.mark.asyncio
async def test_create_and_upload_accept_a_valid_allowlist(client, settings):
    form = {"type": "qemu", "key": "custom", "name": "Custom", "console_snippets": ["show-clock"]}
    created = (await client.post("/api/library/templates", json=form)).json()
    assert created["code"] == 200
    assert created["data"]["console_snippets"] == ["show-clock"]

    uploaded = await client.post(
        "/api/library/templates/upload",
        files={"file": ("imported.yml", BASE_TEMPLATE + "console_snippets: [ios-running-config]\n")},
    )
    assert uploaded.json()["code"] == 200
    assert uploaded.json()["data"]["console_snippets"] == ["ios-running-config"]

    for body in (form | {"key": "other", "console_snippets": ["Not_Valid"]}, form | {"key": "other", "console_snippets": "show-clock"}):
        refused = await client.post("/api/library/templates", json=body)
        assert _refused(refused)
    bad = await client.post(
        "/api/library/templates/upload",
        files={"file": ("bad.yml", BASE_TEMPLATE + "console_snippets: [Not_Valid]\n")},
    )
    assert bad.json()["code"] == 422
    assert sorted(path.name for path in settings.USER_TEMPLATES_DIR.rglob("*.yml")) == ["custom.yml", "imported.yml"]


@pytest.mark.asyncio
async def test_only_admins_can_change_an_allowlist(settings):
    _seed(settings)
    async with await _client(EDITOR) as editor:
        response = await editor.patch("/api/library/templates/qemu/veos", json={"console_snippets": ["show-clock"]})
    assert response.status_code == 403
    assert not (settings.USER_TEMPLATES_DIR / "veos.yml").exists()


# --------------------------------------------------------------------- nodes

def test_nodes_never_carry_the_allowlist(settings):
    _seed(settings, "console_snippets: [ios-running-config]\n")
    template = TemplateService().get_template("qemu", "veos")
    request = NodeCreate(name="edge", type="qemu", template="veos", image="vEOS")
    payload = labs._build_node_payload(node_id=1, request=request, template=template, name="edge", left=0, top=0)
    assert "console_snippets" not in payload
    assert "console_snippets" not in payload["extras"]
