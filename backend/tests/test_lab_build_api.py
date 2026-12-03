"""#439: exercise full-lab creation and readback through the public API."""
import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
import pytest_asyncio
from httpx import ASGITransport, AsyncClient
from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session

from app.config import get_settings
from app.database import get_db
from app.dependencies import get_current_user
from app.main import app
from app.models.lab import LabBuildReceipt, LabMeta
from app.models.user import User

pytestmark = pytest.mark.asyncio

BUILD = "/api/labs/build"
LAB = "/api/labs/team/exercise.json"


@pytest.fixture
def design():
    return {
        "lab": {
            "name": "Routing exercise",
            "filename": "team/exercise.json",
            "author": "Instructor",
            "sat": "37",
            "description": "A practice topology",
            "body": "Verify connectivity from R1 to R2.",
        },
        "nodes": [
            {
                "ref": ref, "name": name, "type": "qemu", "template": "router",
                "image": "router-1.0", "ethernet": 2, "left": left, "top": 96,
                "cpu": 2, "ram": 256,
            }
            for ref, name, left in [("r1", "Router A", 48), ("r2", "Router B", 240)]
        ],
        "networks": [{"ref": "lan", "name": "Student LAN", "type": "linux_bridge", "left": 180, "top": 220}],
        "links": [
            {
                "ref": "transit",
                "from": {"node": "r1", "interface_index": 0},
                "to": {"node": "r2", "interface_index": 0},
            },
            {
                "ref": "access",
                "from": {"node": "r1", "interface_index": 1},
                "to": {"network": "lan"},
                "label": "student uplink", "style_override": "straight",
            },
        ],
        "viewport": {"x": 25, "y": 42, "zoom": 1.5},
        "defaults": {"link_style": "bezier"},
    }


@pytest.fixture
def labs(tmp_path, monkeypatch):
    instance_id = tmp_path / "instance_id"
    instance_id.write_text("test-lab-build")
    monkeypatch.setenv("NOVA_VE_INSTANCE_ID_FILE", str(instance_id))
    settings = get_settings()
    for field in ["LABS_DIR", "IMAGES_DIR", "TEMPLATES_DIR", "USER_TEMPLATES_DIR", "TMP_DIR"]:
        path = tmp_path / field.lower()
        path.mkdir()
        monkeypatch.setattr(settings, field, path)
    (settings.LABS_DIR / "team").mkdir()
    template_dir = settings.TEMPLATES_DIR / "qemu"
    template_dir.mkdir()
    (template_dir / "router.yml").write_text(
        "type: qemu\nname: Router\ncpu: 1\nram: 128\nethernet: 2\nconsole_type: telnet\nicon_type: router\n"
    )
    image_dir = settings.IMAGES_DIR / "qemu" / "router-1.0"
    image_dir.mkdir(parents=True)
    (image_dir / "hda.qcow2").write_bytes(b"test-image")

    def unexpected_host_mutation(verb, *_args, **_kwargs):
        pytest.fail(f"Authored lab build called the privileged host helper: {verb}")

    monkeypatch.setattr("app.services.host_net._invoke_helper", unexpected_host_mutation)
    return settings.LABS_DIR


@pytest.fixture
def db_engine(tmp_path, monkeypatch):
    # Use the real ORM and separate sessions per request, including commit and
    # rollback, without introducing an asynchronous database driver for tests.
    engine = create_engine(f"sqlite:///{tmp_path / 'metadata.db'}")
    User.__table__.create(engine)
    LabMeta.__table__.create(engine)
    LabBuildReceipt.__table__.create(engine)
    with Session(engine) as seed:
        seed.add(User(username="alice", email="alice@example.test", name="Alice"))
        seed.commit()

    async def open_db():
        with Session(engine, expire_on_commit=False, autoflush=False) as session:
            yield SimpleNamespace(
                get=AsyncMock(wraps=session.get), add=session.add, execute=AsyncMock(wraps=session.execute), flush=AsyncMock(wraps=session.flush),
                commit=AsyncMock(wraps=session.commit), rollback=AsyncMock(wraps=session.rollback),
                refresh=AsyncMock(wraps=session.refresh), scalar=AsyncMock(wraps=session.scalar),
                delete=AsyncMock(wraps=session.delete),
            )

    monkeypatch.setitem(app.dependency_overrides, get_db, open_db)
    yield engine
    engine.dispose()


@pytest_asyncio.fixture
async def client(labs, db_engine, monkeypatch):
    user = SimpleNamespace(username="alice", role="user", folder="/team", html5=True, cpu=-1, ram=-1)
    monkeypatch.setitem(app.dependency_overrides, get_current_user, lambda: user)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://testserver") as api:
        yield api


def registered_labs(engine):
    with Session(engine) as db:
        return list(db.scalars(select(LabMeta.filename)))


async def test_default_validation_has_no_lab_or_audit_side_effects(client, labs, db_engine, design, audit_events):
    response = await client.post(BUILD, json=design)
    assert response.status_code == 200, response.text
    preview = response.json()["data"]
    assert preview["mode"] == "validate"
    assert preview["revision"] is None
    assert preview["resources"] == {"cpu": 4, "ram_mb": 512}
    assert not list(labs.rglob("*.json"))
    assert registered_labs(db_engine) == []
    assert audit_events == []


async def test_complete_lab_is_readable_through_existing_api(client, design, db_engine, labs):
    response = await client.post(BUILD, params={"mode": "apply"}, json=design)
    assert response.status_code == 201, response.text
    created = response.json()["data"]
    assert created["lab"]["filename"] == "team/exercise.json"
    assert created["lab"]["id"]
    assert created["revision"] == 1
    assert registered_labs(db_engine) == ["team/exercise.json"]

    metadata = (await client.get(LAB)).json()["data"]
    assert metadata["id"] == created["lab"]["id"]
    assert metadata["owner"] == "alice"
    assert metadata["body"] == design["lab"]["body"]
    assert metadata["viewport"] == design["viewport"]
    assert metadata["sat"] == design["lab"]["sat"]
    assert metadata["revision"] == created["revision"]
    assert metadata["defaults"] == design["defaults"]
    built = json.loads((labs / created["lab"]["filename"]).read_text())
    assert built["viewport"] == design["viewport"]
    # #599: a built lab carries the node mark from its first write.
    assert built["meta"]["last_node_id"] == max(int(key) for key in built["nodes"])
    refs = created["refs"]
    nodes = (await client.get(f"{LAB}/nodes")).json()["data"]
    for spec in design["nodes"]:
        saved = nodes[str(refs["nodes"][spec["ref"]])]
        for field in ("name", "image", "template", "left", "top", "ethernet", "cpu", "ram"):
            assert saved[field] == spec[field]
        assert saved["status"] == 0
    networks = (await client.get(f"{LAB}/networks")).json()["data"]
    lan_id = refs["networks"]["lan"]
    assert list(networks) == [str(lan_id)]
    lan = networks[str(lan_id)]
    assert (lan["name"], lan["left"], lan["top"]) == ("Student LAN", 180, 220)
    links = (await client.get(f"{LAB}/links")).json()["data"]
    by_id = {link["id"]: link for link in links}
    assert len(refs["links"]["transit"]) == 2
    assert set(by_id) == {*refs["links"]["transit"], *refs["links"]["access"]}
    access, = refs["links"]["access"]
    assert by_id[access]["from"] == {"node_id": refs["nodes"]["r1"], "interface_index": 1}
    assert by_id[access]["to"] == {"network_id": lan_id}
    assert by_id[access]["label"] == "student uplink"
    assert by_id[access]["style_override"] == "straight"


@pytest.mark.parametrize("bad_target", [{"node": "absent", "interface_index": 0}, {"node": "r2", "interface_index": 0}])
async def test_invalid_last_link_leaves_no_partial_lab(client, design, labs, db_engine, bad_target):
    design["links"][-1]["to"] = bad_target
    response = await client.post(BUILD, params={"mode": "apply"}, json=design)
    assert response.status_code == 422, response.text
    assert "links" in response.text.lower()
    assert not list(labs.rglob("*.json"))
    assert registered_labs(db_engine) == []


async def test_unavailable_image_is_rejected_before_creation(client, design, labs, db_engine):
    design["nodes"][-1]["image"] = "missing-image"
    response = await client.post(BUILD, params={"mode": "apply"}, json=design)
    assert response.status_code == 422, response.text
    assert "image" in response.text.lower()
    assert not list(labs.rglob("*.json"))
    assert registered_labs(db_engine) == []


@pytest.mark.parametrize("part,forged", [
    ("lab", {"owner": "someone-else"}),
    ("nodes", {"status": 2}),
    ("networks", {"runtime": {"bridge_name": "forged"}}),
    ("links", {"runtime": {"attach_generation": 8}}),
])
async def test_server_owned_fields_are_rejected(client, design, labs, db_engine, part, forged):
    payload = design[part] if part == "lab" else design[part][0]
    payload.update(forged)
    response = await client.post(BUILD, params={"mode": "apply"}, json=design)
    assert response.status_code == 422, response.text
    assert not list(labs.rglob("*.json"))
    assert registered_labs(db_engine) == []


@pytest.mark.parametrize("filename,expected_status", [("other/exercise.json", 403), ("team/../other/exercise.json", 422)])
async def test_unowned_destination_is_denied(client, design, labs, db_engine, filename, expected_status):
    design["lab"]["filename"] = filename
    response = await client.post(BUILD, params={"mode": "apply"}, json=design)
    assert response.status_code == expected_status, response.text
    assert not list(labs.rglob("*.json"))
    assert registered_labs(db_engine) == []


async def test_symlink_destination_is_rejected(client, design, labs, db_engine):
    other = labs / "other"
    other.mkdir()
    (labs / "team" / "alias").symlink_to(other, target_is_directory=True)
    design["lab"]["filename"] = "team/alias/exercise.json"
    response = await client.post(BUILD, params={"mode": "apply"}, json=design)
    assert response.status_code == 403, response.text
    assert not list(labs.rglob("*.json"))
    assert registered_labs(db_engine) == []


async def test_same_key_concurrent_apply_returns_one_original_result(client, design, labs, db_engine):
    headers = {"Idempotency-Key": "create-exercise-once"}

    async def apply():
        return await client.post(BUILD, params={"mode": "apply"}, headers=headers, json=design)

    responses = await asyncio.gather(apply(), apply())
    assert sorted(r.status_code for r in responses) == [200, 201], [r.text for r in responses]
    first, second = (r.json()["data"] for r in responses)
    assert first["lab"] == second["lab"]
    assert first["refs"] == second["refs"]
    assert first["revision"] == second["revision"] == 1
    assert len(list(labs.rglob("*.json"))) == 1
    assert registered_labs(db_engine) == ["team/exercise.json"]
    design["nodes"][0]["name"] = "Changed on retry"
    conflict = await apply()
    assert conflict.status_code == 409, conflict.text
    saved = (await client.get(f"{LAB}/nodes")).json()["data"]
    assert saved[str(first["refs"]["nodes"]["r1"])]["name"] == "Router A"


async def test_existing_lab_is_never_overwritten_without_key(client, design):
    original = await client.post(BUILD, params={"mode": "apply"}, json=design)
    assert original.status_code == 201, original.text
    design["lab"]["body"] = "Changed"
    conflict = await client.post(BUILD, params={"mode": "apply"}, json=design)
    assert conflict.status_code == 409, conflict.text
    readback = (await client.get(LAB)).json()["data"]
    assert readback["body"] == "Verify connectivity from R1 to R2."


async def test_unauthenticated_apply_creates_nothing(client, design, labs, db_engine, monkeypatch):
    monkeypatch.delitem(app.dependency_overrides, get_current_user)
    response = await client.post(BUILD, params={"mode": "apply"}, json=design)
    assert response.status_code == 401
    assert not list(labs.rglob("*.json"))
    assert registered_labs(db_engine) == []


async def test_preserves_authored_annotations_tasks_and_configuration(client, design, labs):
    authored = {
        "textobjects": [{"id": 1, "left": 80, "body": "Hello, classroom"}],
        "lineobjects": [{"id": 2, "points": [[0, 1], [2, 3]]}],
        "pictures": [{"id": 3, "caption": "Network diagram"}],
        "tasks": [{"text": "Read the wiring", "subtasks": ["Check R1", "Check R2"]}],
        "configsets": {"starter": {"r1": {"config": "hostname Router-A\n"}}},
    }
    design.update(authored)
    response = await client.post(BUILD, params={"mode": "apply"}, json=design)
    assert response.status_code == 201, response.text
    canonical = json.loads((labs / response.json()["data"]["lab"]["filename"]).read_text())
    assert {key: canonical[key] for key in authored} == authored


@pytest.mark.parametrize("field,wrong_shape", [("textobjects", {"id": 1}), ("configsets", ["bad"])])
async def test_wrong_collection_shape_is_rejected(client, design, field, wrong_shape, labs, db_engine):
    design[field] = wrong_shape
    response = await client.post(BUILD, params={"mode": "apply"}, json=design)
    assert response.status_code == 422
    assert field in response.text
    assert not list(labs.rglob("*.json"))
    assert registered_labs(db_engine) == []


@pytest.mark.parametrize("chunked", [False, True], ids=["content-length", "chunked"])
async def test_oversized_design_is_rejected_before_creation(client, labs, db_engine, chunked):
    body = json.dumps({"lab": {"name": "Too large"}, "textobjects": ["x" * (1024 * 1024)]}).encode()

    async def chunks():
        for start in range(0, len(body), 32768):
            yield body[start:start + 32768]

    response = await client.post(
        BUILD, params={"mode": "apply"}, content=chunks() if chunked else body,
        headers={"Content-Type": "application/json"},
    )
    framing = "transfer-encoding" if chunked else "content-length"
    assert framing in response.request.headers
    assert response.status_code == 413, response.text[:300]
    assert not list(labs.rglob("*.json"))
    assert registered_labs(db_engine) == []


@pytest.mark.parametrize("path,expected_path", [("", "team/Intro.json"), ("/Shared", "Shared/Intro.json")])
async def test_generate_filename_in_personal_or_shared_folder(client, db_engine, path, expected_path):
    response = await client.post(BUILD, params={"mode": "apply"}, json={"lab": {"name": "Intro", "path": path}})
    assert response.status_code == 201, response.text
    assert response.json()["data"]["lab"]["filename"] == expected_path
    assert registered_labs(db_engine) == [expected_path]


async def test_same_key_distinguishes_default_secondary_console_from_explicit_clear(client, design):
    template = get_settings().TEMPLATES_DIR / "qemu" / "router.yml"
    with template.open("a") as file:
        file.write("second_console: vnc\n")
    headers = {"Idempotency-Key": "respect-template-console"}
    initial = await client.post(BUILD, params={"mode": "apply"}, headers=headers, json=design)
    assert initial.status_code == 201, initial.text
    design["nodes"][0]["second_console"] = None
    changed = await client.post(BUILD, params={"mode": "apply"}, headers=headers, json=design)
    assert changed.status_code == 409, changed.text
    refs = initial.json()["data"]["refs"]["nodes"]
    nodes = (await client.get(f"{LAB}/nodes")).json()["data"]
    assert nodes[str(refs["r1"])]["second_console"] == "vnc"


@pytest.mark.parametrize("invalid", [
    {"filename": "team/" + "é" * 124 + ".json"},  # .json is 253 bytes, .json.lock is 258
    {"linkwidth": "1" * 9},
    {"countdown": 2**31},
])
async def test_validation_rejects_design_that_cannot_be_persisted(client, design, invalid):
    design["lab"].update(invalid)
    response = await client.post(BUILD, json=design)
    assert response.status_code == 422, response.text


async def test_granular_edit_sees_mac_ownership_from_full_lab_creation(client, design, monkeypatch):
    from app.services.mac_registry import MacRegistry

    monkeypatch.setattr("app.services.mac_registry.mac_registry", MacRegistry())
    mac = "02:00:00:00:11:22"
    design["nodes"][0]["interfaces"] = [{"index": 1, "planned_mac": mac}]
    design["links"].append({
        "ref": "second-access", "from": {"node": "r2", "interface_index": 1}, "to": {"network": "lan"},
    })
    created = await client.post(BUILD, params={"mode": "apply"}, json=design)
    assert created.status_code == 201, created.text
    node_id = created.json()["data"]["refs"]["nodes"]["r2"]
    edit = await client.patch(f"{LAB}/nodes/{node_id}/interfaces/1", json={"planned_mac": mac})
    assert edit.json()["code"] == 409, edit.text


async def test_granular_edit_rejects_a_mac_no_interface_can_use(client, design):
    created = await client.post(BUILD, params={"mode": "apply"}, json=design)
    assert created.status_code == 201, created.text
    node_id = created.json()["data"]["refs"]["nodes"]["r2"]
    path = f"{LAB}/nodes/{node_id}/interfaces/1"

    accepted = await client.patch(path, json={"planned_mac": " 02:00:00:00:11:AA "})
    assert accepted.json()["interface"]["planned_mac"] == "02:00:00:00:11:aa", accepted.text

    for invalid in (
        "", "02-00-00-00-11-aa", "02:00:00:00:11", "not-a-mac",
        "01:00:5e:00:00:01", "ff:ff:ff:ff:ff:ff", "00:00:00:00:00:00", 5,
    ):
        refused = await client.patch(path, json={"planned_mac": invalid, "port_position": "left"})
        assert refused.status_code == 422, (invalid, refused.text)
    # A refused edit changes nothing, and null still clears the address.
    interfaces = (await client.get(f"{LAB}/nodes")).json()["data"][str(node_id)]["interfaces"]
    kept = next(item for item in interfaces if item["index"] == 1)
    assert (kept["planned_mac"], kept.get("port_position")) == ("02:00:00:00:11:aa", None)
    cleared = await client.patch(path, json={"planned_mac": None})
    assert cleared.json()["interface"]["planned_mac"] is None, cleared.text


@pytest.mark.parametrize("field",['"viewport":{"x":1e999}', '"configsets":{"reading":1e999}'])
@pytest.mark.parametrize("mode", ["validate", "apply"])
async def test_nonfinite_values_rejected_without_writes(client, labs, field, mode):
    result = await client.post(
        BUILD, params={"mode": mode}, headers={"Content-Type": "application/json"},
        content='{"lab":{"name":"Limits"},' + field + '}',
    )
    assert result.status_code == 422
    assert not list(labs.rglob("*.json"))
